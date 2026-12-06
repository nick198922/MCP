"""Weekly descriptive report and the one-time verdict of the Polymarket <-> Deribit paper test (registration section 1)."""

from __future__ import annotations

import hashlib
import shutil
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from tradedesk.analytics import pm_gap_report as report
from tradedesk.analytics.pm_gap_paper import EntryRule, accepted_rule_hashes, delayed_entry, et_week
from tradedesk.analytics.pm_gap_report import (
    DAY_S,
    T0_TS,
    T0_V2G_TS,
    binance_check,
    binance_closes,
    final_metrics,
    final_metrics_v2g,
    final_metrics_v2g_own,
    gamma_outcome,
    main_period,
    render_verdict,
    render_verdict_v2g,
    render_verdict_v2g_own,
    render_weekly,
    render_weekly_v2g,
    settled_outcomes,
    verdict_ts,
    verdict_ts_v2g,
    weekly_descriptive,
    weekly_v2g,
    without_top_weeks,
)
from tradedesk.analytics.pm_threshold import settle_ts
from tradedesk.store import Store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import pm_gap_paper_report as script  # noqa: E402

H = 3600
END = settle_ts(date(2026, 10, 29))  # 12:00 ET
T0 = END - 100 * H
TEXT = (
    'This market will resolve to "Yes" if the Binance 1 minute candle for BTC/USDT closing at 12:00 in the ET timezone (noon) '
    'on the date specified in the title has a final "Close" price higher than the price specified in the title.'
)
HASH = hashlib.sha256(TEXT.encode()).hexdigest()[:16]
# Entry: YES ask 0.4329 against a model 0.60 (edge ~0.17); from the next hour the YES mid is 0.7371. So every position's
# CLV is 0.7371 - 0.4329 = 0.3042 and its P&L (YES paid) 1 - 0.4329 = 0.5671: values the weekly report must NOT print.
ENTRY = {"yes_bid": 0.4129, "yes_ask": 0.4329, "no_bid": 0.5671, "no_ask": 0.5871}
# later the model agrees with the market (no new entry on either side)
LATER = {"yes_bid": 0.7271, "yes_ask": 0.7471, "no_bid": 0.2529, "no_ask": 0.2729, "model_prob": 0.74}
HIDDEN = ("30.42", "0.3042", "30.4 ", "56.71", "0.5671", "56.7 ")


def row(ts: int, mid: str = "m1", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ts": ts,
        "market_id": mid,
        "asset": "BTC",
        "kind": "above",
        "direction": "above",
        "strike": 70_000.0,
        "end_ts": END,
        "hours_to_end": (END - ts) / H,
        "yes_ask_usd": 500.0,
        "no_ask_usd": 500.0,
        "fee_rate": 0.0,
        "fee_exp": 1.0,
        "rules": TEXT if ts == T0 else None,
        "rules_hash": HASH,
        "rules_standard": 1,
        "model_prob": 0.60,
        "model_note": "ok",
        "model_iv": 0.50,
        "model_covered": 1,
        "spot": 70_000.0,
        "book_ts": ts,
        "surface_ts": ts + 5,
        **(ENTRY if ts == T0 else LATER),
    }
    base.update(kw)
    return base


def market_rows(mid: str, asset: str = "BTC") -> list[dict[str, Any]]:
    return [row(t, mid, asset=asset) for t in range(T0, END - H + 1, H)]


ROWS = market_rows("m1") + market_rows("m2") + market_rows("m3", "ETH") + market_rows("m4", "ETH")
OUTCOMES = [
    {
        "market_id": m,
        "kind": "above",
        "strike": 70_000.0,
        "end_ts": END,
        "outcome_yes": 1,
        "binance_close_end": 71_000.0,
        "binance_close_next": 71_005.0,
    }
    for m in ("m1", "m2", "m3", "m4")
]
FORBIDDEN_KEYS = {"mean", "lo", "hi", "ci", "pnl", "brier", "diff", "se", "won", "verdict", "ret_capital"}


def _keys(x: Any) -> set[str]:
    if isinstance(x, dict):
        return set(x) | {k for v in x.values() for k in _keys(v)}
    if isinstance(x, list):
        return {k for v in x for k in _keys(v)}
    return set()


# ----------------------------------------------------------------------------- settled results


def test_binance_closes_and_check():
    end = END
    bars = [[(end - 120) * 1000, 1, 1, 1, 69_000.0, 1], [(end - 60) * 1000, 1, 1, 1, 70_100.0, 1], [end * 1000, 1, 1, 1, 69_900.0, 1]]
    assert binance_closes(bars, end) == (70_100.0, 69_900.0)
    assert binance_closes([], end) == (None, None)
    assert binance_closes([["bad"]], end) == (None, None)
    assert binance_check(1, 70_000.0, 70_100.0, 70_200.0) == "match"
    assert binance_check(0, 70_000.0, 70_100.0, 70_200.0) == "mismatch"
    assert binance_check(0, 70_000.0, 70_100.0, 69_900.0) == "ambiguous"  # crossed in that minute, Gamma agrees with one
    assert binance_check(1, 70_000.0, 70_000.0, None) == "mismatch"  # strictly higher than
    assert binance_check(1, 70_000.0, None, None) == "unchecked" and binance_check(None, 70_000.0, 1.0, 1.0) == "unchecked"


def test_gamma_outcome_checks_labels_order_and_uma_status():
    m = {"closed": True, "outcomes": '["Yes", "No"]', "outcomePrices": '["1", "0"]', "umaResolutionStatus": "resolved"}
    assert gamma_outcome(m) == 1 and gamma_outcome({**m, "outcomePrices": '["0", "1"]'}) == 0
    assert gamma_outcome({k: v for k, v in m.items() if k != "umaResolutionStatus"}) == 1  # field absent: not required
    assert gamma_outcome({**m, "outcomes": '["No", "Yes"]'}) is None  # prices are read by position: refuse other orders
    assert gamma_outcome({**m, "outcomes": '["Up", "Down"]'}) is None
    assert gamma_outcome({**m, "outcomes": ["Yes", "No"]}) == 1  # a decoded list is fine too
    assert gamma_outcome({**m, "umaResolutionStatus": "proposed"}) is None  # stored once: wait for the final one
    assert gamma_outcome({**m, "closed": False}) is None
    assert gamma_outcome({**m, "outcomePrices": '["0.5", "0.5"]'}) is None


def test_registered_t0_is_the_first_live_snapshot():
    from datetime import UTC, datetime

    assert datetime.fromtimestamp(T0_TS, UTC).isoformat() == "2026-10-20T18:20:35+00:00"


def test_settled_outcomes_exclude_and_list_contradictions():
    rows = [
        {"market_id": "a", "kind": "above", "strike": 100.0, "outcome_yes": 1, "binance_close_end": 101.0, "binance_close_next": 102.0},
        {"market_id": "b", "kind": "above", "strike": 100.0, "outcome_yes": 1, "binance_close_end": 99.0, "binance_close_next": 98.0},
        {"market_id": "c", "kind": "touch", "strike": 100.0, "outcome_yes": 0},
        {"market_id": "d", "kind": "above", "strike": 100.0, "outcome_yes": None},
        {"market_id": "e", "kind": "above", "strike": 100.0, "outcome_yes": 0, "binance_close_end": None, "binance_close_next": None},
    ]
    usable, s = settled_outcomes(rows)
    assert usable == {"a": 1, "c": 0, "e": 0}
    assert s == {"settled": 4, "check": {"match": 1, "mismatch": 1, "unchecked": 1}, "excluded": ["b"]}


# ----------------------------------------------------------------------------- weekly descriptive report


def test_weekly_report_counts_and_never_shows_the_hidden_metrics():
    now = END + 2 * H
    d = weekly_descriptive(ROWS, OUTCOMES, now, T0)
    assert not (_keys(d) & FORBIDDEN_KEYS)
    s, p, src, sd = d["snapshots"], d["positions"], d["sources"], d["sd_per_position"]
    assert s["rows"] == len(ROWS) and s["times"] == 100 and s["markets"] == 4
    assert s["by_asset_kind"] == {"BTC/above": 200, "ETH/above": 200}
    assert s["share_without_read_times"] == 0 and s["dropped_for_skew"] == 0
    assert p["n"] == 4 and p["by_asset_kind_side"] == {"BTC/above/yes": 2, "ETH/above/yes": 2}
    assert p["resolution_days"] == 1 and p["resolution_weeks"] == 1 and p["ended"] == 4 and p["with_settled_result"] == 4
    assert src["h24"] == {"ok": 4} and src["h24_share_missing"] == 0 and src["close"] == {"close": 4}
    assert src["close_shares"] == {"close": 1.0, "late": 0.0, "missing": 0.0}
    assert sd["h24"] == {"n": 4, "sd": pytest.approx(0.0, abs=1e-12)}
    text = render_weekly(d)
    for hidden in HIDDEN:
        assert hidden not in text, hidden
    assert "закриття: close 4" in text and "BTC/above/yes 2" in text


def test_weekly_report_pending_horizons_skew_and_missing_read_times():
    # five hours after T0: +24 h and the closing window are still ahead, so they are pending, not missing
    early = [r for r in ROWS if r["ts"] <= T0 + 5 * H]
    d = weekly_descriptive(early, [], T0 + 5 * H, T0)
    assert d["positions"]["n"] == 4
    assert d["sources"]["h24"] == {"pending": 4} and d["sources"]["h24_share_missing"] is None
    assert d["sources"]["close"] == {"pending": 4} and d["sources"]["close_shares"]["close"] is None
    # skew > 60 s drops a row that would be eligible; rows without the read times pass and are counted
    rows = [dict(r, surface_ts=r["book_ts"] + 61) if r["market_id"] == "m1" else r for r in ROWS]
    rows = [dict(r, book_ts=None) if r["market_id"] == "m2" else r for r in rows]
    d = weekly_descriptive(rows, [], END + 2 * H, T0)
    assert d["snapshots"]["dropped_for_skew"] == 99 and d["snapshots"]["share_dropped_for_skew"] == pytest.approx(0.25)
    assert d["snapshots"]["without_read_times"] == 100 and d["snapshots"]["share_without_read_times"] == pytest.approx(0.25)
    assert d["positions"]["n"] == 3  # m1 never eligible
    # a +24 h point without a snapshot is 'missing' once its time has passed
    holes = [r for r in ROWS if not (T0 + 23 * H <= r["ts"] <= T0 + 25 * H)]
    d = weekly_descriptive(holes, [], END + 2 * H, T0)
    assert d["sources"]["h24"] == {"missing": 4} and d["sources"]["h24_share_missing"] == 1.0


