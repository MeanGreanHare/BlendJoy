# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: operators."""

import json
import os
import shutil
import threading

import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    IntProperty,
    StringProperty,
)
from bpy.types import Operator

from . import midiinput
from .common import (_carrier, _cfg, _coll_by_key, _drive_allowed, _scope_key, _src_for_collection, _src_of, _clear_learning, _driver_path, _rt,
                     _redraw_ui, _shown_bank, _src, _sync_config_list,
                     _toggle_bank_mute)
from .devices import (
    _init,
    _install_poll,
    _install_worker,
    _modules_dir,
    _rescan,
)
from .banks import _duplicate_bank, _set_bank
from .keying import (_adopt_drivers, _key_driven, _rec_stop, _rec_toggle,
                     _retarget_drivers)
from .profiles import (
    _ACTION_FIELDS,
    _AUTO_FILE,
    _PROFILE_FIELDS,
    _apply_profile,
    _build_profile,
    _invalidate_presets,
    _store_root,
    _unique_stem,
    _write_profile,
    _sub_dict,
    _auto_map,
    _belongs_to,
    _invalidate_profiles,
    _joy_info,
    _profile_dir,
    _read_profiles,
    _safe_filename,
)
from .processing import _return_origin
from .props import _ACTION_KINDS
from .drivers import (
    _copy_config,
    _duplicate_mapping,
    _add_driver,
    _hovered_index,
    _new_mapping,
    _target_from_context,
)


# --------------------------------------------------------------------------
# Operators
# --------------------------------------------------------------------------

def _pick_ok(stem):
    """Is this profile choice a real profile (not "(no profiles)" or a
    placeholder that keeps the list long enough)?"""
    return bool(stem) and stem != "NONE" and not stem.startswith("NONE:")


class JOYDRIVER_OT_install_pygame(Operator):
    bl_idname = "joydriver.install_pygame"
    bl_label = "Install pygame-ce"
    bl_description = ("Download pygame-ce from PyPI (internet access) and "
                      "install it into Blender's user modules folder")

    def execute(self, context):
        st = _rt["install"]
        if st["state"] == "running":
            return {"CANCELLED"}
        st["state"], st["msg"] = "running", ""
        threading.Thread(target=_install_worker, args=(_modules_dir(),),
                         daemon=True).start()
        bpy.app.timers.register(_install_poll, first_interval=0.5)
        self.report({"INFO"}, "Installing pygame-ce...")
        return {"FINISHED"}


class JOYDRIVER_OT_rescan(Operator):
    bl_idname = "joydriver.rescan"
    bl_label = "Rescan Devices"
    bl_description = "Re-enumerate connected joysticks"

    def execute(self, context):
        if _init() is None:
            self.report({"ERROR"}, _rt["err"] or "pygame unavailable")
            return {"CANCELLED"}
        _rt["idle_since"] = None    # keep SDL alive a while after a manual scan
        midiinput.request_refresh()
        _rescan()
        self.report({"INFO"}, "%d device(s) found" % len(_rt["joys"]))
        return {"FINISHED"}


def _reserve(s, number):
    """Reserve `number` for the device that has it now (by name and USB ids,
    and by serial number when it has one). Replaces a reservation of that
    number."""
    info = _rt["ids"].get(number)
    if info is None:
        return False
    for k in range(len(s.device_slots) - 1, -1, -1):
        if s.device_slots[k].number == number:
            s.device_slots.remove(k)
    sl = s.device_slots.add()
    sl.number = number
    sl.name, sl.vp, sl.serial = info["name"], info["vp"], info["serial"]
    _rt["need_scan"] = True
    return True


class JOYDRIVER_OT_device_reserve(Operator):
    bl_idname = "joydriver.device_reserve"
    bl_label = "Reserve Device Number"
    bl_description = ("Keep this device's number: the device gets it back "
                      "whenever it is connected, in any order and on any "
                      "computer that opens this file, and no other device "
                      "takes it. Click again to release it")
    bl_options = {"REGISTER", "UNDO"}

    device: IntProperty(default=1)

    def execute(self, context):
        s = context.scene.joydriver
        info = _rt["ids"].get(self.device)
        if info is not None and info.get("slot") is not None:
            s.device_slots.remove(info["slot"])
            _rt["need_scan"] = True
        elif not _reserve(s, self.device):
            return {"CANCELLED"}
        return {"FINISHED"}


