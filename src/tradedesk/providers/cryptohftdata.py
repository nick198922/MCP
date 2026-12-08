"""CryptoHFTData public order-book history (`api.cryptohftdata.com`), no key.

One Parquet file per exchange-symbol-UTC hour: ``/download?file=<exchange>/<YYYY-MM-DD>/<HH>/<SYMBOL>_orderbook.parquet``,
the venue's level-update stream (snapshots and deltas, one row per price level; columns in ``ORDERBOOK_COLUMNS``).
Checked from this server on 2026-12-08 (card docs/ideas/IDEA-20261208-spot-book-history.md, «Дані»):

- Binance spot BTCUSDT / ETHUSDT from 2025-06-28, 8-30 MB an hour; the full book (a snapshot of ~99k levels).
- Many files hold only deltas (no snapshot, 2025-07 .. 2026-08 in the sample): the book has to be warmed up across hours.
- Older files are Parquet wrapped in zstd under the same name: the first 4 bytes tell (``ZSTD_MAGIC`` / ``PARQUET_MAGIC``).
- Some hours have an ``update_id`` gap.

The provider downloads one hour (into memory, then to a caller-given path, written atomically and always plain
Parquet). Reading Parquet needs pyarrow and zstandard (the ``dev`` or ``history`` extra); the MCP server never imports
this module. Used by research scripts, not by MCP tools. All network I/O goes through ``core.http.Http``; file contents are
untrusted third-party data. The service names no licence on the pages read: own research only, raw files are not kept.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

from ..core.envelope import Fetched
from ..core.errors import ProviderError
from ..core.http import Http

BASE_URL = "https://api.cryptohftdata.com"
# The service allows 60 files a minute per IP (card «Дані»); one request a second, no burst.
RATE_PER_SECOND = 1.0
BURST = 1
TIMEOUT_S = 120.0  # an hour is 8-30 MB; httpx applies the timeout per phase, not to the whole body
EXCHANGES = ("binance_spot", "okx_spot", "bybit_spot")
ZSTD_MAGIC = bytes.fromhex("28b52ffd")
PARQUET_MAGIC = b"PAR1"
# Cap on a decompressed file: the largest seen is ~30 MB (22.4 MB from a zstd file of 2025-07-15 08); 8x headroom,
# and a zstd bomb stops here (the buffer and its copy peak near twice this).
MAX_PARQUET_BYTES = 256 << 20
# Columns the fold reads (analytics/spot_book_history.py, its ``Row``), in that order. The file also has event_time
# (venue ms), transaction_time, symbol, prev_final_update_id and order_count (all empty for Binance spot on 2026-12-07).
# ``received_time`` is ns; ``event_type`` 'snapshot' | 'update'; a snapshot's rows carry ``last_update_id`` (Binance L),
# an update's ``first_update_id`` / ``final_update_id`` (Binance U / u); ``price`` and ``quantity`` are decimal strings.
ORDERBOOK_COLUMNS = (
    "received_time", "event_type", "first_update_id", "final_update_id", "last_update_id", "side", "price", "quantity",
)  # fmt: skip
_FLOAT_COLUMNS = ("price", "quantity")
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}(-[A-Z0-9]{2,10})?")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NAME = "cryptohftdata"


def _bad(detail: str) -> ProviderError:
    return ProviderError(_NAME, "backend_error", detail)


def file_param(exchange: str, symbol: str, day: str, hour: int) -> str:
    """The ``file`` query value of one hour (validated: ``config`` error on a bad exchange, symbol, day or hour)."""
    if exchange not in EXCHANGES:
        raise ProviderError(_NAME, "config", f"exchange must be one of {EXCHANGES}")
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ProviderError(_NAME, "config", f"bad symbol {symbol!r}")
    if not isinstance(day, str) or not _DAY.fullmatch(day):
        raise ProviderError(_NAME, "config", f"bad day {day!r}")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ProviderError(_NAME, "config", f"bad day {day!r}") from None
    if type(hour) is not int or not 0 <= hour <= 23:
        raise ProviderError(_NAME, "config", f"hour must be an int 0..23, got {hour!r}")
    return f"{exchange}/{day}/{hour:02d}/{symbol}_orderbook.parquet"


def blob_kind(head: bytes) -> str | None:
    """'zstd' | 'parquet' by the first 4 bytes of a downloaded file, None for anything else (an HTML or JSON error)."""
    if head[:4] == ZSTD_MAGIC:
        return "zstd"
    if head[:4] == PARQUET_MAGIC:
        return "parquet"
    return None


def _zstd_decompress(blob: bytes, limit: int) -> bytes:
    try:
        import zstandard
    except ImportError:
        raise ProviderError(_NAME, "config", "zstd file: install the 'history' extra (zstandard)") from None
    out = bytearray()
    try:
        # A streaming reader: these frames carry no content size, and it reads concatenated frames too.
        with zstandard.ZstdDecompressor().stream_reader(blob, read_across_frames=True) as r:
            while chunk := r.read(1 << 20):
                out += chunk
                if len(out) > limit:
                    raise _bad(f"zstd file decompresses past {limit} bytes")
    except zstandard.ZstdError as e:
        raise _bad(f"bad zstd file: {e}") from None
    return bytes(out)


def unwrap(blob: bytes, *, limit: int = MAX_PARQUET_BYTES) -> tuple[bytes, str]:
    """(plain Parquet bytes, original kind 'parquet' | 'zstd'). A zstd body is decompressed; a body that is neither,
    or does not decompress to Parquet (``PAR1`` at both ends), raises ``backend_error``."""
    kind = blob_kind(blob)
    if kind is None:
        raise _bad(f"not Parquet nor zstd (first bytes {blob[:4].hex() or 'empty'})")
    data = _zstd_decompress(blob, limit) if kind == "zstd" else blob
    if len(data) < 12 or data[:4] != PARQUET_MAGIC or data[-4:] != PARQUET_MAGIC:
        raise _bad(f"{kind} body is not a complete Parquet file")
    return data, kind


def _store(blob: bytes, dest: Path) -> dict[str, Any]:
    data, kind = unwrap(blob)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        part.write_bytes(data)
        os.replace(part, dest)
    except OSError as e:
        part.unlink(missing_ok=True)
        raise ProviderError(_NAME, "config", f"cannot write {dest.name}: {type(e).__name__}") from None
    return {"path": str(dest), "bytes": len(data), "downloaded_bytes": len(blob), "kind": kind}


def iter_orderbook_rows(path: str | Path, *, batch_rows: int = 65_536) -> Iterator[tuple[Any, ...]]:
    """One tuple per row of a plain Parquet hour, in file order, streamed by record batches: the values of
    ``ORDERBOOK_COLUMNS`` in that order, with ``price`` and ``quantity`` parsed to float (the fold's ``Row``). Needs
    pyarrow (the ``history`` extra). A price or size that is not a number, or a file pyarrow cannot read, raises
    ``backend_error``; a file without one of the columns raises ``config`` (the schema changed)."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        raise ProviderError(_NAME, "config", "reading Parquet needs the 'history' extra (pyarrow)") from None
    try:
        pf = pq.ParquetFile(str(path))
        names = set(pf.schema_arrow.names)
        lost = [c for c in ORDERBOOK_COLUMNS if c not in names]
        if lost:
            # A vendor schema change, not one broken file: 'config' stops the run instead of marking hours bad
            raise ProviderError(_NAME, "config", f"Parquet file without columns {lost} (schema changed?)")
        for b in pf.iter_batches(batch_size=batch_rows, columns=list(ORDERBOOK_COLUMNS)):
            # Arrow parses the decimal strings (correctly rounded, as float() does) much faster than Python
            cols = [(b.column(c).cast(pa.float64()) if c in _FLOAT_COLUMNS else b.column(c)).to_pylist() for c in ORDERBOOK_COLUMNS]
            yield from zip(*cols, strict=True)
    except (ProviderError, MemoryError):  # MemoryError (incl. pa.ArrowMemoryError) is ours, not a broken file
        raise
    except Exception as e:  # pyarrow raises its own ArrowInvalid / OSError family on a broken untrusted file
        raise _bad(f"bad Parquet file: {type(e).__name__}") from None


class CryptoHFTData:
    name = _NAME

    def __init__(self, http: Http) -> None:
        self.http = http

    async def orderbook_hour(self, exchange: str, symbol: str, day: str, hour: int, dest: str | Path) -> Fetched:
        """Download one UTC hour of ``symbol``'s level-update stream on ``exchange`` (e.g. 'binance_spot', 'BTCUSDT')
        to ``dest`` as plain Parquet (a zstd-wrapped file is decompressed first). Data: ``path``, ``bytes`` (written),
        ``downloaded_bytes``, ``kind`` ('parquet' | 'zstd': what the service sent). 404 -> ``data_unavailable``;
        a body that is not Parquet -> ``backend_error``; bad arguments -> ``config`` before any request."""
        param = file_param(exchange, symbol, day, hour)
        f = await self.http.get_bytes("/download", params={"file": param}, tool="orderbook_hour")
        data = await asyncio.to_thread(_store, f.data, Path(dest))
        meta = {"exchange": exchange, "symbol": symbol, "day": day, "hour": hour}
        return Fetched({**data, **meta}, f.evidence.model_copy(update={"args": meta}))

    async def aclose(self) -> None:
        await self.http.aclose()
