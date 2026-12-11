# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: input processing: curves, ramps and the wave generator."""

import math
import random
import time

import bpy

from .common import (_bounds, _eff_source, _is_angle, _is_hat, _is_trigger, _low, _mode_of,
                     _out_scale, _rt, _zero)
from .devices import _combine, _read, _read_raw, _virt_down


# --------------------------------------------------------------------------
# Curves, timed ramps and the wave generator
# --------------------------------------------------------------------------

def _ease(kind, p):
    """Easing function: maps progress 0..1 to eased progress."""
    p = 0.0 if p < 0.0 else 1.0 if p > 1.0 else p
    if kind == "EASE_IN":
        return p * p
    if kind == "EASE_OUT":
        return 1.0 - (1.0 - p) * (1.0 - p)
    if kind == "EASE_IN_OUT":
        return p * p * (3.0 - 2.0 * p)
    if kind == "SINE":
        return 0.5 - 0.5 * math.cos(math.pi * p)
    if kind == "EXPO":
        return 1.0 if p >= 1.0 else 1.0 - 2.0 ** (-10.0 * p)
    if kind == "BACK":                     # slight overshoot, then settles
        c1 = 1.70158
        q = p - 1.0
        return 1.0 + (c1 + 1.0) * q * q * q + c1 * q * q
    return p


def _curve_value(kind, strength, a):
    """Response curve for the magnitude a (0..1) of an analog input."""
    a = 0.0 if a < 0.0 else 1.0 if a > 1.0 else a
    s = max(1.0, strength)
    if kind == "SLOW_START":
        return a ** s
    if kind == "FAST_START":
        return a ** (1.0 / s)
    if kind == "S_CURVE":
        if a <= 0.0 or a >= 1.0:
            return a
        x = a ** s
        return x / (x + (1.0 - a) ** s)
    return a


def _wave_value(shape, p, duty, rnd):
    """One waveform sample in -1..1 for phase p in 0..1."""
    if shape == "SINE":
        return math.sin(2.0 * math.pi * p)
    if shape == "TRIANGLE":
        return 1.0 - 4.0 * abs(((p + 0.25) % 1.0) - 0.5)
    if shape == "SQUARE":
        return 1.0 if p < duty else -1.0
    if shape == "SAW":
        return 2.0 * p - 1.0
    return rnd                              # RANDOM: sample and hold


def _wave_state(key, now):
    st = _rt["wave"].get(key)
    if st is None:
        st = {"phase": 0.0, "last": now, "btn": False, "on": False,
              "running": False, "finishing": False, "w": None,
              "rnd": random.uniform(-1.0, 1.0)}
        _rt["wave"][key] = st
    return st


def _mapping_norm(scene_name, name, self_name, carrier):
    """Another mapping's output as a 0..1 position within its own range.
    Returns 1.0 when no mapping is chosen or it cannot be found."""
    if not name or name == self_name:
        return 1.0
    cfg = _rt["cfgs"].get(scene_name)
    other = cfg.mappings.get(name) if cfg is not None else None
    if other is None:
        return 1.0
    val = _rt["out"].get((scene_name, name))
    if val is None:
        try:
            val = float(carrier.get(name, other.value))
        except (TypeError, ValueError):
            val = other.value
    k = _out_scale(other)
    lo, hi = _low(other) * k, other.out_max * k
    span = hi - lo
    if abs(span) < 1e-9:
        return 1.0
    return max(0.0, min(1.0, (val - lo) / span))


def _wave_t(m, key, now, carrier):
    """Wave generator output as a 0..1 position within the output range, or
    None to leave the current value untouched (Hold Value while stopped)."""
    st = _wave_state(key, now)
    dt = max(0.0, min(0.25, now - st["last"]))
    st["last"] = now

    if m.wave_gate == "ALWAYS":
        run = True
    else:
        j = _rt["joys"].get(m.device)
        try:
            if getattr(m, "virtual", False):    # the gate is a click
                raise KeyError
            down = (_virt_down(m.device, m.index)
                    or (bool(j.get_button(_zero(m.index))) if j else False))
        except Exception:  # noqa: BLE001
            down = _rt["virt_map"].get(key, 0) > 0 and getattr(
                m, "virtual", False)
        if m.wave_gate == "TOGGLE":
            if down and not st["btn"]:
                st["on"] = not st["on"]
            run = st["on"]
        else:
            run = down
        st["btn"] = down

    if run:
        st["finishing"] = False             # pressing again cancels a finish
        if not st["running"]:
            st["running"] = True
            st["w"] = None
            if m.wave_stop != "HOLD":       # Hold Value resumes where it paused
                st["phase"] = 0.0
                st["rnd"] = random.uniform(-1.0, 1.0)
    elif st["running"] and m.wave_stop == "FINISH":
        st["finishing"] = True              # keep going until the rest value
    else:
        st["running"] = False
        st["finishing"] = False
        st["w"] = None
        return None if m.wave_stop == "HOLD" else 0.5

    scene = key[0]
    myname = getattr(m, "name", "")       # a Multi-Source half has no name
    freq = (max(0.0, m.wave_freq) *
            _mapping_norm(scene, m.wave_freq_src, myname, carrier))
    amp = (max(0.0, m.wave_amp) *
           _mapping_norm(scene, m.wave_amp_src, myname, carrier))
    wrapped = False
    st["phase"] += freq * dt
    if st["phase"] >= 1.0:
        st["phase"] %= 1.0
        st["rnd"] = random.uniform(-1.0, 1.0)
        wrapped = True
    p = (st["phase"] + m.wave_phase) % 1.0
    w = _wave_value(m.wave_shape, p, m.wave_duty, st["rnd"])

    if st["finishing"]:
        prev = st["w"]
        if m.wave_shape == "RANDOM":
            done = wrapped                  # a held value ends with its step
        else:                               # the wave reached the middle
            done = prev is not None and (
                prev == 0.0 or w == 0.0 or (prev < 0.0) != (w < 0.0))
        if done:
            st["running"] = False
            st["finishing"] = False
            st["w"] = None
            return 0.5
    st["w"] = w
    return 0.5 + 0.5 * w * min(1.0, amp)


