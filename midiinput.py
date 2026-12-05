# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoyMIDI: MIDI input devices.

Every MIDI input port becomes a device that looks like a joystick to the
rest of the add-on, so Learn, mappings, banks, profiles, the Live Monitor
and the controller view all work with it unchanged.

How the ports are read
    Linux    straight from the kernel's ALSA raw MIDI devices
             (/dev/snd/midiC*D*). No MIDI library is needed, and plugging a
             device in or out is noticed automatically.
    Others   through pygame.midi (part of pygame-ce). Devices that were
             plugged in later show up after Rescan.

What a device offers (one device per port, all 16 channels):
    axes     per channel: control change 0-127, pitch bend, channel pressure
    buttons  per channel: notes 0-127 (pressed while the note is held), and
             every control change again as a button (pressed at 64 or more),
             for the many keyboards whose buttons send control changes
    hats     none

Input numbers are laid out so they never change:
    axis   = channel * 130 + (0-127 control, 128 pitch bend, 129 pressure)
    button = channel * 128 + note                       (notes)
    button = 2048 + channel * 128 + control             (control as button)
    (channel counted from 0 here, and shown to the user from 1)
"""

import os
import re
import sys
import time

CHANNELS = 16
AXES_PER = 130
BUTTONS_PER = 128
CC_BUTTONS = CHANNELS * BUTTONS_PER          # where the control buttons start
PITCH = 128
PRESSURE = 129

_NOTES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def note_name(n):
    return "%s%d" % (_NOTES[n % 12], n // 12 - 1)


# --------------------------------------------------------------------------
# Turning bytes into messages
# --------------------------------------------------------------------------

class Parser:
    """Splits a MIDI byte stream into (status, data1, data2) messages. It
    copes with running status, ignores real-time bytes and system
    exclusive data, and never raises."""

    def __init__(self):
        self.status = 0
        self.need = 0
        self.buf = []
        self.skip = False           # inside sysex / a system message

    def feed(self, data):
        out = []
        for b in data:
            if b >= 0xF8:
                continue                        # clock, active sensing ...
            if b >= 0x80:
                if b >= 0xF0:
                    self.status = 0             # system messages end running
                    self.skip = b != 0xF7       # status; F7 ends a sysex
                    self.buf = []
                else:
                    self.status = b
                    self.need = 1 if (b & 0xF0) in (0xC0, 0xD0) else 2
                    self.buf = []
                    self.skip = False
                continue
            if self.skip or not self.status:
                continue
            self.buf.append(b)
            if len(self.buf) == self.need:
                d2 = self.buf[1] if self.need == 2 else 0
                out.append((self.status, self.buf[0], d2))
                self.buf = []
        return out


# --------------------------------------------------------------------------
# A MIDI port as a joystick
# --------------------------------------------------------------------------

class MidiPort:
    """One MIDI input port, with the pygame Joystick interface."""

    def __init__(self, name, guid, handle):
        self.name = name
        self.guid = guid
        self.handle = handle
        self.dead = False
        self.events = 0
        self._ax = [-1.0] * (CHANNELS * AXES_PER)   # -1 = control at 0
        for ch in range(CHANNELS):
            self._ax[ch * AXES_PER + PITCH] = 0.0   # pitch bend rests centred
        self._bt = bytearray(2 * CHANNELS * BUTTONS_PER)
        self._seen = set()                          # axes that have moved
        self._mid = bytearray(CHANNELS * AXES_PER)  # 1 = sent a value other
                                                    # than 0 or 127 (a real
                                                    # fader, not a button)

    # -- messages ---------------------------------------------------------

    def feed(self, status, d1, d2):
        self.events += 1
        kind = status & 0xF0
        ch = status & 0x0F
        if kind == 0x90 and d2:
            self._bt[ch * BUTTONS_PER + d1] = 1
        elif kind == 0x80 or kind == 0x90:
            self._bt[ch * BUTTONS_PER + d1] = 0
        elif kind == 0xB0:
            if d1 in (120, 123):                    # all sound / notes off
                base = ch * BUTTONS_PER
                self._bt[base:base + BUTTONS_PER] = bytes(BUTTONS_PER)
            i = ch * AXES_PER + d1
            self._ax[i] = d2 / 127.0 * 2.0 - 1.0
            self._bt[CC_BUTTONS + ch * BUTTONS_PER + d1] = 1 if d2 >= 64 else 0
            if d2 not in (0, 127):
                self._mid[i] = 1
            self._seen.add(i)
        elif kind == 0xE0:
            i = ch * AXES_PER + PITCH
            v = ((d2 << 7) | d1) - 8192
            self._ax[i] = max(-1.0, min(1.0, v / 8192.0))
            self._seen.add(i)
        elif kind == 0xD0:
            i = ch * AXES_PER + PRESSURE
            self._ax[i] = d1 / 127.0 * 2.0 - 1.0
            self._seen.add(i)

    def poll(self):
        """Apply everything the port has received. False when it is gone."""
        if self.dead:
            return False
        try:
            for msg in self.handle.read():
                self.feed(*msg)
        except OSError:
            self.dead = True
            return False
        return True

    def close(self):
        self.dead = True
        try:
            self.handle.close()
        except Exception:  # noqa: BLE001
            pass

    # -- the pygame Joystick interface ------------------------------------

    def get_name(self):
        return self.name

    def get_guid(self):
        return self.guid

    def get_numaxes(self):
        return CHANNELS * AXES_PER

    def get_numbuttons(self):
        return 2 * CHANNELS * BUTTONS_PER

    def get_numhats(self):
        return 0

    def get_axis(self, i):
        return self._ax[i]

    def get_button(self, i):
        return self._bt[i]

    def get_hat(self, i):
        return (0, 0)

    # -- names, for the Live Monitor and for naming mappings --------------

    def axis_name(self, i):
        ch, n = divmod(i, AXES_PER)
        if n == PITCH:
            return "Ch%d pitch bend" % (ch + 1)
        if n == PRESSURE:
            return "Ch%d pressure" % (ch + 1)
        return "Ch%d CC%d" % (ch + 1, n)

    def button_name(self, i):
        if i >= CC_BUTTONS:
            ch, n = divmod(i - CC_BUTTONS, BUTTONS_PER)
            return "Ch%d CC%d" % (ch + 1, n)
        ch, n = divmod(i, BUTTONS_PER)
        return "Ch%d %s" % (ch + 1, note_name(n))

    def button_for_axis(self, i):
        """The button number to use instead of control axis `i`, when that
        control behaves like a button (it has only ever sent 0 and 127), or
        None. Learn uses this so a keyboard's buttons are not taken for
        faders."""
        ch, n = divmod(i, AXES_PER)
        if n >= PITCH or i not in self._seen or self._mid[i]:
            return None
        return CC_BUTTONS + ch * BUTTONS_PER + n

    def axis_unipolar(self, i):
        """True for controls that rest at their minimum (faders, knobs,
        pressure) as opposed to pitch bend, which rests in the middle."""
        return i % AXES_PER != PITCH

    def input_label(self, kind, i):
        """Short text for a mapping's automatic name: Ch1CC7, Ch1PB,
        Ch10N36 ..."""
        if kind == "AXIS":
            ch, n = divmod(i, AXES_PER)
            tag = "PB" if n == PITCH else "AT" if n == PRESSURE else "CC%d" % n
            return "Ch%d%s" % (ch + 1, tag)
        if i >= CC_BUTTONS:
            ch, n = divmod(i - CC_BUTTONS, BUTTONS_PER)
            return "Ch%dCC%dB" % (ch + 1, n)
        ch, n = divmod(i, BUTTONS_PER)
        return "Ch%dN%d" % (ch + 1, n)

    def monitor_axes(self):
        """The axes worth showing in the Live Monitor: those that moved."""
        return sorted(self._seen)[:48]


# --------------------------------------------------------------------------
# Backend 1: ALSA raw MIDI (Linux, no library)
# --------------------------------------------------------------------------

_SND_DIR = "/dev/snd"
_PROC = "/proc/asound"
_NODE = re.compile(r"^midiC(\d+)D(\d+)$")


class _RawHandle:
    def __init__(self, fd):
        self.fd = fd
        self.parser = Parser()

    def read(self):
        out = []
        for _ in range(16):                     # bounded work per tick
            try:
                data = os.read(self.fd, 512)
            except BlockingIOError:
                break
            if not data:
                break
            out.extend(self.parser.feed(data))
        return out

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def _read_first_line(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _raw_nodes():
    try:
        names = os.listdir(_SND_DIR)
    except OSError:
        return []
    out = []
    for n in names:
        m = _NODE.match(n)
        if m:
            out.append((int(m.group(1)), int(m.group(2))))
    return sorted(out)


def _raw_info(card, dev):
    """(name, has_input) for a raw MIDI device, from /proc/asound."""
    text = _read_first_line("%s/card%d/midi%d" % (_PROC, card, dev))
    name = text.splitlines()[0].strip() if text.strip() else ""
    has_input = bool(re.search(r"^Input\b", text, re.M)) if text else True
    return name or "MIDI %d.%d" % (card, dev), has_input


# --------------------------------------------------------------------------
# Backend 2: pygame.midi (Windows, macOS, or Linux without /dev/snd)
# --------------------------------------------------------------------------

class _PgHandle:
    def __init__(self, inp):
        self.inp = inp

    def read(self):
        out = []
        for _ in range(8):
            if not self.inp.poll():
                break
            for ev in self.inp.read(64):
                data = ev[0]
                status = data[0]
                if status >= 0xF0 or status < 0x80:
                    continue
                n = 2 if (status & 0xF0) in (0xC0, 0xD0) else 3
                if len(data) >= n:
                    out.append((status, data[1], data[2] if n == 3 else 0))
        return out

    def close(self):
        try:
            self.inp.close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# Finding and opening ports
# --------------------------------------------------------------------------

_ports = {}                     # key -> MidiPort
_denied = set()                 # ports we may not read
_busy = set()                   # ports another program is using
_state = {"enabled": True, "listing": None, "checked": 0.0,
          "refresh": False, "pm": None, "pm_err": "", "pm_ready": False,
          "changed": False}


def set_enabled(on):
    """Switch MIDI input on or off. Returns True when that changed it, so
    the caller can rescan."""
    on = bool(on)
    if on == _state["enabled"]:
        return False
    _state["enabled"] = on
    if not on:
        shutdown()
    _state["listing"] = None
    return True


def request_refresh():
    """Ask for a fresh look at the ports at the next scan (the pygame.midi
    backend only sees devices present when it starts)."""
    _state["refresh"] = True


def _use_raw():
    return sys.platform.startswith("linux") and os.path.isdir(_SND_DIR)


def available():
    return _state["enabled"]


def error():
    """Why MIDI is not working, or an empty string."""
    return _state["pm_err"] if not _use_raw() else ""


def denied():
    return sorted(_denied)


def busy():
    return sorted(_busy)


def _clean_name(name):
    if isinstance(name, bytes):
        name = name.decode("utf-8", "replace")
    return re.sub(r"\s+", " ", name or "").strip() or "MIDI"


def _guid_for(name, seen):
    base = "midi:" + name.lower()
    n = seen.get(base, 0) + 1
    seen[base] = n
    return base if n == 1 else "%s #%d" % (base, n)


def devices_changed(now=None, every=1.0):
    """True when MIDI devices were plugged in or removed (raw MIDI only)."""
    if not _state["enabled"] or not _use_raw():
        return False
    now = time.monotonic() if now is None else now
    if now - _state["checked"] < every:
        return False
    _state["checked"] = now
    return tuple(_raw_nodes()) != _state["listing"]


def _pg():
    """pygame.midi, started, or None."""
    if _state["pm"] is not None and _state["pm_ready"]:
        return _state["pm"]
    try:
        import pygame.midi as pm
        pm.init()
    except Exception as e:  # noqa: BLE001
        _state["pm_err"] = "MIDI input needs pygame.midi (%s)" % e
        return None
    _state["pm"] = pm
    _state["pm_ready"] = True
    _state["pm_err"] = ""
    return pm


def _scan_raw():
    nodes = _raw_nodes()
    _state["listing"] = tuple(nodes)
    keep = {}
    denied, busy = set(), set()
    names = {}
    for card, dev in nodes:
        name, has_in = _raw_info(card, dev)
        if not has_in:
            continue
        key = "raw:%d:%d" % (card, dev)
        name = _clean_name(name)
        guid = _guid_for(name, names)
        old = _ports.get(key)
        if old is not None and not old.dead:
            keep[key] = old
            continue
        path = "%s/midiC%dD%d" % (_SND_DIR, card, dev)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError:
            denied.add(name)
            continue
        except OSError as e:
            if getattr(e, "errno", 0) in (16,):         # EBUSY
                busy.add(name)
            continue
        keep[key] = MidiPort(name, guid, _RawHandle(fd))
    return keep, denied, busy


def _scan_pg():
    keep = {}
    if _state["refresh"] and _state["pm_ready"]:
        for p in _ports.values():
            p.close()
        _ports.clear()
        try:
            _state["pm"].quit()
        except Exception:  # noqa: BLE001
            pass
        _state["pm_ready"] = False
    _state["refresh"] = False
    pm = _pg()
    if pm is None:
        return keep, set(), set()
    names = {}
    busy = set()
    try:
        count = pm.get_count()
    except Exception:  # noqa: BLE001
        return keep, set(), set()
    for i in range(count):
        try:
            _iface, name, is_in, _is_out, opened = pm.get_device_info(i)
        except Exception:  # noqa: BLE001
            continue
        if not is_in:
            continue
        name = _clean_name(name)
        guid = _guid_for(name, names)
        key = "pg:%d" % i
        old = _ports.get(key)
        if old is not None and not old.dead:
            keep[key] = old
            continue
        if opened:
            busy.add(name)
            continue
        try:
            keep[key] = MidiPort(name, guid, _PgHandle(pm.Input(i)))
        except Exception:  # noqa: BLE001
            busy.add(name)
    return keep, set(), busy


def scan():
    """Open the MIDI ports that are new and drop the ones that went away.
    Ports that are already open keep their state. Returns the live ports in
    a stable order."""
    global _ports
    if not _state["enabled"]:
        shutdown()
        return []
    try:
        if _use_raw():
            keep, denied, busy = _scan_raw()
        else:
            keep, denied, busy = _scan_pg()
    except Exception:  # noqa: BLE001
        keep, denied, busy = {}, set(), set()
    for key, port in _ports.items():
        if key not in keep:
            port.close()
    _ports = keep
    _denied.clear()
    _denied.update(denied)
    _busy.clear()
    _busy.update(busy)
    return list(_ports.values())


def poll_all():
    """Apply queued messages on every open port. Returns True if a port
    vanished (the caller should rescan)."""
    gone = False
    for port in list(_ports.values()):
        if not port.poll():
            gone = True
    return gone


def shutdown():
    for port in _ports.values():
        port.close()
    _ports.clear()
    _denied.clear()
    _busy.clear()
    _state["listing"] = None
    if _state["pm_ready"]:
        try:
            _state["pm"].quit()
        except Exception:  # noqa: BLE001
            pass
        _state["pm_ready"] = False
