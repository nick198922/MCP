"""Trade flow from Binance aggregated trades (``aggTrades``): CVD bars, volume profile with POC, large market trades.

Pure functions on column arrays as ``providers.binance_aggtrades`` returns them: ``ts_ms`` (epoch ms UTC), ``price``
(quote currency, USDT), ``qty`` (base units, e.g. BTC), ``is_buyer_maker`` (True: the buyer was the resting order,
so the taker / aggressor SOLD). Nothing here reads a clock or the network; windows are half-open ``[start_ms, end_ms)``
and passed in. Volumes are in base units, or in quote currency (price * qty) with ``quote=True``.

Caveat: one aggTrade is one taker order filled at one price; a market order that sweeps several price levels shows up
as several aggTrades with the same timestamp. ``large_trades`` merges those runs (same ms, same side) by default, which
can also merge two different takers that hit in the same millisecond.
"""

from __future__ import annotations

from typing import Any

import numpy as np

MAX_BARS = 2_000_000  # a day at 1 s is 86 400 bars; guards against a bar size typo
MAX_LEVELS = 200_000  # profile rows between the lowest and the highest price


def _window(ts_ms: Any, price: Any, qty: Any, is_buyer_maker: Any, start_ms: int, end_ms: int) -> tuple[np.ndarray, ...]:
    """Columns of the trades inside the window, in time order (stable, so equal stamps keep archive order)."""
    if end_ms <= start_ms:
        raise ValueError("end_ms must be after start_ms")
    ts = np.asarray(ts_ms, dtype=np.int64)
    px = np.asarray(price, dtype=np.float64)
    q = np.asarray(qty, dtype=np.float64)
    ibm = np.asarray(is_buyer_maker, dtype=bool)
    if not len(ts) == len(px) == len(q) == len(ibm):
        raise ValueError("columns must have the same length")
    m = (ts >= start_ms) & (ts < end_ms)
    ts, px, q, ibm = ts[m], px[m], q[m], ibm[m]
    order = np.argsort(ts, kind="stable")
    return ts[order], px[order], q[order], ibm[order]


def signed_volume(price: Any, qty: Any, is_buyer_maker: Any, *, quote: bool = False) -> np.ndarray:
    """Per trade: +volume for a taker buy, -volume for a taker sell (base units, or quote with ``quote=True``)."""
    q = np.asarray(qty, dtype=np.float64)
    v = q * np.asarray(price, dtype=np.float64) if quote else q
    return np.where(np.asarray(is_buyer_maker, dtype=bool), -v, v)


