# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: controller profiles."""

import json
import os
import re
import shutil
import time

import bpy

from .common import _pad_items, _redraw_ui, _rt, _scope, _set_any
from .drivers import _new_mapping


# --------------------------------------------------------------------------
# Controller profiles (JSON files in the user's extension data folder)
# --------------------------------------------------------------------------

_ACTION_FIELDS = ("kind", "input", "alias", "index", "frames", "advance", "repeat",
                  "mute_target", "mute_bank", "mute_mapping",
                  "rec_enabled", "long_time", "rec_min_change",
                  "rec_interval", "virtual", "virtual_cell", "scrub_mapping",
                  "scrub_frames", "scrub_speed", "scrub_wrap", "camera_mode",
                  "camera_object", "camera_select", "camera_view",
                  "camera_marker", "jump_name", "jump_timecode", "jump_reverse",
                  "jump_wrap", "banks_off", "device2", "index2")

# adv_input .. combine come right after "index" so their update callbacks
# settle before the saved output range is applied.
_PROFILE_FIELDS = ("name", "icon_path", "source", "index", "adv_input", "src2", "index2",
                   "combine", "trigger", "deadzone", "invert",
                   "axis_range", "axis_mode", "hat_mode", "button_mode", "out_min", "out_max",
                   "out_degrees", "rate_speed", "rate_tap", "rate_tap_time", "pulse_hold", "step_amount", "step_limit", "step_mig", "uncapped", "uncap_min", "uncap_max", "out_rest", "rest_mig", "smoothing", "bank", "curve", "curve_strength",
                   "transition", "rise_time", "fall_time", "ramp_curve",
                   "wave_shape", "wave_freq", "wave_amp", "wave_phase",
                   "wave_duty", "wave_gate", "wave_stop", "wave_freq_src",
                   "wave_amp_src", "set_mode",
                   "anim_gate", "anim_loop", "anim_stop", "anim_end",
                   "anim_speed", "anim_speed_src", "anim_custom_range",
                   "anim_start", "anim_end_frame", "anim_slot",
                   "num_min", "num_max", "num_uncap_min", "num_uncap_max", "num_int",
                   "num_default", "num_step",
                   "num_drag", "num_speed", "num_ctrl", "num_value",
                   "lst_wrap", "lst_ctrl", "lst_index",
                   "rnd_value", "rnd_min", "rnd_max", "rnd_repeat",
                   "rnd_click", "rnd_ctrl", "rnd_map",
                   "col_model", "col_cur", "col_1", "col_2", "col_3",
                   "col_alpha", "col_use_alpha", "col_step", "col_speed",
                   "col_ctrl", "col_eye", "col_eye_hold")


# The settings of one input (a Multi-Source mapping stores two of these).
_INPUT_FIELDS = ("source", "index", "trigger", "deadzone", "invert",
                 "axis_range",
                 "axis_mode", "hat_mode",
                 "button_mode", "out_min", "out_max", "out_degrees",
                 "rate_speed", "rate_tap", "rate_tap_time", "pulse_hold", "step_amount", "step_limit", "step_mig", "uncapped", "uncap_min", "uncap_max", "out_rest", "rest_mig", "smoothing",
                 "curve", "curve_strength", "transition", "rise_time",
                 "fall_time", "ramp_curve", "wave_shape", "wave_freq",
                 "wave_amp", "wave_phase", "wave_duty", "wave_gate",
                 "wave_stop", "wave_freq_src", "wave_amp_src")


def _sub_dict(sub, idx):
    """One half of a Multi-Source mapping, as saved in a profile."""
    d = {f: getattr(sub, f) for f in _INPUT_FIELDS}
    d["device"] = sub.device
    d["device_here"] = sub.device == idx
    return d


def _apply_sub(sub, d, idx):
    for f in _INPUT_FIELDS:
        if f in d:
            try:
                _set_any(sub, f, d[f])
            except (TypeError, ValueError):
                pass
    if d.get("device_here", True):
        sub.device = idx
    elif "device" in d:
        try:
            sub.device = int(d["device"])
        except (TypeError, ValueError):
            pass
    sub.learning = False


