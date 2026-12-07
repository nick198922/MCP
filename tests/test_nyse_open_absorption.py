import sys
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pytest

from tradedesk.analytics.nyse_open_absorption import find_entry, hour_shares, manage, nyse_clock, split_days, verdict
from tradedesk.analytics.session_stop_hunt import BAR_MS, Bars

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

DAY = date(2024, 1, 16)
CK = nyse_clock(DAY)
BLOCK = [(100.0, 101.0, 99.0, 100.0)] * 12  # 08:30-09:30: H 101, L 99
FLAT = (100.0, 100.5, 99.5, 100.0)
SWEEP = (100.0, 100.2, 98.0, 98.5)  # below L, low 98: stop 98 * 0.9995 = 97.951
BREAK = (100.5, 101.5, 100.2, 101.2)  # through H: fill 101, risk 3.049, target 105.5735
STOP, RISK, TARGET = 97.951, 3.049, 105.5735


def utc(x: int) -> str:
    return datetime.fromtimestamp(x / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


def day_bars(after_open: list[tuple[float, float, float, float]], fill: tuple[float, float, float, float] = FLAT, ck=CK) -> Bars:
    """The block, the given bars from 09:30, then ``fill`` up to one hour after the time exit."""
    n = (ck.exit_at - ck.block_start) // BAR_MS + 12
    rows = BLOCK + after_open
    rows += [fill] * (n - len(rows))
    return Bars.from_rows([(ck.block_start + i * BAR_MS, *r) for i, r in enumerate(rows)])


def mirror(b: Bars) -> Bars:
    """Reflect prices around 100: highs become lows, so a long day becomes a short day."""
    return Bars(b.t, 200 - b.o, 200 - b.low, 200 - b.h, 200 - b.c)


def trade(b: Bars, **kw):
    e, d, why = find_entry(b, CK)
    assert why == "ok"
    return manage(e, d, **kw)


def test_clock_follows_new_york_dst_and_placebo_shift():
    summer, winter = nyse_clock(date(2024, 7, 16)), CK
    assert (utc(winter.block_start), utc(winter.open_at), utc(winter.exit_at)) == (
        "2024-01-16 13:30",
        "2024-01-16 14:30",
        "2024-01-16 21:00",
    )
    assert (utc(summer.block_start), utc(summer.sweep_end), utc(summer.entry_end)) == (
        "2024-07-16 12:30",
        "2024-07-16 14:00",
        "2024-07-16 15:00",
    )
    # US clocks moved on Sunday 2024-03-10 and 2024-11-03, weeks apart from Europe
    assert [utc(nyse_clock(date(2024, 3, d)).open_at)[11:] for d in (8, 11)] == ["14:30", "13:30"]
    assert [utc(nyse_clock(date(2024, 11, d)).open_at)[11:] for d in (1, 4)] == ["13:30", "14:30"]
    p = nyse_clock(DAY, 18)
    assert p.day == "2024-01-16" and utc(p.open_at) == "2024-01-17 08:30" and p.exit_at - p.block_start == CK.exit_at - CK.block_start
    assert utc(nyse_clock(DAY, 0, (9, 0)).block_start) == "2024-01-16 14:00"


@pytest.mark.parametrize("day", [date(2024, 3, 11), date(2024, 11, 4), date(2024, 7, 16)])
def test_same_day_trades_on_both_sides_of_a_dst_change(day):
    ck = nyse_clock(day)
    e, _, why = find_entry(day_bars([SWEEP, BREAK], ck=ck), ck)
    assert why == "ok" and e.entry_idx == 13


def test_long_entry_stop_and_target():
    b = day_bars([FLAT, SWEEP, FLAT, BREAK, (101.2, 106.0, 101.0, 105.8)])
    e, d, why = find_entry(b, CK)
    assert (why, e.side, e.sweep_idx, e.entry_idx) == ("ok", 1, 13, 15)
    assert -e.fill == pytest.approx(101) and -e.stop == pytest.approx(STOP) and e.stop_pct == pytest.approx(RISK / 101)
    r = manage(e, d)
    assert (r.exit_kind, r.exit_idx, r.ambiguous) == ("target", 16, False)
    assert r.r_gross == pytest.approx(1.5)
    assert r.cost_r == pytest.approx(0.0007 * (101 + TARGET) / RISK) and r.r_net == pytest.approx(r.r_gross - r.cost_r)


def test_short_mirrors_long():
    b = mirror(day_bars([SWEEP, BREAK, (101.2, 107.0, 101.0, 105.8)]))
    e, d, why = find_entry(b, CK)
    assert (why, e.side) == ("ok", -1)
    stop = 102 * 1.0005
    assert e.fill == pytest.approx(99) and e.stop == pytest.approx(stop)
    r = manage(e, d)
    assert r.exit_kind == "target" and r.r_gross == pytest.approx(1.5)
    assert r.cost_r == pytest.approx(0.0007 * (99 + 99 - 1.5 * (stop - 99)) / (stop - 99))


def test_days_without_a_trade():
    assert find_entry(day_bars([FLAT] * 6 + [SWEEP, BREAK]), CK)[2] == "no_sweep"  # the sweep comes at 10:00
    assert find_entry(day_bars([(100, 101.0, 99.0, 100)]), CK)[2] == "no_sweep"  # touching an edge is not trading beyond it
    assert find_entry(day_bars([(100, 101.5, 98.5, 100), BREAK]), CK)[2] == "both_first"
    assert find_entry(day_bars([SWEEP] + [FLAT] * 17 + [BREAK]), CK)[2] == "no_absorption"  # the break comes at 11:00
    assert find_entry(day_bars([SWEEP] + [FLAT] * 16 + [BREAK]), CK)[0].entry_idx == 12 + 17  # 10:55 is the last entry bar
    b = day_bars([SWEEP, BREAK])
    keep = np.arange(b.t.size) != 60
    assert find_entry(Bars(b.t[keep], b.o[keep], b.h[keep], b.low[keep], b.c[keep]), CK)[2] == "gap"
    assert find_entry(b.slice(0, 80), CK)[2] == "gap" and find_entry(b.slice(0, 0), CK)[2] == "gap"


def test_first_side_decides_when_both_sides_trade_in_the_window():
    down_first = day_bars([SWEEP, BREAK])
    assert find_entry(down_first, CK)[0].side == 1
    e, _, _ = find_entry(day_bars([(100, 102.0, 99.5, 100), (100, 100, 98.0, 98.5)]), CK)
    assert e.side == -1 and e.fill == pytest.approx(99) and e.stop == pytest.approx(102 * 1.0005)


def test_touch_of_the_level_fills_and_a_gap_fills_at_the_open():
    e, _, _ = find_entry(day_bars([SWEEP, (100, 101.0, 100, 100.5)]), CK)
    assert -e.fill == pytest.approx(101)
    e, d, _ = find_entry(day_bars([SWEEP, (101.8, 102.0, 101.5, 101.9), (102, 120, 102, 119)]), CK)
    assert -e.fill == pytest.approx(101.8) and e.risk == pytest.approx(101.8 - STOP)
    assert manage(e, d).r_gross == pytest.approx(1.5)  # risk and target are measured from the real fill


def test_stop_uses_only_bars_closed_before_the_entry_bar():
    # the entry bar makes a new low (97.97) that stays above the stop of the closed bars: the stop does not move
    e, d, _ = find_entry(day_bars([SWEEP, (98.5, 101.5, 97.97, 101.2)]), CK)
    assert -e.stop == pytest.approx(STOP)
    assert manage(e, d).exit_kind == "time"
    # later lows before the entry do move it
    e, _, _ = find_entry(day_bars([SWEEP, (98.5, 99, 97.0, 98), BREAK]), CK)
    assert -e.stop == pytest.approx(97.0 * 0.9995)


def test_entry_bar_ambiguity_counts_against_the_trade():
    stop_bar = (98.5, 101.5, 97.9, 101.2)  # below the stop and through H in one bar
    b = day_bars([SWEEP, stop_bar, (101.2, 106, 101, 105)])
    r = trade(b)
    assert (r.exit_kind, r.exit_idx, r.ambiguous) == ("stop", 13, True) and r.r_gross == pytest.approx(-1)
    assert trade(b, favourable=True).r_gross == pytest.approx(1.5)
    target_bar = (100.5, 106.0, 100.2, 101.2)  # reaches the target inside the entry bar: not credited
    b = day_bars([SWEEP, target_bar, (101, 101, 97, 97.5)])
    r = trade(b)
    assert (r.exit_kind, r.ambiguous) == ("stop", True) and r.r_gross == pytest.approx(-1)
    assert trade(b, favourable=True).r_gross == pytest.approx(1.5)


def test_stop_and_target_in_one_bar_is_a_stop_and_a_gap_exits_at_the_open():
    r = trade(day_bars([SWEEP, BREAK, (101, 106, 97, 100)]))
    assert (r.exit_kind, r.ambiguous) == ("stop", True) and r.r_gross == pytest.approx(-1)
    assert trade(day_bars([SWEEP, BREAK, (101, 106, 97, 100)]), favourable=True).r_gross == pytest.approx(1.5)
    for fav in (False, True):
        r = trade(day_bars([SWEEP, BREAK, (97.0, 106, 96, 100)]), favourable=fav)
        assert r.exit_kind == "stop_gap" and r.r_gross == pytest.approx((97.0 - 101) / RISK)


def test_time_exit_at_the_16_00_close():
    b = day_bars([SWEEP, BREAK], fill=(101.5, 102, 101.2, 101.8))
    r = trade(b)
    assert r.exit_kind == "time" and r.exit_idx == 89 and r.r_gross == pytest.approx(0.8 / RISK)
    assert utc(int(b.t[89])) == "2024-01-16 20:55"


def test_tiny_stop_floor_ends_the_day():
    scale = 0.02  # block 99.98..100.02, sweep to 99.96: risk 0.11 % of price
    b = day_bars([SWEEP, BREAK, SWEEP, BREAK])
    b = Bars(b.t, *(100 + scale * (x - 100) for x in (b.o, b.h, b.low, b.c)))
    assert find_entry(b, CK)[2] == "tiny_stop"
    e, _, why = find_entry(b, CK, min_risk=0.0)
    assert why == "ok" and e.stop_pct == pytest.approx((100.02 - 99.96 * 0.9995) / 100.02)


def test_runner_keeps_ten_percent_with_a_stop_at_the_entry():
    hit = (101.2, 106.0, 101.1, 105.8)
    r = trade(day_bars([SWEEP, BREAK, hit], fill=(107, 108, 106.5, 107)), runner=0.1)
    assert r.r_gross == pytest.approx(0.9 * 1.5 + 0.1 * 6 / RISK)
    assert r.cost_r == pytest.approx(0.0007 * (101 + 0.9 * TARGET + 0.1 * 107) / RISK)
    assert trade(day_bars([SWEEP, BREAK, hit], fill=(101.5, 102, 100, 107)), runner=0.1).r_gross == pytest.approx(1.35)
    back = (101.2, 106.0, 100.9, 105.8)  # the target bar also touches the entry price: the rest leaves at zero
    assert trade(day_bars([SWEEP, BREAK, back], fill=(107, 108, 106.5, 107)), runner=0.1).r_gross == pytest.approx(1.35)
    assert trade(day_bars([SWEEP, BREAK, (101, 101, 97, 98)]), runner=0.1).r_gross == pytest.approx(-1)


def test_close_trigger_waits_for_a_close_and_knows_that_bar():
    b = day_bars([SWEEP, (100.5, 101.5, 100, 100.8), (100.8, 101.6, 97.5, 101.4), (101.4, 110, 101, 109)])
    e, d, _ = find_entry(b, CK, trigger="close")
    assert e.entry_idx == 14 and -e.fill == pytest.approx(101.4) and -e.stop == pytest.approx(97.5 * 0.9995)
    r = manage(e, d)  # the entry bar's own low is behind the entry
    assert r.r_gross == pytest.approx(1.5) and not r.ambiguous


def test_first_half_hour_level_is_active_only_from_10_00():
    b = day_bars([SWEEP, (99, 101.5, 99, 100)] + [FLAT] * 4 + [FLAT, (100.5, 102, 100.4, 101.8)])
    e, _, _ = find_entry(b, CK, level="or30")
    assert e.entry_idx == 12 + 7 and -e.fill == pytest.approx(101.5)


def test_poc_level():
    b = day_bars([SWEEP, (98.5, 100.6, 98.4, 100.4)])
    b.h[:12], b.low[:12] = 101.0, 99.0
    b.h[5], b.low[5] = 100.30, 100.27  # one narrow bar with most of the volume, inside bin [100.25, 100.333]
    vol = np.ones(b.t.size)
    vol[5] = 100.0
    e, _, _ = find_entry(b, CK, level="poc", vol=vol)
    assert -e.fill == pytest.approx(100.25 + 1 / 24) and e.entry_idx == 13
    short, _, _ = find_entry(mirror(b), CK, level="poc", vol=vol)
    assert short.side == -1 and short.fill == pytest.approx(200 - 100.25 - 1 / 24)
    opened_beyond = day_bars([(100, 100.9, 98, 100.6), (100.6, 100.8, 100.5, 100.7)])
    opened_beyond.h[5], opened_beyond.low[5] = 100.30, 100.27
    assert -find_entry(opened_beyond, CK, level="poc", vol=vol)[0].fill == pytest.approx(100.6)
    with pytest.raises(ValueError, match="needs vol"):
        find_entry(b, CK, level="poc")
    assert find_entry(b, CK, level="poc", vol=np.zeros(b.t.size))[2] == "no_level"


def random_walk(days: int, seed: int) -> Bars:
    """Driftless 5m bars of 08:30-16:00 for ``days`` consecutive dates (20 steps per bar, sigma 0.15 % per bar)."""
    rng = np.random.default_rng(seed)
    x = 100 * np.exp(np.cumsum(rng.normal(0, 0.0015 / 20**0.5, size=(days, 90 * 20)), axis=1))
    x = np.concatenate([np.full((days, 1), 100.0), x], axis=1)
    o, c = x[:, :-1:20], x[:, 20::20]
    steps = x[:, 1:].reshape(days, 90, 20)
    t = np.array([nyse_clock(date.fromordinal(DAY.toordinal() + d)).block_start for d in range(days)])[:, None] + np.arange(90) * BAR_MS
    h, low = np.maximum(steps.max(axis=2), o), np.minimum(steps.min(axis=2), o)
    return Bars(t.ravel(), *(a.ravel() for a in (o, h, low, c)))


@pytest.mark.parametrize("kw", [{}, {"trigger": "close"}, {"level": "or30"}])
def test_entry_ignores_later_bars_and_outcome_ignores_bars_after_the_exit(kw):
    b = random_walk(250, 3)
    seen = 0
    for d in range(250):
        ck = nyse_clock(date.fromordinal(DAY.toordinal() + d))
        e, day, _ = find_entry(b, ck, **kw)
        if e is None:
            continue
        seen += 1
        i = int(np.searchsorted(b.t, ck.block_start))

        def shocked(k: int) -> Bars:
            c = Bars(b.t, b.o.copy(), b.h.copy(), b.low.copy(), b.c.copy())
            for a in (c.o, c.h, c.low, c.c):
                a[k:] *= 1.5  # noqa: B023
            return c

        assert find_entry(shocked(i + e.entry_idx + 1), ck, **kw)[0] == e
        r = manage(e, day)
        e2, day2, _ = find_entry(shocked(i + r.exit_idx + 1), ck, **kw)
        assert manage(e2, day2) == r
        if e.live_bar:  # the entry bar's adverse extreme and close change neither the fill nor the stop
            c = shocked(b.t.size)
            j = i + e.entry_idx
            if e.side > 0:
                c.low[j] *= 0.9
            else:
                c.h[j] *= 1.1
            assert find_entry(c, ck, **kw)[0] == e
    assert seen >= 5


def test_no_edge_on_a_driftless_walk():
    """A lookahead would show up as a positive gross mean. Exact fills on a 20-step walk flatter it by about 0.03R (the step
    overshoots the level); with 320 steps per bar the mean is zero within its error."""
    b = random_walk(6000, 11)
    r, fav = [], []
    for d in range(6000):
        e, day, _ = find_entry(b, nyse_clock(date.fromordinal(DAY.toordinal() + d)))
        if e is not None:
            r.append(manage(e, day).r_gross)
            fav.append(manage(e, day, favourable=True).r_gross)
    se = float(np.std(r)) / len(r) ** 0.5
    assert len(r) > 500 and -0.1 - 3 * se < np.mean(r) < 3 * se
    assert np.mean(fav) >= np.mean(r)


def test_verdict_order():
    assert verdict(0.15, (0.02, 0.28), 0.12, (0.01, 0.23))[0] == "confirmed"
    assert verdict(0.15, (0.02, 0.28), 0.12, (-0.01, 0.25))[0] == "inconclusive"  # the difference may be noise
    assert verdict(0.09, (0.02, 0.16), 0.12, (0.01, 0.23))[0] == "inconclusive"
    assert verdict(0.0, (-0.12, 0.12), 0.03, (-0.1, 0.16))[0] == "inconclusive"  # a wide null is not a no
    assert verdict(-0.2, (-0.3, -0.1), 0.05, (-0.1, 0.2)) == ("rejected", "(a) upper CI of the mean < 0.10R")
    code, why = verdict(0.0, (-0.12, 0.12), -0.01, (-0.15, 0.13))
    assert code == "rejected" and "(a)" not in why and "does not exclude" in why
    assert "does not exclude" not in verdict(-0.2, (-0.3, -0.1), -0.01, (-0.15, 0.13))[1]


def test_calendar_of_the_runner():
    import verify_nyse_open_absorption as v

    days, weekend = split_days(v.FIRST_DAY, v.LAST_DAY, v.HOLIDAYS)
    per_year = [sum(d.year == y for d in days) for y in range(2021, 2026)]
    assert per_year == [252, 251, 250, 252, 250]  # NYSE trading days per year
    assert date(2025, 1, 9) not in days and date(2026, 11, 26) not in days and date(2026, 11, 27) in days
    assert all(date.fromisoformat(d) in days for d in v.HALF_DAYS) and len(v.HALF_DAYS) == 11
    assert not set(days) & set(weekend) and {d.weekday() for d in weekend} == {5, 6}


def test_hour_shares():
    t0 = CK.open_at - 12 * 3_600_000
    rows = [(t0 + i * BAR_MS, 100.0, 101.0, 100.0, 100.0 * np.exp(0.001)) for i in range(288)]
    b = Bars.from_rows(rows)
    vol = np.ones(288)
    first = slice(12 * 12, 13 * 12)
    vol[first] = 24.0
    b.h[first], b.c[first] = 102.0, 100.0 * np.exp(0.002)
    s = hour_shares(b, vol, DAY)
    assert s.shape == (24, 3)
    assert s[12] == pytest.approx([24 / 47, 4 / 27, 1.0]) and s[0] == pytest.approx([1 / 47, 1 / 27, 0.5])
    assert hour_shares(b.slice(0, 287), vol[:287], DAY) is None


def test_runner_stages_on_synthetic_bars(tmp_path, monkeypatch, capsys):
    """Both stages end to end on a driftless synthetic market; ``count`` must not compute any outcome."""
    import verify_nyse_open_absorption as v
    from common_helpers import write_json

    monkeypatch.setattr(v, "LAST_DAY", date(2021, 6, 30))
    monkeypatch.setattr(v, "SPLIT", "2021-04-01")
    for k, s in enumerate(v.CORE):
        rng = np.random.default_rng(k)
        t = np.arange(
            int(datetime(2021, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2021, 7, 1, tzinfo=UTC).timestamp() * 1000), BAR_MS
        )
        x = 100 * np.exp(np.concatenate([[0], np.cumsum(rng.normal(0, 0.0005, t.size * 5))]))
        o, c, st = x[:-1:5], x[5::5], x[1:].reshape(-1, 5)
        rows = np.column_stack([t, o, np.maximum(o, st.max(1)), np.minimum(o, st.min(1)), c, np.ones(t.size), o])
        mon = np.array([datetime.fromtimestamp(ts / 1000, tz=UTC).month for ts in t])
        for m in range(1, 7):
            write_json(v.path(tmp_path, s, 2021, m), {"rows": rows[mon == m].tolist()})
    with monkeypatch.context() as mp:
        mp.setattr(v, "manage", lambda *a, **k: pytest.fail("stage 0 computed an outcome"))
        v.stage_count(tmp_path, v.CORE, tmp_path / "none")
    out = capsys.readouterr().out
    assert "→ активи: BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT" in out
    v.stage_report(tmp_path, v.CORE)
    out = capsys.readouterr().out
    assert "**Вердикт за реєстрацією: " in out and all(name in out for name in list(v.VARIANTS)[1:])
