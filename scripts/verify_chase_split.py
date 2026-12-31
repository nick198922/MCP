#!/usr/bin/env python3
"""Chased entry vs a filled limit at the signal close, on the passports' history (IDEA-20261030-demo-setups-depth,
item «вхід, добраний ринком, проти заповненої лімітки», audit 01.12). Pre-registration: the card's section
«Попередня реєстрація: вхід, добраний ринком (01.12)».

    uv run python scripts/verify_chase_split.py --stage coverage            # minute data, split shares, MDE; no R
    uv run python scripts/verify_chase_split.py --stage full                # the registered test (next run)

Two registered splits (Holm over 2 for the pooled verdict): A = a 1m bar traded through the signal close from the
limit side within 10 min; B = the price went at least 0.1R past the close (added after stage 0, before any R:
A leaves only 4-8 % of trades 'not touched'; for power, not to mimic the demo).
Metric (revision 2026-12-02, after the critic's review, before any R): R_rem = passport R − the trade's mark at
t + 10 min (``cs.window_mark``: the passport's risk unit and target, revision 2 of 2026-12-02); the raw R from the
close is printed as descriptive only (under a martingale its difference is the groups' own 10-minute mark, not zero).
Verdict branches: ``cs.verdict`` / ``cs.overall``.

    uv run python scripts/verify_chase_split.py --stage null                # synthetic H0 through the passport simulator
    uv run python scripts/verify_chase_split.py --stage forward-count       # forward (b): n by setup / group, no R
    uv run python scripts/verify_chase_split.py --stage forward             # forward (b): R and Δ only from 2027-01-15;
                                                                            # writes forward-<UTC stamp>.txt, never overwrites

Forward (b), the card's paragraph «Форвард (б)» (registered 02.12): closed ``demo_trade`` rows (store opened
``mode=ro``) of the setups below, S12 only with the v4 entry (traded version v4 / v9, ``s12_demo_audit.traded_version``),
signal bar closed strictly after 2026-12-02 00:00 UTC; Δ = E[R | maker] − E[R | taker + mixed] of the journal R with
setup strata and a bootstrap over signal days; gates and rule in ``cs.fwd_gate`` / ``cs.fwd_decision``.

Trades: the demo-list samples of the close-entry setups' passports — S3, S14, S16, S38, S39, S40 from
``setup_passport/<setup>/cands`` (``verify_setup_passport.py``: top-N by turnover with the setup's floor, the demo
guard, 2021+, one trade per coin, S38 with 2 entries per bar) and S12 with the v4 entry (close of the touch bar, the
demo's v9 entry) from ``s12_modules/S12/rows`` (``verify_s12_modules.py``, sample V). R = the passport's rule B with its
costs (every entry a fill at the close). Minute bars: Binance USD-M 1m daily archive through ``rt.binance_vision``
(same venue as the passports' 1h bars); per (symbol, UTC day) only the minutes [b - 1, b + 60) around the six 4h
boundaries b are kept, one JSON file each under ``--cache-dir``/k1m (``null``: the archive has no file).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import resource
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import common_helpers as cmn  # noqa: E402
import verify_s12_modules as v12  # noqa: E402
import verify_setup_passport as vsp  # noqa: E402
from verify_liquidation_flush import Fetcher, kline_rows  # noqa: E402

from tradedesk.analytics import chase_split as cs  # noqa: E402
from tradedesk.analytics import s12_demo_audit as s12a  # noqa: E402
from tradedesk.analytics import setup_passport as sp  # noqa: E402
from tradedesk.analytics.course_s14_ema import HOUR_MS, resample  # noqa: E402
from tradedesk.analytics.liquidation_flush import holm  # noqa: E402
from tradedesk.analytics.stop_management import chi2_sf, cochran_q  # noqa: E402
from tradedesk.execution.demo_trader import DEFAULT_DB  # noqa: E402 - a read-only constant (the store path)

CACHE = Path.home() / ".cache/tradedesk-agents"
SETUPS = ("S3", "S12", "S14", "S16", "S38", "S39", "S40")  # every demo setup entering at the signal close
FOCUS = ("S12", "S3")  # named separately in the item
DAY_MS = 24 * HOUR_MS
KEEP_BEFORE, KEEP_AFTER = 1, 60  # minutes kept around each 4h boundary
SD_ASSUMED = 1.3  # R, the registered SD for the MDE (2R-target trades; the full run reports the realised SD)
EXTRA_FEE = 0.00055 - 0.0002  # taker minus maker entry fee, decimal of notional (execution/guard, orders)
N_BOOT, N_PERM, SEED = 10_000, 2_000, 20261201
# the synthetic null of Δ R_rem through the passport simulator (``--stage null``, 50 000 trades per stop, control
# variate; before any passport R): +0.0004...+0.0018R, inside the critic's 0.01R band, so the verdict centre stays 0
NULL_SHIFT = "A +0.0017R / B +0.0018R (stop 2 %), A +0.0004R / B +0.0009R (stop 4 %)"
OUT: dict[str, Any] = {}


def emit(line: str = "") -> None:
    print(line, flush=True)
    if OUT.get("f"):
        OUT["f"].write(line + "\n")


def rss() -> str:
    return f"peak RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB"


def ymd(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- samples


def _qv(a: argparse.Namespace) -> Any:
    if "qv" not in OUT:
        OUT["qv"] = vsp.s1.daily_qv(a.s1_cache, a.data_dir, vsp.s1.eligible_syms(a.data_dir))
    return OUT["qv"]


def sample(a: argparse.Namespace, setup: str) -> dict[str, np.ndarray]:
    """The setup's demo-list verdict-style sample (2021+, chain), with R (B, B15) kept but not printed by coverage."""
    if setup == "S12":
        T, _, _, _ = v12.load(a.s12_cache)
        T["tf"] = np.array(["4h"] * T["t_in"].size, dtype=object)
        floor, cap, top_n = 5e6, None, vsp.TOP_N
    else:
        T = vsp.load_rows(a.passport_cache / setup)
        floor, cap, top_n = vsp.SETUPS[setup][2], vsp.BAR_CAP.get(setup), vsp.top_n_of(setup)
    period = T["t_in"] >= vsp.PASSPORT_MS
    guard = (T["rr"] >= vsp.MIN_RR) & (T["stop_pct"] <= vsp.MAX_STOP) & (T["score"] >= vsp.MIN_SCORE)
    turn = np.nan_to_num(T["turn"], nan=-1) >= floor
    top = vsp.in_prev_day_top(T, vsp.top_n_days(_qv(a), top_n))
    V = vsp.chain(T, period & guard & turn & top, cap) & np.isfinite(T["B"])
    keys = ("sym", "side", "tf", "t_in", "stop_pct", "rr", "B", "B15", "week")
    out = {k: np.asarray(T[k])[V] for k in keys}
    # the passport's cost (R) and exit kind, descriptive (critic's round 2, item 4); S12 rows have no cost column
    out["cost"] = np.asarray(T["cost"], dtype=float)[V] if "cost" in T else np.full(int(V.sum()), math.nan)
    out["xk"] = np.asarray(T["B_k"] if "B_k" in T else T["kind"])[V]
    return out


