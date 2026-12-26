"""Binance aggregated trades (``aggTrades``) from the public archive ``data.binance.vision``, no key.

One zip per market-symbol-UTC day: ``/data/spot/daily/aggTrades/<SYM>/<SYM>-aggTrades-<YYYY-MM-DD>.zip`` (spot) and
``/data/futures/um/daily/aggTrades/<SYM>/...`` (USD-M futures). One CSV row per aggregated trade: one taker order filled
at one price (several maker fills merged). Columns ``agg_trade_id, price, quantity, first_trade_id, last_trade_id,
transact_time, is_buyer_maker`` (+ ``is_best_match`` on spot). USD-M files carry a header row and ``true``/``false``;
spot files have no header and ``True``/``False``, and their times are microseconds from 2025-01-01 (milliseconds
before). ``is_buyer_maker`` true means the buyer was the resting order, i.e. the taker (aggressor) SOLD.

A BTCUSDT day is tens to hundreds of MB zipped, so the archive is never swept: callers ask for windows (events +- a
few hours), the provider downloads only the day files covering them, keeps only the 2-hour UTC blocks (``BLOCK_MS``)
that the windows touch as small compressed ``.npz`` files in a cache outside git (``default_cache_dir()``, under a format version
``CACHE_VERSION``: bump it whenever parsing or checks change, old blocks are then never read) and drops the zip. A
lock file lets one process download at a time (a second one gets ``rate_limited`` at once, it does not queue); cached
blocks are read without it. A cache this process cannot write (another user's) -> ``config`` naming the fix. One
call holds all its blocks in memory, so it is capped (``MAX_BLOCKS_PER_CALL``, ``MAX_SPAN_MS_PER_CALL``): many events
are fetched in several calls.

Times are normalised to epoch milliseconds (exchange time ``T``). Used by research scripts, not by MCP tools; all
network I/O goes through ``core.http.Http``; file contents are untrusted third-party data (parsed as numbers only,
cache files are read with ``allow_pickle=False``).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import io
import os
import re
import stat
import tempfile
import zipfile
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from ..core.envelope import Evidence, Fetched
from ..core.errors import ProviderError
from ..core.http import Http

BASE_URL = "https://data.binance.vision"
MARKETS = {"spot": "data/spot", "um": "data/futures/um"}
# Few large files: one request every 2 s, no burst. httpx applies the timeout per phase, not to the whole body.
RATE_PER_SECOND = 0.5
BURST = 1
TIMEOUT_S = 180.0
DAY_MS = 86_400_000
BLOCK_MS = 2 * 3_600_000  # cache unit: a 2-hour UTC block (00-02, 02-04, ...); divides a day
MAX_WINDOW_MS = DAY_MS  # one window at most a day: ask for windows around events, not for the archive
# Memory bound of one `windows` call: it holds every block it touches plus a copy per window. A quiet BTCUSDT USD-M
# block is 4-13 MB in memory (2026-12-17), so 24 blocks (2 days) and 48 h of windows stay well under 1 GB even on a
# day several times busier. More events: split them into several calls.
MAX_BLOCKS_PER_CALL = 24
MAX_SPAN_MS_PER_CALL = MAX_BLOCKS_PER_CALL * BLOCK_MS  # summed window lengths (overlapping windows each count)
CACHE_VERSION = "v1"  # cache layout + parsing checks; bump on any change so stale blocks are never served
COLUMNS = ("ts_ms", "price", "qty", "is_buyer_maker")
CHUNK_BYTES = 16 << 20  # CSV bytes parsed at a time: memory stays bounded whatever the day's size
_US_THRESHOLD = 10**14  # a time above this is in microseconds (ms reach it only in year 5138)
_SYMBOL = re.compile(r"[A-Z0-9]{2,30}")
_NAME = "binance_aggtrades"
_BOOLS = ((b"True", b"1"), (b"true", b"1"), (b"False", b"0"), (b"false", b"0"))


def default_cache_dir() -> Path:
    """``$TRADEDESK_AGENTS_CACHE_DIR/aggtrades``, by default ``~/.cache/tradedesk-agents/aggtrades`` (outside git)."""
    root = os.environ.get("TRADEDESK_AGENTS_CACHE_DIR") or str(Path.home() / ".cache" / "tradedesk-agents")
    return Path(root) / "aggtrades"


def user_lock_dir() -> Path:
    """``~/.cache/tradedesk/aggtrades-lock``: where this user keeps the download lock of a cache whose own ``.lock``
    another user created with mode 600 (so this process cannot open it even read-only)."""
    return Path.home() / ".cache" / "tradedesk" / "aggtrades-lock"


def _bad(detail: str) -> ProviderError:
    return ProviderError(_NAME, "backend_error", detail)


def _cfg(detail: str) -> ProviderError:
    return ProviderError(_NAME, "config", detail)


def _regular_lock(fd: int) -> int:
    """``fd`` if it is a regular file, else close it -> ``config`` (a FIFO or device in place of the cache's .lock)."""
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        regular = False
    if not regular:
        os.close(fd)
        raise _cfg("cannot open the aggTrades cache lock: the cache's .lock is not a regular file")
    return fd


def _check(market: str, symbol: str) -> None:
    if market not in MARKETS:
        raise _cfg(f"market must be one of {tuple(MARKETS)}")
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise _cfg(f"bad symbol {symbol!r}")


def day_path(market: str, symbol: str, day: str) -> str:
    """Archive path of one UTC day (validated: ``config`` error on a bad market, symbol or day)."""
    _check(market, symbol)
    try:
        date.fromisoformat(day)
    except (TypeError, ValueError):
        raise _cfg(f"bad day {day!r}") from None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise _cfg(f"bad day {day!r}")
    return f"/{MARKETS[market]}/daily/aggTrades/{symbol}/{symbol}-aggTrades-{day}.zip"


def empty_trades() -> dict[str, np.ndarray]:
    return {
        "ts_ms": np.empty(0, dtype=np.int64),
        "price": np.empty(0),
        "qty": np.empty(0),
        "is_buyer_maker": np.empty(0, dtype=bool),
    }


def concat_trades(parts: Iterable[dict[str, np.ndarray]]) -> dict[str, np.ndarray]:
    parts = list(parts)
    if not parts:
        return empty_trades()
    return {c: np.concatenate([p[c] for p in parts]) for c in COLUMNS}


def slice_trades(t: dict[str, np.ndarray], start_ms: int, end_ms: int) -> dict[str, np.ndarray]:
    """Rows with ``start_ms <= ts_ms < end_ms`` (no ordering assumed)."""
    m = (t["ts_ms"] >= start_ms) & (t["ts_ms"] < end_ms)
    return {c: t[c][m] for c in COLUMNS}


def _parse_lines(buf: bytes) -> dict[str, np.ndarray]:
    for old, new in _BOOLS:
        buf = buf.replace(old, new)
    lines = buf.split(b"\n", 1)
    if lines and lines[0][:1] and not lines[0][:1].isdigit():  # header row (USD-M files)
        buf = lines[1] if len(lines) > 1 else b""
    if not buf.strip():
        return empty_trades()
    try:
        a = np.loadtxt(io.BytesIO(buf), delimiter=",", usecols=(1, 2, 5, 6), dtype=np.float64, ndmin=2, comments=None)
    except (ValueError, IndexError) as e:
        raise _bad(f"bad aggTrades csv: {str(e)[:120]}") from None
    price, qty, ts_f, side = a[:, 0], a[:, 1], a[:, 2], a[:, 3]
    # NaN / inf / non-positive values would reach the analytics (floor(nan) in volume_profile); a time outside
    # (0, 2**62) would overflow the int64 cast. Checked before casting.
    if not (np.isfinite(price) & (price > 0) & np.isfinite(qty) & (qty > 0)).all():
        raise _bad("bad aggTrades csv: price and quantity must be finite and > 0")
    if not (np.isfinite(ts_f) & (ts_f > 0) & (ts_f < 2.0**62)).all():
        raise _bad("bad aggTrades csv: transact_time out of range")
    ts = ts_f.astype(np.int64)
    ts = np.where(ts > _US_THRESHOLD, ts // 1000, ts)
    if not np.isin(side, (0.0, 1.0)).all():
        raise _bad("bad aggTrades csv: is_buyer_maker not a boolean")
    return {"ts_ms": ts, "price": price, "qty": qty, "is_buyer_maker": side == 1.0}


def iter_agg_chunks(blob: bytes, *, chunk_bytes: int = CHUNK_BYTES) -> Iterator[dict[str, np.ndarray]]:
    """Parsed column chunks (``COLUMNS``) of an archive ``aggTrades`` zip, in file order, streamed ``chunk_bytes`` of
    CSV at a time. A broken zip, a CRC mismatch, a line longer than ``chunk_bytes`` or a non-numeric field raises
    ``backend_error``."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if not names:
            raise _bad("zip without csv")
        with zf.open(names[0]) as fh:
            rest = b""
            while True:
                block = fh.read(chunk_bytes)
                if not block:
                    break
                buf = rest + block
                cut = buf.rfind(b"\n")
                if cut < 0:
                    if len(buf) > chunk_bytes:
                        raise _bad(f"aggTrades line longer than {chunk_bytes} bytes")
                    rest = buf
                    continue
                rest = buf[cut + 1 :]
                yield _parse_lines(buf[: cut + 1])
            if rest.strip():
                yield _parse_lines(rest)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError) as e:
        raise _bad(f"bad aggTrades zip: {type(e).__name__}: {str(e)[:120]}") from None


def parse_agg_trades(blob: bytes, start_ms: int | None = None, end_ms: int | None = None) -> dict[str, np.ndarray]:
    """Columns ``ts_ms`` (int64 epoch ms), ``price``, ``qty`` (base units), ``is_buyer_maker`` (bool; True: the taker
    sold) of an archive ``aggTrades`` zip, optionally only ``start_ms <= ts_ms < end_ms``. Stops reading once a chunk
    starts at or after ``end_ms`` (archive rows are in trade-id order, so time does not go back)."""
    parts = []
    for ch in iter_agg_chunks(blob):
        if end_ms is not None and len(ch["ts_ms"]) and ch["ts_ms"].min() >= end_ms:
            break
        if start_ms is not None or end_ms is not None:
            ch = slice_trades(ch, -(2**62) if start_ms is None else start_ms, 2**62 if end_ms is None else end_ms)
        parts.append(ch)
    return concat_trades(parts)


def blocks_for(start_ms: int, end_ms: int) -> list[int]:
    """Start times of the 2-hour UTC blocks that ``[start_ms, end_ms)`` touches."""
    first = start_ms // BLOCK_MS * BLOCK_MS
    return list(range(first, end_ms, BLOCK_MS))


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")


def block_name(symbol: str, block_ms: int) -> str:
    return f"{symbol}-{datetime.fromtimestamp(block_ms / 1000, UTC).strftime('%Y-%m-%d-%H')}.npz"


_FALLBACK_UMASK = 0o022  # block 644: others read, never write


def _umask() -> int:
    """The current umask without touching it: ``Umask:`` of /proc/self/status (Linux 4.7+), read-only and so safe
    from the worker threads that save blocks; elsewhere the conservative 022. Never ``os.umask``: setting it, even to
    restore at once, is process-wide, and a file another thread creates meanwhile would get mode 666."""
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8) & 0o777
    except (OSError, ValueError, IndexError):
        pass
    return _FALLBACK_UMASK


def _save_block(path: Path, t: dict[str, np.ndarray]) -> None:
    """Atomic write: a temp file unique to this writer, fsync'ed before ``os.replace`` (so a crash never leaves a
    zero-length block under the final name, and two writers never share a temp file). The block gets mode 664 less
    the umask, like a new cache ``.lock`` (the temp file is created 600): another user of a shared cache can read it
    instead of downloading the day again and replacing the block with their own."""
    part: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".part", delete=False) as fh:
            part = Path(fh.name)
            # Deflated: real BTCUSDT blocks shrink 5-7x (a busy USD-M block 14 MB -> 2 MB). np.load reads deflated and
            # stored npz alike, so blocks written uncompressed under the same CACHE_VERSION stay valid (no bump).
            np.savez_compressed(fh, **t)
            fh.flush()
            os.fchmod(fh.fileno(), 0o664 & ~_umask())
            os.fsync(fh.fileno())
        os.replace(part, path)
    except OSError as e:
        if part is not None:
            part.unlink(missing_ok=True)
        raise _cfg(f"cannot write {path.name}: {type(e).__name__}") from None


_DTYPES = {"ts_ms": np.dtype(np.int64), "price": np.dtype(np.float64), "qty": np.dtype(np.float64), "is_buyer_maker": np.dtype(bool)}


def _load_block(path: Path) -> dict[str, np.ndarray] | None:
    """A cache block, or None when the file is absent, broken in any way (empty, truncated, not an npz, wrong
    columns, column lengths or dtypes): the cache is untrusted state, a bad file is simply fetched again."""
    try:
        with np.load(path, allow_pickle=False) as z:
            t = {c: z[c] for c in COLUMNS}
    except Exception:  # np.load raises EOFError, ValueError, OSError, BadZipFile, KeyError, ...
        return None
    if len({len(v) for v in t.values()}) != 1 or any(v.ndim != 1 for v in t.values()):
        return None
    if any(t[c].dtype != _DTYPES[c] for c in COLUMNS):  # e.g. a string ts_ms would break slice_trades later
        return None
    return t


async def _to_thread_to_end(fn: Any, *args: Any) -> Any:
    """``asyncio.to_thread`` whose cancellation waits for the thread to finish before it propagates. A thread cannot
    be interrupted, so a plain ``to_thread`` cancelled mid-parse would let the caller's ``finally`` release the
    download locks while the day zip and its parse are still in memory, and the next call would start a second
    download beside it (memory x2). The result of a cancelled run is dropped."""
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        while not fut.done():  # bounded: the thread parses or writes one day at most; repeated cancels wait too
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({fut})  # never cancels `fut`, never raises its error
        if not fut.cancelled():
            fut.exception()  # mark retrieved: no "exception was never retrieved" log
        raise


def _split_day(blob: bytes, blocks: list[int]) -> dict[int, dict[str, np.ndarray]]:
    """The given 2-hour blocks of one day zip (all of the same UTC day), each as its own columns. A row outside the
    file's UTC day -> ``backend_error`` (checked on the chunks read; reading stops after the last wanted block)."""
    want = sorted(blocks)
    day0 = want[0] // DAY_MS * DAY_MS
    end = want[-1] + BLOCK_MS
    parts: dict[int, list[dict[str, np.ndarray]]] = {b: [] for b in want}
    for ch in iter_agg_chunks(blob):
        if len(ch["ts_ms"]) and (ch["ts_ms"].min() < day0 or ch["ts_ms"].max() >= day0 + DAY_MS):
            raise _bad(f"aggTrades row outside the file's UTC day {_day(day0)}")
        if len(ch["ts_ms"]) and ch["ts_ms"].min() >= end:
            break
        for b in want:
            parts[b].append(slice_trades(ch, b, b + BLOCK_MS))
    return {b: concat_trades(p) for b, p in parts.items()}


class BinanceAggTrades:
    name = _NAME

    def __init__(self, http: Http, cache_dir: str | Path | None = None) -> None:
        self.http = http
        self.cache_dir = Path(cache_dir) if cache_dir is not None else default_cache_dir()
        self._lock = asyncio.Lock()

    def _block_path(self, market: str, symbol: str, block_ms: int) -> Path:
        return self.cache_dir / CACHE_VERSION / market / symbol / block_name(symbol, block_ms)

    def _check_writable(self, market: str, symbol: str) -> None:
        """``config`` before any request when new blocks could not be saved: the nearest existing path on the way to
        them is not a directory, or this process cannot write it (a cache another user made)."""
        d = self._block_path(market, symbol, 0).parent
        while not os.path.exists(d) and d != d.parent:  # os.path: False on any OSError, never raises
            d = d.parent
        if not os.path.isdir(d):
            raise _cfg(f"the aggTrades cache path is not a directory ({d.name})")
        if not os.access(d, os.W_OK | os.X_OK):
            try:
                owner = f"uid {d.stat().st_uid}"
            except OSError:
                owner = "unknown"
            raise _cfg(
                f"the aggTrades cache is not writable by this user (uid {os.getuid()}; its directory {d.name!r} "
                f"belongs to {owner}): missing blocks cannot be saved; point TRADEDESK_AGENTS_CACHE_DIR at a "
                "directory this user owns"
            )

    def _open_lock(self) -> int:
        """The cache's own ``.lock``, shared by every process on this cache that can open it: created with mode 664
        (less the umask), and opened read-only when this user may not write it (flock works on a read-only
        descriptor), so one process downloads at a time whichever user runs it. Only when even that is refused (an old
        ``.lock`` another user made with mode 600; its owner can ``chmod 644`` it) a per-user lock for this cache in
        ``user_lock_dir()``: processes of one user on one cache still share one lock path, but do not exclude the
        other user's; that only matters if both can write the cache, and blocks are written atomically anyway.
        Anyone who can open the cache's ``.lock`` (a 644 one: any user who can reach the cache directory) may hold it
        for as long as they like, and every download meanwhile gets ``rate_limited``: accepted, it is what a shared
        lock means. The ``.lock`` is opened with ``O_NOFOLLOW | O_NONBLOCK`` and must be a regular file: a symlink
        (its target is never created) or a FIFO / device in its place (opening a FIFO would block for ever) ->
        ``config``; ``O_NONBLOCK`` does not change ``flock`` on a regular file."""
        path = self.cache_dir / ".lock"
        flags = os.O_NOFOLLOW | os.O_NONBLOCK
        fd: int | None = None
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_RDWR | flags, 0o664)
        except PermissionError:
            pass
        except OSError as e:  # ELOOP: a symlink in place of the .lock; EISDIR: a directory
            raise _cfg(f"cannot open the aggTrades cache lock: {type(e).__name__}") from None
        if fd is None:
            try:
                fd = os.open(path, os.O_RDONLY | flags)
            except OSError as e:  # absent (a directory this user cannot create files in) or not readable either
                if e.errno == errno.ELOOP:
                    raise _cfg("cannot open the aggTrades cache lock: the cache's .lock is a symlink") from None
        if fd is not None:
            return _regular_lock(fd)
        try:
            key = hashlib.sha256(str(self.cache_dir.resolve()).encode()).hexdigest()[:16]
            user_lock_dir().mkdir(parents=True, exist_ok=True)
            return os.open(user_lock_dir() / f"{key}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        except (OSError, RuntimeError) as e:  # Path.home() raises RuntimeError without HOME and a passwd entry
            raise _cfg(
                "cannot open the aggTrades download lock: this user can neither write nor read the cache's .lock "
                f"(its owner can chmod 644 it) and ~/.cache/tradedesk/aggtrades-lock failed too: {type(e).__name__}"
            ) from None

    def _acquire_file_lock(self) -> int:
        fd = self._open_lock()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise ProviderError(_NAME, "rate_limited", "another process is downloading aggTrades (one at a time)") from None
        except OSError as e:
            os.close(fd)
            raise _cfg(f"cannot lock the aggTrades cache: {type(e).__name__}") from None
        return fd

    def _read_cache(self, market: str, symbol: str, blocks: Iterable[int], loaded: dict[int, dict[str, np.ndarray]]) -> list[int]:
        """Load the cached ``blocks`` into ``loaded``; returns the ones still missing (absent or broken)."""
        missing: list[int] = []
        for b in blocks:
            t = _load_block(self._block_path(market, symbol, b))
            if t is None:
                missing.append(b)
            else:
                loaded[b] = t
        return missing

    async def windows(self, market: str, symbol: str, windows: list[tuple[int, int]], *, skip_missing: bool = False) -> Fetched:
        """Trades of ``symbol`` on ``market`` ('spot' | 'um') inside each ``[start_ms, end_ms)`` window (epoch ms UTC,
        each at most ``MAX_WINDOW_MS``). Data: one dict per window, in order: ``start_ms``, ``end_ms`` and the
        ``COLUMNS`` arrays sorted as in the archive, ``missing`` (the UTC days, ``YYYY-MM-DD``, of this window that the
        archive does not have; always empty unless ``skip_missing``), plus ``blocks_downloaded`` / ``blocks_cached``
        for the whole call.
        Each day file is downloaded once per call and only the 2-hour blocks the windows touch are kept in the cache;
        cached blocks are never downloaded again. Memory: the call holds every block it touches plus a copy of each
        window's rows, so it touches at most ``MAX_BLOCKS_PER_CALL`` distinct blocks (24 = 2 days) and its windows sum
        to at most ``MAX_SPAN_MS_PER_CALL`` (48 h); beyond that -> ``config`` before any request: split the events
        into several calls and drop each result before the next. A missing day (not published yet, symbol not
        listed) -> ``data_unavailable`` for the whole call; with ``skip_missing=True`` the call goes on instead and
        every window touching that day comes back with empty arrays and the day in its ``missing`` (never a partial
        window). Bad arguments, or blocks to download into a cache this process cannot write -> ``config`` before any
        request; another process downloading -> ``rate_limited``;
        other download or parse failures raise in both modes."""
        _check(market, symbol)
        wins: list[tuple[int, int]] = []
        for w in windows:
            try:
                a, z = int(w[0]), int(w[1])
            except (TypeError, ValueError, IndexError):
                raise _cfg(f"window must be (start_ms, end_ms), got {w!r}") from None
            if not 0 < a < z or z - a > MAX_WINDOW_MS:
                raise _cfg(f"window must have 0 < start_ms < end_ms and last at most {MAX_WINDOW_MS // 3_600_000} h, got {w!r}")
            wins.append((a, z))
        if not wins:
            raise _cfg("no windows")
        needed = sorted({b for a, z in wins for b in blocks_for(a, z)})
        span = sum(z - a for a, z in wins)
        if len(needed) > MAX_BLOCKS_PER_CALL or span > MAX_SPAN_MS_PER_CALL:
            raise _cfg(
                f"windows touch {len(needed)} 2-hour blocks and span {span / 3_600_000:.1f} h; at most "
                f"{MAX_BLOCKS_PER_CALL} blocks and {MAX_SPAN_MS_PER_CALL // 3_600_000} h per call (memory): split into calls"
            )
        loaded: dict[int, dict[str, np.ndarray]] = {}
        missing = self._read_cache(market, symbol, needed, loaded)
        cached = len(loaded)
        downloaded = 0
        ev: Evidence | None = None
        requested = False  # a download was attempted: the evidence must not claim a cache hit even if every day 404s
        if missing:
            self._check_writable(market, symbol)
            async with self._lock:
                fd = self._acquire_file_lock()
                try:
                    # Another call may have saved some of them while this one waited for the locks.
                    missing = self._read_cache(market, symbol, missing, loaded)
                    cached = len(loaded)
                    by_day: dict[str, list[int]] = {}
                    for b in missing:
                        by_day.setdefault(_day(b), []).append(b)
                    for day, blocks in by_day.items():
                        requested = True
                        try:
                            f = await self.http.get_bytes(day_path(market, symbol, day), tool="agg_trades_daily", expect_404=True)
                        except ProviderError as e:
                            if not (skip_missing and e.reason == "data_unavailable"):
                                raise
                            continue  # its blocks stay out of `loaded`: the windows touching them report the day
                        ev = ev or f.evidence
                        got = await _to_thread_to_end(_split_day, f.data, blocks)
                        del f
                        for b, t in got.items():
                            await _to_thread_to_end(_save_block, self._block_path(market, symbol, b), t)
                            loaded[b] = t
                            downloaded += 1
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
        out: list[dict[str, Any]] = []
        for a, z in wins:
            gone = sorted({_day(b) for b in blocks_for(a, z) if b not in loaded})
            t = empty_trades() if gone else slice_trades(concat_trades(loaded[b] for b in blocks_for(a, z)), a, z)
            out.append({"start_ms": a, "end_ms": z, **t, "missing": gone})
        meta = {"market": market, "symbol": symbol, "windows": len(wins)}
        if ev is None:
            ev = Evidence(provider=_NAME, tool="agg_trades_daily", args=meta, cached=not requested)
        else:
            ev = ev.model_copy(update={"args": meta})
        for w in out:
            w["blocks_downloaded"] = downloaded
            w["blocks_cached"] = cached
        return Fetched(out, ev)

    async def window(self, market: str, symbol: str, start_ms: int, end_ms: int) -> Fetched:
        """One window (see ``windows``): data is that window's dict."""
        f = await self.windows(market, symbol, [(start_ms, end_ms)])
        return Fetched(f.data[0], f.evidence)

    async def aclose(self) -> None:
        await self.http.aclose()
