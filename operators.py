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
from .bankmask import all_on, inverted, none_on, toggled
from .common import (_linked_state, _carrier, _cfg, _coll_by_key, _copy_mapping_driver, _drive_allowed, _scope_key, _src_for_collection, _src_of, _clear_learning, _driver_path, _rt,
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
from .processing import _return_origin, _tr_chan, _TR_TAGS, _COL_ALL
from .props import _ACTION_KINDS, _TR_LABELS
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


_COLOR_SIDES = {"K1": "cc1", "K2": "cc2", "K3": "cc3", "KA": "cca"}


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
                    "nodes)")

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
                         "banks=%d, view nodes=%d" % (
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


def _unlinked(cls):
    """Class decorator: the operator is unavailable while the selected
    configuration is a linked (read-only) one."""
    old = cls.__dict__.get("poll")
    old = old.__func__ if old is not None else None

    def poll(klass, context):
        try:
            if _src(context.scene).linked:
                return False
        except Exception:  # noqa: BLE001
            pass
        return True if old is None else old(klass, context)
    cls.poll = classmethod(poll)
    return cls


@_unlinked
class JOYDRIVER_OT_mapping_add(Operator):
    bl_idname = "joydriver.mapping_add"
    bl_label = "Add Driver Mapping"
    bl_description = "Add a new driver mapping"
    bl_options = {"REGISTER", "UNDO"}

    kind: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        spec = None
        if self.kind:
            from .visual import _ADD_KINDS
            spec = _ADD_KINDS.get(self.kind)
        if spec is None:
            _new_mapping(s)
            return {"FINISHED"}
        label, source, extra = spec
        if source in ("LOGIC", "COMPARE", "MATH"):
            from .nodes import auto_base
            label = auto_base(source, extra.get("nd_op", ""))
        name, n = label, 1
        while s.mappings.get(name) is not None:
            n += 1
            name = "%s %d" % (label, n)
        m = _new_mapping(s, name)
        from .common import _set_any
        _set_any(m, "source", source)
        for k, v in extra.items():
            setattr(m, k, v)
        if source in ("LOGIC", "COMPARE", "MATH"):
            m.nd_auto = label
            if source == "LOGIC" and m.nd_op == "NOT":
                m.nd_count = 1
        return {"FINISHED"}


@_unlinked
class JOYDRIVER_OT_mapping_duplicate(Operator):
    bl_idname = "joydriver.mapping_duplicate"
    bl_label = "Duplicate Driver Mapping"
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
    bl_description = ("Copy this bank, with its name, color and all its "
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


def _picked_bank(s):
    try:
        return int(s.bank_export_pick)
    except ValueError:
        return -1


@_unlinked
class JOYDRIVER_OT_bank_export(Operator):
    bl_idname = "joydriver.bank_export"
    bl_label = "Export Bank"
    bl_description = ("Save the chosen bank to a file in the banks folder: "
                      "its driver, command and viewport mappings, virtual "
                      "controllers and view tabs. Things that work in every "
                      "bank are not part of it")

    @classmethod
    def poll(cls, context):
        return _picked_bank(_cfg(context.scene)) >= 0

    def execute(self, context):
        from . import bankio
        s = _cfg(context.scene)
        b = _picked_bank(s)
        if b < 0:
            return {"CANCELLED"}
        zero = s.bank_export_zero and b != 0
        n = bankio.count_bank(s, b, zero)
        if n == 0:
            self.report({"WARNING"}, "Bank %d holds nothing to export" % b)
            return {"CANCELLED"}
        label = s.bank_export_name.strip()
        data = bankio.build_bank(s, b, label, zero)
        try:
            path, missing = bankio.write_bank(data, data["label"])
        except OSError as e:
            self.report({"ERROR"}, "Could not save: %s" % e)
            return {"CANCELLED"}
        msg = "Exported bank %d (%d item(s)) to %s" % (b, n, path)
        if missing:
            msg += "; %d picture(s) not found" % missing
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_browse(Operator):
    bl_idname = "joydriver.bank_browse"
    bl_label = "Choose Bank File"
    bl_description = "Pick a bank file to import"

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def invoke(self, context, event):
        from . import bankio
        cur = _cfg(context.scene).bank_import_file
        self.filepath = (bpy.path.abspath(cur) if cur
                         else bankio.banks_folder() + os.sep)
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        _cfg(context.scene).bank_import_file = self.filepath
        return {"FINISHED"}


@_unlinked
class JOYDRIVER_OT_bank_import(Operator):
    bl_idname = "joydriver.bank_import"
    bl_label = "Import Bank"
    bl_description = ("Put the bank in the chosen file into the chosen bank "
                      "slot. Mappings get a new name when theirs is taken")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return bool(_cfg(context.scene).bank_import_file.strip())

    def invoke(self, context, event):
        s = _cfg(context.scene)
        slot = s.bank_import_slot
        if slot != "NEW" and s.bank_import_replace:
            return context.window_manager.invoke_confirm(
                self, event, title="Replace bank %s?" % slot,
                message="Everything the slot holds is removed first.",
                confirm_text="Replace")
        return self.execute(context)

    def execute(self, context):
        from . import bankio
        s = _cfg(context.scene)
        path = bpy.path.abspath(s.bank_import_file.strip())
        try:
            data = bankio.read_bank(path)
        except (OSError, ValueError) as e:
            self.report({"ERROR"}, "Could not read the bank: %s" % e)
            return {"CANCELLED"}
        if s.bank_import_slot == "NEW":
            if s.bank_count >= 128:
                self.report({"WARNING"}, "All 128 banks are in use")
                return {"CANCELLED"}
            slot, replace = s.bank_count + 1, False
        else:
            try:
                slot = int(s.bank_import_slot)
            except ValueError:
                return {"CANCELLED"}
            replace = s.bank_import_replace
        try:
            c = bankio.import_bank(s, data, slot, os.path.dirname(path),
                                   replace)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Import failed: %s" % e)
            return {"CANCELLED"}
        msg = ("Bank %d: %d mapping(s), %d command(s), %d viewport "
               "mapping(s), %d tab(s)" % (slot, c["mappings"], c["actions"],
                                          c["viewmaps"], c["tabs"]))
        if c["skipped"]:
            msg += "; %d left out (Python commands, or no tab to put them on)" \
                % c["skipped"]
        self.report({"INFO"}, msg)
        return {"FINISHED"}


@_unlinked
class JOYDRIVER_OT_mapping_remove(Operator):
    bl_idname = "joydriver.mapping_remove"
    bl_label = "Remove Driver Mapping"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return len(_cfg(context.scene).mappings) > 0

    def execute(self, context):
        s = _cfg(context.scene)
        s.mappings.remove(s.active_index)
        s.active_index = max(0, min(s.active_index, len(s.mappings) - 1))
        return {"FINISHED"}


@_unlinked
class JOYDRIVER_OT_mapping_move(Operator):
    bl_idname = "joydriver.mapping_move"
    bl_label = "Move Driver Mapping"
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
        if getattr(m, "virtual", False):
            self.report({"INFO"}, "'%s' is virtual: it has no physical input "
                        "to learn" % m.name)
            return {"CANCELLED"}
        if m.source == "BUTTON_SET":
            self.report({"INFO"}, "Use the Learn buttons beside each button "
                        "of the set")
            return {"CANCELLED"}
        if self.second:
            was2 = m.learning2
            _clear_learning(s)
            m.learning2 = not was2
            if m.learning2:
                context.scene.joydriver.enabled = True
            return {"FINISHED"}
        if ((m.source == "TRANSFORM" and self.side in _TR_TAGS)
                or (m.source in ("NUMBER", "LIST", "RANDOM") and self.side == "CTL")
                or (m.source == "COLOR" and self.side in _COLOR_SIDES)):
            ch = (m.ctl if self.side == "CTL" else
                  getattr(m, _COLOR_SIDES[self.side])
                  if m.source == "COLOR" else _tr_chan(m, self.side))
            if getattr(ch, "virtual", False):
                self.report({"INFO"}, "That channel is virtual: turn off "
                            "Virtual to give it a controller input")
                return {"CANCELLED"}
            was = ch.learning or ch.learning2
            _clear_learning(s)
            ch.learning = not was
            if ch.learning:
                context.scene.joydriver.enabled = True
                if ch.source in ("BUTTON_PAIR", "ENCODER"):
                    _rt["pair_one"].discard((_src(context.scene).name,
                                             m.name + "#" + self.side))
            return {"FINISHED"}
        target = {"A": m.sub_a, "B": m.sub_b}.get(self.side, m)
        pkey = (_src(context.scene).name, getattr(m, "name", ""))
        if self.side == "P":
            _rt["pair_one"].add(pkey)
        else:
            _rt["pair_one"].discard(pkey)
        was = target.learning
        if not was and target.source == "ANIM" and \
                target.anim_gate == "ALWAYS":
            target.anim_gate = "HOLD"
            self.report({"INFO"}, "Run set to While Button Held")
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


class JOYDRIVER_OT_set_learn(Operator):
    bl_idname = "joydriver.set_learn"
    bl_label = "Learn Button"
    bl_description = "Press a joystick button to assign it to this button " \
                     "of the set"

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return len(_cfg(context.scene).mappings) > 0

    def execute(self, context):
        s = _cfg(context.scene)
        m = s.mappings[s.active_index]
        if m.source != "BUTTON_SET" or getattr(m, "virtual", False):
            return {"CANCELLED"}
        was = m.learning and m.set_learn == self.index + 1
        _clear_learning(s)
        if not was:
            m.set_learn = self.index + 1
            m.learning = True
            context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_copy_path(Operator):
    bl_idname = "joydriver.copy_path"
    bl_label = "Copy Driver Path"
    bl_description = ('Copy the data path for a manual driver '
                      '(Prop: ID type Text, name "BlendJoy")')

    channel: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not s.mappings:
            return {"CANCELLED"}
        m = s.mappings[s.active_index]
        name = m.name + ("#" + self.channel if self.channel else "")
        context.window_manager.clipboard = _driver_path(name)
        self.report({"INFO"}, "Copied: " + _driver_path(name))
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
        base = self.mapping.split("#")[0] if self.mapping else ""
        named = s.mappings.get(base) if base else None
        if named is not None and "#" in self.mapping and not (
                (named.source == "TRANSFORM"
                 and self.mapping.split("#")[1] in _TR_TAGS)
                or (named.source == "COLOR"
                    and self.mapping.split("#")[1] in _COL_ALL)):
            named = None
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
            n = _add_driver(idb, path, prop, sc,
                            self.mapping if named is not None else m.name,
                            index)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Could not add driver: %s" % e)
            return {"CANCELLED"}
        context.scene.joydriver.enabled = True
        if self.use_new and not sc.linked:
            m.learning = True
            _clear_learning(s)
            m.learning = True
        dname = self.mapping if named is not None else m.name
        where = ("component %d" % index if index >= 0
                 else "%d channel%s" % (n, "" if n == 1 else "s"))
        self.report({"INFO"}, "Driver added (%s) <- '%s'%s" % (
            where, dname,
            " - move a control to assign it"
            if self.use_new and not sc.linked else ""))
        return {"FINISHED"}


class JOYDRIVER_OT_copy_mapping_driver(Operator):
    bl_idname = "joydriver.copy_mapping_driver"
    bl_label = "Copy as New Driver"
    bl_description = ("Copy this mapping as a driver. Then right-click any "
                      "property and choose 'Paste Joystick Driver: <name>'")

    mapping: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})
    owner: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        coll = _coll_by_key(self.owner) if self.owner else None
        src = (_src_for_collection(context.scene, coll) if coll is not None
               else _src_of(context.scene))
        msg = _copy_mapping_driver(context, src, self.mapping)
        if msg is None:
            self.report({"WARNING"}, "'%s' is not a mapping any more"
                        % self.mapping)
            return {"CANCELLED"}
        self.report({"INFO"}, msg)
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


