# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: one-time migrations of older files."""

import math

import bpy

from .common import (
    _CARRIER_NAME,
    _is_hat,
    _mode_of,
    _rest_mode,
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


def _migrate_wave_toggle(s):
    """New wave generators start in Toggle mode. A wave made before that
    which never had its Run setting chosen kept the old default, Always:
    write it down so it keeps running as it did."""
    if s.wave_toggle_mig:
        return
    s.wave_toggle_mig = True
    for m in s.mappings:
        if m.source == "WAVE" and "wave_gate" not in m.keys():
            m.wave_gate = "ALWAYS"


def _migrate_step_limit(s):
    """Increment used its own Limit; it now counts between Output Min and
    Max. Turn an older input's Limit into the same range, once. Inputs
    created by this version are already marked as done."""
    for m in s.mappings:
        for inp in (m, m.sub_a, m.sub_b):
            if inp.step_mig:
                continue
            inp.step_mig = True
            try:
                if _mode_of(inp) != "STEP":
                    continue
                lim = inp.step_limit
                if _is_hat(inp):
                    inp.out_min, inp.out_max = -abs(lim), abs(lim)
                elif lim >= 0:
                    inp.out_min, inp.out_max = 0.0, lim
                else:
                    inp.out_min, inp.out_max = lim, 0.0
            except Exception:  # noqa: BLE001
                pass


def _migrate_limits(s):
    """Older inputs: the single Uncapped lock becomes an unlock on both
    Output Min and Output Max, and a Hold / Momentary / Toggle button, which
    used Output Min as its off value, gets that value as its Output Rest
    (once; inputs created by this version are already marked as done)."""
    for m in s.mappings:
        for inp in (m, m.sub_a, m.sub_b):
            try:
                if inp.uncapped:
                    inp.uncapped = False
                    inp.uncap_min = inp.uncap_max = True
                if not inp.rest_mig:
                    inp.rest_mig = True
                    if _rest_mode(inp):
                        inp.out_rest = inp.out_min
            except Exception:  # noqa: BLE001
                pass


def _migrate_number_limits(s):
    """0.20 had one Limit Range switch for a Number; each end now has its
    own lock. A Number that was limited keeps both limits."""
    if s.num_mig:
        return
    s.num_mig = True
    for m in s.mappings:
        try:
            if m.source == "NUMBER" and m.get("num_limit"):
                m.num_uncap_min = m.num_uncap_max = False
            if "num_limit" in m.keys():
                del m["num_limit"]
        except Exception:  # noqa: BLE001
            pass


def _migrate_curves(s):
    """A curved line used to have one Curve value; it now has handles. The
    new handle sits where the old curve was in the middle."""
    if s.curve_mig:
        return
    s.curve_mig = True
    for e in s.vis_elems:
        if e.kind == "LINE" and e.bend and not len(e.handles):
            ln = math.hypot(e.x2 - e.x, e.y2 - e.y)
            h = e.handles.add()
            h.u, h.v = 0.5, (e.bend * 0.5 / ln) if ln > 1e-6 else 0.0
            e.curve_count = 1
            e.bend = 0.0


def _migrate_elem_banks(s):
    """Elements used to follow their mapping's bank by dimming; they now have
    a bank of their own. Input elements start in their mapping's bank, the
    rest in All."""
    if s.elem_bank_mig:
        return
    s.elem_bank_mig = True
    maps = {m.name: m.bank for m in s.mappings}
    for e in s.vis_elems:
        if e.kind == "INPUT" and not e.bank:
            e.bank = maps.get(e.mapping, 0)


def _migrate_bank_mutes(s):
    """Muted banks used to be a bit mask of 16; each bank now has its own
    flag, which scales to any number of banks."""
    try:
        bits = int(s.muted_banks)
    except Exception:  # noqa: BLE001
        return
    if not bits:
        return
    s.muted_banks = 0
    for n in range(1, 33):
        if bits & (1 << (n - 1)):
            while len(s.bank_info) < n:
                s.bank_info.add()
            s.bank_info[n - 1].muted = True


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
