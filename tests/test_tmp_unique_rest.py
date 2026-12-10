"""Item 603 (standing improvements, rest of item 602): writers outside item 602's list renamed through a shared temp
name (``with_suffix(".tmp")``, ``<name>.part``, or ``<name>.<PID>.tmp`` without a counter). They now take
``common_helpers.unique_tmp`` / ``replace_text`` (``<stem>.<PID>.<counter><suffix>``, removed on error) with the
same suffix as before, and leave the same bytes."""

import fnmatch
import gzip
import json
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import common_helpers as cmn  # noqa: E402

OBJ = {"k": [1, 2.5, None, 1e-7], "s": "é ü — 中", "n": {"z": True, "e": []}}
TEXT = "a b\né ü — 中\n"


@pytest.fixture
def names(monkeypatch):
    """Names handed out by unique_tmp (also through the modules that import it by name), PID pinned to 4242."""
    seen: list[str] = []
    real = cmn.unique_tmp

    def spy(p, suffix=".tmp"):
        t = real(p, suffix)
        seen.append(t.name)
        return t

    monkeypatch.setattr(cmn.os, "getpid", lambda: 4242)
    monkeypatch.setattr(cmn, "unique_tmp", spy)
    for mod in ("verify_macro_regimes", "verify_macro_release", "verify_macro_slow", "verify_gex_taker_flow"):
        monkeypatch.setattr(__import__(mod), "unique_tmp", spy)
    return seen


def _unique(seen: list[str], stem: str, suffix: str = ".tmp") -> None:
    assert len(seen) >= 2 and len(set(seen)) == len(seen), seen  # was one shared name for every writer
    assert all(n.startswith(f"{stem}.4242.") and n.endswith(suffix) for n in seen), seen


def _only(d: Path, name: str) -> None:
    assert sorted(f.name for f in d.iterdir()) == [name]  # no temp file left behind


# (module, writer, makes the directory, what is written, bytes it left before item 603)
TEXT_WRITERS = [
    ("verify_free_supply_history", "wr", True, OBJ, lambda: json.dumps(OBJ).encode()),
    ("verify_negrisk_step0", "_write", False, OBJ, lambda: json.dumps(OBJ).encode()),
    ("verify_pm_touch", "_write", False, OBJ, lambda: json.dumps(OBJ).encode()),
    ("verify_pm_dislocation_reversion", "_write", True, OBJ, lambda: json.dumps(OBJ).encode()),
    ("verify_pm_longdated_tail_no", "_write", True, OBJ, lambda: json.dumps(OBJ).encode()),
    ("verify_pm_yes_calibration", "_write", True, OBJ, lambda: json.dumps(OBJ).encode()),
    ("verify_macro_b1b", "_write", False, TEXT, lambda: TEXT.encode()),
    ("verify_risk_overlay", "_write", False, TEXT, lambda: TEXT.encode()),
    ("verify_macro_regimes", "_write", False, TEXT, lambda: TEXT.encode()),
    ("verify_macro_release", "_write", False, TEXT, lambda: TEXT.encode()),
    ("verify_macro_slow", "_write", False, TEXT, lambda: TEXT.encode()),
    ("verify_macro_regimes", "_write", False, b"\x00\xffraw", lambda: b"\x00\xffraw"),
    ("verify_macro_release", "_write", False, b"\x00\xffraw", lambda: b"\x00\xffraw"),
    ("verify_macro_slow", "_write", False, b"\x00\xffraw", lambda: b"\x00\xffraw"),
    ("x_backfill", "_write", False, TEXT, lambda: TEXT.encode("utf-8")),
    ("verify_s14_1d_branch", "write_atomic", False, TEXT, lambda: TEXT.encode("utf-8")),
]


@pytest.mark.parametrize(("mod", "fn", "mkdir", "data", "ref"), TEXT_WRITERS)
def test_writer_bytes_unchanged_and_temp_name_unique(tmp_path, names, mod, fn, mkdir, data, ref):
    write = getattr(__import__(mod), fn)
    d = tmp_path / "c"
    if not mkdir:
        d.mkdir()
    p = d / "2025-01.json"
    write(p, b"x" if isinstance(data, bytes) else "x" if isinstance(data, str) else [0])
    write(p, data)
    assert p.read_bytes() == ref()
    _only(d, "2025-01.json")
    _unique(names, "2025-01")


@pytest.mark.parametrize("mod", ["verify_free_supply_history", "verify_unlock_schedules"])
def test_gzip_bytes_writers(tmp_path, names, mod):
    m = __import__(mod)
    p = tmp_path / "c" / "page.html.gz"  # parent made by the writer, as before
    m.wr_bytes(p, b"old")
    m.wr_bytes(p, b"<html>\xc3\xa9</html>")
    assert m.rd_bytes(p) == b"<html>\xc3\xa9</html>"
    _only(tmp_path / "c", "page.html.gz")
    _unique(names, "page.html")


def test_demo_vs_backtest_write_json(tmp_path, names):
    import demo_vs_backtest as dvb

    p = tmp_path / "out" / "latest.json"
    dvb.write_json(str(p), {"a": 1})
    dvb.write_json(str(p), OBJ)
    assert p.read_bytes() == json.dumps(OBJ, ensure_ascii=False, indent=1).encode("utf-8")
    _only(p.parent, "latest.json")
    _unique(names, "latest")


@pytest.mark.parametrize("mod", ["spot_book_fold", "verify_spot_book_recon"])
def test_spot_book_hour_writers_keep_the_part_suffix(tmp_path, names, mod):
    m = __import__(mod)
    p = tmp_path / "BTCUSDT" / "2026-12-01" / "07.json"
    m.write_json(p, {"x": 0})
    m.write_json(p, OBJ)
    assert p.read_bytes() == json.dumps(OBJ, separators=(",", ":")).encode()
    _only(p.parent, "07.json")
    _unique(names, "07", ".part")


