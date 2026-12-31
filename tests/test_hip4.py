import json
import math
from pathlib import Path

import pytest

from tradedesk.analytics.hip4 import (
    book_summary,
    daily_binaries,
    decode_coin,
    deribit_digital,
    encoding,
    last_candle_open,
    outcome_asset_id,
    outcome_coin,
    parse_description,
    parse_stamp,
    pick_candle,
    priced_in_window,
    recurring_series,
    series_inventory,
    top_levels,
)
from tradedesk.analytics.options import Smile
from tradedesk.analytics.pm_gap import model_probability
from tradedesk.analytics.pm_threshold import digital_above

FIX = json.loads((Path(__file__).parent / "fixtures" / "hip4_outcomes_2026-11-26.json").read_text())
H = 3_600_000


def test_encoding_matches_official_example():
    # asset-ID page: outcome 1, side 0 -> encoding 10 -> "#10", asset 100000010
    assert encoding(1, 0) == 10
    assert outcome_coin(1, 0) == "#10"
    assert outcome_asset_id(1, 0) == 100_000_010
    assert outcome_coin(47948, 1) == "#479481"
    with pytest.raises(ValueError):
        encoding(1, 2)


def test_decode_coin_roundtrip_and_rejects():
    assert decode_coin("#479480") == (47948, 0)
    assert decode_coin(outcome_coin(123, 1)) == (123, 1)
    assert decode_coin("#479482") is None  # side 2 is not valid
    assert decode_coin("BTC") is None
    assert decode_coin("#") is None


def test_parse_description_first_colon_only():
    d = parse_description("perp:xyz:ANT|seconds:180|threshold:83.55|other")
    assert d == {"perp": "xyz:ANT", "seconds": "180", "threshold": "83.55", "other": ""}
    assert parse_description(None) == {}


def test_parse_stamp_utc():
    assert parse_stamp("20261127-0600") == 1_795_759_200_000
    assert parse_stamp("2026-11-27") is None


def test_recurring_series_on_live_sample():
    rec = recurring_series(FIX["outcomeMeta"])
    by = {r["underlying"]: r for r in rec}
    assert set(by) == {"BTC", "ETH", "SOL", "HYPE"}
    btc = by["BTC"]
    assert btc["outcome"] == 47948 and btc["cls"] == "priceBinary" and btc["period"] == "1d"
    assert btc["target"] == pytest.approx(60789)
    assert btc["expiry_ms"] == parse_stamp("20261127-0600")
    assert (btc["coin_yes"], btc["coin_no"]) == ("#479480", "#479481")
    # deployer template outcomes are not recurring series
    assert all(r["outcome"] not in (46302, 41462, 45941) for r in rec)


def test_series_inventory_keys():
    inv = series_inventory(FIX["outcomeMeta"])
    assert inv["recurring:priceBinary:BTC:1d"] == 1
    assert inv["fox:template:priceTouch"] == 1
    assert sum(inv.values()) == len(FIX["outcomeMeta"]["outcomes"])


def test_book_summary_analytic():
    book = {
        "time": 1,
        "levels": [
            [{"px": "0.40", "sz": "100", "n": 1}, {"px": "0.30", "sz": "50", "n": 1}],
            [{"px": "0.42", "sz": "10", "n": 1}, {"px": "0.50", "sz": "20", "n": 1}],
        ],
    }
    s = book_summary(book, band=0.05)
    assert s["mid"] == pytest.approx(0.41)
    assert s["spread"] == pytest.approx(0.02)
    assert s["depth_bid_usd"] == pytest.approx(40 + 15)
    assert s["depth_ask_usd"] == pytest.approx(4.2 + 10)
    assert s["bid_band_usd"] == pytest.approx(40)  # 0.30 < 0.41 - 0.05
    assert s["ask_band_usd"] == pytest.approx(4.2)  # 0.50 > 0.41 + 0.05
    assert s["depth_bid_contracts"] == pytest.approx(150)


def test_book_summary_empty_and_one_sided():
    assert book_summary({"levels": [[], []]})["mid"] is None
    s = book_summary({"levels": [[{"px": "0.4", "sz": "1"}], []]})
    assert s["best_bid"] == 0.4 and s["mid"] is None and s["bid_band_usd"] is None
    assert book_summary(None)["n_bid_levels"] == 0


def test_book_summary_live_sample():
    s = book_summary(FIX["l2Book_479480"])
    assert s["n_bid_levels"] == 20 and s["n_ask_levels"] == 20
    assert s["best_bid"] == pytest.approx(0.32195)
    assert s["best_ask"] == pytest.approx(0.33796)
    assert 0 < s["spread"] < 0.05


