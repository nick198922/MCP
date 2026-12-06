"""Pure reconciliation helpers of the Coinalyze-vs-venue check (analytics/coinalyze_recon.py)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradedesk.analytics.coinalyze_recon import (
    DAY,
    HOUR,
    as_of_seconds,
    best_key,
    compare_pairs,
    compare_series,
    coverage,
    funding_candidates_by_day,
    hourly_funding_check,
    informative_days,
    liquidation_sum_check,
    mismatch_breakdown,
    pick_by_interval,
    settlement_hours,
    settlements_per_day,
    stale_reference,
    verdict,
    within,
)

D0 = 1_795_651_200  # 2026-11-26 00:00 UTC


def test_coverage_counts_gaps_duplicates_and_misaligned():
    ts = [D0, D0 + DAY, D0 + DAY, D0 + 3 * DAY, D0 + 3 * DAY + 60]
    c = coverage(ts, last_settled_day=D0 + 3 * DAY)
    assert c["rows"] == 5 and c["distinct"] == 4 and c["duplicates"] == 1
    assert c["first"] == D0 and c["last"] == D0 + 3 * DAY + 60
    assert c["missing"] == [D0 + 2 * DAY] and c["missing_days"] == 1
    assert c["misaligned"] == 1 and c["has_last_settled"] is True
    assert coverage([D0], last_settled_day=D0 + DAY)["has_last_settled"] is False


def test_coverage_empty():
    c = coverage([], last_settled_day=D0)
    assert c["rows"] == 0 and c["first"] is None and c["has_last_settled"] is False


def test_funding_candidates_three_settlements_a_day():
    # 8 h venue: settlements at 00, 08, 16 UTC of D and 00 of D+1
    s = [(D0, 0.0001), (D0 + 8 * 3600, 0.0003), (D0 + 16 * 3600, -0.0002), (D0 + DAY, 0.00005)]
    c = funding_candidates_by_day(s)
    d = c[D0]
    assert d["first_in_day"] == 0.0001 and d["last_in_day"] == -0.0002
    assert d["max_in_day"] == 0.0003 and d["min_in_day"] == -0.0002
    assert d["mean_in_day"] == pytest.approx(0.0002 / 3)
    assert d["next_first"] == 0.00005
    # the day before D only has next_first (D's first settlement); D+1 has its own but no next
    assert c[D0 - DAY] == {"next_first": 0.0001}
    assert "next_first" not in c[D0 + DAY] and c[D0 + DAY]["last_in_day"] == 0.00005


def test_funding_candidates_prev_last_and_repeated_timestamp():
    s = [(D0 - DAY + 16 * 3600, 0.0004), (D0, 0.0001), (D0, 0.0002), (D0 + 8 * 3600, 0.0003)]
    c = funding_candidates_by_day(s)
    # the repeated 00:00 stamp keeps the last rate given
    assert c[D0]["first_in_day"] == 0.0002 and c[D0]["mean_in_day"] == pytest.approx(0.00025)
    assert c[D0]["prev_last"] == 0.0004 and "prev_last" not in c[D0 - DAY]
    # the day after the last settlement only carries prev_last
    assert c[D0 + DAY] == {"prev_last": 0.0003}


def test_settlements_per_day():
    ts = [D0, D0 + 8 * 3600, D0 + 16 * 3600, D0 + 16 * 3600, D0 + DAY, D0 + 2 * DAY + 3600]
    assert settlements_per_day(ts) == {1: 2, 3: 1}
    assert settlements_per_day([]) == {}


def test_informative_days():
    cands = {
        D0: {"first_in_day": 0.0001, "last_in_day": 0.0003, "max_in_day": 0.0003},  # last == max: not informative
        D0 + DAY: {"first_in_day": 0.0001, "last_in_day": 0.0002, "max_in_day": 0.0004},
        D0 + 2 * DAY: {"first_in_day": 0.0001},  # no last_in_day: not counted
    }
    r = informative_days(cands, [D0, D0 + DAY, D0 + 2 * DAY, D0 + 9 * DAY], "last_in_day", 2e-8)
    assert r == {"n": 2, "informative": 1}


def test_mismatch_breakdown_prev_last_base_and_range():
    cands = {
        # matches the expected first_in_day
        D0: {"first_in_day": 0.0002, "max_in_day": 0.0003, "min_in_day": 0.0001, "prev_last": 0.0005},
        # carried rate, distinguishable: prev_last 0.0005 is neither 1e-4 nor the day's first; above the day's max
        D0 + DAY: {"first_in_day": 0.0002, "max_in_day": 0.0003, "min_in_day": 0.0002, "prev_last": 0.0005},
        # prev_last == base rate: "carried" and "base" cannot be told apart
        D0 + 2 * DAY: {"first_in_day": 0.0003, "max_in_day": 0.0003, "min_in_day": 0.0003, "prev_last": 0.0001},
        # neither: some other value, inside the day's range
        D0 + 3 * DAY: {"first_in_day": 0.0001, "max_in_day": 0.0004, "min_in_day": 0.0001, "prev_last": 0.0007},
    }
    ours = {D0: 0.0002, D0 + DAY: 0.0005, D0 + 2 * DAY: 0.0001, D0 + 3 * DAY: 0.0002, D0 + 5 * DAY: 1.0}
    r = mismatch_breakdown(ours, cands, "first_in_day", 2e-8)
    assert r["n"] == 4 and r["mismatch"] == 3
    assert r["eq_prev_last"] == 2 and r["eq_base"] == 1 and r["eq_neither"] == 1
    assert r["above_day_max"] == 1 and r["below_day_min"] == 1
    assert r["distinguishing"] == 2 and r["distinguishing_eq_prev_last"] == 1 and r["distinguishing_eq_base"] == 0
    assert r["by_year"] == {2026: 3}


def test_funding_candidates_millisecond_stamps_floor_to_the_day():
    # Binance fundingTime carries a few ms; the caller passes ms // 1000, which stays inside the day
    c = funding_candidates_by_day([((D0 * 1000 + 4) // 1000, 0.0001)])
    assert c[D0]["first_in_day"] == 0.0001


def test_funding_candidates_of_a_day_ignore_later_data():
    base = [(D0 + h * 3600, 0.0001 * (h + 1)) for h in (0, 8, 16)] + [(D0 + DAY, 0.0009)]
    later = [(D0 + 2 * DAY + h * 3600, 0.05) for h in (0, 8, 16)]
    a = funding_candidates_by_day(base)[D0]
    b = funding_candidates_by_day(base + later)[D0]
    assert a == b


def test_compare_pairs_scale_detects_percent():
    pairs = [(0.01, 0.0001), (0.02, 0.0002), (-0.005, -0.00005)]
    r = compare_pairs(pairs, abs_tol=2e-8)
    assert r["n"] == 3 and r["n_match"] == 0 and r["scale"] == pytest.approx(100.0)
    ok = compare_pairs([(a / 100, b) for a, b in pairs], abs_tol=2e-8)
    assert ok["share"] == 1.0 and ok["scale"] == pytest.approx(1.0)


def test_compare_pairs_relative_tolerance_and_empty():
    r = compare_pairs([(101.0, 100.0), (103.0, 100.0)], abs_tol=0.0, rel_tol=0.01)
    assert r["n_match"] == 1 and r["max_abs_diff"] == pytest.approx(3.0)
    e = compare_pairs([], abs_tol=1.0)
    assert e["n"] == 0 and e["share"] is None and e["scale"] is None


def test_within_relative_tolerance_is_on_the_reference():
    assert within(101.0, 100.0, 0.0, 0.01) and not within(101.5, 100.0, 0.0, 0.01)
    # relative to b (the reference): |99 - 100| = 1 <= 0.01 * 100, but |100 - 99| = 1 > 0.01 * 99
    assert within(99.0, 100.0, 0.0, 0.01) and not within(100.0, 99.0, 0.0, 0.01)
    assert within(0.5, 0.0, 0.5, 0.01) and not within(0.6, 0.0, 0.5, 0.01)


def test_compare_series_offset():
    ours = {D0: 0.5, D0 + DAY: 0.6}
    ref = {D0 + DAY: 0.5, D0 + 2 * DAY: 0.6, D0: 0.9}
    same_day = compare_series(ours, ref, 0, abs_tol=1e-9)
    next_day = compare_series(ours, ref, DAY, abs_tol=1e-9)
    assert same_day["n"] == 2 and same_day["n_match"] == 0
    assert next_day["share"] == 1.0 and next_day["first"] == D0 and next_day["last"] == D0 + DAY
    assert best_key({"same": same_day, "next": next_day}) == "next"
    assert best_key({}) is None


def test_verdict_thresholds():
    assert verdict({"n": 100, "share": 0.99}) == "✓"
    assert verdict({"n": 100, "share": 0.95}) == "≈"
    assert verdict({"n": 100, "share": 0.5}) == "✗"
    assert verdict({"n": 29, "share": 1.0}) == "◯"
    assert verdict({"n": 0, "share": None}) == "◯"


def test_liquidation_sum_check():
    a = [{"ts": D0, "long": 1.0, "short": 2.0}, {"ts": D0 + DAY, "long": 5.0, "short": 0.0}]
    b = [{"ts": D0, "long": 10.0, "short": 20.0}]
    tot = [{"ts": D0, "long": 11.0, "short": 22.0}, {"ts": D0 + DAY, "long": 5.0, "short": 0.0}]
    r = liquidation_sum_check(tot, [a, b], abs_tol=1e-9)
    assert r["n"] == 1 and r["n_match"] == 1 and r["only_total"] == 1 and r["only_parts"] == 0
    bad = [{"ts": D0, "long": 11.0, "short": 25.0}]
    r2 = liquidation_sum_check(bad, [a, b], abs_tol=1e-9)
    assert r2["n_match"] == 0 and r2["max_abs_diff"] == pytest.approx(3.0)
    r3 = liquidation_sum_check(tot, [a, b], abs_tol=1e-9, skip_ts=[D0])
    assert r3["n"] == 0 and r3["share"] is None


# ---- hourly funding (scripts/verify_coinalyze_hourly_funding.py, docs/verification/2026-12-04-coinalyze-hourly-funding.md)
HOURLY = json.loads((Path(__file__).parent / "fixtures/coinalyze_funding_btc_hourly_binance_2026-12-04.json").read_text())
H_ROWS, H_SETTLE = HOURLY["coinalyze_rows"], [tuple(x) for x in HOURLY["binance_settlements"]]
H_END = H_ROWS[-1]["ts"] + HOUR  # every bar of the sample is closed at this time
TOL = 1e-12


def test_settlement_hours_rounds_ms_jitter():
    hours, shape = settlement_hours(H_SETTLE)
    assert 1794700800 in hours and 1794844800 in hours  # stamped ...002 and ...004 ms after the hour
    assert shape == {"n": 8, "max_jitter_ms": 4, "same_hour": 0, "spacing_hours": {8: 7}}
    early, sh = settlement_hours([(1794700800000 - 3, 1e-4), (1794700800000 + 2, 2e-4)])
    assert early == {1794700800: 2e-4} and sh["same_hour"] == 1 and sh["max_jitter_ms"] == 3


def test_hourly_funding_real_sample_forward_fill():
    """Real BTC sample: settlement bars close at the settled rate, the other bars repeat it (flat), opens split."""
    r = hourly_funding_check(H_ROWS, H_SETTLE, H_END, TOL)
    assert r["hours"] == {"rows": 25, "span": 25, "missing": 0, "missing_hours": []}
    assert r["head_excluded"] == 0 and r["open_bars"] == [] and r["evaluated"]["bars"] == 25
    s, f = r["settlement"], r["fill"]
    assert s["n"] == 4 and s["with_bar"] == 4 and s["without_bar"] == 0
    assert s["close_eq_rate"] == 4 and s["informative"] == 4 and s["informative_close_eq_rate"] == 4
    assert (s["open_eq_prev"], s["open_eq_rate"], s["open_other"]) == (2, 2, 0)  # 11-16 00:00 and 16:00 carry the old rate
    assert s["hl_envelope"] == 4
    assert f == {"n": 21, "close_eq_last": 21, "flat": 21, "both": 21, "informative": 21,
                 "informative_close_eq_last": 21, "informative_close_eq_next": 0}  # fmt: skip
    assert all(not v for v in r["mismatches"].values())


def test_hourly_funding_open_bar_head_and_mismatches():
    rows = [dict(x) for x in H_ROWS]
    # the still-open last bar is left out and listed with the last settled rate
    r = hourly_funding_check(rows, H_SETTLE, rows[-1]["ts"] + 1800, TOL)
    assert [b["ts"] for b in r["open_bars"]] == [rows[-1]["ts"]] and r["open_bars"][0]["last"] == pytest.approx(6.177e-05)
    assert r["evaluated"]["bars"] == 24 and r["settlement"]["n"] == 3
    # bars before the first settlement hour inside the rows are the partial head window
    r = hourly_funding_check(rows[3:], H_SETTLE, H_END, TOL)
    assert r["head_excluded"] == 5 and r["settlement"]["with_bar"] == 3
    # a missing hour, a predicted-looking fill bar and a settlement bar off the settled rate are counted and listed
    rows[5] = {**rows[5], "close": 1e-4, "high": 1e-4}
    rows[16] = {**rows[16], "close": 9e-6, "open": 5e-6}
    del rows[20]
    r = hourly_funding_check(rows, H_SETTLE, H_END, TOL)
    assert r["hours"]["missing"] == 1 and r["hours"]["missing_hours"] == [H_ROWS[20]["ts"]]
    assert r["fill"]["n"] == 20 and r["fill"]["close_eq_last"] == 19 and r["fill"]["flat"] == 19
    assert r["settlement"]["close_eq_rate"] == 3 and r["settlement"]["open_other"] == 1
    assert [m["ts"] for m in r["mismatches"]["settlement_close"]] == [H_ROWS[16]["ts"]]
    assert r["mismatches"]["fill_close"][0]["last"] == pytest.approx(-2.47e-06)
    # a settlement without a bar
    r = hourly_funding_check([x for x in H_ROWS if x["ts"] != 1794816000], H_SETTLE, H_END, TOL)
    assert r["settlement"]["n"] == 4 and r["settlement"]["without_bar"] == 1 and r["settlement"]["with_bar"] == 3


def _switch_4h_to_1h() -> tuple[list[dict], list[tuple[int, float]], int]:
    """Settlements every 4 h at T0, +4, +8, then every hour at +9, +10, +11 (rates 1e-5, 2e-5, ...); hourly bars
    T0..+11 h that forward-fill the last settled rate with flat OHLC (the 8 h behaviour)."""
    t0 = D0
    hrs = [0, 4, 8, 9, 10, 11]
    settle = [((t0 + h * HOUR) * 1000 + 3, (k + 1) * 1e-5) for k, h in enumerate(hrs)]
    rows = []
    for h in range(12):
        last = max(k for k, s in enumerate(hrs) if s <= h)
        r = (last + 1) * 1e-5
        rows.append({"ts": t0 + h * HOUR, "open": r, "high": r, "low": r, "close": r})
    return rows, settle, t0 + 12 * HOUR


def test_hourly_funding_by_interval_follows_the_settlement_stamps():
    rows, settle, end = _switch_4h_to_1h()
    r = hourly_funding_check(rows, settle, end, TOL)
    assert r["settlements"]["spacing_hours"] == {1: 3, 4: 2}
    blank = {"settlement_bars": 0, "settlement_close_eq_rate": 0, "fill_bars": 0, "fill_both": 0}
    assert r["by_interval"] == {
        1: {**blank, "settlement_bars": 3, "settlement_close_eq_rate": 3},
        4: {"settlement_bars": 2, "settlement_close_eq_rate": 2, "fill_bars": 6, "fill_both": 6},
        "unknown": {**blank, "settlement_bars": 1, "settlement_close_eq_rate": 1},  # the first: no previous settlement
    }
    s = r["settlement"]
    assert s["close_eq_rate"] == 6 and s["close_eq_next"] == 0 and s["informative_next"] == 5
    assert r["fill"]["both"] == 6 and r["hours"]["missing"] == 0


def test_hourly_funding_detects_a_one_interval_shift():
    """Settlement bars that already close at the NEXT settlement's rate are counted, per interval too."""
    rows, settle, end = _switch_4h_to_1h()
    nxt = {round(t / 1000 / HOUR) * HOUR: settle[i + 1][1] for i, (t, _) in enumerate(settle[:-1])}
    shifted = [{**x, "close": nxt[x["ts"]], "high": max(x["open"], nxt[x["ts"]])} if x["ts"] in nxt else x for x in rows]
    r = hourly_funding_check(shifted, settle, end, TOL)
    s = r["settlement"]
    assert s["close_eq_rate"] == 1 and s["close_eq_next"] == 5 and s["informative_close_eq_next"] == 5
    assert r["by_interval"][1]["settlement_close_eq_rate"] == 1 and r["by_interval"][4]["settlement_close_eq_rate"] == 0
    assert r["mismatches"]["settlement_close"][0]["next"] == pytest.approx(2e-5)


