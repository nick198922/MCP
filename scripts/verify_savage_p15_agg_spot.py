"""Savage card item 15 (``docs/ideas/IDEA-20261219-savage-system.md``): aggregated spot order-book delta (CoinGlass, sum of
venues, bids minus asks within +-1 %, USD) on history.

  (a)  4h: delta summed over 12 bars, terciles against the previous 90 days, next 18 bars (3 days)
  (a') 1d: the same rule on the daily series (the registered tercile scheme of IDEA-20261207)
  (b)  4h divergence: price up over the last 2 closed bars while the delta crossed below zero (mirror) -> short / long
       for 3 bars, Bybit taker costs and funding

Stages (one at a time):

  fetch  Binance spot 4h and 1d candles (BTC/USDT, ETH/USDT) through the runtime providers -> JSON cache
  smoke  data checks, counts, SDs and the approximate MDE; prints NO mean, difference or return by group
  run    the registered test; refuses with uncommitted changes in the guarded paths; ``--out`` (a new file) is mandatory

    uv run python scripts/verify_savage_p15_agg_spot.py smoke
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common_helpers as cmn  # noqa: E402

from tradedesk.analytics import book_delta as bd  # noqa: E402
from tradedesk.analytics import spot_depth_divergence as sd  # noqa: E402
from tradedesk.analytics.liquidation_flush import holm  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CG_DIR = Path("/home/tradedesk/private/data/coinglass")
CACHE = Path.home() / ".cache" / "tradedesk-agents" / "savage_p15"
FUNDING_DIR = Path.home() / ".cache" / "tradedesk-agents" / "funding_cut_pool" / "bybit_funding"
COINS = ("BTC", "ETH")
STEP = {"4h": 14_400_000, "1d": 86_400_000}
PRICE_FROM = {"4h": "2026-06-01", "1d": "2024-04-15"}
PRICE_UNTIL = "2026-12-13"  # covers the longest exit after the last depth row (2026-12-08 08:00 + 25 bars; 2026-12-07 + 5 d)
SEED = 20261230
N_BOOT = 10_000
N_PLACEBO = 999
FEE = 0.00055  # Bybit taker per side
SLIP = 0.0005  # stress row only
M = 3  # Holm family: (a), (a'), (b)
SIZE_A = 0.01
SIZE_B = 0.003
A4 = {"L": 12, "H": 18, "win": 540, "min": 360, "lag": 60, "shift": 180, "oos": "2026-10-01"}
A1 = {"L": 2, "H": 3, "win": 180, "min": 120, "lag": 10, "shift": 30, "oos": "2025-10-01"}
B = {"k": 2, "h": 3, "lag": 5, "shift": 180, "oos": "2026-10-01"}
GUARDED = (
    "src/",
    "scripts/verify_savage_p15_agg_spot.py",
    "scripts/common_helpers.py",
    "tests/test_spot_depth_divergence.py",
    "tests/test_verify_savage_p15_agg_spot.py",
    "docs/ideas/IDEA-20261219-savage-system.md",
    "pyproject.toml",
    "uv.lock",
)
OUT: Any = None
SYNTHETIC = False  # --synthetic: random-walk prices, a code check


def emit(s: str = "") -> None:
    print(s, flush=True)
    if OUT is not None:
        OUT.write(s + "\n")
        OUT.flush()


def ms(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp() * 1000)


def iso(t: int) -> str:
    return datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def pc(x: float) -> str:
    return f"{100 * x:+.2f} %"


# ---------------------------------------------------------------- data


async def fetch(cache: Path) -> None:
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        for coin in COINS:
            for tf in ("4h", "1d"):
                p = cache / "klines" / f"{coin}_{tf}.json"
                if not cmn.needs_fetch(p):
                    continue
                since, until = ms(PRICE_FROM[tf]), ms(PRICE_UNTIL)
                rows: dict[int, list[float]] = {}
                while since < until:
                    f = await rt.exchanges.ohlcv("binance", f"{coin}/USDT", tf, 1000, since, until)
                    page = [r for r in f.data if int(r[0]) < until]
                    new = {int(r[0]): [float(x) for x in r[:6]] for r in page if int(r[0]) not in rows}
                    if not new:
                        break
                    rows |= new
                    since = max(new) + STEP[tf]
                    print(f"{coin} {tf}: {len(rows)} bars to {iso(max(rows))}, rss {cmn.rss_mb():.0f} MB", flush=True)
                cmn.write_json(p, {"from": PRICE_FROM[tf], "until": PRICE_UNTIL, "rows": [rows[t] for t in sorted(rows)]})
    finally:
        await rt.aclose()


def load_depth(coin: str, rng: str, tf: str) -> dict[int, tuple[float, float]]:
    p = CG_DIR / f"depth_spot_all_{coin}_r{rng}_{tf}.json.gz"
    if not p.exists():
        raise SystemExit(f"missing {p}")
    with gzip.open(p) as fh:
        obj = json.load(fh)
    return {int(r["time"]): (float(r["aggregated_bids_usd"]), float(r["aggregated_asks_usd"])) for r in obj["rows"]}


class Series:
    """One coin on one timeframe: a contiguous bar grid from the first depth row to the last candle."""

    def __init__(self, coin: str, tf: str, cache: Path) -> None:
        self.coin, self.tf, step = coin, tf, STEP[tf]
        kp = cache / "klines" / f"{coin}_{tf}.json"
        if cmn.needs_fetch(kp):
            raise SystemExit(f"no candles for {coin} {tf}: run the fetch stage")
        k = cmn.read_json(kp)
        opens = {int(r[0]): r[1] for r in k["rows"]}
        self.depth = {rng: load_depth(coin, rng, tf) for rng in ("0.5", "1", "2")}
        first = min(self.depth["1"])
        self.last_depth = max(self.depth["1"])
        self.t = np.arange(first, max(opens) + step, step, dtype=np.int64)
        self.open = np.array([opens.get(int(t), np.nan) for t in self.t])
        if SYNTHETIC:  # a code check that shows no real outcome
            vol = 0.01 if tf == "4h" else 0.025
            self.open = 100 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, vol, self.t.size)))
        self.n_depth = int(np.searchsorted(self.t, self.last_depth, side="right"))
        fp = FUNDING_DIR / f"{coin}USDT.json"
        fr = {} if cmn.needs_fetch(fp) else cmn.read_json(fp)
        self.funding = sd.bar_funding(self.t, step, [(int(a), float(b)) for a, b in fr.get("rows", [])])

    def sides(self, rng: str) -> tuple[np.ndarray, np.ndarray]:
        d = self.depth[rng]
        b = np.array([d.get(int(t), (np.nan, np.nan))[0] for t in self.t])
        a = np.array([d.get(int(t), (np.nan, np.nan))[1] for t in self.t])
        return b, a

    def delta(self, rng: str = "1") -> np.ndarray:
        return sd.depth_delta(*self.sides(rng))

    def imbalance(self, rng: str = "1") -> np.ndarray:
        return sd.depth_imbalance(*self.sides(rng))

    def roll(self, x: np.ndarray, k: int) -> np.ndarray:
        """Circular shift inside the depth span only (the tail without depth stays NaN)."""
        out = x.copy()
        out[: self.n_depth] = np.roll(x[: self.n_depth], k)
        return out


# ---------------------------------------------------------------- (a), (a')


def signal_a(s: Series, L: int, *, rng: str = "1", imbalance: bool = False) -> np.ndarray:
    if imbalance:
        return sd.trailing_sum(s.imbalance(rng), L) / L
    return sd.trailing_sum(s.delta(rng), L)


class CellA:
    def __init__(self, s: Series, sig: np.ndarray, L: int, H: int, win: int, min_count: int) -> None:
        self.H = H
        self.g = bd.trailing_terciles(sig, window=win, min_count=min_count)
        self.y = bd.forward_return(s.open, H)
        self.r = bd.past_return(s.open, L)
        self.ok = np.isfinite(self.g) & np.isfinite(self.y) & np.isfinite(self.r)

    def xy(self, mask: np.ndarray | None = None, control: bool = True) -> tuple[np.ndarray, np.ndarray]:
        m = self.ok if mask is None else self.ok & mask
        c = self.r[m] if control else np.empty((int(m.sum()), 0))
        return self.y[m], bd.tercile_design(self.g[m], c)

    def delta(self, lag: int, mask: np.ndarray | None = None, control: bool = True) -> dict[str, float]:
        y, X = self.xy(mask, control)
        if y.size < 30 or (X[:, 1].sum() < 5) or ((X[:, 1] + X[:, 2]).sum() > y.size - 5):
            return {"n": float(y.size), "b": np.nan, "se": np.nan, "lo": np.nan, "hi": np.nan}
        return bd.coef_ci(y, X, nw_lag=lag, block=lag, n_boot=N_BOOT, seed=SEED)


def line_a(label: str, c: dict[str, float]) -> None:
    emit(
        f"  {label:<44} n {c['n']:5.0f}  Δ {pc(c['b'])}  CI [{pc(c['lo'])}; {pc(c['hi'])}]  "
        f"SE {100 * c['se']:.2f} %  MDE80 {100 * sd.mde80(c['se'], m=M):.2f} %"
    )


def placebo_a(s: Series, sig: np.ndarray, p: dict[str, Any], observed: float) -> tuple[float, np.ndarray]:
    rng = np.random.default_rng(SEED)
    out = []
    for k in rng.integers(p["shift"], s.n_depth - p["shift"] + 1, N_PLACEBO):
        c = CellA(s, s.roll(sig, int(k)), p["L"], p["H"], p["win"], p["min"])
        out.append(bd.ols_coef(*c.xy()))
    arr = np.array(out)
    return (1 + int((arr >= observed).sum())) / (N_PLACEBO + 1), arr


def costs_a(s: Series, c: CellA, lag: int) -> tuple[dict[str, float], dict[str, float]]:
    """Long the top third, short the bottom third, each row a position on notional (descriptive, rows overlap)."""
    fund = bd.forward_sum(s.funding, c.H)  # funding of bars t+1 .. t+H = settlements in (open[t+1], open[t+1+H]]
    m = c.ok & (c.g != 0) & np.isfinite(fund)
    d = np.where(c.g[m] > 0, 1.0, -1.0)
    net = d * c.y[m] - 2 * FEE - d * fund[m]
    one = np.ones((net.size, 1))
    return (
        bd.coef_ci(net, one, col=0, nw_lag=lag, block=lag, n_boot=N_BOOT, seed=SEED),
        bd.coef_ci(net - 2 * SLIP, one, col=0, nw_lag=lag, block=lag, n_boot=N_BOOT, seed=SEED),
    )


# ---------------------------------------------------------------- (b)


def trades_b(
    s: Series, delta: np.ndarray, k: int, h: int, *, mode: str = "cross", delay: int = 0, slip: float = 0.0
) -> dict[str, np.ndarray]:
    sig = sd.divergence_signal(s.open, delta, k, mode=mode)
    n_bars = int(np.flatnonzero(np.isfinite(s.open))[-1]) + 1
    tr = sd.take_non_overlapping(sig, n_bars, h, delay=delay)
    r = sd.trade_returns(s.open, s.funding, tr, h, fee_side=FEE, slip_side=slip)
    keep = np.isfinite(r["net"])
    return {key: v[keep] for key, v in r.items()}


def stat_b(net: np.ndarray) -> dict[str, float]:
    if net.size < 10:
        return {"n": float(net.size), "b": np.nan, "se": np.nan, "lo": np.nan, "hi": np.nan}
    return bd.coef_ci(net, np.ones((net.size, 1)), col=0, nw_lag=B["lag"], block=B["lag"], n_boot=N_BOOT, seed=SEED)


def line_b(label: str, r: dict[str, np.ndarray], c: dict[str, float] | None = None) -> None:
    c = c or stat_b(r["net"])
    gross = float(r["gross"].mean()) if r["gross"].size else np.nan
    emit(
        f"  {label:<44} n {c['n']:4.0f} (short {int((r['d'] < 0).sum())})  net {pc(c['b'])}  CI [{pc(c['lo'])}; {pc(c['hi'])}]  "
        f"gross {pc(gross)}  MDE80 {100 * sd.mde80(c['se'], m=M):.2f} %"
    )


def placebo_b(s: Series, delta: np.ndarray, observed: float) -> tuple[float, np.ndarray]:
    rng = np.random.default_rng(SEED)
    out = []
    for k in rng.integers(B["shift"], s.n_depth - B["shift"] + 1, N_PLACEBO):
        net = trades_b(s, s.roll(delta, int(k)), B["k"], B["h"])["net"]
        out.append(float(net.mean()) if net.size else np.nan)
    arr = np.array(out)
    return (1 + int((arr[np.isfinite(arr)] >= observed).sum())) / (N_PLACEBO + 1), arr


# ---------------------------------------------------------------- stages


def stage_smoke(cache: Path) -> None:
    """Data checks and power inputs only: counts, coverage, SDs of unconditional forward returns, approximate MDE."""
    for coin in COINS:
        s4, s1 = Series(coin, "4h", cache), Series(coin, "1d", cache)
        for s in (s4, s1):
            d = s.delta()
            span = slice(0, s.n_depth)
            emit(
                f"{coin} {s.tf}: grid {iso(int(s.t[0]))} .. {iso(int(s.t[-1]))} ({s.t.size} bars), depth to {iso(s.last_depth)}, "
                f"bars without open {int((~np.isfinite(s.open)).sum())}, invalid depth rows {int((~np.isfinite(d[span])).sum())} / {s.n_depth}, "
                f"funding NaN bars {int((~np.isfinite(s.funding[span])).sum())}, ranges rows "
                + ", ".join(f"r{r}={len(s.depth[r])} from {iso(min(s.depth[r]))}" for r in s.depth)
            )
        # consistency: the 1d row of day D equals the 4h row of D 00:00 (data-sources.md); daily open = 4h open at 00:00
        common = [t for t in s1.depth["1"] if t in s4.depth["1"]]
        if common:
            rel = [abs(s1.depth["1"][t][0] / s4.depth["1"][t][0] - 1) for t in common]
            emit(
                f"  1d row vs 4h row at 00:00: {len(common)} days, |rel diff| bids median {float(np.median(rel)):.2e}, "
                f"share < 1e-6 {float(np.mean(np.array(rel) < 1e-6)):.2f}, max {max(rel):.2e}"
            )
        o4 = dict(zip(s4.t.tolist(), s4.open.tolist(), strict=True))
        po = [abs(o / o4[t] - 1) for t, o in zip(s1.t.tolist(), s1.open.tolist(), strict=True) if t in o4 and np.isfinite(o)]
        emit(f"  1d open vs 4h open at 00:00: {len(po)} days, max |rel diff| {max(po):.2e}")
        for s, p in ((s4, A4), (s1, A1)):
            c = CellA(s, signal_a(s, p["L"]), p["L"], p["H"], p["win"], p["min"])
            counts = [int((c.g[c.ok] == v).sum()) for v in (-1, 0, 1)]
            sdy = float(np.nanstd(c.y[c.ok]))
            n_eff = [x / p["H"] for x in counts]
            se = sdy * np.sqrt(1 / n_eff[0] + 1 / n_eff[2]) if min(n_eff) > 0 else np.nan
            emit(
                f"  (a{'' if s.tf == '4h' else chr(39)}) {s.tf}: rows {int(c.ok.sum())}, bottom/middle/top {counts}, SD of {p['H']}-bar return "
                f"{100 * sdy:.2f} %, approx SE {100 * se:.2f} %, approx MDE80 {100 * sd.mde80(se, m=M):.2f} % (size {100 * SIZE_A:.1f} %)"
            )
        d4 = s4.delta()
        for k in (1, 2, 3):
            ns = []
            for h in range(1, 7):
                r = trades_b(s4, d4, k, h)
                ns.append(f"h{h}:{r['net'].size}({int((r['d'] < 0).sum())}s)")
            emit(f"  (b) k={k}: trades " + " ".join(ns))
        y = bd.forward_return(s4.open, B["h"])
        sdy = float(np.nanstd(y[: s4.n_depth]))
        n = trades_b(s4, d4, B["k"], B["h"])["net"].size
        emit(
            f"  (b) primary k={B['k']} h={B['h']}: {n} trades, SD of {B['h']}-bar return {100 * sdy:.2f} %, approx MDE80 "
            f"{100 * sd.mde80(sdy / np.sqrt(max(n, 1)), m=M):.2f} % (size {100 * SIZE_B:.2f} %); rss {cmn.rss_mb():.0f} MB"
        )


def _git(*args: str) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def guard(allow_dirty: bool) -> str:
    head = _git("rev-parse", "HEAD").strip()
    bad = [x for x in _git("status", "--porcelain", "--", *GUARDED).splitlines() if x.strip()]
    if bad and not allow_dirty:
        raise SystemExit(f"uncommitted changes in the registered code / card: {bad}")
    return f"commit {head}; allow_dirty {allow_dirty}; uncommitted guarded paths {len(bad)}"


def primary_a(s: Series, p: dict[str, Any], label: str) -> dict[str, Any]:
    sig = signal_a(s, p["L"])
    c = CellA(s, sig, p["L"], p["H"], p["win"], p["min"])
    oos = s.t >= ms(p["oos"])
    exit_idx = np.arange(s.t.size) + 1 + p["H"]
    is_ = (exit_idx < s.t.size) & (s.t[np.minimum(exit_idx, s.t.size - 1)] < ms(p["oos"]))  # exit open before the OOS start
    rows = np.flatnonzero(c.ok)
    emit(
        f"\n{label}: rows {rows.size}, signal {iso(int(s.t[rows[0]]))} .. {iso(int(s.t[rows[-1]]))}; IS {int((c.ok & is_).sum())}, OOS {int((c.ok & oos).sum())}"
    )
    full, d_oos = c.delta(p["lag"]), c.delta(p["lag"], oos)
    line_a("full sample", full)
    line_a(f"IS (exit before {p['oos']})", c.delta(p["lag"], is_))
    line_a(f"OOS (signal from {p['oos']})", d_oos)
    pp, pl = placebo_a(s, sig, p, full["b"])
    emit(
        f"  placebo {N_PLACEBO} shifts >= {p['shift']} bars: mean {pc(pl.mean())}, SD {100 * pl.std():.2f} %, 95th {pc(np.quantile(pl, 0.95))}, p {pp:.3f}"
    )
    return {"c": c, "full": full, "oos": d_oos, "placebo": pp, "is": is_, "oos_mask": oos}


def robust_a(
    s: Series, p: dict[str, Any], base: dict[str, Any], Ls: tuple[int, ...], Hs: tuple[int, ...], wins: list[tuple[int, int]]
) -> None:
    c, lag = base["c"], p["lag"]
    line_a("no control", c.delta(lag, control=False))
    m = c.ok
    emit("  mean control return by third (bottom/middle/top): " + " / ".join(pc(float(c.r[m][c.g[m] == v].mean())) for v in (-1, 0, 1)))
    emit("  grid L x H (all cells):")
    for L in Ls:
        for H in Hs:
            line_a(f"L={L} H={H}", CellA(s, signal_a(s, L), L, H, p["win"], p["min"]).delta(lag))
    line_a(
        "imbalance instead of the USD delta", CellA(s, signal_a(s, p["L"], imbalance=True), p["L"], p["H"], p["win"], p["min"]).delta(lag)
    )
    for rng in ("0.5", "2"):
        line_a(f"range +-{rng} %", CellA(s, signal_a(s, p["L"], rng=rng), p["L"], p["H"], p["win"], p["min"]).delta(lag))
    for w, mn in wins:
        line_a(f"tercile window {w} (min {mn})", CellA(s, signal_a(s, p["L"]), p["L"], p["H"], w, mn).delta(lag))
    net, stress = costs_a(s, c, lag)
    emit(
        f"  costs, long top / short bottom per row: net {pc(net['b'])} CI [{pc(net['lo'])}; {pc(net['hi'])}]; +slippage {pc(stress['b'])} (notional)"
    )


def stage_run(cache: Path, out: Path | None, allow_dirty: bool) -> None:
    global OUT
    if out is None:
        raise SystemExit("--out is mandatory for the run stage")
    info = guard(allow_dirty)
    OUT = open(out, "x", encoding="utf-8")  # noqa: SIM115
    emit(f"Savage item 15 run, {datetime.now(UTC).isoformat(timespec='seconds')}; {info}")
    if SYNTHETIC:
        emit(f"SYNTHETIC PRICES (seeded random walk), N_BOOT {N_BOOT}, N_PLACEBO {N_PLACEBO}: a code check, not a result")
    res: dict[str, dict[str, Any]] = {}
    for coin in COINS:
        emit(f"\n================ {coin} {'(PRIMARY)' if coin == 'BTC' else '(descriptive transfer, no verdict)'}")
        s4, s1 = Series(coin, "4h", cache), Series(coin, "1d", cache)
        a4 = primary_a(s4, A4, "(a) 4h: top minus bottom third of the 12-bar delta sum, next 18 bars, control R_12")
        robust_a(s4, A4, a4, (6, 12, 18), (12, 18, 24), [(10**6, 180)])
        a1 = primary_a(s1, A1, "(a') 1d: top minus bottom third of the 2-day delta sum, next 3 days, control R2")
        robust_a(s1, A1, a1, (1, 2, 3), (2, 3, 4), [(90, 60), (365, 240)])
        c1 = a1["c"]
        for ph in range(3):
            line_a(f"phase t mod 3 = {ph}", c1.delta(A1["lag"], np.arange(s1.t.size) % 3 == ph))
        years = np.array([iso(int(t))[:4] for t in s1.t])
        for y in sorted(set(years[c1.ok])):
            line_a(f"year {y}", c1.delta(A1["lag"], years == y))

        emit(f"\n(b) 4h divergence k={B['k']} h={B['h']} (cross), non-overlapping trades, net of 2 x {100 * FEE:.3f} % and Bybit funding")
        d4 = s4.delta()
        rb = trades_b(s4, d4, B["k"], B["h"])
        cb = stat_b(rb["net"])
        line_b("primary", rb, cb)
        oos_b = s4.t[rb["j"]] >= ms(B["oos"])
        cb_oos = stat_b(rb["net"][oos_b])
        emit(
            f"  IS n {int((~oos_b).sum())} mean net {pc(float(rb['net'][~oos_b].mean()))}; OOS n {int(oos_b.sum())} mean net {pc(float(rb['net'][oos_b].mean()))}"
        )
        pb, plb = placebo_b(s4, d4, cb["b"])
        emit(
            f"  placebo {N_PLACEBO} shifts >= {B['shift']} bars: mean {pc(float(np.nanmean(plb)))}, 95th {pc(float(np.nanquantile(plb, 0.95)))}, p {pb:.3f}"
        )
        emit("  grid k x h (cross), all cells:")
        for k in (1, 2, 3):
            for h in range(1, 7):
                line_b(f"k={k} h={h}", trades_b(s4, d4, k, h))
        line_b("mode falls (delta < 0 and below its value k bars ago)", trades_b(s4, d4, B["k"], B["h"], mode="falls"))
        for rng in ("0.5", "2"):
            line_b(f"range +-{rng} %", trades_b(s4, s4.delta(rng), B["k"], B["h"]))
        line_b("entry one bar later", trades_b(s4, d4, B["k"], B["h"], delay=1))
        line_b("slippage stress +0.05 %/side", trades_b(s4, d4, B["k"], B["h"], slip=SLIP))
        for side, lab in ((-1.0, "shorts only"), (1.0, "longs only")):
            m = rb["d"] == side
            line_b(lab, {k: v[m] for k, v in rb.items()})
        top = np.argsort(rb["net"])[::-1][:5]
        keep = np.ones(rb["net"].size, bool)
        keep[top] = False
        line_b("without the 5 best trades (fragility only)", {k: v[keep] for k, v in rb.items()})
        res[coin] = {"a4": a4, "a1": a1, "b": {"full": cb, "oos": cb_oos, "placebo": pb}}

    emit("\n================ VERDICT (BTC; Holm over (a), (a'), (b), one-sided p)")
    btc = res["BTC"]
    stats = [("(a) 4h", btc["a4"]["full"], btc["a4"]["oos"]["b"], btc["a4"]["placebo"], SIZE_A),
             ("(a') 1d", btc["a1"]["full"], btc["a1"]["oos"]["b"], btc["a1"]["placebo"], SIZE_A),
             ("(b) divergence", btc["b"]["full"], btc["b"]["oos"]["b"], btc["b"]["placebo"], SIZE_B)]  # fmt: skip
    ps = [sd.one_sided_p(f["b"], f["se"]) for _, f, _, _, _ in stats]
    adj = holm([p if np.isfinite(p) else 1.0 for p in ps])
    for (name, f, oos, plc, size), p, hp in zip(stats, ps, adj, strict=True):
        mark, why = sd.verdict(f["b"], f["lo"], f["hi"], f["se"], oos if np.isfinite(oos) else -1.0, plc, hp, size=size, m=M)
        emit(
            f"  {name:<16} est {pc(f['b'])} CI [{pc(f['lo'])}; {pc(f['hi'])}] MDE80 {100 * sd.mde80(f['se'], m=M):.2f} % "
            f"(size {100 * size:.2f} %) OOS {pc(oos)} placebo p {plc:.3f} p {p:.3f} Holm {hp:.3f} -> {mark} ({why})"
        )
    emit(f"\nrss {cmn.rss_mb():.0f} MB")
    OUT.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=("fetch", "smoke", "run"))
    ap.add_argument("--cache-dir", type=Path, default=CACHE)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--allow-dirty", action="store_true", help="tests only; recorded in the output")
    ap.add_argument("--synthetic", action="store_true", help="run stage on a seeded random walk with few resamples: code check")
    a = ap.parse_args()
    if a.synthetic:
        global SYNTHETIC, N_BOOT, N_PLACEBO
        SYNTHETIC, N_BOOT, N_PLACEBO = True, 200, 49
    if a.stage == "fetch":
        asyncio.run(fetch(a.cache_dir))
    elif a.stage == "smoke":
        stage_smoke(a.cache_dir)
    else:
        stage_run(a.cache_dir, a.out, a.allow_dirty)
    return 0


if __name__ == "__main__":
    sys.exit(main())
