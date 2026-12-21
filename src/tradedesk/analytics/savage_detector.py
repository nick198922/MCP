"""Daily factor table of Savage Traderrr's NYSE-open setup for BTC (IDEA-20261219-savage-system, item 6).

Pure functions, no I/O: every time (``asof``) is passed in, and every value used at ``asof`` was known strictly before
it. The clock is New York time (DST by zoneinfo): the author's window 15:00-17:00 UTC+1 is 09:00-11:00 ET in winter.

- Pre-open snapshot at 09:25 ET (15:25 UTC+1): liquidity delta bids - asks over the last 1 and 3 days (CoinGlass
  aggregated depth in USD at +-0.5 / 1 %, our ``book_depth_minute`` of Binance spot in coins at +-0.5 %: in
  2026-12-10..19 our spot book never reached 1 %, the USD-M one never 0.5 %), the block 08:30-09:25 ET with its POC
  (Binance spot and USD-M perp), walls closed in the last 24 h (``book_wall_event``), CoinGlass taker flow and
  liquidations, and the liquidations of our own stream (``stream_liquidations``).
- Session (asof 11:00 ET): the "dump" is the first 1m bar of 09:30-10:00 ET that trades beyond the full block
  08:30-09:30 ET (the rule of ``nyse_open_absorption``, on 1m bars); after it, one row per minute with the absorption
  state (``absorption_minutes``), for spot and, separately, for the USD-M perp (``merge_minutes``).
- Evening snapshot at the NYSE close (16:00 ET, 13:00 on early-close days).

Descriptive only, not a signal: the mechanical NYSE-open rules from the same author were negative after costs on
2021-2026 history (docs/verification/2026-12-11-nyse-dump.md, IDEA-20261207-nyse-open-absorption). The table exists to
build a forward set with the data the author looks at and to compare it with his posts of the same day.

CoinGlass live files (``scripts/coinglass_live.py``): one record per poll ``{"t": ms, "k": series, "rows": [previous 4h
bar, current 4h bar]}``. Depth rows are the latest snapshot of the current bar; taker and liquidation rows are running
totals since the 4h bar open (reset at 00/04/08/12/16/20 UTC), so a flow over a window is a difference of totals
(``window_flow``). Imbalance is a decimal in [-1, 1]; USD and BTC amounts as named.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from tradedesk.analytics.agg_flow import volume_profile
from tradedesk.analytics.liquidation_feed import DOWN_RUN_MIN_H, HOUR_S, JOURNAL_LAG_S, coverage_note
from tradedesk.analytics.liquidation_rows import correct_binance_coinm
from tradedesk.analytics.tradfi_offhours import ET, NYSE_EARLY_CLOSES, NYSE_HOLIDAYS, et_ms

MIN_MS = 60_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000
BAR4H_MS = 4 * HOUR_MS
MAX_STALE_MS = 5 * MIN_MS  # a running total older than this before a window edge is not trusted
POC_TICK = 10.0  # USD per volume-profile level for BTC
ABSORB_QUIET_MIN = 3  # minutes without a new extreme (and back inside the block) before "absorbed"
WALL_VENUES = ("binance", "binanceusdm")  # spot and USD-M; Bybit / Coinbase walls are a market-maker ladder (25.11)
AUTHOR_TZ = ZoneInfo("Europe/Madrid")  # the author posts in UTC+1 (CET), UTC+2 in summer
# 2027 and 2028 from nyse.com "Holidays & Trading Hours" (2027 read 2026-12-19, 2028 read 2026-12-20: 1 January 2028
# is a Saturday, so no New Year's Day holiday is observed); the shared list in tradfi_offhours ends at 2026.
HOLIDAYS: frozenset[date] = NYSE_HOLIDAYS | {
    date(2027, 1, 1),
    date(2027, 1, 18),
    date(2027, 2, 15),
    date(2027, 3, 26),
    date(2027, 5, 31),
    date(2027, 6, 18),
    date(2027, 7, 5),
    date(2027, 9, 6),
    date(2027, 11, 25),
    date(2027, 12, 24),
    date(2028, 1, 17),
    date(2028, 2, 21),
    date(2028, 4, 14),
    date(2028, 5, 29),
    date(2028, 6, 19),
    date(2028, 7, 4),
    date(2028, 9, 4),
    date(2028, 11, 23),
    date(2028, 12, 25),
}
EARLY_CLOSES: frozenset[date] = NYSE_EARLY_CLOSES | {date(2027, 11, 26), date(2028, 7, 3), date(2028, 11, 24)}
CALENDAR_YEARS = (2026, 2027, 2028)  # years whose holidays and early closes are all listed


@dataclass(frozen=True)
class SessionClock:
    """Epoch ms (UTC) of one NYSE day."""

    day: str
    block_start: int  # 08:30 ET
    pre_open: int  # 09:25 ET, the pre-open snapshot
    open_at: int  # 09:30 ET
    sweep_end: int  # 10:00 ET, the last minute a dump can start
    session_end: int  # 11:00 ET (17:00 UTC+1 in winter)
    evening: int  # NYSE close: 16:00 ET, 13:00 on early-close days


def session_clock(day: date) -> SessionClock:
    early = day in EARLY_CLOSES
    return SessionClock(
        day.isoformat(),
        et_ms(day, 8, 30),
        et_ms(day, 9, 25),
        et_ms(day, 9, 30),
        et_ms(day, 10, 0),
        et_ms(day, 11, 0),
        et_ms(day, 13, 0) if early else et_ms(day, 16, 0),
    )


def calendar_covers(day: date) -> bool:
    """True when ``HOLIDAYS`` / ``EARLY_CLOSES`` list every closure of ``day``'s year (``CALENDAR_YEARS``)."""
    return CALENDAR_YEARS[0] <= day.year <= CALENDAR_YEARS[-1]


