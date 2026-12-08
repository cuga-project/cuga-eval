# τ³-bench banking_knowledge with CUGA

Runs CUGA (`CugaAgent`, function-calling mode) as an agent of [tau2-bench](https://github.com/sierra-research/tau2-bench)
v1.0.1 (τ³-bench) on the `banking_knowledge` domain. CUGA is registered through tau2's agent registry and run with
`tau2.run.run_domain`, the path of `tau2 run`: tau2 drives the conversation, runs every tool call CUGA makes in
tau2's environment and grades every simulation. tau2 and CUGA run from their pinned commits, unchanged; the one runtime
hook, `--embed-key-slot`, only sends tau2's embedder through another key slot.

## Setup

```bash
cd benchmarks/tau3
bash setup.sh                                    # once: the two pinned environments and the alltools shell sandbox
.deps/tau2-bench/.venv/bin/python selfcheck.py   # offline end-to-end check -> SELFCHECK PASSED
```

`setup.sh` builds `.deps/tau2-bench` (tau2-bench `fc0055dc`, tag v1.0.1) and `.deps/cuga-agent` (cuga-agent
`053afb67`), each from its own `uv.lock`; they run in separate processes because their `litellm` pins conflict. The
alltools `shell` tool also needs `srt` (installed by `setup.sh`) and `rg` (ripgrep) on PATH.

Models are reached through a LiteLLM proxy. A key slot `<n>` is the pair `LITELLM_PROXY_API_BASE_<n>` /
`LITELLM_PROXY_API_KEY_<n>` in `<repo>/.env`. Keys are never printed or written to a run's files.

## Run

```bash
./run.sh                                                      # the reference setting: all 97 tasks x 4 trials
./run.sh --task-ids task_001 --num-trials 1 --save-to first   # any run_tau3.py option; later ones win
./run.sh --save-to <name> --auto-resume                       # finish a stopped run
```

The reference setting, listed in `run.sh`'s header: CUGA on GLM-5.3-Flash, a gpt-5.5 user simulator at reasoning
effort low, alltools retrieval, every task of the base split, 4 trials, seed 300, at most 120 tool calls per
simulation, and tau2's NL-assertion judge through `--judge-key-slot`. For other models or key
slots, pass the options again, or call `run_tau3.py` directly (`--help`).

Each run writes `runs/<name>/` (git-ignored): tau2's `results.json` (the input of `tau2 submit prepare`), tau2's
report (`judge.txt`), one line per simulation (`summary.md`), the run's manifest, and CUGA's logs, which name the
proxy host.

## CUGA configuration

`cuga_config.toml`, the default of `--cuga-config`, gives CUGA these besides tau2's tools and policy:

- three local tools that run in the CUGA worker, so tau2 never sees their calls: `calculate` (exact arithmetic and
  day counts), `compare_options` (options checked against requirements and ranked by a goal) and `check_limit` (a
  counted limit or a waiting period, checked exactly);
- two paragraphs after the agent instruction, on when to use the tools: `instructions/calculate.md` and
  `instructions/decision_tools.md`.

Each feature is one table in the file and is off without it. `[adapter.omit_optional_text]` (calls leave out
optional free-text arguments, so the tool's own default applies) is available and off. Settings every run needs
(timeouts, the local sandbox, no memory carried between simulations) are fixed in `cuga_tau3/relay_agent.py`
(`HARNESS_ENV`).

## Tests

```bash
uv run --no-sync pytest benchmarks/tau3/tests -m sanity                            # from the repository root
uv run --no-sync --project .deps/tau2-bench --with pytest python -m pytest tests   # from here: tau2's environment
.deps/cuga-agent/.venv/bin/python -m pytest tests                                 # from here: CUGA's environment
```

Each environment skips the tests that need another.
