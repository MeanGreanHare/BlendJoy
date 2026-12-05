# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: the controller view.

The view is an editor of its own in the Editor Type menu (a custom node
tree type with the MONKEY icon). Its canvas is drawn with the gpu module
over the node editor's region, and the view2d of that region gives it
panning and zooming for free. Its sidebar (N) holds the lists and settings.

  tabs        one canvas each (for a controller, a bank, or anything else);
              a tab can be tied to a bank and then takes the bank's colour
  elements    a button, stick, trigger ... that follows one mapping
  pictures    layers of an element, each shown at rest, while active, or
              while pushed positive or negative
  bank strip  the banks along the bottom, with their colours and names

Clicking selects tabs, banks and elements; dragging moves an element and
the square at its corner resizes it. Right-click a tab or a bank to rename
it.
"""

import math
import time

import bpy
import blf
import gpu
from bpy.props import (BoolProperty, EnumProperty, FloatProperty,
                       FloatVectorProperty, IntProperty, StringProperty)
from bpy.types import (AddonPreferences, Menu, NodeTree, Operator, Panel,
                       UIList)
from gpu_extras.batch import batch_for_shader

from .banks import _set_bank
from .common import (_CARRIER_NAME, _bank_color, _bank_entry, _bank_name,
                     _carrier, _is_trigger, _out, _out_scale,
                     _driver_path, _eff_source, _guarded, _mapping_devices,
                     _rt)
from .visimages import (_vis, vis_apply_colorspace, vis_dirty, vis_error,
                        vis_image, vis_refresh)

TREE_ID = "JOYDRIVER_VisualTree"
ACTIVE_MIN = 0.05                 # an input below this counts as at rest
_FONT = 13
_DIM = 0.35                       # opacity of elements in an inactive bank

_v = {"t_img": 0.0, "t_shape": 0.0, "t_draw": 0.0, "bank": {}, "handle": None}
_keymaps = []
_ed = {"on": False, "idx": -1, "buf": "", "cur": 0, "multi": False}


# --------------------------------------------------------------------------
# Logic that does not draw (and is tested without Blender)
# --------------------------------------------------------------------------

def _snap(v, step):
    return round(v / step) * step if step > 0.0 else v


def _active_tab(s):
    i = s.vis_active_tab
    return s.vis_tabs[i] if 0 <= i < len(s.vis_tabs) else None


def _tab_uid(s):
    t = _active_tab(s)
    return t.uid if t is not None else 0


def _elem_state(sc, s, e):
    """(value, in_bank, found) of the input an element follows.

    The element follows the mapping's own variable (the value in the list,
    after dead zone, curve, range, toggle, smoothing and the rest), not the
    device. The variable is turned back into a position: 0 at rest, 1 for a
    pressed button or an axis at its maximum, -1 at its minimum. `in_bank` is
    False when the mapping belongs to another bank."""
    m = s.mappings.get(e.mapping) if e.mapping else None
    if m is None:
        return 0.0, True, False
    span = m.out_max - m.out_min
    scale = _out_scale(m)
    val = _out(sc.name, m)
    n = 0.0 if span == 0 else (val / scale - m.out_min) / span
    n = max(0.0, min(1.0, n))
    eff = _eff_source(m)
    if m.source == "WAVE":
        v = 2.0 * n - 1.0
    elif m.source == "MULTI" or eff == "BUTTON" or _is_trigger(m):
        v = n
    else:
        rng = getattr(m, "axis_range", "FULL")
        v = (2.0 * n - 1.0 if rng == "FULL" else -n if rng == "NEGATIVE"
             else n)
    if abs(v) <= ACTIVE_MIN:
        v = 0.0
    in_bank = (not m.bank) or m.bank == s.active_bank
    return v, in_bank, True


def _layer_alpha(layer, v, dim):
    """The opacity to draw a layer at for an input value `v`, or 0 to skip
    it."""
    show = layer.show
    active = v != 0.0
    if not (show == "ALWAYS" or (show == "IDLE" and not active)
            or (show == "ACTIVE" and active)
            or (show == "POSITIVE" and v > 0.0)
            or (show == "NEGATIVE" and v < 0.0)):
        return 0.0
    a = layer.opacity
    if layer.fade and show != "ALWAYS" and show != "IDLE":
        a *= min(1.0, abs(v))
    return a * (_DIM if dim else 1.0)


_REST_FILL = (0.19, 0.19, 0.21)
_REST_EDGE = (0.40, 0.40, 0.44)
_PEAK = 0.85            # beyond this the Maximum / Minimum colour takes over


def _mixc(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def _elem_colors(e, v):
    """(fill, edge) of an element's shape for an input value `v`.

    Rest is the colour at 0. Positive (or Negative) blends in as the input
    moves, and Maximum (or Minimum) takes over as it nears full deflection.
    A slot that is not switched on falls back: Negative to Positive,
    Maximum to Positive, Minimum to Negative, Rest to the default grey."""
    if e.use_rest:
        rest = tuple(e.color_rest)
        edge0 = _mixc(rest, (1.0, 1.0, 1.0), 0.25)
    else:
        rest, edge0 = _REST_FILL, _REST_EDGE
    if v == 0.0:
        return rest, edge0
    pos = tuple(e.color)
    if v > 0.0:
        part = pos
        full = tuple(e.color_max) if e.use_max else pos
    else:
        part = tuple(e.color_neg) if e.use_neg else pos
        full = tuple(e.color_min) if e.use_min else part
    a = min(1.0, abs(v))
    target = _mixc(part, full, (a - _PEAK) / (1.0 - _PEAK))
    return (_mixc(rest, target, 0.35 + 0.65 * a),
            _mixc(edge0, target, 0.8))


def _fit_rect(x0, y0, x1, y1, iw, ih):
    """The largest iw:ih rectangle centred inside (x0, y0, x1, y1)."""
    w, h = x1 - x0, y1 - y0
    if iw <= 0 or ih <= 0:
        return x0, y0, x1, y1
    k = min(w / iw, h / ih)
    nw, nh = iw * k, ih * k
    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    return cx - nw * 0.5, cy - nh * 0.5, cx + nw * 0.5, cy + nh * 0.5


_COLOR_SLOTS = ("color", "color_rest", "color_neg", "color_max", "color_min")
_USE_SLOTS = ("use_rest", "use_neg", "use_max", "use_min")
_FACTORY = {"color": (0.35, 0.65, 1.0), "color_rest": (0.19, 0.19, 0.21),
            "color_neg": (1.0, 0.55, 0.25), "color_max": (1.0, 1.0, 1.0),
            "color_min": (1.0, 0.2, 0.2), "use_rest": False,
            "use_neg": False, "use_max": False, "use_min": False}


def _prefs():
    try:
        return bpy.context.preferences.addons[__package__].preferences
    except Exception:  # noqa: BLE001
        return None


def _default_colors():
    """The default colour set that new input elements start with: the one
    in the add-on preferences, else the factory set."""
    p = _prefs()
    out = dict(_FACTORY)
    if p is None:
        return out
    for k in out:
        try:
            v = getattr(p, "def_" + k)
        except AttributeError:
            continue
        out[k] = v if isinstance(v, bool) else tuple(v)
    return out


def _apply_defaults(e, d=None):
    """Give an element the colour set `d` (default: the default set)."""
    d = d or _default_colors()
    for k in _COLOR_SLOTS:
        setattr(e, k, tuple(d[k]))
    for k in _USE_SLOTS:
        setattr(e, k, bool(d[k]))


def _apply_to_elements(s, all_tabs=False, d=None):
    """Apply the default colours to the input elements of the active tab (or
    every tab), skipping locked tabs. Returns how many were changed."""
    locked = {t.uid for t in s.vis_tabs if t.lock}
    uid = _tab_uid(s)
    n = 0
    for e in s.vis_elems:
        if e.kind != "INPUT" or e.tab in locked:
            continue
        if not all_tabs and e.tab != uid:
            continue
        _apply_defaults(e, d)
        n += 1
    return n


_LOCKED = "This tab is locked"


def _tab_locked(s):
    t = _active_tab(s)
    return t is not None and bool(t.lock)


def _line_ctrl(e):
    """Control point of a line's curve, its unit normal and its middle."""
    dx, dy = e.x2 - e.x, e.y2 - e.y
    ln = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / ln, dx / ln
    mx, my = (e.x + e.x2) * 0.5, (e.y + e.y2) * 0.5
    return (mx + nx * e.bend, my + ny * e.bend), (nx, ny), (mx, my)


def _line_points(e, n=24):
    """The line as points: two for a straight one, else a quadratic curve."""
    if e.bend == 0.0:
        return [(e.x, e.y), (e.x2, e.y2)]
    (cx, cy), _, _ = _line_ctrl(e)
    pts = []
    for k in range(n + 1):
        t = k / n
        a, b, c = (1 - t) ** 2, 2 * (1 - t) * t, t * t
        pts.append((a * e.x + b * cx + c * e.x2, a * e.y + b * cy + c * e.y2))
    return pts


def _line_handles(e):
    """Where the handles of a selected line are, in view space. The curve
    passes through the BEND handle."""
    _, (nx, ny), (mx, my) = _line_ctrl(e)
    return {"START": (e.x, e.y), "END": (e.x2, e.y2),
            "BEND": (mx + nx * e.bend * 0.5, my + ny * e.bend * 0.5)}


def _bend_for(e, px, py):
    """The bend that makes the curve pass through (px, py)."""
    _, (nx, ny), (mx, my) = _line_ctrl(e)
    return 2.0 * ((px - mx) * nx + (py - my) * ny)


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    ln2 = dx * dx + dy * dy
    t = 0.0 if ln2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay)
                                                * dy) / ln2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _line_hit(e, vx, vy, tol):
    pts = _line_points(e)
    reach = tol + e.thickness * 0.5
    return any(_seg_dist(vx, vy, *pts[k], *pts[k + 1]) <= reach
               for k in range(len(pts) - 1))


def _auto_shape(s):
    """An input element with a picture drops its shape (the picture takes
    its place); when the picture is removed or cannot be loaded the shape
    comes back. Done from the timer, never while drawing."""
    for e in s.vis_elems:
        if e.kind != "INPUT":
            continue
        paths = [ly.image for ly in e.layers if ly.image]
        loaded = any(vis_image(p) is not None for p in paths)
        dead = all(vis_error(p) and "..." not in vis_error(p)
                   for p in paths)               # true with no pictures too
        if loaded:
            if e.shape != "NONE":
                e.shape_saved, e.shape = e.shape, "NONE"
        elif dead:
            if e.shape == "NONE" and e.shape_saved:
                e.shape, e.shape_saved = e.shape_saved, ""
            elif e.shape != "NONE" and e.shape_saved:
                e.shape_saved = ""