def test_pick_by_interval_ranks_by_volume_and_filters():
    intervals = {
        "AAA/USDT:USDT": 4.0, "BBB/USDT:USDT": 4.0, "CCC/USDT:USDT": 4.0, "DDD/USDT:USDT": 1.0,
        "EEE/USDC:USDC": 4.0, "fff/USDT:USDT": 4.0, "GGG/USDT:USDT": 4.0, "1000HHH/USDT:USDT": 4.0, "III/USDT:USDT": "x",
    }  # fmt: skip
    vols = {"AAA/USDT:USDT": 5e6, "BBB/USDT:USDT": 9e6, "CCC/USDT:USDT": None, "DDD/USDT:USDT": 1e9,
            "EEE/USDC:USDC": 1e10, "fff/USDT:USDT": 1e10, "GGG/USDT:USDT": 2e10, "1000HHH/USDT:USDT": 7e6, "III/USDT:USDT": 1e9}  # fmt: skip
    got = pick_by_interval(intervals, vols, 4.0, 3, exclude={"GGG/USDT:USDT"})
    assert [d["base"] for d in got] == ["BBB", "1000HHH", "AAA"]
    assert got[0] == {"symbol": "BBB/USDT:USDT", "base": "BBB", "hours": 4.0, "quote_volume": 9e6}
    assert [d["base"] for d in pick_by_interval(intervals, vols, 1.0, 5)] == ["DDD"]
    assert pick_by_interval(intervals, vols, 8.0, 5) == [] and pick_by_interval(intervals, vols, 4.0, 0) == []


