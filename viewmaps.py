"""Viewport Mappings: move the 3D viewport with a controller.

Each mapping gives one transformation (Orbit, Pan or Zoom) on one axis to
one input: a real axis, a hat axis, a pair of buttons, or a mapping of the
Driver Mappings list (so a virtual joystick axis, hat or button pair from
the controller view works too). Three ways to drive it:

* Speed      the input's deflection is a rate of movement
* Increment  each push moves one step (optionally repeating while held)
* Absolute   the input sets the value itself, across a range

A mapping can instead drive objects (the active or the selected ones): a
3x3 grid chooses which of Location, Rotation and Scale on X, Y and Z move.

Each mapping can have its own Hold button (or virtual button) that must be
held for it to act. Mappings may share one button.

The viewport maths is plain Python (quaternion tuples, w x y z) so it does
not depend on mathutils.
"""

import math
import time

import bpy

from .bankmask import is_on
from .common import _abank, _rt, _real_scene
from .devices import _detect_button, _learn, _read_raw
from .processing import _virt_axis_val


# --------------------------------------------------------------------------
# Small quaternion maths (w, x, y, z)
# --------------------------------------------------------------------------

def _qmul(a, b):
    w1, x1, y1, z1 = a
    w2, x2, y2, z2 = b
    return (w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2)


def _qnorm(q):
    n = math.sqrt(sum(c * c for c in q)) or 1.0
    return tuple(c / n for c in q)


def _qaxis(axis, ang):
    s, c = math.sin(ang / 2), math.cos(ang / 2)
    return {"X": (c, s, 0.0, 0.0), "Y": (c, 0.0, s, 0.0),
            "Z": (c, 0.0, 0.0, s)}[axis]


def _qmat(q):
    w, x, y, z = _qnorm(q)
    return ((1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)),
            (2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)),
            (2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)))


def _zxz(q):
    """(turn, tilt, roll) in radians, with R = Rz(turn) Rx(tilt) Rz(roll).
    A normal turntable view has no roll."""
    m = _qmat(q)
    tilt = math.acos(max(-1.0, min(1.0, m[2][2])))
    if math.sin(tilt) > 1e-6:
        return (math.atan2(m[0][2], -m[1][2]), tilt,
                math.atan2(m[2][0], m[2][1]))
    return (math.atan2(m[1][0], m[0][0]), tilt, 0.0)


def _from_zxz(turn, tilt, roll):
    return _qnorm(_qmul(_qmul(_qaxis("Z", turn), _qaxis("X", tilt)),
                        _qaxis("Z", roll)))


# --------------------------------------------------------------------------
# Applying a movement to a view state {"rot", "loc", "dist"}
# --------------------------------------------------------------------------

_AXIS_I = {"X": 0, "Y": 1, "Z": 2}


def _move(st, kind, axis, amt):
    """Move the view by `amt`: radians (Orbit), a fraction of the view
    distance (Pan), or the natural log of the zoom factor (Zoom, positive
    goes closer)."""
    if kind == "ORBIT":
        if axis == "Z":                         # turn about the world's up
            st["rot"] = _qnorm(_qmul(_qaxis("Z", amt), st["rot"]))
        elif axis == "X":                       # tilt up / down
            st["rot"] = _qnorm(_qmul(st["rot"], _qaxis("X", amt)))
        else:                                   # roll about the view axis
            st["rot"] = _qnorm(_qmul(st["rot"], _qaxis("Z", amt)))
    elif kind == "PAN":
        m = _qmat(st["rot"])
        vec = {"X": (m[0][0], m[1][0], m[2][0]),        # right
               "Y": (m[0][1], m[1][1], m[2][1]),        # up
               "Z": (-m[0][2], -m[1][2], -m[2][2])}[axis]   # forward
        d = st["dist"] * amt
        st["loc"] = tuple(st["loc"][i] + vec[i] * d for i in range(3))
    else:
        st["dist"] = max(1e-4, st["dist"] * math.exp(-amt))


def _set_abs(st, kind, axis, value):
    """Put the view at an absolute value: degrees (Orbit: turn, tilt or
    roll), a world coordinate of the view's centre (Pan), or the distance
    (Zoom)."""
    if kind == "ORBIT":
        t, tilt, roll = _zxz(st["rot"])
        r = math.radians(value)
        if axis == "Z":
            t = r
        elif axis == "X":
            tilt = r
        else:
            roll = r
        st["rot"] = _from_zxz(t, tilt, roll)
    elif kind == "PAN":
        loc = list(st["loc"])
        loc[_AXIS_I[axis]] = value
        st["loc"] = tuple(loc)
    else:
        st["dist"] = max(1e-4, value)


def _read_state(r3d):
    return {"rot": tuple(r3d.view_rotation), "loc": tuple(r3d.view_location),
            "dist": float(r3d.view_distance)}


