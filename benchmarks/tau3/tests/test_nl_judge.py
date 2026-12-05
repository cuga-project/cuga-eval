"""run_tau3's check of tau2's NL-assertion judge: which tasks need it, the check before a run that fails fast
when the judge's key slot cannot reach tau2's judge model, and the OPENAI_* variables that slot becomes."""

import json
import os
from types import SimpleNamespace

import pytest

pytest.importorskip("tau2")

import run_tau3  # noqa: E402
from tau2.data_model.tasks import RewardType  # noqa: E402
from tau2.evaluator import evaluator_nl_assertions as nl  # noqa: E402
from tau2.utils import llm_utils  # noqa: E402

pytestmark = pytest.mark.sanity


def _task(task_id, *basis):
    return SimpleNamespace(id=task_id, evaluation_criteria=SimpleNamespace(reward_basis=list(basis)))


def test_nl_judged_tasks_are_those_whose_reward_includes_an_nl_assertion():
    tasks = [
        _task("t_db", RewardType.DB),
        _task("t_db_nl", RewardType.DB, RewardType.NL_ASSERTION),
        _task("t_action", RewardType.ACTION),
        SimpleNamespace(id="t_none", evaluation_criteria=None),
    ]
    assert run_tau3.nl_judged_tasks(tasks) == ["t_db_nl"]


def test_check_nl_judge_calls_tau2s_judge_and_fails_the_run_without_the_error_text(monkeypatch):
    monkeypatch.setattr(nl, "DEFAULT_LLM_NL_ASSERTIONS", "provider/judge-b")
    monkeypatch.setattr(nl, "DEFAULT_LLM_NL_ASSERTIONS_ARGS", {"temperature": 0.0})
    seen = {}

    def unreachable(**kwargs):
        seen.update(kwargs)
        error = RuntimeError("model not available at https://proxy-host-marker.invalid/v1")
        error.status_code = 403
        raise error

    monkeypatch.setattr(llm_utils, "generate", unreachable)
    with pytest.raises(SystemExit) as exc:
        run_tau3.check_nl_judge(["t_db_nl"])
    message = str(exc.value)
    assert "provider/judge-b" in message and "t_db_nl" in message and "status 403" in message
    assert "--task-ids" in message
    assert "proxy-host-marker" not in message
    assert seen["model"] == "provider/judge-b" and seen["temperature"] == 0.0


def test_check_nl_judge_passes_when_the_judge_answers(monkeypatch):
    monkeypatch.setattr(llm_utils, "generate", lambda **kwargs: SimpleNamespace(content="OK"))
    assert run_tau3.check_nl_judge(["t_db_nl"]) is None


def test_the_judge_slot_becomes_the_openai_variables_with_a_v1_base():
    expected = {
        "OPENAI_API_KEY": "k-marker-2c9d",  # pragma: allowlist secret — an invented marker
        "OPENAI_BASE_URL": "https://judge.invalid/v1",
        "OPENAI_API_BASE": "https://judge.invalid/v1",
    }
    assert run_tau3.openai_env("https://judge.invalid/", "k-marker-2c9d") == expected
    assert run_tau3.openai_env("https://judge.invalid/v1", "k-marker-2c9d") == expected


def test_the_manifest_names_the_judge_slot_and_never_its_key(tmp_path, capsys, monkeypatch):
    # main() sets tau2's credentials in os.environ; monkeypatch puts the originals back afterwards
    names = (
        "LITELLM_PROXY_API_BASE",
        "LITELLM_PROXY_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
    )
    for name in (*names, "PATH"):
        monkeypatch.setenv(name, os.environ.get(name, ""))
    env_file = tmp_path / ".env"
    env_file.write_text(
        "".join(
            f"LITELLM_PROXY_API_BASE_{slot}=https://{slot}.invalid\nLITELLM_PROXY_API_KEY_{slot}=key-marker-{slot}\n"
            for slot in ("a", "u", "j")
        )
    )
    common = ["--env-file", str(env_file), "--agent-llm", "agent", "--key-slot", "a", "--user-key-slot", "u"]
    common += ["--user-llm", "litellm_proxy/user", "--runs-dir", str(tmp_path), "--save-to", "r", "--dry-run"]
    assert run_tau3.main([*common, "--judge-key-slot", "j"]) == 0
    printed = capsys.readouterr().out
    manifest = json.loads(printed)
    assert manifest["judge_key_slot"] == "j" and manifest["nl_judge_llm"] == nl.DEFAULT_LLM_NL_ASSERTIONS
    assert "key-marker" not in printed and "j.invalid" not in printed
    assert run_tau3.main(common) == 0
    assert "judge_key_slot" not in json.loads(capsys.readouterr().out)
