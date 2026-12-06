"""Demo shorts vs a placebo on the same candle, every closed trade to 29.11 (protocol v2), plus the BTC-regime split
(IDEA-20261030-demo-setups-depth, card section «Попередня реєстрація — демо проти плацебо: усі шорти до 29.11 і
режим BTC (06.12)»).

    uv run python scripts/verify_demo_vs_placebo_all.py --stage counts [--write-manifest PATH]
    uv run python scripts/verify_demo_vs_placebo_all.py --stage smoke [--sample 2]
    uv run python scripts/verify_demo_vs_placebo_all.py --stage fetch      # warms the candle cache, prints no R
    uv run python scripts/verify_demo_vs_placebo_all.py --stage run

The placebo construction, K, statistics, Holm and gates are those of ``scripts/verify_demo_vs_placebo.py`` (protocol
v2), reused unchanged; this script fixes the groups (setup, side, timeframe), the window, ``now``, the descriptive
rows and the regime split. Demo rows are read over a ``mode=ro`` SQLite connection; candles come through the runtime
providers (``rt.exchanges``: Bybit, paged, rate-limited, paced) into the per-file JSON cache of the earlier runs.
``counts`` / ``smoke`` / ``fetch`` print no R, no Δ and no P&L. Read-only public data: nothing here places, changes or
cancels an order.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py
import demo_vs_backtest as dvb
import verify_demo_vs_placebo as P

from tradedesk.analytics import btc_ema_regime as ber
from tradedesk.analytics import demo_placebo as dp
from tradedesk.analytics import short_setups_demo as ss
from tradedesk.analytics.liquidation_flush import holm
from tradedesk.analytics.per_asset import persistence
from tradedesk.analytics.setup_signals import TF_MS
from tradedesk.execution.demo_trader import DEFAULT_DB, hold_ms  # read-only constants

# group -> (setup, side, timeframes). Registered 2026-12-06: S14 short 1d (30-day hold) is not in the Δ sample.
SHORTS = {
    "S38": ("S38", "short", ("4h",)),
    "S39": ("S39", "short", ("4h",)),
    "S12s": ("S12", "short", ("4h",)),
    "S14s": ("S14", "short", ("4h",)),
}
LONGS = {"S3l": ("S3", "long", ("4h", "1d")), "S14l": ("S14", "long", ("4h",)), "S12l": ("S12", "long", ("4h",))}
SIGNAL_BEFORE = "2026-11-29T12:00"  # registered: signal_ts < this UTC minute (placebo horizon 4h + 7 d ends 12-06 12:00)
NOW_MS = 1_796_576_400_000  # registered: 2026-12-06 17:00 UTC (≥ the last placebo horizon, before the registration commit)
BTC = "BTC/USDT:USDT"
BTC_DAYS = 220  # daily bars before the first signal: EMA50 + 10-bar slope need 60, the rest is warm-up
DAY_MS = P.DAY_MS
REPO = Path(__file__).resolve().parent.parent
MANIFEST = REPO / "docs/verification/data/2026-12-06-demo-vs-placebo-all-manifest.json"
DEFAULT_CACHE = P.DEFAULT_CACHE  # the same candles as the 18.11 / 28.11 / 30.11 runs
DEFAULT_OUT = "~/.cache/tradedesk-agents/demo-vs-placebo/run_all_1206"
CELLS = ("above/up", "above/down", "below/up", "below/down", "undefined")


def ms(s: str) -> int:
    return P.cutoff_ms(s)


def in_group(r: dict[str, Any], spec: tuple[str, str, tuple[str, ...]]) -> bool:
    return r["setup"] == spec[0] and r["side"] == spec[1] and r["timeframe"] in spec[2]


def all_rows(db: str) -> list[dict[str, Any]]:
    setups = tuple(sorted({v[0] for v in (*SHORTS.values(), *LONGS.values())}))
    return P.read_rows(db, setups)


def first_blocking(rows: list[dict[str, Any]]) -> int | None:
    return min((int(r["signal_ts"]) for r in rows if str(r["status"]) not in dp.TERMINAL), default=None)


def group_window(rows: list[dict[str, Any]], key: str, spec: tuple, before: int | None) -> tuple[list, list, list, int]:
    """(closed, other terminal, blocking, boundary) of one group; ``before`` None = the group's first blocking signal
    (or the registered now when nothing blocks): every closed row signalled before it."""
    mine = [{**r, "group": key} for r in rows if in_group(r, spec)]
    b = before if before is not None else (first_blocking(mine) or NOW_MS)
    c, o, bl = dp.select_signal_window(mine, (spec[0],), b)
    return c, o, bl, b


def manifest_rows(closed: list[dict[str, Any]], other: list[dict[str, Any]]) -> dict[str, Any]:
    rel = lambda rs: [{**r, "setup": r["group"]} for r in rs]  # noqa: E731
    return ss.sample_manifest(rel(closed), rel(other), tuple(SHORTS))


def main_window(db: str) -> tuple[list[dict], list[dict], list[dict]]:
    rows = all_rows(db)
    c, o, bl = [], [], []
    for k, spec in SHORTS.items():
        a, b, d, _ = group_window(rows, k, spec, ms(SIGNAL_BEFORE))
        c += a
        o += b
        bl += d
    return c, o, bl


def counts(db: str, write_manifest: Path | None) -> int:
    """Counts and hashes only (no R, no Δ, no P&L, no network)."""
    rows = all_rows(db)
    print(f"now {P.iso(int(time.time() * 1000))} UTC; registered now {P.iso(NOW_MS)} UTC; main window signal_ts < {SIGNAL_BEFORE} UTC")
    closed, other, block = main_window(db)
    for k, spec in SHORTS.items():
        c = [r for r in closed if r["group"] == k]
        print(
            f"  {k} {spec}: closed {len(c)}, other terminal {dict(Counter(str(r['status']) for r in other if r['group'] == k))}, "
            f"blocking {sum(r['group'] == k for r in block)}; days {len({int(r['signal_ts']) // DAY_MS for r in c})}, "
            f"weeks {len({dp.week_key(int(r['signal_ts'])) for r in c})}, version {dict(Counter(str(r.get('version')) for r in c))}, "
            f"entry_kind {dict(Counter(str(r.get('entry_kind')) for r in c))}, gold {sum(dp.is_gold(r['symbol']) for r in c)}"
        )
        if c:
            hz = dp.placebo_horizon_end(c, TF_MS, hold_ms)
            print(
                f"     signals {P.iso(int(c[0]['signal_ts']))} … {P.iso(max(int(r['signal_ts']) for r in c))} UTC; placebo horizon {P.iso(hz or 0)} UTC"
            )
        dc, _, dbl, bnd = group_window(rows, k, spec, None)
        print(
            f"     D1 (all closed before the first blocking signal {P.iso(bnd)} UTC): closed {len(dc)}, days {len({int(r['signal_ts']) // DAY_MS for r in dc})}"
        )
    for k, spec in LONGS.items():
        dc, _, _, bnd = group_window(rows, k, spec, None)
        print(f"  {k} {spec}: closed before {P.iso(bnd)} UTC {len(dc)}, tf {dict(Counter(r['timeframe'] for r in dc))}")
    s14d = [r for r in rows if r["setup"] == "S14" and r["side"] == "short" and r["timeframe"] == "1d"]
    print(f"  S14 short 1d (out of the Δ sample): rows {len(s14d)}, statuses {dict(Counter(str(r['status']) for r in s14d))}")
    doc = {"protocol": "demo vs placebo v2, all shorts to 29.11 (2026-12-06)", "signal_before_utc": SIGNAL_BEFORE,
           "line": "link_id|status|closed_ts|r_multiple (closed rows, sorted by link_id)", "groups": manifest_rows(closed, other)}  # fmt: skip
    for k, m in doc["groups"].items():
        print(f"  manifest {k}: n_closed {m['n_closed']}, other {len(m['other_terminal'])}, sha256 {m['sha256'][:16]}")
    if write_manifest is not None:
        write_manifest.parent.mkdir(parents=True, exist_ok=True)
        write_manifest.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"  manifest written -> {write_manifest}")
    return 0


async def btc_regimes(rows: list[dict[str, Any]], cache: Path, now: int) -> tuple[dict[str, str], int]:
    """link_id -> regime label at entry (signal bar close), from Bybit BTC daily bars through the provider (cached)."""
    rt, b, fetch, _ = P.open_sources(cache)
    try:
        first = min(int(r["signal_ts"]) for r in rows) // DAY_MS * DAY_MS - BTC_DAYS * DAY_MS
        bars = dvb.to_bars(await fetch(BTC, "1d", first, now // DAY_MS * DAY_MS - 1), DAY_MS)
        above, slope = ber.ema_regimes(bars)
        t = [int(x) for x in bars.t]
        out = {
            str(r["link_id"]): ber.regime_label(ber.regime_at(t, above, slope, int(r["signal_ts"]) + TF_MS[r["timeframe"]], DAY_MS))
            for r in rows
        }
        return out, len(b.missing)
    finally:
        await rt.aclose()


def d1_rows(db: str) -> list[dict[str, Any]]:
    rows = all_rows(db)
    out = []
    for k, spec in SHORTS.items():
        out += group_window(rows, k, spec, None)[0]
    return out


def long_rows(db: str) -> list[dict[str, Any]]:
    rows = all_rows(db)
    out = []
    for k, spec in LONGS.items():
        out += group_window(rows, k, spec, None)[0]
    return out


def smoke(db: str, cache: Path, sample: int) -> int:
    """Coverage only on the last ``sample`` trades of each group; regime cell counts of every sample (no R)."""
    closed, _, block = main_window(db)
    if block:
        print("refused: blocking rows in the main window")
        return 2
    pick = []
    for k in SHORTS:
        pick += [r for r in closed if r["group"] == k][-sample:]
    t0 = time.time()
    got, meta = asyncio.run(P.collect(pick, cache, NOW_MS, (1.0,), P.day_span(closed)))
    print(
        f"sample {len(pick)} trades {time.time() - t0:.0f}s, perps {meta['perps']}, failures {meta['n_missing']}, peak RSS {cmn.rss_mb():.0f} MB"
    )
    for r in got:
        pl = r.get("placebo", [])
        print(
            f"  {r['setup']} {r['side']} {r['symbol'].split('/')[0]:<10} {P.iso(r['signal_ts'])} status {r['status']}, pool {r.get('pool_n')}, "
            f"k_atr {'ok' if r.get('k_atr') else '—'}, placebo K=10 {dict(Counter(p['1.0']['status'] for p in pl))}"
        )
    print(f"estimate: {len(closed)} trades x {meta['trades_s'] / max(1, len(pick)):.1f}s after the turnover step")
    d1, lg = d1_rows(db), long_rows(db)
    reg, miss = asyncio.run(btc_regimes(closed + d1 + lg, cache, NOW_MS))
    for name, rs in (("main shorts", closed), ("D1 shorts", d1), ("longs", lg)):
        by = Counter((r["group"], reg[str(r["link_id"])]) for r in rs)
        print(
            f"  regime cells {name}: "
            + "; ".join(f"{g} " + ",".join(f"{c} {by[(g, c)]}" for c in CELLS if by[(g, c)]) for g in sorted({r["group"] for r in rs}))
        )
    print(f"  BTC daily failures {miss}")
    return 0


def check_manifest(closed: list[dict], other: list[dict]) -> list[str]:
    try:
        reg = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"manifest {MANIFEST} absent or unreadable"]
    return ss.manifest_diff(reg.get("groups", {}), manifest_rows(closed, other))


def fetch_stage(db: str, cache: Path) -> int:
    """Warm the candle cache for the main window and D1 (the same requests as ``run``); prints failures only."""
    closed, _, block = main_window(db)
    if block:
        print("refused: blocking rows in the main window")
        return 2
    seen = {str(r["link_id"]) for r in closed}
    rows = closed + [r for r in d1_rows(db) if str(r["link_id"]) not in seen]
    got, meta = asyncio.run(P.collect(rows, cache, NOW_MS, (1.0,), P.day_span(rows)))
    st = Counter(r["status"] for r in got)
    print(
        f"fetched {len(got)} trades; trade statuses {dict(st)}; failures {meta['n_missing']} {meta.get('missing_split')}; peak RSS {cmn.rss_mb():.0f} MB"
    )
    return 0


# ---------------------------------------------------------------- report


def g(v: float | None) -> str:
    return "—" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:+.3f}"


def plain_line(name: str, vals: list[float], days: list[int]) -> str:
    """Mean with a day-clustered bootstrap CI (≥ 10 days) of plain values (demo R or placebo R)."""
    if not vals:
        return f"  {name:<44} n   0"
    s = dp.summarize(vals, days, n_boot=P.N_BOOT, seed=P.SEED)
    ci = f"[{s['ci'][0]:+.3f}; {s['ci'][1]:+.3f}]" if s["ci"] is not None and s["clusters"] >= 10 else "(< 10 днів: без CI)"
    return f"  {name:<44} n {s['n']:>3} дн {s['clusters']:>3}  mean {g(s['mean'])} {ci}  sum {sum(vals):+.1f}R"


def regime_block(title: str, ds: list[tuple[float, int, dict]], reg: dict[str, str]) -> list[str]:
    out = [f"  -- {title}"]
    cell = lambda x: reg.get(str(x[2]["link_id"]), "undefined")  # noqa: E731
    sel: list[tuple[str, Callable[[str], bool]]] = [(c, lambda z, c=c: z == c) for c in CELLS]
    sel += [("close above EMA50", lambda z: z.startswith("above")), ("close below EMA50", lambda z: z.startswith("below")),
            ("EMA50 slope up", lambda z: z.endswith("/up")), ("EMA50 slope down", lambda z: z.endswith("/down"))]  # fmt: skip
    for nm, f in sel:
        xs = [x for x in ds if f(cell(x))]
        if not xs:
            out.append(f"  {nm:<20} n   0")
            continue
        out.append(P.line_v2(f"Δ {nm}", xs)[0])
        out.append(plain_line(f"   R демо {nm}", [x[2]["r_demo"] for x in xs], [x[1] for x in xs]))
        out.append(plain_line(f"   R плацебо K=10 {nm}", [x[2]["r_demo"] - x[0] for x in xs], [x[1] for x in xs]))
    return out


def describe(name: str, rows: list[dict[str, Any]], ds: list[tuple[float, int, dict]], pick: Callable[..., list]) -> list[str]:
    out = []
    rd = [x[2]["r_demo"] for x in ds]
    out.append(
        f"  {name}: R демо {sum(rd) / len(rd):+.3f} (сума {sum(rd):+.1f}R), плацебо K=10 {sum(x[2]['r_demo'] - x[0] for x in ds) / len(ds):+.3f}, n {len(ds)}"
    )
    days = sorted({x[1] for x in ds})
    half = days[len(days) // 2]
    best = ss.best_cluster([x[0] for x in ds], [x[1] for x in ds])
    lines = [
        (f"{name} K=3", pick(k=P.K_MAIN)),
        (f"{name} без плацебо 'open'", pick(skip_open=True)),
        (f"{name} Δ_sim (монета сигналу в моделі)", pick(sim=True)),
        (f"{name} Δ_sim комісії x1.5", pick(fee="1.5", sim=True)),
        (f"{name} без топ-3 |Δ|", sorted(ds, key=lambda x: -abs(x[0]))[3:]),
        (f"{name} без топ-5 Δ", [ds[i] for i in ss.without_top([x[0] for x in ds], 5)]),
        (f"{name} без найкращого дня ({P.iso(best * DAY_MS)[:10]})", [x for x in ds if x[1] != best]),
        (f"{name} перша половина днів", [x for x in ds if x[1] < half]),
        (f"{name} друга половина днів", [x for x in ds if x[1] >= half]),
        (f"{name} без XAUT / PAXG (угоди і пул)", [x for x in pick(key="placebo_ng") if not dp.is_gold(x[2]["symbol"])]),
        (f"{name} R демо − модель монети сигналу", [(x[2]["r_demo"] - x[2]["sim_signal"]["1.0"]["r"], x[1], x[2]) for x in ds if x[2]["sim_signal"]["1.0"]["r"] is not None]),
    ]  # fmt: skip
    for v, xs in sorted(Counter(str(x[2]["version"]) for x in ds).items()):
        lines.append((f"{name} версія {v} ({xs})", [x for x in ds if str(x[2]["version"]) == v]))
    for nm, xs in lines:
        out.append(P.line_v2(nm, xs)[0] if xs else f"  {nm:<40} n   0")
    out.append(P.leave_one_day(name, ds))
    by_c: dict[str, list[float]] = defaultdict(list)
    for x in ds:
        by_c[x[2]["symbol"].split("/")[0]].append(x[0])
    bigc = {c: v for c, v in by_c.items() if len(v) >= 3}
    q = P.cochran(bigc)
    out.append(
        f"  {name} монет {len(by_c)}; з ≥ 3 угодами {len(bigc)}: "
        + ", ".join(f"{c} n{len(v)} {sum(v) / len(v):+.2f}" for c, v in sorted(bigc.items()))
        + (f"; Cochran Q {q[0]:.2f} df {q[1]}, I² {q[2]:.2f}" if q else "")
    )
    return out


def persist_line(name: str, ds: list[tuple[float, int, dict]]) -> str:
    days = sorted({x[1] for x in ds})
    half = days[len(days) // 2]
    p = persistence(
        [x[0] for x in ds], [x[2]["symbol"].split("/")[0] for x in ds], [x[1] for x in ds], [x[1] < half for x in ds], min_n_is=2
    )
    keep = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in p.items() if not isinstance(v, list | dict)}
    return f"  5a persistence {name} (IS = перша половина днів, монети з ≥ 2 IS-угодами): {keep}"


def report(
    rows: list[dict[str, Any]], d1: list[dict[str, Any]], longs: list[dict[str, Any]], reg: dict[str, str], meta: dict[str, Any]
) -> list[str]:  # noqa: PLR0915
    pools = [int(r["pool_n"]) for r in rows if r.get("pool_n") is not None]
    out = [
        f"demo vs placebo v2, all shorts: signal_ts < {SIGNAL_BEFORE} UTC, now {P.iso(NOW_MS)} UTC ({NOW_MS}), K main {P.K_WIDE}",
        f"run at {P.iso(int(meta['run_wall_ms']))} UTC; perps {meta.get('perps')}; pool {min(pools)} … {max(pools)}; BTC daily failures {meta.get('btc_missing')}",
        "usable / excluded: " + ", ".join(f"{k} {sum(r['group'] == k and r['status'] == 'ok' for r in rows)} / {sum(r['group'] == k and r['status'] != 'ok' for r in rows)}" for k in SHORTS),
        f"placebo statuses (K=10): {dict(Counter(p['1.0']['status'] for r in rows if r['status'] == 'ok' for p in r['placebo']))}",
        *P.failures_lines(meta),
        "\nОсновне (Δ = R демо − середнє R десяти плацебо; boot — кластерний бутстреп за днем; t — CR1, df G−1):",
    ]  # fmt: skip
    main_ds = P.deltas(rows, P.K_WIDE)
    grp = lambda k: [x for x in main_ds if x[2]["group"] == k]  # noqa: E731
    stats = {}
    for k in SHORTS:
        txt, sm, td = P.line_v2(k, grp(k))
        stats[k] = (sm, td)
        out.append(txt)
    elig = [k for k in SHORTS if stats[k][0]["n"] >= P.MIN_N and stats[k][0]["clusters"] >= 10 and stats[k][1]["p_gt0"] is not None]
    adj = dict(zip(elig, holm([max(stats[k][0]["p_gt0"], stats[k][1]["p_gt0"]) for k in elig]), strict=True)) if elig else {}
    out.append(
        "Вердикти: "
        + ", ".join(
            f"{k} {dp.verdict_v2(*stats[k], min_n=P.MIN_N, mde_max=P.MDE_MAX, band=P.BAND, p_holm=adj.get(k))}"
            + (
                f" (Holm p {adj[k]:.3f}, family {len(elig)}, MDE80 max {max(stats[k][0]['mde80'], stats[k][1]['mde80']):.3f})"
                if k in adj
                else ""
            )
            for k in SHORTS
        )
    )
    for k in SHORTS:
        a, b = stats[k][0]["mde80"], stats[k][1]["mde80"]
        need = ss.days_to_gate(None if a is None or b is None else max(a, b), int(stats[k][0]["clusters"]))
        out.append(f"  {k}: днів сигналу {stats[k][0]['clusters']}, до воріт MDE80 ≤ 0.30R ≈ {'—' if need is None else need} днів")
    out.append("\nОписово (жоден рядок не вердикт):")
    for k in SHORTS:
        ds = grp(k)
        if ds:
            out += describe(
                k,
                rows,
                ds,
                lambda k_=k, **kw: [x for x in P.deltas(rows, kw.pop("k", P.K_WIDE), kw.pop("fee", "1.0"), **kw) if x[2]["group"] == k_],
            )
    out.append(P.line_v2("усі шорти разом (pooled)", main_ds)[0])
    out.append(plain_line("усі шорти: R демо", [x[2]["r_demo"] for x in main_ds], [x[1] for x in main_ds]))
    out.append(plain_line("усі шорти: R плацебо K=10", [x[2]["r_demo"] - x[0] for x in main_ds], [x[1] for x in main_ds]))
    out.append(persist_line("усі шорти", main_ds))
    out.append("\nD1 (описово): усі закриті до першого незакритого сигналу групи; плацебо, чий горизонт ще не настав, — за ринком на now:")
    d1_ds = P.deltas(d1, P.K_WIDE)
    for k in SHORTS:
        xs = [x for x in d1_ds if x[2]["group"] == k]
        out.append(P.line_v2(f"D1 {k}", xs)[0])
        new = [x for x in xs if int(x[2]["signal_ts"]) >= ms(SIGNAL_BEFORE)]
        out.append(P.line_v2(f"D1 {k} лише сигнали ≥ {SIGNAL_BEFORE}", new)[0] if new else f"  D1 {k} нових n 0")
    out.append(P.line_v2("D1 усі шорти", d1_ds)[0])
    out.append(f"D1 placebo statuses: {dict(Counter(p['1.0']['status'] for r in d1 if r['status'] == 'ok' for p in r['placebo']))}")
    out.append("\nРежим BTC (1d close vs EMA50, нахил EMA50 за 10 днів; на закритті сигнальної свічки; описово):")
    out.append(f"  клітинки, основне вікно: {dict(Counter(reg.get(str(x[2]['link_id'])) for x in main_ds))}")
    for k in SHORTS:
        out += regime_block(f"{k} (основне вікно)", grp(k), reg)
    out += regime_block("усі шорти (основне вікно)", main_ds, reg)
    out += regime_block("D1 усі шорти", d1_ds, reg)
    out.append("\nЛонги: R демо за режимом (без плацебо), усі закриті до першого незакритого сигналу групи:")
    for k in [*LONGS, "усі лонги"]:
        lr = [r for r in longs if k == "усі лонги" or r["group"] == k]
        lr = [r for r in lr if r.get("r_multiple") is not None]
        out.append(plain_line(f"{k} усі", [float(r["r_multiple"]) for r in lr], [int(r["signal_ts"]) // DAY_MS for r in lr]))
        for c in CELLS:
            xs = [r for r in lr if reg.get(str(r["link_id"])) == c]
            if xs:
                out.append(plain_line(f"{k} {c}", [float(r["r_multiple"]) for r in xs], [int(r["signal_ts"]) // DAY_MS for r in xs]))
    return out


def run(db: str, cache: Path, out_dir: Path) -> int:
    wall = int(time.time() * 1000)
    if wall < NOW_MS:
        print(f"refused: the registered now {P.iso(NOW_MS)} UTC is in the future")
        return 2
    closed, other, block = main_window(db)
    print(f"main window: closed {len(closed)}, other {dict(Counter(str(r['status']) for r in other))}, blocking {len(block)}", flush=True)
    if block:
        print("refused: blocking rows in the main window")
        return 2
    hz = dp.placebo_horizon_end(closed, TF_MS, hold_ms)
    if hz is not None and NOW_MS < hz:
        print(f"refused: now before the last placebo horizon {P.iso(hz)} UTC")
        return 2
    diff = check_manifest(closed, other)
    if diff:
        print("refused: the sample differs from the registered manifest:")
        for d in diff:
            print(f"  {d}")
        return 2
    print("manifest: match", flush=True)
    seen = {str(r["link_id"]) for r in closed}
    d1_src = d1_rows(db)
    extra = [r for r in d1_src if str(r["link_id"]) not in seen]
    got, meta = asyncio.run(P.collect(closed + extra, cache, NOW_MS, (1.0, 1.5), P.day_span(closed + extra)))
    grp_of = {str(r["link_id"]): r["group"] for r in closed + extra}
    for r in got:
        r["group"] = grp_of[str(r["link_id"])]
        r["timeframe"] = r["tf"]
    main = [r for r in got if r["link_id"] in seen]
    d1_ids = {str(r["link_id"]) for r in d1_src}
    d1 = [r for r in got if r["link_id"] in d1_ids]
    longs = long_rows(db)
    reg, meta["btc_missing"] = asyncio.run(btc_regimes(main + d1 + longs, cache, NOW_MS))
    for r in got:
        r["btc_regime"] = reg.get(str(r["link_id"]))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "rows.json").write_text(
        json.dumps({"now_ms": NOW_MS, "signal_before": SIGNAL_BEFORE, "meta": meta, "rows": got, "btc_regime": reg}, default=str),
        encoding="utf-8",
    )
    txt = "\n".join(report(main, d1, longs, reg, meta))
    (out_dir / "report.txt").write_text(txt + "\n", encoding="utf-8")
    print(f"report -> {out_dir / 'report.txt'} ({len(txt.splitlines())} lines); peak RSS {cmn.rss_mb():.0f} MB")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", choices=("counts", "smoke", "fetch", "run"), required=True)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--cache-dir", default=DEFAULT_CACHE)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--sample", type=int, default=2)
    ap.add_argument("--write-manifest", default=None)
    a = ap.parse_args(argv)
    cache = Path(a.cache_dir).expanduser()
    if a.stage == "counts":
        return counts(a.db, Path(a.write_manifest) if a.write_manifest else None)
    if a.stage == "smoke":
        return smoke(a.db, cache, a.sample)
    if a.stage == "fetch":
        return fetch_stage(a.db, cache)
    return run(a.db, cache, Path(a.out).expanduser())


if __name__ == "__main__":
    sys.exit(main())
