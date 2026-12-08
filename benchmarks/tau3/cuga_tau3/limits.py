"""``[adapter.check_limit]``: a local tool that checks a counted limit or a waiting period exactly.

Why: when a rule limits how many times something may be done (in a period, open at one time, or only after a number
of requests) or how soon (a waiting period), an agent can check the rule against the state at the start of the
conversation and not count what happens in it: its own acts, or several acts made together. Counting is exact work,
so code does it, and the model calls the tool itself, as it calls the calculator.

The model gives:
* the rule's words, and the rule as a count condition (an operator and a number, with an optional window before now)
  or a wait (a start and the days or hours that must pass), or both;
* the earlier events it found, with their dates when a window applies;
* optionally, tools whose accepted calls in this conversation count as earlier events, with argument values that
  select them;
* optionally, the new acts it plans, in order;
* now, the current date or date-time, when a window or a wait applies.

Code counts:
* the given events inside the window: the N days (or months) that end now, an event exactly N days before now not
  included. With dates and times on both sides the window is exact; with dates only it is N calendar dates ending
  with now's date. Events outside it are listed and not counted. An undated event while a window applies makes the
  count a range, and so does an event on the window's first or last day when only one of the event and now has a
  time of day; an act whose verdict differs across the range is "not decided" (the unknown path);
* this conversation's accepted calls of the named tools (the worker passes the calls it relayed to tau2; a rejected
  call is not counted);
* each new act in turn, with the new acts before it counting as earlier events.

A wait is exact when the start and now both have a time of day, and counts calendar days when both are dates only.
When only one has a time, the wait is decided only if every time of day the other could have gives the same answer;
otherwise it is "not decided". A rule with a count and a wait gets one final verdict per act: allowed only when both
allow it.

The tool never reads or changes data: no knowledge base, no records, no tau2 call. It decides no meaning. The model
maps the rule's words to an operator, a number and a window, and decides which events are of the counted kind
(AGENTS.md). Code checks whether the rule's words and the dates are copied from the conversation
(``quotes.quoted_in``) and only reports the result.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from cuga_tau3.quotes import quote_form

LIMIT_TOOL = "check_limit"
MAX_EVENTS = 100
MAX_ACTS = 30
MAX_OWN = 5
MAX_CALLS = 30  # per conversation (the worker counts)
OPERATORS = ("<=", "<", ">=", ">", "==")
_OPERATOR_FORMS = {"=": "==", "=>": ">=", "=<": "<=", "≥": ">=", "≤": "<="}
DISCOVERABLE = "call_discoverable_agent_tool"  # tau2's tool that runs a discoverable tool by name
_SHOWN_PER_LIST = 10

LIMIT_TOOL_DESCRIPTION = (
    "Check a counted limit or a waiting period exactly, before you act. Use it before any write, offer or promise "
    "that a rule limits by how many earlier events there are (for example: at most 4 guest passes per month; no "
    "more than 3 bookings open at one time; only after the member has attended 10 classes) or by a waiting period "
    "(for example: only 14 days after joining). Give the rule's exact words, and the rule as a count condition, a "
    "wait, or both; with both, an act is allowed only when both allow it. Count "
    "condition: the condition the number of EARLIER events must meet for one more act to be allowed (op and value), "
    "and the window before now in which events count, if the rule has one. Earlier events are: the events you list "
    "from the records or the conversation (with their dates when there is a window); this conversation's accepted "
    "calls of the tools you name in own_calls (counted by code, so your own acts are never missed); and, for each "
    "new act you list, the new acts listed before it. When you plan several acts of the counted kind, list them "
    "all as new_acts, in the order you would make them: each is checked in turn. Wait: the date or date-time the "
    "period starts, and the days or hours that must pass. Give now (the current date or date-time as the "
    "conversation shows it) when there is a window or a wait. Dates as 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM:SS' or "
    "'MM/DD/YYYY'. It answers which acts the rule allows and why, counted exactly; it reads and changes no data. "
    "Example: a document says 'at most 2 fee refunds in any 90 days'; the records show refunds on 2025-01-20 and "
    "2024-09-01; now is 2025-03-01; you plan two refunds. Call: rule_words 'at most 2 fee refunds in any 90 days', "
    'now "2025-03-01", count {"op": "<", "value": 2, "window_days": 90} (with the new refund the total must stay at '
    'most 2, so fewer than 2 may come before it), events [{"what": "refund", "date": "2025-01-20"}, {"what": '
    '"refund", "date": "2024-09-01"}], own_calls [{"tool": "refund_fee", "where": {"account_id": "A1"}}], '
    'new_acts ["refund of the March fee", "refund of the April fee"]. Answer: 1 earlier refund in the window; the '
    "first new refund is allowed (1 < 2), the second is not (2 < 2 fails)."
)
LIMIT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": LIMIT_TOOL,
        "description": LIMIT_TOOL_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "rule_words": {
                    "type": "string",
                    "description": "The rule's exact words, copied from the document, your instructions or the customer.",
                },
                "count": {
                    "type": "object",
                    "description": (
                        "The count condition: the number of earlier events must be <op> <value> for one more act to "
                        "be allowed. Optional window: window_days or window_months before now."
                    ),
                    "properties": {
                        "op": {"type": "string", "enum": list(OPERATORS)},
                        "value": {"type": "integer"},
                        "window_days": {"type": "integer"},
                        "window_months": {"type": "integer"},
                    },
                    "required": ["op", "value"],
                },
                "events": {
                    "type": "array",
                    "description": (
                        f"Earlier events of the counted kind that you found in the records or the conversation (at "
                        f"most {MAX_EVENTS}); not your own calls named in own_calls."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "what": {
                                "type": "string",
                                "description": "A short label, for example a record ID.",
                            },
                            "date": {
                                "type": "string",
                                "description": "Its date as shown (needed with a window).",
                            },
                        },
                        "required": ["what"],
                    },
                },
                "own_calls": {
                    "type": "array",
                    "description": (
                        "Tools whose accepted calls in this conversation count as earlier events, each with the "
                        f"argument values that select the calls that count (at most {MAX_OWN})."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string", "description": "The tool's exact name."},
                            "where": {
                                "type": "object",
                                "description": "argument -> value; omit to count every call.",
                            },
                        },
                        "required": ["tool"],
                    },
                },
                "new_acts": {
                    "type": "array",
                    "description": (
                        f"The acts you plan, in the order you would make them (at most {MAX_ACTS}). Each is checked; "
                        "each counts as an earlier event for the acts after it."
                    ),
                    "items": {"type": "string"},
                },
                "wait": {
                    "type": "object",
                    "description": "A waiting period: the act is allowed only once days or hours have passed since.",
                    "properties": {
                        "since": {
                            "type": "string",
                            "description": "The date or date-time the period starts, as shown.",
                        },
                        "days": {"type": "number"},
                        "hours": {"type": "number"},
                    },
                    "required": ["since"],
                },
                "now": {
                    "type": "string",
                    "description": "The current date or date-time as the conversation shows it.",
                },
            },
            "required": ["rule_words"],
        },
    },
}


class InputError(ValueError):
    """The call's arguments cannot be read; the message goes back to the model."""


