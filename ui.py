# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: panels and lists."""

import math
import sys
import time

import bpy
from bpy.types import Menu, Panel, UIList

from . import linuxinput, midiinput
from .bankmask import is_on
from .bankmask import tag as bank_tag
from .common import (_CARRIER_NAME, _bank_color, _bank_entry, _bank_name,
                     _abank, _cfg, _coll_by_key, _configured_collections,
                     _bank0_switch, _draw_all_row, _is_linked_owner, _linked_state, _rt, _scope,
                     _shown_bank, _src, _advanced,
                     _conflict, _driver_path, _eff_source, _guarded,
                     _is_angle, _is_trigger, _rest_mode,
                     _matches_filter, _mode_of, _out, _out_scale, _rt)
from .icons import _icon_error, _icon_id
from .nicknames import _find_nick, _nick_for
from .processing import _sub_key, _tr_chan, _TR_TAGS
from .props import _TR_LABELS
from .profiles import _profile_is_auto


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

_COMBINE_SHORT = {"AVERAGE": "avg", "ADD": "+", "SUBTRACT": "-",
                  "MULTIPLY": "x", "MIN": "min", "MAX": "max",
                  "EXPR": "f(A,B)"}
_SRC_SHORT = {"AXIS": "Axis", "BUTTON": "Btn", "HAT_X": "HatX",
              "HAT_Y": "HatY", "WAVE": "Wave", "ANIM": "Anim", "BUTTON_PAIR": "Pair",
              "ENCODER": "Enc", "BUTTON_SET": "Set"}


_VIRT_NAME = {"BUTTON": "Btn", "AXIS": "Axis", "HAT_X": "Hat",
              "HAT_Y": "Hat", "WAVE": "Wave", "ANIM": "Anim",
              "BUTTON_PAIR": "Pair",
              "ENCODER": "Enc", "BUTTON_SET": "Set"}


def _short_input(sub):
    if sub.source == "WAVE":
        return "Wave"
    if sub.source == "ANIM":
        return "Anim"
    return "D%d %s%d" % (sub.device, _SRC_SHORT[sub.source], sub.index)


def _bank_hint(col, s, n):
    """A line under a bank-number field naming the bank it refers to."""
    col.label(text="= " + _bank_name(s, n))


class JOYDRIVER_UL_banks(UIList):
    """The banks: color, name, the dot that selects it, mute and duplicate.
    Drag the handle under the list to make it taller or shorter."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        b = index + 1
        row = layout.row(align=True)
        sw = row.row(align=True)
        sw.scale_x = 0.5
        sw.prop(item, "color", text="")
        row.prop(item, "name", text="", emboss=False,
                 placeholder=_bank_name(data, b))
        on = b == _abank(data)
        sw = next((x for x in data.bank_switches
                   if x.mode in {"SELECT", "MOMENTARY"} and x.target == b),
                  None)
        al = row.row(align=True)
        al.scale_x = 0.8
        if sw is not None:
            al.prop(sw, "alias", text="", emboss=False,
                    placeholder="Dev%d  Button %d" % (sw.device, sw.button))
        else:
            al.label(text="")
        row.operator("joydriver.bank_set", text="", depress=on,
                     icon="RADIOBUT_ON" if on else "RADIOBUT_OFF").bank = b
        row.operator("joydriver.bank_mute", text="", depress=item.muted,
                     icon="MUTE_IPO_OFF" if item.muted else "MUTE_IPO_ON"
                     ).bank = b
        row.prop(item, "lock", text="", emboss=False,
                 icon="LOCKED" if item.lock else "UNLOCKED")
        row.operator("joydriver.bank_duplicate", text="",
                     icon="DUPLICATE").bank = b
        op = row.operator("joydriver.vis_place", text="", emboss=False,
                          icon="PIVOT_CURSOR")
        op.what, op.index = "BANK", index

    def filter_items(self, context, data, propname):
        n = len(getattr(data, propname))
        keep = max(1, data.bank_count)
        flags = [self.bitflag_filter_item if i < keep else 0 for i in range(n)]
        return flags, []


_ACTION_ICONS = {
    "KEY": "KEY_HLT", "STEP": "FRAME_NEXT", "MUTE": "MUTE_IPO_ON",
    "PLAY": "PLAY", "REVERSE": "PLAY_REVERSE", "STOP": "SNAP_FACE",
    "SCRUB": "ARROW_LEFTRIGHT", "CAMERA": "CAMERA_DATA", "JUMP": "TIME",
    "KEYCAM": "OUTLINER_OB_CAMERA", "PYTHON": "SCRIPT",
}


def _scene_fps():
    try:
        r = bpy.context.scene.render
        return r.fps / (r.fps_base or 1.0)
    except Exception:  # noqa: BLE001
        return 24.0


def _jump_shown(frame, timecode):
    from .timecode import to_timecode
    return to_timecode(frame, _scene_fps()) if timecode else "%d" % frame


def _action_text(s, a):
    """(what it does, what runs it) for a row of the actions list."""
    if a.kind == "JUMP":
        from .timecode import pick
        cur = bpy.context.scene.frame_current
        nxt = pick([e.frame for e in a.jump_frames], cur,
                   -1 if a.jump_reverse else 1, a.jump_wrap)
        what = "Jump to: %s: %s" % (
            a.jump_name or "Frames",
            "-" if nxt is None else _jump_shown(nxt, a.jump_timecode))
    else:
        what = ("Keyframe values" if a.kind == "KEY"
                else "Jump %+d frames" % a.frames if a.kind == "STEP"
                else "Play / pause" if a.kind == "PLAY"
                else "Play reverse" if a.kind == "REVERSE"
                else "Stop (first frame)" if a.kind == "STOP"
                else "Scrub" if a.kind == "SCRUB"
                else "Key camera (marker)" if a.kind == "KEYCAM"
                else "Python: " + (
                    (a.py_text.name if a.py_text else "no script")
                    if a.py_mode == "TEXT" else (a.py_line[:28] or "empty"))
                if a.kind == "PYTHON"
                else "Camera: " + (
                    a.camera_object or "?" if a.camera_mode == "PICK"
                    else a.camera_mode.title()) if a.kind == "CAMERA"
                else "Mute %s" % _bank_name(s, a.mute_bank)
                if a.mute_target == "BANK"
                else "Mute %s" % (a.mute_mapping or "mapping")
                if a.mute_target == "MAPPING"
                else "Mute all drivers")
    who = (a.scrub_mapping or "no mapping" if a.kind == "SCRUB"
           else a.alias or ("Virtual: " + a.virtual if a.virtual
                            else "Dev%d Btn %d / %d" % (
                                a.device, a.index, a.index2)
                            if a.input == "BUTTON_PAIR"
                            else "Dev%d %s %d" % (
                                a.device, "Btn" if a.input == "BUTTON" else
                                {"HAT_Y": "Hat Up/Down",
                                 "HAT_X": "Hat Left/Right"}.get(
                                    a.input, a.input.replace(
                                        "_", " ").title()), a.index)))
    return what, who


def _banks_summary(s, off):
    """"All banks", "No bank", or the first three banks it works in."""
    n = min(128, max(1, s.bank_count))
    on = [b for b in range(0, n + 1) if is_on(off, b)]
    if len(on) == n + 1:
        return "All banks"
    if not on:
        return "No bank"
    return ", ".join(_bank_name(s, b) for b in on[:3]) + (
        ", etc." if len(on) > 3 else "")


def _bank0_toggle_row(box, s, item, index, op_name):
    """Bank 0 as the first row of a "Works in banks" list."""
    row = box.row(align=True)
    on = is_on(item.banks_off, 0)
    op = row.operator(op_name, text="", depress=on, emboss=True,
                      icon="CHECKBOX_HLT" if on else "CHECKBOX_DEHLT")
    op.index, op.bank = index, 0
    sw = row.row(align=True)
    sw.scale_x = 0.5
    sw.label(text="", icon="BLANK1")
    row.label(text=_bank_name(s, 0))
    swt = _bank0_switch(s)
    if swt is not None:
        row.label(text=swt.alias or "Dev%d  Button %d" % (swt.device,
                                                          swt.button))


def _draw_banks_box(layout, s, item, index, op_banks, ul, tail):
    """The collapsible "Works in banks" box of a command or viewport
    mapping. Collapsed, it names the banks on the same line."""
    box = layout.box()
    hdr = box.row(align=True)
    opened = item.banks_open
    hdr.prop(item, "banks_open", text="Works in banks", emboss=False,
             icon="TRIA_DOWN" if opened else "TRIA_RIGHT")
    if not opened:
        hdr.label(text=_banks_summary(s, item.banks_off))
        return
    for mode, text in (("ALL", "All"), ("NONE", "None"),
                       ("INVERT", "Invert")):
        op = hdr.operator(op_banks, text=text)
        op.index, op.mode = index, mode
    _bank0_toggle_row(box, s, item, index,
                      op_banks.replace("_banks", "_bank_toggle"))
    box.template_list(ul, "", s, "bank_info", item, "bank_row", rows=3)


def _banks_tag(s, a):
    """"" when the action works in every bank, else the banks it works in."""
    return bank_tag(a.banks_off, min(128, s.bank_count))


class JOYDRIVER_UL_actions(UIList):
    """The actions, like the mappings: what it does, what runs it, and the
    banks it is limited to."""

    @_guarded("the actions list")
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        b = _abank(data)
        row.active = is_on(item.banks_off, b)
        ic = _ACTION_ICONS.get(item.kind, "DRIVER")
        if item.kind == "STEP" and item.frames < 0:
            ic = "FRAME_PREV"
        if item.learning or item.learning2:
            row.label(text="Listening...", icon="REC")
            return
        what, who = _action_text(data, item)
        row.label(text=what, icon=ic)
        row.label(text=who)
        tag = _banks_tag(data, item)
        if tag:
            sub = row.row(align=True)
            sub.scale_x = 0.6
            sub.label(text=tag)
        op = row.operator("joydriver.vis_place", text="", emboss=False,
                          icon="PIVOT_CURSOR")
        op.what, op.index = "COMMAND", index


class JOYDRIVER_UL_action_banks(UIList):
    """Every bank by its name and its switch's alias, with a toggle for the
    banks the selected action works in."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        b = index + 1
        row = layout.row(align=True)
        on = is_on(active_data.banks_off, b)
        op = row.operator("joydriver.action_bank_toggle", text="",
                          depress=on, emboss=True,
                          icon="CHECKBOX_HLT" if on else "CHECKBOX_DEHLT")
        op.index = next((k for k, x in enumerate(data.actions)
                         if x.as_pointer() == active_data.as_pointer()), 0)
        op.bank = b
        sw = row.row(align=True)
        sw.scale_x = 0.5
        sw.prop(item, "color", text="")
        row.label(text=_bank_name(data, b))
        swt = next((x for x in data.bank_switches
                    if x.mode in {"SELECT", "MOMENTARY"} and x.target == b),
                   None)
        if swt is not None:
            row.label(text=swt.alias or "Dev%d  Button %d" % (
                swt.device, swt.button))

    def filter_items(self, context, data, propname):
        n = len(getattr(data, propname))
        keep = min(128, max(1, data.bank_count))
        flags = [self.bitflag_filter_item if i < keep else 0 for i in range(n)]
        return flags, []


