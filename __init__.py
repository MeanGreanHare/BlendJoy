# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy
Maps joystick (DirectInput via SDL2/pygame) axes, buttons and hats to values
that Blender drivers can read.

Each mapping publishes its output at:
    scene.joydriver.mappings["<name>"].value
Drivers are plain Single-Property drivers pointing at that value, so no
Python scripting / auto-run is needed.
"""

import json
import math
import os
import re
import sys
import time

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup, UIList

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
    "raw": {},           # (scene, mapping) -> processed raw input for UI
    "base": {},          # (scene, mapping) -> learn baseline snapshot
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
}

_renaming = False

_ID_COLLECTIONS = (
    "objects", "meshes", "materials", "cameras", "lights", "curves",
    "armatures", "scenes", "worlds", "shape_keys", "node_groups",
    "textures", "collections", "lattices", "metaballs", "speakers",
)


# --------------------------------------------------------------------------
# pygame / device handling
# --------------------------------------------------------------------------

def _load_pygame():
    if _rt["pg"] is not None:
        return _rt["pg"]
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
    try:
        import pygame
    except Exception as e:  # noqa: BLE001
        _rt["err"] = (
            "pygame could not be imported (%s). Bundle the wheel in the "
            "extension or install pygame into Blender's Python." % e
        )
        return None
    _rt["pg"] = pygame
    return pygame


def _init():
    """Initialise SDL joystick support once. Returns pygame or None."""
    pg = _load_pygame()
    if pg is None:
        return None
    if not _rt["ready"]:
        old = os.environ.get("SDL_VIDEODRIVER")
        os.environ["SDL_VIDEODRIVER"] = "dummy"  # no window; event pump only
        try:
            pg.display.init()
            pg.joystick.init()
            _rt["ready"] = True
            _rt["err"] = ""
        except Exception as e:  # noqa: BLE001
            _rt["err"] = "SDL init failed: %s" % e
            return None
        finally:
            if old is None:
                os.environ.pop("SDL_VIDEODRIVER", None)
            else:
                os.environ["SDL_VIDEODRIVER"] = old
        _rescan()
    return pg


def _rescan():
    pg = _rt["pg"]
    joys = {}
    if pg is not None and _rt["ready"]:
        for i in range(pg.joystick.get_count()):
            try:
                joys[i] = pg.joystick.Joystick(i)
            except Exception:  # noqa: BLE001
                pass
    _rt["joys"] = joys
    now = {(i, _joy_info(i)[1]) for i in joys}
    _rt["pending"].extend(sorted(now - _rt["seen"]))
    _rt["seen"] = now
    _rt["need_scan"] = False


def _shutdown():
    pg = _rt["pg"]
    if pg is not None and _rt["ready"]:
        try:
            pg.joystick.quit()
            pg.display.quit()
        except Exception:  # noqa: BLE001
            pass
    _rt["ready"] = False
    _rt["joys"] = {}
    _rt["seen"] = set()
    _rt["pending"] = []
    _rt["need_scan"] = True


def _snapshot():
    snap = {}
    for i, j in _rt["joys"].items():
        try:
            snap[i] = (
                [j.get_axis(a) for a in range(j.get_numaxes())],
                [j.get_button(b) for b in range(j.get_numbuttons())],
                [j.get_hat(h) for h in range(j.get_numhats())],
            )
        except Exception:  # noqa: BLE001
            pass
    return snap


def _learn(m, key):
    """Detect which input the user is moving/pressing and assign it."""
    snap = _snapshot()
    base = _rt["base"].get(key)
    if base is None:
        _rt["base"][key] = snap
        return
    for i, (axes, buttons, hats) in snap.items():
        b = base.get(i)
        if b is None:
            continue
        found = None
        for a, v in enumerate(axes):
            if a < len(b[0]) and abs(v - b[0][a]) > 0.5:
                found = ("AXIS", a)
                break
        if found is None:
            for k, v in enumerate(buttons):
                was = b[1][k] if k < len(b[1]) else 0
                if v and not was:
                    found = ("BUTTON", k)
                    break
        if found is None:
            for k, h in enumerate(hats):
                was = b[2][k] if k < len(b[2]) else (0, 0)
                if h[0] and not was[0]:
                    found = ("HAT_X", k)
                    break
                if h[1] and not was[1]:
                    found = ("HAT_Y", k)
                    break
        if found is not None:
            m.device = i
            m.source, m.index = found
            m.learning = False
            _rt["base"].pop(key, None)
            return


def _read(m):
    """Return (value, is_analog) for a mapping or None if unavailable."""
    j = _rt["joys"].get(m.device)
    if j is None:
        return None
    try:
        if m.source == "AXIS":
            return j.get_axis(m.index), True
        if m.source == "BUTTON":
            return float(j.get_button(m.index)), False
        h = j.get_hat(m.index)
        return float(h[0] if m.source == "HAT_X" else h[1]), True
    except Exception:  # noqa: BLE001
        return None


def _process(m, key, min_change, carrier):
    r = _read(m)
    if r is None:
        return
    v, analog = r
    _rt["raw"][key] = v

    if analog:
        dz = m.deadzone
        a = abs(v)
        v = 0.0 if a <= dz else math.copysign((a - dz) / (1.0 - dz), v)
        if m.invert:
            v = -v
        if m.axis_range == "FULL":
            t = (v + 1.0) * 0.5
        elif m.axis_range == "POSITIVE":
            t = max(0.0, v)
        else:  # NEGATIVE
            t = max(0.0, -v)
    else:
        pressed = v > 0.5
        if m.button_mode == "TOGGLE":
            last = _rt["last_btn"].get(key, False)
            if pressed and not last:
                _rt["toggle"][key] = not _rt["toggle"].get(key, False)
            _rt["last_btn"][key] = pressed
            on = _rt["toggle"].get(key, False)
        else:
            on = pressed
        if m.invert:
            on = not on
        t = 1.0 if on else 0.0

    cur = _rt["out"].get(key)
    if cur is None:
        try:
            cur = float(carrier.get(m.name, m.value))
        except (TypeError, ValueError):
            cur = m.value
    span = m.out_max - m.out_min
    goal = m.out_min + t * span

    # Avoid jumps after a bank switch: stay frozen until the input reaches
    # (or crosses) the value the mapping was holding.
    if analog and key in _rt["pickup"]:
        diff = goal - cur
        prev = _rt["pickup"][key]
        if abs(diff) <= max(1e-6, abs(span) * 0.03) or (
                prev is not None and prev * diff < 0.0):
            del _rt["pickup"][key]
        else:
            _rt["pickup"][key] = diff
            return False

    target = goal
    if m.smoothing > 0.0:
        target = cur + (goal - cur) * (1.0 - m.smoothing)

    # Skip changes too small to see (stick jitter, tail of a smoothing curve).
    eps = max(1e-6, abs(span) * min_change)
    at_end = t <= 0.0 or t >= 1.0
    if at_end and abs(goal - target) <= eps:
        target = goal          # land exactly on the end of the range
    threshold = 1e-9 if (at_end and target == goal) else eps
    if abs(target - cur) > threshold:
        _rt["out"][key] = target
        carrier[m.name] = target     # plain ID property: no RNA notifier storm
        return True
    return False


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


def _set_bank(sc, new):
    """Make `new` the active bank for scene `sc`."""
    s = sc.joydriver
    new = max(1, min(max(1, s.bank_count), int(new)))
    if new == s.active_bank:
        return
    s.active_bank = new
    if s.pickup:
        for m in s.mappings:
            if (m.bank == new and
                    m.source in ("AXIS", "HAT_X", "HAT_Y")):
                _rt["pickup"][(sc.name, m.name)] = None
    _redraw_ui()


def _process_switches(sc):
    """React to presses of the bank-switch buttons."""
    s = sc.joydriver
    n = max(1, s.bank_count)
    for i, sw in enumerate(s.bank_switches):
        if sw.learning:
            continue
        key = (sc.name, i)
        j = _rt["joys"].get(sw.device)
        if j is None:
            continue
        try:
            down = bool(j.get_button(sw.button))
        except Exception:  # noqa: BLE001
            continue
        was = _rt["sw_last"].get(key, False)
        _rt["sw_last"][key] = down
        if down == was:
            continue
        if down:
            if sw.mode == "SELECT":
                _set_bank(sc, sw.target)
            elif sw.mode == "NEXT":
                _set_bank(sc, s.active_bank % n + 1)
            elif sw.mode == "PREV":
                _set_bank(sc, (s.active_bank - 2) % n + 1)
            elif sw.mode == "MOMENTARY":
                _rt["sw_prev"][key] = s.active_bank
                _set_bank(sc, sw.target)
        elif sw.mode == "MOMENTARY":
            prev = _rt["sw_prev"].pop(key, None)
            if prev:
                _set_bank(sc, prev)


def _learn_switch(sw, key, scene_name, idx):
    """Assign the next pressed button to a bank switch."""
    snap = _snapshot()
    base = _rt["base"].get(key)
    if base is None:
        _rt["base"][key] = snap
        return
    for i, (_axes, buttons, _hats) in snap.items():
        b = base.get(i)
        if b is None:
            continue
        for k, v in enumerate(buttons):
            was = b[1][k] if k < len(b[1]) else 0
            if v and not was:
                sw.device, sw.button = i, k
                sw.learning = False
                # The press that taught us must not also fire the switch.
                _rt["sw_last"][(scene_name, idx)] = True
                _rt["base"].pop(key, None)
                return


_draw_handles = []


def _vp_draw_cb():
    """Runs inside every 3D viewport redraw; only counts, draws nothing."""
    st = _rt["stats"]
    if st is None:
        return
    now = time.perf_counter()
    last = st["vp_last"]
    if last is not None:
        st["vp_gap_max"] = max(st["vp_gap_max"], now - last)
    st["vp_last"] = now
    st["vp_draws"] += 1


def _tick_impl():
    if not _rt["migrated"]:
        _rt["migrated"] = True
        _migrate_legacy_drivers()

    scenes = [sc for sc in bpy.data.scenes if sc.joydriver.enabled]
    if not scenes:
        _rt["need_scan"] = True   # re-detect devices when re-enabled
        if _rt["ready"]:
            # Release SDL shortly after polling is switched off.
            now = time.monotonic()
            if _rt["idle_since"] is None:
                _rt["idle_since"] = now
            elif now - _rt["idle_since"] > 10.0:
                _shutdown()
        return 0.5
    _rt["idle_since"] = None

    pg = _init()
    if pg is None:
        return 1.0

    if _rt["need_scan"]:
        _rescan()

    pg.event.pump()
    for ev in pg.event.get():
        if ev.type in (pg.JOYDEVICEADDED, pg.JOYDEVICEREMOVED):
            _rescan()

    _auto_apply(scenes)

    learning_keys = set()
    carrier = _carrier()
    dirty = False
    for sc in scenes:
        sj = sc.joydriver
        min_change = sj.min_change
        for i, sw in enumerate(sj.bank_switches):
            if sw.learning:
                skey = ("sw:" + sc.name, str(i))
                learning_keys.add(skey)
                _learn_switch(sw, skey, sc.name, i)
        _process_switches(sc)
        for m in sj.mappings:
            key = (sc.name, m.name)
            if m.learning:
                learning_keys.add(key)
                _learn(m, key)
                if m.learning:
                    continue
            if m.name not in carrier:
                carrier[m.name] = _rt["out"].get(key, m.value)
            if m.bank and m.bank != sj.active_bank:
                continue          # inactive bank: hold the last value
            if _process(m, key, min_change, carrier):
                dirty = True
                if _rt["stats"] is not None:
                    _rt["stats"]["writes"] += 1
    for k in [k for k in _rt["base"] if k not in learning_keys]:
        del _rt["base"][k]

    if dirty:
        method = scenes[0].joydriver.update_method
        if method != "REDRAW_ONLY":
            # Tag only the tiny carrier datablock so dependent drivers re-run.
            carrier.update_tag()
            if any(sc.joydriver.force_update for sc in scenes):
                for sc in scenes:
                    sc.update_tag()
        st = _rt["stats"]
        if method == "EVAL":
            # Diagnostic: evaluate the dependency graph right now so its
            # cost is measured separately from drawing.
            t1 = time.perf_counter()
            try:
                bpy.context.evaluated_depsgraph_get()
            except Exception:  # noqa: BLE001
                pass
            d = time.perf_counter() - t1
            if st is not None:
                st["eval_n"] += 1
                st["eval_sum"] += d
                st["eval_max"] = max(st["eval_max"], d)
        if method != "TAG_ONLY":
            _redraw_viewports()
            if st is not None:
                st["tags"] += 1

    if learning_keys or any(sc.joydriver.live_ui or sc.joydriver.show_stats
                            for sc in scenes):
        _redraw_ui()

    rate = max(10, min(240, scenes[0].joydriver.rate))
    return 1.0 / rate


def _new_stats(now):
    return {"start": now, "last": None, "n": 0, "t_sum": 0.0, "t_max": 0.0,
            "gap_sum": 0.0, "gap_max": 0.0, "writes": 0, "tags": 0,
            "want": 0.0, "eval_n": 0, "eval_sum": 0.0, "eval_max": 0.0,
            "panel_n": 0, "panel_sum": 0.0, "panel_max": 0.0,
            "vp_draws": 0, "vp_gap_max": 0.0, "vp_last": None}


def _stat_tick(t0, dt, active):
    """Accumulate per-tick timings; publish a report once per second."""
    st = _rt["stats"]
    if st is None or not active:
        _rt["stats"] = _new_stats(t0) if active else None
        return
    if st["last"] is not None:
        gap = t0 - st["last"]
        st["gap_sum"] += gap
        st["gap_max"] = max(st["gap_max"], gap)
    st["last"] = t0
    st["n"] += 1
    st["t_sum"] += dt
    st["t_max"] = max(st["t_max"], dt)
    span = t0 - st["start"]
    if span >= 1.0 and st["n"] > 1:
        n = st["n"]
        _rt["stat_report"] = {
            "rate": n / span,
            "tick_avg": st["t_sum"] / n * 1000.0,
            "tick_max": st["t_max"] * 1000.0,
            "gap_avg": st["gap_sum"] / (n - 1) * 1000.0,
            "gap_max": st["gap_max"] * 1000.0,
            "want": st["want"] * 1000.0,
            "writes": st["writes"] / span,
            "tags": st["tags"] / span,
            "eval_n": st["eval_n"],
            "eval_avg": (st["eval_sum"] / st["eval_n"] * 1000.0
                         if st["eval_n"] else 0.0),
            "eval_max": st["eval_max"] * 1000.0,
            "panel_n": st["panel_n"] / span,
            "panel_avg": (st["panel_sum"] / st["panel_n"] * 1000.0
                          if st["panel_n"] else 0.0),
            "panel_max": st["panel_max"] * 1000.0,
            "vp_draws": st["vp_draws"] / span,
            "vp_gap_max": st["vp_gap_max"] * 1000.0,
        }
        _rt["stats"] = _new_stats(t0)
        _rt["stats"]["last"] = t0
        _rt["stats"]["want"] = st["want"]
        _redraw_ui()


def _tick():
    t0 = time.perf_counter()
    try:
        interval = _tick_impl()
        active = interval < 0.45          # idle polling is 0.5 s or slower
        _stat_tick(t0, time.perf_counter() - t0, active)
        if active and _rt["stats"] is not None:
            _rt["stats"]["want"] = interval
        return interval
    except Exception as e:  # noqa: BLE001
        _rt["err"] = "Poll error: %s" % e
        return 1.0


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


def _migrate_legacy_drivers():
    """Re-point drivers made by earlier versions (Scene target) at the
    carrier Text. Returns the number of variables converted."""
    carrier = _carrier()
    count = 0
    for idb in _iter_ids():
        ad = getattr(idb, "animation_data", None)
        if ad is None:
            continue
        for fc in ad.drivers:
            for var in fc.driver.variables:
                for t in var.targets:
                    if t.id_type != "SCENE" or t.id is None:
                        continue
                    mt = _LEGACY_RE.match(t.data_path or "")
                    if not mt:
                        continue
                    name = bpy.utils.unescape_identifier(mt.group(1))
                    if name not in carrier:
                        m = next((x for x in t.id.joydriver.mappings
                                  if x.name == name), None)
                        carrier[name] = m.value if m else 0.0
                    t.id_type = "TEXT"
                    t.id = carrier
                    t.data_path = _driver_path(name)
                    count += 1
    if count:
        carrier.update_tag()
        _rt["auto_msg"] = ("Converted %d driver variable(s) to the faster "
                           "'%s' data source" % (count, _CARRIER_NAME))
    return count


def _name_update(self, context):
    """Keep mapping names unique/safe and fix drivers on rename."""
    global _renaming
    if _renaming:
        return
    sc = self.id_data
    new = self.name.replace('"', "").replace("'", "").strip() or "Input"
    me = self.as_pointer()
    others = {m.name for m in sc.joydriver.mappings if m.as_pointer() != me}
    base, n = new, 1
    while new in others:
        new = "%s.%03d" % (base, n)
        n += 1
    _renaming = True
    try:
        if new != self.name:
            self.name = new
    finally:
        _renaming = False
    old = self.prev_name
    if old and old != new:
        carrier = _carrier()
        if old in carrier:
            carrier[new] = carrier[old]
            del carrier[old]
        if (sc.name, old) in _rt["out"]:
            _rt["out"][(sc.name, new)] = _rt["out"].pop((sc.name, old))
        _rewrite_driver_paths(sc, old, new)
    self.prev_name = new


# Default output range per source type. Axes and hats are centred (-1..1,
# resting at 0); buttons are on/off (0..1).
_DEFAULT_RANGE = {"AXIS": (-1.0, 1.0), "HAT_X": (-1.0, 1.0),
                  "HAT_Y": (-1.0, 1.0), "BUTTON": (0.0, 1.0)}


def _source_update(self, context):
    """When the source type changes (including via Learn), move the output
    range to the new type's default, but only if it was still at the old
    type's default. A range the user customised is left alone."""
    old, new = self.prev_source, self.source
    if old != new:
        if (self.out_min, self.out_max) == _DEFAULT_RANGE.get(old):
            self.out_min, self.out_max = _DEFAULT_RANGE[new]
        self.prev_source = new


