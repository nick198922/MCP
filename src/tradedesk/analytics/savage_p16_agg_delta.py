"""Aggregated spot book delta at Savage events, item 16 of IDEA-20261219-savage-system (descriptive slice, 31.12).

Pure functions, no I/O: the runner (``scripts/verify_savage_p16_agg_delta.py``) passes the CoinGlass minute polls,
1m bars and event anchors in. Time is integer epoch minutes (``epoch_ms // 60_000``); bar ``a`` opens at ``a``.

* Book series: ``imbalance`` = (bids - asks) / (bids + asks) of CoinGlass's aggregated spot depth (+-0.5 / 1 %, all
  venues), a decimal in [-1, 1]. ``asof`` takes the newest poll at or before the anchor minute and no older than
  ``MAX_AGE_MIN``; ``trailing_pct`` ranks that value among the polls of the previous 24 h (both read polls <= anchor only).
* Anchor bar ``a`` of an event: C1 -> ``a = m - 1`` (the breaking bar, ``savage_entry_factors.c1_situation``); detector
  dump -> the first breaking bar; session extreme -> the bar of the session high / low (defined ex post).
* Side: +1 for a break / extreme below (long reading), -1 above. ``x = side * (pct - 0.5)`` (> 0: book leans the
  side's way), ``y_h = side * (close(a + h) / close(a) - 1)`` (gross price move, decimal; no costs: this is a
  description, not a trade).
* Primary statistic: Spearman rho(x, y_240) over C1 events, day-block bootstrap CI (``day_block_rho_ci``), verdict only
  with ``MIN_EVENTS`` events (``verdict``).
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import date

import numpy as np

from tradedesk.analytics import savage_entry_factors as sef
from tradedesk.analytics import savage_setup_filter as ssf

MAX_AGE_MIN = 5  # a poll older than this at the anchor -> no book value
PCT_WINDOW_MIN = 1440  # trailing window of the percentile
PCT_MIN_POLLS = 600  # fewer polls in the window -> no percentile
CHANGE_LAG_MIN = 60
HORIZONS = (60, 120, 240)
PRIMARY_H = 240
MIN_EVENTS = 60  # the card: verdict only with >= 60 events
RHO_KILL = 0.10  # x: CI upper bound below this -> no useful association
N_BOOT = 5000
SEED = 20261231
SESSION_OPEN_ET = (9, 30)


class Polls:
    """Sorted (minute, value) series of one book quantity; queries never read a poll after the asked minute."""

    def __init__(self, points: Mapping[int, float]):
        items = sorted((int(k), float(v)) for k, v in points.items() if v is not None and math.isfinite(float(v)))
        self.t = [k for k, _ in items]
        self.v = [v for _, v in items]

    def asof(self, minute: int, max_age: int = MAX_AGE_MIN) -> float | None:
        i = bisect.bisect_right(self.t, minute) - 1
        if i < 0 or minute - self.t[i] > max_age:
            return None
        return self.v[i]

    def trailing_pct(self, minute: int, window: int = PCT_WINDOW_MIN, min_polls: int = PCT_MIN_POLLS) -> float | None:
        """Mid-rank percentile (ties count half) of the value as of ``minute`` among polls in (minute - window, minute]."""
        cur = self.asof(minute)
        if cur is None:
            return None
        hi = bisect.bisect_right(self.t, minute)
        lo = bisect.bisect_right(self.t, minute - window)
        w = self.v[lo:hi]
        if len(w) < min_polls:
            return None
        below = sum(1 for x in w if x < cur)
        ties = sum(1 for x in w if x == cur)
        return (below + 0.5 * ties) / len(w)

    def change(self, minute: int, lag: int = CHANGE_LAG_MIN) -> float | None:
        a, b = self.asof(minute), self.asof(minute - lag)
        return None if a is None or b is None else a - b


def imbalance(bid: float | None, ask: float | None) -> float | None:
    if bid is None or ask is None or not (math.isfinite(bid) and math.isfinite(ask)) or bid < 0 or ask < 0:
        return None
    s = bid + ask
    return None if s <= 0 else (bid - ask) / s


def imbalance_points(points: Mapping[int, tuple[float, float]]) -> dict[int, float]:
    """{poll minute (unix s) -> imbalance} keyed by epoch minute (from ``agg_spot_depth.coinglass_points``)."""
    out = {}
    for sec, (b, a) in points.items():
        x = imbalance(b, a)
        if x is not None:
            out[int(sec) // 60] = x
    return out


def signed_return(close: Mapping[int, float], a: int, h: int, side: int) -> float | None:
    c0, c1 = close.get(a), close.get(a + h)
    if c0 is None or c1 is None or c0 <= 0:
        return None
    return side * (c1 / c0 - 1.0)


def c1_anchors(bars: ssf.Ohlc, days: Iterable[date], holidays: Iterable[date]) -> list[tuple[int, int, date]]:
    """(anchor minute a = m - 1, side, ET day) of the deduplicated C1 events (item 5 rules: ET 06:30-12:30, 30-min
    same-side dedup) of ``days``."""
    hol = frozenset(holidays)
    out = []
    for d in days:
        for e in ssf.dedup_events(ssf.day_signals(bars, d, hol)):
            out.append((e.minute - 1, e.side, e.day))
    return out


def session_extremes(bars: ssf.Ohlc, day: date, holidays: Iterable[date], short_days: Iterable[date]) -> list[tuple[int, int, date]]:
    """[(minute of the session low, +1, day), (minute of the session high, -1, day)] over the NYSE regular session
    09:30 .. 15:59 ET (12:59 on early closes), first occurrence; [] off days or with a missing bar. Ex post by
    construction (the whole session is read)."""
    if day.weekday() >= 5 or day in frozenset(holidays):
        return []
    a = ssf.et_minute(day, *SESSION_OPEN_ET)
    b = ssf.session_end_minute(day, short_days)
    hs = [bars.high.get(m) for m in range(a, b + 1)]
    ls = [bars.low.get(m) for m in range(a, b + 1)]
    if any(v is None for v in hs) or any(v is None for v in ls):
        return []
    i_lo = int(np.argmin(ls))
    i_hi = int(np.argmax(hs))
    return [(a + i_lo, 1, day), (a + i_hi, -1, day)]


def event_row(kind: str, a: int, side: int, day: date, book: Mapping[str, Polls], close: Mapping[int, float]) -> dict:
    """Features at anchor ``a`` (polls <= a) and side-signed gross moves after it, for one event."""
    row: dict = {"kind": kind, "a": a, "side": side, "day": day.isoformat()}
    for name, p in book.items():
        imb, pct, chg = p.asof(a), p.trailing_pct(a), p.change(a)
        row[f"imb{name}"] = imb
        row[f"pct{name}"] = pct
        row[f"x{name}"] = None if pct is None else side * (pct - 0.5)
        row[f"dimb{name}"] = None if chg is None else side * chg
    for h in HORIZONS:
        row[f"y{h}"] = signed_return(close, a, h, side)
    return row


def ranks(xs: Sequence[float]) -> np.ndarray:
    x = np.asarray(xs, dtype=float)
    order = np.argsort(x, kind="mergesort")
    r = np.empty(len(x))
    i = 0
    while i < len(x):
        j = i
        while j + 1 < len(x) and x[order[j + 1]] == x[order[i]]:
            j += 1
        r[order[i : j + 1]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return r


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    rx, ry = ranks(xs), ranks(ys)
    sx, sy = rx.std(), ry.std()
    if sx == 0 or sy == 0:
        return None
    return float(((rx - rx.mean()) * (ry - ry.mean())).mean() / (sx * sy))


def pairs(rows: Iterable[Mapping], xk: str, yk: str) -> list[tuple[str, float, float]]:
    return [(r["day"], r[xk], r[yk]) for r in rows if r.get(xk) is not None and r.get(yk) is not None]


def day_block_rho_ci(data: Sequence[tuple[str, float, float]], n_boot: int = N_BOOT, seed: int = SEED, alpha: float = 0.05) -> dict:
    """Spearman rho of (x, y) and a percentile CI from resampling whole days with replacement."""
    rho = spearman([d[1] for d in data], [d[2] for d in data])
    days = sorted({d[0] for d in data})
    by_day: dict[str, list[tuple[float, float]]] = {}
    for dd, x, y in data:
        by_day.setdefault(dd, []).append((x, y))
    out = {"n": len(data), "days": len(days), "rho": rho, "lo": None, "hi": None}
    if rho is None or len(days) < 2:
        return out
    rng = np.random.default_rng(seed)
    boots = []
    for _ in range(n_boot):
        pick = rng.integers(0, len(days), len(days))
        xs, ys = [], []
        for k in pick:
            for x, y in by_day[days[k]]:
                xs.append(x)
                ys.append(y)
        r = spearman(xs, ys)
        if r is not None:
            boots.append(r)
    if len(boots) >= n_boot // 2:
        out["lo"], out["hi"] = (float(q) for q in np.quantile(boots, [alpha / 2, 1 - alpha / 2]))
    return out


def tercile_table(data: Sequence[tuple[str, float, float]]) -> list[dict]:
    """Mean and median y by tercile of x (cut points from the pooled x; description only)."""
    if len(data) < 3:
        return []
    xs = np.array([d[1] for d in data])
    q1, q2 = np.quantile(xs, [1 / 3, 2 / 3])
    out = []
    for name, f in (("T1 (книга проти)", lambda x: x <= q1), ("T2", lambda x: q1 < x <= q2), ("T3 (книга за)", lambda x: x > q2)):
        ys = [d[2] for d in data if f(d[1])]
        out.append(
            {
                "tercile": name,
                "n": len(ys),
                "mean": float(np.mean(ys)) if ys else None,
                "median": float(np.median(ys)) if ys else None,
                "up_share": float(np.mean([y > 0 for y in ys])) if ys else None,
            }
        )
    return out


def verdict(ci: Mapping, min_events: int = MIN_EVENTS, kill: float = RHO_KILL) -> str:
    """'◯' below ``min_events`` or without a CI; '✓' CI lower > 0; '✗' CI upper < ``kill``; else '◯'."""
    if ci.get("n", 0) < min_events or ci.get("lo") is None:
        return "◯"
    if ci["lo"] > 0:
        return "✓"
    if ci["hi"] < kill:
        return "✗"
    return "◯"


def in_c1_window(a: int, holidays: Iterable[date]) -> bool:
    """True if the entry minute a + 1 lies in the C1 window (helper for tests and the runner's counts)."""
    return sef.in_session_window(a + 1, frozenset(holidays))
