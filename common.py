# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: shared state, constants and carrier helpers."""

import functools
import inspect
import math
import re
import time
import traceback

import bpy


# --------------------------------------------------------------------------
# Repeating errors
# --------------------------------------------------------------------------

_ERROR_LIMIT = 5                 # how many times one error is printed
_error_counts = {}


def _log_error(where):
    """Print the exception being handled to the console, but only the first
    few times the same error comes from the same place. A panel or the poll
    loop that fails once usually fails on every redraw or tick, which would
    flood the console. Returns how many times this error has happened."""
    tb = traceback.format_exc()
    lines = tb.strip().splitlines()
    sig = (where, lines[-1] if lines else "")
    n = _error_counts.get(sig, 0) + 1
    _error_counts[sig] = n
    if n <= _ERROR_LIMIT:
        print("BlendJoy: error in %s (%d of %d):\n%s" % (
            where, n, _ERROR_LIMIT, tb))
        if n == _ERROR_LIMIT:
            print("BlendJoy: the same error in %s will not be printed "
                  "again." % where)
    return n


def _zero(n):
    """Inputs and devices are numbered from 1 for the user; the controller
    libraries count from 0. Raises IndexError for a number below 1 (a
    negative index would otherwise read from the end of the list)."""
    if n < 1:
        raise IndexError(n)
    return n - 1


def _pad_items(owner, prop, items, make_id, label="(not available)"):
    """Keep a dynamic enum's current value valid. Blender stores such a value
    as a position in the item list, so when the list gets shorter (a
    controller was switched off, a profile was deleted) a stored position
    past the end matches nothing and Blender prints a warning on every
    redraw. Extra placeholder items fill the gap. `make_id(k)` makes each
    placeholder's identifier unique."""
    try:
        stored = owner.get(prop)
    except Exception:  # noqa: BLE001
        stored = None
    if isinstance(stored, int):
        items = list(items)
        k = 0
        while len(items) <= stored:
            k += 1
            items.append((make_id(k), label, ""))
    return items


def _guarded(where, default=None):
    """Decorator: run a UI or timer callback, report an exception with
    _log_error instead of letting Blender print it on every redraw, and
    return `default`. The wrapper has exactly the same positional arguments
    as the function: Blender counts them when it registers a callback."""
    def deco(fn):
        names = list(inspect.signature(fn).parameters)

        def run(*args):
            try:
                return fn(*args)
            except Exception:  # noqa: BLE001
                _log_error(where)
                return default

        ns = {"_run": run}
        exec("def wrapper(%s):\n    return _run(%s)\n" % (
            ", ".join(names), ", ".join(names)), ns)
        return functools.update_wrapper(ns["wrapper"], fn)
    return deco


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
    "stamp_t": 0.0,      # when new scenes were last checked for the index stamp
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
    "slots": [],         # reserved device numbers of the active scene
    "ids": {},           # number -> what the last scan knew of that device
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
    "pair_one": set(),   # (scene, mapping) -> Learn only the pair's first button
    "conflict": False,   # the old BlendJoyVisual or BlendJoyMIDI add-on is enabled too
    "conflict_t": -10.0,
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
        if _bank_muted(s, b):
            return True
        if s.mute_inactive_banks and s.active_bank and b != s.active_bank:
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
    if m.source == "BUTTON_PAIR":
        return "HAT_X"                  # -1 / 0 / +1, so it works like a hat
    if m.source in ("WAVE", "MULTI") or not getattr(m, "adv_input", False):
        return m.source
    kinds = (m.source, m.src2)
    if "AXIS" in kinds:
        return "AXIS"
    if "HAT_X" in kinds or "HAT_Y" in kinds:
        return "HAT_X"
    return "BUTTON"


def _mapping_devices(m):
    """The controllers a mapping reads from. A Multi-Source is a device of
    its own (see _filter_key) and an always-running wave has none."""
    if m.source == "MULTI":
        return set()
    if m.source == "WAVE":
        return set() if m.wave_gate == "ALWAYS" else {m.device}
    devs = {m.device}
    if m.source == "BUTTON_PAIR" or getattr(m, "adv_input", False):
        devs.add(m.device2)
    return devs


