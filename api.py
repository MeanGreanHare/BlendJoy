# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: a small, stable interface for other add-ons.

Other add-ons can find this module without knowing where BlendJoy is
installed (BlendJoy puts it back after every file load, as Blender empties
the driver namespace then)::

    api = bpy.app.driver_namespace.get("blendjoy")      # None: not enabled
    if api is not None and api.API_VERSION >= 1:
        @api.hook("output")
        def on_output(scope, name, value):
            print(scope, name, value)

Events (a hook is called as `fn(*args)`):

    "pre_tick" (scopes,)              before every pass over the mappings:
                                      the moment to publish values with
                                      `set_value`
    "output"   (scope, name, value)   a mapping's output changed
    "tick"     (scopes,)              after every pass over the mappings
                                      (scopes: names of the scenes handled)
    "enable"   ()                     BlendJoy was enabled (hooks added before
                                      this, e.g. over a reload, get it)
    "disable"  ()                     BlendJoy is being disabled

Reading: `get_output`, `outputs`, `mapping_names`.

Supplying values (API_VERSION 2). An add-on can give BlendJoy numbers of
its own, and BlendJoy treats them like any mapping (nodes, drivers, the
controller view, Degrees):

    api.register_provider("myaddon", "My Add-on")
    name = api.create_mapping("myaddon", "speed", "Speed", symbol="v")
    ...
    @api.hook("pre_tick", owner="myaddon")
    def publish(scopes):
        api.set_value("myaddon", "speed", 12.5)
        api.set_text("myaddon", "speed", "12.5 km/h")     # optional

and add its own menu to BlendJoy's Add menus with `add_menu`. The add-on
keeps its own settings; BlendJoy only ever sees the values.

A hook that raises is reported once; after `MAX_ERRORS` errors it is
switched off, so a broken add-on never stops BlendJoy. Hooks must be quick:
they run on BlendJoy's timer. This module is not reloaded with the rest of
BlendJoy, so hooks survive a reload; disabling BlendJoy drops them (an
add-on should add its hooks when it is enabled, after BlendJoy).

Nothing here changes how BlendJoy behaves when no hooks are registered."""

import bpy

from . import common

API_VERSION = 2
EVENTS = ("pre_tick", "output", "tick", "enable", "disable")
MAX_ERRORS = 5

_hooks = {e: [] for e in EVENTS}      # event -> [[fn, owner, errors]]


def add_hook(event, fn, owner=""):
    """Call `fn` for `event`. `owner` (any string, e.g. your add-on's name)
    lets `remove_hooks(owner)` clear everything you added. Returns `fn`."""
    if event not in _hooks:
        raise ValueError("unknown event %r (known: %s)"
                         % (event, ", ".join(EVENTS)))
    if not callable(fn):
        raise TypeError("a hook must be callable")
    if not any(h[0] is fn for h in _hooks[event]):
        _hooks[event].append([fn, owner, 0])
    return fn


def hook(event, owner=""):
    """Decorator form of `add_hook`."""
    def deco(fn):
        return add_hook(event, fn, owner)
    return deco


def remove_hook(event, fn):
    _hooks[event] = [h for h in _hooks[event] if h[0] is not fn]


def remove_hooks(owner):
    """Remove every hook that was added with this owner."""
    for e in _hooks:
        _hooks[e] = [h for h in _hooks[e] if h[1] != owner]


def has_hooks(event):
    return bool(_hooks[event])


def fire(event, *args):
    """Run the hooks of `event` (BlendJoy calls this)."""
    lst = _hooks[event]
    if not lst:
        return
    for h in list(lst):
        try:
            h[0](*args)
        except Exception as ex:  # noqa: BLE001 (never stop BlendJoy)
            h[2] += 1
            print("BlendJoy hook %s (%s) failed: %r" % (
                getattr(h[0], "__name__", h[0]), event, ex))
            if h[2] >= MAX_ERRORS and h in lst:
                lst.remove(h)
                print("BlendJoy hook switched off after %d errors"
                      % MAX_ERRORS)


def get_output(scope, name, default=None):
    """The last output of mapping `name` in scene `scope`. Outputs of a
    7-Axis Transform or Color Picker are "Name#SX" ... "Name#A"."""
    v = common._rt["out"].get((scope, name))
    return default if v is None else float(v)


def outputs(scope):
    """{name: value} of everything `scope` last output (a copy)."""
    return {k[1]: v for k, v in common._rt["out"].items() if k[0] == scope}


def mapping_names(scope):
    """The names of the mappings of scene `scope`."""
    sc = bpy.data.scenes.get(scope)
    return [] if sc is None else [m.name for m in sc.joydriver.mappings]


# ---- values other add-ons supply ----------------------------------------

_providers = {}        # provider id -> title
_menus = []            # [ident, title, icon, owner]


def register_provider(provider, title=""):
    """Say that add-on `provider` is running and supplies values."""
    _providers[provider] = title or provider


def unregister_provider(provider):
    """The add-on goes away: its values and menus are dropped. The mappings
    it made stay, holding their last values."""
    _providers.pop(provider, None)
    ext = common._rt.setdefault("ext", {})
    for k in [k for k in ext if k[0] == provider]:
        del ext[k]
    txt = common._rt.setdefault("ext_text", {})
    for k in [k for k in txt if k[0] == provider]:
        del txt[k]
    remove_menus(provider)
    remove_hooks(provider)


def has_provider(provider):
    return provider in _providers


def providers():
    return dict(_providers)


def set_value(provider, key, value):
    """Publish the number of `provider`'s value `key` (call it from a
    "pre_tick" hook)."""
    common._rt.setdefault("ext", {})[(provider, key)] = float(value)


def set_text(provider, key, text):
    """Optional: what a node of this value writes on itself (None: the
    number)."""
    d = common._rt.setdefault("ext_text", {})
    if text is None:
        d.pop((provider, key), None)
    else:
        d[(provider, key)] = str(text)


def add_menu(ident, title, icon="PLUGIN", owner=""):
    """Show the menu class `ident` (a registered bpy.types.Menu id) in
    BlendJoy's Add menus (the controller view's, and the "+" of the mapping
    list)."""
    if not any(m[0] == ident for m in _menus):
        _menus.append([ident, title, icon, owner])


def remove_menus(owner):
    _menus[:] = [m for m in _menus if m[3] != owner]


def menus():
    return [(m[0], m[1], m[2]) for m in _menus]


def _settings(scope=None):
    from .common import _cfg
    sc = bpy.data.scenes.get(scope) if scope else None
    return _cfg(sc or bpy.context.scene)


def find_mapping(provider, key, scope=None):
    """The mapping that shows `provider`'s value `key` (its name), or ''."""
    for m in _settings(scope).mappings:
        if (m.source == "EXTERNAL" and m.ext_provider == provider
                and m.ext_key == key):
            return m.name
    return ""


