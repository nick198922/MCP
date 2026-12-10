"""Item 602 (standing improvements): the JSON writers that do not write like ``common_helpers.write_json`` (JSON with
spaces, no ``mkdir``, ``ensure_ascii=False``, ``.part`` suffix, inline loops, status files) renamed through one shared
``<file>.tmp``: two processes or threads writing the same file collided (the second rename found the temp file gone).
They now go through ``common_helpers.replace_text`` (temp ``<stem>.<PID>.<counter><suffix>``, removed on error), and
the bytes they leave are the same as before."""

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import common_helpers as cmn  # noqa: E402

OBJ = {"k": [1, 2.5, None, 1e-7], "s": "é ü — 中", "n": {"z": True, "e": []}}


@pytest.fixture
def renames(monkeypatch):
    """(temp name, target name) of every Path.replace, with the PID pinned to 4242."""
    seen = []
    real = Path.replace

    def spy(self, target):
        seen.append((self.name, Path(target).name))
        return real(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    monkeypatch.setattr(cmn.os, "getpid", lambda: 4242)
    return seen


def _unique(seen, target: str, suffix: str = ".tmp") -> None:
    stem = target.rsplit(".", 1)[0]
    assert [t for _, t in seen] == [target] * len(seen) and len(seen) >= 2
    names = [n for n, _ in seen]
    assert all(n.startswith(f"{stem}.4242.") and n.endswith(suffix) for n in names), names
    assert len(set(names)) == len(names)  # was one shared '<stem>.tmp' / '<name>.part' for every writer


def test_unique_tmp_name():
    a, b = cmn.unique_tmp(Path("/d/x.json")), cmn.unique_tmp(Path("/d/x.json"), ".part")
    assert a.parent == b.parent == Path("/d") and a.name.endswith(".tmp") and b.name.endswith(".part")
    pid, na = a.name.split(".")[1:3]
    assert pid == str(cmn.os.getpid()) and b.name.split(".")[2] != na  # the counter moves on every call
    assert not a.match("*.json") and not b.match("*.json")


def test_replace_text_keeps_bytes_and_encoding_and_does_not_make_the_directory(tmp_path, renames):
    p = tmp_path / "x.json"
    cmn.replace_text(p, "é\n")
    cmn.replace_text(p, "é\n", encoding="utf-8")
    assert p.read_bytes() == "é\n".encode()
    _unique(renames, "x.json")
    with pytest.raises(FileNotFoundError):
        cmn.replace_text(tmp_path / "none" / "x.json", "{}")
    assert not (tmp_path / "none").exists()


@pytest.mark.parametrize("fail", ["write_text", "replace"])
def test_replace_text_failure_removes_its_temp_file(tmp_path, monkeypatch, fail):
    def boom(self, *a, **k):
        if fail == "write_text":
            with Path.open(self, "w") as f:
                f.write("{")
        raise OSError("disk full")

    monkeypatch.setattr(Path, fail, boom)
    with pytest.raises(OSError, match="disk full"):
        cmn.replace_text(tmp_path / "x.json", "{}", suffix=".part")
    assert list(tmp_path.iterdir()) == []


# (module, writer, makes the directory, json.dumps keywords, temp suffix): each copy as it wrote before item 602
WRITERS = [
    ("verify_coinm_funding", "write_json", True, {}, ".tmp"),
    ("verify_holders_revenue", "wr", True, {}, ".tmp"),
    ("verify_token_unlocks", "wr", True, {}, ".tmp"),
    ("verify_usde_funding", "wr", True, {}, ".tmp"),
    ("verify_hl_binance_spread", "wr", False, {}, ".tmp"),
    ("verify_hl_spot_perp_carry", "wr", False, {}, ".tmp"),
    ("verify_pm_settlement_lag", "_write", False, {}, ".tmp"),
    ("verify_pm_threshold", "_write", False, {}, ".tmp"),
    ("verify_wiki_attention", "wr", True, {"separators": (",", ":"), "ensure_ascii": False}, ".tmp"),
    ("verify_dated_basis", "write_json", False, {}, ".part"),
]


@pytest.mark.parametrize(("mod", "fn", "mkdir", "kw", "suffix"), WRITERS)
def test_writer_bytes_unchanged_and_temp_name_unique(tmp_path, renames, mod, fn, mkdir, kw, suffix):
    write = getattr(__import__(mod), fn)
    d = tmp_path / "c"
    if not mkdir:
        d.mkdir()
    p = d / "2025-01.json"
    write(p, [0])
    write(p, OBJ)
    ref = tmp_path / "ref.json"
    ref.write_text(json.dumps(OBJ, **kw))  # what the copy wrote before: same dumps, same default encoding
    assert p.read_bytes() == ref.read_bytes()
    assert sorted(f.name for f in d.iterdir()) == ["2025-01.json"]  # no temp file left behind
    _unique(renames, "2025-01.json", suffix)


def test_channel_backfill_save(tmp_path, monkeypatch, renames):
    import channel_backfill as cb

    monkeypatch.setattr(cb, "ROOT", tmp_path)
    (tmp_path / "ch").mkdir()
    posts = {2: {"id": 2, "text": "привіт"}, 1: {"id": 1, "text": "a"}}
    cb.save("ch", {1: posts[1]})
    cb.save("ch", posts)
    ref = json.dumps([posts[1], posts[2]], ensure_ascii=False, indent=1).encode("utf-8")
    assert (tmp_path / "ch" / "posts.json").read_bytes() == ref and cb.load("ch") == posts
    assert [f.name for f in (tmp_path / "ch").iterdir()] == ["posts.json"]
    _unique(renames, "posts.json")


def test_journal_refresh_write_status(tmp_path, monkeypatch, renames):
    import journal_refresh as jr

    monkeypatch.setattr(jr, "STATE", tmp_path / "st")
    monkeypatch.setattr(jr, "STATUS", tmp_path / "st" / "journal-refresh.json")
    st = {"state": "done", "venues": {"bybit": {"ok": False, "error": "тайм-аут"}}}
    jr.write_status({"state": "running"})
    jr.write_status(st)
    ref = tmp_path / "ref.json"
    ref.write_text(json.dumps(st, ensure_ascii=False))
    assert (tmp_path / "st" / "journal-refresh.json").read_bytes() == ref.read_bytes()
    assert [f.name for f in (tmp_path / "st").iterdir()] == ["journal-refresh.json"]
    _unique(renames, "journal-refresh.json")


def test_dashboard_usage_cache_and_refresh_status(tmp_path, monkeypatch, renames):
    import dashboard as db

    data = {"five_hour": {"utilization": 12.0, "resets_at": "x"}, "seven_day": {"utilization": 65.0}}
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/.credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "t"}}))
    monkeypatch.setattr(db, "HOME", tmp_path)
    monkeypatch.setattr(db, "USAGE_CACHE", tmp_path / "usage.json")
    monkeypatch.setattr(db.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(data).encode()))
    monkeypatch.setattr(db, "_usage_last_call", [0.0])
    for now in (1e9, 1e9 + 2 * db.USAGE_OWN_EVERY_S):
        (tmp_path / "usage.json").unlink(missing_ok=True)
        assert db.read_usage(now)["seven_day"]["pct"] == 65.0
    assert (tmp_path / "usage.json").read_bytes() == json.dumps(data).encode()
    _unique(renames, "usage.json")

    renames.clear()
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    monkeypatch.setattr(db, "REFRESH_STATUS", tmp_path / "state" / "journal-refresh.json")
    monkeypatch.setattr(db.subprocess, "Popen", lambda *a, **k: None)
    assert db.start_journal_refresh(now=100.0, status={}) == "started"
    assert db.start_journal_refresh(now=10_000.0, status={}) == "started"
    ref = json.dumps({"state": "running", "started": 10_000.0, "finished": None, "venues": {}}).encode("utf-8")
    assert (tmp_path / "state" / "journal-refresh.json").read_bytes() == ref
    assert [f.name for f in (tmp_path / "state").iterdir()] == ["journal-refresh.json"]
    _unique(renames, "journal-refresh.json")


def test_inline_writers_in_fetch_loops_use_replace_text():
    # verify_course_step6_s13 / verify_weekend_vol write inside their async fetch loops (network); the call is the
    # same replace_text(p, json.dumps(rows)) that the tests above pin byte for byte
    import verify_course_step6_s13 as s13

    assert s13.replace_text is cmn.replace_text
    for name in ("verify_course_step6_s13", "verify_weekend_vol"):
        src = (ROOT / "scripts" / f"{name}.py").read_text(encoding="utf-8")
        assert "replace_text(p, json.dumps(rows))" in src and 'with_suffix(".tmp")' not in src, name


CHANGED = [m for m, *_ in WRITERS] + [
    "verify_course_step6_s13",
    "verify_weekend_vol",
    "verify_pm_noarb_ladders",
    "channel_backfill",
    "dashboard",
    "journal_refresh",
]


@pytest.mark.parametrize("name", CHANGED)
def test_no_shared_temp_name_left(name):
    src = (ROOT / "scripts" / f"{name}.py").read_text(encoding="utf-8")
    for shared in ('with_suffix(".tmp")', 'with_suffix(p.suffix + ".part")'):
        assert shared not in src, (name, shared)
