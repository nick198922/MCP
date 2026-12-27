"""S16: how many independent bets sit in simultaneously open demo positions (weekly audit 22.12; registration in
IDEA-20261030-demo-setups-depth, item «S16 — скільки незалежних ставок у одночасно відкритих позиціях»).

Reads ``demo_trade`` read-only; no network. Stages:
  smoke  row counts by status / side / timeframe, closed with R, gold rows, time-unit check (no overlaps, clusters, R)
  run    the same sample counters in the header (statuses, other statuses, closed without finite R, gold rows),
         then the registered tables: concurrent counts, peaks (15.12 check), clusters, R per trade vs per cluster, ICC,
         within-cluster pair correlation, effective n and the registered reading. Full text also goes to --out.

    uv run python scripts/verify_s16_independent_bets.py --stage smoke
    uv run python scripts/verify_s16_independent_bets.py --stage run --out ~/.cache/tradedesk-agents/s16-independent-bets/run.txt
"""

from __future__ import annotations

import argparse
import resource
import sqlite3
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py

from tradedesk.analytics import concurrent_bets as cb

DB = Path("/var/lib/tradedesk-mcp/tradedesk.sqlite")
CACHE = Path.home() / ".cache/tradedesk-agents/s16-independent-bets"
SETUP = "S16"
CHECK_DAY = "2026-12-15"  # audit 22.12: six S16 positions open at once on 15.12
MS_2026 = 1_767_225_600_000  # 2026-01-01 UTC in ms: earlier timestamps would mean seconds


