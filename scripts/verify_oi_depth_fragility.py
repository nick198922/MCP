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
  uv run python scripts/verify_oi_depth_fragility.py report --out .../report.log
      the registered test: H1 (models A / B, CI, power gate, OOS, without 10.10.2025), placebos P1 / P2, robustness,
      per-asset check 5a (table in <cache>/per_asset_A.tsv), H2 and H3 (descriptive), OI consistency with the live API.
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

from tradedesk.analytics.oi_depth_fragility import (  # noqa: E402
    DAY_MS,
    circular_block_indices,
    day_features,
    expanding_top_flag,
    group_sides,
    mean_ci_wider,
    newey_west_se,
    oi_day_summary,
    quintile_spread,
    residualize,
)
from tradedesk.analytics.oi_flush import stamp_lag  # noqa: E402
from tradedesk.analytics.per_asset import asset_stats, heterogeneity, mde, permutation_q, persistence  # noqa: E402
from tradedesk.core.errors import ProviderError  # noqa: E402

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
        self.d1mean = np.full((S, N), np.nan)  # robustness variants (report stage)
        self.d2med = np.full((S, N), np.nan)
        self.nsnap = np.zeros((S, N))
        self.feat = {k: np.full((S, N), np.nan) for k in ("lrv1", "lrv7", "lrv30", "lturn", "y1", "y3", "r1", "rv3")}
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
                    self.nsnap[si, j] = f.get("n_snap", 0)
                    if f.get("n_snap", 0) >= MIN_SNAP and (f.get("d1_med") or 0) > 0:
                        self.depth_ok[si, j] = True
                        self.d1med[si, j] = f["d1_med"]
                        self.d1mean[si, j] = f["d1"] if (f.get("d1") or 0) > 0 else np.nan
                        self.d2med[si, j] = f["d2_med"] if (f.get("d2_med") or 0) > 0 else np.nan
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


async def stage_fetch(depth_dir: Path, data_dir: Path, cache: Path, workers: int, reverse: bool = False) -> None:
    """``reverse`` walks the dates from the end, so a second process can fill the cache from the other side."""
    from tradedesk.server import build_server

    J = Joint(depth_dir, data_dir, cache)
    pairs = joint_pairs(J)[::-1] if reverse else joint_pairs(J)
    emit(f"metrics files needed {len(pairs)}{' (reverse order)' if reverse else ''}")
    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        await fetch_metrics(rt, cache, pairs, workers)
    finally:
        await rt.aclose()
    emit("FETCH COMPLETE")


# ---------------------------------------------------------------- report (registered test)

MIN_OI_ROWS = 144  # >= 12 h of 5-min OI snapshots inside the day
MAX_CLOSE_LAG = 60.0  # minutes between the last OI snapshot and the day end
N_BOOT = 10_000
BLOCK = 10
N_PERM_F = 200
SQUEEZE = ("2025-10-07", "2025-10-13")  # 10.10.2025 +- 3 days
CTL = ("lrv1", "lrv7", "lrv30", "lturn")


class OI:
    """End-of-day OI panels from the per-file metrics cache (``oi_day_summary`` records)."""

    def __init__(self, J: Joint, cache: Path) -> None:
        t0 = time.time()
        S, N = J.member.shape
        self.close, self.open = np.full((S, N), np.nan), np.full((S, N), np.nan)
        self.rows, self.lag = np.zeros((S, N)), np.full((S, N), np.nan)
        self.cached = np.zeros((S, N), dtype=bool)
        for si, s in enumerate(J.syms):
            d = cache / "metrics" / s
            if not d.exists():
                continue
            for p in d.glob("*.json"):
                j = J.di.get(p.stem)
                if j is None:
                    continue
                self.cached[si, j] = True
                f = cmn.read_json(p)
                if not f or f.get("n_rows", 0) <= 0:
                    continue
                self.rows[si, j], self.lag[si, j] = f["n_rows"], f["close_lag_min"]
                self.close[si, j], self.open[si, j] = f["oi_close"], f["oi_open"]
        self.ok = (self.rows >= MIN_OI_ROWS) & (self.lag <= MAX_CLOSE_LAG) & (self.close > 0) & (self.open > 0)
        emit(
            f"OI panel: {int(self.cached.sum())} cached files, {int(self.ok.sum())} valid days in {time.time() - t0:.0f}s; rss {cmn.rss_mb():.0f} MB"
        )


