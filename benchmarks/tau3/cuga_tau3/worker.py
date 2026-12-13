"""CUGA worker: one process per tau2 simulation, running CugaAgent (SDK) in function-calling mode.

Started by the relay agent (``relay_agent.py``) with the CUGA environment's interpreter::

    <cuga-venv>/bin/python -u benchmarks/tau3/cuga_tau3/worker.py

It speaks the JSON-lines protocol in ``protocol.py`` on stdin/stdout. Every tau2 tool is
bound to CUGA as a native function (same name, description and JSON parameter schema as
tau2 sends to its own reference agent). Calling one does not execute anything here: the
call is handed to the relay, tau2's orchestrator runs it in the environment (so it lands in
the trajectory the evaluator replays), and the tool returns tau2's result text verbatim.

The configuration's ``[adapter]`` features (``cuga_config.toml``) also run here: the local tools
``calculate``, ``compare_options`` and ``check_limit`` answer in the worker, so tau2 never sees their calls (each
call and its full answer go to the simulation's ``*.local_tools.jsonl`` next to its log);
``omit_optional_text`` leaves optional free-text arguments out of a call before tau2 receives it.

A turn that fails because CUGA's model endpoint does not answer (``endpoint_failure``) raises, and tau2 runs the
simulation again. Any other failure of a turn is the agent's: CUGA's error text, or a fixed one when CUGA has none,
goes to the customer as CUGA's reply, and tau2 grades the conversation as it grades any other.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import re
import sys
import threading
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cuga_tau3 import (
    calculator,  # noqa: E402
    comparison,  # noqa: E402
    limits,  # noqa: E402
    optional_text,  # noqa: E402
)
from cuga_tau3 import protocol as P  # noqa: E402
from cuga_tau3.quotes import quoted_in  # noqa: E402

# Kept close to tau2's reference agent instruction (tau2/agent/llm_agent.py, AGENT_INSTRUCTION);
# the one addition says how a CUGA turn maps onto the conversation.
AGENT_INSTRUCTION = """\
You are a customer service agent that helps the user according to the <policy> provided below.
You are in a conversation with the user. Use the tools whenever the policy or the request needs a \
lookup or an action. When you stop calling tools, your final answer is sent to the user as your next \
message, and the user's reply arrives as the next request. Ask the user when you need information \
from them.
Try to be helpful and always follow the policy."""

POLICY_TEMPLATE = "<policy>\n{policy}\n</policy>"

# CugaAgent arguments a configuration's [sdk] does not set.
DEFAULT_SDK = {"execution_mode": "function_calling", "enable_knowledge": False, "enable_skills": False}
MODEL_ROLES = ("planner", "chat", "final_answer", "code", "qa", "action")


def build_special_instructions(policy: str, instruction: str | None = None) -> str:
    text = (instruction or AGENT_INSTRUCTION).strip()
    return f"{text}\n\n{POLICY_TEMPLATE.format(policy=policy.strip())}"


# HTTP statuses with which the model endpoint refuses to serve a request: a rejected key (401, 403), an unknown model
# or address (404), a timeout (408) or a rate limit (429); every 5xx is a server error.
ENDPOINT_STATUSES = frozenset({401, 403, 404, 408, 429})
# The worker log's mark for a failed turn that went to the customer as CUGA's reply (judge.py counts them).
FAILURE_REPLY_MARK = "[tau3-worker] failed turn sent as CUGA's reply"
EMPTY_ANSWER_REPLY = "Error: the agent returned an empty answer."


def _connection_errors() -> tuple[type[BaseException], ...]:
    kinds: list[type[BaseException]] = [TimeoutError, ConnectionError]
    with contextlib.suppress(ImportError):
        import openai

        kinds.append(openai.APIConnectionError)  # includes openai.APITimeoutError
    with contextlib.suppress(ImportError):
        import httpx

        kinds.append(httpx.TransportError)  # timeouts, refused and dropped connections
    return tuple(kinds)


def endpoint_failure(exc: BaseException) -> bool:
    """Whether a turn failed because CUGA's model endpoint did not answer: a connection error or a timeout, or an
    HTTP status in ``ENDPOINT_STATUSES`` or 5xx, anywhere in the exception's chain. Such a turn raises, so tau2 runs
    the simulation again; any other failure is the agent's own."""
    connection = _connection_errors()
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, connection):
            return True
        status = getattr(current, "status_code", None)
        if isinstance(status, int) and (status in ENDPOINT_STATUSES or status >= 500):
            return True
        current = current.__cause__ or current.__context__
    return False


