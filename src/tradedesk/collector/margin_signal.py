"""Live scanner of Binance margin borrow events into `margin_signal_event` (card IDEA-20261227-savage-margin-shorts,
item 4). Read-only: it records what a margin short of the alt would have returned; it never places an order.

Each tick (default 10 min):

1. Detect. The newest stored `margin_borrow_snapshot` (written by the job margin_borrow) at most MAX_SNAPSHOT_AGE_S from
   the clock goes through `analytics/margin_borrow.signal_events`: alts with borrow : repay >= 3 and net borrow >= $100k
   over the trailing 24 h, one event per asset per 24 h. ``entry_ts`` is the tick that saw it (whole seconds). A snapshot
   stamped after the clock (skew, another writer) opens nothing. No request.
2. Resolve. For every event not ``done``: the open of the Binance spot ``<asset>/USDT`` 1m bar of the first minute that
   begins AFTER ``entry_ts`` (the entry minute: a price that exists only after the decision, so the open of the tick's
   own minute, up to 59 s before it, is never used), then at the entry minute + 1 / 3 / 7 days once that minute has
   begun (`core` ccxt via ``Exchanges._call``: rate limit, retries, health). ``ret_*`` = short result after a 0.07 %
   taker fee per side (`short_net_return`).

Borrow interest is not in ``ret_*``: there is no live source of Binance margin borrow rates (the CoinGlass rows are a
frozen paid snapshot), and every row says so in ``missing`` (``borrow_cost``). A price is given up (its reason goes to
``missing``, no more requests) when the venue says the symbol does not exist (``data_unavailable``: no USDT pair), when
no 1m bar opens within PRICE_WINDOW_MS after the minute, or when it still fails GIVE_UP_MS after the minute; any other
failure is logged and retried on the next tick. A stored row another writer broke (an ``entry_ts`` that is not a whole
second at or before the clock, a non-positive ``entry_px``, a non-integer ``snapshot_ts``) is logged and left out; a
failed detection is logged too: neither stops the other events' prices. Off by default:
TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED=1.

No Telegram post: no collector posts to the agents' topic (only the alerts engine posts, to the market-alerts topic), so
the events are read through the tool `margin_borrow_events`.
"""

from __future__ import annotations

import json
import logging
import math
from typing import TYPE_CHECKING, Any

from ..analytics.hl_oi_cap import HOUR_S
from ..analytics.margin_borrow import SIGNAL_HORIZONS_DAYS, bar_open_at, short_net_return, signal_events
from ..core.errors import ProviderError

if TYPE_CHECKING:
    from ..runtime import Runtime

log = logging.getLogger("tradedesk.collector")

PRICE_VENUE = "binance"  # ccxt id of Binance spot
QUOTE = "USDT"
MINUTE_MS = 60_000
DAY_MS = 86_400_000
MAX_SNAPSHOT_AGE_S = 2 * HOUR_S  # an older newest snapshot (margin_borrow job stopped) opens no event: the entry would be late
PRICE_WINDOW_MS = 5 * MINUTE_MS  # the 1m bar must open within 5 min after the minute (Binance lists every minute)
PRICE_BARS = 5  # bars asked per price: the whole window
GIVE_UP_MS = 2 * DAY_MS
BORROW_COST_MISSING = (
    "no live source of Binance margin borrow rates (the CoinGlass rows are a frozen paid snapshot): ret_* are after taker fees only"
)


def _missing(cell: Any) -> dict[str, str]:
    """The row's `missing` JSON as {field: reason}; anything else (another writer's text) as {}."""
    try:
        v = json.loads(cell) if isinstance(cell, str) else None
    except (ValueError, RecursionError):
        v = None
    return {str(k): x for k, x in v.items() if isinstance(x, str)} if isinstance(v, dict) else {}


async def _price(rt: "Runtime", symbol: str, target_ms: int, now_ms: int) -> tuple[int, float] | str | None:
    """``(bar open ms, open)``; a reason (str) to give the price up; or None to try again on a later tick."""
    if now_ms < target_ms:
        return None
    try:
        bars = (await rt.exchanges.ohlcv(PRICE_VENUE, symbol, "1m", PRICE_BARS, since_ms=target_ms)).data
    except ProviderError as e:
        why = f"{e.provider} {e.reason}: {e.detail}"[:200]
        if e.reason == "data_unavailable" or now_ms >= target_ms + GIVE_UP_MS:
            return why
        log.warning("margin_signal: %s price at %d not fetched (retried on the next tick): %s", symbol, target_ms, why)
        return None
    hit = bar_open_at(bars, target_ms, PRICE_WINDOW_MS)
    if hit is not None:
        return hit
    if now_ms >= target_ms + PRICE_WINDOW_MS:
        return f"no Binance {symbol} 1m bar opened within {PRICE_WINDOW_MS // MINUTE_MS} min after the minute"
    return None


