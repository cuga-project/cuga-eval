"""``[adapter.compare_options]``: a local tool that checks options against requirements exactly and ranks the ones
that meet them all.

Why: when an agent picks one option among several (a product, a plan, a combination), it can compare only part of
the options, or rank by its own criterion instead of the one the customer stated. Doing the comparison is exact
work, so code does it, and the model calls the tool itself, as it calls the calculator.

The model gives:
* the options, with the values it read for each one;
* the requirements, each with a field, an operator, a value, and the words it comes from;
* the goal: fields to prefer higher or lower, most important first.

Code compares:
* numbers exactly (Decimal); dates as dates; true/false and text by equality;
* a missing value makes the option "not decided" (read it first), never a pass or a fail.

The tool never reads or changes data: no knowledge base, no records, no tau2 call. It adds no option of its own and
decides no meaning. The model maps the customer's words to fields and operators; code does what is exact
(AGENTS.md). Whether the given words are copied from the conversation is checked by code (``quotes.quoted_in``),
and the result is only reported.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from cuga_tau3.quotes import quote_form

COMPARE_TOOL = "compare_options"
MAX_OPTIONS = 40
MAX_REQUIREMENTS = 20
MAX_GOALS = 5
MAX_CALLS = 30  # per conversation (the worker counts)
OPERATORS = (">=", "<=", ">", "<", "==", "!=", "in", "not in")
_OPERATOR_FORMS = {
    "=": "==",
    "=>": ">=",
    "=<": "<=",
    "≥": ">=",
    "≤": "<=",
    "≠": "!=",
    "<>": "!=",
    "not_in": "not in",
}
PREFER = ("higher", "lower")
_PREFER_FORMS = {"max": "higher", "min": "lower"}

COMPARE_TOOL_DESCRIPTION = (
    "Compare options exactly: which meet every requirement, and which is best by the customer's goal. Use it "
    "whenever the customer asks you to choose, recommend or compare options (products, accounts, cards, plans, "
    "offers, or combinations of them), before you recommend one or act on one. List every option the documents "
    "offer for the customer's need, not only the ones you expect to fit: the tool rules options out for you. For "
    "each option give the values you read for it, under the same field names the requirements and the goal use; "
    "leave out a value you have not read. Give each requirement (a need the customer stated, or a rule of the "
    "documents for this customer) as a field, an operator and a value, with the exact words it comes from. Give "
    "the goal (what makes one option better for the customer) as fields to prefer higher or lower, most important "
    "first, with the customer's words. Work out combined values (for example a total over a period) with "
    "calculate first. Numbers may be written 1500, $1,500 or 4.5% (read as 0.045, as calculate reads it); dates "
    "as 'YYYY-MM-DD' or 'MM/DD/YYYY'. It answers which options meet every requirement and the best of them by "
    "the goal, and for "
    "every other option the requirement it fails or the value it lacks. It only compares: it reads and changes "
    'no data. Example: options [{"name": "Plan A", "values": {"monthly_fee": 0, "rate": "1.5%"}}, {"name": '
    '"Plan B", "values": {"monthly_fee": 5, "rate": "2.1%"}}], requirements [{"field": "monthly_fee", "op": '
    '"<=", "value": 0, "words": "no monthly fee"}], goal [{"field": "rate", "prefer": "higher", "words": "the '
    'best rate"}].'
)
COMPARE_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": COMPARE_TOOL,
        "description": COMPARE_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "options": {
                    "type": "array",
                    "description": (
                        f"Every option for the customer's need (at most {MAX_OPTIONS}). A combination (for example a "
                        "product together with an add-on) is one option with its combined values."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "The option's name as the documents give it.",
                            },
                            "values": {
                                "type": "object",
                                "description": (
                                    "field -> the value you read for this option: a number, true/false, a date or "
                                    "text. Leave out a field whose value you have not read."
                                ),
                            },
                            "source": {
                                "type": "string",
                                "description": "Where the values come from (a document ID or title, or a tool).",
                            },
                        },
                        "required": ["name", "values"],
                    },
                },
                "requirements": {
                    "type": "array",
                    "description": (
                        "Every condition an option must meet: the customer's stated needs and the documents' rules "
                        f"for this customer (at most {MAX_REQUIREMENTS})."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string"},
                            "op": {"type": "string", "enum": list(OPERATORS)},
                            "value": {
                                "description": "A number, true/false, a date, text, or a list (for in / not in)."
                            },
                            "words": {
                                "type": "string",
                                "description": "The exact words of the customer or the document this comes from.",
                            },
                        },
                        "required": ["field", "op", "value"],
                    },
                },
                "goal": {
                    "type": "array",
                    "description": (
                        f"What makes one option better for the customer, most important first (at most {MAX_GOALS})."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string"},
                            "prefer": {"type": "string", "enum": list(PREFER)},
                            "words": {
                                "type": "string",
                                "description": "The customer's exact words for this goal.",
                            },
                        },
                        "required": ["field", "prefer"],
                    },
                },
            },
            "required": ["options"],
        },
    },
}


class InputError(ValueError):
    """The call's arguments cannot be read; the message goes back to the model."""


