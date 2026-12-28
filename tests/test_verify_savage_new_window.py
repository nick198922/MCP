"""Item 12 of IDEA-20261219-savage-system: the single-run guard of scripts/verify_savage_new_window.py (critic B 28.12,
blocker 3), on a throwaway git repository; no network, no R."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_savage_new_window as vw  # noqa: E402

CARD_TEXT = "# card\n- [ ] 12. item\n  - **Попередня реєстрація п. 12 (test).** rule A\n    - detail\n- [ ] 13. next\n"
RUNNER_TEXT = 'x = 1\nREG: dict = {"registration_commit": None}\n'


def git(root: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args]
    return subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def commit(root: Path, msg: str) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str, Path]:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    for p in vw.REGISTERED:
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_text(f"# {p}\n")
    (root / vw.RUNNER).parent.mkdir(parents=True, exist_ok=True)
    (root / vw.RUNNER).write_text(RUNNER_TEXT)
    (root / vw.CARD).parent.mkdir(parents=True, exist_ok=True)
    (root / vw.CARD).write_text(CARD_TEXT)
    reg = commit(root, "registration")
    (root / vw.RUNNER).write_text(RUNNER_TEXT.replace("None", f'"{reg[:8]}"'))
    commit(root, "REG")
    cache = tmp_path / "cache"
    cache.mkdir()
    return root, reg, cache


def test_clean_state_may_run(repo) -> None:
    root, reg, cache = repo
    assert vw.refusals("a", cache, reg, root) == []


def test_refuses_empty_reg(repo) -> None:
    root, _, cache = repo
    assert "empty" in vw.refusals("a", cache, "", root)[0]


def test_refuses_a_commit_that_is_not_an_ancestor(repo) -> None:
    root, _, cache = repo
    git(root, "checkout", "-q", "-b", "side")
    (root / "other.txt").write_text("x\n")
    side = commit(root, "side")
    git(root, "checkout", "-q", "main")
    assert any("not an ancestor" in x for x in vw.refusals("a", cache, side, root))
    assert any("not an ancestor" in x for x in vw.refusals("a", cache, "deadbeef", root))


def test_refuses_changed_registered_code(repo) -> None:
    root, reg, cache = repo
    (root / vw.REGISTERED[1]).write_text("# changed\n")
    commit(root, "edit")
    assert any("registered code changed" in x for x in vw.refusals("a", cache, reg, root))


def test_refuses_a_runner_change_beyond_the_reg_line(repo) -> None:
    root, reg, cache = repo
    (root / vw.RUNNER).write_text((root / vw.RUNNER).read_text().replace("x = 1", "x = 2"))
    commit(root, "edit runner")
    assert any("beyond its REG line" in x for x in vw.refusals("a", cache, reg, root))


def test_card_edits_outside_the_block_pass_inside_refuse(repo) -> None:
    root, reg, cache = repo
    (root / vw.CARD).write_text(CARD_TEXT + "- [ ] 14. later\n")
    commit(root, "card elsewhere")
    assert vw.refusals("a", cache, reg, root) == []
    (root / vw.CARD).write_text(CARD_TEXT.replace("rule A", "rule B"))
    commit(root, "card block")
    assert any("registration block" in x for x in vw.refusals("a", cache, reg, root))


def test_refuses_a_dirty_tree(repo) -> None:
    root, reg, cache = repo
    (root / "untracked.txt").write_text("x\n")
    assert vw.refusals("a", cache, reg, root) == ["the working tree is dirty"]


def test_refuses_a_second_run_and_never_overwrites(repo) -> None:
    root, reg, cache = repo
    p = cache / "run_pos24_a_2026-12-29.json"
    vw.write_once(p, {"verdict": []})
    assert any("already ran" in x for x in vw.refusals("a", cache, reg, root))
    with pytest.raises(FileExistsError):
        vw.write_once(p, {"verdict": ["other"]})
    assert json.loads(p.read_text()) == {"verdict": []}


def test_set_c_needs_set_a_without_a_kill(repo) -> None:
    root, reg, cache = repo
    assert any("after the run of set (a)" in x for x in vw.refusals("c", cache, reg, root))
    vw.write_once(cache / "run_pos24_a_2026-12-29.json", {"verdict": ["primary", "-> ✗ kill: upper bound < +0.10R"]})
    assert any("killed on set (a)" in x for x in vw.refusals("c", cache, reg, root))


def test_set_c_may_run_after_a_descriptive_a(repo) -> None:
    root, reg, cache = repo
    vw.write_once(cache / "run_pos24_a_2026-12-29.json", {"verdict": ["primary", "-> ◯ descriptive"]})
    assert vw.refusals("c", cache, reg, root) == []


def synthetic(delta: float, n_days: int = 60) -> tuple[list[dict], list]:
    """Fake events (not window data): zone events net +delta above out-of-zone ones, both sides, both day signs."""
    from datetime import date, timedelta

    rng = np.random.default_rng(5)
    days = [date(2030, 1, 1) + timedelta(days=i) for i in range(n_days)]
    evs = []
    for d in days:
        for j in range(6):
            z = j % 3 != 0
            gross = float(rng.normal(-0.1 + (delta if z else 0.0), 0.3))
            o = {"gross": gross, "costs": {f.name: 0.1 for f in vw.FEES}, "kinds": []}
            row = {"day": str(d), "side": 1 if j % 2 else -1, "zone": z, "day_sign": 1 if j < 3 else -1, "dist": 0.0043}
            evs.append(row | {vw.MGMT.name: o, vw.MGMT_SECONDARY.name: o})
    return evs, days


def test_analyse_and_verdict_on_synthetic_events() -> None:
    w = vw.Window("c", None, None, frozenset(), frozenset(), lambda d: d[:7])
    evs, days = synthetic(0.3)
    res = vw.analyse(w, evs, days, {"h1": [str(days[0])], "s": []})
    prim = res[f"{vw.MGMT.name}/bybit_taker"]
    assert prim["diff"]["point"] == pytest.approx(0.3, abs=0.06)
    assert prim["diff_without_nyse_dump_days"]["n"][0] == prim["diff"]["n"][0] - 4
    assert {k for k in prim if k.startswith("diff_period_")} == {"diff_period_2030-01", "diff_period_2030-02", "diff_period_2030-03"}
    lines = vw.verdict(w, res)
    assert "✓ difference" in lines[1] and "descriptive only" in lines[2]
    wa = vw.Window("a", None, None, frozenset(), frozenset(), lambda d: d[:7])
    assert "outside the Holm family" in vw.verdict(wa, res)[1]
    evs, days = synthetic(-0.3)
    assert "✗ kill" in vw.verdict(w, vw.analyse(w, evs, days, {"h1": [], "s": []}))[1]


def test_reg_block_and_strip_reg() -> None:
    assert vw.reg_block(CARD_TEXT).splitlines() == ["  - **Попередня реєстрація п. 12 (test).** rule A", "    - detail"]
    assert vw.reg_block("no block") == ""
    assert vw.strip_reg(RUNNER_TEXT) == "x = 1"
