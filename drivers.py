# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: driver creation helpers."""

import re

import bpy

from .common import _carrier, _driver_path, _mute_for, _rt


# --------------------------------------------------------------------------
# Driver creation helpers
# --------------------------------------------------------------------------

def _new_mapping(settings, base="Input"):
    m = settings.mappings.add()
    m.name = base or "Input"
    m.prev_name = m.name
    for inp in (m, m.sub_a, m.sub_b):
        inp.step_mig = True         # new inputs use Output Min/Max, not Limit
        inp.rest_mig = True         # and have an Output Rest of their own
    settings.active_index = len(settings.mappings) - 1
    return m


_SKIP_COPY = {"rna_type", "name", "prev_name", "learning", "learning2", "bank_pick"}


def _copy_props(src, dst):
    """Copy every property of one property group onto another, including
    the nested ones (the halves of a Multi-Source input)."""
    for p in src.bl_rna.properties:
        pid = p.identifier
        if pid in _SKIP_COPY or p.is_readonly:
            continue
        if p.type == "POINTER":
            sub = getattr(src, pid, None)
            if sub is not None and getattr(dst, pid, None) is not None:
                _copy_props(sub, getattr(dst, pid))
        elif p.type == "COLLECTION":
            continue
        else:
            setattr(dst, pid, getattr(src, pid))


def _duplicate_mapping(settings, src, bank=None):
    """A copy of mapping `src`, named "<name> copy" and selected. It drives
    nothing until it is pointed at a property. `bank` overrides its bank."""
    from .common import _eff_source
    m = _new_mapping(settings, src.name + " copy")
    _copy_props(src, m)
    _copy_props(src, m)         # again: a changed source resets the range
    if bank is not None:
        m.bank = bank
    m.prev_source = _eff_source(m)
    m.prev_name = m.name
    return m


def _target_from_context(context):
    ptr = getattr(context, "button_pointer", None)
    prop = getattr(context, "button_prop", None)
    if ptr is None or prop is None:
        return None
    try:
        if prop.type not in {"FLOAT", "INT", "BOOLEAN"} or prop.is_readonly:
            return None
        idb = ptr.id_data
        if idb is None:
            return None
        path = ptr.path_from_id(prop.identifier)
    except Exception:  # noqa: BLE001
        return None
    return idb, path, prop


def _hovered_index(prop):
    """Index of the array component under the mouse (e.g. 1 for Location Y),
    or -1 if unknown / not an array.

    Blender's Python API doesn't expose the hovered component, but the
    built-in "Copy Data Path" operator knows it and puts e.g. 'location[1]'
    on the clipboard. We read that and restore the clipboard afterwards.
    """
    if getattr(prop, "array_length", 0) <= 0:
        return -1
    wm = bpy.context.window_manager
    old = wm.clipboard
    index = -1
    try:
        bpy.ops.ui.copy_data_path_button(full_path=False)
        m = re.search(r"\[(\d+)\]\s*$", wm.clipboard)
        if m:
            index = int(m.group(1))
    except Exception:  # noqa: BLE001
        pass
    finally:
        wm.clipboard = old
    if index >= prop.array_length:
        index = -1
    return index


def _add_driver(idb, path, prop, scene, mapping_name, index=-1):
    """Create driver(s) on idb.path reading the mapping. Returns count.
    For array properties, index >= 0 drives only that component."""
    is_array = getattr(prop, "array_length", 0) > 0
    single = is_array and index >= 0

    carrier = _carrier()
    if mapping_name not in carrier:
        carrier[mapping_name] = _rt["out"].get((scene.name, mapping_name), 0.0)

    ad = idb.animation_data
    if ad is not None:
        for fc in list(ad.drivers):
            if fc.data_path != path:
                continue
            if single and fc.array_index != index:
                continue
            ad.drivers.remove(fc)

    if single:
        res = idb.driver_add(path, index)
    elif is_array:
        res = idb.driver_add(path, -1)
    else:
        res = idb.driver_add(path)
    fcurves = [res] if isinstance(res, bpy.types.FCurve) else list(res)

    for fc in fcurves:
        m = scene.joydriver.mappings.get(mapping_name)
        fc.mute = (_mute_for(scene.joydriver, m) if m is not None
                   else scene.joydriver.drivers_muted)
        for mod in list(fc.modifiers):
            fc.modifiers.remove(mod)
        drv = fc.driver
        drv.type = "SUM"
        var = drv.variables.new()
        var.name = "joy"
        var.type = "SINGLE_PROP"
        tgt = var.targets[0]
        tgt.id_type = "TEXT"
        tgt.id = carrier
        tgt.data_path = _driver_path(mapping_name)
    return len(fcurves)
