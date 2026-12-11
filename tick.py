# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: the polling timer."""

import time

import bpy

from .common import (_advanced, _all_owners, _carrier, _config_muted, _dev, _mirror_texts, _guarded, _log_error,
                     _redraw_ui, _redraw_viewports, _rt, _sources,
                     _follow_outliner, _sync_config_list)
from . import linuxinput, midiinput
from .devices import _init, _learn, _rescan, _shutdown, _sync_slots
from .icons import _icons_poll
from .nodes import pass_sync as _pass_sync
from . import api as _api
from .processing import (_process, _sub_key, _tr_chan, _TR_TAGS, _COL_ALL, _COLOR_CH,
                         _wave_state, _anim_state)
from .banks import _ensure_banks, _learn_switch, _process_switches
from .keying import _learn_action, _learn_action2, _process_actions, _record_tick
from .viewmaps import _learn_hold, _learn_viewmap, _process_viewmaps
from .migrations import (_migrate_index_base, _migrate_legacy_drivers,
                         _migrate_bank_mutes, _migrate_curves, _migrate_elem_banks, _migrate_number_limits, _migrate_limits, _migrate_step_limit, _migrate_wave_gate, _migrate_wave_toggle, _stamp_new_scenes)
from .nicknames import _apply_auto_name, _sync_nicks
from .profiles import _auto_apply
from .visual import _ensure_visual, _visual_tick


_draw_handles = []


@_guarded("the viewport counter")
def _vp_draw_cb():
    """Runs inside every 3D viewport redraw; only counts, draws nothing."""
    st = _rt["stats"]
    if st is None:
        return
    now = time.perf_counter()
    last = st["vp_last"]
    if last is not None:
        st["vp_gap_max"] = max(st["vp_gap_max"], now - last)
    st["vp_last"] = now
    st["vp_draws"] += 1


