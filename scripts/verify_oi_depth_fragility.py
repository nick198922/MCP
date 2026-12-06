"""OI-to-depth fragility (IDEA-20261206-oi-depth-fragility): does F = ln(OI_USD / book depth +-1 %) at the end of a UTC
day predict the size of the next day's move beyond HAR-RV, turnover, OI / turnover and depth / turnover?

Pre-registration: the card's section "Попередня реєстрація". No keys, no orders. Network only through
``rt.binance_vision`` (``core.http.Http``). Inputs reused from earlier studies (never modified here):
  --depth-dir  scripts/verify_market_makers_depth.py cache: universe.json (point-in-time top-200 by the 30 days before
               each month) and depth/<SYM>/<YYYY-MM>.json (daily bookDepth features: n_snap, d1 mean, d1_med, ...)
  --data-dir   scripts/verify_funding_crowding.py cache: k1d/<SYM>/<YYYY-MM>.json daily klines (to 2026-09)
Own cache (--cache-dir): listing/<SYM>.json (dates with a metrics zip), metrics/<SYM>/<YYYY-MM-DD>.json (daily OI
summary, ``analytics.oi_depth_fragility.oi_day_summary``; null = the archive has no file).

Stages:
  uv run python scripts/verify_oi_depth_fragility.py count --out ~/.cache/tradedesk-agents/oi_depth_fragility/count.log
      step 0: coverage (universe x depth x metrics listing x klines), a timed sample of metrics files (row gaps, units),
      SE / MDE of the registered statistic from placebo scores (outcome y only, no F, no OI)
  uv run python scripts/verify_oi_depth_fragility.py fetch --out .../fetch.log      (all joint member-days, ~hours)
The registered test (stage ``report``) is added in the next step, after the registration is committed.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_liquidation_flush as vlf  # noqa: E402  (per-file JSON Fetcher)

from tradedesk.analytics.oi_depth_fragility import DAY_MS, day_features, newey_west_se, oi_day_summary, residualize  # noqa: E402
from tradedesk.analytics.per_asset import mde  # noqa: E402

CACHE = Path("~/.cache/tradedesk-agents/oi_depth_fragility").expanduser()
DEPTH = Path("~/.cache/tradedesk-agents/market_makers_depth").expanduser()
DATA = Path("~/.cache/tradedesk-agents/funding_crowding").expanduser()
D0 = datetime(2022, 11, 1, tzinfo=UTC)
D_END = datetime(2026, 10, 1, tzinfo=UTC)  # klines and depth end 2026-09-30
FIRST_DAY, LAST_DAY = "2023-01-01", "2026-09-29"  # signal days (t+1 inside the klines)
MIN_SNAP = 1440  # >= 12 h of 30-s snapshots
MIN_MEMBERS = 50  # a date counts with >= 50 joint members (>= 10 per quintile)
SEED = 20261206
N_DRAWS = 200
NW_LAG = 10
OUT: dict[str, Any] = {"fh": None}
_DATE = re.compile(r"-metrics-(\d{4}-\d{2}-\d{2})\.zip$")


def emit(line: str = "") -> None:
    print(line, flush=True)
    if OUT["fh"] is not None:
        OUT["fh"].write(line + "\n")
        OUT["fh"].flush()


def day_list() -> list[str]:
    n = (D_END - D0).days
    return [cmn.ymd_ms(int(D0.timestamp() * 1000) + i * DAY_MS) for i in range(n)]


class Joint:
    """Member-days of the point-in-time top-200 with a valid depth day (n_snap >= MIN_SNAP, d1_med > 0), klines and
    controls; ``listed`` adds the metrics listing when it is cached."""

    def __init__(self, depth_dir: Path, data_dir: Path, cache: Path) -> None:
        t0 = time.time()
        self.uni: dict[str, list[str]] = cmn.read_json(depth_dir / "universe.json")
        self.syms = sorted({s for v in self.uni.values() for s in v})
        self.days = day_list()
        self.di = {d: i for i, d in enumerate(self.days)}
        S, N = len(self.syms), len(self.days)
        self.member = np.zeros((S, N), dtype=bool)
        for mo, mem in self.uni.items():
            js = [self.di[d] for d in self.days if d.startswith(mo)]
            for s in mem:
                self.member[self.syms.index(s), js[0] : js[-1] + 1] = True
        self.depth_file = np.zeros((S, N), dtype=bool)
        self.depth_ok = np.zeros((S, N), dtype=bool)
        self.d1med = np.full((S, N), np.nan)
        self.feat = {k: np.full((S, N), np.nan) for k in ("lrv1", "lrv7", "lrv30", "lturn", "y1", "y3")}
        self.listed = np.zeros((S, N), dtype=bool)
        self.has_listing = np.zeros(S, dtype=bool)
        for si, s in enumerate(self.syms):
            dd = depth_dir / "depth" / s
            for p in sorted(dd.glob("*.json")) if dd.exists() else []:
                for d, f in cmn.read_json(p).items():
                    j = self.di.get(d)
                    if j is None or f is None:
                        continue
                    self.depth_file[si, j] = True
                    if f.get("n_snap", 0) >= MIN_SNAP and (f.get("d1_med") or 0) > 0:
                        self.depth_ok[si, j] = True
                        self.d1med[si, j] = f["d1_med"]
            h, lo, c, q = (np.full(N, np.nan) for _ in range(4))
            kd = data_dir / "k1d" / s
            for p in sorted(kd.glob("*.json")) if kd.exists() else []:
                for r in cmn.read_json(p) or []:
                    j = self.di.get(cmn.ymd_ms(int(r[0])))
                    if j is not None:
                        h[j], lo[j], c[j], q[j] = r[2], r[3], r[4], r[6] if len(r) > 6 else r[5]
            for j in np.flatnonzero(self.member[si] & self.depth_ok[si]):
                f = day_features(h, lo, c, q, int(j))
                for k in self.feat:
                    self.feat[k][si, j] = f[k]
            lp = cache / "listing" / f"{s}.json"
            if lp.exists():
                self.has_listing[si] = True
                for d in cmn.read_json(lp) or []:
                    j = self.di.get(d)
                    if j is not None:
                        self.listed[si, j] = True
        sig = np.array([FIRST_DAY <= d <= LAST_DAY for d in self.days])
        ctl_ok = np.all([np.isfinite(self.feat[k]) for k in ("lrv1", "lrv7", "lrv30", "lturn")], axis=0)
        self.base = self.member & self.depth_ok & ctl_ok & sig[None, :]
        emit(f"panel {S} symbols x {N} days in {time.time() - t0:.0f}s; rss {cmn.rss_mb():.0f} MB")


# ---------------------------------------------------------------- fetch helpers


async def fetch_listing(rt: Any, cache: Path, syms: list[str]) -> None:
    fx = vlf.Fetcher(rt, cache, workers=4)
    jobs = []
    for s in syms:

        async def go(s: str = s) -> Any:
            f = await rt.binance_vision.list_dir(f"data/futures/um/daily/metrics/{s}/", max_pages=20)
            return sorted({m.group(1) for k in f.data["keys"] if (m := _DATE.search(k))})

        jobs.append((cache / "listing" / f"{s}.json", go))
    await fx.many("metrics listing", jobs)
    emit(f"listing errors {dict(fx.errors)}")


async def fetch_metrics(rt: Any, cache: Path, pairs: list[tuple[str, str]], workers: int = 16) -> float:
    fx = vlf.Fetcher(rt, cache, workers=workers)
    jobs = []
    for s, d in pairs:

        async def go(s: str = s, d: str = d) -> Any:
            rows = (await rt.binance_vision.um_metrics_daily(s, d)).data
            day_ms = int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000)
            return oi_day_summary(rows, day_ms) or {"n_rows": 0.0}

        jobs.append((cache / "metrics" / s / f"{d}.json", go))
    todo = sum(1 for p, _ in jobs if not p.exists())
    t0 = time.time()
    await fx.many("metrics", jobs)
    el = time.time() - t0
    emit(f"metrics files fetched {todo} in {el:.0f}s ({todo / max(el, 1e-9):.1f}/s); errors {dict(fx.errors)}; rss {cmn.rss_mb():.0f} MB")
    return todo / max(el, 1e-9)


def joint_pairs(J: Joint) -> list[tuple[str, str]]:
    """(symbol, day) metrics files the test needs: every joint member-day t and its t+1 (next-day OI fall, H2)."""
    need: set[tuple[int, int]] = set()
    for si, j in np.argwhere(J.base & J.listed):
        need.add((int(si), int(j)))
        if j + 1 < len(J.days) and J.listed[si, j + 1]:
            need.add((int(si), int(j) + 1))
    return sorted(((J.syms[s], J.days[j]) for s, j in need), key=lambda x: (x[1], x[0]))


# ---------------------------------------------------------------- count


def coverage(J: Joint) -> np.ndarray:
    years = ("2023", "2024", "2025", "2026")
    emit("year | member-days | depth file | depth valid (>=1440 snaps) | +controls | +metrics listed | dates >= 50 joint")
    joint = J.base & J.listed
    for y in years:
        js = np.array([d.startswith(y) and FIRST_DAY <= d <= LAST_DAY for d in J.days])
        m = J.member[:, js]
        per_date = joint[:, js].sum(axis=0)
        emit(
            f"{y} | {int(m.sum())} | {int((J.depth_file & J.member)[:, js].sum())} | {int((J.depth_ok & J.member)[:, js].sum())}"
            f" | {int(J.base[:, js].sum())} | {int(joint[:, js].sum())} | {int((per_date >= MIN_MEMBERS).sum())} of {int(js.sum())}"
        )
    per_month: dict[str, list[int]] = defaultdict(list)
    for j, d in enumerate(J.days):
        if FIRST_DAY <= d <= LAST_DAY:
            per_month[d[:7]].append(int(joint[:, j].sum()))
    emit(
        "joint members per date by month (min / median / max): "
        + "; ".join(f"{m} {min(v)}/{int(np.median(v))}/{max(v)}" for m, v in sorted(per_month.items()))
    )
    lost = J.base & ~J.listed & J.has_listing[:, None]
    emit(f"member-days with depth + controls but no metrics zip: {int(lost.sum())} on {int((lost.sum(axis=1) > 0).sum())} symbols")
    first = {J.syms[i]: J.days[int(np.flatnonzero(J.listed[i])[0])] for i in range(len(J.syms)) if J.listed[i].any()}
    emit(
        f"symbols with a metrics listing {len(first)} of {len(J.syms)}; first metrics day by year {dict(Counter(v[:4] for v in first.values()))}"
    )
    dates_ok = joint.sum(axis=0) >= MIN_MEMBERS
    emit(f"usable dates (>= {MIN_MEMBERS} joint members) {int(dates_ok.sum())}; joint member-days on them {int(joint[:, dates_ok].sum())}")
    return dates_ok


def sample_check(J: Joint, cache: Path, n: int) -> list[tuple[str, str]]:
    rng = np.random.default_rng(SEED)
    cand = np.argwhere(J.base & J.listed)
    take = cand[rng.choice(len(cand), size=min(n, len(cand)), replace=False)]
    return [(J.syms[int(s)], J.days[int(j)]) for s, j in take]


def sample_report(J: Joint, cache: Path, data_dir: Path, pairs: list[tuple[str, str]]) -> None:
    rows, lags, ratio, oid = [], [], [], []
    for s, d in pairs:
        p = cache / "metrics" / s / f"{d}.json"
        if not p.exists():
            continue
        f = cmn.read_json(p)
        if f is None:
            rows.append(-1)
            continue
        rows.append(int(f["n_rows"]))
        if f["n_rows"] > 0:
            lags.append(f["close_lag_min"])
            k = cmn.read_json(data_dir / "k1d" / s / f"{d[:7]}.json")
            cl = {cmn.ymd_ms(int(r[0])): r[4] for r in k}.get(d)
            if cl:
                ratio.append(f["oi_close"] / (f["oi_close_coins"] * cl))
            si, j = J.syms.index(s), J.di[d]
            oid.append(np.log(f["oi_close"] / J.d1med[si, j]))
    r = np.array(rows)
    emit(
        f"sample metrics files {len(r)}: missing (null) {int((r < 0).sum())}, empty {int((r == 0).sum())}, 288 rows {int((r == 288).sum())}, >= 276 rows (<= 1 h gap) {int((r >= 276).sum())}"
    )
    if lags:
        emit(
            f"close snapshot lag to the day end, minutes: median {np.median(lags):.1f}, p95 {np.percentile(lags, 95):.1f}, max {max(lags):.0f}"
        )
    if ratio:
        q = np.percentile(ratio, [5, 50, 95])
        emit(f"units: OI value / (OI coins x daily close) p5 {q[0]:.3f} median {q[1]:.3f} p95 {q[2]:.3f} (1.0 = USDT value of the coins)")
    if oid:
        q = np.percentile(oid, [5, 25, 50, 75, 95])
        emit(
            f"F = ln(OI / depth1 median) distribution on the sample (feature only, no outcome): p5 {q[0]:.2f} p25 {q[1]:.2f} p50 {q[2]:.2f} p75 {q[3]:.2f} p95 {q[4]:.2f}"
        )


def power(J: Joint, dates_ok: np.ndarray, target: str) -> None:
    """SE of the date-mean quintile spread of residual y under placebo scores (no F, no OI): iid per date, per symbol
    fixed for the whole sample, per symbol redrawn monthly. Controls: HAR (lrv1, lrv7, lrv30), lturn, ln(depth / turnover)."""
    joint = J.base & J.listed
    y = J.feat[target]
    G = np.log(J.d1med) - J.feat["lturn"]
    dates, res, idx = [], [], []
    for j in np.flatnonzero(dates_ok):
        si = np.flatnonzero(joint[:, j] & np.isfinite(y[:, j]))
        if si.size < MIN_MEMBERS:
            continue
        X = np.column_stack([J.feat[k][si, j] for k in ("lrv1", "lrv7", "lrv30", "lturn")] + [G[si, j]])
        e = residualize(y[si, j], X)
        ok = np.isfinite(e)
        dates.append(j)
        res.append(e[ok])
        idx.append(si[ok])
    n_d = len(dates)
    if n_d == 0:
        emit(f"{target}: no usable dates")
        return
    sd_e = float(np.std(np.concatenate(res), ddof=1))
    rng = np.random.default_rng(SEED + (1 if target == "y1" else 3))
    mon = np.array([J.days[j][:7] for j in dates])
    umon = sorted(set(mon))
    out = {}
    for scheme in ("iid", "fixed", "monthly"):
        means, nw = [], []
        for _ in range(N_DRAWS):
            if scheme == "fixed":
                sc = rng.normal(size=len(J.syms))
            elif scheme == "monthly":
                scm = {m: rng.normal(size=len(J.syms)) for m in umon}
            th = np.empty(n_d)
            for k in range(n_d):
                s_ = rng.normal(size=idx[k].size) if scheme == "iid" else (sc[idx[k]] if scheme == "fixed" else scm[mon[k]][idx[k]])
                o = np.argsort(s_, kind="stable")
                q = idx[k].size // 5
                th[k] = res[k][o[-q:]].mean() - res[k][o[:q]].mean()
            means.append(th.mean())
            nw.append(newey_west_se(th, NW_LAG))
        out[scheme] = (float(np.std(means, ddof=1)), float(np.median(nw)))
    emit(f"{target}: dates {n_d}, member-days {sum(len(r) for r in res)}, SD of residual y {sd_e:.3f}")
    for sch, (sd_m, nw_m) in out.items():
        emit(
            f"  placebo {sch:7s}: SD of the date-mean spread over {N_DRAWS} draws {sd_m:.4f}; median NW(lag {NW_LAG}) SE {nw_m:.4f}; MDE (2-sided 5 %, 80 %) {mde(max(sd_m, nw_m), one_sided=False):.4f}"
        )
    oos = int(round(n_d * 0.75))
    emit(
        f"  OOS split: last 25 % of usable dates start {J.days[dates[oos]]} ({n_d - oos} dates); MDE scales ~x{np.sqrt(n_d / (n_d - oos)):.1f} there"
    )


async def stage_count(depth_dir: Path, data_dir: Path, cache: Path, sample: int) -> None:
    from tradedesk.server import build_server

    emit(f"{datetime.now(UTC).isoformat(timespec='seconds')} count: depth cache {depth_dir}, klines {data_dir}")
    uni = cmn.read_json(depth_dir / "universe.json")
    syms = sorted({s for v in uni.values() for s in v})
    emit(f"universe months {len(uni)} ({min(uni)} .. {max(uni)}), distinct members {len(syms)}")
    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        await fetch_listing(rt, cache, syms)
        nk = [len(cmn.read_json(cache / "listing" / f"{s}.json") or []) for s in syms if (cache / "listing" / f"{s}.json").exists()]
        emit(
            f"metrics listing: {len(nk)} symbols, dates per symbol max {max(nk) if nk else 0} (BTC since 2020-09 -> ~2 260 expected; a cut at 20 pages = 10 000 dates)"
        )
        J = Joint(depth_dir, data_dir, cache)
        dates_ok = coverage(J)
        pairs = joint_pairs(J)
        emit(f"metrics files needed for the test (t and t+1): {len(pairs)}")
        smp = sample_check(J, cache, sample)
        rate = await fetch_metrics(rt, cache, smp)
        sample_report(J, cache, data_dir, smp)
        left = sum(1 for s, d in pairs if not (cache / "metrics" / s / f"{d}.json").exists())
        emit(f"full fetch estimate: {left} files at {rate:.1f}/s -> {left / max(rate, 1e-9) / 3600:.1f} h (one process, 16 workers)")
    finally:
        await rt.aclose()
    for tg in ("y1", "y3"):
        power(J, dates_ok, tg)
    emit(f"rss {cmn.rss_mb():.0f} MB")


async def stage_fetch(depth_dir: Path, data_dir: Path, cache: Path, workers: int) -> None:
    from tradedesk.server import build_server

    J = Joint(depth_dir, data_dir, cache)
    pairs = joint_pairs(J)
    emit(f"metrics files needed {len(pairs)}")
    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        await fetch_metrics(rt, cache, pairs, workers)
    finally:
        await rt.aclose()
    emit("FETCH COMPLETE")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=("count", "fetch"))
    ap.add_argument("--cache-dir", type=Path, default=CACHE)
    ap.add_argument("--depth-dir", type=Path, default=DEPTH)
    ap.add_argument("--data-dir", type=Path, default=DATA)
    ap.add_argument("--sample", type=int, default=400, help="metrics files fetched in `count` (timing, gaps, units)")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--out", type=Path, help="also append the printed lines to this file")
    a = ap.parse_args()
    cache = a.cache_dir.expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        OUT["fh"] = a.out.expanduser().open("a")
    if a.stage == "count":
        asyncio.run(stage_count(a.depth_dir, a.data_dir, cache, a.sample))
    else:
        asyncio.run(stage_fetch(a.depth_dir, a.data_dir, cache, a.workers))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
