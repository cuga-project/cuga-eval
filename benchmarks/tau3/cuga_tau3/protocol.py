"""Wire protocol between the tau2-side relay agent and the CUGA worker process.

The two sides run in different Python environments (tau2-bench v1.0.1 pins
``litellm<1.82.7``; CUGA main needs ``litellm>=1.104``), so they talk over the
worker's stdin/stdout, one JSON object per line. This module is stdlib-only so
both environments can import it.

relay -> worker (``op``):
    init         {tools: [openai tool schema], policy, history: [{role, content}], session,
                  sdk: {CugaAgent kwargs}, instruction: str | null, adapter: {feature: options}}
    user         {content}                      a user turn; starts one CUGA invoke()
    tool_result  {id, content, error}           tau2's ToolMessage for a pending call
    shutdown     {}

worker -> relay (``ev``):
    ready        {tools: [names], cuga_version, config}   config = what CUGA loaded (redacted)
    tool_call    {id, name, arguments, usage}   CUGA called a tool; tau2 must execute it
    reply        {content, usage}               CUGA finished the turn; text for the user
    error        {message}                      the turn (or init) failed

``usage`` = tokens of CUGA's LLM calls since the previous event ({prompt_tokens,
completion_tokens, reasoning_tokens, llm_calls}); it becomes the tau2 message's ``usage``.
"""

from __future__ import annotations

import json
from typing import Any

PROTOCOL_VERSION = 1

OP_INIT = "init"
OP_USER = "user"
OP_TOOL_RESULT = "tool_result"
OP_SHUTDOWN = "shutdown"

EV_READY = "ready"
EV_TOOL_CALL = "tool_call"
EV_REPLY = "reply"
EV_ERROR = "error"


class ProtocolError(RuntimeError):
    """A message that does not follow the protocol."""


def encode(message: dict[str, Any]) -> str:
    """One protocol line (with the trailing newline)."""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"


def decode(line: str | bytes) -> dict[str, Any]:
    if isinstance(line, bytes):
        line = line.decode("utf-8")
    try:
        message = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"not a JSON protocol line: {line[:200]!r}") from exc
    if not isinstance(message, dict) or not ({"op", "ev"} & message.keys()):
        raise ProtocolError(f"protocol line has neither 'op' nor 'ev': {line[:200]!r}")
    return message