def _anim_state(key, now):
    st = _rt["anim"].get(key)
    if st is None:
        st = {"pos": 0.0, "dir": 1.0, "last": now, "btn": False,
              "on": False, "running": False, "finishing": False,
              "fcs": None, "fkey": None}
        _rt["anim"][key] = st
    return st


def _action_fcurves(action, slot_name):
    """The F-curves of an action for one slot (Blender 4.4+ slotted
    actions), or all of them for an older action."""
    out = []
    layers = getattr(action, "layers", None)
    if layers is None:
        return list(getattr(action, "fcurves", []))
    slots = list(getattr(action, "slots", []))
    slot = None
    for s in slots:
        if slot_name and slot_name in (s.name_display,
                                       getattr(s, "identifier", ""),
                                       getattr(s, "name", "")):
            slot = s
    if slot is None:
        for s in slots:
            if getattr(s, "target_id_type", "OBJECT") == "OBJECT":
                slot = s
                break
    if slot is None and slots:
        slot = slots[0]
    for layer in layers:
        for strip in layer.strips:
            try:
                bag = strip.channelbag(slot) if slot is not None else None
            except Exception:  # noqa: BLE001
                bag = None
            if bag is not None:
                out.extend(bag.fcurves)
    return out


def _anim_apply(m, st, t):
    """Pose the target object at position t (0..1) of the sequence."""
    act, obj = m.anim_action, m.anim_target
    if act is None or obj is None:
        return
    fkey = (act.name, m.anim_slot)
    if st["fkey"] != fkey or st["fcs"] is None:
        st["fcs"] = _action_fcurves(act, m.anim_slot)
        st["fkey"] = fkey
    lo, hi = _anim_range(m)
    frame = lo + t * (hi - lo)
    for fc in st["fcs"]:
        try:
            val = fc.evaluate(frame)
            dp = fc.data_path
            if dp.endswith('"]') and "[" in dp:
                head, _, rest = dp.rpartition('["')
                owner = obj.path_resolve(head) if head else obj
                owner[rest[:-2]] = val
                continue
            head, _, prop = dp.rpartition(".")
            owner = obj.path_resolve(head) if head else obj
            if fc.array_index >= 0 and hasattr(
                    getattr(owner, prop), "__len__"):
                getattr(owner, prop)[fc.array_index] = val
            else:
                setattr(owner, prop, val)
        except Exception:  # noqa: BLE001
            continue


def _anim_range(m):
    if m.anim_custom_range or m.anim_action is None:
        lo, hi = m.anim_start, m.anim_end_frame
    else:
        lo, hi = m.anim_action.frame_range
    if hi <= lo:
        hi = lo + 1.0
    return float(lo), float(hi)


def _anim_t(m, key, now, carrier):
    """Animation position as 0..1 within the output range, or None to leave
    the value alone (Hold Frame while stopped)."""
    st = _anim_state(key, now)
    dt = max(0.0, min(0.25, now - st["last"]))
    st["last"] = now
    gate = m.anim_gate
    looping = m.anim_loop != "NONE"
    was_running = st["running"]
    fresh = False

    if gate == "ALWAYS":
        down = False
        want = True
    else:
        j = _rt["joys"].get(m.device)
        try:
            if getattr(m, "virtual", False):    # the gate is a click
                raise KeyError
            down = (_virt_down(m.device, m.index)
                    or (bool(j.get_button(_zero(m.index))) if j else False))
        except Exception:  # noqa: BLE001
            down = _rt["virt_map"].get(key, 0) > 0 and getattr(
                m, "virtual", False)
        press = down and not st["btn"]
        st["btn"] = down
        if gate == "HOLD":
            want = down
        elif gate == "TOGGLE" or (gate == "ONCE" and looping):
            if press:
                st["on"] = not st["on"]
            want = st["on"]
        else:                               # ONCE: every press restarts it
            if press:
                fresh = True
                st["running"] = True
                st["finishing"] = False
                st["pos"] = 0.0
                st["dir"] = 1.0
            want = st["running"]
    once = gate == "ONCE" and not looping

    if want:
        st["finishing"] = False
        if not st["running"]:
            st["running"] = True
            if m.anim_stop != "HOLD" and not looping:
                st["pos"] = 0.0
                st["dir"] = 1.0
    elif st["running"] and not once and m.anim_stop == "FINISH":
        st["finishing"] = True
    elif not once:
        st["running"] = False
        st["finishing"] = False
        if m.anim_stop == "HOLD":
            return None
        st["pos"], st["dir"] = 0.0, 1.0
        if m.anim_target is not None:
            _anim_apply(m, st, 0.0)
        return 0.0
    if not st["running"]:
        return None if m.anim_end == "HOLD" or once else 0.0
    if fresh or not was_running:
        dt = 0.0                            # time counts from the start

    scene = bpy.context.scene
    fps = 24.0
    try:
        fps = scene.render.fps / (scene.render.fps_base or 1.0)
    except Exception:  # noqa: BLE001
        pass
    lo, hi = _anim_range(m)
    myname = getattr(m, "name", "")
    speed = (max(0.0, m.anim_speed) *
             _mapping_norm(key[0], m.anim_speed_src, myname, carrier))
    st["pos"] += st["dir"] * speed * fps * dt / (hi - lo)

    ended = False
    if st["pos"] >= 1.0:
        if looping and m.anim_loop == "PING_PONG":
            st["pos"], st["dir"] = 2.0 - st["pos"], -1.0
            if st["pos"] < 0.0:
                st["pos"] = 0.0
        elif looping:
            st["pos"] %= 1.0
        else:
            st["pos"] = 1.0
            ended = True
    elif st["pos"] <= 0.0 and st["dir"] < 0.0:
        st["pos"], st["dir"] = -st["pos"], 1.0
        if st["finishing"]:
            st["pos"] = 0.0
            ended = True
    if st["finishing"] and looping and m.anim_loop == "LOOP" and \
            st["pos"] < dt * speed * fps / (hi - lo) + 1e-9:
        ended = True                        # wrapped: the loop is finished
        st["pos"] = 0.0
    t = max(0.0, min(1.0, st["pos"]))
    if ended:
        st["running"] = False
        st["finishing"] = False
        st["on"] = False
        if m.anim_end == "REST" or st["pos"] == 0.0:
            t = 0.0
            st["pos"] = 0.0
    if m.anim_target is not None:
        _anim_apply(m, st, t)
    return t


