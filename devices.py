# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: pygame / SDL device handling."""

import os
import subprocess
import sys
import time

import bpy

from . import linuxinput, midiinput
from .common import (_default_range, _eff_source, _is_trigger,
                     _redraw_viewports, _rt)
from .deviceid import assign_numbers, serial_of, vidpid
from .profiles import _joy_info


# --------------------------------------------------------------------------
# pygame / device handling
# --------------------------------------------------------------------------

def _load_pygame():
    if _rt["pg"] is not None:
        return _rt["pg"]
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
    try:
        import pygame
    except Exception as e:  # noqa: BLE001
        _rt["err"] = (
            "pygame could not be imported (%s). Bundle the wheel in the "
            "extension or install pygame-ce into Blender's Python." % e
        )
        _rt["pg_missing"] = True
        return None
    _rt["pg"] = pygame
    _rt["pg_missing"] = False
    return pygame


def _modules_dir():
    return bpy.utils.user_resource("SCRIPTS", path="modules", create=True)


def _install_worker(target):
    """Runs on a background thread: pip install pygame-ce into `target`.
    Only touches _rt["install"], which the main thread polls."""
    st = _rt["install"]
    try:
        subprocess.run([sys.executable, "-m", "ensurepip"],
                       capture_output=True, text=True, timeout=180)
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade",
             "--no-input", "--disable-pip-version-check",
             "--only-binary=:all:", "--target", target, "pygame-ce"],
            capture_output=True, text=True, timeout=600)
        if r.returncode == 0:
            st["state"], st["msg"] = "done", ""
        else:
            tail = (r.stderr or r.stdout or "pip failed").strip().splitlines()
            st["state"] = "error"
            st["msg"] = tail[-1][:200] if tail else "pip failed"
    except Exception as e:  # noqa: BLE001
        st["state"], st["msg"] = "error", str(e)[:200]


def _install_poll():
    """Main-thread timer: wait for the worker, then try the import."""
    st = _rt["install"]
    if st["state"] == "running":
        return 0.5
    if st["state"] == "done":
        target = _modules_dir()
        if target not in sys.path:
            sys.path.append(target)
        import importlib
        importlib.invalidate_caches()
        _rt["err"] = ""
        if _load_pygame() is None:
            st["state"] = "error"
            st["msg"] = "Installed, but restart Blender to finish."
    _redraw_viewports()
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == "PROPERTIES":
                area.tag_redraw()
    return None


def _init():
    """Initialise SDL joystick support once. Returns pygame or None."""
    pg = _load_pygame()
    if pg is None:
        return None
    if not _rt["ready"]:
        old = os.environ.get("SDL_VIDEODRIVER")
        os.environ["SDL_VIDEODRIVER"] = "dummy"  # no window; event pump only
        try:
            pg.display.init()
            pg.joystick.init()
            _rt["ready"] = True
            _rt["err"] = ""
        except Exception as e:  # noqa: BLE001
            _rt["err"] = "SDL init failed: %s" % e
            return None
        finally:
            if old is None:
                os.environ.pop("SDL_VIDEODRIVER", None)
            else:
                os.environ["SDL_VIDEODRIVER"] = old
        _rescan()
    return pg


