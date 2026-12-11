# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: actions: keyframing, recording and frame jumps."""

import ast
import math
import re
import time

import bpy

from .common import (_abank, _carrier, _config_muted, _eff_source, _iter_ids, _mode_of,
                     _mute_for, _real_scene, _redraw_ui, _rt,
                     _toggle_bank_mute, _zero)
from .bankmask import is_on
from .devices import _detect_input, _read_raw, _virt_down


def _virt_action_down(sc, a):
    """True while the virtual button (or Button Set button) an action names
    is held down by a click in the controller view."""
    m = sc.joydriver.mappings.get(a.virtual)
    if m is None or not getattr(m, "virtual", False):
        return False
    name = (a.virtual if m.source != "BUTTON_SET"
            else "%s#%d" % (a.virtual, a.virtual_cell))
    return _rt["virt_map"].get((sc.name, name), 0) > 0


def _action_down(a, sc=None):
    if a.virtual:
        return None if sc is None else _virt_action_down(sc, a)
    if a.input in _AXIS_INPUTS and sc is not None:
        d = _axis_dir(sc, a)            # either way counts as a press
        return None if d is None else d != 0
    j = _rt["joys"].get(a.device)
    if a.input == "BUTTON" and _virt_down(a.device, a.index):
        return True
    if a.input == "BUTTON":
        if j is None:
            return None
        try:
            return bool(j.get_button(_zero(a.index)))
        except Exception:  # noqa: BLE001
            return None
    d = _hat_axis(a)                # a hat direction, clicks included
    if d is None:
        return None
    return d > 0 if a.input in ("HAT_UP", "HAT_RIGHT") else d < 0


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


def _log_action():
    """Also write the action's result to the system console, where it can be
    copied."""
    if _rt["act_msg"]:
        print("BlendJoy: " + _rt["act_msg"], flush=True)


def _frame_range(sc):
    if getattr(sc, "use_preview_range", False):
        return sc.frame_preview_start, sc.frame_preview_end
    return sc.frame_start, sc.frame_end


def _play_override():
    """The window to run the playback operators in (a timer has none)."""
    try:
        for w in bpy.context.window_manager.windows:
            return {"window": w, "screen": w.screen}
    except Exception:  # noqa: BLE001
        pass
    return None


def _play(sc, direction):
    """Play in a direction; pressing again (or the other way's button while
    playing that way) pauses. Playing the other way switches direction."""
    ov = _play_override()
    if ov is None:
        _rt["act_msg"] = "No window to play in"
        return
    playing = _is_playing()
    with bpy.context.temp_override(**ov):
        if playing:
            bpy.ops.screen.animation_cancel(restore_frame=False)
            if _rt["play_dir"].get(sc.name, 1) == direction:
                _rt["act_msg"] = "Paused at frame %d" % sc.frame_current
                return
        bpy.ops.screen.animation_play(reverse=direction < 0)
    _rt["play_dir"][sc.name] = direction
    _rt["act_msg"] = "Playing " + ("backward" if direction < 0 else "forward")


def _stop(sc):
    """Stop playback and go to the first frame (of the preview range when
    one is on)."""
    ov = _play_override()
    if ov is not None and _is_playing():
        with bpy.context.temp_override(**ov):
            bpy.ops.screen.animation_cancel(restore_frame=False)
    sc.frame_set(_frame_range(sc)[0])
    _rt["play_dir"][sc.name] = 1
    _rt["act_msg"] = "Stopped at frame %d" % sc.frame_current


def _cameras(sc):
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    return sorted((o for o in sc.objects if o.type == "CAMERA"),
                  key=lambda o: o.name)


def _view_layer(sc):
    """The view layer the person is working in (a timer has no context)."""
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    try:
        ov = _play_override()
        win = ov["window"] if ov else None
        if win is not None and win.scene == sc:
            return win.view_layer
        return sc.view_layers[0]
    except Exception:  # noqa: BLE001
        return None