def _act_data(scene):
    """Where the selected row of the actions list is kept: the settings, or
    the scene's record for a linked collection."""
    src = _src(scene)
    if src.linked:
        return _linked_state(scene, src.coll) or src.raw
    return src.raw


def _action_state_reset(name):
    """Forget what the actions remember by position (held buttons, scrub
    baselines, recording) after the list changed."""
    for table in (_rt["act_last"], _rt["act_next"], _rt["act_press"],
                  _rt["scrub"]):
        for k in [k for k in table if k[0] == name]:
            del table[k]
    _rec_stop()


class JOYDRIVER_OT_action_add(Operator):
    bl_idname = "joydriver.action_add"
    bl_label = "Add Command"
    bl_description = "Add a command, then press the button or hat to use"
    bl_options = {"REGISTER", "UNDO"}

    kind: EnumProperty(items=_ACTION_KINDS, options={"HIDDEN", "SKIP_SAVE"})
    frames: IntProperty(default=10, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        a = s.actions.add()
        _act_data(context.scene).active_action = len(s.actions) - 1
        a.kind = self.kind
        a.frames = self.frames
        a.rec_enabled = self.kind == "KEY"
        for other in s.actions:
            other.learning = other.learning2 = False
        a.learning = self.kind != "SCRUB"      # a scrub reads a mapping
        context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_action_remove(Operator):
    bl_idname = "joydriver.action_remove"
    bl_label = "Remove Command"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = _src(context.scene)
        if 0 <= self.index < len(sc.joydriver.actions):
            sc.joydriver.actions.remove(self.index)
        ad = _act_data(context.scene)
        ad.active_action = max(0, min(ad.active_action,
                                      len(sc.joydriver.actions) - 1))
        _action_state_reset(sc.name)
        return {"FINISHED"}


def _copy_action(src, dst):
    """Copy every setting of action `src` onto `dst`."""
    for prop in src.bl_rna.properties:
        pid = prop.identifier
        if pid == "rna_type" or prop.is_readonly and pid != "jump_frames":
            continue
        if pid == "jump_frames":
            dst.jump_frames.clear()
            for e in src.jump_frames:
                n = dst.jump_frames.add()
                n.name, n.frame = e.name, e.frame
        elif pid in ("learning", "learning2"):
            continue
        else:
            setattr(dst, pid, getattr(src, pid))


class JOYDRIVER_OT_action_duplicate(Operator):
    bl_idname = "joydriver.action_duplicate"
    bl_label = "Duplicate Command"
    bl_description = "Copy the selected command (it still needs its own input)"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = _cfg(context.scene)
        ad = _act_data(context.scene)
        if not 0 <= ad.active_action < len(s.actions):
            return {"CANCELLED"}
        a = s.actions.add()
        _copy_action(s.actions[ad.active_action], a)
        a.learning = False
        ad.active_action = len(s.actions) - 1
        return {"FINISHED"}


class JOYDRIVER_OT_action_move(Operator):
    bl_idname = "joydriver.action_move"
    bl_label = "Move Command"
    bl_options = {"REGISTER", "UNDO"}

    direction: EnumProperty(
        items=[("TOP", "Top", ""), ("UP", "Up", ""), ("DOWN", "Down", ""),
               ("BOTTOM", "Bottom", "")],
        options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, properties):
        return "Move the selected command %s" % properties.direction.lower()

    def execute(self, context):
        s = _cfg(context.scene)
        ad = _act_data(context.scene)
        i, n = ad.active_action, len(s.actions)
        if not 0 <= i < n:
            return {"CANCELLED"}
        j = {"TOP": 0, "UP": max(0, i - 1), "DOWN": min(n - 1, i + 1),
             "BOTTOM": n - 1}[self.direction]
        if j != i:
            s.actions.move(i, j)
            ad.active_action = j
            _action_state_reset(_src(context.scene).name)
        return {"FINISHED"}


class JOYDRIVER_OT_action_banks(Operator):
    bl_idname = "joydriver.action_banks"
    bl_label = "Banks of Command"
    bl_description = "Switch the command on or off in every bank at once"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    mode: EnumProperty(
        items=[("ALL", "All", "Active in every bank"),
               ("NONE", "None", "Active in no bank"),
               ("INVERT", "Invert", "Swap the banks it is active in")],
        options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.actions):
            return {"CANCELLED"}
        a = s.actions[self.index]
        a.banks_off = (all_on() if self.mode == "ALL"
                       else none_on() if self.mode == "NONE"
                       else inverted(a.banks_off))
        return {"FINISHED"}


class JOYDRIVER_OT_action_bank_toggle(Operator):
    bl_idname = "joydriver.action_bank_toggle"
    bl_label = "Bank of Command"
    bl_description = "Switch the command on or off in this bank"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    bank: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.actions):
            return {"CANCELLED"}
        a = s.actions[self.index]
        a.banks_off = toggled(a.banks_off, self.bank)
        return {"FINISHED"}


