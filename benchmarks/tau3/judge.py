"""Report a τ³-bench run the way tau2-bench reports it, and optionally grade it again.

Run with tau2-bench's interpreter (``run_tau3.py`` calls :func:`write_report` when a run ends)::

    .deps/tau2-bench/.venv/bin/python judge.py runs/<run>            # the verdicts stored by the run
    .deps/tau2-bench/.venv/bin/python judge.py runs/<run> --regrade  # grade every trajectory again

Everything in the report is produced by tau2-bench's own code, called unchanged:

* per simulation, the verdict panel ``tau2 run`` prints after each simulation
  (``ConsoleDisplay.display_simulation``): the reward and its basis, the DB check, each
  expected action;
* the metrics table ``tau2 run`` prints at the end (``compute_metrics``,
  ``ConsoleDisplay.display_agent_metrics``);
* the leaderboard entry ``tau2 submit prepare`` computes (``get_metrics``: pass^k in percent,
  cost, retrieval config), and the checks of ``tau2 submit verify-trajs`` (every task of the
  split present and unchanged, every task run ``num_trials`` times).

``--regrade`` runs tau2's re-grader (``compute_simulation_rewards``, the code behind
``tau2 evaluate-trajs``) and compares each verdict with the stored one. In v1.0.1 the re-grader
builds the grading environment without the run's retrieval config
(``scripts/evaluate_trajectories.py: _build_eval_env_kwargs``), so it grades every run in the
default ``alltools`` environment; for a ``bm25`` run that means embedding the knowledge base with
OpenAI, which fails without an OpenAI key. The live run passes the config
(``runner/batch.py`` → ``runner/build.py: _build_env_kwargs``); :func:`regrade` gives the
re-grader that same function, so a run is graded again exactly as it was graded live.

Writes ``judge.txt`` (the report as plain text) and ``judge.json`` next to ``results.json``.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cuga_tau3.worker import FAILURE_REPLY_MARK
from report import is_infrastructure_error, run_header

# At the end of a run, print the per-simulation panels only up to this many simulations
# (tau2 printed each one as it finished); judge.txt always has all of them.
CONSOLE_PANEL_LIMIT = 20
REPORT_WIDTH = 100
# tau2's console line for a simulation it runs again after an exception (runner/progress.py), as console.log keeps it.
TAU2_RETRY = re.compile(r"^\s*Retry \d+/\d+ for task (\S+): ")


def run_events(run_dir: Path) -> dict[str, Any] | None:
    """What results.json does not record: the attempts tau2 ran again after an exception (console.log) and the CUGA
    turns that failed and went to the customer as CUGA's reply (the worker logs). None without console.log."""
    console = run_dir / "console.log"
    if not console.is_file():
        return None
    with console.open(errors="replace") as lines:
        retried = sorted(m.group(1) for line in lines if (m := TAU2_RETRY.match(line)))
    failed_turns = 0
    for log in sorted((run_dir / "cuga_logs").glob("*.log")):
        with log.open(errors="replace") as lines:
            failed_turns += sum(line.startswith(FAILURE_REPLY_MARK) for line in lines)
    return {"retried_attempts": retried, "failed_turns_replied": failed_turns}


def agent_setup(run_dir: Path) -> str | None:
    """The agent configuration the run's manifest records: the adapter's features that were on and the instruction
    paragraphs. None without a manifest."""
    path = run_dir / "cuga_tau3_manifest.json"
    if not path.is_file():
        return None
    config = json.loads(path.read_text()).get("cuga_config") or {}
    files = config.get("prompt_files")
    paragraphs = ", ".join(files) if files else ("yes" if config.get("instruction") else "none")
    return (
        f"agent configuration {Path(config.get('file') or '?').name} (sha {str(config.get('sha256') or '?')[:12]}): "
        f"adapter features {', '.join(config.get('adapter') or {}) or 'none'}; instruction paragraphs {paragraphs}"
    )


def results_file(path: Path) -> Path:
    return path / "results.json" if path.is_dir() else path


def live_env_kwargs(results: Any, task: Any) -> dict[str, Any]:
    """The grading-environment kwargs the live run used for ``task`` (``runner/build.py``)."""
    from tau2.runner.build import _build_env_kwargs

    info = results.info
    config = SimpleNamespace(
        domain=info.environment_info.domain_name,
        retrieval_config=info.retrieval_config,
        retrieval_config_kwargs=info.retrieval_config_kwargs,
    )
    return _build_env_kwargs(config, task)


