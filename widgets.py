# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: layout nodes for Number and List mappings (Advanced Mode):
how they are drawn, and what a click or drag on them does."""

import sys

import bpy
from bpy.props import EnumProperty, IntProperty, StringProperty
from bpy.types import Operator

from .common import _advanced, _rt  # noqa: F401
from .zoomview import zv as _zv


def _V():
    return sys.modules[__package__ + ".visual"]


NODE_SOURCES = ("LOGIC", "COMPARE", "MATH", "EXTERNAL", "FRAME", "SMOOTH")
NEW_SOURCES = ("NUMBER", "LIST", "COLOR", "RANDOM") + NODE_SOURCES


def widget_map(s, e):
    """The Number, List or Color Picker mapping a node shows, else
    None."""
    if e.kind != "INPUT" or not e.mapping:
        return None
    m = s.mappings.get(e.mapping)
    return m if m is not None and m.source in NEW_SOURCES else None


def num_text(m, digits=2):
    """An Integer shows as a whole number; a float with `digits` decimals."""
    v = m.num_value
    if m.num_int:
        return "%d" % round(v)
    return "%.*f" % (max(0, min(6, int(digits))), v)


def node_out(m):
    """The last output of a Logic, Comparator or Math node, or None."""
    scope = _V()._v.get("scope", "")
    v = _rt["out"].get((scope, m.name))
    if v is not None and getattr(m, "out_degrees", False) and m.source in (
            "LOGIC", "COMPARE", "MATH", "FRAME", "SMOOTH", "EXTERNAL"):
        v = v / (3.141592653589793 / 180.0)     # shown as it was made
    return v


def node_text(m, digits=2):
    v = node_out(m)
    if m.source == "EXTERNAL":
        from . import external
        t = external.text(m)
        if t is not None:
            return t
    if m.source == "FRAME":
        return "--" if v is None else "%d" % round(v)
    if m.source in ("LOGIC", "COMPARE"):
        return "--" if v is None else ("ON" if v > 0.5 else "OFF")
    return "--" if v is None else "%.*f" % (max(0, min(6, int(digits))), v)


def node_symbol(m):
    from . import nodes
    if m.source == "EXTERNAL":
        return getattr(m, "ext_symbol", "") or "+"
    if m.source == "FRAME":
        return "#"
    if m.source == "SMOOTH":
        return "~"
    if m.source == "LOGIC":
        return m.nd_op
    if m.source == "COMPARE":
        return nodes.SYMBOL[m.nd_cmp]
    return "\u0192" if m.nd_expr_on else nodes.SYMBOL[m.nd_math]


def list_text(m):
    n = len(m.lst_items)
    if not n:
        return "(empty)"
    it = m.lst_items[max(0, min(n - 1, m.lst_index))]
    return it.alias or ("%g" % it.value)


def arrow_width(e):
    return min(e.h, e.w * 0.3)


def num_part(e, px, py):
    """Which part of a Number node the point (node frame) is over:
    "LEFT" and "RIGHT" are the arrows, "MID" the value."""
    a = arrow_width(e)
    if px < e.x + a:
        return "LEFT"
    if px > e.x + e.w - a:
        return "RIGHT"
    return "MID"


def num_step(m, direction):
    """Move a Number by one step; returns the new value."""
    step = max(1.0, round(m.num_step)) if m.num_int else m.num_step
    m.num_value = m.num_value + direction * step
    return m.num_value


def num_drag_value(m, start, dx):
    """The value after dragging dx pixels from `start`."""
    v = start + dx / 10.0 * m.num_drag
    if m.num_int:
        v = float(round(v))
    return v


# ---- drawing ----------------------------------------------------------

edit = {"on": False, "map": "", "buf": "", "cur": 0, "fresh": False,
        "attr": "num_value"}


def rrect(x, y, w, h, r, n=4):
    """The outline of a rounded rectangle, in the node's own frame."""
    import math
    r = max(0.0, min(r, w * 0.5, h * 0.5))
    pts = []
    for cx, cy, a0 in ((x + w - r, y + r, -90.0), (x + w - r, y + h - r, 0.0),
                       (x + r, y + h - r, 90.0), (x + r, y + r, 180.0)):
        for j in range(n + 1):
            a = math.radians(a0 + 90.0 * j / n)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _poly(reg, pts, color):
    V = _V()
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    ring = [reg(*p) for p in pts]
    V._fan([reg(cx, cy)] + ring + [ring[0]], color)