def test_weekly_sd_is_the_spread_of_known_values():
    # per market a different later mid -> different CLVs; the SD is reported, the mean is not
    mids = {"m1": 0.60, "m2": 0.65, "m3": 0.72, "m4": 0.81}
    rows = [
        r
        if r["ts"] == T0
        else dict(
            r,
            yes_bid=(m := mids[r["market_id"]]) - 0.01,
            yes_ask=m + 0.01,
            no_bid=1 - m - 0.01,
            no_ask=1 - m + 0.01,
            model_prob=m,
        )
        for r in ROWS
    ]
    d = weekly_descriptive(rows, [], END + 2 * H, T0)
    assert d["sd_per_position"]["h24"]["sd"] == pytest.approx(statistics.stdev(m - 0.4329 for m in mids.values()), abs=1e-9)
    assert not (_keys(d) & FORBIDDEN_KEYS)


def test_main_period_bounds_positions():
    start, end = main_period(T0)
    assert end - start == 112 * DAY_S and verdict_ts(T0) == T0 + 126 * DAY_S
    late = [dict(r, ts=r["ts"] + 112 * DAY_S, end_ts=END + 112 * DAY_S) for r in market_rows("m9")]
    d = weekly_descriptive(ROWS + late, [], END + 113 * DAY_S, T0)
    assert d["positions"]["n"] == 4  # entries after T0 + 112 days are not in the main test


# ----------------------------------------------------------------------------- the verdict


def test_final_metrics_refuse_before_the_verdict_date_and_decide_after():
    with pytest.raises(ValueError, match="T0 \\+ 126 days"):
        final_metrics(ROWS, OUTCOMES, verdict_ts(T0) - 1, T0)
    f = final_metrics(ROWS, OUTCOMES, verdict_ts(T0), T0)
    assert f["positions"] == 4
    assert f["primary_clv_24h"]["mean"] == pytest.approx(0.7371 - 0.4329)
    assert f["pnl"]["mean"] == pytest.approx(1 - 0.4329)
    assert (f["verdict"], f["reason"]) == ("inconclusive", "min_sample")  # one week of data: never enough
    # a market whose Gamma result contradicts Binance is excluded from every metric
    bad = [dict(OUTCOMES[0], binance_close_end=69_000.0, binance_close_next=69_000.0), *OUTCOMES[1:]]
    g = final_metrics(ROWS, bad, verdict_ts(T0), T0)
    assert g["positions"] == 3 and g["excluded_markets"] == ["m1"]
    assert g["robustness"]["variants"]["threshold_0.03"]["positions"] == 3  # the exclusion holds in every variant


CLV, PNL = 0.7371 - 0.4329, 1 - 0.4329


def test_verdict_stress_and_robustness_sections_6_and_12():
    r = final_metrics(ROWS, OUTCOMES, verdict_ts(T0), T0)["robustness"]
    v = r["variants"]
    # model 0.60 vs ask 0.4329: edge ~16.7 pp passes 3 and 8 pp, each k alone and $500 of depth
    for name in ("threshold_0.03", "threshold_0.08", "k_1.0", "k_0.92", "depth_500"):
        assert v[name]["positions"] == 4, name
        assert v[name]["clv_24h"]["mean"] == pytest.approx(CLV) and v[name]["pnl"]["mean"] == pytest.approx(PNL)
    # one cent worse: same positions, CLV and P&L both 1 cent lower (fee 0 in the fixture)
    assert v["entry_plus_1c"]["positions"] == 4
    assert v["entry_plus_1c"]["clv_24h"]["mean"] == pytest.approx(CLV - 0.01)
    assert v["entry_plus_1c"]["pnl"]["mean"] == pytest.approx(PNL - 0.01)
    # at the next snapshot the market already agrees with the model: every position drops out
    assert (v["next_snapshot"]["positions"], v["next_snapshot"]["dropped"], v["next_snapshot"]["share_dropped"]) == (0, 4, 1.0)
    assert v["next_snapshot"]["clv_24h"]["mean"] is None
    # halves of the main period by entry; by asset; by kind
    assert r["halves"]["first"]["positions"] == 4 and r["halves"]["second"]["positions"] == 0
    assert r["halves"]["split_ts"] == T0 + 56 * DAY_S
    assert {a: b["positions"] for a, b in r["by_asset"].items()} == {"BTC": 2, "ETH": 2}
    assert {k: b["positions"] for k, b in r["by_kind"].items()} == {"above": 4, "touch": 0}
    # identical CLV for both assets: no difference, permutation p = 1
    perm = r["asset_permutation"]
    assert perm["diff"] == pytest.approx(0.0, abs=1e-12) and perm["p"] == pytest.approx(1.0) and (perm["n_a"], perm["n_b"]) == (2, 2)
    # resolution-day clusters and the closing CLV from 'close' only
    assert r["cluster_day"]["clv_close"]["n_clusters"] == 1 and r["cluster_day"]["pnl"]["mean"] == pytest.approx(PNL)
    assert r["cluster_day"]["brier_k1"]["n"] == 4
    assert r["clv_close_only_close"]["n"] == 4 and r["clv_close_only_close"]["mean"] == pytest.approx(CLV)


def test_verdict_stress_delayed_survivors_and_thin_books():
    # m1 keeps the entry book one more hour (its gap survives the next snapshot); m2 has only $300 at the ask
    rows = [dict(r, **ENTRY, model_prob=0.60) if r["market_id"] == "m1" and r["ts"] == T0 + H else r for r in ROWS]
    rows = [dict(r, yes_ask_usd=300.0) if r["market_id"] == "m2" else r for r in rows]
    f = final_metrics(rows, OUTCOMES, verdict_ts(T0), T0)
    v = f["robustness"]["variants"]
    assert f["positions"] == 4 and v["depth_500"]["positions"] == 3
    nxt = v["next_snapshot"]
    assert (nxt["positions"], nxt["dropped"], nxt["share_dropped"]) == (1, 3, 0.75)
    assert nxt["clv_24h"]["mean"] == pytest.approx(CLV)  # entered at T0 + 1 h at the same ask, +24 h from there
    # the primary metric and the verdict are not changed by any of this
    assert f["primary_clv_24h"]["mean"] == pytest.approx(CLV) and f["verdict"] == "inconclusive"
    text = render_verdict(f)
    assert "Стрес і стійкість" in text and "глибина на аску ≥ 500 $: позицій 3" in text
    assert "вхід на наступному знімку (≤ 2 год): позицій 1 (випало 3, 75.0 %)" in text
    assert "перестановка міток активу всередині тижня входу" in text and "без 3 тижнів" in text


# (market, end date, net CLV +24 h) for the v1 "without the 3 top weeks" test: entries 30 h before the end, i.e. on Mondays
# except w1b (Tuesday, the same ISO week as w1a). Week sums: w0 0.30, w1 0.24 (mean 0.12), w2 0.20, w3 0.15, w4 -0.40,
# w5 0.05. The signed sum drops w0, w1, w2; by |sum| it would drop w4, and by week mean w3 instead of w1.
TOP_WEEKS_CASE = (
    ("w0", date(2026, 11, 3), 0.30),
    ("w1a", date(2026, 11, 10), 0.12),
    ("w1b", date(2026, 11, 11), 0.12),
    ("w2", date(2026, 11, 17), 0.20),
    ("w3", date(2026, 11, 24), 0.15),
    ("w4", date(2026, 12, 1), -0.40),
    ("w5", date(2026, 12, 8), 0.05),
)


def _top_weeks_rows(case: tuple[tuple[str, date, float], ...] = TOP_WEEKS_CASE) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Each market: the ENTRY book (YES ask 0.4329, fee 0) 30 h before its end, then a book whose mid m = 0.4329 + clv
    agrees with the model (no further entry on either side), so the position's CLV +24 h is exactly ``clv``."""
    rows: list[dict[str, Any]] = []
    outs: list[dict[str, Any]] = []
    for mid, day, clv in case:
        end = settle_ts(day)
        entry = end - 30 * H
        m = ENTRY["yes_ask"] + clv
        later = {"yes_bid": m - 0.01, "yes_ask": m + 0.01, "no_bid": 1 - m - 0.01, "no_ask": 1 - m + 0.01, "model_prob": m}
        for t in range(entry, end - H + 1, H):
            book = {**ENTRY, "model_prob": 0.60} if t == entry else later
            rows.append(dict(row(t, mid), **book, end_ts=end, hours_to_end=(end - t) / H))
        outs.append({"market_id": mid, "kind": "above", "strike": 70_000.0, "end_ts": end, "outcome_yes": 1})
    return rows, outs, min(int(r["ts"]) for r in rows)


def test_v1_verdict_without_top3_weeks_signed_sum_of_the_primary():
    """Card clarification 2026-12-03: v1 uses v2-g's definition (registration section 12, descriptive)."""
    rows, outs, t0 = _top_weeks_rows()
    f = final_metrics(rows, outs, verdict_ts(t0), t0)
    entry = {mid: settle_ts(day) - 30 * H for mid, day, _ in TOP_WEEKS_CASE}
    assert f["positions"] == 7 and f["primary_clv_24h"]["n_clusters"] == 6
    assert f["primary_clv_24h"]["mean"] == pytest.approx(0.54 / 7)
    w = f["robustness"]["without_top3_weeks"]
    assert et_week(entry["w1a"]) == et_week(entry["w1b"])  # the fixture's two-position week is real
    assert w["weeks_removed"] == sorted(et_week(entry[k]) for k in ("w0", "w1a", "w2"))
    assert (w["n"], w["n_clusters"]) == (3, 3) and w["mean"] == pytest.approx((0.15 - 0.40 + 0.05) / 3)
    # same estimator, seed and clusters as the primary: equal to the primary computed on the kept markets only
    kept = {"w3", "w4", "w5"}
    p = final_metrics([r for r in rows if r["market_id"] in kept], outs, verdict_ts(t0), t0)["primary_clv_24h"]
    for key in ("n", "n_clusters", "n_days"):
        assert w[key] == p[key], key
    for key in ("mean", "lo", "hi"):
        assert w[key] == pytest.approx(p[key]), key
    text = render_verdict(f)
    assert "- без 3 тижнів входу з найбільшою сумою CLV +24 год (" in text and "Не пораховано" not in text
    assert text.index("Стрес і стійкість") < text.index("без 3 тижнів входу")


