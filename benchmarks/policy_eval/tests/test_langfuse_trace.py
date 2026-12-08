"""``run.py --langfuse``: the policy audit of a task goes to its trace, one event per line (``audit_to_trace``)."""

import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

pytestmark = pytest.mark.regression  # CI runs "sanity or regression"

BENCHMARKS = Path(__file__).resolve().parents[2]
if str(BENCHMARKS) not in sys.path:
    sys.path.insert(0, str(BENCHMARKS))

from policy_eval.harness import langfuse_trace as lt  # noqa: E402

ALLOW = {
    "time": "2026-01-01T00:00:00.000Z",
    "component": "rules",
    "task": "t1",
    "hook": "before_tool_call",
    "tool": "send_letter",
    "rule_id": "r_1",
    "class": "hard",
    "level": "deny",
    "checker": "code",
    "verdict": "allow",
    "evidence": "status allowed",
    "source": "§2",
    "package_version": "",
}
FAILED = {
    **ALLOW,
    "component": "verifier",
    "hook": "",
    "tool": "",
    "rule_id": "model_call",
    "checker": "model",
    "verdict": "error",
    "evidence": "verify_write: TimeoutError: no answer",
    "class": "",
    "level": "",
    "source": "",
}


class Audit:
    """The part of polisys's AuditLog that the harness uses."""

    def __init__(self, lines: List[Dict[str, str]] = ()):
        self.lines, self.listeners = list(lines), []

    def add_listener(self, fn: Any) -> None:
        self.listeners.append(fn)

    def write(self, line: Dict[str, str]) -> None:
        self.lines.append(line)
        for fn in self.listeners:
            fn(dict(line))


class Client:
    def __init__(self, trace_id: Any = "trace-1", fail: bool = False):
        self.trace_id, self.fail, self.events = trace_id, fail, []

    def get_current_trace_id(self) -> Any:
        return self.trace_id

    def get_current_observation_id(self) -> Any:
        return "root-span"

    def create_event(self, **kw: Any) -> None:
        if self.fail:
            raise RuntimeError("langfuse is down")
        self.events.append(kw)


def test_an_audit_line_is_an_event_named_by_component_and_verdict_with_empty_fields_left_out():
    ev = lt.event_of(ALLOW)
    assert ev["name"] == "policy/rules: allow"
    assert ev["input"] == {
        "hook": "before_tool_call",
        "tool": "send_letter",
        "rule_id": "r_1",
        "class": "hard",
        "level": "deny",
        "checker": "code",
        "source": "§2",
    }
    assert ev["output"] == {"verdict": "allow", "evidence": "status allowed"}
    assert "package_version" not in ev["metadata"] and ev["metadata"]["task"] == "t1"
    assert ev["level"] is None and ev["status_message"] is None


def test_a_check_that_could_not_be_made_is_an_error_event_with_its_reason():
    ev = lt.event_of(FAILED)
    assert ev["name"] == "policy/verifier: error" and ev["level"] == "ERROR"
    assert ev["status_message"] == "verify_write: TimeoutError: no answer"
    assert ev["input"] == {"rule_id": "model_call", "checker": "model"}


def test_lines_written_before_and_after_go_to_the_trace_in_order_under_the_current_observation():
    audit, client = Audit([ALLOW]), Client()
    assert lt.audit_to_trace(SimpleNamespace(audit=audit), client=client, in_span=lambda: True) == 1
    audit.write(FAILED)
    assert [e["name"] for e in client.events] == ["policy/rules: allow", "policy/verifier: error"]


def test_a_decision_made_where_no_observation_is_current_goes_under_the_root_of_the_task():
    audit, client, state = Audit(), Client(), {"root": False}
    seen: List[bool] = []
    client.create_event = lambda **kw: seen.append(
        state["root"]
    )  # was the root's context current for the event?

    @contextmanager
    def under_root():
        state["root"] = True
        try:
            yield
        finally:
            state["root"] = False

    here = {"span": False}
    lt.audit_to_trace(
        SimpleNamespace(audit=audit), client=client, in_span=lambda: here["span"], under_root=under_root
    )
    audit.write(
        ALLOW
    )  # no observation is current: the root's context is restored for the event, and left again
    here["span"] = True
    audit.write(ALLOW)  # an observation is current: the event goes under it as it is
    assert seen == [True, False] and state["root"] is False


