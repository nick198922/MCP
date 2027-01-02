"""Daily recon of the Savage card, item 7 (IDEA-20261219-savage-system): one read-only script for every segment.

    uv run python scripts/savage_daily_recon.py --start 2027-01-01T17:55 [--end 2027-01-01T18:19]
        [--levels 45000,49000 | --levels @levels.txt] [--prev-close 49182.6] [--zone 44000-45000] [--json-out PATH]

Replaces the one-off ``recon_MMDD_*.py`` / ``*_detail.py`` scripts of ``~/.cache/tradedesk-agents/savage-daily/``
(item 669 of IDEA-20261102-standing-improvements). Times are UTC; ``--start`` is the first bar of the segment body,
``--end`` is exclusive and defaults to the end of the last closed 1m bar. Prints, in order:

* detector state: ``factors.csv`` / ``minutes.csv`` mtime, size, line count, rows dated from the ``--start`` day and
  rows written (``run_utc``) since ``--start``;
* author channel state: ``public-live.jsonl`` (posts dated or seen since ``--start``), ``trades-extracted.jsonl``
  (rows uploaded since ``--start``), ``streams/ids.txt``, the ``SAV-*`` rows of ``docs/calls/calls.csv`` and new
  ``docs/library/LIB-*`` files (name dated from the ``--start`` day and modified since ``--start``); read only;
* 1m Binance spot BTCUSDT through ``build_server()`` / ``Exchanges.public_get`` (i.e. ``Exchanges._call``; paginated,
  1000 bars per request): the bar before ``--start`` (shared with the previous note, checked against
  ``--prev-close``), open / low / high / close with times, volume (BTC), taker delta (2 x taker buy - volume, BTC),
  taker buy share, missing minutes, 10-minute windows, the four bars with the largest |delta|, first touch per level
  and whether the plan zone was touched;
* ``tradedesk.sqlite`` opened with ``mode=ro``: walls >= ``WALL_MIN_BTC`` in ``WALL_LO``-``WALL_HI`` closed in the
  segment, and BTC liquidations in the segment by side and by venue / symbol / side (rows reach the table up to
  ~5 min late: the script warns when the last row is older than ``--end``);
* the last line ``NEW_EVENTS: yes|no (reasons)``: yes when the detector wrote rows, the author posted or a trade was
  extracted, a new ``LIB-*`` appeared, the plan zone was touched, or any of those could not be read.

The arithmetic (segment summary, windows, level touches, gaps, ``NEW_EVENTS``) is in pure functions tested in
``tests/test_savage_daily_recon.py``; the script writes nothing except ``--json-out``. ``~/private/`` is never read.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)

from tradedesk.core.errors import ProviderError

ROOT = Path(__file__).resolve().parents[1]
# Paths of the one-off recon scripts (recon_0101_day19.py): detector output, author channel caches, the live store.
FACTORS = Path("/var/lib/tradedesk-mcp/savage_detector/factors.csv")
MINUTES = Path("/var/lib/tradedesk-mcp/savage_detector/minutes.csv")
SAVAGE_CACHE = Path("/home/tradedesk/.cache/tradedesk-agents/savage")
PUBLIC_LIVE = SAVAGE_CACHE / "public-live.jsonl"
TRADES = SAVAGE_CACHE / "trades-extracted.jsonl"
STREAM_IDS = SAVAGE_CACHE / "streams" / "ids.txt"
CALLS = ROOT / "docs" / "calls" / "calls.csv"
LIBRARY = ROOT / "docs" / "library"
DB = Path("/var/lib/tradedesk-mcp/tradedesk.sqlite")

SYMBOL = "BTCUSDT"
MINUTE_MS = 60_000
PAGE = 1000  # Binance spot klines: max rows per request
WINDOW_MIN = 10
TOP_DELTA = 4
WALL_LO, WALL_HI, WALL_MIN_BTC = 40_000, 56_000, 200
DEFAULT_ZONE = (44_000.0, 45_000.0)  # plan SAV-BTC-LONG-44-45-1221 (post #8857): longs only from 45-44k
DEFAULT_LEVELS = [
    44000, 45000, 48611, 49000, 49050, 49100, 49147, 49150, 49180, 49200, 49250, 49270, 49300, 49356, 49399,
    49400, 49500, 49657, 50000,
]  # fmt: skip
TEXT_CHARS = 400  # excerpt of a new post (untrusted text: printed for the quant, never acted on)
_LIB_NAME = re.compile(r"^LIB-(\d{8})")

Bar = list[float]  # [open_ms, open, high, low, close, volume, delta]; delta = 2 * taker buy - volume (base units)


# ---------------------------------------------------------------- time and arguments (pure)


def parse_utc(s: str) -> int:
    """'2027-01-01T17:55', '2027-01-01 17:55[:00][Z|+00:00]' -> epoch ms, floored to the minute; naive = UTC."""
    dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    ms = int(dt.timestamp() * 1000)
    return ms - ms % MINUTE_MS


def last_closed_end(now_s: float) -> int:
    """Exclusive end (ms) of the last closed 1m bar at ``now_s``: the start of the current, still open minute."""
    return int(now_s // 60) * MINUTE_MS


def parse_levels(text: str) -> list[float]:
    """Levels from '45000,49000 49100' or a file body (commas, spaces, newlines; '#' starts a comment); sorted, unique."""
    out: set[float] = set()
    for line in text.splitlines():
        for tok in re.split(r"[,\s;]+", line.split("#", 1)[0]):
            if tok:
                out.add(float(tok.replace("_", "")))
    return sorted(out)


def parse_zone(text: str) -> tuple[float, float]:
    a, b = (float(x) for x in text.replace(" ", "").split("-", 1))
    return (min(a, b), max(a, b))


def ts(ms: float | None) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%d.%m %H:%M") if ms is not None else "-"


def iso_ms(s: Any) -> int | None:
    """An ISO timestamp from a data file -> epoch ms (naive = UTC), None when empty or unparsable."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