def _write_state(r3d, st, before):
    if st["rot"] != before["rot"]:
        r3d.view_rotation = st["rot"]
    if st["loc"] != before["loc"]:
        r3d.view_location = st["loc"]
    if st["dist"] != before["dist"]:
        r3d.view_distance = st["dist"]



# --------------------------------------------------------------------------
# Objects: location, rotation and scale
# --------------------------------------------------------------------------

_OBJ_PROP = ("location", "rotation_euler", "scale")
_OBJ_LOCK = ("lock_location", "lock_rotation", "lock_scale")
_OBJ_COL = ("Loc", "Rot", "Scale")


def _view_layer(real):
    try:
        for w in bpy.context.window_manager.windows:
            if w.scene.name == real.name:
                return w.view_layer
    except Exception:  # noqa: BLE001
        pass
    return real.view_layers[0]


def _objects(real, v):
    vl = _view_layer(real)
    if v.obj_target == "ACTIVE":
        o = vl.objects.active
        return [o] if o is not None else []
    return [o for o in vl.objects if o.select_get(view_layer=vl)]


def _chan_on(v, row, col):
    return bool(v.obj_chan[row * 3 + col])


def _rot_vec(o):
    """(vector to edit, writer) for an object's rotation, or None for a
    mode that cannot be edited this way (axis-angle)."""
    mode = o.rotation_mode
    if mode == "QUATERNION":
        eul = o.rotation_quaternion.to_euler()

        def put(e=eul, o=o):
            o.rotation_quaternion = e.to_quaternion()
        return eul, put
    if mode == "AXIS_ANGLE":
        return None
    return o.rotation_euler, (lambda: None)


def _obj_apply(objs, v, deltas=None, absolute=None):
    """Move the channels the grid has on. `deltas` / `absolute` hold one
    number per column (location, rotation in radians, scale)."""
    for o in objs:
        for col in range(3):
            rows = [r for r in range(3) if _chan_on(v, r, col)
                    and not getattr(o, _OBJ_LOCK[col])[r]]
            if not rows:
                continue
            if col == 1:
                got = _rot_vec(o)
                if got is None:
                    continue
                vec, put = got
            else:
                vec, put = getattr(o, _OBJ_PROP[col]), (lambda: None)
            for r in rows:
                vec[r] = (absolute[col] if absolute is not None
                          else vec[r] + deltas[col])
            put()


def _obj_columns(v, per, speed_mode):
    """The per-column numbers of a mapping, rotation in radians."""
    return [per[0], math.radians(per[1]), per[2]]


def _obj_text(v):
    parts = []
    for col in range(3):
        axes = "".join("XYZ"[r] for r in range(3) if _chan_on(v, r, col))
        if axes:
            parts.append("%s %s" % (_OBJ_COL[col], axes))
    return "Object " + (", ".join(parts) if parts else "(no channels)")

# --------------------------------------------------------------------------
# Reading the inputs
# --------------------------------------------------------------------------

def _pair(dev, idx, dev2, idx2):
    p = _read_raw("BUTTON", dev, idx)
    n = _read_raw("BUTTON", dev2, idx2)
    if p is None and n is None:
        return None
    return float((p or 0.0) > 0.5) - float((n or 0.0) > 0.5)


def _mapping_value(sj, scope, name):
    """(value, unipolar) of a Driver Mapping used as the source: a virtual
    one reads the controller view's clicks and drags."""
    m = sj.mappings.get(name) if name else None
    if m is None:
        return None
    key = (scope, m.name)
    uni = bool(getattr(m, "trigger", False)) and m.source == "AXIS"
    if getattr(m, "virtual", False):
        if m.source == "AXIS":
            v = _virt_axis_val(key)
            return (0.0 if v is None else v), uni
        if m.source == "BUTTON":
            return float(_rt["virt_map"].get(key, 0) > 0), True
        return (float(_rt["virt_map"].get(key, 0) > 0)
                - float(_rt["virt_neg"].get(key, 0) > 0)), False
    if m.source in ("AXIS", "HAT_X", "HAT_Y"):
        raw = _read_raw(m.source, m.device, m.index)
        if raw is None:
            return None
        return ((raw + 1.0) / 2.0 if uni else raw), uni
    if m.source == "BUTTON_PAIR":
        v = _pair(m.device, m.index, m.device2, m.index2)
        return (None if v is None else (v, False))
    if m.source == "BUTTON":
        raw = _read_raw("BUTTON", m.device, m.index)
        return (None if raw is None else (raw, True))
    return None


def _dragged_axis(sj, scope, v):
    """The value of an axis element being dragged in the controller view:
    the element follows a Driver Mapping that reads this axis."""
    for m in sj.mappings:
        if (m.source == "AXIS" and not getattr(m, "virtual", False)
                and m.device == v.device and m.index == v.index):
            key = (scope, m.name)
            if key in _rt["virt_over"]:
                x = _virt_axis_val(key, True)
                if x is not None:
                    return x
    return None


