"""Tests for the check_limit tool (cuga_tau3/limits.py, [adapter.check_limit]). Invented rules and records only."""

from __future__ import annotations

import asyncio
import json

import pytest
from cuga_tau3 import cuga_config
from cuga_tau3 import limits as L
from cuga_tau3.quotes import quoted_in

pytestmark = pytest.mark.sanity

RULE = "at most 2 fee refunds in any 90 days"


def answer_of(**kwargs):
    return L.run(**kwargs)[0]


def test_dates_are_read_in_fixed_formats_only():
    assert L.read_when("2025-03-01", "now").day.isoformat() == "2025-03-01"
    w = L.read_when("2025-03-01 14:05:00 EST", "now")
    assert w.at is not None and (w.at.hour, w.at.minute) == (14, 5)
    assert L.read_when("3/1/2025", "x").day.isoformat() == "2025-03-01"
    assert L.read_when("03/01/2025 09:30", "x").at.hour == 9
    for bad in ("March 1, 2025", "2025-02-30", "today", "", "The current time is 2025-03-01"):
        with pytest.raises(L.InputError):
            L.read_when(bad, "now")
    assert L.months_before(L.read_when("2025-03-31", "x").day, 1).isoformat() == "2025-02-28"
    assert L.months_before(L.read_when("2025-01-15", "x").day, 12).isoformat() == "2024-01-15"


def test_count_in_a_window_with_new_acts_in_order():
    answer, summary = L.run(
        rule_words=RULE,
        now="2025-03-01",
        count={"op": "<", "value": 2, "window_days": 90},
        events=[{"what": "refund R1", "date": "2025-01-20"}, {"what": "refund R2", "date": "2024-09-01"}],
        new_acts=["March fee", "April fee"],
    )
    assert "counting events dated 2024-12-02 to 2025-03-01" in answer  # 90 dates ending with now's
    assert "Earlier events: 1." in answer
    assert "outside the window, not counted: 1 (refund R2 (2024-09-01, before the window))" in answer
    assert "1. March fee: 1 earlier → 1 < 2 holds → allowed." in answer
    assert "2. April fee: 2 earlier → 2 < 2 fails → not allowed." in answer
    assert "Allowed: 1 of 2 (1); not allowed: 2." in answer
    assert "From now, this rule allows 1 more act in all." in answer
    assert summary.startswith(
        "count < 2 in 90 days: 1 earlier (1 given, 0 own calls, 0 undated), 2 act(s): 1 allowed"
    )


def test_a_condition_on_what_came_before_each_act():
    """'no more than 2 before it' as <= 2: the first three of four new acts hold, the fourth does not."""
    answer = answer_of(
        rule_words="only if no more than 2 claims were opened before",
        count={"op": "<=", "value": 2},
        new_acts=["claim A", "claim B", "claim C", "claim D"],
    )
    assert "3. claim C: 2 earlier → 2 <= 2 holds → allowed." in answer
    assert "4. claim D: 3 earlier → 3 <= 2 fails → not allowed." in answer
    assert "Allowed: 3 of 4 (1, 2, 3); not allowed: 4." in answer


def test_months_window_and_events_after_now():
    answer = answer_of(
        rule_words="two per year",
        now="2025-06-15",
        count={"op": "<", "value": 2, "window_months": 12},
        events=[
            {"what": "a", "date": "06/16/2024"},  # on the window's first day: counted
            {"what": "b", "date": "06/15/2024"},  # exactly 12 months before now: not counted
            {"what": "c", "date": "2025-07-01"},  # after now: not counted
        ],
    )
    assert "counting events dated 2024-06-16 to 2025-06-15" in answer
    assert "Earlier events: 1." in answer and "c (2025-07-01, after now)" in answer
    assert "One more act now: 1 earlier → 1 < 2 holds → allowed." in answer


def test_undated_events_make_a_range_and_the_unknown_path():
    answer, summary = L.run(
        rule_words=RULE,
        now="2025-03-01",
        count={"op": "<", "value": 2, "window_days": 90},
        events=[{"what": "refund R1", "date": "2025-02-01"}, {"what": "refund R3"}],
        new_acts=["one"],
    )
    assert "Earlier events: 1 to 2." in answer
    assert "without a date, so the count is a range: 1 (refund R3)" in answer
    assert "1. one: 1 to 2 earlier → not decided: give the missing dates." in answer
    assert "From now" not in answer  # no exact allowance while the count is a range
    assert "1 not decided" in summary
    # without a window every given event counts, dated or not
    answer = answer_of(rule_words=RULE, count={"op": "<", "value": 2}, events=["x", {"what": "y"}])
    assert "Earlier events: 2." in answer and "2 < 2 fails → not allowed" in answer


