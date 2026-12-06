# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: input processing: curves, ramps and the wave generator."""

import math
import random
import time

import bpy

from .common import (_bounds, _eff_source, _is_hat, _is_trigger, _low, _mode_of,
                     _out_scale, _rt, _zero)
from .devices import _combine, _read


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
    sc = bpy.data.scenes.get(scene_name)
    other = sc.joydriver.mappings.get(name) if sc is not None else None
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
            down = bool(j.get_button(_zero(m.index))) if j else False
        except Exception:  # noqa: BLE001
            down = False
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


def _step_input(m, key, now, min_change, cur, carrier):
    """Run one input (a mapping, or one half of a Multi-Source) through its
    pipeline: read, dead zone, invert, curve, range, then the transition.
    `cur` is the input's previous output (None on the very first run).
    Returns None when the input holds its value, else (value, changed)."""
    wave = m.source == "WAVE"
    step_goal = None                        # set by Increment buttons
    rate = None                             # set by axes in Speed mode
    if wave:
        analog = False
        t = _wave_t(m, key, now, carrier)
        if t is None:
            return None                     # held: nothing to write
        _rt["raw"][key] = t * 2.0 - 1.0
    else:
        r = _read(m)
        if r is None:
            return None
        v, analog = r
        _rt["raw"][key] = v

        if analog:
            dz = m.deadzone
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
                if v != 0.0 and v != last:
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


def _process(m, key, min_change, carrier):
    if m.source == "MULTI":
        return _process_multi(m, key, min_change, carrier)
    cur = _rt["out"].get(key)
    if cur is None:
        try:
            cur = float(carrier.get(m.name, m.value))
        except (TypeError, ValueError):
            cur = m.value
    res = _step_input(m, key, time.perf_counter(), min_change, cur, carrier)
    if res is None or not res[1]:
        return False
    _rt["out"][key] = res[0]
    carrier[m.name] = res[0]         # plain ID property: no RNA notifier storm
    return True


def _sub_key(key, tag):
    return (key[0], "%s#%s" % (key[1], tag))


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
    result = _combine(m.combine, vals[0], vals[1], clamp=False)
    _rt["raw"][key] = result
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
    if m.source == "MULTI":
        inputs = [(_sub_key(key, "A"), m.sub_a), (_sub_key(key, "B"), m.sub_b)]
        if side in ("A", "B"):
            inputs = inputs[0:1] if side == "A" else inputs[1:2]
    else:
        inputs = [(key, m)]
    done = 0
    for skey, inp in inputs:
        mode = _mode_of(inp)
        if mode == "STEP":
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
            res = _combine(m.combine, a, b, clamp=False)
            _rt["raw"][key] = res
            _rt["out"][key] = res
            carrier[m.name] = res
    return done