# ---------------------------------------------------------------- minute bars


def k1m_path(cache: Path, sym: str, day: str) -> Path:
    return cache / "k1m" / sym / f"{day}.json"


def keep(rows: list[list[float]], starts: list[int]) -> list[list[float]]:
    """The minutes [t - 1, t + 60) around each entry time t of the (symbol, day): the registered sample only."""
    lo = [t - KEEP_BEFORE * cs.MINUTE_MS for t in starts]
    return [r[:5] for r in rows if any(x <= r[0] < x + (KEEP_BEFORE + KEEP_AFTER) * cs.MINUTE_MS for x in lo)]


async def fetch(cache: Path, need: dict[tuple[str, str], list[int]], workers: int) -> None:
    from tradedesk.server import build_server

    logging.getLogger("httpx").setLevel(logging.WARNING)
    _, rt = build_server()
    try:
        fx = Fetcher(rt, cache, workers)
        jobs = []
        for (s, d), starts in need.items():

            async def go(s: str = s, d: str = d, starts: list[int] = starts) -> Any:
                return keep(kline_rows((await rt.binance_vision.um_klines_daily(s, "1m", d)).data), starts)

            jobs.append((k1m_path(cache, s, d), go))
        await fx.many("klines 1m", jobs)
        emit(f"fetch: transient errors {dict(fx.errors)}; {rss()}")
    finally:
        await rt.aclose()


def minutes_of(cache: Path, sym: str, day: str) -> cs.Minutes | None:
    p = k1m_path(cache, sym, day)
    if not p.exists():
        return None
    rows = json.loads(p.read_text())
    return None if rows is None else cs.Minutes.from_rows(rows)


# ---------------------------------------------------------------- per-trade features (no R)


