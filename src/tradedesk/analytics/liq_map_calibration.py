"""Calibration of the modelled liquidation map (``analytics.liq_map_model``) against real data.

Pure functions, no I/O; times are parameters. Card: docs/ideas/IDEA-20261211-free-liq-map.md, item 2 (pre-registered
there). The map is a vector of 160 cells: 80 price bins of ``BIN_FRAC`` within +-``WINDOW`` of the map price, times two
sides (longs, liquidated when the price falls into the bin; shorts, when it rises into it). Metrics:

- ``spearman``: rank correlation (average ranks for ties) of the model's long + short USD per bin with the real
  Hyperliquid map's.
- ``top_share``: share of the real next-24h liquidation volume that falls into the model's top decile of cells; ties at
  the decile edge share the remaining slots, so the decile is exactly 10 % of the cells for any map.
- ``naive_map``: the reference map without open interest: equal entries at every price of the series, same leverage
  buckets and margin, cohorts whose level the price crossed after entry removed.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np

from .liq_map_model import BIN_FRAC, LEVERAGE_BUCKETS, MAINT_MARGIN, WINDOW, _check_buckets, bin_map, liq_price
from .liquidation_rows import BINANCE_COINM_MARK, BINANCE_VENUE, binance_coinm_base, correct_binance_coinm

TOP_FRAC = 0.10
DAY_S = 86400


def n_bins(bin_frac: float = BIN_FRAC, window: float = WINDOW) -> int:
    """Bins inside the window: k = -kmax .. kmax - 1 (``bin_map`` keeps k in that range)."""
    return 2 * int(round(window / bin_frac))


def cells(m: dict[str, Any], *, bin_frac: float = BIN_FRAC, window: float = WINDOW) -> np.ndarray:
    """Cell vector (longs of bins k = -kmax..kmax-1, then shorts) of a ``bin_map`` / ``hl_liq_map.liq_map`` output
    built with the same ``bin_frac`` and ``window``; bins outside the window are ignored."""
    kmax = int(round(window / bin_frac))
    out = np.zeros(4 * kmax)
    for b in m["bins"]:
        k = int(b["k"])
        if -kmax <= k < kmax:
            out[k + kmax] += float(b["long_usd"])
            out[2 * kmax + k + kmax] += float(b["short_usd"])
    return out


def per_bin(c: np.ndarray) -> np.ndarray:
    """Long + short USD per bin of a cell vector."""
    h = c.size // 2
    return c[:h] + c[h:]


def rank_avg(x: Sequence[float] | np.ndarray) -> np.ndarray:
    """Ranks 1..n with ties given their average rank."""
    v = np.asarray(x, dtype=float)
    order = np.argsort(v, kind="mergesort")
    ranks = np.empty(v.size)
    sv = v[order]
    i = 0
    while i < v.size:
        j = i
        while j + 1 < v.size and sv[j + 1] == sv[i]:
            j += 1
        ranks[order[i : j + 1]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return ranks


def spearman(x: Sequence[float] | np.ndarray, y: Sequence[float] | np.ndarray) -> float:
    """Spearman's rho with average ranks for ties; NaN when either side is constant or shorter than 3."""
    a, b = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    if a.size != b.size:
        raise ValueError("x and y must have the same length")
    if a.size < 3:
        return math.nan
    ra, rb = rank_avg(a), rank_avg(b)
    da, db = ra - ra.mean(), rb - rb.mean()
    den = math.sqrt(float((da * da).sum()) * float((db * db).sum()))
    return float((da * db).sum()) / den if den > 0 else math.nan


def top_weights(model: Sequence[float] | np.ndarray, frac: float = TOP_FRAC) -> np.ndarray:
    """Weight of each cell in the model's top ``frac`` of cells: 1 above the edge value, 0 below, and the cells equal
    to the edge value share the remaining slots equally. The weights sum to ``frac`` x n exactly."""
    v = np.asarray(model, dtype=float)
    n = v.size
    if n == 0 or not (0 < frac <= 1):
        raise ValueError("model must be non-empty and frac in (0, 1]")
    slots = frac * n
    edge = np.sort(v)[::-1][max(0, math.ceil(slots) - 1)]
    w = (v > edge).astype(float)
    tied = v == edge
    w[tied] = (slots - w.sum()) / int(tied.sum())
    return w


def top_share(model: Sequence[float] | np.ndarray, real: Sequence[float] | np.ndarray, frac: float = TOP_FRAC) -> float:
    """Share of ``real`` (volume per cell) inside the model's top ``frac`` of cells; NaN without real volume."""
    r_ = np.asarray(real, dtype=float)
    tot = float(r_.sum())
    if tot <= 0:
        return math.nan
    return float((top_weights(model, frac) * r_).sum()) / tot