def cvd_bars(
    ts_ms: Any,
    price: Any,
    qty: Any,
    is_buyer_maker: Any,
    *,
    start_ms: int,
    end_ms: int,
    bar_ms: int = 1000,
    quote: bool = False,
) -> dict[str, np.ndarray]:
    """Fixed bars of ``bar_ms`` (1000 = seconds, 60000 = minutes) from ``start_ms``; the last bar may be cut by
    ``end_ms``. Arrays per bar: ``t`` (bar open, epoch ms), ``buy`` / ``sell`` (taker buy / sell volume), ``delta``
    (buy - sell), ``cvd`` (cumulative delta from the window start, so 0 before the first trade), ``n`` (aggTrades),
    ``close`` (price of the bar's last trade, NaN for a bar without trades)."""
    if bar_ms <= 0:
        raise ValueError("bar_ms must be positive")
    n_bars = -(-(end_ms - start_ms) // bar_ms)
    if n_bars > MAX_BARS:
        raise ValueError(f"{n_bars} bars is more than {MAX_BARS}: use a larger bar_ms or a shorter window")
    ts, px, q, ibm = _window(ts_ms, price, qty, is_buyer_maker, start_ms, end_ms)
    idx = (ts - start_ms) // bar_ms
    vol = q * px if quote else q
    buy = np.bincount(idx, weights=np.where(ibm, 0.0, vol), minlength=n_bars)
    sell = np.bincount(idx, weights=np.where(ibm, vol, 0.0), minlength=n_bars)
    close = np.full(n_bars, np.nan)
    if len(idx):
        last = np.flatnonzero(np.r_[idx[1:] != idx[:-1], True])  # time-ordered: the last trade of each bar
        close[idx[last]] = px[last]
    delta = buy - sell
    return {
        "t": start_ms + bar_ms * np.arange(n_bars, dtype=np.int64),
        "buy": buy,
        "sell": sell,
        "delta": delta,
        "cvd": np.cumsum(delta),
        "n": np.bincount(idx, minlength=n_bars),
        "close": close,
    }


def volume_profile(
    ts_ms: Any,
    price: Any,
    qty: Any,
    is_buyer_maker: Any,
    *,
    start_ms: int,
    end_ms: int,
    tick: float,
    quote: bool = False,
) -> dict[str, Any]:
    """Traded volume by price level over the window. A level is ``[level, level + tick)``; ``levels`` run without gaps
    from the lowest to the highest traded level (empty levels have volume 0). Arrays: ``levels`` (lower edges),
    ``volume``, ``buy``, ``sell``, ``delta``. Scalars: ``poc`` (lower edge of the level with the most volume; a tie goes
    to the level nearest the VWAP, then to the lower one), ``poc_mid`` (``poc + tick / 2``), ``poc_volume``, ``total``,
    ``vwap`` (volume-weighted mean price, by base volume), ``trades``. Without trades: empty arrays and None scalars."""
    if not tick > 0:
        raise ValueError("tick must be positive")
    ts, px, q, ibm = _window(ts_ms, price, qty, is_buyer_maker, start_ms, end_ms)
    if not len(px):
        e = np.empty(0)
        return {"levels": e, "volume": e, "buy": e, "sell": e, "delta": e, "poc": None, "poc_mid": None, "poc_volume": None,
                "total": 0.0, "vwap": None, "trades": 0}  # fmt: skip
    lvl = np.floor(px / tick + 1e-9).astype(np.int64)  # 1e-9: 44020.3 / 0.1 is 440202.99999999994 in floating point
    lo = int(lvl.min())
    n = int(lvl.max()) - lo + 1
    if n > MAX_LEVELS:
        raise ValueError(f"{n} levels is more than {MAX_LEVELS}: use a larger tick")
    i = lvl - lo
    vol = q * px if quote else q
    buy = np.bincount(i, weights=np.where(ibm, 0.0, vol), minlength=n)
    sell = np.bincount(i, weights=np.where(ibm, vol, 0.0), minlength=n)
    volume = buy + sell
    decimals = max(0, -int(np.floor(np.log10(tick))) + 6)
    levels = np.round((lo + np.arange(n)) * tick, decimals)
    vwap = float(np.sum(px * q) / np.sum(q))
    top = np.flatnonzero(volume == volume.max())
    k = int(top[np.argmin(np.abs(levels[top] + tick / 2 - vwap))])
    return {
        "levels": levels,
        "volume": volume,
        "buy": buy,
        "sell": sell,
        "delta": buy - sell,
        "poc": float(levels[k]),
        "poc_mid": float(levels[k] + tick / 2),
        "poc_volume": float(volume[k]),
        "total": float(volume.sum()),
        "vwap": vwap,
        "trades": int(len(px)),
    }


def large_trades(
    ts_ms: Any,
    price: Any,
    qty: Any,
    is_buyer_maker: Any,
    *,
    start_ms: int,
    end_ms: int,
    min_qty: float | None = None,
    min_quote: float | None = None,
    merge_same_ms: bool = True,
) -> list[dict[str, Any]]:
    """Market (taker) trades of at least ``min_qty`` base units or ``min_quote`` quote currency (either is enough; at
    least one is required), in time order. With ``merge_same_ms`` consecutive aggTrades with the same ms stamp and the
    same side count as one order (a sweep through several levels) before the threshold. Each row: ``ts_ms``, ``side``
    ('buy' | 'sell': the taker's side), ``qty`` (base), ``quote`` (sum of price * qty), ``vwap``, ``price_first``,
    ``price_last``, ``fills`` (aggTrades merged)."""
    if min_qty is None and min_quote is None:
        raise ValueError("give min_qty or min_quote")
    ts, px, q, ibm = _window(ts_ms, price, qty, is_buyer_maker, start_ms, end_ms)
    if not len(ts):
        return []
    if merge_same_ms:
        starts = np.flatnonzero(np.r_[True, (ts[1:] != ts[:-1]) | (ibm[1:] != ibm[:-1])])
    else:
        starts = np.arange(len(ts))
    ends = np.r_[starts[1:], len(ts)] - 1
    g_qty = np.add.reduceat(q, starts)
    g_quote = np.add.reduceat(q * px, starts)
    keep = np.zeros(len(starts), dtype=bool)
    if min_qty is not None:
        keep |= g_qty >= min_qty
    if min_quote is not None:
        keep |= g_quote >= min_quote
    out = []
    for g in np.flatnonzero(keep):
        a, z = int(starts[g]), int(ends[g])
        out.append(
            {
                "ts_ms": int(ts[a]),
                "side": "sell" if ibm[a] else "buy",
                "qty": float(g_qty[g]),
                "quote": float(g_quote[g]),
                "vwap": float(g_quote[g] / g_qty[g]) if g_qty[g] > 0 else float(px[a]),
                "price_first": float(px[a]),
                "price_last": float(px[z]),
                "fills": z - a + 1,
            }
        )
    return out