_TAGS = ("SX", "SY", "PX", "PY", "HX", "HY", "R")


_CC_NAMES = ("cc1", "cc2", "cc3", "cca")


def _tchan(m, tag):
    return getattr(m, "t_" + tag.lower())


def _tchan_dict(ch, idx):
    d = _sub_dict(ch, idx)
    d.update(virtual=bool(ch.virtual), device2=ch.device2,
             index2=ch.index2, device2_same=ch.device2 == ch.device)
    return d


def _belongs_to(m, idx):
    """Whether mapping m belongs in controller idx's profile. A wave
    generator belongs to a controller only if a button of it gates the wave;
    a Multi-Source mapping if either of its inputs is on the controller."""
    if m.source == "MULTI":
        return m.sub_a.device == idx or m.sub_b.device == idx
    if m.source == "TRANSFORM":
        return any(not _tchan(m, t).virtual
                   and idx in (_tchan(m, t).device, _tchan(m, t).device2)
                   for t in _TAGS)
    if m.source == "WAVE":
        return m.wave_gate != "ALWAYS" and m.device == idx
    if m.source == "ANIM":
        return m.anim_gate != "ALWAYS" and m.device == idx
    if m.source in ("LOGIC", "COMPARE", "MATH", "EXTERNAL", "FRAME", "SMOOTH"):
        return False
    if m.source in ("NUMBER", "LIST", "RANDOM"):
        if not (m.num_ctrl if m.source == "NUMBER" else
                m.lst_ctrl if m.source == "LIST" else m.rnd_ctrl):
            return False
        return (m.ctl.device == idx or (
            m.ctl.source in ("BUTTON_PAIR", "ENCODER")
            and m.ctl.device2 == idx))
    if m.source == "COLOR":
        if not m.col_ctrl:
            return False
        return any(getattr(m, c).device == idx or (
            getattr(m, c).source in ("BUTTON_PAIR", "ENCODER")
            and getattr(m, c).device2 == idx) for c in _CC_NAMES)
    if m.source in ("BUTTON_PAIR", "ENCODER"):
        return idx in (m.device, m.device2)
    if m.source == "BUTTON_SET":
        return idx in ({b.device for b in m.bset} or {m.device})
    return m.device == idx

_dev_items = []      # kept alive: Blender needs enum item lists to persist
_profile_items_cache = []


_profile_dir_cache = []


def _import_visual_profiles(d):
    """Once per source: copy profiles, presets, pictures and nicknames saved
    by the separate BlendJoyVisual and BlendJoyMIDI add-ons (which this
    version replaces) into this add-on's folder. Nothing already here is
    overwritten."""
    for old_id, tag in (("blendjoyvisual", "visual"), ("blendjoymidi", "midi")):
        marker = os.path.join(d, ".imported_from_" + tag)
        try:
            if os.path.exists(marker):
                continue
            old = bpy.utils.extension_path_user(
                (__package__ or "").rsplit(".", 1)[0] + "." + old_id,
                path="profiles", create=False)
        except Exception:  # noqa: BLE001
            continue
        try:
            if os.path.isdir(old) and os.path.abspath(old) != os.path.abspath(d):
                for root, _dirs, files in os.walk(old):
                    rel = os.path.relpath(root, old)
                    dest = d if rel == "." else os.path.join(d, rel)
                    os.makedirs(dest, exist_ok=True)
                    for name in files:
                        target = os.path.join(dest, name)
                        if not os.path.exists(target):
                            shutil.copy2(os.path.join(root, name), target)
            with open(marker, "w") as f:
                f.write("done\n")
        except OSError:
            pass


def _profile_dir():
    if _profile_dir_cache:
        return _profile_dir_cache[0]
    try:
        d = bpy.utils.extension_path_user(
            __package__, path="profiles", create=True)
        _import_visual_profiles(d)
    except Exception:  # noqa: BLE001  (not installed as an extension)
        d = os.path.join(bpy.utils.user_resource("CONFIG"),
                         "blendjoy_profiles")
        os.makedirs(d, exist_ok=True)
    _profile_dir_cache.append(d)
    return d


