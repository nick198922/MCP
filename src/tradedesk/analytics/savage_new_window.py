"""New-window test of item 11's hypotheses, item 12 of IDEA-20261219-savage-system ("Попередня реєстрація п. 12").

Pure functions, no I/O. Minutes are epoch minutes (UTC), prices USD, returns decimals, R on the trade's risk. The
runner (``scripts/verify_savage_new_window.py``) passes 1m bars (``savage_setup_filter.Ohlc``) and release times in.

* ``pos24``: location of close(t0-1) in the range of the 1m bars [t0-1440, t0-61]; the bars [t0-60, t0-1] are left out
  (the C1 block is [m-61, m-2], so its first bar m-61 is still inside the range: off by one against "the block hour",
  as in the scout's registered text); None if any bar of the range or t0-1 is missing, or the range is 0.
* ``in_zone``: a long in the discount (pos24 <= 0.50), a short in the premium (pos24 >= 0.50).
* ``day_sign``: sign of close(t0-1) / close(t0-1441) - 1, the stratum "direction of the day before t0".
* ``news_flag``: a high-impact USD release within [t0 - 60, t0 + 120] minutes (release times are known in advance, so
  the forward half of the window is no lookahead).
* ``mde_diff``: minimum detectable difference of two arm means (two-sided level, power, design effect).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from statistics import NormalDist

import numpy as np

RANGE_START_MIN = 1440  # the range starts at t0 - 1440
RANGE_END_MIN = 61  # and ends at t0 - 61 inclusive
ZONE_SPLIT = 0.50
NEWS_BEFORE_MIN = 60
NEWS_AFTER_MIN = 120


def pos24(high: Mapping[int, float], low: Mapping[int, float], close: Mapping[int, float], t0: int) -> float | None:
    """(close(t0-1) - L24) / (H24 - L24) over bars [t0-1440, t0-61]; reads bars <= t0-1 only."""
    c = close.get(t0 - 1)
    if c is None:
        return None
    hi, lo = -math.inf, math.inf
    for m in range(t0 - RANGE_START_MIN, t0 - RANGE_END_MIN + 1):
        h, x = high.get(m), low.get(m)
        if h is None or x is None:
            return None
        hi, lo = max(hi, h), min(lo, x)
    if not hi > lo:
        return None
    return (c - lo) / (hi - lo)


def in_zone(side: int, p: float) -> bool:
    """Hypothesis 2 of item 11: longs in the discount, shorts in the premium (0.50 belongs to both zones)."""
    if side == 1:
        return p <= ZONE_SPLIT
    if side == -1:
        return p >= ZONE_SPLIT
    raise ValueError(f"side must be +1 or -1, got {side!r}")


def day_sign(close: Mapping[int, float], t0: int) -> int | None:
    """+1 / -1 / 0: the sign of the 24 h return to t0-1 (close(t0-1) against close(t0-1441)); None if a bar is missing."""
    a, b = close.get(t0 - 1441), close.get(t0 - 1)
    if a is None or b is None:
        return None
    return (b > a) - (b < a)


def news_flag(t0: int, releases: Iterable[int]) -> bool:
    """True when a release minute lies in [t0 - 60, t0 + 120]."""
    return any(t0 - NEWS_BEFORE_MIN <= r <= t0 + NEWS_AFTER_MIN for r in releases)


def mde_diff(sd: float, design: float, n1: int, n2: int, level: float = 0.95, power: float = 0.80) -> float:
    """(z_{1-a/2} + z_power) * sd * sqrt(design) * sqrt(1/n1 + 1/n2); inf when an arm is empty."""
    if n1 <= 0 or n2 <= 0:
        return math.inf
    z = NormalDist().inv_cdf(1 - (1 - level) / 2) + NormalDist().inv_cdf(power)
    return z * sd * math.sqrt(design) * math.sqrt(1 / n1 + 1 / n2)


def day_block_p(arms: Sequence[tuple[np.ndarray, np.ndarray]], *, seed: int, n_boot: int = 10_000) -> float:
    """Two-sided percentile-bootstrap p of "statistic = 0" with the draws of ``savage_setup_filter.day_block_ci`` (same
    seed -> same day draws): 2 * min(share <= 0, share >= 0) over draws with trades in every arm, capped at 1."""
    n_days = len(arms[0][0])
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n_days, size=(n_boot, n_days))
    rs = [r[idx].sum(1) for r, _ in arms]
    ns = [k[idx].sum(1) for _, k in arms]
    ok = np.all(np.vstack([n > 0 for n in ns]), axis=0)
    ratio = [r[ok] / n[ok] for r, n in zip(rs, ns, strict=True)]
    vals = ratio[0] if len(ratio) == 1 else ratio[0] - ratio[1]
    if not vals.size:
        return math.nan
    return float(min(1.0, 2 * min(np.mean(vals <= 0), np.mean(vals >= 0))))


def holm(pvals: Mapping[str, float | None], alpha: float = 0.05, m: int | None = None) -> dict[str, bool]:
    """Holm step-down over a family of ``m`` hypotheses (default: the given ones; hypotheses not yet tested count in m
    and are treated as untested, so the first step uses alpha / m). A p of None or NaN is never rejected and sorts last
    (it stops the step-down). ``m`` smaller than the number of given p values raises."""
    m = len(pvals) if m is None else m
    if m < len(pvals):
        raise ValueError(f"m = {m} is smaller than the {len(pvals)} given p values")

    def key(x: tuple[str, float | None]) -> float:
        p = x[1]
        return math.inf if p is None or math.isnan(p) else p

    out, alive = {}, True
    for k, (name, p) in enumerate(sorted(pvals.items(), key=key)):
        alive = alive and key((name, p)) <= alpha / (m - k)
        out[name] = alive
    return out


def mostly_day_direction(overall: float, strata: Sequence[float | None]) -> bool:
    """Registered rule (critic B, 28.12, finding 7): a positive overall difference is "mostly the direction of the day"
    when its point estimate is below half of the overall one in every stratum of ``day_sign`` (+1 and -1)."""
    if not overall > 0:
        return False
    pts = [s for s in strata if s is not None and not math.isnan(s)]
    return bool(pts) and len(pts) == len(strata) and all(s < overall / 2 for s in pts)


def mde_mean(sd: float, design: float, n: int, level: float = 0.95, power: float = 0.80) -> float:
    """The same for one arm's mean (against 0)."""
    if n <= 0:
        return math.inf
    z = NormalDist().inv_cdf(1 - (1 - level) / 2) + NormalDist().inv_cdf(power)
    return z * sd * math.sqrt(design) / math.sqrt(n)
