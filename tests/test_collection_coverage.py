"""scripts/check_collection_coverage.py: the pure counting on synthetic rows (no store, no network)."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_collection_coverage as cc  # noqa: E402

from tradedesk.store.schema import MIGRATIONS  # noqa: E402

DAY = 86400
T0 = 1000 * DAY  # a UTC midnight


def test_minute_coverage_counts_gaps_tail_and_days() -> None:
    start, end = T0 - 10 * 60 + 30, T0 + 10 * 60  # starts mid-minute: the first expected minute is T0 - 9 min
    minutes = list(range(T0 - 9 * 60, end, 60))
    assert len(minutes) == 19
    missing = {T0 - 5 * 60, T0 + 2 * 60, T0 + 3 * 60, T0 + 4 * 60}  # a 1-minute and a 3-minute internal gap
    tail = {T0 + 8 * 60, T0 + 9 * 60}  # the feed stopped
    have = [m + 7 for m in minutes if m not in missing | tail]  # a ts inside the minute is floored
    have += [T0 - 20 * 60, end]  # outside the window: ignored
    c = cc.minute_coverage(have, start, end)
    assert c["expected"] == 19 and c["present"] == 13 and c["missing"] == 6
    assert c["missing_internal"] == 4 and c["tail_minutes"] == 2
    assert c["gaps"] == [(T0 + 2 * 60, 3), (T0 - 5 * 60, 1)]  # longest first
    assert c["last_row"] == T0 + 7 * 60
    assert list(c["per_day"].values()) == [[9, 8], [10, 5]]  # the day before T0, then T0's day


def test_minute_coverage_complete_and_empty() -> None:
    full = cc.minute_coverage(range(T0, T0 + 3600, 60), T0, T0 + 3600)
    assert full["share"] == 1.0 and full["gaps"] == [] and full["tail_minutes"] == 0
    none = cc.minute_coverage([], T0, T0 + 3600)
    assert none["present"] == 0 and none["tail_minutes"] == 60 and none["missing_internal"] == 0


def test_stream_hours_caps_sums_and_flags_short_hours() -> None:
    h = 3600
    rows = [
        ("s", T0, 3000.0, 1, 1),
        ("s", T0, 1000.0, 0, 0),  # the same hour written twice (two windows): summed, capped at 3600
        ("s", T0 + h, 2700.0, 0, 0),  # short (a restart hour)
        ("s", T0 + 3 * h, 3600.0, 2, 1),  # T0 + 2h has no row: 0 connected
        ("s", T0 + 4 * h, 3600.0, 0, 0),  # not a full hour inside the window: ignored
        ("t", T0 - h, 3600.0, 0, 0),  # before the window: ignored
    ]
    out = cc.stream_hours(rows, T0 - 5, T0 + 4 * h + 100)
    s = out["s"]
    assert s["hours_expected"] == 4 and s["hours_with_row"] == 3
    assert abs(s["connected_share"] - (3600 + 2700 + 0 + 3600) / (4 * 3600)) < 1e-12
    assert s["short_hours"] == 2 and s["failures"] == 3 and s["reconnects"] == 2
    assert "t" not in out


def test_stream_hours_reports_a_registered_stream_with_no_rows() -> None:
    out = cc.stream_hours([("s", T0, 3600.0, 0, 0)], T0, T0 + 2 * 3600, streams=["s", "quiet"])
    q = out["quiet"]
    assert q["hours_expected"] == 2 and q["hours_with_row"] == 0 and q["connected_share"] == 0.0
    assert q["short_hours"] == 2 and q["failures"] == 0
    assert out["s"]["hours_with_row"] == 1


def test_walls_section_shows_registered_series_and_streams_without_rows() -> None:
    con = sqlite3.connect(":memory:")
    for sql in MIGRATIONS[41]:
        con.execute(sql)
    start = cc._ts(cc.WALLS_FROM)
    now = start + 2 * 3600 + 60  # 11:21 .. 13:22: 121 expected minutes, 1 full journal hour (12:00)
    con.executemany(
        "INSERT INTO book_depth_minute (venue, symbol, ts, mid, spread, gaps) VALUES (?, ?, ?, 0, 0, 0)",
        [(v, s, start + 60 * i) for v, s in [("binanceusdm", "BTCUSDT"), ("bybit", "BTCUSDT")] for i in range(121)],
    )
    con.execute(
        "INSERT INTO book_stream_hour (stream, hour_ts, connected_s) VALUES ('binance:depth', ?, 3600)", (start // 3600 * 3600 + 3600,)
    )
    w = cc.walls_section(con, now)
    assert set(w["keys"]) == {f"{v}:{s}" for v, s in cc.REGISTERED} | {"bybit:BTCUSDT"}
    assert w["keys"]["binanceusdm:BTCUSDT"]["present"] == 121 and w["keys"]["binanceusdm:BTCUSDT"]["missing"] == 0
    silent = w["keys"]["binanceusdm:ETHUSDT"]  # registered, no row at all: 0 of N, not absent
    assert silent["registered"] and silent["present"] == 0 and silent["expected"] == 121 and silent["tail_minutes"] == 121
    assert w["keys"]["binance:ETHUSDT"]["expected"] == 0  # its window starts a day later, after this `now`
    assert set(w["streams"]) == set(cc.REGISTERED_STREAMS)
    assert w["streams"]["binance:depth"]["hours_with_row"] == 1
    assert w["streams"]["binance_spot:book"]["hours_with_row"] == 0 and w["streams"]["binance_spot:book"]["hours_expected"] == 1


def test_walls_section_counts_a_later_venue_from_its_first_row() -> None:
    """Review 30.12, finding 3: okx / bybit_spot started on 30.12 and showed ~0 % present minutes from 24.11."""
    con = sqlite3.connect(":memory:")
    for sql in MIGRATIONS[41]:
        con.execute(sql)
    start = cc._ts(cc.WALLS_FROM)
    later = start + 10 * DAY + 39 * 60  # a whole hour (start ends in :21)
    now = later + 3 * 3600
    con.executemany(
        "INSERT INTO book_depth_minute (venue, symbol, ts, mid, spread, gaps) VALUES (?, ?, ?, 0, 0, 0)",
        [("okx", "BTC-USDT", later + 60 * i) for i in range(180) if i != 5]
        + [("bybit", "BTCUSDT", start - 600 + 60 * i) for i in range(20)],  # rows from before WALLS_FROM: starts there
    )
    con.executemany(
        "INSERT INTO book_stream_hour (stream, hour_ts, connected_s) VALUES (?, ?, 3600)",
        [("okx_spot:book", later + h * 3600) for h in range(3)],
    )
    w = cc.walls_section(con, now)
    okx = w["keys"]["okx:BTC-USDT"]
    assert okx["start"] == cc._iso(later) and okx["expected"] == 180 and okx["present"] == 179 and okx["missing_internal"] == 1
    assert w["keys"]["bybit:BTCUSDT"]["start"] == cc._iso(start) and w["keys"]["bybit:BTCUSDT"]["share"] < 0.1
    s = w["streams"]["okx_spot:book"]
    assert s["hours_expected"] == 3 and s["connected_share"] == 1.0 and s["short_hours"] == 0
    assert w["streams"]["binance:depth"]["hours_expected"] > 240  # a registered stream still counts from WALLS_FROM


_WALL_COLS = (
    "venue, symbol, side, price, open_ms, close_ms, size_open, size_max, size_end, threshold, dist_open, dist_min, "
    "dist_close, mid_close, traded, reason, gaps"
)


def _wall(open_ms: int, **kw) -> tuple:
    w = {
        "venue": "binanceusdm", "symbol": "BTCUSDT", "side": "bid", "price": 90000.5, "open_ms": open_ms,
        "close_ms": open_ms + 5000, "size_open": 30.0, "size_max": 31.5, "size_end": 0.0, "threshold": 25.0,
        "dist_open": 0.002, "dist_min": 0.001, "dist_close": 0.0015, "mid_close": 90100.0, "traded": 1.25,
        "reason": "withdrawn", "gaps": 0,
    }  # fmt: skip
    w.update(kw)
    return tuple(w[c.strip()] for c in _WALL_COLS.split(","))


def _walls_db(rows: list[tuple]) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    for sql in MIGRATIONS[41]:
        con.execute(sql)
    con.executemany(f"INSERT INTO book_wall_event ({_WALL_COLS}) VALUES ({', '.join('?' * 17)})", rows)
    return con


def test_wall_duplicates_counts_exact_copies_only() -> None:
    start = cc._ts(cc.WALLS_FROM)
    t = start * 1000 + 60_000
    rows = [
        _wall(t), _wall(t), _wall(t),  # one group of 3: 2 extra rows
        _wall(t + 1000), _wall(t + 1000, traded=1.5),  # near-duplicate: differs in one column, not counted
        _wall(t + 2000, size_end=None, reason="gap"), _wall(t + 2000, size_end=None, reason="gap"),  # NULL = NULL: a pair
        _wall(t + 3000, size_end=None), _wall(t + 3000, size_end=0.0),  # NULL vs 0: not a duplicate
        _wall(t + 4000, symbol="ETHUSDT"), _wall(t + 4000, symbol="ETHUSDT"),  # another key
        _wall(start * 1000 - 1000), _wall(start * 1000 - 1000),  # opened before the window: not counted
    ]  # fmt: skip
    con = _walls_db(rows)
    now = start + 3600
    assert cc.wall_duplicates(con, "binanceusdm", "BTCUSDT", start, now) == (2, 3)
    assert cc.wall_duplicates(con, "binanceusdm", "ETHUSDT", start, now) == (1, 1)
    assert cc.wall_duplicates(con, "binanceusdm", "BTCUSDT", start - 3600, now) == (3, 4)  # the early pair now counts
    w = cc.walls_section(con, now)
    d = w["wall_duplicates"]
    assert d["groups"] == 3 and d["extra_rows"] == 4
    assert d["by_key"] == {"binanceusdm:BTCUSDT": [2, 3], "binanceusdm:ETHUSDT": [1, 1]}
    assert con.execute("SELECT COUNT(*) FROM book_wall_event").fetchone()[0] == len(rows)  # nothing removed


def test_wall_duplicates_zero_and_printed(capsys) -> None:
    start = cc._ts(cc.WALLS_FROM)
    t = start * 1000 + 60_000
    con = _walls_db([_wall(t), _wall(t, side="ask"), _wall(t, size_end=None)])
    assert cc.wall_duplicates(con, "binanceusdm", "BTCUSDT", start, start + 3600) == (0, 0)
    assert cc.wall_duplicates(_walls_db([]), "binanceusdm", "BTCUSDT", start, start + 3600) == (0, 0)
    w = cc.walls_section(con, start + 3600)
    assert w["wall_duplicates"]["groups"] == 0 and w["wall_duplicates"]["by_key"] == {}
    cc._print({"walls": w, "now": cc._iso(start + 3600), "hl": {}})
    out = capsys.readouterr().out
    assert "book_wall_event exact duplicates (all columns but id; walls opened in each listed" in out
    assert "0 groups, 0 extra rows; by key [groups, extra]: none" in out


def test_print_shows_n_a_when_nothing_was_expected(capsys) -> None:
    # Before item 535 `_print` formatted a None share with `:.4%` and raised TypeError: a registered series with 0
    # expected minutes (spot ETH starts a day later), or no full journal hour yet (`--now` 30 min after the start).
    con = sqlite3.connect(":memory:")
    for sql in MIGRATIONS[41]:
        con.execute(sql)
    now = cc._ts(cc.WALLS_FROM) + 30 * 60
    w = cc.walls_section(con, now)
    assert w["keys"]["binance:ETHUSDT"]["share"] is None
    assert all(v["connected_share"] is None for v in w["streams"].values())
    cc._print({"walls": w, "now": cc._iso(now), "hl": {}})
    out = capsys.readouterr().out
    assert "minutes 0/0 (n/a)" in out and "connected n/a short hours" in out
    assert "minutes 0/30 (0.0000%)" in out  # a share that exists prints as before
    assert cc._pct(0.5, 2) == "50.00%"
    later = cc._ts(cc.WALLS_FROM) + 3 * 3600  # two full journal hours, none connected
    cc._print({"walls": cc.walls_section(con, later), "now": cc._iso(later), "hl": {}})
    assert "connected 0.00% short hours" in capsys.readouterr().out


def _depth(venue: str, symbol: str, ts: int, bid: int, ask: int) -> dict:
    return {"venue": venue, "symbol": symbol, "ts": ts, "mid": 90000.0, "spread": 1e-5, "walls_bid": bid, "walls_ask": ask, "gaps": 0}


def _open(venue: str, symbol: str, ts: int, side: str, price: float, state_ms: int | None) -> dict:
    return {
        "venue": venue, "symbol": symbol, "ts": ts, "side": side, "price": price, "open_ms": ts * 1000 - 5000,
        "size_open": 30.0, "size_max": 31.0, "size_now": 30.5, "threshold": 25.0, "dist_now": 0.002, "gaps": 0,
        "state_ms": state_ms,
    }  # fmt: skip


async def _open_db(tmp_path, minutes: list[tuple[dict, list[dict]]]) -> Path:
    """A store at the current schema (Store.init), one insert_book_minutes call per minute; returns its path."""
    from tradedesk.store.db import Store  # noqa: PLC0415

    path = tmp_path / "walls.sqlite"
    s = Store(path)
    await s.init()
    try:
        for depth, walls in minutes:
            _, err = await s.insert_book_minutes([depth], walls)
            assert err is None
    finally:
        await s.aclose()
    return path


async def test_open_vs_depth_counts_mismatches_state_bounds_and_nulls(tmp_path) -> None:
    now = cc._ts(cc.WALLS_FROM) + 3 * 3600
    m1, m2, m3, m4 = (now - 60 * k for k in (40, 30, 20, 10))
    v, s = "binanceusdm", "BTCUSDT"
    path = await _open_db(
        tmp_path,
        [
            (_depth(v, s, m1, 1, 1), [_open(v, s, m1, "bid", 1.0, None), _open(v, s, m1, "ask", 2.0, None)]),  # NULL: before 51
            (_depth(v, s, m2, 1, 1), [_open(v, s, m2, "bid", 1.0, m2 * 1000), _open(v, s, m2, "ask", 2.0, m2 * 1000 + 59_999)]),
            (_depth(v, s, m3, 2, 0), [_open(v, s, m3, "bid", 1.0, m3 * 1000 + 60_000)]),  # 2 walls, 1 row; state at the bound
            (_depth(v, s, m4, 0, 1), [_open(v, s, m4, "ask", 2.0, None)]),  # NULL after the first state_ms minute
            (_depth(v, s, now - 2 * 3600, 3, 3), []),  # outside the 60-minute window: not compared
        ],
    )
    con = cc.connect_ro(path)
    o = cc.walls_section(con, now)["open_vs_depth"]
    con.close()
    assert o["status"] == "ok" and o["window_min"] == 60 and o["state_ms"]["status"] == "ok"
    assert o["state_ms"]["first_minute_with_state_ms"] == cc._iso(m2)
    k = o["keys"][f"{v}:{s}"]
    assert k["minutes_compared"] == 4 and k["mismatches"] == 1
    assert k["examples"] == [[cc._iso(m3), 2, 1]]
    assert k["state_out_of_bounds"] == 1  # ts * 1000 + 60 000 is the next minute; + 59 999 and ts * 1000 are inside
    assert k["state_null_after_51"] == 1  # m4 only; m1 is before the first minute with state_ms
    assert o["keys"]["binanceusdm:ETHUSDT"] == {
        "minutes_before_table": 0, "minutes_compared": 0, "mismatches": 0, "examples": [], "state_out_of_bounds": 0,
        "state_null_after_51": 0,
    }  # fmt: skip
    assert o["compared_from"] == cc._iso(m1) and o["minutes_before_table"] == 0 and "table_note" not in o
    assert (o["minutes_compared"], o["mismatches"], o["state_out_of_bounds"], o["state_null_after_51"]) == (4, 1, 1, 1)


async def test_open_vs_depth_zero_mismatches_window_and_cadence(tmp_path) -> None:
    now = (cc._ts(cc.WALLS_FROM) // 3600 + 3) * 3600  # a full hour, so now - 5 min is on a 5-minute mark
    v, s = "bybit", "ETHUSDT"
    m = now - 5 * 60
    path = await _open_db(
        tmp_path,
        [
            (_depth(v, s, m, 1, 1), [_open(v, s, m, "bid", 1.0, m * 1000 + 12_000), _open(v, s, m, "ask", 2.0, m * 1000 + 12_000)]),
            (_depth(v, s, m + 60, 1, 1), []),  # not on a 5-minute mark: compared at the 60 s cadence only
        ],
    )
    con = cc.connect_ro(path)
    every_min = cc.open_vs_depth(con, [(v, s)], now)["keys"][f"{v}:{s}"]
    every_5 = cc.open_vs_depth(con, [(v, s)], now, every_s=300)["keys"][f"{v}:{s}"]
    short = cc.open_vs_depth(con, [(v, s)], now, window_min=3)["keys"][f"{v}:{s}"]
    con.close()
    assert (every_min["minutes_compared"], every_min["mismatches"]) == (2, 1)
    assert (every_5["minutes_compared"], every_5["mismatches"], every_5["examples"]) == (1, 0, [])  # 2 walls, 2 rows
    assert every_5["state_out_of_bounds"] == 0 and every_5["state_null_after_51"] == 0
    assert short["minutes_compared"] == 0  # both minutes are before now - 3 min


def test_open_vs_depth_n_a_without_the_table_or_the_column(capsys) -> None:
    con = sqlite3.connect(":memory:")
    for sql in MIGRATIONS[41]:
        con.execute(sql)
    now = cc._ts(cc.WALLS_FROM) + 3600
    w = cc.walls_section(con, now)
    o = w["open_vs_depth"]
    assert o["status"] == "n/a" and "book_wall_open" in o["reason"] and "keys" not in o
    assert w["book_walls_health"] == {"status": "n/a", "reason": "not read (--no-health)"}
    cc._print({"walls": w, "now": cc._iso(now), "hl": {}})
    out = capsys.readouterr().out
    assert "open walls (book_wall_open) vs depth rows" in out and "n/a (no table book_wall_open" in out
    assert "system_health book_walls:*: n/a (not read (--no-health))" in out
    for sql in MIGRATIONS[50]:  # schema 50: the table without state_ms
        con.execute(sql)
    con.execute(  # the table's first row, a minute before the compared one (no depth row of its own)
        "INSERT INTO book_wall_open (venue, symbol, ts, side, price, open_ms, size_open, size_max, size_now, threshold,"
        " dist_now) VALUES ('bybit', 'BTCUSDT', ?, 'bid', 1, 0, 30, 30, 30, 25, 0.001)",
        (now - 120,),
    )
    con.execute(
        "INSERT INTO book_depth_minute (venue, symbol, ts, mid, spread, walls_bid, walls_ask) VALUES ('bybit', 'BTCUSDT', ?, 1, 0, 1, 0)",
        (now - 60,),
    )
    o = cc.open_vs_depth(con, [("bybit", "BTCUSDT")], now)
    assert o["status"] == "ok" and o["state_ms"]["status"] == "n/a" and "state_ms" in o["state_ms"]["reason"]
    k = o["keys"]["bybit:BTCUSDT"]
    assert k["mismatches"] == 1 and k["state_out_of_bounds"] is None and o["state_null_after_51"] is None
    cc._print_open(o, cc.walls_health(None))
    assert "state_ms n/a (no column state_ms" in capsys.readouterr().out


async def test_open_vs_depth_minutes_before_the_table_are_not_mismatches(tmp_path, capsys) -> None:
    """Review blocker 1 (item 642): depth minutes before the first book_wall_open row (before the deploy of migration
    50) have no snapshot rows by construction; they are minutes_before_table, not mismatches."""
    now = cc._ts(cc.WALLS_FROM) + 3 * 3600
    m1, m2, m3, m4 = (now - 60 * k for k in (40, 30, 20, 10))
    v, s = "binanceusdm", "ETHUSDT"
    path = await _open_db(
        tmp_path,
        [
            (_depth(v, s, m1, 2, 1), []),  # before the table: 3 walls, no rows
            (_depth(v, s, m2, 0, 1), []),
            (_depth(v, s, m3, 1, 0), [_open(v, s, m3, "bid", 1.0, m3 * 1000)]),  # the table's first row
            (_depth(v, s, m4, 0, 1), [_open(v, s, m4, "ask", 2.0, m4 * 1000)]),
        ],
    )
    con = cc.connect_ro(path)
    o = cc.open_vs_depth(con, [(v, s)], now)
    short = cc.open_vs_depth(con, [(v, s)], now, window_min=15)  # window starts after the table's first row
    con.close()
    k = o["keys"][f"{v}:{s}"]
    assert (k["minutes_before_table"], k["minutes_compared"], k["mismatches"], k["examples"]) == (2, 2, 0, [])
    assert (o["minutes_before_table"], o["mismatches"]) == (2, 0)
    assert o["table_first_minute"] == o["compared_from"] == cc._iso(m3) and "table_note" not in o
    assert short["compared_from"] == cc._iso(now - 15 * 60) and short["minutes_before_table"] == 0
    assert short["minutes_compared"] == 1 and short["mismatches"] == 0
    cc._print_open(o, cc.walls_health(None))
    out = capsys.readouterr().out
    assert "2 depth minutes before the table, not compared" in out and "before table 2" in out
    assert "can be legitimate" not in out  # the restart note shows only with a mismatch

    (tmp_path / "e").mkdir()
    empty = await _open_db(tmp_path / "e", [(_depth(v, s, m1, 2, 1), []), (_depth(v, s, m2, 1, 0), [])])
    con = cc.connect_ro(empty)
    e = cc.open_vs_depth(con, [(v, s)], now)
    con.close()
    assert (e["minutes_before_table"], e["minutes_compared"], e["mismatches"]) == (2, 0, 0)
    assert e["table_first_minute"] is None and e["compared_from"] == cc._iso(now) and "still empty" in e["table_note"]
    cc._print_open(e, cc.walls_health(None))
    assert "table still empty" in capsys.readouterr().out


def _insert_open(path: Path, rows: list[dict]) -> None:
    """book_wall_open rows written straight to the store, with no depth row (insert_book_minutes cannot make one)."""
    cols = list(rows[0])
    con = sqlite3.connect(path)
    try:
        con.executemany(
            f"INSERT INTO book_wall_open ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [tuple(r[c] for c in cols) for r in rows],
        )
        con.commit()
    finally:
        con.close()


async def test_open_vs_depth_counts_orphan_snapshot_minutes(tmp_path, capsys) -> None:
    """Review of item 642, remark 2 (item 645): book_wall_open minutes without a book_depth_minute row."""
    now = (cc._ts(cc.WALLS_FROM) // 3600 + 3) * 3600  # a full hour: 5-minute marks fall on now - 5k min
    v, s = "binanceusdm", "BTCUSDT"
    m1, m2 = now - 30 * 60, now - 20 * 60
    path = await _open_db(
        tmp_path,
        [
            (_depth(v, s, m1, 1, 0), [_open(v, s, m1, "bid", 1.0, m1 * 1000)]),  # the table's first row
            (_depth(v, s, m2, 0, 1), [_open(v, s, m2, "ask", 2.0, m2 * 1000)]),
        ],
    )
    con = cc.connect_ro(path)
    clean = cc.open_vs_depth(con, [(v, s)], now)
    con.close()
    assert clean["orphan_open_minutes"] == 0 and clean["orphan_open_by_key"] == {}

    _insert_open(
        path,
        [
            _open(v, s, now - 10 * 60, "bid", 1.0, None),  # an orphan minute of two rows: counted once
            _open(v, s, now - 10 * 60, "ask", 2.0, None),
            _open(v, s, now - 9 * 60, "bid", 1.0, None),  # off the 5-minute mark
            _open("bybit", "ETHUSDT", now - 5 * 60, "bid", 1.0, None),  # a key with no depth row at all
            _open(v, s, now - 2 * 3600, "bid", 1.0, None),  # before the window: not counted
            _open(v, s, now, "bid", 1.0, None),  # at now: outside [.., now)
        ],
    )
    con = cc.connect_ro(path)
    o = cc.open_vs_depth(con, [(v, s)], now)
    every_5 = cc.open_vs_depth(con, [(v, s)], now, every_s=300)
    short = cc.open_vs_depth(con, [(v, s)], now, window_min=7)
    con.close()
    assert o["orphan_open_minutes"] == 3 and o["orphan_open_by_key"] == {f"{v}:{s}": 2, "bybit:ETHUSDT": 1}
    assert "bybit:ETHUSDT" not in o["keys"]  # not a depth key, still counted as an orphan
    assert o["mismatches"] == 0  # the depth-side comparison is unchanged
    assert every_5["orphan_open_minutes"] == 2 and every_5["orphan_open_by_key"] == {f"{v}:{s}": 1, "bybit:ETHUSDT": 1}
    assert short["orphan_open_minutes"] == 1 and short["orphan_open_by_key"] == {"bybit:ETHUSDT": 1}
    cc._print_open(o, cc.walls_health(None))
    out = capsys.readouterr().out
    assert "orphan snapshot minutes (book_wall_open rows without a book_depth_minute row, same span and cadence): 3" in out
    cc._print_open(clean, cc.walls_health(None))
    assert "same span and cadence): 0; by key: none" in capsys.readouterr().out


def test_health_as_of_says_when_now_is_in_the_past(capsys) -> None:
    t = cc._ts(cc.WALLS_FROM)
    data = {"collector": [{"name": "book_walls:x", "runs": 1, "failures": 0, "last_run_ts": t, "stream": {}}]}
    live = cc.walls_health((data, "src"), as_of=t, now=t)
    assert live["health_as_of"] == cc._iso(t) and "health_note" not in live
    past = cc.walls_health((data, "src"), as_of=t + 3600, now=t)
    assert past["health_as_of"] == cc._iso(t + 3600) and cc._iso(t) in past["health_note"]
    failed = cc.walls_health((None, "did not answer"), as_of=t + 3600, now=t)
    assert failed["status"] == "n/a" and failed["health_as_of"] == cc._iso(t + 3600) and "health_note" in failed
    assert "health_as_of" not in cc.walls_health((data, "src"))  # no read time given: no field (as before)
    assert cc.health_time(None, t) == {}
    o = {"window": ["a", "b"], "status": "n/a", "reason": "r"}
    cc._print_open(o, past)
    out = capsys.readouterr().out
    assert f"from src, as of {cc._iso(t + 3600)} UTC: 1 jobs" in out and "not that of the counted window" in out
    cc._print_open(o, live)
    assert "not that of the counted window" not in capsys.readouterr().out
    cc._print_open(o, failed)
    out = capsys.readouterr().out
    assert f"n/a (did not answer), as of {cc._iso(t + 3600)} UTC" in out and "note: read from the running service" in out


async def test_main_health_as_of_equals_now_without_now(tmp_path, monkeypatch, capsys) -> None:
    import json  # noqa: PLC0415

    db = str(await _open_db(tmp_path, []))
    answer = {"collector": [{"name": "book_walls:x", "runs": 1, "failures": 0, "stream": {}}]}
    monkeypatch.setattr(cc, "_read_health", lambda url, path: (answer, "fake service"))
    out = tmp_path / "cov.json"

    def utc(minute: str) -> int:  # "YYYY-MM-DD HH:MM" (UTC) -> unix seconds
        return cc._ts(minute.replace(" ", "T") + ":00+00:00")

    start = int(time.time()) // cc.MIN * cc.MIN
    assert cc.main(["--db", db, "--out", str(out)]) == 0
    res = json.loads(out.read_text())
    h = res["walls"]["book_walls_health"]
    assert h["status"] == "ok" and h["health_as_of"] == res["now"] and "health_note" not in h
    past = cc._iso(cc._ts(cc.WALLS_FROM) + 3600).replace(" ", "T") + ":00+00:00"
    assert cc.main(["--db", db, "--out", str(out), "--now", past]) == 0
    end = int(time.time()) // cc.MIN * cc.MIN
    h = json.loads(out.read_text())["walls"]["book_walls_health"]
    # The run-start minute of the second run: not before the first run's now, not after the test's last clock minute.
    assert start <= utc(res["now"]) <= utc(h["health_as_of"]) <= end
    assert "not that of the counted window" in h["health_note"]
    assert "note: read from the running service" in capsys.readouterr().out


def test_walls_health_shows_book_walls_errors(capsys) -> None:
    t = cc._ts(cc.WALLS_FROM)
    data = {
        "collector": [
            {"name": "funding", "last_error": "not shown"},
            {
                "name": "book_walls:x", "runs": 3, "failures": 1, "last_run_ts": t + 600.5, "last_error": "RuntimeError: snapshot write failed",
                "last_failure": "RuntimeError: snapshot write failed", "last_failure_ts": t + 600.5,
                "stream": {"book": {"last_message_ts": t + 590.0}},
            },
            {"name": "book_walls:bybit", "runs": 2, "failures": 0, "last_run_ts": None, "last_error": None, "stream": None},
        ]
    }  # fmt: skip
    h = cc.walls_health((data, "http://127.0.0.1:8000/mcp, as_of x"))
    assert h["status"] == "ok" and list(h["jobs"]) == ["book_walls:bybit", "book_walls:x"]
    x = h["jobs"]["book_walls:x"]
    assert x["last_error"] == "RuntimeError: snapshot write failed" and x["last_failure_at"] == cc._iso(t + 600)
    assert x["last_run"] == cc._iso(t + 600) and x["last_message"] == {"book": cc._iso(t + 590)}
    assert h["jobs"]["book_walls:bybit"]["last_message"] == {}
    assert cc.walls_health((None, "the service at u did not answer (ConnectError)")) == {
        "status": "n/a",
        "reason": "the service at u did not answer (ConnectError)",
    }
    assert cc.walls_health(({"collector": None}, "src"))["status"] == "n/a"
    o = {"window": ["a", "b"], "status": "n/a", "reason": "r"}
    cc._print_open(o, h)
    out = capsys.readouterr().out
    assert "book_walls:x" in out and "last_error RuntimeError: snapshot write failed" in out and "funding" not in out


async def test_main_writes_the_new_fields_additively(tmp_path, capsys) -> None:
    import json  # noqa: PLC0415

    now = cc._ts(cc.WALLS_FROM) + 3 * 3600
    v, s = "binanceusdm", "BTCUSDT"
    m = now - 600
    path = await _open_db(tmp_path, [(_depth(v, s, m, 2, 0), [_open(v, s, m, "bid", 1.0, m * 1000)])])
    out = tmp_path / "cov.json"
    args = ["--db", str(path), "--now", cc._iso(now).replace(" ", "T") + ":00+00:00", "--out", str(out), "--no-health"]
    assert cc.main([*args, "--open-window-min", "15"]) == 0
    res = json.loads(out.read_text())
    w = res["walls"]
    assert w["keys"]["binanceusdm:BTCUSDT"]["present"] == 1  # the existing fields are still there
    assert w["open_vs_depth"]["window_min"] == 15 and w["open_vs_depth"]["mismatches"] == 1
    assert w["open_vs_depth"]["keys"][f"{v}:{s}"]["examples"] == [[cc._iso(m), 2, 1]]
    assert w["book_walls_health"]["status"] == "n/a" and "health_as_of" not in w["book_walls_health"]  # --no-health
    assert w["open_vs_depth"]["orphan_open_minutes"] == 0 and w["open_vs_depth"]["orphan_open_by_key"] == {}
    printed = capsys.readouterr().out
    assert f"{cc._iso(m)} expected 2 got 1" in printed
    assert "can be legitimate" in printed  # the deploy / restart note comes with a mismatch


def test_read_health_never_raises(monkeypatch) -> None:
    import verify_ws_ipv4  # noqa: PLC0415

    def boom(url: str):
        raise OSError("refused")

    monkeypatch.setattr(verify_ws_ipv4, "read_health", boom)
    data, why = cc._read_health(None, "/x.sqlite")
    assert data is None and "OSError: refused" in why
    monkeypatch.setattr(verify_ws_ipv4, "read_health", lambda url: ({"store": {"path": "/other.sqlite"}}, url))
    data, why = cc._read_health("http://u", "/x.sqlite")
    assert data is None and why.startswith("other store")


def test_poll_coverage_markers_unmarked_runs_and_gaps() -> None:
    h = 3600
    runs = [T0, T0 + h, T0 + 2 * h, T0 + 2 * h + 600, T0 + 5 * h]  # a repeat 10 min later, then a 3 h step
    markers = [("a", r, 1) for r in runs] + [("b", r, 1) for r in runs[:3]]
    markers += [("b", runs[3], 0), ("b", runs[4], 0), ("a", T0 - h, 0), ("a", T0 + 9 * h, 1)]  # last two: outside
    row_runs = [("a", T0), ("b", runs[3]), ("c", T0 + h), ("c", T0 + 3 * h)]  # 'c' never marked; T0 + 3h: rows only
    out = cc.poll_coverage(markers, row_runs, T0, T0 + 6 * h)
    assert out["markers"] == 10 and out["markers_ok"] == 8 and out["markers_not_ok"] == 2
    assert abs(out["ok_share"] - 0.8) < 1e-12
    assert out["markers_not_ok_with_rows"] == 1  # 'b' at runs[3]: ok = 0 but rows (polled under rev. 4)
    assert out["rows_unmarked"] == 2 and out["rows_unmarked_runs"] == 2
    assert out["runs"] == 6 and out["runs_without_markers"] == 1  # T0 + 3h has rows only
    assert out["runs_expected"] == 6 and out["repeats"] == 1  # the 600 s step (3000 s is not a repeat)
    assert out["gaps"] == [(T0 + 3 * h, 2 * h)] and out["n_gaps"] == 1 and out["max_step_s"] == 2 * h
    assert out["tail_s"] == h and out["markers_per_run_min"] == 0  # the rows-only run has no marker


def test_poll_coverage_reports_steps_over_90_min() -> None:
    h = 3600
    runs = [T0, T0 + h, T0 + 4 * h, T0 + 5 * h]
    out = cc.poll_coverage([("a", r, 1) for r in runs], [], T0, T0 + 6 * h)
    assert out["gaps"] == [(T0 + h, 3 * h)] and out["n_gaps"] == 1 and out["max_step_s"] == 3 * h
    empty = cc.poll_coverage([], [], T0, T0 + h)
    assert empty["runs"] == 0 and empty["ok_share"] is None and empty["tail_s"] is None


def test_last_run_skip_when_the_state_was_written_after_the_counting_end() -> None:
    last, upto = T0, T0 + 1500
    assert cc.last_run_skip(last, upto, last) is None  # the state the last run left
    assert cc.last_run_skip(last, upto, None) is None
    msg = cc.last_run_skip(last, upto, T0 + 3600)  # --now in the past and a run since
    assert msg is not None and msg.startswith("skipped")
    assert cc.last_run_skip(last, upto, upto) is not None  # a run exactly at the end is outside [start, upto)


def test_last_run_rewrites_checks_only_states_of_the_run() -> None:
    last = T0
    big, small = 3_000_000.0, 1_000_000.0
    states = {
        "a": (last, [{"market": "BTC", "value_usd": big}, {"market": "ETH", "value_usd": -big}, {"market": "X", "value_usd": small}]),
        "b": (last, [{"market": "SOL", "value_usd": big}]),  # no row at the run: missing
        "c": (last - 3600, [{"market": "LIT", "value_usd": 2_510_000.0}]),  # older write: undecidable, not missing
        "d": (last + 60, [{"market": "BTC", "value_usd": big}]),  # a newer run: skipped
        "e": (last, [{"market": "BTC", "value_usd": big}]),  # not polled ok at the run: not checked
    }
    rows = [("a", "BTC"), ("a", "ETH"), ("e", "BTC")]
    out = cc.last_run_rewrites(last, ["a", "b", "c", "d", "z"], states, rows)
    assert out == {
        "accounts_checked": 2,
        "accounts_state_newer": 1,
        "accounts_state_older": 1,
        "big_positions": 3,
        "missing_rows": 1,
        "stale_big": 1,
    }
