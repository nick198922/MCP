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
from common_helpers import rss_mb

from tradedesk.analytics import nyse_dump as nd
from tradedesk.analytics.nyse_open_absorption import split_days
from tradedesk.analytics.oi_flush import archive_obs_times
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


_oi: dict[tuple[str, str], Any] = {}


def oi_change(sym: str, t0: int, t1: int) -> float | None:
    """Relative change of open interest (coins) from the last reading before t0 to the last one before t1."""
    key = (sym, f"{datetime.fromtimestamp(t0 / 1000, UTC):%Y-%m-%d}")
    if key not in _oi:
        p = CACHE / "oi" / f"{key[0]}_{key[1]}.json"
        _oi[key] = json.loads(p.read_text()) if p.exists() else []
    rows = _oi[key]
    if not rows:
        return None
    seen = list(zip(archive_obs_times([r[0] for r in rows]), [r[1] for r in rows], strict=True))
    a, b = ([v for t, v in seen if x - 900_000 <= t < x and v > 0] for x in (t0, t1))
    return b[-1] / a[-1] - 1 if a and b else None


def features(z: Sym, i: int, d: nd.Day, e: nd.Entry) -> dict[str, Any]:
    """The card's signs, each True = in favour of the trade, None = unknown. All known at the close of the signal bar."""
    a = z.um[i : i + EXIT]
    net5 = float((2 * a[e.sig - 4 : e.sig + 1, 5] - a[e.sig - 4 : e.sig + 1, 4]).sum())
    sp = z.net[i : i + EXIT]
    ask = depth_at(z.name, T0 + (i + e.sig + 1) * MIN)
    oi = oi_change(z.name, T0 + (i + 30) * MIN, T0 + (i + e.sig + 1) * MIN)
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
            p.write_text(json.dumps([[int(r[0]), r[1]] for r in rows]))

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


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True)
    stage = ap.parse_args().stage
    if stage == "fetch":
        asyncio.run(fetch())
    elif stage == "oi":
        asyncio.run(fetch_oi())
    elif stage == "count":
        count()
