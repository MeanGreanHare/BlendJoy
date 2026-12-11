# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: the Frame Number mapping (the timeline's frame, or a count that
loops through a range, by frames or by seconds)."""

import bpy

from .common import _rt


def _scene_named(name):
    try:
        return bpy.data.scenes.get(name)
    except Exception:  # noqa: BLE001
        return None


def _scene_of(key):
    sc = _scene_named(key[0])
    return sc if sc is not None else bpy.context.scene


def frame_range(m, sc):
    """(first, last) of the range a looping Frame Number counts through."""
    if m.frame_use_scene and sc is not None:
        lo, hi = sc.frame_start, sc.frame_end
    else:
        lo, hi = m.frame_start, m.frame_end
    return (lo, hi) if lo <= hi else (hi, lo)


def frame_value(m, key, frame, sc=None, now=0.0):
    """The mapping's frame number now, given the timeline's `frame`."""
    st = _rt.setdefault("frame", {})
    if m.frame_mode == "SYNC":
        st[key] = {"last": frame, "v": frame}
        return frame
    lo, hi = frame_range(m, sc)
    n = hi - lo + 1
    if m.frame_mode == "TIME":          # counts with the clock, not frames
        t0 = st.get(key, {}).get("t0")
        if t0 is None or t0 > now:
            t0 = now
        k = int((now - t0) / max(0.001, m.frame_seconds)) % n
        v = lo + k if m.frame_dir == "UP" else hi - k
        st[key] = {"t0": t0, "v": v}
        return v
    # Worked out from the frame itself, so scrubbing anywhere (back to the
    # start, say) always gives the same number: the scene's first frame is
    # the first step of the count.
    origin = sc.frame_start if sc is not None else 1
    k = (frame - origin) % n
    v = lo + k if m.frame_dir == "UP" else hi - k
    st[key] = {"last": frame, "v": v}
    return v


def reset(key):
    """Forget where a looping Frame Number was (it starts again)."""
    _rt.setdefault("frame", {}).pop(key, None)


def step(m, key, now, min_change, cur):
    """The pipeline step of a Frame Number: (value, changed)."""
    sc = _scene_of(key)
    v = float(frame_value(m, key, sc.frame_current, sc, now))
    _rt["raw"][key] = v
    return v, (cur is None or v != cur)


def text(m, v=None):
    """A short description for lists and nodes."""
    mode = {"SYNC": "Timeline", "LOOP": "Loop",
            "TIME": "Timed loop"}[m.frame_mode]
    return mode if v is None else "%s %d" % (mode, v)


