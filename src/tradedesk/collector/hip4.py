"""Hyperliquid HIP-4 recurring daily binaries: a snapshot of each listed priceBinary 1d series every 30 min.

Docs: docs/ideas/IDEA-20261029-hip4-btc-daily-binary-vs-deribit.md (step 1) and item 660 of the standing card. Public
``POST /info`` through the existing provider (`rt.hyperliquid`, `core.http.Http`: rate limit, retries, health) and the
Deribit option book through `rt.deribit`; no keys, nothing here trades. Per run:

* ``outcomeMeta`` -> the current series (`analytics/hip4.daily_binaries`: BTC, ETH, SOL, HYPE on 2026-12-31);
* for each series the Yes AND the No ``l2Book`` (the mirror was confirmed on one side only, review B of 2026-11-26),
  as best bid / ask, the 3 best levels a side and the sums within 5 pp of the mid (`analytics/hip4.book_summary`);
* ``metaAndAssetCtxs``: the perp mark of the underlying;
* where Deribit lists the currency (BTC, ETH) the risk-neutral digital on the series' target and expiry from the smile
  of the first Deribit expiry at or after it, computed as ``polymarket_options_gap`` does (Breeden-Litzenberger with
  the smile slope, `analytics/hip4.deribit_digital`; plain N(d2) kept beside it), with the Deribit fetch time; SOL and
  HYPE get the reason in ``missing`` instead;
* once a day the underlying's 1m candle of 05:50 UTC (table ``hip4_candle``), fetched by the first run at least 90 s
  after its minute closed.

A failed part (one book, the contexts, Deribit) is NULL in its row with the reason in ``missing``; a malformed answer
(wrong shapes, non-finite or out-of-range numbers) counts as a failed part, not as a crash. The row is written anyway
and the other series are not touched. Only a run whose ``outcomeMeta`` failed or was unusable (not a dict with an
``outcomes`` list) fails, so the scheduler shows it; an answer listing no current series (between the 06:00 UTC expiry
and the next listing) writes nothing and logs it at info; unexpired series all dropped as malformed (a format change
of ``description``) also write nothing but log a warning. Off by default: TRADEDESK_COLLECT_HIP4_ENABLED=1.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..analytics.hip4 import (
    SQLITE_INT_MAX,
    book_summary,
    daily_binaries,
    deribit_digital,
    last_candle_open,
    pick_candle,
    recurring_series,
    top_levels,
)
from ..analytics.options import Smile, build_chain, build_smile, group_by_expiry
from ..analytics.pm_gap import pick_expiry
from ..core.envelope import Fetched
from ..core.errors import ProviderError

if TYPE_CHECKING:
    from ..runtime import Runtime

log = logging.getLogger("tradedesk.collector")

DERIBIT_CURRENCIES = ("BTC", "ETH")  # Deribit inverse option books; SOL and HYPE: HIP-4 book only
# What parsing an untrusted answer of the wrong shape raises (in the providers' parsers or here).
MALFORMED = (TypeError, KeyError, AttributeError, IndexError, ValueError, OverflowError)


def _malformed(source: str, e: Exception) -> str:
    return f"{source} malformed answer: {type(e).__name__}: {e}"[:200]


async def _fetch(call: Awaitable[Fetched], source: str) -> tuple[Fetched | None, str | None]:
    """(fetched, None), or (None, reason) on a ProviderError or a parse error of a malformed answer: the reason goes
    into the row's ``missing``."""
    try:
        return await call, None
    except ProviderError as e:
        return None, f"{e.provider} {e.reason}: {e.detail}"[:200]
    except MALFORMED as e:
        return None, _malformed(source, e)


def _finite(x: Any) -> float | None:
    """A finite number as float, else None (bools, strings, inf, NaN, ints too large for a float)."""
    if isinstance(x, bool) or not isinstance(x, int | float):
        return None
    try:
        v = float(x)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None


