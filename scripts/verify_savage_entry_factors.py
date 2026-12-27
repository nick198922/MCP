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
control days, ``--book-dir``) and refuses on any mismatch or malformed input; the factor stage itself is not implemented
yet (step 3), so no factor or AUC is computed. The factor stage takes the trades only from ``covered_t0`` of the frozen
JSON and the controls only from the frozen TSV files; it never re-derives coverage. Power on the frozen structure:
``scripts/savage_entry_power.py``.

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
        help="registered factor run (amendment 27.12 (7)): checks the frozen inputs (RUN_REG); factor stage not implemented yet",
    )
    ap.add_argument("--freeze", help="UTC day of the freeze (trades with t0 before its 00:00 UTC); default today")
    ap.add_argument("--split", help=f"UTC day of the train/test cut; default {SPLIT.date()} (amendment 26.12 (6), frozen)")
    ap.add_argument("--trades", help="trade table parquet (verify_savage_trades.py output); required for --select")
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    ap.add_argument("--book-dir", default=str(BOOK))
    ap.add_argument("--limit-days", type=int, default=0, help="smoke: only the last N NYSE days")
    a = ap.parse_args(argv)
    if not a.trades:
        ap.error("--select/--run need --trades (e.g. ~/.cache/tradedesk-agents/savage_entry_factors/trades_<day>/savage_trades.parquet)")
    return a


def run_registered(a: argparse.Namespace) -> int:
    """--run: open the gate of the registered single run (amendment 27.12 (7)); the factor stage is step 3."""
    if a.split or a.limit_days:
        print("--run refuses: --split / --limit-days are not part of the registered run", file=sys.stderr)
        return 2
    problems, ids, _ = open_gate(a)
    if problems:
        print("--run refuses: frozen inputs differ from the registration:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    log(
        f"gate open: N = {len(ids['paired_test_ids'])} paired test trades, k_i = 0 reported apart: test "
        f"{ids['k0_test_ids']}, train {ids['k0_train_ids']}"
    )
    # The factor stage (step 3) takes the trade set only from covered_t0 of the frozen select json and the controls only
    # from the frozen TSV files; it never re-derives coverage (later folds add February ids to the item-3 coverage).
    print("--run: factor stage not implemented yet (step 3 of amendment 27.12 (7)); no factor computed", file=sys.stderr)
    return 2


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
    return problems, ids, {"sel": sel, "controls": ctl}


def main() -> int:
    a = parse_args()
    if a.run:
        return run_registered(a)
    return run_select(a)


if __name__ == "__main__":
    raise SystemExit(main())
