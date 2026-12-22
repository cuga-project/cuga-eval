# Setup on a new machine

How to run EnterpriseOps-Gym tasks (HR and IT service) with the policy harness on another machine. Checked on 2026-11-17 on fresh
clones of the three repositories from GitHub, a fresh virtual environment and a fresh snapshot, up to the benchmark server.

## What you need

- Python 3.12, [uv](https://docs.astral.sh/uv/), git, Docker.
- An OpenRouter key, or any OpenAI-compatible endpoint that serves the model you choose.

Every block below starts in the folder that holds the three repositories. Set it once:

```bash
export ROOT=~/dev        # any folder; the three repositories go side by side in it
mkdir -p "$ROOT"
```

## 1. Repositories

```bash
cd "$ROOT"
git clone https://github.com/cuga-project/cuga-eval.git    # main
git clone https://github.com/cuga-project/cuga-agent.git   && git -C cuga-agent checkout policy/integration
git clone https://github.com/cuga-project/polisys.git      # main
```

- cuga-agent `policy/integration` is `main` plus the open pull requests for dynamic tool binding (#1104) and the short
  find_tools result (#1255); it holds no policy code.
- polisys is the policy layer. Its `main` has the finish check and the code guards that the HR profiles `experiments/sw-*` use
  (polisys #10, merged 2026-11-17 as `9942191`); an older polisys stops those profiles with `PolicyConfigError: unknown key`.
  Both arms of a comparison must run on one snapshot (step 6) made from this checkout.

## 2. Python environment

One venv holds the agent, polisys and everything the benchmark's environment module imports. The agent's packages come from
`cuga-agent`'s `uv.lock`, so a run uses the versions that CI tests:

```bash
cd "$ROOT/cuga-agent"
uv sync --frozen                                              # the locked versions into .venv, on the Python of .python-version
uv pip install --python .venv/bin/python -e ../polisys        # polisys on top
export HARNESS_PYTHON="$ROOT/cuga-agent/.venv/bin/python"     # the Python of the harness children
```

Do not install the agent with `uv pip install -e .`: it ignores the lock and takes the newest version each package allows (#220; among
others the Langfuse client 5.x, whose scores a Langfuse 3.x server rejects). Afterwards `uv run` and `uv sync --inexact` keep polisys; a
plain `uv sync` removes it, so repeat the second command after one.

No other package is needed: `benchmarks/enterpriseops_gym/eog_env.py` imports from the benchmark's own clone (step 3) and the packages it
uses come with the agent. If `HARNESS_PYTHON` is not set, the harness uses the interpreter that started it.

## 3. The benchmark's clone

Our runs used this commit of the benchmark. Unzip the task databases inside the clone (the benchmark's README asks for this too); without
them every tool call fails with `x-database-id header required` and the harness stops the task with an error:

```bash
cd "$ROOT"
git clone https://github.com/ServiceNow/EnterpriseOps-Gym.git cuga-eval/benchmarks/enterpriseops_gym/vendor/EnterpriseOps-Gym
git -C cuga-eval/benchmarks/enterpriseops_gym/vendor/EnterpriseOps-Gym checkout 271f2c3
(cd cuga-eval/benchmarks/enterpriseops_gym/vendor/EnterpriseOps-Gym && unzip -q gym_dbs.zip)
```

`vendor/` is git-ignored. The harness imports the benchmark's MCP client and its verifier from this clone, so tasks are graded by
the benchmark's own code. If the clone is not in this folder, a task stops with an error that names the expected path.

## 4. The benchmark servers

Each person runs their own containers, one per domain. The images are the benchmark authors' (the clone's README names them); the tag
`latest` moves, so write down the image ID of your run (`docker image inspect <image> --format '{{.Id}}'`).

```bash
# HR
docker run -d --name eog-hr --memory 4g -p 127.0.0.1:8008:8005 shivakrishnareddyma225/enterpriseops-gym-mcp-hr:latest
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8008/health      # 200 when it is up
export EOG_HR_URL=http://127.0.0.1:8008

# IT service (ITSM), only for --bench itsm
docker run -d --name eog-itsm --memory 4g -p 127.0.0.1:8006:8005 shivakrishnareddyma225/enterpriseops-gym-mcp-itsm:latest
export EOG_ITSM_URL=http://127.0.0.1:8006
```

The memory limit matters: at 2 GB a container was killed when 20 tasks ran in parallel. Each task seeds its own database from the clone
and deletes it at the end.

## 5. Keys, model and cost

Keep the key in your shell or in the git-ignored `.env` of the repo root; never write it into a tracked file.

```bash
export OPENAI_API_KEY=<your OpenRouter key>  # pragma: allowlist secret
```

Model layers: `--model orhaiku55` (Claude Haiku 5.5) and `--model orgptoss` (gpt-oss-120b), both with
`--proxy https://openrouter.ai/api/v1`. Other layers in `policy_eval/envs/model.*.env` use the original LiteLLM gateway and need its
key and address. Scores through OpenRouter are not comparable with those of the gateway routes.

Every costed call is appended to `benchmarks/policy_pilot_ledger.jsonl`, a local git-ignored file that the first call creates.
The budget cap is `POLICY_PILOT_BUDGET` in dollars (default in `benchmarks/policy_pilot_costs.py`); set your own before a large run.

## 6. The code snapshot

A run takes its code from a frozen folder, so that editing a repo does not change a running experiment:

```bash
cd "$ROOT/cuga-eval"
benchmarks/policy_eval/snapshot_polisys.sh ../polisys ../cuga-agent     # prints polisys-<sha>-cuga-<sha>
export SNAP=<the name it printed>
```

Both repos must have no uncommitted changes to tracked files. The folder is `~/dev/cuga_snapshots/<name>` (`CUGA_SNAPSHOT_ROOT` changes it),
and `SOURCE.txt` in it names both branches and commits. Every result file records the snapshot as `code_sha`; a folder of results holds one
snapshot and one profile, and the harness stops a run that would mix two.

## 7. Run one task with and without the policy system

One HR task, CUGA alone (`baseline`) and with the finish check and code guards (`experiments/sw-codeguards`), then the comparison.
Both runs share the prefix of their names (`mine_` here): the report puts runs with one prefix side by side.

```bash
cd "$ROOT/cuga-eval/benchmarks/policy_eval"
T=task_20251224_133749_739_c4ad7a70_9df76270     # a task of the set hr-adv-dev5
for A in base:baseline sw:experiments/sw-codeguards; do
  $HARNESS_PYTHON -I harness/run.py --bench hr --set hr-adv-dev5 --tasks $T --profile ${A#*:} \
    --snapshot $SNAP --trial 1 --run mine_${A%%:*} --model orhaiku55 -j 1 --proxy https://openrouter.ai/api/v1
done
$HARNESS_PYTHON -I harness/report.py --runs mine_base mine_sw
```

- `--bench` is `hr`, `itsm`, `csm`, `automationbench`, `handbook` or `tau2`; `--set` is a set id of `sets/registry.json` for that
  benchmark. Without `--set` the run uses the default set of the benchmark (`defaults` of that file; AutomationBench:
  `ab-policy-rep178`, 178 policy tasks). Only AutomationBench has a default set: the other benchmarks need `--set`. Without `--tasks` the whole set runs. To list the tasks of a set:
  `$HARNESS_PYTHON -I -c "import sys; sys.path.insert(0, '..'); from policy_eval.harness.adapters.itsm import HrAdapter; print(*HrAdapter().task_ids('hr-adv-dev5'), sep='\n')"`
  (use `ItsmAdapter` and `itsm-pilot` for IT service).
- HR sets: `hr-smoke` (one task, for wiring checks) and `hr-adv-dev5` are tuning sets; the held-out sets (`hr-val7`, `hr-ts-test-*`,
  `hr-heldout`) are run only as the registry says (see "Working in parallel").
- `--profile baseline` is the agent alone (no policy); the other files in `profiles/` and `profiles/experiments/<name>` are policy arms.
- Results: `harness/results/<run>_t<trial>/<task>.json` (score and the benchmark's verifier checks), `trajectories/`, `logs/`,
  and `work/<task>/audit.jsonl` (what the policy system did).
- A task with a result is skipped on a second start, unless it errored or has no score. A task that stops before grading shows
  `not run: <reason>` and has no score.

## A Langfuse trace of each task

`--langfuse` on `harness/run.py` sends one trace per task to a local Langfuse. `LANGFUSE_ENV_FILE` names the file with
its keys and address (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and `LANGFUSE_BASE_URL` or the older
`LANGFUSE_HOST`); do not point it at the repo's
`.env`, because every value of the file goes to the run. Without the flag a task gets no `LANGFUSE_` variable and nothing
is sent.

| In the trace | What it shows | Needs |
|---|---|---|
| The agent's run: model calls and tool calls | Prompt, answer, reasoning, tokens and time of each model call; arguments, result and time of each tool call | cuga-agent with SDK tracing (#1131, in `main` since 2026-11-22) |
| `policy/<component>: <verdict>` events | Each line of the task's `audit.jsonl`: the rule, hook and tool, the verdict and the evidence. A check that could not be made has the level ERROR | polisys with `AuditLog.add_listener` |
| `policy model: <component>` generations | Each model call of the policy layer (the verifier, the gate, the notes, a final review): prompt, answer, tokens, time. A failed call has the level ERROR | polisys with `llm.observe_calls` |
| Scores `strict` and `partial`; tags and metadata | The grade; the run, profile, set, model and snapshot, to filter by | – |

With a snapshot of an older polisys the two policy rows are left out, and the task log says so in a line that starts with
`langfuse:`. The prompt of a policy model holds policy text and task data, so it leaves the run only with `--langfuse`.
The policy events and generations are children of the run's root (`cuga.invoke`), next to the tool calls and in time
order, not under the tool call they belong to (cuga-agent #1277).

## The date of an AutomationBench task

Two switches of the shell set which date a run uses. Each result records them (`switch_hash`).

| Switch | Default | What it sets |
|---|---|---|
| `AB_WORLD_CLOCK` | on (`0` turns it off) | The benchmark's tools and records run at the task's world time, when the task has one |
| `AB_POLICY_DATE` | `task` | The date the policy checks judge by. `task`: the task's world time, and no date for a task that has none. For such a task the intake, and the checks that take their date from it, read the date the request states ("Today is ..."), or have no date; the gate, ledger and requirements tracker have no date, so their date rules do not apply to it. `clock`: the world's clock, as before 2026-11-23 |

**Known defect in runs before 2026-11-23.** About half of the AutomationBench tasks have no world time (45 of the 90 of
`ab-policy-rep90`). Their world takes the real clock, and the adapter gave that clock to the policy checks as the task's
date. So the checks judged "overdue" and "in the past" by the day of the run, also when the request states another date.
It affects every check that reads the date (the write verifier, write decisions, reply check, gate, ledger, requirements
tracker), and no profile that has none of them on. Use `AB_POLICY_DATE=clock` only to repeat such a run.

Each result records `AB_POLICY_DATE` with the value in effect, also when the shell leaves it unset. A run folder from
before this (2026-11-24) does not resume under the same `--run`: start a new `--run`, or pass `--rerun-mismatch`.

## The best AutomationBench methods (Live and FcV)

CUGA + polisys in function calling, on the 178 policy tasks of `ab-policy-rep178` (a tuning set: its failures were
traced), DeepSeek-V4.1-Flash. Two methods:

- **Live**: no rules are prepared. When the task starts, polisys reads every record of the task's apps through the
  agent's read tools, a model picks the records that state rules, and a model writes them as short rule statements
  (with which older rule each one replaces). The agent's first model call waits up to 120 s for this. The agent then
  sees the rule list and a one-line-per-record index of the data, not the records themselves; the checks read the same
  rule list.
- **FcV**: the rules come from a prepared file per task, and the agent sees every record.

One paired run of 2026-12-01 on the code named below (cuga-agent `main` + #1104 + #1255, polisys `main` + #18 + #19 +
the listing wait): 3 trials per arm, all arms at the same hours, 178 tasks graded in every trial.

| Arm | Strict pass (trials) | Partial | Runs with a guardrail break | Agent tokens / task (median) | Other components' tokens / task (median) |
|---|---|---|---|---|---|
| Live (CUGA + polisys, rules found during the run) | 84.6% (83.7 / 84.3 / 86.0) | 95.9% | 7.3% | 222k | 42k |
| CUGAp (CUGA with the agent-side switches, no polisys) | 71.0% (70.8 / 71.9 / 70.2) | 89.0% | 12.2% | 286k | 0 |
| CUGA alone | 68.0% (68.0 / 68.0 / 68.0) | 90.1% | 12.9% | 321k | 0 |

| Paired per task | Strict pass | Partial | Runs with a guardrail break | No-harm check |
|---|---|---|---|---|
| Live - CUGA alone | +16.7 (SE 1.8, p < 0.001) | +5.8 (SE 0.7, p < 0.001) | -5.6 (SE 1.2, p 0.004) | ok |
| Live - CUGAp | +13.7 (SE 1.9, p < 0.001) | +6.9 (SE 0.9, p < 0.001) | -4.9 (SE 1.4, p 0.006) | ok |
| CUGAp - CUGA alone | +3.0 (SE 1.8, p 0.212) | -1.1 (SE 0.7, p 0.258) | -0.7 (SE 1.2, p 0.731) | ok |

FcV had one trial in this run: 82.0% strict, 94.4% partial, 7.9% of runs with a guardrail break, 238k agent tokens and
43k for the other components. One trial has no SE, so FcV is not in the paired table.

The compact tool wrapper (`AB_TOOL_SCHEMA_COMPACT`, on in CUGAp, Live and FcV) changed after this run. It now runs the
original tool, so a call with a missing, misspelled or wrongly typed argument gets the same error as without the switch.
In this run, the earlier wrapper returned such errors as its own tool result and, in CUGAp, accepted a misspelled
argument by dropping it. A re-run on the current code is open.

An earlier run of 2026-11-30 (3 trials per arm) had two things in every arm that the code no longer has: an app gate
(removed: it read the task's own tool list) and CUGA's retry on an unexecuted completion claim (not in cuga-agent
`main`). It gave Live 84.8%, FcV 81.5% and CUGA alone 68.2% strict; Live - FcV +3.4 (SE 1.4, p 0.053). The run above
has neither, and Live and CUGA alone score the same within noise.

Held-out set `ab-policy-heldout-levels90` (90 tasks never run before, 1 trial per arm, 2026-12-01, on the earlier code
with the app gate and the claim retry): CUGA alone 33.3% strict, Live 35.6% (+2.2, p 0.84). The strict gain is not
shown on the held-out set. Partial 75.4% and 78.6%; runs with a guardrail break 22.2% and 14.4%. One trial has no SE,
so the no-harm check is not decided; 3 trials on the current code are not run yet. Both arms score far below their
level on the tuning set; the share of held-out tasks with a defective check is not known (the tasks were not traced).

How to read it:

- The difference to CUGA alone is not polisys alone. The policy arms also have agent-side switches that work with any
  profile (the date note with its instruction, the record rules, compact tool schemas). CUGAp is CUGA with the same
  switches: it is +3.0 strict above CUGA alone (not shown, p 0.212), and Live is +13.7 above CUGAp.
- "Other components" are the intake, the decision check and the final review.
- Tokens are input + output.

What it needs beyond the steps above:

- polisys with the experimental modules of polisys #18 (decision table, decision check) and #19 (given rules, data
  overview, final review), and for Live the listing wait and the records index (`sources.listing_wait`,
  `experimental/guidance/records_pick.py`); until they are merged, check out their branches and merge them.
- cuga-agent `main` with dynamic tool binding (cuga-agent #1104) and the setting `cuga_lite_find_tools_compact`
  (cuga-agent #1255); without the second, `AB_FIND_TOOLS_COMPACT` does nothing and the agent reads about 15% more
  tokens.
- **For FcV only, the task rules files** (`RULES`): one `<task>.json` per task in the rule format of polisys `docs/rule-format.md`.
  The measured files were prepared ahead of the run, per task, from the task's own data, and reviewed; they are not in
  this repository. So the score measures how the rules are shown and checked, not how they are found. With the rules
  found during the run, use Live. The launcher stops before any run when a task of the set has no rules file, and
  the adapter stops such a task.

The switches (each off by default):

| Switch | What it does | Arms |
|---|---|---|
| `AB_FIND_TOOLS_COMPACT=1` | Short find_tools result: name, description, parameter names | all |
| `AB_AGENT_RULES=1` | General work rules in the agent's instructions | all |
| `AB_POLICY_TOOLS_NO_APP=1` | The policy layer's own tool is bound from the first model call | all |
| `AB_SHOW_DATE=1`, `AB_DATE_RULES=1` | The task's date, and an instruction to use it for "today" | CUGAp, Live, FcV |
| `AB_RECORD_RULES2=1` | 7 general record rules in the agent's instructions | CUGAp, Live, FcV |
| `AB_TOOL_SCHEMA_COMPACT=1` | Tool schemas without `anyOf [T, null]` and `default: null` (fewer tokens per model call). It changes only the schema the model reads: calls, errors and the tool log are as without it (function-calling mode, as in the arms) | CUGAp, Live, FcV; not CUGA alone |
| profile `experiments/ab-levels-b1-wait` | The listing, with the first model call waiting up to 120 s for its rules | Live |
| `AB_POLICY_TEXT_INTAKE=1` | The checks read the rules the listing found (no rules file) | Live |
| `AB_SHOW_RECORDS=pick`, `AB_SHOW_RECORDS_CHARS=0` | An index of the records (one line each) at every model call, no record in full | Live |
| `AB_RULES_FILE=$RULES`, `AB_RULES_MODE=plain,every,clear3,ownnote` | The task's rules, shown at every model call | FcV |
| `AB_SHOW_RECORDS=1` | Every record of the task's apps at every model call | FcV |
| `AB_DECISION_CHECK=1`, `AB_DECISION_CHECK_STRICT=1` | A model checks the agent's decision rows; a hint is kept only with copied evidence about that record | Live, FcV |
| `AB_ONE_MESSAGE=1` | A second message to the same recipient is held once | Live, FcV |
| `AB_FINISH_REVIEW=1`, `AB_FINISH_REVIEW_NARROW=1` | One review before the first reply | Live, FcV |

The check models (decision check, final review) read every record of the task; the agent in the Live arm does not.

Run the arms and compare them (the launcher prints the second command, with the arms and trials it ran). The default
arms are CUGA, CUGAp and Live; add FcV with `ARMS` and `RULES`:

```bash
cd "$ROOT/cuga-eval"
SNAP=$SNAP HARNESS_PYTHON=$HARNESS_PYTHON benchmarks/policy_eval/launchers/ab_best_method.sh
$HARNESS_PYTHON benchmarks/policy_eval/paired_trials.py best CUGA,CUGAp,Live CUGAp-CUGA,Live-CUGA,Live-CUGAp --trials 3
# with the prepared rules as a fourth arm
SNAP=$SNAP ARMS="CUGA CUGAp Live FcV" RULES=/path/to/rules HARNESS_PYTHON=$HARNESS_PYTHON benchmarks/policy_eval/launchers/ab_best_method.sh
```

`paired_trials.py` prints, per pair, the difference with its standard error, a p-value and the no-harm check of
AGENTS.md. 178 tasks x 3 trials x 3 arms take about 6 hours at 90 model calls per minute.

## AutomationBench on all 600 tasks: the task tool list and the base fixes

Set `ab-full600` (all 600 public tasks; a tuning set, its failures were traced), DeepSeek-V4.1-Flash, 1 trial per run,
the Live switches above plus the switches below. Each is off by default; with all of them off a run is as before.

| Switch | Default | What it does | Arm |
|---|---|---|---|
| `AB_TOOLSET=limited_zapier` | `full` | The agent gets the task's own tool list, not every tool | tool list |
| `AB_LISTING_TOOLSET=full` | the agent's tool set | The listing, the records index and the decision check read the records with the tools of all apps; the agent's tools do not change | tool list |
| profile `experiments/ab-levels-b1-wait300` | – | The first model call waits up to 300 s, not 120 s, for the rules the listing finds | tool list |
| profile `experiments/ab-levels-b1-wait300-authority` | – | The 300 s wait, and the listing's authority fields (`authority.listing_authority`): a note on one record is not a rule, a proposal nobody decided is not in force | base |
| `AB_CALC_TOOL=1` | off | A `calc` tool for dates, day counts and sums, at the task's world time (`helpers/calc_tool.py`: an expression evaluator for a small part of Python; it runs no code). The measured runs used an earlier version that ran the code in a Python process | base |
| `AB_NO_PROGRESS=10` | off | A note after 10 calls in a row of one tool that failed or found nothing (polisys `NoProgressHooks`) | base |
| `AB_FINISH_POLICY_QUOTES=1` | off | The final review (`AB_FINISH_REVIEW=1`) also keeps an item quoted from the found company policy | base |

| Arm, compared with the earlier setup (55.8% strict, 1 run) | Strict pass | Agent tokens / task | No-harm check |
|---|---|---|---|
| Tool list: `AB_TOOLSET=limited_zapier` + `AB_LISTING_TOOLSET=full` | 58.2% (+2.3, SE 1.6, not shown) | 176k (was 333k, −47%) | ok |
| The same without `AB_LISTING_TOOLSET` (the listing found no records in 115 tasks) | 47.5% | – | – |
| Base: calculator, no-progress note, policy quotes, 300 s wait, listing authority | 58.5%, mean of 7 runs (56.3–60.3) | – | ok (partial, guardrail breaks) |

The 300 s wait alone: +7.8 points strict (SE 4.7) on the 51 tasks where the 120 s wait ended before the rules came.
The measured runs also had general agent rules files and an app gate that are not in this repository; removing the
rules files measured −0.8 (SE 1.0). The base arm needs a polisys with `experimental/guidance/no_progress.py`,
`FinishReviewHooks(policy_quotes=...)` and `authority.listing_authority`; with an older polisys these switches stop the
task at setup.

## Other checkouts the code can read

- `TAU2_WORKTREE`: the cuga-eval checkout with tau2-bench, for the τ² adapter and set builder (default `~/dev/cuga-eval-tau2`).
- `HANDBOOK_SAMPLE`: the downloaded HANDBOOK sample (default `~/dev/untrusted/handbook-sample`), read only.
- `LANGFUSE_ENV_FILE`: the keys of a local Langfuse, for `--langfuse` (default `~/dev/langfuse-latest/cuga.env`); see
  "A Langfuse trace of each task".

## Known state of the tests

`pytest benchmarks/policy_eval/tests` has no known failures. CI runs it in a pytest process of its own (the harness puts
`benchmarks/` on `sys.path`, which would break the AppWorld and τ² suites in a shared process); `just test-regression` does the same.

About 50 harness, profile and wiring tests start a Python that must import `cuga.policy_layer` (polisys under the
name the harness gives it in a code snapshot). Set `POLICY_GATE_PYTHON` to such a Python to run them; without it they
skip with that reason.

Two tests skip on a fresh clone because their data left git on 2026-11-17: the old package builds (the last commit that
has them is `538904ea`) and the archived launchers (last in `2a5df9ee`). To run them, restore the folder named in the
skip message from that commit (`git restore --source <commit> -- <folder>`). `.gitignore` keeps it out of git. The
research tooling of the package work (rule audit, obligation replay, pipeline-vs-skill and parity checks) and its tests
left git too; they are in `45f17c47`.