class UsageMeter:
    """Token usage of CUGA's LLM calls since the previous event, from CUGA's own collector."""

    FIELDS = ("prompt_tokens", "completion_tokens", "reasoning_tokens", "llm_calls")

    def __init__(self):
        from cuga.backend.cuga_graph.utils.run_receipt import RunMetricsCollector

        self.collector = RunMetricsCollector()  # a LangChain callback handler
        self._seen = dict.fromkeys(self.FIELDS, 0)

    def totals(self) -> dict[str, int]:
        models = list(self.collector.usage_by_model.values())
        return {
            "prompt_tokens": sum(u.get("input_tokens", 0) for u in models),
            "completion_tokens": sum(u.get("output_tokens", 0) for u in models),
            "reasoning_tokens": sum(u.get("reasoning_tokens", 0) for u in models),
            "llm_calls": self.collector.llm_calls,
        }

    def take(self) -> dict[str, int]:
        now = self.totals()
        delta = {key: now[key] - self._seen[key] for key in self.FIELDS}
        self._seen = now
        return delta


ToolCaller = Callable[[str, dict[str, Any]], Awaitable[str]]


ToolTransform = Callable[[str, dict[str, Any], str], Awaitable[str]]
ToolBefore = Callable[[str, dict[str, Any]], Awaitable[str | None]]


def make_relay_tool(
    openai_schema: dict[str, Any],
    call: ToolCaller,
    transform: ToolTransform | None = None,
    before: ToolBefore | None = None,
    prepare: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
):
    """A LangChain tool with tau2's exact schema whose execution is delegated to ``call``.

    ``args_schema`` is tau2's JSON schema as a dict, so LangChain binds it as-is and passes
    the model's arguments through unvalidated and without injected defaults: tau2 validates
    them, exactly as it does for its own agents. ``transform(name, arguments, result)`` sees tau2's
    result before CUGA does and returns what CUGA gets; tau2's trajectory keeps the original either
    way. ``before(name, arguments)`` may answer the call itself (a string: the call is not sent to
    tau2 and does not appear in its trajectory) or let it through (None). ``prepare(name, arguments)``
    runs first and returns the arguments the call goes on with; tau2 receives those.
    """
    from langchain_core.tools import StructuredTool

    function = openai_schema["function"]
    name = function["name"]
    parameters = function.get("parameters") or {"type": "object", "properties": {}}

    async def _relay(**kwargs: Any) -> str:
        if prepare is not None:
            kwargs = prepare(name, kwargs)
        if before is not None:
            answered = await before(name, kwargs)
            if answered is not None:
                return answered
        result = await call(name, kwargs)
        return await transform(name, kwargs, result) if transform is not None else result

    return StructuredTool(
        name=name,
        description=function.get("description") or name,
        args_schema=parameters,
        coroutine=_relay,
    )


def make_local_tool(openai_schema: dict[str, Any], run: Callable[..., Awaitable[str]]):
    """A LangChain tool that runs here, in the worker (an adapter tool, not a tau2 tool): tau2 never
    sees its calls, so they are not in the trajectory and do not change the environment."""
    from langchain_core.tools import StructuredTool

    function = openai_schema["function"]
    return StructuredTool(
        name=function["name"],
        description=function["description"],
        args_schema=function["parameters"],
        coroutine=run,
    )


