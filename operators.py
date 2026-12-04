# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: operators."""

import json
import os
import threading

import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    IntProperty,
    StringProperty,
)
from bpy.types import Operator

from .common import _carrier, _clear_learning, _driver_path, _rt, _redraw_ui
from .devices import (
    _init,
    _install_poll,
    _install_worker,
    _modules_dir,
    _rescan,
)
from .banks import _set_bank
from .keying import _key_driven, _rec_stop, _rec_toggle
from .profiles import (
    _ACTION_FIELDS,
    _AUTO_FILE,
    _PROFILE_FIELDS,
    _apply_profile,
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
        _rescan()
        self.report({"INFO"}, "%d device(s) found" % len(_rt["joys"]))
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_add(Operator):
    bl_idname = "joydriver.mapping_add"
    bl_label = "Add Mapping"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        _new_mapping(context.scene.joydriver)
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_remove(Operator):
    bl_idname = "joydriver.mapping_remove"
    bl_label = "Remove Mapping"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return len(context.scene.joydriver.mappings) > 0

    def execute(self, context):
        s = context.scene.joydriver
        s.mappings.remove(s.active_index)
        s.active_index = max(0, min(s.active_index, len(s.mappings) - 1))
        return {"FINISHED"}


class JOYDRIVER_OT_mapping_move(Operator):
    bl_idname = "joydriver.mapping_move"
    bl_label = "Move Mapping"
    bl_options = {"REGISTER", "UNDO"}

    direction: EnumProperty(
        items=[("UP", "Up", ""), ("DOWN", "Down", "")],
        options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, properties):
        return ("Move the selected mapping up in the list"
                if properties.direction == "UP"
                else "Move the selected mapping down in the list")

    @classmethod
    def poll(cls, context):
        return len(context.scene.joydriver.mappings) > 1

    def execute(self, context):
        s = context.scene.joydriver
        i = s.active_index
        j = i - 1 if self.direction == "UP" else i + 1
        if not (0 <= i < len(s.mappings) and 0 <= j < len(s.mappings)):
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
        description="A or B: assign that half of a Multi-Source mapping")

    @classmethod
    def poll(cls, context):
        return len(context.scene.joydriver.mappings) > 0

    def execute(self, context):
        s = context.scene.joydriver
        m = s.mappings[s.active_index]
        if self.second:
            was2 = m.learning2
            _clear_learning(s)
            m.learning2 = not was2
            if m.learning2:
                s.enabled = True
            return {"FINISHED"}
        target = {"A": m.sub_a, "B": m.sub_b}.get(self.side, m)
        was = target.learning
        if not was and target.source == "WAVE" and \
                target.wave_gate == "ALWAYS":
            # A wave needs a button to learn: make it a button-gated wave.
            target.wave_gate = "HOLD"
            self.report({"INFO"}, "Run set to While Button Held")
        _clear_learning(s)
        target.learning = not was
        if target.learning:
            s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_copy_path(Operator):
    bl_idname = "joydriver.copy_path"
    bl_label = "Copy Driver Path"
    bl_description = ('Copy the data path for a manual driver '
                      '(Prop: ID type Text, name "BlendJoy")')

    def execute(self, context):
        s = context.scene.joydriver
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

    @classmethod
    def poll(cls, context):
        return _target_from_context(context) is not None

    def execute(self, context):
        tgt = _target_from_context(context)
        if tgt is None:
            return {"CANCELLED"}
        idb, path, prop = tgt
        index = _hovered_index(prop)   # must run while the button is active
        sc = context.scene
        s = sc.joydriver
        if self.use_new or not s.mappings:
            m = _new_mapping(s, prop.name or prop.identifier)
        else:
            m = s.mappings[s.active_index]
        try:
            n = _add_driver(idb, path, prop, sc, m.name, index)
        except Exception as e:  # noqa: BLE001
            self.report({"ERROR"}, "Could not add driver: %s" % e)
            return {"CANCELLED"}
        s.enabled = True
        if self.use_new:
            m.learning = True
            _clear_learning(s)
            m.learning = True
        where = ("component %d" % index if index >= 0
                 else "%d channel%s" % (n, "" if n == 1 else "s"))
        self.report({"INFO"}, "Driver added (%s) <- '%s'%s" % (
            where, m.name,
            " - move a control to assign it" if self.use_new else ""))
        return {"FINISHED"}


