"""Binance spot USDT panel for the anchoring factor (power check of the xs-anchor card with spot history, 2026-12-07).

Pure functions (no I/O). Time is a UTC day index (``ms // DAY_MS``); the rank day ``t`` is a Monday and every
feature and universe filter uses bars of days ``< t`` only (the entry needs the open of day ``t``). Returns are
decimals (0.01 = 1 %), turnover is quote volume in USDT per day.

Row layout is the one of ``scripts/verify_xs_factor_ic_panel.py`` (``PANEL_COLS``) followed by
``xs_anchor.FEATURES``, so the statistics of ``scripts/verify_xs_anchor_nearness.py`` run on it unchanged. Spot has
no funding: ``fund`` is None and ``fund_long`` is 0.

Differences from the perp panel (fixed before the count of weeks): NEAR365 and ATH look only at the current
continuous run of bars (a gap of more than 7 days starts a new run: relisted tickers such as LUNAUSDT 2022 must not
see the old token's high), and so does a close-to-close jump by more than 5x (redenomination; added 2026-12-07 after
the critic's review, before any return was aggregated); AGE counts from the start of that run.
Idea card: docs/ideas/IDEA-20261025-xs-anchor-nearness-high-short.md.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from .funding_crowding import Bars, leg_week, median_turnover
from .xs_anchor import FEATURES, NEAR_WINDOWS
from .xs_factors import beta_ivol, close_near, signals_at, window_return

QUOTE = "USDT"
# Bases that are not crypto price risk (stablecoins, fiat, gold) or duplicate another asset 1:1 (wrapped / staked).
EXCLUDED_BASES = frozenset(
    {
        "USDC", "BUSD", "TUSD", "PAX", "USDP", "USDS", "USDSB", "DAI", "FDUSD", "USDE", "PYUSD", "AEUR", "EURI",
        "XUSD", "USD1", "RLUSD", "BFUSD", "SUSD", "UST", "EUR", "GBP", "AUD", "TRY", "BRL", "RUB", "UAH",
        "NGN", "BIDR", "IDRT", "BKRW", "ZAR", "ARS", "MXN", "PLN", "RON", "JPY", "COP", "CZK",
        "WBTC", "WBETH", "BETH", "BNSOL", "PAXG", "XAUT", "BTCST",
    }
)  # fmt: skip
LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR")
MAX_GAP = 7  # days without a bar that start a new run
JUMP_RATIO = 5.0  # close-to-close factor that starts a new run (redenomination)
MIN_AGE = 30
MIN_MEDIAN_QV = 5e6
PANEL_COLS = ("sym", "R7", "M28", "MAX30", "IVOL30", "beta", "fund", "mqv", "r", "r_lag1", "fund_long", "trunc")


def spot_base(symbol: str, known_bases: frozenset[str] | set[str] = frozenset()) -> str | None:
    """Base asset of an eligible spot pair ``<BASE>USDT``; None for other quotes, excluded bases and leveraged tokens.

    A leveraged token is ``BULL`` / ``BEAR`` or ``<X>UP`` / ``<X>DOWN`` / ``<X>BULL`` / ``<X>BEAR`` where ``X`` is
    another base in ``known_bases`` (so ``JUP`` or ``SYRUP`` stay)."""
    if not symbol.endswith(QUOTE) or len(symbol) <= len(QUOTE):
        return None
    base = symbol[: -len(QUOTE)]
    if base in EXCLUDED_BASES or base in {"BULL", "BEAR"}:
        return None
    for s in LEVERAGED_SUFFIXES:
        if base.endswith(s) and base[: -len(s)] in known_bases:
            return None
    return base


def run_starts(bars: Bars, *, max_gap: int = MAX_GAP, jump_ratio: float | None = JUMP_RATIO) -> dict[int, int]:
    """First day of the continuous run for every bar day (one pass in time order; depends on bars up to that day only).

    A run breaks after a gap of more than ``max_gap`` days and on a close-to-close jump by a factor > ``jump_ratio``
    (the ``scale_jumps`` rule: redenominations such as COCOS 2021 x1295 or QUICK 2023 x0.001); the new run starts on
    the jump day. A genuine one-day move of that size also breaks the run (the old high then is not seen), which only
    removes rows (NEAR365 needs 300 days of the new run). ``jump_ratio=None`` disables the jump rule."""
    out: dict[int, int] = {}
    prev: int | None = None
    prev_c = 0.0
    start = 0
    for d in sorted(bars.close):
        c = bars.close[d]
        if prev is None or d - prev > max_gap + 1 or _is_jump(prev_c, c, jump_ratio):
            start = d
        out[d] = start
        prev, prev_c = d, c
    return out


def _is_jump(prev: float, cur: float, ratio: float | None) -> bool:
    return ratio is not None and prev > 0 and (cur / prev > ratio or cur / prev < 1.0 / ratio)


def current_run_start(starts: Mapping[int, int], bars: Bars, t: int, *, tol: int = 3) -> int | None:
    """Run start of the last bar in ``[t - tol, t - 1]``; None when there is no recent bar (days < t only)."""
    for d in range(t - 1, t - tol - 1, -1):
        if d in bars.close:
            return starts[d]
    return None


def near_high_run(bars: Bars, t: int, run_start: int, *, window: int = 365, min_days: int = 300, tol: int = 3) -> float | None:
    """``xs_anchor.near_high`` restricted to days ``>= run_start`` (the current token on this ticker)."""
    last = close_near(bars, t - 1, tol=tol)
    vals = [bars.close[d] for d in range(max(t - window, run_start), t) if d in bars.close]
    if last is None or len(vals) < min_days:
        return None
    hi = max(vals)
    return last / hi if hi > 0 else None


def spot_features(bars: Bars, btc: Bars, t: int, run_start: int) -> dict[str, float | None]:
    """``xs_anchor.features_at`` with NEAR* / ATH / AGE limited to the current run."""
    out: dict[str, float | None] = {k: near_high_run(bars, t, run_start, window=w, min_days=m) for k, (w, m) in NEAR_WINDOWS.items()}
    hist = [c for d, c in bars.close.items() if run_start <= d < t]
    last = close_near(bars, t - 1, tol=3)
    out["ATH"] = last / max(hist) if last is not None and len(hist) >= 300 and max(hist) > 0 else None
    out["M90"] = window_return(bars, t, 91, 8)
    out["AGE"] = math.log(t - run_start) if t > run_start else None
    bi = beta_ivol(bars, btc, t, window=90, min_days=60)
    out["BETA90"] = bi[0] if bi is not None else None
    return out


def week_rows(
    data: Mapping[str, Bars],
    starts: Mapping[str, Mapping[int, int]],
    btc: Bars,
    day: int,
    *,
    min_age: int = MIN_AGE,
    min_median_qv: float = MIN_MEDIAN_QV,
    known_bases: frozenset[str] | set[str] = frozenset(),
) -> tuple[list[list[Any]], Counter[str]]:
    """Panel rows ``PANEL_COLS + FEATURES`` of rank day ``day`` and the reasons symbols were dropped.

    Membership: an entry open on ``day``, a recent close, run age >= ``min_age`` days, median daily quote volume of the
    30 days before ``day`` >= ``min_median_qv``, all ``signals_at`` defined. One row per base (eligible pairs only,
    ``known_bases`` identifies leveraged tokens, see ``spot_base``)."""
    rows: list[list[Any]] = []
    why: Counter[str] = Counter()
    for sym, bars in data.items():
        if spot_base(sym, known_bases) is None:
            why["excluded"] += 1
            continue
        if day not in bars.open:
            why["no_entry_bar"] += 1
            continue
        rs = current_run_start(starts[sym], bars, day)
        if rs is None:
            why["no_recent_close"] += 1
            continue
        if day - rs < min_age:
            why["young"] += 1
            continue
        mq = median_turnover(bars, day)
        if mq is None or mq < min_median_qv:
            why["illiquid"] += 1
            continue
        sg = signals_at(bars, btc, day)
        if sg is None:
            why["no_signal"] += 1
            continue
        lg = leg_week(sym, bars, [], day)
        if lg is None:
            why["no_leg"] += 1
            continue
        l1 = leg_week(sym, bars, [], day + 1)
        f = spot_features(bars, btc, day, rs)
        why["ok"] += 1
        rows.append(
            [sym, sg.r7, sg.m28, sg.max30, sg.ivol30, sg.beta30, None, mq, lg.r, l1.r if l1 else None, 0.0, lg.truncated]
            + [f[k] for k in FEATURES]
        )
    return rows, why


def scale_jumps(bars: Bars, *, ratio: float = JUMP_RATIO) -> list[tuple[int, float]]:
    """Days whose close differs from the previous bar's close by a factor > ``ratio`` (redenomination suspects;
    ``run_starts`` starts a new run on each of them)."""
    out = []
    prev: float | None = None
    for d in sorted(bars.close):
        c = bars.close[d]
        if prev is not None and _is_jump(prev, c, ratio):
            out.append((d, c / prev))
        prev = c
    return out


def projected_mde(sd: float, n: int, *, z: float = 2.8, vif: float = 1.0) -> float:
    """MDE80 of a mean of ``n`` weekly values with SD ``sd`` and variance inflation ``vif`` (2.8 = 1.96 + 0.84)."""
    if n <= 0:
        raise ValueError("n must be positive")
    return z * sd * math.sqrt(vif / n)


def weeks_needed(sd: float, gate: float, *, z: float = 2.8, vif: float = 1.0) -> int:
    """Smallest n with ``projected_mde(sd, n) <= gate``."""
    return math.ceil((z * sd / gate) ** 2 * vif)


def count_weeks(sizes: Sequence[int], *, min_n: int = 50) -> int:
    """Number of weeks with at least ``min_n`` rows that have NEAR365."""
    return sum(s >= min_n for s in sizes)