def real_cells(
    events: Iterable[tuple[float, float, str, float]],
    mark: float,
    t0: float,
    *,
    horizon_s: float = DAY_S,
    bin_frac: float = BIN_FRAC,
    window: float = WINDOW,
) -> dict[str, Any]:
    """Real liquidation volume per cell for events ``(ts, price, side, usd)`` with t0 <= ts < t0 + horizon_s.

    ``side`` is the taker side of the forced order: 'sell' = a long was liquidated (long cell of the event's price
    bin), 'buy' = a short (short cell). Bin k = floor((price / mark - 1) / bin_frac). Returns ``cells`` (160 for the
    default bins), ``outside`` (USD of in-horizon events beyond the window), ``n`` (events in the cells) and
    ``n_outside``. Events with a bad price, side or USD are skipped."""
    kmax = int(round(window / bin_frac))
    out = np.zeros(4 * kmax)
    outside, n, n_out = 0.0, 0, 0
    for ts, price, side, usd in events:
        if not (t0 <= ts < t0 + horizon_s) or side not in ("buy", "sell"):
            continue
        if not (math.isfinite(price) and price > 0 and math.isfinite(usd) and usd > 0):
            continue
        k = math.floor((price / mark - 1.0) / bin_frac + 1e-12)
        if -kmax <= k < kmax:
            j = k + kmax if side == "sell" else 2 * kmax + k + kmax
            out[j] += usd
            n += 1
        else:
            outside += usd
            n_out += 1
    return {"cells": out, "outside": outside, "n": n, "n_outside": n_out}


def naive_book(
    ts: Sequence[float],
    price: Sequence[float],
    *,
    now: float,
    buckets: Sequence[tuple[float, float]] = LEVERAGE_BUCKETS,
    mmr: float = MAINT_MARGIN,
) -> dict[str, Any]:
    """Book of the naive map: one coin opened at every usable price at or before ``now`` (both sides, split over
    ``buckets``), a cohort removed if any later price crossed its level (long: a later price <= level; short: >=), the
    same rule as ``liq_map_model.simulate``. Returns ``price`` (last), ``ts`` and ``cohorts`` for ``bin_map``."""
    _check_buckets(buckets, mmr)
    pts = sorted(
        (float(t), float(p)) for t, p in zip(ts, price, strict=True) if math.isfinite(t) and math.isfinite(p) and p > 0 and t <= now
    )
    if not pts:
        raise ValueError("no usable observation at or before now")
    p = np.array([x[1] for x in pts])
    n = p.size
    # min / max of the prices strictly after each point (inf / -inf after the last one)
    later_min = np.append(np.minimum.accumulate(p[::-1])[::-1][1:], np.inf)
    later_max = np.append(np.maximum.accumulate(p[::-1])[::-1][1:], -np.inf)
    cohorts: list[dict[str, Any]] = []
    for lev, w in buckets:
        if w <= 0:
            continue
        f_long = liq_price(1.0, lev, "long", mmr)
        f_short = liq_price(1.0, lev, "short", mmr)
        lv_long, lv_short = p * f_long, p * f_short
        for i in np.nonzero(later_min > lv_long)[0]:
            cohorts.append({"side": "long", "level": float(lv_long[i]), "coins": w})
        for i in np.nonzero(later_max < lv_short)[0]:
            cohorts.append({"side": "short", "level": float(lv_short[i]), "coins": w})
    return {"price": float(p[-1]), "ts": pts[-1][0], "points": n, "cohorts": cohorts}


def naive_map(
    ts: Sequence[float],
    price: Sequence[float],
    *,
    now: float,
    buckets: Sequence[tuple[float, float]] = LEVERAGE_BUCKETS,
    mmr: float = MAINT_MARGIN,
    bin_frac: float = BIN_FRAC,
    window: float = WINDOW,
) -> dict[str, Any]:
    """``naive_book`` then ``bin_map`` (USD scale is arbitrary: only the shape is compared)."""
    return bin_map(naive_book(ts, price, now=now, buckets=buckets, mmr=mmr), bin_frac=bin_frac, window=window)


def bucket_grid(levs: Sequence[float] = (3, 5, 10, 25, 50, 100), step: float = 0.25) -> list[tuple[tuple[float, float], ...]]:
    """Every weight vector over ``levs`` with weights in multiples of ``step`` summing to 1 (zero-weight buckets
    dropped), in a fixed order (lexicographic over the integer weights, descending): the refit grid of the card."""
    units = int(round(1 / step))
    if abs(units * step - 1) > 1e-9:
        raise ValueError("1 / step must be an integer")
    out = []
    for combo in itertools.product(range(units, -1, -1), repeat=len(levs)):
        if sum(combo) == units:
            out.append(tuple((float(lv), c / units) for lv, c in zip(levs, combo, strict=True) if c > 0))
    return out