def _bind_marker(sc, target):
    """With camera markers in the timeline, the marker decides the scene
    camera and puts it back on the next update. Bind the new camera to a
    marker at the current frame, as Bind Camera to Markers does. Returns the
    frame, or None when no marker binds a camera."""
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    marks = getattr(sc, "timeline_markers", None)
    if marks is None or not any(getattr(mk, "camera", None) for mk in marks):
        return None
    f = sc.frame_current
    mk = next((m for m in marks if m.frame == f), None)
    if mk is None:
        mk = marks.new(target.name, frame=f)
    mk.camera = target
    return f


def _snap_area(sc, win, area, target, notes):
    """Put one 3D viewport into the view through `target`. Uses Blender's own
    Set Active Object as Camera (Ctrl+Numpad 0), which sets the scene camera
    and the viewport's camera view; falls back to setting the view directly.
    Returns how many viewports were switched."""
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    region = next((r for r in getattr(area, "regions", ())
                   if r.type == "WINDOW"), None)
    kw = {"window": win, "area": area, "scene": sc, "active_object": target,
          "object": target}
    vl = _view_layer(sc)
    if vl is not None:
        kw["view_layer"] = vl
    if region is not None:
        kw["region"] = region
    try:
        with bpy.context.temp_override(**kw):
            res = bpy.ops.view3d.object_as_camera()
        if "FINISHED" in res:
            return 1
        notes.append("Set Active Object as Camera returned %s" % res)
    except Exception as e:  # noqa: BLE001
        notes.append("Set Active Object as Camera failed (%s)" % e)
    n = 0
    for sp in area.spaces:
        if sp.type != "VIEW_3D":
            continue
        if getattr(sp, "use_local_camera", False):
            sp.camera = target
        sp.region_3d.view_perspective = "CAMERA"
        n += 1
    return n


def _camera_extras(sc, a, target):
    """Select the camera and put the 3D viewports into camera view. Returns
    a note for anything that did not work."""
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    ov = _play_override()
    win = ov["window"] if ov else None
    notes = []
    if a.camera_select:
        try:
            vl = (win.view_layer if win is not None and win.scene == sc
                  else sc.view_layers[0])
            for o in vl.objects:
                if o.select_get(view_layer=vl):
                    o.select_set(False, view_layer=vl)
            target.select_set(True, view_layer=vl)
            vl.objects.active = target
        except Exception as e:  # noqa: BLE001
            notes.append("could not select it (%s)" % e)
    if a.camera_view:
        n = 0
        try:
            for w in bpy.context.window_manager.windows:
                if w.scene != sc:
                    continue
                for area in w.screen.areas:
                    if area.type != "VIEW_3D":
                        continue
                    n += _snap_area(sc, w, area, target, notes)
                    area.tag_redraw()
        except Exception as e:  # noqa: BLE001
            notes.append("could not switch the viewport (%s)" % e)
        if not n and not notes:
            notes.append("no 3D viewport of scene %r found (windows: %s)" % (
                sc.name, "; ".join(
                    "%s%s [%s]" % (
                        getattr(w.scene, "name", "?"),
                        "" if w.scene == sc else " (not this scene)",
                        ",".join(ar.type for ar in w.screen.areas))
                    for w in bpy.context.window_manager.windows)))
        elif n:
            notes.append("%d viewport(s) switched to camera view" % n)
    return ("; " + "; ".join(notes)) if notes else ""


