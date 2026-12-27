"""Item 4 of docs/ideas/IDEA-20261219-savage-system.md ("what he saw at entry"): control selection before any factor.

Mode ``--select`` (the only working mode): freeze his BTC trades (t0 before 00:00 UTC of ``--freeze``), eligibility and
dedup as registered, minute coverage (1m USD-M, aggTrades day files of USD-M and spot, spot-book fold rows not in
warm-up on every minute t0-31 .. t0-1, wall-event files over [t0-30, t0]), candidates per 30-minute ET bucket and part,
controls M (side + price state, 0.5 SD caliper), C1 (breakout situation) and C2 (same hours, side := trade side), k_i
histogram, share on the fallback rule, balance |dz|, the control-minute list with its sha256 and the trigger counter
(test trades with full coverage and k_i >= 1 under M vs N = 34). Also the M control lists of robustness variants
(i) 15-min gap, (g) K = 10 and (zh) conservative t0 = entry - precision, in ``controls_robust_<freeze>.tsv`` with
their own sha256 (the main lists and their sha256 do not change). No factor value and no AUC is computed here.

Mode ``--run`` (amendment 27.12 (7), single run on N = 32): checks the frozen inputs against ``RUN_REG`` (freeze, cut,
sha256 of the trade table, of select_<freeze>.json and of the main and robustness control lists, 72 / 34, the 32
paired test ids, the k_i = 0 ids 216, 244 (test) and 142 (train), and the digest of the spot-book files of all trade and
control days, ``--book-dir``) and refuses on any mismatch or malformed input. Then the factor stage (step 3): trades
only from ``covered_t0`` of the frozen JSON, controls only from the frozen TSV files (coverage is never re-derived);
factors P1-P12 / Q1-Q5 (``sef.entry_factors``) from the 1m USD-M daily archive (``rt.binance_vision.um_klines_daily``,
cache ``k1m_full/``), aggTrades windows [t0-60, t0) (``rt.binance_aggtrades.windows``, USD-M and spot) and the spot-book
fold; model P fitted on train M, weighted AUC with the day-block CI on the 32 paired test trades, verdict, robustness
(a)-(i) and the mandatory rows; output ``run_<freeze>.json`` in the cache and ``docs/verification/<day>-savage-entry-
factors-run.md`` (neither is overwritten: the run is single). Power on the frozen structure:
``scripts/savage_entry_power.py``.

Mode ``--train-dry`` (critic C 27.12, blocker 2): the same gate and data path on the train part only (events before
the cut, every read checked against it): coverage per factor and list, 1m gaps, aggTrades missing windows, 'warm'
share, bad book files and the train fit of model P (beta, n); no test-part number, no AUC. ``--day-range FROM:TO``
warms the caches for a chunk of days. Output ``train_dry_<freeze>.txt/.json`` in the cache. Mode
``--report-from-json run_<freeze>.json`` rebuilds a report the run wrote into its JSON (must match byte for byte).

Network only through the runtime providers: ``rt.binance_futures.klines_range`` (1m USD-M, per-day cache) and
``rt.binance_vision.list_dir`` (which aggTrades day files exist). The spot-book fold is read from
``~/.cache/tradedesk-agents/spot_book/BTCUSDT/<day>/<HH>.json`` (written by ``scripts/spot_book_fold.py``).

Usage:
  uv run python scripts/verify_savage_entry_factors.py --select --trades <savage_trades.parquet> [--freeze YYYY-MM-DD]
      [--limit-days N] [--split YYYY-MM-DD (default: the frozen cut of amendment 26.12 (6), 2026-10-29; other values warn)]
      [--cache-dir ~/.cache/tradedesk-agents/savage_entry_factors]
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import re
import resource
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np

from tradedesk.analytics import savage_entry_factors as sef
from tradedesk.analytics.savage_detector import HOLIDAYS
from tradedesk.analytics.spot_book_history import FOLD_VERSION, WARM_MS

CACHE_ROOT = Path.home() / ".cache" / "tradedesk-agents"
DEFAULT_CACHE = CACHE_ROOT / "savage_entry_factors"
BOOK = CACHE_ROOT / "spot_book" / "BTCUSDT"
# amendment 26.12 (6), frozen: the share rule of 21.12 (4) set the cut once on 26.12; later runs never recompute it
SPLIT = datetime(2026, 10, 29, tzinfo=UTC)
SHARE_FALLBACK = date(2026, 11, 10)  # amendment 21.12 (4): the cut stays here when the share rule cannot be met
N_TRIGGER = 34
FALLBACK_DATE = date(2027, 3, 31)
KLINE_FROM_H, KLINE_TO_H = 9, 18  # UTC hours fetched per day: covers 06:30-12:30 ET minus 61 min in EDT and EST
AGG_PREFIX = {"um": "data/futures/um/daily/aggTrades/BTCUSDT/", "spot": "data/spot/daily/aggTrades/BTCUSDT/"}
AGG_RE = re.compile(r"BTCUSDT-aggTrades-(\d{4}-\d{2}-\d{2})\.zip$")
SELECT_VERSION = 2  # 2: naive trade times read as UTC, complete-only 1m cache, fold_version check, input digests
# Amendment 27.12 (7) (owner): the single factor run on N = 32 paired test trades at the 27.12 freeze, registered
# before any factor value (card item 4, "Реєстрація прогону 27.12"). --run opens only when the frozen inputs match.
RUN_REG = {
    "freeze": "2026-12-27",
    "split": "2026-10-29",
    "trades_file_sha256": "995e4258aecaea7b0aabece4582eed18976fd0182743d9e0154e76f5bbae2090",
    "trades_rows_sha256": "32a7056e6fe39efec8eaa36f9993dc58183fec813421c007328636c9ab700df1",
    "controls_sha256": "ff98608d6c4dbb1d4728e9673de967a688e16e645c3f6ca951981bf19a7b3670",
    "n_train": 72,
    "n_test": 34,
    "n_paired_test": 32,
    "k0_test_ids": (216, 244),
    # fix round after critic B 27.12 (non-blocking 4-5, blocker 3): the ids, full file hashes and the book digest
    "paired_test_ids": tuple(
        int(x)
        for x in "204 206 207 209 210 214 215 218 219 221 222 224 226 227 229 230 "
        "231 233 234 236 237 240 241 248 249 252 254 260 266 272 274 281".split()
    ),
    "k0_train_ids": (142,),
    "select_sha256": "3e6b50e5bec07bac5b64b782910aa607c04b35487be51157f8e82b302a959416",
    "robust_sha256": "b2c5e1d6779e1df17e5ed1c4caf5a80a70f39a4878f322461604536c60ab5fa7",
    # sha256 over sorted lines "<day>/<file>\t<sha256 of file>\n" of the top-level files of the spot-book day folders
    # of all trade and control days (covered_t0, main and robustness lists), see book_digest()
    "book_digest": "7c74bd73f08fc999476005f4af874eda7e070fe3b81e87c40f2b8bfbd5cc04eb",
    # record only (blocker 1): scripts/savage_entry_power.py on the frozen structure; fit power at AUC 0.75 >= 0.80
    # allows a failed gate to be read as a rejection
    "power_sha256": "1265625c39d945e383b3c890acc6d6f5e122d80f9098a5162c2bcddf535635ad",
    "power_direct_070": 0.677,
    "power_fit_075": 0.824,
}


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')} rss {rss_mb():.0f} MB] {msg}", flush=True)


def git_head() -> str:
    """HEAD of the clone, with '+dirty' when the item-4 code differs from it (recorded in select_*.json)."""
    root = Path(__file__).resolve().parents[1]
    files = ["scripts/verify_savage_entry_factors.py", "src/tradedesk/analytics/savage_entry_factors.py"]
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", *files], cwd=root).returncode != 0
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return head + ("+dirty" if dirty else "")


def nyse_days(a: date, b: date) -> list[date]:
    out, d = [], a
    while d <= b:
        if d.weekday() < 5 and d not in HOLIDAYS:
            out.append(d)
        d += timedelta(days=1)
    return out


def load_trades(path: Path) -> tuple[list[dict], list[int]]:
    import pyarrow.parquet as pq

    rows = [r for r in pq.read_table(path).to_pylist() if r["is_btc"]]
    out, minutes = [], []
    for r in rows:
        f, e = sef.parse_utc_ms(r["fill_time_utc"]), sef.parse_utc_ms(r["entry_time_utc"])
        minutes += [sef.to_minute(x) for x in (f, e) if x is not None]
        out.append(
            {
                "id": r["trade_id"],
                "side": r["side"],
                "fill_ms": f,
                "entry_ms": e,
                "prec": r["entry_time_precision_min"],
                "live": bool(r["live_on_stream"]),
                "ann": r["announced_before_move"],
            }
        )
    return out, sorted(set(minutes))


# ---------------------------------------------------------------- data


def cached_day_rows(p: Path) -> list[list[float]] | None:
    """Rows of a cached 1m day, or None if the file is absent, unreadable or not marked ``complete: true`` (an
    interrupted pagination must not silently thin the candidates; critic B, 2026-12-21, item 3)."""
    if not p.exists():
        return None
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("complete") is not True or not isinstance(doc.get("rows"), list):
        return None
    return doc["rows"]


async def fetch_klines(rt, days: list[date], cache: Path) -> dict[date, list[list[float]]]:
    """1m USD-M BTCUSDT rows [open_ms, o, h, l, c, v] for [09:00, 18:00) UTC of each day; per-day JSON cache. A cached
    day that is not complete is fetched again; a day that comes back incomplete is not cached and stops the run."""
    out: dict[date, list[list[float]]] = {}
    d_dir = cache / "k1m_um"
    d_dir.mkdir(parents=True, exist_ok=True)
    fetched = 0
    for i, d in enumerate(days):
        p = d_dir / f"{d}.json"
        rows_c = cached_day_rows(p)
        if rows_c is not None:
            out[d] = rows_c
            continue
        a = int(datetime(d.year, d.month, d.day, KLINE_FROM_H, tzinfo=UTC).timestamp() * 1000)
        z = int(datetime(d.year, d.month, d.day, KLINE_TO_H, tzinfo=UTC).timestamp() * 1000)
        f = await rt.binance_futures.klines_range("BTCUSDT", "1m", a, z)
        if f.data.get("complete") is not True:
            raise RuntimeError(f"1m klines for {d} came back incomplete; not cached, rerun later")
        rows = [[int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])] for r in f.data["rows"]]
        p.write_text(json.dumps({"day": str(d), "complete": True, "rows": rows}))
        out[d] = rows
        fetched += 1
        if fetched % 25 == 0:
            log(f"klines {i + 1}/{len(days)} (fetched {fetched})")
    log(f"klines: {len(days)} days, fetched {fetched}, cached {len(days) - fetched}")
    return out


async def agg_days(rt, cache: Path, need_last: date) -> dict[str, set[str]]:
    """UTC days with a published aggTrades zip per market (S3 listing; cached, refreshed if ``need_last`` is absent)."""
    out = {}
    for market, prefix in AGG_PREFIX.items():
        p = cache / f"agg_days_{market}.json"
        days: set[str] = set(json.loads(p.read_text())) if p.exists() else set()
        if str(need_last) not in days:
            f = await rt.binance_vision.list_dir(prefix, max_pages=50)
            days = {m.group(1) for k in f.data["keys"] if (m := AGG_RE.search(k))}
            p.write_text(json.dumps(sorted(days)))
        out[market] = days
        log(f"aggTrades {market}: {len(days)} days listed, last {max(days) if days else None}")
    return out


def book_minutes(days: list[date], cache: Path, book_dir: Path) -> tuple[dict[int, int], set[int]]:
    """Per minute of the fold rows: 1 = row usable (not in warm-up) with source 'warm', 0 = usable other source;
    absent = no usable row. Second value: hours (epoch minute of the hour start) whose file exists without
    ``missing`` / ``bad``. Extracted per file and cached by (path, mtime, size)."""
    idx_p = cache / "book_index.json"
    idx = json.loads(idx_p.read_text()) if idx_p.exists() else {}
    stamp = {"fold_version": FOLD_VERSION, "warm_ms": WARM_MS, "index_version": 2}
    if idx.get("_stamp") != stamp:  # rule of extraction changed (or index v1 without a stamp): rebuild
        idx = {"_stamp": stamp}
    good: dict[int, int] = {}
    hours: set[int] = set()
    warm_s_min = WARM_MS // 1000
    changed = 0
    other_version = 0
    for d in days:
        for h in range(KLINE_FROM_H, KLINE_TO_H + 1):
            p = book_dir / str(d) / f"{h:02d}.json"
            if not p.exists():
                continue
            st = p.stat()
            key = str(p)
            ent = idx.get(key)
            if ent is None or ent["mtime"] != st.st_mtime or ent["size"] != st.st_size:
                doc = json.loads(p.read_text())
                same = doc.get("fold_version") == FOLD_VERSION  # another fold version = no coverage (review item 4)
                ok = same and not doc.get("missing") and not doc.get("bad")
                mins = []
                for r in (doc.get("rows") or []) if same else []:
                    src, ws = r.get("source"), r.get("warm_s")
                    if src == "warm" and (ws is None or ws < warm_s_min):
                        continue
                    mins.append([int(r["ts"]) // 60, 1 if src == "warm" else 0])
                ent = {"mtime": st.st_mtime, "size": st.st_size, "ok": ok, "same": same, "mins": mins}
                idx[key] = ent
                changed += 1
                del doc
            other_version += not ent.get("same", True)
            if ent["ok"]:
                hours.add(int(datetime(d.year, d.month, d.day, h, tzinfo=UTC).timestamp()) // 60)
            for m, w in ent["mins"]:
                good[m] = w
    if changed:
        idx_p.write_text(json.dumps(idx))
    log(
        f"book: {len(hours)} hour files ok, {len(good)} usable minute rows (parsed {changed} files; "
        f"other fold_version, treated as no coverage: {other_version})"
    )
    return good, hours


# ---------------------------------------------------------------- coverage


class Coverage:
    PARTS = ("k1m", "agg_um", "agg_spot", "book_rows", "wall_files")

    def __init__(self, close: dict[int, float], agg: dict[str, set[str]], book: dict[int, int], hours: set[int]):
        self.close, self.agg, self.book, self.hours = close, agg, book, hours

    def check(self, m: int) -> dict[str, bool]:
        day = str(sef.minute_dt(m).date())
        h0 = (m - 30) // 60 * 60
        return {
            "k1m": all((x in self.close) for x in range(m - 61, m)),
            "agg_um": day in self.agg["um"],
            "agg_spot": day in self.agg["spot"],
            "book_rows": all((x in self.book) for x in range(m - 31, m)),
            "wall_files": all(h in self.hours for h in range(h0, m // 60 * 60 + 1, 60)),
        }

    def full(self, m: int) -> bool:
        return all(self.check(m).values())

    def warm_share(self, m: int) -> float:
        return sum(self.book.get(x, 0) for x in range(m - 31, m)) / 31


# ---------------------------------------------------------------- select


def fmt_m(m: int) -> str:
    return sef.minute_dt(m).strftime("%Y-%m-%d %H:%M")


def run_select(a: argparse.Namespace) -> int:
    t_start = time.time()
    cache = Path(a.cache_dir).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    freeze = date.fromisoformat(a.freeze) if a.freeze else datetime.now(UTC).date()
    freeze_min = int(datetime(freeze.year, freeze.month, freeze.day, tzinfo=UTC).timestamp()) // 60
    split_dt = datetime.combine(date.fromisoformat(a.split), datetime.min.time(), UTC) if a.split else SPLIT
    split_min = int(split_dt.timestamp()) // 60
    if split_dt != SPLIT:
        log(f"WARNING: split {split_dt.date()} differs from the frozen cut {SPLIT.date()} of amendment 26.12 (6)")
    rows, trade_minutes = load_trades(Path(a.trades).expanduser())
    log(f"trades table {a.trades}; split {split_dt.date()} (test: t0 >= its 00:00 UTC)")
    log(f"BTC trades in table {len(rows)}; entry/fill minutes for the 60-min exclusion {len(trade_minutes)}; freeze {freeze}")
    el = sef.eligible(rows, HOLIDAYS, freeze_min)
    kept, clusters = sef.dedup(el)
    n_tr_el = sum(t.t0 < split_min for t in el)
    log(f"eligible {len(el)} (train {n_tr_el}, test {len(el) - n_tr_el}); dedup kept {len(kept)}, clusters {len(clusters)}")

    first_day = min(sef.minute_dt(t.t0).date() for t in kept)
    days = nyse_days(first_day, freeze - timedelta(days=1))
    if a.limit_days:
        days = days[-a.limit_days :]
    log(f"NYSE days {days[0]} .. {days[-1]}: {len(days)}")

    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    async def fetch():
        k = await fetch_klines(rt, days, cache)
        g = await agg_days(rt, cache, days[-1])
        await rt.aclose()
        return k, g

    kl, agg = asyncio.run(fetch())
    close, high, low = {}, {}, {}
    for rws in kl.values():
        for r in rws:
            m = r[0] // 60_000
            high[m], low[m], close[m] = r[2], r[3], r[4]
    del kl
    book, hours = book_minutes(days, cache, Path(a.book_dir).expanduser())
    cov = Coverage(close, agg, book, hours)
    day_set = set(days)

    # trades: coverage
    tcov = {t.id: cov.check(t.t0) for t in kept}
    covered = [t for t in kept if all(tcov[t.id].values()) and sef.minute_dt(t.t0).date() in day_set]
    print("\nCoverage of kept trades (minute level):")
    for part in ("train", "test"):
        ts = [t for t in kept if sef.part_of(t.t0, split_min) == part]
        line = "  ".join(f"{c} {sum(tcov[t.id][c] for t in ts)}" for c in Coverage.PARTS)
        print(f"  {part:5s} n {len(ts):3d}: {line}; full {sum(all(tcov[t.id].values()) for t in ts)}")
    # amendment 21.12 (4): the share cut on the kept trades with full minute coverage (times only, no factors)
    cut_days = [d for d in days if sef.minute_dt(min(t.t0 for t in covered)).date() < d]
    sc = sef.share_cut([t.t0 for t in covered], cut_days, SHARE_FALLBACK, n_min=N_TRIGGER)
    print(
        f"  share cut (>= 30 % and >= {N_TRIGGER} test, train >= 60) on {len(covered)} covered: {sc.day} "
        f"({sc.rule}; train {sc.n_train} / test {sc.n_test}) -- informational only, the cut is frozen at "
        f"{SPLIT.date()} (amendment 26.12 (6)); this run uses split {split_dt.date()}"
    )
    miss = [t for t in kept if not all(tcov[t.id].values())]
    if len(miss) > 12:
        print(f"    ({len(miss)} trades without full coverage; first 12 listed)")
    for t in miss[:12]:
        print(
            f"    missing: id {t.id} {fmt_m(t.t0)} side {t.side:+d} part {sef.part_of(t.t0, split_min)}: "
            + ",".join(c for c, v in tcov[t.id].items() if not v)
        )

    # candidates and the SD reference set
    train_window, cand = [], {}
    base_cnt: Counter = Counter()
    cov_fail: Counter = Counter()
    for d in days:
        a0 = int(datetime(d.year, d.month, d.day, KLINE_FROM_H, tzinfo=UTC).timestamp()) // 60
        for m in range(a0, a0 + (KLINE_TO_H - KLINE_FROM_H) * 60):
            if not sef.in_session_window(m, HOLIDAYS) or m >= freeze_min:
                continue
            part = sef.part_of(m, split_min)
            if part == "train":
                train_window.append(m)
            if not sef.far_from_trades(m, trade_minutes):
                continue
            base_cnt[part] += 1
            c = cov.check(m)
            if not all(c.values()):
                for kk, v in c.items():
                    cov_fail[(part, kk)] += not v
                continue
            cand.setdefault((part, sef.bucket_of(m)), []).append(m)
    sd = sef.reference_sd(close, train_window)
    log(f"SD reference (train minutes {len(train_window)}): r15 {sd[0]:.5f}, r60 {sd[1]:.5f}")
    print("\nCandidates (> 60 min from his trades; then full coverage):")
    for part in ("train", "test"):
        n_full = sum(len(v) for (p, _), v in cand.items() if p == part)
        fails = ", ".join(f"{kk} {cov_fail[(part, kk)]}" for kk in Coverage.PARTS)
        print(f"  {part:5s}: far {base_cnt[part]}, full coverage {n_full}; missing by part: {fails}")
    print("  by bucket (ET start) train / test:")
    for b in range(sef.N_BUCKETS):
        s = sef.WIN_START_ET + b * sef.BUCKET_MIN
        print(
            f"    {s // 60:02d}:{s % 60:02d}  {len(cand.get(('train', b), [])):6d} / {len(cand.get(('test', b), [])):6d}"
            f"   his trades {sum(sef.bucket_of(t.t0) == b and t.t0 < split_min for t in covered):3d} / "
            f"{sum(sef.bucket_of(t.t0) == b and t.t0 >= split_min for t in covered):3d}"
        )

    situation = {m: sef.c1_situation(high, low, close, m) for v in cand.values() for m in v}
    print(
        f"  C1 situation among candidates: long {sum(v == 1 for v in situation.values())}, "
        f"short {sum(v == -1 for v in situation.values())}, none {sum(v == 0 for v in situation.values())}"
    )

    day_of = lambda m: sef.et_day_and_minute(m)[0]  # noqa: E731
    sels = {}
    for mode in sef.MODES:
        kw = {"close": close, "sd": sd} if mode == "M" else ({"situation": situation} if mode == "C1" else {})
        sels[mode] = sef.select_controls(covered, split_min, cand, np.random.default_rng(sef.SEED), mode=mode, day_of=day_of, **kw)

    lines_all = []
    summary = {
        "version": SELECT_VERSION,
        "git_head": git_head(),
        "fold_version": FOLD_VERSION,
        "warm_ms": WARM_MS,
        **sef.inputs_digest(rows, HOLIDAYS),
        "freeze": str(freeze),
        "split": str(split_dt.date()),
        "trades_table": str(a.trades),
        "share_cut": {
            **dataclasses.asdict(sc),
            "note": f"informational only: the cut is frozen at {SPLIT.date()} (amendment 26.12 (6))",
        },
        "covered_t0": [[t.id, fmt_m(t.t0)] for t in covered],
        "seed": sef.SEED,
        "sd": sd,
        "modes": {},
    }
    print("\nControls (K = 5; k_i histogram 0..5; fallback = neighbour buckets searched):")
    for mode, ss in sels.items():
        lines = sef.control_lines(mode, ss)
        lines_all += lines
        summary["modes"][mode] = {"sha256": sef.sha256_lines(lines), "n_controls": len(lines)}
        for part in ("train", "test"):
            ps = [s for s in ss if s.part == part]
            hist = Counter(s.k for s in ps)
            h = " ".join(f"{k}:{hist.get(k, 0)}" for k in range(sef.K + 1))
            fb = sum(s.fallback for s in ps)
            lt5 = sum(s.k < sef.K for s in ps)
            bal = sef.balance(ps, close, sd)
            print(
                f"  {mode:2s} {part:5s} n {len(ps):3d}  k [{h}]  controls {sum(s.k for s in ps):4d}  fallback {fb} "
                f"({fb / max(len(ps), 1):.0%})  k<5 {lt5} ({lt5 / max(len(ps), 1):.0%})  "
                f"balance dz15 {bal['d15']:+.2f} dz60 {bal['d60']:+.2f} |dz15| {bal['abs15']:.2f} |dz60| {bal['abs60']:.2f} SD"
            )
            summary["modes"][mode][part] = {"n": len(ps), "k_hist": dict(hist), "fallback": fb, "k_lt5": lt5, "balance": bal}
        print(f"     list sha256 {summary['modes'][mode]['sha256']}")
        ws = [cov.warm_share(m) for s in ss for m in s.controls]
        summary["modes"][mode]["warm_share_controls"] = float(np.mean(ws)) if ws else None
    summary["sha256_all"] = sef.sha256_lines(lines_all)
    wt = [cov.warm_share(t.t0) for t in covered]
    print(
        f"  fold rows from source 'warm' (depth a lower bound): trades {np.mean(wt):.1%}, controls M "
        f"{summary['modes']['M']['warm_share_controls'] or 0:.1%}, C1 {summary['modes']['C1']['warm_share_controls'] or 0:.1%}, "
        f"C2 {summary['modes']['C2']['warm_share_controls'] or 0:.1%}"
    )
    print(f"  sha256 of all three lists: {summary['sha256_all']}")

    # k_i = 0 under M in the test part: share and their price state vs the rest
    te_m = [s for s in sels["M"] if s.part == "test"]
    z0 = [sef.price_state(close, s.trade.t0, s.trade.side) for s in te_m if s.k == 0]
    z1 = [sef.price_state(close, s.trade.t0, s.trade.side) for s in te_m if s.k > 0]
    if te_m:

        def zs(zz):
            if not zz:
                return "-"
            arr = np.asarray(zz)
            return f"d*r15 {arr[:, 0].mean() / sd[0]:+.2f} SD, d*r60 {arr[:, 1].mean() / sd[1]:+.2f} SD"

        print(f"\nM test: excluded k_i = 0: {len(z0)} of {len(te_m)} ({len(z0) / len(te_m):.0%}); z excluded: {zs(z0)}; rest: {zs(z1)}")
        tr_m = [s for s in sels["M"] if s.part == "train"]
        print(f"M train: excluded k_i = 0: {sum(s.k == 0 for s in tr_m)} of {len(tr_m)}")

    # robustness (a): trades that themselves satisfy the C1 situation at t0-5 .. t0 with side = d
    for part in ("train", "test"):
        ts = [t for t in covered if sef.part_of(t.t0, split_min) == part]
        brk = [t for t in ts if any(sef.c1_situation(high, low, close, x) == t.side for x in range(t.t0 - 5, t.t0 + 1))]
        anyd = [t for t in ts if any(sef.c1_situation(high, low, close, x) != 0 for x in range(t.t0 - 5, t.t0 + 1))]
        print(f"C1 situation at t0-5..t0: {part} {len(anyd)} of {len(ts)} any side; with side = d (robustness (a) n): {len(brk)}")

    # trigger counter
    n_trig = sum(1 for s in te_m if s.k >= 1)
    lt5_share = sum(s.k < sef.K for s in te_m) / max(len(te_m), 1)
    print(
        f"\nTrigger: test trades with full coverage and k_i >= 1 (M): {n_trig} vs N = {N_TRIGGER} -> "
        f"{'MET' if n_trig >= N_TRIGGER else 'not met'}; fallback date {FALLBACK_DATE}; "
        f"test share k_i < 5: {lt5_share:.0%} ({'> 25 %: recompute power and N before factors' if lt5_share > 0.25 else '<= 25 %'})"
    )
    # robustness control lists, fixed before any factor (critic B, repeat review, note 1); main lists unchanged
    print("\nRobustness control lists under M (separate file, not in the main sha256):")
    by_id = {int(r["id"]): r for r in rows}
    cons, cons_drop = [], []
    for t in covered:
        r = by_id[t.id]
        c0 = sef.conservative_t0(r.get("entry_ms"), r.get("fill_ms"), t.prec)
        ok = c0 is not None and sef.in_session_window(c0, HOLIDAYS) and sef.part_of(c0, split_min) == sef.part_of(t.t0, split_min)
        if ok and all(cov.check(c0).values()):
            cons.append(dataclasses.replace(t, t0=c0))
        else:
            cons_drop.append(t.id)
    cons.sort(key=lambda t: (t.t0, t.id))
    variants = {
        "M_gap15": (covered, {"min_gap": 15}),  # robustness (i)
        "M_K10": (covered, {"k": 10}),  # robustness (g)
        "M_t0cons": (cons, {}),  # robustness (zh)
    }
    lines_rob = []
    summary["robust"] = {"t0cons_dropped_ids": cons_drop}
    for name, (ts, kw) in variants.items():
        kk = kw.get("k", sef.K)
        ss = sef.select_controls(ts, split_min, cand, np.random.default_rng(sef.SEED), mode="M", day_of=day_of, close=close, sd=sd, **kw)
        lines = sef.control_lines(name, ss)
        lines_rob += lines
        summary["robust"][name] = {"sha256": sef.sha256_lines(lines), "n_controls": len(lines)}
        for part in ("train", "test"):
            ps = [s for s in ss if s.part == part]
            hist = Counter(s.k for s in ps)
            h = " ".join(f"{k}:{hist.get(k, 0)}" for k in range(kk + 1))
            lt = sum(s.k < kk for s in ps)
            bal = sef.balance(ps, close, sd)
            print(
                f"  {name:8s} {part:5s} n {len(ps):3d}  k [{h}]  controls {sum(s.k for s in ps):4d}  k<{kk} {lt}  "
                f"k>=1 {sum(s.k >= 1 for s in ps)}  |dz15| {bal['abs15']:.2f} |dz60| {bal['abs60']:.2f} SD"
            )
            summary["robust"][name][part] = {"n": len(ps), "k_hist": dict(hist), "k_lt": lt, "balance": bal}
        print(f"     list sha256 {summary['robust'][name]['sha256']}")
    summary["robust"]["sha256_all"] = sef.sha256_lines(lines_rob)
    print(f"  t0cons: trades dropped (window, part or coverage at the conservative t0): {len(cons_drop)} {cons_drop}")
    print(f"  sha256 of the robustness lists: {summary['robust']['sha256_all']}")

    summary.update(
        {
            "n_btc": len(rows),
            "eligible": len(el),
            "kept": len(kept),
            "covered": len(covered),
            "trigger_n": n_trig,
            "trigger_met": n_trig >= N_TRIGGER,
            "test_share_k_lt5": lt5_share,
            "days": [str(days[0]), str(days[-1]), len(days)],
        }
    )
    tag = f"{freeze}" + (f"-cut{split_dt.date()}" if a.split else "") + (f"-last{a.limit_days}" if a.limit_days else "")
    (cache / f"controls_{tag}.tsv").write_text("\n".join(lines_all) + "\n")
    (cache / f"controls_robust_{tag}.tsv").write_text("\n".join(lines_rob) + "\n")
    (cache / f"select_{tag}.json").write_text(json.dumps(summary, indent=1, default=str))
    log(f"wrote controls_{tag}.tsv ({len(lines_all)} lines) and select_{tag}.json; {time.time() - t_start:.0f}s")
    return 0


def _t0_minute(t0: str) -> int:
    return int(datetime.strptime(t0, "%Y-%m-%d %H:%M").replace(tzinfo=UTC).timestamp()) // 60


def _iso_minute(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC).timestamp()) // 60


def gate_days(sel: dict, *tsv_texts: str) -> list[str]:
    """UTC days (YYYY-MM-DD) of every covered trade t0 and every control minute of the given lists (book digest scope)."""
    days = {str(sef.minute_dt(_t0_minute(t0)).date()) for _, t0 in sel.get("covered_t0", [])}
    for text in tsv_texts:
        for line in text.splitlines():
            f = line.split("\t")
            if len(f) >= 5:
                days.add(str(sef.minute_dt(_iso_minute(f[4])).date()))
    return sorted(days)


def book_digest(book_dir: Path, days: list[str]) -> tuple[str, int]:
    """sha256 over sorted lines ``<day>/<file>\\t<sha256 of file>\\n`` of the top-level files of ``book_dir/<day>/``."""
    lines = []
    for d in days:
        p = book_dir / d
        if p.is_dir():
            lines += [f"{d}/{f.name}\t{hashlib.sha256(f.read_bytes()).hexdigest()}\n" for f in p.iterdir() if f.is_file()]
    lines.sort()
    return hashlib.sha256("".join(lines).encode()).hexdigest(), len(lines)


def run_gate(
    sel: dict,
    controls_text: str,
    trades_file_sha256: str,
    reg: dict = RUN_REG,
    *,
    select_sha256: str | None = None,
    robust_text: str | None = None,
    book: str | None = None,
) -> tuple[list[str], dict]:
    """Check the frozen inputs of the registered run (amendment 27.12 (7)); no factor value is read.

    ``sel`` is ``select_<freeze>.json``, ``controls_text`` the matching ``controls_<freeze>.tsv``, ``select_sha256`` the
    sha256 of the JSON file, ``robust_text`` ``controls_robust_<freeze>.tsv`` and ``book`` the ``book_digest`` of the
    trade and control days. Keys of ``reg`` that are absent are not checked; a present key without its input is a
    mismatch. Malformed inputs are mismatches, never a traceback. Returns the list of mismatches (empty = the gate is
    open) and the paired test ids (k_i >= 1 under M) with the k_i = 0 test and train ids.
    """
    try:
        return _run_gate(sel, controls_text, trades_file_sha256, reg, select_sha256, robust_text, book)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as e:
        return [f"malformed frozen input: {type(e).__name__}: {e}"], {}


def _run_gate(sel, controls_text, trades_file_sha256, reg, select_sha256, robust_text, book) -> tuple[list[str], dict]:
    problems = []
    if not isinstance(sel, dict):
        raise TypeError("select json is not an object")
    split_min = int(datetime.fromisoformat(reg["split"]).replace(tzinfo=UTC).timestamp()) // 60
    optional = {"select_sha256": select_sha256, "book_digest": book}
    if robust_text is not None:
        optional["robust_sha256"] = hashlib.sha256(robust_text.encode()).hexdigest()
    for key, got in optional.items():
        if key in reg and got != reg[key]:
            problems.append(f"{key}: {got} != registered {reg[key]}")
    if "robust_sha256" in reg and robust_text is None:
        problems.append(f"robust_sha256: None != registered {reg['robust_sha256']}")
    if "robust_sha256" in reg and (sel.get("robust") or {}).get("sha256_all") != reg["robust_sha256"]:
        problems.append(f"robust sha256 (json): {(sel.get('robust') or {}).get('sha256_all')} != registered {reg['robust_sha256']}")
    checks = [
        ("freeze", sel.get("freeze"), reg["freeze"]),
        ("split", sel.get("split"), reg["split"]),
        ("trades file sha256", trades_file_sha256, reg["trades_file_sha256"]),
        ("trades rows sha256", sel.get("trades_sha256"), reg["trades_rows_sha256"]),
        ("controls sha256 (json)", sel.get("sha256_all"), reg["controls_sha256"]),
        ("controls sha256 (tsv)", hashlib.sha256(controls_text.encode()).hexdigest(), reg["controls_sha256"]),
        ("n_train (M)", sel.get("modes", {}).get("M", {}).get("train", {}).get("n"), reg["n_train"]),
        ("n_test (M)", sel.get("modes", {}).get("M", {}).get("test", {}).get("n"), reg["n_test"]),
    ]
    problems += [f"{name}: {got} != registered {want}" for name, got, want in checks if got != want]
    ids = {"train": set(), "test": set()}
    for tid, t0 in sel.get("covered_t0", []):
        ids["test" if _t0_minute(t0) >= split_min else "train"].add(int(tid))
    paired = {"train": set(), "test": set()}
    for line in controls_text.splitlines():
        f = line.split("\t")
        if len(f) >= 3 and f[0] == "M" and f[1] in paired:
            paired[f[1]].add(int(f[2]))
    k0 = sorted(ids["test"] - paired["test"])
    k0_train = sorted(ids["train"] - paired["train"])
    if len(paired["test"]) != reg["n_paired_test"]:
        problems.append(f"paired test trades: {len(paired['test'])} != registered {reg['n_paired_test']}")
    if "paired_test_ids" in reg and tuple(sorted(paired["test"])) != tuple(reg["paired_test_ids"]):
        problems.append(f"paired test ids: {sorted(paired['test'])} != registered {list(reg['paired_test_ids'])}")
    if tuple(k0) != tuple(reg["k0_test_ids"]):
        problems.append(f"k_i = 0 test ids: {k0} != registered {list(reg['k0_test_ids'])}")
    if "k0_train_ids" in reg and tuple(k0_train) != tuple(reg["k0_train_ids"]):
        problems.append(f"k_i = 0 train ids: {k0_train} != registered {list(reg['k0_train_ids'])}")
    for part in ("train", "test"):
        if not paired[part] <= ids[part]:
            problems.append(f"{part} control ids outside the covered {part} trades: {sorted(paired[part] - ids[part])}")
    return problems, {"paired_test_ids": sorted(paired["test"]), "k0_test_ids": k0, "k0_train_ids": k0_train}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--select", action="store_true", help="controls only, no factors")
    g.add_argument(
        "--run",
        action="store_true",
        help="registered single factor run (amendment 27.12 (7)): checks the frozen inputs (RUN_REG), then the factor stage",
    )
    g.add_argument(
        "--train-dry",
        action="store_true",
        help="data path of the factor stage on the train part only (critic review before --run): coverage, gaps, beta; no test number",
    )
    g.add_argument("--report-from-json", metavar="RUN_JSON", help="rebuild the report of a written run from its run_<freeze>.json")
    ap.add_argument("--day-range", help="--train-dry only: FROM:TO UTC days, cache warm-up chunk (data counters only)")
    ap.add_argument("--freeze", help="UTC day of the freeze (trades with t0 before its 00:00 UTC); default today")
    ap.add_argument("--split", help=f"UTC day of the train/test cut; default {SPLIT.date()} (amendment 26.12 (6), frozen)")
    ap.add_argument("--trades", help="trade table parquet (verify_savage_trades.py output); required for --select")
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    ap.add_argument("--book-dir", default=str(BOOK))
    ap.add_argument("--limit-days", type=int, default=0, help="smoke: only the last N NYSE days")
    a = ap.parse_args(argv)
    if a.day_range and not a.train_dry:
        ap.error("--day-range is for --train-dry only")
    if a.report_from_json:
        return a
    if not a.trades:
        ap.error(
            "--select/--run/--train-dry need --trades (e.g. ~/.cache/tradedesk-agents/savage_entry_factors/trades_<day>/savage_trades.parquet)"
        )
    return a


def run_registered(a: argparse.Namespace) -> int:
    """--run: open the gate of the registered single run (amendment 27.12 (7)), then the factor stage."""
    if a.split or a.limit_days:
        print("--run refuses: --split / --limit-days are not part of the registered run", file=sys.stderr)
        return 2
    problems, ids, frozen = open_gate(a)
    if problems:
        print("--run refuses: frozen inputs differ from the registration:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    log(
        f"gate open: N = {len(ids['paired_test_ids'])} paired test trades, k_i = 0 reported apart: test "
        f"{ids['k0_test_ids']}, train {ids['k0_train_ids']}"
    )
    # The factor stage takes the trade set only from covered_t0 of the frozen select json and the controls only from the
    # frozen TSV files; it never re-derives coverage (later folds add February ids to the item-3 coverage).
    return run_factor_stage(a, frozen)


# ---------------------------------------------------------------- factor stage (step 3 of amendment 27.12 (7))

ROBUST_CUTS = ("2026-11-03", "2026-11-16")  # robustness (д)
REPORT_DIR = Path(__file__).resolve().parents[1] / "docs" / "verification"
AGG_WINDOWS_PER_CALL = 40  # 40 one-hour windows = 40 h < the provider's 48 h per call
ROBUST_LABELS = {
    "a_C1": "(а) пробійна підвибірка проти C1",
    "b_C2_P": "(б) контроль C2, модель P",
    "b_C2_Q": "(б) контроль C2, модель Q",
    "v_live": "(в) лише угоди наживо (модель з навчання)",
    "g_K10": "(г) K = 10",
    "d_cut_2026-11-03": "(д) розріз 2026-11-03",
    "d_cut_2026-11-16": "(д) розріз 2026-11-16",
    "e_no_book": "(е) без факторів стакана P8–P12",
    "zh_t0cons": "(ж) консервативний t0",
    "z_dedup15": "(з) дедуплікація 15 хв",
    "i_gap15": "(и) відстань між контролями 15 хв",
    "top2_days": "без двох днів з найбільшою кількістю угод",
    "own_bucket": "(6б) лише контролі з власного кошика ET (описово)",
    "PQ_M": "P + Q3–Q5 під M (третинна)",
}


def parse_lists(*texts: str) -> dict[str, dict[int, dict]]:
    """Control lists (TSV lines mode, part, trade id, side, minute) -> mode -> trade id -> {part, side, minutes}."""
    out: dict[str, dict[int, dict]] = {}
    for text in texts:
        for line in text.splitlines():
            f = line.split("\t")
            if len(f) < 5:
                continue
            e = out.setdefault(f[0], {}).setdefault(int(f[2]), {"part": f[1], "side": int(f[3]), "minutes": []})
            if e["part"] != f[1] or e["side"] != int(f[3]):
                raise ValueError(f"trade {f[2]} has two parts or sides in list {f[0]}")
            e["minutes"].append(_iso_minute(f[4]))
    return out


def frozen_trades(sel: dict, rows: list[dict], lists: dict[str, dict[int, dict]], split_min: int) -> dict[int, dict]:
    """Trades of the run: only ``covered_t0`` of the frozen select json; side, live flag and the conservative t0 from
    the trade table (rows of ``load_trades``). A covered id absent from the table, or a t0 that differs, refuses."""
    by_id = {int(r["id"]): r for r in rows}
    out = {}
    for tid, t0s in sel["covered_t0"]:
        tid = int(tid)
        r = by_id.get(tid)
        if r is None:
            raise ValueError(f"covered trade {tid} is not in the trade table")
        t0 = _t0_minute(t0s)
        if sef.trade_t0(r["fill_ms"], r["entry_ms"]) != t0:
            raise ValueError(f"trade {tid}: t0 of the table differs from the frozen {t0s}")
        side = {"long": 1, "short": -1}.get(r["side"])
        if side is None:
            raise ValueError(f"trade {tid}: side {r['side']!r} is neither 'long' nor 'short'")
        for mode, lst in lists.items():
            if tid in lst and lst[tid]["side"] != side:
                raise ValueError(f"trade {tid}: side {side:+d} of the table differs from list {mode}")
        cons = lists.get("M_t0cons", {}).get(tid)
        out[tid] = {
            "t0": t0,
            "side": side,
            "part": "test" if t0 >= split_min else "train",
            "live": bool(r["live"]),
            "ann": r.get("ann"),
            "t0cons": sef.conservative_t0(r["entry_ms"], r["fill_ms"], int(r["prec"])) if cons else None,
        }
    return out


def needed_events(trades: dict[int, dict], lists: dict[str, dict[int, dict]]) -> dict[int, set[int]]:
    """Minute -> sides at which factors are needed: every trade t0 (and conservative t0) and every control minute."""
    ev: dict[int, set[int]] = {}
    for t in trades.values():
        ev.setdefault(t["t0"], set()).add(t["side"])
        if t["t0cons"] is not None:
            ev.setdefault(t["t0cons"], set()).add(t["side"])
    for lst in lists.values():
        for e in lst.values():
            for m in e["minutes"]:
                ev.setdefault(m, set()).add(e["side"])
    return ev


class BookStore:
    """Hour files of the spot-book fold, read on demand. Rows count from files of the current ``fold_version``; wall
    events only from files that are also free of ``missing`` / ``bad`` (as the coverage of ``--select``)."""

    def __init__(self, book_dir: Path, cutoff_min: int | None = None):
        self.dir, self.files, self.n_bad, self.cutoff = book_dir, {}, 0, cutoff_min

    def _hour(self, h: int) -> tuple[bool, dict[int, dict], list[dict]]:
        if h not in self.files:
            if self.cutoff is not None and h + 60 > self.cutoff:
                raise AssertionError(f"--train-dry would read the book hour {fmt_m(h)} at/after the cut")
            dt = sef.minute_dt(h)
            p = self.dir / str(dt.date()) / f"{dt.hour:02d}.json"
            ok, rows, walls = False, {}, []
            if p.exists():
                doc = json.loads(p.read_text())
                if doc.get("fold_version") == FOLD_VERSION:
                    rows = {int(r["ts"]) // 60: r for r in doc.get("rows") or []}
                    ok = not doc.get("missing") and not doc.get("bad")
                    walls = list(doc.get("walls") or []) if ok else []
            self.n_bad += not ok
            self.files[h] = (ok, rows, walls)
        return self.files[h]

    def inputs(self, m: int) -> tuple[dict[int, dict], list[dict] | None]:
        rows: dict[int, dict] = {}
        for h in sorted({x // 60 * 60 for x in range(m - 31, m)}):
            rows.update({k: v for k, v in self._hour(h)[1].items() if m - 31 <= k < m})
        walls: list[dict] | None = []
        for h in range((m - 30) // 60 * 60, m // 60 * 60 + 1, 60):
            ok, _, ws = self._hour(h)
            if not ok:
                walls = None
                break
            walls += ws  # type: ignore[operator]
        return rows, walls

    def drop_before(self, m: int) -> None:
        self.files = {h: v for h, v in self.files.items() if h >= m - 120}


async def k1m_full_day(rt, d: date, cache: Path) -> list[list[float]]:
    """1m USD-M BTCUSDT of a whole UTC day from the immutable Binance Vision archive (per-day JSON cache):
    rows [open_ms, open, high, low, close, base volume, quote volume]."""
    d_dir = cache / "k1m_full"
    d_dir.mkdir(parents=True, exist_ok=True)
    p = d_dir / f"{d}.json"
    rows = cached_day_rows(p)
    if rows is None:
        f = await rt.binance_vision.um_klines_daily("BTCUSDT", "1m", str(d))
        rows = [[int(r[0]), *map(float, r[1:7])] for r in f.data]
        p.write_text(json.dumps({"day": str(d), "complete": True, "source": "binance_vision daily", "rows": rows}))
    return rows


async def agg_windows(rt, market: str, minutes: list[int]) -> tuple[dict[int, dict | None], int]:
    """aggTrades of [m-60, m) per minute (None if the archive lacks a day of the window); calls of at most
    ``AGG_WINDOWS_PER_CALL`` windows, waiting while another process downloads. Returns (by minute, blocks downloaded)."""
    from tradedesk.core.errors import ProviderError

    out: dict[int, dict | None] = {}
    downloaded = 0
    for i in range(0, len(minutes), AGG_WINDOWS_PER_CALL):
        chunk = minutes[i : i + AGG_WINDOWS_PER_CALL]
        wins = [((m - 60) * 60_000, m * 60_000) for m in chunk]
        for attempt in range(40):
            try:
                f = await rt.binance_aggtrades.windows(market, "BTCUSDT", wins, skip_missing=True)
                break
            except ProviderError as e:
                if e.reason != "rate_limited" or attempt == 39:
                    raise
                log(f"aggTrades {market}: another process is downloading, waiting 30 s")
                await asyncio.sleep(30)
        for m, w in zip(chunk, f.data, strict=True):
            out[m] = None if w["missing"] else {c: w[c] for c in ("ts_ms", "price", "qty", "is_buyer_maker")}
        downloaded += f.data[0]["blocks_downloaded"] if f.data else 0
    return out, downloaded


async def collect_factors(
    rt, events: dict[int, set[int]], trades: dict[int, dict], cache: Path, book_dir: Path, cutoff_min: int | None = None
):
    """Factors of every (minute, side) of ``events``, one UTC day at a time (bars of the needed days, aggTrades windows
    and book files of that day only; nothing kept but the factor values). Also the price state z and the breakout flag
    (robustness (а)) of every trade, the 1m gaps of every archive day read (minutes short of 1440) and the share of
    'warm' fold rows per event minute. No value is printed here. ``cutoff_min`` (``--train-dry``): every read must end
    before this minute (a 00:00 UTC cut) - a 1m day, an aggTrades window or a book hour at/after it raises."""
    if cutoff_min is not None and events and max(events) >= cutoff_min:
        raise AssertionError("--train-dry: an event minute lies at/after the cut")
    cut_day = sef.minute_dt(cutoff_min).date() if cutoff_min is not None else None
    table: dict[tuple[int, int], dict] = {}
    by_day: dict[date, list[int]] = {}
    for m in events:
        by_day.setdefault(sef.minute_dt(m).date(), []).append(m)
    bars_days: dict[date, list[list[float]]] = {}
    book = BookStore(book_dir, cutoff_min)
    cov = {"k1m_days": 0, "k1m_gaps": {}, "agg_missing": Counter(), "agg_blocks_downloaded": 0, "warm_by_minute": {}}
    trade_at = {}
    for tid, t in trades.items():
        trade_at.setdefault(t["t0"], []).append(tid)
    t_start = time.time()
    for n_day, d in enumerate(sorted(by_day)):
        ms = sorted(by_day[d])
        first = sef.minute_dt(ms[0] - sef.RV_WIN_MIN - sef.RV_PRIOR_MIN - 2).date()
        need = [first + timedelta(days=i) for i in range((d - first).days + 1)]
        for x in need:
            if x not in bars_days:
                if cut_day is not None and x >= cut_day:
                    raise AssertionError(f"--train-dry would read the 1m day {x} at/after the cut")
                bars_days[x] = await k1m_full_day(rt, x, cache)
                cov["k1m_days"] += 1
                n_min = len({int(r[0]) // 60_000 for r in bars_days[x]})
                if n_min != 1440:
                    cov["k1m_gaps"][str(x)] = 1440 - n_min
        bars_days = {x: v for x, v in bars_days.items() if x >= first}
        close, high, low, qv = {}, {}, {}, {}
        for x in need:
            for r in bars_days[x]:
                k = int(r[0]) // 60_000
                high[k], low[k], close[k], qv[k] = r[2], r[3], r[4], r[6]
        bars = sef.Bars1m(close, high, low, qv)
        agg = {}
        if cutoff_min is not None and ms[-1] >= cutoff_min:  # windows [m-60, m) end at m
            raise AssertionError("--train-dry would read an aggTrades window at/after the cut")
        for market in ("um", "spot"):
            agg[market], dl = await agg_windows(rt, market, ms)
            cov["agg_blocks_downloaded"] += dl
            cov["agg_missing"][market] += sum(v is None for v in agg[market].values())
        for m in ms:
            rows, walls = book.inputs(m)
            cov["warm_by_minute"][m] = sef.warm_row_share(rows, m)
            for side in sorted(events[m]):
                table[(m, side)] = sef.entry_factors(m, side, bars, agg["um"][m], agg["spot"][m], rows, walls)
            for tid in trade_at.get(m, []):
                t = trades[tid]
                t["z"] = sef.price_state(close, m, t["side"])
                t["brk"] = any(sef.c1_situation(high, low, close, x) == t["side"] for x in range(m - 5, m + 1))
        del agg, close, high, low, qv, bars
        book.drop_before(ms[-1])
        if (n_day + 1) % 10 == 0 or n_day + 1 == len(by_day):
            log(f"factors: day {n_day + 1}/{len(by_day)} ({d}), events {len(table)}, {time.time() - t_start:.0f}s")
    cov["book_files_bad_or_absent"] = book.n_bad
    cov["days"] = len(by_day)
    return table, cov


def build_obs(trades: dict[int, dict], lst: dict[int, dict], table: dict, split_min: int, t0_key: str = "t0") -> dict[str, list[sef.Obs]]:
    """Rows of one control list per part: every trade of the list (part by its t0 vs ``split_min``) and its controls.
    Trades of the list without a t0 under ``t0_key`` are skipped."""
    out: dict[str, list[sef.Obs]] = {"train": [], "test": []}
    for tid in sorted(lst):
        t, e = trades[tid], lst[tid]
        t0 = t.get(t0_key)
        if t0 is None:
            continue
        part = "test" if t["t0"] >= split_min else "train"
        b0 = sef.bucket_of(t0)
        day = lambda m: sef.et_day_and_minute(m)[0]  # noqa: E731
        out[part].append(sef.Obs(tid, 1, t0, day(t0), table[(t0, t["side"])]))
        for m in e["minutes"]:
            out[part].append(sef.Obs(tid, 0, m, day(m), table[(m, e["side"])], own=sef.bucket_of(m) == b0))
    return out


class MainRowError(RuntimeError):
    """The main row of the registered run could not be computed: exit 2, write nothing."""


def warm_shares(obs: dict[str, list[sef.Obs]], warm: dict[int, float]) -> dict[str, float | None]:
    """Mean share of 'warm' fold rows over t0-31 .. t0-1, for trades and controls of each part (registration 27.12)."""
    out: dict[str, float | None] = {}
    for part, rows in obs.items():
        for y, who in ((1, "trades"), (0, "controls")):
            v = [warm[o.minute] for o in rows if o.y == y and o.minute in warm]
            out[f"{part}_{who}"] = float(np.mean(v)) if v else None
    return out


def _res(r: sef.AucResult) -> dict:
    return dataclasses.asdict(r)


def _safe(f):
    try:
        return f()
    except ValueError as e:
        return {"status": f"not computed: {e}"}


def coverage_table(obs: dict[str, list[sef.Obs]], names) -> dict:
    """Missing share of every factor for trades and controls per part (registered: reported, never filled)."""
    out = {}
    for part, rows in obs.items():
        for y, who in ((1, "trades"), (0, "controls")):
            rs = [o for o in rows if o.y == y]
            out[f"{part}_{who}"] = {"n": len(rs), **{n: sum(o.x.get(n) is None for o in rs) for n in names}}
    return out


def analyse(
    trades: dict[int, dict],
    lists: dict[str, dict[int, dict]],
    table: dict,
    *,
    split: date,
    freeze: date,
    power_fit_075: float,
    sd: tuple[float, float] | None = None,
    seed: int = sef.SEED,
    n_boot: int = sef.N_BOOT_RUN,
    warm: dict[int, float] | None = None,
) -> dict:
    """Every registered number of the run from the factor table (pure: no I/O). Main: model P fitted on train M,
    weighted AUC on the paired test rows with the day-block CI over the NYSE days split .. freeze - 1, verdict.
    A main row that cannot be computed (an error or no finite AUC) raises ``MainRowError``: nothing is written then
    (critic C 27.12, item 5: a code or data error must not read as the registered ◯)."""
    P = list(sef.P_NAMES)
    split_min = int(datetime(split.year, split.month, split.day, tzinfo=UTC).timestamp()) // 60
    days_test = nyse_days(split, freeze - timedelta(days=1))
    main = build_obs(trades, lists["M"], table, split_min)
    for part, rows in main.items():
        bad = {o.tid for o in rows if o.y == 1 and lists["M"][o.tid]["part"] != part}
        if bad:
            raise ValueError(f"trades {sorted(bad)} lie in another part than in the frozen list")
    res: dict = {"split": str(split), "freeze": str(freeze), "bootstrap_days": [str(days_test[0]), str(days_test[-1]), len(days_test)]}
    res["coverage"] = coverage_table(main, list(sef.P_NAMES) + list(sef.Q_NAMES))
    test_rows = sef.paired(sef.complete(main["test"], P))
    res["warm_share"] = warm_shares(main, warm) if warm is not None else None
    try:
        fit, r = sef.model_auc(main["train"], main["test"], P, days_test, seed, n_boot)
    except ValueError as e:
        raise MainRowError(f"main row not computed: {e}") from e
    if not np.isfinite(r.auc):
        raise MainRowError("main row not computed: no paired complete test rows")
    res["main"] = _res(r)
    res["model"] = {"names": P, "beta": fit.beta.tolist(), "train_trades": fit.n_trades, "train_controls": fit.n_controls}
    res["n_paired_test_complete"] = r.n_trades
    res["dropped_test_ids"] = sorted({o.tid for o in main["test"] if o.y == 1} - {o.tid for o in test_rows if o.y == 1})
    res["orphan_test_controls"] = sef.orphan_controls(test_rows)
    live_rows = sef.paired([o for o in test_rows if trades[o.tid]["live"]])
    live = sef.evaluate(sef.score(fit, live_rows), live_rows, days_test, seed, n_boot) if live_rows else sef.NAN_RESULT
    res["verdict"] = list(sef.gate_verdict(r.auc, r.lo, power_fit_075, live.auc))
    rob: dict = {"v_live": _res(live)}
    ob = sef.own_bucket(test_rows)
    rob["own_bucket"] = _res(sef.evaluate(sef.score(fit, ob), ob, days_test, seed, n_boot)) if ob else _res(sef.NAN_RESULT)
    top = sef.top_trade_days(test_rows)
    wd = sef.without_days(test_rows, top)
    rob["top2_days"] = {**_res(sef.evaluate(sef.score(fit, wd), wd, days_test, seed, n_boot)), "days": [str(x) for x in top]}

    def refit(obs, names=P, days=days_test):
        _, r2 = sef.model_auc(obs["train"], obs["test"], names, days, seed, n_boot)
        return _res(r2)

    brk = {tid: e for tid, e in lists.get("C1", {}).items() if trades[tid].get("brk")}
    rob["a_C1"] = _safe(lambda: refit(build_obs(trades, brk, table, split_min)))
    c2 = build_obs(trades, lists.get("C2", {}), table, split_min)
    rob["b_C2_P"] = _safe(lambda: refit(c2))
    rob["b_C2_Q"] = _safe(lambda: refit(c2, list(sef.Q_NAMES)))
    rob["g_K10"] = _safe(lambda: refit(build_obs(trades, lists.get("M_K10", {}), table, split_min)))
    for cut in ROBUST_CUTS:
        cd = date.fromisoformat(cut)
        cm = int(datetime(cd.year, cd.month, cd.day, tzinfo=UTC).timestamp()) // 60
        obs_d, dropped_d = sef.drop_cross_cut(build_obs(trades, lists["M"], table, cm), cd)
        rob[f"d_cut_{cut}"] = {
            **_safe(lambda obs_d=obs_d, cd=cd: refit(obs_d, P, nyse_days(cd, freeze - timedelta(days=1)))),
            "cross_cut_dropped": dropped_d,
        }
    rob["e_no_book"] = _safe(lambda: refit(main, [n for n in P if n not in sef.BOOK_P]))
    rob["zh_t0cons"] = _safe(lambda: refit(build_obs(trades, lists.get("M_t0cons", {}), table, split_min, "t0cons")))
    rob["z_dedup15"] = {
        "status": "not computed: no control list for the 15-min dedup was frozen before factors, and the factor stage never re-derives coverage or controls"
    }
    rob["i_gap15"] = _safe(lambda: refit(build_obs(trades, lists.get("M_gap15", {}), table, split_min)))
    rob["PQ_M"] = _safe(lambda: refit(main, P + list(sef.Q_UNDER_M)))
    res["robust"] = rob
    names_m = P + list(sef.Q_UNDER_M)
    res["single"] = {n: sef.single_factor(main["train"], main["test"], n) for n in names_m}
    res["single_C2"] = {n: sef.single_factor(c2["train"], c2["test"], n) for n in ("Q1", "Q2")}
    res["stable"] = [n for n in names_m if res["single"][n]["stable"]]
    res["false_stable_any"] = sef.false_stable_any(len(names_m))
    k0 = []
    for tid, t in sorted(trades.items()):
        if tid not in lists["M"]:
            z = t.get("z")
            zsd = None if z is None or sd is None else [z[0] / sd[0], z[1] / sd[1]]
            k0.append({"id": tid, "part": t["part"], "t0": fmt_m(t["t0"]), "side": t["side"], "z_sd": zsd})
    res["k0"] = k0
    res["z_rest_sd"] = {}
    for p in ("train", "test"):
        zz = [trades[tid]["z"] for tid in lists["M"] if trades[tid]["part"] == p and trades[tid].get("z") is not None]
        res["z_rest_sd"][p] = (
            None if not zz or sd is None else [float(np.mean([z[0] for z in zz])) / sd[0], float(np.mean([z[1] for z in zz])) / sd[1]]
        )
    res["live_test_trades"] = sum(1 for o in test_rows if o.y == 1 and trades[o.tid]["live"])
    res["announced"] = {p: sum(1 for t in trades.values() if t["part"] == p and t.get("ann")) for p in ("train", "test")}
    return res


def _f(x, nd: int = 3) -> str:
    return "—" if x is None or (isinstance(x, float) and not np.isfinite(x)) else f"{x:.{nd}f}"


def _row(label: str, r: dict) -> str:
    if "status" in r:
        return f"| {label} | — | — | — | — | {r['status']} |"
    return (
        f"| {label} | {r['n_trades']} / {r['n_controls']} | {_f(r['auc'])} | [{_f(r['lo'])}; {_f(r['hi'])}] | "
        f"{r['n_trade_days']} | {_f(r['dropped'], 4)} |"
    )


def write_report(res: dict, meta: dict) -> str:
    """Markdown report (Ukrainian) of the registered run from ``analyse`` output and run metadata; pure."""
    sym, why = res["verdict"]
    m = res.get("main", {})
    lines = [
        f"# Savage п. 4: єдиний прогін факторів (N = 32), {meta['run_day']}",
        "",
        "Картка: [IDEA-20261219-savage-system](../ideas/IDEA-20261219-savage-system.md), п. 4, «Реєстрація прогону 27.12». "
        f"Код `{meta['code']}`, команда: `{meta['command']}`.",
        "",
        "## Вердикт",
        "",
        f"**{sym}** — {why}. Ворота: AUC ≥ 0.65 і нижня межа 95 % CI > 0.55 (зважений AUC, контроль угоди i — вага 1/k_i, "
        f"блоковий бутстреп за {res['bootstrap_days'][2]} днями NYSE {res['bootstrap_days'][0]} … {res['bootstrap_days'][1]}, "
        f"{meta['n_boot']} повторень, зерно {meta['seed']}).",
        "",
        f"Зареєстрована потужність на фактичній структурі: пряма модель при AUC 0.70 — **{meta['power_direct_070']}** "
        "(а не 0.808 на 34 і не довідкові 0.790 з `mde_v3.txt`; тобто AUC ≈ 0.70 ворота пропускають лише в ≈ 2 / 3 випадків), "
        f"«з навчанням» при AUC 0.75 — **{meta['power_fit_075']}** "
        "(≥ 0.80, тож непроходження воріт читається як ✗ «AUC ≥ 0.75 відкинуто, 0.70 не виключено»).",
        "",
        "AUC стосується входів поза екстремальним ціновим станом: угоди з k_i = 0 до нього не входять (нижче). ✓ означав би "
        "«фактори розрізняють *опубліковані* угоди й контролі», з можливим відбором днів (контролі лежать > 60 хв від його угод).",
        "",
        "| Рядок | угоди / контролі | AUC | 95 % CI | днів з угодами | частка відкинутих повторень |",
        "|---|---|---|---|---|---|",
        _row("**Основний: модель P, контроль M**", m) if m else "| основний | — | — | — | — | — |",
    ]
    for key, label in ROBUST_LABELS.items():
        if key in res.get("robust", {}):
            lines.append(_row(label, res["robust"][key]))
    lines += [
        "",
        f"Фактичне n парних угод перевірки з повними факторами: **{res.get('n_paired_test_complete', '—')}** з 32"
        + (f"; випали через відсутній фактор (без заміни): {res['dropped_test_ids']}" if res.get("dropped_test_ids") else "")
        + f". Контролів перевірки, чия угода випала, але які лишились в AUC (правило `paired`): {res.get('orphan_test_controls', '—')}. "
        f"Угод наживо в перевірці (рядок (в)): {res.get('live_test_trades', '—')}. Без двох днів: "
        f"{', '.join(res.get('robust', {}).get('top2_days', {}).get('days', []))}.",
        "",
        "Рядки (д) (правка 27.12 (8), правило зафіксовано до будь-якого значення фактора): після переділу угод за новим "
        "розрізом відкинуто контролі перевірки з ET-днем раніше розрізу і контролі навчання з ET-днем не раніше розрізу, ваги "
        "1/k_i — після цього; відкинуто (навчання / перевірка): "
        + "; ".join(
            f"{cut}: {d.get('train', '—')} / {d.get('test', '—')}"
            for cut in ROBUST_CUTS
            for d in [res.get("robust", {}).get(f"d_cut_{cut}", {}).get("cross_cut_dropped", {})]
        )
        + ".",
        "",
        "Рядок (6б) описовий, без воріт: запасне правило сусідніх кошиків вжито для 20 / 34 = 59 % угод перевірки проти "
        "4 / 72 = 6 % навчання, тож розбіжність (6б) з основним AUC могла б указувати на фактор з добовою сезонністю: "
        + _own_bucket_comment(m, res.get("robust", {}).get("own_bucket", {})),
        "",
        "## Угоди з k_i = 0 (правка 26.12 (6), п. (6а))",
        "",
        "| id | частина | t0 UTC | бік | d·r15, SD | d·r60, SD |",
        "|---|---|---|---|---|---|",
    ]
    for k in res.get("k0", []):
        z = k.get("z_sd") or [None, None]
        lines.append(f"| {k['id']} | {k['part']} | {k['t0']} | {k['side']:+d} | {_f(z[0], 2)} | {_f(z[1], 2)} |")
    zr = res.get("z_rest_sd", {})
    lines += [
        "",
        "Решта угод (з контролями), середнє: "
        + "; ".join(
            f"{p} d·r15 {_f((zr.get(p) or [None])[0], 2)}, d·r60 {_f((zr.get(p) or [None, None])[1], 2)} SD" for p in ("train", "test")
        ),
        "",
        "## Однофакторні AUC (дослідницьке, без воріт)",
        "",
        "Орієнтація з навчання; «стабільний» = ≥ 0.58 на навчанні і ≥ 0.55 на перевірці в тому ж напрямку. Q1 / Q2 під M "
        "не оцінюються (збалансовані відбором), лише під C2.",
        "",
        "| фактор | n навч. / перев. | AUC навч. | AUC перев. | орієнт. навч. | орієнт. перев. | стабільний |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, s in list(res.get("single", {}).items()) + [(f"{k} (C2)", v) for k, v in res.get("single_C2", {}).items()]:
        lines.append(
            f"| {name} | {s['n_train']} / {s['n_test']} | {_f(s['auc_train'])} | {_f(s['auc_test'])} | "
            f"{_f(s['oriented_train'])} | {_f(s['oriented_test'])} | {'так' if s['stable'] else 'ні'} |"
        )
    p5 = res.get("single", {}).get("P5", {})
    lines += [
        "",
        f"P5 (обсяг, фактор рівня дня) однофакторно на перевірці: AUC {_f(p5.get('auc_test'))} (орієнтований {_f(p5.get('oriented_test'))}) "
        f"проти AUC моделі {_f(m.get('auc'))}.",
        "",
        f"Стабільні: {', '.join(res.get('stable', [])) or 'немає'}. Імовірність, що бодай один з "
        f"{len(res.get('single', {}))} факторів «стабільний» випадково (H0, 0.8 % на фактор): {_f(res.get('false_stable_any'), 2)}. "
        "Фактори, відібрані з участю перевірки, п. 5 на тому ж періоді не перевіряє.",
        "",
        "## Покриття факторів (відсутні значення, без заміни)",
        "",
        "| група | n | " + " | ".join(list(sef.P_NAMES) + list(sef.Q_NAMES)) + " |",
        "|---|---|" + "---|" * (len(sef.P_NAMES) + len(sef.Q_NAMES)),
    ]
    for g, c in res.get("coverage", {}).items():
        lines.append(f"| {g} | {c['n']} | " + " | ".join(str(c[n]) for n in list(sef.P_NAMES) + list(sef.Q_NAMES)) + " |")
    dc = meta.get("data", {})
    gaps = dc.get("k1m_gaps") or {}
    ws = res.get("warm_share") or {}
    lines += [
        "",
        f"Дані: днів з подіями {dc.get('days')}, денних архівів 1m {dc.get('k1m_days')}, з них з пропусками хвилин "
        f"{len(gaps)}"
        + (f" ({', '.join(f'{d}: −{n}' for d, n in sorted(gaps.items()))})" if gaps else "")
        + ", вікон aggTrades без дня в архіві "
        f"{dict(dc.get('agg_missing', {}))}, блоків aggTrades завантажено {dc.get('agg_blocks_downloaded')}, годинних файлів "
        f"стакана відсутніх або з `missing`/`bad` {dc.get('book_files_bad_or_absent')}.",
        "",
        "Частка рядків згортки з джерела 'warm' (глибина там — нижня межа) у хвилинах t0−31 … t0−1, контроль M: "
        + "; ".join(f"{g} {_pct(ws.get(g))}" for g in ("train_trades", "train_controls", "test_trades", "test_controls"))
        + ".",
        "",
        "## Застереження",
        "",
        "- P12 бачить лише стіни `withdrawn` (зняті далі ніж 10 б.п. від mid), що прожили ≥ 5 с; зняті біля ціни (`pulled_near`) не входять.",
        "- Перцентильний CI за ≈ 20 днями з угодами злегка занижує покриття.",
        "- (з) не обчислено: список контролів для дедуплікації 15 хв до факторів не заморожено, а етап факторів покриття й контролі наново не виводить.",
        "- (д) переділяє заморожені угоди M на рівні угоди; контролі вибиралися в старих частинах, тож ті, що опинились по інший бік "
        "нового розрізу, відкинуто (правка 27.12 (8)), а контролі пересунутих угод лишаються з їхніх старих кошиків.",
        "- (е) рахується не на всіх угодах, як писала картка, а лише на угодах з покриттям стакана: для угод без згортки "
        "контролів не заморожено (правка 27.12 (8)).",
        f"- Угод «оголошено до руху» (навчання / перевірка): {res.get('announced')} — для AUC замало, лише описово.",
        "- Коефіцієнти β для P1/P2/P4 і для P8/P9 не тлумачаться окремо: P4 = P2 − P1 (лінійна залежність), "
        "значущі лише прогноз моделі й AUC.",
        "- Асиметрія 'warm' (частка рядків згортки з джерела 'warm' у угод і контролів, див. вище; на навчанні ≈ 35 % у угод проти "
        "≈ 42 % у контролів) може зміщувати P8–P12; читати разом із рядком (е).",
        "- Прогін єдиний: другого погляду нема, повтор — лише за правилом повтору (помилка коду, підтверджена критиком). "
        "Перезапуск після падіння до запису результату (жодне значення не надруковано) повтором не є (правка 27.12 (8)).",
        "",
        "## Сирий вивід",
        "",
        "```",
        *meta.get("raw", []),
        "```",
        "",
    ]
    return "\n".join(lines)


def _own_bucket_comment(m: dict, ob: dict) -> str:
    if not m or "auc" not in m or "auc" not in ob or not np.isfinite(ob["auc"]) or not np.isfinite(m["auc"]):
        return "рядок не обчислено."
    d = ob["auc"] - m["auc"]
    both = (
        f"AUC (6б) {_f(ob['auc'])} [{_f(ob.get('lo'))}; {_f(ob.get('hi'))}] проти основного {_f(m['auc'])} "
        f"[{_f(m.get('lo'))}; {_f(m.get('hi'))}] (Δ {d:+.3f}): "
    )
    if abs(d) < 0.03:
        return both + "Δ у межах шуму; сезонність не виключено (CI обох рядків широкі, рядки перекриваються)."
    return both + (
        "без сусідніх кошиків розрізнення слабше; частина основного AUC може йти від часу доби (читати разом із CI обох рядків)."
        if d < 0
        else "без сусідніх кошиків розрізнення не слабше; сезонність не виключено."
    )


def _pct(x) -> str:
    return "—" if x is None else f"{x:.1%}"


def run_factor_stage(a: argparse.Namespace, frozen: dict) -> int:
    """I/O of the registered run after the gate: frozen trades and lists, factors from the archives and the fold,
    ``analyse``, then the JSON in the cache and the report in docs/verification (neither is ever overwritten)."""
    t_start = time.time()
    if git_head().endswith("+dirty"):
        print("--run refuses: item-4 code differs from HEAD (commit it first; the run records the commit)", file=sys.stderr)
        return 2
    cache = Path(a.cache_dir).expanduser()
    freeze, split = date.fromisoformat(RUN_REG["freeze"]), date.fromisoformat(RUN_REG["split"])
    run_day = datetime.now(UTC).date()
    out_json = cache / f"run_{freeze}.json"
    report = REPORT_DIR / f"{run_day}-savage-entry-factors-run.md"
    for p in (out_json, report):
        if p.exists():
            print(
                f"--run refuses: {p} exists (the run is single; a repeat needs a critic-confirmed code bug). A JSON without"
                f" its report: --report-from-json {out_json}",
                file=sys.stderr,
            )
            return 2
    split_min = int(datetime(split.year, split.month, split.day, tzinfo=UTC).timestamp()) // 60
    lists = parse_lists(frozen["controls"], frozen["robust"])
    rows, _ = load_trades(Path(a.trades).expanduser())
    trades = frozen_trades(frozen["sel"], rows, lists, split_min)
    for mode, lst in lists.items():
        if set(lst) - set(trades):
            print(f"--run refuses: list {mode} has trades outside covered_t0: {sorted(set(lst) - set(trades))}", file=sys.stderr)
            return 2
    events = needed_events(trades, lists)
    log(
        f"factor stage: {len(trades)} trades, lists {sorted(lists)}, {len(events)} minutes, {sum(len(s) for s in events.values())} (minute, side)"
    )

    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    book_dir = Path(a.book_dir).expanduser()

    async def go():
        try:
            return await collect_factors(rt, events, trades, cache, book_dir)
        finally:
            await rt.aclose()

    table, data_cov = asyncio.run(go())
    warm = data_cov.pop("warm_by_minute")
    sd = tuple(frozen["sel"]["sd"])
    try:
        res = analyse(trades, lists, table, split=split, freeze=freeze, power_fit_075=RUN_REG["power_fit_075"], sd=sd, warm=warm)  # type: ignore[arg-type]
    except MainRowError as e:
        print(f"--run stops, nothing written (not a registered ◯): {e}", file=sys.stderr)
        return 2
    meta = {
        "run_day": str(run_day),
        "code": git_head(),
        "command": "uv run python scripts/verify_savage_entry_factors.py --run --freeze 2026-12-27 --trades "
        "~/.cache/tradedesk-agents/savage_entry_factors/trades_2026-12-27/savage_trades.parquet --cache-dir "
        "~/.cache/tradedesk-agents/savage_entry_factors",
        "n_boot": sef.N_BOOT_RUN,
        "seed": sef.SEED,
        "power_direct_070": RUN_REG["power_direct_070"],
        "power_fit_075": RUN_REG["power_fit_075"],
        "data": {**data_cov, "agg_missing": dict(data_cov["agg_missing"])},
    }
    summary = [f"verdict {res['verdict'][0]} {res['verdict'][1]}"]
    if "auc" in res.get("main", {}):
        mm = res["main"]
        summary.append(f"main: AUC {mm['auc']:.3f} CI [{mm['lo']:.3f}; {mm['hi']:.3f}] n {mm['n_trades']} / {mm['n_controls']}")
    for key, r in res.get("robust", {}).items():
        summary.append(
            f"{key}: " + (r["status"] if "status" in r else f"AUC {_f(r['auc'])} CI [{_f(r['lo'])}; {_f(r['hi'])}] n {r['n_trades']}")
        )
    meta["raw"] = summary
    meta["report_path"] = str(report.relative_to(REPORT_DIR.parents[1]))
    finish_run(res, meta, trades, table, out_json, report)
    for ln in summary:
        print(ln)
    log(f"wrote {out_json} and {report}; {time.time() - t_start:.0f}s")
    return 0


def _atomic_write(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


def finish_run(res: dict, meta: dict, trades: dict, table: dict, out_json: Path, report: Path) -> str:
    """Write the run (critic C 27.12, blocker 3): the report text is built first (an exception there writes nothing),
    then the JSON (with the report text inside) and the report, each via a temp name + ``os.replace``. A process killed
    between the two leaves the JSON only; ``--report-from-json`` then restores the report byte for byte."""
    # the report is built from the JSON form of res / meta, so --report-from-json sees exactly the same input
    res_j, meta_j = json.loads(json.dumps(_jsonable(res))), json.loads(json.dumps(_jsonable(meta)))
    text = write_report(res_j, meta_j)
    table_out = [[mi, side, f] for (mi, side), f in sorted(table.items())]
    doc = {"meta": meta_j, "result": res_j, "trades": _jsonable(trades), "factors": _jsonable(table_out), "report_text": text}
    body = json.dumps(doc)
    _atomic_write(out_json, body)
    _atomic_write(report, text)
    return text


def _jsonable(x):
    """Plain JSON types (numpy scalars -> Python, tuples -> lists, dates -> ISO, keys -> str); anything else raises
    in json.dumps before a file is written."""
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_jsonable(v) for v in x]
    if isinstance(x, np.ndarray):
        return _jsonable(x.tolist())
    if isinstance(x, np.generic):
        return x.item()
    if isinstance(x, date):
        return x.isoformat()
    return x


def report_from_json(path: Path, report: Path | None = None) -> int:
    """--report-from-json: rebuild the report of a written run from its JSON with the same ``write_report``; it must
    equal the stored text byte for byte (else the code changed after the run: refuse). Writes the report only if it
    is absent (no overwrite)."""
    doc = json.loads(path.read_text())
    text = write_report(doc["result"], doc["meta"])
    if text != doc.get("report_text"):
        print("--report-from-json refuses: the rebuilt report differs from the stored text (code changed after the run)", file=sys.stderr)
        return 2
    report = report or REPORT_DIR.parents[1] / doc["meta"]["report_path"]
    if report.exists():
        print(
            f"{report} exists and matches nothing to do"
            if report.read_text() == text
            else f"{report} exists and differs: refusing to overwrite"
        )
        return 0 if report.read_text() == text else 2
    _atomic_write(report, text)
    log(f"report restored from {path}: {report}")
    return 0


def train_part(trades: dict[int, dict], lists: dict[str, dict[int, dict]], split_min: int):
    """Trades with t0 before the cut and the train entries of every list; a list entry whose part disagrees with the
    trade's part, or any event minute at/after the cut, raises (checked before any download)."""
    tr = {tid: t for tid, t in trades.items() if t["t0"] < split_min}
    ls = {mode: {tid: e for tid, e in lst.items() if e["part"] == "train"} for mode, lst in lists.items()}
    for mode, lst in ls.items():
        if set(lst) - set(tr):
            raise AssertionError(f"list {mode}: train entries of trades at/after the cut {sorted(set(lst) - set(tr))}")
    ev = needed_events(tr, ls)
    if ev and max(ev) >= split_min:
        raise AssertionError("--train-dry: an event minute lies at/after the cut")
    return tr, ls, ev