class JOYDRIVER_OT_python_allow(Operator):
    bl_idname = "joydriver.python_allow"
    bl_label = "Allow Python Commands"
    bl_description = ("Let Python command mappings run in this Blender "
                      "session. They run code stored in the file: allow it "
                      "only for files you trust. It is never saved, and is "
                      "off again whenever a file is opened")

    allow: BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _rt["py_ok"] = self.allow
        _redraw_ui()
        return {"FINISHED"}


class JOYDRIVER_OT_jump_add(Operator):
    bl_idname = "joydriver.jump_add"
    bl_label = "Add Current Frame"
    bl_description = "Add the current frame (timecode) to this list"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.actions):
            return {"CANCELLED"}
        a = s.actions[self.index]
        e = a.jump_frames.add()
        e.frame = context.scene.frame_current
        a.jump_row = len(a.jump_frames) - 1
        return {"FINISHED"}


class JOYDRIVER_OT_jump_remove(Operator):
    bl_idname = "joydriver.jump_remove"
    bl_label = "Remove Frame"
    bl_description = "Remove the selected frame from this list"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.actions):
            return {"CANCELLED"}
        a = s.actions[self.index]
        if 0 <= a.jump_row < len(a.jump_frames):
            a.jump_frames.remove(a.jump_row)
            a.jump_row = max(0, min(a.jump_row, len(a.jump_frames) - 1))
        return {"FINISHED"}