def _change_camera(sc, a, sign=1):
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    cams = _cameras(sc)
    if a.camera_mode == "PICK":
        target = next((o for o in cams if o.name == a.camera_object), None)
    elif not cams:
        target = None
    else:
        cur = sc.camera
        if a.camera_select:
            # follow the camera the person selected by hand
            vl = _view_layer(sc)
            act = vl.objects.active if vl is not None else None
            if act is not None and act in cams:
                cur = act
        i = cams.index(cur) if cur in cams else -1
        step = (-1 if a.camera_mode == "PREV" else 1) * (1 if sign >= 0
                                                         else -1)
        target = cams[(i + step) % len(cams)] if i >= 0 else (
            cams[0] if step > 0 else cams[-1])
    if target is None:
        _rt["act_msg"] = ("No camera to switch to: the scene has %d "
                          "camera(s)%s" % (
                              len(cams), " and %r is not one of them"
                              % a.camera_object if a.camera_mode == "PICK"
                              else ""))
        return
    try:
        sc.camera = target
    except Exception as e:  # noqa: BLE001
        _rt["act_msg"] = "Camera change failed: %s" % e
        return
    pos = next((k for k, o in enumerate(cams) if o == target), -1)
    msg = "Camera: %s (%d of %d: %s)" % (
        target.name, pos + 1, len(cams), ", ".join(o.name for o in cams))
    _rt["cam_check"][sc.name] = (target.name, time.monotonic())
    if a.camera_marker:
        try:
            f = _bind_marker(sc, target)
        except Exception as e:  # noqa: BLE001
            f = None
            msg += "; could not bind a marker (%s)" % e
        if f is not None:
            msg += "; bound to a marker at frame %d" % f
    msg += _camera_extras(sc, a, target)
    _camera_debug(sc)
    if sc.camera != target:
        msg = "Camera change was refused: the scene camera is still %s" % (
            sc.camera.name if sc.camera else "none")
    elif any(getattr(mk, "camera", None)
             for mk in getattr(sc, "timeline_markers", ())):
        msg += (". Timeline markers bind cameras, so the camera goes back "
                "to the marker's camera when the frame changes")
    _rt["act_msg"] = msg


def _scrub(sc, idx, a):
    """Move the current frame with a mapping. Encoder: ticks times Frames per
    Tick. Any other input in Speed mode: its deflection is a velocity.
    Absolute axis: the position is the place in the frame range."""
    s = sc.joydriver
    m = s.mappings.get(a.scrub_mapping)
    if m is None:
        return
    key = (sc.name, m.name)
    st = _rt["scrub"].setdefault((sc.name, idx), {"acc": 0.0, "t": None})
    now = time.perf_counter()
    dt = 0.0 if st["t"] is None else min(max(now - st["t"], 0.0), 0.25)
    st["t"] = now
    delta = None
    if m.source == "ENCODER":
        total = _rt["enc_turns"].get(key, 0)
        last = st.get("turns")
        st["turns"] = total
        if last is not None and total != last:
            delta = (total - last) * a.scrub_frames * (
                -1.0 if m.invert else 1.0)
    elif _mode_of(m) == "RATE":
        rate, t = _rt["rate_in"].get(key, (0.0, 0.0))
        if rate and now - t < 0.3:
            delta = rate * a.scrub_speed * dt
    elif _eff_source(m) == "AXIS":
        out = _rt["out"].get(key)
        if out is not None and out != st.get("out"):
            first = "out" not in st
            st["out"] = out
            k = math.pi / 180.0 if getattr(m, "out_degrees", False) else 1.0
            span = m.out_max - m.out_min
            if span and not first:
                t = max(0.0, min(1.0, (out / k - m.out_min) / span))
                lo, hi = _frame_range(sc)
                new = lo + int(round(t * (hi - lo)))
                if new != sc.frame_current:
                    sc.frame_set(new)
                    _rt["act_msg"] = "Frame %d" % new
                    _redraw_ui()
            return
    if not delta:
        return
    st["acc"] += delta
    n = int(st["acc"])
    if not n:
        return
    st["acc"] -= n
    lo, hi = _frame_range(sc)
    new = sc.frame_current + n
    if a.scrub_wrap and hi > lo:
        new = lo + (new - lo) % (hi - lo + 1)
    else:
        new = max(lo, min(hi, new))
    if new != sc.frame_current:
        sc.frame_set(new)
        _rt["act_msg"] = "Frame %d" % new
        _redraw_ui()


def _action_bank_on(s, a):
    """Whether an action works in the active bank (bank 0 included: it has
    its own switch in the action's bank list)."""
    try:
        b = _abank(s)
        return is_on(a.banks_off, b)
    except (AttributeError, IndexError):
        return True                 # no bank information: it works