# ---------------------------------------------------------------- market (pure)


def parse_klines(raw: list[list[Any]], start_ms: int, end_ms: int) -> list[Bar]:
    """Binance /api/v3/klines rows -> bars with open time in [start_ms, end_ms); delta from the taker buy base volume.

    Raises ValueError on a body that is not a list (e.g. an error object ``{"code": -1, ...}``).
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"klines: expected a list of rows, got {type(raw).__name__}")
    out = []
    for b in raw:
        t = int(b[0])
        if start_ms <= t < end_ms:
            vol = float(b[5])
            out.append([t, float(b[1]), float(b[2]), float(b[3]), float(b[4]), vol, 2 * float(b[9]) - vol])
    return out


def summarize(bars: list[Bar]) -> dict[str, Any] | None:
    """Open / low / high / close with bar times, return, volume, taker delta and buy share of a run of bars."""
    if not bars:
        return None
    lo = min(bars, key=lambda b: b[3])
    hi = max(bars, key=lambda b: b[2])
    vol = sum(b[5] for b in bars)
    delta = sum(b[6] for b in bars)
    return {
        "open": bars[0][1],
        "open_ms": bars[0][0],
        "low": lo[3],
        "low_ms": lo[0],
        "high": hi[2],
        "high_ms": hi[0],
        "close": bars[-1][4],
        "close_ms": bars[-1][0],
        "ret": bars[-1][4] / bars[0][1] - 1,
        "volume": vol,
        "delta": delta,
        "buy_share": (vol + delta) / 2 / vol if vol > 0 else None,
        "n": len(bars),
    }


def windows(bars: list[Bar], start_ms: int, minutes: int = WINDOW_MIN) -> list[dict[str, Any]]:
    """Summaries of consecutive ``minutes``-long windows aligned on ``start_ms`` (a gap does not shift the windows)."""
    span = minutes * MINUTE_MS
    groups: dict[int, list[Bar]] = {}
    for b in bars:
        groups.setdefault(int(b[0] - start_ms) // span, []).append(b)
    out = []
    for k in sorted(groups):
        s = summarize(groups[k])
        assert s is not None
        out.append({"from_ms": start_ms + k * span, **s})
    return out


def top_delta(bars: list[Bar], k: int = TOP_DELTA) -> list[Bar]:
    """The ``k`` bars with the largest |delta|, in time order."""
    return sorted(sorted(bars, key=lambda b: -abs(b[6]))[:k])


def level_touches(bars: list[Bar], levels: list[float]) -> list[dict[str, Any]]:
    """Per level: first bar whose low..high range contains it, and how many bars did."""
    out = []
    for lvl in levels:
        hit = [b[0] for b in bars if b[3] <= lvl <= b[2]]
        out.append({"level": lvl, "first_ms": hit[0] if hit else None, "bars": len(hit)})
    return out


def zone_touch(bars: list[Bar], zone: tuple[float, float]) -> int | None:
    """Open time of the first bar that traded inside [lo, hi], or None."""
    lo, hi = zone
    return next((b[0] for b in bars if b[3] <= hi and b[2] >= lo), None)


def gaps(bars: list[Bar], start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    """Missing minutes in [start_ms, end_ms) as (first missing open, end exclusive) runs."""
    have = {int(b[0]) for b in bars}
    out: list[tuple[int, int]] = []
    t = start_ms
    while t < end_ms:
        if t not in have:
            if out and out[-1][1] == t:
                out[-1] = (out[-1][0], t + MINUTE_MS)
            else:
                out.append((t, t + MINUTE_MS))
        t += MINUTE_MS
    return out


def new_events(state: dict[str, Any]) -> tuple[bool, list[str]]:
    """The NEW_EVENTS verdict and its reasons from the collected state (a section that could not be read counts)."""
    reasons: list[str] = []
    det = state.get("detector") or {}
    for key in ("factors", "minutes"):
        d = det.get(key) or {}
        if d.get("error"):
            reasons.append(f"{key}.csv unreadable")
        elif d.get("written_since_start"):
            reasons.append(f"{key}.csv +{d['written_since_start']} rows")
    ch = state.get("channel") or {}
    for key, label in (("public_live", "posts"), ("trades", "trades")):
        d = ch.get(key) or {}
        if d.get("error"):
            reasons.append(f"{key} unreadable")
        elif d.get("new"):
            reasons.append(f"new {label} {len(d['new'])}")
    lib = ch.get("library") or {}
    if lib.get("error"):
        reasons.append("library unreadable")
    elif lib.get("new"):
        reasons.append("new " + ", ".join(lib["new"]))
    mkt = state.get("market") or {}
    if mkt.get("error") or not mkt.get("body"):
        reasons.append("market data missing")
    elif mkt.get("zone_touch_ms") is not None:
        reasons.append(f"zone touched {ts(mkt['zone_touch_ms'])}")
    if mkt.get("truncated"):
        reasons.append("market data truncated")
    return bool(reasons), reasons


# ---------------------------------------------------------------- files (read only)


def _stat(p: Path) -> dict[str, Any]:
    st = p.stat()
    with p.open("rb") as fh:
        lines = sum(1 for _ in fh)
    return {"path": str(p), "mtime_ms": int(st.st_mtime * 1000), "size": st.st_size, "lines": lines}


def csv_state(p: Path, start_ms: int) -> dict[str, Any]:
    """A detector CSV: stat, rows, the last row's key fields, rows dated from the start day, rows written since start."""
    try:
        out = _stat(p)
        with p.open(newline="") as fh:
            rows = list(csv.DictReader(fh))
    except (OSError, csv.Error, UnicodeDecodeError) as e:
        return {"path": str(p), "error": f"{type(e).__name__}: {e}"}
    day = datetime.fromtimestamp(start_ms / 1000, UTC).strftime("%Y-%m-%d")
    dated = [r for r in rows if (r.get("date") or "") >= day]
    written = [r for r in rows if (iso_ms(r.get("run_utc")) or 0) >= start_ms]
    keep = ("date", "phase", "run_kind", "run_utc", "run_id", "t_utc")
    last = {k: rows[-1][k] for k in keep if rows and rows[-1].get(k) not in (None, "")}
    new_rows = [{k: v for k, v in r.items() if v not in ("", None)} for r in written]
    return {
        **out,
        "rows": len(rows),
        "last": last,
        "dated_from_start_day": len(dated),
        "written_since_start": len(written),
        "new_rows": new_rows,
    }