class ToolBridge:
    """Turns CUGA tool calls into ``tool_call`` events and waits for tau2's result.

    A call CUGA gives up on (its tool timeout, ``TOOL_CALL_TIMEOUT`` in ``relay_agent.HARNESS_ENV``) has already been
    sent to tau2, which still runs it: tau2's environment can change while CUGA saw the call fail. The worker log
    then shows tau2's late result ("ignoring result for call ...")."""

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        session: str,
        usage: Callable[[], dict[str, int]] | None = None,
    ):
        self._emit = emit
        self._usage = usage
        self._prefix = f"call_{session[:8]}"
        self._count = 0
        self._pending: dict[str, asyncio.Future[str]] = {}

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        self._count += 1
        call_id = f"{self._prefix}_{self._count}"
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = future
        try:
            event = {"ev": P.EV_TOOL_CALL, "id": call_id, "name": name, "arguments": arguments}
            if self._usage is not None:
                event["usage"] = self._usage()  # the model call(s) that led to this tool call
            self._emit(event)
            return await future
        finally:
            self._pending.pop(call_id, None)

    def resolve(self, call_id: str, content: str) -> bool:
        """False when nothing waits for ``call_id`` (e.g. CUGA timed the call out)."""
        future = self._pending.get(call_id)
        if future is None or future.done():
            return False
        future.set_result(content)
        return True


def _history_messages(history: list[dict[str, Any]]):
    from langchain_core.messages import AIMessage, HumanMessage

    messages = []
    for item in history:
        role, content = item.get("role"), item.get("content") or ""
        if role == "assistant":
            messages.append(AIMessage(content=content))
        elif role == "user":
            messages.append(HumanMessage(content=content))
        else:
            raise P.ProtocolError(f"unsupported history role {role!r}")
    return messages


class Transcript:
    """The conversation as CUGA saw it, for the adapter's local tools: customer turns, CUGA's replies, tool
    calls and their complete results (``full_lines``), plus every knowledge-base document retrieved so far,
    once each and in full (``documents``; a search result appears in the lines as its document IDs).
    compare_options and check_limit check the words they are given as copied against it."""

    def __init__(self):
        self.full_lines: list[str] = []
        self.documents: dict[str, str] = {}  # KB document ID -> its text as first returned

    def _add(self, line: str) -> None:
        self.full_lines.append(line)

    def user(self, text: str) -> None:
        self._add(f"CUSTOMER: {text}")

    def agent(self, text: str) -> None:
        self._add(f"AGENT: {text}")

    def call(self, name: str, arguments: dict[str, Any]) -> None:
        self._add(f"AGENT CALLS {name}({json.dumps(arguments, ensure_ascii=False)})")

    def result(self, name: str, text: str) -> None:
        documents = kb_documents(text)
        for doc_id, block in documents:
            self.documents.setdefault(doc_id, block)
        self._add(
            f"RESULT OF {name}: documents {', '.join(doc_id for doc_id, _ in documents)} (texts in <documents>)"
            if documents
            else f"RESULT OF {name}: {text}"
        )

    def evidence(self) -> list[str]:
        """The customer's messages, the tool results and every retrieved document: what compare_options and
        check_limit check copied words against (never the agent's own words)."""
        shown = [line for line in self.full_lines if line.startswith(("CUSTOMER: ", "RESULT OF "))]
        return [*shown, *self.documents.values()]


# One KB_search document, in tau2's fixed result format: "<n>. <title>\n   ID: <doc id>\n".
KB_DOCUMENT = re.compile(r"(?m)^(\d+)\. (.*)\n   ID: (\S+)\n")


def kb_documents(result: str) -> list[tuple[str, str]]:
    """The documents of one KB_search result as (document ID, its text), in result order."""
    matches = list(KB_DOCUMENT.finditer(result))
    ends = [m.start() for m in matches[1:]] + [len(result)]
    return [(m.group(3), result[m.start() : end]) for m, end in zip(matches, ends)]