class JOYDRIVER_OT_profile_save(Operator):
    bl_idname = "joydriver.profile_save"
    bl_label = "Save Profile"
    bl_description = ("Save every mapping that uses the selected controller "
                      "to a profile file")

    def execute(self, context):
        s = context.scene.joydriver
        try:
            idx = int(s.profile_device)
        except ValueError:
            idx = -1
        if idx not in _rt["joys"]:
            self.report({"ERROR"}, "Select a connected controller first")
            return {"CANCELLED"}
        cname, guid = _joy_info(idx)
        label = s.profile_name.strip() or cname
        maps = [{**{f: getattr(m, f) for f in _PROFILE_FIELDS},
                 "device2": m.device2, "device2_same": m.device2 == m.device,
                 "sub_a": _sub_dict(m.sub_a, idx),
                 "sub_b": _sub_dict(m.sub_b, idx)}
                for m in s.mappings if _belongs_to(m, idx)]
        if not maps:
            self.report({"ERROR"}, "No mappings use device %d" % idx)
            return {"CANCELLED"}
        switches = [{"button": sw.button, "mode": sw.mode,
                     "target": sw.target}
                    for sw in s.bank_switches if sw.device == idx]
        acts = [{f: getattr(a, f) for f in _ACTION_FIELDS}
                for a in s.actions if a.device == idx]
        data = {"version": 1, "idx_base": 1, "label": label, "controller": cname,
                "guid": guid, "mappings": maps,
                "bank_switches": switches, "bank_count": s.bank_count,
                "actions": acts}
        stem = _safe_filename(label)
        try:
            with open(os.path.join(_profile_dir(), stem + ".json"), "w",
                      encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError as e:
            self.report({"ERROR"}, "Could not write profile: %s" % e)
            return {"CANCELLED"}
        _invalidate_profiles()
        try:
            s.profile_pick = stem
        except TypeError:
            pass
        self.report({"INFO"}, "Saved '%s' (%d mappings)" % (label, len(maps)))
        return {"FINISHED"}


class JOYDRIVER_OT_profile_load(Operator):
    bl_idname = "joydriver.profile_load"
    bl_label = "Load Profile"
    bl_description = ("Apply the profile to the selected controller. Mappings "
                      "with the same name are updated in place (drivers keep "
                      "working); missing ones are created")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.joydriver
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

        s.enabled = True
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
        return _pick_ok(context.scene.joydriver.profile_pick)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        s = context.scene.joydriver
        path = os.path.join(_profile_dir(), s.profile_pick + ".json")
        try:
            os.remove(path)
        except OSError as e:
            self.report({"ERROR"}, "Could not delete: %s" % e)
            return {"CANCELLED"}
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
        return _pick_ok(context.scene.joydriver.profile_pick)

    def execute(self, context):
        stem = context.scene.joydriver.profile_pick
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

    bank: IntProperty(default=1, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _set_bank(context.scene, self.bank)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_add(Operator):
    bl_idname = "joydriver.bank_switch_add"
    bl_label = "Add Bank Switch"
    bl_description = "Add a button that changes the active bank, then press it"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.joydriver
        sw = s.bank_switches.add()
        sw.target = min(max(1, s.bank_count), 2)
        for other in s.bank_switches:
            other.learning = False
        sw.learning = True
        s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_bank_switch_remove(Operator):
    bl_idname = "joydriver.bank_switch_remove"
    bl_label = "Remove Bank Switch"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = context.scene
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
        s = context.scene.joydriver
        if not 0 <= self.index < len(s.bank_switches):
            return {"CANCELLED"}
        sw = s.bank_switches[self.index]
        was = sw.learning
        for other in s.bank_switches:
            other.learning = False
        _clear_learning(s)
        sw.learning = not was
        if sw.learning:
            s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_action_add(Operator):
    bl_idname = "joydriver.action_add"
    bl_label = "Add Action"
    bl_description = "Add an action, then press the button or hat to use"
    bl_options = {"REGISTER", "UNDO"}

    kind: EnumProperty(items=_ACTION_KINDS, options={"HIDDEN", "SKIP_SAVE"})
    frames: IntProperty(default=10, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = context.scene.joydriver
        a = s.actions.add()
        a.kind = self.kind
        a.frames = self.frames
        a.rec_enabled = self.kind == "KEY"
        for other in s.actions:
            other.learning = False
        a.learning = True
        s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_action_remove(Operator):
    bl_idname = "joydriver.action_remove"
    bl_label = "Remove Action"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = context.scene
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
        s = context.scene.joydriver
        if not 0 <= self.index < len(s.actions):
            return {"CANCELLED"}
        a = s.actions[self.index]
        was = a.learning
        for other in s.actions:
            other.learning = False
        _clear_learning(s)
        a.learning = not was
        if a.learning:
            s.enabled = True
        return {"FINISHED"}


class JOYDRIVER_OT_record_toggle(Operator):
    bl_idname = "joydriver.record_toggle"
    bl_label = "Record While Playing"
    bl_description = ("Arm or stop recording. While armed, changed values "
                      "are keyframed as the timeline plays")

    index: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _rec_toggle(context.scene, self.index)
        return {"FINISHED"}


class JOYDRIVER_OT_bank_mute(Operator):
    bl_idname = "joydriver.bank_mute"
    bl_label = "Mute Bank"
    bl_description = "Mute or unmute the drivers of this bank"

    bank: IntProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        s = context.scene.joydriver
        s.muted_banks ^= 1 << (max(1, self.bank) - 1)
        return {"FINISHED"}


class JOYDRIVER_OT_return_origin(Operator):
    bl_idname = "joydriver.return_origin"
    bl_label = "Return to Origin"
    bl_description = ("Send this mapping's value back to its origin: zero "
                      "(kept inside Output Min / Max) for Speed mode, and "
                      "the starting zero of the count for Increment")

    side: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        sc = context.scene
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
        keyed, failed = _key_driven(context.scene)
        self.report({"WARNING" if failed or not keyed else "INFO"},
                    _rt["act_msg"])
        return {"FINISHED"} if keyed else {"CANCELLED"}


class JOYDRIVER_OT_profile_open_folder(Operator):
    bl_idname = "joydriver.profile_open_folder"
    bl_label = "Open Profiles Folder"
    bl_description = "Open the folder that stores profile files"

    def execute(self, context):
        bpy.ops.wm.path_open(filepath=_profile_dir())
        return {"FINISHED"}


def _context_menu(self, context):
    if _target_from_context(context) is None:
        return
    layout = self.layout
    layout.separator()
    op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                         text="Drive with New Joystick Input", icon="DRIVER")
    op.use_new = True
    s = context.scene.joydriver
    if s.mappings:
        active = s.mappings[min(s.active_index, len(s.mappings) - 1)]
        op = layout.operator(JOYDRIVER_OT_drive_property.bl_idname,
                             text="Drive with Joystick: %s" % active.name,
                             icon="DRIVER")
        op.use_new = False
