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
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty,
                       FloatVectorProperty, IntProperty, StringProperty)
from bpy.types import (AddonPreferences, Menu, NodeTree, Operator, Panel,
                       UIList)
from gpu_extras.batch import batch_for_shader

from .banks import _set_bank
from .common import (_CARRIER_NAME, _LinkedView, _all_owners, _bank_color, _bank_locked,
                     _cfg, _scope, _src, _bank_entry, _bank_label,
                     _draw_all_row,
                     _bank_muted, _bank_name,
                     _carrier, _is_trigger, _low, _out, _out_scale,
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
    low = _low(m)
    span = m.out_max - low
    scale = _out_scale(m)
    val = _out(sc.name, m)
    n = 0.0 if span == 0 else (val / scale - low) / span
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
    in_bank = (not m.bank) or not s.active_bank or m.bank == s.active_bank
    return v, in_bank, True


def _src_elem(s, e):
    """The element a Value text is connected to, or None."""
    if not e.source_eid:
        return None
    for o in s.vis_elems:
        if o.eid == e.source_eid:
            return o
    return None


def _elem_value(sc, s, e):
    """The output value of the mapping an element follows (a Value text:
    the mapping of the element it is connected to), or None."""
    name = e.mapping
    if e.kind == "VALUE":
        src = _src_elem(s, e)
        if src is not None:
            name = src.mapping
    m = s.mappings.get(name) if name else None
    return None if m is None else _out(sc.name, m)


def _value_str(e, val):
    """The number with the element's decimals; "-" when there is none."""
    if val is None:
        return "-"
    return "%.*f" % (max(0, min(6, e.value_digits)), val)


def _value_text(e, val):
    """What a Value text shows: its format with {} replaced by the number
    (the number alone if the format is empty; appended if it has no {})."""
    num = _value_str(e, val)
    fmt = _norm(e.text)
    if not fmt:
        return num
    return fmt.replace("{}", num) if "{}" in fmt else fmt + " " + num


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


_LOCKED_BANK = "The bank of this element is locked"


def _elem_locked(s, e):
    """True when an element cannot be edited: its tab or its bank is
    locked."""
    return _tab_locked(s) or _bank_locked(s, e.bank)


def _tab_locked(s):
    if isinstance(s, _LinkedView):
        return True                     # linked data cannot be edited
    t = _active_tab(s)
    return t is not None and bool(t.lock)


def _uv_points(a, b, handles):
    """Curve handles as points, in the frame of the line from a to b."""
    ex, ey = b[0] - a[0], b[1] - a[1]
    fx, fy = -ey, ex
    return [(a[0] + h.u * ex + h.v * fx, a[1] + h.u * ey + h.v * fy)
            for h in handles]


def _uv_of(a, b, p):
    """The (u, v) of a point in the frame of the line from a to b."""
    ex, ey = b[0] - a[0], b[1] - a[1]
    det = ex * ex + ey * ey
    if det < 1e-9:
        return 0.5, 0.0
    dx, dy = p[0] - a[0], p[1] - a[1]
    return (dx * ex + dy * ey) / det, (-dx * ey + dy * ex) / det


def _spline(ctrl, per=14):
    """A smooth curve through the points (Catmull-Rom)."""
    if len(ctrl) < 3:
        return list(ctrl)
    out = []
    for i in range(len(ctrl) - 1):
        p0 = ctrl[i - 1] if i > 0 else ctrl[i]
        p1, p2 = ctrl[i], ctrl[i + 1]
        p3 = ctrl[i + 2] if i + 2 < len(ctrl) else ctrl[i + 1]
        for k in range(per):
            t = k / per
            t2, t3 = t * t, t * t * t
            out.append(tuple(
                0.5 * (2 * p1[j] + (-p0[j] + p2[j]) * t
                       + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * t2
                       + (-p0[j] + 3 * p1[j] - 3 * p2[j] + p3[j]) * t3)
                for j in (0, 1)))
    out.append(tuple(ctrl[-1]))
    return out


def _line_points(e, n=14):
    """The line as points: two for a straight one, else a smooth curve
    through its handles."""
    a, b = (e.x, e.y), (e.x2, e.y2)
    if not len(e.handles):
        return [a, b]
    return _spline([a] + _uv_points(a, b, e.handles) + [b], n)


def _line_handles(e):
    """Where the handles of a selected line are, in view space (the curve
    passes through the numbered ones)."""
    a, b = (e.x, e.y), (e.x2, e.y2)
    out = {"START": a, "END": b}
    for k, p in enumerate(_uv_points(a, b, e.handles)):
        out["H%d" % k] = p
    return out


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


_TEXTY = ("TEXT", "VALUE")          # kinds drawn as text: they only rotate


def _elem_mat(e):
    """The 2x2 map (a, b, c, d) an element applies to a point's offset from
    its centre: flip, then shear, then rotate. Text only rotates, and lines
    are not transformed (their ends are edited directly)."""
    if e.kind == "LINE":
        return 1.0, 0.0, 0.0, 1.0
    rot = getattr(e, "rot", 0.0)
    if e.kind in _TEXTY:
        fx = fy = 1.0
        sh = 0.0
    else:
        fx = -1.0 if getattr(e, "flip_x", False) else 1.0
        fy = -1.0 if getattr(e, "flip_y", False) else 1.0
        sh = math.tan(math.radians(getattr(e, "shear", 0.0)))
    r = math.radians(rot)
    cr, sr = math.cos(r), math.sin(r)
    return (cr * fx, cr * sh * fy - sr * fy,
            sr * fx, sr * sh * fy + cr * fy)


def _plain(e):
    """True when the element is drawn as an upright rectangle."""
    return _elem_mat(e) == (1.0, 0.0, 0.0, 1.0)


def _xf(e, px, py, mat=None):
    """A point of the element's own (untransformed) rectangle, as it appears
    in the view."""
    a, b, c, d = mat or _elem_mat(e)
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    dx, dy = px - cx, py - cy
    return cx + a * dx + b * dy, cy + c * dx + d * dy


def _xf_inv(e, vx, vy, mat=None):
    """A point of the view, as a point of the element's own rectangle."""
    a, b, c, d = mat or _elem_mat(e)
    det = a * d - b * c
    if abs(det) < 1e-9:
        return vx, vy
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    dx, dy = vx - cx, vy - cy
    return cx + (d * dx - b * dy) / det, cy + (-c * dx + a * dy) / det


def _corners(e):
    """The four corners in the view: bottom-left, bottom-right, top-right,
    top-left of the element's own rectangle."""
    m = _elem_mat(e)
    return [_xf(e, px, py, m) for px, py in
            ((e.x, e.y), (e.x + e.w, e.y), (e.x + e.w, e.y + e.h),
             (e.x, e.y + e.h))]


def _resize_corner(e, k, vx, vy, step=0.0, keep_aspect=False, anchor=None):
    """Drag corner `k` (0 BL, 1 BR, 2 TR, 3 TL) of the element to the view
    point (vx, vy) with the opposite corner fixed. `anchor` is where that
    corner was when the drag began. Sets x, y, w, h."""
    sx, sy = ((1, 1), (-1, 1), (-1, -1), (1, -1))[k]   # the fixed corner's side
    m = _elem_mat(e)
    ax, ay = anchor
    lx, ly = _xf_inv(e, vx, vy, m)                  # the drag point, upright
    la, lb = _xf_inv(e, ax, ay, m)                  # the anchor, upright
    # both points are in the old upright frame, so their difference is the
    # signed distance between the two corners
    nw = max(4.0, -sx * (lx - la))
    nh = max(4.0, -sy * (ly - lb))
    if step > 0.0:
        nw, nh = max(4.0, _snap(nw, step)), max(4.0, _snap(nh, step))
    if keep_aspect and e.w > 0:
        nh = max(4.0, nw * e.h / e.w)
    # the new centre puts the fixed corner back where it was
    a, b, c, d = m
    ox, oy = sx * nw * 0.5, sy * nh * 0.5
    cx = ax - (a * ox + b * oy)
    cy = ay - (c * ox + d * oy)
    e.w, e.h = nw, nh
    e.x, e.y = cx - nw * 0.5, cy - nh * 0.5


def _elem_visible(s, e):
    """Elements of bank 0 (All) are shown on every tab; an element of another
    bank only while that bank is active. The All tab shows bank 0 only."""
    return not e.bank or e.bank == s.active_bank


def _hit_elem(s, uid, vx, vy, tol=4.0):
    """Index (in s.vis_elems) of the topmost element of tab `uid` under the
    view-space point, else -1. `tol` is how close a click must be to a line,
    in view units."""
    for i in range(len(s.vis_elems) - 1, -1, -1):
        e = s.vis_elems[i]
        if (e.tab != uid or not _elem_visible(s, e)
                or not getattr(e, "visible", True)):
            continue
        if e.kind == "LINE":
            if _line_hit(e, vx, vy, tol):
                return i
            continue
        px, py = _xf_inv(e, vx, vy)            # into the element's own frame
        if e.kind == "BOX" and not e.use_fill:      # only its border counts
            if _box_border_hit(e, px, py, tol):
                return i
            continue
        if not (e.x <= px <= e.x + e.w and e.y <= py <= e.y + e.h):
            continue
        if e.shape == "CIRCLE" or (e.kind == "BOX" and e.ellipse):
            rx, ry = max(e.w * 0.5, 1e-6), max(e.h * 0.5, 1e-6)
            if ((px - e.x - rx) / rx) ** 2 + ((py - e.y - ry) / ry) ** 2 > 1:
                continue
        return i
    return -1


def _text_w(txt):
    blf.size(0, _FONT)
    return blf.dimensions(0, txt)[0]


def _bank_icon(s, b):
    """The loaded icon picture of bank `b`, or None."""
    e = _bank_entry(s, b)
    return vis_image(e.icon) if e is not None and e.icon else None


def _tab_icon(t):
    return vis_image(t.icon) if t.icon else None


def _tab_label(t):
    return t.label.strip() or t.name


def _tab_color(s, t):
    """The colour of a tab: its own, else its bank's, else None."""
    if t.use_color:
        return tuple(t.color)
    if t.bank:
        return _bank_color(s, t.bank)
    return None


def _chip_size(label, has_icon, bh, font, pos, extra=0.0):
    """(width, picture side) of a tab holding a label and maybe a picture.
    The label goes above, below, left or right of the picture."""
    blf.size(0, font)
    tw = blf.dimensions(0, label or " ")[0]
    th = blf.dimensions(0, "Ag")[1]
    if pos in ("ABOVE", "BELOW"):
        side = max(8.0, bh - th - 14.0) if has_icon else 0.0
        w = 14.0 + max(tw, side) + 10.0
    else:
        side = bh - 8.0 if has_icon else 0.0
        w = 14.0 + tw + 10.0 + (side + 6.0 if has_icon else 0.0)
    return max(w + extra, 40.0), side


def _chip_parts(x0, y0, x1, y1, label, has_icon, font, pos):
    """Where a tab's label and picture go: (text x, text y, picture rect or
    None)."""
    blf.size(0, font)
    tw = blf.dimensions(0, label or " ")[0]
    th = blf.dimensions(0, "Ag")[1]
    cy = (y0 + y1) * 0.5
    if not has_icon:
        return x0 + 14.0, cy - th * 0.5, None
    if pos in ("ABOVE", "BELOW"):
        side = max(8.0, (y1 - y0) - th - 14.0)
        cx = (x0 + 8.0 + x1) * 0.5
        if pos == "ABOVE":
            ty = y1 - 6.0 - th
            ry = y0 + 6.0
        else:
            ty = y0 + 6.0
            ry = y1 - 6.0 - side
        return cx - tw * 0.5, ty, (cx - side * 0.5, ry, cx + side * 0.5,
                                   ry + side)
    side = (y1 - y0) - 8.0
    if pos == "LEFT":
        rx = x1 - 10.0 - side
        return x0 + 14.0, cy - th * 0.5, (rx, cy - side * 0.5, rx + side,
                                          cy + side * 0.5)
    rx = x0 + 14.0
    return rx + side + 6.0, cy - th * 0.5, (rx, cy - side * 0.5, rx + side,
                                            cy + side * 0.5)


def _layout(width, height, s):
    """Rectangles, in region pixels, of the tabs, the + button and the bank
    chips. Drawing and clicking both use this, so they always agree. Both
    strips wrap onto further rows when they are full."""
    tabs = []
    th = float(s.vis_tab_height)
    x, row = 8.0, 0
    y1 = height - 8.0
    for i, t in enumerate(s.vis_tabs):
        w, _side = _chip_size(_tab_label(t), _tab_icon(t) is not None, th,
                              s.vis_tab_font, s.vis_label_pos,
                              16.0 if t.lock else 0.0)
        if x > 8.0 and x + w > width - 8.0:
            x, row = 8.0, row + 1
        top = y1 - row * (th + 3.0)
        tabs.append((i, x, top - th, x + w, top))
        x += w + 3.0
    if x > 8.0 and x + 24.0 > width - 8.0:
        x, row = 8.0, row + 1
    top = y1 - row * (th + 3.0)
    plus = (x, top - th, x + 24.0, top)
    chips = []
    if s.vis_show_banks and s.bank_count > 1:
        bh = float(s.vis_bank_height)
        x, by0 = 8.0, 8.0
        for b in range(0, s.bank_count + 1):               # 0 is All
            w, _side = _chip_size(_bank_label(s, b), _bank_icon(s, b)
                                  is not None, bh, s.vis_bank_font,
                                  s.vis_label_pos)
            if x > 8.0 and x + w > width - 8.0:
                x, by0 = 8.0, by0 + bh + 3.0
            chips.append((b, x, by0, x + w, by0 + bh))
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
              "use_outline",
              "thickness", "arrow", "shape_saved", "dash", "use_fill",
              "fill_opacity", "corner", "ellipse", "bank", "visible", "rot",
              "shear", "flip_x", "flip_y", "show_value", "value_digits",
              "source_eid", "wire_thickness")


