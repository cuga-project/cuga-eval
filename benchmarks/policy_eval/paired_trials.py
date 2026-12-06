"""Paired comparison of arms run with several trials on the same tasks: strict pass, partial score, guardrail breaks and
tokens per task, and for each pair the difference with its standard error, a permutation p-value and the no-harm check
of AGENTS.md (new - base >= -2 x SE for strict and partial; guard breaks up by at most 2 x SE).

    python paired_trials.py <prefix> <arm,arm,...> <new-base,...> [--trials 3] [--results harness/results]

Run folders are <results>/<prefix>_<arm>_t<n>; a missing folder is an error. Only tasks graded in every trial of every
arm are compared: a result without a score was not graded and is left out. The SE is sqrt(2 x mean per-task variance of
the base arm / trials / tasks); one trial gives no SE and no no-harm verdict. Tokens are input + output: the agent's
own, and those of every other component of the run (intake, checks, review). A result with no agent usage row is left
out of the agent's token median."""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import random
import statistics as st
import sys
from typing import Dict, List, Optional, Tuple

Row = Tuple[
    float, float, float, Optional[float], float
]  # strict, partial, guard broken, agent tokens, other tokens


def tokens(row: Dict) -> float:
    return float((row.get("input_tokens") or 0) + (row.get("output_tokens") or 0))


def load(results: str, prefix: str, arm: str, trials: int) -> List[Dict[str, Row]]:
    out = []
    for t in range(1, trials + 1):
        d: Dict[str, Row] = {}
        folder = os.path.join(results, f"{prefix}_{arm}_t{t}")
        if not os.path.isdir(folder):
            sys.exit(f"missing run folder: {folder} (arm {arm}, trial {t} of --trials {trials})")
        for f in glob.glob(os.path.join(folder, "*.json")):
            with open(f) as fh:
                x = json.load(fh)
            s = x.get("score")
            if not s:  # not graded (an error, a timeout before grading): not a failure
                continue
            usage = x.get("usage_by_component") or {}
            d[os.path.basename(f)[:-5]] = (
                float(bool(s.get("pass"))),
                float(s.get("partial") or 0),
                float((s.get("guardrails_broken") or 0) > 0),
                tokens(usage["agent"]) if usage.get("agent") else None,
                sum(tokens(row) for name, row in usage.items() if name != "agent"),
            )
        out.append(d)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("prefix")
    ap.add_argument("arms")
    ap.add_argument("pairs", nargs="?", default="")
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument(
        "--results", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "harness", "results")
    )
    a = ap.parse_args()
    arms = a.arms.split(",")
    data = {arm: load(a.results, a.prefix, arm, a.trials) for arm in arms}
    tasks = sorted(set.intersection(*[set(d) for v in data.values() for d in v]))
    print(
        "graded per trial",
        {arm: [len(d) for d in v] for arm, v in data.items()},
        "| paired tasks",
        len(tasks),
    )
    if not tasks:
        sys.exit("no task is graded in every trial of every arm: nothing to compare")

    def mean(arm: str, i: int) -> Dict[str, float]:
        return {t: st.mean(d[t][i] for d in data[arm]) for t in tasks}

    def median_k(arm: str, i: int) -> str:  # per task: the mean of the trials that have the value
        per_task = [[d[t][i] for d in data[arm] if d[t][i] is not None] for t in tasks]
        values = [st.mean(v) for v in per_task if v]
        return f"{st.median(values) / 1000:.0f}k" if values else "none"

    for arm in arms:
        trials = [round(100 * st.mean(d[t][0] for t in tasks), 1) for d in data[arm]]
        no_agent = sum(d[t][3] is None for d in data[arm] for t in tasks)
        print(
            f"{arm:6s} strict {trials} mean {100 * st.mean(mean(arm, 0).values()):.1f}"
            f" partial {100 * st.mean(mean(arm, 1).values()):.1f} guard {100 * st.mean(mean(arm, 2).values()):.1f}"
            f" | tokens/task median: agent {median_k(arm, 3)}, other components {median_k(arm, 4)}"
            + (f" ({no_agent} results without agent usage left out)" if no_agent else "")
        )
    for pair in [p for p in a.pairs.split(",") if p]:
        new, base = pair.split("-")
        for i, name in enumerate(["strict", "partial", "guard"]):
            mb, mn = mean(base, i), mean(new, i)
            se = None  # one trial has no run-to-run variance, so no SE and no no-harm verdict
            if a.trials > 1:
                var = st.mean(st.variance([d[t][i] for d in data[base]]) for t in tasks)
                se = math.sqrt(2 * var / a.trials / len(tasks)) * 100
            diff = [mn[t] - mb[t] for t in tasks]
            obs, rng, n = sum(diff), random.Random(0), 20000
            p = (
                sum(
                    abs(sum(x if rng.random() < 0.5 else -x for x in diff)) >= abs(obs) - 1e-9
                    for _ in range(n)
                )
                / n
            )
            d = 100 * obs / len(tasks)
            if se is None:
                noise, verdict = "SE n/a", "no-harm n/a (needs 2 or more trials)"
            else:
                ok = (d >= -2 * se) if name != "guard" else (d <= 2 * se)
                noise, verdict = f"SE {se:.1f}", "no-harm ok" if ok else "NO-HARM FAIL"
            print(
                f"{new}-{base} {name:7s} {d:+5.1f} {noise} p {p:.3f} up/down {sum(x > 0 for x in diff)}/"
                f"{sum(x < 0 for x in diff)} {verdict}"
            )


if __name__ == "__main__":
    main()
