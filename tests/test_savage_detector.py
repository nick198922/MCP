"""Savage detector (IDEA-20261219-savage-system, item 6): pure factors and the daily script, on synthetic data.

No network: the runtime is a fake whose providers return synthetic 1m bars and aggTrades, or raise ``ProviderError``.
"""

from __future__ import annotations

import asyncio
import csv
import fnmatch
import json
import math
import sqlite3
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tradedesk.analytics import savage_detector as sd
from tradedesk.core.errors import ProviderError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import savage_detector as det  # noqa: E402

DAY = date(2026, 12, 18)  # a Friday, winter time (ET = UTC-5)
CK = sd.session_clock(DAY)
MIN = sd.MIN_MS


def utc_ms(*a: int) -> int:
    return int(datetime(*a, tzinfo=UTC).timestamp() * 1000)


# ---------------------------------------------------------------- clock


def test_session_clock_winter_summer_and_early_close() -> None:
    assert CK.block_start == utc_ms(2026, 12, 18, 13, 30)
    assert CK.pre_open == utc_ms(2026, 12, 18, 14, 25)
    assert CK.open_at == utc_ms(2026, 12, 18, 14, 30)
    assert CK.session_end == utc_ms(2026, 12, 18, 16, 0)
    assert CK.evening == utc_ms(2026, 12, 18, 21, 0)
    assert sd.session_clock(date(2026, 7, 15)).pre_open == utc_ms(2026, 7, 15, 13, 25)
    assert sd.session_clock(date(2026, 12, 24)).evening == utc_ms(2026, 12, 24, 18, 0)
    assert sd.is_nyse_day(DAY) and not sd.is_nyse_day(date(2026, 12, 19)) and not sd.is_nyse_day(date(2026, 12, 25))
    assert sd.clock_label(CK.pre_open) == "15:25 UTC+1 / 09:25 NY"


# ---------------------------------------------------------------- CoinGlass


