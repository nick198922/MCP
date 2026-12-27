"""analytics.liq_map_model: liquidation levels, the OI replay and the binned map (card IDEA-20261211-free-liq-map)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from tradedesk.analytics import liq_map_model as lm
from tradedesk.providers.binance_vision import parse_metrics_zip

FIXTURE = Path(__file__).parent / "fixtures" / "binance_vision_BTCUSDT-metrics-2025-10-10_2100-2135_2026-10-24.zip"
W = dict(lm.LEVERAGE_BUCKETS)


def _levels(entry: float, side: str) -> dict[float, float]:
    return {lev: lm.liq_price(entry, lev, side) for lev in W}


def test_liq_price_is_the_isolated_margin_formula():
    mmr = lm.MAINT_MARGIN
    for lev in (5.0, 10.0, 25.0, 50.0, 100.0):
        long_ = lm.liq_price(100.0, lev, "long")
        short = lm.liq_price(100.0, lev, "short")
        assert long_ == pytest.approx(100.0 * (1 - 1 / lev) / (1 - mmr), rel=1e-12)
        assert short == pytest.approx(100.0 * (1 + 1 / lev) / (1 + mmr), rel=1e-12)
        # at the level the margin left equals the maintenance margin of the position value there
        assert 100.0 / lev + (long_ - 100.0) == pytest.approx(mmr * long_, rel=1e-9)
        assert 100.0 / lev - (short - 100.0) == pytest.approx(mmr * short, rel=1e-9)
    assert lm.liq_price(100.0, 10.0, "long", mmr=0.0) == pytest.approx(90.0)  # no maintenance margin: p (1 - 1/L)
    with pytest.raises(ValueError):
        lm.liq_price(100.0, 250.0, "long")  # 1/L = 0.4 % < mmr 0.5 %: liquidated at once
    with pytest.raises(ValueError):
        lm.liq_price(100.0, 10.0, "flat")


def test_weights_sum_to_one_and_every_bucket_is_valid():
    assert sum(W.values()) == pytest.approx(1.0)
    assert all(lm.MAINT_MARGIN < 1 / lev for lev in W)
    with pytest.raises(ValueError):
        lm.simulate([0, 1], [1, 2], [1, 1], now=1, buckets=((10.0, 0.5),))


def test_single_oi_increase_puts_levels_exactly_at_the_formula():
    """Analytical reference: one OI rise of 10 coins at p = 100 -> for each bucket a long of 10 w at p (1 - 1/L) / (1 - mmr)
    and a short of 10 w at p (1 + 1/L) / (1 + mmr); the 100 coins held before stay untracked."""
    book = lm.simulate([0, 300], [100.0, 110.0], [100.0, 100.0], now=300)
    longs = {c["leverage"]: c for c in book["cohorts"] if c["side"] == "long"}
    shorts = {c["leverage"]: c for c in book["cohorts"] if c["side"] == "short"}
    assert set(longs) == set(shorts) == set(W)
    for lev, w in W.items():
        assert longs[lev]["level"] == pytest.approx(100.0 * (1 - 1 / lev) / (1 - lm.MAINT_MARGIN), rel=1e-12)
        assert shorts[lev]["level"] == pytest.approx(100.0 * (1 + 1 / lev) / (1 + lm.MAINT_MARGIN), rel=1e-12)
        assert longs[lev]["coins"] == pytest.approx(10.0 * w) and shorts[lev]["coins"] == pytest.approx(10.0 * w)
        assert longs[lev]["entry"] == 100.0
    assert book["tracked"] == pytest.approx([10.0, 10.0]) and book["untracked"] == pytest.approx([100.0, 100.0])
    assert book["ts"] == 300 and book["points"] == 2

    m = lm.model_map([0, 300], [100.0, 110.0], [100.0, 100.0], now=300, bin_frac=0.0025, window=0.10)
    lvl = lm.liq_price(100.0, 25.0, "long")  # 96.48..: bin k = floor((lvl / 100 - 1) / 0.0025) = -15
    b = next(x for x in m["bins"] if x["k"] == math.floor((lvl / 100 - 1) / 0.0025))
    assert b["lo"] <= lvl < b["hi"] and b["long_usd"] == pytest.approx(10.0 * W[25.0] * lvl) and b["short_usd"] == 0
    # 5x long (-19.6 %) and 5x short (+19.4 %) lie beyond the +-10 % window
    assert m["beyond_below"][0] == pytest.approx(10.0 * W[5.0] * lm.liq_price(100.0, 5.0, "long"))
    assert m["beyond_above"][1] == pytest.approx(10.0 * W[5.0] * lm.liq_price(100.0, 5.0, "short"))
    in_bins = sum(x["long_usd"] + x["short_usd"] for x in m["bins"])
    total = m["total_long_usd"] + m["total_short_usd"]
    assert in_bins + sum(m["beyond_below"]) + sum(m["beyond_above"]) == pytest.approx(total)
    assert m["untracked_share"] == pytest.approx(100 / 110)


def test_oi_drop_closes_tracked_and_untracked_proportionally():
    book = lm.simulate([0, 300, 600], [100.0, 110.0, 99.0], [100.0, 100.0, 100.0], now=600)
    assert book["tracked"] == pytest.approx([9.0, 9.0])  # 10 x 99 / 110
    assert book["untracked"] == pytest.approx([90.0, 90.0])
    assert sum(c["coins"] for c in book["cohorts"] if c["side"] == "long") == pytest.approx(9.0)


def test_crossed_levels_are_liquidated_and_explain_part_of_the_oi_drop():
    l100 = lm.liq_price(100.0, 100.0, "long")  # 99.497
    l50 = lm.liq_price(100.0, 50.0, "long")  # 98.49
    # price falls between the 100x and the 50x long levels, OI falls by 0.5 coins
    book = lm.simulate([0, 300, 600], [100.0, 110.0, 109.5], [100.0, 100.0, (l100 + l50) / 2], now=600)
    first = {c["leverage"] for c in book["cohorts"] if c["side"] == "long" and c["entry"] == 100.0}
    assert first == set(W) - {100.0}  # the 100x longs opened at 100 are gone
    liq = 10.0 * W[100.0]  # 1 coin liquidated: more than the 0.5 drop, so new longs fill the gap at the new price
    assert book["liquidated_usd"][0] == pytest.approx(liq * l100) and book["liquidated_usd"][1] == 0
    assert book["tracked"][0] + book["untracked"][0] == pytest.approx(109.5)  # each side always holds the observed OI
    assert book["tracked"][1] + book["untracked"][1] == pytest.approx(109.5)
    new = [c for c in book["cohorts"] if c["side"] == "long" and c["entry"] == pytest.approx((l100 + l50) / 2)]
    assert sum(c["coins"] for c in new) == pytest.approx(liq - 0.5)
    # shorts: no liquidation, the drop of 0.5 closes 0.5 / 110 of every short
    assert sum(c["coins"] for c in book["cohorts"] if c["side"] == "short") == pytest.approx(10.0 * 109.5 / 110)


def test_now_cuts_the_series_and_bad_points_are_skipped():
    ts, oi, px = [0, 300, 600], [100.0, 110.0, 130.0], [100.0, 100.0, 100.0]
    assert lm.simulate(ts, oi, px, now=300)["tracked"] == pytest.approx([10.0, 10.0])
    bad = lm.simulate([0, 300, 450, 600], [100.0, 110.0, float("nan"), -1.0], [100.0, 100.0, 100.0, 100.0], now=600)
    assert bad["points"] == 2 and bad["tracked"] == pytest.approx([10.0, 10.0])
    with pytest.raises(ValueError):
        lm.simulate(ts, oi, px, now=-1)
    with pytest.raises(ValueError):
        lm.simulate([0], [1.0, 2.0], [1.0], now=1)


def test_long_series_renormalises_without_drift():
    """Thousands of proportional closes shrink the lazy scale below 1e-6: sizes are rescaled, OI is still matched."""
    n = 4000
    ts = [i * 300 for i in range(n)]
    oi = [100.0 * (1.5 if i % 2 else 1.0) for i in range(n)]
    px = [100.0 + (i % 7) * 0.01 for i in range(n)]
    book = lm.simulate(ts, oi, px, now=ts[-1])
    assert book["tracked"][0] + book["untracked"][0] == pytest.approx(oi[-1], rel=1e-9)
    assert sum(c["coins"] for c in book["cohorts"] if c["side"] == "long") == pytest.approx(book["tracked"][0], rel=1e-9)
    assert all(math.isfinite(c["coins"]) and c["coins"] >= 0 for c in book["cohorts"])


def test_real_sample_2025_10_10_cascade():
    """Binance BTCUSDT metrics 21:00-21:35 UTC on 2025-10-10 (the cascade): OI falls in every interval but one (+137.249
    BTC at 21:15). Those positions are the only modelled ones; the drop to 104 393 at 21:20 liquidates the 100x, 50x and
    25x longs, no later price reaches a short level."""
    rows = parse_metrics_zip(FIXTURE.read_bytes())
    ts, oi, px = lm.series_from_metrics(rows)
    assert len(ts) == 8
    assert ts[0] == rows[0][0] / 1000 + 300  # after 2024-03-04 a row is observed 5 min after create_time
    assert px[3] == pytest.approx(rows[3][2] / rows[3][1]) and px[3] == pytest.approx(104393.2, abs=0.01)
    book = lm.simulate(ts, oi, px, now=ts[-1])
    rise = oi[2] - oi[1]
    assert rise == pytest.approx(137.249, abs=1e-6)
    longs = {c["leverage"]: c for c in book["cohorts"] if c["side"] == "long"}
    shorts = {c["leverage"]: c for c in book["cohorts"] if c["side"] == "short"}
    assert set(longs) == {5.0, 10.0} and set(shorts) == set(W)
    assert all(c["entry"] == pytest.approx(px[2]) for c in book["cohorts"])
    liq = rise * (W[25.0] + W[50.0] + W[100.0])
    assert book["liquidated_usd"][0] == pytest.approx(sum(rise * W[lev] * lm.liq_price(px[2], lev, "long") for lev in (25.0, 50.0, 100.0)))
    # longs: the 21:20 drop net of the liquidated coins closes the rest proportionally, then plain OI ratios
    assert book["tracked"][0] == pytest.approx(rise * (W[5.0] + W[10.0]) * oi[-1] / (oi[2] - liq), rel=1e-9)
    assert book["tracked"][1] == pytest.approx(rise * oi[-1] / oi[2], rel=1e-9)  # shorts: OI ratio only
    m = lm.model_map(ts, oi, px, now=ts[-1])
    assert m["price"] == pytest.approx(px[-1])
    k = {x["k"]: x for x in m["bins"]}
    l10 = lm.liq_price(px[2], 10.0, "long")
    assert k[math.floor((l10 / px[-1] - 1) / lm.BIN_FRAC)]["long_usd"] == pytest.approx(longs[10.0]["coins"] * l10)
    for lev in (25.0, 50.0, 100.0):
        s = lm.liq_price(px[2], lev, "short")
        assert k[math.floor((s / px[-1] - 1) / lm.BIN_FRAC)]["short_usd"] == pytest.approx(shorts[lev]["coins"] * s)
    assert m["beyond_below"][0] == pytest.approx(longs[5.0]["coins"] * longs[5.0]["level"])  # 5x long at -19 %
    assert m["untracked_share"] > 0.99


def test_series_from_metrics_drops_bad_rows_and_duplicates():
    rows = [
        [1_760_000_000_000.0, 10.0, 1000.0],
        [1_760_000_000_000.0, 20.0, 2200.0],
        [1_760_000_300_000.0, 0.0, 5.0],
        [1.0, float("inf"), 1.0],
    ]
    ts, oi, px = lm.series_from_metrics(rows)
    assert ts == [1_760_000_300.0] and oi == [20.0] and px == [110.0]
    assert lm.series_from_metrics([]) == ([], [], [])
    # a reissued file (2026-12) is observed at its stamp; the default is the first-version rule (+5 min after 2024-03-04)
    ts0, oi0, px0 = lm.series_from_metrics(rows, lag_ms=0)
    assert ts0 == [1_760_000_000.0] and oi0 == [20.0] and px0 == [110.0]


def test_series_from_metrics_takes_per_file_times():
    """Item 625: rows of two daily files with different stamp lags (first version +5 min, reissued 0), each timed by
    its own lag; ``obs_ms`` wins over ``lag_ms`` and bad rows drop with their times."""
    day = 86_400_000
    old = [[1_760_054_100_000.0, 10.0, 1000.0]]  # first-version file, 2025-10-09 23:55 -> observed 24:00
    new = [[1_760_054_400_000.0 + 300_000, 11.0, 1210.0], [1_760_054_400_000.0 + 600_000, 0.0, 1.0]]  # reissued, lag 0
    obs = [old[0][0] + 300_000, new[0][0], new[1][0]]
    ts, oi, px = lm.series_from_metrics(old + new, lag_ms=day, obs_ms=obs)
    assert ts == [1_760_054_400.0, 1_760_054_700.0] and oi == [10.0, 11.0] and px == [100.0, 110.0]
    with pytest.raises(ValueError, match="one time per row"):
        lm.series_from_metrics(old + new, obs_ms=obs[:2])