def _rect(reg, x0, y0, x1, y1, color):
    _V()._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)], color)


def _cell(reg, x, y, w, h, r, left, color):
    """A button cell at one end: rounded on its outer side only."""
    _poly(reg, rrect(x, y, w, h, r), color)
    half = w * 0.5
    _rect(reg, x + (half if left else 0.0), y,
          x + (w if left else half), y + h, color)


def text_lines(e, m):
    """What the node writes, top to bottom: the label (when shown), the
    value or the chosen entry, and for a List the value beneath it when Show
    Value is on. Each is (kind, text)."""
    out = []
    if e.show_label and e.name:
        out.append(("LABEL", e.name))
    if m.source == "NUMBER":
        out.append(("VALUE", num_text(m, e.value_digits)))
    elif m.source == "RANDOM":
        out.append(("ENTRY", "%d" % m.rnd_value))
    elif m.source in NODE_SOURCES:
        out.append(("ENTRY", node_text(m, e.value_digits)))
        if (getattr(e, "show_expr", False) and m.source == "MATH"
                and m.nd_expr_on):
            out.append(("EXPR", m.nd_expr))
    else:
        out.append(("ENTRY", list_text(m)))
        if e.show_value and len(m.lst_items):
            it = m.lst_items[max(0, min(len(m.lst_items) - 1, m.lst_index))]
            out.append(("NUM", "%.*f" % (max(0, min(6, e.value_digits)),
                                         it.value)))
    return out


def _stack(V, e, m, lines, fx0, fx1, ey, eh, reg, k, center):
    """Write the lines one under another inside the field (fx0..fx1)."""
    import blf
    n = len(lines)
    fw = max(1.0, fx1 - fx0 - 8.0)
    editing = edit["on"] and edit["map"] == m.name
    texts = []
    for kind, txt in lines:
        if kind == "VALUE" and editing and edit["attr"] == "num_value":
            txt = edit["buf"] or " "
        texts.append(txt)
    if getattr(e, "fit_text", False):
        # Sizes are screen pixels, so measure the field on screen.
        sx0, sy0 = reg(fx0, ey)
        sx1, sy1 = reg(fx1, ey + eh)
        sw, sh = abs(sx1 - sx0) - 8.0, abs(sy1 - sy0)
        size = min(V._fit_line(tx, sw, sh, n, True) for tx in texts)
    else:
        size = V._FONT
    step = eh / n
    colors = {"LABEL": (0.72, 0.72, 0.78, k), "VALUE": (0.95, 0.95, 0.6, k),
              "ENTRY": (0.95, 0.95, 0.6, k), "NUM": (0.8, 0.8, 0.5, k),
              "EXPR": (0.7, 0.85, 1.0, k)}
    for i, ((kind, _t), txt) in enumerate(zip(lines, texts)):
        cy = ey + eh - step * (i + 0.5)
        col = colors[kind]
        if center:
            px, py = reg((fx0 + fx1) * 0.5, cy)
            V._text_mid(px, py, txt, col, size)
            left = px - _w(blf, txt, size) * 0.5
        else:
            px, py = reg(fx0 + 8.0, cy)
            V._text_mid_left(px, py, txt, col, size)
            left = px
        if kind == "VALUE" and editing and edit["attr"] == "num_value":
            cx_ = left + _w(blf, txt[:edit["cur"]] if edit["buf"] else "",
                            size)
            hh = size * 0.7
            V._quad(cx_, py - hh, cx_ + 1.5, py + hh, (1.0, 1.0, 1.0, k))


_RND_BAND = 0.36        # the lower part of a Random node: Min and Max


