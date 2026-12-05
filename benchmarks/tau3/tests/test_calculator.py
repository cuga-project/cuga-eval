"""The adapter's local calculate tool: exact decimal arithmetic, percents, rounding and day counts, and
an error text (never an exception) for anything else."""

import asyncio

import pytest
from cuga_tau3 import calculator as C
from cuga_tau3 import cuga_config

pytestmark = pytest.mark.sanity


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("0.1 + 0.2", "= 0.3"),
        ("537 - 480", "= 57"),
        ("$1,234.56 + 10", "= 1244.56"),
        ("round(15000 * 4.25% / 12, 2)", "= 53.13"),
        ("round(2.345, 2)", "= 2.35"),  # half up, not half even
        ("round(-2.5)", "= -3"),
        ("144033.00 - 144000", "= 33"),
        ("1 / 3", "= 0.3333333333"),
        ("(1 + 4.5% / 12) ** 12", "= 1.045939825"),  # 1.04593982504..., 10 places, trailing 0 dropped
        ("min(3, 1.5, 2) + max(1, 2) + sum(1, 2, 3)", "= 9.5"),
        ("abs(-7.25)", "= 7.25"),
        ("days_between('2025-09-15', '2025-11-14')", "= 60"),
        ("days_between('09/15/2025', '01/13/2026')", "= 120"),
        ("add_days('2025-09-15', 120)", "= 2026-01-13"),
        ("-5 * -2", "= 10"),
    ],
)
def test_evaluates_exactly(expression, expected):
    assert C.evaluate(expression) == expected


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        ("", "give one expression"),
        ("1 / 0", "division by zero"),
        ("__import__('os')", "unknown function __import__"),
        ("(1).real", "unsupported syntax"),
        ("[1, 2]", "unsupported syntax"),
        ("2 ** 5000", "exponent above"),
        ("1,234 + 1", "one expression only"),
        ("days_between('2025-13-01', '2025-01-01')", "not a date"),
        ("days_between(1, 2)", "a date must be"),
        ("round(1.5, 0.5)", "whole number"),
        ("round()", "round takes a number"),
        ("10 // 3", "not supported"),
        ("x + 1", "unsupported syntax"),
        ("1 +", "could not evaluate"),
    ],
)
def test_refuses_with_an_error_text(expression, reason):
    answer = C.evaluate(expression)
    assert answer.startswith("Error:") and reason in answer


def test_refuses_overlong_input():
    assert C.evaluate("1+" * 1500 + "1").startswith("Error: the expression is longer than")


def test_config_file_turns_the_calculator_on(tmp_path):
    path = tmp_path / "c.toml"
    (tmp_path / "extra.md").write_text("Compute with the tool.\n")
    path.write_text('[prompt]\nappend_file = "extra.md"\n[adapter.calculator]\n')
    config = cuga_config.load(path)
    assert config.adapter == {"calculator": {}}
    assert config.instruction.endswith("Compute with the tool.")
    path.write_text("[adapter.calculator]\nbatch = true\n")  # the tool takes no options
    with pytest.raises(cuga_config.CugaConfigError):
        cuga_config.load(path)


def test_batch_answers_each_expression_on_its_own_line_in_order():
    answer = C.evaluate_many(
        ["537 - 480", "round(15000 * 4.25% / 12, 2)", "1 / 0", "days_between('2025-09-15', '2025-11-14')"]
    )
    assert answer.splitlines() == [
        "1. 537 - 480 = 57",
        "2. round(15000 * 4.25% / 12, 2) = 53.13",
        "3. 1 / 0 -> Error: division by zero",  # one bad expression does not stop the others
        "4. days_between('2025-09-15', '2025-11-14') = 60",
    ]


@pytest.mark.parametrize("value", [["537 - 480"], "537 - 480", '["537 - 480"]', ("537 - 480",)])
def test_batch_of_one_is_answered_as_the_expression_alone(value):
    assert C.evaluate_many(value) == "= 57"


def test_batch_takes_a_json_list_or_one_expression_per_line_in_a_string():
    assert C.split_expressions('["1 + 1", "2 * 3"]') == ["1 + 1", "2 * 3"]
    assert C.split_expressions("1 + 1\n\n  2 * 3\n") == ["1 + 1", "2 * 3"]
    assert C.split_expressions("[1, 2]") == ["[1, 2]"]  # not a list of strings: one expression, refused later
    assert C.evaluate_many("[1, 2]").startswith("Error: unsupported syntax")
    assert C.split_expressions(None) == [] and C.split_expressions([]) == []


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (None, "give one or more expressions"),
        ([], "give one or more expressions"),
        ("   ", "give one or more expressions"),
        (["1"] * (C.MAX_EXPRESSIONS + 1), f"at most {C.MAX_EXPRESSIONS} expressions"),
        (["1+" * 900 + "1"] * 12, f"longer than {C.MAX_BATCH_CHARS} characters together"),
    ],
)
def test_batch_refuses_with_an_error_text(value, reason):
    answer = C.evaluate_many(value)
    assert answer.startswith("Error:") and reason in answer


def test_tool_schema_takes_a_list_of_expressions():
    function = C.CALC_TOOL_SCHEMA["function"]
    assert function["name"] == C.CALC_TOOL and function["parameters"]["required"] == ["expressions"]
    assert function["parameters"]["properties"]["expressions"] == {
        "type": "array",
        "items": {"type": "string"},
        "description": f"The expressions to evaluate, one per item (at most {C.MAX_EXPRESSIONS}).",
    }


def test_worker_calculate_answers_a_list(capfd):
    pytest.importorskip("langchain_core")
    from cuga_tau3 import worker as W
    from langchain_core.utils.function_calling import convert_to_openai_tool

    session = None  # _calculate reads nothing from the session
    out = asyncio.run(W.Session._calculate(session, expressions=["537 - 480", "2 * 3"]))
    assert out == "1. 537 - 480 = 57\n2. 2 * 3 = 6"
    assert "[tau3-worker] calculate: 2 expression(s)" in capfd.readouterr().err  # counted in the worker log
    assert (
        asyncio.run(W.Session._calculate(session, expression="537 - 480")) == "= 57"
    )  # the other name works

    async def run(**kwargs):
        return await W.Session._calculate(session, **kwargs)

    tool = W.make_local_tool(C.CALC_TOOL_SCHEMA, run)
    function = convert_to_openai_tool(tool)["function"]
    assert (
        function["name"] == "calculate"
        and function["parameters"]["properties"]["expressions"]["type"] == "array"
    )
    assert asyncio.run(tool.ainvoke({"expressions": ["537 - 480", "2 * 3"]})) == out


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        ("1500 >= 1000", "unsupported syntax: Compare"),
        ("1 if 1 < 2 else 0", "unsupported syntax: IfExp"),
        ("1 < 2 and 2 < 3", "unsupported syntax"),
        ("not 1", "unsupported syntax: UnaryOp"),
        ("floor(12.99)", "unknown function floor"),
        ("ceil(1.2)", "unknown function ceil"),
        ("int(7.9)", "unknown function int"),
        ("trunc(7.9)", "unknown function trunc"),
        ("7 // 2", "operator FloorDiv is not supported (use + - * / **)"),
    ],
)
def test_comparisons_conditions_and_other_rounding_are_refused(expression, reason):
    """Comparisons, conditions, rounding down or up and integer division are not evaluated: an error text."""
    answer = C.evaluate(expression)
    assert answer.startswith("Error:") and reason in answer, answer
