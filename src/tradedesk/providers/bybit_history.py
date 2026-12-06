"""Bybit public order book history (`quote-saver.bycsi.com`, the files behind bybit.com "history-data"), no key.

One zip per category-symbol-UTC day: ``/orderbook/<category>/<SYMBOL>/<YYYY-MM-DD>_<SYMBOL>_ob<depth>.data.zip`` holding
one JSON-lines file, the recorded websocket stream ``orderbook.<depth>.<SYMBOL>``: a ``snapshot`` (full top-``depth``
book) at about 00:00 UTC, then ``delta`` messages every ~100 ms (``[price, size]`` strings per side; size "0" deletes
the level), and a closing snapshot at about 00:00 UTC of the next day. Measured 06.12.2026 from this server:

- linear (USDT perps): ob500 from 2023-01-18 to 2025-08-20, ob200 from 2025-08-21 (first/last days found by HEAD
  bisection, days in between were not all checked); spot: ob200 from 2025-04-29; inverse: ob200 seen on 2026-12-01 only.
- BTCUSDT linear 2026-12-01: 236 MB zip, 1.37 GB unzipped, 863 831 lines (2 snapshots, the rest deltas), update ids
  ``u`` without a gap, no crossed book; 2026-12-05 is 463 MB. Pure-Python replay of that day: ~1-2.5 min.
- Depth is narrow for majors: the deepest level of the first snapshot sat +-0.05 % from mid for BTCUSDT linear ob200
  (+-0.08 % with ob500 on 2025-08-20), +-0.13 % ETHUSDT linear, +-0.3 % BTCUSDT spot, +-2.75 % SOLUSDT linear.

The whole zip is downloaded into memory (hundreds of MB for majors) and replayed in a worker thread into a grid of
top-of-book snapshots (``sample_book_zip``). Used by research scripts, not by MCP tools. All I/O goes through
``core.http.Http``; file contents are untrusted third-party data.
"""

from __future__ import annotations

import asyncio
import heapq
import io
import json
import math
import re
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime
from typing import Any

import numpy as np

from ..core.envelope import Fetched
from ..core.errors import ProviderError
from ..core.http import Http

BASE_URL = "https://quote-saver.bycsi.com"
CATEGORIES = ("linear", "inverse", "spot")
# Linear files switch from 500 to 200 levels on this day (last ob500 file: 2025-08-20; measured 06.12.2026).
DEPTH_SWITCH_DAY = "2025-08-21"
# One file is 0.1-0.5 GB: few requests, each allowed minutes. No published limit (CloudFront in front of S3).
RATE_PER_SECOND = 0.5
BURST = 2
TIMEOUT_S = 300.0
DAY_MS = 86_400_000
# Output grid cap (rows x levels): 4 float64 arrays, so 25M cells = 0.8 GB. A day at 1 s fits up to 289 levels, at
# 100 ms up to 28 (the server has 12 GB, no swap, and runs the MCP service and the collector).
MAX_CELLS = 25_000_000
# Longest accepted line of an unzipped file: an ob1000 snapshot is ~60 KB. Bounds memory on a member without newlines.
MAX_LINE = 4 * 1024 * 1024
_SYMBOL = re.compile(r"[A-Z0-9]{2,30}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NAME = "bybit_history"
# What reading or parsing an untrusted archive may raise (RecursionError is a RuntimeError: deeply nested JSON).
_PARSE_ERRORS = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
    EOFError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    OverflowError,
    RuntimeError,
)


def file_depth(category: str, day: str) -> int:
    """Levels per side in the archive file of ``category`` on ``day``: spot 200; linear and inverse 500 before
    ``DEPTH_SWITCH_DAY``, 200 from it (inverse before 2026-12 not checked)."""
    if category == "spot":
        return 200
    return 500 if day < DEPTH_SWITCH_DAY else 200


def file_path(category: str, symbol: str, day: str, depth: int) -> str:
    return f"/orderbook/{category}/{symbol}/{day}_{symbol}_ob{depth}.data.zip"


def _bad(detail: str) -> ProviderError:
    return ProviderError(_NAME, "backend_error", detail)


