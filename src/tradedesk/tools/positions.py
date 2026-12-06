"""Portfolio positions + risk scenarios.

Positions are manually added rows in the local SQLite store (future work:
sync read-only from an exchange). The risk tool aggregates net greeks and
runs a canonical set of spot/vol/time scenarios on top of them.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..analytics.portfolio import aggregate_greeks, scenario_pnl, spot_basis
from ..core.envelope import Builder
from ..runtime import Runtime
from ._util import (
    READ_ONLY,
    STORE_ERRORS,
    clean_tags,
    drop_corrupt_rows,
    r,
    reject_bad_id,
    reject_bad_ts,
    reject_nonfinite,
    reject_nonfinite_result,
    store_failed,
    store_ready,
)

# Numeric columns of a stored position; another writer can leave a string, a blob or inf in any of them.
POSITION_NUMS = ("opened_ts", "closed_ts", "size", "entry", "mark", "delta", "gamma", "vega", "theta")

# d_spot_pct is a decimal fraction (0.05 = +5 %); d_vol_points is in IV percentage points (5.0 = IV +5 points, e.g.
# 50 % -> 55 %), because vega is USD per 1 vol point (analytics/options.py divides by 100). It used to be ±0.05, which
# shifted IV by only 0.05 points while the description promised ±5 (item 387).
DEFAULT_SCENARIOS: list[dict[str, float]] = [
    {"d_spot_pct": -0.10, "d_vol_points": 0.0},
    {"d_spot_pct": -0.05, "d_vol_points": 0.0},
    {"d_spot_pct": 0.00, "d_vol_points": 5.0},
    {"d_spot_pct": 0.00, "d_vol_points": -5.0},
    {"d_spot_pct": 0.05, "d_vol_points": 0.0},
    {"d_spot_pct": 0.10, "d_vol_points": 0.0},
    {"d_spot_pct": -0.10, "d_vol_points": 5.0},  # crash-with-vol-up (classic)
]


def register(server: MCPServer, rt: Runtime) -> None:
    @server.tool(
        annotations=READ_ONLY,  # writes to local store only
        description=(
            "Add a position to the local portfolio (manual). Per-contract greeks "
            "(delta/gamma/vega/theta) are optional but strongly recommended — without them the "
            "risk tool can't produce useful numbers. `side` = long/short; `size` is always > 0 and "
            "the sign comes from `side`. Greeks must be in a consistent set of units; Deribit's / our "
            "Black-76 convention, which positions_risk assumes: delta in coins (USD per $1 spot move), "
            "gamma = change of delta per $1 spot move, vega in USD per 1 vol point (1 percentage point "
            "of IV), theta in USD per calendar day."
        ),
    )
    async def positions_add(
        instrument: Annotated[str, Field(description="e.g. BTC-30OCT26-82000-C or BTC/USDT:USDT.")],
        kind: Annotated[Literal["option", "future", "perp", "spot"], Field(description="Instrument type of the position.")],
        side: Annotated[Literal["long", "short"], Field(description="Direction; sets the sign applied to size and greeks.")],
        size: Annotated[
            float,
            Field(gt=0, description="Number of contracts / coins, always > 0 (sign comes from side); greeks are multiplied by it."),
        ],
        entry: Annotated[float | None, Field(gt=0, description="Entry price in quote currency.")] = None,
        mark: Annotated[float | None, Field(gt=0, description="Latest mark (USD per contract/coin).")] = None,
        delta: Annotated[float | None, Field(description="Per-contract delta in coins (USD per $1 spot move).")] = None,
        gamma: Annotated[float | None, Field(description="Per-contract gamma: change of delta (coins) per 1 USD spot move.")] = None,
        vega: Annotated[float | None, Field(description="Per-contract vega (USD per 1 vol point, i.e. 1 percentage point of IV).")] = None,
        theta: Annotated[float | None, Field(description="Per-contract theta (USD per day).")] = None,
        tags: Annotated[list[str] | None, Field(description="Free-form tags for filtering.")] = None,
        note: Annotated[str | None, Field(description="Optional note.")] = None,
        opened_ts: Annotated[int | None, Field(description="Open timestamp (unix seconds). Default: now.")] = None,
    ) -> dict[str, Any]:
        b = Builder()
        # "inf" / "1e400" pass the float schema and were stored as inf (Infinity in every later read); opened_ts = 10**20
        # overflowed the SQLite INTEGER binding and raised out of the tool.
        nums = {"size": size, "entry": entry, "mark": mark, "delta": delta, "gamma": gamma, "vega": vega, "theta": theta}
        if (bad := reject_nonfinite(b, **nums) or reject_bad_ts(b, "opened_ts", opened_ts)) is not None:
            return bad
        if not await store_ready(b, rt, "positions"):
            return b.build(None, ok=False)
        try:
            ts = int(opened_ts) if opened_ts is not None else int(rt.now().timestamp())
            pid = await rt.store.position_insert(
                opened_ts=ts,
                instrument=instrument,
                kind=kind,
                side=side,
                size=size,
                entry=entry,
                mark=mark,
                delta=delta,
                gamma=gamma,
                vega=vega,
                theta=theta,
                tags=tags,
                note=note,
            )
            return b.build({"id": pid, "instrument": instrument, "side": side, "size": size, "kind": kind})
        except STORE_ERRORS as e:
            return store_failed(b, e)

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "List tracked positions, newest-first (by opened_ts). Filter by status (open / closed), instrument "
            "(exact match) or tag (one whole stored tag, not a substring; ASCII letters case-insensitive, other "
            "characters exact, so non-ASCII tags such as Cyrillic match and `%` / `_` are literal characters). "
            "Rows are the manually added positions of the local store (positions_add), not synced from an exchange. "
            "Units as stored: opened_ts / closed_ts in Unix seconds (UTC); size in contracts or coins (always > 0, the "
            "sign is `side`); entry in quote currency; mark in USD per contract / coin; per-contract greeks in the units "
            "they were entered with, not converted or checked (Deribit / our Black-76 convention, which positions_risk "
            "assumes: delta in coins, i.e. USD per $1 spot move; gamma = change of delta per $1 spot move; vega in USD "
            "per 1 vol point; theta in USD per calendar day). For net greeks and scenario PnL use positions_risk."
        ),
    )
    async def positions_list(
        status: Annotated[Literal["open", "closed"] | None, Field(description="Optional status filter.")] = None,
        instrument: Annotated[str | None, Field(description="Optional exact instrument filter.")] = None,
        tag: Annotated[str | None, Field(description="Optional single-tag filter.")] = None,
        limit: Annotated[int, Field(ge=1, le=1000, description="Maximum number of positions to return, newest first (1-1000).")] = 200,
    ) -> dict[str, Any]:
        b = Builder()
        if not await store_ready(b, rt, "positions"):
            return b.build(None, ok=False)
        try:
            rows = await rt.store.positions_list(status=status, instrument=instrument, tag=tag, limit=limit)
            stored = len(rows)
            rows = drop_corrupt_rows(b, rows, "position", POSITION_NUMS, required=("size",))
            # NaN / Infinity in the stored tags JSON (another writer, e.g. "[NaN]") came back as NaN / Infinity (item 296);
            # a deeply nested or non-list tags value failed the reply or broke the list-of-strings shape (item 352).
            rows, nonfinite, fixed = clean_tags(rows)
            if nonfinite:
                b.warn(f"{len(nonfinite)} stored position rows skipped: NaN / Infinity in tags; id {nonfinite[:10]}")
            if fixed:
                b.warn(
                    f"{len(fixed)} stored position rows had tags that were not a list of strings; shown as their string items; id {fixed[:10]}"
                )
            if stored and not rows:  # all malformed must not read as "no positions"
                b.miss("positions", "store", "data_unavailable", f"all {stored} matching stored positions are malformed")
                return b.build({"count": 0, "positions": []}, ok=False)
            return b.build({"count": len(rows), "positions": rows})
        except STORE_ERRORS as e:
            return store_failed(b, e)

    @server.tool(
        annotations=READ_ONLY,  # writes to local store only
        description=(
            "Mark a position closed in the local store. Does NOT place any exchange order — ordering "
            "lives behind the future ExecutionGuard (Phase 4). Pass an optional `note` and "
            "`closed_ts` (defaults to now)."
        ),
    )
    async def positions_close(
        id: Annotated[int, Field(ge=1, description="Position id from positions_add.")],
        closed_ts: Annotated[int | None, Field(description="Close timestamp (unix seconds). Default: now.")] = None,
        note: Annotated[str | None, Field(description="Optional close note.")] = None,
    ) -> dict[str, Any]:
        b = Builder()
        # 10**20 as closed_ts or id raised OverflowError out of the update / lookup.
        if (bad := reject_bad_id(b, id=id) or reject_bad_ts(b, "closed_ts", closed_ts)) is not None:
            return bad
        if not await store_ready(b, rt, "positions"):
            return b.build(None, ok=False)
        try:
            pos = await rt.store.position_get(id)
            if pos is None:
                b.miss("position", "store", "data_unavailable", f"position id={id} not found")
                return b.build(None, ok=False)
            if pos["status"] != "open":
                b.miss("position", "store", "data_unavailable", f"position id={id} is already {pos['status']}")
                return b.build(None, ok=False)
            ts = int(closed_ts) if closed_ts is not None else int(rt.now().timestamp())
            await rt.store.position_update_close(id, closed_ts=ts, note=note)
            row = await rt.store.position_get(id)
            # Closing computes nothing from the stored numbers, so a corrupt position is still closed (it would otherwise
            # stay open for good); but a blob cell failed the reply after the close was written, and inf came back as
            # Infinity: the stored row is then left out of the reply. Tags that are not a list of strings (300 levels deep
            # failed the MCP serialiser, item 353) are shown as their string items, as in positions_list.
            if row is not None:
                rows, _nonfinite, fixed = clean_tags(drop_corrupt_rows(Builder(), [row], "position", POSITION_NUMS, required=("size",)))
                if not rows:
                    b.warn(
                        f"position id={id} was closed, but its stored row is malformed (a blob, a non-numeric / non-finite "
                        f"{', '.join(POSITION_NUMS)}, or NaN / Infinity in tags), so it is not returned"
                    )
                    return b.build({"id": id, "status": "closed", "closed_ts": ts})
                if fixed:
                    b.warn(f"position id={id} had stored tags that were not a list of strings; shown as their string items")
                row = rows[0]
            return b.build(row)
        except STORE_ERRORS as e:
            return store_failed(b, e)

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Net greeks for the OPEN portfolio plus scenario PnL. Scenarios approximate "
            "PnL = Σ sign·size·(δ·dSpot + ½γ·dSpot² + vega·dVol + θ·days). The default scenario "
            "set covers ±5 % / ±10 % spot, ±5 vol points and the classic crash-plus-vol scenario "
            "(-10 % spot, +5 vol points). Units: d_spot_pct is a decimal fraction (0.05 = +5 %); "
            "d_vol_points is in IV percentage points (5.0 = IV +5 points, e.g. 50 % -> 55 %; NOT a decimal), "
            "matching vega in USD per 1 vol point; days in calendar days; pnl_usd in USD. Greeks are taken "
            "as stored (delta in coins, gamma = change of delta per $1, theta in USD per day). "
            "`reference_spot` is the underlying's price in USD that converts d_spot_pct → dSpot (USD). "
            "When omitted, it is taken from the stored `mark` of a spot, else perp, else dated-future position "
            "(the mark entered with positions_add, not a live price, and possibly stale; a future's mark "
            "includes its basis; if those stored marks of one underlying differ by more than 5 %, a warning says "
            "so) only if every "
            "position with a delta or gamma has that one underlying (the leading token of the instrument "
            "name: BTC-30OCT26-82000-C and BTC/USDT:USDT are both BTC; a joined name with no separator that "
            "ends in USDT / USDC is read as its base, so BTCUSDT and BTCUSDC are BTC too, as is a Binance dated "
            "future BTCUSDT_261226 (but not COIN-M BTCUSD_261226); a Hyperliquid HIP-3 name keeps its "
            "asset, so xyz:TSLA and xyz:NVDA are two underlyings); an option's mark is its premium and is "
            "never used, nor is the mark of a pair quoted in a non-USD coin (ETH/BTC; USD, USDT, USDT0, USDC "
            "and other USD stablecoins count as USD). If no such spot exists "
            "(options only, or several underlyings), scenarios "
            "with a spot move return pnl_usd = null with a `missing` entry and a warning, while scenarios "
            "without a spot move are still computed; the spot used and its source come back as "
            "`reference_spot` / `reference_spot_source`. One spot applies to every leg, so a reference_spot "
            "over positions on several underlyings is used but warned about: filter by instrument or tag "
            "to one underlying. A position stored without delta has an unknown spot move, not a zero one: "
            "if no open position has a delta, or those that have it net to delta and gamma 0 per underlying (each "
            "0, or a hedged pair such as spot long against perp short) while others lack "
            "it, spot-move scenarios return pnl_usd = null (`missing` delta) "
            "even with reference_spot; otherwise, if some lack it, pnl_usd covers the positions with a delta and a "
            "warning names the ones left out (their gamma / vega / theta still count). An explicit delta of 0 "
            "is taken as given. To add a missing delta, close the position and add it again with its original "
            "opened_ts. Pass `scenarios` to replace the "
            "defaults with your own list. A second-order approximation: it does not re-price options."
        ),
    )
    async def positions_risk(
        instrument_filter: Annotated[
            str | None, Field(description="Only include positions matching this exact instrument (one instrument, not an underlying).")
        ] = None,
        tag: Annotated[
            str | None, Field(description="Only include positions carrying this tag (tag legs per underlying to run one underlying).")
        ] = None,
        reference_spot: Annotated[
            float | None,
            Field(
                gt=0,
                description=(
                    "Underlying price in USD used to convert d_spot_pct → USD for every leg. Default: the stored (not live) "
                    "mark of a spot, else perp, else future position when all legs with delta or gamma share one "
                    "underlying; otherwise spot-move scenarios return pnl_usd null. With several underlyings it is still "
                    "applied to all legs, with a warning."
                ),
            ),
        ] = None,
        scenarios: Annotated[
            list[dict[str, float]] | None,
            Field(
                description=(
                    "List of {d_spot_pct, d_vol_points, days?}: d_spot_pct a decimal (0.05 = +5 %), d_vol_points in IV "
                    "percentage points (5.0 = +5 points), days in calendar days."
                )
            ),
        ] = None,
        days: Annotated[float, Field(ge=0, description="Scenario time (days) if a scenario does not supply its own.")] = 0.0,
    ) -> dict[str, Any]:
        b = Builder()
        # The float schema lets "inf" / 1e400 through; such a scenario or days gave NaN / Infinity PnL.
        if (bad := reject_nonfinite(b, reference_spot=reference_spot, scenarios=scenarios, days=days)) is not None:
            return bad
        if not await store_ready(b, rt, "positions"):
            return b.build(None, ok=False)
        try:
            rows = await rt.store.positions_list(status="open", instrument=instrument_filter, tag=tag, limit=1000)
            # A string / blob greek used to count as 0 silently and inf gave Infinity / NaN totals: such a position is
            # left out with a warning instead.
            stored = len(rows)
            rows = drop_corrupt_rows(b, rows, "open position", POSITION_NUMS, required=("size",))
            agg = aggregate_greeks(rows)
            totals = agg["totals"]
            if totals["count"] == 0:
                why = (
                    "no open positions matched the filter" if stored == len(rows) else f"all {stored} matching open positions are malformed"
                )
                b.miss("positions", "store", "data_unavailable", why)
                return b.build(None, ok=False)
            scen_list = scenarios or DEFAULT_SCENARIOS
            # Item 513: the first position's mark used to be the spot, i.e. an option's premium, one coin's price for
            # every underlying, or a zero move when no mark was stored. Now a spot is derived only from a perp / future /
            # spot mark of the single underlying; otherwise spot-move scenarios answer null.
            basis = spot_basis(rows, reference_spot)
            # Item 515: an open position with no delta stored moved by 0 in every spot scenario, without a word.
            spot_moves = any(float(s.get("d_spot_pct", 0.0)) != 0 for s in scen_list)
            if basis["warning"] and spot_moves:  # a caveat on the spot, which only spot-move scenarios use
                b.warn(basis["warning"])
            if basis["problem"] and spot_moves:
                b.miss(basis["problem_field"], "tradedesk", "data_unavailable", basis["problem"])
                b.warn(f"spot-move scenarios have pnl_usd null: {basis['problem']}")
            elif basis["partial"] and spot_moves:
                b.warn(basis["partial"])
            scen_out: list[dict[str, Any]] = []
            for s in scen_list:
                d_spot_pct = float(s.get("d_spot_pct", 0.0))
                d_vol_points = float(s.get("d_vol_points", 0.0))
                scen_days = float(s.get("days", days))
                res = scenario_pnl(
                    rows,
                    d_spot_pct=d_spot_pct,
                    d_vol_points=d_vol_points,
                    reference_spot=basis["spot"],
                    days=scen_days,
                )
                # With no delta on any position, scenario_pnl would sum the vega / theta terms and call it the spot PnL.
                pnl = None if basis["problem"] and d_spot_pct != 0 else res["total_pnl"]
                scen_out.append(
                    {
                        "d_spot_pct": d_spot_pct,
                        "d_vol_points": d_vol_points,
                        "days": scen_days,
                        "pnl_usd": r(pnl, 2),
                    }
                )
            nums = {
                "net_greeks": {
                    "count": totals["count"],
                    "delta": r(totals["delta"], 6),
                    "gamma": r(totals["gamma"], 8),
                    "vega": r(totals["vega"], 4),
                    "theta": r(totals["theta"], 4),
                    "notional_usd": r(totals["notional_usd"], 2),
                },
                "per_instrument": {k: {gk: r(gv, 6) for gk, gv in v.items()} for k, v in agg["per_instrument"].items()},
                "scenarios": scen_out,
            }
            # Finite but extreme stored greeks or scenario inputs can still overflow a sum or a product.
            if (bad := reject_nonfinite_result(b, nums)) is not None:
                return bad
            return b.build(
                {
                    "filters": {"instrument": instrument_filter, "tag": tag},
                    **nums,
                    "reference_spot": basis["spot"],
                    "reference_spot_source": basis["source"],
                }
            )
        except STORE_ERRORS as e:
            return store_failed(b, e)
