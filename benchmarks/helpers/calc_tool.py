"""A calculator tool for the agent: dates, day counts, sums, counts and filters. Benchmark-independent; the AutomationBench
adapter adds it with ``AB_CALC_TOOL=1``.

The tool evaluates a fixed expression language and runs no code: no ``exec``, ``eval``, process or import of a module.
The input is parsed with ``ast.parse`` and a small interpreter walks the tree. It knows only an allow-list:

- statements: assignment (also ``+=`` and unpacking), ``if``, ``for``, ``while``, ``break``, ``continue``, ``pass``,
  ``try``/``except``, ``del``, and ``import``/``from ... import`` of the names in ``MODULES``;
- expressions: constants, names, arithmetic, comparisons, ``and``/``or``/``not``, ``x if c else y``, lists, tuples,
  dicts, sets, comprehensions, f-strings, indexing and slicing;
- calls of the built-ins in ``BUILTINS``, of the names in ``MODULES``, and of the methods in ``METHODS`` (plain data
  methods such as ``str.split``, ``list.append``, ``dict.items``, ``date.isoformat``); attributes only from ``ATTRS``.

``def``, ``lambda``, ``class``, ``with``, other modules, other attributes and names with two underscores are refused with
a short message. Limits: ``MAX_STEPS`` evaluation steps and ``CALC_TIMEOUT_S`` seconds, integers up to ``MAX_INT_BITS``
bits, exponents up to ``MAX_EXPONENT``, strings and printed values up to ``MAX_LEN`` characters, ``range`` up to
``MAX_RANGE`` items. ``now()`` and ``today()`` return the task's world time (``now``), as the apps' clock does.

The result is what the code prints, then ``result`` as JSON (``default=str``); an error ends it as
``error: <kind>: <message>``.
"""

from __future__ import annotations

import ast
import calendar
import collections
import datetime as _dt
import decimal
import io
import json
import math
import re
import statistics
import string
import time
from typing import Any, Callable, Dict, List, Optional

CALC_TIMEOUT_S = 10
RESULT_CHARS = 12_000
MAX_STEPS = 2_000_000
MAX_INT_BITS = 4096
MAX_EXPONENT = 10_000
MAX_LEN = 1_000_000
MAX_RANGE = 1_000_000
MAX_FORMAT_WIDTH = 1_000
DESCRIPTION = (
    "Evaluate a short calculation written in a small part of Python and return the value of `result` (or what it "
    "prints). It has assignments, if, for, while, try, comprehensions, f-strings and print; numbers, strings, lists, "
    "tuples, dicts and sets; the built-ins len, sum, min, max, sorted, round, abs, int, float, str, range, enumerate, "
    "zip, any, all; and imports from datetime, math, statistics, collections, decimal, calendar and json. "
    "No def, lambda, class or other module. "
    "Use it for dates, day counts, sums, counts and filters. It has no access to the apps: copy the values it needs "
    "from the tool results into the code."
)
DUNDER = "error: calc code may not use names with two underscores"


class Refused(Exception):
    """The input uses something outside the language, or goes over a limit."""


class _Stop(BaseException):  # break / continue: not caught by the code's own ``except``
    pass


class _Break(_Stop):
    pass


class _Continue(_Stop):
    pass


class _Abort(BaseException):  # a refusal or the time limit: never caught by the code's own ``except``
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _Module:
    """A module of the language: a fixed set of names."""

    def __init__(self, name: str, names: Dict[str, Any]):
        self.name, self.names = name, names

    def __repr__(self) -> str:
        return f"<module '{self.name}'>"


class _Fn:
    """A function of the language. ``cls``: the type it stands for in ``isinstance`` (``str``, ``int``)."""

    def __init__(self, name: str, fn: Callable, cls: Optional[type] = None):
        self.name, self.fn, self.cls = name, fn, cls

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<class '{self.cls.__name__}'>" if self.cls else f"<function {self.name}>"


class _Method:
    """An allowed method of a value, with the size checks of ``_check_method`` before the call."""

    def __init__(self, obj: Any, name: str):
        self.obj, self.name = obj, name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.name in ("join", "extend") and args:  # an iterator is read once: by the check and by the call
            args = (list(args[0]), *args[1:])
        _check_method(self.obj, self.name, args, kwargs)
        return _checked(getattr(self.obj, self.name)(*args, **kwargs))

    def __repr__(self) -> str:
        return f"<method {self.name}>"


def _refuse(message: str) -> None:
    raise _Abort(f"error: calc cannot run this: {message}")