# ---------------------------------------------------------------- dates

# Fixed formats only: ISO date with an optional time, or MM/DD/YYYY with an optional time; an optional time zone
# mark at the end is ignored (one conversation has one clock).
_ZONE = r"(?: ?(?:[A-Z]{2,5}|Z|[+-][0-9]{2}:?[0-9]{2}))?"
_ISO = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[ T]([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?)?" + _ZONE)
_US = re.compile(r"([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})(?: ([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?)?" + _ZONE)


@dataclass(frozen=True)
class When:
    day: date
    at: datetime | None  # None: a date without a time
    shown: str  # as the model wrote it


def read_when(raw: Any, what: str) -> When:
    text = str(raw or "").strip()
    for pattern, order in ((_ISO, (1, 2, 3)), (_US, (3, 1, 2))):
        m = pattern.fullmatch(text)
        if m:
            try:
                day = date(*(int(m.group(i)) for i in order))
                at = (
                    datetime(
                        day.year, day.month, day.day, int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
                    )
                    if m.group(4)
                    else None
                )
            except ValueError as exc:
                raise InputError(f"{what}: '{text}' is not a date") from exc
            return When(day, at, text)
    raise InputError(f"{what}: '{text}' is not a date: use YYYY-MM-DD, YYYY-MM-DD HH:MM:SS or MM/DD/YYYY")


def months_before(day: date, months: int) -> date:
    """The same day ``months`` calendar months earlier (the month's last day when it is shorter)."""
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    month += 1
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(day.day, last))