def entry_minute_ms(entry_ts: Any, now_ts: int) -> int:
    """Open (ms) of the first 1m bar that begins after ``entry_ts`` (unix s, truncated: the decision may be up to 1 s
    later, so even a tick exactly on a minute enters at the next one). ValueError for a stored value that is not a whole
    second in (0, now_ts] (another writer's text, a REAL such as -inf / 1e300 / a fraction, a time after the clock)."""
    if not isinstance(entry_ts, int) or isinstance(entry_ts, bool) or not 0 < entry_ts <= now_ts:
        raise ValueError(f"entry_ts {entry_ts!r} is not a whole unix second at or before the clock")
    return (entry_ts // 60 + 1) * MINUTE_MS


def _stored_px(v: Any) -> float | None:
    """A stored entry_px: None (not fetched) or a positive finite number; ValueError for anything else."""
    if v is None:
        return None
    if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
        return float(v)
    raise ValueError(f"entry_px {v!r} is not a positive finite price")


async def _detect(rt: "Runtime", now_ts: int) -> int:
    assert rt.store is not None
    rows = await rt.store.margin_borrow_near(now_ts, MAX_SNAPSHOT_AGE_S)
    if not rows:
        return 0
    ts = rows[0]["ts"]
    if not isinstance(ts, int) or isinstance(ts, bool):
        log.warning("margin_signal: newest snapshot ts %r is not a whole second: no event from it", ts)
        return 0
    if ts > now_ts:  # an entry before the data it rests on: never (clock skew or another writer)
        log.warning("margin_signal: newest snapshot %d is %d s after the clock: no event from it", ts, ts - now_ts)
        return 0
    last, bad = await rt.store.margin_signal_last_ts(now_ts)
    if bad:
        log.warning("margin_signal: %d stored event(s) with a non-integer or future snapshot_ts left out of the 24 h dedup", bad)
    events = signal_events(rows, ts, last)
    if not events:
        return 0
    written = await rt.store.insert_margin_signal_events(ts, now_ts, events, json.dumps({"borrow_cost": BORROW_COST_MISSING}))
    if written:
        shown = ", ".join(f"{e['asset']} net ${e['net_usd']:,.0f}" for e in events[:10])
        log.info("margin_signal: snapshot %d, %d new event(s): %s", ts, written, shown)
    return written


async def _resolve_one(rt: "Runtime", ev: dict[str, Any], now_ts: int) -> bool:
    """Fetch what is due for one event and store it; True when something new was stored. ValueError for a row another
    writer broke (nothing fetched for it)."""
    assert rt.store is not None
    now_ms = now_ts * 1000
    entry_ms = entry_minute_ms(ev["entry_ts"], now_ts)
    entry_px = _stored_px(ev.get("entry_px"))
    missing = _missing(ev.get("missing"))
    before = dict(missing)
    symbol = f"{ev['asset']}/{QUOTE}"
    values: dict[str, Any] = {}
    if entry_px is None and "entry_px" not in missing:
        got = await _price(rt, symbol, entry_ms, now_ms)
        if isinstance(got, tuple):
            values["entry_px_ts"], values["entry_px"] = got[0] // 1000, got[1]
            entry_px = got[1]
        elif isinstance(got, str):
            missing["entry_px"] = got
    cols = [f"px_{h}d" for h in SIGNAL_HORIZONS_DAYS]
    if entry_px is None and "entry_px" in missing:
        for col in cols:
            missing.setdefault(col, "no entry price")
    elif entry_px is not None:
        for h, col in zip(SIGNAL_HORIZONS_DAYS, cols, strict=True):
            if ev.get(col) is not None or col in missing:
                continue
            got = await _price(rt, symbol, entry_ms + h * DAY_MS, now_ms)
            if isinstance(got, tuple):
                values[col], values[f"ret_{h}d"] = got[1], short_net_return(entry_px, got[1])
            elif isinstance(got, str):
                missing[col] = got
    if not values and missing == before:
        return False
    filled = {**ev, **values}
    done = all(filled.get(c) is not None or c in missing for c in ("entry_px", *cols))
    await rt.store.update_margin_signal(ev["asset"], ev["snapshot_ts"], values, json.dumps(missing), done)
    return True


async def collect_margin_signal(rt: "Runtime") -> int:
    """Collector job. Returns new events + events that got a new price or a given-up reason (0 in a quiet tick)."""
    if rt.store is None:
        log.warning("margin_signal: no SQLite store (set TRADEDESK_DB_PATH), nothing recorded")
        return 0
    await rt.store.init()
    now_ts = int(rt.now().timestamp())
    try:
        written = await _detect(rt, now_ts)
    except Exception as e:  # noqa: BLE001 - a failed detection (a broken stored row, a store error) must not stop the prices
        log.warning("margin_signal: detection failed (the pending events are still priced): %s: %s", type(e).__name__, e)
        written = 0
    for ev in await rt.store.margin_signal_pending():
        try:
            written += await _resolve_one(rt, ev, now_ts)
        except (TypeError, ValueError, ArithmeticError) as e:  # a row another writer broke must not block the others
            log.warning("margin_signal: event %r / %r skipped: %s: %s", ev.get("asset"), ev.get("snapshot_ts"), type(e).__name__, e)
    return written