def _timed_target(m, key, cur, goal, span, now):
    """Fixed-duration transition toward `goal` (buttons and hats)."""
    st = _rt["ramp"].get(key)
    if st is None:                          # first reading: no ramp
        _rt["ramp"][key] = {"goal": goal, "start": goal, "t0": now, "dur": 0.0}
        return goal
    if abs(goal - st["goal"]) > 1e-9:       # new target: start a transition
        dur = m.rise_time if goal > cur else m.fall_time
        # Keep the speed constant when reversing part-way through.
        dur *= min(1.0, abs(goal - cur) / max(abs(span), 1e-9))
        st["goal"], st["start"], st["t0"], st["dur"] = goal, cur, now, dur
    if st["dur"] <= 0.0:
        return goal
    p = (now - st["t0"]) / st["dur"]
    if p >= 1.0:
        return goal
    return st["start"] + (goal - st["start"]) * _ease(m.ramp_curve, p)


def _pulse_t(m, key, pressed, now, min_change, carrier):
    """Momentary button: a press sends the output to the maximum; once it
    has arrived and the Hold Time has passed it returns to the minimum.
    Returns the 0..1 position to aim for."""
    st = _rt["pulse"].setdefault(key, {"phase": "idle", "t0": 0.0})
    last = _rt["last_btn"].get(key, False)
    _rt["last_btn"][key] = pressed
    if pressed and not last:
        st["phase"] = "up"                  # a new press restarts the pulse
    if st["phase"] == "up":
        cur = _rt["out"].get(key)
        if cur is None:
            try:
                cur = float(carrier.get(m.name, m.value))
            except (TypeError, ValueError):
                cur = m.value
        k = _out_scale(m)
        hi = m.out_max * k
        eps = max(1e-6, abs((m.out_max - _low(m)) * k) * min_change)
        if abs(hi - cur) <= eps:
            st["phase"], st["t0"] = "hold", now
    if st["phase"] == "hold" and now - st["t0"] >= m.pulse_hold:
        st["phase"] = "idle"
    return 1.0 if st["phase"] in ("up", "hold") else 0.0


def _clamp(x, lo, hi):
    """Keep x between lo and hi; a side that is None has no limit."""
    if lo is not None and x < lo:
        x = lo
    if hi is not None and x > hi:
        x = hi
    return x


def _step_start(m):
    """Where an Increment counter begins and where Return to Origin puts it:
    Output Rest, kept inside the limits that are locked."""
    return _clamp(m.out_rest, *_bounds(m))


def _step_next(val, step, lo, hi):
    """Next value for an Increment button: add the step, stop at the end it
    counts towards (Output Max, or Output Min when counting down), and
    return to the start on the press after that end has been reached. A
    limit of None is not enforced: with no limit on the end it counts towards,
    it never stops."""
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    start = hi if step < 0 else lo
    if start is None:
        start = _clamp(0.0, lo, hi)
    end = lo if step < 0 else hi
    eps = 1e-9 * max(1.0, abs(val), abs(lo or 0.0), abs(hi or 0.0))
    if abs(step) < 1e-12:
        return start
    if end is not None and ((val <= end + eps) if step < 0 else (val >= end - eps)):
        return start
    if (lo is not None and val < lo - eps) or (hi is not None and val > hi + eps):
        return start
    return _clamp(val + step, lo, hi)


def _tap_gate(m, key, now, active):
    """Speed mode with Tap Returns to Origin, for buttons and hats. Returns
    (may_move, tapped): the value only starts moving once the press has
    lasted the Tap Time, and a shorter press is a tap on release."""
    t0 = _rt["tap"].get(key)
    if active:
        if t0 is None:
            t0 = _rt["tap"][key] = now
        return (now - t0) >= m.rate_tap_time, False
    if t0 is not None:
        del _rt["tap"][key]
        return False, (now - t0) < m.rate_tap_time
    return False, False


def _hat_step(val, step, lo, hi):
    """One hat press: add the signed step, staying between the limits that
    are set (None is no limit)."""
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    return _clamp(val + step, lo, hi)


def _rate_step(m, key, now, min_change, cur, rate, k, to_origin=False):
    """Speed mode: the stick sets how fast the value moves, and at the centre
    it stays put. The running value is kept here, so a slow speed still adds
    up even when each poll's change is below the min-change filter."""
    lo, hi = _bounds(m, k)
    last = _rt["rate_t"].get(key)
    _rt["rate_t"][key] = now
    dt = 0.0 if last is None else min(max(now - last, 0.0), 0.25)
    eps = max(1e-6, abs(m.out_max - m.out_min) * k * min_change)
    base = _clamp(m.out_rest * k, lo, hi) if cur is None else cur
    acc = _rt["rate"].get(key)
    if acc is None or abs(acc - base) > eps * 1.5 + 1e-6:
        acc = base                          # something else moved the value
    acc = _clamp(acc + rate * m.rate_speed * k * dt, lo, hi)
    if to_origin:
        acc = _clamp(m.out_rest * k, lo, hi)
    _rt["rate"][key] = acc
    _rt["pickup"].pop(key, None)            # relative: nothing to pick up
    if cur is None:
        return acc, True
    at_end = (lo is not None and acc <= lo) or (hi is not None and acc >= hi)
    if acc != cur and (at_end or abs(acc - cur) > eps):
        return acc, True
    return cur, False