def _jsonl(p: Path) -> list[dict[str, Any]]:
    """JSON objects, one per non-empty line; ValueError on a line that is not an object (the section becomes 'error')."""
    with p.open(encoding="utf-8") as fh:
        rows = [json.loads(x) for x in fh if x.strip()]
    for i, d in enumerate(rows, 1):
        if not isinstance(d, dict):
            raise ValueError(f"row {i} is {type(d).__name__}, not an object")
    return rows


def public_live_state(p: Path, start_ms: int) -> dict[str, Any]:
    try:
        out = _stat(p)
        posts = _jsonl(p)
    except (OSError, ValueError) as e:
        return {"path": str(p), "error": f"{type(e).__name__}: {e}"}
    new = [
        {
            "post": d.get("post"),
            "date": d.get("date"),
            "seen": d.get("seen"),
            "charts": len(d.get("charts") or []),
            "text": str(d.get("text") or "")[:TEXT_CHARS],
        }
        for d in posts
        if max(iso_ms(d.get("date")) or 0, iso_ms(d.get("seen")) or 0) >= start_ms
    ]
    last = {"post": posts[-1].get("post"), "date": posts[-1].get("date")} if posts else None
    return {**out, "posts": len(posts), "last": last, "new": new}


def trades_state(p: Path, start_ms: int) -> dict[str, Any]:
    try:
        out = _stat(p)
        rows = _jsonl(p)
    except (OSError, ValueError) as e:
        return {"path": str(p), "error": f"{type(e).__name__}: {e}"}
    up = [str(r.get("uploaded")) for r in rows if r.get("uploaded")]
    new = [
        {k: r.get(k) for k in ("id", "uploaded", "symbol", "side", "entry", "stop", "target", "entry_time_utc")}
        for r in rows
        if (iso_ms(r.get("uploaded")) or 0) >= start_ms
    ]
    return {**out, "rows": len(rows), "max_uploaded": max(up) if up else None, "new": new}