def _tick_impl():
    _icons_poll()           # redraw after a background SVG conversion
    if not _rt["migrated"]:
        _rt["migrated"] = True
        _migrate_legacy_drivers()
        _migrate_wave_gate()
        _migrate_index_base()           # after the wave-gate carry-over
        _ensure_banks(_all_owners())
        _ensure_visual(_all_owners())
        for _sc in bpy.data.scenes:
            _sync_config_list(_sc)
    elif time.monotonic() - _rt["stamp_t"] > 2.0:
        _rt["stamp_t"] = time.monotonic()
        _stamp_new_scenes()
        _sync_nicks(bpy.data.scenes)    # also covers scenes enabled later
        _ensure_banks(_all_owners())
        _ensure_visual(_all_owners())
        for _sc in bpy.data.scenes:
            _sync_config_list(_sc)

    for _sc in bpy.data.scenes:
        _follow_outliner(_sc)
    scenes = [sc for sc in bpy.data.scenes if sc.joydriver.enabled]
    _visual_tick(bool(scenes))          # pictures, bank following, redraws
    if not scenes:
        _rt["need_scan"] = True   # re-detect devices when re-enabled
        if _rt["ready"]:
            # Release SDL shortly after polling is switched off.
            now = time.monotonic()
            if _rt["idle_since"] is None:
                _rt["idle_since"] = now
            elif now - _rt["idle_since"] > 10.0:
                _shutdown()
        return 0.5
    _rt["idle_since"] = None

    _sync_slots(scenes)         # before the first scan, so numbers come out right
    pg = _init()
    if pg is None:
        return 1.0

    if midiinput.set_enabled(any(getattr(sc.joydriver, "use_midi", True)
                                 for sc in scenes)):
        _rt["need_scan"] = True     # MIDI switched on or off
    if linuxinput.devices_changed() or midiinput.devices_changed():
        _rt["need_scan"] = True     # a Wii part or MIDI port came or went
    if _rt["need_scan"]:
        _rescan()
        _sync_nicks(scenes)

    pg.event.pump()
    for ev in pg.event.get():
        if ev.type in (pg.JOYDEVICEADDED, pg.JOYDEVICEREMOVED):
            _rescan()

    gone = linuxinput.poll_all()
    if midiinput.poll_all() or gone:
        _rt["need_scan"] = True
    _auto_apply(scenes)

    learning_keys = set()
    dirty = False
    dirty_carriers = []
    srcs = _sources(scenes)             # each scene's, then its collections'
    adv = _advanced()
    _rt["cfgs"] = {src.name: src.joydriver for src in srcs}
    if _api._hooks.get("pre_tick"):         # add-ons publish their values now
        _api.fire("pre_tick", [src.name for src in srcs])
    for sc in srcs:
        sj = sc.joydriver
        carrier = _carrier(sc)
        linked = sc.linked              # read-only: nothing is stored in it
        try:
            _pass_sync(sc.name, sj)
        except Exception:  # noqa: BLE001 (a view that is not set up yet)
            pass
        if not linked:
            _migrate_step_limit(sj)
            _migrate_limits(sj)
            _migrate_bank_mutes(sj)
            _migrate_elem_banks(sj)
            _migrate_wave_toggle(sj)
            _migrate_number_limits(sj)
            _migrate_curves(sj)
        if not adv and not linked:
            if sj.active_bank != 0:
                sj.active_bank = 0              # simple mode: Bank 0 only
            if sj.config_source:
                sj.config_source = ""           # ... and the scene's own
        min_change = _dev(sc).min_change
        for i, sw in enumerate(sj.bank_switches if adv else ()):
            if sw.learning:
                skey = ("sw:" + sc.name, str(i))
                learning_keys.add(skey)
                _learn_switch(sw, skey, sc.name, i)
        try:
            if adv:
                _process_switches(sc)
        except Exception:  # noqa: BLE001
            if not linked:
                raise
        for i, a in enumerate(sj.actions if adv else ()):
            if a.learning:
                akey = ("act:" + sc.name, str(i))
                learning_keys.add(akey)
                _learn_action(a, akey, sc.name, i)
            elif a.learning2:
                akey = ("act2:" + sc.name, str(i))
                learning_keys.add(akey)
                _learn_action2(a, akey, sc.name, i)
        for i, vm in enumerate(sj.viewmaps if adv else ()):
            if vm.hold_learning:
                hkey = ("vhold:" + sc.name, str(i))
                learning_keys.add(hkey)
                _learn_hold(vm, hkey)
            if vm.learning or vm.learning2:
                vkey = ("vmap:" + sc.name, str(i))
                learning_keys.add(vkey)
                _learn_viewmap(vm, vkey)
        try:
            if adv and sj.command_maps_on:
                _process_actions(sc)
            if adv:
                _record_tick(sc)
        except Exception:  # noqa: BLE001
            if not linked:
                raise
        try:
            if adv and sj.view_maps_on:
                _process_viewmaps(sc)
        except Exception:  # noqa: BLE001
            if not linked:
                raise
        mirrors = []
        if linked and not (sj.drivers_muted or _config_muted(sc)):
            mirrors = _mirror_texts(sc)     # what the linked drivers read
        for m in (sj.mappings if sj.driver_maps_on else ()):
            key = (sc.name, m.name)
            if m.learning or m.learning2:
                learning_keys.add(key)
                _learn(m, key, second=m.learning2)
                if m.learning or m.learning2:
                    continue
                if _apply_auto_name(sc, m):
                    key = (sc.name, m.name)     # renamed: follow the new name
                if m.source == "WAVE":
                    # The press that taught us must not also fire the gate.
                    _wave_state(key, time.perf_counter())["btn"] = True
                elif m.source == "ANIM":
                    _anim_state(key, time.perf_counter())["btn"] = True
            if m.source == "TRANSFORM":
                waiting = False
                for tag in _TR_TAGS:
                    ch = _tr_chan(m, tag)
                    if not (ch.learning or ch.learning2):
                        continue
                    skey = _sub_key(key, tag)
                    learning_keys.add(skey)
                    _learn(ch, skey, second=ch.learning2)
                    if ch.learning or ch.learning2:
                        waiting = True
                if waiting:
                    continue
            if m.source == "COLOR":
                waiting = False
                for chn, _p, tag in _COLOR_CH:
                    ch = getattr(m, chn)
                    if not (ch.learning or ch.learning2):
                        continue
                    skey = _sub_key(key, tag)
                    learning_keys.add(skey)
                    _learn(ch, skey, second=ch.learning2)
                    if ch.learning or ch.learning2:
                        waiting = True
                if waiting:
                    continue
            if m.source in ("NUMBER", "LIST", "RANDOM") and (
                    m.ctl.learning or m.ctl.learning2):
                skey = _sub_key(key, "CTL")
                learning_keys.add(skey)
                _learn(m.ctl, skey, second=m.ctl.learning2)
                if m.ctl.learning or m.ctl.learning2:
                    continue
            if m.source == "MULTI":
                waiting = False
                for tag, sub in (("A", m.sub_a), ("B", m.sub_b)):
                    if not sub.learning:
                        continue
                    skey = _sub_key(key, tag)
                    learning_keys.add(skey)
                    _learn(sub, skey)
                    if sub.learning:
                        waiting = True
                    else:
                        if sub.source == "WAVE":
                            _wave_state(skey, time.perf_counter())["btn"] = True
                        if _apply_auto_name(sc, m):
                            key = (sc.name, m.name)
                if waiting:
                    continue
            try:
                if m.name not in carrier:
                    carrier[m.name] = _rt["out"].get(key, m.value)
            except Exception as ex:  # noqa: BLE001
                if not linked:
                    raise
                _rt["linked_err"][sc.name] = repr(ex)   # carrier not writable
                break
            if m.bank and sj.active_bank and m.bank != sj.active_bank:
                continue          # inactive bank: hold the last value
            try:
                changed = _process(m, key, min_change, carrier)
            except Exception as ex:  # noqa: BLE001
                if not linked:
                    raise
                _rt["linked_err"][sc.name] = repr(ex)
                break
            for mt in list(mirrors):
                if not (changed or m.name not in mt):
                    continue
                try:
                    mt[m.name] = carrier[m.name]
                    if m.source in ("TRANSFORM", "COLOR"):
                        for tag in (_TR_TAGS if m.source == "TRANSFORM"
                                    else _COL_ALL):
                            cn = "%s#%s" % (m.name, tag)
                            if cn in carrier:
                                mt[cn] = carrier[cn]
                    if mt not in dirty_carriers:
                        dirty_carriers.append(mt)
                    dirty = True
                except Exception as ex:  # noqa: BLE001
                    _rt["linked_err"][sc.name] = repr(ex)
                    mirrors.remove(mt)
            if changed:
                if _api._hooks.get("output"):
                    _api.fire("output", sc.name, m.name, carrier.get(m.name))
                dirty = True
                if carrier not in dirty_carriers:
                    dirty_carriers.append(carrier)
                if _rt["stats"] is not None:
                    _rt["stats"]["writes"] += 1
    if _api._hooks.get("tick"):
        _api.fire("tick", [sc.name for sc in srcs])
    for k in [k for k in _rt["base"] if k not in learning_keys]:
        del _rt["base"][k]
    for k in [k for k in _rt["learn_pend"] if k not in learning_keys]:
        del _rt["learn_pend"][k]

    if _rt["force_dirty"]:
        _rt["force_dirty"] = False
        dirty = True
    if dirty:
        method = scenes[0].joydriver.update_method
        if method != "REDRAW_ONLY":
            # Tag only the tiny carrier datablock so dependent drivers re-run.
            for car in dirty_carriers or [_carrier()]:
                try:
                    car.update_tag()
                except Exception:  # noqa: BLE001
                    pass
            if any(sc.joydriver.force_update for sc in scenes):
                for sc in scenes:
                    sc.update_tag()
        st = _rt["stats"]
        if method == "EVAL":
            # Diagnostic: evaluate the dependency graph right now so its
            # cost is measured separately from drawing.
            t1 = time.perf_counter()
            try:
                bpy.context.evaluated_depsgraph_get()
            except Exception:  # noqa: BLE001
                pass
            d = time.perf_counter() - t1
            if st is not None:
                st["eval_n"] += 1
                st["eval_sum"] += d
                st["eval_max"] = max(st["eval_max"], d)
        if method != "TAG_ONLY":
            _redraw_viewports()
            if st is not None:
                st["tags"] += 1

    if learning_keys or any(sc.joydriver.live_ui or sc.joydriver.show_stats
                            for sc in scenes):
        _redraw_ui()

    rate = max(10, min(240, scenes[0].joydriver.rate))
    return 1.0 / rate


