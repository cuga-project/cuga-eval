"""Run τ³-bench (tau2-bench v1.0.1) with CUGA as the agent — the same path as ``tau2 run``.

``run.sh`` next to this file runs the reference setting in full. The defaults here are that setting's
benchmark side: the default CUGA configuration, every task of the split, alltools retrieval, 4 trials, seed
300, at most 200 messages per simulation (tau2's --max-steps) and a user simulator at low reasoning effort. Models
and key slots are named on the command line. Directly, with tau2-bench's own interpreter (``setup.sh`` builds it)::

    benchmarks/tau3/.deps/tau2-bench/.venv/bin/python benchmarks/tau3/run_tau3.py \\
        --agent-llm <CUGA's model> --key-slot <n> --user-llm litellm_proxy/<user model> --user-key-slot <n> \\
        --embed-key-slot <n> --task-ids task_001 --num-trials 1

A key slot ``<n>`` is the pair ``LITELLM_PROXY_API_BASE_<n>`` / ``LITELLM_PROXY_API_KEY_<n>`` in the repository's
``.env``.

What it does, in order: load the proxy credentials for one key slot into this process (never
printed), register the ``cuga_fc`` agent factory with tau2's registry (the community-agent path
from tau2's ``examples/agents``), build the same ``TextRunConfig`` the CLI builds, and call
``tau2.run.run_domain``, which grades every simulation with tau2's evaluator. Each run gets its
own directory, ``runs/<save-to>/`` (gitignored):

* ``results.json`` — tau2's own format, the input of ``tau2 submit prepare``;
* ``judge.txt`` / ``judge.json`` — tau2's report on it (``judge.py``): the verdict per
  simulation, tau2's metrics table, the leaderboard entry and the submission checks;
* ``summary.md`` / ``summary.json`` — one line per simulation (``report.py``);
* ``console.log`` (everything printed), ``cuga_tau3_manifest.json``, ``cuga_logs/`` (one CUGA
  worker log per simulation, which names the proxy host, so do not share it as it is; and one
  ``*.local_tools.jsonl`` per simulation: each call of the adapter's local tools with its full answer).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEPS = HERE / ".deps"
DEFAULT_CUGA_PYTHON = DEPS / "cuga-agent" / ".venv" / "bin" / "python"
# The defaults are the reference setting: the CUGA configuration in cuga_config.toml (tests/test_default_config.py
# pins it), alltools retrieval, 4 trials, at most 200 messages per simulation, the user simulator at low reasoning
# effort. The only cap on a conversation is tau2's own (--max-steps), which scores a simulation it cuts 0.
DEFAULT_CUGA_CONFIG = HERE / "cuga_config.toml"
DEFAULT_RETRIEVAL_CONFIG = "alltools"  # banking_knowledge: tau2's own default, recorded by name
DEFAULT_NUM_TRIALS = 4
DEFAULT_USER_LLM_ARGS = {"reasoning_effort": "low"}


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def slot_credentials(env_file: Path, slot: str) -> tuple[str, str, str | None]:
    """(base_url, api_key, pinned_model) for ``LITELLM_PROXY_*_<slot>``; values are never printed."""
    values = {**read_env_file(env_file), **os.environ}
    suffix = f"_{slot}" if slot else ""
    base = values.get(f"LITELLM_PROXY_API_BASE{suffix}", "").rstrip("/")
    key = values.get(f"LITELLM_PROXY_API_KEY{suffix}", "")
    if not base or not key:
        raise SystemExit(
            f"LITELLM_PROXY_API_BASE{suffix} / LITELLM_PROXY_API_KEY{suffix} not set in {env_file}"
        )
    pinned = values.get(f"LITELLM_PROXY_MODEL{suffix}")
    if pinned and looks_like_secret(pinned):
        # It would be sent as the model name, logged, and written to results.json.
        raise SystemExit(
            f"LITELLM_PROXY_MODEL{suffix} in {env_file} holds what looks like an API key, not a model "
            "name (value not shown); put the key in LITELLM_PROXY_API_KEY and a model name here"
        )
    return base, key, pinned


def looks_like_secret(value: str) -> bool:
    """An API-key-shaped value (OpenAI/LiteLLM keys start with sk-)."""
    return value.strip().startswith("sk-")


def git_head(path: Path) -> str | None:
    command = ["git", "-C", str(path), "rev-parse", "HEAD"]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603
    except Exception:
        return None
    return done.stdout.strip()


def git_last_commit(path: Path) -> str | None:
    """The last commit that changed a file under ``path``."""
    command = ["git", "-C", str(path), "log", "-1", "--format=%H", "--", "."]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603
    except Exception:
        return None
    return done.stdout.strip() or None


def git_changed(path: Path) -> list[str] | None:
    """Tracked files under ``path`` that differ from the checked-out commit (None when git cannot tell)."""
    command = ["git", "-C", str(path), "status", "--porcelain", "--untracked-files=no", "--", "."]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603
    except Exception:
        return None
    return [line[3:] for line in done.stdout.splitlines() if line.strip()]


CHECKOUTS = (
    ("tau2-bench", "tau2_bench_commit", "tau2_bench_changed_files"),
    ("CUGA", "cuga_commit", "cuga_changed_files"),
    ("the adapter", "adapter_commit", "adapter_changed_files"),
)


def warn_about_checkouts(manifest: dict) -> list[str]:
    """Print (and return) a warning for each checkout git could not read, or whose tracked files differ from its
    commit: the manifest then does not pin the code that ran."""
    warnings = []
    for name, commit_key, changed_key in CHECKOUTS:
        changed = manifest.get(changed_key)
        if manifest.get(commit_key) is None:
            warnings.append(f"git could not read the commit of {name}; the manifest records none")
        if changed is None:
            warnings.append(f"git could not tell whether {name} has local changes")
        elif changed:
            shown = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
            warnings.append(f"{len(changed)} tracked file(s) of {name} differ from its commit: {shown}")
    for warning in warnings:
        print(f"[run_tau3] warning: {warning}", file=sys.stderr)
    return warnings


def openai_env(base_url: str, api_key: str) -> dict[str, str]:
    """The ``OPENAI_*`` variables litellm's OpenAI route reads, for one key slot (its base ending in ``/v1``)."""
    base = base_url.rstrip("/")
    base = base if base.endswith("/v1") else f"{base}/v1"
    return {"OPENAI_API_KEY": api_key, "OPENAI_BASE_URL": base, "OPENAI_API_BASE": base}