class JOYDRIVER_UL_viewmap_banks(UIList):
    """Every bank, with a toggle for the banks the selected viewport mapping
    works in."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        b = index + 1
        row = layout.row(align=True)
        on = is_on(active_data.banks_off, b)
        op = row.operator("joydriver.viewmap_bank_toggle", text="",
                          depress=on, emboss=True,
                          icon="CHECKBOX_HLT" if on else "CHECKBOX_DEHLT")
        op.index = next((k for k, x in enumerate(data.viewmaps)
                         if x.as_pointer() == active_data.as_pointer()), 0)
        op.bank = b
        sw = row.row(align=True)
        sw.scale_x = 0.5
        sw.prop(item, "color", text="")
        row.label(text=_bank_name(data, b))

    def filter_items(self, context, data, propname):
        n = len(getattr(data, propname))
        keep = min(128, max(1, data.bank_count))
        flags = [self.bitflag_filter_item if i < keep else 0 for i in range(n)]
        return flags, []


class JOYDRIVER_UL_jump_frames(UIList):
    """The frames of a Jump to Frame list, as frames or as timecode."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False, placeholder="Name")
        row.prop(item, "timecode" if data.jump_timecode else "frame",
                 text="")


class JOYDRIVER_UL_configs(UIList):
    """The configurations: the scene's, then each collection that was given
    one. The button on the right mutes that configuration's drivers."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        if item.is_scene:
            cfg = data
            row.label(text="Scene", icon="SCENE_DATA")
        else:
            coll = _coll_by_key(item.name)
            cfg = coll.joydriver if coll is not None else None
            if item.linked:
                cfg = next((st for st in data.linked_state
                            if st.name == item.name), None)
            row.label(text=item.name, icon="LIBRARY_DATA_DIRECT"
                      if item.linked else "OUTLINER_COLLECTION")
        if cfg is not None:
            row.prop(cfg, "drivers_muted", text="", emboss=False,
                     icon="MUTE_IPO_OFF" if cfg.drivers_muted
                     else "MUTE_IPO_ON")


_CATEGORY = {}
for _src_id in ("AXIS", "BUTTON", "HAT_X", "HAT_Y", "BUTTON_PAIR", "ENCODER",
                "BUTTON_SET"):
    _CATEGORY[_src_id] = "map_flt_controller"
for _src_id in ("LOGIC", "COMPARE", "MATH"):
    _CATEGORY[_src_id] = "map_flt_logic"
_CATEGORY["EXTERNAL"] = "map_flt_ext"


def _shown_by_category(s, m):
    """Does the list's category buttons show mapping `m`?"""
    if getattr(m, "layout_only", False):
        return bool(getattr(s, "map_flt_nodes", False))
    return bool(getattr(s, _CATEGORY.get(m.source, "map_flt_values"), True))


class JOYDRIVER_UL_mappings(UIList):
    @_guarded("the mapping list", ([], []))
    def filter_items(self, context, data, propname):
        """Hide mappings that don't match the device filter or the
        category buttons, and apply the list's own name filter on top."""
        from bpy.types import UI_UL_list
        items = getattr(data, propname)
        try:
            f = data.device_filter
        except Exception:  # noqa: BLE001
            f = "ALL"           # a stale dynamic-enum value reads as an error
        cats = _advanced()      # the category buttons are an advanced option
        if f in ("", "ALL") and not self.filter_name and not cats:
            return [], []           # no filtering: skip the per-row work
        flags = [self.bitflag_filter_item if _matches_filter(m, f)
                 and (not cats or _shown_by_category(data, m)) else 0
                 for m in items]
        if self.filter_name:
            named = UI_UL_list.filter_items_by_name(
                self.filter_name, self.bitflag_filter_item, items, "name")
            flags = [a & b for a, b in zip(flags, named)]
        return flags, []

    @_guarded("the mapping list")
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        sj = data
        row.active = (item.bank == 0 or not _abank(sj)
                      or item.bank == _abank(sj))
        iid = _icon_id(item.icon_path)
        if iid:               # (a linked one is greyed out by Blender: no rename)
            row.prop(item, "name", text="", emboss=False, icon_value=iid)
        else:
            row.prop(item, "name", text="", emboss=False, icon="DRIVER")
        if (item.learning or item.learning2 or item.sub_a.learning
                or item.sub_b.learning
                or (item.source == "TRANSFORM" and any(
                    _tr_chan(item, t).learning or _tr_chan(item, t).learning2
                    for t in _TR_TAGS))
                or (item.source == "COLOR" and any(
                    getattr(item, c).learning or getattr(item, c).learning2
                    for c in ("cc1", "cc2", "cc3", "cca")))):
            row.label(text="Listening...", icon="REC")
        else:
            tag = ""
            if item.bank and _advanced():
                info = _bank_entry(sj, item.bank)
                if info is not None:
                    sw = row.row(align=True)
                    sw.scale_x = 0.35
                    sw.prop(info, "color", text="")
                tag = _bank_name(sj, item.bank, short=True) + "  "
            if getattr(item, "virtual", False):
                kind = _VIRT_NAME.get(item.source, "Input")
                n = 1 + sum(1 for k in range(min(index, len(data.mappings)))
                            if data.mappings[k].virtual
                            and _VIRT_NAME.get(data.mappings[k].source,
                                               "Input") == kind)
                row.label(text="%sVirtual %s %d" % (tag, kind, n))
            elif item.source == "TRANSFORM":
                row.label(text="%s7-Axis Transform" % tag)
            elif item.source == "MULTI":
                row.label(text="%sMulti: %s %s %s" % (
                    tag, _short_input(item.sub_a),
                    _COMBINE_SHORT[item.combine],
                    _short_input(item.sub_b)))
            elif item.source == "COLOR":
                row.label(text="%sColor %s" % (tag, item.col_model))
            elif item.source in ("LOGIC", "COMPARE", "MATH"):
                row.label(text="%s%s" % (tag, _node_text(item)))
            elif item.source == "FRAME":
                from . import frames
                row.label(text="%s%s" % (tag, frames.text(item)))
            elif item.source == "EXTERNAL":
                row.label(text="%s%s: %s" % (tag, item.ext_provider or "?",
                                             item.ext_key))
            elif item.source == "SMOOTH":
                row.label(text="%sSmooth over %gs" % (tag, item.sm_time))
            elif item.source == "RANDOM":
                row.label(text="%sRandom %d (%d..%d)" % (
                    tag, item.rnd_value, min(item.rnd_min, item.rnd_max),
                    max(item.rnd_min, item.rnd_max)))
            elif item.source == "NUMBER":
                row.label(text="%sNumber %s" % (tag, _widgets_num(item)))
            elif item.source == "LIST":
                row.label(text="%sList: %s" % (tag, _widgets_list(item)))
            elif item.source == "WAVE":
                row.label(text="%sWave %.2f Hz" % (tag, item.wave_freq))
            elif item.source == "ANIM":
                row.label(text="%sAnim: %s" % (
                    tag, item.anim_action.name if item.anim_action
                    else "no action"))
            elif item.source == "BUTTON_SET":
                row.label(text="%sButton Set x%d" % (tag, len(item.bset)))
            elif (item.source not in ("WAVE", "ANIM", "MULTI", "BUTTON_SET")
                  and (item.device < 0 or item.index < 1)
                  and (item.source not in ("BUTTON_PAIR", "ENCODER")
                       or item.index2 < 1)):
                row.label(text="%sNo input yet" % tag)
            elif item.source in ("BUTTON_PAIR", "ENCODER"):
                row.label(text="%sDev%d Btn +%d %s-%d" % (
                    tag, item.device, item.index,
                    "D%d " % item.device2
                    if item.device2 != item.device else "", item.index2))
            else:
                text = "%sDev%d %s %d" % (
                    tag, item.device, _SRC_SHORT[item.source], item.index)
                if item.adv_input:
                    text += " %s %s%s %d" % (
                        _COMBINE_SHORT[item.combine],
                        "D%d " % item.device2
                        if item.device2 != item.device else "",
                        _SRC_SHORT[item.src2], item.index2)
                row.label(text=text)
        row.label(text="" if item.source in ("TRANSFORM", "COLOR")
                  else "%+.3f" % _out(_scope(item.id_data), item))
        op = row.operator("joydriver.vis_place", text="", emboss=False,
                          icon="PIVOT_CURSOR")
        op.what, op.index = "MAPPING", index
        row.prop(item, "muted", text="", emboss=False,
                 icon="MUTE_IPO_OFF" if item.muted else "MUTE_IPO_ON")


def _widgets_num(m):
    from .widgets import num_text
    return num_text(m)


def _widgets_list(m):
    from .widgets import list_text
    return list_text(m)


def _bank_pick(col, m):
    """The Bank dropdown of a mapping (Advanced Mode only)."""
    if _advanced():
        col.prop(m, "bank_pick")


def _draw_ctl(col, s, m, flag):
    """The controller input of a Number or a List."""
    col.prop(m, flag)
    if not getattr(m, flag):
        return
    ch = m.ctl
    c = col.box().column()
    c.use_property_split = True
    c.prop(ch, "source")
    pair = ch.source in ("BUTTON_PAIR", "ENCODER")
    text = ("Listening..." if (ch.learning or ch.learning2)
            else "Learn Pair" if pair else "Learn Input")
    if ch.learning and not pair:
        text = "Listening..."
    c.operator("joydriver.learn", text=text, icon="REC",
               depress=ch.learning or ch.learning2).side = "CTL"
    row = c.row(align=True)
    row.prop(ch, "device")
    row.prop(ch, "index")
    if pair:
        row = c.row(align=True)
        row.prop(ch, "device2")
        row.prop(ch, "index2")
    if ch.source == "AXIS":
        c.prop(ch, "deadzone")
    c.prop(ch, "invert")


def _expr_error(text):
    from . import nodes
    try:
        nodes.compile_expr(text, ["A", "B"])
    except nodes.ExprError as exc:
        return str(exc)
    return ""


