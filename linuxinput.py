# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: direct Linux evdev reader for Wii Remote devices.

The Linux kernel driver for the Wii Remote (hid-wiimote) splits one remote
into several evdev devices: the buttons, the accelerometer, the Motion Plus
gyroscope, the Nunchuk and so on. SDL (and so pygame) deliberately ignores
the accelerometer, Motion Plus and Nunchuk devices, and it also drops the
D-pad, + and - buttons, because the kernel reports those as keyboard keys.

This module reads those devices straight from /dev/input/event* with plain
ioctl and read calls (no extra packages) and presents each one with the same
small interface as a pygame Joystick, so the rest of BlendJoy treats them as
ordinary devices.
"""

import os
import struct
import sys
import time

_PREFIXES = ("Nintendo Wii Remote", "Nintendo RVL")
_SKIP_SUFFIXES = (" IR",)           # the IR camera: unused, drains the battery

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
SYN_DROPPED = 3
KEY_MAX, ABS_MAX = 0x2FF, 0x3F
ABS_HAT0X, ABS_HAT3Y = 0x10, 0x17
KEY_LEFT, KEY_RIGHT, KEY_UP, KEY_DOWN = 105, 106, 103, 108

_EVENT = struct.Struct("llHHi")     # struct input_event (native time size)

_BUTTON_NAMES = {
    0x130: "A", 0x131: "B", 0x132: "C", 0x133: "X", 0x134: "Y", 0x135: "Z",
    0x136: "TL", 0x137: "TR", 0x138: "TL2", 0x139: "TR2",
    0x13A: "Select", 0x13B: "Start", 0x13C: "Home", 0x13D: "ThumbL",
    0x13E: "ThumbR",
    0x101: "1", 0x102: "2", 0x103: "3",       # BTN_1, BTN_2, BTN_3
    103: "Up", 108: "Down", 105: "Left", 106: "Right",
    407: "+", 412: "-",                       # KEY_NEXT, KEY_PREVIOUS
    0x220: "Up", 0x221: "Down", 0x222: "Left", 0x223: "Right",
}


# --------------------------------------------------------------------------
# ioctl numbers (linux/input.h)
# --------------------------------------------------------------------------

_IOC_READ = 2


def _ioc(direction, kind, nr, size):
    return (direction << 30) | (size << 16) | (ord(kind) << 8) | nr


def EVIOCGNAME(n):
    return _ioc(_IOC_READ, "E", 0x06, n)


def EVIOCGID():
    return _ioc(_IOC_READ, "E", 0x02, 8)


def EVIOCGBIT(ev, n):
    return _ioc(_IOC_READ, "E", 0x20 + ev, n)


def EVIOCGABS(code):
    return _ioc(_IOC_READ, "E", 0x40 + code, 24)


def EVIOCGKEY(n):
    return _ioc(_IOC_READ, "E", 0x18, n)


def _ioctl(fd, request, size):
    import fcntl
    buf = bytearray(size)
    fcntl.ioctl(fd, request, buf, True)
    return bytes(buf)


def _bits(data):
    """Indexes of the set bits in a little-endian bitmap."""
    return [i * 8 + b for i, byte in enumerate(data)
            for b in range(8) if byte >> b & 1]


# --------------------------------------------------------------------------
# One evdev device, with the pygame Joystick interface BlendJoy uses
# --------------------------------------------------------------------------

class EvdevDevice:
    def __init__(self, path, fd):
        self.path = path
        self.fd = fd
        self.dead = False
        raw = _ioctl(fd, EVIOCGNAME(256), 256)
        self.name = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
        bus, vendor, product, version = struct.unpack(
            "4H", _ioctl(fd, EVIOCGID(), 8))
        self.guid = "evdev-%04x%04x%04x-%s" % (
            bus, vendor, product, self.name.replace(" ", "_"))

        self.keys = _bits(_ioctl(fd, EVIOCGBIT(EV_KEY, (KEY_MAX >> 3) + 1),
                                 (KEY_MAX >> 3) + 1))
        self._key_index = {c: i for i, c in enumerate(self.keys)}
        self._down = set()

        # Axes. A pair of ABS_HAT codes with a -1..1 range is a hat; any other
        # ABS code (sticks, accelerometers, gyros) is an axis scaled to -1..1.
        abs_codes = _bits(_ioctl(fd, EVIOCGBIT(EV_ABS, (ABS_MAX >> 3) + 1),
                                 (ABS_MAX >> 3) + 1))
        info = {}
        for c in abs_codes:
            try:
                info[c] = struct.unpack("6i", _ioctl(fd, EVIOCGABS(c), 24))
            except OSError:
                pass
        self.axes = []                  # evdev codes of the axes
        self._range = {}
        self.hats = []                  # (x source, y source)
        self._hat_src = {}
        digital = lambda c: (c in info and info[c][1] >= -1
                             and info[c][2] <= 1)
        for c in sorted(info):
            if ABS_HAT0X <= c <= ABS_HAT3Y and c % 2 == 0 and digital(c) \
                    and digital(c + 1):
                self.hats.append((("abs", c), ("abs", c + 1)))
            elif ABS_HAT0X <= c <= ABS_HAT3Y and c % 2 == 1 and digital(c) \
                    and digital(c - 1):
                continue
            else:
                self.axes.append(c)
                self._range[c] = (info[c][1], info[c][2])
        self._abs = {c: info[c][0] for c in info}

        # The Wii Remote's D-pad is four keyboard keys: offer it as a hat
        # too (the keys stay available as buttons).
        if all(k in self._key_index
               for k in (KEY_LEFT, KEY_RIGHT, KEY_UP, KEY_DOWN)):
            self.hats.append((("key", KEY_LEFT, KEY_RIGHT),
                              ("key", KEY_DOWN, KEY_UP)))
        self._resync()

    # -- state ------------------------------------------------------------

    def _resync(self):
        """Read the current state (at start, and after SYN_DROPPED)."""
        n = (KEY_MAX >> 3) + 1
        try:
            state = _bits(_ioctl(self.fd, EVIOCGKEY(n), n))
            self._down = set(state)
        except OSError:
            pass
        for c in list(self._abs):
            try:
                self._abs[c] = struct.unpack(
                    "6i", _ioctl(self.fd, EVIOCGABS(c), 24))[0]
            except OSError:
                pass

    def poll(self):
        """Apply every event the kernel has queued. Returns False when the
        device has gone away."""
        if self.dead:
            return False
        for _ in range(32):                  # bounded work per tick
            try:
                data = os.read(self.fd, _EVENT.size * 64)
            except BlockingIOError:
                return True
            except OSError:
                self.dead = True
                return False
            if not data:
                return True                  # nothing queued
            for off in range(0, len(data) - _EVENT.size + 1, _EVENT.size):
                _s, _u, etype, code, value = _EVENT.unpack_from(data, off)
                if etype == EV_KEY:
                    if value:
                        self._down.add(code)
                    else:
                        self._down.discard(code)
                elif etype == EV_ABS:
                    self._abs[code] = value
                elif etype == EV_SYN and code == SYN_DROPPED:
                    self._resync()
        return True

    def close(self):
        self.dead = True
        try:
            os.close(self.fd)
        except OSError:
            pass

    # -- the pygame Joystick interface -------------------------------------

    def get_name(self):
        return self.name

    def get_guid(self):
        return self.guid

    def get_numaxes(self):
        return len(self.axes)

    def get_numbuttons(self):
        return len(self.keys)

    def get_numhats(self):
        return len(self.hats)

    def get_axis(self, i):
        c = self.axes[i]
        lo, hi = self._range[c]
        if hi <= lo:
            return 0.0
        v = (self._abs.get(c, 0) - lo) / float(hi - lo) * 2.0 - 1.0
        return max(-1.0, min(1.0, v))

    def get_button(self, i):
        return 1 if self.keys[i] in self._down else 0

    def _hat_value(self, src):
        if src[0] == "abs":
            v = self._abs.get(src[1], 0)
            return max(-1, min(1, v))
        neg, pos = src[1], src[2]
        return (1 if pos in self._down else 0) - (1 if neg in self._down
                                                  else 0)

    def get_hat(self, i):
        xs, ys = self.hats[i]
        x = self._hat_value(xs)
        y = self._hat_value(ys)
        if ys[0] == "abs":
            y = -y                           # evdev: up is negative
        return (x, y)

    def button_name(self, i):
        """A readable name for a button, for the Live Monitor."""
        code = self.keys[i]
        return _BUTTON_NAMES.get(code, "")


# --------------------------------------------------------------------------
# Finding the devices
# --------------------------------------------------------------------------

_INPUT_DIR = "/dev/input"
_SYS_DIR = "/sys/class/input"

_devs = {}                  # path -> EvdevDevice
_denied = set()             # device names we may not read
_state = {"listing": None, "checked": 0.0}


def available():
    return sys.platform.startswith("linux") and os.path.isdir(_INPUT_DIR)


def _event_nodes():
    try:
        names = [n for n in os.listdir(_INPUT_DIR)
                 if n.startswith("event") and n[5:].isdigit()]
    except OSError:
        return []
    return sorted(names, key=lambda n: int(n[5:]))


def _sys_name(node):
    try:
        with open("%s/%s/device/name" % (_SYS_DIR, node)) as f:
            return f.read().strip()
    except OSError:
        return ""


def _wanted(name):
    return (name.startswith(_PREFIXES)
            and not name.endswith(_SKIP_SUFFIXES))


def devices_changed(now=None, every=1.0):
    """True when the list of /dev/input nodes changed since the last scan.
    Checked at most once per `every` seconds."""
    if not available():
        return False
    now = time.monotonic() if now is None else now
    if now - _state["checked"] < every:
        return False
    _state["checked"] = now
    return tuple(_event_nodes()) != _state["listing"]


def scan():
    """Open any new Wii devices and drop the ones that have gone. Returns
    the live devices in event-number order. Devices that are already open
    are kept, so their state survives a rescan."""
    global _devs
    if not available():
        return []
    nodes = _event_nodes()
    _state["listing"] = tuple(nodes)
    keep = {}
    denied = set()
    for node in nodes:
        name = _sys_name(node)
        if not _wanted(name):
            continue
        path = "%s/%s" % (_INPUT_DIR, node)
        old = _devs.get(path)
        if old is not None and not old.dead:
            keep[path] = old
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError:
            denied.add(name)
            continue
        except OSError:
            continue
        try:
            keep[path] = EvdevDevice(path, fd)
        except Exception:  # noqa: BLE001
            try:
                os.close(fd)
            except OSError:
                pass
    for path, dev in _devs.items():
        if path not in keep:
            dev.close()
    _devs = keep
    _denied.clear()
    _denied.update(denied)
    return list(_devs.values())


def poll_all():
    """Apply queued events on every open device. Returns True if a device
    vanished (the caller should rescan)."""
    gone = False
    for dev in list(_devs.values()):
        if not dev.poll():
            gone = True
    return gone


def denied():
    """Names of Wii devices that exist but can't be read (permissions)."""
    return sorted(_denied)


def hides(name):
    """Should SDL's copy of a device be dropped because we read it here?"""
    return any(d.name == name for d in _devs.values())


def shutdown():
    global _devs
    for dev in _devs.values():
        dev.close()
    _devs = {}
    _denied.clear()
    _state["listing"] = None