def _virt_axis_val(key, real=False):
    """The value a dragged axis node gives, or None when a real axis's
    override has run out (an encoder-style speed that stopped)."""
    val = _rt["virt_axis"].get(key, 0.0)
    exp = _rt["virt_axis_exp"].get(key)
    if exp is not None and time.perf_counter() > exp:
        _rt["virt_axis"][key] = 0.0
        _rt["virt_axis_exp"].pop(key, None)
        if real:
            _rt["virt_over"].discard(key)
            return None
        val = 0.0
    return val


def _enc_take(m, key, now):
    """The ticks of an encoder since the last run (clockwise positive) and
    its speed in ticks per second (smoothed, falling back to 0 when it
    stops)."""
    st = _rt["enc"].setdefault(key, {"t": now, "ema": 0.0, "p": False,
                                     "n": False})
    ticks = int(_rt["enc_ticks"].pop(key, 0))      # clicks in the view
    if not getattr(m, "virtual", False):
        p = (_read_raw("BUTTON", m.device, m.index) or 0.0) > 0.5
        n = (_read_raw("BUTTON", m.device2, m.index2) or 0.0) > 0.5
        ticks += (1 if p and not st["p"] else 0) - (
            1 if n and not st["n"] else 0)
        st["p"], st["n"] = p, n
    if ticks:                                      # (for the icon to turn)
        _rt["enc_turns"][key] = _rt["enc_turns"].get(key, 0) + ticks
    dt = max(1e-3, now - st["t"])
    st["t"] = now
    if ticks:
        st["ema"] = 0.5 * st["ema"] + 0.5 * (ticks / max(dt, 0.02))
    else:
        st["ema"] *= math.exp(-dt / 0.12)
        if abs(st["ema"]) < 0.05:
            st["ema"] = 0.0
    return ticks, st["ema"]


def _angle_step(m, key, now, min_change, cur):
    """Encoder in Angle mode: the output is the angle the encoder has been
    turned to, 0 up to 360 (a full turn is back to 0), rounded to the chosen
    decimal places. Invert turns the other way."""
    ticks, _speed = _enc_take(m, key, now)
    ang = _rt["enc_angle"].get(key, 0.0)
    sign = -1.0 if m.invert else 1.0
    ang = (ang + sign * ticks * m.enc_deg) % 360.0
    _rt["enc_angle"][key] = ang
    shown = round(ang, int(m.enc_decimals))
    if shown >= 360.0:
        shown = 0.0                         # rounded up to a full turn
    _rt["raw"][key] = shown
    goal = shown * _out_scale(m)
    if cur is None or abs(goal - cur) > 1e-9:
        return goal, True
    return cur, False


def _set_pick(m, key):
    """A Button Set's chosen button (1-based, 0 for none): the one pressed
    last. Keep Last Pressed holds it; While Held drops it on release."""
    virt = getattr(m, "virtual", False)
    down = []
    for k, b in enumerate(m.bset):
        if virt:
            d = _rt["virt_map"].get((key[0], "%s#%d" % (m.name, k + 1)),
                                    0) > 0
        else:
            d = (_read_raw("BUTTON", b.device, b.index) or 0.0) > 0.5
        down.append(d)
    st = _rt["set_st"].setdefault(key, {"prev": [], "on": 0})
    prev = st["prev"]
    new = [k for k, d in enumerate(down)
           if d and not (k < len(prev) and prev[k])]
    st["prev"] = down
    if new:
        st["on"] = new[-1] + 1
    elif m.set_mode == "HELD":
        on = st["on"]
        if not (0 < on <= len(down) and down[on - 1]):
            held = [k for k, d in enumerate(down) if d]
            st["on"] = held[-1] + 1 if held else 0
    if st["on"] > len(down):
        st["on"] = 0
    _rt["set_on"][key] = st["on"]
    return st["on"]


def _set_step(m, key, now, min_change, cur):
    """Button Set: the output is the chosen button's value (Output Rest when
    none is chosen), arriving through the usual smoothing or timed
    transition."""
    on = _set_pick(m, key)
    k = _out_scale(m)
    vals = [b.value for b in m.bset] + [m.out_rest]
    goal = (m.bset[on - 1].value if on else m.out_rest) * k
    span = (max(vals) - min(vals)) * k or 1.0
    _rt["raw"][key] = float(on)
    if cur is None:
        cur = goal
    if m.transition == "TIMED":
        target = _timed_target(m, key, cur, goal, span, now)
    elif m.smoothing > 0.0:
        target = cur + (goal - cur) * (1.0 - m.smoothing)
    else:
        target = goal
    eps = max(1e-6, abs(span) * min_change)
    if abs(goal - target) <= eps:
        target = goal
    if abs(target - cur) > (1e-9 if target == goal else eps):
        return target, True
    return cur, False


def _ctrl_events(sub, key, now, tag):
    """What a controller input does to a Number or a List: (rate, steps).
    An axis gives a rate in -1..1 (its deflection after the dead zone). A
    button, hat or button pair gives +1/-1 steps on each press, repeating
    while held. An encoder gives its ticks."""
    st = _rt["ctrl"].setdefault((key, tag), {"t": now, "last": 0, "rep": 0.0})
    dt = max(0.0, min(0.25, now - st["t"]))
    st["t"] = now
    if sub.source == "ENCODER":
        ticks, _speed = _enc_take(sub, (key, tag), now)
        return 0.0, int(ticks), dt
    r = _read(sub)
    if r is None:
        st["last"] = 0
        return 0.0, 0, dt
    v = r[0]
    if sub.source == "AXIS":
        a = abs(v)
        dz = sub.deadzone
        v = 0.0 if a <= dz else math.copysign((a - dz) / (1.0 - dz), v)
        return (-v if sub.invert else v), 0, dt
    sign = 1 if v > 0.5 else -1 if v < -0.5 else 0
    if sub.invert:
        sign = -sign
    steps = 0
    if sign != 0 and sign != st["last"]:
        steps = sign
        st["rep"] = now + 0.4               # then repeats while held
    elif sign != 0 and now >= st["rep"]:
        steps = sign
        st["rep"] = now + 0.1
    st["last"] = sign
    return 0.0, steps, dt


