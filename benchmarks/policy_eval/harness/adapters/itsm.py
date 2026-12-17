"""IT service tasks of EnterpriseOps-Gym: the database, tools and verifiers of ``enterpriseops_gym/eog_env.py``. Each task is
on one policy version; the profile's ``{policy}`` is that version."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from ...envs.compose_env import FC_DYNAMIC
from ..result import Score, itsm_score
from .base import (
    BENCHMARKS,
    GATE_PYTHON,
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

HOME = BENCHMARKS / "enterpriseops_gym"
_P = "DYNACONF_ADVANCED_FEATURES__"
# cuga turns find_tools on when the agent has more tools than ``shortlisting_tool_threshold`` (default 35). 120 is above
# the tool count of every domain here (89 to 93) and below cuga's limit on bound tools (128).
NO_TOOL_SEARCH_THRESHOLD = 120


def _tool_search_settings() -> Dict[str, Any]:
    """Tool binding settings of the child process, all off by default.

    EOG_ALL_TOOLS=1 gives the agent every tool of the domain (eog_env.py), so find_tools turns on and binds every tool of
    each searched app. EOG_FC_BIND overrides the binding (true = only the found tools, "apps" = every tool of each app
    searched). EOG_FT_NAMES=1 makes a find_tools result end with the names of the app's other tools; it needs a cuga that
    has ``cuga_lite_find_tools_names_list``. EOG_FT_COMPACT=1 makes a find_tools result short (per tool its name, a cut
    description and the parameter names); it needs a cuga that has ``cuga_lite_find_tools_compact``, and is meant for a
    binding that gives the found tools their full schema (EOG_ALL_TOOLS=1). A switch is on only with the value 1.
    EOG_VERIFIER_REVISIONS=1 grades with the corrected checks of tasks/verifier_revisions.json (eog_env.load_task);
    without it the grading is the published one.
    EOG_NO_TOOL_SEARCH=1 (experiment, off by default) keeps find_tools off: it raises ``shortlisting_tool_threshold``
    above the tool count, so in function calling cuga binds every tool of the domain at each model call. It needs
    EOG_ALL_TOOLS=1 and stops the run without it: with the task's selected tools alone (19 at most) find_tools is off
    already, and the switch would only give the same agent another arm name. EOG_FC_BIND, EOG_FT_NAMES and
    EOG_FT_COMPACT are settings of find_tools and stop the run when set with it."""
    env = os.environ
    out: Dict[str, Any] = {}
    if env.get("EOG_NO_TOOL_SEARCH") == "1":
        if env.get("EOG_ALL_TOOLS") != "1":
            raise RuntimeError(
                "EOG_NO_TOOL_SEARCH=1 needs EOG_ALL_TOOLS=1: without it the agent has only the task's selected tools, "
                "find_tools is off already, and the switch changes nothing"
            )
        clash = [
            n for n in ("EOG_FC_BIND", "EOG_FT_NAMES", "EOG_FT_COMPACT") if env.get(n) not in (None, "", "0")
        ]
        if clash:
            raise RuntimeError(
                f"EOG_NO_TOOL_SEARCH=1 cannot be combined with {clash}: they are find_tools settings"
            )
        out[_P + "SHORTLISTING_TOOL_THRESHOLD"] = NO_TOOL_SEARCH_THRESHOLD
        return out
    if env.get("EOG_ALL_TOOLS") == "1":
        out.update(FC_DYNAMIC)
    if env.get("EOG_FC_BIND"):
        out[_P + "CUGA_LITE_FC_DYNAMIC_TOOLS"] = env["EOG_FC_BIND"]
    if env.get("EOG_FT_NAMES") == "1":
        out[_P + "CUGA_LITE_FIND_TOOLS_NAMES_LIST"] = "true"
    if env.get("EOG_FT_COMPACT") == "1":
        out[_P + "CUGA_LITE_FIND_TOOLS_COMPACT"] = "true"
    return out


WORK_RULES_FILE = "eog_work_rules.md"


def _work_rules() -> str:
    """EOG_WORK_RULES=1 (experiment, off by default): the working rules of ``eog_work_rules.md`` next to this file,
    appended after the task's policy in the system prompt. The file holds six rules: which records a request means;
    every value the request states goes into a field of a record that is written; values and conditions the policy
    sets; a consequence the policy calls automatic is done by the agent when its own write is the event; a name is
    matched to an existing record under a close name before anything is created, and a missing precondition is added;
    an action the policy forbids is not done, and the rest of the request is. It names no task, record or value of
    the benchmark. Without the switch the prompt is unchanged.

    Measured together with the write check (``_write_check_hook``, named findings with the model ruling) against no
    rules, in two alternating runs (DeepSeek 4.1 Flash, 3 trials, in-sample: the rules were written from failures on
    these tasks). Policy sets (87 tasks), strict pass: 64.8% against 56.3% (2026-12-15, 2 SE = 6.1) and 64.4% against
    53.6% (2026-12-16, 2 SE = 5.8). Control sets (70 tasks): 70.0% against 67.6% and 67.6% against 70.0%, no harm in
    strict pass or partial score. The runs do not separate the rules from the check. Three of the rules alone (stated
    values, required consequences, close names; commit 6f8836e) gave 61.3% against 55.2% on the policy sets on
    2026-12-10. Two more rules (deferred steps, quoted text) were tried in one trial and dropped after the log reading.

    Known side effects: the agent links an SLA to incidents it creates where no request asks for it (57 calls against
    9 on the policy sets, 9 against 0 on the control sets, 2026-12-16); the pass rate did not drop. "Spelled
    differently" in the close-names rule made the agent reuse a user whose email differed from the requested one by
    one character, where the request asked to create the user."""
    if os.environ.get("EOG_WORK_RULES") != "1":
        return ""
    return (Path(__file__).parent / WORK_RULES_FILE).read_text().strip()


def _finish_review_hook(ctx: "RunContext", run_dir: Path) -> Any:
    """EOG_FINISH_REVIEW=1 (experiment, off by default): one review when the agent first wants to finish (polisys
    ``experimental/finish/finish_review.py``). A model compares the request with the calls the agent made and its reply,
    with the task's policy (the system prompt) as the reason a skip can be correct. An item counts only when it copies the
    request sentence that asks for it; only then the agent gets one more turn. The model is the agent's own, or
    EOG_FINISH_REVIEW_MODEL. Each review is logged in ``finish_review.jsonl`` of the task's working folder.
    EOG_FINISH_REVIEW_OPTS turns on options of the review (``_review_options``)."""
    try:
        from cuga.policy_layer.experimental.finish.finish_review import FinishReviewHooks
    except ImportError as e:
        raise RuntimeError(
            "EOG_FINISH_REVIEW needs a snapshot whose polisys has experimental/finish/finish_review.py"
        ) from e
    from cuga.policy_layer.llm import openai_json_model
    from cuga.policy_layer.tool_kind import is_write_tool

    model = os.environ.get("EOG_FINISH_REVIEW_MODEL") or ctx.agent_model or os.environ.get("MODEL_NAME")
    if not model:
        raise RuntimeError(
            "EOG_FINISH_REVIEW: no model name (EOG_FINISH_REVIEW_MODEL or the agent's MODEL_NAME)"
        )
    log = Path(run_dir) / "finish_review.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)

    def audit(event: Dict[str, Any]) -> None:
        with log.open("a") as f:
            f.write(json.dumps(event, default=str) + "\n")

    options: Dict[str, Any] = {name: True for name in _review_options()}
    if options.get("check_values"):
        allowed = _allowed_values(ctx.tool_specs or [])
        options["allowed_values"] = lambda tool: allowed.get(tool, {})
    review_model = openai_json_model(model, timeout=180, max_tokens=16000)
    review_model.component = "finish_review"  # its name in the Langfuse trace (langfuse_trace.py)
    try:
        return FinishReviewHooks(
            ctx.request,
            review_model,
            is_write_tool,
            audit=audit,
            policy_fn=lambda: ctx.system_prompt or "",
            **options,
        )
    except TypeError as e:
        raise RuntimeError(
            "EOG_FINISH_REVIEW_OPTS needs a snapshot whose polisys final review has these options: " + str(e)
        ) from e


def _write_check_hook(ctx: "RunContext", run_dir: Path) -> Any:
    """EOG_WRITE_CHECK=1 (experiment, off by default): the check of ``eog_write_check.py`` before each write call. It
    stops a call once when the request names another allowed value for an argument, or when the call sets an optional
    argument with a default to a value that nothing states. Each stop is logged in ``write_check.jsonl`` of the task's
    working folder. EOG_WRITE_CHECK_CONFIRM=1: a model rules on each "named" finding before the call is stopped (is
    the word about the record this call writes?); the model is the agent's own, or EOG_WRITE_CHECK_MODEL."""
    from cuga.policy_layer.tool_kind import is_write_tool

    from .eog_write_check import make_hook

    log = Path(run_dir) / "write_check.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)

    def audit(event: Dict[str, Any]) -> None:
        with log.open("a") as f:
            f.write(json.dumps(event, default=str) + "\n")

    # EOG_WRITE_CHECK_KINDS=named limits the check to one kind of finding (comma list; unset is both)
    kinds = [k for k in os.environ.get("EOG_WRITE_CHECK_KINDS", "").split(",") if k] or None
    confirm = None
    if os.environ.get("EOG_WRITE_CHECK_CONFIRM") == "1":
        from cuga.policy_layer.llm import openai_json_model

        model = os.environ.get("EOG_WRITE_CHECK_MODEL") or ctx.agent_model or os.environ.get("MODEL_NAME")
        if not model:
            raise RuntimeError(
                "EOG_WRITE_CHECK_CONFIRM: no model name (EOG_WRITE_CHECK_MODEL or the agent's MODEL_NAME)"
            )
        # 8000: with 2000 an answer after long reasoning came back empty
        confirm = openai_json_model(model, timeout=90, max_tokens=8000)
        confirm.component = "write_check"  # its name in the Langfuse trace (langfuse_trace.py)
    return make_hook(
        ctx.request,
        lambda: ctx.system_prompt or "",
        ctx.tool_specs or [],
        is_write_tool,
        audit=audit,
        kinds=kinds,
        confirm=confirm,
    )