def _size(value: Any, limit: int = MAX_LEN) -> int:
    """Characters and items of ``value`` as text would hold them, counted up to ``limit`` (refused above it)."""
    total, stack = 0, [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            total += len(v)
        elif isinstance(v, dict):
            total += len(v)
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, (list, tuple, set, frozenset)):
            total += len(v)
            stack.extend(v)
        else:
            total += 1
        if total > limit:
            _refuse(f"a value longer than {limit} characters")
    return total


def _checked(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > MAX_INT_BITS:
        _refuse(f"a number larger than {MAX_INT_BITS} bits")
    if isinstance(value, str) and len(value) > MAX_LEN:
        _refuse(f"a string longer than {MAX_LEN} characters")
    return value


def _check_spec(spec: str) -> None:
    if any(int(n) > MAX_FORMAT_WIDTH for n in re.findall(r"\d+", spec)):
        _refuse(f"a format width above {MAX_FORMAT_WIDTH}")


def _check_method(obj: Any, name: str, args: tuple, kwargs: dict) -> None:
    if isinstance(obj, str):
        if name == "join":
            parts = args[0] if args else []
            if sum(_size(p) for p in parts) + len(obj) * len(parts) > MAX_LEN:
                _refuse(f"a string longer than {MAX_LEN} characters")
        elif name == "replace" and len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str):
            n = obj.count(args[0]) if args[0] else len(obj) + 1
            if len(obj) + n * len(args[1]) > MAX_LEN:
                _refuse(f"a string longer than {MAX_LEN} characters")
        elif (
            name in ("ljust", "rjust", "center", "zfill")
            and args
            and isinstance(args[0], int)
            and args[0] > MAX_LEN
        ):
            _refuse(f"a string longer than {MAX_LEN} characters")
        elif name == "format":
            for _, field, spec, _ in string.Formatter().parse(obj):
                if field is not None and not re.fullmatch(r"\w*", field):
                    _refuse("str.format with attribute or index fields; use an f-string")
                if spec:
                    if "{" in spec:
                        _refuse("nested format fields")
                    _check_spec(spec)
            for v in [*args, *kwargs.values()]:
                _size(v)
    elif isinstance(obj, list) and name == "extend" and args:
        if len(obj) + len(args[0]) > MAX_LEN:
            _refuse(f"a list longer than {MAX_LEN} items")
    if name == "strftime" and args and isinstance(args[0], str) and len(args[0]) > MAX_FORMAT_WIDTH:
        _refuse(f"a format longer than {MAX_FORMAT_WIDTH} characters")


# -- the names of the language ----------------------------------------------------------------------------------------


def _clock(now: str) -> Optional[_dt.datetime]:
    if not now:
        return None
    base = _dt.datetime.fromisoformat(now.replace("Z", "+00:00"))
    return base if base.tzinfo else base.replace(tzinfo=_dt.timezone.utc)


def _world_now(base: Optional[_dt.datetime], tz: Optional[_dt.tzinfo] = None) -> _dt.datetime:
    if base is None:
        return _dt.datetime.now(tz)
    return base.astimezone(tz) if tz else base.replace(tzinfo=None)


def _safe_str(*args: Any, **kwargs: Any) -> str:
    for v in args:
        _size(v)
    return str(*args, **kwargs)


def _safe_repr(value: Any) -> str:
    _size(value)
    return repr(value)


def _safe_int(*args: Any, **kwargs: Any) -> int:
    if args and isinstance(args[0], decimal.Decimal) and args[0].is_finite() and args[0].adjusted() > 1200:
        _refuse(f"a number larger than {MAX_INT_BITS} bits")
    return int(*args, **kwargs)


def _safe_format(value: Any, spec: str = "") -> str:
    _check_spec(spec)
    _size(value)
    return format(value, spec)


def _safe_round(number: Any, ndigits: Optional[int] = None) -> Any:
    if ndigits is not None and isinstance(ndigits, int) and abs(ndigits) > 100:
        _refuse("round to more than 100 digits")
    return round(number, ndigits)


def _safe_range(*args: Any) -> range:
    r = range(*args)
    if len(r) > MAX_RANGE:
        _refuse(f"a range of more than {MAX_RANGE} items")
    return r


def _safe_sum(values: Any, start: Any = 0) -> Any:
    if not isinstance(start, (int, float, decimal.Decimal, _dt.timedelta)):
        _refuse("sum with a start value that is not a number or a timedelta")
    return sum(values, start)


