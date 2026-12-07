"""Binance margin borrow / repay of the trailing 24 h: one snapshot per UTC hour of every margin asset.

One public request through the existing provider (`rt.binance_spot.margin_borrow_repay`, `core.http.Http`: rate limit,
retries, health) to the website's undocumented endpoint. It serves only the current rolling window, so the history exists
only as far as we snapshot it. Rows are built by `analytics/margin_borrow.parse_snapshot` into `margin_borrow_snapshot`.
Gross flows, not outstanding loans; nothing here trades and no signal was tested.

The key is Binance's ``calculationTime`` (``ts``), recomputed every 5 min and ~5 min behind the clock; ``fetched_ts`` is
the time the answer was in. The job ticks more often than hourly (default 10 min) and makes no request once the current
UTC hour has a snapshot, so an MCP restart or a failed attempt does not leave a hole. In the first minutes of an hour the
answer still belongs to the previous one: it is written only when that hour has none. A failed request, a changed shape,
no usable row or a ``calculationTime`` ahead of the clock writes nothing: the reason is logged and the job returns 0; it
never raises on a provider failure. Off by default: TRADEDESK_COLLECT_MARGIN_BORROW_ENABLED=1.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..analytics.hl_oi_cap import HOUR_S, hour_ts
from ..analytics.margin_borrow import parse_snapshot
from ..core.envelope import Builder
from .bad_rows import note_bad_rows

if TYPE_CHECKING:
    from ..runtime import Runtime

log = logging.getLogger("tradedesk.collector")

PROVIDER = "binance_spot:web"
MAX_AHEAD_S = 600  # a calculationTime further ahead of our clock is garbage and would fill an hour that has not come


async def collect_margin_borrow(rt: "Runtime") -> int:
    """Collector job. Returns the rows written (0: the hour is already stored, or the request failed and was logged)."""
    if rt.store is None:
        log.warning("margin_borrow: no SQLite store (set TRADEDESK_DB_PATH), nothing recorded")
        return 0
    await rt.store.init()
    hour = hour_ts(rt.now())
    if await rt.store.margin_borrow_has_hour(hour):
        return 0
    b = Builder()
    data = await b.guard("margin_borrow", PROVIDER, rt.binance_spot.margin_borrow_repay())
    now_ts = int(rt.now().timestamp())
    ts, rows, dropped = parse_snapshot(data) if data is not None else (0, [], 0)
    if data is not None and ts > now_ts + MAX_AHEAD_S:
        b.miss("margin_borrow", PROVIDER, "data_unavailable", f"calculationTime {ts} is ahead of the clock")
    elif data is not None and not rows:
        b.miss("margin_borrow", PROVIDER, "data_unavailable", "no usable coin row")
    if dropped:
        note_bad_rows(dropped)
        log.warning("margin_borrow: snapshot %d, %d malformed or repeated coin row(s) dropped", ts, dropped)
    if b.missing:
        why = "; ".join(f"{m.field}: {m.reason} {m.detail}".strip()[:200] for m in b.missing)
        log.warning("margin_borrow: hour %d not recorded (retried on the next tick): %s", hour, why)
        return 0
    if ts < hour and await rt.store.margin_borrow_has_hour(ts - ts % HOUR_S):
        return 0  # Binance has not recomputed since the hour began: the next tick gets this hour's snapshot
    written = await rt.store.insert_margin_borrow(ts, now_ts, rows)
    log.info("margin_borrow: snapshot %d, %d assets, %d written", ts, len(rows), written)
    return written