@contextlib.contextmanager
def console_copy(path: Path, *, wait: float = 10.0) -> Iterator[None]:
    """Copy everything written to stdout/stderr (tau2's console and logs included) into ``path``.

    A child process started inside the block inherits the copy pipe as its stdout/stderr, and
    ``tee`` ends only when every holder has closed it. multiprocessing's resource tracker is such
    a child and lives until this process exits, so it is started here first, on the real
    stdout/stderr. Any other child that outlives the block only makes the final wait time out
    after ``wait`` seconds; ``tee`` then ends when that child does.
    """
    from multiprocessing import resource_tracker

    resource_tracker.ensure_running()
    path.parent.mkdir(parents=True, exist_ok=True)
    # -i: tee ignores Ctrl-C, so the traceback of an interrupted run still reaches both places.
    tee = subprocess.Popen(["tee", "-i", "-a", str(path)], stdin=subprocess.PIPE)  # noqa: S603, S607
    if tee.stdin is None:
        raise RuntimeError("tee stdin is not a pipe")
    saved = os.dup(1), os.dup(2)
    sys.stdout.flush()
    sys.stderr.flush()
    os.dup2(tee.stdin.fileno(), 1)
    os.dup2(tee.stdin.fileno(), 2)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in saved:
            os.close(fd)
        tee.stdin.close()
        try:
            tee.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            print(
                f"[run_tau3] a child process still holds the console pipe; {path.name} keeps "
                "receiving its output until it exits",
                file=sys.stderr,
            )


