# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: controller profiles."""

import json
import os
import re
import time

import bpy

from .common import _pad_items, _redraw_ui, _rt
from .drivers import _new_mapping


# --------------------------------------------------------------------------
# Controller profiles (JSON files in the user's extension data folder)
# --------------------------------------------------------------------------

_ACTION_FIELDS = ("kind", "input", "index", "frames", "advance", "repeat",
                  "mute_target", "mute_bank", "mute_mapping",
                  "rec_enabled", "long_time", "rec_min_change",
                  "rec_interval")

# adv_input .. combine come right after "index" so their update callbacks
# settle before the saved output range is applied.
_PROFILE_FIELDS = ("name", "icon_path", "source", "index", "adv_input", "src2", "index2",
                   "combine", "deadzone", "invert",
                   "axis_range", "axis_mode", "hat_mode", "button_mode", "out_min", "out_max",
                   "out_degrees", "rate_speed", "rate_tap", "rate_tap_time", "pulse_hold", "step_amount", "step_limit", "smoothing", "bank", "curve", "curve_strength",
                   "transition", "rise_time", "fall_time", "ramp_curve",
                   "wave_shape", "wave_freq", "wave_amp", "wave_phase",
                   "wave_duty", "wave_gate", "wave_stop", "wave_freq_src",
                   "wave_amp_src")


# The settings of one input (a Multi-Source mapping stores two of these).
_INPUT_FIELDS = ("source", "index", "deadzone", "invert", "axis_range",
                 "axis_mode", "hat_mode",
                 "button_mode", "out_min", "out_max", "out_degrees",
                 "rate_speed", "rate_tap", "rate_tap_time", "pulse_hold", "step_amount", "step_limit", "smoothing",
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
                setattr(sub, f, d[f])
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


def _belongs_to(m, idx):
    """Whether mapping m belongs in controller idx's profile. A wave
    generator belongs to a controller only if a button of it gates the wave;
    a Multi-Source mapping if either of its inputs is on the controller."""
    if m.source == "MULTI":
        return m.sub_a.device == idx or m.sub_b.device == idx
    if m.source == "WAVE":
        return m.wave_gate != "ALWAYS" and m.device == idx
    return m.device == idx

_dev_items = []      # kept alive: Blender needs enum item lists to persist
_profile_items_cache = []


_profile_dir_cache = []


def _profile_dir():
    if _profile_dir_cache:
        return _profile_dir_cache[0]
    try:
        d = bpy.utils.extension_path_user(
            __package__, path="profiles", create=True)
    except Exception:  # noqa: BLE001  (not installed as an extension)
        d = os.path.join(bpy.utils.user_resource("CONFIG"),
                         "blendjoy_profiles")
        os.makedirs(d, exist_ok=True)
    _profile_dir_cache.append(d)
    return d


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


def _apply_profile(s, stem, idx):
    """Apply profile `stem` to device `idx` on settings `s`.
    Same-named mappings are updated in place; missing ones are created.
    Returns (data, updated, created). Raises on read errors."""
    with open(os.path.join(_profile_dir(), stem + ".json"), "r",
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
                setattr(m, f, entry[f])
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
            for f in ("button", "mode", "target"):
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
                          if k[0] != s.id_data.name}
    if "actions" in data:
        for k in range(len(s.actions) - 1, -1, -1):
            if s.actions[k].device == idx:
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
        _rt["act_last"] = {}
        _rt["act_press"] = {}
        _rt["rec"] = None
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
