"""Fill share within a fixed horizon (analytics.fill_horizon) and the checkpoint row «S17 1d: частка заповнення за 14 днів»
(registration 29.12, card IDEA-20261030-demo-setups-depth). Synthetic cases with analytic expectations."""

from __future__ import annotations

import dataclasses
import math

import pytest

from tradedesk.analytics import checkpoint as cp
from tradedesk.analytics import fill_horizon as fh
from tradedesk.analytics.catalyst_scalp import wilson_ci

D = fh.DAY_MS
H = 14 * D


def test_counts_on_the_horizon_and_wilson():
    ps = [
        fh.Placement(0, 1 * D),  # within
        fh.Placement(0, H - 1),  # within (last ms)
        fh.Placement(0, H),  # exactly at the horizon: not within
        fh.Placement(0, None),  # never filled
    ]
    h = fh.horizon_fill(ps, H, 20 * D)
    assert (h.k, h.n, h.young, h.young_filled, h.unknown) == (2, 4, 0, 0, 0)
    assert h.share == 0.5
    # Wilson for 2 / 4: centre (0.5 + z²/8) / (1 + z²/4) = 0.5, half-width z·sqrt(1/16 + z²/64) / (1 + z²/4)
    z = 1.959964
    half = z * math.sqrt(0.25 / 4 + z * z / 64) / (1 + z * z / 4)
    assert (h.lo, h.hi) == pytest.approx((0.5 - half, 0.5 + half), abs=1e-12)


def test_young_placements_stay_out_even_when_filled():
    now = 30 * D
    ps = [fh.Placement(now - 5 * D, now - 4 * D), fh.Placement(now - 3 * D, None), fh.Placement(0, 2 * D)]
    h = fh.horizon_fill(ps, H, now)
    assert (h.k, h.n, h.young, h.young_filled) == (1, 1, 2, 1)
    # the horizon ends exactly at now: counted
    assert fh.horizon_fill([fh.Placement(now - H, None)], H, now).n == 1


def test_unknown_fill_time_is_out_of_the_share():
    h = fh.horizon_fill([fh.Placement(0, None, known=False), fh.Placement(0, D)], H, 20 * D)
    assert (h.k, h.n, h.unknown) == (1, 1, 1)
    h = fh.horizon_fill([fh.Placement(19 * D, None, known=False)], H, 20 * D)
    assert (h.n, h.young, h.young_filled, h.unknown) == (0, 1, 1, 0)


def test_result_at_t_does_not_depend_on_data_after_t():
    t = 40 * D
    base = [fh.Placement(0, 3 * D), fh.Placement(10 * D, None), fh.Placement(20 * D, 21 * D)]
    h0 = fh.horizon_fill(base, H, t)
    # later: the unfilled placement fills after t, a young one fills after t, new placements appear after t
    later = [fh.Placement(0, 3 * D), fh.Placement(10 * D, t + D), fh.Placement(20 * D, 21 * D), fh.Placement(t + D, t + 2 * D)]
    h1 = fh.horizon_fill(later, H, t)
    assert (h1.k, h1.n, h1.lo, h1.hi) == (h0.k, h0.n, h0.lo, h0.hi)
    # a fill recorded at a time after t is unknown at t even if it would fall inside the horizon
    assert fh.horizon_fill([fh.Placement(0, 5 * D)], H, 4 * D).young_filled == 0


def test_combine_sums_groups_with_their_own_now():
    a = fh.horizon_fill([fh.Placement(0, D), fh.Placement(0, None)], H, 20 * D)
    b = fh.horizon_fill([fh.Placement(0, D), fh.Placement(10 * D, D * 11)], H, 15 * D)  # second censored
    c = fh.combine([a, b])
    assert (c.k, c.n, c.young, c.young_filled) == (2, 3, 1, 1)
    assert (c.lo, c.hi) == wilson_ci(2, 3)
    e = fh.combine([])
    assert e.n == 0 and e.share is None and math.isnan(e.lo)
    with pytest.raises(ValueError):
        fh.horizon_fill([], 0, 0)


