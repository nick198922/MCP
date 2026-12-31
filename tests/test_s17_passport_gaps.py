"""scripts/s17_passport_gaps.py: missing 1h bars inside the S17 passport's fill horizon (standing card, item 647)."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import s17_passport_gaps as g  # noqa: E402
import verify_s17_fill_horizon as vfh  # noqa: E402

H = 3_600_000
D = 86_400_000
T0 = 1_740_787_200_000  # 2025-03-01 00:00 UTC


def grid(start: int, hours: int, drop: tuple[int, ...] = ()) -> np.ndarray:
    t = start + H * np.arange(hours, dtype=np.int64)
    return np.delete(t, list(drop)) if drop else t


def table(rows: list[tuple[str, int, int | None]]) -> dict[str, np.ndarray]:
    return {
        "sym": np.array([r[0] for r in rows]),
        "t_in": np.array([r[1] for r in rows], dtype=np.int64),
        "filled": np.array([r[2] is not None for r in rows]),
        "t_fill": np.array([-1 if r[2] is None else r[2] for r in rows], dtype=np.int64),
    }


def test_missing_in_counts_and_longest_run() -> None:
    t = grid(T0, 48, drop=(3, 10, 11, 12))
    assert g.missing_in(t, H, T0, T0 + 48 * H) == (4, 3)
    assert g.missing_in(t, H, T0, T0 + 3 * H) == (0, 0)  # window ends before the first hole
    assert g.missing_in(t, H, T0 + 13 * H, T0 + 48 * H) == (0, 0)
    assert g.missing_in(grid(T0, 10), H, T0, T0 + 12 * H) == (2, 2)  # trailing hole
    assert g.missing_in(grid(T0 + 5 * H, 5), H, T0, T0 + 10 * H) == (5, 5)  # leading hole
    assert g.missing_in(t, H, T0 + 5 * H, T0 + 5 * H) == (0, 0)
    # window edges: the bar at t_in is inside, the bar at hi is outside (half-open [t_in, hi))
    assert g.missing_in(grid(T0, 48, drop=(0,)), H, T0, T0 + 24 * H) == (1, 1)
    assert g.missing_in(grid(T0, 48, drop=(24,)), H, T0, T0 + 24 * H) == (0, 0)
    assert g.missing_in(grid(T0, 48, drop=(24,)), H, T0, T0 + 25 * H) == (1, 1)


def test_gap_inside_horizon_counted_and_dropped_from_clean_share() -> None:
    days = 14
    times = {"AUSDT": grid(T0, 40 * 24, drop=(5 * 24, 5 * 24 + 1, 5 * 24 + 2, 5 * 24 + 3, 5 * 24 + 4, 5 * 24 + 5))}
    ends = {"AUSDT": T0 + 40 * D}
    T = table([("AUSDT", T0, None), ("AUSDT", T0 + 20 * D, T0 + 21 * D)])
    m = np.ones(2, dtype=bool)
    r = g.gap_table(T, m, times, ends, days, censor=True)
    assert (r.base.k, r.base.n) == (1, 2)
    assert (r.holes, r.holes_unfilled, r.long, r.long_unfilled, r.missing_bars) == (1, 1, 1, 1, 6)
    assert (r.clean.k, r.clean.n) == (1, 1)
    assert (r.clean_long.k, r.clean_long.n) == (1, 1)
    assert r.worst == (2, 2)
    assert r.top[0][:2] == (6, "AUSDT")


def test_gap_after_fill_not_counted() -> None:
    times = {"AUSDT": grid(T0, 40 * 24, drop=(3 * 24, 3 * 24 + 1))}
    ends = {"AUSDT": T0 + 40 * D}
    T = table([("AUSDT", T0, T0 + 2 * D)])  # filled on day 2, hole on day 3
    r = g.gap_table(T, np.ones(1, dtype=bool), times, ends, 14, censor=True)
    assert (r.base.k, r.base.n) == (1, 1)
    assert (r.holes, r.missing_bars) == (0, 0)
    assert (r.clean.k, r.clean.n) == (1, 1)


def test_fill_after_horizon_window_is_the_whole_horizon() -> None:
    times = {"AUSDT": grid(T0, 40 * 24, drop=(10 * 24,))}
    ends = {"AUSDT": T0 + 40 * D}
    T = table([("AUSDT", T0, T0 + 20 * D)])  # filled after the 14-day horizon: unfilled within it
    r = g.gap_table(T, np.ones(1, dtype=bool), times, ends, 14, censor=True)
    assert (r.base.k, r.base.n, r.holes, r.holes_unfilled, r.long) == (0, 1, 1, 1, 0)


def test_window_boundaries_t_in_inclusive_t_in_plus_n_exclusive() -> None:
    ends = {"AUSDT": T0 + 40 * D}
    T = table([("AUSDT", T0, None)])
    m = np.ones(1, dtype=bool)
    at_in = {"AUSDT": grid(T0, 40 * 24, drop=(0,))}  # hole exactly at t_in: inside the window
    r = g.gap_table(T, m, at_in, ends, 14, censor=True)
    assert (r.holes, r.holes_unfilled, r.missing_bars) == (1, 1, 1)
    at_end = {"AUSDT": grid(T0, 40 * 24, drop=(14 * 24,))}  # hole exactly at t_in + N: outside the window
    r = g.gap_table(T, m, at_end, ends, 14, censor=True)
    assert (r.holes, r.missing_bars) == (0, 0)
    last = {"AUSDT": grid(T0, 40 * 24, drop=(14 * 24 - 1,))}  # last bar before t_in + N: inside
    r = g.gap_table(T, m, last, ends, 14, censor=True)
    assert (r.holes, r.missing_bars) == (1, 1)
    # filled placement: the window ends at t_fill (exclusive)
    Tf = table([("AUSDT", T0, T0 + 2 * D)])
    on_fill = {"AUSDT": grid(T0, 40 * 24, drop=(2 * 24,))}
    assert g.gap_table(Tf, m, on_fill, ends, 14, censor=True).holes == 0
    before_fill = {"AUSDT": grid(T0, 40 * 24, drop=(2 * 24 - 1,))}
    assert g.gap_table(Tf, m, before_fill, ends, 14, censor=True).holes == 1


def test_no_gaps_share_equals_passport_fill_and_censoring() -> None:
    rng = np.random.default_rng(7)
    syms = ["AUSDT", "BUSDT", "CUSDT"]
    times = {s: grid(T0, 200 * 24) for s in syms}
    ends = {"AUSDT": T0 + 200 * D, "BUSDT": T0 + 200 * D, "CUSDT": T0 + 150 * D}
    rows: list[tuple[str, int, int | None]] = []
    for _ in range(60):
        s = syms[int(rng.integers(3))]
        t_in = T0 + int(rng.integers(0, 180)) * D
        f = None if rng.random() < 0.3 else t_in + int(rng.integers(1, 40 * 24)) * H
        rows.append((s, t_in, f))
    T = table(rows)
    m = np.ones(len(rows), dtype=bool)
    m[::7] = False
    for days, censor in ((14, True), (90, True), (90, False)):
        r = g.gap_table(T, m, times, ends, days, censor)
        ref = vfh.passport_fill(T, m, ends if censor else None, days)
        assert (r.clean.k, r.clean.n, r.clean.young) == (ref.k, ref.n, ref.young)
        assert (r.clean_long.k, r.clean_long.n) == (ref.k, ref.n)
        assert r.holes == r.missing_bars == 0
        assert r.worst == (ref.k, ref.n)
    # without censoring, CUSDT windows past its data end are cut there, not counted as holes
    r = g.gap_table(T, m, times, ends, 90, censor=False)
    assert r.truncated > 0 and r.holes == 0


def test_later_data_does_not_change_earlier_windows() -> None:
    times = {"AUSDT": grid(T0, 40 * 24)}
    ends = {"AUSDT": T0 + 40 * D}
    T = table([("AUSDT", T0, None)])
    a = g.gap_table(T, np.ones(1, dtype=bool), times, ends, 14, censor=True)
    times2 = {"AUSDT": grid(T0, 40 * 24, drop=(20 * 24, 20 * 24 + 1))}  # hole after the horizon
    b = g.gap_table(T, np.ones(1, dtype=bool), times2, ends, 14, censor=True)
    assert a == b