def _matches_filter(m, f):
    """Does a mapping show under the list filter `f` ("ALL", "MULTI",
    "WAVE" or "D<n>")? A Multi-Source only shows under "MULTI", even when
    both of its inputs are on one controller."""
    if f in ("", "ALL"):
        return True
    if f == "MULTI":
        return m.source == "MULTI"
    if f == "WAVE":
        return m.source == "WAVE" and m.wave_gate == "ALWAYS"
    try:
        return int(f[1:]) in _mapping_devices(m)
    except ValueError:
        return True


def _is_trigger(m):
    """An axis marked as a trigger: it rests at -1 and reads +1 fully
    pulled. Not offered together with Advanced Input."""
    return (m.source == "AXIS" and bool(getattr(m, "trigger", False))
            and not getattr(m, "adv_input", False))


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


_REST_MODES = ("MOMENTARY", "PULSE", "TOGGLE")


def _rest_mode(m):
    """True for a button in Hold, Momentary or Toggle: its off value is
    Output Rest, and Output Min is not used."""
    return _eff_source(m) == "BUTTON" and getattr(m, "button_mode", "") in _REST_MODES


def _low(m):
    """The output value at the bottom of the input's travel: Output Rest for
    Hold / Momentary / Toggle buttons, else Output Min."""
    return m.out_rest if _rest_mode(m) else m.out_min


def _bounds(m, k=1.0):
    """(low, high) limits of the output in driver units for Speed and
    Increment. A side whose lock is open is None (no limit). The two fields
    are put in order first, each keeping its own lock."""
    a = (m.out_min * k, not m.uncap_min)
    b = (m.out_max * k, not m.uncap_max)
    if a[0] > b[0]:
        a, b = b, a
    return (a[0] if a[1] else None, b[0] if b[1] else None)


def _out_scale(m):
    """Multiplier from the Output Min/Max units to the value drivers get.
    Blender rotations are radians, so degrees are converted on output."""
    return math.pi / 180.0 if m.out_degrees else 1.0


def _default_range(source, degrees):
    lo, hi = _DEFAULT_RANGE.get(source, (-1.0, 1.0))
    return (lo * 90.0, hi * 90.0) if degrees else (lo, hi)


# --------------------------------------------------------------------------
# The other BlendJoy add-ons
# --------------------------------------------------------------------------

def _conflict():
    """True when the separate BlendJoyVisual or BlendJoyMIDI add-on (which
    this version replaces) is enabled at the same time. They use the same
    data and class names, so only one should run. Checked at most every
    3 seconds."""
    now = time.monotonic()
    if now - _rt["conflict_t"] < 3.0:
        return _rt["conflict"]
    _rt["conflict_t"] = now
    try:
        names = list(bpy.context.preferences.addons.keys())
    except Exception:  # noqa: BLE001
        names = []
    mine = (__package__ or "").rsplit(".", 1)[-1]
    _rt["conflict"] = any(n.rsplit(".", 1)[-1] in ("blendjoyvisual", "blendjoymidi")
                          for n in names if n.rsplit(".", 1)[-1] != mine)
    return _rt["conflict"]


# --------------------------------------------------------------------------
# Bank names and colours
# --------------------------------------------------------------------------

MAX_BANKS = 128

# Default bank colours (sRGB, as shown in the colour swatches).
_BANK_COLORS = (
    (0.90, 0.30, 0.30), (0.95, 0.60, 0.25), (0.92, 0.82, 0.30),
    (0.60, 0.82, 0.30), (0.30, 0.75, 0.40), (0.25, 0.75, 0.68),
    (0.30, 0.70, 0.90), (0.30, 0.50, 0.92), (0.45, 0.40, 0.88),
    (0.65, 0.40, 0.85), (0.85, 0.38, 0.75), (0.92, 0.50, 0.62),
    (0.62, 0.48, 0.35), (0.60, 0.60, 0.62), (0.40, 0.50, 0.60),
    (0.60, 0.60, 0.30),
)


