# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: property groups and their update callbacks."""

from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import PropertyGroup

from .common import (
    _carrier,
    _default_range,
    _eff_source,
    _rewrite_driver_paths,
    _rt,
)
from .common import _guarded, _mapping_devices, _pad_items
from .icons import _icon_reset
from .nicknames import DEFAULT_FORMAT, _clean, _remember
from .keying import _apply_mutes
from .profiles import _device_items, _joy_info, _profile_items


_renaming = False


def _name_update(self, context):
    """Keep mapping names unique/safe and fix drivers on rename."""
    global _renaming
    if _renaming:
        return
    sc = self.id_data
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
        carrier = _carrier()
        if old in carrier:
            carrier[new] = carrier[old]
            del carrier[old]
        if (sc.name, old) in _rt["out"]:
            _rt["out"][(sc.name, new)] = _rt["out"].pop((sc.name, old))
        for tag in ("A", "B"):
            if (sc.name, old + "#" + tag) in _rt["out"]:
                _rt["out"][(sc.name, new + "#" + tag)] = _rt["out"].pop(
                    (sc.name, old + "#" + tag))
        _rewrite_driver_paths(sc, old, new)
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
        self.sub_b.index = 2            # a sensible second input to start
    if old != new:
        if (self.out_min, self.out_max) == _default_range(
                old, self.out_degrees):
            self.out_min, self.out_max = _default_range(
                new, self.out_degrees)
        self.prev_source = new


def _mutes_update(self, context):
    """Re-apply every mute switch (all, per mapping, per bank) to the
    BlendJoy drivers so keyframes can play back where a driver is muted."""
    _apply_mutes(context.scene)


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
            ("MULTI", "Multi-Source",
             "Read two inputs at the same time, each with its own settings, "
             "and combine them"))
    return items


def _input_annotations(multi):
    """The settings of one input. A mapping has them, and so does each half
    (Source A and Source B) of a Multi-Source mapping."""
    return {
        "prev_source": StringProperty(options={"HIDDEN"}, default="AXIS"),
        "device": IntProperty(name="Device", min=1, default=1,
                            description="Device number, from 1 (see the "
                                        "device list)"),
        "source": EnumProperty(
            name="Source", items=_source_items(multi), default="AXIS",
            update=_source_update),
        "index": IntProperty(name="Index", min=1, default=1,
                            description="Axis, button or hat number, from 1"),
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
                 "the other subtracts it, stopping at the Limit"),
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
                 "Each press adds the Step to the output until the Limit is "
                 "reached; the next press returns it to zero"),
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
                        "is on). Use a negative step to count downwards"),
        "step_limit": FloatProperty(
            name="Limit", default=1.0,
            description="The value at which counting stops. The press after "
                        "this value is reached returns the output to zero"),
        "out_min": FloatProperty(name="Output Min", default=-1.0),
        "out_max": FloatProperty(name="Output Max", default=1.0),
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
            default="ALWAYS",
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


class JOYDRIVER_SubInput(PropertyGroup):
    """One half of a Multi-Source mapping: a complete input of its own."""
    __annotations__ = _input_annotations(False)


def _icon_update(self, context):
    _icon_reset()


def _mapping_annotations():
    return {
        "name": StringProperty(name="Name", default="Input", update=_name_update),
        "prev_name": StringProperty(options={"HIDDEN"}),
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
        "bank": IntProperty(
            name="Bank", min=0, max=16, default=0, update=_mutes_update,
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
        "device2": IntProperty(name="Device", min=1, default=1,
                             description="Device number of the second input"),
        "index2": IntProperty(name="Index", min=1, default=1,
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
            ]),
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
]
_ACTION_INPUTS = [
    ("BUTTON", "Button", ""),
    ("HAT_UP", "Hat Up", ""),
    ("HAT_DOWN", "Hat Down", ""),
    ("HAT_LEFT", "Hat Left", ""),
    ("HAT_RIGHT", "Hat Right", ""),
]


class JOYDRIVER_Action(PropertyGroup):
    kind: EnumProperty(name="Action", items=_ACTION_KINDS, default="KEY")
    device: IntProperty(name="Device", min=1, default=1)
    input: EnumProperty(name="Input", items=_ACTION_INPUTS, default="BUTTON")
    index: IntProperty(name="Index", min=1, default=1,
                       description="Button number, or hat number (from 1)")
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
    mute_bank: IntProperty(name="Bank", default=1, min=1, max=16)
    mute_mapping: StringProperty(name="Mapping")
    learning: BoolProperty(name="Learning", default=False)


class JOYDRIVER_BankSwitch(PropertyGroup):
    device: IntProperty(name="Device", min=1, default=1)
    button: IntProperty(name="Button", min=1, default=1)
    mode: EnumProperty(name="Mode", items=_BANK_MODES, default="SELECT")
    target: IntProperty(name="Target Bank", min=1, max=16, default=2)
    learning: BoolProperty(name="Learning", default=False)


def _bank_count_update(self, context):
    if self.active_bank > self.bank_count:
        self.active_bank = self.bank_count


_filter_items_cache = []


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
    items.append(("WAVE", "Waves (no device)",
                  "Wave generators that run on their own"))
    _filter_items_cache = _pad_items(self, "device_filter", items,
                                     lambda k: "PAD%d" % k)
    return _filter_items_cache


_nick_busy = False


def _nick_update(self, context):
    """Tidy a nickname (no quotes: it becomes part of a driver path) and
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
        name="Nickname", update=_nick_update,
        description="A short name for this controller. Learn uses it to "
                    "name mappings, for example Stick.B6")


class JOYDRIVER_Settings(PropertyGroup):
    nicks: CollectionProperty(type=JOYDRIVER_Nick)
    auto_name: BoolProperty(
        name="Name from Input", default=True,
        description="When Learn Input finishes, rename the mapping after "
                    "the device and input, for example Stick.B6 (button 6), "
                    "Stick.A2 (axis 2) or Stick.Hx1 / Stick.Hy1 (hat 1)")
    name_format: StringProperty(
        name="Name Format", default=DEFAULT_FORMAT,
        description="How Learn names a mapping. {device} is the nickname, "
                    "{dev} the device number, {kind} A (axis), B (button) or "
                    "Hx / Hy (hat), {n} the input number")
    idx_base: IntProperty(options={"HIDDEN"})   # 1 once numbers start at 1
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
    bank_count: IntProperty(
        name="Banks", default=2, min=1, max=16, update=_bank_count_update,
        description="How many banks (sets of mappings) are available")
    active_bank: IntProperty(name="Active Bank", default=1, min=1, max=16)
    bank_switches: CollectionProperty(type=JOYDRIVER_BankSwitch)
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
    pickup: BoolProperty(
        name="Avoid Jumps", default=False,
        description=("After switching banks, a mapping stays frozen until "
                     "its input reaches the value it was holding, so "
                     "controlled properties do not snap to the stick"))
    active_index: IntProperty(default=0)

    profile_device: EnumProperty(
        name="Controller", items=_device_items,
        description="Controller that profiles are saved from / loaded onto")
    profile_pick: EnumProperty(name="Profile", items=_profile_items)
    profile_name: StringProperty(
        name="Save As", default="",
        description="Profile name (blank = controller name)")
    profile_all: BoolProperty(
        name="Show Profiles for All Controllers", default=False)
    auto_load: BoolProperty(
        name="Auto-Load Profile on Connect", default=False,
        description=("When a controller with an auto-load profile connects "
                     "(or polling is enabled), apply that profile to this "
                     "scene. Overwrites same-named mappings"))
