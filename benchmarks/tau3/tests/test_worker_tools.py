"""CUGA-side pieces of the worker that need only langchain-core (no CUGA, no tau2)."""

import asyncio
import json
from typing import Literal

import pytest
from pydantic import BaseModel, Field

pytest.importorskip("langchain_core")

from cuga_tau3 import worker as W  # noqa: E402
from langchain_core.utils.function_calling import convert_to_openai_tool  # noqa: E402

pytestmark = pytest.mark.sanity


class _Params(BaseModel):
    # Shaped like the params model tau2 builds from a tool's signature (no docstring there either).
    summary: str = Field(description="A summary of the issue.")
    reason: Literal["billing", "other"] = Field("other", description="Transfer reason code.")
    k: int = Field(10, description="Maximum number of documents.")


def _tau2_tool_schema() -> dict:
    # tau2/environment/tool.py: Tool.openai_schema
    return {
        "type": "function",
        "function": {
            "name": "transfer_to_human_agents",
            "description": "Transfer the user to a human agent.",
            "parameters": _Params.model_json_schema(),
        },
    }


async def _never_called(name, arguments):
    raise AssertionError("not expected")


def _without_titles(node):
    if isinstance(node, dict):
        return {k: _without_titles(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_without_titles(v) for v in node]
    return node


def test_bound_schema_is_tau2s_schema_minus_generated_titles():
    schema = _tau2_tool_schema()
    bound = convert_to_openai_tool(W.make_relay_tool(schema, _never_called))["function"]
    assert bound["name"] == "transfer_to_human_agents"
    assert bound["description"] == "Transfer the user to a human agent."
    # LangChain drops the pydantic-generated "title" keys; names, types, descriptions,
    # enums, defaults and "required" are tau2's own.
    assert bound["parameters"] == _without_titles(schema["function"]["parameters"])
    assert bound["parameters"]["required"] == ["summary"]
    assert bound["parameters"]["properties"]["reason"]["enum"] == ["billing", "other"]


async def test_arguments_reach_tau2_verbatim():
    seen = []

    async def call(name, arguments):
        seen.append((name, arguments))
        return "Transfer successful."

    tool = W.make_relay_tool(_tau2_tool_schema(), call)
    assert await tool.ainvoke({"summary": "card blocked"}) == "Transfer successful."
    # No defaults injected and no coercion: tau2 validates arguments itself.
    assert seen == [("transfer_to_human_agents", {"summary": "card blocked"})]


async def test_bridge_round_trip_and_late_results():
    events = []
    bridge = W.ToolBridge(events.append, session="abcdef1234567890")  # pragma: allowlist secret
    call = asyncio.create_task(bridge.call("get_current_time", {}))
    await asyncio.sleep(0)
    assert events == [
        {"ev": "tool_call", "id": "call_abcdef12_1", "name": "get_current_time", "arguments": {}}
    ]
    assert bridge.resolve("call_abcdef12_1", "The current time is ...")
    assert await call == "The current time is ..."
    assert not bridge.resolve("call_abcdef12_1", "a second answer is ignored")


async def test_bridge_forgets_a_cancelled_call():
    bridge = W.ToolBridge(lambda event: None, session="s" * 16)
    call = asyncio.create_task(bridge.call("KB_search_bm25", {"query": "fees"}))
    await asyncio.sleep(0)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not bridge.resolve("call_ssssssss_1", "too late")


def test_instructions_carry_the_policy_verbatim():
    text = W.build_special_instructions("  # Banking policy\nVerify identity first.\n")
    assert text.startswith(W.AGENT_INSTRUCTION)
    assert text.endswith("<policy>\n# Banking policy\nVerify identity first.\n</policy>")


def test_relay_tool_applies_the_transform_to_tau2_result():
    async def call(name, arguments):
        return "raw result"

    async def transform(name, arguments, result):
        return f"{result} seen by the transform for {name} {arguments}"

    tool = W.make_relay_tool(_tau2_tool_schema(), call, transform)
    out = asyncio.run(tool.ainvoke({"summary": "s"}))
    assert out == "raw result seen by the transform for transfer_to_human_agents {'summary': 's'}"


def test_before_hook_answers_without_calling_tau2():
    called = []

    async def call(name, arguments):
        called.append(name)
        return "ran"

    async def before(name, arguments):
        return "answered by the adapter"

    tool = W.make_relay_tool(_tau2_tool_schema(), call, before=before)
    assert asyncio.run(tool.ainvoke({"summary": "s"})) == "answered by the adapter" and called == []


def test_quoted_in_matches_copied_words_across_markdown_spacing_and_quotes():
    source = "Rule: members with **fewer than 3**\n   guest passes may ask. It’s free. Count: 13 items"
    assert W.quoted_in("fewer than 3 guest passes", source)
    assert W.quoted_in("It's free.", source)
    assert not W.quoted_in("fewer than 3 guest pass", source)  # ends inside a word
    assert not W.quoted_in("3 items", source)  # "13 items": starts inside a number
    assert not W.quoted_in("", source)


def test_transcript_keeps_complete_results_and_each_retrieved_document_once():
    # compare_options and check_limit check quotes against these lines and documents (worker.py)
    transcript = W.Transcript()
    transcript.user("Which plan pays more?")
    transcript.call("KB_search", {"query": "plans"})
    transcript.result("KB_search", "1. Plan A\n   ID: doc_a\nRate 2%.\n\n2. Plan B\n   ID: doc_b\nRate 3%.\n")
    transcript.result("KB_search", "1. Plan A\n   ID: doc_a\nRate changed.\n")  # kept as first returned
    transcript.result("get_record", "Balance: $10")
    transcript.agent("Plan B pays more.")
    assert transcript.full_lines == [
        "CUSTOMER: Which plan pays more?",
        'AGENT CALLS KB_search({"query": "plans"})',
        "RESULT OF KB_search: documents doc_a, doc_b (texts in <documents>)",
        "RESULT OF KB_search: documents doc_a (texts in <documents>)",
        "RESULT OF get_record: Balance: $10",
        "AGENT: Plan B pays more.",
    ]
    assert transcript.documents == {
        "doc_a": "1. Plan A\n   ID: doc_a\nRate 2%.\n\n",
        "doc_b": "2. Plan B\n   ID: doc_b\nRate 3%.\n",
    }


class _Status(Exception):
    """An error with an HTTP status, as the OpenAI client raises them."""

    def __init__(self, status: int):
        super().__init__(f"status {status}")
        self.status_code = status


def test_only_an_endpoint_that_does_not_answer_is_an_endpoint_failure():
    for exc in (TimeoutError(), ConnectionError(), _Status(429), _Status(401), _Status(404), _Status(503)):
        assert W.endpoint_failure(exc), exc
    for exc in (
        ValueError("bad"),
        KeyError("k"),
        _Status(400),
        _Status(422),
        RuntimeError("Could not read state"),
    ):
        assert not W.endpoint_failure(exc), exc
    try:  # anywhere in the chain: CUGA may wrap the client's error
        try:
            raise TimeoutError("read timed out")
        except TimeoutError as inner:
            raise RuntimeError("model call failed") from inner
    except RuntimeError as outer:
        assert W.endpoint_failure(outer)


def test_endpoint_failures_of_the_openai_client():
    openai = pytest.importorskip("openai")
    httpx = pytest.importorskip("httpx")
    request = httpx.Request("POST", "http://model.invalid/v1/chat/completions")
    assert W.endpoint_failure(openai.APIConnectionError(request=request))
    assert W.endpoint_failure(openai.APITimeoutError(request=request))
    limited = openai.RateLimitError("slow down", response=httpx.Response(429, request=request), body=None)
    assert W.endpoint_failure(limited)
    rejected = openai.BadRequestError("too long", response=httpx.Response(400, request=request), body=None)
    assert not W.endpoint_failure(rejected)


class _Agent:
    def __init__(self, outcome):
        self.outcome = outcome

    async def invoke(self, messages, thread_id):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _turn(outcome) -> str:
    from types import SimpleNamespace

    return asyncio.run(W.Session._invoke(SimpleNamespace(agent=_Agent(outcome), session="s1"), []))


def test_a_failed_turn_is_cugas_reply_and_only_an_endpoint_failure_raises(capsys):
    from types import SimpleNamespace as NS

    assert _turn(NS(answer="Your balance is $10.", error=None)) == "Your balance is $10."
    # CUGA's own reply for an error is "Error: <message>"; it goes to the customer, so tau2 grades the conversation
    assert _turn(NS(answer="Error: no tool call was possible", error="no tool call was possible")) == (
        "Error: no tool call was possible"
    )
    assert _turn(NS(answer="", error=None)) == W.EMPTY_ANSWER_REPLY
    assert _turn(KeyError("state")) == "Error: the agent failed on this turn (KeyError)."
    marks = [line for line in capsys.readouterr().err.splitlines() if line.startswith(W.FAILURE_REPLY_MARK)]
    assert len(marks) == 3  # judge.py counts these lines
    for exc in (TimeoutError("no answer"), _Status(503)):
        with pytest.raises(type(exc)):
            _turn(exc)


def test_each_local_tool_call_is_recorded_in_full(tmp_path):
    from types import SimpleNamespace

    path = tmp_path / "task_t.0001.local_tools.jsonl"
    session = SimpleNamespace(tool_log=path)
    answer = asyncio.run(W.Session._calculate(session, expressions=["1 + 2", "10 * 4.5%"]))
    W.record_local_call(session, "compare_options", {"options": [{"name": "A"}]}, "1 option(s)")
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["tool"] for line in lines] == ["calculate", "compare_options"]
    assert lines[0]["arguments"]["expressions"] == ["1 + 2", "10 * 4.5%"] and lines[0]["answer"] == answer
    assert lines[1]["answer"] == "1 option(s)" and lines[1]["at"].endswith("+00:00")
    W.record_local_call(SimpleNamespace(), "calculate", {}, "= 1")  # no log: nothing written, no error