def _box_border_hit(e, vx, vy, tol):
    pts = _outline(e)
    pts = pts + [pts[0]]
    reach = tol + e.thickness * 0.5
    return any(_seg_dist(vx, vy, *pts[k], *pts[k + 1]) <= reach
               for k in range(len(pts) - 1))


def _hit_elem(s, uid, vx, vy, tol=4.0):
    """Index (in s.vis_elems) of the topmost element of tab `uid` under the
    view-space point, else -1. `tol` is how close a click must be to a line,
    in view units."""
    for i in range(len(s.vis_elems) - 1, -1, -1):
        e = s.vis_elems[i]
        if e.tab != uid:
            continue
        if e.kind == "LINE":
            if _line_hit(e, vx, vy, tol):
                return i
            continue
        if e.kind == "BOX" and not e.use_fill:      # only its border counts
            if _box_border_hit(e, vx, vy, tol):
                return i
            continue
        if not (e.x <= vx <= e.x + e.w and e.y <= vy <= e.y + e.h):
            continue
        if e.shape == "CIRCLE" or (e.kind == "BOX" and e.ellipse):
            rx, ry = max(e.w * 0.5, 1e-6), max(e.h * 0.5, 1e-6)
            if ((vx - e.x - rx) / rx) ** 2 + ((vy - e.y - ry) / ry) ** 2 > 1:
                continue
        return i
    return -1


def _text_w(txt):
    blf.size(0, _FONT)
    return blf.dimensions(0, txt)[0]


def _layout(width, height, s):
    """Rectangles, in region pixels, of the tabs, the + button and the bank
    chips. Drawing and clicking both use this, so they always agree."""
    tabs = []
    x, y1 = 8.0, height - 8.0
    y0 = y1 - 24.0
    for i, t in enumerate(s.vis_tabs):
        w = (_text_w(t.name or " ") + (30.0 if t.bank else 18.0)
             + (16.0 if t.lock else 0.0))
        tabs.append((i, x, y0, x + w, y1))
        x += w + 3.0
    plus = (x, y0, x + 24.0, y1)
    chips = []
    if s.vis_show_banks and s.bank_count > 1:
        x, by0, by1 = 8.0, 8.0, 32.0
        for b in range(1, s.bank_count + 1):
            w = _text_w(_bank_name(s, b)) + 34.0
            chips.append((b, x, by0, x + w, by1))
            x += w + 3.0
    return tabs, plus, chips


def _inside(x, y, r):
    return r[0] <= x <= r[2] and r[1] <= y <= r[3]


def _hit_ui(width, height, s, mx, my):
    """What the region-pixel point is over: ("TAB", i), ("PLUS", 0),
    ("BANK", b) or (None, 0)."""
    tabs, plus, chips = _layout(width, height, s)
    for i, x0, y0, x1, y1 in tabs:
        if _inside(mx, my, (x0, y0, x1, y1)):
            return "TAB", i
    if _inside(mx, my, plus):
        return "PLUS", 0
    for b, x0, y0, x1, y1 in chips:
        if _inside(mx, my, (x0, y0, x1, y1)):
            return "BANK", b
    return None, 0


# ---- editing the lists --------------------------------------------------

_ELEM_COPY = ("kind", "name", "text", "font_size", "align", "mapping",
              "x", "y", "w", "h", "shape", "show_label", "x2", "y2", "bend",
              "thickness", "arrow", "shape_saved", "dash", "use_fill",
              "fill_opacity", "corner", "ellipse")


_COLOR_FIELDS = ("color", "color_rest", "color_neg", "color_max",
                 "color_min", "text_color", "line_color", "fill_color")
_USE_FIELDS = ("use_rest", "use_neg", "use_max", "use_min")


def _copy_layer(src, dst):
    for f in ("image", "show", "opacity", "fade", "fit"):
        setattr(dst, f, getattr(src, f))


def _copy_elem(src, dst, tab=None, dx=0.0, dy=0.0):
    for f in _ELEM_COPY:
        setattr(dst, f, getattr(src, f))
    dst.tab = src.tab if tab is None else tab
    dst.x, dst.y = src.x + dx, src.y + dy
    dst.x2, dst.y2 = src.x2 + dx, src.y2 + dy
    for f in _COLOR_FIELDS:
        setattr(dst, f, tuple(getattr(src, f)))
    for f in _USE_FIELDS:
        setattr(dst, f, getattr(src, f))
    for layer in src.layers:
        _copy_layer(layer, dst.layers.add())


def _new_tab(s, name=None):
    t = s.vis_tabs.add()
    t.uid = s.vis_next_uid
    s.vis_next_uid += 1
    t.name = name or "Tab %d" % len(s.vis_tabs)
    return t


def _ensure_visual(scenes):
    """Every scene gets at least one tab. Done from the timer, because
    drawing code may not add data."""
    for sc in scenes:
        try:
            s = sc.joydriver
            if len(s.vis_tabs) == 0:
                _new_tab(s, "Controller")
                s.vis_active_tab = 0
        except Exception:  # noqa: BLE001
            pass


def _tab_action(s, action):
    tabs = s.vis_tabs
    i = s.vis_active_tab
    if action == "ADD":
        _new_tab(s)
        s.vis_active_tab = len(tabs) - 1
        return ""
    if not 0 <= i < len(tabs):
        return "No tab selected"
    if action == "REMOVE":
        if tabs[i].lock:
            return _LOCKED
        if len(tabs) <= 1:
            return "Keep at least one tab"
        uid = tabs[i].uid
        for k in range(len(s.vis_elems) - 1, -1, -1):
            if s.vis_elems[k].tab == uid:
                s.vis_elems.remove(k)
        tabs.remove(i)
        s.vis_active_tab = min(i, len(tabs) - 1)
        s.vis_active_elem = -1
    elif action in ("UP", "DOWN"):
        j = i - 1 if action == "UP" else i + 1
        if 0 <= j < len(tabs):
            tabs.move(i, j)
            s.vis_active_tab = j
    elif action == "DUP":
        src = tabs[i]
        new = _new_tab(s, src.name + " copy")
        new.bank, new.device = src.bank, src.device
        for e in [e for e in s.vis_elems if e.tab == src.uid]:
            _copy_elem(e, s.vis_elems.add(), tab=new.uid)
        s.vis_active_tab = len(tabs) - 1
    return ""


def _elem_action(s, action, centre=(0.0, 0.0)):
    elems = s.vis_elems
    uid = _tab_uid(s)
    if uid == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    if action == "ADD":
        e = elems.add()
        e.tab = uid
        _apply_defaults(e)
        e.x = _snap(centre[0] - e.w * 0.5, s.vis_snap)
        e.y = _snap(centre[1] - e.h * 0.5, s.vis_snap)
        if s.mappings and 0 <= s.active_index < len(s.mappings):
            e.mapping = s.mappings[s.active_index].name
            e.name = e.mapping
        else:
            e.name = "Element"
        s.vis_active_elem = len(elems) - 1
        return ""
    i = s.vis_active_elem
    if not (0 <= i < len(elems)) or elems[i].tab != uid:
        return "No element selected"
    if action == "REMOVE":
        elems.remove(i)
        mine = [k for k in range(len(elems)) if elems[k].tab == uid]
        s.vis_active_elem = mine[-1] if mine else -1
    elif action == "DUP":
        _copy_elem(elems[i], elems.add(), dx=20.0, dy=-20.0)
        s.vis_active_elem = len(elems) - 1
    elif action in ("UP", "DOWN"):
        step = -1 if action == "UP" else 1
        j = i + step
        while 0 <= j < len(elems) and elems[j].tab != uid:
            j += step
        if 0 <= j < len(elems):
            elems.move(i, j)
            s.vis_active_elem = j
    return ""


def _layer_action(s, action):
    elems = s.vis_elems
    i = s.vis_active_elem
    if not 0 <= i < len(elems):
        return "No element selected"
    if _tab_locked(s):
        return _LOCKED
    e = elems[i]
    layers = e.layers
    k = e.active_layer
    if action == "ADD":
        layers.add()
        e.active_layer = len(layers) - 1
        return ""
    if not 0 <= k < len(layers):
        return "No picture selected"
    if action == "REMOVE":
        layers.remove(k)
        e.active_layer = min(k, len(layers) - 1)
    elif action == "DUP":
        _copy_layer(layers[k], layers.add())
        e.active_layer = len(layers) - 1
    elif action in ("UP", "DOWN"):
        j = k - 1 if action == "UP" else k + 1
        if 0 <= j < len(layers):
            layers.move(k, j)
            e.active_layer = j
    return ""


_sync = {"on": False}


def _sync_from_elem(s):
    """An element was selected: select the mapping it follows."""
    if _sync["on"]:
        return
    i = s.vis_active_elem
    if not 0 <= i < len(s.vis_elems):
        return
    name = s.vis_elems[i].mapping
    if not name:
        return
    for k, m in enumerate(s.mappings):
        if m.name == name:
            if s.active_index != k:
                _sync["on"] = True
                try:
                    s.active_index = k
                finally:
                    _sync["on"] = False
            return


def _sync_from_mapping(s):
    """A mapping was selected: select its element in the view, in the
    current tab if it has one there, else in the first tab that does."""
    if _sync["on"]:
        return
    if not 0 <= s.active_index < len(s.mappings):
        return
    name = s.mappings[s.active_index].name
    uid = _tab_uid(s)
    cur = s.vis_active_elem
    if (0 <= cur < len(s.vis_elems) and s.vis_elems[cur].mapping == name
            and s.vis_elems[cur].tab == uid):
        return
    here = [i for i, e in enumerate(s.vis_elems)
            if e.mapping == name and e.tab == uid]
    other = [i for i, e in enumerate(s.vis_elems) if e.mapping == name]
    pick = (here or other or [-1])[0]
    _sync["on"] = True
    try:
        if pick >= 0 and not here:
            for t, tab in enumerate(s.vis_tabs):
                if tab.uid == s.vis_elems[pick].tab:
                    s.vis_active_tab = t
                    break
        s.vis_active_elem = pick
    finally:
        _sync["on"] = False


