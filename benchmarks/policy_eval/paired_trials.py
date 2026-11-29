"""Paired comparison of arms run with several trials on the same tasks: strict pass, partial score, guardrail breaks and
the agent's input tokens per task, and for each pair the difference with its standard error, a permutation p-value and
the no-harm check of AGENTS.md (new - base >= -2 x SE for strict and partial; guard breaks up by at most 2 x SE).

    python paired_trials.py <prefix> <arm,arm,...> <new-base,...> [--trials 3] [--results harness/results]

Run folders are <results>/<prefix>_<arm>_t<n>. Only tasks graded in every trial of every arm are compared. The SE is
sqrt(2 x mean per-task variance of the base arm / trials / tasks)."""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import random
import statistics as st
from typing import Dict, List, Tuple

Row = Tuple[float, float, float, float]  # strict, partial, guard broken, agent input tokens


def load(results: str, prefix: str, arm: str, trials: int) -> List[Dict[str, Row]]:
    out = []
    for t in range(1, trials + 1):
        d: Dict[str, Row] = {}
        for f in glob.glob(os.path.join(results, f"{prefix}_{arm}_t{t}", "*.json")):
            with open(f) as fh:
                x = json.load(fh)
            s = x.get("score") or {}
            if x.get("error") and not s:
                continue
            u = (x.get("usage_by_component") or {}).get("agent") or {}
            d[os.path.basename(f)[:-5]] = (
                float(bool(s.get("pass"))),
                float(s.get("partial") or 0),
                float((s.get("guardrails_broken") or 0) > 0),
                float(u.get("input_tokens") or 0),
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
        return

    def mean(arm: str, i: int) -> Dict[str, float]:
        return {t: st.mean(d[t][i] for d in data[arm]) for t in tasks}

    for arm in arms:
        trials = [round(100 * st.mean(d[t][0] for t in tasks), 1) for d in data[arm]]
        print(
            f"{arm:6s} strict {trials} mean {100 * st.mean(mean(arm, 0).values()):.1f}"
            f" partial {100 * st.mean(mean(arm, 1).values()):.1f} guard {100 * st.mean(mean(arm, 2).values()):.1f}"
            f" agent input tokens/task median {st.median(mean(arm, 3).values()) / 1000:.0f}k"
        )
    for pair in [p for p in a.pairs.split(",") if p]:
        new, base = pair.split("-")
        for i, name in enumerate(["strict", "partial", "guard"]):
            mb, mn = mean(base, i), mean(new, i)
            var = st.mean(st.variance([d[t][i] for d in data[base]]) for t in tasks) if a.trials > 1 else 0.0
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
            ok = (d >= -2 * se) if name != "guard" else (d <= 2 * se)
            print(
                f"{new}-{base} {name:7s} {d:+5.1f} SE {se:.1f} p {p:.3f} up/down {sum(x > 0 for x in diff)}/"
                f"{sum(x < 0 for x in diff)} {'no-harm ok' if ok else 'NO-HARM FAIL'}"
            )


if __name__ == "__main__":
    main()