def test_hourly_funding_empty_rows():
    r = hourly_funding_check([], H_SETTLE, H_END, TOL)
    assert r["hours"]["rows"] == 0 and r["settlement"] == {} and r["fill"] == {} and r["open_bars"] == []


# ---- stale Binance cache (review C 538, finding 4): the cache is keyed by coin only
def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")


def test_as_of_seconds_formats_and_garbage():
    t = 1_796_373_600  # 2026-12-04 08:40 UTC
    for v in ("2026-12-04T08:40:00+00:00", "2026-12-04T08:40:00Z", "2026-12-04T10:40:00+02:00", "2026-12-04T08:40:00", t):
        assert as_of_seconds(v) == pytest.approx(t), v
    for v in (None, "", "  ", "yesterday", True, [], {}):
        assert as_of_seconds(v) is None, v


def test_stale_reference_compares_times_not_strings():
    saved = "2026-12-04T08:40:00+00:00"
    # an older cache stops; one fetched at or after the saved response covers it
    assert "before the saved response" in stale_reference("2026-12-04T08:39:59+00:00", saved)
    assert stale_reference(saved, saved) is None
    assert stale_reference("2026-12-04T08:40:19+00:00", 1_796_373_600) is None
    # different offsets: a string comparison would get both of these wrong
    assert stale_reference("2026-12-04T10:39:00+02:00", saved) is not None  # 08:39 UTC, "10:39" > "08:40" as text
    assert stale_reference("2026-12-04T09:00:00Z", "2026-12-04T11:00:00+02:00") is None  # both 09:00 UTC
    # a missing or unparseable time on either side never passes
    assert "reference as_of missing" in stale_reference(None, saved)
    assert "reference as_of missing" in stale_reference("n/a", saved)
    assert "saved response as_of missing" in stale_reference(saved, None)