def is_nyse_day(day: date) -> bool:
    """Mon-Fri, not in ``HOLIDAYS``, and in a year the calendar covers (False outside it: an unknown holiday must not
    become a session row)."""
    return calendar_covers(day) and day.weekday() < 5 and day not in HOLIDAYS


def clock_label(ms: int) -> str:
    """'15:25 UTC+1 / 09:25 NY' for a post."""
    loc = datetime.fromtimestamp(ms / 1000, AUTHOR_TZ)
    off = loc.utcoffset()
    hours = int(off.total_seconds() // 3600) if off is not None else 0
    ny = datetime.fromtimestamp(ms / 1000, ET)
    return f"{loc:%H:%M} UTC{hours:+d} / {ny:%H:%M} NY"


# ---------------------------------------------------------------- CoinGlass live records


def _finite(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def cg_depth_series(records: Iterable[Mapping[str, Any]], key: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(poll time ms, bids USD, asks USD) of a depth series, sorted by time: the current bar's row of each poll.
    Error records and malformed rows are skipped. Field names: ``aggregated_bids_usd`` (aggregated) or ``bids_usd``
    (one venue)."""
    out: list[tuple[int, float, float]] = []
    for rec in records:
        if rec.get("k") != key or not isinstance(rec.get("rows"), list) or not rec["rows"]:
            continue
        row = rec["rows"][-1]
        t = rec.get("t")
        if not isinstance(row, Mapping) or not isinstance(t, int) or isinstance(t, bool):
            continue
        b = _finite(row.get("aggregated_bids_usd", row.get("bids_usd")))
        a = _finite(row.get("aggregated_asks_usd", row.get("asks_usd")))
        if b is None or a is None or b < 0 or a < 0:
            continue
        out.append((t, b, a))
    out.sort()
    if not out:
        return np.empty(0, dtype=np.int64), np.empty(0), np.empty(0)
    t_, b_, a_ = zip(*out, strict=True)
    return np.asarray(t_, dtype=np.int64), np.asarray(b_), np.asarray(a_)


def cg_running_obs(records: Iterable[Mapping[str, Any]], key: str, fields: Sequence[str]) -> dict[int, tuple[list[int], np.ndarray]]:
    """Running totals of a taker / liquidation series per 4h bar: bar open ms -> (poll times ascending, values
    ``[n, len(fields)]``). Both rows of each poll count (the previous bar's row carries its final total)."""
    acc: dict[int, list[tuple[int, list[float]]]] = {}
    for rec in records:
        t = rec.get("t")
        if rec.get("k") != key or not isinstance(rec.get("rows"), list) or not isinstance(t, int) or isinstance(t, bool):
            continue
        for row in rec["rows"][-2:]:
            if not isinstance(row, Mapping):
                continue
            bar = row.get("time")
            vals = [_finite(row.get(f)) for f in fields]
            if not isinstance(bar, int) or isinstance(bar, bool) or any(v is None for v in vals):
                continue
            acc.setdefault(bar, []).append((t, [float(v) for v in vals if v is not None]))
    out: dict[int, tuple[list[int], np.ndarray]] = {}
    for bar, obs in acc.items():
        obs.sort(key=lambda o: o[0])
        out[bar] = ([o[0] for o in obs], np.asarray([o[1] for o in obs], dtype=float).reshape(len(obs), len(fields)))
    return out


def window_flow(
    obs: Mapping[int, tuple[list[int], np.ndarray]], start_ms: int, end_ms: int, n_fields: int, *, max_stale_ms: int = MAX_STALE_MS
) -> dict[str, Any]:
    """Sum of the flows of ``[start_ms, end_ms)`` from running totals per 4h bar: for every 4h bar overlapping the
    window (expected from the clock, not only those some poll showed), total at the end minus total at the start (0
    when the bar opened inside the window), using only polls at or before each edge. ``values`` (one per field) is None
    when no poll shows any of those bars; ``complete`` is False when an edge has no poll of its bar within
    ``max_stale_ms`` before it, including a bar no poll showed at all (a bar's final total counts from any poll after
    the bar closed; a bar that opened less than ``max_stale_ms`` before the end counts as 0 until a poll shows it)."""
    if end_ms <= start_ms:
        raise ValueError("end_ms must be after start_ms")
    tot = np.zeros(n_fields)
    complete, seen = True, False
    no_polls: tuple[list[int], np.ndarray] = ([], np.zeros((0, n_fields)))
    for bar in range(start_ms // BAR4H_MS * BAR4H_MS, end_ms, BAR4H_MS):
        end_bar = bar + BAR4H_MS
        ts, vals = obs.get(bar, no_polls)
        seen = seen or bool(ts)

        def at(x: int, bar: int = bar, ts: list[int] = ts, vals: np.ndarray = vals, end_bar: int = end_bar) -> np.ndarray | None:
            edge = min(x, end_bar)
            i = bisect.bisect_right(ts, x) - 1
            if i >= 0 and ts[i] >= edge - max_stale_ms:
                return vals[i]
            if i < 0 and edge - bar <= max_stale_ms:
                return np.zeros(n_fields)  # the bar just opened and no poll has shown it yet
            return None

        hi = at(end_ms)
        lo = np.zeros(n_fields) if bar >= start_ms else at(start_ms)
        if hi is None or lo is None:
            complete = False
            continue
        tot += hi - lo
    if not seen:
        return {"values": None, "complete": False}
    return {"values": [float(v) for v in tot], "complete": complete}


# ---------------------------------------------------------------- order-book depth


def book_band(ts_s: Any, bid: Any, ask: Any, bid_view: Any, ask_view: Any, band: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(minute ms, bid, ask) of ``book_depth_minute`` rows at one band (decimal, 0.005 = 0.5 %), NaN where the visible
    book does not reach the band on either side (the column is then cut, not the real depth)."""
    t = np.asarray(ts_s, dtype=np.int64) * 1000
    b, a = np.asarray(bid, dtype=float), np.asarray(ask, dtype=float)
    bv, av = np.asarray(bid_view, dtype=float), np.asarray(ask_view, dtype=float)
    ok = (bv >= band - 1e-12) & (av >= band - 1e-12)
    return t, np.where(ok, b, np.nan), np.where(ok, a, np.nan)


def depth_delta(t_ms: Any, bid: Any, ask: Any, *, asof: int, window_ms: int, min_points: int) -> dict[str, Any]:
    """Over points with ``asof - window_ms <= t < asof``: ``imb`` mean of (bid - ask) / (bid + ask), ``delta`` mean of
    bid - ask (units of the input), ``n`` points used. ``imb`` / ``delta`` are None with fewer than ``min_points``."""
    t = np.asarray(t_ms, dtype=np.int64)
    b, a = np.asarray(bid, dtype=float), np.asarray(ask, dtype=float)
    m = (t >= asof - window_ms) & (t < asof) & np.isfinite(b) & np.isfinite(a) & ((b + a) > 0)
    n = int(m.sum())
    if n < max(1, min_points):
        return {"imb": None, "delta": None, "n": n}
    b, a = b[m], a[m]
    return {"imb": float(np.mean((b - a) / (b + a))), "delta": float(np.mean(b - a)), "n": n}


# ---------------------------------------------------------------- 1m klines and the block


def parse_klines(rows: Iterable[Sequence[Any]]) -> dict[str, np.ndarray]:
    """Binance kline rows -> arrays ``t`` (open ms), ``o``, ``h``, ``l``, ``c``, ``v`` (base), ``tb`` (taker-buy base),
    sorted by time, duplicates dropped; malformed rows and non-positive prices skipped."""
    seen: dict[int, tuple[float, ...]] = {}
    for r in rows:
        try:
            t = int(r[0])
            vals = tuple(float(r[i]) for i in (1, 2, 3, 4, 5, 9))
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
        if not all(math.isfinite(x) for x in vals) or min(vals[:4]) <= 0 or vals[4] < 0 or not 0 <= vals[5] <= vals[4] + 1e-9:
            continue
        seen[t] = vals
    ts = sorted(seen)
    cols = np.asarray([seen[t] for t in ts], dtype=float).reshape(len(ts), 6)
    out = {"t": np.asarray(ts, dtype=np.int64)}
    for i, name in enumerate(("o", "h", "l", "c", "v", "tb")):
        out[name] = cols[:, i]
    return out


def closed_klines(k: Mapping[str, np.ndarray], now_ms: int) -> dict[str, np.ndarray]:
    """Only bars that closed at or before ``now_ms``."""
    m = k["t"] + MIN_MS <= now_ms
    return {c: v[m] for c, v in k.items()}


def _kline_window(k: Mapping[str, np.ndarray], start_ms: int, end_ms: int) -> np.ndarray:
    return (k["t"] >= start_ms) & (k["t"] + MIN_MS <= end_ms)


def kline_block(k: Mapping[str, np.ndarray], start_ms: int, end_ms: int, *, tick: float = POC_TICK) -> dict[str, Any] | None:
    """Block stats from 1m bars of ``[start_ms, end_ms)``: ``high``, ``low``, ``volume`` / ``delta`` (base; delta =
    taker buy - taker sell), ``vwap`` (typical price), ``poc`` (mid of the ``tick`` level with the most volume when each
    bar's volume is spread evenly over its range: an approximation of the trade profile), ``minutes``. None without
    bars."""
    m = _kline_window(k, start_ms, end_ms)
    if not m.any():
        return None
    h, lo, c, v, tb = k["h"][m], k["l"][m], k["c"][m], k["v"][m], k["tb"][m]
    base = int(math.floor(float(lo.min()) / tick + 1e-9))
    n = int(math.floor(float(h.max()) / tick + 1e-9)) - base + 1
    prof = np.zeros(n)
    for hi_, lo_, vol in zip(h, lo, v, strict=True):
        a = int(math.floor(lo_ / tick + 1e-9)) - base
        z = int(math.floor(hi_ / tick + 1e-9)) - base
        prof[a : z + 1] += vol / (z - a + 1)
    vol = float(v.sum())
    typ = (h + lo + c) / 3
    return {
        "high": float(h.max()),
        "low": float(lo.min()),
        "poc": (base + int(np.argmax(prof))) * tick + tick / 2,
        "vwap": float(np.sum(typ * v) / vol) if vol > 0 else None,
        "volume": vol,
        "delta": float(np.sum(2 * tb - v)),
        "minutes": int(m.sum()),
    }


def trade_block(trades: Mapping[str, Any], start_ms: int, end_ms: int, *, tick: float = POC_TICK) -> dict[str, Any] | None:
    """Block stats from aggTrades columns (``ts_ms``, ``price``, ``qty``, ``is_buyer_maker``): as ``kline_block`` but
    the POC is the true traded-volume level (``agg_flow.volume_profile``) and ``trades`` replaces ``minutes``."""
    vp = volume_profile(
        trades["ts_ms"], trades["price"], trades["qty"], trades["is_buyer_maker"], start_ms=start_ms, end_ms=end_ms, tick=tick
    )
    if not vp["trades"]:
        return None
    ts = np.asarray(trades["ts_ms"], dtype=np.int64)
    px = np.asarray(trades["price"], dtype=float)[(ts >= start_ms) & (ts < end_ms)]
    return {
        "high": float(px.max()),
        "low": float(px.min()),
        "poc": vp["poc_mid"],
        "vwap": vp["vwap"],
        "volume": vp["total"],
        "delta": float(vp["delta"].sum()),
        "trades": vp["trades"],
    }


def price_at(k: Mapping[str, np.ndarray], asof: int) -> float | None:
    """Close of the last 1m bar that closed at or before ``asof`` and opened within 5 minutes of it."""
    m = (k["t"] + MIN_MS <= asof) & (k["t"] >= asof - 5 * MIN_MS)
    return float(k["c"][m][-1]) if m.any() else None


# ---------------------------------------------------------------- the dump and absorption


def find_dump(k: Mapping[str, np.ndarray], ck: SessionClock, block_high: float, block_low: float) -> tuple[str | None, int | None]:
    """(side, index into ``k``) of the first bar opening in [09:30, 10:00) ET that trades below the block low ('down')
    or above the block high ('up'); 'both' when one bar breaks both first; (None, None) without a dump."""
    for i in np.flatnonzero((k["t"] >= ck.open_at) & (k["t"] < ck.sweep_end)):
        dn, up = bool(k["l"][i] < block_low), bool(k["h"][i] > block_high)
        if dn and up:
            return "both", int(i)
        if dn or up:
            return ("down" if dn else "up"), int(i)
    return None, None


def absorption_minutes(
    k: Mapping[str, np.ndarray], start_idx: int, end_ms: int, side: str, block_high: float, block_low: float, open_at: int
) -> list[dict[str, Any]]:
    """One row per 1m bar from the dump bar (``start_idx``) while the bar closes by ``end_ms``. Each row uses only bars
    up to its own close. Fields: ``t`` (bar open ms), ``close``, ``ext`` (most extreme price since the dump in its
    direction), ``new_ext``, ``against`` (taker volume in the dump's direction: sells for 'down'), ``with_``,
    ``delta`` (taker buy - sell), ``cvd`` (from the 09:30 open), ``back_in_block`` (close back inside the block edge
    that was swept), ``since_ext`` (minutes since the last new extreme), ``state``:

    - ``push``: new extreme on at least the aggression of the previous new extreme (or the first one);
    - ``weakening``: new extreme on less aggression than at the previous new extreme (404 t.3);
    - ``absorbed``: no new extreme for ``ABSORB_QUIET_MIN`` minutes and the close back inside the block;
    - ``holding``: otherwise.

    Base units (BTC). Descriptive; no rule here was tested for an edge."""
    if side not in ("down", "up"):
        raise ValueError("side must be 'down' or 'up'")
    down = side == "down"
    delta_all = 2 * k["tb"] - k["v"]
    cvd_mask = k["t"] >= open_at
    rows: list[dict[str, Any]] = []
    ext: float | None = None
    last_against: float | None = None
    since = 0
    for i in range(start_idx, k["t"].size):
        if k["t"][i] + MIN_MS > end_ms:
            break
        lo, hi, c = float(k["l"][i]), float(k["h"][i]), float(k["c"][i])
        sells = float(k["v"][i] - k["tb"][i])
        buys = float(k["tb"][i])
        against, with_ = (sells, buys) if down else (buys, sells)
        cand = lo if down else hi
        new = ext is None or (cand < ext if down else cand > ext)
        if new:
            state = "push" if last_against is None or against >= last_against else "weakening"
            ext, last_against, since = cand, against, 0
        else:
            since += 1
        back = c > block_low if down else c < block_high
        if not new:
            state = "absorbed" if since >= ABSORB_QUIET_MIN and back else "holding"
        rows.append(
            {
                "t": int(k["t"][i]),
                "close": c,
                "ext": ext,
                "new_ext": new,
                "against": against,
                "with_": with_,
                "delta": float(delta_all[i]),
                "cvd": float(delta_all[cvd_mask & (k["t"] <= k["t"][i])].sum()),
                "back_in_block": back,
                "since_ext": since,
                "state": state,
            }
        )
    return rows


def session_summary(rows: Sequence[Mapping[str, Any]], side: str, block_high: float, block_low: float) -> dict[str, Any]:
    """``final_state``, ``first_absorbed_ms`` (first 'absorbed' minute or None), ``ext`` and ``depth_pct`` (how far the
    extreme went past the swept edge, decimal of the edge), ``minutes``."""
    if not rows:
        return {"final_state": None, "first_absorbed_ms": None, "ext": None, "depth_pct": None, "minutes": 0}
    ext = float(rows[-1]["ext"])
    edge = block_low if side == "down" else block_high
    depth = (edge - ext) / edge if side == "down" else (ext - edge) / edge
    first = next((int(r["t"]) for r in rows if r["state"] == "absorbed"), None)
    return {"final_state": rows[-1]["state"], "first_absorbed_ms": first, "ext": ext, "depth_pct": depth, "minutes": len(rows)}


# ---------------------------------------------------------------- walls


def walls_summary(
    events: Iterable[Sequence[Any]], *, asof: int, window_ms: int = DAY_MS, venues: Sequence[str] = WALL_VENUES
) -> dict[str, Any]:
    """Walls closed in ``[asof - window_ms, asof)`` per venue, from ``book_wall_event`` rows ``(venue, side, price,
    size_max, reason, close_ms)``: ``{venue}_consumed_{bid,ask}``, ``{venue}_pulled_{bid,ask}`` ('pulled_near': taken
    away close to the price), and the largest wall by USD (``size_max * price``) per side: ``{venue}_top_{side}_price``
    / ``_usd`` / ``_reason`` (None when there was none)."""
    out: dict[str, Any] = {}
    top: dict[tuple[str, str], tuple[float, float, str]] = {}
    for v in venues:
        for s in ("bid", "ask"):
            out[f"{v}_consumed_{s}"] = 0
            out[f"{v}_pulled_{s}"] = 0
    for venue, side, price, size_max, reason, close_ms in events:
        if venue not in venues or side not in ("bid", "ask") or not asof - window_ms <= int(close_ms) < asof:
            continue
        if reason == "consumed":
            out[f"{venue}_consumed_{side}"] += 1
        elif reason == "pulled_near":
            out[f"{venue}_pulled_{side}"] += 1
        usd = float(size_max) * float(price)
        if (venue, side) not in top or usd > top[(venue, side)][1]:
            top[(venue, side)] = (float(price), usd, str(reason))
    for v in venues:
        for s in ("bid", "ask"):
            p, usd, r = top.get((v, s), (None, None, None))
            out[f"{v}_top_{s}_price"], out[f"{v}_top_{s}_usd"], out[f"{v}_top_{s}_reason"] = p, usd, r
    return out


# ---------------------------------------------------------------- our liquidation stream

# BTC contracts in the store's ``liquidations.symbol`` (2026-10-17..12-20: Binance USD-M BTCUSDT / BTCUSDC / BTCUSD1 /
# BTCU, dated BTCUSDT_YYMMDD, COIN-M BTCUSD_PERP / BTCUSD_YYMMDD; Bybit BTCUSDT; OKX BTC-USDT-SWAP / BTC-USD-SWAP), as
# CoinGlass ``liquidations_BTC`` sums every BTC contract. Not BTCDOMUSDT (an index) nor ETHBTC.
BTC_LIQ_SYMBOL = re.compile(r"BTC(?:USD[TC1]?|U)(?:_(?:PERP|\d{6}))?|BTC-USD[TC]?-(?:SWAP|\d{6})")


def stream_liquidations(rows: Iterable[Mapping[str, Any]], start_ms: int, end_ms: int) -> dict[str, Any]:
    """Liquidations of BTC contracts (``BTC_LIQ_SYMBOL``) stored with ``start_ms <= ts * 1000 < end_ms``: ``long_usd``
    (side 'sell': a long was liquidated), ``short_usd`` (side 'buy'), ``n`` rows used. Rows are the store's
    ``liquidations`` columns (ts unix s, venue, symbol, side, qty, price, notional_usd, qty_src); Binance COIN-M rows
    stored before the 2026-12-05 fix are converted (``liquidation_rows.correct_binance_coinm``; ``coinm_corrected`` /
    ``coinm_dropped`` count the rows of the window it converted / left out, so a caller can say why a sum is lower),
    a non-finite or negative notional is skipped. A lower bound: Binance sends at most one liquidation per symbol per
    second and OKX's channel is not its total."""
    picked = [
        r
        for r in rows
        if isinstance(r.get("symbol"), str)
        and BTC_LIQ_SYMBOL.fullmatch(r["symbol"])
        and r.get("side") in ("buy", "sell")
        and isinstance(r.get("ts"), int)
        and not isinstance(r.get("ts"), bool)
        and start_ms <= r["ts"] * 1000 < end_ms
    ]
    fix = correct_binance_coinm(picked)
    out = {"long_usd": 0.0, "short_usd": 0.0, "n": 0, "coinm_corrected": fix.corrected, "coinm_dropped": fix.dropped}
    for r in fix.rows:
        usd = _finite(r.get("notional_usd"))
        if usd is None or usd < 0:
            continue
        out["long_usd" if r["side"] == "sell" else "short_usd"] += usd
        out["n"] += 1
    return out


def stream_link_gaps(coverage: Iterable[Mapping[str, Any]]) -> str | None:
    """Short reason naming each collector exchange whose connection journal shows a material gap in the window (rows of
    ``liquidation_feed.link_coverage``; the same rule as ``coverage_note``), or None. The newest 15 min and any time
    before an exchange's journal starts are not checked."""
    parts = []
    for c in coverage:
        if coverage_note([c]) is None:
            continue
        text = f"{c['exchange']} no link {c['not_connected_s'] / 3600:.1f} of {c['checked_s'] / 3600:.1f} h"
        if c["down_run_h"] >= DOWN_RUN_MIN_H:
            text += f" ({c['down_run_h']} h in a row)"
        parts.append(text)
    return "collector journal: " + "; ".join(parts) if parts else None


def stream_journal_unknown(coverage: Iterable[Mapping[str, Any]]) -> str | None:
    """Short reason naming each collector exchange whose connection journal does not cover the start of the checked
    window (``unknown_s > 0`` in rows of ``liquidation_feed.link_coverage``: its journal starts inside the window, or it
    has none), or None. ``stream_link_gaps`` does not check that time, so without this a partly unknown window would
    read as a number (review 2026-12-20 slice 4, item 5): conservative, the stream may well have run there."""
    parts = []
    for c in coverage:
        unknown = _finite(c.get("unknown_s"))
        if unknown is None or unknown <= 0:
            continue
        total = unknown + (_finite(c.get("checked_s")) or 0.0) + (_finite(c.get("pending_s")) or 0.0)
        if unknown >= total:
            parts.append(f"{c['exchange']} has no journal in the {total / 3600:.1f} h window")
        else:
            parts.append(f"{c['exchange']} journal starts {unknown / 3600:.1f} h into the {total / 3600:.1f} h window")
    return "collector journal: " + "; ".join(parts) + " (unknown, not checked)" if parts else None


STREAM_60M_MAX_LOST_S = 12 * 60  # 20 % of the 60 min window, the share of liquidation_feed.COVERAGE_GAP_FRAC
# A live run's 60 min figure (review 2026-12-20 slice 4, item 3): the collector stores a venue's rows in batches of 100 or
# at the end of its 600 s run, so Bybit's and OKX's last minutes are often not in the store yet at asof.
STREAM_LIVE_KEY = "liq_stream_60m_live"
STREAM_LIVE_NOTE = (
    "live: the collector writes rows at the end of its 10 min run; the last ~10 min may be absent (the backfill row has them)"
)
# A ``missing`` key ending so explains an empty cell that is a state, not a failed input (a factor its phase does not
# compute, no dump, no wall): the post leaves it out, the table keeps it (BACKLOG 21.12).
NOTE_SUFFIX = "_note"


def stream_window_gaps(
    hours: Iterable[tuple[Any, Any, Any]],
    first_hour: Mapping[str, Any],
    *,
    exchanges: Sequence[str],
    start_s: int,
    now_s: int,
    journal_now_s: int,
    lag_s: int = JOURNAL_LAG_S,
    max_lost_s: int = STREAM_60M_MAX_LOST_S,
) -> str | None:
    """Reason naming each collector exchange whose connection journal lost at least ``max_lost_s`` of link in the hours
    overlapping a short window ``[start_s, now_s)`` (the 60 min liquidation window), or None. ``stream_link_gaps`` needs
    a gap of a whole hour, so a 35-45 min stop inside a 60 min window passes it (review 2026-12-20 slice 4, item 2).
    ``hours``: (exchange, hour start, connected_s) rows; ``first_hour``: exchange -> its oldest journal hour;
    ``journal_now_s``: the wall clock of the run (unix s), which tells which hours the journal has closed.

    An hour the journal has closed (``h + HOUR_S <= journal_now_s - lag_s``) counts its whole loss, ``HOUR_S -
    connected_s``, even when it holds ``now_s`` (a backfill reads the asof hour complete; review 2026-12-20 slice 4,
    item 9). Only the hour still being written (a live run) counts the part up to ``now_s - lag_s`` minus its connected
    seconds (the collector journals an hour at the end of each 10 min run); there the connected seconds of the last run
    (up to 15 min after ``now_s - lag_s``) can hide a loss before them. The journal does not place a gap within its
    hour, so a loss just outside the window counts too: conservative. An hour with no row after the exchange's first
    journal hour counts as lost; the first hour (the journal starts inside it), an exchange without a journal and the
    newest ``lag_s`` are not checked here."""
    end = now_s - lag_s
    closed = journal_now_s - lag_s
    conn: dict[tuple[str, int], float] = {}
    for ex, h, c in hours:
        hv, cv = _finite(h), _finite(c)
        if isinstance(ex, str) and hv is not None and cv is not None:
            key = (ex, int(hv // HOUR_S * HOUR_S))
            conn[key] = conn.get(key, 0.0) + max(cv, 0.0)
    parts = []
    for ex in exchanges:
        first = _finite(first_hour.get(ex))
        if first is None:
            continue
        lost, h = 0.0, start_s // HOUR_S * HOUR_S
        while h < end:
            if h > first:
                top = h + HOUR_S if h + HOUR_S <= closed else min(h + HOUR_S, end)
                lost += max(0.0, top - h - min(conn.get((ex, h), 0.0), float(HOUR_S)))
            h += HOUR_S
        if lost >= max_lost_s:
            parts.append(f"{ex} lost {lost / 60:.0f} min of link in the journal hours over the window")
    if not parts:
        return None
    return "collector journal: " + "; ".join(parts) + f" (limit {max_lost_s // 60} min)"


# ---------------------------------------------------------------- spot and USD-M minutes


def merge_minutes(spot: Sequence[Mapping[str, Any]], perp: Sequence[Mapping[str, Any]], prefix: str = "perp_") -> list[dict[str, Any]]:
    """One row per minute ``t`` in either list, sorted by ``t``: the spot row's fields as they are and the perp row's
    fields under ``prefix`` (absent on a side that has no row for that minute; the two dumps may start at different
    minutes, or only one market may break its block)."""
    by_t: dict[int, dict[str, Any]] = {int(r["t"]): dict(r) for r in spot}
    for r in perp:
        row = by_t.setdefault(int(r["t"]), {"t": int(r["t"])})
        row.update({f"{prefix}{k}": v for k, v in r.items() if k != "t"})
    return [by_t[t] for t in sorted(by_t)]


# ---------------------------------------------------------------- the post


def _usd(x: float | None, *, signed: bool = True) -> str:
    if x is None:
        return "—"
    a = abs(x)
    s = f"{a / 1e9:.2f} млрд" if a >= 1e9 else f"{a / 1e6:.1f} млн" if a >= 1e6 else f"{a / 1e3:.0f} тис"
    return f"{('−' if x < 0 else '+') if signed else ''}${s}"


def _px(x: float | None) -> str:
    return "—" if x is None else f"{x:,.0f}".replace(",", " ")


def _imb(x: float | None) -> str:
    return "—" if x is None else f"{x:+.3f}"


def post_text(day: str, phases: Mapping[str, Mapping[str, Any]]) -> str:
    """Short Ukrainian post for the owner from the phase records ``{"factors": {...}, "missing": {...}, "asof": ms}``."""
    lines = [f"Детектор Savage · BTC · {day} (NYSE)"]
    pre = phases.get("pre_open")
    if pre:
        f = pre["factors"]
        lines.append(f"Перед відкриттям ({clock_label(pre['asof'])}): ціна {_px(f.get('price'))}.")
        for p, label in (("", "спот"), ("perp_", "перп USD-M")):
            lines.append(
                f"Блок 08:30–09:25 NY, {label}: {_px(f.get(f'{p}block_low'))}–{_px(f.get(f'{p}block_high'))},"
                f" POC {_px(f.get(f'{p}block_poc'))} ({f.get(f'{p}block_source') or 'нема'}),"
                f" дельта тейкерів {_btc(f.get(f'{p}block_delta_btc'))}."
            )
    for name, label in (("pre_open", "до відкриття"), ("evening", "ввечері")):
        ph = phases.get(name)
        if not ph:
            continue
        f = ph["factors"]
        if name == "evening":
            lines.append(
                f"Ввечері ({clock_label(ph['asof'])}): ціна {_px(f.get('price'))}, від відкриття {_pct(f.get('change_from_open'))}."
            )
        lines.append(
            f"Дельта ліквідності {label}, спот ±1 % CoinGlass (біди−аски)/(біди+аски): 1 д {_imb(f.get('cg_spot_r1_imb_1d'))},"
            f" 3 д {_imb(f.get('cg_spot_r1_imb_3d'))}; ±0.5 %: 1 д {_imb(f.get('cg_spot_r05_imb_1d'))}; перп ±1 %: 1 д {_imb(f.get('cg_fut_r1_imb_1d'))}."
        )
        consumed, pulled = (_walls_text(f, kind) for kind in ("consumed", "pulled"))
        lines.append(f"Стіни 24 год (Binance спот / перп), з'їдено біди·аски: {consumed}; знято біля ціни: {pulled}.")
        lines.append(
            f"Тейкери 60 хв (CoinGlass): спот {_usd(f.get('cg_taker_spot_delta_usd_60m'))}, перп {_usd(f.get('cg_taker_fut_delta_usd_60m'))};"
            f" ліквідації 60 хв: лонги {_usd(f.get('cg_liq_long_usd_60m'), signed=False)}, шорти {_usd(f.get('cg_liq_short_usd_60m'), signed=False)}"
            f" (наш стрім{' live, без останніх ~10 хв' if STREAM_LIVE_KEY in ph['missing'] else ''}:"
            f" лонги {_usd(f.get('liq_stream_long_usd_60m'), signed=False)},"
            f" шорти {_usd(f.get('liq_stream_short_usd_60m'), signed=False)})."
        )
    ses = phases.get("session")
    if ses:
        for p, label in (("", "Сесія"), ("perp_", "Перп USD-M")):
            lines.append(_session_line(label, ses, p))
    # Our book reasons (spot rows short of +-0.5 % on a thin day, no row in the last minutes) are the least telling: last.
    # The live note of our stream is in its line above, not a missing input; nor are the ``NOTE_SUFFIX`` states.
    miss = sorted(
        {f"{k}: {v}" for ph in phases.values() for k, v in ph["missing"].items() if k != STREAM_LIVE_KEY and not k.endswith(NOTE_SUFFIX)},
        key=lambda s: (s.startswith("book_"), s),
    )
    if miss:
        lines.append("Без даних: " + "; ".join(miss[:8]) + (f" (+{len(miss) - 8})" if len(miss) > 8 else "") + ".")
    lines.append("Опис, не сигнал: механічні правила відкриття NYSE на історії ✗ (nyse-dump, nyse-open-absorption).")
    return "\n".join(lines)


def _session_line(label: str, ses: Mapping[str, Any], p: str) -> str:
    """The session's dump and absorption state of one market (``p`` = factor prefix: '' spot, 'perp_' USD-M)."""
    f = ses["factors"]
    side = f.get(f"{p}dump_side")
    if side in ("down", "up") and f.get(f"{p}dump_ms") is not None:
        word = "вниз" if side == "down" else "вгору"
        absorbed = f.get(f"{p}first_absorbed_ms")
        return (
            f"{label}: винос {word} о {clock_label(f[f'{p}dump_ms'])} до {_px(f.get(f'{p}dump_ext'))}"
            f" ({_pct(f.get(f'{p}dump_depth_pct'))} за край блоку); стан на {clock_label(ses['asof'])}: {_num(f.get(f'{p}final_state'))}"
            + (f", поглинання з {clock_label(absorbed)}" if absorbed else "")
            + f"; ціна {_px(f.get(f'{p}price'))}."
        )
    if side == "both":
        return f"{label}: перша хвилина пробила обидва краї блоку, стан не рахуємо."
    if ses["missing"].get(f"{p}dump"):
        return f"{label}: без даних ({ses['missing'][f'{p}dump']})."
    return f"{label}: виносу за блок 09:30–10:00 NY не було."


def _num(x: Any) -> str:
    """The shared null formatter of the post: a dash, never 'None'."""
    return "—" if x is None else str(x)


def _walls_text(f: Mapping[str, Any], kind: str) -> str:
    """'bid·ask / bid·ask' wall counts of ``kind`` per venue of ``WALL_VENUES``, a dash for a missing count."""
    return " / ".join("·".join(_num(f.get(f"walls_{v}_{kind}_{s}")) for s in ("bid", "ask")) for v in WALL_VENUES)


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:+.2f} %"


def _btc(x: float | None) -> str:
    return "—" if x is None else f"{x:+.1f} BTC"
