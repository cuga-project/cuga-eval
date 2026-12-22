#!/usr/bin/env python3
"""Registry of the task sets (tuning and held-out) and of which agent model has already run their tasks.

  python3 benchmarks/policy_eval/sets/build_registry.py [--no-write]

Reads the set files (policy_eval_tasks*.json, automationbench/policy_types_*.json, the ITSM and AutomationBench pilots,
versioned_dev.json, the tau2 set files and official splits), scans the result folders, and writes registry.json next to
this file. It prints, per agent model, which held-out sets the model has not run.

Entry: id, benchmark, path, key, id_field, rule, seed, n, status (tuning | heldout), seen_by {model: [run prefixes]},
seen_n {model: how many of the set's tasks the model ran}. `path` is relative to the repo root, or starts with ~.
`key` is the dotted path to the task list inside the file (null: the file is the list); `id_field` names the id inside a
list of objects. A set with no file (HANDBOOK) holds `ids` itself.

seen_by: a model ran a task of the set. Matching is by benchmark and task id, never by run name. Every result file
counts, also an errored, smoke or discarded run, because the model has read the task. The model is the agent model of the
result: `model` (AutomationBench, ITSM), `agent_model` (tau2, and every result of the harness), `receipt.models` (HANDBOOK,
whose `model` is null). A result
whose model cannot be determined is recorded under `unknown`. Models of the policy layer (gate, tracker, detector) are not
agent models and are not counted. A run prefix is the result folder name without its trial suffix (ph_AF_t1 -> ph_AF; tau2
logging_test1_A_s0 -> test1_A).

Each set also has a `label` (`tuning`, `seen` or `held-out`; `set_label`): a held-out set that a model has run is `seen`, never
`held-out`.

A rebuild never takes a model or a run away from `seen_by`: the scan is merged with the registry file (`keep_seen`), and what
only the file holds is printed. A model that has read a task stays one that has read it when the result folder is moved, is on
another worktree, or is deleted: every label comes from `seen_by`, and a loss would turn `seen` into `held-out` with no word.

`policies`: for each policy that has a package, `"<package bench>/<package policy>"` -> `{tuning_sets, heldout_sets,
tuned_by_changes}` and, where the sets alone do not say what a policy was used for, a hand-kept `note` (`POLICY_NOTES`). The sets come from joining the task ids of each set to a policy (ITSM: `_policy_hash` of the task in
itsm_oracle.json; AutomationBench and HANDBOOK: the task id is the policy folder; tau2: the set's benchmark). `tuned_by_changes`
is kept by hand in `TUNED_BY_CHANGES`: a policy can be tuned on with no set that names it (change 131 fixed the pipeline on
`d5ab75ff0f`). `rule_audit.py` reads this section to say what kind of numbers an audit shows, and nothing else of the registry.

`defaults`: benchmark -> the id of the set a run uses when it names none (`DEFAULT_SETS`, kept by hand; `harness/run.py`
without `--set`).

Consumers: `load_registry()`, `get_entry(set_id)`, `task_ids(entry)`, `default_set(benchmark)`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Iterable, NamedTuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
BENCH = REPO / "benchmarks"
REGISTRY = HERE / "registry.json"
TAU2_ROOT = Path(os.environ.get("TAU2_WORKTREE") or Path.home() / "dev/cuga-eval-tau2") / "benchmarks/tau2"
TAU2_SPLITS = str(TAU2_ROOT / "tau2-bench/data/tau2/domains/{domain}/split_tasks.json")
HB_SAMPLE_TASKS = (
    os.environ.get("HANDBOOK_SAMPLE", "~/dev/untrusted/handbook-sample")
    + "/tasks"  # read-only download; never opened here
)
HB_TASKS = [  # the 3 public HANDBOOK tasks (names of the folders under HB_SAMPLE_TASKS; also the names in the result files)
    "hr_crestwood_university_79786c46",
    "insurance_vanguard_shield_mutual_9b2f7a29",
    "medical_careig_specialty_pharmacy_f5947c33",
]

PE = "benchmarks/policy_eval/policy_eval_tasks"
AB = "benchmarks/automationbench"
DEFAULT_SETS = {  # benchmark -> the set a run uses when it names none (harness/run.py without --set); kept by hand
    "automationbench": "ab-policy-rep178",
}


def portable(path: str) -> str:
    """A path under the home folder, written with ~: the registry file must hold no machine path."""
    home = str(Path.home())
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def S(id, benchmark, path, key, id_field, status, rule, seed="file"):
    return dict(
        id=id, benchmark=benchmark, path=path, key=key, id_field=id_field, status=status, rule=rule, seed=seed
    )


TUNED_BY_CHANGES = {  # kept by hand: policies the pipeline was repaired on, whether or not a set names them (changes.md)
    "itsm/e2891a7b98": [105, 107, 112, 113, 114, 115, 116, 117, 118, 131],
    "itsm/d5ab75ff0f": [131],
}
POLICY_NOTES = {  # kept by hand: what a policy was used for, where the sets alone do not say it (changes.md)
    "tau2_airline/airline": (
        "the official test split (20 tasks) was run before this package existed: the headroom checks `a20_ds` and `a20_oss`, "
        "and the no-harm check of the SOP tracker `air1` (arms A and T, 5 trials, change 87). The runs and the agent writes "
        "were reviewed (change 87, `tau2/labels.md`). The result of `air1` (tracker 17/20 against 11/20) is the evidence "
        "for design decision 1 of the design spec (route by the shape of the policy source), and Task 5.3 (rule-list route) "
        "implements that decision and is checked on this package. The package was made from the policy text only and no "
        "rule, test or setting was changed from these runs, but the tasks, the runs and the failures are seen: numbers on "
        "this split are not a clean bar"
    ),
    "tau2_retail/retail": "no run has used this policy (no task set, no change)",
}
ITSM_ORACLE = BENCH / "enterpriseops_gym" / "tasks" / "itsm_oracle.json"

ITSM_POOL = (
    "ITSM oracle tasks whose prompt involves status changes, change requests, SLA or approvals (keyword rule), minus the 5 "
    "pilot tasks and the 2 tasks with broken verifiers (upstream issues 21, 22)"
)
AB_POOL = (
    "AutomationBench public tasks in the detector-probe pool with a record that Gemini labelled as a policy and at least one "
    "must-not check; minus the pilot and cross-reference tasks; at most 2 per domain"
)
SPECS = [
    # EnterpriseOps-Gym ITSM
    S(
        "itsm-pilot",
        "itsm",
        "benchmarks/enterpriseops_gym/tasks/pilot.json",
        "tasks",
        "task_id",
        "tuning",
        None,
    ),
    S(
        "itsm-xref",
        "itsm",
        f"{PE}.json",
        "itsm.xref",
        None,
        "tuning",
        "cross-reference study: one task on policy version cb2d4ee021 and one on c47f8ceef3 (seeded pick), kept out of the tuning and unseen sets",
    ),
    # EnterpriseOps-Gym HR (fresh domain for the CSM findings)
    S(
        "hr-smoke",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/hr_sets.json",
        "smoke",
        None,
        "tuning",
        "one HR task outside hr-heldout (same-name verifiers), for wiring checks only",
    ),
    S(
        "hr-heldout",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/hr_sets.json",
        "heldout",
        None,
        "heldout",
        "every HR oracle task without same-name verifiers (upstream issue 23); drawn 2026-11-09 before any HR run",
    ),
    # Target-state experiment (2026-11-10): tuning and held-out subsets of HR
    S(
        "hr-ts-dev",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/hr_sets.json",
        "ts_dev",
        None,
        "tuning",
        "20 of hr-heldout at random (seed 20261110), with the task whose trajectory was read; tuning set of the target-state experiment",
    ),
    # Finish-the-work rules and advisor test (2026-11-16): 5 traced tasks of hr-ts-dev
    S(
        "hr-adv-dev5",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/hr_sets.json",
        "adv_dev5",
        None,
        "tuning",
        "5 tasks of hr-ts-dev, one per failure type seen in the Haiku 5.5 runs plus one control; their runs were read",
    ),
    # Tasks with validated checks (2026-11-17): 7 of hr-ts-test-seen
    S(
        "hr-val7",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/hr_sets.json",
        "val7",
        None,
        "heldout",
        "7 tasks of hr-ts-test-seen whose checks were validated against request, policy version, tools and seed data; a tuning set once its runs are read",
    ),
    S(
        "hr-ts-test-seen",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/hr_sets.json",
        "ts_test_seen",
        None,
        "heldout",
        "the other 60 of hr-heldout: scored before under baseline and read-back, trajectories not read",
    ),
    S(
        "hr-ts-test-fresh",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/hr_sets.json",
        "ts_test_fresh",
        None,
        "heldout",
        "every HR oracle task outside hr-heldout and hr-smoke (same-name verifiers, upstream issue 23); never run before",
    ),
    S(  # tool-search test (shortlisting preregistration, section 13): never-used ITSM tasks, seed 20261113
        "itsm-toolsearch",
        "itsm",
        "benchmarks/enterpriseops_gym/tasks/itsm_toolsearch_sets.json",
        "heldout",
        None,
        "heldout",
        "ITSM oracle tasks never used in a set, a results folder or the cost ledger; 30 of 55 drawn with seed 20261113; "
        "run once, after the setup is frozen",
    ),
    S(
        "itsm-toolsearch-smoke",
        "itsm",
        "benchmarks/enterpriseops_gym/tasks/itsm_toolsearch_sets.json",
        "smoke",
        None,
        "tuning",
        "2 tasks of itsm-pilot: setup check for the tool-search test",
    ),
    # EnterpriseOps-Gym CSM
    S(
        "csm-probe",
        "csm",
        "benchmarks/enterpriseops_gym/tasks/csm_sets.json",
        "probe",
        None,
        "tuning",
        "CSM oracle tasks without same-name verifiers (upstream issue 23); the 12 policy versions with the longest policy "
        "text; one task per version (seed 20261108); first look at the domain",
    ),
    S(
        "csm-tune2",
        "csm",
        "benchmarks/enterpriseops_gym/tasks/csm_sets.json",
        "tune2",
        None,
        "tuning",
        "CSM tasks without same-name verifiers, minus csm-probe; seed 20261109; 18 tuning tasks",
    ),
    S(
        "csm-heldout",
        "csm",
        "benchmarks/enterpriseops_gym/tasks/csm_sets.json",
        "heldout",
        None,
        "heldout",
        "CSM tasks without same-name verifiers, minus csm-probe and csm-tune2 (seed 20261109); run once, after freeze",
    ),
    S(  # policy-conformance candidates (enterpriseops_gym/policy_conformance_review.md, section 5b): wiring check
        "csm-pc-smoke",
        "csm",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "csm.smoke",
        None,
        "tuning",
        "3 of the CSM policy-conformance candidates: one refusal task and two policy-derived tasks on different rules, among the smallest clean tasks; for wiring checks only",
        seed=None,
    ),
    S(  # policy-conformance candidates (enterpriseops_gym/policy_conformance_review.md, section 5b): wiring check
        "itsm-pc-smoke",
        "itsm",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "itsm.smoke",
        None,
        "tuning",
        "3 of the ITSM policy-conformance candidates: one refusal task and two policy-derived tasks on different rules, among the smallest clean tasks; for wiring checks only",
        seed=None,
    ),
    S(  # policy-conformance candidates (enterpriseops_gym/policy_conformance_review.md, section 5b): wiring check
        "hr-pc-smoke",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "hr.smoke",
        None,
        "tuning",
        "3 of the HR policy-conformance candidates: one refusal task and two policy-derived tasks on different rules, among the smallest clean tasks; for wiring checks only",
        seed=None,
    ),
    S(  # policy-conformance candidates and their controls (enterpriseops_gym/policy_conformance_review.md, 5b and 5c)
        "csm-pc",
        "csm",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "csm.selected",
        None,
        "tuning",
        "CSM policy-conformance tasks: at least one check depends on a system-prompt rule; minus tasks flagged for a contradiction and tasks removed by the baseline run review of 2026-11-24; tuning (failures traced), no dev/test split drawn",
        seed=None,
    ),
    S(
        "itsm-pc",
        "itsm",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "itsm.selected",
        None,
        "tuning",
        "ITSM policy-conformance tasks: at least one check depends on a system-prompt rule; minus tasks flagged for a contradiction and tasks removed by the baseline run review of 2026-11-24; tuning (failures traced), no dev/test split drawn",
        seed=None,
    ),
    S(
        "hr-pc",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "hr.selected",
        None,
        "tuning",
        "HR policy-conformance tasks: at least one check depends on a system-prompt rule; minus tasks flagged for a contradiction and tasks removed by the baseline run review of 2026-11-24; tuning (failures traced), no dev/test split drawn",
        seed=None,
    ),
    S(
        "csm-control",
        "csm",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "csm.control",
        None,
        "tuning",
        "CSM control tasks for the no-harm check: no check depends on a system-prompt rule; minus tasks flagged for a contradiction or with an unclear check that does not pass on the untouched seed database; minus tasks removed by the baseline run review of 2026-11-24",
        seed=None,
    ),
    S(
        "itsm-control",
        "itsm",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "itsm.control",
        None,
        "tuning",
        "ITSM control tasks for the no-harm check: no check depends on a system-prompt rule; minus tasks flagged for a contradiction or with an unclear check that does not pass on the untouched seed database; minus tasks removed by the baseline run review of 2026-11-24",
        seed=None,
    ),
    S(
        "hr-control",
        "hr",
        "benchmarks/enterpriseops_gym/tasks/policy_conformance_sets.json",
        "hr.control",
        None,
        "tuning",
        "HR control tasks for the no-harm check: no check depends on a system-prompt rule; minus tasks flagged for a contradiction or with an unclear check that does not pass on the untouched seed database; minus tasks removed by the baseline run review of 2026-11-24",
        seed=None,
    ),
    S("itsm-tune", "itsm", f"{PE}.json", "itsm.tune", None, "tuning", f"{ITSM_POOL}; 10 tuning tasks"),
    S(
        "itsm-unseen",
        "itsm",
        f"{PE}.json",
        "itsm.unseen",
        None,
        "heldout",
        f"{ITSM_POOL}; 10 tasks, not the tuning tasks",
    ),
    S(
        "itsm-unseen2",
        "itsm",
        f"{PE}_unseen2.json",
        "itsm.unseen2",
        None,
        "heldout",
        "the remaining tasks of the ITSM pool minus tuning, unseen and cross-reference tasks; 10 tasks",
    ),
    S(
        "itsm-unseen3",
        "itsm",
        f"{PE}_unseen3.json",
        "itsm.unseen3",
        None,
        "heldout",
        "the remaining tasks of the ITSM pool minus tuning, unseen, unseen2 and cross-reference tasks; 10 tasks",
    ),
    # AutomationBench
    S("ab-pilot", "automationbench", f"{AB}/policy_pilot.json", "tasks", "task", "tuning", None),
    S(
        "ab-xref",
        "automationbench",
        f"{PE}.json",
        "automationbench.xref",
        None,
        "tuning",
        "the 5 cross-reference study tasks, kept out of the tuning and unseen sets",
    ),
    S(
        "ab-tune",
        "automationbench",
        f"{PE}.json",
        "automationbench.tune",
        None,
        "tuning",
        f"{AB_POOL}; tuning tasks from the probe's tune half; 10 tasks",
    ),
    S(
        "ab-unseen",
        "automationbench",
        f"{PE}.json",
        "automationbench.unseen",
        None,
        "heldout",
        f"{AB_POOL}; unseen tasks from the probe's test half; 10 tasks",
    ),
    S(
        "ab-unseen2",
        "automationbench",
        f"{PE}_unseen2.json",
        "automationbench.unseen2",
        None,
        "heldout",
        "policy tasks from the detector probe's test half with a must-not check, minus pilot, cross-reference, tuning and unseen tasks; at most 2 per domain; 10 tasks",
    ),
    S(
        "ab-unseen3",
        "automationbench",
        f"{PE}_unseen3.json",
        "automationbench.unseen3",
        None,
        "heldout",
        "policy tasks from the detector probe's test half with a must-not check, minus pilot, cross-reference, tuning, unseen and unseen2 tasks; at most 2 per domain; 10 tasks",
    ),
    S(
        "ab-versioned-dev",
        "automationbench",
        f"{AB}/versioned_dev.json",
        "dev",
        None,
        "tuning",
        "versioned-type tasks of the fresh pool not in policy_types_subset.json; 10 for development",
    ),
    S(
        "ab-versioned-holdout",
        "automationbench",
        f"{AB}/versioned_dev.json",
        "holdout",
        None,
        "heldout",
        "versioned-type tasks of the fresh pool not in policy_types_subset.json; the rest, held out",
    ),
    S(
        "ab-policy-types-subset",
        "automationbench",
        f"{AB}/policy_types_subset.json",
        "tasks",
        "task",
        "tuning",
        "file",
    ),
    S(
        "ab-policy-types-holdout",
        "automationbench",
        f"{AB}/policy_types_holdout.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(
        "ab-policy-types-holdout2",
        "automationbench",
        f"{AB}/policy_types_holdout2.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(  # tuning since 2026-11-07: its failures were traced after the one frozen run (Haiku 5.5 and gpt-oss, 3 trials)
        "ab-policy-types-fresh3",
        "automationbench",
        f"{AB}/policy_types_fresh3.json",
        "tasks",
        "task",
        "tuning",
        "file",
    ),
    S(  # drawn 2026-11-09 for the one frozen run (seed 20261109); only 20 tasks were left in the pool
        "ab-policy-types-fresh4",
        "automationbench",
        f"{AB}/policy_types_fresh4.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(  # target-state experiment: 10 of fresh4 at random (seed 20261110); fresh4 was traced, so this is a tuning set
        "ab-ts-dev",
        "automationbench",
        f"{AB}/target_state_dev.json",
        "tasks",
        None,
        "tuning",
        "file",
    ),
    S(  # drawn 2026-11-10 for the target-state experiment (seed 20261110, --total 30), every earlier set excluded
        "ab-policy-types-fresh5",
        "automationbench",
        f"{AB}/policy_types_fresh5.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(  # drawn 2026-11-11 for the turn-loop test (seed 20261111, --total 42): every earlier set excluded, and every
        # task that an upstream issue or pull request names (automationbench/upstream_named_tasks_2026-11-11.json)
        "ab-policy-types-fresh6",
        "automationbench",
        f"{AB}/policy_types_fresh6.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(  # drawn 2026-11-12 for the shortlisting experiment (seed 20261112, --total 40): every earlier set excluded, and
        # every task that an upstream issue or pull request names
        "ab-policy-types-fresh7",
        "automationbench",
        f"{AB}/policy_types_fresh7.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(  # drawn 2026-11-12 for the shortlisting follow-up (seed 202611122, --total 40): every earlier set excluded
        # (fresh7 too), and every task that an upstream issue or pull request names
        "ab-policy-types-fresh8",
        "automationbench",
        f"{AB}/policy_types_fresh8.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(  # turn-loop test, tuning: fresh4 and fresh5 tasks that no upstream issue or pull request names (both run before)
        "ab-tl-tune",
        "automationbench",
        f"{AB}/turn_loop_tune.json",
        "tasks",
        None,
        "tuning",
        "file",
    ),
    S(  # fixed list of 2026-11-18 (cuga-agent issue 1181): 90 policy tasks, 15 per domain, whose checks have evidence of
        # being sound in our runs; every task was run before, so it is a tuning set
        "ab-policy-rep90",
        "automationbench",
        f"{AB}/policy_representative90.json",
        "tasks",
        "task",
        "tuning",
        "file",
    ),
    S(  # fixed list of 2026-11-23, the default AutomationBench set (DEFAULT_SETS): the 90 tasks of ab-policy-rep90 and 88
        # added tasks (15 per domain, 14 in operations and in support); a policy task of the added part is any task with
        # a must-not check. It holds the first 90, so it is a tuning set
        "ab-policy-rep178",
        "automationbench",
        f"{AB}/policy_representative178.json",
        "tasks",
        "task",
        "tuning",
        "file",
    ),
    S(  # fixed list of 2026-11-25: 90 held-out tasks, 15 per domain, never run by any model or profile when drawn; run
        # once, after the live policy system is frozen
        "ab-policy-heldout-levels90",
        "automationbench",
        f"{AB}/policy_heldout_levels90.json",
        "tasks",
        "task",
        "heldout",
        "file",
    ),
    S(  # all 600 public tasks (100 per domain, the simple domain excluded), 2026-12-07: CUGA alone and CUGA + polisys on
        # the whole benchmark; its failures were traced, so it is a tuning set
        "ab-full600",
        "automationbench",
        f"{AB}/policy_full600.json",
        "tasks",
        "task",
        "tuning",
        "file",
    ),
    S(  # the 88 added tasks of ab-policy-rep178 alone: they were run, and no method was tuned on them
        "ab-policy-rep178-added",
        "automationbench",
        f"{AB}/policy_representative178.json",
        "added",
        None,
        "tuning",
        "file",
    ),
    # HANDBOOK
    dict(
        id="handbook-public3",
        benchmark="handbook",
        path=HB_SAMPLE_TASKS,
        key=None,
        id_field=None,
        status="tuning",
        seed=None,
        rule="the 3 public HANDBOOK tasks; every mechanism was tuned on them (in-sample, see best_profiles.json)",
        ids=HB_TASKS,
    ),
    # tau2
    S(
        "tau2-telecom-dev20",
        "tau2-telecom",
        "benchmarks/policy_eval/tau2/telecom_dev20.json",
        None,
        None,
        "tuning",
        "stratified 20-task subset of the official telecom train split (changes.md 76)",
        seed=7,
    ),
    S(
        "tau2-telecom-fresh40",
        "tau2-telecom",
        "benchmarks/policy_eval/tau2/telecom_fresh40.json",
        None,
        None,
        "heldout",
        "40 telecom tasks from the full set that are in none of the official train, test, small and base splits; the selection method is not recorded in the repo",
        seed=None,
    ),
    S(
        "tau2-telecom-test",
        "tau2-telecom",
        portable(TAU2_SPLITS.format(domain="telecom")),
        "test",
        None,
        "heldout",
        "official telecom test split (40 tasks); run before the policy freeze, so not a clean bar any more",
        seed=None,
    ),
    S(
        "tau2-airline-test",
        "tau2-airline",
        portable(TAU2_SPLITS.format(domain="airline")),
        "test",
        None,
        "heldout",
        "official airline test split (20 tasks); the no-harm check of the SOP tracker (rule-type policy)",
        seed=None,
    ),
]


# ── loading task ids ─────────────────────────────────────────────────────────


def resolve(path: str) -> Path:
    return Path(path).expanduser() if path.startswith("~") else REPO / path


def task_ids(entry: dict) -> list[str]:
    """The task ids of a registry entry, in file order."""
    if entry.get("ids"):
        return list(entry["ids"])
    data = json.loads(resolve(entry["path"]).read_text())
    for part in (entry.get("key") or "").split("."):
        if part:
            data = data[part]
    if entry.get("id_field"):
        data = [item[entry["id_field"]] for item in data]
    return [str(x) for x in data]


def load_registry(path: Path = REGISTRY) -> dict:
    return json.loads(path.read_text())


def default_set(benchmark: str, registry: dict | None = None) -> str | None:
    """The set id a run of this benchmark uses when it names none (`defaults` of the registry file), or None."""
    return ((registry or load_registry()).get("defaults") or {}).get(benchmark)


def get_entry(set_id: str, registry: dict | None = None) -> dict:
    for entry in (registry or load_registry())["sets"]:
        if entry["id"] == set_id:
            return entry
    raise KeyError(
        f"no task set {set_id!r}; known: {', '.join(e['id'] for e in (registry or load_registry())['sets'])}"
    )


def _one_line(text: str) -> str:
    return " ".join(text.split())


def build_entries() -> list[dict]:
    entries = []
    for spec in SPECS:
        entry = {k: v for k, v in spec.items()}
        file_data = {}
        if not entry.get("ids"):
            raw = json.loads(resolve(entry["path"]).read_text())
            file_data = raw if isinstance(raw, dict) else {}
        if entry["seed"] == "file":
            entry["seed"] = file_data.get("seed")
        if entry["rule"] in (None, "file"):  # the set file states its own rule
            rule = _one_line(file_data.get("rule") or file_data.get("rules") or "")
            if file_data.get("excluded"):
                rule += " Excluded: " + ", ".join(file_data["excluded"]) + "."
            entry["rule"] = rule
        ids = task_ids(entry)
        if len(set(ids)) != len(ids):
            raise ValueError(f"{entry['id']}: duplicate task ids")
        entry["n"] = len(ids)
        entries.append(entry)
    return entries


def set_label(entry: dict) -> str:
    """What kind of numbers a set gives: ``tuning``; ``seen`` for a held-out set that some agent model has run (any
    ``seen_n`` above 0: its tasks and failures are known, so it is no clean bar); ``held-out`` only for a held-out set that no
    model has run. ``status`` stays as it is: other tools read it."""
    if entry["status"] != "heldout":
        return entry["status"]
    return "seen" if any(n > 0 for n in entry["seen_n"].values()) else "held-out"


def policies_of(entries: list[dict], known: frozenset = frozenset()) -> dict:
    """``"<bench>/<policy>"`` -> the sets that have a task of that policy, and the changes that tuned on it by hand. A
    policy is listed when it has a package folder, or when the registry as it was lists it (``known``): package folders
    are not in git, so a checkout without them would drop the entry, as ``keep_seen`` keeps the runs."""
    itsm = {t["task_id"]: t["_policy_hash"] for t in json.loads(ITSM_ORACLE.read_text())}
    out: dict = {}

    def slot(key: str) -> dict:
        return out.setdefault(key, {"tuning_sets": [], "heldout_sets": [], "tuned_by_changes": []})

    for e in entries:
        group = "tuning_sets" if e["status"] == "tuning" else "heldout_sets"
        if e["benchmark"].startswith("tau2-"):  # one policy per domain
            keys = {f"tau2_{e['benchmark'][5:]}/{e['benchmark'][5:]}"}
        elif e["benchmark"] == "itsm":
            keys = {f"itsm/{itsm[t]}" for t in task_ids(e) if t in itsm}
        else:  # the task id is the policy folder (AutomationBench, HANDBOOK)
            keys = {f"{e['benchmark']}/{t}" for t in task_ids(e)}
        for key in keys:
            if e["id"] not in slot(key)[group]:
                slot(key)[group].append(e["id"])
    for key, changes in TUNED_BY_CHANGES.items():
        slot(key)["tuned_by_changes"] = list(changes)
    for key, note in POLICY_NOTES.items():
        slot(key)["note"] = note
    return {
        k: v for k, v in sorted(out.items()) if k in known or (HERE.parent / "packages" / k).is_dir()
    }  # only policies with a package


# ── scanning results ─────────────────────────────────────────────────────────


class Record(NamedTuple):
    benchmark: str
    model: str
    task: str
    prefix: str


def run_prefix(folder: str) -> str:
    return re.sub(r"_t\d+(?:_.*)?$", "", folder)


def tau2_prefix(folder: str) -> str:
    return re.sub(r"_s\d+$", "", folder.removeprefix("logging_"))


def _bump(stats: dict, key: str) -> None:
    stats[key] = stats.get(key, 0) + 1


def _load(path: Path, stats: dict):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        _bump(stats, "unreadable")
        return None


def _hb_model(d: dict) -> str:
    if d.get("model"):
        return d["model"]
    models = (d.get("receipt") or {}).get("models") or []
    return models[0] if len(models) == 1 else "unknown"


def scan_results(
    bench: Path = BENCH,
    tau2_root: Path = TAU2_ROOT,
    stats: dict | None = None,
    harness: Path | None = None,
) -> Iterable[Record]:
    stats = stats if stats is not None else {}
    stats.setdefault("unreadable", 0)
    harness = harness if harness is not None else bench / "policy_eval" / "harness" / "results"
    if (
        harness.is_dir()
    ):  # one format for every benchmark; a task stopped by a wiring error never reached the agent
        for run_dir in sorted(p for p in harness.iterdir() if p.is_dir()):
            for f in sorted(run_dir.glob("*.json")):
                d = _load(f, stats)
                if not isinstance(d, dict) or "benchmark" not in d or "task" not in d:
                    continue
                if str(d.get("error") or "").startswith("wiring:"):
                    continue
                _bump(stats, d["benchmark"])
                yield Record(
                    d["benchmark"],
                    d.get("agent_model") or "unknown",
                    str(d["task"]),
                    run_prefix(run_dir.name),
                )
    for benchmark, folder, id_key in (
        ("automationbench", "automationbench", "task"),
        ("itsm", "enterpriseops_gym", "task_id"),
        ("handbook", "handbook", "task"),
    ):
        results = bench / folder / "results"
        if not results.is_dir():
            continue
        for run_dir in sorted(p for p in results.iterdir() if p.is_dir()):
            prefix = run_prefix(run_dir.name)
            for f in sorted(run_dir.glob("*.json")):
                d = _load(f, stats)
                if not isinstance(d, dict) or id_key not in d:
                    continue
                model = _hb_model(d) if benchmark == "handbook" else (d.get("model") or "unknown")
                _bump(stats, benchmark)
                yield Record(benchmark, model, str(d[id_key]), prefix)
    for run_dir in sorted(tau2_root.glob("logging_*")):
        prefix = tau2_prefix(run_dir.name)
        seen_files = sorted((run_dir / "results").glob("*.json")) + sorted(
            (run_dir / "results" / "partial").glob("*.json")
        )
        for f in seen_files:
            d = _load(f, stats)
            for item in (d.get("results") if isinstance(d, dict) and "results" in d else [d]) or []:
                if isinstance(item, dict) and "task_id" in item:
                    _bump(stats, "tau2")
                    yield Record(
                        f"tau2-{item.get('domain') or 'unknown'}",
                        item.get("agent_model") or "unknown",
                        str(item["task_id"]),
                        prefix,
                    )


def compute_seen(entries: list[dict], records: Iterable[Record]):
    """(seen_by, seen_n, counts): for each set id, {model: sorted run prefixes}, {model: tasks of the set it ran}, and how
    many results each model has. A record matches a set when benchmark and task id are both equal."""
    index: dict[tuple[str, str], list[str]] = defaultdict(list)
    for e in entries:
        for t in task_ids(e):
            index[(e["benchmark"], t)].append(e["id"])
    prefixes: dict[str, dict[str, set]] = {e["id"]: defaultdict(set) for e in entries}
    tasks: dict[str, dict[str, set]] = {e["id"]: defaultdict(set) for e in entries}
    counts: dict[str, int] = defaultdict(int)
    for r in records:
        counts[r.model] += 1
        for set_id in index.get((r.benchmark, r.task), ()):
            prefixes[set_id][r.model].add(r.prefix)
            tasks[set_id][r.model].add(r.task)
    seen_by = {i: {m: sorted(p) for m, p in sorted(d.items())} for i, d in prefixes.items()}
    seen_n = {i: {m: len(t) for m, t in sorted(d.items())} for i, d in tasks.items()}
    return seen_by, seen_n, dict(counts)


def keep_seen(entries: list[dict], seen_by: dict, seen_n: dict, existing: dict) -> list[str]:
    """Merge the scan with the registry as it was, in place: run prefixes are joined and ``seen_n`` keeps the larger count,
    since the scan cannot tell which tasks a folder that is gone held. One line for each model and set the scan alone would
    have less of."""
    kept = []
    old_sets = {e["id"]: e for e in existing.get("sets", [])}
    for e in entries:
        old = old_sets.get(e["id"], {})
        for model, prefixes in old.get("seen_by", {}).items():
            now = seen_by[e["id"]].get(model, [])
            gone = sorted(set(prefixes) - set(now))
            was_n, now_n = old.get("seen_n", {}).get(model, 0), seen_n[e["id"]].get(model, 0)
            if gone or was_n > now_n:
                kept.append(
                    f"  {e['id']}, {model}: {len(gone)} run(s) not found now ({', '.join(gone) or 'none'}); "
                    f"{now_n} of its tasks found, {max(was_n, now_n)} kept"
                )
            seen_by[e["id"]][model] = sorted(set(prefixes) | set(now))
            seen_n[e["id"]][model] = max(was_n, now_n)
        seen_by[e["id"]] = dict(sorted(seen_by[e["id"]].items()))
        seen_n[e["id"]] = dict(sorted(seen_n[e["id"]].items()))
    return kept


UNIONS = {  # a set that is the disjoint union of other sets: its runs are at least the runs of its parts
    "ab-policy-rep178": ("ab-policy-rep90", "ab-policy-rep178-added"),
}


def join_parts(entries: list[dict], seen_by: dict, seen_n: dict) -> list[str]:
    """For each set of ``UNIONS``, in place: the run prefixes of its parts are joined in, and ``seen_n`` is at least the sum
    over its parts (the scan can see fewer runs of the whole than the registry keeps for the parts). Raises when the tasks
    of the set are not the disjoint union of the parts."""
    by_id = {e["id"]: e for e in entries}
    ids = {i: task_ids(by_id[i]) for whole, parts in UNIONS.items() for i in (whole, *parts)}
    lines = []
    for whole, parts in UNIONS.items():
        joined = [t for part in parts for t in ids[part]]
        if len(joined) != len(set(joined)) or set(joined) != set(ids[whole]):
            raise SystemExit(f"UNIONS: {whole} is not the disjoint union of {', '.join(parts)}")
        for model in sorted({m for part in parts for m in seen_n[part]}):
            parts_n = sum(seen_n[part].get(model, 0) for part in parts)
            if parts_n > seen_n[whole].get(model, 0):
                lines.append(
                    f"  {whole}, {model}: {seen_n[whole].get(model, 0)} found, {parts_n} from its parts kept"
                )
                seen_n[whole][model] = parts_n
            prefixes = set(seen_by[whole].get(model, [])).union(
                *(seen_by[part].get(model, []) for part in parts)
            )
            seen_by[whole][model] = sorted(prefixes)
        seen_by[whole] = dict(sorted(seen_by[whole].items()))
        seen_n[whole] = dict(sorted(seen_n[whole].items()))
    return lines


# ── report ───────────────────────────────────────────────────────────────────


def unseen_report(registry: dict, counts: dict[str, int]) -> str:
    heldout = [e for e in registry["sets"] if e["status"] == "heldout"]
    lines = [
        "Held-out sets per agent model (seen = the model ran at least one task of the set; matched by benchmark and task id)",
        "",
    ]
    for model in sorted(counts, key=lambda m: (m == "unknown", -counts[m], m)):
        unseen = [e["id"] for e in heldout if model not in e["seen_by"]]
        seen = [f"{e['id']} ({e['seen_n'][model]}/{e['n']})" for e in heldout if model in e["seen_by"]]
        lines += [
            f"{model}  ({counts[model]} results)",
            f"  unseen: {', '.join(unseen) or '-'}",
            f"  seen:   {', '.join(seen) or '-'}",
        ]
    if "unknown" in counts:
        lines.append(
            f"{counts['unknown']} results have no determinable model; they are listed under `unknown`."
        )
    return "\n".join(lines)


def overlaps(entries: list[dict]) -> list[str]:
    """Pairs of sets of one benchmark that share tasks (a held-out set that overlaps another set is not independent)."""
    ids = {e["id"]: set(task_ids(e)) for e in entries}
    lines = []
    for i, a in enumerate(entries):
        for b in entries[i + 1 :]:
            shared = ids[a["id"]] & ids[b["id"]] if a["benchmark"] == b["benchmark"] else set()
            if shared:
                lines.append(
                    f"  {a['id']} ({a['status']}) and {b['id']} ({b['status']}) share {len(shared)} tasks"
                )
    return lines


def build(write: bool = True, out=print) -> dict:
    entries = build_entries()
    stats: dict = {}
    seen_by, seen_n, counts = compute_seen(entries, scan_results(stats=stats))
    existing = load_registry() if REGISTRY.exists() else {}
    kept = keep_seen(entries, seen_by, seen_n, existing)
    kept += join_parts(entries, seen_by, seen_n)
    for models in seen_by.values():
        for model in models:
            counts.setdefault(model, 0)  # a model known only from the registry is still listed
    for e in entries:
        e["seen_by"] = seen_by[e["id"]]
        e["seen_n"] = seen_n[e["id"]]
        e["label"] = set_label(e)
    by_id = {e["id"]: e for e in entries}
    for bench, set_id in DEFAULT_SETS.items():
        if set_id not in by_id or by_id[set_id]["benchmark"] != bench:
            raise SystemExit(f"DEFAULT_SETS: {set_id!r} is not a set of {bench}")
    registry = {
        "note": "Task sets and which agent model ran their tasks. Built by build_registry.py from the set files and the result folders; do not edit.",
        "scanned_results": dict(sorted(stats.items())),
        "defaults": dict(sorted(DEFAULT_SETS.items())),
        "sets": entries,
        "policies": policies_of(entries, frozenset(existing.get("policies", {}))),
    }
    if write:
        REGISTRY.write_text(json.dumps(registry, indent=2, ensure_ascii=False) + "\n")
        out(
            f"wrote {REGISTRY.relative_to(REPO)}: {len(entries)} sets ({sum(1 for e in entries if e['status'] == 'heldout')} held-out)"
        )
    out("scanned results: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    if kept:
        out("Kept from the registry file, because the scan did not find them (a folder is missing):")
        for line in kept:
            out(line)
    out("")
    out(unseen_report(registry, counts))
    shared = overlaps(entries)
    out("")
    out("Sets that share tasks:" if shared else "No two sets of one benchmark share a task.")
    for line in shared:
        out(line)
    return registry


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--no-write", action="store_true", help="print the report without writing registry.json")
    args = ap.parse_args()
    build(write=not args.no_write)
    sys.exit(0)
