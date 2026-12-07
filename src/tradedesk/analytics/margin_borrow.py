"""Binance margin borrow / repay flows of the trailing 24 h: rows of one snapshot and their ranking (pure: no I/O).

Source: `providers.binance_spot.BinanceSpot.margin_borrow_repay` (the website's undocumented endpoint, all margin users).
The values are GROSS FLOWS over the trailing 24 h, not outstanding loans: equal borrow and repay is turnover, not a
position. Borrowing an alt is usually done to sell it, but also for transfers, hedges and arbitrage. Context, not a
tested signal.

Units: ``borrow`` / ``repay`` in coins; ``*_usd`` in USDT as Binance converts them (USDT taken as USD); ratios and
changes are decimal fractions (0.25 = 25 %).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from .dex import clean_text
from .listing_drift import STABLE_OR_WRAPPED

MAX_VALUE = 1e18  # coins or USDT: far above any real flow (PEPE ~6e11 coins a day); 1e308 is garbage, not a flow
MAX_ASSET_LEN = 40
MAJORS = frozenset({"BTC", "ETH", "BNB", "SOL", "XRP", "DOGE", "ADA", "TRX"})
# Dollar / euro tokens and wrapped or staked majors listed on Binance margin that STABLE_OR_WRAPPED lacks (2026-12-07).
MORE_STABLE_OR_WRAPPED = frozenset({"USDT", "U", "USDS", "BFUSD", "XUSD", "EURI", "BNSOL"})
HIDDEN = MAJORS | STABLE_OR_WRAPPED | MORE_STABLE_OR_WRAPPED
USD_QUOTES = frozenset({"USDT", "USDC", "FDUSD", "TUSD", "USD1", "U"})
# sort_by -> row field, all descending
SORT_FIELDS = {"borrow": "borrow_usd", "net": "net_usd", "ratio": "borrow_repay_ratio", "volume_share": "borrow_to_volume"}
VALUE_FIELDS = {"borrow": "totalBorrow", "repay": "totalRepay", "borrow_usd": "totalBorrowInUsdt", "repay_usd": "totalRepayInUsdt"}


def _value(v: Any) -> float | None:
    """A finite number in [0, MAX_VALUE] as a float, else None (text, bool, NaN, 1e308, a 400-digit integer)."""
    if not isinstance(v, int | float) or isinstance(v, bool) or not 0 <= v <= MAX_VALUE:  # NaN fails the comparison
        return None
    return float(v)


def parse_snapshot(data: Mapping[str, Any]) -> tuple[int, list[dict[str, Any]], int]:
    """``(ts, rows, dropped)`` of one provider answer: ``ts`` = calculationTime in unix seconds; a row is ``{"asset",
    "borrow", "repay", "borrow_usd", "repay_usd"}``, sorted by asset. A row with an unusable asset name or any unusable
    number, and a repeated asset after its first row, is dropped and counted. Names are untrusted display text (some are
    Chinese): control and format characters are removed."""
    rows: dict[str, dict[str, Any]] = {}
    dropped = 0
    for c in data["coins"]:
        asset = clean_text(c.get("asset"), MAX_ASSET_LEN)
        values = {k: _value(c.get(field)) for k, field in VALUE_FIELDS.items()}
        if not asset or asset in rows or any(v is None for v in values.values()):
            dropped += 1
            continue
        rows[asset] = {"asset": asset, **values}
    return int(data["calculationTime"]) // 1000, [rows[k] for k in sorted(rows)], dropped


def usd_volumes(tickers: Any) -> dict[str, float]:
    """24 h spot volume per base asset in USD: the sum of ``quoteVolume`` over its pairs quoted in a dollar token
    (USD_QUOTES). Pairs quoted in BTC, BNB or fiat are left out, so it is a lower bound. ``tickers``: ccxt fetch_tickers."""
    out: dict[str, float] = {}
    for symbol, t in tickers.items() if isinstance(tickers, dict) else ():
        base, _, quote = str(symbol).partition("/")
        volume = _value(t.get("quoteVolume")) if isinstance(t, dict) else None
        if quote in USD_QUOTES and volume is not None:  # a perp's quote part is "USDT:USDT": not spot, skipped
            out[base] = out.get(base, 0.0) + volume
    return out


def _ratio(a: float | None, b: float | None) -> float | None:
    if a is None or not b:
        return None
    q = a / b
    return q if math.isfinite(q) else None


def scan(
    rows: Sequence[Mapping[str, Any]],
    *,
    sort_by: str = "borrow",
    min_borrow_usd: float = 0.0,
    hide_majors: bool = True,
    volumes: Mapping[str, float] | None = None,
    previous: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Ranked rows (largest first) of the assets with at least ``min_borrow_usd`` borrowed in the window.

    ``net_usd`` = borrow - repay; ``borrow_repay_ratio`` = borrow / repay (None when nothing was repaid: ranked first by
    'ratio' if something was borrowed); ``borrow_to_volume`` = borrow / 24 h USD spot volume (None without a volume).
    ``previous``: rows of an earlier snapshot by asset; adds its ``prev_borrow_usd`` / ``prev_net_usd`` and
    ``borrow_change``, the fractional change of the borrow in COINS, so the coin's own price move does not enter it."""
    out = []
    for r in rows:
        if r["borrow_usd"] < min_borrow_usd or (hide_majors and r["asset"] in HIDDEN):
            continue
        volume = volumes.get(r["asset"]) if volumes else None
        row = {
            "asset": r["asset"],
            "borrow_usd": r["borrow_usd"],
            "repay_usd": r["repay_usd"],
            "net_usd": r["borrow_usd"] - r["repay_usd"],
            "borrow_repay_ratio": _ratio(r["borrow_usd"], r["repay_usd"]),
            "volume_24h_usd": volume,
            "borrow_to_volume": _ratio(r["borrow_usd"], volume),
        }
        if previous is not None:
            p = previous.get(r["asset"])
            change = _ratio(r["borrow"], p["borrow"]) if p else None
            row["prev_borrow_usd"] = p["borrow_usd"] if p else None
            row["prev_net_usd"] = p["borrow_usd"] - p["repay_usd"] if p else None
            row["borrow_change"] = change - 1.0 if change is not None else None
        out.append(row)

    field = SORT_FIELDS[sort_by]

    def key(row: dict[str, Any]) -> tuple[float, float]:
        v = row[field]
        if v is None:
            all_borrow = sort_by == "ratio" and row["borrow_usd"] > 0  # nothing repaid: an infinite ratio
            v = math.inf if all_borrow else -math.inf
        return v, row["borrow_usd"]

    return sorted(out, key=key, reverse=True)
