# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: the controller view.

The view is an editor of its own in the Editor Type menu (a custom node
tree type with the MONKEY icon). Its canvas is drawn with the gpu module
over the node editor's region, and the view2d of that region gives it
panning and zooming for free. Its sidebar (N) holds the lists and settings.

  tabs        one canvas each (for a controller, a bank, or anything else);
              a tab can be tied to a bank and then takes the bank's color
  nodes    a button, stick, trigger ... that follows one mapping
  pictures    layers of a node, each shown at rest, while active, or
              while pushed positive or negative
  bank strip  the banks along the bottom, with their colors and names

Clicking selects tabs, banks and nodes; dragging moves a node and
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
from . import widgets as _widgets
from . import colorview as _colorview
from . import zoomview as _zoomview
from . import slots as _slots
from .nodes import ref_value as _ref_value
from .zoomview import zv as _zv
from .common import (_redraw_ui, _set_any, _advanced, _CARRIER_NAME, _LinkedView, _all_owners, _copy_mapping_driver, _bank_color, _bank_locked,
                     _cfg, _scope, _src, _bank_entry, _bank_label,
                     _draw_all_row,
                     _bank_muted, _bank_name,
                     _carrier, _is_angle, _is_trigger, _low, _mode_of, _out, _out_scale,
                     _driver_path, _eff_source, _guarded, _mapping_devices,
                     _rt)
from .processing import _return_origin, _tr_chan, _tr_values
from .props import _TR_LABELS, _VIS_SHOW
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


def _xy_values(sc, s, e, v):
    """The X and Y input values of a node, for the pictures that show
    on Positive / Negative X / Y. A hat or button pair counts as pressed or
    not (like its lighting); an axis is its position."""
    def one(name, fallback):
        m = s.mappings.get(name) if name else None
        if m is None:
            return 0.0
        if m.source in ("BUTTON_PAIR", "HAT_X", "HAT_Y"):
            pos, neg = _hat_pressed(sc, m)
            return 1.0 if pos else -1.0 if neg else 0.0
        return fallback if fallback is not None else _state_of(
            sc, s, name)[0]
    e = _in_elem(s, e)
    return one(e.mapping, v), one(e.mapping_y, None)


def _elem_state(sc, s, e):
    return _state_of(sc, s, _in_elem(s, e).mapping)


def _state_of(sc, s, name):
    """(value, in_bank, found) of the input a node follows.

    The node follows the mapping's own variable (the value in the list,
    after dead zone, curve, range, toggle, smoothing and the rest), not the
    device. The variable is turned back into a position: 0 at rest, 1 for a
    pressed button or an axis at its maximum, -1 at its minimum. `in_bank` is
    False when the mapping belongs to another bank."""
    m = s.mappings.get(name) if name else None
    if m is None:
        return 0.0, True, False
    if m.source in ("TRANSFORM", "NUMBER", "LIST", "COLOR",
                    "RANDOM", "LOGIC", "COMPARE", "MATH", "EXTERNAL", "FRAME",
                    "SMOOTH") or _is_angle(m):   # no sides to light
        return 0.0, (not m.bank) or not s.active_bank \
            or m.bank == s.active_bank, True
    low = _low(m)
    span = m.out_max - low
    scale = _out_scale(m)
    val = _out(sc.name, m)
    n = 0.0 if span == 0 else (val / scale - low) / span
    n = max(0.0, min(1.0, n))
    eff = _eff_source(m)
    if m.source == "WAVE":
        v = 2.0 * n - 1.0
    elif m.source == "ANIM":
        v = n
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


_SINK = ("VALUE", "IMAGE")      # elements with a connection dot to link to


def _in_elem(s, e):
    """The node whose input a node reads: an image linked to an input
    node reads that one, anything else reads itself."""
    if getattr(e, "kind", "") == "IMAGE" and e.source_eid:
        src = _src_elem(s, e)
        if src is not None and src.kind == "INPUT":
            return src
    return e


def _src_elem(s, e):
    """The node a Value text or an image is connected to, or None."""
    if not e.source_eid:
        return None
    for o in s.vis_elems:
        if o.eid == e.source_eid:
            return o
    return None


def _elem_value(sc, s, e):
    """The output value of the mapping a node follows (a Value text:
    the mapping of the node it is connected to), or None."""
    name = e.mapping
    if e.kind == "VALUE" and len(getattr(e, "val_in", ())):
        v = _ref_value(sc.name, e.val_in[0].ref)
        return v
    if e.kind == "VALUE":
        src = _src_elem(s, e)
        if src is not None:
            name = src.mapping
    m = s.mappings.get(name) if name else None
    return None if m is None else _out(sc.name, m)


def _elem_multi(sc, s, e):
    """[(name, value)] of every variable of an input node that has
    several (a 7-Axis Transform, two axes, two hats), else None."""
    if e is None or e.kind != "INPUT" or not e.mapping:
        return None
    tm = _tr_map(s, e)
    if tm is not None:
        return [(_TR_LABELS[t], v) for t, v in
                zip(_TR_IDX, _tr_values(sc.name, tm))]
    pair = _element_mappings(s, e)
    if len(pair) > 1:
        out = []
        for _label, name in pair:
            m = s.mappings.get(name)
            out.append((name, None if m is None else _out(sc.name, m)))
        return out
    return None


def _value_lines(sc, s, e):
    """What a Value text connected to a node with several variables
    shows: a line for each, "name: value". None for an ordinary one."""
    if e.kind != "VALUE":
        return None
    vin = getattr(e, "val_in", ())
    if len(vin) >= 2:                      # one line for each input
        rows = []
        for v in vin:
            lab = v.label or _ref_label(s, v.ref)
            rows.append("%s: %s" % (lab, _value_str(e, _ref_value(sc.name,
                                                                 v.ref))))
        return "\n".join(rows)
    if len(vin):
        return None
    multi = _elem_multi(sc, s, _src_elem(s, e))
    if multi is None:
        return None
    return "\n".join("%s: %s" % (n, _value_str(e, v)) for n, v in multi)


def _value_str(e, val):
    """The number with the node's decimals; "-" when there is none."""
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


_COMPARE = ("EQUALS", "GREATER", "GREATER_EQ", "LESS", "LESS_EQ")
_NO_FADE = ("ALWAYS", "IDLE", "MAXIMUM", "MINIMUM", "MAX_X", "MIN_X",
            "MAX_Y", "MIN_Y") + _COMPARE


def _cmp_ok(layer, num):
    """Does a comparison picture's condition hold for `num` (output value,
    rest value, automatic tolerance)?"""
    c = getattr(layer, "compare", 0.0)
    val, show = num[0], layer.show
    eps = 1e-6 * max(1.0, abs(c))           # (Compare is stored as a float32)
    if show == "EQUALS":
        m = getattr(layer, "margin", 0.0)
        return abs(val - c) <= (m if m > 0.0 else num[2]) + eps
    if show == "GREATER":
        return val > c + eps
    if show == "GREATER_EQ":
        return val >= c - eps
    if show == "LESS":
        return val < c - eps
    return val <= c + eps


def _pick_compare(layers, num):
    """Index of the one comparison picture that shows: of those whose
    condition holds, the one whose Compare value is closest to the output
    (the first of them on a tie). -1 for none."""
    best, bd = -1, None
    if num is None:
        return -1
    for i, ly in enumerate(layers):
        if ly.show in _COMPARE and _cmp_ok(ly, num):
            d = abs(num[0] - getattr(ly, "compare", 0.0))
            if bd is None or d < bd - 1e-12:
                best, bd = i, d
    return best


def _layer_alpha(layer, v, dim, vx=None, vy=0.0, num=None):
    """The opacity to draw a layer at for an input value `v` (`vx` and `vy`
    are the X and Y inputs of a node with two), or 0 to skip it. `num`
    is (output value, rest value, tolerance) for a node whose input is a
    number (Increment, Speed, Button Set), else None."""
    show = layer.show
    active = v != 0.0
    x = v if vx is None else vx
    if num is not None:
        active = abs(num[0] - num[1]) > num[2]
    hi = 1.0 - getattr(layer, "end_margin", 0.05)
    ok = (show == "ALWAYS" or (show == "IDLE" and not active)
          or (show == "ACTIVE" and active)
          or (show == "POSITIVE" and v > 0.0)
          or (show == "NEGATIVE" and v < 0.0)
          or (show == "POS_X" and x > 0.0)
          or (show == "NEG_X" and x < 0.0)
          or (show == "POS_Y" and vy > 0.0)
          or (show == "NEG_Y" and vy < 0.0)
          or (show == "MAXIMUM" and v >= hi)
          or (show == "MINIMUM" and v <= -hi)
          or (show == "MAX_X" and x >= hi)
          or (show == "MIN_X" and x <= -hi)
          or (show == "MAX_Y" and vy >= hi)
          or (show == "MIN_Y" and vy <= -hi))
    if not ok and num is not None and show in _COMPARE:
        ok = _cmp_ok(layer, num)
    if not ok:
        return 0.0
    a = layer.opacity
    if layer.fade and show not in _NO_FADE:
        a *= min(1.0, abs({"POS_X": x, "NEG_X": x, "POS_Y": vy,
                           "NEG_Y": vy}.get(show, v)))
    return a * (_DIM if dim else 1.0)


def _numeric_map(s, e):
    """The mapping of a node whose input is a number (Increment, Speed
    or a Button Set), else None."""
    e = _in_elem(s, e)
    m = (s.mappings.get(e.mapping)
         if e.kind in ("INPUT", "IMAGE") and e.mapping else None)
    if m is None:
        return None
    if m.source == "BUTTON_SET" or _mode_of(m) in ("STEP", "RATE"):
        return m
    return None


def _num_state(sc, m):
    """(output value, rest value, tolerance) of a numeric mapping, in its
    output units."""
    k = _out_scale(m) or 1.0
    step = abs(getattr(m, "step_amount", 0.0))
    tol = 0.5 * step if (_mode_of(m) == "STEP" and step > 0.0) else 1e-3
    val = None
    try:                                    # what the drivers read
        val = float(_carrier(sc)[m.name])
    except Exception:  # noqa: BLE001
        pass
    if val is None:
        val = _rt["out"].get((sc.name, m.name))
    if val is None:                         # not run yet: at its origin
        return m.out_rest, m.out_rest, tol
    return val / k, m.out_rest, tol


def _show_kind(s, e):
    """What a picture of node `e` can react to: "BUTTON", "AXIS", "HAT",
    "TWO" (two axes or two hats), "NUMBER" or "BASIC"."""
    e = _in_elem(s, e)
    m = (s.mappings.get(e.mapping)
         if e.kind in ("INPUT", "IMAGE") and e.mapping else None)
    if m is None or m.source == "TRANSFORM":
        return "BASIC"
    if _two_hats(s, e) is not None:
        return "TWO"
    if _axis_map(s, e.mapping) is not None and e.drag_mode == "STICK":
        return "TWO"
    if _numeric_map(s, e) is not None:
        return "NUMBER"
    eff = _eff_source(m)
    if eff == "BUTTON":
        return "BUTTON"
    if eff in ("HAT_X", "HAT_Y"):
        return "HAT"
    return "AXIS"


_SHOW_CHOICES = {
    "BASIC": ("ALWAYS", "IDLE", "ACTIVE"),
    "BUTTON": ("ALWAYS", "IDLE", "ACTIVE"),
    "AXIS": ("ALWAYS", "IDLE", "ACTIVE", "MINIMUM", "NEGATIVE", "POSITIVE",
             "MAXIMUM"),
    "HAT": ("ALWAYS", "IDLE", "ACTIVE", "MINIMUM", "MAXIMUM"),
    "TWO": ("ALWAYS", "IDLE", "ACTIVE", "MAX_X", "POS_X", "NEG_X", "MIN_X",
            "MAX_Y", "POS_Y", "NEG_Y", "MIN_Y"),
    "NUMBER": ("ALWAYS", "IDLE", "EQUALS", "GREATER", "GREATER_EQ", "LESS",
               "LESS_EQ"),
}


def _show_choices(s, e):
    """The Show When choices that make sense for node `e`."""
    return _SHOW_CHOICES[_show_kind(s, e)]


_REST_FILL = (0.19, 0.19, 0.21)
_REST_EDGE = (0.40, 0.40, 0.44)
_PEAK = 0.85            # beyond this the Maximum / Minimum color takes over


def _mixc(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def _elem_colors(e, v):
    """(fill, edge) of a node's shape for an input value `v`.

    Rest is the color at 0. Positive (or Negative) blends in as the input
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
    pos = tuple(e.color) if getattr(e, "use_pos", True) else rest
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
_USE_SLOTS = ("use_pos", "use_rest", "use_neg", "use_max", "use_min")
_FACTORY = {"color": (0.35, 0.65, 1.0), "color_rest": (0.19, 0.19, 0.21),
            "color_neg": (1.0, 0.55, 0.25), "color_max": (1.0, 1.0, 1.0),
            "color_min": (1.0, 0.2, 0.2), "use_pos": True, "use_rest": False,
            "use_neg": False, "use_max": False, "use_min": False}


def _prefs():
    try:
        return bpy.context.preferences.addons[__package__].preferences
    except Exception:  # noqa: BLE001
        return None


def _default_colors():
    """The default color set that new input nodes start with: the one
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
    """Give a node the color set `d` (default: the default set)."""
    d = d or _default_colors()
    for k in _COLOR_SLOTS:
        setattr(e, k, tuple(d[k]))
    for k in _USE_SLOTS:
        setattr(e, k, bool(d[k]))


def _apply_to_elements(s, all_tabs=False, d=None):
    """Apply the default colors to the input nodes of the active tab (or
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


_LOCKED_BANK = "The bank of this node is locked"


def _elem_locked(s, e):
    """True when a node cannot be edited: its tab or its bank is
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


# ---- line anchors ----------------------------------------------------------
#
# A line end can snap to one of nine points of a node (corners, middle of
# each edge, centre). It is only a look: nothing flows. The line follows
# when the node moves, as a wire would.

_ANC_NAMES = ("Bottom Left", "Bottom", "Bottom Right", "Left", "Centre",
              "Right", "Top Left", "Top", "Top Right")


def _anc_pos(t, k):
    """The view position of anchor point k (0-8) of node t."""
    c, r = k % 3, k // 3
    return _xf(t, t.x + t.w * c * 0.5, t.y + t.h * r * 0.5, _elem_mat(t))


def _anc_point(e, which):
    """Where end "a" or "b" of line e is held by a node, else None."""
    eid = getattr(e, "anc_" + which, 0)
    if not eid or getattr(e, "parent_eid", 0):
        return None
    try:
        elems = e.id_data.joydriver.vis_elems
    except Exception:  # noqa: BLE001 (no owner: no anchors)
        return None
    for t in elems:
        if t.eid == eid:
            if t is e or t.kind == "LINE":
                return None
            return _anc_pos(t, getattr(e, "anc_%s_pt" % which, 0))
    return None


def _ends(e):
    """The two ends of a line in its own plane, anchors applied."""
    return (_anc_point(e, "a") or (e.x, e.y),
            _anc_point(e, "b") or (e.x2, e.y2))


def _anc_snap(s, e, vx, vy, tol):
    """(eid, point, x, y) of the anchor nearest the view point within
    `tol`, on another node of the line's tab, else None."""
    best, bd = None, tol
    for t in s.vis_elems:
        if (t is e or t.tab != e.tab or t.kind == "LINE" or not t.visible
                or not t.eid):
            continue
        for k in range(9):
            x, y = _anc_pos(t, k)
            d = math.hypot(vx - x, vy - y)
            if d <= bd:
                best, bd = (t.eid, k, x, y), d
    return best


def _anc_bake(e):
    """Make the held ends the line's own (before moving the whole line)."""
    if getattr(e, "anc_a", 0) or getattr(e, "anc_b", 0):
        (e.x, e.y), (e.x2, e.y2) = _ends(e)
        e.anc_a = e.anc_b = 0


def _line_points(e, n=14):
    """The line as points: two for a straight one, else a smooth curve
    through its handles."""
    a, b = _ends(e)
    if not len(e.handles):
        pts = [a, b]
    else:
        pts = _spline([a] + _uv_points(a, b, e.handles) + [b], n)
    if getattr(e, "parent_eid", 0):
        pts = [_to_world(e, *p) for p in pts]
    return pts


def _line_handles(e):
    """Where the handles of a selected line are, in view space (the curve
    passes through the numbered ones)."""
    a, b = _ends(e)
    out = {"START": a, "END": b}
    for k, p in enumerate(_uv_points(a, b, e.handles)):
        out["H%d" % k] = p
    if getattr(e, "parent_eid", 0):
        out = {k: _to_world(e, *p) for k, p in out.items()}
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
    """An input node with a picture drops its shape (the picture takes
    its place); when the picture is removed or cannot be loaded the shape
    comes back. Done from the timer, never while drawing."""
    for e in s.vis_elems:
        if e.kind != "INPUT":
            continue
        sm = _set_map(s, e)
        if sm is not None:                  # a picture slot for each button
            try:
                while len(e.cells) < len(sm.bset):
                    e.cells.add()
            except Exception:  # noqa: BLE001 (linked data cannot be added to)
                pass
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


_POLY_SHAPES = ("CROSS", "HALF", "TRIGGER")
_poly_cache = {}


def _shape_poly(shape, w, h):
    """Corner points (counter-clockwise, in a w by h box at the origin) of
    a D-pad cross, a half circle (flat side down) or a trigger (a square
    with a half circle cut out of its top edge)."""
    if shape == "CROSS":
        a, b, c, d = w / 3.0, w * 2.0 / 3.0, h / 3.0, h * 2.0 / 3.0
        return [(a, 0), (b, 0), (b, c), (w, c), (w, d), (b, d), (b, h),
                (a, h), (a, d), (0, d), (0, c), (a, c)]
    if shape == "HALF":
        n = 28
        return [(w * 0.5 + w * 0.5 * math.cos(math.pi * j / n),
                 h * math.sin(math.pi * j / n)) for j in range(n + 1)]
    if shape == "TRIGGER":
        r = min(w * 0.3, h * 0.8)
        n = 20
        pts = [(0, 0), (w, 0), (w, h)]
        pts += [(w * 0.5 + r * math.cos(math.pi * j / n),
                 h - r * math.sin(math.pi * j / n)) for j in range(n + 1)]
        pts.append((0, h))
        return pts
    return [(0, 0), (w, 0), (w, h), (0, h)]


def _ear_clip(poly):
    """Triangles of a simple counter-clockwise polygon."""
    pts = list(range(len(poly)))
    tris = []

    def cross(o, a, b):
        return ((poly[a][0] - poly[o][0]) * (poly[b][1] - poly[o][1])
                - (poly[a][1] - poly[o][1]) * (poly[b][0] - poly[o][0]))

    def inside(p, a, b, c):
        return (cross(a, b, p) >= -1e-9 and cross(b, c, p) >= -1e-9
                and cross(c, a, p) >= -1e-9)

    guard = 0
    while len(pts) > 3 and guard < 10000:
        guard += 1
        for i in range(len(pts)):
            a, b, c = pts[i - 1], pts[i], pts[(i + 1) % len(pts)]
            if cross(a, b, c) <= 1e-12:
                continue
            if any(inside(q, a, b, c) for q in pts if q not in (a, b, c)):
                continue
            tris.append((poly[a], poly[b], poly[c]))
            pts.pop(i)
            break
        else:
            break
    if len(pts) == 3:
        tris.append(tuple(poly[i] for i in pts))
    return tris


def _shape_tris(shape, w, h):
    key = (shape, round(w, 3), round(h, 3))
    t = _poly_cache.get(key)
    if t is None:
        t = _poly_cache[key] = _ear_clip(_shape_poly(shape, w, h))
    return t


def _pt_in_poly(poly, x, y):
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _clip_poly(pts, nx, ny, c):
    """The part of a convex polygon where nx * x + ny * y >= c."""
    out = []
    n = len(pts)
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        da = nx * a[0] + ny * a[1] - c
        db = nx * b[0] + ny * b[1] - c
        if da >= 0:
            out.append(a)
        if (da >= 0) != (db >= 0):
            f = da / (da - db)
            out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
    return out


def _poly_regions(e, planes, reg):
    """Region polygons of a shaped node cut by half planes (given in the
    view as (nx, ny, c): nx * x + ny * y >= c)."""
    out = []
    for tri in _shape_tris(e.shape, e.w, e.h):
        p = [(e.x + x, e.y + y) for x, y in tri]
        for pl in planes:
            p = _clip_poly(p, *pl)
            if len(p) < 3:
                break
        if len(p) >= 3:
            out.append([reg(*q) for q in p])
    return out


def _half_planes(e, vert, positive):
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    sgn = 1.0 if positive else -1.0
    return [(0.0, sgn, sgn * cy)] if vert else [(sgn, 0.0, sgn * cx)]


def _side_planes(e, side):
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    a, b = 1.0 / max(e.w * 0.5, 1e-6), 1.0 / max(e.h * 0.5, 1e-6)
    ex, ey = cx * a, cy * b          # u = a*x - ex, v = b*y - ey
    sgn = {"R": (1, 1), "T": (1, 1), "L": (-1, -1), "B": (-1, -1)}[side]
    # R: u-v >= 0 and u+v >= 0; T: v-u >= 0 and v+u >= 0
    # L: -u-v >= 0 and -u+v >= 0; B: -v-u >= 0 and -v+u >= 0
    table = {"R": [(1, -1), (1, 1)], "T": [(-1, 1), (1, 1)],
             "L": [(-1, -1), (-1, 1)], "B": [(-1, -1), (1, -1)]}[side]
    return [(su * a, sv * b, su * ex + sv * ey) for su, sv in table]


def _fan_all(polys, color):
    for poly in polys:
        _fan(poly, color)


def _dline(e, reg, quad, color):
    """A thin line (a convex quad in the region) drawn over the node, cut
    to the node's shape. Not drawn when the node hides its dividers."""
    if _advanced() and not getattr(e, "show_divider", True):
        return
    if e.shape not in _POLY_SHAPES:
        _fan(quad, color)
        return
    area = sum(quad[i][0] * quad[(i + 1) % 4][1]
               - quad[(i + 1) % 4][0] * quad[i][1] for i in range(4))
    q = quad if area >= 0 else quad[::-1]
    for tri in _shape_tris(e.shape, e.w, e.h):
        p = [reg(e.x + x, e.y + y) for x, y in tri]
        if sum(p[i][0] * p[(i + 1) % 3][1] - p[(i + 1) % 3][0] * p[i][1]
               for i in range(3)) < 0:
            p = p[::-1]
        for i in range(4):
            a, b = q[i], q[(i + 1) % 4]
            nx, ny = -(b[1] - a[1]), b[0] - a[0]
            p = _clip_poly(p, nx, ny, nx * a[0] + ny * a[1])
            if len(p) < 3:
                break
        if len(p) >= 3:
            _fan(p, color)


def _poly_border(pts, width, color):
    """The border of a polygon in the region: a band `width` wide just
    inside every edge."""
    n = len(pts)
    area = sum(pts[i][0] * pts[(i + 1) % n][1]
               - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))
    sgn = 1.0 if area >= 0 else -1.0
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        dx, dy = b[0] - a[0], b[1] - a[1]
        ln = math.hypot(dx, dy)
        if ln < 1e-9:
            continue
        ix, iy = -dy / ln * sgn * width, dx / ln * sgn * width
        _fan([a, b, (b[0] + ix, b[1] + iy), (a[0] + ix, a[1] + iy)], color)


def _pose_of(e):
    """(dx, dy, rot) a dragged virtual axis node is shown at, or None.
    rot is in degrees, counter-clockwise like the node's own rotation."""
    if e.kind != "INPUT" or not e.mapping:
        return None
    k = (_v.get("scope", ""), e.mapping)
    pose = _rt["virt_pose"].get(k)
    return pose if pose is not None else _rt["live_pose"].get(k)


_ID_POSE = (0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0)


def _pose_parts(e):
    """(dx, dy, rot, sx, sy, tan_hx, tan_hy) of a node's pose. A pose
    of three numbers (a dragged axis or encoder) has no scale or shear, and
    text only moves and turns."""
    p = _pose_of(e)
    if p is None:
        return 0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0
    if len(p) < 7 or e.kind in _TEXTY:
        return p[0], p[1], p[2], 1.0, 1.0, 0.0, 0.0
    lim = lambda a: math.tan(math.radians(max(-80.0, min(80.0, a))))
    return p[0], p[1], p[2], p[3], p[4], lim(p[5]), lim(p[6])


def _elem_mat(e):
    """The 2x2 map (a, b, c, d) a node applies to a point's offset from
    its centre: flip, then shear, then the pose's scale and shear, then
    rotate. Text only rotates, and lines are not transformed (their ends are
    edited directly)."""
    if e.kind == "LINE":
        return 1.0, 0.0, 0.0, 1.0
    _dx, _dy, prot, sx, sy, thx, thy = _pose_parts(e)
    rot = getattr(e, "rot", 0.0) + prot
    if e.kind in _TEXTY:
        fx = fy = 1.0
        sh = 0.0
    else:
        fx = -1.0 if getattr(e, "flip_x", False) else 1.0
        fy = -1.0 if getattr(e, "flip_y", False) else 1.0
        sh = math.tan(math.radians(getattr(e, "shear", 0.0)))
    ba, bb, bc, bd = fx, sh * fy, 0.0, fy
    if sx != 1.0 or sy != 1.0 or thx or thy:
        ha, hb, hc, hd = sx, thx * sy, thy * sx, sy      # shear x scale
        ba, bb, bc, bd = (ha * ba + hb * bc, ha * bb + hb * bd,
                          hc * ba + hd * bc, hc * bb + hd * bd)
    r = math.radians(rot)
    cr, sr = math.cos(r), math.sin(r)
    return (cr * ba - sr * bc, cr * bb - sr * bd,
            sr * ba + cr * bc, sr * bb + cr * bd)


def _plain(e):
    """True when the node is drawn as an upright rectangle."""
    return (_elem_mat(e) == (1.0, 0.0, 0.0, 1.0)
            and not getattr(e, "parent_eid", 0))


# ---- parents: an affine map is (a, b, c, d, tx, ty) -----------------------