def _tools_in_run(
    task: Dict[str, Any], agent_specs: List[Dict[str, Any]], env: Optional[Dict[str, str]] = None
) -> List[str]:
    """The tools of the run, as the policy layer sees them: the task's selected tools, or with EOG_ALL_TOOLS=1 every tool
    the agent gets (``eog_env.py``: the domain's tools without the task's restricted ones). A component that writes per
    tool (tool notes, policy lines) must cover what the agent can call: notes on the selected tools alone would mark
    them, and would drop a remedy tool outside that list."""
    env = os.environ if env is None else env
    if env.get("EOG_ALL_TOOLS") == "1":
        return [t["name"] for t in agent_specs]
    return list(task["selected_tools"])


REVIEW_OPTIONS = ("show_data", "bind_quote", "minimal_fix", "check_values", "offered_steps")


def _review_options(env: Optional[Dict[str, str]] = None) -> List[str]:
    """EOG_FINISH_REVIEW_OPTS (experiment, off by default): a comma-separated list of options of the final review, each
    one a flag of polisys ``FinishReviewHooks``. ``show_data``: the reviewer sees write results and read results.
    ``bind_quote``: an item names the words of its request sentence. ``minimal_fix``: the follow-up asks for the smallest
    change. ``check_values``: a write whose value differs from the one the request states is an item; the reviewer
    gets the values each tool accepts. ``offered_steps``: a step the final reply leaves undone is an item. Without the
    variable the review runs as before. A name that is not an option stops the run."""
    env = os.environ if env is None else env
    names = [n.strip() for n in (env.get("EOG_FINISH_REVIEW_OPTS") or "").split(",") if n.strip()]
    unknown = [n for n in names if n not in REVIEW_OPTIONS]
    if unknown:
        raise RuntimeError(
            f"EOG_FINISH_REVIEW_OPTS: unknown option {unknown}; the options are {list(REVIEW_OPTIONS)}"
        )
    return [n for n in REVIEW_OPTIONS if n in names]