def _add_text(s, centre=(0.0, 0.0), block=False):
    """A label (one line) or a block of text, on the active tab."""
    uid = _tab_uid(s)
    if uid == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    e = s.vis_elems.add()
    e.kind, e.tab, e.shape, e.show_label = "TEXT", uid, "NONE", False
    e.w, e.h = (220.0, 100.0) if block else (120.0, 28.0)
    e.text = "Text block" if block else "Label"
    e.name = e.text
    e.x = _snap(centre[0] - e.w * 0.5, s.vis_snap)
    e.y = _snap(centre[1] - e.h * 0.5, s.vis_snap)
    s.vis_active_elem = len(s.vis_elems) - 1
    return ""


def _add_image(s, path, centre=(0.0, 0.0)):
    """A picture on the active tab that does not react to input."""
    uid = _tab_uid(s)
    if uid == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    e = s.vis_elems.add()
    e.kind, e.tab, e.shape, e.show_label = "IMAGE", uid, "NONE", False
    e.w = e.h = 160.0
    e.name = path.replace("\\", "/").rsplit("/", 1)[-1] or "Image"
    e.x = _snap(centre[0] - e.w * 0.5, s.vis_snap)
    e.y = _snap(centre[1] - e.h * 0.5, s.vis_snap)
    layer = e.layers.add()
    layer.image = path
    layer.show = "ALWAYS"
    s.vis_active_elem = len(s.vis_elems) - 1
    return ""


def _add_line(s, centre=(0.0, 0.0), style="LINE"):
    """A line, an arrow or a curve on the active tab."""
    uid = _tab_uid(s)
    if uid == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    e = s.vis_elems.add()
    e.kind, e.tab, e.show_label, e.shape = "LINE", uid, False, "NONE"
    e.x = _snap(centre[0] - 60.0, s.vis_snap)
    e.y = _snap(centre[1], s.vis_snap)
    e.x2, e.y2 = e.x + 120.0, e.y
    e.bend = 50.0 if style == "CURVE" else 0.0
    e.arrow = "END" if style == "ARROW" else "NONE"
    e.name = style.title()
    s.vis_active_elem = len(s.vis_elems) - 1
    return ""


def _add_box(s, centre=(0.0, 0.0)):
    """A box (rectangle or ellipse) on the active tab."""
    uid = _tab_uid(s)
    if uid == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    e = s.vis_elems.add()
    e.kind, e.tab, e.show_label, e.shape = "BOX", uid, False, "NONE"
    e.w, e.h = 160.0, 100.0
    e.x = _snap(centre[0] - e.w * 0.5, s.vis_snap)
    e.y = _snap(centre[1] - e.h * 0.5, s.vis_snap)
    e.name = "Box"
    s.vis_active_elem = len(s.vis_elems) - 1
    return ""


def _norm(txt):
    """Text as typed (a literal backslash-n for a new line) to text with real
    new lines."""
    return txt.replace("\\n", "\n")


def _wrap_ranges(buf, maxw, measure):
    """Break `buf` (real new lines) into lines no wider than `maxw`. Returns
    (start, end) index pairs; the space a line breaks at belongs to no line.
    A word wider than the box stays on a line of its own."""
    out = []
    ps = 0
    for para in buf.split("\n"):
        i = ps
        line_start = line_end = None
        for w in para.split(" "):
            ws, we = i, i + len(w)
            i = we + 1
            if line_end is None:
                line_start, line_end = ws, we
            elif measure(buf[line_start:we]) > maxw:
                out.append((line_start, line_end))
                line_start, line_end = ws, we
            else:
                line_end = we
        out.append((line_start, line_end))
        ps += len(para) + 1
    return out


def _wrap(txt, maxw, measure):
    """The lines of `txt` wrapped to `maxw` (see _wrap_ranges)."""
    buf = _norm(txt)
    return [buf[a:b] for a, b in _wrap_ranges(buf, maxw, measure)]


def _caret_line(ranges, cur):
    """Index of the line the caret at `cur` is on, and its offset in it."""
    for k, (a, b) in enumerate(ranges):
        if a <= cur <= b:
            return k, cur - a
    k = len(ranges) - 1
    return k, max(0, cur - ranges[k][0])


def _edit_key(buf, cur, etype, ch, ctrl, multiline, clip=""):
    """Apply one key to the text being edited. Returns (buf, cur, action)
    with action "" (keep editing), "COMMIT" or "CANCEL"."""
    if etype == "ESC":
        return buf, cur, "CANCEL"
    if etype in ("RET", "NUMPAD_ENTER"):
        if multiline and not ctrl:
            return buf[:cur] + "\n" + buf[cur:], cur + 1, ""
        return buf, cur, "COMMIT"
    if etype == "BACK_SPACE":
        if cur > 0:
            return buf[:cur - 1] + buf[cur:], cur - 1, ""
    elif etype == "DEL":
        if cur < len(buf):
            return buf[:cur] + buf[cur + 1:], cur, ""
    elif etype == "LEFT_ARROW":
        return buf, max(0, cur - 1), ""
    elif etype == "RIGHT_ARROW":
        return buf, min(len(buf), cur + 1), ""
    elif etype == "HOME":
        return buf, buf.rfind("\n", 0, cur) + 1, ""
    elif etype == "END":
        k = buf.find("\n", cur)
        return buf, len(buf) if k < 0 else k, ""
    elif etype == "V" and ctrl:
        clip = clip.replace("\r", "")
        if not multiline:
            clip = clip.replace("\n", " ")
        return buf[:cur] + clip + buf[cur:], cur + len(clip), ""
    elif ch and ch.isprintable() and not ctrl:
        return buf[:cur] + ch + buf[cur:], cur + len(ch), ""
    return buf, cur, ""


def _outline(e, n_arc=8, n_ell=48):
    """The outline of a box, in view space: an ellipse, a rectangle, or a
    rectangle with rounded corners. Not closed (the first point is not
    repeated)."""
    x0, y0, x1, y1 = e.x, e.y, e.x + e.w, e.y + e.h
    if e.ellipse:
        cx, cy, rx, ry = (x0 + x1) / 2, (y0 + y1) / 2, e.w / 2, e.h / 2
        return [(cx + rx * math.cos(2 * math.pi * k / n_ell),
                 cy + ry * math.sin(2 * math.pi * k / n_ell))
                for k in range(n_ell)]
    r = min(max(0.0, e.corner), e.w / 2, e.h / 2)
    if r <= 0.0:
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    pts = []
    for cx, cy, a0 in ((x1 - r, y0 + r, -90), (x1 - r, y1 - r, 0),
                       (x0 + r, y1 - r, 90), (x0 + r, y0 + r, 180)):
        for k in range(n_arc + 1):
            a = math.radians(a0 + 90.0 * k / n_arc)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _dash_pattern(dash, th):
    """(on, off) lengths in pixels for a line style, or None for solid."""
    if dash == "DASHED":
        return max(6.0, th * 4.0), max(4.0, th * 2.5)
    if dash == "DOTTED":
        return max(1.5, th), max(3.0, th * 1.8)
    return None


def _dash_split(points, on, off):
    """Cut a polyline into the pieces of a dashed line."""
    out, cur = [], [points[0]]
    drawing, left = True, on
    for k in range(len(points) - 1):
        ax, ay = points[k]
        bx, by = points[k + 1]
        seg = math.hypot(bx - ax, by - ay)
        pos = 0.0
        while seg - pos > left:
            pos += left
            t = pos / seg
            p = (ax + (bx - ax) * t, ay + (by - ay) * t)
            if drawing:
                cur.append(p)
                out.append(cur)
                cur = []
            else:
                cur = [p]
            drawing = not drawing
            left = off if not drawing else on
        left -= seg - pos
        if drawing:
            cur.append((bx, by))
    if drawing and len(cur) > 1:
        out.append(cur)
    return out


def _strip_pts(points, th, closed=False):
    """Triangle-strip vertices that give a polyline a thickness `th`, with
    mitred corners. A closed one wraps around."""
    n = len(points)
    out = []
    for k in range(n):
        prev = points[(k - 1) % n] if (closed or k > 0) else None
        nxt = points[(k + 1) % n] if (closed or k < n - 1) else None
        px, py = points[k]
        d1 = _unit(px - prev[0], py - prev[1]) if prev else None
        d2 = _unit(nxt[0] - px, nxt[1] - py) if nxt else None
        d1 = d1 or d2
        d2 = d2 or d1
        n1, n2 = (-d1[1], d1[0]), (-d2[1], d2[0])
        mx, my = n1[0] + n2[0], n1[1] + n2[1]
        ln = math.hypot(mx, my)
        if ln < 1e-6:
            mx, my, ln = n1[0], n1[1], 1.0
        mx, my = mx / ln, my / ln
        k_len = 1.0 / max(0.5, mx * n1[0] + my * n1[1])
        out += [(px + mx * th * 0.5 * k_len, py + my * th * 0.5 * k_len),
                (px - mx * th * 0.5 * k_len, py - my * th * 0.5 * k_len)]
    if closed:
        out += out[:2]
    return out


def _add_all(s, centre=(0.0, 0.0)):
    """Add an element for every mapping of the active tab's controller and
    bank that has none yet, in rows below what is already there. Returns
    how many were added."""
    t = _active_tab(s)
    if t is None or t.lock:
        return 0
    dflt = _default_colors()
    used = {e.mapping for e in s.vis_elems if e.tab == t.uid and e.mapping}
    low = min([e.y for e in s.vis_elems if e.tab == t.uid] or [0.0])
    n = 0
    top = low - 100.0 if used else 0.0
    for m in s.mappings:
        if m.name in used:
            continue
        if t.device and t.device not in _mapping_devices(m):
            continue
        if t.bank and m.bank not in (0, t.bank):
            continue
        e = s.vis_elems.add()
        _apply_defaults(e, dflt)
        e.tab, e.mapping, e.name = t.uid, m.name, m.name
        e.x = (n % 6) * 100.0
        e.y = top - (n // 6) * 100.0
        n += 1
    return n


# --------------------------------------------------------------------------
# Drawing
# --------------------------------------------------------------------------

_sh = {}


def _shader(kind):
    """A built-in shader; the names changed between Blender versions."""
    entry = _sh.get(kind)
    if entry is None:
        names = {"flat": ("UNIFORM_COLOR", "2D_UNIFORM_COLOR"),
                 "image": ("IMAGE_COLOR", "2D_IMAGE_COLOR", "IMAGE",
                           "2D_IMAGE")}[kind]
        for n in names:
            try:
                entry = (gpu.shader.from_builtin(n), "COLOR" in n)
                break
            except Exception:  # noqa: BLE001
                continue
        _sh[kind] = entry
    if entry is None:
        raise RuntimeError("no %s shader" % kind)
    return entry


def _fan(points, color):
    sh, _ = _shader("flat")
    batch = batch_for_shader(sh, "TRI_FAN", {"pos": points})
    sh.bind()
    sh.uniform_float("color", color)
    batch.draw(sh)


def _quad(x0, y0, x1, y1, color):
    _fan(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), color)


