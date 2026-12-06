"""Liquidity map of one order-book snapshot: depth bands, walls, voids and the cost of a market order of a given size.

Pure (no I/O, no clock: a snapshot needs no time). Docs: docs/ideas/IDEA-20261206-orderbook-research.md, item 3a; the
tool is ``market_liquidity_map`` (Binance / Bybit live REST books). Input levels are ``(price, size_in_base)`` of one side
each, in any order; the caller drops malformed ones (``flow_snapshot.levels``).

Units: distances and bands are decimal fractions of the mid (0.01 = 1 %); ``*_usd`` is quote notional (price x size,
USDT read as USD); ``*_base`` is the base asset; spread, slippage and impact in basis points.

* reach: how far from the mid the fetched levels go on a side. Public REST books are truncated, so a band beyond a
  side's reach is None on that side, never a partial sum (the rule of ``flow_snapshot.depth_bands``).
* band w: base and USD resting within w of the mid on each side; imbalance = (bid - ask) / (bid + ask) of the USD, in
  [-1, 1] (+1 all bids), None unless both sides reach the band.
* wall: a level whose size is >= ``wall_multiple`` x the median size of its ``WALL_NEIGHBOURS`` neighbouring levels on
  each side (itself excluded), within the widest band. The ``MAX_WALLS`` largest by USD per side, listed nearest
  first; ``usd_before`` = the depth between the touch and the wall (what trades first).
* void: a thin zone. The common span (the widest band, cut to the shorter reach of the two sides) is split into
  ``VOID_BUCKETS`` equal buckets per side; a void is a run of at least ``MIN_VOID_BUCKETS`` consecutive buckets each
  holding <= ``VOID_SHARE`` x the median bucket USD of that side. The ``MAX_VOIDS`` widest per side, nearest first.
  None on a side whose median bucket is empty (a sparse book: the price tick is coarser than a bucket).
* impact: the book walked for ``notional_usd`` (``orderbook.walk_book``: average fill price, slippage of the average vs
  the mid) plus ``impact_bps``: the worst level touched vs the mid, and ``levels_used``. ``unfilled_usd`` > 0 when the
  fetched levels do not hold the size. Fees are not included.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from typing import Any

from .orderbook import walk_book

BANDS = (0.01, 0.02, 0.05)
WALL_MULTIPLE = 10.0
WALL_NEIGHBOURS = 10
MAX_WALLS = 5
VOID_BUCKETS = 40
VOID_SHARE = 0.25
MIN_VOID_BUCKETS = 2
MAX_VOIDS = 3

Level = tuple[float, float]


def _r(x: float | None, nd: int) -> float | None:
    return None if x is None else round(x, nd)


def _dist(side: str, price: float, mid: float) -> float:
    """Decimal distance of a level from the mid, positive on its own side (a bid below the mid)."""
    return (mid - price) / mid if side == "bid" else (price - mid) / mid


def _bands(bids: list[Level], asks: list[Level], mid: float, reach: dict[str, float], bands: Sequence[float]) -> list[dict[str, Any]]:
    out = []
    for w in bands:
        row: dict[str, Any] = {"band": w}
        for side, lv in (("bid", bids), ("ask", asks)):
            if reach[side] >= w:
                inside = [(p, q) for p, q in lv if _dist(side, p, mid) <= w]
                row[f"{side}_base"] = _r(sum(q for _, q in inside), 8)
                row[f"{side}_usd"] = _r(sum(p * q for p, q in inside), 2)
            else:
                row[f"{side}_base"] = row[f"{side}_usd"] = None
        b, a = row["bid_usd"], row["ask_usd"]
        row["imbalance"] = _r((b - a) / (b + a), 4) if b is not None and a is not None and b + a > 0 else None
        out.append(row)
    return out


def _walls(side: str, lv: list[Level], mid: float, span: float, multiple: float) -> list[dict[str, Any]]:
    """``lv`` sorted from the touch outwards."""
    found = []
    cum = 0.0
    for i, (p, q) in enumerate(lv):
        d = _dist(side, p, mid)
        if d > span:
            break
        neigh = [x[1] for x in lv[max(0, i - WALL_NEIGHBOURS) : i]] + [x[1] for x in lv[i + 1 : i + 1 + WALL_NEIGHBOURS]]
        med = statistics.median(neigh) if neigh else 0.0
        if med > 0 and q >= multiple * med:
            found.append({"price": p, "distance": _r(d, 6), "size_base": _r(q, 8), "usd": _r(p * q, 2),
                          "multiple": _r(q / med, 1), "usd_before": _r(cum, 2)})  # fmt: skip
        cum += p * q
    top = sorted(found, key=lambda w: -w["usd"])[:MAX_WALLS]
    return sorted(top, key=lambda w: w["distance"])


def _voids(side: str, lv: list[Level], mid: float, span: float) -> list[dict[str, Any]] | None:
    """None when the median bucket is empty: the price tick is coarser than a bucket, so every gap between two levels
    (and the spread) would read as a void."""
    width = span / VOID_BUCKETS
    usd = [0.0] * VOID_BUCKETS
    for p, q in lv:
        k = int(_dist(side, p, mid) / width)
        if 0 <= k < VOID_BUCKETS:
            usd[k] += p * q
    med = statistics.median(usd)
    if med <= 0:
        return None
    bar = VOID_SHARE * med
    runs: list[tuple[int, int]] = []
    start = None
    for k, x in enumerate([*usd, float("inf")]):  # the sentinel closes a run that reaches the span's end
        if x <= bar:
            start = k if start is None else start
        elif start is not None:
            if k - start >= MIN_VOID_BUCKETS:
                runs.append((start, k))
            start = None
    sign = -1.0 if side == "bid" else 1.0
    out = [
        {
            "from_distance": _r(a * width, 6),
            "to_distance": _r(b * width, 6),
            "from_price": _r(mid * (1 + sign * a * width), 10),
            "to_price": _r(mid * (1 + sign * b * width), 10),
            "usd": _r(sum(usd[a:b]), 2),
            "buckets": b - a,
        }
        for a, b in sorted(runs, key=lambda ab: ab[0] - ab[1])[:MAX_VOIDS]  # widest first (ties: nearest)
    ]
    return sorted(out, key=lambda v: v["from_distance"])


def _impact(lv: list[Level], notional: float, mid: float, side: str) -> dict[str, Any]:
    res = walk_book([list(x) for x in lv], notional, mid, side)
    left, worst, used = notional, None, 0
    for p, q in lv:
        if left <= 1e-9:
            break
        left -= min(left, p * q)
        worst, used = p, used + 1
    imp = None if worst is None else ((worst - mid) / mid if side == "buy" else (mid - worst) / mid) * 1e4
    return {
        "side": side,
        "requested_usd": notional,
        "filled_usd": _r(res["filled_usd"], 2),
        "unfilled_usd": _r(res["unfilled_usd"], 2),
        "avg_price": res["avg_price"],
        "slippage_bps_vs_mid": _r(res["slippage_bps_vs_mid"], 3),
        "worst_price": worst,
        "impact_bps": _r(imp, 3),
        "levels_used": used,
    }


def liquidity_map(
    bids: Sequence[Level],
    asks: Sequence[Level],
    notional_usd: float | None = None,
    bands: Sequence[float] = BANDS,
    wall_multiple: float = WALL_MULTIPLE,
) -> dict[str, Any] | None:
    """The map of one snapshot (module docstring); None when a side is empty or the book is crossed."""
    bids_s = sorted(((float(p), float(q)) for p, q in bids if q > 0), key=lambda x: -x[0])
    asks_s = sorted(((float(p), float(q)) for p, q in asks if q > 0), key=lambda x: x[0])
    if not bids_s or not asks_s or bids_s[0][0] >= asks_s[0][0]:
        return None
    mid = (bids_s[0][0] + asks_s[0][0]) / 2.0
    reach = {"bid": _dist("bid", bids_s[-1][0], mid), "ask": _dist("ask", asks_s[-1][0], mid)}
    widest = max(bands)
    span = min(widest, reach["bid"], reach["ask"])
    out: dict[str, Any] = {
        "mid": mid,
        "best_bid": bids_s[0][0],
        "best_ask": asks_s[0][0],
        "spread_bps": _r((asks_s[0][0] - bids_s[0][0]) / mid * 1e4, 3),
        "reach": {s: _r(x, 6) for s, x in reach.items()},
        "loaded": {
            s: {"levels": len(lv), "base": _r(sum(q for _, q in lv), 8), "usd": _r(sum(p * q for p, q in lv), 2)}
            for s, lv in (("bid", bids_s), ("ask", asks_s))
        },
        "bands": _bands(bids_s, asks_s, mid, reach, bands),
        "walls": {s: _walls(s, lv, mid, widest, wall_multiple) for s, lv in (("bid", bids_s), ("ask", asks_s))},
        "void_bucket_bps": _r(span / VOID_BUCKETS * 1e4, 3),
        "voids": {s: _voids(s, lv, mid, span) if span > 0 else [] for s, lv in (("bid", bids_s), ("ask", asks_s))},
    }
    if notional_usd:
        out["impact"] = {"buy": _impact(asks_s, notional_usd, mid, "buy"), "sell": _impact(bids_s, notional_usd, mid, "sell")}
    return out