def clean_liquidation_rows(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Liquidation rows usable for USD metrics (card registration fix of 2026-12-12, docs/knowledge/data-sources.md).

    Binance rows of the old parser (``qty_src`` NULL: last fill ``l`` only, USD understated and biased by side, not
    correctable) are left out; Binance COIN-M rows stored before the 2026-12-05 fix go through
    ``liquidation_rows.correct_binance_coinm`` (USD = contracts x face value). Returns ``rows`` (clean rows, input
    order), ``old_parser`` / ``old_parser_usd`` (left-out rows and their stored USD), ``coinm_corrected``,
    ``coinm_dropped``, ``coinm_usd_raw`` (stored USD of those old COIN-M rows, corrected or dropped) and ``coinm_usd_fixed`` (their USD after)."""
    keep: list[dict[str, Any]] = []
    old, old_usd = 0, 0.0
    for r in rows:
        if r.get("venue") == BINANCE_VENUE and r.get("qty_src") is None:
            old += 1
            old_usd += float(r.get("notional_usd") or 0.0)
            continue
        keep.append(r)
    fix = correct_binance_coinm(keep)
    fixed_usd = sum(float(r["notional_usd"]) for r in fix.rows if r.get("coinm_corrected"))
    raw_usd = sum(
        float(r.get("notional_usd") or 0.0)
        for r in keep
        if r.get("venue") == BINANCE_VENUE
        and binance_coinm_base(r.get("symbol")) is not None
        and not str(r.get("qty_src") or "").endswith(BINANCE_COINM_MARK)
    )
    return {
        "rows": fix.rows,
        "old_parser": old,
        "old_parser_usd": old_usd,
        "coinm_corrected": fix.corrected,
        "coinm_dropped": fix.dropped,
        "coinm_usd_raw": raw_usd,
        "coinm_usd_fixed": fixed_usd,
    }


def bybit_trigger_price(price: float, side: str, mmr: float = MAINT_MARGIN) -> float:
    """Bybit reports the bankruptcy price; the model's level is the liquidation trigger (``liq_map_model.liq_price``):
    long bankruptcy p (1 - 1/L) -> trigger p (1 - 1/L) / (1 - mmr), short p (1 + 1/L) -> p (1 + 1/L) / (1 + mmr). So a
    liquidated long (taker 'sell') is moved to price / (1 - mmr), a short ('buy') to price / (1 + mmr), whatever the
    leverage. Reference row of the calibration only (Bybit's real maintenance rate varies by tier)."""
    return price / (1.0 - mmr) if side == "sell" else price / (1.0 + mmr)


def max_gap_s(ts_sorted: Sequence[float], t0: float, t1: float) -> float:
    """Largest pause of a stream within [t0, t1): between consecutive events and from the edges (no event: t1 - t0)."""
    pts = [t for t in ts_sorted if t0 <= t < t1]
    edges = [t0, *pts, t1]
    return max(b - a for a, b in itertools.pairwise(edges))


def halves(dates: Sequence[str]) -> tuple[list[str], list[str]]:
    """(first ceil(n/2) distinct dates, the rest), sorted."""
    d = sorted(set(dates))
    h = math.ceil(len(d) / 2)
    return d[:h], d[h:]


def daily_mean(rows: Iterable[tuple[str, float]]) -> tuple[list[str], np.ndarray]:
    """Mean per date of (date, value) rows (NaN values skipped; a date with none is dropped), dates sorted."""
    acc: dict[str, list[float]] = {}
    for d, v in rows:
        if v is not None and math.isfinite(v):
            acc.setdefault(d, []).append(v)
    ds = sorted(acc)
    return ds, np.array([sum(acc[d]) / len(acc[d]) for d in ds])


def gate_a(rhos: Sequence[float], *, min_maps: int = 14, threshold: float = 0.30) -> dict[str, Any]:
    """Gate (a): median rho over included maps >= threshold with at least ``min_maps`` maps; fewer -> 'no_power'."""
    v = [x for x in rhos if x is not None and math.isfinite(x)]
    med = float(np.median(v)) if v else math.nan
    if len(v) < min_maps:
        status = "no_power"
    else:
        status = "pass" if med >= threshold else "fail"
    return {"n": len(v), "median": med, "status": status}


def gate_b(mean_share: float, diff_ci: dict[str, float], *, threshold: float = 0.20, max_mde: float = 0.05) -> dict[str, Any]:
    """Gate (b): mean model share >= threshold and the 95 % CI lower bound of the mean (model - naive) difference > 0.
    A share below the threshold fails outright (a point criterion); with the share met, a difference CI that does not
    clear zero is 'no_power' when MDE80 = 2.8 x se exceeds ``max_mde``, else 'fail'."""
    se = diff_ci.get("se", math.nan)
    mde = 2.8 * se if math.isfinite(se) else math.nan
    share_ok = math.isfinite(mean_share) and mean_share >= threshold
    lo = diff_ci.get("lo", math.nan)
    diff_ok = math.isfinite(lo) and lo > 0
    if share_ok and diff_ok:
        status = "pass"
    elif share_ok and (not math.isfinite(mde) or mde > max_mde):
        status = "no_power"
    else:
        status = "fail"
    return {"mean_share": mean_share, "diff_lo": lo, "mde80": mde, "share_ok": share_ok, "diff_ok": diff_ok, "status": status}