def _frame(x0, y0, x1, y1, color, t=1.0):
    _quad(x0, y0, x1, y0 + t, color)
    _quad(x0, y1 - t, x1, y1, color)
    _quad(x0, y0 + t, x0 + t, y1 - t, color)
    _quad(x1 - t, y0 + t, x1, y1 - t, color)


def _ellipse(cx, cy, rx, ry, color, n=40):
    pts = [(cx, cy)] + [(cx + rx * math.cos(2 * math.pi * k / n),
                         cy + ry * math.sin(2 * math.pi * k / n))
                        for k in range(n + 1)]
    _fan(pts, color)


def _text(x, y, txt, color, size=_FONT):
    blf.size(0, size)
    blf.position(0, x, y, 0)
    blf.color(0, *color)
    blf.draw(0, txt)


def _text_mid(cx, cy, txt, color, size=_FONT):
    """Text centred both ways on (cx, cy)."""
    blf.size(0, size)
    w, h = blf.dimensions(0, txt)
    _text(cx - w * 0.5, cy - h * 0.5, txt, color, size)


def _text_centred(cx, y, txt, color, size=_FONT):
    blf.size(0, size)
    w = blf.dimensions(0, txt)[0]
    _text(cx - w * 0.5, y, txt, color, size)


def _image(img, x0, y0, x1, y1, alpha):
    sh, has_color = _shader("image")
    tex = gpu.texture.from_image(img)
    batch = batch_for_shader(
        sh, "TRI_FAN",
        {"pos": ((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
         "texCoord": ((0, 0), (1, 0), (1, 1), (0, 1))})
    sh.bind()
    sh.uniform_sampler("image", tex)
    if has_color:
        sh.uniform_float("color", (1.0, 1.0, 1.0, alpha))
    batch.draw(sh)


def _mix(a, b, t):
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def _strip(points, color):
    sh, _ = _shader("flat")
    batch = batch_for_shader(sh, "TRI_STRIP", {"pos": points})
    sh.bind()
    sh.uniform_float("color", color)
    batch.draw(sh)


def _unit(dx, dy):
    ln = math.hypot(dx, dy) or 1.0
    return dx / ln, dy / ln


def _stroke(pts, th, col, dash, closed):
    """Draw a polyline with a thickness and a line style."""
    pat = _dash_pattern(dash, th)
    if pat is None:
        _strip(_strip_pts(pts, th, closed), col)
        return
    path = pts + [pts[0]] if closed else pts
    for piece in _dash_split(path, *pat):
        if len(piece) >= 2:
            _strip(_strip_pts(piece, th, False), col)


def _draw_box(e, v2d, selected):
    scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
    pts = [tuple(v2d.view_to_region(x, y, clip=False))
           for x, y in _outline(e)]
    gpu.state.blend_set("ALPHA")
    if e.use_fill:
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        _fan([(cx, cy)] + pts + [pts[0]],
             (*tuple(e.fill_color), e.fill_opacity))
    if e.thickness > 0.0:
        _stroke(pts, max(1.0, e.thickness * scale),
                (*tuple(e.line_color), 1.0), e.dash, closed=True)
    ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
    bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
    _draw_selection(selected, min(ax, bx), min(ay, by), max(ax, bx),
                    max(ay, by))


def _draw_line(e, v2d, selected):
    scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
    pts = [tuple(v2d.view_to_region(x, y, clip=False))
           for x, y in _line_points(e)]
    th = max(1.0, e.thickness * scale)
    col = (*tuple(e.line_color), 1.0)
    head = max(8.0, th * 3.5)
    heads = []
    if e.arrow in ("END", "BOTH"):
        d = _unit(pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1])
        heads.append((pts[-1], d))
        pts[-1] = (pts[-1][0] - d[0] * head * 0.8,
                   pts[-1][1] - d[1] * head * 0.8)
    if e.arrow in ("START", "BOTH"):
        d = _unit(pts[0][0] - pts[1][0], pts[0][1] - pts[1][1])
        heads.append((pts[0], d))
        pts[0] = (pts[0][0] - d[0] * head * 0.8, pts[0][1] - d[1] * head * 0.8)
    gpu.state.blend_set("ALPHA")
    _stroke(pts, th, col, e.dash, closed=False)
    for (tip, d) in heads:
        bx, by = tip[0] - d[0] * head, tip[1] - d[1] * head
        wx, wy = -d[1] * head * 0.5, d[0] * head * 0.5
        _fan([tip, (bx + wx, by + wy), (bx - wx, by - wy)], col)
    if selected:
        orange = (1.0, 0.65, 0.2, 1.0)
        for name, (hx, hy) in _line_handles(e).items():
            rx, ry = v2d.view_to_region(hx, hy, clip=False)
            r = 5.0 if name != "BEND" else 4.0
            _quad(rx - r - 1, ry - r - 1, rx + r + 1, ry + r + 1,
                  (0.1, 0.1, 0.1, 1.0))
            _quad(rx - r, ry - r, rx + r, ry + r,
                  orange if name != "BEND" else (1.0, 1.0, 1.0, 1.0))


def _draw_elem(sc, s, e, v2d, selected, editing=False):
    if e.kind == "LINE":
        _draw_line(e, v2d, selected)
        return
    if e.kind == "BOX":
        _draw_box(e, v2d, selected)
        return
    v, in_bank, found = _elem_state(sc, s, e)
    ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
    bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
    x0, x1 = sorted((ax, bx))
    y0, y1 = sorted((ay, by))
    dim = not in_bank
    k = _DIM if dim else 1.0
    gpu.state.blend_set("ALPHA")
    if e.kind == "TEXT":
        _draw_text_elem(e, x0, y0, x1, y1, _ed if editing else None)
        _draw_selection(selected, x0, y0, x1, y1)
        return
    if e.shape != "NONE":
        fill, edge = _elem_colors(e, v)
        if e.shape == "CIRCLE":
            cx, cy, rx, ry = (x0 + x1) * .5, (y0 + y1) * .5, \
                (x1 - x0) * .5, (y1 - y0) * .5
            _ellipse(cx, cy, rx, ry, (*edge, k))
            _ellipse(cx, cy, max(rx - 1.5, 0), max(ry - 1.5, 0), (*fill, k))
        else:
            _quad(x0, y0, x1, y1, (*edge, k))
            _quad(x0 + 1.5, y0 + 1.5, x1 - 1.5, y1 - 1.5, (*fill, k))
    gpu.state.blend_set("ALPHA_PREMULT")
    for layer in e.layers:
        a = _layer_alpha(layer, v, dim)
        if a <= 0.0:
            continue
        img = vis_image(layer.image)
        if img is None:
            continue
        r = (x0, y0, x1, y1)
        if layer.fit:
            r = _fit_rect(x0, y0, x1, y1, img.size[0], img.size[1])
        _image(img, *r, a)
    gpu.state.blend_set("ALPHA")
    if e.kind == "INPUT" and (editing or (e.show_label and e.name)):
        txt = _ed["buf"] if editing else e.name
        cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        _text_mid(cx, cy, txt, (0.85, 0.85, 0.88, k))
        if editing:
            blf.size(0, _FONT)
            left = cx - blf.dimensions(0, txt)[0] * 0.5
            px = left + blf.dimensions(0, txt[:_ed["cur"]])[0]
            _quad(px, cy - 9, px + 1.5, cy + 9, (1.0, 1.0, 1.0, 1.0))
            _frame(x0, y0, x1, y1, (1.0, 0.65, 0.2, 0.9), 1.0)
    if not found and e.mapping:
        _text_mid(x1 - 8, y1 - 8, "?", (1, 0.4, 0.3, 1))
    _draw_selection(selected, x0, y0, x1, y1)


def _draw_selection(selected, x0, y0, x1, y1):
    if selected:
        _frame(x0 - 2, y0 - 2, x1 + 2, y1 + 2, (1.0, 0.65, 0.2, 1.0), 2.0)
        _quad(x1 - 8, y0 - 2, x1 + 4, y0 + 10, (1.0, 0.65, 0.2, 1.0))


def _draw_text_elem(e, x0, y0, x1, y1, edit=None):
    """A label or text block: wrapped to the box, from its top edge. While
    it is being edited (`edit`) the typed text and a caret are shown."""
    scale = (x1 - x0) / e.w if e.w > 0 else 1.0
    size = max(6.0, e.font_size * scale)

    def measure(t):
        blf.size(0, size)
        return blf.dimensions(0, t)[0]

    buf = edit["buf"] if edit else _norm(e.text)
    ranges = _wrap_ranges(buf, x1 - x0, measure)
    col = (*tuple(e.text_color), 1.0)
    ck, co = _caret_line(ranges, edit["cur"]) if edit else (-1, 0)
    if edit:
        _quad(x0, y0, x1, y1, (0.0, 0.0, 0.0, 0.35))
        _frame(x0, y0, x1, y1, (1.0, 0.65, 0.2, 0.9), 1.0)
    y = y1 - size
    for k, (a, b) in enumerate(ranges):
        line = buf[a:b]
        w = measure(line)
        x = (x0 if e.align == "LEFT" else
             x1 - w if e.align == "RIGHT" else (x0 + x1 - w) * 0.5)
        _text(x, y, line, col, size)
        if k == ck:
            cx = x + measure(buf[a:a + co])
            _quad(cx, y - size * 0.2, cx + 1.5, y + size * 0.95,
                  (1.0, 1.0, 1.0, 1.0))
        y -= size * 1.3


def _draw_grid(v2d, w, h):
    vx0, vy0 = v2d.region_to_view(0, 0)
    vx1, vy1 = v2d.region_to_view(w, h)
    step = 50.0
    while (vx1 - vx0) / step > 40:
        step *= 2.0
    col = (1.0, 1.0, 1.0, 0.045)
    x = math.floor(vx0 / step) * step
    n = 0
    while x <= vx1 and n < 120:
        rx, _ = v2d.view_to_region(x, 0, clip=False)
        _quad(rx - 0.5, 0, rx + 0.5, h, col)
        x += step
        n += 1
    y = math.floor(vy0 / step) * step
    n = 0
    while y <= vy1 and n < 120:
        _, ry = v2d.view_to_region(0, y, clip=False)
        _quad(0, ry - 0.5, w, ry + 0.5, col)
        y += step
        n += 1
    ox, oy = v2d.view_to_region(0, 0, clip=False)
    _quad(ox - 0.5, 0, ox + 0.5, h, (1.0, 1.0, 1.0, 0.09))
    _quad(0, oy - 0.5, w, oy + 0.5, (1.0, 1.0, 1.0, 0.09))


def _draw_tabs(s, w, h):
    tabs, plus, chips = _layout(w, h, s)
    for i, x0, y0, x1, y1 in tabs:
        t = s.vis_tabs[i]
        on = i == s.vis_active_tab
        base = _bank_color(s, t.bank) if t.bank else (0.45, 0.45, 0.5)
        _quad(x0, y0, x1, y1, (*_mix((0.16, 0.16, 0.18), base, 0.55 if on
                                     else 0.25), 1.0))
        if on:
            _quad(x0, y0, x1, y0 + 3, (*base, 1.0))
        tx = x0 + 9
        if t.bank:
            _quad(x0 + 6, y0 + 7, x0 + 16, y1 - 7, (*base, 1.0))
            tx = x0 + 21
        _text(tx, y0 + 7, t.name, (0.95, 0.95, 0.97, 1.0 if on else 0.7))
        if t.lock:                              # a small padlock
            lc = (0.95, 0.95, 0.97, 1.0 if on else 0.7)
            _quad(x1 - 15, y0 + 6, x1 - 6, y0 + 14, lc)
            _frame(x1 - 14, y0 + 13, x1 - 7, y0 + 19, lc, 1.5)
    _quad(*plus[:2], *plus[2:], (0.16, 0.16, 0.18, 1.0))
    _text_centred((plus[0] + plus[2]) * 0.5, plus[1] + 6, "+",
                  (0.9, 0.9, 0.92, 1.0))
    for b, x0, y0, x1, y1 in chips:
        on = b == s.active_bank
        muted = bool(s.muted_banks & (1 << (b - 1)))
        col = _bank_color(s, b)
        a = 0.45 if muted else 1.0
        _quad(x0, y0, x1, y1, (*_mix((0.14, 0.14, 0.16), col,
                                     0.5 if on else 0.18), 1.0))
        _quad(x0, y0, x0 + 8, y1, (*col, a))
        if on:
            _frame(x0, y0, x1, y1, (*col, 1.0), 2.0)
        _text(x0 + 14, y0 + 7, _bank_name(s, b),
              (0.95, 0.95, 0.97, 0.45 if muted else 1.0))


@_guarded("the controller view")
def _draw_view():
    sp = bpy.context.space_data
    if sp is None or getattr(sp, "tree_type", "") != TREE_ID:
        return
    region = bpy.context.region
    if region is None or region.type != "WINDOW":
        return
    sc = bpy.context.scene
    s = sc.joydriver
    w, h = region.width, region.height
    v2d = region.view2d
    try:
        gpu.state.blend_set("NONE")
        _quad(0, 0, w, h, (0.105, 0.105, 0.115, 1.0))
        gpu.state.blend_set("ALPHA")
        if s.vis_grid:
            _draw_grid(v2d, w, h)
        uid = _tab_uid(s)
        sel = s.vis_active_elem
        shown = 0
        for i, e in enumerate(s.vis_elems):
            if e.tab == uid:
                _draw_elem(sc, s, e, v2d, i == sel,
                           _ed["on"] and i == _ed["idx"])
                shown += 1
        if shown == 0:
            _text_centred(w * 0.5, h * 0.5,
                          "Empty tab: open the sidebar (N) and add elements",
                          (0.7, 0.7, 0.75, 0.8))
        _draw_tabs(s, w, h)
        if _ed["on"]:
            _text(10, 44, "Editing: Esc cancels, click outside to finish, "
                  + ("Enter = new line, Ctrl+Enter finishes"
                     if _ed["multi"] else "Enter finishes"),
                  (1.0, 0.8, 0.4, 1.0))
        err = _rt.get("vis_err", "")
        if err:
            _text(10, 44, err, (1.0, 0.45, 0.35, 1.0))
    finally:
        gpu.state.blend_set("NONE")


# --------------------------------------------------------------------------
# The editor type
# --------------------------------------------------------------------------

class JOYDRIVER_VisualTree(NodeTree):
    """The controller view of BlendJoy"""
    bl_idname = TREE_ID
    bl_label = "BlendJoyMIDI"
    bl_icon = "MONKEY"


def _is_view(context):
    sp = context.space_data
    return (sp is not None and sp.type == "NODE_EDITOR"
            and getattr(sp, "tree_type", "") == TREE_ID)


def _view_centre(context):
    """The middle of what the view shows, in view space."""
    r = context.region
    if r is not None and r.type == "WINDOW":
        try:
            return tuple(r.view2d.region_to_view(r.width * 0.5,
                                                 r.height * 0.5))
        except Exception:  # noqa: BLE001
            pass
    return (0.0, 0.0)


# --------------------------------------------------------------------------
# Operators
# --------------------------------------------------------------------------

class JOYDRIVER_OT_view_open(Operator):
    bl_idname = "joydriver.view_open"
    bl_label = "Open Controller View"
    bl_description = ("Open the controller view in a new window. You can "
                      "also pick it from any editor's Editor Type menu "
                      "(the monkey icon)")

    new_window: BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        wm = context.window_manager
        area = context.area
        if self.new_window:
            before = {w.as_pointer() for w in wm.windows}
            bpy.ops.wm.window_new()
            fresh = [w for w in wm.windows if w.as_pointer() not in before]
            if fresh:
                areas = list(fresh[0].screen.areas)
                area = max(areas, key=lambda a: a.width * a.height)
        try:
            area.ui_type = TREE_ID
        except Exception:  # noqa: BLE001
            try:
                area.type = "NODE_EDITOR"
                area.spaces.active.tree_type = TREE_ID
            except Exception as e:  # noqa: BLE001
                self.report({"ERROR"}, "Could not open the view: %s" % e)
                return {"CANCELLED"}
        return {"FINISHED"}


class JOYDRIVER_OT_vis_item(Operator):
    bl_idname = "joydriver.vis_item"
    bl_label = "Edit View List"
    bl_options = {"REGISTER", "UNDO"}

    kind: EnumProperty(items=[("TAB", "Tab", ""), ("ELEM", "Element", ""),
                              ("LAYER", "Picture", "")],
                       options={"HIDDEN"})
    action: EnumProperty(items=[("ADD", "Add", "Add a new one"),
                                ("REMOVE", "Remove", "Remove the selected one"),
                                ("DUP", "Duplicate", "Duplicate the "
                                                     "selected one"),
                                ("UP", "Move Up", "Move up"),
                                ("DOWN", "Move Down", "Move down")],
                         options={"HIDDEN"})

    @classmethod
    def description(cls, context, props):
        names = {"TAB": "tab", "ELEM": "element", "LAYER": "picture"}
        verbs = {"ADD": "Add a new", "REMOVE": "Remove the selected",
                 "DUP": "Duplicate the selected", "UP": "Move up the selected",
                 "DOWN": "Move down the selected"}
        return "%s %s" % (verbs.get(props.action, ""),
                          names.get(props.kind, ""))

    def execute(self, context):
        s = context.scene.joydriver
        if self.kind == "TAB":
            msg = _tab_action(s, self.action)
        elif self.kind == "ELEM":
            msg = _elem_action(s, self.action, _view_centre(context))
        else:
            msg = _layer_action(s, self.action)
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_vis_add_all(Operator):
    bl_idname = "joydriver.vis_add_all"
    bl_label = "Add Element per Mapping"
    bl_description = ("Add an element for every mapping that has none in "
                      "this tab (only those of the tab's controller and "
                      "bank, when it has them)")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.joydriver
        if _tab_locked(s):
            self.report({"WARNING"}, _LOCKED)
            return {"CANCELLED"}
        n = _add_all(s, _view_centre(context))
        self.report({"INFO"}, "%d element(s) added" % n)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_vis_add_text(Operator):
    bl_idname = "joydriver.vis_add_text"
    bl_label = "Add Text"
    bl_description = "Add a label or a block of text to this tab"
    bl_options = {"REGISTER", "UNDO"}

    block: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        return ("Add a block of text (wraps to its box) to this tab"
                if props.block else "Add a one-line label to this tab")

    def execute(self, context):
        msg = _add_text(context.scene.joydriver, _view_centre(context),
                        self.block)
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_vis_add_image(Operator):
    bl_idname = "joydriver.vis_add_image"
    bl_label = "Add Image"
    bl_description = ("Add a picture to this tab that does not react to "
                      "input (a background, a logo, a drawing)")
    bl_options = {"REGISTER", "UNDO"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_image: BoolProperty(default=True, options={"HIDDEN"})
    filter_glob: StringProperty(default="*.png;*.jpg;*.jpeg;*.svg",
                                options={"HIDDEN"})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if not self.filepath:
            return {"CANCELLED"}
        msg = _add_image(context.scene.joydriver, self.filepath,
                         _view_centre(context))
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_copy_element_driver(Operator):
    bl_idname = "joydriver.copy_element_driver"
    bl_label = "Copy as New Driver"
    bl_description = ("Copy this element's input as a driver. Then "
                      "right-click any property and choose 'Paste Joystick "
                      "Driver: <name>' (Blender's own Paste Driver does not "
                      "know about it)")

    @classmethod
    def poll(cls, context):
        s = context.scene.joydriver
        i = s.vis_active_elem
        return 0 <= i < len(s.vis_elems) and bool(s.vis_elems[i].mapping)

    def execute(self, context):
        s = context.scene.joydriver
        e = s.vis_elems[s.vis_active_elem]
        k = next((k for k, m in enumerate(s.mappings)
                  if m.name == e.mapping), -1)
        if k < 0:
            self.report({"WARNING"}, "'%s' is not a mapping any more"
                        % e.mapping)
            return {"CANCELLED"}
        s.active_index = k
        carrier = _carrier()
        if e.mapping not in carrier:
            carrier[e.mapping] = _rt["out"].get(
                (context.scene.name, e.mapping), 0.0)
        _rt["copied_driver"] = e.mapping
        context.window_manager.clipboard = _driver_path(e.mapping)
        self.report({"INFO"}, "Copied the driver for '%s'. Right-click a "
                    "property and choose 'Paste Joystick Driver: %s'"
                    % (e.mapping, e.mapping))
        return {"FINISHED"}


class JOYDRIVER_MT_view_elem(Menu):
    bl_idname = "JOYDRIVER_MT_view_elem"
    bl_label = "Controller Element"

    def draw(self, context):
        layout = self.layout
        s = context.scene.joydriver
        i = s.vis_active_elem
        if 0 <= i < len(s.vis_elems) and s.vis_elems[i].mapping:
            layout.operator("joydriver.copy_element_driver", icon="DRIVER")
            layout.separator()
        for action, text, icon in (("DUP", "Duplicate", "DUPLICATE"),
                                   ("REMOVE", "Remove", "X")):
            row = layout.row()
            row.enabled = not _tab_locked(s)
            op = row.operator("joydriver.vis_item", text=text, icon=icon)
            op.kind, op.action = "ELEM", action


class JOYDRIVER_OT_view_edit_text(Operator):
    bl_idname = "joydriver.view_edit_text"
    bl_label = "Edit Text"
    bl_description = ("Edit a label or text block right in the view "
                      "(double-click)")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        s = context.scene.joydriver
        v2d = context.region.view2d
        scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                    - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
        i = _hit_elem(s, _tab_uid(s),
                      *v2d.region_to_view(event.mouse_region_x,
                                          event.mouse_region_y),
                      tol=8.0 / scale)
        if i < 0 or s.vis_elems[i].kind not in ("TEXT", "INPUT"):
            return {"PASS_THROUGH"}
        s.vis_active_elem = i
        if _tab_locked(s):
            self.report({"WARNING"}, _LOCKED)
            return {"FINISHED"}
        e = s.vis_elems[i]
        buf = _norm(e.text) if e.kind == "TEXT" else e.name
        _ed.update(on=True, idx=i, buf=buf, cur=len(buf),
                   multi=e.kind == "TEXT")
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {"RUNNING_MODAL"}

    def _finish(self, context, commit):
        s = context.scene.joydriver
        i = _ed["idx"]
        if commit and 0 <= i < len(s.vis_elems) and not _tab_locked(s):
            e = s.vis_elems[i]
            if e.kind == "TEXT":
                e.text = _ed["buf"].replace("\n", "\\n")
                e.name = _ed["buf"].replace("\n", " ")
            else:
                e.name = _ed["buf"]
        _ed.update(on=False, idx=-1)
        vis_dirty()
        if context.area is not None:
            context.area.tag_redraw()

    def cancel(self, context):
        self._finish(context, False)

    def modal(self, context, event):
        s = context.scene.joydriver
        i = _ed["idx"]
        if not (0 <= i < len(s.vis_elems)):
            self._finish(context, False)
            return {"CANCELLED"}
        if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE", "MIDDLEMOUSE",
                          "WHEELUPMOUSE", "WHEELDOWNMOUSE", "TRACKPADPAN",
                          "TRACKPADZOOM"}:
            return {"PASS_THROUGH"}
        if event.type in {"LEFTMOUSE", "RIGHTMOUSE"}:
            if event.value == "PRESS":
                v2d = context.region.view2d
                e = s.vis_elems[i]
                ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
                bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
                mx, my = event.mouse_region_x, event.mouse_region_y
                if not (min(ax, bx) <= mx <= max(ax, bx)
                        and min(ay, by) <= my <= max(ay, by)):
                    self._finish(context, True)
                    return {"FINISHED"}
            return {"RUNNING_MODAL"}
        if event.value in {"PRESS"}:
            buf, cur, action = _edit_key(
                _ed["buf"], _ed["cur"], event.type, event.unicode or "",
                event.ctrl, _ed["multi"], context.window_manager.clipboard)
            _ed["buf"], _ed["cur"] = buf, cur
            if action:
                self._finish(context, action == "COMMIT")
                return {"FINISHED" if action == "COMMIT" else "CANCELLED"}
        context.area.tag_redraw()
        return {"RUNNING_MODAL"}


def _def_props():
    props = {}
    labels = {"color": "Positive", "color_rest": "Rest",
              "color_neg": "Negative", "color_max": "Maximum",
              "color_min": "Minimum"}
    for k in _COLOR_SLOTS:
        props["def_" + k] = FloatVectorProperty(
            name=labels[k], subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
            default=_FACTORY[k])
    for k in _USE_SLOTS:
        props["def_" + k] = BoolProperty(
            name=labels["color_" + k[4:]], default=_FACTORY[k],
            description="New elements use their own colour for this slot")
    return props


def _draw_default_colors(layout, p):
    c = layout.column(align=True)
    for use, color in (("def_use_rest", "def_color_rest"),
                       (None, "def_color"),
                       ("def_use_neg", "def_color_neg"),
                       ("def_use_max", "def_color_max"),
                       ("def_use_min", "def_color_min")):
        row = c.row(align=True)
        if use:
            row.prop(p, use, text="")
        else:
            row.label(text="", icon="BLANK1")
        sub = row.row(align=True)
        sub.active = True if not use else bool(getattr(p, use))
        sub.prop(p, color)


class JOYDRIVER_Prefs(AddonPreferences):
    bl_idname = __package__
    __annotations__ = _def_props()

    def draw(self, context):
        layout = self.layout
        layout.label(text="Default colours for new buttons in the "
                     "controller view")
        _draw_default_colors(layout, self)
        layout.operator("joydriver.vis_colors_reset", icon="LOOP_BACK")


class JOYDRIVER_OT_vis_colors_apply(Operator):
    bl_idname = "joydriver.vis_colors_apply"
    bl_label = "Apply Default Colours"
    bl_description = ("Give the default colour set to the input elements of "
                      "this tab, or of every tab. Locked tabs are skipped")
    bl_options = {"REGISTER", "UNDO"}

    all_tabs: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        n = _apply_to_elements(context.scene.joydriver, self.all_tabs)
        vis_dirty()
        self.report({"INFO"}, "%d element(s) recoloured" % n)
        return {"FINISHED"}


class JOYDRIVER_OT_vis_colors_from_element(Operator):
    bl_idname = "joydriver.vis_colors_from_element"
    bl_label = "Use Selected Element's Colours"
    bl_description = ("Make the colours of the selected input element the "
                      "default colour set for new elements")

    @classmethod
    def poll(cls, context):
        s = context.scene.joydriver
        i = s.vis_active_elem
        return (0 <= i < len(s.vis_elems) and s.vis_elems[i].kind == "INPUT"
                and _prefs() is not None)

    def execute(self, context):
        s = context.scene.joydriver
        e = s.vis_elems[s.vis_active_elem]
        p = _prefs()
        for k in _COLOR_SLOTS + _USE_SLOTS:
            setattr(p, "def_" + k, getattr(e, k))
        self.report({"INFO"}, "Default colours set from '%s'" % e.name)
        return {"FINISHED"}


class JOYDRIVER_OT_vis_colors_reset(Operator):
    bl_idname = "joydriver.vis_colors_reset"
    bl_label = "Reset Default Colours"
    bl_description = "Go back to the factory colour set"

    def execute(self, context):
        p = _prefs()
        if p is not None:
            for k, v in _FACTORY.items():
                setattr(p, "def_" + k, v)
        return {"FINISHED"}


class JOYDRIVER_OT_vis_add_box(Operator):
    bl_idname = "joydriver.vis_add_box"
    bl_label = "Add Box"
    bl_description = ("Add a box to this tab. It can be an ellipse, have "
                      "rounded corners, a fill colour and a dotted outline")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        msg = _add_box(context.scene.joydriver, _view_centre(context))
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_vis_add_line(Operator):
    bl_idname = "joydriver.vis_add_line"
    bl_label = "Add Line"
    bl_description = "Add a line, an arrow or a curve to this tab"
    bl_options = {"REGISTER", "UNDO"}

    style: EnumProperty(items=[("LINE", "Line", ""), ("ARROW", "Arrow", "")],
                        options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        msg = _add_line(context.scene.joydriver, _view_centre(context),
                        self.style)
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_bank_edit(Operator):
    bl_idname = "joydriver.bank_edit"
    bl_label = "Bank"
    bl_description = "Rename a bank and change its colour"
    bl_options = {"REGISTER", "UNDO"}

    bank: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    name: StringProperty(name="Name")
    color: FloatVectorProperty(name="Colour", subtype="COLOR_GAMMA", size=3,
                               min=0.0, max=1.0, default=(0.6, 0.6, 0.62))

    def invoke(self, context, event):
        info = _bank_entry(context.scene.joydriver, self.bank)
        if info is None:
            return {"CANCELLED"}
        self.name = info.name
        self.color = tuple(info.color)
        return context.window_manager.invoke_props_dialog(self, width=260)

    def draw(self, context):
        self.layout.prop(self, "name", placeholder="Bank %d" % self.bank)
        self.layout.prop(self, "color")

    def execute(self, context):
        info = _bank_entry(context.scene.joydriver, self.bank)
        if info is not None:
            info.name = self.name
            info.color = self.color
            vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_tab_edit(Operator):
    bl_idname = "joydriver.tab_edit"
    bl_label = "Tab"
    bl_description = "Rename a tab and link it to a bank or controller"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    name: StringProperty(name="Name")
    bank: IntProperty(name="Bank", min=0)
    device: IntProperty(name="Device", min=0)

    def invoke(self, context, event):
        s = context.scene.joydriver
        if not 0 <= self.index < len(s.vis_tabs):
            return {"CANCELLED"}
        t = s.vis_tabs[self.index]
        if t.lock:
            self.report({"WARNING"}, _LOCKED)
            return {"CANCELLED"}
        self.name, self.bank, self.device = t.name, t.bank, t.device
        return context.window_manager.invoke_props_dialog(self, width=260)

    def draw(self, context):
        self.layout.prop(self, "name")
        self.layout.prop(self, "bank")
        self.layout.prop(self, "device")

    def execute(self, context):
        s = context.scene.joydriver
        if 0 <= self.index < len(s.vis_tabs):
            t = s.vis_tabs[self.index]
            t.name, t.bank, t.device = self.name, self.bank, self.device
            vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_view_press(Operator):
    bl_idname = "joydriver.view_press"
    bl_label = "Controller View Click"
    bl_options = {"REGISTER", "UNDO", "BLOCKING"}

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        sc = context.scene
        s = sc.joydriver
        region = context.region
        mx, my = event.mouse_region_x, event.mouse_region_y
        what, n = _hit_ui(region.width, region.height, s, mx, my)
        if what == "TAB":
            s.vis_active_tab = n
            t = s.vis_tabs[n]
            if s.vis_follow_bank and t.bank:
                _set_bank(sc, t.bank)
            s.vis_active_elem = -1
            context.area.tag_redraw()
            return {"FINISHED"}
        if what == "PLUS":
            _tab_action(s, "ADD")
            context.area.tag_redraw()
            return {"FINISHED"}
        if what == "BANK":
            _set_bank(sc, n)
            context.area.tag_redraw()
            return {"FINISHED"}
        v2d = region.view2d
        uid = _tab_uid(s)
        sel = s.vis_active_elem
        locked = _tab_locked(s)
        self._mode = ""
        scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                    - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
        if (not locked and 0 <= sel < len(s.vis_elems)
                and s.vis_elems[sel].tab == uid):
            e = s.vis_elems[sel]
            if e.kind == "LINE":
                for name, (hx, hy) in _line_handles(e).items():
                    rx, ry = v2d.view_to_region(hx, hy, clip=False)
                    if abs(mx - rx) <= 9 and abs(my - ry) <= 9:
                        self._mode = "H_" + name
                        self._idx = sel
                        break
            else:
                ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
                bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
                hx, hy = max(ax, bx), min(ay, by)
                if hx - 10 <= mx <= hx + 5 and hy - 5 <= my <= hy + 10:
                    self._mode = "RESIZE"
                    self._idx = sel
        if not self._mode:
            i = _hit_elem(s, uid, *v2d.region_to_view(mx, my),
                          tol=8.0 / scale)
            if i < 0:
                s.vis_active_elem = -1
                context.area.tag_redraw()
                return {"PASS_THROUGH"}
            s.vis_active_elem = i
            if locked:                  # a locked layout: select only
                context.area.tag_redraw()
                return {"FINISHED"}
            self._mode = "MOVE"
            self._idx = i
        e = s.vis_elems[self._idx]
        self._start = tuple(v2d.region_to_view(mx, my))
        self._orig = (e.x, e.y, e.w, e.h, e.x2, e.y2, e.bend)
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        s = context.scene.joydriver
        if self._idx >= len(s.vis_elems):
            return {"CANCELLED"}
        e = s.vis_elems[self._idx]
        if event.type in {"ESC", "RIGHTMOUSE"}:
            e.x, e.y, e.w, e.h, e.x2, e.y2, e.bend = self._orig
            context.area.tag_redraw()
            return {"CANCELLED"}
        if event.type == "LEFTMOUSE" and event.value == "RELEASE":
            return {"FINISHED"}
        if event.type == "MOUSEMOVE":
            r = context.region
            vx, vy = r.view2d.region_to_view(event.mouse_region_x,
                                             event.mouse_region_y)
            step = 0.0 if event.alt else s.vis_snap
            ox, oy, ow, oh, ox2, oy2, obend = self._orig
            dx, dy = vx - self._start[0], vy - self._start[1]
            if self._mode == "MOVE":
                e.x, e.y = _snap(ox + dx, step), _snap(oy + dy, step)
                if e.kind == "LINE":
                    e.x2, e.y2 = ox2 + (e.x - ox), oy2 + (e.y - oy)
            elif self._mode == "H_START":
                e.x, e.y = _snap(vx, step), _snap(vy, step)
            elif self._mode == "H_END":
                e.x2, e.y2 = _snap(vx, step), _snap(vy, step)
            elif self._mode == "H_BEND":
                e.bend = _snap(_bend_for(e, vx, vy), step)
            else:
                nw = max(4.0, _snap(ow + dx, step))
                nh = max(4.0, _snap(oh - dy, step))
                if event.shift and ow > 0:
                    nh = max(4.0, nw * oh / ow)
                e.w, e.h = nw, nh
                e.y = oy + oh - nh                  # the top edge stays put
            context.area.tag_redraw()
        return {"RUNNING_MODAL"}


class JOYDRIVER_OT_view_rmb(Operator):
    bl_idname = "joydriver.view_rmb"
    bl_label = "Controller View Right-Click"

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        s = context.scene.joydriver
        r = context.region
        what, n = _hit_ui(r.width, r.height, s, event.mouse_region_x,
                          event.mouse_region_y)
        if what == "TAB":
            bpy.ops.joydriver.tab_edit("INVOKE_DEFAULT", index=n)
            return {"FINISHED"}
        if what == "BANK":
            bpy.ops.joydriver.bank_edit("INVOKE_DEFAULT", bank=n)
            return {"FINISHED"}
        i = _hit_elem(s, _tab_uid(s),
                      *r.view2d.region_to_view(event.mouse_region_x,
                                               event.mouse_region_y))
        if i >= 0:
            s.vis_active_elem = i
            bpy.ops.wm.call_menu(name=JOYDRIVER_MT_view_elem.bl_idname)
            return {"FINISHED"}
        return {"PASS_THROUGH"}


# --------------------------------------------------------------------------
# Sidebar
# --------------------------------------------------------------------------

class JOYDRIVER_UL_vtabs(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        info = _bank_entry(data, item.bank) if item.bank else None
        if info is not None:
            sw = row.row(align=True)
            sw.scale_x = 0.3
            sw.prop(info, "color", text="")
        row.prop(item, "name", text="", emboss=False)
        row.prop(item, "lock", text="", emboss=False,
                 icon="LOCKED" if item.lock else "UNLOCKED")


class JOYDRIVER_UL_velems(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False)
        row.label(text=item.mapping if item.kind == "INPUT"
                  else item.kind.title())

    @_guarded("the element list", ([], []))
    def filter_items(self, context, data, propname):
        uid = _tab_uid(data)
        flags = [self.bitflag_filter_item if e.tab == uid else 0
                 for e in getattr(data, propname)]
        return flags, []


class JOYDRIVER_UL_vlayers(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        name = item.image.replace("\\", "/").rsplit("/", 1)[-1] or "(none)"
        row.label(text=name, icon="IMAGE_DATA")
        row.prop(item, "show", text="", emboss=False)


def _buttons(layout, kind):
    col = layout.column(align=True)
    for action, icon in (("ADD", "ADD"), ("REMOVE", "REMOVE"),
                         ("DUP", "DUPLICATE")):
        op = col.operator("joydriver.vis_item", icon=icon, text="")
        op.kind, op.action = kind, action
    col.separator()
    for action, icon in (("UP", "TRIA_UP"), ("DOWN", "TRIA_DOWN")):
        op = col.operator("joydriver.vis_item", icon=icon, text="")
        op.kind, op.action = kind, action
    return col


class _ViewPanel:
    bl_space_type = "NODE_EDITOR"
    bl_region_type = "UI"
    bl_category = "BlendJoyMIDI"

    @classmethod
    def poll(cls, context):
        return _is_view(context)


class JOYDRIVER_PT_vis_tabs(_ViewPanel, Panel):
    bl_label = "Tabs and Banks"
    bl_idname = "JOYDRIVER_PT_vis_tabs"

    @_guarded("a controller view panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.joydriver
        row = layout.row()
        row.template_list("JOYDRIVER_UL_vtabs", "", s, "vis_tabs", s,
                          "vis_active_tab", rows=3)
        _buttons(row, "TAB")
        t = _active_tab(s)
        if t is not None:
            layout.prop(t, "lock", icon="LOCKED" if t.lock else "UNLOCKED")
            col = layout.column()
            col.enabled = not t.lock
            col.prop(t, "name")
            col.prop(t, "bank")
            if t.bank:
                col.label(text="= " + _bank_name(s, t.bank))
            col.prop(t, "device")
        layout.prop(s, "vis_follow_bank")
        layout.separator()
        layout.label(text="Banks")
        col = layout.column(align=True)
        for b in range(1, max(1, s.bank_count) + 1):
            info = _bank_entry(s, b)
            row = col.row(align=True)
            if info is not None:
                sw = row.row(align=True)
                sw.scale_x = 0.5
                sw.prop(info, "color", text="")
                row.prop(info, "name", text="", placeholder="Bank %d" % b)
            else:
                row.label(text=_bank_name(s, b))
            row.operator("joydriver.bank_set", text="",
                         depress=(b == s.active_bank),
                         icon="RADIOBUT_ON" if b == s.active_bank
                         else "RADIOBUT_OFF").bank = b
            row.operator("joydriver.bank_duplicate", text="",
                         icon="DUPLICATE").bank = b


class JOYDRIVER_PT_vis_elems(_ViewPanel, Panel):
    bl_label = "Elements"
    bl_idname = "JOYDRIVER_PT_vis_elems"

    @_guarded("a controller view panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.joydriver
        row = layout.row()
        row.template_list("JOYDRIVER_UL_velems", "", s, "vis_elems", s,
                          "vis_active_elem", rows=4)
        _buttons(row, "ELEM")
        layout.operator("joydriver.vis_add_all", icon="PRESET_NEW")
        row = layout.row(align=True)
        row.operator("joydriver.vis_add_text", text="Label",
                     icon="FONT_DATA").block = False
        row.operator("joydriver.vis_add_text", text="Text Block",
                     icon="TEXT").block = True
        row.operator("joydriver.vis_add_image", text="Image",
                     icon="IMAGE_DATA")
        row = layout.row(align=True)
        for style, text in (("LINE", "Line"), ("ARROW", "Arrow")):
            row.operator("joydriver.vis_add_line", text=text,
                         icon="SORTSIZE").style = style
        row.operator("joydriver.vis_add_box", text="Box",
                     icon="MESH_PLANE")
        locked = _tab_locked(s)
        if locked:
            layout.label(text="This tab is locked", icon="LOCKED")
        i = s.vis_active_elem
        uid = _tab_uid(s)
        if not (0 <= i < len(s.vis_elems)) or s.vis_elems[i].tab != uid:
            layout.label(text="Select an element (click it in the view)")
            return
        e = s.vis_elems[i]
        col = layout.column()
        col.enabled = not locked
        if e.kind == "LINE":
            col.prop(e, "name")
            col.prop(e, "arrow")
            col.prop(e, "line_color")
            col.prop(e, "thickness")
            col.prop(e, "dash")
            col.prop(e, "bend")
            col.separator()
            col.prop(e, "x", text="Start X")
            col.prop(e, "y", text="Start Y")
            col.prop(e, "x2")
            col.prop(e, "y2")
            return
        if e.kind == "BOX":
            col.prop(e, "name")
            col.prop(e, "line_color")
            col.prop(e, "thickness")
            col.prop(e, "dash")
            col.prop(e, "use_fill")
            sub = col.column()
            sub.active = e.use_fill
            sub.prop(e, "fill_color")
            sub.prop(e, "fill_opacity")
            col.prop(e, "ellipse")
            sub = col.column()
            sub.active = not e.ellipse
            sub.prop(e, "corner")
            col.separator()
            col.prop(e, "x")
            col.prop(e, "y")
            col.prop(e, "w")
            col.prop(e, "h")
            return
        if e.kind == "TEXT":
            col.prop(e, "text")
            col.prop(e, "font_size")
            col.prop(e, "align")
            col.prop(e, "text_color")
            col.separator()
            col.prop(e, "x")
            col.prop(e, "y")
            col.prop(e, "w")
            col.prop(e, "h")
            return
        if e.kind == "INPUT":
            col.prop_search(e, "mapping", s, "mappings")
            tx = bpy.data.texts.get(_CARRIER_NAME)
            if e.mapping and tx is not None and e.mapping in tx:
                row = col.row()
                row.prop(tx, '["%s"]' % e.mapping, text="Driver Value")
                col.label(text="Right-click it: Copy as New Driver",
                          icon="INFO")
        col.prop(e, "name")
        if e.kind == "INPUT" and any(vis_image(ly.image) is not None
                                     for ly in e.layers if ly.image):
            row = col.row()
            row.enabled = False
            row.prop(e, "shape")
        else:
            col.prop(e, "shape")
        if e.kind == "IMAGE":
            col.separator()
            col.prop(e, "x")
            col.prop(e, "y")
            col.prop(e, "w")
            col.prop(e, "h")
            return
        box = col.box()
        box.label(text="Colours (tick a slot to use its own colour)")
        c = box.column(align=True)
        for use, color, text in (("use_rest", "color_rest", "Rest"),
                                 (None, "color", "Positive"),
                                 ("use_neg", "color_neg", "Negative"),
                                 ("use_max", "color_max", "Maximum"),
                                 ("use_min", "color_min", "Minimum")):
            row = c.row(align=True)
            if use:
                row.prop(e, use, text="")
            else:
                row.label(text="", icon="BLANK1")
            sub = row.row(align=True)
            sub.active = True if not use else bool(getattr(e, use))
            sub.prop(e, color, text=text)
        col.prop(e, "show_label")
        col.separator()
        col.prop(e, "x")
        col.prop(e, "y")
        col.prop(e, "w")
        col.prop(e, "h")


class JOYDRIVER_PT_vis_layers(_ViewPanel, Panel):
    bl_label = "Pictures"
    bl_idname = "JOYDRIVER_PT_vis_layers"
    bl_parent_id = "JOYDRIVER_PT_vis_elems"

    @classmethod
    def poll(cls, context):
        s = context.scene.joydriver
        i = s.vis_active_elem
        return (_is_view(context) and 0 <= i < len(s.vis_elems)
                and s.vis_elems[i].tab == _tab_uid(s))

    @_guarded("a controller view panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.joydriver
        e = s.vis_elems[s.vis_active_elem]
        row = layout.row()
        row.template_list("JOYDRIVER_UL_vlayers", "", e, "layers", e,
                          "active_layer", rows=3)
        _buttons(row, "LAYER")
        k = e.active_layer
        if not 0 <= k < len(e.layers):
            layout.label(text="Add a picture; later ones are drawn on top")
            return
        layer = e.layers[k]
        col = layout.column()
        col.enabled = not _tab_locked(s)
        col.prop(layer, "image")
        err = vis_error(layer.image)
        if err:
            col.label(text=err, icon="TIME" if "..." in err else "ERROR")
        col.prop(layer, "show")
        col.prop(layer, "opacity")
        if layer.show not in ("ALWAYS", "IDLE"):
            col.prop(layer, "fade")
        col.prop(layer, "fit")


class JOYDRIVER_PT_vis_view(_ViewPanel, Panel):
    bl_label = "View"
    bl_idname = "JOYDRIVER_PT_vis_view"
    bl_options = {"DEFAULT_CLOSED"}

    @_guarded("a controller view panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.joydriver
        layout.prop(s, "vis_snap")
        layout.prop(s, "vis_grid")
        layout.prop(s, "vis_show_banks")
        layout.prop(s, "vis_pic_fix")
        p = _prefs()
        if p is not None:
            box = layout.box()
            box.label(text="Default colours for new buttons")
            _draw_default_colors(box, p)
            row = box.row(align=True)
            op = row.operator("joydriver.vis_colors_apply", text="This Tab")
            op.all_tabs = False
            op = row.operator("joydriver.vis_colors_apply", text="All Tabs")
            op.all_tabs = True
            box.operator("joydriver.vis_colors_from_element",
                         icon="EYEDROPPER")
            box.operator("joydriver.vis_colors_reset", icon="LOOP_BACK")
        col = layout.column(align=True)
        col.label(text="Click: select an element, tab or bank")
        col.label(text="Drag: move. Corner square: resize (Shift keeps")
        col.label(text="the shape, Alt turns snapping off)")
        col.label(text="Right-click a tab or bank: rename it")
        col.label(text="Mouse wheel / middle mouse: zoom and pan")
        col.label(text="Poll the controller (Enable) to see it react")


# --------------------------------------------------------------------------
# The timer's part: pictures, bank following, redraws
# --------------------------------------------------------------------------

def _visual_areas():
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == "NODE_EDITOR":
                sp = area.spaces.active
                if sp is not None and getattr(sp, "tree_type", "") == TREE_ID:
                    yield area


def _visual_tick(live):
    """Called by the poll timer. Keeps the pictures loaded, opens the tab of
    the active bank when Follow Bank is on, and redraws the view (about 30
    times a second while controllers are being polled)."""
    now = time.monotonic()
    if _vis["ready"] or now - _v["t_img"] > 2.0:
        _v["t_img"] = now
        paths = [layer.image for sc in bpy.data.scenes
                 for e in sc.joydriver.vis_elems for layer in e.layers
                 if layer.image]
        vis_refresh(paths)
        try:
            vis_apply_colorspace(bpy.context.scene.joydriver.vis_pic_fix)
        except Exception:  # noqa: BLE001
            pass
    if now - _v["t_shape"] > 0.5:
        _v["t_shape"] = now
        for sc in bpy.data.scenes:
            _auto_shape(sc.joydriver)
    for sc in bpy.data.scenes:
        s = sc.joydriver
        last = _v["bank"].get(sc.name)
        if last != s.active_bank:
            _v["bank"][sc.name] = s.active_bank
            if s.vis_follow_bank and last is not None:
                for i, t in enumerate(s.vis_tabs):
                    if t.bank == s.active_bank:
                        s.vis_active_tab = i
                        break
    if (live or _vis["dirty"]) and now - _v["t_draw"] >= 0.033:
        _v["t_draw"] = now
        _vis["dirty"] = False
        for area in _visual_areas():
            area.tag_redraw()


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------

_visual_classes = (
    JOYDRIVER_VisualTree,
    JOYDRIVER_OT_view_open,
    JOYDRIVER_OT_vis_item,
    JOYDRIVER_OT_vis_add_all,
    JOYDRIVER_OT_vis_add_text,
    JOYDRIVER_OT_vis_add_image,
    JOYDRIVER_OT_vis_add_line,
    JOYDRIVER_OT_vis_add_box,
    JOYDRIVER_Prefs,
    JOYDRIVER_OT_vis_colors_apply,
    JOYDRIVER_OT_vis_colors_from_element,
    JOYDRIVER_OT_vis_colors_reset,
    JOYDRIVER_OT_view_edit_text,
    JOYDRIVER_OT_copy_element_driver,
    JOYDRIVER_MT_view_elem,
    JOYDRIVER_OT_bank_edit,
    JOYDRIVER_OT_tab_edit,
    JOYDRIVER_OT_view_press,
    JOYDRIVER_OT_view_rmb,
    JOYDRIVER_UL_vtabs,
    JOYDRIVER_UL_velems,
    JOYDRIVER_UL_vlayers,
    JOYDRIVER_PT_vis_tabs,
    JOYDRIVER_PT_vis_elems,
    JOYDRIVER_PT_vis_layers,
    JOYDRIVER_PT_vis_view,
)


def register_visual():
    """The parts that are not classes: the draw handler and the mouse keys."""
    try:
        _v["handle"] = bpy.types.SpaceNodeEditor.draw_handler_add(
            _draw_view, (), "WINDOW", "POST_PIXEL")
    except Exception:  # noqa: BLE001
        _v["handle"] = None
    try:
        kc = bpy.context.window_manager.keyconfigs.addon
        if kc is not None:
            km = kc.keymaps.new(name="Node Editor", space_type="NODE_EDITOR")
            for idname, key, value in (
                    ("joydriver.view_press", "LEFTMOUSE", "PRESS"),
                    ("joydriver.view_edit_text", "LEFTMOUSE", "DOUBLE_CLICK"),
                    ("joydriver.view_rmb", "RIGHTMOUSE", "PRESS")):
                _keymaps.append(
                    (km, km.keymap_items.new(idname, key, value)))
    except Exception:  # noqa: BLE001
        pass


def unregister_visual():
    if _v["handle"] is not None:
        try:
            bpy.types.SpaceNodeEditor.draw_handler_remove(
                _v["handle"], "WINDOW")
        except Exception:  # noqa: BLE001
            pass
        _v["handle"] = None
    while _keymaps:
        km, kmi = _keymaps.pop()
        try:
            km.keymap_items.remove(kmi)
        except Exception:  # noqa: BLE001
            pass
