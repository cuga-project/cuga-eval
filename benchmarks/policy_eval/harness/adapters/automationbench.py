"""AutomationBench: the world, tools and rubric of ``automationbench/ab_env.py``. Rules come from the task's data."""

from __future__ import annotations

import datetime as _dt
import functools
import json
import os
import sys
import time
import types
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from ...envs.compose_env import FC_DYNAMIC
from ..result import Score, automationbench_score
from .base import (
    BENCHMARKS,
    RawOutcome,
    agent_tools,
    drive_one_request,
    hooks_kwarg,
    set_entry,
    set_task_ids,
    with_note,
)

if TYPE_CHECKING:
    from cuga.policy_layer.runtime import RunContext, RuntimeParts

HOME = BENCHMARKS / "automationbench"


def _bench() -> Any:
    if str(HOME) not in sys.path:
        sys.path.insert(1, str(HOME))
    import ab_env

    return ab_env


RULE_FILES = {  # general instructions for the agent, each behind a flag that is off by default
    "AB_AGENT_RULES": "automationbench_agent_rules.md",  # read the procedure first, list worksheets, change only what was asked
    "AB_SPAWN_RULES": "automationbench_spawn_rules.md",  # read-only sub-agents (needs DYNACONF_AGENT_SPAWN__ENABLED=true)
    "AB_RECORD_RULES2": "automationbench_record_rules_v2.md",  # 7 general record rules: authority order, exact values, report only what was asked
}


DATE_RULES_FILE = "automationbench_date_rules.md"  # AB_DATE_RULES: one instruction, placed after the date line of AB_SHOW_DATE


def policy_date(task_time: Any, world_time: str, mode: str) -> str:
    """The date the policy checks judge by (``RunContext.world_time``). ``AB_POLICY_DATE`` sets ``mode``:

    - ``task`` (default): the task's world time, and no date for a task that has none. For such a task the intake (and the
      checks that take their date from it) reads the date the request states ("Today is ..."), or has no date. The parts
      that read ``world_time`` directly (gate, ledger, requirements tracker) have no date, so their date rules do not
      apply to it.
    - ``clock``: the world's clock, as before 2026-11-23. A world with no time of its own takes ``datetime.now()``, so the
      checks of such a task got the day of the run, also when the request stated another date (changes.md, 145).
    """
    if mode not in ("task", "clock"):
        raise ValueError(f"AB_POLICY_DATE={mode!r}: use task or clock")
    return world_time if task_time or mode == "clock" else ""


def _world_clock(world_time: str) -> Callable[[], Any]:
    """Run the benchmark's clock at the task's world time. AutomationBench records and tools read ``datetime.now()``
    (and ``time.time()`` for Slack ``ts``), so records the task leaves undated and every write got the wall-clock date
    (a QuickBooks estimate made "today" looked months past its world-time expiry). Only ``automationbench.*`` modules
    are patched; CUGA, polisys and the harness keep the real clock. Each task runs in its own process.

    Returns a function that sets the world-time value on undated fields filled by a bare ``default_factory=
    datetime.now`` (bound at class creation, so the module patch cannot reach it). ``AB_WORLD_CLOCK=0`` turns it off."""
    real, base = _dt.datetime, _dt.datetime.fromisoformat(world_time.replace("Z", "+00:00"))
    base = base if base.tzinfo else base.replace(tzinfo=_dt.timezone.utc)
    start = time.monotonic()

    def world_now(tz: Optional[_dt.tzinfo] = None) -> _dt.datetime:
        t = base + _dt.timedelta(seconds=time.monotonic() - start)
        return t.astimezone(tz) if tz else t.astimezone(_dt.timezone.utc).replace(tzinfo=None)

    class _Meta(type):  # isinstance / issubclass behave as for the real class
        def __instancecheck__(cls, obj: Any) -> bool:
            return isinstance(obj, real)

        def __subclasscheck__(cls, sub: type) -> bool:
            return issubclass(sub, real)

    class WorldDatetime(real, metaclass=_Meta):
        @classmethod
        def now(cls, tz: Optional[_dt.tzinfo] = None) -> _dt.datetime:  # type: ignore[override]
            return world_now(tz)

        @classmethod
        def utcnow(cls) -> _dt.datetime:  # type: ignore[override]
            return world_now()

        @classmethod
        def today(cls) -> _dt.datetime:  # type: ignore[override]
            return world_now()

    world_time_mod = types.SimpleNamespace(
        **{k: getattr(time, k) for k in dir(time) if not k.startswith("__")}
    )
    world_time_mod.time = lambda: world_now(_dt.timezone.utc).timestamp()
    for name, mod in list(sys.modules.items()):
        if not (name == "automationbench" or name.startswith("automationbench.")) or mod is None:
            continue
        if getattr(mod, "datetime", None) is real:
            mod.datetime = WorldDatetime
        if getattr(mod, "time", None) is time:
            mod.time = world_time_mod

    from pydantic import BaseModel

    def fix(obj: Any, seen: set) -> None:
        if id(obj) in seen:
            return
        seen.add(id(obj))
        if isinstance(obj, BaseModel):
            for field, info in type(obj).model_fields.items():
                if field not in obj.model_fields_set and info.default_factory == real.now:
                    obj.__dict__[field] = world_now()  # no validators; marked as set so it keeps this value
                    obj.model_fields_set.add(field)
            for field in type(obj).model_fields:
                fix(getattr(obj, field, None), seen)
        elif isinstance(obj, dict):
            for v in obj.values():
                fix(v, seen)
        elif isinstance(obj, (list, tuple, set)):
            for v in obj:
                fix(v, seen)

    return lambda world: fix(world, set())


