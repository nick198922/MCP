"""Savage Traderrr's factors as a score on NYSE-open POC trades (IDEA-20261208-savage-confluence), Binance USD-M BTC,
ETH, SOL, NYSE days 2023-02-01 .. 2026-11-30. The card's «Попередня реєстрація» fixes every rule. Stages:

    uv run python scripts/verify_savage_confluence.py --stage fetch [--months N]
    uv run python scripts/verify_savage_confluence.py --stage sample
    uv run python scripts/verify_savage_confluence.py --stage count

``fetch`` caches the inputs; ``sample`` freezes the trades (entries of verify_nyse_open_absorption.find_entry, no exit)
with their factors and controls; ``count`` (stage 0) prints coverage, factor-factor correlations and the MDE. None of
these computes an exit or reads an outcome. The registered run with outcomes is a later, separate stage (item 2).

Inputs: 5m klines (OHLC, volume) of ``nyse_open_absorption/k5m`` (read only); taker-buy 5m klines
(``rt.binance_vision.um_klines_taker_monthly``), ``metrics`` (``um_metrics_ratios_daily``: count_long_short_ratio) and
``bookDepth`` (``um_book_depth_daily``) of data.binance.vision, compacted per symbol-month under --cache-dir.
No keys, no orders.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import math
import statistics
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import verify_nyse_open_absorption as noa
import verify_session_stop_hunt as ssh
from common_helpers import needs_fetch, read_json, rss_mb, write_json
from verify_session_stop_hunt import RHO, emit

from tradedesk.analytics import savage_confluence as sc
from tradedesk.analytics.bcx1_leader import icc_oneway
from tradedesk.analytics.nyse_open_absorption import find_entry, nyse_clock, split_days
from tradedesk.analytics.oi_flush import archive_obs_times
from tradedesk.analytics.session_stop_hunt import design_effect
from tradedesk.core.errors import ProviderError

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
FIRST, LAST, SPLIT = date(2023, 2, 1), date(2026, 11, 30), "2025-01-01"
DEPTH_FIRST, METRICS_FIRST = date(2023, 1, 1), date(2022, 12, 31)
LEVELS = ("poc", "edge")  # registered sample first; "edge" is the secondary sample of the card
SD_R = 1.2  # conservative: the card says ~1.1, the 07.12 report measured SD(R net) 1.08 on the edge variant
MDE_GATE = 0.15  # the H1 slope threshold of the card
CLSR = 5  # index of count_long_short_ratio in parse_metrics_ratios_zip rows
FACTORS = ("a1", "a2", "a3")


def days(a: date, b: date) -> list[date]:
    return [a + timedelta(days=i) for i in range((b - a).days + 1)]


def months(a: date, b: date) -> list[str]:
    return sorted({d.strftime("%Y-%m") for d in days(a, b)})


def ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000)


# ---------------------------------------------------------------- fetch


async def fetch(cache: Path, limit: int | None) -> None:
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    bv = rt.binance_vision
    sem = asyncio.Semaphore(12)
    errors: Counter[str] = Counter()
    t0, n_files = time.time(), 0

    async def guarded(go: Any) -> Any:
        nonlocal n_files
        async with sem:
            try:
                out = await go()
            except ProviderError as e:
                if e.reason == "data_unavailable":
                    return None
                errors[e.reason] += 1
                return "ERR"
            n_files += 1
            return out

    def depth_job(s: str, d: date) -> Any:
        async def go() -> Any:
            f = (await bv.um_book_depth_daily(s, d.isoformat())).data
            n, m = sc.ask_dominance_buckets(f["ts"], f["pct"], f["notional"], ms(d))
            return {"n": n.tolist(), "v": [None if not math.isfinite(x) else round(float(x), 6) for x in m]}

        return go

    def metrics_job(s: str, d: date) -> Any:
        async def go() -> Any:
            rows = (await bv.um_metrics_ratios_daily(s, d.isoformat())).data
            return [[int(r[0]), None if r[CLSR] != r[CLSR] else r[CLSR]] for r in rows]

        return go

    def taker_job(s: str, y: int, m: int) -> Any:
        async def go() -> Any:
            rows = (await bv.um_klines_taker_monthly(s, "5m", y, m)).data
            return [[int(r[0]), r[6], r[8]] for r in rows]  # open_ms, quote volume, taker-buy quote volume

        return go

    try:
        for kind, first in (("taker", FIRST), ("metrics", METRICS_FIRST), ("depth", DEPTH_FIRST)):
            for s in SYMS:
                todo = [m for m in months(first, LAST) if needs_fetch(cache / kind / s / f"{m}.json")]
                for m in todo[:limit]:
                    p = cache / kind / s / f"{m}.json"
                    if kind == "taker":
                        rows = await guarded(taker_job(s, int(m[:4]), int(m[5:])))
                        if rows == "ERR":
                            continue
                        write_json(p, {"rows": rows or []})
                    else:
                        md = [d for d in days(first, LAST) if d.strftime("%Y-%m") == m]
                        job = depth_job if kind == "depth" else metrics_job
                        res = await asyncio.gather(*[guarded(job(s, d)) for d in md])
                        if "ERR" in res:
                            continue  # transient: a rerun retries the month
                        write_json(p, {d.isoformat(): r for d, r in zip(md, res, strict=True)})
                    el = time.time() - t0
                    emit(f"  [fetch] {kind} {s} {m}: files {n_files}, {el:.0f}s, errors {dict(errors)}, rss {rss_mb():.0f} MB")
    finally:
        await rt.aclose()
    emit(f"[fetch] done, files {n_files}, errors {dict(errors)}")


# ---------------------------------------------------------------- inputs


def load_taker(cache: Path, s: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    rows: list[list[float]] = []
    for m in months(FIRST, LAST):
        p = cache / "taker" / s / f"{m}.json"
        if p.exists():
            rows += read_json(p)["rows"]
    a = np.asarray(rows, dtype=float).reshape(-1, 3)
    a = a[np.unique(a[:, 0], return_index=True)[1]]
    return a[:, 0].astype(np.int64), a[:, 1], a[:, 2]


def load_metrics(cache: Path, s: str) -> tuple[np.ndarray, np.ndarray]:
    rows: list[list[Any]] = []
    for m in months(METRICS_FIRST, LAST):
        p = cache / "metrics" / s / f"{m}.json"
        if p.exists():
            for v in read_json(p).values():
                rows += v or []
    rows.sort(key=lambda r: r[0])
    known = archive_obs_times([r[0] for r in rows])
    vals = np.asarray([np.nan if r[1] is None else r[1] for r in rows], dtype=float)
    keep = np.r_[True, np.diff(known) > 0]
    return known[keep], vals[keep]


def load_depth(cache: Path, s: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    known: list[np.ndarray] = []
    vals: list[np.ndarray] = []
    wts: list[np.ndarray] = []
    for m in months(DEPTH_FIRST, LAST):
        p = cache / "depth" / s / f"{m}.json"
        if not p.exists():
            continue
        for d, v in read_json(p).items():
            if not v:
                continue
            t0 = ms(date.fromisoformat(d))
            known.append(t0 + np.arange(288, dtype=np.int64) * sc.BUCKET_MS + sc.BUCKET_MS - 1)  # last ms of the bucket
            vals.append(np.asarray([np.nan if x is None else x for x in v["v"]], dtype=float))
            wts.append(np.asarray(v["n"], dtype=float))
    k = np.concatenate(known)
    o = np.argsort(k, kind="stable")
    return k[o], np.concatenate(vals)[o], np.concatenate(wts)[o]


# ---------------------------------------------------------------- sample (frozen trades with factors, no outcome)


def stage_sample(cache: Path, noa_cache: Path) -> None:
    rows: list[dict[str, Any]] = []
    tdays, _ = split_days(FIRST, LAST, noa.HOLIDAYS)
    for s in SYMS:
        t0 = time.time()
        b, vol, _ = noa.load(noa_cache, s)
        tt, tq_q, tq_b = load_taker(cache, s)
        mk, mv = load_metrics(cache, s)
        dk, dv, dw = load_depth(cache, s)
        for d in tdays:
            ck = nyse_clock(d)
            for lvl in LEVELS:
                e, _, why = find_entry(b, ck, level=lvl, vol=vol)
                if e is None:
                    continue
                te = ck.block_start + e.entry_idx * sc.BAR_MS
                imp_end = ck.block_start + (e.sweep_idx + 1) * sc.BAR_MS
                n_exp = (imp_end - ck.block_start) // sc.BAR_MS
                i0, i1 = np.searchsorted(tt, ck.block_start), np.searchsorted(tt, imp_end)
                f1 = sc.taker_shift(tt, tq_q, tq_b, ck.block_start, ck.open_at, imp_end, asof=te) if i1 - i0 == n_exp else math.nan
                f2 = sc.window_z(dk, dv, dw, te)
                f3 = sc.level_z(mk, mv, te)
                a = sc.align(e.side, f1, f2, f3)
                j = int(np.searchsorted(b.t, te))
                j24, jb = int(np.searchsorted(b.t, te - sc.DAY_MS)), int(np.searchsorted(b.t, ck.block_start))
                c24 = e.side * math.log(b.o[j] / b.o[j24]) if b.t[j24] == te - sc.DAY_MS else math.nan
                cm = e.side * math.log(b.o[j] / b.o[jb])
                rows.append(
                    {"sym": s, "day": ck.day, "level": lvl, "side": e.side, "t": te, "stop_pct": e.stop_pct}
                    | {"f1": f1, "f2": f2, "f3": f3, "a1": a[0], "a2": a[1], "a3": a[2], "c24": c24, "cm": cm}
                )
        del b, vol
        emit(f"  [sample] {s}: rows {len(rows)}, {time.time() - t0:.0f}s, rss {rss_mb():.0f} MB")
    keys = sorted(f"{r['sym']}|{r['day']}|{r['level']}|{r['side']}|{r['t']}" for r in rows)
    sha = hashlib.sha256("\n".join(keys).encode()).hexdigest()
    clean = [{k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in r.items()} for r in rows]
    write_json(cache / "sample.json", {"sha256_keys": sha, "first": FIRST.isoformat(), "last": LAST.isoformat(), "rows": clean})
    emit(f"[sample] {len(rows)} entries, sha256 of keys {sha[:16]}")


# ---------------------------------------------------------------- stage 0


def ok(r: dict[str, Any], keys: tuple[str, ...]) -> bool:
    return all(r[k] is not None for k in keys)


def stage_count(cache: Path) -> None:
    data = read_json(cache / "sample.json")
    rows = data["rows"]
    emit(
        f"# Стадія 0 (жодного результату угоди не прочитано)\nВибірка {data['first']} … {data['last']}, sha256 ключів {data['sha256_keys']}\n"
    )
    emit(
        "## Покриття факторів\n| рівень | актив | угод | F1 | F2 | F3 | усі три + контролі | IS / OOS | дат |\n|---|---|---|---|---|---|---|---|---|"
    )
    full = ("a1", "a2", "a3", "c24", "cm")
    for lvl in LEVELS:
        for s in [*SYMS, "усі"]:
            rs = [r for r in rows if r["level"] == lvl and (s == "усі" or r["sym"] == s)]
            g = [r for r in rs if ok(r, full)]
            n_is = sum(r["day"] < SPLIT for r in g)
            emit(
                f"| {lvl} | {s} | {len(rs)} | {sum(ok(r, ('a1',)) for r in rs)} | {sum(ok(r, ('a2',)) for r in rs)} | "
                f"{sum(ok(r, ('a3',)) for r in rs)} | {len(g)} | {n_is} / {len(g) - n_is} | {len({r['day'] for r in g})} |"
            )
    for lvl in LEVELS:
        g = [r for r in rows if r["level"] == lvl and ok(r, full)]
        miss = Counter(f"{r['sym']} {r['day'][:7]}" for r in rows if r["level"] == lvl and not ok(r, full))
        emit(f"\n### {lvl}: місяці з найбільшою кількістю пропусків: {miss.most_common(8)}")
        power(g, lvl)


def power(g: list[dict[str, Any]], lvl: str) -> None:
    a = np.asarray([[r[k] for k in FACTORS] for r in g], dtype=float)
    ctl = np.asarray([[r["c24"], r["cm"]] for r in g], dtype=float)
    is_ = np.asarray([r["day"] < SPLIT for r in g])
    scale = a[is_].std(axis=0, ddof=1)
    s = sc.score(a, scale)
    s1 = s / s[is_].std(ddof=1)
    emit(f"\nМасштаб факторів (SD в IS): {', '.join(f'{k} {v:.4g}' for k, v in zip(FACTORS, scale, strict=True))}")
    emit("\n| фактор | середнє | SD | p10 | p90 | середнє лонг / шорт |\n|---|---|---|---|---|---|")
    side = np.asarray([r["side"] for r in g])
    for i, k in enumerate(FACTORS):
        x = a[:, i]
        emit(
            f"| {k} | {x.mean():+.3f} | {x.std(ddof=1):.3f} | {np.quantile(x, 0.1):+.3f} | {np.quantile(x, 0.9):+.3f} | "
            f"{x[side > 0].mean():+.3f} / {x[side < 0].mean():+.3f} |"
        )
    names = [*FACTORS, "S", "c24", "cm"]
    m = np.column_stack([a, s1, ctl])
    cp = np.corrcoef(m, rowvar=False)
    rk = np.corrcoef(np.argsort(np.argsort(m, axis=0), axis=0), rowvar=False)
    emit("\nКореляція Пірсона (над діагоналлю) / Спірмена (під діагоналлю), вирівняні за угодою:")
    emit("| | " + " | ".join(names) + " |\n|---" * 1 + "|---" * len(names) + "|")
    for i, n in enumerate(names):
        cells = ["1" if i == j else f"{(cp if j > i else rk)[i, j]:+.2f}" for j in range(len(names))]
        emit(f"| {n} | " + " | ".join(cells) + " |")
    for lab, msk in (("лонги", side > 0), ("шорти", side < 0)):
        c = np.corrcoef(a[msk], rowvar=False)
        emit(f"- {lab} (n {int(msk.sum())}): r(a1,a2) {c[0, 1]:+.2f}, r(a1,a3) {c[0, 2]:+.2f}, r(a2,a3) {c[1, 2]:+.2f}")
    v = sc.vif(s1, ctl)
    dates = [r["day"] for r in g]
    icc = icc_oneway(s1, np.asarray(dates))
    sizes = list(Counter(dates).values())
    deff_s = design_effect(sizes, RHO * max(icc, 0.0))
    deff_c = design_effect(sizes, RHO)
    top = sc.expanding_top([r["t"] for r in g], s1)
    n_top = int(np.nansum(top))
    top_dates = [d for d, f in zip(dates, top, strict=True) if f == 1.0]
    deff_t = design_effect(list(Counter(top_dates).values()), RHO)
    mde_s, mde_c = sc.mde_slope(len(g), SD_R, deff=deff_s, vif_x=v), sc.mde_slope(len(g), SD_R, deff=deff_c, vif_x=v)
    mde_top = 2.8 * SD_R / math.sqrt(n_top / deff_t) if n_top else math.nan
    emit(f"\n## Потужність, {lvl} (SD(R) = {SD_R} припущено, ρ(R між активами дати) = {RHO})")
    emit(f"- угод {len(g)}, дат {len(set(dates))}, середній розмір кластера {statistics.fmean(sizes):.2f}")
    emit(f"- VIF балу S від контролів (рух 24 год, ранок) {v:.3f}; ICC балу S у межах дати {icc:+.3f}")
    emit(f"- ефект дизайну нахилу: ρ_R·ICC_S → {deff_s:.2f}; консервативно ρ_R·1 → {deff_c:.2f}")
    emit(f"- MDE нахилу на 1 SD балу: {mde_s:.3f}R (консервативно {mde_c:.3f}R) проти порогу {MDE_GATE}R")
    emit(
        f"- H2: угод у верхній третині (розширюване вікно, ≥ 100 попередніх) {n_top}, дат {len(set(top_dates))}, MDE середнього {mde_top:.3f}R"
    )
    gate = "ПРОЙДЕНО" if mde_c <= MDE_GATE else "НЕ ПРОЙДЕНО"
    emit(f"- ворота потужності (консервативне MDE ≤ {MDE_GATE}R): **{gate}**")
    by = Counter((r["sym"], "лонг" if r["side"] > 0 else "шорт") for r, f in zip(g, top, strict=True) if f == 1.0)
    emit(f"- склад верхньої третини: {dict(sorted(by.items()))}")


def main() -> None:
    root = Path.home() / ".cache/tradedesk-agents"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("fetch", "sample", "count"), required=True)
    ap.add_argument("--cache-dir", type=Path, default=root / "savage_confluence")
    ap.add_argument("--noa-cache", type=Path, default=root / "nyse_open_absorption", help="5m OHLCV, read only")
    ap.add_argument("--months", type=int, help="fetch: at most N months per symbol and kind (smoke)")
    a = ap.parse_args()
    cache = a.cache_dir.expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / f"{a.stage}.md").open("w") as fh:
        ssh.OUT["fh"] = fh
        t0 = time.time()
        if a.stage == "fetch":
            asyncio.run(fetch(cache, a.months))
        elif a.stage == "sample":
            stage_sample(cache, a.noa_cache.expanduser())
        else:
            stage_count(cache)
        emit(f"\n[{a.stage}] finished in {time.time() - t0:.0f}s, peak rss {rss_mb():.0f} MB")
        ssh.OUT["fh"] = None


if __name__ == "__main__":
    main()
