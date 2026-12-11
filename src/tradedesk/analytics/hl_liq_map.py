"""Liquidation map of real Hyperliquid positions from one sweep of ``clearinghouseState`` (scripts/hl_positions_sweep.py).

Pure functions, no I/O. Rows are ``providers.hyperliquid.parse_position_rows`` rows plus ``addr``. Liquidation
notional of a position = size x its liquidation price (USD that would be force-closed there). A position without a
liquidation price (``liq_px`` None: a cross account whose equity covers it) is counted apart as "safe". These are
liquidation prices as Hyperliquid reports them at the sweep time; they move with funding, PnL of the account's other
positions (cross margin) and deposits, so a map is a snapshot, not a forecast.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

BIN_FRAC = 0.001  # bin width: 0.1 % of the mark price
MAX_DIST = 0.25  # bins further than 25 % from the mark are summed into the edge rows


def liq_map(
    rows: Iterable[Mapping[str, Any]], coin: str, mark: float, *, bin_frac: float = BIN_FRAC, max_dist: float = MAX_DIST
) -> dict[str, Any]:
    """Long and short liquidation notional per price bin around ``mark`` for ``coin``.

    Bin k covers [mark * (1 + k * bin_frac), mark * (1 + (k + 1) * bin_frac)); k runs over |k * bin_frac| <= max_dist,
    farther liquidation prices go to ``beyond_below`` / ``beyond_above``. A long's liquidation price normally sits
    below the mark and a short's above; one on the wrong side (already through, not yet liquidated) is kept in its
    bin as reported. Returns ``bins`` [{k, lo, hi, long_usd, short_usd}] for non-empty bins only, sorted by k,
    ``beyond_below``, ``beyond_above``, ``safe_long_usd`` / ``safe_short_usd`` (position value without liq_px) and
    ``positions`` (count for the coin)."""
    if not (mark > 0 and bin_frac > 0):
        raise ValueError("mark and bin_frac must be positive")
    kmax = int(round(max_dist / bin_frac))
    bins: dict[int, list[float]] = {}
    out: dict[str, Any] = {"coin": coin, "mark": mark, "bin_frac": bin_frac, "beyond_below": [0.0, 0.0], "beyond_above": [0.0, 0.0]}
    safe = [0.0, 0.0]
    n = 0
    for r in rows:
        if r.get("coin") != coin or not r.get("size"):
            continue
        n += 1
        j = 0 if r.get("side") == "long" else 1
        liq = r.get("liq_px")
        if liq is None or not math.isfinite(liq) or liq <= 0:
            safe[j] += float(r.get("value_usd") or r["size"] * mark)
            continue
        usd = float(r["size"]) * float(liq)
        k = math.floor((liq / mark - 1.0) / bin_frac + 1e-12)
        if k < -kmax:
            out["beyond_below"][j] += usd
        elif k >= kmax:
            out["beyond_above"][j] += usd
        else:
            bins.setdefault(k, [0.0, 0.0])[j] += usd
    out["bins"] = [
        {"k": k, "lo": mark * (1 + k * bin_frac), "hi": mark * (1 + (k + 1) * bin_frac), "long_usd": v[0], "short_usd": v[1]}
        for k, v in sorted(bins.items())
    ]
    out["safe_long_usd"], out["safe_short_usd"] = safe
    out["positions"] = n
    return out


def coverage(rows: Iterable[Mapping[str, Any]], coin: str, open_interest: float) -> dict[str, float]:
    """Swept long and short size of ``coin`` against the exchange's open interest (coins, one side). Every long has a
    short on the other side, so each share should approach 1 when every account is swept."""
    long_ = sum(float(r["size"]) for r in rows if r.get("coin") == coin and r.get("side") == "long")
    short = sum(float(r["size"]) for r in rows if r.get("coin") == coin and r.get("side") == "short")
    oi = float(open_interest)
    return {
        "long": long_,
        "short": short,
        "oi": oi,
        "long_share": long_ / oi if oi > 0 else math.nan,
        "short_share": short / oi if oi > 0 else math.nan,
    }


def core_accounts(rows: Sequence[Mapping[str, Any]], coins: Iterable[str], marks: Mapping[str, float], *, share: float = 0.95) -> list[str]:
    """Addresses that together hold at least ``share`` of the swept notional of EACH coin (largest first, union over the
    coins): the short list for hourly sweeps between full ones."""
    keep: set[str] = set()
    for coin in coins:
        by: dict[str, float] = {}
        for r in rows:
            if r.get("coin") == coin and r.get("size"):
                by[r["addr"]] = by.get(r["addr"], 0.0) + float(r["size"]) * marks[coin]
        total, acc = sum(by.values()), 0.0
        for a, v in sorted(by.items(), key=lambda x: (-x[1], x[0])):
            if total <= 0 or acc >= share * total:
                break
            keep.add(a)
            acc += v
    return sorted(keep)


def top_bins(m: Mapping[str, Any], n: int = 5, within: float = 0.05) -> list[dict[str, Any]]:
    """The ``n`` bins with the most long + short liquidation notional within ``within`` of the mark."""
    near = [b for b in m["bins"] if abs(b["k"] * m["bin_frac"]) <= within]
    return sorted(near, key=lambda b: -(b["long_usd"] + b["short_usd"]))[:n]