def test_own_accepted_calls_are_counted_by_code():
    calls = [
        (
            "call_discoverable_agent_tool",
            {"agent_tool_name": "refund_fee", "arguments": '{"account_id": "A1"}'},
            "Refund done.",
        ),
        (
            "call_discoverable_agent_tool",
            {"agent_tool_name": "refund_fee", "arguments": {"account_id": "A1"}},
            "Refund done.",
        ),
        (
            "call_discoverable_agent_tool",
            {"agent_tool_name": "refund_fee", "arguments": '{"account_id": "A2"}'},
            "Refund done.",
        ),
        (
            "call_discoverable_agent_tool",
            {"agent_tool_name": "refund_fee", "arguments": '{"account_id": "A1"}'},
            "Error: limit",
        ),
        ("log_note", {"text": "x"}, "ok"),
    ]
    answer, summary = L.run(
        rule_words=RULE,
        count={"op": "<", "value": 3},
        own_calls=[
            {"tool": "refund_fee", "where": {"account_id": "A1"}},
            {"tool": "log_note"},
            {"tool": "never_called"},
        ],
        calls=calls,
    )
    assert (
        '- accepted calls of refund_fee with account_id = "A1" in this conversation: 2; 1 rejected, not counted'
        in answer
    )
    assert "- accepted calls of log_note in this conversation: 1" in answer
    assert "never_called in this conversation: 0 (no call of this tool so far in this conversation)" in answer
    assert "Earlier events: 3." in answer and "3 < 3 fails → not allowed" in answer
    assert "3 own calls" in summary


def test_where_values_match_numbers_and_text_loosely_but_exactly():
    calls = [
        ("transfer_money", {"amount": 50, "to": "Savings"}, "done"),
        ("transfer_money", {"amount": "50.00"}, "done"),
    ]
    rel = L.relayed_calls(calls)
    assert rel[0] == ("transfer_money", {"amount": 50, "to": "Savings"}, True)
    answer = answer_of(
        rule_words="x",
        count={"op": "<=", "value": 5},
        own_calls=[{"tool": "transfer_money", "where": {"amount": "50"}}],
        calls=calls,
    )
    assert "transfer_money with amount = \"50\" in this conversation: 2" in answer
    answer = answer_of(
        rule_words="x",
        count={"op": "<=", "value": 5},
        own_calls=[{"tool": "transfer_money", "where": {"to": "savings"}}],
        calls=calls,
    )
    assert "in this conversation: 1" in answer


def test_thresholds_say_how_many_more_events_are_needed():
    answer = answer_of(
        rule_words="a free class only after the member has attended 4 classes",
        count={"op": ">=", "value": 4},
        events=["first class", "second class", "third class"],
        new_acts=["free class"],
    )
    assert "1. free class: 3 earlier → 3 >= 4 fails → not allowed." in answer
    assert "An act is allowed once 1 more event of the counted kind has happened." in answer


def test_waits_on_dates_and_on_date_times():
    rule = "a new card can be ordered only 48 hours after the old one is closed"
    same_day = answer_of(
        rule_words=rule, wait={"since": "2025-03-01", "hours": 48}, now="2025-03-01 10:00:00"
    )
    assert (
        "0 days on the calendar (now has a time of day, the start has none) → not allowed yet; not before "
        "2025-03-03 00:00." in same_day
    )
    two_days = answer_of(rule_words=rule, wait={"since": "2025-03-01", "hours": 48}, now="2025-03-03")
    assert "not decided: the times of day decide" in two_days
    three_days = answer_of(rule_words=rule, wait={"since": "2025-03-01", "hours": 48}, now="2025-03-04")
    assert "allowed now" in three_days
    exact = answer_of(
        rule_words=rule, wait={"since": "2025-03-01 09:00", "hours": 48}, now="2025-03-03 08:30"
    )
    assert "47.5 hours have passed → not allowed yet; allowed from 2025-03-03 09:00." in exact
    days = answer_of(
        rule_words="30 days after opening", wait={"since": "01/15/2025", "days": 30}, now="2025-02-13"
    )
    assert "29 days on the calendar" in days and "allowed from 2025-02-14" in days
    days = answer_of(
        rule_words="30 days after opening", wait={"since": "01/15/2025", "days": 30}, now="2025-02-14"
    )
    assert "allowed now" in days


