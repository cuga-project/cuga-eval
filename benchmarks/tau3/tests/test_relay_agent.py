"""The tau2-side relay against a protocol-only fake worker (needs tau2, not CUGA)."""

import json
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("tau2")

from cuga_tau3 import protocol as P  # noqa: E402
from cuga_tau3.relay_agent import CugaRelayAgent, WorkerSpec, worker_env  # noqa: E402
from tau2.data_model.message import AssistantMessage, ToolMessage, UserMessage  # noqa: E402
from tau2.environment.tool import as_tool  # noqa: E402

pytestmark = pytest.mark.sanity

FAKE_WORKER = Path(__file__).resolve().with_name("fake_worker.py")


def lookup(x: int) -> str:
    """Look a record up.

    Args:
        x: The record number.
    """
    return str(x)


@pytest.fixture
def agent(tmp_path):
    spec = WorkerSpec(
        python=sys.executable,
        env=worker_env(dict(os.environ), {}),
        log_dir=tmp_path / "logs",
        workdir=tmp_path / "work",
        init_timeout=60,
        event_timeout=60,
        script=FAKE_WORKER,
    )
    relay = CugaRelayAgent(tools=[as_tool(lookup)], domain_policy="policy", worker=spec, log_name="task_t")
    yield relay
    relay.stop()


def _greeting():
    return AssistantMessage(role="assistant", content="Hi! How can I help you today?")


def test_tool_call_round_trip_through_the_orchestrator_shape(agent):
    state = agent.get_init_state(message_history=[_greeting()])
    call_msg, state = agent.generate_next_message(UserMessage(role="user", content="hello"), state)
    assert call_msg.content is None and len(call_msg.tool_calls) == 1
    call = call_msg.tool_calls[0]
    assert (call.id, call.name, call.arguments, call.requestor) == (
        "call_x_1",
        "lookup",
        {"x": 1},
        "assistant",
    )
    call_msg.validate()

    result = ToolMessage(id=call.id, role="tool", content="42", requestor="assistant")
    reply, state = agent.generate_next_message(result, state)
    assert reply.content == "tool said: 42 (error=False)" and not reply.is_tool_call()
    assert (state.user_turns, state.tool_calls, state.replies) == (1, 1, 1)
    assert list((agent._spec.log_dir).glob("task_t.*.log"))


def test_worker_error_raises_so_tau2_retries_the_task(agent):
    state = agent.get_init_state(message_history=[_greeting()])
    with pytest.raises(RuntimeError, match="boom"):
        agent.generate_next_message(UserMessage(role="user", content="fail"), state)


def test_worker_crash_is_reported_with_exit_code(agent):
    state = agent.get_init_state(message_history=[_greeting()])
    with pytest.raises(RuntimeError, match="exited with code 3"):
        agent.generate_next_message(UserMessage(role="user", content="crash"), state)


def test_tool_result_for_another_call_is_rejected(agent):
    state = agent.get_init_state(message_history=[_greeting()])
    agent.generate_next_message(UserMessage(role="user", content="hello"), state)
    stray = ToolMessage(id="call_other", role="tool", content="?", requestor="assistant")
    with pytest.raises(P.ProtocolError):
        agent.generate_next_message(stray, state)


def test_stop_ends_the_worker(agent):
    agent.get_init_state(message_history=[_greeting()])
    proc = agent._worker.proc
    agent.stop()
    assert proc.poll() is not None


def test_the_configuration_reaches_the_worker_and_usage_reaches_tau2(tmp_path):
    spec = WorkerSpec(
        python=sys.executable,
        env=worker_env(dict(os.environ), {}),
        log_dir=tmp_path / "logs",
        workdir=tmp_path / "work",
        init_timeout=60,
        event_timeout=60,
        script=FAKE_WORKER,
        sdk={"execution_mode": "function_calling", "enable_knowledge": False},
        instruction="instruction-marker-5c1e",
        adapter={"calculator": {}},
        config_path=tmp_path / "run" / "cuga_config.json",
    )
    relay = CugaRelayAgent(tools=[as_tool(lookup)], domain_policy="policy", worker=spec, log_name="task_t")
    try:
        state = relay.get_init_state(message_history=[_greeting()])
        loaded = json.loads(spec.config_path.read_text())
        assert loaded["sdk"] == {"execution_mode": "function_calling", "enable_knowledge": False}
        assert loaded["instruction"] == "instruction-marker-5c1e"
        assert loaded["adapter"] == {"calculator": {}}
        # each simulation gets its own CUGA storage directory, inside its own workdir
        assert Path(loaded["dbs"]).parent.parent == spec.workdir and Path(loaded["dbs"]).is_dir()

        call_msg, state = relay.generate_next_message(UserMessage(role="user", content="hello"), state)
        assert call_msg.usage == {"prompt_tokens": 10, "completion_tokens": 2}
        result = ToolMessage(id=call_msg.tool_calls[0].id, role="tool", content="42", requestor="assistant")
        reply, state = relay.generate_next_message(result, state)
        assert reply.usage == {"prompt_tokens": 20, "completion_tokens": 3}
    finally:
        relay.stop()


def test_tool_call_budget_ends_the_simulation_as_an_agent_stop(tmp_path):
    spec = WorkerSpec(
        python=sys.executable,
        env=worker_env(dict(os.environ), {}),
        log_dir=tmp_path / "logs",
        workdir=tmp_path / "work",
        init_timeout=60,
        event_timeout=60,
        script=FAKE_WORKER,
        max_tool_calls=1,
    )
    relay = CugaRelayAgent(tools=[as_tool(lookup)], domain_policy="policy", worker=spec, log_name="task_t")
    try:
        state = relay.get_init_state(message_history=[_greeting()])
        first, state = relay.generate_next_message(UserMessage(role="user", content="twice"), state)
        assert first.is_tool_call() and not CugaRelayAgent.is_stop(first)
        result = ToolMessage(id=first.tool_calls[0].id, role="tool", content="1", requestor="assistant")
        stop, state = relay.generate_next_message(result, state)
        # the second call is over budget: it is not run, the simulation ends instead
        assert not stop.is_tool_call() and CugaRelayAgent.is_stop(stop)
        assert state.stopped_at_budget and state.tool_calls == 1
        assert stop.usage == {"prompt_tokens": 30, "completion_tokens": 4}
        stop.validate()
    finally:
        relay.stop()


def test_a_reply_is_never_a_stop():
    reply = AssistantMessage(role="assistant", content="###STOP### is how I end, said the model")
    assert not CugaRelayAgent.is_stop(reply)
