# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: telling devices apart, and keeping their numbers.

A device number normally follows the order the system lists the devices in,
which differs between computers and changes when a device is unplugged and
plugged in again. A reservation ties a number to a device (by its USB ids or
name, and by serial number when it has one), so the device keeps that number
and no other device takes it, even while the device is not connected."""

import glob
import os
import sys


def vidpid(guid):
    """"046d:c215" from an SDL joystick GUID (32 hex digits: bus, crc, vendor,
    zero, product, zero, version ...), or "" when the GUID has none."""
    g = (guid or "").strip().lower()
    if len(g) != 32:
        return ""
    try:
        raw = bytes.fromhex(g)
    except ValueError:
        return ""
    vendor = raw[4] | (raw[5] << 8)
    product = raw[8] | (raw[9] << 8)
    if not vendor and not product:
        return ""
    return "%04x:%04x" % (vendor, product)


def _usb_serials(vp):
    """Serial numbers of the USB devices with these ids (Linux, from sysfs).
    Only devices that have a serial are listed."""
    out = []
    if not sys.platform.startswith("linux") or not vp:
        return out
    try:
        want_v, want_p = vp.split(":")
        for d in glob.glob("/sys/bus/usb/devices/*"):
            try:
                with open(os.path.join(d, "idVendor")) as f:
                    v = f.read().strip().lower()
                with open(os.path.join(d, "idProduct")) as f:
                    p = f.read().strip().lower()
            except OSError:
                continue
            if (v, p) != (want_v, want_p):
                continue
            try:
                with open(os.path.join(d, "serial")) as f:
                    s = f.read().strip()
            except OSError:
                continue
            if s:
                out.append(s)
    except Exception:  # noqa: BLE001
        return []
    return out


def serial_of(obj, vp, same_kind):
    """The serial number of a device, or "".

    pygame's Joystick offers none, so this asks the object in case a newer
    pygame-ce does, then (Linux) reads the USB serial. The sysfs route only
    answers when it cannot mix two devices up: one connected device of this
    kind and one USB device of this kind with a serial."""
    getter = getattr(obj, "get_serial", None)
    if callable(getter):
        try:
            s = getter()
            if s:
                return str(s).strip()
        except Exception:  # noqa: BLE001
            pass
    s = getattr(obj, "serial", "")
    if isinstance(s, str) and s:
        return s
    if vp and same_kind == 1:
        found = _usb_serials(vp)
        if len(found) == 1:
            return found[0]
    return ""


def _same_kind(slot, dev):
    if slot["vp"] and dev["vp"]:
        return slot["vp"] == dev["vp"]
    return slot["name"] == dev["name"]


def assign_numbers(devs, slots):
    """Give every connected device its number.

    `devs`: dicts with name, vp, serial and natural (the number the system
    order would give it). `slots`: the reservations (number, name, vp,
    serial). Returns (numbers, slot_of): number -> index in `devs`, and
    number -> index in `slots` for the numbers that went to a reserved
    device.

    A device with a reservation gets that number. A serial number match
    comes first; then the first free device of the same kind (the same USB
    ids, or else the same name) whose serial does not contradict the
    reservation. Every other device keeps its natural number unless it is
    reserved, and otherwise takes the lowest number nobody reserved."""
    reserved = {}
    for k, s in enumerate(slots):
        reserved.setdefault(s["number"], k)
    order = sorted(reserved.items())
    used, slot_of = {}, {}
    left = list(range(len(devs)))
    for num, k in order:                        # same serial number
        want = slots[k]["serial"]
        if not want:
            continue
        for d in left:
            if devs[d]["serial"] == want:
                used[num], slot_of[num] = d, k
                left.remove(d)
                break
    for num, k in order:                        # same kind of device
        if num in used:
            continue
        s = slots[k]
        for d in left:
            dv = devs[d]
            if s["serial"] and dv["serial"] and s["serial"] != dv["serial"]:
                continue                        # a different unit
            if _same_kind(s, dv):
                used[num], slot_of[num] = d, k
                left.remove(d)
                break
    rest = []
    for d in left:
        n = devs[d]["natural"]
        if n in used or n in reserved:
            rest.append(d)
        else:
            used[n] = d
    n = 1
    for d in rest:
        while n in used or n in reserved:
            n += 1
        used[n] = d
    return used, slot_of