def test_v1_without_top3_weeks_changes_no_other_number(monkeypatch):
    """Descriptive only: whatever the row holds, the verdict and every other field of v1's verdict are the same."""
    rows, outs, t0 = _top_weeks_rows()
    f = final_metrics(rows, outs, verdict_ts(t0), t0)
    junk = {"weeks_removed": ["X"], "n": -1, "n_clusters": -1, "n_days": -1, "mean": 9.0, "lo": 9.0, "hi": 9.0}
    monkeypatch.setattr(report, "without_top_weeks", lambda pm, n_weeks=3: dict(junk))
    g = final_metrics(rows, outs, verdict_ts(t0), t0)
    assert g["robustness"].pop("without_top3_weeks") == junk
    f["robustness"].pop("without_top3_weeks")
    assert f == g


EARLY_KEYS = ("primary_early_payout", "clv_close_early_payout")  # the descriptive second variants of the verdict


def _early_h24_case() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """(rows, outcomes without closed_ts, the same with closed_ts) of the item 47 test: m1 snapshot, closed after its
    end; m2 no snapshot, resolved NO before +24 h; m3 no snapshot, unresolved, no close time; m4 snapshot, resolved YES
    exactly at +24 h; m5 no snapshot, closed only after +24 h."""
    window = range(T0 + 23 * H, T0 + 25 * H + 1)
    rows = ROWS + market_rows("m5")
    rows = [r for r in rows if not (r["market_id"] in ("m2", "m3", "m5") and r["ts"] in window)]
    no = {"outcome_yes": 0, "binance_close_end": 69_000.0, "binance_close_next": 69_000.0}
    base = [OUTCOMES[0], dict(OUTCOMES[1], **no), dict(OUTCOMES[2], outcome_yes=None), OUTCOMES[3], dict(OUTCOMES[0], market_id="m5")]
    closed = {"m1": END + 2 * H, "m2": T0 + 20 * H, "m4": T0 + 24 * H, "m5": T0 + 30 * H}
    return rows, base, [dict(o, closed_ts=closed.get(o["market_id"])) for o in base]


def test_verdict_primary_in_both_variants_early_payout_is_descriptive():
    """Item 47 (standing improvements): the primary CLV +24 h as registered (missing flagged) and, descriptively, with
    the payout 1 / 0 for positions resolved by +24 h (Gamma closed_ts, schema 38). Synthetic: see :func:`_early_h24_case`."""
    rows, base, outs = _early_h24_case()
    f = final_metrics(rows, outs, verdict_ts(T0), T0)
    e = f["primary_early_payout"]
    assert e["sources"] == {"missing": 3, "ok": 2} and e["defined"] == 5
    assert (e["early_resolved"], e["early_resolved_missing"], e["missing_left"], e["missing_without_close_ts"]) == (2, 1, 2, 1)
    assert e["early_resolved_share"] == pytest.approx(0.4)
    # first variant: m1, m4 at their snapshots; second: m1 as is, m2 paid 0, m4 paid 1 (snapshot replaced)
    assert f["primary_clv_24h"]["n"] == 2 and f["primary_clv_24h"]["mean"] == pytest.approx(CLV)
    assert e["clv_24h"]["n"] == 3 and e["clv_24h"]["mean"] == pytest.approx((CLV + (0 - 0.4329) + PNL) / 3)
    # descriptive only: without close times every other field (the verdict included) is identical
    g = final_metrics(rows, base, verdict_ts(T0), T0)
    assert {k: v for k, v in f.items() if k not in EARLY_KEYS} == {k: v for k, v in g.items() if k not in EARLY_KEYS}
    eg = g["primary_early_payout"]
    assert (eg["early_resolved"], eg["missing_left"], eg["missing_without_close_ts"]) == (0, 3, 3)
    assert eg["clv_24h"] == g["primary_clv_24h"]  # nothing resolved early: the two variants coincide
    text = render_verdict(f)
    assert "точки +24 год основної метрики: missing 3, ok 2; missing (3) у середнє не входять" in text
    assert f"CLV +24 год, {report.EARLY_PAYOUT_LABEL}" in text and "описово, вердикт за ним не виноситься" in text
    assert "розв'язано до точки +24 год: 2 з 5 визначених (40.0 %), з них без знімка +24 год 1; лишились missing 2" in text
    assert text.index("основна, кластер") < text.index(report.EARLY_PAYOUT_LABEL) < text.index("CLV +6 год")


def test_verdict_close_clv_in_both_variants_early_payout_is_descriptive():
    """Item 48 (standing improvements): the closing CLV as registered (missing flagged) and, descriptively, with the
    payout 1 / 0 as the closing value of positions resolved by end - 1 h (Gamma closed_ts, schema 38). Closing window
    [end - 2 h, end - 1 h], 'late' from end - 6 h. Synthetic: m1 only a 'late' snapshot, closed after its end; m2 no
    closing snapshot, resolved NO long before; m3 no closing snapshot, unresolved, no close time; m4 'close' snapshot,
    resolved YES exactly at end - 1 h; m5 no closing snapshot, closed only after end - 1 h."""
    late, closing = range(END - 6 * H, END - H + 1), range(END - 2 * H, END - H + 1)
    rows = ROWS + market_rows("m5")
    rows = [r for r in rows if not (r["market_id"] in ("m2", "m3", "m5") and r["ts"] in late)]
    rows = [r for r in rows if not (r["market_id"] == "m1" and r["ts"] in closing)]
    no = {"outcome_yes": 0, "binance_close_end": 69_000.0, "binance_close_next": 69_000.0}
    base = [OUTCOMES[0], dict(OUTCOMES[1], **no), dict(OUTCOMES[2], outcome_yes=None), OUTCOMES[3], dict(OUTCOMES[0], market_id="m5")]
    closed = {"m1": END + 2 * H, "m2": T0 + 20 * H, "m4": END - H, "m5": END - H + 60}
    outs = [dict(o, closed_ts=closed.get(o["market_id"])) for o in base]
    f = final_metrics(rows, outs, verdict_ts(T0), T0)
    e = f["clv_close_early_payout"]
    assert e["sources"] == {"close": 1, "late": 1, "missing": 3} and e["defined"] == 5
    assert (e["early_resolved"], e["early_resolved_missing"], e["missing_left"], e["missing_without_close_ts"]) == (2, 1, 2, 1)
    assert e["early_resolved_share"] == pytest.approx(0.4)
    # first variant: m1 ('late'), m4 ('close') at their snapshots; second: m1 as is, m2 paid 0, m4 paid 1 (snapshot replaced)
    assert f["clv_close"]["n"] == 2 and f["clv_close"]["mean"] == pytest.approx(CLV)
    assert e["clv_close"]["n"] == 3 and e["clv_close"]["mean"] == pytest.approx((CLV + (0 - 0.4329) + PNL) / 3)
    assert e["clv_close"]["n_clusters"] == f["clv_close"]["n_clusters"] == 1  # cluster = resolution week, as clv_close
    # descriptive only: without close times every other field (the verdict included) is identical
    g = final_metrics(rows, base, verdict_ts(T0), T0)
    assert {k: v for k, v in f.items() if k not in EARLY_KEYS} == {k: v for k, v in g.items() if k not in EARLY_KEYS}
    eg = g["clv_close_early_payout"]
    assert (eg["early_resolved"], eg["missing_left"], eg["missing_without_close_ts"]) == (0, 3, 3)
    assert eg["clv_close"] == g["clv_close"]  # nothing resolved early: the two variants coincide
    text = render_verdict(f)
    assert "точки закриття: close 1, late 1, missing 3; missing (3) у середнє не входять" in text
    assert f"CLV до закриття, {report.EARLY_PAYOUT_LABEL}" in text
    assert "розв'язано до кінця вікна закриття: 2 з 5 позицій (40.0 %), з них без точки закриття 1; лишились missing 2" in text
    assert text.index("CLV до закриття (кластер") < text.index(f"CLV до закриття, {report.EARLY_PAYOUT_LABEL}") < text.index("P&L на акцію")


# ----------------------------------------------------------------------------- variant v2-g beside v1

G_UP = 0.0014  # Binance 0.14 % above the index (the H8 measurement)


def _with_g(r: dict[str, Any]) -> dict[str, Any]:
    """binance_last only on m1 (BTC) and m3 (ETH), as the collector stores it only on touch rows; m2 / m4 take the g of
    their snapshot (same ts and asset). Entry snapshot T0: BTC +0.14 % (YES edge grows), ETH -3 % (the YES edge rested
    on pricing off the index). Later snapshots: g = 0."""
    m = r["market_id"]
    if m in ("m2", "m4"):
        return dict(r, binance_last=None)
    up = 1 + G_UP if m == "m1" else 0.97
    return dict(r, binance_last=r["spot"] * (up if r["ts"] == T0 else 1.0))


ROWS_G = [_with_g(r) for r in ROWS]


def test_weekly_v2g_counts_split_and_never_shows_the_hidden_metrics():
    d = weekly_v2g(ROWS_G, OUTCOMES, END + 2 * H, T0)
    assert not (_keys(d) & FORBIDDEN_KEYS)
    assert d["model"] == "v2-g" and d["eligible"] == 4 * 99 and d["eligible_without_binance"] == 0
    assert d["g_median"] == 0.0 and d["g_min"] == pytest.approx(-0.03) and d["g_max"] == pytest.approx(G_UP)
    p = d["positions"]
    assert p["n"] == 2 and p["by_asset_kind_side"] == {"BTC/above/yes": 2}  # m2 entered on its snapshot's g
    assert (p["same_as_v1"], p["only_v2g"], p["only_v1"]) == (2, 0, 2)
    assert p["edge_median_v1"] == pytest.approx(0.60 - 0.4329) and p["edge_median"] > p["edge_median_v1"]  # g > 0 lifts YES
    assert d["sd_per_position"]["h24"]["n"] == 2
    assert d["v1_split"] == {
        "status": {"robust": 2, "g_dependent": 2, "no_binance": 0, "not_computed": 0},
        "g_dependent_by_group": {"above:above:yes": 2},
    }
    text = render_weekly_v2g(d)
    for hidden in HIDDEN:
        assert hidden not in text, hidden
    assert "Варіант v2-g" in text and "тримався лише на зсуві g 2 (above:above:yes 2)" in text and "без binance_last 0" in text
    # a snapshot (ts, asset) with no binance_last anywhere: no v2-g reading for its rows, never g = 0
    bare = [dict(r, binance_last=None) if r["asset"] == "ETH" and r["ts"] == T0 else r for r in ROWS_G]
    e = weekly_v2g(bare, OUTCOMES, END + 2 * H, T0)
    assert e["eligible_without_binance"] == 2 and e["v1_split"]["status"]["no_binance"] == 2
    # v1's own weekly report is unchanged by binance_last
    assert weekly_descriptive(ROWS_G, OUTCOMES, END + 2 * H, T0) == weekly_descriptive(ROWS, OUTCOMES, END + 2 * H, T0)


