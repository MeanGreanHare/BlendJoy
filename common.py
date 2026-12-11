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
    "enc": {},           # (scope, mapping) -> encoder tick/speed state
    "enc_ticks": {},     # (scope, mapping) -> ticks waiting to be counted (virtual)
    "last_btn": {},      # (scene, mapping) -> bool
    "pg_missing": False, # pygame import failed: offer the install button
    "install": {"state": "idle", "msg": ""},   # idle/running/done/error
    "step": {},          # (scene, mapping) -> current Increment value
    "rate": {},          # (scene, mapping) -> accumulated value in Speed mode
    "rate_in": {},       # (scene, mapping) -> (Speed deflection -1..1, time)
    "scrub": {},         # (scene, action index) -> scrub state
    "py_ok": False,      # Python commands may run (this session only, never saved)
    "cam_check": {},     # scene -> (camera name just set, time)
    "play_dir": {},      # scene -> 1 or -1: the way BlendJoy last started playback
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
    "out": {},           # (scope, mapping) -> current output value
    "virt_btn": {},      # (device, button) -> clicks holding it down in the view
    "vm": {},            # (scope, viewport mapping) -> increment state
    "vm_abs": {},        # (scope, viewport mapping) -> last absolute input
    "vm_t": {},          # scope -> time of the last viewport tick
    "virt_neg": {},      # (scope, mapping) -> clicks on the negative half of a virtual hat
    "virt_axis": {},     # (scope, mapping) -> value (-1..1) of a dragged virtual axis
    "virt_axis_exp": {}, # (scope, mapping) -> time an encoder value runs out
    "virt_pose": {},     # (scope, mapping) -> (dx, dy, rot) the dragged icon is shown at
    "virt_hat_p": {},    # (source, device, hat) -> clicks on the positive half of a real hat
    "virt_hat_n": {},    # (source, device, hat) -> clicks on the negative half
    "virt_over": set(),  # (scope, mapping) real axes a drag is overriding
    "live_pose": {},     # (scope, mapping) -> (dx, dy, rot) an icon shows for a real axis
    "enc_turns": {},     # (scope, mapping) -> ticks an encoder has counted in all
    "enc_angle": {},     # (scope, mapping) -> an Angle-mode encoder's degrees
    "set_st": {},        # (scope, mapping) -> a Button Set's pressed state
    "set_on": {},        # (scope, mapping) -> its chosen button (1-based, 0 none)
    "act_sel": {},       # scene name -> the action shown open in the panel
    "virt_map": {},      # (scope, mapping) -> clicks holding a virtual mapping
    "mirrors": {},       # linked configuration -> (time, Texts its drivers read)
    "linked_err": {},    # linked configuration -> why its carrier could not be written
    "ol_last": {},       # scene -> (active object, active collection) last seen
    "cfgs": {},          # scope -> its settings (scene or collection config)
    "migrated": False,   # legacy Scene-target drivers already converted
    "idle_since": None,  # when polling was last switched off
    "stats": None,       # rolling performance counters
    "stat_report": None, # last completed 1-second report
    "sw_last": {},       # (scene, switch index) -> button was down
    "sw_prev": {},       # (scene, switch index) -> bank before a hold
    "pickup": {},        # (scene, mapping) -> last diff while waiting
    "wave": {},          # (scene, mapping) -> wave generator state
    "anim": {},          # (scene, mapping) -> animation playback state
    "node_err": {},      # (scope, mapping) -> why a Math expression failed
    "pass": {},          # (scope, "~eid.uid") -> the output a Value text line shows
    "rnd_hit": set(),    # (scope, mapping) a Random Integer was clicked
    "eye": {},           # (scope, mapping) -> (r, g, b) an Eyedropper last read
    "ctrl": {},          # (key, tag) -> Number / List controller state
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


def _global_carrier():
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


_LINKED_OWN = ("active_bank", "drivers_muted", "vis_active_tab",
               "vis_active_elem", "active_index")


