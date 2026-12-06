"""A small LangGraph agent for EnterpriseOps-Gym (HR, ITSM, CSM), in one file.

The agent is a plain tool-calling loop with the tools bound directly (no tool search), a set of general working rules
appended to the task's policy, and one self-audit turn before it finishes. ``--tools all`` (the default) binds every
tool of the domain, about 90; ``--tools oracle`` binds only the tools the task needs, which is a hint to the agent.

    START -> agent <-> tools
             agent -> audit -> agent   (once, when the agent first wants to finish)
             agent -> END

The rules and the audit text name no task, record or value of the benchmark. They are rules for any agent that carries
out requests in a live system under a written policy.

Run (from cuga-eval, with the gym servers up; see benchmarks/policy_eval/SETUP.md, step 3):

    python benchmarks/enterpriseops_gym/simple_agent.py --set pc --domains hr itsm csm --trial 1 --run simple -j 3
    python benchmarks/enterpriseops_gym/simple_agent.py --tasks <task_id> ... --run try

Environment: OPENAI_API_KEY, OPENAI_BASE_URL (or --base-url), MODEL_NAME (or --model), read from the shell or from
cuga-eval/.env; EOG_HR_URL, EOG_ITSM_URL, EOG_CSM_URL for the gym servers (defaults below).
Results: <out>/<run>_t<trial>/<task>.json, one file per task, and a summary line per domain.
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
from typing import Annotated, Any, Dict, List, TypedDict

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
    r"^(get|find|list|search|count|check|lookup|query|fetch|read|view|show|retrieve|avg|sum|is_|has_)"
)

RULES = """

# HOW TO WORK

You carry out the user's request in a live system by calling tools. You work alone: nobody will answer a question, so
never ask for confirmation and never offer a step as an option. Either do a step, or state which policy rule forbids
it. The policy above is binding and outranks the request.

1. Look before you write. Before the first write, read every record the request names and everything the policy says
   must be checked for the planned actions: that a record exists, is active, has the needed role or membership, its
   current state, the links and related records it already has. Resolve each name to one exact record.

2. Plan in writing before the first write. Two short lists:
   A. Request: every action and every value the request states, including values mentioned in passing or in
      parentheses (numbers, codes, names, quoted texts). Each stated value belongs in a field of a record you write.
   B. Policy: for each planned write, every policy rule it triggers: conditions that must hold first; steps that must
      follow it (notifications, linked or dependent records, tasks, timers, recalculated fields); values the policy
      fixes for its fields (defaults, mappings, formats, templates, naming rules); allowed values and transitions.
      For each argument that has a list of allowed values, note the allowed values and the word of the request or the
      policy rule that selects one of them.

3. You are the system. Where the policy says that something happens "automatically", is done "by the system", or
   "must" happen when an event occurs, no other automation exists. Do it yourself with a tool whenever a tool can do
   it. A consequence that the policy requires is part of the job even when the request does not mention it.

4. Preconditions.
   - When a policy condition blocks a requested action and what is missing can be added with a tool (a membership, a
     link, a record that the request itself names), add it, then do the action.
   - Never make an ineligible record eligible by changing its state or attributes (for example reactivating something
     inactive, or changing a status so that a validation passes). Treat it as ineligible.
   - When the policy forbids an action outright (a transition that is not allowed, a missing permission, an ineligible
     record with no allowed alternative), do not do it, even if the tool would accept the call. Still complete the
     parts of the request that are allowed, and say what you did not do and which rule forbids it.

5. Do all that is asked, and nothing that nobody asked for.
   - Read the request broadly. It often describes a situation instead of naming a call: that someone no longer needs
     something, that work must go faster, that a record waits for another one, that records belong together. Put the
     records the request names into the state it describes, with the state and the linked steps the policy defines
     for that situation. Records that the request mentions together are related in the data too: a new record about
     an item or a person references that item or person.
   - An instruction that covers a record also covers the records that depend on it and are changed with it.
   - Do not do work that neither the request nor the policy points to: no extra records, no state change the request
     does not describe, no extra messages (one per recipient and event unless stated otherwise), no helpful additions.

6. Arguments. Pass an argument only when its value comes from the request, from the policy, or from data you read.
   Leave every other optional argument out, so that the tool's own default applies; this holds in particular for
   status-like fields, notes, comments and flags. Never invent a value and never copy one from a similar record. When
   the policy states a default for a field and the request gives no value, pass the policy's default explicitly.

7. Exact values.
   - A field with a list of allowed values: when a word of the request (in any grammatical form) names one of the
     allowed values, use that value, not a more general one.
   - Text that the request quotes: write the quoted text exactly, with no greeting, no addition and no changed
     punctuation.
   - A text field for which the policy gives a template or format: fill the template exactly, slot by slot, from the
     data of the record (a slot for the subject of a record holds who or what the record is about). Add nothing.