def test_a_wait_with_a_time_on_one_side_only_is_decided_only_when_every_time_agrees():
    rule = "a guest pass only one day after the last one"
    # the start has a time and now is a date: now could be any time on 03-02, before or after 20:00
    unsure = answer_of(rule_words=rule, wait={"since": "2025-03-01 20:00", "days": 1}, now="2025-03-02")
    assert "(the start has a time of day, now has none) → not decided: the times of day decide" in unsure
    # the same start with now as a date-time is exact
    exact = answer_of(rule_words=rule, wait={"since": "2025-03-01 20:00", "days": 1}, now="2025-03-02 01:00")
    assert "5.0 hours have passed → not allowed yet; allowed from 2025-03-02 20:00." in exact
    # every time on 03-04 is more than one day after the start
    later = answer_of(rule_words=rule, wait={"since": "2025-03-01 20:00", "days": 1}, now="2025-03-04")
    assert "→ allowed now." in later
    # every time on 03-01 is less than one day after the start
    early = answer_of(rule_words=rule, wait={"since": "2025-03-01 20:00", "days": 1}, now="2025-03-01")
    assert "→ not allowed yet; not before 2025-03-02 20:00." in early


def test_a_window_with_times_is_exact_and_one_with_dates_is_n_dates():
    rule = "at most 1 booking change in any 7 days"
    # both sides have times: an event later on now's day is after now, not an earlier event
    answer = answer_of(
        rule_words=rule,
        now="2025-03-08 09:00",
        count={"op": "<", "value": 1, "window_days": 7},
        events=[
            {"what": "later today", "date": "2025-03-08 18:00"},
            {"what": "a week ago, just inside", "date": "2025-03-01 09:30"},
            {"what": "a week ago, just outside", "date": "2025-03-01 09:00"},
        ],
    )
    assert "counting events after 2025-03-01 09:00 up to now (2025-03-08 09:00)" in answer
    assert "later today (2025-03-08 18:00, after now)" in answer
    assert "a week ago, just outside (2025-03-01 09:00, before the window)" in answer
    assert "Earlier events: 1." in answer
    # dates only: a 7-day window is the 7 dates ending with now's date
    answer = answer_of(
        rule_words=rule,
        now="2025-03-08",
        count={"op": "<", "value": 9, "window_days": 7},
        events=[{"what": d, "date": d} for d in ("2025-03-01", "2025-03-02", "2025-03-08", "2025-03-09")],
    )
    assert "counting events dated 2025-03-02 to 2025-03-08" in answer
    assert "given and counted: 2 (2025-03-02 (2025-03-02); 2025-03-08 (2025-03-08))" in answer


def test_an_event_on_a_boundary_day_with_a_time_on_one_side_only_makes_a_range():
    answer, summary = L.run(
        rule_words="at most 1 booking change in any 7 days",
        now="2025-03-08",  # a date: the event's time cannot be compared with it
        count={"op": "<", "value": 1, "window_days": 7},
        events=[
            {"what": "change", "date": "2025-03-08 18:00"},
            {"what": "old change", "date": "2025-03-05 10:00"},
        ],
    )
    assert "Earlier events: 1 to 2." in answer
    assert (
        "first or last day, where the time of day decides" in answer and "change (2025-03-08 18:00)" in answer
    )
    assert "→ not allowed" in answer  # 1 or 2 earlier: < 1 fails either way
    answer = answer_of(
        rule_words="at most 1 booking change in any 7 days",
        now="2025-03-08",
        count={"op": "<", "value": 1, "window_days": 7},
        events=[{"what": "change", "date": "2025-03-08 18:00"}],
    )
    assert "0 to 1 earlier → not decided: give the times of day." in answer


def test_count_and_wait_together_and_unused_inputs_are_named():
    answer, summary = L.run(
        rule_words=RULE,
        now="2025-03-01",
        count={"op": "<", "value": 2},
        wait={"since": "2025-02-20", "days": 7},
    )
    assert "One more act now: 0 earlier" in answer and "Wait: 7 days since 2025-02-20" in answer
    assert "wait: allowed" in summary
    assert answer.endswith("(an act is allowed only when both allow it): one more act now is allowed.")
    assert "final: 1 allowed" in summary