def _rescan():
    pg = _rt["pg"]
    joys = {}
    # Wii Remote parts (buttons, accelerometer, gyro, Nunchuk) that SDL
    # can't show are read directly through evdev, on Linux.
    try:
        extra = linuxinput.scan()
    except Exception:  # noqa: BLE001
        extra = []
    # MIDI input ports are devices too.
    try:
        extra = list(extra) + midiinput.scan()
    except Exception:  # noqa: BLE001
        pass
    found = []                  # (device, natural number), in system order
    if pg is not None and _rt["ready"]:
        for i in range(pg.joystick.get_count()):
            try:
                j = pg.joystick.Joystick(i)
                if extra and linuxinput.hides(j.get_name()):
                    continue            # the evdev copy has more inputs
                found.append((j, i + 1))     # device numbers start at 1
            except Exception:  # noqa: BLE001
                pass
    nxt = max((n for _d, n in found), default=0) + 1
    for dev in extra:
        found.append((dev, nxt))
        nxt += 1
    kinds = {}
    infos = []
    for dev, natural in found:
        try:
            name = dev.get_name()
        except Exception:  # noqa: BLE001
            name = "Joystick %d" % natural
        try:
            guid = dev.get_guid()
        except Exception:  # noqa: BLE001
            guid = name
        vp = vidpid(guid)
        kinds[vp or name] = kinds.get(vp or name, 0) + 1
        infos.append({"name": name, "vp": vp, "natural": natural})
    for info, (dev, _n) in zip(infos, found):
        info["serial"] = serial_of(dev, info["vp"], kinds[info["vp"] or info["name"]])
    numbers, slot_of = assign_numbers(infos, _rt["slots"])
    joys = {n: found[d][0] for n, d in numbers.items()}
    _rt["ids"] = {n: dict(infos[d], slot=slot_of.get(n)) for n, d in numbers.items()}
    _rt["joys"] = joys
    now = {(i, _joy_info(i)[1]) for i in joys}
    _rt["pending"].extend(sorted(now - _rt["seen"]))
    _rt["seen"] = now
    _rt["need_scan"] = False


def _sync_slots(scenes):
    """Follow the reserved device numbers saved in the scene; a change means
    the numbers have to be handed out again."""
    try:
        sc = bpy.context.scene
        sc = sc if sc in scenes else scenes[0]
        cur = [{"number": int(x.number), "name": x.name, "vp": x.vp,
                "serial": x.serial} for x in sc.joydriver.device_slots]
    except Exception:  # noqa: BLE001
        return
    if cur != _rt["slots"]:
        _rt["slots"] = cur
        _rt["need_scan"] = True


def _shutdown():
    linuxinput.shutdown()
    midiinput.shutdown()
    pg = _rt["pg"]
    if pg is not None and _rt["ready"]:
        try:
            pg.joystick.quit()
            pg.display.quit()
        except Exception:  # noqa: BLE001
            pass
    _rt["ready"] = False
    _rt["joys"] = {}
    _rt["seen"] = set()
    _rt["pending"] = []
    _rt["need_scan"] = True


def _snapshot():
    snap = {}
    for i, j in _rt["joys"].items():
        try:
            snap[i] = (
                [j.get_axis(a) for a in range(j.get_numaxes())],
                [j.get_button(b) for b in range(j.get_numbuttons())],
                [j.get_hat(h) for h in range(j.get_numhats())],
            )
        except Exception:  # noqa: BLE001
            pass
    return snap


_LEARN_AXIS_DELTA = 0.35      # how far an axis must move to be picked up
_LEARN_BUTTON_GRACE = 0.3     # seconds a button waits for a trigger's axis


