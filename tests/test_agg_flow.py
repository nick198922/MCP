"""analytics/agg_flow.py: CVD bars, volume profile / POC, large market trades (item 2 of
docs/ideas/IDEA-20261219-savage-system.md). Hand-computed ground truth, then the real USD-M sample described in
tests/test_binance_aggtrades.py."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from tradedesk.analytics import agg_flow as af
from tradedesk.providers.binance_aggtrades import parse_agg_trades

FIX = Path(__file__).parent / "fixtures"
UM = FIX / "binance_vision_BTCUSDT-aggTrades-2026-12-17_um_head400_2026-12-19.zip"

T0 = 1_000_000
# (ts_ms, price, qty, is_buyer_maker): buy 1 @100, sell 0.5 @101, buy 2 @102, (bar 2 empty), sell 1 @99
TRADES = [(T0, 100.0, 1.0, False), (T0 + 500, 101.0, 0.5, True), (T0 + 1200, 102.0, 2.0, False), (T0 + 3000, 99.0, 1.0, True)]
OUTSIDE = [(T0 - 1, 50.0, 9.0, False), (T0 + 4000, 150.0, 9.0, True)]  # one ms before / at the window end


def cols(rows):
    ts, px, q, ibm = zip(*rows, strict=True)
    return np.array(ts), np.array(px), np.array(q), np.array(ibm)


def test_signed_volume():
    assert af.signed_volume([100, 101], [1.0, 0.5], [False, True]).tolist() == [1.0, -0.5]
    assert af.signed_volume([100, 101], [1.0, 0.5], [False, True], quote=True).tolist() == [100.0, -50.5]


def test_cvd_bars_ground_truth_any_input_order():
    rows = TRADES + OUTSIDE
    for perm in (rows, rows[::-1], [rows[i] for i in (3, 5, 0, 2, 4, 1)]):
        b = af.cvd_bars(*cols(perm), start_ms=T0, end_ms=T0 + 4000, bar_ms=1000)
        assert b["t"].tolist() == [T0, T0 + 1000, T0 + 2000, T0 + 3000]
        assert b["buy"].tolist() == [1.0, 2.0, 0.0, 0.0]
        assert b["sell"].tolist() == [0.5, 0.0, 0.0, 1.0]
        assert b["delta"].tolist() == [0.5, 2.0, 0.0, -1.0]
        assert b["cvd"].tolist() == [0.5, 2.5, 2.5, 1.5]
        assert b["n"].tolist() == [2, 1, 0, 1]
        assert b["close"][[0, 1, 3]].tolist() == [101.0, 102.0, 99.0] and math.isnan(b["close"][2])
    q = af.cvd_bars(*cols(TRADES), start_ms=T0, end_ms=T0 + 4000, bar_ms=1000, quote=True)
    assert q["buy"].tolist() == [100.0, 204.0, 0.0, 0.0] and q["sell"].tolist() == [50.5, 0.0, 0.0, 99.0]


def test_cvd_bars_minutes_partial_last_bar_and_empty():
    b = af.cvd_bars(*cols(TRADES), start_ms=T0, end_ms=T0 + 90_000, bar_ms=60_000)
    assert b["t"].tolist() == [T0, T0 + 60_000]  # the second bar is cut at end_ms
    assert b["delta"].tolist() == [1.5, 0.0] and b["n"].tolist() == [4, 0]
    assert b["close"][0] == 99.0  # the last trade in time, not in input order
    e = af.cvd_bars(*cols(TRADES), start_ms=T0 + 10_000, end_ms=T0 + 12_000)
    assert e["cvd"].tolist() == [0.0, 0.0] and np.isnan(e["close"]).all()
    with pytest.raises(ValueError):
        af.cvd_bars(*cols(TRADES), start_ms=T0, end_ms=T0)
    with pytest.raises(ValueError):
        af.cvd_bars(*cols(TRADES), start_ms=T0, end_ms=T0 + 10**10, bar_ms=1)  # too many bars


def test_same_ms_keeps_archive_order_for_close():
    rows = [(T0, 100.0, 1.0, False), (T0, 101.0, 1.0, False), (T0, 99.0, 1.0, True)]
    b = af.cvd_bars(*cols(rows), start_ms=T0, end_ms=T0 + 1000)
    assert b["close"].tolist() == [99.0]


def test_volume_profile_ground_truth():
    p = af.volume_profile(*cols(TRADES + OUTSIDE), start_ms=T0, end_ms=T0 + 4000, tick=1.0)
    assert p["levels"].tolist() == [99.0, 100.0, 101.0, 102.0]
    assert p["volume"].tolist() == [1.0, 1.0, 0.5, 2.0]
    assert p["buy"].tolist() == [0.0, 1.0, 0.0, 2.0] and p["sell"].tolist() == [1.0, 0.0, 0.5, 0.0]
    assert p["delta"].tolist() == [-1.0, 1.0, -0.5, 2.0]
    assert (p["poc"], p["poc_mid"], p["poc_volume"], p["total"], p["trades"]) == (102.0, 102.5, 2.0, 4.5, 4)
    assert p["vwap"] == pytest.approx(453.5 / 4.5)
    wide = af.volume_profile(*cols(TRADES), start_ms=T0, end_ms=T0 + 4000, tick=5.0)
    assert wide["levels"].tolist() == [95.0, 100.0] and wide["volume"].tolist() == [1.0, 3.5] and wide["poc"] == 100.0
    q = af.volume_profile(*cols(TRADES), start_ms=T0, end_ms=T0 + 4000, tick=1.0, quote=True)
    assert q["volume"].tolist() == [99.0, 100.0, 50.5, 204.0] and q["poc"] == 102.0


def test_volume_profile_ties_gaps_and_float_bins():
    # 100 and 103 tie at 1.0; VWAP (100 + 50.5 + 103) / 2.5 = 101.4 is nearer 100.5 than 103.5
    rows = [(T0, 100.0, 1.0, False), (T0 + 1, 101.0, 0.5, True), (T0 + 2, 103.0, 1.0, True)]
    p = af.volume_profile(*cols(rows), start_ms=T0, end_ms=T0 + 10, tick=1.0)
    assert p["levels"].tolist() == [100.0, 101.0, 102.0, 103.0] and p["volume"].tolist() == [1.0, 0.5, 0.0, 1.0]
    assert p["poc"] == 100.0
    sym = [(T0, 100.0, 1.0, False), (T0 + 1, 102.0, 1.0, True)]  # equal distance to VWAP 101: the lower level
    assert af.volume_profile(*cols(sym), start_ms=T0, end_ms=T0 + 10, tick=1.0)["poc"] == 100.0
    fl = [(T0, 44020.3, 1.0, False), (T0 + 1, 44020.39, 1.0, False), (T0 + 2, 44020.4, 0.5, True)]
    p = af.volume_profile(*cols(fl), start_ms=T0, end_ms=T0 + 10, tick=0.1)
    assert p["levels"].tolist() == [44020.3, 44020.4] and p["volume"].tolist() == [2.0, 0.5] and p["poc"] == 44020.3
    e = af.volume_profile(*cols(TRADES), start_ms=0, end_ms=10, tick=1.0)
    assert e["poc"] is None and e["trades"] == 0 and len(e["levels"]) == 0
    with pytest.raises(ValueError):
        af.volume_profile(*cols(TRADES), start_ms=T0, end_ms=T0 + 4000, tick=0.0)
    with pytest.raises(ValueError):
        af.volume_profile(*cols(TRADES), start_ms=T0, end_ms=T0 + 4000, tick=1e-6)  # too many levels


def test_large_trades_merges_sweeps():
    rows = [
        (T0, 100.0, 0.4, True),
        (T0, 99.9, 0.4, True),
        (T0, 99.8, 0.4, True),  # one 1.2 sell sweeping three levels
        (T0, 99.9, 0.3, False),  # same ms, other side: separate
        (T0 + 5, 100.0, 0.9, False),
        (T0 + 6, 100.0, 1.0, False),
    ]
    out = af.large_trades(*cols(rows), start_ms=T0, end_ms=T0 + 100, min_qty=1.0)
    assert [(r["ts_ms"], r["side"], r["fills"]) for r in out] == [(T0, "sell", 3), (T0 + 6, "buy", 1)]
    s = out[0]
    assert s["qty"] == pytest.approx(1.2) and s["quote"] == pytest.approx(119.88) and s["vwap"] == pytest.approx(99.9)
    assert (s["price_first"], s["price_last"]) == (100.0, 99.8)
    assert [r["ts_ms"] for r in af.large_trades(*cols(rows), start_ms=T0, end_ms=T0 + 100, min_qty=1.0, merge_same_ms=False)] == [T0 + 6]
    by_quote = af.large_trades(*cols(rows), start_ms=T0, end_ms=T0 + 100, min_quote=89.0)
    assert [(r["ts_ms"], r["side"]) for r in by_quote] == [(T0, "sell"), (T0 + 5, "buy"), (T0 + 6, "buy")]
    assert af.large_trades(*cols(rows), start_ms=T0 + 1, end_ms=T0 + 6, min_qty=0.1)[0]["ts_ms"] == T0 + 5  # window cut
    assert af.large_trades(*cols(rows), start_ms=0, end_ms=10, min_qty=0.1) == []
    with pytest.raises(ValueError):
        af.large_trades(*cols(rows), start_ms=T0, end_ms=T0 + 100)


def test_on_real_um_sample():
    t = parse_agg_trades(UM.read_bytes())
    args = (t["ts_ms"], t["price"], t["qty"], t["is_buyer_maker"])
    a, z = 1_797_465_600_000, 1_797_465_612_000  # 2026-12-17 00:00:00..00:00:12 UTC, the whole sample
    b = af.cvd_bars(*args, start_ms=a, end_ms=z)
    assert len(b["t"]) == 12 and b["n"].sum() == 399
    assert b["cvd"][-1] == pytest.approx(9.411 - (51.579 - 9.411))  # taker buys minus taker sells of the sample
    assert b["cvd"][-1] == pytest.approx(af.signed_volume(t["price"], t["qty"], t["is_buyer_maker"]).sum())
    assert b["close"][0] == pytest.approx(t["price"][t["ts_ms"] < a + 1000][-1])
    m = af.cvd_bars(*args, start_ms=a, end_ms=a + 60_000, bar_ms=60_000)
    assert m["cvd"][-1] == pytest.approx(b["cvd"][-1])
    p = af.volume_profile(*args, start_ms=a, end_ms=z, tick=1.0)
    assert p["total"] == pytest.approx(51.579) and p["trades"] == 399
    assert p["levels"][0] == 43995.0 and p["levels"][-1] == 44025.0
    assert p["poc_volume"] == p["volume"].max() and p["levels"][0] <= p["poc"] <= p["levels"][-1]
    big = af.large_trades(*args, start_ms=a, end_ms=z, min_qty=0.5)
    first = big[0]  # a taker buy that swept 19 prices in one millisecond
    assert (first["ts_ms"], first["side"], first["fills"]) == (1_797_465_601_247, "buy", 19)
    assert first["qty"] == pytest.approx(1.656) and (first["price_first"], first["price_last"]) == (44020.4, 44023.0)
    assert all(r["qty"] >= 0.5 for r in big)