_COLOR_FIELDS = ("color", "color_rest", "color_neg", "color_max",
                 "color_min", "text_color", "line_color", "fill_color", "wire_color")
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
    for name, cnt in (("handles", "curve_count"),
                      ("wire_handles", "wire_count")):
        pts = getattr(dst, name)
        pts.clear()
        for h in getattr(src, name):
            q = pts.add()
            q.u, q.v = h.u, h.v
        setattr(dst, cnt, len(pts))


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
        new.label, new.icon = src.label, src.icon
        new.use_color, new.color = src.use_color, tuple(src.color)
        pairs = []
        for k in [k for k, o in enumerate(s.vis_elems) if o.tab == src.uid]:
            _copy_elem(s.vis_elems[k], s.vis_elems.add(), tab=new.uid)
            pairs.append((k, len(s.vis_elems) - 1))
        for old_i, new_i in pairs:         # connections stay inside the copy
            sid = s.vis_elems[old_i].source_eid
            tgt = next((n for o, n in pairs
                        if sid and s.vis_elems[o].eid == sid), None)
            s.vis_elems[new_i].source_eid = 0
            if tgt is not None:
                s.vis_elems[new_i].source_eid = _ensure_eid(s,
                                                            s.vis_elems[tgt])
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
            e.bank = s.mappings[s.active_index].bank
        else:
            e.name = "Element"
        s.vis_active_elem = len(elems) - 1
        return ""
    i = s.vis_active_elem
    if not (0 <= i < len(elems)) or elems[i].tab != uid:
        return "No element selected"
    if _bank_locked(s, elems[i].bank):
        return _LOCKED_BANK
    if action == "REMOVE":
        elems.remove(i)
        mine = [k for k in range(len(elems)) if elems[k].tab == uid]
        s.vis_active_elem = mine[-1] if mine else -1
    elif action == "DUP":
        _copy_elem(elems[i], elems.add(), dx=20.0, dy=-20.0)
        s.vis_active_elem = len(elems) - 1
    elif action in ("TOP", "BOTTOM"):
        mine = [k for k in range(len(elems)) if elems[k].tab == uid]
        j = mine[-1] if action == "TOP" else mine[0]    # the front is last
        if j != i:
            elems.move(i, j)
            s.vis_active_elem = j
    elif action in ("UP", "DOWN"):
        step = 1 if action == "UP" else -1     # the list shows the front first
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
    if _bank_locked(s, elems[i].bank):
        return _LOCKED_BANK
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


def _add_text(s, centre=(0.0, 0.0), block=False, value=False):
    """A label (one line), a block of text, or a Value text (a number read
    from an input element), on the active tab."""
    uid = _tab_uid(s)
    if uid == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    e = s.vis_elems.add()
    e.kind, e.tab, e.shape, e.show_label = ("VALUE" if value else "TEXT"), \
        uid, "NONE", False
    e.w, e.h = (220.0, 100.0) if block else (120.0, 28.0)
    e.use_fill = e.use_outline = True           # text boxes start filled
    e.fill_opacity = 1.0                        # and outlined
    e.text = "{}" if value else "Text block" if block else "Label"
    e.name = "Value" if value else e.text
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
    """A line on the active tab (arrowheads and curve handles are settings
    of the line)."""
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
    e.arrow = "NONE"
    e.name = "Line"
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
        e.bank = m.bank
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


def _text_mid_left(x, cy, txt, color, size=_FONT):
    """Text starting at x, centred vertically on cy."""
    blf.size(0, size)
    h = blf.dimensions(0, "Ag")[1]
    _text(x, cy - h * 0.5, txt, color, size)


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
    _image_quad(img, ((x0, y0), (x1, y0), (x1, y1), (x0, y1)), alpha)