def _new_stats(now):
    return {"start": now, "last": None, "n": 0, "t_sum": 0.0, "t_max": 0.0,
            "gap_sum": 0.0, "gap_max": 0.0, "writes": 0, "tags": 0,
            "want": 0.0, "eval_n": 0, "eval_sum": 0.0, "eval_max": 0.0,
            "panel_n": 0, "panel_sum": 0.0, "panel_max": 0.0,
            "vp_draws": 0, "vp_gap_max": 0.0, "vp_last": None}


def _stat_tick(t0, dt, active):
    """Accumulate per-tick timings; publish a report once per second."""
    st = _rt["stats"]
    if st is None or not active:
        _rt["stats"] = _new_stats(t0) if active else None
        return
    if st["last"] is not None:
        gap = t0 - st["last"]
        st["gap_sum"] += gap
        st["gap_max"] = max(st["gap_max"], gap)
    st["last"] = t0
    st["n"] += 1
    st["t_sum"] += dt
    st["t_max"] = max(st["t_max"], dt)
    span = t0 - st["start"]
    if span >= 1.0 and st["n"] > 1:
        n = st["n"]
        _rt["stat_report"] = {
            "rate": n / span,
            "tick_avg": st["t_sum"] / n * 1000.0,
            "tick_max": st["t_max"] * 1000.0,
            "gap_avg": st["gap_sum"] / (n - 1) * 1000.0,
            "gap_max": st["gap_max"] * 1000.0,
            "want": st["want"] * 1000.0,
            "writes": st["writes"] / span,
            "tags": st["tags"] / span,
            "eval_n": st["eval_n"],
            "eval_avg": (st["eval_sum"] / st["eval_n"] * 1000.0
                         if st["eval_n"] else 0.0),
            "eval_max": st["eval_max"] * 1000.0,
            "panel_n": st["panel_n"] / span,
            "panel_avg": (st["panel_sum"] / st["panel_n"] * 1000.0
                          if st["panel_n"] else 0.0),
            "panel_max": st["panel_max"] * 1000.0,
            "vp_draws": st["vp_draws"] / span,
            "vp_gap_max": st["vp_gap_max"] * 1000.0,
        }
        _rt["stats"] = _new_stats(t0)
        _rt["stats"]["last"] = t0
        _rt["stats"]["want"] = st["want"]
        _redraw_ui()


def _tick():
    t0 = time.perf_counter()
    try:
        interval = _tick_impl()
        active = interval < 0.45          # idle polling is 0.5 s or slower
        _stat_tick(t0, time.perf_counter() - t0, active)
        if active and _rt["stats"] is not None:
            _rt["stats"]["want"] = interval
        return interval
    except Exception as e:  # noqa: BLE001
        _rt["err"] = "Poll error: %s" % e
        _log_error("the poll loop")
        return 1.0
