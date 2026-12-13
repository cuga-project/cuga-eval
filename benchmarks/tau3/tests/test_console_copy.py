"""run_tau3.console_copy: the console is copied to the log, and leaving the block never hangs."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.sanity

TAU3_DIR = Path(__file__).resolve().parents[1]


def _run(tmp_path, body: str, *, timeout: float = 60) -> tuple[int, str, str, float]:
    """(exit code, console.log, the terminal's view, seconds until the process exited).

    The terminal is a file, not a pipe: a shell waits for the process, while a pipe stays open as
    long as tee runs.
    """
    log = tmp_path / "console.log"
    terminal = tmp_path / "terminal.txt"
    script = "\n".join(
        [
            "import multiprocessing.resource_tracker, subprocess, sys",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(TAU3_DIR)!r})",
            "from run_tau3 import console_copy",
            f"with console_copy(Path({str(log)!r}), wait=1.0):",
            *[f"    {line}" for line in body.splitlines()],
            "print('after-the-block')",
        ]
    )
    command = [sys.executable, "-c", script]  # this interpreter, our own script
    start = time.monotonic()
    with terminal.open("w") as sink:
        proc = subprocess.Popen(command, stdout=sink, stderr=subprocess.STDOUT)  # noqa: S603
        code = proc.wait(timeout=timeout)
    return code, log.read_text(), terminal.read_text(), time.monotonic() - start


def test_copies_stdout_and_stderr_and_stops_at_the_block(tmp_path):
    code, log, shown, _ = _run(
        tmp_path, "print('marker-out-41c9')\nprint('marker-err-41c9', file=sys.stderr)"
    )
    assert code == 0, shown
    assert "marker-out-41c9" in log and "marker-err-41c9" in log
    assert "marker-out-41c9" in shown and "marker-err-41c9" in shown
    assert "after-the-block" in shown and "after-the-block" not in log


def test_resource_tracker_started_inside_does_not_hang(tmp_path):
    # The tracker outlives the block; started on the copy pipe it would keep tee waiting forever.
    code, log, shown, elapsed = _run(
        tmp_path, "multiprocessing.resource_tracker.ensure_running()\nprint('marker-rt-41c9')"
    )
    assert code == 0, shown
    assert "marker-rt-41c9" in log
    assert "still holds the console pipe" not in shown
    assert elapsed < 20


def test_other_long_lived_child_only_delays_by_wait(tmp_path):
    code, log, shown, elapsed = _run(tmp_path, "subprocess.Popen(['sleep', '8'])\nprint('marker-sleep-41c9')")
    assert code == 0, shown
    assert "marker-sleep-41c9" in log
    assert "still holds the console pipe" in shown
    assert elapsed < 6
