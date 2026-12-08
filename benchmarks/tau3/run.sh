#!/usr/bin/env bash
# Run the reference setting: CUGA on GLM-5.3-Flash on τ³-bench banking_knowledge, all 97 tasks x 4 trials.
#
#   benchmarks/tau3/run.sh                                     # the whole run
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
#   judge        tau2's NL-assertion judge (gpt-4.1-2025-04-14) through key slot openai
#   run          every task of the base split, 4 trials, seed 300, at most 200 messages per simulation
#                (tau2's --max-steps; a simulation it cuts scores 0), 10 simulations at a time
# A key slot <n> is LITELLM_PROXY_API_BASE_<n> / LITELLM_PROXY_API_KEY_<n> in <repo>/.env. To use other models
# or slots, pass the option again, for example --key-slot 3.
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

setting=(
  --agent-llm azure/FW-GLM-5.3-Flash --key-slot 7
  --user-llm litellm_proxy/azure/gpt-5.5 --user-key-slot 9 --user-llm-args '{"reasoning_effort": "low"}'
  --retrieval-config alltools --embed-key-slot openai --judge-key-slot openai
  --max-steps 200 --num-trials 4 --seed 300 --max-concurrency 10
  --save-to "reference_$(date +%Y%m%d_%H%M%S)" --note "run.sh: the reference setting"
)
exec "$python" "$here/run_tau3.py" "${setting[@]}" "$@"