class JOYDRIVER_OT_device_reserve_all(Operator):
    bl_idname = "joydriver.device_reserve_all"
    bl_label = "Reserve All Connected"
    bl_description = "Reserve the current number of every connected device"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.joydriver
        n = 0
        for number, info in sorted(_rt["ids"].items()):
            if info.get("slot") is None and _reserve(s, number):
                n += 1
        self.report({"INFO"}, "%d device number(s) reserved" % n)
        return {"FINISHED"}


class JOYDRIVER_OT_device_unreserve(Operator):
    bl_idname = "joydriver.device_unreserve"
    bl_label = "Release Reserved Number"
    bl_description = "Release this reserved device number"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(default=0)

    def execute(self, context):
        s = context.scene.joydriver
        if 0 <= self.index < len(s.device_slots):
            s.device_slots.remove(self.index)
            _rt["need_scan"] = True
        return {"FINISHED"}


def _collection_items(self, context):
    """Collections of this scene that do not have a configuration yet."""
    items = []
    try:
        for coll in context.scene.collection.children_recursive:
            if not coll.joydriver.configured and getattr(
                    coll, "library", None) is None:
                items.append((coll.name, coll.name, ""))
    except Exception:  # noqa: BLE001
        pass
    _coll_cache[:] = items or [("", "(none)", "")]
    return _coll_cache


_coll_cache = []


class JOYDRIVER_OT_config_add(Operator):
    bl_idname = "joydriver.config_add"
    bl_label = "Add Collection Configuration"
    bl_description = ("Give a collection a BlendJoy configuration of its "
                      "own (mappings, banks, actions, controller view). It "
                      "stays with the collection when it is appended or "
                      "linked into another file")
    bl_options = {"REGISTER", "UNDO"}

    collection: EnumProperty(name="Collection", items=_collection_items)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        coll = bpy.data.collections.get(self.collection)
        if coll is None:
            self.report({"WARNING"}, "No collection to configure")
            return {"CANCELLED"}
        if getattr(coll, "library", None) is not None:
            self.report({"WARNING"}, "A linked collection cannot take a "
                        "configuration; make it local first")
            return {"CANCELLED"}
        cfg = coll.joydriver
        cfg.configured = True
        _carrier(_src_for_collection(context.scene, coll))
        ctx = context.scene.joydriver
        ctx.config_source = coll.name
        _sync_config_list(context.scene)
        return {"FINISHED"}


class JOYDRIVER_OT_config_remove(Operator):
    bl_idname = "joydriver.config_remove"
    bl_label = "Remove Collection Configuration"
    bl_description = ("Stop using this collection's own configuration. Its "
                      "mappings are kept in the file, switched off, and come "
                      "back if you add the configuration again")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        sj = context.scene.joydriver
        coll = _coll_by_key(sj.config_source)
        return bool(sj.config_source) and (coll is None or
                                           getattr(coll, "library", None) is None)

    def execute(self, context):
        sj = context.scene.joydriver
        coll = _coll_by_key(sj.config_source)
        if coll is not None:
            coll.joydriver.configured = False
        sj.config_source = ""
        _sync_config_list(context.scene)
        return {"FINISHED"}


def _copy_target_items(self, context):
    """Where the selected configuration can be copied to: the scene and
    every local collection of it, except the one being copied."""
    here = _src(context.scene).name
    items = []
    try:
        if here != context.scene.name:
            items.append(("S", "Scene", "The scene's configuration"))
        for coll in context.scene.collection.children_recursive:
            if getattr(coll, "library", None) is None and \
                    _scope_key(coll) != here:
                items.append(("C:" + coll.name, coll.name,
                              "Configured now" if coll.joydriver.configured
                              else "Has no configuration yet"))
    except Exception:  # noqa: BLE001
        pass
    _copy_cache[:] = items or [("", "(none)", "")]
    return _copy_cache


_copy_cache = []