def test_v2g_metrics_only_at_the_verdict_beside_an_unchanged_v1():
    with pytest.raises(ValueError, match="T0 \\+ 126 days"):
        final_metrics_v2g(ROWS_G, OUTCOMES, verdict_ts(T0) - 1, T0, entry_before=T0_V2G_TS)
    f = final_metrics_v2g(ROWS_G, OUTCOMES, verdict_ts(T0), T0, entry_before=T0_V2G_TS)
    assert f["positions"] == 2 and f["edge_mean"] > 0.60 - 0.4329
    assert f["clv_24h"]["mean"] == pytest.approx(CLV) and f["pnl"]["mean"] == pytest.approx(PNL) and f["clv_close"]["n"] == 2
    # Brier over snapshots with a v2-g reading: every market has its snapshot's g
    assert f["brier_diff"]["1.0"]["markets"] == 4 and f["brier_diff"]["0.92"]["markets"] == 4
    s = f["v1_split"]
    assert s["status"]["g_dependent"] == 2 and s["g_dependent"]["positions"] == 2 and s["robust"]["positions"] == 2
    assert s["g_dependent"]["clv_24h"]["mean"] == pytest.approx(CLV)
    # v1 and its verdict do not change
    v1 = final_metrics(ROWS_G, OUTCOMES, verdict_ts(T0), T0)
    assert v1 == final_metrics(ROWS, OUTCOMES, verdict_ts(T0), T0) and v1["positions"] == 4
    text = render_verdict_v2g(f)
    assert "Вердикт виноситься лише за v1" in text and "v2-g: Brier D, k = 1 (ринків 4)" in text
    assert "v1, edge тримався лише на зсуві g: позицій 2" in text


# ----------------------------------------------------------------------------- the runner (read-only DB)


async def _db(
    template: Path, path: Path, all_rows: list[dict[str, Any]] | None = None, outcomes: list[dict[str, Any]] | None = None
) -> None:
    """A store at `path` with the rows; starts from a copy of the migrated template (conftest), not a fresh migration."""
    shutil.copyfile(template, path)
    s = Store(path)
    await s.init()
    try:
        by_ts: dict[int, list[dict[str, Any]]] = {}
        for r in ROWS if all_rows is None else all_rows:
            by_ts.setdefault(r["ts"], []).append(r)
        for ts, rows in by_ts.items():
            await s.insert_pm_gap(ts, rows)
        for o in OUTCOMES if outcomes is None else outcomes:
            await s.upsert_pm_gap_outcome({**o, "asset": "BTC", "end_ts": END}, END + 3 * H)
    finally:
        await s.aclose()


async def test_runner_writes_the_weekly_report_and_refuses_the_early_verdict(tmp_path, monkeypatch, capsys, migrated_store_template):
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db)
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    out = tmp_path / "paper" / "pm_gap_REPORT.md"
    assert script.main(["--db", str(db), "--out", str(out), "--now", str(END + 2 * H)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "тижневий звіт" in text and "усього 4" in text and "T0 = " in text
    # v2-g rows follow v1; the fixture has no binance_last, so v2-g has no reading (not g = 0)
    assert "Варіант v2-g" in text and "позицій v2-g 0" in text and "без binance_last 4" in text
    for hidden in HIDDEN:
        assert hidden not in text, hidden
    # --verdict a day before the registered T0 + 126 days: refused by the time gate, nothing written. The wall clock is
    # pinned: on the real one the gate opens on 2027-02-23 and the run would be refused for another reason (the
    # fixture's first snapshot is not the registered T0), so the test would pass without checking the gate.
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0_TS) - DAY_S))
    out2 = tmp_path / "verdict.md"
    assert script.main(["--db", str(db), "--out", str(out2), "--verdict"]) == 2
    assert not out2.exists() and "not before T0 + 126 days" in capsys.readouterr().err
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest  # the DB was only read


def test_verdict_gate_cannot_be_moved_from_the_command_line(tmp_path, capsys):
    db = tmp_path / "db.sqlite"
    out = tmp_path / "verdict.md"
    # a future --now or a past --t0 would put "now" past the gate: both are refused outright, before reading anything
    for flags in (["--now", str(verdict_ts(T0_TS) + 86_400)], ["--t0", "1"], ["--now", "1", "--t0", "1"]):
        assert script.main(["--db", str(db), "--out", str(out), "--verdict", *flags]) == 2
        assert "not allowed" in capsys.readouterr().err and not out.exists()


async def test_verdict_runs_only_on_the_wall_clock_and_the_registered_t0(tmp_path, monkeypatch, migrated_store_template):
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db)  # first snapshot = T0 of this fixture
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0) + 60))
    # the clock is past the fixture's gate, but the DB does not start at the registered T0: refused
    code, text = script.build_verdict(str(db))
    assert code == 2 and "not the registered T0" in text
    monkeypatch.setattr(script, "T0_TS", T0)  # the fixture's registered T0
    code, text = script.build_verdict(str(db))
    assert code == 0 and "Вердикт: inconclusive" in text
    assert text.index("Вердикт: inconclusive") < text.index("Варіант v2-g")
    assert report.EARLY_PAYOUT_LABEL in text and "розв'язано до точки +24 год: 0 з 4 визначених" in text
    assert f"CLV до закриття, {report.EARLY_PAYOUT_LABEL}" in text and "розв'язано до кінця вікна закриття: 0 з 4 позицій" in text
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0) - 1))  # one second early
    code, text = script.build_verdict(str(db))
    assert code == 2 and "refused" in text and "Вердикт" not in text


async def test_runner_carries_the_gamma_close_time_from_the_db_to_both_reports(tmp_path, monkeypatch, migrated_store_template):
    """Review 2026-11-04 (pm-gap-verdict-both-variants, item 3): closed_ts must travel Store (schema 38) -> load() ->
    report. Other tests give it to the pure functions in memory only, so a column lost or mistyped on the way would print
    zero counts in the weekly 'missing' explanation and in the verdict's second variants without failing anything."""
    rows, _, outs = _early_h24_case()
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db, rows, outs)
    loaded = {o["market_id"]: o["closed_ts"] for o in script.load(str(db))[1]}
    assert loaded == {o["market_id"]: o["closed_ts"] for o in outs} and all(type(v) is int for v in loaded.values() if v)
    # weekly: of the 'missing' +24 h points (m2, m3, m5) only m2 closed before its point
    code, text = script.build_weekly(str(db), END + 2 * H, None)
    assert code == 0 and "серед missing +24 год ринок закрито до точки 1; серед missing до закриття — до вікна закриття 0" in text
    for hidden in HIDDEN:
        assert hidden not in text, hidden
    # verdict: the DB path gives the same v1 text as the in-memory rows with the close times
    now = verdict_ts(T0) + 60
    monkeypatch.setattr(script.time, "time", lambda: float(now))
    monkeypatch.setattr(script, "T0_TS", T0)
    code, text = script.build_verdict(str(db))
    assert code == 0 and render_verdict(final_metrics(rows, outs, now, T0, owner=report.owner_traded_markets([]))) in text
    assert "розв'язано до точки +24 год: 2 з 5 визначених (40.0 %), з них без знімка +24 год 1; лишились missing 2" in text


def test_runner_reads_an_old_schema_db_without_migrating_it(tmp_path):
    import sqlite3

    from tradedesk.store.schema import MIGRATIONS

    db = tmp_path / "v17.sqlite"
    con = sqlite3.connect(db)
    con.execute("PRAGMA synchronous=OFF")  # a throwaway file: no fsync per DDL statement
    for v in sorted(MIGRATIONS):
        if v <= 17:
            for stmt in MIGRATIONS[v]:
                con.execute(stmt)
    con.execute("PRAGMA user_version = 17")
    cols = [c for c in script.COLS if c not in ("book_ts", "surface_ts", "model_forward")] + ["hours_to_end"]
    con.executemany(
        f"INSERT INTO pm_gap_snapshot ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", [[r.get(c) for c in cols] for r in ROWS]
    )
    con.commit()
    con.close()
    rows, outcomes = script.load(str(db))
    assert len(rows) == len(ROWS) and outcomes == [] and rows[0]["book_ts"] is None
    code, text = script.build_weekly(str(db), END + 2 * H, None)
    assert code == 0 and "без часу читання книги/поверхні: 400 (100.0 %)" in text
    con = sqlite3.connect(db)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 17
    con.close()


def test_runner_on_an_empty_db(tmp_path):
    db = tmp_path / "empty.sqlite"
    import sqlite3

    sqlite3.connect(db).close()
    assert script.build_weekly(str(db), END, None)[0] == 1
    assert EntryRule().threshold == 0.05  # the registered rule is used unchanged


# ----------------------------------------------------------------------------- v2-g: its own forward test (own T0)

T0V = T0 + 10 * H  # the fixture's T0 v2-g: a later snapshot of the same DB


def _bump_eth(rows: list[dict[str, Any]], times: tuple[int, ...] = (T0V, T0V + H)) -> list[dict[str, Any]]:
    """ETH snapshots at ``times``: Binance 2 % above the index on m3 (m4, a threshold row without binance_last, takes
    its snapshot's g). Under v2-g the YES probability rises from 0.74 to ~0.89 against an ask of 0.7471, so m3 and m4 open
    v2-g positions there; v1 ignores binance_last and opens nothing."""
    return [dict(r, binance_last=r["spot"] * 1.02) if r["market_id"] == "m3" and r["ts"] in times else r for r in rows]


# m5 (BTC, g = 0 from m1): the entry book at T0V, then the market agrees with the model: a position of both v1 and v2-g
M5 = [dict(row(t, "m5"), **ENTRY, model_prob=0.60) if t == T0V else row(t, "m5") for t in range(T0V, END - H + 1, H)]
ROWS_OWN = _bump_eth(ROWS_G) + M5
OUTCOMES_OWN = [*OUTCOMES, {**OUTCOMES[0], "market_id": "m5"}]
CLV_ETH, PNL_ETH = 0.7371 - 0.7471, 1 - 0.7471
GATE_OWN = verdict_ts_v2g(T0V, T0)


def test_v2g_gate_is_the_later_of_both_verdicts():
    assert verdict_ts_v2g(T0V, T0) == verdict_ts(T0V) and verdict_ts_v2g(T0, T0V) == verdict_ts(T0V)
    assert verdict_ts_v2g(T0_V2G_TS, T0_TS) == T0_V2G_TS + 126 * DAY_S > verdict_ts(T0_TS)
    with pytest.raises(ValueError, match="v2-g verdict"):
        final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, GATE_OWN - 1, T0V, T0)
    # v1's T0 + 126 days is not enough when v2-g's own T0 + 126 days is later
    with pytest.raises(ValueError, match="v2-g verdict"):
        final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, verdict_ts(T0), T0V, T0)


