# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: input processing: curves, ramps and the wave generator."""

import math
import random
import time

import bpy

from .common import _eff_source, _out_scale, _rt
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
    lo, hi = other.out_min * k, other.out_max * k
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
            down = bool(j.get_button(m.index)) if j else False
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
        eps = max(1e-6, abs((m.out_max - m.out_min) * k) * min_change)
        if abs(hi - cur) <= eps:
            st["phase"], st["t0"] = "hold", now
    if st["phase"] == "hold" and now - st["t0"] >= m.pulse_hold:
        st["phase"] = "idle"
    return 1.0 if st["phase"] in ("up", "hold") else 0.0


def _step_next(val, step, limit):
    """Next value for an Increment button: add the step, stop at the limit,
    and return to zero on the press after the limit has been reached."""
    eps = 1e-9 * max(1.0, abs(limit))
    at_limit = (val >= limit - eps) if limit >= 0 else (val <= limit + eps)
    if at_limit or abs(step) < 1e-12:
        return 0.0
    new = val + step
    if (limit >= 0 and new > limit) or (limit < 0 and new < limit):
        new = limit
    return new


def _step_input(m, key, now, min_change, cur, carrier):
    """Run one input (a mapping, or one half of a Multi-Source) through its
    pipeline: read, dead zone, invert, curve, range, then the transition.
    `cur` is the input's previous output (None on the very first run).
    Returns None when the input holds its value, else (value, changed)."""
    wave = m.source == "WAVE"
    step_goal = None                        # set by Increment buttons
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
            if m.invert:
                v = -v
            if m.curve != "LINEAR":
                v = math.copysign(
                    _curve_value(m.curve, m.curve_strength, abs(v)), v)
            if m.axis_range == "FULL":
                t = (v + 1.0) * 0.5
            elif m.axis_range == "POSITIVE":
                t = max(0.0, v)
            else:  # NEGATIVE
                t = max(0.0, -v)
        else:
            pressed = v > 0.5
            if m.button_mode == "STEP":
                last = _rt["last_btn"].get(key, False)
                _rt["last_btn"][key] = pressed
                val = _rt["step"].get(key, 0.0)
                if pressed and not last:
                    val = _step_next(val, m.step_amount, m.step_limit)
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
            if m.invert and step_goal is None and m.button_mode != "PULSE":
                on = not on
            if step_goal is None and m.button_mode != "PULSE":
                t = 1.0 if on else 0.0

    k = _out_scale(m)
    span = (m.out_max - m.out_min) * k
    goal = m.out_min * k + t * span
    if step_goal is not None:
        goal = step_goal
        span = abs(m.step_limit) * k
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
