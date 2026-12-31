"""Collector health: share of the expected snapshots each collector stored over the last days (pure: no I/O, time
passed in).

Docs: docs/ideas/IDEA-20261102-standing-improvements.md, item 5. The forwards rest on these tables, so a silent gap is
lost weeks. For every read-only job switched on in ``deploy/features.env``, and for the jobs the collector runs by
default without a line there (``default_on``: ``atm_term``, ``basis``, ``funding``, ``supply``, ``traders``,
``trader_positions``; counted unless features.env sets their switch off), a :class:`Spec` says which table it writes,
how its rows map to a time ``stamp`` (unix seconds) and the cadence it promises: one snapshot per UTC-aligned bucket of
``period_s`` seconds, due ``due_s`` seconds after the bucket's start. A series (the job, or one of its ``groups``: a
currency, a venue, a strategy) is checked from the later of the window start and its first stored stamp, so a job
switched on recently is not counted for days before it existed; a bucket that is not due yet is not expected. A venue
that the job's ``_VENUES`` switch in features.env leaves out is not expected either (:func:`spec_groups`; for now only
``book_walls``).

The cadences are read from the collectors and the schema (each spec's ``note`` says where). Assumptions:

* ``liquidations`` is a stream, not a snapshot: a venue's UTC hour counts when it has at least one liquidation. A calm
  hour may honestly have none (Bybit carries only BTC/ETH/SOL: 164 of 168 hours on 26.10-02.11), so its share can sit a
  little under 100 % without a fault.
* ``pm_gap`` ticks every 3600 s from the service start (not hour-aligned, plus the run time), so about one UTC hour in a
  hundred has no snapshot without a fault.
* ``option_xvenue`` reads the nearest daily expiry 2-20 h away, which exists only from 12:00 to 06:00 UTC: hours 06-11
  UTC are not expected. Only ``mode = 'hourly'`` rows count (minute rows are triggered, not scheduled).
* ``paper_carry``: a cycle (00/08/16 UTC) counts only with status ``done``; ``skipped`` (missed) and ``failed`` are gaps.
* ``trader_positions`` is a change log (store ``record_trader_positions``): an hour counts when at least one watched
  position changed. With ~200 Hyperliquid and ~200 Polymarket accounts watched that is every hour (167 of 168 hours for
  Hyperliquid on 29.10-05.11), but an hour without any change would read as a gap. From schema 42 (2026-11-25) every
  Hyperliquid run also re-writes each position worth >= $2.5M, so a quiet Hyperliquid hour is rarer still. The HLP
  vaults the same job polls (venue ``hyperliquid_hlp``, item 471) are a series of their own, read from the run's poll
  markers (``trader_polls.ok = 1``), so they can neither fill a gap of the watched accounts nor hide their own stop.
* ``traders`` and ``supply`` run every ``collect_*_seconds`` from the service start (not aligned to the day) and key
  their rows by the UTC day of the run; a day is due by its end.
* ``assistant_paper`` (a paper trade only on a trigger) and ``plan_resolve`` (scores existing plans, writes nothing in a
  quiet hour) have no cadence and are listed in :data:`NOT_CHECKED`.

Alarm (:func:`brief_line`): a series below :data:`THRESHOLD` of its expected buckets, a trailing gap (its latest
buckets missing for at least :data:`STALE_S`, or its latest daily / 8 h bucket, and no snapshot stored after them),
a series with no row at all, or a series that could not be read. A series that has written again in a bucket not due
yet is not "missing now": its run counts as an ordinary gap.

``assistant_snapshot`` writes a JSON file, not a table, so it has no :class:`Spec`: :func:`snapshot_line` checks the
file's own ``asof_utc`` against twice the job's cadence (item 101 of the standing card).

The DB file's size, the free space of its volume and the DB's growth over 7 days are checked by :func:`disk_health`
(item 129): named when less than 15 % or 5 GB is free or the volume would fill within 60 days at the current growth.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

MINUTE = 60
HOUR = 3_600
DAY = 86_400
WINDOW_DAYS = 7
THRESHOLD = 0.90  # share of the expected snapshots below which the morning brief names the series
STALE_S = 3 * HOUR  # a trailing gap at least this long (hourly / minute series) is named even when the share is fine
MAX_BRIEF_ITEMS = 4  # series named in the brief's line; the rest is counted
_DAY_TS = "CAST(strftime('%s', {}) AS INTEGER)"  # a 'YYYY-MM-DD' column -> unix seconds of its 00:00 UTC


@dataclass(frozen=True)
class Spec:
    """One collector job's promise. ``ts_sql`` / ``group_col`` / ``where`` are SQL fragments the read-only loader
    (scripts/collector_health.py) puts into a SELECT; nothing here runs them."""

    name: str  # job name as in collector/scheduler.py
    flag: str  # environment switch of the job (config.Settings), as it would be set in deploy/features.env
    table: str
    ts_sql: str  # expression giving the row's stamp, unix seconds
    period_s: int  # one snapshot expected per UTC-aligned bucket of this length
    due_s: int  # seconds after a bucket's start by which its snapshot should be stored
    group_col: str | None = None
    groups: tuple[str, ...] = ("",)  # series checked separately ('' = the whole table)
    where: str = "1 = 1"
    hours_utc: frozenset[int] | None = None  # buckets expected only when their start hour (UTC) is in this set
    note: str = ""
    default_on: bool = False  # the collector runs it unless ``flag`` is set off (no line in features.env needed)
    # A TRADEDESK_*_VENUES switch that can turn some venues of the job off, and (job venue as written there, group as
    # stored in the table) pairs; without the switch in features.env every group of ``groups`` is expected.
    venues_flag: str | None = None
    venue_groups: tuple[tuple[str, str], ...] = ()


SPECS: tuple[Spec, ...] = (
    Spec(
        "pm_gap", "TRADEDESK_PM_GAP_ENABLED", "pm_gap_snapshot", "ts", HOUR, HOUR,
        note="job every 3600 s (collector/pm_gap.py); one snapshot per UTC hour",
    ),
    Spec(
        "paper_carry", "TRADEDESK_PAPER_CARRY_ENABLED", "cp_cycle", "cycle_ts / 1000", 8 * HOUR, 2 * HOUR,
        group_col="strategy", groups=("A", "B"), where="status = 'done'",
        note="funding cycles 00/08/16 UTC (cp_cycle.cycle_ts, ms); done ~10-20 min after; skipped/failed = gap",
    ),
    Spec(
        "forecast_log", "TRADEDESK_PAPER_FORECAST_LOG_ENABLED", "forecast_log", _DAY_TS.format("day"), DAY, 11 * HOUR,
        group_col="asset", groups=("BTC", "ETH"),
        note="one issue per UTC day and asset from 09:00 UTC (collector/forecast_log.py DECISION_HOUR_UTC), hourly job",
    ),
    Spec(
        "radar_archive", "TRADEDESK_COLLECT_RADAR_ENABLED", "radar_surface", _DAY_TS.format("day"), DAY, 22 * HOUR,
        group_col="asset", groups=("BTC", "ETH"),
        note="surface at 19:00 UTC, frozen after a 60 min lag (analytics/radar.due_days), hourly job",
    ),
    Spec(
        "option_xvenue", "TRADEDESK_COLLECT_OPTION_XVENUE_ENABLED", "option_xvenue_snapshot", "ts", HOUR, HOUR,
        group_col="currency", groups=("BTC", "ETH"), where="mode = 'hourly'",
        hours_utc=frozenset((*range(0, 6), *range(12, 24))),
        note="hourly snapshot of the daily expiry 2-20 h away (TAU_MIN/MAX_HOURS): none 06-11 UTC",
    ),
    Spec(
        "tradfi_spread", "TRADEDESK_COLLECT_TRADFI_SPREAD_ENABLED", "tradfi_spread", "ts", MINUTE, 2 * MINUTE,
        note="one snapshot a minute (collect_tradfi_spread_seconds = 60)",
    ),
    Spec(
        "flow_snapshot", "TRADEDESK_COLLECT_FLOW_SNAPSHOT_ENABLED", "flow_snapshot", "ts", HOUR, HOUR,
        note="ts = start of the UTC hour; job ticks every 10 min",
    ),
    Spec(
        "liquidations", "TRADEDESK_COLLECT_LIQUIDATIONS_ENABLED", "liquidations", "ts", HOUR, HOUR,
        group_col="venue", groups=("binanceusdm", "bybit", "okx"),
        note="WebSocket stream (VENUES=binance,bybit,okx); an hour counts with >= 1 liquidation; calm hours can be empty",
    ),
    Spec(
        "book_walls", "TRADEDESK_COLLECT_BOOK_WALLS_ENABLED", "book_depth_minute", "ts", MINUTE, 2 * MINUTE,
        group_col="venue", groups=("binanceusdm", "bybit", "binance", "coinbase", "okx", "bybit_spot"),
        note="WebSocket book streams (VENUES=binance,bybit,binance_spot,coinbase,okx_spot,bybit_spot; venue binance = "
        "spot, okx = OKX spot); one depth row per symbol and minute; a run restart or a resync can skip a minute; a venue "
        "switched off in _VENUES is not expected",
        venues_flag="TRADEDESK_COLLECT_BOOK_WALLS_VENUES",
        venue_groups=(
            ("binance", "binanceusdm"), ("bybit", "bybit"), ("binance_spot", "binance"), ("coinbase", "coinbase"),
            ("okx_spot", "okx"), ("bybit_spot", "bybit_spot"),
        ),  # fmt: skip
    ),
    Spec(
        "cycle_regime_log", "TRADEDESK_COLLECT_CYCLE_REGIME_ENABLED", "cycle_regime_log", _DAY_TS.format("date"), DAY,
        DAY + HOUR, group_col="base", groups=("BTC",),
        note="one row per closed UTC day, written from 00:05 UTC of the next day",
    ),
    Spec(
        "coinalyze_history", "TRADEDESK_COLLECT_COINALYZE_HISTORY_ENABLED", "coinalyze_history", "ts", DAY,
        DAY + 3 * HOUR, group_col="symbol", groups=("BTCUSDT_PERP.A", "ETHUSDT_PERP.A", "BTCUSDT.6", "ETHUSDT.6"),
        note="daily bar (ts = 00:00 UTC) first asked 02:00 UTC next day (SETTLE_SECONDS), hourly job; any metric counts",
    ),
    Spec(
        "coingecko_trending", "TRADEDESK_COLLECT_COINGECKO_TRENDING_ENABLED", "coingecko_trending", "ts", HOUR, HOUR,
        note="one snapshot per UTC hour (ts = its start), job ticks every 10 min",
    ),
    Spec(
        "option_legs", "TRADEDESK_COLLECT_OPTION_LEGS_ENABLED", "option_leg_snapshot", _DAY_TS.format("day"), DAY,
        10 * HOUR, group_col="currency", groups=("BTC", "ETH"),
        note="one snapshot per UTC day and currency from 09:00 UTC, job ticks every 10 min",
    ),
    Spec(
        "hl_oi_cap", "TRADEDESK_COLLECT_HL_OI_CAP_ENABLED", "hl_oi_cap_snapshot", "ts", HOUR, HOUR,
        note="one snapshot per UTC hour (ts = its start), job ticks every 10 min",
    ),
    Spec(
        "hip4", "TRADEDESK_COLLECT_HIP4_ENABLED", "hip4_snapshot", "ts", HOUR, HOUR,
        group_col="underlying", groups=("BTC", "ETH", "SOL", "HYPE"),
        note="job every 1800 s from the service start (collector/hip4.py), ts = run time; a UTC hour counts with >= 1 row "
        "per series; the series are those listed on 2026-12-31: one Hyperliquid drops shows here as a gap",
    ),
    Spec(
        "margin_borrow", "TRADEDESK_COLLECT_MARGIN_BORROW_ENABLED", "margin_borrow_snapshot", "ts", HOUR, HOUR + 20 * MINUTE,
        note="one snapshot per UTC hour of Binance's calculationTime (~5 min behind the clock), job ticks every 10 min",
    ),
    Spec(
        "pm_cpi_snapshot", "TRADEDESK_COLLECT_PM_CPI_ENABLED", "pm_cpi_snapshot", _DAY_TS.format("day"), DAY, 17 * HOUR,
        where="n_quoted > 0 AND cf_last_day_year IS NOT NULL AND cf_last_day_month IS NOT NULL",
        note="one row per UTC day, weekends and US holidays included (status 'stale'), from the 15:30-17:00 window "
        "(late fill to 21:00); a day counts only with quoted Polymarket books and both nowcast files kept readable "
        "(stored or referenced by sha, last daily point read; raw bytes that do not parse, e.g. an HTML page, do not "
        "count): neither is archived anywhere else",
    ),
    # On by default with the collector (collector/scheduler.build_default_scheduler; no line in features.env).
    Spec(
        "atm_term", "TRADEDESK_COLLECTOR_ENABLED", "atm_term", "ts", HOUR, HOUR,
        group_col="currency", groups=("BTC", "ETH"), default_on=True,
        note="job every 300 s (collect_atm_term_seconds), ts = run time; a UTC hour counts with >= 1 snapshot",
    ),
    Spec(
        "basis", "TRADEDESK_COLLECTOR_ENABLED", "basis_hist", "ts", HOUR, HOUR,
        group_col="currency", groups=("BTC", "ETH"), default_on=True,
        note="job every 300 s (collect_basis_seconds), ts = run time; a UTC hour counts with >= 1 snapshot",
    ),
    Spec(
        "funding", "TRADEDESK_COLLECTOR_ENABLED", "funding_hist", "ts", HOUR, HOUR,
        group_col="venue", groups=("binanceusdm", "bybit", "okx", "hyperliquid", "deribit"), default_on=True,
        note="job every 3600 s from the service start (not hour-aligned, like pm_gap); a venue that fails is skipped silently",
    ),
    Spec(
        "supply", "TRADEDESK_COLLECT_SUPPLY_ENABLED", "supply_snapshot", _DAY_TS.format("day"), DAY, DAY, default_on=True,
        note="CoinGecko snapshot keyed by the UTC day of the run, job every 86400 s from the service start",
    ),
    Spec(
        "traders", "TRADEDESK_COLLECT_TRADERS_ENABLED", "trader_snapshot", _DAY_TS.format("day"), DAY, DAY,
        group_col="venue", groups=("hyperliquid", "polymarket", "polymarket_crypto"), default_on=True,
        note="leaderboards keyed by the UTC day of the run (collect_traders_seconds from the service start); one venue "
        "failing only logs a warning",
    ),
    Spec(
        "trader_positions", "TRADEDESK_COLLECT_TRADERS_ENABLED", "trader_positions", "ts", HOUR, HOUR,
        group_col="venue", groups=("hyperliquid", "polymarket"), default_on=True,
        note="hourly change log (plus HL positions >= $2.5M at every run); an hour counts with >= 1 row; both Polymarket "
        "boards stored as 'polymarket'; HLP vaults ('hyperliquid_hlp') are not counted here",
    ),
    Spec(  # the same job: the HLP vaults it polls under their own venue (item 471), read from the poll markers
        "trader_positions", "TRADEDESK_COLLECT_TRADERS_ENABLED", "trader_polls", "ts", HOUR, HOUR,
        group_col="venue", groups=("hyperliquid_hlp",), where="ok = 1", default_on=True,
        note="HLP parent and child vaults, polled every run whatever their rank; an hour counts when >= 1 vault was "
        "polled ok (trader_polls, not the change log, so quiet vaults are no gap)",
    ),
)  # fmt: skip

NOT_CHECKED: dict[str, str] = {
    "TRADEDESK_ASSISTANT_PAPER_ENABLED": "event-driven: a paper trade is booked only on a trigger, no cadence",
    "TRADEDESK_PAPER_PLAN_RESOLVE_ENABLED": "scores stored plans; writes nothing in an hour without a resolution",
    "TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED": "event-driven: a margin_signal_event row only when an alt passes the "
    "scanner rule; its input, margin_borrow_snapshot, has its own Spec",
}


def enabled_specs(switches: Mapping[str, str], specs: Iterable[Spec] = SPECS) -> list[Spec]:
    """The specs whose switch is on (``1`` / ``true`` / ``yes`` / ``on``) in ``switches`` (parsed features.env). A
    ``default_on`` spec counts when its switch is absent; set to anything else there, it is off (as config.Settings
    reads it). The owner's /etc/tradedesk-mcp.env is not read here."""

    def on(s: Spec) -> bool:
        v = switches.get(s.flag)
        return s.default_on if v is None else str(v).strip().lower() in ("1", "true", "yes", "on")

    return [s for s in specs if on(s)]