def test_registered_t0_v2g_is_not_before_the_registration_merge():
    from datetime import UTC, datetime

    merged = int(datetime(2026, 11, 1, 3, 39, tzinfo=UTC).timestamp())
    assert merged == 1793504340 and merged <= T0_V2G_TS < merged + 2 * H  # the collector writes once an hour
    assert datetime.fromtimestamp(T0_V2G_TS, UTC).isoformat() == "2026-11-01T04:20:31+00:00"


def test_v2g_own_verdict_on_its_own_period():
    f = final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, GATE_OWN, T0V, T0)
    # nothing before T0V takes part: m1 / m2 (BTC YES at T0) are not positions here; m3 / m4 open on the g bump, m5 on its book
    assert sorted(f["entries"]) == [("m3", "yes", T0V), ("m4", "yes", T0V), ("m5", "yes", T0V)]
    assert f["t0"] == T0V and f["period_end"] == T0V + 112 * DAY_S and f["positions"] == 3
    assert f["primary_clv_24h"]["mean"] == pytest.approx((CLV + 2 * CLV_ETH) / 3)
    assert f["pnl"]["mean"] == pytest.approx((PNL + 2 * PNL_ETH) / 3)
    assert f["brier_diff"]["1.0"]["markets"] == 5  # every market has eligible snapshots with a v2-g reading in the period
    assert (f["verdict"], f["reason"]) == ("inconclusive", "min_sample")  # one week: never enough
    vs = f["vs_v1"]
    assert (vs["same_as_v1"]["positions"], vs["only_v2g"]["positions"], vs["only_v1"]) == (1, 2, 0)
    assert vs["same_as_v1"]["clv_24h"]["mean"] == pytest.approx(CLV) and vs["only_v2g"]["clv_24h"]["mean"] == pytest.approx(CLV_ETH)
    text = render_verdict_v2g_own(f)
    assert "**Вердикт v2-g: inconclusive** (min_sample)" in text and "лише v2-g: позицій 2" in text
    assert "ризик-нейтральні" in text and "не незалежне підтвердження v1" in text
    assert "без 3 тижнів входу з найбільшою сумою CLV +24 год" in text and "Не пораховано" not in text


def test_v2g_own_robustness_keeps_the_model_and_the_snapshot_g():
    r = final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, GATE_OWN, T0V, T0)["robustness"]
    v = r["variants"]
    # v1's rule on the same snapshots opens only m5: 3 positions in every re-run means model='v2-g' was kept
    for name in ("threshold_0.03", "threshold_0.08", "k_1.0", "k_0.92", "depth_500"):
        assert v[name]["positions"] == 3, name
    # next snapshot: the ETH bump holds one more hour, so m3 AND m4 (threshold row, g from its snapshot) re-enter; m5 drops
    nxt = v["next_snapshot"]
    assert (nxt["positions"], nxt["dropped"]) == (2, 1) and nxt["clv_24h"]["mean"] == pytest.approx(CLV_ETH)
    # the same stress on raw rows (no snapshot g) would drop m4: the bug item 3 of the card guards against
    pos_m4 = {"market_id": "m4", "side": "yes", "ts": T0V}
    raw_m4 = [x for x in ROWS_OWN if x["market_id"] == "m4"]
    assert delayed_entry(pos_m4, raw_m4, EntryRule(model="v2-g"), accepted_rule_hashes(ROWS_OWN)) is None
    # one entry week only: without the top 3 weeks nothing is left
    assert r["without_top3_weeks"]["n"] == 0 and len(r["without_top3_weeks"]["weeks_removed"]) == 1


def test_without_top_weeks_analytic():
    def m(week: str, clv: float | None) -> dict[str, Any]:
        return {"week_entry": week, "clv_24h": clv, "day": week + "-d"}

    pm = [m("W1", 0.10), m("W1", 0.10), m("W2", 0.30), m("W3", -0.05), m("W4", 0.15), m("W5", 0.01), m("W5", 0.02), m("W6", None)]
    # week sums: W1 0.20, W2 0.30, W3 -0.05, W4 0.15, W5 0.03 -> drop W2, W1, W4; keep W3 and W5
    out = without_top_weeks(pm)
    assert out["weeks_removed"] == ["W1", "W2", "W4"]
    assert out["n"] == 3 and out["n_clusters"] == 2 and out["mean"] == pytest.approx((-0.05 + 0.01 + 0.02) / 3)
    assert out["lo"] is not None and out["lo"] <= out["mean"] <= out["hi"]
    # ties broken by the earlier week label; fewer weeks than 3: all dropped, nothing left
    assert without_top_weeks([m("W2", 0.1), m("W1", 0.1)], 1)["weeks_removed"] == ["W1"]
    assert without_top_weeks([m("W1", 0.1)])["n"] == 0


@pytest.mark.parametrize(
    "branch",
    [
        ("confirmed", "clv"),
        ("rejected", "clv"),
        ("rejected", "brier"),
        ("inconclusive", "min_sample"),
        ("inconclusive", "ci_spans"),
        ("inconclusive", "pnl_contradicts"),
        ("inconclusive", "conflict_brier"),
    ],
)
def test_v2g_own_verdict_is_the_registered_rule_on_v2g_metrics(monkeypatch, branch):
    seen: list[tuple[Any, ...]] = []

    def spy(primary: Any, pnl: Any, brier: Any, **kw: Any) -> tuple[str, str]:
        seen.append((primary, pnl, brier, kw))
        return branch

    monkeypatch.setattr(report, "verdict", spy)
    f = final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, GATE_OWN, T0V, T0)
    assert seen == [(f["primary_clv_24h"], f["pnl"], f["brier_diff"]["1.0"], {})]  # registered thresholds, k = 1 Brier
    assert (f["verdict"], f["reason"]) == branch
    assert f"**Вердикт v2-g: {branch[0]}** ({branch[1]})" in render_verdict_v2g_own(f)


def _many_weeks(later: dict[str, float], outcome: int, n: int = 24) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """``n`` markets resolving every 4 days (~14 entry weeks, ``n`` resolution days), entry book 30 h before the end,
    then the ``later`` book (the model agrees with it). binance_last = spot (g = 0): v2-g reads as v1."""
    rows: list[dict[str, Any]] = []
    outs: list[dict[str, Any]] = []
    for i in range(n):
        end = settle_ts(date(2026, 11, 3) + timedelta(days=4 * i))
        mid, entry = f"w{i}", end - 30 * H
        for t in range(entry, end - H + 1, H):
            book = {**ENTRY, "model_prob": 0.60} if t == entry else later
            rows.append(
                dict(row(t, mid, asset="BTC" if i % 2 else "ETH"), **book, end_ts=end, hours_to_end=(end - t) / H, binance_last=70_000.0)
            )
        outs.append({"market_id": mid, "kind": "above", "strike": 70_000.0, "outcome_yes": outcome})
    return rows, outs, min(int(r["ts"]) for r in rows)


def test_v2g_own_verdict_confirmed_and_rejected_on_enough_weeks():
    rows, outs, t0v = _many_weeks(LATER, 1)
    f = final_metrics_v2g_own(rows, outs, verdict_ts(t0v), t0v, t0v - DAY_S)
    assert f["positions"] == 24 and f["primary_clv_24h"]["n_clusters"] >= 10 and f["primary_clv_24h"]["n_days"] == 24
    assert f["primary_clv_24h"]["lo"] == pytest.approx(CLV) and (f["verdict"], f["reason"]) == ("confirmed", "clv")
    low = {"yes_bid": 0.29, "yes_ask": 0.31, "no_bid": 0.69, "no_ask": 0.71, "model_prob": 0.30}
    rows, outs, t0v = _many_weeks(low, 0)
    f = final_metrics_v2g_own(rows, outs, verdict_ts(t0v), t0v, t0v - DAY_S)
    assert f["primary_clv_24h"]["mean"] == pytest.approx(0.30 - 0.4329) and (f["verdict"], f["reason"]) == ("rejected", "clv")


def test_v2g_own_entries_are_causal():
    t = T0V + 5 * H
    full = final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, GATE_OWN, T0V, T0)
    # after t every market shows the entry book again and BTC Binance 2 % up: new v2-g entries, none before t may move
    later = [dict(r, **ENTRY, model_prob=0.60, binance_last=r["spot"] * 1.02) if r["ts"] >= t else r for r in ROWS_OWN]
    mod = final_metrics_v2g_own(later, OUTCOMES_OWN, GATE_OWN, T0V, T0)
    assert [e for e in mod["entries"] if e[2] < t] == [e for e in full["entries"] if e[2] < t] != []
    assert len(mod["entries"]) > len(full["entries"])  # the rows after t did add positions
    cut = final_metrics_v2g_own([r for r in ROWS_OWN if r["ts"] < t], OUTCOMES_OWN, GATE_OWN, T0V, T0)
    assert cut["entries"] == [e for e in full["entries"] if e[2] < t]


def test_weekly_v2g_own_period_sources_and_stage0():
    now = END + 2 * H
    d = weekly_v2g(ROWS_OWN, OUTCOMES_OWN, now, T0V, v1_t0=T0)
    assert not (_keys(d) & FORBIDDEN_KEYS)
    assert d["own"] == {"t0": T0V, "period_end": T0V + 112 * DAY_S, "verdict_ts": verdict_ts(T0V), "days_since_t0": (now - T0V) / DAY_S}
    assert d["positions"]["n"] == 3 and (d["positions"]["same_as_v1"], d["positions"]["only_v2g"]) == (1, 2)
    assert d["sources"]["h24"] == {"ok": 3} and d["sources"]["h24_share_na"] == 0 and d["sources"]["h24_share_missing"] == 0
    assert "power" not in d  # stage 0 only from 4 weeks after T0 v2-g
    text = render_weekly_v2g(d)
    assert "власний форвард-тест v2-g" in text and "день 3.8 з 112" in text and "частка n/a (< 26 год до кінця) 0.0 %" in text
    for hidden in HIDDEN:
        assert hidden not in text, hidden
    # 4 weeks on: the power numbers appear, still without any mean or SE
    p = weekly_v2g(ROWS_OWN, OUTCOMES_OWN, T0V + 28 * DAY_S, T0V, v1_t0=T0)
    assert set(p["power"]) == set(report.POWER_KEYS) and not (_keys(p) & FORBIDDEN_KEYS)
    assert "стадія 0" in render_weekly_v2g(p)
    # the weekly v1 block (8a period) is the default without v1_t0
    assert "own" not in weekly_v2g(ROWS_OWN, OUTCOMES_OWN, now, T0)


