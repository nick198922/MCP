"""Item 10 of docs/ideas/IDEA-20261219-savage-system.md: gap decomposition ("Попередня реєстрація п. 10", 28.12).

Where is R lost between the author's BTC trades (106 of the frozen item-4 list, entry and stop of item 1) and the 136
trades of the item-5 E1 run: entry selection (H91 - E136 under the same management and costs), management ((a) his
rules vs (b) item 5) or costs (gross vs Bybit taker 0.055 % / maker 0.02 %). Descriptive, no gate. The walk and the
costs are ``analytics/savage_gap.py``; the 1m Binance USD-M bars come from the item-4 cache through
``verify_savage_entry_factors.k1m_full_day`` (``rt.binance_vision.um_klines_daily`` on a miss).

Modes:
  --smoke-days N   the first N UTC days only: counts, price sanity and the item-5 reproduction check; prints no R
  --run            every day; writes run_<UTC day>.json in --cache-dir (never overwritten) and prints the tables

Usage:
  uv run python scripts/verify_savage_gap.py --smoke-days 3
  uv run python scripts/verify_savage_gap.py --run
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import resource
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_savage_setup_filter as sf  # noqa: E402

from tradedesk.analytics import savage_entry_factors as sef  # noqa: E402
from tradedesk.analytics import savage_gap as sg  # noqa: E402
from tradedesk.analytics import savage_setup_filter as ssf  # noqa: E402

v = sf.v
DEFAULT_CACHE = v.CACHE_ROOT / "savage_gap"
SELECT = sf.EF_CACHE / "select_2026-12-27.json"
TRADES = sf.EF_CACHE / "trades_2026-12-27" / "savage_trades.parquet"
E1 = sf.DEFAULT_CACHE / "e1_2026-12-27.json"
SPLIT_DAY = date(2026, 10, 29)
S_FALLBACK = ssf.S_STOP  # 0.43 %
SEED, N_BOOT, LEVEL = 20261228, 10_000, 0.95
REPRO_TOL = 1e-9
MGMTS = (sg.HIS, sg.ITEM5, *sg.HIS_VARIANTS)
LOSS_POINT = -0.10  # registration: a component "loses R" if its point <= -0.10R and the 95 % CI excludes 0


def log(msg: str) -> None:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"[{datetime.now(UTC):%H:%M:%S}] {msg} (peak RSS {rss:.0f} MB)", flush=True)


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def parse_iso_minute(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC).timestamp()) // 60


def load_his() -> list[dict]:
    """The 106 covered trades of the frozen item-4 select json with side, t0, entry, stop (None if absent), part."""
    import pyarrow.parquet as pq

    sel = json.loads(SELECT.read_text())
    rows = {int(r["trade_id"]): r for r in pq.read_table(TRADES).to_pylist()}
    out = []
    for tid, _t0s in sel["covered_t0"]:
        r = rows[int(tid)]
        m = sef.trade_t0(sef.parse_utc_ms(r["fill_time_utc"]), sef.parse_utc_ms(r["entry_time_utc"]))
        st = r["stop"]
        day, _ = sef.et_day_and_minute(m)
        out.append(
            {
                "id": int(tid),
                "side": {"long": 1, "short": -1}[r["side"]],
                "m": m,
                "day": day,
                "entry": float(r["entry"]),
                "stop": float(st) if st is not None and st == st else None,
                "prec": int(r["entry_time_precision_min"] or 0),
                "venue": r["bars_venue"],
                "part": "test" if day >= SPLIT_DAY else "train",
            }
        )
    return out


def load_events() -> list[dict]:
    doc = json.loads(E1.read_text())
    return [
        {
            "id": i,
            "side": int(t["side"]),
            "m": parse_iso_minute(t["m"]),
            "day": date.fromisoformat(t["day"]),
            "ref_gross": t["r_gross"],
            "ref_cost": t["cost_r"],
        }
        for i, t in enumerate(doc["trades_main"])
    ]


def his_levels(t: dict, mg: sg.Mgmt, set_name: str) -> ssf.Levels | None:
    if set_name == "H91-s043":
        return sg.fixed_levels(t["entry"], t["side"], S_FALLBACK, mg) if t["valid_stop"] else None
    if t["valid_stop"]:
        return sg.given_levels(t["entry"], t["stop"], t["side"], mg)
    return sg.fixed_levels(t["entry"], t["side"], S_FALLBACK, mg) if set_name == "H106" else None


fill_bar = sg.fill_bar


def simulate_day(bars: ssf.Ohlc, his: list[dict], evs: list[dict], res: dict, counts: Counter, sanity: dict) -> None:
    for t in his:
        end = ssf.session_end_minute(t["day"])
        try:
            o = [bars.bar(x) for x in range(t["m"] - t["prec"], t["m"] + t["prec"] + 1)]
        except ssf.MissingBar:
            counts["his_missing_bar_window"] += 1
            o = []
        if o:
            lo, hi = min(b[2] for b in o), max(b[1] for b in o)
            sanity["entry_vs_open"].append(abs(t["entry"] - bars.open[t["m"]]) / t["entry"])
            sanity["entry_outside_window"] += not (lo <= t["entry"] <= hi)
        m = fill_bar(bars, t["m"], t["prec"], t["entry"])
        sanity["fill_shift"][("none" if m is None else min(m - t["m"], 5))] += 1
        m = t["m"] if m is None else m
        for set_name in ("H91", "H106", "H91-s043"):
            for mg in MGMTS:
                lv = his_levels(t, mg, set_name)
                if lv is None:
                    continue
                try:
                    out = sg.simulate(bars, m, t["side"], lv, end, mg, first_target=m + 1)
                except ssf.MissingBar:
                    counts[f"{set_name}_missing_bar"] += 1
                    continue
                res[set_name][mg.name].append(rec(t, out))
    for e in evs:
        end = ssf.session_end_minute(e["day"])
        try:
            o_m = bars.bar(e["m"])
            p = bars.bar(e["m"] - 1)
        except ssf.MissingBar:
            counts["E136_missing_bar"] += 1
            continue
        lv = ssf.levels(o_m[0], p[2] if e["side"] > 0 else p[1], e["side"])
        for mg in MGMTS:
            out = sg.simulate(bars, e["m"], e["side"], lv, end, mg)
            res["E136"][mg.name].append(rec(e, out))
            if mg is sg.ITEM5:
                sanity["repro_max_abs"] = max(
                    sanity["repro_max_abs"], abs(out.gross - e["ref_gross"]), abs(out.costs["p5_taker"] - e["ref_cost"])
                )


def rec(t: dict, out: sg.Outcome) -> dict:
    return {
        "id": t["id"],
        "day": str(t["day"]),
        "part": t.get("part", "test"),
        "gross": out.gross,
        "costs": out.costs,
        "kinds": list(out.kinds),
    }


async def collect(days: list[date], his_by: dict, ev_by: dict) -> tuple[dict, Counter, dict]:
    from tradedesk.server import build_server

    _, rt = build_server()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    res: dict = defaultdict(lambda: defaultdict(list))
    counts: Counter = Counter()
    sanity: dict = {"entry_vs_open": [], "entry_outside_window": 0, "repro_max_abs": 0.0, "fill_shift": Counter()}
    t_start = time.time()
    for i, d in enumerate(days):
        bars, _ = sf.as_ohlc(await sf.day_bars(rt, d))
        simulate_day(bars, his_by.get(d, []), ev_by.get(d, []), res, counts, sanity)
        if (i + 1) % 20 == 0 or i + 1 == len(days):
            log(f"day {i + 1}/{len(days)} {d} ({time.time() - t_start:.0f} s)")
    return res, counts, sanity


def arm(rows: list[dict], fees: str, part: str | None = None) -> list[tuple[date, float]]:
    return [
        (date.fromisoformat(r["day"]), r["gross"] - (r["costs"][fees] if fees != "gross" else 0.0))
        for r in rows
        if part in (None, r["part"])
    ]


def cost_arm(rows: list[dict], fees: str) -> list[tuple[date, float]]:
    return [(date.fromisoformat(r["day"]), -r["costs"][fees]) for r in rows]


def ci_row(*arms: list) -> dict:
    c = sg.ci(arms, seed=SEED, n_boot=N_BOOT, level=LEVEL)
    return {"n": c.n, "point": c.point, "lo": c.lo, "hi": c.hi, "dropped": c.n_dropped}


def fmt(label: str, c: dict) -> str:
    return f"{label:44s} n {c['n']:4d}  {c['point']:+.3f}  [{c['lo']:+.3f}, {c['hi']:+.3f}]"


def analyse(res: dict) -> dict:
    fees = [f.name for f in sg.FEES]
    sets = {
        "H91": ("H91", None),
        "H106": ("H106", None),
        "H91-s043": ("H91-s043", None),
        "H91-train": ("H91", "train"),
        "H91-test": ("H91", "test"),
        "E136": ("E136", None),
    }
    out: dict = {"levels": {}, "variants": {}, "selection": {}, "management": {}, "costs": {}}
    for name, (src, part) in sets.items():
        for mg in (sg.HIS, sg.ITEM5):
            for f in fees:
                out["levels"][f"{name}|{mg.name}|{f}"] = ci_row(arm(res[src][mg.name], f, part))
    for name in ("H91", "E136"):
        for mg in sg.HIS_VARIANTS:
            for f in ("gross", "bybit_taker", "bybit_maker"):
                out["variants"][f"{name}|{mg.name}|{f}"] = ci_row(arm(res[name][mg.name], f))
    for mg in (sg.HIS, sg.ITEM5):
        for f in fees:
            out["selection"][f"H91-E136|{mg.name}|{f}"] = ci_row(arm(res["H91"][mg.name], f), arm(res["E136"][mg.name], f))
            out["selection"][f"H91test-E136|{mg.name}|{f}"] = ci_row(arm(res["H91"][mg.name], f, "test"), arm(res["E136"][mg.name], f))
        out["selection"][f"H91s043-E136|{mg.name}|bybit_taker"] = ci_row(
            arm(res["H91-s043"][mg.name], "bybit_taker"), arm(res["E136"][mg.name], "bybit_taker")
        )
    for name in ("H91", "E136"):
        for f in fees:
            out["management"][f"{name}|a-b|{f}"] = ci_row(arm(res[name]["a_his"], f), arm(res[name]["b_item5"], f))
        for mg in (sg.HIS, sg.ITEM5):
            for f in fees[1:]:
                out["costs"][f"{name}|{mg.name}|net-gross|{f}"] = ci_row(cost_arm(res[name][mg.name], f))
    return out


def verdict(out: dict) -> list[str]:
    def comp(label: str, c: dict) -> str:
        lost = c["point"] <= LOSS_POINT and c["hi"] < 0
        tag = "тут губиться R" if lost else "не показано"
        return f"{label}: {c['point']:+.3f}R [{c['lo']:+.3f}, {c['hi']:+.3f}] (n {c['n']}) -> {tag}"

    sel = out["selection"]["H91-E136|b_item5|bybit_taker"]
    # sign: "loss in our entry selection" = E136 - H91 (negative when his trades are better)
    sel_loss = {**sel, "point": -sel["point"], "lo": -sel["hi"], "hi": -sel["lo"]}
    lines = [
        comp("(1) відбір входу, E136 - H91, (б), Bybit тейкер", sel_loss),
        comp("(2) менеджмент, (а) - (б), H91, Bybit тейкер", out["management"]["H91|a-b|bybit_taker"]),
        comp("(2) менеджмент, (а) - (б), E136, Bybit тейкер", out["management"]["E136|a-b|bybit_taker"]),
        comp("(3) витрати, net - gross, H91, (а), Bybit тейкер", out["costs"]["H91|a_his|net-gross|bybit_taker"]),
        comp("(3) витрати, net - gross, H91, (а), Bybit мейкер", out["costs"]["H91|a_his|net-gross|bybit_maker"]),
    ]
    nets = [out["levels"][f"H91|{m}|{f}"] for m in ("a_his", "b_item5") for f in ("bybit_taker", "bybit_maker")]
    if all(c["point"] <= 0 for c in nets):
        lines.append("Копіювати по BTC нічого; п. 11-14 переглядає Claude з власником (H91 net <= 0 в усіх 4 комбінаціях).")
    elif all(c["lo"] <= 0 for c in nets):
        lines.append("Додатність не показано (є точка > 0, але нижня межа CI <= 0 в усіх 4 комбінаціях).")
    else:
        lines.append("H91 net > 0 з нижньою межею CI > 0 хоча б в одній комбінації.")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--smoke-days", type=int, help="first N UTC days only; prints no R")
    g.add_argument("--run", action="store_true")
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    a = ap.parse_args()
    cache = Path(a.cache_dir).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    if a.run and any(cache.glob("run_*.json")):
        print(f"--run refuses: a run output already exists in {cache} (the run is single)", file=sys.stderr)
        return 2
    inputs = {"select": sha(SELECT), "trades": sha(TRADES), "e1": sha(E1)}
    his, evs = load_his(), load_events()
    for t in his:
        try:
            sg.given_levels(t["entry"], t["stop"], t["side"], sg.HIS) if t["stop"] is not None else None
            t["valid_stop"] = t["stop"] is not None
        except ValueError:
            t["valid_stop"] = False
    for x in his + evs:  # entries 06:00-12:59 ET lie on the same UTC date: one day of bars (+ D-1) covers each trade
        if sef.minute_dt(x["m"]).date() != x["day"]:
            raise SystemExit(f"trade {x['id']}: UTC date differs from the ET day {x['day']}")
    his_by, ev_by = defaultdict(list), defaultdict(list)
    for t in his:
        his_by[t["day"]].append(t)
    for e in evs:
        ev_by[e["day"]].append(e)
    days = sorted(set(his_by) | set(ev_by))
    if a.smoke_days:  # the first N days of each set, so the item-5 reproduction check runs too
        days = sorted(set(sorted(his_by)[: a.smoke_days]) | set(sorted(ev_by)[: a.smoke_days]))
    pre = {
        "his": len(his),
        "his_valid_stop": sum(t["valid_stop"] for t in his),
        "his_no_stop": sum(t["stop"] is None for t in his),
        "his_by_part": dict(Counter(t["part"] for t in his if t["valid_stop"])),
        "his_venues": dict(Counter(t["venue"] for t in his)),
        "events": len(evs),
        "days": len(days),
    }
    log(f"inputs {inputs}; counts {pre}")
    res, counts, sanity = asyncio.run(collect(days, his_by, ev_by))
    eo = sorted(sanity["entry_vs_open"])
    san = {
        "entry_vs_open_median": eo[len(eo) // 2] if eo else None,
        "entry_vs_open_p90": eo[int(len(eo) * 0.9)] if eo else None,
        "entry_outside_window": sanity["entry_outside_window"],
        "repro_max_abs": sanity["repro_max_abs"],
        "fill_shift_min": {str(k): n for k, n in sorted(sanity["fill_shift"].items(), key=str)},
    }
    n_sim = {s: {m: len(rows) for m, rows in d.items()} for s, d in res.items()}
    log(f"simulated {json.dumps({s: d.get('a_his', 0) for s, d in n_sim.items()})}; skips {dict(counts)}; sanity {san}")
    if san["repro_max_abs"] >= REPRO_TOL:
        print(f"stop: item-5 reproduction failed (max |delta| {san['repro_max_abs']:.3g} >= {REPRO_TOL})", file=sys.stderr)
        return 3
    if a.smoke_days:
        log("smoke done (no R printed)")
        return 0
    out = analyse(res)
    doc = {
        "inputs": inputs,
        "git_head": v.git_head(),
        "pre": pre,
        "skips": dict(counts),
        "sanity": san,
        "n_sim": n_sim,
        **out,
        "verdict": verdict(out),
        "trades": res,
    }
    p = cache / f"run_{datetime.now(UTC).date()}.json"
    v._atomic_write(p, json.dumps(doc, indent=1, default=str))
    for sec in ("levels", "selection", "management", "costs", "variants"):
        print(f"\n== {sec} (mean R per trade, 95 % CI, day blocks)")
        for k, c in out[sec].items():
            if sec != "levels" or "|p5_taker" not in k or k.startswith(("H91|", "E136|")):
                print(fmt(k, c))
    print("\n== verdict")
    print("\n".join(doc["verdict"]))
    log(f"wrote {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