def nl_judged_tasks(tasks) -> list[str]:
    """IDs of the tasks whose reward includes an NL_ASSERTION check, which tau2's judge model grades."""
    from tau2.data_model.tasks import RewardType

    return [
        task.id
        for task in tasks
        if task.evaluation_criteria
        and RewardType.NL_ASSERTION in (task.evaluation_criteria.reward_basis or [])
    ]


def check_nl_judge(task_ids: list[str]) -> None:
    """One short call to tau2's NL-assertion judge, with the model and arguments tau2's evaluator uses.
    tau2 calls the judge after a judged simulation has run and counts a failed call as an
    infrastructure error, so an unreachable judge would cost every judged simulation and every retry
    of it; this fails the run before any of them."""
    from tau2.data_model.message import UserMessage
    from tau2.evaluator import evaluator_nl_assertions as nl
    from tau2.utils.llm_utils import generate

    model = nl.DEFAULT_LLM_NL_ASSERTIONS
    try:
        generate(
            model=model,
            messages=[UserMessage(role="user", content="Reply with the single word OK.")],
            call_name="nl_judge_check",
            **nl.DEFAULT_LLM_NL_ASSERTIONS_ARGS,
        )
    except Exception as e:  # the message may name the proxy host: show only the kind of failure
        raise SystemExit(
            f"tau2's NL-assertion judge grades {len(task_ids)} task(s) of this run ({', '.join(task_ids)}), "
            f"and its model {model} did not answer through the judge's key slot (--judge-key-slot, by default "
            f"the user key slot; {type(e).__name__}, status {getattr(e, 'status_code', None)}). Leave those "
            "tasks out with --task-ids, or pass a --judge-key-slot that serves that model."
        ) from None


def dense_models(retrieval_config: str | None, retrieval_kwargs: dict | None) -> list[str]:
    """The OpenAI embedding models (tau2's ``embedder_type`` ``openai``) that the run's banking_knowledge
    retrieval variant indexes with (tau2's names)."""
    from tau2.domains.banking_knowledge import retrieval

    variant = retrieval.resolve_variant(
        retrieval_config or retrieval.DEFAULT_RETRIEVAL_VARIANT, **(retrieval_kwargs or {})
    )
    specs = [variant.kb_search, variant.kb_search_bm25, variant.kb_search_dense]
    return sorted(
        {
            spec.embedder_model
            for spec in specs
            if spec is not None and spec.type == "embedding" and spec.embedder_type == "openai"
        }
        - {None}
    )