class _LinkedView:
    """The settings of a linked collection, with the few values that change
    at run time (active bank, mute) taken from the scene's record of it.
    Everything else is read from the linked data; writes to it are dropped."""

    def __init__(self, cfg, state):
        object.__setattr__(self, "_cfg", cfg)
        object.__setattr__(self, "_state", state)

    def __getattr__(self, k):
        st = object.__getattribute__(self, "_state")
        if st is not None and k in _LINKED_OWN:
            return getattr(st, k)
        return getattr(object.__getattribute__(self, "_cfg"), k)

    def __setattr__(self, k, v):
        st = object.__getattribute__(self, "_state")
        if k in _LINKED_OWN:
            if st is not None:
                setattr(st, k, v)
            return
        try:
            setattr(object.__getattribute__(self, "_cfg"), k, v)
        except Exception:  # noqa: BLE001
            pass                        # read-only linked data


def _linked_state(scene, coll):
    """The scene's record of a linked collection's configuration (or None
    before the timer has made it)."""
    if coll is None or _is_writable(coll):
        return None
    try:
        for st in scene.joydriver.linked_state:
            if st.name == coll.name_full:
                return st
    except Exception:  # noqa: BLE001
        pass
    return None


class _Src:
    """One configuration at work: the scene's, or a collection's own. It
    stands in for the Scene wherever the engine takes one: `name` is the
    key its values are stored under, `joydriver` its settings, and every
    other attribute (frame, update_tag...) comes from the real scene."""

    def __init__(self, scene, cfg, name, coll=None):
        self.scene = scene
        self.raw = cfg                  # the real settings (for the UI)
        self.name = name
        self.coll = coll
        self.linked = coll is not None and not _is_writable(coll)
        # A linked collection cannot take values, so what changes while it
        # runs (active bank, mute) is kept on the scene instead.
        self.joydriver = _LinkedView(cfg, _linked_state(scene, coll)) \
            if self.linked else cfg

    @property
    def carrier(self):
        if self.coll is None:
            return None
        if self.linked:
            st = _linked_state(self.scene, self.coll)
            return st.carrier if st is not None else None
        return self.joydriver.carrier

    @property
    def device(self):
        """The scene's own settings: devices, rate, names are shared."""
        return self.scene.joydriver

    def __getattr__(self, k):
        if k in ("scene", "joydriver", "name", "coll", "raw", "linked"):
            raise AttributeError(k)
        return getattr(self.scene, k)


def _scope_key(coll):
    return "C:" + coll.name_full        # = name for local collections


def _coll_by_key(key):
    """The collection a configuration key names ("Name" or, for a linked
    one, "Name [file.blend]")."""
    if not key:
        return None
    for coll in bpy.data.collections:
        if coll.name_full == key:
            return coll
    return None


def _is_writable(idb):
    return idb is not None and getattr(idb, "library", None) is None


def _carrier(sc=None):
    """The Text datablock the drivers of a configuration read: one shared by
    the scenes, or one of a collection's own (so it travels with the
    collection)."""
    if isinstance(sc, _Src) and sc.coll is not None and sc.linked:
        # Its own Text is in the linked file and cannot take values, so a
        # local one carries them (what local drivers read).
        st = _linked_state(sc.scene, sc.coll)
        if st is None:
            return _global_carrier()
        if st.carrier is None:
            try:
                t = bpy.data.texts.new(_CARRIER_NAME + " " + sc.coll.name_full)
                t.use_fake_user = True
                st.carrier = t
            except Exception:  # noqa: BLE001
                return _global_carrier()
        return st.carrier
    if isinstance(sc, _Src) and sc.coll is not None:
        t = sc.joydriver.carrier
        if t is None and sc.linked:
            return _global_carrier()        # nothing to drive: none was made
        if t is None:
            try:
                t = bpy.data.texts.new(_CARRIER_NAME + " " + sc.coll.name)
                t.use_fake_user = True
                sc.joydriver.carrier = t
            except Exception:  # noqa: BLE001
                return _global_carrier()
        return t
    return _global_carrier()


def _scope(idb):
    """The key the values of a Scene's or Collection's configuration are
    stored under."""
    return "C:" + idb.name_full if idb.rna_type.identifier == "Collection" \
        else idb.name


def _real_scene(sc):
    return sc.scene if isinstance(sc, _Src) else sc


def _dev(sc):
    """The settings that belong to the scene itself (devices, rate, ...),
    for a scene or for a configuration source."""
    return _real_scene(sc).joydriver


def _src_for_collection(scene, coll):
    return _Src(scene, coll.joydriver, _scope_key(coll), coll)


