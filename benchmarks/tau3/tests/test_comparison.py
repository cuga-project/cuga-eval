"""[adapter.compare_options]: the exact comparison of options against requirements and a goal
(cuga_tau3/comparison.py), its tool schema, the configuration file, and the worker's tool. All examples are
invented."""

import asyncio
import json

import pytest
from cuga_tau3 import comparison as K
from cuga_tau3 import cuga_config
from cuga_tau3.quotes import quoted_in

pytestmark = pytest.mark.sanity

PLANS = [
    {"name": "Plan A", "values": {"monthly_fee": 0, "min_deposit": "$1,000", "rate": "1.5%"}},
    {"name": "Plan B", "values": {"monthly_fee": "$5", "min_deposit": 100, "rate": "2.1%"}},
    {"name": "Plan C", "values": {"monthly_fee": 0, "min_deposit": "$250", "rate": "1.9%"}},
    {"name": "Plan D", "values": {"monthly_fee": 0, "rate": "2.4%"}},
]


def run(options=PLANS, requirements=None, goal=None, said=None):
    return K.run(options, requirements, goal, said=said)


def test_values_are_read_exactly():
    assert K.read_value("$1,250.50").data == K.read_value(1250.5).data
    assert K.read_value("4.5%").data == K.read_value(0.045).data  # x% is x/100, as calculate reads it
    assert K.read_value("-$20").data == K.read_value(-20).data
    assert K.read_value("$-20").data == K.read_value("-20").data
    assert K.read_value(".5").data == K.read_value(0.5).data
    assert K.read_value(0.1).data == K.read_value("0.1").data  # no float error
    assert K.read_value("2025-03-01").kind == "date"
    assert K.read_value("03/15/2025").data == K.read_value("2025-03-15").data
    assert K.read_value("2025-02-30").kind == "text"  # no such day
    assert (
        K.read_value("Yes").data is True
        and K.read_value("no").data is False
        and K.read_value(True).data is True
    )
    assert K.read_value("Gold Tier").kind == "text" and K.read_value("Gold  tier").data == "gold tier"
    assert K.read_value("12 months").kind == "text"  # not a plain number: no guessing
    assert K.read_value("1,50").kind == "text"  # a comma that is not a thousands separator
    assert K.read_value("1 500").kind == "text"  # digits are never joined across a space
    assert K.read_value("$ 1,500").data == K.read_value(1500).data
    assert K.read_value("1500 %").data == K.read_value(15).data
    for bad in ([1, 2], {"a": 1}, float("nan")):
        with pytest.raises(K.InputError):
            K.read_value(bad)


def test_compare_numbers_dates_text_and_lists():
    v = K.read_value
    assert K.compare(">=", v("$1,500"), v(1500)) is True
    assert K.compare(">", v(1500), v("1500.00")) is False
    assert K.compare("<", v("2025-01-31"), v("02/01/2025")) is True
    assert K.compare("==", v("Gold"), v("gold")) is True
    assert K.compare("!=", v(True), v("no")) is True
    assert K.compare("in", v("Silver"), [v("gold"), v("silver")]) is True
    assert K.compare("not in", v(3), [v(1), v(2)]) is True
    assert "cannot be ordered" in K.compare(">=", v("Gold"), v("Silver"))
    assert "cannot be ordered" in K.compare("<=", v(5), v("2025-01-01"))
    assert "not the same kind" in K.compare("==", v(5), v("five"))


def test_a_rate_from_calculate_compares_with_a_rate_written_with_percent():
    """calculate answers 4.25% as 0.0425; compare_options reads '4.5%' as 0.045, so the two compare as rates."""
    from cuga_tau3 import calculator

    answer = calculator.evaluate_many("4.25%")
    assert answer == "= 0.0425"
    worked_out = answer.removeprefix("= ")  # the result the agent passes on unchanged
    assert K.compare("<", K.read_value(worked_out), K.read_value("4.5%")) is True
    answer, _ = run(
        options=[
            {"name": "Plan E", "values": {"rate": worked_out}},
            {"name": "Plan F", "values": {"rate": "4.5%"}},
        ],
        goal=[{"field": "rate", "prefer": "higher"}],
    )
    assert "Best by the goal: Plan F (rate 4.5%); next: Plan E (rate 0.0425)." in answer


