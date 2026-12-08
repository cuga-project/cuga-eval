"""Adapter feature ``[adapter.calculator]``: a local ``calculate`` tool for exact arithmetic and day counts.

In function-calling mode the model works out amounts, rates and date differences in its head. This
tool evaluates expressions with decimal arithmetic instead. It runs in the worker: tau2 never sees
its calls, so they are not in the trajectory and change nothing in the environment.

Accepted: numbers (``1234.56``, ``$1,234.56``), ``x%`` meaning x/100, ``+ - * /``, ``**``,
parentheses, and the functions ``round(x, n)`` (half up), ``abs``, ``min``, ``max``, ``sum``,
``days_between(d1, d2)`` (whole days from d1 to d2) and ``add_days(d, n)``, with dates in quotes as
``'YYYY-MM-DD'`` or ``'MM/DD/YYYY'``. Anything else is refused with an error text; the tool never
raises. Stdlib only.

One call takes a list of expressions (``CALC_TOOL_SCHEMA``, ``evaluate_many``): each is evaluated on its
own and answered on its own line, in order, so a check over many records takes one call instead of one
call per record.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import re
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext

CALC_TOOL = "calculate"
CALC_TOOL_DESCRIPTION = (
    "Evaluate arithmetic expressions exactly (decimal arithmetic) and return their results. Use it for "
    "amounts, rates, fees, balances, interest, differences, counts and date calculations instead of "
    "working them out yourself. Give all the expressions you need at this point in one call, one per item "
    "(for example one per record when you check a list of records): each is evaluated on its own, and the "
    "results come back one per line in the same order. Numbers may be written 1234.56 or $1,234.56; 4.25% "
    "means 0.0425. Operators: + - * / ** and parentheses. Functions: round(x, n) (half up), abs(x), "
    "min(...), max(...), sum(...), days_between(d1, d2) (whole days from d1 to d2), add_days(d, n); dates "
    "in quotes as 'YYYY-MM-DD' or 'MM/DD/YYYY'. Example: [\"round(15000 * 4.25% / 12, 2)\", "
    "\"days_between('2025-03-01', '2025-04-15')\"]. It only computes: it reads and changes no data."
)
MAX_EXPRESSIONS = 200  # per call
MAX_BATCH_CHARS = 20000  # all expressions of one call together
CALC_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": CALC_TOOL,
        "description": CALC_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "expressions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"The expressions to evaluate, one per item (at most {MAX_EXPRESSIONS}).",
                }
            },
            "required": ["expressions"],
        },
    },
}

MAX_CHARS = 2000
MAX_EXPONENT = 1000
_CONTEXT = Context(prec=34)
_QUOTED = re.compile(r"('[^']*'|\"[^\"]*\")")
_MONEY = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?)")
_PERCENT = re.compile(r"(\d+(?:\.\d+)?|\.\d+)\s*%")
_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_FUNCTIONS = {"round", "abs", "min", "max", "sum", "days_between", "add_days"}


class CalcError(ValueError):
    """An expression the calculator does not evaluate."""


def _prepare(expression: str) -> str:
    """Numbers become exact decimal literals; money signs, thousands separators and percents are
    rewritten. Quoted text (dates) is left as it is."""
    out = []
    for part in _QUOTED.split(expression):
        if _QUOTED.fullmatch(part):
            out.append(part)
            continue
        part = _MONEY.sub(lambda m: m.group(1).replace(",", ""), part).replace("$", "")
        part = _PERCENT.sub(r"(\1/100)", part)
        out.append(_NUMBER.sub(lambda m: f'_dec("{m.group(0)}")', part))
    return "".join(out)


def _date(value) -> dt.date:
    if not isinstance(value, str):
        raise CalcError("a date must be a quoted 'YYYY-MM-DD' or 'MM/DD/YYYY'")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return dt.datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    raise CalcError(f"not a date: {value!r} (use 'YYYY-MM-DD' or 'MM/DD/YYYY')")


def _num(value) -> Decimal:
    if not isinstance(value, Decimal):
        raise CalcError(f"not a number: {value!r}")
    return value


def _integral(value: Decimal, what: str) -> int:
    if value != value.to_integral_value():
        raise CalcError(f"{what} must be a whole number")
    return int(value)


def _places(args: list, name: str) -> int:
    if not 1 <= len(args) <= 2:
        raise CalcError(f"{name} takes a number and optionally the number of decimal places")
    places = _integral(_num(args[1]), "the number of decimal places") if len(args) == 2 else 0
    if not 0 <= places <= 12:
        raise CalcError(f"{name} to 0-12 decimal places")
    return places


def _call(name: str, args: list):
    if name == "round":
        if not args:
            raise CalcError("round takes a number and optionally the number of decimal places")
        return _num(args[0]).quantize(Decimal(1).scaleb(-_places(args, name)), rounding=ROUND_HALF_UP)
    if name == "abs":
        if len(args) != 1:
            raise CalcError("abs takes one number")
        return abs(_num(args[0]))
    if name in ("min", "max", "sum"):
        if not args:
            raise CalcError(f"{name} needs at least one number")
        values = [_num(a) for a in args]
        return min(values) if name == "min" else max(values) if name == "max" else sum(values, Decimal(0))
    if name == "days_between":
        if len(args) != 2:
            raise CalcError("days_between takes two dates")
        return Decimal((_date(args[1]) - _date(args[0])).days)
    if name == "add_days":
        if len(args) != 2:
            raise CalcError("add_days takes a date and a number of days")
        return (
            _date(args[0]) + dt.timedelta(days=_integral(_num(args[1]), "the number of days"))
        ).isoformat()
    raise CalcError(f"unknown function {name}")


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        name = node.func.id
        if name == "_dec" and len(node.args) == 1 and isinstance(node.args[0], ast.Constant):
            return Decimal(node.args[0].value)
        if name in _FUNCTIONS:
            return _call(name, [_eval(a) for a in node.args])
        raise CalcError(f"unknown function {name}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _num(_eval(node.operand))
        return value if isinstance(node.op, ast.UAdd) else -value
    if isinstance(node, ast.BinOp):
        left, right = _num(_eval(node.left)), _num(_eval(node.right))
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            if right == 0:
                raise CalcError("division by zero")
            return left / right
        if isinstance(node.op, ast.Pow):
            if abs(right) > MAX_EXPONENT:
                raise CalcError(f"exponent above {MAX_EXPONENT}")
            if left < 0 and right != right.to_integral_value():
                raise CalcError("a negative number to a fractional power")
            return left**right
        raise CalcError(f"operator {type(node.op).__name__} is not supported (use + - * / **)")
    if isinstance(node, ast.Tuple):
        raise CalcError(
            "one expression only; write numbers without thousands separators unless they start with $"
        )
    raise CalcError(f"unsupported syntax: {type(node).__name__}")


def _format(value) -> str:
    if isinstance(value, str):
        return value
    if value == value.to_integral_value():
        return f"{value.to_integral_value():f}"
    if value.as_tuple().exponent < -10:
        value = value.quantize(Decimal(1).scaleb(-10), rounding=ROUND_HALF_UP)
    return f"{value:f}".rstrip("0").rstrip(".")


def evaluate(expression: str) -> str:
    """One expression's answer: ``= <result>``, or ``Error: <why>`` for anything it does not evaluate."""
    text = (expression or "").strip()
    if not text:
        return "Error: give one expression, for example round(1200 * 3.5% / 12, 2)"
    if len(text) > MAX_CHARS:
        return f"Error: the expression is longer than {MAX_CHARS} characters"
    try:
        tree = ast.parse(_prepare(text), mode="eval")
        with localcontext(_CONTEXT):
            return f"= {_format(_eval(tree))}"
    except CalcError as e:
        return f"Error: {e}"
    except (SyntaxError, InvalidOperation, OverflowError, RecursionError, ValueError, TypeError) as e:
        return f"Error: could not evaluate the expression ({type(e).__name__})"


