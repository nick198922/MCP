"""scripts/verify_liq_burst.py --stage count on a synthetic DB (labelled synthetic rows, schema columns as in
store/schema.py)."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("verify_liq_burst", ROOT / "scripts/verify_liq_burst.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "scripts"))
    spec.loader.exec_module(mod)
    return mod


def _db(path: Path, start: int, hours: int) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE liquidations (id INTEGER PRIMARY KEY, ts INTEGER, venue TEXT, symbol TEXT, side TEXT, qty REAL,"
        " price REAL, notional_usd REAL, qty_src TEXT)"
    )
    con.execute(
        "CREATE TABLE liquidation_stream_hour (exchange TEXT, hour_ts INTEGER, connected_s REAL, frames INTEGER, rows INTEGER,"
        " failures INTEGER, reconnects INTEGER)"
    )
    con.execute("CREATE TABLE book_depth_minute (venue TEXT, symbol TEXT, ts INTEGER, mid REAL, spread REAL)")
    for h in range(-2, hours):
        con.execute(
            "INSERT INTO liquidation_stream_hour VALUES ('binance', ?, ?, 0, 0, 0, 0)", (start + h * 3600, 3000.0 if h == 6 else 3600.0)
        )
    rows = [(start - 3500, "binanceusdm", "BTCUSDT", "sell", 0.01, 100000.0, 1e3, "z")]  # first z row: window = start
    rows.append((start - 3400, "binanceusdm", "BTCUSDT", "sell", 0.01, 100000.0, 1e3, None))  # old parser, before window
    for h in range(hours):
        t = start + h * 3600 + 100
        if h % 7 == 0:  # one BTC burst every 7 h (time of day shifts): 4 x 1 M within 30 s
            rows += [(t + i * 10, "binanceusdm", "BTCUSDT", "sell", 10.0, 100000.0, 1e6, "z") for i in range(4)]
        rows.append((t + 500, "binanceusdm", "ETHUSDT", "sell", 100.0, 3000.0, 3e5, "z"))
        rows.append((t + 700, "binanceusdm", "SOLUSDT", "sell", 100.0, 150.0, 1e4, "z"))
    con.executemany("INSERT INTO liquidations (ts, venue, symbol, side, qty, price, notional_usd, qty_src) VALUES (?,?,?,?,?,?,?,?)", rows)
    mids = [("binanceusdm", s, start + m * 60, 100.0 + (m % 7) * 0.01, 0.0) for s in ("BTCUSDT", "ETHUSDT") for m in range(hours * 60)]
    con.executemany("INSERT INTO book_depth_minute VALUES (?,?,?,?,?)", mids)
    con.commit()
    con.close()


def _run(mod, tmp_path) -> Path:
    start = mod.NOT_BEFORE + 3600
    _db(tmp_path / "t.sqlite", start, 72)
    out = tmp_path / "count.txt"
    now = start + 72 * 3600 + 900
    iso = mod._t(now).replace(" ", "T") + ":00+00:00"
    argv = ["--stage", "count", "--db", str(tmp_path / "t.sqlite"), "--now", iso, "--out", str(out), "--no-markets"]
    assert mod.main([*argv, "--cache-dir", str(tmp_path)]) == 0
    return out


def test_no_sd_pair_falls_in_the_hour_after_a_trigger(tmp_path, monkeypatch):
    """Every (m, m + 900) pair the SD is computed from lies outside [t, t + 3600] of every BTC/ETH trigger of every grid
    threshold (dropped ones included): a later edit of the exclusion cannot let post-event prices in silently."""
    mod = _load()
    grid = {thr for g in mod.GRID.values() for thr in g}
    trig_ts: list[int] = []
    sd_minutes: list[int] = []
    real_triggers, real_moves = mod.lb.triggers, mod.lb.moves

    def triggers(seconds, threshold, *a, **k):
        out = real_triggers(seconds, threshold, *a, **k)
        if threshold in grid:
            trig_ts.extend(x.ts for x in out)
        return out

    def moves(mids, minutes, horizon_s=900):
        minutes = list(minutes)
        sd_minutes.extend(m for m in minutes if m in mids and m + horizon_s in mids)
        return real_moves(mids, minutes, horizon_s)

    monkeypatch.setattr(mod.lb, "triggers", triggers)
    monkeypatch.setattr(mod.lb, "moves", moves)
    _run(mod, tmp_path)
    assert trig_ts and sd_minutes
    for t in trig_ts:
        for m in sd_minutes:
            assert m + 900 < t or m > t + 3600, (t, m)


def test_stage_count_synthetic(tmp_path):
    mod = _load()
    out = _run(mod, tmp_path)
    text = out.read_text()
    # 72 hours; hour 6 restart -> hours 6 and 7 unclean; BTC bursts at hours 0, 7, ..., 70 -> the one at 7 is dropped
    assert "window 2026-11-28 01:00 .. 2026-12-01 01:00 UTC, 72 h" in text
    assert "clean hours (verify_ws_ipv4 rule): 70 of 72" in text
    assert "rows without qty_src in the window (old parser, must be 0): 0" in text
    assert "BTCUSDT       3.00M       2.00M       2    11        1    10" in text
    # BTC bursts are 7 h apart and ETH never fires: clusters = symbol-events = 10
    assert "independent events (cross-symbol clusters, 30 min) 10, per week 24.0, 8-week projection 186.7" in text
    assert "alternative unit, symbol-events (30-min pause per symbol): 10, per week 24.0, 8-week projection 186.7" in text
    assert "result: REGISTER" in text
    assert "SD nan" not in text.split("BTCUSDT: control")[1].split("\n")[0]
    # the ETH rows (0.3 M) never reach 1.5 M; no control minute lies within 1 h of a trigger (checked in the unit tests)
    assert "ETHUSDT       1.50M       0.30M       5     0        0     0" in text
