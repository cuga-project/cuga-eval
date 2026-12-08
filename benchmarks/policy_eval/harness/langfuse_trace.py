"""Langfuse trace of one harness task (``run.py --langfuse``).

The parent passes the keys of the local Langfuse (``LANGFUSE_ENV_FILE``, default ``~/dev/langfuse-latest/cuga.env``) to
each child; without ``--langfuse`` the child gets no ``LANGFUSE_`` variable and nothing is traced. The child opens one
root observation per task, named ``<benchmark>/<task>``, with the run, profile, trial, model and policy version as
metadata and tags. The CUGA SDK nests its own run (LLM calls, tool calls) under it, and the grade is added as the trace
scores ``strict`` and ``partial`` so failing traces can be filtered.

The decisions of the policy layer are added as events (``audit_to_trace``): one event for each line of the run's
``audit.jsonl``, named ``policy/<component>: <verdict>``, with the rule, the hook and the tool as its input and the verdict
and the evidence as its output. A check that could not be made (verdict ``error``: a failed model call, a failed hook) has
the level ERROR. This needs a polisys whose audit has ``add_listener``; with an older snapshot the events are left out and
the run says so.

The model calls of the policy layer are added as generations (``models_to_trace``): one for each call of a client of
polisys's ``llm.py`` (the verifier, the gate, the router, the notes, a final review), named ``policy model: <component>``,
with the system and user text as its input, the answer as its output, the tokens and the time. A call that failed has the
level ERROR and its error. This needs a polisys with ``llm.observe_calls``; with an older snapshot they are left out and
the run says so. The prompt of a policy model holds policy text and task data: it is sent only with ``--langfuse``.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

DEFAULT_ENV_FILE = Path.home() / "dev/langfuse-latest/cuga.env"


def env_for_child() -> Dict[str, str]:
    """The Langfuse variables for a traced child (keys, host, and the CUGA switch)."""
    from dotenv import dotenv_values

    path = Path(os.environ.get("LANGFUSE_ENV_FILE") or DEFAULT_ENV_FILE)
    if not path.is_file():
        raise SystemExit(f"--langfuse: no Langfuse env file at {path} (set LANGFUSE_ENV_FILE)")
    values = {k: v for k, v in dotenv_values(path).items() if v}
    values.setdefault("DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING", "true")
    return values


EVENT_INPUT = (
    "hook",
    "tool",
    "rule_id",
    "class",
    "level",
    "checker",
    "source",
)  # fields of an audit line: what was checked


def event_of(line: Dict[str, str]) -> Dict[str, Any]:
    """The Langfuse event of one audit line. Empty fields are left out; the whole line is in the metadata."""
    verdict = line.get("verdict") or ""
    failed = verdict == "error"  # the audit's word for a check that could not be made
    return {
        "name": f"policy/{line.get('component') or 'unknown'}: {verdict or 'no verdict'}",
        "input": {k: line[k] for k in EVENT_INPUT if line.get(k)},
        "output": {"verdict": verdict, "evidence": line.get("evidence") or ""},
        "metadata": {k: v for k, v in line.items() if v},
        "level": "ERROR" if failed else None,
        "status_message": (line.get("evidence") or "")[:300] if failed else None,
    }


def _in_span() -> bool:
    from opentelemetry.trace import get_current_span

    return get_current_span().get_span_context().is_valid


def _root_context() -> Callable[[], Any]:
    """A context manager that makes the context of the caller (the task's root observation, with the name, tags and session
    of the trace) current again, for a decision made where it was lost."""
    from opentelemetry import context as otel

    saved = otel.get_current()

    @contextmanager
    def under_root() -> Iterator[None]:
        token = otel.attach(saved)
        try:
            yield
        finally:
            otel.detach(token)

    return under_root


def audit_to_trace(parts: Any, client: Any = None, in_span: Any = None, under_root: Any = None) -> int:
    """Send each line of the policy audit to the task's trace as an event: the lines that building the runtime wrote, and
    every later one as it is written. Returns the number of lines sent now; 0 when nothing is traced (no ``--langfuse``, a
    run with no policy, a polisys with no audit listener). Call it inside ``task_trace``, after ``build_runtime``.

    An event goes under the observation that is current where the decision is made. A decision made where no observation
    is current (a thread that did not get the context) goes under the task's root, not into a trace of its own.
    ``client``, ``in_span`` and ``under_root`` are for tests."""
    if client is None and not os.environ.get("LANGFUSE_PUBLIC_KEY"):
        return 0
    audit = getattr(parts, "audit", None)
    if audit is None:
        return 0
    if not hasattr(audit, "add_listener"):
        print(
            "langfuse: this polisys has no audit listener, so policy decisions are not in the trace",
            flush=True,
        )
        return 0
    try:
        if client is None:
            from langfuse import get_client

            client = get_client()
        in_span = in_span or _in_span
        if not client.get_current_trace_id():
            return 0  # no task trace is open: an event would start a trace of its own
        under_root = under_root or _root_context()
    except Exception as exc:  # noqa: BLE001 - tracing never changes a run
        print(f"langfuse: policy decisions not traced: {exc}", flush=True)
        return 0
    warned: list = []

    def send(line: Dict[str, str]) -> None:
        try:
            if in_span():
                client.create_event(**event_of(line))
            else:
                with under_root():
                    client.create_event(**event_of(line))
        except Exception as exc:  # noqa: BLE001
            if not warned:
                warned.append(1)
                print(f"langfuse: a policy decision was not traced: {exc}", flush=True)

    before = [dict(x) for x in list(getattr(audit, "lines", []))]
    audit.add_listener(send)
    for line in before:
        send(line)
    return len(before)


def generation_start(start: Dict[str, Any]) -> Dict[str, Any]:
    """The Langfuse generation of a policy model call that starts (``llm.observe_calls``)."""
    component = start.get("component") or "unnamed"
    parameters = {k: start[k] for k in ("temperature", "max_tokens") if start.get(k) is not None}
    return {
        "name": f"policy model: {component}",
        "as_type": "generation",
        "model": start.get("model"),
        "input": [
            {"role": "system", "content": start.get("system") or ""},
            {"role": "user", "content": start.get("user") or ""},
        ],
        "model_parameters": parameters,
        "metadata": {"component": component},
    }


def generation_end(end: Dict[str, Any]) -> Dict[str, Any]:
    """What the end of the call adds to its generation."""
    error = end.get("error")
    return {
        "output": end.get("answer") or "",
        "usage_details": {"input": end.get("input_tokens") or 0, "output": end.get("output_tokens") or 0},
        "level": "ERROR" if error else None,
        "status_message": str(error)[:300] if error else None,
    }


def models_to_trace(llm: Any = None, client: Any = None, in_span: Any = None, under_root: Any = None) -> bool:
    """Send each model call of the policy layer to the task's trace as a generation, from now on. True when the calls are
    watched; False when nothing is traced (no ``--langfuse``, no open task trace, a polisys with no ``observe_calls``).
    Call it inside ``task_trace``, before ``build_runtime``: a component may call its model while the runtime is built.

    A generation goes under the observation that is current where the call is made, or under the task's root where none
    is (as the events of ``audit_to_trace``). ``llm`` (the module), ``client``, ``in_span`` and ``under_root`` are for
    tests."""
    if client is None and not os.environ.get("LANGFUSE_PUBLIC_KEY"):
        return False
    try:
        if llm is None:
            from cuga.policy_layer import llm  # polisys under the name the snapshot gives it
        if not hasattr(llm, "observe_calls"):
            print(
                "langfuse: this polisys has no observe_calls, so policy model calls are not in the trace",
                flush=True,
            )
            return False
        if client is None:
            from langfuse import get_client

            client = get_client()
        in_span = in_span or _in_span
        if not client.get_current_trace_id():
            return False  # no task trace is open: a generation would start a trace of its own
        under_root = under_root or _root_context()
    except Exception as exc:  # noqa: BLE001 - tracing never changes a run
        print(f"langfuse: policy model calls not traced: {exc}", flush=True)
        return False

    def observer(start: Dict[str, Any]) -> Any:
        if in_span():
            obs = client.start_observation(**generation_start(start))
        else:
            with under_root():
                obs = client.start_observation(**generation_start(start))

        def ended(end: Dict[str, Any]) -> None:
            try:
                obs.update(**generation_end(end))
            finally:
                obs.end()

        return ended

    llm.observe_calls(observer)  # polisys warns once about an observer that raises, and the call goes on
    return True


class TaskTrace:
    def __init__(self, span: Any = None):
        self.span = span

    def finish(self, result: Any) -> None:
        if self.span is None:
            return
        try:
            score = result.score
            as_dict = score.to_dict() if hasattr(score, "to_dict") else score
            self.span.update(
                output={"error": result.error, "score": as_dict},
                level="ERROR" if result.error else None,
                status_message=result.error,
            )
            if score is not None:
                primary = getattr(score, "passed", None)
                partial = getattr(score, "partial", None)
                if primary is not None:
                    self.span.score_trace(name="strict", value=1.0 if primary else 0.0)
                if partial is not None:
                    self.span.score_trace(name="partial", value=float(partial))
        except Exception as exc:  # noqa: BLE001 - tracing never changes a result
            print(f"langfuse: task result not recorded: {exc}", flush=True)


@contextmanager
def task_trace(benchmark: str, task: str, meta: Dict[str, Optional[str]]) -> Iterator[TaskTrace]:
    if not os.environ.get("LANGFUSE_PUBLIC_KEY"):
        yield TaskTrace()
        return
    try:
        from langfuse import get_client, propagate_attributes

        client = get_client()
        attrs = propagate_attributes(
            session_id=meta.get("run"),
            tags=[t for t in (benchmark, meta.get("run"), meta.get("profile")) if t],
            metadata={k: str(v)[:200] for k, v in meta.items() if v is not None},
            trace_name=f"{benchmark}/{task}",
        )
        span_cm = client.start_as_current_observation(
            name=f"{benchmark}/{task}", as_type="span", input={"task": task}
        )
    except Exception as exc:  # noqa: BLE001
        print(f"langfuse: task trace not started: {exc}", flush=True)
        yield TaskTrace()
        return
    with attrs, span_cm as span:
        try:
            yield TaskTrace(span)
        finally:
            try:
                client.flush()
            except Exception:  # noqa: BLE001, S110 - a failed trace flush must not fail the run
                pass
