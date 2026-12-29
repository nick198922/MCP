"""Savage Traderrr's stream 407 rules at the NYSE open (IDEA-20261211-nyse-dump), Binance BTC, ETH, SOL, 1m bars, NYSE
days 2021-01-04 .. 2026-11-30. The card's «Попередня реєстрація» fixes every rule. Stages:

    uv run python scripts/verify_nyse_dump.py --stage fetch     # 1m perp and spot klines with taker volume
    uv run python scripts/verify_nyse_dump.py --stage count     # stage 0: entries and features, no exit computed
    uv run python scripts/verify_nyse_dump.py --stage oi        # open interest on the entry days
    uv run python scripts/verify_nyse_dump.py --stage report    # the one registered run with outcomes

Reads (never writes) the book-depth cache of verify_savage_confluence.py. No keys, no orders.
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import json
import logging
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import verify_nyse_open_absorption as noa
from _metrics_lag import MetricsLags
from common_helpers import rss_mb, write_json

from tradedesk.analytics import nyse_dump as nd
from tradedesk.analytics.liquidation_flush import cluster_bootstrap_ci, cluster_bootstrap_p, holm, without_top_days
from tradedesk.analytics.nyse_open_absorption import split_days
from tradedesk.analytics.tradfi_offhours import et_ms
from tradedesk.core.errors import ProviderError

SYMS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
FIRST, LAST = date(2021, 1, 4), date(2026, 11, 30)
CACHE = Path.home() / ".cache/tradedesk-agents/nyse_dump"
# kline rows: open_ms, o, h, l, c, base_vol, quote_vol, taker_buy_base, taker_buy_quote
KEEP = {"um": [0, 1, 2, 3, 4, 5, 7], "spot": [0, 5, 7]}


def months() -> list[tuple[int, int]]:
    return [(y, m) for y in range(2021, 2027) for m in range(1, 13) if (y, m) <= (LAST.year, LAST.month)]


def path(kind: str, s: str, y: int, m: int) -> Path:
    return CACHE / "k1m" / f"{kind}_{s}_{y:04d}-{m:02d}.npy"


async def fetch() -> None:
    from tradedesk.server import build_server

    logging.getLogger("httpx").setLevel(logging.WARNING)
    (CACHE / "k1m").mkdir(parents=True, exist_ok=True)
    _, rt = build_server()
    bv, sem, failed, done, t0 = rt.binance_vision, asyncio.Semaphore(3), [], 0, time.time()
    jobs = [(k, s, y, m) for k in KEEP for s in SYMS for y, m in months() if not path(k, s, y, m).exists()]

    async def one(k: str, s: str, y: int, m: int) -> None:
        nonlocal done
        async with sem:
            try:
                f = bv.um_klines_taker_monthly if k == "um" else bv.spot_klines_taker_monthly
                rows = (await f(s, "1m", y, m)).data
            except ProviderError as e:
                failed.append(f"{k} {s} {y}-{m:02d} {e.reason}")
                return
            a = np.asarray(rows, dtype=float)[:, KEEP[k]]
            p = path(k, s, y, m)
            with p.with_suffix(".part").open("wb") as fh:
                np.save(fh, a)
            p.with_suffix(".part").replace(p)
            done += 1
            full = calendar.monthrange(y, m)[1] * 1440
            if len(a) != full or done % 30 == 0:
                print(f"{k} {s} {y}-{m:02d} {len(a)}/{full}; {done}/{len(jobs)} {time.time() - t0:.0f}s rss {rss_mb():.0f}", flush=True)

    try:
        await asyncio.gather(*[one(*j) for j in jobs])
    finally:
        await rt.aclose()
    print("done", done, "failed", failed, flush=True)


MIN = 60_000
T0 = int(datetime(2021, 1, 1, tzinfo=UTC).timestamp() * 1000)
N = int((datetime(2026, 12, 1, tzinfo=UTC).timestamp() * 1000 - T0) // MIN)
SHIFTS = (0, 6, 12, 18)  # 0 = NYSE, the rest are the placebo clocks
OI_DROP = -0.005  # sign "liquidations": open interest fell at least 0.5 % since 09:30
SIGNS = ("spot_weak", "perp_taker", "book", "oi", "round", "discount")
EXIT = 30 + 390  # 16:00 as an index into a day slice that starts at 09:00
DEPTH = Path.home() / ".cache/tradedesk-agents/savage_confluence/depth"
DAYS = split_days(FIRST, LAST, noa.HOLIDAYS)[0]


@dataclass
class Sym:
    name: str
    um: np.ndarray  # minute x (o, h, l, c, vol, taker_buy), NaN where the archive has no bar
    net: np.ndarray  # spot taker buys minus sells per minute

    @classmethod
    def load(cls, s: str) -> Sym:
        um, net = np.full((N, 6), np.nan), np.full(N, np.nan)
        for y, m in months():
            a = np.load(path("um", s, y, m))
            um[((a[:, 0] - T0) // MIN).astype(int)] = a[:, 1:]
            if path("spot", s, y, m).exists():
                b = np.load(path("spot", s, y, m))
                net[((b[:, 0] - T0) // MIN).astype(int)] = 2 * b[:, 2] - b[:, 1]
        return cls(s, um, net)

    def days(self, shift: int = 0) -> Iterator[tuple[date, int, nd.Day]]:
        """(day, index of 09:00, bars 09:00-16:00) of every NYSE day without a missing bar."""
        for d in DAYS:
            i = (et_ms(d, 9, 0) + shift * 3_600_000 - T0) // MIN
            a = self.um[i : i + EXIT]
            if len(a) == EXIT and not np.isnan(a[:, :5]).any():
                yield d, i, nd.Day(a[:, 0], a[:, 1], a[:, 2], a[:, 3], a[:, 4], 30)


_depth: dict[tuple[str, str], Any] = {}


def depth_at(sym: str, ms: int) -> float | None:
    """Ask dominance (ask - bid) / (ask + bid) at +-1 % of the perp book in the last complete 5m bucket before ms."""
    t = datetime.fromtimestamp((ms - 300_000) / 1000, UTC)
    key = (sym, f"{t:%Y-%m}")
    if key not in _depth:
        p = DEPTH / sym / f"{key[1]}.json"
        _depth[key] = json.loads(p.read_text()) if p.exists() else {}
    x = _depth[key].get(f"{t:%Y-%m-%d}")
    return x["v"][(t.hour * 60 + t.minute) // 5] if x else None


_oi: dict[tuple[str, str], list[tuple[int, float]]] = {}
LAGS = MetricsLags()  # stamp lag of every OI file read; count() and report() print its lines


def oi_change(z: Sym, t0: int, t1: int) -> float | None:
    """Relative change of open interest (coins) from the last reading before t0 to the last one before t1. The day's
    file is timed by its own stamp lag against ``z``'s 1m closes (``LAGS``); None also for a day with an undecided lag."""
    day = f"{datetime.fromtimestamp(t0 / 1000, UTC):%Y-%m-%d}"
    key = (z.name, day)
    if key not in _oi:
        p = CACHE / "oi" / f"{key[0]}_{key[1]}.json"
        rows = json.loads(p.read_text()) if p.exists() else []
        if rows:
            i0 = (int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp() * 1000) - T0) // MIN
            i1 = min(N, i0 + 1440 + 5)  # the day and the first minutes of the next one (its last row's lag)
            obs = LAGS.times(f"{z.name} {day}", rows, 1, T0 + np.arange(i0, i1, dtype=np.int64) * MIN, z.um[i0:i1, 3])
            rows = [] if obs is None else list(zip(obs.tolist(), [r[1] for r in rows], strict=True))  # undecided: no OI
        _oi[key] = rows
    seen = _oi[key]
    if not seen:
        return None
    a, b = ([v for t, v in seen if x - 900_000 <= t < x and v > 0] for x in (t0, t1))
    return b[-1] / a[-1] - 1 if a and b else None