def _learn(m, key, second=False):
    """Detect which input the user is moving/pressing and assign it. With
    `second`, assign the Advanced Input's second input instead."""
    if m.source == "BUTTON_SET":
        # One button of the set at a time (m.set_learn, from 1).
        found = _detect_button(key)
        if found is not None:
            k = m.set_learn - 1
            if 0 <= k < len(m.bset):
                m.bset[k].device, m.bset[k].index = found
            m.set_learn = 0
            m.learning = False
        return
    if m.source in ("WAVE", "ANIM") and not second:
        # A wave generator or animation only needs its start/stop button.
        found = _detect_button(key)
        if found is not None:
            m.device, m.index = found       # (device, button), 1-based
            m.learning = False
        return
    if m.source in ("BUTTON_PAIR", "ENCODER"):
        # A button pair only takes buttons. Learn asks for the positive one
        # and then the negative one; the button beside the negative field
        # (second) and the one beside the positive field (pair_one) each
        # learn just that one.
        found = _detect_button(key)
        if found is not None:
            if second:
                m.device2, m.index2 = found
                m.learning2 = False
            else:
                m.device, m.index = found
                m.learning = False
                if key in _rt["pair_one"]:
                    _rt["pair_one"].discard(key)
                else:
                    m.learning2 = True          # now the negative button
        return
    snap = _snapshot()
    base = _rt["base"].get(key)
    if base is None:
        _rt["base"][key] = snap
        return
    # An analog trigger often presses a digital button as well (usually
    # near the end of its travel). So a button or hat press is not accepted
    # at once: it waits a moment in case an axis moves too, and the axis
    # wins. Among axes, the one that moved furthest wins.
    best = None                       # (delta, device, "AXIS", index)
    digital = None                    # (device, kind, index)
    for i, (axes, buttons, hats) in snap.items():
        b = base.get(i)
        if b is None:
            continue
        for a, v in enumerate(axes):
            if a < len(b[0]):
                d = abs(v - b[0][a])
                if d > _LEARN_AXIS_DELTA and (best is None or d > best[0]):
                    best = (d, i, "AXIS", a)
        if digital is not None:
            continue
        for k, v in enumerate(buttons):
            was = b[1][k] if k < len(b[1]) else 0
            if v and not was:
                digital = (i, "BUTTON", k)
                break
        if digital is None:
            for k, h in enumerate(hats):
                was = b[2][k] if k < len(b[2]) else (0, 0)
                if h[0] and not was[0]:
                    digital = (i, "HAT_X", k)
                    break
                if h[1] and not was[1]:
                    digital = (i, "HAT_Y", k)
                    break
    found = None
    if best is not None:
        found = best[1:]
    else:
        pend = _rt["learn_pend"].get(key)
        if pend is None and digital is not None:
            _rt["learn_pend"][key] = {"found": digital,
                                      "t0": time.monotonic()}
        elif pend is not None and (time.monotonic() - pend["t0"]
                                   >= _LEARN_BUTTON_GRACE):
            found = pend["found"]
    if found is not None:
        dev, kind, idx = found
        if kind == "AXIS":
            # A MIDI control that only ever sent 0 and 127 is a button.
            alt = getattr(_rt["joys"].get(dev), "button_for_axis", None)
            if alt is not None:
                try:
                    b = alt(idx)
                except Exception:  # noqa: BLE001
                    b = None
                if b is not None:
                    kind, idx = "BUTTON", b
        idx += 1                      # numbers start at 1 for the user
        if second:
            m.device2 = dev
            m.src2, m.index2 = kind, idx
            m.learning2 = False
        else:
            m.device = dev
            m.source, m.index = kind, idx
            m.learning = False
            if kind == "AXIS":
                # MIDI faders and knobs rest at their minimum: treat them
                # as triggers so they read 0..1 instead of -1..1.
                jd = _rt["joys"].get(dev)
                if hasattr(jd, "axis_unipolar"):
                    try:
                        uni = bool(jd.axis_unipolar(idx - 1))
                        m.trigger = uni
                        # ...and their output starts at 0, not -1, unless
                        # the range was already changed by hand.
                        deg = bool(getattr(m, "out_degrees", False))
                        if uni and (m.out_min, m.out_max) == _default_range(
                                "AXIS", deg):
                            m.out_min, m.out_max = _default_range(
                                "BUTTON", deg)
                    except Exception:  # noqa: BLE001
                        pass
        _rt["base"].pop(key, None)
        _rt["learn_pend"].pop(key, None)


def _virt_down(device, index):
    """True while a click in the controller view holds button `index`
    (numbered from 1) of `device` down."""
    return _rt["virt_btn"].get((device, index), 0) > 0


def _read_raw(source, device, index):
    """One input's raw value (axes and hats -1..1, buttons 0 or 1), or None
    if the device or input is unavailable."""
    if source == "BUTTON" and index >= 1 and _virt_down(device, index):
        return 1.0                    # clicked in the controller view
    j = _rt["joys"].get(device)
    hk = (source, device, index)
    clicked = 0.0
    if source in ("HAT_X", "HAT_Y") and index >= 1:
        clicked = (1.0 if _rt["virt_hat_p"].get(hk, 0) > 0 else 0.0) - (
            1.0 if _rt["virt_hat_n"].get(hk, 0) > 0 else 0.0)
    if j is None or index < 1:
        return clicked if clicked else None   # (clicks work with no device)
    index -= 1                        # inputs are numbered from 1
    try:
        if source == "AXIS":
            return float(j.get_axis(index))
        if source == "BUTTON":
            return float(j.get_button(index))
        h = j.get_hat(index)
        real = float(h[0] if source == "HAT_X" else h[1])
        return max(-1.0, min(1.0, real + clicked)) if clicked else real
    except Exception:  # noqa: BLE001
        return clicked if clicked else None