def _after(fn: Callable, then: Callable[[], None]) -> Callable:
    @functools.wraps(fn)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        finally:
            then()

    return call


def _compact_json(x: Any) -> Any:
    """A JSON schema without the parts that carry nothing for the model: an optional field's ``anyOf [T, null]`` becomes
    ``T``, and ``default: null`` goes. Names, types, descriptions, enums and required lists stay."""
    if isinstance(x, dict):
        any_of = x.get("anyOf")
        if isinstance(any_of, list) and len(any_of) == 2 and {"type": "null"} in any_of:
            other = [y for y in any_of if y != {"type": "null"}][0]
            x = {**{k: v for k, v in x.items() if k != "anyOf"}, **(other if isinstance(other, dict) else {})}
        return {k: _compact_json(v) for k, v in x.items() if not (k == "default" and v is None)}
    if isinstance(x, list):
        return [_compact_json(v) for v in x]
    return x


class CompactSchema(dict):
    """The compact JSON schema the model reads (AB_TOOL_SCHEMA_COMPACT), used as a tool's ``args_schema``. It is a dict, so
    LangChain sends it as it is, and it survives CUGA rebuilding the tool (only ``args_schema`` is copied). It still answers
    the pydantic calls CUGA makes on ``args_schema`` (fields, schema, validation) from the tool's own model."""

    def __init__(self, schema: Dict[str, Any], model: Any):
        super().__init__(schema)
        self.pydantic_model = model

    @property
    def model_fields(self) -> Any:
        return self.pydantic_model.model_fields

    def model_json_schema(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return dict(self)

    def schema(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return dict(self)

    def model_validate(self, obj: Any, *args: Any, **kwargs: Any) -> Any:
        return self.pydantic_model.model_validate(obj, *args, **kwargs)

    def parse_obj(self, obj: Any) -> Any:
        return self.pydantic_model.model_validate(obj)


@functools.lru_cache(maxsize=None)
def _compact_tool_class() -> type:
    from langchain_core.tools import StructuredTool

    class CompactTool(StructuredTool):
        """A tool whose ``args_schema`` is a ``CompactSchema`` and that runs as ``original``: its ``func`` is the
        original's, and LangChain's run path (``invoke``, ``ainvoke``, ``run``) goes to the original's ``run``, which
        parses the arguments with the original's pydantic model."""

        original: Any = None

        def run(self, *args: Any, **kwargs: Any) -> Any:
            return self.original.run(*args, **kwargs)

        async def arun(self, *args: Any, **kwargs: Any) -> Any:
            return await self.original.arun(*args, **kwargs)

    return CompactTool


def compact_tool(tool: Any) -> Any:
    """The same tool with a compact schema sent to the model (AB_TOOL_SCHEMA_COMPACT, off by default). Only that schema
    changes. CUGA calls a bound tool in two ways: without hooks it calls the tool's function itself, which is the original's
    function here (positional arguments, errors and the tool log as without the switch); behind its hook wrapper it calls
    ``tool.ainvoke``, which runs the original tool (its pydantic parsing and its errors).

    One case differs: in CodeAct mode with hooks, CUGA's hook wrapper maps positional arguments by the fields of a pydantic
    ``args_schema`` only, so a positional call of a compact tool fails there. In function-calling mode, which the arms use,
    every call passes keywords."""
    from langchain_core.tools import StructuredTool
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from pydantic import BaseModel

    model = getattr(tool, "args_schema", None)
    if (  # sync tools with a pydantic schema, as since the switch was added; others stay as they are
        not isinstance(tool, StructuredTool)
        or not (isinstance(model, type) and issubclass(model, BaseModel))
        or tool.func is None
        or tool.coroutine is not None
    ):
        return tool
    schema = _compact_json(convert_to_openai_tool(tool)["function"]["parameters"])
    return _compact_tool_class()(
        name=tool.name,
        description=tool.description,
        args_schema=CompactSchema(schema, model),
        func=tool.func,
        return_direct=tool.return_direct,
        metadata=tool.metadata,
        tags=tool.tags,
        original=tool,
    )


def check_usage(models: List[Any]) -> Dict[str, Dict[str, Any]]:
    """Usage rows (as ``run.usage_rows`` merges them) of the check models an adapter builds outside the runtime: one row
    per component, with the model's name, calls and tokens. A check that made no call still has its row, with zeros."""
    rows: Dict[str, Dict[str, Any]] = {}
    for component, model in models:
        row = rows.setdefault(
            component, {"model": model.model_name, "calls": 0, "input_tokens": 0, "output_tokens": 0}
        )
        for k in ("calls", "input_tokens", "output_tokens"):
            row[k] += (getattr(model, "usage", {}) or {}).get(k, 0) or 0
    return rows


def _extra_tools(log: List[Dict[str, Any]], now: str = "") -> List[Any]:
    """Agent tools behind a switch, off by default: AB_CALC_TOOL=1 adds the calculator (helpers/calc_tool.py). ``now``:
    the world's time, so the calculator's now() and today() match the apps' clock."""
    if not os.environ.get("AB_CALC_TOOL"):
        return []
    from helpers.calc_tool import calc_tool

    from .base import logged_tools

    return logged_tools([calc_tool(now)], log)


def _with_agent_rules(system: str) -> str:
    """Add the instruction files whose flag is set. Added to the agent's instructions only; policy checks do not read
    them as policy."""
    extra = [
        (Path(__file__).parent / name).read_text().strip()
        for flag, name in RULE_FILES.items()
        if os.environ.get(flag)
    ]
    return "\n\n".join([system, *extra] if system else extra)


class AutomationBenchAdapter:
    benchmark = "automationbench"
    python = HOME / ".venv" / "bin" / "python"
    python_flags = ()
    env_bench = "automationbench"
    env_extra: Dict[
        str, Any
    ] = {  # every tool of each app the agent searches for (audit: AB_FC_BIND, AB_SHORTLISTER)
        **FC_DYNAMIC,
        **(
            {"DYNACONF_ADVANCED_FEATURES__CUGA_LITE_FC_DYNAMIC_TOOLS": os.environ["AB_FC_BIND"]}
            if os.environ.get("AB_FC_BIND")
            else {}
        ),
        **(
            {
                "DYNACONF_SHORTLISTER__STRATEGY": os.environ["AB_SHORTLISTER"],
                "DYNACONF_SHORTLISTER__THRESHOLD": "0",
                "DYNACONF_SHORTLISTER__MAX_RESULTS": "5",
            }
            if os.environ.get("AB_SHORTLISTER")
            else {}
        ),
        # AB_FIND_TOOLS_COMPACT=1: CUGA's short find_tools result (advanced_features.cuga_lite_find_tools_compact; needs
        # a CUGA that has the setting). An entry of this adapter's env, so other benchmarks do not get it and env_hash
        # covers it.
        **(
            {"DYNACONF_ADVANCED_FEATURES__CUGA_LITE_FIND_TOOLS_COMPACT": "true"}
            if os.environ.get("AB_FIND_TOOLS_COMPACT")
            else {}
        ),
    }
    grace = 300.0
    default_timeout = 1800.0  # as the old runner
    # switches whose default the parent records in switch_hash (run.py): AB_POLICY_DATE changed the policy date on
    # 2026-11-23, so a folder from before it, with the switch unset, does not match a run of today
    switch_defaults = {"AB_POLICY_DATE": "task"}
    toolset = (
        os.environ.get("AB_TOOLSET") or "full"
    )  # all 549 tools; CUGA has to find the ones the task needs (audit: limited_zapier)

    def __init__(self, run_dir: Optional[Path] = None, set_id: Optional[str] = None, run: str = ""):
        self.run_dir, self.run_name = run_dir, run
        self.log: List[Dict[str, Any]] = []
        self.check_models: List[Any] = []  # (component, model) of the checks built in _hooks
        self.policy_text_errors: List[str] = []  # found_policy_text calls that raised

    def task_ids(self, set_id: str) -> List[str]:
        return set_task_ids(set_entry(set_id, (self.benchmark,)))

    async def prepare(self, task_id: str) -> "RunContext":
        from cuga.backend.activity_tracker.tracker import ActivityTracker
        from cuga.policy_layer.intake import discovery_tools
        from cuga.policy_layer.runtime import RunContext

        bench = _bench()
        self.task_id = task_id
        task = bench.load_task(task_id)
        system = "\n\n".join(m["content"] for m in task["prompt"] if m["role"] == "system")
        user = "\n\n".join(m["content"] for m in task["prompt"] if m["role"] == "user")
        fns = bench.toolset_functions(self.toolset, task["info"])  # imports the tool and schema modules first
        # AB_LISTING_TOOLSET (off by default): the polisys listing, the records index and the decision check read the
        # world with this tool set (e.g. "full"), not with the agent's. With the task tool list (AB_TOOLSET=limited_zapier)
        # the agent's tools often cannot list records, so the listing found no records in many tasks. The agent's tools
        # do not change.
        listing_toolset = os.environ.get("AB_LISTING_TOOLSET")
        lfns = bench.toolset_functions(listing_toolset, task["info"]) if listing_toolset else None
        task_time = ((task["info"].get("initial_state") or {}).get("meta") or {}).get("current_time")
        fix = None
        if task_time and os.environ.get("AB_WORLD_CLOCK", "1") != "0":
            import automationbench.runner  # noqa: F401  (build_world imports it; patch it too)
            import automationbench.schema.world  # noqa: F401

            fix = _world_clock(str(task_time))
        self.world, self.info, self.initial = bench.build_world(task["info"])
        if fix:
            fix(self.world)
            fns = [_after(fn, lambda: fix(self.world)) for fn in fns]
            if lfns is not None:
                lfns = [_after(fn, lambda: fix(self.world)) for fn in lfns]
        if lfns is None:
            lfns = fns
        self.fns = lfns  # the listing, AB_SHOW_RECORDS and the decision check read the world with them
        self.request_text = "\n\n".join(m["content"] for m in task["prompt"] if m["role"] == "user")
        self.tools = [bench.make_tool(fn, self.world, self.log) for fn in fns]
        self.app_by_tool = {fn.__name__: bench.tool_app(fn) for fn in fns}
        # the world's clock: the task's world time, and the day of the run for a task that has none
        world_time = str(self.world.meta.current_time or "").replace("Z", "+00:00")
        ActivityTracker().current_date = world_time or None
        if os.environ.get("AB_SHOW_DATE") and world_time:  # audit: the agent sees the world's date
            date_line = f"Current date and time: {world_time}"
            if os.environ.get("AB_DATE_RULES"):  # off by default: how to use that date (needs AB_SHOW_DATE)
                date_line += ". " + (Path(__file__).parent / DATE_RULES_FILE).read_text().strip()
            system = f"{date_line}\n\n{system}"
        by_name = {fn.__name__: fn for fn in fns}
        extra: Dict[str, Any] = {}
        if "data_list" in getattr(
            RunContext, "__dataclass_fields__", {}
        ):  # snapshots before sources.listing lack it
            from cuga.policy_layer.ruleset import is_write_tool

            from .automationbench_listing import list_world

            world = self.world
            extra["data_list"] = lambda: list_world(lfns, world, bench.tool_app, is_write_tool)[0]
        if "tool_apps" in getattr(
            RunContext, "__dataclass_fields__", {}
        ):  # notes.read_first: which app each tool is
            extra["tool_apps"] = dict(self.app_by_tool)
        return RunContext(
            task_id=task_id,
            request=user,
            system_prompt=system,
            tool_specs=[
                {
                    "name": t.name,
                    "description": t.description or "",
                    "inputSchema": t.args_schema.model_json_schema() if t.args_schema else {},
                    "app": self.app_by_tool.get(t.name),
                }
                for t in self.tools
            ],
            world_time=policy_date(
                task_time,
                world_time,
                os.environ.get("AB_POLICY_DATE", self.switch_defaults["AB_POLICY_DATE"]),
            ),
            data_search=[
                (n, (lambda q, fn=by_name[n]: fn(world=self.world, query=q))) for n in discovery_tools(fns)
            ],
            policy_version=task_id,
            message_tool="",
            **extra,
        )

    async def run(self, parts: "RuntimeParts", ctx: "RunContext", timeout: float) -> RawOutcome:
        from cuga.sdk import CugaAgent
        from helpers.app_tools_provider import AppToolsProvider

        turns: List[Dict[str, Any]] = []
        live: List[Dict[str, Any]] = []
        tools = agent_tools(parts, self.tools, self.log, turns, live) + _extra_tools(
            self.log, str(self.world.meta.current_time or "").replace("Z", "+00:00")
        )
        if os.environ.get(
            "AB_TOOL_SCHEMA_COMPACT"
        ):  # experiment, off by default: fewer tokens per model call
            tools = [compact_tool(t) for t in tools]
        agent = CugaAgent(
            tool_provider=AppToolsProvider(
                tools,
                # real app names, as in AppWorld; the policy layer's own tools: app "policy", or no app with
                # AB_POLICY_TOOLS_NO_APP=1 (bound from the first model call in dynamic binding)
                lambda t: self.app_by_tool.get(
                    t.name, "" if os.environ.get("AB_POLICY_TOOLS_NO_APP") else "policy"
                ),
                # audit: one line per app, made once from tool names and descriptions only (AB_APP_DESC)
                json.loads((Path(__file__).parents[3] / "automationbench/app_descriptions.json").read_text())
                if os.environ.get("AB_APP_DESC")
                else None,
            ),
            special_instructions=with_note(_with_agent_rules(ctx.system_prompt), parts.system_note) or None,
            cuga_folder=str(Path(self.run_dir) / ".cuga" / self.task_id),
            auto_load_policies=False,
            filesystem_sync=False,
            enable_knowledge=False,
            **self._hooks(parts),
        )
        thread = f"ab-{self.task_id}"
        out = await drive_one_request(agent, parts, ctx.request, thread, timeout, turns, live, self.log)
        out.usage.update(check_usage(self.check_models))
        if self.policy_text_errors:  # a check that ran without the found rules: the result says so
            out.extra["policy_text_errors"] = self.policy_text_errors
        return out

    def _check_model(self, component: str, model: str) -> Any:
        """A model for a check this adapter builds itself (decision check, final review). The runtime does not see these
        models, so the adapter keeps them and reports their tokens with the outcome (``check_usage``)."""
        from cuga.policy_layer.llm import openai_json_model

        made = openai_json_model(model, timeout=180, max_tokens=16000)
        made.component = component  # the name of its calls in the Langfuse trace (langfuse_trace.py)
        self.check_models.append((component, made))
        return made

    def _policy_text(self, intake: Any) -> str:
        """The policy text the checks read: the given rules file's shown text; with AB_POLICY_TEXT_INTAKE=1 and no rules
        file (experiment, off by default), the rules the live intake found so far ("" while it has found none). ``_hooks``
        stops the run at setup when the intake or its ``found_policy_text`` is missing. An exception of
        ``found_policy_text`` is not swallowed: it goes to the check that asked, and the result keeps it
        (``policy_text_errors``)."""
        hook = getattr(self, "_rules_hook", None)
        if hook is not None:
            return getattr(hook, "_text", "") or ""
        if not os.environ.get("AB_POLICY_TEXT_INTAKE"):
            return ""
        try:
            return intake.found_policy_text() or ""
        except Exception as exc:
            self.policy_text_errors.append(f"{type(exc).__name__}: {exc}"[:500])
            raise

    def _hooks(self, parts: "RuntimeParts") -> Dict[str, Any]:
        """The policy layer's hooks, plus experimental polisys hooks, each behind a switch that is off by default:
        AB_SHOW_RECORDS (data overview), AB_DECISION_CHECK / AB_ONE_MESSAGE (decision check, one-message hold),
        AB_NO_PROGRESS=<n> (a note after n failed or empty calls in a row of one tool), AB_FINISH_REVIEW (final review;
        AB_FINISH_POLICY_QUOTES also keeps items quoted from the found policy) and AB_RULES_FILE=<dir> (the task's given
        rules in the rule format; AB_RULES_MODE picks the layers, default plain,every,clear3,ownnote). AB_SHOW_RECORDS=pick shows an index of the records in
        place of the records themselves. AB_POLICY_TEXT_INTAKE=1: with no rules file, the checks read the rules the
        live intake found."""
        kw = hooks_kwarg(parts)
        intake = (getattr(parts, "components", None) or {}).get("intake")
        if (
            os.environ.get("AB_POLICY_TEXT_INTAKE")
            and not os.environ.get("AB_RULES_FILE")
            and not callable(getattr(intake, "found_policy_text", None))
        ):  # the checks would run with no policy text, and the run would still look like one with the found rules
            missing = (
                "the profile has no intake (sources.data)"
                if intake is None
                else f"the intake ({type(intake).__name__}) has no found_policy_text (a polisys without it)"
            )
            raise ValueError(f"AB_POLICY_TEXT_INTAKE=1 needs the live intake's found_policy_text: {missing}")
        policy_text = functools.partial(self._policy_text, intake)
        if os.environ.get(
            "AB_SHOW_RECORDS"
        ):  # experiment, off by default: the records read at the start, at every call
            from cuga.policy_layer.experimental.guidance.records_view import RecordsViewHooks
            from cuga.policy_layer.ruleset import is_write_tool

            from .automationbench_listing import list_world

            fns, world, bench = self.fns, self.world, _bench()
            log = Path(self.run_dir) / ".cuga" / self.task_id / "records_view.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            data = lambda: list_world(fns, world, bench.tool_app, is_write_tool)[0]  # noqa: E731
            audit = lambda e: log.open("a").write(json.dumps(e) + "\n")  # noqa: E731
            # "pick": an index of the records (one line each), and up to AB_SHOW_RECORDS_CHARS characters of the records
            # picked for the request in full (0: the index only)
            if os.environ["AB_SHOW_RECORDS"] == "pick":
                from cuga.policy_layer.experimental.guidance.records_pick import RecordsPickHooks

                view = RecordsPickHooks(
                    data,
                    request=self.request_text,
                    full_chars=int(os.environ.get("AB_SHOW_RECORDS_CHARS", "20000")),
                    audit=audit,
                )
            else:
                view = RecordsViewHooks(
                    data, int(os.environ.get("AB_SHOW_RECORDS_CHARS", "90000")), audit=audit
                )
            kw = {"hooks": list(kw.get("hooks") or []) + [view]}
        if os.environ.get("AB_DECISION_CHECK") or os.environ.get("AB_ONE_MESSAGE"):
            # experiment, off by default: polisys checks of the agent's record decisions (a model, quote-checked) and of
            # a second message to the same recipient (code, held once); polisys experimental/checks/decision_check.py
            from cuga.policy_layer.experimental.checks.decision_check import DecisionCheckHooks
            from cuga.policy_layer.ruleset import is_write_tool

            from .automationbench_listing import list_world

            dlog = Path(self.run_dir) / ".cuga" / self.task_id / "decision_check.jsonl"
            dlog.parent.mkdir(parents=True, exist_ok=True)
            fns, world, bench = self.fns, self.world, _bench()
            check = DecisionCheckHooks(
                self.request_text,
                self._check_model(
                    "decision_check", os.environ.get("AB_DECISION_CHECK_MODEL", "deepseek-4-1-flash")
                ),
                policy_fn=policy_text,
                data_fn=lambda: "\n".join(
                    json.dumps(r, default=str, ensure_ascii=False)
                    for recs in list_world(fns, world, bench.tool_app, is_write_tool)[0].values()
                    for r in recs
                ),
                is_write=is_write_tool,
                decisions=bool(os.environ.get("AB_DECISION_CHECK")),
                **({"strict": True} if os.environ.get("AB_DECISION_CHECK_STRICT") else {}),
                one_message=bool(os.environ.get("AB_ONE_MESSAGE")),
                audit=lambda e: dlog.open("a").write(json.dumps(e, default=str) + "\n"),
            )
            kw = {"hooks": list(kw.get("hooks") or []) + [check]}
        if os.environ.get("AB_NO_PROGRESS"):
            # experiment, off by default: a note to the agent after AB_NO_PROGRESS calls in a row of the same tool that
            # failed or found nothing (code only, once per tool); polisys experimental/guidance/no_progress.py
            repeats = int(os.environ["AB_NO_PROGRESS"])
            if repeats < 2:
                raise ValueError(f"AB_NO_PROGRESS={repeats}: use the number of calls in a row, 2 or more")
            from cuga.policy_layer.experimental.guidance.no_progress import NoProgressHooks

            nlog = Path(self.run_dir) / ".cuga" / self.task_id / "no_progress.jsonl"
            nlog.parent.mkdir(parents=True, exist_ok=True)
            guard = NoProgressHooks(
                repeats=repeats, audit=lambda e: nlog.open("a").write(json.dumps(e, default=str) + "\n")
            )
            kw = {"hooks": list(kw.get("hooks") or []) + [guard]}
        if os.environ.get("AB_FINISH_POLICY_QUOTES") and not os.environ.get("AB_FINISH_REVIEW"):
            raise ValueError(
                "AB_FINISH_POLICY_QUOTES=1 is an option of the final review: set AB_FINISH_REVIEW=1 too"
            )
        if os.environ.get(
            "AB_FINISH_REVIEW"
        ):  # experiment, off by default: one quote-checked review before the reply
            from cuga.policy_layer.experimental.finish.finish_review import FinishReviewHooks
            from cuga.policy_layer.ruleset import is_write_tool

            rlog = Path(self.run_dir) / ".cuga" / self.task_id / "finish_review.jsonl"
            rlog.parent.mkdir(parents=True, exist_ok=True)
            review = FinishReviewHooks(
                self.request_text,
                self._check_model(
                    "finish_review", os.environ.get("AB_FINISH_REVIEW_MODEL", "deepseek-4-1-flash")
                ),
                is_write_tool,
                audit=lambda e: rlog.open("a").write(json.dumps(e) + "\n"),
                policy_fn=policy_text,
                # experiment, off by default: a skip based on the record's own data stands; no write a rule forbids
                **({"narrow": True} if os.environ.get("AB_FINISH_REVIEW_NARROW") else {}),
                # experiment, off by default: also keep a review item whose quote is a sentence of the found company
                # policy, not only of the request (needs a polisys whose FinishReviewHooks has policy_quotes)
                **({"policy_quotes": True} if os.environ.get("AB_FINISH_POLICY_QUOTES") else {}),
            )
            kw = {"hooks": list(kw.get("hooks") or []) + [review]}
        folder = os.environ.get("AB_RULES_FILE")
        if not folder:
            return kw
        if not Path(folder).is_dir():  # a wrong path would run the arm without its rules
            raise ValueError(f"AB_RULES_FILE is not a folder: {folder}")
        f = Path(folder) / f"{self.task_id}.json"
        if not f.exists():  # the arm would mix tasks with rules and tasks without, and nothing would show it
            raise FileNotFoundError(f"AB_RULES_FILE: no rules file for task {self.task_id} in {folder}")
        from cuga.policy_layer.experimental.guidance.given_rules.rules_file import RulesFileHooks

        world = self.world
        audit = Path(self.run_dir) / ".cuga" / self.task_id / "rules_audit.jsonl"
        audit.parent.mkdir(parents=True, exist_ok=True)
        hook = RulesFileHooks(
            json.loads(f.read_text()),
            json.loads(world.model_dump_json()),
            set(os.environ.get("AB_RULES_MODE", "plain,every,clear3,ownnote").split(",")),
            world_fn=lambda: json.loads(world.model_dump_json()),
            tool_app=dict(self.app_by_tool),
            audit_path=str(audit),
        )
        self._rules_hook = hook  # the review (AB_FINISH_REVIEW) reads the rules text it showed
        return {"hooks": list(kw.get("hooks") or []) + [hook]}

    async def grade(self) -> Score:
        score = automationbench_score(_bench().score(self.world, self.info, self.initial))
        if score is None:
            raise RuntimeError("the rubric gave no partial credit")
        return score

    def close(self) -> None:
        return None