class JOYDRIVER_Mapping(PropertyGroup):
    name: StringProperty(name="Name", default="Input", update=_name_update)
    prev_name: StringProperty(options={"HIDDEN"})
    prev_source: StringProperty(options={"HIDDEN"}, default="AXIS")
    bank: IntProperty(
        name="Bank", min=0, max=16, default=0,
        description=("0 = active in every bank. Otherwise only active "
                     "while that bank is selected; it holds its last value "
                     "when the bank is inactive"))

    device: IntProperty(name="Device", min=0, default=0,
                        description="Joystick index (see device list)")
    source: EnumProperty(
        name="Source",
        items=[
            ("AXIS", "Axis", "Analog axis"),
            ("BUTTON", "Button", "Digital button"),
            ("HAT_X", "Hat X", "POV hat, horizontal"),
            ("HAT_Y", "Hat Y", "POV hat, vertical"),
        ],
        default="AXIS",
        update=_source_update,
    )
    index: IntProperty(name="Index", min=0, default=0)

    deadzone: FloatProperty(name="Dead Zone", min=0.0, max=0.99, default=0.05,
                            subtype="FACTOR")
    invert: BoolProperty(name="Invert", default=False)
    axis_range: EnumProperty(
        name="Range",
        items=[
            ("FULL", "Full (-1..1)", "Whole axis maps to min..max"),
            ("POSITIVE", "Positive half", "Only the + side, 0..1"),
            ("NEGATIVE", "Negative half", "Only the - side, 0..1"),
        ],
        default="FULL",
    )
    button_mode: EnumProperty(
        name="Mode",
        items=[
            ("MOMENTARY", "Momentary", "On while held"),
            ("TOGGLE", "Toggle", "Each press flips on/off"),
        ],
        default="MOMENTARY",
    )
    out_min: FloatProperty(name="Output Min", default=-1.0)
    out_max: FloatProperty(name="Output Max", default=1.0)
    smoothing: FloatProperty(
        name="Smoothing", min=0.0, max=0.99, default=0.0, subtype="FACTOR",
        description="Exponential smoothing per poll (depends on poll rate)",
    )

    value: FloatProperty(name="Value", default=0.0, precision=4,
                         description="Last saved output (live value is kept "
                                     "on the BlendJoy data source)")
    learning: BoolProperty(name="Learning", default=False)


