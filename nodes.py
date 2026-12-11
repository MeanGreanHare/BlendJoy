# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: logic gates, comparator and math nodes.

Each of these is a mapping source whose inputs are other mappings (picked by
name) or a typed number. They read the other mapping's last output, so a
chain of nodes lags by one tick per link. Nothing here uses eval: an
expression is parsed with `ast` and walked by a small interpreter that only
knows numbers, the input letters, a few functions and operators."""

import ast
import math

from .common import _rt

LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
MAX_INPUTS = 26

NODE_SOURCES = ("LOGIC", "COMPARE", "MATH")

GATES = (("AND", "AND", "On when every input is on", 2),
         ("OR", "OR", "On when any input is on", 2),
         ("NOT", "NOT", "On when the first input is off", 1),
         ("XOR", "XOR", "On when an odd number of inputs are on", 2),
         ("NAND", "NAND", "Off only when every input is on", 2),
         ("NOR", "NOR", "On only when every input is off", 2),
         ("XNOR", "XNOR", "On when an even number of inputs are on", 2))

COMPARES = (("GT", ">", "A is greater than B"),
            ("LT", "<", "A is less than B"),
            ("GE", "≥", "A is greater than or equal to B"),
            ("LE", "≤", "A is less than or equal to B"),
            ("EQ", "=", "A equals B (within the tolerance)"),
            ("NE", "≠", "A differs from B (by more than the tolerance)"))

MATHS = (("ADD", "Add", "A + B + C ...", "+"),
         ("SUB", "Subtract", "A - B - C ...", "−"),
         ("MUL", "Multiply", "A × B × C ...", "×"),
         ("DIV", "Divide", "A ÷ B ÷ C ... (dividing by zero gives 0)",
          "÷"),
         ("MOD", "Modulo", "The remainder of A ÷ B ÷ C ...", "%"),
         ("POW", "Power", "A to the power of B, then of C ...", "^"),
         ("MIN", "Minimum", "The smallest input", "min"),
         ("MAX", "Maximum", "The largest input", "max"),
         ("AVG", "Average", "The mean of the inputs", "avg"))

SYMBOL = {k: s for k, _n, _d, s in MATHS}
SYMBOL.update({k: s for k, s, _d in COMPARES})


_CMP_WORDS = {"GT": "Greater Than", "LT": "Less Than",
              "GE": "Greater or Equal", "LE": "Less or Equal",
              "EQ": "Equals", "NE": "Not Equal"}
_MATH_WORDS = {k: n for k, n, _d, _s in MATHS}


def auto_base(source, op="", cmp="GT", math="ADD", expr_on=False):
    """The name a node gets from what it does."""
    if source == "LOGIC":
        return op or "AND"
    if source == "COMPARE":
        return _CMP_WORDS.get(cmp, "Compare")
    if expr_on:
        return "Expression"
    return _MATH_WORDS.get(math, "Math")


def auto_name(m):
    """The name from the node's operation (Add, AND, Greater Than,
    Expression ...)."""
    return auto_base(m.source, getattr(m, "nd_op", ""),
                     getattr(m, "nd_cmp", "GT"), getattr(m, "nd_math", "ADD"),
                     getattr(m, "nd_expr_on", False))


def letter(i):
    return LETTERS[i] if 0 <= i < MAX_INPUTS else "?"


# ---- reading the inputs -----------------------------------------------

def ref_value(scope, name):
    """The last output of the mapping called `name`, or None."""
    if not name:
        return None
    hops = 0
    while name.startswith("~") and hops < 8:     # a Value text passing it on
        name = _rt.get("pass", {}).get((scope, name))
        hops += 1
        if not name:
            return None
    v = _rt["out"].get((scope, name))
    return None if v is None else float(v)


def pass_sync(scope, cfg):
    """Remember what each line of a Value text reads, so the outputs of its
    pass-through sockets (named "~<node id>.<line id>") give those values
    unchanged."""
    tbl = _rt.setdefault("pass", {})
    for k in [k for k in tbl if k[0] == scope]:
        del tbl[k]
    for e in cfg.vis_elems:
        if e.kind == "VALUE" and e.eid:
            for v in e.val_in:
                tbl[(scope, "~%d.%d" % (e.eid, v.uid))] = v.ref


def inputs(m, key):
    """The values of a node's inputs, in order: the output of the mapping an
    input points at, else its typed number."""
    out = []
    for it in list(m.nd_in)[:max(0, int(m.nd_count))]:
        v = ref_value(key[0], it.ref)
        out.append(float(it.value) if v is None else v)
    return out


# ---- the expression interpreter ---------------------------------------

def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def _lerp(a, b, t):
    return a + (b - a) * t


def _sign(x):
    return (x > 0) - (x < 0)


_FUNCS = {"sin": math.sin, "cos": math.cos, "tan": math.tan,
          "asin": math.asin, "acos": math.acos, "atan": math.atan,
          "atan2": math.atan2, "sqrt": math.sqrt, "abs": abs,
          "min": min, "max": max, "floor": math.floor, "ceil": math.ceil,
          "round": round, "exp": math.exp, "log": math.log,
          "log10": math.log10, "pow": math.pow, "radians": math.radians,
          "degrees": math.degrees, "clamp": _clamp, "lerp": _lerp,
          "sign": _sign, "fmod": math.fmod, "hypot": math.hypot}
_CONSTS = {"pi": math.pi, "tau": math.tau, "e": math.e}

_BIN = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
        ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b if b else 0.0,
        ast.FloorDiv: lambda a, b: math.floor(a / b) if b else 0.0,
        ast.Mod: lambda a, b: math.fmod(a, b) if b else 0.0,
        ast.Pow: lambda a, b: a ** b}
_CMP = {ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b,
        ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
        ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b}

_cache = {}


class ExprError(Exception):
    pass


def _check(node, names):
    """Raise ExprError unless every part of the tree is allowed."""
    if isinstance(node, ast.Expression):
        return _check(node.body, names)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(
                node.value, (int, float)):
            raise ExprError("only numbers are allowed")
        return None
    if isinstance(node, ast.Name):
        if node.id not in names and node.id not in _CONSTS:
            raise ExprError("unknown name '%s'" % node.id)
        return None
    if isinstance(node, ast.BinOp):
        if type(node.op) not in _BIN:
            raise ExprError("operator not allowed")
        _check(node.left, names)
        return _check(node.right, names)
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.USub, ast.UAdd, ast.Not)):
            raise ExprError("operator not allowed")
        return _check(node.operand, names)
    if isinstance(node, ast.BoolOp):
        for v in node.values:
            _check(v, names)
        return None
    if isinstance(node, ast.Compare):
        if any(type(o) not in _CMP for o in node.ops):
            raise ExprError("comparison not allowed")
        _check(node.left, names)
        for c in node.comparators:
            _check(c, names)
        return None
    if isinstance(node, ast.IfExp):
        _check(node.test, names)
        _check(node.body, names)
        return _check(node.orelse, names)
    if isinstance(node, ast.Call):
        if (not isinstance(node.func, ast.Name) or node.keywords
                or node.func.id not in _FUNCS):
            raise ExprError("unknown function")
        for a in node.args:
            _check(a, names)
        return None
    raise ExprError("not allowed here")


def _run(node, env):
    if isinstance(node, ast.Expression):
        return _run(node.body, env)
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name):
        return env[node.id] if node.id in env else _CONSTS[node.id]
    if isinstance(node, ast.BinOp):
        r = _BIN[type(node.op)](_run(node.left, env), _run(node.right, env))
        return 0.0 if isinstance(r, complex) else float(r)
    if isinstance(node, ast.UnaryOp):
        v = _run(node.operand, env)
        if isinstance(node.op, ast.Not):
            return 0.0 if v else 1.0
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BoolOp):
        vals = [_run(v, env) for v in node.values]
        if isinstance(node.op, ast.And):
            return 1.0 if all(vals) else 0.0
        return 1.0 if any(vals) else 0.0
    if isinstance(node, ast.Compare):
        left = _run(node.left, env)
        for op, c in zip(node.ops, node.comparators):
            right = _run(c, env)
            if not _CMP[type(op)](left, right):
                return 0.0
            left = right
        return 1.0
    if isinstance(node, ast.IfExp):
        return _run(node.body if _run(node.test, env) else node.orelse, env)
    if isinstance(node, ast.Call):
        return float(_FUNCS[node.func.id](*[_run(a, env)
                                            for a in node.args]))
    raise ExprError("not allowed here")


def compile_expr(text, names):
    """The checked tree of `text`, or raises ExprError."""
    key = (text, tuple(names))
    hit = _cache.get(key)
    if hit is None:
        try:
            tree = ast.parse(text.strip(), mode="eval")
        except (SyntaxError, ValueError):
            hit = ExprError("not a valid expression")
        else:
            try:
                _check(tree, set(names))
                hit = tree
            except ExprError as exc:
                hit = exc
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = hit
    if isinstance(hit, ExprError):
        raise hit
    return hit


def evaluate(text, names, values):
    """Value of an expression with the inputs `names` = `values`. Raises
    ExprError for a bad expression; maths errors give 0."""
    tree = compile_expr(text, names)
    try:
        r = _run(tree, dict(zip(names, values)))
    except (ValueError, OverflowError, ZeroDivisionError, TypeError):
        return 0.0
    return 0.0 if (r != r or r in (math.inf, -math.inf)) else r


# ---- the three nodes ---------------------------------------------------

def _fold(op, vals):
    if not vals:
        return 0.0
    if op == "MIN":
        return min(vals)
    if op == "MAX":
        return max(vals)
    if op == "AVG":
        return sum(vals) / len(vals)
    r = vals[0]
    for v in vals[1:]:
        if op == "ADD":
            r += v
        elif op == "SUB":
            r -= v
        elif op == "MUL":
            r *= v
        elif op == "DIV":
            r = r / v if v else 0.0
        elif op == "MOD":
            r = math.fmod(r, v) if v else 0.0
        elif op == "POW":
            try:
                r = r ** v
            except (OverflowError, ZeroDivisionError):
                r = 0.0
            if isinstance(r, complex):
                r = 0.0
    return r


def gate(op, bools):
    n = sum(1 for b in bools if b)
    if op == "AND":
        return bool(bools) and n == len(bools)
    if op == "OR":
        return n > 0
    if op == "NOT":
        return not (bools[0] if bools else False)
    if op == "XOR":
        return n % 2 == 1
    if op == "NAND":
        return not (bool(bools) and n == len(bools))
    if op == "NOR":
        return n == 0
    if op == "XNOR":
        return n % 2 == 0
    return False


def compare(op, a, b, tol):
    if op == "GT":
        return a > b
    if op == "LT":
        return a < b
    if op == "GE":
        return a >= b - tol if tol else a >= b
    if op == "LE":
        return a <= b + tol if tol else a <= b
    if op == "EQ":
        return abs(a - b) <= tol
    return abs(a - b) > tol


def value_of(m, key):
    """What the node outputs right now; for a Math node in expression mode
    that is also where a bad expression is reported (_rt["node_err"])."""
    vals = inputs(m, key)
    if m.source == "LOGIC":
        n = 1 if m.nd_op == "NOT" else len(vals)
        on = [v > m.nd_thresh for v in vals[:n]]
        return 1.0 if gate(m.nd_op, on) else 0.0
    if m.source == "COMPARE":
        a = vals[0] if vals else 0.0
        b = vals[1] if len(vals) > 1 else 0.0
        return 1.0 if compare(m.nd_cmp, a, b, m.nd_tol) else 0.0
    if m.nd_expr_on:
        names = [letter(i) for i in range(len(vals))]
        try:
            v = evaluate(m.nd_expr, names, vals)
            _rt["node_err"].pop(key, None)
            return v
        except ExprError as exc:
            _rt["node_err"][key] = str(exc)
            return 0.0
    return _fold(m.nd_math, vals)


def step(m, key, now, min_change, cur):
    """A node's pipeline step: (value, changed)."""
    v = float(value_of(m, key))
    _rt["raw"][key] = v
    return v, (cur is None or v != cur)


