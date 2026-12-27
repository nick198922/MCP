"""Tests for analytics/savage_margin_class.py (card IDEA-20261227-savage-margin-shorts, item 1)."""

from __future__ import annotations

import math

import pytest

from tradedesk.analytics.savage_margin_class import (
    DAY_MS,
    MINUTE_MS,
    class_verdict,
    coinglass_daily_rate,
    cost_r,
    entry_time_ms,
    fill_minute,
    is_margin_row,
    journal_r,
    lead_price,
    outcome_class,
    simulate_short,
    stream_margin_shorts,
    venue_order,
)

T0 = 1_748_000_000_000 // MINUTE_MS * MINUTE_MS


def test_is_margin_row_reads_both_columns():
    assert is_margin_row({"Factors open": "Margin Data"})
    assert is_margin_row({"Factors open": "SMT", "Screeners": "margin data,Korgi"})
    assert not is_margin_row({"Factors open": "SMT", "Screeners": ""})
    assert not is_margin_row({})


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"Risk %": "0.005", "Profit %": "0.011", "Result": "TP"}, (2.2, "both")),
        ({"Risk %": "0.005", "Profit %": "-0.005", "Result": "SL"}, (-1.0, "both")),
        ({"Risk %": "0.005", "Profit %": "", "Result": "BE"}, (0.0, "be_empty")),
        ({"Risk %": "0.005", "Profit %": "", "Result": "Early exit,BE"}, (0.0, "be_empty")),
        ({"Risk %": "0.005", "Profit %": "", "Result": "Part fix,BE"}, (None, "unknown")),
        ({"Risk %": "", "Profit %": "0.01", "Result": "TP"}, (None, "no_risk")),
        ({"Risk %": "0", "Profit %": "0.01", "Result": "TP"}, (None, "no_risk")),
    ],
)
def test_journal_r(row, expected):
    r, status = journal_r(row)
    assert status == expected[1]
    if expected[0] is None:
        assert r is None
    else:
        assert r == pytest.approx(expected[0])


def test_outcome_class():
    assert outcome_class("SL") == "sl"
    assert outcome_class("BE") == "be"
    assert outcome_class("BE,Early exit") == "be"
    assert outcome_class("Part fix,BE") == "win"
    assert outcome_class("Target 1,Target 2,TP") == "win"
    assert outcome_class("") == "other"


def test_cost_r_analytic():
    # 0.14 % fees + 0.1 %/day x 2 days = 0.34 % of notional, stop 2 % -> 0.17 R
    assert cost_r(0.02, borrow_daily=0.001, hold_days=2.0) == pytest.approx(0.17)
    assert cost_r(0.01) == pytest.approx(0.14)
    with pytest.raises(ValueError):
        cost_r(0.0)
    with pytest.raises(ValueError):
        cost_r(0.01, hold_days=-1)


def test_coinglass_rate_point_in_time_and_units():
    rows = [{"time": 0, "interest_rate": 0.05}, {"time": DAY_MS, "interest_rate": 0.10}]
    assert coinglass_daily_rate(rows, DAY_MS + 5) == pytest.approx(0.001)  # percent per day -> fraction
    assert coinglass_daily_rate(rows, DAY_MS - 1) == pytest.approx(0.0005)
    later = [*rows, {"time": 2 * DAY_MS, "interest_rate": 9.0}]
    assert coinglass_daily_rate(later, DAY_MS + 5) == coinglass_daily_rate(rows, DAY_MS + 5)
    assert coinglass_daily_rate(rows, 10 * DAY_MS) is None  # stale
    assert coinglass_daily_rate([], DAY_MS) is None


def test_lead_price():
    assert lead_price(0.19104) == pytest.approx(0.19104)
    assert lead_price("≈0.02499 (grey axis label next to the price on t01212, 14:19:01)") == pytest.approx(0.02499)
    assert lead_price("0.02640 (red axis label)") == pytest.approx(0.0264)
    assert lead_price("14:19 entry") is None
    assert lead_price("after the stream") is None
    assert lead_price(None) is None
    assert lead_price(True) is None


def test_entry_time_ms():
    base = entry_time_ms({"entry_time_utc": "≈14:17-14:18"}, "2026-05-25")
    assert base == entry_time_ms({"entry_time_utc": "2026-05-25T14:17"}, "2026-01-01")
    assert entry_time_ms({"entry_window_utc": ["2026-05-25T14:22", "2026-05-25T14:24"]}, "2026-05-25") == base + 5 * MINUTE_MS
    assert entry_time_ms({"entry_time_utc": None}, "2026-05-25") is None


def _notes(trades, date="2026-05-25"):
    return {"id": "abc", "date": date, "live_trades": trades, "pre_stream_trades": "text only"}