def _number_step(m, key, now, min_change, cur):
    """Number: its value is the stored number, changed by the controller
    input (if any), and the controller view."""
    v = m.num_value
    if m.num_src:                       # follows another mapping's output
        from .nodes import ref_value
        r = ref_value(key[0], m.num_src)
        if r is not None:
            v = r
    if m.num_ctrl:
        rate, steps, dt = _ctrl_events(m.ctl, key, now, "num")
        whole = m.num_int
        st = _rt["ctrl"][(key, "num")]
        if rate:
            st["acc"] = st.get("acc", 0.0) + rate * m.num_speed * dt
            if whole:
                n = int(st["acc"])
                st["acc"] -= n
                v += n
            else:
                v += st["acc"]
                st["acc"] = 0.0
        if steps:
            v += steps * (max(1.0, round(m.num_step)) if whole
                          else m.num_step)
    lo, hi = m.num_min, m.num_max
    if getattr(m, "num_min_src", "") or getattr(m, "num_max_src", ""):      # limits from other mappings
        from .nodes import ref_value
        r = ref_value(key[0], getattr(m, "num_min_src", ""))
        lo = lo if r is None else r
        r = ref_value(key[0], getattr(m, "num_max_src", ""))
        hi = hi if r is None else r
    if not m.num_uncap_max:
        v = min(hi, v)
    if not m.num_uncap_min:
        v = max(lo, v)
    if m.num_int:
        v = float(round(v))
    if v != m.num_value:
        m.num_value = v
    if (not m.num_uncap_min and not m.num_uncap_max and hi > lo):
        m.out_min, m.out_max = lo, hi
    _rt["raw"][key] = v
    return v, (cur is None or v != cur)


def _random_hit(m, key, now):
    """True when something asked for a roll: a click on the node, a press of
    the controller input, or of the virtual trigger."""
    hit = False
    if key in _rt["rnd_hit"]:
        _rt["rnd_hit"].discard(key)
        hit = True
    st = _rt["ctrl"].setdefault((key, "rnd"), {"down": False, "vdown": False})
    if m.rnd_ctrl:
        sub = m.ctl
        if sub.source == "ENCODER":
            ticks, _speed = _enc_take(sub, (key, "rnd"), now)
            hit = hit or bool(ticks)
        else:
            r = _read(sub)
            down = r is not None and abs(r[0]) > 0.5
            hit = hit or (down and not st["down"])
            st["down"] = down
    if getattr(m, "rnd_src", ""):                       # rolls whenever it leaves 0
        from .nodes import ref_value
        r = ref_value(key[0], getattr(m, "rnd_src", ""))
        r = 0.0 if r is None else r
        prev = st.get("prev")
        if prev is not None and prev == 0.0 and r != 0.0:
            hit = True
        st["prev"] = r
    if m.rnd_map:
        vd = _rt["virt_map"].get((key[0], m.rnd_map), 0) > 0
        hit = hit or (vd and not st["vdown"])
        st["vdown"] = vd
    return hit


def _random_range(m, key):
    """(lowest, highest) a Random Integer can roll: its own Minimum and
    Maximum, or those of the mappings connected to them."""
    from .nodes import ref_value
    lo, hi = m.rnd_min, m.rnd_max
    r = ref_value(key[0], getattr(m, "rnd_min_src", ""))
    lo = lo if r is None else r
    r = ref_value(key[0], getattr(m, "rnd_max_src", ""))
    hi = hi if r is None else r
    lo, hi = int(round(lo)), int(round(hi))
    return (lo, hi) if lo <= hi else (hi, lo)


def _random_step(m, key, now, min_change, cur):
    """Random Integer: holds the last number rolled; a trigger rolls a new
    one from Minimum..Maximum."""
    v = int(m.rnd_value)
    if _random_hit(m, key, now):
        lo, hi = _random_range(m, key)
        if hi > lo and not m.rnd_repeat and lo <= v <= hi:
            n = random.randint(lo, hi - 1)      # skip the current number
            v = n + 1 if n >= v else n
        else:
            v = random.randint(lo, hi)
        m.rnd_value = v
    _rt["raw"][key] = float(v)
    return float(v), (cur is None or float(v) != cur)


def _list_step(m, key, now, min_change, cur):
    """List: the output is the value of the selected choice."""
    n = len(m.lst_items)
    i = m.lst_index
    if getattr(m, "lst_src", "") and n:                 # the index comes from a mapping
        from .nodes import ref_value
        r = ref_value(key[0], getattr(m, "lst_src", ""))
        if r is not None:
            i = int(round(r))
            i = i % n if m.lst_wrap else i
    if m.lst_ctrl and n:
        _rate, steps, _dt = _ctrl_events(m.ctl, key, now, "lst")
        if steps:
            i += steps
            i = i % n if m.lst_wrap else max(0, min(n - 1, i))
    if n:
        i = max(0, min(n - 1, i))
        if i != m.lst_index:
            m.lst_index = i
    v = m.lst_items[i].value if n else 0.0
    _rt["raw"][key] = float(i)
    return v, (cur is None or v != cur)


def _link_value(m, key):
    """The output value of the node connected to an input, else 0."""
    from .nodes import ref_value
    v = ref_value(key[0], m.link)
    return 0.0 if v is None else v


def _link_step(m, key, cur):
    """An input with a node connected to it sends just that node's value."""
    v = _link_value(m, key)
    _rt["raw"][key] = v
    return v, (cur is None or v != cur)