_SM_KIND = {"LINEAR": "LINEAR", "SMOOTH": "EASE_IN_OUT", "OUT": "EASE_OUT",
            "IN": "EASE_IN", "SINE": "SINE", "EXPO": "EXPO", "BACK": "BACK"}


def _sm_ease(kind, p):
    from .processing import _ease
    return _ease(_SM_KIND.get(kind, "LINEAR"), p)


def _sm_period(m, key):
    """Where a wrapping Smoothing node comes round. Automatic reads the
    input as degrees (360), or as radians (2 pi) when the mapping feeding
    it has Degrees switched on (it then sends radians)."""
    unit = getattr(m, "sm_wrap_unit", "CUSTOM")
    if unit == "DEG":
        return 360.0
    if unit == "RAD":
        return 2.0 * math.pi
    if unit == "AUTO":
        base = (m.sm_src or "").split("#", 1)[0]
        try:
            up = _rt["cfgs"][key[0]].mappings.get(base) if base else None
        except Exception:  # noqa: BLE001
            up = None
        if up is not None and getattr(up, "out_degrees", False):
            return 2.0 * math.pi
        return 360.0
    return max(1e-9, float(getattr(m, "sm_period", 360.0)))


def smooth_step(m, key, now, cur):
    """Smoothing: when the input changes, move from where the output is to
    the new value over `sm_time` seconds. With Wrap Around the move takes
    the short way round a circle (359 to 1 goes up through 360, not back
    down through 180). Returns (value, changed)."""
    st = _rt.setdefault("smooth", {})
    r = ref_value(key[0], m.sm_src) if m.sm_src else None
    target = float(m.sm_value if r is None else r)
    wrap = bool(getattr(m, "sm_wrap", False))
    per = _sm_period(m, key) if wrap else 360.0
    s = st.get(key)
    if s is None:                       # the first value is taken as it is
        s = st[key] = {"from": target, "to": target, "t0": now,
                       "v": target, "tgt": target, "dur": 0.0}
    elif abs(target - s["tgt"]) > max(1e-12, float(m.sm_threshold)):
        if wrap:
            d = (target - s["tgt"]) % per
            if d > per * 0.5:
                d -= per                # the short way round
            s["to"] = s["to"] + d
        else:
            s["to"] = target
        s["from"], s["t0"], s["tgt"] = s["v"], now, target
        rising = s["to"] >= s["from"]
        s["dur"] = float(m.sm_rise if rising else m.sm_fall) \
            if getattr(m, "sm_split", False) else float(m.sm_time)
    dur = max(0.0, s.get("dur", float(m.sm_time)))
    p = 1.0 if dur <= 0.0 else max(0.0, min(1.0, (now - s["t0"]) / dur))
    if p >= 1.0:
        s["v"] = s["to"]
        if wrap:                        # keep the numbers small
            s["to"] = s["v"] = s["from"] = s["to"] % per
    else:
        s["v"] = s["from"] + (s["to"] - s["from"]) * _sm_ease(m.sm_ease, p)
    v = s["v"] % per if wrap else s["v"]
    _rt["raw"][key] = v
    return v, (cur is None or v != cur)


def reset_smooth(key):
    _rt.setdefault("smooth", {}).pop(key, None)


def check(m):
    """The problem with a Math node's expression, or ""."""
    if m.source != "MATH" or not m.nd_expr_on:
        return ""
    try:
        compile_expr(m.nd_expr, [letter(i) for i in range(int(m.nd_count))])
    except ExprError as exc:
        return str(exc)
    return ""