def _store_root(preset=False, create=False):
    """The folder of profiles, or of presets (a subfolder of it). Pictures
    of the controller view go in an "images" subfolder of either."""
    d = _profile_dir()
    if preset:
        d = os.path.join(d, "presets")
        if create:
            os.makedirs(d, exist_ok=True)
    return d


def _unique_stem(root, label):
    """A file stem for `label` that no file in `root` uses yet."""
    base = _safe_filename(label)
    stem, n = base, 1
    while os.path.exists(os.path.join(root, stem + ".json")):
        n += 1
        stem = "%s %d" % (base, n)
    return stem


def _safe_filename(label):
    s = re.sub(r"[^\w\-. ]", "_", label).strip(" .")
    return s or "profile"


def _joy_info(i):
    j = _rt["joys"].get(i)
    if j is None:
        return "", ""
    try:
        name = j.get_name()
    except Exception:  # noqa: BLE001
        name = "Joystick %d" % i
    try:
        guid = j.get_guid()
    except Exception:  # noqa: BLE001
        guid = name
    return name, guid


# ---- the controller view in a profile ------------------------------------

_VT_FIELDS = ("name", "bank", "label", "icon", "use_color")
_VE_FIELDS = ("bank", "visible", "rot", "shear", "flip_x", "flip_y",
              "show_value", "value_digits", "wire_thickness", "use_outline",
              "kind", "name", "text", "font_size", "align", "mapping",
              "x2", "y2", "bend", "thickness", "arrow", "shape_saved",
              "dash", "use_fill", "fill_opacity", "corner", "ellipse",
              "x", "y", "w", "h", "shape", "show_label",
              "use_pos", "use_rest", "use_neg", "use_max", "use_min",
              "show_divider", "set_layout", "grid_by", "grid_lines")
_VE_COLORS = ("color", "color_rest", "color_neg", "color_max", "color_min",
              "text_color", "line_color", "fill_color", "wire_color")
_VL_FIELDS = ("image", "show", "opacity", "fade", "fit", "compare", "margin", "end_margin")


def _collect_visual(s, idx, names):
    """The tabs of the controller view that belong to controller `idx`: tabs
    tied to it, and untied tabs that show one of its mappings (`names`)."""
    out = []
    for t in s.vis_tabs:
        elems = [e for e in s.vis_elems if e.tab == t.uid]
        if not (t.device == idx or
                (t.device == 0 and any(e.mapping in names for e in elems))):
            continue
        tab = {f: getattr(t, f) for f in _VT_FIELDS}
        tab["bound"] = t.device == idx
        tab["color"] = list(t.color)
        tab["elements"] = []
        for e in elems:
            d = {f: getattr(e, f) for f in _VE_FIELDS}
            for c in _VE_COLORS:
                d[c] = list(getattr(e, c))
            d["layers"] = [{f: getattr(l, f) for f in _VL_FIELDS}
                           for l in e.layers]
            d["cells"] = [{"image": c.image} for c in e.cells]
            d["handles"] = [[h.u, h.v] for h in e.handles]
            d["wire_handles"] = [[h.u, h.v] for h in e.wire_handles]
            d["link"] = next((k for k, o in enumerate(elems)
                              if e.source_eid and o.eid == e.source_eid), -1)
            d["parent"] = next((k for k, o in enumerate(elems)
                                if e.parent_eid and o.eid == e.parent_eid),
                               -1)
            tab["elements"].append(d)
        out.append(tab)
    return out


