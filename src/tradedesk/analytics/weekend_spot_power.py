"""Power of the weekend idio-reversal card with Binance spot history before the perp panel (counts only, 2026-12-09).

Pure functions (no I/O). Time is a UTC day index (``ms // DAY_MS``). The universe rule mirrors
``funding_crowding.week_candidate`` of the perp panel without the funding condition (spot has no funding): a pair is a
member at Saturday ``sat`` when it has a bar on ``sat`` (the weekend entry), the continuous run of its last bar
before ``sat`` (days < ``sat`` only) started >= ``min_age`` days earlier, and the median daily USD turnover of the 30 days before ``sat`` (>= 20
bars) is >= ``min_qv``. A base asset counts once (its most liquid quote). BTC-quoted turnover is converted to USD
with the BTCUSDT close of the same day; USDT and BUSD count 1:1.

The projected power uses a variance model of the weekly rank IC: ``var_w = a + 1 / (N_w - 1)`` (the null variance of
a rank correlation over N_w coins plus a common part ``a``), with ``a`` calibrated on the perp panel's step-0 SD.
Idea card: docs/ideas/IDEA-20261029-weekend-idio-reversal-alt-perps.md.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence

from .funding_crowding import Bars
from .xs_anchor_spot import EXCLUDED_BASES, LEVERAGED_SUFFIXES, current_run_start

QUOTES = ("USDT", "BUSD", "BTC")
MIN_AGE = 30
MIN_MEDIAN_QV = 5e6
Z_HOLM3_80 = 3.2357  # z(1 - 0.05 / 6) + z(0.8): two-sided Holm over 3 tests at 80 % power


def pair_base(symbol: str, known_bases: frozenset[str] | set[str] = frozenset(), quotes: Sequence[str] = QUOTES) -> tuple[str, str] | None:
    """(base, quote) of an eligible spot pair; None for other quotes, BTC itself, excluded bases, leveraged tokens.

    The longest matching quote wins (so ``XBUSD`` is not read as ``XBUS`` + ``D``). Leveraged tokens follow
    ``xs_anchor_spot.spot_base``: ``BULL`` / ``BEAR`` or ``<X>UP`` / ``<X>DOWN`` / ``<X>BULL`` / ``<X>BEAR`` with ``X``
    in ``known_bases``."""
    for q in sorted(quotes, key=len, reverse=True):
        if symbol.endswith(q) and len(symbol) > len(q):
            base = symbol[: -len(q)]
            break
    else:
        return None
    if base == "BTC" or base in EXCLUDED_BASES or base in {"BULL", "BEAR"}:
        return None
    for s in LEVERAGED_SUFFIXES:
        if base.endswith(s) and base[: -len(s)] in known_bases:
            return None
    return base, q


def usd_turnover(bars: Bars, conv: Mapping[int, float] | None) -> dict[int, float]:
    """Daily quote turnover in USD: ``qv`` times the conversion close of the same day (``conv=None``: 1:1).

    Days without a conversion close are dropped (not guessed)."""
    if conv is None:
        return dict(bars.qv)
    return {d: v * conv[d] for d, v in bars.qv.items() if d in conv}


def member_turnover(
    bars: Bars, starts: Mapping[int, int], usd_qv: Mapping[int, float], sat: int, *, min_age: int = MIN_AGE, min_qv: float = MIN_MEDIAN_QV
) -> float | None:
    """Median USD turnover of days ``[sat - 30, sat)`` when the pair is a member at ``sat``, else None.

    The run start comes from the last bar before ``sat`` (``current_run_start``: days < ``sat`` only), so Saturday's
    close, which is part of the weekend signal, never decides membership; ``sat`` itself is used only for the
    existence of the entry bar."""
    if sat not in bars.close:
        return None
    rs = current_run_start(starts, bars, sat)
    if rs is None or sat - rs < min_age:
        return None
    vals = [usd_qv[d] for d in range(sat - 30, sat) if d in usd_qv and d >= rs]
    if len(vals) < 20:
        return None
    m = statistics.median(vals)
    return m if m >= min_qv else None


def week_size(members: Mapping[str, Sequence[float | None]]) -> int:
    """Number of base assets with at least one member pair (``members``: base -> turnover of each of its pairs)."""
    return sum(1 for v in members.values() if any(x is not None for x in v))


def calibrate_common(sd: float, n_median: float) -> float:
    """Common part ``a`` of the weekly IC variance from an observed SD at a typical universe size (``n_median >= 3``)."""
    if n_median < 3:
        raise ValueError(f"universe size {n_median} < 3: a rank IC needs at least 3 coins")
    return max(sd * sd - 1.0 / (n_median - 1.0), 0.0)


def ic_var(n: int, a: float) -> float:
    """Model variance of one week's rank IC over ``n`` coins (``n >= 3``)."""
    if n < 3:
        raise ValueError(f"universe size {n} < 3: a rank IC needs at least 3 coins")
    return a + 1.0 / (n - 1.0)


def projected_mde(sizes: Sequence[int], a: float, *, nw_ratio: float = 1.0, z: float = Z_HOLM3_80) -> float:
    """MDE of the equal-weight mean weekly IC over weeks with the given universe sizes.

    SE = nw_ratio * sqrt(sum var_w) / n (``nw_ratio`` = observed SE_NW / (SD / sqrt n) of the perp panel)."""
    if not sizes:
        return math.inf
    se = nw_ratio * math.sqrt(sum(ic_var(n, a) for n in sizes)) / len(sizes)
    return z * se


def extra_weeks_needed(base: Sequence[int], extra_n: int, a: float, gate: float, *, nw_ratio: float = 1.0, cap: int = 2000) -> int | None:
    """Smallest number of added weeks of size ``extra_n`` that brings ``projected_mde`` to ``<= gate``; None past ``cap``."""
    sizes = list(base)
    for k in range(cap + 1):
        if projected_mde(sizes, a, nw_ratio=nw_ratio) <= gate:
            return k
        sizes.append(extra_n)
    return None
