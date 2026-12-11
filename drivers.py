# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: driver creation helpers."""

import re

import bpy

from .common import _set_any, _carrier, _config_muted, _driver_path, _mute_for, _rt


# --------------------------------------------------------------------------
# Driver creation helpers
# --------------------------------------------------------------------------

def _new_mapping(settings, base="Input"):
    m = settings.mappings.add()
    m.name = base or "Input"
    m.prev_name = m.name
    for inp in (m, m.sub_a, m.sub_b):
        inp.device = inp.index = 0  # no input yet: Learn or set it
        inp.step_mig = True         # new inputs use Output Min/Max, not Limit
        inp.rest_mig = True         # and have an Output Rest of their own
    m.device2 = m.index2 = 0
    settings.active_index = len(settings.mappings) - 1
    return m


_SKIP_COPY = {"rna_type", "name", "prev_name", "learning", "learning2", "bank_pick",
              "set_learn"}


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
            if pid == "bset":
                dst.bset.clear()
                for b in src.bset:
                    _copy_deep(b, dst.bset.add())
        else:
            _set_any(dst, pid, getattr(src, pid))


_SKIP_DEEP = {"rna_type", "learning", "learning2"}


def _copy_deep(src, dst):
    """Copy a property group onto another including its lists (and theirs).
    Lists go first, so a count property finds its items already there."""
    props = [p for p in src.bl_rna.properties
             if p.identifier not in _SKIP_DEEP and not p.is_readonly]
    for p in props:
        if p.type == "COLLECTION":
            items = getattr(dst, p.identifier)
            items.clear()
            for it in getattr(src, p.identifier):
                _copy_deep(it, items.add())
    for p in props:
        pid = p.identifier
        if p.type == "COLLECTION":
            continue
        if p.type == "POINTER":
            sub = getattr(src, pid, None)
            if sub is not None and getattr(sub, "id_data", None) is sub:
                setattr(dst, pid, sub)          # an Action or Object
            elif sub is not None and getattr(dst, pid, None) is not None:
                _copy_deep(sub, getattr(dst, pid))
            elif sub is None and not p.is_readonly:
                setattr(dst, pid, None)
        else:
            _set_any(dst, pid, getattr(src, pid))


# Settings of a configuration that "Copy Configuration" carries over. The
# device-level ones (devices, rate, MIDI, nicknames, profiles) and the
# carrier stay with the target.
_CFG_LISTS = ("bank_switches", "bank_info", "actions", "vis_tabs", "vis_elems")
_CFG_VALUES = (
    "bank_count", "active_bank", "bank_all_label", "bank_all_icon",
    "bank_all_lock", "muted_banks", "mute_inactive_banks", "pickup",
    "active_index", "idx_base", "auto_name", "vis_flt_images", "vis_flt_text",
    "vis_flt_drawings", "vis_flt_banks", "vis_flt_virtual", "vis_next_eid", "vis_active_tab",
    "vis_active_elem", "vis_next_uid", "vis_follow_bank", "vis_snap",
    "vis_grid", "vis_pic_fix", "vis_show_banks", "vis_label_pos",
    "vis_tab_height", "vis_tab_font", "vis_bank_height", "vis_bank_font",
    "curve_mig", "elem_bank_mig")


def _copy_config(src, dst, with_view=True):
    """Replace the configuration in settings `dst` by a copy of the one in
    `src`: mappings, banks, bank switches, actions and (optionally) the
    controller view. Returns the number of mappings copied."""
    dst.mappings.clear()
    for m in src.mappings:
        new = _new_mapping(dst, m.name)
        _copy_props(m, new)
        _copy_props(m, new)         # again: a changed source resets the range
        new.name = m.name
        new.prev_name = m.name
        from .common import _eff_source
        new.prev_source = _eff_source(new)
    lists = _CFG_LISTS if with_view else ("bank_switches", "bank_info",
                                          "actions")
    for pid in lists:
        items = getattr(dst, pid)
        items.clear()
        for it in getattr(src, pid):
            _copy_deep(it, items.add())
    for pid in _CFG_VALUES:
        if not with_view and pid.startswith("vis_"):
            continue
        if hasattr(src, pid):
            _set_any(dst, pid, getattr(src, pid))
    return len(src.mappings)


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

    carrier = _carrier(scene)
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
        fc.mute = _config_muted(scene) or (
            _mute_for(scene.joydriver, m) if m is not None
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