# ---------------------------------------------------------------- values

# A plain number: optional sign, optional $, digits with optional thousands commas and decimals, optional % (x% is
# x/100, as the calculate tool reads it, so a rate worked out there compares with a rate copied from a document).
_NUMBER = re.compile(r"(-)?\$? ?(-)?((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+) ?(%)?")
_ISO_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_US_DATE = re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})")
_BOOLEANS = {"true": True, "yes": True, "false": False, "no": False}


@dataclass(frozen=True)
class Value:
    kind: str  # "number", "date", "bool" or "text"
    data: Any
    shown: str  # as the model wrote it


def _date(text: str) -> date | None:
    for pattern, order in ((_ISO_DATE, (1, 2, 3)), (_US_DATE, (3, 1, 2))):
        m = pattern.fullmatch(text)
        if m:
            try:
                return date(*(int(m.group(i)) for i in order))
            except ValueError:
                return None
    return None


def read_value(raw: Any) -> Value:
    """One value as the model wrote it. A list or an object is refused (one value per field)."""
    if isinstance(raw, bool):
        return Value("bool", raw, "true" if raw else "false")
    if isinstance(raw, (int, float)):
        try:
            number = Decimal(str(raw))
        except InvalidOperation as exc:
            raise InputError(f"{raw!r} is not a number") from exc
        if not number.is_finite():  # nan, inf
            raise InputError(f"{raw!r} is not a number")
        return Value("number", number, str(raw))
    if isinstance(raw, (list, dict)):
        raise InputError(
            f"{json.dumps(raw, ensure_ascii=False)} is not one value: give one number, true/false, date or text "
            "per field (for example one true/false field per feature)"
        )
    text = str(raw).strip()
    m = _NUMBER.fullmatch(text)
    if m:
        sign = "-" if (m.group(1) or m.group(2)) else ""
        number = Decimal(sign + m.group(3).replace(",", ""))
        return Value("number", number / 100 if m.group(4) else number, text)
    day = _date(text)
    if day is not None:
        return Value("date", day, text)
    form = quote_form(text)
    if form in _BOOLEANS:
        return Value("bool", _BOOLEANS[form], text)
    return Value("text", form, text)


def _shown(value: Value) -> str:
    return value.shown if value.kind != "text" else f"'{value.shown}'"


def _equal(a: Value, b: Value) -> bool | str:
    if a.kind != b.kind:
        return f"{_shown(a)} and {_shown(b)} are not the same kind of value (number, date, true/false, text)"
    return a.data == b.data


def compare(op: str, left: Value, right: Value | list[Value]) -> bool | str:
    """``left op right``: True or False, or why the two cannot be compared."""
    if op in ("in", "not in"):
        items = right if isinstance(right, list) else [right]
        found = any(_equal(left, item) is True for item in items)
        if not found:  # an item of another kind can match nothing: the answer is not known, as for ==
            mismatch = next((why for item in items if isinstance(why := _equal(left, item), str)), None)
            if mismatch is not None:
                return mismatch
        return found if op == "in" else not found
    if not isinstance(right, Value):
        return f"{op} needs one value, not a list"
    if op in ("==", "!="):
        same = _equal(left, right)
        return same if isinstance(same, str) else (same if op == "==" else not same)
    if left.kind != right.kind or left.kind not in ("number", "date"):
        return f"{_shown(left)} and {_shown(right)} cannot be ordered: give two numbers or two dates"
    a, b = left.data, right.data
    return {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b}[op]


# ---------------------------------------------------------------- input


def field_key(name: Any) -> str:
    """A field's name for matching: lower case, spaces and hyphens as underscores."""
    return re.sub(r"[\s\-]+", "_", str(name).strip().lower())


def _items(value: Any, name: str) -> list[Any]:
    """A list argument; a model may send it as JSON text or as one object."""
    if value in (None, "", [], {}):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise InputError(f"{name} must be a list of objects") from exc
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise InputError(f"{name} must be a list of objects")
    return value


@dataclass
class Option:
    name: str
    values: dict[str, Value]
    source: str


@dataclass
class Requirement:
    field: str
    key: str
    op: str
    value: Value | list[Value]
    words: str


