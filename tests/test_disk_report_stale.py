"""scripts/disk_report.py --stale-cache and scripts/server/35-prune-agents-cache.sh (item 638 of
docs/ideas/IDEA-20261102-standing-improvements.md): old cache directories of closed studies, and the owner's prune step."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("disk_report", ROOT / "scripts" / "disk_report.py")
dr = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("disk_report", dr)  # dataclasses look the module up by name
_spec.loader.exec_module(dr)
PRUNE = ROOT / "scripts" / "server" / "35-prune-agents-cache.sh"

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
DAY = 86400.0


def _write(p: Path, text: str = "x" * 5000) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _age(path: Path, days: float, now: float | None = None) -> None:
    """Set the mtime of a tree (files first, the directory last) to ``days`` before ``now``."""
    t = (now if now is not None else NOW.timestamp()) - days * DAY
    for dirpath, _, files in os.walk(path, topdown=False):
        for f in files:
            os.utime(os.path.join(dirpath, f), (t, t))
        os.utime(dirpath, (t, t))


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    s = repo / "scripts"
    _write(s / "verify_closed.py", 'CACHE = Path.home() / ".cache/tradedesk-agents/closed_study"\n')
    _write(s / "verify_open.py", 'ap.add_argument("--cache-dir", default="~/.cache/tradedesk-agents/open_study")\n')
    _write(s / "savage_rules_rollup.py", 'DEFAULT_STREAMS = Path.home() / ".cache/tradedesk-agents/savage/streams"\n')
    # the shared aggTrades / kline cache: its own study is closed, a later open study imports its fetcher
    _write(
        s / "verify_liquidation_flush.py",
        '"""uv run python scripts/verify_liquidation_flush.py --cache-dir ~/.cache/tradedesk-agents/liquidation_flush"""\n'
        "from tradedesk.analytics.liquidation_flush import holm\n",
    )
    _write(s / "verify_later.py", "import os\n\ndef f():\n    import verify_liquidation_flush as vlf  # noqa: PLC0415\n")
    # names that contain "liquidation_flush" but are not that directory
    _write(
        s / "research" / "verify_oi.py",
        'OI = Path("~/.cache/tradedesk-agents/oi_liquidation_flush")\nX = "src/tradedesk/analytics/liquidation_flush.py"\n',
    )
    _write(s / "timer_job.py", 'OUT = CACHE / "timer_dir"\n')
    _write(s / "no_card_tool.py", 'OUT = CACHE / "toolbox"\n')
    ideas = repo / "docs" / "ideas"
    _write(
        ideas / "IDEA-20261001-closed.md", "# C\n\nСтатус: rejected — no edge\n\n`scripts/verify_closed.py`, verify_liquidation_flush.py\n"
    )
    _write(ideas / "IDEA-20261002-open.md", "# O\n\nСтатус: testing (stage 2)\n\nscripts/verify_open.py\n")
    _write(ideas / "IDEA-20261219-savage-system.md", "# S\n\nСтатус: accepted (owner)\n\n`scripts/savage_rules_rollup.py`\n")
    _write(ideas / "IDEA-20261003-later.md", "# L\n\n**Статус:** forward\n\nscripts/verify_later.py\n")
    _write(ideas / "IDEA-20261004-oi.md", "# OI\n\nСтатус: inconclusive — gates\n\nverify_oi.py\n")
    _write(ideas / "IDEA-20261005-timer.md", "# T\n\nСтатус: built\n\ntimer_job.py\n")
    _write(ideas / "README.md", "Статус: accepted\n\nverify_closed.py\n")  # not a card
    _write(repo / "deploy" / "user-units" / "tradedesk-x.service", "[Service]\nExecStart=uv run python scripts/timer_job.py\n")
    return repo


def _cache(tmp_path: Path) -> Path:
    cache = tmp_path / "cache"
    for name in ("closed_study", "open_study", "savage", "liquidation_flush", "oi_liquidation_flush", "timer_dir", "toolbox", "orphan"):
        _write(cache / name / "sub" / "data.bin")
        _age(cache / name, 30)
    _write(cache / "fresh_closed" / "a.bin")
    _write(tmp_path / "repo" / "scripts" / "verify_fresh.py", 'X = "fresh_closed"\n')
    _write(tmp_path / "repo" / "docs" / "ideas" / "IDEA-20261006-fresh.md", "Статус: rejected\n\nverify_fresh.py\n")
    _age(cache / "fresh_closed", 30)
    os.utime(cache / "fresh_closed" / "a.bin", (NOW.timestamp() - 3 * DAY,) * 2)  # one new file inside an old directory
    _write(cache / "loose.txt")  # a top-level file: not a directory, not listed
    (cache / "link_out").symlink_to(tmp_path / "repo")  # a top-level symlink: not listed
    return cache


def _by_name(r: dict) -> dict[str, dict]:
    return {d["name"]: d for d in r["dirs"]}


def test_classification_of_a_tmp_cache(tmp_path):
    repo = _repo(tmp_path)
    cache = _cache(tmp_path)
    r = dr.stale_cache_report(cache, repo, now=NOW)
    assert r["error"] is None
    d = _by_name(r)
    assert set(d) == {
        "closed_study",
        "open_study",
        "savage",
        "liquidation_flush",
        "oi_liquidation_flush",
        "timer_dir",
        "toolbox",
        "orphan",
        "fresh_closed",
    }

    closed = d["closed_study"]  # closed card, 30 days old
    assert closed["candidate"] and closed["scripts"] == ["scripts/verify_closed.py"]
    assert closed["cards"] == [{"card": "IDEA-20261001-closed.md", "status": "rejected", "final": True}]
    assert 29.9 < closed["age_days"] < 30.1 and closed["newest"].startswith("2026-11-29")

    op = d["open_study"]
    assert not op["candidate"] and "IDEA-20261002-open.md (testing)" in op["reason"]

    sav = d["savage"]
    assert not sav["candidate"] and "IDEA-20261219-savage-system.md (accepted)" in sav["reason"]

    lf = d["liquidation_flush"]  # its own card is closed, but an open study imports its fetcher
    assert lf["scripts"] == ["scripts/verify_later.py", "scripts/verify_liquidation_flush.py"]
    assert not lf["candidate"] and "IDEA-20261003-later.md (forward)" in lf["reason"]
    assert "IDEA-20261001-closed.md (rejected)" not in lf["reason"]

    oi = d["oi_liquidation_flush"]  # the substring and the analytics module do not make it a liquidation_flush reader
    assert oi["scripts"] == ["scripts/research/verify_oi.py"] and oi["candidate"]

    tm = d["timer_dir"]  # a closed card, but a deploy/ unit runs its script
    assert not tm["candidate"] and tm["timers"] == ["deploy/user-units/tradedesk-x.service"]
    assert tm["reason"].startswith("читає таймер")

    assert d["toolbox"]["candidate"] and d["toolbox"]["reason"] == "скрипти без карток: scripts/no_card_tool.py"
    assert d["orphan"]["candidate"] and d["orphan"]["reason"] == "споживачів у scripts/ нема"

    fresh = d["fresh_closed"]  # the newest file inside decides, not the directory's own mtime
    assert not fresh["candidate"] and fresh["reason"].startswith("свіжа: змінювали 3 дн.")

    cands = {n for n, x in d.items() if x["candidate"]}
    assert cands == {"closed_study", "oi_liquidation_flush", "toolbox", "orphan"}
    assert r["candidates"] == 4 and r["candidates_bytes"] == sum(d[n]["bytes"] for n in cands) > 4 * 5000

    text = dr.render_stale(r)
    assert "Кандидати (4):" in text and "Не кандидати (5):" in text and "Разом кандидатів: 4 тек" in text
    assert text.index("closed_study/") < text.index("Не кандидати") < text.index("open_study/")


def test_readers_outside_scripts_py_keep_a_dir(tmp_path):
    """Review point 2: a directory named in src/**/*.py, scripts/**/*.sh or the agents' .claude/ files is not a candidate,
    whatever its age and cards; tests/ and other docs do not count."""
    repo = _repo(tmp_path)
    _write(repo / "src" / "tradedesk" / "providers" / "agg.py", 'CACHE = Path.home() / ".cache/tradedesk-agents/aggtrades"\n')
    _write(repo / "scripts" / "yt_stream.sh", 'OUT="$HOME/.cache/tradedesk-agents/streams_sh/$1"\n')
    _write(repo / ".claude" / "nightly.md", "scratch: `~/.cache/tradedesk-agents/tmp/`\n")
    _write(repo / ".claude" / "agents" / "quant.md", "cache in ~/.cache/tradedesk-agents/quant_scratch/\n")
    _write(repo / "tests" / "test_x.py", 'P = "~/.cache/tradedesk-agents/orphan/"\n')
    _write(repo / "docs" / "notes.md", "~/.cache/tradedesk-agents/closed_study/\n")
    cache = _cache(tmp_path)
    for name in ("aggtrades", "streams_sh", "tmp", "quant_scratch"):
        _write(cache / name / "a.bin")
        _age(cache / name, 30)
    d = _by_name(dr.stale_cache_report(cache, repo, now=NOW))
    expect = {
        "aggtrades": "src/tradedesk/providers/agg.py",
        "streams_sh": "scripts/yt_stream.sh",
        "tmp": ".claude/nightly.md",
        "quant_scratch": ".claude/agents/quant.md",
    }
    for name, f in expect.items():
        assert not d[name]["candidate"] and d[name]["code"] == [f], (name, d[name])
        assert d[name]["reason"] == f"згадує код поза scripts/*.py: {f}"
    assert d["orphan"]["candidate"] and d["closed_study"]["candidate"]  # tests/ and docs/ are not readers
    assert d["closed_study"]["code"] == []


def test_days_threshold(tmp_path):
    r = dr.stale_cache_report(_cache(tmp_path), _repo(tmp_path), now=NOW, days=31)
    assert r["candidates"] == 0


def test_unreadable_dir_is_na_not_a_crash(tmp_path):
    repo = _repo(tmp_path)
    cache = tmp_path / "cache"
    _write(cache / "locked" / "x.bin")
    _write(cache / "partly" / "ok.bin")
    _write(cache / "partly" / "secret" / "y.bin")
    _age(cache, 30)
    (cache / "locked").chmod(0)
    (cache / "partly" / "secret").chmod(0)
    try:
        if os.access(cache / "locked", os.R_OK):
            pytest.skip("running as root")
        d = _by_name(dr.stale_cache_report(cache, repo, now=NOW))
        assert d["locked"]["bytes"] is None and not d["locked"]["candidate"]
        assert d["locked"]["reason"] == "n/a: немає доступу"
        assert not d["partly"]["candidate"] and d["partly"]["reason"].startswith("недоступних тек усередині: 1")
        assert "n/a (немає доступу)" in dr.render_stale(dr.stale_cache_report(cache, repo, now=NOW))
    finally:
        (cache / "locked").chmod(0o700)
        (cache / "partly" / "secret").chmod(0o700)


def test_missing_cache_and_repo_never_raise(tmp_path):
    r = dr.stale_cache_report(tmp_path / "nope", tmp_path / "no-repo", now=NOW)
    assert r["error"] == "немає" and r["dirs"] == [] and r["candidates_bytes"] == 0
    assert "Кеш: n/a (немає)" in dr.render_stale(r)


def test_status_parsing_variants(tmp_path):
    ideas = tmp_path / "docs" / "ideas"
    _write(ideas / "IDEA-1-a.md", "# A\n\nСтатус: rejected (08.12) ... Прийнято: accepted\n")
    _write(ideas / "IDEA-2-b.md", "# B\n\n**Статус:** Confirmed\n")
    _write(ideas / "IDEA-3-c.md", "# C\n\nno status line\n\nСтатус картки: built\n")
    st = dr.load_repo(tmp_path).card_status
    assert st == {"IDEA-1-a.md": "rejected", "IDEA-2-b.md": "confirmed", "IDEA-3-c.md": "?"}


def test_main_stale_cache_out_lists_candidates(tmp_path, capsys):
    repo = _repo(tmp_path)
    cache = tmp_path / "cache"
    now = time.time()
    for name in ("closed_study", "open_study", "orphan"):
        _write(cache / name / "a.bin")
        _age(cache / name, 20, now)
    _write(cache / "new_orphan" / "a.bin")  # written now
    out = tmp_path / "out" / "list.txt"
    assert dr.main(["--stale-cache", "--cache-dir", str(cache), "--repo", str(repo), "--out", str(out)]) == 0
    assert "Разом кандидатів: 2 тек" in capsys.readouterr().out
    real = os.path.realpath(cache)
    assert out.read_text(encoding="utf-8").splitlines() == [f"{real}/closed_study", f"{real}/orphan"]

    assert dr.main(["--stale-cache", "--cache-dir", str(cache), "--repo", str(repo), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["candidates"] == 2 and {d["name"] for d in data["dirs"]} == {"closed_study", "open_study", "orphan", "new_orphan"}

    blocker = _write(tmp_path / "file")
    assert dr.main(["--stale-cache", "--cache-dir", str(cache), "--repo", str(repo), "--out", str(blocker / "x")]) == 1


# ---- scripts/server/35-prune-agents-cache.sh (root substituted through the test-only variable) ----

needs_bash = pytest.mark.skipif(shutil.which("bash") is None or os.geteuid() == 0, reason="needs bash and a non-root user")


def _prune(tmp_path: Path, lines: list[str], answer: str = "y\n", root: Path | None = None) -> subprocess.CompletedProcess:
    lst = tmp_path / "list.txt"
    lst.write_text("".join(f"{x}\n" for x in lines), encoding="utf-8")
    env = {**os.environ, "PRUNE_CACHE_ROOT_FOR_TESTS": str(root or tmp_path.resolve() / "root")}
    return subprocess.run(["bash", str(PRUNE), str(lst)], input=answer, env=env, capture_output=True, text=True, timeout=60)


def _root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "root"  # the script wants realpath(root) == root
    _write(root / "old_a" / "x.bin", "a" * 20000)
    _write(root / "old_b" / "deep" / "y.bin", "b" * 20000)
    _write(root / "keep" / "z.bin")
    return root


@needs_bash
def test_prune_deletes_listed_dirs_after_y(tmp_path):
    root = _root(tmp_path)
    res = _prune(tmp_path, ["# a comment", f"{root}/old_a", f"{root}/old_b/", "", f"{root}/old_a"])
    assert res.returncode == 0, res.stderr
    assert "to delete (2):" in res.stdout and "total:" in res.stdout and "freed:" in res.stdout
    assert not (root / "old_a").exists() and not (root / "old_b").exists()
    assert (root / "keep" / "z.bin").exists()


@needs_bash
def test_prune_without_y_deletes_nothing(tmp_path):
    root = _root(tmp_path)
    for answer in ("n\n", "", "yes\n"):
        res = _prune(tmp_path, [f"{root}/old_a"], answer=answer)
        assert res.returncode == 0 and "nothing deleted" in res.stdout
    assert (root / "old_a" / "x.bin").exists()


@needs_bash
def test_prune_refuses_paths_outside_the_root(tmp_path):
    root = _root(tmp_path)
    outside = _write(tmp_path / "elsewhere" / "v.bin").parent
    nested = root / "old_b" / "deep"
    for bad in (str(outside), str(root), f"{root}/old_a/..", str(nested), "old_a", f"{root}/missing", f"{root}/old_a/x.bin"):
        res = _prune(tmp_path, [f"{root}/old_a", bad])
        assert res.returncode == 3, (bad, res.stdout, res.stderr)
        assert "refused (" in res.stderr and "nothing deleted" in res.stderr
    assert (outside / "v.bin").exists() and (root / "old_a" / "x.bin").exists() and (nested / "y.bin").exists()


@needs_bash
def test_prune_refuses_symlinks(tmp_path):
    root = _root(tmp_path)
    victim = _write(tmp_path / "victim" / "precious.bin").parent
    (root / "escape").symlink_to(victim)
    (root / "alias").symlink_to(root / "keep")  # a symlink to another cache directory: still refused
    for bad in (f"{root}/escape", f"{root}/escape/", f"{root}/alias"):
        res = _prune(tmp_path, [bad])
        assert res.returncode == 3 and "refused (a symlink)" in res.stderr, (bad, res.stderr)
    assert (victim / "precious.bin").exists() and (root / "keep" / "z.bin").exists()


@needs_bash
def test_prune_refuses_a_symlinked_root(tmp_path):
    """Review blocker 1: the root must be its own realpath. The same check runs in the non-test (sudo) mode, where ROOT is
    the literal /home/tradedesk/.cache/tradedesk-agents; here the test variable only supplies the path."""
    root = _root(tmp_path)
    base = tmp_path.resolve()
    victim = _write(base / "victim" / "keep_me" / "precious.bin").parent.parent
    link_root = base / "root_link"  # the root itself a symlink (to another directory: every child would be "direct")
    link_root.symlink_to(victim)
    link_parent = base / "parent_link"  # a symlink above the root: realpath differs from the literal
    link_parent.symlink_to(base)
    cases = [
        (link_root, f"{link_root}/keep_me", "is not absolute or is a symlink"),
        (link_parent / "root", f"{link_parent}/root/old_a", "resolves to"),
        (Path("root"), "root/old_a", "is not absolute"),
    ]
    for bad_root, line, reason in cases:
        res = _prune(tmp_path, [line], root=bad_root)
        assert res.returncode == 2 and "bad cache root" in res.stderr and reason in res.stderr, (bad_root, res.stderr)
        assert "to delete" not in res.stdout
    assert (victim / "keep_me" / "precious.bin").exists() and (root / "old_a" / "x.bin").exists()


@needs_bash
def test_prune_refuses_a_root_owned_by_someone_else(tmp_path):
    """The root's owner must be one of OWNERS (tradedesk or tdagent under sudo, the caller in the test mode)."""
    usr = Path("/usr")
    if usr.is_symlink() or os.path.realpath(usr) != "/usr" or usr.stat().st_uid == os.geteuid():
        pytest.skip("needs a real /usr owned by another user")
    res = _prune(tmp_path, ["/usr/nonexistent-dir"], root=usr)
    assert res.returncode == 2 and "bad cache root: owned by" in res.stderr, res.stderr
    assert 'OWNERS="tradedesk tdagent"' in PRUNE.read_text(encoding="utf-8")


@needs_bash
def test_prune_requires_sudo_without_the_test_root(tmp_path):
    lst = _write(tmp_path / "list.txt", "/nowhere\n")
    env = {k: v for k, v in os.environ.items() if k != "PRUNE_CACHE_ROOT_FOR_TESTS"}
    res = subprocess.run(["bash", str(PRUNE), str(lst)], env=env, capture_output=True, text=True, timeout=60)
    assert res.returncode == 1 and "run with sudo" in res.stderr


def test_prune_script_is_not_allowed_to_agents():
    """The agents' tool lists (ALLOWED in scripts/*.sh and *.py, .claude/settings*.json) never name the prune step."""
    files = [*(ROOT / "scripts").glob("*.sh"), *(ROOT / "scripts").glob("*.py"), *(ROOT / ".claude").glob("settings*.json")]
    texts = {p: p.read_text(encoding="utf-8", errors="replace") for p in files}
    lists = [p for p, t in texts.items() if "ALLOWED" in t or p.suffix == ".json"]
    assert any(p.name == "nightly_agents.sh" for p in lists)
    for p in lists:
        assert "prune-agents-cache" not in texts[p], p
