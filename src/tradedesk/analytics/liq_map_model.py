"""Modelled liquidation map from open interest and price alone (no position data), the way paid heatmaps build theirs.

Pure functions, no I/O; the map time ``now`` is a parameter. Card: docs/ideas/IDEA-20261211-free-liq-map.md.

Model, step by step over a 5-min series (``simulate``):
- At the first observation the whole open interest is "untracked": positions with unknown entries, never mapped.
- At every later observation, first the price removes every modelled position it has crossed: a long whose liquidation
  price is at or above the price, a short whose liquidation price is at or below it (liquidated).
- Then each side (longs, shorts; every contract has one of each) is brought to the observed open interest. A gap up is
  new positions opened at the observed price, split over ``LEVERAGE_BUCKETS``; a gap down closes the side's positions
  proportionally (tracked and untracked alike). So the modelled liquidations explain part of an OI drop, and when OI
  stays flat through a liquidation the liquidated side is replaced by new positions at the price, as on the exchange.
- Liquidation price of a position opened at ``p`` with leverage ``L`` (isolated margin ``p / L`` per coin, maintenance
  margin rate ``mmr`` of the position value at the liquidation price): long ``p (1 - 1/L) / (1 - mmr)``, short
  ``p (1 + 1/L) / (1 + mmr)``.

The map (``bin_map``) sums, per price bin around the price at ``now``, the USD that would be force-closed there:
coins x liquidation price, the same convention as ``analytics.hl_liq_map``. Open interest must be in coins (base units:
``sum_open_interest`` of the Binance archive), not USD: positions keep their size in coins while the price moves.

Assumptions, not measurements: the leverage mix, isolated margin (cross-margin positions sit farther away), entries at
the 5-min price (no VWAP inside the interval), no stops or partial closes, no wicks between samples (a wick that
liquidated a cohort between two samples leaves it on the map). Calibration against real Hyperliquid positions is step 2
of the card.
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Sequence
from typing import Any

import numpy as np

from .oi_flush import archive_obs_times

# Leverage buckets (leverage, share of new open interest). No venue publishes the leverage mix of its open interest, so
# the weights are a prior: Hyperliquid's tracked top accounts (collector trader_positions, BTC/ETH/SOL, 2026-12-11) set
# 18-37x on ~60 % of their notional, 3-17x on ~23 % and 38-75x on ~15 % (Hyperliquid caps BTC at 40x, ETH 25x, SOL 20x);
# Binance allows up to 125x and retail uses it, so a 50x and a 100x tail is kept. Leverage *setting* overstates
# effective leverage on cross margin, so these levels sit closer to the price than real ones. Calibrated in card step 2.
LEVERAGE_BUCKETS: tuple[tuple[float, float], ...] = ((5.0, 0.15), (10.0, 0.25), (25.0, 0.35), (50.0, 0.15), (100.0, 0.10))
# Maintenance margin rate: Binance tier-1 rates for BTC / ETH / SOL USDT perps are about 0.4-0.5 % (larger positions
# sit in higher tiers with higher rates); not read live, one constant for every bucket.
MAINT_MARGIN = 0.005
BIN_FRAC = 0.0025  # bin width: 0.25 % of the price at `now`
WINDOW = 0.10  # bins within +-10 % of the price; farther levels are summed into beyond_below / beyond_above
_RENORM = 1e-6  # rescale stored sizes when a side's lazy scale factor falls below this (float range)


def liq_price(entry: float, leverage: float, side: str, mmr: float = MAINT_MARGIN) -> float:
    """Isolated-margin liquidation price of a position opened at ``entry`` with ``leverage`` (``side`` 'long' / 'short').

    Long: margin + PnL = maintenance, ``p/L + (P - p) = mmr P`` -> ``P = p (1 - 1/L) / (1 - mmr)``; short:
    ``p/L - (P - p) = mmr P`` -> ``P = p (1 + 1/L) / (1 + mmr)``. Fees and funding are ignored."""
    if not (entry > 0 and leverage > 0 and 0 <= mmr < 1 / leverage):
        raise ValueError("entry and leverage must be positive and mmr below 1 / leverage")
    if side == "long":
        return entry * (1 - 1 / leverage) / (1 - mmr)
    if side == "short":
        return entry * (1 + 1 / leverage) / (1 + mmr)
    raise ValueError("side must be 'long' or 'short'")


def series_from_metrics(
    rows: Sequence[Sequence[float]], *, lag_ms: int | None = None, obs_ms: Sequence[float] | np.ndarray | None = None
) -> tuple[list[float], list[float], list[float]]:
    """(observation unix seconds, open interest in coins, price) from ``providers.binance_vision.parse_metrics_zip`` rows
    ``[create_time_ms, sum_open_interest, sum_open_interest_value]``. Price = OI value / OI (USDT per coin, about the
    mark price at the snapshot). Observation time: ``obs_ms`` when given (one epoch-ms time per row, e.g. rows of
    several daily files each timed by its own ``oi_flush.file_obs_times``; ``lag_ms`` is then ignored), else
    ``analytics.oi_flush.archive_obs_times`` (``lag_ms``: the measured stamp lag shared by every file the rows come
    from, ``oi_flush.stamp_lag``; None keeps the first-version two-regime rule). Rows with a non-finite or non-positive
    OI or value are dropped; duplicate times keep the last row. Sorted by time."""
    if obs_ms is not None and len(obs_ms) != len(rows):
        raise ValueError("obs_ms must give one time per row")
    keep = [i for i, r in enumerate(rows) if len(r) >= 3 and all(math.isfinite(float(x)) for x in r[:3]) and r[1] > 0 and r[2] > 0]
    if not keep:
        return [], [], []
    good = [rows[i] for i in keep]
    if obs_ms is not None:
        obs = np.asarray(obs_ms, dtype=np.int64)[keep]
    else:
        obs = archive_obs_times(np.array([r[0] for r in good], dtype=np.float64), lag_ms=lag_ms)
    by_ts: dict[float, tuple[float, float]] = {}
    for t, r in zip(obs.tolist(), good, strict=True):
        by_ts[t / 1000.0] = (float(r[1]), float(r[2]) / float(r[1]))
    ts = sorted(by_ts)
    return ts, [by_ts[t][0] for t in ts], [by_ts[t][1] for t in ts]


def _check_buckets(buckets: Sequence[tuple[float, float]], mmr: float) -> None:
    if not buckets or abs(sum(w for _, w in buckets) - 1.0) > 1e-9 or any(w < 0 for _, w in buckets):
        raise ValueError("bucket weights must be non-negative and sum to 1")
    if any(not (lev > 0 and 0 <= mmr < 1 / lev) for lev, _ in buckets):
        raise ValueError("every leverage must be positive with mmr below 1 / leverage")


class _Side:
    """Modelled positions of one side. Sizes are stored divided by a lazy scale factor so that a proportional close is one
    multiplication; a heap keyed by liquidation price finds the cohorts the price crosses."""

    def __init__(self, sign: int, untracked: float) -> None:
        self.sign = sign  # +1 long (liquidated when the price falls to the level), -1 short
        self.scale = 1.0
        self.untracked = untracked
        self.raw: list[float] = []
        self.level: list[float] = []
        self.lev: list[float] = []
        self.entry: list[float] = []
        self.alive: list[bool] = []
        self.raw_sum = 0.0
        self.heap: list[tuple[float, int]] = []  # (-level for longs, level for shorts), index
        self.liquidated_usd = 0.0

    def held(self) -> float:
        return self.raw_sum * self.scale + self.untracked

    def liquidate(self, price: float) -> None:
        h = self.heap
        bound = -price if self.sign > 0 else price  # long: level >= price; short: level <= price
        while h and h[0][0] <= bound:
            _, i = heapq.heappop(h)
            if self.alive[i]:
                self.alive[i] = False
                self.raw_sum -= self.raw[i]
                self.liquidated_usd += self.raw[i] * self.scale * self.level[i]
                self.raw[i] = 0.0
        if self.raw_sum < 0:  # float residue of the subtractions
            self.raw_sum = 0.0

    def open(self, coins: float, price: float, buckets: Sequence[tuple[float, float]], mmr: float, side: str) -> None:
        for lev, w in buckets:
            if w <= 0:
                continue
            lvl = liq_price(price, lev, side, mmr)
            i = len(self.raw)
            raw = coins * w / self.scale
            self.raw.append(raw)
            self.level.append(lvl)
            self.lev.append(lev)
            self.entry.append(price)
            self.alive.append(True)
            self.raw_sum += raw
            heapq.heappush(self.heap, (-lvl if self.sign > 0 else lvl, i))

    def close_share(self, factor: float) -> None:
        self.untracked *= factor
        self.scale *= factor
        if self.scale < _RENORM:
            for i, a in enumerate(self.alive):
                if a:
                    self.raw[i] *= self.scale
            self.raw_sum *= self.scale
            self.scale = 1.0

    def cohorts(self, side: str) -> list[dict[str, Any]]:
        return [
            {"side": side, "leverage": self.lev[i], "entry": self.entry[i], "level": self.level[i], "coins": self.raw[i] * self.scale}
            for i, a in enumerate(self.alive)
            if a and self.raw[i] > 0
        ]


def simulate(
    ts: Sequence[float],
    oi: Sequence[float],
    price: Sequence[float],
    *,
    now: float,
    buckets: Sequence[tuple[float, float]] = LEVERAGE_BUCKETS,
    mmr: float = MAINT_MARGIN,
) -> dict[str, Any]:
    """Replay the series up to ``now`` (unix seconds, inclusive) and return the modelled book at the last observation.

    ``ts`` unix seconds, ``oi`` open interest in coins, ``price`` in quote currency; points with a non-finite or
    non-positive OI or price are skipped, the rest sorted by time. Returns ``ts`` (last observation used), ``start_ts``,
    ``price``, ``oi``, ``points``, ``cohorts`` (alive positions: side, leverage, entry, level = liquidation price,
    coins), ``tracked`` / ``untracked`` [long, short] coins (tracked + untracked = OI on each side) and
    ``liquidated_usd`` [long, short] (modelled liquidations during the series, coins x liquidation price). Raises
    ValueError without a usable point at or before ``now`` or with bad buckets."""
    if not (len(ts) == len(oi) == len(price)):
        raise ValueError("ts, oi and price must have the same length")
    _check_buckets(buckets, mmr)
    pts = sorted(
        (float(t), float(o), float(p))
        for t, o, p in zip(ts, oi, price, strict=True)
        if all(math.isfinite(float(x)) for x in (t, o, p)) and o > 0 and p > 0 and t <= now
    )
    if not pts:
        raise ValueError("no usable observation at or before now")
    t0, oi0, _ = pts[0]
    sides = {"long": _Side(+1, oi0), "short": _Side(-1, oi0)}
    for _, o, p in pts[1:]:
        for name, s in sides.items():
            s.liquidate(p)
            held = s.held()
            gap = o - held
            if gap > 0:
                s.open(gap, p, buckets, mmr, name)
            elif gap < 0 and held > 0:
                s.close_share(o / held)
    t_last, oi_last, p_last = pts[-1]
    lo, sh = sides["long"], sides["short"]
    return {
        "ts": t_last,
        "start_ts": t0,
        "price": p_last,
        "oi": oi_last,
        "points": len(pts),
        "cohorts": lo.cohorts("long") + sh.cohorts("short"),
        "tracked": [lo.raw_sum * lo.scale, sh.raw_sum * sh.scale],
        "untracked": [lo.untracked, sh.untracked],
        "liquidated_usd": [lo.liquidated_usd, sh.liquidated_usd],
    }


def bin_map(book: dict[str, Any], *, bin_frac: float = BIN_FRAC, window: float = WINDOW) -> dict[str, Any]:
    """Long and short liquidation USD per price bin around the book's price (``simulate`` output).

    Bin k covers [price (1 + k bin_frac), price (1 + (k + 1) bin_frac)) for |k bin_frac| <= window, the same bins as
    ``analytics.hl_liq_map.liq_map`` with ``max_dist = window``; farther levels go to ``beyond_below`` /
    ``beyond_above`` as [long_usd, short_usd]. Returns ``bins`` [{k, lo, hi, long_usd, short_usd}] for non-empty bins
    sorted by k, the beyond sums, ``total_long_usd`` / ``total_short_usd`` (every alive cohort) and ``bin_frac``."""
    mark = float(book["price"])
    if not (mark > 0 and bin_frac > 0 and window > 0):
        raise ValueError("price, bin_frac and window must be positive")
    kmax = int(round(window / bin_frac))
    bins: dict[int, list[float]] = {}
    below, above, total = [0.0, 0.0], [0.0, 0.0], [0.0, 0.0]
    for c in book["cohorts"]:
        j = 0 if c["side"] == "long" else 1
        usd = c["coins"] * c["level"]
        total[j] += usd
        k = math.floor((c["level"] / mark - 1.0) / bin_frac + 1e-12)
        if k < -kmax:
            below[j] += usd
        elif k >= kmax:
            above[j] += usd
        else:
            bins.setdefault(k, [0.0, 0.0])[j] += usd
    return {
        "price": mark,
        "bin_frac": bin_frac,
        "bins": [
            {"k": k, "lo": mark * (1 + k * bin_frac), "hi": mark * (1 + (k + 1) * bin_frac), "long_usd": v[0], "short_usd": v[1]}
            for k, v in sorted(bins.items())
        ],
        "beyond_below": below,
        "beyond_above": above,
        "total_long_usd": total[0],
        "total_short_usd": total[1],
    }


def model_map(
    ts: Sequence[float],
    oi: Sequence[float],
    price: Sequence[float],
    *,
    now: float,
    buckets: Sequence[tuple[float, float]] = LEVERAGE_BUCKETS,
    mmr: float = MAINT_MARGIN,
    bin_frac: float = BIN_FRAC,
    window: float = WINDOW,
) -> dict[str, Any]:
    """``simulate`` then ``bin_map``: the modelled liquidation map at ``now`` plus the book's summary fields (``ts``,
    ``start_ts``, ``oi``, ``points``, ``tracked``, ``untracked``, ``liquidated_usd``, ``untracked_share`` = untracked /
    OI, the mean of both sides). Cohorts themselves are not returned."""
    book = simulate(ts, oi, price, now=now, buckets=buckets, mmr=mmr)
    out = bin_map(book, bin_frac=bin_frac, window=window)
    for k in ("ts", "start_ts", "oi", "points", "tracked", "untracked", "liquidated_usd"):
        out[k] = book[k]
    out["untracked_share"] = (book["untracked"][0] + book["untracked"][1]) / (2 * book["oi"])
    return out