def _plural(n: int | Decimal, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


# ---------------------------------------------------------------- input


def _whole(raw: Any, what: str, minimum: int = 0) -> int:
    """A whole number as the model wrote it (5, 5.0 or '5')."""
    if isinstance(raw, bool):
        raise InputError(f"{what} must be a whole number")
    try:
        number = Decimal(str(raw).strip())
    except InvalidOperation as exc:
        raise InputError(f"{what} must be a whole number") from exc
    if not number.is_finite() or number != number.to_integral_value() or number < minimum:
        raise InputError(f"{what} must be a whole number of at least {minimum}")
    return int(number)


def _positive(raw: Any, what: str) -> Decimal:
    if isinstance(raw, bool):
        raise InputError(f"{what} must be a number")
    try:
        number = Decimal(str(raw).strip())
    except InvalidOperation as exc:
        raise InputError(f"{what} must be a number") from exc
    if not number.is_finite() or number <= 0:
        raise InputError(f"{what} must be a number above 0")
    return number


def _object(raw: Any, what: str) -> dict[str, Any] | None:
    if raw in (None, "", {}):
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise InputError(f"{what} must be an object") from exc
    if not isinstance(raw, dict):
        raise InputError(f"{what} must be an object")
    return raw


def _list(raw: Any, what: str) -> list[Any]:
    """A list argument; a model may send it as JSON text or as one item."""
    if raw in (None, "", [], {}):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return [raw]  # one plain item
    return raw if isinstance(raw, list) else [raw]


@dataclass(frozen=True)
class Count:
    op: str
    value: int
    window_days: int | None
    window_months: int | None


@dataclass(frozen=True)
class Wait:
    since: When
    days: Decimal | None
    hours: Decimal | None


@dataclass(frozen=True)
class Event:
    what: str
    when: When | None


@dataclass(frozen=True)
class Own:
    tool: str
    where: dict[str, Any]


def _count(raw: Any) -> Count | None:
    item = _object(raw, "count")
    if item is None:
        return None
    op = " ".join(str(item.get("op") or "").split())
    op = _OPERATOR_FORMS.get(op, op)
    if op not in OPERATORS:
        raise InputError(f"count: op must be one of {', '.join(OPERATORS)}")
    if "value" not in item:
        raise InputError("count: give the value the number of earlier events is compared with")
    value = _whole(item["value"], "count: value")
    days, months = item.get("window_days"), item.get("window_months")
    if days not in (None, "") and months not in (None, ""):
        raise InputError("count: give the window in days or in months, not both")
    return Count(
        op,
        value,
        _whole(days, "count: window_days", 1) if days not in (None, "") else None,
        _whole(months, "count: window_months", 1) if months not in (None, "") else None,
    )


def _wait(raw: Any) -> Wait | None:
    item = _object(raw, "wait")
    if item is None:
        return None
    days, hours = item.get("days"), item.get("hours")
    if (days in (None, "")) == (hours in (None, "")):
        raise InputError("wait: give the days or the hours that must pass (one of them)")
    return Wait(
        read_when(item.get("since"), "wait: since"),
        _positive(days, "wait: days") if days not in (None, "") else None,
        _positive(hours, "wait: hours") if hours not in (None, "") else None,
    )


def _events(raw: Any) -> list[Event]:
    items = _list(raw, "events")
    if len(items) > MAX_EVENTS:
        raise InputError(f"at most {MAX_EVENTS} events per call")
    out = []
    for i, item in enumerate(items, 1):
        if isinstance(item, dict):
            what = str(item.get("what") or item.get("name") or item.get("id") or "").strip() or f"event {i}"
            day = item.get("date")
            when = read_when(day, f"event {i} ({what}): date") if day not in (None, "") else None
        else:
            what, when = str(item).strip() or f"event {i}", None
        out.append(Event(what, when))
    return out


def _owns(raw: Any) -> list[Own]:
    items = _list(raw, "own_calls")
    if len(items) > MAX_OWN:
        raise InputError(f"at most {MAX_OWN} tools in own_calls")
    out = []
    for i, item in enumerate(items, 1):
        if isinstance(item, str):
            item = {"tool": item}
        if not isinstance(item, dict) or not str(item.get("tool") or "").strip():
            raise InputError(f"own_calls {i}: give the tool's name")
        where = _object(item.get("where"), f"own_calls {i}: where") or {}
        out.append(Own(str(item["tool"]).strip(), where))
    return out


def _acts(raw: Any) -> list[str]:
    items = _list(raw, "new_acts")
    if len(items) > MAX_ACTS:
        raise InputError(f"at most {MAX_ACTS} new acts per call")
    out = []
    for i, item in enumerate(items, 1):
        label = str((item.get("what") or item.get("name") or "") if isinstance(item, dict) else item).strip()
        out.append(label or f"act {i}")
    return out


# ---------------------------------------------------------------- the conversation's own calls


def relayed_calls(calls: Iterable[tuple[str, Any, Any]]) -> list[tuple[str, dict[str, Any], bool]]:
    """(tool, arguments, accepted) for each call the worker relayed to tau2: a discoverable tool's call under its own
    name and arguments. A call is accepted unless tau2 answered with its error prefix."""
    out = []
    for name, arguments, result in calls:
        tool, args = str(name), arguments if isinstance(arguments, dict) else {}
        if tool == DISCOVERABLE:
            tool = str(args.get("agent_tool_name") or "")
            inner = args.get("arguments")
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except ValueError:
                    inner = {}
            args = inner if isinstance(inner, dict) else {}
        accepted = not (isinstance(result, str) and result.lstrip().startswith("Error"))
        out.append((tool, args, accepted))
    return out


def _same(a: Any, b: Any) -> bool:
    if a == b:
        return True
    try:
        return Decimal(str(a).strip()) == Decimal(str(b).strip())
    except InvalidOperation:
        return quote_form(str(a)) == quote_form(str(b))


def _matches(own: Own, tool: str, args: dict[str, Any]) -> bool:
    return tool == own.tool and all(
        key in args and _same(args[key], value) for key, value in own.where.items()
    )


# ---------------------------------------------------------------- the check


def _place(when: When, now: When, cut: date) -> str:
    """Where an event falls against a window that ends now and starts after ``cut`` (the same time of day as now, or
    the end of that day for dates): "in", "before", "after", or "unsure" when only one of the two has a time of day
    and the event is on the window's first or last day."""
    if when.at is not None and now.at is not None:
        start = datetime.combine(cut, now.at.time())
        return "after" if when.at > now.at else "before" if when.at <= start else "in"
    if when.day > now.day:
        return "after"
    if when.day < cut:
        return "before"
    if when.at is None and now.at is None:  # dates only: the N dates ending with now's date
        return "before" if when.day == cut else "in"
    return "unsure" if when.day in (cut, now.day) else "in"


def _both(count_verdict: str, wait_verdict: str) -> str:
    """One verdict from the count's and the wait's: allowed only when both allow the act."""
    parts = (count_verdict, wait_verdict)
    return "not allowed" if "not allowed" in parts else "not decided" if "not decided" in parts else "allowed"


def _tally(verdicts: list[str]) -> str:
    """'Allowed: 1 of 2 (1); not allowed: 2.' for the verdicts of the new acts, in order."""
    groups = {
        kind: [str(i + 1) for i, v in enumerate(verdicts) if v == kind]
        for kind in ("allowed", "not allowed", "not decided")
    }
    return (
        f"Allowed: {len(groups['allowed'])} of {len(verdicts)}"
        + (f" ({', '.join(groups['allowed'])})" if groups["allowed"] else "")
        + (f"; not allowed: {', '.join(groups['not allowed'])}" if groups["not allowed"] else "")
        + (f"; not decided: {', '.join(groups['not decided'])}" if groups["not decided"] else "")
        + "."
    )


def _holds(op: str, n: int, value: int) -> bool:
    return {"<=": n <= value, "<": n < value, ">=": n >= value, ">": n > value, "==": n == value}[op]


def _listed(items: list[str]) -> str:
    shown = items[:_SHOWN_PER_LIST]
    more = len(items) - len(shown)
    return "; ".join(shown) + (f"; and {more} more" if more > 0 else "")


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min)


