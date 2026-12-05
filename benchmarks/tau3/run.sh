#!/usr/bin/env bash
# Run the reference setting: CUGA on GLM-5.3-Flash on τ³-bench banking_knowledge, 96 tasks x 4 trials.
#
#   benchmarks/tau3/run.sh                                     # the whole run, about 13 hours
#   benchmarks/tau3/run.sh --task-ids task_001 --num-trials 1  # any run_tau3.py option; later ones win
#   benchmarks/tau3/run.sh --save-to <name> --auto-resume      # finish a stopped run: tau2 reruns what is
#                                                              # missing or ended in an infrastructure error
#
# The setting:
#   code         tau2-bench fc0055dc (v1.0.1) and CUGA 053afb67; setup.sh pins both
#   CUGA config  cuga_config.toml (run_tau3.py's default; tests/test_default_config.py pins it)
#   agent        azure/FW-GLM-5.3-Flash through key slot 7
#   user         litellm_proxy/azure/gpt-5.5 at reasoning effort low, through key slot 9
#   retrieval    alltools as tau2 ships it; its OpenAI embedder (text-embedding-3-large) through key slot openai
#   run          at most 80 tool calls per simulation, 4 trials, seed 300, 10 simulations at a time
# A key slot <n> is LITELLM_PROXY_API_BASE_<n> / LITELLM_PROXY_API_KEY_<n> in <repo>/.env. To use other models
# or slots, pass the option again, for example --key-slot 3.
#
# Tasks: the 96 banking_knowledge tasks other than task_102. tau2 grades task_102 with an NL-assertion judge
# (gpt-4.1-2025-04-14) that the reference run's key slot did not serve, and run_tau3.py does not start a run
# whose judge cannot answer. The leaderboard's own setting differs: every task, and gpt-5.2 as the user simulator.
#
# Each run lands in benchmarks/tau3/runs/<name>/ (see run_tau3.py). Re-grade a saved run with:
#   benchmarks/tau3/.deps/tau2-bench/.venv/bin/python benchmarks/tau3/judge.py benchmarks/tau3/runs/<name> --regrade
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python="$here/.deps/tau2-bench/.venv/bin/python"
if [[ ! -x "$python" ]]; then
  echo "tau2-bench is not set up yet: run $here/setup.sh first" >&2
  exit 1
fi

tasks=(
  task_001 task_002 task_003 task_004 task_005 task_006 task_007 task_008
  task_010 task_012 task_014 task_015 task_016 task_017 task_018 task_019
  task_020 task_021 task_022 task_023 task_024 task_025 task_026 task_027
  task_028 task_029 task_031 task_032 task_033 task_034 task_035 task_036
  task_037 task_038 task_039 task_040 task_041 task_043 task_044 task_045
  task_046 task_047 task_048 task_049 task_050 task_051 task_052 task_053
  task_054 task_055 task_056 task_057 task_058 task_059 task_060 task_061
  task_062 task_063 task_064 task_065 task_066 task_067 task_068 task_069
  task_070 task_071 task_072 task_073 task_074 task_075 task_076 task_077
  task_078 task_079 task_080 task_081 task_082 task_083 task_084 task_085
  task_086 task_087 task_088 task_089 task_090 task_091 task_092 task_093
  task_094 task_095 task_096 task_097 task_098 task_099 task_100 task_101
)
setting=(
  --agent-llm azure/FW-GLM-5.3-Flash --key-slot 7
  --user-llm litellm_proxy/azure/gpt-5.5 --user-key-slot 9 --user-llm-args '{"reasoning_effort": "low"}'
  --retrieval-config alltools --embed-key-slot openai
  --max-tool-calls 80 --num-trials 4 --seed 300 --max-concurrency 10
  --task-ids "${tasks[@]}"
  --save-to "reference_$(date +%Y%m%d_%H%M%S)" --note "run.sh: the reference setting"
)
exec "$python" "$here/run_tau3.py" "${setting[@]}" "$@"