def _hat_axis(a):
    """-1, 0 or 1: the way the hat of an action is held along its own axis
    (right and up are positive), counting clicks in the controller view.
    None when the controller is not there."""
    src = "HAT_X" if a.input in ("HAT_LEFT", "HAT_RIGHT", "HAT_X") \
        else "HAT_Y"
    raw = _read_raw(src, a.device, a.index)
    if raw is None:
        return None
    return (raw > 0.5) - (raw < -0.5)


_AXIS_INPUTS = ("HAT_X", "HAT_Y", "BUTTON_PAIR")
# commands that have an opposite: the negative way of a hat or the second
# button of a pair runs it (Play / Reverse, Jump + / -, next / previous ...)
_SIGNED = ("PLAY", "REVERSE", "STEP", "JUMP", "CAMERA")


def _axis_input(sc, a):
    """True when the command's input has two ways: a Hat Up / Down, a Hat
    Left / Right, a Button Pair, or a virtual hat or button pair."""
    if a.virtual:
        m = sc.joydriver.mappings.get(a.virtual)
        return (m is not None and getattr(m, "virtual", False)
                and m.source in ("HAT_X", "HAT_Y", "BUTTON_PAIR", "ENCODER"))
    return a.input in _AXIS_INPUTS


def _axis_dir(sc, a):
    """1, -1 or 0: which way a two-way input is held (up / right / first
    button is 1). None when the controller is not there."""
    if a.virtual:
        m = sc.joydriver.mappings.get(a.virtual)
        if m is None:
            return None
        key = (sc.name, m.name)
        return ((1 if _rt["virt_map"].get(key, 0) > 0 else 0)
                - (1 if _rt["virt_neg"].get(key, 0) > 0 else 0))
    if a.input == "BUTTON_PAIR":
        p = _read_raw("BUTTON", a.device, a.index)
        n = _read_raw("BUTTON", a.device2, a.index2)
        if p is None and n is None:
            return None
        return (1 if (p or 0.0) > 0.5 else 0) - (1 if (n or 0.0) > 0.5
                                                  else 0)
    if a.input in ("HAT_X", "HAT_Y"):
        raw = _read_raw(a.input, a.device, a.index)
        if raw is None:
            return None
        return (raw > 0.5) - (raw < -0.5)
    return _hat_axis(a)


def _jump(sc, a, sign):
    """Go to the next (or previous) frame of the action's list."""
    from .timecode import pick, to_timecode
    sc = _real_scene(sc)
    frames = [e.frame for e in a.jump_frames]
    if not frames:
        _rt["act_msg"] = "The list %r has no frames yet" % a.jump_name
        return
    target = pick(frames, sc.frame_current, sign, a.jump_wrap)
    if target is None:
        _rt["act_msg"] = "%s: no %s frame (Wrap to Start is off)" % (
            a.jump_name, "later" if sign >= 0 else "earlier")
        return
    sc.frame_set(target)
    r = sc.render
    _rt["act_msg"] = "%s: frame %d (%s)" % (
        a.jump_name, target, to_timecode(target, r.fps / (r.fps_base or 1.0)))


def _key_camera(sc):
    """Add a keyframe that switches to the active camera: a timeline marker
    at the current frame bound to the scene camera (what Bind Camera to
    Markers does). An existing marker at the frame is rebound."""
    sc = _real_scene(sc)
    cam = sc.camera
    if cam is None:
        _rt["act_msg"] = "The scene has no active camera to key"
        return
    f = sc.frame_current
    marks = sc.timeline_markers
    mk = next((m for m in marks if m.frame == f), None)
    if mk is None:
        mk = marks.new(cam.name, frame=f)
    mk.camera = cam
    _rt["act_msg"] = "Camera keyed: %s from frame %d" % (cam.name, f)