def _step_input(m, key, now, min_change, cur, carrier):
    """Run one input (a mapping, or one half of a Multi-Source) through its
    pipeline: read, dead zone, invert, curve, range, then the transition.
    `cur` is the input's previous output (None on the very first run).
    Returns None when the input holds its value, else (value, changed)."""
    if getattr(m, "link", ""):
        return _link_step(m, key, cur)
    if m.source == "BUTTON_SET":
        return _set_step(m, key, now, min_change, cur)
    if m.source == "NUMBER":
        return _number_step(m, key, now, min_change, cur)
    if m.source == "LIST":
        return _list_step(m, key, now, min_change, cur)
    if m.source == "RANDOM":
        return _random_step(m, key, now, min_change, cur)
    if m.source in ("LOGIC", "COMPARE", "MATH"):
        from . import nodes
        return nodes.step(m, key, now, min_change, cur)
    if m.source == "FRAME":
        from . import frames
        return frames.step(m, key, now, min_change, cur)
    if m.source == "EXTERNAL":
        from . import external
        return external.step(m, key, now, min_change, cur)
    if m.source == "SMOOTH":
        from . import nodes
        return nodes.smooth_step(m, key, now, cur)
    if m.source == "ENCODER" and getattr(m, "hat_mode", "") == "ANGLE":
        return _angle_step(m, key, now, min_change, cur)
    wave = m.source in ("WAVE", "ANIM")
    ticks = 0                               # an encoder's ticks this run
    step_goal = None                        # set by Increment buttons
    rate = None                             # set by axes in Speed mode
    if wave:
        analog = False
        t = (_anim_t if m.source == "ANIM" else _wave_t)(
            m, key, now, carrier)
        if t is None:
            return None                     # held: nothing to write
        _rt["raw"][key] = t * 2.0 - 1.0
    else:
        over = None
        if (m.source == "AXIS" and key in _rt["virt_over"]
                and not getattr(m, "virtual", False)):
            over = _virt_axis_val(key, True)    # a real axis being dragged
        if m.source == "ENCODER":
            ticks, speed = _enc_take(m, key, now)
            full = max(0.5, float(getattr(m, "enc_full", 12.0)))
            r = (max(-1.0, min(1.0, speed / full)), True)
        elif over is not None:
            r = (over, True)
        elif getattr(m, "virtual", False):  # driven by clicks in the view
            pos = 1.0 if _rt["virt_map"].get(key, 0) > 0 else 0.0
            if m.source == "AXIS":              # dragged in the view
                r = (_virt_axis_val(key), True)
            elif m.source in ("HAT_X", "HAT_Y", "BUTTON_PAIR"):   # + and -
                neg = 1.0 if _rt["virt_neg"].get(key, 0) > 0 else 0.0
                r = (pos - neg, True)
            else:
                r = (pos, False)
        else:
            r = _read(m)
        if r is None:
            return None
        v, analog = r
        _rt["raw"][key] = v

        if analog:
            dz = 0.0 if m.source == "ENCODER" else m.deadzone
            a = abs(v)
            v = 0.0 if a <= dz else math.copysign((a - dz) / (1.0 - dz), v)
            trig = _is_trigger(m)           # v is 0 (rest) .. 1 (pulled)
            if m.invert:
                v = (1.0 - v) if trig else -v
            if m.curve != "LINEAR":
                v = math.copysign(
                    _curve_value(m.curve, m.curve_strength, abs(v)), v)
            mode = _mode_of(m)
            if mode == "STEP" and _is_hat(m):
                # Hat Increment: each press of a direction is one step.
                last = _rt["last_btn"].get(key, 0.0)
                _rt["last_btn"][key] = v
                val = _rt["step"].get(key)
                if val is None:
                    val = _step_start(m)
                if m.source == "ENCODER":       # every tick is one step
                    sgn = -1.0 if m.invert else 1.0
                    for _k in range(min(abs(ticks), 500)):
                        val = _hat_step(
                            val, math.copysign(abs(m.step_amount),
                                               sgn * ticks), *_bounds(m))
                    if ticks:
                        _rt["step"][key] = val
                elif v != 0.0 and v != last:
                    val = _hat_step(val, math.copysign(abs(m.step_amount), v),
                                    *_bounds(m))
                    _rt["step"][key] = val
                step_goal = val * _out_scale(m)
                t = 0.5
                _rt["pickup"].pop(key, None)
            elif mode == "RATE":
                # Speed mode: the deflection is a velocity. FULL moves both
                # ways, Positive only up, Negative only down. A hat is -1, 0
                # or +1.
                if trig:
                    rate = v
                elif m.axis_range == "FULL" or _is_hat(m):
                    rate = v
                elif m.axis_range == "POSITIVE":
                    rate = max(0.0, v)
                else:
                    rate = -max(0.0, -v)
                t = 0.5
            elif trig:
                t = max(0.0, min(1.0, v))   # the whole pull spans min..max
            elif m.axis_range == "FULL":
                t = (v + 1.0) * 0.5
            elif m.axis_range == "POSITIVE":
                t = max(0.0, v)
            else:  # NEGATIVE
                t = max(0.0, -v)
        else:
            pressed = v > 0.5
            if m.button_mode == "RATE":
                rate = (-1.0 if m.invert else 1.0) if pressed else 0.0
                t = 0.5
                on = False
            elif m.button_mode == "STEP":
                last = _rt["last_btn"].get(key, False)
                _rt["last_btn"][key] = pressed
                val = _rt["step"].get(key)
                if val is None:
                    val = _step_start(m)
                if pressed and not last:
                    val = _step_next(val, m.step_amount, *_bounds(m))
                    _rt["step"][key] = val
                step_goal = val * _out_scale(m)
                t = 0.5
                on = False
            elif m.button_mode == "PULSE":
                t = _pulse_t(m, key, pressed, now, min_change, carrier)
                on = False
            elif m.button_mode == "TOGGLE":
                last = _rt["last_btn"].get(key, False)
                if pressed and not last:
                    _rt["toggle"][key] = not _rt["toggle"].get(key, False)
                _rt["last_btn"][key] = pressed
                on = _rt["toggle"].get(key, False)
            else:
                on = pressed
            if m.invert and step_goal is None and rate is None \
                    and m.button_mode != "PULSE":
                on = not on
            if step_goal is None and rate is None \
                    and m.button_mode != "PULSE":
                t = 1.0 if on else 0.0

    k = _out_scale(m)
    _rt["rate_in"][key] = (rate or 0.0, now)    # Scrub reads this
    if rate is not None:
        tapped = False
        if m.rate_tap and _eff_source(m) != "AXIS":
            ok, tapped = _tap_gate(m, key, now, rate != 0.0)
            if not ok:
                rate = 0.0
        return _rate_step(m, key, now, min_change, cur, rate, k, tapped)
    low = _low(m) * k
    span = m.out_max * k - low
    goal = low + t * span
    if step_goal is not None:
        goal = step_goal
        span = abs(m.out_max - m.out_min) * k or abs(m.step_amount) * k or k
    if cur is None:
        cur = goal                          # first run: start at the goal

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
            return None

    if wave:
        target = goal                       # the wave is its own shape
    elif _eff_source(m) != "AXIS" and m.transition == "TIMED":
        target = _timed_target(m, key, cur, goal, span, now)
    else:
        target = goal
        if m.smoothing > 0.0:
            target = cur + (goal - cur) * (1.0 - m.smoothing)

    # Skip changes too small to see (stick jitter, tail of a smoothing curve).
    eps = max(1e-6, abs(span) * min_change)
    at_end = step_goal is not None or t <= 0.0 or t >= 1.0
    if at_end and abs(goal - target) <= eps:
        target = goal          # land exactly on the end of the range
    threshold = 1e-9 if (at_end and target == goal) else eps
    if abs(target - cur) > threshold:
        return target, True
    return cur, False