def _wait_lines(wait: Wait, now: When) -> tuple[list[str], str]:
    """(answer lines, verdict: allowed, not allowed or not decided)."""
    amount = _plural(wait.days, "day") if wait.days is not None else _plural(wait.hours, "hour")
    need = timedelta(days=float(wait.days)) if wait.days is not None else timedelta(hours=float(wait.hours))
    days = (now.day - wait.since.day).days
    if wait.since.at is not None and now.at is not None:
        passed = now.at - wait.since.at
        ok = passed >= need
        hours = Decimal(int(passed.total_seconds())) / 3600
        when = (wait.since.at + need).strftime("%Y-%m-%d %H:%M")
        text = f"{hours.quantize(Decimal('0.1'))} hours have passed"
        verdict = "allowed" if ok else "not allowed"
        tail = "allowed now" if ok else f"not allowed yet; allowed from {when}"
    elif wait.since.at is not None or now.at is not None:
        # One of the two has a time of day: the other could be any time on its date. Decided only when every such
        # time gives the same answer.
        if (
            wait.since.at is not None
        ):  # now is a date: from its first moment up to (not including) the next day's
            low, high = (
                _midnight(now.day) - wait.since.at,
                _midnight(now.day + timedelta(days=1)) - wait.since.at,
            )
            ok, not_ok = low >= need, high <= need
            first = (wait.since.at + need).strftime("%Y-%m-%d %H:%M")
            text = f"{_plural(days, 'day')} on the calendar (the start has a time of day, now has none)"
        else:  # the start is a date: from its first moment up to (not including) the next day's
            low, high = (
                now.at - _midnight(wait.since.day + timedelta(days=1)),
                now.at - _midnight(wait.since.day),
            )
            ok, not_ok = low >= need, high < need
            first = (_midnight(wait.since.day) + need).strftime("%Y-%m-%d %H:%M")
            text = f"{_plural(days, 'day')} on the calendar (now has a time of day, the start has none)"
        if ok:
            verdict, tail = "allowed", "allowed now"
        elif not_ok:
            verdict, tail = "not allowed", f"not allowed yet; not before {first}"
        else:
            verdict, tail = "not decided", "not decided: the times of day decide; give both as date-times"
    else:
        text = f"{_plural(days, 'day')} on the calendar (dates without times)"
        if wait.days is not None:  # whole calendar days
            ok = Decimal(days) >= wait.days
            when = (
                wait.since.day + timedelta(days=int(wait.days.to_integral_value(rounding="ROUND_CEILING")))
            ).isoformat()
            verdict = "allowed" if ok else "not allowed"
            tail = "allowed now" if ok else f"not allowed yet; allowed from {when}"
        else:  # hours on dates only: the times decide unless the bound is clear either way
            low, high = Decimal(days - 1) * 24, Decimal(days + 1) * 24
            earliest = (wait.since.day + timedelta(hours=float(wait.hours))).isoformat()
            if wait.hours >= high:
                verdict, tail = "not allowed", f"not allowed yet; not before {earliest}"
            elif wait.hours <= low:
                verdict, tail = "allowed", "allowed now"
            else:
                verdict, tail = "not decided", "not decided: the times of day decide; give both as date-times"
    line = f"Wait: {amount} since {wait.since.shown}; now {now.shown}: {text} → {tail}."
    return [line], verdict