def split_expressions(value) -> list[str]:
    """The expressions of one batch call: a list as given; a string holding a JSON list of strings; any
    other string, one expression per non-empty line."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value]
    text = str(value).strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
            return [item.strip() for item in parsed]
    return [line.strip() for line in text.splitlines() if line.strip()]


def evaluate_many(value) -> str:
    """The tool's answer: for one expression what ``evaluate`` answers; for several, one line each, in
    order: ``<n>. <expression> = <result>`` or ``<n>. <expression> -> Error: <why>``."""
    items = split_expressions(value)
    if not items:
        return 'Error: give one or more expressions, for example ["round(1200 * 3.5% / 12, 2)"]'
    if len(items) > MAX_EXPRESSIONS:
        return f"Error: at most {MAX_EXPRESSIONS} expressions per call; split them over several calls"
    if sum(len(item) for item in items) > MAX_BATCH_CHARS:
        return (
            f"Error: the expressions are longer than {MAX_BATCH_CHARS} characters together; "
            "split them over several calls"
        )
    if len(items) == 1:
        return evaluate(items[0])
    lines = []
    for n, item in enumerate(items, 1):
        answer = evaluate(item)
        lines.append(f"{n}. {item} {answer}" if answer.startswith("= ") else f"{n}. {item} -> {answer}")
    return "\n".join(lines)
