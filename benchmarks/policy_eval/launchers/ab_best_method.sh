#!/usr/bin/env bash
# The best measured AutomationBench methods of CUGA + polisys next to two baselines, on the same set, snapshot and hours.
#   Live   the rules are found during the run (polisys reads the task's records at the start); no rules file
#   FcV    the rules come from a prepared file per task (RULES); not in the default arms
#   CUGA   CUGA alone
#   CUGAp  CUGA with the agent-side switches the policy arms also get (two prompt additions, compact tool schemas), so
#          that the gain of polisys can be read apart from the gain of those switches
# SETUP.md, "The best AutomationBench methods", says what each switch does and what the numbers were.
#   SNAP=<snapshot> benchmarks/policy_eval/launchers/ab_best_method.sh
#   SNAP=<snapshot> ARMS="CUGA CUGAp Live FcV" RULES=<folder of <task>.json rule files> .../ab_best_method.sh
# Optional: ARMS ("CUGA CUGAp Live"), SET (ab-policy-rep178), MODEL (dsv41flash), TRIALS (3: trials 1 to 3), J (2),
# NAME (best), PROXY (a URL), HARNESS_PYTHON; POLICY_PILOT_FREE=1 on a free endpoint (the cost ledger then records 0).
# The last line it prints is the command that compares the arms.
set -euo pipefail
: "${SNAP:?set SNAP to a snapshot name (SETUP.md step 6)}"
cd "$(dirname "$0")/.."
PY=${HARNESS_PYTHON:-python}
ARMS=${ARMS:-CUGA CUGAp Live}
SET=${SET:-ab-policy-rep178}
MODEL=${MODEL:-dsv41flash}
TRIALS=${TRIALS:-3}
J=${J:-2}
NAME=${NAME:-best}
OUT=${OUT:-harness/results/launch_${NAME}}
[[ "$TRIALS" =~ ^[1-9][0-9]*$ ]] || { echo "TRIALS is the number of trials (they run as trials 1 to TRIALS): got '$TRIALS'"; exit 1; }

case " $ARMS " in *" FcV "*)
  : "${RULES:?set RULES to the folder of the task rule files (<task>.json, polisys docs/rule-format.md)}"
  RULES=$(cd "$RULES" && pwd)  # absolute: the runs start in benchmarks/policy_eval
  # every task of the set needs its file: a task without one would run without rules (the adapter stops such a task too)
  "$PY" -I - "$SET" "$RULES" <<'EOF'
import sys
from pathlib import Path

sys.path.append(str(Path.cwd().parent))  # benchmarks/
from policy_eval.harness.adapters.base import set_entry, set_task_ids

tasks = set_task_ids(set_entry(sys.argv[1], ("automationbench",)))
missing = [t for t in tasks if not (Path(sys.argv[2]) / f"{t}.json").is_file()]
if missing:
    sys.exit(f"{len(missing)} of {len(tasks)} tasks of {sys.argv[1]} have no rules file in {sys.argv[2]}: {', '.join(missing[:10])}")
EOF
  ;;
esac

mkdir -p "$OUT"
export AB_AGENT_RULES=1 AB_POLICY_TOOLS_NO_APP=1 AB_FIND_TOOLS_COMPACT=1  # every arm
# agent-side switches of the policy arms: two prompt additions and compact tool schemas; they work with any profile
PROMPT=(AB_SHOW_DATE=1 AB_DATE_RULES=1 AB_RECORD_RULES2=1 AB_TOOL_SCHEMA_COMPACT=1)
CHECKS=(AB_DECISION_CHECK=1 AB_DECISION_CHECK_STRICT=1 AB_ONE_MESSAGE=1 AB_FINISH_REVIEW=1 AB_FINISH_REVIEW_NARROW=1)

arm() { # sets PROFILE and SWITCHES (one array element per assignment, so a path with spaces stays one word)
  case "$1" in
    CUGA) PROFILE=baseline; SWITCHES=() ;;
    CUGAp) PROFILE=baseline; SWITCHES=("${PROMPT[@]}") ;;
    FcV)
      PROFILE=experiments/ab-levels-b1
      SWITCHES=("${PROMPT[@]}" "AB_RULES_FILE=$RULES" AB_RULES_MODE=plain,every,clear3,ownnote AB_SHOW_RECORDS=1 "${CHECKS[@]}")
      ;;
    Live)  # the checks read the rules the intake found; the agent sees an index of the records, not the records
      PROFILE=experiments/ab-levels-b1-wait
      SWITCHES=("${PROMPT[@]}" AB_POLICY_TEXT_INTAKE=1 AB_SHOW_RECORDS=pick AB_SHOW_RECORDS_CHARS=0 "${CHECKS[@]}")
      ;;
    *) echo "unknown arm '$1' (CUGA, CUGAp, Live, FcV)"; exit 1 ;;
  esac
}
for a in $ARMS; do arm "$a"; done  # an unknown arm stops here, before any run starts

pids=()
for t in $(seq 1 "$TRIALS"); do
  for a in $ARMS; do
    arm "$a"
    env ${SWITCHES[@]+"${SWITCHES[@]}"} "$PY" -I harness/run.py --bench automationbench --profile "$PROFILE" --set "$SET" \
      --snapshot "$SNAP" --trial "$t" --run "${NAME}_$a" --model "$MODEL" -j "$J" ${PROXY:+--proxy "$PROXY"} \
      > "$OUT/${a}_t$t.out" 2>&1 &
    pids+=($!)
  done
done
failed=0
for p in "${pids[@]}"; do wait "$p" || failed=1; done
echo "done: $OUT"
[ "$failed" = 0 ] || { echo "a run failed: see $OUT/*.out"; exit 1; }
has() { case " $ARMS " in *" $1 "*) return 0 ;; esac; return 1; }
pairs=""
for a in $ARMS; do  # every arm against CUGA alone, and each policy arm against CUGA with the same agent-side switches
  if has CUGA && [ "$a" != CUGA ]; then pairs="${pairs:+$pairs,}$a-CUGA"; fi
done
for a in Live FcV; do
  if has "$a" && has CUGAp; then pairs="${pairs:+$pairs,}$a-CUGAp"; fi
done
if has Live && has FcV; then pairs="${pairs:+$pairs,}Live-FcV"; fi
echo "compare: $PY benchmarks/policy_eval/paired_trials.py $NAME ${ARMS// /,} $pairs --trials $TRIALS"
