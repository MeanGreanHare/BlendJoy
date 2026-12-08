# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: panels and lists."""

import math
import sys
import time

import bpy
from bpy.types import Panel, UIList

from . import linuxinput, midiinput
from .common import (_CARRIER_NAME, _bank_color, _bank_entry, _bank_name,
                     _abank, _cfg, _coll_by_key, _configured_collections,
                     _draw_all_row, _is_linked_owner, _linked_state, _rt, _scope,
                     _shown_bank, _src,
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
                  "MULTIPLY": "x", "MIN": "min", "MAX": "max"}
_SRC_SHORT = {"AXIS": "Axis", "BUTTON": "Btn", "HAT_X": "HatX",
              "HAT_Y": "HatY", "WAVE": "Wave", "BUTTON_PAIR": "Pair",
              "ENCODER": "Enc", "BUTTON_SET": "Set"}


_VIRT_NAME = {"BUTTON": "Btn", "AXIS": "Axis", "HAT_X": "Hat",
              "HAT_Y": "Hat", "WAVE": "Wave", "BUTTON_PAIR": "Pair",
              "ENCODER": "Enc", "BUTTON_SET": "Set"}


def _short_input(sub):
    if sub.source == "WAVE":
        return "Wave"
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
                     icon="MUTE_IPO_ON" if item.muted else "MUTE_IPO_OFF"
                     ).bank = b
        row.prop(item, "lock", text="", emboss=False,
                 icon="LOCKED" if item.lock else "UNLOCKED")
        row.operator("joydriver.bank_duplicate", text="",
                     icon="DUPLICATE").bank = b

    def filter_items(self, context, data, propname):
        n = len(getattr(data, propname))
        keep = max(1, data.bank_count)
        flags = [self.bitflag_filter_item if i < keep else 0 for i in range(n)]
        return flags, []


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
                     icon="MUTE_IPO_ON" if cfg.drivers_muted
                     else "MUTE_IPO_OFF")