def _safe_prod(values: Any, *, start: Any = 1) -> Any:
    out = start
    for v in values:
        out = _checked(out * v)
    return out


def _safe_dumps(value: Any, **kwargs: Any) -> str:
    if set(kwargs) - {"indent", "sort_keys", "default", "ensure_ascii"}:
        _refuse("json.dumps options other than indent, sort_keys, default, ensure_ascii")
    if isinstance(kwargs.get("indent"), int) and kwargs["indent"] > 8:
        _refuse("json.dumps indent above 8")
    if "default" in kwargs and kwargs["default"] not in (str, BUILTINS["str"]):
        _refuse("json.dumps default other than str")
    if "default" in kwargs:
        kwargs["default"] = str
    _size(value)
    return json.dumps(value, **kwargs)


def _safe_loads(text: str) -> Any:
    _checked(text)
    return json.loads(text)


EXCEPTIONS = {
    e.__name__: e
    for e in (
        Exception, ValueError, TypeError, KeyError, IndexError, ZeroDivisionError, ArithmeticError, OverflowError,
        LookupError, AttributeError, decimal.InvalidOperation,
    )
}  # fmt: skip
BUILTINS: Dict[str, Any] = {
    "str": _Fn("str", _safe_str, cls=str),
    "int": _Fn("int", _safe_int, cls=int),
    "repr": _Fn("repr", _safe_repr),
    "format": _Fn("format", _safe_format),
    "round": _Fn("round", _safe_round),
    "range": _Fn("range", _safe_range, cls=range),
    "sum": _Fn("sum", _safe_sum),
    **{
        f.__name__: f
        for f in (abs, min, max, len, sorted, any, all, enumerate, zip, reversed, map, filter, divmod)
    },
    **{f.__name__: f for f in (ord, chr)},
    **{c.__name__: c for c in (float, bool, list, dict, set, tuple, frozenset)},
    **{k: v for k, v in EXCEPTIONS.items() if k != "InvalidOperation"},
}
DATETIME = {"date": _dt.date, "datetime": _dt.datetime, "timedelta": _dt.timedelta, "timezone": _dt.timezone,
            "time": _dt.time, "UTC": _dt.timezone.utc}  # fmt: skip
MODULES: Dict[str, Dict[str, Any]] = {
    "datetime": DATETIME,
    "math": {
        **{k: getattr(math, k) for k in ("pi", "e", "inf", "nan", "tau")},
        **{
            k: getattr(math, k)
            for k in (
                "floor",
                "ceil",
                "sqrt",
                "isqrt",
                "fabs",
                "trunc",
                "log",
                "log10",
                "log2",
                "exp",
                "pow",
                "isclose",
                "isfinite",
                "isnan",
                "isinf",
                "fsum",
                "gcd",
                "copysign",
                "modf",
                "hypot",
                "radians",
                "degrees",
                "sin",
                "cos",
                "tan",
            )
        },
        "prod": _Fn("prod", _safe_prod),
    },  # fmt: skip
    "statistics": {
        k: getattr(statistics, k)
        for k in (
            "mean",
            "fmean",
            "median",
            "median_low",
            "median_high",
            "mode",
            "stdev",
            "pstdev",
            "variance",
            "pvariance",
        )
    },  # fmt: skip
    "collections": {
        "Counter": collections.Counter,
        "defaultdict": collections.defaultdict,
        "OrderedDict": collections.OrderedDict,
    },  # fmt: skip
    "decimal": {
        "Decimal": decimal.Decimal,
        "InvalidOperation": decimal.InvalidOperation,
        **{k: getattr(decimal, k) for k in dir(decimal) if k.startswith("ROUND_")},
    },  # fmt: skip
    "calendar": {
        **{k: getattr(calendar, k) for k in ("monthrange", "isleap", "leapdays", "weekday")},
        **{k: getattr(calendar, k) for k in ("month_name", "month_abbr", "day_name", "day_abbr")},
    },
    "json": {"dumps": _Fn("dumps", _safe_dumps), "loads": _Fn("loads", _safe_loads)},
}
PREBOUND = ("datetime", "math", "statistics", "json")  # names the code may use without an import
SAFE_CALLABLES = {
    id(v)
    for v in [*BUILTINS.values(), *(x for names in MODULES.values() for x in names.values())]
    if callable(v) and not isinstance(v, (_Fn, _Method))
}
DATA_TYPES = (str, list, tuple, dict, set, frozenset, range)
_CAL_NAMES = tuple({type(calendar.month_name), type(calendar.day_name)})