class _AllEntry:
    """Bank 0, "All": not stored in the bank list, but it has a label and a
    picture of its own (kept in the settings), so it can be edited and drawn
    like the other banks."""

    name = "All"
    muted = False
    color = (0.6, 0.6, 0.62)

    def __init__(self, s):
        object.__setattr__(self, "_s", s)

    @property
    def label(self):
        return self._s.bank_all_label

    @property
    def icon(self):
        return self._s.bank_all_icon

    def __setattr__(self, key, value):
        if key == "label":
            self._s.bank_all_label = value
        elif key == "icon":
            self._s.bank_all_icon = value


def _bank_entry(s, n):
    """The name/colour entry of bank `n` (1-based; 0 is "All"), or None while
    it has not been created yet (the poll timer creates them; drawing must
    not)."""
    try:
        if n == 0:
            return _AllEntry(s)
        if 1 <= n <= len(s.bank_info):
            return s.bank_info[n - 1]
    except Exception:  # noqa: BLE001
        pass
    return None


def _owner_suffix(s):
    """" (Collection name)" for the banks of a collection's own
    configuration, so they are told apart from the scene's banks."""
    try:
        owner = s.id_data
        if owner is not None and owner.rna_type.identifier == "Collection":
            return " (%s)" % owner.name
    except Exception:  # noqa: BLE001
        pass
    return ""


def _bank_name(s, n, short=False):
    """A bank's name. An unnamed bank is "Bank 3", or "B3" when `short`.
    A collection's banks carry the collection's name."""
    if n <= 0:
        return "All banks"
    e = _bank_entry(s, n)
    name = e.name.strip() if e is not None else ""
    if not name:
        name = ("B%d" if short else "Bank %d") % n
    return name + _owner_suffix(s)


def _shown_bank(s):
    """The bank whose settings are shown: the active one, or the one
    selected in the Banks list while All is active."""
    if s.active_bank:
        return s.active_bank
    return min(max(1, s.bank_list_index + 1), max(1, s.bank_count))


def _bank_locked(s, n):
    """True when the elements of bank `n` (0 is All) are locked against
    editing in the controller view."""
    try:
        if n == 0:
            return bool(s.bank_all_lock)
        e = _bank_entry(s, n)
        return bool(e is not None and e.lock)
    except Exception:  # noqa: BLE001
        return False


def _draw_all_row(layout, s):
    """The All row above a bank list: the dot makes every mapping active."""
    row = layout.row(align=True)
    row.label(text="All")
    on = s.active_bank == 0
    row.operator("joydriver.bank_set", text="", depress=on,
                 icon="RADIOBUT_ON" if on else "RADIOBUT_OFF").bank = 0
    row.prop(s, "bank_all_lock", text="", emboss=False,
             icon="LOCKED" if s.bank_all_lock else "UNLOCKED")


def _bank_label(s, n):
    """What a bank's tab shows in the controller view: its Label, else its
    name."""
    e = _bank_entry(s, n)
    text = e.label.strip() if e is not None else ""
    return text or ("All" if n == 0 else _bank_name(s, n))


def _bank_muted(s, n):
    """Whether bank `n` has its drivers muted."""
    e = _bank_entry(s, n)
    return bool(e is not None and e.muted)


def _toggle_bank_mute(s, n):
    """Flip a bank's mute. Creates the bank's entry when it is missing
    (only call this from an operator or the poll timer)."""
    n = max(1, int(n))
    while len(s.bank_info) < n:
        s.bank_info.add()
    s.bank_info[n - 1].muted = not s.bank_info[n - 1].muted
    return s.bank_info[n - 1].muted


def _bank_color(s, n):
    """A bank's colour as an (r, g, b) tuple of 0..1 sRGB values."""
    e = _bank_entry(s, n)
    if e is not None:
        return tuple(e.color)
    return _BANK_COLORS[(max(1, n) - 1) % len(_BANK_COLORS)]
