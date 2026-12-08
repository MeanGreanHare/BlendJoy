# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: actions: keyframing, recording and frame jumps."""

import ast
import re
import time

import bpy

from .common import (_carrier, _config_muted, _iter_ids, _mute_for, _redraw_ui, _rt,
                     _toggle_bank_mute, _zero)
from .devices import _detect_input, _virt_down


def _action_down(a):
    j = _rt["joys"].get(a.device)
    if a.input == "BUTTON" and _virt_down(a.device, a.index):
        return True
    if j is None:
        return None
    try:
        if a.input == "BUTTON":
            return bool(j.get_button(_zero(a.index)))
        h = j.get_hat(_zero(a.index))
    except Exception:  # noqa: BLE001
        return None
    return {"HAT_UP": h[1] > 0, "HAT_DOWN": h[1] < 0,
            "HAT_LEFT": h[0] < 0, "HAT_RIGHT": h[0] > 0}[a.input]


def _anim_data(idb):
    """The datablock's animation data, or None (also for types that have
    no such property, or where reading it fails)."""
    try:
        return idb.animation_data
    except Exception:  # noqa: BLE001
        return None


def _find_driven(carrier):
    """(datablock, driver F-curve) for every driver that reads BlendJoy."""
    found = []
    for idb in _iter_ids():
        ad = _anim_data(idb)
        if ad is None:
            continue
        for fc in ad.drivers:
            hit = False
            for var in fc.driver.variables:
                for t in var.targets:
                    if t.id is not None and t.id == carrier:
                        hit = True
            if hit:
                found.append((idb, fc))
    return found


def _retarget_drivers(coll, old, new, names):
    """Point the BlendJoy drivers that live in collection `coll` (its
    objects, their data, shape keys and materials) at carrier `new` instead
    of `old`, for the mappings called `names`. Returns how many drivers."""
    from .common import _in_collection
    n = 0
    for idb, fc in _find_driven(old):
        try:
            if not _in_collection(coll, idb):
                continue
        except Exception:  # noqa: BLE001
            continue
        hit = False
        for var in fc.driver.variables:
            for t in var.targets:
                if t.id is not None and t.id == old and \
                        _path_name(getattr(t, "data_path", "")) in names:
                    t.id = new
                    hit = True
        n += hit
    return n


def _adopt_drivers(coll, new, names):
    """Point every BlendJoy driver inside collection `coll` that reads some
    other BlendJoy carrier, for a mapping in `names`, at carrier `new`.
    Returns how many drivers changed."""
    from .common import _CARRIER_NAME, _in_collection
    n = 0
    for idb in _iter_ids():
        ad = _anim_data(idb)
        if ad is None or not len(ad.drivers):
            continue
        try:
            if not _in_collection(coll, idb):
                continue
        except Exception:  # noqa: BLE001
            continue
        for fc in ad.drivers:
            hit = False
            for var in fc.driver.variables:
                for t in var.targets:
                    tx = t.id
                    if (tx is not None and tx != new
                            and tx.rna_type.identifier == "Text"
                            and tx.name.startswith(_CARRIER_NAME)
                            and _path_name(getattr(t, "data_path", ""))
                            in names):
                        t.id = new
                        hit = True
            n += hit
    return n


_PATH_ATTR = re.compile(r'^(.*?)\.?([A-Za-z_]\w*)$')
_PATH_ITEM = re.compile(r'^(.*?)\[("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|\d+)\]$')


def _path_target(idb, path):
    """Resolve a data path to (owner, kind, name): kind "attr" for an RNA
    property, "item" for a custom property or indexed item."""
    m = _PATH_ITEM.match(path)
    if m:
        owner_path, raw = m.group(1), m.group(2)
        try:
            name = ast.literal_eval(raw)
        except Exception:  # noqa: BLE001
            return None
        kind = "item"
    else:
        m = _PATH_ATTR.match(path)
        if not m:
            return None
        owner_path, name, kind = m.group(1), m.group(2), "attr"
    owner = idb.path_resolve(owner_path) if owner_path else idb
    return owner, kind, name


def _path_get(idb, path, index):
    owner, kind, name = _path_target(idb, path)
    val = getattr(owner, name) if kind == "attr" else owner[name]
    if isinstance(val, (str, bytes)) or not hasattr(val, "__len__"):
        return val
    return val[index]