def features(z: Sym, i: int, d: nd.Day, e: nd.Entry) -> dict[str, Any]:
    """The card's signs, each True = in favour of the trade, None = unknown. All known at the close of the signal bar."""
    a = z.um[i : i + EXIT]
    net5 = float((2 * a[e.sig - 4 : e.sig + 1, 5] - a[e.sig - 4 : e.sig + 1, 4]).sum())
    sp = z.net[i : i + EXIT]
    ask = depth_at(z.name, T0 + (i + e.sig + 1) * MIN)
    oi = oi_change(z, T0 + (i + 30) * MIN, T0 + (i + e.sig + 1) * MIN)
    b = z.um[max(0, i + 30 - 1440) : i + 30]
    mid = (np.nanmax(b[:, 1]) + np.nanmin(b[:, 2])) / 2
    px = e.side * e.fill
    ext = float(d.low[e.ext] if e.side > 0 else d.h[e.ext])
    return {
        "spot_weak": None if np.isnan(sp[30 : e.sig + 1]).any() else nd.exhausted(sp, e, 30),
        "perp_taker": e.side * net5 > 0,
        "book": None if ask is None else -e.side * ask > 0,
        "round": nd.near_round(ext, px),
        "oi": None if oi is None else oi <= OI_DROP,
        "oi_raw": oi,
        "discount": e.side * (px - mid) < 0,
    }