def _run_python(sc, a):
    """Run the Python command or script of a command mapping. Only after the
    person allowed Python commands in this session (a file never carries
    that), and with errors reported, not raised."""
    import traceback
    real = _real_scene(sc)
    if not _rt["py_ok"]:
        _rt["act_msg"] = ("Python commands are off: use Allow Python "
                          "Commands in the Command Mappings panel")
        return
    if a.py_mode == "TEXT":
        txt = a.py_text
        if txt is None:
            _rt["act_msg"] = "The Python command has no script chosen"
            return
        code, name = txt.as_string(), txt.name
    else:
        code, name = a.py_line, "<BlendJoy command>"
    if not code.strip():
        _rt["act_msg"] = "The Python command is empty"
        return
    ns = {"__name__": "blendjoy_command", "bpy": bpy, "scene": real,
          "command": a}
    ov = _play_override() or {}
    try:
        with bpy.context.temp_override(scene=real, **ov):
            exec(compile(code, name, "exec"), ns)    # noqa: S102
        _rt["act_msg"] = "Python ran: " + (name if a.py_mode == "TEXT"
                                           else code.strip()[:40])
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _rt["act_msg"] = "Python failed: %s: %s" % (type(e).__name__, e)


def _run_action(sc, a, sign=1):
    if a.kind == "PYTHON":
        _run_python(sc, a)
    elif a.kind == "JUMP":
        _jump(sc, a, sign)
    elif a.kind == "KEYCAM":
        _key_camera(sc)
    elif a.kind == "PLAY":
        _play(sc, 1 if sign >= 0 else -1)
    elif a.kind == "REVERSE":
        _play(sc, -1 if sign >= 0 else 1)
    elif a.kind == "STOP":
        _stop(sc)
    elif a.kind == "CAMERA":
        _change_camera(sc, a, sign)
    elif a.kind == "MUTE":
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
            sc.frame_set(sc.frame_current + a.frames * (1 if sign >= 0
                                                        else -1))
        _rt["act_msg"] = "Frame %d" % sc.frame_current
    _log_action()
    _redraw_ui()


def _foreign_handlers():
    """Modules other than BlendJoy that have handlers which run when the
    scene updates or the frame changes: the usual way another add-on changes
    the scene camera."""
    mine = (__package__ or "blendjoy").split(".")[-1]
    found = []
    try:
        for hname in ("frame_change_pre", "frame_change_post",
                      "depsgraph_update_pre", "depsgraph_update_post"):
            for f in getattr(bpy.app.handlers, hname, ()):
                mod = getattr(f, "__module__", "") or "?"
                if mine in mod or mod.startswith("bpy"):
                    continue
                item = "%s (%s)" % (mod, hname)
                if item not in found:
                    found.append(item)
    except Exception:  # noqa: BLE001
        pass
    return found


def _camera_debug(sc):
    """One console line about everything that can set the scene camera."""
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    parts = ["scene %r" % sc.name]
    try:
        parts.append("library=%s" % (sc.library.filepath if sc.library
                                     else None))
        parts.append("window scenes=%s" % [
            w.scene.name for w in bpy.context.window_manager.windows])
        parts.append("scenes with actions=%s" % [
            "%s:%d" % (x.name, len(x.joydriver.actions))
            for x in bpy.data.scenes if len(x.joydriver.actions)])
    except Exception as e:  # noqa: BLE001
        parts.append("scene info failed (%s)" % e)
    try:
        parts.append("camera markers=%s" % [
            "%d:%s" % (mk.frame, mk.camera.name) for mk in sc.timeline_markers
            if getattr(mk, "camera", None)])
        parts.append("markers total=%d" % len(sc.timeline_markers))
    except Exception as e:  # noqa: BLE001
        parts.append("markers failed (%s)" % e)
    try:
        se = sc.sequence_editor
        strips = []
        if se is not None:
            for st in (getattr(se, "strips_all", None)
                       or getattr(se, "sequences_all", ())):
                cam = getattr(st, "scene_camera", None)
                if st.type == "SCENE":
                    strips.append("%s->%s cam=%s" % (
                        st.name, getattr(st.scene, "name", "?"),
                        cam.name if cam else None))
        parts.append("scene strips=%s" % strips)
    except Exception as e:  # noqa: BLE001
        parts.append("strips failed (%s)" % e)
    try:
        parts.append("frame=%d playing=%s" % (sc.frame_current,
                                              _is_playing()))
    except Exception:  # noqa: BLE001
        pass
    print("BlendJoy camera debug: " + "; ".join(parts), flush=True)