class Session:
    """One tau2 simulation: one CugaAgent and one conversation thread."""

    def __init__(self, init: dict[str, Any], emit: Callable[[dict[str, Any]], None], model: Any = None):
        """``model``: a chat model to use instead of the configured one (the offline self-check)."""
        from cuga import CugaAgent

        self.session = str(init["session"])
        self.meter = UsageMeter()
        self.bridge = ToolBridge(emit, self.session, usage=self.meter.take)
        self.adapter = dict(init.get("adapter") or {})
        self.transcript = Transcript()
        # Each local tool call with its full answer, one JSON line each: tau2's trajectory does not show these calls.
        self.tool_log = Path(init["tool_log"]) if init.get("tool_log") else None
        # The adapter's local tools, after tau2's tools and in this order.
        self.local_tools: list[str] = []
        if "calculator" in self.adapter:
            self.local_tools.append(calculator.CALC_TOOL)
        if "compare_options" in self.adapter:  # reads no data: only what the model gives it
            self.local_tools.append(comparison.COMPARE_TOOL)
        self.compare_calls = 0
        # check_limit reads what the model gives it and this conversation's own calls to tau2 (kept below)
        self.relayed: list[tuple[str, dict[str, Any], str]] | None = None
        if "check_limit" in self.adapter:
            self.local_tools.append(limits.LIMIT_TOOL)
            self.relayed = []
        self.limit_calls = 0
        self.optional_text = optional_text.OptionalText() if "omit_optional_text" in self.adapter else None
        self.tools = [
            make_relay_tool(schema, self.bridge.call, self._transform, self._before, self._prepare)
            for schema in init["tools"]
        ]
        local_schemas = {
            calculator.CALC_TOOL: (calculator.CALC_TOOL_SCHEMA, self._calculate),
            comparison.COMPARE_TOOL: (comparison.COMPARE_TOOL_SCHEMA, self._compare_options),
            limits.LIMIT_TOOL: (limits.LIMIT_TOOL_SCHEMA, self._check_limit),
        }
        for name in self.local_tools:
            if any(t.name == name for t in self.tools):
                raise RuntimeError(f"tau2 already has a tool named {name}")
            schema, run = local_schemas[name]
            self.tools.append(make_local_tool(schema, run))
        self._history = _history_messages(init.get("history") or [])
        self.policy = init["policy"]
        self.instruction = init.get("instruction") or AGENT_INSTRUCTION
        self.sdk_kwargs = {**DEFAULT_SDK, **(init.get("sdk") or {})}
        self.special_instructions = build_special_instructions(self.policy, self.instruction)
        self.agent = CugaAgent(
            tools=self.tools,
            special_instructions=self.special_instructions,
            callbacks=[self.meter.collector],
            **({"model": model} if model is not None else {}),
            **self.sdk_kwargs,
        )

    async def _before(self, name: str, arguments: dict[str, Any]) -> str | None:
        self.transcript.call(name, arguments)
        return None

    def _prepare(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.optional_text is None:
            return arguments
        left_out = len(self.optional_text.dropped)
        prepared = self.optional_text.prepare(arguments)
        for dropped in self.optional_text.dropped[left_out:]:
            print(f"[tau3-worker] optional text left out: {dropped}", file=sys.stderr)
        return prepared

    async def _transform(self, name: str, arguments: dict[str, Any], result: str) -> str:
        self.transcript.result(name, result)
        if self.relayed is not None:  # [adapter.check_limit]: the calls tau2 received, with its answers
            self.relayed.append((name, dict(arguments), result))
        if self.optional_text is not None:
            self.optional_text.learn(result)
        return result

    async def _calculate(self, expression: Any = "", expressions: Any = None, **_: Any) -> str:
        value = expressions if expressions not in (None, "", [], ()) else expression  # either name works
        count = len(calculator.split_expressions(value))
        print(f"[tau3-worker] calculate: {count} expression(s)", file=sys.stderr)
        answer = calculator.evaluate_many(value)
        record_local_call(
            self, calculator.CALC_TOOL, {"expression": expression, "expressions": expressions}, answer
        )
        return answer

    async def _compare_options(
        self, options: Any = None, requirements: Any = None, goal: Any = None, **_: Any
    ) -> str:
        """[adapter.compare_options]: an exact comparison of the options the model gives (cuga_tau3/comparison.py).
        The words of each requirement and goal are checked as copied against the customer's messages, the tool
        results and the retrieved documents of this conversation; nothing else is read."""
        self.compare_calls += 1
        arguments = {"options": options, "requirements": requirements, "goal": goal}
        if self.compare_calls > comparison.MAX_CALLS:
            print("[tau3-worker] compare_options: input error: no calls left", file=sys.stderr)
            answer = (
                f"Error: {comparison.COMPARE_TOOL} allows {comparison.MAX_CALLS} calls per conversation; "
                "none are left."
            )
            record_local_call(self, comparison.COMPARE_TOOL, arguments, answer)
            return answer
        source = "\n".join(self.transcript.evidence())
        answer, summary = comparison.run(
            options, requirements, goal, said=lambda words: quoted_in(words, source)
        )
        print(f"[tau3-worker] compare_options: {summary}", file=sys.stderr)
        record_local_call(self, comparison.COMPARE_TOOL, arguments, answer)
        return answer

    async def _check_limit(
        self,
        rule_words: Any = "",
        count: Any = None,
        events: Any = None,
        own_calls: Any = None,
        new_acts: Any = None,
        wait: Any = None,
        now: Any = None,
        **_: Any,
    ) -> str:
        """[adapter.check_limit]: an exact check of a counted limit or a waiting period (cuga_tau3/limits.py). It counts
        the accepted calls this worker relayed to tau2 in this conversation for the tools the model names. The rule's
        words and the dates are checked as copied against the customer's messages, the tool results, the retrieved
        documents and the agent's instructions. Nothing else is read."""
        self.limit_calls += 1
        arguments = {
            "rule_words": rule_words,
            "count": count,
            "events": events,
            "own_calls": own_calls,
            "new_acts": new_acts,
            "wait": wait,
            "now": now,
        }
        if self.limit_calls > limits.MAX_CALLS:
            print("[tau3-worker] check_limit: input error: no calls left", file=sys.stderr)
            answer = (
                f"Error: {limits.LIMIT_TOOL} allows {limits.MAX_CALLS} calls per conversation; none are left."
            )
            record_local_call(self, limits.LIMIT_TOOL, arguments, answer)
            return answer
        source = "\n".join([str(self.policy or ""), *self.transcript.evidence()])
        answer, summary = limits.run(
            rule_words,
            count,
            events,
            own_calls,
            new_acts,
            wait,
            now,
            calls=self.relayed or [],
            said=lambda text: quoted_in(text, source),
        )
        print(f"[tau3-worker] check_limit: {summary}", file=sys.stderr)
        record_local_call(self, limits.LIMIT_TOOL, arguments, answer)
        return answer

    async def run_turn(self, content: str) -> str:
        from langchain_core.messages import HumanMessage

        messages = [*self._history, HumanMessage(content=content)]
        self._history = []
        self.transcript.user(content)
        answer = await self._invoke(messages)
        self.transcript.agent(answer)
        return answer

    async def _invoke(self, messages: list[Any]) -> str:
        """CUGA's reply to one customer turn. A model endpoint that does not answer raises (tau2 runs the simulation
        again); any other failure of the turn goes to the customer as CUGA's reply, so tau2 grades it."""
        try:
            result = await self.agent.invoke(messages, thread_id=self.session)
        except Exception as exc:
            if endpoint_failure(exc):
                raise
            traceback.print_exc()
            print(f"{FAILURE_REPLY_MARK}: {type(exc).__name__}", file=sys.stderr)
            return f"Error: the agent failed on this turn ({type(exc).__name__})."
        answer = result.answer if isinstance(result.answer, str) else str(result.answer or "")
        if result.error:  # CUGA's own reply for it is "Error: <message>"
            print(f"{FAILURE_REPLY_MARK}: CUGA error: {result.error}", file=sys.stderr)
            return answer if answer.strip() else f"Error: {result.error}"
        if not answer.strip():
            print(f"{FAILURE_REPLY_MARK}: empty answer", file=sys.stderr)
            return EMPTY_ANSWER_REPLY
        return answer


def record_local_call(session: Any, tool: str, arguments: dict[str, Any], answer: str) -> None:
    """Append one local tool call and its full answer to the simulation's local-tool log, if it has one."""
    path = getattr(session, "tool_log", None)
    if path is None:
        return
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "tool": tool,
        "arguments": arguments,
        "answer": answer,
    }
    with open(path, "a", encoding="utf-8") as out:
        out.write(json.dumps(_redact(entry, _secrets()), ensure_ascii=False, default=str) + "\n")