def _node_text(m):
    from . import nodes
    if m.source == "LOGIC":
        return "Gate %s" % m.nd_op
    if m.source == "COMPARE":
        return "Compare A %s B" % nodes.SYMBOL[m.nd_cmp]
    return "Math: %s" % (m.nd_expr if m.nd_expr_on else m.nd_math.title())


def _draw_external(box, m):
    """A value another add-on supplies: who, which, and the live number."""
    col = box.column()
    col.label(text="From: %s" % (m.ext_provider or "(no add-on)"),
              icon="PLUGIN")
    col.label(text="Value: %s" % (m.ext_key or "(none)"))
    from . import api
    if not api.has_provider(m.ext_provider):
        col.label(text="That add-on is not running", icon="ERROR")


def _draw_clock(box, s, m):
    """The settings of a Frame Number mapping."""
    col = box.column()
    if True:
        col.prop(m, "frame_mode")
        if m.frame_mode in ("LOOP", "TIME"):
            if m.frame_mode == "TIME":
                col.prop(m, "frame_seconds")
            col.prop(m, "frame_use_scene")
            sub = col.column(align=True)
            sub.active = not m.frame_use_scene
            sub.prop(m, "frame_start")
            sub.prop(m, "frame_end")
            col.prop(m, "frame_dir", expand=True)


def _draw_node_source(box, s, m, key):
    """A Logic Gate, Comparator or Math node: its operation and its inputs.
    Each input reads another mapping's output, or a typed number."""
    from . import nodes
    col = box.column()
    if m.source == "LOGIC":
        col.prop(m, "nd_op")
        col.prop(m, "nd_thresh")
    elif m.source == "COMPARE":
        col.prop(m, "nd_cmp")
        col.prop(m, "nd_tol")
    else:
        col.prop(m, "nd_expr_on")
        if m.nd_expr_on:
            col.prop(m, "nd_expr", text="")
            err = nodes.check(m)
            if err:
                col.label(text=err, icon="ERROR")
        else:
            col.prop(m, "nd_math")
    fixed = m.source == "COMPARE" or (m.source == "LOGIC"
                                      and m.nd_op == "NOT")
    n = 2 if m.source == "COMPARE" else 1 if fixed else None
    if n is None:
        col.prop(m, "nd_count")
    col.separator()
    shown = n or len(m.nd_in)
    for i, it in enumerate(list(m.nd_in)[:shown]):
        row = col.row(align=True)
        row.label(text=nodes.letter(i))
        row.prop_search(it, "ref", s, "mappings", text="")
        sub = row.row(align=True)
        sub.active = not it.ref
        sub.prop(it, "value", text="")
    col.separator()
    outv = _rt["out"].get(key)
    col.label(text="Output: %s" % ("--" if outv is None
                                   else "%+.4f" % outv))
    col.prop(s, "auto_name")


def _draw_smooth(box, s, m, key):
    """A Smoothing node: what it follows, how long it takes, the curve."""
    col = box.column()
    row = col.row(align=True)
    row.prop_search(m, "sm_src", s, "mappings", text="Input")
    sub = row.row(align=True)
    sub.active = not m.sm_src
    sub.prop(m, "sm_value", text="")
    col.prop(m, "sm_split")
    if m.sm_split:
        r2 = col.row(align=True)
        r2.prop(m, "sm_rise")
        r2.prop(m, "sm_fall")
    else:
        col.prop(m, "sm_time")
    col.prop(m, "sm_ease")
    col.prop(m, "sm_wrap")
    if m.sm_wrap:
        col.prop(m, "sm_wrap_unit")
        if m.sm_wrap_unit == "CUSTOM":
            col.prop(m, "sm_period")
    col.prop(m, "sm_threshold")
    outv = _rt["out"].get(key)
    col.label(text="Output: %s" % ("--" if outv is None
                                   else "%+.4f" % outv))


def _draw_random(box, s, m):
    col = box.column()
    col.prop(m, "rnd_value")
    row = col.row(align=True)
    row.prop(m, "rnd_min")
    row.prop(m, "rnd_max")
    col.prop(m, "rnd_repeat")
    if _advanced():
        col.separator()
        col.label(text="Inputs from other nodes:")
        col.prop_search(m, "rnd_src", s, "mappings", text="Roll", icon="DRIVER")
        col.prop_search(m, "rnd_min_src", s, "mappings", text="Min", icon="DRIVER")
        col.prop_search(m, "rnd_max_src", s, "mappings", text="Max", icon="DRIVER")
    col.separator()
    col.label(text="Rolls when:")
    col.prop(m, "rnd_click")
    col.prop_search(m, "rnd_map", s, "mappings", icon="MOUSE_LMB")
    _draw_ctl(col, s, m, "rnd_ctrl")
    col.prop(s, "auto_name")


def _draw_number(box, s, m):
    col = box.column()
    col.prop(m, "num_value")
    col.prop(m, "num_int")
    # Output Max on top, Default in the middle, Output Min at the bottom,
    # each limit with a lock: locked keeps the number inside it.
    for name, flag in (("num_max", "num_uncap_max"), ("num_default", None),
                       ("num_min", "num_uncap_min")):
        row = col.row(align=True)
        field = row.column(align=True)
        if flag:
            field.active = not getattr(m, flag)
        field.prop(m, name)
        if flag:
            row.column(align=True).prop(
                m, flag, text="", toggle=True,
                icon="UNLOCKED" if getattr(m, flag) else "LOCKED")
    col.prop(m, "num_step")
    col.prop(m, "num_drag")
    col.prop_search(m, "num_src", s, "mappings", icon="DRIVER")
    if _advanced():
        col.prop_search(m, "num_min_src", s, "mappings", text="Min Input", icon="DRIVER")
        col.prop_search(m, "num_max_src", s, "mappings", text="Max Input", icon="DRIVER")
    _draw_ctl(col, s, m, "num_ctrl")
    if m.num_ctrl and m.ctl.source == "AXIS":
        col.prop(m, "num_speed")
    col.prop(s, "auto_name")


def _draw_color(box, s, m):
    """A Color Picker: its model, its values, and the inputs that change
    them. Each value is a driver variable of its own."""
    from . import colors
    col = box.column()
    col.prop(m, "col_model", expand=True)
    tags = colors.TAGS[m.col_model]
    for tag, prop in zip(tags, ("col_1", "col_2", "col_3")):
        col.prop(m, prop, text=colors.NAMES[tag], slider=True)
    col.prop(m, "col_use_alpha")
    if m.col_use_alpha:
        col.prop(m, "col_alpha", slider=True)
    r, g, b = colors.to_rgb(m.col_model, m.col_1, m.col_2, m.col_3)
    col.label(text="Hex %s" % colors.hex_of(r, g, b))
    col.separator()
    col.prop(m, "col_eye")
    if m.col_eye:
        col.prop(m, "col_eye_hold")
        col.label(text="Reads the colour under the crosshair of its "
                  "node", icon="INFO")
    col.prop(m, "col_step")
    if not m.col_eye:
        col.prop(m, "col_ctrl")
    if m.col_ctrl and not m.col_eye:
        any_axis = False
        names = list(zip(("cc1", "cc2", "cc3", "cca"),
                         ("K1", "K2", "K3", "KA"),
                         tags + ("A",)))
        for chn, side, tag in names:
            if side == "KA" and not m.col_use_alpha:
                continue
            ch = getattr(m, chn)
            any_axis = any_axis or ch.source == "AXIS"
            c = col.box().column()
            c.use_property_split = True
            c.label(text=colors.NAMES[tag])
            c.prop(ch, "source")
            pair = ch.source in ("BUTTON_PAIR", "ENCODER")
            text = ("Listening..." if (ch.learning or ch.learning2)
                    else "Learn Pair" if pair else "Learn Input")
            c.operator("joydriver.learn", text=text, icon="REC",
                       depress=ch.learning or ch.learning2).side = side
            row = c.row(align=True)
            row.prop(ch, "device")
            row.prop(ch, "index")
            if pair:
                row = c.row(align=True)
                row.prop(ch, "device2")
                row.prop(ch, "index2")
            if ch.source == "AXIS":
                c.prop(ch, "deadzone")
            c.prop(ch, "invert")
        if any_axis:
            col.prop(m, "col_speed")
    col.separator()
    for tag in tags + (("A",) if m.col_use_alpha else ()):
        r = col.row(align=True)
        r.label(text="%s: %s" % (colors.NAMES[tag], _driver_path(
            "%s#%s" % (m.name, tag))))
        r.operator("joydriver.copy_path", text="",
                   icon="COPYDOWN").channel = tag


def _draw_list(box, s, m):
    col = box.column()
    row = col.row()
    row.template_list("JOYDRIVER_UL_list_items", "", m, "lst_items",
                      m, "lst_active", rows=4)
    side = row.column(align=True)
    side.operator("joydriver.list_item", icon="ADD", text="").action = "ADD"
    side.operator("joydriver.list_item", icon="REMOVE",
                  text="").action = "REMOVE"
    side.separator()
    side.operator("joydriver.list_item", icon="TRIA_UP",
                  text="").action = "UP"
    side.operator("joydriver.list_item", icon="TRIA_DOWN",
                  text="").action = "DOWN"
    if m.lst_items:
        col.prop(m, "lst_index", text="Selected (0 is the first)")
        col.label(text="Selected: %s" % (
            m.lst_items[min(m.lst_index, len(m.lst_items) - 1)].alias
            or "(no name)"))
    col.prop(m, "lst_wrap")
    if _advanced():
        col.prop_search(m, "lst_src", s, "mappings", text="Index Input",
                        icon="DRIVER")
    _draw_ctl(col, s, m, "lst_ctrl")
    col.prop(s, "auto_name")


def _draw_tr7(box, src, s, m, key):
    """The settings of a 7-Axis Transform: one block per channel."""
    col = box.column()
    _bank_pick(col, m)
    col.prop(s, "auto_name")
    col.label(text="Select its node in the controller view and drag the "
                   "cyan handles", icon="INFO")
    for tag in _TR_TAGS:
        ch = _tr_chan(m, tag)
        b = box.box()
        row = b.row(align=True)
        row.label(text=_TR_LABELS[tag])
        v = _rt["out"].get(_sub_key(key, tag))
        if v is not None:
            k = _out_scale(ch) or 1.0
            row.label(text="%+.3f" % (v / k))
        row.prop(ch, "virtual", text="Virtual")
        lk = getattr(m, "tr_lock_" + tag.lower())
        row.prop(m, "tr_lock_" + tag.lower(), text="", toggle=True,
                 icon="LOCKED" if lk else "UNLOCKED")
        c = b.column()
        c.use_property_split = True
        c.active = not lk
        if not ch.virtual:
            c.prop(ch, "source")
            if ch.source in ("BUTTON_PAIR", "ENCODER"):
                text = ("Listening..." if (ch.learning or ch.learning2)
                        else "Learn Pair")
            else:
                text = "Listening..." if ch.learning else "Learn Input"
            c.operator("joydriver.learn", text=text, icon="REC",
                       depress=ch.learning or ch.learning2).side = tag
            _draw_input(c, s, ch, False, tag)
        else:
            r = c.row(align=True)
            r.prop(ch, "out_min", text="Min")
            r.prop(ch, "out_max", text="Max")
        r = b.row(align=True)
        r.label(text="Path: " + _driver_path("%s#%s" % (m.name, tag)))
        r.operator("joydriver.copy_path", text="",
                   icon="COPYDOWN").channel = tag