def regrade(results: Any, *, fresh_tasks: bool = False) -> Any:
    """tau2's re-grader, with each grading environment built as in the live run."""
    import tau2.scripts.evaluate_trajectories as upstream

    original = upstream._build_eval_env_kwargs
    upstream._build_eval_env_kwargs = lambda domain, task: live_env_kwargs(results, task) or None
    try:
        return upstream.compute_simulation_rewards(results, fresh_tasks=fresh_tasks)
    finally:
        upstream._build_eval_env_kwargs = original


def _dump(reward_info: Any) -> dict[str, Any] | None:
    return reward_info.model_dump(mode="json") if reward_info is not None else None


def compare_verdicts(stored: list[Any], regraded: list[Any]) -> list[dict[str, Any]]:
    """One row per simulation: the stored reward next to the re-graded one."""
    before = {sim.id: sim for sim in stored}
    rows = []
    for sim in regraded:
        old = _dump(before[sim.id].reward_info)
        new = _dump(sim.reward_info)
        old_reward = old["reward"] if old else None
        new_reward = new["reward"] if new else None
        rows.append(
            {
                "simulation_id": sim.id,
                "task_id": sim.task_id,
                "trial": sim.trial,
                "stored_reward": old_reward,
                "regraded_reward": new_reward,
                "same_reward": old_reward == new_reward,
                "same_reward_info": old == new,
            }
        )
    return sorted(rows, key=lambda row: (row["task_id"], row["trial"] or 0))


def _finite(value: Any) -> Any:
    """JSON-safe: NaN/inf → None, recursively."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite(item) for item in value]
    return value


def leaderboard_view(results: Any) -> dict[str, Any]:
    """What ``tau2 submit prepare`` would enter for this run, and the ``verify-trajs`` checks."""
    from tau2.registry import registry
    from tau2.scripts.leaderboard.prepare_submission import get_metrics
    from tau2.scripts.leaderboard.verify_trajectories_public import check_num_trials, check_tasks

    domain = results.info.environment_info.domain_name
    _, domain_results, agent_llm, user_llm = get_metrics([results])
    tasks_ok, tasks_error = check_tasks(results)
    trials_ok, trials_error = check_num_trials(results)
    split = {task.id for task in registry.get_tasks_loader(domain)("base")}
    present = {task.id for task in results.tasks}
    # tau2 leaves these out of every metric, and check_num_trials counts them as run.
    infrastructure_errors = sorted(sim.task_id for sim in results.simulations if is_infrastructure_error(sim))
    return {
        "domain": domain,
        "entry": _finite(domain_results[domain].model_dump(mode="json", exclude_none=True)),
        "agent_llm": agent_llm,
        "user_simulator": user_llm,
        "num_trials": results.info.num_trials,
        "tasks_in_run": len(present & split),
        "tasks_in_split": len(split),
        "simulations": len(results.simulations),
        "infrastructure_errors": infrastructure_errors,
        "checks": {
            "tasks": {"ok": tasks_ok, "error": tasks_error or None},
            "trials": {"ok": trials_ok, "error": trials_error or None},
        },
    }


def _render(display: Any) -> str:
    """Run one of tau2's ``ConsoleDisplay`` calls and return what it printed, as plain text."""
    from rich.console import Console
    from tau2.utils.display import ConsoleDisplay

    buffer = io.StringIO()
    saved = ConsoleDisplay.console
    ConsoleDisplay.console = Console(file=buffer, width=REPORT_WIDTH, color_system=None, force_terminal=False)
    try:
        display(ConsoleDisplay)
    finally:
        ConsoleDisplay.console = saved
    return buffer.getvalue()


def _mark(ok: bool) -> str:
    return "✓" if ok else "✗"