_STR = {
    "capitalize", "casefold", "center", "count", "endswith", "find", "format", "index", "isalnum", "isalpha",
    "isdecimal", "isdigit", "islower", "isnumeric", "isspace", "istitle", "isupper", "join", "ljust", "lower",
    "lstrip", "partition", "removeprefix", "removesuffix", "replace", "rfind", "rindex", "rjust", "rpartition",
    "rsplit", "rstrip", "split", "splitlines", "startswith", "strip", "swapcase", "title", "upper", "zfill",
}  # fmt: skip
_LIST = {"append", "extend", "insert", "pop", "remove", "index", "count", "sort", "reverse", "copy", "clear"}
_DICT = {"get", "items", "keys", "values", "setdefault", "update", "pop", "popitem", "copy", "clear"}
_SET = {"add", "update", "discard", "remove", "pop", "union", "intersection", "difference", "symmetric_difference",
        "issubset", "issuperset", "isdisjoint", "copy", "clear"}  # fmt: skip
_DATE = {"isoformat", "strftime", "replace", "weekday", "isoweekday", "isocalendar", "toordinal", "ctime"}
# (type, data attributes, methods); the first type that matches decides, so a subclass comes before its base
METHODS: List[tuple] = [
    (bool, set(), set()),
    (int, set(), {"is_integer"}),
    (float, set(), {"is_integer"}),
    (str, set(), _STR),
    (list, set(), _LIST),
    (tuple, {"year", "week", "weekday"}, {"index", "count"}),  # isocalendar() gives a tuple with these fields
    (collections.Counter, set(), _DICT | {"most_common", "total", "subtract"}),
    (dict, set(), _DICT),
    ((set, frozenset), set(), _SET),
    (_dt.datetime, {"year", "month", "day", "hour", "minute", "second", "microsecond", "tzinfo"},
     _DATE | {"date", "time", "timestamp", "astimezone", "utcoffset"}),
    (_dt.date, {"year", "month", "day"}, _DATE),
    (_dt.time, {"hour", "minute", "second", "microsecond"}, {"isoformat", "strftime", "replace"}),
    (_dt.timedelta, {"days", "seconds", "microseconds"}, {"total_seconds"}),
    (_dt.timezone, set(), {"utcoffset", "tzname"}),
    (decimal.Decimal, set(), {"quantize", "normalize", "to_integral_value", "to_integral", "copy_abs", "is_zero",
                              "is_nan", "sqrt", "adjusted"}),
    (BaseException, {"args"}, set()),
]  # fmt: skip
# class attributes: (constants, methods); now/today/utcnow use the world clock
CLASS_ATTRS = {
    _dt.datetime: ({"min", "max"}, {"now", "today", "utcnow", "fromisoformat", "strptime", "fromtimestamp",
                                    "utcfromtimestamp", "combine", "fromordinal"}),
    _dt.date: ({"min", "max"}, {"today", "fromisoformat", "fromordinal", "fromtimestamp"}),
    _dt.timedelta: ({"min", "max"}, set()),
    _dt.timezone: ({"utc"}, set()),
    _dt.time: ({"min", "max"}, {"fromisoformat"}),
    decimal.Decimal: (set(), {"from_float"}),
    dict: (set(), {"fromkeys"}),
}  # fmt: skip

_BINOPS: Dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a**b,
    ast.BitAnd: lambda a, b: a & b,
    ast.BitOr: lambda a, b: a | b,
    ast.BitXor: lambda a, b: a ^ b,
    ast.LShift: lambda a, b: a << b,
    ast.RShift: lambda a, b: a >> b,
}
_CMPOPS: Dict[type, Callable[[Any, Any], bool]] = {
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: lambda a, b: a is b,
    ast.IsNot: lambda a, b: a is not b,
}
_WHAT = {
    "FunctionDef": "def (function definitions)",
    "AsyncFunctionDef": "def (function definitions)",
    "Lambda": "lambda",
    "ClassDef": "class",
    "Return": "return",
    "With": "with",
    "Global": "global",
    "Nonlocal": "nonlocal",
    "Yield": "yield",
    "YieldFrom": "yield",
    "Await": "await",
    "Assert": "assert",
    "Match": "match",
}


