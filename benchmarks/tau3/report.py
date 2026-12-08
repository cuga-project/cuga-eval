"""Summarise a tau2 ``results.json``: one row per simulation, plus totals.

Run with tau2-bench's interpreter (the file is loaded with tau2's own ``Results`` model)::

    .deps/tau2-bench/.venv/bin/python report.py runs/<run>/results.json

``run_tau3.py`` calls :func:`write_summary` when a run ends; it writes ``summary.md`` and
``summary.json`` next to ``results.json``. The row/total helpers only read attributes, so
they work on any object shaped like tau2's ``SimulationRun``.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from enum import Enum
from pathlib import Path
from typing import Any


def _value(x: Any) -> Any:
    return x.value if isinstance(x, Enum) else x


# A simulation tau2 could not run (its retries all raised, e.g. the LLM endpoint timed out). tau2
# records an empty placeholder, leaves it out of every metric, and reruns it when the run resumes.
INFRASTRUCTURE_ERROR = "infrastructure_error"


def is_infrastructure_error(sim: Any) -> bool:
    return _value(getattr(sim, "termination_reason", None)) == INFRASTRUCTURE_ERROR


def _calls(message: Any) -> int:
    return len(getattr(message, "tool_calls", None) or [])


def _tokens(messages: list[Any]) -> int | None:
    """Prompt + completion tokens of the agent's LLM calls (the relay's per-message ``usage``)."""
    usage = [u for m in messages if m.role == "assistant" and (u := getattr(m, "usage", None))]
    if not usage:
        return None
    return sum(u.get("prompt_tokens", 0) + u.get("completion_tokens", 0) for u in usage)


def simulation_rows(simulations: list[Any]) -> list[dict[str, Any]]:
    rows = []
    for sim in sorted(simulations, key=lambda s: (s.task_id, s.trial or 0)):
        info = sim.reward_info
        messages = sim.messages or []
        actions = (info.action_checks or []) if info else []
        rows.append(
            {
                "task_id": sim.task_id,
                "trial": sim.trial,
                "reward": info.reward if info else None,
                "reward_basis": [_value(b) for b in (info.reward_basis or [])] if info else [],
                "db_match": info.db_check.db_match if info and info.db_check else None,
                "actions_matched": (
                    f"{sum(bool(a.action_match) for a in actions)}/{len(actions)}" if actions else None
                ),
                "termination": _value(sim.termination_reason),
                "messages": len(messages),
                "agent_tool_calls": sum(_calls(m) for m in messages if m.role == "assistant"),
                "agent_tokens": _tokens(messages),
                "user_tool_calls": sum(_calls(m) for m in messages if m.role == "user"),
                "tool_errors": sum(1 for m in messages if m.role == "tool" and getattr(m, "error", False)),
                "duration_s": round(sim.duration or 0.0, 1),
            }
        )
    return rows


def totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Rewards are averaged over graded simulations only, as tau2's metrics do."""
    graded = [row for row in rows if row["termination"] != INFRASTRUCTURE_ERROR]
    rewards = [row["reward"] or 0.0 for row in graded]
    return {
        "simulations": len(rows),
        "graded": len(graded),
        "infrastructure_errors": len(rows) - len(graded),
        "mean_reward": round(sum(rewards) / len(rewards), 4) if graded else None,
        "passed": sum(1 for reward in rewards if reward >= 1.0 - 1e-6),
        "terminations": dict(Counter(row["termination"] for row in rows)),
        "duration_s": round(sum(row["duration_s"] for row in rows), 1),
    }


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return "+".join(str(v) for v in value) or "-"
    return str(value)


def render_markdown(rows: list[dict[str, Any]], total: dict[str, Any], header: dict[str, Any]) -> str:
    columns = [
        ("task_id", "task"),
        ("trial", "trial"),
        ("reward", "reward"),
        ("reward_basis", "graded on"),
        ("db_match", "DB match"),
        ("actions_matched", "actions"),
        ("termination", "termination"),
        ("messages", "msgs"),
        ("agent_tool_calls", "agent calls"),
        ("agent_tokens", "agent tokens"),
        ("user_tool_calls", "user calls"),
        ("tool_errors", "tool errors"),
        ("duration_s", "time (s)"),
    ]
    lines = [f"- **{key}:** {_cell(value)}" for key, value in header.items()]
    lines += [
        "",
        "| " + " | ".join(title for _, title in columns) + " |",
        "|" + "|".join("---" for _ in columns) + "|",
    ]
    lines += ["| " + " | ".join(_cell(row[key]) for key, _ in columns) + " |" for row in rows]
    lines += [
        "",
        f"**mean reward {_cell(total['mean_reward'])}** — {total['passed']}/{total['graded']} passed; "
        f"terminations {total['terminations']}; {total['duration_s']} s of simulation time.",
    ]
    if total["terminations"].get("agent_stop"):
        lines.append(
            f"\n{total['terminations']['agent_stop']} simulation(s) ended at the tool-call budget "
            "(agent_stop): graded on what had been done when it was reached."
        )
    if total["infrastructure_errors"]:
        lines.append(
            f"\n**{total['infrastructure_errors']} of {total['simulations']} simulations did not run** "
            "(infrastructure errors). tau2 leaves them out of every metric, so the numbers above cover "
            f"{total['graded']}. Rerun the same command with `--save-to <this run>` to complete the run."
        )
    return "\n".join(lines) + "\n"


def run_header(results: Any) -> dict[str, Any]:
    info = getattr(results, "info", None)
    agent = getattr(info, "agent_info", None)
    user = getattr(info, "user_info", None)
    return {
        "agent": getattr(agent, "implementation", None),
        "agent llm": getattr(agent, "llm", None),
        "user simulator": getattr(user, "llm", None),
        "retrieval config": getattr(info, "retrieval_config", None),
        "tau2 commit": getattr(info, "git_commit", None),
    }


def write_summary(results: Any, out_dir: Path) -> str:
    """Write ``summary.md`` / ``summary.json`` into ``out_dir``; return the markdown."""
    rows = simulation_rows(results.simulations)
    total = totals(rows)
    header = run_header(results)
    markdown = render_markdown(rows, total, header)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.md").write_text(markdown)
    payload = {"header": header, "totals": total, "simulations": rows}
    (out_dir / "summary.json").write_text(json.dumps(payload, indent=2) + "\n")
    return markdown


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("results", type=Path, help="a tau2 results.json")
    args = parser.parse_args(argv)
    import sys

    from loguru import logger  # tau2's logger; its import-time INFO/DEBUG lines are noise here

    logger.remove()
    logger.add(sys.stderr, level="ERROR")
    from tau2.data_model.simulation import Results

    print(write_summary(Results.load(args.results), args.results.parent), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
