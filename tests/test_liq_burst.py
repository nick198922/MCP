"""Tests of analytics.liq_burst (card IDEA-20261231-liq-burst-maker-bid, step 0; synthetic cases, labelled)."""

from __future__ import annotations

import math

import pytest

from tradedesk.analytics import liq_burst as lb

M = 1_000_000.0


def test_per_second_sums_and_sorts_and_drops_bad():
    rows = [(10, 1.0), (5, 2.0), (10, 3.0), (7, float("nan")), (8, -1.0), (9, 0.0)]
    assert lb.per_second(rows) == [(5, 2.0), (10, 4.0)]


def test_rolling_sum_window_edges():
    # synthetic: rows at 0, 30, 59, 60, 120 (1 M each); window [t-59, t]
    s = lb.per_second([(0, M), (30, M), (59, M), (60, M), (120, M)])
    got = {t: (cur, prev) for t, cur, prev in lb.rolling_sums(s)}
    assert got[59] == (3 * M, 2 * M)  # 0, 30, 59 in; just before: 0, 30
    assert got[60] == (3 * M, 3 * M)  # 0 dropped, 60 added; S(59) = 3 M
    assert got[120] == (M, M)  # only 120; S(119) = [60, 119] = 60 -> 1 M


def test_trigger_at_crossing_instant_not_first_liquidation():
    # synthetic: 1 M at 100, 110, 125 -> 3 M first reached at 125, the burst began at 100
    s = lb.per_second([(100, M), (110, M), (125, M)])
    tr = lb.triggers(s, 3 * M)
    assert [t.ts for t in tr] == [125]
    assert tr[0].sum_usd == pytest.approx(3 * M)


def test_no_trigger_when_rows_never_coexist_in_window():
    s = lb.per_second([(0, 2 * M), (60, 2 * M)])  # 60 s apart: never in the same [t-59, t]
    assert lb.triggers(s, 3 * M) == []
    s2 = lb.per_second([(0, 2 * M), (59, 2 * M)])
    assert [t.ts for t in lb.triggers(s2, 3 * M)] == [59]


def test_staying_above_is_one_trigger_and_refractory_30_min():
    rows = [(t, 2 * M) for t in range(0, 300, 10)]  # sum stays above 3 M for minutes: one crossing at 10
    rows += [(1000, 5 * M)]  # new crossing inside 30 min of 10: skipped
    rows += [(1810, 5 * M)]  # 1800 s after the first trigger: fires
    rows += [(1900, 5 * M)]  # inside the pause of 1810: skipped, and does not restart it
    rows += [(3611, 5 * M)]  # 1801 s after 1810: fires
    tr = lb.triggers(lb.per_second(rows), 3 * M)
    assert [t.ts for t in tr] == [10, 1810, 3611]


def test_threshold_must_be_positive():
    with pytest.raises(ValueError):
        lb.triggers([], 0)


def test_triggers_before_t_do_not_depend_on_data_after_t():
    base = [(t, (t % 7 + 1) * 0.4 * M) for t in range(0, 20000, 13)]
    cut = 9000
    a = lb.triggers(lb.per_second(base), 3 * M)
    changed = [(t, v) for t, v in base if t <= cut] + [(t, 9 * M) for t in range(cut + 1, 30000, 5)]
    b = lb.triggers(lb.per_second(changed), 3 * M)
    assert [x for x in a if x.ts <= cut] == [x for x in b if x.ts <= cut]
    assert a  # the case has triggers before the cut