def _draw_input(col, s, m, top, side=""):
    """Draw the settings of one input below its Source dropdown and Learn
    button. `m` is a mapping, or one half of a Multi-Source mapping; Bank
    and Advanced Input exist only on a mapping (`top`)."""
    eff = _eff_source(m)
    if not top and getattr(m, "link", ""):
        row = col.row(align=True)
        row.label(text="Value from node: %s" % m.link, icon="LINKED")
        row.prop(m, "link", text="", icon="X", emboss=False)
        col.label(text="Its own input below is not used while connected")
    if m.source == "WAVE":
        # Device and Index only matter when a button starts the wave, so
        # they are greyed otherwise.
        btn = col.column()
        btn.active = m.wave_gate != "ALWAYS"
        btn.prop(m, "device")
        btn.prop(m, "index")
        if top:
            _bank_pick(col, m)
        col.separator()
        col.prop(m, "wave_gate")
        if m.wave_gate != "ALWAYS":
            col.prop(m, "wave_stop")
        col.separator()
        col.prop(m, "wave_shape")
        col.prop(m, "wave_freq")
        col.prop(m, "wave_amp")
        col.prop(m, "wave_phase")
        if m.wave_shape == "SQUARE":
            col.prop(m, "wave_duty")
        col.separator()
        col.prop_search(m, "wave_freq_src", s, "mappings")
        col.prop_search(m, "wave_amp_src", s, "mappings")
    elif m.source == "ANIM":
        btn = col.column()
        btn.active = m.anim_gate != "ALWAYS"
        btn.prop(m, "device")
        btn.prop(m, "index")
        if top:
            _bank_pick(col, m)
        col.separator()
        col.prop(m, "anim_action")
        if m.anim_action is not None and hasattr(m.anim_action, "slots"):
            col.prop_search(m, "anim_slot", m.anim_action, "slots",
                            text="Slot")
        col.prop(m, "anim_target")
        col.prop(m, "anim_custom_range")
        if m.anim_custom_range:
            row = col.row(align=True)
            row.prop(m, "anim_start")
            row.prop(m, "anim_end_frame")
        col.separator()
        col.prop(m, "anim_gate")
        col.prop(m, "anim_loop")
        if m.anim_gate in ("HOLD", "TOGGLE") or (
                m.anim_gate == "ONCE" and m.anim_loop != "NONE"):
            col.prop(m, "anim_stop")
        if m.anim_loop == "NONE":
            col.prop(m, "anim_end")
        col.separator()
        col.prop(m, "anim_speed")
        col.prop_search(m, "anim_speed_src", s, "mappings")
    elif m.source == "BUTTON_SET":
        col.prop(m, "set_count")
        col.prop(m, "set_mode")
        box = col.box().column(align=True)
        virt = getattr(m, "virtual", False)
        for k, b in enumerate(m.bset):
            row = box.row(align=True)
            row.use_property_split = False
            row.label(text="%d" % (k + 1))
            if not virt:
                row.prop(b, "device", text="Dev")
                row.prop(b, "index", text="Btn")
                row.operator(
                    "joydriver.set_learn", text="", icon="REC",
                    depress=m.learning and m.set_learn == k + 1
                ).index = k
            row.prop(b, "value", text="Value")
        if virt:
            col.label(text="Click its buttons in the controller view")
        if top:
            _bank_pick(col, m)
        col.separator()
        col.prop(m, "transition")
        if m.transition == "TIMED":
            col.prop(m, "rise_time")
            col.prop(m, "fall_time")
            col.prop(m, "ramp_curve")
        else:
            col.prop(m, "smoothing")
    else:
        if m.source in ("BUTTON_PAIR", "ENCODER"):
            enc = m.source == "ENCODER"
            col.label(text="Clockwise button (+1 tick)" if enc
                      else "Positive button (+)")
            row = col.row(align=True)
            row.use_property_split = False
            row.prop(m, "device")
            row.prop(m, "index")
            if side not in _TR_TAGS:
                row.operator("joydriver.learn", text="", icon="REC",
                             depress=m.learning).side = "P"
            col.label(text="Counter-clockwise button (-1 tick)" if enc
                      else "Negative button (-)")
            row = col.row(align=True)
            row.use_property_split = False
            row.prop(m, "device2")
            row.prop(m, "index2")
            if side not in _TR_TAGS:
                row.operator("joydriver.learn", text="", icon="REC",
                             depress=m.learning2).second = True
            if enc:
                if m.hat_mode == "ANGLE":
                    col.prop(m, "enc_deg")
                    col.prop(m, "enc_decimals")
                else:
                    col.prop(m, "enc_full")
            else:
                col.label(text="Neither or both pressed = 0")
        else:
            col.prop(m, "device")
            col.prop(m, "index")
        if top:
            _bank_pick(col, m)
            if m.source not in ("BUTTON_PAIR", "ENCODER"):
                col.prop(m, "adv_input")
            if m.adv_input and m.source not in ("BUTTON_PAIR", "ENCODER"):
                adv = col.box().column(align=True)
                adv.prop(m, "combine")
                if m.combine == "EXPR":
                    adv.prop(m, "combine_expr", text="")
                adv.prop(m, "src2", text="With")
                row = adv.row(align=True)
                row.use_property_split = False
                row.prop(m, "device2")
                row.prop(m, "index2")
                row.operator("joydriver.learn", text="", icon="REC",
                             depress=m.learning2).second = True
        col.separator()
        mode = _mode_of(m)              # "RATE", "STEP" or None

        def origin_button():
            col.operator("joydriver.return_origin",
                         icon="LOOP_BACK").side = side

        def speed_props(digital):
            col.prop(m, "rate_speed")
            if digital:
                col.prop(m, "rate_tap")
                if m.rate_tap:
                    col.prop(m, "rate_tap_time")
            origin_button()

        def step_props():
            col.prop(m, "step_amount")
            origin_button()

        if eff == "BUTTON":
            col.prop(m, "button_mode")
            if mode == "STEP":
                step_props()
            elif mode == "RATE":
                speed_props(True)
            elif m.button_mode == "PULSE":
                col.prop(m, "pulse_hold")
        else:
            if eff == "AXIS":
                if m.source == "AXIS" and not getattr(m, "adv_input", False):
                    col.prop(m, "trigger")
                col.prop(m, "axis_mode")
            elif eff in ("HAT_X", "HAT_Y"):
                col.prop(m, "hat_mode")
            if _is_angle(m):
                origin_button()                 # back to 0 degrees
            elif mode == "STEP":
                step_props()
            elif mode == "RATE":
                speed_props(eff != "AXIS")
            if mode != "STEP" and not _is_angle(m):
                col.prop(m, "deadzone")
                if not _is_trigger(m):
                    col.prop(m, "axis_range")
            if eff == "AXIS" and mode is None:
                col.prop(m, "curve")
                if m.curve != "LINEAR":
                    col.prop(m, "curve_strength")
        if not (eff == "BUTTON" and m.button_mode in {"STEP", "PULSE"}) \
                and not (mode == "STEP"):
            col.prop(m, "invert")
        col.separator()
        if mode == "RATE" or _is_angle(m):
            pass                    # no transition to tune
        elif eff == "AXIS":
            col.prop(m, "smoothing")
        else:
            col.prop(m, "transition")
            if m.transition == "TIMED":
                col.prop(m, "rise_time")
                col.prop(m, "fall_time")
                col.prop(m, "ramp_curve")
            else:
                col.prop(m, "smoothing")
    col.separator()
    mode = _mode_of(m)
    rest = _rest_mode(m)
    # Output Max on top, Output Rest between, Output Min at the bottom.
    # Speed and Increment get a lock beside Max and Min: locked keeps the
    # value inside that limit, unlocked removes the limit.
    for name, flag in (("out_max", "uncap_max"), ("out_rest", None),
                       ("out_min", "uncap_min")):
        if (m.source == "BUTTON_SET" or _is_angle(m)) and (
                name != "out_rest" or _is_angle(m)):
            continue                # the values are the buttons' or the angle
        row = col.row(align=True)
        field = row.column(align=True)
        if name == "out_rest":
            field.active = (rest or mode in ("RATE", "STEP")
                            or m.source == "BUTTON_SET")
        elif name == "out_min":
            field.active = not rest and not (
                mode in ("RATE", "STEP") and getattr(m, flag))
        else:
            field.active = not (mode in ("RATE", "STEP") and getattr(m, flag))
        field.prop(m, name)
        if flag and mode in ("RATE", "STEP"):
            lock = row.column(align=True)
            lock.prop(m, flag, text="", toggle=True,
                      icon="UNLOCKED" if getattr(m, flag) else "LOCKED")
    col.prop(m, "out_degrees")


def _draw_reservations(body, s):
    """Reserved device numbers: one line per reservation, connected or not."""
    row = body.row(align=True)
    row.label(text="Reserved numbers" if s.device_slots
              else "Click a lock to reserve a device's number")
    if any(i.get("slot") is None for i in _rt["ids"].values()):
        row.operator("joydriver.device_reserve_all", text="Reserve All",
                     icon="LOCKED")
    if not s.device_slots:
        return
    here = {i["slot"] for i in _rt["ids"].values() if i.get("slot") is not None}
    box = body.box().column(align=True)
    kinds = {}
    for sl in s.device_slots:
        kinds[sl.vp or sl.name] = kinds.get(sl.vp or sl.name, 0) + 1
    shaky = False
    for k, sl in enumerate(s.device_slots):
        r = box.row(align=True)
        r.prop(sl, "number", text="")
        label = sl.name + ("  [%s]" % sl.serial if sl.serial else "")
        r.label(text=label if k in here else label + "  (not connected)",
                icon="CHECKMARK" if k in here else "TIME")
        r.operator("joydriver.device_unreserve", text="", icon="X").index = k
        if not sl.serial and kinds[sl.vp or sl.name] > 1:
            shaky = True
    if shaky:
        body.label(text="Identical devices without a serial number can swap",
                   icon="INFO")
        body.label(text="places (they are told apart by the order found).")