def _range_cells(V, m, reg, ex, fx1, by, ey, mx_, k):
    """"Min 1" and "Max 6" in the lower band of a Random node, the one
    being typed showing its text."""
    import blf
    editing = edit["on"] and edit["map"] == m.name
    cells = (("rnd_min", "Min", ex, mx_), ("rnd_max", "Max", mx_, fx1))
    texts = []
    for attr, lab, x0, x1 in cells:
        if editing and edit["attr"] == attr:
            texts.append(edit["buf"] or " ")
        else:
            texts.append("%s %d" % (lab, getattr(m, attr)))
    sx0, sy0 = reg(ex, ey)
    sx1, sy1 = reg(mx_, by)
    size = min(V._FONT, V._fit_line(max(texts, key=len),
                                    abs(sx1 - sx0) - 6.0, abs(sy1 - sy0),
                                    1, True))
    for (attr, lab, x0, x1), txt in zip(cells, texts):
        px, py = reg((x0 + x1) * 0.5, (ey + by) * 0.5)
        V._text_mid(px, py, txt, (0.8, 0.8, 0.5, k), size)
        if editing and edit["attr"] == attr:
            cx_ = px - _w(blf, txt, size) * 0.5 + _w(
                blf, txt[:edit["cur"]] if edit["buf"] else "", size)
            hh = size * 0.7
            V._quad(cx_, py - hh, cx_ + 1.5, py + hh, (1.0, 1.0, 1.0, k))


def rnd_part(e, px, py):
    """"MIN" or "MAX" when the point (node frame) is over that cell of a
    Random node, else "ROLL"."""
    if py - e.y > e.h * _RND_BAND:
        return "ROLL"
    a = min(e.h, e.w * 0.3)
    return "MIN" if px < e.x + (e.w - a) * 0.5 else \
        ("MAX" if px < e.x + e.w - a else "ROLL")


def _w(blf, txt, size):
    blf.size(0, size)
    return blf.dimensions(0, txt)[0]