def _export_images(visual, root, stem):
    """Copy the pictures of `visual` into <root>/images/<stem>/ and point the
    saved layers at the copies (a path relative to `root`). Returns how many
    picture files could not be found."""
    dst_dir = os.path.join(root, "images", stem)
    absdst = os.path.abspath(dst_dir)
    used, names, missing = {}, set(), 0
    layers = [ly for tab in visual for el in tab["elements"]
              for ly in el["layers"] + el.get("cells", [])
              if ly.get("image")]
    for ly in layers:            # pictures already in place keep their name
        src = os.path.abspath(bpy.path.abspath(ly["image"]))
        if os.path.dirname(src) == absdst and os.path.isfile(src):
            names.add(os.path.basename(src))
    for ly in layers:
        src = os.path.abspath(bpy.path.abspath(ly["image"]))
        if src in used:
            ly["image"] = used[src]
            continue
        if not os.path.isfile(src):
            missing += 1
            continue
        if os.path.dirname(src) == absdst:
            name = os.path.basename(src)
        else:
            base, ext = os.path.splitext(os.path.basename(src))
            name, n = base + ext, 1
            while name in names:
                n += 1
                name = "%s_%d%s" % (base, n, ext)
            os.makedirs(dst_dir, exist_ok=True)
            shutil.copy2(src, os.path.join(dst_dir, name))
        names.add(name)
        used[src] = ly["image"] = "images/%s/%s" % (stem, name)
    if os.path.isdir(dst_dir):          # drop pictures no layer uses now
        for f in os.listdir(dst_dir):
            if f not in names and os.path.isfile(os.path.join(dst_dir, f)):
                try:
                    os.remove(os.path.join(dst_dir, f))
                except OSError:
                    pass
        try:
            os.rmdir(dst_dir)           # only succeeds when empty
        except OSError:
            pass
    return missing


def _apply_visual(s, tabs, root, idx):
    """Put saved tabs into the controller view. A tab with the same name is
    replaced, so loading twice does not pile up copies."""
    from .visual import _new_tab
    for td in tabs:
        if not isinstance(td, dict):
            continue
        name = td.get("name") or "Tab"
        if any(t.name == name and t.lock for t in s.vis_tabs):
            continue                    # a locked layout is not replaced
        for k in range(len(s.vis_tabs) - 1, -1, -1):
            if s.vis_tabs[k].name == name:
                uid = s.vis_tabs[k].uid
                for j in range(len(s.vis_elems) - 1, -1, -1):
                    if s.vis_elems[j].tab == uid:
                        s.vis_elems.remove(j)
                s.vis_tabs.remove(k)
        t = _new_tab(s, name)
        try:
            t.bank = int(td.get("bank", 0))
        except (TypeError, ValueError):
            pass
        t.device = idx if td.get("bound") else 0
        for f in ("label", "icon"):
            if isinstance(td.get(f), str):
                setattr(t, f, td[f])
        t.use_color = bool(td.get("use_color", False))
        if isinstance(td.get("color"), (list, tuple)) and len(td["color"]) == 3:
            try:
                t.color = tuple(float(c) for c in td["color"])
            except (TypeError, ValueError):
                pass
        made = []
        for ed in td.get("elements", []):
            if not isinstance(ed, dict):
                continue
            e = s.vis_elems.add()
            made.append((len(s.vis_elems) - 1, ed.get("link", -1),
                         ed.get("parent", -1)))
            e.tab = t.uid
            for f in _VE_FIELDS:
                if f in ed:
                    try:
                        setattr(e, f, ed[f])
                    except (TypeError, ValueError):
                        pass
            for key, pts, cnt in (("handles", e.handles, "curve_count"),
                                  ("wire_handles", e.wire_handles,
                                   "wire_count")):
                for pair in ed.get(key, []):
                    try:
                        h = pts.add()
                        h.u, h.v = float(pair[0]), float(pair[1])
                    except (TypeError, ValueError, IndexError):
                        pass
                setattr(e, cnt, len(pts))
            for c in _VE_COLORS:
                if c in ed:
                    try:
                        setattr(e, c, tuple(ed[c]))
                    except (TypeError, ValueError):
                        pass
            for cd in ed.get("cells", []):
                cl = e.cells.add()
                v = cd.get("image", "")
                if isinstance(v, str) and v.startswith("images/"):
                    v = os.path.join(root, *v.split("/"))
                try:
                    cl.image = v
                except (TypeError, ValueError):
                    pass
            for ld in ed.get("layers", []):
                ly = e.layers.add()
                for f in _VL_FIELDS:
                    if f in ld:
                        v = ld[f]
                        if f == "image" and isinstance(v, str) \
                                and v.startswith("images/"):
                            v = os.path.join(root, *v.split("/"))
                        try:
                            setattr(ly, f, v)
                        except (TypeError, ValueError):
                            pass
        for gi, li, pi in made:            # connect the Value texts again
            if isinstance(li, int) and 0 <= li < len(made):
                src = s.vis_elems[made[li][0]]
                if not src.eid:
                    src.eid = s.vis_next_eid
                    s.vis_next_eid += 1
                s.vis_elems[gi].source_eid = src.eid
            if isinstance(pi, int) and 0 <= pi < len(made):
                par = s.vis_elems[made[pi][0]]      # ... and the parents
                if not par.eid:
                    par.eid = s.vis_next_eid
                    s.vis_next_eid += 1
                s.vis_elems[gi].parent_eid = par.eid
    s.vis_active_tab = max(0, min(s.vis_active_tab, len(s.vis_tabs) - 1))
    s.vis_active_elem = -1