def entries(z: Sym, shift: int = 0, **kw: Any) -> tuple[list[dict[str, Any]], Counter[str]]:
    rows, why = [], Counter()
    for d, i, day in z.days(shift):
        for h in ("H1", "H3"):
            e, r = nd.dump_entry(day, **kw) if h == "H1" else nd.break_entry(day)
            why[f"{h} {r}"] += 1
            if e is not None:
                rows.append({"h": h, "sym": z.name, "day": d.isoformat(), "shift": shift, "i": i, "e": e, "d": day})
                if h == "H1" and shift == 0:
                    rows[-1]["f"] = features(z, i, day, e)
    return rows, why


def sign_share(f: dict[str, Any]) -> float | None:
    """Share of the known signs that favour the trade; None with fewer than four known."""
    k = [bool(f[x]) for x in SIGNS if f[x] is not None]
    return sum(k) / len(k) if len(k) >= 4 else None


async def fetch_oi() -> None:
    from tradedesk.server import build_server

    logging.getLogger("httpx").setLevel(logging.WARNING)
    (CACHE / "oi").mkdir(parents=True, exist_ok=True)
    jobs = []
    for s in SYMS:
        for r in entries(Sym.load(s))[0]:
            p = CACHE / "oi" / f"{s}_{r['day']}.json"
            if r["h"] == "H1" and not p.exists():
                jobs.append((s, r["day"], p))
    _, rt = build_server()
    sem, bad = asyncio.Semaphore(3), []

    async def one(s: str, d: str, p: Path) -> None:
        async with sem:
            try:
                rows = (await rt.binance_vision.um_metrics_daily(s, d)).data
            except ProviderError as e:
                bad.append(f"{s} {d} {e.reason}")
                return
            write_json(p, [[int(r[0]), r[1], r[2]] for r in rows])  # create_ms, OI, OI value (times the file)

    try:
        await asyncio.gather(*[one(*j) for j in jobs])
    finally:
        await rt.aclose()
    print("oi files", len(jobs) - len(bad), "failed", len(bad), bad[:5])


def count() -> None:
    out = []
    for s in SYMS:
        z = Sym.load(s)
        print(s, "missing perp minutes", int(np.isnan(z.um[:, 0]).sum()), "spot", int(np.isnan(z.net).sum()))
        rows, why = entries(z)
        out += rows
        print(" ", dict(why))
        for thr in (0.005, 0.0075, 0.015):
            print("   thr", thr, dict(entries(z, thr=thr)[1]))
    for h in ("H1", "H3"):
        r = [x for x in out if x["h"] == h]
        st = sorted(x["e"].stop_pct for x in r)
        rr = sorted(x["e"].rr for x in r)
        print(h, len(r), "days", len({x["day"] for x in r}), "long", sum(x["e"].side > 0 for x in r))
        print(
            "   stop p10/50/90",
            [f"{st[int(len(st) * q)]:.2%}" for q in (0.1, 0.5, 0.9)],
            "rr",
            [f"{rr[int(len(rr) * q)]:.2f}" for q in (0.1, 0.5, 0.9)],
        )
        print("   by year", sorted(Counter(x["day"][:4] for x in r).items()))
    f = [x["f"] for x in out if x["h"] == "H1"]
    o = sorted(x["oi_raw"] for x in f if x["oi_raw"] is not None)
    if o:
        print("   oi p10/25/50/75/90", [f"{o[int(len(o) * q)]:.2%}" for q in (0.1, 0.25, 0.5, 0.75, 0.9)], len(o))
    print("   share of signs >= 2/3", Counter(str(np.array(sign_share(x)) >= 2 / 3) if sign_share(x) is not None else None for x in f))
    for k in SIGNS:
        print("  ", k, Counter(x[k] for x in f))
    print("\n".join(LAGS.lines()))


