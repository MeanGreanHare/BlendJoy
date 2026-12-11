"""Frame <-> timecode (hh:mm:ss:ff) and the next / previous saved frame.
Pure functions: nothing here needs Blender."""


def nominal_fps(fps):
    return max(1, int(round(fps)))


def to_timecode(frame, fps):
    """mm:ss+ff, the frames after the seconds with a +; the hours (hh:mm:ss+ff)
    only once the time passes an hour. Frame 0 is 00:00+00; the whole
    seconds are frame // fps, as Blender's own timecode."""
    n = nominal_fps(fps)
    sign = "-" if frame < 0 else ""
    f = abs(int(frame))
    secs, ff = divmod(f, n)
    mm, ss = divmod(secs, 60)
    hh, mm = divmod(mm, 60)
    if hh:
        return "%s%02d:%02d:%02d+%02d" % (sign, hh, mm, ss, ff)
    return "%s%02d:%02d+%02d" % (sign, mm, ss, ff)


def from_timecode(text, fps):
    """A frame number from "mm:ss+ff", "hh:mm:ss+ff", "ss+ff" or a plain
    number of frames (":" "." ";" "+" all separate). None when it is not
    one."""
    t = (text or "").strip()
    if not t:
        return None
    neg = t.startswith("-")
    if neg:
        t = t[1:]
    for c in ".;+":
        t = t.replace(c, ":")
    try:
        parts = [int(p) for p in t.split(":")]
    except ValueError:
        return None
    if not 1 <= len(parts) <= 4 or any(p < 0 for p in parts):
        return None
    n = nominal_fps(fps)
    while len(parts) < 4:
        parts.insert(0, 0) if len(parts) > 1 else None
        if len(parts) == 1:
            break
    if len(parts) == 1:
        frame = parts[0]
    else:
        hh, mm, ss, ff = parts
        frame = ((hh * 60 + mm) * 60 + ss) * n + ff
    return -frame if neg else frame


def pick(frames, current, sign, wrap):
    """The saved frame a press goes to: the nearest one after `current`
    (sign > 0) or before it (sign < 0). At the end it wraps to the other end
    when `wrap` is on, else None. A frame equal to `current` does not count."""
    fr = sorted(set(frames))
    if not fr:
        return None
    if sign >= 0:
        later = [f for f in fr if f > current]
        return later[0] if later else (fr[0] if wrap else None)
    earlier = [f for f in fr if f < current]
    return earlier[-1] if earlier else (fr[-1] if wrap else None)
