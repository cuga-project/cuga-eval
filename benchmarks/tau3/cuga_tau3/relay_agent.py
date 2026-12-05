"""tau2 half-duplex agent that relays each turn to a CUGA worker process.

Runs inside tau2-bench's own environment (only tau2 + stdlib). tau2's orchestrator stays in
charge of the conversation: when CUGA calls a tool, this agent returns that call as an
``AssistantMessage`` with ``tool_calls``; the orchestrator executes it in the environment and
hands the ``ToolMessage`` back, which is forwarded to the waiting CUGA tool. When CUGA ends
its turn, its answer is returned as the text message for the user simulator.

The agent sees only what tau2 gives every agent — ``tools`` and ``domain_policy``. The
factory also receives the ``task``; only ``task.id`` is used, to name the worker log.
"""

from __future__ import annotations

import contextlib
import json
import queue
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel
from tau2.agent.base_agent import HalfDuplexAgent, ValidAgentInputMessage
from tau2.data_model.message import (
    AssistantMessage,
    Message,
    MultiToolMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from tau2.environment.tool import Tool

from cuga_tau3 import protocol as P

AGENT_NAME = "cuga_fc"
WORKER_SCRIPT = Path(__file__).resolve().with_name("worker.py")

# Model-client settings every worker gets, on every agent role of CUGA's model file (configurations/models/
# settings.openai.toml at the pinned commit). A rate-limited deployment answers 429 once its tokens-per-minute cap is
# reached; the OpenAI client retries only twice by default, the error then ends CUGA's turn and tau2 restarts the
# whole simulation — the long conversations most often, which biases a comparison. With 30 retries the client waits
# out about 8 minutes of rate limits (server retry-after, else backoff up to 8 s per attempt), inside the relay's
# wait for the next event (WorkerSpec.event_timeout).
HARNESS_MODEL_EXTRA = {"max_retries": 30}
MODEL_ROLES = ("planner", "chat", "final_answer", "code", "qa", "action")

# CUGA settings (env overrides, no code changes) every worker runs with: they keep the run faithful to the
# benchmark. The worker also inherits this process's environment, so other DYNACONF_* overrides reach CUGA too.
HARNESS_ENV = {
    # A tool call waits on tau2's orchestrator: never let CUGA time it out and retry it
    # (a retried write would run twice in the environment).
    "DYNACONF_ADVANCED_FEATURES__SANDBOX_EXECUTION_TIMEOUT": "300",
    "DYNACONF_ADVANCED_FEATURES__TOOL_CALL_TIMEOUT": "300",
    # The relay tools must run inside the worker process (local Python backend).
    "DYNACONF_ADVANCED_FEATURES__E2B_SANDBOX": "false",
    # One banking_knowledge KB search returns 12-25k characters; CUGA's 70k budget (settings.toml)
    # per batch of tool results truncates a 3-search batch. tau2's reference agent sees it all.
    "DYNACONF_ADVANCED_FEATURES__EXECUTION_OUTPUT_MAX_LENGTH": "200000",
    # Log-only argument check; on CUGA main it assumes pydantic args_schema and raises on the
    # JSON-schema dicts the relay tools carry (tau2's exact schemas). Diagnostic only.
    "DYNACONF_ADVANCED_FEATURES__CUGA_LITE_WARN_SUSPECT_ARGS": "false",
    "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "false",
    # Every simulation must start from nothing, as tau2's own agent does. CUGA main enables Evolve
    # by default (saves trajectories, injects guidelines and user facts learned from earlier
    # conversations); it only stays inert while no service instance ID is set. Off explicitly, so
    # no task can learn from another, and the prompt says memory is off instead of claiming it is on.
    "DYNACONF_EVOLVE__ENABLED": "false",
    # CUGA's LLM client gives up after 61 s by default; a long-context reasoning call can take
    # longer, and a CUGA error makes tau2 rerun the whole simulation.
    "CUGA_LLM_HTTP_TIMEOUT": "300",
    # HARNESS_MODEL_EXTRA as every role's extra_params, in Dynaconf's typed form ("@json <value>").
    **{
        f"DYNACONF_AGENT__{role.upper()}__MODEL__EXTRA_PARAMS": "@json " + json.dumps(HARNESS_MODEL_EXTRA)
        for role in MODEL_ROLES
    },
}

_EOF = object()

# The message that ends a simulation when CUGA asks for a tool call beyond its budget
# (WorkerSpec.max_tool_calls); tau2's stop token, as its own agents use it.
BUDGET_STOP = "###STOP### (tool-call budget reached)"


@dataclass(frozen=True)
class WorkerSpec:
    """How to start a CUGA worker (one per simulation)."""

    python: str
    env: dict[str, str]
    log_dir: Path
    workdir: Path
    init_timeout: float = 600.0
    # Longest wait for the worker's next event. One event can follow two rate-limited model calls (CUGA's
    # pre-execute check, then the call itself), each waiting out 429s for up to about 8 min.
    event_timeout: float = 1800.0
    script: Path = WORKER_SCRIPT
    sdk: dict[str, Any] = field(default_factory=dict)  # CugaAgent arguments from the configuration's [sdk]
    instruction: Optional[str] = None  # from the configuration's [prompt]; None = worker.AGENT_INSTRUCTION
    config_path: Optional[Path] = None  # where to write the configuration CUGA loaded (first worker)
    max_tool_calls: Optional[int] = None  # tool-call budget per simulation; None or 0 = no budget
    adapter: dict[str, Any] = field(default_factory=dict)  # the configuration's [adapter] features


class CugaRelayState(BaseModel):
    """Counters only; the conversation itself lives in tau2's trajectory and CUGA's thread."""

    user_turns: int = 0
    tool_calls: int = 0
    replies: int = 0
    stopped_at_budget: bool = False


@dataclass
class _Worker:
    proc: subprocess.Popen
    events: queue.Queue = field(default_factory=queue.Queue)
    log_path: Optional[Path] = None


class CugaRelayAgent(HalfDuplexAgent[CugaRelayState]):
    def __init__(
        self,
        tools: list[Tool],
        domain_policy: str,
        *,
        worker: WorkerSpec,
        llm: Optional[str] = None,
        llm_args: Optional[dict] = None,
        log_name: Optional[str] = None,
    ):
        super().__init__(tools=tools, domain_policy=domain_policy)
        self.llm = llm
        self.llm_args = dict(llm_args or {})
        self._spec = worker
        self._log_name = log_name
        self._session = uuid.uuid4().hex
        self._worker: Optional[_Worker] = None
        self._pending_call: Optional[str] = None
        self.seed: Optional[int] = None
        self.loaded_config: Optional[dict] = None  # what the worker reported CUGA loaded

    # ── tau2 HalfDuplexAgent API ─────────────────────────────────────────

    def get_init_state(self, message_history: Optional[list[Message]] = None) -> CugaRelayState:
        history = []
        for message in message_history or []:
            if isinstance(message, (AssistantMessage, UserMessage)) and not message.is_tool_call():
                history.append({"role": message.role, "content": message.content or ""})
            else:
                raise NotImplementedError(
                    f"{AGENT_NAME}: initial history with tool calls is not supported ({type(message).__name__})"
                )
        self._start_worker(history)
        return CugaRelayState()

    def generate_next_message(
        self, message: ValidAgentInputMessage, state: CugaRelayState
    ) -> tuple[AssistantMessage, CugaRelayState]:
        if isinstance(message, UserMessage):
            if self._pending_call is not None:
                raise P.ProtocolError(f"user message while tool call {self._pending_call} is pending")
            state.user_turns += 1
            self._send({"op": P.OP_USER, "content": message.content or ""})
        elif isinstance(message, ToolMessage):
            self._send_tool_result(message)
        elif isinstance(message, MultiToolMessage):
            for tool_message in message.tool_messages:
                self._send_tool_result(tool_message)
        else:
            raise P.ProtocolError(f"unexpected input message {type(message).__name__}")

        event = self._next_event(self._spec.event_timeout)
        kind = event.get("ev")
        if kind == P.EV_TOOL_CALL:
            budget = self._spec.max_tool_calls
            if budget and state.tool_calls >= budget:
                # The budget is spent: end the simulation instead of running the call. tau2 ends it
                # as AGENT_STOP and grades what was done so far, like any agent that stops.
                state.stopped_at_budget = True
                return AssistantMessage(
                    role="assistant", content=BUDGET_STOP, usage=event.get("usage")
                ), state
            self._pending_call = str(event["id"])
            state.tool_calls += 1
            call = ToolCall(
                id=self._pending_call,
                name=str(event["name"]),
                arguments=dict(event.get("arguments") or {}),
                requestor="assistant",
            )
            message = AssistantMessage(
                role="assistant", content=None, tool_calls=[call], usage=event.get("usage")
            )
            return message, state
        if kind == P.EV_REPLY:
            state.replies += 1
            message = AssistantMessage(
                role="assistant", content=str(event["content"]), usage=event.get("usage")
            )
            return message, state
        if kind == P.EV_ERROR:
            raise RuntimeError(f"{AGENT_NAME} worker error: {event.get('message')} (log: {self._log_hint()})")
        raise P.ProtocolError(f"unexpected worker event {event}")

    def stop(
        self, message: Optional[ValidAgentInputMessage] = None, state: Optional[CugaRelayState] = None
    ) -> None:
        self._shutdown()

    @classmethod
    def is_stop(cls, message: AssistantMessage) -> bool:
        """Only the relay's own budget stop ends a simulation from the agent side."""
        return getattr(message, "content", None) == BUDGET_STOP

    def set_seed(self, seed: int):
        # CUGA's sampling is configured by its model settings, not per call; recorded for the log.
        self.seed = seed

    # ── worker process ───────────────────────────────────────────────────

    def _start_worker(self, history: list[dict[str, str]]) -> None:
        self._shutdown()
        self._spec.log_dir.mkdir(parents=True, exist_ok=True)
        workdir = self._spec.workdir / self._session
        workdir.mkdir(parents=True, exist_ok=True)
        # CUGA keeps its policy store (and other SQLite state) under CUGA_DBS_DIR, by default inside
        # the CUGA checkout and shared by every process. One per simulation: nothing carries over
        # between simulations, and concurrent simulations never share a file.
        env = {**self._spec.env, "CUGA_DBS_DIR": str(workdir / "dbs")}
        (workdir / "dbs").mkdir(exist_ok=True)
        log_path = self._spec.log_dir / f"{self._log_name or 'sim'}.{self._session[:8]}.log"
        log = open(log_path, "ab")  # the child inherits it; ours is closed right after spawn
        try:
            proc = subprocess.Popen(  # noqa: S603 — fixed interpreter + our own script
                [self._spec.python, "-u", str(self._spec.script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                cwd=workdir,
                env=env,
            )
        finally:
            log.close()
        worker = _Worker(proc=proc, log_path=log_path)
        threading.Thread(target=self._pump, args=(worker,), daemon=True, name="cuga-events").start()
        self._worker = worker
        self._send(
            {
                "op": P.OP_INIT,
                "version": P.PROTOCOL_VERSION,
                "session": self._session,
                "policy": self.domain_policy,
                "tools": [tool.openai_schema for tool in self.tools],
                "history": history,
                "sdk": self._spec.sdk,
                "instruction": self._spec.instruction,
                "adapter": self._spec.adapter,
            }
        )
        ready = self._next_event(self._spec.init_timeout)
        if ready.get("ev") != P.EV_READY:
            raise RuntimeError(f"{AGENT_NAME} worker failed to start: {ready} (log: {self._log_hint()})")
        missing = {tool.name for tool in self.tools} - set(ready.get("tools") or [])
        if missing:
            raise RuntimeError(f"{AGENT_NAME} worker did not bind tools {sorted(missing)}")
        self.loaded_config = ready.get("config")
        path = self._spec.config_path
        if path is not None and self.loaded_config and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self.loaded_config, indent=2, ensure_ascii=False, default=str) + "\n")

    @staticmethod
    def _pump(worker: _Worker) -> None:
        if worker.proc.stdout is None:
            raise RuntimeError("worker stdout is not a pipe")
        for raw in worker.proc.stdout:
            if raw.strip():
                try:
                    worker.events.put(P.decode(raw))
                except P.ProtocolError as exc:
                    worker.events.put({"ev": P.EV_ERROR, "message": str(exc)})
        worker.events.put(_EOF)

    def _send(self, message: dict[str, Any]) -> None:
        worker = self._require_worker()
        if worker.proc.stdin is None:
            raise RuntimeError("worker stdin is not a pipe")
        try:
            worker.proc.stdin.write(P.encode(message).encode("utf-8"))
            worker.proc.stdin.flush()
        except BrokenPipeError as exc:
            raise RuntimeError(f"{AGENT_NAME} worker is gone (log: {self._log_hint()})") from exc

    def _send_tool_result(self, message: ToolMessage) -> None:
        if message.id != self._pending_call:
            raise P.ProtocolError(
                f"tool result {message.id} does not answer pending call {self._pending_call}"
            )
        self._pending_call = None
        self._send(
            {
                "op": P.OP_TOOL_RESULT,
                "id": message.id,
                "content": message.content or "",
                "error": message.error,
            }
        )

    def _next_event(self, timeout: float) -> dict[str, Any]:
        worker = self._require_worker()
        try:
            event = worker.events.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(
                f"{AGENT_NAME} worker sent nothing for {timeout:.0f}s (log: {self._log_hint()})"
            ) from exc
        if event is _EOF:
            code = worker.proc.wait(timeout=30)
            raise RuntimeError(f"{AGENT_NAME} worker exited with code {code} (log: {self._log_hint()})")
        return event

    def _require_worker(self) -> _Worker:
        if self._worker is None:
            raise RuntimeError(f"{AGENT_NAME} worker is not running; get_init_state() starts it")
        return self._worker

    def _log_hint(self) -> str:
        return str(self._worker.log_path) if self._worker and self._worker.log_path else "?"

    def _shutdown(self) -> None:
        worker, self._worker = self._worker, None
        self._pending_call = None
        if worker is None:
            return
        proc = worker.proc
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write(P.encode({"op": P.OP_SHUTDOWN}).encode("utf-8"))
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=20)
        except Exception:
            proc.kill()
            proc.wait(timeout=10)

    def __del__(self):
        with contextlib.suppress(Exception):
            self._shutdown()


def make_agent_factory(spec: WorkerSpec):
    """A tau2 agent factory: ``factory(tools, domain_policy, **kwargs) -> agent``."""

    def create_cuga_fc_agent(tools, domain_policy, **kwargs):
        task = kwargs.get("task")
        return CugaRelayAgent(
            tools=tools,
            domain_policy=domain_policy,
            worker=spec,
            llm=kwargs.get("llm"),
            llm_args=kwargs.get("llm_args"),
            log_name=f"task_{task.id}" if task is not None else None,
        )

    return create_cuga_fc_agent


def worker_env(base: dict[str, str], overrides: dict[str, str]) -> dict[str, str]:
    """The worker's environment: the parent's, minus tau2's interpreter settings, plus ``overrides``."""
    env = {k: v for k, v in base.items() if k not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}}
    env.update(overrides)
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


__all__ = [
    "AGENT_NAME",
    "BUDGET_STOP",
    "HARNESS_ENV",
    "HARNESS_MODEL_EXTRA",
    "CugaRelayAgent",
    "CugaRelayState",
    "WorkerSpec",
    "make_agent_factory",
    "worker_env",
]
