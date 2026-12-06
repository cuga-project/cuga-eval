"""The runner's defaults are the reference setting, and the default CUGA configuration gives CUGA what the reference
run gave it.

cuga_config.load hashes the TOML and every file its [prompt] appends, so a change to the configuration or to one of
its paragraphs fails here. The instruction's hash is that of the instruction the reference run recorded in its
manifest. To measure another setting, pass --cuga-config (and other options) instead of editing the defaults.
"""

import hashlib

import pytest
from cuga_tau3 import cuga_config

pytestmark = pytest.mark.sanity

CONFIG_SHA256 = "804232ef7036d0ff96609f882d108d06427f04d520de17e5f1f0b8d5fef9bb15"  # pragma: allowlist secret
INSTRUCTION_SHA256 = (
    "f0d8b61691cf38716994f561af628475b9e3ed0eb967b7c38a38080d4c76e532"  # pragma: allowlist secret
)
USER_LLM = ["--user-llm", "litellm_proxy/provider/user-model"]


def test_the_runner_defaults_to_the_reference_configuration():
    run_tau3 = pytest.importorskip("run_tau3")
    parsed = run_tau3.parse_args(USER_LLM)
    assert parsed.cuga_config == run_tau3.DEFAULT_CUGA_CONFIG
    assert parsed.cuga_config.name == "cuga_config.toml"


def test_the_runner_defaults_to_the_reference_setting():
    run_tau3 = pytest.importorskip("run_tau3")
    parsed = run_tau3.parse_args(USER_LLM)
    assert (parsed.num_trials, parsed.seed, parsed.max_tool_calls) == (4, 300, 120)
    assert parsed.task_ids is None  # every task of the split
    assert parsed.user_llm_args == {"reasoning_effort": "low"}
    assert run_tau3.DEFAULT_RETRIEVAL_CONFIG == "alltools"  # applied for banking_knowledge when none is given


def test_the_tool_call_budget_is_1_to_120():
    run_tau3 = pytest.importorskip("run_tau3")
    assert run_tau3.MAX_TOOL_CALLS_LIMIT == 120
    assert run_tau3.parse_args([*USER_LLM, "--max-tool-calls", "80"]).max_tool_calls == 80
    with pytest.raises(SystemExit, match="between 1 and 120"):
        run_tau3.main([*USER_LLM, "--max-tool-calls", "121"])


def test_the_default_configuration_is_unchanged():
    run_tau3 = pytest.importorskip("run_tau3")
    config = cuga_config.load(run_tau3.DEFAULT_CUGA_CONFIG)
    assert config.sha256 == CONFIG_SHA256
    assert hashlib.sha256(config.instruction.encode()).hexdigest() == INSTRUCTION_SHA256
    assert config.sdk == {
        "execution_mode": "function_calling",
        "enable_knowledge": False,
        "enable_skills": False,
    }
    assert config.adapter == {
        "calculator": {},
        "compare_options": {},
        "check_limit": {},
        "omit_optional_text": {},
    }