# --------------------------------------------------------------------------
# Controller profiles (JSON files in the user's extension data folder)
# --------------------------------------------------------------------------

_PROFILE_FIELDS = ("name", "source", "index", "deadzone", "invert",
                   "axis_range", "button_mode", "out_min", "out_max",
                   "smoothing", "bank")

_dev_items = []      # kept alive: Blender needs enum item lists to persist
_profile_items_cache = []


_profile_dir_cache = []


def _profile_dir():
    if _profile_dir_cache:
        return _profile_dir_cache[0]
    try:
        d = bpy.utils.extension_path_user(
            __package__, path="profiles", create=True)
    except Exception:  # noqa: BLE001  (not installed as an extension)
        d = os.path.join(bpy.utils.user_resource("CONFIG"),
                         "blendjoy_profiles")
        os.makedirs(d, exist_ok=True)
    _profile_dir_cache.append(d)
    return d


def _safe_filename(label):
    s = re.sub(r"[^\w\-. ]", "_", label).strip(" .")
    return s or "profile"


def _joy_info(i):
    j = _rt["joys"].get(i)
    if j is None:
        return "", ""
    try:
        name = j.get_name()
    except Exception:  # noqa: BLE001
        name = "Joystick %d" % i
    try:
        guid = j.get_guid()
    except Exception:  # noqa: BLE001
        guid = name
    return name, guid


