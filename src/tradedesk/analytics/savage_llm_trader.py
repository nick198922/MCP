"""Item 13 of IDEA-20261219-savage-system: an LLM trader on Savage's rules (registration 28.12, no model call yet).

Pure functions only (no I/O, time is the event minute ``m`` passed in):

* ``rules_digest``: the rule column of the "## Правила" section of ``docs/knowledge/savage-system.md`` (no trade
  results, no counts, no stream ids, absolute BTC levels replaced by a placeholder);
* ``build_snapshot`` / ``render_snapshot``: an anonymous text snapshot of what he sees at the C1 event minute ``m``
  (every price as a signed % from ref = close(m-1), no dates, no absolute levels, no USD notionals); it reads bars
  of minutes <= m - 1, wall events closed by m (open walls: by their opening data only) and depth snapshots before m;
* ``build_prompt`` / ``prompt_sha256`` / ``leaks``: the frozen prompt, its hash and the leak check;
* ``parse_decision``: the model's JSON answer -> ``Decision`` (invalid -> None, counted as a skip by the runner);
* ``model_trade`` / ``base_trade`` / ``cost_r``: the R of the model's trade (one target, 100 %) and of the item-5
  management on the same event, with Bybit fee schedules;
* ``random_skip_means``: the null "skip at random with the model's entry share";
* fix round of critic B 28.12: ``minutes_covered`` (collector coverage), ``owner_answer`` / ``gate_problems`` (the
  run gate with the owner's second key), ``answer_problem`` (an isolated single-turn answer of the pinned model),
  ``net_bps`` / ``drop_top_abs`` / ``verdict`` (scale-free row, tail row and the registered decision rule) and
  ``design_effect`` (day clustering, measured on the item-5 base);
* round 2 of critic B 28.12: ``open_wall_deficit`` (walls lost by a collector restart), ``owner_status`` (the second
  key needs an answered option 1 / 2), ``failure_scope`` / ``spent_usd`` (run failures and the cap over the whole run),
  ``answer_conflicts`` / ``first_answers`` / ``forward_batch_days`` (append-only forward batches, one answer per
  event);
* round 3 of critic B 28.12: ``process_wide_coverage`` (a restart seen on one venue drops the open walls of all;
  venues whose deficit check has no power never show open walls), ``timeout_charge`` (a timed-out call is charged at
  the median cost of valid calls).

The rule set is frozen: the runner reads ``scripts/savage_llm_p13/rules.frozen.txt`` and checks it against
``RULES_SHA256``; the template and the system prompt are pinned by ``TEMPLATE_SHA256`` / ``SYSTEM_PROMPT_SHA256``
(a test fails on any edit: a new hash is a new registration).

Units: prices in USD only inside the functions; every number in the prompt is a % of ref, a ratio or a BTC size.
Rates are decimals (0.00055 = 0.055 %), the model's stop / target are in percent of entry (0.40 = 0.40 %).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np

from tradedesk.analytics import savage_setup_filter as ssf
from tradedesk.analytics.book_walls import MIN_LIFE_MS
from tradedesk.analytics.savage_entry_factors import ET, MINUTE_MS

PROMPT_VERSION = 6  # 6: round 5 (exact per-side match, "surplus_unexplained"); 5: round 4 (USD-M / spot open walls only at deficit 0, "deficit_unexplained"); 2: fix round of critic B 28.12 (ranges, session end, fates, wall ages, frozen rules); 3: round 2
# (open walls lost by a collector restart -> "даних нема", wall age labelled "since the collector saw it"); 4: round 3
# (a restart is process-wide; Bybit open walls never shown; a recovered wall living past m + 24 h -> "даних нема")
RULES_SHA256 = "f26be9785e881d7ee60a96eb627e5f24101a4ffda58e0824a9069f6f2968592d"  # rules.frozen.txt (utf-8 bytes)
GRACE_MS = 1_000  # a closed wall is known at close_ms + 1 s (fold / collector classification, as item 5)
# The collector drops 'withdrawn' walls that lived < MIN_LIFE_MS, so a wall open at m younger than that is in the store
# only if it was NOT withdrawn within 5 s, i.e. by its future (critic B 28.12, blocker 5): such walls are never shown.
MIN_OPEN_WALL_AGE_MS = MIN_LIFE_MS
WALL_RECENT_MIN = 30  # closed walls of the last 30 min are shown with their fate
OPEN_WALL_HORIZON_MS = 24 * 3600 * 1000  # open walls only from a source covering >= 24 h after m (registration)
WALL_MAX_DIST = 0.02  # walls within +-2 % of ref
MAX_WALLS = 12  # per venue, nearest first
BLOCK_FROM, BLOCK_TO = 61, 2  # block = bars m-61 .. m-2 (C1 of item 4)
PATH_5M_BARS = 48  # last 4 h as 5m bars
PATH_1M_BARS = 15
STOP_PCT_RANGE = (0.20, 3.0)  # >= 0.20 %: taker fees <= 0.55R (critic B 28.12, blocker 8; was 0.05)
TARGET_PCT_RANGE = (0.10, 10.0)
TARGET_MAX_MULT = 10.0  # target_pct <= 10 x stop_pct: one trade gives at most +10R gross
SESSION_END_ET = (15, 59)
WHY_MAX = 300
SIZE_CAP = 999  # BTC sizes above are printed as "> 999" (no 4-digit number may appear in the prompt)
WEEKDAYS = ("понеділок", "вівторок", "середа", "четвер", "п'ятниця", "субота", "неділя")


@dataclass(frozen=True)
class Fees:
    """Per-side rates on the notional of each part. ``entry`` for the entry, ``target`` for target fills, ``other``
    for stops and the time exit (registration item 13: Bybit taker 0.055 % everywhere; Bybit maker = entry and
    target 0.02 %, stop and time 0.055 %, rates only, no limit-fill model, as item 10)."""

    entry: float
    target: float
    other: float


BYBIT_TAKER = Fees(0.00055, 0.00055, 0.00055)
BYBIT_MAKER = Fees(0.0002, 0.0002, 0.00055)


# ---------------------------------------------------------------- rules text


_LEVEL_RE = re.compile(r"\b\d{1,3}(?:[   ]\d{3})+\b|\b\d{4,}\b")


def rules_digest(md: str) -> str:
    """Rule column of every table row of the "## Правила" section (up to the next "## " heading), under its "### "
    subheading; counts, examples, stream ids and the intro paragraph are dropped; absolute levels (64 000, 64500)
    become "<круглий рівень>"."""
    lines = md.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == "## Правила")
    except StopIteration as e:
        raise ValueError("no '## Правила' section") from e
    out: list[str] = []
    for ln in lines[start + 1 :]:
        if ln.startswith("## "):
            break
        if ln.startswith("### "):
            out.append(ln[4:].strip() + ":")
        elif ln.startswith("|") and not ln.startswith("|---") and not ln.startswith("| правило"):
            cell = ln.strip("|").split("|")[0].strip()
            if cell:
                out.append("- " + _LEVEL_RE.sub("<круглий рівень>", cell))
    return "\n".join(out)


# ---------------------------------------------------------------- snapshot


@dataclass(frozen=True)
class Wall:
    """One wall event (fold or collector ``book_wall_event``): ``close_ms`` None = not closed in the source."""

    venue: str
    side: str  # bid / ask
    price: float
    open_ms: int
    close_ms: int | None
    size_open: float
    size_max: float
    reason: str | None


@dataclass(frozen=True)
class SnapshotInputs:
    """Everything the snapshot may read at event minute ``m`` (epoch minute of the entry bar).

    ``bars``: 1m USD-M bars by epoch minute -> (open, high, low, close, quote volume), UTC days D-1 and D at least;
    only minutes <= m - 1 are read. ``taker``: named taker imbalances in [-1, 1] over windows ending at m (None =
    no data). ``poc60_offset``: (close(m-1) - POC) / close(m-1) of USD-M aggTrades [m-60, m) (item-4 P7 before the
    side sign). ``large15``: net share of large USD-M taker runs (P6 before the sign); ``vol_ratio``: P5 (log).
    ``spot_book``: fold rows of minutes m-1 and m-16 (``bid_usd_05`` ... as in the fold) or None. ``walls``: by
    venue label; None = the venue has no data for this event. ``open_walls_ok``: by venue, whether the source covers
    >= 24 h after m (else open walls are not shown, only closed ones). ``depth``: USD-M bookDepth +-1 % snapshots
    (ts seconds, bid notional, ask notional) or None. ``session_end``: (hour, minute) ET of the time-exit bar of the
    day (15:59, 12:59 on early closes: the same minute ``score`` exits at)."""

    m: int
    bars: Mapping[int, Sequence[float]]
    taker: Mapping[str, float | None] = field(default_factory=dict)
    poc60_offset: float | None = None
    large15: float | None = None
    vol_ratio: float | None = None
    spot_book: Mapping[int, Mapping] | None = None
    walls: Mapping[str, Sequence[Wall] | None] = field(default_factory=dict)
    open_walls_ok: Mapping[str, bool] = field(default_factory=dict)
    depth: Sequence[tuple[int, float, float]] | None = None
    session_end: tuple[int, int] = SESSION_END_ET


def minutes_covered(present: Sequence[int] | set[int], lo: int, hi: int) -> bool:
    """True if every epoch minute in [lo, hi) is in ``present`` (collector minute rows); an empty range is covered."""
    s = present if isinstance(present, set) else set(present)
    return all(k in s for k in range(lo, hi))


def open_wall_deficit(row: tuple[int | None, int | None], restored: tuple[int, int], next_short: int | None) -> tuple[int | None, bool]:
    """(deficit, lost) of the walls open in the collector's memory at m against the stored events (critic B 28.12, round 2,
    N-B1). ``row`` = (walls_bid, walls_ask) of the ``book_depth_minute`` row of minute m (the collector's own causal count);
    ``restored`` = (bid, ask) counts of ``book_wall_event`` rows with open_ms <= m < close_ms on that venue, any distance;
    ``next_short`` = ``short_walls`` of the next row (an upper bound of the withdrawn walls younger than 5 s, never stored).
    deficit = sum over sides of max(0, row - restored); ``lost`` when it exceeds ``next_short``: walls open at m were lost
    (a collector restart writes no open wall), so the open-wall list of the venue is unknown. A row without counts ->
    (None, True)."""
    wb, wa = row
    if wb is None or wa is None:
        return None, True
    deficit = max(0, int(wb) - restored[0]) + max(0, int(wa) - restored[1])
    return deficit, deficit > int(next_short or 0)


def open_wall_surplus(row: tuple[int | None, int | None], restored: tuple[int, int]) -> int | None:
    """Walls restored from the events beyond the collector's own count at m (critic B 28.12, round 5, R5-B1): sum over
    sides of max(0, restored - row); None for a row without counts. ``open_wall_deficit`` clips this to 0 per side, so a
    surplus on a side could hide a wall missing on the same side (one extra restored wall + one wall without an event row
    -> deficit 0). On USD-M 12 of 115 "ok" events had a surplus with no explained mechanism, hence a strict venue shows
    open walls only at an exact per-side match (``strict_deficit_status``)."""
    wb, wa = row
    if wb is None or wa is None:
        return None
    return max(0, restored[0] - int(wb)) + max(0, restored[1] - int(wa))


# Statuses of `collector_coverage` that keep the open walls of a venue (critic B 28.12, round 3: T-B1, T-B4).
RESTART_PROCESS = "restart_lost_process"  # restart_lost seen on another venue of the same process (one service)
UNVERIFIED = "unverified"  # the venue's deficit check has no power (Bybit: dozens of short walls per minute)
LONG_OPEN = "long_open"  # a recovered wall open at m closed after m + 24 h: showing the rest would leak its life
# Round 4 (R4-B1): on a venue whose deficit check has power (USD-M, spot) any deficit > 0 that is not restart_lost (the
# short_walls allowance absorbed it) may be a wall still open at the snapshot or dropped by a restart after m + 24 h (no
# event row): open walls "даних нема", per venue only (a venue with deficit 0 has its own open walls complete).
DEFICIT_UNEXPLAINED = "deficit_unexplained"
# Round 5 (R5-B1): on a strict venue restored walls beyond the minute row on any side (the restored set depends on later
# closes) -> open walls "даних нема", this venue only.
SURPLUS_UNEXPLAINED = "surplus_unexplained"
# Statuses whose "даних нема" depends on what happened after m (a wall's life past m + 24 h, the set of later closes):
# the L2 report counts the events with any of them and gives the result without them as well (R4-B1, R5-B1).
FUTURE_DEPENDENT = (LONG_OPEN, DEFICIT_UNEXPLAINED, SURPLUS_UNEXPLAINED)


def strict_deficit_status(deficit: int | None, lost: bool, strict: bool, surplus: int | None = 0) -> str | None:
    """Coverage status from the deficit check of one venue (R4-B1, R5-B1), or None when it leaves the venue "ok" (the
    long_open check follows). ``lost`` -> "restart_lost" (spreads to the other venues in ``process_wide_coverage``). On a
    ``strict`` venue open walls are shown only at an exact per-side match of the minute row and the restored walls: a
    deficit > 0 that the ``short_walls`` allowance absorbed -> ``DEFICIT_UNEXPLAINED``, else a surplus > 0 ->
    ``SURPLUS_UNEXPLAINED`` (neither spreads); on a non-strict venue (Bybit, open walls never shown anyway) the
    allowance stands and a surplus is ignored."""
    if lost:
        return "restart_lost"
    if strict and deficit:
        return DEFICIT_UNEXPLAINED
    if strict and surplus:
        return SURPLUS_UNEXPLAINED
    return None


def future_dependent(cov: Mapping[str, str]) -> bool:
    """True if any venue's open walls are "даних нема" for a reason that depends on the future (``FUTURE_DEPENDENT``)."""
    return any(s in FUTURE_DEPENDENT for s in cov.values())


def process_wide_coverage(
    cov: Mapping[str, str], ok: Mapping[str, bool], unverified: Sequence[str]
) -> tuple[dict[str, str], dict[str, bool]]:
    """Coverage after the process-wide rules (T-B1). The collector's venues run in one process, so ``restart_lost`` on any
    venue means the walls of every venue open at m may have been dropped by the same restart: each venue still "ok"
    becomes ``RESTART_PROCESS``. A venue in ``unverified`` (its own deficit check cannot detect a restart) that is still
    "ok" becomes ``UNVERIFIED``. In both cases its open walls are "даних нема"; other statuses are kept."""
    lost = any(s == "restart_lost" for s in cov.values())
    cov2, ok2 = dict(cov), dict(ok)
    for k, s in cov.items():
        if s != "ok":
            continue
        if lost:
            cov2[k], ok2[k] = RESTART_PROCESS, False
        elif k in unverified:
            cov2[k], ok2[k] = UNVERIFIED, False
    return cov2, ok2


def _pct(x: float, ref: float) -> float:
    return 100.0 * (x - ref) / ref


def _bars_before(bars: Mapping[int, Sequence[float]], m: int, a: int, b: int) -> list[tuple[int, Sequence[float]]]:
    """Bars of minutes a .. b (inclusive) that exist, all < m."""
    return [(k, bars[k]) for k in range(a, min(b, m - 1) + 1) if k in bars]


def depth_imbalance(depth: Sequence[tuple[int, float, float]] | None, m: int, minutes: int) -> float | None:
    """Mean (bid - ask) / (bid + ask) of +-1 % snapshots with ts in [m*60 - minutes*60, m*60); None if fewer than
    half the expected 30-s snapshots are present."""
    if not depth:
        return None
    lo, hi = (m - minutes) * 60, m * 60
    vals = [(b - a) / (b + a) for ts, b, a in depth if lo <= ts < hi and b + a > 0]
    return float(np.mean(vals)) if len(vals) >= minutes else None


def _wall_rows(walls: Sequence[Wall], m: int, ref: float, open_ok: bool) -> tuple[list[dict], list[dict]]:
    t = m * MINUTE_MS
    still, recent = [], []
    for w in walls:
        dist = (w.price - ref) / ref
        if abs(dist) > WALL_MAX_DIST or w.open_ms >= t:
            continue
        if w.close_ms is not None and w.close_ms + GRACE_MS <= t:
            if w.close_ms >= t - WALL_RECENT_MIN * MINUTE_MS:
                recent.append(
                    {"side": w.side, "dist_pct": 100 * dist, "size": w.size_max, "fate": w.reason, "ago_min": (t - w.close_ms) // MINUTE_MS}
                )
        elif open_ok and w.close_ms is not None and w.close_ms <= t + OPEN_WALL_HORIZON_MS and t - w.open_ms >= MIN_OPEN_WALL_AGE_MS:
            # open at m: only data known when it appeared (price, size at opening, age); never size_max / fate
            still.append({"side": w.side, "dist_pct": 100 * dist, "size": w.size_open, "age_min": (t - w.open_ms) // MINUTE_MS})
    still.sort(key=lambda r: abs(r["dist_pct"]))
    recent.sort(key=lambda r: r["ago_min"])
    return still[:MAX_WALLS], recent[:MAX_WALLS]


def _imb(row: Mapping | None, band: str) -> float | None:
    if not isinstance(row, Mapping):
        return None
    b, a = row.get(f"bid_usd_{band}"), row.get(f"ask_usd_{band}")
    return None if b is None or a is None or b + a <= 0 else (b - a) / (b + a)


def build_snapshot(inp: SnapshotInputs) -> dict:
    """Structured anonymous snapshot at minute m (relative numbers only). Raises ValueError without bar m-1 or the
    full block. Never reads a bar >= m, a wall closed after m (except opening data of open walls) or depth at >= m."""
    m, bars = inp.m, inp.bars
    if m - 1 not in bars:
        raise ValueError("bar m-1 is missing")
    ref = float(bars[m - 1][3])
    blk = _bars_before(bars, m, m - BLOCK_FROM, m - BLOCK_TO)
    if len(blk) != BLOCK_FROM - BLOCK_TO + 1:
        raise ValueError("block bars are missing")
    b_hi, b_lo = max(r[1] for _, r in blk), min(r[2] for _, r in blk)
    last = bars[m - 1]
    dt_et = datetime.fromtimestamp(m * 60, tz=UTC).astimezone(ET)
    et_min = dt_et.hour * 60 + dt_et.minute
    day_start = int(datetime(dt_et.year, dt_et.month, dt_et.day, tzinfo=ET).timestamp()) // 60
    utc_day_start = (m // 1440) * 1440
    eh, em = inp.session_end
    snap: dict = {
        "time": {
            "weekday": WEEKDAYS[dt_et.weekday()],
            "min_from_nyse_open": et_min - (9 * 60 + 30),
            "session_end_et": f"{eh:02d}:{em:02d}",
            "min_to_session_end": (eh * 60 + em) - et_min,
        },
        "block": {
            "high_pct": _pct(b_hi, ref),
            "low_pct": _pct(b_lo, ref),
            "range_pct": 100 * (b_hi - b_lo) / ref,
            "sweep_below_pct": 100 * (b_lo - last[2]) / ref,  # > 0: bar m-1 went below the block low by that much
            "sweep_above_pct": 100 * (last[1] - b_hi) / ref,
            "poc60_pct": None if inp.poc60_offset is None else -100 * inp.poc60_offset,
        },
    }
    levels: dict[str, float | None] = {}
    for name, start in (("utc_day_open", utc_day_start), ("ny_midnight_open", day_start)):
        levels[name] = _pct(bars[start][0], ref) if start in bars and start < m else None
    prev = _bars_before(bars, m, utc_day_start - 1440, utc_day_start - 1)
    levels["prev_utc_day_high"] = _pct(max(r[1] for _, r in prev), ref) if len(prev) >= 1380 else None
    levels["prev_utc_day_low"] = _pct(min(r[2] for _, r in prev), ref) if len(prev) >= 1380 else None
    today = _bars_before(bars, m, utc_day_start, m - 1)
    levels["today_high"] = _pct(max(r[1] for _, r in today), ref) if today else None
    levels["today_low"] = _pct(min(r[2] for _, r in today), ref) if today else None
    # Only the NEAREST multiple of 500 (and whether it is a whole thousand): two round levels would give their spacing
    # and so the absolute price (500 / price). Names carry no digits (leak check: no 4-digit number).
    lo500 = math.floor(ref / 500) * 500
    near = lo500 if ref - lo500 <= lo500 + 500 - ref else lo500 + 500
    levels["nearest_round_level"] = _pct(near, ref)
    snap["round_level_is_thousand"] = near % 1000 == 0
    snap["levels"] = levels
    p5 = []
    for i in range(PATH_5M_BARS, 0, -1):
        grp = _bars_before(bars, m, m - 5 * i, m - 5 * i + 4)
        if len(grp) == 5:
            p5.append(
                [
                    _pct(grp[0][1][0], ref),
                    _pct(max(r[1] for _, r in grp), ref),
                    _pct(min(r[2] for _, r in grp), ref),
                    _pct(grp[-1][1][3], ref),
                    sum(r[4] for _, r in grp),
                ]
            )
        else:
            p5.append(None)
    vols = [r[4] for r in p5 if r is not None]
    mv = float(np.mean(vols)) if vols else 0.0
    snap["path_5m"] = [None if r is None else [*r[:4], (r[4] / mv if mv > 0 else None)] for r in p5]
    snap["path_1m"] = [
        None if k not in bars else [_pct(bars[k][0], ref), _pct(bars[k][1], ref), _pct(bars[k][2], ref), _pct(bars[k][3], ref)]
        for k in range(m - PATH_1M_BARS, m)
    ]
    snap["flow"] = {
        **{k: inp.taker.get(k) for k in sorted(inp.taker)},
        "large_taker_net_share_usdm_15m": inp.large15,
        "volume_15m_vs_24h_median": None if inp.vol_ratio is None else math.exp(inp.vol_ratio),
    }
    sb = inp.spot_book or {}
    r1, r16 = sb.get(m - 1), sb.get(m - 16)
    p8, p8_16 = _imb(r1, "05"), _imb(r16, "05")
    snap["spot_book"] = {
        "imb_05_now": p8,
        "imb_1_now": _imb(r1, "1"),
        "imb_05_change_15m": None if p8 is None or p8_16 is None else p8 - p8_16,
        "walls_bid_count": None if not isinstance(r1, Mapping) else r1.get("walls_bid"),
        "walls_ask_count": None if not isinstance(r1, Mapping) else r1.get("walls_ask"),
    }
    snap["liquidity_delta_usdm_1pct"] = {f"{h}h": depth_imbalance(inp.depth, m, h * 60) for h in (1, 24, 72)}
    snap["walls"] = {}
    for venue in sorted(inp.walls):
        ws = inp.walls[venue]
        if ws is None:
            snap["walls"][venue] = None
            continue
        still, recent = _wall_rows(ws, m, ref, bool(inp.open_walls_ok.get(venue)))
        snap["walls"][venue] = {"open": still if inp.open_walls_ok.get(venue) else None, "closed_last_30m": recent}
    return snap


def _f(x: float | None, nd: int = 2, sign: bool = True) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "н/д"
    return f"{x:+.{nd}f}" if sign else f"{x:.{nd}f}"


def _size(x: float) -> str:
    return f"> {SIZE_CAP}" if x > SIZE_CAP else f"{x:.0f}"


# Every reason of book_walls.REASONS (and the fold's 'traded') in words; 'gap' is "unknown", not an event (critic B
# 28.12, item 9).
_FATE = {
    "consumed": "з'їдена угодами",
    "traded": "з'їдена угодами",
    "withdrawn": "знята далеко від ціни",
    "pulled_near": "знята, коли ціна була ближче 0.1 % до неї",
    "out_of_view": "вийшла з видимої частини стакана (ціна відійшла), не знята",
    "gap": "доля невідома (розрив даних)",
}


def render_snapshot(s: dict) -> str:
    """Text of a snapshot (Ukrainian labels, every price as % from the current price)."""
    t, b, lv = s["time"], s["block"], s["levels"]
    out = [
        "Усі ціни — у % від поточної ціни (close останньої закритої хвилини), знак «+» = вище.",
        f"Час: {t['weekday']}; хвилин від відкриття NYSE (09:30 ET): {t['min_from_nyse_open']:+d}; "
        f"кінець сесії і примусовий вихід сьогодні — {t['session_end_et']} ET, до нього хвилин: {t['min_to_session_end']}.",
        f"Блок (хвилини −61…−2): хай {_f(b['high_pct'])} %, лой {_f(b['low_pct'])} %, діапазон {_f(b['range_pct'], sign=False)} %; "
        f"POC USD-M за 60 хв {_f(b['poc60_pct'])} %.",
        f"Остання хвилина вийшла за лой блока на {_f(b['sweep_below_pct'], 3)} %, за хай блока на {_f(b['sweep_above_pct'], 3)} % (> 0 = винос).",
        "Рівні: " + "; ".join(f"{k} {_f(v)} %" for k, v in lv.items()) + ".",
        f"Найближчий круглий рівень (кратний 500) — {'ціла тисяча' if s['round_level_is_thousand'] else 'половина тисячі'}.",
        "Шлях ціни, 5m за останні 4 год (open, high, low, close у %, обсяг / середній обсяг 4 год), від старих до нових:",
    ]
    out += ["  " + ("н/д" if r is None else " ".join(_f(x) for x in r[:4]) + f" v{_f(r[4], 2, False)}") for r in s["path_5m"]]
    out.append("Останні 15 хвилин 1m (open, high, low, close у %):")
    out += ["  " + ("н/д" if r is None else " ".join(_f(x, 3) for x in r)) for r in s["path_1m"]]
    out.append("Тейкери (купівлі − продажі) / сума, у USD-нотіоналі: " + "; ".join(f"{k} {_f(v)}" for k, v in s["flow"].items()) + ".")
    sb = s["spot_book"]
    out.append(
        f"Стакан спота Binance: дисбаланс бідів і асків ±0.5 % {_f(sb['imb_05_now'])}, ±1 % {_f(sb['imb_1_now'])}, зміна ±0.5 % за 15 хв "
        f"{_f(sb['imb_05_change_15m'])}; великих лімітних заявок за порогом згортки (інший поріг, ніж у стін колектора нижче): бідів "
        f"{sb['walls_bid_count'] if sb['walls_bid_count'] is not None else 'н/д'}, "
        f"асків {sb['walls_ask_count'] if sb['walls_ask_count'] is not None else 'н/д'}."
    )
    ld = s["liquidity_delta_usdm_1pct"]
    out.append("Дельта ліквідності USD-M ±1 % (біди − аски) / сума, середнє: " + "; ".join(f"{k} {_f(v)}" for k, v in ld.items()) + ".")
    for venue, w in s["walls"].items():
        if w is None:
            out.append(f"Стіни {venue}: даних нема.")
            continue
        if w["open"] is None:
            out.append(f"Стіни {venue}, відкриті зараз: даних нема.")
        else:
            out.append(
                f"Стіни {venue}, відкриті зараз (розмір — при появі, лише старші за 5 с; вік — з моменту, коли колектор її побачив): "
                + (
                    "немає"
                    if not w["open"]
                    else "; ".join(f"{r['side']} {_f(r['dist_pct'])}% {_size(r['size'])} BTC, вік {r['age_min']} хв" for r in w["open"])
                )
            )
        recent = w["closed_last_30m"]
        out.append(
            f"Стіни {venue}, закриті за 30 хв (розмір — максимальний): "
            + (
                "немає"
                if not recent
                else "; ".join(
                    f"{r['side']} {_f(r['dist_pct'])}% {_size(r['size'])} BTC, {_FATE.get(r['fate'] or '', r['fate'] or 'н/д')}, {r['ago_min']} хв тому"
                    for r in recent
                )
            )
        )
    return "\n".join(out)


# ---------------------------------------------------------------- prompt

PROMPT_TEMPLATE = """You are a discretionary BTC intraday trader who follows the rule set below (a trader's own rules, in Ukrainian).
A liquidity sweep has just happened: the last closed 1m bar went beyond the high or the low of the preceding 1-hour block.
Decide now whether to open a BTCUSDT perpetual position at market (entry = the open of the next minute, about the current
price) or to skip. Fees: 0.055 % per side (taker).
Trade management is fixed and differs from the rule set: one stop and one take-profit for the whole position, no partial
exits, no break-even move, no re-entry. The position closes at the stop, at the take-profit or at the session end given in
the snapshot (New York time), whichever comes first.
Allowed values: stop_pct from 0.20 to 3.0; target_pct from 0.10 to 10.0 and at most 10 times stop_pct. An answer outside
these ranges or outside the JSON format below counts as a skip.
You see an anonymous snapshot: every price is a % from the current price; there are no dates and no absolute levels.
Walls are large resting limit orders seen by a collector; a venue without data says so ("даних нема"), which means
unknown, not absent.

RULES:
{rules}

SNAPSHOT:
{snapshot}

Answer with ONE JSON object and nothing else:
{{"action": "enter" or "skip", "side": "long" or "short" or null, "stop_pct": distance from entry to the stop in % of
entry (e.g. 0.40) or null, "target_pct": distance from entry to the single take-profit in % of entry or null,
"confidence": number from 0 to 1, "why": "at most 300 characters"}}"""
TEMPLATE_SHA256 = "dc8e690c5cbd4a415dd063c5c82eee5925c7c5e3abdcccde1f83891c78e2b10c"

# The whole system prompt of the `claude -p` call (replaces the default coding prompt; critic B 28.12, blocker 2).
SYSTEM_PROMPT = (
    "You are a trading decision function. You have no tools. Read the user's message and reply with exactly one JSON "
    "object in the requested format, nothing else."
)
SYSTEM_PROMPT_SHA256 = "a0a49ab6404751cab593df58927206c8f7f8f5aa2ae088bc7d3d329c9cd85f64"


def build_prompt(snapshot_text: str, rules_text: str) -> str:
    return PROMPT_TEMPLATE.format(rules=rules_text, snapshot=snapshot_text)


def prompt_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_LEAK_PATTERNS = (
    ("4+ digit number", re.compile(r"\d{4,}")),
    ("thousands-separated number", re.compile(r"\d{1,3}[   ,]\d{3}\b")),
    ("date", re.compile(r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b")),
    ("year", re.compile(r"\b20[0-9]{2}\b")),
    (
        "month name",
        re.compile(
            r"(?i)\b(january|february|march|april|june|july|august|september|october|november|december|"
            r"січ|лют|берез|квіт|травн|черв|лип|серп|вересн|жовт|листопад|грудн|январ|феврал|апрел|июн|июл|август|сентябр|октябр|ноябр|декабр)"
        ),
    ),
)


def leaks(text: str) -> list[str]:
    """Names of leak patterns found in ``text`` (empty = clean): any 4-digit number (absolute price, year), dates and
    month names."""
    return [name for name, rx in _LEAK_PATTERNS if rx.search(text)]


# ---------------------------------------------------------------- answer


@dataclass(frozen=True)
class Decision:
    action: str  # enter / skip
    side: int  # +1 long, -1 short, 0 for a skip
    stop_pct: float | None
    target_pct: float | None
    confidence: float
    why: str


def _finite_number(x: object) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool) and math.isfinite(x)


def parse_decision(raw: str) -> Decision | None:
    """The first JSON object in ``raw`` -> Decision, or None if it breaks the schema (the runner counts it as a skip
    with reason 'invalid'). An entry needs a side and stop / target inside the registered ranges."""
    i, j = raw.find("{"), raw.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        d = json.loads(raw[i : j + 1])
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("action") not in ("enter", "skip"):
        return None
    conf = d.get("confidence")
    if not _finite_number(conf) or not 0 <= conf <= 1:
        return None
    why = str(d.get("why") or "")[:WHY_MAX]
    if d["action"] == "skip":
        return Decision("skip", 0, None, None, float(conf), why)
    raw_side = d.get("side")
    side = {"long": 1, "short": -1}.get(raw_side) if isinstance(raw_side, str) else None  # a list / dict is unhashable
    sp, tp = d.get("stop_pct"), d.get("target_pct")
    if side is None or not all(_finite_number(x) for x in (sp, tp)):
        return None
    if not (STOP_PCT_RANGE[0] <= sp <= STOP_PCT_RANGE[1] and TARGET_PCT_RANGE[0] <= tp <= TARGET_PCT_RANGE[1]):  # type: ignore[operator]
        return None
    if tp > TARGET_MAX_MULT * sp:  # type: ignore[operator]
        return None
    return Decision("enter", side, float(sp), float(tp), float(conf), why)  # type: ignore[arg-type]


# ---------------------------------------------------------------- trades


def cost_r(entry: float, dist: float, fills: Sequence[ssf.Fill], fees: Fees, slip: float = 0.0) -> float:
    """Sum(fee * fill notional) / (entry notional * dist); target kinds pay ``fees.target``, the rest ``fees.other``.
    ``slip`` (decimal, 0.0002 = 2 bp) is an adverse price slippage on every non-target exit (stop, time): the stress row
    of the registration (critic B 28.12, blocker 8)."""
    c = fees.entry * entry + sum((fees.target if f.kind in ssf.TARGET_KINDS else fees.other + slip) * f.share * f.price for f in fills)
    return c / (entry * dist)


def model_trade(bars: ssf.Ohlc, m: int, d: Decision, end_minute: int, fees: Fees, slip: float = 0.0) -> tuple[float, float]:
    """(R gross, cost R) of the model's trade: market entry at open(m), stop at entry * (1 - side * stop_pct / 100),
    100 % at the target, else the item-5 bar walk (stop first in a bar touching both) and the close of the
    ``end_minute`` bar. Reads bars m .. last exit only. ``slip``: see ``cost_r``."""
    if d.action != "enter":
        raise ValueError("model_trade needs an entry")
    entry = bars.bar(m)[0]
    dist, tgt = d.stop_pct / 100, d.target_pct / 100  # type: ignore[operator]
    s = d.side
    lv = ssf.Levels(entry, dist, dist, entry * (1 - s * dist), entry * (1 + s * tgt), entry * (1 + s * tgt))
    fills, _ = ssf.walk(bars, m, s, lv, end_minute, t1_share=1.0, first_target=m)
    r = sum(f.share * s * (f.price - entry) for f in fills) / (entry * dist)
    return r, cost_r(entry, dist, fills, fees, slip)


def base_trade(bars: ssf.Ohlc, m: int, side: int, end_minute: int, fees: Fees) -> tuple[float, float]:
    """(R gross, cost R) of the item-5 management (stop max(dn, 0.43 %), 90 % at 1.5R, rest BE / 3R) on the event's
    own side, taker entry at open(m), with ``fees``."""
    t = ssf.simulate_trade(bars, m, side, end_minute)
    assert t is not None  # the taker variant always fills
    return t.r_gross, cost_r(t.levels.entry, t.levels.dist, t.fills, fees)


def random_skip_means(r: Sequence[float], k: int, *, n_draw: int = 10_000, seed: int = 20261228) -> np.ndarray:
    """Means of ``k`` events drawn without replacement from ``r`` (the base R of every event), ``n_draw`` times: the
    null "skip at random with the model's entry share"."""
    a = np.asarray(r, dtype=float)
    if not 0 < k <= a.size:
        raise ValueError("k must be in 1 .. len(r)")
    rng = np.random.default_rng(seed)
    return np.array([a[rng.choice(a.size, size=k, replace=False)].mean() for _ in range(n_draw)])


def mde(sd: float, design: float, n: int, z_sum: float = 3.08) -> float:
    """z_sum * SD * sqrt(design) / sqrt(n); 3.08 = 2.24 (two-sided 97.5 %) + 0.84 (power 80 %)."""
    return float("nan") if n <= 0 else z_sum * sd * math.sqrt(design) / math.sqrt(n)


# ---------------------------------------------------------------- fix round of critic B 28.12


def net_bps(net_r: float, stop_pct: float) -> float:
    """Net result of one entry in bp of the entry notional: R * stop distance (stop_pct is in %, so R * stop_pct * 100)."""
    return net_r * stop_pct * 100.0


def drop_top_abs(values: Sequence[float], k: int = 3) -> list[int]:
    """Indices of ``values`` without the ``k`` largest |value| (ties: the earlier index is dropped first)."""
    order = sorted(range(len(values)), key=lambda i: (-abs(values[i]), i))
    drop = set(order[:k])
    return [i for i in range(len(values)) if i not in drop]


def verdict(look: str, n_entries: int, lo: float, hi: float, ex_top3_mean: float, fwd_point: float | None = None) -> str:
    """Registered decision rule (card, item 13). L1: < 30 entries -> ◯; upper CI < 0 -> ✗; lower CI > 0 and the mean
    without the three largest |R| > 0 -> "✓ попередній"; lower CI > 0 on the tail only -> ◯; else ◯. L2: ✓ needs
    lower CI > 0, mean without the top 3 > 0 and the forward-only point > 0."""
    if look not in ("L1", "L2"):
        raise ValueError("look must be L1 or L2")
    if look == "L1" and n_entries < 30:
        return "◯ мало входів (< 30), чекаємо L2"
    if hi < 0:
        return "✗"
    if lo > 0 and ex_top3_mean <= 0:
        return "◯ плюс лише на хвості (без трьох найбільших |R| ≤ 0)"
    if look == "L1":
        return "✓ попередній (лише L2 може дати ✓)" if lo > 0 else "◯ чекаємо L2"
    if lo > 0 and fwd_point is not None and fwd_point > 0:
        return "✓"
    return f"◯ E[R] ≥ {hi:+.2f}R відкинуто" if lo <= 0 else "◯ точкова оцінка форварду ≤ 0"


def design_effect(day_r: Sequence[float], day_n: Sequence[float], *, seed: int = 20261228, n_boot: int = 10_000) -> dict:
    """Day-bootstrap SE of the ratio Sum R / Sum n (per-day sums and counts; days without trades included); draws
    with no trade are dropped. ``design_effect_trades`` turns it into the design effect."""
    r, n = np.asarray(day_r, dtype=float), np.asarray(day_n, dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, r.size, size=(n_boot, r.size))
    rs, ns = r[idx].sum(axis=1), n[idx].sum(axis=1)
    ok = ns > 0
    return {"boot_se": float(np.std(rs[ok] / ns[ok], ddof=1)), "n_boot_used": int(ok.sum())}


def design_effect_trades(days: Sequence, trades: Sequence[tuple[object, float]], *, seed: int = 20261228, n_boot: int = 10_000) -> dict:
    """SD of per-trade R, naive SE = SD / sqrt(n), day-bootstrap SE of the mean and their ratio squared (the design
    effect of registration item 13, measured on the item-5 base of the same events; critic B 28.12, item 14)."""
    idx = {d: i for i, d in enumerate(days)}
    r, n = np.zeros(len(days)), np.zeros(len(days))
    for d, x in trades:
        r[idx[d]] += x
        n[idx[d]] += 1
    vals = np.array([x for _, x in trades], dtype=float)
    sd = float(np.std(vals, ddof=1))
    naive = sd / math.sqrt(vals.size)
    b = design_effect(r, n, seed=seed, n_boot=n_boot)
    return {"n": int(vals.size), "sd": sd, "naive_se": naive, **b, "design_effect": (b["boot_se"] / naive) ** 2}


def _section(questions_md: str, qid: str) -> list[str]:
    lines = questions_md.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.startswith(f"## {qid}:"))
    except StopIteration:
        return []
    out = []
    for ln in lines[start + 1 :]:
        if ln.startswith("## "):
            break
        out.append(ln)
    return out


def owner_answer(questions_md: str, qid: str) -> str:
    """Text after "Відповідь власника:" in the section ``## <qid>:`` of docs/QUESTIONS.md (up to the next "## "), stripped;
    "" when the section or the answer is missing."""
    out: list[str] = []
    grab = False
    for ln in _section(questions_md, qid):
        if ln.startswith("Відповідь власника:"):
            grab = True
            out.append(ln[len("Відповідь власника:") :])
        elif grab:
            out.append(ln)
    return "\n".join(out).strip()


def owner_status(questions_md: str, qid: str) -> str:
    """Value of the "Статус:" line of the section ``## <qid>:`` ("" when missing)."""
    return next((ln[len("Статус:") :].strip() for ln in _section(questions_md, qid) if ln.startswith("Статус:")), "")


APPROVAL_ENV = "SAVAGE_LLM_RUN_APPROVED"
APPROVAL_QID = "Q-20261228-1"
APPROVING_OPTIONS = ("1", "2")  # Q-20261228-1: 1) agents run it (the owner sets the variable), 2) Claude in his session
_OPTION_RE = re.compile(r"^\s*(?:варіант\s*)?(\d+)(?!\d)", re.IGNORECASE)


def approval_problems(env_value: str | None, answer: str, status: str = "") -> list[str]:
    """The owner's second key: the environment variable set only by the owner (his session, or by him for the agents
    under option 1), ``Статус: answered`` and an answer that starts with option 1 or 2 of Q-20261228-1 ("4) відкласти" is
    not an approval; critic B 28.12, blocker 1 and round 2, N3). Needed by ``probe`` and ``run``."""
    probs = []
    if env_value != APPROVAL_QID:
        probs.append(f"{APPROVAL_ENV} is not {APPROVAL_QID!r} (set only by the owner)")
    if not answer:
        probs.append(f"no owner answer to {APPROVAL_QID} in docs/QUESTIONS.md")
    else:
        opt = _OPTION_RE.match(answer)
        if not opt or opt.group(1) not in APPROVING_OPTIONS:
            probs.append(f"the owner's answer to {APPROVAL_QID} does not start with option 1 or 2")
    if not status.lower().startswith("answered"):
        probs.append(f"{APPROVAL_QID} status is {status!r}, not 'answered'")
    return probs


RUN_REG_KEYS = ("snapshots_sha256", "registration_commit", "cli_version", "model_ids", "call_sha256")
L1_SNAPSHOTS = "snapshots_test.jsonl"


def registered_sha(run_reg: Mapping, snap_name: str) -> str | None:
    """sha256 pinned in run_reg.json for a snapshot file: the L1 file, or a forward batch of ``forward_batches``."""
    if snap_name == L1_SNAPSHOTS:
        return run_reg.get("snapshots_sha256")
    return next((b.get("sha256") for b in run_reg.get("forward_batches") or [] if b.get("file") == snap_name), None)


def gate_problems(
    run_reg: Mapping,
    *,
    model: str,
    env_value: str | None,
    answer: str,
    status: str,
    snap_sha: str,
    snap_name: str,
    ancestor_ok: bool,
    code_unchanged: bool,
    cli_version: str | None,
    call_sha: str,
) -> list[str]:
    """Reasons ``run`` must refuse (empty = may call the model): the owner's key, every RUN_REG field committed, the
    snapshot file (L1 or a registered forward batch), the registration commit an ancestor of HEAD, the item-13 code
    unchanged since it, the pinned CLI version, model ID and call spec."""
    probs = approval_problems(env_value, answer, status)
    missing = [k for k in RUN_REG_KEYS if not run_reg.get(k)]
    if missing:
        return probs + [f"RUN_REG[{k!r}] is not committed yet" for k in missing]
    if not run_reg["model_ids"].get(model):
        probs.append(f"RUN_REG model ID for {model!r} is not pinned")
    pinned = registered_sha(run_reg, snap_name)
    if not pinned:
        probs.append(f"snapshot file {snap_name!r} is not registered in RUN_REG")
    elif snap_sha != pinned:
        probs.append(f"snapshot file {snap_name!r} differs from its sha256 in RUN_REG")
    if not ancestor_ok:
        probs.append("registration commit is not an ancestor of HEAD")
    if not code_unchanged:
        probs.append("item-13 code changed since the registration commit (or is uncommitted)")
    if cli_version != run_reg["cli_version"]:
        probs.append(f"claude CLI version {cli_version!r} is not the pinned {run_reg['cli_version']!r}")
    if call_sha != run_reg["call_sha256"]:
        probs.append("call spec (flags, system prompt) differs from RUN_REG")
    return probs


def answer_problem(ans: Mapping, model_id: str, call_sha: str) -> str | None:
    """Why a cached answer is not a valid single-turn answer of the pinned model with the pinned call (None = valid);
    an invalid answer counts as a skip with that reason (critic B 28.12, blockers 2 and 12)."""
    if ans.get("failed") or ans.get("is_error"):
        return "failed"
    if ans.get("call_sha256") != call_sha:
        return "call"
    if ans.get("num_turns") != 1:
        return "turns"
    if set(ans.get("modelUsage") or {}) != {model_id}:
        return "model"
    return None


# ---------------------------------------------------------------- round 2 of critic B 28.12: run / score / forward


# A failure that is not about one prompt: the plan window or the weekly limit, authentication, the network, an overloaded
# API. Such an error stops the run with nothing written, so the next run continues (N-B2).
_GLOBAL_ERROR_RE = re.compile(
    r"(?i)limit|quota|credit|billing|auth|log ?in|unauthori[sz]ed|forbidden|\b40[13]\b|\b429\b|\b529\b|overloaded|api key|"
    r"network|connection|ENOTFOUND|ECONNRE"
)


def failure_scope(env: Mapping) -> str | None:
    """None for a valid envelope; "global" for an error not tied to the prompt (no envelope: non-JSON output, the CLI
    missing, a non-zero exit without JSON; or a limit / auth / network text); "prompt" for any other error (a timeout,
    a CLI error envelope)."""
    if not env.get("is_error"):
        return None
    if env.get("no_envelope"):
        return "global"
    return "global" if _GLOBAL_ERROR_RE.search(str(env.get("result") or "")) else "prompt"


RETRY_PAUSES_S = (30, 120)  # pauses before attempts 2 and 3 (N-B2)


def timeout_charge(ledger: Sequence[Mapping]) -> float:
    """USD-equivalent charged to a timed-out attempt (N8: the CLI may have spent the call without reporting it): the
    median ``total_cost_usd`` of the valid attempts in the ledger so far (not errors, not timeouts), 0 before any."""
    costs = [float(x.get("total_cost_usd") or 0.0) for x in ledger if not x.get("is_error") and not x.get("timeout")]
    return float(np.median(costs)) if costs else 0.0


def spent_usd(ledger: Sequence[Mapping], answers: Sequence[Mapping]) -> float:
    """Cost already spent on a model in USD-equivalent, for the hard cap over the whole run, not one launch (N-B3): the
    ledger (one line per attempt, every launch, also attempts whose answer was never written) or, if larger, the sum of
    ``cost_usd_attempts`` (else ``total_cost_usd``) of the answer files."""
    led = sum(float(x.get("total_cost_usd") or 0.0) for x in ledger)
    ans = sum(float(x.get("cost_usd_attempts", x.get("total_cost_usd")) or 0.0) for x in answers)
    return max(led, ans)


def answer_conflicts(recs: Sequence[Mapping], answered: Mapping[tuple[str, int], set[str]]) -> list[tuple[str, int]]:
    """(day, m) of snapshot records that already have an answer under ANOTHER prompt sha256 (``answered`` maps (day, m)
    to the prompt sha256 of the answer files): ``run`` refuses them, an event is never asked twice (N-B5)."""
    out = []
    for r in recs:
        key = (str(r["day"]), int(r["m"]))
        if answered.get(key, set()) - {r["prompt_sha256"]}:
            out.append(key)
    return out


def first_answers(recs: Sequence[Mapping], answers: Mapping[str, Mapping]) -> tuple[list[tuple[Mapping, Mapping | None]], int]:
    """One (record, answer or None) per (day, m), in the order of ``recs``; with several records of one event (a rebuilt
    snapshot) the one whose answer was written FIRST (``at``, then record order) is kept (N-B5). Returns the pairs and
    the count of dropped duplicate records."""
    by: dict[tuple[str, int], list[int]] = {}
    for i, r in enumerate(recs):
        by.setdefault((str(r["day"]), int(r["m"])), []).append(i)
    keep = []
    for idx in by.values():
        answered = [i for i in idx if recs[i]["prompt_sha256"] in answers]
        if answered:
            keep.append(min(answered, key=lambda i: (str(answers[recs[i]["prompt_sha256"]].get("at") or "~"), i)))
        else:
            keep.append(idx[0])
    keep.sort()
    return [(recs[i], answers.get(recs[i]["prompt_sha256"])) for i in keep], len(recs) - len(keep)


FORWARD_LAG_DAYS = 2  # a forward batch is built no earlier than its last day + 2 (24 h horizon, Vision bookDepth)


def forward_batch_days(nyse_days: Sequence, prev_last, to, today) -> list:
    """NYSE days of the next append-only forward batch: after ``prev_last`` (the last day of the previous batch, None for
    the first) up to ``to``. Raises ValueError when ``to`` is not after ``prev_last``, when ``today`` < to + 2 days or
    when the batch would be empty (N-B5)."""
    if prev_last is not None and to <= prev_last:
        raise ValueError(f"forward batch must end after the previous batch ({prev_last})")
    if today < to + timedelta(days=FORWARD_LAG_DAYS):
        raise ValueError(f"forward batch ending {to} may be built from {to + timedelta(days=FORWARD_LAG_DAYS)}")
    days = [d for d in nyse_days if (prev_last is None or d > prev_last) and d <= to]
    if not days:
        raise ValueError("forward batch has no NYSE day")
    return days
