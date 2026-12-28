"""EXPLORATORY breakdown of the Savage item-10 run (docs/verification/2026-12-28-savage-gap-decomposition.md).

Written after the results were read; nothing here is a registered test. It reads the frozen run JSON
(`savage_gap/run_2026-12-28.json`) and the item-1 trade table, runs no new simulation and does no network I/O.
Prints six splits of H91 (all computed splits are shown in the report), the stop-before-T1 share by
announcement group and the tightest stops with their group.

    uv run python scripts/explore_savage_gap.py [--cache-dir ~/.cache/tradedesk-agents]
"""

from __future__ import annotations

import argparse
import json
import random
import statistics as st
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow.parquet as pq

SPLITS = ("announced_before_move", "live_on_stream", "result_visible", "confidence", "bars_venue", "side")


def net(t: dict, fee: str) -> float:
    return t["gross"] - t["costs"][fee]


def ci(xs: list[float], days: list[str], n: int = 5000, seed: int = 1) -> tuple[float, float]:
    """Percentile bootstrap of the mean over ET-day blocks (95 %)."""
    by: dict[str, list[float]] = defaultdict(list)
    for x, dd in zip(xs, days, strict=True):
        by[dd].append(x)
    keys = list(by)
    rng = random.Random(seed)
    ms = []
    for _ in range(n):
        s: list[float] = []
        for _k in keys:
            s += by[rng.choice(keys)]
        ms.append(sum(s) / len(s))
    ms.sort()
    return ms[int(0.025 * n)], ms[int(0.975 * n)]


def line(name: str, ts: list[dict], fee: str = "bybit_taker") -> str:
    xs = [net(t, fee) for t in ts]
    if not xs:
        return f"{name:44s} n   0"
    lo, hi = ci(xs, [t["day"] for t in ts]) if len(xs) > 3 else (float("nan"), float("nan"))
    stops = sum(t["kinds"][0] == "stop" for t in ts)
    return f"{name:44s} n {len(xs):3d}  E[R] {st.mean(xs):+.3f} [{lo:+.3f}, {hi:+.3f}]  stop<T1 {stops}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache-dir", default=str(Path.home() / ".cache/tradedesk-agents"))
    cache = Path(ap.parse_args().cache_dir)
    d = json.loads((cache / "savage_gap/run_2026-12-28.json").read_text())
    table = pq.read_table(cache / "savage_entry_factors/trades_2026-12-27/savage_trades.parquet")
    rows = {int(r["trade_id"]): r for r in table.to_pylist()}

    for mg in ("a_his", "b_item5"):
        h = d["trades"]["H91"][mg]
        e = d["trades"]["E136"][mg]
        print(f"== {mg}, Bybit taker")
        print(line("H91 all", h))
        xs = sorted(h, key=lambda t: net(t, "bybit_taker"), reverse=True)
        print(line("H91 without top 5", xs[5:]))
        print(line("H91 without top 10", xs[10:]))
        for key in SPLITS:
            g: dict[str, list[dict]] = defaultdict(list)
            for t in h:
                g[str(rows[t["id"]][key])].append(t)
            for k in sorted(g):
                print(line(f"H91 {key}={k}", g[k]))
        print(line("E136 all", e))
        print("kinds H91", Counter("+".join(t["kinds"]) for t in h).most_common(8))
        print("kinds E136", Counter("+".join(t["kinds"]) for t in e).most_common(8))

    h = d["trades"]["H91"]["b_item5"]
    width = sorted(
        ((abs(rows[t["id"]]["entry"] - rows[t["id"]]["stop"]) / rows[t["id"]]["entry"], t) for t in h),
        key=lambda wt: wt[0],
    )
    print("== 8 tightest stops (b): stop %, announced_before_move, gross R")
    for w, t in width[:8]:
        print(f"  {w * 100:.2f} %  {rows[t['id']]['announced_before_move']!s:6s}  {t['gross']:+.2f}")


if __name__ == "__main__":
    main()