def _book(prefix: str, raw: Any, why: str | None, miss: dict[str, str]) -> dict[str, Any]:
    """The ``<prefix>_*`` columns of one outcome book; NULL with the reason in ``miss`` when it could not be read."""
    if not isinstance(raw, dict) or not isinstance(raw.get("levels"), list):
        miss[f"{prefix}_book"] = why or "hyperliquid data_unavailable: l2Book answer without levels"
        return {}
    s = book_summary(raw)
    t = s["time_ms"]
    return {
        f"{prefix}_time_ms": t if isinstance(t, int) and not isinstance(t, bool) and 0 <= t <= SQLITE_INT_MAX else None,
        f"{prefix}_bid": s["best_bid"],
        f"{prefix}_ask": s["best_ask"],
        f"{prefix}_bid_band_usd": _finite(s["bid_band_usd"]),
        f"{prefix}_ask_band_usd": _finite(s["ask_band_usd"]),
        f"{prefix}_levels": top_levels(raw, 3),
    }


class _Deribit:
    """Deribit option expiries of one currency, read once per run; smiles built on first use."""

    def __init__(self, by_exp: dict[datetime, list[Any]] | None, why: str | None, fetched_ts: int | None = None) -> None:
        self.by_exp, self.why, self.fetched_ts = by_exp, why, fetched_ts
        self.smiles: dict[datetime, Smile | None] = {}

    def columns(self, series: dict[str, Any], now_s: int, miss: dict[str, str]) -> dict[str, Any]:
        if self.by_exp is None:
            miss["deribit"] = self.why or "deribit data_unavailable"
            return {}
        expiry_s = series["expiry_ms"] // 1000
        exp = pick_expiry(self.by_exp, expiry_s)
        if exp is None:
            miss["deribit"] = "no Deribit expiry within 36 h at or after the HIP-4 expiry"
            return {}
        cols: dict[str, Any] = {"deribit_expiry": exp.isoformat(), "deribit_ts": self.fetched_ts}
        try:
            if exp not in self.smiles:
                self.smiles[exp] = build_smile(self.by_exp[exp])
            smile = self.smiles[exp]
            d = deribit_digital(smile, series["target"], now_s, expiry_s) if smile is not None else None
        except MALFORMED as e:
            miss["deribit"] = _malformed("deribit", e)
            return cols
        if d is None:
            miss["deribit"] = f"no usable smile for the Deribit expiry {exp.isoformat()}"
            return cols
        return cols | {
            "deribit_forward": d["forward"],
            "deribit_iv": d["iv"],
            "deribit_covered": int(d["covered"]),
            "deribit_prob": d["prob"],
            "deribit_prob_flat": d["prob_flat"],
        }


def _fetched_ts(f: Fetched) -> int | None:
    """Unix seconds of the provider read (``evidence.fetched_at``; a cache hit keeps the original time)."""
    try:
        return int(datetime.fromisoformat(f.evidence.fetched_at).timestamp())
    except MALFORMED:
        return None


async def _deribit(rt: "Runtime", currency: str, now: datetime) -> _Deribit:
    f, why = await _fetch(rt.deribit.book_summary(currency, "option"), "deribit")
    if f is None or not f.data:
        return _Deribit(None, why or "deribit data_unavailable: empty option book")
    try:
        by_exp = group_by_expiry(build_chain(f.data, now))
    except MALFORMED as e:
        return _Deribit(None, _malformed("deribit", e))
    return _Deribit(by_exp or None, None if by_exp else "deribit data_unavailable: no option with a forward", _fetched_ts(f))


def _log_skipped(meta: Any, kept: set[int], now_ms: int) -> None:
    """Name the listed, unexpired priceBinary 1d outcomes left out for a malformed underlying, expiry or target. At
    warning when none was kept: every current series dropped looks like a change of the ``description`` format, which
    would otherwise make the job return 0 every day in silence. Only expired outcomes listed is not logged here."""
    skipped = [
        r["outcome"]
        for r in recurring_series(meta)
        if r["cls"] == "priceBinary"
        and r["period"] == "1d"
        and r["outcome"] not in kept
        and (r["expiry_ms"] is None or r["expiry_ms"] > now_ms)
    ]
    if skipped:
        level = logging.INFO if kept else logging.WARNING
        log.log(level, "hip4: skipped priceBinary 1d outcomes with a malformed underlying, expiry or target: %s", skipped[:10])