def _input_value(sj, scope, v):
    """(value, unipolar) for a viewport mapping, or None when its input is
    not there. Values run -1..1 (0..1 when unipolar, like a trigger)."""
    if v.source == "MAPPING":
        return _mapping_value(sj, scope, v.mapping)
    if v.source == "BUTTON_PAIR":
        x = _pair(v.device, v.index, v.device2, v.index2)
        return None if x is None else (x, False)
    raw = None
    if v.source == "AXIS":
        raw = _dragged_axis(sj, scope, v)       # dragged in the layout
    if raw is None:
        raw = _read_raw(v.source, v.device, v.index)
    if raw is None:
        return None
    if v.source == "AXIS" and v.trigger:
        return (raw + 1.0) / 2.0, True
    return raw, False


def _hold_down(sj, scope, v):
    """True while the mapping's Hold button is held; None when it has none."""
    if v.hold_mapping:
        m = sj.mappings.get(v.hold_mapping)
        if m is None or not getattr(m, "virtual", False):
            return None
        return _rt["virt_map"].get((scope, m.name), 0) > 0
    if v.hold_index < 1:
        return None
    raw = _read_raw("BUTTON", v.hold_device, v.hold_index)
    return None if raw is None else raw > 0.5


# --------------------------------------------------------------------------
# One tick
# --------------------------------------------------------------------------

def _regions(real):
    """The 3D views of every window that shows `real`."""
    found = []
    try:
        wins = bpy.context.window_manager.windows
    except Exception:  # noqa: BLE001
        return found
    for w in wins:
        try:
            if w.scene.name != real.name:
                continue
            for area in w.screen.areas:
                if area.type != "VIEW_3D":
                    continue
                sp = area.spaces.active
                r3d = getattr(sp, "region_3d", None)
                if r3d is None or r3d.view_perspective == "CAMERA":
                    continue            # a camera view is moved with the camera
                found.append((area, r3d))
        except Exception:  # noqa: BLE001
            continue
    return found


def _amount(v, val, dt, now, key, inv):
    """What a Speed or Increment mapping moves by this tick, in the units
    _move takes (0 when nothing happens)."""
    kind = v.transform
    if v.mode == "SPEED":
        speed = v.speed
        x = val
        dz = max(0.0, min(0.95, v.deadzone))
        if abs(x) <= dz:
            return 0.0
        x = (abs(x) - dz) / (1.0 - dz) * (1 if x > 0 else -1)
        if kind == "OBJECT":
            return x * dt * inv
        base = math.radians(speed) if kind == "ORBIT" else speed
        return x * base * dt * inv
    # INCREMENT: one step per push, then optionally repeating while held
    st = _rt["vm"].setdefault(key, {"d": 0, "t": 0.0, "n": 0})
    d = (1 if val > 0.5 else -1 if val < -0.5 else 0)
    fire = False
    if d != 0 and d != st["d"]:
        fire = True
        st["t"] = now + 0.4                     # a pause before repeating
    elif d != 0 and v.repeat > 0 and now >= st["t"]:
        fire = True
        st["t"] = now + 1.0 / v.repeat
    st["d"] = d
    if not fire:
        return 0.0
    if kind == "OBJECT":
        return d * inv
    step = math.radians(v.step) if kind == "ORBIT" else v.step
    if kind == "ZOOM":
        step = math.log(1.0 + max(0.001, v.step))      # step is a fraction
    return d * step * inv