def _path_set(idb, path, index, value):
    owner, kind, name = _path_target(idb, path)
    cur = getattr(owner, name) if kind == "attr" else owner[name]
    if isinstance(cur, (str, bytes)) or not hasattr(cur, "__len__"):
        if kind == "attr":
            setattr(owner, name, value)
        else:
            owner[name] = value
    else:
        cur[index] = value            # writes through to the property


def _driven_value(idb, fc, depsgraph):
    """The value the driver is producing right now, read from the evaluated
    copy of the datablock (the original keeps its stored, un-driven value)."""
    try:
        ev = idb.evaluated_get(depsgraph)
        return float(_path_get(ev, fc.data_path, fc.array_index))
    except Exception:  # noqa: BLE001
        return None


def _key_one(idb, fc, frame, depsgraph=None, val=None):
    path, idx = fc.data_path, fc.array_index
    # Drivers only change the evaluated copy, so a plain keyframe would
    # record the stored value. Put the driven value on the original first.
    if depsgraph is not None or val is not None:
        if val is None:
            val = _driven_value(idb, fc, depsgraph)
        if val is not None:
            try:
                _path_set(idb, path, idx, val)
            except Exception:  # noqa: BLE001
                pass
    try:
        if idb.keyframe_insert(data_path=path, index=idx, frame=frame):
            return True
    except Exception:  # noqa: BLE001
        pass
    # Some builds refuse to key a driven property. Mute the driver for the
    # instant of the insert (the property already holds the value).
    was = fc.mute
    fc.mute = True
    try:
        return bool(idb.keyframe_insert(data_path=path, index=idx,
                                        frame=frame))
    except Exception:  # noqa: BLE001
        return False
    finally:
        fc.mute = was


def _path_name(path):
    """The mapping name in a driver path like ["Name"], else None."""
    m = re.match(r'^\[("(?:[^"\\]|\\.)*")\]$', path or "")
    if not m:
        return None
    try:
        return ast.literal_eval(m.group(1))
    except Exception:  # noqa: BLE001
        return None


def _apply_mutes(sc):
    """Set each BlendJoy driver's mute from the global switch, its mapping's
    own Mute, and the bank mutes. Drivers whose mapping is not found follow
    the global switch only."""
    s = sc.joydriver
    carrier = _carrier(sc)
    by_name = {m.name: m for m in s.mappings}
    cm = _config_muted(sc)
    total = muted = 0
    for _idb, fc in _find_driven(carrier):
        name = None
        for var in fc.driver.variables:
            for t in var.targets:
                if t.id is not None and t.id == carrier:
                    name = _path_name(getattr(t, "data_path", ""))
        m = by_name.get(name) or by_name.get((name or "").split("#")[0])
        want = cm or (s.drivers_muted if m is None else _mute_for(s, m))
        if fc.mute != want:
            fc.mute = want
        total += 1
        muted += bool(want)
    _rt["act_msg"] = "%d of %d BlendJoy driver(s) muted" % (muted, total)
    _redraw_ui()


def _key_driven(sc):
    """Insert a keyframe at the current frame for every property that a
    BlendJoy driver controls. Returns (keyed, failed)."""
    if sc.joydriver.drivers_muted:
        _rt["act_msg"] = "Drivers are muted: unmute them to key their values"
        return 0, 0
    try:
        depsgraph = bpy.context.evaluated_depsgraph_get()  # brings it up to date
    except Exception:  # noqa: BLE001
        depsgraph = None
    frame = sc.frame_current
    keyed = failed = 0
    skipped = 0
    for idb, fc in _find_driven(_carrier(sc)):
        if fc.mute:
            skipped += 1                # not live: its value is not driven
            continue
        if _key_one(idb, fc, frame, depsgraph):
            keyed += 1
        else:
            failed += 1
    if keyed or failed:
        _rt["act_msg"] = "Frame %d: keyed %d value(s)%s%s" % (
            frame, keyed, ", %d failed" % failed if failed else "",
            ", %d muted skipped" % skipped if skipped else "")
    else:
        _rt["act_msg"] = ("No properties are driven by BlendJoy yet "
                          "(right-click a property > Drive with Joystick)")
    return keyed, failed


def _is_playing():
    try:
        return any(w.screen.is_animation_playing
                   for w in bpy.context.window_manager.windows)
    except Exception:  # noqa: BLE001
        return False


def _rec_stop(msg=None):
    r = _rt["rec"]
    _rt["rec"] = None
    if r is not None:
        _rt["act_msg"] = msg or ("Recording stopped: %d key(s) placed"
                                 % r["count"])
        _redraw_ui()