def load(db: Path, setup: str) -> list[dict[str, Any]]:
    con = cmn.connect_ro(db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM demo_trade WHERE setup = ? ORDER BY opened_ts", (setup,))]
    finally:
        con.close()


def _t(ms: float | None) -> str:
    return "—" if ms is None else datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def _f(x: float | None, nd: int = 3, sign: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x:+.{nd}f}" if sign else f"{x:.{nd}f}"


def _seen(trades: list[dict[str, Any]], now_ms: int) -> list[dict[str, Any]]:
    return [t for t in trades if (cb._num(t.get("opened_ts")) or cb._num(t.get("signal_ts")) or 0) <= now_ms]


def counter_lines(trades: list[dict[str, Any]], now_ms: int) -> list[str]:
    """Sample counters printed by both stages, so a run report does not lean on a smoke taken at another moment."""
    seen = _seen(trades, now_ms)
    st = Counter(str(t.get("status")) for t in seen)
    gold = sum(1 for t in seen if cb.is_gold(t.get("symbol")))
    pos = cb.positions(trades, now_ms, setup=SETUP)
    closed = [p for p in pos if p["closed"]]
    with_r = sum(1 for p in closed if p["r"] is not None)
    return [
        "рядків за статусом (≤ now): " + (", ".join(f"{s} {k}" for s, k in sorted(st.items())) or "—"),
        f"позицій (open/closed, opened_ts ≤ now, без золота) {len(pos)}; із них закритих {len(closed)}, "
        f"закритих із R {with_r}, закритих без скінченного R {len(closed) - with_r}, відкритих на зрізі {len(pos) - len(closed)}",
        f"не позиції (інші статуси) {sum(1 for t in seen if t.get('status') not in cb.POSITION_STATUSES)}; золотих рядків {gold}",
    ]


def smoke_lines(trades: list[dict[str, Any]], now_ms: int) -> list[str]:
    seen = _seen(trades, now_ms)
    by = Counter((str(t.get("status")), str(t.get("side")), str(t.get("timeframe"))) for t in seen)
    out = ["статус | бік | таймфрейм | рядків"]
    out += [f"{s} | {sd} | {tf} | {k}" for (s, sd, tf), k in sorted(by.items())]
    pos = cb.positions(trades, now_ms, setup=SETUP)
    bad_units = [
        t.get("link_id")
        for t in seen
        if t.get("status") in cb.POSITION_STATUSES
        and any((v := cb._num(t.get(k))) is not None and v < MS_2026 for k in ("opened_ts", "closed_ts", "signal_ts"))
    ]
    inverted = [p["link_id"] for p in pos if p["closed"] and p["end"] <= p["open"]]
    out += counter_lines(trades, now_ms)
    out.append(f"одиниці часу: рядків із часом < 2026-01-01 у мс {len(bad_units)}; закритих з кінцем ≤ відкриття {len(inverted)}")
    return out


def side_block(pos: list[dict[str, Any]], side: str | None) -> list[str]:
    s = cb.summary(pos, side)
    pt, pc = s["per_trade"], s["per_cluster"]
    big = s["biggest"]
    lab = side or "усі"
    return [
        f"[{lab}] N закритих {s['n']}; кластерів n_c {s['n_clusters']} (неповних {s['incomplete']}; кластерів лише з відкритих "
        f"{s['open_only_clusters']}); днів сигналу {s['signal_days']}; n_c/N {_f(s['ratio'], 2, False)} → читання {s['reading']}",
        f"  інших того самого боку одночасно: розподіл {s['conc_dist']}, середнє {_f(s['conc_mean'], 2, False)}, "
        f"частка з ≥ 1 {_f(s['conc_share_any'], 2, False)}",
        f"  розміри кластерів (закриті) {s['size_dist']}; найбільший: "
        + (
            "—"
            if big is None
            else f"{big['side']} {_t(big['start'])} – {_t(big['end'])}, закритих {big['size']}, позицій {big['positions']}"
        ),
        f"  R по угодах: n {pt['n']}, ΣR {_f(pt['sum'], 2)}, середнє {_f(pt['mean'])}, SD {_f(pt['sd'], 3, False)}, SE {_f(pt['se'], 3, False)}",
        f"  R по кластерах: n_c {pc['n']}, середнє {_f(pc['mean'])}, SD {_f(pc['sd'], 3, False)}, SE {_f(pc['se'], 3, False)}",
        f"  ICC (ANOVA) {_f(s['icc'])}; парна кореляція {_f(s['corr'])} ({s['pairs']} пар, кластерів з ≥ 2 закритими {s['multi_clusters']})"
        + (" — ненадійно (< 3 таких кластерів)" if s["unreliable"] else ""),
        f"  ефективне n: n_c {s['n_clusters']}, Kish {_f(s['neff'], 1, False)}; угод для 30 незалежних: за n_c "
        f"{s['need_30_clusters'] or '—'}, за Kish {s['need_30_kish'] or '—'}",
    ]


def run_lines(pos: list[dict[str, Any]], now_ms: int) -> list[str]:
    out = ["A. Підсумок (основний рядок — без золота)"]
    for side in (None, "short", "long"):
        out += side_block(pos, side)
    lo = int(datetime.fromisoformat(CHECK_DAY).replace(tzinfo=UTC).timestamp() * 1000)
    out += ["", "B. Пік одночасно відкритих позицій S16 (контроль: аудит 22.12 — шість 15.12)"]
    for side in (None, "short", "long"):
        k, when = cb.peak_open(pos, side)
        kd, wd = cb.peak_open(pos, side, lo, lo + 86_400_000)
        out.append(f"{side or 'усі'}: за весь період {k} ({_t(when)}); за UTC-добу {CHECK_DAY} {kd} ({_t(wd)})")
    conc = cb.concurrent_counts(pos)
    cl = cb.clusters(pos)
    cid = {p["link_id"]: i + 1 for i, c in enumerate(cl) for p in c}
    out += ["", "C. Угоди (закриті з R): монета | бік | тф | відкрито | кінець | інших одночасно | кластер | R"]
    for p in pos:
        if p["closed"] and p["r"] is not None:
            out.append(
                f"{p['coin']} | {p['side']} | {p['timeframe']} | {_t(p['open'])} | {_t(p['end'])} | {conc[p['link_id']]} | "
                f"{cid[p['link_id']]} | {_f(p['r'], 2)}"
            )
    out += ["", "D. Кластери: № | бік | від | до | позицій | закритих з R | середнє R | неповний"]
    for i, c in enumerate(cl):
        rs = [p["r"] for p in c if p["closed"] and p["r"] is not None]
        mean = sum(rs) / len(rs) if rs else None
        out.append(
            f"{i + 1} | {c[0]['side']} | {_t(min(p['open'] for p in c))} | {_t(max(p['end'] for p in c))} | {len(c)} | {len(rs)} | "
            f"{_f(mean, 2)} | {'так' if any(not p['closed'] for p in c) else ''}"
        )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=("smoke", "run"), required=True)
    ap.add_argument("--db", type=Path, default=DB)
    ap.add_argument("--now", help="cutoff, ISO UTC (default: the run minute)")
    ap.add_argument("--out", type=Path, default=None, help="full text file (run; default <cache>/run-<minute>.txt)")
    a = ap.parse_args(argv)
    t0 = time.time()
    if a.now:
        now_ms = int(datetime.fromisoformat(a.now).replace(tzinfo=UTC).timestamp() * 1000)
    else:
        now_ms = int(t0 // 60 * 60 * 1000)
    trades = load(a.db, SETUP)
    head = [f"зріз now = {_t(now_ms)} UTC; demo_trade рядків {SETUP} {len(trades)} (БД mode=ro)"]
    if a.stage == "smoke":
        lines = head + smoke_lines(trades, now_ms)
    else:
        pos = cb.positions(trades, now_ms, setup=SETUP)
        lines = head + counter_lines(trades, now_ms) + [""] + run_lines(pos, now_ms)
        gold = cb.positions(trades, now_ms, setup=SETUP, gold=True)
        if len(gold) != len(pos):
            lines += ["", "E. Із золотом"] + [x for side in (None, "short", "long") for x in side_block(gold, side)]
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    lines.append(f"[{time.time() - t0:.1f} s, peak RSS {rss:.0f} MB]")
    text = "\n".join(lines)
    print(text)
    if a.stage == "run":
        path = a.out or CACHE / f"run-{datetime.fromtimestamp(now_ms / 1000, UTC).strftime('%Y%m%dT%H%M')}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        tmp.replace(path)
        print(f"-> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