class JOYDRIVER_OT_action_select(Operator):
    bl_idname = "joydriver.action_select"
    bl_label = "Open Command"
    bl_description = "Show this command's settings"

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _act_data(context.scene).active_action = self.index
        _redraw_ui()
        return {"FINISHED"}


class JOYDRIVER_OT_action_learn(Operator):
    bl_idname = "joydriver.action_learn"
    bl_label = "Learn Input"
    bl_description = ("Press a joystick button or hat direction to assign it "
                      "(a Button Pair asks for the second button next)")

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    second: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.actions):
            return {"CANCELLED"}
        a = s.actions[self.index]
        was = a.learning2 if self.second else a.learning
        for other in s.actions:
            other.learning = other.learning2 = False
        _clear_learning(s)
        if self.second:
            a.learning2 = not was
        else:
            a.learning = not was
        if a.learning or a.learning2:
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
    bp = getattr(context, "button_pointer", None)
    if bp is not None and getattr(bp.rna_type, "identifier", "") == \
            "JOYDRIVER_Mapping":        # right-click on a row of the list
        owner = bp.id_data
        self.layout.separator()
        op = self.layout.operator(JOYDRIVER_OT_copy_mapping_driver.bl_idname,
                                  text="Copy as New Joystick Driver: %s"
                                  % bp.name, icon="DRIVER")
        op.mapping = bp.name
        op.owner = owner.name_full if \
            owner.rna_type.identifier == "Collection" else ""
        if bp.source == "TRANSFORM":
            for tag in _TR_TAGS:
                op = self.layout.operator(
                    JOYDRIVER_OT_copy_mapping_driver.bl_idname,
                    text="Copy as New Joystick Driver: %s (%s)" % (
                        _TR_LABELS[tag], bp.name), icon="DRIVER")
                op.mapping = "%s#%s" % (bp.name, tag)
                op.owner = owner.name_full if \
                    owner.rna_type.identifier == "Collection" else ""
        if bp.source == "COLOR":
            from . import colors, colorview
            colorview.menu_items(self.layout, bp.name)
            for tag in colors.TAGS[bp.col_model] + (
                    ("A",) if bp.col_use_alpha else ()):
                op = self.layout.operator(
                    JOYDRIVER_OT_copy_mapping_driver.bl_idname,
                    text="Copy as New Joystick Driver: %s (%s)" % (
                        colors.NAMES[tag], bp.name), icon="DRIVER")
                op.mapping = "%s#%s" % (bp.name, tag)
                op.owner = owner.name_full if \
                    owner.rna_type.identifier == "Collection" else ""
        return
    prop_ = getattr(context, "button_prop", None)
    if bp is not None and prop_ is not None and \
            prop_.identifier == "active_index" and \
            getattr(bp.rna_type, "identifier", "") in (
                "JOYDRIVER_Settings", "JOYDRIVER_LinkedState"):
        # the row itself (not its name): Blender offers to copy the list's
        # selection property as a driver; offer the selected mapping instead
        owner = bp.id_data
        if bp.rna_type.identifier == "JOYDRIVER_LinkedState":
            coll = _coll_by_key(bp.name)
            cfg = coll.joydriver if coll is not None else None
            okey = bp.name
        else:
            cfg = bp
            okey = owner.name_full if \
                owner.rna_type.identifier == "Collection" else ""
        if cfg is not None and len(cfg.mappings):
            m_ = cfg.mappings[min(bp.active_index, len(cfg.mappings) - 1)]
            self.layout.separator()
            op = self.layout.operator(
                JOYDRIVER_OT_copy_mapping_driver.bl_idname,
                text="Copy as New Joystick Driver: %s" % m_.name,
                icon="DRIVER")
            op.mapping = m_.name
            op.owner = okey
        return
    if _target_from_context(context) is None:
        return
    layout = self.layout
    layout.separator()
    s = _cfg(context.scene)
    if _src(context.scene).linked:      # linked: its mappings only, no new
        copied = _rt.get("copied_driver", "")
        if copied and s.mappings.get(copied.split("#")[0]) is not None:
            op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                                 text="Paste Joystick Driver: %s" % copied,
                                 icon="PASTEDOWN")
            op.use_new = False
            op.mapping = copied
        act = _src(context.scene).joydriver.active_index
        order = sorted(range(len(s.mappings)), key=lambda i: i != act)
        for i_ in order[:16]:
            m_ = s.mappings[i_]
            op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                                 text="Drive with Joystick: %s%s" % (
                                     m_.name, "  (selected)" if i_ == act
                                     else ""),
                                 icon="DRIVER")
            op.use_new = False
            op.mapping = m_.name
        return
    op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                         text="Drive with New Joystick Input", icon="DRIVER")
    op.use_new = True
    copied = _rt.get("copied_driver", "")
    if copied and s.mappings.get(copied.split("#")[0]) is not None:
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


