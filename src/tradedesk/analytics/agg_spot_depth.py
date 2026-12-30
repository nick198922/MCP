"""Our own aggregated spot order-book depth (IDEA-20261219-savage-system item 17): per UTC minute, the bids minus the
asks resting within +-0.5 / 1 / 2 % of the mid, in USD, summed over spot venues, in place of CoinGlass's aggregated
spot depth once its Hobbyist plan ends (08.01.2027). Pure: rows of ``book_depth_minute`` and CoinGlass records come in,
``now`` (unix s) is a parameter.

Inputs and units:

* ``book_depth_minute`` rows (collector/book_walls.py): coins within each band of the venue's mid (``bid_05`` ...
  ``ask_2``), ``mid`` and the visible reach of the book (``bid_view`` / ``ask_view``, decimals). USD = coins x the
  venue's own mid. That is not the price of each level: a bid within the band sits up to the band below the mid, so the
  bid side is overstated and the ask side understated by at most the band (<= 0.5 / 1 / 2 %), and the delta leans to
  the bids by about half the band times the depth. Coinbase quotes USD, the others USDT, taken at par.
* A band is *cut* on a venue when its book does not reach that far on a side (``bid_view`` or ``ask_view`` < band):
  the stored coins are then only the visible part. For BTC: live 2026-12-30 OKX ``books`` reached -0.27 / +0.31 % of
  the mid, and Binance spot (a 1000-level REST seed) 0.55 % on average over 23-30.12 (+-1 % on both sides in no minute,
  +-0.5 % in 32 % of them), so their +-1 / 2 % bands are always cut; Bybit spot (1000 levels) reached -1.3 / +2.0 %,
  Coinbase (whole book kept to 2.5 %) all three. ETH reaches further (Binance spot +-1 % in 99.6 % of the minutes).
  ``cut_<band>`` lists those venues each minute.
* How a cut venue counts (``cut``). Summing what each side shows ('visible') skews the delta: OKX BTC shows bids to
  0.27 % but asks to 0.31 %, so ~15 % more ask width is summed and the delta leans to the asks, and the reach moves
  every minute, adding noise that is not liquidity (review 2026-12-30, finding 2). The default 'narrow' therefore
  counts a cut venue with its widest stored band that *both* sides reach (Binance BTC +-1 / 2 % -> its +-0.5 % when
  the book reaches 0.5 % on both sides), so its two sides always cover the same width; a venue no stored band fits
  (OKX BTC: 0.27 %) is left out of that minute. The price: the level of a cut band is understated, and the set of
  venues (``venues_<band>``) still changes with the reach, which moves the sum. 'drop' leaves every cut venue out.
  Cutting at the exact common reach would need the book itself (a collector column), not done.
* Only complete minutes count (``ts + 60 <= now``): each venue writes the row of minute m at its first book state in
  m, so a minute still running may lack venues that are only late.

Venue ids are the stored ones: ``binance`` (spot), ``coinbase``, ``okx`` (spot), ``bybit_spot``.

``calibrate`` compares a series of ours with CoinGlass's (Pearson correlation over lags of whole minutes, the median
offset, a least-squares line); ``coinglass_points`` reads the minute polls of ``scripts/coinglass_live.py``.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

SPOT_VENUES = ("binance", "coinbase", "okx", "bybit_spot")
BANDS = (("05", 0.005), ("1", 0.01), ("2", 0.02))
CUT_MODES = ("narrow", "drop", "visible")
MINUTE = 60


def base_of(symbol: str) -> str:
    """'BTCUSDT', 'BTC-USD', 'BTC-USDT' -> 'BTC'."""
    s = symbol.upper().replace("-", "")
    for quote in ("USDT", "USDC", "USD"):
        if s.endswith(quote) and len(s) > len(quote):
            return s[: -len(quote)]
    return s


def _num(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _narrowed(r: Mapping[str, Any], reach: float | None) -> tuple[float, float] | None:
    """(bid, ask) coins of the widest stored band both sides of ``r`` reach; None when none does."""
    if reach is None:
        return None
    for key, band in reversed(BANDS):
        if band <= reach:
            b, a = _num(r.get(f"bid_{key}")), _num(r.get(f"ask_{key}"))
            return (b, a) if b is not None and a is not None else None
    return None


def aggregate(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: int,
    base: str = "BTC",
    venues: Sequence[str] = SPOT_VENUES,
    cut: str = "narrow",
) -> list[dict[str, Any]]:
    """One dict per complete UTC minute with at least one venue, oldest first:

    ``ts`` (unix s, minute start), ``venues`` (venues with a row), and per band key k in '05', '1', '2':
    ``bid_usd_k`` / ``ask_usd_k`` (sum over the counted venues of coins x mid), ``delta_usd_k`` = bids - asks,
    ``venues_k`` (the venues counted in that band) and ``cut_k`` (venues whose book did not reach the band on a side).
    ``cut`` (one of ``CUT_MODES``) says how a cut venue counts: 'narrow' with its widest stored band that both sides
    reach (left out when none), 'drop' not at all, 'visible' with whatever each side shows (skewed: see the module
    docstring). A band no venue counts has None sums. A row whose band value is NULL, or whose mid is not a positive
    number, does not count."""
    if cut not in CUT_MODES:
        raise ValueError(f"cut must be one of {CUT_MODES}, not {cut!r}")
    want = {v for v in venues}
    base = base.upper()
    by_ts: dict[int, list[Mapping[str, Any]]] = {}
    for r in rows:
        ts = int(r["ts"])
        if r.get("venue") not in want or base_of(str(r.get("symbol", ""))) != base or ts + MINUTE > now:
            continue
        by_ts.setdefault(ts, []).append(r)
    out: list[dict[str, Any]] = []
    for ts in sorted(by_ts):
        group = by_ts[ts]
        row: dict[str, Any] = {"ts": ts, "venues": sorted({str(r["venue"]) for r in group})}
        for key, band in BANDS:
            bid = ask = 0.0
            counted: set[str] = set()
            cut_here: set[str] = set()
            for r in group:
                mid, b, a = _num(r.get("mid")), _num(r.get(f"bid_{key}")), _num(r.get(f"ask_{key}"))
                if mid is None or mid <= 0 or b is None or a is None:
                    continue
                bv, av = _num(r.get("bid_view")), _num(r.get("ask_view"))
                reach = min(bv, av) if bv is not None and av is not None else None
                if reach is None or reach < band:
                    cut_here.add(str(r["venue"]))
                    if cut == "drop":
                        continue
                    if cut == "narrow":
                        ba = _narrowed(r, reach)
                        if ba is None:
                            continue
                        b, a = ba
                bid += b * mid
                ask += a * mid
                counted.add(str(r["venue"]))
            row[f"bid_usd_{key}"] = bid if counted else None
            row[f"ask_usd_{key}"] = ask if counted else None
            row[f"delta_usd_{key}"] = bid - ask if counted else None
            row[f"venues_{key}"] = sorted(counted)
            row[f"cut_{key}"] = sorted(cut_here)
        out.append(row)
    return out


def coinglass_points(records: Iterable[Mapping[str, Any]], key: str) -> dict[int, tuple[float, float]]:
    """{poll minute (unix s): (bids USD, asks USD)} of series ``key`` from ``scripts/coinglass_live.py`` lines
    (``{"t": poll ms, "k", "rows"}``): the newest bar of each poll (the open 4h bar, whose depth is CoinGlass's latest
    snapshot). Aggregated series name the fields ``aggregated_bids_usd`` / ``aggregated_asks_usd``, single-exchange
    ones ``bids_usd`` / ``asks_usd``. Errors and malformed lines are skipped; a second poll in the same minute wins."""
    out: dict[int, tuple[float, float]] = {}
    for rec in records:
        if rec.get("k") != key or not isinstance(rec.get("rows"), list) or not rec["rows"]:
            continue
        try:
            last = max(rec["rows"], key=lambda x: int(x["time"]))
            bid = _num(last.get("aggregated_bids_usd", last.get("bids_usd")))
            ask = _num(last.get("aggregated_asks_usd", last.get("asks_usd")))
            minute = int(rec["t"]) // 60_000 * MINUTE
        except (KeyError, TypeError, ValueError):
            continue
        if bid is not None and ask is not None:
            out[minute] = (bid, ask)
    return out


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 3:
        return None
    try:
        return statistics.correlation(xs, ys)
    except statistics.StatisticsError:  # a constant series
        return None


def bucket_means(series: Mapping[int, float], seconds: int) -> dict[int, float]:
    """{bucket start: mean of the values in it} over buckets of ``seconds`` aligned to the epoch (900 = 15 min)."""
    acc: dict[int, list[float]] = {}
    for t, v in series.items():
        acc.setdefault(int(t) // seconds * seconds, []).append(v)
    return {t: statistics.fmean(vs) for t, vs in acc.items()}


def calibrate(
    ours: Mapping[int, float], theirs: Mapping[int, float], *, lags: Iterable[int] = range(-5, 6), step: int = MINUTE
) -> dict[str, Any]:
    """Our series against CoinGlass's (both {ts: value} on a grid of ``step`` seconds, minutes by default). For each
    lag L (steps) the pairs are (ours[t], theirs[t + step L]): L > 0 = CoinGlass's value comes L steps after ours.
    Returns ``by_lag``
    ({L: {n, r}}), ``best_lag`` (highest r), and at lag 0 and at the best lag: ``n``, ``r``, ``offset_median``
    (median of ours - theirs), ``ratio_median`` (median of ours / theirs over pairs with theirs != 0), ``slope`` /
    ``intercept`` (least squares theirs = intercept + slope x ours) and ``sign_agree`` (share of pairs with the same
    sign; ties at 0 count as agreement only with each other)."""

    def pairs_at(lag: int) -> list[tuple[float, float]]:
        return [(v, theirs[t + lag * step]) for t, v in ours.items() if t + lag * step in theirs]

    by_lag: dict[int, dict[str, Any]] = {}
    for lag in lags:
        pairs = pairs_at(lag)
        by_lag[lag] = {"n": len(pairs), "r": _pearson([p[0] for p in pairs], [p[1] for p in pairs])}
    scored = [(lag, d["r"]) for lag, d in by_lag.items() if d["r"] is not None]
    best = max(scored, key=lambda x: (x[1], -abs(x[0])))[0] if scored else None

    def stats_at(lag: int) -> dict[str, Any]:
        pairs = pairs_at(lag)
        xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
        res: dict[str, Any] = {"lag": lag, "n": len(pairs), "r": _pearson(xs, ys)}
        res["offset_median"] = statistics.median(x - y for x, y in pairs) if pairs else None
        ratios = [x / y for x, y in pairs if y != 0]
        res["ratio_median"] = statistics.median(ratios) if ratios else None
        try:
            lr = statistics.linear_regression(xs, ys) if len(pairs) >= 3 else None
        except statistics.StatisticsError:
            lr = None
        res["slope"], res["intercept"] = (lr.slope, lr.intercept) if lr is not None else (None, None)
        res["sign_agree"] = sum(1 for x, y in pairs if (x > 0) == (y > 0) and (x < 0) == (y < 0)) / len(pairs) if pairs else None
        return res

    return {"by_lag": by_lag, "best_lag": best, "lag0": stats_at(0), "best": stats_at(best) if best is not None else None}
