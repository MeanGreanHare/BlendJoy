# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy
Maps joystick, gamepad, wheel and throttle axes, buttons and hats (read
through SDL2 / pygame-ce) to values that Blender drivers can read.

Each mapping publishes its output as a custom property on a small Text
datablock named "BlendJoy". Drivers are plain Single-Property drivers
pointing at it, so no Python scripting or auto-run is needed.

Modules, lowest layer first:
    common      shared runtime state, constants, carrier helpers
    icons       custom list icons (PNG, and SVG via a converter)
    visimages   pictures for the controller view (PNG, JPG, SVG)
    linuxinput  Wii Remote parts read directly through Linux evdev
    midiinput   MIDI input ports presented as devices
    drivers     driver creation helpers
    profiles    controller profiles (JSON files)
    devices     pygame / SDL device handling and input learning
    processing  dead zone, curves, ramps, wave generator
    banks       bank switching
    keying      keyframe actions, record-while-playing, frame jumps
    nicknames   device nicknames and naming mappings after their input
    migrations  one-time migrations of older files
    props       property groups and their update callbacks
    tick        the polling timer
    operators   operators
    ui          panels and lists
    visual      the controller view (an editor type of its own)
"""

import importlib
import sys

# Blender keeps submodules cached when an extension is disabled and enabled
# again, so reload them (lowest layer first) to pick up code changes.
_SUBMODULES = ("common", "nodes", "frames", "external", "icons", "visimages", "linuxinput", "midiinput", "drivers", "profiles", "nicknames", "devices",
               "processing",
               "banks", "bankio", "keying", "migrations", "props", "colors", "zoomview", "widgets", "colorview", "visual", "tick",
               "operators", "ui")
for _name in _SUBMODULES:
    _mod = sys.modules.get("%s.%s" % (__name__, _name))
    if _mod is not None:
        importlib.reload(_mod)
del _name, _mod

import bpy
from bpy.props import PointerProperty

from . import api as _api

from .common import _rt
from .devices import _shutdown
from .icons import register_icons, unregister_icons
from .props import (
    JOYDRIVER_JumpFrame,
    JOYDRIVER_Action,
    JOYDRIVER_ViewMap,
    JOYDRIVER_ConfigItem,
    JOYDRIVER_LinkedState,
    JOYDRIVER_Bank,
    JOYDRIVER_BankSwitch,
    JOYDRIVER_DeviceSlot,
    JOYDRIVER_Mapping,
    JOYDRIVER_Nick,
    JOYDRIVER_SetButton,
    JOYDRIVER_Settings,
    JOYDRIVER_ListItem,
    JOYDRIVER_NodeIn,
    JOYDRIVER_SubInput,
    JOYDRIVER_TChan,
    JOYDRIVER_VCell,
    JOYDRIVER_VElem,
    JOYDRIVER_VLayer,
    JOYDRIVER_VPoint,
    JOYDRIVER_VInput,
    JOYDRIVER_VSeg,
    JOYDRIVER_VTab,
)
from .tick import _draw_handles, _tick, _vp_draw_cb
from .operators import (
    JOYDRIVER_OT_action_add,
    JOYDRIVER_OT_action_learn,
    JOYDRIVER_OT_viewmap_add,
    JOYDRIVER_OT_viewmap_remove,
    JOYDRIVER_OT_viewmap_duplicate,
    JOYDRIVER_OT_viewmap_move,
    JOYDRIVER_OT_viewmap_learn,
    JOYDRIVER_OT_viewmap_banks,
    JOYDRIVER_OT_viewmap_bank_toggle,
    JOYDRIVER_OT_action_select,
    JOYDRIVER_OT_action_duplicate,
    JOYDRIVER_OT_action_move,
    JOYDRIVER_OT_action_banks,
    JOYDRIVER_OT_python_allow,
    JOYDRIVER_OT_action_bank_toggle,
    JOYDRIVER_OT_jump_add,
    JOYDRIVER_OT_jump_remove,
    JOYDRIVER_OT_set_learn,
    JOYDRIVER_OT_action_remove,
    JOYDRIVER_OT_bank_mute,
    JOYDRIVER_OT_return_origin,
    JOYDRIVER_OT_bank_set,
    JOYDRIVER_OT_bank_switch_add,
    JOYDRIVER_OT_bank_switch_learn,
    JOYDRIVER_OT_config_add,
    JOYDRIVER_OT_config_remove,
    JOYDRIVER_OT_config_copy,
    JOYDRIVER_OT_config_adopt,
    JOYDRIVER_OT_copy_mapping_driver,
    JOYDRIVER_OT_config_inspect,
    JOYDRIVER_OT_bank_switch_remove,
    JOYDRIVER_OT_copy_path,
    JOYDRIVER_OT_drive_property,
    JOYDRIVER_OT_install_pygame,
    JOYDRIVER_OT_key_driven,
    JOYDRIVER_OT_learn,
    JOYDRIVER_OT_mapping_add,
    JOYDRIVER_OT_mapping_duplicate,
    JOYDRIVER_OT_bank_duplicate,
    JOYDRIVER_OT_bank_export,
    JOYDRIVER_OT_bank_browse,
    JOYDRIVER_OT_bank_import,
    JOYDRIVER_OT_mapping_move,
    JOYDRIVER_OT_mapping_remove,
    JOYDRIVER_OT_profile_delete,
    JOYDRIVER_OT_profile_load,
    JOYDRIVER_OT_profile_open_folder,
    JOYDRIVER_OT_profile_save,
    JOYDRIVER_OT_preset_save,
    JOYDRIVER_OT_preset_load,
    JOYDRIVER_OT_preset_delete,
    JOYDRIVER_OT_profile_set_auto,
    JOYDRIVER_OT_record_toggle,
    JOYDRIVER_OT_rescan,
    JOYDRIVER_OT_device_reserve,
    JOYDRIVER_OT_device_reserve_all,
    JOYDRIVER_OT_device_unreserve,
    _context_menu,
)
from .ui import (
    JOYDRIVER_PT_actions,
    JOYDRIVER_PT_drivers,
    JOYDRIVER_MT_mapping_add,
    JOYDRIVER_PT_viewmaps,
    JOYDRIVER_UL_viewmaps,
    JOYDRIVER_UL_viewmap_banks,
    JOYDRIVER_PT_main,
    JOYDRIVER_PT_monitor,
    JOYDRIVER_PT_profiles,
    JOYDRIVER_UL_banks,
    JOYDRIVER_UL_list_items,
    JOYDRIVER_UL_actions,
    JOYDRIVER_UL_action_banks,
    JOYDRIVER_UL_jump_frames,
    JOYDRIVER_UL_configs,
    JOYDRIVER_UL_mappings,
)
from .visual import _visual_classes, register_visual, unregister_visual


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------

_classes = (
    JOYDRIVER_ListItem,
    JOYDRIVER_NodeIn,
    JOYDRIVER_SubInput,
    JOYDRIVER_TChan,
    JOYDRIVER_SetButton,
    JOYDRIVER_Mapping,
    JOYDRIVER_BankSwitch,
    JOYDRIVER_Bank,
    JOYDRIVER_VLayer,
    JOYDRIVER_VCell,
    JOYDRIVER_VPoint,
    JOYDRIVER_VInput,
    JOYDRIVER_VSeg,
    JOYDRIVER_VElem,
    JOYDRIVER_VTab,
    JOYDRIVER_ConfigItem,
    JOYDRIVER_LinkedState,
    JOYDRIVER_JumpFrame,
    JOYDRIVER_Action,
    JOYDRIVER_ViewMap,
    JOYDRIVER_Nick,
    JOYDRIVER_DeviceSlot,
    JOYDRIVER_Settings,
    JOYDRIVER_OT_install_pygame,
    JOYDRIVER_OT_rescan,
    JOYDRIVER_OT_device_reserve,
    JOYDRIVER_OT_device_reserve_all,
    JOYDRIVER_OT_device_unreserve,
    JOYDRIVER_OT_mapping_add,
    JOYDRIVER_OT_mapping_duplicate,
    JOYDRIVER_OT_bank_duplicate,
    JOYDRIVER_OT_bank_export,
    JOYDRIVER_OT_bank_browse,
    JOYDRIVER_OT_bank_import,
    JOYDRIVER_OT_mapping_remove,
    JOYDRIVER_OT_mapping_move,
    JOYDRIVER_OT_learn,
    JOYDRIVER_OT_copy_path,
    JOYDRIVER_OT_drive_property,
    JOYDRIVER_OT_profile_save,
    JOYDRIVER_OT_preset_save,
    JOYDRIVER_OT_preset_load,
    JOYDRIVER_OT_preset_delete,
    JOYDRIVER_OT_profile_load,
    JOYDRIVER_OT_profile_delete,
    JOYDRIVER_OT_profile_set_auto,
    JOYDRIVER_OT_profile_open_folder,
    JOYDRIVER_OT_bank_mute,
    JOYDRIVER_OT_return_origin,
    JOYDRIVER_OT_bank_set,
    JOYDRIVER_OT_config_add,
    JOYDRIVER_OT_config_remove,
    JOYDRIVER_OT_bank_switch_add,
    JOYDRIVER_OT_bank_switch_remove,
    JOYDRIVER_OT_bank_switch_learn,
    JOYDRIVER_OT_action_add,
    JOYDRIVER_OT_action_remove,
    JOYDRIVER_OT_action_learn,
    JOYDRIVER_OT_viewmap_add,
    JOYDRIVER_OT_viewmap_remove,
    JOYDRIVER_OT_viewmap_duplicate,
    JOYDRIVER_OT_viewmap_move,
    JOYDRIVER_OT_viewmap_learn,
    JOYDRIVER_OT_viewmap_banks,
    JOYDRIVER_OT_viewmap_bank_toggle,
    JOYDRIVER_OT_action_select,
    JOYDRIVER_OT_action_duplicate,
    JOYDRIVER_OT_action_move,
    JOYDRIVER_OT_action_banks,
    JOYDRIVER_OT_python_allow,
    JOYDRIVER_OT_action_bank_toggle,
    JOYDRIVER_OT_jump_add,
    JOYDRIVER_OT_jump_remove,
    JOYDRIVER_OT_set_learn,
    JOYDRIVER_OT_config_copy,
    JOYDRIVER_OT_config_adopt,
    JOYDRIVER_OT_copy_mapping_driver,
    JOYDRIVER_OT_config_inspect,
    JOYDRIVER_OT_key_driven,
    JOYDRIVER_OT_record_toggle,
    JOYDRIVER_UL_banks,
    JOYDRIVER_UL_list_items,
    JOYDRIVER_UL_actions,
    JOYDRIVER_UL_viewmaps,
    JOYDRIVER_UL_viewmap_banks,
    JOYDRIVER_UL_action_banks,
    JOYDRIVER_UL_jump_frames,
    JOYDRIVER_UL_configs,
    JOYDRIVER_UL_mappings,
    JOYDRIVER_PT_main,
    JOYDRIVER_PT_drivers,
    JOYDRIVER_MT_mapping_add,
    JOYDRIVER_PT_actions,
    JOYDRIVER_PT_viewmaps,
    JOYDRIVER_PT_profiles,
    JOYDRIVER_PT_monitor,
) + _visual_classes


@bpy.app.handlers.persistent
def _on_load(*_args):
    _rt["migrated"] = False
    _rt["py_ok"] = False        # a file's Python commands are off until allowed
    _rt["vm"] = {}
    _rt["vm_abs"] = {}
    _rt["vm_t"] = {}
    _rt["need_scan"] = True
    _rt["out"] = {}
    _rt["toggle"] = {}
    _rt["last_btn"] = {}
    _rt["step"] = {}
    _rt["rate"] = {}
    _rt["rate_t"] = {}
    _rt["tap"] = {}
    _rt["force_dirty"] = False
    _rt["stamp_t"] = 0.0
    _rt["pulse"] = {}
    _rt["act_last"] = {}
    _rt["act_next"] = {}
    _rt["act_press"] = {}
    _rt["rec"] = None
    _rt["learn_pend"] = {}
    _rt["sw_last"] = {}
    _rt["sw_prev"] = {}
    _rt["pickup"] = {}
    _rt["wave"] = {}
    _rt["anim"] = {}
    _rt["ctrl"] = {}
    _rt["eye"] = {}
    _rt["rnd_hit"] = set()
    _rt["pass"] = {}
    _rt["node_err"] = {}
    _rt["ramp"] = {}
    # Blender empties bpy.app.driver_namespace when a file is loaded: put
    # the API back so other add-ons (TimeDrivers ...) can find BlendJoy.
    _api.publish()


def register():
    register_icons()
    done = []
    try:
        for c in _classes:
            bpy.utils.register_class(c)
            done.append(c)
    except Exception:
        # Undo what was registered, so a failed enable leaves nothing
        # behind (and the preview collection is released).
        for c in reversed(done):
            try:
                bpy.utils.unregister_class(c)
            except Exception:  # noqa: BLE001
                pass
        unregister_icons()
        raise
    bpy.types.Scene.joydriver = PointerProperty(type=JOYDRIVER_Settings)
    bpy.types.Collection.joydriver = PointerProperty(
        type=JOYDRIVER_Settings)
    register_visual()
    bpy.types.UI_MT_button_context_menu.append(_context_menu)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)
    try:
        _draw_handles.append(bpy.types.SpaceView3D.draw_handler_add(
            _vp_draw_cb, (), "WINDOW", "POST_PIXEL"))
    except Exception:  # noqa: BLE001
        pass
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.5, persistent=True)
    _api.publish()
    _api.fire("enable")


def unregister():
    _api.fire("disable")
    _api.withdraw()
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    bpy.types.UI_MT_button_context_menu.remove(_context_menu)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    while _draw_handles:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(
                _draw_handles.pop(), "WINDOW")
        except Exception:  # noqa: BLE001
            pass
    unregister_visual()
    del bpy.types.Collection.joydriver
    del bpy.types.Scene.joydriver
    for c in reversed(_classes):
        bpy.utils.unregister_class(c)
    unregister_icons()
    _shutdown()
