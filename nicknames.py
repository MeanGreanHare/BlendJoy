# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: device aliases, and naming a mapping after its input.

An alias (stored under the older name "nickname", so files and
nicknames.json keep working) belongs to a controller (found by its GUID, with a "#2", "#3"
suffix for identical ones). It is stored in the scene, so it travels with the
.blend file, and also in nicknames.json next to the profiles, so a new file
picks it up again.
"""

import json
import os

from .common import _dev, _rt
from .profiles import _joy_info, _profile_dir

_FILE = "nicknames.json"
_cache = {"data": None}

DEFAULT_FORMAT = "{device}.{kind}{n}"
_KIND_TAG = {"AXIS": "A", "BUTTON": "B", "HAT_X": "Hx", "HAT_Y": "Hy"}


def _path():
    return os.path.join(_profile_dir(), _FILE)


def _global():
    """{device key: nickname} from nicknames.json."""
    if _cache["data"] is None:
        data = {}
        try:
            with open(_path(), "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data = {k: v for k, v in raw.items()
                        if isinstance(k, str) and isinstance(v, str)}
        except Exception:  # noqa: BLE001
            pass
        _cache["data"] = data
    return _cache["data"]


def _remember(key, nick):
    """Save one nickname to nicknames.json (an empty one is removed)."""
    data = _global()
    if nick:
        if data.get(key) == nick:
            return
        data[key] = nick
    elif key in data:
        del data[key]
    else:
        return
    try:
        with open(_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
    except OSError:
        pass


def _clean(nick):
    """A nickname becomes part of a driver path, so keep quotes out."""
    for ch in "\"'\\[]":
        nick = nick.replace(ch, "")
    return nick.strip()


def _nick_key(dev):
    """Identify a controller: its GUID, plus "#2", "#3" for further
    controllers with the same GUID (by device number)."""
    guid = _joy_info(dev)[1] or ("device%d" % dev)
    same = [i for i in sorted(_rt["joys"])
            if (_joy_info(i)[1] or ("device%d" % i)) == guid]
    n = same.index(dev) if dev in same else 0
    return guid if n == 0 else "%s#%d" % (guid, n + 1)


def _sync_nicks(scenes):
    """Make sure each scene has a nickname entry for every connected
    controller, filled in from nicknames.json when it knows one."""
    for sc in scenes:
        try:
            s = sc.joydriver
            have = {n.key for n in s.nicks}
            for dev in sorted(_rt["joys"]):
                key = _nick_key(dev)
                if key in have:
                    continue
                item = s.nicks.add()
                item.key = key
                item.nick = _global().get(key, "")
                have.add(key)
        except Exception:  # noqa: BLE001
            pass


def _nick_for(s, dev):
    """The name to use for a device: its alias, else "Dev<n>"."""
    key = _nick_key(dev)
    for n in s.nicks:
        if n.key == key and n.nick.strip():
            return n.nick.strip()
    g = _global().get(key, "")
    return g or "Dev%d" % dev


def _find_nick(s, dev):
    """The nickname entry (a property group) for a device, or None."""
    key = _nick_key(dev)
    for n in s.nicks:
        if n.key == key:
            return n
    return None


def _one_label(s, dev, kind, n, fmt, with_device=True):
    tag = _KIND_TAG.get(kind, "")
    if kind == "WAVE":
        return "Wave"
    if kind == "ANIM":
        return "Anim"
    j = _rt["joys"].get(dev)
    if hasattr(j, "input_label") and kind in ("AXIS", "BUTTON"):
        try:
            tag, n = "", j.input_label(kind, n - 1)     # e.g. Ch1CC7
        except Exception:  # noqa: BLE001
            pass
    if not with_device:
        return "%s%s" % (tag, n)
    try:
        out = fmt.format(device=_nick_for(s, dev), dev=dev, kind=tag, n=n)
    except (KeyError, IndexError, ValueError):
        out = DEFAULT_FORMAT.format(device=_nick_for(s, dev), kind=tag, n=n)
    return _clean(out) or "Input"


def _auto_name(s, m):
    """The name a mapping gets from its input(s): Alias.B6 for a button,
    Alias.A2 for an axis. A Multi-Source or an Advanced Input pair joins
    both inputs with a plus sign."""
    if m.source == "MULTI":
        parts = [(m.sub_a.device, m.sub_a.source, m.sub_a.index),
                 (m.sub_b.device, m.sub_b.source, m.sub_b.index)]
    elif m.source in ("BUTTON_PAIR", "ENCODER"):
        parts = [(m.device, "BUTTON", m.index),
                 (m.device2, "BUTTON", m.index2)]
    else:
        parts = [(m.device, m.source, m.index)]
        if getattr(m, "adv_input", False):
            parts.append((m.device2, m.src2, m.index2))
    fmt = s.name_format or DEFAULT_FORMAT
    labels = []
    for i, (dev, kind, n) in enumerate(parts):
        same = i > 0 and dev == parts[0][0]
        labels.append(_one_label(s, dev, kind, n, fmt, not same))
    return "+".join(labels)


def _apply_auto_name(sc, m):
    """After Learn: rename the mapping to match its input, if the setting is
    on. Waves keep their names. Renaming goes through the mapping's name
    handling, which keeps names unique and re-points its drivers."""
    s = sc.joydriver
    if not s.auto_name or m.source in ("WAVE", "ANIM", "BUTTON_SET", "TRANSFORM",
                                         "COLOR", "NUMBER", "LIST", "RANDOM", "LOGIC", "COMPARE", "MATH", "EXTERNAL", "FRAME", "SMOOTH"):
        return False
    new = _auto_name(_dev(sc), m)
    if new and new != m.name:
        m.name = new
        return True
    return False
