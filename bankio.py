# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: export one bank to a file and import it into any bank slot.

A bank file holds everything that belongs to the bank, whatever controller
it is on: its driver mappings (virtual controllers included), the command
and viewport mappings that work in that bank only, and the tabs of the
controller view that belong to it. Items that work in every bank (bank All,
or a command with every bank ticked) are not part of any one bank and are
not exported. Python commands are never exported.
"""

import json
import os

import bpy

from .bankmask import MAX_BANKS, inverted, is_on, off_banks
from .common import _bank_name, _eff_source, _rt, _set_any
from .drivers import _new_mapping

FORMAT = "blendjoy-bank"

# Properties that are runtime state, not configuration.
_SKIP = frozenset({
    "rna_type", "learning", "learning2", "hold_learning", "set_learn",
    "bank_pick", "prev_name", "prev_source", "banks_open", "bank_row",
    "jump_row",
})
_SKIP_MAP = _SKIP | {"name"}
_SKIP_ELEM = _SKIP | {"tab", "eid", "source_eid", "parent_eid"}
_SKIP_TAB = _SKIP | {"uid"}

_NAME_FIELDS_MAP = ("wave_freq_src", "wave_amp_src", "anim_speed_src")


# ---- property groups to and from plain data -------------------------------

def _dump(pg, skip=_SKIP):
    """Every setting of a property group (and of its lists and nested
    groups) as plain data."""
    out = {}
    for p in pg.bl_rna.properties:
        pid = p.identifier
        if pid in skip or p.is_readonly:
            continue
        if p.type == "COLLECTION":
            out[pid] = [_dump(it, skip) for it in getattr(pg, pid)]
        elif p.type == "POINTER":
            sub = getattr(pg, pid, None)
            if sub is not None and getattr(sub, "id_data", None) is not sub:
                out[pid] = _dump(sub, skip)
        else:
            v = getattr(pg, pid)
            if p.type == "ENUM" and getattr(p, "is_enum_flag", False):
                v = sorted(v)
            elif hasattr(v, "__len__") and not isinstance(v, str):
                v = list(v)
            out[pid] = v
    return out


def _load(pg, d, skip=_SKIP):
    """Put dumped settings back. Lists go first, so a count setting finds
    its items already there; what cannot be set is left alone."""
    props = {p.identifier: p for p in pg.bl_rna.properties}
    for pid, v in d.items():
        p = props.get(pid)
        if (p is None or pid in skip or p.is_readonly
                or p.type != "COLLECTION" or not isinstance(v, list)):
            continue
        items = getattr(pg, pid)
        items.clear()
        for it in v:
            if isinstance(it, dict):
                _load(items.add(), it, skip)
    for pid, v in d.items():
        p = props.get(pid)
        if p is None or pid in skip or p.is_readonly \
                or p.type == "COLLECTION":
            continue
        if p.type == "POINTER":
            sub = getattr(pg, pid, None)
            if (sub is not None and isinstance(v, dict)
                    and getattr(sub, "id_data", None) is not sub):
                _load(sub, v, skip)
            continue
        try:
            if p.type == "ENUM" and getattr(p, "is_enum_flag", False):
                v = set(v)
            elif isinstance(v, list):
                v = tuple(v)
            _set_any(pg, pid, v)
        except (TypeError, ValueError, AttributeError, RuntimeError,
                KeyError):
            pass


# ---- what belongs to a bank -----------------------------------------------

def owned(mask, bank, count):
    """True when a command or viewport mapping with this bank mask works in
    `bank` and is limited to some banks (it is not a work-everywhere one)."""
    limited = any(1 <= b <= max(1, count) for b in off_banks(mask))
    return limited and is_on(mask, bank)


def shared(mask, count):
    """True when a command or viewport mapping works in every numbered bank
    (and in bank 0): it belongs to bank 0."""
    return is_on(mask, 0) and not any(1 <= b <= max(1, count)
                                      for b in off_banks(mask))


def bank_items(s, bank, with_zero=False):
    """(mappings, commands, viewport mappings, tabs, loose elements) that
    belong to `bank`. With `with_zero`, what belongs to bank 0 is added."""
    if with_zero and bank != 0:
        a = bank_items(s, bank)
        z = bank_items(s, 0)
        return tuple(x + y for x, y in zip(a[:4], z[:4])) + (a[4],)
    n = s.bank_count
    maps = [m for m in s.mappings if m.bank == bank]
    tabs = [t for t in s.vis_tabs if t.bank == bank]
    if bank == 0:
        # Bank 0 holds what is shared: the commands and viewport mappings
        # that work in every bank.
        acts = [a for a in s.actions
                if a.kind != "PYTHON" and shared(a.banks_off, n)]
        vms = [v for v in s.viewmaps if shared(v.banks_off, n)]
        return maps, acts, vms, tabs, []
    acts = [a for a in s.actions
            if a.kind != "PYTHON" and owned(a.banks_off, bank, n)]
    vms = [v for v in s.viewmaps if owned(v.banks_off, bank, n)]
    uids = {t.uid for t in tabs}
    loose = [e for e in s.vis_elems if e.bank == bank and e.tab not in uids]
    return maps, acts, vms, tabs, loose


def count_bank(s, bank, with_zero=False):
    maps, acts, vms, tabs, loose = bank_items(s, bank, with_zero)
    return len(maps) + len(acts) + len(vms) + len(tabs) + len(loose)


def build_bank(s, bank, label="", with_zero=False):
    """The bank as a dict ready to be saved. With `with_zero`, bank 0 is
    merged in: its items are saved along with the bank's own."""
    with_zero = bool(with_zero and bank != 0)
    maps, acts, vms, tabs, loose = bank_items(s, bank, with_zero)
    entry = s.bank_info[bank - 1] if 0 < bank <= len(s.bank_info) else None
    data = {
        "format": FORMAT, "version": 1, "idx_base": 1, "bank": bank,
        "label": label or _bank_name(s, bank).split(" (")[0],
        "bank_name": entry.name if entry is not None else "",
        "bank_label": entry.label if entry is not None else "",
        "bank_color": list(entry.color) if entry is not None else None,
        "merged_bank_0": with_zero,
        "mappings": [],
        "actions": [], "viewmaps": [], "tabs": [], "loose": [],
    }
    for m in maps:
        d = _dump(m, _SKIP_MAP)
        d["name"] = m.name
        data["mappings"].append(d)
    for a in acts:
        data["actions"].append(_dump(a))
    for v in vms:
        data["viewmaps"].append(_dump(v))
    order = []                                  # every exported element
    for t in tabs:
        td = _dump(t, _SKIP_TAB)
        td["elements"] = []
        for e in s.vis_elems:
            if e.tab == t.uid:
                order.append(e)
                td["elements"].append(_dump(e, _SKIP_ELEM))
        data["tabs"].append(td)
    tab_names = {t.uid: t.name for t in s.vis_tabs}
    for e in loose:
        order.append(e)
        d = _dump(e, _SKIP_ELEM)
        d["tab_name"] = tab_names.get(e.tab, "")
        data["loose"].append(d)
    dicts = [d for td in data["tabs"] for d in td["elements"]] + data["loose"]
    for e, d in zip(order, dicts):          # Value texts and followers
        d["link"] = next((k for k, o in enumerate(order)
                          if e.source_eid and o.eid == e.source_eid), -1)
        d["parent"] = next((k for k, o in enumerate(order)
                            if e.parent_eid and o.eid == e.parent_eid), -1)
    return data