def test_in_and_not_in_with_values_of_another_kind_are_not_decided():
    v = K.read_value
    # a number against a list of words: no item can match, so neither answer is known (as for ==)
    for op in ("in", "not in"):
        assert "not the same kind" in K.compare(op, v(1), [v("gold"), v("silver")])
    assert K.compare("in", v("gold"), [v("gold"), v(1)]) is True  # a match decides
    assert K.compare("not in", v("bronze"), [v("gold"), v("silver")]) is True  # same kind, no match
    answer, _ = run(
        options=[{"name": "Plan G", "values": {"tier": 1}}, {"name": "Plan H", "values": {"tier": "silver"}}],
        requirements=[{"field": "tier", "op": "not in", "value": ["gold"]}],
    )
    assert "Plan G" in answer.split("Not decided")[1] and "Meet every requirement (1): Plan H" in answer


def test_meets_every_requirement_and_best_by_the_goal():
    answer, summary = run(
        requirements=[
            {"field": "monthly_fee", "op": "<=", "value": 0, "words": "no monthly fee"},
            {"field": "Min Deposit", "op": "<=", "value": "$500"},
        ],
        goal=[{"field": "rate", "prefer": "higher"}],
    )
    lines = answer.splitlines()
    assert lines[0] == "4 option(s), 2 requirement(s), goal: rate higher."
    assert 'monthly_fee <= 0 ("no monthly fee")' in lines[1]
    assert "Meet every requirement (1): Plan C." in answer
    assert "Best by the goal: Plan C (rate 1.9%)." in answer
    assert "- Plan A: Min Deposit $1,000 fails Min Deposit <= $500." in answer
    assert "- Plan B: monthly_fee $5 fails monthly_fee <= 0." in answer
    # Plan D has no deposit value: not decided, never a pass or a fail
    assert "Not decided (1)" in answer and "- Plan D: no value for Min Deposit." in answer
    assert (
        summary
        == "4 options, 2 requirements, 1 goal fields: 1 meet all, 2 ruled out, 1 not decided; 0 words not found"
    )


def test_ranking_orders_ties_and_unranked():
    options = [
        {"name": "X", "values": {"fee": 0, "bonus": 200}},
        {"name": "Y", "values": {"fee": 0, "bonus": 300}},
        {"name": "Z", "values": {"fee": 10, "bonus": 300}},
        {"name": "W", "values": {"fee": 0, "bonus": 300}},
        {"name": "V", "values": {"fee": 0}},
    ]
    answer, _ = run(options, goal=[{"field": "bonus", "prefer": "max"}, {"field": "fee", "prefer": "lower"}])
    assert "No requirements given; options (5): X, Y, Z, W, V." in answer
    assert (
        "Best by the goal: Y and W tie (bonus 300, fee 0); next: Z (bonus 300, fee 10); next: X (bonus 200, fee 0)."
        in answer
    )
    assert "Not ranked: V (no value for bonus)." in answer
    lower, _ = run(options[:3], goal=[{"field": "bonus", "prefer": "lower"}])
    assert "Best by the goal: X (bonus 200); next: Y and Z tie (bonus 300)." in lower


def test_no_option_meets_and_no_goal():
    answer, _ = run(requirements=[{"field": "rate", "op": ">=", "value": "3%"}])
    assert "Meet every requirement (0): none." in answer
    assert "Ruled out (4):" in answer and "Best by the goal" not in answer
    answer, _ = run(requirements=[{"field": "rate", "op": ">=", "value": "2%"}])
    assert "Meet every requirement (2): Plan B, Plan D." in answer
    assert "No goal given: these are not ranked." in answer