def test_nothing_is_sent_without_langfuse_without_a_policy_or_without_an_open_trace(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    audit = Audit([ALLOW])
    assert lt.audit_to_trace(SimpleNamespace(audit=audit)) == 0 and not audit.listeners  # no --langfuse
    assert lt.audit_to_trace(SimpleNamespace(audit=None), client=Client()) == 0  # a baseline run
    assert lt.audit_to_trace(SimpleNamespace(), client=Client()) == 0
    client = Client(trace_id=None)
    assert (
        lt.audit_to_trace(SimpleNamespace(audit=audit), client=client) == 0
    )  # an event would start its own trace
    assert not audit.listeners and not client.events


def test_an_older_polisys_with_no_listener_is_said_once_and_the_run_goes_on(capsys):
    old = SimpleNamespace(lines=[ALLOW])
    assert lt.audit_to_trace(SimpleNamespace(audit=old), client=Client()) == 0
    assert "no audit listener" in capsys.readouterr().out


def test_a_trace_that_fails_never_fails_a_decision_and_says_so_once(capsys):
    audit = Audit()
    lt.audit_to_trace(SimpleNamespace(audit=audit), client=Client(fail=True), in_span=lambda: True)
    audit.write(ALLOW)
    audit.write(FAILED)
    assert capsys.readouterr().out.count("was not traced") == 1 and len(audit.lines) == 2


# -- the model calls of the policy layer ------------------------------------------------------------------------------

START = {
    "model": "m/small",
    "component": "verifier",
    "system": "the rules",
    "user": "the write",
    "temperature": 0,
    "max_tokens": None,
}
END = {"answer": '{"ok": true}', "error": None, "input_tokens": 11, "output_tokens": 3, "ms": 40}


class Llm:
    """The part of polisys's llm.py that the harness uses."""

    def __init__(self):
        self.observers = []

    def observe_calls(self, observer):
        self.observers.append(observer)

    def call(self, start, end):
        for done in [o(dict(start)) for o in self.observers]:
            done(dict(end))


class Obs:
    def __init__(self, log, kw):
        self.log = log
        log.append(("start", kw))

    def update(self, **kw):
        self.log.append(("update", kw))

    def end(self):
        self.log.append(("end", {}))


class GenClient(Client):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.log = []

    def start_observation(self, **kw):
        return Obs(self.log, kw)


def test_a_model_call_is_a_generation_named_by_its_component_with_prompt_answer_and_tokens():
    llm, client = Llm(), GenClient()
    assert lt.models_to_trace(llm=llm, client=client, in_span=lambda: True) is True
    llm.call(START, END)
    (_, start), (_, update), last = client.log
    assert (
        start["name"] == "policy model: verifier"
        and start["as_type"] == "generation"
        and start["model"] == "m/small"
    )
    assert start["input"] == [
        {"role": "system", "content": "the rules"},
        {"role": "user", "content": "the write"},
    ]
    assert start["model_parameters"] == {"temperature": 0}  # a parameter that is not set is left out
    assert update == {
        "output": '{"ok": true}',
        "usage_details": {"input": 11, "output": 3},
        "level": None,
        "status_message": None,
    }
    assert last == ("end", {})


def test_a_model_call_that_failed_is_an_error_generation_and_a_model_nobody_named_is_unnamed():
    llm, client = Llm(), GenClient()
    lt.models_to_trace(llm=llm, client=client, in_span=lambda: True)
    llm.call({**START, "component": None}, {**END, "answer": "", "error": "NotFoundError: no such model"})
    assert client.log[0][1]["name"] == "policy model: unnamed"
    assert (
        client.log[1][1]["level"] == "ERROR"
        and client.log[1][1]["status_message"] == "NotFoundError: no such model"
    )
    assert client.log[2] == ("end", {})  # a failed call is ended too


def test_a_model_call_made_where_no_observation_is_current_starts_under_the_root_of_the_task():
    llm, client, state = Llm(), GenClient(), {"root": False}
    seen: List[bool] = []
    client.start_observation = lambda **kw: seen.append(state["root"]) or Obs(client.log, kw)

    @contextmanager
    def under_root():
        state["root"] = True
        try:
            yield
        finally:
            state["root"] = False

    lt.models_to_trace(llm=llm, client=client, in_span=lambda: False, under_root=under_root)
    llm.call(START, END)
    assert seen == [True] and state["root"] is False


def test_model_calls_are_not_watched_without_langfuse_without_an_open_trace_or_with_an_older_polisys(
    monkeypatch, capsys
):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    llm = Llm()
    assert lt.models_to_trace(llm=llm) is False  # no --langfuse
    assert (
        lt.models_to_trace(llm=llm, client=GenClient(trace_id=None)) is False
    )  # it would start a trace of its own
    assert not llm.observers
    assert lt.models_to_trace(llm=SimpleNamespace(), client=GenClient()) is False
    assert "no observe_calls" in capsys.readouterr().out
