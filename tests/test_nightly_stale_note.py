"""Branches the loop no longer counts as waiting (last commit older than STALE_OPEN, scripts/agents_loop.sh) are named
to the coordinator, so its own work-in-progress limit does not stop the run the loop started (03.12: two PRs stuck
for 8 h, two idle runs in a row and the idle doctor)."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NIGHTLY = (ROOT / "scripts" / "nightly_agents.sh").read_text(encoding="utf-8")
LOOP = (ROOT / "scripts" / "agents_loop.sh").read_text(encoding="utf-8")


def _block(first: str, end: str) -> str:
    lines = NIGHTLY.splitlines()
    start = lines.index(first)
    stop = next(i for i in range(start + 1, len(lines)) if lines[i] == end)
    return "\n".join(lines[start : stop + 1])


def _stale(tmp_path: Path, work: str = "") -> list[str]:
    def git(*args: str, when: str = "2026-12-03T00:00:00") -> None:
        env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True, env=env)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base", when="2026-11-01T00:00:00")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    for name, when in (
        ("agent/2026-12-01-old", "2026-12-01T00:00:00"),
        ("agent/2026-12-01-fix-old", "2026-12-01T00:00:00"),
        ("agent/2026-12-01-work", "2026-12-01T00:00:00"),
        ("agent/2099-01-01-fresh", "2099-01-01T00:00:00"),
    ):
        git("checkout", "-q", "--detach", "origin/main")
        git("commit", "-q", "--allow-empty", "-m", name, when=when)
        git("update-ref", f"refs/remotes/origin/{name}", "HEAD")
    script = f"set -euo pipefail\nWORK_BR='{work}' STALE_OPEN=21600\n{_block('stale_branches() {', '}')}\nstale_branches\n"
    out = subprocess.run(["bash", "-c", script], cwd=tmp_path, check=True, capture_output=True, text=True).stdout
    return out.split()


def test_only_old_waiting_branches_are_stale(tmp_path):
    assert _stale(tmp_path) == ["agent/2026-12-01-old", "agent/2026-12-01-work"]


def test_the_continue_branch_is_not_named(tmp_path):
    assert _stale(tmp_path, work="agent/2026-12-01-work") == ["agent/2026-12-01-old"]


def test_same_threshold_as_the_loop():
    default = 'STALE_OPEN="${TRADEDESK_AGENTS_STALE_OPEN_SECONDS:-21600}"'
    assert default in LOOP and default in NIGHTLY


def test_the_note_lifts_the_limit_but_keeps_the_cards_skipped():
    note = NIGHTLY[NIGHTLY.index("STALE: $STALE_NOTE") :]
    assert "Do not count them in the work-in-progress limit" in note.split("\n")[0]
    assert "still skip the cards" in note.split("\n")[0]