def test_clean_hours_follow_ws_ipv4_rule_and_split():
    H = 3600
    j = {0: (3600.0, 0), H: (3200.0, 1), 2 * H: (3600.0, 0), 3 * H: (3599.0, 0), 5 * H: (3600.0, 0)}
    # hour 1 restart (<3300) -> 1 and 2 unclean; 4 missing row -> 4 and 5 unclean; 0 needs hour -1 -> missing -> unclean
    clean = lb.clean_hour_set(j, 0, 6 * H, now=1e9)
    assert clean == {3 * H}
    kept, dropped = lb.split_clean([lb.Trigger(3 * H + 5, 1.0), lb.Trigger(2 * H + 5, 1.0)], clean)
    assert [t.ts for t in kept] == [3 * H + 5] and [t.ts for t in dropped] == [2 * H + 5]


def test_pause_runs_from_a_dropped_trigger():
    H = 3600
    # hour 1 unclean (restart), hours 2..3 clean; a crossing at 2H - 100 (unclean hour 1) and another at 2H + 500
    # (clean hour 2, 600 s later): the second is inside the pause of the dropped one and is skipped, not promoted
    j = {0: (3600.0, 0), H: (3000.0, 1), 2 * H: (3600.0, 0), 3 * H: (3600.0, 0)}
    clean = lb.clean_hour_set(j, 0, 4 * H, now=1e9)
    assert clean == {3 * H}  # hour 2 is unclean too (previous hour restarted)
    rows = [(2 * H - 100, 5 * M), (2 * H + 500, 5 * M), (3 * H + 200, 5 * M)]
    tr = lb.triggers(lb.per_second(rows), 3 * M)
    assert [t.ts for t in tr] == [2 * H - 100, 3 * H + 200]
    kept, dropped = lb.split_clean(tr, clean)
    assert [t.ts for t in kept] == [3 * H + 200] and [t.ts for t in dropped] == [2 * H - 100]


def test_clean_hours_need_completed_hour():
    j = {0: (3600.0, 0), 3600: (3600.0, 0)}
    assert lb.clean_hour_set(j, 3600, 7200, now=7200 + 900) == {3600}
    assert lb.clean_hour_set(j, 3600, 7200, now=7200 + 899) == set()


def test_nonempty_minute_median_and_rates():
    assert lb.nonempty_minute_median([]) is None
    s = [(0, 1.0), (30, 2.0), (60, 10.0), (200, 4.0)]  # minutes: 0 -> 3, 60 -> 10, 180 -> 4
    assert lb.nonempty_minute_median(s) == 4.0
    assert lb.per_week(10, 0) is None
    assert lb.per_week(10, 336) == pytest.approx(5.0)
    assert lb.project(30, 840, 8) == pytest.approx(48.0)  # 30 per 5 weeks -> 48 per 8


def test_control_minutes_same_minute_of_day_other_day_away_from_triggers():
    D = 86400
    ev = [D + 600]  # day 1, 00:10
    cands = [m for d in range(5) for m in (d * D + 600, d * D + 660)]
    excl = [3 * D + 600 + 3000]  # within 1 h of day-3 00:10
    got = lb.control_minutes(ev, cands, excl + ev, per_event=10, seed=1)
    assert sorted(got) == [0 * D + 600, 2 * D + 600, 4 * D + 600]
    assert lb.control_minutes(ev, cands, excl + ev, per_event=2, seed=7) == lb.control_minutes(ev, cands, excl + ev, per_event=2, seed=7)
    assert len(lb.control_minutes(ev, cands, excl + ev, per_event=2, seed=7)) == 2


def test_away_from_excludes_both_sides():
    assert lb.away_from([3599, 3600, 10800, 10801], [7200]) == [3599, 10801]
    assert lb.away_from([1, 2], []) == [1, 2]


def test_moves_and_mde():
    mids = {0: 100.0, 900: 101.0, 60: 100.0}
    assert lb.moves(mids, [0, 60]) == [pytest.approx(0.01)]
    assert lb.mde(0.005, 0) is None
    assert lb.mde(0.005, 100) == pytest.approx(2.8 * 0.005 / 10)
    assert lb.mde(0.005, 100, paired_control=True) == pytest.approx(2.8 * 0.005 * math.sqrt(2) / 10)
