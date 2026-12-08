"""The CUGA configuration of a τ³ run: what the adapter gives CUGA besides tau2's tools and policy.

A TOML file (``cuga_config.toml`` next to ``run_tau3.py`` is the default) with three tables:

* ``[sdk]``     — ``CugaAgent(...)`` arguments (the tools and ``special_instructions`` come from tau2);
* ``[prompt]``  — ``append_file``: files whose paragraphs follow the agent instruction (``worker.AGENT_INSTRUCTION``),
  in order, each a relative path inside the TOML's directory;
* ``[adapter]`` — the adapter's features, one empty table each (``[adapter.calculator]``); a feature without
  its table is off.

The configuration's hash covers the TOML and every file it appends. CUGA's own settings are not set here: the
harness fixes the ones a faithful run needs (``relay_agent.HARNESS_ENV``). Stdlib only — loaded in tau2's
environment.
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SECTIONS = {"sdk", "prompt", "adapter"}
SDK_KEYS = {
    "execution_mode",
    "step_discipline",
    "enable_knowledge",
    "enable_citations",
    "enable_skills",
    "final_answer",
}
PROMPT_KEYS = {"append_file"}
# The adapter's features; each runs in the CUGA worker (worker.py) and takes no options.
ADAPTER_FEATURES = {
    "calculator",  # a local calculate tool (calculator.py)
    "compare_options",  # a local compare_options tool (comparison.py); reads no data
    # a local check_limit tool (limits.py); it counts this conversation's own accepted calls, reads no other data
    "check_limit",
    "omit_optional_text",  # calls leave out optional string arguments (optional_text.py)
}


class CugaConfigError(ValueError):
    """A configuration file that cannot be used as written."""


@dataclass(frozen=True)
class CugaConfig:
    path: Path
    sha256: str
    sdk: dict[str, Any] = field(default_factory=dict)
    instruction: str | None = None  # None: worker.AGENT_INSTRUCTION as it is
    adapter: dict[str, Any] = field(default_factory=dict)  # feature -> {} (no options)
    prompt_files: tuple[str, ...] = ()  # [prompt] append_file, as written

    def provenance(self) -> dict[str, str]:
        """What a run records about the configuration (results.json ``llm_args_agent`` and the manifest)."""
        return {"cuga_config": self.path.name, "cuga_config_sha256": self.sha256[:12]}


# Settings that shape CugaLite's function-calling behaviour, shown by describe() (full list in the dump).
KEY_SETTINGS = (
    (
        "turn",
        (
            "advanced_features.cuga_lite_max_steps",
            "advanced_features.cuga_lite_step_discipline",
            "advanced_features.max_tool_calls_per_run",
            "advanced_features.tool_call_timeout",
        ),
    ),
    (
        "context",
        (
            "context_summarization.enabled",
            "context_summarization.trigger_fraction",
            "context_summarization.keep_last_n_messages",
            "advanced_features.message_window_limit",
            "advanced_features.execution_output_max_length",
            "advanced_features.variables_summary_max_length",
        ),
    ),
    (
        "prompting",
        (
            "advanced_features.cuga_lite_fc_prompt_fragments",
            "advanced_features.cuga_lite_enable_few_shots",
            "advanced_features.reflection_enabled",
            "advanced_features.pre_execute_verify_enabled",
            "advanced_features.cuga_lite_nl_auto_continue",
        ),
    ),
    (
        "memory",
        ("evolve.enabled", "policy.enabled", "policy.auto_load_policies", "skills.enabled"),
    ),
)


def _get(tree: dict[str, Any], dotted: str) -> Any:
    node: Any = tree
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return "—"
        node = node[part]
    return node


def describe(loaded: dict[str, Any], config: CugaConfig, dump_path: Path | None = None) -> str:
    """A readable summary of what the worker reported CUGA loaded (``ready`` event ``config``)."""
    if "error" in loaded:
        return f"CUGA configuration could not be read: {loaded['error']}"
    agent = dict(loaded["sdk"]["CugaAgent"])
    special = agent.pop("special_instructions")
    tools = agent.pop("tools")
    local_tools = agent.pop("local_tools", [])
    agent.pop("callbacks", None)
    args = ", ".join(f"{k}={v!r}" for k, v in agent.items())
    model = loaded["model"]
    client = dict(model.get("client") or {})
    client.pop("model_name", None)
    client_class = client.pop("class", "?")
    sent = " · ".join(f"{k} {v}" for k, v in client.items()) or "provider defaults"
    lines = [
        f"CUGA configuration {config.path.name} (sha {config.sha256[:12]}) · CUGA {loaded.get('cuga_version')}",
        f"  CugaAgent({args},",
        f"            tools=[{len(tools) - len(local_tools)} from tau2"
        + "".join(f" + {name} (adapter, runs in the worker)" for name in local_tools)
        + "], callbacks=[token usage],",
        f"            special_instructions = instruction ({len(special['instruction'])} chars)"
        f" + tau2 policy ({special['policy_chars']} chars, verbatim))",
        f"  model     {model['name']} via {model['endpoint']} ({client_class})",
        f"            every call sends: {sent}",
        f"            CUGA treats it as a reasoning model: {model.get('treated_as_reasoning_model', '?')}",
        "  adapter   "
        + (
            "; ".join(loaded["adapter"])
            if isinstance(loaded.get("adapter"), dict) and loaded["adapter"]
            else "none"
        ),
    ]
    settings = loaded["settings"]
    for group, keys in KEY_SETTINGS:
        values = " · ".join(f"{key.removeprefix('advanced_features.')} {_get(settings, key)}" for key in keys)
        lines.append(f"  {group:<9} {values}")
    files = [Path(f["path"]).name for f in loaded.get("settings_files", []) if f.get("exists")]
    lines.append(f"  files     {', '.join(files)} (+ DYNACONF_* overrides)")
    if dump_path is not None:
        lines.append(f"  full dump {dump_path}")
    return "\n".join(lines)


def _check_keys(section: str, table: Any, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(table, dict):
        raise CugaConfigError(f"[{section}] must be a table")
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise CugaConfigError(f"[{section}] has unknown keys {unknown}; known: {sorted(allowed)}")
    return dict(table)


def load(path: Path) -> CugaConfig:
    """Read and check one configuration file."""
    path = Path(path)
    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise CugaConfigError(f"{path}: {exc}") from exc
    unknown = sorted(set(data) - SECTIONS)
    if unknown:
        raise CugaConfigError(f"{path}: unknown top-level keys {unknown}; known: {sorted(SECTIONS)}")
    sdk = _check_keys("sdk", data.get("sdk", {}), SDK_KEYS)
    prompt = _check_keys("prompt", data.get("prompt", {}), PROMPT_KEYS)
    adapter = _check_keys("adapter", data.get("adapter", {}), ADAPTER_FEATURES)
    for feature, options in adapter.items():
        _check_keys(f"adapter.{feature}", options, set())

    digest = hashlib.sha256(raw)
    instruction = None
    names: list[str] = []
    if "append_file" in prompt:
        names = prompt["append_file"]
        names = [names] if isinstance(names, str) else names
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise CugaConfigError("[prompt] append_file is a file name or a non-empty list of file names")
        parts = []
        home = path.parent.resolve()
        for name in names:
            target = (home / name).resolve()
            if Path(name).is_absolute() or not target.is_relative_to(home):
                raise CugaConfigError(
                    f"[prompt] append_file {name} must be a relative path inside the configuration's directory"
                )
            part_raw = target.read_bytes()
            digest.update(part_raw)  # the configuration is the TOML and the text it points to
            part = part_raw.decode("utf-8").strip()
            if not part:
                raise CugaConfigError(f"[prompt] append_file {name} is empty")
            parts.append(part)
        from cuga_tau3.worker import AGENT_INSTRUCTION  # stdlib-only at import time

        instruction = AGENT_INSTRUCTION.rstrip() + "\n" + "\n".join(parts)

    return CugaConfig(
        path=path.resolve(),
        sha256=digest.hexdigest(),
        sdk=sdk,
        instruction=instruction,
        adapter=adapter,
        prompt_files=tuple(names),
    )
