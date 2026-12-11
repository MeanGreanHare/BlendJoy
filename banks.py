# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: bank switching."""

from .drivers import _duplicate_mapping
from .common import (_advanced, _BANK_COLORS, MAX_BANKS, _eff_source, _redraw_ui, _rt,
                     _zero)
from .devices import _detect_button, _virt_down
from .keying import _apply_mutes


def _set_bank(sc, new):
    """Make `new` the active bank for scene `sc`."""
    s = sc.joydriver
    if not _advanced():
        new = 0                                 # simple mode: Bank 0 only
    new = max(0, min(max(1, s.bank_count), int(new)))   # 0 is All
    if new == s.active_bank:
        return
    s.active_bank = new
    if new and s.bank_list_index != new - 1:
        s.bank_list_index = new - 1             # the bank list follows
    if s.mute_inactive_banks:
        _apply_mutes(sc)
    if s.pickup and new:
        for m in s.mappings:
            if (m.bank == new and
                    _eff_source(m) in ("AXIS", "HAT_X", "HAT_Y")):
                _rt["pickup"][(sc.name, m.name)] = None
    _redraw_ui()


def _virt_switch_down(sc, sw):
    """True while the virtual button (or Button Set button) a bank switch
    names is held down by a click in the controller view."""
    m = sc.joydriver.mappings.get(sw.virtual)
    if m is None or not getattr(m, "virtual", False):
        return False
    name = (sw.virtual if m.source != "BUTTON_SET"
            else "%s#%d" % (sw.virtual, sw.virtual_cell))
    return _rt["virt_map"].get((sc.name, name), 0) > 0


def _process_switches(sc):
    """React to presses of the bank-switch buttons."""
    s = sc.joydriver
    n = max(1, s.bank_count)
    for i, sw in enumerate(s.bank_switches):
        if sw.learning:
            continue
        key = (sc.name, i)
        if sw.virtual:
            down = _virt_switch_down(sc, sw)
        else:
            j = _rt["joys"].get(sw.device)
            v_down = _virt_down(sw.device, sw.button)
            if j is None and not v_down:
                continue
            try:
                down = v_down or bool(j.get_button(_zero(sw.button)))
            except Exception:  # noqa: BLE001
                continue
        was = _rt["sw_last"].get(key, False)
        _rt["sw_last"][key] = down
        if down == was:
            continue
        if down:
            if sw.mode == "SELECT":
                _set_bank(sc, sw.target)
            elif sw.mode == "NEXT":
                _set_bank(sc, s.active_bank % n + 1)      # from All: bank 1
            elif sw.mode == "PREV":
                _set_bank(sc, n if s.active_bank <= 1 else s.active_bank - 1)
            elif sw.mode == "MOMENTARY":
                _rt["sw_prev"][key] = s.active_bank
                _set_bank(sc, sw.target)
        elif sw.mode == "MOMENTARY":
            prev = _rt["sw_prev"].pop(key, None)
            if prev:
                _set_bank(sc, prev)


def _learn_switch(sw, key, scene_name, idx):
    """Assign the next pressed button to a bank switch."""
    found = _detect_button(key)
    if found is not None:
        sw.device, sw.button = found
        sw.learning = False
        # The press that taught us must not also fire the switch.
        _rt["sw_last"][(scene_name, idx)] = True


def _ensure_banks(scenes):
    """Give each scene a name/color entry for every possible bank. Done
    from the poll timer, because drawing code may not add data."""
    for sc in scenes:
        try:
            s = sc.joydriver
            while len(s.bank_info) < max(2, s.bank_count):
                e = s.bank_info.add()
                e.color = _BANK_COLORS[(len(s.bank_info) - 1)
                                       % len(_BANK_COLORS)]
            if s.active_bank and s.bank_list_index != s.active_bank - 1:
                s.bank_list_index = s.active_bank - 1
        except Exception:  # noqa: BLE001
            pass


def _duplicate_bank(s, n):
    """Copy bank `n` (its name, color and every mapping that belongs to it)
    into a new bank at the end. Returns (new bank number, mappings copied),
    or (0, 0) when every bank is in use."""
    if s.bank_count >= MAX_BANKS:
        return 0, 0
    new = s.bank_count + 1
    while len(s.bank_info) < new:
        s.bank_info.add()
    src = s.bank_info[n - 1] if 0 < n <= len(s.bank_info) else None
    s.bank_count = new
    if src is not None:
        dst = s.bank_info[new - 1]
        dst.name = (src.name + " copy") if src.name else ""
        dst.color = tuple(src.color)
    mine = [m for m in s.mappings if m.bank == n]
    for m in mine:
        _duplicate_mapping(s, m, bank=new)
    return new, len(mine)
