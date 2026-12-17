#!/usr/bin/env python3
"""A consistent copy of a live SQLite database, for scripts/backup.sh.

    python3 scripts/sqlite_snapshot.py SRC DEST

Why not ``sqlite3 SRC ".backup DEST"``: the CLI copies 100 pages per step, and the online-backup API restarts
from page 1 whenever another process writes to the source between steps. With the collector writing every few
seconds into a ~3 GB database the copy kept restarting: hourly runs took 40-50 min or hit the 2 h timeout, and
the daily run, started while an hourly one was still writing the same DEST, failed with "database is locked"
(15-17.12). Here the whole copy is one step inside one read transaction: in WAL mode it does not block the
writers and never restarts. A busy timeout covers short locks; the copy goes to a unique part file and replaces
DEST only when complete, so a failed run never leaves a half-written DEST.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

BUSY_TIMEOUT_S = 120.0


def snapshot(src: Path, dest: Path, timeout: float = BUSY_TIMEOUT_S) -> None:
    """Copy ``src`` to ``dest`` in one backup step; ``dest`` changes only on success."""
    if not src.is_file():
        raise FileNotFoundError(src)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, part = tempfile.mkstemp(prefix=dest.name + ".", suffix=".part", dir=dest.parent)
    os.close(fd)
    try:
        source = sqlite3.connect(src, timeout=timeout)
        try:
            target = sqlite3.connect(part, timeout=timeout)
            try:
                source.backup(target, pages=-1)  # -1: everything in one step, no restarts
            finally:
                target.close()
        finally:
            source.close()
        os.replace(part, dest)
    except BaseException:
        Path(part).unlink(missing_ok=True)
        raise


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: sqlite_snapshot.py SRC DEST", file=sys.stderr)
        return 2
    try:
        snapshot(Path(argv[0]), Path(argv[1]))
    except (OSError, sqlite3.Error) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
