"""The calculator tool (helpers/calc_tool.py): an expression language with dates at the task's clock, and the inputs it
refuses. It runs no code."""

import time

import pytest

from benchmarks.helpers import calc_tool
from benchmarks.helpers.calc_tool import calc

pytestmark = pytest.mark.regression

REFUSED = "error: calc cannot run this:"


def test_it_returns_the_result_as_json_and_what_the_code_prints():
    assert calc("result = (2030 - 2000) * 3 + 7 // 2") == "93"
    assert calc("print('a')\nresult = [1, 2]") == "a\n[1, 2]"
    assert calc("result = 'é'") == '"\\u00e9"'
    assert calc("x = 1") == "(no output)"
    assert calc("print('before')\nresult = 1 / 0") == "before\nerror: ZeroDivisionError: division by zero"
    assert calc("result = missing") == "error: NameError: name 'missing' is not defined"


def test_day_counts_and_dates_at_the_world_clock():
    now = "2031-05-04T10:00:00Z"
    code = "from datetime import date, datetime\nresult = [str(date.today()), str(datetime.now())]"
    assert calc(code, now) == '["2031-05-04", "2031-05-04 10:00:00"]'
    assert calc(
        "import datetime\nresult = datetime.datetime.now(datetime.timezone.utc).isoformat()", now
    ) == ('"2031-05-04T10:00:00+00:00"')
    code = (
        "from datetime import date, datetime, timedelta\n"
        "due = datetime.strptime('2031-04-20', '%Y-%m-%d').date()\n"
        "result = {'days': (date.today() - due).days, 'next': (due + timedelta(days=30)).isoformat(),\n"
        "          'weekday': due.strftime('%A'), 'iso': date.fromisoformat('2031-01-02').weekday()}"
    )
    assert calc(code, now) == '{"days": 14, "next": "2031-05-20", "weekday": "Sunday", "iso": 3}'


def test_sums_counts_and_filters_over_records():
    code = (
        "rows = [{'name': 'a', 'amount': 120.5, 'ok': True}, {'name': 'b', 'amount': 80, 'ok': False},\n"
        "        {'name': 'c', 'amount': 99.5, 'ok': True}]\n"
        "total = 0\n"
        "for r in rows:\n"
        "    if not r['ok']:\n"
        "        continue\n"
        "    total += r['amount']\n"
        "names = [r['name'] for r in rows if r['amount'] > 90]\n"
        "by = {}\n"
        "for r in rows:\n"
        "    by.setdefault(r['ok'], []).append(r['name'])\n"
        "print(f'{total:.2f}', len(names), sorted(names, reverse=True))\n"
        "result = {'sum': round(sum(r['amount'] for r in rows), 2), 'by': by[True]}"
    )
    assert calc(code) == '220.00 2 [\'c\', \'a\']\n{"sum": 300.0, "by": ["a", "c"]}'
    code = "from collections import Counter\nresult = Counter(['x', 'y', 'x']).most_common(1)"
    assert calc(code) == '[["x", 2]]'
    assert (
        calc("from decimal import Decimal\nresult = str(Decimal('2.675').quantize(Decimal('0.01')))")
        == '"2.68"'
    )


@pytest.mark.parametrize(
    "code, reason",
    [
        ("result = ().__class__.__bases__", "two underscores"),
        ("import os", "import os"),
        ("import subprocess\nsubprocess.run(['id'])", "import subprocess"),
        ("from collections import abc", "collections.abc"),
        ("import collections\nresult = collections._sys", "the attribute ._sys"),
        ("import datetime\nresult = datetime.sys", "datetime.sys"),
        ("result = 'x'.upper.mro", "the attribute .mro"),
        ("f = lambda: 1", "lambda"),
        ("def f():\n    return 1", "def"),
        ("class A:\n    pass", "class"),
        ("result = open('x')", "name 'open' is not defined"),
        ("result = getattr(1, 'real')", "name 'getattr' is not defined"),
        ("result = '{0.real}'.format(1)", "attribute or index fields"),
        ("result = 9 ** 9 ** 9", "an exponent above"),
        ("result = 2 ** 100000", "an exponent above"),
        ("result = 10 ** 5000", "larger than 4096 bits"),
        ("result = sum(x for x in range(10 ** 12))", "a range of more than"),
        ("result = [0] * 10 ** 9", "longer than"),
        ("result = 'ab' * 10 ** 9", "longer than"),
        ("result = f'{1:>99999999}'", "a format width above"),
        ("s = 'a' * 1000\nresult = s.replace('a', s * 1000)", "longer than"),
    ],
)
def test_escape_and_blowup_inputs_are_refused_with_a_short_message(code, reason):
    out = calc(code)
    assert out.startswith("error:") and reason in out, out


def test_a_loop_without_end_stops_at_the_step_limit(monkeypatch):
    monkeypatch.setattr(calc_tool, "MAX_STEPS", 50_000)
    started = time.monotonic()
    assert calc("while True:\n    pass") == "error: calc stopped after 50000 steps"
    assert time.monotonic() - started < 5


def test_the_codes_own_except_does_not_catch_a_refusal():
    code = "try:\n    import os\nexcept Exception:\n    result = 'caught'"
    assert calc(code).startswith(REFUSED)
    assert calc("try:\n    x = int('a')\nexcept ValueError as e:\n    result = 'bad'") == '"bad"'
