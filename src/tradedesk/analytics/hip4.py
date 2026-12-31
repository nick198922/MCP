"""Hyperliquid HIP-4 outcome markets: pure parsing of ``outcomeMeta`` and outcome order books.

Encoding (official asset-ID page, checked 2026-11-26): ``encoding = 10 * outcome + side`` (side 0 or 1); spot coin
``#<encoding>``, token name ``+<encoding>``, asset id ``100_000_000 + encoding``. Recurring protocol series carry a
``description`` such as ``class:priceBinary|underlying:BTC|expiry:20261127-0600|targetPrice:60789|period:1d``
(settles YES iff the interpolated HyperCore mark at ``expiry`` is >= ``targetPrice``). Prices are fractions of the
1-unit payout (0.62 = 62 %). No I/O here.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

from .options import Smile
from .pm_gap import model_probability
from .pm_threshold import digital_above

OUTCOME_ASSET_OFFSET = 100_000_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000
YEAR_S = 365 * 86_400
MINUTE_MS = 60_000
# Outcome ids from outcomeMeta are untrusted: below 2**59, ``10 * outcome + 1`` stays inside a SQLite INTEGER.
MAX_OUTCOME = 2**59
SQLITE_INT_MAX = 2**63 - 1
# 05:50 UTC: the 1m candle of the underlying 10 min before the 06:00 UTC expiry of the recurring daily series.
CANDLE_OFFSET_MS = 5 * HOUR_MS + 50 * MINUTE_MS
# Extra wait after the candle's minute closes before it is read: the stored candle is never re-read (INSERT OR
# IGNORE), so a clock running ahead of Hyperliquid or a late aggregation must not freeze an unfinished candle.
CANDLE_SETTLE_MS = 90_000
_TICKER = re.compile(r"[A-Z0-9]{1,12}")  # `underlying` is untrusted text from outcomeMeta: a plain perp ticker only


def encoding(outcome: int, side: int) -> int:
    if side not in (0, 1):
        raise ValueError("side must be 0 or 1")
    if outcome < 0:
        raise ValueError("outcome must be >= 0")
    return 10 * outcome + side


def outcome_coin(outcome: int, side: int = 0) -> str:
    """Coin name for info requests (``l2Book``, ``candleSnapshot``, ``recentTrades``): ``#<encoding>``."""
    return f"#{encoding(outcome, side)}"


def outcome_asset_id(outcome: int, side: int = 0) -> int:
    """Integer asset id for exchange actions: ``100_000_000 + encoding``."""
    return OUTCOME_ASSET_OFFSET + encoding(outcome, side)


def decode_coin(coin: str) -> tuple[int, int] | None:
    """``#479480`` -> ``(47948, 0)``; anything else -> None."""
    if not isinstance(coin, str) or not coin.startswith("#") or not coin[1:].isdigit():
        return None
    enc = int(coin[1:])
    side = enc % 10
    if side not in (0, 1):
        return None
    return enc // 10, side


def parse_description(desc: Any) -> dict[str, str]:
    """``a:b|c:d:e`` -> ``{"a": "b", "c": "d:e"}`` (split on the first colon); a segment without a colon maps to ""."""
    out: dict[str, str] = {}
    if not isinstance(desc, str):
        return out
    for seg in desc.split("|"):
        if not seg:
            continue
        k, _, v = seg.partition(":")
        out[k.strip()] = v.strip()
    return out