def _aff_apply(f, x, y):
    return f[0] * x + f[1] * y + f[4], f[2] * x + f[3] * y + f[5]


def _aff_mul(f, g):
    """f after g."""
    return (f[0] * g[0] + f[1] * g[2], f[0] * g[1] + f[1] * g[3],
            f[2] * g[0] + f[3] * g[2], f[2] * g[1] + f[3] * g[3],
            f[0] * g[4] + f[1] * g[5] + f[4],
            f[2] * g[4] + f[3] * g[5] + f[5])


def _aff_inv(f):
    det = f[0] * f[3] - f[1] * f[2]
    if abs(det) < 1e-9:
        return None
    ia, ib, ic, id_ = f[3] / det, -f[1] / det, -f[2] / det, f[0] / det
    return (ia, ib, ic, id_, -(ia * f[4] + ib * f[5]),
            -(ic * f[4] + id_ * f[5]))


_pc = {"p": 0, "n": -1, "map": {}}


def _parent_of(e):
    """The node `e` is parented to, or None."""
    pe = getattr(e, "parent_eid", 0)
    if not pe:
        return None
    try:
        s = e.id_data.joydriver
        els = s.vis_elems
        n = len(els)
        ptr = s.as_pointer()
    except Exception:  # noqa: BLE001
        return None
    idx = _pc["map"].get(pe) if (_pc["p"] == ptr and _pc["n"] == n) else None
    if idx is None or idx >= n or els[idx].eid != pe:
        _pc["map"] = {x.eid: i for i, x in enumerate(els) if x.eid}
        _pc["p"], _pc["n"] = ptr, n
        idx = _pc["map"].get(pe)
        if idx is None:
            return None
    return els[idx]


def _pose_aff(e):
    """What a node's pose does to a child: the map of the layout
    (rest) plane that moves, scales, shears and turns about the node's
    centre. None when the node has no pose."""
    if _pose_of(e) is None:
        return None
    dx, dy, prot, sx, sy, thx, thy = _pose_parts(e)

    def rot2(a):
        c, s_ = math.cos(math.radians(a)), math.sin(math.radians(a))
        return c, -s_, s_, c

    def mul2(p, q):
        return (p[0] * q[0] + p[1] * q[2], p[0] * q[1] + p[1] * q[3],
                p[2] * q[0] + p[3] * q[2], p[2] * q[1] + p[3] * q[3])

    er = getattr(e, "rot", 0.0)
    hs = (sx, thx * sy, thy * sx, sy)
    a = mul2(rot2(prot), mul2(rot2(er), mul2(hs, rot2(-er))))
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    return (a[0], a[1], a[2], a[3],
            cx + dx - (a[0] * cx + a[1] * cy),
            cy + dy - (a[2] * cx + a[3] * cy))


def _parent_aff(e):
    """The map the chain of parents applies to a node, or None."""
    if not getattr(e, "parent_eid", 0):
        return None
    aff = None
    q = e
    for _k in range(16):                       # (a loop would stop here)
        p = _parent_of(q)
        if p is None:
            break
        a = _pose_aff(p)
        if a is not None:
            aff = a if aff is None else _aff_mul(a, aff)
        q = p
    return aff


def _to_world(e, x, y):
    """A point of the layout plane, where the node's parents put it."""
    pa = _parent_aff(e) if getattr(e, "parent_eid", 0) else None
    return _aff_apply(pa, x, y) if pa is not None else (x, y)


def _to_local(e, vx, vy):
    """A point of the view, back in the layout plane of the node."""
    pa = _parent_aff(e) if getattr(e, "parent_eid", 0) else None
    if pa is None:
        return vx, vy
    inv = _aff_inv(pa)
    return _aff_apply(inv, vx, vy) if inv is not None else (vx, vy)


def _descendants(s, e):
    """Indices (in s.vis_elems) of the nodes that have `e` for a
    parent, a grandparent and so on."""
    if not e.eid:
        return []
    out = []
    for i, x in enumerate(s.vis_elems):
        q = x
        for _k in range(16):
            if not getattr(q, "parent_eid", 0):
                break
            if q.parent_eid == e.eid:
                out.append(i)
                break
            q = _parent_of(q)
            if q is None:
                break
    return out


def _xf(e, px, py, mat=None):
    """A point of the node's own (untransformed) rectangle, as it appears
    in the view."""
    a, b, c, d = mat or _elem_mat(e)
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    dx, dy = px - cx, py - cy
    pose = _pose_of(e)
    ox, oy = (pose[0], pose[1]) if pose is not None else (0.0, 0.0)
    x, y = cx + ox + a * dx + b * dy, cy + oy + c * dx + d * dy
    if getattr(e, "parent_eid", 0):
        return _to_world(e, x, y)
    return x, y


def _xf_inv(e, vx, vy, mat=None):
    """A point of the view, as a point of the node's own rectangle."""
    a, b, c, d = mat or _elem_mat(e)
    det = a * d - b * c
    if abs(det) < 1e-9:
        return vx, vy
    if getattr(e, "parent_eid", 0):
        vx, vy = _to_local(e, vx, vy)
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    pose = _pose_of(e)
    if pose is not None:
        vx, vy = vx - pose[0], vy - pose[1]
    dx, dy = vx - cx, vy - cy
    return cx + (d * dx - b * dy) / det, cy + (-c * dx + a * dy) / det


def _corners(e):
    """The four corners in the view: bottom-left, bottom-right, top-right,
    top-left of the node's own rectangle."""
    m = _elem_mat(e)
    return [_xf(e, px, py, m) for px, py in
            ((e.x, e.y), (e.x + e.w, e.y), (e.x + e.w, e.y + e.h),
             (e.x, e.y + e.h))]


def _resize_corner(e, k, vx, vy, step=0.0, keep_aspect=False, anchor=None):
    """Drag corner `k` (0 BL, 1 BR, 2 TR, 3 TL) of the node to the view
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
    ax, ay = _to_local(e, ax, ay)           # (the layout plane)
    cx = ax - (a * ox + b * oy)
    cy = ay - (c * ox + d * oy)
    e.w, e.h = nw, nh
    e.x, e.y = cx - nw * 0.5, cy - nh * 0.5


def _elem_visible(s, e):
    """Nodes of bank 0 (All) are shown on every tab; a node of another
    bank only while that bank is active. The All tab shows bank 0 only."""
    return not e.bank or e.bank == s.active_bank


_TWO_SIDES = ("R", "L", "T", "B")


def _ident(x, y):
    return (x, y)


def _seg_kind(s, e):
    """What a splittable node is cut into: ("SET", n, False) the buttons
    of a set, ("SIDES", n, False) the sides of two hats or of a stick (right,
    left, top, bottom), ("HALVES", 2, vertical) the two halves of a hat, a
    pair or a slider. None when the node cannot split."""
    if e.kind != "INPUT" or not e.mapping:
        return None
    m = s.mappings.get(e.mapping)
    if m is None:
        return None
    if m.source == "BUTTON_SET":
        n = len(m.bset)
        return ("SET", n, False) if n > 0 else None
    if _axis_map(s, e.mapping) is not None:
        if getattr(e, "drag_mode", "LINEAR") == "STICK":
            return ("SIDES",
                    4 if _axis_map(s, e.mapping_y) is not None else 2, False)
        return ("HALVES", 2, bool(
            getattr(e, "drag_mode", "LINEAR") == "LINEAR"
            and getattr(e, "drag_vertical", False)))
    two = _two_hats(s, e)
    if two is not None:
        return ("SIDES", 4 if two[1] is not None else 2, False)
    if _hatlike(m):
        return ("HALVES", 2, bool(getattr(e, "split_vertical", False)))
    return None


def _seg_count(s, e):
    k = _seg_kind(s, e)
    return k[1] if k else 0


def _segs_on(s, e):
    return (_advanced() and bool(getattr(e, "split_segs", False))
            and _seg_count(s, e) > 0)


def _seg_off(e, i):
    """Where segment `i` has been moved to, in the node's own frame."""
    if 0 <= i < len(e.seg_offs):
        h = e.seg_offs[i]
        return h.u, h.v
    return 0.0, 0.0


def _seg_set_off(e, i, u, v):
    while len(e.seg_offs) <= i:
        h = e.seg_offs.add()
        h.u = h.v = 0.0
    e.seg_offs[i].u, e.seg_offs[i].v = u, v


def _seg_look(e, i):
    """(shape, width, height) chosen for segment `i`."""
    if 0 <= i < len(e.seg_data):
        d = e.seg_data[i]
        return d.shape, d.w, d.h
    return "ORIGINAL", 0.0, 0.0


def _seg_set_size(e, i, w, h):
    while len(e.seg_data) <= i:
        e.seg_data.add()
    e.seg_data[i].w, e.seg_data[i].h = w, h


def _seg_polys_rest(s, e, i, inset=0.0):
    """The polygons (own frame) of segment `i` before it is moved or
    resized."""
    kind = _seg_kind(s, e)
    if kind[0] == "SET":
        return [_set_cells(e, kind[1])[i][0]]
    if kind[0] == "SIDES":
        return _side_polys(e, _TWO_SIDES[i], inset, _ident)
    return _half_polys(e, kind[2], i == 0, inset, _ident)