def test_coinglass_save(tmp_path, names):
    import coinglass_pull as cg

    p = tmp_path / "oi.json.gz"
    cg.save(p, {"a": 1})
    cg.save(p, OBJ)
    with gzip.open(p, "rt") as f:
        assert f.read() == json.dumps(OBJ)
    _only(tmp_path, "oi.json.gz")
    _unique(names, "oi.json")


@pytest.mark.parametrize("gz", [True, False])
def test_put_skew_day_file_temp_is_left_out_by_the_masks(tmp_path, names, gz):
    import verify_put_skew as vps

    p = vps.day_path(tmp_path, __import__("datetime").datetime(2024, 2, 9), gz)
    vps.write_day(p, {"trades": []})
    vps.write_day(p, {"trades": [{"price": 1.5}]})
    assert vps.read_day(p) == {"trades": [{"price": 1.5}]}
    _only(tmp_path, p.name)
    _unique(names, p.stem, ".part")
    # load_snapshots (here) and stage0_condor_forward count `glob("*.json*")` minus names ending with ".part": a temp
    # file left by a killed run must never be counted
    assert not any(fnmatch.fnmatch(n, "*.json*") and not n.endswith(".part") for n in names)


@pytest.mark.parametrize("mod", ["traders_report", "verify_smart_money"])
def test_backup_copy_goes_through_a_unique_part_file(tmp_path, names, mod, capsys):
    m = __import__(mod)
    raw = tmp_path / "raw.sqlite"
    with sqlite3.connect(raw) as c:
        c.execute("CREATE TABLE t (x)")
        c.execute("INSERT INTO t VALUES (7)")
    c.close()
    src = tmp_path / "tradedesk-2026-12-10.sqlite.gz"
    src.write_bytes(gzip.compress(raw.read_bytes()))
    cache = tmp_path / "cache"
    cache.mkdir()
    out = m.open_db(str(src), cache)
    con = out[0] if isinstance(out, tuple) else out
    assert con.execute("SELECT x FROM t").fetchone() == (7,)
    con.close()
    (cache / "tradedesk-2026-12-10.sqlite").unlink()
    con = m.open_db(str(src), cache)
    (con[0] if isinstance(con, tuple) else con).close()
    assert (cache / "tradedesk-2026-12-10.sqlite").read_bytes() == raw.read_bytes()
    _only(cache, "tradedesk-2026-12-10.sqlite")
    _unique(names, "tradedesk-2026-12-10", ".part")


def test_backup_copy_failure_removes_its_part_file(tmp_path, names, monkeypatch):
    import traders_report as tr

    src = tmp_path / "b.sqlite.gz"
    src.write_bytes(b"not gzip")
    cache = tmp_path / "cache"
    with pytest.raises(OSError):
        tr.open_db(str(src), cache)
    assert list(cache.iterdir()) == [] and len(names) == 1


def test_tg_send_write_env_keeps_0600_and_a_unique_temp(tmp_path, names, monkeypatch):
    import tg_send

    path = tmp_path / "agents.env"
    tg_send.write_env({"TELEGRAM_BOT_TOKEN": "1:a"}, path)
    tg_send.write_env({"TELEGRAM_BOT_TOKEN": "1:a", "TELEGRAM_CHAT_ID": "-5"}, path)
    assert path.read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=1:a\nTELEGRAM_CHAT_ID=-5\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    _only(tmp_path, "agents.env")
    _unique(names, "agents")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(tg_send.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        tg_send.write_env({"TELEGRAM_BOT_TOKEN": "2:b"}, path)
    _only(tmp_path, "agents.env")  # the temp file holding the token is gone
    assert path.read_text(encoding="utf-8").startswith("TELEGRAM_BOT_TOKEN=1:a")


def test_inline_writers_use_the_helpers():
    # macro_digest writes inside main() after a Telegram send, verify_gex_taker_flow inside a network stage
    src = (ROOT / "scripts" / "macro_digest.py").read_text(encoding="utf-8")
    assert 'cmn.replace_text(sent_path, json.dumps(keys), encoding="utf-8")' in src
    src = (ROOT / "scripts" / "verify_gex_taker_flow.py").read_text(encoding="utf-8")
    assert 'unique_tmp(cache / "gap_trades.json.gz", ".part")' in src


CHANGED = [
    "coinglass_pull",
    "macro_digest",
    "demo_vs_backtest",
    "x_backfill",
    "tg_send",
    "verify_free_supply_history",
    "verify_macro_b1b",
    "verify_macro_regimes",
    "verify_macro_release",
    "verify_macro_slow",
    "verify_negrisk_step0",
    "verify_pm_touch",
    "verify_risk_overlay",
    "verify_unlock_schedules",
    "traders_report",
    "spot_book_fold",
    "verify_put_skew",
    "verify_smart_money",
    "verify_spot_book_recon",
    "verify_gex_taker_flow",
    "verify_pm_dislocation_reversion",
    "verify_pm_longdated_tail_no",
    "verify_pm_yes_calibration",
    "verify_s14_1d_branch",
]


@pytest.mark.parametrize("name", CHANGED)
def test_no_shared_temp_name_left(name):
    src = (ROOT / "scripts" / f"{name}.py").read_text(encoding="utf-8")
    for shared in (
        'with_suffix(".tmp")',
        'with_suffix(".json.tmp")',
        'with_suffix(".part")',
        'suffix + ".tmp"',
        'name + ".tmp"',
        'name + ".part"',
        "getpid()}.tmp",
        'json.gz.part"',
    ):
        assert shared not in src, (name, shared)
