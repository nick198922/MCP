"""Savage Traderrr's factors as a score on NYSE-open POC trades (IDEA-20261208-savage-confluence), Binance USD-M BTC,
ETH, SOL, NYSE days 2023-02-01 .. 2026-11-30. The card's «Попередня реєстрація» fixes every rule. Stages:

    uv run python scripts/verify_savage_confluence.py --stage fetch [--months N]
    uv run python scripts/verify_savage_confluence.py --stage sample
    uv run python scripts/verify_savage_confluence.py --stage count
    uv run python scripts/verify_savage_confluence.py --stage report
    uv run python scripts/verify_savage_confluence.py --stage etf --etf-file /home/tradedesk/private/data/coinglass/etf_flows_bitcoin.json.gz

``fetch`` caches the inputs; ``sample`` freezes the trades (entries of verify_nyse_open_absorption.find_entry, no exit)
with their factors and controls; ``count`` (stage 0) prints coverage, factor-factor correlations and the MDE. None of
these computes an exit or reads an outcome. ``report`` (item 2) is the one registered run with outcomes: it checks the
sha256 of the frozen sample against the registered one, exits every entry with ``manage(e, day)`` and runs H1, H2, the
placebo, Holm and the labelled secondary checks.

Inputs: 5m klines (OHLC, volume) of ``nyse_open_absorption/k5m`` (read only); taker-buy 5m klines
(``rt.binance_vision.um_klines_taker_monthly``), ``metrics`` (``um_metrics_ratios_daily``: count_long_short_ratio, plus
OI and OI value to time each daily file by its own stamp lag, ``_metrics_lag``) and
``bookDepth`` (``um_book_depth_daily``) of data.binance.vision, compacted per symbol-month under --cache-dir.
No keys, no orders.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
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
from _metrics_lag import MetricsLags
from common_helpers import needs_fetch, read_json, rss_mb, write_json
from verify_session_stop_hunt import RHO, emit, fmt_ci

from tradedesk.analytics import savage_confluence as sc
from tradedesk.analytics.bcx1_leader import icc_oneway
from tradedesk.analytics.liquidation_flush import cluster_bootstrap_ci, cluster_bootstrap_p, holm, without_top_days
from tradedesk.analytics.nyse_open_absorption import find_entry, manage, nyse_clock, split_days
from tradedesk.analytics.per_asset import heterogeneity, permutation_q, permute_within
from tradedesk.analytics.session_stop_hunt import design_effect
from tradedesk.analytics.stop_management import cochran_q
from tradedesk.core.errors import ProviderError

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
FIRST, LAST, SPLIT = date(2023, 2, 1), date(2026, 11, 30), "2025-01-01"
DEPTH_FIRST, METRICS_FIRST = date(2023, 1, 1), date(2022, 12, 31)
LEVELS = ("poc", "edge")  # registered sample first; "edge" is the secondary sample of the card
SD_R = 1.2  # conservative: the card says ~1.1, the 07.12 report measured SD(R net) 1.08 on the edge variant
MDE_GATE = 0.15  # the H1 slope threshold of the card
CLSR = 5  # index of count_long_short_ratio in parse_metrics_ratios_zip rows
OI, OI_CACHED = 1, 2  # sum_open_interest (value follows) in parse_metrics_ratios_zip rows / in the cached rows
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
            # create_ms, count_long_short_ratio, OI, OI value (the last two time the file: _metrics_lag)
            return [[int(r[0]), *(None if r[j] != r[j] else r[j] for j in (CLSR, OI, OI + 1))] for r in rows]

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


def load_metrics(cache: Path, s: str, bar_t: np.ndarray, bar_c: np.ndarray, lags: MetricsLags) -> tuple[np.ndarray, np.ndarray]:
    """(observation ms, count_long_short_ratio) sorted by observation, one value per time. Each daily file is timed by
    its own stamp lag against the 5m closes ``bar_t`` / ``bar_c`` (``lags``: ``MetricsLags(sc.BAR_MS)``; a file with an
    undecided lag is left out, and ``lags`` records it and the files cached without OI for the report)."""
    known: list[np.ndarray] = []
    vals: list[np.ndarray] = []
    for m in months(METRICS_FIRST, LAST):
        p = cache / "metrics" / s / f"{m}.json"
        if p.exists():
            for d, v in read_json(p).items():
                obs = lags.times(f"{s} {d}", v, OI_CACHED, bar_t, bar_c) if v else None
                if obs is not None:
                    known.append(obs)
                    vals.append(np.asarray([np.nan if r[1] is None else r[1] for r in v], dtype=float))
    if not known:
        return np.zeros(0, dtype=np.int64), np.zeros(0)
    k, x = np.concatenate(known), np.concatenate(vals)
    o = np.argsort(k, kind="stable")
    k, x = k[o], x[o]
    keep = np.r_[True, np.diff(k) > 0]
    return k[keep], x[keep]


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
    lags = MetricsLags(sc.BAR_MS)
    for s in SYMS:
        t0 = time.time()
        b, vol, _ = noa.load(noa_cache, s)
        tt, tq_q, tq_b = load_taker(cache, s)
        mk, mv = load_metrics(cache, s, b.t, b.c, lags)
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
    for line in lags.lines():  # F3 (count_long_short_ratio) rests on these times
        emit(f"[sample] {line}")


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


# ---------------------------------------------------------------- item 2: the one registered run with outcomes

REG_SHA = "89cce397f40c900e3eb7d797fda63bbdc309ae0b1bb5cd9601e33a4660939790"  # stage 0, committed with the registration
SEED, N_BOOT, N_PLACEBO, N_BOOT2, N_PERM = 20261208, 10_000, 1_000, 2_000, 2_000
FULL = ("a1", "a2", "a3", "c24", "cm")
SQUEEZE = {"2025-10-10", "2025-10-11"}
ETF = Path.home() / "private/data/coinglass/etf_flows_bitcoin.json.gz"


def key(r: dict[str, Any]) -> str:
    return f"{r['sym']}|{r['day']}|{r['level']}|{r['side']}|{r['t']}"


def outcomes(rows: list[dict[str, Any]], noa_cache: Path) -> None:
    """Exit of every frozen entry with ``manage(e, day)`` at its defaults; stops if an entry is not reproduced."""
    by_key = {key(r): r for r in rows}
    seen: set[str] = set()
    tdays, _ = split_days(FIRST, LAST, noa.HOLIDAYS)
    for s in SYMS:
        t0 = time.time()
        b, vol, _ = noa.load(noa_cache, s)
        for d in tdays:
            ck = nyse_clock(d)
            for lvl in LEVELS:
                e, day, _ = find_entry(b, ck, level=lvl, vol=vol)
                if e is None or day is None:
                    continue
                k = f"{s}|{ck.day}|{lvl}|{e.side}|{ck.block_start + e.entry_idx * sc.BAR_MS}"
                if k not in by_key:
                    raise SystemExit(f"entry {k} is not in the frozen sample")
                res = manage(e, day)
                by_key[k] |= {"r_gross": res.r_gross, "cost_r": res.cost_r, "r_net": res.r_net, "exit": res.exit_kind}
                seen.add(k)
        del b, vol
        emit(f"  [report] {s}: exits {len(seen)}, {time.time() - t0:.0f}s, rss {rss_mb():.0f} MB")
    if seen != set(by_key):
        raise SystemExit(f"{len(set(by_key) - seen)} frozen entries were not reproduced")


def col(g: list[dict[str, Any]], k: str) -> np.ndarray:
    return np.asarray([r[k] for r in g], dtype=float)


def design(g: list[dict[str, Any]], x: np.ndarray, controls: bool = True) -> np.ndarray:
    cols = [np.ones(len(g)), x] + ([col(g, "c24"), col(g, "cm")] if controls else [])
    return np.column_stack(cols)


def scaled(g: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(S / SD_IS(S), aligned factors / SD_IS, IS mask): every scale from the in-sample days only."""
    a = np.asarray([[r[k] for k in FACTORS] for r in g], dtype=float)
    is_ = np.asarray([r["day"] < SPLIT for r in g])
    scale = a[is_].std(axis=0, ddof=1)
    s = sc.score(a, scale)
    return s / s[is_].std(ddof=1), a / scale, is_