def get_mapping(provider, key, scope=None):
    """The mapping itself (to draw its Degrees switch, say), or None."""
    name = find_mapping(provider, key, scope)
    return _settings(scope).mappings.get(name) if name else None


def create_mapping(provider, key, name, symbol="", scope=None):
    """A mapping for `provider`'s value `key` (the existing one if there is
    one). Returns its name."""
    have = find_mapping(provider, key, scope)
    if have:
        return have
    from .drivers import _new_mapping
    s = _settings(scope)
    keep = s.active_index
    base, n, nm = name or key, 1, name or key
    while s.mappings.get(nm) is not None:
        n += 1
        nm = "%s %d" % (base, n)
    m = _new_mapping(s, nm)
    m.source = "EXTERNAL"
    m.ext_provider, m.ext_key, m.ext_symbol = provider, key, symbol
    if 0 <= keep < len(s.mappings) - 1:
        s.active_index = keep
    return m.name


def remove_mapping(provider, key, scope=None):
    """Delete that mapping (and nothing else). True if it existed."""
    s = _settings(scope)
    for i, m in enumerate(s.mappings):
        if (m.source == "EXTERNAL" and m.ext_provider == provider
                and m.ext_key == key):
            s.mappings.remove(i)
            s.active_index = max(0, min(s.active_index,
                                        len(s.mappings) - 1))
            return True
    return False


def place_node(context, name):
    """Put a node for mapping `name` in the middle of the controller view
    `context` shows. Returns "" or a message."""
    from . import visual
    s = _settings()
    for i, m in enumerate(s.mappings):
        if m.name == name:
            msg = visual._place_element(s, "MAPPING", i,
                                        visual._view_centre(context))
            if not msg:
                visual.vis_dirty()
            return msg
    return "That mapping is gone"


def publish():
    """Make this module reachable by other add-ons (BlendJoy calls this)."""
    import sys
    bpy.app.driver_namespace["blendjoy"] = sys.modules[__name__]


def withdraw():
    bpy.app.driver_namespace.pop("blendjoy", None)
    _providers.clear()          # add-ons come back when BlendJoy does
    _menus.clear()
