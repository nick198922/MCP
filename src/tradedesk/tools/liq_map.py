"""Modelled liquidation map from Binance open interest history, next to the real Hyperliquid map from the collector."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

import numpy as np
from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..analytics import hl_liq_map, liq_map_model, oi_flush
from ..core.envelope import Builder, Fetched
from ..core.errors import ProviderError
from ..runtime import Runtime
from ._util import READ_ONLY, STORE_ERRORS, r, reject_nonfinite, reject_nonfinite_result, store_num, store_ready

SYMBOLS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT"}
HL_VENUE = "hyperliquid"
HL_MAX_AGE_S = 3 * 3600  # the collector polls the tracked accounts about hourly
HL_MIN_RUN_SHARE = 0.9  # a run where fewer of its accounts answered (cut short) loses to a fuller one in the window
TOP_N = 5
FIRST_DAY = date(2019, 9, 8)  # BTCUSDT perp listing on Binance; later starts (metrics files, ETH, SOL) answer 404


def _bins_out(m: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"k": x["k"], "lo": r(x["lo"], 2), "hi": r(x["hi"], 2), "long_usd": r(x["long_usd"], 0), "short_usd": r(x["short_usd"], 0)}
        for x in m["bins"]
    ]


def _top(m: dict[str, Any], window: float) -> list[dict[str, Any]]:
    return _bins_out({"bins": hl_liq_map.top_bins(m, n=TOP_N, within=window)})


def _sides(v: list[float]) -> dict[str, float | None]:
    return {"long_usd": r(v[0], 0), "short_usd": r(v[1], 0)}


async def _metrics_day(rt: Runtime, symbol: str, day: str) -> Fetched | ProviderError:
    try:
        # A 404 is a day outside the archive (before ETH / SOL / metrics files start, yesterday not published yet):
        # still `missing` here, but not a binance_vision failure in system_health (review 2026-12-11, finding 5).
        return await rt.binance_vision.um_metrics_daily(symbol, day, expect_404=True)
    except ProviderError as e:
        return e


async def _klines_day(rt: Runtime, symbol: str, day: str) -> Fetched | ProviderError:
    try:
        # Yesterday's 1m klines can be published after its metrics: a 404 is `missing`, not a health failure.
        return await rt.binance_vision.um_klines_daily(symbol, "1m", day, expect_404=True)
    except ProviderError as e:
        return e


def _span(days: list[str]) -> str:
    return f"{len(days)} day(s) " + (days[0] if len(days) == 1 else f"{days[0]}..{days[-1]}")


def _record_days(b: Builder, field: str, symbol: str, days: list[str], got: list[Fetched | ProviderError]) -> int:
    """Evidence of the oldest and the newest loaded day, each naming its symbol and day (the other days come from the
    same archive), and one `missing` entry (under ``field``) per failure reason naming its days, instead of one entry
    per day. Returns the days loaded."""
    ok = [(d, g) for d, g in zip(days, got, strict=True) if isinstance(g, Fetched)]
    for d, f in dict(ok[:1] + ok[-1:]).items():
        b.add(f.evidence.model_copy(update={"args": {"symbol": symbol, "day": d}}))
    failed: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for d, g in zip(days, got, strict=True):
        if isinstance(g, ProviderError):
            failed.setdefault((g.provider or "binance_vision", g.reason), []).append((d, g.detail))
    for (provider, reason), items in failed.items():
        b.miss(field, provider, reason, f"{_span([d for d, _ in items])}: {items[-1][1]}")
    return len(ok)


def _file_times(rows: list[list[float]], k1m: list[list[float]]) -> tuple[np.ndarray | None, dict[str, Any]]:
    """Observation times (epoch ms) of one daily metrics file from its own stamp lag against the day's 1m closes, or
    None when the lag is undecided (first-version and reissued files differ by 5 min; never guessed)."""
    c = [x[0] for x in rows]
    lag = oi_flush.stamp_lag(c, [x[1] for x in rows], [x[2] for x in rows], [x[0] for x in k1m], [x[4] for x in k1m])
    return oi_flush.file_obs_times(c, lag), lag


def _weights() -> str:
    return ", ".join(f"{lev:g}x {w:.0%}" for lev, w in liq_map_model.LEVERAGE_BUCKETS)


async def _hl_map(b: Builder, rt: Runtime, coin: str, at_ts: int, mark: float, bin_frac: float, window: float) -> dict[str, Any] | None:
    """The real Hyperliquid map at ``at_ts`` from the collector's trader_positions, or None after recording `missing`."""
    if not await store_ready(b, rt, "the Hyperliquid map (collector trader_positions)"):
        return None
    assert rt.store is not None
    try:
        got = await rt.store.trader_positions_as_of(HL_VENUE, [coin], at_ts, HL_MAX_AGE_S, min_share=HL_MIN_RUN_SHARE)
    except STORE_ERRORS as e:
        b.miss("store", "tradedesk", "backend_error", f"{type(e).__name__}: {e}")
        return None
    if got is None:
        when = datetime.fromtimestamp(at_ts, UTC).strftime("%Y-%m-%d %H:%M")
        b.miss(
            "hyperliquid",
            "store",
            "data_unavailable",
            f"no successful collector poll of Hyperliquid accounts in the {HL_MAX_AGE_S // 3600} h before {when} UTC "
            "(trader_polls start 2026-11-25; collector job traders)",
        )
        return None
    rows: list[dict[str, Any]] = []
    for x in got["rows"]:
        size = store_num(x.get("size"))
        if size is None or size <= 0 or x.get("side") not in ("long", "short"):
            continue
        rows.append(
            {
                "coin": coin,
                "side": x["side"],
                "size": size,
                "liq_px": store_num(x.get("liq_px")),
                "value_usd": store_num(x.get("value_usd")),
            }
        )
    accounts, intended = got["accounts"], got["intended"]
    if accounts < intended:
        when = datetime.fromtimestamp(got["run_ts"], UTC).strftime("%Y-%m-%d %H:%M")
        partial = accounts < HL_MIN_RUN_SHARE * intended
        b.warn(
            f"Hyperliquid block: {intended - accounts} of the {intended} accounts the collector run at {when} UTC meant to "
            "poll did not answer; their positions are not on the map"
            + (
                f" (no run in the {HL_MAX_AGE_S // 3600} h before the map time had {HL_MIN_RUN_SHARE:.0%} of its accounts "
                "answer: this is the run with the most)."
                if partial
                else "."
            )
        )
    m = hl_liq_map.liq_map(rows, coin, mark, bin_frac=bin_frac, max_dist=window)
    row_ts = [t for x in got["rows"] if (t := store_num(x.get("ts"))) is not None]
    return {
        "run_ts": got["run_ts"],
        "accounts": accounts,
        "intended": intended,
        "positions": m["positions"],
        "oldest_row_ts": int(min(row_ts)) if row_ts else None,
        "bins": _bins_out(m),
        "top": _top(m, window),
        "beyond_below": _sides(m["beyond_below"]),
        "beyond_above": _sides(m["beyond_above"]),
        "safe_long_usd": r(m["safe_long_usd"], 0),
        "safe_short_usd": r(m["safe_short_usd"], 0),
    }