def beta(g: list[dict[str, Any]], x: np.ndarray, *, controls: bool = True, n_boot: int = N_BOOT2, y: str = "r_gross") -> dict[str, float]:
    return sc.cluster_bootstrap_coef(col(g, y), design(g, x, controls), [r["day"] for r in g], n_boot=n_boot, seed=SEED)


def bline(label: str, g: list[dict[str, Any]], x: np.ndarray, **kw: Any) -> dict[str, float]:
    if len(g) < 30:
        emit(f"| {label} | {len(g)} | — | — | — | — | — |")
        return {"b": math.nan}
    b = beta(g, x, **kw)
    emit(
        f"| {label} | {len(g)} | {len({r['day'] for r in g})} | {b['b']:+.3f} | {fmt_ci((b['lo'], b['hi']))} | {b['p']:.4f} | "
        f"{statistics.fmean(col(g, 'r_gross')):+.3f} / {statistics.fmean(col(g, 'r_net')):+.3f} |"
    )
    return b


def mline(
    label: str, g: list[dict[str, Any]], key_: str = "r_net", n_boot: int = N_BOOT2
) -> tuple[float, tuple[float, float] | None, float | None]:
    if not g:
        emit(f"| {label} | 0 | — | — | — | — | — |")
        return math.nan, None, None
    v, d = list(col(g, key_)), [r["day"] for r in g]
    m, ci, p = (
        statistics.fmean(v),
        cluster_bootstrap_ci(v, d, n_boot=n_boot, seed=SEED),
        cluster_bootstrap_p(v, d, n_boot=n_boot, seed=SEED),
    )
    gr = statistics.fmean(col(g, "r_gross"))
    emit(f"| {label} | {len(g)} | {len(set(d))} | {gr:+.3f} | {m:+.3f} | {fmt_ci(ci)} | {p if p is None else round(p, 4)} |")
    return m, ci, p