def per_date(
    mask: np.ndarray, score: np.ndarray, y: np.ndarray, ctls: list[np.ndarray], *, groups: int = 5, keep: bool = False
) -> dict[str, Any]:
    """theta_t (FWL top-minus-bottom group spread of residual y by residual score) for every date with >= MIN_MEMBERS
    complete member-days; ``keep`` also returns per-date (symbol idx, residual score, residual y, design matrix)."""
    ok = mask & np.isfinite(score) & np.isfinite(y)
    for c in ctls:
        ok &= np.isfinite(c)
    dates, th, kept = [], [], []
    for j in np.flatnonzero(ok.sum(axis=0) >= MIN_MEMBERS):
        si = np.flatnonzero(ok[:, j])
        X = np.column_stack([c[si, j] for c in ctls]) if ctls else np.empty((si.size, 0))
        rs, ry = residualize(score[si, j], X), residualize(y[si, j], X)
        t = quintile_spread(rs, ry, min_n=MIN_MEMBERS, groups=groups)
        if not np.isfinite(t):
            continue
        dates.append(int(j))
        th.append(t)
        if keep:
            kept.append((si, rs, ry, X, score[si, j]))
    return {"j": np.array(dates, dtype=int), "theta": np.array(th), "kept": kept}


def ci(theta: np.ndarray, seed: int = SEED) -> dict[str, float]:
    return mean_ci_wider(theta, nw_lag=NW_LAG, block=BLOCK, n_boot=N_BOOT, seed=seed)


def fmt(r: dict[str, float]) -> str:
    return f"{r['mean']:+.4f} [{r['lo']:+.4f}, {r['hi']:+.4f}] se {r['se']:.4f} (nw {r.get('se_nw', float('nan')):.4f}) dates {int(r['n'])}"


def placebo_shuffle(kept: list[tuple[Any, ...]], rng: np.random.Generator) -> np.ndarray:
    """Theta under F shuffled across symbols within each date (N_PERM_F draws), re-residualized on the same controls."""
    tot = np.zeros(N_PERM_F)
    for _si, _rs, ry, X, f in kept:
        n = f.size
        A = np.column_stack([np.ones(n), X])
        P = np.linalg.pinv(A)
        Fp = rng.permuted(np.tile(f, (N_PERM_F, 1)), axis=1).T  # n x draws
        R = Fp - A @ (P @ Fp)
        o = np.argsort(R, axis=0, kind="stable")
        k = n // 5
        tot += ry[o[-k:, :]].mean(axis=0) - ry[o[:k, :]].mean(axis=0)
    return tot / max(len(kept), 1)


async def fetch_dvol(rt: Any, cache: Path, cur: str) -> dict[str, float]:
    p = cache / f"dvol_{cur}.json"
    if p.exists():
        return cmn.read_json(p)
    start = int(datetime(2022, 6, 1, tzinfo=UTC).timestamp() * 1000)
    end = int(D_END.timestamp() * 1000)
    rows: dict[str, float] = {}
    for _ in range(20):
        data = (await rt.deribit.volatility_index_data(cur, start, end, 86400)).data or {}
        for x in data.get("data") or []:
            rows[cmn.ymd_ms(int(x[0]))] = float(x[4]) / 100.0  # daily candle opened at day t 00:00: close = end of t
        cont = data.get("continuation")
        if not cont or int(cont) <= start or int(cont) >= end:
            break
        end = int(cont)
    cmn.write_json(p, rows)
    return rows


