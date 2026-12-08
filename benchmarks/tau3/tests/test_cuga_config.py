"""cuga_config: a configuration file becomes CugaAgent arguments, an instruction and adapter features; anything
else is refused."""

import hashlib

import pytest
from cuga_tau3 import cuga_config

pytestmark = pytest.mark.sanity


def test_an_empty_file_is_cuga_with_the_worker_defaults(tmp_path):
    path = tmp_path / "plain.toml"
    path.write_text("")
    config = cuga_config.load(path)
    assert (config.sdk, config.instruction, config.adapter) == ({}, None, {})
    assert config.provenance() == {"cuga_config": "plain.toml", "cuga_config_sha256": config.sha256[:12]}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('name = "x"\n', "unknown top-level keys"),
        ("[model]\ntemperature = 0.0\n", "unknown top-level keys"),
        ("[settings.evolve]\nenabled = true\n", "unknown top-level keys"),
        ('[sdk]\nexecution_mod = "function_calling"\n', "unknown keys"),
        ('[prompt]\ninstruction = "x"\n', "unknown keys"),
        ("[adapter.compress]\n", "unknown keys"),  # not a feature of this adapter
        ("[adapter.calculator]\nprecision = 3\n", "unknown keys"),  # no feature takes options
        ("sdk = 1\n", "must be a table"),
    ],
)
def test_unknown_tables_and_keys_are_refused(tmp_path, text, message):
    path = tmp_path / "c.toml"
    path.write_text(text)
    with pytest.raises(cuga_config.CugaConfigError, match=message):
        cuga_config.load(path)


def test_sdk_and_adapter_features_are_read(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        '[sdk]\nexecution_mode = "function_calling"\n[adapter.calculator]\n[adapter.check_limit]\n'
    )
    config = cuga_config.load(path)
    assert config.sdk == {"execution_mode": "function_calling"}
    assert config.adapter == {"calculator": {}, "check_limit": {}}


def test_a_key_in_the_model_variable_is_refused_without_showing_it(tmp_path):
    import run_tau3

    env_file = tmp_path / ".env"
    env_file.write_text(
        "LITELLM_PROXY_API_BASE_9=https://proxy.invalid\nLITELLM_PROXY_API_KEY_9=k\n"
        "LITELLM_PROXY_MODEL_9=sk-marker-6b1f0000\n"
    )
    with pytest.raises(SystemExit) as raised:
        run_tau3.slot_credentials(env_file, "9")
    assert "looks like an API key" in str(raised.value) and "sk-marker-6b1f0000" not in str(raised.value)


def test_append_adds_a_paragraph_after_the_default_instruction(tmp_path):
    from cuga_tau3.worker import AGENT_INSTRUCTION

    (tmp_path / "extra.md").write_text("paragraph-marker-3e7d\n")
    path = tmp_path / "c.toml"
    path.write_text('[prompt]\nappend_file = "extra.md"\n')
    assert cuga_config.load(path).instruction == f"{AGENT_INSTRUCTION.rstrip()}\nparagraph-marker-3e7d"


def test_append_file_list_adds_each_paragraph_in_order(tmp_path):
    from cuga_tau3.worker import AGENT_INSTRUCTION

    (tmp_path / "base.md").write_text("base-marker-51c2\n")
    (tmp_path / "own.md").write_text("\nown-marker-9a04\n")
    path = tmp_path / "c.toml"
    path.write_text('[prompt]\nappend_file = ["base.md", "own.md"]\n')
    config = cuga_config.load(path)
    assert config.instruction == f"{AGENT_INSTRUCTION.rstrip()}\nbase-marker-51c2\nown-marker-9a04"
    # the hash covers every file the configuration appends
    (tmp_path / "own.md").write_text("own-marker-9a05\n")
    assert cuga_config.load(path).sha256 != config.sha256


def test_the_hash_is_the_toml_then_each_appended_file(tmp_path):
    (tmp_path / "extra.md").write_text("paragraph-marker-77b1\n")
    path = tmp_path / "c.toml"
    path.write_text('[prompt]\nappend_file = "extra.md"\n')
    expected = hashlib.sha256(path.read_bytes())
    expected.update((tmp_path / "extra.md").read_bytes())
    assert cuga_config.load(path).sha256 == expected.hexdigest()


@pytest.mark.parametrize("value", ["[]", "[1]", "3"])
def test_append_file_must_name_files(tmp_path, value):
    path = tmp_path / "c.toml"
    path.write_text(f"[prompt]\nappend_file = {value}\n")
    with pytest.raises(cuga_config.CugaConfigError, match="append_file is a file name"):
        cuga_config.load(path)


def test_append_file_rejects_an_empty_file(tmp_path):
    (tmp_path / "base.md").write_text("base-marker-0d3e\n")
    (tmp_path / "blank.md").write_text("\n  \n")
    path = tmp_path / "c.toml"
    path.write_text('[prompt]\nappend_file = ["base.md", "blank.md"]\n')
    with pytest.raises(cuga_config.CugaConfigError, match="blank.md is empty"):
        cuga_config.load(path)


@pytest.mark.parametrize("name", ["../outside.md", "{outside}", "inside/../../outside.md"])
def test_append_file_stays_inside_the_configurations_directory(tmp_path, name):
    home = tmp_path / "config"
    (home / "inside").mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("outside-marker-6a2f\n")
    path = home / "c.toml"
    path.write_text(f'[prompt]\nappend_file = "{name.format(outside=outside)}"\n')
    with pytest.raises(
        cuga_config.CugaConfigError, match="relative path inside the configuration's directory"
    ):
        cuga_config.load(path)


def test_append_file_in_a_subdirectory_is_read_and_recorded(tmp_path):
    (tmp_path / "instructions").mkdir()
    (tmp_path / "instructions" / "one.md").write_text("one-marker-91c4\n")
    path = tmp_path / "c.toml"
    path.write_text('[prompt]\nappend_file = ["instructions/one.md"]\n')
    config = cuga_config.load(path)
    assert config.instruction.endswith("one-marker-91c4")
    assert config.prompt_files == ("instructions/one.md",)
