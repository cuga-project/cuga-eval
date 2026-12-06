# τ³-bench banking_knowledge with CUGA

Runs CUGA (`CugaAgent`, function-calling mode) as an agent of [tau2-bench](https://github.com/sierra-research/tau2-bench)
v1.0.1 (τ³-bench) on the `banking_knowledge` domain. CUGA is registered through tau2's agent registry and run with
`tau2.run.run_domain`, the same path as `tau2 run`: tau2 drives the conversation and grades every simulation, and
every tool call CUGA makes runs in tau2's environment, so it is in the trajectory tau2 grades. tau2 and CUGA run
from their pinned commits, unchanged; the one runtime hook, `--embed-key-slot`, only sends tau2's embedder through
another key slot.

## Setup

```bash
cd benchmarks/tau3
bash setup.sh                                    # once: the two pinned environments and the alltools shell sandbox
.deps/tau2-bench/.venv/bin/python selfcheck.py   # offline end-to-end check -> SELFCHECK PASSED
```

`setup.sh` builds `.deps/tau2-bench` (tau2-bench `fc0055dc`, tag v1.0.1) and `.deps/cuga-agent` (cuga-agent
`053afb67`), each from its own `uv.lock`. They run in separate processes because their `litellm` pins cannot be
installed together. The alltools `shell` tool also needs `srt` (sandbox-runtime 0.0.23, installed by `setup.sh`) and
`rg` (ripgrep) on PATH.

Models are reached through a LiteLLM proxy. A key slot `<n>` is the pair `LITELLM_PROXY_API_BASE_<n>` /
`LITELLM_PROXY_API_KEY_<n>` in `<repo>/.env`. Keys are never printed or written to a run's files.

## Run

```bash
./run.sh                                                      # the reference setting: all 97 tasks x 4 trials
./run.sh --task-ids task_001 --num-trials 1 --save-to first   # any run_tau3.py option; later ones win
./run.sh --save-to <name> --auto-resume                       # finish a stopped run (tau2 reruns what is missing)
```

`run.sh` passes the reference setting, listed in its header: CUGA on GLM-5.3-Flash, a gpt-5.5 user simulator at
reasoning effort low, alltools retrieval, every task of the base split, 4 trials, seed 300, at most 120 tool calls
per simulation. tau2 grades task_102 with an NL-assertion judge (`gpt-4.1-2025-04-14`); `--judge-key-slot <n>` sends
that judge through a key slot that serves it, with tau2's model and arguments unchanged. For other models, call the
runner directly:

```bash
.deps/tau2-bench/.venv/bin/python run_tau3.py --agent-llm <model> --key-slot <n> \
    --user-llm litellm_proxy/<user model> --user-key-slot <n> --embed-key-slot <n> [--task-ids ...]
```

`--dry-run` prints the run's manifest; `--show-cuga-config` starts one CUGA worker as a run would and prints what
CUGA loaded (no LLM call).

## The CUGA configuration

`cuga_config.toml`, the default of `--cuga-config`, gives CUGA these besides tau2's tools and policy:

- three local tools that run in the CUGA worker, so tau2 never sees their calls: `calculate` (exact arithmetic and
  day counts), `compare_options` (options checked against requirements and ranked by a goal) and `check_limit` (a
  counted limit or a waiting period, checked exactly);
- `omit_optional_text`: calls leave out optional free-text arguments, so the tool's own default applies;
- two paragraphs after the agent instruction, on when to use the tools: `instructions/calculate.md` and
  `instructions/decision_tools.md`.

Each feature is one table in the file and is off without it: an empty file runs CUGA with none of them. Settings a
faithful run needs (timeouts, the local sandbox, no memory carried between simulations) are fixed by the harness
(`HARNESS_ENV` in `cuga_tau3/relay_agent.py`).

## Output

Every run gets its own folder `runs/<name>/` (git-ignored):

| file | what |
|---|---|
| `results.json` | tau2's own output, the input of `tau2 submit prepare` |
| `judge.txt`, `judge.json` | tau2's report: verdict per simulation, metrics, leaderboard entry, submission checks |
| `summary.md`, `summary.json` | one line per simulation, with CUGA's token use |
| `cuga_tau3_manifest.json` | the setting: commits, models, key slots (names only), the CUGA configuration and its hash |
| `cuga_config.json` | everything CUGA loaded, with credentials and the endpoint address left out |
| `console.log`, `cuga_logs/` | the console, and one CUGA worker log per simulation (they name the proxy host) |

```bash
.deps/tau2-bench/.venv/bin/python judge.py runs/<name> [--regrade]    # tau2's report; --regrade grades again
.deps/tau2-bench/.venv/bin/python report.py runs/<name>/results.json  # one line per simulation
```

## Code

| path | what |
|---|---|
| `run_tau3.py` | the runner: credentials, agent registration, tau2's `TextRunConfig`, `run_domain`, the reports |
| `cuga_tau3/relay_agent.py` | tau2 side: a half-duplex agent that hands CUGA's tool calls to tau2's orchestrator |
| `cuga_tau3/worker.py` | CUGA side: one `CugaAgent` per simulation, tau2's tools bound with tau2's own schemas |
| `cuga_tau3/protocol.py` | the JSON-lines protocol between the two processes |
| `cuga_tau3/cuga_config.py` | reads `cuga_config.toml` |
| `cuga_tau3/calculator.py`, `comparison.py`, `limits.py`, `optional_text.py`, `quotes.py` | the adapter features |
| `cuga_tau3/embedding_route.py` | sends tau2's OpenAI embedder through a key slot (transport only) |
| `cuga_tau3/dense_index.py` | lets `judge.py --regrade` grade an alltools run without an embedding endpoint |

## Tests

```bash
uv run --no-sync pytest benchmarks/tau3/tests -m sanity                            # from the repository root
uv run --no-sync --project .deps/tau2-bench --with pytest python -m pytest tests   # from here: tau2's environment
.deps/cuga-agent/.venv/bin/python -m pytest tests                                 # from here: CUGA's environment
```

Each environment skips what needs another. `tests/test_default_config.py` pins the default configuration and its
paragraphs.
