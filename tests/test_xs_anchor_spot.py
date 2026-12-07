"""Spot panel of the anchoring factor (analytics/xs_anchor_spot.py): universe, run-limited nearness, gate arithmetic."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

from tradedesk.analytics.funding_crowding import Bars
from tradedesk.analytics.xs_anchor import FEATURES, near_high
from tradedesk.analytics.xs_anchor_spot import (
    PANEL_COLS,
    count_weeks,
    current_run_start,
    near_high_run,
    projected_mde,
    run_starts,
    scale_jumps,
    spot_base,
    spot_features,
    week_rows,
    weeks_needed,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import verify_xs_anchor_spot as vas  # noqa: E402

T0 = 20_000  # a day index (2024-10-04); only differences matter


def bars(closes: dict[int, float], qv: float = 1e7) -> Bars:
    return Bars(
        dict(closes),
        {d: c * 1.01 for d, c in closes.items()},
        {d: c * 0.99 for d, c in closes.items()},
        dict(closes),
        dict.fromkeys(closes, qv),
    )


def walk(start: int, n: int, p0: float = 1.0, step: float = 0.001) -> dict[int, float]:
    return {start + i: p0 * (1 + step * math.sin(i / 3.0)) * (1 + step) ** i for i in range(n)}


def test_spot_base_filters_quotes_stables_and_leveraged_tokens() -> None:
    known = {"BTC", "ETH", "BNB", "JUP"}
    assert spot_base("BTCUSDT", known) == "BTC"
    assert spot_base("JUPUSDT", known) == "JUP"  # ends with UP, but "J" is not a base
    assert spot_base("BTCUPUSDT", known) is None
    assert spot_base("ETHDOWNUSDT", known) is None
    assert spot_base("BNBBULLUSDT", known) is None
    assert spot_base("BULLUSDT", known) is None
    assert spot_base("USDCUSDT", known) is None
    assert spot_base("WBTCUSDT", known) is None
    assert spot_base("ETHBTC", known) is None
    assert spot_base("USDT", known) is None


def test_near_high_run_ignores_the_old_token_on_a_reused_ticker() -> None:
    old = {T0 + i: 100.0 for i in range(200)}
    new = {T0 + 230 + i: 1.0 + 0.001 * i for i in range(330)}
    b = bars({**old, **new})
    t = T0 + 230 + 330
    st = run_starts(b)
    rs = current_run_start(st, b, t)
    assert rs == T0 + 230
    assert near_high_run(b, t, rs) == pytest.approx(1.0)
    assert near_high(b, t) == pytest.approx(new[t - 1] / 100.0)  # the unrestricted version sees the old high


def test_gap_of_seven_days_keeps_the_run_and_eight_days_breaks_it() -> None:
    b = bars({T0: 1.0, T0 + 8: 1.0, T0 + 17: 1.0})
    st = run_starts(b)
    assert st[T0 + 8] == T0  # 7 missing days
    assert st[T0 + 17] == T0 + 17  # 8 missing days


def test_features_before_t_do_not_change_when_later_bars_change() -> None:
    t = T0 + 400
    base = walk(T0, 500)
    btc = bars(walk(T0, 500, 30_000.0, 0.002))
    a = bars(base)
    changed = {d: (c * 3.0 if d >= t else c) for d, c in base.items()}
    b = bars(changed)
    fa = spot_features(a, btc, t, current_run_start(run_starts(a), a, t))
    fb = spot_features(b, btc, t, current_run_start(run_starts(b), b, t))
    assert fa == fb
    assert fa["NEAR365"] is not None


def test_week_rows_universe_and_layout() -> None:
    t = T0 + 400
    btc = bars(walk(T0, 420, 30_000.0, 0.002), qv=1e9)
    data = {
        "BTCUSDT": btc,
        "AAAUSDT": bars(walk(T0, 420, 2.0, 0.003)),
        "BBBUSDT": bars(walk(T0, 420, 2.0, 0.003), qv=1e6),  # illiquid
        "CCCUSDT": bars(walk(t - 10, 30, 2.0, 0.003)),  # young
        "BTCUPUSDT": bars(walk(T0, 420, 2.0, 0.003)),  # leveraged
    }
    starts = {s: run_starts(b) for s, b in data.items()}
    rows, why = week_rows(data, starts, btc, t, known_bases={"BTC", "AAA", "BBB", "CCC", "BTCUP"})
    assert sorted(r[0] for r in rows) == ["AAAUSDT", "BTCUSDT"]
    assert why["illiquid"] == 1 and why["young"] == 1 and why["excluded"] == 1
    r = next(r for r in rows if r[0] == "AAAUSDT")
    assert len(r) == len(PANEL_COLS) + len(FEATURES)
    ix = {c: i for i, c in enumerate(PANEL_COLS)}
    a = data["AAAUSDT"]
    assert r[ix["r"]] == pytest.approx(a.close[t + 6] / a.open[t] - 1.0)
    assert r[ix["fund"]] is None and r[ix["fund_long"]] == 0.0


def test_non_return_columns_ignore_bars_after_t() -> None:
    t = T0 + 400
    btc = bars(walk(T0, 420, 30_000.0, 0.002), qv=1e9)
    base = walk(T0, 420, 2.0, 0.003)
    later = {d: (c * 0.5 if d >= t else c) for d, c in base.items()}
    out = []
    for closes in (base, later):
        data = {"BTCUSDT": btc, "AAAUSDT": bars(closes)}
        rows, _ = week_rows(data, {s: run_starts(b) for s, b in data.items()}, btc, t, known_bases={"BTC", "AAA"})
        r = next(r for r in rows if r[0] == "AAAUSDT")
        ix = {c: i for i, c in enumerate(PANEL_COLS)}
        out.append([x for i, x in enumerate(r) if i not in (ix["r"], ix["r_lag1"], ix["trunc"])])
    assert out[0] == out[1]


def test_gate_arithmetic() -> None:
    # 2.8 * 0.202 / 0.03 = 18.853 -> 355.45 -> 356 weeks; the step-0 perp panel had 217 (MDE 0.0384)
    assert weeks_needed(0.202, 0.03) == 356
    assert projected_mde(0.202, 356) <= 0.03 < projected_mde(0.202, 355)
    assert projected_mde(0.202, 217) == pytest.approx(0.0384, abs=1e-4)
    with pytest.raises(ValueError):
        projected_mde(0.2, 0)
    assert count_weeks([49, 50, 120, 0], min_n=50) == 2


def test_scale_jumps_flags_redenomination() -> None:
    b = bars({T0: 1.0, T0 + 1: 1.1, T0 + 2: 1100.0, T0 + 3: 1000.0})
    assert scale_jumps(b) == [(T0 + 2, pytest.approx(1000.0))]


def test_redenomination_starts_a_new_run_on_the_jump_day() -> None:
    b = bars({T0: 1.0, T0 + 1: 1.1, T0 + 2: 1100.0, T0 + 3: 1000.0})
    st = run_starts(b)
    assert st[T0 + 1] == T0
    assert st[T0 + 2] == T0 + 2
    assert st[T0 + 3] == T0 + 2
    assert run_starts(b, jump_ratio=None)[T0 + 3] == T0
    down = bars({T0: 1000.0, T0 + 1: 1.0, T0 + 2: 1.05})  # x0.001 (e.g. QUICK 2023)
    assert run_starts(down)[T0 + 2] == T0 + 1


def test_near_high_run_after_redenomination_ignores_the_old_scale() -> None:
    old = {T0 + i: 1000.0 for i in range(100)}
    new = {T0 + 100 + i: 1.0 + 0.001 * i for i in range(330)}  # x0.001 on T0+100, no gap
    b = bars({**old, **new})
    t = T0 + 430
    rs = current_run_start(run_starts(b), b, t)
    assert rs == T0 + 100
    assert near_high_run(b, t, rs) == pytest.approx(1.0)


def test_fetch_resumes_list_and_null_month_files(tmp_path: Path) -> None:
    files = {"list": "[[1514764800000, 1, 2, 0.5, 1.5, 10, 0, 100]]", "empty": "[]", "null": "null"}
    files |= {"error": '{"error": "rate_limited"}', "cut": "[[1514764800000, 1,", "blank": ""}
    for k, v in files.items():
        (tmp_path / f"{k}.json").write_text(v)
    done = {k for k in files if vas.month_cached(tmp_path / f"{k}.json")}
    assert done == {"list", "empty", "null"}
    assert not vas.month_cached(tmp_path / "missing.json")
