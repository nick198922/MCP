"""A work branch whose step is already in earlier runs' commits is delivered even when the last run stages nothing
(24.12: savage-archive-2bi, four runs committed the step, run 5 was refused with «нічого не проіндексовано» and the
finished work went to the owner as "stuck")."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "scripts" / "agents_deliver.sh"
WORK = "agent/2026-12-24-x"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _clone(tmp_path: Path, work_commit: bool) -> Path:
    origin, wt = tmp_path / "origin.git", tmp_path / "wt"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(wt))
    _git(wt, "config", "user.name", "t")
    _git(wt, "config", "user.email", "t@t")
    (wt / ".gitignore").write_text(".agent/\n")
    _git(wt, "add", ".gitignore")
    _git(wt, "commit", "-qm", "base")
    _git(wt, "push", "-q", "origin", "HEAD:main")
    _git(wt, "checkout", "-q", "-b", WORK)
    if work_commit:
        (wt / "note.md").write_text("step\n")
        _git(wt, "add", "note.md")
        _git(wt, "commit", "-qm", "step")
    _git(wt, "push", "-q", "-u", "origin", WORK)
    (wt / ".agent").mkdir()
    (wt / ".agent/branch").write_text(WORK + "\n")
    (wt / ".agent/commit-msg.txt").write_text("Agents: step\n")
    return wt


def _deliver(wt: Path) -> str:
    script = (
        f"REPO={ROOT}\nmake() {{ :; }}\nsource {DELIVER}\n"
        f"deliver summary.md '^agent/' {WORK} || true\n"
        'echo "DELIVERED=$DELIVERED NOTE=$NOTE"\n'
    )
    return subprocess.run(["bash", "-c", script], cwd=wt, check=True, capture_output=True, text=True).stdout


def test_committed_work_branch_is_delivered_without_new_commit(tmp_path):
    wt = _clone(tmp_path, work_commit=True)
    before = _git(wt, "rev-parse", "HEAD")
    out = _deliver(wt)
    assert f"DELIVERED={WORK} NOTE=" in out
    assert _git(wt, "rev-parse", f"origin/{WORK}") == before


def test_empty_work_branch_with_nothing_staged_is_still_refused(tmp_path):
    out = _deliver(_clone(tmp_path, work_commit=False))
    assert "DELIVERED= NOTE=нічого не проіндексовано" in out