def test_priced_in_window_bounds_and_no_lookahead():
    e = parse_stamp("20261127-0600")
    assert priced_in_window([e - 6 * H], e) and priced_in_window([e - 1 * H], e)
    assert not priced_in_window([e - 6 * H - 1, e - 1 * H + 1], e)
    # observations after the window end (expiry - 1 h) cannot turn an unpriced day into a priced one
    base: list[int] = []
    assert priced_in_window(base, e) is False
    late = [e - 1 * H + 1, e - 30 * 60_000, e, e + H]
    assert priced_in_window(base + late, e) is False
    # and an in-window observation keeps the day priced whatever comes after it
    assert priced_in_window([e - 3 * H] + late, e) is True


NOW_MS = 1_795_715_220_000  # 2026-11-26 17:47 UTC, the sample's fetch time
CANDLE_0550 = 1_795_672_200_000  # 2026-11-26 05:50 UTC


def test_daily_binaries_on_live_sample():
    rows = daily_binaries(FIX["outcomeMeta"], NOW_MS)
    assert [(r["outcome"], r["underlying"]) for r in rows] == [(47948, "BTC"), (47949, "ETH"), (47950, "SOL"), (47951, "HYPE")]
    assert daily_binaries(FIX["outcomeMeta"], parse_stamp("20261127-0600")) == []  # expired at its own expiry
    assert daily_binaries(None, NOW_MS) == []


def test_daily_binaries_drops_buckets_other_periods_and_odd_underlyings():
    def o(i, desc):
        return {"outcome": i, "description": desc}

    meta = {
        "outcomes": [
            o(1, "class:priceBinary|underlying:BTC|expiry:20261127-0600|targetPrice:60789|period:1d"),
            o(2, "class:priceBucket|underlying:BTC|expiry:20261127-0600|priceThresholds:1,2|period:1d"),
            o(3, "class:priceBinary|underlying:BTC|expiry:20261127-0600|targetPrice:60789|period:1w"),
            o(4, "class:priceBinary|underlying:btc; DROP|expiry:20261127-0600|targetPrice:60789|period:1d"),
            o(5, "class:priceBinary|underlying:ETH|expiry:20261127-0600|targetPrice:0|period:1d"),
            o(6, "class:priceBinary|underlying:ETH|expiry:bad|targetPrice:1694|period:1d"),
        ]
    }
    assert [r["outcome"] for r in daily_binaries(meta, NOW_MS)] == [1]


def test_top_levels_best_first_and_three_a_side():
    book = {"levels": [[{"px": "0.30", "sz": "1"}, {"px": "0.32", "sz": "2"}, {"px": "0.31", "sz": "3"}, {"px": "0.29", "sz": "4"}],
                       [{"px": "0.36", "sz": "5"}, {"px": "0.34", "sz": "6"}, {"px": "x", "sz": "1"}]]}  # fmt: skip
    assert top_levels(book) == {"bids": [[0.32, 2.0], [0.31, 3.0], [0.30, 1.0]], "asks": [[0.34, 6.0], [0.36, 5.0]]}
    assert top_levels(None) == {"bids": [], "asks": []}
    live = top_levels(FIX["l2Book_479480"])
    assert live["bids"][0] == [0.32195, 100.0] and live["asks"][0][0] == pytest.approx(0.33796)
    assert len(live["bids"]) == len(live["asks"]) == 3


def test_deribit_digital_flat_smile_is_digital_above():
    sm = Smile(60000.0, 0.01, [50000.0, 60000.0, 70000.0], [0.5, 0.5, 0.5])
    now_s, exp_s = 1_795_715_220, 1_795_759_200  # 12.2 h to the 06:00 expiry
    d = deribit_digital(sm, 61000.0, now_s, exp_s)
    tau = (exp_s - now_s) / (365 * 86400)
    flat = pytest.approx(digital_above(60000.0, 61000.0, 0.5, tau))
    # a flat smile has no slope: Breeden-Litzenberger and plain N(d2) coincide
    assert d == {"prob": flat, "prob_flat": flat, "iv": 0.5, "covered": True, "forward": 60000.0}
    s = 0.5 * math.sqrt(tau)  # analytic reference: N(d2), d2 = (ln(F/K) - s^2/2) / s ~ -0.895 for 12.2 h at 50 % vol
    assert d["prob"] == pytest.approx(0.5 * math.erfc(-((math.log(60000 / 61000) - s * s / 2) / s) / math.sqrt(2)))
    assert d["prob"] == pytest.approx(0.1855, abs=1e-4)
    assert deribit_digital(sm, 80000.0, now_s, exp_s)["covered"] is False
    assert deribit_digital(sm, 61000.0, exp_s, exp_s) is None  # expired
    assert deribit_digital(sm, 0.0, now_s, exp_s) is None