def stage_report(cache: Path, noa_cache: Path) -> None:
    data = read_json(cache / "sample.json")
    rows = data["rows"]
    sha = hashlib.sha256("\n".join(sorted(key(r) for r in rows)).encode()).hexdigest()
    emit(
        f"# Прогін п. 2 (один, за реєстрацією)\nsha256 ключів: файл {data['sha256_keys'][:16]}, перераховано {sha[:16]}, зареєстровано {REG_SHA[:16]}"
    )
    if not (sha == data["sha256_keys"] == REG_SHA):
        raise SystemExit("the frozen sample differs from the registered one: stop")
    outcomes(rows, noa_cache)
    write_json(cache / "report_rows.json", {"rows": rows})
    old = cache.parent / "nyse_open_absorption" / "trades.json"
    if old.exists():
        ref = {
            (r["sym"], r["day"]): r["r_gross"] for r in read_json(old)["rows"] if r["var"] == "вхід на POC блока" and r["anchor"] == "nyse"
        }
        poc_all = [r for r in rows if r["level"] == "poc"]
        dif = [abs(ref[(r["sym"], r["day"])] - r["r_gross"]) for r in poc_all if (r["sym"], r["day"]) in ref]
        mx = max(dif, default=math.nan)
        emit(f"Звірка з trades.json картки nyse-open-absorption (POC): знайдено {len(dif)} з {len(poc_all)}, max |ΔR gross| {mx:.2e}")

    g = [r for r in rows if r["level"] == "poc" and ok(r, FULL)]
    s1, af, is_ = scaled(g)
    dates = [r["day"] for r in g]
    emit(f"\nОсновна вибірка: POC, {len(g)} угод, {len(set(dates))} дат, IS {int(is_.sum())} / OOS {int((~is_).sum())}")
    emit(f"- витрати в R: медіана {statistics.median(col(g, 'cost_r')):.3f}, середнє {statistics.fmean(col(g, 'cost_r')):.3f}")
    emit(f"- виходи: {dict(Counter(r['exit'] for r in g))}")

    # H1
    y, X = col(g, "r_gross"), design(g, s1)
    h1 = sc.cluster_bootstrap_coef(y, X, dates, n_boot=N_BOOT, seed=SEED)
    ism = list(is_)
    h1_is = sc.cluster_bootstrap_coef(y[is_], X[is_], [d for d, m in zip(dates, ism, strict=True) if m], n_boot=N_BOOT, seed=SEED)
    h1_oos = sc.cluster_bootstrap_coef(y[~is_], X[~is_], [d for d, m in zip(dates, ism, strict=True) if not m], n_boot=N_BOOT, seed=SEED)
    codes = np.asarray([SYMS.index(r["sym"]) for r in g])
    rng = np.random.default_rng(SEED)
    null = np.empty(N_PLACEBO)
    for i in range(N_PLACEBO):
        xp = X.copy()
        xp[:, 1] = permute_within(s1, codes, rng)
        null[i] = sc.ols(y, xp)[1]
    p_plc = (1 + int(np.sum(null >= h1["b"]))) / (N_PLACEBO + 1)
    emit("\n## H1: R gross = α + β·S + γ1·c24 + γ2·cm (β на 1 SD балу, CI — бутстреп кластерами за датою, 10 000)")
    emit("| вибірка | n | β | 95 % CI | p (β > 0) |\n|---|---|---|---|---|")
    for lab, b, n in (("усі", h1, len(g)), ("IS (< 2025-01-01)", h1_is, int(is_.sum())), ("OOS (≥ 2025-01-01)", h1_oos, int((~is_).sum()))):
        emit(f"| {lab} | {n} | {b['b']:+.3f} | {fmt_ci((b['lo'], b['hi']))} | {b['p']:.4f} |")
    emit(
        f"- плацебо (S переставлено між датами в межах активу, {N_PLACEBO}): β_перест середнє {null.mean():+.3f}, p95 {np.quantile(null, 0.95):+.3f}; p_плацебо {p_plc:.4f}"
    )
    coef = sc.ols(y, X)
    emit(f"- коефіцієнти повної моделі: α {coef[0]:+.3f}, β {coef[1]:+.3f}, γ_c24 {coef[2]:+.3f}, γ_cm {coef[3]:+.3f}")

    # H2
    top = sc.expanding_top([r["t"] for r in g], s1)
    gt = [r for r, f in zip(g, top, strict=True) if f == 1.0]
    gb = [r for r, f in zip(g, top, strict=True) if f == 0.0]
    emit(f"\n## H2: верхня третина S (розширюване вікно, ≥ 100 попередніх угод), E[R net], бутстреп кластерами за датою\n{HDR2}")
    m2, ci2, p2 = mline("верхня третина", gt, n_boot=N_BOOT)
    mline("решта (нижні дві третини)", gb, n_boot=N_BOOT)
    mline(
        f"без прапорця (перші угоди, < 100 попередніх): {int(np.isnan(top).sum())}", [r for r, f in zip(g, top, strict=True) if np.isnan(f)]
    )
    ph = holm([h1["p"], p2 if p2 is not None else 1.0])
    emit(f"\n**Holm (H1, H2):** сирі p {h1['p']:.4f}, {p2}; скориговані {ph[0]:.4f}, {ph[1]:.4f}")

    sign_ok = np.sign(h1_is["b"]) == np.sign(h1_oos["b"])
    kill = h1["hi"] < MDE_GATE or not sign_ok
    h1_ok = h1["b"] >= MDE_GATE and ph[0] < 0.05 and sign_ok and p_plc <= 0.05
    h2_ok = ci2 is not None and ci2[0] > 0 and ph[1] < 0.05
    code = "✗" if kill else "✓" if (h1_ok and h2_ok) else "≈" if h1_ok else "◯"
    why = (
        f"β {h1['b']:+.3f} [{h1['lo']:+.3f}, {h1['hi']:+.3f}] (поріг +{MDE_GATE}), знак IS {h1_is['b']:+.3f} / OOS {h1_oos['b']:+.3f}, "
        f"p_H1 Holm {ph[0]:.4f}, p_плацебо {p_plc:.4f}; H2 E[R net] {m2:+.3f} {fmt_ci(ci2)}, p_H2 Holm {ph[1]:.4f}"
    )
    emit(f"\n**Вердикт за реєстрацією: {code}** — {why}" + ("; критерій «вбити» спрацював" if kill else ""))

    secondary(g, s1, af, is_, top, rows)


