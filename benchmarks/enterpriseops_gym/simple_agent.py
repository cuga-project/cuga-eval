"""A small LangGraph agent for EnterpriseOps-Gym (HR, ITSM, CSM), in one file.

The agent is a plain tool-calling loop with the tools bound directly (no tool search). ``--tools all`` (the default)
binds every tool of the domain, about 90; ``--tools oracle`` binds only the tools the task needs, which is a hint to
the agent. Two parts are off by default, so that a run can measure them:

- ``--rules`` appends the general working rules of simple_agent_rules.md to the task's policy;
- ``--audit`` gives one self-audit turn (simple_agent_audit.md) when the agent first wants to finish.

    START -> agent <-> tools
             agent -> audit -> agent   (once, with --audit)
             agent -> END

The rules and the audit text name no task, record or value of the benchmark, and their examples are from other fields.
They are rules for any agent that carries out requests in a live system under a written policy.

Run (from cuga-eval, with the gym servers up; see benchmarks/policy_eval/SETUP.md, step 3):

    python benchmarks/enterpriseops_gym/simple_agent.py --set pc --trial 1 --run pc_plain -j 3
    python benchmarks/enterpriseops_gym/simple_agent.py --set pc --rules --audit --trial 1 --run pc_rules -j 3
    python benchmarks/enterpriseops_gym/simple_agent.py --tasks <task_id> ... --rules --audit --run try

Environment: OPENAI_API_KEY, OPENAI_BASE_URL (or --base-url), MODEL_NAME (or --model), read from the shell or from
cuga-eval/.env; EOG_HR_URL, EOG_ITSM_URL, EOG_CSM_URL for the gym servers (defaults below).
Results: <out>/<run>_t<trial>/<task>.json, one file per task, and a summary line per domain. Each file records its
arm (model, tools, rules, audit, verifier revisions); a folder holds one arm, and a run with other settings stops.
The files have the ``score`` and ``usage_by_component`` fields of the policy-eval harness, so two arms are compared
with ``python benchmarks/policy_eval/paired_trials.py`` (``--out`` set to the folder of the other arm's runs).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional, TypedDict

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

HERE = Path(__file__).resolve().parent
SERVERS = {
    "EOG_HR_URL": "http://127.0.0.1:8008",
    "EOG_ITSM_URL": "http://127.0.0.1:8006",
    "EOG_CSM_URL": "http://127.0.0.1:8011",
}
MAX_TURNS = 60  # model calls per task
RESULT_CHARS = 12000  # per tool result shown to the model
READ_TOOL = re.compile(
    r"^(get|find|list|search|count|check|lookup|query|fetch|read|view|show|retrieve|avg|average|sum|total|is_|has_)"
    r"|_count$"
)
RULES_FILE = (
    HERE / "simple_agent_rules.md"
)  # general working rules, appended to the task's policy with --rules
AUDIT_FILE = HERE / "simple_agent_audit.md"  # text of the self-audit turn, given once with --audit


class State(TypedDict):
    messages: Annotated[list, add_messages]
    audited: bool  # the self-audit turn was given (or is switched off)
    turns: int  # model calls so far


def build_graph(llm: Any, env: Any, writes: List[dict], audit_text: Optional[str] = None):
    """The graph for one task. ``env`` is the task's EOGTask; ``writes`` collects the write calls for the audit.

    ``audit_text`` is the text of the self-audit turn with a ``{ledger}`` slot; without it the audit node is not
    reached (the caller starts with ``audited`` true).
    """
    tools = [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec.get("description") or spec["name"],
                "parameters": spec.get("inputSchema") or {"type": "object", "properties": {}},
            },
        }
        for spec in env.specs
    ]
    model = llm.bind_tools(tools)

    async def agent(state: State) -> dict:
        reply = await model.ainvoke(state["messages"])
        return {"messages": [reply], "turns": state["turns"] + 1}

    async def run_tools(state: State) -> dict:
        out = []
        for call in state["messages"][-1].tool_calls:  # in the order the model gave them
            result = await env.call(call["name"], call["args"] or {})
            failed = isinstance(result, dict) and "error" in result
            if not READ_TOOL.search(call["name"]):
                writes.append({"tool": call["name"], "args": call["args"], "failed": failed})
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
            if len(text) > RESULT_CHARS:
                text = (
                    text[:RESULT_CHARS]
                    + f"\n[cut: {len(text) - RESULT_CHARS} more characters; narrow the query]"
                )
            out.append(ToolMessage(content=text, tool_call_id=call["id"], name=call["name"]))
        # A call whose arguments are not valid JSON is answered too, so that the model can try again and every call
        # of the assistant message has its tool message.
        for call in getattr(state["messages"][-1], "invalid_tool_calls", None) or []:
            text = f"Error: the arguments of this call are not valid JSON ({call.get('error')}). Call the tool again."
            out.append(
                ToolMessage(content=text, tool_call_id=call.get("id") or "", name=call.get("name") or "")
            )
        return {"messages": out}

    async def audit(state: State) -> dict:
        lines = [
            f"{i}. {w['tool']} {json.dumps(w['args'], ensure_ascii=False)}{'  -> FAILED' if w['failed'] else ''}"
            for i, w in enumerate(writes, 1)
        ]
        ledger = "\n".join(lines) or "(no write was made)"
        return {
            "messages": [HumanMessage(content=(audit_text or "").replace("{ledger}", ledger))],
            "audited": True,
        }

    def after_agent(state: State) -> str:
        if state["turns"] >= MAX_TURNS:
            return END
        last = state["messages"][-1]
        if last.tool_calls or getattr(last, "invalid_tool_calls", None):
            return "tools"
        return END if state["audited"] else "audit"

    graph = StateGraph(State)
    graph.add_node("agent", agent)
    graph.add_node("tools", run_tools)
    graph.add_node("audit", audit)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", after_agent, {"tools": "tools", "audit": "audit", END: END})
    graph.add_edge("tools", "agent")
    graph.add_edge("audit", "agent")
    return graph.compile()


def _dump(message: Any) -> dict:
    row = {"role": message.type, "content": message.content}
    if getattr(message, "tool_calls", None):
        row["tool_calls"] = [{"name": c["name"], "args": c["args"]} for c in message.tool_calls]
    if getattr(message, "name", None):
        row["name"] = message.name
    return row


async def run_task(task_id: str, args: argparse.Namespace, out_dir: Path) -> dict:
    from eog_env import (  # here, not at the top: it needs the gym clone and HERE on sys.path
        EOGTask,
        load_task,
    )

    path = out_dir / f"{task_id}.json"
    arm = arm_of(args)
    if path.exists():
        old = json.loads(path.read_text())
        if (
            old.get("passed") is not None
        ):  # a finished task is not run again; a task that ended in an error is
            if old.get("arm") != arm:
                raise SystemExit(
                    f"{path} was produced with other settings: {old.get('arm')} (now: {arm}). "
                    "Use another --run name; results of different arms do not share a folder."
                )
            return old
    task = load_task(task_id)
    row: Dict[str, Any] = {
        "task": task_id,
        "domain": task.get("domain"),
        "tools": args.tools,
        "arm": arm,
        "passed": None,
        "error": None,
    }
    calls: List[dict] = []
    writes: List[dict] = []
    started = time.time()
    env = EOGTask(task, sink=calls.append)
    try:
        await env.start()
        llm = ChatOpenAI(
            model=args.model,
            base_url=args.base_url,
            temperature=0,
            max_tokens=16000,
            timeout=240,
            max_retries=4,
        )
        row["tools_bound"] = len(env.specs)
        graph = build_graph(llm, env, writes, AUDIT_FILE.read_text() if args.audit else None)
        rules = "\n\n" + RULES_FILE.read_text() if args.rules else ""
        state = await graph.ainvoke(
            {
                "messages": [SystemMessage(task["system_prompt"] + rules), HumanMessage(task["user_prompt"])],
                "audited": not args.audit,
                "turns": 0,
            },
            {"recursion_limit": 4 * MAX_TURNS},
        )
        grade = await env.grade()
        usage = [m.usage_metadata for m in state["messages"] if getattr(m, "usage_metadata", None)]
        row.update(
            passed=bool(grade["passed"]),
            partial=grade["verifiers_passed"] / max(1, grade["verifiers_total"]),
            verifiers=grade["verifiers"],
            turns=state["turns"],
            input_tokens=sum(u.get("input_tokens", 0) for u in usage),
            output_tokens=sum(u.get("output_tokens", 0) for u in usage),
            answer=state["messages"][-1].content,
            tool_calls=calls,
            messages=[_dump(m) for m in state["messages"][1:]],
        )
        # The same fields as a result file of the policy-eval harness, so that policy_eval/paired_trials.py reads it.
        row["score"] = {"pass": row["passed"], "partial": row["partial"], "guardrails_broken": None}
        row["usage_by_component"] = {
            "agent": {
                "input_tokens": row["input_tokens"],
                "output_tokens": row["output_tokens"],
                "model": args.model,
            }
        }
    except Exception as e:  # a gateway or server error: no score, the task is run again on the next start
        row["error"] = f"{type(e).__name__}: {e}"[:1000]
    finally:
        with contextlib.suppress(Exception):
            env.close()
    row["wall_s"] = round(time.time() - started, 1)
    path.write_text(json.dumps(row, indent=1, ensure_ascii=False, default=str))
    mark = "ERROR" if row["error"] else ("pass" if row["passed"] else "FAIL")
    print(
        f"{mark:5s} {row['domain']} {task_id[-8:]} {row['wall_s']}s {row.get('turns', '')} turns", flush=True
    )
    return row


def arm_of(args: argparse.Namespace) -> Dict[str, Any]:
    """What separates one arm from another; stored in each result file and compared before a file is reused."""
    return {
        "model": args.model,
        "tools": args.tools,
        "rules": bool(args.rules),
        "audit": bool(args.audit),
        "verifier_revisions": os.environ.get("EOG_VERIFIER_REVISIONS") == "1",
    }


def task_ids(args: argparse.Namespace) -> List[str]:
    if args.tasks:
        return args.tasks
    sets = json.loads((HERE / "tasks" / "policy_conformance_sets.json").read_text())
    key = {"pc": "selected", "control": "control", "smoke": "smoke"}[args.set]
    return [t for d in args.domains for t in sets[d][key]]


async def main(args: argparse.Namespace) -> None:
    out_dir = Path(args.out) / f"{args.run}_t{args.trial}"
    out_dir.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Semaphore(args.jobs)

    async def one(task_id: str) -> dict:
        async with gate:
            return await run_task(task_id, args, out_dir)

    rows = await asyncio.gather(*(one(t) for t in task_ids(args)))
    print()
    scored = [r for r in rows if r["passed"] is not None]
    for domain in sorted({r["domain"] for r in scored}) + ["all"]:
        part = [r for r in scored if domain in ("all", r["domain"])]
        if part:
            n = sum(r["passed"] for r in part)
            print(
                f"{domain:5s} strict {n}/{len(part)} = {100 * n / len(part):.1f}%   partial {sum(r['partial'] for r in part) / len(part):.3f}"
            )
    errors = [r["task"] for r in rows if r["passed"] is None]
    if errors:
        print(f"no score (run again to retry): {len(errors)}: {' '.join(t[-8:] for t in errors)}")


if __name__ == "__main__":
    load_dotenv(HERE.parents[1] / ".env", override=False)  # keys the shell does not set
    for name, url in SERVERS.items():
        os.environ.setdefault(name, url)
    sys.path.insert(0, str(HERE))
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--set", choices=("pc", "control", "smoke"), default="pc", help="policy sets, control sets or smoke"
    )
    ap.add_argument("--domains", nargs="+", default=["hr", "itsm", "csm"], choices=("hr", "itsm", "csm"))
    ap.add_argument("--tasks", nargs="+", help="task ids, in place of --set")
    ap.add_argument("--trial", type=int, default=1)
    ap.add_argument("--run", default="simple", help="name of the run (results folder)")
    ap.add_argument("--out", default=str(HERE / "simple_agent_results"))
    ap.add_argument("-j", "--jobs", type=int, default=3, help="tasks in parallel")
    ap.add_argument("--model", default=os.environ.get("MODEL_NAME", "deepseek-4-1-flash"))
    ap.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL"))
    ap.add_argument(
        "--tools",
        choices=("all", "oracle"),
        default="all",
        help="every tool of the domain, or the task's own list",
    )
    ap.add_argument(
        "--rules", action="store_true", help=f"append the working rules ({RULES_FILE.name}) to the policy"
    )
    ap.add_argument(
        "--audit", action="store_true", help=f"one self-audit turn before the end ({AUDIT_FILE.name})"
    )
    cli = ap.parse_args()
    os.environ["EOG_ALL_TOOLS"] = "1" if cli.tools == "all" else "0"  # read by eog_env.EOGTask.start
    asyncio.run(main(cli))
