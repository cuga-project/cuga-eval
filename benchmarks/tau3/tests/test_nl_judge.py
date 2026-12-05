"""run_tau3's check of tau2's NL-assertion judge: which tasks need it, and the check before a run that
fails fast when the user key slot cannot reach tau2's judge model."""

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
