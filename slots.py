# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: the input slots of nodes.

Some nodes have inputs of their own: a Logic Gate, Comparator or Math node
reads other mappings, a Number node can follow one, and a Color Picker,
Multi-Source or 7-Axis Transform node has controller inputs for its parts.
In the controller view each of these shows as a dot on the node's left side.
Connecting a node to a dot makes the slot read that node's output value.
The slot keeps the node's name (to draw the wire and show what feeds it);
only the value is used. A channel of a colour, multi-source or transform
node ignores its own device input while it has a node connected."""

from .nodes import MAX_INPUTS, letter


_TR_NAMES = ("SX", "SY", "PX", "PY", "HX", "HY", "R")
_TR_WORDS = {"SX": "ScaleX", "SY": "ScaleY", "PX": "PositX", "PY": "PositY",
             "HX": "ShearX", "HY": "ShearY", "R": "Rotate"}
_COLOR_NAMES = {"RGB": "RGB", "HSV": "HSV", "HSL": "HSL"}


class Slot:
    """One input of a node."""
    __slots__ = ("label", "mode", "obj", "attr", "owner")

    def __init__(self, label, mode, obj, attr="", owner=None):
        self.label, self.mode, self.obj, self.attr = label, mode, obj, attr
        self.owner = owner

    def ref(self):
        """The output (a mapping name, or "name#TAG") feeding the slot."""
        if self.mode == "REF":
            return getattr(self.obj, self.attr, "")
        return getattr(self.obj, "link", "")

    def linked(self):
        return bool(self.ref())

    def assigned(self):
        """Linked, or (for a channel) has an input of its own."""
        if self.linked():
            return True
        if self.mode == "REF":
            return False
        o = self.obj
        return (not getattr(o, "virtual", False)
                and getattr(o, "device", 0) > 0 and getattr(o, "index", 0) > 0)


def slot_list(m):
    """The input slots of the mapping `m`, top to bottom: one for each
    variable it holds (never empty)."""
    src = m.source
    if src in ("LOGIC", "COMPARE", "MATH"):
        if src == "COMPARE":
            n = 2
        elif src == "LOGIC" and m.nd_op == "NOT":
            n = 1
        else:
            n = int(m.nd_count)
        items = list(m.nd_in)
        return [Slot(letter(i), "REF", items[i], "ref", m)
                for i in range(min(n, len(items), MAX_INPUTS))]
    if src == "SMOOTH":
        return [Slot("In", "REF", m, "sm_src", m)]
    if src == "NUMBER":
        return [Slot("Value", "REF", m, "num_src", m),
                Slot("Min", "REF", m, "num_min_src", m),
                Slot("Max", "REF", m, "num_max_src", m)]
    if src == "RANDOM":
        return [Slot("Roll", "REF", m, "rnd_src", m),
                Slot("Min", "REF", m, "rnd_min_src", m),
                Slot("Max", "REF", m, "rnd_max_src", m)]
    if src == "LIST":
        return [Slot("Index", "REF", m, "lst_src", m)]
    if src == "MULTI":
        return [Slot("A", "CHAN", m.sub_a, "", m),
                Slot("B", "CHAN", m.sub_b, "", m)]
    if src == "TRANSFORM":
        return [Slot(_TR_WORDS[t], "CHAN", getattr(m, "t_" + t.lower()), "", m)
                for t in _TR_NAMES]
    if src == "COLOR":
        names = _COLOR_NAMES.get(m.col_model, "RGB")
        out = [Slot(c, "CHAN", getattr(m, ch), "", m)
               for c, ch in zip(names, ("cc1", "cc2", "cc3"))]
        if m.col_use_alpha:
            out.append(Slot("A", "CHAN", m.cca, "", m))
        return out
    if src in ("EXTERNAL", "FRAME"):
        return []                       # reads an add-on / the timeline
    return [Slot("In", "CHAN", m, "", m)]       # an ordinary input


def out_list(m):
    """[(label, output name)] of the mapping `m`: one for each variable it
    holds."""
    src = m.source
    if src == "TRANSFORM":
        return [(_TR_WORDS[t], "%s#%s" % (m.name, t)) for t in _TR_NAMES]
    if src == "COLOR":
        names = _COLOR_NAMES.get(m.col_model, "RGB")
        out = [(c, "%s#%s" % (m.name, c)) for c in names]
        if m.col_use_alpha:
            out.append(("A", "%s#A" % m.name))
        return out
    if src == "MULTI":
        return [("A", "%s#A" % m.name), ("B", "%s#B" % m.name),
                ("Out", m.name)]
    return [("Out", m.name)]


def mapping_of(ref):
    """The mapping name inside an output name."""
    return ref.split("#", 1)[0]


def problem(ref, dst):
    """Why the output `ref` cannot feed the slot's node `dst`, or ""."""
    if not ref or dst is None:
        return "Nothing to connect"
    if mapping_of(ref) == dst.name:
        return "A node cannot feed itself"
    return ""


def connect(slot, ref, dst=None):
    """Make `slot` read the output `ref` (a name, or a mapping). Returns ""
    or a message. Every kind of slot keeps the name and takes that
    output's value; the node's own input is then not used."""
    ref = getattr(ref, "name", ref)
    msg = problem(ref, dst if dst is not None else slot.owner)
    if msg:
        return msg
    if slot.mode == "REF":
        setattr(slot.obj, slot.attr, ref)
    else:
        slot.obj.link = ref
    return ""


def disconnect(slot):
    """Empty a slot: it reads nothing (a channel goes back to its own
    input)."""
    if slot.mode == "REF":
        setattr(slot.obj, slot.attr, "")
    else:
        slot.obj.link = ""