def test_words_are_checked_as_copied():
    conversation = "CUSTOMER: I want no monthly fee and the best rate you have."

    def said(words):
        return quoted_in(words, conversation)

    answer, summary = run(
        requirements=[
            {"field": "monthly_fee", "op": "<=", "value": 0, "words": "no monthly fee"},
            {"field": "min_deposit", "op": "<=", "value": 500, "words": "at most $500 to start"},
        ],
        goal=[{"field": "rate", "prefer": "higher", "words": "the best rate"}],
        said=said,
    )
    assert '"at most $500 to start" (requirement min_deposit)' in answer
    assert "the best rate\" (goal" not in answer
    assert summary.endswith("1 words not found")
    unchecked, _ = run(requirements=[{"field": "rate", "op": ">", "value": 0, "words": "anything"}])
    assert "Words not found" not in unchecked  # no conversation given: nothing is checked


def test_arguments_sent_as_text_or_in_other_shapes():
    answer, _ = run(
        json.dumps(
            [
                {"name": "A", "fee": "$0", "rate": 2},
                {"name": "B", "values": json.dumps({"fee": 5, "rate": 3})},
            ]
        ),
        json.dumps({"field": "fee", "op": "=", "value": 0}),
        json.dumps([{"field": "rate", "prefer": "higher"}]),
    )
    assert "fee == 0" in answer and "Meet every requirement (1): A." in answer
    listed, _ = run(requirements=[{"field": "monthly_fee", "op": "in", "value": "[0, 5]"}])
    assert "Meet every requirement (4)" in listed
    one, _ = run(requirements=[{"field": "monthly_fee", "op": "not in", "value": 0}])
    assert "Meet every requirement (1): Plan B." in one
    blank, _ = run(
        [{"name": "A", "values": {"fee": "", "rate": None}}], [{"field": "fee", "op": "<=", "value": 0}]
    )
    assert "- A: no value for fee." in blank


@pytest.mark.parametrize(
    "options, requirements, goal, message",
    [
        (None, [{"field": "a", "op": ">", "value": 1}], None, "give the options to compare"),
        (PLANS, None, None, "give at least one requirement or a goal"),
        (PLANS, [{"field": "rate", "op": "about", "value": 1}], None, "the operator must be one of"),
        (PLANS, [{"field": "rate", "op": ">"}], None, "has no value"),
        (PLANS, [{"op": ">", "value": 1}], None, "has no field"),
        (PLANS, None, [{"field": "rate", "prefer": "best"}], "prefer must be higher or lower"),
        ([{"values": {"a": 1}}], None, [{"field": "a", "prefer": "higher"}], "option 1 has no name"),
        (
            [{"name": "A", "values": {"a": 1}}, {"name": "a", "values": {"a": 2}}],
            None,
            [{"field": "a", "prefer": "higher"}],
            "given twice",
        ),
        (
            [{"name": "A", "values": {"Fee": 1, "fee": 2}}],
            None,
            [{"field": "fee", "prefer": "lower"}],
            "gives the field 'fee' twice",
        ),
        (
            [{"name": "A", "values": {"perks": ["a", "b"]}}],
            None,
            [{"field": "a", "prefer": "higher"}],
            "is not one value",
        ),
        ("not json", None, [{"field": "a", "prefer": "higher"}], "options must be a list of objects"),
        (
            [{"name": f"O{i}", "values": {"a": i}} for i in range(K.MAX_OPTIONS + 1)],
            None,
            [{"field": "a", "prefer": "higher"}],
            "at most",
        ),
    ],
)
def test_input_errors_go_back_to_the_model(options, requirements, goal, message):
    answer, summary = K.run(options, requirements, goal)
    assert answer.startswith("Error: ") and message in answer
    assert summary.startswith("input error: ")


def test_goal_fields_that_are_not_numbers_are_not_ranked():
    options = [{"name": "A", "values": {"tier": "gold"}}, {"name": "B", "values": {"tier": "silver"}}]
    answer, _ = run(options, goal=[{"field": "tier", "prefer": "higher"}])
    assert "Best by the goal" not in answer
    assert (
        "Not ranked: A (tier 'gold' is not a number or a date); B (tier 'silver' is not a number or a date)."
        in answer
    )
    mixed = [{"name": "A", "values": {"due": "2025-01-01"}}, {"name": "B", "values": {"due": 5}}]
    answer, _ = run(mixed, goal=[{"field": "due", "prefer": "lower"}])
    assert "the goal fields mix numbers and dates" in answer


