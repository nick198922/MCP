#!/usr/bin/env python3
"""S17 1d passport: missing 1h bars inside each placement's fill horizon (standing card, item 647).

    uv run python scripts/s17_passport_gaps.py --out ~/.cache/tradedesk-agents/s17-passport-gaps/run.txt

The registered runner ``verify_s17_fill_horizon.py`` censors a placement only at the end of its coin's 1h data; a hole
in the 1h candles inside the horizon cannot show a fill, so such a placement counts as unfilled and the passport's
share (256 / 317 at N = 14, OOS) and its control (284 / 320 at N = 90) may be biased down. This script measures how
often that happens. Same sample (``passport_sample``, ``data_ends`` imported from the runner) and the same 1h loader
(``verify_setup_passport.load_1h_qv``, which also drops bars with zero quote volume, as the passport did). For each
OOS placement whose horizon has passed: missing bars on the 1h grid in ``[t_in, min(t_in + N, t_fill if filled
within the horizon, end of the coin's 1h data))``. Accounting only: no R or P&L. No network: agents' cache only.
The runner, ``checkpoint.py``, ``fill_horizon_ref``, N and the registration are untouched.
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verify_s17_fill_horizon as vfh  # noqa: E402
import verify_setup_passport as vsp  # noqa: E402
from common_helpers import rss_mb  # noqa: E402

from tradedesk.analytics import fill_horizon as fh  # noqa: E402
from tradedesk.analytics.course_s14_ema import HOUR_MS  # noqa: E402

DAY_MS = fh.DAY_MS
RUN_MIN = 6  # «long hole»: at least 6 consecutive missing 1h bars
REF = {vfh.PRIMARY: (256, 317), vfh.CHECK: (284, 320)}  # the 29.12 report's passport OOS numbers
ROWS = ((vfh.PRIMARY, True), (vfh.CHECK, False))  # (N days, censor at the coin's data end) as in the runner
LINES: list[str] = []
OUT: Any = None


def emit(s: str = "") -> None:
    print(s, flush=True)
    LINES.append(s)
    if OUT is not None:
        OUT.write(s + "\n")
        OUT.flush()


def missing_in(t: np.ndarray, bar_ms: int, lo: int, hi: int) -> tuple[int, int]:
    """Missing bar opens on the ``bar_ms`` grid in ``[lo, hi)``, given the sorted unique bar opens ``t`` (grid-aligned).

    Returns (number missing, longest run of consecutive missing bars)."""
    g0 = -(-lo // bar_ms) * bar_ms
    if hi <= g0:
        return 0, 0
    g1 = -(-hi // bar_ms) * bar_ms  # first grid point >= hi
    i, j = int(np.searchsorted(t, g0, "left")), int(np.searchsorted(t, g1, "left"))
    present = t[i:j]
    miss = (g1 - g0) // bar_ms - present.size
    if miss <= 0:
        return 0, 0
    pts = np.concatenate(([g0 - bar_ms], present, [g1])).astype(np.int64)
    return int(miss), int((np.diff(pts) // bar_ms - 1).max())


@dataclass(frozen=True)
class GapRow:
    days: int
    censor: bool
    base: fh.HorizonFill  # the runner's ``passport_fill`` (holes ignored)
    holes: int  # placements in the share with >= 1 missing bar in their window
    holes_unfilled: int  # of those, counted unfilled within the horizon
    long: int  # placements with a run of >= run_min missing bars
    long_unfilled: int
    missing_bars: int  # total missing bars over the windows
    truncated: int  # windows cut by the end of the coin's 1h data (only without censoring)
    clean: fh.HorizonFill  # the share without the placements with >= 1 missing bar
    clean_long: fh.HorizonFill  # the share without the placements with a long hole
    top: tuple[tuple[int, str, int, int, bool], ...]  # (longest run, sym, t_in, missing, filled within) worst first

    @property
    def worst(self) -> tuple[int, int]:
        """Upper bound: every unfilled placement with a hole counted as filled."""
        return self.base.k + self.holes_unfilled, self.base.n


def gap_table(
    T: dict[str, np.ndarray],
    m: np.ndarray,
    times: dict[str, np.ndarray],
    ends: dict[str, int],
    days: int,
    censor: bool,
    bar_ms: int = HOUR_MS,
    run_min: int = RUN_MIN,
) -> GapRow:
    """Missing-bar accounting for the placements of mask ``m``; ``times`` = sorted 1h bar opens per coin, ``ends`` =
    end of each coin's 1h data (``data_ends``); ``censor`` as the runner (False = the uncensored control)."""
    base = vfh.passport_fill(T, m, ends if censor else None, days)
    hz, big = days * DAY_MS, 2**62
    clean_g: dict[str, list[fh.Placement]] = {}
    long_g: dict[str, list[fh.Placement]] = {}
    holes = holes_un = long = long_un = missing = truncated = 0
    top: list[tuple[int, str, int, int, bool]] = []
    for i in np.flatnonzero(m):
        s, t_in = str(T["sym"][i]), int(T["t_in"][i])
        f = int(T["t_fill"][i]) if bool(T["filled"][i]) else None
        p = fh.Placement(t_in, f)
        now = ends[s] if censor else big
        hend = t_in + hz
        if hend > now:  # censored: «young» in horizon_fill, out of the share either way
            clean_g.setdefault(s, []).append(p)
            long_g.setdefault(s, []).append(p)
            continue
        within = f is not None and f <= now and f < hend
        win = min(hend, f) if within and f is not None else hend
        if ends[s] < win:
            truncated += 1
            win = ends[s]
        miss, run = missing_in(times[s], bar_ms, t_in, win)
        missing += miss
        if miss:
            holes += 1
            holes_un += int(not within)
            top.append((run, s, t_in, miss, within))
        else:
            clean_g.setdefault(s, []).append(p)
        if run >= run_min:
            long += 1
            long_un += int(not within)
        else:
            long_g.setdefault(s, []).append(p)

    def share(g: dict[str, list[fh.Placement]]) -> fh.HorizonFill:
        return fh.combine(fh.horizon_fill(ps, hz, ends[s] if censor else big) for s, ps in g.items())

    top.sort(key=lambda x: (-x[0], -x[3], x[1], x[2]))
    return GapRow(days, censor, base, holes, holes_un, long, long_un, missing, truncated, share(clean_g), share(long_g), tuple(top[:8]))