async def known_number(rt: Any, cache: Path) -> None:
    """OI of BTCUSDT on the last archived metrics day against the live 1d openInterestHist. The file is timed by its
    own stamp lag against that day's 1m closes (``oi_flush.stamp_lag``); an undecided lag leaves the archive side NaN,
    and so does a 1m archive that is missing or fails (not published yet for a fresh day): the day is named, no crash."""
    days = cmn.read_json(cache / "listing" / "BTCUSDT.json") or []
    if not days:
        emit("known number: no BTCUSDT listing")
        return
    d = days[-1]
    day_ms = int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000)
    rows = (await rt.binance_vision.um_metrics_daily("BTCUSDT", d)).data
    try:
        k1m = (await rt.binance_vision.um_klines_daily("BTCUSDT", "1m", d, expect_404=True)).data
    except ProviderError as exc:
        k1m = None
        emit(f"known number: WARNING 1m klines of BTCUSDT {d} not available ({exc}); stamp lag not measured, archive side NaN")
    s = None
    if k1m:
        lag = stamp_lag([r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows], [k[0] for k in k1m], [k[4] for k in k1m])
        s = oi_day_summary(rows, day_ms, lag_ms=lag["lag_ms"]) if lag["lag_ms"] is not None else None
        emit(f"known number: stamp lag of the BTCUSDT {d} file {lag['lag_ms']} ms ({lag['n_votes']} votes, share {lag['share']})")
    elif k1m is not None:
        emit(f"known number: WARNING 1m klines of BTCUSDT {d} are empty; stamp lag not measured, archive side NaN")
    api = (await rt.binance_futures.open_interest_hist("BTCUSDT", "1d", 30)).data or []
    by_ts = {int(r["timestamp"]): float(r["sumOpenInterestValue"]) for r in api}
    a0, a1 = by_ts.get(day_ms), by_ts.get(day_ms + DAY_MS)
    emit(
        f"known number: BTCUSDT OI archive {d} close {s['oi_close'] / 1e9 if s else float('nan'):.3f} bn USDT; API 1d row at {d} 00:00 "
        f"{(a0 or float('nan')) / 1e9:.3f} bn, at next 00:00 {(a1 or float('nan')) / 1e9:.3f} bn"
    )