@dataclass
class Goal:
    field: str
    key: str
    prefer: str
    words: str


def _options(raw: Any) -> list[Option]:
    items = _items(raw, "options")
    if not items:
        raise InputError("give the options to compare")
    if len(items) > MAX_OPTIONS:
        raise InputError(f"at most {MAX_OPTIONS} options per call")
    options, names = [], set()
    for i, item in enumerate(items, 1):
        name = str(item.get("name") or "").strip()
        if not name:
            raise InputError(f"option {i} has no name")
        if quote_form(name) in names:
            raise InputError(f"option '{name}' is given twice")
        names.add(quote_form(name))
        values = item.get("values")
        if values is None:  # values given beside the name
            values = {k: v for k, v in item.items() if k not in ("name", "source")}
        if isinstance(values, str):
            try:
                values = json.loads(values)
            except ValueError as exc:
                raise InputError(f"the values of option '{name}' must be an object: field -> value") from exc
        if not isinstance(values, dict):
            raise InputError(f"the values of option '{name}' must be an object: field -> value")
        read: dict[str, Value] = {}
        for field, raw in values.items():
            key = field_key(field)
            if key in read:
                raise InputError(f"option '{name}' gives the field '{field}' twice")
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                continue  # no value read: the same as leaving the field out
            try:
                read[key] = read_value(raw)
            except InputError as exc:
                raise InputError(f"option '{name}', field '{field}': {exc}") from exc
        options.append(Option(name, read, str(item.get("source") or "").strip()))
    return options


def _requirements(raw: Any) -> list[Requirement]:
    items = _items(raw, "requirements")
    if len(items) > MAX_REQUIREMENTS:
        raise InputError(f"at most {MAX_REQUIREMENTS} requirements per call")
    out = []
    for i, item in enumerate(items, 1):
        field = str(item.get("field") or "").strip()
        if not field:
            raise InputError(f"requirement {i} has no field")
        op = " ".join(str(item.get("op") or "").strip().lower().split())
        op = _OPERATOR_FORMS.get(op, op)
        if op not in OPERATORS:
            raise InputError(f"requirement '{field}': the operator must be one of {', '.join(OPERATORS)}")
        if "value" not in item:
            raise InputError(f"requirement '{field}' has no value")
        raw = item["value"]
        try:
            if op in ("in", "not in"):
                if isinstance(raw, str) and raw.strip().startswith("["):
                    try:
                        raw = json.loads(raw)
                    except ValueError:
                        pass
                value: Value | list[Value] = [
                    read_value(v) for v in (raw if isinstance(raw, list) else [raw])
                ]
            else:
                value = read_value(raw)
        except InputError as exc:
            raise InputError(f"requirement '{field}': {exc}") from exc
        out.append(Requirement(field, field_key(field), op, value, str(item.get("words") or "").strip()))
    return out


def _goals(raw: Any) -> list[Goal]:
    items = _items(raw, "goal")
    if len(items) > MAX_GOALS:
        raise InputError(f"at most {MAX_GOALS} goal fields per call")
    out = []
    for i, item in enumerate(items, 1):
        field = str(item.get("field") or "").strip()
        if not field:
            raise InputError(f"goal {i} has no field")
        prefer = str(item.get("prefer") or "").strip().lower()
        prefer = _PREFER_FORMS.get(prefer, prefer)
        if prefer not in PREFER:
            raise InputError(f"goal '{field}': prefer must be higher or lower")
        out.append(Goal(field, field_key(field), prefer, str(item.get("words") or "").strip()))
    return out


# ---------------------------------------------------------------- comparison


def _requirement_text(r: Requirement) -> str:
    value = (
        "[" + ", ".join(_shown(v) for v in r.value) + "]" if isinstance(r.value, list) else _shown(r.value)
    )
    return f"{r.field} {r.op} {value}"


def _goal_key(option: Option, goals: list[Goal]) -> tuple[list[Value] | None, str]:
    """The option's goal values, or (None, why it cannot be ranked)."""
    values = []
    for g in goals:
        v = option.values.get(g.key)
        if v is None:
            return None, f"no value for {g.field}"
        if v.kind not in ("number", "date"):
            return None, f"{g.field} {_shown(v)} is not a number or a date"
        values.append(v)
    return values, ""


def _order(a: list[Value], b: list[Value], goals: list[Goal]) -> int:
    for x, y, g in zip(a, b, goals):
        if x.data == y.data:
            continue
        better = x.data > y.data if g.prefer == "higher" else x.data < y.data
        return -1 if better else 1
    return 0