def _rec_toggle(sc, idx):
    """Arm or disarm record-while-playing for action `idx`."""
    r = _rt["rec"]
    if r is not None:
        _rec_stop()
        return False
    if sc.joydriver.drivers_muted:
        _rt["act_msg"] = "Drivers are muted: unmute them to record"
        _redraw_ui()
        return False
    _rt["rec"] = {"scene": sc.name, "idx": idx, "driven": None,
                  "last": {}, "last_check": None, "count": 0}
    _rt["act_msg"] = "Recording armed: keys are placed while the timeline plays"
    _redraw_ui()
    return True


def _record_tick(sc):
    """While armed and the timeline is playing, key the driven values that
    changed (by more than the minimum) every `interval` frames."""
    r = _rt["rec"]
    if r is None or r["scene"] != sc.name:
        return
    s = sc.joydriver
    if r["idx"] >= len(s.actions):
        _rec_stop()
        return
    a = s.actions[r["idx"]]
    if s.drivers_muted:
        _rec_stop("Recording stopped: drivers were muted")
        return
    if not _is_playing():
        r["last_check"] = None            # start fresh when playback resumes
        return
    frame = sc.frame_current
    lc = r["last_check"]
    if lc is not None:
        if frame == lc:
            return
        if lc < frame < lc + max(1, a.rec_interval):
            return                        # not due yet (a loop restart is)
    r["last_check"] = frame
    if r["driven"] is None:
        r["driven"] = _find_driven(_carrier(sc))
    try:
        depsgraph = bpy.context.evaluated_depsgraph_get()
    except Exception:  # noqa: BLE001
        return
    for idb, fc in r["driven"]:
        try:
            if fc.mute:
                continue                  # muted drivers are not live
            ident = (idb.name, type(idb).__name__, fc.data_path,
                     fc.array_index)
            val = _driven_value(idb, fc, depsgraph)
            if val is None:
                continue
            last = r["last"].get(ident)
            if last is not None and abs(val - last) <= a.rec_min_change:
                continue
            if _key_one(idb, fc, frame, depsgraph, val):
                r["last"][ident] = val
                r["count"] += 1
        except ReferenceError:
            r["driven"] = None            # a datablock went away: rescan
            return
    _rt["act_msg"] = "Recording: %d key(s), frame %d" % (r["count"], frame)
    _redraw_ui()


def _run_action(sc, a):
    if a.kind == "MUTE":
        s = sc.joydriver
        if a.mute_target == "BANK":
            _toggle_bank_mute(s, a.mute_bank)
        elif a.mute_target == "MAPPING":
            m = s.mappings.get(a.mute_mapping)
            if m is not None:
                m.muted = not m.muted
        else:
            s.drivers_muted = not s.drivers_muted
    elif a.kind == "KEY":
        _key_driven(sc)
        if a.advance:
            sc.frame_set(sc.frame_current + a.advance)
    else:
        if a.frames:
            sc.frame_set(sc.frame_current + a.frames)
        _rt["act_msg"] = "Frame %d" % sc.frame_current
    _redraw_ui()


def _process_actions(sc):
    s = sc.joydriver
    now = time.monotonic()
    for i, a in enumerate(s.actions):
        if a.learning:
            continue
        key = (sc.name, i)
        down = _action_down(a)
        if down is None:
            continue
        was = _rt["act_last"].get(key, False)
        _rt["act_last"][key] = down
        if a.kind == "KEY" and a.rec_enabled:
            # Short press (released before long_time): key now.
            # Long press: arm or disarm record-while-playing.
            st = _rt["act_press"].setdefault(key, [0.0, True])
            if down and not was:
                st[0], st[1] = now, False
            elif down and not st[1] and now - st[0] >= a.long_time:
                st[1] = True
                _rec_toggle(sc, i)
            elif was and not down and not st[1]:
                st[1] = True
                _run_action(sc, a)
            continue
        if down and not was:
            _run_action(sc, a)
            _rt["act_next"][key] = now + 0.4        # delay before repeating
        elif down and a.repeat and a.kind == "STEP":
            if now >= _rt["act_next"].get(key, now + 1.0):
                _run_action(sc, a)
                _rt["act_next"][key] = now + 0.1


def _learn_action(a, key, scene_name, idx):
    found = _detect_input(key)
    if found is not None:
        a.device, a.input, a.index = found
        a.learning = False
        _rt["act_last"][(scene_name, idx)] = True   # taught, not fired