class JOYDRIVER_OT_config_copy(Operator):
    bl_idname = "joydriver.config_copy"
    bl_label = "Copy Configuration"
    bl_description = ("Copy the selected configuration (mappings, banks, "
                      "bank switches, actions, controller view) onto "
                      "another collection or the scene, replacing what it "
                      "has. Drivers are not copied: the copies drive "
                      "nothing until you point them at properties")
    bl_options = {"REGISTER", "UNDO"}

    target: EnumProperty(name="Copy To", items=_copy_target_items)
    move_drivers: BoolProperty(
        name="Move Its Drivers", default=True,
        description="When copying onto a collection: make the BlendJoy "
                    "drivers inside that collection (its objects, shape "
                    "keys, materials) read the copy instead of the "
                    "configuration they read now, so the collection works "
                    "on its own when it is linked or appended elsewhere")
    with_view: BoolProperty(
        name="Controller View", default=True,
        description="Also copy the controller view (tabs, pictures, "
                    "elements)")

    @classmethod
    def poll(cls, context):
        return len(_copy_target_items(None, context)) > 0 and \
            _copy_cache[0][0] != ""

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        sc = context.scene
        src = _src(sc).joydriver
        if self.target == "S":
            dst_src = _src_of(sc)
            coll = None
        else:
            coll = _coll_by_key(self.target[2:])
            if coll is None:
                self.report({"WARNING"}, "No such collection")
                return {"CANCELLED"}
            dst_src = _src_for_collection(sc, coll)
        if dst_src.joydriver.as_pointer() == src.as_pointer():
            self.report({"WARNING"}, "Pick a different target")
            return {"CANCELLED"}
        n = _copy_config(src, dst_src.joydriver, self.with_view)
        moved = 0
        if coll is not None:
            coll.joydriver.configured = True
            new_car = _carrier(dst_src)
            if self.move_drivers and not _src(sc).linked:
                moved = _retarget_drivers(
                    coll, _carrier(_src(sc)), new_car,
                    {m.name for m in src.mappings})
        _sync_config_list(sc)
        _rt["force_dirty"] = True
        self.report({"INFO"}, "Copied %d mapping(s) to %s%s" % (
            n, "the scene" if coll is None else "'%s'" % coll.name,
            "; %d driver(s) now read it" % moved if moved else ""))
        return {"FINISHED"}


class JOYDRIVER_OT_config_adopt(Operator):
    bl_idname = "joydriver.config_adopt"
    bl_label = "Adopt Drivers"
    bl_description = ("Make the BlendJoy drivers inside the selected "
                      "collection (objects, shape keys, materials...) read "
                      "this collection's configuration, for every mapping "
                      "it has, wherever they read from now")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        src = _src(context.scene)
        return src.coll is not None and not src.linked

    def execute(self, context):
        sc = _src(context.scene)
        n = _adopt_drivers(sc.coll, _carrier(sc),
                           {m.name for m in sc.joydriver.mappings})
        _sync_config_list(context.scene)
        _rt["force_dirty"] = True
        self.report({"INFO"}, "%d driver(s) now read '%s'" % (n, sc.coll.name))
        return {"FINISHED"}


class JOYDRIVER_OT_config_inspect(Operator):
    bl_idname = "joydriver.config_inspect"
    bl_label = "Inspect Configurations"
    bl_description = ("List what BlendJoy finds in each collection that has "
                      "a configuration: where it comes from and how much "
                      "data is in it (also printed to the system console)")

    def invoke(self, context, event):
        self._lines = _inspect_lines(context)
        for ln in self._lines:
            print("BlendJoy:", ln)
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, context):
        col = self.layout.column(align=True)
        for ln in getattr(self, "_lines", []):
            col.label(text=ln)

    def execute(self, context):
        return {"FINISHED"}


def _inspect_lines(context):
    lines = []
    for coll in bpy.data.collections:
        try:
            cfg = coll.joydriver
            raw = coll.get("joydriver")
            if not cfg.configured and raw is None:
                continue
            lib = getattr(getattr(coll, "library", None), "filepath", "")
            rk = list(raw.keys()) if raw is not None else []
            rm = len(raw["mappings"]) if raw is not None and "mappings" in raw else 0
            lines.append("%s%s: configured=%s, mappings=%d (stored %d), "
                         "banks=%d, view elements=%d" % (
                             coll.name_full, "  [linked]" if lib else "",
                             cfg.configured, len(cfg.mappings), rm,
                             cfg.bank_count, len(cfg.vis_elems)))
            try:
                from .common import _bj_texts_in
                for tx, kinds in _bj_texts_in(coll).items():
                    lines.append("    drivers read '%s': %s" % (
                        tx.name_full, ", ".join(
                            "%s x%d" % kv for kv in sorted(kinds.items()))))
                car = cfg.carrier
                lines.append("    its own text: %s" % (
                    car.name_full if car is not None else "none"))
            except Exception as ex:  # noqa: BLE001
                lines.append("    (drivers not listed: %s)" % ex)
        except Exception as ex:  # noqa: BLE001
            lines.append("%s: %s" % (coll.name_full, ex))
    sj = context.scene.joydriver
    lines.append("Scene: %d mapping(s), selected configuration: '%s'" % (
        len(sj.mappings), sj.config_source or "Scene"))
    return lines