def _allowed_values(tool_specs: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per tool and argument: the values the schema lists (``enum``), else the argument's description as a text."""
    out: Dict[str, Dict[str, Any]] = {}
    for spec in tool_specs:
        props = ((spec.get("inputSchema") or {}).get("properties") or {}) if isinstance(spec, dict) else {}
        args: Dict[str, Any] = {}
        for a, p in props.items():
            if isinstance(p, dict) and p.get("enum"):
                args[a] = list(p["enum"])
            elif isinstance(p, dict) and p.get("description"):
                args[a] = str(p["description"])
        if args and spec.get("name"):
            out[spec["name"]] = args
    return out


class ItsmAdapter:
    benchmark = "itsm"
    python = GATE_PYTHON
    python_flags = ()
    env_bench = "itsm"
    env_extra: Dict[str, Any] = _tool_search_settings()
    grace = 300.0
    default_timeout = 1200.0  # as the old runner

    def __init__(self, run_dir: Optional[Path] = None, set_id: Optional[str] = None, run: str = ""):
        self.run_dir, self.run_name = run_dir, run
        self.log: List[Dict[str, Any]] = []
        self.env: Any = None

    def task_ids(self, set_id: str) -> List[str]:
        return set_task_ids(set_entry(set_id, (self.benchmark,)))

    async def prepare(self, task_id: str) -> "RunContext":
        from cuga.policy_layer.runtime import RunContext

        if str(HOME) not in sys.path:
            sys.path.insert(1, str(HOME))
        from eog_env import EOGTask, load_task

        self.task_id = task_id
        task = load_task(task_id)
        self.env = EOGTask(task, sink=self.log.append)
        await self.env.start()
        self.env.sink = None  # platform-side lookup: not part of the agent's trajectory
        me = await self.env.call("get_user", {"user_id": self.env.user_info.get("user_id")})
        self.env.sink = self.log.append
        return RunContext(
            task_id=task_id,
            request=task["user_prompt"],
            system_prompt=task["system_prompt"],
            tool_specs=json.loads((HOME / f"tasks/{task.get('domain') or 'itsm'}_tools.json").read_text()),
            tools_in_run=_tools_in_run(task, self.env.specs),
            principal={
                "id": self.env.user_info.get("user_id"),
                "role": me.get("role") if isinstance(me, dict) else None,
            },
            policy_version=task["_policy_hash"],
            message_tool="",
        )

    async def run(self, parts: "RuntimeParts", ctx: "RunContext", timeout: float) -> RawOutcome:
        from cuga.sdk import CugaAgent
        from helpers.app_tools_provider import AppToolsProvider

        turns: List[Dict[str, Any]] = []
        live: List[Dict[str, Any]] = []
        added = {t.name for t in parts.tools}
        # Action list of the policy version (harness/action_list.py): off unless EOG_ACTION_LIST = prompt | tool.
        from ..action_list import from_env

        actions = from_env("EOG", self.benchmark, ctx.policy_version, ctx.tools_in_run)
        bench_tools, note = self.env.langchain_tools(), parts.system_note
        if actions is not None and actions.mode == "tool":
            bench_tools = actions.wrap(bench_tools)
        elif actions is not None and actions.prompt_text():
            note = f"{note}\n\n{actions.prompt_text()}" if note else actions.prompt_text()
        rules = _work_rules()
        if rules:
            note = f"{note}\n\n{rules}" if note else rules
        agent = CugaAgent(
            tool_provider=AppToolsProvider(
                agent_tools(parts, bench_tools, self.log, turns, live),
                lambda t: "policy" if t.name in added else self.env.app_name(),
            ),
            special_instructions=with_note(ctx.system_prompt, note),
            cuga_folder=str(Path(self.run_dir) / ".cuga" / self.task_id[-8:]),
            auto_load_policies=False,
            filesystem_sync=False,
            enable_knowledge=False,
            **self._hooks(parts, ctx),
        )
        thread = f"eog-{self.task_id}"
        out = await drive_one_request(agent, parts, ctx.request, thread, timeout, turns, live, self.log)
        if actions is not None:
            out.extra["action_list"] = actions.report()
        return out

    def _hooks(self, parts: "RuntimeParts", ctx: "RunContext") -> Dict[str, Any]:
        """The policy layer's hooks, plus the write check when EOG_WRITE_CHECK is set (``_write_check_hook``) and the
        final review when EOG_FINISH_REVIEW is set (``_finish_review_hook``)."""
        kw = hooks_kwarg(parts)
        if os.environ.get("EOG_WRITE_CHECK") == "1":
            kw = {
                "hooks": list(kw.get("hooks") or [])
                + [_write_check_hook(ctx, Path(getattr(ctx, "out_dir", None) or self.run_dir))]
            }
        if os.environ.get("EOG_FINISH_REVIEW") == "1":
            kw = {
                "hooks": list(kw.get("hooks") or [])
                + [_finish_review_hook(ctx, Path(getattr(ctx, "out_dir", None) or self.run_dir))]
            }
        return kw

    async def grade(self) -> Score:
        score = itsm_score(await self.env.grade())
        if score is None:
            raise RuntimeError("the verifiers gave no result")
        return score

    def close(self) -> None:
        if self.env is not None:
            self.env.close()


class CsmAdapter(ItsmAdapter):
    """Customer service (CSM) tasks of EnterpriseOps-Gym: same environment and grading, the CSM server and tools."""

    benchmark = "csm"
    env_bench = "csm"


class HrAdapter(ItsmAdapter):
    """HR service delivery tasks of EnterpriseOps-Gym: same environment and grading, the HR server and tools."""

    benchmark = "hr"
    env_bench = "hr"