async def _candles(rt: "Runtime", underlyings: list[str], now_ms: int) -> int:
    """Store each underlying's latest closed 05:50 UTC 1m candle once (a failure is logged and retried next run)."""
    assert rt.store is not None
    open_ms = last_candle_open(now_ms)
    written = 0
    for u in underlyings:
        if await rt.store.hip4_candle_has(u, open_ms):
            continue
        f, why = await _fetch(rt.hyperliquid.candles(u, "1m", open_ms, open_ms + 59_999), "hyperliquid candleSnapshot")
        candle = pick_candle(f.data if f is not None else None, open_ms)
        if candle is None:
            log.warning("hip4: %s 1m candle at %d not stored (retried next run): %s", u, open_ms, why or "no such candle in the answer")
            continue
        written += await rt.store.insert_hip4_candle(u, now_ms // 1000, candle)
    return written


async def collect_hip4(rt: "Runtime") -> int:
    """Collector job. Returns the snapshot rows written. Raises (the scheduler records it) only when ``outcomeMeta``
    failed or its answer is unusable; an answer without a current series (the window after the 06:00 UTC expiry)
    returns 0 with a log line. Every other failure is a ``missing`` entry of the affected rows."""
    if rt.store is None:
        log.warning("hip4: no SQLite store (set TRADEDESK_DB_PATH), nothing recorded")
        return 0
    await rt.store.init()
    now = rt.now()
    ts = int(now.timestamp())
    f, why = await _fetch(rt.hyperliquid.outcome_meta(), "hyperliquid outcomeMeta")
    meta = f.data if f is not None else None
    if not isinstance(meta, dict) or not isinstance(meta.get("outcomes"), list):
        raise RuntimeError(f"hip4: no current priceBinary 1d series ({why or 'outcomeMeta answer without an outcomes list'})")
    series = daily_binaries(meta, ts * 1000)
    _log_skipped(meta, {s["outcome"] for s in series}, ts * 1000)
    if not series:
        # Expected daily: between the 06:00 UTC expiry and the listing of the next series only expired ones are listed.
        log.info("hip4: outcomeMeta lists no current priceBinary 1d series at %d, nothing to record", ts)
        return 0
    f, ctx_why = await _fetch(rt.hyperliquid.asset_contexts(), "hyperliquid metaAndAssetCtxs")
    ctx = f.data if f is not None and isinstance(f.data, list) else []
    marks = {r["coin"]: _finite(r.get("mark_px")) for r in ctx if isinstance(r, dict) and isinstance(r.get("coin"), str)}
    deribit = {c: await _deribit(rt, c, now) for c in DERIBIT_CURRENCIES if any(s["underlying"] == c for s in series)}
    rows: list[dict[str, Any]] = []
    for s in series:
        miss: dict[str, str] = {}
        row: dict[str, Any] = {k: s[k] for k in ("outcome", "underlying", "expiry_ms", "target")}
        try:
            for prefix, coin in (("yes", s["coin_yes"]), ("no", s["coin_no"])):
                fb, bwhy = await _fetch(rt.hyperliquid.outcome_book(coin), "hyperliquid l2Book")
                row |= _book(prefix, fb.data if fb is not None else None, bwhy, miss)
            row["mark"] = marks.get(s["underlying"])
            if row["mark"] is None:
                miss["mark"] = ctx_why or f"metaAndAssetCtxs has no finite mark for {s['underlying']}"
            d = deribit.get(s["underlying"])
            if d is None:
                miss["deribit"] = f"no Deribit smile for {s['underlying']}: only the BTC and ETH option books are read"
            else:
                row |= d.columns(s, ts, miss)
        except Exception as e:  # noqa: BLE001 - last guard: one broken series keeps what it has, the others go on
            miss["row"] = f"series collection failed: {type(e).__name__}: {e}"[:200]
        row["missing"] = miss
        rows.append(row)
    written = await rt.store.insert_hip4_snapshot(ts, rows)
    partial = {f"{r['underlying']}.{k}": v for r in rows for k, v in r["missing"].items() if k != "deribit" or r["underlying"] in deribit}
    if partial:
        log.warning("hip4: partial snapshot at %d, missing: %s", ts, "; ".join(f"{k}: {v}" for k, v in list(partial.items())[:6]))
    try:
        await _candles(rt, sorted({s["underlying"] for s in series}), ts * 1000)
    except Exception as e:  # noqa: BLE001 - the snapshot is stored; the candle is asked again next run
        log.warning("hip4: 05:50 candle step failed: %s: %s", type(e).__name__, e)
    return written