def _build_profile(s, idx, label):
    """Everything that belongs to controller `idx`, as a dict ready to save,
    or None when no mapping uses it."""
    cname, guid = _joy_info(idx)
    maps = [{**{f: getattr(m, f) for f in _PROFILE_FIELDS},
             "device2": m.device2, "device2_same": m.device2 == m.device,
             "sub_a": _sub_dict(m.sub_a, idx),
             "sub_b": _sub_dict(m.sub_b, idx),
             "tch": ({t: _tchan_dict(_tchan(m, t), idx) for t in _TAGS}
                     if m.source == "TRANSFORM" else {}),
             "bset": [{"here": b.device == idx, "device": b.device,
                       "index": b.index, "value": b.value}
                      for b in m.bset],
             "ctl": (_tchan_dict(m.ctl, idx)
                     if m.source in ("NUMBER", "LIST", "RANDOM") else {}),
             "cch": ({c: _tchan_dict(getattr(m, c), idx) for c in _CC_NAMES}
                     if m.source == "COLOR" else {}),
             "lst_items": [{"alias": it.alias, "value": it.value}
                           for it in m.lst_items]}
            for m in s.mappings if _belongs_to(m, idx)]
    if not maps:
        return None
    switches = [{"button": sw.button, "mode": sw.mode, "target": sw.target,
                 "alias": sw.alias, "virtual": sw.virtual,
                 "virtual_cell": sw.virtual_cell}
                for sw in s.bank_switches if sw.device == idx]
    acts = [{**{f: getattr(a, f) for f in _ACTION_FIELDS},
             "jump_frames": [{"name": e.name, "frame": e.frame}
                             for e in a.jump_frames]}
            for a in s.actions if a.device == idx and a.kind != "PYTHON"]
    visual = _collect_visual(s, idx, {m["name"] for m in maps})
    data = {"version": 1, "idx_base": 1, "label": label, "controller": cname,
            "guid": guid, "mappings": maps,
            "bank_switches": switches, "bank_count": s.bank_count,
            "actions": acts}
    if visual:
        data["visual"] = visual
    return data


