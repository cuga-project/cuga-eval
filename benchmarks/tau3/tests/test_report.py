"""report.py's rows and totals on tau2-shaped objects (no tau2 import needed)."""

from types import SimpleNamespace as NS

import pytest
from report import render_markdown, simulation_rows, totals

pytestmark = pytest.mark.sanity


def _sim(task_id, reward, *, db=True, actions=()):
    messages = [
        NS(role="assistant", content="Hi! How can I help you today?", tool_calls=None),
        NS(role="user", content="help", tool_calls=None),
        NS(role="assistant", content=None, tool_calls=[NS(name="lookup")]),
        NS(role="tool", content="Error: bad id", error=True),
        NS(role="assistant", content="done", tool_calls=None),
    ]
    info = NS(
        reward=reward,
        reward_basis=["DB"],
        db_check=NS(db_match=db),
        action_checks=[NS(action_match=match) for match in actions],
    )
    return NS(
        task_id=task_id,
        trial=0,
        reward_info=info,
        messages=messages,
        termination_reason="user_stop",
        duration=12.34,
    )


def test_rows_totals_and_markdown():
    rows = simulation_rows([_sim("t2", 0.0, db=False, actions=(True, False)), _sim("t1", 1.0)])
    assert [row["task_id"] for row in rows] == ["t1", "t2"]
    assert rows[1]["actions_matched"] == "1/2" and rows[1]["db_match"] is False
    assert (rows[0]["agent_tool_calls"], rows[0]["tool_errors"], rows[0]["messages"]) == (1, 1, 5)

    total = totals(rows)
    assert (total["mean_reward"], total["passed"], total["terminations"]) == (0.5, 1, {"user_stop": 2})

    markdown = render_markdown(rows, total, {"agent": "cuga_fc"})
    assert "| t1 | 0 | 1.0 | DB | yes | - | user_stop |" in markdown
    assert "mean reward 0.5" in markdown


def test_infrastructure_errors_are_left_out_like_tau2():
    # tau2 records a simulation it could not run as an empty placeholder and leaves it out of metrics.
    lost = NS(
        task_id="t3",
        trial=0,
        reward_info=None,
        messages=[],
        termination_reason="infrastructure_error",
        duration=0.0,
    )
    rows = simulation_rows([_sim("t1", 1.0), _sim("t2", 0.0), lost])
    total = totals(rows)
    assert (total["simulations"], total["graded"], total["infrastructure_errors"]) == (3, 2, 1)
    assert (total["mean_reward"], total["passed"]) == (0.5, 1)

    markdown = render_markdown(rows, total, {})
    assert "1/2 passed" in markdown
    assert "1 of 3 simulations did not run" in markdown


def test_no_note_when_every_simulation_ran():
    rows = simulation_rows([_sim("t1", 1.0)])
    assert "did not run" not in render_markdown(rows, totals(rows), {})


def test_budget_stops_are_named():
    stopped = _sim("t2", 0.0)
    stopped.termination_reason = "agent_stop"
    rows = simulation_rows([_sim("t1", 1.0), stopped])
    markdown = render_markdown(rows, totals(rows), {})
    assert "1 simulation(s) ended at the tool-call budget" in markdown
