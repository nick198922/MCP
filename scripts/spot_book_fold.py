"""Fold CryptoHFTData Binance spot order-book history into minute depth and wall events (IDEA-20261208-spot-book-history).

    uv run --extra history python scripts/spot_book_fold.py --symbol BTCUSDT --start 2026-12-07T00 --end 2026-12-08T00 \
        [--out ~/.cache/tradedesk-agents/spot_book] [--warm-hours 2] [--min-warm-min 60] [--keep-raw] [--refold]

For each UTC hour in [start, end): download the hour (``rt.cryptohftdata.orderbook_hour``, 1 request/s, no key) into
``<out>/raw/``, fold it (``analytics.spot_book_history.SpotBookFold``), write ``<out>/<SYMBOL>/<YYYY-MM-DD>/<HH>.json``
(``fold_version`` and ``params``: what produced it; ``rows``: minute depth, ``walls``: wall events closed in that hour,
``stats``: counters of that hour, ``file``: what was downloaded) and delete the raw file (``--keep-raw`` keeps it, for
the item 2 checks).

Resume-friendly: an hour whose output exists with the same ``fold_version`` and ``params`` is skipped, except hours
written as ``missing`` or ``bad``, which are tried again: such an hour is fetched first, and the warm-up runs only
if the service now has its file (a hole in the archive costs one request per resume, not ``--warm-hours`` downloads). ``--end`` later than now minus 2 h is refused (exit 2); 3 bad
hours in a row stop the run (exit 1); a file without the expected columns stops it too (exit 1). If any hour in
the range was written by another fold version or other parameters, the run stops before any download (exit 2), so one
output directory never mixes the two; ``--refold`` folds those hours again and overwrites them. The book is carried
from hour to hour within a run; when the run starts, or resumes after skipped hours, the ``--warm-hours`` hours before
the first hour it folds are folded first without output, so the book is warm (a file with a snapshot makes that moot).
Walls still open when a run ends are not written; a resumed run finds them again with a later ``open_ms``.

Windows only (savage card item 3): ``--nyse-window-h 3`` keeps only the hours of [start, end) that overlap 09:30 New York
+- 3 h on NYSE days, ``--moments FILE`` (ISO UTC times) adds the hours within ``--moment-window-h`` of each time; each
run of kept hours gets its own ``--warm-hours`` warm-up, and the window options do not enter ``params``, so these hours
are the same as in a full-range run and a later full run skips them.

Parallel runs: several processes may fold disjoint ``[start, end)`` ranges (or different symbols) into the same
``--out``; downloads by all of them are spaced one a second through the lock file ``<out>/.pace`` (the vendor's limit
is per IP). Each range starts with its own ``--warm-hours`` warm-up, so the hours join without a hole, but walls open
at a range's ``--end`` are not written: keep the range boundaries with the run's notes (card item 3).

A raw file already in ``raw/`` (a run killed after its download) is folded without downloading it again. An hour the
service does not have (404) is written with ``missing`` and no rows. A file that downloads whole but cannot be read
(a broken row group) is deleted and its hour written with ``bad`` and no rows; the next hour then starts a new warm-up
(its first update does not follow the last one folded). Any other failure stops the run (exit 1) before that hour, to
be retried later. The download's redirect to storage is followed by ``core.http``: at most ``MAX_REDIRECTS`` hops,
https to a public host only, never to a short IPv4 form such as ``127.1``.

Needs pyarrow and zstandard (the ``dev`` or ``history`` extra). Raw files are untrusted third-party data and are never
committed.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)

from tradedesk.analytics.book_walls import FULL_BOOK_KEEP
from tradedesk.analytics.savage_detector import HOLIDAYS
from tradedesk.analytics.spot_book_history import FOLD_VERSION, WARM_MS, SpotBookFold
from tradedesk.analytics.tradfi_offhours import ET
from tradedesk.core.errors import ProviderError
from tradedesk.providers.cryptohftdata import RATE_PER_SECOND, iter_orderbook_rows
from tradedesk.runtime import Runtime

EXCHANGE = "binance_spot"
PACE_FILE = ".pace"  # in --out: time of the last download by any process using this --out (see pace)
PUBLISH_LAG_H = 2  # --end must be at least this many hours before now (the vendor publishes hours with a delay)
MAX_BAD_RUN = 3  # stop after this many unreadable hours in a row
DEFAULT_OUT = Path.home() / ".cache" / "tradedesk-agents" / "spot_book"


def parse_hour(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H").replace(tzinfo=UTC)


def out_path(out: Path, symbol: str, h: datetime) -> Path:
    return out / symbol / h.strftime("%Y-%m-%d") / f"{h:%H}.json"


def window_hours(hours: list[datetime], nyse_h: float, moments: list[datetime], moment_h: float, bridge: int = 0) -> list[datetime]:
    """The hours of ``hours`` that overlap a window: 09:30 New York (DST via zoneinfo) +- ``nyse_h`` on Mon-Fri days not
    in ``savage_detector.HOLIDAYS`` (``nyse_h`` 0: no NYSE windows; that list has no 2025 closures before 25.12, so a
    2025 holiday is folded too, which costs time only), or ``m`` +- ``moment_h`` for each moment ``m``; plus the hours
    of any gap of at most ``bridge`` hours between two kept hours."""
    spans = [(m - timedelta(hours=moment_h), m + timedelta(hours=moment_h)) for m in moments]
    if nyse_h > 0 and hours:
        d, last = hours[0].date() - timedelta(days=1), hours[-1].date() + timedelta(days=1)
        while d <= last:
            if d.weekday() < 5 and d not in HOLIDAYS:
                o = datetime.combine(d, dtime(9, 30), tzinfo=ET).astimezone(UTC)
                spans.append((o - timedelta(hours=nyse_h), o + timedelta(hours=nyse_h)))
            d += timedelta(days=1)
    kept = [h for h in hours if any(h < b and h + timedelta(hours=1) > a for a, b in spans)]
    # A gap of at most `bridge` hours between kept hours is folded too: cheaper than a new warm-up of --warm-hours.
    out: list[datetime] = []
    for h in kept:
        prev = out[-1] if out else None
        if prev is not None and timedelta(hours=1) < h - prev <= timedelta(hours=bridge + 1):
            out.extend([prev + timedelta(hours=k) for k in range(1, int((h - prev).total_seconds() // 3600))])
        out.append(h)
    return out


def read_moments(path: str | None) -> list[datetime]:
    """One ISO time per line (naive = UTC); blank lines and lines starting with '#' are skipped."""
    if not path:
        return []
    out = []
    for line in Path(path).expanduser().read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            t = datetime.fromisoformat(line.strip())
            out.append(t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC))
    return out


def write_json(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmn.replace_text(path, json.dumps(doc, separators=(",", ":")), suffix=".part")  # unique temp name, removed on error


def fold_params(args: argparse.Namespace) -> dict[str, Any]:
    """Everything besides the code (``FOLD_VERSION``) that changes an hour's output."""
    return {
        "exchange": EXCHANGE,
        "min_warm_ms": args.min_warm_min * 60_000,
        "keep": FULL_BOOK_KEEP,
        "warm_hours": args.warm_hours,
    }