def render_leaderboard(
    view: dict[str, Any],
    run_name: str = "<run>",
    *,
    setup: str | None = None,
    events: dict[str, Any] | None = None,
) -> str:
    entry = view["entry"]
    failed = view.get("infrastructure_errors") or []
    total = view.get("simulations", 0)
    passes = [f"pass^{k} {entry[f'pass_{k}']:.1f}" for k in range(1, 5) if entry.get(f"pass_{k}") is not None]
    cost = f"${entry['cost']:.4f}" if entry.get("cost") is not None else "not measured"
    checks = view["checks"]
    if checks["tasks"]["ok"]:
        tasks_line = f"all {view['tasks_in_split']} tasks of the split, unchanged"
    elif view["tasks_in_run"] < view["tasks_in_split"]:
        tasks_line = f"{view['tasks_in_run']} of {view['tasks_in_split']} tasks of the split are in this run"
    else:
        tasks_line = checks["tasks"]["error"]
    trials_line = (
        f"every task ran num_trials = {view['num_trials']} time(s); leaderboard runs use --num-trials 4"
        if checks["trials"]["ok"]
        else checks["trials"]["error"]
    )
    lines = [
        "═══ Leaderboard entry (computed as `tau2 submit prepare` does) ═══",
        f"{view['domain']}: {' · '.join(passes) or 'no pass^k'} · cost {cost}"
        + (f" · retrieval_config {entry['retrieval_config']}" if entry.get("retrieval_config") else ""),
        f"agent llm {view['agent_llm']} · user simulator {view['user_simulator']}",
    ]
    if setup:
        lines.append(setup)
    if failed:
        lines.append(
            f"⚠ covers {total - len(failed)} of {total} simulations: tau2 leaves the {len(failed)} "
            "infrastructure errors out of pass^k"
        )
    if events is not None:
        retried = events["retried_attempts"]
        lines.append(
            f"tau2 ran {len(retried)} simulation attempt(s) again after an exception"
            + (f" (tasks {', '.join(sorted(set(retried)))})" if retried else "")
            + f"; {events['failed_turns_replied']} CUGA turn(s) failed and went to the customer as CUGA's reply "
            "(graded)"
        )
    lines += [
        "═══ Submission checks (`tau2 submit verify-trajs`) ═══",
        f"{_mark(checks['tasks']['ok'])} tasks: {tasks_line}",
        f"{_mark(checks['trials']['ok'])} trials: {trials_line}",
    ]
    if failed:
        lines.append(
            f"✗ simulations run (not a verify-trajs check; it counts these as run): {len(failed)} of {total} "
            f"ended in an infrastructure error ({', '.join(failed)}). Rerun the same command with "
            f"--save-to {run_name} --auto-resume: tau2 replaces exactly those."
        )
    return "\n".join(lines) + "\n"


def render_notes(simulations: list[Any], metrics: Any) -> str:
    """How to read two rows of tau2's metrics table for this run (exact checks only)."""
    notes = []
    if all(getattr(sim, "review", None) is None for sim in simulations):
        notes.append(
            '"LLM Judge Review" is tau2\'s optional conversation review (auto_review); it did not run '
            "here and is not part of the reward."
        )
    if all(getattr(sim, "agent_cost", None) is None for sim in simulations):
        notes.append(
            f"Avg cost is ${metrics.avg_agent_cost:.4f}: no simulation records an agent cost "
            "(the relay records CUGA's token usage per message, the \"agent tokens\" column of "
            "summary.md, but this model has no price)."
        )
    return "".join(f"note: {note}\n" for note in notes)


def render_regrade(rows: list[dict[str, Any]]) -> str:
    same = sum(row["same_reward"] for row in rows)
    identical = sum(row["same_reward_info"] for row in rows)
    lines = [
        "═══ Re-graded with tau2's evaluator (grading environment as in the live run) ═══",
        f"{same}/{len(rows)} rewards match the stored verdicts; "
        f"{identical}/{len(rows)} reward_info records are identical.",
    ]
    lines += [
        f"✗ {row['task_id']} trial {row['trial']}: stored {row['stored_reward']}, "
        f"re-graded {row['regraded_reward']}"
        for row in rows
        if not row["same_reward"]
    ]
    return "\n".join(lines) + "\n"


