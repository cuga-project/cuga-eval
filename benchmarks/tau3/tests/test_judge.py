"""judge.py: verdict comparison and leaderboard lines (no tau2), and re-grading as the live run grades."""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytestmark = pytest.mark.sanity

# judge.py is loaded from its file under a name of its own: in a pytest run over the whole repository, m3's evaluator
# has already imported a module named `judge` of its own, so `import judge` would return that one.
_spec = importlib.util.spec_from_file_location("tau3_judge", Path(__file__).resolve().parents[1] / "judge.py")
judge = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = judge
_spec.loader.exec_module(judge)


class _RewardInfo:
    def __init__(self, **fields):
        self.fields = fields

    def model_dump(self, mode="python"):
        return dict(self.fields)


def _sim(sim_id, task_id, reward, **extra):
    return NS(id=sim_id, task_id=task_id, trial=0, reward_info=_RewardInfo(reward=reward, **extra))


def test_compare_verdicts_flags_changed_rewards():
    stored = [_sim("a", "t1", 1.0, note="x"), _sim("b", "t2", 0.0)]
    regraded = [_sim("b", "t2", 1.0), _sim("a", "t1", 1.0, note="y")]
    rows = judge.compare_verdicts(stored, regraded)
    assert [(r["task_id"], r["same_reward"], r["same_reward_info"]) for r in rows] == [
        ("t1", True, False),
        ("t2", False, False),
    ]
    text = judge.render_regrade(rows)
    assert "1/2 rewards match the stored verdicts" in text
    assert "✗ t2 trial 0: stored 0.0, re-graded 1.0" in text


def test_render_leaderboard_for_a_partial_run():
    view = {
        "domain": "banking_knowledge",
        "entry": {"pass_1": 40.0, "retrieval_config": "bm25"},
        "agent_llm": "agent-model",
        "user_simulator": "user-model",
        "num_trials": 1,
        "tasks_in_run": 5,
        "tasks_in_split": 97,
        "checks": {
            "tasks": {"ok": False, "error": "Missing tasks: {...}"},
            "trials": {"ok": True, "error": None},
        },
    }
    text = judge.render_leaderboard(view)
    assert "banking_knowledge: pass^1 40.0 · cost not measured · retrieval_config bm25" in text
    assert "✗ tasks: 5 of 97 tasks of the split are in this run" in text
    assert "✓ trials: every task ran num_trials = 1 time(s)" in text
    assert "infrastructure error" not in text


def test_render_leaderboard_flags_infrastructure_errors():
    view = {
        "domain": "banking_knowledge",
        "entry": {"pass_1": 50.0, "retrieval_config": "bm25"},
        "agent_llm": "agent-model",
        "user_simulator": "user-model",
        "num_trials": 1,
        "tasks_in_run": 4,
        "tasks_in_split": 97,
        "simulations": 4,
        "infrastructure_errors": ["t3", "t4"],
        "checks": {
            "tasks": {"ok": False, "error": "Missing tasks: {...}"},
            "trials": {"ok": True, "error": None},
        },
    }
    text = judge.render_leaderboard(view, "my_run")
    assert "⚠ covers 2 of 4 simulations: tau2 leaves the 2 infrastructure errors out of pass^k" in text
    assert "✗ simulations run (not a verify-trajs check; it counts these as run): 2 of 4" in text
    assert "(t3, t4)" in text
    assert "--save-to my_run --auto-resume" in text


def test_the_leaderboard_block_names_the_agent_setup_retries_and_failed_turns(tmp_path):
    (tmp_path / "cuga_tau3_manifest.json").write_text(
        json.dumps(
            {
                "cuga_config": {
                    "file": "/somewhere/cuga_config.toml",
                    "sha256": "abcdef0123456789",
                    "adapter": {"calculator": {}, "check_limit": {}},
                    "prompt_files": ["instructions/a.md", "instructions/b.md"],
                }
            }
        )
    )
    (tmp_path / "console.log").write_text(
        "starting\n"
        "  Retry 1/3 for task task_007: RuntimeError: worker error\n"
        "  Retry 2/3 for task task_007: RuntimeError: worker error\n"
        "Retry 1/3 for task task_009: TimeoutError: no event\n"
        "a line that mentions Retry 1/3 for task task_010: but does not start with it\n"
    )
    logs = tmp_path / "cuga_logs"
    logs.mkdir()
    (logs / "task_a.0001.log").write_text(f"debug line\n{judge.FAILURE_REPLY_MARK}: empty answer\n")
    (logs / "task_b.0002.log").write_text("debug line\n")
    setup, events = judge.agent_setup(tmp_path), judge.run_events(tmp_path)
    assert setup == (
        "agent configuration cuga_config.toml (sha abcdef012345): adapter features calculator, check_limit; "
        "instruction paragraphs instructions/a.md, instructions/b.md"
    )
    assert events == {"retried_attempts": ["task_007", "task_007", "task_009"], "failed_turns_replied": 1}
    view = {
        "domain": "banking_knowledge",
        "entry": {"pass_1": 50.0},
        "agent_llm": "agent-model",
        "user_simulator": "user-model",
        "num_trials": 4,
        "tasks_in_run": 97,
        "tasks_in_split": 97,
        "checks": {"tasks": {"ok": True, "error": None}, "trials": {"ok": True, "error": None}},
    }
    text = judge.render_leaderboard(view, "r", setup=setup, events=events)
    assert setup in text
    assert (
        "tau2 ran 3 simulation attempt(s) again after an exception (tasks task_007, task_009); 1 CUGA turn(s) "
        "failed and went to the customer as CUGA's reply (graded)"
    ) in text
    assert (
        judge.agent_setup(tmp_path / "elsewhere") is None and judge.run_events(tmp_path / "elsewhere") is None
    )


def test_regrade_grades_like_the_live_run(monkeypatch):
    pytest.importorskip("tau2")
    # tau2's own re-grader would build the default alltools environment, which needs an OpenAI key
    # to embed the knowledge base; a bm25 run must re-grade without one.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    import tau2.scripts.evaluate_trajectories as upstream
    from tau2.data_model.simulation import Results, SimulationRun, TerminationReason, TextRunConfig
    from tau2.domains.banking_knowledge.environment import get_tasks
    from tau2.evaluator.evaluator import EvaluationType, evaluate_simulation
    from tau2.runner.build import _build_env_kwargs
    from tau2.runner.helpers import get_info

    config = TextRunConfig(
        domain="banking_knowledge", retrieval_config="bm25", llm_agent="unused", llm_user="unused"
    )
    task = next(t for t in get_tasks() if [b.value for b in t.evaluation_criteria.reward_basis] == ["DB"])
    sim = SimulationRun(
        id="sim-0",
        task_id=task.id,
        start_time="2026-01-01T00:00:00",
        end_time="2026-01-01T00:00:01",
        duration=1.0,
        termination_reason=TerminationReason.USER_STOP,
        messages=[],
        trial=0,
    )
    results = Results(info=get_info(config), tasks=[task], simulations=[sim])
    assert judge.live_env_kwargs(results, task) == _build_env_kwargs(config, task)

    original = upstream._build_eval_env_kwargs
    regraded = judge.regrade(results)
    assert upstream._build_eval_env_kwargs is original

    live = evaluate_simulation(
        simulation=sim,
        task=task,
        evaluation_type=EvaluationType.ALL,
        solo_mode=False,
        domain="banking_knowledge",
        env_kwargs=_build_env_kwargs(config, task),
    )
    assert live.db_check is not None
    assert regraded.simulations[0].reward_info == live