def _advanced():
    """Advanced Mode (add-on preferences). Off hides banks, collections,
    commands, viewport mappings and profiles. True when the preference
    cannot be read, so nothing is hidden by accident."""
    try:
        return bool(bpy.context.preferences.addons[
            __package__].preferences.advanced)
    except Exception:  # noqa: BLE001
        return True


class _all_sources:
    """While active, the Source list offers every kind of input, even in
    simple mode: for code that sets a mapping's source itself."""

    def __enter__(self):
        _rt["src_all"] = _rt.get("src_all", 0) + 1

    def __exit__(self, *_a):
        _rt["src_all"] = max(0, _rt.get("src_all", 1) - 1)
        return False


def _set_any(obj, name, value):
    """setattr that accepts any kind of Source, even in simple mode."""
    with _all_sources():
        setattr(obj, name, value)


def _src(scene):
    """The configuration the panels show for `scene`: its own, or the chosen
    collection's."""
    name = getattr(scene.joydriver, "config_source", "")
    if name and _advanced():
        coll = _coll_by_key(name)
        if coll is not None and coll.joydriver.configured:
            return _src_for_collection(scene, coll)
    return _Src(scene, scene.joydriver, getattr(scene, "name", ""))


def _cfg(scene):
    """The settings of the configuration shown for `scene` (the real ones,
    which the panels draw)."""
    return _src(scene).raw


def _src_of(idb):
    """The configuration source that owns settings living on `idb` (a Scene
    or a Collection)."""
    if idb.rna_type.identifier == "Collection":
        scene = next((sc for sc in bpy.data.scenes
                      if any(c.name_full == idb.name_full
                             for c in _scene_collections(sc))),
                     None) or bpy.context.scene
        return _src_for_collection(scene, idb)
    return _Src(idb, idb.joydriver, idb.name)


def _instanced_in(scene, coll):
    """Whether an object of `scene` shows `coll` as a collection instance
    (what "Link" in the file browser makes: an Empty instancing it)."""
    try:
        users = coll.users_dupli_group
    except Exception:  # noqa: BLE001
        users = ()
    for ob in users:
        try:
            if scene in ob.users_scene:
                return True
        except Exception:  # noqa: BLE001
            return True
    return False


def _scene_collections(scene):
    """Collections of `scene` as BlendJoy sees them: those under its master
    collection, plus those shown in it as collection instances (and what is
    under those)."""
    out = list(scene.collection.children_recursive)
    seen = {c.name_full for c in out}
    for coll in bpy.data.collections:
        if coll.name_full in seen or not getattr(
                getattr(coll, "joydriver", None), "configured", False):
            continue
        if _instanced_in(scene, coll):
            out.append(coll)
            seen.add(coll.name_full)
            for ch in coll.children_recursive:
                if ch.name_full not in seen:
                    seen.add(ch.name_full)
                    out.append(ch)
    return out


def _configured_collections(scene):
    """The collections of `scene` that have a configuration of their own
    (linked ones too: they run, their active bank and mute are kept on the
    scene)."""
    out = []
    try:
        for coll in _scene_collections(scene):
            if getattr(getattr(coll, "joydriver", None), "configured", False):
                out.append(coll)
    except Exception:  # noqa: BLE001
        pass
    return out


def _sources(scenes):
    """Every configuration at work: each scene's, then the collections under
    it that have one (a collection used in two scenes runs once)."""
    out, seen = [], set()
    for sc in scenes:
        out.append(_Src(sc, sc.joydriver, sc.name))
        for coll in _configured_collections(sc):
            if coll.name_full not in seen:
                seen.add(coll.name_full)
                out.append(_src_for_collection(sc, coll))
    return out


def _all_owners(linked=False):
    """Everything that can hold a configuration: the scenes and the
    collections that have one (linked ones only when asked: they cannot be
    written to)."""
    return list(bpy.data.scenes) + [
        c for c in bpy.data.collections
        if c.joydriver.configured and (linked or _is_writable(c))]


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
    carrier = _carrier(scene)
    scene = _real_scene(scene)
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
                  "ANIM": (0.0, 1.0), "BUTTON": (0.0, 1.0), "BUTTON_SET": (0.0, 1.0),
                  "NUMBER": (0.0, 1.0), "LIST": (0.0, 1.0), "COLOR": (0.0, 1.0),
                  "RANDOM": (0.0, 1.0), "LOGIC": (0.0, 1.0),
                  "COMPARE": (0.0, 1.0), "MATH": (0.0, 1.0),
                  "EXTERNAL": (0.0, 1.0), "FRAME": (0.0, 1.0),
                  "SMOOTH": (0.0, 1.0)}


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