Row = dict[str, Any]


def outcome(x: Row, cost_in: float = nd.SIDE_COST, target_r: float | None = None) -> Row:
    e: nd.Entry = x["e"]
    tp = None if target_r is None else e.fill + target_r * e.risk
    px, kind = nd.walk(x["d"], e, EXIT, target=tp)
    g, c = nd.r_of(e, px, cost_in)
    return {**x, "g": g, "net": g - c, "kind": kind}


def line(name: str, rows: list[Row], key: str = "net") -> list[float]:
    """Print one result row and return its net R values."""
    net, day = [x["net"] for x in rows], [x["day"] for x in rows]
    if len(set(day)) < 10:
        print(f"| {name} | {len(rows)} | замало | | | |")
        return net
    g = [x["g"] for x in rows]
    cg, cn = cluster_bootstrap_ci(g, day), cluster_bootstrap_ci(net, day)
    win = np.mean([v > 0 for v in g])
    print(
        f"| {name} | {len(rows)} | {win:.1%} | {np.mean(g):+.3f} [{cg[0]:+.3f}; {cg[1]:+.3f}] "
        f"| {np.mean(net):+.3f} [{cn[0]:+.3f}; {cn[1]:+.3f}] | {Counter(x['kind'] for x in rows).most_common()} |"
    )
    return net


def diff(a: list[Row], b: list[Row], key: str = "net", n: int = 10_000) -> tuple[float, float, float]:
    """Mean of a minus mean of b with a 95 % CI: one bootstrap over the dates of both."""
    days = sorted({x["day"] for x in a + b})
    at = {d: i for i, d in enumerate(days)}
    m = np.zeros((len(days), 4))
    for j, rows in ((0, a), (2, b)):
        for x in rows:
            m[at[x["day"]], j] += x[key]
            m[at[x["day"]], j + 1] += 1
    rng = np.random.default_rng(20261211)
    w = np.stack([m[rng.integers(0, len(days), len(days))].sum(axis=0) for _ in range(n)])
    z = w[:, 0] / w[:, 1] - w[:, 2] / w[:, 3]
    t = m.sum(axis=0)
    return float(t[0] / t[1] - t[2] / t[3]), float(np.quantile(z, 0.025)), float(np.quantile(z, 0.975))