# Sources whose value is not an input run through an output range: their
# Degrees switch scales the finished value.
_DEG_SOURCES = ("NUMBER", "LIST", "RANDOM", "LOGIC", "COMPARE", "MATH",
                "FRAME", "SMOOTH", "EXTERNAL")


def _process(m, key, min_change, carrier):
    if m.source == "MULTI":
        return _process_multi(m, key, min_change, carrier)
    if m.source == "TRANSFORM":
        return _process_transform(m, key, min_change, carrier)
    if m.source == "COLOR":
        return _process_color(m, key, carrier)
    cur = _rt["out"].get(key)
    if cur is None:
        try:
            cur = float(carrier.get(m.name, m.value))
        except (TypeError, ValueError):
            cur = m.value
    # Number, List, Random, the logic and math nodes and Frame Number have no
    # output range, so Degrees turns their value (read as degrees) into the
    # radians drivers get. `cur` is the last output, already in radians.
    k = _out_scale(m) if m.source in _DEG_SOURCES else 1.0
    res = _step_input(m, key, time.perf_counter(), min_change,
                      cur if k == 1.0 or cur is None else cur / k, carrier)
    if res is None or not res[1]:
        return False
    val = res[0] * k
    _rt["out"][key] = val
    if k == 1.0 and ((m.source == "NUMBER" and m.num_int)
                     or m.source in ("RANDOM", "FRAME")):
        # an Integer goes to drivers as an int, not a float
        carrier[m.name] = int(max(-2147483647, min(2147483647, val)))
    else:
        carrier[m.name] = val        # plain ID property: no RNA notifier storm
    return True


def _sub_key(key, tag):
    return (key[0], "%s#%s" % (key[1], tag))


_COL_ALL = ("R", "G", "B", "H", "S", "V", "L", "A")
_TR_TAGS = ("SX", "SY", "PX", "PY", "HX", "HY", "R")


def _tr_chan(m, tag):
    return getattr(m, "t_" + tag.lower())


def _process_transform(m, key, min_change, carrier):
    """7-Axis Transform: each channel is an input of its own. Its output is
    written to the carrier as "<name>#<channel>" (SX SY PX PY HX HY R)."""
    now = time.perf_counter()
    changed = False
    for tag in _TR_TAGS:
        if getattr(m, "tr_lock_" + tag.lower(), False):
            continue                    # a locked variable stays as it is
        ch = _tr_chan(m, tag)
        skey = _sub_key(key, tag)
        cur = _rt["out"].get(skey)
        res = _step_input(ch, skey, now, min_change, cur, carrier)
        if res is None:
            continue
        if cur is None or res[1]:
            _rt["out"][skey] = res[0]
            carrier["%s#%s" % (m.name, tag)] = res[0]
            changed = True
    return changed


_COLOR_CH = (("cc1", "col_1", "K1"), ("cc2", "col_2", "K2"),
             ("cc3", "col_3", "K3"), ("cca", "col_alpha", "KA"))


def _color_ctrl(m, key, now):
    """Inputs change the values of a Color Picker: an axis moves its value
    continuously, a button, hat, pair or encoder steps it. The first value
    (hue, in HSV and HSL) wraps around."""
    wrap_first = m.col_model != "RGB"
    for chn, prop, tag in _COLOR_CH:
        if tag == "KA" and not m.col_use_alpha:
            continue
        rate, steps, dt = _ctrl_events(getattr(m, chn), key, now, tag)
        if not (rate or steps):
            continue
        v = getattr(m, prop) + rate * m.col_speed * dt + steps * m.col_step
        if prop == "col_1" and wrap_first:
            v %= 1.0
        else:
            v = max(0.0, min(1.0, v))
        if v != getattr(m, prop):
            setattr(m, prop, v)


def _color_links(m, key):
    """Channels with a node connected take that node's value (0 to 1)."""
    for chn, prop, tag in _COLOR_CH:
        ch = getattr(m, chn)
        if not getattr(ch, "link", "") or (tag == "KA" and not m.col_use_alpha):
            continue
        v = max(0.0, min(1.0, _link_value(ch, key)))
        if v != getattr(m, prop):
            setattr(m, prop, v)


def _color_eye(m, key):
    """Eyedropper: take the colour the controller view last read under the
    crosshair (unless Hold is on). The view only reads while the node is
    showing, so the colour is held when it is off screen or on another tab
    or bank."""
    if m.col_eye_hold:
        return
    rgb = _rt["eye"].get(key)
    if rgb is None:
        return
    from . import colors
    hint = m.col_1 if m.col_model != "RGB" else None
    v = colors.from_rgb(m.col_model, *rgb, hue=hint)
    if (abs(v[0] - m.col_1) > 1e-5 or abs(v[1] - m.col_2) > 1e-5
            or abs(v[2] - m.col_3) > 1e-5):
        m.col_1, m.col_2, m.col_3 = v