def test_one_final_verdict_allows_an_act_only_when_count_and_wait_both_allow_it():
    answer, summary = L.run(
        rule_words="at most 2 guest passes, and only 7 days after joining",
        now="2025-03-01",
        count={"op": "<", "value": 2},
        wait={"since": "2025-02-27", "days": 7},
        new_acts=["pass 1", "pass 2", "pass 3"],
    )
    assert "Allowed: 2 of 3 (1, 2); not allowed: 3." in answer  # the count alone
    assert "→ not allowed yet; allowed from 2025-03-06." in answer  # the wait alone
    assert answer.endswith(
        "Final, with the count and the wait together (an act is allowed only when both allow it): "
        "Allowed: 0 of 3; not allowed: 1, 2, 3."
    )
    assert "final: 0 allowed, 3 not allowed, 0 not decided" in summary
    # a wait that is not decided keeps an act the count allows not decided
    answer = answer_of(
        rule_words="at most 2 guest passes, and only 1 day after joining",
        now="2025-03-02",
        count={"op": "<", "value": 2},
        wait={"since": "2025-03-01 20:00", "days": 1},
    )
    assert answer.endswith("one more act now is not decided.")
    answer = answer_of(
        rule_words="x", wait={"since": "2025-02-20", "days": 7}, now="2025-03-01", events=["e"]
    )
    assert "not used without a count condition" in answer


def test_words_and_dates_are_checked_as_copied():
    source = "RESULT OF get_records: refund on 2025-01-20\nCUSTOMER: I want two refunds.\nRefunds: at most 2 fee refunds in any 90 days."
    answer = answer_of(
        rule_words="at most two refunds per quarter",  # not copied
        now="2025-03-01",  # not shown anywhere
        count={"op": "<", "value": 2, "window_days": 90},
        events=[{"what": "r", "date": "2025-01-20"}],
        said=lambda text: quoted_in(text, source),
    )
    tail = answer.split("Not found as copied")[1]
    assert 'the rule\'s words "at most two refunds per quarter"' in tail and "date 2025-03-01" in tail
    assert "2025-01-20" not in tail
    clean = answer_of(
        rule_words=RULE, count={"op": "<", "value": 2}, said=lambda text: quoted_in(text, source)
    )
    assert "Not found" not in clean


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"count": {"op": "<", "value": 2}}, "rule's exact words"),
        ({"rule_words": "x"}, "count condition (count), a waiting period (wait), or both"),
        ({"rule_words": "x", "count": {"op": "at most", "value": 2}}, "op must be one of"),
        ({"rule_words": "x", "count": {"op": "<", "value": 2.5}}, "whole number"),
        ({"rule_words": "x", "count": {"op": "<", "value": -1}}, "whole number"),
        ({"rule_words": "x", "count": {"op": "<"}}, "give the value"),
        (
            {
                "rule_words": "x",
                "count": {"op": "<", "value": 2, "window_days": 9, "window_months": 1},
                "now": "2025-01-01",
            },
            "not both",
        ),
        ({"rule_words": "x", "count": {"op": "<", "value": 2, "window_days": 9}}, "give now"),
        ({"rule_words": "x", "wait": {"since": "2025-01-01"}, "now": "2025-01-02"}, "one of them"),
        (
            {"rule_words": "x", "wait": {"since": "2025-01-01", "days": 2, "hours": 3}, "now": "2025-01-02"},
            "one of them",
        ),
        ({"rule_words": "x", "wait": {"since": "soon", "days": 2}, "now": "2025-01-02"}, "is not a date"),
        (
            {
                "rule_words": "x",
                "count": {"op": "<", "value": 2},
                "events": [{"what": "e", "date": "last week"}],
            },
            "event 1 (e): date",
        ),
        (
            {"rule_words": "x", "count": {"op": "<", "value": 2}, "own_calls": [{"where": {"a": 1}}]},
            "give the tool's name",
        ),
        ({"rule_words": "x", "count": "not json"}, "count must be an object"),
    ],
)
def test_input_errors_go_back_to_the_model(kwargs, message):
    answer, summary = L.run(**kwargs)
    assert answer.startswith("Error: ") and message in answer
    assert summary.startswith("input error: ")


def test_arguments_sent_as_json_text():
    answer = answer_of(
        rule_words="x",
        count='{"op": "<=", "value": "2"}',
        events='[{"what": "e1"}]',
        own_calls='{"tool": "t"}',
        new_acts='["one", "two", "three"]',
    )
    assert "Earlier events: 1." in answer and "Allowed: 2 of 3 (1, 2); not allowed: 3." in answer


