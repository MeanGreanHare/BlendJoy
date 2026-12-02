# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: shared state, constants and carrier helpers."""

import math
import re
import time

import bpy


# --------------------------------------------------------------------------
# Runtime (not saved in the .blend)
# --------------------------------------------------------------------------

_rt = {
    "pg": None,          # pygame module
    "ready": False,      # subsystem initialised
    "joys": {},          # device index -> pygame Joystick
    "err": "",           # last error message for the UI
    "toggle": {},        # (scene, mapping) -> bool
    "last_btn": {},      # (scene, mapping) -> bool
    "pg_missing": False, # pygame import failed: offer the install button
    "install": {"state": "idle", "msg": ""},   # idle/running/done/error
    "step": {},          # (scene, mapping) -> current Increment value
    "rate": {},          # (scene, mapping) -> accumulated value in Speed mode
    "rate_t": {},        # (scene, mapping) -> time of the last Speed update
    "tap": {},           # (scene, mapping) -> press start time (Speed + tap)
    "force_dirty": False,   # make the next tick refresh drivers + viewports
    "pulse": {},         # (scene, mapping) -> {"phase", "t0"} for Momentary
    "act_last": {},      # (scene, action index) -> was pressed
    "act_next": {},      # (scene, action index) -> time of next auto-repeat
    "act_msg": "",       # last action result, shown in the Actions panel
    "act_press": {},     # (scene, action index) -> [press time, long fired]
    "rec": None,         # armed "record while playing" state, or None
    "raw": {},           # (scene, mapping) -> processed raw input for UI
    "base": {},          # (scene, mapping) -> learn baseline snapshot
    "learn_pend": {},    # (scene, mapping) -> a button press waiting for an axis
    "last_redraw": 0.0,
    "pending": [],       # newly connected (index, guid) awaiting auto-load
    "seen": set(),       # (index, guid) pairs present at last scan
    "need_scan": True,   # force a rescan on the next tick
    "auto_msg": "",      # last auto-load message for the UI
    "out": {},           # (scene, mapping) -> current output value
    "migrated": False,   # legacy Scene-target drivers already converted
    "idle_since": None,  # when polling was last switched off
    "stats": None,       # rolling performance counters
    "stat_report": None, # last completed 1-second report
    "sw_last": {},       # (scene, switch index) -> button was down
    "sw_prev": {},       # (scene, switch index) -> bank before a hold
    "pickup": {},        # (scene, mapping) -> last diff while waiting
    "wave": {},          # (scene, mapping) -> wave generator state
    "ramp": {},          # (scene, mapping) -> timed transition state
}

_ID_COLLECTIONS = (
    "objects", "meshes", "materials", "cameras", "lights", "curves",
    "armatures", "scenes", "worlds", "shape_keys", "node_groups",
    "textures", "collections", "lattices", "metaballs", "speakers",
)


def _redraw_ui():
    now = time.monotonic()
    if now - _rt["last_redraw"] < 0.16:
        return
    _rt["last_redraw"] = now
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == "PROPERTIES":
                area.tag_redraw()


def _redraw_viewports():
    """Writing ID custom properties sends no UI notifier, so nothing tells
    Blender to redraw the editors showing the driven objects. Tag them."""
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type in _VIEW_AREAS:
                area.tag_redraw()


_VIEW_AREAS = {"VIEW_3D", "GRAPH_EDITOR", "NODE_EDITOR"}


# --------------------------------------------------------------------------
# Properties
# --------------------------------------------------------------------------

# Output values are published on a tiny dedicated Text datablock instead of
# the Scene. Drivers that depend on the Scene force Blender to re-copy and
# re-evaluate the whole scene whenever a value changes; a near-empty Text
# datablock is almost free to copy.
_CARRIER_NAME = "BlendJoy"
_LEGACY_CARRIER_NAMES = ("JoystickDrivers",)   # pre-rename files
_LEGACY_RE = re.compile(r'^joydriver\.mappings\["(.*)"\]\.value$')


def _carrier():
    t = bpy.data.texts.get(_CARRIER_NAME)
    if t is None:
        for old in _LEGACY_CARRIER_NAMES:
            t = bpy.data.texts.get(old)
            if t is not None:
                t.name = _CARRIER_NAME
                break
    if t is None:
        t = bpy.data.texts.new(_CARRIER_NAME)
        t.use_fake_user = True      # keep it when the file is saved
    return t


