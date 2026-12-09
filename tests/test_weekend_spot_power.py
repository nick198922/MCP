import math

import pytest

from tradedesk.analytics.funding_crowding import Bars
from tradedesk.analytics.weekend_spot_power import (
    Z_HOLM3_80,
    calibrate_common,
    extra_weeks_needed,
    ic_var,
    member_turnover,
    pair_base,
    projected_mde,
    usd_turnover,
    week_size,
)
from tradedesk.analytics.xs_anchor_spot import run_starts

DAY_MS = 86_400_000


def bars(days, qv=1e7, close=1.0):
    return Bars.from_rows([[d * DAY_MS, close, close, close, close, 1.0, qv] for d in days])


def test_pair_base_quotes_and_exclusions():
    known = {"ETH", "ADA"}
    assert pair_base("ETHBTC", known) == ("ETH", "BTC")
    assert pair_base("ADABUSD", known) == ("ADA", "BUSD")
    assert pair_base("ADAUSDT", known) == ("ADA", "USDT")
    assert pair_base("BTCUSDT", known) is None  # the hedge itself
    assert pair_base("USDCUSDT", known) is None  # stablecoin
    assert pair_base("ETHUPUSDT", known) is None  # leveraged token
    assert pair_base("ETHBNB", known) is None  # quote not counted
    assert pair_base("BTC", known) is None


def test_usd_turnover_converts_and_drops_missing_days():
    b = bars([10, 11, 12], qv=2.0)
    assert usd_turnover(b, None) == {10: 2.0, 11: 2.0, 12: 2.0}
    assert usd_turnover(b, {10: 100.0, 12: 50.0}) == {10: 200.0, 12: 100.0}


def test_member_turnover_age_liquidity_and_entry_bar():
    days = list(range(100, 200))
    b = bars(days, qv=6e6)
    st = run_starts(b)
    qv = usd_turnover(b, None)
    assert member_turnover(b, st, qv, 150) == pytest.approx(6e6)
    assert member_turnover(b, st, qv, 120) is None  # age 20 < 30
    assert member_turnover(b, st, qv, 250) is None  # no entry bar
    thin = bars(days, qv=4e6)
    assert member_turnover(thin, run_starts(thin), usd_turnover(thin, None), 150) is None


def test_member_turnover_ignores_data_after_sat():
    b1 = bars(range(100, 200), qv=6e6)
    rows = [[d * DAY_MS, 1, 1, 1, 1, 1.0, 6e6] for d in range(100, 151)]
    rows += [[d * DAY_MS, 9, 9, 9, 9, 1.0, 1.0] for d in range(151, 200)]
    b2 = Bars.from_rows(rows)
    a = member_turnover(b1, run_starts(b1), usd_turnover(b1, None), 150)
    b = member_turnover(b2, run_starts(b2), usd_turnover(b2, None), 150)
    assert a == b


def test_member_turnover_ignores_saturday_close():
    # A x6 close-to-close jump on Saturday itself would break the run in run_starts; membership must not see it.
    days = range(100, 200)
    flat = bars(days, qv=6e6)
    rows = [[d * DAY_MS, 1, 1, 1, 1, 1.0, 6e6] for d in range(100, 150)]
    rows += [[d * DAY_MS, 6, 6, 6, 6, 1.0, 6e6] for d in range(150, 200)]
    jump = Bars.from_rows(rows)
    a = member_turnover(flat, run_starts(flat), usd_turnover(flat, None), 150)
    b = member_turnover(jump, run_starts(jump), usd_turnover(jump, None), 150)
    assert a == pytest.approx(6e6)
    assert b == a
    # The jump does count from the next week on (the run now starts at 150, age 7 < 30 on day 157).
    assert member_turnover(jump, run_starts(jump), usd_turnover(jump, None), 157) is None


def test_model_rejects_tiny_universes():
    with pytest.raises(ValueError):
        ic_var(2, 0.01)
    with pytest.raises(ValueError):
        calibrate_common(0.1, 1)


def test_week_size_counts_bases_once():
    assert week_size({"ETH": [None, 6e6], "ADA": [None], "XRP": [7e6, 8e6]}) == 2


def test_projected_mde_matches_closed_form():
    a = calibrate_common(0.1454, 186)
    assert ic_var(186, a) == pytest.approx(0.1454**2)
    mde = projected_mde([186] * 255, a, nw_ratio=1.0)
    assert mde == pytest.approx(Z_HOLM3_80 * 0.1454 / math.sqrt(255))
    assert projected_mde([], a) == math.inf


def test_extra_weeks_needed_monotone():
    a = calibrate_common(0.1454, 186)
    base = [186] * 255
    k_big = extra_weeks_needed(base, 186, a, 0.025)
    k_small = extra_weeks_needed(base, 50, a, 0.025)
    assert k_big is not None and k_small is not None and k_small > k_big
    assert projected_mde(base + [186] * k_big, a) <= 0.025 < projected_mde(base + [186] * (k_big - 1), a)
    assert extra_weeks_needed(base, 50, a, 0.001, cap=10) is None