def write_report(results: Any, run_dir: Path, *, regrade_rows: list[dict[str, Any]] | None = None) -> str:
    """Write ``judge.txt`` / ``judge.json`` into ``run_dir``; return the text for the console.

    The console text leaves out the per-simulation panels for runs larger than
    ``CONSOLE_PANEL_LIMIT`` simulations (tau2 already printed each one as it finished).
    """
    from tau2.metrics.agent_metrics import compute_metrics

    header = run_header(results)
    graded = (
        "re-graded now with tau2's evaluator"
        if regrade_rows is not None
        else "graded by tau2's evaluator during the run (stored in results.json)"
    )
    failed = sum(1 for sim in results.simulations if is_infrastructure_error(sim))
    not_run = f" ({failed} did not run: infrastructure errors)" if failed else ""
    head = (
        f"τ³-bench run {run_dir.name}: {len(results.simulations)} simulation(s){not_run}, {graded}\n"
        + " · ".join(f"{key} {value}" for key, value in header.items() if value)
        + "\n"
    )
    simulations = sorted(results.simulations, key=lambda s: (s.task_id, s.trial or 0))
    panels = "".join(
        _render(lambda d, s=sim: d.display_simulation(s, show_details=False)) for sim in simulations
    )
    metrics = compute_metrics(results)
    view = leaderboard_view(results)
    setup, events = agent_setup(run_dir), run_events(run_dir)
    tail = [
        _render(lambda d: d.display_agent_metrics(metrics)) + render_notes(simulations, metrics),
        render_leaderboard(view, run_dir.name, setup=setup, events=events),
    ]
    if regrade_rows is not None:
        tail.append(render_regrade(regrade_rows))

    payload = {
        "results": str(run_dir / "results.json"),
        "graded": "regraded" if regrade_rows is not None else "stored",
        "header": header,
        "metrics": _finite(metrics.model_dump(mode="json")),
        "leaderboard": view,
        "agent_setup": setup,
        "run_events": events,
        "regrade": regrade_rows,
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "judge.txt").write_text("\n".join([head, panels, *tail]))
    (run_dir / "judge.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    if len(simulations) <= CONSOLE_PANEL_LIMIT:
        return "\n".join([head, panels, *tail])
    return "\n".join([head, f"(per-simulation verdicts: {run_dir / 'judge.txt'})\n", *tail])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("run", type=Path, help="a run directory or its results.json")
    parser.add_argument("--regrade", action="store_true", help="grade every trajectory again first")
    parser.add_argument(
        "--fresh-tasks",
        action="store_true",
        help="with --regrade: grade against the task files in the tau2 checkout, not the copies in results.json",
    )
    parser.add_argument(
        "--judge-key-slot",
        default=None,
        help="with --regrade: the key slot for tau2's NL-assertion judge, as run_tau3.py --judge-key-slot "
        "(without it, a task graded by that judge cannot be re-graded)",
    )
    parser.add_argument("--env-file", type=Path, default=Path(__file__).resolve().parents[2] / ".env")
    args = parser.parse_args(argv)
    if args.fresh_tasks and not args.regrade:
        parser.error("--fresh-tasks needs --regrade")
    if args.judge_key_slot is not None:
        if not args.regrade:
            parser.error("--judge-key-slot needs --regrade")
        from run_tau3 import openai_env, slot_credentials

        os.environ.update(openai_env(*slot_credentials(args.env_file, args.judge_key_slot)[:2]))

    from loguru import logger

    logger.remove()  # tau2 logs at DEBUG while importing; keep errors only
    logger.add(lambda message: print(message, end=""), level="ERROR")
    from tau2.data_model.simulation import Results

    if args.regrade:
        # The replay skips read-only tools, so a re-grade never searches: with the dense index built on
        # first use, an alltools run is graded again with no embedding model (same environment, same replay).
        from cuga_tau3 import dense_index

        dense_index.install()
    srt_bin = Path(__file__).resolve().parent / ".deps" / "srt" / "node_modules" / ".bin"
    if srt_bin.is_dir():  # a shell retrieval config's environment needs srt on PATH (as in run_tau3.py)
        os.environ["PATH"] = f"{srt_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    path = results_file(args.run)
    results = Results.load(path)
    rows = None
    if args.regrade:
        regraded = regrade(results, fresh_tasks=args.fresh_tasks)
        rows = compare_verdicts(results.simulations, regraded.simulations)
        results = regraded
    print(write_report(results, path.parent, regrade_rows=rows), end="")
    print(f"\nsaved: {path.parent / 'judge.txt'}, {path.parent / 'judge.json'}")
    return 0 if rows is None or all(row["same_reward"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