def load_times(a: argparse.Namespace, syms: list[str]) -> dict[str, np.ndarray]:
    out: dict[str, np.ndarray] = {}
    for s in syms:
        h1, _ = vsp.load_1h_qv(a.s1_cache, a.data_dir, s)
        out[s] = np.asarray(h1.t, dtype=np.int64)
    return out


def kn(h: fh.HorizonFill) -> str:
    return f"{h.k} / {h.n} = {vfh.pct(h.share)} [{vfh.pct(h.lo)}; {vfh.pct(h.hi)}]"


def pp(x: float | None, ref: float | None) -> str:
    return "—" if x is None or ref is None else f"{(x - ref) * 100:+.2f} п. п."


def main(argv: list[str] | None = None) -> int:
    global OUT
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--passport-root", type=Path, default=vfh.CACHE / "setup_passport")
    ap.add_argument("--s1-cache", type=Path, default=vfh.CACHE / "course_s14_ema")
    ap.add_argument("--data-dir", type=Path, default=vfh.CACHE / "funding_crowding")
    ap.add_argument("--out", type=Path, default=None, help="also write the output to this file")
    a = ap.parse_args(argv)
    if a.out is not None:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        OUT = open(a.out, "w", encoding="utf-8")  # noqa: SIM115
    t0 = time.time()
    T, V = vfh.passport_sample(a)
    m = V & (T["t_in"] >= vsp.OOS_MS)
    syms = sorted({str(s) for s in T["sym"][V]})
    ends = vfh.data_ends(a, syms)
    times = load_times(a, syms)
    emit(f"s17_passport_gaps: паспорт S17 1d, OOS-розміщень {int(m.sum())}, монет у вибірці {len(syms)}")
    span = sum(int((ends[s] - int(times[s][0])) // HOUR_MS) for s in syms if times[s].size)
    have = sum(int(times[s].size) for s in syms)
    emit(f"загалом по монетах вибірки: 1h-барів {have} з {span} від першого до останнього (відсутніх {span - have})")
    oos_miss = [(s, *missing_in(times[s], HOUR_MS, max(vsp.OOS_MS, int(times[s][0])), ends[s])) for s in syms if times[s].size]
    bad = sorted((x for x in oos_miss if x[1]), key=lambda x: -x[1])
    emit(
        f"з них від початку OOS ({vfh.iso(vsp.OOS_MS)}) до кінця даних: відсутніх {sum(x[1] for x in oos_miss)} у {len(bad)} монетах; "
        "найбільше: " + (", ".join(f"{s} {k} (серія {r})" for s, k, r in bad[:5]) or "—")
    )
    emit(f"peak RSS {rss_mb():.0f} MB")
    emit("")
    emit(
        "| N, днів | цензура | паспорт k / n (як раннер) | еталон звіту 29.12 | з ≥ 1 пропущеним баром (з них незаповнені) |"
        f" з ≥ {RUN_MIN} поспіль (незаповнені) | пропущено барів | обрізано кінцем даних | без розміщень із дірками | зсув |"
        f" без дірок ≥ {RUN_MIN} | зсув | верхня межа (незаповнені з діркою = заповнені) | зсув |"
    )
    emit("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    rows = [gap_table(T, m, times, ends, d, c) for d, c in ROWS]
    for r in rows:
        rk, rn = REF[r.days]
        wk, wn = r.worst
        ws = wk / wn if wn else None
        emit(
            f"| {r.days} | {'так' if r.censor else 'ні'} | {kn(r.base)} | {rk} / {rn} | {r.holes} ({r.holes_unfilled}) |"
            f" {r.long} ({r.long_unfilled}) | {r.missing_bars} | {r.truncated} | {kn(r.clean)} | {pp(r.clean.share, r.base.share)} |"
            f" {kn(r.clean_long)} | {pp(r.clean_long.share, r.base.share)} | {wk} / {wn} = {vfh.pct(ws)} | {pp(ws, r.base.share)} |"
        )
    side = gap_table(T, V, times, ends, vfh.PRIMARY, True)
    emit("")
    emit(
        f"бічний рядок (описово, вся вибірка 2021+, N = {vfh.PRIMARY}, цензура): паспорт {kn(side.base)}; з дірками {side.holes}"
        f" (незаповнені {side.holes_unfilled}); ≥ {RUN_MIN} поспіль {side.long} ({side.long_unfilled}); пропущено барів"
        f" {side.missing_bars}; без розміщень із дірками {kn(side.clean)} ({pp(side.clean.share, side.base.share)})"
    )
    for run, s, t_in, miss, within in side.top[:5]:
        emit(f"  {run:>4} | {s} | {vfh.iso(t_in)} | {miss} | {'так' if within else 'ні'}")
    for r in rows:
        emit("")
        emit(f"N = {r.days}: найдовші дірки (до 8): найдовша серія, монета, t_in UTC, пропущено барів, заповнено в горизонті")
        for run, s, t_in, miss, within in r.top:
            emit(f"  {run:>4} | {s} | {vfh.iso(t_in)} | {miss} | {'так' if within else 'ні'}")
        if not r.top:
            emit("  — (дірок нема)")
    emit("")
    emit(f"час {time.time() - t0:.1f} с; peak RSS {rss_mb():.0f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