def _sync_config_list(scene):
    """Keep the Configuration list of `scene` in step with the collections
    that have a configuration. Not for draw code (it adds data)."""
    s = scene.joydriver
    cols = _configured_collections(scene)
    for c in cols:                      # a linked one needs a record
        if not _is_writable(c) and _linked_state(scene, c) is None:
            st = s.linked_state.add()
            st.name = c.name_full
            st.active_bank = c.joydriver.active_bank
            st.drivers_muted = c.joydriver.drivers_muted
            st.active_index = c.joydriver.active_index
            st.vis_active_tab = c.joydriver.vis_active_tab
            st.vis_active_elem = c.joydriver.vis_active_elem
    want = [("", True, False)] + [(c.name_full, False, not _is_writable(c))
                                  for c in cols]
    have = [(it.name, it.is_scene, it.linked) for it in s.config_items]
    cur = getattr(s, "config_source", "")
    idx = next((i for i, w in enumerate(want)
                if w[0] == cur or (not cur and w[1])), 0)
    _rt["cfg_sync"] = True
    try:
        if want != have:
            s.config_items.clear()
            for nm, is_scene, lk in want:
                it = s.config_items.add()
                it.name = nm
                it.is_scene = is_scene
                it.linked = lk
        if s.config_index != idx:
            s.config_index = idx
    finally:
        _rt["cfg_sync"] = False


def _ol_state(scene):
    """(view layer, active object, active collection, change key) of the
    Outliner for `scene`. The key holds the active object, whether it is
    selected (clicking an already active object selects it again) and the
    active collection."""
    vl = bpy.context.view_layer
    if bpy.context.scene != scene:
        vl = scene.view_layers[0]
    ob = vl.objects.active
    lc = vl.active_layer_collection
    sel = bool(ob is not None and ob.select_get(view_layer=vl))
    return vl, ob, lc, (ob.name if ob is not None else "", sel,
                        lc.collection.name if lc is not None else "")


def _select_in_outliner(scene, name):
    """Make collection `name` ("" = the scene's own) the active one of the
    Outliner, so that picking a configuration in the list is followed there.
    """
    try:
        vl, ob, lc, key = _ol_state(scene)

        def find(layer):
            if (layer.collection == scene.collection) if not name else \
                    layer.collection.name_full == name:
                return layer
            for ch in layer.children:
                r = find(ch)
                if r is not None:
                    return r
            return None

        hit = find(vl.layer_collection)
        if hit is not None and hit != lc:
            vl.active_layer_collection = hit
            _rt["ol_last"][scene.name] = _ol_state(scene)[3]
    except Exception:  # noqa: BLE001
        pass


def _in_collection(coll, idb):
    """Whether `idb` belongs to collection `coll` or to one nested inside
    it: an object in it, the data / materials / shape keys of such an
    object, or a collection of the tree itself."""
    tree = {coll.name_full} | {c.name_full for c in coll.children_recursive}
    t = getattr(idb, "rna_type", None)
    kind = getattr(t, "identifier", "")
    if kind == "Collection":
        return idb.name_full in tree
    objs = list(coll.all_objects)
    if kind == "Object":
        return any(o.name_full == idb.name_full for o in objs)
    for o in objs:
        data = getattr(o, "data", None)
        if data is not None and data.name_full == idb.name_full and \
                kind == data.rna_type.identifier:
            return True
        if data is not None and getattr(getattr(data, "shape_keys", None),
                                        "name_full", None) == idb.name_full:
            return True
        for slot in getattr(o, "material_slots", ()):
            mat = getattr(slot, "material", None)
            if mat is not None and mat.name_full == idb.name_full:
                return True
    return False


def _bj_texts_in(coll):
    """The BlendJoy Texts (carriers) read by drivers inside `coll`:
    {Text: [(kind of datablock, driver count), ...]}."""
    found = {}
    for idb in _iter_ids():
        ad = getattr(idb, "animation_data", None) if \
            hasattr(idb, "animation_data") else None
        if ad is None or not len(ad.drivers):
            continue
        try:
            if not _in_collection(coll, idb):
                continue
        except Exception:  # noqa: BLE001
            continue
        kind = idb.rna_type.identifier
        for fc in ad.drivers:
            seen = set()
            for var in fc.driver.variables:
                for tg in var.targets:
                    tx = tg.id
                    if tx is not None and tx.rna_type.identifier == "Text" \
                            and tx.name.startswith(_CARRIER_NAME) \
                            and tx not in seen:
                        seen.add(tx)
                        d = found.setdefault(tx, {})
                        d[kind] = d.get(kind, 0) + 1
    return found


