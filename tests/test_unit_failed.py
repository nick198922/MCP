"""The failure alert is a few readable lines with the error itself, not a traceback (owner 2026-12-06)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "unit_failed.sh"
UNIT = "tradedesk-trader-review.service"
SYSTEMD = f"""{UNIT}: Main process exited, code=exited, status=1/FAILURE
{UNIT}: Failed with result 'exit-code'.
Failed to start {UNIT} - tradedesk: review.
{UNIT}: Triggering OnFailure= dependencies.
{UNIT}: Consumed 17.260s CPU time.
"""
TRACEBACK = """Starting x...
Traceback (most recent call last):
  File "/usr/lib/python3.12/subprocess.py", line 1955, in _execute_child
    raise child_exception_type(errno_num, err_msg, err_filename)
FileNotFoundError: [Errno 2] No such file or directory: 'uv'
"""

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")


def _alert(tmp_path: Path, journal: str) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (tmp_path / "journal").write_text(journal, encoding="utf-8")
    for name, body in (("journalctl", f"cat '{tmp_path}/journal'"), ("systemctl", "echo 'tradedesk: review of <held> PRs'")):
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TRADEDESK_AGENTS_LOG_DIR": str(tmp_path / "log"),
        "TRADEDESK_AGENTS_NO_NOTIFY": "1",
    }
    return subprocess.run(["bash", str(SCRIPT), UNIT], env=env, capture_output=True, text=True, check=True, timeout=30).stdout


def test_the_alert_names_the_error_and_drops_the_traceback(tmp_path):
    out = _alert(tmp_path, TRACEBACK + SYSTEMD)
    assert "<code>FileNotFoundError: [Errno 2] No such file or directory: 'uv'</code>" in out
    assert "Що це: review of &lt;held&gt; PRs" in out
    assert "Traceback" not in out and "Consumed" not in out and "<pre>" not in out
    assert len(out.strip().splitlines()) == 4
    assert UNIT in (tmp_path / "log" / "unit-failures" / "queue.tsv").read_text()
    assert "alert sent less than" in _alert(tmp_path, TRACEBACK + SYSTEMD)  # quiet for 6 h


def test_without_an_error_line_the_units_last_words_or_systemds_result(tmp_path):
    (tmp_path / "a").mkdir()
    assert "<code>no GITHUB_TOKEN in x</code>" in _alert(tmp_path / "a", "no GITHUB_TOKEN in x\n" + SYSTEMD)
    (tmp_path / "b").mkdir()
    assert "Failed with result 'exit-code'" in _alert(tmp_path / "b", SYSTEMD)
    (tmp_path / "c").mkdir()
    assert "журнал порожній" in _alert(tmp_path / "c", "")
