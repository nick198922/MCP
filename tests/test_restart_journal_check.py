"""scripts/check_restart_journal.py: restart detection and the before / after journal counts on synthetic rows."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_restart_journal as rj  # noqa: E402

H = 3600
T0 = 500_000 * H  # a UTC hour start
SLOT = T0 + 20 * 60  # the update timer's :20:00 in hour T0


def test_restart_starts_from_short_steps_in_any_job() -> None:
    # a fast restart at SLOT+25: the old process's last funding run was at :20:22 an hour earlier, so the new one comes
    # 3606 s later and funding misses it; atm_term (300 s) shows it. The next restart shows in both, merged into one.
    funding = [T0 - H + 1222, SLOT + 28, T0 + H + 1229, T0 + H + 1240]
    atm = [*range(T0 + 100, SLOT + 20, 302), *range(SLOT + 25, T0 + H + 1238, 302), T0 + H + 1238]
    assert rj.restart_starts([(funding, 3600)]) == [T0 + H + 1240]
    starts = rj.restart_starts([(funding, 3600), (atm, 300)])
    assert starts == [SLOT + 25, T0 + H + 1238]
    assert rj.restart_starts([(range(T0, T0 + 10 * 301, 301), 300)]) == []  # regular steps: no restart


def test_timer_delay_counts_from_the_last_20_minute_mark() -> None:
    assert rj.timer_delay(SLOT + 57) == 57
    assert rj.timer_delay(SLOT) == 0
    assert rj.timer_delay(SLOT + 601) is None  # too late for the timer
    assert rj.timer_delay(SLOT - 60) is None  # :19, after the previous :20 by 59 min


def test_restart_rows_and_summary_split_before_after() -> None:
    fixed = T0 + 2 * H + 1200 + 110  # the deploy restart: its own stop ran the old code
    starts = [SLOT + 105, T0 + H + 1200 + 30, fixed, T0 + 3 * H + 1200 + 40, T0 + 4 * H + 1200 + 45, T0 + 5 * H + 300 * 7]
    book = {(s, T0 + k * H): 3570.0 for s in rj.BOOK_STREAMS for k in range(6)}
    liq = {(e, T0 + k * H): 3550.0 for e in rj.LIQ_EXCHANGES for k in range(6)}
    book[("binance:depth", T0)] = 2700.0  # the slow restart lost a window
    del liq[("okx", T0 + 2 * H)]  # a missing row counts as 0
    now = T0 + 4 * H + 1800  # hour T0+4h not over yet
    rows = rj.restart_rows(starts[:5], book, liq, fixed, now)
    assert [r["period"] for r in rows] == ["before", "before", "before", "after", "after"]
    assert [r["delay_s"] for r in rows] == [105, 30, 110, 40, 45]
    assert rows[0]["book_short"] and not rows[0]["liq_short"]
    assert rows[2]["liq_min_s"] == 0.0 and rows[2]["liq_short"]
    assert rows[4]["complete"] is False and rows[4]["book_min_s"] is None and not rows[4]["book_short"]
    other = rj.restart_rows(starts[5:], book, liq, fixed, T0 + 9 * H)[0]
    assert other["delay_s"] is None and other["hour"] == T0 + 5 * H  # 15 min past :20: not the timer's
    b, a = rj.summarize(rows, "before"), rj.summarize(rows, "after")
    assert b["restarts"] == 3 and b["timer_slow"] == 2 and b["delay_median"] == 105
    assert b["either_short"] == 2 and b["slow_either_short"] == 2 and b["fast_either_short"] == 0
    assert a["restarts"] == 2 and a["complete_hours"] == 1 and a["timer_slow"] == 0 and a["either_short"] == 0


def test_unexplained_short_skips_restart_hours_and_counts_missing_rows() -> None:
    j = {("binance", T0 + k * H): 3590.0 for k in range(4)}
    j[("binance", T0 + H)] = 2900.0  # a restart hour: explained
    j[("binance", T0 + 2 * H)] = 3000.0  # an outage
    del j[("binance", T0 + 3 * H)]  # no row
    out = rj.unexplained_short(j, ["binance"], [T0 + H], T0 - 30, T0 + 4 * H)
    assert out == [(T0 + 2 * H, "binance", 3000.0), (T0 + 3 * H, "binance", 0.0)]
    assert rj.unexplained_short(j, ["binance"], [], T0 + 30, T0 + 4 * H)[0][0] == T0 + H  # hour T0 is not whole in the window


def test_reflog_parse_and_match() -> None:
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    text = "\n".join(
        [
            f"{a} {b} X Y <x@y> {SLOT + 4} +0200\tpull -q --ff-only: Fast-forward",
            "garbage",
            f"{b} {c} X Y <x@y> {SLOT + H + 3} +0200\tpull -q --ff-only: Fast-forward",
            f"{c} {a} X Y <x@y> {T0 + 2 * H + 1800} +0200\tpull: Fast-forward",  # not at :20
        ]
    )
    moves = rj.parse_reflog(text)
    assert moves == [(SLOT + 4, a, b), (SLOT + H + 3, b, c), (T0 + 2 * H + 1800, c, a)]
    m = rj.match_pulls([SLOT + 30, T0 + 5 * H], moves, T0, T0 + 6 * H)
    assert m["restarts_after_a_pull"] == 1 and m["restarts_without_a_pull"] == [rj._iso(T0 + 5 * H)]
    assert m["timer_pulls"] == 2 and m["timer_pulls_without_restart"] == [(rj._iso(SLOT + H + 3), "cccccccc")]


def test_collect_on_a_read_only_style_store() -> None:
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE funding_hist (ts INTEGER, venue TEXT, base TEXT)")
    con.execute("CREATE TABLE atm_term (ts INTEGER)")
    con.execute("CREATE TABLE basis_hist (ts INTEGER)")
    con.execute("CREATE TABLE book_stream_hour (stream TEXT, hour_ts INTEGER, connected_s REAL)")
    con.execute("CREATE TABLE liquidation_stream_hour (exchange TEXT, hour_ts INTEGER, connected_s REAL)")
    # one process from T0, restarted slowly at SLOT+110 (before the merge) and fast at SLOT+2h+30 (after)
    runs = [*range(T0 + 5, SLOT + 110, 301), *range(SLOT + 110, SLOT + 2 * H + 30, 301), *range(SLOT + 2 * H + 30, T0 + 4 * H, 301)]
    con.executemany("INSERT INTO atm_term VALUES (?)", [(t,) for t in runs])
    con.executemany(
        "INSERT INTO book_stream_hour VALUES (?, ?, ?)",
        [(s, T0 + k * H, 2700.0 if k == 0 else 3580.0) for s in rj.BOOK_STREAMS for k in range(4)],
    )
    con.executemany(
        "INSERT INTO liquidation_stream_hour VALUES (?, ?, ?)", [(e, T0 + k * H, 3560.0) for e in rj.LIQ_EXCHANGES for k in range(4)]
    )
    now = T0 + 4 * H
    res = rj.collect(con, T0, now, merged=SLOT + H, fixed_from=None)
    assert res["fixed_from_ts"] == SLOT + 2 * H + 30
    # the slow restart (hour T0 short) and the deploy restart (fast, hour T0+2h full)
    assert res["before"]["restarts"] == 2 and res["before"]["book_short"] == 1 and res["before"]["timer_slow"] == 1
    assert res["after"]["restarts"] == 0  # the deploy restart itself is "before"
    assert res["unexplained_book"]["after"] == [] and res["unexplained_liq"]["before"] == []
    rj._print(res)