def _mirror_texts(src):
    """For a linked configuration: the Texts its own drivers read (found
    every few seconds), which get the values too."""
    now = time.monotonic()
    ent = _rt["mirrors"].get(src.name)
    if ent is None or now - ent[0] > 3.0:
        texts = []
        try:
            texts = list(_bj_texts_in(src.coll))
        except Exception:  # noqa: BLE001
            pass
        own = src.raw.carrier
        if own is not None and own not in texts:
            texts.append(own)
        loc = _carrier(src)
        texts = [x for x in texts if x != loc]
        ent = _rt["mirrors"][src.name] = (now, texts)
    return list(ent[1])


def _drive_allowed(src, idb):
    """False when `src` is a collection's configuration that only drives
    things inside its collection and `idb` is outside it."""
    if getattr(src, "coll", None) is None:
        return True
    if not getattr(src.joydriver, "restrict_to_collection", False):
        return True
    try:
        return _in_collection(src.coll, idb)
    except Exception:  # noqa: BLE001
        return True


def _follow_outliner(scene):
    """When "Follow Outliner Selection" is on: choose the configuration of
    the collection the user just selected in the Outliner, or of the one
    holding the object just selected. Only collections that have been added
    to the list count."""
    s = scene.joydriver
    if not getattr(s, "sync_outliner", False):
        return
    try:
        vl, ob, lc, key = _ol_state(scene)
    except Exception:  # noqa: BLE001
        return
    last = _rt["ol_last"].get(scene.name)
    _rt["ol_last"][scene.name] = key
    if last is None or last == key:
        return                      # nothing new (first look just notes it)
    cfgs = _configured_collections(scene)
    names = {c.name_full for c in cfgs}
    root = scene.collection

    def pick(colls):
        for k in colls:                         # the collection itself
            if k == root:
                return ""                       # the scene's own
            if k.name_full in names:
                return k.name_full
        best = None
        for k in colls:                         # else the innermost
            for c in cfgs:                      # configured parent
                if any(d.name_full == k.name_full
                       for d in c.children_recursive):
                    n = len(c.children_recursive)
                    if best is None or n < best[0]:
                        best = (n, c.name_full)
        return best[1] if best else None

    target = None
    if ob is not None and key[1] and (key[0] != last[0] or not last[1]):
        inst = getattr(ob, "instance_collection", None)
        target = pick(([inst] if inst is not None else [])
                      + list(ob.users_collection))
    if target is None and key[2] != last[2] and lc is not None:
        target = pick([lc.collection])
    if target is not None and s.config_source != target:
        s.config_source = target
        _sync_config_list(scene)


def _config_muted(src):
    """True when `src` (a configuration) is muted because the scene mutes
    every configuration except the one chosen in the Configuration row."""
    try:
        dev = _dev(src)
        if not getattr(dev, "mute_other_configs", False):
            return False
        return src.name != _src(_real_scene(src)).name
    except Exception:  # noqa: BLE001
        return False


def _clear_learning(s):
    """Stop every Learn that is waiting for input."""
    for m in s.mappings:
        m.learning = False
        m.learning2 = False
        m.set_learn = 0
        m.sub_a.learning = False
        m.sub_b.learning = False
        if m.source in ("NUMBER", "LIST", "RANDOM"):
            m.ctl.learning = False
            m.ctl.learning2 = False
        if m.source == "COLOR":
            for chn in ("cc1", "cc2", "cc3", "cca"):
                getattr(m, chn).learning = False
                getattr(m, chn).learning2 = False
        if m.source == "TRANSFORM":
            for tag in ("sx", "sy", "px", "py", "hx", "hy", "r"):
                ch = getattr(m, "t_" + tag)
                ch.learning = False
                ch.learning2 = False