def _write_profile(data, stem, preset=False):
    """Write a profile or preset, copying its pictures next to it. Returns
    how many pictures were missing."""
    root = _store_root(preset, create=True)
    missing = _export_images(data.get("visual", []), root, stem)
    with open(os.path.join(root, stem + ".json"), "w",
              encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return missing


_preset_cache = {"stamp": None, "items": [], "checked": 0.0}


def _invalidate_presets():
    _preset_cache["stamp"] = None
    _preset_cache["checked"] = 0.0


def _read_presets():
    """List of (stem, data) for every readable preset file."""
    now = time.monotonic()
    c = _preset_cache
    if c["stamp"] is not None and now - c["checked"] < 1.0:
        return c["items"]
    c["checked"] = now
    d = _store_root(True)
    stamp = []
    try:
        for e in os.scandir(d):
            if e.name.lower().endswith(".json"):
                st = e.stat()
                stamp.append((e.name, st.st_mtime_ns, st.st_size))
    except OSError:
        pass
    stamp = tuple(sorted(stamp))
    if stamp == c["stamp"]:
        return c["items"]
    items = []
    for name, _mt, _sz in stamp:
        try:
            with open(os.path.join(d, name), "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict) and isinstance(data.get("mappings"), list):
            items.append((name[:-5], data))
    c.update(stamp=stamp, items=items)
    return items


_AUTO_FILE = "autoload.index"
_scan_cache = {"stamp": None, "profiles": [], "auto": {}, "checked": 0.0}


def _invalidate_profiles():
    _scan_cache["stamp"] = None
    _scan_cache["checked"] = 0.0


def _scan():
    """Profiles + auto-load table, re-read from disk only when files change."""
    now = time.monotonic()
    if _scan_cache["stamp"] is not None and now - _scan_cache["checked"] < 1.0:
        return _scan_cache       # panels redraw often; hit the disk <= 1x/s
    _scan_cache["checked"] = now
    d = _profile_dir()
    stamp = []
    try:
        for e in os.scandir(d):
            if e.name.lower().endswith(".json") or e.name == _AUTO_FILE:
                st = e.stat()
                stamp.append((e.name, st.st_mtime_ns, st.st_size))
    except OSError:
        pass
    stamp = tuple(sorted(stamp))
    if stamp == _scan_cache["stamp"]:
        return _scan_cache

    profiles, auto = [], {}
    for name, _mt, _sz in stamp:
        try:
            with open(os.path.join(d, name), "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        if name == _AUTO_FILE:
            auto = {k: v for k, v in data.items()
                    if isinstance(k, str) and isinstance(v, str)}
        elif isinstance(data.get("mappings"), list):
            profiles.append((name[:-5], data))
    stems = {st for st, _ in profiles}
    _scan_cache.update(
        stamp=stamp, profiles=profiles,
        auto={g: st for g, st in auto.items() if st in stems})
    return _scan_cache


def _read_profiles():
    """List of (stem, data) for every readable profile file."""
    return _scan()["profiles"]


def _auto_map():
    """{controller guid: profile stem} for profiles set to auto-load."""
    return _scan()["auto"]


def _profile_is_auto(stem):
    c = _scan()
    guid = next((d.get("guid") for st, d in c["profiles"] if st == stem), None)
    return bool(guid) and c["auto"].get(guid) == stem


def _upgrade_profile(data):
    """Profiles saved before numbers started at 1 count devices, axes, buttons
    and hats from 0. They have no "idx_base" marker: shift them up by one."""
    if data.get("idx_base") == 1:
        return data

    def bump(d, *keys):
        for k in keys:
            if isinstance(d.get(k), int) and not isinstance(d.get(k), bool):
                d[k] += 1

    for entry in data.get("mappings", []):
        if not isinstance(entry, dict):
            continue
        bump(entry, "index", "index2", "device2", "wave_gate_button")
        for tag in ("sub_a", "sub_b"):
            if isinstance(entry.get(tag), dict):
                bump(entry[tag], "index", "device")
    for entry in data.get("bank_switches", []):
        if isinstance(entry, dict):
            bump(entry, "button")
    for entry in data.get("actions", []):
        if isinstance(entry, dict):
            bump(entry, "index")
    data["idx_base"] = 1
    return data


def _apply_profile(s, stem, idx, preset=False):
    """Apply profile (or preset) `stem` to device `idx` on settings `s`.
    Same-named mappings are updated in place; missing ones are created.
    Returns (data, updated, created). Raises on read errors."""
    root = _store_root(preset)
    with open(os.path.join(root, stem + ".json"), "r",
              encoding="utf-8") as f:
        data = _upgrade_profile(json.load(f))
    updated = created = 0
    for entry in data.get("mappings", []):
        name = entry.get("name")
        if not name:
            continue
        m = next((x for x in s.mappings if x.name == name), None)
        if m is None:
            m = _new_mapping(s, name)
            created += 1
        else:
            updated += 1
        for f in _PROFILE_FIELDS:
            if f == "name" or f not in entry:
                continue
            try:
                _set_any(m, f, entry[f])
            except (TypeError, ValueError):
                pass
        if m.source == "WAVE" and "wave_gate_button" in entry:
            # Profiles from an earlier build kept the gate button separately.
            try:
                m.index = int(entry["wave_gate_button"])
            except (TypeError, ValueError):
                pass
        m.device = idx
        if entry.get("device2_same", True):
            m.device2 = idx          # a pair on one controller follows it
        elif "device2" in entry:
            try:
                m.device2 = int(entry["device2"])
            except (TypeError, ValueError):
                pass
        for tag, sub in (("sub_a", m.sub_a), ("sub_b", m.sub_b)):
            if isinstance(entry.get(tag), dict):
                _apply_sub(sub, entry[tag], idx)
                if "step_mig" not in entry[tag]:
                    sub.step_mig = False    # older profile: Limit still to convert
                if "rest_mig" not in entry[tag]:
                    sub.rest_mig = False    # older profile: Rest still to set
        if isinstance(entry.get("tch"), dict) and entry["tch"]:
            m.tr_init = True
            for t in _TAGS:
                d = entry["tch"].get(t)
                if not isinstance(d, dict):
                    continue
                ch = _tchan(m, t)
                ch.virtual = bool(d.get("virtual", True))
                _apply_sub(ch, d, idx)
                ch.device2 = idx if d.get("device2_same", True) else int(
                    d.get("device2", 0))
                ch.index2 = int(d.get("index2", 0))
                ch.step_mig = ch.rest_mig = True
        if isinstance(entry.get("ctl"), dict) and entry["ctl"]:
            d = entry["ctl"]
            m.ctl_init = True
            ch = m.ctl
            ch.virtual = bool(d.get("virtual", False))
            _apply_sub(ch, d, idx)
            ch.device2 = idx if d.get("device2_same", True) else int(
                d.get("device2", 0))
            ch.index2 = int(d.get("index2", 0))
            ch.step_mig = ch.rest_mig = True
        if isinstance(entry.get("cch"), dict) and entry["cch"]:
            m.cc_init = True
            for c in _CC_NAMES:
                d = entry["cch"].get(c)
                if not isinstance(d, dict):
                    continue
                ch = getattr(m, c)
                ch.virtual = bool(d.get("virtual", False))
                _apply_sub(ch, d, idx)
                ch.device2 = idx if d.get("device2_same", True) else int(
                    d.get("device2", 0))
                ch.index2 = int(d.get("index2", 0))
                ch.step_mig = ch.rest_mig = True
        if isinstance(entry.get("lst_items"), list):
            m.lst_items.clear()
            for d in entry["lst_items"]:
                try:
                    it = m.lst_items.add()
                    it.alias = str(d.get("alias", ""))
                    it.value = float(d.get("value", 0.0))
                except (TypeError, ValueError, AttributeError):
                    pass
            try:
                m.lst_index = int(entry.get("lst_index", 0))
            except (TypeError, ValueError):
                pass
        if isinstance(entry.get("bset"), list):
            m.set_count = max(1, min(64, len(entry["bset"])))
            for b, d in zip(m.bset, entry["bset"]):
                try:
                    b.device = idx if d.get("here", True) else int(d["device"])
                    b.index = int(d["index"])
                    b.value = float(d["value"])
                except (TypeError, ValueError, KeyError):
                    pass
        if "step_mig" not in entry:
            m.step_mig = False
        if "rest_mig" not in entry:
            m.rest_mig = False
        m.learning = False
        m.learning2 = False

    # Bank switch buttons belong to the controller, so they travel with it.
    if "bank_switches" in data:
        for k in range(len(s.bank_switches) - 1, -1, -1):
            if s.bank_switches[k].device == idx:
                s.bank_switches.remove(k)
        for entry in data.get("bank_switches", []):
            sw = s.bank_switches.add()
            sw.device = idx
            for f in ("button", "mode", "target", "alias", "virtual",
                      "virtual_cell"):
                if f in entry:
                    try:
                        setattr(sw, f, entry[f])
                    except (TypeError, ValueError):
                        pass
        try:
            s.bank_count = max(s.bank_count, int(data.get("bank_count", 1)))
        except (TypeError, ValueError):
            pass
        _rt["sw_last"] = {k: v for k, v in _rt["sw_last"].items()
                          if k[0] != _scope(s.id_data)}
    if "actions" in data:
        for k in range(len(s.actions) - 1, -1, -1):
            if s.actions[k].device == idx and s.actions[k].kind != "PYTHON":
                s.actions.remove(k)
        for entry in data.get("actions", []):
            if not isinstance(entry, dict):
                continue
            a = s.actions.add()
            a.device = idx
            for f in _ACTION_FIELDS:
                if f in entry:
                    try:
                        setattr(a, f, entry[f])
                    except (TypeError, ValueError):
                        pass
            for e in entry.get("jump_frames") or []:
                if isinstance(e, dict) and isinstance(e.get("frame"), int):
                    n = a.jump_frames.add()
                    n.frame = e["frame"]
                    n.name = str(e.get("name", ""))
        _rt["act_last"] = {}
        _rt["act_press"] = {}
        _rt["rec"] = None
    if isinstance(data.get("visual"), list):
        _apply_visual(s, data["visual"], root, idx)
    return data, updated, created


def _auto_apply(scenes):
    """Apply each newly connected controller's auto-load profile."""
    pending = _rt["pending"]
    if not pending:
        return
    _rt["pending"] = []
    auto = _auto_map()
    done = set()   # two identical controllers: only the first gets the profile
    for idx, guid in pending:
        if guid in done or idx not in _rt["joys"]:
            continue
        if _joy_info(idx)[1] != guid:
            continue
        stem = auto.get(guid)
        if not stem:
            continue
        done.add(guid)
        for sc in scenes:
            if not sc.joydriver.auto_load:
                continue
            try:
                data, u, c = _apply_profile(sc.joydriver, stem, idx)
            except Exception as e:  # noqa: BLE001
                _rt["auto_msg"] = "Auto-load failed: %s" % e
                continue
            _rt["auto_msg"] = "Auto-loaded '%s' onto device %d (%d updated, %d new)" % (
                data.get("label", stem), idx, u, c)
    _redraw_ui()


def _device_items(self, context):
    global _dev_items
    items = []
    for i in sorted(_rt["joys"]):
        name, guid = _joy_info(i)
        items.append((str(i), "%d: %s" % (i, name), guid))
    if not items:
        items = [("-1", "No devices", "Enable polling and rescan")]
    # "-2", "-3"...: unique ids that int() reads as "no such controller"
    _dev_items = _pad_items(self, "profile_device", items,
                            lambda k: str(-1 - k), "(not connected)")
    return _dev_items


def _profile_items(self, context):
    global _profile_items_cache
    try:
        idx = int(self.profile_device)
    except ValueError:
        idx = -1
    guid = _joy_info(idx)[1]
    items = []
    auto = _auto_map()
    for stem, data in _read_profiles():
        if self.profile_all or not guid or data.get("guid") == guid:
            label = data.get("label", stem)
            if auto.get(data.get("guid")) == stem:
                label += "  (auto)"
            items.append((stem, label, data.get("controller", "")))
    if not items:
        items = [("NONE", "(no profiles)", "")]
    _profile_items_cache = _pad_items(self, "profile_pick", items,
                                      lambda k: "NONE:%d" % k)
    return _profile_items_cache


def _preset_items(self, context):
    global _preset_items_cache
    items = [(stem, d.get("label", stem), d.get("controller", ""))
             for stem, d in _read_presets()]
    if not items:
        items = [("NONE", "(no presets)", "")]
    _preset_items_cache = _pad_items(self, "preset_pick", items,
                                     lambda k: "NONE:%d" % k)
    return _preset_items_cache


_preset_items_cache = []