def ids_state(p: Path) -> dict[str, Any]:
    try:
        return _stat(p)
    except OSError as e:
        return {"path": str(p), "error": f"{type(e).__name__}: {e}"}


def sav_calls(p: Path) -> dict[str, Any]:
    """File line numbers and ids of the SAV-* rows of calls.csv (line 1 is the comment header)."""
    try:
        mtime = int(p.stat().st_mtime * 1000)
        with p.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
    except (OSError, csv.Error) as e:
        return {"path": str(p), "error": f"{type(e).__name__}: {e}"}
    hits = [(i + 1, next(v for v in r if "SAV-" in v)) for i, r in enumerate(rows) if i > 0 and any("SAV-" in v for v in r)]
    return {"path": str(p), "mtime_ms": mtime, "lines": [n for n, _ in hits], "ids": [s for _, s in hits]}


def library_state(d: Path, start_ms: int) -> dict[str, Any]:
    """LIB-* files named from the start day; 'new' = those also modified since start (arrived after the last note)."""
    day = datetime.fromtimestamp(start_ms / 1000, UTC).strftime("%Y%m%d")
    try:
        dated = sorted(
            (p.name, int(p.stat().st_mtime * 1000)) for p in d.glob("LIB-*") if (m := _LIB_NAME.match(p.name)) and m.group(1) >= day
        )
    except OSError as e:
        return {"path": str(d), "error": f"{type(e).__name__}: {e}"}
    return {"path": str(d), "dated_from_start_day": [n for n, _ in dated], "new": [n for n, mt in dated if mt >= start_ms]}


# ---------------------------------------------------------------- store (read only)


# Every query below is a SEARCH on an index of the live store (liquidations_symbol_ts, book_wall_event_close): 02.01
# the old `symbol LIKE 'BTC%'` and the wall filter without venue/symbol were full scans of 4.8 M + 2.4 M rows, ~1.5 GB
# of page cache per run in the agents' 6 GB service; a step stalled at MemoryHigh and the memory watchdog killed it.
SQL_WALLS = """SELECT venue, symbol, side, price, open_ms, close_ms, size_max, traded, reason FROM book_wall_event
    WHERE venue = ? AND symbol = ? AND close_ms >= ? AND close_ms < ? AND price BETWEEN ? AND ? AND size_max >= ?"""