def same_fold(path: Path, params: dict[str, Any]) -> bool:
    """True when the hour at ``path`` was written by this fold version with these parameters (an unreadable file: no)."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("fold_version") == FOLD_VERSION and doc.get("params") == params


def is_final(path: Path, params: dict[str, Any]) -> bool:
    """True when the hour is done for good: same fold, and neither ``missing`` (not published yet?) nor ``bad``."""
    if not same_fold(path, params):
        return False
    doc = json.loads(path.read_text())
    return "missing" not in doc and "bad" not in doc


def pace(lock: Path, gap_s: float = 1.0 / RATE_PER_SECOND) -> None:
    """Block until ``gap_s`` has passed since the last download by any fold process sharing ``lock`` (the vendor's
    60 files a minute is per IP; each process's own limiter only spaces its own requests). The lock file holds the
    time of the last request; it is held while waiting, so the processes take turns."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
        f.seek(0)
        try:
            last = float(f.read() or 0.0)
        except ValueError:
            last = 0.0
        delay = last + gap_s - time.time()
        if delay > 0:
            time.sleep(min(delay, gap_s))  # a clock step back never blocks longer than one gap
        f.seek(0)
        f.truncate()
        f.write(repr(time.time()))
        f.flush()


def missing_doc(symbol: str, h: datetime, detail: str) -> dict[str, Any]:
    return {"symbol": symbol, "hour": h.isoformat(), "missing": detail, "rows": [], "walls": [], "stats": {}}


async def fetch_hour(rt: Runtime, symbol: str, h: datetime, raw_dir: Path) -> dict[str, Any]:
    """Download one hour into ``raw_dir`` unless it is already there. Returns the file info, or ``{"missing": detail}``
    when the service does not have the hour (404); raises ProviderError on any other failure."""
    raw = raw_dir / f"{symbol}_{h:%Y-%m-%dT%H}.parquet"
    if raw.exists():
        return {"kind": "local", "bytes": raw.stat().st_size}
    await asyncio.to_thread(pace, raw_dir.parent / PACE_FILE)
    try:
        f = await rt.cryptohftdata.orderbook_hour(EXCHANGE, symbol, h.strftime("%Y-%m-%d"), h.hour, raw)
    except ProviderError as e:
        if e.reason != "data_unavailable":
            raise
        return {"missing": e.detail}
    return {"kind": f.data["kind"], "bytes": f.data["bytes"], "downloaded_bytes": f.data["downloaded_bytes"]}


async def fold_hour(
    rt: Runtime, fold: SpotBookFold, symbol: str, h: datetime, raw_dir: Path, keep_raw: bool, info: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Download (unless already there, or ``info`` says :func:`fetch_hour` already did) and fold one hour. Returns the
    output document (without version and params); raises ProviderError on a failure other than a missing hour or a
    file that cannot be read."""
    raw = raw_dir / f"{symbol}_{h:%Y-%m-%dT%H}.parquet"
    head: dict[str, Any] = {"symbol": symbol, "hour": h.isoformat()}
    if info is None:
        info = await fetch_hour(rt, symbol, h, raw_dir)
    if "missing" in info:
        return missing_doc(symbol, h, info["missing"])
    info = dict(info)
    before = dict(fold.stats)
    t0 = time.perf_counter()
    try:
        rows, walls = await asyncio.to_thread(fold.feed, iter_orderbook_rows(raw))
    except ProviderError as e:
        if e.reason != "backend_error":  # e.g. 'config': pyarrow is not installed; stop, keep the file
            raise
        # A broken file: folding it again (or downloading it again) gives the same error, so drop it and move on.
        raw.unlink(missing_ok=True)
        stats = {k: fold.stats[k] - before[k] for k in fold.stats}
        return {**head, "bad": e.detail, "file": info, "stats": stats, "rows": [], "walls": []}
    info["fold_s"] = round(time.perf_counter() - t0, 1)
    if not keep_raw:
        raw.unlink(missing_ok=True)
    stats = {k: fold.stats[k] - before[k] for k in fold.stats}
    return {**head, "file": info, "stats": stats, "rows": rows, "walls": walls}


async def run(args: argparse.Namespace, out: Path, rt: Runtime | None = None, now: datetime | None = None) -> int:
    start, end = parse_hour(args.start), parse_hour(args.end)
    now = now or datetime.now(UTC)
    latest_end = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=PUBLISH_LAG_H)
    if end > latest_end:
        print(
            f"stopped: --end {end:%Y-%m-%dT%H} is later than {latest_end:%Y-%m-%dT%H} "
            f"(now minus {PUBLISH_LAG_H} h): those hours may not be published yet and would be written as missing.",
            file=sys.stderr,
        )
        return 2
    raw_dir = out / "raw"
    hours = []
    h = start
    while h < end:
        hours.append(h)
        h += timedelta(hours=1)
    if args.nyse_window_h > 0 or args.moments:
        hours = window_hours(hours, args.nyse_window_h, read_moments(args.moments), args.moment_window_h, bridge=args.warm_hours)
    params = fold_params(args)
    other = [h for h in hours if out_path(out, args.symbol, h).exists() and not same_fold(out_path(out, args.symbol, h), params)]
    if other and not args.refold:
        print(
            f"stopped: {len(other)} hours in {out} were folded by another version or with other parameters "
            f"(first {other[0]:%Y-%m-%dT%H}; this run: fold_version {FOLD_VERSION}, params {params}). "
            "Use another --out, or --refold to fold them again.",
            file=sys.stderr,
        )
        return 2
    redo = set(other)
    # 'missing' and 'bad' hours are not final: retried on every resume (one request each), never counted in `other`
    redo |= {h for h in hours if out_path(out, args.symbol, h).exists() and not is_final(out_path(out, args.symbol, h), params)}
    bad_run = 0
    rt = rt if rt is not None else Runtime()
    fold: SpotBookFold | None = None
    prev: datetime | None = None  # the last hour this run's fold has seen
    try:
        for h in hours:
            dest = out_path(out, args.symbol, h)
            if dest.exists() and h not in redo:
                bad_run = 0  # only adjacent bad hours count: a final hour in between breaks the streak
                continue
            info: dict[str, Any] | None = None
            if fold is None or prev != h - timedelta(hours=1):
                if h in redo and args.warm_hours > 0:
                    # A retried hour (missing or bad before) is fetched first: if the service still has no file, the
                    # warm-up downloads (--warm-hours full hours) would be wasted on every resume (review Q2).
                    info = await fetch_hour(rt, args.symbol, h, raw_dir)
                if info is None or "missing" not in info:
                    fold = SpotBookFold(args.symbol, min_warm_ms=params["min_warm_ms"], keep=params["keep"])
                    for k in range(args.warm_hours, 0, -1):
                        w = h - timedelta(hours=k)
                        doc = await fold_hour(rt, fold, args.symbol, w, raw_dir, keep_raw=False)
                        print(f"warm {w:%Y-%m-%dT%H}: {doc.get('missing') or doc.get('bad') or doc['stats']}", flush=True)
            if info is not None and "missing" in info:
                doc = missing_doc(args.symbol, h, info["missing"])  # nothing folded: prev stays, the next hour warms up
            else:
                assert fold is not None
                doc = await fold_hour(rt, fold, args.symbol, h, raw_dir, args.keep_raw, info)
                prev = h
            write_json(dest, {"fold_version": FOLD_VERSION, "params": params, **doc})
            bad_run = bad_run + 1 if "bad" in doc else 0
            s = doc["stats"]
            note = f"missing: {doc['missing']} " if "missing" in doc else f"bad: {doc['bad']} " if "bad" in doc else ""
            print(
                f"{h:%Y-%m-%dT%H}: {note}rows {len(doc['rows'])} walls {len(doc['walls'])} "
                f"gaps {s.get('gaps', 0)} snapshots {s.get('snapshots', 0)} file {doc.get('file')}",
                flush=True,
            )
            if bad_run >= MAX_BAD_RUN:
                print(f"stopped: {bad_run} bad hours in a row (last {h:%Y-%m-%dT%H}); check the vendor's files.", file=sys.stderr)
                return 1
    except ProviderError as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    finally:
        await rt.aclose()
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--start", required=True, help="first UTC hour, YYYY-MM-DDTHH")
    ap.add_argument("--end", required=True, help="UTC hour after the last one, YYYY-MM-DDTHH")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="output directory (raw files go to its raw/)")
    ap.add_argument("--warm-hours", type=int, default=2, help="hours folded without output before a (re)start")
    ap.add_argument("--min-warm-min", type=int, default=WARM_MS // 60_000, help="minutes of warm-up before rows count")
    ap.add_argument("--keep-raw", action="store_true", help="keep the downloaded Parquet files")
    ap.add_argument("--refold", action="store_true", help="fold again hours written by another version or parameters")
    ap.add_argument("--nyse-window-h", type=float, default=0.0, help="fold only hours within this many hours of 09:30 New York")
    ap.add_argument("--moments", help="file of ISO UTC times, one per line: fold only hours near them (with --nyse-window-h: or)")
    ap.add_argument("--moment-window-h", type=float, default=1.0, help="hours either side of each --moments time")
    return ap.parse_args(argv)


def main() -> int:
    args = parse_args()
    return asyncio.run(run(args, Path(args.out).expanduser()))


if __name__ == "__main__":
    raise SystemExit(main())