def _process_scene(sc, sj, scope, real, views, now, dt):
    for i, v in enumerate(sj.viewmaps):
        if not v.enabled or v.learning or v.learning2:
            continue
        b = _abank(sj)
        if not is_on(v.banks_off, b):
            continue
        if v.transform != "OBJECT" and not views:
            continue
        key = (scope, i)
        needs = v.hold_on
        holding = (not needs) or bool(_hold_down(sj, scope, v))
        got = _input_value(sj, scope, v)
        if got is None:
            continue
        val, uni = got
        inv = -1.0 if v.invert else 1.0
        if needs and not holding:
            # Gated: nothing moves, and a push that started before the
            # Hold button must not fire when it is pressed.
            _rt["vm"].pop(key, None)
            _rt["vm_abs"].pop(key, None)
            if v.mode == "INCREMENT":
                _rt["vm"][key] = {"d": (1 if val > 0.5 else
                                        -1 if val < -0.5 else 0),
                                  "t": 0.0, "n": 0}
            continue
        if v.mode == "ABSOLUTE":
            t = val if uni else (val + 1.0) / 2.0
            if v.invert:
                t = 1.0 - t
            last = _rt["vm_abs"].get(key)
            if last is not None and abs(t - last) < 1e-3:
                continue            # unchanged: leave the mouse in charge
            _rt["vm_abs"][key] = t
            if v.transform == "OBJECT":
                vals = [v.obj_min[c] + t * (v.obj_max[c] - v.obj_min[c])
                        for c in range(3)]
                vals[1] = math.radians(vals[1])
                _obj_apply(_objects(real, v), v, absolute=vals)
                continue
            target = v.range_min + t * (v.range_max - v.range_min)
            for _area, r3d in views:
                st = _read_state(r3d)
                before = dict(st)
                _set_abs(st, v.transform, v.axis, target)
                _write_state(r3d, st, before)
            continue
        amt = _amount(v, val, dt, now, key, inv)
        if not amt:
            continue
        if v.transform == "OBJECT":
            per = v.obj_speed if v.mode == "SPEED" else v.obj_step
            _obj_apply(_objects(real, v), v,
                       deltas=[amt * x for x in _obj_columns(v, per, 0)])
            continue
        for _area, r3d in views:
            st = _read_state(r3d)
            before = dict(st)
            _move(st, v.transform, v.axis, amt)
            _write_state(r3d, st, before)


def _process_viewmaps(sc):
    """Run one tick of the Viewport Mappings of configuration `sc`."""
    sj = sc.joydriver
    if not len(sj.viewmaps):
        return
    now = time.perf_counter()
    last = _rt["vm_t"].get(sc.name)
    _rt["vm_t"][sc.name] = now
    dt = 0.0 if last is None else min(0.1, now - last)
    real = _real_scene(sc)
    views = _regions(real)
    _process_scene(sc, sj, sc.name, real, views, now, dt)
    for area, _r3d in views:
        try:
            area.tag_redraw()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# Learning
# --------------------------------------------------------------------------

def _learn_viewmap(v, key):
    """Assign the next axis, hat or button pair the user moves."""
    was_axis = v.source in ("AXIS", "HAT_X", "HAT_Y")
    if v.source == "MAPPING":
        v.learning = v.learning2 = False
        return
    _learn(v, key, second=v.learning2)
    if v.source == "BUTTON":
        # A button was pressed first: a viewport mapping needs two (one for
        # each direction), so ask for the second one now.
        v.source = "BUTTON_PAIR"
        v.learning2 = True
    elif not was_axis and v.source == "BUTTON_PAIR":
        pass


def _learn_hold(v, key):
    found = _detect_button(key)
    if found is not None:
        v.hold_device, v.hold_index = found
        v.hold_mapping = ""
        v.hold_learning = False


# --------------------------------------------------------------------------
# Defaults and a line of text for the list
# --------------------------------------------------------------------------

_KIND_NAME = {"ORBIT": "Orbit", "PAN": "Pan", "ZOOM": "Zoom",
              "OBJECT": "Object"}
_AXIS_NAME = {("ORBIT", "X"): "Tilt", ("ORBIT", "Y"): "Roll",
              ("ORBIT", "Z"): "Turn", ("PAN", "X"): "Right",
              ("PAN", "Y"): "Up", ("PAN", "Z"): "Forward"}


def defaults_for(v):
    """Sensible speed, step and range for a mapping's current transform."""
    k, ax = v.transform, v.axis
    if k == "ORBIT":
        v.speed, v.step = 90.0, 15.0
        v.range_min, v.range_max = ((0.0, 180.0) if ax == "X"
                                    else (-180.0, 180.0))
    elif k == "OBJECT":
        v.obj_speed = (2.0, 90.0, 1.0)
        v.obj_step = (1.0, 15.0, 0.1)
        v.obj_min = (-5.0, -180.0, 0.1)
        v.obj_max = (5.0, 180.0, 3.0)
    elif k == "PAN":
        v.speed, v.step = 1.0, 0.1
        v.range_min, v.range_max = -10.0, 10.0
    else:
        v.speed, v.step = 1.0, 0.25
        v.range_min, v.range_max = 1.0, 30.0


def what_text(v):
    if v.transform == "OBJECT":
        return _obj_text(v)
    if v.transform == "ZOOM":
        return "Zoom"
    return "%s %s" % (_KIND_NAME.get(v.transform, "?"),
                      _AXIS_NAME.get((v.transform, v.axis), v.axis))


def input_text(sj, v):
    if v.source == "MAPPING":
        return v.mapping or "(no mapping)"
    if v.source == "BUTTON_PAIR":
        return "Dev%d  Btn %d / %d" % (v.device, v.index, v.index2)
    return "Dev%d  %s %d" % (v.device, {"AXIS": "Axis", "HAT_X": "Hat X",
                                        "HAT_Y": "Hat Y"}.get(v.source, "?"),
                             v.index)