def _driver_path(name):
    """Driver data path: a custom property on the carrier Text."""
    return '["%s"]' % bpy.utils.escape_identifier(name)


def _legacy_driver_path(name):
    return 'joydriver.mappings["%s"].value' % bpy.utils.escape_identifier(name)


def _out(scene_name, m):
    return _rt["out"].get((scene_name, m.name), m.value)


def _iter_ids():
    for attr in _ID_COLLECTIONS:
        for idb in getattr(bpy.data, attr, ()):
            yield idb
            nt = getattr(idb, "node_tree", None)
            if nt is not None:
                yield nt


def _rewrite_driver_paths(scene, old, new):
    carrier = _carrier()
    o, n = _driver_path(old), _driver_path(new)
    lo, ln = _legacy_driver_path(old), _legacy_driver_path(new)
    for idb in _iter_ids():
        ad = getattr(idb, "animation_data", None)
        if ad is None:
            continue
        for fc in ad.drivers:
            for var in fc.driver.variables:
                for t in var.targets:
                    if t.id == carrier and t.data_path == o:
                        t.data_path = n
                    elif t.id == scene and t.data_path == lo:
                        t.data_path = ln


# Default output range per source type. Axes and hats are centred (-1..1,
# resting at 0); buttons are on/off (0..1).
_DEFAULT_RANGE = {"AXIS": (-1.0, 1.0), "HAT_X": (-1.0, 1.0),
                  "HAT_Y": (-1.0, 1.0), "WAVE": (-1.0, 1.0),
                  "BUTTON": (0.0, 1.0)}


def _mute_for(s, m):
    """Whether the driver(s) of mapping `m` should be muted: everything
    muted, this mapping muted, its bank muted, or (when that option is on)
    its bank is not the active one. A mapping in bank 0 (every bank) is
    never muted by a bank rule."""
    if s.drivers_muted or m.muted:
        return True
    b = m.bank
    if b > 0:
        if s.muted_banks & (1 << (b - 1)):
            return True
        if s.mute_inactive_banks and b != s.active_bank:
            return True
    return False


def _clear_learning(s):
    """Stop every Learn that is waiting for input."""
    for m in s.mappings:
        m.learning = False
        m.learning2 = False
        m.sub_a.learning = False
        m.sub_b.learning = False


def _eff_source(m):
    """The kind of input a mapping behaves as. With Advanced Input a pair
    acts as an axis if either input is an axis, else as a hat if either is
    a hat, else as a button."""
    if m.source in ("WAVE", "MULTI") or not getattr(m, "adv_input", False):
        return m.source
    kinds = (m.source, m.src2)
    if "AXIS" in kinds:
        return "AXIS"
    if "HAT_X" in kinds or "HAT_Y" in kinds:
        return "HAT_X"
    return "BUTTON"


def _is_hat(m):
    return _eff_source(m) in ("HAT_X", "HAT_Y")


def _mode_of(m):
    """What an input does with its value: "RATE" (Speed mode: the input sets
    how fast the value moves), "STEP" (Increment: presses step the value),
    or None (Absolute / Hold / Toggle / Momentary and so on)."""
    eff = _eff_source(m)
    if eff == "AXIS":
        mode = getattr(m, "axis_mode", "ABSOLUTE")
    elif eff in ("HAT_X", "HAT_Y"):
        mode = getattr(m, "hat_mode", "ABSOLUTE")
    elif eff == "BUTTON":
        mode = getattr(m, "button_mode", "MOMENTARY")
    else:
        return None
    return {"RATE": "RATE", "INCREMENT": "STEP", "STEP": "STEP"}.get(mode)


def _out_scale(m):
    """Multiplier from the Output Min/Max units to the value drivers get.
    Blender rotations are radians, so degrees are converted on output."""
    return math.pi / 180.0 if m.out_degrees else 1.0


def _default_range(source, degrees):
    lo, hi = _DEFAULT_RANGE.get(source, (-1.0, 1.0))
    return (lo * 90.0, hi * 90.0) if degrees else (lo, hi)
