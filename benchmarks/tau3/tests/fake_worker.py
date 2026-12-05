"""Protocol-only stand-in for worker.py (no CUGA): used by test_relay_agent.py.

User message "fail" -> error event; "crash" -> exit 3; anything else -> one tool call on the
first tool, then a reply that echoes the tool result.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cuga_tau3 import protocol as P  # noqa: E402


def emit(message):
    sys.stdout.write(P.encode(message))
    sys.stdout.flush()


init = P.decode(sys.stdin.readline())
names = [tool["function"]["name"] for tool in init["tools"]]
config = {
    "sdk": init.get("sdk"),
    "instruction": init.get("instruction"),
    "adapter": init.get("adapter"),
    "dbs": os.environ.get("CUGA_DBS_DIR"),
}
emit({"ev": P.EV_READY, "tools": names, "cuga_version": "fake", "history": init["history"], "config": config})
calls_left = 0
for raw in sys.stdin:
    message = P.decode(raw)
    if message["op"] == P.OP_TOOL_RESULT and calls_left:
        calls_left -= 1
        usage = {"prompt_tokens": 30, "completion_tokens": 4}
        emit(
            {"ev": P.EV_TOOL_CALL, "id": "call_x_2", "name": names[0], "arguments": {"x": 2}, "usage": usage}
        )
        continue
    if message["op"] == P.OP_USER:
        if message["content"] == "twice":
            calls_left = 1
        if message["content"] == "crash":
            sys.exit(3)
        if message["content"] == "fail":
            emit({"ev": P.EV_ERROR, "message": "boom"})
            continue
        usage = {"prompt_tokens": 10, "completion_tokens": 2}
        emit(
            {"ev": P.EV_TOOL_CALL, "id": "call_x_1", "name": names[0], "arguments": {"x": 1}, "usage": usage}
        )
    elif message["op"] == P.OP_TOOL_RESULT:
        text = f"tool said: {message['content']} (error={message['error']})"
        emit({"ev": P.EV_REPLY, "content": text, "usage": {"prompt_tokens": 20, "completion_tokens": 3}})
    elif message["op"] == P.OP_SHUTDOWN:
        break
