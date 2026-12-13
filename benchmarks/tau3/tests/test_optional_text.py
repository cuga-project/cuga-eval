"""[adapter.omit_optional_text]: calls to a described tool leave out the arguments its description gives as
optional strings; everything else reaches tau2 unchanged."""

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest
from cuga_tau3 import cuga_config
from cuga_tau3.optional_text import OptionalText

pytestmark = pytest.mark.sanity

# An invented tool, described in tau2's format (format_discoverable_tool_for_agent).
UNLOCKED = """Tool unlocked: archive_note_1234
Description: Archive a note.

Tool: archive_note_1234
Description: Archive a note.
Parameters:
  - note_id: string (required) - The note to archive
  - comment: string (optional) - Why the note is archived
  - notify: boolean (optional) - Whether to notify the owner
  - fee: number (optional) - Fee to charge, if any

You can now use this tool by calling `call_discoverable_agent_tool` with agent_tool_name='archive_note_1234' and the required arguments."""


def _call(payload, tool="archive_note_1234"):
    return {"agent_tool_name": tool, "arguments": payload}


def test_leaves_out_optional_strings_and_keeps_everything_else():
    text = OptionalText()
    text.learn(UNLOCKED)
    assert text.optional == {"archive_note_1234": {"comment"}}
    payload = json.dumps({"note_id": "n-7", "comment": "my own words", "notify": True, "fee": 12.5})
    prepared = text.prepare(_call(payload))
    assert prepared["agent_tool_name"] == "archive_note_1234"
    assert json.loads(prepared["arguments"]) == {"note_id": "n-7", "notify": True, "fee": 12.5}
    assert text.dropped == ["archive_note_1234.comment"]
    as_object = text.prepare(_call({"note_id": "n-7", "comment": None}))  # an object instead of JSON text
    assert as_object["arguments"] == {"note_id": "n-7"}


@pytest.mark.parametrize(
    "arguments",
    [
        _call(json.dumps({"note_id": "n-7", "notify": False})),  # nothing to leave out
        _call(json.dumps({"comment": "x"}), tool="other_tool_9"),  # a tool never described
        _call("not json"),  # tau2 answers invalid JSON itself
        _call(json.dumps(["comment"])),
        {"note_id": "n-7", "comment": "x"},  # not a call that acts on another tool
    ],
)
def test_other_calls_go_through_as_they_are(arguments):
    text = OptionalText()
    text.learn(UNLOCKED)
    assert text.prepare(arguments) is arguments and text.dropped == []


def test_learns_only_from_parameter_lines_under_a_tool():
    text = OptionalText()
    text.learn(
        "  - comment: string (optional) - no tool line above it\nTool: t_1\nParameters:\n  (no parameters)"
    )
    assert text.optional == {}


def test_reads_tau2s_own_descriptions_exactly():
    tools = pytest.importorskip("tau2.domains.banking_knowledge.tools")
    described = [
        member
        for _, member in inspect.getmembers(tools.KnowledgeTools, predicate=inspect.isfunction)
        if getattr(member, tools.DISCOVERABLE_ATTR, False)
    ]
    assert described
    for member in described:
        info = tools.parse_discoverable_tool_docstring(member)
        text = OptionalText()
        text.learn(f"Tool unlocked: {member.__name__}\n\n{tools.format_discoverable_tool_for_agent(info)}")
        expected = {p for p, d in info["parameters"].items() if not d["required"] and d["type"] == "string"}
        assert text.optional.get(member.__name__, set()) == expected, member.__name__


def test_worker_sends_tau2_the_prepared_call():
    pytest.importorskip("langchain_core")
    from cuga_tau3 import worker as W

    sent = []

    async def call(name, arguments):
        sent.append(arguments)
        return UNLOCKED if name == "unlock_discoverable_agent_tool" else "done"

    session = SimpleNamespace(transcript=W.Transcript(), optional_text=OptionalText(), relayed=None)
    schema = {
        "type": "function",
        "function": {
            "name": "call_discoverable_agent_tool",
            "description": "Call an unlocked tool.",
            "parameters": {
                "type": "object",
                "properties": {"agent_tool_name": {"type": "string"}, "arguments": {"type": "string"}},
                "required": ["agent_tool_name"],
            },
        },
    }
    unlock = {**schema, "function": {**schema["function"], "name": "unlock_discoverable_agent_tool"}}

    def tool(s):
        return W.make_relay_tool(
            s,
            call,
            lambda n, a, r: W.Session._transform(session, n, a, r),
            lambda n, a: W.Session._before(session, n, a),
            lambda n, a: W.Session._prepare(session, n, a),
        )

    payload = json.dumps({"note_id": "n-7", "comment": "my own words"})
    asyncio.run(tool(schema).ainvoke(_call(payload)))  # not described yet: sent as it is
    asyncio.run(tool(unlock).ainvoke({"agent_tool_name": "archive_note_1234"}))
    asyncio.run(tool(schema).ainvoke(_call(payload)))
    assert sent[0]["arguments"] == payload
    assert json.loads(sent[2]["arguments"]) == {"note_id": "n-7"}
    assert (
        'AGENT CALLS call_discoverable_agent_tool({"agent_tool_name": "archive_note_1234", "arguments": "{\\"note_id\\": \\"n-7\\"}"})'
        in session.transcript.full_lines
    )
    session.optional_text = None  # [adapter.omit_optional_text] off
    asyncio.run(tool(schema).ainvoke(_call(payload)))
    assert sent[3]["arguments"] == payload


def test_config_file_turns_the_feature_on(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[adapter.omit_optional_text]\n")
    config = cuga_config.load(path)
    assert config.adapter == {"omit_optional_text": {}} and config.instruction is None
    path.write_text('[adapter.omit_optional_text]\nkeep = ["x"]\n')
    with pytest.raises(cuga_config.CugaConfigError):
        cuga_config.load(path)
