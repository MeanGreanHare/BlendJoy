# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: extra zoom for the controller view. The node editor stops
zooming in at about 2.3x. Past that, the mouse wheel zooms by an extra factor
that the view's drawing and clicking apply on top of the editor's own view
(view point x is shown where the editor shows Z * x + B)."""

MAX_EXTRA = 2000.0
STEP = 1.25

state = {"z": 1.0, "bx": 0.0, "by": 0.0, "pending": False, "last": 0.0}


def reset():
    state.update(z=1.0, bx=0.0, by=0.0, pending=False, last=0.0)


def active():
    return state["z"] != 1.0 or state["bx"] != 0.0 or state["by"] != 0.0


class _Zoomed:
    """The View2D of a region with the extra zoom applied."""

    def __init__(self, base):
        self._base = base

    def view_to_region(self, x, y, clip=True):
        z = state["z"]
        return self._base.view_to_region(
            z * x + state["bx"], z * y + state["by"], clip=clip)

    def region_to_view(self, x, y):
        z = state["z"]
        bx, by = self._base.region_to_view(x, y)
        return (bx - state["bx"]) / z, (by - state["by"]) / z

    def __getattr__(self, name):
        return getattr(self._base, name)


def zv(region):
    """region.view2d, with the extra zoom when it is in use."""
    v = region.view2d
    return _Zoomed(v) if active() else v


def _scale(base):
    return abs(base.view_to_region(1.0, 0.0, clip=False)[0]
               - base.view_to_region(0.0, 0.0, clip=False)[0])


def _zoom_by(base, f, mx, my):
    """Zoom by f about the view point under (mx, my), which stays put."""
    z = state["z"]
    z2 = max(1.0, min(MAX_EXTRA, z * f))
    if z2 < 1.0 + 1e-9:
        z2 = 1.0
    fe = z2 / z
    cx, cy = base.region_to_view(mx, my)
    state["bx"] = cx * (1.0 - fe) + fe * state["bx"]
    state["by"] = cy * (1.0 - fe) + fe * state["by"]
    state["z"] = z2


def wheel(region, direction, mx, my):
    """A mouse-wheel step over the view. True when it was used here; False
    when the editor's own zoom should handle it."""
    base = region.view2d
    if direction == "OUT":
        state["pending"] = False
        if state["z"] > 1.0:
            _zoom_by(base, 1.0 / STEP, mx, my)
            return True
        return False
    if state["z"] > 1.0:
        _zoom_by(base, STEP, mx, my)
        return True
    s = _scale(base)
    if state["pending"] and abs(s - state["last"]) <= 1e-6 * max(s, 1e-9):
        _zoom_by(base, STEP, mx, my)        # the editor's zoom is at its end
        return True
    state["last"], state["pending"] = s, True
    return False