HDR2 = "| група | n | дат | E[R gross] | E[R net] | 95 % CI net | p (> 0) |\n|---|---|---|---|---|---|---|"
BHDR = "| варіант | n | дат | β | 95 % CI | p (β > 0) | E[R gross] / E[R net] |\n|---|---|---|---|---|---|---|"


def secondary(
    g: list[dict[str, Any]], s1: np.ndarray, af: np.ndarray, is_: np.ndarray, top: np.ndarray, rows: list[dict[str, Any]]
) -> None:
    emit(f"\n## Вторинне (без права на ✓; бутстреп {N_BOOT2})\n{BHDR}")
    side = col(g, "side")
    for i, k in enumerate(FACTORS):
        bline(f"лише {k} / SD_IS", g, af[:, i])
    for lab, m in (("лонги", side > 0), ("шорти", side < 0), ("лише BTC", np.asarray([r["sym"] == "BTCUSDT" for r in g]))):
        bline(lab, [r for r, f in zip(g, m, strict=True) if f], s1[m])
    bline("без контролів", g, s1, controls=False)
    bline("S на R net (замість gross)", g, s1, y="r_net")
    keep = np.asarray([r["day"] not in SQUEEZE for r in g])
    bline("без 2025-10-10/11", [r for r, f in zip(g, keep, strict=True) if f], s1[keep])
    _, _, drop = without_top_days(list(col(g, "r_gross")), [r["day"] for r in g], 10)
    keep = np.asarray([r["day"] not in set(drop) for r in g])
    bline("без 10 найкращих дат (Σ R gross)", [r for r, f in zip(g, keep, strict=True) if f], s1[keep])
    ge = [r for r in rows if r["level"] == "edge" and ok(r, FULL)]
    se, _, _ = scaled(ge)
    bline("вибірка «межа блока» (масштаби з її IS; MDE 0.156 > 0.15, описово)", ge, se)

    emit(f"\n### Верхня третина: стійкість\n{HDR2}")
    gt = [r for r, f in zip(g, top, strict=True) if f == 1.0]
    for mult in (1.5, 2.0):
        mline(f"витрати × {mult:g}", [{**r, "r_net": r["r_gross"] - mult * r["cost_r"]} for r in gt])
    _, _, drop = without_top_days(list(col(gt, "r_net")), [r["day"] for r in gt], 10)
    mline("без 10 найкращих дат", [r for r in gt if r["day"] not in set(drop)])
    mline("без 2025-10-10/11", [r for r in gt if r["day"] not in SQUEEZE])
    mline("IS", [r for r in gt if r["day"] < SPLIT])
    mline("OOS", [r for r in gt if r["day"] >= SPLIT])
    edges = np.quantile(s1, [1 / 3, 2 / 3])
    for lab, lo, hi in (
        ("терциль S за всією вибіркою: нижній", -np.inf, edges[0]),
        ("середній", edges[0], edges[1]),
        ("верхній", edges[1], np.inf),
    ):
        mline(lab, [r for r, x in zip(g, s1, strict=True) if lo < x <= hi])

    per_asset(g, s1, is_, top)
    etf(g, s1)