SQL_LIQ_LAST = "SELECT max(ts) FROM liquidations"


def _skip_distinct(con: Any, sql_min: str, params: tuple = ()) -> list[Any]:
    """Distinct values of an index's leading column, one O(log n) ``min(col) WHERE col > ?`` lookup per value."""
    out: list[Any] = []
    last: Any = ""
    while (v := con.execute(sql_min, (*params, last)).fetchone()[0]) is not None:
        out.append(v)
        last = v
    return out


def btc_symbols(con: Any) -> list[str]:
    """Liquidation symbols that ``LIKE 'BTC%'`` matched (ASCII case-insensitive), found on the (symbol, ts) index."""
    syms = _skip_distinct(con, "SELECT min(symbol) FROM liquidations WHERE symbol > ?")
    return [s for s in syms if isinstance(s, str) and s.upper().startswith("BTC")]


def liq_sql(n_symbols: int) -> dict[str, str]:
    """The three liquidation queries for ``n_symbols`` symbols (``symbol IN (...) AND ts`` range: an index search)."""
    where = f"symbol IN ({','.join('?' * n_symbols)}) AND ts >= ? AND ts < ?"
    return {
        "by_side": f"SELECT side, count(*), sum(notional_usd) FROM liquidations WHERE {where} GROUP BY side ORDER BY side",
        "by_venue": f"""SELECT venue, symbol, side, count(*), sum(notional_usd), sum(qty), min(price), max(price), min(ts),
            max(ts) FROM liquidations WHERE {where} GROUP BY venue, symbol, side ORDER BY sum(notional_usd) DESC""",
        "biggest": f"""SELECT ts, venue, symbol, side, qty, price, notional_usd FROM liquidations WHERE {where}
            ORDER BY notional_usd DESC LIMIT 5""",
    }


def db_state(path: Path, start_ms: int, end_ms: int) -> dict[str, Any]:
    con, err = cmn.open_ro(path)
    if con is None:
        return {"path": str(path), "error": err}
    s0, s1 = start_ms // 1000, end_ms // 1000
    try:
        walls = []
        for venue in _skip_distinct(con, "SELECT min(venue) FROM book_wall_event WHERE venue > ?"):
            for sym in _skip_distinct(con, "SELECT min(symbol) FROM book_wall_event WHERE venue = ? AND symbol > ?", (venue,)):
                walls += con.execute(SQL_WALLS, (venue, sym, start_ms, end_ms, WALL_LO, WALL_HI, WALL_MIN_BTC)).fetchall()
        walls.sort(key=lambda w: w[5])
        last_liq = con.execute(SQL_LIQ_LAST).fetchone()[0]
        syms = btc_symbols(con)
        q = liq_sql(len(syms))
        by_side = con.execute(q["by_side"], (*syms, s0, s1)).fetchall() if syms else []
        by_venue = con.execute(q["by_venue"], (*syms, s0, s1)).fetchall() if syms else []
        biggest = con.execute(q["biggest"], (*syms, s0, s1)).fetchall() if syms else []
    except Exception as e:  # noqa: BLE001 - sqlite3.Error or a schema change: reported, the recon goes on
        return {"path": str(path), "error": f"{type(e).__name__}: {e}"}
    finally:
        con.close()
    keys_w = ("venue", "symbol", "side", "price", "open_ms", "close_ms", "size_max", "traded", "reason")
    keys_v = ("venue", "symbol", "side", "n", "notional_usd", "qty", "price_min", "price_max", "first_ts", "last_ts")
    return {
        "path": str(path),
        "walls": [dict(zip(keys_w, r, strict=True)) for r in walls],
        "liq_last_ts": last_liq,
        "liq_lagging": last_liq is None or last_liq < s1,
        "liq_by_side": [{"side": r[0], "n": r[1], "notional_usd": r[2]} for r in by_side],
        "liq_by_venue": [dict(zip(keys_v, r, strict=True)) for r in by_venue],
        "liq_biggest": [dict(zip(("ts", "venue", "symbol", "side", "qty", "price", "notional_usd"), r, strict=True)) for r in biggest],
    }


# ---------------------------------------------------------------- network (providers only)