def spec_groups(spec: Spec, switches: Mapping[str, str]) -> tuple[str, ...]:
    """The series of ``spec`` expected under ``switches`` (parsed features.env): all of ``groups``, except that a job
    with a ``venues_flag`` set there expects only the groups of the venues it lists (comma-separated, as the collector's
    scheduler reads it: trimmed, case-insensitive)."""
    v = switches.get(spec.venues_flag) if spec.venues_flag else None
    if v is None:
        return spec.groups
    on = {x.strip().lower() for x in str(v).split(",") if x.strip()}
    keep = {group for venue, group in spec.venue_groups if venue in on}
    return tuple(g for g in spec.groups if g in keep)


def expected_buckets(spec: Spec, start: int, now: int) -> list[int]:
    """Starts of the buckets that should hold a snapshot: aligned to ``period_s``, starting at or after ``start``, due by
    ``now`` (start + ``due_s`` <= now) and, with ``hours_utc``, starting in one of those UTC hours."""
    p = spec.period_s
    b = -(-start // p) * p  # first aligned bucket at or after start
    out: list[int] = []
    while b + spec.due_s <= now:
        if spec.hours_utc is None or (b % DAY) // HOUR in spec.hours_utc:
            out.append(b)
        b += p
    return out


def series_health(
    spec: Spec,
    group: str,
    stamps: Iterable[int],
    first_ts: int | None,
    last_ts: int | None,
    now: int,
    window_days: int = WINDOW_DAYS,
) -> dict[str, Any]:
    """Health of one series. ``stamps``: its row stamps (unix s) in the window; ``first_ts`` / ``last_ts``: its earliest
    and latest stamp ever (None = no row at all). Keys: ``label``, ``status`` ('ok' | 'low' | 'stale' | 'never' |
    'new'), ``share`` (present / expected; None when nothing is expected yet), ``expected``, ``present``, ``gaps``
    (runs of missing buckets), ``longest_gap_s``, ``longest_gap_start``, ``trailing_gap_s`` (the missing run that
    reaches the last expected bucket, 0 = none or when ``last_ts`` already lies in a later bucket that is not due yet,
    i.e. the series has recovered), ``since`` (first bucket checked), ``first_ts``, ``last_ts``."""
    label = f"{spec.name}:{group}" if group else spec.name
    p = spec.period_s
    out: dict[str, Any] = {
        "name": spec.name, "group": group, "label": label, "period_s": p, "first_ts": first_ts, "last_ts": last_ts,
        "share": None,
        "expected": 0, "present": 0, "gaps": 0, "longest_gap_s": 0, "longest_gap_start": None, "trailing_gap_s": 0,
        "since": None,
    }  # fmt: skip
    if first_ts is None:
        return out | {"status": "never"}
    start = max(now - window_days * DAY, (first_ts // p) * p)
    exp = expected_buckets(spec, start, now)
    have = {(int(s) // p) * p for s in stamps}
    out["since"] = exp[0] if exp else start
    if not exp:
        return out | {"status": "new"}
    runs: list[list[int]] = []  # [first missing bucket, number of buckets]
    prev_missing = False
    for b in exp:
        if b in have:
            prev_missing = False
            continue
        if prev_missing:
            runs[-1][1] += 1
        else:
            runs.append([b, 1])
        prev_missing = True
    present = len(exp) - sum(n for _, n in runs)
    longest = max(runs, key=lambda r: r[1]) if runs else None
    trailing = runs[-1][1] * p if runs and prev_missing else 0
    if trailing and last_ts is not None and (int(last_ts) // p) * p > exp[-1]:
        # A snapshot already sits in a later bucket that is not due yet: the series is back, so the run is a closed
        # gap (still in ``gaps`` / ``longest_gap_s``), not "missing now" (05.11: Polymarket traders after the v2 fix).
        trailing = 0
    share = present / len(exp)
    stale = trailing >= (p if p >= 8 * HOUR else STALE_S)
    status = "low" if share < THRESHOLD else ("stale" if stale else "ok")
    return out | {
        "status": status, "share": share, "expected": len(exp), "present": present, "gaps": len(runs),
        "longest_gap_s": longest[1] * p if longest else 0, "longest_gap_start": longest[0] if longest else None,
        "trailing_gap_s": trailing,
    }  # fmt: skip


def error_health(spec: Spec, group: str, why: str) -> dict[str, Any]:
    """A series that could not be read (table missing, query failed): status 'error' with the reason."""
    label = f"{spec.name}:{group}" if group else spec.name
    return {"name": spec.name, "group": group, "label": label, "status": "error", "error": why, "share": None}


def alarms(results: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The series the morning brief should name: below the threshold, a trailing gap, no row at all, unreadable."""
    return [r for r in results if r.get("status") in ("low", "stale", "never", "error")]


def fmt_dur(seconds: float) -> str:
    """Ukrainian duration: '45 хв', '6 год', '2.5 дн'."""
    minutes = max(1, round(seconds / MINUTE))
    if minutes < 60:  # 3570-3599 s round to 60 minutes: shown as '1 год', not '60 хв'
        return f"{minutes} хв"
    if seconds < 2 * DAY:
        return f"{seconds / HOUR:.0f} год"
    return f"{seconds / DAY:.1f} дн"


def fmt_ts(ts: int | None, period_s: int = HOUR) -> str:
    """'02.11 05:00 UTC' (or '02.11' for daily series); '—' without a time."""
    if ts is None:
        return "—"
    d = datetime.fromtimestamp(ts, UTC)
    return d.strftime("%d.%m") if period_s >= DAY else d.strftime("%d.%m %H:%M UTC")


def _pct(x: float) -> str:
    """Share in whole percent, rounded down so 0.899 never shows as 90 %."""
    return f"{math.floor(x * 100 + 1e-9)} %"


def describe(r: Mapping[str, Any]) -> str:
    """One series in Ukrainian for the brief: why it is named and its last snapshot."""
    st, label = r.get("status"), str(r.get("label"))
    if st == "error":
        return f"{label} не перевірено ({r.get('error')})"
    if st == "never":
        return f"{label}: жодного запису"
    p = int(r.get("period_s") or HOUR)
    parts = [f"{label} {_pct(r['share'])}"]
    if r.get("trailing_gap_s"):
        parts.append(f"немає {fmt_dur(r['trailing_gap_s'])} поспіль")
    elif r.get("longest_gap_s"):
        parts.append(f"дір {r['gaps']}, найдовша {fmt_dur(r['longest_gap_s'])}")
    parts.append(f"останній {fmt_ts(r.get('last_ts'), p)}")
    return parts[0] + " (" + "; ".join(parts[1:]) + ")"


def brief_line(results: Iterable[Mapping[str, Any]], window_days: int = WINDOW_DAYS) -> str | None:
    """The morning brief's line (plain text, Ukrainian) naming at most :data:`MAX_BRIEF_ITEMS` alarmed series, the
    lowest share first; None when every series is fine."""
    bad = sorted(alarms(results), key=lambda r: (r.get("share") is not None, r.get("share") or 0.0))
    if not bad:
        return None
    named = "; ".join(describe(r) for r in bad[:MAX_BRIEF_ITEMS])
    more = f"; і ще {len(bad) - MAX_BRIEF_ITEMS}" if len(bad) > MAX_BRIEF_ITEMS else ""
    return f"Колектори: частка знімків за {window_days} дн нижче {_pct(THRESHOLD)} або свіжа дірка — {named}{more}."


# Assistant snapshot (collector/assistant_snapshot.py): one JSON file rewritten every TRADEDESK_ASSISTANT_SNAPSHOT_SECONDS
# (config.Settings.assistant_snapshot_seconds = 600, scheduler job "assistant_snapshot"). It is switched on in the
# service env (scripts/server/19-assistant-snapshot.sh), which is not read here, so it is checked unless features.env
# switches it off. A run whose network sections all fail keeps the previous file, so its ``asof_utc`` ages.
SNAPSHOT_FLAG = "TRADEDESK_ASSISTANT_SNAPSHOT_ENABLED"
SNAPSHOT_SECONDS_FLAG = "TRADEDESK_ASSISTANT_SNAPSHOT_SECONDS"
SNAPSHOT_DEFAULT_S = 600
SNAPSHOT_STALE_FACTOR = 2  # older than this many cadences = stale


def snapshot_cadence(switches: Mapping[str, str]) -> int | None:
    """The snapshot job's cadence, seconds, from parsed features.env (default :data:`SNAPSHOT_DEFAULT_S`); None when
    features.env switches the job off (any value other than 1 / true / yes / on)."""
    v = switches.get(SNAPSHOT_FLAG)
    if v is not None and str(v).strip().lower() not in ("1", "true", "yes", "on"):
        return None
    try:
        s = int(float(switches.get(SNAPSHOT_SECONDS_FLAG, SNAPSHOT_DEFAULT_S)))
    except (TypeError, ValueError):
        return SNAPSHOT_DEFAULT_S
    return s if s > 0 else SNAPSHOT_DEFAULT_S


def snapshot_line(asof_utc: Any, now: int, cadence_s: int, exists: bool = True) -> str | None:
    """The brief's line on the assistant snapshot file (plain text, Ukrainian), or None when it is fresh: its
    ``asof_utc`` ('%Y-%m-%dT%H:%M:%SZ') at most ``SNAPSHOT_STALE_FACTOR * cadence_s`` seconds before ``now`` (a stamp
    in the future counts as fresh). ``exists=False``: the file is not there; an unreadable stamp is named as such."""
    if not exists:
        return "Знімок асистента: файлу немає."
    try:
        ts = int(datetime.strptime(str(asof_utc), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())
    except ValueError:
        return "Знімок асистента: час знімка не прочитано."
    age = now - ts
    if age <= SNAPSHOT_STALE_FACTOR * cadence_s:
        return None
    return f"Знімок асистента застарів: останній {fmt_ts(ts)}, {fmt_dur(age)} тому (оновлюється кожні {fmt_dur(cadence_s)})."


# DB size and free disk (item 129 of the standing card). The collectors write 24/7 and the retention sweep
# (collector/scheduler._retention_sweep) trims only seven tables, several of them never (0 days); a full volume stops
# every write silently. The loader passes the DB file's size, the free / total bytes of its volume and, when it can, a
# few (ts, bytes) points of the DB's size (the daily gzip backups record their uncompressed size); growth is the slope
# between the oldest and the newest point of the last GROWTH_WINDOW_DAYS. The projection divides the free bytes by the
# DB's growth only: backups and other files on the volume grow too, so the real runway is somewhat shorter.
GIB = 1024**3
MIB = 1024**2
DISK_MIN_FREE_SHARE = 0.15  # free share of the DB's volume below which the brief names the disk
DISK_MIN_FREE_BYTES = 5 * GIB  # free bytes below which the brief names the disk
DISK_MIN_DAYS_LEFT = 60  # days to a full volume at the current DB growth below which the brief names the disk
GROWTH_WINDOW_DAYS = 7


def growth_per_day(points: Iterable[tuple[int, int]], now: int, window_days: int = GROWTH_WINDOW_DAYS) -> float | None:
    """DB growth, bytes per day (negative after a prune or VACUUM): the slope between the oldest and the newest
    ``(ts, bytes)`` point in ``[now - window_days, now]``. None with fewer than two such points or when they lie less
    than a day apart."""
    pts = sorted((int(t), int(b)) for t, b in points if now - window_days * DAY <= t <= now)
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < DAY:
        return None
    (t0, b0), (t1, b1) = pts[0], pts[-1]
    return (b1 - b0) / ((t1 - t0) / DAY)


def disk_health(db_bytes: int | None, free: int, total: int, growth: float | None) -> dict[str, Any]:
    """The DB's disk check. ``db_bytes``: size of the DB file (None = no file); ``free`` / ``total``: bytes of its
    volume; ``growth``: bytes per day (:func:`growth_per_day`, None = unknown). Keys: the inputs, ``share`` (free /
    total), ``days_left`` (free / growth while the DB grows, else None) and ``reasons`` (the thresholds crossed:
    'share', 'bytes', 'days'; empty = fine)."""
    share = free / total if total > 0 else None
    days_left = free / growth if growth is not None and growth > 0 else None
    reasons = []
    if share is not None and share < DISK_MIN_FREE_SHARE:
        reasons.append("share")
    if free < DISK_MIN_FREE_BYTES:
        reasons.append("bytes")
    if days_left is not None and days_left < DISK_MIN_DAYS_LEFT:
        reasons.append("days")
    return {
        "db_bytes": db_bytes, "free": free, "total": total, "growth": growth, "share": share, "days_left": days_left,
        "reasons": reasons,
    }  # fmt: skip


def fmt_bytes(n: float) -> str:
    """Ukrainian size: '12 КБ', '820 МБ', '12.4 ГБ' (binary units)."""
    if abs(n) >= GIB:
        return f"{n / GIB:.1f} ГБ"
    return f"{n / MIB:.0f} МБ" if abs(n) >= MIB else f"{n / 1024:.0f} КБ"


def describe_disk(h: Mapping[str, Any]) -> str:
    """The disk check in one Ukrainian sentence (for the report and the brief)."""
    parts = [f"вільно {fmt_bytes(h['free'])} з {fmt_bytes(h['total'])}" + (f" ({_pct(h['share'])})" if h["share"] is not None else "")]
    parts.append(f"база {fmt_bytes(h['db_bytes'])}" if h["db_bytes"] is not None else "файлу БД немає")
    g = h["growth"]
    if g is None:
        parts.append("приріст невідомий")
    else:
        parts.append(f"{'+' if g >= 0 else '−'}{fmt_bytes(abs(g))}/добу")
    if h["days_left"] is not None:
        parts.append(f"місце закінчиться за ~{h['days_left']:.0f} дн")
    return ", ".join(parts)


def disk_line(h: Mapping[str, Any]) -> str | None:
    """The brief's line on the DB's disk (plain text, Ukrainian), or None when no threshold is crossed."""
    why = {
        "share": f"вільно менше {_pct(DISK_MIN_FREE_SHARE)}",
        "bytes": f"вільно менше {fmt_bytes(DISK_MIN_FREE_BYTES)}",
        "days": f"при цьому темпі диск закінчиться менш ніж за {DISK_MIN_DAYS_LEFT} дн",
    }
    if not h["reasons"]:
        return None
    return f"Диск БД: {'; '.join(why[r] for r in h['reasons'])} — {describe_disk(h)}."


def render(results: Iterable[Mapping[str, Any]], now: int, window_days: int = WINDOW_DAYS, extra: Iterable[str | None] = ()) -> str:
    """Full text report (Ukrainian), one line per series. ``extra``: the brief's lines of the checks outside the series
    (the disk: :func:`disk_line`; None = fine), added to the closing «У брифі: …» line after the series' line."""
    rows = list(results)
    out = [f"Здоров'я колекторів на {fmt_ts(now)} · вікно {window_days} дн · поріг {_pct(THRESHOLD)}", ""]
    for r in rows:
        st = r.get("status")
        if st in ("error", "never"):
            out.append(f"✗ {describe(r)}")
            continue
        p = int(r.get("period_s") or HOUR)
        if st == "new":
            out.append(f"· {r['label']}: ще нічого не очікується (перший запис {fmt_ts(r.get('first_ts'), p)})")
            continue
        mark = "✓" if st == "ok" else "✗"
        line = f"{mark} {r['label']}: {_pct(r['share'])} ({r['present']}/{r['expected']} з {fmt_ts(r.get('since'), p)})"
        if r.get("gaps"):
            line += f", дір {r['gaps']}, найдовша {fmt_dur(r['longest_gap_s'])} з {fmt_ts(r.get('longest_gap_start'), p)}"
        if r.get("trailing_gap_s"):
            line += f", зараз немає {fmt_dur(r['trailing_gap_s'])}"
        out.append(line + f"; останній {fmt_ts(r.get('last_ts'), p)}")
    line = " ".join(x for x in (brief_line(rows, window_days), *extra) if x)
    out += ["", f"У брифі: {line}" if line else "У брифі: нічого (усі серії в нормі)."]
    return "\n".join(out) + "\n"