def write_bank(data, label):
    """Save a bank under <profiles>/banks, with its pictures. Returns
    (file path, how many pictures were missing)."""
    from .profiles import _export_images, _profile_dir, _unique_stem
    root = os.path.join(_profile_dir(), "banks")
    os.makedirs(root, exist_ok=True)
    stem = _unique_stem(root, label)
    visual = list(data["tabs"]) + [{"elements": data["loose"]}]
    missing = _export_images(visual, root, stem)
    path = os.path.join(root, stem + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return path, missing


def banks_folder():
    from .profiles import _profile_dir
    d = os.path.join(_profile_dir(), "banks")
    os.makedirs(d, exist_ok=True)
    return d


def read_bank(path):
    """The bank file's data. Raises ValueError when it is not a bank."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("not a BlendJoy bank file")
    return data


# ---- importing ------------------------------------------------------------

def _free_name(taken, base):
    base = base or "Input"
    if base not in taken:
        return base
    n = 2
    while "%s %d" % (base, n) in taken:
        n += 1
    return "%s %d" % (base, n)


def clear_bank(s, slot):
    """Remove what belongs to bank `slot`: its mappings, the commands and
    viewport mappings limited to it (those shared with other banks just stop
    working in it) and its tabs."""
    n = max(s.bank_count, slot)
    for k in range(len(s.mappings) - 1, -1, -1):
        if s.mappings[k].bank == slot:
            s.mappings.remove(k)
    if slot == 0:               # bank 0 owns what works in every bank
        for coll in (s.actions, s.viewmaps):
            for k in range(len(coll) - 1, -1, -1):
                if shared(coll[k].banks_off, n) and getattr(
                        coll[k], "kind", "") != "PYTHON":
                    coll.remove(k)
    s.active_index = max(0, min(s.active_index, len(s.mappings) - 1))
    for coll in (s.actions, s.viewmaps):
        for k in range(len(coll) - 1, -1, -1):
            it = coll[k]
            if slot == 0 or not owned(it.banks_off, slot, n):
                continue
            others = [b for b in range(1, n + 1)
                      if b != slot and is_on(it.banks_off, b)]
            if others:
                it.banks_off = ",".join(str(b) for b in sorted(
                    off_banks(it.banks_off) | {slot}))
            else:
                coll.remove(k)
    uids = {t.uid for t in s.vis_tabs if t.bank == slot}
    for k in range(len(s.vis_elems) - 1, -1, -1):
        if s.vis_elems[k].tab in uids or (slot and s.vis_elems[k].bank
                                          == slot):
            s.vis_elems.remove(k)
    for k in range(len(s.vis_tabs) - 1, -1, -1):
        if s.vis_tabs[k].bank == slot:
            s.vis_tabs.remove(k)
    s.vis_active_tab = max(0, min(s.vis_active_tab, len(s.vis_tabs) - 1))
    s.vis_active_elem = -1


def _resolve_images(d, root):
    for key in ("layers", "cells"):
        for item in d.get(key, []) or []:
            v = item.get("image") if isinstance(item, dict) else None
            if isinstance(v, str) and v.startswith("images/"):
                item["image"] = os.path.join(root, *v.split("/"))


def import_bank(s, data, slot, root, replace=False):
    """Put the bank in `data` into bank slot `slot`. `root` is the folder
    the file came from (its pictures are next to it). Returns a dict of
    counts."""
    from .visual import _new_tab
    slot = max(0, min(MAX_BANKS, int(slot)))
    src = int(data.get("bank", 1))
    if replace:
        clear_bank(s, slot)
    old_count = s.bank_count
    if slot and old_count < slot:
        s.bank_count = slot
        # a new bank must not start out with every limited command in it
        for coll in (s.actions, s.viewmaps):
            for it in coll:
                if any(1 <= b <= old_count for b in off_banks(it.banks_off)):
                    it.banks_off = ",".join(str(b) for b in sorted(
                        off_banks(it.banks_off)
                        | set(range(old_count + 1, slot + 1))))
    while len(s.bank_info) < max(slot, s.bank_count):
        s.bank_info.add()
    entry = s.bank_info[slot - 1] if slot else None
    if entry is not None and not entry.name.strip():
        entry.name = str(data.get("bank_name") or data.get("label") or "")
        entry.label = str(data.get("bank_label") or "")
        col = data.get("bank_color")
        if isinstance(col, (list, tuple)) and len(col) == 3:
            try:
                entry.color = tuple(float(c) for c in col)
            except (TypeError, ValueError):
                pass
    only_here = inverted(str(slot))
    from_zero = src == 0 and slot == 0      # a bank 0 file back into bank 0
    count = {"mappings": 0, "actions": 0, "viewmaps": 0, "tabs": 0,
             "elements": 0, "skipped": 0}

    # driver mappings (virtual controllers are mappings of device 0)
    taken = {m.name for m in s.mappings}
    rename = {}
    for d in data.get("mappings", []):
        if isinstance(d, dict):
            old = str(d.get("name") or "Input")
            new = _free_name(taken, old)
            taken.add(new)
            rename[old] = new
    for d in data.get("mappings", []):
        if not isinstance(d, dict):
            continue
        old = str(d.get("name") or "Input")
        new = rename[old]
        d = dict(d)
        for k in _NAME_FIELDS_MAP:
            if d.get(k) in rename:
                d[k] = rename[d[k]]
        for tag in ("sub_a", "sub_b"):
            if isinstance(d.get(tag), dict):
                for k in _NAME_FIELDS_MAP:
                    if d[tag].get(k) in rename:
                        d[tag][k] = rename[d[tag][k]]
        m = _new_mapping(s, new)
        _load(m, d, _SKIP_MAP)
        _load(m, d, _SKIP_MAP)  # again: a changed source resets the range
        m.name = new
        m.prev_name = new
        m.prev_source = _eff_source(m)
        m.bank = slot
        m.learning = m.learning2 = False
        count["mappings"] += 1

    def remap(v):
        return rename.get(v, v) if isinstance(v, str) else v

    # command mappings
    for d in data.get("actions", []):
        if not isinstance(d, dict) or d.get("kind") == "PYTHON":
            count["skipped"] += 1
            continue
        a = s.actions.add()
        _load(a, d)
        for k in ("virtual", "scrub_mapping", "mute_mapping"):
            if k in d:
                setattr(a, k, remap(d[k]))
        if a.mute_target == "BANK" and d.get("mute_bank") == src and slot:
            a.mute_bank = slot
        a.banks_off = (str(d.get("banks_off", "")) if from_zero
                       else only_here)
        a.learning = a.learning2 = False
        count["actions"] += 1
    if data.get("actions"):
        _rt["act_last"] = {}
        _rt["act_press"] = {}
        _rt["rec"] = None

    # viewport mappings
    for d in data.get("viewmaps", []):
        if not isinstance(d, dict):
            continue
        v = s.viewmaps.add()
        _load(v, d)
        for k in ("mapping", "hold_mapping"):
            if k in d:
                setattr(v, k, remap(d[k]))
        v.banks_off = (str(d.get("banks_off", "")) if from_zero
                       else only_here)
        v.learning = v.learning2 = False
        v.hold_learning = False
        count["viewmaps"] += 1

    # the controller view: the bank's tabs, and elements on other tabs
    made = []                                       # (element, link, parent)

    def make_elem(d, uid):
        e = s.vis_elems.add()
        _resolve_images(d, root)
        _load(e, d, _SKIP_ELEM)
        for k in ("mapping", "mapping_y"):
            if k in d:
                setattr(e, k, remap(d[k]))
        e.tab = uid
        if d.get("bank") == src:
            e.bank = slot
        made.append((e, d.get("link", -1), d.get("parent", -1)))
        count["elements"] += 1

    names = {t.name for t in s.vis_tabs}
    for td in data.get("tabs", []):
        if not isinstance(td, dict):
            continue
        name = _free_name(names, str(td.get("name") or "Tab"))
        names.add(name)
        t = _new_tab(s, name)
        _load(t, td, _SKIP_TAB)
        t.name = name
        t.bank = slot
        count["tabs"] += 1
        for ed in td.get("elements", []):
            if isinstance(ed, dict):
                make_elem(ed, t.uid)
    for ed in data.get("loose", []):
        if not isinstance(ed, dict):
            continue
        tab = next((t for t in s.vis_tabs
                    if t.name == ed.get("tab_name")), None)
        if tab is None:
            count["skipped"] += 1
            continue
        make_elem(ed, tab.uid)
    for e, li, pi in made:                  # connect the texts again
        for idx, field in ((li, "source_eid"), (pi, "parent_eid")):
            if isinstance(idx, int) and 0 <= idx < len(made):
                other = made[idx][0]
                if not other.eid:
                    other.eid = s.vis_next_eid
                    s.vis_next_eid += 1
                setattr(e, field, other.eid)
    s.vis_active_elem = -1
    return count
