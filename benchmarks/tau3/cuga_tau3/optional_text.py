"""Adapter feature ``[adapter.omit_optional_text]``: CUGA's calls leave out optional free-text arguments, so
the tool's own default applies.

A tool the agent unlocks is described in the tool result as ``Tool: <name>`` followed by its parameters,
one per line: ``  - <parameter>: <type> (required|optional) - <description>`` (tau2's
``format_discoverable_tool_for_agent``). A call that acts on such a tool (an argument named
``*_tool_name``, as tau2's ``call_discoverable_agent_tool``) carries the tool's arguments as a JSON
object. From that object, every parameter the description gave as an optional string is left out.
Required parameters, numbers, booleans, enums and anything not described are kept, and nothing else
about the call changes.

It runs in the worker, so tau2 receives CUGA's call without those arguments; the benchmark side is
unchanged. Holds for any task: a tool without an optional string parameter is never touched. Why: text
the agent composes for an optional field is its own wording, not a value from the customer, a tool
result or a document; left out, the field gets the system's default.
"""

from __future__ import annotations

import json
import re
from typing import Any

TOOL_LINE = re.compile(r"^Tool: (\S+)\s*$")
OPTIONAL_STRING = re.compile(r"^\s+- (\w+): string \(optional\)(?: - |\s*$)")


def call_target(arguments: dict[str, Any]) -> str:
    """The tool a call acts on, for tools that act on another tool (an argument named ``*_tool_name``,
    such as tau2's discoverable-tool calls); empty otherwise."""
    for key in sorted(arguments):
        value = arguments[key]
        if key.endswith("_tool_name") and isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _json_object(value: Any) -> dict[str, Any] | None:
    """The call's arguments for the target tool: a JSON object, sent as text (tau2's schema) or as an object."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


class OptionalText:
    """The optional string parameters of each tool described in a tool result, and calls without them."""

    def __init__(self) -> None:
        self.optional: dict[str, set[str]] = {}  # tool -> its optional string parameters
        self.dropped: list[str] = []  # "<tool>.<parameter>" for every argument left out, for the worker's log

    def learn(self, result: str) -> None:
        tool = None
        for line in result.splitlines():
            if match := TOOL_LINE.match(line):
                tool = match.group(1)
            elif tool is not None and (match := OPTIONAL_STRING.match(line)):
                self.optional.setdefault(tool, set()).add(match.group(1))

    def prepare(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """``arguments`` without the target tool's optional string parameters; the same object when
        nothing is left out."""
        target = call_target(arguments)
        optional = self.optional.get(target)
        if not optional:
            return arguments
        prepared = dict(arguments)
        for key, value in arguments.items():
            payload = None if key.endswith("_tool_name") else _json_object(value)
            left_out = sorted(optional & payload.keys()) if payload is not None else []
            if not left_out:
                continue
            kept = {k: v for k, v in payload.items() if k not in optional}
            prepared[key] = json.dumps(kept, ensure_ascii=False) if isinstance(value, str) else kept
            self.dropped.extend(f"{target}.{name}" for name in left_out)
        return prepared if prepared != arguments else arguments