def _seg_box(s, e, i):
    """Centre and size of the box around segment `i` at home."""
    pts = [q for poly in _seg_polys_rest(s, e, i) for q in poly]
    xs, ys = [q[0] for q in pts], [q[1] for q in pts]
    return ((min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5,
            max(xs) - min(xs), max(ys) - min(ys))


def _seg_geom(s, e, i, inset=0.0):
    """(polygons, (centre x, centre y), (width, height)) of segment `i`
    where it is now: moved, and resized or reshaped when asked."""
    bcx, bcy, bw, bh = _seg_box(s, e, i)
    shape, w, h = _seg_look(e, i)
    dx, dy = _seg_off(e, i)
    nw, nh = (w if w > 0 else bw), (h if h > 0 else bh)
    ccx, ccy = bcx + dx, bcy + dy
    if shape == "ORIGINAL":
        sx = nw / bw if bw > 1e-9 else 1.0
        sy = nh / bh if bh > 1e-9 else 1.0
        polys = [[(bcx + (x - bcx) * sx + dx, bcy + (y - bcy) * sy + dy)
                  for x, y in poly]
                 for poly in _seg_polys_rest(s, e, i, inset)]
        return polys, (ccx, ccy), (nw, nh)
    rw, rh = max(nw - 2 * inset, 0.0) * 0.5, max(nh - 2 * inset, 0.0) * 0.5
    if shape == "RECT":
        poly = [(ccx - rw, ccy - rh), (ccx + rw, ccy - rh),
                (ccx + rw, ccy + rh), (ccx - rw, ccy + rh)]
    else:
        poly = [(ccx + rw * math.cos(2 * math.pi * j / 32),
                 ccy + rh * math.sin(2 * math.pi * j / 32))
                for j in range(32)]
    return [poly], (ccx, ccy), (nw, nh)


def _in_poly(pts, x, y):
    inside = False
    n = len(pts)
    for j in range(n):
        x1, y1 = pts[j]
        x2, y2 = pts[(j + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _seg_at(s, e, px, py):
    """The segment under a point of the node's own frame (each one where
    it has been moved to, the last on top), else -1."""
    for i in range(_seg_count(s, e) - 1, -1, -1):
        if any(_in_poly(poly, px, py) for poly in _seg_geom(s, e, i)[0]):
            return i
    return -1


def _seg_center(s, e, i):
    """A point inside segment `i` at home (own frame)."""
    kind = _seg_kind(s, e)
    if kind[0] == "SET":
        return _set_cells(e, kind[1])[i][1]
    x0, y0, x1, y1 = e.x, e.y, e.x + e.w, e.y + e.h
    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    if kind[0] == "SIDES":
        return {"R": ((cx + 2 * x1) / 3, cy), "L": ((cx + 2 * x0) / 3, cy),
                "T": (cx, (cy + 2 * y1) / 3),
                "B": (cx, (cy + 2 * y0) / 3)}[_TWO_SIDES[i]]
    if kind[2]:
        return (cx, y0 + e.h * (0.75 if i == 0 else 0.25))
    return (x0 + e.w * (0.75 if i == 0 else 0.25), cy)


def _seg_value(sc, s, e, i):
    """The signed value segment `i` is showing: 0 at rest, else its side's
    sign (a hat, a pair) or the axis value."""
    kind = _seg_kind(s, e)
    m = s.mappings.get(e.mapping)
    if kind[0] == "SET":
        return 1.0 if _rt["set_on"].get((sc.name, m.name), 0) == i + 1 else 0.0
    if _axis_map(s, e.mapping) is not None:
        if m.source == "ENCODER":
            raw = _rt["raw"].get((sc.name, m.name)) or 0.0
            vx = 0.0 if abs(raw) <= ACTIVE_MIN else raw
        else:
            vx = _state_of(sc, s, e.mapping)[0]
        vy = 0.0
        if kind[0] == "SIDES" and _axis_map(s, e.mapping_y) is not None:
            vy = _state_of(sc, s, e.mapping_y)[0]
        v = vx if i < 2 else vy
        return v if (v > 0 if i % 2 == 0 else v < 0) else 0.0
    two = _two_hats(s, e)
    if two is not None:
        tm = two[0] if i < 2 else two[1]
        on = tm is not None and _hat_pressed(sc, tm)[i % 2]
    else:
        on = _hat_pressed(sc, m)[i]
    return (1.0 if i % 2 == 0 else -1.0) if on else 0.0


def _seg_active(sc, s, e, i):
    return _seg_value(sc, s, e, i) != 0.0


def _draw_seg_wires(sc, s, e, reg, k, scale):
    """A wire from every moved segment back to where it sat."""
    th = max(1.0, e.seg_wire_thickness * scale)
    for i in range(_seg_count(s, e)):
        dx, dy = _seg_off(e, i)
        if math.hypot(dx, dy) < 1e-6:
            continue
        cx, cy = _seg_box(s, e, i)[:2]
        on = e.use_seg_wire_active and _seg_active(sc, s, e, i)
        col = e.seg_wire_active_color if on else e.seg_wire_color
        _wire(reg(cx, cy), reg(cx + dx, cy + dy), th, (*tuple(col), 0.95 * k))


def _draw_segments(sc, s, e, reg, k, inset=0.0):
    """A hat, pair, two hats or axis with every segment as its own piece:
    moved, reshaped and carrying its own picture."""
    alpha = 1.0 if e.shape != "NONE" else 0.55
    for i in range(_seg_count(s, e)):
        polys, (ccx, ccy), (nw, nh) = _seg_geom(s, e, i, inset)
        val = _seg_value(sc, s, e, i)
        on = val != 0.0
        sign = 1.0 if i % 2 == 0 else -1.0
        fill, edge = _elem_colors(e, val if on else 0.0)
        img = (vis_image(e.cells[i].image)
               if i < len(e.cells) and e.cells[i].image else None)
        if img is not None:
            gpu.state.blend_set("ALPHA_PREMULT")
            r = _fit_rect(ccx - nw * 0.45, ccy - nh * 0.45,
                          ccx + nw * 0.45, ccy + nh * 0.45,
                          img.size[0], img.size[1])
            _image_quad(img, [reg(r[0], r[1]), reg(r[2], r[1]),
                              reg(r[2], r[3]), reg(r[0], r[3])],
                        (1.0 if on else 0.6) * k)
            gpu.state.blend_set("ALPHA")
            if on:
                for poly in polys:
                    _poly_border([reg(x, y) for x, y in poly], 1.5,
                                 (*edge, k))
            continue
        shown = e.shape != "NONE" or _seg_look(e, i)[0] != "ORIGINAL"
        for poly in polys:
            pts = [reg(x, y) for x, y in poly]
            if shown or on:
                _fan(pts, (*fill, alpha * k))
            if shown:
                _poly_border(pts, 1.5, (*edge, k))
        px, py = reg(ccx, ccy)
        _text_mid(px, py, "+" if sign > 0 else "-", (0.95, 0.95, 0.6, k))


def _hit_elem(s, uid, vx, vy, tol=4.0):
    """Index (in s.vis_elems) of the topmost node of tab `uid` under the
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
        if e.kind == "INPUT" and _segs_on(s, e) and _seg_at(
                s, e, px, py) >= 0:
            return i                           # a segment moved away
        if e.kind == "BOX" and not e.use_fill:      # only its border counts
            if _box_border_hit(e, px, py, tol):
                return i
            continue
        if not (e.x <= px <= e.x + e.w and e.y <= py <= e.y + e.h):
            continue
        if e.kind != "BOX" and e.shape in _POLY_SHAPES:
            if not _pt_in_poly(_shape_poly(e.shape, e.w, e.h),
                               px - e.x, py - e.y):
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
    """The color of a tab: its own, else its bank's, else None."""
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
    if not _advanced():                 # simple mode: no tabs, no bank chips
        return [], (-100.0, -100.0, -99.0, -99.0), []
    tabs = []
    th = float(s.vis_tab_height)
    x, row = 8.0, 0
    y1 = height - 8.0
    twidth = width - _LOCK_SIZE - 12.0 - _v.get("ui_inset", 0.0)
    for i, t in enumerate(s.vis_tabs):
        w, _side = _chip_size(_tab_label(t), _tab_icon(t) is not None, th,
                              s.vis_tab_font, s.vis_label_pos,
                              16.0 if t.lock else 0.0)
        if x > 8.0 and x + w > twidth - 8.0:
            x, row = 8.0, row + 1
        top = y1 - row * (th + 3.0)
        tabs.append((i, x, top - th, x + w, top))
        x += w + 3.0
    if x > 8.0 and x + 24.0 > twidth - 8.0:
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


_LOCK_SIZE = 28.0


def _lock_rect(width, height):
    """The bank lock button: top right of the view, left of the sidebar when
    that is drawn over the view (so it is never hidden by it)."""
    x1 = width - 8.0 - _v.get("ui_inset", 0.0)
    y1 = height - 8.0
    return (x1 - _LOCK_SIZE, y1 - _LOCK_SIZE, x1, y1)


def _ui_inset(area, region):
    """How far the sidebar reaches over the view region, in pixels."""
    try:
        sp = area.spaces.active
        if not getattr(sp, "show_region_ui", False):
            return 0.0
        for r in area.regions:
            if r.type == "UI" and r.width > 1:
                return max(0.0, float(region.x + region.width - r.x))
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _toggle_bank_lock(s):
    """Lock or unlock the active bank's nodes. Returns a message or ""."""
    if isinstance(s, _LinkedView):
        return "Linked data cannot be edited"
    b = s.active_bank
    if b == 0:
        s.bank_all_lock = not s.bank_all_lock
        return ""
    e = _bank_entry(s, b)
    if e is None:
        return "That bank has no entry yet"
    e.lock = not e.lock
    return ""


def _inside(x, y, r):
    return r[0] <= x <= r[2] and r[1] <= y <= r[3]


def _hit_ui(width, height, s, mx, my):
    """What the region-pixel point is over: ("TAB", i), ("PLUS", 0),
    ("BANK", b) or (None, 0)."""
    if _advanced() and _inside(mx, my, _lock_rect(width, height)):
        return "LOCK", 0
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
              "x", "y", "w", "h", "shape", "show_label", "fit_text", "col_view", "col_tab", "eye_home_set", "eye_hx", "eye_hy", "eye_unlimited", "eye_l", "eye_r", "eye_u", "eye_d", "eye_lock_pic", "eye_pic_eid", "eye_tol", "eye_hide_box", "x2", "y2", "bend",
              "use_outline",
              "thickness", "arrow", "shape_saved", "dash", "use_fill",
              "fill_opacity", "corner", "ellipse", "bank", "visible", "rot",
              "shear", "flip_x", "flip_y", "show_value", "value_digits", "split_vertical",
              "mapping_y", "drag_mode", "drag_vertical", "drag_range",
              "drag_circular", "drag_return", "knob_sweep", "enc_tick_deg", "drag_range_y", "enc_limit",
              "enc_per_rev", "enc_ticks_rev", "middle_return", "hat_layout",
              "source_eid", "wire_thickness", "show_divider", "split_segs", "seg_active",
              "seg_wire_thickness", "use_seg_wire_active", "use_wire_active", "grid_by",
              "grid_lines", "set_layout", "parent_eid")


_COLOR_FIELDS = ("color", "color_rest", "color_neg", "color_max",
                 "color_min", "text_color", "line_color", "fill_color", "wire_color",
                 "seg_wire_color", "seg_wire_active_color",
                 "wire_active_color")
_USE_FIELDS = ("use_pos", "use_rest", "use_neg", "use_max", "use_min")


def _copy_layer(src, dst):
    for f in ("image", "show", "opacity", "fade", "fit", "compare", "margin",
              "end_margin"):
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
    dst.val_in.clear()
    for v in src.val_in:
        n = dst.val_in.add()
        n.eid, n.ref, n.label, n.uid = v.eid, v.ref, v.label, v.uid
    for f in ("sock_show", "sock_labels", "sock_values", "show_expr", "anc_a", "anc_a_pt", "anc_b",
              "anc_b_pt"):
        if hasattr(src, f):
            setattr(dst, f, getattr(src, f))
    dst.cells.clear()
    for c in src.cells:
        dst.cells.add().image = c.image
    dst.seg_offs.clear()
    for h in src.seg_offs:
        n = dst.seg_offs.add()
        n.u, n.v = h.u, h.v
    dst.seg_data.clear()
    for d in src.seg_data:
        n = dst.seg_data.add()
        n.shape, n.w, n.h = d.shape, d.w, d.h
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
            ne = s.vis_elems[new_i]
            for v in list(ne.val_in)[::-1]:           # inputs, and anchors
                t2 = next((n for o, n in pairs
                           if s.vis_elems[o].eid == v.eid), None)
                if t2 is None:
                    ne.val_in.remove(list(ne.val_in).index(v))
                else:
                    v.eid = _ensure_eid(s, s.vis_elems[t2])
            for f in ("anc_a", "anc_b"):
                old = getattr(ne, f)
                t2 = next((n for o, n in pairs
                           if old and s.vis_elems[o].eid == old), None)
                setattr(ne, f, 0 if t2 is None
                        else _ensure_eid(s, s.vis_elems[t2]))
        s.vis_active_tab = len(tabs) - 1
    return ""


def _drop_layout_mapping(s, name):
    """A layout-only node was removed: take its mapping away too, if no
    other node shows it."""
    if not name:
        return
    m = s.mappings.get(name)
    if m is None or not getattr(m, "layout_only", False):
        return
    if any(e.kind == "INPUT" and name in (e.mapping, e.mapping_y)
           for e in s.vis_elems):
        return
    for k, x in enumerate(s.mappings):
        if x.name == name:
            s.mappings.remove(k)
            s.active_index = max(0, min(s.active_index,
                                        len(s.mappings) - 1))
            break


def _dup_layout_mapping(s, e):
    """A layout-only node was duplicated: give the copy a mapping of its
    own."""
    m = s.mappings.get(e.mapping) if e.kind == "INPUT" and e.mapping \
        else None
    if m is None or not getattr(m, "layout_only", False):
        return
    from .drivers import _duplicate_mapping
    keep = s.active_index
    new = _duplicate_mapping(s, m)
    new.layout_only = True
    if 0 <= keep < len(s.mappings):
        s.active_index = keep
    e.mapping = new.name
    e.name = new.name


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
            _start_drag_mode(e, s.mappings[s.active_index])
            e.name = e.mapping
            e.bank = s.mappings[s.active_index].bank
        else:
            e.name = "Node"
        s.vis_active_elem = len(elems) - 1
        return ""
    i = s.vis_active_elem
    if not (0 <= i < len(elems)) or elems[i].tab != uid:
        return "No node selected"
    if _bank_locked(s, elems[i].bank):
        return _LOCKED_BANK
    if action == "REMOVE":
        gone = elems[i].mapping if elems[i].kind == "INPUT" else ""
        elems.remove(i)
        _drop_layout_mapping(s, gone)
        mine = [k for k in range(len(elems)) if elems[k].tab == uid]
        s.vis_active_elem = mine[-1] if mine else -1
    elif action == "DUP":
        _copy_elem(elems[i], elems.add(), dx=20.0, dy=-20.0)
        s.vis_active_elem = len(elems) - 1
        _dup_layout_mapping(s, elems[len(elems) - 1])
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
        return "No node selected"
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
    """A node was selected: select the mapping it follows."""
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
    """A mapping was selected: select its node in the view, in the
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


def _start_drag_mode(e, m):
    """A new node for a virtual encoder starts in Encoder drag mode."""
    if m.source == "ENCODER" and getattr(m, "virtual", False):
        e.drag_mode = "ENCODER"
    if m.source == "HAT_Y":                 # up and down: split top / bottom
        e.split_vertical = True


def _add_text(s, centre=(0.0, 0.0), block=False, value=False):
    """A label (one line), a block of text, or a Value text (a number read
    from an input node), on the active tab."""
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
    """Add a node for every mapping of the active tab's controller and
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
        _start_drag_mode(e, m)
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


def _split_halves(e, vert):
    """The rectangles (x0, y0, x1, y1) of the positive and negative half."""
    x0, y0, x1, y1 = e.x, e.y, e.x + e.w, e.y + e.h
    mx, my = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    if vert:
        return (x0, my, x1, y1), (x0, y0, x1, my)
    return (mx, y0, x1, y1), (x0, y0, mx, y1)


def _half_points(e, vert, positive, inset, reg):
    """Region-space polygon of one half of a split node, following the
    node's shape (a half disc for a circle)."""
    pos, neg = _split_halves(e, vert)
    x0, y0, x1, y1 = pos if positive else neg
    if e.shape == "CIRCLE":
        cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
        rx, ry = max(e.w * 0.5 - inset, 0.0), max(e.h * 0.5 - inset, 0.0)
        a0 = {(False, True): -90, (False, False): 90,
              (True, True): 0, (True, False): 180}[(vert, positive)]
        pts = [reg(cx + rx * math.cos(math.radians(a0 + 180.0 * j / 20)),
                   cy + ry * math.sin(math.radians(a0 + 180.0 * j / 20)))
               for j in range(21)]
        return [reg(cx, cy)] + pts
    x0, y0, x1, y1 = x0 + inset, y0 + inset, x1 - inset, y1 - inset
    return [reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)]


def _hat_pressed(sc, m):
    """(positive, negative) pressed state of a hat or button pair: what the
    input is reading, or a click in the view."""
    key = (sc.name, m.name)
    raw = _rt["raw"].get(key)
    if getattr(m, "virtual", False):
        pos = _rt["virt_map"].get(key, 0) > 0
        neg = _rt["virt_neg"].get(key, 0) > 0
    elif m.source in ("HAT_X", "HAT_Y"):
        hk = (m.source, m.device, m.index)
        pos = _rt["virt_hat_p"].get(hk, 0) > 0
        neg = _rt["virt_hat_n"].get(hk, 0) > 0
    else:
        pos = _rt["virt_btn"].get((m.device, m.index), 0) > 0
        neg = _rt["virt_btn"].get((m.device2, m.index2), 0) > 0
    if raw is not None:
        pos = pos or raw > 0.5
        neg = neg or raw < -0.5
    if pos and neg:
        pos = neg = False
    return pos, neg


def _draw_two_hats(sc, e, mx, my, reg, k, inset=0.0):
    """Two hats or button pairs in one node: an X divides it, left and
    right belong to the first, top and bottom to the second."""
    alpha = 1.0 if e.shape != "NONE" else 0.55
    for m, sides in ((mx, ("R", "L")), (my, ("T", "B"))):
        if m is None:
            continue
        pos, neg = _hat_pressed(sc, m)
        for on, side, sign in ((pos, sides[0], 1.0), (neg, sides[1], -1.0)):
            if on:
                fill, _edge = _elem_colors(e, sign)
                _fan_all(_side_polys(e, side, inset, reg), (*fill, alpha * k))
    x0, y0, x1, y1 = e.x, e.y, e.x + e.w, e.y + e.h
    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    t = min(e.w, e.h) * 0.01
    for sx, sy in ((1, 1), (1, -1)):
        if e.shape == "CIRCLE":
            ex = (e.w * 0.5) * math.cos(math.radians(45)) * sx
            ey = (e.h * 0.5) * math.sin(math.radians(45)) * sy
        else:
            ex, ey = e.w * 0.5 * sx, e.h * 0.5 * sy
        n = math.hypot(ex, ey) or 1.0
        ox, oy = -ey / n * t, ex / n * t
        _dline(e, reg, [reg(cx - ex + ox, cy - ey + oy), reg(cx + ex + ox, cy + ey + oy),
              reg(cx + ex - ox, cy + ey - oy), reg(cx - ex - ox, cy - ey - oy)],
             (0.85, 0.85, 0.88, 0.8 * k))
    marks = [((x0 + e.w * 0.85, cy), "+"), ((x0 + e.w * 0.15, cy), "-")]
    if my is not None:
        marks += [((cx, y0 + e.h * 0.85), "+"), ((cx, y0 + e.h * 0.15), "-")]
    for (mxp, myp), txt in marks:
        px, py = reg(mxp, myp)
        _text_mid(px, py, txt, (0.95, 0.95, 0.6, k))


def _draw_virtual_hat(sc, e, m, reg, k, inset=0.0):
    """A hat or button pair drawn as two halves: only the half being
    pressed takes its color, a line divides them, and + and - sit near the
    ends."""
    vert = bool(getattr(e, "split_vertical", False))
    key = (sc.name, m.name)
    raw = _rt["raw"].get(key)
    if getattr(m, "virtual", False):
        pos = _rt["virt_map"].get(key, 0) > 0
        neg = _rt["virt_neg"].get(key, 0) > 0
    elif m.source in ("HAT_X", "HAT_Y"):    # clicks on a real hat
        hk = (m.source, m.device, m.index)
        pos = _rt["virt_hat_p"].get(hk, 0) > 0
        neg = _rt["virt_hat_n"].get(hk, 0) > 0
    else:                           # a real pair: the clicks on its buttons
        pos = _rt["virt_btn"].get((m.device, m.index), 0) > 0
        neg = _rt["virt_btn"].get((m.device2, m.index2), 0) > 0
    if raw is not None:             # what the input is reading
        pos = pos or raw > 0.5
        neg = neg or raw < -0.5
    if pos and neg:
        pos = neg = False
    for on, sign in ((pos, 1.0), (neg, -1.0)):
        if not on:
            continue
        fill, _edge = _elem_colors(e, sign)
        alpha = 1.0 if e.shape != "NONE" else 0.55
        _fan_all(_half_polys(e, vert, sign > 0, inset, reg),
                 (*fill, alpha * k))
    x0, y0, x1, y1 = e.x, e.y, e.x + e.w, e.y + e.h
    mx, my = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    t = min(e.w, e.h) * 0.01
    if vert:
        quad = [reg(x0, my - t), reg(x1, my - t), reg(x1, my + t),
                reg(x0, my + t)]
        plus, minus = (mx, y0 + e.h * 0.85), (mx, y0 + e.h * 0.15)
    else:
        quad = [reg(mx - t, y0), reg(mx + t, y0), reg(mx + t, y1),
                reg(mx - t, y1)]
        plus, minus = (x0 + e.w * 0.85, my), (x0 + e.w * 0.15, my)
    _dline(e, reg, quad, (0.85, 0.85, 0.88, 0.8 * k))
    px, py = reg(*plus)
    _text_mid(px, py, "+", (0.95, 0.95, 0.6, k))
    nx, ny = reg(*minus)
    _text_mid(nx, ny, "-", (0.95, 0.95, 0.6, k))


def _half_polys(e, vert, positive, inset, reg):
    if e.shape in _POLY_SHAPES:
        return _poly_regions(e, _half_planes(e, vert, positive), reg)
    return [_half_points(e, vert, positive, inset, reg)]


def _side_polys(e, side, inset, reg):
    if e.shape in _POLY_SHAPES:
        return _poly_regions(e, _side_planes(e, side), reg)
    return [_side_points(e, side, inset, reg)]


def _side_points(e, side, inset, reg):
    """Region polygon of one of the four triangles (or quarter discs) an
    X splits a node into: side is "L", "R", "T" or "B"."""
    x0, y0, x1, y1 = e.x, e.y, e.x + e.w, e.y + e.h
    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    if e.shape == "CIRCLE":
        rx, ry = max(e.w * 0.5 - inset, 0.0), max(e.h * 0.5 - inset, 0.0)
        a0 = {"R": -45, "T": 45, "L": 135, "B": 225}[side]
        pts = [reg(cx + rx * math.cos(math.radians(a0 + 90.0 * j / 12)),
                   cy + ry * math.sin(math.radians(a0 + 90.0 * j / 12)))
               for j in range(13)]
        return [reg(cx, cy)] + pts
    x0, y0, x1, y1 = x0 + inset, y0 + inset, x1 - inset, y1 - inset
    corners = {"L": ((x0, y0), (x0, y1)), "R": ((x1, y0), (x1, y1)),
               "T": ((x0, y1), (x1, y1)), "B": ((x0, y0), (x1, y0))}[side]
    return [reg(cx, cy), reg(*corners[0]), reg(*corners[1])]


def _draw_axis_sides(sc, s, e, m, reg, k, inset=0.0):
    """An axis node lights only the side that is active, like a hat:
    one half along its axis (right or top for positive), or with two axes
    the four sides an X divides it into."""
    mode = getattr(e, "drag_mode", "LINEAR")
    if m.source == "ENCODER":
        raw = _rt["raw"].get((sc.name, m.name)) or 0.0
        vx = 0.0 if abs(raw) <= ACTIVE_MIN else raw
    else:
        vx = _state_of(sc, s, e.mapping)[0]
    vy = 0.0
    if mode == "STICK" and _axis_map(s, e.mapping_y) is not None:
        vy = _state_of(sc, s, e.mapping_y)[0]
    if mode == "STICK":
        sides = (("R" if vx > 0 else "L", vx), ("T" if vy > 0 else "B", vy))
        for side, val in sides:
            if val != 0.0:
                fill, _edge = _elem_colors(e, val)
                alpha = 1.0 if e.shape != "NONE" else 0.55
                _fan_all(_side_polys(e, side, inset, reg), (*fill, alpha * k))
    elif vx != 0.0:
        vert = mode == "LINEAR" and bool(getattr(e, "drag_vertical", False))
        fill, _edge = _elem_colors(e, vx)
        alpha = 1.0 if e.shape != "NONE" else 0.55
        _fan_all(_half_polys(e, vert, vx > 0, inset, reg), (*fill, alpha * k))
    x0, y0, x1, y1 = e.x, e.y, e.x + e.w, e.y + e.h
    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    t = min(e.w, e.h) * 0.01
    line = (0.85, 0.85, 0.88, 0.8 * k)
    if mode == "STICK":                     # the X
        for sx, sy in ((1, 1), (1, -1)):
            if e.shape == "CIRCLE":
                ex = (e.w * 0.5) * math.cos(math.radians(45)) * sx
                ey = (e.h * 0.5) * math.sin(math.radians(45)) * sy
            else:
                ex, ey = e.w * 0.5 * sx, e.h * 0.5 * sy
            n = math.hypot(ex, ey) or 1.0
            ox, oy = -ey / n * t, ex / n * t
            _dline(e, reg, [reg(cx - ex + ox, cy - ey + oy), reg(cx + ex + ox, cy + ey + oy),
                  reg(cx + ex - ox, cy + ey - oy), reg(cx - ex - ox, cy - ey - oy)],
                 line)
    elif mode == "LINEAR" and getattr(e, "drag_vertical", False):
        _dline(e, reg, [reg(x0, cy - t), reg(x1, cy - t), reg(x1, cy + t),
              reg(x0, cy + t)], line)
    else:
        _dline(e, reg, [reg(cx - t, y0), reg(cx + t, y0), reg(cx + t, y1),
              reg(cx - t, y1)], line)


def _draw_elem(sc, s, e, v2d, selected, editing=False):
    if e.kind == "LINE":
        _draw_line(e, v2d, selected)
        return
    if e.kind == "BOX":
        _draw_box(e, v2d, selected)
        return
    v, in_bank, found = _elem_state(sc, s, e)
    m = _elem_mat(e)
    plain = (m == (1.0, 0.0, 0.0, 1.0) and _pose_of(e) is None
             and not e.parent_eid)
    ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
    bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
    x0, x1 = sorted((ax, bx))
    y0, y1 = sorted((ay, by))
    scale = (x1 - x0) / e.w if e.w > 0 else 1.0
    dim = not in_bank
    k = _DIM if dim else 1.0
    segs = e.kind == "INPUT" and _segs_on(s, e)

    def reg(px, py):
        return tuple(v2d.view_to_region(*_xf(e, px, py, m), clip=False))

    gpu.state.blend_set("ALPHA")
    if e.kind in _TEXTY:
        _draw_text_box(e, v2d)
        shown = None
        if e.kind == "VALUE" and not editing:
            shown = _value_lines(sc, s, e)
            if shown is None:
                shown = _value_text(e, _elem_value(sc, s, e))
        trot = 0.0 if editing else getattr(e, "rot", 0.0)
        tx0, ty0, tx1, ty1 = x0, y0, x1, y1
        if e.parent_eid and not editing:        # follows its parent
            cxr, cyr = v2d.view_to_region(e.x + e.w * 0.5, e.y + e.h * 0.5,
                                          clip=False)
            nx, ny = v2d.view_to_region(
                *_xf(e, e.x + e.w * 0.5, e.y + e.h * 0.5, m), clip=False)
            tx0, tx1, ty0, ty1 = (tx0 + nx - cxr, tx1 + nx - cxr,
                                  ty0 + ny - cyr, ty1 + ny - cyr)
            pa = _parent_aff(e)
            if pa is not None:
                trot += math.degrees(math.atan2(pa[2], pa[0]))
        _draw_text_elem(e, tx0, ty0, tx1, ty1, _ed if editing else None,
                        trot, shown)
        _draw_selection_poly(selected, e, v2d)
        if selected and e.kind == "VALUE":
            for hx, hy in _wire_ctrl(s, e, v2d):
                _ellipse(hx, hy, 6.5, 6.5, (0.1, 0.1, 0.1, 1.0))
                _ellipse(hx, hy, 5.0, 5.0, (1.0, 1.0, 1.0, 1.0))
        return
    wmap = _widgets.widget_map(s, e)
    if wmap is not None:
        _widgets.draw(sc, s, e, wmap, reg, k)
        if not found and e.mapping:
            qx, qy = reg(e.x + e.w, e.y + e.h)
            _text_mid(qx - 8, qy - 8, "?", (1, 0.4, 0.3, 1))
        _draw_selection_poly(selected, e, v2d)
        return
    setm = _set_map(s, e)
    if e.shape != "NONE" and setm is None and not segs:
        split = (_split_map(s, e) is not None
                 or (e.kind == "INPUT" and _axis_map(s, e.mapping) is not None))
        fill, edge = _elem_colors(e, 0.0 if split else v)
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
        elif e.shape in _POLY_SHAPES:
            for tri in _shape_tris(e.shape, e.w, e.h):
                _fan([reg(e.x + x, e.y + y) for x, y in tri], (*fill, k))
            _poly_border([reg(e.x + x, e.y + y)
                      for x, y in _shape_poly(e.shape, e.w, e.h)],
                     1.5, (*edge, k))
        else:
            _fan([reg(e.x, e.y), reg(e.x + e.w, e.y),
                  reg(e.x + e.w, e.y + e.h), reg(e.x, e.y + e.h)],
                 (*edge, k))
            _fan([reg(e.x + inset, e.y + inset),
                  reg(e.x + e.w - inset, e.y + inset),
                  reg(e.x + e.w - inset, e.y + e.h - inset),
                  reg(e.x + inset, e.y + e.h - inset)], (*fill, k))
    gpu.state.blend_set("ALPHA_PREMULT")
    vx, vy = _xy_values(sc, s, e, v) if e.layers else (v, 0.0)
    nm = _numeric_map(s, e) if e.layers else None
    num = _num_state(sc, nm) if nm is not None else None
    pick = _pick_compare(e.layers, num)
    for li in range(len(e.layers) - 1, -1, -1):     # the last is the back
        layer = e.layers[li]
        if layer.show in _COMPARE and li != pick:
            continue                    # only the closest comparison shows
        a = _layer_alpha(layer, v, dim, vx, vy, num)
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
    if segs:
        _draw_seg_wires(sc, s, e, reg, k, scale)
    if setm is not None:
        _draw_set_cells(sc, e, setm, reg, k, 1.5 / scale if scale else 0.0,
                        s if segs else None)
    am = _axis_map(s, e.mapping) if e.kind == "INPUT" else None
    hm = _split_map(s, e)
    two = _two_hats(s, e)
    if segs and setm is None:
        _draw_segments(sc, s, e, reg, k, 1.5 / scale if scale else 0.0)
    elif am is not None:
        _draw_axis_sides(sc, s, e, am, reg, k, 1.5 / scale if scale else 0.0)
    elif two is not None:
        _draw_two_hats(sc, e, two[0], two[1], reg, k,
                       1.5 / scale if scale else 0.0)
    elif hm is not None:
        _draw_virtual_hat(sc, e, hm, reg, k,
                          1.5 / scale if scale else 0.0)
    if e.kind == "INPUT" and setm is None and (
            editing or (e.show_label and e.name)):
        txt = _ed["buf"] if editing else e.name
        cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        if not plain:
            cx, cy = reg(e.x + e.w * 0.5, e.y + e.h * 0.5)
        fsz = (_fit_line(txt, x1 - x0, y1 - y0, 2 if e.show_value else 1)
               if getattr(e, "fit_text", False) else _FONT)
        _text_mid(cx, cy + ((fsz * 0.6) if e.show_value else 0.0), txt,
                  (0.85, 0.85, 0.88, k), fsz)
        if editing:
            blf.size(0, _FONT)
            left = cx - blf.dimensions(0, txt)[0] * 0.5
            px = left + blf.dimensions(0, txt[:_ed["cur"]])[0]
            _quad(px, cy - 9, px + 1.5, cy + 9, (1.0, 1.0, 1.0, 1.0))
    if e.kind == "INPUT" and e.show_value and found and setm is None:
        cx, cy = reg(e.x + e.w * 0.5, e.y + e.h * 0.5)
        lab = e.show_label and e.name
        vtxt = _value_str(e, _elem_value(sc, s, e))
        vsz = (min(_fit_line(vtxt, x1 - x0, y1 - y0, 2 if lab else 1),
                   _fit_line(e.name or "", x1 - x0, y1 - y0, 2))
               if getattr(e, "fit_text", False) and lab
               else _fit_line(vtxt, x1 - x0, y1 - y0, 1)
               if getattr(e, "fit_text", False) else _FONT)
        _text_mid(cx, cy - ((vsz * 0.6) if lab else 0.0), vtxt,
                  (0.95, 0.95, 0.6, k), vsz)
    if not found and e.mapping:
        qx, qy = reg(e.x + e.w, e.y + e.h)
        _text_mid(qx - 8, qy - 8, "?", (1, 0.4, 0.3, 1))
    _draw_selection_poly(selected, e, v2d)
    if selected and e.kind == "IMAGE":
        for hx, hy in _wire_ctrl(s, e, v2d):
            _ellipse(hx, hy, 6.5, 6.5, (0.1, 0.1, 0.1, 1.0))
            _ellipse(hx, hy, 5.0, 5.0, (1.0, 1.0, 1.0, 1.0))


_STEM = 28.0
_HIT = 9.0


def _handles(e, v2d):
    """Where the handles of a selected node are, in the region: the four
    corners (C0..C3), SHEAR (middle of the top edge), ROT (on a stem beyond
    it) and the two flip icons beside the node."""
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
    """The square behind a button next to the selected node."""
    _quad(fx - 14, fy - 14, fx + 14, fy + 14, (0.1, 0.1, 0.1, 1.0))
    _quad(fx - 13, fy - 13, fx + 13, fy + 13,
          (1.0, 0.65, 0.2, 1.0) if on else (0.30, 0.30, 0.33, 1.0))


# ---- sockets --------------------------------------------------------------
#
# Every input node has an input socket (left) for each variable it holds and
# an output socket (right) for each value it makes. A Value text has an input
# socket for each line it shows, and a spare one to add a line; a picture has
# one. Sockets only draw when they are connected, when the sockets of all
# (or of this node) are switched on, while the mouse is over the node, or
# while a wire is being dragged.

_SOCK_FONT = 18.0
_SOCK_R = 6.5


class _VSlot:
    """An input socket of a Value text or a picture."""
    mode = "VAL"

    def __init__(self, e, k, label, ref="", eid=0):
        self.e, self.k, self.label, self._ref, self.eid = e, k, label, ref, eid
        self.owner = None

    def ref(self):
        return self._ref

    def linked(self):
        return bool(self._ref)

    assigned = linked


def _ref_label(s, ref):
    """A readable name for an output: "Scale X", "H", or the mapping."""
    if ref.startswith("~"):                  # a Value text line passed on
        for x in s.vis_elems:
            if x.kind == "VALUE" and x.eid and ref.startswith("~%d." % x.eid):
                for v in x.val_in:
                    if ref == "~%d.%d" % (x.eid, v.uid):
                        return v.label or _ref_label(s, v.ref)
        return "Pass"
    name, _, tag = ref.partition("#")
    if not tag:
        return name
    if tag in _slots._TR_WORDS:
        return _slots._TR_WORDS[tag]
    return "%s %s" % (name, tag)


def _first_ref(s, src):
    outs = _node_io(s, src)[1]
    return outs[0][1] if outs else ""


def _value_entries(s, e):
    """[(eid, output, label)] a Value text shows, in order: its inputs, or
    the one node it was connected to before it had inputs."""
    if len(e.val_in):
        return [(v.eid, v.ref, v.label) for v in e.val_in]
    src = _src_elem(s, e)
    if src is not None:
        return [(src.eid, _first_ref(s, src), "")]
    return []


def _node_io(s, e):
    """([input sockets], [(label, output)]) of a node."""
    if e.kind == "INPUT" and e.mapping:
        m = s.mappings.get(e.mapping)
        if m is None:
            return [], []
        em = _element_mappings(s, e)
        pair = len(em) == 2 and all(s.mappings.get(n) is not None
                                    for _l, n in em)
        if not pair:
            return _slots.slot_list(m), _slots.out_list(m)
        ins = []
        for lab, nm in em:
            for sl in _slots.slot_list(s.mappings.get(nm)):
                sl.label = lab if sl.label == "In" else "%s %s" % (lab,
                                                                  sl.label)
                ins.append(sl)
        return ins, list(em)
    if e.kind == "VALUE":
        ins = [_VSlot(e, k, lab or _ref_label(s, ref), ref, eid)
               for k, (eid, ref, lab) in enumerate(_value_entries(s, e))]
        ins.append(_VSlot(e, None, "+"))
        outs = []
        if e.eid:                         # each line passes straight on
            outs = [(v.label or _ref_label(s, v.ref), "~%d.%d" % (e.eid, v.uid))
                    for v in e.val_in]
        return ins, outs
    if e.kind == "IMAGE":
        src = _src_elem(s, e)
        if src is None:
            return [_VSlot(e, None, "Source")], []
        return [_VSlot(e, 0, "Source", _first_ref(s, src), src.eid)], []
    return [], []


def _has_links(s, uid):
    """Whether this tab has any node with sockets."""
    return any(x.tab == uid and (x.kind in _SINK
                                 or (x.kind == "INPUT" and x.mapping))
               for x in s.vis_elems)


def _sock_pos(e, side, k, n, v2d):
    """Region position of socket k of n on the left ("IN") or right
    ("OUT") side of a node."""
    m = _elem_mat(e)
    drop = 0.0
    frac = 1.0 - (k + 1.0) / (n + 1.0)
    if e.kind == "VALUE":               # the sockets line up with the text
        rows = n - 1 if side == "IN" else n
        if k < rows:
            frac = 1.0 - (k + 0.5) / rows
        elif rows:                      # the spare socket, under the node
            frac, drop = 0.0, 18.0
        else:
            frac = 0.5
    x, y = _xf(e, e.x if side == "IN" else e.x + e.w,
               e.y + e.h * frac, m)
    p = v2d.view_to_region(x, y, clip=False)
    return (p[0] - 10.0 if side == "IN" else p[0] + 10.0), p[1] - drop


def _slot_pos(e, k, n, v2d):          # (kept for older callers)
    return _sock_pos(e, "IN", k, n, v2d)


def _sock_at(s, uid, v2d, mx, my, side=None, skip=-1, reach=22.0):
    """(node index, "IN" or "OUT", socket index) of the socket nearest the
    mouse, else (-1, "", -1). Locked nodes are left out."""
    best, bd = (-1, "", -1), reach
    for i, x in enumerate(s.vis_elems):
        if (i == skip or x.tab != uid or not x.visible
                or not _elem_visible(s, x) or _elem_locked(s, x)):
            continue
        ins, outs = _node_io(s, x)
        for sd, items in (("IN", ins), ("OUT", outs)):
            if side and sd != side:
                continue
            for k in range(len(items)):
                px, py = _sock_pos(x, sd, k, len(items), v2d)
                d = math.hypot(mx - px, my - py)
                if d <= bd:
                    best, bd = (i, sd, k), d
    return best


def _find_out(s, uid, ref):
    """(node index, socket index, count) of the first shown node that makes
    the output `ref`, else None."""
    for i, x in enumerate(s.vis_elems):
        if (x.kind in ("INPUT", "VALUE") and x.tab == uid and x.visible
                and _elem_visible(s, x)):
            outs = _node_io(s, x)[1]
            for k, (_lab, r) in enumerate(outs):
                if r == ref:
                    return i, k, len(outs)
    return None


def _wire_src(s, uid, sl):
    """Where the wire into socket `sl` starts: (node index, socket, count),
    or None."""
    ref = sl.ref()
    if not ref:
        return None
    if sl.mode == "VAL":
        for i, x in enumerate(s.vis_elems):
            if x.eid == sl.eid and x.tab == uid and x.visible \
                    and _elem_visible(s, x):
                outs = _node_io(s, x)[1]
                for k, (_lab, r) in enumerate(outs):
                    if r == ref:
                        return i, k, len(outs)
                return (i, 0, max(1, len(outs))) if outs else None
        return None
    return _find_out(s, uid, ref)


def _bezier(a, b, n=24):
    """A smooth curve from a (an output, leaving to the right) to b (a slot,
    entered from the left)."""
    d = max(30.0, abs(b[0] - a[0]) * 0.5)
    c1, c2 = (a[0] + d, a[1]), (b[0] - d, b[1])
    pts = []
    for i in range(n + 1):
        t = i / n
        u = 1.0 - t
        pts.append((u ** 3 * a[0] + 3 * u * u * t * c1[0]
                    + 3 * u * t * t * c2[0] + t ** 3 * b[0],
                    u ** 3 * a[1] + 3 * u * u * t * c1[1]
                    + 3 * u * t * t * c2[1] + t ** 3 * b[1]))
    return pts


def _wires(s, uid, v2d):
    """[(sink node, socket index, start, end, source node or None)] for
    every connected input socket of this tab."""
    out = []
    for xi, x in enumerate(s.vis_elems):
        if x.tab != uid or not x.visible or not _elem_visible(s, x):
            continue
        ins = _node_io(s, x)[0]
        for k, sl in enumerate(ins):
            src = _wire_src(s, uid, sl)
            if src is None or src[0] == xi:
                continue
            si, ko, no = src
            out.append((xi, k,
                        _sock_pos(s.vis_elems[si], "OUT", ko, no, v2d),
                        _sock_pos(x, "IN", k, len(ins), v2d), si))
    return out


def _wire_ctrl(s, e, v2d):
    """Region positions of the handles of the wire into a Value text or a
    picture (the one wire it has, when it has just one)."""
    uid = e.tab
    mine = [w for w in _wires(s, uid, v2d) if s.vis_elems[w[0]] is e]
    if len(mine) != 1:
        return []
    return _uv_points(mine[0][2], mine[0][3], e.wire_handles)


def _draw_wires(sc, s, uid, v2d, scale):
    """All the wires, under the nodes."""
    for xi, k, a, b, si in _wires(s, uid, v2d):
        x, src = s.vis_elems[xi], s.vis_elems[si]
        sink = x.kind in _SINK
        th = max(1.0, (x.wire_thickness if sink else 2.0) * scale)
        wc = (0.55, 0.7, 1.0)
        if sink:
            wc = x.wire_color
            if x.use_wire_active:
                sv, _ib, sfound = _elem_state(sc, s, src)
                if sfound and abs(sv) > ACTIVE_MIN:
                    wc = x.wire_active_color
        col = (*tuple(wc), 0.95)
        ctl = len(x.wire_handles) and sink
        if ctl:
            pts = _spline([a] + _uv_points(a, b, x.wire_handles) + [b])
        else:
            pts = _bezier(a, b)
        _strip(_strip_pts(pts, th, False), col)


def _label_at(x, y, txt, right, col):
    """A socket label beside its dot, on a dark plate so it reads on
    anything."""
    blf.size(0, _SOCK_FONT)
    w, h = blf.dimensions(0, txt)
    x0 = x + 9.0 if right else x - 9.0 - w
    _quad(x0 - 3.0, y - h * 0.5 - 3.0, x0 + w + 3.0, y + h * 0.5 + 3.0,
          (0.08, 0.08, 0.1, 0.75))
    _text(x0, y - h * 0.5, txt, col, _SOCK_FONT)


def _show_socks(s, x, xi):
    """Whether the unconnected sockets of a node show."""
    return bool(getattr(s, "vis_sock_show", False)
                or getattr(x, "sock_show", False) or xi == _hover["idx"])


def _show_labels(s, x, xi):
    return bool(getattr(s, "vis_sock_labels", False)
                or getattr(x, "sock_labels", False)
                or xi == s.vis_active_elem or _link["on"])


def _sock_value(sd, it):
    """The number at a socket: what a linked input reads (or the number
    typed into it), what an output gives. None when there is none."""
    try:
        scope = bpy.context.scene.name
        if sd == "OUT":
            return _ref_value(scope, it[1])
        r = it.ref()
        if r:
            return _ref_value(scope, r)
        if it.mode == "REF" and it.attr == "ref":
            return float(it.obj.value)
    except Exception:  # noqa: BLE001
        pass
    return None


def _draw_socks(s, uid, v2d):
    """The sockets of every node of the tab, with their labels."""
    used = set()
    for x in s.vis_elems:
        if x.tab == uid and x.visible and _elem_visible(s, x):
            used.update(sl.ref() for sl in _node_io(s, x)[0] if sl.ref())
    for xi, x in enumerate(s.vis_elems):
        if x.tab != uid or not x.visible or not _elem_visible(s, x):
            continue
        ins, outs = _node_io(s, x)
        if not ins and not outs:
            continue
        reveal = _show_socks(s, x, xi)
        labels = _show_labels(s, x, xi)
        locked = _elem_locked(s, x)
        showv = bool(getattr(x, "sock_values", False))
        for sd, items in (("IN", ins), ("OUT", outs)):
            n = len(items)
            for k, it in enumerate(items):
                lab, linked = (it.label, it.linked()) if sd == "IN" \
                    else (it[0], it[1] in used)
                target = (_link["on"] and not locked
                          and _link["out"] == (sd == "IN"))
                if showv:
                    val = _sock_value(sd, it)
                    if val is not None:
                        vtxt = "%.*f" % (max(0, min(6, int(x.value_digits))),
                                         val)
                        lab = "%s %s" % (lab, vtxt) if labels else vtxt
                if not (linked or reveal or target):
                    if showv and val is not None:
                        px, py = _sock_pos(x, sd, k, n, v2d)
                        _label_at(px, py, lab, sd == "OUT",
                                  (0.95, 0.95, 0.6, 1.0))
                    continue
                px, py = _sock_pos(x, sd, k, n, v2d)
                _ellipse(px, py, _SOCK_R + 1.5, _SOCK_R + 1.5,
                         (0.1, 0.1, 0.1, 1.0))
                if target:
                    col = (0.45, 0.85, 0.5, 1.0)
                elif linked:
                    col = (0.55, 0.7, 1.0, 1.0)
                else:
                    col = (0.4, 0.4, 0.46, 1.0)
                _ellipse(px, py, _SOCK_R, _SOCK_R, col)
                if not linked and not target:
                    _ellipse(px, py, 2.0, 2.0, (0.1, 0.1, 0.1, 1.0))
                if labels or (showv and val is not None):
                    _label_at(px, py, lab, sd == "OUT",
                              (0.92, 0.92, 0.96, 1.0))


def _wire(p0, p1, th, col):
    """A straight connecting line (handles bend it, see _spline)."""
    _strip(_strip_pts([p0, p1], th, False), col)


_anc_hint = {"pts": []}      # anchor point a dragged line end snaps to
_link = {"on": False, "a": (0.0, 0.0), "b": (0.0, 0.0), "out": True}
_hover = {"idx": -1}
_over = {"idx": -1}         # the element under the mouse (any element)


def _hover_for(s, v2d, mx, my):
    """The node whose sockets should show: the one under the mouse, or
    with a socket next to it. Nodes that are locked (or on a locked tab)
    never show them."""
    uid = _tab_uid(s)
    if uid == 0 or _tab_locked(s):
        return -1
    i, _sd, _k = _sock_at(s, uid, v2d, mx, my, reach=16.0)
    if i >= 0:
        return i
    scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
    j = _hit_elem(s, uid, *v2d.region_to_view(mx, my), tol=4.0 / scale)
    if (j >= 0 and not _bank_locked(s, s.vis_elems[j].bank)
            and (s.vis_elems[j].kind in _SINK
                 or s.vis_elems[j].kind == "INPUT")):
        return j
    return -1


def _draw_selection_poly(selected, e, v2d):
    """The outline of the selected node, however it is turned, with a
    handle on each corner to resize from."""
    if not selected:
        return
    pts = [tuple(v2d.view_to_region(x, y, clip=False))
           for x, y in _corners(e)]
    _strip(_strip_pts(pts, 2.0, True), (1.0, 0.65, 0.2, 1.0))
    _draw_handles(e, v2d)
    if e.kind == "INPUT":
        try:
            _draw_tr_handles(e.id_data.joydriver, e, v2d)
        except AttributeError:
            pass


def _draw_selection(selected, x0, y0, x1, y1):
    if selected:
        _frame(x0 - 2, y0 - 2, x1 + 2, y1 + 2, (1.0, 0.65, 0.2, 1.0), 2.0)
        _quad(x1 - 8, y0 - 2, x1 + 4, y0 + 10, (1.0, 0.65, 0.2, 1.0))


def _margin(w, h):
    """The space kept free between fitted text and the edge of its box."""
    return max(4.0, 0.08 * min(w, h))


def _fit_line(txt, w, h, lines=1, tight=False):
    """The text size at which one line fits a node of w by h pixels
    (sharing the height between `lines` lines), with a margin. `tight`
    uses a small margin and line spacing so the text fills the box."""
    mg = 5.0 if tight else _margin(w, h)
    aw, ah = w - 2 * mg, (h - 2 * mg) / max(1, lines)
    if aw <= 0 or ah <= 0 or not txt:
        return 6.0
    blf.size(0, 10.0)
    w10 = blf.dimensions(0, txt)[0] or 1.0
    return max(6.0, min(ah / (1.0 if tight else 1.2), 10.0 * aw / w10))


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
    rows = (shown is not None and not edit and e.kind == "VALUE"
            and ("\n" in shown or len(getattr(e, "val_in", ())) > 0))
    step = None
    if rows:
        # One row per line, as tall as its socket's slot, each line as big
        # as fits the row and the width (no wrapping).
        parts = buf.split("\n")
        ranges, a0 = [], 0
        for t in parts:
            ranges.append((a0, a0 + len(t)))
            a0 += len(t) + 1
        mg = 4.0
        x0, x1 = x0 + mg, x1 - mg
        step = (y1 - y0) / max(1, len(parts))
        blf.size(0, 10.0)
        wmax = max(blf.dimensions(0, t)[0] for t in parts) or 1.0
        cap = min(step * 0.7, 10.0 * max(1.0, x1 - x0) / wmax)
        size = max(5.0, cap if (len(parts) > 1 or e.fit_text)
                   else min(size, cap))
    elif getattr(e, "fit_text", False) or (shown is not None and not edit
                                            and "\n" in shown):
        # The biggest size at which the wrapped text fits inside a margin.
        mg = _margin(x1 - x0, y1 - y0)
        aw, ah = (x1 - x0) - 2 * mg, (y1 - y0) - 2 * mg
        x0, x1, y1 = x0 + mg, x1 - mg, y1 - mg
        lo, hi = 6.0, max(6.0, ah)
        size = 6.0
        if aw > 0 and ah > 0:
            for _ in range(12):
                mid = (lo + hi) * 0.5
                size = mid
                rg = _wrap_ranges(buf, aw, measure)
                fits = (len(rg) * mid * 1.3 - 0.3 * mid <= ah
                        and all(measure(buf[a:b]) <= aw for a, b in rg))
                if fits:
                    lo = mid
                else:
                    hi = mid
            size = lo
    if not rows:
        ranges = _wrap_ranges(buf, x1 - x0, measure)
    col = (*tuple(e.text_color), 1.0)
    ck, co = _caret_line(ranges, edit["cur"]) if edit else (-1, 0)
    if edit:
        _quad(x0, y0, x1, y1, (0.0, 0.0, 0.0, 0.35))
        _frame(x0, y0, x1, y1, (1.0, 0.65, 0.2, 0.9), 1.0)
    y = y1 - step * 0.5 - size * 0.35 if rows else y1 - size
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
        y -= step if rows else size * 1.3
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
    """One tab: a colored stripe on the left, the picture and the label."""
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


def _draw_lock(s, w, h):
    """The padlock of the active bank, always on screen."""
    x0, y0, x1, y1 = _lock_rect(w, h)
    on = _bank_locked(s, s.active_bank)
    _quad(x0, y0, x1, y1, (0.78, 0.45, 0.12, 1.0) if on
          else (0.16, 0.16, 0.18, 1.0))
    _frame(x0, y0, x1, y1, (1.0, 1.0, 1.0, 0.25), 1.0)
    c = (1.0, 1.0, 1.0, 1.0) if on else (0.8, 0.8, 0.84, 1.0)
    cx = (x0 + x1) * 0.5
    bw, bh = 12.0, 9.0                          # the body
    by0 = y0 + 6.0
    _quad(cx - bw * 0.5, by0, cx + bw * 0.5, by0 + bh, c)
    sx0, sx1 = cx - 4.0, cx + 4.0               # the shackle
    top = by0 + bh + 7.0
    _quad(sx0, by0 + bh, sx0 + 2.0, top, c)
    _quad(sx1 - 2.0, by0 + bh + (0.0 if on else 3.0), sx1, top, c)
    _quad(sx0, top - 2.0, sx1, top, c)
    _text(x0 - 6.0 - blf.dimensions(0, _bank_label(s, s.active_bank))[0],
          (y0 + y1) * 0.5 - 4.0, _bank_label(s, s.active_bank),
          (0.75, 0.75, 0.8, 0.9))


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
    _v["scope"] = sc.name
    try:
        _update_live_poses(sc, s)
    except Exception:  # noqa: BLE001
        _rt["live_pose"] = {}
    w, h = region.width, region.height
    v2d = _zv(region)
    try:
        gpu.state.blend_set("NONE")
        _quad(0, 0, w, h, (0.105, 0.105, 0.115, 1.0))
        gpu.state.blend_set("ALPHA")
        if s.vis_grid:
            _draw_grid(v2d, w, h)
        uid = _tab_uid(s)
        sel = s.vis_active_elem
        shown = 0
        scale0 = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                     - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
        _draw_wires(sc, s, uid, v2d, scale0)
        for i, e in enumerate(s.vis_elems):
            if (e.tab == uid and e.visible
                    and (_elem_visible(s, e) or i == sel)):
                _draw_elem(sc, s, e, v2d, i == sel,
                           _ed["on"] and i == _ed["idx"])
                shown += 1
        _draw_socks(s, uid, v2d)
        for hx, hy in _anc_hint["pts"]:             # the point a line end
            rx, ry = v2d.view_to_region(hx, hy, clip=False)   # will hold
            _ellipse(rx, ry, 8.0, 8.0, (0.45, 0.85, 0.5, 0.9))
            _ellipse(rx, ry, 4.5, 4.5, (0.08, 0.08, 0.1, 1.0))
        try:
            _colorview.sample_all(sc, s, v2d, w, h, uid)
        except Exception as ex:  # noqa: BLE001
            _rt["vis_err"] = "The Eyedropper failed: %s" % ex
            _colorview._off["dead"] = True
        if _link["on"]:
            a, b = _link["a"], _link["b"]
            _wire(*((a, b) if _link["out"] else (b, a)), 2.5,
                  (1.0, 0.85, 0.4, 0.9))
        if shown == 0:
            _text_centred(w * 0.5, h * 0.5,
                          "Empty tab: open the sidebar (N) and add nodes",
                          (0.7, 0.7, 0.75, 0.8))
        if _zoomview.state["z"] > 1.0:
            _text(10, 24, "Extra zoom x%.1f%s" % (
                _zoomview.state["z"],
                "  (maximum)" if _zoomview.state["z"]
                >= _zoomview.MAX_EXTRA - 1e-6 else ""),
                  (0.7, 0.8, 1.0, 0.8))
        _v["ui_inset"] = _ui_inset(getattr(bpy.context, "area", None), region)
        if _advanced():
            _draw_lock(s, w, h)
            _draw_tabs(s, w, h)
        if _ed["on"]:
            _text(10, 44, "Editing: Esc cancels, click outside to finish, "
                  + ("Enter = new line, Ctrl+Enter finishes"
                     if _ed["multi"] else "Enter finishes"),
                  (1.0, 0.8, 0.4, 1.0))
        if _place["what"]:
            _text(10, 64, "Click to place %s  (right-click cancels)"
                  % _place["label"], (0.5, 0.9, 0.6, 1.0))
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


def _redraw_body(area):
    """Redraw the view and its sidebar, not the header: other add-ons draw
    in the header, and redrawing it 30 times a second repeats any error
    they raise there."""
    done = False
    for r in getattr(area, "regions", ()):
        if r.type in ("WINDOW", "UI"):
            r.tag_redraw()
            done = True
    if not done:
        area.tag_redraw()


def _is_view(context):
    sp = context.space_data
    return (sp is not None and sp.type == "NODE_EDITOR"
            and getattr(sp, "tree_type", "") == TREE_ID)


def _view_centre(context):
    """The middle of what the view shows, in view space."""
    r = context.region
    if r is None or r.type != "WINDOW":
        r = next((x for x in getattr(context.area, "regions", ())
                  if x.type == "WINDOW"), None)
    if r is not None and r.type == "WINDOW":
        try:
            return tuple(_zv(r).region_to_view(r.width * 0.5,
                                                 r.height * 0.5))
        except Exception:  # noqa: BLE001
            pass
    return (0.0, 0.0)


# --------------------------------------------------------------------------
# Operators
# --------------------------------------------------------------------------

# ---- placing a mapping or a bank from the lists -------------------------

_place = {"what": "", "idx": -1, "label": ""}


def _place_label(s, what, idx):
    """The name of a bank, command or viewport mapping, for its label."""
    if what == "BANK":
        from .common import _bank_name
        return _bank_name(s, idx + 1)
    if what == "COMMAND":
        from .ui import _action_text
        return _action_text(s, s.actions[idx])[0]
    from .viewmaps import what_text
    return what_text(s.viewmaps[idx])


def _input_spec(s, what, idx):
    """What a command or a viewport mapping is driven by: a Driver Mapping
    name ("map", name), or an input ("in", source, device, index, device2,
    index2). None when it has no input yet."""
    if what == "COMMAND":
        a = s.actions[idx]
        if a.virtual:
            return ("map", a.virtual) if s.mappings.get(a.virtual) else None
        src = {"BUTTON": "BUTTON", "HAT_UP": "HAT_Y", "HAT_DOWN": "HAT_Y",
               "HAT_LEFT": "HAT_X", "HAT_RIGHT": "HAT_X", "HAT_X": "HAT_X",
               "HAT_Y": "HAT_Y", "BUTTON_PAIR": "BUTTON_PAIR"}.get(a.input)
        if src is None or a.index < 1:
            return None
        return ("in", src, a.device, a.index, a.device2, a.index2)
    v = s.viewmaps[idx]
    if v.source == "MAPPING":
        return ("map", v.mapping) if s.mappings.get(v.mapping) else None
    if v.index < 1 or (v.source == "BUTTON_PAIR" and v.index2 < 1):
        return None
    return ("in", v.source, v.device, v.index, v.device2, v.index2)


def _mapping_for_input(s, spec, label):
    """The Driver Mapping that reads `spec`'s input: one that exists, else a
    new one (an input node can only follow a Driver Mapping)."""
    if spec[0] == "map":
        return s.mappings.get(spec[1])
    _t, src, dev, idx, dev2, idx2 = spec
    for m in s.mappings:
        if (getattr(m, "virtual", False) or m.adv_input or m.source != src
                or m.device != dev or m.index != idx):
            continue
        if src == "BUTTON_PAIR" and (m.device2 != dev2 or m.index2 != idx2):
            continue
        return m
    from .drivers import _new_mapping
    keep = s.active_index
    base, n, name = label or "Input", 1, label or "Input"
    while s.mappings.get(name) is not None:
        n += 1
        name = "%s %d" % (base, n)
    m = _new_mapping(s, name)
    _set_any(m, "source", src)
    m.device, m.index = dev, idx
    if src == "BUTTON_PAIR":
        m.device2, m.index2 = dev2, idx2
    s.active_index = keep
    return m


def _place_element(s, what, idx, centre):
    """Add the node for a Driver Mapping, a command or a viewport mapping
    (an input node that shows the input it uses), or a bank (a text label
    with the bank's name), at `centre`. Returns "" or a message."""
    uid = _tab_uid(s)
    if uid == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    m = None
    label = ""
    if what == "MAPPING":
        if not 0 <= idx < len(s.mappings):
            return "That mapping is gone"
        m = s.mappings[idx]
        label = m.name
    elif what in ("COMMAND", "VIEWMAP"):
        try:
            label = _place_label(s, what, idx)
            spec = _input_spec(s, what, idx)
        except (IndexError, KeyError):
            return "That entry is gone"
        if spec is None:
            return "%s has no input yet" % label
        m = _mapping_for_input(s, spec, label)
        if m is None:
            return "No input to follow"
    if m is not None:
        e = s.vis_elems.add()
        e.tab = uid
        _apply_defaults(e)
        e.mapping = m.name
        _start_drag_mode(e, m)
        e.name = label
        e.bank = m.bank
        if m.source == "COLOR":
            e.w, e.h = _colorview.DEFAULT_SIZE[e.col_view]
            if e.show_label and e.name:
                e.h += 18.0
            e.shape = "BOX"
        elif m.source in _widgets.NEW_SOURCES:
            e.w, e.h = 140.0, 48.0
            e.shape = "BOX"
    else:
        e = s.vis_elems.add()
        e.kind, e.tab, e.shape, e.show_label = "TEXT", uid, "NONE", False
        e.w, e.h = 140.0, 30.0
        e.use_fill = e.use_outline = True
        e.fill_opacity = 1.0
        e.text = e.name = _place_label(s, what, idx)
    e.x = _snap(centre[0] - e.w * 0.5, s.vis_snap)
    e.y = _snap(centre[1] - e.h * 0.5, s.vis_snap)
    s.vis_active_elem = len(s.vis_elems) - 1
    return ""


def _view_areas():
    """Every controller view area in every window."""
    found = []
    try:
        for w in bpy.context.window_manager.windows:
            for a in w.screen.areas:
                sp = a.spaces.active
                if a.type == "NODE_EDITOR" and getattr(sp, "tree_type",
                                                       "") == TREE_ID:
                    found.append(a)
    except Exception:  # noqa: BLE001
        pass
    return found


def _place_redraw():
    for a in _view_areas():
        _redraw_body(a)


class JOYDRIVER_OT_vis_place(Operator):
    bl_idname = "joydriver.vis_place"
    bl_label = "Place on Layout"
    bl_description = ("Pick this up, then click in the controller view to "
                      "drop it there as a node (a command or viewport mapping "
                      "shows the input it uses; a bank becomes a text label). The list "
                      "entry stays. "
                      "Click again, or right-click in the view, to cancel")

    what: EnumProperty(items=[("MAPPING", "Mapping", ""),
                              ("BANK", "Bank", ""),
                              ("COMMAND", "Command", ""),
                              ("VIEWMAP", "Viewport Mapping", "")],
                       options={"HIDDEN", "SKIP_SAVE"})
    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        if _place["what"] == self.what and _place["idx"] == self.index:
            _place.update(what="", idx=-1, label="")
            _place_redraw()
            return {"FINISHED"}
        if not _view_areas():
            self.report({"WARNING"}, "Open the Controller View first")
            return {"CANCELLED"}
        s = _cfg(context.scene)
        if self.what == "MAPPING":
            if not 0 <= self.index < len(s.mappings):
                return {"CANCELLED"}
            label = s.mappings[self.index].name
        else:
            try:
                label = _place_label(s, self.what, self.index)
            except (IndexError, KeyError):
                return {"CANCELLED"}
        _place.update(what=self.what, idx=self.index, label=label)
        _place_redraw()
        self.report({"INFO"}, "Click in the controller view to place %s"
                    % label)
        return {"FINISHED"}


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
        if not _advanced():             # simple mode: show the BlendJoy tab
            try:
                for reg in area.regions:
                    if reg.type == "UI":
                        reg.active_panel_category = "BlendJoy"
            except Exception:  # noqa: BLE001
                pass
        return {"FINISHED"}


class JOYDRIVER_OT_vis_item(Operator):
    bl_idname = "joydriver.vis_item"
    bl_label = "Edit View List"
    bl_options = {"REGISTER", "UNDO"}

    kind: EnumProperty(items=[("TAB", "Tab", ""), ("ELEM", "Node", ""),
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
        names = {"TAB": "tab", "ELEM": "node", "LAYER": "picture"}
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
    bl_label = "Add Node per Driver Mapping"
    bl_description = ("Add a node for every mapping that has none in "
                      "this tab (only those of the tab's controller and "
                      "bank, when it has them)")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = _cfg(context.scene)
        if _tab_locked(s):
            self.report({"WARNING"}, _LOCKED)
            return {"CANCELLED"}
        n = _add_all(s, _view_centre(context))
        self.report({"INFO"}, "%d node(s) added" % n)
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
        return ("Add a text that shows the output value of an input node "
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
    bl_description = "Disconnect this Value text from its input node"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return (0 <= i < len(s.vis_elems)
                and s.vis_elems[i].source_eid != 0)

    def execute(self, context):
        s = _cfg(context.scene)
        s.vis_elems[s.vis_active_elem].source_eid = 0
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_OT_vis_val_input(Operator):
    bl_idname = "joydriver.vis_val_input"
    bl_label = "Value Text Input"
    bl_description = "Move or remove an input (a line) of this Value text"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(items=[("UP", "Up", ""), ("DOWN", "Down", ""),
                                ("REMOVE", "Remove", "")],
                         options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return (0 <= i < len(s.vis_elems) and s.vis_elems[i].kind == "VALUE"
                and not _elem_locked(s, s.vis_elems[i]))

    def execute(self, context):
        s = _cfg(context.scene)
        e = s.vis_elems[s.vis_active_elem]
        _value_migrate(s, e)
        msg = _val_action(e, self.action)
        if msg:
            self.report({"INFO"}, msg)
        vis_dirty()
        return {"FINISHED"}


def _val_action(e, action):
    """Move the selected input of a Value text up or down, or remove it.
    Returns "" or why nothing happened."""
    n, k = len(e.val_in), e.val_active
    if not 0 <= k < n:
        return "No input selected"
    if action == "REMOVE":
        e.val_in.remove(k)
        e.val_active = max(0, min(k, n - 2))
    elif action == "UP" and k > 0:
        e.val_in.move(k, k - 1)
        e.val_active = k - 1
    elif action == "DOWN" and k < n - 1:
        e.val_in.move(k, k + 1)
        e.val_active = k + 1
    return ""


class JOYDRIVER_UL_vinputs(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        row.label(text="%d" % (index + 1))
        row.prop(item, "label", text="", emboss=False,
                 placeholder=item.ref.replace("#", " ") or "(empty)")
        row.label(text=item.ref.replace("#", " "))


class JOYDRIVER_OT_vis_seg_reset(Operator):
    bl_idname = "joydriver.vis_seg_reset"
    bl_label = "Put Segments Back"
    bl_description = ("Move every segment back to its original spot, shape "
                      "and size (pictures stay)")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return 0 <= i < len(s.vis_elems) and (
            len(s.vis_elems[i].seg_offs) > 0
            or any(d.shape != "ORIGINAL" or d.w or d.h
                   for d in s.vis_elems[i].seg_data))

    def execute(self, context):
        s = _cfg(context.scene)
        e = s.vis_elems[s.vis_active_elem]
        e.seg_offs.clear()
        for d in e.seg_data:
            d.shape, d.w, d.h = "ORIGINAL", 0.0, 0.0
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


def _paste_dir():
    import os
    from .visimages import _cache_dir
    d = os.path.join(_cache_dir(), "pasted")
    os.makedirs(d, exist_ok=True)
    return d


def _clip_external(path):
    """Ask the operating system for the clipboard picture, as a PNG file."""
    import os
    import subprocess
    import sys
    if sys.platform.startswith("win"):
        ps = ("Add-Type -AssemblyName System.Windows.Forms;"
              "Add-Type -AssemblyName System.Drawing;"
              "$i=[System.Windows.Forms.Clipboard]::GetImage();"
              "if($i){$i.Save('%s',[System.Drawing.Imaging.ImageFormat]::Png)}"
              % path.replace("'", "''"))
        cmds = [["powershell", "-NoProfile", "-STA", "-Command", ps]]
        out = None
    else:
        cmds = [["wl-paste", "--type", "image/png"],
                ["xclip", "-selection", "clipboard", "-t", "image/png",
                 "-o"]]
        out = True
    for cmd in cmds:
        try:
            if out:
                r = subprocess.run(cmd, capture_output=True, timeout=8)
                if r.returncode == 0 and r.stdout[:4] == b"\x89PNG":
                    with open(path, "wb") as f:
                        f.write(r.stdout)
            else:
                subprocess.run(cmd, capture_output=True, timeout=15)
        except Exception:  # noqa: BLE001
            continue
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return True
    return False


def _clipboard_image(context):
    """Save the picture on the clipboard as a PNG in the add-on's folder and
    return (path, ""), or ("", why not)."""
    import os
    import time as _t
    path = os.path.join(_paste_dir(), "paste_%d.png" % int(_t.time() * 1000))
    before = set(bpy.data.images.keys())

    def blender_paste(**override):
        try:
            if override:
                with context.temp_override(**override):
                    return "FINISHED" in bpy.ops.image.clipboard_paste()
            return "FINISHED" in bpy.ops.image.clipboard_paste()
        except Exception:  # noqa: BLE001
            return False

    done = blender_paste()
    if not done:                    # the operator may want an Image Editor
        for win in context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == "IMAGE_EDITOR" and not done:
                    reg = next((r for r in area.regions
                                if r.type == "WINDOW"), None)
                    if reg is not None:
                        done = blender_paste(window=win, area=area,
                                             region=reg)
    new = [bpy.data.images[k] for k in bpy.data.images.keys()
           if k not in before]
    if done and new:
        img = new[-1]
        try:
            img.filepath_raw = path
            img.file_format = "PNG"
            img.save()
        except Exception:  # noqa: BLE001
            pass
        for im in new:                  # the file is what the layout keeps
            try:
                bpy.data.images.remove(im)
            except Exception:  # noqa: BLE001
                pass
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path, ""
    if _clip_external(path):
        return path, ""
    return "", "No picture on the clipboard"


def _clip_hint():
    """Why a picture could not be read, when a missing tool is the likely
    reason ("" when nothing points at a missing tool)."""
    import os
    import shutil
    import sys
    if sys.platform.startswith("win"):
        return ""
    if sys.platform == "darwin":
        return "Pasting pictures is not supported on macOS yet"
    kind = os.environ.get("XDG_SESSION_TYPE", "").lower()
    wayland = kind == "wayland" or (not kind
                                    and bool(os.environ.get("WAYLAND_DISPLAY")))
    tool, pkg, name = (("wl-paste", "wl-clipboard", "Wayland") if wayland
                       else ("xclip", "xclip", "X11"))
    if shutil.which(tool):
        return ""
    return ("This is a %s session. To paste pictures, install %s (package "
            "\"%s\"), then restart Blender." % (name, tool, pkg))


def _paste_text(s, text, pos):
    """The clipboard's text as a text block on the active tab."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not text.strip():
        return "No text on the clipboard"
    text = text[:4000]
    msg = _add_text(s, pos, True)
    if msg:
        return msg
    e = s.vis_elems[s.vis_active_elem]
    e.text = text
    e.name = (text.split("\n", 1)[0].strip() or "Text")[:32]
    lines = sum(max(1, -(-int(len(ln) * 0.55 * e.font_size) // int(e.w)))
                for ln in text.split("\n"))
    e.h = _snap(min(800.0, max(40.0, lines * e.font_size * 1.3 + 12.0)),
                s.vis_snap) or e.h
    e.y = _snap(pos[1] - e.h * 0.5, s.vis_snap)
    return ""


def _popup(context, title, lines, icon="INFO"):
    def draw(self, _ctx):
        for ln in lines:
            self.layout.label(text=ln)
    context.window_manager.popup_menu(draw, title=title, icon=icon)


class JOYDRIVER_OT_vis_paste_text(Operator):
    bl_idname = "joydriver.vis_paste_text"
    bl_label = "Paste Text"
    bl_description = "Add the text on the clipboard to this tab as a text block"
    bl_options = {"REGISTER", "UNDO"}

    at_menu: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        pos = (_v.get("rmb_pos") if self.at_menu and _v.get("rmb_pos")
               else _drop_pos(context, event))
        msg = _paste_text(_cfg(context.scene), context.window_manager.clipboard,
                          pos)
        if msg:
            self.report({"WARNING"}, msg)
            return {"CANCELLED"}
        vis_dirty()
        context.area.tag_redraw()
        return {"FINISHED"}

    def execute(self, context):
        return self.invoke(context, None)


class JOYDRIVER_OT_vis_paste_image(Operator):
    bl_idname = "joydriver.vis_paste_image"
    bl_label = "Paste Image"
    bl_description = ("Add the picture on the clipboard to this tab "
                      "(Ctrl+V over the controller view)")
    bl_options = {"REGISTER", "UNDO"}

    at_menu: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    text_ok: BoolProperty(
        default=False, options={"HIDDEN", "SKIP_SAVE"},
        description="With no picture on the clipboard, paste its text")

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        pos = (_v.get("rmb_pos") if self.at_menu and _v.get("rmb_pos")
               else _drop_pos(context, event))
        s = _cfg(context.scene)
        if _tab_locked(s):
            self.report({"WARNING"}, _LOCKED)
            return {"CANCELLED"}
        path, why = _clipboard_image(context)
        if not path:
            text = context.window_manager.clipboard
            if self.text_ok and (text or "").strip():
                msg = _paste_text(s, text, pos)
                if msg:
                    self.report({"WARNING"}, msg)
                    return {"CANCELLED"}
                vis_dirty()
                context.area.tag_redraw()
                return {"FINISHED"}
            hint = _clip_hint()
            if hint:
                _popup(context, "No picture could be pasted", [hint],
                       "ERROR")
            else:
                self.report({"WARNING"}, why)
            return {"CANCELLED"}
        msg = _add_image(s, path, pos)
        if msg:
            self.report({"WARNING"}, msg)
            return {"CANCELLED"}
        vis_dirty()
        context.area.tag_redraw()
        return {"FINISHED"}

    def execute(self, context):
        return self.invoke(context, None)


class JOYDRIVER_MT_view_canvas(Menu):
    bl_idname = "JOYDRIVER_MT_view_canvas"
    bl_label = "Controller View"

    def draw(self, context):
        row = self.layout.row()
        row.enabled = not _tab_locked(_cfg(context.scene))
        row.operator("joydriver.vis_paste_image", icon="PASTEDOWN").at_menu = True
        row = self.layout.row()
        row.enabled = not _tab_locked(_cfg(context.scene))
        row.operator("joydriver.vis_paste_text", icon="TEXT").at_menu = True


def _drop_pos(context, event):
    """Where a dropped file landed, in view space."""
    r = context.region
    if r is not None and r.type == "WINDOW" and event is not None:
        try:
            return tuple(_zv(r).region_to_view(event.mouse_region_x,
                                                 event.mouse_region_y))
        except Exception:  # noqa: BLE001
            pass
    return _view_centre(context)


def _drop_on_elem(s, paths, x, y):
    """Pictures dropped on an input or image node go into its pictures
    list; on a button of a Button Set, into that button (and the next ones,
    for several files). Returns None when no such node is there (the
    pictures become an image node), "" when done, else a message."""
    try:
        i = _hit_elem(s, _tab_uid(s), x, y)
    except AttributeError:                  # no view data: nothing to hit
        return None
    if i < 0 or s.vis_elems[i].kind not in ("INPUT", "IMAGE"):
        return None
    e = s.vis_elems[i]
    if _tab_locked(s) or _elem_locked(s, e):
        return _LOCKED
    if _bank_locked(s, e.bank):
        return _LOCKED_BANK
    s.vis_active_elem = i
    setm = _set_map(s, e)
    if setm is not None:
        px, py = _xf_inv(e, x, y)
        k = (_seg_at(s, e, px, py) if _segs_on(s, e)
             else _set_cell_at(e, len(setm.bset), px, py))
        if k >= 0:
            while len(e.cells) < len(setm.bset):
                e.cells.add()
            for j, p in enumerate(paths):
                if k + j < len(e.cells):
                    e.cells[k + j].image = p
            return ""
    if setm is None and e.kind == "INPUT" and _segs_on(s, e):
        px, py = _xf_inv(e, x, y)
        k = _seg_at(s, e, px, py)
        if k >= 0 and paths:                # a picture for that segment
            while len(e.cells) <= k:
                e.cells.add()
            e.cells[k].image = paths[0]
            return ""
    for p in paths:
        ly = e.layers.add()
        ly.image = p
        e.active_layer = len(e.layers) - 1
    return ""


class JOYDRIVER_OT_vis_drop_image(Operator):
    bl_idname = "joydriver.vis_drop_image"
    bl_label = "Add Dropped Images"
    bl_description = "Add the dropped picture files to this tab"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    directory: StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    files: CollectionProperty(type=getattr(bpy.types, "OperatorFileListNode", None),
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
        if self.placed:
            msg = _drop_on_elem(s, paths, x, y)
            if msg is not None:
                if msg:
                    self.report({"WARNING"}, msg)
                    return {"CANCELLED"}
                vis_dirty()
                return {"FINISHED"}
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


def _element_mappings(s, e):
    """[(label, mapping name)] a node can copy as a driver: its own,
    and the second one of a two-axes or two-hats node."""
    out = [("", e.mapping)]
    tm = _tr_map(s, e)
    if tm is not None:                      # a 7-Axis Transform: a driver each
        return [(_TR_LABELS[t], "%s#%s" % (tm.name, t)) for t in _TR_IDX]
    cm = s.mappings.get(e.mapping) if e.kind == "INPUT" and e.mapping \
        else None
    if cm is not None and cm.source == "COLOR":     # a driver for each value
        from . import colors
        return [(colors.NAMES[t], "%s#%s" % (cm.name, t))
                for t in colors.TAGS[cm.col_model]
                + (("A",) if cm.col_use_alpha else ())]
    if e.kind != "INPUT" or not e.mapping_y or e.mapping_y not in s.mappings:
        return out
    if _two_hats(s, e) is not None and s.mappings.get(e.mapping_y) is not None \
            and _hatlike(s.mappings.get(e.mapping_y)):
        return [("X Hat", e.mapping), ("Y Hat", e.mapping_y)]
    if (getattr(e, "drag_mode", "") == "STICK"
            and _axis_map(s, e.mapping) is not None
            and _axis_map(s, e.mapping_y) is not None):
        return [("X Axis", e.mapping), ("Y Axis", e.mapping_y)]
    return out


class JOYDRIVER_OT_copy_element_driver(Operator):
    bl_idname = "joydriver.copy_element_driver"
    bl_label = "Copy as New Driver"
    bl_description = ("Copy this node's input as a driver. Then "
                      "right-click any property and choose 'Paste Joystick "
                      "Driver: <name>' (Blender's own Paste Driver does not "
                      "know about it)")

    which: StringProperty(
        default="", options={"HIDDEN", "SKIP_SAVE"},
        description="The mapping to copy when the node has two (empty: "
                    "its first)")

    @classmethod
    def poll(cls, context):
        s = _src(context.scene).joydriver
        i = s.vis_active_elem
        return 0 <= i < len(s.vis_elems) and bool(s.vis_elems[i].mapping)

    def execute(self, context):
        src = _src(context.scene)
        s = src.joydriver
        e = s.vis_elems[s.vis_active_elem]
        name = self.which or e.mapping
        msg = _copy_mapping_driver(context, src, name)
        if msg is None:
            self.report({"WARNING"}, "'%s' is not a mapping any more"
                        % name)
            return {"CANCELLED"}
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_MT_view_elem(Menu):
    bl_idname = "JOYDRIVER_MT_view_elem"
    bl_label = "Controller Node"

    def draw(self, context):
        layout = self.layout
        s = _src(context.scene).joydriver   # (a linked one keeps its selection in the scene)
        i = s.vis_active_elem
        if 0 <= i < len(s.vis_elems) and s.vis_elems[i].mapping:
            e = s.vis_elems[i]
            pair = _element_mappings(s, e)
            if len(pair) > 1:                   # two axes or two hats
                for label, name in pair:
                    op = layout.operator(
                        "joydriver.copy_element_driver",
                        text=("Copy as New Driver: %s" % label
                              if "#" in name else
                              "Copy as New Driver: %s (%s)" % (label, name)),
                        icon="DRIVER")
                    op.which = name
            else:
                layout.operator("joydriver.copy_element_driver",
                                icon="DRIVER")
            cm_ = s.mappings.get(e.mapping)
            if cm_ is not None and cm_.source == "COLOR":
                _colorview.menu_items(layout, cm_.name)
            layout.operator("joydriver.vis_reset_values", icon="LOOP_BACK")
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


class JOYDRIVER_OT_view_zoom(Operator):
    bl_idname = "joydriver.view_zoom"
    bl_label = "Zoom Controller View"
    bl_description = ("Zoom the controller view. Past the editor's own "
                      "limit the wheel keeps zooming in")
    bl_options = {"INTERNAL"}

    direction: EnumProperty(items=[("IN", "In", ""), ("OUT", "Out", ""),
                                   ("RESET", "Reset", "")],
                            options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        if self.direction == "RESET":
            _zoomview.reset()
            context.area.tag_redraw()
            return {"PASS_THROUGH"}
        try:
            used = _zoomview.wheel(context.region, self.direction,
                                   event.mouse_region_x, event.mouse_region_y)
        except Exception:  # noqa: BLE001
            used = False
        if used:
            context.area.tag_redraw()
            return {"FINISHED"}
        return {"PASS_THROUGH"}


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
        v2d = _zv(context.region)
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
                v2d = _zv(context.region)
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
            name=labels["color" if k == "use_pos" else "color_" + k[4:]],
            default=_FACTORY[k],
            description="New nodes use their own color for this slot")
    props["advanced"] = BoolProperty(
        name="Advanced Mode", default=False, update=_advanced_update,
        description="Off: BlendJoy shows only the basics (devices, driver "
                    "mappings with axes, buttons and hats, and a simple "
                    "controller view). On: banks, collections, command and "
                    "viewport mappings, profiles and every other option. "
                    "Anything already set up keeps working while hidden")
    return props


def _advanced_update(self, context):
    """Turning Advanced Mode off puts the scene back on bank 0 with no
    collection chosen (the tick enforces it from then on)."""
    try:
        _redraw_ui()
    except Exception:  # noqa: BLE001
        pass


def _color_row(col, owner, use, color, text):
    """One color slot: its checkbox with the label, and the swatch on the
    same row."""
    row = col.split(factor=0.5, align=True)
    row.prop(owner, use, text=text)
    sub = row.row(align=True)
    sub.active = bool(getattr(owner, use))
    sub.prop(owner, color, text="")


def _draw_default_colors(layout, p):
    c = layout.column(align=True)
    for use, color, text in (("def_use_rest", "def_color_rest", "Rest"),
                             ("def_use_pos", "def_color", "Positive"),
                             ("def_use_neg", "def_color_neg", "Negative"),
                             ("def_use_max", "def_color_max", "Maximum"),
                             ("def_use_min", "def_color_min", "Minimum")):
        _color_row(c, p, use, color, text)


class JOYDRIVER_Prefs(AddonPreferences):
    bl_idname = __package__
    __annotations__ = _def_props()

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "advanced")
        layout.label(text="Default colors for new buttons in the "
                     "controller view")
        _draw_default_colors(layout, self)
        layout.operator("joydriver.vis_colors_reset", icon="LOOP_BACK")


class JOYDRIVER_OT_vis_colors_apply(Operator):
    bl_idname = "joydriver.vis_colors_apply"
    bl_label = "Apply Default Colors"
    bl_description = ("Give the default color set to the input nodes of "
                      "this tab, or of every tab. Locked tabs are skipped")
    bl_options = {"REGISTER", "UNDO"}

    all_tabs: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        n = _apply_to_elements(_cfg(context.scene), self.all_tabs)
        vis_dirty()
        self.report({"INFO"}, "%d node(s) recolored" % n)
        return {"FINISHED"}


class JOYDRIVER_OT_vis_colors_from_element(Operator):
    bl_idname = "joydriver.vis_colors_from_element"
    bl_label = "Use Selected Node's Colors"
    bl_description = ("Make the colors of the selected input node the "
                      "default color set for new nodes")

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
        self.report({"INFO"}, "Default colors set from '%s'" % e.name)
        return {"FINISHED"}


class JOYDRIVER_OT_vis_colors_reset(Operator):
    bl_idname = "joydriver.vis_colors_reset"
    bl_label = "Reset Default Colors"
    bl_description = "Go back to the factory color set"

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
                      "rounded corners, a fill color and a dotted outline")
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
    bl_description = "Rename a bank and change its color"
    bl_options = {"REGISTER", "UNDO"}

    bank: IntProperty(min=0, options={"HIDDEN", "SKIP_SAVE"})
    name: StringProperty(name="Name")
    label: StringProperty(
        name="Label",
        description="Text on the bank's tab in the controller view; empty "
                    "shows the name")
    icon: StringProperty(name="Icon", subtype="FILE_PATH",
                         description="PNG, JPG or SVG shown on the tab")
    color: FloatVectorProperty(name="Color", subtype="COLOR_GAMMA", size=3,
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
                         else "Bank 0")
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
    items = [("0", "Bank 0", "Not tied to a bank")]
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
    use_color: BoolProperty(name="Custom Color", default=False)
    color: FloatVectorProperty(name="Color", subtype="COLOR_GAMMA", size=3,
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


def _value_migrate(s, e):
    """Give a Value text that was connected before it had inputs its first
    input, so the list can be edited."""
    if not len(e.val_in) and e.source_eid:
        src = _src_elem(s, e)
        if src is not None:
            _ensure_eid(s, e)
            it = e.val_in.add()
            it.eid, it.ref, it.uid = src.eid, _first_ref(s, src), 1
        e.source_eid = 0


def _connect_to(s, src_e, ref, dst_e, k):
    """Make input socket `k` of `dst_e` take the output `ref` of `src_e`
    (a Value text appends a line when k is its spare socket or None).
    Returns "" or a message."""
    if src_e.kind not in ("INPUT", "VALUE") or not ref:
        return "Connect from an output socket of a node"
    if src_e is dst_e:
        return "A node cannot feed itself"
    if dst_e.kind == "INPUT":
        ins = _node_io(s, dst_e)[0]
        if k is None or not 0 <= k < len(ins):
            return "That node has no such input"
        sl = ins[k]
        msg = _slots.connect(sl, ref, sl.owner)
        if not msg:
            _redraw_ui()
        return msg
    if dst_e.kind == "VALUE":
        _value_migrate(s, dst_e)
        _ensure_eid(s, dst_e)
        if k is None or k >= len(dst_e.val_in):
            nid = max([v.uid for v in dst_e.val_in] + [0]) + 1
            it = dst_e.val_in.add()
            it.uid = nid
            dst_e.val_active = len(dst_e.val_in) - 1
        else:
            it = dst_e.val_in[k]
        it.eid, it.ref = _ensure_eid(s, src_e), ref
        return ""
    if dst_e.kind == "IMAGE":
        dst_e.source_eid = _ensure_eid(s, src_e)
        return ""
    return "That node has no inputs"


def _disconnect_sock(s, e, k):
    """Empty input socket `k` of node `e` (a Value text drops that line)."""
    if e.kind == "INPUT":
        ins = _node_io(s, e)[0]
        if 0 <= k < len(ins):
            _slots.disconnect(ins[k])
    elif e.kind == "VALUE":
        _value_migrate(s, e)
        if 0 <= k < len(e.val_in):
            e.val_in.remove(k)
            e.val_active = max(0, min(e.val_active, len(e.val_in) - 1))
    elif e.kind == "IMAGE":
        e.source_eid = 0


def _connect(s, src, dst):
    """Make the Value text `dst` read the input node `src`."""
    if src.kind != "INPUT" or dst.kind not in _SINK:
        return False
    dst.source_eid = _ensure_eid(s, src)
    return True


def _split_map(s, e):
    """The mapping a node follows when it is drawn and clicked as two
    halves (a hat or a button pair, real or virtual), else None."""
    m = s.mappings.get(e.mapping) if e.kind == "INPUT" and e.mapping else None
    if m is None:
        return None
    if m.source in ("BUTTON_PAIR", "HAT_X", "HAT_Y"):
        return m
    return None


def _set_map(s, e):
    """The Button Set mapping a node shows as a grid of buttons, else
    None."""
    m = s.mappings.get(e.mapping) if e.kind == "INPUT" and e.mapping else None
    return m if m is not None and m.source == "BUTTON_SET" else None


def _grid_dims(e, n):
    """(columns, rows) of a Button Set grid of `n` buttons: the chosen
    number of columns (or rows), the other follows."""
    n = max(1, n)
    lines = max(1, min(int(getattr(e, "grid_lines", 2)), n))
    if getattr(e, "grid_by", "COLUMNS") == "ROWS":
        rows = lines
        return -(-n // rows), rows
    return lines, -(-n // lines)


def _grid_cell(e, n, px, py):
    """Index (from 0) of the button under the point (px, py) of the
    node's own frame, or -1. Buttons fill the grid from the top left,
    row by row."""
    if n < 1 or not (e.x <= px <= e.x + e.w and e.y <= py <= e.y + e.h):
        return -1
    cols, rows = _grid_dims(e, n)
    c = min(cols - 1, int((px - e.x) / (e.w / cols)))
    r = min(rows - 1, int((e.y + e.h - py) / (e.h / rows)))
    k = r * cols + c
    return k if k < n else -1


def _set_cells(e, n):
    """Where the buttons of a Button Set node are, in the node's own
    frame: a list of (outline, centre, half size of the picture area, is a
    circle). The outline is a convex polygon."""
    out = []
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    lay = getattr(e, "set_layout", "GRID")

    def ring(x, y, rx, ry, steps=28):
        return [(x + rx * math.cos(2 * math.pi * j / steps),
                 y + ry * math.sin(2 * math.pi * j / steps))
                for j in range(steps)]

    if lay == "PIE":
        rx, ry = e.w * 0.5, e.h * 0.5
        top = math.pi * 0.5
        g = 0.0 if n < 2 else min(0.05, 0.2 * 2 * math.pi / n)
        for i in range(n):
            a0 = top - 2 * math.pi * i / n - g * 0.5
            a1 = top - 2 * math.pi * (i + 1) / n + g * 0.5
            steps = max(2, int(abs(a0 - a1) / (math.pi / 24)) + 1)
            pts = [(cx + rx * math.cos(a0 + (a1 - a0) * j / steps),
                    cy + ry * math.sin(a0 + (a1 - a0) * j / steps))
                   for j in range(steps + 1)]
            if n > 1:
                pts.insert(0, (cx, cy))
            mid = (a0 + a1) * 0.5
            rm = 0.62 if n > 1 else 0.0
            hs = (min(0.3, 0.62 * math.sin(math.pi / n) * 0.9)
                  if n > 1 else 0.5) * min(rx, ry)
            out.append((pts, (cx + rm * rx * math.cos(mid),
                              cy + rm * ry * math.sin(mid)), (hs, hs),
                        False))
        return out
    if lay == "BEADS":
        a = min(e.w, e.h) * 0.5
        r = min(0.35 * a, 0.9 * math.pi * a / (n + 0.9 * math.pi))
        rx, ry = max(e.w * 0.5 - r, 0.0), max(e.h * 0.5 - r, 0.0)
        for i in range(n):
            t = math.pi * 0.5 - 2 * math.pi * i / n
            x, y = cx + rx * math.cos(t), cy + ry * math.sin(t)
            out.append((ring(x, y, r, r, 24), (x, y), (r * 0.75, r * 0.75),
                        True))
        return out
    cols, rows = _grid_dims(e, n)
    cw, ch = e.w / cols, e.h / rows
    gap = min(cw, ch) * 0.06
    circle = e.shape == "CIRCLE"
    for i in range(n):
        r, c = divmod(i, cols)
        x0, x1 = e.x + c * cw + gap, e.x + (c + 1) * cw - gap
        y1 = e.y + e.h - r * ch - gap
        y0 = e.y + e.h - (r + 1) * ch + gap
        mx, my = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        hx, hy = (x1 - x0) * 0.5, (y1 - y0) * 0.5
        if circle:
            out.append((ring(mx, my, hx, hy), (mx, my),
                        (hx * 0.8, hy * 0.8), True))
        else:
            out.append(([(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
                        (mx, my), (hx, hy), False))
    return out


def _set_cell_at(e, n, px, py):
    """Index (from 0) of the Button Set button under the point (px, py) of
    the node's own frame, or -1."""
    if n < 1:
        return -1
    lay = getattr(e, "set_layout", "GRID")
    if lay == "GRID":
        return _grid_cell(e, n, px, py)
    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    if lay == "PIE":
        u = (px - cx) / max(e.w * 0.5, 1e-6)
        w = (py - cy) / max(e.h * 0.5, 1e-6)
        if u * u + w * w > 1.0:
            return -1
        if n == 1:
            return 0
        a = (math.pi * 0.5 - math.atan2(w, u)) % (2 * math.pi)
        return min(n - 1, int(a / (2 * math.pi) * n))
    best, bd = -1, None                                  # BEADS
    r = None
    for i, (_o, (x, y), (hx, _hy), _c) in enumerate(_set_cells(e, n)):
        r = hx / 0.75
        d = math.hypot(px - x, py - y)
        if d <= r and (bd is None or d < bd):
            best, bd = i, d
    return best


def _draw_set_cells(sc, e, m, reg, k, inset=0.0, segs=None):
    """The buttons of a Button Set: a picture where one is chosen, else a
    box (or circle or wedge), lit when the button is the chosen one."""
    n = len(m.bset)
    if n < 1:
        return
    on = _rt["set_on"].get((sc.name, m.name), 0)
    for i, (outline, (cx, cy), (hx, hy), _circle) in enumerate(
            _set_cells(e, n)):
        if segs is not None:                # moved, resized, reshaped
            polys, (cx, cy), (gw, gh) = _seg_geom(segs, e, i)
            outline = polys[0]
            if _seg_look(e, i)[0] == "ORIGINAL":
                bw, bh = _seg_box(segs, e, i)[2:]
                hx, hy = (hx * gw / bw if bw > 1e-9 else hx,
                          hy * gh / bh if bh > 1e-9 else hy)
            else:
                hx, hy = gw * 0.45, gh * 0.45
        lit = i + 1 == on
        fill, edge = _elem_colors(e, 1.0 if lit else 0.0)
        pts = [reg(x, y) for x, y in outline]
        img = (vis_image(e.cells[i].image)
               if i < len(e.cells) and e.cells[i].image else None)
        if img is not None:
            gpu.state.blend_set("ALPHA_PREMULT")
            r = (cx - hx, cy - hy, cx + hx, cy + hy)
            r = _fit_rect(*r, img.size[0], img.size[1])
            _image_quad(img, [reg(r[0], r[1]), reg(r[2], r[1]),
                              reg(r[2], r[3]), reg(r[0], r[3])],
                        (1.0 if lit else 0.6) * k)
            gpu.state.blend_set("ALPHA")
            if lit:
                _poly_border(pts, 1.5, (*edge, k))
        elif e.shape != "NONE":
            hub = reg(cx, cy)
            _fan([hub] + pts + [pts[0]], (*fill, k))
            _poly_border(pts, 1.5, (*edge, k))
        if img is None:
            txt = ("%g" % round(m.bset[i].value, 3) if e.show_value
                   else str(i + 1))
            px, py = reg(cx, cy)
            _text_mid(px, py, txt, (0.9, 0.9, 0.92, k))


def _hat_half(e, px, py):
    """True for the positive half at the point (px, py) of the node's own
    frame: the right half, or the top when the split is vertical."""
    if getattr(e, "split_vertical", False):
        return py >= e.y + e.h * 0.5
    return px >= e.x + e.w * 0.5


def _hatlike(m):
    """True for a mapping that reads as a hat: a hat or a button pair."""
    return m is not None and m.source in ("BUTTON_PAIR", "HAT_X", "HAT_Y")


def _pair_target(m, pos):
    """What the positive (or negative) side of a hat or button pair
    presses."""
    virt = getattr(m, "virtual", False)
    if m.source in ("HAT_X", "HAT_Y") and not virt:
        if m.index < 1:
            return None
        return ("HATP" if pos else "HATN", (m.source, m.device, m.index))
    if virt:
        return ("MAP" if pos else "MAPN", m.name)
    if pos:
        return ("BTN", (m.device, m.index)) if m.index >= 1 else None
    return ("BTN", (m.device2, m.index2)) if m.index2 >= 1 else None


def _dual_sector(e, px, py):
    """Which of the four sides of an X a point of the node's own frame
    is in: "L", "R", "T" or "B"."""
    u = (px - (e.x + e.w * 0.5)) / max(e.w * 0.5, 1e-6)
    v = (py - (e.y + e.h * 0.5)) / max(e.h * 0.5, 1e-6)
    if abs(u) >= abs(v):
        return "R" if u > 0 else "L"
    return "T" if v > 0 else "B"


def _two_hats(s, e):
    """(X mapping, Y mapping or None) when node `e` shows two hats, else
    None."""
    if getattr(e, "hat_layout", "ONE") != "TWO" or e.kind != "INPUT":
        return None
    mx = s.mappings.get(e.mapping) if e.mapping else None
    if not _hatlike(mx):
        return None
    my = s.mappings.get(e.mapping_y) if e.mapping_y else None
    return mx, (my if _hatlike(my) else None)


def _press_target(s, e, px=None, py=None):
    """What a click on node `e` presses: ("MAP", mapping) for a virtual
    mapping (("MAPN", mapping) for the negative side of a virtual hat or
    pair), ("BTN", (device, button)) for a mapping fed by a button (a real
    pair: one button per side), ("HATP"/"HATN", hat) for a real hat, else
    None. With two hats the click picks one of the four sides. (Axes are
    dragged, not pressed.) (px, py) is the click in the node's own
    frame."""
    if e.kind != "INPUT" or not e.mapping:
        return None
    m = s.mappings.get(e.mapping)
    if m is None:
        return None
    if px is not None and _segs_on(s, e):
        i = _seg_at(s, e, px, py)
        if i < 0:
            return None
        px, py = _seg_center(s, e, i)       # then as if it sat at home
    if m.source == "BUTTON_SET":
        n = len(m.bset)
        c = 0 if px is None else _set_cell_at(e, n, px, py)
        if c < 0 or c >= n:
            return None
        if getattr(m, "virtual", False):
            return ("MAP", "%s#%d" % (m.name, c + 1))
        b = m.bset[c]
        return ("BTN", (b.device, b.index)) if b.index >= 1 else None
    two = _two_hats(s, e)
    if two is not None:
        side = "R" if px is None else _dual_sector(e, px, py)
        tm = two[0] if side in "LR" else two[1]
        return None if tm is None else _pair_target(tm, side in "RT")
    virt = getattr(m, "virtual", False)
    if _hatlike(m):
        return _pair_target(m, True if px is None else _hat_half(e, px, py))
    if virt:
        if m.source == "WAVE":
            return None if m.wave_gate == "ALWAYS" else ("MAP", m.name)
        if m.source == "ANIM":
            return None if m.anim_gate == "ALWAYS" else ("MAP", m.name)
        return ("MAP", m.name)
    if m.source == "BUTTON" and m.index >= 1:
        return ("BTN", (m.device, m.index))
    return None


def _return_ok(s, e):
    """True when a middle-click on node `e` can send its input back to
    its origin: an axis or encoder, or a button or hat in Speed or
    Increment."""
    if e.kind != "INPUT" or not e.mapping:
        return False
    m = s.mappings.get(e.mapping)
    if m is None:
        return False
    if m.source == "COLOR":
        return bool(m.col_eye)
    return (m.source in ("AXIS", "ENCODER", "TRANSFORM", "NUMBER")
            or _mode_of(m) in ("RATE", "STEP"))


def _middle_return(sc, s, e):
    """Send node `e`'s input back to its origin. True if it did."""
    if not _return_ok(s, e):
        return False
    m = s.mappings.get(e.mapping)
    scope = sc.name
    done = False
    if m.source == "NUMBER":
        m.num_value = m.num_default
        return True
    if m.source == "COLOR":
        return _colorview.go_home(e, m)
    if m.source == "TRANSFORM":
        _rt["virt_pose"].pop((scope, e.mapping), None)
        carrier = _carrier(sc)
        if carrier is not None and _return_origin(sc, m, carrier, ""):
            _rt["force_dirty"] = True
            carrier.update_tag()
            return True
        return False
    if m.source in ("AXIS", "ENCODER"):
        _rt["virt_pose"].pop((scope, e.mapping), None)
        for name in (e.mapping, e.mapping_y):
            if name:
                _rt["virt_axis"][(scope, name)] = 0.0
                _rt["virt_over"].discard((scope, name))
        done = True
    if _mode_of(m) in ("RATE", "STEP") or _is_angle(m):
        carrier = _carrier(sc)
        if carrier is not None and _return_origin(sc, m, carrier, ""):
            _rt["force_dirty"] = True
            carrier.update_tag()
            done = True
    return done


def _reset_node(sc, s, e):
    """Put a node's values back to what a new one has: a Number to its
    Default, a List to its first entry, a Random to 0 and 1 to 6, a Logic /
    Comparator / Math to 0 typed inputs, a Colour to its start colour, an
    axis, encoder or 7-Axis Transform to its origin. A Value text drops
    nothing (its inputs are connections). True if something was reset."""
    if e.kind != "INPUT" or not e.mapping:
        return False
    m = s.mappings.get(e.mapping)
    if m is None:
        return False
    src = m.source
    key = (sc.name, m.name)
    if src == "LIST":
        m.lst_index = 0
    elif src == "RANDOM":
        m.rnd_value, m.rnd_min, m.rnd_max = 0, 1, 6
        _rt["rnd_hit"].discard(key)
        _rt["ctrl"].pop((key, "rnd"), None)
    elif src in ("LOGIC", "COMPARE", "MATH"):
        for it in m.nd_in:
            it.value = 0.0
    elif src == "FRAME":
        from . import frames
        frames.reset(key)
    elif src == "SMOOTH":
        from . import nodes as _nodes
        _nodes.reset_smooth(key)
    elif src == "EXTERNAL":
        return False                        # the add-on owns it
    elif src == "NUMBER":
        m.num_value = m.num_default
    elif src == "COLOR":
        _colorview.go_home(e, m)
    elif not _middle_return(sc, s, e):
        return False
    _rt["out"].pop(key, None)
    _rt["force_dirty"] = True
    return True


class JOYDRIVER_OT_vis_reset_values(Operator):
    bl_idname = "joydriver.vis_reset_values"
    bl_label = "Reset Values"
    bl_description = "Put this node's values back to their starting values"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        return (0 <= i < len(s.vis_elems)
                and s.vis_elems[i].kind == "INPUT")

    def execute(self, context):
        s = _cfg(context.scene)
        e = s.vis_elems[s.vis_active_elem]
        if not _reset_node(context.scene, s, e):
            self.report({"INFO"}, "Nothing to reset on this node")
            return {"CANCELLED"}
        vis_dirty()
        _redraw_ui()
        return {"FINISHED"}


class JOYDRIVER_OT_view_middle(Operator):
    bl_idname = "joydriver.view_middle"
    bl_label = "Controller View Middle-Click"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        r = context.region
        return _is_view(context) and r is not None and r.type == "WINDOW"

    def invoke(self, context, event):
        sc = _src(context.scene)
        s = sc.joydriver
        r = context.region
        _v["scope"] = sc.name
        i = _hit_elem(s, _tab_uid(s),
                      *_zv(r).region_to_view(event.mouse_region_x,
                                               event.mouse_region_y))
        if i < 0 or not s.vis_elems[i].middle_return:
            return {"PASS_THROUGH"}         # the view pans as usual
        if not _middle_return(sc, s, s.vis_elems[i]):
            return {"PASS_THROUGH"}
        context.area.tag_redraw()
        return {"FINISHED"}


def _axis_map(s, name):
    """The axis or encoder mapping called `name` (virtual or real), or
    None."""
    m = s.mappings.get(name) if name else None
    if m is not None and m.source in ("AXIS", "ENCODER"):
        return m
    return None


def _drag_info(s, e):
    """(mode, mapping, mapping_y) when a drag on node `e` moves a virtual
    axis, else None."""
    if e.kind != "INPUT" or not e.mapping:
        return None
    m = _axis_map(s, e.mapping)
    if m is None:
        return None
    mode = getattr(e, "drag_mode", "LINEAR")
    return mode, m, (_axis_map(s, e.mapping_y) if mode == "STICK" else None)


def _wrap_deg(a):
    while a > 180.0:
        a -= 360.0
    while a < -180.0:
        a += 360.0
    return a


def _update_live_poses(sc, s):
    """Where the icons of real axes and encoders sit for what the
    controller is doing (dragging an icon takes over from this)."""
    out = {}
    scope = sc.name
    for e in s.vis_elems:
        if e.kind != "INPUT" or not e.mapping:
            continue
        tm = _tr_map(s, e)
        if tm is not None:
            pose = _tr_pose7(e, _tr_values(scope, tm))
            if any(abs(a - b) > 1e-6 for a, b in zip(pose, _ID_POSE)):
                out[(scope, e.mapping)] = pose
            continue
        m = _axis_map(s, e.mapping)
        if m is None or getattr(m, "virtual", False):
            continue
        key = (scope, e.mapping)
        mode = getattr(e, "drag_mode", "LINEAR")
        R = max(1.0, float(getattr(e, "drag_range", 40.0)))
        RY = max(1.0, float(getattr(e, "drag_range_y", 40.0)))
        half = max(5.0, float(getattr(e, "knob_sweep", 270.0)) * 0.5)
        pose = None
        if mode == "LINEAR" and m.source == "AXIS":
            v = _state_of(sc, s, e.mapping)[0]
            ux, uy = _slide_dir(e)
            pose = (v * R * ux, v * R * uy, 0.0)
        elif mode == "STICK" and m.source == "AXIS":
            vx = _state_of(sc, s, e.mapping)[0]
            my = _axis_map(s, e.mapping_y)
            vy = _state_of(sc, s, e.mapping_y)[0] if my is not None else 0.0
            dx, dy = vx * R, vy * RY
            if getattr(e, "drag_circular", True):
                dist = math.hypot(dx / R, dy / RY)
                if dist > 1.0:
                    dx, dy = dx / dist, dy / dist
            pose = (dx, dy, 0.0)
        elif mode == "KNOB" and m.source == "AXIS":
            pose = (0.0, 0.0, -_state_of(sc, s, e.mapping)[0] * half)
        elif mode == "ENCODER" and m.source == "ENCODER":
            rot = -_rt["enc_turns"].get(key, 0) * _enc_step_deg(e)
            if getattr(e, "enc_limit", False):
                rot = max(-half, min(half, rot))
            pose = (0.0, 0.0, rot)
        if pose is not None and any(abs(x) > 1e-6 for x in pose):
            out[key] = pose
    _rt["live_pose"] = out


def _draw_eye(col, s, e, m):
    """The settings of an Eyedropper node: Hold, home, travel limits and
    locking to a picture."""
    b = col.box().column()
    b.label(text="Eyedropper", icon="EYEDROPPER")
    b.prop(m, "col_eye_hold")
    b.prop(e, "eye_hide_box")
    b.prop(e, "eye_tol")
    row = b.row(align=True)
    row.operator("joydriver.eye", text="Return Home",
                 icon="HOME").action = "HOME"
    row.operator("joydriver.eye", text="Set Home").action = "SET"
    b.prop(e, "eye_unlimited")
    if not e.eye_unlimited:
        r = b.row(align=True)
        r.prop(e, "eye_l")
        r.prop(e, "eye_r")
        r = b.row(align=True)
        r.prop(e, "eye_u")
        r.prop(e, "eye_d")
    b.prop(e, "eye_lock_pic")
    if e.eye_lock_pic:
        pic = _colorview.pic_of(s, e)
        row = b.row(align=True)
        row.operator("joydriver.eye", icon="IMAGE_DATA",
                     text=(pic.name or "Picture %d" % pic.eid) if pic
                     else "Choose Picture").action = "PIC"


def _tr_map(s, e):
    """The 7-Axis Transform mapping a node follows, else None."""
    if e.kind != "INPUT" or not e.mapping:
        return None
    m = s.mappings.get(e.mapping)
    return m if m is not None and m.source == "TRANSFORM" else None


_TR_IDX = {"SX": 0, "SY": 1, "PX": 2, "PY": 3, "HX": 4, "HY": 5, "R": 6}
_TR_COLOR = (0.15, 0.85, 1.0, 1.0)


def _tr_pose7(e, vals):
    """The pose for channel values (sx, sy, px, py, hx, hy, r)."""
    R = max(1.0, float(getattr(e, "drag_range", 40.0)))
    RY = max(1.0, float(getattr(e, "drag_range_y", 40.0)))
    return (vals[2] * R, vals[3] * RY, vals[6], vals[0], vals[1], vals[4],
            vals[5])


def _tr_locked(m, tag):
    """A locked variable of a 7-Axis Transform is never changed."""
    return bool(getattr(m, "tr_lock_" + tag.lower(), False))


def _tr_usable(ch):
    """A channel the view can set: a virtual one, or a real axis (which the
    drag takes over while the mouse is held)."""
    return bool(ch.virtual) or ch.source == "AXIS"


def _tr_hpos(e, v2d):
    """Region positions of the pose handles (cyan) of a transform node:
    scale X (right edge), scale Y (bottom edge), shear X (top edge), shear Y
    (right edge, low) and rotation (a stem beyond the left edge)."""
    m = _elem_mat(e)

    def reg(px, py):
        return tuple(v2d.view_to_region(*_xf(e, px, py, m), clip=False))

    cx, cy = e.x + e.w * 0.5, e.y + e.h * 0.5
    out = {"TSX": reg(e.x + e.w, cy), "TSY": reg(cx, e.y),
           "THX": reg(e.x + e.w * 0.25, e.y + e.h),
           "THY": reg(e.x + e.w, e.y + e.h * 0.25)}
    left, mid = reg(e.x, cy), reg(cx, cy)
    ux, uy = _unit(left[0] - mid[0], left[1] - mid[1])
    out["TROT0"] = left
    out["TROT"] = (left[0] + ux * _STEM, left[1] + uy * _STEM)
    return out


def _draw_tr_handles(s, e, v2d):
    tm = _tr_map(s, e)
    if tm is None:
        return
    h = _tr_hpos(e, v2d)
    dark = (0.1, 0.1, 0.1, 1.0)
    col = _TR_COLOR
    ok = {t: _tr_usable(_tr_chan(tm, t)) and not _tr_locked(tm, t)
          for t in _TR_IDX}
    if ok["R"]:
        (tx, ty), (rx, ry) = h["TROT0"], h["TROT"]
        _strip(_strip_pts([(tx, ty), (rx, ry)], 1.5, False), col)
        _ellipse(rx, ry, 7.0, 7.0, dark)
        _ellipse(rx, ry, 5.5, 5.5, col)
    for name, tags in (("TSX", ("SX",)), ("TSY", ("SY",))):
        if all(ok[t] for t in tags):
            x, y = h[name]
            _quad(x - 6, y - 6, x + 6, y + 6, dark)
            _quad(x - 4.5, y - 4.5, x + 4.5, y + 4.5, col)
    for name, tag in (("THX", "HX"), ("THY", "HY")):
        if ok[tag]:
            x, y = h[name]
            _fan([(x - 8, y), (x, y + 8), (x + 8, y), (x, y - 8)], dark)
            _fan([(x - 6, y), (x, y + 6), (x + 6, y), (x, y - 6)], col)


def _tr_set(d, tag, u):
    """Set channel `tag` to the value `u` (in the channel's own units)
    through its input: the axis value that gives it."""
    lo, hi, virtual, ok, flip = d["cfg"][tag]
    if not ok:
        return
    a, b = min(lo, hi), max(lo, hi)
    u = max(a, min(b, u))
    d["vals"][_TR_IDX[tag]] = u
    v = 0.0 if hi == lo else 2.0 * (u - lo) / (hi - lo) - 1.0
    v = max(-1.0, min(1.0, -v if flip else v))
    key = (d["scope"], "%s#%s" % (d["m"], tag))
    _rt["virt_axis"][key] = v
    _rt["virt_axis_exp"].pop(key, None)
    if not virtual:
        _rt["virt_over"].add(key)
        if key not in d["over"]:
            d["over"].append(key)


def _tr_begin(sc, s, e, m, mode, vx, vy):
    """State for dragging a transform node: "TPOS" moves it, the others
    pull one of its pose handles."""
    vals = [float(v) for v in _tr_values(sc.name, m)]
    cfg = {}
    for tag in _TR_IDX:
        ch = _tr_chan(m, tag)
        cfg[tag] = (ch.out_min, ch.out_max, bool(ch.virtual),
                    _tr_usable(ch) and not _tr_locked(m, tag), _flips(ch))
    lx, ly = _to_local(e, vx, vy)
    R = max(1.0, float(getattr(e, "drag_range", 40.0)))
    RY = max(1.0, float(getattr(e, "drag_range_y", 40.0)))
    cx = e.x + e.w * 0.5 + vals[2] * R
    cy = e.y + e.h * 0.5 + vals[3] * RY
    return {"tr": True, "mode": mode, "scope": sc.name, "m": m.name,
            "emap": e.mapping, "vals": vals, "v0": list(vals), "cfg": cfg,
            "over": [], "l0": (lx, ly), "pose": None,
            "a": math.degrees(math.atan2(ly - cy, lx - cx))}


def _tr_u(e, vals, lx, ly):
    """A point of the layout plane in the node's own axes: relative to
    where its centre is now, undoing the rotation."""
    R = max(1.0, float(getattr(e, "drag_range", 40.0)))
    RY = max(1.0, float(getattr(e, "drag_range_y", 40.0)))
    dx = lx - (e.x + e.w * 0.5 + vals[2] * R)
    dy = ly - (e.y + e.h * 0.5 + vals[3] * RY)
    r = math.radians(getattr(e, "rot", 0.0) + vals[6])
    c, s_ = math.cos(r), math.sin(r)
    return c * dx + s_ * dy, -s_ * dx + c * dy


def _tr_move(e, d, vx, vy):
    mode, vals = d["mode"], d["vals"]
    lx, ly = _to_local(e, vx, vy)
    R = max(1.0, float(getattr(e, "drag_range", 40.0)))
    RY = max(1.0, float(getattr(e, "drag_range_y", 40.0)))
    if mode == "TPOS":
        _tr_set(d, "PX", d["v0"][2] + (lx - d["l0"][0]) / R)
        _tr_set(d, "PY", d["v0"][3] + (ly - d["l0"][1]) / RY)
    elif mode == "TROT":
        cx = e.x + e.w * 0.5 + vals[2] * R
        cy = e.y + e.h * 0.5 + vals[3] * RY
        a = math.degrees(math.atan2(ly - cy, lx - cx))
        delta = _wrap_deg(a - d["a"])
        d["a"] = a
        d["racc"] = d.get("racc", 0.0) + delta
        _tr_set(d, "R", d["v0"][6] + d["racc"])
    else:
        ux, uy = _tr_u(e, vals, lx, ly)
        fx = -1.0 if getattr(e, "flip_x", False) else 1.0
        fy = -1.0 if getattr(e, "flip_y", False) else 1.0
        sh = math.tan(math.radians(getattr(e, "shear", 0.0)))

        def rp(rx, ry):                 # a rest point after flip and shear
            return fx * rx + sh * fy * ry, fy * ry

        sx, sy = vals[0], vals[1]
        thx = math.tan(math.radians(max(-80.0, min(80.0, vals[4]))))
        thy = math.tan(math.radians(max(-80.0, min(80.0, vals[5]))))
        if mode in ("TSX", "TSY"):
            det = 1.0 - thx * thy
            if abs(det) < 1e-6:
                return
            wx = (ux - thx * uy) / det
            wy = (-thy * ux + uy) / det
            if mode == "TSX":
                rx = rp(e.w * 0.5, 0.0)[0]
                if abs(rx) > 1e-6:
                    _tr_set(d, "SX", wx / rx)
            else:
                ry = rp(0.0, -e.h * 0.5)[1]
                if abs(ry) > 1e-6:
                    _tr_set(d, "SY", wy / ry)
        elif mode == "THX":
            rx, ry = rp(-e.w * 0.25, e.h * 0.5)
            b = sy * ry
            if abs(b) > 1e-6:
                _tr_set(d, "HX", math.degrees(math.atan((ux - sx * rx) / b)))
        elif mode == "THY":
            rx, ry = rp(e.w * 0.5, -e.h * 0.25)
            a = sx * rx
            if abs(a) > 1e-6:
                _tr_set(d, "HY", math.degrees(math.atan((uy - sy * ry) / a)))
    d["pose"] = _tr_pose7(e, vals)
    _rt["virt_pose"][(d["scope"], d["emap"])] = d["pose"]


def _tr_end(d):
    """The mouse was let go: a real axis goes back to its controller, a
    virtual one keeps the value."""
    for k in d["over"]:
        _rt["virt_over"].discard(k)
    _rt["virt_pose"].pop((d["scope"], d["emap"]), None)


def _flips(m):
    """True when a mapping's Invert turns its axis around (not for a
    trigger or an encoder)."""
    return (m is not None and m.source == "AXIS"
            and bool(getattr(m, "invert", False)) and not _is_trigger(m))


def _drag_begin(sc, e, info, vx, vy):
    """State for a drag that starts at the view point (vx, vy)."""
    mode, m, my_ = info
    scope = sc.name
    pose = _pose_of(e) or (0.0, 0.0, 0.0)
    cx, cy = e.x + e.w * 0.5 + pose[0], e.y + e.h * 0.5 + pose[1]
    return {"mode": mode, "scope": scope, "m": m.name,
            "enc": m.source == "ENCODER", "acc": 0.0,
            # the mapping flips its input, so a drag feeds it the opposite:
            # the output (and the lit side) then follow the icon
            "inv": _flips(m), "inv_y": _flips(my_),
            "over": [k for k, mm in (((scope, m.name), m),
                                     ((scope, my_.name) if my_ else None,
                                      my_))
                     if mm is not None and mm.source == "AXIS"
                     and not getattr(mm, "virtual", False)],
            "my": my_.name if my_ else "",
            "ret": bool(getattr(e, "drag_return", True)),
            "emap": e.mapping, "start": (vx, vy), "pose": pose, "c": (cx, cy),
            "a": math.degrees(math.atan2(vy - cy, vx - cx)),
            "omega": 0.0, "t": time.perf_counter()}


def _enc_step_deg(e):
    """Degrees of turning that make one tick."""
    if getattr(e, "enc_per_rev", False):
        return 360.0 / max(2, int(getattr(e, "enc_ticks_rev", 24)))
    return max(1.0, float(getattr(e, "enc_tick_deg", 15.0)))


def _slide_dir(e):
    """The unit direction a Linear slider moves in: along its own axis,
    turned with the node (horizontal unless Vertical is set)."""
    r = math.radians(getattr(e, "rot", 0.0))
    c, sn = math.cos(r), math.sin(r)
    return (-sn, c) if getattr(e, "drag_vertical", False) else (c, sn)


def _drag_move(e, d, vx, vy):
    """Move the dragged icon to the pointer at (vx, vy) and set the axis
    values."""
    if d.get("tr"):
        _tr_move(e, d, vx, vy)
        return
    mode, scope = d["mode"], d["scope"]
    pose0 = d["pose"]
    R = max(1.0, float(getattr(e, "drag_range", 40.0)))
    RY = max(1.0, float(getattr(e, "drag_range_y", 40.0)))
    now = time.perf_counter()
    mkey = (scope, d["m"])
    ykey = (scope, d["my"]) if d["my"] else None
    _rt["virt_over"].update(d["over"])      # a real axis follows the drag
    if mode in ("LINEAR", "STICK"):
        dx = pose0[0] + (vx - d["start"][0])
        dy = pose0[1] + (vy - d["start"][1])
        slide = 0.0
        if mode == "LINEAR":
            ux, uy = _slide_dir(e)
            slide = max(-R, min(R, dx * ux + dy * uy))   # along its axis
            dx, dy = slide * ux, slide * uy
        elif getattr(e, "drag_circular", True):
            dist = math.hypot(dx / R, dy / RY)          # an ellipse
            if dist > 1.0:
                dx, dy = dx / dist, dy / dist
        else:
            dx, dy = max(-R, min(R, dx)), max(-RY, min(RY, dy))
        _rt["virt_pose"][(scope, e.mapping)] = (dx, dy, 0.0)
        val = slide / R if mode == "LINEAR" else dx / R
        _rt["virt_axis"][mkey] = -val if d["inv"] else val
        if ykey is not None:
            _rt["virt_axis"][ykey] = -dy / RY if d["inv_y"] else dy / RY
    else:
        a = math.degrees(math.atan2(vy - d["c"][1], vx - d["c"][0]))
        delta = _wrap_deg(a - d["a"])
        d["a"] = a
        rot = _rt["virt_pose"].get((scope, e.mapping), pose0)[2]
        if mode == "KNOB":
            half = max(5.0, float(getattr(e, "knob_sweep", 270.0)) * 0.5)
            rot = max(-half, min(half, rot + delta))
            val = -rot / half                           # clockwise = positive
            _rt["virt_axis"][mkey] = -val if d["inv"] else val
        elif d["enc"]:                  # an Encoder mapping: count ticks
            step = _enc_step_deg(e)
            if getattr(e, "enc_limit", False):      # stop at the sweep end
                half = max(5.0, float(getattr(e, "knob_sweep", 270.0)) * 0.5)
                delta = max(-half, min(half, rot + delta)) - rot
            d["acc"] += delta
            n = int(math.copysign(abs(d["acc"]) / step + 1e-6, d["acc"]))
            d["acc"] -= n * step
            if n:                       # clockwise is positive
                _rt["enc_ticks"][mkey] = _rt["enc_ticks"].get(mkey, 0) - n
            rot += delta
        else:                           # an Axis mapping: speed, 360 deg/s
            dt = max(0.004, now - d["t"])
            d["omega"] = 0.5 * d["omega"] + 0.5 * (delta / dt)
            rot += delta
            val = max(-1.0, min(1.0, -d["omega"] / 360.0))
            _rt["virt_axis"][mkey] = -val if d["inv"] else val
            _rt["virt_axis_exp"][mkey] = now + 0.15
        d["t"] = now
        _rt["virt_pose"][(scope, e.mapping)] = (0.0, 0.0, rot)


def _drag_end(d):
    """The mouse was let go: spring back if the node is set to."""
    if d.get("tr"):
        _tr_end(d)
        return
    scope = d["scope"]
    mkey = (scope, d["m"])
    ykey = (scope, d["my"]) if d["my"] else None
    if d["ret"] or d["mode"] == "ENCODER":
        for k in d["over"]:                 # the controller takes over again
            _rt["virt_over"].discard(k)
    if d["mode"] == "ENCODER":
        _rt["virt_axis"][mkey] = 0.0
        _rt["virt_axis_exp"].pop(mkey, None)
        if d["ret"]:                    # the icon springs back, no ticks
            _rt["virt_pose"].pop((scope, d["emap"]), None)
    elif d["ret"]:
        _rt["virt_pose"].pop((scope, d["emap"]), None)
        for k in (mkey, ykey):
            if k is not None:
                _rt["virt_axis"][k] = 0.0


def _press_set(sc, tgt, on):
    """Start (on) or end a click-press. Counted, so two clicks on the same
    thing can overlap."""
    kind, key = tgt
    tbl = (_rt["virt_btn"] if kind == "BTN" else
           _rt["virt_hat_p"] if kind == "HATP" else
           _rt["virt_hat_n"] if kind == "HATN" else
           _rt["virt_neg"] if kind == "MAPN" else _rt["virt_map"])
    k = key if kind in ("BTN", "HATP", "HATN") else (sc.name, key)
    n = tbl.get(k, 0) + (1 if on else -1)
    if n > 0:
        tbl[k] = n
    else:
        tbl.pop(k, None)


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
            v2d = _zv(r)
            scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                        - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
            side, k = self._sock
            msg = ""
            j = _hit_elem(s, uid, *v2d.region_to_view(mx, my),
                          tol=8.0 / scale)
            if j == self._idx or (j >= 0 and _elem_locked(s, s.vis_elems[j])):
                j = -1
            if side == "OUT":                      # from an output socket
                outs = _node_io(s, e)[1]
                ref = outs[k][1] if 0 <= k < len(outs) else ""
                ti, _sd, tk = _sock_at(s, uid, v2d, mx, my, side="IN",
                                       skip=self._idx)
                if ti < 0 and j >= 0:              # the body: nearest input
                    ins = _node_io(s, s.vis_elems[j])[0]
                    if ins:
                        ti = j
                        tk = (None if s.vis_elems[j].kind == "VALUE" else
                              min(range(len(ins)), key=lambda q: abs(
                                  _sock_pos(s.vis_elems[j], "IN", q,
                                            len(ins), v2d)[1] - my)))
                if ti >= 0:
                    msg = _connect_to(s, e, ref, s.vis_elems[ti], tk)
            else:                                  # from an input socket
                oi, _sd, ok = _sock_at(s, uid, v2d, mx, my, side="OUT",
                                       skip=self._idx)
                if oi < 0 and j >= 0:
                    outs = _node_io(s, s.vis_elems[j])[1]
                    if outs:
                        oi = j
                        ok = min(range(len(outs)), key=lambda q: abs(
                            _sock_pos(s.vis_elems[j], "OUT", q, len(outs),
                                      v2d)[1] - my))
                if oi >= 0:
                    src = s.vis_elems[oi]
                    outs = _node_io(s, src)[1]
                    msg = _connect_to(s, src, outs[ok][1], e, k)
                elif j < 0 and not _elem_locked(s, e):
                    _disconnect_sock(s, e, k)      # dropped in the air
            if msg:
                self.report({"WARNING"}, msg)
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
        if _place["what"]:
            msg = _place_element(s, _place["what"], _place["idx"],
                                 tuple(_zv(region).region_to_view(mx, my)))
            if msg:
                self.report({"WARNING"}, msg)
            _place.update(what="", idx=-1, label="")
            vis_dirty()
            context.area.tag_redraw()
            return {"FINISHED"}
        what, n = _hit_ui(region.width, region.height, s, mx, my)
        if what == "LOCK":
            msg = _toggle_bank_lock(s)
            if msg:
                self.report({"WARNING"}, msg)
            _redraw_ui()
            context.area.tag_redraw()
            return {"FINISHED"}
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
        v2d = _zv(region)
        uid = _tab_uid(s)
        sel = s.vis_active_elem
        locked = _tab_locked(s)
        self._mode = ""
        scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                    - v2d.view_to_region(0.0, 0.0, clip=False)[0]) or 1.0
        if not self._mode and not locked:
            i, sd, k = _sock_at(s, uid, v2d, mx, my, reach=_HIT + 5)
            if i >= 0:                        # a socket of a node
                x = s.vis_elems[i]
                items = _node_io(s, x)[0 if sd == "IN" else 1]
                px, py = _sock_pos(x, sd, k, len(items), v2d)
                self._mode = "LINK"
                self._idx = i
                self._sock = (sd, k)
                self._from_out = sd == "OUT"
                _link.update(on=True, a=(px, py), b=(mx, my),
                             out=self._from_out)
        if self._mode:                     # a socket: drag a wire
            context.window_manager.modal_handler_add(self)
            context.area.tag_redraw()
            return {"RUNNING_MODAL"}
        if (0 <= sel < len(s.vis_elems) and s.vis_elems[sel].tab == uid
                and s.vis_elems[sel].visible
                and _tr_map(s, s.vis_elems[sel]) is not None):
            e = s.vis_elems[sel]
            tm = _tr_map(s, e)
            hs = _tr_hpos(e, v2d)
            for name, tag in (("TROT", "R"), ("TSX", "SX"), ("TSY", "SY"),
                              ("THX", "HX"), ("THY", "HY")):
                rx, ry = hs[name]
                if (abs(mx - rx) > _HIT + 2 or abs(my - ry) > _HIT + 2
                        or not _tr_usable(_tr_chan(tm, tag))
                        or _tr_locked(tm, tag)):
                    continue
                self._mode = "DRAG"
                self._idx = sel
                _v["scope"] = sc.name
                self._drag = _tr_begin(sc, s, e, tm, name,
                                       *v2d.region_to_view(mx, my))
                context.window_manager.modal_handler_add(self)
                context.area.tag_redraw()
                return {"RUNNING_MODAL"}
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
                and s.vis_elems[sel].kind in _SINK
                and not _elem_locked(s, s.vis_elems[sel])):
            for k, (hx, hy) in enumerate(_wire_ctrl(s, s.vis_elems[sel],
                                                    v2d)):
                if abs(mx - hx) <= _HIT and abs(my - hy) <= _HIT:
                    self._mode = "WH"
                    self._idx = sel
                    self._widx = k
                    break
        if not self._mode:
            i = _hit_elem(s, uid, *v2d.region_to_view(mx, my),
                          tol=8.0 / scale)
            if i < 0:
                s.vis_active_elem = -1
                context.area.tag_redraw()
                return {"PASS_THROUGH"}
            s.vis_active_elem = i
            px, py = _xf_inv(s.vis_elems[i], *v2d.region_to_view(mx, my))
            if (event.ctrl and not locked
                    and not _elem_locked(s, s.vis_elems[i])
                    and s.vis_elems[i].kind == "INPUT"
                    and _segs_on(s, s.vis_elems[i])):
                sg = _seg_at(s, s.vis_elems[i], px, py)
                if sg >= 0:         # Ctrl+drag moves a segment, with Shift
                    ei = s.vis_elems[i]         # it resizes it
                    self._mode = "SEGSIZE" if event.shift else "SEG"
                    self._idx = i
                    self._seg = sg
                    ei.seg_active = sg
                    self._seg_orig = _seg_off(ei, sg)
                    self._seg_look0 = _seg_look(ei, sg)
            wm_ = _widgets.widget_map(s, s.vis_elems[i])
            if wm_ is not None and (locked or event.alt
                                    or _elem_locked(s, s.vis_elems[i])):
                return _widgets.begin(self, context, event, sc, s, i, wm_,
                                      px, py)
            tm = (None if self._mode in ("SEG", "SEGSIZE")
                  else _tr_map(s, s.vis_elems[i]))
            if tm is not None and (locked or event.alt
                                   or _elem_locked(s, s.vis_elems[i])):
                self._mode = "DRAG"
                self._idx = i
                _v["scope"] = sc.name
                self._drag = _tr_begin(sc, s, s.vis_elems[i], tm, "TPOS",
                                       *v2d.region_to_view(mx, my))
                context.window_manager.modal_handler_add(self)
                context.area.tag_redraw()
                return {"RUNNING_MODAL"}
            dinfo = (None if self._mode in ("SEG", "SEGSIZE")
                     else _drag_info(s, s.vis_elems[i]))
            if dinfo is not None and (locked or event.alt
                                      or _elem_locked(s, s.vis_elems[i])):
                self._mode = "DRAG"
                self._idx = i
                _v["scope"] = sc.name
                self._drag = _drag_begin(
                    sc, s.vis_elems[i], dinfo,
                    *v2d.region_to_view(mx, my))
                context.window_manager.modal_handler_add(self)
                context.area.tag_redraw()
                return {"RUNNING_MODAL"}
            tgt = (None if self._mode in ("SEG", "SEGSIZE")
                   else _press_target(s, s.vis_elems[i], px, py))
            if tgt is not None and (locked or event.alt
                                    or _elem_locked(s, s.vis_elems[i])):
                # a locked layout (or Alt+click) works as the controller:
                # the click holds the button down until the mouse is let go
                self._mode = "PRESS"
                self._idx = i
                self._press = (sc, tgt)
                _press_set(sc, tgt, True)
                context.window_manager.modal_handler_add(self)
                context.area.tag_redraw()
                return {"RUNNING_MODAL"}
            if locked or _elem_locked(s, s.vis_elems[i]):   # select only
                context.area.tag_redraw()
                return {"FINISHED"}
            if self._mode not in ("SEG", "SEGSIZE"):
                self._mode = "MOVE"
            self._idx = i
        e = s.vis_elems[self._idx]
        self._start = tuple(v2d.region_to_view(mx, my))
        self._start_e = _xf_inv(e, *self._start)
        if e.kind == "LINE" and self._mode == "MOVE":
            _anc_bake(e)                    # moving the line lets go
        self._orig_anc = (e.anc_a, e.anc_a_pt, e.anc_b, e.anc_b_pt)
        self._orig = (e.x, e.y, e.w, e.h, e.x2, e.y2, e.bend)
        self._orig_t = (e.rot, e.shear)
        self._start_l = _to_local(e, *self._start)
        self._orig_d = [(i, o.x, o.y, o.x2, o.y2)
                        for i, o in ((i, s.vis_elems[i])
                                     for i in _descendants(s, e))]
        self._orig_h = [(h.u, h.v) for h in e.handles]
        self._orig_w = [(h.u, h.v) for h in e.wire_handles]
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {"RUNNING_MODAL"}

    def _unpress(self):
        p = getattr(self, "_press", None)
        if p is not None:
            self._press = None
            _press_set(p[0], p[1], False)

    def cancel(self, context):
        _widgets.edit["on"] = False
        _colorview.hexedit["on"] = False
        self._unpress()
        d = getattr(self, "_drag", None)
        if d is not None:
            self._drag = None
            _drag_end(d)

    def modal(self, context, event):
        if self._mode in ("NUMDRAG", "NUMEDIT", "COLDRAG", "COLEDIT",
                          "EYEDRAG"):
            return _widgets.num_modal(self, context, event)
        if self._mode == "DRAG":
            d = getattr(self, "_drag", None)
            s = _cfg(context.scene)
            ended = (event.type in {"ESC", "RIGHTMOUSE"}
                     or (event.type == "LEFTMOUSE"
                         and event.value == "RELEASE"))
            if d is None or self._idx >= len(s.vis_elems):
                self._drag = None
                if d is not None:
                    _drag_end(d)
                return {"CANCELLED"}
            e = s.vis_elems[self._idx]
            if event.type == "MOUSEMOVE":
                r = context.region
                _drag_move(e, d, *_zv(r).region_to_view(
                    event.mouse_region_x, event.mouse_region_y))
                context.area.tag_redraw()
            elif ended:
                self._drag = None
                _drag_end(d)
                context.area.tag_redraw()
                return {"FINISHED"}
            return {"RUNNING_MODAL"}
        if self._mode == "PRESS":
            if event.type in {"LEFTMOUSE", "ESC", "RIGHTMOUSE"} and (
                    event.type != "LEFTMOUSE" or event.value == "RELEASE"):
                self._unpress()
                if context.area is not None:
                    context.area.tag_redraw()
                return {"FINISHED"}
            return {"RUNNING_MODAL"}
        s = _cfg(context.scene)
        if self._idx >= len(s.vis_elems):
            return {"CANCELLED"}
        e = s.vis_elems[self._idx]
        if self._mode == "LINK":
            return self._link_modal(context, event, s, e)
        if event.type in {"ESC", "RIGHTMOUSE"}:
            if self._mode in ("SEG", "SEGSIZE"):
                _seg_set_off(e, self._seg, *self._seg_orig)
                if len(e.seg_data) > self._seg:
                    d_ = e.seg_data[self._seg]
                    d_.shape, d_.w, d_.h = self._seg_look0
            e.x, e.y, e.w, e.h, e.x2, e.y2, e.bend = self._orig
            e.anc_a, e.anc_a_pt, e.anc_b, e.anc_b_pt = self._orig_anc
            _anc_hint["pts"] = []
            e.rot, e.shear = self._orig_t
            for i, ox_, oy_, ox2_, oy2_ in self._orig_d:
                if i < len(s.vis_elems):
                    o = s.vis_elems[i]
                    o.x, o.y, o.x2, o.y2 = ox_, oy_, ox2_, oy2_
            for pts, saved in ((e.handles, self._orig_h),
                               (e.wire_handles, self._orig_w)):
                for h, (hu, hv) in zip(pts, saved):
                    h.u, h.v = hu, hv
            context.area.tag_redraw()
            return {"CANCELLED"}
        if event.type == "LEFTMOUSE" and event.value == "RELEASE":
            _anc_hint["pts"] = []
            return {"FINISHED"}
        if event.type == "MOUSEMOVE":
            r = context.region
            vx, vy = _zv(r).region_to_view(event.mouse_region_x,
                                             event.mouse_region_y)
            step = 0.0 if event.alt else s.vis_snap
            ox, oy, ow, oh, ox2, oy2, obend = self._orig
            wx, wy = vx, vy                     # the pointer in the view
            if self._mode != "RESIZE":          # the layout plane
                vx, vy = _to_local(e, wx, wy)
            dx, dy = vx - self._start_l[0], vy - self._start_l[1]
            if self._mode == "MOVE":
                e.x, e.y = _snap(ox + dx, step), _snap(oy + dy, step)
                if e.kind == "LINE":
                    e.x2, e.y2 = ox2 + (e.x - ox), oy2 + (e.y - oy)
                for i, ox_, oy_, ox2_, oy2_ in self._orig_d:
                    if i < len(s.vis_elems):        # the children follow
                        o = s.vis_elems[i]
                        o.x, o.y = ox_ + (e.x - ox), oy_ + (e.y - oy)
                        o.x2, o.y2 = ox2_ + (e.x - ox), oy2_ + (e.y - oy)
            elif self._mode == "SEG":
                lx, ly = _xf_inv(e, wx, wy)
                _seg_set_off(
                    e, self._seg,
                    _snap(self._seg_orig[0] + lx - self._start_e[0], step),
                    _snap(self._seg_orig[1] + ly - self._start_e[1], step))
            elif self._mode == "SEGSIZE":
                lx, ly = _xf_inv(e, wx, wy)
                _g, (ccx, ccy), (gw, gh) = _seg_geom(s, e, self._seg)
                if not hasattr(self, "_size0"):
                    self._size0 = (gw, gh, ccx, ccy)
                w0, h0, c0x, c0y = self._size0
                sgx = 1.0 if self._start_e[0] >= c0x else -1.0
                sgy = 1.0 if self._start_e[1] >= c0y else -1.0
                _seg_set_size(
                    e, self._seg,
                    max(4.0, _snap(w0 + 2 * sgx * (lx - self._start_e[0]),
                                   step)),
                    max(4.0, _snap(h0 + 2 * sgy * (ly - self._start_e[1]),
                                   step)))
            elif self._mode in ("H_START", "H_END"):
                end = "a" if self._mode == "H_START" else "b"
                reach = 10.0 / (abs(_zv(context.region).view_to_region(
                    1.0, 0.0, clip=False)[0] - _zv(context.region)
                    .view_to_region(0.0, 0.0, clip=False)[0]) or 1.0)
                hit = (None if e.parent_eid
                       else _anc_snap(s, e, wx, wy, reach))
                _anc_hint["pts"] = [] if hit is None else [(hit[2], hit[3])]
                if hit is not None:
                    setattr(e, "anc_" + end, hit[0])
                    setattr(e, "anc_%s_pt" % end, hit[1])
                    px, py = _to_local(e, hit[2], hit[3])
                else:
                    setattr(e, "anc_" + end, 0)
                    px, py = _snap(vx, step), _snap(vy, step)
                if end == "a":
                    e.x, e.y = px, py
                else:
                    e.x2, e.y2 = px, py
            elif self._mode.startswith("H_H"):
                k = int(self._mode[3:])
                if k < len(e.handles):
                    e.handles[k].u, e.handles[k].v = _uv_of(
                        *_ends(e),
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
                _resize_corner(e, self._corner, wx, wy, step, event.shift,
                               self._anchor)
            if event.type == "MOUSEMOVE":       # an Eyedropper reads again
                _colorview.request_for(s, [e] + [
                    s.vis_elems[o[0]] for o in self._orig_d
                    if o[0] < len(s.vis_elems)])
            context.area.tag_redraw()
        return {"RUNNING_MODAL"}


class JOYDRIVER_OT_view_hover(Operator):
    """Follows the mouse over the controller view so the connection dots can
    appear on the node it is over. It never takes the event."""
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
            i = _hover_for(s, _zv(context.region), event.mouse_region_x,
                           event.mouse_region_y)
            if i != _hover["idx"]:
                _hover["idx"] = i
                context.area.tag_redraw()
            uid = _tab_uid(s)
            j = -1
            if _colorview.eyes_of(s, uid):      # its buttons show on hover
                j = _hit_elem(s, uid, *_zv(context.region).region_to_view(
                    event.mouse_region_x, event.mouse_region_y))
            if j != _over["idx"]:
                _over["idx"] = j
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
        if _place["what"]:
            _place.update(what="", idx=-1, label="")
            context.area.tag_redraw()
            return {"FINISHED"}
        what, n = _hit_ui(r.width, r.height, s, event.mouse_region_x,
                          event.mouse_region_y)
        if what == "LOCK":
            return {"FINISHED"}
        if what == "TAB":
            bpy.ops.joydriver.tab_edit("INVOKE_DEFAULT", index=n)
            return {"FINISHED"}
        if what == "BANK":
            bpy.ops.joydriver.bank_edit("INVOKE_DEFAULT", bank=n)
            return {"FINISHED"}
        i = _hit_elem(s, _tab_uid(s),
                      *_zv(r).region_to_view(event.mouse_region_x,
                                               event.mouse_region_y))
        if i >= 0:
            s.vis_active_elem = i
            bpy.ops.wm.call_menu(name=JOYDRIVER_MT_view_elem.bl_idname)
            return {"FINISHED"}
        _v["rmb_pos"] = tuple(_zv(r).region_to_view(
            event.mouse_region_x, event.mouse_region_y))
        bpy.ops.wm.call_menu(name=JOYDRIVER_MT_view_canvas.bl_idname)
        return {"FINISHED"}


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


def _draw_sock_opts(col, e):
    """Whether the sockets and their names show on this node all the time
    (they always show when connected, and while a wire is dragged)."""
    row = col.row(align=True)
    row.prop(e, "sock_show", toggle=True, icon="DOT")
    row.prop(e, "sock_labels", toggle=True, icon="FONT_DATA")
    row.prop(e, "sock_values", toggle=True, icon="LINENUMBERS_ON")
    if e.kind == "INPUT" and e.mapping:
        mm = _cfg(bpy.context.scene).mappings.get(e.mapping)
        if mm is not None and mm.source == "MATH" and mm.nd_expr_on:
            col.prop(e, "show_expr")


class JOYDRIVER_UL_velems(UIList):
    """The nodes of the active tab, the one in front at the top. The
    filter hides images, text and drawings (lines, arrows, boxes)."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False)
        col = row.row(align=True)
        col.scale_x = 0.55
        col.label(text="0" if not item.bank else str(item.bank))
        row.label(text=item.mapping if item.kind == "INPUT"
                  or (item.kind == "IMAGE" and item.mapping)
                  else item.kind.title())
        row.prop(item, "visible", text="", emboss=False,
                 icon="HIDE_OFF" if item.visible else "HIDE_ON")

    @_guarded("the node list", ([], []))
    def filter_items(self, context, data, propname):
        uid = _tab_uid(data)
        shown = {"images": data.vis_flt_images, "text": data.vis_flt_text,
                 "drawings": data.vis_flt_drawings}
        elems = getattr(data, propname)
        flags = []
        for e in elems:
            ok = (e.tab == uid and shown.get(_KIND_GROUP.get(e.kind), True)
                  and (data.vis_flt_banks or _elem_visible(data, e)))
            if ok and data.vis_flt_virtual:
                vm = (data.mappings.get(e.mapping)
                      if e.kind == "INPUT" and e.mapping else None)
                ok = vm is not None and (bool(getattr(vm, "virtual", False))
                                         or vm.source == "TRANSFORM")
            flags.append(self.bitflag_filter_item if ok else 0)
        n = len(elems)
        return flags, [n - 1 - i for i in range(n)]     # newest in front, on top


class JOYDRIVER_UL_vlayers(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        name = item.image.replace("\\", "/").rsplit("/", 1)[-1] or "(none)"
        row.label(text=name, icon="IMAGE_DATA")
        row.label(text=_show_name(item))


def _show_name(layer):
    try:
        return layer.bl_rna.properties["show"].enum_items[layer.show].name
    except (KeyError, AttributeError, IndexError):
        return str(layer.show).title()


class JOYDRIVER_OT_vis_layer_show(Operator):
    bl_idname = "joydriver.vis_layer_show"
    bl_label = "Show When"
    bl_options = {"REGISTER", "UNDO"}

    value: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        if not 0 <= i < len(s.vis_elems):
            return {"CANCELLED"}
        e = s.vis_elems[i]
        if not 0 <= e.active_layer < len(e.layers) or _elem_locked(s, e):
            return {"CANCELLED"}
        try:
            e.layers[e.active_layer].show = self.value
        except TypeError:
            return {"CANCELLED"}
        return {"FINISHED"}


class JOYDRIVER_OT_vis_set_parent(Operator):
    bl_idname = "joydriver.vis_set_parent"
    bl_label = "Set Parent"
    bl_description = ("Make the active node follow another one: when the "
                      "parent moves, scales, shears or turns, it comes along")
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(default=-1, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        i = s.vis_active_elem
        if not 0 <= i < len(s.vis_elems):
            return {"CANCELLED"}
        e = s.vis_elems[i]
        if _elem_locked(s, e):
            return {"CANCELLED"}
        if self.index < 0:
            e.parent_eid = 0
            vis_dirty()
            return {"FINISHED"}
        if not self.index < len(s.vis_elems) or self.index == i:
            return {"CANCELLED"}
        if self.index in _descendants(s, e):
            return {"CANCELLED"}                # not under its own child
        e.parent_eid = _ensure_eid(s, s.vis_elems[self.index])
        vis_dirty()
        return {"FINISHED"}


class JOYDRIVER_MT_vis_parent(Menu):
    bl_label = "Parent"

    def draw(self, context):
        s = _cfg(context.scene)
        layout = self.layout
        i = s.vis_active_elem
        if not 0 <= i < len(s.vis_elems):
            return
        e = s.vis_elems[i]
        layout.operator("joydriver.vis_set_parent", text="None",
                        icon="CHECKMARK" if not e.parent_eid else "BLANK1"
                        ).index = -1
        kids = set(_descendants(s, e))
        uid = _tab_uid(s)
        for k, x in enumerate(s.vis_elems):
            if x.tab != uid or k in kids or k == i:
                continue
            op = layout.operator(
                "joydriver.vis_set_parent", text=x.name or x.kind.title(),
                icon="CHECKMARK" if x.eid and x.eid == e.parent_eid
                else "BLANK1")
            op.index = k


def _draw_parent(col, s, e):
    p = _parent_of(e)
    row = col.row(align=True)
    row.menu("JOYDRIVER_MT_vis_parent",
             text=("Parent: " + (p.name or p.kind.title())) if p is not None
             else "Parent: None", icon="LINKED")


class JOYDRIVER_MT_vis_show(Menu):
    bl_label = "Show When"

    def draw(self, context):
        s = _cfg(context.scene)
        e = s.vis_elems[s.vis_active_elem]
        cur = e.layers[e.active_layer].show
        names = {it[0]: it[1] for it in _VIS_SHOW}
        for ident in _show_choices(s, e):
            op = self.layout.operator(
                "joydriver.vis_layer_show", text=names[ident],
                icon="CHECKMARK" if ident == cur else "BLANK1")
            op.value = ident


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
        box.label(text="Selected bank: Bank 0")
        box.prop(s, "bank_all_label", placeholder="Bank 0")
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

    @classmethod
    def poll(cls, context):
        return _is_view(context) and _advanced()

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
    """Position, size, rotation, shear and flips of a node, in a
    section that folds away."""
    header, body = col.panel("joydriver_vis_transform", default_closed=False)
    header.label(text="Transform")
    if body is None:
        return
    body.prop(e, "x")
    body.prop(e, "y")
    body.prop(e, "w")
    body.prop(e, "h")
    body.prop(e, "rot")
    if e.kind not in _TEXTY:
        body.prop(e, "shear")
        row = body.row(align=True)
        row.prop(e, "flip_x", toggle=True, icon="MOD_MIRROR")
        row.prop(e, "flip_y", toggle=True, icon="MOD_MIRROR")


class JOYDRIVER_PT_vis_elems(_ViewPanel, Panel):
    bl_label = "Nodes"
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
        row.prop(s, "vis_flt_virtual", text="", toggle=True, icon="KEYINGSET")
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
            layout.label(text="Select a node (click it in the view)")
            return
        e = s.vis_elems[i]
        if not locked and _bank_locked(s, e.bank):
            locked = True
            layout.label(text="The bank of this node is locked",
                         icon="LOCKED")
        col = layout.column()
        col.enabled = not locked
        col.prop(e, "visible", icon="HIDE_OFF" if e.visible else "HIDE_ON")
        adv = _advanced()
        if adv:
            col.prop(e, "bank_pick")
            _draw_parent(col, s, e)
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
            _draw_transform(col, e)
            return
        if e.kind == "VALUE":
            src = _src_elem(s, e)
            col.prop(e, "text", text="Format")
            col.label(text="{} is replaced by the number", icon="INFO")
            if len(e.val_in):
                col.label(text="Inputs (one line each, top first):",
                          icon="LINKED")
                row = col.row()
                row.template_list("JOYDRIVER_UL_vinputs", "", e, "val_in", e,
                                  "val_active", rows=3)
                bc = row.column(align=True)
                for act, ic in (("UP", "TRIA_UP"), ("DOWN", "TRIA_DOWN"),
                                ("REMOVE", "X")):
                    bc.operator("joydriver.vis_val_input", text="",
                                icon=ic).action = act
                col.label(text="Drag another input node's dot to the "
                               "spare dot to add a line", icon="INFO")
            elif src is not None:
                row = col.row(align=True)
                row.label(text="Connected to: " + (src.name or src.mapping),
                          icon="LINKED")
                row.operator("joydriver.vis_unlink", text="", icon="X")
            else:
                col.label(text="Drag from the dot of an input node "
                               "to this text's dot", icon="UNLINKED")
                col.prop_search(e, "mapping", s, "mappings", text="Driver Mapping")
            col.prop(e, "value_digits")
            col.prop(e, "fit_text")
            r_ = col.row()
            r_.active = not e.fit_text
            r_.prop(e, "font_size")
            col.prop(e, "align")
            col.prop(e, "text_color")
            _draw_text_box_style(col, e)
            if adv:
                _draw_sock_opts(col, e)
            col.prop(e, "wire_color")
            col.prop(e, "wire_thickness")
            col.prop(e, "use_wire_active")
            r_ = col.row()
            r_.active = e.use_wire_active
            r_.prop(e, "wire_active_color")
            col.prop(e, "wire_count")
            if adv:
                _draw_sock_opts(col, e)
            col.separator()
            _draw_transform(col, e)
            return
        if e.kind == "TEXT":
            col.prop(e, "text")
            col.prop(e, "fit_text")
            r_ = col.row()
            r_.active = not e.fit_text
            r_.prop(e, "font_size")
            col.prop(e, "align")
            col.prop(e, "text_color")
            _draw_text_box_style(col, e)
            col.separator()
            _draw_transform(col, e)
            return
        def common():
            """Label, Show Value and Shape: the same lines for every kind
            of input node, right below its input."""
            row = col.row(align=True)
            row.prop(e, "name")
            row.prop(e, "show_label", text="", icon="HIDE_OFF")
            row.prop(e, "fit_text", text="", icon="FULLSCREEN_ENTER")
            wm_ = _widgets.widget_map(s, e)
            if wm_ is not None and wm_.source == "COLOR":
                col.prop(e, "col_view")
                col.prop(wm_, "col_model", expand=True)    # the mapping's own
                col.prop(wm_, "col_eye")
                if wm_.col_eye:
                    _draw_eye(col, s, e, wm_)
            elif wm_ is not None and wm_.source == "NUMBER":
                row = col.row()
                row.enabled = not wm_.num_int      # an Integer has none
                row.prop(e, "value_digits")
            else:
                col.prop(e, "show_value")
                if e.show_value:
                    col.prop(e, "value_digits")
            if not adv:
                pass                    # simple mode: no Shape dropdown
            elif any(vis_image(ly.image) is not None
                     for ly in e.layers if ly.image):
                row = col.row()
                row.enabled = False
                row.prop(e, "shape")
            else:
                col.prop(e, "shape")

        if e.kind == "INPUT":
            vax = _axis_map(s, e.mapping) is not None   # a draggable axis

            def axis_row(label, field, rng):
                row = col.row(align=True)
                row.use_property_split = False
                row.label(text=label)
                row.prop_search(e, field, s, "mappings", text="")
                if rng:
                    row.prop(e, rng)

            if vax:
                col.prop(e, "drag_mode")
                mode = e.drag_mode
                if mode == "STICK":
                    axis_row("X Axis", "mapping", "drag_range")
                    axis_row("Y Axis", "mapping_y", "drag_range_y")
                else:
                    axis_row("Axis", "mapping",
                             "drag_range" if mode == "LINEAR" else "")
                common()
                if mode == "STICK":
                    col.prop(e, "drag_circular")
                elif mode == "LINEAR":
                    col.prop(e, "drag_vertical")
                elif mode == "KNOB":
                    col.prop(e, "knob_sweep")
                else:
                    col.prop(e, "enc_limit")
                    if e.enc_limit:
                        col.prop(e, "knob_sweep")
                    col.prop(e, "enc_per_rev")
                    col.prop(e, "enc_ticks_rev" if e.enc_per_rev
                             else "enc_tick_deg")
                col.prop(e, "drag_return")
            elif _set_map(s, e) is not None:
                col.prop_search(e, "mapping", s, "mappings")
                common()
                col.prop(e, "set_layout")
                if e.set_layout == "GRID":
                    col.prop(e, "grid_by")
                    col.prop(e, "grid_lines")
            elif _split_map(s, e) is not None:
                col.prop(e, "hat_layout")
                if e.hat_layout == "TWO":
                    axis_row("X Hat", "mapping", "")
                    axis_row("Y Hat", "mapping_y", "")
                else:
                    col.prop_search(e, "mapping", s, "mappings")
                common()
            else:
                col.prop_search(e, "mapping", s, "mappings")
                common()
            if _return_ok(s, e):
                col.prop(e, "middle_return")
            if _split_map(s, e) is not None and e.hat_layout != "TWO":
                col.prop(e, "split_vertical")
            if adv and (vax or _split_map(s, e) is not None):
                col.prop(e, "show_divider")
            if adv and _seg_count(s, e) > 0:
                col.prop(e, "split_segs")
                if e.split_segs:
                    sb = col.box().column(align=True)
                    sb.label(text="Ctrl+drag: move a segment", icon="INFO")
                    sb.label(text="Ctrl+Shift+drag: resize it", icon="INFO")
                    n_ = _seg_count(s, e)
                    sb.prop(e, "seg_active")
                    a_ = e.seg_active
                    if a_ < n_ and a_ < len(e.seg_data):
                        d_ = e.seg_data[a_]
                        sb.label(text="Segment %d of %d" % (a_ + 1, n_))
                        sb.prop(d_, "shape")
                        sb.prop(d_, "w")
                        sb.prop(d_, "h")
                        if a_ < len(e.cells):
                            sb.prop(e.cells[a_], "image", text="Picture")
                    sb.separator()
                    sb.prop(e, "seg_wire_color")
                    sb.prop(e, "seg_wire_thickness")
                    sb.prop(e, "use_seg_wire_active")
                    r_ = sb.row()
                    r_.active = e.use_seg_wire_active
                    r_.prop(e, "seg_wire_active_color")
                    sb.operator("joydriver.vis_seg_reset", icon="LOOP_BACK")
            if _set_map(s, e) is not None:
                pb = col.box().column(align=True)
                pb.label(text="Button pictures (none: a plain button)")
                setm = _set_map(s, e)
                for k in range(min(len(setm.bset), len(e.cells))):
                    pb.prop(e.cells[k], "image", text="%d" % (k + 1))
            tx = bpy.data.texts.get(_CARRIER_NAME)
            if e.mapping and tx is not None and e.mapping in tx:
                row = col.row()
                row.prop(tx, '["%s"]' % e.mapping, text="Driver Value")
        else:
            col.prop(e, "name")
            if adv:
                col.prop(e, "shape")
        lm = s.mappings.get(e.mapping) if (
            e.kind == "INPUT" and adv and e.mapping) else None
        if lm is not None and getattr(lm, "layout_only", False):
            from . import ui as _ui          # a layout node: no list entry
            col.separator()
            _ui._draw_node_source(col.box(), s, lm,
                                  (bpy.context.scene.name, lm.name))
            col.prop(lm, "out_degrees")
        if e.kind == "INPUT" and adv:
            _draw_sock_opts(col, e)
        if e.kind == "IMAGE":
            src = _src_elem(s, e)
            if src is not None:
                row = col.row(align=True)
                row.label(text="Input: " + (src.name or src.mapping),
                          icon="LINKED")
                row.operator("joydriver.vis_unlink", text="", icon="X")
            else:
                col.label(text="Drag from the dot of an input node "
                               "to this image's dot", icon="UNLINKED")
            col.separator()
            _draw_transform(col, e)
            return
        header, body = col.panel("joydriver_vis_colors", default_closed=False)
        header.label(text="Colors")
        if body is not None:
            body.label(text="Tick a slot to use its own color")
            c = body.column(align=True)
            for use, color, text in (("use_rest", "color_rest", "Rest"),
                                     ("use_pos", "color", "Positive"),
                                     ("use_neg", "color_neg", "Negative"),
                                     ("use_max", "color_max", "Maximum"),
                                     ("use_min", "color_min", "Minimum")):
                _color_row(c, e, use, color, text)
        col.separator()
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
            layout.label(text="Add a picture; the last in the list is the "
                         "background")
            return
        layer = e.layers[k]
        col = layout.column()
        col.enabled = not _elem_locked(s, e)
        col.prop(layer, "image")
        err = vis_error(layer.image)
        if err:
            col.label(text=err, icon="TIME" if "..." in err else "ERROR")
        row = col.row(align=True)
        row.label(text="Show When")
        row.menu("JOYDRIVER_MT_vis_show", text=_show_name(layer))
        if layer.show in _COMPARE:
            col.prop(layer, "compare")
        if layer.show == "EQUALS":
            col.prop(layer, "margin")
        elif layer.show in ("MAXIMUM", "MINIMUM", "MAX_X", "MIN_X", "MAX_Y",
                            "MIN_Y"):
            col.prop(layer, "end_margin")
        col.prop(layer, "opacity")
        if layer.show not in _NO_FADE:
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
        if _advanced():
            layout.prop(s, "vis_sock_show")
            layout.prop(s, "vis_sock_labels")
        p = _prefs()
        if p is not None:
            box = layout.box()
            box.label(text="Default colors for new buttons")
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
        col.label(text="Click: select a node, tab or bank")
        col.label(text="Drag: move. Corner square: resize (Shift keeps")
        col.label(text="the shape, Alt turns snapping off)")
        col.label(text="Right-click a tab or bank: name, label, icon, color")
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


def _ensure_view_tree():
    """Give every open controller view a (empty) node tree to hold. Other
    add-ons' operators read the editor's tree and fail when there is none.
    Done here, in the timer, never in draw code."""
    try:
        areas = [a for a in _visual_areas()
                 if getattr(a.spaces.active, "node_tree", 1) is None]
        if not areas:
            return
        tree = next((t for t in bpy.data.node_groups
                     if t.bl_idname == TREE_ID), None)
        if tree is None:
            tree = bpy.data.node_groups.new("BlendJoy View", TREE_ID)
        for a in areas:
            a.spaces.active.node_tree = tree
    except Exception:  # noqa: BLE001
        pass


def _visual_tick(live):
    """Called by the poll timer. Keeps the pictures loaded, opens the tab of
    the active bank when Follow Bank is on, and redraws the view (about 30
    times a second while controllers are being polled)."""
    now = time.monotonic()
    _ensure_view_tree()
    if _vis["ready"] or now - _v["t_img"] > 2.0:
        _v["t_img"] = now
        owners = _all_owners(True)
        paths = [layer.image for sc in owners
                 for e in sc.joydriver.vis_elems for layer in e.layers
                 if layer.image]
        paths += [c.image for sc in owners
                  for e in sc.joydriver.vis_elems for c in e.cells
                  if c.image]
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
            _redraw_body(area)


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------

# ---- the Add menu --------------------------------------------------------

# kind -> (label, source, extra settings)
_ADD_KINDS = {
    "AXIS": ("Axis", "AXIS", {}), "BUTTON": ("Button", "BUTTON", {}),
    "HAT_X": ("Hat X", "HAT_X", {}), "HAT_Y": ("Hat Y", "HAT_Y", {}),
    "BUTTON_PAIR": ("Button Pair", "BUTTON_PAIR", {}),
    "ENCODER": ("Encoder", "ENCODER", {}),
    "BUTTON_SET": ("Button Set", "BUTTON_SET", {}),
    "NUMBER": ("Number", "NUMBER", {}), "LIST": ("List", "LIST", {}),
    "COLOR": ("Color Picker", "COLOR", {}),
    "RANDOM": ("Random Integer", "RANDOM", {}),
    "WAVE": ("Wave Generator", "WAVE", {}),
    "ANIM": ("Animation", "ANIM", {}),
    "TRANSFORM": ("7-Axis Transform", "TRANSFORM", {}),
    "MULTI": ("Multi-Source", "MULTI", {}),
    "COMPARE": ("Comparator", "COMPARE", {}),
    "MATH": ("Math", "MATH", {}),
    "FRAME": ("Frame Number", "FRAME", {}),
    "SMOOTH": ("Smoothing", "SMOOTH", {}),
}
for _g in ("AND", "OR", "NOT", "XOR", "NAND", "NOR", "XNOR"):
    _ADD_KINDS[_g] = (_g, "LOGIC", {"nd_op": _g})

_ADD_MENUS = (
    ("Controller Inputs", "MOUSE_LMB",
     ("AXIS", "BUTTON", "HAT_X", "HAT_Y", "BUTTON_PAIR", "ENCODER",
      "BUTTON_SET")),
    ("Advanced Inputs", "PREFERENCES",
     ("NUMBER", "LIST", "COLOR", "RANDOM", "FRAME", "SMOOTH", "WAVE", "ANIM",
      "TRANSFORM", "MULTI")),
    ("Logic Gates", "NODETREE",
     ("AND", "OR", "NOT", "XOR", "NAND", "NOR", "XNOR", None, "COMPARE",
      "MATH")),
)


def _add_node(s, kind, centre):
    """Make a new mapping of `kind` and put its node at `centre`. Returns ""
    or a message."""
    spec = _ADD_KINDS.get(kind)
    if spec is None:
        return "Unknown node"
    if _tab_uid(s) == 0:
        return "No tab selected"
    if _tab_locked(s):
        return _LOCKED
    from .drivers import _new_mapping
    label, source, extra = spec
    auto = ""
    if source in ("LOGIC", "COMPARE", "MATH"):      # named by what it does
        from .nodes import auto_base
        label = auto = auto_base(source, extra.get("nd_op", ""))
    base, n, name = label, 1, label
    while s.mappings.get(name) is not None:
        n += 1
        name = "%s %d" % (base, n)
    keep = s.active_index
    m = _new_mapping(s, name)
    _set_any(m, "source", source)
    for k, v in extra.items():
        setattr(m, k, v)
    if auto:
        m.nd_auto = auto
    if source == "LOGIC" and m.nd_op == "NOT":
        m.nd_count = 1
    if source in ("LOGIC", "COMPARE", "MATH"):
        m.layout_only = True            # lives in the layout, not the list
        if 0 <= keep < len(s.mappings):
            s.active_index = keep
    msg = _place_element(s, "MAPPING", len(s.mappings) - 1, centre)
    if not msg and len(s.vis_elems):
        e = s.vis_elems[len(s.vis_elems) - 1]
        ins, outs = _node_io(s, e)
        if ins or outs:                   # room for one dot per variable
            e.h = max(e.h, 22.0 * max(len(ins), len(outs)))
    return msg


class JOYDRIVER_OT_vis_add_node(Operator):
    bl_idname = "joydriver.vis_add_node"
    bl_label = "Add Node"
    bl_description = ("Add a new mapping of this kind and its node in the "
                      "middle of the view")
    bl_options = {"REGISTER", "UNDO"}

    kind: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        spec = _ADD_KINDS.get(props.kind)
        return "Add a %s node (with a new mapping) to this tab" % (
            spec[0] if spec else "new")

    def execute(self, context):
        msg = _add_node(_cfg(context.scene), self.kind,
                        _view_centre(context))
        if msg:
            self.report({"WARNING"}, msg)
            return {"CANCELLED"}
        vis_dirty()
        _redraw_ui()
        return {"FINISHED"}


def _draw_add_menus(layout):
    for title, icon, kinds in _ADD_MENUS:
        layout.menu("JOYDRIVER_MT_add_" + title.split()[0].lower(),
                    text=title, icon=icon)
    from . import api
    for ident, title, icon in api.menus():      # menus other add-ons offer
        layout.menu(ident, text=title, icon=icon)
    layout.menu("JOYDRIVER_MT_add_decor", text="Decorations", icon="FONT_DATA")


def _make_add_menu(title, icon, kinds):
    ident = "JOYDRIVER_MT_add_" + title.split()[0].lower()

    def draw(self, context):
        for k in kinds:
            if k is None:
                self.layout.separator()
                continue
            self.layout.operator("joydriver.vis_add_node",
                                 text=_ADD_KINDS[k][0]).kind = k
    return type(ident, (Menu,), {"bl_idname": ident, "bl_label": title,
                                 "draw": draw})


class JOYDRIVER_MT_add_decor(Menu):
    bl_idname = "JOYDRIVER_MT_add_decor"
    bl_label = "Decorations"

    def draw(self, context):
        lay = self.layout
        lay.operator("joydriver.vis_add_text", text="Text").block = False
        lay.operator("joydriver.vis_add_text", text="Text Block").block = True
        lay.operator("joydriver.vis_add_text", text="Value Text").value = True
        lay.separator()
        lay.operator("joydriver.vis_add_image", text="Image")
        lay.operator("joydriver.vis_add_box", text="Box")
        lay.operator("joydriver.vis_add_line", text="Line")


class JOYDRIVER_MT_add(Menu):
    bl_idname = "JOYDRIVER_MT_add"
    bl_label = "Add"

    def draw(self, context):
        row = self.layout.column()
        row.enabled = not _tab_locked(_cfg(context.scene))
        _draw_add_menus(row)


_ADD_MENU_CLASSES = tuple(_make_add_menu(t, i, k) for t, i, k in _ADD_MENUS)


class _NoAddLayout:
    """The header's layout, minus Blender's own Add menu (which other
    add-ons fill with entries that make no sense in the controller view)."""

    def __init__(self, layout):
        self._l = layout

    def menu(self, menu, *a, **k):
        if menu == "NODE_MT_add":
            return None
        return self._l.menu(menu, *a, **k)

    def __getattr__(self, name):
        return getattr(self._l, name)


class _SelfProxy:
    def __init__(self, owner):
        self._o = owner
        self.layout = _NoAddLayout(owner.layout)

    def __getattr__(self, name):
        return getattr(self._o, name)


def _hide_builtin_add():
    """Wrap the node editor's header menus so the built-in Add menu is
    left out in the controller view."""
    try:
        cls = bpy.types.NODE_MT_editor_menus
        orig = cls.draw
    except Exception:  # noqa: BLE001
        return

    def draw(self, context):
        if _is_view(context):
            orig(_SelfProxy(self), context)
        else:
            orig(self, context)
    try:
        cls.draw = draw
        _v["menu_orig"] = (cls, orig, draw)
    except Exception:  # noqa: BLE001
        pass


def _show_builtin_add():
    got = _v.pop("menu_orig", None)
    if got is not None:
        cls, orig, mine = got
        try:
            if cls.draw is mine:
                cls.draw = orig
        except Exception:  # noqa: BLE001
            pass


def _header_menus(self, context):
    """Appended to the node editor's header menus: our Add menu, in the
    controller view and in Advanced Mode only."""
    if _is_view(context) and _advanced():
        self.layout.menu("JOYDRIVER_MT_add", text="Add")




_visual_classes = _widgets.classes + _colorview.classes + (
    JOYDRIVER_VisualTree,
    JOYDRIVER_OT_view_open,
    JOYDRIVER_OT_vis_place,
    JOYDRIVER_OT_vis_item,
    JOYDRIVER_OT_vis_add_all,
    JOYDRIVER_OT_vis_layer_show,
    JOYDRIVER_OT_vis_set_parent,
    JOYDRIVER_MT_vis_parent,
    JOYDRIVER_MT_vis_show,
    JOYDRIVER_OT_vis_add_text,
    JOYDRIVER_OT_vis_add_node,
    JOYDRIVER_MT_add_decor,
    JOYDRIVER_MT_add,
    *_ADD_MENU_CLASSES,
    JOYDRIVER_OT_vis_add_image,
    JOYDRIVER_OT_vis_unlink,
    JOYDRIVER_OT_vis_reset_values,
    JOYDRIVER_OT_vis_val_input,
    JOYDRIVER_UL_vinputs,
    JOYDRIVER_OT_vis_seg_reset,
    JOYDRIVER_OT_view_hover,
    *_DROP_CLASSES,
    JOYDRIVER_OT_vis_add_line,
    JOYDRIVER_OT_vis_add_box,
    JOYDRIVER_Prefs,
    JOYDRIVER_OT_vis_colors_apply,
    JOYDRIVER_OT_vis_colors_from_element,
    JOYDRIVER_OT_vis_colors_reset,
    JOYDRIVER_OT_view_edit_text,
    JOYDRIVER_OT_view_zoom,
    JOYDRIVER_OT_copy_element_driver,
    JOYDRIVER_MT_view_elem,
    JOYDRIVER_OT_vis_paste_image,
    JOYDRIVER_OT_vis_paste_text,
    JOYDRIVER_OT_view_middle,
    JOYDRIVER_MT_view_canvas,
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
    _hide_builtin_add()
    for hdr in ("NODE_MT_editor_menus", "NODE_HT_header"):
        try:
            getattr(bpy.types, hdr).append(_header_menus)
            _v["hdr"] = hdr
            break
        except Exception:  # noqa: BLE001
            continue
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
                    ("joydriver.view_press_alt", "LEFTMOUSE", "PRESS"),
                    ("joydriver.view_press_ctrl", "LEFTMOUSE", "PRESS"),
                    ("joydriver.view_press_cs", "LEFTMOUSE", "PRESS"),
                    ("joydriver.view_edit_text", "LEFTMOUSE", "DOUBLE_CLICK"),
                    ("joydriver.view_rmb", "RIGHTMOUSE", "PRESS")):
                alt = idname.endswith("_alt")
                cs = idname.endswith("_cs")
                ctrl = idname.endswith("_ctrl") or cs
                kmi = km.keymap_items.new(
                    idname.replace("_alt", "").replace("_ctrl", "")
                    .replace("_cs", ""), key,
                    value, alt=alt, ctrl=ctrl, shift=cs)
                _keymaps.append((km, kmi))
            # The middle button is the pan button of the generic View2D map,
            # which Blender checks before the Node Editor map. Our keys go
            # into it too; they only act over the controller view (poll)
            # and let the pan through anywhere else.
            km2 = kc.keymaps.new(name="View2D", space_type="EMPTY")
            for alt in (False, True):
                kmi = km2.keymap_items.new(
                    "joydriver.view_middle", "MIDDLEMOUSE", "PRESS", alt=alt)
                _keymaps.append((km2, kmi))
            for key, dirn in (("WHEELINMOUSE", "IN"),
                              ("WHEELOUTMOUSE", "OUT")):
                kmi = km2.keymap_items.new("joydriver.view_zoom", key,
                                           "PRESS")
                kmi.properties.direction = dirn
                _keymaps.append((km2, kmi))
            kmi = km2.keymap_items.new("joydriver.view_zoom", "HOME", "PRESS")
            kmi.properties.direction = "RESET"      # View All also resets it
            _keymaps.append((km2, kmi))
            kmi = km.keymap_items.new(
                "joydriver.vis_paste_image", "V", "PRESS", ctrl=True)
            kmi.properties.text_ok = True       # Ctrl+V: a picture, else text
            _keymaps.append((km, kmi))
    except Exception:  # noqa: BLE001
        pass


def unregister_visual():
    if _v.get("hdr"):
        try:
            getattr(bpy.types, _v["hdr"]).remove(_header_menus)
        except Exception:  # noqa: BLE001
            pass
        _v["hdr"] = None
    _show_builtin_add()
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