def run(
    options: Any = None,
    requirements: Any = None,
    goal: Any = None,
    said: Callable[[str], bool] | None = None,
) -> tuple[str, str]:
    """(the answer for the model, a one-line summary for the log). ``said(words)``: whether the words are copied
    from the conversation (None: not checked)."""
    try:
        opts, reqs, goals = _options(options), _requirements(requirements), _goals(goal)
        if not reqs and not goals:
            raise InputError("give at least one requirement or a goal")
    except InputError as exc:
        return f"Error: {exc}", f"input error: {exc}"

    eligible: list[Option] = []
    ruled_out: list[tuple[Option, list[str]]] = []
    undecided: list[tuple[Option, list[str]]] = []
    for o in opts:
        fails, unknown = [], []
        for r in reqs:
            v = o.values.get(r.key)
            if v is None:
                unknown.append(f"no value for {r.field}")
                continue
            result = compare(r.op, v, r.value)
            if isinstance(result, str):
                unknown.append(f"{r.field}: {result}")
            elif not result:
                fails.append(f"{r.field} {_shown(v)} fails {_requirement_text(r)}")
        if fails:
            ruled_out.append((o, fails))
        elif unknown:
            undecided.append((o, unknown))
        else:
            eligible.append(o)

    lines = [
        f"{len(opts)} option(s), {len(reqs)} requirement(s), goal: "
        + (", then ".join(f"{g.field} {g.prefer}" for g in goals) or "none")
        + "."
    ]
    if reqs:
        lines.append(
            "Requirements: "
            + "; ".join(_requirement_text(r) + (f' ("{r.words}")' if r.words else "") for r in reqs)
            + "."
        )
    if goals:
        lines.append(
            "Goal: "
            + ", then ".join(f"{g.field} {g.prefer}" + (f' ("{g.words}")' if g.words else "") for g in goals)
            + "."
        )
    head = "Meet every requirement" if reqs else "No requirements given; options"
    lines.append(f"{head} ({len(eligible)}): " + (", ".join(o.name for o in eligible) or "none") + ".")
    if goals and eligible:
        keyed, unranked = [], []
        for o in eligible:
            values, why = _goal_key(o, goals)
            if values is None:
                unranked.append(f"{o.name} ({why})")
            else:
                keyed.append((o, values))
        kinds_ok = all(len({v[i].kind for _, v in keyed}) <= 1 for i in range(len(goals)))
        if keyed and not kinds_ok:
            unranked += [f"{o.name} (the goal fields mix numbers and dates)" for o, _ in keyed]
            keyed = []
        keyed.sort(key=functools.cmp_to_key(lambda a, b: _order(a[1], b[1], goals)))
        groups: list[list[tuple[Option, list[Value]]]] = []
        for item in keyed:
            if groups and _order(groups[-1][0][1], item[1], goals) == 0:
                groups[-1].append(item)
            else:
                groups.append([item])

        def described(group: list[tuple[Option, list[Value]]]) -> str:
            names = " and ".join(o.name for o, _ in group) + (" tie" if len(group) > 1 else "")
            shown = ", ".join(f"{g.field} {_shown(v)}" for g, v in zip(goals, group[0][1]))
            return f"{names} ({shown})"

        if groups:
            lines.append(
                "Best by the goal: "
                + described(groups[0])
                + "".join(f"; next: {described(g)}" for g in groups[1:])
                + "."
            )
        if unranked:
            lines.append("Not ranked: " + "; ".join(unranked) + ".")
    elif reqs and not goals and eligible:
        lines.append("No goal given: these are not ranked.")
    if ruled_out:
        lines.append(f"Ruled out ({len(ruled_out)}):")
        lines += [f"- {o.name}: " + "; ".join(why) + "." for o, why in ruled_out]
    if undecided:
        lines.append(
            f"Not decided ({len(undecided)}): read the missing values before ruling these in or out."
        )
        lines += [f"- {o.name}: " + "; ".join(why) + "." for o, why in undecided]
    missing = []
    if said is not None:
        for r in reqs:
            if r.words and not said(r.words):
                missing.append(f'"{r.words}" (requirement {r.field})')
        for g in goals:
            if g.words and not said(g.words):
                missing.append(f'"{g.words}" (goal {g.field})')
    if missing:
        lines.append(
            "Words not found in the customer's messages, the tool results or the documents: "
            + "; ".join(missing)
            + ". Check them against what was actually said or written."
        )
    summary = (
        f"{len(opts)} options, {len(reqs)} requirements, {len(goals)} goal fields: {len(eligible)} meet all, "
        f"{len(ruled_out)} ruled out, {len(undecided)} not decided; {len(missing)} words not found"
    )
    return "\n".join(lines), summary
