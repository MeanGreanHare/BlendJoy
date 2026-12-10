# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: the Color Picker element of the controller view (Advanced
Mode). Four looks (wheel, simple, bars, advanced) share one layout, which
both the drawing and the clicking use."""

import colorsys
import math
import sys
import time

import gpu
from bpy.props import EnumProperty, IntProperty, StringProperty
from bpy.types import Operator
from gpu_extras.batch import batch_for_shader

from . import colors
from .common import _rt
from .zoomview import zv as _zv

VIEWS = ("WHEEL", "SIMPLE", "BARS", "ADVANCED")
DEFAULT_SIZE = {"WHEEL": (130.0, 130.0), "SIMPLE": (150.0, 150.0),
                "BARS": (170.0, 90.0), "ADVANCED": (260.0, 170.0)}

hexedit = {"on": False, "map": "", "buf": "", "cur": 0, "fresh": False}
_hue = {}                    # mapping name -> last hue (kept through greys)
_sm = {}


def _V():
    return sys.modules[__package__ + ".visual"]


# ---- the colour of a mapping --------------------------------------------

def rgb_of(m):
    return colors.to_rgb(m.col_model, m.col_1, m.col_2, m.col_3)


def hsv_of(m):
    """(h, s, v); a grey keeps the hue it was last picked with."""
    h, s, v = colorsys.rgb_to_hsv(*rgb_of(m))
    if m.col_model == "HSV":
        h, s, v = m.col_1, m.col_2, m.col_3
    elif s <= 1e-6 or v <= 1e-6:
        h = _hue.get(m.name, m.col_1 if m.col_model == "HSL" else h)
    return h, s, v


def set_hsv(m, h, s, v):
    _hue[m.name] = h
    if m.col_model == "HSV":
        m.col_1, m.col_2, m.col_3 = h, s, v
    else:
        m.col_1, m.col_2, m.col_3 = colors.from_rgb(
            m.col_model, *colorsys.hsv_to_rgb(h, s, v), hue=h)


def set_rgb(m, r, g, b):
    h = hsv_of(m)[0]
    m.col_1, m.col_2, m.col_3 = colors.from_rgb(m.col_model, r, g, b, hue=h)
    _hue[m.name] = colorsys.rgb_to_hsv(r, g, b)[0] if (
        colorsys.rgb_to_hsv(r, g, b)[1] > 1e-6) else h


def comps(m, model):
    """The three values of the colour in `model`."""
    return colors.convert(m.col_model, model, (m.col_1, m.col_2, m.col_3),
                          hsv_of(m)[0])


def set_comp(m, model, idx, t):
    vals = list(comps(m, model))
    vals[idx] = max(0.0, min(1.0, t))
    if model == m.col_model:
        m.col_1, m.col_2, m.col_3 = vals
        if model != "RGB" and idx == 0:
            _hue[m.name] = vals[0]
        return
    out = colors.convert(model, m.col_model, vals,
                         vals[0] if model != "RGB" else hsv_of(m)[0])
    m.col_1, m.col_2, m.col_3 = out


# ---- the layout (element frame, y up) -----------------------------------

def geom(e, m):
    """Where every part of the element sits: {"label", "wheel": (cx, cy, r),
    "strip": rect, "swatch": rect, "bars": [(i, rect)], "tabs": [(model,
    rect)], "hex": rect}. A rect is (x0, y0, x1, y1)."""
    pad = 4.0
    x0, y0 = e.x + pad, e.y + pad
    x1, y1 = e.x + e.w - pad, e.y + e.h - pad
    eye = bool(m.col_eye)
    hide = eye and bool(getattr(e, "eye_hide_box", False))
    view = e.col_view
    if eye and view == "BARS":
        view = "SIMPLE"                 # an Eyedropper needs its circle
    if hide:
        view = "WHEEL"                  # only the circle
    g = {"view": view, "eye": eye, "hide": hide}
    has_label = bool(e.show_label and e.name)
    if has_label:
        lh = min(16.0, max(8.0, (y1 - y0) * 0.14))
        g["label"] = (x0, y1 - lh, x1, y1)
        y1 -= lh + 2.0
    if eye:
        # Hold and Home sit at the bottom and show while the pointer is over
        # the element; they take a row of their own unless only the circle
        # is shown
        bs = min(16.0, max(10.0, (y1 - y0) * 0.1))
        mid = (x0 + x1) * 0.5
        g["hold"] = (mid - bs - 1.0, y0, mid - 1.0, y0 + bs)
        g["home"] = (mid + 1.0, y0, mid + 1.0 + bs, y0 + bs)
        if not hide:
            y0 += bs + 2.0
    W, H = max(1.0, x1 - x0), max(1.0, y1 - y0)
    gap = 4.0
    nbar = 4 if m.col_use_alpha else 3
    if view == "WHEEL":
        sh = min(18.0, H * 0.14)
        top = y0
        if not eye:
            g["swatch"] = (x0, y0, x1, y0 + sh)
            top = y0 + sh + gap
        r = max(4.0, min(W, y1 - top) * 0.5)
        g["wheel"] = ((x0 + x1) * 0.5, top + (y1 - top) * 0.5, r)
    elif view == "SIMPLE":
        sh = min(18.0, H * 0.14)
        top = y0
        if not eye:
            g["swatch"] = (x0, y0, x1, y0 + sh)
            top = y0 + sh + gap
        sw = max(8.0, min(16.0, W * 0.1))
        d = max(8.0, min(y1 - top, W - sw - gap))
        gx = x0 + (W - (d + gap + sw)) * 0.5
        g["wheel"] = (gx + d * 0.5, top + (y1 - top) * 0.5, d * 0.5)
        cy = g["wheel"][1]
        g["strip"] = (gx + d + gap, cy - d * 0.5, gx + d + gap + sw,
                      cy + d * 0.5)
    elif view == "BARS":
        bh = (H - gap * 0.75 * (nbar - 1)) / nbar
        g["bars"] = [(i, (x0, y1 - (i + 1) * bh - i * gap * 0.75,
                          x1, y1 - i * (bh + gap * 0.75)))
                     for i in range(nbar)]
    else:                                            # ADVANCED
        lw = W * 0.46
        sw = max(8.0, min(14.0, lw * 0.1))
        d = max(8.0, min(H, lw - sw - gap))
        cy = (y0 + y1) * 0.5
        g["wheel"] = (x0 + d * 0.5, cy, d * 0.5)
        g["strip"] = (x0 + d + gap, cy - d * 0.5, x0 + d + gap + sw,
                      cy + d * 0.5)
        rx0 = x0 + lw + gap
        rows = 2 + nbar                  # tabs, bars, hex
        rh = (H - gap * 0.75 * (rows - 1)) / rows
        yy = y1
        tw = (x1 - rx0 - rh - 2.0) / 3.0
        g["tabs"] = [(mod, (rx0 + j * tw, yy - rh, rx0 + (j + 1) * tw - 1.0,
                            yy))
                     for j, mod in enumerate(colors.MODELS)]
        g["eyebtn"] = (x1 - rh, yy - rh, x1, yy)        # the Eyedropper switch
        yy -= rh + gap * 0.75
        bars = []
        for i in range(nbar):
            bars.append((i, (rx0, yy - rh, x1, yy)))
            yy -= rh + gap * 0.75
        g["bars"] = bars
        if eye:
            g["hex"] = (rx0, yy - rh, x1, yy)
        else:
            g["swatch"] = (rx0, yy - rh, rx0 + rh, yy)
            g["hex"] = (rx0 + rh + 2.0, yy - rh, x1, yy)
    return g


def _inside(rect, px, py):
    return rect[0] <= px <= rect[2] and rect[1] <= py <= rect[3]


def hit(e, m, px, py):
    """The part of the element at (px, py): ("WHEEL",), ("STRIP",),
    ("BAR", i), ("TAB", model), ("HEX",) or None."""
    g = geom(e, m)
    if g["eye"]:                        # the whole element is dragged
        for name in ("hold", "home"):
            if _inside(g[name], px, py):
                return (name.upper(),)
        if "eyebtn" in g and _inside(g["eyebtn"], px, py):
            return ("EYETOG",)
        for mod, rect in g.get("tabs", ()):
            if _inside(rect, px, py):
                return ("TAB", mod)
        return ("EYE",)
    if "wheel" in g:
        cx, cy, r = g["wheel"]
        if math.hypot(px - cx, py - cy) <= r + 2.0:
            return ("WHEEL",)
    if "strip" in g and _inside(g["strip"], px, py):
        return ("STRIP",)
    for i, rect in g.get("bars", ()):
        if _inside(rect, px, py):
            return ("BAR", i)
    for mod, rect in g.get("tabs", ()):
        if _inside(rect, px, py):
            return ("TAB", mod)
    if "eyebtn" in g and _inside(g["eyebtn"], px, py):
        return ("EYETOG",)
    if "hex" in g and _inside(g["hex"], px, py):
        return ("HEX",)
    return None


def bar_model(e, m):
    """The bars (and the tabs of the Advanced look) show the mapping's own
    model, so the element and the mapping always agree."""
    return m.col_model


def apply_drag(e, m, part, px, py, st):
    """Change the colour for a drag that is now at (px, py). `st` holds what
    the drag began with."""
    g = geom(e, m)
    kind = part[0]
    if kind == "WHEEL":
        cx, cy, r = g["wheel"]
        h0, s0, v0 = hsv_of(m)
        if st.get("shift"):
            v = max(0.0, min(1.0, st["v0"] + (py - st["py0"]) / (r * 2.0)))
            set_hsv(m, h0, s0, v)
            return
        dx, dy = px - cx, py - cy
        s = min(1.0, math.hypot(dx, dy) / r)
        h = (math.atan2(dy, dx) / (2 * math.pi)) % 1.0
        if s <= 1e-4:
            h = h0
        set_hsv(m, h, s, v0)
    elif kind == "STRIP":
        x0, y0, x1, y1 = g["strip"]
        h, s, _v = hsv_of(m)
        set_hsv(m, h, s, max(0.0, min(1.0, (py - y0) / max(1e-6, y1 - y0))))
    elif kind == "BAR":
        i = part[1]
        rect = dict(g["bars"])[i]
        t = max(0.0, min(1.0, (px - rect[0]) / max(1e-6, rect[2] - rect[0])))
        if i == 3:
            m.col_alpha = t
        else:
            set_comp(m, bar_model(e, m), i, t)


# ---- drawing ---------------------------------------------------------------

def _smooth():
    sh = _sm.get("s")
    if sh is None:
        for n in ("SMOOTH_COLOR", "2D_SMOOTH_COLOR"):
            try:
                sh = gpu.shader.from_builtin(n)
                break
            except Exception:  # noqa: BLE001
                continue
        _sm["s"] = sh
    return sh


def _tris(reg, pts, cols):
    """Triangles with a colour at each corner (element frame points)."""
    if not pts:
        return
    sh = _smooth()
    batch = batch_for_shader(sh, "TRIS", {"pos": [reg(*p) for p in pts],
                                          "color": cols})
    sh.bind()
    batch.draw(sh)


def _grad_rect(reg, rect, stops, k, horizontal=True):
    """A rectangle filled with a colour ramp: `stops` is a list of rgb."""
    x0, y0, x1, y1 = rect
    n = len(stops) - 1
    pts, cols = [], []
    for j in range(n):
        t0, t1 = j / n, (j + 1) / n
        if horizontal:
            a, b = x0 + (x1 - x0) * t0, x0 + (x1 - x0) * t1
            quad = [(a, y0), (b, y0), (b, y1), (a, y1)]
        else:
            a, b = y0 + (y1 - y0) * t0, y0 + (y1 - y0) * t1
            quad = [(x0, a), (x1, a), (x1, b), (x0, b)]
        c0, c1 = (*stops[j], k), (*stops[j + 1], k)
        qc = ([c0, c1, c1, c0] if horizontal else [c0, c0, c1, c1])
        for tri in ((0, 1, 2), (0, 2, 3)):
            for q in tri:
                pts.append(quad[q])
                cols.append(qc[q])
    _tris(reg, pts, cols)


def _wheel(reg, cx, cy, r, k, v):
    """The hue / saturation disc, dimmed by the value (never fully dark, so
    the hues stay visible). The dimming is in the colours themselves."""
    segs, rings = 60, 6
    f = 0.25 + 0.75 * max(0.0, min(1.0, v))
    pts, cols = [], []
    for j in range(segs):
        a0 = 2 * math.pi * j / segs
        a1 = 2 * math.pi * (j + 1) / segs
        h0, h1 = j / segs, (j + 1) / segs
        for i in range(rings):
            r0, r1 = r * i / rings, r * (i + 1) / rings
            s0, s1 = i / rings, (i + 1) / rings
            p = [(cx + r0 * math.cos(a0), cy + r0 * math.sin(a0)),
                 (cx + r1 * math.cos(a0), cy + r1 * math.sin(a0)),
                 (cx + r1 * math.cos(a1), cy + r1 * math.sin(a1)),
                 (cx + r0 * math.cos(a1), cy + r0 * math.sin(a1))]
            c = [colorsys.hsv_to_rgb(h0, s0, f),
                 colorsys.hsv_to_rgb(h0, s1, f),
                 colorsys.hsv_to_rgb(h1, s1, f),
                 colorsys.hsv_to_rgb(h1, s0, f)]
            for tri in ((0, 1, 2), (0, 2, 3)):
                for q in tri:
                    pts.append(p[q])
                    cols.append((*c[q], k))
    _tris(reg, pts, cols)


def _hovered(s, e):
    """Is the pointer over this element (its buttons show then)?"""
    i = _V()._over["idx"]
    items = getattr(s, "vis_elems", None)
    try:
        return items is not None and 0 <= i < len(items) and items[i] == e
    except Exception:  # noqa: BLE001
        return False


def _poly_dot(reg, V, cx, cy, r, col, n=16):
    pts = [reg(cx + r * math.cos(2 * math.pi * j / n),
               cy + r * math.sin(2 * math.pi * j / n)) for j in range(n)]
    V._fan([reg(cx, cy)] + pts + [pts[0]], col)


def hole_radius(rad):
    """The see-through circle of an Eyedropper; the ring around it shows the
    colour."""
    return rad - max(3.0, rad * 0.12)


_NSEG = 192


def _circle(cx, cy, r, n=_NSEG):
    return [(cx + r * math.cos(2 * math.pi * j / n),
             cy + r * math.sin(2 * math.pi * j / n)) for j in range(n)]


def _annulus(reg, cx, cy, r0, r1, col):
    """A ring of colour between two radii."""
    a, b = _circle(cx, cy, r0), _circle(cx, cy, r1)
    n = len(a)
    pts, cols = [], []
    for j in range(n):
        j2 = (j + 1) % n
        for p in (a[j], b[j], b[j2], a[j], b[j2], a[j2]):
            pts.append(p)
            cols.append(col)
    _tris(reg, pts, cols)


def _densify(poly, cx, cy, ang, step=2 * math.pi / 120):
    """Add points along the long sides of a polygon so that no two neighbours
    are more than `step` apart as seen from (cx, cy). The triangles that
    join it to the hole then stay in a thin wedge, clear of the hole."""
    out = []
    n = len(poly)
    for i in range(n):
        p, q = poly[i], poly[(i + 1) % n]
        out.append(p)
        d = (ang(q) - ang(p)) % (2 * math.pi)
        parts = int(math.ceil(d / step))
        if parts < 2:
            continue
        dx, dy = q[0] - p[0], q[1] - p[1]
        a0 = ang(p)
        for j in range(1, parts):
            a = a0 + d * j / parts
            rx, ry = math.cos(a), math.sin(a)
            den = dx * ry - dy * rx
            if abs(den) < 1e-12:
                continue
            t = ((cx - p[0]) * ry - (cy - p[1]) * rx) / den
            out.append((p[0] + dx * t, p[1] + dy * t))
    return out


def _with_hole(reg, outer, cx, cy, hr, col):
    """The polygon `outer` (convex, counter-clockwise) with a round hole
    centred inside it, as one set of triangles."""
    two_pi = 2 * math.pi

    def ang(p):
        a = math.atan2(p[1] - cy, p[0] - cx)
        return a + two_pi if a < 0 else a

    outer = _densify(outer, cx, cy, ang)
    inner = _circle(cx, cy, hr)
    events = [(ang(p), 0, k) for k, p in enumerate(outer)]
    events += [(ang(p), 1, k) for k, p in enumerate(inner)]
    events.sort()
    co = max(range(len(outer)), key=lambda k: ang(outer[k]))
    ci = len(inner) - 1
    pts, cols = [], []
    for _a, which, k in events:
        if which == 0:
            tri = (outer[co], inner[ci], outer[k])
            co = k
        else:
            tri = (outer[co], inner[ci], inner[k])
            ci = k
        for p in tri:
            pts.append(p)
            cols.append(col)
    _tris(reg, pts, cols)


def _crosshair(reg, e, cx, cy, hr):
    """The crosshair, as a negative of what is behind it. Its lines are one
    pixel wide and its gap a few pixels, whatever the zoom: it is built in
    screen space."""
    import gpu
    V = _V()
    ox, oy = reg(cx, cy)
    ax, ay = reg(cx + 1.0, cy)
    bx, by = reg(cx, cy + 1.0)
    ul = math.hypot(ax - ox, ay - oy) or 1.0
    vl = math.hypot(bx - ox, by - oy) or 1.0
    ux, uy = (ax - ox) / ul, (ay - oy) / ul
    vx, vy = (bx - ox) / vl, (by - oy) / vl
    tol = max(0.0, getattr(e, "eye_tol", 0.0)) * ul
    gap = 3.0 + tol
    reach = hr * ul * 0.9
    pts = []

    def quad(p0, p1, nx, ny, hw):
        q = [(p0[0] - nx * hw, p0[1] - ny * hw),
             (p1[0] - nx * hw, p1[1] - ny * hw),
             (p1[0] + nx * hw, p1[1] + ny * hw),
             (p0[0] + nx * hw, p0[1] + ny * hw)]
        for i in (0, 1, 2, 0, 2, 3):
            pts.append(q[i])

    if reach > gap:
        for (dx, dy) in ((ux, uy), (vx, vy)):
            for sgn in (1.0, -1.0):
                quad((ox + sgn * dx * gap, oy + sgn * dy * gap),
                     (ox + sgn * dx * reach, oy + sgn * dy * reach),
                     -dy, dx, 0.5)
    if tol > 0.0:                                   # the area it averages
        n = 72
        ring = [(ox + (tol) * math.cos(2 * math.pi * j / n),
                 oy + (tol) * math.sin(2 * math.pi * j / n))
                for j in range(n)]
        for j in range(n):
            p0, p1 = ring[j], ring[(j + 1) % n]
            nx, ny = p0[0] - ox, p0[1] - oy
            nl = math.hypot(nx, ny) or 1.0
            quad(p0, p1, nx / nl, ny / nl, 0.5)
    if not pts:
        return
    white = (1.0, 1.0, 1.0, 1.0)
    gpu.state.blend_set("INVERT")
    try:
        _tris(lambda x, y: (x, y), pts, [white] * len(pts))
    finally:
        gpu.state.blend_set("ALPHA")


def _bands(reg, x, y, w, h, r, hole, col):
    """A rounded rectangle with a round hole, drawn as thin horizontal
    bands (one batch)."""
    cx, cy, rad = hole
    n = max(8, min(200, int(h / 1.5)))
    pts, cols = [], []

    def inset(yy):
        d = min(yy - y, y + h - yy)
        if d >= r or r <= 0:
            return 0.0
        return r - math.sqrt(max(0.0, r * r - (r - d) ** 2))

    for j in range(n):
        ya, yb = y + h * j / n, y + h * (j + 1) / n
        ins = max(inset(ya), inset(yb))
        x0, x1 = x + ins, x + w - ins
        spans = [(x0, x1)]
        far = max(abs(ya - cy), abs(yb - cy))          # keeps a sliver, not a gap
        if far < rad:
            half = math.sqrt(rad * rad - far * far)
            spans = [(x0, min(x1, cx - half)), (max(x0, cx + half), x1)]
        for a, b in spans:
            if b - a <= 0.0:
                continue
            q = [(a, ya), (b, ya), (b, yb), (a, yb)]
            for tri in ((0, 1, 2), (0, 2, 3)):
                for i in tri:
                    pts.append(q[i])
                    cols.append(col)
    _tris(reg, pts, cols)


def _ring(reg, cx, cy, r, col, w=1.5):
    V = _V()
    n = 20
    outer = [reg(cx + (r + w) * math.cos(2 * math.pi * j / n),
                 cy + (r + w) * math.sin(2 * math.pi * j / n))
             for j in range(n)]
    inner = [reg(cx + r * math.cos(2 * math.pi * j / n),
                 cy + r * math.sin(2 * math.pi * j / n)) for j in range(n)]
    for j in range(n):
        j2 = (j + 1) % n
        V._fan([inner[j], outer[j], outer[j2], inner[j2]], col)


def _lum(c):
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]


def _txt(reg, V, x, y, txt, size, k, bg, align="mid"):
    """Text in black or white, whichever reads better on the colour `bg`,
    with a thin shadow of the other one; it is centred on (x, y), or starts
    ("left") or ends ("right") at x."""
    import blf
    dark = _lum(bg) > 0.5
    col = (0.04, 0.04, 0.05) if dark else (1.0, 1.0, 1.0)
    sh = (1.0, 1.0, 1.0) if dark else (0.0, 0.0, 0.0)
    px, py = reg(x, y)
    blf.size(0, size)
    w = blf.dimensions(0, txt)[0]
    left = px if align == "left" else px - w if align == "right" \
        else px - w * 0.5
    for dx, dy, c, a in ((1, -1, sh, 0.55), (0, 0, col, 1.0)):
        V._text_mid_left(left + dx, py + dy, txt, (*c, a * k), size)


def _fit_size(reg, texts, w, h, hfrac=0.62, wfrac=0.9):
    """The biggest text size at which every string fits a box w by h (element
    units), looked at on screen."""
    import blf
    a = reg(0.0, 0.0)
    sw = math.hypot(*(p - q for p, q in zip(reg(w, 0.0), a)))
    sh = math.hypot(*(p - q for p, q in zip(reg(0.0, h), a)))
    size = sh * hfrac
    blf.size(0, 10.0)
    for t in texts:
        wt = blf.dimensions(0, t)[0] if t else 0.0
        if wt > 0.0:
            size = min(size, 10.0 * sw * wfrac / wt)
    return max(5.0, size)


def _bar_stops(m, model, i):
    cur = list(comps(m, model))
    n = 13
    out = []
    for j in range(n):
        v = list(cur)
        v[i] = j / (n - 1)
        out.append(colors.to_rgb(model, *v))
    return out


def draw(sc, s, e, m, reg, k):
    """Draw the Color Picker element."""
    from . import widgets as W
    V = _V()
    fill, edge = V._elem_colors(e, 0.0)
    r = min(e.h * 0.1, 9.0)
    pad = 1.5
    g = geom(e, m)
    if g["hide"]:
        pass                            # only the circle is drawn
    elif g["eye"] and "wheel" in g:
        # the circle of an Eyedropper is a window onto what is behind it
        cx0, cy0, rad0 = g["wheel"]
        hr = hole_radius(rad0)
        _with_hole(reg, W.rrect(e.x, e.y, e.w, e.h, r, 10), cx0, cy0, hr,
                   (*edge, k))
        _with_hole(reg, W.rrect(e.x + pad, e.y + pad, e.w - 2 * pad,
                                e.h - 2 * pad, max(0.0, r - pad), 10),
                   cx0, cy0, hr, (*fill, k))
    else:
        W._poly(reg, W.rrect(e.x, e.y, e.w, e.h, r), (*edge, k))
        W._poly(reg, W.rrect(e.x + pad, e.y + pad, e.w - 2 * pad,
                             e.h - 2 * pad, max(0.0, r - pad)), (*fill, k))
    h, sat, val = hsv_of(m)
    rgb = rgb_of(m)
    if "label" in g:
        x0, y0, x1, y1 = g["label"]
        size = _fit_size(reg, [e.name], x1 - x0, y1 - y0, 0.7)
        _txt(reg, V, (x0 + x1) * 0.5, (y0 + y1) * 0.5, e.name, size, k,
             fill)
    if "wheel" in g and g["eye"]:
        cx, cy, rad = g["wheel"]
        hr = hole_radius(rad)
        _annulus(reg, cx, cy, hr, rad, (*rgb, k))      # the colour it holds
        _crosshair(reg, e, cx, cy, hr)
    elif "wheel" in g:
        cx, cy, rad = g["wheel"]
        _wheel(reg, cx, cy, rad, k, val)
        mx = cx + rad * sat * math.cos(h * 2 * math.pi)
        my = cy + rad * sat * math.sin(h * 2 * math.pi)
        _ring(reg, mx, my, 4.0, (0.0, 0.0, 0.0, k), 1.6)
        _ring(reg, mx, my, 2.6, (1.0, 1.0, 1.0, k), 1.2)
    if g["eye"] and _hovered(s, e):
        x0, y0, x1, y1 = g["hold"]
        on = m.col_eye_hold
        V._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)],
               (0.34, 0.45, 0.62, k) if on else (0.22, 0.22, 0.25, k))
        bw = (x1 - x0) * 0.2
        for bx in ((x0 + x1) * 0.5 - bw * 1.5, (x0 + x1) * 0.5 + bw * 0.5):
            V._fan([reg(bx, y0 + (y1 - y0) * 0.25),
                    reg(bx + bw, y0 + (y1 - y0) * 0.25),
                    reg(bx + bw, y1 - (y1 - y0) * 0.25),
                    reg(bx, y1 - (y1 - y0) * 0.25)], (1, 1, 1, k))
        x0, y0, x1, y1 = g["home"]
        V._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)],
               (0.22, 0.22, 0.25, k))
        w_, h_ = x1 - x0, y1 - y0
        V._fan([reg(x0 + w_ * 0.15, y0 + h_ * 0.5),
                reg(x0 + w_ * 0.85, y0 + h_ * 0.5),
                reg(x0 + w_ * 0.5, y0 + h_ * 0.85)], (1, 1, 1, k))
        V._fan([reg(x0 + w_ * 0.25, y0 + h_ * 0.15),
                reg(x0 + w_ * 0.75, y0 + h_ * 0.15),
                reg(x0 + w_ * 0.75, y0 + h_ * 0.5),
                reg(x0 + w_ * 0.25, y0 + h_ * 0.5)], (1, 1, 1, k))
    if "strip" in g:
        rect = g["strip"]
        top = colorsys.hsv_to_rgb(h, sat, 1.0)
        _grad_rect(reg, rect, [(0.0, 0.0, 0.0), top], k, horizontal=False)
        y = rect[1] + (rect[3] - rect[1]) * val
        V._fan([reg(rect[0] - 1.5, y - 1.5), reg(rect[2] + 1.5, y - 1.5),
                reg(rect[2] + 1.5, y + 1.5), reg(rect[0] - 1.5, y + 1.5)],
               (1.0, 1.0, 1.0, k))
    if "swatch" in g:
        x0, y0, x1, y1 = g["swatch"]
        V._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)],
               (*rgb, k))
        if m.col_use_alpha and m.col_alpha < 0.999:
            V._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)],
                   (0.3, 0.3, 0.3, (1.0 - m.col_alpha) * k))
    if g.get("tabs"):
        r0 = g["tabs"][0][1]
        tsize = _fit_size(reg, list(colors.MODELS), r0[2] - r0[0],
                          r0[3] - r0[1], 0.6, 0.85)
    for mod, rect in g.get("tabs", ()):
        on = mod == m.col_model
        x0, y0, x1, y1 = rect
        tcol = (0.34, 0.45, 0.62) if on else (0.22, 0.22, 0.25)
        V._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)],
               (*tcol, k))
        _txt(reg, V, (x0 + x1) * 0.5, (y0 + y1) * 0.5, mod, tsize, k, tcol)
    if "eyebtn" in g:
        x0, y0, x1, y1 = g["eyebtn"]
        V._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)],
               (0.34, 0.45, 0.62, k) if m.col_eye else (0.22, 0.22, 0.25, k))
        ecx, ecy, er = (x0 + x1) * 0.5, (y0 + y1) * 0.5, (x1 - x0) * 0.3
        _ring(reg, ecx, ecy, er, (1.0, 1.0, 1.0, k), 1.2)
        _poly_dot(reg, V, ecx, ecy, (x1 - x0) * 0.09, (1.0, 1.0, 1.0, k))
    if "bars" in g:
        mod = bar_model(e, m)
        tags = colors.TAGS[mod] + ("A",)
        cur = comps(m, mod)
        b0 = g["bars"][0][1]
        bsize = min(_fit_size(reg, list(tags), (b0[2] - b0[0]) * 0.3,
                              b0[3] - b0[1], 0.6, 0.85),
                    _fit_size(reg, ["0.00"], (b0[2] - b0[0]) * 0.4,
                              b0[3] - b0[1], 0.6, 0.85))
        for i, rect in g["bars"]:
            x0, y0, x1, y1 = rect
            if i == 3:
                stops = [rgb, rgb]
                tcur = m.col_alpha
            else:
                stops = _bar_stops(m, mod, i)
                tcur = cur[i]
            _grad_rect(reg, rect, stops, k)
            xm = x0 + (x1 - x0) * tcur
            V._fan([reg(xm - 1.2, y0), reg(xm + 1.2, y0),
                    reg(xm + 1.2, y1), reg(xm - 1.2, y1)],
                   (1.0, 1.0, 1.0, k))
            ym = (y0 + y1) * 0.5
            _txt(reg, V, x0 + 4.0, ym, tags[i], bsize, k, stops[0], "left")
            _txt(reg, V, x1 - 4.0, ym, "%.2f" % tcur, bsize, k,
                 stops[-2] if len(stops) > 2 else stops[-1], "right")
    if "hex" in g:
        x0, y0, x1, y1 = g["hex"]
        editing = hexedit["on"] and hexedit["map"] == m.name
        V._fan([reg(x0, y0), reg(x1, y0), reg(x1, y1), reg(x0, y1)],
               (0.12, 0.12, 0.14, k))
        txt = hexedit["buf"] if editing else colors.hex_of(*rgb)
        size = _fit_size(reg, ["#FFFFFF", txt], x1 - x0, y1 - y0, 0.6, 0.9)
        ym = (y0 + y1) * 0.5
        _txt(reg, V, (x0 + x1) * 0.5, ym, txt or " ", size, k,
             (0.12, 0.12, 0.14))
        if editing:
            import blf
            px, py = reg((x0 + x1) * 0.5, ym)
            blf.size(0, size)
            left = px - blf.dimensions(0, txt)[0] * 0.5
            cx_ = left + blf.dimensions(0, txt[:hexedit["cur"]])[0]
            V._quad(cx_, py - size * 0.7, cx_ + 1.5, py + size * 0.7,
                    (1.0, 1.0, 1.0, k))


# ---- clicking ------------------------------------------------------------

def begin(op, context, event, sc, s, i, m, px, py):
    """A click on a Color Picker element of a locked layout (or with Alt)."""
    e = s.vis_elems[i]
    part = hit(e, m, px, py)
    if part is None:
        return {"FINISHED"}
    if part[0] == "HOLD":
        m.col_eye_hold = not m.col_eye_hold
        context.area.tag_redraw()
        return {"FINISHED"}
    if part[0] == "HOME":
        go_home(e, m)
        context.area.tag_redraw()
        return {"FINISHED"}
    if part[0] == "EYE":
        if not e.eye_home_set:
            set_home(e)
        v2d = _zv(context.region)
        op._mode = "EYEDRAG"
        op._idx = i
        op._nm = m.name
        op._m0 = tuple(v2d.region_to_view(event.mouse_region_x,
                                          event.mouse_region_y))
        op._e0 = (e.x, e.y)
        context.window_manager.modal_handler_add(op)
        return {"RUNNING_MODAL"}
    if part[0] == "TAB":
        m.col_model = part[1]           # the colour keeps its look
        context.area.tag_redraw()
        return {"FINISHED"}
    if part[0] == "EYETOG":
        m.col_eye = not m.col_eye
        context.area.tag_redraw()
        return {"FINISHED"}
    op._idx = i
    op._nm = m.name
    if part[0] == "HEX":
        buf = colors.hex_of(*rgb_of(m))
        hexedit.update(on=True, map=m.name, buf=buf, cur=len(buf),
                       fresh=True)
        op._mode = "COLEDIT"
    else:
        op._mode = "COLDRAG"
        op._part = part
        op._st = {"shift": bool(event.shift), "v0": hsv_of(m)[2],
                  "py0": py,
                  "saved": (m.col_1, m.col_2, m.col_3, m.col_alpha)}
        apply_drag(e, m, part, px, py, op._st)
    context.window_manager.modal_handler_add(op)
    context.area.tag_redraw()
    return {"RUNNING_MODAL"}


def end_edit(context):
    hexedit.update(on=False, map="", buf="", cur=0, fresh=False)
    if context.area is not None:
        context.area.tag_redraw()


def modal(op, context, event):
    V = _V()
    s = V._cfg(context.scene)
    m = s.mappings.get(op._nm)
    if m is None or op._idx >= len(s.vis_elems):
        end_edit(context)
        return {"CANCELLED"}
    e = s.vis_elems[op._idx]
    if op._mode == "COLEDIT":
        return _hex_modal(op, context, event, s, e, m)
    if op._mode == "EYEDRAG":
        if event.type in {"ESC", "RIGHTMOUSE"}:
            e.x, e.y = op._e0
            _want.add(m.name)
            context.area.tag_redraw()
            return {"CANCELLED"}
        if event.type == "MOUSEMOVE":
            vx, vy = _zv(context.region).region_to_view(
                event.mouse_region_x, event.mouse_region_y)
            e.x, e.y = eye_clamp(s, e, m, op._e0[0] + vx - op._m0[0],
                                 op._e0[1] + vy - op._m0[1])
            _want.add(m.name)
            context.area.tag_redraw()
        elif event.type == "LEFTMOUSE" and event.value == "RELEASE":
            _want.add(m.name)
            context.area.tag_redraw()
            return {"FINISHED"}
        return {"RUNNING_MODAL"}
    if event.type in {"ESC", "RIGHTMOUSE"}:
        m.col_1, m.col_2, m.col_3, m.col_alpha = op._st["saved"]
        context.area.tag_redraw()
        return {"CANCELLED"}
    if event.type == "MOUSEMOVE":
        vx, vy = _zv(context.region).region_to_view(
            event.mouse_region_x, event.mouse_region_y)
        px, py = V._xf_inv(e, vx, vy)
        apply_drag(e, m, op._part, px, py, op._st)
        context.area.tag_redraw()
    elif event.type == "LEFTMOUSE" and event.value == "RELEASE":
        return {"FINISHED"}
    return {"RUNNING_MODAL"}


_HEX_CHARS = set("0123456789abcdefABCDEF#")


def _commit_hex(m):
    rgb = colors.parse_hex(hexedit["buf"])
    if rgb is not None:
        set_rgb(m, *rgb)


def _hex_modal(op, context, event, s, e, m):
    V = _V()
    if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE", "MIDDLEMOUSE",
                      "WHEELUPMOUSE", "WHEELDOWNMOUSE", "TRACKPADPAN",
                      "TRACKPADZOOM"}:
        return {"PASS_THROUGH"}
    if event.type in {"LEFTMOUSE", "RIGHTMOUSE"}:
        if event.value == "PRESS":
            v2d = _zv(context.region)
            ax, ay = v2d.view_to_region(e.x, e.y, clip=False)
            bx, by = v2d.view_to_region(e.x + e.w, e.y + e.h, clip=False)
            mx, my = event.mouse_region_x, event.mouse_region_y
            if not (min(ax, bx) <= mx <= max(ax, bx)
                    and min(ay, by) <= my <= max(ay, by)):
                _commit_hex(m)
                end_edit(context)
                return {"FINISHED"}
        return {"RUNNING_MODAL"}
    if event.value != "PRESS":
        return {"RUNNING_MODAL"}
    ch = event.unicode or ""
    if ch and ch not in _HEX_CHARS and not event.ctrl:
        return {"RUNNING_MODAL"}
    if hexedit["fresh"] and ((ch and not event.ctrl)
                             or event.type == "BACK_SPACE"):
        hexedit.update(buf="", cur=0, fresh=False)
        if event.type == "BACK_SPACE":
            ch = ""
    elif event.type in {"LEFT_ARROW", "RIGHT_ARROW", "HOME", "END", "DEL"}:
        hexedit["fresh"] = False
    buf, cur, action = V._edit_key(
        hexedit["buf"], hexedit["cur"], event.type, ch, event.ctrl, False,
        context.window_manager.clipboard)
    hexedit["buf"], hexedit["cur"] = buf, cur
    if action == "COMMIT":
        _commit_hex(m)
    if action:
        end_edit(context)
        return {"FINISHED" if action == "COMMIT" else "CANCELLED"}
    context.area.tag_redraw()
    return {"RUNNING_MODAL"}


# ---- the Eyedropper: home, travel limits, picture lock --------------------

def set_home(e):
    e.eye_hx, e.eye_hy = e.x, e.y
    e.eye_home_set = True


_want = set()       # Eyedroppers (by mapping name) that have just been moved


def request_for(s, elems):
    """Elements that were just moved with the mouse: the Eyedroppers among
    them read the colour at their new place."""
    for x in elems:
        if x.kind == "INPUT" and x.mapping:
            m = s.mappings.get(x.mapping)
            if m is not None and m.source == "COLOR" and m.col_eye:
                _want.add(m.name)


def go_home(e, m=None):
    """Send the Eyedropper back to its home (the first place it was dragged
    from, or the one set with Set Home)."""
    if e.eye_home_set:
        e.x, e.y = e.eye_hx, e.eye_hy
        if m is not None:
            _want.add(m.name)
    return e.eye_home_set


def pic_of(s, e):
    """The picture element an Eyedropper is locked to, or None."""
    if not (e.eye_lock_pic and e.eye_pic_eid):
        return None
    for o in s.vis_elems:
        if o.eid == e.eye_pic_eid and o.kind == "IMAGE" and o.tab == e.tab:
            return o
    return None


def eye_clamp(s, e, m, x, y):
    """Where the element may go: inside its travel limits (from home) and,
    when locked to a picture, with the crosshair inside that picture."""
    if not e.eye_unlimited and e.eye_home_set:
        x = min(max(x, e.eye_hx - e.eye_l), e.eye_hx + e.eye_r)
        y = min(max(y, e.eye_hy - e.eye_d), e.eye_hy + e.eye_u)
    pic = pic_of(s, e)
    if pic is not None:
        cx, cy, _r = geom(e, m)["wheel"]
        ox, oy = cx - e.x, cy - e.y
        x = min(max(x, pic.x - ox), pic.x + pic.w - ox)
        y = min(max(y, pic.y - oy), pic.y + pic.h - oy)
    return x, y


def eyes_of(s, uid):
    """[(index, element, mapping)] of the Eyedropper elements of a tab."""
    V = _V()
    out = []
    for ei, e in enumerate(s.vis_elems):
        if (e.tab == uid and e.visible and e.kind == "INPUT" and e.mapping
                and V._elem_visible(s, e)):
            m = s.mappings.get(e.mapping)
            if m is not None and m.source == "COLOR" and m.col_eye:
                out.append((ei, e, m))
    return out


_off = {}
_last = {}
_SAMPLE = 8                 # the size of the tiny image the view is drawn in




def average(rows, left, bottom, px, py, rpx):
    """The colour at region point (px, py) from a block of pixels (rows from
    the bottom, each a list of rgba) whose lower left corner is at (left,
    bottom). Radius 0: the one pixel that holds the point; else the mean of
    the pixels whose centres are within `rpx` of it."""
    if rpx <= 0.0:
        i, j = int(math.floor(px - left)), int(math.floor(py - bottom))
        v = rows[j][i]
        return (float(v[0]), float(v[1]), float(v[2]))
    tr = tg = tb = 0.0
    n = 0
    j0 = max(0, int(math.floor(py - rpx - bottom)))
    j1 = min(len(rows) - 1, int(math.ceil(py + rpx - bottom)))
    for j in range(j0, j1 + 1):
        row = rows[j]
        i0 = max(0, int(math.floor(px - rpx - left)))
        i1 = min(len(row) - 1, int(math.ceil(px + rpx - left)))
        for i in range(i0, i1 + 1):
            if math.hypot(left + i + 0.5 - px, bottom + j + 0.5 - py) <= rpx:
                v = row[i]
                tr, tg, tb = tr + v[0], tg + v[1], tb + v[2]
                n += 1
    if not n:                           # a radius too small to hold a pixel
        return average(rows, left, bottom, px, py, 0.0)
    return (tr / n, tg / n, tb / n)


def _read_pixel(sc, s, e, m, v2d, uid, px, py, eyes):
    """Draw the tab (without Eyedroppers, or only the locked picture) into a
    small image around region point (px, py) and read the colour there: the
    one pixel under it, or the mean over the tolerance circle."""
    import mathutils
    V = _V()
    scale = abs(v2d.view_to_region(1.0, 0.0, clip=False)[0]
                - v2d.view_to_region(0.0, 0.0, clip=False)[0])
    rpx = max(0.0, getattr(e, "eye_tol", 0.0)) * scale
    n = int(min(128, max(_SAMPLE, 2 * math.ceil(rpx) + 4)))
    n += n % 2
    off = _off.get(n)
    if off is None:
        off = _off[n] = gpu.types.GPUOffScreen(n, n)
    half = n // 2
    left, bottom = math.floor(px) - half, math.floor(py) - half
    right, top = left + n, bottom + n
    proj = mathutils.Matrix(((2.0 / n, 0, 0, -(right + left) / n),
                             (0, 2.0 / n, 0, -(top + bottom) / n),
                             (0, 0, -1, 0), (0, 0, 0, 1)))
    pic = pic_of(s, e)
    skip = {ei for ei, _x, _m in eyes}
    with off.bind():
        fb = gpu.state.active_framebuffer_get()
        fb.clear(color=(0.105, 0.105, 0.115, 1.0))
        with gpu.matrix.push_pop():
            with gpu.matrix.push_pop_projection():
                gpu.matrix.load_identity()
                gpu.matrix.load_projection_matrix(proj)
                gpu.state.blend_set("ALPHA")
                for xi, x in enumerate(s.vis_elems):
                    if x.tab != uid or not x.visible:
                        continue
                    if pic is not None:
                        if x.eid != pic.eid:
                            continue
                    elif xi in skip or not V._elem_visible(s, x):
                        continue
                    V._draw_elem(sc, s, x, v2d, False, False)
        buf = fb.read_color(0, 0, n, n, 4, 0, "FLOAT")
    rows = buf.to_list() if hasattr(buf, "to_list") else buf
    return average(rows, left, bottom, px, py, rpx)


def sample_all(sc, s, v2d, w, h, uid):
    """Called as the view is drawn: read the colour under the crosshair of
    each Eyedropper that has just been moved (with the cursor, or sent
    home) and is showing (on this tab and bank, inside the view, not on
    Hold). Zooming, panning and changes in what is behind it do not make it
    read again."""
    if _off.get("dead"):
        return
    eyes = eyes_of(s, uid)
    if not eyes:
        return
    V = _V()
    for _ei, e, m in eyes:
        if m.name not in _want:
            continue                    # it reads only when it has been moved
        _want.discard(m.name)
        if m.col_eye_hold:
            continue
        if e.eye_lock_pic and pic_of(s, e) is None:
            continue                    # its picture is gone: hold
        cx, cy, _r = geom(e, m)["wheel"]
        vx, vy = V._xf(e, cx, cy)
        px, py = v2d.view_to_region(vx, vy, clip=False)
        if not (0.0 <= px < w and 0.0 <= py < h):
            continue                    # off screen: stop reading
        key = (sc.name, m.name)
        try:
            rgb = _read_pixel(sc, s, e, m, v2d, uid, px, py, eyes)
        except Exception as ex:  # noqa: BLE001
            _off["dead"] = True
            _rt["vis_err"] = "The Eyedropper cannot read the view: %s" % ex
            return
        _rt["eye"][key] = rgb


class JOYDRIVER_OT_eye(Operator):
    bl_idname = "joydriver.eye"
    bl_label = "Eyedropper"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(
        items=[("HOME", "Return Home", "Send the Eyedropper back to its home"),
               ("SET", "Set Home", "Make the Eyedropper's present place its "
                "home"),
               ("PIC", "Choose Picture", "Pick the picture to lock to")],
        options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        s = _V()._cfg(context.scene)
        return 0 <= s.vis_active_elem < len(s.vis_elems)

    def invoke(self, context, event):
        if self.action != "PIC":
            return self.execute(context)
        s = _V()._cfg(context.scene)
        e = s.vis_elems[s.vis_active_elem]
        pics = [(k, o.name or "Image %d" % (k + 1))
                for k, o in enumerate(s.vis_elems)
                if o.kind == "IMAGE" and o.tab == e.tab]

        def draw_menu(menu, ctx):
            if not pics:
                menu.layout.label(text="This tab has no Image elements")
            for k, name in pics:
                menu.layout.operator("joydriver.eye_pic",
                                     text=name).index = k

        context.window_manager.popup_menu(draw_menu, title="Picture")
        return {"FINISHED"}

    def execute(self, context):
        s = _V()._cfg(context.scene)
        e = s.vis_elems[s.vis_active_elem]
        if self.action == "HOME":
            if not go_home(e, s.mappings.get(e.mapping)):
                self.report({"INFO"}, "No home yet: drag it once or Set Home")
        elif self.action == "SET":
            set_home(e)
        return {"FINISHED"}


class JOYDRIVER_OT_eye_pic(Operator):
    bl_idname = "joydriver.eye_pic"
    bl_label = "Picture"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        V = _V()
        s = V._cfg(context.scene)
        if not (0 <= s.vis_active_elem < len(s.vis_elems)
                and 0 <= self.index < len(s.vis_elems)):
            return {"CANCELLED"}
        pic = s.vis_elems[self.index]
        V._ensure_eid(s, pic)               # an element only gets an id when needed
        s.vis_elems[s.vis_active_elem].eye_pic_eid = pic.eid
        return {"FINISHED"}


class JOYDRIVER_OT_color_hex(Operator):
    bl_idname = "joydriver.color_hex"
    bl_label = "Hex"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(
        items=[("COPY", "Copy Hex", "Copy the colour as a hex code"),
               ("PASTE", "Paste Hex", "Set the colour from a hex code on "
                "the clipboard")],
        options={"HIDDEN", "SKIP_SAVE"})
    mapping: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, properties):
        return ("Copy the colour as a hex code (not a driver)"
                if properties.action == "COPY"
                else "Set the colour from a hex code on the clipboard "
                "(not a driver)")

    def _mapping(self, context):
        s = _V()._cfg(context.scene)
        m = s.mappings.get(self.mapping) if self.mapping else None
        if m is None and 0 <= s.vis_active_elem < len(s.vis_elems):
            m = s.mappings.get(s.vis_elems[s.vis_active_elem].mapping)
        if m is None and 0 <= s.active_index < len(s.mappings):
            m = s.mappings[s.active_index]
        return m if m is not None and m.source == "COLOR" else None

    def execute(self, context):
        m = self._mapping(context)
        if m is None:
            return {"CANCELLED"}
        if self.action == "COPY":
            txt = colors.hex_of(*rgb_of(m))
            context.window_manager.clipboard = txt
            self.report({"INFO"}, "Copied: " + txt)
            return {"FINISHED"}
        if m.col_eye:
            self.report({"WARNING"}, "An Eyedropper reads its colour from "
                        "the view")
            return {"CANCELLED"}
        rgb = colors.parse_hex(context.window_manager.clipboard)
        if rgb is None:
            self.report({"WARNING"}, "The clipboard does not hold a hex "
                        "colour (like #FF8000)")
            return {"CANCELLED"}
        set_rgb(m, *rgb)
        return {"FINISHED"}


def menu_items(layout, name):
    """Copy Hex and Paste Hex, for a right-click menu on a Color Picker."""
    layout.separator()
    op = layout.operator("joydriver.color_hex", text="Copy Hex",
                         icon="COPYDOWN")
    op.action, op.mapping = "COPY", name
    op = layout.operator("joydriver.color_hex", text="Paste Hex",
                         icon="PASTEDOWN")
    op.action, op.mapping = "PASTE", name


classes = (JOYDRIVER_OT_eye, JOYDRIVER_OT_eye_pic, JOYDRIVER_OT_color_hex)