def test_stream_margin_shorts_selection_and_drops():
    good = {
        "n": 1,
        "asset": "SAGA",
        "side": "short",
        "label": "SAGA margin short",
        "entry_price": None,
        "entry_price_basis": "≈0.02499 (grey label)",
        "entry_time_utc": "≈14:17-14:18",
        "stop": "0.02640 (red label)",
        "targets": "≈0.02347 (grey label)",
        "exchange": "Bybit (probably)",
    }
    by_journal = {**good, "n": 2, "asset": "PHA", "label": "PHA short", "exchange": ""}
    no_stop = {**good, "n": 3, "stop": None}
    not_margin = {**good, "n": 4, "asset": "EIGEN", "label": "EIGEN short"}
    major = {**good, "n": 5, "asset": "BTC"}
    long_ = {**good, "n": 6, "side": "long"}
    stop_below = {**good, "n": 7, "stop": "0.0200"}
    trades, why = stream_margin_shorts(_notes([good, by_journal, no_stop, not_margin, major, long_, stop_below]), {("2026-05-25", "PHA")})
    assert [(t.asset, t.margin_by) for t in trades] == [("SAGA", "text"), ("PHA", "journal")]
    assert trades[0].target == pytest.approx(0.02347)
    assert trades[0].stop_frac == pytest.approx((0.0264 - 0.02499) / 0.02499)
    assert why == {"no stop": 1, "alt short, not margin": 1, "stop not above entry within bounds": 1}


def test_stream_margin_shorts_schema_variants():
    t = {
        "n": 1,
        "asset": "ZAMA",
        "side": "short",
        "notion": "453 ZAMA Short, Margin Data, BE",
        "entry": "0.825",
        "stop": "0.837",
        "target": "0.80 (tool)",
        "entry_utc": "2025-09-04 14:10:17-14:10:37 (arrow at 07:52)",
    }
    trades, why = stream_margin_shorts(_notes([t], date="2025-09-04"), set())
    assert why == {}
    (x,) = trades
    assert (x.entry, x.stop, x.target) == (pytest.approx(0.825), pytest.approx(0.837), pytest.approx(0.80))
    assert x.t_ms == entry_time_ms({"entry_time_utc": "14:10"}, "2025-09-04")


def test_lead_price_list_takes_first_element():
    assert lead_price([0.4617, 0.4283, 0.3470]) == pytest.approx(0.4617)
    assert lead_price(["0.10328 (tool)", 0.09]) == pytest.approx(0.10328)
    assert lead_price(["T1 58,636.2 (2.1-2.5R)", "T2 59,376"]) is None  # text first: excluded, as registered
    assert lead_price([]) is None


def test_stream_margin_shorts_list_target_real_shape():
    # shape of streams/vV0lOajTMts/notes.json (targets as a list of numbers, targets_basis text), no notes id
    t = {
        "n": 2,
        "asset": "KAITOUSDT",
        "side": "short",
        "label": "KAITO margin short",
        "entry_price": 0.5038,
        "entry_time_utc": "16:22",
        "stop": 0.5501,
        "targets": [0.4617, 0.4283, 0.3470],
        "targets_basis": "red label 0.4617 = take-profit order; green Target 1 line 0.4283; tool target 0.3470",
    }
    notes = {"date": "2025-06-10", "live_trades": [t]}
    (x,), why = stream_margin_shorts(notes, set(), stream_id="vV0lOajTMts")
    assert why == {}
    assert x.target == pytest.approx(0.4617)
    assert x.stream_id == "vV0lOajTMts"
    (y,), _ = stream_margin_shorts({**notes, "id": "own"}, set(), stream_id="dir")
    assert y.stream_id == "own"


def test_borrow_fails_loudly_without_coinglass_files(tmp_path, monkeypatch):
    import gzip
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import verify_savage_margin_class as v

    with pytest.raises(SystemExit):
        v.Borrow(tmp_path / "absent")
    with pytest.raises(SystemExit):
        v.Borrow(tmp_path)  # exists, but no borrow files
    with gzip.open(tmp_path / "borrow_binance_GALA_1d.json.gz", "wt") as fh:
        json.dump({"rows": [{"time": v.day_ms("2025-06-10"), "interest_rate": 0.1}]}, fh)
    b = v.Borrow(tmp_path)
    assert b.daily("GALA", "2025-06-10") == pytest.approx(0.001)
    assert b.daily("GALA", "2025-07-30") == pytest.approx(v.FLAT_APR / 365.0)
    assert b.daily("NOPE", "2025-06-10") == pytest.approx(v.FLAT_APR / 365.0)
    assert dict(b.stats) == {"coinglass": 1, "flat APR: no rate on date": 1, "flat APR: no coin file": 1}
    monkeypatch.setenv("TRADEDESK_COINGLASS_DIR", str(tmp_path))
    assert v.default_coinglass_dir() == str(tmp_path)
    monkeypatch.delenv("TRADEDESK_COINGLASS_DIR")
    assert v.default_coinglass_dir() == "/home/tradedesk/private/data/coinglass"


def test_norm_asset():
    from tradedesk.analytics.savage_margin_class import norm_asset

    assert norm_asset("PARTIUSDT") == "PARTI"
    assert norm_asset("BINANCE:PARTIUSDT.P") == "PARTI"
    assert norm_asset("saga") == "SAGA"
    assert norm_asset("1000TURBOUSDT.P (chart, venue not shown)") == "1000TURBO"
    assert norm_asset("USDT") == "USDT"
    assert norm_asset(None) == ""