def _eff_source(m):
    """The kind of input a mapping behaves as. With Advanced Input a pair
    acts as an axis if either input is an axis, else as a hat if either is
    a hat, else as a button."""
    if m.source in ("BUTTON_PAIR", "ENCODER"):
        return "HAT_X"                  # -1 / 0 / +1, so it works like a hat
    if (m.source in ("WAVE", "ANIM", "MULTI", "TRANSFORM", "NUMBER", "LIST",
                     "COLOR", "RANDOM", "LOGIC", "COMPARE", "MATH", "EXTERNAL",
                     "FRAME", "SMOOTH")
            or not getattr(m, "adv_input", False)):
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
    if m.source in ("MULTI", "LOGIC", "COMPARE", "MATH", "EXTERNAL", "FRAME",
                    "SMOOTH"):
        return set()
    if m.source == "TRANSFORM":
        devs = set()
        for t in ("sx", "sy", "px", "py", "hx", "hy", "r"):
            ch = getattr(m, "t_" + t)
            if not ch.virtual:
                devs.add(ch.device)
                if ch.source in ("BUTTON_PAIR", "ENCODER"):
                    devs.add(ch.device2)
        devs.discard(0)
        return devs
    if m.source == "WAVE":
        return set() if m.wave_gate == "ALWAYS" else {m.device}
    if m.source == "ANIM":
        return set() if m.anim_gate == "ALWAYS" else {m.device}
    if m.source in ("NUMBER", "LIST", "RANDOM"):
        ctrl = (m.num_ctrl if m.source == "NUMBER" else
                m.lst_ctrl if m.source == "LIST" else m.rnd_ctrl)
        if not ctrl:
            return set()
        sub = m.ctl
        devs = {sub.device}
        if sub.source in ("BUTTON_PAIR", "ENCODER"):
            devs.add(sub.device2)
        devs.discard(0)
        return devs
    if m.source == "COLOR":
        devs = set()
        if m.col_ctrl:
            for chn in ("cc1", "cc2", "cc3", "cca"):
                sub = getattr(m, chn)
                devs.add(sub.device)
                if sub.source in ("BUTTON_PAIR", "ENCODER"):
                    devs.add(sub.device2)
        devs.discard(0)
        return devs
    if m.source == "BUTTON_SET":
        return set() if getattr(m, "virtual", False) else (
            {b.device for b in m.bset} or {m.device})
    devs = {m.device}
    if m.source in ("BUTTON_PAIR", "ENCODER") or getattr(m, "adv_input", False):
        devs.add(m.device2)
    return devs


def _matches_filter(m, f):
    """Does a mapping show under the list filter `f` ("ALL", "MULTI",
    "WAVE" or "D<n>")? A Multi-Source only shows under "MULTI", even when
    both of its inputs are on one controller."""
    if f in ("", "ALL"):
        return True
    if f == "MULTI":
        return m.source in ("MULTI", "TRANSFORM")
    if f == "VIRTUAL":
        return bool(getattr(m, "virtual", False))
    if f == "WAVE":
        return ((m.source == "WAVE" and m.wave_gate == "ALWAYS")
                or (m.source == "ANIM" and m.anim_gate == "ALWAYS"))
    try:
        return int(f[1:]) in _mapping_devices(m)
    except ValueError:
        return True


def _is_trigger(m):
    """An axis marked as a trigger: it rests at -1 and reads +1 fully
    pulled. Not offered together with Advanced Input."""
    return (m.source == "AXIS" and bool(getattr(m, "trigger", False))
            and not getattr(m, "adv_input", False))


def _is_angle(m):
    """An encoder in Angle mode: its output is the angle it was turned to."""
    return m.source == "ENCODER" and getattr(m, "hat_mode", "") == "ANGLE"


def _is_hat(m):
    return _eff_source(m) in ("HAT_X", "HAT_Y")


def _mode_of(m):
    """What an input does with its value: "RATE" (Speed mode: the input sets
    how fast the value moves), "STEP" (Increment: presses step the value),
    or None (Absolute / Hold / Toggle / Momentary and so on)."""
    if m.source == "ENCODER":           # Speed, or else a step for each tick
        if getattr(m, "hat_mode", "") == "ANGLE":
            return None
        return "RATE" if getattr(m, "hat_mode", "") == "RATE" else "STEP"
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
    return math.pi / 180.0 if getattr(m, "out_degrees", False) else 1.0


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
# Bank names and colors
# --------------------------------------------------------------------------

MAX_BANKS = 128