def _draw_collections(layout, s, ss, sc):
    """The collections that have their own configuration: a collapsible
    section of its own."""
    if ss is None:
        return
    if hasattr(layout, "panel"):
        header, body = layout.panel("joydriver_collections",
                                    default_closed=True)
    else:                                       # very old Blender
        header, body = layout.row(), layout.box()
    owner = ss.config_source if ss.config_source else "Scene"
    header.label(text="Collections  (%s)" % owner)
    if body is None:
        return
    body.use_property_split = True
    body.use_property_decorate = False
    row = body.row()
    row.template_list("JOYDRIVER_UL_configs", "", ss, "config_items",
                      ss, "config_index", rows=3)
    col = row.column(align=True)
    col.operator("joydriver.config_add", text="", icon="ADD")
    col.operator("joydriver.config_remove", text="", icon="REMOVE")
    col.operator("joydriver.config_copy", text="", icon="DUPLICATE")
    r2 = body.row(align=True)
    r2.operator("joydriver.config_copy", icon="DUPLICATE")
    r2.operator("joydriver.config_inspect", text="Inspect", icon="VIEWZOOM")
    if ss.config_source:
        body.operator("joydriver.config_adopt", icon="DRIVER")
    body.prop(ss, "sync_outliner")
    if ss.config_source:
        body.prop(s, "restrict_to_collection")
    if _configured_collections(sc):
        body.prop(ss, "mute_other_configs",
                  text="Mute all but the one chosen above")


def _draw_banks(layout, s, ss=None, sc=None):
    """Bank selection with a mute toggle under each bank, Mute Inactive
    Banks, pickup and the bank switch buttons. A collapsible section of
    its own, drawn inside the main panel."""
    owner = (ss.config_source if ss is not None and ss.config_source
             else "Scene")
    if hasattr(layout, "panel"):
        header, body = layout.panel("joydriver_banks", default_closed=True)
    else:                                       # very old Blender
        header, body = layout.row(), layout.box()
    ab = _abank(s)
    e = _bank_entry(s, ab) if ab > 0 else None
    bname = ("Bank 0" if ab <= 0 else
             (e.name.strip() if e is not None and e.name.strip()
              else "Bank %d" % ab))
    header.label(text="Banks  (%s: %s)" % (owner, bname))
    if body is None:
        return
    body.use_property_split = True
    body.use_property_decorate = False
    body.prop(s, "bank_count")
    _draw_all_row(body, s)      # bank 0, the first row of the list
    body.template_list("JOYDRIVER_UL_banks", "", s, "bank_info", s,
                       "bank_list_index", rows=6)
    body.label(text="Color and name each bank; the dot selects it, the "
                    "speaker mutes its drivers")
    body.prop(s, "mute_inactive_banks")
    body.prop(s, "pickup")

    body.separator()
    body.label(text="Export / Import a Bank")
    box = body.box()
    col = box.column(align=True)
    col.prop(s, "bank_export_pick")
    r_ = col.row()
    r_.active = s.bank_export_pick != "0"
    r_.prop(s, "bank_export_zero")
    col.prop(s, "bank_export_name", placeholder="File name (optional)")
    col.operator("joydriver.bank_export", icon="EXPORT")
    box = body.box()
    col = box.column(align=True)
    row = col.row(align=True)
    row.prop(s, "bank_import_file", text="")
    row.operator("joydriver.bank_browse", text="", icon="FILEBROWSER")
    col.prop(s, "bank_import_slot")
    col.prop(s, "bank_import_replace")
    col.operator("joydriver.bank_import", icon="IMPORT")

    body.separator()
    shown = _shown_bank(s)
    row = body.row()
    row.label(text="Bank Switch Buttons  (%s)" % _bank_name(s, shown))
    row.operator("joydriver.bank_switch_add", text="", icon="ADD")
    mine = [i for i, sw in enumerate(s.bank_switches)
            if sw.mode in {"NEXT", "PREV"} or sw.target == shown]
    if not mine:
        body.label(text="None for this bank: press + then a joystick button")
    if len(mine) < len(s.bank_switches):
        body.label(text="%d switch(es) of other banks hidden"
                   % (len(s.bank_switches) - len(mine)), icon="INFO")
    for i in mine:
        sw = s.bank_switches[i]
        box = body.box()
        row = box.row(align=True)
        if sw.learning:
            row.label(text="Press a button...", icon="REC")
        else:
            row.label(text=(sw.alias + "  " if sw.alias else "")
                      + ("Virtual: %s%s" % (sw.virtual,
                                            " #%d" % sw.virtual_cell
                                            if sw.virtual in s.mappings
                                            and s.mappings[sw.virtual].source
                                            == "BUTTON_SET" else "")
                         if sw.virtual else
                         "Dev%d  Button %d" % (sw.device, sw.button)))
        op = row.operator("joydriver.bank_switch_learn", text="Learn",
                          depress=sw.learning)
        op.index = i
        op = row.operator("joydriver.bank_switch_remove", text="", icon="X")
        op.index = i
        col = box.column()
        col.prop(sw, "alias")
        vcol = col.column()
        vcol.active = not sw.virtual
        vcol.prop(sw, "device")
        vcol.prop(sw, "button")
        col.prop_search(sw, "virtual", s, "mappings", text="Virtual Button")
        vm = s.mappings.get(sw.virtual) if sw.virtual else None
        if vm is not None and vm.source == "BUTTON_SET":
            col.prop(sw, "virtual_cell")
        elif sw.virtual and (vm is None or not vm.virtual):
            col.label(text="Pick a mapping marked Virtual", icon="ERROR")
        col.prop(sw, "mode")
        if sw.mode in {"SELECT", "MOMENTARY"}:
            col.prop(sw, "target_pick")
            _bank_hint(col, s, sw.target)


