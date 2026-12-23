"""No instruction paragraph names a task or a benchmark tool (AGENTS.md: prompts hold for every task and carry no
task data)."""

import re
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.sanity

TAU3_DIR = Path(__file__).resolve().parents[1]
PARAGRAPHS = sorted((TAU3_DIR / "instructions").glob("*.md"))


@pytest.mark.parametrize("path", PARAGRAPHS, ids=lambda p: p.stem)
def test_no_instruction_names_a_task_or_a_benchmark_tool(path):
    text = path.read_text()
    assert not re.search(r"\btask_\d+", text)
    assert not re.search(r"\b[a-z]+(?:_[a-z]+)+_\d{4}\b", text)  # discoverable tools end in _<4 digits>


def test_every_paragraph_of_the_default_configuration_is_checked():
    config = tomllib.loads((TAU3_DIR / "cuga_config.toml").read_text())
    appended = {(TAU3_DIR / name).resolve() for name in config["prompt"]["append_file"]}
    assert appended and appended <= {path.resolve() for path in PARAGRAPHS}