def _camera_check(sc, now):
    """A moment after Change Camera, see whether the scene camera is still
    the one that was set, and say so if something changed it back."""
    sc = _real_scene(sc)        # a collection's configuration stands in for it
    chk = _rt["cam_check"].get(sc.name)
    if chk is None or now - chk[1] < 0.3:
        return
    del _rt["cam_check"][sc.name]
    cur = sc.camera.name if sc.camera else "none"
    if cur != chk[0]:
        n = sum(1 for mk in getattr(sc, "timeline_markers", ())
                if getattr(mk, "camera", None))
        _rt["act_msg"] = ("The scene camera went back to %s right after "
                          "%s was set: %s" % (
                              cur, chk[0],
                              "%d timeline marker(s) bind cameras" % n if n
                              else "no timeline marker binds a camera, so "
                              "another add-on or a handler is changing it. "
                              "Handlers from other add-ons: " + (
                                  ", ".join(_foreign_handlers()[:6])
                                  or "none found")))
        _log_action()
        _camera_debug(sc)
        _redraw_ui()


def _process_actions(sc):
    s = sc.joydriver
    now = time.monotonic()
    _camera_check(sc, now)
    for i, a in enumerate(s.actions):
        if a.learning or a.learning2:
            continue
        key = (sc.name, i)
        on = _action_bank_on(s, a)
        if a.kind == "SCRUB":
            if on:
                _scrub(sc, i, a)
            else:
                _rt["scrub"].pop((sc.name, i), None)   # no jump on return
            continue
        two_way = a.kind in _SIGNED and _axis_input(sc, a)
        if two_way or (a.kind == "JUMP" and a.input != "BUTTON"
                       and not a.virtual):
            d = _axis_dir(sc, a)        # positive: the command, negative: opposite
            if d is None:
                continue
            last = _rt["act_last"].get(key, 0)
            _rt["act_last"][key] = d
            if on and d and d != last:
                _run_action(sc, a, d)
                _rt["act_next"][key] = now + 0.4
            elif (on and d and a.repeat and a.kind == "STEP"
                  and now >= _rt["act_next"].get(key, now + 1.0)):
                _run_action(sc, a, d)
                _rt["act_next"][key] = now + 0.1
            continue
        down = _action_down(a, sc)
        if down is None:
            continue
        if not on:
            _rt["act_last"][key] = down     # held while switching: no fire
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
            _run_action(sc, a, -1 if a.kind == "JUMP" and a.jump_reverse
                        else 1)
            _rt["act_next"][key] = now + 0.4        # delay before repeating
        elif down and a.repeat and a.kind == "STEP":
            if now >= _rt["act_next"].get(key, now + 1.0):
                _run_action(sc, a)
                _rt["act_next"][key] = now + 0.1


def _learn_action(a, key, scene_name, idx):
    found = _detect_input(key)
    if found is None:
        return
    dev, kind, idx_ = found
    if a.input == "BUTTON_PAIR":
        if kind != "BUTTON":
            return                      # a pair takes buttons only
        a.device, a.index = dev, idx_
        a.learning = False
        a.learning2 = True              # now the second button
    elif a.input in ("HAT_X", "HAT_Y"):
        if kind == "BUTTON":
            return                      # a hat is wanted
        a.device, a.index = dev, idx_
        a.input = ("HAT_Y" if kind in ("HAT_UP", "HAT_DOWN") else "HAT_X")
        a.learning = False
    else:
        a.device, a.input, a.index = dev, kind, idx_
        a.learning = False
    _rt["act_last"][(scene_name, idx)] = True   # taught, not fired


def _learn_action2(a, key, scene_name, idx):
    """The second button of a Button Pair."""
    found = _detect_input(key)
    if found is not None and found[1] == "BUTTON":
        a.device2, _kind, a.index2 = found
        a.learning2 = False
        _rt["act_last"][(scene_name, idx)] = 0