S17 = next(s for s in cp.DEMO if s.setup == "S17")


def _t(status: str, sig_day: float | None, opened_day: float | None = None, note: str = "", **kw):
    return {
        "setup": "S17",
        "timeframe": "1d",
        "version": "v10",
        "status": status,
        "signal_ts": None if sig_day is None else int(sig_day * D),
        "opened_ts": None if opened_day is None else int(opened_day * D),
        "rest_until": None if sig_day is None else int((sig_day + 91) * D),
        "note": note,
        **kw,
    }


def test_s17_spec_registers_14_days_and_passport_ref():
    assert S17.fill_horizon_days == cp.S17_FILL_HORIZON_DAYS == 14
    assert S17.fill_horizon_ref == (256, 317)  # passport OOS, run 29.12


def test_demo_placements_by_status():
    now = 100 * D
    trades = [
        _t("closed", 0, 3),  # anchor day 1, filled day 3: within
        _t("open", 10, 40),  # anchor 11, filled day 40: after 14 days
        _t("missed", 20, 21),  # not filled (opened_ts is the placement time)
        _t("pending", 30, 31),  # still resting: not filled within 14 days
        _t("missed", 40, 41, note="cancel; no position after the fill"),  # filled, time unknown
        _t("rejected", 50),
        _t("unknown", 50),
        _t("closed", None, 5),  # no anchor
        _t("closed", 95, 96),  # young, filled
        _t("closing", 60, 200),  # fill after now: unknown at now -> not filled
    ]
    places, no_anchor = cp.horizon_placements(trades, now)
    assert no_anchor == 1 and len(places) == 7
    spec = dataclasses.replace(S17, fill_horizon_ref=None)
    row = cp.fill_horizon_row(spec, trades, now)
    assert row["key"] == "demo:S17:fill_14d" and row["verdict"] == cp.COUNTS_ONLY
    assert (row["n"], row["counters"]["заповнено за горизонт"]) == (5, 1)
    assert row["metric"] == pytest.approx(0.2)
    assert row["band"]["passport"] is None
    assert any("горизонт ще не минув" in x and ": 1, з них уже заповнені 1" in x for x in row["notes"])
    assert any("невідомий час" in x and x.endswith(": 1") for x in row["notes"])
    assert any("без часу сигналу" in x for x in row["notes"])
    assert any("ще не пораховано" in x for x in row["notes"])


def test_row_never_gives_a_verdict_even_far_from_the_passport():
    now = 400 * D
    trades = [_t("closed", i, i + 50) for i in range(40)]  # all filled after 14 days: share 0
    spec = dataclasses.replace(S17, fill_horizon_ref=(90, 100))
    row = cp.fill_horizon_row(spec, trades, now)
    assert (row["n"], row["metric"], row["verdict"], row["side"]) == (40, 0.0, cp.COUNTS_ONLY, None)
    assert row["band"]["passport"] == pytest.approx(0.9)
    assert any(x == "частка паспорта в 95 % CI демо: ні (описово, рішення не дає)" for x in row["notes"])
    assert any(x.startswith("паспорт за тим самим правилом (OOS): 90 з 100") for x in row["notes"])


def test_demo_forward_puts_the_row_after_the_fill_row_and_render_reads_it():
    now = 100 * D
    trades = [_t("closed", 0, 3), _t("pending", 50)]
    import dataclasses

    rows = cp.demo_forward(dataclasses.replace(S17, fill_horizon_ref=None), trades, now)
    keys = [r["key"] for r in rows]
    assert keys == ["demo:S17", "demo:S17:fill", "demo:S17:fill_14d"]
    fill = rows[1]
    assert fill["verdict"] == cp.EARLY  # the existing row is unchanged: no deadline passed yet
    assert cp._metric_text(rows[2]) == "50 %"
    assert cp._band_text(rows[2]).startswith("паспорт —; 95 % CI демо")