class JOYDRIVER_UL_list_items(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        row = layout.row(align=True)
        row.label(text="%d" % index)
        row.prop(item, "alias", text="", emboss=False,
                 placeholder="Name")
        row.prop(item, "value", text="")


class JOYDRIVER_PT_main(Panel):
    bl_label = "BlendJoy"
    bl_idname = "JOYDRIVER_PT_main"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"

    @_guarded("a BlendJoy panel header")
    def draw_header(self, context):
        self.layout.prop(context.scene.joydriver, "enabled", text="")

    @_guarded("a BlendJoy panel")
    def draw(self, context):
        t0 = time.perf_counter()
        try:
            self._draw_body(context)
        finally:
            st = _rt["stats"]
            if st is not None:
                d = time.perf_counter() - t0
                st["panel_n"] += 1
                st["panel_sum"] += d
                st["panel_max"] = max(st["panel_max"], d)

    def _draw_body(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        sc = context.scene
        ss = sc.joydriver               # devices, rate: shared by everything
        src = _src(sc)
        s = src.raw                     # the configuration being edited

        if _conflict():
            box = layout.box()
            box.alert = True
            box.label(text="BlendJoyVisual or BlendJoyMIDI is also enabled.",
                      icon="ERROR")
            box.label(text="Disable it: they share the same data.")

        if _rt["err"]:
            box = layout.box()
            box.alert = True
            box.label(text=_rt["err"], icon="ERROR")
            if _rt["pg_missing"] or _rt["install"]["state"] != "idle":
                ist = _rt["install"]
                if ist["state"] == "running":
                    box.label(text="Installing pygame-ce...", icon="TIME")
                else:
                    box.operator("joydriver.install_pygame",
                                 icon="IMPORT")
                    if ist["state"] == "error":
                        box.label(text=ist["msg"], icon="ERROR")
                box.label(text="Downloads pygame-ce from PyPI (needs "
                               "internet).")

        row = layout.row()
        row.operator("joydriver.view_open", icon="MONKEY")

        # Which configuration the panels edit: the scene's, or a collection's.
        if ss.config_source:
            box = layout.box()
            box.label(text="Editing the configuration of the collection "
                           "'%s'" % ss.config_source, icon="OUTLINER_COLLECTION")
            if s is ss or s.as_pointer() == ss.as_pointer():
                box.label(text="That collection no longer has one", icon="ERROR")
            elif _src(sc).linked:
                box.label(text="Linked: read-only. Its bank and mute are "
                               "kept in this file.", icon="LIBRARY_DATA_DIRECT")
                box.label(text="%d driver mapping(s), %d bank(s), %d view node(s)"
                          % (len(s.mappings), s.bank_count,
                             len(s.vis_elems)))
                err = _rt["linked_err"].get(_src(sc).name)
                if err:
                    box.label(text="Cannot write its values: use a library "
                                   "override or append it", icon="ERROR")
                    box.label(text=err[:60])

        # Devices: a collapsible section, one line per controller with its
        # alias field beside the technical name.
        if hasattr(layout, "panel"):
            header, body = layout.panel("joydriver_devices",
                                        default_closed=False)
        else:                                   # very old Blender
            header, body = layout.row(), layout.box()
        header.label(text="Devices  (%d)" % len(_rt["joys"]),
                     icon="OUTLINER_OB_EMPTY")
        header.operator("joydriver.rescan", text="", icon="FILE_REFRESH")
        if body is not None:
            body.use_property_split = False
            if not _rt["joys"]:
                body.label(text="None detected (enable, then rescan)")
                if sys.platform.startswith("linux"):
                    body.label(text="Linux: check read access to /dev/input/*",
                               icon="INFO")
                    body.label(text="(add your user to the 'input' group, or add a udev rule;")
                    body.label(text="Flatpak/Snap Blender needs --device=all or equivalent)")
            if linuxinput.denied():
                body.label(text="No read access: " + ", ".join(linuxinput.denied()),
                           icon="ERROR")
                body.label(text="Add your user to the 'input' group (see the guide)")
            if midiinput.denied():
                body.label(text="No read access to MIDI: "
                           + ", ".join(midiinput.denied()), icon="ERROR")
                body.label(text="Add your user to the 'audio' group (see the guide)")
            if midiinput.busy():
                body.label(text="In use by another program: "
                           + ", ".join(midiinput.busy()), icon="INFO")
            if ss.use_midi and midiinput.error():
                body.label(text=midiinput.error(), icon="ERROR")
            row = body.row(align=True)
            sub = row.row(align=True)
            sub.enabled = False
            sub.operator("joydriver.device_reserve", text="", icon="LOCKED",
                         depress=True)
            row.label(text="0: Virtual  (controller view clicks)")
            for i, j in _rt["joys"].items():
                try:
                    info = _rt["ids"].get(i, {})
                    held = info.get("slot") is not None
                    row = body.row(align=True)
                    op = row.operator("joydriver.device_reserve", text="",
                                      icon="LOCKED" if held else "UNLOCKED",
                                      depress=held)
                    op.device = i
                    split = row.split(factor=0.62, align=True)
                    split.label(text="%d: %s  (%dA %dB %dH)" % (
                        i, j.get_name(), j.get_numaxes(),
                        j.get_numbuttons(), j.get_numhats()))
                    nick = _find_nick(ss, i)
                    if nick is not None:
                        split.prop(nick, "nick", text="",
                                   placeholder="Alias")
                except Exception:  # noqa: BLE001
                    pass
            if ss.device_slots or _rt["joys"]:
                _draw_reservations(body, ss)
            body.use_property_split = True
            body.prop(ss, "use_midi")
            if _rt["joys"]:
                body.prop(ss, "name_format")

        row = layout.row(align=True)
        row.use_property_split = False
        row.prop(ss, "rate")
        row.prop(ss, "min_change")
        row.prop(ss, "force_update", toggle=True)

        try:
            if _advanced():
                _draw_collections(layout, s, ss, sc)
                _draw_banks(layout, s, ss, sc)
        except Exception as ex:  # noqa: BLE001
            layout.label(text="Banks could not be drawn: %s" % ex, icon="ERROR")


class JOYDRIVER_PT_drivers(Panel):
    bl_label = "Driver Mappings"
    bl_idname = "JOYDRIVER_PT_drivers"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 2

    @_guarded("a BlendJoy panel header")
    def draw_header(self, context):
        self.layout.prop(_cfg(context.scene), "driver_maps_on", text="")

    @_guarded("a BlendJoy panel")
    def draw(self, context):
        self._draw_body(context)

    def _draw_body(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        sc = context.scene
        src = _src(sc)
        s = src.raw
        layout.active = s.driver_maps_on
        if s.mappings:
            layout.prop(s, "device_filter")
        if _advanced():
            row = layout.row(align=True)
            for prop, ic in (("map_flt_controller", "MOUSE_LMB"),
                             ("map_flt_values", "DRIVER"),
                             ("map_flt_logic", "NODETREE"),
                             ("map_flt_ext", "PLUGIN"),
                             ("map_flt_nodes", "NODE")):
                row.prop(s, prop, text="", icon=ic, toggle=True)
        adata = s                       # where the selected row is kept
        if src.linked:
            adata = _linked_state(sc, src.coll) or s
        row = layout.row()
        row.template_list("JOYDRIVER_UL_mappings", "", s, "mappings",
                          adata, "active_index", rows=4)
        col = row.column(align=True)
        col.enabled = not _src(sc).linked       # linked: no add/remove/move
        if _advanced():
            col.menu("JOYDRIVER_MT_mapping_add", icon="ADD", text="")
        else:
            col.operator("joydriver.mapping_add", icon="ADD", text="")
        col.operator("joydriver.mapping_remove", icon="REMOVE", text="")
        col.operator("joydriver.mapping_duplicate", icon="DUPLICATE", text="")
        col.separator()
        for direction, ic in (("TOP", "TRIA_UP_BAR"), ("UP", "TRIA_UP"),
                              ("DOWN", "TRIA_DOWN"),
                              ("BOTTOM", "TRIA_DOWN_BAR")):
            col.operator("joydriver.mapping_move", icon=ic,
                         text="").direction = direction

        if not s.mappings:
            layout.label(text="Add a driver mapping, or right-click a property")
            layout.label(text="and choose 'Drive with New Joystick Input'.")
            return

        m = s.mappings[min(adata.active_index, len(s.mappings) - 1)]
        key = (src.name, m.name)

        box = layout.box()
        box.prop(m, "source")           # on top, right above Learn Input
        if m.source == "TRANSFORM":
            _draw_tr7(box, src, s, m, key)
        elif m.source == "COLOR":
            _draw_color(box, s, m)
            box.prop(m, "out_degrees")
        elif m.source == "NUMBER":
            _draw_number(box, s, m)
            box.prop(m, "out_degrees")
        elif m.source == "RANDOM":
            _draw_random(box, s, m)
            box.prop(m, "out_degrees")
        elif m.source in ("LOGIC", "COMPARE", "MATH"):
            _draw_node_source(box, s, m, key)
            box.prop(m, "out_degrees")
        elif m.source == "FRAME":
            _draw_clock(box, s, m)
            box.prop(m, "out_degrees")
        elif m.source == "EXTERNAL":
            _draw_external(box, m)
            box.prop(m, "out_degrees")
        elif m.source == "SMOOTH":
            _draw_smooth(box, s, m, key)
            box.prop(m, "out_degrees")
        elif m.source == "LIST":
            _draw_list(box, s, m)
            box.prop(m, "out_degrees")
        elif m.source == "MULTI":
            col = box.column()
            col.prop(m, "combine")
            if m.combine == "EXPR":
                col.prop(m, "combine_expr", text="")
                err = _expr_error(m.combine_expr)
                if err:
                    col.label(text=err, icon="ERROR")
            col.prop(m, "out_degrees")
            _bank_pick(col, m)
            col.prop(s, "auto_name")
            split = box.split(factor=0.5, align=True)
            for tag, sub in (("A", m.sub_a), ("B", m.sub_b)):
                side = split.box().column()
                side.use_property_split = False
                side.prop(sub, "source", text="Source %s" % tag)
                op = side.operator(
                    "joydriver.learn",
                    text="Listening..." if sub.learning else "Learn Input",
                    icon="REC", depress=sub.learning)
                op.side = tag
                _draw_input(side, s, sub, False, tag)
            col = box.column()
            col.separator()
            va = _rt["out"].get(_sub_key(key, "A"))
            vb = _rt["out"].get(_sub_key(key, "B"))
            col.label(text="A: %s    B: %s" % (
                "--" if va is None else "%+.3f" % va,
                "--" if vb is None else "%+.3f" % vb))
            col.label(text="Output: %+.4f" % _out(src.name, m))
        else:
            box.prop(m, "virtual")
            row = box.row(align=True)
            row.enabled = not m.virtual and m.source != "BUTTON_SET"
            if m.source in ("BUTTON_PAIR", "ENCODER"):
                text = ("Press the positive button..." if m.learning else
                        "Press the negative button..." if m.learning2
                        else "Learn Pair")
                row.operator("joydriver.learn", text=text, icon="REC",
                             depress=m.learning or m.learning2)
            else:
                row.operator("joydriver.learn",
                             text="Listening..." if m.learning
                             else "Learn Input",
                             icon="REC", depress=m.learning)
            box.prop(s, "auto_name")
            col = box.column()
            _draw_input(col, s, m, True)
            col.separator()
            raw = _rt["raw"].get(key)
            col.label(text="Input: %s" % (
                "--" if raw is None else "%+.3f" % raw))
            outv = _out(src.name, m)
            if m.out_degrees:
                col.label(text="Output: %+.4f rad (%+.2f\u00b0)"
                          % (outv, math.degrees(outv)))
            else:
                col.label(text="Output: %+.4f" % outv)

        iid = _icon_id(m.icon_path)
        if iid:
            box.prop(m, "icon_path", icon_value=iid)
        else:
            box.prop(m, "icon_path")
        err = _icon_error(m.icon_path)
        if err:
            box.label(text=err, icon="ERROR" if "..." not in err else "TIME")
        box.separator()
        box.label(text='Manual driver: ID type Text "%s"' % _CARRIER_NAME)
        row = box.row()
        row.label(text="Path: " + _driver_path(m.name))
        row.operator("joydriver.copy_path", text="", icon="COPYDOWN")


class JOYDRIVER_MT_mapping_add(Menu):
    bl_idname = "JOYDRIVER_MT_mapping_add"
    bl_label = "Add Mapping"

    def draw(self, context):
        from .visual import _ADD_KINDS, _ADD_MENUS
        lay = self.layout
        lay.operator("joydriver.mapping_add", text="Empty Input").kind = ""
        for title, icon, kinds in _ADD_MENUS:
            lay.separator()
            lay.label(text=title, icon=icon)
            for k in kinds:
                if k is None:
                    lay.separator()
                    continue
                lay.operator("joydriver.mapping_add",
                             text=_ADD_KINDS[k][0]).kind = k
        from . import api
        for ident, title, icon in api.menus():
            lay.separator()
            lay.menu(ident, text=title, icon=icon)


class JOYDRIVER_PT_actions(Panel):
    bl_label = "Command Mappings"
    bl_idname = "JOYDRIVER_PT_actions"

    @classmethod
    def poll(cls, context):
        return _advanced()
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 3
    bl_options = {"DEFAULT_CLOSED"}

    @_guarded("a BlendJoy panel header")
    def draw_header(self, context):
        self.layout.prop(_cfg(context.scene), "command_maps_on", text="")

    @_guarded("a BlendJoy panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = _cfg(context.scene)
        layout.active = s.command_maps_on

        layout.operator("joydriver.key_driven", icon="KEY_HLT")
        mdata = s
        if _src(context.scene).linked:
            mdata = _linked_state(context.scene, _src(context.scene).coll) or s
        layout.prop(mdata, "drivers_muted", toggle=True,
                    text="Drivers Muted: keyframes play"
                    if mdata.drivers_muted else "Mute Drivers (to play keyframes)",
                    icon="MUTE_IPO_OFF" if mdata.drivers_muted
                    else "MUTE_IPO_ON")
        for rowdef in (
                (("REVERSE", "Reverse", "PLAY_REVERSE", 0),
                 ("STOP", "Stop", "SNAP_FACE", 0),
                 ("PLAY", "Play", "PLAY", 0),
                 ("MUTE", "Mute", "MUTE_IPO_ON", 0)),
                (("STEP", "Jump-", "FRAME_PREV", -10),
                 ("JUMP", "Jump to frame", "TIME", 0),
                 ("STEP", "Jump +", "FRAME_NEXT", 10),
                 ("CAMERA", "Camera", "CAMERA_DATA", 0)),
                (("PYTHON", "Python", "SCRIPT", 0),
                 ("SCRUB", "Scrub", "ARROW_LEFTRIGHT", 0),
                 ("KEY", "Key Button", "ADD", 0),
                 ("KEYCAM", "Key Camera", "OUTLINER_OB_CAMERA", 0))):
            row = layout.row(align=True)
            for kind, text, icon, frames in rowdef:
                op = row.operator("joydriver.action_add", text=text,
                                  icon=icon)
                op.kind = kind
                if kind == "STEP":
                    op.frames = frames
        layout.label(text="Mute a bank or Mute Inactive Banks: Banks section."
                     "  One mapping: speaker in its list row.")
        if _rt["act_msg"]:
            layout.label(text=_rt["act_msg"], icon="INFO")
        if not s.actions:
            layout.label(text="Add one, then press a button or hat")
        adata = s                       # where the selected row is kept
        if _src(context.scene).linked:
            adata = _linked_state(context.scene,
                                  _src(context.scene).coll) or s
        if s.actions:
            row = layout.row()
            row.template_list("JOYDRIVER_UL_actions", "", s, "actions",
                              adata, "active_action", rows=4)
            col = row.column(align=True)
            col.operator("joydriver.action_remove", icon="REMOVE",
                         text="").index = min(adata.active_action,
                                              len(s.actions) - 1)
            col.operator("joydriver.action_duplicate", icon="DUPLICATE",
                         text="")
            col.separator()
            for direction, ic in (("TOP", "TRIA_UP_BAR"), ("UP", "TRIA_UP"),
                                  ("DOWN", "TRIA_DOWN"),
                                  ("BOTTOM", "TRIA_DOWN_BAR")):
                col.operator("joydriver.action_move", icon=ic,
                             text="").direction = direction
        sel = min(adata.active_action, len(s.actions) - 1)
        if s.actions:
            i = sel
            a = s.actions[i]
            box = layout.box()
            what, who = _action_text(s, a)
            row = box.row(align=True)
            if a.learning2:
                row.label(text="Press the second button...", icon="REC")
            elif a.learning:
                row.label(text="Press a button or hat...", icon="REC")
            else:
                row.label(text=what + "   (%s)" % who)
            if a.kind != "SCRUB":
                op = row.operator("joydriver.action_learn", text="Learn",
                                  depress=a.learning)
                op.index = i
                if a.input == "BUTTON_PAIR":
                    op = row.operator("joydriver.action_learn",
                                      text="Learn 2", depress=a.learning2)
                    op.index, op.second = i, True
            col = box.column()
            if a.kind != "SCRUB":
                col.use_property_split = False
                vcol = col.column()
                vcol.active = not a.virtual
                row = vcol.row(align=True)
                row.prop(a, "input", text="")
                row.prop(a, "alias", text="", placeholder="Input alias")
                row = vcol.row(align=True)
                row.prop(a, "device")
                row.prop(a, "index", text="Button 1"
                         if a.input == "BUTTON_PAIR" else "Index")
                if a.input == "BUTTON_PAIR":
                    row = vcol.row(align=True)
                    row.prop(a, "device2")
                    row.prop(a, "index2", text="Button 2")
                col.use_property_split = True
                col.prop_search(a, "virtual", s, "mappings",
                                text="Virtual Button")
                vm = s.mappings.get(a.virtual) if a.virtual else None
                if vm is not None and vm.source == "BUTTON_SET":
                    col.prop(a, "virtual_cell")
                elif a.virtual and (vm is None or not vm.virtual):
                    col.label(text="Pick a mapping marked Virtual",
                              icon="ERROR")
            col.use_property_split = True
            col.prop(a, "kind")
            if (a.kind in ("PLAY", "REVERSE", "STEP", "CAMERA")
                    and (a.input in ("HAT_X", "HAT_Y", "BUTTON_PAIR")
                         or a.virtual)):
                col.label(text="Two-way input: the other way does the "
                          "opposite (Play/Reverse, Jump +/-, Next/Previous)",
                          icon="INFO")
            if a.kind == "SCRUB":
                col.prop_search(a, "scrub_mapping", s, "mappings")
                sm = s.mappings.get(a.scrub_mapping)
                if sm is None:
                    col.label(text="Pick an encoder, a Speed-mode input or "
                              "an Absolute axis", icon="INFO")
                elif sm.source == "ENCODER":
                    col.prop(a, "scrub_frames")
                elif _mode_of(sm) == "RATE":
                    col.prop(a, "scrub_speed")
                else:
                    col.label(text="Absolute: position spans the frame "
                              "range")
                col.prop(a, "scrub_wrap")
            elif a.kind == "JUMP":
                col.prop(a, "jump_name")
                col.prop(a, "jump_timecode")
                row = col.row()
                row.template_list("JOYDRIVER_UL_jump_frames", "", a,
                                  "jump_frames", a, "jump_row", rows=3)
                bc = row.column(align=True)
                bc.operator("joydriver.jump_remove", icon="REMOVE",
                            text="").index = i
                col.operator("joydriver.jump_add", icon="TIME",
                             text="Add Current Timecode" if a.jump_timecode
                             else "Add Current Frame").index = i
                if a.input != "BUTTON" and not a.virtual:
                    col.label(text="Hat: positive goes to the next, "
                              "negative to the previous", icon="INFO")
                else:
                    col.prop(a, "jump_reverse")
                col.prop(a, "jump_wrap")
            elif a.kind == "PYTHON":
                col.prop(a, "py_mode", expand=True)
                if a.py_mode == "TEXT":
                    col.prop(a, "py_text")
                else:
                    col.prop(a, "py_line")
                if _rt["py_ok"]:
                    row = col.row()
                    row.label(text="Python commands are allowed", icon="UNLOCKED")
                    row.operator("joydriver.python_allow", text="Stop",
                                 ).allow = False
                else:
                    col.label(text="Runs code stored in this file: allow it "
                              "only for files you trust", icon="ERROR")
                    col.operator("joydriver.python_allow", icon="LOCKED")
            elif a.kind == "KEYCAM":
                col.label(text="Binds the scene camera to a marker at the "
                          "current frame", icon="INFO")
            elif a.kind == "CAMERA":
                col.prop(a, "camera_mode")
                col.prop(a, "camera_select")
                col.prop(a, "camera_view")
                col.prop(a, "camera_marker")
                if a.camera_mode == "PICK":
                    cams = [o for o in bpy.data.objects
                            if o.type == "CAMERA"]
                    col.prop_search(a, "camera_object", bpy.data,
                                    "objects", text="Object")
                    if not any(o.name == a.camera_object for o in cams):
                        col.label(text="Pick a camera object", icon="ERROR")
            if a.kind == "KEY":
                col.prop(a, "advance")
                col.prop(a, "rec_enabled")
                if a.rec_enabled:
                    col.prop(a, "long_time")
                    col.prop(a, "rec_min_change")
                    col.prop(a, "rec_interval")
                    rec = _rt["rec"]
                    armed = (rec is not None and rec["idx"] == i
                             and rec["scene"] == _src(context.scene).name)
                    op = col.operator(
                        "joydriver.record_toggle",
                        text="Recording (click to stop)" if armed
                        else "Record While Playing",
                        icon="REC" if armed else "RADIOBUT_OFF",
                        depress=armed)
                    op.index = i
            elif a.kind == "MUTE":
                col.prop(a, "mute_target")
                if a.mute_target == "BANK":
                    col.prop(a, "mute_bank")
                    _bank_hint(col, s, a.mute_bank)
                elif a.mute_target == "MAPPING":
                    col.prop_search(a, "mute_mapping", s, "mappings")
            elif a.kind == "STEP":
                col.prop(a, "frames")
                col.prop(a, "repeat")
            _draw_banks_box(box, s, a, i, "joydriver.action_banks",
                            "JOYDRIVER_UL_action_banks",
                            "All banks are active now: every command "
                            "works. Pick a bank to apply these.")


class JOYDRIVER_UL_viewmaps(UIList):
    """The viewport mappings: what moves, how, and what drives it."""

    @_guarded("the viewport mappings list")
    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index):
        from .viewmaps import input_text, what_text
        row = layout.row(align=True)
        b = _abank(data)
        row.active = item.enabled and is_on(item.banks_off, b)
        if item.learning or item.learning2:
            row.label(text="Listening...", icon="REC")
            return
        row.label(text=what_text(item),
                  icon={"ORBIT": "ORIENTATION_GIMBAL", "PAN": "VIEW_PAN",
                        "OBJECT": "OBJECT_DATA", "ZOOM": "VIEW_ZOOM"}.get(item.transform, "DRIVER"))
        row.label(text={"SPEED": "Speed", "INCREMENT": "Step",
                        "ABSOLUTE": "Absolute"}[item.mode])
        row.label(text=input_text(data, item))
        tag = bank_tag(item.banks_off, min(128, data.bank_count))
        if tag:
            sub = row.row(align=True)
            sub.scale_x = 0.6
            sub.label(text=tag)
        if item.hold_on:
            sub = row.row(align=True)
            sub.scale_x = 0.5
            sub.label(text="", icon="HAND")
        op = row.operator("joydriver.vis_place", text="", emboss=False,
                          icon="PIVOT_CURSOR")
        op.what, op.index = "VIEWMAP", index


class JOYDRIVER_PT_viewmaps(Panel):
    bl_label = "Viewport Mappings"
    bl_idname = "JOYDRIVER_PT_viewmaps"

    @classmethod
    def poll(cls, context):
        return _advanced()
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 4
    bl_options = {"DEFAULT_CLOSED"}

    @_guarded("a BlendJoy panel header")
    def draw_header(self, context):
        self.layout.prop(_cfg(context.scene), "view_maps_on", text="")

    @_guarded("a BlendJoy panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = _cfg(context.scene)
        layout.active = s.view_maps_on
        row = layout.row(align=True)
        for kind, axis, text, icon in (
                ("ORBIT", "Z", "Turn", "ORIENTATION_GIMBAL"),
                ("ORBIT", "X", "Tilt", "ORIENTATION_GIMBAL"),
                ("PAN", "X", "Pan X", "VIEW_PAN"),
                ("PAN", "Y", "Pan Y", "VIEW_PAN"),
                ("ZOOM", "Z", "Zoom", "VIEW_ZOOM"),
                ("OBJECT", "X", "Object", "OBJECT_DATA")):
            op = row.operator("joydriver.viewmap_add", text=text, icon=icon)
            op.transform, op.axis = kind, axis
        adata = s
        if _src(context.scene).linked:
            adata = _linked_state(context.scene,
                                  _src(context.scene).coll) or s
        if not s.viewmaps:
            layout.label(text="Add one, then move an axis or hat, or "
                         "press a button")
            return
        row = layout.row()
        row.template_list("JOYDRIVER_UL_viewmaps", "", s, "viewmaps",
                          adata, "active_viewmap", rows=4)
        col = row.column(align=True)
        sel = min(adata.active_viewmap, len(s.viewmaps) - 1)
        col.operator("joydriver.viewmap_remove", icon="REMOVE",
                     text="").index = sel
        col.operator("joydriver.viewmap_duplicate", icon="DUPLICATE",
                     text="")
        col.separator()
        for direction, ic in (("TOP", "TRIA_UP_BAR"), ("UP", "TRIA_UP"),
                              ("DOWN", "TRIA_DOWN"),
                              ("BOTTOM", "TRIA_DOWN_BAR")):
            col.operator("joydriver.viewmap_move", icon=ic,
                         text="").direction = direction
        v = s.viewmaps[sel]
        box = layout.box()
        row = box.row(align=True)
        row.prop(v, "enabled", text="")
        row.prop(v, "transform", text="")
        if v.transform in ("ORBIT", "PAN"):
            row.prop(v, "axis", text="")
        row.prop(v, "mode", text="")
        col = box.column()
        col.use_property_split = True
        col.prop(v, "source")
        if v.source == "MAPPING":
            col.prop_search(v, "mapping", s, "mappings")
            if v.mapping and s.mappings.get(v.mapping) is None:
                col.label(text="No mapping with that name", icon="ERROR")
        else:
            row = col.row(align=True)
            if v.learning or v.learning2:
                row.label(text="Press a button" if v.learning2
                          else "Move the input...", icon="REC")
            op = row.operator("joydriver.viewmap_learn", text="Learn",
                              depress=v.learning)
            op.index, op.side = sel, "1"
            if v.source == "BUTTON_PAIR":
                op = row.operator("joydriver.viewmap_learn",
                                  text="Learn Second", depress=v.learning2)
                op.index, op.side = sel, "2"
            row = col.row(align=True)
            row.prop(v, "device")
            row.prop(v, "index", text="Button +" if v.source == "BUTTON_PAIR"
                     else "Index")
            if v.source == "BUTTON_PAIR":
                row = col.row(align=True)
                row.prop(v, "device2")
                row.prop(v, "index2", text="Button -")
            elif v.source == "AXIS":
                col.prop(v, "trigger")
        col.separator()
        if v.transform == "OBJECT":
            col.prop(v, "obj_target", expand=True)
            grid = col.grid_flow(row_major=True, columns=4, align=True,
                                 even_columns=True)
            grid.label(text="")
            for name in ("Loc", "Rot", "Scale"):
                grid.label(text=name)
            for r, axn in enumerate("XYZ"):
                grid.label(text=axn)
                for c in range(3):
                    grid.prop(v, "obj_chan", index=r * 3 + c, text="",
                              toggle=True,
                              icon="CHECKBOX_HLT" if v.obj_chan[r * 3 + c]
                              else "CHECKBOX_DEHLT")
            used = [any(v.obj_chan[r * 3 + c] for r in range(3))
                    for c in range(3)]
            if v.mode == "SPEED":
                col.prop(v, "deadzone")
            for c, name in enumerate(("Location", "Rotation", "Scale")):
                if not used[c]:
                    continue
                if v.mode == "SPEED":
                    col.prop(v, "obj_speed", index=c, text=name + " Speed")
                elif v.mode == "INCREMENT":
                    col.prop(v, "obj_step", index=c, text=name + " Step")
                else:
                    r2 = col.row(align=True)
                    r2.prop(v, "obj_min", index=c, text=name + " Min")
                    r2.prop(v, "obj_max", index=c, text="Max")
            if v.mode == "INCREMENT":
                col.prop(v, "repeat")
        elif v.mode == "SPEED":
            col.prop(v, "speed")
            col.prop(v, "deadzone")
        elif v.mode == "INCREMENT":
            col.prop(v, "step")
            col.prop(v, "repeat")
        else:
            col.prop(v, "range_min")
            col.prop(v, "range_max")
            if v.transform == "PAN":
                col.label(text="Absolute Pan uses world X / Y / Z",
                          icon="INFO")
        col.prop(v, "invert")
        col.separator()
        row = col.row(align=True)
        row.prop(v, "hold_on", text="Hold Button", toggle=True, icon="HAND")
        if v.hold_on:
            if v.hold_learning:
                row.label(text="Press the Hold button...", icon="REC")
            elif v.hold_mapping:
                row.prop_search(v, "hold_mapping", s, "mappings", text="")
            elif v.hold_index:
                row.label(text="Dev%d  Button %d" % (v.hold_device,
                                                      v.hold_index))
            else:
                row.label(text="No Hold button yet", icon="INFO")
            op = row.operator("joydriver.viewmap_learn", text="Learn",
                              depress=v.hold_learning)
            op.index, op.side = sel, "HOLD"
            if not v.hold_mapping:
                row.prop_search(v, "hold_mapping", s, "mappings", text="",
                                icon="MOUSE_LMB")
        _draw_banks_box(box, s, v, sel, "joydriver.viewmap_banks",
                        "JOYDRIVER_UL_viewmap_banks",
                        "All banks are active now: every mapping works. "
                        "Pick a bank to apply these.")


class JOYDRIVER_PT_profiles(Panel):
    bl_label = "Controller Profiles"
    bl_idname = "JOYDRIVER_PT_profiles"

    @classmethod
    def poll(cls, context):
        return _advanced()
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 5

    @_guarded("a BlendJoy panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = _cfg(context.scene)
        col = layout.column()
        col.prop(s, "profile_device")
        row = col.row(align=True)
        row.prop(s, "profile_pick")
        row.operator("joydriver.profile_load", text="", icon="IMPORT")
        row.operator("joydriver.profile_set_auto", text="", icon="PINNED",
                     depress=_profile_is_auto(s.profile_pick))
        row.operator("joydriver.profile_delete", text="", icon="TRASH")
        col.prop(s, "profile_all")
        col.prop(s, "auto_load")
        if _rt["auto_msg"]:
            col.label(text=_rt["auto_msg"], icon="INFO")
        col.separator()
        row = col.row(align=True)
        row.prop(s, "profile_name")
        row.operator("joydriver.profile_save", text="", icon="EXPORT")
        layout.operator("joydriver.profile_open_folder",
                        icon="FILE_FOLDER")
        layout.separator()
        layout.label(text="Presets")
        col = layout.column()
        row = col.row(align=True)
        row.prop(s, "preset_pick")
        row.operator("joydriver.preset_load", text="", icon="IMPORT")
        row.operator("joydriver.preset_delete", text="", icon="TRASH")
        row = col.row(align=True)
        row.prop(s, "preset_name")
        row.operator("joydriver.preset_save", text="", icon="EXPORT")
        col.prop(s, "preset_overwrite")
        layout.operator("joydriver.profile_open_folder",
                        text="Open Presets Folder",
                        icon="FILE_FOLDER").presets = True


def _draw_stats(layout, s):
    """Performance Stats: a collapsible part of the Live Monitor."""
    if hasattr(layout, "panel"):
        header, body = layout.panel("joydriver_stats", default_closed=True)
    else:                                       # very old Blender
        header, body = layout.row(), layout.box()
    header.prop(s, "show_stats", text="Performance Stats")
    if body is None:
        return
    layout = body
    if not s.show_stats:
        layout.label(text="Tick the box above to show timings")
        return
    layout.prop(s, "update_method")
    r = _rt["stat_report"]
    if not s.enabled or r is None:
        layout.label(text="Enable polling and move the stick...")
        return
    col = layout.column(align=True)
    col.label(text="Poll loop (plugin cost)")
    col.label(text="   work per tick: %.2f ms avg, %.2f ms max" % (
        r["tick_avg"], r["tick_max"]))
    col.separator()
    col.label(text="Timer cadence (Blender cost)")
    col.label(text="   wanted every %.1f ms" % r["want"])
    col.label(text="   actual: %.1f ms avg, %.1f ms worst" % (
        r["gap_avg"], r["gap_max"]))
    col.separator()
    col.label(text="Activity")
    col.label(text="   ticks/s: %.0f   value writes/s: %.0f   "
                   "viewport redraws/s: %.0f" % (
                       r["rate"], r["writes"], r["tags"]))
    if r.get("eval_n"):
        col.separator()
        col.label(text="Dependency graph evaluation")
        col.label(text="   %.2f ms avg, %.2f ms worst (%d/s)" % (
            r["eval_avg"], r["eval_max"], r["eval_n"]))
    col.separator()
    col.label(text="Drawing")
    col.label(text="   viewport draws/s: %.0f   longest gap: %.0f ms" % (
        r["vp_draws"], r["vp_gap_max"]))
    col.label(text="   main panel code: %.2f ms avg, %.2f ms worst "
                   "(%.0f draws/s)" % (
                       r["panel_avg"], r["panel_max"], r["panel_n"]))
    late = r["gap_avg"] - r["want"]
    if r["tick_avg"] > 0.3 * r["want"]:
        msg = "Verdict: the poll loop itself is heavy"
    elif late > 0.5 * r["want"]:
        msg = "Verdict: Blender is busy between ticks (scene/redraw cost)"
    else:
        msg = "Verdict: plugin and timer look healthy"
    layout.label(text=msg, icon="INFO")


class JOYDRIVER_PT_monitor(Panel):
    bl_label = "Live Monitor"
    bl_idname = "JOYDRIVER_PT_monitor"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 6

    @_guarded("a BlendJoy panel header")
    def draw_header(self, context):
        # Header checkbox: switch off to stop the continuous redraws.
        self.layout.prop(context.scene.joydriver, "live_ui", text="")

    @_guarded("a BlendJoy panel")
    def draw(self, context):
        layout = self.layout
        s = context.scene.joydriver
        if not s.live_ui:
            layout.label(text="Live updating is off (tick the box above)")
        elif not _rt["joys"]:
            layout.label(text="No devices detected")
        else:
            for i, j in _rt["joys"].items():
                try:
                    layout.label(text="Device %d  (%s)" % (i, _nick_for(s, i)))
                    flow = layout.grid_flow(row_major=True, columns=2,
                                            even_columns=True, align=True)
                    if hasattr(j, "monitor_axes"):
                        for a in j.monitor_axes():
                            flow.label(text="%s  %+.2f" % (
                                j.axis_name(a), j.get_axis(a)))
                    else:
                        for a in range(j.get_numaxes()):
                            flow.label(text="A%d  %+.2f" % (a + 1,
                                                            j.get_axis(a)))
                    pressed = []
                    for b in range(j.get_numbuttons()):
                        if j.get_button(b):
                            nm = j.button_name(b) if hasattr(
                                j, "button_name") else ""
                            pressed.append("%d (%s)" % (b + 1, nm) if nm
                                           else str(b + 1))
                    layout.label(text="Buttons: " + (", ".join(pressed) or "-"))
                    for h in range(j.get_numhats()):
                        layout.label(text="Hat %d: %s" % (h + 1, j.get_hat(h)))
                except Exception:  # noqa: BLE001
                    pass
        layout.separator()
        _draw_stats(layout, s)