class JOYDRIVER_UL_mappings(UIList):
    @_guarded("the mapping list", ([], []))
    def filter_items(self, context, data, propname):
        """Hide mappings that don't match the device filter, and apply the
        list's own name filter on top."""
        from bpy.types import UI_UL_list
        items = getattr(data, propname)
        try:
            f = data.device_filter
        except Exception:  # noqa: BLE001
            f = "ALL"           # a stale dynamic-enum value reads as an error
        if f in ("", "ALL") and not self.filter_name:
            return [], []           # no filtering: skip the per-row work
        flags = [self.bitflag_filter_item if _matches_filter(m, f) else 0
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
                    for t in _TR_TAGS))):
            row.label(text="Listening...", icon="REC")
        else:
            tag = ""
            if item.bank:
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
            elif item.source == "WAVE":
                row.label(text="%sWave %.2f Hz" % (tag, item.wave_freq))
            elif item.source == "BUTTON_SET":
                row.label(text="%sButton Set x%d" % (tag, len(item.bset)))
            elif (item.source not in ("WAVE", "MULTI", "BUTTON_SET")
                  and (item.device < 1 or item.index < 1)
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
        row.label(text="" if item.source == "TRANSFORM"
                  else "%+.3f" % _out(_scope(item.id_data), item))
        row.prop(item, "muted", text="", emboss=False,
                 icon="MUTE_IPO_ON" if item.muted else "MUTE_IPO_OFF")


def _draw_tr7(box, src, s, m, key):
    """The settings of a 7-Axis Transform: one block per channel."""
    col = box.column()
    col.prop(m, "bank_pick")
    col.prop(s, "auto_name")
    col.label(text="Select its element in the controller view and drag the "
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
        c = b.column()
        c.use_property_split = True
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
    if m.source == "WAVE":
        # Device and Index only matter when a button starts the wave, so
        # they are greyed otherwise.
        btn = col.column()
        btn.active = m.wave_gate != "ALWAYS"
        btn.prop(m, "device")
        btn.prop(m, "index")
        if top:
            col.prop(m, "bank_pick")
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
            col.prop(m, "bank_pick")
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
            col.prop(m, "bank_pick")
            if m.source not in ("BUTTON_PAIR", "ENCODER"):
                col.prop(m, "adv_input")
            if m.adv_input and m.source not in ("BUTTON_PAIR", "ENCODER"):
                adv = col.box().column(align=True)
                adv.prop(m, "combine")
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


def _draw_banks(layout, s, ss=None, sc=None):
    """Bank selection with a mute toggle under each bank, Mute Inactive
    Banks, pickup and the bank switch buttons. A collapsible section drawn
    inside the main panel, directly above the mapping list."""
    owner = (ss.config_source if ss is not None and ss.config_source
             else "Scene")
    if hasattr(layout, "panel"):
        header, body = layout.panel("joydriver_banks", default_closed=True)
    else:                                       # very old Blender
        header, body = layout.row(), layout.box()
    ab = _abank(s)
    e = _bank_entry(s, ab) if ab > 0 else None
    bname = ("All banks" if ab <= 0 else
             (e.name.strip() if e is not None and e.name.strip()
              else "Bank %d" % ab))
    header.label(text="Configurations and Banks  (%s: %s)" % (owner, bname),
                 icon="MOD_ARRAY")
    if body is None:
        return
    body.use_property_split = True
    body.use_property_decorate = False
    if ss is not None:
        if hasattr(body, "panel"):
            h2, b2 = body.panel("joydriver_collections", default_closed=False)
        else:
            h2, b2 = body.row(), body.box()
        h2.label(text="Collections", icon="OUTLINER_COLLECTION")
        if b2 is not None:
            row = b2.row()
            row.template_list("JOYDRIVER_UL_configs", "", ss, "config_items",
                              ss, "config_index", rows=3)
            col = row.column(align=True)
            col.operator("joydriver.config_add", text="", icon="ADD")
            col.operator("joydriver.config_remove", text="", icon="REMOVE")
            col.operator("joydriver.config_copy", text="", icon="DUPLICATE")
            r2 = b2.row(align=True)
            r2.operator("joydriver.config_copy", icon="DUPLICATE")
            r2.operator("joydriver.config_inspect", text="Inspect",
                        icon="VIEWZOOM")
            if ss.config_source:
                b2.operator("joydriver.config_adopt", icon="DRIVER")
            b2.prop(ss, "sync_outliner")
            if ss.config_source:
                b2.prop(s, "restrict_to_collection")
            if _configured_collections(sc):
                b2.prop(ss, "mute_other_configs",
                        text="Mute all but the one chosen above")
        if hasattr(body, "panel"):
            h3, body = body.panel("joydriver_bank_list", default_closed=False)
        else:
            h3, body = body.row(), body.box()
        h3.label(text="Banks")
        if body is None:
            return
        body.use_property_split = True
        body.use_property_decorate = False
    body.prop(s, "bank_count")
    _draw_all_row(body, s)
    body.template_list("JOYDRIVER_UL_banks", "", s, "bank_info", s,
                       "bank_list_index", rows=6)
    body.label(text="Color and name each bank; the dot selects it, the "
                    "speaker mutes its drivers")
    body.prop(s, "mute_inactive_banks")
    body.prop(s, "pickup")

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
                box.label(text="%d mapping(s), %d bank(s), %d view element(s)"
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

        col = layout.column()
        col.prop(ss, "rate")
        col.prop(ss, "min_change")
        col.prop(ss, "force_update")


        try:
            _draw_banks(layout, s, ss, sc)
        except Exception as ex:  # noqa: BLE001
            layout.label(text="Banks could not be drawn: %s" % ex, icon="ERROR")

        # Mapping list
        if s.mappings:
            layout.prop(s, "device_filter")
        layout.label(text="Mappings")
        adata = s                       # where the selected row is kept
        if src.linked:
            adata = _linked_state(sc, src.coll) or s
        row = layout.row()
        row.template_list("JOYDRIVER_UL_mappings", "", s, "mappings",
                          adata, "active_index", rows=4)
        col = row.column(align=True)
        col.enabled = not _src(sc).linked       # linked: no add/remove/move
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
            layout.label(text="Add a mapping, or right-click a property")
            layout.label(text="and choose 'Drive with New Joystick Input'.")
            return

        m = s.mappings[min(adata.active_index, len(s.mappings) - 1)]
        key = (src.name, m.name)

        box = layout.box()
        box.prop(m, "source")           # on top, right above Learn Input
        if m.source == "TRANSFORM":
            _draw_tr7(box, src, s, m, key)
        elif m.source == "MULTI":
            col = box.column()
            col.prop(m, "combine")
            col.prop(m, "bank_pick")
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


class JOYDRIVER_PT_actions(Panel):
    bl_label = "Actions"
    bl_idname = "JOYDRIVER_PT_actions"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 1
    bl_options = {"DEFAULT_CLOSED"}

    @_guarded("a BlendJoy panel")
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = _cfg(context.scene)

        layout.operator("joydriver.key_driven", icon="KEY_HLT")
        mdata = s
        if _src(context.scene).linked:
            mdata = _linked_state(context.scene, _src(context.scene).coll) or s
        layout.prop(mdata, "drivers_muted", toggle=True,
                    text="Drivers Muted: keyframes play"
                    if mdata.drivers_muted else "Mute Drivers (to play keyframes)",
                    icon="MUTE_IPO_ON" if mdata.drivers_muted
                    else "MUTE_IPO_OFF")
        row = layout.row(align=True)
        op = row.operator("joydriver.action_add", text="Key Button",
                          icon="ADD")
        op.kind = "KEY"
        op = row.operator("joydriver.action_add", text="Jump +",
                          icon="FRAME_NEXT")
        op.kind, op.frames = "STEP", 10
        op = row.operator("joydriver.action_add", text="Jump -",
                          icon="FRAME_PREV")
        op.kind, op.frames = "STEP", -10
        op = row.operator("joydriver.action_add", text="Mute",
                          icon="MUTE_IPO_ON")
        op.kind = "MUTE"
        layout.label(text="Mute a bank or Mute Inactive Banks: Banks section."
                     "  One mapping: speaker in its list row.")
        if _rt["act_msg"]:
            layout.label(text=_rt["act_msg"], icon="INFO")
        if not s.actions:
            layout.label(text="Add one, then press a button or hat")
        sel = _rt["act_sel"].get(_src(context.scene).name, 0)
        if not 0 <= sel < len(s.actions):
            sel = 0
        for i, a in enumerate(s.actions):
            box = layout.box()
            what = ("Keyframe values" if a.kind == "KEY"
                    else "Jump %+d frames" % a.frames
                    if a.kind == "STEP"
                    else "Mute %s" % _bank_name(s, a.mute_bank)
                    if a.mute_target == "BANK"
                    else "Mute %s" % (a.mute_mapping or "mapping")
                    if a.mute_target == "MAPPING"
                    else "Mute all drivers")
            who = a.alias or "Dev%d %s %d" % (
                a.device, "Btn" if a.input == "BUTTON" else
                a.input.replace("_", " ").title(), a.index)
            if i != sel:                    # folded: just type and alias
                op = box.row().operator(
                    "joydriver.action_select", emboss=False,
                    text=what + "   (%s)" % who)
                op.index = i
                continue
            row = box.row(align=True)
            if a.learning:
                row.label(text="Press a button or hat...", icon="REC")
            else:
                row.label(text=what + "   (%s)" % who)
            op = row.operator("joydriver.action_learn", text="Learn",
                              depress=a.learning)
            op.index = i
            op = row.operator("joydriver.action_remove", text="", icon="X")
            op.index = i
            col = box.column()
            col.use_property_split = False
            row = col.row(align=True)
            row.prop(a, "input", text="")
            row.prop(a, "alias", text="", placeholder="Input alias")
            row = col.row(align=True)
            row.prop(a, "device")
            row.prop(a, "index")
            col.use_property_split = True
            col.prop(a, "kind")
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


class JOYDRIVER_PT_profiles(Panel):
    bl_label = "Controller Profiles"
    bl_idname = "JOYDRIVER_PT_profiles"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"
    bl_parent_id = "JOYDRIVER_PT_main"
    bl_order = 2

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
    bl_order = 3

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