# --- Viewport Mappings -----------------------------------------------------

def _vm_data(scene):
    return _act_data(scene)


def _vm_reset():
    _rt["vm"].clear()
    _rt["vm_abs"].clear()


class JOYDRIVER_OT_viewmap_add(Operator):
    bl_idname = "joydriver.viewmap_add"
    bl_label = "Add Viewport Mapping"
    bl_description = "Add a viewport mapping, then move the input to use"
    bl_options = {"REGISTER", "UNDO"}

    transform: EnumProperty(
        items=[("ORBIT", "Orbit", ""), ("PAN", "Pan", ""),
               ("ZOOM", "Zoom", ""), ("OBJECT", "Object", "")],
        options={"HIDDEN", "SKIP_SAVE"})
    axis: EnumProperty(
        items=[("X", "X", ""), ("Y", "Y", ""), ("Z", "Z", "")],
        default="Z", options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        from .viewmaps import defaults_for
        s = _cfg(context.scene)
        v = s.viewmaps.add()
        _vm_data(context.scene).active_viewmap = len(s.viewmaps) - 1
        v.transform, v.axis = self.transform or "ORBIT", self.axis
        defaults_for(v)
        if v.transform == "OBJECT":
            v.obj_chan[0] = True            # Location X, to start with
        for other in s.viewmaps:
            other.learning = other.learning2 = other.hold_learning = False
        v.learning = True
        context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_viewmap_remove(Operator):
    bl_idname = "joydriver.viewmap_remove"
    bl_label = "Remove Viewport Mapping"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if 0 <= self.index < len(s.viewmaps):
            s.viewmaps.remove(self.index)
        ad = _vm_data(context.scene)
        ad.active_viewmap = max(0, min(ad.active_viewmap,
                                       len(s.viewmaps) - 1))
        _vm_reset()
        return {"FINISHED"}


class JOYDRIVER_OT_viewmap_duplicate(Operator):
    bl_idname = "joydriver.viewmap_duplicate"
    bl_label = "Duplicate Viewport Mapping"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = _cfg(context.scene)
        ad = _vm_data(context.scene)
        i = ad.active_viewmap
        if not 0 <= i < len(s.viewmaps):
            return {"CANCELLED"}
        src = s.viewmaps[i]
        dst = s.viewmaps.add()
        for prop in src.bl_rna.properties:
            pid = prop.identifier
            if pid != "rna_type" and not prop.is_readonly:
                setattr(dst, pid, getattr(src, pid))
        dst.learning = dst.learning2 = False
        s.viewmaps.move(len(s.viewmaps) - 1, i + 1)
        ad.active_viewmap = i + 1
        _vm_reset()
        return {"FINISHED"}


class JOYDRIVER_OT_viewmap_move(Operator):
    bl_idname = "joydriver.viewmap_move"
    bl_label = "Move Viewport Mapping"
    bl_options = {"REGISTER", "UNDO"}

    direction: EnumProperty(
        items=[("TOP", "Top", ""), ("UP", "Up", ""), ("DOWN", "Down", ""),
               ("BOTTOM", "Bottom", "")],
        options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        ad = _vm_data(context.scene)
        i, n = ad.active_viewmap, len(s.viewmaps)
        if not 0 <= i < n:
            return {"CANCELLED"}
        j = {"TOP": 0, "UP": max(0, i - 1), "DOWN": min(n - 1, i + 1),
             "BOTTOM": n - 1}[self.direction]
        if j != i:
            s.viewmaps.move(i, j)
            ad.active_viewmap = j
            _vm_reset()
        return {"FINISHED"}


class JOYDRIVER_OT_viewmap_learn(Operator):
    bl_idname = "joydriver.viewmap_learn"
    bl_label = "Learn Input"
    bl_description = ("Move an axis or hat, or press a button, to assign it "
                      "(a button asks for the second one next)")

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    side: EnumProperty(
        items=[("1", "First", ""), ("2", "Second", ""), ("HOLD", "Hold", "")],
        default="1", options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.viewmaps):
            return {"CANCELLED"}
        v = s.viewmaps[self.index]
        was = (v.hold_learning if self.side == "HOLD" else v.learning
               if self.side == "1" else v.learning2)
        _clear_learning(s)
        for o in s.viewmaps:
            o.learning = o.learning2 = o.hold_learning = False
        if self.side == "HOLD":
            v.hold_learning = not was
        elif self.side == "1":
            v.learning = not was
        else:
            v.learning2 = not was
        if v.learning or v.learning2 or v.hold_learning:
            context.scene.joydriver.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_viewmap_banks(Operator):
    bl_idname = "joydriver.viewmap_banks"
    bl_label = "Banks of Viewport Mapping"
    bl_description = "Switch the mapping on or off in every bank at once"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    mode: EnumProperty(
        items=[("ALL", "All", ""), ("NONE", "None", ""),
               ("INVERT", "Invert", "")],
        options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.viewmaps):
            return {"CANCELLED"}
        v = s.viewmaps[self.index]
        v.banks_off = (all_on() if self.mode == "ALL"
                       else none_on() if self.mode == "NONE"
                       else inverted(v.banks_off))
        return {"FINISHED"}


class JOYDRIVER_OT_viewmap_bank_toggle(Operator):
    bl_idname = "joydriver.viewmap_bank_toggle"
    bl_label = "Bank of Viewport Mapping"
    bl_description = "Switch the mapping on or off in this bank"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})
    bank: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = _cfg(context.scene)
        if not 0 <= self.index < len(s.viewmaps):
            return {"CANCELLED"}
        v = s.viewmaps[self.index]
        v.banks_off = toggled(v.banks_off, self.bank)
        return {"FINISHED"}