async def fetch_bars(ex: Any, start_ms: int, end_ms: int, into: list[Bar] | None = None) -> list[Bar]:
    """1m BTCUSDT spot bars with open time in [start_ms, end_ms), paginated (``PAGE`` per request).

    ``into`` is filled page by page, so a caller that catches a mid-pagination error still holds the bars fetched so far.
    """
    bars: list[Bar] = [] if into is None else into
    cur = start_ms
    while cur < end_ms:
        params = {"symbol": SYMBOL, "interval": "1m", "startTime": cur, "endTime": end_ms - 1, "limit": PAGE}
        got = parse_klines((await ex.public_get("binance", "publicGetKlines", params)).data, cur, end_ms)
        if not got:
            break
        bars += got
        cur = int(got[-1][0]) + MINUTE_MS
    return bars


async def fetch_market(start_ms: int, end_ms: int) -> tuple[list[Bar], str | None]:
    """Bars and None, or the bars fetched before a failure and the error text: never raises, so NEW_EVENTS is always printed."""
    rt = None
    got: list[Bar] = []
    try:
        from tradedesk.server import build_server  # lazy: the pure helpers import without building the runtime

        _, rt = build_server()
        return await fetch_bars(rt.exchanges, start_ms, end_ms, got), None
    except ProviderError as e:
        return got, f"{e.provider}: {e.reason} {e.detail}".strip()
    except Exception as e:  # noqa: BLE001 - odd payload, bad config: reported as missing market data
        return got, f"{type(e).__name__}: {e}"
    finally:
        if rt is not None:
            try:
                await rt.aclose()
            except Exception as e:  # noqa: BLE001 - closing must not hide the recon
                print(f"aclose failed: {type(e).__name__}: {e}", file=sys.stderr)


def market_state(
    bars: list[Bar], start_ms: int, end_ms: int, levels: list[float], zone: tuple[float, float], prev_close: float | None
) -> dict[str, Any]:
    """Everything the recon prints about price, from the fetched bars (the bar before start included when present)."""
    prev = next((b for b in bars if b[0] == start_ms - MINUTE_MS), None)
    body = [b for b in bars if start_ms <= b[0] < end_ms]
    out: dict[str, Any] = {
        "prev_bar": prev,
        "prev_close_arg": prev_close,
        "prev_close_diff": (prev[4] - prev_close) if prev and prev_close is not None else None,
        "body": summarize(body),
        "close_to_close": (body[-1][4] / prev[4] - 1) if prev and body else None,
        "gaps": gaps(body, start_ms, end_ms),
        "windows": windows(body, start_ms),
        "top_delta": top_delta(body),
        "levels": level_touches(body, levels),
        "zone": list(zone),
        "zone_touch_ms": zone_touch(body, zone),
        "bars": body,
    }
    if body:
        lo = min(b[3] for b in body)
        out["zone_distance"] = {"low_vs_zone_hi": lo / zone[1] - 1, "close_vs_zone_hi": body[-1][4] / zone[1] - 1}
    return out


# ---------------------------------------------------------------- report


def _fmt_summary(name: str, s: dict[str, Any] | None) -> str:
    if s is None:
        return f"{name}: no bars"
    bs = f"{s['buy_share']:.3f}" if s["buy_share"] is not None else "-"
    return (
        f"{name}: o {s['open']:.1f}@{ts(s['open_ms'])} l {s['low']:.1f}@{ts(s['low_ms'])} h {s['high']:.1f}@{ts(s['high_ms'])}"
        f" c {s['close']:.1f}@{ts(s['close_ms'])} ({s['ret']:+.2%}) v {s['volume']:.1f} d {s['delta']:+.1f} buyshare {bs} n {s['n']}"
    )


