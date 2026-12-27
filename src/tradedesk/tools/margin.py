"""Binance margin borrow / repay flows (live snapshot, compared with the collector's history) and the live scanner's
stored events with the short's later result (collector/margin_signal.py)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..analytics.margin_borrow import (
    HIDDEN,
    SIGNAL_DEDUP_HOURS,
    SIGNAL_HORIZONS_DAYS,
    SIGNAL_MIN_NET_USD,
    SIGNAL_MIN_RATIO,
    SIGNAL_STRONG_NET_USD,
    SIGNAL_TAKER_FEE,
    parse_snapshot,
    scan,
    usd_volumes,
)
from ..core.envelope import Builder
from ..runtime import Runtime
from ._util import READ_ONLY, STORE_ERRORS, drop_corrupt_rows, r, reject_nonfinite, store_failed, store_num, store_ready

PROVIDER = "binance_spot:web"
STALE_MINUTES = 30  # Binance recomputes every 5 min
MAX_TOLERANCE_S = 3600
ROUNDING = {"borrow_repay_ratio": 3, "borrow_to_volume": 4, "borrow_change": 4}  # every other number: whole USD
EVENT_PRICES = ("entry_px", "px_1d", "px_3d", "px_7d")
EVENT_RETURNS = tuple(f"ret_{h}d" for h in SIGNAL_HORIZONS_DAYS)


def _iso(ts: Any) -> str | None:
    """Unix seconds as ISO UTC; None for a value no datetime holds (another writer's garbage)."""
    try:
        return datetime.fromtimestamp(int(ts), UTC).isoformat()
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def _event_missing(cell: Any) -> dict[str, str]:
    """The stored `missing` JSON as {field: reason}; anything else as {}."""
    try:
        v = json.loads(cell) if isinstance(cell, str) else None
    except (ValueError, RecursionError):
        v = None
    return {str(k)[:40]: x[:300] for k, x in v.items() if isinstance(x, str)} if isinstance(v, dict) else {}


def _event_row(e: dict[str, Any]) -> dict[str, Any]:
    net = float(e["net_usd"])
    return {
        "asset": str(e["asset"]),
        "snapshot_time": _iso(e["snapshot_ts"]),
        "entry_time": _iso(e["entry_ts"]),
        "borrow_usd": r(e["borrow_usd"], 0),
        "repay_usd": r(e["repay_usd"], 0),
        "net_usd": r(net, 0),
        "borrow_repay_ratio": r(e["ratio"], 3),
        "strong": net >= SIGNAL_STRONG_NET_USD,
        **{k: store_num(e[k]) for k in EVENT_PRICES},
        **{k: r(e[k], 4) for k in EVENT_RETURNS},
        "done": e["done"] == 1,
        "missing": _event_missing(e["missing"]),
    }


async def _previous(b: Builder, rt: Runtime, ts: int, hours: int) -> tuple[int, dict[str, dict[str, Any]]] | None:
    """(ts, rows by asset) of the stored snapshot closest to ``hours`` before ``ts``, or None after recording `missing`."""
    if not await store_ready(b, rt, "the comparison with earlier snapshots"):
        return None
    try:
        rows = await rt.store.margin_borrow_near(ts - hours * 3600, min(MAX_TOLERANCE_S, hours * 1800))
    except STORE_ERRORS as e:
        b.miss("store", "tradedesk", "backend_error", f"{type(e).__name__}: {e}")
        return None
    values = ("borrow", "repay", "borrow_usd", "repay_usd")
    rows = drop_corrupt_rows(b, rows, "margin_borrow_snapshot", values, required=values, key="ts")
    if not rows:
        detail = f"no stored snapshot about {hours} h earlier (collector job margin_borrow, TRADEDESK_COLLECT_MARGIN_BORROW_ENABLED=1)"
        b.miss("previous_snapshot", "store", "data_unavailable", detail)
        return None
    return rows[0]["ts"], {row["asset"]: row for row in rows}


def register(server: MCPServer, rt: Runtime) -> None:
    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Binance margin borrowing by asset over the trailing 24 h, all margin users together: which coins are borrowed "
            "most, in USD, net of repayments and relative to spot volume. Gross FLOWS of the window, NOT outstanding loans: "
            "borrow and repay of the same size is turnover, not a position. Borrowing an alt is usually done to sell it, "
            "but also for transfers, hedges or arbitrage. Context, not a tested signal: no backtest and no verdict exist. "
            "Source: an undocumented endpoint of the Binance website (recomputed every 5 min), which can change or stop. "
            "Rows, largest first by `sort_by`: borrow_usd, repay_usd, net_usd = borrow - repay (USDT, Binance's conversion, "
            "whole dollars); borrow_repay_ratio = borrow / repay (null when nothing was repaid); volume_24h_usd = Binance "
            "spot volume of the pairs quoted in dollar tokens (a lower bound: BTC, BNB and fiat pairs are left out); "
            "borrow_to_volume = borrow_usd / volume_24h_usd as a decimal fraction (0.1 = 10 %; "
            "above 1 happens, 2026-12-07: DUSK 3.7, so not all borrowed coins are sold on Binance spot). When the collector has a "
            "snapshot about `compare_hours` earlier (compared_with: its time and real distance in hours): prev_borrow_usd, "
            "prev_net_usd and borrow_change, the fractional change of the borrow in coins (0.5 = +50 %), so the price move "
            "of the coin is not in it. Windows less than 24 h apart overlap. `calculation_time` is the end of the window "
            "(UTC); `assets_total` counts the listed assets, `matched` those left after the filters."
        ),
    )
    async def margin_borrow_scan(
        sort_by: Annotated[
            Literal["borrow", "net", "ratio", "volume_share"],
            Field(
                description=(
                    "Ranking, largest first: 'borrow' (USD), 'net' (borrow - repay, USD), 'ratio' (borrow / repay; nothing "
                    "repaid ranks first) or 'volume_share' (borrow / 24h spot volume; without a volume ranks last)."
                )
            ),
        ] = "borrow",
        min_borrow_usd: Annotated[
            float, Field(ge=0, description="Only assets with at least this much borrowed in the 24 h, USD.")
        ] = 100_000,
        hide_majors: Annotated[
            bool,
            Field(
                description=(
                    "Hide stablecoins, wrapped / staked majors, gold tokens and the majors BTC, ETH, BNB, SOL, XRP, DOGE, ADA, "
                    "TRX, so that the alts are left."
                )
            ),
        ] = True,
        compare_hours: Annotated[
            int, Field(ge=1, le=720, description="Compare with the stored snapshot about this many hours earlier (24 = the window before).")
        ] = 24,
        limit: Annotated[int, Field(ge=1, le=200, description="Max rows returned.")] = 20,
    ) -> dict[str, Any]:
        b = Builder()
        if (bad := reject_nonfinite(b, min_borrow_usd=min_borrow_usd)) is not None:
            return bad
        data, tickers = await asyncio.gather(
            b.guard("margin_borrow", PROVIDER, rt.binance_spot.margin_borrow_repay()),
            b.guard("volume_24h_usd", "ccxt:binance", rt.exchanges.tickers("binance")),
        )
        if data is None:
            return b.build(None, ok=False)
        ts, rows, dropped = parse_snapshot(data)
        if not rows:
            b.miss("margin_borrow", PROVIDER, "data_unavailable", "no usable coin row")
            return b.build(None, ok=False)
        b.warn(
            "Gross 24 h flows, not outstanding loans: equal borrow and repay is turnover, not a position. Borrowing may also be "
            "transfers, hedges or arbitrage. Context, not a tested signal (no history, no backtest)."
        )
        b.warn("Undocumented endpoint of the Binance website, not part of its API: it can change or start refusing at any time.")
        if dropped:
            b.warn(f"{dropped} malformed or repeated coin row(s) of the answer left out.")
        age_min = (rt.now().timestamp() - ts) / 60
        if not -10 <= age_min <= STALE_MINUTES:
            b.warn(f"calculation_time is {age_min:.0f} min old (normally about 5): Binance's statistics or our clock is off.")
        volumes = usd_volumes(tickers)
        if not volumes:
            if tickers is not None:
                b.miss("volume_24h_usd", "ccxt:binance", "data_unavailable", "no spot pair with a dollar volume")
            tail = " and 'volume_share' falls back to the order by borrow" if sort_by == "volume_share" else ""
            b.warn(f"No Binance spot volume: volume_24h_usd and borrow_to_volume are null{tail}.")
        prev = await _previous(b, rt, ts, compare_hours)
        if prev is None:
            b.warn("No comparison with an earlier snapshot (see missing); the live numbers are complete without it.")
        elif compare_hours < 24:
            b.warn(
                "compare_hours is below 24: the two 24 h windows overlap, so the change is the newest hours minus the hours that left the window."
            )
        found = scan(
            rows,
            sort_by=sort_by,
            min_borrow_usd=min_borrow_usd,
            hide_majors=hide_majors,
            volumes=volumes,
            previous=prev[1] if prev else None,
        )
        shown = [{k: v if k == "asset" else r(v, ROUNDING.get(k, 0)) for k, v in row.items()} for row in found[:limit]]
        compared = None
        if prev is not None:
            compared = {"calculation_time": datetime.fromtimestamp(prev[0], UTC).isoformat(), "hours_earlier": r((ts - prev[0]) / 3600, 2)}
        return b.build(
            {
                "calculation_time": datetime.fromtimestamp(ts, UTC).isoformat(),
                "age_minutes": r(age_min, 1),
                "window_hours": 24,
                "sort_by": sort_by,
                "assets_total": len(rows),
                "hidden_majors": sum(row["asset"] in HIDDEN for row in rows) if hide_majors else 0,
                "matched": len(found),
                "returned": len(shown),
                "compared_with": compared,
                "rows": shown,
            }
        )

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Events of the live margin-borrow scanner (collector job margin_signal, hourly snapshots of Binance margin "
            "borrowing since 2026-12-07) with the result a SHORT of the coin would have had. Rule: an alt (no majors or "
            f"stablecoins) whose trailing-24 h borrow is >= {SIGNAL_MIN_RATIO:g} x its repay and borrow - repay >= "
            f"${SIGNAL_MIN_NET_USD:,.0f}; strong = net >= ${SIGNAL_STRONG_NET_USD:,.0f}; at most one event per coin per "
            f"{SIGNAL_DEDUP_HOURS} h. This is a trader's (Savage) filter, NOT a tested signal: no backtest exists, the forward "
            "sample is small, there is no control group, and borrowing is also done for hedges, transfers and arbitrage. "
            "Prices: Binance spot <coin>/USDT 1m bar opens; entry at the open of the first minute that begins after the "
            "scanner saw the event (entry_time; never a price from before the decision), exits 1 / 3 / 7 days after that "
            "entry minute (null until due). ret_1d / ret_3d / ret_7d: short result as a decimal fraction of the entry notional "
            f"(0.02 = +2 %, positive = the price fell) after a {SIGNAL_TAKER_FEE:.2%} taker fee per side; margin borrow "
            "INTEREST IS NOT INCLUDED (no live rate source; alts can cost tens of % a year, ~0.1-0.4 % over 1-3 days), so "
            "real results are lower. `missing` per event names what is not and will not be filled and why. summary: count "
            "and mean of each ret over all matching events of the window (not only the returned rows), and n_given_up = "
            "events with an entry whose exit at that horizon was given up (delisting, halt): those are NOT in the mean, "
            "which biases it. Times UTC. Nothing here trades."
        ),
    )
    async def margin_borrow_events(
        days: Annotated[int, Field(ge=1, le=365, description="Events whose entry is within this many days back.")] = 30,
        asset: Annotated[
            str | None, Field(max_length=40, description="Only this Binance margin asset, e.g. 'GALA' (case-insensitive).")
        ] = None,
        strong_only: Annotated[bool, Field(description=f"Only events with net borrow >= ${SIGNAL_STRONG_NET_USD:,.0f}.")] = False,
        limit: Annotated[int, Field(ge=1, le=500, description="Max events returned, newest first.")] = 50,
    ) -> dict[str, Any]:
        b = Builder()
        if not await store_ready(b, rt, "the margin-borrow scanner events"):
            return b.build(None, ok=False)
        name = (asset.strip().upper() or None) if asset is not None else None
        since = int(rt.now().timestamp()) - days * 86_400
        try:
            rows = await rt.store.margin_signal_events(since, name)
        except STORE_ERRORS as e:
            return store_failed(b, e)
        rows = drop_corrupt_rows(
            b,
            rows,
            "margin_signal_event",
            ("ratio", "entry_px_ts", *EVENT_PRICES, *EVENT_RETURNS),
            required=("snapshot_ts", "entry_ts", "borrow_usd", "repay_usd", "net_usd"),
            key="snapshot_ts",
        )
        if strong_only:
            rows = [e for e in rows if float(e["net_usd"]) >= SIGNAL_STRONG_NET_USD]
        summary = {}
        traded = [_event_missing(e["missing"]) for e in rows if e["entry_px"] is not None]
        for h, k in zip(SIGNAL_HORIZONS_DAYS, EVENT_RETURNS, strict=True):
            vals = [float(e[k]) for e in rows if e[k] is not None]
            summary[f"{h}d"] = {
                "n": len(vals),
                "mean_ret": r(sum(vals) / len(vals), 4) if vals else None,
                "n_given_up": sum(f"px_{h}d" in m for m in traded),
            }
        given_up = {h: s["n_given_up"] for h, s in summary.items() if s["n_given_up"]}
        if given_up:
            shown = ", ".join(f"{h}: {n}" for h, n in given_up.items())
            b.warn(
                f"Exits given up after an entry ({shown}; delisting, trading halt, no bar) are left out of mean_ret. For a "
                "short such an exit is more likely a large win or a forced close of the loan than a neutral one, so the "
                "means are biased: see each event's `missing`."
            )
        b.warn(
            "A trader's filter, not a tested signal: no backtest, small forward sample, no control group of random alts "
            "(the forward verdict is card item 5, at >= 100 events). Means here are not an edge estimate."
        )
        b.warn(
            f"ret_* are after a {SIGNAL_TAKER_FEE:.2%} taker fee per side only: margin borrow interest is not included "
            "(no live Binance rate source), so a real short earns less."
        )
        if not rows:
            b.warn(
                "No scanner event in the window: no alt passed the rule, or the job margin_signal is off "
                "(TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED=1; it needs the margin_borrow job too)."
            )
        return b.build(
            {
                "rule": {
                    "min_borrow_repay_ratio": SIGNAL_MIN_RATIO,
                    "min_net_usd": SIGNAL_MIN_NET_USD,
                    "strong_net_usd": SIGNAL_STRONG_NET_USD,
                    "dedup_hours": SIGNAL_DEDUP_HOURS,
                    "taker_fee_per_side": SIGNAL_TAKER_FEE,
                },
                "days": days,
                "matched": len(rows),
                "returned": min(len(rows), limit),
                "summary": summary,
                "events": [_event_row(e) for e in rows[:limit]],
            }
        )