def draw(sc, s, e, m, reg, k):
    """A Number looks like a Blender number field with an arrow at each end
    (a bar shows where it is between its limits); a List like a dropdown.
    The label, the value (or entry) and, for a List, its value sit on
    separate lines."""
    if m.source == "COLOR":
        from . import colorview
        return colorview.draw(sc, s, e, m, reg, k)
    V = _V()
    fill, edge = V._elem_colors(e, 0.0)
    r = min(e.h * 0.28, 9.0)
    pad = 1.5
    ex, ey, ew, eh = e.x, e.y, e.w, e.h
    _poly(reg, rrect(ex, ey, ew, eh, r), (*edge, k))
    ix, iy, iw, ih = ex + pad, ey + pad, ew - 2 * pad, eh - 2 * pad
    ir = max(0.0, r - pad)
    _poly(reg, rrect(ix, iy, iw, ih, ir), (*fill, k))
    cell = V._mixc(fill, (1.0, 1.0, 1.0), 0.14)
    sep = (*edge, k * 0.8)
    arrow = (0.88, 0.88, 0.92, k)
    mid_y = ey + eh * 0.5
    q = min(eh * 0.16, 7.0)
    lines = text_lines(e, m)
    if m.source == "NUMBER":
        a = arrow_width(e)
        fx0, fx1 = ex + a, ex + ew - a             # the value field
        if (not m.num_uncap_min and not m.num_uncap_max
                and m.num_max > m.num_min):
            t = (m.num_value - m.num_min) / (m.num_max - m.num_min)
            t = max(0.0, min(1.0, t))
            if t > 0.0:
                bar = V._mixc(fill, tuple(e.color), 0.75)
                _rect(reg, fx0, iy, fx0 + (fx1 - fx0) * t, iy + ih,
                      (*bar, k * 0.85))
        _cell(reg, ix, iy, a - pad, ih, ir, True, (*cell, k))
        _cell(reg, fx1, iy, a - pad, ih, ir, False, (*cell, k))
        _rect(reg, fx0 - 0.5, iy, fx0 + 0.5, iy + ih, sep)
        _rect(reg, fx1 - 0.5, iy, fx1 + 0.5, iy + ih, sep)
        V._fan([reg(ex + a * 0.62, mid_y + q), reg(ex + a * 0.62, mid_y - q),
                reg(ex + a * 0.32, mid_y)], arrow)
        V._fan([reg(ex + ew - a * 0.62, mid_y + q),
                reg(ex + ew - a * 0.62, mid_y - q),
                reg(ex + ew - a * 0.32, mid_y)], arrow)
        _stack(V, e, m, lines, fx0, fx1, ey, eh, reg, k, True)
    elif m.source in NODE_SOURCES:
        a = min(eh, ew * 0.3)
        fx1 = ex + ew - a
        _cell(reg, fx1, iy, a - pad, ih, ir, False, (*cell, k))
        _rect(reg, fx1 - 0.5, iy, fx1 + 0.5, iy + ih, sep)
        dcx = ex + ew - a * 0.5
        v = node_out(m)
        sym = node_symbol(m)
        if m.source in ("MATH", "EXTERNAL", "FRAME", "SMOOTH"):
            px, py = reg(dcx, mid_y)
            V._text_mid(px, py, sym, (0.95, 0.95, 0.6, k),
                        max(8.0, min(V._FONT * 1.4, a * 0.5)))
        else:
            from . import colorview
            on = v is not None and v > 0.5
            lamp = (0.35, 0.85, 0.4, k) if on else (0.3, 0.3, 0.33, k)
            colorview._poly_dot(reg, V, dcx, mid_y + ih * 0.1,
                                min(a, ih) * 0.2, lamp)
            px, py = reg(dcx, mid_y - ih * 0.28)
            V._text_mid(px, py, sym, (0.8, 0.8, 0.85, k),
                        max(6.0, min(V._FONT * 0.8, a * 0.28)))
        _stack(V, e, m, lines, ex, fx1, ey, eh, reg, k, True)
    elif m.source == "RANDOM":
        a = min(eh, ew * 0.3)
        fx1 = ex + ew - a
        _cell(reg, fx1, iy, a - pad, ih, ir, False, (*cell, k))
        _rect(reg, fx1 - 0.5, iy, fx1 + 0.5, iy + ih, sep)
        from . import colorview
        dcx, dcy = ex + ew - a * 0.5, mid_y         # a die: five pips
        side = min(a - pad, ih) * 0.62
        _poly(reg, rrect(dcx - side * 0.5, dcy - side * 0.5, side, side,
                         side * 0.2), arrow)
        pr = side * 0.09
        for ox, oy in ((-1, -1), (1, -1), (0, 0), (-1, 1), (1, 1)):
            colorview._poly_dot(reg, V, dcx + ox * side * 0.25,
                                dcy + oy * side * 0.25, pr, (*fill, k))
        by = ey + eh * _RND_BAND                   # Min | Max under the roll
        _stack(V, e, m, lines, ex, fx1, by, ey + eh - by, reg, k, True)
        _rect(reg, ex + 4.0, by - 0.5, fx1 - 4.0, by + 0.5, sep)
        mx_ = (ex + fx1) * 0.5
        _rect(reg, mx_ - 0.5, iy + 3.0, mx_ + 0.5, by - 2.0, sep)
        _range_cells(V, m, reg, ex, fx1, by, ey, mx_, k)
    else:
        a = min(eh, ew * 0.25)
        fx1 = ex + ew - a
        _cell(reg, fx1, iy, a - pad, ih, ir, False, (*cell, k))
        _rect(reg, fx1 - 0.5, iy, fx1 + 0.5, iy + ih, sep)
        V._fan([reg(ex + ew - a * 0.5 - q, mid_y + q * 0.55),
                reg(ex + ew - a * 0.5 + q, mid_y + q * 0.55),
                reg(ex + ew - a * 0.5, mid_y - q * 0.7)], arrow)
        _stack(V, e, m, lines, ex, fx1, ey, eh, reg, k, False)


# ---- clicking ---------------------------------------------------------