def parse_stamp(s: Any) -> int | None:
    """``20261127-0600`` (UTC) -> epoch ms; malformed -> None."""
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.strptime(s, "%Y%m%d-%H%M").replace(tzinfo=UTC)
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def _num(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _outcome_id(x: Any) -> bool:
    """A usable outcome id: a plain int (not bool) in ``[0, MAX_OUTCOME)``."""
    return isinstance(x, int) and not isinstance(x, bool) and 0 <= x < MAX_OUTCOME


def recurring_series(meta: Any) -> list[dict[str, Any]]:
    """Protocol recurring outcomes (description has ``class:``) from an ``outcomeMeta`` answer, sorted by outcome id.

    Each row: outcome, cls, underlying, period, expiry_ms, target (priceBinary) or thresholds (priceBucket), coin_yes,
    coin_no. Deployer-venue (``template:*``) outcomes are not included, nor entries whose ``outcome`` is not an int in
    ``[0, 2**59)`` (a bool, a negative or a huge id would collide with a real series or overflow SQLite).
    """
    rows: list[dict[str, Any]] = []
    outs = meta.get("outcomes") if isinstance(meta, dict) else None
    for o in outs or []:
        if not isinstance(o, dict) or not _outcome_id(o.get("outcome")):
            continue
        d = parse_description(o.get("description"))
        if "class" not in d:
            continue
        th = [v for v in (_num(t) for t in d.get("priceThresholds", "").split(",") if t) if v is not None]
        rows.append(
            {
                "outcome": o["outcome"],
                "cls": d["class"],
                "underlying": d.get("underlying"),
                "period": d.get("period"),
                "expiry_ms": parse_stamp(d.get("expiry")),
                "target": _num(d.get("targetPrice")),
                "thresholds": th,
                "coin_yes": outcome_coin(o["outcome"], 0),
                "coin_no": outcome_coin(o["outcome"], 1),
            }
        )
    return sorted(rows, key=lambda r: r["outcome"])


def series_inventory(meta: Any) -> dict[str, int]:
    """Count of listed outcomes by kind: ``recurring:<class>:<underlying>:<period>`` or ``<venue>:<template name>``."""
    inv: dict[str, int] = {}
    outs = meta.get("outcomes") if isinstance(meta, dict) else None
    for o in outs or []:
        if not isinstance(o, dict):
            continue
        d = parse_description(o.get("description"))
        if "class" in d:
            key = f"recurring:{d['class']}:{d.get('underlying')}:{d.get('period')}"
        else:
            key = f"{o.get('venue', '-')}:{o.get('name', '?')}"
        inv[key] = inv.get(key, 0) + 1
    return dict(sorted(inv.items()))


def _levels(side: Any) -> list[tuple[float, float]]:
    out = []
    for lv in side or []:
        if not isinstance(lv, dict):
            continue
        px, sz = _num(lv.get("px")), _num(lv.get("sz"))
        if px is not None and sz is not None and math.isfinite(px) and math.isfinite(sz) and sz > 0:
            out.append((px, sz))
    return out


def book_summary(book: Any, band: float = 0.05) -> dict[str, Any]:
    """Descriptive summary of one ``l2Book`` answer for an outcome coin (prices are fractions of the 1-unit payout).

    ``depth_*_usd`` = sum(px * sz) over all returned levels; ``*_band_usd`` only over levels within ``band`` (0.05 =
    5 percentage points) of the mid. ``spread`` in price units (0.02 = 2 pp). Empty or one-sided book -> mid None.
    """
    lv = book.get("levels") if isinstance(book, dict) else None
    bids = _levels(lv[0]) if isinstance(lv, list) and len(lv) > 0 else []
    asks = _levels(lv[1]) if isinstance(lv, list) and len(lv) > 1 else []
    bb = max((p for p, _ in bids), default=None)
    ba = min((p for p, _ in asks), default=None)
    mid = (bb + ba) / 2 if bb is not None and ba is not None else None
    res: dict[str, Any] = {
        "time_ms": book.get("time") if isinstance(book, dict) else None,
        "n_bid_levels": len(bids),
        "n_ask_levels": len(asks),
        "best_bid": bb,
        "best_ask": ba,
        "mid": mid,
        "spread": (ba - bb) if mid is not None else None,
        "depth_bid_usd": sum(p * s for p, s in bids),
        "depth_ask_usd": sum(p * s for p, s in asks),
        "depth_bid_contracts": sum(s for _, s in bids),
        "depth_ask_contracts": sum(s for _, s in asks),
    }
    if mid is not None:
        res["bid_band_usd"] = sum(p * s for p, s in bids if p >= mid - band)
        res["ask_band_usd"] = sum(p * s for p, s in asks if p <= mid + band)
    else:
        res["bid_band_usd"] = res["ask_band_usd"] = None
    return res


def priced_in_window(times_ms: list[int], expiry_ms: int, lo_h: float = 6.0, hi_h: float = 1.0) -> bool:
    """True if any observation time falls in ``[expiry - lo_h hours, expiry - hi_h hours]``."""
    a, b = expiry_ms - lo_h * HOUR_MS, expiry_ms - hi_h * HOUR_MS
    return any(a <= t <= b for t in times_ms)


def daily_binaries(meta: Any, now_ms: int) -> list[dict[str, Any]]:
    """The listed recurring ``priceBinary`` series of period ``1d`` that have not expired at ``now_ms`` (rows of
    :func:`recurring_series`), with a positive finite target and a plain ticker as underlying; sorted by outcome id."""
    return [
        r
        for r in recurring_series(meta)
        if r["cls"] == "priceBinary"
        and r["period"] == "1d"
        and isinstance(r["underlying"], str)
        and _TICKER.fullmatch(r["underlying"])
        and r["expiry_ms"] is not None
        and r["expiry_ms"] > now_ms
        and r["target"] is not None
        and math.isfinite(r["target"])
        and r["target"] > 0
    ]


def top_levels(book: Any, n: int = 3) -> dict[str, list[list[float]]]:
    """The best ``n`` levels a side of an ``l2Book`` answer, best first: ``{"bids": [[px, sz], ...], "asks": [...]}``
    (px a fraction of the 1-unit payout, sz in contracts). Malformed or empty levels are left out."""
    lv = book.get("levels") if isinstance(book, dict) else None
    bids = _levels(lv[0]) if isinstance(lv, list) and len(lv) > 0 else []
    asks = _levels(lv[1]) if isinstance(lv, list) and len(lv) > 1 else []
    return {
        "bids": [[p, s] for p, s in sorted(bids, key=lambda x: -x[0])[:n]],
        "asks": [[p, s] for p, s in sorted(asks, key=lambda x: x[0])[:n]],
    }


def deribit_digital(smile: Smile, strike: float, now_s: int, expiry_s: int) -> dict[str, Any] | None:
    """Risk-neutral P(S > strike at ``expiry_s``) from a Deribit smile, computed as ``polymarket_options_gap`` does:
    ``pm_gap.model_probability(kind="above")``, Breeden-Litzenberger with the smile slope (N(d2) - vega * dIV/dK) on
    the smile's forward and IV curve (linear in log-moneyness, flat outside the quoted strikes) and the time to the
    HIP-4 expiry, not to the Deribit one. ``prob_flat`` is plain N(d2) at the strike IV (``pm_threshold.digital_above``),
    kept for comparison only: it ignores the skew slope (on the live 2026-12-31 smiles up to ~5 pp apart near the money).
    Returns ``{"prob", "prob_flat", "iv", "covered", "forward"}``; None when the expiry has passed or an input is not
    a positive finite number."""
    tau = (expiry_s - now_s) / YEAR_S
    fwd = float(smile.forward)
    if tau <= 0 or not math.isfinite(strike) or not strike > 0 or not math.isfinite(fwd) or not fwd > 0:
        return None
    m = model_probability(smile, "above", strike, now_s, expiry_s)
    if m is None or not math.isfinite(m["iv"]) or not math.isfinite(m["prob"]):
        return None
    return {
        "prob": m["prob"],
        "prob_flat": digital_above(fwd, strike, m["iv"], tau),
        "iv": m["iv"],
        "covered": m["covered"],
        "forward": fwd,
    }


def last_candle_open(now_ms: int, offset_ms: int = CANDLE_OFFSET_MS, settle_ms: int = CANDLE_SETTLE_MS) -> int:
    """Open time (ms) of the latest 1m candle at ``offset_ms`` after 00:00 UTC (05:50 by default) that is safe to read
    at ``now_ms``: today's once its minute is over plus ``settle_ms`` (90 s), otherwise yesterday's."""
    t = now_ms // DAY_MS * DAY_MS + offset_ms
    return t if t + MINUTE_MS + settle_ms <= now_ms else t - DAY_MS


def pick_candle(rows: Any, open_ms: int) -> dict[str, Any] | None:
    """The ``candleSnapshot`` row opening at ``open_ms`` as ``{open_ms, open, high, low, close, volume, trades}``;
    None when it is absent or its prices are not positive finite numbers."""
    for c in rows if isinstance(rows, list) else []:
        if not isinstance(c, dict) or c.get("t") != open_ms or isinstance(c.get("t"), bool):
            continue
        px = [_num(c.get(k)) for k in ("o", "h", "l", "c")]
        if any(p is None or not math.isfinite(p) or p <= 0 for p in px):
            return None
        v = _num(c.get("v"))
        n = c.get("n")
        return {
            "open_ms": open_ms,
            "open": px[0],
            "high": px[1],
            "low": px[2],
            "close": px[3],
            "volume": v if v is not None and math.isfinite(v) else None,
            "trades": n if isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= SQLITE_INT_MAX else None,
        }
    return None
