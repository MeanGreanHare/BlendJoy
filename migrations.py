# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: one-time migrations of older files."""

import bpy

from .common import (
    _CARRIER_NAME,
    _LEGACY_RE,
    _carrier,
    _driver_path,
    _iter_ids,
    _rt,
)


def _migrate_wave_gate():
    """An earlier build kept a wave's gate button in separate properties.
    It now uses the mapping's Device and Index; carry the old values over."""
    old_keys = ("wave_gate_device", "wave_gate_button", "wave_gate_learning")
    for sc in bpy.data.scenes:
        try:
            for m in sc.joydriver.mappings:
                keys = set(m.keys())
                if not keys.intersection(old_keys):
                    continue
                if m.source == "WAVE":
                    if "wave_gate_button" in keys:
                        m.index = int(m["wave_gate_button"])
                    if "wave_gate_device" in keys:
                        m.device = int(m["wave_gate_device"])
                for k in old_keys:
                    if k in keys:
                        del m[k]
        except Exception:  # noqa: BLE001
            pass


def _bump(obj, *names):
    """Add one to the named settings of a property group, but only those that
    were actually stored. A setting that was never touched held the old
    default of 0 and now reads the new default of 1, which is the same."""
    stored = set(obj.keys())
    for n in names:
        if n in stored:
            try:
                setattr(obj, n, int(obj[n]) + 1)
            except (TypeError, ValueError):
                pass


def _migrate_index_base():
    """Devices, axes, buttons and hats used to be numbered from 0; they now
    start at 1, like the labels on a controller. Shift the numbers saved in
    older files up by one (once per scene: "idx_base" marks it done)."""
    for sc in bpy.data.scenes:
        try:
            s = sc.joydriver
            if "idx_base" in s.keys():
                continue
            for m in s.mappings:
                _bump(m, "device", "index", "device2", "index2")
                _bump(m.sub_a, "device", "index")
                _bump(m.sub_b, "device", "index")
            for a in s.actions:
                _bump(a, "device", "index")
            for sw in s.bank_switches:
                _bump(sw, "device", "button")
            s.idx_base = 1
        except Exception:  # noqa: BLE001
            pass


def _stamp_new_scenes():
    """A scene made after the migration already uses the new numbering:
    mark it so a later load doesn't shift it again."""
    for sc in bpy.data.scenes:
        try:
            if "idx_base" not in sc.joydriver.keys():
                sc.joydriver.idx_base = 1
        except Exception:  # noqa: BLE001
            pass


def _migrate_legacy_drivers():
    """Re-point drivers made by earlier versions (Scene target) at the
    carrier Text. Returns the number of variables converted."""
    carrier = _carrier()
    count = 0
    for idb in _iter_ids():
        ad = getattr(idb, "animation_data", None)
        if ad is None:
            continue
        for fc in ad.drivers:
            for var in fc.driver.variables:
                for t in var.targets:
                    if t.id_type != "SCENE" or t.id is None:
                        continue
                    mt = _LEGACY_RE.match(t.data_path or "")
                    if not mt:
                        continue
                    name = bpy.utils.unescape_identifier(mt.group(1))
                    if name not in carrier:
                        m = next((x for x in t.id.joydriver.mappings
                                  if x.name == name), None)
                        carrier[name] = m.value if m else 0.0
                    t.id_type = "TEXT"
                    t.id = carrier
                    t.data_path = _driver_path(name)
                    count += 1
    if count:
        carrier.update_tag()
        _rt["auto_msg"] = ("Converted %d driver variable(s) to the faster "
                           "'%s' data source" % (count, _CARRIER_NAME))
    return count
