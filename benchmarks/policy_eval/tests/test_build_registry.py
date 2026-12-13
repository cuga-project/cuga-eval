import json
import sys
from collections import Counter
from pathlib import Path

import pytest

pytestmark = pytest.mark.regression  # CI runs "sanity or regression"

# at the end of sys.path: in the whole suite, a folder first on the path would hide installed packages
# (benchmarks/appworld, benchmarks/tau2 and benchmarks/policy_eval/tau2 have the names of real ones)
if str(Path(__file__).resolve().parents[1] / "sets") not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1] / "sets"))
import build_registry as br  # noqa: E402


def need_tau2_checkout():
    """The scan reads the τ² split files of the τ² checkout (``TAU2_WORKTREE``), which is not part of this repo."""
    if not Path(br.TAU2_SPLITS.format(domain="telecom")).is_file():
        pytest.skip("needs the τ² checkout with tau2-bench: set TAU2_WORKTREE (see SETUP.md)")


def entry(set_id, benchmark, ids, status="heldout"):
    return {
        "id": set_id,
        "benchmark": benchmark,
        "ids": ids,
        "status": status,
        "path": "x",
        "key": None,
        "id_field": None,
    }


def test_seen_by_matches_task_ids_not_run_names():
    entries = [entry("held", "automationbench", ["t.a", "t.b"]), entry("other", "automationbench", ["t.c"])]
    records = [
        br.Record("automationbench", "m1", "t.a", "smoke_x"),  # a run name unrelated to the set: still seen
        br.Record(
            "automationbench", "m1", "t.zzz", "held_run"
        ),  # a run named like the set, another task: not seen
        br.Record("automationbench", "m2", "t.c", "p_A"),
    ]
    seen_by, seen_n, counts = br.compute_seen(entries, records)
    assert seen_by == {"held": {"m1": ["smoke_x"]}, "other": {"m2": ["p_A"]}}
    assert seen_n == {"held": {"m1": 1}, "other": {"m2": 1}}
    assert counts == {"m1": 2, "m2": 1}


def test_same_id_in_another_benchmark_does_not_match_and_unknown_model_is_kept():
    entries = [entry("air", "tau2-airline", ["2", "6"])]
    records = [
        br.Record("tau2-retail", "m1", "2", "r"),  # retail also has a task "2"
        br.Record("tau2-airline", "unknown", "6", "a"),
        br.Record("tau2-airline", "m1", "6", "a"),
        br.Record("tau2-airline", "m1", "6", "b"),  # the same task twice counts once, both prefixes listed
    ]
    seen_by, seen_n, _ = br.compute_seen(entries, records)
    assert seen_by == {"air": {"m1": ["a", "b"], "unknown": ["a"]}}
    assert seen_n == {"air": {"m1": 1, "unknown": 1}}


def seen_entries():
    entries = [entry("held", "automationbench", ["t.a", "t.b"]), entry("new", "automationbench", ["t.c"])]
    return entries


def test_a_rebuild_keeps_what_a_missing_folder_held():
    existing = {
        "sets": [
            {
                "id": "held",
                "seen_by": {"m1": ["gone", "here"], "m2": ["gone2"]},
                "seen_n": {"m1": 2, "m2": 1},
            },
            {"id": "a set that left the list", "seen_by": {"m9": ["x"]}, "seen_n": {"m9": 1}},
        ]
    }
    entries = seen_entries()
    seen_by, seen_n, _ = br.compute_seen(entries, [br.Record("automationbench", "m1", "t.a", "here")])
    kept = br.keep_seen(entries, seen_by, seen_n, existing)
    assert seen_by == {"held": {"m1": ["gone", "here"], "m2": ["gone2"]}, "new": {}}
    assert seen_n == {"held": {"m1": 2, "m2": 1}, "new": {}}
    assert len(kept) == 2 and "gone" in kept[0] and "1 of its tasks found, 2 kept" in kept[0]


def test_a_rebuild_adds_what_it_finds_and_says_nothing_when_nothing_is_lost():
    existing = {"sets": [{"id": "held", "seen_by": {"m1": ["a"]}, "seen_n": {"m1": 1}}]}
    entries = seen_entries()
    records = [
        br.Record("automationbench", "m1", "t.a", "a"),
        br.Record("automationbench", "m1", "t.b", "b"),
        br.Record("automationbench", "m2", "t.c", "c"),
    ]
    seen_by, seen_n, _ = br.compute_seen(entries, records)
    assert br.keep_seen(entries, seen_by, seen_n, existing) == []
    assert seen_by == {"held": {"m1": ["a", "b"]}, "new": {"m2": ["c"]}}
    assert seen_n == {"held": {"m1": 2}, "new": {"m2": 1}}