def run(
    rule_words: Any = None,
    count: Any = None,
    events: Any = None,
    own_calls: Any = None,
    new_acts: Any = None,
    wait: Any = None,
    now: Any = None,
    calls: Iterable[tuple[str, Any, Any]] = (),
    said: Callable[[str], bool] | None = None,
) -> tuple[str, str]:
    """(the answer for the model, a one-line summary for the log). ``calls``: (tool, arguments, tau2's answer) of the
    calls relayed to tau2 in this conversation. ``said(text)``: whether the text is copied from the conversation
    (None: not checked)."""
    try:
        words = str(rule_words or "").strip()
        if not words:
            raise InputError("give the rule's exact words (rule_words)")
        cond, wt = _count(count), _wait(wait)
        if cond is None and wt is None:
            raise InputError("give the rule as a count condition (count), a waiting period (wait), or both")
        evs, owns, acts = _events(events), _owns(own_calls), _acts(new_acts)
        windowed = cond is not None and (cond.window_days or cond.window_months)
        if (windowed or wt is not None) and now in (None, ""):
            raise InputError("give now: the current date or date-time as the conversation shows it")
        when_now = read_when(now, "now") if now not in (None, "") else None
    except InputError as exc:
        return f"Error: {exc}", f"input error: {exc}"

    lines: list[str] = []
    verdicts: list[str] = []
    summary: list[str] = []
    if cond is not None:
        cut = None
        window = ""
        if windowed:
            cut = (
                when_now.day - timedelta(days=cond.window_days)
                if cond.window_days
                else months_before(when_now.day, cond.window_months)
            )
            if when_now.at is not None:
                window = (
                    f", counting events after {datetime.combine(cut, when_now.at.time()):%Y-%m-%d %H:%M} up to "
                    f"now ({when_now.at:%Y-%m-%d %H:%M})"
                )
            else:
                window = f", counting events dated {(cut + timedelta(days=1)).isoformat()} to {when_now.day.isoformat()}"
        lines.append(
            f'Rule ("{words}"): one more act is allowed when the number of earlier events is {cond.op} '
            f"{cond.value}{window}."
        )
        counted, outside, undated, unsure = [], [], [], []
        for e in evs:
            if cut is None:
                counted.append(e.what + (f" ({e.when.shown})" if e.when else ""))
                continue
            if e.when is None:
                undated.append(e.what)
                continue
            place = _place(e.when, when_now, cut)
            if place == "after":
                outside.append(f"{e.what} ({e.when.shown}, after now)")
            elif place == "before":
                outside.append(f"{e.what} ({e.when.shown}, before the window)")
            elif place == "unsure":
                unsure.append(f"{e.what} ({e.when.shown})")
            else:
                counted.append(f"{e.what} ({e.when.shown})")
        mine = relayed_calls(calls)
        own_lines, own_total = [], 0
        for own in owns:
            accepted = sum(1 for tool, args, ok in mine if ok and _matches(own, tool, args))
            rejected = sum(1 for tool, args, ok in mine if not ok and _matches(own, tool, args))
            any_call = any(tool == own.tool for tool, _, _ in mine)
            where = (
                " with "
                + ", ".join(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in own.where.items())
                if own.where
                else ""
            )
            note = "" if any_call else " (no call of this tool so far in this conversation)"
            note += f"; {rejected} rejected, not counted" if rejected else ""
            own_lines.append(f"- accepted calls of {own.tool}{where} in this conversation: {accepted}{note}")
            own_total += accepted
        base = len(counted) + own_total
        spread = len(undated) + len(unsure)
        range_text = f"{base} to {base + spread}" if spread else f"{base}"
        lines.append(f"Earlier events: {range_text}.")
        if evs:
            lines.append(
                f"- given and counted: {len(counted)}" + (f" ({_listed(counted)})" if counted else "")
            )
        if outside:
            lines.append(f"- given, outside the window, not counted: {len(outside)} ({_listed(outside)})")
        if undated:
            lines.append(
                f"- given without a date, so the count is a range: {len(undated)} ({_listed(undated)})"
            )
        if unsure:
            lines.append(
                "- given on the window's first or last day, where the time of day decides (only one of the event "
                f"and now has one), so the count is a range: {len(unsure)} ({_listed(unsure)})"
            )
        lines += own_lines

        give = (
            "the missing dates and times of day"
            if undated and unsure
            else "the times of day"
            if unsure
            else "the missing dates"
        )

        def verdict(i: int) -> tuple[str, str]:
            low, high = base + i, base + spread + i
            a, b = _holds(cond.op, low, cond.value), _holds(cond.op, high, cond.value)
            n = f"{low}" if low == high else f"{low} to {high}"
            if a != b:
                return "not decided", f"{n} earlier → not decided: give {give}"
            check = f"{n} {cond.op} {cond.value} {'holds' if a else 'fails'}"
            return (
                "allowed" if a else "not allowed"
            ), f"{n} earlier → {check} → {'allowed' if a else 'not allowed'}"

        if acts:
            lines.append("New acts, in your order (each counts as an earlier event for the acts after it):")
            for i, act in enumerate(acts):
                v, text = verdict(i)
                verdicts.append(v)
                lines.append(f"{i + 1}. {act}: {text}.")
            lines.append(_tally(verdicts))
        else:
            v, text = verdict(0)
            verdicts.append(v)
            lines.append(f"One more act now: {text}.")
        if not spread and cond.op in ("<=", "<"):
            more = max(0, cond.value - base + (1 if cond.op == "<=" else 0))
            lines.append(f"From now, this rule allows {_plural(more, 'more act')} in all.")
        elif not spread and cond.op in (">=", ">") and not _holds(cond.op, base, cond.value):
            needed = cond.value - base + (1 if cond.op == ">" else 0)
            verb = "has" if needed == 1 else "have"
            lines.append(
                f"An act is allowed once {_plural(needed, 'more event')} of the counted kind {verb} happened."
            )
        summary.append(
            f"count {cond.op} {cond.value}"
            + (f" in {cond.window_days} days" if cond.window_days else "")
            + (f" in {cond.window_months} months" if cond.window_months else "")
            + f": {range_text} earlier ({len(counted)} given, {own_total} own calls, {len(undated)} undated"
            + (f", {len(unsure)} on a boundary day" if unsure else "")
            + "), "
            + f"{max(1, len(acts))} act(s): {verdicts.count('allowed')} allowed, "
            + f"{verdicts.count('not allowed')} not allowed, {verdicts.count('not decided')} not decided"
        )
    elif evs or owns or acts:
        lines.append("Events, own calls and new acts are not used without a count condition (count).")
    if wt is not None:
        if cond is None:
            lines.append(f'Rule ("{words}"): an act is allowed only once the waiting period has passed.')
        wait_lines, v = _wait_lines(wt, when_now)
        lines += wait_lines
        summary.append(f"wait: {v}")
        if cond is not None:  # one verdict per act: allowed only when the count and the wait both allow it
            finals = [_both(count_verdict, v) for count_verdict in verdicts]
            head = "Final, with the count and the wait together (an act is allowed only when both allow it): "
            lines.append(head + (_tally(finals) if acts else f"one more act now is {finals[0]}."))
            summary.append(
                f"final: {finals.count('allowed')} allowed, {finals.count('not allowed')} not allowed, "
                f"{finals.count('not decided')} not decided"
            )

    missing = []
    if said is not None:
        if not said(words):
            missing.append(f'the rule\'s words "{words}"')
        dates = [e.when.shown for e in evs if e.when is not None]
        dates += [wt.since.shown] if wt is not None else []
        dates += [when_now.shown] if when_now is not None else []
        missing += [f"date {d}" for d in dict.fromkeys(dates) if not said(d)]
    if missing:
        lines.append(
            "Not found as copied in the customer's messages, the tool results, the documents or your instructions: "
            + "; ".join(missing)
            + ". Check them against what was actually said or shown."
        )
    summary.append(f"{len(missing)} not found as copied")
    return "\n".join(lines), "; ".join(summary)
