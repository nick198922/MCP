"""Reconcile the CryptoHFTData Binance spot book fold with our own collector (IDEA-20261208-spot-book-history, item 2).

    uv run python scripts/verify_spot_book_recon.py fetch  --symbol BTCUSDT --days 2026-11-26,2026-11-28 [--out DIR]
    uv run python scripts/verify_spot_book_recon.py fold   --symbol BTCUSDT --day 2026-11-26 [--out DIR]
    uv run python scripts/verify_spot_book_recon.py report --symbol BTCUSDT --days 2026-11-26,2026-11-28 [--out DIR] [--db PATH]

``fetch`` downloads the hours of the days one by one through the provider (``rt.cryptohftdata``, ``core.http.Http``,
1 request/s) into ``<out>/raw/`` (a 404 leaves a ``.404`` marker). ``fold`` folds one UTC day from those files with no
network (an hour neither fetched nor marked is downloaded the same way), so several days can be folded in parallel
processes while the requests stay one at a time; each raw file is deleted right after its hour is folded. Per hour it
writes ``<out>/<SYMBOL>/<day>/<HH>.json``:

* ``rows`` / ``walls``: the fold's minute depth and wall events (``analytics.spot_book_history.SpotBookFold``, the
  code and parameters item 3 will run; the book is carried through the day, a fresh one at 00:00);
* ``warm``: one sample per minute while the fold's book comes from a snapshot: the true book's mid, its depth in USD at
  +-0.25 / 0.5 / 1 / 2 % and the same depth of a second book warmed from empty at 00:00 on updates only (snapshots
  ignored), with that book's warm-up age (card item 2b);
* ``gaps``: breaks in the update-id chain (``U`` != previous ``u`` + 1), ``snapshots_ms``, and ``clock``: the
  recorder's receive time minus the venue's event time, ms, over the hour's updates (review point 4a).

``report`` joins those hours with the collector's ``book_depth_minute`` / ``book_wall_event`` (venue 'binance' = spot,
READ-ONLY connection, no network) and writes ``<out>/report_<SYMBOL>.json``:

* (a) depth: fold / collector - 1 per minute and side for the coin depth at +-0.5 % (and 1 %, 2 %), only where the
  collector's own book reaches that band (``*_view``); walls: the same side and price with lifetimes overlapping
  within ``MATCH_TOL_MS``, fold walls only where the collector could see them (``dist_open`` within 80 % of its view);
* (b) warm-up: 1 - warm / true per warm-up hour, median and p95, and the first hour from which they stay < 2 %;
* (c) missing hours and update-id gaps.

Kill criterion (card, fixed before the run): the +-0.5 % depth differs from the collector by more than 5 % (median of
|fold / collector - 1| over the minutes both see), or more than 10 % of the hours are missing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sqlite3
import sys
import time
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)

from tradedesk.analytics.book_walls import MINUTE_MS, VIEW_MARGIN, DiffSequencer
from tradedesk.analytics.spot_book_history import FOLD_VERSION, USD_BANDS, USD_KEYS, Event, SpotBookFold, in_time_order, iter_events
from tradedesk.core.errors import ProviderError

EXCHANGE = "binance_spot"
COLLECTOR_VENUE = "binance"  # book_walls collector job 'binance_spot' stores spot as ccxt 'binance'
DEFAULT_OUT = Path.home() / ".cache" / "tradedesk-agents" / "spot_recon"
DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
RECON_VERSION = 1
MATCH_TOL_MS = 5_000  # two walls are the same when their lifetimes overlap within this (receive vs venue clock, ~0.1 s)
WARM_TOL = 0.02  # item 2b: warm-up error below 2 %
KILL_DEPTH = 0.05  # kill: +-0.5 % depth differs from the collector by more than 5 % (median |rel|)
KILL_MISSING = 0.10  # kill: more than 10 % of the hours missing
COIN_BANDS = (("05", 0.005), ("1", 0.01), ("2", 0.02))  # the collector's coin depth bands and the view each needs


# ---------- pure parts ----------


class WarmBook:
    """A book built from updates only (snapshots ignored), from empty: every level it holds is exact, levels not
    touched since the start are missing. A break in the update-id chain restarts it empty (``gaps``)."""

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.seq = DiffSequencer(spot=True)
        self.since_ms: int | None = None
        self.gaps: list[dict[str, int]] = []

    @property
    def ready(self) -> bool:
        return bool(self.bids) and bool(self.asks)

    def _start(self, ts_ms: int, first_id: int) -> None:
        self.bids, self.asks, self.since_ms = {}, {}, ts_ms
        self.seq.snapshot(first_id - 1)

    def on(self, ev: Event) -> None:
        if ev.kind != "update" or ev.first_id is None or ev.final_id is None:
            return
        ts = ev.ts_ns // 1_000_000
        if not self.seq.synced:
            self._start(ts, ev.first_id)
        verdict = self.seq.check(ev.first_id, ev.final_id, None)
        if verdict == "gap":
            assert self.seq.last is not None
            self.gaps.append({"ms": ts, "after_u": self.seq.last, "next_U": ev.first_id, "ids": max(0, ev.first_id - self.seq.last - 1)})
            self._start(ts, ev.first_id)
            verdict = self.seq.check(ev.first_id, ev.final_id, None)
        if verdict != "apply":
            return
        for side, levels in ((self.bids, ev.bids), (self.asks, ev.asks)):
            for p, q in levels:
                if q > 0:
                    side[p] = q
                else:
                    side.pop(p, None)


def mid_of(bids: dict[float, float], asks: dict[float, float]) -> float | None:
    if not bids or not asks:
        return None
    b, a = max(bids), min(asks)
    return (b + a) / 2 if b < a else None


def usd_bands(bids: dict[float, float], asks: dict[float, float], mid: float) -> list[float]:
    """USD (price x size) within each of ``USD_BANDS`` of ``mid``: [bid bands..., ask bands...] of a full book."""
    far = max(USD_BANDS)
    nb = [(p, p * q) for p, q in bids.items() if p >= mid * (1 - far)]
    na = [(p, p * q) for p, q in asks.items() if p <= mid * (1 + far)]
    return [sum(v for p, v in nb if p >= mid * (1 - b)) for b in USD_BANDS] + [
        sum(v for p, v in na if p <= mid * (1 + b)) for b in USD_BANDS
    ]


WARM_FIELDS = (
    "ts",
    "warm_s",
    "mid",
    *(f"true_{s}_{k}" for s in ("bid", "ask") for k in USD_KEYS),
    *(f"warm_{s}_{k}" for s in ("bid", "ask") for k in USD_KEYS),
)


class DayReplay:
    """One day of events: the fold (``SpotBookFold``) plus the updates-only ``WarmBook`` on the same stream."""

    def __init__(self, symbol: str) -> None:
        self.fold = SpotBookFold(symbol)
        self.warm = WarmBook()
        self.minute: int | None = None

    def feed(self, rows: Iterable[tuple[Any, ...]]) -> dict[str, Any]:
        """The hour's fold rows, walls, warm samples (``WARM_FIELDS``), gaps and snapshot times."""
        fold, warm = self.fold, self.warm
        out_rows: list[dict[str, Any]] = []
        walls: list[dict[str, Any]] = []
        samples: list[list[float | int | None]] = []
        snaps: list[int] = []
        gaps0 = len(warm.gaps)
        for ev in iter_events(in_time_order(rows, fold.stats), fold.stats):
            fold._event(ev, out_rows, walls)  # SpotBookFold.feed, one event at a time (the samples need the book in step)
            warm.on(ev)
            ts = ev.ts_ns // 1_000_000
            if ev.kind == "snapshot":
                snaps.append(ts)
            m = ts // MINUTE_MS
            if m == self.minute:
                continue
            self.minute = m
            if fold.source != "snapshot" or not warm.ready or warm.since_ms is None:
                continue  # no true book (warming after a gap) or no warm book yet
            mid = mid_of(fold.bids, fold.asks)
            if mid is None:
                continue
            true = usd_bands(fold.bids, fold.asks, mid)
            wb = usd_bands(warm.bids, warm.asks, mid)
            samples.append([m * 60, (ts - warm.since_ms) // 1000, mid, *true, *wb])
        fold.stats["minute_rows"] += len(out_rows)
        fold.stats["walls"] += len(walls)
        return {"rows": out_rows, "walls": walls, "warm": samples, "gaps": warm.gaps[gaps0:], "snapshots_ms": snaps}


def pctl(xs: list[float], q: float) -> float | None:
    """Linear-interpolated quantile (q in [0, 1]); None for no values."""
    if not xs:
        return None
    s = sorted(xs)
    i = q * (len(s) - 1)
    lo = math.floor(i)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (i - lo)


def _count(xs: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return dict(sorted(out.items()))


def summary(xs: list[float], *, rel: bool = True) -> dict[str, Any]:
    """n, median, median and p95 of |x|; for relative differences (``rel``) also the share with |x| > 5 %."""
    a = [abs(x) for x in xs]
    out = {"n": len(xs), "median": pctl(xs, 0.5), "median_abs": pctl(a, 0.5), "p95_abs": pctl(a, 0.95)}
    if rel:
        out["share_abs_gt_5pct"] = (sum(1 for x in a if x > 0.05) / len(a)) if a else None
    return out


def compare_depth(fold_rows: list[dict[str, Any]], coll_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """fold / collector - 1 of the coin depth per minute and side, where the collector's view covers the band; also
    the mid difference (bp). Fold rows from a warm book (``source`` 'warm') are left out."""
    coll = {int(r["ts"]): r for r in coll_rows}
    rel: dict[str, list[float]] = {k: [] for k, _ in COIN_BANDS}
    mid_bp: list[float] = []
    joined = 0
    for f in fold_rows:
        c = coll.get(int(f["ts"]))
        if c is None or f.get("source") != "snapshot":
            continue
        joined += 1
        mid_bp.append((f["mid"] / c["mid"] - 1) * 1e4)
        for key, band in COIN_BANDS:
            for side in ("bid", "ask"):
                view, cv, fv = c.get(f"{side}_view"), c.get(f"{side}_{key}"), f.get(f"{side}_{key}")
                if view is None or view < band or not cv or fv is None:
                    continue
                rel[key].append(fv / cv - 1)
    return {"joined_minutes": joined, "mid_bp": summary(mid_bp, rel=False), **{f"coin_{k}": summary(v) for k, v in rel.items()}}


def _reach(row: dict[str, Any] | None, side: str) -> float | None:
    if row is None or row.get(f"{side}_view") is None:
        return None
    return min(0.02, VIEW_MARGIN * float(row[f"{side}_view"]))


def match_walls(
    fold_walls: list[dict[str, Any]], coll_walls: list[dict[str, Any]], coll_rows: list[dict[str, Any]], fold_minutes: set[int]
) -> dict[str, Any]:
    """Walls of both on the same side and price whose lifetimes overlap within ``MATCH_TOL_MS`` (each wall in at most
    one pair). Collector walls count only when opened in a minute the fold has a row for, and are matched against every
    fold wall; the fold's share is over the fold walls the collector could see (its view at the opening minute reaches
    ``dist_open``). The unmatched ones are listed with the nearest same-level wall of the other source (s, any time)."""
    by_min = {int(r["ts"]): r for r in coll_rows}
    cw = sorted((w for w in coll_walls if int(w["open_ms"]) // MINUTE_MS * 60 in fold_minutes), key=lambda w: w["open_ms"])
    in_view = set()
    for i, w in enumerate(fold_walls):
        reach = _reach(by_min.get(int(w["open_ms"]) // MINUTE_MS * 60), w["side"])
        if reach is not None and w["dist_open"] <= reach:
            in_view.add(i)
    used: set[int] = set()
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    lost: list[dict[str, Any]] = []
    for c in cw:
        best = None
        for i, f in enumerate(fold_walls):
            if i in used or f["side"] != c["side"] or abs(f["price"] - c["price"]) > 1e-9:
                continue
            if f["open_ms"] <= c["close_ms"] + MATCH_TOL_MS and c["open_ms"] <= f["close_ms"] + MATCH_TOL_MS:
                if best is None or abs(f["open_ms"] - c["open_ms"]) < abs(fold_walls[best]["open_ms"] - c["open_ms"]):
                    best = i
        if best is not None:
            used.add(best)
            pairs.append((c, fold_walls[best]))
        else:
            lost.append(c)
    cross = _count(f"{c['reason']}->{f['reason']}" for c, f in pairs)
    extra = [f for i, f in enumerate(fold_walls) if i in in_view and i not in used]
    return {
        "collector": len(cw),
        "collector_matched": len(pairs),
        "fold_in_view": len(in_view),
        "fold_matched": len(in_view & used),
        "fold_all": len(fold_walls),
        "open_diff_ms": summary([float(f["open_ms"] - c["open_ms"]) for c, f in pairs], rel=False),
        "reasons_collector_to_fold": cross,
        "unmatched_collector_reasons": _count(c["reason"] for c in lost),
        "unmatched_fold_reasons": _count(f["reason"] for f in extra),
        "unmatched_collector": [_brief(c, fold_walls) for c in lost],
        "unmatched_fold": [_brief(f, cw) for f in extra],
    }


def _brief(w: dict[str, Any], others: list[dict[str, Any]]) -> dict[str, Any]:
    """An unmatched wall; ``overlaps_paired``: a same-level wall of the other source overlaps it but was paired with
    another wall (one wall seen as two by one source)."""
    same = [o for o in others if o["side"] == w["side"] and abs(o["price"] - w["price"]) <= 1e-9]
    near = [abs(o["open_ms"] - w["open_ms"]) / 1000 for o in same]
    return {
        "overlaps_paired": any(o["open_ms"] <= w["close_ms"] + MATCH_TOL_MS and w["open_ms"] <= o["close_ms"] + MATCH_TOL_MS for o in same),
        "open_ms": w["open_ms"],
        "life_s": (w["close_ms"] - w["open_ms"]) / 1000,
        "reason": w["reason"],
        "side": w["side"],
        "size_max": w.get("size_max"),
        "dist_open": w["dist_open"],
        "nearest_same_level_s": min(near, default=None),
    }


def warm_curve(samples: list[list[Any]], keys: Iterable[str] = USD_KEYS) -> dict[str, dict[int, dict[str, Any]]]:
    """1 - warm / true per band and warm-up hour (both sides pooled): {band: {hour: {n, median, p95}}}."""
    idx = {f: i for i, f in enumerate(WARM_FIELDS)}
    out: dict[str, dict[int, dict[str, Any]]] = {}
    for k in keys:
        per: dict[int, list[float]] = {}
        for s in samples:
            h = int(s[idx["warm_s"]]) // 3600
            for side in ("bid", "ask"):
                t, w = s[idx[f"true_{side}_{k}"]], s[idx[f"warm_{side}_{k}"]]
                if t and t > 0:
                    per.setdefault(h, []).append(1 - w / t)
        out[k] = {h: {"n": len(v), "median": pctl(v, 0.5), "p95": pctl(v, 0.95)} for h, v in sorted(per.items())}
    return out


def hours_to(curve: dict[int, dict[str, Any]], stat: str, tol: float = WARM_TOL) -> int | None:
    """The first warm-up hour from which ``stat`` stays below ``tol`` in every later hour; None if never."""
    hours = sorted(curve)
    for i, h in enumerate(hours):
        if all((curve[g][stat] is not None and curve[g][stat] < tol) for g in hours[i:]):
            return h
    return None


# ---------- I/O ----------


def day_hours(day: str) -> list[datetime]:
    d0 = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
    return [d0 + timedelta(hours=i) for i in range(24)]


def raw_path(out: Path, symbol: str, h: datetime) -> Path:
    return out / "raw" / f"{symbol}_{h:%Y-%m-%dT%H}.parquet"


def hour_path(out: Path, symbol: str, h: datetime) -> Path:
    return out / symbol / h.strftime("%Y-%m-%d") / f"{h:%H}.json"


def write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmn.replace_text(path, json.dumps(doc, separators=(",", ":")), suffix=".part")  # unique temp name, removed on error


def clock_offsets(path: Path) -> dict[str, Any]:
    """received_time (ms) - event_time (venue ms) over the hour's update events (one value per event)."""
    import pyarrow.parquet as pq  # noqa: PLC0415  (dev / history extra)

    t = pq.read_table(str(path), columns=["event_type", "final_update_id", "event_time", "received_time"])
    kinds, finals, evt, rcv = (t.column(c).to_pylist() for c in ("event_type", "final_update_id", "event_time", "received_time"))
    d: list[float] = []
    last = None
    for k, u, e, r in zip(kinds, finals, evt, rcv, strict=True):
        if k != "update" or u == last or e is None or r is None:
            continue
        last = u
        d.append(r / 1e6 - e)
    return {"n": len(d), "p01": pctl(d, 0.01), "p05": pctl(d, 0.05), "p50": pctl(d, 0.5), "p95": pctl(d, 0.95), "p99": pctl(d, 0.99)}


async def download(rt: Any, symbol: str, h: datetime, raw: Path) -> str | None:
    """Download one hour to ``raw``; the 404 detail when the service does not have it."""
    try:
        await rt.cryptohftdata.orderbook_hour(EXCHANGE, symbol, h.strftime("%Y-%m-%d"), h.hour, raw)
    except ProviderError as e:
        if e.reason != "data_unavailable":
            raise
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.with_suffix(".404").write_text(e.detail or "404")
        return e.detail or "404"
    return None


async def cmd_fetch(args: argparse.Namespace, out: Path, rt: Any = None) -> int:
    from tradedesk.runtime import Runtime  # noqa: PLC0415

    rt = rt if rt is not None else Runtime()
    try:
        for day in args.days.split(","):
            for h in day_hours(day)[: args.hours]:
                raw = raw_path(out, args.symbol, h)
                if raw.exists() or raw.with_suffix(".404").exists() or hour_path(out, args.symbol, h).exists():
                    continue
                t0 = time.perf_counter()
                miss = await download(rt, args.symbol, h, raw)
                print(
                    f"fetch {h:%Y-%m-%dT%H}: {'missing ' + miss if miss else f'{raw.stat().st_size} B'} {time.perf_counter() - t0:.1f} s",
                    flush=True,
                )
    except ProviderError as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    finally:
        await rt.aclose()
    return 0


async def cmd_fold(args: argparse.Namespace, out: Path, rt: Any = None) -> int:
    from tradedesk.providers.cryptohftdata import iter_orderbook_rows  # noqa: PLC0415
    from tradedesk.runtime import Runtime  # noqa: PLC0415

    rt = rt if rt is not None else Runtime()
    day = DayReplay(args.symbol)
    try:
        for h in day_hours(args.day)[: args.hours]:
            raw = raw_path(out, args.symbol, h)
            head = {"recon_version": RECON_VERSION, "fold_version": FOLD_VERSION, "symbol": args.symbol, "hour": h.isoformat()}
            miss = None
            if raw.with_suffix(".404").exists():
                miss = raw.with_suffix(".404").read_text()
            elif not raw.exists():
                miss = await download(rt, args.symbol, h, raw)
            if miss is not None:
                write_json(hour_path(out, args.symbol, h), {**head, "missing": miss})
                print(f"{h:%Y-%m-%dT%H}: missing {miss}", flush=True)
                continue
            t0 = time.perf_counter()
            size = raw.stat().st_size
            before = dict(day.fold.stats)
            clock = clock_offsets(raw)
            try:
                res = await asyncio.to_thread(day.feed, iter_orderbook_rows(raw))
            except ProviderError as e:
                if e.reason != "backend_error":
                    raise
                res = {"bad": e.detail}
            stats = {k: day.fold.stats[k] - before[k] for k in day.fold.stats}
            doc = {**head, "file_bytes": size, "fold_s": round(time.perf_counter() - t0, 1), "clock": clock, "stats": stats, **res}
            write_json(hour_path(out, args.symbol, h), doc)
            if not args.keep_raw:
                raw.unlink(missing_ok=True)
            print(
                f"{h:%Y-%m-%dT%H}: rows {len(res.get('rows', []))} walls {len(res.get('walls', []))} warm {len(res.get('warm', []))} "
                f"gaps {len(res.get('gaps', []))} snaps {len(res.get('snapshots_ms', []))} clock p50 {clock['p50']} {doc['fold_s']} s",
                flush=True,
            )
    except ProviderError as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    finally:
        await rt.aclose()
    print("done", flush=True)
    return 0


def _rows(con: sqlite3.Connection, sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
    cur = con.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur]


def load_day(out: Path, symbol: str, day: str) -> list[dict[str, Any]]:
    docs = []
    for h in day_hours(day):
        p = hour_path(out, symbol, h)
        docs.append(json.loads(p.read_text()) if p.exists() else {"hour": h.isoformat(), "absent": True})
    return docs


def report(args: argparse.Namespace, out: Path) -> dict[str, Any]:
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    days = args.days.split(",")
    per_day: dict[str, Any] = {}
    all_fold: list[dict[str, Any]] = []
    all_coll: list[dict[str, Any]] = []
    all_fw: list[dict[str, Any]] = []
    all_cw: list[dict[str, Any]] = []
    all_samples: list[list[Any]] = []
    clock_p50: list[float] = []
    clock_p05: list[float] = []
    clock_p95: list[float] = []
    missing: list[str] = []
    bad: list[str] = []
    absent: list[str] = []
    gaps: list[dict[str, Any]] = []
    snaps_per_hour: list[int] = []
    fold_minutes: set[int] = set()
    for day in days:
        docs = load_day(out, args.symbol, day)
        d0 = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
        coll = _rows(
            con,
            "SELECT * FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ?",
            (COLLECTOR_VENUE, args.symbol, d0, d0 + 86400),
        )
        cw = _rows(
            con,
            "SELECT * FROM book_wall_event WHERE venue = ? AND symbol = ? AND open_ms >= ? AND open_ms < ?",
            (COLLECTOR_VENUE, args.symbol, d0 * 1000, (d0 + 86400) * 1000),
        )
        rows = [r for d in docs for r in d.get("rows", [])]
        fw = [w for d in docs for w in d.get("walls", [])]
        samples = [s for d in docs for s in d.get("warm", [])]
        mins = {int(r["ts"]) for r in rows if r.get("source") == "snapshot"}
        for d in docs:
            if d.get("absent"):
                absent.append(d["hour"])
            elif "missing" in d:
                missing.append(d["hour"])
            elif "bad" in d:
                bad.append(d["hour"])
            else:
                c = d["clock"]
                if c["p50"] is not None:
                    clock_p50.append(c["p50"])
                    clock_p05.append(c["p05"])
                    clock_p95.append(c["p95"])
                snaps_per_hour.append(len(d.get("snapshots_ms", [])))
                gaps += [{"hour": d["hour"], **g} for g in d.get("gaps", [])]
        per_day[day] = {
            "depth": compare_depth(rows, coll),
            "walls": match_walls(fw, cw, coll, mins),
            "collector_minutes": len(coll),
            "fold_rows": len(rows),
            "warm_hours_to_2pct": {
                k: {"median": hours_to(c, "median"), "p95": hours_to(c, "p95")} for k, c in warm_curve(samples, ("usd_05", "usd_1")).items()
            },
        }
        all_fold += rows
        all_coll += coll
        all_fw += fw
        all_cw += cw
        all_samples += samples
        fold_minutes |= mins
    n_hours = 24 * len(days)
    curve = warm_curve(all_samples)
    depth = compare_depth(all_fold, all_coll)
    med05 = depth["coin_05"]["median_abs"]
    miss_share = (len(missing) + len(bad) + len(absent)) / n_hours
    kill = []
    if med05 is None or med05 > KILL_DEPTH:
        kill.append(f"+-0.5 % depth: median |fold / collector - 1| = {med05} > {KILL_DEPTH}")
    if miss_share > KILL_MISSING:
        kill.append(f"missing hours {miss_share:.3f} > {KILL_MISSING}")
    return {
        "symbol": args.symbol,
        "days": days,
        "recon_version": RECON_VERSION,
        "fold_version": FOLD_VERSION,
        "hours": n_hours,
        "missing_hours": missing,
        "bad_hours": bad,
        "absent_hours": absent,
        "missing_share": miss_share,
        "snapshots_per_hour": _count(str(n) for n in snaps_per_hour),
        "update_id_gaps": gaps,
        "clock_ms_received_minus_event": {
            "hours": len(clock_p50),
            "p50_of_hourly_p50": pctl(clock_p50, 0.5),
            "min_hourly_p50": min(clock_p50, default=None),
            "max_hourly_p50": max(clock_p50, default=None),
            "p50_of_hourly_p05": pctl(clock_p05, 0.5),
            "p50_of_hourly_p95": pctl(clock_p95, 0.5),
            "max_hourly_p95": max(clock_p95, default=None),
        },
        "a_depth": depth,
        "a_walls": match_walls(all_fw, all_cw, all_coll, fold_minutes),
        "b_warm_curve": curve,
        "b_warm_hours_to_2pct": {k: {"median": hours_to(c, "median"), "p95": hours_to(c, "p95")} for k, c in curve.items()},
        "per_day": per_day,
        "kill": kill,
        "verdict": "kill" if kill else "pass",
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=("fetch", "fold", "report"))
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--day", help="fold: one UTC day, YYYY-MM-DD")
    ap.add_argument("--days", help="fetch / report: comma-separated UTC days")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--db", default=DEFAULT_DB, help="the collector's SQLite (read-only)")
    ap.add_argument("--keep-raw", action="store_true")
    ap.add_argument("--hours", type=int, default=24, help="fold / fetch: only the first N hours of each day (a trial)")
    return ap.parse_args(argv)


def main() -> int:
    args = parse_args()
    out = Path(args.out).expanduser()
    if args.cmd == "fetch":
        return asyncio.run(cmd_fetch(args, out))
    if args.cmd == "fold":
        return asyncio.run(cmd_fold(args, out))
    rep = report(args, out)
    write_json(out / f"report_{args.symbol}.json", rep)
    keys = ("verdict", "kill", "missing_share", "a_depth", "a_walls", "b_warm_hours_to_2pct", "clock_ms_received_minus_event")
    brief = {k: rep[k] for k in keys}
    brief["a_walls"] = {k: v for k, v in rep["a_walls"].items() if not isinstance(v, list)}  # the lists are in the file
    print(json.dumps(brief, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
