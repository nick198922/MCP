"""Test processes volunteer as the first OOM victim, so that live services survive a memory squeeze."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from conftest import first_oom_victim


def test_first_oom_victim_writes_the_maximum_score(tmp_path: Path) -> None:
    target = tmp_path / "oom_score_adj"
    target.write_text("0", encoding="ascii")
    first_oom_victim(target)
    assert target.read_text(encoding="ascii") == "1000"


def test_first_oom_victim_is_a_no_op_without_proc(tmp_path: Path) -> None:
    first_oom_victim(tmp_path / "missing" / "oom_score_adj")  # no /proc (macOS) or no permission: no exception


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/self/oom_score_adj exists only on Linux")
def test_this_test_process_already_volunteered() -> None:
    assert Path("/proc/self/oom_score_adj").read_text(encoding="ascii").strip() == "1000"