# Default bank colors (sRGB, as shown in the color swatches).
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

    name = "Bank 0"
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
    """The name/color entry of bank `n` (1-based; 0 is "All"), or None while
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
        return "Bank 0"
    e = _bank_entry(s, n)
    name = e.name.strip() if e is not None else ""
    if not name:
        name = ("B%d" if short else "Bank %d") % n
    return name + _owner_suffix(s)


def _copy_mapping_driver(context, src, name):
    """"Copy as New Driver": remember mapping `name` of configuration `src`
    so that right-clicking a property offers to paste a driver for it.
    Returns a message, or None when the mapping is gone."""
    s = src.joydriver
    k = next((k for k, m in enumerate(s.mappings)
              if m.name == name.split("#")[0]), -1)
    if k < 0:
        return None
    s.active_index = k
    carrier = _carrier(src)
    try:
        if name not in carrier:
            carrier[name] = _rt["out"].get((src.name, name), 0.0)
    except Exception:  # noqa: BLE001
        pass
    _rt["copied_driver"] = name
    context.window_manager.clipboard = _driver_path(name)
    return ("Copied the driver for '%s'. Right-click a property and choose "
            "'Paste Joystick Driver: %s'" % (name, name))


def _is_linked_owner(idb):
    """Whether datablock `idb` (the owner of a configuration) is linked."""
    return getattr(idb, "library", None) is not None


def _abank(s):
    """The active bank of settings `s` as the panels should show it. For a
    linked collection that is the scene's record, not the linked data's
    saved value."""
    try:
        idb = s.id_data
        if idb.rna_type.identifier == "Collection" and \
                getattr(idb, "library", None) is not None:
            for st in bpy.context.scene.joydriver.linked_state:
                if st.name == idb.name_full:
                    return st.active_bank
    except Exception:  # noqa: BLE001
        pass
    return s.active_bank


def _shown_bank(s):
    """The bank whose settings are shown: the active one, or the one
    selected in the Banks list while All is active."""
    if _abank(s):
        return _abank(s)
    return min(max(1, s.bank_list_index + 1), max(1, s.bank_count))


def _bank_locked(s, n):
    """True when the nodes of bank `n` (0 is All) are locked against
    editing in the controller view."""
    if isinstance(s, _LinkedView):
        return True                     # linked data cannot be edited
    try:
        if n == 0:
            return bool(s.bank_all_lock)
        e = _bank_entry(s, n)
        return bool(e is not None and e.lock)
    except Exception:  # noqa: BLE001
        return False


def _bank0_switch(s):
    """The bank switch button that selects bank 0, or None."""
    return next((x for x in s.bank_switches
                 if x.mode in {"SELECT", "MOMENTARY"} and x.target == 0),
                None)


def _draw_all_row(layout, s):
    """Bank 0 as the first row of the bank list: its name, the switch that
    selects it, the dot that selects it and the lock."""
    row = layout.row(align=True)
    sw = row.row(align=True)
    sw.scale_x = 0.5
    sw.label(text="", icon="BLANK1")
    row.label(text=_bank_name(s, 0))
    al = row.row(align=True)
    al.scale_x = 0.8
    swt = _bank0_switch(s)
    if swt is not None:
        al.prop(swt, "alias", text="", emboss=False,
                placeholder="Dev%d  Button %d" % (swt.device, swt.button))
    else:
        al.label(text="")
    on = _abank(s) == 0
    row.operator("joydriver.bank_set", text="", depress=on,
                 icon="RADIOBUT_ON" if on else "RADIOBUT_OFF").bank = 0
    row.label(text="", icon="BLANK1")
    row.prop(s, "bank_all_lock", text="", emboss=False,
             icon="LOCKED" if s.bank_all_lock else "UNLOCKED")
    row.label(text="", icon="BLANK1")
    row.label(text="", icon="BLANK1")


def _bank_label(s, n):
    """What a bank's tab shows in the controller view: its Label, else its
    name."""
    e = _bank_entry(s, n)
    text = e.label.strip() if e is not None else ""
    return text or _bank_name(s, n)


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
    """A bank's color as an (r, g, b) tuple of 0..1 sRGB values."""
    e = _bank_entry(s, n)
    if e is not None:
        return tuple(e.color)
    return _BANK_COLORS[(max(1, n) - 1) % len(_BANK_COLORS)]