def test_deribit_digital_on_a_sloped_smile_is_the_pm_gap_probability():
    # put skew: IV falls with the strike (0.60 at 54k -> 0.40 at 66k), as on the live Deribit smiles
    sm = Smile(60000.0, 0.01, [54000.0, 57000.0, 60000.0, 63000.0, 66000.0], [0.60, 0.55, 0.50, 0.45, 0.40])
    now_s, exp_s = 1_795_715_220, 1_795_759_200
    tau = (exp_s - now_s) / (365 * 86400)
    for k in (59000.0, 60500.0, 61000.0):
        d = deribit_digital(sm, k, now_s, exp_s)
        want = model_probability(sm, "above", k, now_s, exp_s)  # what polymarket_options_gap stores
        assert d["prob"] == pytest.approx(want["prob"]) and d["iv"] == pytest.approx(want["iv"])
        assert d["prob_flat"] == pytest.approx(digital_above(60000.0, k, d["iv"], tau))
        # dIV/dK < 0 lifts P(S > K) above N(d2) by vega * |slope| (about 1-1.5 pp here), far beyond rounding
        assert d["prob"] - d["prob_flat"] > 0.005


@pytest.mark.parametrize("strike", [float("inf"), float("nan"), -1.0])
def test_deribit_digital_rejects_non_finite_strikes(strike):
    sm = Smile(60000.0, 0.01, [50000.0, 60000.0, 70000.0], [0.5, 0.5, 0.5])
    assert deribit_digital(sm, strike, 1_795_715_220, 1_795_759_200) is None


def test_untrusted_outcome_ids_and_targets_are_skipped():
    good = "class:priceBinary|underlying:BTC|expiry:20261127-0600|targetPrice:60789|period:1d"
    outs = [{"outcome": o, "description": good} for o in (-1, True, 2**59, 10**30, 7)]
    outs.append({"outcome": 8, "description": good.replace("60789", "1e400")})  # float -> inf
    outs.append({"outcome": 9, "description": good.replace("60789", "inf")})
    meta = {"outcomes": outs}
    assert [r["outcome"] for r in recurring_series(meta)] == [7, 8, 9]  # no ValueError from encoding(-1)
    assert [r["outcome"] for r in daily_binaries(meta, NOW_MS)] == [7]
    assert [r["outcome"] for r in daily_binaries({"outcomes": [{"outcome": 2**59 - 1, "description": good}]}, NOW_MS)] == [2**59 - 1]


def test_non_finite_levels_are_left_out():
    bids = [{"px": "inf", "sz": "5"}, {"px": "0.31", "sz": "2"}]
    book = {"levels": [bids, [{"px": "0.35", "sz": "Infinity"}, {"px": "0.36", "sz": "1"}]]}
    assert top_levels(book) == {"bids": [[0.31, 2.0]], "asks": [[0.36, 1.0]]}
    s = book_summary(book)
    assert (s["best_bid"], s["best_ask"]) == (0.31, 0.36) and math.isfinite(s["depth_bid_usd"])


def test_last_candle_open_boundaries():
    assert last_candle_open(NOW_MS) == CANDLE_0550
    # the minute closes at +60 s; it is read only 90 s later so an unfinished candle is never frozen
    assert last_candle_open(CANDLE_0550 + 150_000) == CANDLE_0550
    assert last_candle_open(CANDLE_0550 + 149_999) == CANDLE_0550 - 86_400_000  # still settling: yesterday's
    assert last_candle_open(CANDLE_0550 + 60_000) == CANDLE_0550 - 86_400_000  # just closed: not yet
    assert last_candle_open(CANDLE_0550 + 60_000, settle_ms=0) == CANDLE_0550


def test_pick_candle_validates():
    c = {"t": CANDLE_0550, "T": CANDLE_0550 + 59_999, "o": "61000", "h": "61010.5", "l": "60990", "c": "61005", "v": "12.5", "n": 300}
    assert pick_candle([c], CANDLE_0550) == {
        "open_ms": CANDLE_0550, "open": 61000.0, "high": 61010.5, "low": 60990.0, "close": 61005.0, "volume": 12.5, "trades": 300,
    }  # fmt: skip
    assert pick_candle([c], CANDLE_0550 + 60_000) is None
    assert pick_candle([dict(c, c="NaN")], CANDLE_0550) is None
    assert pick_candle([dict(c, l="0")], CANDLE_0550) is None
    assert pick_candle([dict(c, n=2**63)], CANDLE_0550)["trades"] is None  # would overflow a SQLite INTEGER
    assert pick_candle(None, CANDLE_0550) is None