def report(state: dict[str, Any]) -> list[str]:
    """The printed recon (one string per line), the NEW_EVENTS line last."""
    L: list[str] = []
    a = state["args"]
    L.append(f"segment {ts(a['start_ms'])} -> {ts(a['end_ms'])} UTC (end exclusive), run {state['run_utc']}")
    for key in ("factors", "minutes"):
        d = state["detector"][key]
        if d.get("error"):
            L.append(f"{key}.csv ERROR {d['error']}")
            continue
        L.append(
            f"{key}.csv mtime {ts(d['mtime_ms'])} size {d['size']} lines {d['lines']} rows {d['rows']} last {d['last']}"
            f" | dated from start day {d['dated_from_start_day']} | written since start {d['written_since_start']}"
        )
        L += [f"  NEWROW {r}" for r in d["new_rows"]]
    ch = state["channel"]
    d = ch["public_live"]
    if d.get("error"):
        L.append(f"public-live ERROR {d['error']}")
    else:
        L.append(f"public-live lines {d['lines']} size {d['size']} mtime {ts(d['mtime_ms'])} last {d['last']} new {len(d['new'])}")
        L += [f"  NEW POST {p['post']} {p['date']} seen {p['seen']} charts {p['charts']} {p['text']!r}" for p in d["new"]]
    d = ch["trades"]
    if d.get("error"):
        L.append(f"trades-extracted ERROR {d['error']}")
    else:
        L.append(
            f"trades-extracted rows {d['rows']} size {d['size']} mtime {ts(d['mtime_ms'])} max uploaded {d['max_uploaded']} new {len(d['new'])}"
        )
        L += [f"  NEW TRADE {t}" for t in d["new"]]
    d = ch["ids"]
    L.append(f"ids.txt ERROR {d['error']}" if d.get("error") else f"ids.txt lines {d['lines']} mtime {ts(d['mtime_ms'])}")
    d = ch["calls"]
    L.append(
        f"calls.csv ERROR {d['error']}" if d.get("error") else f"calls.csv SAV lines {d['lines']} {d['ids']} mtime {ts(d['mtime_ms'])}"
    )
    d = ch["library"]
    L.append(f"library ERROR {d['error']}" if d.get("error") else f"LIB dated from start day {d['dated_from_start_day']} new {d['new']}")

    m = state["market"]
    if m.get("error"):
        L.append(f"market ERROR {m['error']}")
    if m.get("truncated"):
        L.append(f"market TRUNCATED {m['truncated']} (bars after it are missing, see gaps)")
    prev = m.get("prev_bar")
    if prev:
        diff = f" (diff vs --prev-close {m['prev_close_diff']:+.2f})" if m.get("prev_close_diff") is not None else ""
        L.append(f"shared bar {ts(prev[0])} close {prev[4]:.2f}{diff}")
    if m.get("close_to_close") is not None:
        L.append(f"close-to-close {prev[4]:.1f} -> {m['body']['close']:.1f} ({m['close_to_close']:+.2%})")
    L.append(_fmt_summary("BODY", m.get("body")))
    L.append("gaps " + (", ".join(f"{ts(g0)}-{ts(g1)}" for g0, g1 in m.get("gaps", [])) or "none"))
    if m.get("zone_distance"):
        zd = m["zone_distance"]
        L.append(
            f"zone {m['zone'][0]:.0f}-{m['zone'][1]:.0f}: touch {ts(m['zone_touch_ms'])}, low {zd['low_vs_zone_hi']:+.2%} close {zd['close_vs_zone_hi']:+.2%} vs zone top"
        )
    for lv in m.get("levels", []):
        L.append(f"  touch {lv['level']:g} {ts(lv['first_ms'])} bars {lv['bars']}")
    for w in m.get("windows", []):
        L.append(
            f"  {ts(w['from_ms'])} o {w['open']:.0f} h {w['high']:.0f} l {w['low']:.0f} c {w['close']:.0f} v {w['volume']:.1f} d {w['delta']:+.1f} n {w['n']}"
        )
    if m.get("top_delta"):
        L.append(f"largest |delta| 1m bars (top {TOP_DELTA}):")
        L += [f"  {ts(b[0])} o {b[1]:.1f} h {b[2]:.1f} l {b[3]:.1f} c {b[4]:.1f} v {b[5]:.2f} d {b[6]:+.2f}" for b in m["top_delta"]]

    db = state["db"]
    if db.get("error"):
        L.append(f"db ERROR {db['error']}")
    else:
        L.append(f"closed walls >= {WALL_MIN_BTC} BTC in {WALL_LO}-{WALL_HI} (segment): {len(db['walls'])}")
        L += [
            f"  {w['venue']} {w['symbol']} {w['side']} {w['price']:.1f} closed {ts(w['close_ms'])} max {w['size_max']:.0f} traded {w['traded']} {w['reason']}"
            for w in db["walls"]
        ]
        last = db["liq_last_ts"]
        lag = " LAGGING: rows reach the table up to ~5 min late, rerun later for the tail" if db["liq_lagging"] else ""
        L.append(f"liquidations last row {ts(last * 1000) if last else '-'}{lag}")
        L.append(
            "BTC liq by side (sell = long liq): "
            + (", ".join(f"{r['side']} {r['n']} / {r['notional_usd'] / 1e6:.3f} M$" for r in db["liq_by_side"]) or "none")
        )
        for r in db["liq_by_venue"]:
            L.append(
                f"  {r['venue']} {r['symbol']} {r['side']} n {r['n']} {r['notional_usd'] / 1e6:.3f} M$ qty {r['qty']:.3f}"
                f" px {r['price_min']:.1f}-{r['price_max']:.1f} {ts(r['first_ts'] * 1000)}-{ts(r['last_ts'] * 1000)}"
            )
        L += [
            f"  big {ts(r['ts'] * 1000)} {r['venue']} {r['symbol']} {r['side']} {r['qty']:.3f} @ {r['price']:.1f} {r['notional_usd']:.0f} $"
            for r in db["liq_biggest"]
        ]
    yes, reasons = state["new_events"]
    L.append(f"NEW_EVENTS: {'yes' if yes else 'no'}" + (f" ({'; '.join(reasons)})" if reasons else ""))
    return L


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--start", required=True, help="first bar of the segment body, UTC (e.g. 2027-01-01T17:55)")
    ap.add_argument("--end", help="exclusive end, UTC; default: end of the last closed 1m bar")
    ap.add_argument("--levels", help="comma/space separated levels, or @FILE with one or more per line")
    ap.add_argument("--prev-close", type=float, help="close of the previous note's last bar (checked against the shared bar)")
    ap.add_argument("--zone", default=f"{DEFAULT_ZONE[0]:.0f}-{DEFAULT_ZONE[1]:.0f}", help="plan zone LO-HI (default: %(default)s)")
    ap.add_argument("--json-out", type=Path, help="write the full state (bars included) as JSON")
    a = ap.parse_args(argv)

    start_ms = parse_utc(a.start)
    end_ms = parse_utc(a.end) if a.end else last_closed_end(time.time())
    if end_ms <= start_ms:
        ap.error("--end must be after --start")
    if a.levels is None:
        levels = [float(x) for x in DEFAULT_LEVELS]
    elif a.levels.startswith("@"):
        levels = parse_levels(Path(a.levels[1:]).read_text(encoding="utf-8"))
    else:
        levels = parse_levels(a.levels)
    zone = parse_zone(a.zone)

    state: dict[str, Any] = {
        "run_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "args": {"start_ms": start_ms, "end_ms": end_ms, "levels": levels, "zone": list(zone), "prev_close": a.prev_close},
        "detector": {"factors": csv_state(FACTORS, start_ms), "minutes": csv_state(MINUTES, start_ms)},
        "channel": {
            "public_live": public_live_state(PUBLIC_LIVE, start_ms),
            "trades": trades_state(TRADES, start_ms),
            "ids": ids_state(STREAM_IDS),
            "calls": sav_calls(CALLS),
            "library": library_state(LIBRARY, start_ms),
        },
    }
    bars, err = asyncio.run(fetch_market(start_ms - MINUTE_MS, end_ms))
    state["market"] = {**market_state(bars, start_ms, end_ms, levels, zone, a.prev_close), "error": err}
    if err and state["market"]["body"]:  # partial data: keep the bars, mark where they stop; NEW_EVENTS is not "missing"
        state["market"]["error"] = None
        state["market"]["truncated"] = f"last fetched bar {ts(bars[-1][0])}, then {err}"
    state["db"] = db_state(DB, start_ms, end_ms)
    state["new_events"] = new_events(state)
    for line in report(state):
        print(line)
    print(f"rss {cmn.rss_mb():.0f} MB", file=sys.stderr)
    if a.json_out:
        cmn.write_json(a.json_out, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