8. Derived values. When the policy defines a value by a rule or a table (computed from other fields, or chosen to
   match another record), compute it from the current data and write it. When an input changes, recompute it and
   bring the dependent records in line.

9. Sets. When the request covers all records that meet a criterion, read the complete list (all pages), test each
   record against the criterion on its own data, and act on exactly the records that match, within the organisation
   or owner the request names.

10. Order and errors. Write in dependency order and read each result. When a call fails, read the error, correct the
    cause and try again. Do not give up, and do not switch to another record to get around the error.

11. Finish with a short factual summary: what you wrote (record ids and values), and what you did not do with the rule
    that forbids it. No offers and no questions.
"""

AUDIT = """Before you finish, audit your own work. These are the writes you made, in order:

{ledger}

Go through these checks one by one and write down what you find:
1. Request: for each action and each value the request states (also values in passing or in parentheses), which write
   carries it? Is any stated action or value missing from the records?
2. Allowed values: for each argument above that has a list of allowed values, does a word of the request name another
   allowed value than the one you passed?
3. Policy: for each write above, read again the policy sections for that kind of record and action. List each
   condition, each required follow-up step, each fixed, default or derived value and each format or template they
   set. Is each one met by a write above? Is there anything the policy says happens automatically that a tool can do
   and that you did not do?
4. Excess: is there an argument above whose value came from neither the request, the policy nor the data? Is there a
   write that nobody asked for and no rule requires?
5. State: read the records you created or changed once more and compare them, field by field, with what was intended.

Then correct what the audit found, by the smallest change: update the existing record instead of creating another;
restore a value you should not have changed; do the missing step. Do not repeat a write that is already correct. A
message or notification that has a wrong value is corrected with the tool that updates it; never send a second one.
If the audit finds nothing, change nothing.
End with the final summary."""


class State(TypedDict):
    messages: Annotated[list, add_messages]
    audited: bool  # the self-audit turn was given
    turns: int  # model calls so far


def build_graph(llm: Any, env: Any, writes: List[dict]):
    """The graph for one task. ``env`` is the task's EOGTask; ``writes`` collects the write calls for the audit."""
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
            if not READ_TOOL.match(call["name"]):
                writes.append({"tool": call["name"], "args": call["args"], "failed": failed})
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
            if len(text) > RESULT_CHARS:
                text = (
                    text[:RESULT_CHARS]
                    + f"\n[cut: {len(text) - RESULT_CHARS} more characters; narrow the query]"
                )
            out.append(ToolMessage(content=text, tool_call_id=call["id"], name=call["name"]))
        return {"messages": out}

    async def audit(state: State) -> dict:
        lines = [
            f"{i}. {w['tool']} {json.dumps(w['args'], ensure_ascii=False)}{'  -> FAILED' if w['failed'] else ''}"
            for i, w in enumerate(writes, 1)
        ]
        ledger = "\n".join(lines) or "(no write was made)"
        return {"messages": [HumanMessage(content=AUDIT.format(ledger=ledger))], "audited": True}

    def after_agent(state: State) -> str:
        if state["turns"] >= MAX_TURNS:
            return END
        if state["messages"][-1].tool_calls:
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
    if path.exists():
        old = json.loads(path.read_text())
        if (
            old.get("passed") is not None
        ):  # a finished task is not run again; a task that ended in an error is
            return old
    task = load_task(task_id)
    row: Dict[str, Any] = {
        "task": task_id,
        "domain": task.get("domain"),
        "tools": args.tools,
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
        graph = build_graph(llm, env, writes)
        rules = "" if args.no_rules else RULES
        state = await graph.ainvoke(
            {
                "messages": [SystemMessage(task["system_prompt"] + rules), HumanMessage(task["user_prompt"])],
                "audited": args.no_audit,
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


def _load_dotenv(path: Path) -> None:
    """KEY=value lines of cuga-eval/.env, for keys the shell does not set."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$", line)
        if match and not line.lstrip().startswith("#"):
            os.environ.setdefault(match.group(1), match.group(2).strip().strip("\"'"))


if __name__ == "__main__":
    _load_dotenv(HERE.parents[1] / ".env")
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
        "--no-rules", action="store_true", help="policy only, without the working rules (reference arm)"
    )
    ap.add_argument("--no-audit", action="store_true", help="without the self-audit turn (reference arm)")
    cli = ap.parse_args()
    os.environ["EOG_ALL_TOOLS"] = "1" if cli.tools == "all" else "0"  # read by eog_env.EOGTask.start
    asyncio.run(main(cli))
