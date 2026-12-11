# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: values that other add-ons supply.

A mapping whose source is "Add-on Value" reads a number that an add-on has
published with `api.set_value(provider, key, value)`; it behaves like any
other mapping from then on (Degrees, nodes, drivers, the controller view).
While the add-on is missing or has not published yet, the mapping simply
holds its last value."""

from .common import _rt


def value_of(m):
    """The last number published for the mapping, or None."""
    v = _rt.setdefault("ext", {}).get((m.ext_provider, m.ext_key))
    return None if v is None else float(v)


def step(m, key, now, min_change, cur):
    """The pipeline step: (value, changed), or None to hold."""
    v = value_of(m)
    if v is None:
        return None
    _rt["raw"][key] = v
    return v, (cur is None or v != cur)


def text(m):
    """What the node writes on itself: the add-on's own text, else the
    number ("--" before it has one)."""
    t = _rt.setdefault("ext_text", {}).get((m.ext_provider, m.ext_key))
    if t is not None:
        return t
    return None