def stage_report(depth_dir: Path, data_dir: Path, cache: Path, dvol: dict[str, dict[str, float]]) -> None:
    J = Joint(depth_dir, data_dir, cache)
    oi = OI(J, cache)
    need = joint_pairs(J)
    miss = sum(1 for s, d in need if not oi.cached[J.syms.index(s), J.di[d]])
    emit(f"metrics files needed {len(need)}, not cached {miss}" + ("  WARNING: FETCH INCOMPLETE" if miss else ""))
    lt = J.feat["lturn"]
    lo_c = np.log(np.where(oi.close > 0, oi.close, np.nan))
    dOI = np.abs(np.log(np.where(oi.ok, oi.close / oi.open, np.nan)))
    base = J.base & J.listed & oi.ok
    days = np.array(J.days)

    def ctl_sets(depth: np.ndarray) -> dict[str, list[np.ndarray]]:
        L, G = lo_c - lt, np.log(depth) - lt
        har = [J.feat[k] for k in CTL]
        return {"A": [*har, dOI, L], "B": [*har, dOI, G], "0": [J.feat[k] for k in CTL], "raw": []}

    F = lo_c - np.log(J.d1med)
    cs = ctl_sets(J.d1med)
    emit(
        f"usable member-days (OI + depth + controls) {int(base.sum())}; F p5/p50/p95 {np.nanpercentile(F[base], [5, 50, 95]).round(2).tolist()}"
    )

    # ---- H1 main
    main = {m: per_date(base, F, J.feat["y1"], cs[m], keep=(m == "A")) for m in ("A", "B", "0", "raw")}
    jd = days[main["A"]["j"]]
    n_d = jd.size
    oos_start = jd[int(round(n_d * 0.75))]
    emit(
        f"H1 usable dates {n_d} ({jd[0]} .. {jd[-1]}); member-days in model A {sum(k[0].size for k in main['A']['kept'])}; OOS from {oos_start}"
    )
    res: dict[str, dict[str, Any]] = {}
    for m in ("A", "B", "0", "raw"):
        th, dd = main[m]["theta"], days[main[m]["j"]]
        r = ci(th)
        oos = ci(th[dd >= oos_start])
        ex = ci(th[(dd < SQUEEZE[0]) | (dd > SQUEEZE[1])])
        res[m] = {"all": r, "oos": oos, "ex": ex, "is": ci(th[dd < oos_start])}
        tag = "decision" if m in ("A", "B") else "descriptive"
        emit(f"H1 model {m:3s} ({tag}): Theta {fmt(r)}; MDE {2.8 * r['se']:.4f}")
        emit(f"   in-sample {fmt(res[m]['is'])}")
        emit(f"   OOS       {fmt(oos)}")
        emit(f"   ex 10.10  {fmt(ex)}")
    rA, rB = res["A"], res["B"]
    mdes = (2.8 * rA["all"]["se"], 2.8 * rB["all"]["se"])
    if max(mdes) > 0.03:
        verdict = f"inconclusive: power gate failed (MDE A {mdes[0]:.4f}, B {mdes[1]:.4f} > 0.03)"
    else:
        core = all(r["all"]["mean"] >= 0.02 and r["all"]["lo"] > 0 for r in (rA, rB))
        ci_pos = all(r["all"]["lo"] > 0 for r in (rA, rB))
        oos_ok = all(r["oos"]["mean"] > 0 for r in (rA, rB))
        ex_ok = all(r["ex"]["mean"] >= 0.02 and r["ex"]["lo"] > 0 for r in (rA, rB))
        if not core:
            verdict = "rejected: " + (
                "effect present (CI > 0) but below the 0.02 useful threshold"
                if ci_pos
                else "CI of at least one model contains 0 or is below it"
            )
        elif not oos_ok:
            verdict = "not confirmed: OOS sign fails"
        elif not ex_ok:
            verdict = "rejected as a size multiplier: the effect needs 10.10.2025"
        else:
            verdict = "confirmed"
    emit(f"H1 VERDICT (registered rule): {verdict}")

    # ---- placebos
    rng = np.random.default_rng(SEED)
    for m in ("A", "B"):
        kept = main["A"]["kept"] if m == "A" else per_date(base, F, J.feat["y1"], cs["B"], keep=True)["kept"]
        null = placebo_shuffle(kept, rng)
        th = res[m]["all"]["mean"]
        emit(
            f"P1 model {m}: shuffled-F Theta mean {null.mean():+.4f}, sd {null.std(ddof=1):.4f}, p95 |.| {np.quantile(np.abs(null), 0.95):.4f}; "
            f"actual {th:+.4f}; share of draws >= actual {(null >= th).mean():.3f}"
        )
    Flag = np.full_like(F, np.nan)
    Flag[:, 30:] = np.where(base[:, :-30], F[:, :-30], np.nan)
    m2 = base & np.isfinite(Flag)
    for m in ("A", "B"):
        a = ci(per_date(m2, F, J.feat["y1"], cs[m])["theta"])
        b = ci(per_date(m2, Flag, J.feat["y1"], cs[m])["theta"])
        emit(
            f"P2 model {m} (same sample, F_t-30 available): F_t {fmt(a)}; F_t-30 {fmt(b)}; ratio {b['mean'] / a['mean'] if a['mean'] else float('nan'):.2f}"
        )

    # ---- robustness (all variants reported; none changes the decision)
    emit("robustness | model A Theta [CI] | model B Theta [CI]")

    def row(name: str, mask: np.ndarray, score: np.ndarray, y: np.ndarray, sets: dict[str, list[np.ndarray]], groups: int = 5) -> None:
        out = [ci(per_date(mask, score, y, sets[m], groups=groups)["theta"]) for m in ("A", "B")]
        emit(f"  {name:32s} | {fmt(out[0])} | {fmt(out[1])}")

    row("y3 (t+1..t+3)", base, F, J.feat["y3"], cs)
    row("depth d1 mean instead of median", base, lo_c - np.log(J.d1mean), J.feat["y1"], ctl_sets(J.d1mean))
    row("depth +-2 % median (d2_med)", base, lo_c - np.log(J.d2med), J.feat["y1"], ctl_sets(J.d2med))
    row("depth >= 2160 snapshots", base & (J.nsnap >= 2160), F, J.feat["y1"], cs)
    row("only 2024-10 .. 2026-09", base & (days >= "2024-10-01")[None, :], F, J.feat["y1"], cs)
    row("terciles", base, F, J.feat["y1"], cs, groups=3)
    row("deciles", base, F, J.feat["y1"], cs, groups=10)
    for m in ("A", "B"):
        th = main[m]["theta"]
        drop = np.argsort(-np.abs(th))[:10]
        keep = np.ones(th.size, dtype=bool)
        keep[drop] = False
        emit(f"  model {m} without the 10 dates of largest |theta| ({', '.join(sorted(days[main[m]['j'][drop]]))}): {fmt(ci(th[keep]))}")
    for yr in ("2023", "2024", "2025", "2026"):
        parts = []
        for m in ("A", "B"):
            dd = days[main[m]["j"]]
            parts.append(fmt(ci(main[m]["theta"][np.char.startswith(dd, yr)])))
        emit(f"  year {yr}: A {parts[0]} | B {parts[1]}")

    # ---- 5a per asset (model A, contribution = residual y1 x (+1 top quintile, -1 bottom))
    vals, assets, clus = [], [], []
    for jj, (si, rs, ry, _X, _f) in zip(main["A"]["j"], main["A"]["kept"], strict=True):
        sd = group_sides(rs, 5)
        nz = sd != 0
        vals.extend((ry[nz] * sd[nz]).tolist())
        assets.extend(J.syms[i] for i in si[nz])
        clus.extend([J.days[jj]] * int(nz.sum()))
    va, aa, ca = np.array(vals), np.array(assets, dtype=object), np.array(clus)
    st = [s for s in asset_stats(va, list(aa), min_n=30)]
    with (cache / "per_asset_A.tsv").open("w") as fh:
        fh.write("asset\tn\tmean\tlo\thi\n")
        for s in sorted(st, key=lambda s: -s.mean):
            fh.write(f"{s.asset}\t{s.n}\t{s.mean:.4f}\t{s.ci[0]:.4f}\t{s.ci[1]:.4f}\n")
    ms = np.array([s.mean for s in st])
    emit(
        f"5a: contributions {va.size} (pooled mean {va.mean():+.4f} = Theta/2 approx), assets {len(set(assets))}, with n >= 30: {len(st)}; "
        f"per-asset mean p10/p50/p90 {np.percentile(ms, [10, 50, 90]).round(3).tolist() if ms.size else []}; share > 0 {(ms > 0).mean() if ms.size else float('nan'):.2f}; "
        f"CI lower > 0: {sum(s.ci[0] > 0 for s in st)}, CI upper < 0: {sum(s.ci[1] < 0 for s in st)}"
    )
    big = sorted(st, key=lambda s: -s.n)[:8]
    emit("5a largest-n assets: " + "; ".join(f"{s.asset} n {s.n} {s.mean:+.3f} [{s.ci[0]:+.3f}, {s.ci[1]:+.3f}]" for s in big))
    h = heterogeneity(va, list(aa), min_n=30)
    emit(
        f"5a Cochran Q {h['q']:.1f} df {h['df']} p {h['p'] if h['p'] is not None else float('nan'):.3g} I2 {h['i2']:.3f}; tau (DL) {h['tau']:.4f}"
    )
    pq = permutation_q(va, list(aa), list(ca), min_n=30, n_perm=2000, seed=SEED)
    emit(
        f"5a permutation of asset labels within dates: Q {pq['q']:.1f}, null mean {pq['null_mean']:.1f}, null p95 {pq['null_p95']:.1f}, p {pq['p']:.4f}"
    )
    ps = persistence(va, list(aa), list(ca), list(ca < oos_start), min_n_is=20, top_frac=0.25, n_boot=2000, seed=SEED)
    emit(
        f"5a persistence (top 25 % of {ps['k']} assets by IS mean): IS top {ps['top_is_mean']:+.4f} rest {ps['rest_is_mean']:+.4f}; "
        f"OOS top {ps['top_oos_mean']:+.4f} (n {ps['n_top_oos']}) rest {ps['rest_oos_mean']:+.4f} (n {ps['n_rest_oos']}); "
        f"diff {ps['diff']:+.4f} CI {np.round(ps['diff_ci'], 4).tolist()} p {ps['diff_p']:.3f}; Spearman IS/OOS {ps['rho']:.3f} (n {ps['rho_n']})"
    )

    # ---- H2 (descriptive): next-day OI fall >= 10 % and |return| >= 3 sigma, top vs bottom quintile of residual F (A)
    ok1 = np.zeros_like(oi.ok)
    ok1[:, :-1] = oi.ok[:, 1:]
    ratio1 = np.full(F.shape, np.nan)
    ratio1[:, :-1] = oi.close[:, 1:] / oi.open[:, 1:]
    ev = (ratio1 <= 0.90) & (np.abs(J.feat["r1"]) >= 3.0 * np.exp(J.feat["lrv30"]))
    cnt = np.zeros((len(main["A"]["kept"]), 4))
    for k, (jj, (si, rs, *_r)) in enumerate(zip(main["A"]["j"], main["A"]["kept"], strict=True)):
        sd = group_sides(rs, 5)
        good = ok1[si, jj] & np.isfinite(J.feat["r1"][si, jj])
        e = ev[si, jj] & good
        cnt[k] = (e[sd > 0].sum(), good[sd > 0].sum(), e[sd < 0].sum(), good[sd < 0].sum())
    tot = cnt.sum(axis=0)
    r5, r1_ = tot[0] / tot[1], tot[2] / tot[3]
    bi = circular_block_indices(cnt.shape[0], BLOCK, N_BOOT, np.random.default_rng(SEED + 2))
    bs = cnt[bi].sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        br = (bs[:, 0] / bs[:, 1]) / (bs[:, 2] / bs[:, 3])
    emit(
        f"H2 (descriptive): events top quintile {int(tot[0])}/{int(tot[1])} = {r5:.4%}, bottom {int(tot[2])}/{int(tot[3])} = {r1_:.4%}; "
        f"ratio {r5 / r1_ if r1_ else float('nan'):.2f} CI {np.nanquantile(br, [0.025, 0.975]).round(2).tolist()} (threshold 1.5)"
    )

    # ---- H3 (descriptive): BTC / ETH, own expanding top quintile of F, share of days RV3 > DVOL
    for sym, cur in (("BTCUSDT", "BTC"), ("ETHUSDT", "ETH")):
        si = J.syms.index(sym)
        f = np.where(base[si], F[si], np.nan)
        flag = expanding_top_flag(f, q=0.8, min_hist=180)
        dv = np.array([dvol[cur].get(d, np.nan) for d in J.days])
        rv = J.feat["rv3"][si]
        ok = np.isfinite(flag) & np.isfinite(dv) & np.isfinite(rv)
        hit = (rv > dv).astype(float)
        top, rest = ok & (flag == 1), ok & (flag == 0)
        diff = hit[top].mean() - hit[rest].mean() if top.any() and rest.any() else float("nan")
        idx = np.flatnonzero(ok)
        bi = circular_block_indices(idx.size, BLOCK, N_BOOT, np.random.default_rng(SEED + 3))
        hh, tt = hit[idx][bi], (flag[idx] == 1)[bi]
        with np.errstate(invalid="ignore", divide="ignore"):
            bd = (hh * tt).sum(1) / tt.sum(1) - (hh * ~tt).sum(1) / (~tt).sum(1)
        emit(
            f"H3 {cur} (descriptive): days {int(ok.sum())} ({J.days[idx[0]] if idx.size else '-'} .. {J.days[idx[-1]] if idx.size else '-'}); "
            f"top-quintile days {int(top.sum())}: RV3 > DVOL {hit[top].mean() if top.any() else float('nan'):.3f}; rest {int(rest.sum())}: "
            f"{hit[rest].mean() if rest.any() else float('nan'):.3f}; diff {diff:+.3f} CI {np.nanquantile(bd, [0.025, 0.975]).round(3).tolist()}; "
            f"mean RV3 {np.nanmean(rv[top]):.3f} vs DVOL {np.nanmean(dv[top]):.3f} (top) | {np.nanmean(rv[rest]):.3f} vs {np.nanmean(dv[rest]):.3f} (rest)"
        )
    emit(f"rss {cmn.rss_mb():.0f} MB")
    emit("REPORT COMPLETE")