def report() -> None:
    syms = {s: Sym.load(s) for s in SYMS}
    raw = {sh: [x for z in syms.values() for x in entries(z, sh)[0]] for sh in SHIFTS}
    print("\n".join(LAGS.lines()))  # the sign "oi" rests on these times
    res = {sh: [outcome(x) for x in raw[sh]] for sh in SHIFTS}
    nyse, plac = res[0], [x for sh in SHIFTS[1:] for x in res[sh]]
    h1 = [x for x in nyse if x["h"] == "H1"]
    h3 = [x for x in nyse if x["h"] == "H3"]
    lng = [x for x in h1 if x["e"].side > 0]
    sht = [x for x in h3 if x["e"].side < 0]
    weak = [x for x in lng if x["f"]["spot_weak"] is True]
    top = [x for x in h1 if (sign_share(x["f"]) or 0) >= 2 / 3]
    prim = {"H1": lng, "H2": weak, "H3": sht, "S": top}
    print("| rule | n | gross > 0 | gross R | net R | exits |\n|---|---|---|---|---|---|")
    ps = []
    for k, rows in prim.items():
        net = line(k, rows)
        ps.append(cluster_bootstrap_p(net, [x["day"] for x in rows]))
    print("p", dict(zip(prim, ps, strict=True)), "holm", dict(zip(prim, holm(ps), strict=True)))
    for k, rows in prim.items():
        print(
            k, "days", len({x["day"] for x in rows}), "SD", round(float(np.std([x["net"] for x in rows])), 2),
            "cost R", round(float(np.mean([x["g"] - x["net"] for x in rows])), 3),
            "median rr", round(float(np.median([x["e"].rr for x in rows])), 2),
            "breakeven win at that rr and cost", round(float(np.mean([(1 + x["g"] - x["net"]) / (1 + x["e"].rr) for x in rows])), 3),
        )  # fmt: skip

    def pl(h: str, side: int) -> list[Row]:
        return [x for x in plac if x["h"] == h and x["e"].side == side]

    print("\nplacebo clocks")
    for k, rows, p in (("H1 long", lng, pl("H1", 1)), ("H3 short", sht, pl("H3", -1))):
        line(k + " placebo all", p)
        for sh in SHIFTS[1:]:
            line(f"{k} +{sh}h", [x for x in p if x["shift"] == sh])
        print(k, "NYSE - placebo net", diff(rows, p), "gross", diff(rows, p, "g"))
    weak_no = [x for x in lng if x["f"]["spot_weak"] is False]
    rest = [x for x in h1 if sign_share(x["f"]) is not None and x not in top]
    print("H2 yes - no", diff(weak, weak_no), "S top - rest", diff(top, rest), "n", len(weak_no), len(rest))

    print("\nrobustness\n| rule | n | gross > 0 | gross R | net R | exits |\n|---|---|---|---|---|---|")
    for k, rows in prim.items():
        for s in SYMS:
            line(f"{k} {s}", [x for x in rows if x["sym"] == s])
        line(f"{k} 2021-2023", [x for x in rows if x["day"] < "2024"])
        line(f"{k} 2024+", [x for x in rows if x["day"] >= "2024"])
        line(f"{k} maker entry", [outcome(x, 0.0002) for x in rows])
        kept, _, _ = without_top_days([x["net"] for x in rows], [x["day"] for x in rows], 5)
        print(f"| {k} without 5 best days | {len(kept)} | | | {np.mean(kept):+.3f} | |")
    line("H1 mirror short", [x for x in h1 if x["e"].side < 0])
    line("H1 both sides", h1)
    line("H1 both sides BTC", [x for x in h1 if x["sym"] == "BTCUSDT"])
    line("H1 target 1.5R", [outcome(x, target_r=1.5) for x in lng])
    line("H1 target 1R", [outcome(x, target_r=1.0) for x in lng])
    line("H3 mirror long", [x for x in h3 if x["e"].side > 0])
    line("H3 1R", [outcome(x, target_r=1.0) for x in sht])
    for thr in (0.005, 0.0075, 0.015):
        line(
            f"H1 dump {thr:.2%}", [outcome(x) for z in syms.values() for x in entries(z, thr=thr)[0] if x["h"] == "H1" and x["e"].side > 0]
        )
    print("\nsigns, H1 both sides: True / False / difference net")
    for k in SIGNS:
        a, b = ([x for x in h1 if x["f"][k] is not None and bool(x["f"][k]) is v] for v in (True, False))
        line(f"{k} yes", a)
        line(f"{k} no", b)
        print("   diff", diff(a, b))
    kn = [x for x in h1 if sign_share(x["f"]) is not None]
    q = np.array([sign_share(x["f"]) for x in kn])
    y = np.array([x["g"] for x in kn])
    print("slope gross R per +1 sign of 6:", round(float(np.polyfit(q * 6, y, 1)[0]), 3), "corr", round(float(np.corrcoef(q, y)[0, 1]), 3))
    for lo, hi in ((0, 1 / 3), (1 / 3, 0.5), (0.5, 2 / 3), (2 / 3, 5 / 6), (5 / 6, 1.01)):
        line(f"share {lo:.2f}-{hi:.2f}", [x for x, w in zip(kn, q, strict=True) if lo <= w + 1e-9 < hi])
    top_b = [x for x in top if x["sym"] == "BTCUSDT" and x["e"].side > 0]
    line("S, BTC long only", top_b)
    out = [{"h": x["h"], "sym": x["sym"], "day": x["day"], "side": x["e"].side, "sig": x["e"].sig, "fill": x["e"].fill,
            "stop": x["e"].stop, "target": x["e"].target, "g": x["g"], "net": x["net"], "kind": x["kind"]} for x in nyse]  # fmt: skip
    write_json(CACHE / "trades.json", out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True)
    stage = ap.parse_args().stage
    if stage == "fetch":
        asyncio.run(fetch())
    elif stage == "oi":
        asyncio.run(fetch_oi())
    elif stage == "report":
        report()
    elif stage == "count":
        count()