def _combine(op, a, b, clamp=True, expr=""):
    if op == "EXPR":
        from . import nodes
        try:
            v = nodes.evaluate(expr or "A", ["A", "B"], [a, b])
        except nodes.ExprError:
            v = 0.0
    elif op == "ADD":
        v = a + b
    elif op == "SUBTRACT":
        v = a - b
    elif op == "MULTIPLY":
        v = a * b
    elif op == "MIN":
        v = min(a, b)
    elif op == "MAX":
        v = max(a, b)
    else:                                   # AVERAGE
        v = (a + b) * 0.5
    return max(-1.0, min(1.0, v)) if clamp else v


def _read(m):
    """Return (value, is_analog) for a mapping or None if unavailable."""
    if m.source in ("BUTTON_PAIR", "ENCODER"):
        p = _read_raw("BUTTON", m.device, m.index)
        n = _read_raw("BUTTON", m.device2, m.index2)
        if p is None and n is None:
            return None
        # +1 for the positive button, -1 for the negative one, 0 for neither
        # or both. A missing controller counts as "not pressed".
        return (1.0 if (p or 0.0) > 0.5 else 0.0) - (
            1.0 if (n or 0.0) > 0.5 else 0.0), True
    a = _read_raw(m.source, m.device, m.index)
    if a is None:
        return None
    if _is_trigger(m):
        return max(0.0, min(1.0, (a + 1.0) * 0.5)), True    # rest = 0
    if not getattr(m, "adv_input", False):
        return a, m.source != "BUTTON"
    b = _read_raw(m.src2, m.device2, m.index2)
    if b is None:
        return None
    return (_combine(m.combine, a, b, expr=getattr(m, "combine_expr", "")),
            _eff_source(m) != "BUTTON")


def _detect_button(key):
    """Return (device, button) for the next button press, else None.
    The first call for a key records the baseline."""
    snap = _snapshot()
    base = _rt["base"].get(key)
    if base is None:
        _rt["base"][key] = snap
        return None
    for i, (_axes, buttons, _hats) in snap.items():
        b = base.get(i)
        if b is None:
            continue
        for k, v in enumerate(buttons):
            was = b[1][k] if k < len(b[1]) else 0
            if v and not was:
                _rt["base"].pop(key, None)
                return i, k + 1            # buttons are numbered from 1
    return None


# --------------------------------------------------------------------------
# Actions: keyframe the driven values, jump frames
# --------------------------------------------------------------------------

def _detect_input(key):
    """Return (device, input kind, index) for the next button press or hat
    direction, else None. The first call for a key records the baseline."""
    snap = _snapshot()
    base = _rt["base"].get(key)
    if base is None:
        _rt["base"][key] = snap
        return None
    for i, (_axes, buttons, hats) in snap.items():
        b = base.get(i)
        if b is None:
            continue
        for k, v in enumerate(buttons):
            was = b[1][k] if k < len(b[1]) else 0
            if v and not was:
                _rt["base"].pop(key, None)
                return i, "BUTTON", k + 1
        for k, h in enumerate(hats):
            was = b[2][k] if k < len(b[2]) else (0, 0)
            for axis, val, kind in ((0, 1, "HAT_RIGHT"), (0, -1, "HAT_LEFT"),
                                    (1, 1, "HAT_UP"), (1, -1, "HAT_DOWN")):
                if h[axis] == val and was[axis] != val:
                    _rt["base"].pop(key, None)
                    return i, kind, k + 1
    return None
