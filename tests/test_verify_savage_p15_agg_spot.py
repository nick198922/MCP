"""Runner guards of Savage item 15: the run stage needs --out and refuses uncommitted guarded paths."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_savage_p15_agg_spot as p15  # noqa: E402


def test_run_needs_out(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="--out"):
        p15.stage_run(tmp_path, None, allow_dirty=True)


def test_guard_refuses_dirty(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_git(*args: str) -> str:
        return "abc123\n" if args[0] == "rev-parse" else " M scripts/verify_savage_p15_agg_spot.py\n"

    monkeypatch.setattr(p15, "_git", fake_git)
    with pytest.raises(SystemExit, match="uncommitted"):
        p15.guard(False)
    assert "allow_dirty True" in p15.guard(True)


def test_guard_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(p15, "_git", lambda *a: "abc123\n" if a[0] == "rev-parse" else "")
    assert p15.guard(False).startswith("commit abc123")


def test_run_refuses_existing_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(p15, "_git", lambda *a: "abc123\n" if a[0] == "rev-parse" else "")
    out = tmp_path / "run.txt"
    out.write_text("old result")
    with pytest.raises(FileExistsError):
        p15.stage_run(tmp_path, out, allow_dirty=False)
    assert out.read_text() == "old result"
