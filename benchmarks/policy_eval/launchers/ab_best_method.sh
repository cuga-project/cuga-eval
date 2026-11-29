#!/usr/bin/env bash
# The best measured AutomationBench method (FcV: CUGA + polisys) and CUGA alone, same set, same snapshot, same hours.
# SETUP.md, "The best AutomationBench method", says what each switch does and what the numbers were.
#   SNAP=<snapshot> RULES=<folder of <task>.json rule files> benchmarks/policy_eval/launchers/ab_best_method.sh
# Optional: SET (default ab-policy-rep178), MODEL (dsv41flash), TRIALS ("1 2 3"), J (2), NAME (best), PROXY (a URL),
# HARNESS_PYTHON; POLICY_PILOT_FREE=1 on a free endpoint (the cost ledger then records 0). Then: $HARNESS_PYTHON benchmarks/policy_eval/paired_trials.py $NAME FcV,CUGA FcV-CUGA
set -euo pipefail
: "${SNAP:?set SNAP to a snapshot name (SETUP.md step 6)}"
: "${RULES:?set RULES to the folder of the task rule files (<task>.json, polisys docs/rule-format.md)}"
RULES=$(cd "$RULES" && pwd)  # absolute: the runs start in benchmarks/policy_eval
compgen -G "$RULES/*.json" > /dev/null || { echo "no <task>.json files in $RULES"; exit 1; }
cd "$(dirname "$0")/.."
PY=${HARNESS_PYTHON:-python}
SET=${SET:-ab-policy-rep178}
MODEL=${MODEL:-dsv41flash}
TRIALS=${TRIALS:-1 2 3}
J=${J:-2}
NAME=${NAME:-best}
OUT=${OUT:-harness/results/launch_${NAME}}
mkdir -p "$OUT"
export AB_APP_GATE=1 AB_AGENT_RULES=1 AB_POLICY_TOOLS_NO_APP=1 AB_FIND_TOOLS_COMPACT=1  # both arms
FCV="AB_RULES_FILE=$RULES AB_SHOW_DATE=1 AB_RECORD_RULES2=1 AB_RULES_MODE=plain,every,clear3,ownnote AB_SHOW_RECORDS=1"
FCV="$FCV AB_DECISION_CHECK=1 AB_DECISION_CHECK_STRICT=1 AB_ONE_MESSAGE=1 AB_FINISH_REVIEW=1 AB_FINISH_REVIEW_NARROW=1"
run() { # arm "SWITCHES" profile trial
  # shellcheck disable=SC2086  # the switches are words on purpose
  env $2 "$PY" -I harness/run.py --bench automationbench --profile "$3" --set "$SET" --snapshot "$SNAP" --trial "$4" \
    --run "${NAME}_$1" --model "$MODEL" -j "$J" ${PROXY:+--proxy "$PROXY"} > "$OUT/${1}_t$4.out" 2>&1
}
pids=()
for t in $TRIALS; do
  run FcV "$FCV" experiments/ab-levels-b1 "$t" & pids+=($!)
  run CUGA "" baseline "$t" & pids+=($!)
done
failed=0
for p in "${pids[@]}"; do wait "$p" || failed=1; done
echo "done: $OUT"
[ "$failed" = 0 ] || { echo "a run failed: see $OUT/*.out"; exit 1; }