def iter_book_messages(blob: bytes) -> Iterator[tuple[str, int, int, list, list]]:
    """``(type, ts_ms, u, bids, asks)`` per line of an archive zip, in file order, streamed (the unzipped file is
    never held in memory). ``type`` is 'snapshot' or 'delta'; ``ts_ms`` is the message ``ts`` (Bybit system time;
    the matching-engine ``cts`` is not used); ``bids`` / ``asks`` are ``[price, size]`` string pairs as in the file.
    Raises ``ProviderError`` (backend_error) on a bad zip, a line longer than ``MAX_LINE`` bytes, or a malformed line
    (``ts`` and ``u`` must be JSON integers)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
        names = [n for n in zf.namelist() if n.endswith(".data")]
    except _PARSE_ERRORS as e:
        raise _bad(f"bad zip: {type(e).__name__}") from None
    if not names:
        raise _bad("zip without a .data file")
    try:
        fh = zf.open(names[0])
    except _PARSE_ERRORS as e:
        raise _bad(f"bad zip member: {type(e).__name__}") from None
    with fh:
        i = 0
        while True:
            i += 1
            try:
                raw = fh.readline(MAX_LINE)
            except _PARSE_ERRORS as e:
                raise _bad(f"bad zip data at line {i}: {type(e).__name__}") from None
            if not raw:
                return
            if len(raw) >= MAX_LINE and not raw.endswith(b"\n"):
                raise _bad(f"line {i} longer than {MAX_LINE} bytes")
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw)
                kind = msg["type"]
                d = msg["data"]
                ts, u, bids, asks = msg["ts"], d["u"], d["b"], d["a"]
            except _PARSE_ERRORS as e:
                raise _bad(f"bad line {i}: {type(e).__name__}") from None
            if type(ts) is not int or type(u) is not int:
                raise _bad(f"bad line {i}: ts and u must be integers")
            if kind not in ("snapshot", "delta") or not isinstance(bids, list) or not isinstance(asks, list):
                raise _bad(f"bad line {i}: unexpected type or sides")
            yield kind, ts, u, bids, asks


def _apply(side: dict[float, float], levels: list, line: str) -> None:
    try:
        for lvl in levels:
            # the files always hold [price, size] string pairs; anything else would unpack silently ("15" -> 1, 5)
            if not (isinstance(lvl, list | tuple) and len(lvl) == 2 and type(lvl[0]) is str and type(lvl[1]) is str):
                raise _bad(f"bad level in {line}: expected a [price, size] string pair, got {type(lvl).__name__}")
            p, q = lvl
            px, qty = float(p), float(q)
            if not (math.isfinite(px) and px > 0 and math.isfinite(qty) and qty >= 0):
                raise _bad(f"bad level in {line}: price {p!r} size {q!r}")
            if qty == 0:
                side.pop(px, None)
            else:
                side[px] = qty
    except (ValueError, TypeError) as e:
        raise _bad(f"bad level in {line}: {type(e).__name__}") from None


def replay_book(
    messages: Iterable[tuple[str, int, int, list, list]], *, start_ms: int, end_ms: int, every_ms: int, levels: int
) -> dict[str, Any]:
    """Rebuild the book from snapshot + deltas and sample its top ``levels`` per side on the grid
    ``start_ms, start_ms + every_ms, ...`` (< ``end_ms``). Row g is emitted at the first message with ``ts > g`` and
    holds the book after every message before it, so a later message never leaks into an earlier row; if the file
    later has a message with ``ts <= g`` (``ts`` going backwards, counted in ``ts_backwards``), row g lacks it. Rows
    are NaN where the book is unknown: before the first snapshot, after the last message, and from a delta whose
    ``u`` is not the previous ``u + 1`` until the next snapshot (a gap is counted, never patched).

    Returns ``ts`` (int64 ms, shape n), ``bid_px`` / ``bid_qty`` / ``ask_px`` / ``ask_qty`` (float, shape n x levels;
    bids best first = descending price, asks ascending; size in base units, e.g. BTC; NaN past the book's depth),
    and counts ``messages``, ``snapshots``, ``u_gaps``, ``ts_backwards``, ``unknown_rows``, ``crossed_rows`` (known
    rows with best bid >= best ask, emitted as they are), ``first_ts`` / ``last_ts`` (None if empty).
    Memory is n x levels x 32 bytes: a day at 1 s with 50 levels is ~140 MB; n x levels above ``MAX_CELLS`` raises
    ``ValueError``, and so does ``every_ms`` longer than ``end_ms - start_ms``; a non-int ``every_ms`` / ``levels``
    (float, bool, None) raises ``TypeError``."""
    if type(every_ms) is not int or type(levels) is not int:
        raise TypeError("every_ms and levels must be int")
    if every_ms <= 0 or levels <= 0 or end_ms <= start_ms:
        raise ValueError("every_ms and levels must be positive and end_ms > start_ms")
    if every_ms > end_ms - start_ms:  # also keeps every_ms * arange within int64 (no raw OverflowError)
        raise ValueError("every_ms must not exceed end_ms - start_ms")
    n = -(-(end_ms - start_ms) // every_ms)
    if n * levels > MAX_CELLS:
        raise ValueError(f"grid of {n} rows x {levels} levels exceeds {MAX_CELLS} cells")
    out = {c: np.full((n, levels), np.nan) for c in ("bid_px", "bid_qty", "ask_px", "ask_qty")}
    bids: dict[float, float] = {}
    asks: dict[float, float] = {}
    valid = False
    prev_u: int | None = None
    count = snaps = gaps = backwards = unknown = crossed = 0
    first_ts: int | None = None
    last_ts: int | None = None
    k = 0  # next grid row; its time is start_ms + k * every_ms

    def emit(row: int) -> None:
        nonlocal unknown, crossed
        if not valid:
            unknown += 1
            return
        top_b = heapq.nlargest(levels, bids)
        top_a = heapq.nsmallest(levels, asks)
        if top_b and top_a and top_b[0] >= top_a[0]:
            crossed += 1
        for side, keys, pcol, qcol in ((bids, top_b, "bid_px", "bid_qty"), (asks, top_a, "ask_px", "ask_qty")):
            out[pcol][row, : len(keys)] = keys
            out[qcol][row, : len(keys)] = [side[p] for p in keys]

    for kind, ts, u, b, a in messages:
        count += 1
        first_ts = ts if first_ts is None else first_ts
        if last_ts is not None and ts < last_ts:
            backwards += 1
        last_ts = ts
        while k < n and start_ms + k * every_ms < ts:
            emit(k)
            k += 1
        if kind == "snapshot":
            snaps += 1
            bids, asks = {}, {}
            valid = True
        elif prev_u is not None and u != prev_u + 1:
            gaps += 1
            valid = False
        prev_u = u
        if not valid:
            continue
        _apply(bids, b, f"message {count}")
        _apply(asks, a, f"message {count}")
    if k < n and last_ts is not None and start_ms + k * every_ms == last_ts:
        emit(k)
        k += 1
    unknown += n - k  # past the last message (or no messages at all): the book there is unknown
    return {
        "ts": start_ms + every_ms * np.arange(n, dtype=np.int64),
        **out,
        "messages": count,
        "snapshots": snaps,
        "u_gaps": gaps,
        "ts_backwards": backwards,
        "unknown_rows": unknown,
        "crossed_rows": crossed,
        "first_ts": first_ts,
        "last_ts": last_ts,
    }


def sample_book_zip(blob: bytes, *, start_ms: int, end_ms: int, every_ms: int = 1000, levels: int = 50) -> dict[str, Any]:
    """``replay_book`` over the messages of one archive zip (``iter_book_messages``)."""
    return replay_book(iter_book_messages(blob), start_ms=start_ms, end_ms=end_ms, every_ms=every_ms, levels=levels)


def day_start_ms(day: str) -> int:
    return int(datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=UTC).timestamp() * 1000)


class BybitHistory:
    name = _NAME

    def __init__(self, http: Http) -> None:
        self.http = http

    async def orderbook_day(
        self, category: str, symbol: str, day: str, *, depth: int | None = None, every_ms: int = 1000, levels: int = 50
    ) -> Fetched:
        """One UTC day of the order book of ``symbol`` (``category`` linear | inverse | spot) sampled every
        ``every_ms`` with the top ``levels`` per side (``replay_book`` layout plus ``category``, ``symbol``, ``day``,
        ``depth``, ``every_ms``, ``levels``). ``depth`` defaults to ``file_depth``. 404 -> ``data_unavailable`` (no
        file for that day or depth). Downloads the whole file (0.1-0.5 GB for majors) and replays it in a thread.
        A grid above ``MAX_CELLS`` (day rows x ``levels``), ``every_ms`` outside 100 ms .. one day, or a non-int
        ``every_ms`` / ``levels`` / ``depth`` is refused before the download (``config``)."""
        if type(every_ms) is not int or type(levels) is not int or (depth is not None and type(depth) is not int):
            raise ProviderError(self.name, "config", "every_ms, levels and depth must be int")
        if category not in CATEGORIES:
            raise ProviderError(self.name, "config", f"category must be one of {CATEGORIES}")
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
            raise ProviderError(self.name, "config", f"bad symbol {symbol!r}")
        if not isinstance(day, str) or not _DAY.fullmatch(day):
            raise ProviderError(self.name, "config", f"bad day {day!r}")
        try:
            start = day_start_ms(day)
        except ValueError:
            raise ProviderError(self.name, "config", f"bad day {day!r}") from None
        depth = depth if depth is not None else file_depth(category, day)
        if depth not in (50, 200, 500, 1000) or not 0 < levels <= depth or not 100 <= every_ms <= DAY_MS:
            raise ProviderError(self.name, "config", f"depth in (50, 200, 500, 1000), 0 < levels <= depth, 100 <= every_ms <= {DAY_MS}")
        if -(-DAY_MS // every_ms) * levels > MAX_CELLS:
            raise ProviderError(self.name, "config", f"grid of a day every {every_ms} ms x {levels} levels exceeds {MAX_CELLS} cells")
        f = await self.http.get_bytes(file_path(category, symbol, day, depth), tool="orderbook_day")
        data = await asyncio.to_thread(sample_book_zip, f.data, start_ms=start, end_ms=start + DAY_MS, every_ms=every_ms, levels=levels)
        meta = {"category": category, "symbol": symbol, "day": day, "depth": depth, "every_ms": every_ms, "levels": levels}
        return Fetched({**data, **meta}, f.evidence.model_copy(update={"args": meta}))

    async def aclose(self) -> None:
        await self.http.aclose()