async def report_inputs(cache: Path) -> dict[str, dict[str, float]]:
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        dv = {cur: await fetch_dvol(rt, cache, cur) for cur in ("BTC", "ETH")}
        emit(f"DVOL days BTC {len(dv['BTC'])}, ETH {len(dv['ETH'])}")
        await known_number(rt, cache)
    finally:
        await rt.aclose()
    return dv


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=("count", "fetch", "report"))
    ap.add_argument("--cache-dir", type=Path, default=CACHE)
    ap.add_argument("--depth-dir", type=Path, default=DEPTH)
    ap.add_argument("--data-dir", type=Path, default=DATA)
    ap.add_argument("--sample", type=int, default=400, help="metrics files fetched in `count` (timing, gaps, units)")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--reverse", action="store_true", help="fetch: walk the dates from the end (second process)")
    ap.add_argument("--out", type=Path, help="also append the printed lines to this file")
    a = ap.parse_args()
    cache = a.cache_dir.expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        OUT["fh"] = a.out.expanduser().open("a")
    if a.stage == "count":
        asyncio.run(stage_count(a.depth_dir, a.data_dir, cache, a.sample))
    elif a.stage == "fetch":
        asyncio.run(stage_fetch(a.depth_dir, a.data_dir, cache, a.workers, a.reverse))
    else:
        emit(f"{datetime.now(UTC).isoformat(timespec='seconds')} report (registered test)")
        stage_report(a.depth_dir, a.data_dir, cache, asyncio.run(report_inputs(cache)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