def _image_quad(img, pts, alpha):
    """A picture on any four corners (bottom-left first)."""
    sh, has_color = _shader("image")
    tex = gpu.texture.from_image(img)
    batch = batch_for_shader(
        sh, "TRI_FAN",
        {"pos": tuple(pts),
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


def _draw_text_box(e, v2d):
    """The fill and the outline of a text block, behind its text."""
    if not (e.use_fill or e.use_outline):
        return
    scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
    m = _elem_mat(e)
    pts = [tuple(v2d.view_to_region(*_xf(e, x, y, m), clip=False))
           for x, y in _outline(e)]
    if e.use_fill:
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        _fan([(cx, cy)] + pts + [pts[0]],
             (*tuple(e.fill_color), e.fill_opacity))
    if e.use_outline and e.thickness > 0.0:
        _stroke(pts, max(1.0, e.thickness * scale),
                (*tuple(e.line_color), 1.0), e.dash, closed=True)


def _draw_box(e, v2d, selected):
    scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
    m = _elem_mat(e)
    pts = [tuple(v2d.view_to_region(*_xf(e, x, y, m), clip=False))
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
    _draw_selection_poly(selected, e, v2d)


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
            curve = name.startswith("H")
            r = 4.0 if curve else 5.0
            _quad(rx - r - 1, ry - r - 1, rx + r + 1, ry + r + 1,
                  (0.1, 0.1, 0.1, 1.0))
            _quad(rx - r, ry - r, rx + r, ry + r,
                  (1.0, 1.0, 1.0, 1.0) if curve else orange)


def _draw_elem(sc, s, e, v2d, selected, editing=False):
    if e.kind == "LINE":
        _draw_line(e, v2d, selected)
        return
    if e.kind == "BOX":
        _draw_box(e, v2d, selected)
        return
    v, in_bank, found = _elem_state(sc, s, e)
    m = _elem_mat(e)
    plain = m == (1.0, 0.0, 0.0, 1.0)
    ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
    bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
    x0, x1 = sorted((ax, bx))
    y0, y1 = sorted((ay, by))
    scale = (x1 - x0) / e.w if e.w > 0 else 1.0
    dim = not in_bank
    k = _DIM if dim else 1.0

    def reg(px, py):
        return tuple(v2d.view_to_region(*_xf(e, px, py, m), clip=False))

    gpu.state.blend_set("ALPHA")
    if e.kind in _TEXTY:
        _draw_text_box(e, v2d)
        shown = (_value_text(e, _elem_value(sc, s, e))
                 if e.kind == "VALUE" and not editing else None)
        _draw_text_elem(e, x0, y0, x1, y1, _ed if editing else None,
                        0.0 if editing else getattr(e, "rot", 0.0), shown)
        _draw_selection_poly(selected, e, v2d)
        if selected and e.kind == "VALUE":
            for hx, hy in _wire_ctrl(s, e, v2d):
                _ellipse(hx, hy, 6.5, 6.5, (0.1, 0.1, 0.1, 1.0))
                _ellipse(hx, hy, 5.0, 5.0, (1.0, 1.0, 1.0, 1.0))
        return
    if e.shape != "NONE":
        fill, edge = _elem_colors(e, v)
        inset = 1.5 / scale if scale else 0.0
        if e.shape == "CIRCLE":
            def ring(rx, ry, col):
                cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
                pts = [reg(cx + rx * math.cos(2 * math.pi * j / 40),
                           cy + ry * math.sin(2 * math.pi * j / 40))
                       for j in range(40)]
                mid = reg(cx, cy)
                _fan([mid] + pts + [pts[0]], col)
            ring(e.w * 0.5, e.h * 0.5, (*edge, k))
            ring(max(e.w * 0.5 - inset, 0), max(e.h * 0.5 - inset, 0),
                 (*fill, k))
        else:
            _fan([reg(e.x, e.y), reg(e.x + e.w, e.y),
                  reg(e.x + e.w, e.y + e.h), reg(e.x, e.y + e.h)],
                 (*edge, k))
            _fan([reg(e.x + inset, e.y + inset),
                  reg(e.x + e.w - inset, e.y + inset),
                  reg(e.x + e.w - inset, e.y + e.h - inset),
                  reg(e.x + inset, e.y + e.h - inset)], (*fill, k))
    gpu.state.blend_set("ALPHA_PREMULT")
    for layer in e.layers:
        a = _layer_alpha(layer, v, dim)
        if a <= 0.0:
            continue
        img = vis_image(layer.image)
        if img is None:
            continue
        r = (e.x, e.y, e.x + e.w, e.y + e.h)
        if layer.fit:
            r = _fit_rect(*r, img.size[0], img.size[1])
        _image_quad(img, [reg(r[0], r[1]), reg(r[2], r[1]),
                          reg(r[2], r[3]), reg(r[0], r[3])], a)
    gpu.state.blend_set("ALPHA")
    if e.kind == "INPUT" and (editing or (e.show_label and e.name)):
        txt = _ed["buf"] if editing else e.name
        cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        if not plain:
            cx, cy = reg(e.x + e.w * 0.5, e.y + e.h * 0.5)
        _text_mid(cx, cy + (8.0 if e.show_value else 0.0), txt,
                  (0.85, 0.85, 0.88, k))
        if editing:
            blf.size(0, _FONT)
            left = cx - blf.dimensions(0, txt)[0] * 0.5
            px = left + blf.dimensions(0, txt[:_ed["cur"]])[0]
            _quad(px, cy - 9, px + 1.5, cy + 9, (1.0, 1.0, 1.0, 1.0))
    if e.kind == "INPUT" and e.show_value and found:
        cx, cy = reg(e.x + e.w * 0.5, e.y + e.h * 0.5)
        lab = e.show_label and e.name
        _text_mid(cx, cy - (8.0 if lab else 0.0),
                  _value_str(e, _elem_value(sc, s, e)),
                  (0.95, 0.95, 0.6, k))
    if not found and e.mapping:
        qx, qy = reg(e.x + e.w, e.y + e.h)
        _text_mid(qx - 8, qy - 8, "?", (1, 0.4, 0.3, 1))
    _draw_selection_poly(selected, e, v2d)


_STEM = 28.0
_HIT = 9.0


def _handles(e, v2d):
    """Where the handles of a selected element are, in the region: the four
    corners (C0..C3), SHEAR (middle of the top edge), ROT (on a stem beyond
    it) and the two flip icons beside the element."""
    m = _elem_mat(e)

    def reg(px, py):
        return tuple(v2d.view_to_region(*_xf(e, px, py, m), clip=False))

    cs = [reg(*c) for c in ((e.x, e.y), (e.x + e.w, e.y),
                            (e.x + e.w, e.y + e.h), (e.x, e.y + e.h))]
    out = {"C%d" % k: p for k, p in enumerate(cs)}
    top = reg(e.x + e.w * 0.5, e.y + e.h)
    ux, uy = _unit(m[1], m[3])
    out["ROT"] = (top[0] + ux * _STEM, top[1] + uy * _STEM)
    out["TOP"] = top
    if e.kind not in _TEXTY:
        out["SHEAR"] = top
    right = max(p[0] for p in cs)
    mid = (max(p[1] for p in cs) + min(p[1] for p in cs)) * 0.5
    x0 = right + 30.0
    if e.kind not in _TEXTY:
        out["FLIPX"] = (x0, mid + 17.0)
        out["FLIPY"] = (x0, mid - 17.0)
        x0 += 34.0
    out["ZTOP"] = (x0, mid + 17.0)              # where it sits in the stack
    out["ZUP"] = (x0 + 34.0, mid + 17.0)
    out["ZDOWN"] = (x0, mid - 17.0)
    out["ZBOTTOM"] = (x0 + 34.0, mid - 17.0)
    return out


def _arrow_tri(cx, cy, dx, dy, r, col):
    """A small triangle at (cx, cy) pointing along (dx, dy)."""
    px, py = -dy, dx
    _fan([(cx + dx * r, cy + dy * r), (cx - dx * r * 0.2 + px * r,
                                       cy - dy * r * 0.2 + py * r),
          (cx - dx * r * 0.2 - px * r, cy - dy * r * 0.2 - py * r)], col)


def _draw_handles(e, v2d):
    h = _handles(e, v2d)
    orange = (1.0, 0.65, 0.2, 1.0)
    dark = (0.1, 0.1, 0.1, 1.0)
    for name in ("C0", "C1", "C2", "C3"):
        hx, hy = h[name]
        _quad(hx - 5, hy - 5, hx + 5, hy + 5, dark)
        _quad(hx - 4, hy - 4, hx + 4, hy + 4, orange)
    tx, ty = h["TOP"]
    rx, ry = h["ROT"]
    _strip(_strip_pts([(tx, ty), (rx, ry)], 1.5, False), orange)
    _ellipse(rx, ry, 7.0, 7.0, dark)
    _ellipse(rx, ry, 5.5, 5.5, orange)
    if "SHEAR" in h:
        sx, sy = h["SHEAR"]
        _fan([(sx - 8, sy), (sx, sy + 6), (sx + 8, sy), (sx, sy - 6)], dark)
        _fan([(sx - 6.5, sy), (sx, sy + 4.5), (sx + 6.5, sy),
              (sx, sy - 4.5)], (1.0, 1.0, 1.0, 1.0))
    for name, on, horiz in (("FLIPX", e.flip_x, True),
                            ("FLIPY", e.flip_y, False)):
        if name not in h:
            continue
        fx, fy = h[name]
        _icon_box(fx, fy, on)
        w = (1.0, 1.0, 1.0, 1.0) if on else (0.85, 0.85, 0.88, 1.0)
        if horiz:
            _quad(fx - 8, fy - 1.5, fx + 8, fy + 1.5, w)
            _arrow_tri(fx - 8, fy, -1, 0, 6, w)
            _arrow_tri(fx + 8, fy, 1, 0, 6, w)
        else:
            _quad(fx - 1.5, fy - 8, fx + 1.5, fy + 8, w)
            _arrow_tri(fx, fy - 8, 0, -1, 6, w)
            _arrow_tri(fx, fy + 8, 0, 1, 6, w)
    w = (0.85, 0.85, 0.88, 1.0)
    for name, up, bar in (("ZTOP", True, True), ("ZUP", True, False),
                          ("ZDOWN", False, False), ("ZBOTTOM", False, True)):
        fx, fy = h[name]
        _icon_box(fx, fy, False)
        d = 1 if up else -1
        _arrow_tri(fx, fy - d * (2 if bar else 0), 0, d, 6, w)
        if bar:
            _quad(fx - 6, fy + d * 7 - 1.5, fx + 6, fy + d * 7 + 1.5, w)


def _icon_box(fx, fy, on):
    """The square behind a button next to the selected element."""
    _quad(fx - 14, fy - 14, fx + 14, fy + 14, (0.1, 0.1, 0.1, 1.0))
    _quad(fx - 13, fy - 13, fx + 13, fy + 13,
          (1.0, 0.65, 0.2, 1.0) if on else (0.30, 0.30, 0.33, 1.0))


def _socket_pos(e, v2d):
    """Region position of the connection dot of an element: the output of an
    input element (right), the input of a Value text (left)."""
    m = _elem_mat(e)
    if e.kind == "VALUE":
        x, y = _xf(e, e.x, e.y + e.h * 0.5, m)
        p = v2d.view_to_region(x, y, clip=False)
        return p[0] - 10.0, p[1]
    x, y = _xf(e, e.x + e.w, e.y + e.h * 0.5, m)
    p = v2d.view_to_region(x, y, clip=False)
    return p[0] + 10.0, p[1]


def _wire_ctrl(s, e, v2d):
    """Region positions of the handles of the wire into a Value text."""
    src = _src_elem(s, e)
    if src is None:
        return []
    return _uv_points(_centre_pos(src, v2d), _centre_pos(e, v2d),
                      e.wire_handles)


def _centre_pos(e, v2d):
    """Region position of the middle of an element (where wires end)."""
    return tuple(v2d.view_to_region(e.x + e.w * 0.5, e.y + e.h * 0.5,
                                    clip=False))


def _has_sockets(s, e, has_value):
    return e.kind == "VALUE" or (e.kind == "INPUT" and has_value)


def _wire(p0, p1, th, col):
    """A straight connecting line (handles bend it, see _spline)."""
    _strip(_strip_pts([p0, p1], th, False), col)


_link = {"on": False, "a": (0.0, 0.0), "b": (0.0, 0.0), "out": True}
_hover = {"idx": -1}


def _hover_for(s, v2d, mx, my):
    """The element whose connection dot should show: the one under the
    mouse, or whose dot is next to it. Elements that are locked (or on a
    locked tab) never show it."""
    uid = _tab_uid(s)
    if uid == 0 or _tab_locked(s):
        return -1
    hv = any(x.kind == "VALUE" and x.tab == uid for x in s.vis_elems)
    if not hv:
        return -1
    ok = [i for i, x in enumerate(s.vis_elems)
          if x.tab == uid and x.visible and _elem_visible(s, x)
          and not _bank_locked(s, x.bank) and _has_sockets(s, x, hv)]
    for i in ok:
        sx, sy = _socket_pos(s.vis_elems[i], v2d)
        if math.hypot(mx - sx, my - sy) <= 16.0:
            return i
    scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
    j = _hit_elem(s, uid, *v2d.region_to_view(mx, my), tol=4.0 / scale)
    return j if j in ok else -1


def _draw_selection_poly(selected, e, v2d):
    """The outline of the selected element, however it is turned, with a
    handle on each corner to resize from."""
    if not selected:
        return
    pts = [tuple(v2d.view_to_region(x, y, clip=False))
           for x, y in _corners(e)]
    _strip(_strip_pts(pts, 2.0, True), (1.0, 0.65, 0.2, 1.0))
    _draw_handles(e, v2d)


def _draw_selection(selected, x0, y0, x1, y1):
    if selected:
        _frame(x0 - 2, y0 - 2, x1 + 2, y1 + 2, (1.0, 0.65, 0.2, 1.0), 2.0)
        _quad(x1 - 8, y0 - 2, x1 + 4, y0 + 10, (1.0, 0.65, 0.2, 1.0))


def _draw_text_elem(e, x0, y0, x1, y1, edit=None, rot=0.0, shown=None):
    """A label or text block: wrapped to the box, from its top edge. While
    it is being edited (`edit`) the typed text and a caret are shown."""
    scale = (x1 - x0) / e.w if e.w > 0 else 1.0
    size = max(6.0, e.font_size * scale)

    def measure(t):
        blf.size(0, size)
        return blf.dimensions(0, t)[0]

    buf = edit["buf"] if edit else (_norm(e.text) if shown is None
                                     else shown)
    ranges = _wrap_ranges(buf, x1 - x0, measure)
    col = (*tuple(e.text_color), 1.0)
    ck, co = _caret_line(ranges, edit["cur"]) if edit else (-1, 0)
    if edit:
        _quad(x0, y0, x1, y1, (0.0, 0.0, 0.0, 0.35))
        _frame(x0, y0, x1, y1, (1.0, 0.65, 0.2, 0.9), 1.0)
    y = y1 - size
    r = math.radians(rot)
    cr, sr = math.cos(r), math.sin(r)
    mx, my = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    if rot:
        blf.enable(0, blf.ROTATION)
        blf.rotation(0, r)
    for k, (a, b) in enumerate(ranges):
        line = buf[a:b]
        w = measure(line)
        x = (x0 if e.align == "LEFT" else
             x1 - w if e.align == "RIGHT" else (x0 + x1 - w) * 0.5)
        px, py = x, y
        if rot:
            dx, dy = x - mx, y - my
            px, py = mx + cr * dx - sr * dy, my + sr * dx + cr * dy
        _text(px, py, line, col, size)
        if k == ck:
            cx = x + measure(buf[a:a + co])
            _quad(cx, y - size * 0.2, cx + 1.5, y + size * 0.95,
                  (1.0, 1.0, 1.0, 1.0))
        y -= size * 1.3
    if rot:
        blf.disable(0, blf.ROTATION)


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


def _draw_chip(rect, label, img, font, pos, col, on, alpha, accent_top):
    """One tab: a coloured stripe on the left, the picture and the label."""
    x0, y0, x1, y1 = rect
    base = col if col is not None else (0.45, 0.45, 0.5)
    _quad(x0, y0, x1, y1, (*_mix((0.15, 0.15, 0.17), base,
                                 0.5 if on else 0.2), 1.0))
    if col is not None:
        _quad(x0, y0, x0 + 8, y1, (*col, alpha))
    if on:
        if accent_top:
            _frame(x0, y0, x1, y1, (*base, 1.0), 2.0)
        else:
            _quad(x0, y0, x1, y0 + 3, (*base, 1.0))
    tx, ty, r = _chip_parts(x0, y0, x1, y1, label, img is not None, font, pos)
    if img is not None and r is not None:
        gpu.state.blend_set("ALPHA_PREMULT")
        _image(img, *_fit_rect(*r, img.size[0], img.size[1]), alpha)
        gpu.state.blend_set("ALPHA")
    _text(tx, ty, label, (0.95, 0.95, 0.97, alpha if on else alpha * 0.7), font)


def _draw_tabs(s, w, h):
    tabs, plus, chips = _layout(w, h, s)
    pos = s.vis_label_pos
    for i, x0, y0, x1, y1 in tabs:
        t = s.vis_tabs[i]
        on = i == s.vis_active_tab
        _draw_chip((x0, y0, x1, y1), _tab_label(t), _tab_icon(t),
                   s.vis_tab_font, pos, _tab_color(s, t), on, 1.0, False)
        if t.lock:                              # a small padlock, top right
            lc = (0.95, 0.95, 0.97, 1.0 if on else 0.7)
            _quad(x1 - 15, y1 - 14, x1 - 6, y1 - 6, lc)
            _frame(x1 - 14, y1 - 21, x1 - 7, y1 - 14, lc, 1.5)
    _quad(*plus[:2], *plus[2:], (0.16, 0.16, 0.18, 1.0))
    _text_centred((plus[0] + plus[2]) * 0.5, (plus[1] + plus[3]) * 0.5 - 7,
                  "+", (0.9, 0.9, 0.92, 1.0))
    for b, x0, y0, x1, y1 in chips:
        muted = _bank_muted(s, b)
        _draw_chip((x0, y0, x1, y1), _bank_label(s, b), _bank_icon(s, b),
                   s.vis_bank_font, pos, _bank_color(s, b),
                   b == s.active_bank, 0.45 if muted else 1.0, True)


@_guarded("the controller view")
def _draw_view():
    sp = bpy.context.space_data
    if sp is None or getattr(sp, "tree_type", "") != TREE_ID:
        return
    region = bpy.context.region
    if region is None or region.type != "WINDOW":
        return
    sc = _src(bpy.context.scene)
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
        has_value = any(x.kind == "VALUE" and x.tab == uid
                        for x in s.vis_elems)
        scale0 = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                     - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
        if has_value:
            for x in s.vis_elems:
                if (x.kind == "VALUE" and x.tab == uid and x.visible
                        and x.source_eid):
                    src = _src_elem(s, x)
                    if (src is not None and src.visible
                            and _elem_visible(s, src)
                            and _elem_visible(s, x)):
                        a, b = _centre_pos(src, v2d), _centre_pos(x, v2d)
                        th = max(1.0, x.wire_thickness * scale0)
                        col = (*tuple(x.wire_color), 0.95)
                        if len(x.wire_handles):
                            _strip(_strip_pts(_spline(
                                [a] + _uv_points(a, b, x.wire_handles)
                                + [b]), th, False), col)
                        else:
                            _wire(a, b, th, col)
        for i, e in enumerate(s.vis_elems):
            if (e.tab == uid and e.visible
                    and (_elem_visible(s, e) or i == sel)):
                _draw_elem(sc, s, e, v2d, i == sel,
                           _ed["on"] and i == _ed["idx"])
                shown += 1
        for xi, x in enumerate(s.vis_elems):
            if (x.tab == uid and x.visible and _elem_visible(s, x)
                    and not _elem_locked(s, x)
                    and _has_sockets(s, x, has_value)
                    and (xi == _hover["idx"]
                         or (_link["on"] and (x.kind == "VALUE")
                             == _link["out"]))):
                sx, sy = _socket_pos(x, v2d)
                _ellipse(sx, sy, 6.0, 6.0, (0.1, 0.1, 0.1, 1.0))
                _ellipse(sx, sy, 4.5, 4.5,
                         (0.45, 0.85, 0.5, 1.0) if x.kind == "VALUE"
                         else (0.55, 0.7, 1.0, 1.0))
        if _link["on"]:
            a, b = _link["a"], _link["b"]
            _wire(*((a, b) if _link["out"] else (b, a)), 2.5,
                  (1.0, 0.85, 0.4, 0.9))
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
    bl_label = "BlendJoy"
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
                                ("TOP", "Move to Top", "Move to the top"),
                                ("UP", "Move Up", "Move up"),
                                ("DOWN", "Move Down", "Move down"),
                                ("BOTTOM", "Move to Bottom",
                                 "Move to the bottom")],
                         options={"HIDDEN"})

    @classmethod
    def description(cls, context, props):
        names = {"TAB": "tab", "ELEM": "element", "LAYER": "picture"}
        verbs = {"ADD": "Add a new", "REMOVE": "Remove the selected",
                 "DUP": "Duplicate the selected", "UP": "Move up the selected",
                 "DOWN": "Move down the selected",
                 "TOP": "Move to the top the selected",
                 "BOTTOM": "Move to the bottom the selected"}
        return "%s %s" % (verbs.get(props.action, ""),
                          names.get(props.kind, ""))

    def execute(self, context):
        s = _cfg(context.scene)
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
        s = _cfg(context.scene)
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
    value: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        return ("Add a text that shows the output value of an input element "
                "(connect them by dragging between the dots)" if props.value
                else "Add a block of text (wraps to its box) to this tab"
                if props.block else "Add a one-line label to this tab")

    def execute(self, context):
        msg = _add_text(_cfg(context.scene), _view_centre(context),
                        self.block, self.value)
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_vis_unlink(Operator):
    bl_idname = "joydriver.vis_unlink"
    bl_label = "Disconnect"
    bl_description = "Disconnect this Value text from its input element"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return 0 <= i < len(s.vis_elems) and s.vis_elems[i].source_eid != 0

    def execute(self, context):
        s = _cfg(context.scene)
        s.vis_elems[s.vis_active_elem].source_eid = 0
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
        msg = _add_image(_cfg(context.scene), self.filepath,
                         _view_centre(context))
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


def _drop_pos(context, event):
    """Where a dropped file landed, in view space."""
    r = context.region
    if r is not None and r.type == "WINDOW" and event is not None:
        try:
            return tuple(r.view2d.region_to_view(event.mouse_region_x,
                                                 event.mouse_region_y))
        except Exception:  # noqa: BLE001
            pass
    return _view_centre(context)


class JOYDRIVER_OT_vis_drop_image(Operator):
    bl_idname = "joydriver.vis_drop_image"
    bl_label = "Add Dropped Images"
    bl_description = "Add the dropped picture files to this tab"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    directory: StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    files: CollectionProperty(type=getattr(bpy.types, "OperatorFileListElement", None),
                              options={"SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    pos: FloatVectorProperty(size=2, options={"HIDDEN", "SKIP_SAVE"})
    placed: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        self.pos = _drop_pos(context, event)
        self.placed = True
        return self.execute(context)

    def execute(self, context):
        import os
        s = _cfg(context.scene)
        paths = ([os.path.join(self.directory, f.name) for f in self.files]
                 if self.files else [self.filepath])
        paths = [p for p in paths if p]
        if not paths:
            return {"CANCELLED"}
        x, y = tuple(self.pos) if self.placed else _view_centre(context)
        added = 0
        for k, p in enumerate(paths):
            msg = _add_image(s, p, (x + 20.0 * k, y - 20.0 * k))
            if msg:
                self.report({"WARNING"}, msg)
                break
            added += 1
        vis_dirty()
        return {"FINISHED"} if added else {"CANCELLED"}


_FileHandler = getattr(bpy.types, "FileHandler", None)
if _FileHandler is not None:
    class JOYDRIVER_FH_image(_FileHandler):
        bl_idname = "JOYDRIVER_FH_image"
        bl_label = "BlendJoy Controller View Images"
        bl_import_operator = "joydriver.vis_drop_image"
        bl_file_extensions = ".png;.jpg;.jpeg;.svg"

        @classmethod
        def poll_drop(cls, context):
            r = context.region
            return _is_view(context) and r is not None and r.type == "WINDOW"
    _DROP_CLASSES = (JOYDRIVER_OT_vis_drop_image, JOYDRIVER_FH_image)
else:
    _DROP_CLASSES = (JOYDRIVER_OT_vis_drop_image,)


class JOYDRIVER_OT_copy_element_driver(Operator):
    bl_idname = "joydriver.copy_element_driver"
    bl_label = "Copy as New Driver"
    bl_description = ("Copy this element's input as a driver. Then "
                      "right-click any property and choose 'Paste Joystick "
                      "Driver: <name>' (Blender's own Paste Driver does not "
                      "know about it)")

    @classmethod
    def poll(cls, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return 0 <= i < len(s.vis_elems) and bool(s.vis_elems[i].mapping)

    def execute(self, context):
        s = _cfg(context.scene)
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
                (_src(context.scene).name, e.mapping), 0.0)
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
        s = _cfg(context.scene)
        i = s.vis_active_elem
        if 0 <= i < len(s.vis_elems) and s.vis_elems[i].mapping:
            layout.operator("joydriver.copy_element_driver", icon="DRIVER")
            layout.separator()
        for action, text, icon in (("DUP", "Duplicate", "DUPLICATE"),
                                   ("REMOVE", "Remove", "X")):
            row = layout.row()
            sel = s.vis_active_elem
            row.enabled = not (_tab_locked(s) or (
                0 <= sel < len(s.vis_elems)
                and _bank_locked(s, s.vis_elems[sel].bank)))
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
        s = _cfg(context.scene)
        v2d = context.region.view2d
        scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                    - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
        i = _hit_elem(s, _tab_uid(s),
                      *v2d.region_to_view(event.mouse_region_x,
                                          event.mouse_region_y),
                      tol=8.0 / scale)
        if i < 0 or s.vis_elems[i].kind not in ("TEXT", "VALUE", "INPUT"):
            return {"PASS_THROUGH"}
        s.vis_active_elem = i
        if _elem_locked(s, s.vis_elems[i]):
            self.report({"WARNING"}, _LOCKED if _tab_locked(s)
                        else _LOCKED_BANK)
            return {"FINISHED"}
        e = s.vis_elems[i]
        buf = _norm(e.text) if e.kind in _TEXTY else e.name
        _ed.update(on=True, idx=i, buf=buf, cur=len(buf),
                   multi=e.kind in _TEXTY)
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {"RUNNING_MODAL"}

    def _finish(self, context, commit):
        s = _cfg(context.scene)
        i = _ed["idx"]
        if (commit and 0 <= i < len(s.vis_elems)
                and not _elem_locked(s, s.vis_elems[i])):
            e = s.vis_elems[i]
            if e.kind in _TEXTY:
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
        s = _cfg(context.scene)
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
        n = _apply_to_elements(_cfg(context.scene), self.all_tabs)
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
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return (0 <= i < len(s.vis_elems) and s.vis_elems[i].kind == "INPUT"
                and _prefs() is not None)

    def execute(self, context):
        s = _cfg(context.scene)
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
        msg = _add_box(_cfg(context.scene), _view_centre(context))
        if msg:
            self.report({"WARNING"}, msg)
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_vis_add_line(Operator):
    bl_idname = "joydriver.vis_add_line"
    bl_label = "Add Line"
    bl_description = ("Add a line to this tab (arrowheads and curve handles "
                      "are in its settings)")
    bl_options = {"REGISTER", "UNDO"}

    style: EnumProperty(items=[("LINE", "Line", "")],
                        options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        msg = _add_line(_cfg(context.scene), _view_centre(context),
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

    bank: IntProperty(min=0, options={"HIDDEN", "SKIP_SAVE"})
    name: StringProperty(name="Name")
    label: StringProperty(
        name="Label",
        description="Text on the bank's tab in the controller view; empty "
                    "shows the name")
    icon: StringProperty(name="Icon", subtype="FILE_PATH",
                         description="PNG, JPG or SVG shown on the tab")
    color: FloatVectorProperty(name="Colour", subtype="COLOR_GAMMA", size=3,
                               min=0.0, max=1.0, default=(0.6, 0.6, 0.62))

    def invoke(self, context, event):
        info = _bank_entry(_cfg(context.scene), self.bank)
        if info is None:
            return {"CANCELLED"}
        self.name, self.label, self.icon = info.name, info.label, info.icon
        self.color = tuple(info.color)
        return context.window_manager.invoke_props_dialog(self, width=300)

    def draw(self, context):
        if self.bank:
            self.layout.prop(self, "name", placeholder="Bank %d" % self.bank)
        self.layout.prop(self, "label",
                         placeholder="Same as the name" if self.bank
                         else "All")
        self.layout.prop(self, "icon")
        if self.bank:
            self.layout.prop(self, "color")

    def execute(self, context):
        info = _bank_entry(_cfg(context.scene), self.bank)
        if info is not None:
            if self.bank:
                info.name = self.name
                info.color = self.color
            info.label = self.label
            info.icon = self.icon
            vis_dirty()
        return {"FINISHED"}


_dialog_bank_cache = []


def _dialog_bank_items(self, context):
    """Bank choices for the tab dialog: All, then every bank by name."""
    s = _cfg(context.scene)
    items = [("0", "All", "Not tied to a bank")]
    for n in range(1, max(s.bank_count, 1) + 1):
        items.append((str(n), _bank_name(s, n), "Tied to this bank"))
    _dialog_bank_cache[:] = items
    return items


class JOYDRIVER_OT_tab_edit(Operator):
    bl_idname = "joydriver.tab_edit"
    bl_label = "Tab"
    bl_description = "Rename a tab and link it to a bank or controller"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    name: StringProperty(name="Name")
    bank: EnumProperty(name="Bank", items=_dialog_bank_items)
    device: IntProperty(name="Device", min=0)
    label: StringProperty(name="Label",
                          description="Text on the tab; empty shows the name")
    icon: StringProperty(name="Icon", subtype="FILE_PATH",
                         description="PNG, JPG or SVG shown on the tab")
    use_color: BoolProperty(name="Custom Colour", default=False)
    color: FloatVectorProperty(name="Colour", subtype="COLOR_GAMMA", size=3,
                               min=0.0, max=1.0, default=(0.45, 0.45, 0.5))

    def invoke(self, context, event):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.vis_tabs):
            return {"CANCELLED"}
        t = s.vis_tabs[self.index]
        if t.lock:
            self.report({"WARNING"}, _LOCKED)
            return {"CANCELLED"}
        self.name, self.bank, self.device = t.name, str(t.bank), t.device
        self.label, self.icon = t.label, t.icon
        self.use_color, self.color = t.use_color, tuple(t.color)
        return context.window_manager.invoke_props_dialog(self, width=300)

    def draw(self, context):
        self.layout.prop(self, "name")
        self.layout.prop(self, "label", placeholder="Same as the name")
        self.layout.prop(self, "icon")
        self.layout.prop(self, "bank")
        self.layout.prop(self, "device")
        row = self.layout.row(align=True)
        row.prop(self, "use_color")
        sub = row.row()
        sub.active = self.use_color
        sub.prop(self, "color", text="")

    def execute(self, context):
        s = _cfg(context.scene)
        if 0 <= self.index < len(s.vis_tabs):
            t = s.vis_tabs[self.index]
            t.name, t.bank, t.device = self.name, int(self.bank), self.device
            t.label, t.icon = self.label, self.icon
            t.use_color, t.color = self.use_color, self.color
            vis_dirty()
        return {"FINISHED"}


def _rot_for(e, vx, vy, snap=0.0):
    """The rotation (degrees) that points the rotate handle at (vx, vy)."""
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    if e.kind in _TEXTY:
        phi = 90.0
    else:
        fy = -1.0 if e.flip_y else 1.0
        phi = math.degrees(math.atan2(fy, math.tan(math.radians(e.shear))
                                      * fy))
    r = math.degrees(math.atan2(vy - cy, vx - cx)) - phi
    r = (r + 180.0) % 360.0 - 180.0
    if snap > 0.0:
        r = round(r / snap) * snap
    return max(-360.0, min(360.0, r))


def _shear_for(e, vx, vy):
    """The shear (degrees) that puts the shear handle on the ray from the
    centre through (vx, vy)."""
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    r = math.radians(e.rot)
    dx, dy = vx - cx, vy - cy
    ux = math.cos(r) * dx + math.sin(r) * dy
    uy = -math.sin(r) * dx + math.cos(r) * dy
    if abs(uy) < 1e-6:
        return e.shear
    return max(-80.0, min(80.0, math.degrees(math.atan(ux / uy))))


def _ensure_eid(s, e):
    if not e.eid:
        e.eid = s.vis_next_eid
        s.vis_next_eid += 1
    return e.eid


def _connect(s, src, dst):
    """Make the Value text `dst` read the input element `src`."""
    if src.kind != "INPUT" or dst.kind != "VALUE":
        return False
    dst.source_eid = _ensure_eid(s, src)
    return True


class JOYDRIVER_OT_view_press(Operator):
    bl_idname = "joydriver.view_press"
    bl_label = "Controller View Click"
    bl_options = {"REGISTER", "UNDO", "BLOCKING"}

    def _link_modal(self, context, event, s, e):
        r = context.region
        mx, my = event.mouse_region_x, event.mouse_region_y
        if event.type in {"ESC", "RIGHTMOUSE"}:
            _link["on"] = False
            context.area.tag_redraw()
            return {"CANCELLED"}
        if event.type == "MOUSEMOVE":
            _link["b"] = (mx, my)
            context.area.tag_redraw()
        elif event.type == "LEFTMOUSE" and event.value == "RELEASE":
            _link["on"] = False
            uid = _tab_uid(s)
            v2d = r.view2d
            scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                        - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
            j = -1
            hv = True
            for k, x in enumerate(s.vis_elems):       # a dot close by
                if (k != self._idx and x.tab == uid and x.visible
                        and _elem_visible(s, x) and not _elem_locked(s, x)
                        and _has_sockets(s, x, hv)
                        and (x.kind == "VALUE") == self._from_out):
                    sx, sy = _socket_pos(x, v2d)
                    if math.hypot(mx - sx, my - sy) <= 16.0:
                        j = k
                        break
            if j < 0:                                  # or the body
                j = _hit_elem(s, uid, *v2d.region_to_view(mx, my),
                              tol=8.0 / scale)
            if j == self._idx or (j >= 0 and _elem_locked(s, s.vis_elems[j])):
                j = -1
            if self._from_out:
                if j >= 0:
                    _connect(s, e, s.vis_elems[j])
            elif j >= 0:
                _connect(s, s.vis_elems[j], e)
            elif not _elem_locked(s, e):
                e.source_eid = 0                       # dropped in the air
            vis_dirty()
            context.area.tag_redraw()
            return {"FINISHED"}
        return {"RUNNING_MODAL"}

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        sc = _src(context.scene)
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
                and s.vis_elems[sel].tab == uid
                and not _elem_locked(s, s.vis_elems[sel])):
            e = s.vis_elems[sel]
            if e.kind == "LINE":
                for name, (hx, hy) in _line_handles(e).items():
                    rx, ry = v2d.view_to_region(hx, hy, clip=False)
                    if abs(mx - rx) <= 9 and abs(my - ry) <= 9:
                        self._mode = "H_" + name
                        self._idx = sel
                        break
            elif e.visible:
                hs = _handles(e, v2d)
                for name in ("FLIPX", "FLIPY", "ZTOP", "ZUP", "ZDOWN",
                             "ZBOTTOM", "ROT", "SHEAR",
                             "C0", "C1", "C2", "C3"):
                    if name not in hs:
                        continue
                    rx, ry = hs[name]
                    reach = 14.0 if name[0] in "FZ" else _HIT
                    if abs(mx - rx) > reach or abs(my - ry) > reach:
                        continue
                    if name[0] == "Z":              # where it sits in the stack
                        msg = _elem_action(s, name[1:], (0.0, 0.0))
                        if msg:
                            self.report({"WARNING"}, msg)
                        vis_dirty()
                        context.area.tag_redraw()
                        return {"FINISHED"}
                    if name in ("FLIPX", "FLIPY"):
                        if name == "FLIPX":
                            e.flip_x = not e.flip_x
                        else:
                            e.flip_y = not e.flip_y
                        context.area.tag_redraw()
                        return {"FINISHED"}
                    self._idx = sel
                    if name in ("ROT", "SHEAR"):
                        self._mode = name
                    else:
                        corners = _corners(e)
                        k = int(name[1])
                        self._mode = "RESIZE"
                        self._corner = k
                        self._anchor = corners[(k + 2) % 4]
                    break
        if (not self._mode and not locked and 0 <= sel < len(s.vis_elems)
                and s.vis_elems[sel].tab == uid
                and s.vis_elems[sel].kind == "VALUE"
                and not _elem_locked(s, s.vis_elems[sel])):
            for k, (hx, hy) in enumerate(_wire_ctrl(s, s.vis_elems[sel],
                                                    v2d)):
                if abs(mx - hx) <= _HIT and abs(my - hy) <= _HIT:
                    self._mode = "WH"
                    self._idx = sel
                    self._widx = k
                    break
        if not self._mode and not locked:
            hv = any(x.kind == "VALUE" and x.tab == uid
                     for x in s.vis_elems)
            for i, x in enumerate(s.vis_elems):
                if (x.tab != uid or not x.visible
                        or not _elem_visible(s, x)
                        or _elem_locked(s, x)
                        or not _has_sockets(s, x, hv)):
                    continue
                sx, sy = _socket_pos(x, v2d)
                if math.hypot(mx - sx, my - sy) <= _HIT + 1:
                    self._mode = "LINK"
                    self._idx = i
                    self._from_out = x.kind != "VALUE"
                    _link.update(on=True, a=(sx, sy), b=(mx, my),
                                 out=self._from_out)
                    break
        if not self._mode:
            i = _hit_elem(s, uid, *v2d.region_to_view(mx, my),
                          tol=8.0 / scale)
            if i < 0:
                s.vis_active_elem = -1
                context.area.tag_redraw()
                return {"PASS_THROUGH"}
            s.vis_active_elem = i
            if locked or _elem_locked(s, s.vis_elems[i]):   # select only
                context.area.tag_redraw()
                return {"FINISHED"}
            self._mode = "MOVE"
            self._idx = i
        e = s.vis_elems[self._idx]
        self._start = tuple(v2d.region_to_view(mx, my))
        self._orig = (e.x, e.y, e.w, e.h, e.x2, e.y2, e.bend)
        self._orig_t = (e.rot, e.shear)
        self._orig_h = [(h.u, h.v) for h in e.handles]
        self._orig_w = [(h.u, h.v) for h in e.wire_handles]
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        s = _cfg(context.scene)
        if self._idx >= len(s.vis_elems):
            return {"CANCELLED"}
        e = s.vis_elems[self._idx]
        if self._mode == "LINK":
            return self._link_modal(context, event, s, e)
        if event.type in {"ESC", "RIGHTMOUSE"}:
            e.x, e.y, e.w, e.h, e.x2, e.y2, e.bend = self._orig
            e.rot, e.shear = self._orig_t
            for pts, saved in ((e.handles, self._orig_h),
                               (e.wire_handles, self._orig_w)):
                for h, (hu, hv) in zip(pts, saved):
                    h.u, h.v = hu, hv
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
            elif self._mode.startswith("H_H"):
                k = int(self._mode[3:])
                if k < len(e.handles):
                    e.handles[k].u, e.handles[k].v = _uv_of(
                        (e.x, e.y), (e.x2, e.y2),
                        (_snap(vx, step), _snap(vy, step)))
            elif self._mode == "WH":
                src = _src_elem(s, e)
                if src is not None and self._widx < len(e.wire_handles):
                    h = e.wire_handles[self._widx]
                    h.u, h.v = _uv_of(
                        (src.x + src.w * 0.5, src.y + src.h * 0.5),
                        (e.x + e.w * 0.5, e.y + e.h * 0.5), (vx, vy))
            elif self._mode == "ROT":
                e.rot = _rot_for(e, vx, vy, 15.0 if event.shift else 0.0)
            elif self._mode == "SHEAR":
                e.shear = _shear_for(e, vx, vy)
            else:
                e.x, e.y, e.w, e.h = ox, oy, ow, oh    # measure from the start
                _resize_corner(e, self._corner, vx, vy, step, event.shift,
                               self._anchor)
            context.area.tag_redraw()
        return {"RUNNING_MODAL"}


class JOYDRIVER_OT_view_hover(Operator):
    """Follows the mouse over the controller view so the connection dots can
    appear on the element it is over. It never takes the event."""
    bl_idname = "joydriver.view_hover"
    bl_label = "Controller View Hover"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        try:
            s = _cfg(context.scene)
            i = _hover_for(s, context.region.view2d, event.mouse_region_x,
                           event.mouse_region_y)
            if i != _hover["idx"]:
                _hover["idx"] = i
                context.area.tag_redraw()
        except Exception:  # noqa: BLE001
            pass
        return {"PASS_THROUGH"}


class JOYDRIVER_OT_view_rmb(Operator):
    bl_idname = "joydriver.view_rmb"
    bl_label = "Controller View Right-Click"

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        s = _cfg(context.scene)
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


_KIND_GROUP = {"IMAGE": "images", "TEXT": "text", "VALUE": "text", "LINE": "drawings",
               "BOX": "drawings"}


class JOYDRIVER_UL_velems(UIList):
    """The elements of the active tab, the one in front at the top. The
    filter hides images, text and drawings (lines, arrows, boxes)."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False)
        col = row.row(align=True)
        col.scale_x = 0.55
        col.label(text="All" if not item.bank else str(item.bank))
        row.label(text=item.mapping if item.kind == "INPUT"
                  else item.kind.title())
        row.prop(item, "visible", text="", emboss=False,
                 icon="HIDE_OFF" if item.visible else "HIDE_ON")

    @_guarded("the element list", ([], []))
    def filter_items(self, context, data, propname):
        uid = _tab_uid(data)
        shown = {"images": data.vis_flt_images, "text": data.vis_flt_text,
                 "drawings": data.vis_flt_drawings}
        elems = getattr(data, propname)
        flags = []
        for e in elems:
            ok = (e.tab == uid and shown.get(_KIND_GROUP.get(e.kind), True)
                  and (data.vis_flt_banks or _elem_visible(data, e)))
            flags.append(self.bitflag_filter_item if ok else 0)
        n = len(elems)
        return flags, [n - 1 - i for i in range(n)]     # newest in front, on top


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
    moves = (("UP", "TRIA_UP"), ("DOWN", "TRIA_DOWN"))
    if kind == "ELEM":                          # front of the view = top
        moves = (("TOP", "TRIA_UP_BAR"),) + moves + (
            ("BOTTOM", "TRIA_DOWN_BAR"),)
    for action, icon in moves:
        op = col.operator("joydriver.vis_item", icon=icon, text="")
        op.kind, op.action = kind, action
    return col


class _ViewPanel:
    bl_space_type = "NODE_EDITOR"
    bl_region_type = "UI"
    bl_category = "BlendJoy"

    @classmethod
    def poll(cls, context):
        return _is_view(context)


def _draw_appearance(layout, s):
    """How the tabs and the bank tabs look: one collapsible section."""
    if hasattr(layout, "panel"):
        header, body = layout.panel("joydriver_vis_look", default_closed=True)
    else:                                       # very old Blender
        header, body = layout.row(), layout.box()
    header.label(text="Appearance", icon="COLOR")
    if body is None:
        return
    body.use_property_split = True
    body.use_property_decorate = False
    body.prop(s, "vis_label_pos")
    body.separator()
    body.label(text="Tabs")
    body.prop(s, "vis_tab_height")
    body.prop(s, "vis_tab_font")
    t = _active_tab(s)
    if t is not None:
        box = body.box()
        box.enabled = not t.lock
        box.label(text="Selected tab: " + t.name)
        box.prop(t, "label", placeholder="Same as the name")
        box.prop(t, "icon")
        row = box.row(align=True)
        row.prop(t, "use_color")
        sub = row.row()
        sub.active = t.use_color
        sub.prop(t, "color", text="")
    body.separator()
    body.label(text="Bank tabs")
    body.prop(s, "vis_show_banks")
    col = body.column()
    col.active = s.vis_show_banks
    col.prop(s, "vis_bank_height")
    col.prop(s, "vis_bank_font")
    box = col.box()
    if s.active_bank == 0:
        box.label(text="Selected bank: All")
        box.prop(s, "bank_all_label", placeholder="All")
        box.prop(s, "bank_all_icon")
    else:
        n = min(max(1, s.bank_list_index + 1), max(1, s.bank_count))
        info = _bank_entry(s, n)
        if info is not None:
            box.label(text="Selected bank: " + _bank_name(s, n))
            box.prop(info, "label", placeholder="Same as the name")
            box.prop(info, "icon")


class JOYDRIVER_PT_vis_tabs(_ViewPanel, Panel):
    bl_label = "Tabs and Banks"
    bl_idname = "JOYDRIVER_PT_vis_tabs"

    @_guarded("a controller view panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = _cfg(context.scene)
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
            col.prop(t, "bank_pick")
            col.prop(t, "device")
        layout.prop(s, "vis_follow_bank")
        layout.separator()
        layout.label(text="Banks")
        _draw_all_row(layout, s)
        layout.template_list("JOYDRIVER_UL_banks", "", s, "bank_info", s,
                             "bank_list_index", rows=4)
        _draw_appearance(layout, s)


def _draw_text_box_style(col, e):
    """Fill and outline of a text block."""
    box = col.box()
    box.prop(e, "use_fill")
    sub = box.column()
    sub.active = e.use_fill
    sub.prop(e, "fill_color")
    sub.prop(e, "fill_opacity")
    box.prop(e, "use_outline")
    sub = box.column()
    sub.active = e.use_outline
    sub.prop(e, "line_color")
    sub.prop(e, "thickness")
    sub.prop(e, "dash")
    box.prop(e, "corner")


def _draw_transform(col, e):
    """Rotation, shear and flips of an element."""
    box = col.box()
    box.label(text="Transform")
    box.prop(e, "rot")
    if e.kind not in _TEXTY:
        box.prop(e, "shear")
        row = box.row(align=True)
        row.prop(e, "flip_x", toggle=True, icon="MOD_MIRROR")
        row.prop(e, "flip_y", toggle=True, icon="MOD_MIRROR")


class JOYDRIVER_PT_vis_elems(_ViewPanel, Panel):
    bl_label = "Elements"
    bl_idname = "JOYDRIVER_PT_vis_elems"

    @_guarded("a controller view panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = _cfg(context.scene)
        row = layout.row(align=True)
        row.prop(s, "vis_flt_images", text="", toggle=True,
                 icon="IMAGE_DATA")
        row.prop(s, "vis_flt_text", text="", toggle=True, icon="FONT_DATA")
        row.prop(s, "vis_flt_drawings", text="", toggle=True,
                 icon="SORTSIZE")
        row.prop(s, "vis_flt_banks", text="", toggle=True, icon="MOD_ARRAY")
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
        layout.operator("joydriver.vis_add_text", text="Value Text",
                        icon="DRIVER").value = True
        row = layout.row(align=True)
        row.operator("joydriver.vis_add_line", text="Line",
                     icon="SORTSIZE").style = "LINE"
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
        if not locked and _bank_locked(s, e.bank):
            locked = True
            layout.label(text="The bank of this element is locked",
                         icon="LOCKED")
        col = layout.column()
        col.enabled = not locked
        col.prop(e, "visible", icon="HIDE_OFF" if e.visible else "HIDE_ON")
        col.prop(e, "bank_pick")
        if e.kind == "LINE":
            col.prop(e, "name")
            col.prop(e, "arrow")
            col.prop(e, "line_color")
            col.prop(e, "thickness")
            col.prop(e, "dash")
            col.prop(e, "curve_count")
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
            _draw_transform(col, e)
            return
        if e.kind == "VALUE":
            src = _src_elem(s, e)
            col.prop(e, "text", text="Format")
            col.label(text="{} is replaced by the number", icon="INFO")
            if src is not None:
                row = col.row(align=True)
                row.label(text="Connected to: " + (src.name or src.mapping),
                          icon="LINKED")
                row.operator("joydriver.vis_unlink", text="", icon="X")
            else:
                col.label(text="Drag from the dot of an input element "
                               "to this text's dot", icon="UNLINKED")
                col.prop_search(e, "mapping", s, "mappings", text="Mapping")
            col.prop(e, "value_digits")
            col.prop(e, "font_size")
            col.prop(e, "align")
            col.prop(e, "text_color")
            _draw_text_box_style(col, e)
            col.prop(e, "wire_color")
            col.prop(e, "wire_thickness")
            col.prop(e, "wire_count")
            col.separator()
            col.prop(e, "x")
            col.prop(e, "y")
            col.prop(e, "w")
            col.prop(e, "h")
            _draw_transform(col, e)
            return
        if e.kind == "TEXT":
            col.prop(e, "text")
            col.prop(e, "font_size")
            col.prop(e, "align")
            col.prop(e, "text_color")
            _draw_text_box_style(col, e)
            col.separator()
            col.prop(e, "x")
            col.prop(e, "y")
            col.prop(e, "w")
            col.prop(e, "h")
            _draw_transform(col, e)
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
            _draw_transform(col, e)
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
        col.prop(e, "show_value")
        if e.show_value:
            col.prop(e, "value_digits")
        col.separator()
        col.prop(e, "x")
        col.prop(e, "y")
        col.prop(e, "w")
        col.prop(e, "h")
        _draw_transform(col, e)


class JOYDRIVER_PT_vis_layers(_ViewPanel, Panel):
    bl_label = "Pictures"
    bl_idname = "JOYDRIVER_PT_vis_layers"
    bl_parent_id = "JOYDRIVER_PT_vis_elems"

    @classmethod
    def poll(cls, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return (_is_view(context) and 0 <= i < len(s.vis_elems)
                and s.vis_elems[i].tab == _tab_uid(s))

    @_guarded("a controller view panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = _cfg(context.scene)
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
        col.enabled = not _elem_locked(s, e)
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
        s = _cfg(context.scene)
        layout.prop(s, "vis_snap")
        layout.prop(s, "vis_grid")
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
        col.label(text="Right-click a tab or bank: name, label, icon, colour")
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
        owners = _all_owners(True)
        paths = [layer.image for sc in owners
                 for e in sc.joydriver.vis_elems for layer in e.layers
                 if layer.image]
        paths += [b.icon for sc in owners
                  for b in sc.joydriver.bank_info if b.icon]
        paths += [t.icon for sc in owners
                  for t in sc.joydriver.vis_tabs if t.icon]
        paths += [sc.joydriver.bank_all_icon for sc in owners
                  if sc.joydriver.bank_all_icon]
        vis_refresh(paths)
        try:
            vis_apply_colorspace(_cfg(bpy.context.scene).vis_pic_fix)
        except Exception:  # noqa: BLE001
            pass
    if now - _v["t_shape"] > 0.5:
        _v["t_shape"] = now
        for sc in _all_owners():
            _auto_shape(sc.joydriver)
    for sc in _all_owners():
        s = sc.joydriver
        last = _v["bank"].get(_scope(sc))
        if last != s.active_bank:
            _v["bank"][_scope(sc)] = s.active_bank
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
    JOYDRIVER_OT_vis_unlink,
    JOYDRIVER_OT_view_hover,
    *_DROP_CLASSES,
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
                    ("joydriver.view_hover", "MOUSEMOVE", "ANY"),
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
