"""scripts/check_collection_coverage.py: the pure counting on synthetic rows (no store, no network)."""

from __future__ import annotations

import sqlite3
import sys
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
