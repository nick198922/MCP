"""Small stdlib helpers shared by scripts/*.py (the dashboard runs on the system python3: stdlib only, no tradedesk).

Read-only SQLite: a script that reads the live store opens it with ``mode=ro`` (no migration, no write) and the path
URL-quoted, so a ``?``, ``#`` or ``%`` in the path cannot cut the file name short or drop the read-only flag.
A verification script that works on a copy of the store makes it with ``backup_db`` (sqlite3 online backup).
Long verification runs log their peak memory with ``rss_mb``; their per-file JSON caches go through ``read_json`` /
``write_json`` (``needs_fetch`` tells which entries to fetch again; a writer with its own format renames through
``replace_text`` / ``unique_tmp``), and day numbers / epoch milliseconds print as dates with ``ymd_day`` / ``ymd_ms``.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import resource
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def connect_ro(path: str | Path, timeout: float = 5) -> sqlite3.Connection:
    """A read-only connection (``file:<quoted path>?mode=ro``); raises ``sqlite3.Error`` as ``sqlite3.connect`` does."""
    return sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True, timeout=timeout)


def open_ro(path: Path) -> tuple[sqlite3.Connection | None, str | None]:
    """(read-only connection, None), or (None, reason) with reason 'missing' (no file) or 'unreadable: <exception
    name>' (e.g. a PermissionError from exists() on a closed directory). Never raises; the caller closes it."""
    try:
        if not path.exists():
            return None, "missing"
        return connect_ro(path), None
    except (sqlite3.Error, OSError) as e:
        return None, f"unreadable: {type(e).__name__}"


def backup_db(src: str | Path, dst: Path) -> None:
    """Copy the store at ``src`` into ``dst`` with ``sqlite3`` online backup (consistent while the collector writes):
    ``src`` opened read-only through ``connect_ro``, ``dst``'s directory created if needed, an existing ``dst``
    overwritten. Raises ``sqlite3.Error`` (e.g. ``src`` missing, then nothing is created) and closes both connections
    either way."""
    a = connect_ro(src)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        b = sqlite3.connect(dst)
        try:
            a.backup(b)
        finally:
            b.close()
    finally:
        a.close()


def has_table(con: sqlite3.Connection, name: str) -> bool:
    """True when table ``name`` exists in the store; raises ``sqlite3.Error`` as any query does."""
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def rss_mb() -> float:
    """Peak resident memory of this process so far, in MB (``ru_maxrss`` is in KiB on Linux)."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def read_json(p: Path) -> Any:
    """The JSON value stored in file ``p``; raises ``OSError`` / ``ValueError`` as ``read_text`` / ``json.loads`` do."""
    return json.loads(p.read_text())


_TMP_SEQ = itertools.count()  # next() on it is atomic under the GIL: threads of one process get distinct numbers
_TMP_IDS = re.compile(r"[0-9]+\.[0-9]+")  # the '<PID>.<counter>' part of a unique_tmp name
TMP_MAX_AGE_S = 86400.0  # a temp file untouched this long is an orphan of a killed writer (kill -9, OOM)


def sweep_stale_tmp(p: Path, suffix: str = ".tmp", now: float | None = None) -> None:
    """Remove orphaned temp files of ``p``: regular files (not directories, not symlinks) in ``p``'s directory named
    exactly ``<p.stem>.<digits>.<digits><suffix>`` whose mtime is more than ``TMP_MAX_AGE_S`` before ``now`` (default
    the current time). ``p`` itself and every other name stay. One directory listing; never raises (a missing
    directory or another process removing the same file is an ``OSError`` and is ignored)."""
    now = time.time() if now is None else now
    head = f"{p.stem}."
    try:
        with os.scandir(p.parent) as it:
            for e in it:
                name = e.name
                if name == p.name or not name.startswith(head) or not name.endswith(suffix):
                    continue
                if not _TMP_IDS.fullmatch(name[len(head) : len(name) - len(suffix)]):
                    continue
                try:
                    if e.is_file(follow_symlinks=False) and e.stat(follow_symlinks=False).st_mtime < now - TMP_MAX_AGE_S:
                        os.unlink(e.path)
                except OSError:
                    pass  # gone already (another writer swept it) or not ours to remove
    except OSError:
        pass


def unique_tmp(p: Path, suffix: str = ".tmp") -> Path:
    """A temp file name beside ``p``: ``<stem>.<PID>.<counter><suffix>`` (never matches a ``*.json`` glob). It is
    unique per process and per call, so two processes (or threads) writing the same ``p`` never share a temp file.
    First removes this name pattern's orphans older than a day (``sweep_stale_tmp``): a writer killed by ``kill -9``
    or OOM leaves its temp file behind, and a unique name is never overwritten by the next run."""
    sweep_stale_tmp(p, suffix)
    return p.with_name(f"{p.stem}.{os.getpid()}.{next(_TMP_SEQ)}{suffix}")


def replace_text(p: Path, text: str, encoding: str | None = None, suffix: str = ".tmp") -> None:
    """Write ``text`` to ``p`` atomically: into ``unique_tmp(p, suffix)`` (``Path.write_text`` with ``encoding``, so
    the bytes are those of ``p.write_text(text, encoding)``), then renamed over ``p``; the last rename wins and neither
    writer fails. ``p``'s directory is not created. On any error the temp file is removed and the exception goes on."""
    tmp = unique_tmp(p, suffix)
    try:
        tmp.write_text(text, encoding=encoding)
        tmp.replace(p)
    except BaseException:
        tmp.unlink(missing_ok=True)  # unique names would otherwise pile up
        raise


def write_json(p: Path, obj: Any) -> None:
    """Write ``obj`` to ``p`` as compact JSON (``,`` / ``:`` separators) atomically through ``replace_text`` (temp file
    ``<stem>.<PID>.<counter>.tmp``, removed on error); ``p``'s directory is created if needed."""
    p.parent.mkdir(parents=True, exist_ok=True)
    replace_text(p, json.dumps(obj, separators=(",", ":")))


_ERROR_HEAD = b'{"error":'


def needs_fetch(p: Path) -> bool:
    """True when the per-file JSON cache entry ``p`` has to be fetched (again): missing or unreadable, an error record
    of any size, or damaged; False for a whole answer. Reads only the first and the last bytes (the caches hold
    thousands of files): every writer stores an error record as a dict with "error" as its FIRST key (``json.dumps``
    keeps insertion order), so it starts with ``{"error":`` whatever the length of the message; a whole JSON object
    starts with ``{`` and ends with ``}``, so an empty or cut-short file is fetched again. Not detected here: damage in
    the middle of a file, or a cut that falls exactly after an inner ``}`` (files are written atomically through a
    renamed temp file, so both need a broken disk); the stage that parses such a file then fails loudly."""
    try:
        with p.open("rb") as f:
            head = f.read(len(_ERROR_HEAD))
            if head == _ERROR_HEAD or not head.startswith(b"{"):
                return True
            size = f.seek(0, 2)
            f.seek(max(0, size - 16))
            return not f.read().rstrip().endswith(b"}")
    except OSError:
        return True


def ymd_day(day: int) -> str:
    """``YYYY-MM-DD`` (UTC) of day number ``day`` counted from the Unix epoch (day 0 = 1970-01-01)."""
    return datetime.fromtimestamp(day * 86400, timezone.utc).strftime("%Y-%m-%d")  # noqa: UP017 - runs on the system python3


def ymd_ms(ms: float) -> str:
    """``YYYY-MM-DD`` (UTC) of the epoch time ``ms`` in milliseconds (a fractional day is cut, not rounded)."""
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")  # noqa: UP017 - runs on the system python3