def features(a: argparse.Namespace, setup: str, S: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Per trade: data status, the close c, the split flags and the demo-rule class. Uses minutes after t_in only up
    to t_in + 30 min (the longest registered window)."""
    n = S["t_in"].size
    F: dict[str, list[Any]] = defaultdict(list)
    by_sym: dict[str, list[int]] = defaultdict(list)
    for i in range(n):
        by_sym[str(S["sym"][i])].append(i)
    res: list[dict[str, Any]] = [{} for _ in range(n)]
    for s, ix in sorted(by_sym.items()):
        h1, _ = vsp.load_1h_qv(a.s1_cache, a.data_dir, s)
        memo: dict[str, cs.Minutes | None] = {}
        for i in ix:
            t, side = int(S["t_in"][i]), str(S["side"][i])
            j = int(np.searchsorted(h1.t, t - HOUR_MS))
            if j >= len(h1.t) or int(h1.t[j]) != t - HOUR_MS:
                res[i] = {"status": "no_1h"}
                continue
            c = float(h1.c[j])
            d = ymd(t)
            if d not in memo:
                memo[d] = minutes_of(a.cache_dir, s, d)
            m = memo[d]
            if m is None:
                res[i] = {"status": "no_file", "c": c}
                continue
            w10, w5, w30 = (cs.window(m, t, k) for k in (10, 5, 30))
            if not cs.complete(w10, t, 10):
                res[i] = {"status": "gap", "c": c}
                continue
            stop = c * (1 - S["stop_pct"][i]) if side == "long" else c * (1 + S["stop_pct"][i])
            kind, px, _ = cs.demo_entry(side, c, stop, w10)
            prev = cs.window(m, t - cs.MINUTE_MS, 1)
            # the passport's target (inverted after-fee rr) and risk unit (revision 2 of 2026-12-02)
            rr = float(S["rr"][i])
            mk10, cl10 = cs.window_mark(side, c, stop, rr, w10)
            mk30, cl30 = cs.window_mark(side, c, stop, rr, w30) if cs.complete(w30, t, 30) else (math.nan, None)
            res[i] = {
                "status": "ok",
                "c": c,
                "stop": stop,
                "open_dev": abs(float(w10.o[0]) - c) / c,
                "prev_dev": abs(float(prev.c[0]) - c) / c if len(prev) else math.nan,
                "touch": cs.touched(side, c, w10),
                "touch_le": cs.touched(side, c, w10, strict=False),
                "touch5": cs.touched(side, c, w5) if cs.complete(w5, t, 5) else None,
                "touch30": cs.touched(side, c, w30) if cs.complete(w30, t, 30) else None,
                "touch_d": cs.touched(side, c, w10, depth=0.1 * abs(c - stop)),
                "kind": kind,
                "px": px,
                "c10": float(w10.c[-1]),
                "mark10": mk10,
                "closed10": cl10,
                "mark30": mk30,
                "closed30": cl30,
            }
    keys = (
        "status", "c", "stop", "open_dev", "prev_dev", "touch", "touch_le", "touch5", "touch30", "touch_d", "kind", "px",
        "c10", "mark10", "closed10", "mark30", "closed30",
    )  # fmt: skip
    for r in res:
        for k in keys:
            F[k].append(r.get(k))
    out = {k: np.array(v, dtype=object) for k, v in F.items()}
    for k in ("c", "stop", "open_dev", "prev_dev", "px", "c10", "mark10", "mark30"):
        out[k] = np.array([math.nan if x is None else float(x) for x in out[k]])
    return out


def entry_is_close(a: argparse.Namespace, setup: str, sym: str = "BTCUSDT") -> str:
    """Sanity: the passport detectors' entry equals the signal bar's close (S12 v4: by construction)."""
    if setup == "S12":
        return "S12 v4: entry = close of the touch bar by construction (verify_s12_modules: e = bb.c[j])"
    det, tfs, _ = vsp.SETUPS[setup]
    h1, _ = vsp.load_1h_qv(a.s1_cache, a.data_dir, sym)
    n = bad = 0
    for tf in tfs:
        tb = resample(h1, vsp.HOURS[tf])
        for sig in det(tb, tf):
            i = int(np.searchsorted(tb.t, sig.signal_ts))
            n += 1
            bad += int(abs(sig.entry - float(tb.c[i])) > 1e-9 * abs(sig.entry))
    return f"{setup} {sym}: signals {n}, entry != close {bad}"


# ---------------------------------------------------------------- stages


def mde_line(lab: str, n1: float, n0: float) -> str:
    return (
        f"{lab}: n1 {n1:.0f} / n0 {n0:.0f}; MDE80 (SD {SD_ASSUMED}R) α 0.05 {cs.mde80(SD_ASSUMED, n1, n0):.3f}R, "
        f"α 0.05/7 {cs.mde80(SD_ASSUMED, n1, n0, 0.05 / 7):.3f}R"
    )


def pooled_mde(parts: list[tuple[float, float]], alpha: float) -> float:
    w = sum(n1 * n0 / (n1 + n0) for n1, n0 in parts if n1 > 0 and n0 > 0)
    return math.inf if w <= 0 else cs.mde80(SD_ASSUMED, 1.0, 1.0, alpha) / math.sqrt(2.0) / math.sqrt(w)


def load_all(a: argparse.Namespace, setups: tuple[str, ...]) -> dict[str, tuple[dict[str, np.ndarray], dict[str, np.ndarray]]]:
    out = {}
    for s in setups:
        S = sample(a, s)
        out[s] = (S, features(a, s, S))
        emit(f"[{s}] trades {S['t_in'].size}; {rss()}")
    return out


def stage_coverage(a: argparse.Namespace, setups: tuple[str, ...]) -> None:
    samples = {s: sample(a, s) for s in setups}
    starts: dict[tuple[str, str], set[int]] = defaultdict(set)
    for S in samples.values():
        for i in range(S["t_in"].size):
            t = int(S["t_in"][i])
            starts[(str(S["sym"][i]), ymd(t))].add(t)
    need = {k: sorted(starts[k]) for k in sorted(starts)}
    emit(f"sample trades {sum(S['t_in'].size for S in samples.values())}; (symbol, day) files {len(need)}; {rss()}")
    if a.limit:
        need = dict(list(need.items())[: a.limit])
    if not a.no_fetch:
        t0 = time.time()
        asyncio.run(fetch(a.cache_dir, need, a.workers))
        emit(f"fetch wall {time.time() - t0:.0f}s for {len(need)} files")
    if a.limit:
        emit("smoke (--limit): no table")
        return
    emit("\n## sanity: entry = signal close (BTCUSDT, detector)")
    for s in setups:
        emit("  " + entry_is_close(a, s))
    emit(
        "\n## coverage (V 2021+; touch = a 1m bar traded THROUGH the close from the limit side within 10 min)\n"
        "| setup | n | 1m ok | no file | gap | open dev > 0.1 % | prev-min close dev > 0.1 % (n) | touched | at-or-through | "
        "5 min | 30 min | depth 0.1R | demo rule maker / chased / missed | IS n1/n0 | OOS n1/n0 |\n|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"
    )
    parts: dict[str, list[tuple[float, float]]] = {"2021+": [], "OOS": []}
    lines = []
    for s in setups:
        S, F = samples[s], features(a, s, samples[s])
        ok = F["status"] == "ok"
        st = Counter(F["status"])
        oos = S["t_in"] >= vsp.OOS_MS
        tch = ok & (F["touch"] == True)  # noqa: E712  (object array)
        un = ok & (F["touch"] == False)  # noqa: E712
        pv = np.isfinite(F["prev_dev"])
        kinds = Counter(F["kind"][ok])
        no = int(ok.sum()) or 1

        def sh(x: np.ndarray, m: np.ndarray) -> str:
            mm = m & np.array([v is not None for v in x])
            return f"{np.mean(x[mm].astype(bool)):.1%}" if mm.any() else "—"

        emit(
            f"| {s} | {S['t_in'].size} | {int(ok.sum())} | {st['no_file']} | {st['gap'] + st['no_1h']} | "
            f"{int((F['open_dev'][ok] > 1e-3).sum())} | {int((F['prev_dev'][pv] > 1e-3).sum())} ({int(pv.sum())}) | "
            f"{sh(F['touch'], ok)} | {sh(F['touch_le'], ok)} | {sh(F['touch5'], ok)} | {sh(F['touch30'], ok)} | {sh(F['touch_d'], ok)} | "
            f"{kinds['maker'] / no:.0%} / {kinds['chased'] / no:.0%} / {kinds['missed'] / no:.0%} | "
            f"{int((tch & ~oos).sum())}/{int((un & ~oos).sum())} | {int((tch & oos).sum())}/{int((un & oos).sum())} |"
        )
        parts["2021+"].append((float(tch.sum()), float(un.sum())))
        parts["OOS"].append((float((tch & oos).sum()), float((un & oos).sum())))
        lines.append(mde_line(f"{s} 2021+", tch.sum(), un.sum()))
        lines.append(mde_line(f"{s} OOS", (tch & oos).sum(), (un & oos).sum()))
    emit("\n## MDE80 named before the run (assumed SD 1.3R per trade, i.i.d.; the week clusters widen it)")
    for ln in lines:
        emit("  " + ln)
    for lab, p in parts.items():
        emit(f"  pooled {lab} (setup strata): MDE80 α 0.05 {pooled_mde(p, 0.05):.3f}R")
    emit(rss())


def fmt_d(r: dict[str, float]) -> str:
    return f"n {r['n1']:.0f}/{r['n0']:.0f}, Δ {r['d']:+.3f} [{r['lo']:+.3f}; {r['hi']:+.3f}], p {r['p']:.4f}"


def stage_full(a: argparse.Namespace, setups: tuple[str, ...]) -> None:
    D = load_all(a, setups)
    cols: dict[str, list[Any]] = defaultdict(list)
    for s, (S, F) in D.items():
        ok = F["status"] == "ok"
        for i in np.flatnonzero(ok):
            rb, mk, c, stop = float(S["B"][i]), float(F["mark10"][i]), float(F["c"][i]), float(F["stop"][i])
            cols["r"].append(rb)
            cols["mark"].append(mk)
            cols["rem"].append(rb - mk)  # the registered metric (revision 2026-12-02)
            cols["rem30"].append(rb - float(F["mark30"][i]))  # NaN without 30 complete minutes
            cols["closed"].append(bool(F["closed10"][i]))
            cols["b15"].append(float(S["B15"][i]) - mk if S["B15"][i] is not None else math.nan)
            cols["g"].append(bool(F["touch"][i]))
            cols["gb"].append(bool(F["touch_d"][i]))
            cols["st"].append(s)
            cols["cl"].append(int(S["week"][i]))
            cols["stwk"].append(f"{s}|{int(S['week'][i])}")
            cols["sym"].append(str(S["sym"][i]))
            cols["oos"].append(int(S["t_in"][i]) >= vsp.OOS_MS)
            cols["yr"].append(datetime.fromtimestamp(int(S["t_in"][i]) / 1000, UTC).year)
            cols["kind"].append(str(F["kind"][i]))
            cols["spct"].append(float(S["stop_pct"][i]))
            side = str(S["side"][i])
            # the passport's cost in R (its column; S12: recovered from B and the exit kind), descriptive only
            cst = float(S["cost"][i])
            cost_rec = cs.passport_cost_r(side, c, stop, rb, str(S["xk"][i]))
            cols["cost"].append(cst if math.isfinite(cst) else cost_rec)
            cols["cost_chk"].append(abs(cst - cost_rec) if math.isfinite(cst) else math.nan)
            # chase at the 10-min close with the taker fee (entry-side approx.), in the passport's risk unit
            ru = cs.passport_ru(c, stop)
            cols["chase"].append(cs.chase_r(side, c, float(F["c10"][i]), stop, rb, EXTRA_FEE, ru=ru))
    C = {k: np.array(v) for k, v in cols.items()}
    r, rem, g, g_b, st, cl = C["r"], C["rem"], C["g"], C["gb"], C["st"], C["cl"]
    sym, oos, yr, kind, stwk = C["sym"], C["oos"], C["yr"], C["kind"], C["stwk"]
    emit(
        f"\n# Chase split, full run: trades with complete minutes {r.size}; SD of R_rem {np.std(rem, ddof=1):.3f}, of R {np.std(r, ddof=1):.3f}"
    )
    emit(
        "Primary Δ = E[R_rem | touched] − E[R_rem | not touched]; R_rem = passport R (rule B, net) − mark-to-market at "
        "t+10 min (stop / target reached inside the window: the mark at that level); R and the mark per the passport's "
        "risk_unit (|c − stop| + taker fee on both prices), not capital"
    )
    chk = C["cost_chk"][np.isfinite(C["cost_chk"])]
    emit(
        f"sanity: cost recovered from B and the exit kind vs the passports' cost column: n {chk.size}, "
        f"max |diff| {np.max(chk) if chk.size else math.nan:.2e} R"
    )
    emit(f"synthetic null shift of Δ R_rem (passport simulator, --stage null; verdict centre stays 0): {NULL_SHIFT}")

    def ci(v: np.ndarray, m: np.ndarray) -> dict[str, float]:
        if not m.any():
            return {"n": 0.0, "m": math.nan, "lo": math.nan, "hi": math.nan}
        return sp.mean_ci(v[m], cl[m], n_boot=2000, seed=SEED)

    def block(v: np.ndarray, gx: np.ndarray, m: np.ndarray, lab: str, nb: int = N_BOOT) -> dict[str, float]:
        b = cs.diff_boot(v[m], gx[m], st[m], cl[m], n_boot=nb, seed=SEED)
        m1, m0 = ci(v, m & gx), ci(v, m & ~gx)
        emit(
            f"| {lab} | {fmt_d(b)} | {2.8 * b['se']:.3f} | {m1['m']:+.3f} [{m1['lo']:+.3f}; {m1['hi']:+.3f}] | "
            f"{m0['m']:+.3f} [{m0['lo']:+.3f}; {m0['hi']:+.3f}] |"
        )
        return b

    def primary(gx: np.ndarray, name: str) -> dict[str, Any]:
        emit(f"\n## Primary {name}: R_rem, pooled over setups (strata) and per setup")
        emit("| sample | Δ R_rem | MDE80 = 2.8·SE | touched | not touched |\n|---|---|---|---|---|")
        allm = np.ones(r.size, bool)
        pooled = {k: block(rem, gx, m, f"ALL {k}") for k, m in (("2021+", allm), ("IS", ~oos), ("OOS", oos))}
        for k in ("2021+", "OOS"):
            mde = 2.8 * pooled[k]["se"]
            note = "a useful effect is NOT excluded for lack of power" if mde > cs.USEFUL_R else "power enough for 0.05R"
            emit(f"realised MDE80 {k} (2.8 × cluster-bootstrap SE): {mde:.3f}R → {note}")
        emit(f"closed inside the window (R_rem = R − level): touched {int((C['closed'] & gx).sum())}, not {int((C['closed'] & ~gx).sum())}")
        emit("descriptive (known mechanical part, not the test):")
        emit(f"  raw Δ on the passport R from c: {fmt_d(cs.diff_boot(r, gx, st, cl, n_boot=2000, seed=SEED))}")
        for lab, mm in (("touched", gx), ("not touched", ~gx)):
            x = ci(C["mark"], mm)
            emit(f"  10-min mark-to-market {lab}: {x['m']:+.3f} [{x['lo']:+.3f}; {x['hi']:+.3f}]; mean stop % {np.mean(C['spct'][mm]):.4f}")
        # the costs differ between the groups under H0 too (stop %, exit kind): critic's round 2, item 4
        emit(f"  Δ cost (R, the passport's): {fmt_d(cs.diff_boot(C['cost'], gx, st, cl, n_boot=2000, seed=SEED))}")
        emit(f"  Δ gross R_rem (R_rem + cost): {fmt_d(cs.diff_boot(rem + C['cost'], gx, st, cl, n_boot=2000, seed=SEED))}")
        pl = cs.placebo_p(rem, gx, st, perm_strata=stwk, n_perm=N_PERM, seed=SEED)
        emit(
            f"  placebo (labels permuted within setup × week): Δ mean {pl['mean']:+.3f} [{pl['lo']:+.3f}; {pl['hi']:+.3f}], p {pl['p']:.4f}"
        )
        per: dict[str, dict[str, float]] = {}
        oos_d: dict[str, float] = {}
        for s in setups:
            m = st == s
            if not m.any():
                continue
            per[s] = block(rem, gx, m, f"{s} 2021+")
            block(rem, gx, m & ~oos, f"{s} IS", 2000)
            oos_d[s] = block(rem, gx, m & oos, f"{s} OOS", 2000)["d"]
        q, df, i2 = cochran_q(np.array([per[s]["d"] for s in per]), np.array([per[s]["se"] for s in per]))
        emit(f"heterogeneity over setups: Q {q:.2f}, df {df}, p {chi2_sf(q, df):.3f}, I² {i2:.0%}")
        return {"pooled": pooled, "pl": pl, "per": per, "oos": oos_d}

    res = {"A": primary(g, "A: a 1m bar traded through the close"), "B": primary(g_b, "B: 0.1R past the close")}

    emit("\n## Per setup: Holm over the 14 tests (7 setups × 2 splits, 2021+); 'effect shown' = Holm p < 0.05 and the same sign in OOS")
    keys = [(nm, s) for nm in res for s in res[nm]["per"]]
    adj = holm([res[nm]["per"][s]["p"] for nm, s in keys])
    for (nm, s), qq in zip(keys, adj, strict=True):
        d, do = res[nm]["per"][s], res[nm]["oos"][s]
        shown = qq < 0.05 and math.isfinite(do) and np.sign(do) == np.sign(d["d"]) != 0
        emit(
            f"  {nm} {s}: Δ {d['d']:+.3f} [{d['lo']:+.3f}; {d['hi']:+.3f}], p {d['p']:.4f} → Holm(14) {qq:.4f}; OOS Δ {do:+.3f} → {'effect shown' if shown else 'not shown'}"
        )

    emit("\n## Secondary (descriptive): chase vs skip vs maker — the question for execution/")
    for nm, gx in (("A", g), ("B", g_b)):
        m = ~gx & ~C["closed"]
        x = ci(C["chase"], m)
        emit(
            f"  {nm} not touched: R of a chase at the 10-min close + taker fee {x['m']:+.3f} [{x['lo']:+.3f}; {x['hi']:+.3f}] (vs 0 = skip), n {x['n']:.0f}"
        )
    for lab in ("maker", "chased", "missed"):
        m = kind == lab
        x, y = ci(r, m), ci(rem, m)
        emit(f"  demo rule {lab}: n {x['n']:.0f}, passport R {x['m']:+.3f} [{x['lo']:+.3f}; {x['hi']:+.3f}], R_rem {y['m']:+.3f}")
    m = kind == "chased"
    if m.any():
        x = ci(C["chase"], m)
        emit(
            f"  demo rule chased at the 10-min close with taker fee (approx.): {x['m']:+.3f} [{x['lo']:+.3f}; {x['hi']:+.3f}] (vs 0 = skip)"
        )
        dm = (kind == "maker") | m
        v = np.where(kind == "maker", r, C["chase"])
        emit(
            "  maker R − chased R (at its own price + fee): "
            + fmt_d(cs.diff_boot(v[dm], kind[dm] == "maker", st[dm], cl[dm], n_boot=2000, seed=SEED))
        )

    emit("\n## Sensitivity on R_rem (all reported; none chooses the verdict)")
    for key in ("touch_le", "touch5", "touch30"):
        gg, mm = [], []
        for _S, F in D.values():
            ok = F["status"] == "ok"
            for i in np.flatnonzero(ok):
                mm.append(F[key][i] is not None)
                gg.append(bool(F[key][i]))
        gm, mk = np.array(gg), np.array(mm)
        v = C["rem30"] if key == "touch30" else rem  # a 30-min split is marked at t + 30 min
        mk &= np.isfinite(v)
        emit(f"  {key}: " + fmt_d(cs.diff_boot(v[mk], gm[mk], st[mk], cl[mk], n_boot=2000, seed=SEED)))
    b15 = C["b15"]
    fin = np.isfinite(b15)
    cut = np.quantile(rem, 0.99)
    for nm, gx in (("A", g), ("B", g_b)):
        emit(f"  {nm} cost stress B15: " + fmt_d(cs.diff_boot(b15[fin], gx[fin], st[fin], cl[fin], n_boot=2000, seed=SEED)))
        k = rem < cut
        emit(f"  {nm} without the top 1 % of trades by R_rem: " + fmt_d(cs.diff_boot(rem[k], gx[k], st[k], cl[k], n_boot=2000, seed=SEED)))
        for y in sorted(set(yr.tolist())):
            m = yr == y
            emit(f"  {nm} {y}: " + fmt_d(cs.diff_boot(rem[m], gx[m], st[m], cl[m], n_boot=1000, seed=SEED)))
    for nm, gx in (("A", g), ("B", g_b)):
        per_asset(nm, gx, rem, st, cl, sym, oos)

    emit("\n## Verdict per the registration (R_rem, pooled 2021+; Holm over the two splits; branch order in cs.verdict)")
    hp = holm([v["pooled"]["2021+"]["p"] for v in res.values()])
    vs = []
    for (nm, v), q in zip(res.items(), hp, strict=True):
        p, do = v["pooled"]["2021+"], v["pooled"]["OOS"]["d"]
        vv = cs.verdict(p["d"], p["lo"], p["hi"], q, do)
        vs.append(vv)
        emit(f"{nm}: Δ {p['d']:+.3f} [{p['lo']:+.3f}; {p['hi']:+.3f}], p {p['p']:.4f} → Holm {q:.4f}; OOS Δ {do:+.3f} → {vv}")
    emit(f"overall: {cs.overall(vs)}")
    emit(rss())


def per_asset(nm: str, g: np.ndarray, r: np.ndarray, st: np.ndarray, cl: np.ndarray, sym: np.ndarray, oos: np.ndarray) -> None:
    emit(f"\n## Per asset (5a), split {nm}")
    ds, ses, names = [], [], []
    for s_ in sorted(set(sym.tolist())):
        m = sym == s_
        if (m & g).sum() >= 10 and (m & ~g).sum() >= 10:
            b = cs.diff_boot(r[m], g[m], st[m], cl[m], n_boot=500, seed=SEED)
            ds.append(b["d"])
            ses.append(b["se"])
            names.append(s_)
    if len(ds) >= 3:
        q, df, i2 = cochran_q(np.array(ds), np.array(ses))
        emit(f"  assets with ≥ 10 per group: {len(ds)}; Cochran Q {q:.1f}, df {df}, p {chi2_sf(q, df):.3f}, I² {i2:.0%}")
        o = np.argsort(ds)
        emit(
            "  lowest Δ: "
            + ", ".join(f"{names[k]} {ds[k]:+.2f}" for k in o[:5])
            + "; highest: "
            + ", ".join(f"{names[k]} {ds[k]:+.2f}" for k in o[-5:])
        )
    isd = {}
    for s_ in sorted(set(sym.tolist())):
        m = (sym == s_) & ~oos
        if (m & g).sum() >= 5 and (m & ~g).sum() >= 5:
            isd[s_] = cs.stratified_diff(r[m], g[m], st[m])
    if len(isd) >= 8:
        top = set(sorted(isd, key=lambda k: -isd[k])[: max(1, len(isd) // 4)])
        mt = oos & np.isin(sym, list(top))
        mr = oos & np.isin(sym, [k for k in isd if k not in top])
        emit(
            f"  persistence: IS top quarter by Δ ({len(top)} assets) OOS "
            + fmt_d(cs.diff_boot(r[mt], g[mt], st[mt], cl[mt], n_boot=1000, seed=SEED))
        )
        emit("  the rest OOS " + fmt_d(cs.diff_boot(r[mr], g[mr], st[mr], cl[mr], n_boot=1000, seed=SEED)))


def _null_d(v: np.ndarray, g: np.ndarray) -> str:
    b = cs.diff_boot(v, g, np.zeros(v.size), np.arange(v.size), n_boot=1000, seed=SEED)
    return f"{b['d']:+.4f} [{b['lo']:+.4f}; {b['hi']:+.4f}]"


def stage_null(a: argparse.Namespace, _setups: tuple[str, ...]) -> None:
    """The synthetic H0 through the passport simulator (``cs.null_sim``): no market data, no passport R. Δ of R_rem,
    of the control-variate estimate R_rem − Y (same expectation, smaller variance), of the old code's R_rem, of the
    cost and of the gross R_rem, for the two registered splits."""
    emit(
        f"synthetic H0: arithmetic random walk, daily vol 4.5 %, rr 2 gross, rule B, Fees(); trades alternate long / short; "
        f"6 ticks a minute in the first hour, {a.null_ticks_hour} an hour after it"
    )
    emit(
        "| stop | split | n touched/not | Δ R_rem | Δ (R_rem − Y) | Δ old code | Δ cost | Δ gross R_rem |\n|---|---|---|---|---|---|---|---|"
    )
    for stop in (0.02, 0.04):
        t = time.time()
        z = cs.null_sim(stop, a.null_n, seed=SEED, ticks_hour=a.null_ticks_hour)
        for nm in ("gA", "gB"):
            g = z[nm]
            cells = [_null_d(v, g) for v in (z["rem"], z["rem"] - z["y"], z["rem_old"], z["cost"], z["rem"] + z["cost"])]
            emit(f"| {stop:.0%} | {nm[1]} | {int(g.sum())}/{int((~g).sum())} | " + " | ".join(cells) + " |")
        old = {nm: cs.stratified_diff(z["rem_old"] - z["rem"], z[nm], np.zeros(z["r"].size)) for nm in ("gA", "gB")}
        emit(f"  paired shift of the old code (R_rem old − new), A {old['gA']:+.4f}R, B {old['gB']:+.4f}R")
        emit(
            f"  stop {stop:.0%}: n {z['r'].size}, mean R {np.mean(z['r']):+.4f}, closed in 10 min {int(z['closed'].sum())}, {time.time() - t:.0f}s; {rss()}"
        )


# ---------------------------------------------------------------- forward (b): the demo journal (registered 02.12)

FWD_COLS = "link_id, setup, timeframe, signal_ts, status, closed_ts, opened_ts, entry_kind, version, rest_until"


def fwd_rows(a: argparse.Namespace, *, blind: bool) -> list[dict[str, Any]]:
    """``demo_trade`` rows of the close-entry setups from a read-only connection. ``blind``: ``r_multiple`` is replaced
    by a 0.0 placeholder in SQL (NULL stays NULL), so the count stage never holds a journal R."""
    r_col = "CASE WHEN r_multiple IS NULL THEN NULL ELSE 0.0 END" if blind else "r_multiple"
    con = cmn.connect_ro(a.db)
    try:
        con.row_factory = sqlite3.Row
        marks = ",".join("?" * len(cs.FWD_SETUPS))
        q = f"SELECT {FWD_COLS}, {r_col} AS r_multiple FROM demo_trade WHERE setup IN ({marks})"  # noqa: S608 - fixed text
        return [dict(r) for r in con.execute(q, cs.FWD_SETUPS)]
    finally:
        con.close()


def fwd_split(rows: list[dict[str, Any]], now_ms: int) -> dict[str, list[dict[str, Any]]]:
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by[cs.fwd_classify(r, now_ms=now_ms)].append(r)
    return by


def fwd_count_table(fwd: list[dict[str, Any]]) -> tuple[int, int]:
    emit("| сетап | maker | taker | mixed | taker + mixed | разом |")
    emit("|---|---|---|---|---|---|")
    tot: Counter[str] = Counter()
    for s in cs.FWD_SETUPS:
        c = Counter(str(r["entry_kind"]) for r in fwd if r["setup"] == s)
        tot.update(c)
        emit(f"| {s} | {c['maker']} | {c['taker']} | {c['mixed']} | {c['taker'] + c['mixed']} | {sum(c.values())} |")
    ch = tot["taker"] + tot["mixed"]
    emit(f"| **разом** | {tot['maker']} | {tot['taker']} | {tot['mixed']} | {ch} | {tot['maker'] + ch} |")
    return tot["maker"], ch


def fwd_header(a: argparse.Namespace, now_ms: int, rows: list[dict[str, Any]], by: dict[str, list[dict[str, Any]]]) -> tuple[int, int]:
    emit(f"now {datetime.fromtimestamp(now_ms / 1000, UTC):%Y-%m-%d %H:%M} UTC; store {a.db} (read-only); rows of the setups {len(rows)}")
    emit(
        f"sample: setups {', '.join(cs.FWD_SETUPS)} (S12: traded version v4 / v9, s12_demo_audit.traded_version), status 'closed', "
        f"r_multiple not NULL, closed by now, signal bar closed strictly after {ymd(cs.FWD_FROM_MS)} 00:00 UTC (signal_ts + timeframe)"
    )
    emit(
        f"gates: n >= {cs.FWD_MIN_N} closed and >= {cs.FWD_MIN_GROUP} per group; reading on / after {ymd(cs.FWD_READ_MS)}, "
        f"fallback {ymd(cs.FWD_FALLBACK_MS)} (below the gates then: descriptive only)"
    )
    emit()
    emit("### Forward sample (n only)")
    nm, nc = fwd_count_table(by.get("forward", []))
    g = cs.fwd_gate(nm, nc, now_ms=now_ms)
    emit()
    emit(f"gate status at now: {g.status}; met {g.met}; missing: total {g.short_n}, maker {g.short_maker}, taker + mixed {g.short_chased}")
    eta = cs.fwd_eta(nm, nc, now_ms=now_ms)
    days = (now_ms - cs.FWD_FROM_MS) / DAY_MS
    pace = f"pace since cutoff {days:.1f} days: maker {nm / days:.2f}/day, taker + mixed {nc / days:.2f}/day" if days > 0 else "no pace yet"
    eta_s = "unknown (a group has no trade yet)" if eta is None else ymd(eta)
    emit(f"descriptive ETA of the gates at the average pace: {eta_s} ({pace})")
    if eta is not None:
        read = max(eta, cs.FWD_READ_MS)
        emit(
            f"expected reading: {ymd(read) if read < cs.FWD_FALLBACK_MS else ymd(cs.FWD_FALLBACK_MS) + ' (fallback, descriptive if below the gates)'}"
        )
    emit()
    seen = by.get("seen", [])
    sm = sum(1 for r in seen if r["entry_kind"] == "maker")
    emit(
        f"seen before the registration (signal bar closed at / before the cutoff; descriptive only): maker {sm}, taker + mixed {len(seen) - sm}"
    )
    s12 = Counter(
        f"{v} ({src})" for r in by.get("forward", []) if r["setup"] == "S12" for v, src in [s12a.traded_version(r, now_ms=now_ms)]
    )
    emit(f"S12 forward trades by traded version (source): {dict(sorted(s12.items()))}")
    pending = Counter(
        str(r["setup"]) for r in by.get("not closed", []) if r["status"] == "open" and (cs.fwd_signal_close(r) or 0) > cs.FWD_FROM_MS
    )
    emit(f"open now with signal after the cutoff (not counted): {sum(pending.values())} {dict(sorted(pending.items()))}")
    excl = {k: len(v) for k, v in sorted(by.items()) if k not in ("forward", "seen")}
    emit(f"left out by reason: {excl}")
    emit(rss())
    return nm, nc


def stage_forward_count(a: argparse.Namespace, _setups: tuple[str, ...]) -> None:
    """n by setup and group and the shortfall to the gates; the journal R is never read (placeholder in SQL)."""
    now_ms = int(time.time() * 1000)
    rows = fwd_rows(a, blind=True)
    fwd_header(a, now_ms, rows, fwd_split(rows, now_ms))


def _fwd_arrays(rs: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    r = np.array([float(x["r_multiple"]) for x in rs])
    mk = np.array([bool(cs.fwd_group(x["entry_kind"])) for x in rs], dtype=bool)
    st = np.array([str(x["setup"]) for x in rs])
    dy = np.array([int(x["signal_ts"]) // DAY_MS for x in rs], dtype=np.int64)  # UTC day of the signal bar's open
    return r, mk, st, dy


def stage_forward(a: argparse.Namespace, _setups: tuple[str, ...]) -> None:
    """The registered forward reading. Before the date gate (or below the n gates before the fallback) it prints n
    only; afterwards Δ maker − (taker + mixed), its day-clustered CI and the decision; seen trades descriptive."""
    now_ms = int(time.time() * 1000)
    rows = fwd_rows(a, blind=True)
    by = fwd_split(rows, now_ms)
    nm, nc = fwd_header(a, now_ms, rows, by)
    if not cs.fwd_gate(nm, nc, now_ms=now_ms).may_show_r:
        emit()
        emit("R and Δ are not printed: the registered date / n gate does not allow a reading yet.")
        return
    by = fwd_split(fwd_rows(a, blind=False), now_ms)  # the same classification, now with the journal R
    fwd = by.get("forward", [])
    r, mk, st, dy = _fwd_arrays(fwd)
    out = cs.fwd_read(r, mk, st, dy, now_ms=now_ms)
    g = out["gate"]
    emit()
    emit(f"### Forward reading ({g.status}); journal R from the actual fill (chase price and fees included), on risk_usd, not capital")
    emit(f"Δ = E[R | maker] − E[R | taker + mixed], strata by setup: {fmt_d(out)}; clusters (signal days) {out['k']:.0f}")
    emit(f"decision: {out['decision']}")
    emit(f"descriptive raw means: maker {r[mk].mean():+.3f}R (n {mk.sum()}), taker + mixed {r[~mk].mean():+.3f}R (n {(~mk).sum()})")
    emit()
    emit("| сетап (описово) | n maker | E[R] maker | n taker+mixed | E[R] taker+mixed |")
    emit("|---|---|---|---|---|")
    for s in cs.FWD_SETUPS:
        m1, m0 = (st == s) & mk, (st == s) & ~mk
        f = lambda m: f"{r[m].mean():+.3f}" if m.any() else "—"  # noqa: E731
        emit(f"| {s} | {m1.sum()} | {f(m1)} | {m0.sum()} | {f(m0)} |")
    seen = by.get("seen", [])
    if seen:
        r2, mk2, st2, dy2 = _fwd_arrays(seen)
        b = cs.diff_boot(r2, mk2, st2, dy2, n_boot=cs.FWD_N_BOOT, seed=cs.FWD_SEED)
        emit()
        emit(f"seen before the registration (descriptive only, no decision): {fmt_d(b)}")
    emit(rss())


def out_path(cache_dir: Path, stage: str, tag: str, now_s: float) -> Path:
    """Output file of a stage. ``forward`` gets a UTC timestamp in the name (and ``main`` opens it exclusively), so a
    rerun never replaces the registered reading (the first run on / after the reading date); the others overwrite."""
    if stage == "forward":
        return cache_dir / f"{tag}-{datetime.fromtimestamp(now_s, UTC):%Y%m%d-%H%M%S}.txt"
    return cache_dir / f"{tag}.txt"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("coverage", "full", "null", "forward-count", "forward"), required=True)
    ap.add_argument("--db", type=Path, default=Path(DEFAULT_DB), help="forward stages: the store, opened read-only")
    ap.add_argument("--null-n", type=int, default=50_000, help="null stage: synthetic trades per stop")
    ap.add_argument("--null-ticks-hour", type=int, default=60, help="null stage: ticks per hour after the first hour")
    ap.add_argument("--setups", default=",".join(SETUPS))
    ap.add_argument("--cache-dir", type=Path, default=CACHE / "chase_split")
    ap.add_argument("--passport-cache", type=Path, default=CACHE / "setup_passport")
    ap.add_argument("--s12-cache", type=Path, default=CACHE / "s12_modules/S12")
    ap.add_argument("--s1-cache", type=Path, default=CACHE / "course_s14_ema")
    ap.add_argument("--data-dir", type=Path, default=CACHE / "funding_crowding")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0, help="coverage smoke: fetch the first N (symbol, day) files only")
    ap.add_argument("--no-fetch", action="store_true")
    a = ap.parse_args()
    setups = tuple(s for s in a.setups.split(",") if s)
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{a.stage}{'_smoke' if a.limit or (a.stage == 'null' and a.null_n < 50_000) else ''}"
    now_s = time.time()
    path = out_path(a.cache_dir, a.stage, tag, now_s)
    try:
        f = path.open("x" if a.stage == "forward" else "w")
    except FileExistsError:
        print(f"refusing to overwrite an earlier forward output {path}; run again in a second", file=sys.stderr)
        return 2
    with f:
        OUT["f"] = f
        emit(f"# verify_chase_split --stage {a.stage} ({datetime.fromtimestamp(now_s, UTC):%Y-%m-%d %H:%M} UTC); setups {setups}")
        stages = {"coverage": stage_coverage, "full": stage_full, "null": stage_null}
        stages |= {"forward-count": stage_forward_count, "forward": stage_forward}
        stages[a.stage](a, setups)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