def _check_binop(op: ast.operator, a: Any, b: Any) -> None:
    num = (int, float, decimal.Decimal)
    if isinstance(op, ast.Pow) and isinstance(a, num) and isinstance(b, num):
        if abs(b) > MAX_EXPONENT:
            _refuse(f"an exponent above {MAX_EXPONENT}")
        if (
            isinstance(a, int)
            and isinstance(b, int)
            and b > 0
            and abs(a) > 1
            and a.bit_length() * b > MAX_INT_BITS
        ):
            _refuse(f"a number larger than {MAX_INT_BITS} bits")
    elif isinstance(op, ast.LShift) and isinstance(b, int) and b > MAX_INT_BITS:
        _refuse(f"a number larger than {MAX_INT_BITS} bits")
    elif isinstance(op, ast.Mult):
        seq, n = (a, b) if isinstance(b, int) else (b, a)
        if isinstance(seq, (str, list, tuple)) and isinstance(n, int) and n > 0:
            if (len(seq) if isinstance(seq, str) else _size(seq)) * n > MAX_LEN:
                _refuse(f"a value longer than {MAX_LEN} characters")
    elif isinstance(op, ast.Mod) and isinstance(a, str):
        for width in re.findall(r"%(?:\([^)]*\))?[-#0 +]*(\*|\d*)(?:\.(\*|\d*))?", a):
            if "*" in width or any(w and int(w) > MAX_FORMAT_WIDTH for w in width):
                _refuse(f"a format width above {MAX_FORMAT_WIDTH}")
        _size(b)
    elif isinstance(op, ast.Add) and isinstance(a, (str, list, tuple)) and isinstance(b, (str, list, tuple)):
        if len(a) + len(b) > MAX_LEN:
            _refuse(f"a value longer than {MAX_LEN} characters")


def _isinstance(value: Any, kinds: Any) -> bool:
    def one(k: Any) -> Any:
        if isinstance(k, tuple):
            return tuple(one(x) for x in k)
        if isinstance(k, _Fn) and k.cls is not None:
            return k.cls
        if isinstance(k, type) and (id(k) in SAFE_CALLABLES or k in METHODS_TYPES):
            return k
        _refuse("isinstance with something that is not a type")

    return isinstance(value, one(kinds))


METHODS_TYPES = {t for kinds, _, _ in METHODS for t in (kinds if isinstance(kinds, tuple) else (kinds,))}
BUILTINS["isinstance"] = _Fn("isinstance", _isinstance)


# -- the interpreter --------------------------------------------------------------------------------------------------