def register(server: MCPServer, rt: Runtime) -> None:
    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Liquidation map for BTC, ETH or SOL at the end of a past UTC day: a MODEL built from Binance USD-M open "
            "interest history (the free data.binance.vision archive, 5-min snapshots, any day since the archive starts), "
            "next to the REAL map of tracked Hyperliquid accounts from the collector when it has them. "
            "Model: each rise of OI is new positions opened at that 5-min price (both a long and a short), split over "
            f"leverage buckets {_weights()} (a prior, not a measurement); each fall closes positions proportionally; a "
            "position is removed when the price crosses its liquidation price. Liquidation price: isolated margin with a "
            f"maintenance margin rate of {liq_map_model.MAINT_MARGIN:.1%}: long entry*(1-1/L)/(1-mmr), short "
            "entry*(1+1/L)/(1+mmr). OI held before the lookback has unknown entries and is not mapped (untracked_share). "
            "Price = OI value / OI from the archive (about the mark price). Snapshot times follow each daily file's own "
            "stamp lag, measured against that day's 1m klines (Binance reissued the archive in 2026-12 and the two versions "
            "stamp the same snapshot 5 min apart); a day whose lag is undecided or whose klines fail is left out and named "
            "in `missing`. "
            "Output: per bin of `bin_frac` of the price at the map time within +-`window`, long_usd (longs liquidated if the "
            "price falls there) and short_usd (shorts liquidated if it rises there); USD = coins x liquidation price; "
            "beyond_below / beyond_above sum farther levels; top = the largest bins; liquidated_in_lookback = modelled "
            "liquidations during the lookback (the 50x / 100x buckets churn near the price, so it runs far above real "
            "liquidation volume: a model diagnostic, not a count). The `hyperliquid` block uses the same "
            "bins and price: real liquidation prices of the accounts the collector tracks (leaderboard top, about 170 "
            f"accounts; from 2026-11-25), as of its latest run within 3 h before the map time where >= {HL_MIN_RUN_SHARE:.0%} of the accounts "
            "answered (else the run with the most answers, with a warning); accounts = answered, intended = polled by the "
            "run; safe_* = positions without a liquidation price (cross accounts whose equity covers them). "
            "Caveats: the model is an assumption about leverage, margin mode and entries (cross margin and lower effective "
            "leverage put real levels farther away; no wicks between 5-min samples, stops or partial closes) and is NOT "
            "calibrated yet (card IDEA-20261211-free-liq-map step 2); it covers Binance only. Hyperliquid tracked accounts "
            "are a small part of Hyperliquid and Hyperliquid a part of the market; a liq_px under $2.5M position value can "
            "be as old as the row it came from (oldest_row_ts). The archive publishes a day after it ends: date <= "
            "yesterday (UTC). Units: prices in USDT, bin_frac and window decimals (0.0025 = 0.25 %), ts unix seconds UTC."
        ),
    )
    async def liquidation_map(
        coin: Annotated[str, Field(description="BTC, ETH or SOL (Binance USD-M perps BTCUSDT / ETHUSDT / SOLUSDT).")] = "BTC",
        date_utc: Annotated[
            str | None,
            Field(
                description="UTC day YYYY-MM-DD; the map is at its end (the last 5-min snapshot, about 24:00 UTC). "
                "Default: yesterday. Must be before today."
            ),
        ] = None,
        lookback_days: Annotated[
            int, Field(ge=1, le=60, description="Days of OI history replayed up to the map time (one archive file per day).")
        ] = 30,
        bin_frac: Annotated[
            float, Field(ge=0.0005, le=0.02, description="Bin width as a decimal fraction of the price (0.0025 = 0.25 %).")
        ] = liq_map_model.BIN_FRAC,
        window: Annotated[
            float, Field(gt=0, le=0.3, description="Half-width of the binned range as a decimal fraction of the price (0.1 = +-10 %).")
        ] = liq_map_model.WINDOW,
    ) -> dict[str, Any]:
        b = Builder()
        bad = reject_nonfinite(b, bin_frac=bin_frac, window=window)
        if bad:
            return bad
        base = coin.strip().upper()
        if base not in SYMBOLS:
            b.miss("coin", "tradedesk", "invalid_input", f"coin must be one of {', '.join(SYMBOLS)}")
            return b.build(None, ok=False)
        today = rt.now().astimezone(UTC).date()
        try:
            day = date.fromisoformat(date_utc) if date_utc else today - timedelta(days=1)
        except ValueError:
            b.miss("date_utc", "tradedesk", "invalid_input", "date_utc must be YYYY-MM-DD")
            return b.build(None, ok=False)
        if day >= today:
            b.miss("date_utc", "tradedesk", "invalid_input", f"date_utc must be before today ({today.isoformat()}): the archive is daily")
            return b.build(None, ok=False)
        if day < FIRST_DAY:  # also keeps `day - lookback` inside the date range (0001-01-01 would overflow)
            b.miss(
                "date_utc",
                "tradedesk",
                "invalid_input",
                f"date_utc must be on or after {FIRST_DAY.isoformat()} (Binance USD-M perps start)",
            )
            return b.build(None, ok=False)
        symbol = SYMBOLS[base]
        days = [(day - timedelta(days=i)).isoformat() for i in range(lookback_days - 1, -1, -1)]
        got = await asyncio.gather(*(_metrics_day(rt, symbol, d) for d in days))
        _record_days(b, "metrics", symbol, days, got)
        if not isinstance(got[-1], Fetched):
            b.miss("model", "binance_vision", "data_unavailable", f"no {symbol} metrics for {day.isoformat()}: nothing to map at its end")
            return b.build(None, ok=False)
        # Each file's own stamp lag (Binance reissued the archive file by file in 2026-12: a reissued row stamped T is the
        # snapshot at T, a first-version row from 2024-03-04 on the snapshot at T + 5 min), measured against 1m closes.
        have = [(d, g) for d, g in zip(days, got, strict=True) if isinstance(g, Fetched)]
        k1m = await asyncio.gather(*(_klines_day(rt, symbol, d) for d, _ in have))
        _record_days(b, "klines_1m", symbol, [d for d, _ in have], k1m)
        rows: list[list[float]] = []
        times: list[np.ndarray] = []
        undecided: list[tuple[str, dict[str, Any]]] = []
        used: list[str] = []
        for (d, g), k in zip(have, k1m, strict=True):
            if not isinstance(k, Fetched):
                continue
            obs, lag = _file_times(g.data, k.data)
            if obs is None:
                undecided.append((d, lag))
                continue
            rows += g.data
            times.append(obs)
            used.append(d)
        if undecided:
            last = undecided[-1][1]
            share = "-" if last["share"] is None else f"{last['share']:.2f}"
            b.miss(
                "stamp_lag",
                "tradedesk",
                "data_unavailable",
                f"{_span([d for d, _ in undecided])}: metrics stamp lag against 1m closes undecided (last: {last['n_votes']} "
                f"votes, top share {share}); a first-version and a reissued file differ by 5 min, so the day is left out",
            )
        if not used or used[-1] != day.isoformat():
            failed = isinstance(k1m[-1], ProviderError)
            b.miss(
                "model",
                "binance_vision" if failed else "tradedesk",
                "data_unavailable",
                f"no {symbol} metrics with a known stamp lag for {day.isoformat()} "
                f"({'1m klines unavailable' if failed else 'lag undecided'}): nothing to map at its end",
            )
            return b.build(None, ok=False)
        if len(used) < len(days):
            b.warn(
                f"{len(days) - len(used)} of {len(days)} archive days are missing (see `missing`): the OI change across a gap "
                "is taken as one step at the price after it"
            )
        ts, oi, price = liq_map_model.series_from_metrics(rows, obs_ms=np.concatenate(times))
        end = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
        now_ts = end.timestamp()
        try:
            m = liq_map_model.model_map(ts, oi, price, now=now_ts, bin_frac=bin_frac, window=window)
        except ValueError as e:
            b.miss("model", "tradedesk", "data_unavailable", f"{symbol} metrics give no usable series: {e}")
            return b.build(None, ok=False)
        if m["ts"] < now_ts - 86400:
            b.miss("model", "binance_vision", "data_unavailable", f"{symbol} metrics for {day.isoformat()} have no usable row")
            return b.build(None, ok=False)
        at_ts = int(m["ts"])
        b.warn(
            "Modelled, not observed: liquidation levels assume the leverage mix "
            f"({_weights()}), isolated margin with {liq_map_model.MAINT_MARGIN:.1%} maintenance margin and entries at the "
            "5-min price; real leverage, margin mode, stops and partial closes are unknown. The model is not calibrated "
            "against real positions yet (card IDEA-20261211-free-liq-map step 2): context, not a signal."
        )
        b.warn(
            f"Binance USD-M only; {m['untracked_share']:.0%} of the OI at the map time was opened before the "
            f"{lookback_days}-day lookback and is not on the map. Wicks between 5-min samples are not seen, so some "
            "positions a wick liquidated stay on the map."
        )
        data: dict[str, Any] = {
            "coin": base,
            "symbol": symbol,
            "date": day.isoformat(),
            "at_ts": at_ts,
            "price": r(m["price"], 2),
            "bin_frac": bin_frac,
            "window": window,
            "lookback_days": lookback_days,
            "days_loaded": len(used),
            "model": {
                "bins": _bins_out(m),
                "top": _top(m, window),
                "beyond_below": _sides(m["beyond_below"]),
                "beyond_above": _sides(m["beyond_above"]),
                "total_long_usd": r(m["total_long_usd"], 0),
                "total_short_usd": r(m["total_short_usd"], 0),
                "oi_coins": r(m["oi"], 3),
                "untracked_share": r(m["untracked_share"], 4),
                "liquidated_in_lookback": _sides(m["liquidated_usd"]),
                "start_ts": int(m["start_ts"]),
                "points": m["points"],
                "leverage_weights": {f"{lev:g}x": w for lev, w in liq_map_model.LEVERAGE_BUCKETS},
                "maint_margin": liq_map_model.MAINT_MARGIN,
            },
            "hyperliquid": await _hl_map(b, rt, base, at_ts, m["price"], bin_frac, window),
        }
        if data["hyperliquid"] is not None:
            b.warn(
                "Hyperliquid block: real liquidation prices of the collector's tracked accounts only (leaderboard top), a "
                "small part of Hyperliquid, which is itself a part of the market; liq_px of positions under $2.5M that did "
                "not change since an older row can be stale (it moves with PnL and funding on cross margin)."
            )
        bad = reject_nonfinite_result(b, data)
        if bad:
            return bad
        return b.build(data)
