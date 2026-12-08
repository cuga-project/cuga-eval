"""enterpriseops_gym/simple_agent.py offline: the graph with a fake model and a fake environment, and the arm record."""

import argparse
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

pytestmark = pytest.mark.regression  # CI runs "sanity or regression"

EOG = Path(__file__).resolve().parents[2] / "enterpriseops_gym"
AUDIT_MARK = "AUDIT-TURN-7f3a {ledger}"


def _agent():
    spec = importlib.util.spec_from_file_location("eog_simple_agent", EOG / "simple_agent.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = (
        module  # LangGraph resolves the type hints of State through the module's namespace
    )
    spec.loader.exec_module(module)
    return module


class FakeModel:
    """Replies from a list; when the list is used up, repeats the last reply."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), 0

    def bind_tools(self, tools):
        self.tools = tools
        return self

    async def ainvoke(self, messages):
        self.seen = messages
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        return reply.model_copy(
            update={"id": f"reply-{self.calls}"}
        )  # a new message each time, as a model gives


class FakeEnv:
    specs = [{"name": "create_item", "description": "", "inputSchema": {"type": "object", "properties": {}}}]

    def __init__(self):
        self.called = []

    async def call(self, name, args):
        self.called.append((name, args))
        return {"ok": True}


def _call(name="create_item", call_id="c1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": {"a": 1}, "id": call_id}])


def _run(agent, model, audit_text, env=None):
    env = env or FakeEnv()
    graph = agent.build_graph(model, env, [], audit_text)
    start = {"messages": [HumanMessage("do it")], "audited": audit_text is None, "turns": 0}
    state = asyncio.run(graph.ainvoke(start, {"recursion_limit": 4 * agent.MAX_TURNS}))
    return state, env


def _audits(state):
    return [m for m in state["messages"] if isinstance(m, HumanMessage) and "AUDIT-TURN-7f3a" in m.content]


def test_audit_turn_comes_once_and_lists_the_writes():
    agent = _agent()
    model = FakeModel([_call(), AIMessage(content="done"), AIMessage(content="checked")])
    state, env = _run(agent, model, AUDIT_MARK)
    assert len(_audits(state)) == 1
    assert "create_item" in _audits(state)[0].content
    assert model.calls == 3 and env.called == [("create_item", {"a": 1})]


def test_without_audit_text_there_is_no_audit_turn():
    agent = _agent()
    model = FakeModel([_call(), AIMessage(content="done")])
    state, _ = _run(agent, model, None)
    assert not _audits(state) and model.calls == 2


def test_loop_stops_at_the_turn_limit():
    agent = _agent()
    model = FakeModel([_call()])  # asks for a tool for ever
    state, _ = _run(agent, model, AUDIT_MARK)
    assert state["turns"] == agent.MAX_TURNS and not _audits(state)


def test_malformed_tool_call_gets_an_error_message_and_the_task_goes_on():
    agent = _agent()
    bad = AIMessage(
        content="",
        invalid_tool_calls=[{"name": "create_item", "args": "{broken", "id": "x1", "error": "bad json"}],
    )
    model = FakeModel([bad, AIMessage(content="done")])
    state, env = _run(agent, model, None)
    answers = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in answers] == ["x1"] and "not valid JSON" in answers[0].content
    assert env.called == [] and model.calls == 2


def test_read_tools_are_not_listed_as_writes():
    agent = _agent()
    reads = [
        "get_user",
        "average_target_mins_per_priority",
        "total_sum_of_max_cases",
        "ended_warranties_count",
    ]
    assert all(agent.READ_TOOL.search(name) for name in reads)
    assert not any(
        agent.READ_TOOL.search(name) for name in ["create_item", "update_item", "send_notification"]
    )


def test_rules_and_audit_files_exist_and_are_off_by_default():
    agent = _agent()
    assert agent.RULES_FILE.read_text().strip() and "{ledger}" in agent.AUDIT_FILE.read_text()
    args = argparse.Namespace(model="m", tools="all", rules=False, audit=False)
    assert agent.arm_of(args)["rules"] is False and agent.arm_of(args)["audit"] is False


def test_a_finished_result_of_another_arm_is_not_reused(tmp_path, monkeypatch):
    agent = _agent()
    monkeypatch.setitem(sys.modules, "eog_env", argparse.Namespace(EOGTask=None, load_task=None))
    args = argparse.Namespace(model="m", tools="all", rules=True, audit=True)
    stored = dict(agent.arm_of(args), rules=False)
    (tmp_path / "t1.json").write_text(json.dumps({"task": "t1", "passed": True, "arm": stored}))
    with pytest.raises(SystemExit, match="other settings"):
        asyncio.run(agent.run_task("t1", args, tmp_path))
    (tmp_path / "t1.json").write_text(json.dumps({"task": "t1", "passed": True, "arm": agent.arm_of(args)}))
    assert asyncio.run(agent.run_task("t1", args, tmp_path))["passed"] is True
