"""Savage detector (IDEA-20261219-savage-system, item 6): pure factors and the daily script, on synthetic data.

No network: the runtime is a fake whose providers return synthetic 1m bars and aggTrades, or raise ``ProviderError``.
"""

from __future__ import annotations

import asyncio
import csv
import json
import math
import sqlite3
import sys
from datetime import UTC, date, datetime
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
    assert 101 <= b["poc"] <= 104  # the 30-unit bar spreads over 101..104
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
    def __init__(self, rows: list[list] | None = None, err: ProviderError | None = None) -> None:
        self.rows, self.err = rows or [], err

    async def klines_range(self, symbol: str, interval: str, start: int, end: int, *, max_pages: int = 2) -> SimpleNamespace:
        if self.err:
            raise self.err
        return SimpleNamespace(data={"rows": [r for r in self.rows if start <= r[0] < end], "complete": True})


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
    rt = SimpleNamespace(binance_spot=FakeSpot(session_rows()), binance_aggtrades=FakeAgg())
    now = CK.evening + sd.HOUR_MS
    phases, minutes = asyncio.run(det.collect(DAY, det.PHASES, now, rt, tmp_path / "s.sqlite", tmp_path / "cg"))
    pre, ses, eve = (phases[p]["factors"] for p in det.PHASES)
    assert pre["price"] == 100.0 and pre["block_source"] == "aggtrades_spot" and pre["block_high"] == 100.2
    assert pre["cg_spot_r1_imb_1d"] == pytest.approx(0.2) and pre["cg_spot_r1_imb_3d"] is None  # 865 polls < 1080
    assert "cg_spot_r1_3d" in phases["pre_open"]["missing"]
    assert pre["book_binance_05_imb_1d"] == pytest.approx(0.5) and pre["book_binance_1_imb_1d"] is None  # view 0.6 % < 1 %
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
    det.write_tables(tmp_path / "t", DAY, {"session": {**phases["session"]}}, [])  # rerun without a dump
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
    rt = SimpleNamespace(binance_spot=FakeSpot(session_rows()), binance_aggtrades=FakeAgg())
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

    def crash_on_second(path: Path, text: str) -> None:
        written.append(path.name)
        if len(written) == 2:
            raise OSError("disk gone")
        real(path, text)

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
    assert not sd.calendar_covers(date(2028, 1, 3)) and not sd.is_nyse_day(date(2028, 1, 3))
    assert det.main(["--date", "2028-01-03", "--no-net"]) == 0
    assert "does not cover 2028" in capsys.readouterr().out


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