def test_venue_order():
    assert venue_order("Bybit (probably)")[0] == "bybit_perp"
    assert venue_order("Binance margin")[0] == "binance_spot"
    assert venue_order("Binance perp (.P chart)")[0] == "binance_um"
    assert venue_order("")[0] == "binance_spot"


def _bars(rows):
    return [(T0 + i * MINUTE_MS, h, low) for i, (h, low) in enumerate(rows)]


def test_fill_minute():
    b = _bars([(10.0, 9.8), (10.2, 10.0), (10.5, 10.3)])
    assert fill_minute(b, 10.1, T0 + MINUTE_MS, before_min=0, after_min=0) == (True, T0 + MINUTE_MS)
    assert fill_minute(b, 10.4, T0, before_min=0, after_min=1) == (False, None)
    assert fill_minute(b, 10.4, T0, before_min=0, after_min=2) == (True, T0 + 2 * MINUTE_MS)
    assert fill_minute(b, 10.0, T0 + 2 * MINUTE_MS, before_min=5) == (True, T0)  # first bar holding it
    assert fill_minute(b, 10.0, T0 + 100 * MINUTE_MS) == (None, None)
    # bars after the window never change the answer
    assert fill_minute([*b, (T0 + 99 * MINUTE_MS, 11.0, 10.4)], 10.4, T0, before_min=0, after_min=1) == (False, None)


def test_entry_time_window_keys():
    assert entry_time_ms({"entry_time_window_utc": "15:47-15:57 (after …)"}, "2026-01-02") == entry_time_ms(
        {"entry_time_utc": "15:47"}, "2026-01-02"
    )
    assert entry_time_ms({"entry_time_utc": "None", "time_utc": "≈20:15 ±15"}, "2026-01-02") == entry_time_ms(
        {"entry_time_utc": "20:15"}, "2026-01-02"
    )


def test_simulate_short_stop_target_time():
    # entry 10, stop 11, target 8 -> target pays 2R
    b = _bars([(10.5, 9.5), (10.2, 7.9), (12.0, 7.0)])
    r = simulate_short(b, 10.0, 11.0, 8.0, T0, T0 + 10 * MINUTE_MS)
    assert r == {"exit": "target", "r": pytest.approx(2.0), "exit_ms": T0 + 2 * MINUTE_MS}
    # both in one bar -> stop
    r = simulate_short(_bars([(11.0, 7.5)]), 10.0, 11.0, 8.0, T0, T0 + 10 * MINUTE_MS)
    assert r["exit"] == "stop" and r["r"] == -1.0
    # no touch -> time exit at the last bar's mid (9.7 + 9.3) / 2 = 9.5 -> 0.5 R
    r = simulate_short(_bars([(10.5, 9.5), (9.6, 9.2), (9.7, 9.3)]), 10.0, 11.0, None, T0, T0 + 3 * MINUTE_MS)
    assert r["exit"] == "time" and r["r"] == pytest.approx(0.5) and r["exit_ms"] == T0 + 3 * MINUTE_MS
    assert simulate_short([], 10.0, 11.0, None, T0, T0 + MINUTE_MS) is None
    with pytest.raises(ValueError):
        simulate_short(b, 10.0, 9.0, None, T0, T0 + MINUTE_MS)


def test_simulate_short_ignores_bars_after_exit_and_window():
    head = [(10.5, 9.5), (10.2, 7.9)]
    a = simulate_short(_bars([*head, (12.0, 7.0)]), 10.0, 11.0, 8.0, T0, T0 + 10 * MINUTE_MS)
    b = simulate_short(_bars([*head, (50.0, 0.1), (99.0, 0.01)]), 10.0, 11.0, 8.0, T0, T0 + 10 * MINUTE_MS)
    assert a == b
    # bars at or after end_ms never change a time exit
    c = simulate_short(_bars([(10.5, 9.5), (9.6, 9.2), (99.0, 0.1)]), 10.0, 11.0, None, T0, T0 + 2 * MINUTE_MS)
    d = simulate_short(_bars([(10.5, 9.5), (9.6, 9.2), (1.0, 0.5)]), 10.0, 11.0, None, T0, T0 + 2 * MINUTE_MS)
    assert c == d and c["r"] == pytest.approx(0.6)


def test_class_verdict():
    assert class_verdict(-0.3, (-0.5, -0.1), auditable=False, n=100) == "✗"
    assert class_verdict(0.4, (0.2, 0.6), auditable=False, n=400) == "◯"
    assert class_verdict(0.4, (0.2, 0.6), auditable=True, n=40) == "✓"
    assert class_verdict(0.4, (0.2, 0.6), auditable=True, n=10) == "◯"
    assert class_verdict(0.1, (-0.1, 0.3), auditable=True, n=40) == "≈"
    assert class_verdict(-0.1, (-0.3, 0.1), auditable=True, n=40) == "◯"
    assert class_verdict(math.nan, None, auditable=True, n=0) == "◯"