def test_missing_reasons_at_plus_24h():
    window = range(T0 + 23 * H, T0 + 25 * H + 1)
    # (i) no snapshot at all; (ii) m1 dropped out while others were collected; (iii) m2 present but without quotes
    gap = [r for r in ROWS if r["ts"] not in window]
    assert weekly_descriptive(gap, [], END + 2 * H, T0)["sources"]["h24_missing_reasons"] == {
        "collector_gap": 4,
        "market_absent": 0,
        "no_mid": 0,
    }
    quotes = dict.fromkeys(("yes_bid", "yes_ask", "no_bid", "no_ask"))
    mixed = [r for r in ROWS if not (r["market_id"] == "m1" and r["ts"] in window)]
    mixed = [dict(r, **quotes) if r["market_id"] == "m2" and r["ts"] in window else r for r in mixed]
    d = weekly_descriptive(mixed, [], END + 2 * H, T0)
    assert d["sources"]["h24"] == {"missing": 2, "ok": 2}
    assert d["sources"]["h24_missing_reasons"] == {"collector_gap": 0, "market_absent": 1, "no_mid": 1}
    assert "знімки є, а ринку в них немає 1; ринок є, але без mid 1" in render_weekly(d)
    # the same counts in the v2-g block
    e = weekly_v2g([_with_g(r) for r in mixed], [], END + 2 * H, T0)
    assert e["sources"]["h24_missing_reasons"] == {"collector_gap": 0, "market_absent": 1, "no_mid": 1}  # v2-g: m1, m2 only


def test_early_close_only_explains_the_missing_points():
    """Q-20261103-1 (owner 1+3): the Gamma close time (pm_gap_outcome.closed_ts, schema 38) only splits the 'missing'
    points already printed; no count of closed or early-closed positions (review 2026-11-04). m1 closed before its +24 h
    point and dropped out there; m2 closed after the end (a normal close) and has no mid at +24 h; m3 closed before the
    closing window and has no row in it."""
    window = range(T0 + 23 * H, T0 + 25 * H + 1)
    quotes = dict.fromkeys(("yes_bid", "yes_ask", "no_bid", "no_ask"))
    rows = [r for r in ROWS if not (r["market_id"] == "m1" and r["ts"] in window)]
    rows = [dict(r, **quotes) if r["market_id"] == "m2" and r["ts"] in window else r for r in rows]
    rows = [r for r in rows if not (r["market_id"] == "m3" and r["ts"] >= END - 6 * H)]
    now = END + 2 * H
    closed = {"m1": T0 + 20 * H, "m2": END + 2 * H, "m3": END - 7 * H}
    outs = [dict(o, closed_ts=closed.get(o["market_id"])) for o in OUTCOMES]
    d = weekly_descriptive(rows, outs, now, T0)
    assert d["sources"]["h24"] == {"missing": 2, "ok": 2} and d["sources"]["close"]["missing"] == 1
    assert d["sources"]["early_close"] == {"h24_missing": 1, "close_missing": 1}
    assert not (_keys(d) & FORBIDDEN_KEYS)
    text = render_weekly(d)
    assert "пояснення missing" in text and "ринок закрито до точки 1" in text and "до вікна закриття 1" in text
    assert "записано для" not in text and "раніше за кінець" not in text
    for hidden in HIDDEN:
        assert hidden not in text, hidden
    # rows read before schema 38 (no closed_ts key) or never closed: zero counts and no line
    for o in (OUTCOMES, [dict(o, closed_ts=None) for o in OUTCOMES]):
        e = weekly_descriptive(rows, o, now, T0)
        assert e["sources"]["early_close"] == dict.fromkeys(report.EARLY_CLOSE_KEYS, 0)
        assert "пояснення missing" not in render_weekly(e)


def _short_market(mid: str, end: int) -> list[dict[str, Any]]:
    """A BTC market ending ``end`` (< 26 h after T0: its +24 h point is 'n/a')."""
    return [row(t, mid, end_ts=end, hours_to_end=(end - t) / H) for t in range(T0, end - H + 1, H)]


def test_an_early_close_of_an_ok_or_na_position_changes_no_weekly_number():
    """Review 2026-11-04, item 1: a touch market closes early exactly when its level is hit, so the close time of a
    position that is not 'missing' (here m1: 'ok' at +24 h; m5: 'n/a') must not move any weekly number or line."""
    end5 = T0 + 20 * H
    rows = ROWS + _short_market("m5", end5)
    now = END + 2 * H
    o5 = dict(OUTCOMES[0], market_id="m5", end_ts=end5)
    base = [*OUTCOMES, o5]
    closed = {"m1": T0 + 30 * H, "m5": T0 + 10 * H}  # both before their end
    early = [dict(o, closed_ts=closed.get(o["market_id"])) for o in base]
    d0, d1 = weekly_descriptive(rows, base, now, T0), weekly_descriptive(rows, early, now, T0)
    assert d1["sources"]["h24"] == {"n/a": 1, "ok": 4} and d1["sources"]["close"] == {"close": 5}  # the case is real
    assert d1 == d0 and render_weekly(d1) == render_weekly(d0)


def test_weekly_results_count_only_markets_whose_end_has_passed():
    """Review 2026-11-04, item 2: a result recorded before the market's end (a touch market resolved when its level is
    hit) is not counted in ``with_settled_result`` / ``results`` until the end has passed."""
    end5 = T0 + 20 * H
    rows = ROWS + _short_market("m5", end5)
    now = T0 + 30 * H  # m5 has ended, m1..m4 (END) have not
    o5 = dict(OUTCOMES[0], market_id="m5", end_ts=end5)
    settled = [*OUTCOMES, o5]  # every row already has outcome_yes = 1
    unsettled = [*(dict(o, outcome_yes=None) for o in OUTCOMES), o5]
    d = weekly_descriptive(rows, settled, now, T0)
    assert d["positions"]["n"] == 5 and d["positions"]["ended"] == 1
    assert d["positions"]["with_settled_result"] == 1 and d["results"]["settled"] == 1
    assert d == weekly_descriptive(rows, unsettled, now, T0)
    # once the end has passed they count
    assert weekly_descriptive(rows, settled, END + 2 * H, T0)["positions"]["with_settled_result"] == 5


def test_gamma_closed_ts_on_real_touch_markets():
    """Real Gamma answers (tests/fixtures/polymarket_touch_closed_markets_2026-11-04.json, week 2025-10-13..19): a
    touch market closes when its level is hit, days before its end; another closed after the end."""
    import json

    from tradedesk.analytics.pm_calibration import iso_ts

    m = json.loads((Path(__file__).parent / "fixtures" / "polymarket_touch_closed_markets_2026-11-04.json").read_text())["markets"]
    early, late = m["632870"], m["632885"]
    end = iso_ts(early["endDate"])
    assert report.gamma_closed_ts(early) == 1760436193 < end  # 2025-10-14 10:03:13 UTC, end 2025-10-20 04:00 UTC
    assert gamma_outcome(early) == 1
    assert report.gamma_closed_ts(late) == 1760940441 > end and gamma_outcome(late) == 0  # 2025-10-20 06:07:21 UTC
    assert report.gamma_closed_ts({**early, "closed": False}) is None  # an open market has no close time
    assert report.gamma_closed_ts({**early, "closedTime": "garbage"}) is None
    assert report.gamma_closed_ts({k: v for k, v in early.items() if k != "closedTime"}) is None


def test_v1_verdict_cuts_every_v2g_row_to_entries_before_t0_v2g():
    # v2-g-only entries at / after T0V (the ETH bump): v1 does not see them, v2-g does
    bumped = _bump_eth(ROWS_G)
    assert final_metrics(bumped, OUTCOMES, verdict_ts(T0), T0) == final_metrics(ROWS_G, OUTCOMES, verdict_ts(T0), T0)
    uncut = final_metrics_v2g(bumped, OUTCOMES, verdict_ts(T0), T0, entry_before=END)
    assert uncut["positions"] == 4  # without the cut the v2-g rows would show the own test's m3 / m4
    a = final_metrics_v2g(ROWS_G, OUTCOMES, verdict_ts(T0), T0, entry_before=T0V)
    b = final_metrics_v2g(bumped, OUTCOMES, verdict_ts(T0), T0, entry_before=T0V)
    assert a == b and a["positions"] == 2 and a["entry_before"] == T0V
    # a v1 position entered at / after T0V leaves the v1 split too (m5 is v1 and v2-g at T0V)
    c = final_metrics_v2g(ROWS_G + M5, [*OUTCOMES, {**OUTCOMES[0], "market_id": "m5"}], verdict_ts(T0), T0, entry_before=T0V)
    assert c["v1_split"] == a["v1_split"] and c["positions"] == 2
    assert "лише знімки й входи до" in render_verdict_v2g(a)


async def test_runner_v1_verdict_text_unchanged_by_v2g_rows_after_t0_v2g(tmp_path, monkeypatch, migrated_store_template):
    texts = []
    for name, rows in (("a", ROWS_G), ("b", _bump_eth(ROWS_G))):
        db = tmp_path / f"{name}.sqlite"
        await _db(migrated_store_template, db, rows)
        monkeypatch.setattr(script, "T0_TS", T0)
        monkeypatch.setattr(script, "T0_V2G_TS", T0V)
        monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0) + 60))
        code, text = script.build_verdict(str(db))
        assert code == 0
        texts.append(text)
    assert texts[0] == texts[1]  # not one line of the v1 verdict print changes


async def test_runner_v1_blocks_do_not_depend_on_t0_v2g(tmp_path, monkeypatch, migrated_store_template):
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db, ROWS_OWN, OUTCOMES_OWN)
    monkeypatch.setattr(script, "T0_TS", T0)
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0) + 60))
    v1_parts, weekly_parts = [], []
    for t0v in (T0V, T0 + 50 * H, T0_V2G_TS):
        monkeypatch.setattr(script, "T0_V2G_TS", t0v)
        code, text = script.build_verdict(str(db))
        assert code == 0
        v1_parts.append(text.split(report.V2G_TITLE)[0])
        code, text = script.build_weekly(str(db), END + 2 * H, None)
        weekly_parts.append(text.split(report.V2G_TITLE)[0])
        # the v2-g block of the weekly report switches to the own period from T0 v2-g on, whatever --t0 is
        own = script.build_weekly(str(db), END + 2 * H, T0 + 3 * H)[1]
        assert ("власний форвард-тест v2-g" in own) == (END + 2 * H >= t0v)
    assert v1_parts[0] == v1_parts[1] == v1_parts[2] and weekly_parts[0] == weekly_parts[1] == weekly_parts[2]