def depth_rec(t: int, key: str, bids: float, asks: float) -> dict:
    return {
        "t": t,
        "k": key,
        "rows": [
            {"aggregated_bids_usd": 1.0, "aggregated_asks_usd": 1.0, "time": t - sd.BAR4H_MS},
            {"aggregated_bids_usd": bids, "aggregated_asks_usd": asks, "time": t // sd.BAR4H_MS * sd.BAR4H_MS},
        ],
    }


def test_depth_delta_uses_only_polls_before_asof() -> None:
    asof = utc_ms(2026, 12, 18, 12, 0)
    recs = [depth_rec(asof - (i + 1) * MIN, "d", 60.0, 40.0) for i in range(120)]
    recs += [
        depth_rec(asof, "d", 1.0, 1e9),  # at asof: not known yet
        depth_rec(asof + MIN, "d", 1.0, 1e9),
        {"t": asof - 30 * MIN, "k": "d", "err": "rate_limited"},
        {"t": asof - 31 * MIN, "k": "other", "rows": [{"bids_usd": 1.0, "asks_usd": 3.0, "time": 0}]},
        {"t": asof - 32 * MIN, "k": "d", "rows": [{"aggregated_bids_usd": "nan", "aggregated_asks_usd": 1.0}]},
    ]
    t, b, a = sd.cg_depth_series(recs, "d")
    r = sd.depth_delta(t, b, a, asof=asof, window_ms=sd.DAY_MS, min_points=100)
    assert r["n"] == 120
    assert r["imb"] == pytest.approx(0.2)
    assert r["delta"] == pytest.approx(20.0)
    assert sd.depth_delta(t, b, a, asof=asof, window_ms=sd.DAY_MS, min_points=121) == {"imb": None, "delta": None, "n": 120}
    t1, b1, a1 = sd.cg_depth_series(recs, "other")  # one venue: bids_usd / asks_usd
    assert sd.depth_delta(t1, b1, a1, asof=asof, window_ms=sd.HOUR_MS, min_points=1)["imb"] == pytest.approx(-0.5)


def taker_polls(first: int, last: int, rate: float = 2.0) -> list[dict]:
    """A poll every minute (+0.5 s) with running totals since each 4h bar open: buy = rate per minute, sell = half."""
    out = []
    for t in range(first + 500, last, MIN):
        bar = t // sd.BAR4H_MS * sd.BAR4H_MS
        cur = (t - bar) / MIN * rate
        rows = [
            {"time": bar - sd.BAR4H_MS, "aggregated_buy_volume_usd": 240 * rate, "aggregated_sell_volume_usd": 120 * rate},
            {"time": bar, "aggregated_buy_volume_usd": cur, "aggregated_sell_volume_usd": cur / 2},
        ]
        out.append({"t": t, "k": "tk", "rows": rows})
    return out


def test_window_flow_across_the_4h_reset() -> None:
    recs = taker_polls(utc_ms(2026, 12, 18, 12, 0), utc_ms(2026, 12, 18, 17, 0))
    obs = sd.cg_running_obs(recs, "tk", det.TAKER_FIELDS)
    w = sd.window_flow(obs, utc_ms(2026, 12, 18, 15, 30), utc_ms(2026, 12, 18, 16, 30), 2)
    assert w["complete"]
    assert w["values"] == pytest.approx([120.0, 60.0])  # 60 minutes at 2 / 1 per minute, across the 16:00 reset
    inside = sd.window_flow(obs, utc_ms(2026, 12, 18, 13, 0), utc_ms(2026, 12, 18, 13, 10), 2)
    assert inside["values"] == pytest.approx([20.0, 10.0])
    stale = [r for r in recs if not utc_ms(2026, 12, 18, 15, 0) <= r["t"] < utc_ms(2026, 12, 18, 15, 31)]
    ws = sd.window_flow(sd.cg_running_obs(stale, "tk", det.TAKER_FIELDS), utc_ms(2026, 12, 18, 15, 30), utc_ms(2026, 12, 18, 16, 30), 2)
    assert not ws["complete"]
    assert sd.window_flow(obs, utc_ms(2026, 12, 19, 0, 0), utc_ms(2026, 12, 19, 1, 0), 2) == {"values": None, "complete": False}


def test_window_flow_marks_a_4h_bar_no_poll_showed_as_incomplete() -> None:
    recs = taker_polls(utc_ms(2026, 12, 18, 4, 0), utc_ms(2026, 12, 18, 23, 0))
    # The collector was down 11:50-20:10: no poll ever showed the 12:00 bar (the critic's probe: complete=True before).
    gap = [r for r in recs if not utc_ms(2026, 12, 18, 11, 50) <= r["t"] < utc_ms(2026, 12, 18, 20, 10)]
    gap_obs = sd.cg_running_obs(gap, "tk", det.TAKER_FIELDS)
    assert utc_ms(2026, 12, 18, 12, 0) not in gap_obs
    assert not sd.window_flow(gap_obs, utc_ms(2026, 12, 18, 12, 0), utc_ms(2026, 12, 18, 21, 0), 2)["complete"]
    # Polls stop at 15:59: the 12:00 bar is fine at its edge, but the 16:00 bar of the window was never seen.
    obs = sd.cg_running_obs([r for r in recs if r["t"] < utc_ms(2026, 12, 18, 15, 59)], "tk", det.TAKER_FIELDS)
    assert utc_ms(2026, 12, 18, 16, 0) not in obs
    assert not sd.window_flow(obs, utc_ms(2026, 12, 18, 12, 0), utc_ms(2026, 12, 18, 19, 0), 2)["complete"]
    # A bar that opened just before the end and no poll has shown yet counts as 0, not as a hole.
    full = sd.cg_running_obs(taker_polls(utc_ms(2026, 12, 18, 12, 0), utc_ms(2026, 12, 18, 16, 0)), "tk", det.TAKER_FIELDS)
    edge = sd.window_flow(full, utc_ms(2026, 12, 18, 15, 30), utc_ms(2026, 12, 18, 16, 0) + 30_000, 2)
    assert edge["complete"] and edge["values"] == pytest.approx([60.0, 30.0])


def test_minute_taker_delta_lags_by_the_poll_offset_and_one_missed_poll_gives_none() -> None:
    t0 = utc_ms(2026, 12, 18, 12, 0)  # a 4h bar open
    rate = [0.0, 10.0, 0.0, 40.0, 4.0, 8.0, 0.0, 0.0, 0.0, 0.0]  # buy USD traded evenly within minute k

    def total(x: int) -> float:
        return sum(r * min(max((x - t0 - k * MIN) / MIN, 0.0), 1.0) for k, r in enumerate(rate))

    polls = [t0 + k * MIN + 15_000 for k in range(len(rate))]  # coinglass_live.py polls at about :15

    def recs(ts: list[int]) -> list[dict]:
        rows = lambda t: [{"time": t0, "aggregated_buy_volume_usd": total(t), "aggregated_sell_volume_usd": 0.0}]  # noqa: E731
        return [{"t": t, "k": "tk", "rows": rows(t)} for t in ts]

    obs = sd.cg_running_obs(recs(polls), "tk", det.TAKER_FIELDS)
    # Row of minute j = polls at j-1 :15 and j :15 = 3/4 of minute j-1 plus 1/4 of minute j (lookahead-free).
    assert det.minute_taker_delta(obs, t0 + 2 * MIN) == pytest.approx(0.75 * 10 + 0.25 * 0)
    assert det.minute_taker_delta(obs, t0 + 4 * MIN) == pytest.approx(0.75 * 40 + 0.25 * 4)
    assert det.minute_taker_delta(obs, t0) == pytest.approx(0.25 * 0)
    holed = sd.cg_running_obs(recs([p for p in polls if p != t0 + 5 * MIN + 15_000]), "tk", det.TAKER_FIELDS)
    assert det.minute_taker_delta(holed, t0 + 4 * MIN) == pytest.approx(0.75 * 40 + 0.25 * 4)
    # Without the 5:15 poll, rows 5 and 6 would glue two minutes together: they are None instead.
    assert det.minute_taker_delta(holed, t0 + 5 * MIN) is None and det.minute_taker_delta(holed, t0 + 6 * MIN) is None
    assert det.minute_taker_delta(holed, t0 + 7 * MIN) == pytest.approx(0.0)


# ---------------------------------------------------------------- book, block


def test_book_band_drops_minutes_where_the_book_is_cut() -> None:
    t, b, a = sd.book_band([60, 120], [5.0, 6.0], [4.0, 3.0], [0.006, 0.006], [0.006, 0.004], 0.005)
    assert t.tolist() == [60_000, 120_000]
    assert b[0] == 5.0 and math.isnan(b[1]) and math.isnan(a[1])


def kl(t: int, o: float, h: float, lo: float, c: float, v: float, tb: float) -> list:
    return [t, str(o), str(h), str(lo), str(c), str(v), t + MIN - 1, "0", 1, str(tb), "0", "0"]


def test_kline_and_trade_block() -> None:
    t0 = CK.block_start
    k = sd.parse_klines(
        [kl(t0, 100, 105, 95, 101, 10, 7), kl(t0 + MIN, 101, 104, 101, 102, 30, 10), ["bad"], kl(t0 + 2 * MIN, 1, 1, 1, 1, 5, 9)]
    )
    assert k["t"].tolist() == [t0, t0 + MIN]  # malformed row and taker-buy > volume dropped
    b = sd.kline_block(k, t0, t0 + 2 * MIN, tick=1.0)
    assert (b["high"], b["low"], b["minutes"]) == (105.0, 95.0, 2)
    assert b["delta"] == pytest.approx((14 - 10) + (20 - 30))
    # Levels 101..104 hold 10/11 + 30/4 each, the rest 10/11: the first of the tied top levels, mid 101.5.
    assert b["poc"] == 101.5
    assert sd.kline_block(k, t0 + 5 * MIN, t0 + 6 * MIN) is None
    trades = {
        "ts_ms": np.array([t0 + 1, t0 + 2, t0 + 3, t0 + 4, CK.pre_open]),
        "price": np.array([44001.0, 44005.0, 44015.0, 43990.0, 50000.0]),
        "qty": np.array([1.0, 2.0, 0.5, 0.2, 99.0]),
        "is_buyer_maker": np.array([False, True, False, True, False]),
    }
    tb = sd.trade_block(trades, t0, CK.pre_open)
    assert tb["poc"] == 44005.0 and tb["high"] == 44015.0 and tb["low"] == 43990.0 and tb["trades"] == 4
    assert tb["delta"] == pytest.approx(1.0 - 2.0 + 0.5 - 0.2)


def session_rows(dump: bool = True) -> list[list]:
    """1m bars 08:30-16:00 ET: block 99.5..100.5; at 09:30 a dump to 99.0 on 8 sold, 09:31 to 98.8 on 5 sold, then
    back inside the block."""
    rows = []
    for t in range(CK.block_start, CK.evening, MIN):
        m = (t - CK.open_at) // MIN
        if t < CK.open_at or not dump:
            rows.append(kl(t, 100, 100.5, 99.5, 100, 2, 1))
        elif m == 0:
            rows.append(kl(t, 100, 100.2, 99.0, 99.2, 10, 2))
        elif m == 1:
            rows.append(kl(t, 99.2, 99.4, 98.8, 99.1, 6, 1))
        else:
            rows.append(kl(t, 99.7, 99.9, 99.0, 99.8, 2, 1))
    return rows


def test_dump_and_absorption_states() -> None:
    k = sd.parse_klines(session_rows())
    side, idx = sd.find_dump(k, CK, 100.5, 99.5)
    assert side == "down" and k["t"][idx] == CK.open_at
    rows = sd.absorption_minutes(k, idx, CK.open_at + 6 * MIN, side, 100.5, 99.5, CK.open_at)
    assert [r["state"] for r in rows] == ["push", "weakening", "holding", "holding", "absorbed", "absorbed"]
    assert rows[1]["against"] == 5.0 and rows[0]["against"] == 8.0
    assert rows[1]["cvd"] == pytest.approx((4 - 10) + (2 - 6))
    s = sd.session_summary(rows, side, 100.5, 99.5)
    assert s["ext"] == 98.8 and s["first_absorbed_ms"] == CK.open_at + 4 * MIN
    assert s["depth_pct"] == pytest.approx((99.5 - 98.8) / 99.5)
    assert sd.find_dump(sd.parse_klines(session_rows(dump=False)), CK, 100.5, 99.5) == (None, None)
    both = sd.parse_klines([kl(CK.open_at, 100, 101, 99, 100, 1, 0.5)])
    assert sd.find_dump(both, CK, 100.5, 99.5)[0] == "both"
    with pytest.raises(ValueError):
        sd.absorption_minutes(k, idx, CK.session_end, "both", 100.5, 99.5, CK.open_at)


def test_walls_summary_window_and_top() -> None:
    asof = CK.pre_open
    ev = [
        ("binance", "bid", 44000.0, 10.0, "consumed", asof - 1000),
        ("binance", "bid", 43000.0, 30.0, "withdrawn", asof - 2000),
        ("binance", "ask", 45000.0, 5.0, "pulled_near", asof - 3000),
        ("binance", "ask", 46000.0, 50.0, "consumed", asof),  # closed at asof: not known yet
        ("bybit", "bid", 1.0, 1e6, "consumed", asof - 1000),  # venue not counted
        ("binanceusdm", "ask", 45000.0, 1.0, "consumed", asof - sd.DAY_MS - 1),  # too old
    ]
    w = sd.walls_summary(ev, asof=asof)
    assert w["binance_consumed_bid"] == 1 and w["binance_pulled_ask"] == 1 and w["binance_consumed_ask"] == 0
    assert w["binance_top_bid_price"] == 43000.0 and w["binance_top_bid_reason"] == "withdrawn"
    assert w["binanceusdm_consumed_ask"] == 0 and w["binanceusdm_top_ask_price"] is None


def test_post_text_with_values_and_nulls() -> None:
    phases = {
        "pre_open": {"asof": CK.pre_open, "factors": {"price": 44203.0, "block_poc": 43945.0, "cg_spot_r1_imb_1d": 0.015}, "missing": {}},
        "session": {
            "asof": CK.session_end,
            "factors": {
                "dump_side": "down",
                "dump_ms": CK.open_at,
                "dump_ext": 98.8,
                "dump_depth_pct": 0.007,
                "final_state": "absorbed",
                "first_absorbed_ms": CK.open_at + 4 * MIN,
                "price": 99.8,
            },
            "missing": {},
        },
        "evening": {"asof": CK.evening, "factors": {}, "missing": {"cg_spot_r1": "no CoinGlass live file"}},
    }
    text = sd.post_text(DAY.isoformat(), phases)
    assert "винос вниз о 15:30 UTC+1 / 09:30 NY" in text
    assert "поглинання з 15:34 UTC+1" in text
    assert "+0.015" in text and "44 203" in text
    assert "Без даних: cg_spot_r1: no CoinGlass live file" in text
    assert "не сигнал" in text


# ---------------------------------------------------------------- the script


class FakeSpot:
    """1m bars from ``rows``; REST aggTrades from ``trades`` (columns), else ``agg_err`` (by default a failure, so a
    test without trades takes the 1m-bar POC as before slice 3)."""

    def __init__(
        self,
        rows: list[list] | None = None,
        err: ProviderError | None = None,
        trades: dict | None = None,
        agg_err: BaseException | None = None,
    ) -> None:
        self.rows, self.err, self.trades = rows or [], err, trades
        self.agg_err = agg_err or ProviderError("binance_spot", "backend_error", "HTTP 503: down")
        self.agg_calls: list[tuple[int, int]] = []

    async def klines_range(self, symbol: str, interval: str, start: int, end: int, *, max_pages: int = 2) -> SimpleNamespace:
        if self.err:
            raise self.err
        return SimpleNamespace(data={"rows": [r for r in self.rows if start <= r[0] < end], "complete": True})

    async def agg_trades_range(self, symbol: str, start: int, end: int) -> SimpleNamespace:
        self.agg_calls.append((start, end))
        if self.trades is None:
            raise self.agg_err
        m = (self.trades["ts_ms"] >= start) & (self.trades["ts_ms"] < end)
        return SimpleNamespace(data={c: v[m] for c, v in self.trades.items()})


class FakeAgg:
    def __init__(self, err: ProviderError | None = None) -> None:
        self.err = err

    async def windows(self, market: str, symbol: str, windows: list) -> SimpleNamespace:
        if self.err:
            raise self.err
        a, z = windows[0]
        ts = np.arange(a, z, 10_000, dtype=np.int64)
        price = np.where((ts // 10_000) % 3 == 0, 99.6, 100.2)
        return SimpleNamespace(
            data=[
                {
                    "start_ms": a,
                    "end_ms": z,
                    "ts_ms": ts,
                    "price": price,
                    "qty": np.ones(ts.size),
                    "is_buyer_maker": (ts // 10_000) % 2 == 0,
                }
            ]
        )


def every_factor_is_null_or_static(phases: dict) -> list[str]:
    return [f"{p}.{k}" for p, rec in phases.items() for k, v in rec["factors"].items() if v is not None]


def test_provider_failure_and_missing_inputs_give_nulls_with_reasons(tmp_path: Path) -> None:
    rt = SimpleNamespace(
        binance_spot=FakeSpot(err=ProviderError("binance_spot", "rate_limited", "429")),
        binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable", "404")),
    )
    now = CK.evening + sd.HOUR_MS
    phases, minutes = asyncio.run(det.collect(DAY, det.PHASES, now, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert every_factor_is_null_or_static(phases) == []
    assert minutes == []
    pre = phases["pre_open"]["missing"]
    assert "rate_limited" in pre["price"] and "data_unavailable" in pre["block"]
    assert "no CoinGlass live file" in pre["cg_spot_r1"] and "store missing" in pre["book_binance"] and "store missing" in pre["walls_24h"]
    assert "rate_limited" in phases["session"]["missing"]["dump"]
    det.write_tables(tmp_path / "t", DAY, phases, minutes)
    with (tmp_path / "t" / "factors.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["phase"] for r in rows] == list(det.PHASES)
    assert rows[0]["block_poc"] == "" and "data_unavailable" in rows[0]["missing"]
    assert "Без даних" in sd.post_text(DAY.isoformat(), phases)


def make_store(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE book_depth_minute (venue TEXT, symbol TEXT, ts INTEGER, mid REAL, spread REAL, bid_05 REAL, bid_1 REAL, bid_2 REAL,"
        " ask_05 REAL, ask_1 REAL, ask_2 REAL, bid_view REAL, ask_view REAL, walls_bid INTEGER, walls_ask INTEGER, gaps INTEGER, short_walls INTEGER)"
    )
    con.execute(
        "CREATE TABLE book_wall_event (id INTEGER PRIMARY KEY, venue TEXT, symbol TEXT, side TEXT, price REAL, open_ms INTEGER, close_ms INTEGER,"
        " size_open REAL, size_max REAL, size_end REAL, threshold REAL, dist_open REAL, dist_min REAL, dist_close REAL, mid_close REAL,"
        " traded REAL, reason TEXT, gaps INTEGER)"
    )
    for ts in range(CK.pre_open // 1000 - 400 * 60, CK.evening // 1000, 60):
        con.execute(
            "INSERT INTO book_depth_minute VALUES ('binance', 'BTCUSDT', ?, 100, 0, 30, 30, 30, 10, 10, 10, 0.006, 0.006, 2, 1, 0, 0)",
            (ts,),
        )
    con.execute(
        "INSERT INTO book_wall_event (venue, symbol, side, price, open_ms, close_ms, size_open, size_max, size_end, threshold, dist_open,"
        " dist_min, dist_close, mid_close, traded, reason, gaps) VALUES ('binance', 'BTCUSDT', 'bid', 99, ?, ?, 20, 25, 0, 10, 0.01, 0.0,"
        " 0.0, 99, 25, 'consumed', 0)",
        (CK.pre_open - 3 * sd.HOUR_MS, CK.pre_open - 2 * sd.HOUR_MS),
    )
    con.commit()
    con.close()


def make_coinglass(root: Path) -> None:
    root.mkdir()
    start, end = utc_ms(2026, 12, 18, 0, 0), utc_ms(2026, 12, 18, 22, 0)
    lines = []
    for key in det.CG_DEPTH.values():
        lines += [depth_rec(t, key, 60.0, 40.0) for t in range(start + 700, end, MIN)]
    for key in det.CG_TAKER.values():
        lines += [{**r, "k": key} for r in taker_polls(start, end)]
    for r in taker_polls(start, end, rate=1.0):
        rows = [
            {"time": x["time"], "aggregated_long_liquidation_usd": x["aggregated_buy_volume_usd"], "aggregated_short_liquidation_usd": 0.0}
            for x in r["rows"]
        ]
        lines.append({"t": r["t"], "k": det.CG_LIQ, "rows": rows})
    (root / "2026-12-18.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines) + "{broken\n")


def test_collect_happy_path_and_rerun_replaces_rows(tmp_path: Path) -> None:
    make_store(tmp_path / "s.sqlite")
    make_coinglass(tmp_path / "cg")
    # The perp too: a backfill whose perp bars failed would leave the minutes alone (review 2026-12-20 slice 4, item 1).
    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows()), binance_aggtrades=FakeAgg(), binance_futures=FakeFutures(shifted(session_rows(), 10))
    )
    now = CK.evening + sd.HOUR_MS
    phases, minutes = asyncio.run(det.collect(DAY, det.PHASES, now, rt, tmp_path / "s.sqlite", tmp_path / "cg"))
    pre, ses, eve = (phases[p]["factors"] for p in det.PHASES)
    assert pre["price"] == 100.0 and pre["block_source"] == "aggtrades_spot" and pre["block_high"] == 100.2
    assert pre["cg_spot_r1_imb_1d"] == pytest.approx(0.2) and pre["cg_spot_r1_imb_3d"] is None  # 865 polls < 1080
    assert "cg_spot_r1_3d" in phases["pre_open"]["missing"]
    assert pre["book_binance_05_imb_1d"] == pytest.approx(0.5) and pre["book_binance_05_delta_btc_1d"] == pytest.approx(20.0)
    # Slice 3 (BACKLOG (д)): the +-1 % band and the USD-M depth bands are gone, the USD-M open walls stay.
    assert not [k for k in pre if k.startswith(("book_binance_1_", "book_binanceusdm_"))]
    assert "walls_binanceusdm_open_bid" in pre and "walls_binanceusdm_open" in phases["pre_open"]["missing"]
    assert (pre["walls_binance_open_bid"], pre["walls_binance_open_ask"]) == (2, 1)
    assert pre["walls_binance_consumed_bid"] == 1 and pre["walls_binance_top_bid_price"] == 99.0
    assert pre["cg_taker_spot_delta_usd_60m"] == pytest.approx(60.0) and pre["cg_taker_spot_buy_share_60m"] == pytest.approx(2 / 3)
    assert pre["cg_liq_long_usd_60m"] == pytest.approx(60.0) and pre["cg_liq_short_usd_60m"] == 0.0
    # The 24 h window reaches 17.12, which has no CoinGlass file: its 4h bars are holes, not zero flow.
    assert pre["cg_liq_long_usd_24h"] is None and pre["cg_liq_short_usd_24h"] is None
    assert "cg_liq_24h" in phases["pre_open"]["missing"]
    assert eve["cg_liq_long_usd_24h"] is None  # evening 21:00: the 24 h window still starts on 17.12
    assert ses["dump_side"] == "down" and ses["final_state"] == "absorbed" and ses["first_absorbed_ms"] == CK.open_at + 4 * MIN
    assert len(minutes) == 90 and minutes[0]["cg_taker_spot_delta_usd"] == pytest.approx(1.0)
    assert eve["price"] == 99.8 and eve["change_from_open"] == pytest.approx(99.8 / 100 - 1)
    for _ in range(2):  # a rerun of the same date replaces its rows
        det.write_tables(tmp_path / "t", DAY, phases, minutes)
    with (tmp_path / "t" / "factors.csv").open() as fh:
        assert len(list(csv.DictReader(fh))) == 3
    with (tmp_path / "t" / "minutes.csv").open() as fh:
        mrows = list(csv.DictReader(fh))
    assert len(mrows) == 90 and mrows[4]["state"] == "absorbed" and mrows[0]["new_ext"] == "1"
    # A live rerun without a dump clears the day (a backfill without one keeps it: see the test below on review item 1).
    det.write_tables(tmp_path / "t", DAY, {"session": {**phases["session"], "run_kind": "live"}}, [])
    with (tmp_path / "t" / "minutes.csv").open() as fh:
        assert list(csv.DictReader(fh)) == []


def test_coinglass_file_with_non_utf8_bytes_keeps_the_good_lines(tmp_path: Path) -> None:
    root = tmp_path / "cg"
    root.mkdir()
    t = utc_ms(2026, 12, 18, 12, 0)
    good = [json.dumps({"t": t + i * MIN, "k": "x", "rows": []}).encode() + b"\n" for i in range(3)]
    (root / "2026-12-18.jsonl").write_bytes(good[0] + b"\xff\xfe garbage\n" + good[1] + b'{"t": 1, "k": "\xff"}\n' + good[2])
    recs, why = det.CoinGlass(root).records(t, t + sd.HOUR_MS)
    assert why is None and [r["t"] for r in recs] == [t, t + MIN, t + 2 * MIN]


def test_write_tables_writes_minutes_before_factors_and_tags_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_store(tmp_path / "s.sqlite")
    make_coinglass(tmp_path / "cg")
    # The perp too: a backfill whose perp bars failed would leave the minutes alone (review 2026-12-20 slice 4, item 1).
    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows()), binance_aggtrades=FakeAgg(), binance_futures=FakeFutures(shifted(session_rows(), 10))
    )
    now = CK.evening + sd.HOUR_MS
    phases, minutes = asyncio.run(det.collect(DAY, ["session"], now, rt, tmp_path / "s.sqlite", tmp_path / "cg"))
    table = tmp_path / "t"
    # Both runs in the same wall-clock second and with the same --now (the critic's probe: one run_utc for both).
    wall = utc_ms(2026, 12, 19, 10, 2, 5) / 1000 + 0.25
    monkeypatch.setattr(det.time, "time", lambda: wall)
    det.write_tables(table, DAY, phases, minutes)

    def read(name: str) -> list[dict]:
        with (table / name).open() as fh:
            return list(csv.DictReader(fh))

    first = read("factors.csv")[0]
    assert first["run_utc"] == "2026-12-19T10:02:05"  # the wall clock with seconds, not --now (2026-12-18 22:00)
    assert {(r["run_utc"], r["run_id"]) for r in read("minutes.csv")} == {(first["run_utc"], first["run_id"])}
    written: list[str] = []
    real = det.cmn.replace_text

    def crash_on_second(path: Path, text: str, **kw: str) -> None:
        written.append(path.name)
        if len(written) == 2:
            raise OSError("disk gone")
        real(path, text, **kw)

    monkeypatch.setattr(det.cmn, "replace_text", crash_on_second)
    with pytest.raises(OSError):
        det.write_tables(table, DAY, phases, minutes)
    assert written == ["minutes.csv", "factors.csv"]
    # The crash left new minutes and the old phase row: run_utc is the same second, run_id shows the mismatch.
    m_ids = {r["run_id"] for r in read("minutes.csv")}
    assert len(m_ids) == 1 and m_ids != {first["run_id"]} and read("factors.csv")[0]["run_id"] == first["run_id"]
    assert len(read("minutes.csv")) == 90  # one write replaced the day: no duplicates, no empty interval


# A table the owner saved from Excel / LibreOffice, or a disk error: the run must still post and keep the old file.
CORRUPT = {
    "non_utf8": lambda hdr: hdr + b"2026-12-17,x\xff\n",
    "extra_field": lambda hdr: hdr + b"2026-12-17,x,extra\n",
    "huge_field": lambda hdr: hdr + b"2026-12-17," + b"x" * 200_000 + b"\n",
    "semicolons": lambda hdr: hdr.replace(b",", b";") + b"2026-12-17;x\n",
}


def offline_args(tmp_path: Path) -> list[str]:
    return [
        "--date",
        "2026-12-18",
        "--no-net",
        "--now",
        "2026-12-18T22:00:00+00:00",
        "--db",
        str(tmp_path / "none.sqlite"),
        "--coinglass-dir",
        str(tmp_path / "cg"),
        "--table-dir",
        str(tmp_path / "t"),
        "--out",
        str(tmp_path / "post.txt"),
    ]


@pytest.mark.parametrize("name", ["factors.csv", "minutes.csv"])
@pytest.mark.parametrize("variant", sorted(CORRUPT))
def test_main_moves_a_corrupted_table_aside_and_still_posts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, variant: str
) -> None:
    table = tmp_path / "t"
    table.mkdir()
    bad = CORRUPT[variant](b"date,phase\n" if name == "factors.csv" else b"date,t_utc\n")
    (table / name).write_bytes(bad)
    assert det.main(offline_args(tmp_path)) == 0
    assert "Без даних" in (tmp_path / "post.txt").read_text()
    moved = list(table.glob(f"{name}.corrupt-*"))
    assert len(moved) == 1 and moved[0].read_bytes() == bad  # renamed, never deleted
    assert "unreadable" in capsys.readouterr().err
    with (table / "factors.csv").open() as fh:
        assert [r["phase"] for r in csv.DictReader(fh)] == list(det.PHASES)


def test_main_posts_first_and_returns_1_when_the_tables_cannot_be_written(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "t").write_text("a file where the table directory should be")
    assert det.main(offline_args(tmp_path)) == 1
    assert "Без даних" in (tmp_path / "post.txt").read_text()
    out = capsys.readouterr()
    assert "Без даних" in out.out and "tables not written" in out.err


def test_calendar_2027_and_years_it_does_not_cover(capsys: pytest.CaptureFixture[str]) -> None:
    for d in (date(2027, 1, 1), date(2027, 3, 26), date(2027, 6, 18), date(2027, 7, 5), date(2027, 11, 25), date(2027, 12, 24)):
        assert not sd.is_nyse_day(d), d
    assert sd.is_nyse_day(date(2027, 1, 4)) and sd.is_nyse_day(date(2027, 11, 26))
    assert sd.session_clock(date(2027, 11, 26)).evening == utc_ms(2027, 11, 26, 18, 0)  # 13:00 ET early close
    assert sd.session_clock(date(2027, 12, 23)).evening == utc_ms(2027, 12, 23, 21, 0)  # no early close in 2027
    # 2028 (slice 5): 1 January is a Saturday and is not observed, so Friday 31.12.2027 trades; early closes 3.07, 24.11.
    assert sd.is_nyse_day(date(2027, 12, 31)) and sd.is_nyse_day(date(2028, 1, 3)) and sd.calendar_covers(date(2028, 12, 29))
    for d in (date(2028, 1, 17), date(2028, 4, 14), date(2028, 6, 19), date(2028, 7, 4), date(2028, 11, 23), date(2028, 12, 25)):
        assert not sd.is_nyse_day(d), d
    assert sd.session_clock(date(2028, 7, 3)).evening == utc_ms(2028, 7, 3, 17, 0)  # 13:00 EDT
    assert sd.session_clock(date(2028, 11, 24)).evening == utc_ms(2028, 11, 24, 18, 0)  # 13:00 EST
    assert det.previous_session(date(2028, 1, 3)) == date(2027, 12, 31)
    assert not sd.calendar_covers(date(2029, 1, 2)) and not sd.is_nyse_day(date(2029, 1, 2))
    assert det.main(["--date", "2029-01-02", "--no-net"]) == 0
    assert "календар NYSE не покриває 2029" in capsys.readouterr().out


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-th ``weekday`` (Mon=0) of the month; n=-1 is the last."""
    if n > 0:
        d = date(year, month, 1)
        return d + timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))
    d = date(year, month + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    return date(year, month, (h + l_ - 7 * m + 114) % 31 + 1)


def nyse_rules(year: int) -> tuple[set[date], set[date]]:
    """(holidays, early closes) of a year by the NYSE rules: a fixed-date holiday on a Saturday moves to Friday and on a
    Sunday to Monday, except New Year's Day on a Saturday (not moved: NYSE rule 7.2); early closes 13:00 ET on the day
    after Thanksgiving and on 3 July / 24 December when they are weekdays and not holidays."""

    def observed(d: date) -> date:
        return d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d

    hol = {
        nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        nth_weekday(year, 2, 0, 3),  # Washington's Birthday
        easter(year) - timedelta(days=2),  # Good Friday
        nth_weekday(year, 5, 0, -1),  # Memorial Day
        observed(date(year, 6, 19)),
        observed(date(year, 7, 4)),
        nth_weekday(year, 9, 0, 1),  # Labor Day
        nth_weekday(year, 11, 3, 4),  # Thanksgiving
        observed(date(year, 12, 25)),
    }
    if date(year, 1, 1).weekday() != 5:
        hol.add(observed(date(year, 1, 1)))
    early = {nth_weekday(year, 11, 3, 4) + timedelta(days=1)}
    early |= {d for d in (date(year, 7, 3), date(year, 12, 24)) if d.weekday() < 5 and d not in hol}
    return hol, early


@pytest.mark.parametrize("year", sd.CALENDAR_YEARS)
def test_calendar_matches_the_nyse_rules(year: int) -> None:
    assert (easter(2026), easter(2027), easter(2028)) == (date(2026, 4, 5), date(2027, 3, 28), date(2028, 4, 16))  # the algorithm
    hol, early = nyse_rules(year)
    assert {d for d in sd.HOLIDAYS if d.year == year} == hol
    assert {d for d in sd.EARLY_CLOSES if d.year == year} == early
    assert all(d.weekday() < 5 for d in hol | early)


def test_post_text_shows_a_dash_for_null_walls() -> None:
    walls = {f"walls_{v}_{k}_{s}": None for v in sd.WALL_VENUES for k in ("consumed", "pulled") for s in ("bid", "ask")}
    text = sd.post_text(DAY.isoformat(), {"pre_open": {"asof": CK.pre_open, "factors": walls, "missing": {"walls_24h": "store missing"}}})
    assert "None" not in text and "з'їдено біди·аски: —·— / —·—; знято біля ціни: —·— / —·—." in text
    walls["walls_binance_consumed_bid"] = 3
    assert "з'їдено біди·аски: 3·— / —·—" in sd.post_text(
        DAY.isoformat(), {"pre_open": {"asof": CK.pre_open, "factors": walls, "missing": {}}}
    )


def test_live_day_without_aggtrades_archive_uses_1m_bars_for_the_poc(tmp_path: Path) -> None:
    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows()),
        binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable", "day not published")),
    )
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.pre_open + MIN, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    f, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    assert f["block_source"] == "klines_1m" and (f["block_high"], f["block_low"]) == (100.5, 99.5)
    assert f["block_poc"] is not None and "POC approximated from 1m bars" in miss["block_poc_aggtrades"]
    assert "data_unavailable" in miss["block_poc_aggtrades"]


def test_main_skips_weekends_and_future_and_runs_offline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert det.main(["--date", "2026-12-19", "--table-dir", str(tmp_path / "t")]) == 0
    assert "not an NYSE trading day" in capsys.readouterr().out
    assert det.main(["--date", "2026-12-18", "--now", "2026-12-18T14:00:00+00:00", "--table-dir", str(tmp_path / "t")]) == 0
    assert "not reached yet" in capsys.readouterr().out
    assert not (tmp_path / "t").exists()
    args = ["--date", "2026-12-18", "--phase", "pre_open", "--no-net", "--now", "2026-12-18T15:00:00+00:00"]
    args += [
        "--db",
        str(tmp_path / "none.sqlite"),
        "--coinglass-dir",
        str(tmp_path / "cg"),
        "--table-dir",
        str(tmp_path / "t"),
        "--out",
        str(tmp_path / "post.txt"),
    ]
    assert det.main(args) == 0
    assert "network off" in (tmp_path / "post.txt").read_text()
    with (tmp_path / "t" / "factors.csv").open() as fh:
        assert [r["phase"] for r in csv.DictReader(fh)] == ["pre_open"]


# ---------------------------------------------------------------- slice 2


def lookahead_rows() -> list[list]:
    """BTC-like 1m bars 08:30-16:00 ET. Before 09:25: 20 bars over 44000-44040 (volume 1, delta 0), then 35 bars over
    44101-44109 (volume 3, delta +1), the 09:24 bar closing at 44107. From 09:25 on: another market (50000+, volume
    1000), which a pre_open value must never see."""
    rows = []
    for t in range(CK.block_start, CK.evening, MIN):
        m = (t - CK.block_start) // MIN
        if t >= CK.pre_open:
            rows.append(kl(t, 50005, 50009, 50001, 50005, 1000, 900))
        elif m < 20:
            rows.append(kl(t, 44010, 44040, 44000, 44020, 1, 0.5))
        else:
            rows.append(kl(t, 44105, 44109, 44101, 44107 if t == CK.pre_open - MIN else 44105, 3, 2))
    return rows


class LeakySpot(FakeSpot):
    """A provider that ignores the requested end and also returns bars that have not closed yet."""

    async def klines_range(self, symbol: str, interval: str, start: int, end: int, *, max_pages: int = 2) -> SimpleNamespace:
        return SimpleNamespace(data={"rows": self.rows, "complete": True})


@pytest.mark.parametrize(
    ("spot", "phases", "now"),
    [
        (FakeSpot, list(det.PHASES), CK.evening + sd.HOUR_MS),  # a backfill: the fetch reaches the close
        (LeakySpot, ["pre_open"], CK.pre_open + 30_000),  # live, the provider hands out the open bar and the future
    ],
)
def test_pre_open_never_sees_bars_after_its_asof(tmp_path: Path, spot: type[FakeSpot], phases: list[str], now: int) -> None:
    rows = lookahead_rows()
    full = sd.parse_klines(rows)
    assert sd.kline_block(full, CK.block_start, CK.pre_open + MIN)["poc"] == 50005.0  # the 09:25 bar would take the POC
    rt = SimpleNamespace(binance_spot=spot(rows), binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable")))
    recs, _ = asyncio.run(det.collect(DAY, phases, now, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    f = recs["pre_open"]["factors"]
    assert f["block_source"] == "klines_1m" and f["price"] == 44107.0
    assert (f["block_high"], f["block_low"]) == (44109.0, 44000.0)
    assert f["block_poc"] == 44105.0  # 35 x 3 in the 44100 level against 20 x 0.2 per level of 44000-44040
    assert f["block_volume_btc"] == pytest.approx(125.0) and f["block_delta_btc"] == pytest.approx(35.0)


def test_closed_klines_and_price_at_ignore_the_open_bar() -> None:
    k = sd.parse_klines(
        [kl(CK.pre_open - 2 * MIN, 1, 2, 1, 1.5, 1, 0), kl(CK.pre_open - MIN, 1, 2, 1, 1.7, 1, 0), kl(CK.pre_open, 9, 9, 9, 9, 1, 0)]
    )
    assert sd.closed_klines(k, CK.pre_open + 59_999)["t"].tolist() == [CK.pre_open - 2 * MIN, CK.pre_open - MIN]
    assert sd.price_at(k, CK.pre_open) == 1.7 and sd.price_at(k, CK.pre_open + 59_999) == 1.7
    assert sd.price_at(k, CK.pre_open + MIN) == 9.0


def test_fetch_trades_with_empty_data_gives_a_reason() -> None:
    class Empty:
        async def windows(self, market: str, symbol: str, windows: list) -> SimpleNamespace:
            return SimpleNamespace(data=[])

    rt = SimpleNamespace(binance_aggtrades=Empty(), binance_spot=FakeSpot())
    trades, why, source = asyncio.run(det.fetch_trades(rt, CK.block_start, CK.pre_open))
    assert trades is None and source is None and why is not None and "archive: IndexError" in why and "REST: backend_error" in why


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_coinglass_dir_comes_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert det.DEFAULT_CG == Path("/home/tradedesk/private/data/coinglass/live")  # the collector's, not Path.home()
    monkeypatch.setenv(det.CG_ENV, str(tmp_path / "cg_env"))
    args = [a for a in offline_args(tmp_path) if a not in ("--coinglass-dir", str(tmp_path / "cg"))]
    assert det.main(args) == 0
    assert f"no CoinGlass live file in {tmp_path / 'cg_env'}" in read_csv(tmp_path / "t" / "factors.csv")[0]["missing"]


def test_backfill_keeps_the_live_row_and_old_tables_are_kept(tmp_path: Path) -> None:
    table = tmp_path / "t"
    table.mkdir()
    # A slice-1 table (no run_kind column) saved from Excel as "CSV UTF-8", i.e. with a BOM.
    (table / "factors.csv").write_bytes("﻿date,phase,asof_utc,price\n2026-12-17,pre_open,2026-12-17T14:25,43000.0\n".encode())
    rows = session_rows()
    live = SimpleNamespace(
        binance_spot=FakeSpot(rows), binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable"))
    )
    recs, m = asyncio.run(det.collect(DAY, ["pre_open"], CK.pre_open + MIN, live, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert recs["pre_open"]["run_kind"] == "live"
    det.write_tables(table, DAY, recs, m)
    back = SimpleNamespace(binance_spot=FakeSpot(rows), binance_aggtrades=FakeAgg())
    for _ in range(2):  # a repeated backfill replaces its own row only
        recs, m = asyncio.run(det.collect(DAY, ["pre_open"], CK.evening + 12 * sd.HOUR_MS, back, tmp_path / "none.sqlite", tmp_path / "cg"))
        assert recs["pre_open"]["run_kind"] == "backfill"
        det.write_tables(table, DAY, recs, m)
    assert not list(table.glob("*.corrupt-*"))
    got = {(r["date"], r["run_kind"]): r for r in read_csv(table / "factors.csv")}
    assert set(got) == {("2026-12-17", ""), ("2026-12-18", "live"), ("2026-12-18", "backfill")}
    assert got[("2026-12-17", "")]["price"] == "43000.0"
    assert got[("2026-12-18", "live")]["block_source"] == "klines_1m"
    assert got[("2026-12-18", "backfill")]["block_source"] == "aggtrades_spot"
    assert not (table / "factors.csv").read_bytes().startswith(b"\xef\xbb\xbf")


@pytest.mark.parametrize("backfill_rows", [None, session_rows(dump=False)], ids=["candles_failed", "no_dump"])
def test_backfill_without_minute_rows_keeps_the_live_minutes(tmp_path: Path, backfill_rows: list[list] | None) -> None:
    """Review 2026-12-20 item 1: the morning backfill must not erase the live session's minute rows when it has none."""
    table = tmp_path / "t"
    no_trades = FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable"))
    live = SimpleNamespace(binance_spot=FakeSpot(session_rows()), binance_aggtrades=no_trades)
    recs, m = asyncio.run(det.collect(DAY, ["session"], CK.session_end + MIN, live, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert recs["session"]["run_kind"] == "live" and len(m) > 3
    det.write_tables(table, DAY, recs, m[:3])
    assert len(read_csv(table / "minutes.csv")) == 3
    spot = FakeSpot(err=ProviderError("binance_spot", "rate_limited", "429")) if backfill_rows is None else FakeSpot(backfill_rows)
    back = SimpleNamespace(binance_spot=spot, binance_aggtrades=no_trades)
    recs, m = asyncio.run(det.collect(DAY, ["session"], CK.evening + 12 * sd.HOUR_MS, back, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert recs["session"]["run_kind"] == "backfill" and m == []
    det.write_tables(table, DAY, recs, m)
    assert len(read_csv(table / "minutes.csv")) == 3
    assert {r["run_kind"] for r in read_csv(table / "factors.csv")} == {"live", "backfill"}


def test_live_flag_skips_a_late_phase_and_previous_finds_the_last_session(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def args(*extra: str) -> list[str]:
        base = [a for a in offline_args(tmp_path) if a not in ("--date", "2026-12-18", "--now", "2026-12-18T22:00:00+00:00")]
        return [*base, *extra]

    # 24.12.2026 closes at 13:00 ET: the 16:05 evening timer is 3 h late and writes nothing, the 13:05 one runs live.
    assert det.main(args("--date", "2026-12-24", "--phase", "evening", "--live", "--now", "2026-12-24T21:05:00+00:00")) == 0
    assert "skipped (--live" in capsys.readouterr().out and not (tmp_path / "t").exists()
    assert det.main(args("--date", "2026-12-24", "--phase", "evening", "--live", "--now", "2026-12-24T18:05:00+00:00")) == 0
    assert [(r["phase"], r["run_kind"]) for r in read_csv(tmp_path / "t" / "factors.csv")] == [("evening", "live")]
    assert det.previous_session(date(2026, 12, 28)) == date(2026, 12, 24)  # 25.12 holiday, then the weekend
    assert det.previous_session(date(2026, 12, 21)) == DAY
    assert det.previous_session(date(2026, 1, 2)) is None  # 2025 is outside the calendar
    # Monday 21.12 08:00 ET: the backfill takes Friday 18.12, every phase, as backfill rows.
    assert det.main(args("--previous", "--now", "2026-12-21T13:00:00+00:00")) == 0
    rows = [r for r in read_csv(tmp_path / "t" / "factors.csv") if r["date"] == "2026-12-18"]
    assert [(r["phase"], r["run_kind"]) for r in rows] == [(p, "backfill") for p in det.PHASES]


@pytest.mark.parametrize("ok", [True, False])
def test_telegram_sends_the_post_to_the_agents_topic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ok: bool) -> None:
    import tg_send

    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(tg_send, "send", lambda text, **kw: sent.append((text, kw)) or ok)
    assert det.main([*offline_args(tmp_path), "--telegram"]) == (0 if ok else 3)
    assert len(sent) == 1 and sent[0][1] == {"topic": "agents", "silent": True}
    assert "Детектор Savage" in sent[0][0] and "Без даних" in sent[0][0]
    assert len(read_csv(tmp_path / "t" / "factors.csv")) == 3  # a failed send still writes the tables


def test_post_text_session_without_a_state_shows_a_dash() -> None:
    f = {"dump_side": "down", "dump_ms": CK.open_at, "dump_ext": None, "dump_depth_pct": None, "final_state": None, "price": None}
    text = sd.post_text(DAY.isoformat(), {"session": {"asof": CK.session_end, "factors": f, "missing": {}}})
    assert "None" not in text and f"стан на {sd.clock_label(CK.session_end)}: —;" in text


# ---------------------------------------------------------------- slice 3


def block_trades() -> dict:
    """aggTrades of the block with a known profile (10 USD levels): 30 taker buys of 2 BTC at 43 945.5, 20 sells of 1 at
    43 962 and 10 sells of 1 at 44 001, so POC = mid of [43 940, 43 950) = 43 945, delta = 60 - 30 = +30 BTC."""
    px = [43945.5] * 30 + [43962.0] * 20 + [44001.0] * 10
    qty = [2.0] * 30 + [1.0] * 30
    ts = np.linspace(CK.block_start, CK.pre_open - 1, len(px)).astype(np.int64)
    return {"ts_ms": ts, "price": np.asarray(px), "qty": np.asarray(qty), "is_buyer_maker": np.asarray([False] * 30 + [True] * 30)}


def test_live_pre_open_takes_the_block_from_rest_when_the_archive_is_not_out(tmp_path: Path) -> None:
    spot = FakeSpot(session_rows(), trades=block_trades())
    rt = SimpleNamespace(
        binance_spot=spot, binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable", "day not published"))
    )
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.pre_open + MIN, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    f, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    assert spot.agg_calls == [(CK.block_start, CK.pre_open)]
    assert f["block_source"] == "aggtrades_spot_rest" and f["block_poc"] == 43945.0
    assert (f["block_low"], f["block_high"], f["block_volume_btc"]) == (43945.5, 44001.0, 90.0)
    assert f["block_delta_btc"] == pytest.approx(30.0) and "block_poc_aggtrades" not in miss and "block" not in miss
    assert "(aggtrades_spot_rest)" in sd.post_text(DAY.isoformat(), phases)
    # The archive, once out, still comes first and REST is not called.
    spot.agg_calls.clear()
    rt.binance_aggtrades = FakeAgg()
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.pre_open + sd.DAY_MS, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert phases["pre_open"]["factors"]["block_source"] == "aggtrades_spot" and spot.agg_calls == []


@pytest.mark.parametrize("agg_err", [ProviderError("binance_spot", "rate_limited", "HTTP 429"), RuntimeError("boom")])
def test_rest_failure_goes_to_missing_and_the_post_still_goes_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agg_err: BaseException
) -> None:
    import tg_send

    import tradedesk.server

    async def aclose() -> None:
        return None

    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows(), agg_err=agg_err),
        binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable", "day not published")),
        aclose=aclose,
    )
    monkeypatch.setattr(tradedesk.server, "build_server", lambda: (None, rt))
    sent: list[str] = []
    monkeypatch.setattr(tg_send, "send", lambda text, **kw: sent.append(text) or True)
    args = ["--date", "2026-12-18", "--phase", "pre_open", "--live", "--telegram", "--now", "2026-12-18T14:26:00+00:00"]
    args += ["--db", str(tmp_path / "none.sqlite"), "--coinglass-dir", str(tmp_path / "cg"), "--table-dir", str(tmp_path / "t")]
    assert det.main(args) == 0
    assert len(sent) == 1 and "(klines_1m)" in sent[0]
    row = read_csv(tmp_path / "t" / "factors.csv")[0]
    assert row["block_source"] == "klines_1m" and row["block_poc"] != "" and row["run_kind"] == "live"
    want = "rate_limited: HTTP 429" if isinstance(agg_err, ProviderError) else "RuntimeError: boom"
    assert f"archive: data_unavailable: day not published; REST: {want}; POC approximated from 1m bars" in row["missing"]


class SlowSpot(FakeSpot):
    """A degraded but live Binance: every REST aggTrades walk answers, only too late."""

    async def agg_trades_range(self, symbol: str, start: int, end: int) -> SimpleNamespace:
        await asyncio.sleep(5)
        return await super().agg_trades_range(symbol, start, end)


def test_a_slow_rest_walk_is_cut_at_its_budget_and_the_post_goes_out_with_the_1m_poc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tg_send

    import tradedesk.server

    async def aclose() -> None:
        return None

    rt = SimpleNamespace(
        binance_spot=SlowSpot(session_rows(), trades=block_trades()),
        binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable", "day not published")),
        aclose=aclose,
    )
    monkeypatch.setattr(det, "REST_BUDGET_S", 0.05)
    monkeypatch.setattr(tradedesk.server, "build_server", lambda: (None, rt))
    sent: list[str] = []
    monkeypatch.setattr(tg_send, "send", lambda text, **kw: sent.append(text) or True)
    args = ["--date", "2026-12-18", "--phase", "pre_open", "--live", "--telegram", "--now", "2026-12-18T14:26:00+00:00"]
    args += ["--db", str(tmp_path / "none.sqlite"), "--coinglass-dir", str(tmp_path / "cg"), "--table-dir", str(tmp_path / "t")]
    t0 = time.monotonic()
    assert det.main(args) == 0
    assert time.monotonic() - t0 < 4  # the 5 s walk was not waited for
    assert len(sent) == 1 and "(klines_1m)" in sent[0]
    row = read_csv(tmp_path / "t" / "factors.csv")[0]
    assert row["block_source"] == "klines_1m" and row["block_poc"] != ""
    assert "REST: TimeoutError: no whole block in 0.05 s; POC approximated from 1m bars" in row["missing"]


# ---------------------------------------------------------------- slice 4: our liquidation stream, the USD-M perp

LIQ_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "savage_liquidations_btc_2026-12-18.json"


def liq_sample() -> list[dict]:
    """103 stored BTC liquidations of 18.12 14:15-14:35 UTC, 10 minutes on each side of 09:25 ET (our store, three
    venues; see the fixture's header)."""
    fx = json.loads(LIQ_FIXTURE.read_text())
    return [dict(zip(fx["columns"], r, strict=True)) for r in fx["rows"]]


LIQ_SELL_USD, LIQ_BUY_USD = 4005.3286, 45549.66814  # the fixture's sums by side before 09:25 ET, from SQL
AFTER_SELL_USD, AFTER_BUY_USD = 13251.570420000002, 818762.7664099999  # and in the 10 minutes after it


def test_stream_liquidations_on_the_stored_sample() -> None:
    asof = CK.pre_open
    assert asof // 1000 == 1797603900  # the sample's middle is the pre-open snapshot
    s = sd.stream_liquidations(liq_sample(), asof - sd.HOUR_MS, asof)  # the 85 rows after asof are not known yet
    assert s["n"] == 18
    assert s["long_usd"] == pytest.approx(LIQ_SELL_USD, rel=1e-12) and s["short_usd"] == pytest.approx(LIQ_BUY_USD, rel=1e-12)
    s = sd.stream_liquidations(liq_sample(), asof, asof + 10 * MIN)
    assert s["n"] == 85 and s["long_usd"] == pytest.approx(AFTER_SELL_USD) and s["short_usd"] == pytest.approx(AFTER_BUY_USD)
    t = asof // 1000 - 60

    def row(
        symbol: str, side: str, usd: float, *, ts: int = t, venue: str = "binanceusdm", qty: float = 1.0, src: str | None = "z"
    ) -> dict:
        return {"ts": ts, "venue": venue, "symbol": symbol, "side": side, "qty": qty, "price": 44000.0, "notional_usd": usd, "qty_src": src}

    extra = [
        row("BTCDOMUSDT", "sell", 5e4),  # an index, not BTC
        row("ETHBTC", "sell", 5e4),
        row("BTCUSDT", "sell", 1e6, ts=asof // 1000),  # at asof: not known yet
        row("BTCUSDT", "sell", 1e6, ts=(asof - sd.HOUR_MS) // 1000 - 1),  # before the window
        row("BTCUSD_PERP", "buy", 440_000.0, qty=10.0),  # COIN-M stored before the 2026-12-05 fix: 10 contracts = 1000 USD
        row("BTCUSDT", "sell", float("nan"), venue="bybit", src=None),  # skipped
        row("BTC-USD-SWAP", "sell", 250.0, venue="okx", src=None),
        row("BTCUSDT", "liquidated", 9e9),  # unknown side
    ]
    s = sd.stream_liquidations(liq_sample() + extra, asof - sd.HOUR_MS, asof)
    assert s["n"] == 20
    assert s["long_usd"] == pytest.approx(LIQ_SELL_USD + 250.0) and s["short_usd"] == pytest.approx(LIQ_BUY_USD + 1000.0)
    btc = ["BTCUSDT", "BTCUSDC", "BTCUSD1", "BTCU", "BTCUSDT_261225", "BTCUSD_270326", "BTCUSD_PERP", "BTC-USDT-SWAP", "BTC-USD-SWAP"]
    assert all(sd.BTC_LIQ_SYMBOL.fullmatch(x) for x in btc)
    assert not any(sd.BTC_LIQ_SYMBOL.fullmatch(x) for x in ("BTCDOMUSDT", "ETHBTC", "WBTCUSDT", "BTCSTUSDT"))


def journal_hours(start_s: int, end_s: int, skip: set[tuple[str, int]] = frozenset()) -> list[tuple[str, int, float]]:
    """A working collector's journal (about 50 s lost per hourly restart), without the ``skip`` (exchange, hour) rows."""
    h0 = start_s // 3600 * 3600
    return [(ex, h, 3565.0) for ex in ("binance", "bybit", "okx") for h in range(h0, end_s, 3600) if (ex, h) not in skip]


def test_stream_link_gaps_names_the_dead_exchange() -> None:
    from tradedesk.analytics.liquidation_feed import link_coverage

    now = CK.pre_open // 1000
    first = dict.fromkeys(("binance", "bybit", "okx"), now - 3 * 86400)

    def cov(hours: list) -> list[dict]:
        return link_coverage(now_ts=now, window_s=86400, exchanges=("binance", "bybit", "okx"), first_hour=first, hours=hours)

    assert sd.stream_link_gaps(cov(journal_hours(now - 2 * 86400, now))) is None
    dead = {("binance", h) for h in range(now // 3600 * 3600 - 4 * 3600, now // 3600 * 3600 - 3600, 3600)}
    why = sd.stream_link_gaps(cov(journal_hours(now - 2 * 86400, now, dead)))
    # 3 dead hours plus 35 s lost in each of the other hours (restarts); Bybit and OKX lose the same 0.2 h, not material.
    assert why == "collector journal: binance no link 3.2 of 23.8 h (3 h in a row)"


def test_merge_minutes_keeps_minutes_of_either_market() -> None:
    spot = [{"t": 2, "state": "push"}, {"t": 3, "state": "holding"}]
    perp = [{"t": 1, "state": "push", "delta": -5.0}, {"t": 3, "state": "absorbed", "delta": 1.0}]
    got = sd.merge_minutes(spot, perp)
    assert [r["t"] for r in got] == [1, 2, 3]
    assert got[0] == {"t": 1, "perp_state": "push", "perp_delta": -5.0}
    assert got[1] == {"t": 2, "state": "push"}
    assert got[2] == {"t": 3, "state": "holding", "perp_state": "absorbed", "perp_delta": 1.0}
    assert sd.merge_minutes([], []) == []


def add_liquidations(
    path: Path, rows: list[dict], *, skip: set[tuple[str, int]] = frozenset(), journal: bool = True, hours: list | None = None
) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE liquidations (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, venue TEXT NOT NULL, symbol TEXT NOT NULL,"
        " side TEXT NOT NULL, qty REAL NOT NULL, price REAL NOT NULL, notional_usd REAL NOT NULL, qty_src TEXT)"
    )
    con.executemany(
        "INSERT INTO liquidations (ts, venue, symbol, side, qty, price, notional_usd, qty_src) VALUES (?,?,?,?,?,?,?,?)",
        [(r["ts"], r["venue"], r["symbol"], r["side"], r["qty"], r["price"], r["notional_usd"], r["qty_src"]) for r in rows],
    )
    if journal:
        con.execute(
            "CREATE TABLE liquidation_stream_hour (exchange TEXT NOT NULL, hour_ts INTEGER NOT NULL, connected_s REAL NOT NULL DEFAULT 0,"
            " frames INTEGER NOT NULL DEFAULT 0, rows INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,"
            " reconnects INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (exchange, hour_ts)) WITHOUT ROWID"
        )
        if hours is None:
            hours = journal_hours(CK.pre_open // 1000 - 3 * 86400, CK.evening // 1000 + 3600, skip)
        con.executemany("INSERT INTO liquidation_stream_hour (exchange, hour_ts, connected_s) VALUES (?,?,?)", hours)
    con.commit()
    con.close()


def shifted(rows: list[list], d: float) -> list[list]:
    """The same 1m bars, prices moved by ``d`` (another market: the USD-M perp)."""
    return [[r[0], *(str(float(x) + d) for x in r[1:5]), *r[5:]] for r in rows]


class FakeFutures:
    """USD-M 1m bars (``rt.binance_futures.klines_range``) from ``rows``, or ``err``."""

    def __init__(self, rows: list[list] | None = None, err: BaseException | None = None) -> None:
        self.rows, self.err = rows or [], err

    async def klines_range(self, symbol: str, interval: str, start: int, end: int, *, max_pages: int = 4) -> SimpleNamespace:
        if self.err:
            raise self.err
        return SimpleNamespace(data={"rows": [r for r in self.rows if start <= r[0] < end], "complete": True})


def test_collect_adds_the_liquidation_stream_and_the_perp(tmp_path: Path) -> None:
    db = tmp_path / "s.sqlite"
    make_store(db)
    add_liquidations(db, liq_sample())
    make_coinglass(tmp_path / "cg")
    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows()), binance_aggtrades=FakeAgg(), binance_futures=FakeFutures(shifted(session_rows(), 10))
    )
    phases, minutes = asyncio.run(det.collect(DAY, det.PHASES, CK.evening + sd.HOUR_MS, rt, db, tmp_path / "cg"))
    pre, ses, eve = (phases[p]["factors"] for p in det.PHASES)
    # (в) Our stream next to CoinGlass: the sample is the last 10 minutes before 09:25 ET.
    for span in ("60m", "24h"):
        assert pre[f"liq_stream_long_usd_{span}"] == pytest.approx(LIQ_SELL_USD) and pre[f"liq_stream_short_usd_{span}"] == pytest.approx(
            LIQ_BUY_USD
        )
    assert not [k for k in phases["pre_open"]["missing"] if k.startswith("liq_stream")]
    # At the close (21:00 UTC) no row in the last hour, the whole sample in the last 24 h.
    assert eve["liq_stream_long_usd_60m"] == 0.0 and eve["liq_stream_short_usd_24h"] == pytest.approx(LIQ_BUY_USD + AFTER_BUY_USD)
    # (г) The perp's block from the archive 'um' (FakeAgg hands out the same synthetic trades for any market).
    assert pre["perp_block_source"] == "aggtrades_um" and pre["perp_block_poc"] is not None
    assert pre["block_source"] == "aggtrades_spot"
    # The perp's own dump and absorption from its 1m bars, beside the spot's.
    assert ses["perp_dump_side"] == "down" and ses["perp_block_full_low"] == 109.5 and ses["perp_dump_ext"] == pytest.approx(108.8)
    assert ses["perp_final_state"] == "absorbed" and ses["perp_first_absorbed_ms"] == CK.open_at + 4 * MIN
    assert ses["dump_ext"] == 98.8 and ses["perp_price"] == pytest.approx(109.8)
    assert len(minutes) == 90 and minutes[1]["perp_state"] == "weakening" and minutes[1]["state"] == "weakening"
    text = sd.post_text(DAY.isoformat(), phases)
    assert "Блок 08:30–09:25 NY, перп USD-M:" in text and "(aggtrades_um)" in text
    assert "(наш стрім: лонги $4 тис, шорти $46 тис)" in text
    assert "Перп USD-M: винос вниз о 15:30 UTC+1 / 09:30 NY до 109" in text
    det.write_tables(tmp_path / "t", DAY, phases, minutes)
    f = {r["phase"]: r for r in read_csv(tmp_path / "t" / "factors.csv")}
    assert float(f["pre_open"]["liq_stream_short_usd_60m"]) == pytest.approx(LIQ_BUY_USD, rel=1e-6)
    assert f["session"]["perp_final_state"] == "absorbed"
    m = read_csv(tmp_path / "t" / "minutes.csv")
    assert m[0]["perp_state"] == "push" and m[0]["perp_close"] == "109.2"


def test_live_perp_block_without_the_archive_comes_from_its_1m_bars(tmp_path: Path) -> None:
    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows(), trades=block_trades()),
        binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable", "day not published")),
        binance_futures=FakeFutures(shifted(session_rows(), 10)),
    )
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.pre_open + MIN, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    f, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    assert f["block_source"] == "aggtrades_spot_rest" and rt.binance_spot.agg_calls == [(CK.block_start, CK.pre_open)]  # REST for spot only
    assert f["perp_block_source"] == "klines_1m" and (f["perp_block_low"], f["perp_block_high"]) == (109.5, 110.5)
    assert (
        miss["perp_block_poc_aggtrades"]
        == "archive: data_unavailable: day not published; no REST walk for USD-M; POC approximated from 1m bars"
    )


@pytest.mark.parametrize("broken", ["journal_gap", "no_table", "no_journal"])
def test_liquidation_stream_failures_go_to_missing_and_the_post_still_goes_out(tmp_path: Path, broken: str) -> None:
    db = tmp_path / "s.sqlite"
    make_store(db)
    h = CK.pre_open // 1000 // 3600 * 3600
    if broken == "journal_gap":  # Binance's stream down 3 whole hours before 09:25 ET: a partial sum, not a quiet market
        add_liquidations(db, liq_sample(), skip={("binance", h - k * 3600) for k in (1, 2, 3)})
    elif broken == "no_journal":
        add_liquidations(db, liq_sample(), journal=False)
    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows()),
        binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable")),
        binance_futures=FakeFutures(err=ProviderError("binance_futures", "rate_limited", "HTTP 429")),
    )
    phases, minutes = asyncio.run(det.collect(DAY, det.PHASES, CK.evening + sd.HOUR_MS, rt, db, tmp_path / "cg"))
    pre, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    assert all(pre[f"liq_stream_{s}_usd_{w}"] is None for s in ("long", "short") for w in ("60m", "24h"))
    want = {
        "journal_gap": "collector journal: binance no link",
        "no_table": "no such table: liquidations",
        "no_journal": "no such table: liquidation_stream_hour",
    }[broken]
    assert want in miss["liq_stream_60m"] and want in miss["liq_stream_24h"]
    # The perp's 1m bars failed: its block and session are reasons, the spot's are untouched.
    assert "rate_limited" in miss["perp_block"] and "rate_limited" in phases["session"]["missing"]["perp_dump"]
    assert phases["session"]["factors"]["perp_dump_side"] is None and phases["session"]["factors"]["dump_side"] == "down"
    assert len(minutes) == 90 and "perp_state" not in minutes[0]
    text = sd.post_text(DAY.isoformat(), phases)
    assert "Перп USD-M: без даних (1m bars: rate_limited: HTTP 429)." in text and "наш стрім: лонги —, шорти —" in text
    det.write_tables(tmp_path / "t", DAY, phases, minutes)
    assert want in read_csv(tmp_path / "t" / "factors.csv")[0]["missing"]


def test_minutes_of_a_perp_only_dump_are_written_with_empty_spot_columns(tmp_path: Path) -> None:
    rt = SimpleNamespace(
        binance_spot=FakeSpot(session_rows(dump=False)),
        binance_aggtrades=FakeAgg(),
        binance_futures=FakeFutures(shifted(session_rows(), 10)),
    )
    phases, minutes = asyncio.run(det.collect(DAY, ["session"], CK.session_end + MIN, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert phases["session"]["factors"]["dump_side"] is None and phases["session"]["factors"]["perp_dump_side"] == "down"
    assert len(minutes) == 90 and "state" not in minutes[0]
    det.write_tables(tmp_path / "t", DAY, phases, minutes)
    m = read_csv(tmp_path / "t" / "minutes.csv")
    assert len(m) == 90 and m[0]["state"] == "" and m[0]["perp_state"] == "push" and m[4]["perp_state"] == "absorbed"
    text = sd.post_text(DAY.isoformat(), phases)
    assert "Сесія: виносу за блок 09:30–10:00 NY не було." in text and "Перп USD-M: винос вниз" in text


# ---------------------------------------------------------------- review 2026-12-20 slice 4: blockers 1-3


def two_markets(spot_err: ProviderError | None = None, perp_err: ProviderError | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        binance_spot=FakeSpot(err=spot_err) if spot_err else FakeSpot(session_rows()),
        binance_aggtrades=FakeAgg(err=ProviderError("binance_aggtrades", "data_unavailable")),
        binance_futures=FakeFutures(err=perp_err) if perp_err else FakeFutures(shifted(session_rows(), 10)),
    )


@pytest.mark.parametrize("failed", ["spot", "perp"])
def test_backfill_with_one_market_failed_leaves_the_minutes_file_alone(tmp_path: Path, failed: str) -> None:
    """Item 1: a morning backfill whose 1m bars failed on one market still has the other market's minutes; it must not
    rewrite the day and blank the failed market's live columns."""
    table = tmp_path / "t"
    recs, m = asyncio.run(det.collect(DAY, ["session"], CK.session_end + MIN, two_markets(), tmp_path / "none.sqlite", tmp_path / "cg"))
    assert recs["session"]["run_kind"] == "live"
    det.write_tables(table, DAY, recs, m)
    live = read_csv(table / "minutes.csv")
    assert len(live) == 90 and live[0]["state"] == "push" and live[0]["perp_state"] == "push"
    before = (table / "minutes.csv").read_bytes()
    err = ProviderError("binance", "rate_limited", "HTTP 429")
    rt = two_markets(spot_err=err) if failed == "spot" else two_markets(perp_err=err)
    later = CK.evening + 12 * sd.HOUR_MS
    recs, m = asyncio.run(det.collect(DAY, ["session"], later, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert recs["session"]["run_kind"] == "backfill" and len(m) == 90  # the other market's minutes are there
    assert ("dump" if failed == "spot" else "perp_dump") in recs["session"]["missing"]
    det.write_tables(table, DAY, recs, m)
    assert (table / "minutes.csv").read_bytes() == before
    assert {r["run_kind"] for r in read_csv(table / "factors.csv")} == {"live", "backfill"}
    # A healthy backfill still replaces the day's minutes with its own run.
    recs, m = asyncio.run(det.collect(DAY, ["session"], later, two_markets(), tmp_path / "none.sqlite", tmp_path / "cg"))
    det.write_tables(table, DAY, recs, m)
    after = read_csv(table / "minutes.csv")
    assert len(after) == 90 and after[0]["run_id"] != live[0]["run_id"] and after[0]["state"] == "push"


@pytest.mark.parametrize("failed", ["spot", "perp"])
def test_backfill_with_one_market_failed_writes_the_other_market_when_the_day_has_no_rows(tmp_path: Path, failed: str) -> None:
    """Review 2026-12-20 slice 4, item 10: with no live row of the day (the live run did not happen) the backfill writes
    the answering market's minutes; other days' rows stay."""
    table = tmp_path / "t"
    other = {"date": "2026-12-17", "t_utc": "2026-12-17T14:30", "state": "push", "perp_state": "push"}
    det.merge_csv(table / "minutes.csv", [other], ("date", "t_utc"), tag="seed")
    err = ProviderError("binance", "rate_limited", "HTTP 429")
    rt = two_markets(spot_err=err) if failed == "spot" else two_markets(perp_err=err)
    recs, m = asyncio.run(det.collect(DAY, ["session"], CK.evening + 12 * sd.HOUR_MS, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert recs["session"]["run_kind"] == "backfill" and len(m) == 90
    assert ("dump" if failed == "spot" else "perp_dump") in recs["session"]["missing"]
    det.write_tables(table, DAY, recs, m)
    rows = read_csv(table / "minutes.csv")
    assert [r for r in rows if r["date"] == "2026-12-17"] == [{**{c: "" for c in rows[0]}, **other}]
    day = [r for r in rows if r["date"] == DAY.isoformat()]
    assert len(day) == 90
    answered, blank = ("perp_state", "state") if failed == "spot" else ("state", "perp_state")
    assert day[0][answered] == "push" and all(r[blank] == "" for r in day)


@pytest.mark.parametrize("failed", ["spot", "perp"])
def test_backfill_with_one_market_failed_keeps_a_file_with_rows_of_the_day(tmp_path: Path, failed: str) -> None:
    """Item 10: the file holds a row of the day (and of another day); a partial backfill leaves it byte for byte."""
    table = tmp_path / "t"
    rows = [
        {"date": "2026-12-17", "t_utc": "2026-12-17T14:30", "state": "push", "perp_state": "push"},
        {"date": DAY.isoformat(), "t_utc": "2026-12-18T14:30", "state": "push", "perp_state": "push"},
    ]
    det.merge_csv(table / "minutes.csv", rows, ("date", "t_utc"), tag="seed")
    before = (table / "minutes.csv").read_bytes()
    err = ProviderError("binance", "rate_limited", "HTTP 429")
    rt = two_markets(spot_err=err) if failed == "spot" else two_markets(perp_err=err)
    recs, m = asyncio.run(det.collect(DAY, ["session"], CK.evening + 12 * sd.HOUR_MS, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    assert recs["session"]["run_kind"] == "backfill" and len(m) == 90
    det.write_tables(table, DAY, recs, m)
    assert (table / "minutes.csv").read_bytes() == before


EXCHANGES = ("binance", "bybit", "okx")
JOURNAL_FROM = CK.pre_open // 1000 // 3600 * 3600 - 3 * 86400


def outage_journal(flushed_s: int, down: tuple[int, int] | None = None) -> list[tuple[str, int, float]]:
    """A working collector's journal (35 s lost per hour), journaled up to ``flushed_s`` (the end of the last 10 min
    run), with Binance without link in ``down`` = [from, to) unix s."""
    out = []
    for ex in EXCHANGES:
        for h in range(JOURNAL_FROM, flushed_s, 3600):
            top = min(h + 3600, flushed_s)
            lost = max(0, min(top, down[1]) - max(h, down[0])) if down and ex == "binance" else 0
            out.append((ex, h, float(max(0, top - h - 35 - lost))))
    return out


def utc_s(hh: int, mm: int) -> int:
    return utc_ms(2026, 12, 18, hh, mm) // 1000


BACKFILL_S = 12 * 3600  # a backfill runs hours after asof: the journal has closed the asof hour


@pytest.mark.parametrize(
    ("asof", "flushed", "journal_now", "down", "lost_min"),
    [
        # Live runs (a minute after asof): the asof hour is still being written, only its part up to asof - 15 min counts.
        (utc_s(14, 25), utc_s(14, 20), utc_s(14, 26), (utc_s(13, 35), utc_s(14, 10)), 26),  # 35 min of the 60 min window
        (utc_s(14, 25), utc_s(14, 20), utc_s(14, 26), (utc_s(13, 25), utc_s(14, 10)), 36),  # 45 min, all inside the window
        # The evening asof, only the newest hour: 30 min lost, but the 10 min connected in 20:45-20:55 hide 9 of them.
        (utc_s(21, 0), utc_s(20, 55), utc_s(21, 1), (utc_s(20, 10), utc_s(20, 40)), 21),
        (utc_s(14, 25), utc_s(14, 20), utc_s(14, 26), (utc_s(13, 50), utc_s(13, 53)), None),  # a short blip
        (utc_s(14, 25), utc_s(14, 25) - 605, utc_s(14, 26), None, None),  # healthy, a run still going: its tail is not journaled
        (utc_s(21, 0), utc_s(21, 0) - 605, utc_s(21, 1), None, None),
        # Backfills (item 9): the asof hour is journaled whole and counts whole, so a loss before asof - 15 min is not
        # hidden by the connected seconds after it.
        (utc_s(14, 25), utc_s(15, 10), utc_s(14, 25) + BACKFILL_S, (utc_s(13, 50), utc_s(14, 10)), 21),  # 20 min stop
        (utc_s(14, 25), utc_s(15, 10), utc_s(14, 25) + BACKFILL_S, (utc_s(13, 49), utc_s(14, 11)), 23),  # 22 min stop
        (utc_s(14, 25), utc_s(15, 10), utc_s(14, 25) + BACKFILL_S, (utc_s(13, 35), utc_s(14, 10)), 36),
        (utc_s(21, 0), utc_s(21, 10), utc_s(21, 0) + BACKFILL_S, (utc_s(20, 10), utc_s(20, 40)), 31),
        (utc_s(14, 25), utc_s(15, 10), utc_s(14, 25) + BACKFILL_S, None, None),  # healthy: 35 s x 2 hours lost
        (utc_s(21, 0), utc_s(21, 10), utc_s(21, 0) + BACKFILL_S, None, None),
    ],
    ids=[
        "35min",
        "45min",
        "evening_30min",
        "blip",
        "healthy_pre_open",
        "healthy_evening",
        "backfill_20min",
        "backfill_22min",
        "backfill_35min",
        "backfill_evening_30min",
        "backfill_healthy_pre_open",
        "backfill_healthy_evening",
    ],
)
def test_stream_window_gaps_catches_a_stop_shorter_than_an_hour(
    asof: int, flushed: int, journal_now: int, down: tuple | None, lost_min: int | None
) -> None:
    """Item 2: the share rule of ``link_coverage`` needs an hour lost, so these stops passed it. Item 9: on a backfill
    the asof hour is closed and counts whole."""
    from tradedesk.analytics.liquidation_feed import link_coverage

    hours = outage_journal(flushed, down)
    first = dict.fromkeys(EXCHANGES, JOURNAL_FROM)
    cov = link_coverage(now_ts=asof, window_s=det.JOURNAL_CHECK_MS // 1000, exchanges=EXCHANGES, first_hour=first, hours=hours)
    assert sd.stream_link_gaps(cov) is None  # the old rule alone
    kw = {"exchanges": EXCHANGES, "start_s": asof - 3600, "now_s": asof, "journal_now_s": journal_now}
    why = sd.stream_window_gaps(hours, first, **kw)
    if lost_min is None:
        assert why is None
    else:
        assert why == f"collector journal: binance lost {lost_min} min of link in the journal hours over the window (limit 12 min)"
    # No journal for an exchange, or the window inside its first (partial) hour: not checked here.
    assert sd.stream_window_gaps(hours, {"bybit": JOURNAL_FROM}, **kw) is None
    assert sd.stream_window_gaps(hours, dict.fromkeys(EXCHANGES, asof // 3600 * 3600), **kw) is None


def test_a_35_min_stop_empties_the_60_min_stream_cell_and_keeps_the_24_h_one(tmp_path: Path) -> None:
    """A backfill: the collector journaled the asof hour (14:00) whole, to 15:00 and past it."""
    db = tmp_path / "s.sqlite"
    make_store(db)
    add_liquidations(db, liq_sample(), hours=outage_journal(utc_s(15, 20), (utc_s(13, 35), utc_s(14, 10))))
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.evening + 12 * sd.HOUR_MS, two_markets(), db, tmp_path / "cg"))
    f, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    assert f["liq_stream_long_usd_60m"] is None and f["liq_stream_short_usd_60m"] is None
    assert miss["liq_stream_60m"].startswith("collector journal: binance lost 36 min")
    assert f["liq_stream_short_usd_24h"] == pytest.approx(LIQ_BUY_USD) and "liq_stream_24h" not in miss
    assert sd.STREAM_LIVE_KEY not in miss  # a backfill


def test_a_live_run_labels_the_60_min_stream_figure_and_the_backfill_does_not(tmp_path: Path) -> None:
    """Item 3: live, the collector has not stored its last ~10 min of rows yet; the figure stays, labelled."""
    db = tmp_path / "s.sqlite"
    make_store(db)
    add_liquidations(db, liq_sample())
    recs, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.pre_open + MIN, two_markets(), db, tmp_path / "cg"))
    f, miss = recs["pre_open"]["factors"], recs["pre_open"]["missing"]
    assert recs["pre_open"]["run_kind"] == "live" and f["liq_stream_short_usd_60m"] == pytest.approx(LIQ_BUY_USD)
    assert miss[sd.STREAM_LIVE_KEY] == sd.STREAM_LIVE_NOTE and not [k for k in miss if k in ("liq_stream_60m", "liq_stream_24h")]
    text = sd.post_text(DAY.isoformat(), recs)
    assert "(наш стрім live, без останніх ~10 хв: лонги $4 тис, шорти $46 тис)" in text
    assert sd.STREAM_LIVE_KEY not in text  # shown in its line, not as a missing input
    det.write_tables(tmp_path / "t", DAY, recs, [])
    assert f"{sd.STREAM_LIVE_KEY}: {sd.STREAM_LIVE_NOTE}" in read_csv(tmp_path / "t" / "factors.csv")[0]["missing"]
    back, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.evening + 12 * sd.HOUR_MS, two_markets(), db, tmp_path / "cg"))
    assert back["pre_open"]["run_kind"] == "backfill" and sd.STREAM_LIVE_KEY not in back["pre_open"]["missing"]
    assert "(наш стрім: лонги $4 тис" in sd.post_text(DAY.isoformat(), back)


# ---------------------------------------------------------------- slice 5: review 2026-12-20 slice 4, items 4-7


def old_coinm_rows() -> list[dict]:
    """Two Binance COIN-M rows stored before the 2026-12-05 fix, 5 min before 09:25 ET: one is converted (10 contracts
    of 100 USD), the other has qty 0 and is left out by ``correct_binance_coinm``."""
    t = CK.pre_open // 1000 - 300
    base = {"ts": t, "venue": "binanceusdm", "symbol": "BTCUSD_PERP", "side": "buy", "price": 44000.0, "qty_src": None}
    return [{**base, "qty": 10.0, "notional_usd": 440_000.0}, {**base, "qty": 0.0, "notional_usd": 0.0}]


def test_old_coinm_rows_left_out_are_counted_and_named_in_missing(tmp_path: Path) -> None:
    """Item 4: a COIN-M row ``correct_binance_coinm`` drops made the sum lower without a reason."""
    from tradedesk.analytics.liquidation_rows import binance_coinm_note

    s = sd.stream_liquidations(liq_sample() + old_coinm_rows(), CK.pre_open - sd.HOUR_MS, CK.pre_open)
    assert (s["coinm_corrected"], s["coinm_dropped"]) == (1, 1) and s["short_usd"] == pytest.approx(LIQ_BUY_USD + 1000.0)
    clean = sd.stream_liquidations(liq_sample(), CK.pre_open - sd.HOUR_MS, CK.pre_open)
    assert (clean["coinm_corrected"], clean["coinm_dropped"]) == (0, 0)
    db = tmp_path / "s.sqlite"
    make_store(db)
    add_liquidations(db, liq_sample() + old_coinm_rows())
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.evening + 12 * sd.HOUR_MS, two_markets(), db, tmp_path / "cg"))
    f, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    for span in ("60m", "24h"):  # the number stays, with the reason it is lower
        assert f[f"liq_stream_short_usd_{span}"] == pytest.approx(LIQ_BUY_USD + 1000.0)
        assert miss[f"liq_stream_{span}_coinm"] == binance_coinm_note(1, 1)
    assert "1 of them (unknown contract size, or a bad qty / price) were left out" in miss["liq_stream_60m_coinm"]
    # Without a dropped row there is no such reason (the sample is clean).
    make_store(tmp_path / "clean.sqlite")
    add_liquidations(tmp_path / "clean.sqlite", liq_sample())
    phases, _ = asyncio.run(
        det.collect(DAY, ["pre_open"], CK.evening + 12 * sd.HOUR_MS, two_markets(), tmp_path / "clean.sqlite", tmp_path / "cg")
    )
    assert not [k for k in phases["pre_open"]["missing"] if k.startswith("liq_stream")]


def test_stream_journal_unknown_names_an_exchange_whose_journal_starts_late_or_is_absent() -> None:
    """Item 5, the pure rule: time before an exchange's journal starts is unknown, so it is a reason, not a number."""
    from tradedesk.analytics.liquidation_feed import link_coverage

    now = CK.pre_open // 1000
    hours = journal_hours(now - 3 * 86400, now)

    def why(first: dict) -> str | None:
        return sd.stream_journal_unknown(link_coverage(now_ts=now, window_s=86400, exchanges=EXCHANGES, first_hour=first, hours=hours))

    assert why(dict.fromkeys(EXCHANGES, JOURNAL_FROM)) is None
    late = {**dict.fromkeys(EXCHANGES, JOURNAL_FROM), "okx": now // 3600 * 3600 - 2 * 3600}  # 2 h 25 min before asof
    assert why(late) == "collector journal: okx journal starts 21.6 h into the 24.0 h window (unknown, not checked)"
    assert why({"binance": JOURNAL_FROM, "bybit": JOURNAL_FROM}) == (
        "collector journal: okx has no journal in the 24.0 h window (unknown, not checked)"
    )


def test_a_journal_that_starts_inside_the_window_empties_the_stream_cells(tmp_path: Path) -> None:
    """Item 5 in the script: OKX's journal starts at 12:00 UTC, inside both checked spans of the 09:25 ET snapshot
    (3 h 15 min and 24 h); every hour it has is healthy, so only the unknown start can stop the number."""
    db = tmp_path / "s.sqlite"
    make_store(db)
    okx_from = CK.pre_open // 1000 // 3600 * 3600 - 2 * 3600
    hours = [r for r in outage_journal(utc_s(15, 20)) if r[0] != "okx" or r[1] >= okx_from]
    add_liquidations(db, liq_sample(), hours=hours)
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.evening + 12 * sd.HOUR_MS, two_markets(), db, tmp_path / "cg"))
    f, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    assert all(f[f"liq_stream_{s}_usd_{w}"] is None for s in ("long", "short") for w in ("60m", "24h"))
    assert miss["liq_stream_60m"].startswith("collector journal: okx journal starts 0.8 h into the 3.2 h window")
    assert miss["liq_stream_24h"].startswith("collector journal: okx journal starts 21.6 h into the 24.0 h window")
    assert "binance" not in miss["liq_stream_60m"] and "bybit" not in miss["liq_stream_24h"]


def test_liquidation_journal_matches_the_server_store_query(tmp_path: Path) -> None:
    """Item 6: ``Store.liquidation_journal`` is a copy of the server store's ``liquidation_stream_window`` SQL; both
    run here on one database (the server's own schema) and must give the same journal."""
    from tradedesk.analytics.liquidation_feed import JOURNAL_EXCHANGE
    from tradedesk.store.db import Store

    path = tmp_path / "server.sqlite"
    h0 = CK.pre_open // 1000 // 3600 * 3600
    since, until = h0 - 3 * 3600 - 900, h0 + 1500

    async def build_and_read() -> dict:
        store = Store(path)
        await store.init()
        try:
            for i, ex in enumerate(("binance", "bybit", "okx", "kraken")):  # kraken: not a journal exchange
                hours = {h0 - k * 3600: {"connected_s": 3500.0 + i + k, "frames": 1} for k in range(-1, 8) if (ex, k) != ("okx", 2)}
                await store.add_liquidation_stream_hours(ex, hours)
            await store.add_liquidation_stream_hours("bybit", {1000 * 3600: {"connected_s": 12.0}})  # the oldest hour
            # A non-numeric connected_s (another writer) and hours exactly on the query's edges.
            await store.conn.execute(
                "INSERT INTO liquidation_stream_hour (exchange, hour_ts, connected_s) VALUES ('okx', ?, 'x')", (h0 - 2 * 3600,)
            )
            await store.conn.commit()
            return await store.liquidation_stream_window(since_ts=since, until_ts=until, exchanges=tuple(JOURNAL_EXCHANGE.values()))
        finally:
            await store.aclose()

    server = asyncio.run(build_and_read())
    ours = det.Store(path)
    try:
        script = ours.liquidation_journal(since, until)
    finally:
        ours.close()
    assert script == server
    assert server["first"] == {"binance": h0 - 7 * 3600, "bybit": 1000 * 3600, "okx": h0 - 7 * 3600}
    hours = {(ex, h) for ex, h, _ in server["hours"]}
    assert ("okx", h0 - 2 * 3600) not in hours and ("binance", h0 - 4 * 3600) in hours and ("binance", h0 - 5 * 3600) not in hours
    assert ("binance", h0 + 3600) not in hours and not any(ex == "kraken" for ex, _ in hours)


def empty_archive() -> object:
    """The archive answers for the day, but no trade of it falls in the window."""

    class Agg:
        async def windows(self, market: str, symbol: str, windows: list) -> SimpleNamespace:
            a, z = windows[0]
            cols = {
                "ts_ms": np.empty(0, dtype=np.int64),
                "price": np.empty(0),
                "qty": np.empty(0),
                "is_buyer_maker": np.empty(0, dtype=bool),
            }
            return SimpleNamespace(data=[{"start_ms": a, "end_ms": z, **cols}])

    return Agg()


def test_an_empty_archive_window_is_a_reason_and_spot_tries_rest(tmp_path: Path) -> None:
    """Item 7 (slice 3 review, item 6): an answered archive with no trade in the window took the POC from 1m bars."""
    spot = FakeSpot(session_rows(), trades=block_trades())
    rt = SimpleNamespace(binance_spot=spot, binance_aggtrades=empty_archive(), binance_futures=FakeFutures(shifted(session_rows(), 10)))
    phases, _ = asyncio.run(det.collect(DAY, ["pre_open"], CK.pre_open + MIN, rt, tmp_path / "none.sqlite", tmp_path / "cg"))
    f, miss = phases["pre_open"]["factors"], phases["pre_open"]["missing"]
    assert spot.agg_calls == [(CK.block_start, CK.pre_open)]
    assert f["block_source"] == "aggtrades_spot_rest" and f["block_poc"] == 43945.0 and "block_poc_aggtrades" not in miss
    # The USD-M perp has no REST walk: the empty window is its reason, the POC from its 1m bars.
    assert f["perp_block_source"] == "klines_1m"
    assert miss["perp_block_poc_aggtrades"] == "archive: no trades in the window; no REST walk for USD-M; POC approximated from 1m bars"
    # REST failing too: both reasons.
    rt.binance_spot = FakeSpot()
    trades, why, source = asyncio.run(det.fetch_trades(rt, CK.block_start, CK.pre_open))
    assert trades is None and source is None and why == "archive: no trades in the window; REST: backend_error: HTTP 503: down"


# ---------------------------------------------------------------- BACKLOG 21.12: no empty cell without a reason


def unexplained_cells(row: dict, rec: dict, phase: str) -> list[str]:
    """Empty cells of a factors.csv ``row`` that are neither the phase's own factors (``Phase.flag_unexplained`` names
    any of those without a reason) nor named by its ``NOT_IN_PHASE`` note."""
    pats = [p for _, _, group in det.NOT_IN_PHASE[phase] for p in group]
    return [
        c
        for c, v in row.items()
        if not v and c != "missing" and c not in rec["factors"] and not any(fnmatch.fnmatchcase(c, p) for p in pats)
    ]


SESSION_CASES = {
    "healthy": lambda: two_markets(),
    "no_spot_dump": lambda: SimpleNamespace(
        binance_spot=FakeSpot(session_rows(dump=False)),
        binance_aggtrades=FakeAgg(),
        binance_futures=FakeFutures(shifted(session_rows(), 10)),
    ),
    "spot_failed": lambda: two_markets(spot_err=ProviderError("binance_spot", "rate_limited", "HTTP 429")),
}


@pytest.mark.parametrize("case", sorted(SESSION_CASES))
def test_every_empty_cell_of_a_row_has_a_reason(tmp_path: Path, case: str) -> None:
    """The 21.12 session row: its POC, block delta, CoinGlass, walls and liquidation cells were empty and ``missing`` too,
    because the session phase does not compute them (factors.csv is one table for all phases). Each phase runs live, as
    the timers do, into one table; every empty cell of every row must have a reason."""
    db, cg, table = tmp_path / "s.sqlite", tmp_path / "cg", tmp_path / "t"
    make_store(db)
    make_coinglass(cg)
    recs = {}
    for phase, now in (("pre_open", CK.pre_open + MIN), ("session", CK.session_end + 2 * MIN), ("evening", CK.evening + 5 * MIN)):
        got, minutes = asyncio.run(det.collect(DAY, [phase], now, SESSION_CASES[case](), db, cg))
        assert got[phase]["run_kind"] == "live"
        det.write_tables(table, DAY, got, minutes)
        recs[phase] = got[phase]
    rows = {r["phase"]: r for r in read_csv(table / "factors.csv")}
    assert rows["session"]["missing"], "the session row has empty cells and no reason"
    for phase, row in rows.items():
        assert det.SCOPE_KEY in recs[phase]["missing"] and "unexplained" not in recs[phase]["missing"], recs[phase]["missing"]
        assert unexplained_cells(row, recs[phase], phase) == []
    # The cells of the 21.12 report: in the session row they are named with the row that has them.
    ses = rows["session"]
    assert all(ses[c] == "" for c in ("block_poc", "block_delta_btc", "cg_taker_spot_delta_usd_60m", "walls_binance_consumed_bid"))
    assert "block_*, perp_block_*" in ses["missing"] and "liq_stream_*): pre_open and evening" in ses["missing"]
    miss = recs["session"]["missing"]
    if case == "no_spot_dump":  # no dump is a state with its reason, not a failed input
        assert miss[f"dump{sd.NOTE_SUFFIX}"] == "no dump: no bar of 09:30-10:00 ET traded beyond the block"
        assert ses["dump_side"] == "" and ses["perp_dump_side"] == "down"
    elif case == "spot_failed":
        assert "rate_limited" in miss["dump"] and "rate_limited" in recs["pre_open"]["missing"]["price"]
    else:
        assert ses["dump_side"] == "down" and not [k for k in miss if k != det.SCOPE_KEY]
    # The USD-M walls closed in 24 h: the store has none, a state with its reason.
    assert "binanceusdm bid" in recs["pre_open"]["missing"][f"walls_top{sd.NOTE_SUFFIX}"]
    text = sd.post_text(DAY.isoformat(), recs)
    assert sd.NOTE_SUFFIX not in text and "not computed in this phase" not in text
    assert ("dump: 1m bars: rate_limited" in text) == (case == "spot_failed")


def test_phase_names_any_empty_factor_without_a_reason() -> None:
    ph = det.Phase(0)
    ph.factors.update({"a": None, "c": None, "d": 1.0})
    ph.fail("g", (f for f in ["b"]), "why")  # a generator is read once
    ph.note(f"c{sd.NOTE_SUFFIX}", "a state", ["c"])
    ph.flag_unexplained()
    assert ph.factors["b"] is None and ph.explained == {"b", "c"}
    assert ph.missing == {"g": "why", f"c{sd.NOTE_SUFFIX}": "a state", "unexplained": "empty without a recorded reason: a"}
    assert "unexplained: empty without a recorded reason: a" in sd.post_text(DAY.isoformat(), {"pre_open": ph.as_dict()})
