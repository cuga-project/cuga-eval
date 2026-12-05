"""Offline end-to-end check: real tau2 orchestrator + evaluator, real CUGA (function calling), no LLMs.

Runs tau2's ``mock`` domain task ``create_task_1`` with a scripted user and a scripted model inside
the CUGA worker (``tests/scripted_worker.py``), so every hop of the adapter is exercised without
network: tool binding in CUGA, tool calls relayed to tau2's environment, the trajectory tau2's
evaluator replays, and the reward. Run with tau2-bench's interpreter::

    benchmarks/tau3/.deps/tau2-bench/.venv/bin/python benchmarks/tau3/selfcheck.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CUGA_PYTHON = HERE / ".deps" / "cuga-agent" / ".venv" / "bin" / "python"

USER_LINES = ["Hi, please create a task called 'Important Meeting' for user_1."]
MODEL_SCRIPT = [
    {"tool_calls": [{"name": "create_task", "args": {"user_id": "user_1", "title": "Important Meeting"}}]},
    {"content": "Done: I created the task 'Important Meeting' for user_1."},
]


def main() -> int:
    from cuga_tau3.relay_agent import HARNESS_ENV, CugaRelayAgent, WorkerSpec, worker_env
    from tau2.data_model.message import UserMessage
    from tau2.evaluator.evaluator import EvaluationType
    from tau2.orchestrator.orchestrator import Orchestrator
    from tau2.runner import build_environment, get_tasks, run_simulation
    from tau2.user.user_simulator_base import HalfDuplexUser

    class ScriptedUser(HalfDuplexUser[dict]):
        def __init__(self, lines: list[str]):
            super().__init__(instructions=None, tools=None)
            self.lines = list(lines)

        def get_init_state(self, message_history=None) -> dict:
            return {}

        def generate_next_message(self, message, state):
            content = self.lines.pop(0) if self.lines else "Thanks, that's all. ###STOP###"
            return UserMessage(role="user", content=content), state

        def set_seed(self, seed: int):
            pass

    work = Path(tempfile.mkdtemp(prefix="tau3_selfcheck_"))
    (work / "script.json").write_text(json.dumps(MODEL_SCRIPT))
    bound_out = work / "bound_tools.json"
    spec = WorkerSpec(
        python=str(CUGA_PYTHON),
        env=worker_env(
            dict(os.environ),
            {
                "TAU3_SCRIPT": str(work / "script.json"),
                "TAU3_BOUND_TOOLS_OUT": str(bound_out),
                "MODEL_NAME": "scripted",
                "OPENAI_API_KEY": "unused",  # pragma: allowlist secret — offline placeholder
                "DYNACONF_ADVANCED_FEATURES__CONTEXT_WINDOW_DISCOVERY": "false",
                **HARNESS_ENV,
            },
        ),
        log_dir=work / "logs",
        workdir=work / "cwd",
        script=HERE / "tests" / "scripted_worker.py",
    )

    task = next(t for t in get_tasks("mock") if t.id == "create_task_1")
    env = build_environment("mock")
    agent = CugaRelayAgent(
        tools=env.get_tools(), domain_policy=env.get_policy(), worker=spec, log_name="selfcheck"
    )
    orchestrator = Orchestrator(
        domain="mock", agent=agent, user=ScriptedUser(USER_LINES), environment=env, task=task, max_steps=40
    )
    sim = run_simulation(orchestrator, evaluation_type=EvaluationType.ALL)

    print(f"termination: {sim.termination_reason.value}   reward: {sim.reward_info.reward}")
    for m in sim.messages:
        calls = [(c.name, c.arguments) for c in (m.tool_calls or [])] if hasattr(m, "tool_calls") else None
        print(f"  {m.role:<9} {calls if calls else (m.content or '')[:100]!r}")
    bound = [t["function"]["name"] for t in json.loads(bound_out.read_text())] if bound_out.exists() else None
    print(f"tools bound by CUGA: {bound}")
    print(f"worker log: {next((work / 'logs').glob('*.log'))}")

    ok = (
        sim.reward_info.reward == 1.0
        and bound is not None
        and sorted(bound) == sorted(t.name for t in env.get_tools())
        and any(getattr(m, "tool_calls", None) for m in sim.messages)
    )
    print("SELFCHECK", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