def test_a_scan_that_finds_nothing_leaves_a_seen_set_seen(monkeypatch, tmp_path):
    need_tau2_checkout()
    """The whole path: the real set list, no result folder found, the labels stay as they were."""
    before = br.load_registry()
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(before))
    monkeypatch.setattr(br, "REGISTRY", path)
    monkeypatch.setattr(br, "scan_results", lambda stats=None: iter(()))
    said = []
    after = br.build(write=False, out=said.append)
    old = {e["id"]: e for e in before["sets"]}
    for e in after["sets"]:
        assert e["seen_by"] == old[e["id"]]["seen_by"] and e["seen_n"] == old[e["id"]]["seen_n"]
        assert e["label"] == old[e["id"]]["label"]
    assert any("a folder is missing" in line for line in said)


def test_a_first_build_with_no_file_has_only_what_the_scan_finds(monkeypatch, tmp_path):
    need_tau2_checkout()
    monkeypatch.setattr(br, "REGISTRY", tmp_path / "no_file.json")
    monkeypatch.setattr(br, "scan_results", lambda stats=None: iter(()))
    after = br.build(write=False, out=lambda line: None)
    assert all(e["seen_by"] == {} for e in after["sets"])


def test_prefixes_and_handbook_model():
    assert br.run_prefix("ph_AF_t1") == "ph_AF"
    assert br.run_prefix("tune_A_t1_discarded_sandbox") == "tune_A"
    assert br.run_prefix("smoke") == "smoke"
    assert br.tau2_prefix("logging_test1_A_s0") == "test1_A"
    assert (
        br._hb_model({"model": None, "receipt": {"models": ["azure/DeepSeek-V4-Pro"]}})
        == "azure/DeepSeek-V4-Pro"
    )
    assert br._hb_model({"model": None, "receipt": {"models": ["a", "b"]}}) == "unknown"
    assert br._hb_model({"model": None}) == "unknown"


def test_task_ids_follow_key_and_id_field(tmp_path):
    f = tmp_path / "set.json"
    f.write_text(json.dumps({"x": {"tune": ["a", "b"]}, "tasks": [{"task": "c"}, {"task": "d"}]}))
    assert br.task_ids({"path": str(f), "key": "x.tune", "id_field": None}) == ["a", "b"]
    assert br.task_ids({"path": str(f), "key": "tasks", "id_field": "task"}) == ["c", "d"]


def test_registry_file_has_the_agreed_entries():
    reg = br.load_registry()
    by_id = {e["id"]: e for e in reg["sets"]}
    assert (
        by_id["ab-policy-types-holdout2"]["status"] == "heldout"
        and by_id["ab-policy-types-holdout2"]["n"] == 31
    )
    assert {"gcp/gemini-3.8-flash", "aws/gpt-oss-120b"} <= set(by_id["ab-policy-types-holdout2"]["seen_by"])
    assert by_id["tau2-telecom-fresh40"]["n"] == 40 and by_id["tau2-telecom-fresh40"]["status"] == "heldout"
    assert br.get_entry("itsm-unseen3", reg)["n"] == len(br.task_ids(br.get_entry("itsm-unseen3", reg)))
    rep90 = br.task_ids(by_id["ab-policy-rep90"])  # a fixed list: 15 tasks of each of the 6 domains
    assert by_id["ab-policy-rep90"]["status"] == "tuning" and len(set(rep90)) == 90
    assert set(Counter(t.split(".")[0] for t in rep90).values()) == {15}
    rep178 = br.task_ids(by_id["ab-policy-rep178"])  # a fixed list: the 90 above and 88 added tasks
    added = br.task_ids(by_id["ab-policy-rep178-added"])
    assert len(set(rep178)) == 178 and by_id["ab-policy-rep178"]["status"] == "tuning"
    for set_id, ids in (
        ("ab-policy-rep90", rep90),
        ("ab-policy-rep178", rep178),
        ("ab-policy-rep178-added", added),
    ):
        assert (
            len(ids) == len(set(ids)) == by_id[set_id]["n"]
        )  # the harness runs the list, the report names the set by n
    for model, n in by_id["ab-policy-rep178"][
        "seen_n"
    ].items():  # the whole has at least the runs of its parts
        parts = by_id["ab-policy-rep90"]["seen_n"].get(model, 0) + by_id["ab-policy-rep178-added"][
            "seen_n"
        ].get(model, 0)
        assert n >= parts, model
    assert (
        len(reg["policies"]) >= 25
    )  # entries of policies whose package folder is not on this machine are kept
    assert set(rep90) <= set(rep178) and set(added) == set(rep178) - set(rep90)
    assert Counter(t.split(".")[0] for t in added) == {
        "sales": 15, "marketing": 15, "finance": 15, "hr": 15, "operations": 14, "support": 14
    }  # fmt: skip
    assert br.default_set("automationbench", reg) == "ab-policy-rep178"  # what a run without --set uses
    assert br.default_set("tau2", reg) is None
    for bench, set_id in reg["defaults"].items():
        assert by_id[set_id]["benchmark"] == bench
    assert not any(e["path"].startswith("/") for e in reg["sets"]), "a machine path in the registry file"