def begin(op, context, event, sc, s, i, m, px, py):
    """A click on a Number or List node of a locked layout (or with Alt).
    Returns the operator's result."""
    e = s.vis_elems[i]
    if m.source == "COLOR":
        from . import colorview
        return colorview.begin(op, context, event, sc, s, i, m, px, py)
    if m.source == "LIST":
        pick_menu(context, m)
        return {"FINISHED"}
    if m.source in NODE_SOURCES:
        return {"FINISHED"}
    if m.source == "RANDOM":
        part = rnd_part(e, px, py)
        if part == "ROLL":
            if m.rnd_click:
                _rt["rnd_hit"].add((sc.name, m.name))
            context.area.tag_redraw()
            return {"FINISHED"}
        op._mode = "NUMDRAG"                # drag, or click to type
        op._idx = i
        op._nm = m.name
        op._attr = "rnd_min" if part == "MIN" else "rnd_max"
        op._n0 = getattr(m, op._attr)
        op._x0 = event.mouse_region_x
        op._moved = False
        context.window_manager.modal_handler_add(op)
        return {"RUNNING_MODAL"}
    part = num_part(e, px, py)
    if part == "LEFT":
        num_step(m, -1)
    elif part == "RIGHT":
        num_step(m, 1)
    else:
        op._mode = "NUMDRAG"
        op._idx = i
        op._nm = m.name
        op._attr = "num_value"
        op._n0 = m.num_value
        op._x0 = event.mouse_region_x
        op._moved = False
        context.window_manager.modal_handler_add(op)
        return {"RUNNING_MODAL"}
    context.area.tag_redraw()
    return {"FINISHED"}


_NUMBER_CHARS = set("0123456789+-.,eE")


def parse_number(text):
    """The number typed into a field, or None."""
    try:
        return float(text.strip().replace(",", "."))
    except ValueError:
        return None


def _end_edit(context):
    edit.update(on=False, map="", buf="", cur=0, fresh=False,
                attr="num_value")
    if context.area is not None:
        context.area.tag_redraw()


def _commit(m):
    v = parse_number(edit["buf"])
    if v is not None:
        a = edit.get("attr", "num_value")
        setattr(m, a, int(round(v)) if a.startswith("rnd_") else v)


def num_modal(op, context, event):
    if op._mode in ("COLDRAG", "COLEDIT", "EYEDRAG"):
        from . import colorview
        return colorview.modal(op, context, event)
    V = _V()
    s = V._cfg(context.scene)
    m = s.mappings.get(op._nm)
    if m is None or op._idx >= len(s.vis_elems):
        _end_edit(context)
        return {"CANCELLED"}
    if op._mode == "NUMEDIT":
        return _edit_modal(op, context, event, s, m)
    attr = getattr(op, "_attr", "num_value")
    if event.type in {"ESC", "RIGHTMOUSE"}:
        setattr(m, attr, op._n0)
        context.area.tag_redraw()
        return {"CANCELLED"}
    if event.type == "MOUSEMOVE":
        dx = event.mouse_region_x - op._x0
        if abs(dx) > 3:
            op._moved = True
        if op._moved:
            if attr == "num_value":
                m.num_value = num_drag_value(m, op._n0, dx)
            else:                           # a Random limit: whole numbers
                setattr(m, attr, int(round(op._n0 + dx / 10.0)))
            context.area.tag_redraw()
    elif event.type == "LEFTMOUSE" and event.value == "RELEASE":
        if op._moved:
            return {"FINISHED"}
        # a plain click: type the number right in the element
        e = s.vis_elems[op._idx]
        buf = (num_text(m, e.value_digits) if attr == "num_value"
               else "%d" % getattr(m, attr))
        edit.update(on=True, map=m.name, buf=buf, cur=len(buf), fresh=True,
                    attr=attr)
        op._mode = "NUMEDIT"
        context.area.tag_redraw()
    return {"RUNNING_MODAL"}