def run_train_dry(a: argparse.Namespace) -> int:
    """--train-dry (critic C 27.12, blocker 2): the data path of the factor stage on the train part only. Same gate as
    ``--run``; events only before the cut (asserted before any download, and every read is checked against the cut in
    ``collect_factors``); prints per-factor coverage of trades and controls of every list, 1m gaps by day, aggTrades
    missing windows, the 'warm' share and bad book files, then fits model P on train M (beta and n only). No test-part
    number and no AUC. ``--day-range FROM:TO`` only warms the caches for those UTC days (data counters only)."""
    if a.split or a.limit_days:
        print("--train-dry refuses: --split / --limit-days are not part of the registered run", file=sys.stderr)
        return 2
    problems, _, frozen = open_gate(a)
    if problems:
        print("--train-dry refuses: frozen inputs differ from the registration:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    cache = Path(a.cache_dir).expanduser()
    freeze, split = RUN_REG["freeze"], date.fromisoformat(RUN_REG["split"])
    split_min = int(datetime(split.year, split.month, split.day, tzinfo=UTC).timestamp()) // 60
    lists_all = parse_lists(frozen["controls"], frozen["robust"])
    rows, _ = load_trades(Path(a.trades).expanduser())
    trades, lists, events = train_part(frozen_trades(frozen["sel"], rows, lists_all, split_min), lists_all, split_min)
    partial = bool(a.day_range)
    if partial:
        d0, d1 = (date.fromisoformat(x) for x in a.day_range.split(":"))
        events = {m: s for m, s in events.items() if d0 <= sef.minute_dt(m).date() <= d1}
    n_days = len({sef.minute_dt(m).date() for m in events})
    log(
        f"train-dry: {len(trades)} train trades, {len(events)} minutes on {n_days} UTC days, last {fmt_m(max(events)) if events else '—'} < cut {split}"
    )
    if not events:
        return 0

    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    book_dir = Path(a.book_dir).expanduser()

    async def go():
        try:
            return await collect_factors(rt, events, trades, cache, book_dir, cutoff_min=split_min)
        finally:
            await rt.aclose()

    t_start = time.time()
    table, cov = asyncio.run(go())
    warm = cov.pop("warm_by_minute")
    out = [
        f"train-dry {'PARTIAL ' + a.day_range if partial else 'full'}: {n_days} days, {time.time() - t_start:.0f}s, rss {rss_mb():.0f} MB",
        f"1m archive days {cov['k1m_days']}, days with missing minutes {len(cov['k1m_gaps'])}: {cov['k1m_gaps']}",
        f"aggTrades windows without an archive day {dict(cov['agg_missing'])}, blocks downloaded {cov['agg_blocks_downloaded']}",
        f"book hour files absent or with missing/bad {cov['book_files_bad_or_absent']}",
    ]
    doc: dict = {"partial": partial, "data": {**cov, "agg_missing": dict(cov["agg_missing"])}}
    if not partial:
        names = list(sef.P_NAMES) + list(sef.Q_NAMES)
        out.append("missing values per factor (train; registered: reported, never filled): " + " ".join(names))
        doc["coverage"] = {}
        for mode in sorted(lists):
            obs = build_obs(trades, lists[mode], table, split_min, "t0cons" if mode == "M_t0cons" else "t0")
            if obs["test"]:
                raise AssertionError(f"list {mode}: test rows in --train-dry")
            c = coverage_table({"train": obs["train"]}, names)
            doc["coverage"][mode] = c
            n_cp = len(sef.paired(sef.complete(obs["train"], list(sef.P_NAMES))))
            for g, v in c.items():
                out.append(f"  {mode:8s} {g:15s} n {v['n']:4d}: " + " ".join(str(v[n]) for n in names))
            out.append(f"  {mode:8s} rows complete on P and paired: {n_cp}")
        main = build_obs(trades, lists["M"], table, split_min)
        # degeneracy check on pooled train M rows (trades and controls together, no comparison between them)
        spread = []
        for n in names:
            v = np.array([o.x[n] for o in main["train"] if o.x.get(n) is not None], dtype=float)
            spread.append(f"{n} sd {np.std(v):.3g} zero {np.mean(v == 0):.0%}" if len(v) else f"{n} —")
        out.append("spread of pooled train M rows (degeneracy check): " + "; ".join(spread))
        ws = warm_shares({"train": main["train"]}, warm)
        out.append(f"'warm' fold rows t0-31 .. t0-1, M: trades {_pct(ws['train_trades'])}, controls {_pct(ws['train_controls'])}")
        k0 = sorted(set(trades) - set(lists["M"]))
        out.append(f"train trades without M controls (k_i = 0): {k0}")
        fit = sef.fit_model(sef.paired(sef.complete(main["train"], list(sef.P_NAMES))), list(sef.P_NAMES))
        out.append(f"model P on train M: {fit.n_trades} trades / {fit.n_controls} controls; beta (standardised) "
                   + " ".join(f"{n} {b:+.3f}" for n, b in zip(("const", *fit.names), fit.beta, strict=True)))  # fmt: skip
        doc.update({"warm_share": ws, "k0_train": k0, "beta": dict(zip(("const", *fit.names), fit.beta.tolist(), strict=True))})
        doc["factors"] = [[mi, side, f] for (mi, side), f in sorted(table.items())]
    for ln in out:
        print(ln)
    tag = f"_{a.day_range.replace(':', '_')}" if partial else ""
    _atomic_write(cache / f"train_dry_{freeze}{tag}.txt", "\n".join(out) + "\n")
    _atomic_write(cache / f"train_dry_{freeze}{tag}.json", json.dumps(_jsonable(doc)))
    log(f"wrote {cache / f'train_dry_{freeze}{tag}.txt'}")
    return 0


def open_gate(a: argparse.Namespace) -> tuple[list[str], dict, dict]:
    """Read the frozen files of the registered run and check them with ``run_gate`` (also used by
    ``scripts/savage_entry_power.py``). Returns (mismatches, ids, {"sel": json, "controls": tsv text})."""
    freeze = a.freeze or RUN_REG["freeze"]
    cache = Path(a.cache_dir).expanduser()
    sel_p, ctl_p, rob_p = (cache / f"{n}_{freeze}.{x}" for n, x in (("select", "json"), ("controls", "tsv"), ("controls_robust", "tsv")))
    tr_p = Path(a.trades).expanduser()
    missing = [str(p) for p in (sel_p, ctl_p, rob_p, tr_p) if not p.exists()]
    if missing:
        return [f"missing {missing}"], {}, {}
    sel_bytes = sel_p.read_bytes()
    try:
        sel = json.loads(sel_bytes)
        ctl, rob = ctl_p.read_text(), rob_p.read_text()
    except (ValueError, UnicodeDecodeError) as e:
        return [f"malformed frozen input: {type(e).__name__}: {e}"], {}, {}
    try:
        book, n_files = book_digest(Path(a.book_dir).expanduser(), gate_days(sel, ctl, rob))
    except (ValueError, TypeError, AttributeError, IndexError, OSError) as e:
        return [f"malformed frozen input (book days): {type(e).__name__}: {e}"], {}, {}
    log(f"book digest {book} over {n_files} files")
    problems, ids = run_gate(
        sel,
        ctl,
        hashlib.sha256(tr_p.read_bytes()).hexdigest(),
        select_sha256=hashlib.sha256(sel_bytes).hexdigest(),
        robust_text=rob,
        book=book,
    )
    return problems, ids, {"sel": sel, "controls": ctl, "robust": rob}


def main() -> int:
    a = parse_args()
    if a.run:
        return run_registered(a)
    if a.train_dry:
        return run_train_dry(a)
    if a.report_from_json:
        return report_from_json(Path(a.report_from_json).expanduser())
    return run_select(a)


if __name__ == "__main__":
    raise SystemExit(main())