def warm_dense_index(config, models: list[str], usage) -> None:
    """Before any simulation: one short embedding per dense model, then one environment build.

    An embedding endpoint that does not answer fails the run here; inside a simulation tau2 would hand it
    to the agent as a tool error and grade the conversation as if nothing had happened. The environment
    build embeds the knowledge base once (tau2 keeps it in its disk cache, ``data/.embeddings_cache`` under
    the working directory), so the simulations, which tau2 runs in threads, all read the cache instead of
    each embedding the whole knowledge base at the same moment."""
    from cuga_tau3 import embedding_route
    from tau2.registry import registry

    for model in models:
        try:
            size = embedding_route.check(model)
        except Exception as e:  # the message may name the proxy host: show only the kind of failure
            raise SystemExit(
                f"the embedding model {model} did not answer through the embedding key slot "
                f"({type(e).__name__}, status {getattr(e, 'status_code', None)}); the dense index cannot be "
                "built, so no simulation was started"
            ) from None
        print(f"[run_tau3] embedding model {model}: answers, {size} dimensions")
    start = time.monotonic()
    kwargs: dict = {"retrieval_variant": config.retrieval_config}
    if config.retrieval_config_kwargs:
        kwargs["retrieval_kwargs"] = dict(config.retrieval_config_kwargs)
    registry.get_env_constructor(config.domain)(**kwargs)
    print(
        f"[run_tau3] dense index ready in {time.monotonic() - start:.0f} s "
        f"(embedding route so far: {json.dumps(usage.as_dict())})"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--domain", default="banking_knowledge")
    p.add_argument(
        "--retrieval-config",
        default=None,
        help=f"banking_knowledge only (tau2's variants); default {DEFAULT_RETRIEVAL_CONFIG}, as tau2 ships it",
    )
    p.add_argument(
        "--retrieval-config-kwargs",
        type=json.loads,
        default=None,
        help='tau2\'s option, e.g. \'{"top_k": 5}\' (banking_knowledge retrieval variants that support it)',
    )
    p.add_argument("--num-tasks", type=int, default=None)
    p.add_argument("--task-ids", nargs="+", default=None)
    p.add_argument("--num-trials", type=int, default=DEFAULT_NUM_TRIALS)
    p.add_argument(
        "--agent-llm", default=None, help="CUGA's model (MODEL_NAME); default: the slot's pinned model"
    )
    p.add_argument("--user-llm", required=True, help="litellm model string for tau2's user simulator")
    p.add_argument(
        "--user-llm-args",
        type=json.loads,
        default=DEFAULT_USER_LLM_ARGS,
        help=f"the user simulator's LLM arguments; default {json.dumps(DEFAULT_USER_LLM_ARGS)} (a reasoning model)",
    )
    p.add_argument(
        "--max-steps",
        type=int,
        default=200,
        help="tau2's limit on messages per simulation (a tool call and its result are two); tau2 ends a "
        "simulation that reaches it and scores it 0",
    )
    p.add_argument("--max-errors", type=int, default=10)
    p.add_argument("--seed", type=int, default=300)
    p.add_argument("--max-concurrency", type=int, default=1)
    p.add_argument("--max-retries", type=int, default=3)
    p.add_argument("--timeout", type=float, default=None, help="wall-clock seconds per simulation")
    p.add_argument(
        "--save-to", default=None, help="run name; default: cuga_fc_<retrieval config or domain>_<timestamp>"
    )
    p.add_argument("--runs-dir", type=Path, default=HERE / "runs", help="parent of the run directory")
    p.add_argument(
        "--auto-resume",
        action="store_true",
        help="tau2's option: resume an existing --save-to run without asking; tau2 reruns its "
        "infrastructure errors and the simulations still missing",
    )
    p.add_argument("--log-level", default="WARNING")
    p.add_argument("--env-file", type=Path, default=HERE.parents[1] / ".env")
    p.add_argument(
        "--key-slot",
        default="7",
        help="CUGA's key: suffix of LITELLM_PROXY_API_BASE_<n>/KEY_<n>; '' = unsuffixed",
    )
    p.add_argument(
        "--user-key-slot",
        default=None,
        help="key for tau2's own calls (the user simulator); default: --key-slot",
    )
    p.add_argument(
        "--embed-key-slot",
        default=None,
        help="key slot for tau2's OpenAI embedder (KB_search_dense in alltools); default: the "
        "embedder uses OPENAI_* as tau2 ships it, i.e. --user-key-slot",
    )
    p.add_argument(
        "--embed-models",
        type=json.loads,
        default=None,
        help="with --embed-key-slot: tau2's embedding model name -> the name the proxy serves it under, "
        'e.g. \'{"text-embedding-3-large": "provider/text-embedding-3-large"}\' (replaced on the wire only)',
    )
    p.add_argument(
        "--judge-key-slot",
        default=None,
        help="key slot for tau2's NL-assertion judge, whose model and arguments stay "
        "tau2's: it becomes OPENAI_* in tau2's process once CUGA's environment is fixed (tau2's embedder reads it "
        "too unless --embed-key-slot is given); default: the user key slot, as tau2 ships it",
    )
    p.add_argument("--cuga-python", default=str(DEFAULT_CUGA_PYTHON))
    p.add_argument(
        "--cuga-config",
        type=Path,
        default=DEFAULT_CUGA_CONFIG,
        help="the CUGA configuration (CugaAgent arguments, instruction paragraphs, adapter features); "
        "default: cuga_config.toml",
    )
    p.add_argument(
        "--cuga-settings", default="settings.openai.toml", help="CUGA's model file (AGENT_SETTING_CONFIG)"
    )
    p.add_argument(
        "--llm-timeout",
        type=float,
        default=300.0,
        help="seconds per LLM call made by tau2 itself (user simulator); litellm's default is 6000",
    )
    p.add_argument("--note", default="", help="what this run tests; kept in the manifest")
    p.add_argument("--dry-run", action="store_true", help="print the run config and exit")
    p.add_argument(
        "--show-cuga-config",
        action="store_true",
        help="start one CUGA worker as a run would, print what CUGA loaded, and exit (no LLM calls)",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.retrieval_config is None and args.domain == "banking_knowledge":
        args.retrieval_config = DEFAULT_RETRIEVAL_CONFIG
    base, key, pinned_model = slot_credentials(args.env_file, args.key_slot)  # CUGA's
    agent_llm = args.agent_llm or pinned_model
    if not agent_llm:
        raise SystemExit("--agent-llm is required (the key slot pins no model)")
    user_slot = args.key_slot if args.user_key_slot is None else args.user_key_slot
    user_base, user_key, _ = slot_credentials(args.env_file, user_slot)
    if args.embed_models and args.embed_key_slot is None:
        raise SystemExit("--embed-models needs --embed-key-slot")
    embed_base, embed_key = (
        slot_credentials(args.env_file, args.embed_key_slot)[:2]
        if args.embed_key_slot is not None
        else (None, None)
    )
    judge_env = (
        openai_env(*slot_credentials(args.env_file, args.judge_key_slot)[:2])
        if args.judge_key_slot is not None
        else None
    )

    # tau2's own LLM calls go through litellm: the user simulator (pass a `litellm_proxy/...`
    # model), and for banking_knowledge the OpenAI embedder of KB_search_dense. They use the user
    # slot; CUGA gets its own slot through the worker's environment below.
    os.environ.update(
        {
            "LITELLM_PROXY_API_BASE": user_base,
            "LITELLM_PROXY_API_KEY": user_key,
            "OPENAI_API_KEY": user_key,
            "OPENAI_BASE_URL": user_base,
            "OPENAI_API_BASE": user_base,
        }
    )
    # The alltools/terminal_use `shell` tool runs commands through sandbox-runtime (`srt`, which
    # setup.sh installs locally) and ripgrep; tau2 checks both are on PATH when it builds the env.
    srt_bin = DEPS / "srt" / "node_modules" / ".bin"
    if srt_bin.is_dir():
        os.environ["PATH"] = f"{srt_bin}{os.pathsep}{os.environ.get('PATH', '')}"

    if args.show_cuga_config:  # keep tau2's import-time logging out of the summary
        from loguru import logger

        logger.remove()
        logger.add(sys.stderr, level="ERROR")
    import litellm
    import tau2
    from cuga_tau3 import cuga_config
    from cuga_tau3.relay_agent import AGENT_NAME, HARNESS_ENV, WorkerSpec, make_agent_factory, worker_env

    embed_usage = None
    if args.embed_key_slot is not None:  # transport only: tau2's variant, prompt and cache key are untouched
        from cuga_tau3 import embedding_route

        embed_usage = embedding_route.install(embed_base, embed_key, args.embed_models)
    from tau2.data_model.simulation import TextRunConfig
    from tau2.registry import registry
    from tau2.run import run_domain
    from tau2.runner.helpers import get_tasks

    # litellm waits 6000 s per call by default: on a degraded endpoint a user-simulator call then
    # holds its simulation for over an hour. A timeout raises instead, and tau2 retries the simulation.
    litellm.request_timeout = args.llm_timeout
    cuga = cuga_config.load(args.cuga_config)
    tau2_root = Path(tau2.__file__).resolve().parents[2]
    # .venv/bin/python is a symlink to uv's interpreter: take the venv's location, not its target.
    cuga_root = Path(args.cuga_python).absolute().parents[2]
    cuga_commit = git_head(cuga_root)
    label = args.retrieval_config or args.domain
    kind = "show_config" if args.show_cuga_config else AGENT_NAME
    save_to = args.save_to or f"{kind}_{label}_{datetime.now():%Y%m%d_%H%M%S}"
    # tau2 saves to DATA_DIR / "simulations" / save_to (runner/batch.py); an absolute save_to
    # replaces that prefix (pathlib join), so results.json lands in our run directory.
    run_dir = (args.runs_dir / save_to).absolute()

    config = TextRunConfig(
        domain=args.domain,
        retrieval_config=args.retrieval_config,
        retrieval_config_kwargs=args.retrieval_config_kwargs,
        task_ids=args.task_ids,
        num_tasks=args.num_tasks,
        agent=AGENT_NAME,
        llm_agent=agent_llm,
        # Recorded in results.json for provenance; CUGA's sampling comes from its model file (--cuga-settings).
        llm_args_agent={
            "framework": "cuga",
            "cuga_commit": cuga_commit,
            "execution_mode": cuga.sdk.get("execution_mode", "function_calling"),
            "cuga_settings": args.cuga_settings,
            **cuga.provenance(),
        },
        llm_user=args.user_llm,
        llm_args_user=args.user_llm_args,
        num_trials=args.num_trials,
        max_steps=args.max_steps,
        max_errors=args.max_errors,
        seed=args.seed,
        max_concurrency=args.max_concurrency,
        max_retries=args.max_retries,
        timeout=args.timeout,
        save_to=str(run_dir),
        auto_resume=args.auto_resume,
        log_level=args.log_level,
    )
    from tau2.config import DEFAULT_LLM_NL_ASSERTIONS

    manifest = {
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # each checkout's commit and its tracked files that differ from it (None: git could not tell)
        "tau2_bench_commit": git_head(tau2_root),
        "tau2_bench_changed_files": git_changed(tau2_root),
        "cuga_commit": cuga_commit,
        "cuga_changed_files": git_changed(cuga_root),
        # this adapter's code: the last commit that changed benchmarks/tau3
        "adapter_commit": git_last_commit(HERE),
        "adapter_changed_files": git_changed(HERE),
        "agent": AGENT_NAME,
        "agent_llm": agent_llm,
        "user_llm": args.user_llm,
        "user_llm_args": args.user_llm_args,
        "cuga_settings": args.cuga_settings,
        "cuga_config": {
            "file": str(cuga.path),
            "sha256": cuga.sha256,
            "sdk": cuga.sdk,
            "prompt_files": list(cuga.prompt_files),
            "instruction": cuga.instruction,
            "adapter": cuga.adapter,
        },
        "harness_env": HARNESS_ENV,
        "tau2_llm_timeout_s": args.llm_timeout,
        "note": args.note,
        "key_slot": args.key_slot,
        "user_key_slot": user_slot,
        "run_dir": str(run_dir),
        "config": config.model_dump(mode="json", exclude={"llm_args_agent"}),
    }
    if args.embed_key_slot is not None:
        manifest["embed_key_slot"] = args.embed_key_slot
        manifest["embed_models"] = args.embed_models or {}
    manifest["nl_judge_llm"] = DEFAULT_LLM_NL_ASSERTIONS  # tau2's, unchanged
    if args.judge_key_slot is not None:
        manifest["judge_key_slot"] = args.judge_key_slot
    warn_about_checkouts(manifest)
    if args.dry_run:
        print(json.dumps(manifest, indent=2))
        return 0

    spec = WorkerSpec(
        python=args.cuga_python,
        # CUGA's key slot only: worker_env drops this process's OPENAI_* and LITELLM_PROXY_* (the user slot's).
        env=worker_env(
            dict(os.environ),
            {
                "MODEL_NAME": agent_llm,
                **openai_env(base, key),
                "API_KEY": key,
                "AGENT_SETTING_CONFIG": args.cuga_settings,
                **HARNESS_ENV,
            },
        ),
        log_dir=run_dir / "cuga_logs",
        workdir=run_dir / "cuga_workdir",
        sdk=cuga.sdk,
        instruction=cuga.instruction,
        adapter=cuga.adapter,
        config_path=run_dir / "cuga_config.json",
    )
    if args.show_cuga_config:
        return show_cuga_config(spec, config, cuga, tau2_root)
    if judge_env is not None:
        # The workers' environment is fixed above, so this reaches tau2's NL-assertion judge (an OpenAI-named model,
        # read through OPENAI_*), not CUGA. The user simulator reads LITELLM_PROXY_*.
        os.environ.update(judge_env)
    registry.register_agent_factory(make_agent_factory(spec), AGENT_NAME)
    judged = nl_judged_tasks(
        get_tasks(
            task_set_name=config.task_set_name or config.domain,
            task_split_name=config.task_split_name,
            task_ids=config.task_ids,
            num_tasks=config.num_tasks,
        )
    )
    if judged:
        check_nl_judge(judged)

    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "cuga_tau3_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    from judge import write_report
    from report import write_summary

    with console_copy(run_dir / "console.log"):
        print(json.dumps(manifest, indent=2))
        # tau2 resolves the banking_knowledge embeddings cache relative to the working directory.
        os.chdir(tau2_root)
        if embed_usage is not None and args.domain == "banking_knowledge":
            warm_dense_index(
                config, dense_models(args.retrieval_config, args.retrieval_config_kwargs), embed_usage
            )
        results = run_domain(config)
        if embed_usage is not None:
            record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **embed_usage.as_dict()}
            with open(run_dir / "embedding_usage.jsonl", "a") as out:  # one line per start of the run
                out.write(json.dumps(record) + "\n")
            print(f"[run_tau3] embedding route: {json.dumps(record)}")
        print("\n" + write_report(results, run_dir))
        print("Per simulation (from tau2's reward_info):\n")
        print(write_summary(results, run_dir))
        print(f"run directory: {run_dir}")
    return 0


def show_cuga_config(spec, config, cuga, tau2_root: Path) -> int:
    """Start the worker for the run's first task exactly as a simulation would, print what CUGA loaded."""
    from cuga_tau3 import cuga_config
    from cuga_tau3.relay_agent import make_agent_factory
    from tau2.registry import registry
    from tau2.runner.build import _build_env_kwargs, build_environment

    os.chdir(tau2_root)
    tasks = registry.get_tasks_loader(config.domain)(config.task_split_name)
    task = next((t for t in tasks if t.id in set(config.task_ids or [])), tasks[0])
    environment = build_environment(config.domain, env_kwargs=_build_env_kwargs(config, task) or None)
    agent = make_agent_factory(spec)(
        tools=environment.get_tools(), domain_policy=environment.get_policy(), task=task
    )
    try:
        agent.get_init_state()
    finally:
        agent.stop()
    if spec.config_path is not None and not spec.config_path.exists() and agent.loaded_config:
        spec.config_path.write_text(json.dumps(agent.loaded_config, indent=2, default=str) + "\n")
    print(
        cuga_config.describe(
            agent.loaded_config or {"error": "no configuration reported"}, cuga, spec.config_path
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