def test_schema_and_description():
    function = K.COMPARE_TOOL_SCHEMA["function"]
    assert function["name"] == K.COMPARE_TOOL == "compare_options"
    params = function["parameters"]
    assert params["required"] == ["options"]
    assert params["properties"]["requirements"]["items"]["properties"]["op"]["enum"] == list(K.OPERATORS)
    assert params["properties"]["goal"]["items"]["properties"]["prefer"]["enum"] == ["higher", "lower"]
    text = function["description"]
    for phrase in (
        "before you recommend one or act on one",
        "not only the ones you expect to fit",
        "exact words",
        "it reads and changes no data",
        "calculate first",
    ):
        assert phrase in text
    # the description's example is valid input and gives the answer its words promise
    example = json.loads(
        "{"
        + text.split("Example: ")[1]
        .replace("options [", '"options": [', 1)
        .replace("requirements [", '"requirements": [', 1)
        .replace("goal [", '"goal": [', 1)
        .rstrip(".")
        + "}"
    )
    answer, _ = K.run(example["options"], example["requirements"], example["goal"])
    assert "Meet every requirement (1): Plan A." in answer and "Plan B: monthly_fee 5 fails" in answer


def test_config_file_turns_the_tool_on(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[adapter.compare_options]\n")
    assert cuga_config.load(path).adapter == {"compare_options": {}}


def test_config_refuses_options_for_the_tool(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[adapter.compare_options]\nmax_calls = 3\n")
    with pytest.raises(cuga_config.CugaConfigError):
        cuga_config.load(path)


def test_worker_tool_checks_words_against_this_conversation_only():
    pytest.importorskip("langchain_core")
    from types import SimpleNamespace

    from cuga_tau3 import worker as W

    transcript = W.Transcript()
    transcript.user("I need no monthly fee.")
    transcript.agent("You asked for the best rate.")  # the agent's own words are not evidence
    transcript.result("KB_search_bm25", "1. Plan guide\n   ID: doc_plans_001\nPlan A has a rate of 1.5%.\n")
    session = SimpleNamespace(transcript=transcript, compare_calls=0)

    async def call(**kwargs):
        return await W.Session._compare_options(session, **kwargs)

    answer = asyncio.run(
        call(
            options=PLANS[:2],
            requirements=[{"field": "monthly_fee", "op": "<=", "value": 0, "words": "no monthly fee"}],
            goal=[
                {"field": "rate", "prefer": "higher", "words": "the best rate"},
                {"field": "min_deposit", "prefer": "lower", "words": "a rate of 1.5%"},
            ],
        )
    )
    assert "Meet every requirement (1): Plan A." in answer
    assert '"the best rate" (goal rate)' in answer  # only in the agent's reply
    assert "a rate of 1.5%" not in answer.split("Words not found")[1]  # in a retrieved document
    assert session.compare_calls == 1
    session.compare_calls = K.MAX_CALLS
    assert asyncio.run(call(options=PLANS, goal=[{"field": "rate", "prefer": "higher"}])).startswith(
        "Error: compare_options allows"
    )


def test_worker_offers_the_tool_only_with_the_flag():
    pytest.importorskip("langchain_core")
    from cuga_tau3 import worker as W
    from langchain_core.utils.function_calling import convert_to_openai_tool

    async def run_tool(**kwargs):
        return K.run(kwargs.get("options"), kwargs.get("requirements"), kwargs.get("goal"))[0]

    tool = W.make_local_tool(K.COMPARE_TOOL_SCHEMA, run_tool)
    function = convert_to_openai_tool(tool)["function"]
    assert function["name"] == "compare_options" and function["description"] == K.COMPARE_TOOL_DESCRIPTION
    assert function["parameters"]["required"] == ["options"]
    answer = asyncio.run(tool.ainvoke({"options": PLANS, "goal": [{"field": "rate", "prefer": "higher"}]}))
    assert answer.startswith("4 option(s)") and "Best by the goal: Plan D (rate 2.4%)" in answer