def test_the_full_set_has_every_public_task_once_and_holds_the_other_sets():
    reg = br.load_registry()
    by_id = {e["id"]: e for e in reg["sets"]}
    full = br.task_ids(by_id["ab-full600"])  # a fixed list: 100 tasks of each of the 6 domains
    assert len(full) == len(set(full)) == by_id["ab-full600"]["n"] == 600
    assert by_id["ab-full600"]["status"] == "tuning"
    assert Counter(t.split(".")[0] for t in full) == {
        "sales": 100, "marketing": 100, "finance": 100, "hr": 100, "operations": 100, "support": 100
    }  # fmt: skip
    for set_id in ("ab-policy-rep178", "ab-policy-heldout-levels90"):
        assert set(br.task_ids(by_id[set_id])) <= set(full), set_id
    untouched = json.loads(br.resolve(by_id["ab-full600"]["path"]).read_text())["untouched"]
    assert set(untouched) <= set(full)


def test_a_union_set_keeps_at_least_the_runs_of_its_parts(monkeypatch):
    monkeypatch.setattr(br, "UNIONS", {"whole": ("a", "b")})
    entries = [
        {"id": "a", "ids": ["t1", "t2"]},
        {"id": "b", "ids": ["t3"]},
        {"id": "whole", "ids": ["t1", "t2", "t3"]},
    ]
    # kept from the registry: 2 tasks of a, 0 of b; the scan now finds 1 of b and 2 of the whole
    seen_n = {"a": {"m": 2}, "b": {"m": 1}, "whole": {"m": 2}}
    seen_by = {"a": {"m": ["old"]}, "b": {"m": ["new"]}, "whole": {"m": ["new"]}}
    lines = br.join_parts(entries, seen_by, seen_n)
    assert seen_n["whole"] == {"m": 3} and seen_by["whole"] == {"m": ["new", "old"]} and len(lines) == 1
    entries[2]["ids"] = ["t1", "t2"]
    with pytest.raises(SystemExit, match="disjoint union"):
        br.join_parts(entries, seen_by, seen_n)


def test_a_policy_the_registry_lists_is_kept_on_a_machine_without_its_package_folder():
    entries = [
        {"id": "s", "benchmark": "automationbench", "status": "tuning", "ids": ["no.such_policy_folder"]}
    ]
    assert "automationbench/no.such_policy_folder" not in br.policies_of(entries)
    kept = br.policies_of(entries, frozenset({"automationbench/no.such_policy_folder"}))
    assert kept["automationbench/no.such_policy_folder"]["tuning_sets"] == ["s"]


def test_a_harness_result_counts_and_a_wiring_stop_does_not(tmp_path):
    run = tmp_path / "harness" / "smk_t1"
    run.mkdir(parents=True)
    (run / "a.json").write_text(
        json.dumps(
            {"benchmark": "tau2-telecom", "task": "t1", "agent_model": "aws/gpt-oss-120b", "error": None}
        )
    )
    (run / "b.json").write_text(
        json.dumps({"benchmark": "itsm", "task": "t2", "agent_model": "m", "error": "wiring: no package"})
    )
    records = list(br.scan_results(bench=tmp_path, tau2_root=tmp_path / "none", harness=tmp_path / "harness"))
    assert [(r.benchmark, r.model, r.task, r.prefix) for r in records] == [
        ("tau2-telecom", "aws/gpt-oss-120b", "t1", "smk")
    ]