SECRET_KEYS = {"api_key", "apikey", "execd_api_key", "token", "vault_token", "password", "client_secret"}


def _secret_strings() -> list[str]:
    """Values the dump must not contain: credentials from the environment and endpoint hosts."""
    from urllib.parse import urlsplit

    found = set()
    for name, value in os.environ.items():
        if not value:
            continue
        if any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            found.add(value)
        if value.startswith("sk-"):  # an API key under an unexpected name
            found.add(value)
        if value.startswith(("http://", "https://")):
            host = urlsplit(value).hostname or ""
            if host not in ("", "127.0.0.1", "localhost"):
                found.add(host)
    return sorted((v for v in found if len(v) >= 6), key=len, reverse=True)


@functools.lru_cache(maxsize=1)
def _secrets() -> list[str]:
    """``_secret_strings()`` of this process, read once (the worker's environment does not change)."""
    return _secret_strings()


def _redact(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, dict):
        return {
            k: "<redacted>" if str(k).lower() in SECRET_KEYS and v not in ("", None) else _redact(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "<redacted>")
    return value


def effective_config(session: Session) -> dict[str, Any]:
    """What CUGA actually runs with: SDK arguments, model, settings files, overrides, every setting."""
    import cuga.config as cuga_config
    from cuga.config import settings

    def plain(data: Any) -> Any:
        """Dynaconf boxes, paths → JSON data, keys lower-cased: Dynaconf reads keys case-insensitively
        and keeps a key that only an environment variable sets in upper case."""

        def lower(node: Any) -> Any:
            if isinstance(node, dict):
                return {str(k).lower(): lower(v) for k, v in node.items()}
            if isinstance(node, list):
                return [lower(v) for v in node]
            return node

        return lower(json.loads(json.dumps(data, default=str)))

    roles = {}
    for role in MODEL_ROLES:
        with contextlib.suppress(Exception):
            roles[role] = plain(settings.agent[role].model.to_dict())
    model_name = os.environ.get("MODEL_NAME", "")
    model: dict[str, Any] = {
        "name": model_name,
        "endpoint": "OPENAI_BASE_URL (address not recorded)"
        if os.environ.get("OPENAI_BASE_URL")
        else "OpenAI default",
        "roles": roles,
    }
    # The client CugaAgent built: what every request will carry (role settings are only inputs).
    client = getattr(session.agent, "_model", None)
    sent = (
        "model_name",
        "temperature",
        "max_tokens",
        "top_p",
        "reasoning_effort",
        "frequency_penalty",
        "presence_penalty",
        "stop",
        "model_kwargs",
        "extra_body",
        "request_timeout",
        "max_retries",
    )
    model["client"] = plain(
        {"class": type(client).__name__}
        | {k: getattr(client, k) for k in sent if getattr(client, k, None) not in (None, {}, [])}
    )
    try:
        from cuga.backend.llm.models import LLMManager

        manager = LLMManager()
        model["http_timeout_s"] = manager._get_http_timeout(roles.get("code", {}))
        model["treated_as_reasoning_model"] = manager._is_reasoning_model(model_name)
    except Exception as exc:  # diagnostic only
        model["introspection_error"] = f"{type(exc).__name__}: {exc}"
    named = ("AGENT_SETTING_CONFIG", "MODEL_NAME", "CUGA_LLM_HTTP_TIMEOUT", "CUGA_DBS_DIR")
    overrides = {k: v for k, v in sorted(os.environ.items()) if k.startswith("DYNACONF_") or k in named}
    from importlib.metadata import version

    dump = {
        "cuga_version": version("cuga"),
        "sdk": {
            "CugaAgent": {
                **session.sdk_kwargs,
                "tools": [tool.name for tool in session.tools],
                "local_tools": list(session.local_tools),  # run in the worker
                "callbacks": ["RunMetricsCollector (token usage on every tau2 message)"],
                "special_instructions": {
                    "chars": len(session.special_instructions),
                    "instruction": session.instruction,
                    "then": "<policy>…</policy> = tau2's policy, verbatim",
                    "policy_chars": len(session.policy.strip()),
                    "policy_sha256": hashlib.sha256(session.policy.strip().encode()).hexdigest()[:16],
                },
            },
            "invoke": "agent.invoke(messages, thread_id=<session>) once per user turn",
        },
        "adapter": session.adapter or "none",
        "model": model,
        "settings_files": [{"path": str(p), "exists": os.path.isfile(p)} for p in cuga_config.settings_files],
        "env_overrides": overrides,
        "settings": plain(settings.as_dict()),
    }
    return _redact(dump, _secret_strings())


def _claim_protocol_stdout() -> TextIO:
    """Keep the real stdout for protocol lines and point fd 1 at stderr.

    Anything else that prints (CUGA, libraries, the sandbox) then lands in the log instead
    of corrupting the protocol stream.
    """
    out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    return out


def _read_stdin(loop: asyncio.AbstractEventLoop, inbox: asyncio.Queue) -> None:
    for raw in sys.stdin.buffer:
        if raw.strip():
            loop.call_soon_threadsafe(inbox.put_nowait, raw)
    loop.call_soon_threadsafe(inbox.put_nowait, None)


async def serve(out: TextIO) -> int:
    lock = threading.Lock()

    def emit(message: dict[str, Any]) -> None:
        with lock:
            out.write(P.encode(message))
            out.flush()

    loop = asyncio.get_running_loop()
    inbox: asyncio.Queue = asyncio.Queue()
    threading.Thread(target=_read_stdin, args=(loop, inbox), daemon=True, name="stdin").start()

    raw = await inbox.get()
    if raw is None:
        return 0
    init = P.decode(raw)
    if init.get("op") != P.OP_INIT or init.get("version") != P.PROTOCOL_VERSION:
        emit({"ev": P.EV_ERROR, "message": f"expected init v{P.PROTOCOL_VERSION}, got {init}"})
        return 2
    try:
        session = Session(init, emit)
    except Exception as exc:
        traceback.print_exc()
        emit({"ev": P.EV_ERROR, "message": _redact(f"init failed: {type(exc).__name__}: {exc}", _secrets())})
        return 2
    from importlib.metadata import version

    try:
        config = effective_config(session)
    except Exception as exc:  # never block a run on the diagnostic dump
        traceback.print_exc()
        config = _redact({"error": f"{type(exc).__name__}: {exc}"}, _secrets())
    emit(
        {
            "ev": P.EV_READY,
            "tools": [t.name for t in session.tools],
            "cuga_version": version("cuga"),
            "config": config,
        }
    )

    turn: asyncio.Task | None = None

    async def run_turn(content: str) -> None:
        try:
            answer = await session.run_turn(content)
            emit({"ev": P.EV_REPLY, "content": answer, "usage": session.meter.take()})
        except Exception as exc:  # the model endpoint did not answer (Session._invoke), or the worker failed
            # itself: the relay raises, and tau2 runs the simulation again
            traceback.print_exc()
            emit({"ev": P.EV_ERROR, "message": _redact(f"{type(exc).__name__}: {exc}", _secrets())})

    while True:
        raw = await inbox.get()
        if raw is None:
            break
        message = P.decode(raw)
        op = message.get("op")
        if op == P.OP_USER:
            if turn is not None and not turn.done():
                emit({"ev": P.EV_ERROR, "message": "user message while a turn is still running"})
                continue
            turn = asyncio.create_task(run_turn(str(message.get("content") or "")))
        elif op == P.OP_TOOL_RESULT:
            if not session.bridge.resolve(str(message["id"]), str(message.get("content") or "")):
                print(
                    f"[tau3-worker] ignoring result for call {message['id']} (nothing waiting)",
                    file=sys.stderr,
                )
        elif op == P.OP_SHUTDOWN:
            break
        else:
            emit({"ev": P.EV_ERROR, "message": f"unknown op {op!r}"})
    if turn is not None and not turn.done():
        turn.cancel()
    return 0


def main() -> int:
    out = _claim_protocol_stdout()
    return asyncio.run(serve(out))


if __name__ == "__main__":
    sys.exit(main())
