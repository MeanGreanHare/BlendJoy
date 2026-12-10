# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: colour maths for the Color Picker mapping. Every value runs
0..1 (hue too); a colour is kept in the model the mapping uses."""

import colorsys

MODELS = ("RGB", "HSV", "HSL")
TAGS = {"RGB": ("R", "G", "B"), "HSV": ("H", "S", "V"),
        "HSL": ("H", "S", "L")}
NAMES = {"R": "Red", "G": "Green", "B": "Blue", "H": "Hue",
         "S": "Saturation", "V": "Value", "L": "Lightness", "A": "Alpha"}
ALL_TAGS = ("R", "G", "B", "H", "S", "V", "L", "A")


def _c(v):
    return 0.0 if v < 0.0 else 1.0 if v > 1.0 else float(v)


def to_rgb(model, a, b, c):
    a, b, c = _c(a), _c(b), _c(c)
    if model == "HSV":
        return colorsys.hsv_to_rgb(a, b, c)
    if model == "HSL":
        return colorsys.hls_to_rgb(a, c, b)
    return a, b, c


def from_rgb(model, r, g, b, hue=None):
    """The colour in `model`. A grey has no hue, so `hue` (if given) keeps
    the one it had."""
    r, g, b = _c(r), _c(g), _c(b)
    if model == "RGB":
        return r, g, b
    if model == "HSV":
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        if s <= 1e-6 and hue is not None:
            h = hue
        return h, s, v
    h, l_, s = colorsys.rgb_to_hls(r, g, b)
    if s <= 1e-6 and hue is not None:
        h = hue
    return h, s, l_


def convert(frm, to, vals, hue=None):
    if frm == to:
        return tuple(vals)
    return from_rgb(to, *to_rgb(frm, *vals), hue=hue)


def hex_of(r, g, b):
    """#RRGGBB of an RGB colour (shown as it is, no colour management)."""
    return "#%02X%02X%02X" % tuple(int(round(_c(v) * 255)) for v in (r, g, b))


def parse_hex(text):
    t = text.strip().lstrip("#")
    if len(t) in (4, 8):                 # an alpha at the end is left out
        t = t[:-1] if len(t) == 4 else t[:-2]
    if len(t) == 3:
        t = "".join(ch * 2 for ch in t)
    if len(t) != 6:
        return None
    try:
        return tuple(int(t[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    except ValueError:
        return None