class JOYDRIVER_OT_mapping_add(Operator):
    bl_idname = "joydriver.mapping_add"
    bl_label = "Add Mapping"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        _new_mapping(_cfg(context.scene))
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_duplicate(Operator):
    bl_idname = "joydriver.mapping_duplicate"
    bl_label = "Duplicate Mapping"
    bl_description = ("Copy the selected mapping, with all its settings. The "
                      "copy drives nothing until you point it at a property")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return len(_cfg(context.scene).mappings) > 0

    def execute(self, context):
        s = _cfg(context.scene)
        src = s.mappings[min(s.active_index, len(s.mappings) - 1)]
        _duplicate_mapping(s, src)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_duplicate(Operator):
    bl_idname = "joydriver.bank_duplicate"
    bl_label = "Duplicate Bank"
    bl_description = ("Copy this bank, with its name, colour and all its "
                      "mappings, into a new bank at the end of the list")
    bl_options = {"REGISTER", "UNDO"}

    bank: IntProperty(min=1, max=128, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        new, n = _duplicate_bank(_cfg(context.scene), self.bank)
        if not new:
            self.report({"WARNING"}, "All 16 banks are in use")
            return {"CANCELLED"}
        self.report({"INFO"}, "Bank %d created with %d mapping(s)" % (new, n))
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_remove(Operator):
    bl_idname = "joydriver.mapping_remove"
    bl_label = "Remove Mapping"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return len(_cfg(context.scene).mappings) > 0

    def execute(self, context):
        s = _cfg(context.scene)
        s.mappings.remove(s.active_index)
        s.active_index = max(0, min(s.active_index, len(s.mappings) - 1))
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_move(Operator):
    bl_idname = "joydriver.mapping_move"
    bl_label = "Move Mapping"
    bl_options = {"REGISTER", "UNDO"}

    direction: EnumProperty(
        items=[("TOP", "Top", ""), ("UP", "Up", ""), ("DOWN", "Down", ""),
               ("BOTTOM", "Bottom", "")],
        options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, properties):
        return {"TOP": "Move the selected mapping to the top of the list",
                "UP": "Move the selected mapping up in the list",
                "DOWN": "Move the selected mapping down in the list",
                "BOTTOM": "Move the selected mapping to the bottom of the "
                          "list"}.get(properties.direction, "")

    @classmethod
    def poll(cls, context):
        return len(_cfg(context.scene).mappings) > 1

    def execute(self, context):
        s = _cfg(context.scene)
        i = s.active_index
        j = {"TOP": 0, "UP": i - 1, "DOWN": i + 1,
             "BOTTOM": len(s.mappings) - 1}[self.direction]
        if (not (0 <= i < len(s.mappings) and 0 <= j < len(s.mappings))
                or j == i):
            return {"CANCELLED"}
        s.mappings.move(i, j)
        s.active_index = j
        return {"FINISHED"}


class JOYDRIVER_OT_learn(Operator):
    bl_idname = "joydriver.learn"
    bl_label = "Learn"
    bl_description = "Move an axis or press a button on the joystick to assign it"

    second: BoolProperty(
        default=False, options={"HIDDEN", "SKIP_SAVE"},
        description="Assign the Advanced Input's second input instead")
    side: StringProperty(
        default="", options={"HIDDEN", "SKIP_SAVE"},
        description="A or B: assign that half of a Multi-Source mapping. "
                    "P: assign only the positive button of a Button Pair")

    @classmethod
    def poll(cls, context):
        return len(_cfg(context.scene).mappings) > 0

    def execute(self, context):
        s = _cfg(context.scene)
        m = s.mappings[s.active_index]
        if self.second:
            was2 = m.learning2
            _clear_learning(s)
            m.learning2 = not was2
            if m.learning2:
                context.scene.joydriver.enabled = True
            return {"FINISHED"}
        target = {"A": m.sub_a, "B": m.sub_b}.get(self.side, m)
        pkey = (_src(context.scene).name, getattr(m, "name", ""))
        if self.side == "P":
            _rt["pair_one"].add(pkey)
        else:
            _rt["pair_one"].discard(pkey)
        was = target.learning
        if not was and target.source == "WAVE" and \
                target.wave_gate == "ALWAYS":
            # A wave needs a button to learn: make it a button-gated wave.
            target.wave_gate = "HOLD"
            self.report({"INFO"}, "Run set to While Button Held")
        _clear_learning(s)
        target.learning = not was
        if target.learning:
            context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_copy_path(Operator):
    bl_idname = "joydriver.copy_path"
    bl_label = "Copy Driver Path"
    bl_description = ('Copy the data path for a manual driver '
                      '(Prop: ID type Text, name "BlendJoy")')

    def execute(self, context):
        s = _cfg(context.scene)
        if not s.mappings:
            return {"CANCELLED"}
        m = s.mappings[s.active_index]
        context.window_manager.clipboard = _driver_path(m.name)
        self.report({"INFO"}, "Copied: " + _driver_path(m.name))
        return {"FINISHED"}


class JOYDRIVER_OT_drive_property(Operator):
    bl_idname = "joydriver.drive_property"
    bl_label = "Drive with Joystick"
    bl_description = "Create a driver on this property fed by a joystick mapping"
    bl_options = {"REGISTER", "UNDO"}

    use_new: BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})
    mapping: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return _target_from_context(context) is not None

    def execute(self, context):
        tgt = _target_from_context(context)
        if tgt is None:
            return {"CANCELLED"}
        idb, path, prop = tgt
        index = _hovered_index(prop)   # must run while the button is active
        sc = _src(context.scene)
        s = sc.joydriver
        if not _drive_allowed(sc, idb):
            self.report({"ERROR"}, "'%s' is not in the collection '%s' (or "
                        "inside it); this configuration only drives its own "
                        "collection" % (idb.name, sc.coll.name))
            return {"CANCELLED"}
        named = s.mappings.get(self.mapping) if self.mapping else None
        if sc.linked and named is None:
            if not s.mappings:
                self.report({"ERROR"}, "The linked configuration has no "
                            "mappings to drive with")
                return {"CANCELLED"}
            named = s.mappings[min(s.active_index, len(s.mappings) - 1)]
        if named is not None:                   # pasted from the view
            m = named
        elif self.use_new or not s.mappings:
            m = _new_mapping(s, prop.name or prop.identifier)
        else:
            m = s.mappings[s.active_index]
        try:
            n = _add_driver(idb, path, prop, sc, m.name, index)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Could not add driver: %s" % e)
            return {"CANCELLED"}
        context.scene.joydriver.enabled = True
        if self.use_new and not sc.linked:
            m.learning = True
            _clear_learning(s)
            m.learning = True
        where = ("component %d" % index if index >= 0
                 else "%d channel%s" % (n, "" if n == 1 else "s"))
        self.report({"INFO"}, "Driver added (%s) <- '%s'%s" % (
            where, m.name,
            " - move a control to assign it"
            if self.use_new and not sc.linked else ""))
        return {"FINISHED"}


