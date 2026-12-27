"""Savage "Margin Data" trade class: self-reported R from his Notion journals, margin shorts from the stream notes, and
a price audit of the stream trades on 1m bars, with costs in R.

Card: docs/ideas/IDEA-20261227-savage-margin-shorts.md, item 1 (registration in the card). Pure functions, no I/O.

Units: rates and fees are decimal fractions (0.0007 = 0.07 % per side); ``borrow_daily`` is a fraction of notional
per day (CoinGlass ``interest_rate`` is in percent per day, so it is divided by 100 here); ``stop_frac`` is the stop
distance as a fraction of the entry price. One R = the loss at the stop = ``stop_frac`` x notional, so a cost of
``c`` (fraction of notional) is ``c / stop_frac`` R. Times are epoch milliseconds UTC.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

DAY_MS = 86_400_000
MINUTE_MS = 60_000
TAKER_FEE = 0.0007

# Not margin-short alts: majors he trades on perps or CFDs, FX, indices, metals.
NON_ALT = frozenset(
    {
        "BTC",
        "ETH",
        "XAU",
        "XAUT",
        "GOLD",
        "XAG",
        "SILVER",
        "US500",
        "SPX",
        "SP500",
        "NQ",
        "NAS100",
        "US100",
        "GER40",
        "DAX",
        "EUR",
        "EURUSD",
        "GBPUSD",
        "USDJPY",
        "USDCAD",
        "AUDUSD",
        "DXY",
        "OIL",
        "WTI",
    }
)

_WIN_TOKENS = frozenset({"tp", "part fix", "target 1", "target 2", "target 3"})
_BE_ONLY = frozenset({"be", "early exit"})
_LEAD_NUM = re.compile(r"^\s*[≈~]?\s*(\d+(?:\.\d+)?)(?![\d:])")
_HHMM = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


# ------------------------------------------------------------------------------------------------ journal rows


def is_margin_row(row: Mapping[str, Any]) -> bool:
    """True when 'Margin Data' is among the row's ``Factors open`` or ``Screeners`` tags (case-insensitive)."""
    text = f"{row.get('Factors open') or ''},{row.get('Screeners') or ''}".lower()
    return "margin data" in text


def parse_frac(x: Any) -> float | None:
    """A Notion number cell ('0.005', '-0.0025') -> float; empty or non-numeric -> None."""
    if x is None:
        return None
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return float(x)
    s = str(x).strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def result_tokens(result: Any) -> frozenset[str]:
    """'Part fix,BE' -> {'part fix', 'be'}."""
    return frozenset(t.strip().lower() for t in str(result or "").split(",") if t.strip())


def journal_r(row: Mapping[str, Any]) -> tuple[float | None, str]:
    """Self-reported R of a journal row = Profit % / Risk %.

    Status: 'both' (both numbers), 'be_empty' (no Profit %, Result only BE / Early exit -> 0 R), 'no_risk' (Risk %
    missing or <= 0), 'unknown' (no Profit % and a result other than BE, e.g. 'Part fix,BE' left blank).
    """
    risk = parse_frac(row.get("Risk %"))
    if risk is None or risk <= 0:
        return None, "no_risk"
    profit = parse_frac(row.get("Profit %"))
    if profit is not None:
        return profit / risk, "both"
    toks = result_tokens(row.get("Result"))
    if toks and toks <= _BE_ONLY and "be" in toks:
        return 0.0, "be_empty"
    return None, "unknown"


def outcome_class(result: Any) -> str:
    """'sl' if SL is among the tokens; 'be' if only BE / Early exit; 'win' if any TP / part fix / target; else 'other'."""
    toks = result_tokens(result)
    if "sl" in toks:
        return "sl"
    if toks and toks <= _BE_ONLY and "be" in toks:
        return "be"
    if toks & _WIN_TOKENS:
        return "win"
    return "other"


# ------------------------------------------------------------------------------------------------ costs


def cost_r(stop_frac: float, *, fee_side: float = TAKER_FEE, borrow_daily: float = 0.0, hold_days: float = 0.0) -> float:
    """Round-trip taker fees plus borrow interest over the hold, in R (fractions of notional / stop distance)."""
    if stop_frac <= 0:
        raise ValueError("stop_frac must be positive")
    if hold_days < 0 or borrow_daily < 0 or fee_side < 0:
        raise ValueError("costs and hold must be non-negative")
    return (2.0 * fee_side + borrow_daily * hold_days) / stop_frac


def coinglass_daily_rate(rows: Sequence[Mapping[str, Any]], day_ms: int, *, max_age_days: int = 3) -> float | None:
    """Binance borrow rate of the coin at ``day_ms`` as a fraction per day, from CoinGlass 1d rows
    ``{"time": ms, "interest_rate": percent per day}``: the latest row with time <= day_ms, at most ``max_age_days``
    old. Point in time: rows after ``day_ms`` are never read."""
    best: tuple[int, float] | None = None
    for r in rows:
        t, v = r.get("time"), r.get("interest_rate")
        if t is None or v is None or int(t) > day_ms:
            continue
        if best is None or int(t) > best[0]:
            best = (int(t), float(v))
    if best is None or day_ms - best[0] > max_age_days * DAY_MS:
        return None
    return best[1] / 100.0