_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "verify_coinalyze_hourly_funding.py"
_spec = importlib.util.spec_from_file_location("verify_coinalyze_hourly_funding", _SCRIPT)
vh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vh)


def _run_script(tmp_path: Path, binance_as_of: object) -> dict:
    cache = {"series": [list(x) for x in H_SETTLE]}
    if binance_as_of is not None:
        cache["as_of"] = binance_as_of
    (tmp_path / "binance_BTC.json").write_text(json.dumps(cache))
    saved = {"base": "BTC", "symbol": "BTCUSDT_PERP.A", "rows": H_ROWS, "as_of": H_END, "args": None}
    a = argparse.Namespace(cache_dir=tmp_path, refresh=False)
    return asyncio.run(vh.main_async(a, [saved]))


def test_script_stops_on_a_cache_older_than_the_saved_response(tmp_path):
    with pytest.raises(SystemExit, match="rerun with --refresh"):
        _run_script(tmp_path, _iso(H_END - HOUR))


def test_script_stops_on_a_cache_without_as_of(tmp_path):
    with pytest.raises(SystemExit, match="reference as_of missing.*rerun with --refresh"):
        _run_script(tmp_path, None)


def test_script_uses_a_fresh_cache(tmp_path):
    out = _run_script(tmp_path, _iso(H_END + 60))
    r = out["symbols"]["BTCUSDT_PERP.A"]
    assert r["settlement"]["close_eq_rate"] == 4 and r["fill"]["both"] == 21


def test_script_load_saved_rejects_missing_as_of(tmp_path):
    env = {"ok": True, "data": {"symbol": "BTCUSDT_PERP.A", "interval": "hourly", "rows": H_ROWS}, "evidence": []}
    p = tmp_path / "BTC.json"
    p.write_text(json.dumps(env))
    with pytest.raises(SystemExit, match="as_of missing"):
        vh.load_saved(p)
    p.write_text(json.dumps({**env, "as_of": "2026-12-04T08:40:00Z"}))
    assert vh.load_saved(p)["as_of"] == 1_796_373_600