def _edit_modal(op, context, event, s, m):
    V = _V()
    if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE", "MIDDLEMOUSE",
                      "WHEELUPMOUSE", "WHEELDOWNMOUSE", "TRACKPADPAN",
                      "TRACKPADZOOM"}:
        return {"PASS_THROUGH"}
    if event.type in {"LEFTMOUSE", "RIGHTMOUSE"}:
        if event.value == "PRESS":
            e = s.vis_elems[op._idx]
            v2d = _zv(context.region)
            ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
            bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
            mx, my = event.mouse_region_x, event.mouse_region_y
            if not (min(ax, bx) <= mx <= max(ax, bx)
                    and min(ay, by) <= my <= max(ay, by)):
                _commit(m)
                _end_edit(context)
                return {"FINISHED"}
        return {"RUNNING_MODAL"}
    if event.value != "PRESS":
        return {"RUNNING_MODAL"}
    ch = event.unicode or ""
    if ch and ch not in _NUMBER_CHARS and not event.ctrl:
        return {"RUNNING_MODAL"}            # only number characters
    if edit["fresh"] and ((ch and not event.ctrl)
                          or event.type == "BACK_SPACE"):
        edit.update(buf="", cur=0, fresh=False)     # typing replaces it all
        if event.type == "BACK_SPACE":
            ch = ""
    elif event.type in {"LEFT_ARROW", "RIGHT_ARROW", "HOME", "END", "DEL"}:
        edit["fresh"] = False
    buf, cur, action = V._edit_key(
        edit["buf"], edit["cur"], event.type, ch, event.ctrl, False,
        context.window_manager.clipboard)
    edit["buf"], edit["cur"] = buf, cur
    if action == "COMMIT":
        _commit(m)
    if action:
        _end_edit(context)
        return {"FINISHED" if action == "COMMIT" else "CANCELLED"}
    context.area.tag_redraw()
    return {"RUNNING_MODAL"}


def pick_menu(context, m):
    name = m.name

    def draw_menu(self, ctx):
        s = _V()._cfg(ctx.scene)
        mm = s.mappings.get(name)
        if mm is None:
            return
        if not len(mm.lst_items):
            self.layout.label(text="The list is empty")
        for n, it in enumerate(mm.lst_items):
            op = self.layout.operator(
                "joydriver.list_set", text=it.alias or ("%g" % it.value),
                icon="CHECKMARK" if n == mm.lst_index else "BLANK1")
            op.mapping, op.index = name, n

    context.window_manager.popup_menu(draw_menu, title=m.name)


# ---- operators --------------------------------------------------------

class JOYDRIVER_OT_list_set(Operator):
    bl_idname = "joydriver.list_set"
    bl_label = "Choose"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    mapping: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _V()._cfg(context.scene)
        m = s.mappings.get(self.mapping)
        if m is None or not 0 <= self.index < len(m.lst_items):
            return {"CANCELLED"}
        m.lst_index = self.index
        return {"FINISHED"}


class JOYDRIVER_OT_list_item(Operator):
    bl_idname = "joydriver.list_item"
    bl_label = "Edit List"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(items=[("ADD", "Add", "Add a choice"),
                                ("REMOVE", "Remove", "Remove the choice"),
                                ("UP", "Up", "Move it up"),
                                ("DOWN", "Down", "Move it down")],
                         options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        s = _V()._cfg(context.scene)
        return (0 <= s.active_index < len(s.mappings)
                and s.mappings[s.active_index].source == "LIST")

    def execute(self, context):
        s = _V()._cfg(context.scene)
        m = s.mappings[s.active_index]
        items = m.lst_items
        i = m.lst_active
        if self.action == "ADD":
            it = items.add()
            it.alias = "Choice %d" % len(items)
            it.value = float(len(items) - 1)
            m.lst_active = len(items) - 1
        elif not items:
            return {"CANCELLED"}
        elif self.action == "REMOVE":
            items.remove(min(i, len(items) - 1))
            m.lst_active = max(0, min(i, len(items) - 1))
            if m.lst_index >= len(items):
                m.lst_index = max(0, len(items) - 1)
        else:
            j = i - 1 if self.action == "UP" else i + 1
            if 0 <= j < len(items):
                items.move(i, j)
                m.lst_active = j
        return {"FINISHED"}


classes = (JOYDRIVER_OT_list_set, JOYDRIVER_OT_list_item)