def test_schema_and_the_description_example():
    function = L.LIMIT_TOOL_SCHEMA["function"]
    assert function["name"] == "check_limit" and function["parameters"]["required"] == ["rule_words"]
    assert function["parameters"]["properties"]["count"]["properties"]["op"]["enum"] == list(L.OPERATORS)
    # the description's example gives the answer the description states
    answer = answer_of(
        rule_words="at most 2 fee refunds in any 90 days",
        now="2025-03-01",
        count={"op": "<", "value": 2, "window_days": 90},
        events=[{"what": "refund", "date": "2025-01-20"}, {"what": "refund", "date": "2024-09-01"}],
        own_calls=[{"tool": "refund_fee", "where": {"account_id": "A1"}}],
        new_acts=["refund of the March fee", "refund of the April fee"],
    )
    assert "Earlier events: 1." in answer
    assert "1. refund of the March fee: 1 earlier → 1 < 2 holds → allowed." in answer
    assert "2. refund of the April fee: 2 earlier → 2 < 2 fails → not allowed." in answer
    assert "(1 < 2)" in L.LIMIT_TOOL_DESCRIPTION and "(2 < 2 fails)" in L.LIMIT_TOOL_DESCRIPTION


def test_config_file_turns_the_tool_on(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[adapter.check_limit]\n")
    assert cuga_config.load(path).adapter == {"check_limit": {}}


def test_config_refuses_options_for_the_tool(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[adapter.check_limit]\nmax_calls = 3\n")
    with pytest.raises(cuga_config.CugaConfigError):
        cuga_config.load(path)


def test_worker_tool_counts_this_conversations_calls_and_checks_words():
    pytest.importorskip("langchain_core")
    from types import SimpleNamespace

    from cuga_tau3 import worker as W

    transcript = W.Transcript()
    transcript.user("Please refund both fees.")
    transcript.agent("The rule is at most two refunds.")  # the agent's own words are not evidence
    transcript.result(
        "KB_search_bm25", "1. Refunds\n   ID: doc_refunds_001\nat most 2 fee refunds in any 90 days\n"
    )
    transcript.result("get_current_time", "The current time is 2025-03-01 10:00:00 EST.")
    session = SimpleNamespace(
        transcript=transcript, policy="Follow the bank's policy.", limit_calls=0, relayed=[]
    )
    asyncio.run(
        W.Session._transform(
            SimpleNamespace(transcript=W.Transcript(), relayed=session.relayed, optional_text=None),
            "call_discoverable_agent_tool",
            {"agent_tool_name": "refund_fee", "arguments": json.dumps({"account_id": "A1"})},
            "Refund done.",
        )
    )
    assert session.relayed == [
        (
            "call_discoverable_agent_tool",
            {"agent_tool_name": "refund_fee", "arguments": '{"account_id": "A1"}'},
            "Refund done.",
        )
    ]

    async def call(**kwargs):
        return await W.Session._check_limit(session, **kwargs)

    answer = asyncio.run(
        call(
            rule_words="at most 2 fee refunds in any 90 days",
            now="2025-03-01 10:00:00 EST",
            count={"op": "<", "value": 2, "window_days": 90},
            own_calls=[{"tool": "refund_fee", "where": {"account_id": "A1"}}],
            new_acts=["second fee", "third fee"],
        )
    )
    assert "accepted calls of refund_fee" in answer and "in this conversation: 1" in answer
    assert "1. second fee: 1 earlier → 1 < 2 holds → allowed." in answer
    assert "Not found" not in answer  # the rule is in a retrieved document, now in the clock's answer
    answer = asyncio.run(call(rule_words="at most two refunds", count={"op": "<", "value": 2}))
    assert 'the rule\'s words "at most two refunds"' in answer  # only in the agent's own reply
    assert session.limit_calls == 2
    session.limit_calls = L.MAX_CALLS
    assert asyncio.run(call(rule_words="x", count={"op": "<", "value": 2})).startswith(
        "Error: check_limit allows"
    )


def test_worker_offers_the_tool_only_with_the_flag():
    pytest.importorskip("langchain_core")
    from cuga_tau3 import worker as W
    from langchain_core.utils.function_calling import convert_to_openai_tool

    async def run_tool(**kwargs):
        return L.run(**kwargs)[0]

    tool = W.make_local_tool(L.LIMIT_TOOL_SCHEMA, run_tool)
    function = convert_to_openai_tool(tool)["function"]
    assert function["name"] == "check_limit" and function["description"] == L.LIMIT_TOOL_DESCRIPTION
    answer = asyncio.run(
        tool.ainvoke({"rule_words": "x", "count": {"op": "<", "value": 1}, "new_acts": ["a", "b"]})
    )
    assert "Allowed: 1 of 2 (1); not allowed: 2." in answer