async def test_runner_v2g_verdict_gate_and_database_checks(tmp_path, monkeypatch, capsys, migrated_store_template):
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db, ROWS_OWN, OUTCOMES_OWN)
    out = tmp_path / "v2g.md"
    # a day before the registered gate: refused by the time gate, nothing written (the wall clock is pinned: on the real
    # one the gate opens on 2027-03-07 and the run would be refused only for the fixture's first snapshot); flags that
    # could move the gate are refused; one verdict mode per run
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts_v2g(T0_V2G_TS, T0_TS) - DAY_S))
    assert script.main(["--db", str(db), "--out", str(out), "--verdict-v2g"]) == 2
    assert "not before max(T0 v2-g + 126 days" in capsys.readouterr().err and not out.exists()
    for flags in (["--now", str(GATE_OWN)], ["--t0", "1"], ["--verdict"]):
        assert script.main(["--db", str(db), "--out", str(out), "--verdict-v2g", *flags]) == 2
        assert "refused" in capsys.readouterr().err and not out.exists()
    monkeypatch.setattr(script, "T0_TS", T0)
    monkeypatch.setattr(script, "T0_V2G_TS", T0V)
    # past v1's verdict but one second before T0 v2-g + 126 days: refused
    monkeypatch.setattr(script.time, "time", lambda: float(GATE_OWN - 1))
    code, text = script.build_verdict_v2g(str(db))
    assert code == 2 and "refused" in text and "Вердикт" not in text
    monkeypatch.setattr(script.time, "time", lambda: float(GATE_OWN + 60))
    code, text = script.build_verdict_v2g(str(db))
    assert code == 0 and "**Вердикт v2-g: inconclusive** (min_sample)" in text and f"T0 v2-g = {report._d(T0V)}" in text
    # no snapshot at the registered T0 v2-g: refused
    monkeypatch.setattr(script, "T0_V2G_TS", T0V + 1)
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0V + 1) + 60))
    code, text = script.build_verdict_v2g(str(db))
    assert code == 2 and "no snapshot at the registered T0 v2-g" in text
    # another database (first snapshot is not v1's T0): refused
    monkeypatch.setattr(script, "T0_V2G_TS", T0V)
    monkeypatch.setattr(script, "T0_TS", T0 - H)
    monkeypatch.setattr(script.time, "time", lambda: float(GATE_OWN + 60))
    code, text = script.build_verdict_v2g(str(db))
    assert code == 2 and "not the registered T0" in text


async def test_runner_verdicts_default_to_their_own_files_not_the_weekly_report(tmp_path, monkeypatch, migrated_store_template):
    """Review 2026-11-01 (pm-v2g-verdict-report, item 3): without --out both verdicts wrote pm_gap_REPORT.md, which the
    Sunday timer rewrites a few days later. Each verdict now defaults to its own file beside the weekly one."""
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db, ROWS_OWN, OUTCOMES_OWN)
    weekly = tmp_path / "paper" / "pm_gap_REPORT.md"
    monkeypatch.setenv(script.ENV_OUT, str(weekly))
    assert script.main(["--db", str(db), "--now", str(END + 2 * H)]) == 0
    weekly_text = weekly.read_text(encoding="utf-8")
    monkeypatch.setattr(script, "T0_TS", T0)
    monkeypatch.setattr(script, "T0_V2G_TS", T0V)
    monkeypatch.setattr(script.time, "time", lambda: float(GATE_OWN + 60))
    assert script.main(["--db", str(db), "--verdict"]) == 0
    assert script.main(["--db", str(db), "--verdict-v2g"]) == 0
    assert weekly.read_text(encoding="utf-8") == weekly_text  # the weekly report is untouched
    v1 = (weekly.parent / script.VERDICT_NAME).read_text(encoding="utf-8")
    v2g = (weekly.parent / script.VERDICT_V2G_NAME).read_text(encoding="utf-8")
    assert "Вердикт: " in v1 and "Вердикт v2-g: " in v2g and v1 != v2g
    # an explicit --out still wins
    out = tmp_path / "elsewhere.md"
    assert script.main(["--db", str(db), "--out", str(out), "--verdict-v2g"]) == 0
    assert out.read_text(encoding="utf-8") == v2g


# ----------------------------------------------------------------------------- sensitivity: without the owner's markets
# Review docs/reviews/2026-10-21-pm-gap-tab.md, item 2. Synthetic journal rows only.

IDEA = report.PM_IDEA_TAG


def test_owner_traded_markets_tags_symbols_and_cancelled_rows():
    rows = [
        {"symbol": "PM:m1:YES", "tags": f'["{IDEA}", "pm:m1"]', "status": "closed", "opened_ts": 1_700_000_000},
        # tag prefix case-insensitive, id stripped; opened_ts as text
        {"symbol": "BTC/USDT", "tags": '["PM: m2 "]', "status": "open", "opened_ts": "1700000500.0"},
        {"symbol": "pm:m3:no", "tags": None, "status": "open"},  # symbol only, prefix and side case-insensitive
        {"symbol": "S", "tags": ["pm:m6"], "status": "closed"},  # tags already decoded
        {"symbol": "PM:m4:YES", "tags": '["pm:m4"]', "status": "cancelled"},  # cancelled: no trade, m4 stays in
        {"symbol": "PM:m1:NO", "tags": "[]", "status": " Cancelled "},  # cancelled, but m1 was also really traded
        {"symbol": "XYZ", "tags": f'["{IDEA}"]', "status": "open"},  # the idea tag without a market id
        {"symbol": "XYZ", "tags": f'["{IDEA}"]', "status": "cancelled"},  # ... cancelled: not counted
        {"symbol": "PM:m5:MAYBE", "tags": "not json", "status": "open", "opened_ts": "nan"},  # no valid side, no tags: no market
        {"symbol": "PM::YES", "tags": '["pm:", 5, {"a": 1}]', "status": None},  # empty ids are dropped
    ]
    o = report.owner_traded_markets(rows)
    assert o == {
        "checked": True,
        "reason": None,
        "markets": ["m1", "m2", "m3", "m6"],
        "rows": 4,
        "cancelled_rows": 2,
        "cancelled_only_markets": ["m4"],
        "unattributed_rows": 1,
        "journal_rows": 10,  # every row read, whatever its symbol
        "newest_opened_ts": 1_700_000_500,  # garbage / non-finite opened_ts ignored
    }
    empty = report.owner_traded_markets([])
    assert empty["markets"] == [] and empty["journal_rows"] == 0 and empty["newest_opened_ts"] is None


# m1 resolves the same way but its later YES mid is 0.8371: CLV 0.4042 instead of 0.3042, so dropping it moves the mean
ROWS_OWNER = [
    dict(r, yes_bid=0.8271, yes_ask=0.8471, no_bid=0.1529, no_ask=0.1729, model_prob=0.84) if r["market_id"] == "m1" and r["ts"] > T0 else r
    for r in ROWS
]
CLV_M1 = 0.8371 - 0.4329


def test_verdict_owner_sensitivity_is_descriptive_and_leaves_the_decision_unchanged():
    owner = report.owner_traded_markets(
        [
            {"symbol": "PM:m1:YES", "tags": f'["{IDEA}", "pm:m1"]', "status": "closed"},
            {"symbol": "PM:m2:YES", "tags": '["pm:m2"]', "status": "cancelled"},  # never filled: m2 stays
            {"symbol": "PM:zz:NO", "tags": "[]", "status": "open"},  # a market the paper never held
        ]
    )
    f = final_metrics(ROWS_OWNER, OUTCOMES, verdict_ts(T0), T0, owner=owner)
    base = final_metrics(ROWS_OWNER, OUTCOMES, verdict_ts(T0), T0)
    # the registered decision and every other number are identical with and without the journal
    assert {k: v for k, v in f.items() if k != "owner_sensitivity"} == {k: v for k, v in base.items() if k != "owner_sensitivity"}
    assert f["primary_clv_24h"]["mean"] == pytest.approx((CLV_M1 + 3 * CLV) / 4) and f["positions"] == 4
    s = f["owner_sensitivity"]
    assert s["checked"] and s["markets_excluded"] == ["m1"] and s["positions_excluded"] == 1 and s["positions"] == 3
    assert s["clv_24h"]["mean"] == pytest.approx(CLV) and s["clv_24h"]["n"] == 3
    assert s["pnl"]["mean"] == pytest.approx(PNL) and s["pnl"]["n"] == 3
    text = render_verdict(f)
    assert report.OWNER_LABEL in text and "описово, вердикт за нею не виноситься" in text
    # zz (a market the paper never held) is also a market the collector never saw: flagged, not silently matched
    assert s["unseen_markets"] == ["zz"]
    assert (
        "виключено ринків 1 (m1), позицій 1; лишилось позицій 3 (виключення може бути неповним: 1 id з журналу не "
        "знайдено в pm_gap_snapshot, див. нижче). У журналі ринків власника 2 (рядків 2;"
    ) in text
    assert (
        "- id з журналу не знайдено в pm_gap_snapshot: 1 (не з самих цифр 1, текст не друкується) — формат не той "
        "(потрібен числовий id Gamma)"
    ) in text
    assert "- прочитано рядків journal (усіх символів): 3; найновіший opened_ts: — (журнал порожній або без дат)" in text
    assert "таких рядків 1, ринків лише зі скасованими 1" in text and f"{IDEA} без market_id" in text
    assert "- CLV +24 год без ринків власника (кластер — тиждень входу): n 3," in text
    assert "- P&L на акцію без ринків власника (кластер — тиждень розв'язання): n 3," in text
    assert text.index("**Вердикт:") < text.index(report.OWNER_LABEL) < text.index("Стрес і стійкість")


def test_verdict_owner_sensitivity_not_checked_never_reads_as_zero():
    for owner in (None, report.owner_not_checked("у базі немає таблиці journal")):
        f = final_metrics(ROWS, OUTCOMES, verdict_ts(T0), T0, owner=owner)
        assert f["owner_sensitivity"]["checked"] is False and "positions_excluded" not in f["owner_sensitivity"]
        text = render_verdict(f)
        assert report.OWNER_LABEL in text and "- не перевірено: " in text and "(це не «0»)" in text
        assert "виключено ринків 0" not in text and "без ринків власника (кластер" not in text
    assert "у базі немає таблиці journal" in text


