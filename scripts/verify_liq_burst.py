"""Liquidation-burst maker bid (card IDEA-20261231-liq-burst-maker-bid), step 0: event count and power, no prices
after events (standing item 661).

    uv run python scripts/verify_liq_burst.py --stage count [--db PATH] [--now ISO] [--out PATH]

Reads the collector DB READ-ONLY (``common_helpers.connect_ro``); no venue is contacted. Table ``liquidations``,
venue ``binanceusdm``, ``qty_src = 'z'`` (the fixed parser, from 2026-11-28), side ``sell`` (a long liquidated).
Window: from the first full hour after the first ``z`` row (not before 2026-11-28 00:00 UTC) to the last complete hour.

Triggers (``analytics.liq_burst``): the rolling 60-s USD sum crosses the threshold, at the crossing second; 30-min
pause per symbol; a trigger in an hour that is not clean by the ``verify_ws_ipv4`` rule is dropped and counted (the
pause runs from every trigger, dropped ones included).
Registered thresholds (card «Форвард»): BTCUSDT >= 3 M, ETHUSDT >= 1.5 M USD. Grid: BTC 1 / 3 / 10 M, ETH
0.5 / 1.5 / 5 M, top-20 alts k x median USD of the non-empty minutes (k = 5 / 10 / 20; top-20 by liquidation USD of
both sides in the window, USDT perps, TradFi bases out: a descriptive universe chosen on the window itself).

Decision count (item 661 (b), the card's own unit «independent events = bursts separated by >= 30 min, BTC + ETH»):
kept BTC + ETH triggers at the registered thresholds merged into cross-symbol clusters (a trigger less than 30 min
after the start of the current cluster joins it, whichever symbol), 8-week projection = clusters / all hours of the
window x 8 x 168 (the forward drops unclean hours as well); < 100 -> the card gets ``inconclusive``. The first run
decided on symbol-events (a 30-min pause per symbol); the critic's review of 2027-01-01 (item 1) restored the card's
unit, and the symbol-event count is printed beside it as the alternative.

Power: SD of the 15-min mid move (``book_depth_minute`` ``binanceusdm``) of RANDOM minutes at the same UTC minute of
day on other days, none within 1 h of any BTC/ETH trigger of any grid threshold; MDE = 2.8 x SD / sqrt(n fills), and
x sqrt(2) for the difference to an equal-size control. Calm-minute SD understates the SD inside bursts, so these MDE
are lower bounds.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import re
import statistics
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common_helpers import connect_ro, read_json, rss_mb, write_json  # noqa: E402

from tradedesk.analytics import liq_burst as lb  # noqa: E402
from tradedesk.analytics.post_listing_midage import is_tradfi_base  # noqa: E402

DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
DEFAULT_CACHE = Path.home() / ".cache/tradedesk-agents/liq_burst"
VENUE = "binanceusdm"
NOT_BEFORE = int(datetime(2026, 11, 28, tzinfo=UTC).timestamp())
REGISTERED = {"BTCUSDT": 3e6, "ETHUSDT": 1.5e6}
GRID = {"BTCUSDT": (1e6, 3e6, 10e6), "ETHUSDT": (0.5e6, 1.5e6, 5e6)}
ALT_K = (5, 10, 20)
# Added after the first run (exploratory): k x non-empty-minute median for BTC 1 / 3 / 10 M is 147 / 440 / 1466 and
# for ETH 153 / 458 / 1526, so k = 5 / 10 / 20 sat ~30x below the BTC thresholds; these rows match the BTC / ETH scale.
ALT_K_MATCHED = (150, 450, 1500)
TOP_N = 20
FORWARD_WEEKS = 8
MIN_EVENTS = 100
FILL_SHARES = (0.10, 0.25, 0.50)
CONTROL_PER_EVENT = 20
SEED = 20270101
PERP = re.compile(r"^[A-Z0-9]+USDT$")


def _t(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M")


def _ts(s: str) -> int:
    d = datetime.fromisoformat(s)
    return int((d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp())


def _m(x: float) -> str:
    return f"{x / 1e6:.2f}M"


def _f(x: float | None, nd: int = 1) -> str:
    return "-" if x is None else f"{x:.{nd}f}"


def clusters(ts: list[int], gap: int = lb.REFRACTORY_S) -> int:
    """Number of groups when sorted times closer than ``gap`` to the previous group start are merged."""
    n, last = 0, None
    for t in sorted(ts):
        if last is None or t - last >= gap:
            n, last = n + 1, t
    return n


def coin_perps(cache_dir: Path) -> set[str]:
    """Binance USD-M symbols (``BTCUSDT`` form) with ``underlyingType`` COIN and ``contractType`` PERPETUAL, from
    today's exchangeInfo through the runtime (``rt.exchanges.markets``), cached in ``cache_dir/um_coin_perps.json``
    (a listed-today universe: a perp delisted since is not in it and is left out of the alt grid)."""
    path = cache_dir / "um_coin_perps.json"
    if path.exists():
        return set(read_json(path)["symbols"])

    async def fetch() -> set[str]:
        from tradedesk.server import build_server

        _, rt = build_server()
        try:
            mk = (await rt.exchanges.markets(VENUE)).data or {}
        finally:
            await rt.aclose()
        out = set()
        for m in mk.values():
            info = (m or {}).get("info") or {}
            if info.get("underlyingType") == "COIN" and info.get("contractType") == "PERPETUAL" and info.get("symbol"):
                out.add(str(info["symbol"]))
        return out

    syms = asyncio.run(fetch())
    if not syms:
        raise SystemExit("exchangeInfo returned no COIN perps")
    write_json(path, {"fetched": _t(time.time()), "symbols": sorted(syms)})
    return syms


def stage_count(db: str, now: float, coin: set[str] | None) -> list[str]:
    out: list[str] = []
    p = out.append
    con = connect_ro(db, timeout=30)
    try:
        first_z = con.execute(
            "SELECT min(ts) FROM liquidations WHERE venue = ? AND ts >= ? AND qty_src = 'z'", (VENUE, NOT_BEFORE - 86400)
        ).fetchone()[0]
        if first_z is None:
            raise SystemExit("no qty_src='z' rows")
        start = max(NOT_BEFORE, (int(first_z) // lb.HOUR + 1) * lb.HOUR)
        end = (int(now) - 900) // lb.HOUR * lb.HOUR  # last complete hour ends here
        hours_all = (end - start) // lb.HOUR
        p(f"window {_t(start)} .. {_t(end)} UTC, {hours_all} h ({hours_all / 168:.2f} weeks); first z row {_t(first_z)}")
        old = con.execute(
            "SELECT count(*) FROM liquidations WHERE venue = ? AND ts >= ? AND ts < ? AND qty_src IS NULL", (VENUE, start, end)
        ).fetchone()[0]
        p(f"rows without qty_src in the window (old parser, must be 0): {old}")

        tot = con.execute(
            "SELECT symbol, side, sum(notional_usd), count(*), avg(price) FROM liquidations WHERE venue = ? AND ts >= ? AND ts < ?"
            " AND qty_src = 'z' GROUP BY symbol, side",
            (VENUE, start, end),
        ).fetchall()
        usd_sym: dict[str, float] = defaultdict(float)
        for sym, side, usd, n, px in tot:
            usd_sym[sym] += float(usd or 0)
            if sym in REGISTERED:
                p(f"sanity {sym} {side}: {n} rows, {_m(float(usd))} USD, mean price {px:.1f}")
        ranked = [s for s, _u in sorted(usd_sym.items(), key=lambda kv: -kv[1]) if PERP.match(s) and s not in REGISTERED]
        if coin is not None:
            alts = [s for s in ranked if s in coin and not is_tradfi_base(s[:-4])][:TOP_N]
            skipped = [s for s in ranked[: ranked.index(alts[-1]) + 1] if s not in alts] if alts else []
            p(f"alt universe: underlyingType COIN perps of today's exchangeInfo; skipped above the 20th: {', '.join(skipped) or '-'}")
        else:
            alts = [s for s in ranked if not is_tradfi_base(s[:-4])][:TOP_N]
            p("alt universe: no exchangeInfo (--no-markets): TradFi perps may be in it")

        sell: dict[str, list[tuple[int, float]]] = defaultdict(list)
        q = (
            "SELECT symbol, ts, sum(notional_usd) FROM liquidations WHERE venue = ? AND side = 'sell' AND qty_src = 'z'"
            f" AND ts >= ? AND ts < ? AND symbol IN ({','.join('?' * (len(REGISTERED) + len(alts)))}) GROUP BY symbol, ts"
        )
        for sym, ts, usd in con.execute(q, (VENUE, start - lb.WINDOW_S, end, *REGISTERED, *alts)):
            sell[sym].append((int(ts), float(usd)))
        journal = {
            int(h): (float(c), int(f))
            for h, c, f in con.execute(
                "SELECT hour_ts, connected_s, failures FROM liquidation_stream_hour WHERE exchange = 'binance' AND hour_ts >= ? AND hour_ts < ?",
                (start - lb.HOUR, end),
            )
        }
        mids: dict[str, dict[int, float]] = {}
        for sym in REGISTERED:
            mids[sym] = {
                int(ts): float(m)
                for ts, m in con.execute(
                    "SELECT ts, mid FROM book_depth_minute WHERE venue = ? AND symbol = ? AND ts >= ? AND ts < ?", (VENUE, sym, start, end)
                )
            }
    finally:
        con.close()
    for sym in REGISTERED:
        mv = sorted(mids[sym].values())
        if mv:
            p(f"sanity {sym} book_depth_minute mid: {len(mv)} minutes, median {mv[len(mv) // 2]:.1f} (compare with the liquidation prices)")
    p(f"loaded: sell seconds {sum(len(v) for v in sell.values())}, journal hours {len(journal)}, peak RSS {rss_mb():.0f} MB")

    clean = lb.clean_hour_set(journal, start, end, now)
    hc = len(clean)
    p(f"clean hours (verify_ws_ipv4 rule): {hc} of {hours_all} ({hc / max(hours_all, 1):.1%}); unclean {hours_all - hc}")
    p("")
    p("symbol     thr       median/min  k(thr)  trig  dropped  kept  kept/week  proj 8w")

    secs = {s: lb.per_second(r for r in v if r[0] >= start - lb.WINDOW_S) for s, v in sell.items()}
    kept_reg: dict[str, list[lb.Trigger]] = {}
    all_bt_eth_ts: list[int] = []

    def row(sym: str, thr: float, med: float | None, tag: str = "") -> list[lb.Trigger]:
        tr = [x for x in lb.triggers(secs.get(sym, []), thr) if start <= x.ts < end]
        kept, dropped = lb.split_clean(tr, clean)
        k = None if not med else thr / med
        p(
            f"{sym:<10} {_m(thr):>8}  {_m(med) if med else '-':>10}  {_f(k, 0):>6}  {len(tr):>4}  {len(dropped):>7}  {len(kept):>4}"
            f"  {_f(lb.per_week(len(kept), hc)):>9}  {_f(lb.project(len(kept), hours_all, FORWARD_WEEKS)):>7}{tag}"
        )
        return tr

    for sym, grid in GRID.items():
        med = lb.nonempty_minute_median(secs.get(sym, []))
        for thr in grid:
            tr = row(sym, thr, med, "  <- registered" if thr == REGISTERED[sym] else "")
            all_bt_eth_ts.extend(x.ts for x in tr)
            if thr == REGISTERED[sym]:
                kept_reg[sym] = lb.split_clean(tr, clean)[0]
    p("")
    p(f"top-{TOP_N} alts (k x median of non-empty minutes, exploratory, universe ranked on the window):")
    alt_tot = {k: [0, 0] for k in ALT_K + ALT_K_MATCHED}
    for sym in alts:
        med = lb.nonempty_minute_median(secs.get(sym, []))
        for k in alt_tot:
            if med:
                tr = [x for x in lb.triggers(secs.get(sym, []), k * med) if start <= x.ts < end]
                kept, _d = lb.split_clean(tr, clean)
                alt_tot[k][0] += len(kept)
                alt_tot[k][1] += len(tr) - len(kept)
        p(f"  {sym:<14} median/min {med or 0:>9.0f} USD  usd(both sides) {_m(usd_sym[sym]):>9}")
    for k in alt_tot:
        n, d = alt_tot[k]
        p(
            f"  k={k:<4} {'(exploratory) ' if k in ALT_K_MATCHED else ''}kept {n:>4}  dropped {d:>3}  kept/week {_f(lb.per_week(n, hc))}  proj 8w {_f(lb.project(n, hours_all, FORWARD_WEEKS))}"
        )

    # decision count
    reg_ts = sorted(x.ts for v in kept_reg.values() for x in v)
    n_reg = len(reg_ts)
    proj = lb.project(n_reg, hours_all, FORWARD_WEEKS) or 0.0
    n_cl = clusters(reg_ts)
    proj_cl = lb.project(n_cl, hours_all, FORWARD_WEEKS) or 0.0
    p("")
    p(
        f"DECISION (registered BTC>=3M, ETH>=1.5M): independent events (cross-symbol clusters, 30 min) {n_cl},"
        f" per week {_f(lb.per_week(n_cl, hc))}, 8-week projection {proj_cl:.1f}"
    )
    p(
        f"  alternative unit, symbol-events (30-min pause per symbol): {n_reg}, per week {_f(lb.per_week(n_reg, hc))}, 8-week projection {proj:.1f}"
    )
    p(
        f"  rule: cluster projection < {MIN_EVENTS} -> inconclusive, no registration;"
        f" result: {'INCONCLUSIVE' if proj_cl < MIN_EVENTS else 'REGISTER'}"
    )
    weeks: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for sym, v in kept_reg.items():
        for x in v:
            iso = datetime.fromtimestamp(x.ts, UTC).isocalendar()
            weeks[f"{iso.year}-W{iso.week:02d}"][0 if sym == "BTCUSDT" else 1] += 1
    p("  per ISO week (BTC, ETH): " + ", ".join(f"{w} {b}/{e}" for w, (b, e) in sorted(weeks.items())))

    # power: random calm minutes, same minute of day, no prices near any trigger
    p("")
    p("power (SD of 15-min mid move, random minutes at the same minute of day, >= 1 h from any BTC/ETH trigger):")
    var_pool, n_pool = 0.0, 0
    for i, sym in enumerate(REGISTERED):
        cands = [m for m in mids[sym] if start <= m < end - 900]
        ctrl = lb.control_minutes([x.ts for x in kept_reg[sym]], cands, all_bt_eth_ts, CONTROL_PER_EVENT, SEED + i)
        mv = lb.moves(mids[sym], ctrl)
        far = lb.away_from([m for m in cands if m % 900 == 0], all_bt_eth_ts)  # every quarter-hour, calm: reference SD
        mv_all = lb.moves(mids[sym], far)
        sd = statistics.stdev(mv) if len(mv) > 1 else float("nan")
        sd_all = statistics.stdev(mv_all) if len(mv_all) > 1 else float("nan")
        p(
            f"  {sym}: control minutes {len(ctrl)} (moves {len(mv)}), SD {sd * 1e4:.1f} bp; all quarter-hours SD {sd_all * 1e4:.1f} bp (n {len(mv_all)})"
        )
        if math.isfinite(sd):
            var_pool += sd * sd * len(kept_reg[sym])
            n_pool += len(kept_reg[sym])
    sd_pool = math.sqrt(var_pool / n_pool) if n_pool else float("nan")
    p(f"  pooled SD (weighted by events) {sd_pool * 1e4:.1f} bp")
    p("  MDE in bp (single mean / difference to equal control), n fills = share x events:")
    for label, n_ev in (("history", float(n_reg)), (f"forward {FORWARD_WEEKS} w", proj)):
        cells = []
        for fs in FILL_SHARES:
            nf = fs * n_ev
            a, b = lb.mde(sd_pool, nf), lb.mde(sd_pool, nf, paired_control=True)
            cells.append(f"fill {fs:.0%}: n {nf:.0f} -> {_f(a and a * 1e4)} / {_f(b and b * 1e4)}")
        p(f"  {label:<12} events {n_ev:.0f}; " + "; ".join(cells))
    p(f"peak RSS {rss_mb():.0f} MB")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", choices=["count"], required=True)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--now", default=None, help="ISO time; never later than the clock")
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    ap.add_argument("--out", type=Path, default=None, help="default <cache-dir>/count.txt")
    ap.add_argument("--no-markets", action="store_true", help="skip exchangeInfo (offline; alt grid may hold TradFi perps)")
    a = ap.parse_args(argv)
    if a.out is None:
        a.out = a.cache_dir / "count.txt"
    clock = time.time()
    now = clock if a.now is None else min(float(_ts(a.now)), clock)
    t0 = time.time()
    lines = stage_count(a.db, now, None if a.no_markets else coin_perps(a.cache_dir))
    lines.append(f"run {time.time() - t0:.1f} s, now {_t(now)} UTC")
    text = "\n".join(lines) + "\n"
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
