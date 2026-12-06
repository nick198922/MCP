"""Summary over the locally-stored liquidation feed."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..analytics.liquidation_feed import (
    JOURNAL_EXCHANGE,
    coverage_note,
    empty_window_note,
    journal_exchanges,
    link_coverage,
    link_down,
)
from ..analytics.liquidation_rows import (
    BINANCE_VENUE,
    binance_coinm_note,
    binance_understated,
    binance_understated_note,
    correct_binance_coinm,
)
from ..core.envelope import Builder
from ..runtime import Runtime
from ._util import READ_ONLY, STORE_ERRORS, first_nonfinite, r, store_failed, store_num, store_ready


def register(server: MCPServer, rt: Runtime) -> None:
    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Rolling liquidation summary over the local store. Needs the liquidations collector "
            "running (TRADEDESK_COLLECT_LIQUIDATIONS_ENABLED=1). `window_minutes` picks the "
            "trailing window; `venue` / `symbol` optionally narrow it. "
            "Side convention follows the taker in the force-order: 'sell' = long got liquidated "
            "(downside flush), 'buy' = short got liquidated (upside squeeze). Reports total USD "
            "notional, longs/shorts USD split, imbalance (buy − sell)/total, top-N by notional, "
            "and a per-symbol breakdown. Venues: Binance USD-M, Bybit, OKX (TRADEDESK_COLLECT_LIQUIDATIONS_VENUES). "
            "Binance undercounts: its stream sends at most the latest liquidation per symbol each second, so cascades "
            "are understated (a lower bound, not the full volume); its qty is the order's filled quantity (`z`). "
            "Binance rows written by the old parser (before its 2026-11-28 fix was deployed) hold only the last fill "
            "(`l`): qty and USD "
            "understated several times, USD imbalance biased toward shorts; a warning says when the window has such "
            "rows (they cannot be corrected). The Binance stream also carries COIN-M inverse contracts (symbols "
            "*USD_PERP / *USD_YYMMDD, stored under venue 'binanceusdm'): their size is in contracts of 100 USD (BTC) or "
            "10 USD (others), converted to coins and USD; COIN-M rows stored before the 2026-12-05 fix (USD = contracts "
            "x price) are corrected at read time with a warning. "
            "An empty window is ok=true with count 0 plus last_stored_ts (newest stored row of the venue filter, any "
            "symbol) and last_link_hour_ts (start of the newest UTC hour the collector's connection journal shows the "
            "stream connected; null without one); a warning says when the feed looks stale (no row for over 6 h, the "
            "longest venue-wide gap seen being 2.8 h on Bybit as measured 2026-12-05, or no open link for 2 h, which "
            "also flags the uncovered part of a window that holds an older row of the venue); rows alone cannot tell a "
            "quiet market from a stopped collector. It also has link_coverage: per collector exchange in the venue filter "
            "(all three without one; journal names, 'binance' = venue 'binanceusdm'), seconds of the window the journal "
            "shows connected / not connected (checked_s, connected_s, not_connected_s, connected_fraction), unknown_s "
            "(before the exchange's journal starts, incl. the part of its first hour before its connected seconds, or no "
            "journal: unknown, not down), pending_s (the newest 15 min, not journaled yet) and down_run_h / "
            "down_run_from_ts (the longest run of whole checked UTC hours each under 30 min connected). A warning names "
            "each exchange with at least 1 h and 20 % of the checked span not connected, or with 2 or more such hours in "
            "a row (on a working collector, 2026-11-12..12-05, the worst was 1,811 s in 2 h, 17 % of 6 h, 10 % of 24 h, "
            "and no hour under 30 min). Latency and limits: the 2-hours-in-a-row rule names a permanent stop of one exchange "
            "1.75-2.75 h after it and needs a window of at least 2 h 15 min; the 1 h / 20 % rule can name it earlier "
            "(from about 1.25 h) and works in windows from 75 min; an ended outage is always named by the 2-hour rule when "
            "it lasted over about 2 h inside the window, and can be from about 1 h, depending on how it falls on the UTC "
            "hours; a window under 75 min has neither rule, only the 2 h no-link "
            "note when every exchange in the filter is down; the 15 min lag assumes collector windows up to 15 min; "
            "without a venue filter all three exchanges are checked, so one switched off in "
            "TRADEDESK_COLLECT_LIQUIDATIONS_VENUES is reported as not connected. not_connected_s is a lower bound "
            "(hourly journal), and no warning does not prove the collector is alive. Nothing "
            "stored at all for the venue filter is ok=false (nothing collected; an unknown venue id is named as such). "
            "Bybit covers only the configured symbols (default "
            "BTC/ETH/SOL USDT perps); OKX says its channel is not the total of its liquidations. Prices: Binance "
            "average fill, Bybit bankruptcy price, OKX liquidation mark price. "
            "Units: notionals in USD (each liquidation at its own price); imbalance a fraction from -1 to 1; ts in "
            "Unix seconds (UTC); qty in base-asset coins (OKX and Binance COIN-M contracts converted). "
            "When to pick it: the last minutes up to 24 hours (window_minutes <= 1440) with each liquidation's own USD; "
            "for days to months of daily / hourly history (Coinalyze, Binance / Bybit, USD approximated from the close) "
            "use liquidations_history."
        ),
    )
    async def liquidations_summary(
        window_minutes: Annotated[int, Field(ge=1, le=1440, description="Trailing window in minutes.")] = 60,
        venue: Annotated[str | None, Field(description="Optional venue filter: 'binanceusdm', 'bybit' or 'okx'.")] = None,
        symbol: Annotated[str | None, Field(description="Optional symbol filter, exact match (e.g. 'BTCUSDT').")] = None,
        top_n: Annotated[
            int,
            Field(ge=1, le=50, description="Largest single liquidations to list by USD notional; per-symbol rows are capped at 2x this."),
        ] = 10,
    ) -> dict[str, Any]:
        b = Builder()
        if not await store_ready(b, rt, "liquidations"):
            return b.build(None, ok=False)
        now_ts = int(rt.now().timestamp())
        since_ts = now_ts - window_minutes * 60
        try:
            rows = await rt.store.liquidations_in_window(since_ts=since_ts, until_ts=now_ts, venue=venue, symbol=symbol)
        except STORE_ERRORS as e:
            return store_failed(b, e)
        # A qty / price / notional that is not a finite number (another writer: a string, a blob, inf) would raise in the
        # sums or rounding below (invariant 1): such a row is skipped with a warning, and a window of only such rows is
        # ok=false rather than "no liquidations".
        # A blob cell (venue / symbol / side) went out as is: an invalid UTF-8 one failed the whole reply, so it is skipped too.
        stored = len(rows)
        rows = [
            row
            for row in rows
            if all(store_num(row.get(k)) is not None for k in ("qty", "price", "notional_usd"))
            and not any(isinstance(v, (bytes, bytearray, memoryview)) for v in row.values())
        ]
        if len(rows) < stored:
            b.warn(
                f"{stored - len(rows)} stored liquidation rows with a non-numeric or non-finite qty, price or notional, "
                "or a blob cell, skipped"
            )
            if not rows:
                b.miss("liquidations", "store", "data_unavailable", f"all {stored} stored rows in the window are malformed")
                return b.build(None, ok=False)
        # Binance COIN-M rows stored in contracts before the 2026-12-05 parser fix: converted to coins / USD here.
        fix = correct_binance_coinm(rows)
        rows = fix.rows
        if fix.corrected or fix.dropped:
            b.warn(binance_coinm_note(fix.corrected, fix.dropped))
            if not rows:
                b.miss(
                    "liquidations",
                    "store",
                    "data_unavailable",
                    f"all {fix.dropped} rows in the window are COIN-M rows with an unknown contract size or a bad qty / price",
                )
                return b.build(None, ok=False)
        if not rows:
            return await _empty_window(b, rt, now_ts=now_ts, window_minutes=window_minutes, venue=venue, symbol=symbol)

        total = sum(row["notional_usd"] for row in rows)
        buys = sum(row["notional_usd"] for row in rows if row["side"] == "buy")
        sells = sum(row["notional_usd"] for row in rows if row["side"] == "sell")
        imbalance = (buys - sells) / total if total else None

        by_sym: dict[str, dict[str, Any]] = {}
        for row in rows:
            agg = by_sym.setdefault(row["symbol"], {"symbol": row["symbol"], "count": 0, "buy_usd": 0.0, "sell_usd": 0.0, "total_usd": 0.0})
            agg["count"] += 1
            agg["total_usd"] += row["notional_usd"]
            agg["buy_usd" if row["side"] == "buy" else "sell_usd"] += row["notional_usd"]
        per_symbol = sorted(by_sym.values(), key=lambda x: x["total_usd"], reverse=True)

        top = sorted(rows, key=lambda x: x["notional_usd"], reverse=True)[:top_n]
        if any("binance" in str(row.get("venue", "")) for row in rows):
            b.warn("Binance sends at most one liquidation per symbol per second: its figures are a lower bound in cascades")
        old = binance_understated(rows)
        if old:
            b.warn(binance_understated_note(old, sum(1 for row in rows if row.get("venue") == BINANCE_VENUE)))
        if any(row.get("venue") == "okx" for row in rows):
            b.warn("OKX's liquidation channel is not the total of its liquidations (OKX docs): its figures are a lower bound")

        data = {
            "window_minutes": window_minutes,
            "venue": venue,
            "symbol": symbol,
            "count": len(rows),
            "total_notional_usd": r(total, 0),
            "buy_notional_usd": r(buys, 0),
            "sell_notional_usd": r(sells, 0),
            "imbalance": r(imbalance, 4) if imbalance is not None else None,
            "per_symbol": [
                {
                    "symbol": s["symbol"],
                    "count": s["count"],
                    "total_usd": r(s["total_usd"], 0),
                    "buy_usd": r(s["buy_usd"], 0),
                    "sell_usd": r(s["sell_usd"], 0),
                }
                for s in per_symbol[: top_n * 2]
            ],
            "top": [
                {
                    "ts": t["ts"],
                    "venue": t["venue"],
                    "symbol": t["symbol"],
                    "side": t["side"],
                    "qty": r(t["qty"], 6),
                    "price": r(t["price"], 6),
                    "notional_usd": r(t["notional_usd"], 0),
                }
                for t in top
            ],
        }
        # Finite notionals near the float limit (another writer, e.g. 1e308) sum to inf: ok=false instead of Infinity / NaN.
        # Only the sums are checked: first_nonfinite reads a string such as a symbol "INF" as a number.
        sums = [total, buys, sells, *(s[k] for s in per_symbol for k in ("total_usd", "buy_usd", "sell_usd"))]
        if first_nonfinite(sums) is not None:
            b.miss("liquidations", "store", "data_unavailable", "stored notionals are too large to sum (overflow to inf / NaN)")
            return b.build(None, ok=False)
        return b.build(data)


async def _empty_window(
    b: Builder, rt: Runtime, *, now_ts: int, window_minutes: int, venue: str | None, symbol: str | None
) -> dict[str, Any]:
    """A window without rows: ok=false when nothing at all is stored for the venue filter (any symbol), else ok=true with
    count 0, the newest stored row's ts, the journal's newest connected hour, its coverage of the window per collector
    exchange and, when the feed looks stale or a material part of the window had no open link, a warning
    (analytics.liquidation_feed). A failing extra read goes to `missing` with a warning, never raised (invariant 1)."""
    assert rt.store is not None
    data: dict[str, Any] = {
        "window_minutes": window_minutes,
        "venue": venue,
        "symbol": symbol,
        "count": 0,
        "total_notional_usd": 0.0,
        "buy_notional_usd": 0.0,
        "sell_notional_usd": 0.0,
        "imbalance": None,
        "per_symbol": [],
        "top": [],
        "last_stored_ts": None,
        "last_link_hour_ts": None,
        "link_coverage": None,
    }
    scope = f"venue '{venue}'" if venue else "any venue"
    try:
        last = store_num(await rt.store.liquidations_last_ts(until_ts=now_ts, venue=venue))
    except STORE_ERRORS as e:
        b.miss("last_stored_ts", "tradedesk", "backend_error", f"{type(e).__name__}: {e}")
        b.warn(
            "The window is empty and the newest stored liquidation could not be read: a quiet market and a stopped "
            "collector cannot be told apart here"
        )
        return b.build(data, ok=True)
    if last is None:
        if venue and venue not in JOURNAL_EXCHANGE:
            # e.g. 'binance' (the collector job's name) or 'Bybit': the filter is exact, so nothing matches.
            detail = f"unknown venue '{venue}': nothing stored under it; stored venues are {', '.join(JOURNAL_EXCHANGE)}"
        else:
            detail = f"no liquidation row stored for {scope} (any symbol): nothing collected; collector off or never ran"
        b.miss("liquidations", "store", "data_unavailable", detail)
        return b.build(None, ok=False)
    data["last_stored_ts"] = int(last)
    link: int | None = None
    try:
        hour = store_num(await rt.store.liquidation_stream_last_hour(until_ts=now_ts, exchanges=journal_exchanges(venue)))
        link = int(hour) if hour is not None else None
    except STORE_ERRORS as e:
        b.miss("last_link_hour_ts", "tradedesk", "backend_error", f"{type(e).__name__}: {e}")
        b.warn(
            "The collector's connection journal (liquidation_stream_hour) could not be read: any staleness note rests on stored rows alone"
        )
    data["last_link_hour_ts"] = link
    note = empty_window_note(now_ts=now_ts, window_s=window_minutes * 60, last_row_ts=int(last), link_hour_ts=link, scope=scope)
    if note:
        b.warn(note)
    # Coverage of the whole window per collector exchange: the newest connected hour above says nothing about the rest of
    # it, and with no venue filter one live exchange would hide a dead one.
    in_scope = journal_exchanges(venue)
    exchanges = tuple(JOURNAL_EXCHANGE.values()) if in_scope is None else in_scope
    try:
        journal = await rt.store.liquidation_stream_window(since_ts=now_ts - window_minutes * 60, until_ts=now_ts, exchanges=exchanges)
    except STORE_ERRORS as e:
        b.miss("link_coverage", "tradedesk", "backend_error", f"{type(e).__name__}: {e}")
        b.warn(
            "The collector's connection journal over the window (liquidation_stream_hour) could not be read: whether the "
            "stream was connected through the empty window is unknown"
        )
        return b.build(data, ok=True)
    cov = link_coverage(
        now_ts=now_ts, window_s=window_minutes * 60, exchanges=exchanges, first_hour=journal["first"], hours=journal["hours"]
    )
    data["link_coverage"] = cov
    # A stopped collector is already named by the note above for every exchange in scope (its newest open hour is the
    # newest of them all): the coverage warning would repeat it.
    if not link_down(now_ts=now_ts, last_row_ts=int(last), link_hour_ts=link):
        gap = coverage_note(cov)
        if gap:
            b.warn(gap)
    return b.build(data, ok=True)