class _Interpreter:
    def __init__(self, now: str):
        self.base = _clock(now)
        self.out = io.StringIO()
        self.env: Dict[str, Any] = {name: _Module(name, MODULES[name]) for name in PREBOUND}
        self.steps = 0
        self.deadline = time.monotonic() + CALC_TIMEOUT_S
        self.builtins = {**BUILTINS, "print": _Fn("print", self._print)}

    # helpers
    def _tick(self) -> None:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise _Abort(f"error: calc stopped after {MAX_STEPS} steps")
        if not self.steps & 1023 and time.monotonic() > self.deadline:
            raise _Abort(f"error: the code ran longer than {CALC_TIMEOUT_S} s")

    def _print(
        self, *args: Any, sep: Optional[str] = " ", end: Optional[str] = "\n", flush: bool = False
    ) -> None:
        text = (" " if sep is None else sep).join(_safe_str(a) for a in args) + ("\n" if end is None else end)
        if self.out.tell() + len(text) > MAX_LEN:
            _refuse(f"printed output longer than {MAX_LEN} characters")
        self.out.write(text)

    def _name(self, name: str) -> Any:
        if name in self.env:
            return self.env[name]
        if name in self.builtins:
            return self.builtins[name]
        raise NameError(f"name '{name}' is not defined")

    def _attr(self, obj: Any, name: str) -> Any:
        if name.startswith("_"):
            _refuse(f"the attribute .{name}")
        if isinstance(obj, _Module):
            if name in obj.names:
                return obj.names[name]
            _refuse(f"{obj.name}.{name} (allowed: {', '.join(sorted(obj.names))})")
        if isinstance(obj, type):
            consts, methods = CLASS_ATTRS.get(obj, (set(), set()))
            if name in consts:
                return getattr(obj, name)
            if name in methods:
                if name in ("now", "today", "utcnow"):
                    return self._clock_method(obj, name)
                return _Method(obj, name)
            _refuse(f"{obj.__name__}.{name}")
        for kinds, attrs, methods in METHODS:
            if isinstance(obj, kinds):
                if name in attrs and hasattr(obj, name):
                    return getattr(obj, name)
                if name in methods:
                    return _Method(obj, name)
                break
        kind = obj.name if isinstance(obj, (_Fn, _Method)) else type(obj).__name__
        _refuse(f"the attribute .{name} of {kind}")

    def _clock_method(self, cls: type, name: str) -> _Fn:
        base = self.base
        if cls is _dt.date:
            return _Fn("today", lambda: _world_now(base).date())
        if name == "now":
            return _Fn("now", lambda tz=None: _world_now(base, tz))
        if name == "utcnow":
            return _Fn("utcnow", lambda: _world_now(base, _dt.timezone.utc).replace(tzinfo=None))
        return _Fn("today", lambda: _world_now(base))

    def _call(self, fn: Any, args: List[Any], kwargs: Dict[str, Any]) -> Any:
        if not (isinstance(fn, (_Fn, _Method)) or id(fn) in SAFE_CALLABLES):
            _refuse(f"a call of {getattr(fn, '__name__', type(fn).__name__)}")
        return _checked(fn(*args, **kwargs))

    # statements
    def run(self, body: List[ast.stmt]) -> None:
        for st in body:
            self._exec(st)

    def _exec(self, st: ast.stmt) -> None:
        self._tick()
        kind = type(st).__name__
        handler = getattr(self, "_s_" + kind, None)
        if handler is None:
            _refuse(_WHAT.get(kind, kind))
        handler(st)

    def _s_Expr(self, st: ast.Expr) -> None:
        self._eval(st.value)

    def _s_Pass(self, st: ast.Pass) -> None:
        return None

    def _s_Assign(self, st: ast.Assign) -> None:
        value = self._eval(st.value)
        for target in st.targets:
            self._assign(target, value)

    def _s_AnnAssign(self, st: ast.AnnAssign) -> None:
        if st.value is not None:
            self._assign(st.target, self._eval(st.value))

    def _s_AugAssign(self, st: ast.AugAssign) -> None:
        if isinstance(st.target, ast.Name):
            current = self._name(st.target.id)
        elif isinstance(st.target, ast.Subscript):
            current = self._eval(st.target.value)[self._eval(st.target.slice)]
        else:
            _refuse("assignment to an attribute")
        self._assign(st.target, self._binop(st.op, current, self._eval(st.value)))

    def _s_Delete(self, st: ast.Delete) -> None:
        for t in st.targets:
            if isinstance(t, ast.Name):
                self.env.pop(t.id, None)
            elif isinstance(t, ast.Subscript):
                del self._eval(t.value)[self._eval(t.slice)]
            else:
                _refuse("del of an attribute")

    def _s_If(self, st: ast.If) -> None:
        self.run(st.body if self._eval(st.test) else st.orelse)

    def _s_For(self, st: ast.For) -> None:
        for item in self._eval(st.iter):
            self._tick()
            self._assign(st.target, item)
            try:
                self.run(st.body)
            except _Break:
                return
            except _Continue:
                continue
        self.run(st.orelse)

    def _s_While(self, st: ast.While) -> None:
        while self._eval(st.test):
            try:
                self.run(st.body)
            except _Break:
                return
            except _Continue:
                continue
        self.run(st.orelse)

    def _s_Break(self, st: ast.Break) -> None:
        raise _Break()

    def _s_Continue(self, st: ast.Continue) -> None:
        raise _Continue()

    def _s_Import(self, st: ast.Import) -> None:
        for alias in st.names:
            if alias.name not in MODULES:
                _refuse(f"import {alias.name} (allowed: {', '.join(MODULES)})")
            self.env[alias.asname or alias.name] = _Module(alias.name, MODULES[alias.name])

    def _s_ImportFrom(self, st: ast.ImportFrom) -> None:
        if st.level or st.module not in MODULES:
            _refuse(f"import from {st.module} (allowed: {', '.join(MODULES)})")
        names = MODULES[st.module]
        for alias in st.names:
            if alias.name not in names:
                _refuse(f"{st.module}.{alias.name} (allowed: {', '.join(sorted(names))})")
            self.env[alias.asname or alias.name] = names[alias.name]

    def _s_Raise(self, st: ast.Raise) -> None:
        exc = self._eval(st.exc) if st.exc is not None else ValueError()
        if isinstance(exc, type) and issubclass(exc, Exception):
            exc = exc()
        if not isinstance(exc, Exception):
            _refuse("raise of something that is not an exception")
        raise exc

    def _s_Try(self, st: ast.Try) -> None:
        try:
            try:
                self.run(st.body)
            except Exception as exc:  # the code's own errors; refusals and limits are not Exceptions
                for h in st.handlers:
                    kinds = self._eval(h.type) if h.type is not None else Exception
                    if _isinstance(exc, kinds):
                        if h.name:
                            self.env[h.name] = exc
                        self.run(h.body)
                        break
                else:
                    raise
            else:
                self.run(st.orelse)
        finally:
            self.run(st.finalbody)

    def _assign(self, target: ast.expr, value: Any) -> None:
        if isinstance(target, ast.Name):
            self.env[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            items = list(value)
            stars = [i for i, t in enumerate(target.elts) if isinstance(t, ast.Starred)]
            if not stars:
                if len(items) != len(target.elts):
                    if len(items) > len(target.elts):
                        raise ValueError(f"too many values to unpack (expected {len(target.elts)})")
                    raise ValueError(
                        f"not enough values to unpack (expected {len(target.elts)}, got {len(items)})"
                    )
                for t, v in zip(target.elts, items):
                    self._assign(t, v)
                return
            i, after = stars[0], len(target.elts) - stars[0] - 1
            if len(items) < i + after:
                raise ValueError(
                    f"not enough values to unpack (expected at least {i + after}, got {len(items)})"
                )
            for t, v in zip(target.elts[:i], items[:i]):
                self._assign(t, v)
            self._assign(target.elts[i].value, items[i : len(items) - after])  # type: ignore[attr-defined]
            for t, v in zip(target.elts[i + 1 :], items[len(items) - after :]):
                self._assign(t, v)
        elif isinstance(target, ast.Subscript):
            obj = self._eval(target.value)
            if not isinstance(obj, (list, dict)):
                _refuse(f"item assignment on a {type(obj).__name__}")
            obj[self._eval(target.slice)] = value
        else:
            _refuse("assignment to an attribute" if isinstance(target, ast.Attribute) else "this assignment")

    # expressions
    def _eval(self, node: ast.expr) -> Any:
        self._tick()
        kind = type(node).__name__
        handler = getattr(self, "_e_" + kind, None)
        if handler is None:
            _refuse(_WHAT.get(kind, kind))
        return handler(node)

    def _e_Constant(self, node: ast.Constant) -> Any:
        if isinstance(node.value, bytes) or node.value is Ellipsis:
            _refuse("bytes or ...")
        return node.value

    def _e_Name(self, node: ast.Name) -> Any:
        return self._name(node.id)

    def _e_NamedExpr(self, node: ast.NamedExpr) -> Any:
        value = self._eval(node.value)
        self._assign(node.target, value)
        return value

    def _binop(self, op: ast.operator, a: Any, b: Any) -> Any:
        fn = _BINOPS.get(type(op))
        if fn is None:
            _refuse(f"the operator {type(op).__name__}")
        _check_binop(op, a, b)
        return _checked(fn(a, b))

    def _e_BinOp(self, node: ast.BinOp) -> Any:
        return self._binop(node.op, self._eval(node.left), self._eval(node.right))

    def _e_UnaryOp(self, node: ast.UnaryOp) -> Any:
        v = self._eval(node.operand)
        if isinstance(node.op, ast.Not):
            return not v
        if isinstance(node.op, ast.USub):
            return -v
        if isinstance(node.op, ast.UAdd):
            return +v
        return _checked(~v)

    def _e_BoolOp(self, node: ast.BoolOp) -> Any:
        value: Any = None
        for v in node.values:
            value = self._eval(v)
            if isinstance(node.op, ast.And) and not value:
                return value
            if isinstance(node.op, ast.Or) and value:
                return value
        return value

    def _e_Compare(self, node: ast.Compare) -> bool:
        left = self._eval(node.left)
        for op, comp in zip(node.ops, node.comparators):
            right = self._eval(comp)
            if not _CMPOPS[type(op)](left, right):
                return False
            left = right
        return True

    def _e_IfExp(self, node: ast.IfExp) -> Any:
        return self._eval(node.body) if self._eval(node.test) else self._eval(node.orelse)

    def _e_Attribute(self, node: ast.Attribute) -> Any:
        return self._attr(self._eval(node.value), node.attr)

    def _e_Subscript(self, node: ast.Subscript) -> Any:
        obj = self._eval(node.value)
        if not isinstance(obj, DATA_TYPES + _CAL_NAMES):
            _refuse(f"indexing a {type(obj).__name__}")
        return obj[self._eval(node.slice)]

    def _e_Slice(self, node: ast.Slice) -> slice:
        part = lambda x: None if x is None else self._eval(x)  # noqa: E731
        return slice(part(node.lower), part(node.upper), part(node.step))

    def _items(self, elts: List[ast.expr]) -> List[Any]:
        out: List[Any] = []
        for e in elts:
            if isinstance(e, ast.Starred):
                out.extend(self._eval(e.value))
            else:
                out.append(self._eval(e))
        return out

    def _e_List(self, node: ast.List) -> list:
        return self._items(node.elts)

    def _e_Tuple(self, node: ast.Tuple) -> tuple:
        return tuple(self._items(node.elts))

    def _e_Set(self, node: ast.Set) -> set:
        return set(self._items(node.elts))

    def _e_Dict(self, node: ast.Dict) -> dict:
        out: dict = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                out.update(self._eval(v))
            else:
                out[self._eval(k)] = self._eval(v)
        return out

    def _e_Call(self, node: ast.Call) -> Any:
        fn = self._eval(node.func)
        args = self._items(node.args)
        kwargs: Dict[str, Any] = {}
        for kw in node.keywords:
            if kw.arg is None:
                kwargs.update(self._eval(kw.value))
            else:
                kwargs[kw.arg] = self._eval(kw.value)
        return self._call(fn, args, kwargs)

    def _e_JoinedStr(self, node: ast.JoinedStr) -> str:
        parts = [self._eval(v) for v in node.values]
        text = "".join(parts)
        return _checked(text)

    def _e_FormattedValue(self, node: ast.FormattedValue) -> str:
        value = self._eval(node.value)
        if node.conversion == ord("r"):
            value = _safe_repr(value)
        elif node.conversion == ord("a"):
            _size(value)
            value = ascii(value)
        elif node.conversion == ord("s"):
            value = _safe_str(value)
        spec = self._eval(node.format_spec) if node.format_spec is not None else ""
        return _safe_format(value, spec)

    def _comprehension(self, generators: List[ast.comprehension], emit: Callable[[], None]) -> None:
        saved = self.env
        self.env = dict(saved)
        try:

            def loop(i: int) -> None:
                if i == len(generators):
                    emit()
                    return
                g = generators[i]
                for item in self._eval(g.iter):
                    self._tick()
                    self._assign(g.target, item)
                    if all(self._eval(c) for c in g.ifs):
                        loop(i + 1)

            loop(0)
        finally:
            self.env = saved

    def _e_ListComp(self, node: ast.ListComp) -> list:
        out: list = []
        self._comprehension(node.generators, lambda: out.append(self._eval(node.elt)))
        return out

    _e_GeneratorExp = _e_ListComp

    def _e_SetComp(self, node: ast.SetComp) -> set:
        out: set = set()
        self._comprehension(node.generators, lambda: out.add(self._eval(node.elt)))
        return out

    def _e_DictComp(self, node: ast.DictComp) -> dict:
        out: dict = {}

        def emit() -> None:
            out[self._eval(node.key)] = self._eval(node.value)

        self._comprehension(node.generators, emit)
        return out


def calc(code: str, now: str = "") -> str:
    """Evaluate ``code`` and return what it printed and ``result`` as JSON, or ``error: ...``. ``now``: an ISO time that
    ``now()`` and ``today()`` return (empty: the host clock)."""
    if "__" in code:
        return DUNDER
    interp = _Interpreter(now)
    try:
        tree = ast.parse(code, filename="<string>", mode="exec")
        interp.run(tree.body)
        res = interp.env.get("result")
        if res is not None:
            _size(res)
        tail = "" if res is None else json.dumps(res, default=str)
    except _Abort as stop:
        tail = stop.message
    except (_Break, _Continue):
        tail = "error: SyntaxError: 'break' or 'continue' outside loop"
    except RecursionError:
        tail = "error: calc cannot run this: the input is nested too deeply"
    except Exception as exc:  # the code's own error, as Python reports it
        tail = f"error: {type(exc).__name__}: {exc}"
    return (interp.out.getvalue() + tail or "(no output)")[:RESULT_CHARS]


def calc_tool(now: str = ""):
    """The calculator as a LangChain tool named ``calc``. ``now``: the world's ISO time; now() and today() return it
    (empty: the host clock)."""
    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel, Field

    class Args(BaseModel):
        code: str = Field(description="Python code; set `result` or print the answer")

    def run(code: str) -> str:
        return calc(code, now)

    return StructuredTool.from_function(func=run, name="calc", description=DESCRIPTION, args_schema=Args)
