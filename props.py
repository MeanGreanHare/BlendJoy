# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: property groups and their update callbacks."""

import re
import bpy
from bpy.props import (
    BoolProperty,
    BoolVectorProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import PropertyGroup

from .common import (
    _carrier,
    _select_in_outliner,
    _sources,
    _default_range,
    _bank_name,
    _eff_source,
    _rewrite_driver_paths,
    _src_of,
    _rt,
)
from .common import (_advanced, _guarded, _mapping_devices,
                     _pad_items, _redraw_ui)
from .icons import _icon_reset
from .visimages import _vis_fix_update, _vis_image_update, _vis_touch
from .nicknames import DEFAULT_FORMAT, _clean, _remember
from .keying import _apply_mutes
from .profiles import (_device_items, _joy_info, _preset_items,
                       _profile_items)


_renaming = False


def _name_update(self, context):
    """Keep mapping names unique/safe and fix drivers on rename."""
    global _renaming
    if _renaming:
        return
    sc = _src_of(self.id_data)
    new = self.name.replace('"', "").replace("'", "").strip() or "Input"
    me = self.as_pointer()
    others = {m.name for m in sc.joydriver.mappings if m.as_pointer() != me}
    base, n = new, 1
    while new in others:
        new = "%s.%03d" % (base, n)
        n += 1
    _renaming = True
    try:
        if new != self.name:
            self.name = new
    finally:
        _renaming = False
    old = self.prev_name
    if old and old != new:
        carrier = _carrier(sc)
        if old in carrier:
            carrier[new] = carrier[old]
            del carrier[old]
        if (sc.name, old) in _rt["out"]:
            _rt["out"][(sc.name, new)] = _rt["out"].pop((sc.name, old))
        for tag in ("A", "B") + _TR_TAGS + _COL_EXTRA:
            if (sc.name, old + "#" + tag) in _rt["out"]:
                _rt["out"][(sc.name, new + "#" + tag)] = _rt["out"].pop(
                    (sc.name, old + "#" + tag))
            if (old + "#" + tag) in carrier:
                carrier[new + "#" + tag] = carrier[old + "#" + tag]
                del carrier[old + "#" + tag]
                _rewrite_driver_paths(sc, old + "#" + tag, new + "#" + tag)
        for k in [k for k in _rt["virt_axis"]
                  if k[0] == sc.name and k[1].startswith(old + "#")]:
            _rt["virt_axis"][(sc.name, new + k[1][len(old):])] = \
                _rt["virt_axis"].pop(k)
        _rewrite_driver_paths(sc, old, new)
        for sw in sc.joydriver.bank_switches:
            if sw.virtual == old:
                sw.virtual = new            # a switch follows its button
        for a in sc.joydriver.actions:
            if a.virtual == old:
                a.virtual = new
            if a.scrub_mapping == old:
                a.scrub_mapping = new
    if old and old != new:
        _rewrite_node_refs(sc.joydriver, old, new)
    self.prev_name = new


def _degrees_update(self, context):
    """Switching units: a range still at the default for the old unit moves
    to the default for the new one (-1..1 <-> -90..90). A custom range keeps
    its numbers, now read in the new unit."""
    deg = self.out_degrees
    src = _eff_source(self)
    if (self.out_min, self.out_max) == _default_range(src, not deg):
        self.out_min, self.out_max = _default_range(src, deg)
    # Speed 1/s on -1..1 and 90 deg/s on -90..90 both sweep the range in 2 s.
    if deg and abs(self.rate_speed - 1.0) < 1e-9:
        self.rate_speed = 90.0
    elif not deg and abs(self.rate_speed - 90.0) < 1e-9:
        self.rate_speed = 1.0


def _source_update(self, context):
    """When the kind of input changes (the source, the Advanced Input pair,
    or Learn), move the output range to the new kind's default, but only if
    it was still at the old kind's default. A range the user customised is
    left alone. prev_source holds the previous effective kind."""
    old, new = self.prev_source, _eff_source(self)
    if new == "MULTI" and not self.multi_init:
        self.multi_init = True
        if self.sub_b.index >= 1:
            self.sub_b.index = 2        # a sensible second input to start
    if (self.source in ("BUTTON_PAIR", "ENCODER")
            and self.index >= 1
            and (self.device2, self.index2) == (self.device, self.index)):
        self.device2, self.index2 = self.device, self.index + 1
    if new == "BUTTON_SET" and not len(self.bset):
        _set_sync(self)
    if new == "TRANSFORM" and not self.tr_init:
        _tr_init(self)
    if new in ("LOGIC", "COMPARE", "MATH") and not self.nd_init:
        self.nd_init = True
        if new == "LOGIC":
            self.nd_count = 2 if self.nd_op != "NOT" else 1
        _nd_count_update(self, context)
    if new in ("LOGIC", "COMPARE", "MATH") and not self.nd_auto \
            and re.fullmatch(r"Input([. ]\d+)?", self.name):
        _give_auto_name(self, context)      # still the default name
    elif new in ("LOGIC", "COMPARE", "MATH") and self.nd_auto:
        _nd_rename(self, context)
    if old != new:
        if (self.out_min, self.out_max) == _default_range(
                old, self.out_degrees):
            self.out_min, self.out_max = _default_range(
                new, self.out_degrees)
        self.prev_source = new


_bank_item_cache = []


def _bank_items(self, context):
    """The Bank dropdown: All, then each bank by name. A bank number beyond
    the current bank count stays listed while a mapping uses it."""
    items = [("0", "Bank 0", "Active in every bank", "NONE", 0)]
    try:
        s = self.id_data.joydriver
        count = s.bank_count
    except Exception:  # noqa: BLE001
        s, count = None, 16
    for n in range(1, max(count, self.bank) + 1):
        name = _bank_name(s, n) if s is not None else "Bank %d" % n
        items.append((str(n), name, "Only active while this bank is selected",
                      "NONE", n))
    _bank_item_cache[:] = items             # Blender keeps no copy of the strings
    return items


def _bank_get(self):
    return self.bank


def _bank_set(self, value):
    self.bank = value


def _mutes_update(self, context):
    """Re-apply every mute switch (all, per mapping, per bank) to the
    BlendJoy drivers so keyframes can play back where a driver is muted."""
    _apply_mutes(_src_of(self.id_data))


def _mute_cfgs_update(self, context):
    """The scene's choice of which configuration stays live changed."""
    sc = self.id_data
    for src in _sources([sc]):
        _apply_mutes(src)


_SRC_NUMBER = {"AXIS": 0, "BUTTON": 1, "HAT_X": 2, "HAT_Y": 3, "WAVE": 4,
               "BUTTON_PAIR": 5, "ENCODER": 6, "BUTTON_SET": 7,
               "TRANSFORM": 8, "MULTI": 9, "ANIM": 10, "NUMBER": 11,
               "LIST": 12, "COLOR": 13, "RANDOM": 14,
               "LOGIC": 15, "COMPARE": 16, "MATH": 17, "EXTERNAL": 18, "FRAME": 19,
               "SMOOTH": 20}
_SIMPLE_SOURCES = ("AXIS", "BUTTON", "HAT_X", "HAT_Y")
_source_cache = []


def _source_enum(multi):
    """The Source dropdown. Each kind keeps the number it has always had, so
    saved files still read right. In simple mode only Axis, Button and the
    hats are offered (plus the mapping's current kind, if it is another)."""
    full = [(k, n, d, "", _SRC_NUMBER[k])
            for k, n, d in _source_items(multi)]
    by_num = {it[4]: it for it in full}

    def items(self, context):
        if _advanced() or _rt.get("src_all"):
            out = full
        else:
            try:
                cur = int(self.get("source", 0))
            except (TypeError, ValueError):
                cur = 0
            out = [it for it in full
                   if it[0] in _SIMPLE_SOURCES or it[4] == cur]
        _source_cache[:] = [out]        # Blender needs the list to persist
        return out
    return items


def _source_items(multi):
    items = [
        ("AXIS", "Axis", "Analog axis"),
        ("BUTTON", "Button", "Digital button"),
        ("HAT_X", "Hat X", "POV hat, horizontal"),
        ("HAT_Y", "Hat Y", "POV hat, vertical"),
        ("WAVE", "Wave Generator",
         "Generate a repeating waveform instead of reading an input"),
    ]
    if multi:
        items.append(
            ("BUTTON_PAIR", "Button Pair",
             "Two buttons that act like a hat: one pushes the value "
             "positive, the other negative"))
        items.append(
            ("ENCODER", "Encoder",
             "A rotary encoder: it counts ticks (relative turns) and its "
             "speed. Two buttons, one for each direction"))
        items.append(
            ("BUTTON_SET", "Button Set",
             "Several buttons, each with its own value. Pressing one sets "
             "the output to that button's value"))
        items.append(
            ("TRANSFORM", "7-Axis Transform",
             "Seven channels (scale X/Y, position X/Y, shear X/Y, rotation) "
             "that move, scale, shear and turn a node in the "
             "controller view. Each channel is virtual (dragged with the "
             "node's handles) or reads an axis, hat, button pair or "
             "encoder"))
        items.append(
            ("ANIM", "Animation",
             "Play a Blender action when triggered, started like a wave "
             "generator: always, while a button is held, toggled, or once "
             "per press"))
        items.append(
            ("NUMBER", "Number",
             "A number you type, step with arrows, drag, or change with "
             "any input"))
        items.append(
            ("LIST", "List",
             "A list of choices, each with its own value and name; step "
             "through it with a button or hat"))
        items.append(
            ("COLOR", "Color Picker",
             "A colour (RGB, HSV or HSL) with several outputs, picked in "
             "the controller view or changed with inputs"))
        items.append(
            ("RANDOM", "Random Integer",
             "A whole number picked at random from a range each time it is "
             "triggered: by a click on its node, a mapped input or a "
             "virtual button"))
        items.append(
            ("LOGIC", "Logic Gate",
             "AND, OR, NOT, XOR, NAND, NOR or XNOR of other mappings: "
             "outputs 1 or 0"))
        items.append(
            ("COMPARE", "Comparator",
             "Compare two inputs (>, <, =, \u2265, \u2264, \u2260): "
             "outputs 1 or 0"))
        items.append(
            ("MATH", "Math",
             "Calculate with several inputs (add, multiply, min, max ...) "
             "or with an expression such as A * B + sin(C)"))
        items.append(
            ("EXTERNAL", "Add-on Value",
             "A value another add-on supplies (for example the BlendJoy "
             "Time add-on). Made by that add-on"))
        items.append(
            ("SMOOTH", "Smoothing",
             "Takes one input and, when it changes, brings the output "
             "smoothly to the new value over a time you choose"))
        items.append(
            ("FRAME", "Frame Number",
             "The timeline's frame number, or a count that loops through a "
             "range of your own, up or down, one step per frame"))
        items.append(
            ("MULTI", "Multi-Source",
             "Read two inputs at the same time, each with its own settings, "
             "and combine them"))
    return items


def _input_annotations(multi):
    """The settings of one input. A mapping has them, and so does each half
    (Source A and Source B) of a Multi-Source mapping."""
    return {
        "prev_source": StringProperty(options={"HIDDEN"}, default="AXIS"),
        "link": StringProperty(
            name="Value From Node", default="",
            update=lambda self, context: _redraw_ui(),
            description="Set by connecting a node to this input in the "
                        "controller view: the input then takes that "
                        "node's output value, and its own device and "
                        "index are not used"),
        "device": IntProperty(name="Device", min=0, default=1,
                            description="Device number, from 1 (see the "
                                        "device list). 0 is none: the "
                                        "input reads nothing until you "
                                        "Learn or set it"),
        "source": EnumProperty(
            name="Source", items=_source_enum(multi),
            update=_source_update),
        "index": IntProperty(name="Index", min=0, default=1,
                            description="Axis, button or hat number, from 1. "
                                        "0 is none"),
        "deadzone": FloatProperty(name="Dead Zone", min=0.0, max=0.99, default=0.05,
                                subtype="FACTOR"),
        "invert": BoolProperty(name="Invert", default=False),
        "axis_range": EnumProperty(
            name="Range",
            items=[
                ("FULL", "Full (-1..1)", "Whole axis maps to min..max"),
                ("POSITIVE", "Positive half", "Only the + side, 0..1"),
                ("NEGATIVE", "Negative half", "Only the - side, 0..1"),
            ],
            default="FULL",
        ),
        "trigger": BoolProperty(
            name="Trigger", default=False,
            description=("This axis is a trigger: it rests at -1 and reads "
                         "+1 when pulled all the way. The resting value "
                         "counts as 0, and the pull spans the whole output "
                         "range"),
        ),
        "axis_mode": EnumProperty(
            name="Axis Mode",
            items=[
                ("ABSOLUTE", "Absolute",
                 "The stick position sets the value directly"),
                ("RATE", "Speed",
                 "The stick position sets how fast the value changes. At the "
                 "centre the value stays where it is"),
            ],
            default="ABSOLUTE",
        ),
        "hat_mode": EnumProperty(
            name="Hat Mode",
            items=[
                ("ABSOLUTE", "Absolute",
                 "The hat position sets the value directly"),
                ("RATE", "Speed",
                 "Holding the hat moves the value; releasing it stops"),
                ("INCREMENT", "Increment",
                 "Each press steps the value: one direction adds the Step, "
                 "the other subtracts it, stopping at Output Min / Max"),
                ("ANGLE", "Angle",
                 "Encoders only: the output is the angle the encoder has "
                 "been turned to, 0 up to (not including) 360, and back to "
                 "0 after a full turn"),
            ],
            default="ABSOLUTE",
        ),
        "rate_tap": BoolProperty(
            name="Tap Returns to Origin", default=False,
            description="A short press returns the value to its origin "
                        "instead of moving it. Holding longer than the Tap "
                        "Time moves it at the Speed"),
        "rate_tap_time": FloatProperty(
            name="Tap Time", default=0.25, min=0.05, soft_max=2.0,
            subtype="TIME", unit="TIME",
            description="A press shorter than this counts as a tap"),
        "rate_speed": FloatProperty(
            name="Speed", default=1.0, min=0.0, soft_max=1000.0,
            description="Output units per second at full stick deflection "
                        "(degrees per second if Degrees is on). The value "
                        "stops at Output Min / Max"),
        "button_mode": EnumProperty(
            name="Mode",
            items=[
                # The id MOMENTARY is kept for the "on while held" behavior so
                # saved scenes and profiles keep working; only its label changed.
                ("MOMENTARY", "Hold", "On while held"),
                ("PULSE", "Momentary",
                 "Pressing goes to the maximum, then returns to the minimum "
                 "by itself"),
                ("TOGGLE", "Toggle", "Each press flips on/off"),
                ("STEP", "Increment",
                 "Each press adds the Step to the output until Output Max "
                 "is reached (Output Min when the Step is negative); the "
                 "next press returns it to the start, which is Output Min"),
                ("RATE", "Speed",
                 "Holding the button moves the value at the Speed; releasing "
                 "stops it. Invert moves it the other way"),
            ],
            default="MOMENTARY",
        ),
        "pulse_hold": FloatProperty(
            name="Hold Time", default=0.1, min=0.0, soft_max=5.0,
            subtype="TIME", unit="TIME",
            description="Seconds to stay at the maximum before returning to "
                        "the minimum"),
        "step_amount": FloatProperty(
            name="Step", default=0.1,
            description="Added to the output on each press (degrees if Degrees "
                        "is on). Use a negative step to count down from Output "
                        "Max"),
        "step_limit": FloatProperty(
            name="Limit", default=1.0, options={"HIDDEN"},
            description="Only used to bring older files up to date: the "
                        "Increment range is now Output Min / Max"),
        "step_mig": BoolProperty(default=False, options={"HIDDEN"}),
        "uncapped": BoolProperty(default=False, options={"HIDDEN"}),
        "uncap_min": BoolProperty(
            name="Unlock Output Min", default=False,
            description="Locked: Speed and Increment stay above Output Min. "
                        "Unlocked: there is no lower limit"),
        "uncap_max": BoolProperty(
            name="Unlock Output Max", default=False,
            description="Locked: Speed and Increment stay below Output Max. "
                        "Unlocked: there is no upper limit, and Increment "
                        "counts on without returning to the start"),
        "rest_mig": BoolProperty(default=False, options={"HIDDEN"}),
        "out_max": FloatProperty(name="Output Max", default=1.0),
        "out_rest": FloatProperty(
            name="Output Rest", default=0.0,
            description="The output while a Hold, Momentary or Toggle button "
                        "is off. Output Min is not used for these"),
        "out_min": FloatProperty(name="Output Min", default=-1.0),
        "out_degrees": BoolProperty(
            name="Degrees",
            description="Read Output Min/Max as degrees. The driver still "
                        "receives radians, which is what Blender rotations use",
            default=False, update=_degrees_update),
        "smoothing": FloatProperty(
            name="Smoothing", min=0.0, max=0.99, default=0.0, subtype="FACTOR",
            description="Exponential smoothing per poll (depends on poll rate)",
        ),
        "curve": EnumProperty(
            name="Response Curve",
            items=[
                ("LINEAR", "Linear", "Output follows the input directly"),
                ("SLOW_START", "Slow Start",
                 "Fine control near the centre, speeding up toward the edge"),
                ("FAST_START", "Fast Start",
                 "Reacts quickly near the centre, flattening toward the edge"),
                ("S_CURVE", "S-Curve",
                 "Gentle near the centre and the edges, steeper in between"),
            ],
            default="LINEAR",
        ),
        "curve_strength": FloatProperty(
            name="Strength", min=1.0, max=6.0, default=2.0,
            description="1 = linear; higher values bend the curve more"),
        "transition": EnumProperty(
            name="Transition",
            items=[
                ("SMOOTH", "Smoothing",
                 "Exponential smoothing (depends on the poll rate)"),
                ("TIMED", "Timed Ramp",
                 "Move between values over a fixed time with an easing curve"),
            ],
            default="SMOOTH",
        ),
        "rise_time": FloatProperty(
            name="Rise Time (s)", min=0.0, max=60.0, default=0.25,
            description="Seconds to move toward a higher value"),
        "fall_time": FloatProperty(
            name="Fall Time (s)", min=0.0, max=60.0, default=0.25,
            description="Seconds to move toward a lower value"),
        "ramp_curve": EnumProperty(
            name="Ramp Curve",
            items=[
                ("LINEAR", "Linear", "Constant speed"),
                ("EASE_IN", "Ease In", "Starts slowly, ends fast"),
                ("EASE_OUT", "Ease Out", "Starts fast, ends slowly"),
                ("EASE_IN_OUT", "Ease In-Out", "Slow at both ends"),
                ("SINE", "Sine", "Smooth sinusoidal ease in and out"),
                ("EXPO", "Exponential", "Very fast start, long gentle finish"),
                ("BACK", "Overshoot", "Overshoots slightly, then settles"),
            ],
            default="EASE_IN_OUT",
        ),
        "wave_shape": EnumProperty(
            name="Waveform",
            items=[
                ("SINE", "Sine", "Smooth sine wave"),
                ("TRIANGLE", "Triangle", "Linear rise and fall"),
                ("SQUARE", "Square", "Jumps between the two extremes"),
                ("SAW", "Sawtooth", "Rises, then jumps back"),
                ("RANDOM", "Random", "A new random value every cycle (held)"),
            ],
            default="SINE",
        ),
        "wave_freq": FloatProperty(
            name="Frequency (Hz)", min=0.01, max=100.0, soft_max=20.0,
            default=1.0,
            description=("Cycles per second. Frequencies above half the poll "
                         "rate will not look right")),
        "wave_amp": FloatProperty(
            name="Amplitude", min=0.0, max=1.0, default=1.0, subtype="FACTOR",
            description="Fraction of the output range the wave covers"),
        "wave_phase": FloatProperty(
            name="Phase", min=0.0, max=1.0, default=0.0, subtype="FACTOR",
            description="Start offset, in cycles"),
        "wave_duty": FloatProperty(
            name="Pulse Width", min=0.01, max=0.99, default=0.5,
            subtype="FACTOR", description="Share of each cycle spent high"),
        "wave_gate": EnumProperty(
            name="Run",
            items=[
                ("ALWAYS", "Always", "The wave runs continuously"),
                ("HOLD", "While Button Held",
                 "The wave runs only while the button is held"),
                ("TOGGLE", "Toggle with Button",
                 "Each press starts or stops the wave"),
            ],
            default="TOGGLE",
            description="A stopped wave rests at the middle of the output range",
        ),
        "wave_stop": EnumProperty(
            name="When Stopped",
            items=[
                ("REST", "Return to Rest",
                 "Snap back to the middle of the output range"),
                ("HOLD", "Hold Value",
                 "Stay where it is; the wave resumes from the same point"),
                ("FINISH", "Continue to Rest",
                 "Keep running until the wave reaches the middle of the range, "
                 "then stop there"),
            ],
            default="REST",
            description="What the wave does when the gate button stops it",
        ),
        "wave_freq_src": StringProperty(
            name="Frequency Control",
            description=("Scale the frequency by another mapping's position "
                         "within its output range (0 to 1)")),
        "wave_amp_src": StringProperty(
            name="Amplitude Control",
            description=("Scale the amplitude by another mapping's position "
                         "within its output range (0 to 1)")),
        "learning": BoolProperty(name="Learning", default=False),
    }


class JOYDRIVER_ListItem(PropertyGroup):
    """One choice of a List mapping."""
    alias: StringProperty(
        name="Name", update=lambda s, c: _redraw_ui(),
        description="What the list shows for this choice")
    value: FloatProperty(
        name="Value", update=lambda s, c: _redraw_ui(),
        description="The output while this choice is selected")


class JOYDRIVER_NodeIn(PropertyGroup):
    """One input of a Logic Gate, Comparator or Math node: the mapping it
    reads, or a number typed in when none is chosen."""
    ref: StringProperty(
        name="Input", update=lambda s, c: _redraw_ui(),
        description="The Driver Mapping this input reads (its last output). "
                    "Empty: use the typed number")
    value: FloatProperty(
        name="Value", update=lambda s, c: _redraw_ui(),
        description="The number used while no mapping is chosen")


class JOYDRIVER_SubInput(PropertyGroup):
    """One half of a Multi-Source mapping: a complete input of its own."""
    __annotations__ = _input_annotations(False)


@_guarded("selection sync")
def _vis_elem_update(self, context):
    """Selecting a node in the controller view selects its mapping."""
    from .visual import _sync_from_elem
    _vis_touch(self, context)
    _sync_from_elem(self)


@_guarded("selection sync")
def _active_index_update(self, context):
    """Selecting a mapping in the list selects its node in the view."""
    from .visual import _sync_from_mapping
    _sync_from_mapping(self)
    _vis_touch(self, context)


def _icon_update(self, context):
    _icon_reset()


def _vis_mapping_update(self, context):
    """A node follows a different mapping: a virtual encoder starts out
    in Encoder drag mode."""
    _vis_touch(self, context)
    try:
        from .common import _cfg
        m = _cfg(context.scene).mappings.get(self.mapping)
        if (m is not None and m.source == "ENCODER"
                and getattr(m, "virtual", False)
                and self.drag_mode != "ENCODER"):
            self.drag_mode = "ENCODER"
    except Exception:  # noqa: BLE001
        pass


def _virtual_update(self, context):
    """A virtual mapping is a button that only the controller view presses."""
    if self.virtual:
        self.learning = False
        self.learning2 = False
        if self.source not in ("BUTTON", "WAVE", "ANIM", "HAT_X", "HAT_Y",
                               "BUTTON_PAIR", "AXIS", "ENCODER",
                               "BUTTON_SET"):
            self.source = "BUTTON"
    _redraw_ui()


def _set_sync(m):
    """Make a Button Set hold exactly `set_count` buttons. New ones follow
    the last button's number and take the next value."""
    n = max(1, int(m.set_count))
    while len(m.bset) > n:
        m.bset.remove(len(m.bset) - 1)
    while len(m.bset) < n:
        last = m.bset[-1] if len(m.bset) else None
        b = m.bset.add()
        b.device = last.device if last is not None else m.device
        b.index = last.index + 1 if last is not None else max(1, m.index)
        b.value = float(len(m.bset) - 1)


def _set_count_update(self, context):
    _set_sync(self)
    _redraw_ui()


class JOYDRIVER_SetButton(PropertyGroup):
    """One button of a Button Set mapping."""
    device: IntProperty(name="Device", min=0, default=1,
                        description="Device number, from 1")
    index: IntProperty(name="Button", min=1, default=1,
                       description="Button number, from 1")
    value: FloatProperty(
        name="Value", default=0.0,
        description="The output while this button is the chosen one (in the "
                    "mapping's output units)")


_COL_EXTRA = ("G", "H", "S", "V", "L")   # colour outputs besides R, B, A
_TR_TAGS = ("SX", "SY", "PX", "PY", "HX", "HY", "R")
_TR_LABELS = {"SX": "Scale X", "SY": "Scale Y", "PX": "Position X",
              "PY": "Position Y", "HX": "Shear X", "HY": "Shear Y",
              "R": "Rotation"}
# (Output Min, Output Max): scale is a factor, position a fraction of the
# element's drag range, shear and rotation are in degrees
_TR_RANGES = {"SX": (0.0, 2.0), "SY": (0.0, 2.0), "PX": (-1.0, 1.0),
              "PY": (-1.0, 1.0), "HX": (-45.0, 45.0), "HY": (-45.0, 45.0),
              "R": (-180.0, 180.0)}


def _tr_chan(m, tag):
    return getattr(m, "t_" + tag.lower())


def _tr_init(m):
    """First use of a 7-Axis Transform: every channel is virtual, with its
    own range and no dead zone."""
    m.tr_init = True
    for tag in _TR_TAGS:
        ch = _tr_chan(m, tag)
        ch.virtual = True
        ch.source = "AXIS"
        ch.deadzone = 0.0
        ch.out_degrees = tag == "R"     # drivers get radians for rotation
        ch.out_min, ch.out_max = _TR_RANGES[tag]
        ch.device = ch.index = 0
        ch.device2 = ch.index2 = 0
        ch.step_mig = True
        ch.rest_mig = True


def _tr_virtual_update(self, context):
    if self.virtual:
        self.learning = False
        self.learning2 = False
        if self.source != "AXIS":
            self.source = "AXIS"
    _redraw_ui()


def _tchan_source_items():
    return [
        ("AXIS", "Axis", "Analog axis"),
        ("BUTTON", "Button", "Digital button"),
        ("HAT_X", "Hat X", "POV hat, horizontal"),
        ("HAT_Y", "Hat Y", "POV hat, vertical"),
        ("BUTTON_PAIR", "Button Pair",
         "Two buttons: one pushes the value positive, the other negative"),
        ("ENCODER", "Encoder", "A rotary encoder"),
    ]


def _tchan_annotations():
    a = _input_annotations(True)
    a["source"] = EnumProperty(
        name="Source", items=_tchan_source_items(), default="AXIS",
        update=_source_update)
    a["device2"] = IntProperty(name="Device", min=0, default=1)
    a["index2"] = IntProperty(name="Index", min=0, default=1)
    a["learning2"] = BoolProperty(default=False)
    a["virtual"] = BoolProperty(
        name="Virtual", default=True, update=_tr_virtual_update,
        description="Set by dragging the handles in the controller view, "
                    "not by a controller")
    return a


class JOYDRIVER_TChan(PropertyGroup):
    """One channel of a 7-Axis Transform mapping."""
    __annotations__ = _tchan_annotations()


def _mapping_annotations():
    d = {"tr_init": BoolProperty(options={"HIDDEN"}, default=False)}
    for t in _TR_TAGS:
        d["t_" + t.lower()] = PointerProperty(type=JOYDRIVER_TChan)
        d["tr_lock_" + t.lower()] = BoolProperty(
            name="Lock " + _TR_LABELS[t], default=False,
            update=lambda self, context: _redraw_ui(),
            description="Lock this variable: it is not updated, not sent "
                        "to its drivers and cannot be dragged in the "
                        "controller view, so only the others are used")
    d.update(_mapping_annotations_base())
    return d


def _anim_touch(self, context):
    _redraw_ui()


def _num_update(self, context):
    """Keep a Number inside its limits, and an integer a whole number."""
    v = self.num_value
    if not self.num_uncap_max:
        v = min(self.num_max, v)
    if not self.num_uncap_min:
        v = max(self.num_min, v)
    if self.num_int:
        v = float(round(v))
    if v != self.num_value:
        self.num_value = v
    _redraw_ui()


def _list_update(self, context):
    n = len(self.lst_items)
    if n and not 0 <= self.lst_index < n:
        self.lst_index = max(0, min(n - 1, self.lst_index))
    _redraw_ui()


def _ctl_update(self, context):
    """First time a controller input is wanted: it reads a real input."""
    if not self.ctl_init:
        self.ctl_init = True
        self.ctl.virtual = False
        self.ctl.deadzone = 0.05
        self.ctl.device = self.ctl.index = 1
    _redraw_ui()


def _clock_annotations():
    return {
        "layout_only": BoolProperty(
            name="Layout Node", default=False, options={"HIDDEN"},
            description="Lives only in the layout (not in the mapping "
                        "list unless Layout Nodes is shown)"),
        "ext_provider": StringProperty(
            options={"HIDDEN"},
            description="The add-on that supplies this value"),
        "ext_key": StringProperty(
            options={"HIDDEN"},
            description="Which of that add-on's values this is"),
        "ext_symbol": StringProperty(options={"HIDDEN"}),
        "frame_seconds": FloatProperty(
            name="Seconds per Step", default=1.0, min=0.001, soft_max=60.0,
            update=_redraw_cb,
            description="How long each number is held before it counts on"),
        "frame_mode": EnumProperty(
            name="Mode", default="SYNC", update=_redraw_cb,
            items=[("SYNC", "Follow Timeline",
                    "The timeline's current frame"),
                   ("LOOP", "Loop Through a Range",
                    "Count through a range with the timeline (the scene's "
                    "first frame is the first number), then start again"),
                   ("TIME", "Loop by Time",
                    "Count through a range with the clock, one step every "
                    "so many seconds, whether or not the timeline plays")],
            description="Follow the timeline or count through a range"),
        "frame_start": IntProperty(
            name="First", default=1, update=_redraw_cb,
            description="The first number of the range"),
        "frame_end": IntProperty(
            name="Last", default=250, update=_redraw_cb,
            description="The last number of the range"),
        "frame_use_scene": BoolProperty(
            name="Use Scene Range", default=False, update=_redraw_cb,
            description="Count through the scene's start and end frames "
                        "instead"),
        "frame_dir": EnumProperty(
            name="Direction", default="UP", update=_redraw_cb,
            items=[("UP", "Up", "Count up, from the first number"),
                   ("DOWN", "Down", "Count down, from the last number")],
            description="Count up or down"),
    }


def _random_annotations():
    return {
        "rnd_value": IntProperty(
            name="Value", default=0, update=_redraw_cb,
            description="The last number rolled"),
        "rnd_min": IntProperty(
            name="Minimum", default=1, update=_redraw_cb,
            description="The lowest number it can roll"),
        "rnd_max": IntProperty(
            name="Maximum", default=6, update=_redraw_cb,
            description="The highest number it can roll"),
        "rnd_repeat": BoolProperty(
            name="Allow Repeats", default=True, update=_redraw_cb,
            description="Off: a roll never gives the same number twice in "
                        "a row (when the range has more than one number)"),
        "rnd_click": BoolProperty(
            name="Click to Roll", default=True, update=_redraw_cb,
            description="Clicking its node in the controller view rolls"),
        "rnd_ctrl": BoolProperty(
            name="Roll with an Input", default=False, update=_ctl_update,
            description="A press of a button, hat, button pair or encoder "
                        "tick rolls"),
        "rnd_map": StringProperty(
            name="Virtual Trigger", default="", update=_redraw_cb,
            description="A Driver Mapping (a virtual Button, clicked in the "
                        "controller view) whose press rolls"),
    }


def _nd_count_update(self, context):
    """Keep the list of inputs as long as Inputs says."""
    from .nodes import MAX_INPUTS
    n = max(1, min(MAX_INPUTS, int(self.nd_count)))
    while len(self.nd_in) > n:
        self.nd_in.remove(len(self.nd_in) - 1)
    while len(self.nd_in) < n:
        self.nd_in.add()
    _redraw_ui()


def _nd_source_update(self, context):
    _nd_count_update(self, context)


def _rewrite_node_refs(s, old, new):
    """A mapping was renamed: the nodes and inputs that point at it follow
    (its outputs too: "name#TAG")."""
    from . import slots

    def fix(r):
        if r == old or r.startswith(old + "#"):
            return new + r[len(old):]
        return r
    try:
        for e in s.vis_elems:
            if e.mapping == old:
                if e.name == old:
                    e.name = new
                e.mapping = new
            if getattr(e, "mapping_y", "") == old:
                e.mapping_y = new
            for v in e.val_in:
                if v.ref and fix(v.ref) != v.ref:
                    v.ref = fix(v.ref)
        for mm in s.mappings:
            for sl in slots.slot_list(mm):
                r = sl.ref()
                if r and fix(r) != r:
                    setattr(sl.obj, sl.attr if sl.mode == "REF" else "link",
                            fix(r))
    except Exception:  # noqa: BLE001
        pass


def _give_auto_name(self, context):
    """Name the node after its operation (a number when taken)."""
    from . import nodes
    base = nodes.auto_name(self)
    try:
        s = _src_of(self.id_data).joydriver
        me = self.as_pointer()
        taken = {m.name for m in s.mappings if m.as_pointer() != me}
    except Exception:  # noqa: BLE001
        return
    name, n = base, 1
    while name in taken:
        n += 1
        name = "%s %d" % (base, n)
    self.nd_auto = base
    self.name = name


def _nd_rename(self, context):
    """A node's operation changed: a name it was given from the operation
    follows it (one the user typed stays)."""
    _redraw_cb(self, context)
    old = self.nd_auto
    if not old:
        return
    from . import nodes
    new_base = nodes.auto_name(self)
    if new_base == old:
        return
    cur = self.name
    if not (cur == old or (cur.startswith(old + " ")
                           and cur[len(old) + 1:].isdigit())):
        self.nd_auto = ""               # renamed by hand: leave it alone
        return
    try:
        s = _src_of(self.id_data).joydriver
        me = self.as_pointer()
        taken = {m.name for m in s.mappings if m.as_pointer() != me}
    except Exception:  # noqa: BLE001
        return
    name, n = new_base, 1
    while name in taken:
        n += 1
        name = "%s %d" % (new_base, n)
    self.nd_auto = new_base
    self.name = name


def _node_annotations():
    from .nodes import COMPARES, GATES, MATHS
    return {
        "nd_in": CollectionProperty(type=JOYDRIVER_NodeIn),
        "nd_count": IntProperty(
            name="Inputs", default=2, min=1, max=26,
            update=_nd_count_update,
            description="How many inputs it has, named A, B, C ..."),
        "nd_op": EnumProperty(
            name="Gate", default="AND", update=_nd_rename,
            items=[(k, n, d) for k, n, d, _c in GATES]),
        "nd_thresh": FloatProperty(
            name="On Above", default=0.5, update=_redraw_cb,
            description="An input counts as on when it is above this"),
        "nd_cmp": EnumProperty(
            name="Compare", default="GT", update=_nd_rename,
            items=[(k, n, d) for k, n, d in COMPARES]),
        "nd_tol": FloatProperty(
            name="Tolerance", default=0.0, min=0.0, update=_redraw_cb,
            description="How close A and B may be and still count as equal "
                        "(for = and \u2260; the others use it as slack)"),
        "nd_math": EnumProperty(
            name="Operation", default="ADD", update=_nd_rename,
            items=[(k, n, d) for k, n, d, _s in MATHS]),
        "nd_expr_on": BoolProperty(
            name="Expression", default=False, update=_nd_rename,
            description="Use a typed expression instead of one operation"),
        "nd_expr": StringProperty(
            name="Expression", default="A + B", update=_redraw_cb,
            description="Uses the input letters, numbers, + - * / // % **, "
                        "comparisons, 'x if c else y', and sin cos tan "
                        "asin acos atan atan2 sqrt abs min max floor ceil "
                        "round exp log log10 pow clamp lerp sign radians "
                        "degrees (pi, tau, e)"),
        "nd_init": BoolProperty(options={"HIDDEN"}, default=False),
        "nd_auto": StringProperty(options={"HIDDEN"}),
        "sm_src": StringProperty(options={"HIDDEN"}, update=_redraw_cb),
        "sm_value": FloatProperty(
            name="Input", default=0.0, precision=4, update=_redraw_cb,
            description="The value it moves to while no node feeds the "
                        "input"),
        "sm_time": FloatProperty(
            name="Time", default=0.5, min=0.0, soft_max=10.0, precision=3,
            unit="TIME_ABSOLUTE", update=_redraw_cb,
            description="Seconds it takes to reach a new value (0: at "
                        "once)"),
        "sm_split": BoolProperty(
            name="Separate Rise / Fall", default=False, update=_redraw_cb,
            description="Use one time to move up and another to move down"),
        "sm_rise": FloatProperty(
            name="Rise Time", default=0.5, min=0.0, soft_max=10.0,
            precision=3, unit="TIME_ABSOLUTE", update=_redraw_cb,
            description="Seconds to move to a higher value"),
        "sm_fall": FloatProperty(
            name="Fall Time", default=0.5, min=0.0, soft_max=10.0,
            precision=3, unit="TIME_ABSOLUTE", update=_redraw_cb,
            description="Seconds to move to a lower value"),
        "sm_ease": EnumProperty(
            name="Curve", default="SMOOTH", update=_redraw_cb,
            items=[("LINEAR", "Linear", "Constant speed"),
                   ("SMOOTH", "Ease In-Out", "Slow at both ends"),
                   ("OUT", "Ease Out", "Starts fast, ends slowly"),
                   ("IN", "Ease In", "Starts slowly, ends fast"),
                   ("SINE", "Sine", "Smooth sinusoidal ease in and out"),
                   ("EXPO", "Exponential",
                    "Very fast start, long gentle finish"),
                   ("BACK", "Overshoot",
                    "Overshoots the new value slightly, then settles")],
            description="How the change speeds up and slows down"),
        "sm_wrap": BoolProperty(
            name="Wrap Around", default=False, update=_redraw_cb,
            description="The input goes round in a circle (a clock hand: "
                        "359 to 1 moves forward through 360, and the "
                        "output wraps back to 0 at the top)"),
        "sm_wrap_unit": EnumProperty(
            name="Wraps At", default="AUTO", update=_redraw_cb,
            items=[("AUTO", "Automatic",
                    "360, or 2\u03c0 when the mapping feeding it has "
                    "Degrees on (it sends radians)"),
                   ("DEG", "360 (degrees)", ""),
                   ("RAD", "2\u03c0 (radians)", ""),
                   ("CUSTOM", "Custom", "Your own number, such as 60 "
                                        "for seconds")],
            description="The value where it comes back round to 0"),
        "sm_period": FloatProperty(
            name="Period", default=360.0, min=0.0001, update=_redraw_cb,
            description="The value where it comes back round to 0 "
                        "(60 for seconds)"),
        "sm_threshold": FloatProperty(
            name="Change Needed", default=0.0001, min=0.0, precision=5,
            update=_redraw_cb,
            description="How far the input must move before it counts as "
                        "a change (smaller wobbles are ignored)"),
        "num_src": StringProperty(
            name="Value Input", default="", update=_redraw_cb,
            description="A Driver Mapping whose output sets this number "
                        "(the number follows it while one is chosen)"),
        "num_min_src": StringProperty(
            name="Minimum Input", default="", update=_redraw_cb,
            description="A Driver Mapping whose output is the Minimum"),
        "num_max_src": StringProperty(
            name="Maximum Input", default="", update=_redraw_cb,
            description="A Driver Mapping whose output is the Maximum"),
        "lst_src": StringProperty(
            name="Index Input", default="", update=_redraw_cb,
            description="A Driver Mapping whose output (rounded) picks the "
                        "choice, counting from 0"),
        "rnd_src": StringProperty(
            name="Roll Input", default="", update=_redraw_cb,
            description="A Driver Mapping that rolls a new number every "
                        "time its output changes from 0 to anything else"),
        "rnd_min_src": StringProperty(
            name="Minimum Input", default="", update=_redraw_cb,
            description="A Driver Mapping whose output is the Minimum"),
        "rnd_max_src": StringProperty(
            name="Maximum Input", default="", update=_redraw_cb,
            description="A Driver Mapping whose output is the Maximum"),
    }


def _number_annotations():
    return {
        "num_value": FloatProperty(
            name="Number", default=0.0, update=_num_update,
            description="The current number"),
        "num_int": BoolProperty(
            name="Integer", default=False, update=_num_update,
            description="An integer (a whole number): it is rounded and "
                        "sent to drivers as an integer, not a float"),
        "num_uncap_max": BoolProperty(
            name="Unlimited Maximum", default=True, update=_num_update,
            description="Locked keeps the number at or below Maximum; "
                        "unlocked removes that limit"),
        "num_uncap_min": BoolProperty(
            name="Unlimited Minimum", default=True, update=_num_update,
            description="Locked keeps the number at or above Minimum; "
                        "unlocked removes that limit"),
        "num_min": FloatProperty(name="Output Min", default=0.0,
                                 update=_num_update),
        "num_max": FloatProperty(name="Output Max", default=100.0,
                                 update=_num_update),
        "num_default": FloatProperty(
            name="Default", default=0.0, update=_redraw_cb,
            description="Where a middle-click in the controller view "
                        "returns the number to"),

        "num_step": FloatProperty(
            name="Step", default=1.0, min=0.000001, update=_redraw_cb,
            description="How much an arrow, a button press or an encoder "
                        "tick changes the number"),
        "num_drag": FloatProperty(
            name="Drag Speed", default=1.0, min=0.0, update=_redraw_cb,
            description="How much the number changes for each 10 pixels "
                        "dragged left or right"),
        "num_ctrl": BoolProperty(
            name="Control with an Input", default=False,
            update=_ctl_update,
            description="An axis changes the number continuously; a "
                        "button, hat, button pair or encoder steps it"),
        "num_speed": FloatProperty(
            name="Axis Speed", default=10.0, min=0.0, update=_redraw_cb,
            description="How fast a fully pushed axis changes the number, "
                        "in units per second"),
        "ctl": PointerProperty(type=JOYDRIVER_TChan),
        "ctl_init": BoolProperty(options={"HIDDEN"}, default=False),
        "lst_items": CollectionProperty(type=JOYDRIVER_ListItem),
        "lst_index": IntProperty(name="Choice", default=0, min=0,
                                 update=_list_update),
        "lst_active": IntProperty(options={"HIDDEN"}, default=0, min=0),
        "lst_wrap": BoolProperty(
            name="Wrap Around", default=True, update=_redraw_cb,
            description="Going past the last choice goes to the first"),
        "lst_ctrl": BoolProperty(
            name="Control with an Input", default=False,
            update=_ctl_update,
            description="A button or hat steps through the list"),
    }


def _redraw_cb(self, context):
    _redraw_ui()


def _col_model_update(self, context):
    """Switching model keeps the same colour: convert the three values."""
    from . import colors
    cur, new = self.col_cur, self.col_model
    if cur != new:
        hue = self.col_1 if cur != "RGB" else None
        v = colors.convert(cur, new, (self.col_1, self.col_2, self.col_3),
                           hue)
        self.col_cur = new
        self.col_1, self.col_2, self.col_3 = v
    _redraw_ui()


def _cc_update(self, context):
    """First time inputs are wanted for a colour: each channel reads a
    real input (not yet learned)."""
    if not self.cc_init:
        self.cc_init = True
        for t in ("cc1", "cc2", "cc3", "cca"):
            ch = getattr(self, t)
            ch.virtual = False
            ch.deadzone = 0.05
            ch.device = ch.index = 1
    _redraw_ui()


def _color_annotations():
    """The settings of a Color Picker mapping."""
    d = {
        "col_model": EnumProperty(
            name="Model", update=_col_model_update, default="RGB",
            items=[("RGB", "RGB", "Red, Green, Blue", "", 0),
                   ("HSV", "HSV", "Hue, Saturation, Value", "", 1),
                   ("HSL", "HSL", "Hue, Saturation, Lightness", "", 2)],
            description="The values this colour is kept and sent in"),
        "col_cur": StringProperty(options={"HIDDEN"}, default="RGB"),
        "col_1": FloatProperty(name="First", default=1.0, min=0.0, max=1.0,
                               update=_redraw_cb),
        "col_2": FloatProperty(name="Second", default=0.5, min=0.0, max=1.0,
                               update=_redraw_cb),
        "col_3": FloatProperty(name="Third", default=0.0, min=0.0, max=1.0,
                               update=_redraw_cb),
        "col_alpha": FloatProperty(name="Alpha", default=1.0, min=0.0,
                                   max=1.0, update=_redraw_cb),
        "col_use_alpha": BoolProperty(
            name="Alpha Output", default=False, update=_redraw_cb,
            description="Also send an Alpha value (path ...#A)"),
        "col_step": FloatProperty(
            name="Step", default=0.05, min=0.0001, max=1.0,
            update=_redraw_cb,
            description="How much a button press or encoder tick changes "
                        "a value"),
        "col_speed": FloatProperty(
            name="Axis Speed", default=0.5, min=0.0, update=_redraw_cb,
            description="How fast a fully pushed axis changes a value, as a "
                        "part of its full range per second"),
        "col_ctrl": BoolProperty(
            name="Control with Inputs", default=False, update=_cc_update,
            description="Give each value an input of its own"),
        "cc_init": BoolProperty(options={"HIDDEN"}, default=False),
        "col_eye": BoolProperty(
            name="Eyedropper", default=False, update=_redraw_cb,
            description="The colour is read from the controller view, "
                        "under the crosshair of this mapping's node, "
                        "instead of being picked or set by inputs"),
        "col_eye_hold": BoolProperty(
            name="Hold", default=False, update=_redraw_cb,
            description="Stop reading and keep the last colour. It also "
                        "holds by itself while the node is off screen "
                        "or on a tab or in a bank that is not showing"),
    }
    for t in ("cc1", "cc2", "cc3", "cca"):
        d[t] = PointerProperty(type=JOYDRIVER_TChan)
    return d


def _anim_annotations():
    """The settings of an Animation mapping, which plays a Blender action."""
    return {
        "anim_action": PointerProperty(
            name="Action", type=bpy.types.Action, update=_anim_touch,
            description="The action to play"),
        "anim_slot": StringProperty(
            name="Slot", update=_anim_touch,
            description="Which slot of the action to play (empty: the "
                        "first one made for objects)"),
        "anim_target": PointerProperty(
            name="Apply To", type=bpy.types.Object, update=_anim_touch,
            description="The object the action's animation is applied to "
                        "while it plays. Leave empty to only use the "
                        "mapping's output (the position in the sequence, "
                        "0 to 1) with drivers. Do not also assign the "
                        "action to this object"),
        "anim_custom_range": BoolProperty(
            name="Custom Range", default=False, update=_anim_touch,
            description="Play only part of the action instead of its whole "
                        "frame range"),
        "anim_start": FloatProperty(
            name="Start", default=1.0, update=_anim_touch,
            description="First frame to play"),
        "anim_end_frame": FloatProperty(
            name="End", default=250.0, update=_anim_touch,
            description="Last frame to play"),
        "anim_gate": EnumProperty(
            name="Run",
            items=[
                ("ONCE", "Once per Press",
                 "Each press plays the sequence once, from the start"),
                ("ALWAYS", "Always", "Plays continuously"),
                ("HOLD", "While Button Held",
                 "Plays only while the button is held"),
                ("TOGGLE", "Toggle with Button",
                 "Each press starts or stops it"),
            ],
            default="ONCE",
            description="What starts the sequence"),
        "anim_loop": EnumProperty(
            name="Repeat",
            items=[
                ("NONE", "Play Once",
                 "Play to the end of the sequence and stay there"),
                ("LOOP", "Loop", "Start over when it reaches the end"),
                ("PING_PONG", "Ping-Pong",
                 "Play forwards, then backwards, and so on"),
            ],
            default="NONE",
            description="What happens when the sequence reaches its end "
                        "while it is still running"),
        "anim_stop": EnumProperty(
            name="When Stopped",
            items=[
                ("REST", "Return to Start",
                 "Snap back to the first frame"),
                ("HOLD", "Hold Frame",
                 "Stay where it is; it resumes from that point"),
                ("FINISH", "Play to End",
                 "Keep playing until the end of the sequence (or the "
                 "start, in a ping-pong), then stop"),
            ],
            default="HOLD",
            description="What the sequence does when the button stops it"),
        "anim_end": EnumProperty(
            name="When Finished",
            items=[
                ("HOLD", "Hold the End", "Stay on the last frame"),
                ("REST", "Return to Start",
                 "Snap back to the first frame"),
            ],
            default="HOLD",
            description="What a sequence that is not repeated does when it "
                        "reaches its end"),
        "anim_speed": FloatProperty(
            name="Speed", default=1.0, min=0.01, max=100.0, soft_max=10.0,
            description="Playback speed (1 = the scene's frame rate)"),
        "anim_speed_src": StringProperty(
            name="Speed Control",
            description="Scale the speed by another mapping's position "
                        "within its output range (0 to 1)"),
    }


def _mapping_annotations_base():
    return {
        **_anim_annotations(),
        **_number_annotations(),
        **_random_annotations(),
        **_clock_annotations(),
        **_node_annotations(),
        **_color_annotations(),
        "bset": CollectionProperty(type=JOYDRIVER_SetButton),
        "set_count": IntProperty(
            name="Buttons", min=1, max=64, default=4,
            update=_set_count_update,
            description="How many buttons the set has"),
        "set_mode": EnumProperty(
            name="Behavior", default="LATCH",
            items=[("LATCH", "Keep Last Pressed",
                    "The output stays at the last pressed button's value"),
                   ("HELD", "While Held",
                    "The output is the pressed button's value, and goes "
                    "back to Output Rest when none is held")]),
        "set_learn": IntProperty(options={"HIDDEN"}, default=0, min=0),
        "name": StringProperty(name="Name", default="Input", update=_name_update),
        "prev_name": StringProperty(options={"HIDDEN"}),
        "enc_deg": FloatProperty(
            name="Degrees per Tick", default=15.0, min=0.001, max=360.0,
            description="Angle mode: how many degrees one tick turns the "
                        "angle (15 is 24 ticks to a turn)"),
        "enc_decimals": IntProperty(
            name="Decimal Places", default=0, min=0, max=6,
            description="Angle mode: how many decimal places the angle has "
                        "(0 gives whole numbers)"),
        "enc_full": FloatProperty(
            name="Full Speed", default=12.0, min=0.5, max=1000.0,
            description=("Encoder: how many ticks per second count as the "
                         "full speed (1.0) for Speed mode")),
        "virtual": BoolProperty(
            name="Virtual", default=False, update=_virtual_update,
            description=("Not tied to a physical input: a click on its "
                         "node in the controller view presses it. Locks "
                         "Learn Input")),
        "icon_path": StringProperty(
            name="Icon", subtype="FILE_PATH", update=_icon_update,
            description="Image shown in the list instead of the default "
                        "icon: a PNG (transparency works) or an SVG (needs "
                        "rsvg-convert, Inkscape or ImageMagick installed). "
                        "Clear the field to go back to the default"),
        "muted": BoolProperty(
            name="Mute Driver", default=False, update=_mutes_update,
            description="Mute this mapping's drivers so keyframes on the "
                        "driven properties play back"),
        "bank_pick": EnumProperty(
            name="Bank", items=_bank_items, get=_bank_get, set=_bank_set,
            description="All = active in every bank. Otherwise only active "
                        "while that bank is selected; it holds its last value "
                        "when the bank is inactive"),
        "bank": IntProperty(
            name="Bank", min=0, max=128, default=0, update=_mutes_update,
            options={"HIDDEN"},
            description=("0 = active in every bank. Otherwise only active "
                         "while that bank is selected; it holds its last value "
                         "when the bank is inactive")),
        "adv_input": BoolProperty(
            name="Advanced Input", default=False, update=_source_update,
            description="Combine this input with a second one (average, add, "
                        "multiply...). The two can be any mix of axes, buttons "
                        "and hats"),
        "src2": EnumProperty(
            name="Second Input", default="AXIS", update=_source_update,
            items=[
                ("AXIS", "Axis", "Analog axis"),
                ("BUTTON", "Button", "Digital button"),
                ("HAT_X", "Hat X", "POV hat, horizontal"),
                ("HAT_Y", "Hat Y", "POV hat, vertical"),
            ]),
        "device2": IntProperty(name="Device", min=0, default=1,
                             description="Device number of the second input"),
        "index2": IntProperty(name="Index", min=0, default=1,
                            description="Axis, button or hat number of the "
                                        "second input"),
        "combine": EnumProperty(
            name="Combine", default="AVERAGE",
            description="How the two inputs become one. Axes and hats count "
                        "as -1 to 1, buttons as 0 or 1; the result is limited "
                        "to -1..1",
            items=[
                ("AVERAGE", "Average", "(A + B) / 2"),
                ("ADD", "Add", "A + B"),
                ("SUBTRACT", "Subtract", "A - B"),
                ("MULTIPLY", "Multiply",
                 "A x B (a button as B switches A on and off)"),
                ("MIN", "Lower", "The smaller of A and B"),
                ("MAX", "Higher", "The larger of A and B"),
                ("EXPR", "Expression",
                 "Your own formula of A and B, such as A * 0.5 + B * 0.5 "
                 "(the same functions as the Math node)"),
            ]),
        "combine_expr": StringProperty(
            name="Expression", default="A + B",
            description="A formula of A and B (the two inputs). Written "
                        "like the Math node's expression; the result is "
                        "limited to -1..1 for an Advanced Input"),
        "learning2": BoolProperty(name="Learning Second Input", default=False),
        "value": FloatProperty(name="Value", default=0.0, precision=4,
                             description="Last saved output (live value is kept "
                                         "on the BlendJoy data source)"),
        "sub_a": PointerProperty(type=JOYDRIVER_SubInput),
        "sub_b": PointerProperty(type=JOYDRIVER_SubInput),
        "multi_init": BoolProperty(options={"HIDDEN"}, default=False),
    }


class JOYDRIVER_Mapping(PropertyGroup):
    __annotations__ = {**_mapping_annotations(), **_input_annotations(True)}


_BANK_MODES = [
    ("SELECT", "Select Bank", "Pressing the button switches to the target bank"),
    ("MOMENTARY", "Hold for Bank",
     "Target bank is active only while the button is held"),
    ("NEXT", "Next Bank", "Each press moves to the next bank (wraps around)"),
    ("PREV", "Previous Bank", "Each press moves to the previous bank (wraps)"),
]


_ACTION_KINDS = [
    ("KEY", "Keyframe Values",
     "Insert a keyframe at the current frame for every property driven by "
     "BlendJoy"),
    ("STEP", "Jump Frames", "Move the current frame by a set amount"),
    ("MUTE", "Toggle Mute",
     "Mute or unmute BlendJoy drivers (all, one bank, or one mapping) so "
     "keyframes play back"),
    ("PLAY", "Play / Pause",
     "Start the timeline playing forward, or pause it if it is playing"),
    ("REVERSE", "Play Reverse",
     "Start the timeline playing backward, or pause it if it is playing"),
    ("STOP", "Stop",
     "Stop playback and return to the first frame"),
    ("SCRUB", "Scrub",
     "Move through the timeline with an encoder (frames per tick), or with "
     "any input in Speed mode, or put an Absolute axis across the frame "
     "range"),
    ("CAMERA", "Change Camera",
     "Make the next, the previous or a chosen camera the scene camera"),
    ("JUMP", "Jump to Frame",
     "Go to the next (or previous) frame or timecode of a list you make"),
    ("PYTHON", "Python",
     "Run a Python command or a script from the Text editor when the "
     "button is pressed"),
    ("KEYCAM", "Key Camera",
     "Add a keyframe that switches to the active camera: binds it to a "
     "timeline marker at the current frame"),
]
_ACTION_INPUTS = [
    ("BUTTON", "Button", ""),
    ("HAT_UP", "Hat Up", ""),
    ("HAT_DOWN", "Hat Down", ""),
    ("HAT_LEFT", "Hat Left", ""),
    ("HAT_RIGHT", "Hat Right", ""),
    ("HAT_Y", "Hat Up / Down", "Both ways of the hat: down does the "
     "opposite of up (Play / Reverse, Jump + / Jump -, next / previous)"),
    ("HAT_X", "Hat Left / Right", "Both ways of the hat: left does the "
     "opposite of right"),
    ("BUTTON_PAIR", "Button Pair", "Two buttons: the second does the "
     "opposite of the first"),
]


def _config_index_update(self, context):
    """Clicking a row of the configuration list chooses what the panels edit."""
    if _rt.get("cfg_sync"):
        return
    if 0 <= self.config_index < len(self.config_items):
        it = self.config_items[self.config_index]
        self.config_source = "" if it.is_scene else it.name
        if getattr(self, "sync_outliner", False):
            _select_in_outliner(self.id_data, self.config_source)


class JOYDRIVER_ConfigItem(PropertyGroup):
    """One row of the configuration list: the scene, or a collection that
    has been given a configuration."""
    name: StringProperty()
    is_scene: BoolProperty(default=False)
    linked: BoolProperty(default=False)


@_guarded("linked selection sync")
def _linked_active_update(self, context):
    """Selecting a mapping of a linked configuration selects its node in
    the view (the choice itself is kept on the scene)."""
    from .common import _LinkedView, _coll_by_key
    from .visual import _sync_from_mapping
    coll = _coll_by_key(self.name)
    if coll is not None:
        _sync_from_mapping(_LinkedView(coll.joydriver, self))
    _vis_touch(self, context)


class JOYDRIVER_LinkedState(PropertyGroup):
    """What changes while a linked collection's configuration runs. The
    linked data cannot take it, so the scene keeps it."""
    name: StringProperty()
    active_bank: IntProperty(default=0, min=0, max=128)
    active_index: IntProperty(default=0, min=0,
                              update=_linked_active_update)
    vis_active_tab: IntProperty(default=0)
    vis_active_elem: IntProperty(default=-1)
    active_action: IntProperty(default=0, min=0)
    active_viewmap: IntProperty(default=0, min=0)
    carrier: PointerProperty(type=getattr(bpy.types, "Text", None))
    drivers_muted: BoolProperty(
        name="Drivers Muted", default=False,
        description="Hold this configuration's outputs (its drivers live "
                    "in the linked file and cannot be muted)")


def _scrub_pick_update(self, context):
    """A scrub action belongs to the device of the mapping it reads, so a
    controller profile keeps it."""
    try:
        m = context.scene.joydriver.mappings.get(self.scrub_mapping)
    except Exception:  # noqa: BLE001
        m = None
    if m is not None:
        self.device = max(1, int(m.device))


def _scene_fps():
    try:
        r = bpy.context.scene.render
        return r.fps / (r.fps_base or 1.0)
    except Exception:  # noqa: BLE001
        return 24.0


def _jump_tc_get(self):
    from .timecode import to_timecode
    return to_timecode(self.frame, _scene_fps())


def _jump_tc_set(self, value):
    from .timecode import from_timecode
    f = from_timecode(value, _scene_fps())
    if f is not None:
        self.frame = f


class JOYDRIVER_JumpFrame(PropertyGroup):
    """One saved frame of a Jump to Frame list."""
    name: StringProperty(name="Name", default="",
                         description="Optional name for this frame")
    frame: IntProperty(name="Frame", default=1,
                       description="The frame to go to")
    timecode: StringProperty(
        name="Timecode", get=_jump_tc_get, set=_jump_tc_set,
        description="The same frame as mm:ss+ff (the frames come after the "
                    "seconds; the hours show only past an hour). Also "
                    "accepts hh:mm:ss+ff, ss+ff or a plain frame number")


class JOYDRIVER_Action(PropertyGroup):
    kind: EnumProperty(name="Command", items=_ACTION_KINDS, default="KEY")
    device: IntProperty(name="Device", min=0, default=1)
    input: EnumProperty(name="Input", items=_ACTION_INPUTS, default="BUTTON")
    index: IntProperty(name="Index", min=1, default=1,
                       description="Button number, or hat number (from 1)")
    device2: IntProperty(name="Device 2", min=0, default=1)
    index2: IntProperty(name="Button 2", min=1, default=1,
                        description="The second button of a Button Pair")
    learning2: BoolProperty(default=False)
    frames: IntProperty(
        name="Frames", default=10,
        description="Frames to move on each press. Negative goes backwards")
    advance: IntProperty(
        name="Then Jump", default=0,
        description="Frames to move after keying (0 stays on the frame)")
    rec_enabled: BoolProperty(
        name="Long Press Records", default=False,
        description="A short press keys the values now. A long press turns "
                    "recording on or off: while the timeline plays, changed "
                    "values are keyed automatically")
    long_time: FloatProperty(
        name="Long Press", default=0.5, min=0.1, max=3.0, subtype="TIME",
        unit="TIME", description="How long to hold for a long press")
    rec_min_change: FloatProperty(
        name="Min Change", default=0.001, min=0.0, precision=4,
        description="While recording, a value is keyed only when it differs "
                    "from its last keyed value by more than this "
                    "(radians for rotations)")
    rec_interval: IntProperty(
        name="Interval", default=1, min=1, soft_max=24,
        description="While recording, look for changes every this many "
                    "frames")
    repeat: BoolProperty(
        name="Repeat While Held", default=False,
        description="Keep jumping while the input is held down")
    mute_target: EnumProperty(
        name="Mute", default="ALL",
        items=[("ALL", "All Drivers", ""),
               ("BANK", "One Bank", ""),
               ("MAPPING", "One Mapping", "")])
    mute_bank: IntProperty(name="Bank", default=1, min=1, max=128)
    mute_mapping: StringProperty(name="Mapping")
    virtual: StringProperty(
        name="Virtual", default="",
        description="A virtual button (or Button Set) of the mappings list "
                    "that works as this command when it is clicked in the "
                    "controller view. Leave empty to use the Device and "
                    "input")
    virtual_cell: IntProperty(
        name="Set Button", min=1, default=1,
        description="Which button of the Button Set runs this command")
    scrub_mapping: StringProperty(
        name="Scrub With", update=_scrub_pick_update,
        description="The mapping that scrubs: an Encoder, or any input in "
                    "Speed mode, or an Absolute axis. Works for virtual "
                    "mappings too, so a node of the controller view "
                    "can scrub")
    scrub_frames: FloatProperty(
        name="Frames per Tick", default=1.0, soft_min=0.1, soft_max=10.0,
        description="Encoder: frames moved for each tick (fractions add "
                    "up)")
    scrub_speed: FloatProperty(
        name="Frames per Second", default=60.0, min=1.0, soft_max=240.0,
        description="Speed mode: frames per second at full deflection")
    scrub_wrap: BoolProperty(
        name="Wrap Around", default=False,
        description="Going past the last frame continues at the first (and "
                    "the other way). Off stops at the ends")
    camera_mode: EnumProperty(
        name="Camera", default="NEXT",
        items=[("NEXT", "Next", "The next camera of the scene (by name)"),
               ("PREV", "Previous", "The previous camera of the scene"),
               ("PICK", "Chosen", "One particular camera")])
    camera_object: StringProperty(name="Camera Object")
    py_mode: EnumProperty(
        name="Source", default="LINE",
        items=[("LINE", "Command", "A line of Python typed here"),
               ("TEXT", "Script", "A script from the Text editor")])
    py_line: StringProperty(
        name="Command", default="",
        description="Python to run. 'bpy' and 'scene' (the scene) are "
                    "available. Separate statements with ;")
    py_text: PointerProperty(
        name="Script", type=getattr(bpy.types, "Text", None),
        description="The script to run: the whole text, as the Run Script "
                    "button of the Text editor would. 'bpy' and 'scene' are "
                    "available")
    banks_open: BoolProperty(
        name="Works in banks", default=False,
        description="Show the bank list")
    banks_off: StringProperty(
        name="Off in Banks", default="",
        description="The banks in which this command does nothing, as a list "
                    "of numbers. Empty: it works in every bank")
    bank_row: IntProperty(default=0, min=0)
    jump_name: StringProperty(
        name="List Name", default="Frames",
        description="Name of this list of frames, shown in the command mappings list")
    jump_frames: CollectionProperty(type=JOYDRIVER_JumpFrame)
    jump_row: IntProperty(default=0, min=0)
    jump_timecode: BoolProperty(
        name="Timecode", default=False,
        description="Show and enter the frames as timecode (mm:ss+ff) "
                    "instead of frame numbers")
    jump_reverse: BoolProperty(
        name="Reverse", default=False,
        description="A button goes to the previous frame of the list instead "
                    "of the next. A hat goes to the next with its positive "
                    "direction and the previous with its negative one")
    jump_wrap: BoolProperty(
        name="Wrap to Start", default=True,
        description="After the last frame go back to the first (and from "
                    "the first to the last when going backward). Off stops "
                    "at the ends")
    camera_select: BoolProperty(
        name="Select Camera", default=True,
        description="Also select the camera and make it the active object")
    camera_marker: BoolProperty(
        name="Bind to Marker", default=True,
        description="When timeline markers bind cameras, Blender switches "
                    "back to the marker's camera. This binds the new camera "
                    "to a marker at the current frame so that it stays")
    camera_view: BoolProperty(
        name="Snap Viewport", default=True,
        description="Also switch the 3D viewports to the view through the "
                    "scene camera")
    learning: BoolProperty(name="Learning", default=False)
    alias: StringProperty(
        name="Input Alias", default="",
        description="A name for this input (the label on the controller, "
                    "say). It is shown in the list when the action is "
                    "folded")


_tgt_cache = []


def _target_items(self, context):
    """The banks of the owning configuration, for the Target Bank menu."""
    items = []
    try:
        s = self.id_data.joydriver
        top = max(s.bank_count, self.target)
        for b in range(1, top + 1):
            items.append((str(b), _bank_name(s, b), "", b))
    except Exception:  # noqa: BLE001
        items = [(str(self.target), "Bank %d" % self.target, "", self.target)]
    _tgt_cache[:] = items
    return _tgt_cache


def _target_get(self):
    return self.target


def _target_set(self, value):
    self.target = value


_VM_KINDS = [("ORBIT", "Orbit", "Rotate the view"),
             ("PAN", "Pan", "Move the view's centre"),
             ("ZOOM", "Zoom", "Move closer or further away"),
             ("OBJECT", "Object", "Move, rotate or scale the active or "
              "selected objects")]
_VM_AXES = [("X", "X", "Orbit: tilt up/down. Pan: right/left (absolute: "
             "world X)"),
            ("Y", "Y", "Orbit: roll. Pan: up/down (absolute: world Y)"),
            ("Z", "Z", "Orbit: turn left/right. Pan: forward/back "
             "(absolute: world Z)")]
_VM_MODES = [("SPEED", "Speed", "The input's deflection is a rate"),
             ("INCREMENT", "Increment", "Each push moves one step"),
             ("ABSOLUTE", "Absolute", "The input sets the value across a "
              "range")]
_VM_SOURCES = [("AXIS", "Axis", "A joystick axis"),
               ("HAT_X", "Hat X", "A hat, left / right"),
               ("HAT_Y", "Hat Y", "A hat, up / down"),
               ("BUTTON_PAIR", "Button Pair", "Two buttons, one for each "
                "direction"),
               ("MAPPING", "Driver Mapping", "An input of the Driver "
                "Mappings list, including a virtual joystick axis, hat or "
                "button pair")]


def _vm_defaults_update(self, context):
    from .viewmaps import defaults_for
    defaults_for(self)


class JOYDRIVER_ViewMap(PropertyGroup):
    enabled: BoolProperty(name="Active", default=True)
    transform: EnumProperty(name="Transform", items=_VM_KINDS,
                            default="ORBIT", update=_vm_defaults_update)
    axis: EnumProperty(name="Axis", items=_VM_AXES, default="Z",
                       update=_vm_defaults_update)
    mode: EnumProperty(name="Mode", items=_VM_MODES, default="SPEED")
    source: EnumProperty(name="Input", items=_VM_SOURCES, default="AXIS")
    device: IntProperty(name="Device", min=0, default=1)
    index: IntProperty(name="Index", min=1, default=1)
    device2: IntProperty(name="Device 2", min=0, default=1)
    index2: IntProperty(name="Index 2", min=1, default=1)
    src2: StringProperty(default="")
    mapping: StringProperty(name="Mapping")
    trigger: BoolProperty(name="Trigger", default=False,
                          description="The axis rests at -1 (a trigger): "
                                      "it reads 0 to 1")
    out_min: FloatProperty(default=-1.0)
    out_max: FloatProperty(default=1.0)
    invert: BoolProperty(name="Invert", default=False)
    deadzone: FloatProperty(name="Dead Zone", default=0.1, min=0.0,
                            max=0.95)
    speed: FloatProperty(
        name="Speed", default=90.0,
        description="Orbit: degrees per second at full deflection. Pan: "
                    "view distances per second. Zoom: how fast the distance "
                    "shrinks (1 = by a factor of e each second)")
    step: FloatProperty(
        name="Step", default=15.0, min=0.0,
        description="Orbit: degrees per push. Pan: fraction of the view "
                    "distance. Zoom: fraction closer (0.25 = 25%)")
    repeat: FloatProperty(
        name="Repeat", default=0.0, min=0.0, max=30.0,
        description="Steps per second while held (0 = one step per push)")
    range_min: FloatProperty(
        name="Min", default=-180.0,
        description="The value at the input's low end (degrees, world "
                    "units or distance)")
    range_max: FloatProperty(name="Max", default=180.0,
                             description="The value at the input's high end")
    hold_on: BoolProperty(
        name="Hold Button", default=False,
        description="This mapping works only while its Hold button is "
                    "held. Several mappings can use the same button")
    hold_device: IntProperty(name="Device", min=0, default=1)
    hold_index: IntProperty(name="Button", min=0, default=0)
    hold_mapping: StringProperty(
        name="Virtual Button",
        description="Use a virtual button of the Driver Mappings as the "
                    "Hold button")
    hold_learning: BoolProperty(default=False)
    banks_open: BoolProperty(
        name="Works in banks", default=False,
        description="Show the bank list")
    obj_chan: BoolVectorProperty(
        name="Channels", size=9, default=(False,) * 9,
        description="Which channels an Object mapping drives. Row by row: "
                    "X, Y, Z; each row Location, Rotation, Scale")
    obj_target: EnumProperty(
        name="Objects", default="ACTIVE",
        items=[("ACTIVE", "Active", "The active object"),
               ("SELECTED", "Selected", "Every selected object")])
    obj_speed: FloatVectorProperty(
        name="Speed", size=3, default=(2.0, 90.0, 1.0),
        description="Per second at full deflection: Location (units), "
                    "Rotation (degrees), Scale (added to the scale)")
    obj_step: FloatVectorProperty(
        name="Step", size=3, default=(1.0, 15.0, 0.1),
        description="Per push: Location (units), Rotation (degrees), "
                    "Scale (added to the scale)")
    obj_min: FloatVectorProperty(
        name="Min", size=3, default=(-5.0, -180.0, 0.1),
        description="The value at the input's low end")
    obj_max: FloatVectorProperty(
        name="Max", size=3, default=(5.0, 180.0, 3.0),
        description="The value at the input's high end")
    banks_off: StringProperty(
        name="Banks Off", default="",
        description="The banks this mapping does not work in (empty = all)")
    bank_row: IntProperty(default=0, min=0)
    learning: BoolProperty(default=False)
    learning2: BoolProperty(default=False)


class JOYDRIVER_BankSwitch(PropertyGroup):
    device: IntProperty(name="Device", min=0, default=1)
    button: IntProperty(name="Button", min=1, default=1)
    mode: EnumProperty(name="Mode", items=_BANK_MODES, default="SELECT")
    target: IntProperty(name="Target Bank", min=1, max=128, default=2)
    target_pick: EnumProperty(
        name="Target Bank", items=_target_items, get=_target_get,
        set=_target_set,
        description="The bank this button switches to")
    learning: BoolProperty(name="Learning", default=False)
    alias: StringProperty(
        name="Button Alias", default="",
        description="A name for this button (the label on the controller, "
                    "say). It is shown in the Banks list")
    virtual: StringProperty(
        name="Virtual", default="",
        description="A virtual button (or Button Set) of the mappings list "
                    "that works as this switch when it is clicked in the "
                    "controller view. Leave empty to use the Device and "
                    "Button")
    virtual_cell: IntProperty(
        name="Set Button", min=1, default=1,
        description="Which button of the Button Set presses this switch")


def _cfg_items(self, context):
    """The configurations to choose from: the scene's and the collections
    that have one."""
    from .common import _configured_collections
    items = [("S", "Scene", "The configuration of the scene itself",
              "SCENE_DATA", 0)]
    try:
        for k, coll in enumerate(_configured_collections(context.scene)):
            items.append(("C:" + coll.name_full, coll.name_full,
                          "The configuration of this collection",
                          "OUTLINER_COLLECTION", k + 1))
    except Exception:  # noqa: BLE001
        pass
    cur = getattr(self, "config_source", "")
    if cur and not any(it[0] == "C:" + cur for it in items):
        items.append(("C:" + cur, cur, "The configuration of this collection",
                      "OUTLINER_COLLECTION", len(items)))
    _cfg_cache[:] = items
    return items


_cfg_cache = []


def _cfg_get(self):
    _cfg_items(self, bpy.context)
    name = self.config_source
    for k, it in enumerate(_cfg_cache):
        if name and it[0] == "C:" + name:
            return k
    return 0


def _cfg_set(self, value):
    if 0 <= value < len(_cfg_cache):
        ident = _cfg_cache[value][0]
        self.config_source = "" if ident == "S" else ident[2:]


def _bank_list_update(self):
    """Selecting a bank in the list makes it the active bank (the tabs in
    the controller view follow)."""
    n = self.bank_list_index + 1
    if n != self.active_bank and n <= max(1, self.bank_count):
        from .banks import _set_bank
        _set_bank(_src_of(self.id_data), n)


def _bank_count_update(self, context):
    if self.active_bank > self.bank_count:
        self.active_bank = self.bank_count
    while len(self.bank_info) < self.bank_count:
        self.bank_info.add()


_filter_items_cache = []


_bank_pick_cache = []
_bank_slot_cache = []


def _bank_pick_items(self, context):
    """The banks of this configuration, for choosing one to export."""
    global _bank_pick_cache
    items = [(str(b), "%d: %s" % (b, _bank_name(self, b)), "")
             for b in range(0, max(1, self.bank_count) + 1)]
    _bank_pick_cache = _pad_items(self, "bank_export_pick", items,
                                  lambda k: "X%d" % k)
    return _bank_pick_cache


def _bank_slot_items(self, context):
    """The bank slots a bank file can be put into, and a new one."""
    global _bank_slot_cache
    items = [(str(b), "%d: %s" % (b, _bank_name(self, b)),
              "Put the bank here")
             for b in range(0, max(1, self.bank_count) + 1)]
    if self.bank_count < 128:
        items.append(("NEW", "New bank slot",
                      "Add a bank at the end of the list"))
    _bank_slot_cache = _pad_items(self, "bank_import_slot", items,
                                  lambda k: "X%d" % k)
    return _bank_slot_cache


@_guarded("the device filter", [("ALL", "All Inputs", "Show every mapping")])
def _filter_items(self, context):
    """Choices for the mapping-list filter: everything, each controller (the
    detected ones and any a mapping uses), Multi-Source and plain waves."""
    global _filter_items_cache
    devs = set(_rt["joys"])
    for m in self.mappings:
        devs |= _mapping_devices(m)
    items = [("ALL", "All Inputs", "Show every mapping")]
    for d in sorted(devs):
        name = _joy_info(d)[0] if d in _rt["joys"] else "not connected"
        items.append(("D%d" % d, "Device %d: %s" % (d, name),
                      "Mappings that read from this controller"))
    items.append(("MULTI", "Multi-Source",
                  "Multi-Source mappings, whichever controllers they use"))
    items.append(("VIRTUAL", "Virtual Inputs",
                  "Mappings driven by clicks in the controller view"))
    items.append(("WAVE", "Waves (no device)",
                  "Wave generators that run on their own"))
    _filter_items_cache = _pad_items(self, "device_filter", items,
                                     lambda k: "PAD%d" % k)
    return _filter_items_cache


_nick_busy = False


def _nick_update(self, context):
    """Tidy an alias (no quotes: it becomes part of a driver path) and
    remember it for new files."""
    global _nick_busy
    if _nick_busy:
        return
    clean = _clean(self.nick)
    if clean != self.nick:
        _nick_busy = True
        try:
            self.nick = clean
        finally:
            _nick_busy = False
    _remember(self.key, clean)


class JOYDRIVER_Nick(PropertyGroup):
    key: StringProperty(options={"HIDDEN"})
    nick: StringProperty(
        name="Alias", update=_nick_update,
        description="A short name for this controller. Learn uses it to "
                    "name mappings, for example Stick.B6")


def _slot_update(self, context):
    _rt["need_scan"] = True             # hand the device numbers out again


class JOYDRIVER_DeviceSlot(PropertyGroup):
    """A reserved device number: the device that keeps it, and nobody else
    can take it."""
    number: IntProperty(
        name="Number", min=1, default=1, update=_slot_update,
        description="The device number this device keeps. No other device "
                    "gets it, even while this one is unplugged")
    name: StringProperty(options={"HIDDEN"})
    vp: StringProperty(options={"HIDDEN"})        # USB vendor:product ids
    serial: StringProperty(options={"HIDDEN"})


def _vis_icon_update(self, context):
    _vis_image_update(self, context)


class JOYDRIVER_Bank(PropertyGroup):
    """A bank's name and color. Entry n - 1 belongs to bank n."""
    name: StringProperty(
        name="Name", default="",
        description="Name of this bank (empty shows Bank 1, Bank 2 ...)")
    color: FloatVectorProperty(
        name="Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.6, 0.6, 0.62),
        description="Color that marks this bank in the lists and views")
    muted: BoolProperty(
        name="Mute", default=False, update=_mutes_update,
        description="Mute the drivers of this bank")
    lock: BoolProperty(
        name="Lock", default=False,
        description="Lock the nodes of this bank in the controller view: "
                    "they can be looked at and selected but not changed")
    label: StringProperty(
        name="Label", default="", update=_vis_touch,
        description="Text shown on this bank's tab in the controller view. "
                    "Empty shows the bank's name")
    icon: StringProperty(
        name="Icon", subtype="FILE_PATH", update=_vis_icon_update,
        description="Picture shown on this bank's tab in the controller view "
                    "(PNG, JPG or SVG). Empty for none")


_VIS_SHOW = [
    ("ALWAYS", "Always", "Always drawn"),
    ("IDLE", "At Rest", "Drawn while the input is not pressed or moved"),
    ("ACTIVE", "Active", "Drawn while the input is pressed or moved"),
    ("POSITIVE", "Positive", "Drawn while the input is pushed positive "
                             "(an axis above 0, a hat right or up, the "
                             "positive button of a pair)"),
    ("NEGATIVE", "Negative", "Drawn while the input is pushed negative"),
    ("POS_X", "Positive X", "Drawn while the X input (the node's first "
                            "mapping) is pushed positive: right"),
    ("NEG_X", "Negative X", "Drawn while the X input is pushed negative: "
                            "left"),
    ("POS_Y", "Positive Y", "Drawn while the Y input (the node's second "
                            "mapping, of Two Axes or Two Hats) is pushed "
                            "positive: up"),
    ("NEG_Y", "Negative Y", "Drawn while the Y input is pushed negative: "
                            "down"),
    ("MAXIMUM", "Maximum", "Drawn while the input is at its positive end"),
    ("MINIMUM", "Minimum", "Drawn while the input is at its negative end"),
    ("MAX_X", "Maximum X", "Drawn while the X input is at its positive end"),
    ("MIN_X", "Minimum X", "Drawn while the X input is at its negative end"),
    ("MAX_Y", "Maximum Y", "Drawn while the Y input is at its positive end"),
    ("MIN_Y", "Minimum Y", "Drawn while the Y input is at its negative end"),
    ("EQUALS", "Equals", "Drawn while the output value equals the Compare "
                         "value"),
    ("GREATER", "Greater Than", "Drawn while the output value is above the "
                                "Compare value"),
    ("LESS", "Less Than", "Drawn while the output value is below the "
                          "Compare value"),
    ("GREATER_EQ", "Greater or Equal", "Drawn while the output value is "
                                       "at or above the Compare value"),
    ("LESS_EQ", "Less or Equal", "Drawn while the output value is at or "
                                 "below the Compare value"),
]


class JOYDRIVER_VPoint(PropertyGroup):
    """A curve handle. u runs along the line from its start (0) to its end
    (1), v sideways from it, both in units of the line's length, so the curve
    keeps its shape when the ends move."""
    u: FloatProperty(default=0.5)
    v: FloatProperty(default=0.0)


class JOYDRIVER_VInput(PropertyGroup):
    """One input of a Value text: a line that shows the output `ref` of the
    node `eid`."""
    eid: IntProperty(options={"HIDDEN"})
    uid: IntProperty(options={"HIDDEN"})        # names its pass-through output
    ref: StringProperty(name="Output", options={"HIDDEN"})
    label: StringProperty(
        name="Label", update=_vis_touch,
        description="Shown before the value (empty: the output's name)")


class JOYDRIVER_VSeg(PropertyGroup):
    """The look of one segment of a split node. Width and height are 0
    while the segment keeps the size of the piece it was cut from."""
    shape: EnumProperty(
        name="Shape", default="ORIGINAL", update=_vis_touch,
        items=[("ORIGINAL", "Original", "The piece the segment was cut from"),
               ("RECT", "Rectangle", "A rectangle"),
               ("CIRCLE", "Circle", "A circle (an ellipse when the width "
                                    "and height differ)")])
    w: FloatProperty(
        name="Width", default=0.0, min=0.0, soft_max=500.0, update=_vis_touch,
        description="Width of this segment (0 = the size it was cut at)")
    h: FloatProperty(
        name="Height", default=0.0, min=0.0, soft_max=500.0,
        update=_vis_touch,
        description="Height of this segment (0 = the size it was cut at)")


def _split_update(self, context):
    """Switching Split Segments on makes room for the segments' settings
    and pictures."""
    if self.split_segs:
        while len(self.seg_data) < 64:
            self.seg_data.add()
        while len(self.cells) < 4:
            self.cells.add()
    _vis_touch(self, context)


def _sync_points(points, n):
    """Make a list of curve handles `n` long. A new one goes into the middle
    of the longest gap; the last one is the first to go."""
    while len(points) > n:
        points.remove(len(points) - 1)
    while len(points) < n:
        chain = [(0.0, 0.0)] + [(q.u, q.v) for q in points] + [(1.0, 0.0)]
        k = max(range(len(chain) - 1),
                key=lambda i: (chain[i + 1][0] - chain[i][0]) ** 2
                + (chain[i + 1][1] - chain[i][1]) ** 2)
        a, b = chain[k], chain[k + 1]
        q = points.add()
        q.u, q.v = (a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5
        points.move(len(points) - 1, k)


def _curve_count_update(self, context):
    _sync_points(self.handles, self.curve_count)
    _vis_touch(self, context)


def _wire_count_update(self, context):
    _sync_points(self.wire_handles, self.wire_count)
    _vis_touch(self, context)


class JOYDRIVER_VLayer(PropertyGroup):
    """One picture of a view node. Layers are drawn in list order."""
    image: StringProperty(
        name="Image", subtype="FILE_PATH", update=_vis_image_update,
        description="PNG (transparency is kept), JPG or SVG file")
    show: EnumProperty(
        name="Show When", items=_VIS_SHOW, default="ALWAYS",
        update=_vis_touch,
        description="When this picture is drawn")
    compare: FloatProperty(
        name="Compare", default=0.0, update=_vis_touch,
        description="The value Equals, Greater Than and Less Than compare "
                    "the output to (in the mapping's output units)")
    margin: FloatProperty(
        name="Margin of Error", default=0.0, min=0.0, update=_vis_touch,
        description="Equals: how far the output may be from the Compare "
                    "value and still count (in the output's units). 0 is "
                    "automatic: half a step for Increment, else 0.001")
    end_margin: FloatProperty(
        name="Margin of Error", default=0.05, min=0.0, max=0.5,
        subtype="FACTOR", update=_vis_touch,
        description="Maximum and Minimum: how close to the end of its "
                    "travel the input must be (0.05 is the last 5%)")
    opacity: FloatProperty(
        name="Opacity", min=0.0, max=1.0, default=1.0, subtype="FACTOR",
        update=_vis_touch)
    fade: BoolProperty(
        name="Fade with Value", default=False, update=_vis_touch,
        description="Scale the opacity by how far the input is pushed, so "
                    "the picture fades in as a stick or trigger moves")
    fit: BoolProperty(
        name="Keep Aspect", default=True, update=_vis_touch,
        description="Fit the picture inside the node without stretching "
                    "it")


class JOYDRIVER_VCell(PropertyGroup):
    """The picture of one button of a Button Set node."""
    image: StringProperty(
        name="Image", subtype="FILE_PATH", update=_vis_image_update,
        description="PNG (transparency is kept), JPG or SVG file. Without "
                    "one the button is drawn as a box")


class JOYDRIVER_VElem(PropertyGroup):
    """One thing in the controller view: a button, stick, trigger ... that
    follows a mapping and shows its pictures."""
    name: StringProperty(name="Label", update=_vis_touch)
    kind: EnumProperty(
        name="Type", default="INPUT", update=_vis_touch,
        items=[("INPUT", "Input", "Follows a mapping and shows its state"),
               ("TEXT", "Text", "A label or a block of text"),
               ("VALUE", "Value", "Text that shows the output value of an "
                                  "input node it is connected to"),
               ("IMAGE", "Image", "A picture that does not react to input"),
               ("LINE", "Line", "A line, arrow or curve"),
               ("BOX", "Box", "A rectangle or ellipse")])
    text: StringProperty(
        name="Text", update=_vis_touch,
        description="The text. Type \\n for a new line; long text wraps to "
                    "the width of the box")
    font_size: FloatProperty(name="Size", default=16.0, min=4.0,
                             soft_max=96.0, update=_vis_touch,
                             description="Text size (scales with zoom)")
    align: EnumProperty(
        name="Align", default="LEFT", update=_vis_touch,
        items=[("LEFT", "Left", ""), ("CENTER", "Centre", ""),
               ("RIGHT", "Right", "")])
    text_color: FloatVectorProperty(
        name="Text Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.9, 0.9, 0.92), update=_vis_touch)
    shape_saved: StringProperty(options={"HIDDEN"})   # shape before a picture
    x2: FloatProperty(name="End X", default=0.0, update=_vis_touch)
    y2: FloatProperty(name="End Y", default=0.0, update=_vis_touch)
    bend: FloatProperty(
        name="Curve", default=0.0, update=_vis_touch,
        description="How far the middle of the line is pushed to the side "
                    "(0 = straight). Drag the middle handle in the view")
    thickness: FloatProperty(name="Thickness", default=3.0, min=0.5,
                             soft_max=30.0, update=_vis_touch)
    arrow: EnumProperty(
        name="Arrowheads", default="NONE", update=_vis_touch,
        items=[("NONE", "None", ""), ("END", "At End", ""),
               ("START", "At Start", ""), ("BOTH", "Both Ends", "")])
    line_color: FloatVectorProperty(
        name="Line Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.85, 0.85, 0.9), update=_vis_touch)
    dash: EnumProperty(
        name="Line Style", default="SOLID", update=_vis_touch,
        items=[("SOLID", "Solid", ""), ("DASHED", "Dashed", ""),
               ("DOTTED", "Dotted", "")])
    use_fill: BoolProperty(name="Fill", default=False, update=_vis_touch,
                           description="Fill the box with a color")
    fill_color: FloatVectorProperty(
        name="Fill Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.25, 0.3, 0.4), update=_vis_touch)
    fill_opacity: FloatProperty(name="Fill Opacity", default=0.5, min=0.0,
                                max=1.0, subtype="FACTOR",
                                update=_vis_touch)
    corner: FloatProperty(
        name="Corner Radius", default=0.0, min=0.0, soft_max=100.0,
        update=_vis_touch, description="Round the corners of a box")
    ellipse: BoolProperty(name="Ellipse", default=False, update=_vis_touch,
                          description="Draw an ellipse instead of a "
                                      "rectangle")
    tab: IntProperty(options={"HIDDEN"})        # uid of the tab it is on
    bank: IntProperty(name="Bank", default=0, min=0, max=128,
                      options={"HIDDEN"}, update=_vis_touch)
    hat_layout: EnumProperty(
        name="Hat Layout", update=_vis_touch, default="ONE",
        items=[("ONE", "One Hat",
                "The node is split in two halves for one hat or button "
                "pair"),
               ("TWO", "Two Hats",
                "An X splits the node in four: left and right for one "
                "hat or button pair, top and bottom for another")],
        description="How a hat or button pair node is divided")
    mapping_y: StringProperty(
        name="Mapping (Y)", update=_vis_touch,
        description="Two-axis: the virtual axis mapping that follows the "
                    "up and down drag (the Mapping above follows left and "
                    "right)")
    drag_mode: EnumProperty(
        name="Drag Mode", update=_vis_touch, default="LINEAR",
        items=[("LINEAR", "Single Axis",
                "The icon slides along one line and moves a virtual axis"),
               ("STICK", "Two Axes",
                "The icon moves up, down, left and right (two virtual "
                "axes)"),
               ("KNOB", "Knob",
                "The icon stays put and turns within a limited sweep"),
               ("ENCODER", "Encoder",
                "The icon stays put and turns without end; the axis "
                "follows how fast it is turned")],
        description="How dragging the node moves its virtual axis")
    drag_vertical: BoolProperty(
        name="Vertical", default=False, update=_vis_touch,
        description="Single axis: drag up and down instead of left and "
                    "right")
    drag_range: FloatProperty(
        name="Range", default=40.0, min=1.0, max=2000.0, update=_vis_touch,
        description="How far the icon can move from its origin (the axis "
                    "reaches its maximum there)")
    drag_circular: BoolProperty(
        name="Circular Limit", default=True, update=_vis_touch,
        description="Two axes: keep the icon within the Range as a circle "
                    "instead of a square")
    drag_return: BoolProperty(
        name="Return on Release", default=True, update=_vis_touch,
        description="Spring back to the origin (and the axis to 0) when "
                    "the mouse is let go")
    knob_sweep: FloatProperty(
        name="Sweep", default=270.0, min=10.0, max=720.0, update=_vis_touch,
        description="Knob: the full turn from its minimum to its maximum, "
                    "in degrees")
    middle_return: BoolProperty(
        name="Middle-Click Return", default=False, update=_vis_touch,
        description="Middle-click this node to send its input back to "
                    "its origin (a dragged icon returns to the middle; a "
                    "Speed or Increment value returns to its origin)")
    enc_limit: BoolProperty(
        name="Limit Rotation", default=False, update=_vis_touch,
        description="Encoder: stop turning at the end of the Sweep, like a "
                    "knob (it still counts ticks)")
    enc_per_rev: BoolProperty(
        name="Ticks per Rotation", default=False, update=_vis_touch,
        description="Give the encoder's resolution as ticks per full "
                    "rotation instead of degrees per tick")
    enc_ticks_rev: IntProperty(
        name="Ticks per Full Rotation", default=24, min=2, max=360,
        update=_vis_touch,
        description="Encoder: how many ticks one full turn of the icon makes")
    enc_tick_deg: FloatProperty(
        name="Degrees per Tick", default=15.0, min=1.0, max=180.0,
        update=_vis_touch,
        description="Encoder: how far the icon is turned for one tick")
    drag_range_y: FloatProperty(
        name="Range", default=40.0, min=1.0, max=2000.0, update=_vis_touch,
        description="Two axes: how far the icon can move up and down from "
                    "its origin")
    split_vertical: BoolProperty(
        name="Vertical Split", default=False, update=_vis_touch,
        description=("How a hat or button pair is split into two click "
                     "halves: left (negative) and right (positive), or when "
                     "on, bottom (negative) and top (positive)"))
    split_segs: BoolProperty(
        name="Split Segments", default=False, update=_split_update,
        description=("Draw each segment (the halves of a hat or button pair, "
                     "the four sides of two hats, the buttons of a button "
                     "set) as its own piece. Ctrl+drag a segment in the "
                     "layout to move it away; a wire joins it to its "
                     "original spot"))
    seg_offs: CollectionProperty(type=JOYDRIVER_VPoint)
    seg_data: CollectionProperty(type=JOYDRIVER_VSeg)
    seg_active: IntProperty(
        name="Segment", default=0, min=0, max=63, update=_vis_touch,
        description="The segment whose shape, size and picture are shown "
                    "below (Ctrl+click or Ctrl+drag a segment to pick it "
                    "in the layout)")
    seg_wire_color: FloatVectorProperty(
        name="Wire Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.75, 0.8, 0.95), update=_vis_touch,
        description="Color of the wire from a moved segment to its "
                    "original spot")
    seg_wire_thickness: FloatProperty(
        name="Wire Thickness", default=2.0, min=0.5, soft_max=12.0,
        update=_vis_touch,
        description="Thickness of the segment wires (view units)")
    use_seg_wire_active: BoolProperty(
        name="Activation Color", default=False, update=_vis_touch,
        description="Give a segment's wire another color while that "
                    "segment is pressed")
    seg_wire_active_color: FloatVectorProperty(
        name="Active Wire Color", subtype="COLOR_GAMMA", size=3, min=0.0,
        max=1.0, default=(1.0, 0.85, 0.2), update=_vis_touch,
        description="Color of a segment's wire while the segment is pressed")
    use_wire_active: BoolProperty(
        name="Activation Color", default=False, update=_vis_touch,
        description="Give the wire another color while the input it is "
                    "connected to is active")
    wire_active_color: FloatVectorProperty(
        name="Active Wire Color", subtype="COLOR_GAMMA", size=3, min=0.0,
        max=1.0, default=(1.0, 0.85, 0.2), update=_vis_touch,
        description="Color of the wire while its input is active")
    cells: CollectionProperty(type=JOYDRIVER_VCell)
    set_layout: EnumProperty(
        name="Arrangement", default="GRID", update=_vis_touch,
        items=[("GRID", "Grid", "Rows and columns"),
               ("PIE", "Pie", "Wedges around a circle, the first at the "
                "top, going clockwise"),
               ("BEADS", "Beads", "A ring of round buttons, the first at "
                "the top, going clockwise")])
    grid_by: EnumProperty(
        name="Layout", default="COLUMNS", update=_vis_touch,
        items=[("COLUMNS", "Columns", "Set how many columns the buttons of "
                "a Button Set are laid out in"),
               ("ROWS", "Rows", "Set how many rows the buttons of a Button "
                "Set are laid out in")])
    grid_lines: IntProperty(
        name="Count", min=1, max=64, default=2, update=_vis_touch,
        description="How many columns (or rows) the Button Set is laid "
                    "out in. The other direction follows from the number "
                    "of buttons")
    show_divider: BoolProperty(
        name="Show Divider", default=True, update=_vis_touch,
        description="Draw the dividing line (or X) between the halves of a "
                    "split hat, button pair or axis")
    show_value: BoolProperty(
        name="Show Value", default=False, update=_vis_touch,
        description="Write the mapping's output value on the node")
    value_digits: IntProperty(
        name="Decimals", default=2, min=0, max=6, update=_vis_touch,
        description="Decimal places of the value shown")
    handles: CollectionProperty(type=JOYDRIVER_VPoint)
    curve_count: IntProperty(
        name="Curve Handles", default=0, min=0, max=32,
        update=_curve_count_update,
        description="How many handles bend the line (0 = straight). Drag "
                    "them in the view; the curve passes through them")
    wire_handles: CollectionProperty(type=JOYDRIVER_VPoint)
    wire_count: IntProperty(
        name="Wire Handles", default=0, min=0, max=32,
        update=_wire_count_update,
        description="How many handles bend the connecting line (0 = the "
                    "usual node curve). Select the text and drag them")
    use_outline: BoolProperty(
        name="Outline", default=False, update=_vis_touch,
        description="Draw a border around the text box")
    wire_color: FloatVectorProperty(
        name="Wire Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.75, 0.8, 0.95), update=_vis_touch,
        description="Color of the line that connects this text to its input")
    wire_thickness: FloatProperty(
        name="Wire Thickness", default=2.5, min=0.5, soft_max=12.0,
        update=_vis_touch,
        description="Thickness of the connecting line (view units)")
    eid: IntProperty(options={"HIDDEN"})          # 0 until something connects
    source_eid: IntProperty(options={"HIDDEN"})   # the element a Value reads
    val_in: CollectionProperty(type=JOYDRIVER_VInput)
    val_active: IntProperty(options={"HIDDEN"})
    sock_show: BoolProperty(
        name="Show Sockets", default=False, update=_vis_touch,
        description="Always show this node's sockets (otherwise only the "
                    "connected ones show, and all while you hover over it "
                    "or drag a wire)")
    sock_labels: BoolProperty(
        name="Show Socket Labels", default=False, update=_vis_touch,
        description="Always show the labels of this node's sockets "
                    "(otherwise only while it is selected or a wire is "
                    "being dragged)")
    sock_values: BoolProperty(
        name="Show Socket Values", default=False, update=_vis_touch,
        description="Write the value beside each socket (what comes in, "
                    "what goes out)")
    show_expr: BoolProperty(
        name="Show Expression", default=False, update=_vis_touch,
        description="A Math node set to an expression writes it on the "
                    "node")
    anc_a: IntProperty(options={"HIDDEN"})        # a line's start sticks to
    anc_a_pt: IntProperty(options={"HIDDEN"})     # this node (eid) and point
    anc_b: IntProperty(options={"HIDDEN"})
    anc_b_pt: IntProperty(options={"HIDDEN"})
    parent_eid: IntProperty(options={"HIDDEN"})   # the element this one follows
    visible: BoolProperty(
        name="Visible", default=True, update=_vis_touch,
        description="Show the node in the controller view (it stays in "
                    "the list)")
    rot: FloatProperty(
        name="Rotation", default=0.0, min=-360.0, max=360.0, update=_vis_touch,
        description="Turn the node around its centre, in degrees "
                    "(counter-clockwise)")
    shear: FloatProperty(
        name="Shear", default=0.0, min=-80.0, max=80.0, update=_vis_touch,
        description="Slant the node sideways, in degrees")
    flip_x: BoolProperty(name="Flip Horizontal", default=False,
                         update=_vis_touch,
                         description="Mirror the node left to right")
    flip_y: BoolProperty(name="Flip Vertical", default=False,
                         update=_vis_touch,
                         description="Mirror the node top to bottom")
    bank_pick: EnumProperty(
        name="Bank", items=_bank_items, get=_bank_get, set=_bank_set,
        description="The node is only shown while this bank is active. "
                    "All = always shown")
    mapping: StringProperty(
        name="Input", update=_vis_mapping_update,
        description="The mapping this node follows")
    x: FloatProperty(name="X", default=0.0, update=_vis_touch)
    y: FloatProperty(name="Y", default=0.0, update=_vis_touch)
    w: FloatProperty(name="Width", default=80.0, min=4.0, update=_vis_touch)
    h: FloatProperty(name="Height", default=80.0, min=4.0, update=_vis_touch)
    shape: EnumProperty(
        name="Shape", update=_vis_touch, default="BOX",
        items=[("NONE", "None", "Draw only the pictures"),
               ("BOX", "Box", "A rounded box behind the pictures"),
               ("CIRCLE", "Circle", "A circle behind the pictures"),
               ("CROSS", "D-Pad (Cross)",
                "A cross, like a D-pad. Turn it with Rotation"),
               ("HALF", "Half Circle",
                "A half circle, flat side down. Turn it with Rotation"),
               ("TRIGGER", "Trigger",
                "A square with a half circle cut out of its top edge. "
                "Turn it with Rotation")])
    color: FloatVectorProperty(
        name="Positive", subtype="COLOR_GAMMA", size=3, min=0.0,
        max=1.0, default=(0.35, 0.65, 1.0), update=_vis_touch,
        description="Color of the shape as the input moves positive (a "
                    "pressed button counts as positive)")
    use_pos: BoolProperty(name="Positive", default=True, update=_vis_touch,
                          description="Color the shape for positive values "
                                      "(off: it stays at the Rest color)")
    use_rest: BoolProperty(name="Rest", default=False, update=_vis_touch,
                           description="Use your own color at rest")
    color_rest: FloatVectorProperty(
        name="Rest", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.19, 0.19, 0.21), update=_vis_touch,
        description="Color of the shape while the input is at rest")
    use_neg: BoolProperty(name="Negative", default=False, update=_vis_touch,
                          description="Use your own color for negative "
                                      "values (else the Positive color)")
    color_neg: FloatVectorProperty(
        name="Negative", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(1.0, 0.55, 0.25), update=_vis_touch,
        description="Color of the shape as the input moves negative")
    use_max: BoolProperty(name="Maximum", default=False, update=_vis_touch,
                          description="Use your own color when the input "
                                      "is at its positive maximum")
    color_max: FloatVectorProperty(
        name="Maximum", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(1.0, 1.0, 1.0), update=_vis_touch,
        description="Color of the shape when the input is fully positive")
    use_min: BoolProperty(name="Minimum", default=False, update=_vis_touch,
                          description="Use your own color when the input "
                                      "is at its negative minimum")
    color_min: FloatVectorProperty(
        name="Minimum", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(1.0, 0.2, 0.2), update=_vis_touch,
        description="Color of the shape when the input is fully negative")
    show_label: BoolProperty(name="Show Label", default=True,
                             update=_vis_touch)
    fit_text: BoolProperty(
        name="Fit Text", default=True, update=_vis_touch,
        description="Size the text to the box (or the input node), with "
                    "a margin, instead of using the Size setting")
    col_view: EnumProperty(
        name="Look", default="SIMPLE", update=_vis_touch,
        items=[("WHEEL", "Wheel", "A colour wheel; Shift+drag changes the "
                "value", "", 0),
               ("SIMPLE", "Simple", "A colour wheel with a value strip and "
                "a swatch", "", 1),
               ("BARS", "Bars", "One bar for each value: click or pull", "",
                2),
               ("ADVANCED", "Advanced", "Wheel, value strip, bars with "
                "RGB / HSV / HSL tabs, and a hex field", "", 3)],
        description="How a Color Picker node looks and is used")
    col_tab: EnumProperty(
        name="Bars", default="RGB", update=_vis_touch,
        items=[("RGB", "RGB", "", "", 0), ("HSV", "HSV", "", "", 1),
               ("HSL", "HSL", "", "", 2)],
        description="Which values the bars of the Advanced look show")
    eye_home_set: BoolProperty(options={"HIDDEN"}, default=False)
    eye_hx: FloatProperty(options={"HIDDEN"})
    eye_hy: FloatProperty(options={"HIDDEN"})
    eye_unlimited: BoolProperty(
        name="Unlimited", default=True, update=_vis_touch,
        description="The Eyedropper can be dragged anywhere. Off: it can "
                    "only travel the distances below from its home")
    eye_l: FloatProperty(name="Left", default=200.0, min=0.0,
                         update=_vis_touch,
                         description="How far left of home it can go")
    eye_r: FloatProperty(name="Right", default=200.0, min=0.0,
                         update=_vis_touch,
                         description="How far right of home it can go")
    eye_u: FloatProperty(name="Up", default=200.0, min=0.0,
                         update=_vis_touch,
                         description="How far above home it can go")
    eye_d: FloatProperty(name="Down", default=200.0, min=0.0,
                         update=_vis_touch,
                         description="How far below home it can go")
    eye_lock_pic: BoolProperty(
        name="Lock to Picture", default=False, update=_vis_touch,
        description="Keep the crosshair inside one picture node and read "
                    "colours from that picture only")
    eye_pic_eid: IntProperty(options={"HIDDEN"})
    eye_hide_box: BoolProperty(
        name="Hide Boundary", default=False, update=_vis_touch,
        description="Show only the circle: no background, bars or fields "
                    "(the label has its own switch)")
    eye_tol: FloatProperty(
        name="Tolerance", default=0.0, min=0.0, max=100.0,
        update=_vis_touch,
        description="Radius, in view units, of the circle the Eyedropper "
                    "averages the colour over. 0 reads the single pixel "
                    "under the crosshair")
    layers: CollectionProperty(type=JOYDRIVER_VLayer)
    active_layer: IntProperty(options={"HIDDEN"})


class JOYDRIVER_VTab(PropertyGroup):
    """A tab of the controller view."""
    name: StringProperty(name="Name", default="Controller",
                         update=_vis_touch)
    uid: IntProperty(options={"HIDDEN"})
    lock: BoolProperty(
        name="Lock", default=False, update=_vis_touch,
        description="Lock this layout against editing. You can still "
                    "select things and copy their drivers")
    bank: IntProperty(
        name="Bank", min=0, default=0, update=_vis_touch,
        description="Bank this tab belongs to (0 = none). The tab takes "
                    "the bank's color, and can open when the bank becomes "
                    "active (Follow Bank)")
    device: IntProperty(
        name="Device", min=0, default=0, update=_vis_touch,
        description="Controller this tab is for (0 = any). Used when adding "
                    "nodes for every mapping")
    bank_pick: EnumProperty(
        name="Bank", items=_bank_items, get=_bank_get, set=_bank_set,
        description="All = the tab is not tied to a bank. Otherwise it takes "
                    "the bank's color and can open when the bank becomes "
                    "active (Follow Bank)")
    label: StringProperty(
        name="Label", default="", update=_vis_touch,
        description="Text shown on the tab. Empty shows the name")
    icon: StringProperty(
        name="Icon", subtype="FILE_PATH", update=_vis_icon_update,
        description="Picture shown on the tab (PNG, JPG or SVG). Empty for "
                    "none")
    use_color: BoolProperty(
        name="Custom Color", default=False, update=_vis_touch,
        description="Color the tab with its own color instead of its "
                    "bank's (a tab with neither is grey)")
    color: FloatVectorProperty(
        name="Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
        default=(0.45, 0.45, 0.5), update=_vis_touch)


class JOYDRIVER_Settings(PropertyGroup):
    nicks: CollectionProperty(type=JOYDRIVER_Nick)
    device_slots: CollectionProperty(type=JOYDRIVER_DeviceSlot)
    auto_name: BoolProperty(
        name="Name from Input", default=True,
        description="When Learn Input finishes, rename the mapping after "
                    "the device and input, for example Stick.B6 (button 6), "
                    "Stick.A2 (axis 2) or Stick.Hx1 / Stick.Hy1 (hat 1)")
    name_format: StringProperty(
        name="Name Format", default=DEFAULT_FORMAT,
        description="How Learn names a mapping. {device} is the alias, "
                    "{dev} the device number, {kind} A (axis), B (button) or "
                    "Hx / Hy (hat), {n} the input number")
    idx_base: IntProperty(options={"HIDDEN"})   # 1 once numbers start at 1
    use_midi: BoolProperty(
        name="MIDI Devices", default=True,
        description="Read MIDI input ports as devices. Turn off to leave "
                    "them free for another program")
    enabled: BoolProperty(name="Enable", default=False,
                          description="Poll the joystick and update mappings")
    rate: IntProperty(name="Poll Rate (Hz)", default=60, min=10, max=240)
    live_ui: BoolProperty(name="Live Display", default=True,
                          description=("Continuously redraw the live monitor. "
                                       "Turn off for best performance"))
    min_change: FloatProperty(
        name="Min Change", default=0.0005, min=0.0, max=0.05, precision=4,
        subtype="FACTOR",
        description=("Ignore output changes smaller than this fraction of the "
                     "mapping's output range. Higher = less jitter and a "
                     "faster viewport"))
    update_method: EnumProperty(
        name="Update Method",
        items=[
            ("TAG", "Tag + Redraw", "Default: tag the data source and redraw "
             "the viewports"),
            ("TAG_ONLY", "Tag Only", "Tag the data source, no explicit redraw"),
            ("REDRAW_ONLY", "Redraw Only (test)",
             "Control test: redraw but do NOT tag. Drivers will not update"),
            ("EVAL", "Tag + Evaluate + Redraw (test)",
             "Also evaluate the dependency graph immediately and time it"),
        ],
        default="TAG",
        description="Diagnostic: how a changed value is pushed to Blender")
    show_stats: BoolProperty(
        name="Show Performance Stats", default=False,
        description="Show timing of the poll loop to diagnose lag")
    force_update: BoolProperty(
        name="Force Full Update (slow)", default=False,
        description=("Compatibility fallback: also re-evaluate the whole scene "
                     "on every change. Only enable if drivers stop updating"))
    device_filter: EnumProperty(
        name="Show", items=_filter_items,
        description="Only list the mappings that use this controller")
    mappings: CollectionProperty(type=JOYDRIVER_Mapping)
    bank_export_pick: EnumProperty(
        name="Bank", items=_bank_pick_items,
        description="The bank to save to a file")
    bank_export_zero: BoolProperty(
        name="Include Bank 0", default=False,
        description="Merge Bank 0 (what is shared by every bank) into the "
                    "file with the chosen bank. Imported, it all goes into "
                    "the one slot you pick")
    bank_export_name: StringProperty(
        name="Name", default="",
        description="Name of the file (empty: the bank's name)")
    bank_import_file: StringProperty(
        name="File", subtype="FILE_PATH", default="",
        description="A bank file saved by Export Bank")
    bank_import_slot: EnumProperty(
        name="Into", items=_bank_slot_items,
        description="The bank slot to put the file's bank in")
    bank_import_replace: BoolProperty(
        name="Replace what is there", default=False,
        description="Remove what the slot already holds first. Off: the "
                    "imported items are added to it")
    bank_count: IntProperty(
        name="Banks", default=2, min=1, max=128, update=_bank_count_update,
        description="How many banks (sets of mappings) are available")
    active_bank: IntProperty(
        name="Active Bank", default=1, min=0, max=128,
        description="The bank in use. 0 is All: every mapping is active, "
                    "whatever bank it belongs to")
    vis_flt_images: BoolProperty(name="Images", default=True,
                                 description="Show images in the Nodes list")
    vis_flt_text: BoolProperty(name="Text", default=True,
                               description="Show labels and text blocks in the Nodes list")
    vis_flt_drawings: BoolProperty(name="Drawings", default=True,
                                   description="Show lines, arrows and boxes in the Nodes list")
    vis_flt_virtual: BoolProperty(
        name="Virtual Only", default=False,
        description="Show only the nodes of virtual mappings in the "
                    "Nodes list")
    vis_flt_banks: BoolProperty(name="Other Banks", default=True,
                                description="Show nodes of banks other than the active one in the Nodes list")
    vis_next_eid: IntProperty(default=1, options={"HIDDEN"})
    bank_all_lock: BoolProperty(
        name="Lock All", default=False,
        description="Lock the nodes of bank All in the controller view")
    curve_mig: BoolProperty(default=False, options={"HIDDEN"})
    configured: BoolProperty(
        name="Own Configuration", default=False,
        description="This collection has a BlendJoy configuration of its own "
                    "(mappings, banks, actions and controller view)")
    carrier: PointerProperty(
        type=getattr(bpy.types, "Text", None),
        description="Where this collection's drivers read their values; "
                    "it travels with the collection")
    config_items: CollectionProperty(type=JOYDRIVER_ConfigItem)
    linked_state: CollectionProperty(type=JOYDRIVER_LinkedState)
    config_index: IntProperty(default=0, min=0, options={"HIDDEN"},
                              update=_config_index_update)
    restrict_to_collection: BoolProperty(
        name="Only Drive Its Own Collection", default=False,
        description="Refuse to drive properties of objects outside this "
                    "collection (nested collections and their contents "
                    "count as inside)")
    sync_outliner: BoolProperty(
        name="Follow Outliner Selection", default=False,
        update=lambda self, ctx: _rt["ol_last"].pop(self.id_data.name, None),
        description="Switch to the configuration of the collection you "
                    "select in the Outliner, or of the collection that "
                    "holds the object you select. Only collections in the "
                    "list are followed")
    mute_other_configs: BoolProperty(
        name="Mute Other Configurations", default=False,
        update=lambda self, ctx: _mute_cfgs_update(self, ctx),
        description="Mute the drivers of every configuration except the one "
                    "chosen above (the scene's or a collection's), so only "
                    "that one stays live")
    config_source: StringProperty(
        update=lambda self, ctx: _mute_cfgs_update(self, ctx),
        options={"HIDDEN"},
        description="The collection whose configuration the panels show "
                    "(empty: the scene's)")
    config_pick: EnumProperty(
        name="Configuration", items=_cfg_items, get=_cfg_get, set=_cfg_set,
        description="Which configuration the panels edit: the scene's or "
                    "that of a collection")
    elem_bank_mig: BoolProperty(default=False, options={"HIDDEN"})
    wave_toggle_mig: BoolProperty(default=False, options={"HIDDEN"})
    num_mig: BoolProperty(default=False, options={"HIDDEN"})
    bank_list_index: IntProperty(default=0, min=0, options={"HIDDEN"},
                                 update=lambda self, ctx: _bank_list_update(self))
    bank_all_label: StringProperty(
        name="Label", update=_vis_touch,
        description="Text on the All tab in the controller view. Empty "
                    "shows All")
    bank_all_icon: StringProperty(
        name="Icon", subtype="FILE_PATH", update=_vis_icon_update,
        description="Picture on the All tab in the controller view")
    bank_switches: CollectionProperty(type=JOYDRIVER_BankSwitch)
    bank_info: CollectionProperty(type=JOYDRIVER_Bank)
    vis_tabs: CollectionProperty(type=JOYDRIVER_VTab)
    vis_active_tab: IntProperty(options={"HIDDEN"}, update=_vis_touch)
    vis_elems: CollectionProperty(type=JOYDRIVER_VElem)
    vis_active_elem: IntProperty(options={"HIDDEN"},
                                 update=_vis_elem_update)
    vis_next_uid: IntProperty(options={"HIDDEN"}, default=1)
    vis_follow_bank: BoolProperty(
        name="Follow Bank", default=False,
        description="Open the tab linked to a bank when that bank becomes "
                    "active")
    vis_snap: FloatProperty(
        name="Snap", min=0.0, max=100.0, default=5.0,
        description="Moving and resizing nodes snaps to this step "
                    "(0 = free)")
    vis_grid: BoolProperty(name="Grid", default=True, update=_vis_touch)
    vis_pic_fix: BoolProperty(
        name="Correct Picture Brightness", default=True,
        update=_vis_fix_update,
        description="Pictures drawn in the view can come out darker than "
                    "the file. This loads them without the color "
                    "conversion. Turn it off if they look too bright")
    vis_sock_show: BoolProperty(
        name="Show All Sockets", default=False, update=_vis_touch,
        description="Show every node's sockets, connected or not")
    vis_sock_labels: BoolProperty(
        name="Show All Socket Labels", default=False, update=_vis_touch,
        description="Show the labels of every node's sockets")
    vis_show_banks: BoolProperty(
        name="Bank Strip", default=True, update=_vis_touch,
        description="Show the bank names and colors along the bottom of "
                    "the view")
    vis_label_pos: EnumProperty(
        name="Label Position", default="RIGHT", update=_vis_touch,
        items=[("ABOVE", "Above", "The label above the picture"),
               ("BELOW", "Below", "The label below the picture"),
               ("LEFT", "Left", "The label left of the picture"),
               ("RIGHT", "Right", "The label right of the picture")],
        description="Where the label goes relative to the picture, on the "
                    "bank tabs and the tabs along the top")
    vis_tab_height: IntProperty(
        name="Tab Height", default=60, min=20, max=240, update=_vis_touch,
        subtype="PIXEL", description="Height of the tabs along the top of "
                                     "the controller view")
    vis_tab_font: IntProperty(
        name="Tab Font Size", default=14, min=8, max=60, update=_vis_touch,
        description="Text size of the tabs along the top of the view")
    vis_bank_height: IntProperty(
        name="Bank Tab Height", default=60, min=20, max=240, update=_vis_touch,
        subtype="PIXEL",
        description="Height of the bank tabs in the controller view")
    vis_bank_font: IntProperty(
        name="Bank Font Size", default=14, min=8, max=60, update=_vis_touch,
        description="Text size of the bank tabs in the controller view")
    drivers_muted: BoolProperty(
        name="Mute Drivers", default=False, update=_mutes_update,
        description="Mute every BlendJoy driver. Drivers override "
                    "keyframes, so mute them to play back what you keyed")
    muted_banks: IntProperty(
        name="Muted Banks", default=0, min=0, options={"HIDDEN"},
        update=_mutes_update,
        description="Bit mask of the banks whose drivers are muted")
    mute_inactive_banks: BoolProperty(
        name="Mute Inactive Banks", default=False, update=_mutes_update,
        description="Mute the drivers of every bank except the active one, "
                    "so the active bank stays live while the rest play "
                    "back their keyframes")
    actions: CollectionProperty(type=JOYDRIVER_Action)
    active_action: IntProperty(default=0, min=0)
    viewmaps: CollectionProperty(type=JOYDRIVER_ViewMap)
    active_viewmap: IntProperty(default=0, min=0)
    map_flt_controller: BoolProperty(
        name="Controllers", default=True,
        description="Show the controller inputs (axes, buttons, hats, "
                    "encoders, button sets) in the list")
    map_flt_values: BoolProperty(
        name="Values", default=True,
        description="Show the value mappings (numbers, lists, colors, "
                    "random, waves, animations, transforms, multi-source, "
                    "frame numbers)")
    map_flt_logic: BoolProperty(
        name="Logic and Math", default=True,
        description="Show the logic gates, comparators and math mappings")
    map_flt_ext: BoolProperty(
        name="Add-ons", default=False,
        description="Show the values other add-ons supply (they have "
                    "their own panels)")
    map_flt_nodes: BoolProperty(
        name="Layout Nodes", default=False,
        description="Show the nodes that only exist in the layout")
    driver_maps_on: BoolProperty(
        name="Driver Mappings On", default=True,
        description="Off: the driver mappings stop reading their inputs "
                    "(their outputs stay where they were)")
    command_maps_on: BoolProperty(
        name="Command Mappings On", default=True,
        description="Off: the command mappings do nothing")
    view_maps_on: BoolProperty(
        name="Viewport Mappings On", default=True,
        description="Off: the viewport mappings do nothing")
    pickup: BoolProperty(
        name="Avoid Jumps", default=False,
        description=("After switching banks, a mapping stays frozen until "
                     "its input reaches the value it was holding, so "
                     "controlled properties do not snap to the stick"))
    active_index: IntProperty(default=0, update=_active_index_update)

    profile_device: EnumProperty(
        name="Controller", items=_device_items,
        description="Controller that profiles are saved from / loaded onto")
    profile_pick: EnumProperty(name="Profile", items=_profile_items)
    profile_name: StringProperty(
        name="Save As", default="",
        description="Profile name (blank = controller name)")
    preset_pick: EnumProperty(name="Preset", items=_preset_items)
    preset_name: StringProperty(
        name="Save As", default="",
        description="Preset name (blank = controller name)")
    preset_overwrite: BoolProperty(
        name="Overwrite Same Name", default=False,
        description=("Replace a preset with the same name. Off: a number is "
                     "added to the name so nothing is overwritten"))
    profile_all: BoolProperty(
        name="Show Profiles for All Controllers", default=False)
    auto_load: BoolProperty(
        name="Auto-Load Profile on Connect", default=False,
        description=("When a controller with an auto-load profile connects "
                     "(or polling is enabled), apply that profile to this "
                     "scene. Overwrites same-named mappings"))

