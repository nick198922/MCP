"""Calibration metrics of the modelled liquidation map: analytic expectations (card IDEA-20261211-free-liq-map item 2)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from tradedesk.analytics import liq_map_calibration as cal
from tradedesk.analytics import liq_map_model as lm


def test_spearman_monotone_reversed_and_ties():
    assert cal.spearman([1, 2, 3, 4], [10, 20, 30, 400]) == pytest.approx(1.0)
    assert cal.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    # ranks x = 1, 2.5, 2.5, 4; y = 1..4 -> 4.5 / sqrt(4.5 * 5)
    assert cal.spearman([1, 2, 2, 3], [1, 2, 3, 4]) == pytest.approx(4.5 / math.sqrt(22.5))
    assert math.isnan(cal.spearman([1, 1, 1], [1, 2, 3]))
    assert math.isnan(cal.spearman([1, 2], [1, 2]))
    with pytest.raises(ValueError):
        cal.spearman([1, 2, 3], [1, 2])


def test_rank_avg_ties():
    assert cal.rank_avg([3, 1, 3, 2]).tolist() == [3.5, 1.0, 3.5, 2.0]


def test_top_weights_exact_decile_with_ties():
    v = np.arange(20, dtype=float)
    w = cal.top_weights(v)
    assert w.sum() == pytest.approx(2.0)
    assert w[18] == 1 and w[19] == 1 and w[:18].sum() == 0
    w = cal.top_weights([5, 5] + [0] * 8)  # one slot, two tied cells
    assert w.tolist()[:2] == [0.5, 0.5] and w[2:].sum() == 0
    w = cal.top_weights(np.zeros(10))  # an empty map: every cell gets 1/10 of a slot
    assert w == pytest.approx(np.full(10, 0.1))
    w = cal.top_weights([9, 1, 1, 1, 0, 0, 0, 0, 0, 0], frac=0.2)  # 2 slots: 9 takes one, three 1s share one
    assert w[0] == 1 and w[1:4] == pytest.approx([1 / 3] * 3)


def test_top_share_bounds():
    model = np.arange(160, dtype=float)
    real = np.zeros(160)
    real[159] = 7.0
    assert cal.top_share(model, real) == 1.0
    assert cal.top_share(model, np.ones(160)) == pytest.approx(0.10)
    assert cal.top_share(np.zeros(160), np.ones(160)) == pytest.approx(0.10)
    assert math.isnan(cal.top_share(model, np.zeros(160)))


def test_real_cells_sides_bins_and_horizon():
    t0 = 1_000_000.0
    ev = [
        (t0, 99.9, "sell", 10.0),  # long liquidated, k = floor(-0.4) = -1 -> long cell 39
        (t0 + 5, 100.3, "buy", 4.0),  # short liquidated, k = 1 -> short cell 80 + 41
        (t0 + 6, 111.0, "buy", 3.0),  # beyond +10 %
        (t0 - 1, 100.0, "sell", 99.0),  # before t0
        (t0 + 86400, 100.0, "sell", 99.0),  # after the 24 h
        (t0 + 7, 100.0, "other", 99.0),
    ]
    out = cal.real_cells(ev, 100.0, t0)
    c = out["cells"]
    assert c.size == 160 and c[39] == 10.0 and c[121] == 4.0 and c.sum() == 14.0
    assert out["outside"] == 3.0 and out["n"] == 2 and out["n_outside"] == 1


def test_cells_from_bin_map():
    book = {"price": 100.0, "cohorts": [{"side": "long", "level": 99.9, "coins": 1.0}, {"side": "short", "level": 100.3, "coins": 2.0}]}
    c = cal.cells(lm.bin_map(book))
    assert c.size == 160 and c[39] == pytest.approx(99.9) and c[121] == pytest.approx(200.6)
    assert cal.per_bin(c)[39] == pytest.approx(99.9) and cal.per_bin(c)[41] == pytest.approx(200.6)
    assert cal.n_bins() == 80


def test_naive_book_removes_crossed_cohorts():
    one = ((10.0, 1.0),)
    b = cal.naive_book([0, 1, 2], [100.0, 100.0, 100.0], now=2, buckets=one, mmr=0.0)
    longs = sorted(c["level"] for c in b["cohorts"] if c["side"] == "long")
    shorts = sorted(c["level"] for c in b["cohorts"] if c["side"] == "short")
    assert longs == pytest.approx([90.0] * 3) and shorts == pytest.approx([110.0] * 3)
    b = cal.naive_book([0, 1, 2], [100.0, 85.0, 100.0], now=2, buckets=one, mmr=0.0)
    longs = sorted(c["level"] for c in b["cohorts"] if c["side"] == "long")
    shorts = sorted(c["level"] for c in b["cohorts"] if c["side"] == "short")
    # long from 100 (level 90) was crossed by 85; short from 85 (level 93.5) was crossed by 100
    assert longs == pytest.approx([76.5, 90.0]) and shorts == pytest.approx([110.0, 110.0])
    assert b["price"] == 100.0


def test_maps_before_now_ignore_later_data():
    rng = np.random.default_rng(1)
    ts = np.arange(600) * 300.0
    price = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, 600)))
    oi = 1000 + np.cumsum(rng.normal(0, 5, 600))
    now = ts[399]
    p2, oi2 = price.copy(), oi.copy()
    p2[400:] *= 1.3
    oi2[400:] *= 2.0
    a = cal.cells(lm.model_map(ts, oi, price, now=now))
    b = cal.cells(lm.model_map(ts, oi2, p2, now=now))
    assert np.array_equal(a, b)
    a = cal.cells(cal.naive_map(ts, price, now=now))
    b = cal.cells(cal.naive_map(ts, p2, now=now))
    assert np.array_equal(a, b)
    ev = [(float(t), float(p), "sell", 1.0) for t, p in zip(ts, price, strict=True)]
    ev2 = ev[:500] + [(float(t), 50.0, "buy", 1e9) for t in ts[500:]]
    t0 = float(ts[400])
    h = float(ts[499] - ts[400] + 1)
    assert np.array_equal(cal.real_cells(ev, 100.0, t0, horizon_s=h)["cells"], cal.real_cells(ev2, 100.0, t0, horizon_s=h)["cells"])


def test_bucket_grid():
    g = cal.bucket_grid()
    assert len(g) == 126  # compositions of 4 quarters over 6 leverages: C(9, 5)
    assert g[0] == ((3.0, 1.0),)
    assert all(abs(sum(w for _, w in s) - 1) < 1e-12 for s in g)
    assert len(set(g)) == 126
    with pytest.raises(ValueError):
        cal.bucket_grid(step=0.3)


def test_halves_and_daily_mean():
    assert cal.halves(["c", "a", "b", "a"]) == (["a", "b"], ["c"])
    ds, v = cal.daily_mean([("d1", 0.2), ("d1", 0.4), ("d2", math.nan), ("d3", 0.1)])
    assert ds == ["d1", "d3"] and v == pytest.approx([0.3, 0.1])


def test_gates():
    assert cal.gate_a([0.5] * 14)["status"] == "pass"
    assert cal.gate_a([0.2] * 20)["status"] == "fail"
    assert cal.gate_a([0.9] * 13 + [math.nan])["status"] == "no_power"
    assert cal.gate_b(0.25, {"lo": 0.01, "se": 0.01})["status"] == "pass"
    assert cal.gate_b(0.15, {"lo": 0.01, "se": 0.01})["status"] == "fail"
    assert cal.gate_b(0.15, {"lo": -0.1, "se": 0.05})["status"] == "fail"  # share below 0.20 fails outright
    assert cal.gate_b(0.25, {"lo": -0.01, "se": 0.01})["status"] == "fail"  # MDE 0.028 <= 0.05
    assert cal.gate_b(0.25, {"lo": -0.05, "se": 0.03})["status"] == "no_power"  # MDE 0.084


def _row(venue, symbol, qty, price, usd, src, side="sell", ts=0.0):
    return {"ts": ts, "venue": venue, "symbol": symbol, "side": side, "qty": qty, "price": price, "notional_usd": usd, "qty_src": src}


def test_clean_liquidation_rows_drops_old_parser_and_fixes_coinm():
    rows = [
        _row("binanceusdm", "BTCUSDT", 0.1, 90000.0, 9000.0, None),  # old parser: out
        _row("binanceusdm", "BTCUSD_PERP", 10, 90000.0, 900000.0, None),  # old parser COIN-M: out (not correctable)
        _row("binanceusdm", "BTCUSD_PERP", 10, 90000.0, 900000.0, "z"),  # COIN-M before 05.12: 10 x 100 USD
        _row("binanceusdm", "ETHUSD_PERP", 3, 3000.0, 9000.0, "z"),  # 3 x 10 USD
        _row("binanceusdm", "BTCUSD_PERP", 0.01, 90000.0, 1000.0, "z:coinm"),  # fixed parser: as is
        _row("binanceusdm", "BTCUSDT", 0.2, 90000.0, 18000.0, "z"),
        _row("bybit", "BTCUSDT", 0.3, 90000.0, 27000.0, None),  # the qty_src rule is Binance-only
    ]
    c = cal.clean_liquidation_rows(rows)
    assert [r["notional_usd"] for r in c["rows"]] == [1000.0, 30.0, 1000.0, 18000.0, 27000.0]
    assert c["old_parser"] == 2 and c["old_parser_usd"] == pytest.approx(909000.0)
    assert c["coinm_corrected"] == 2 and c["coinm_dropped"] == 0
    assert c["coinm_usd_raw"] == pytest.approx(909000.0) and c["coinm_usd_fixed"] == pytest.approx(1030.0)
    assert c["rows"][0]["qty"] == pytest.approx(1000.0 / 90000.0)
    assert rows[2]["notional_usd"] == 900000.0  # input rows are not modified


def test_bybit_trigger_price_lands_on_the_model_level():
    p, mm = 100.0, lm.MAINT_MARGIN
    for lev in (5.0, 25.0, 100.0):
        assert cal.bybit_trigger_price(p * (1 - 1 / lev), "sell") == pytest.approx(lm.liq_price(p, lev, "long"))
        assert cal.bybit_trigger_price(p * (1 + 1 / lev), "buy") == pytest.approx(lm.liq_price(p, lev, "short"))
    assert cal.bybit_trigger_price(p, "sell") == pytest.approx(p / (1 - mm))


def test_max_gap_s():
    assert cal.max_gap_s([], 0.0, 100.0) == 100.0
    assert cal.max_gap_s([10.0, 30.0, 95.0], 0.0, 100.0) == 65.0
    assert cal.max_gap_s([-5.0, 50.0, 200.0], 0.0, 100.0) == 50.0