_AUTO_FILE = "autoload.index"
_scan_cache = {"stamp": None, "profiles": [], "auto": {}, "checked": 0.0}


def _invalidate_profiles():
    _scan_cache["stamp"] = None
    _scan_cache["checked"] = 0.0


def _scan():
    """Profiles + auto-load table, re-read from disk only when files change."""
    now = time.monotonic()
    if _scan_cache["stamp"] is not None and now - _scan_cache["checked"] < 1.0:
        return _scan_cache       # panels redraw often; hit the disk <= 1x/s
    _scan_cache["checked"] = now
    d = _profile_dir()
    stamp = []
    try:
        for e in os.scandir(d):
            if e.name.lower().endswith(".json") or e.name == _AUTO_FILE:
                st = e.stat()
                stamp.append((e.name, st.st_mtime_ns, st.st_size))
    except OSError:
        pass
    stamp = tuple(sorted(stamp))
    if stamp == _scan_cache["stamp"]:
        return _scan_cache

    profiles, auto = [], {}
    for name, _mt, _sz in stamp:
        try:
            with open(os.path.join(d, name), "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        if name == _AUTO_FILE:
            auto = {k: v for k, v in data.items()
                    if isinstance(k, str) and isinstance(v, str)}
        elif isinstance(data.get("mappings"), list):
            profiles.append((name[:-5], data))
    stems = {st for st, _ in profiles}
    _scan_cache.update(
        stamp=stamp, profiles=profiles,
        auto={g: st for g, st in auto.items() if st in stems})
    return _scan_cache


def _read_profiles():
    """List of (stem, data) for every readable profile file."""
    return _scan()["profiles"]


def _auto_map():
    """{controller guid: profile stem} for profiles set to auto-load."""
    return _scan()["auto"]


def _profile_is_auto(stem):
    c = _scan()
    guid = next((d.get("guid") for st, d in c["profiles"] if st == stem), None)
    return bool(guid) and c["auto"].get(guid) == stem


def _apply_profile(s, stem, idx):
    """Apply profile `stem` to device `idx` on settings `s`.
    Same-named mappings are updated in place; missing ones are created.
    Returns (data, updated, created). Raises on read errors."""
    with open(os.path.join(_profile_dir(), stem + ".json"), "r",
              encoding="utf-8") as f:
        data = json.load(f)
    updated = created = 0
    for entry in data.get("mappings", []):
        name = entry.get("name")
        if not name:
            continue
        m = next((x for x in s.mappings if x.name == name), None)
        if m is None:
            m = _new_mapping(s, name)
            created += 1
        else:
            updated += 1
        for f in _PROFILE_FIELDS:
            if f == "name" or f not in entry:
                continue
            try:
                setattr(m, f, entry[f])
            except (TypeError, ValueError):
                pass
        m.device = idx
        m.learning = False

    # Bank switch buttons belong to the controller, so they travel with it.
    if "bank_switches" in data:
        for k in range(len(s.bank_switches) - 1, -1, -1):
            if s.bank_switches[k].device == idx:
                s.bank_switches.remove(k)
        for entry in data.get("bank_switches", []):
            sw = s.bank_switches.add()
            sw.device = idx
            for f in ("button", "mode", "target"):
                if f in entry:
                    try:
                        setattr(sw, f, entry[f])
                    except (TypeError, ValueError):
                        pass
        try:
            s.bank_count = max(s.bank_count, int(data.get("bank_count", 1)))
        except (TypeError, ValueError):
            pass
        _rt["sw_last"] = {k: v for k, v in _rt["sw_last"].items()
                          if k[0] != s.id_data.name}
    return data, updated, created


def _auto_apply(scenes):
    """Apply each newly connected controller's auto-load profile."""
    pending = _rt["pending"]
    if not pending:
        return
    _rt["pending"] = []
    auto = _auto_map()
    done = set()   # two identical controllers: only the first gets the profile
    for idx, guid in pending:
        if guid in done or idx not in _rt["joys"]:
            continue
        if _joy_info(idx)[1] != guid:
            continue
        stem = auto.get(guid)
        if not stem:
            continue
        done.add(guid)
        for sc in scenes:
            if not sc.joydriver.auto_load:
                continue
            try:
                data, u, c = _apply_profile(sc.joydriver, stem, idx)
            except Exception as e:  # noqa: BLE001
                _rt["auto_msg"] = "Auto-load failed: %s" % e
                continue
            _rt["auto_msg"] = "Auto-loaded '%s' onto device %d (%d updated, %d new)" % (
                data.get("label", stem), idx, u, c)
    _redraw_ui()


def _device_items(self, context):
    global _dev_items
    items = []
    for i in sorted(_rt["joys"]):
        name, guid = _joy_info(i)
        items.append((str(i), "%d: %s" % (i, name), guid))
    if not items:
        items = [("-1", "No devices", "Enable polling and rescan")]
    _dev_items = items
    return _dev_items


def _profile_items(self, context):
    global _profile_items_cache
    try:
        idx = int(self.profile_device)
    except ValueError:
        idx = -1
    guid = _joy_info(idx)[1]
    items = []
    auto = _auto_map()
    for stem, data in _read_profiles():
        if self.profile_all or not guid or data.get("guid") == guid:
            label = data.get("label", stem)
            if auto.get(data.get("guid")) == stem:
                label += "  (auto)"
            items.append((stem, label, data.get("controller", "")))
    if not items:
        items = [("NONE", "(no profiles)", "")]
    _profile_items_cache = items
    return _profile_items_cache


_BANK_MODES = [
    ("SELECT", "Select Bank", "Pressing the button switches to the target bank"),
    ("MOMENTARY", "Hold for Bank",
     "Target bank is active only while the button is held"),
    ("NEXT", "Next Bank", "Each press moves to the next bank (wraps around)"),
    ("PREV", "Previous Bank", "Each press moves to the previous bank (wraps)"),
]


class JOYDRIVER_BankSwitch(PropertyGroup):
    device: IntProperty(name="Device", min=0, default=0)
    button: IntProperty(name="Button", min=0, default=0)
    mode: EnumProperty(name="Mode", items=_BANK_MODES, default="SELECT")
    target: IntProperty(name="Target Bank", min=1, max=16, default=2)
    learning: BoolProperty(name="Learning", default=False)


def _bank_count_update(self, context):
    if self.active_bank > self.bank_count:
        self.active_bank = self.bank_count


class JOYDRIVER_Settings(PropertyGroup):
    enabled: BoolProperty(name="Enable", default=False,
                          description="Poll the joystick and update mappings")
    rate: IntProperty(name="Poll Rate (Hz)", default=60, min=10, max=240)
    live_ui: BoolProperty(name="Live Display", default=True,
                          description=("Continuously redraw the live monitor. "
                                       "Turn off for best performance"))
    min_change: FloatProperty(
        name="Min Change", default=0.0005, min=0.0, max=0.05, precision=4,
        subtype="FACTOR",
        description=("Ignore output changes smaller than this fraction of the "
                     "mapping's output range. Higher = less jitter and a "
                     "faster viewport"))
    update_method: EnumProperty(
        name="Update Method",
        items=[
            ("TAG", "Tag + Redraw", "Default: tag the data source and redraw "
             "the viewports"),
            ("TAG_ONLY", "Tag Only", "Tag the data source, no explicit redraw"),
            ("REDRAW_ONLY", "Redraw Only (test)",
             "Control test: redraw but do NOT tag. Drivers will not update"),
            ("EVAL", "Tag + Evaluate + Redraw (test)",
             "Also evaluate the dependency graph immediately and time it"),
        ],
        default="TAG",
        description="Diagnostic: how a changed value is pushed to Blender")
    show_stats: BoolProperty(
        name="Show Performance Stats", default=False,
        description="Show timing of the poll loop to diagnose lag")
    force_update: BoolProperty(
        name="Force Full Update (slow)", default=False,
        description=("Compatibility fallback: also re-evaluate the whole scene "
                     "on every change. Only enable if drivers stop updating"))
    mappings: CollectionProperty(type=JOYDRIVER_Mapping)
    bank_count: IntProperty(
        name="Banks", default=2, min=1, max=16, update=_bank_count_update,
        description="How many banks (sets of mappings) are available")
    active_bank: IntProperty(name="Active Bank", default=1, min=1, max=16)
    bank_switches: CollectionProperty(type=JOYDRIVER_BankSwitch)
    pickup: BoolProperty(
        name="Avoid Jumps", default=False,
        description=("After switching banks, a mapping stays frozen until "
                     "its input reaches the value it was holding, so "
                     "controlled properties do not snap to the stick"))
    active_index: IntProperty(default=0)

    profile_device: EnumProperty(
        name="Controller", items=_device_items,
        description="Controller that profiles are saved from / loaded onto")
    profile_pick: EnumProperty(name="Profile", items=_profile_items)
    profile_name: StringProperty(
        name="Save As", default="",
        description="Profile name (blank = controller name)")
    profile_all: BoolProperty(
        name="Show Profiles for All Controllers", default=False)
    auto_load: BoolProperty(
        name="Auto-Load Profile on Connect", default=False,
        description=("When a controller with an auto-load profile connects "
                     "(or polling is enabled), apply that profile to this "
                     "scene. Overwrites same-named mappings"))


# --------------------------------------------------------------------------
# Driver creation helpers
# --------------------------------------------------------------------------

def _new_mapping(settings, base="Input"):
    m = settings.mappings.add()
    m.name = base or "Input"
    m.prev_name = m.name
    settings.active_index = len(settings.mappings) - 1
    return m


def _target_from_context(context):
    ptr = getattr(context, "button_pointer", None)
    prop = getattr(context, "button_prop", None)
    if ptr is None or prop is None:
        return None
    try:
        if prop.type not in {"FLOAT", "INT", "BOOLEAN"} or prop.is_readonly:
            return None
        idb = ptr.id_data
        if idb is None:
            return None
        path = ptr.path_from_id(prop.identifier)
    except Exception:  # noqa: BLE001
        return None
    return idb, path, prop


def _hovered_index(prop):
    """Index of the array component under the mouse (e.g. 1 for Location Y),
    or -1 if unknown / not an array.

    Blender's Python API doesn't expose the hovered component, but the
    built-in "Copy Data Path" operator knows it and puts e.g. 'location[1]'
    on the clipboard. We read that and restore the clipboard afterwards.
    """
    if getattr(prop, "array_length", 0) <= 0:
        return -1
    wm = bpy.context.window_manager
    old = wm.clipboard
    index = -1
    try:
        bpy.ops.ui.copy_data_path_button(full_path=False)
        m = re.search(r"\[(\d+)\]\s*$", wm.clipboard)
        if m:
            index = int(m.group(1))
    except Exception:  # noqa: BLE001
        pass
    finally:
        wm.clipboard = old
    if index >= prop.array_length:
        index = -1
    return index


def _add_driver(idb, path, prop, scene, mapping_name, index=-1):
    """Create driver(s) on idb.path reading the mapping. Returns count.
    For array properties, index >= 0 drives only that component."""
    is_array = getattr(prop, "array_length", 0) > 0
    single = is_array and index >= 0

    carrier = _carrier()
    if mapping_name not in carrier:
        carrier[mapping_name] = _rt["out"].get((scene.name, mapping_name), 0.0)

    ad = idb.animation_data
    if ad is not None:
        for fc in list(ad.drivers):
            if fc.data_path != path:
                continue
            if single and fc.array_index != index:
                continue
            ad.drivers.remove(fc)

    if single:
        res = idb.driver_add(path, index)
    elif is_array:
        res = idb.driver_add(path, -1)
    else:
        res = idb.driver_add(path)
    fcurves = [res] if isinstance(res, bpy.types.FCurve) else list(res)

    for fc in fcurves:
        for mod in list(fc.modifiers):
            fc.modifiers.remove(mod)
        drv = fc.driver
        drv.type = "SUM"
        var = drv.variables.new()
        var.name = "joy"
        var.type = "SINGLE_PROP"
        tgt = var.targets[0]
        tgt.id_type = "TEXT"
        tgt.id = carrier
        tgt.data_path = _driver_path(mapping_name)
    return len(fcurves)


# --------------------------------------------------------------------------
# Operators
# --------------------------------------------------------------------------

class JOYDRIVER_OT_rescan(Operator):
    bl_idname = "joydriver.rescan"
    bl_label = "Rescan Devices"
    bl_description = "Re-enumerate connected joysticks"

    def execute(self, context):
        if _init() is None:
            self.report({"ERROR"}, _rt["err"] or "pygame unavailable")
            return {"CANCELLED"}
        _rt["idle_since"] = None    # keep SDL alive a while after a manual scan
        _rescan()
        self.report({"INFO"}, "%d device(s) found" % len(_rt["joys"]))
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_add(Operator):
    bl_idname = "joydriver.mapping_add"
    bl_label = "Add Mapping"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        _new_mapping(context.scene.joydriver)
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_remove(Operator):
    bl_idname = "joydriver.mapping_remove"
    bl_label = "Remove Mapping"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return len(context.scene.joydriver.mappings) > 0

    def execute(self, context):
        s = context.scene.joydriver
        s.mappings.remove(s.active_index)
        s.active_index = max(0, min(s.active_index, len(s.mappings) - 1))
        return {"FINISHED"}


class JOYDRIVER_OT_learn(Operator):
    bl_idname = "joydriver.learn"
    bl_label = "Learn"
    bl_description = "Move an axis or press a button on the joystick to assign it"

    @classmethod
    def poll(cls, context):
        return len(context.scene.joydriver.mappings) > 0

    def execute(self, context):
        s = context.scene.joydriver
        m = s.mappings[s.active_index]
        was = m.learning
        for other in s.mappings:
            other.learning = False
        m.learning = not was
        if m.learning:
            s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_copy_path(Operator):
    bl_idname = "joydriver.copy_path"
    bl_label = "Copy Driver Path"
    bl_description = ('Copy the data path for a manual driver '
                      '(Prop: ID type Text, name "BlendJoy")')

    def execute(self, context):
        s = context.scene.joydriver
        if not s.mappings:
            return {"CANCELLED"}
        m = s.mappings[s.active_index]
        context.window_manager.clipboard = _driver_path(m.name)
        self.report({"INFO"}, "Copied: " + _driver_path(m.name))
        return {"FINISHED"}


class JOYDRIVER_OT_drive_property(Operator):
    bl_idname = "joydriver.drive_property"
    bl_label = "Drive with Joystick"
    bl_description = "Create a driver on this property fed by a joystick mapping"
    bl_options = {"REGISTER", "UNDO"}

    use_new: BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return _target_from_context(context) is not None

    def execute(self, context):
        tgt = _target_from_context(context)
        if tgt is None:
            return {"CANCELLED"}
        idb, path, prop = tgt
        index = _hovered_index(prop)   # must run while the button is active
        sc = context.scene
        s = sc.joydriver
        if self.use_new or not s.mappings:
            m = _new_mapping(s, prop.name or prop.identifier)
        else:
            m = s.mappings[s.active_index]
        try:
            n = _add_driver(idb, path, prop, sc, m.name, index)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Could not add driver: %s" % e)
            return {"CANCELLED"}
        s.enabled = True
        if self.use_new:
            m.learning = True
            for other in s.mappings:
                if other.as_pointer() != m.as_pointer():
                    other.learning = False
        where = ("component %d" % index if index >= 0
                 else "%d channel%s" % (n, "" if n == 1 else "s"))
        self.report({"INFO"}, "Driver added (%s) <- '%s'%s" % (
            where, m.name,
            " - move a control to assign it" if self.use_new else ""))
        return {"FINISHED"}


class JOYDRIVER_OT_profile_save(Operator):
    bl_idname = "joydriver.profile_save"
    bl_label = "Save Profile"
    bl_description = ("Save every mapping that uses the selected controller "
                      "to a profile file")

    def execute(self, context):
        s = context.scene.joydriver
        try:
            idx = int(s.profile_device)
        except ValueError:
            idx = -1
        if idx not in _rt["joys"]:
            self.report({"ERROR"}, "Select a connected controller first")
            return {"CANCELLED"}
        cname, guid = _joy_info(idx)
        label = s.profile_name.strip() or cname
        maps = [{f: getattr(m, f) for f in _PROFILE_FIELDS}
                for m in s.mappings if m.device == idx]
        if not maps:
            self.report({"ERROR"}, "No mappings use device %d" % idx)
            return {"CANCELLED"}
        switches = [{"button": sw.button, "mode": sw.mode,
                     "target": sw.target}
                    for sw in s.bank_switches if sw.device == idx]
        data = {"version": 1, "label": label, "controller": cname,
                "guid": guid, "mappings": maps,
                "bank_switches": switches, "bank_count": s.bank_count}
        stem = _safe_filename(label)
        try:
            with open(os.path.join(_profile_dir(), stem + ".json"), "w",
                      encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError as e:
            self.report({"ERROR"}, "Could not write profile: %s" % e)
            return {"CANCELLED"}
        _invalidate_profiles()
        try:
            s.profile_pick = stem
        except TypeError:
            pass
        self.report({"INFO"}, "Saved '%s' (%d mappings)" % (label, len(maps)))
        return {"FINISHED"}


class JOYDRIVER_OT_profile_load(Operator):
    bl_idname = "joydriver.profile_load"
    bl_label = "Load Profile"
    bl_description = ("Apply the profile to the selected controller. Mappings "
                      "with the same name are updated in place (drivers keep "
                      "working); missing ones are created")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.joydriver
        stem = s.profile_pick
        if not stem or stem == "NONE":
            self.report({"ERROR"}, "No profile selected")
            return {"CANCELLED"}
        try:
            idx = int(s.profile_device)
        except ValueError:
            idx = -1
        if idx not in _rt["joys"]:
            self.report({"ERROR"}, "Select a connected controller first")
            return {"CANCELLED"}
        try:
            data, updated, created = _apply_profile(s, stem, idx)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Could not load profile: %s" % e)
            return {"CANCELLED"}

        s.enabled = True
        msg = "Loaded '%s': %d updated, %d new" % (
            data.get("label", stem), updated, created)
        if data.get("guid") and data["guid"] != _joy_info(idx)[1]:
            msg += " (profile was made for a different controller)"
            self.report({"WARNING"}, msg)
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_OT_profile_delete(Operator):
    bl_idname = "joydriver.profile_delete"
    bl_label = "Delete Profile"
    bl_description = "Delete the selected profile file from disk"

    @classmethod
    def poll(cls, context):
        return context.scene.joydriver.profile_pick not in ("", "NONE")

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        s = context.scene.joydriver
        path = os.path.join(_profile_dir(), s.profile_pick + ".json")
        try:
            os.remove(path)
        except OSError as e:
            self.report({"ERROR"}, "Could not delete: %s" % e)
            return {"CANCELLED"}
        _invalidate_profiles()
        self.report({"INFO"}, "Profile deleted")
        return {"FINISHED"}


class JOYDRIVER_OT_profile_set_auto(Operator):
    bl_idname = "joydriver.profile_set_auto"
    bl_label = "Auto-Load"
    bl_description = ("Toggle: apply this profile automatically whenever its "
                      "controller connects (needs 'Auto-Load Profile on "
                      "Connect' enabled in the scene)")

    @classmethod
    def poll(cls, context):
        return context.scene.joydriver.profile_pick not in ("", "NONE")

    def execute(self, context):
        stem = context.scene.joydriver.profile_pick
        data = next((d for st, d in _read_profiles() if st == stem), None)
        guid = data.get("guid") if data else None
        if not guid:
            self.report({"ERROR"}, "Profile has no controller ID")
            return {"CANCELLED"}
        auto = dict(_auto_map())
        if auto.get(guid) == stem:
            del auto[guid]
            msg = "'%s' is no longer auto-loaded" % data.get("label", stem)
        else:
            auto[guid] = stem
            msg = "'%s' will auto-load for %s" % (
                data.get("label", stem), data.get("controller", "this controller"))
        try:
            with open(os.path.join(_profile_dir(), _AUTO_FILE), "w",
                      encoding="utf-8") as f:
                json.dump(auto, f, indent=2)
        except OSError as e:
            self.report({"ERROR"}, "Could not write: %s" % e)
            return {"CANCELLED"}
        _invalidate_profiles()
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_set(Operator):
    bl_idname = "joydriver.bank_set"
    bl_label = "Set Active Bank"
    bl_description = "Make this the active bank"

    bank: IntProperty(default=1, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _set_bank(context.scene, self.bank)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_add(Operator):
    bl_idname = "joydriver.bank_switch_add"
    bl_label = "Add Bank Switch"
    bl_description = "Add a button that changes the active bank, then press it"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.joydriver
        sw = s.bank_switches.add()
        sw.target = min(max(1, s.bank_count), 2)
        for other in s.bank_switches:
            other.learning = False
        sw.learning = True
        s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_remove(Operator):
    bl_idname = "joydriver.bank_switch_remove"
    bl_label = "Remove Bank Switch"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = context.scene
        s = sc.joydriver
        if 0 <= self.index < len(s.bank_switches):
            s.bank_switches.remove(self.index)
        # Indices shift after a removal: drop this scene's switch state.
        for table in (_rt["sw_last"], _rt["sw_prev"]):
            for k in [k for k in table if k[0] == sc.name]:
                del table[k]
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_learn(Operator):
    bl_idname = "joydriver.bank_switch_learn"
    bl_label = "Learn Button"
    bl_description = "Press a joystick button to assign it to this bank switch"

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = context.scene.joydriver
        if not 0 <= self.index < len(s.bank_switches):
            return {"CANCELLED"}
        sw = s.bank_switches[self.index]
        was = sw.learning
        for other in s.bank_switches:
            other.learning = False
        for m in s.mappings:
            m.learning = False
        sw.learning = not was
        if sw.learning:
            s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_profile_open_folder(Operator):
    bl_idname = "joydriver.profile_open_folder"
    bl_label = "Open Profiles Folder"
    bl_description = "Open the folder that stores profile files"

    def execute(self, context):
        bpy.ops.wm.path_open(filepath=_profile_dir())
        return {"FINISHED"}


def _context_menu(self, context):
    if _target_from_context(context) is None:
        return
    layout = self.layout
    layout.separator()
    op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                         text="Drive with New Joystick Input", icon="DRIVER")
    op.use_new = True
    s = context.scene.joydriver
    if s.mappings:
        active = s.mappings[min(s.active_index, len(s.mappings) - 1)]
        op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                             text="Drive with Joystick: %s" % active.name,
                             icon="DRIVER")
        op.use_new = False


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

_SRC_SHORT = {"AXIS": "Axis", "BUTTON": "Btn", "HAT_X": "HatX", "HAT_Y": "HatY"}


class JOYDRIVER_UL_mappings(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        sj = context.scene.joydriver
        row.active = item.bank == 0 or item.bank == sj.active_bank
        row.prop(item, "name", text="", emboss=False, icon="DRIVER")
        if item.learning:
            row.label(text="Listening...", icon="REC")
        else:
            row.label(text="%sDev%d %s %d" % (
                "B%d  " % item.bank if item.bank else "",
                item.device, _SRC_SHORT[item.source], item.index))
        row.label(text="%+.3f" % _out(item.id_data.name, item))


class JOYDRIVER_PT_main(Panel):
    bl_label = "BlendJoy"
    bl_idname = "JOYDRIVER_PT_main"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"

    def draw_header(self, context):
        self.layout.prop(context.scene.joydriver, "enabled", text="")

    def draw(self, context):
        t0 = time.perf_counter()
        try:
            self._draw_body(context)
        finally:
            st = _rt["stats"]
            if st is not None:
                d = time.perf_counter() - t0
                st["panel_n"] += 1
                st["panel_sum"] += d
                st["panel_max"] = max(st["panel_max"], d)

    def _draw_body(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        sc = context.scene
        s = sc.joydriver

        if _rt["err"]:
            box = layout.box()
            box.alert = True
            box.label(text=_rt["err"], icon="ERROR")

        # Devices
        box = layout.box()
        row = box.row()
        row.label(text="Devices", icon="OUTLINER_OB_EMPTY")
        row.operator("joydriver.rescan", text="", icon="FILE_REFRESH")
        if not _rt["joys"]:
            box.label(text="None detected (enable, then rescan)")
            if sys.platform.startswith("linux"):
                box.label(text="Linux: check read access to /dev/input/*", icon="INFO")
                box.label(text="(add your user to the 'input' group, or add a udev rule;")
                box.label(text="Flatpak/Snap Blender needs --device=all or equivalent)")
        for i, j in _rt["joys"].items():
            try:
                box.label(text="%d: %s  (%dA %dB %dH)" % (
                    i, j.get_name(), j.get_numaxes(),
                    j.get_numbuttons(), j.get_numhats()))
            except Exception:  # noqa: BLE001
                pass

        col = layout.column()
        col.prop(s, "rate")
        col.prop(s, "min_change")
        col.prop(s, "force_update")


        if s.bank_count > 1:
            layout.label(text="Active bank: %d of %d" % (
                s.active_bank, s.bank_count), icon="MOD_ARRAY")

        # Mapping list
        row = layout.row()
        row.template_list("JOYDRIVER_UL_mappings", "", s, "mappings",
                          s, "active_index", rows=4)
        col = row.column(align=True)
        col.operator("joydriver.mapping_add", icon="ADD", text="")
        col.operator("joydriver.mapping_remove", icon="REMOVE", text="")

        if not s.mappings:
            layout.label(text="Add a mapping, or right-click a property")
            layout.label(text="and choose 'Drive with New Joystick Input'.")
            return

        m = s.mappings[min(s.active_index, len(s.mappings) - 1)]
        key = (sc.name, m.name)

        box = layout.box()
        row = box.row(align=True)
        row.operator("joydriver.learn",
                     text="Listening..." if m.learning else "Learn Input",
                     icon="REC", depress=m.learning)
        col = box.column()
        col.prop(m, "device")
        col.prop(m, "source")
        col.prop(m, "index")
        col.prop(m, "bank")
        col.separator()
        if m.source == "BUTTON":
            col.prop(m, "button_mode")
        else:
            col.prop(m, "deadzone")
            col.prop(m, "axis_range")
        col.prop(m, "invert")
        col.prop(m, "smoothing")
        col.separator()
        col.prop(m, "out_min")
        col.prop(m, "out_max")
        col.separator()
        raw = _rt["raw"].get(key)
        col.label(text="Input: %s" % ("--" if raw is None else "%+.3f" % raw))
        col.label(text="Output: %+.4f" % _out(sc.name, m))

        box.label(text='Manual driver: ID type Text "%s"' % _CARRIER_NAME)
        row = box.row()
        row.label(text="Path: " + _driver_path(m.name))
        row.operator("joydriver.copy_path", text="", icon="COPYDOWN")


class JOYDRIVER_PT_banks(Panel):
    bl_label = "Banks"
    bl_idname = "JOYDRIVER_PT_banks"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 0
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.joydriver

        layout.prop(s, "bank_count")
        row = layout.row(align=True)
        for b in range(1, s.bank_count + 1):
            op = row.operator("joydriver.bank_set", text=str(b),
                              depress=(b == s.active_bank))
            op.bank = b
        layout.prop(s, "pickup")

        layout.separator()
        row = layout.row()
        row.label(text="Bank Switch Buttons")
        row.operator("joydriver.bank_switch_add", text="", icon="ADD")
        if not s.bank_switches:
            layout.label(text="Press + then a joystick button to add one")
        for i, sw in enumerate(s.bank_switches):
            box = layout.box()
            row = box.row(align=True)
            if sw.learning:
                row.label(text="Press a button...", icon="REC")
            else:
                row.label(text="Dev%d  Button %d" % (sw.device, sw.button))
            op = row.operator("joydriver.bank_switch_learn", text="Learn",
                              depress=sw.learning)
            op.index = i
            op = row.operator("joydriver.bank_switch_remove", text="",
                              icon="X")
            op.index = i
            col = box.column()
            col.prop(sw, "device")
            col.prop(sw, "button")
            col.prop(sw, "mode")
            if sw.mode in {"SELECT", "MOMENTARY"}:
                col.prop(sw, "target")


class JOYDRIVER_PT_profiles(Panel):
    bl_label = "Controller Profiles"
    bl_idname = "JOYDRIVER_PT_profiles"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 1

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.joydriver
        col = layout.column()
        col.prop(s, "profile_device")
        row = col.row(align=True)
        row.prop(s, "profile_pick")
        row.operator("joydriver.profile_load", text="", icon="IMPORT")
        row.operator("joydriver.profile_set_auto", text="", icon="PINNED",
                     depress=_profile_is_auto(s.profile_pick))
        row.operator("joydriver.profile_delete", text="", icon="TRASH")
        col.prop(s, "profile_all")
        col.prop(s, "auto_load")
        if _rt["auto_msg"]:
            col.label(text=_rt["auto_msg"], icon="INFO")
        col.separator()
        row = col.row(align=True)
        row.prop(s, "profile_name")
        row.operator("joydriver.profile_save", text="", icon="EXPORT")
        layout.operator("joydriver.profile_open_folder", icon="FILE_FOLDER")


class JOYDRIVER_PT_monitor(Panel):
    bl_label = "Live Monitor"
    bl_idname = "JOYDRIVER_PT_monitor"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 2

    def draw_header(self, context):
        # Header checkbox: switch off to stop the continuous redraws.
        self.layout.prop(context.scene.joydriver, "live_ui", text="")

    def draw(self, context):
        layout = self.layout
        s = context.scene.joydriver
        if not s.live_ui:
            layout.label(text="Live updating is off (tick the box above)")
            return
        if not _rt["joys"]:
            layout.label(text="No devices detected")
            return
        for i, j in _rt["joys"].items():
            try:
                layout.label(text="Device %d" % i)
                flow = layout.grid_flow(row_major=True, columns=2,
                                        even_columns=True, align=True)
                for a in range(j.get_numaxes()):
                    flow.label(text="A%d  %+.2f" % (a, j.get_axis(a)))
                pressed = [str(b) for b in range(j.get_numbuttons())
                           if j.get_button(b)]
                layout.label(text="Buttons: " + (", ".join(pressed) or "-"))
                for h in range(j.get_numhats()):
                    layout.label(text="Hat %d: %s" % (h, j.get_hat(h)))
            except Exception:  # noqa: BLE001
                pass


class JOYDRIVER_PT_stats(Panel):
    bl_label = "Performance Stats"
    bl_idname = "JOYDRIVER_PT_stats"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 3
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        self.layout.prop(context.scene.joydriver, "show_stats", text="")

    def draw(self, context):
        layout = self.layout
        s = context.scene.joydriver
        if not s.show_stats:
            layout.label(text="Tick the box above to show timings")
            return
        layout.prop(s, "update_method")
        r = _rt["stat_report"]
        if not s.enabled or r is None:
            layout.label(text="Enable polling and move the stick...")
            return
        col = layout.column(align=True)
        col.label(text="Poll loop (plugin cost)")
        col.label(text="   work per tick: %.2f ms avg, %.2f ms max" % (
            r["tick_avg"], r["tick_max"]))
        col.separator()
        col.label(text="Timer cadence (Blender cost)")
        col.label(text="   wanted every %.1f ms" % r["want"])
        col.label(text="   actual: %.1f ms avg, %.1f ms worst" % (
            r["gap_avg"], r["gap_max"]))
        col.separator()
        col.label(text="Activity")
        col.label(text="   ticks/s: %.0f   value writes/s: %.0f   "
                       "viewport redraws/s: %.0f" % (
                           r["rate"], r["writes"], r["tags"]))
        if r.get("eval_n"):
            col.separator()
            col.label(text="Dependency graph evaluation")
            col.label(text="   %.2f ms avg, %.2f ms worst (%d/s)" % (
                r["eval_avg"], r["eval_max"], r["eval_n"]))
        col.separator()
        col.label(text="Drawing")
        col.label(text="   viewport draws/s: %.0f   longest gap: %.0f ms" % (
            r["vp_draws"], r["vp_gap_max"]))
        col.label(text="   main panel code: %.2f ms avg, %.2f ms worst "
                       "(%.0f draws/s)" % (
                           r["panel_avg"], r["panel_max"], r["panel_n"]))
        late = r["gap_avg"] - r["want"]
        if r["tick_avg"] > 0.3 * r["want"]:
            msg = "Verdict: the poll loop itself is heavy"
        elif late > 0.5 * r["want"]:
            msg = "Verdict: Blender is busy between ticks (scene/redraw cost)"
        else:
            msg = "Verdict: plugin and timer look healthy"
        layout.label(text=msg, icon="INFO")


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------

_classes = (
    JOYDRIVER_Mapping,
    JOYDRIVER_BankSwitch,
    JOYDRIVER_Settings,
    JOYDRIVER_OT_rescan,
    JOYDRIVER_OT_mapping_add,
    JOYDRIVER_OT_mapping_remove,
    JOYDRIVER_OT_learn,
    JOYDRIVER_OT_copy_path,
    JOYDRIVER_OT_drive_property,
    JOYDRIVER_OT_profile_save,
    JOYDRIVER_OT_profile_load,
    JOYDRIVER_OT_profile_delete,
    JOYDRIVER_OT_profile_set_auto,
    JOYDRIVER_OT_profile_open_folder,
    JOYDRIVER_OT_bank_set,
    JOYDRIVER_OT_bank_switch_add,
    JOYDRIVER_OT_bank_switch_remove,
    JOYDRIVER_OT_bank_switch_learn,
    JOYDRIVER_UL_mappings,
    JOYDRIVER_PT_main,
    JOYDRIVER_PT_banks,
    JOYDRIVER_PT_profiles,
    JOYDRIVER_PT_monitor,
    JOYDRIVER_PT_stats,
)


@bpy.app.handlers.persistent
def _on_load(*_args):
    _rt["migrated"] = False
    _rt["need_scan"] = True
    _rt["out"] = {}
    _rt["toggle"] = {}
    _rt["last_btn"] = {}
    _rt["sw_last"] = {}
    _rt["sw_prev"] = {}
    _rt["pickup"] = {}


def register():
    for c in _classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.joydriver = PointerProperty(type=JOYDRIVER_Settings)
    bpy.types.UI_MT_button_context_menu.append(_context_menu)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)
    try:
        _draw_handles.append(bpy.types.SpaceView3D.draw_handler_add(
            _vp_draw_cb, (), "WINDOW", "POST_PIXEL"))
    except Exception:  # noqa: BLE001
        pass
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.5, persistent=True)


def unregister():
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    bpy.types.UI_MT_button_context_menu.remove(_context_menu)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    while _draw_handles:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(
                _draw_handles.pop(), "WINDOW")
        except Exception:  # noqa: BLE001
            pass
    del bpy.types.Scene.joydriver
    for c in reversed(_classes):
        bpy.utils.unregister_class(c)
    _shutdown()