def test_v2g_own_verdict_owner_sensitivity():
    owner = report.owner_traded_markets([{"symbol": "PM:m5:YES", "tags": '["pm:m5"]', "status": "open"}])
    f = final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, GATE_OWN, T0V, T0, owner=owner)
    base = final_metrics_v2g_own(ROWS_OWN, OUTCOMES_OWN, GATE_OWN, T0V, T0)
    assert {k: v for k, v in f.items() if k != "owner_sensitivity"} == {k: v for k, v in base.items() if k != "owner_sensitivity"}
    s = f["owner_sensitivity"]
    assert (s["markets_excluded"], s["positions_excluded"], s["positions"]) == (["m5"], 1, 2)
    assert s["clv_24h"]["mean"] == pytest.approx(CLV_ETH) and s["pnl"]["mean"] == pytest.approx(PNL_ETH)
    text = render_verdict_v2g_own(f)
    assert report.OWNER_LABEL in text and "виключено ринків 1 (m5), позицій 1; лишилось позицій 2" in text
    assert text.index(report.OWNER_LABEL) < text.index("Стрес і стійкість")
    assert "- не перевірено: журнал не передано у звіт" in render_verdict_v2g_own(base)


def test_owner_sensitivity_flags_journal_ids_the_collector_never_saw():
    # review 2026-12-04 item 1: a slug instead of the numeric Gamma id cannot match; "0 excluded" must carry the caveat
    owner = report.owner_traded_markets([{"symbol": "PM:will-btc-100k:YES", "tags": "[]", "status": "open", "opened_ts": T0 + H}])
    f = final_metrics(ROWS, OUTCOMES, verdict_ts(T0), T0, owner=owner)
    s = f["owner_sensitivity"]
    assert s["unseen_markets"] == ["will-btc-100k"] and s["markets_excluded"] == [] and s["positions_excluded"] == 0
    text = render_verdict(f)
    line = next(ln for ln in text.splitlines() if ln.startswith("- виключено ринків 0"))
    assert "(виключення може бути неповним: 1 id з журналу не знайдено в pm_gap_snapshot, див. нижче)" in line
    assert "- id з журналу не знайдено в pm_gap_snapshot: 1 (не з самих цифр 1, текст не друкується) — формат не той" in text
    assert "will-btc-100k" not in text
    assert f"найновіший opened_ts: {report._d(T0 + H)}" in text
    # every id seen: no caveat
    ok = report.owner_sensitivity([], report.owner_traded_markets([{"symbol": "PM:m1:NO", "status": "open"}]), seen=["m1"])
    ok_text = "\n".join(report._owner_lines(ok, lambda k, v: k))
    assert ok["unseen_markets"] == [] and "не знайдено в pm_gap_snapshot" not in ok_text and "не перевірено" not in ok_text
    # seen not given: not checked, still a caveat rather than a silent zero
    nc = report.owner_sensitivity([], report.owner_traded_markets([{"symbol": "PM:m1:NO", "status": "open"}]))
    assert nc["unseen_markets"] is None
    assert "чи бачив колектор id з журналу, не перевірено" in "\n".join(report._owner_lines(nc, lambda k, v: k))


def test_owner_sensitivity_prints_only_numeric_unseen_ids_and_truncates_them():
    evil = "x" * 60 + "\n**bold** [link](http://e)"
    rows = [{"symbol": f"PM:{evil}:YES", "status": "open", "opened_ts": 10**20}]  # opened_ts no representable date
    rows += [{"symbol": "PM:a*b\n[c]:YES", "status": "open"}]
    rows += [{"symbol": "PM:" + "0" * 60 + ":YES", "status": "open"}]  # numeric but too long: cut
    rows += [{"symbol": f"PM:{100 + i}:NO", "status": "open"} for i in range(12)]
    s = report.owner_sensitivity([], report.owner_traded_markets(rows), seen=[])
    assert len(s["unseen_markets"]) == 15
    text = "\n".join(report._owner_lines(s, lambda k, v: f"- {k}"))
    assert "xxx" not in text and "bold" not in text and "link" not in text and "http" not in text and "a?b" not in text
    assert "0" * report.OWNER_ID_CHARS + "…, 100, " in text and "0" * (report.OWNER_ID_CHARS + 1) not in text
    # 10 numeric shown (sorted as text: the long one, 100..108), 3 numeric counted, 2 non-numeric only counted
    assert ", 108 … ще 3; не з самих цифр 2, текст не друкується)" in text and "109" not in text
    assert f"найновіший opened_ts: {10**20} (не дата)" in text
    assert all(ln.startswith(("**", "- ")) for ln in text.splitlines())  # no injected line breaks


def test_owner_sensitivity_never_prints_non_numeric_journal_text():
    # item 551: whatever follows pm: in a tag or sits between PM: and :YES|NO may be a private note; only Gamma-format
    # (all ASCII digits) ids are printed, the rest only counted
    rows = [
        {"symbol": "S", "tags": '["pm:hedge-for-wife-MARKER1"]', "status": "open"},
        {"symbol": "PM:note-MARKER2:NO", "tags": "[]", "status": "open"},
        {"symbol": "PM:٣٤:YES", "tags": "[]", "status": "open"},  # Arabic-Indic digits: isdigit, not Gamma
        {"symbol": "PM:571013:YES", "tags": '["pm:571014"]', "status": "open"},
    ]
    s = report.owner_sensitivity([], report.owner_traded_markets(rows), seen=["571014"])
    assert s["unseen_markets"] == ["571013", "hedge-for-wife-MARKER1", "note-MARKER2", "٣٤"]
    text = "\n".join(report._owner_lines(s, lambda k, v: f"- {k}"))
    assert "MARKER" not in text and "hedge" not in text and "note" not in text and "??" not in text
    assert "- id з журналу не знайдено в pm_gap_snapshot: 4 (571013; не з самих цифр 3, текст не друкується)" in text
    only_text = report.owner_sensitivity([], report.owner_traded_markets(rows[:1]), seen=[])
    line = "\n".join(report._owner_lines(only_text, lambda k, v: f"- {k}"))
    assert "pm_gap_snapshot: 1 (не з самих цифр 1, текст не друкується)" in line and "MARKER" not in line


def _journal(db: Path, rows: list[tuple[str, str, str]]) -> None:
    import sqlite3

    con = sqlite3.connect(db)
    con.executemany(
        "INSERT INTO journal (opened_ts, symbol, side, size, entry, stop, tags, status) VALUES (?, ?, 'long', 100, 0.45, 0.001, ?, ?)",
        [(T0 + 2 * H, sym, tags, status) for sym, tags, status in rows],
    )
    con.commit()
    con.close()


async def test_runner_owner_sensitivity_only_in_the_verdicts(tmp_path, monkeypatch, migrated_store_template):
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db, ROWS_OWN, OUTCOMES_OWN)
    _journal(db, [("PM:m1:YES", f'["{IDEA}", "pm:m1"]', "closed"), ("PM:m2:NO", '["pm:m2"]', "cancelled")])
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    owner = script.load_owner(str(db))
    assert owner["markets"] == ["m1"] and owner["cancelled_only_markets"] == ["m2"]
    assert owner["journal_rows"] == 2 and owner["newest_opened_ts"] == T0 + 2 * H
    # the weekly report never reads the journal and never prints the line (peeking ban)
    code, text = script.build_weekly(str(db), END + 2 * H, None)
    assert code == 0 and report.OWNER_LABEL not in text and "ринків власника" not in text
    monkeypatch.setattr(script, "T0_TS", T0)
    monkeypatch.setattr(script, "T0_V2G_TS", T0V)
    monkeypatch.setattr(script.time, "time", lambda: float(GATE_OWN + 60))
    code, text = script.build_verdict(str(db))
    assert code == 0 and text.count(report.OWNER_LABEL) == 1  # v1 only; the v2-g rows beside it are not a verdict
    # v1 holds m1-m4 and m5 (entered at T0V): m1 out, 4 left
    v1_text = text.split(report.V2G_TITLE)[0]
    assert "виключено ринків 1 (m1), позицій 1; лишилось позицій 4. У журналі" in v1_text  # m1 seen: no caveat
    assert f"- прочитано рядків journal (усіх символів): 2; найновіший opened_ts: {report._d(T0 + 2 * H)}" in v1_text
    code, text = script.build_verdict_v2g(str(db))
    assert code == 0 and "виключено ринків 0 (—), позицій 0; лишилось позицій 3. У журналі" in text  # m1 not a v2-g position here
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest  # the DB was only read


async def test_runner_owner_sensitivity_without_a_readable_journal(tmp_path, monkeypatch, migrated_store_template):
    import sqlite3

    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    assert script.load_owner(str(empty)) == report.owner_not_checked("у базі немає таблиці journal")
    assert script.load_owner(str(tmp_path / "absent.sqlite"))["checked"] is False  # never raises
    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db)
    con = sqlite3.connect(db)
    con.execute("DROP TABLE journal")
    con.execute("CREATE TABLE journal (id INTEGER PRIMARY KEY, symbol TEXT)")  # no tags / status: unreadable
    con.commit()
    con.close()
    o = script.load_owner(str(db))
    assert o["checked"] is False and o["reason"].startswith("журнал не прочитано (OperationalError")
    monkeypatch.setattr(script, "T0_TS", T0)
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0) + 60))
    code, text = script.build_verdict(str(db))
    assert code == 0 and "Вердикт: inconclusive" in text
    assert "- не перевірено: журнал не прочитано (OperationalError" in text and "(це не «0»)" in text


async def test_owner_journal_error_never_quotes_the_journal_text(tmp_path, monkeypatch, migrated_store_template):
    import sqlite3

    db = tmp_path / "db.sqlite"
    await _db(migrated_store_template, db)
    marker = "OWNER-PRIVATE-NOTE"
    raw = (marker.encode() + b"\xff").hex()  # outside the f-string: a backslash there is a SyntaxError on 3.11
    con = sqlite3.connect(db)  # invalid UTF-8 in tags: SQLite's decode error quotes the column text itself
    con.execute(
        "INSERT INTO journal (opened_ts, symbol, side, size, entry, stop, tags, status) "
        f"VALUES (?, 'PM:m1:YES', 'long', 100, 0.45, 0.001, CAST(x'{raw}' AS TEXT), 'closed')",
        (T0 + 2 * H,),
    )
    con.commit()
    con.close()
    o = script.load_owner(str(db))  # never raises on undecodable text
    assert o["checked"] is False and o["reason"] == "журнал не прочитано (OperationalError)"
    assert marker not in o["reason"]
    monkeypatch.setattr(script, "T0_TS", T0)
    monkeypatch.setattr(script.time, "time", lambda: float(verdict_ts(T0) + 60))
    code, text = script.build_verdict(str(db))
    assert code == 0 and "- не перевірено: журнал не прочитано (OperationalError)" in text and marker not in text
