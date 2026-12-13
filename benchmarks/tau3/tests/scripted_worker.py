"""worker.py with a scripted chat model instead of the configured LLM (offline self-check).

Run by the CUGA environment's interpreter. TAU3_SCRIPT is a JSON list; each item is one model
response: {"tool_calls": [{"name", "args"}...]} or {"content": "..."}. TAU3_BOUND_TOOLS_OUT, when
set, receives the tools CUGA bound to the model (the native function-calling schemas).
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cuga_tau3 import worker  # noqa: E402
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_core.utils.function_calling import convert_to_openai_tool  # noqa: E402


class ScriptedChatModel(BaseChatModel):
    script: list[dict[str, Any]]
    calls: int = 0
    model_name: str = "scripted"

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        # Like real chat models: a binding that carries the OpenAI tool schemas.
        formatted = [convert_to_openai_tool(t) for t in tools]
        out = os.environ.get("TAU3_BOUND_TOOLS_OUT")
        if out:
            Path(out).write_text(json.dumps(formatted, indent=1))
        return self.bind(tools=formatted, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        step = (
            self.script[self.calls]
            if self.calls < len(self.script)
            else {"content": "Is there anything else?"}
        )
        self.calls += 1
        calls = [
            {"name": c["name"], "args": c["args"], "id": f"scripted_{self.calls}_{i}", "type": "tool_call"}
            for i, c in enumerate(step.get("tool_calls") or [])
        ]
        message = AIMessage(content=step.get("content", ""), tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=message)])


_Session = worker.Session


class ScriptedSession(_Session):
    """The real worker session, with the scripted chat model in place of the configured LLM."""

    def __init__(self, init, emit):
        script = json.loads(Path(os.environ["TAU3_SCRIPT"]).read_text())
        super().__init__(init, emit, model=ScriptedChatModel(script=script))


worker.Session = ScriptedSession

if __name__ == "__main__":
    sys.exit(worker.main())