def per_asset(g: list[dict[str, Any]], s1: np.ndarray, is_: np.ndarray, top: np.ndarray) -> None:
    emit(f"\n## По активах\n{BHDR}")
    codes = np.asarray([SYMS.index(r["sym"]) for r in g])
    bs, ses, b_is, b_oos = [], [], [], []
    for i, s in enumerate(SYMS):
        m = codes == i
        sub = [r for r, f in zip(g, m, strict=True) if f]
        b = bline(s, sub, s1[m])
        bs.append(b["b"])
        ses.append((b["hi"] - b["lo"]) / 3.92)
        mi, mo = m & is_, m & ~is_
        b_is.append(float(sc.ols(col(g, "r_gross")[mi], design([r for r, f in zip(g, mi, strict=True) if f], s1[mi]))[1]))
        b_oos.append(float(sc.ols(col(g, "r_gross")[mo], design([r for r, f in zip(g, mo, strict=True) if f], s1[mo]))[1]))
    q, df, i2 = cochran_q(np.asarray(bs), np.asarray(ses))
    y, X = col(g, "r_gross"), design(g, s1)
    n_i = np.bincount(codes, minlength=len(SYMS))

    def spread(c: np.ndarray) -> float:
        bb = np.asarray([sc.ols(y[c == i], X[c == i])[1] for i in range(len(SYMS))])
        w = n_i / n_i.sum()
        return float(np.sum(n_i * (bb - np.sum(w * bb)) ** 2))

    obs = spread(codes)
    rng = np.random.default_rng(SEED)
    clus = np.unique([r["day"] for r in g], return_inverse=True)[1]
    null = np.asarray([spread(permute_within(codes, clus, rng)) for _ in range(N_PERM)])
    p_perm = (1 + int(np.sum(null >= obs))) / (N_PERM + 1)
    emit(f"- β: Cochran Q {q:.2f}, df {df}, I² {i2:.0%}; перестановка міток активів у межах дати ({N_PERM}): p {p_perm:.4f}")
    rn, names, dates = list(col(g, "r_net")), [r["sym"] for r in g], [r["day"] for r in g]
    h, pq = heterogeneity(rn, names), permutation_q(rn, names, dates, seed=SEED)
    emit(f"- E[R net]: Q {h['q']:.2f}, df {h['df']}, p {h['p']}, I² {h['i2']:.0%}; перестановка в межах дати p {pq['p']}")
    rank_is = sorted(range(len(SYMS)), key=lambda i: -b_is[i])
    emit("- сталість β (IS → OOS): " + ", ".join(f"{SYMS[i]} {b_is[i]:+.3f} → {b_oos[i]:+.3f}" for i in rank_is))
    emit(f"  найкращий в IS {SYMS[rank_is[0]]}: місце в OOS {sorted(range(len(SYMS)), key=lambda i: -b_oos[i]).index(rank_is[0]) + 1} з 3")
    emit(f"\n### По активах: верхня третина, E[R net]\n{HDR2}")
    for s in SYMS:
        mline(s, [r for r, f in zip(g, top, strict=True) if f == 1.0 and r["sym"] == s])