# ------------------------------------------------------------------------------------------------ stream notes


@dataclass(frozen=True)
class StreamTrade:
    stream_id: str
    date: str
    asset: str
    n: Any
    section: str
    exchange_text: str
    entry: float
    stop: float
    target: float | None
    t_ms: int
    margin_by: str  # 'text' | 'journal'
    result_text: str

    @property
    def stop_frac(self) -> float:
        return (self.stop - self.entry) / self.entry


def lead_price(x: Any) -> float | None:
    """Price from a notes field: a number, or a string that STARTS with a number ('≈0.02499 (grey label…)').
    Times ('14:19') and text-first strings give None. A list (``targets: [0.10328, 0.0981]``) gives the price of its
    FIRST element, read by the same rule (the field's leading number, as registered; a text-first first element
    gives None)."""
    if isinstance(x, (list, tuple)):
        return lead_price(x[0]) if x else None
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    m = _LEAD_NUM.match(str(x))
    return float(m.group(1)) if m else None


ENTRY_KEYS = ("entry_price", "entry", "entry_price_basis", "entry_basis")
TARGET_KEYS = ("targets", "target", "target1")
TIME_KEYS = ("entry_time_utc", "entry_utc", "entry_time_window_utc", "entry_window_utc", "time_utc")


_ASSET_HEAD = re.compile(r"^[A-Z0-9]+")


def norm_asset(x: Any) -> str:
    """'PARTIUSDT', 'BINANCE:PARTIUSDT.P', 'parti' -> 'PARTI' (venue prefix, .P and USDT/USDC/USD quote dropped;
    any text after the ticker ignored)."""
    s = str(x or "").upper().strip()
    s = s.split(":", 1)[1] if ":" in s.split(" ", 1)[0] else s
    m = _ASSET_HEAD.match(s)
    if not m:
        return ""
    s = m.group(0)
    for q in ("USDT", "USDC"):
        if s.endswith(q) and len(s) > len(q):
            return s[: -len(q)]
    return s


def _first_price(trade: Mapping[str, Any], keys: Sequence[str]) -> float | None:
    """``lead_price`` of the first key (in the notes' schema variants) that gives a price."""
    for k in keys:
        v = lead_price(trade.get(k))
        if v is not None:
            return v
    return None


def entry_time_ms(trade: Mapping[str, Any], date: str) -> int | None:
    """First HH:MM of the first time field in ``TIME_KEYS`` order that has one (its own YYYY-MM-DD if present, else
    the stream date); a list-valued ``entry_window_utc`` gives its start. None when none carries a time."""
    for key in TIME_KEYS:
        s = trade.get(key)
        if isinstance(s, str):
            m = _HHMM.search(s)
            if m:
                d = _DATE.search(s)
                day = d.group(1) if d else date
                return _ms(day, int(m.group(1)), int(m.group(2)))
    w = trade.get("entry_window_utc")
    if isinstance(w, list) and w and isinstance(w[0], str):
        try:
            dt = datetime.fromisoformat(w[0].replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp() * 1000)
    return None


def _ms(day: str, hh: int, mm: int) -> int | None:
    if not (0 <= hh < 24 and 0 <= mm < 60):
        return None
    d = datetime.fromisoformat(day).replace(hour=hh, minute=mm, tzinfo=UTC)
    return int(d.timestamp() * 1000)


