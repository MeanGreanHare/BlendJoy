"""Which banks an action is switched off in, kept as text ("2,5" means banks
2 and 5; empty means it works in every bank). Pure functions."""

MAX_BANKS = 128


def is_on(text, bank):
    return ("," + text + ",").find("," + str(bank) + ",") < 0


def off_banks(text):
    out = set()
    for p in text.split(","):
        p = p.strip()
        if p.isdigit() and 0 <= int(p) <= MAX_BANKS:
            out.add(int(p))
    return out


def _join(banks):
    return ",".join(str(b) for b in sorted(banks))


def toggled(text, bank):
    off = off_banks(text)
    off.symmetric_difference_update({bank})
    return _join(off)


def all_on():
    return ""


def none_on():
    return _join(range(0, MAX_BANKS + 1))


def inverted(text):
    return _join(set(range(0, MAX_BANKS + 1)) - off_banks(text))


def tag(text, count):
    """"" when every bank works, "no bank", or "B1,3" for the banks it works
    in (the first four, then "+"). Bank 0 counts as a bank."""
    off = off_banks(text)
    on = [b for b in range(0, max(1, count) + 1) if b not in off]
    if len(on) == max(1, count) + 1:
        return ""
    if not on:
        return "no bank"
    return "B" + ",".join(str(b) for b in on[:4]) + ("+" if len(on) > 4 else "")