class JOYDRIVER_OT_profile_save(Operator):
    bl_idname = "joydriver.profile_save"
    bl_label = "Save Profile"
    bl_description = ("Save every mapping that uses the selected controller "
                      "to a profile file")

    def execute(self, context):
        s = _cfg(context.scene)
        try:
            idx = int(s.profile_device)
        except ValueError:
            idx = -1
        if idx not in _rt["joys"]:
            self.report({"ERROR"}, "Select a connected controller first")
            return {"CANCELLED"}
        label = s.profile_name.strip() or _joy_info(idx)[0]
        data = _build_profile(s, idx, label)
        if data is None:
            self.report({"ERROR"}, "No mappings use device %d" % idx)
            return {"CANCELLED"}
        stem = _safe_filename(label)
        try:
            missing = _write_profile(data, stem)
        except OSError as e:
            self.report({"ERROR"}, "Could not write profile: %s" % e)
            return {"CANCELLED"}
        _invalidate_profiles()
        try:
            s.profile_pick = stem
        except TypeError:
            pass
        msg = "Saved '%s' (%d mappings)" % (label, len(data["mappings"]))
        if missing:
            msg += "; %d picture file(s) not found" % missing
        self.report({"WARNING"} if missing else {"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_OT_preset_save(Operator):
    bl_idname = "joydriver.preset_save"
    bl_label = "Save Preset"
    bl_description = ("Save the selected controller's mappings, bank "
                      "switches, actions and controller view as a preset in "
                      "the presets folder. An existing preset is not "
                      "replaced unless Overwrite is on")

    def execute(self, context):
        s = _cfg(context.scene)
        try:
            idx = int(s.profile_device)
        except ValueError:
            idx = -1
        if idx not in _rt["joys"]:
            self.report({"ERROR"}, "Select a connected controller first")
            return {"CANCELLED"}
        label = s.preset_name.strip() or _joy_info(idx)[0]
        data = _build_profile(s, idx, label)
        if data is None:
            self.report({"ERROR"}, "No mappings use device %d" % idx)
            return {"CANCELLED"}
        root = _store_root(True, create=True)
        if s.preset_overwrite:
            stem = _safe_filename(label)
        else:
            stem = _unique_stem(root, label)
            if stem != _safe_filename(label):
                data["label"] = label = "%s%s" % (
                    label, stem[len(_safe_filename(label)):])
        try:
            missing = _write_profile(data, stem, preset=True)
        except OSError as e:
            self.report({"ERROR"}, "Could not write preset: %s" % e)
            return {"CANCELLED"}
        _invalidate_presets()
        try:
            s.preset_pick = stem
        except TypeError:
            pass
        msg = "Saved preset '%s' (%d mappings)" % (label, len(data["mappings"]))
        if missing:
            msg += "; %d picture file(s) not found" % missing
        self.report({"WARNING"} if missing else {"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_OT_preset_load(Operator):
    bl_idname = "joydriver.preset_load"
    bl_label = "Load Preset"
    bl_description = ("Apply the preset to the selected controller. Mappings "
                      "with the same name are updated; missing ones are "
                      "created; view tabs with the same name are replaced")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = _cfg(context.scene)
        stem = s.preset_pick
        if not _pick_ok(stem):
            self.report({"ERROR"}, "No preset selected")
            return {"CANCELLED"}
        try:
            idx = int(s.profile_device)
        except ValueError:
            idx = -1
        if idx not in _rt["joys"]:
            self.report({"ERROR"}, "Select a connected controller first")
            return {"CANCELLED"}
        try:
            data, updated, created = _apply_profile(s, stem, idx, preset=True)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Could not load preset: %s" % e)
            return {"CANCELLED"}
        context.scene.joydriver.enabled = True
        self.report({"INFO"}, "Loaded preset '%s': %d updated, %d new" % (
            data.get("label", stem), updated, created))
        return {"FINISHED"}


class JOYDRIVER_OT_preset_delete(Operator):
    bl_idname = "joydriver.preset_delete"
    bl_label = "Delete Preset"
    bl_description = ("Delete the selected preset file from disk (its "
                      "pictures too)")

    @classmethod
    def poll(cls, context):
        return _pick_ok(_cfg(context.scene).preset_pick)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        stem = _cfg(context.scene).preset_pick
        root = _store_root(True)
        try:
            os.remove(os.path.join(root, stem + ".json"))
        except OSError as e:
            self.report({"ERROR"}, "Could not delete: %s" % e)
            return {"CANCELLED"}
        shutil.rmtree(os.path.join(root, "images", stem), ignore_errors=True)
        _invalidate_presets()
        self.report({"INFO"}, "Preset deleted")
        return {"FINISHED"}


class JOYDRIVER_OT_profile_load(Operator):
    bl_idname = "joydriver.profile_load"
    bl_label = "Load Profile"
    bl_description = ("Apply the profile to the selected controller. Mappings "
                      "with the same name are updated in place (drivers keep "
                      "working); missing ones are created")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = _cfg(context.scene)
        stem = s.profile_pick
        if not _pick_ok(stem):
            self.report({"ERROR"}, "No profile selected")
            return {"CANCELLED"}
        try:
            idx = int(s.profile_device)
        except ValueError:
            idx = -1
        if idx not in _rt["joys"]:
            self.report({"ERROR"}, "Select a connected controller first")
            return {"CANCELLED"}
        try:
            data, updated, created = _apply_profile(s, stem, idx)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Could not load profile: %s" % e)
            return {"CANCELLED"}

        context.scene.joydriver.enabled = True
        msg = "Loaded '%s': %d updated, %d new" % (
            data.get("label", stem), updated, created)
        if data.get("guid") and data["guid"] != _joy_info(idx)[1]:
            msg += " (profile was made for a different controller)"
            self.report({"WARNING"}, msg)
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_OT_profile_delete(Operator):
    bl_idname = "joydriver.profile_delete"
    bl_label = "Delete Profile"
    bl_description = "Delete the selected profile file from disk"

    @classmethod
    def poll(cls, context):
        return _pick_ok(_cfg(context.scene).profile_pick)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        s = _cfg(context.scene)
        path = os.path.join(_profile_dir(), s.profile_pick + ".json")
        try:
            os.remove(path)
        except OSError as e:
            self.report({"ERROR"}, "Could not delete: %s" % e)
            return {"CANCELLED"}
        shutil.rmtree(os.path.join(_profile_dir(), "images",
                                   s.profile_pick), ignore_errors=True)
        _invalidate_profiles()
        self.report({"INFO"}, "Profile deleted")
        return {"FINISHED"}


class JOYDRIVER_OT_profile_set_auto(Operator):
    bl_idname = "joydriver.profile_set_auto"
    bl_label = "Auto-Load"
    bl_description = ("Toggle: apply this profile automatically whenever its "
                      "controller connects (needs 'Auto-Load Profile on "
                      "Connect' enabled in the scene)")

    @classmethod
    def poll(cls, context):
        return _pick_ok(_cfg(context.scene).profile_pick)

    def execute(self, context):
        stem = _cfg(context.scene).profile_pick
        data = next((d for st, d in _read_profiles() if st == stem), None)
        guid = data.get("guid") if data else None
        if not guid:
            self.report({"ERROR"}, "Profile has no controller ID")
            return {"CANCELLED"}
        auto = dict(_auto_map())
        if auto.get(guid) == stem:
            del auto[guid]
            msg = "'%s' is no longer auto-loaded" % data.get("label", stem)
        else:
            auto[guid] = stem
            msg = "'%s' will auto-load for %s" % (
                data.get("label", stem), data.get("controller", "this controller"))
        try:
            with open(os.path.join(_profile_dir(), _AUTO_FILE), "w",
                      encoding="utf-8") as f:
                json.dump(auto, f, indent=2)
        except OSError as e:
            self.report({"ERROR"}, "Could not write: %s" % e)
            return {"CANCELLED"}
        _invalidate_profiles()
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_set(Operator):
    bl_idname = "joydriver.bank_set"
    bl_label = "Set Active Bank"
    bl_description = "Make this the active bank"

    bank: IntProperty(default=1, min=0, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _set_bank(_src(context.scene), self.bank)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_add(Operator):
    bl_idname = "joydriver.bank_switch_add"
    bl_label = "Add Bank Switch"
    bl_description = "Add a button that changes the active bank, then press it"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = _cfg(context.scene)
        sw = s.bank_switches.add()
        sw.target = _shown_bank(s)
        for other in s.bank_switches:
            other.learning = False
        sw.learning = True
        context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_remove(Operator):
    bl_idname = "joydriver.bank_switch_remove"
    bl_label = "Remove Bank Switch"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = _src(context.scene)
        s = sc.joydriver
        if 0 <= self.index < len(s.bank_switches):
            s.bank_switches.remove(self.index)
        # Indices shift after a removal: drop this scene's switch state.
        for table in (_rt["sw_last"], _rt["sw_prev"]):
            for k in [k for k in table if k[0] == sc.name]:
                del table[k]
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_learn(Operator):
    bl_idname = "joydriver.bank_switch_learn"
    bl_label = "Learn Button"
    bl_description = "Press a joystick button to assign it to this bank switch"

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.bank_switches):
            return {"CANCELLED"}
        sw = s.bank_switches[self.index]
        was = sw.learning
        for other in s.bank_switches:
            other.learning = False
        _clear_learning(s)
        sw.learning = not was
        if sw.learning:
            context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_action_add(Operator):
    bl_idname = "joydriver.action_add"
    bl_label = "Add Action"
    bl_description = "Add an action, then press the button or hat to use"
    bl_options = {"REGISTER", "UNDO"}

    kind: EnumProperty(items=_ACTION_KINDS, options={"HIDDEN", "SKIP_SAVE"})
    frames: IntProperty(default=10, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        a = s.actions.add()
        a.kind = self.kind
        a.frames = self.frames
        a.rec_enabled = self.kind == "KEY"
        for other in s.actions:
            other.learning = False
        a.learning = True
        context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_action_remove(Operator):
    bl_idname = "joydriver.action_remove"
    bl_label = "Remove Action"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = _src(context.scene)
        if 0 <= self.index < len(sc.joydriver.actions):
            sc.joydriver.actions.remove(self.index)
        for table in (_rt["act_last"], _rt["act_next"], _rt["act_press"]):
            for k in [k for k in table if k[0] == sc.name]:
                del table[k]
        _rec_stop()
        return {"FINISHED"}


class JOYDRIVER_OT_action_learn(Operator):
    bl_idname = "joydriver.action_learn"
    bl_label = "Learn Input"
    bl_description = "Press a joystick button or hat direction to assign it"

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.actions):
            return {"CANCELLED"}
        a = s.actions[self.index]
        was = a.learning
        for other in s.actions:
            other.learning = False
        _clear_learning(s)
        a.learning = not was
        if a.learning:
            context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_record_toggle(Operator):
    bl_idname = "joydriver.record_toggle"
    bl_label = "Record While Playing"
    bl_description = ("Arm or stop recording. While armed, changed values "
                      "are keyframed as the timeline plays")

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _rec_toggle(_src(context.scene), self.index)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_mute(Operator):
    bl_idname = "joydriver.bank_mute"
    bl_label = "Mute Bank"
    bl_description = "Mute or unmute the drivers of this bank"

    bank: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        _toggle_bank_mute(s, self.bank)
        return {"FINISHED"}


class JOYDRIVER_OT_return_origin(Operator):
    bl_idname = "joydriver.return_origin"
    bl_label = "Return to Origin"
    bl_description = ("Send this mapping's value back to its origin: zero "
                      "(kept inside Output Min / Max) for Speed mode, and "
                      "the starting zero of the count for Increment")

    side: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = _src(context.scene)
        s = sc.joydriver
        if not s.mappings:
            return {"CANCELLED"}
        m = s.mappings[min(s.active_index, len(s.mappings) - 1)]
        carrier = _carrier()
        if carrier is None or not _return_origin(sc, m, carrier, self.side):
            return {"CANCELLED"}
        _rt["force_dirty"] = True       # the next tick refreshes the viewports
        carrier.update_tag()
        _redraw_ui()
        return {"FINISHED"}


class JOYDRIVER_OT_key_driven(Operator):
    bl_idname = "joydriver.key_driven"
    bl_label = "Keyframe Driven Values Now"
    bl_description = ("Insert a keyframe at the current frame for every "
                      "property driven by BlendJoy")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        keyed, failed = _key_driven(_src(context.scene))
        self.report({"WARNING" if failed or not keyed else "INFO"},
                    _rt["act_msg"])
        return {"FINISHED"} if keyed else {"CANCELLED"}


class JOYDRIVER_OT_profile_open_folder(Operator):
    bl_idname = "joydriver.profile_open_folder"
    bl_label = "Open Profiles Folder"
    bl_description = "Open the folder that stores profile files"

    presets: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        bpy.ops.wm.path_open(
            filepath=_store_root(self.presets, create=self.presets))
        return {"FINISHED"}


def _context_menu(self, context):
    if _target_from_context(context) is None:
        return
    layout = self.layout
    layout.separator()
    s = _cfg(context.scene)
    if _src(context.scene).linked:      # linked: its mappings only, no new
        for m_ in list(s.mappings)[:16]:
            op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                                 text="Drive with Joystick: %s" % m_.name,
                                 icon="DRIVER")
            op.use_new = False
            op.mapping = m_.name
        return
    op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                         text="Drive with New Joystick Input", icon="DRIVER")
    op.use_new = True
    copied = _rt.get("copied_driver", "")
    if copied and s.mappings.get(copied) is not None:
        op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                             text="Paste Joystick Driver: %s" % copied,
                             icon="PASTEDOWN")
        op.use_new = False
        op.mapping = copied
    if s.mappings:
        active = s.mappings[min(s.active_index, len(s.mappings) - 1)]
        op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                             text="Drive with Joystick: %s" % active.name,
                             icon="DRIVER")
        op.use_new = False