def stream_margin_shorts(
    notes: Mapping[str, Any],
    margin_keys: set[tuple[str, str]],
    *,
    min_stop_frac: float = 0.001,
    max_stop_frac: float = 0.30,
    stream_id: str | None = None,
) -> tuple[list[StreamTrade], dict[str, int]]:
    """Alt shorts of one stream's notes that are margin trades (the trade text names margin, or a journal row of the
    same date and ticker carries Margin Data) with a parseable entry, stop above entry within the stop-distance
    bounds, and an entry time. Returns the trades and the count of every drop reason. ``stream_id`` is used when the
    notes carry no ``id`` (the caller passes the stream's directory name)."""
    sid = str(notes.get("id") or stream_id or "")
    out: list[StreamTrade] = []
    why: dict[str, int] = {}

    def drop(reason: str) -> None:
        why[reason] = why.get(reason, 0) + 1

    date = str(notes.get("date") or "")
    for section in ("live_trades", "pre_stream_trades", "post_stream_trades"):
        items = notes.get(section)
        if not isinstance(items, list):
            continue
        for t in items:
            if not isinstance(t, dict) or str(t.get("side", "")).lower() != "short":
                continue
            asset = norm_asset(t.get("asset") or t.get("symbol"))
            if not asset or asset in NON_ALT or " " in asset:
                continue
            text = " ".join(str(v) for v in t.values()).lower()
            if "margin" in text or "марж" in text:
                margin_by = "text"
            elif (date, asset) in margin_keys:
                margin_by = "journal"
            else:
                drop("alt short, not margin")
                continue
            entry = _first_price(t, ENTRY_KEYS)
            stop = lead_price(t.get("stop"))
            if entry is None or entry <= 0:
                drop("no entry")
                continue
            if stop is None:
                drop("no stop")
                continue
            frac = (stop - entry) / entry
            if not (min_stop_frac <= frac <= max_stop_frac):
                drop("stop not above entry within bounds")
                continue
            t_ms = entry_time_ms(t, date)
            if t_ms is None:
                drop("no entry time")
                continue
            target = _first_price(t, TARGET_KEYS)
            if target is not None and not (0 < target < entry):
                target = None
            out.append(
                StreamTrade(
                    stream_id=sid,
                    date=date,
                    asset=asset,
                    n=t.get("n"),
                    section=section,
                    exchange_text=str(t.get("exchange") or ""),
                    entry=entry,
                    stop=stop,
                    target=target,
                    t_ms=t_ms,
                    margin_by=margin_by,
                    result_text=str(t.get("result") or ""),
                )
            )
    return out, why


def venue_order(exchange_text: str) -> list[str]:
    """1m price sources to try, first = the venue the notes name: Bybit perp, else Binance spot (margin), then the
    others as fallbacks (Binance USD-M as the common proxy)."""
    s = exchange_text.lower()
    if "bybit" in s and ("binance" not in s or s.index("bybit") < s.index("binance")):
        return ["bybit_perp", "binance_um", "binance_spot"]
    if "binance" in s and ("perp" in s or "futures" in s or "usd-m" in s or ".p" in s):
        return ["binance_um", "binance_spot", "bybit_perp"]
    return ["binance_spot", "binance_um", "bybit_perp"]


# ------------------------------------------------------------------------------------------------ price audit


def fill_minute(
    bars: Iterable[tuple[int, float, float]],
    entry: float,
    t_ms: int,
    *,
    before_min: int = 5,
    after_min: int = 30,
    rel_tol: float = 0.0005,
) -> tuple[bool | None, int | None]:
    """First 1m bar in [t - before_min, t + after_min] whose range holds the entry price (relative tolerance
    ``rel_tol``). Returns (True, bar open ms), (False, None) when bars exist there but none holds it, (None, None)
    without bars in the window."""
    lo_t, hi_t = t_ms - before_min * MINUTE_MS, t_ms + after_min * MINUTE_MS
    seen = False
    for t, h, low in bars:
        if lo_t <= t <= hi_t:
            seen = True
            if low * (1 - rel_tol) <= entry <= h * (1 + rel_tol):
                return True, int(t)
    return (False, None) if seen else (None, None)


def simulate_short(
    bars: Sequence[tuple[int, float, float]],
    entry: float,
    stop: float,
    target: float | None,
    start_ms: int,
    end_ms: int,
) -> dict[str, Any] | None:
    """Gross R of a short with fixed stop / target from the bar opening at ``start_ms`` to ``end_ms``.

    Stop first when one bar touches both (conservative). No touch: exit at the mid (high + low) / 2 of the last bar
    before ``end_ms``. Bars after the exit are never read. ``exit_ms`` is the close time of the exit bar."""
    if stop <= entry:
        raise ValueError("short stop must be above entry")
    risk = stop - entry
    last: tuple[int, float, float] | None = None
    for t, h, low in bars:
        if t < start_ms:
            continue
        if t >= end_ms:
            break
        if h >= stop:
            return {"exit": "stop", "r": -1.0, "exit_ms": t + MINUTE_MS}
        if target is not None and low <= target:
            return {"exit": "target", "r": (entry - target) / risk, "exit_ms": t + MINUTE_MS}
        last = (t, h, low)
    if last is None:
        return None
    mid = (last[1] + last[2]) / 2.0
    return {"exit": "time", "r": (entry - mid) / risk, "exit_ms": last[0] + MINUTE_MS}


# ------------------------------------------------------------------------------------------------ verdict


def class_verdict(mean: float, ci: tuple[float, float] | None, *, auditable: bool, n: int, min_n: int = 20) -> str:
    """Card kill rule: upper CI < 0 -> '✗'. Otherwise a self-report that cannot be audited is capped at '◯'; an
    audited sample with n >= ``min_n`` and lower CI > 0 -> '✓', positive mean -> '≈', else '◯'."""
    if ci is None or n < 2:
        return "◯"
    lo, hi = ci
    if hi < 0:
        return "✗"
    if not auditable or n < min_n:
        return "◯"
    if lo > 0:
        return "✓"
    return "≈" if mean > 0 else "◯"