def stage_etf(cache: Path, path: Path) -> None:
    """Descriptive part only, on the outcomes saved by ``report`` (no exit is recomputed, no test is rerun)."""
    rows = read_json(cache / "report_rows.json")["rows"]
    g = [r for r in rows if r["level"] == "poc" and ok(r, FULL)]
    s1, _, _ = scaled(g)
    etf(g, s1, path)


def etf(g: list[dict[str, Any]], s1: np.ndarray, path: Path = ETF) -> None:
    """Descriptive: yesterday's US spot BTC ETF net flow (the last CoinGlass day strictly before the trade day)."""
    if not path.exists():
        emit(f"\nETF: файлу {path} нема, пропущено")
        return
    with gzip.open(path) as fh:
        flows = sorted((int(x["timestamp"]), float(x.get("flow_usd") or 0.0)) for x in json.load(fh)["data"])
    ft = np.asarray([f[0] for f in flows], dtype=np.int64)
    out = []
    for r, x in zip(g, s1, strict=True):
        j = int(np.searchsorted(ft, ms(date.fromisoformat(r["day"])), side="left")) - 1
        if j >= 0 and ms(date.fromisoformat(r["day"])) - ft[j] <= 4 * sc.DAY_MS:
            out.append((r, x, r["side"] * flows[j][1]))
    first = datetime.fromtimestamp(flows[0][0] / 1000, UTC).date()
    emit(f"\n## Описово: вчорашній потік ETF BTC × сторона угоди (з {first}), угод {len(out)}")
    if len(out) < 60:
        return
    fl = np.asarray([o[2] for o in out])
    emit(f"- кореляція з S: {np.corrcoef(fl, np.asarray([o[1] for o in out]))[0, 1]:+.3f}")
    e = np.quantile(fl, [1 / 3, 2 / 3])
    emit(HDR2)
    for lab, lo, hi in (
        ("потік проти угоди (нижня третина)", -np.inf, e[0]),
        ("середня", e[0], e[1]),
        ("потік за угодою (верхня)", e[1], np.inf),
    ):
        mline(lab, [o[0] for o in out if lo < o[2] <= hi])


def main() -> None:
    root = Path.home() / ".cache/tradedesk-agents"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("fetch", "sample", "count", "report", "etf"), required=True)
    ap.add_argument("--etf-file", type=Path, default=ETF, help="CoinGlass BTC ETF flows (the owner's private data)")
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
        elif a.stage == "count":
            stage_count(cache)
        elif a.stage == "etf":
            stage_etf(cache, a.etf_file.expanduser())
        else:
            stage_report(cache, a.noa_cache.expanduser())
        emit(f"\n[{a.stage}] finished in {time.time() - t0:.0f}s, peak rss {rss_mb():.0f} MB")
        ssh.OUT["fh"] = None


if __name__ == "__main__":
    main()