def _color_outputs(m):
    """[(tag, value)] a Color Picker sends: its three values in its model,
    and Alpha when that is on."""
    from . import colors
    out = list(zip(colors.TAGS[m.col_model],
                   (m.col_1, m.col_2, m.col_3)))
    if m.col_use_alpha:
        out.append(("A", m.col_alpha))
    return out


def _process_color(m, key, carrier):
    """Color Picker: the colour is stored in the mapping (set in the
    controller view or by inputs); each value goes to the carrier as
    "<name>#<tag>" (R G B, H S V or H S L, and A)."""
    now = time.perf_counter()
    if m.col_eye:
        _color_eye(m, key)
    elif m.col_ctrl:
        _color_ctrl(m, key, now)
    _color_links(m, key)
    changed = False
    k = _out_scale(m)
    for tag, v in _color_outputs(m):
        v = v * k
        skey = _sub_key(key, tag)
        cur = _rt["out"].get(skey)
        if cur is None or abs(v - cur) > 1e-6:
            _rt["out"][skey] = v
            carrier["%s#%s" % (m.name, tag)] = v
            changed = True
    return changed


def _tr_values(scope, m):
    """The channel outputs of a 7-Axis Transform in plain units:
    (sx, sy, px, py, hx, hy, r), the last two in degrees. A channel that has
    produced nothing yet is at the middle of its range."""
    out = []
    for tag in _TR_TAGS:
        ch = _tr_chan(m, tag)
        k = _out_scale(ch) or 1.0
        v = _rt["out"].get((scope, "%s#%s" % (m.name, tag)))
        if v is None:
            v = (ch.out_min + ch.out_max) * 0.5
        else:
            v = v / k
        out.append(v)
    return tuple(out)


def _process_multi(m, key, min_change, carrier):
    """Multi-Source: run both inputs through their own pipelines at the same
    moment, then combine their output values."""
    now = time.perf_counter()
    vals = []
    for tag, sub in (("A", m.sub_a), ("B", m.sub_b)):
        skey = _sub_key(key, tag)
        cur = _rt["out"].get(skey)
        res = _step_input(sub, skey, now, min_change, cur, carrier)
        if res is not None:
            _rt["out"][skey] = res[0]
            vals.append(res[0])
        elif cur is not None:
            vals.append(cur)             # holding: keep its last value
        else:
            return False                 # never produced a value yet
    result = _combine(m.combine, vals[0], vals[1], clamp=False,
                      expr=getattr(m, "combine_expr", ""))
    _rt["raw"][key] = result
    result *= _out_scale(m)             # Degrees: the result is in degrees
    cur = _rt["out"].get(key)
    if cur is None:
        try:
            cur = float(carrier.get(m.name, m.value))
        except (TypeError, ValueError):
            cur = m.value
    if abs(result - cur) > 1e-9:
        _rt["out"][key] = result
        carrier[m.name] = result
        return True
    return False


def _origin_of(m):
    """The value an input returns to: Output Rest, kept inside the limits
    that are locked."""
    k = _out_scale(m)
    if _mode_of(m) == "STEP":
        return _step_start(m) * k
    return _clamp(m.out_rest * k, *_bounds(m, k))


def _return_origin(sc, m, carrier, side=""):
    """Send a mapping's Speed / Increment inputs back to their origin.
    `side` ("A" or "B") limits a Multi-Source to one half.
    Returns how many inputs were reset."""
    key = (sc.name, m.name)
    if m.source == "TRANSFORM":
        done = 0
        for tag in _TR_TAGS:
            if side and side != tag:
                continue
            ch = _tr_chan(m, tag)
            skey = _sub_key(key, tag)
            if getattr(ch, "virtual", False):
                _rt["virt_axis"][skey] = 0.0
                _rt["virt_axis_exp"].pop(skey, None)
                done += 1
                continue
            mode = _mode_of(ch)
            if _is_angle(ch):
                _rt["enc_angle"][skey] = 0.0
                val = 0.0
            elif mode == "STEP":
                _rt["step"][skey] = _step_start(ch)
                val = _step_start(ch) * _out_scale(ch)
            elif mode == "RATE":
                val = _origin_of(ch)
                _rt["rate"][skey] = val
                _rt["tap"].pop(skey, None)
            else:
                continue
            _rt["out"][skey] = val
            carrier["%s#%s" % (m.name, tag)] = val
            done += 1
        return done
    if m.source == "MULTI":
        inputs = [(_sub_key(key, "A"), m.sub_a), (_sub_key(key, "B"), m.sub_b)]
        if side in ("A", "B"):
            inputs = inputs[0:1] if side == "A" else inputs[1:2]
    else:
        inputs = [(key, m)]
    done = 0
    for skey, inp in inputs:
        mode = _mode_of(inp)
        if _is_angle(inp):
            _rt["enc_angle"][skey] = 0.0
            val = 0.0
        elif mode == "STEP":
            start = _step_start(inp)
            _rt["step"][skey] = start
            val = start * _out_scale(inp)
        elif mode == "RATE":
            val = _origin_of(inp)
            _rt["rate"][skey] = val
            _rt["tap"].pop(skey, None)
        else:
            continue
        _rt["out"][skey] = val
        _rt["ramp"].pop(skey, None)
        _rt["pickup"].pop(skey, None)
        if inp is m:
            carrier[m.name] = val
        done += 1
    if done and m.source == "MULTI":
        a = _rt["out"].get(_sub_key(key, "A"))
        b = _rt["out"].get(_sub_key(key, "B"))
        if a is not None and b is not None:
            res = _combine(m.combine, a, b, clamp=False,
                           expr=getattr(m, "combine_expr", ""))
            _rt["raw"][key] = res
            _rt["out"][key] = res
            carrier[m.name] = res
    return done
