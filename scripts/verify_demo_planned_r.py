"""Demo R in units of the planned stop (weekly audit 22.12; registration in IDEA-20261030-demo-setups-depth, item
«R у одиницях планового стопа»).

Reads the demo DB read-only (``demo_trade`` and ``exec_audit`` rows of kind 'signal'); no network. Stages:
  smoke  matching counts only (no R, no ratio): closed trades, matched / unmatched by setup, conflicts, link_id check
  run    the registered table: ratio k distribution, share k < 0.5, mean R as is / in planned units / without the best
         trade, S12 and S39 first; the 10 % stop-limit count. Full text also goes to <cache-dir>/<tag>.txt.

    uv run python scripts/verify_demo_planned_r.py --stage smoke
    uv run python scripts/verify_demo_planned_r.py --stage run
"""

from __future__ import annotations

import argparse
import resource
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py

from tradedesk.analytics import planned_r as pr

DB = Path("/var/lib/tradedesk-mcp/tradedesk.sqlite")
CACHE = Path.home() / ".cache/tradedesk-agents/demo-planned-r"


def load(db: Path, now_ms: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    con = cmn.connect_ro(db)
    con.row_factory = sqlite3.Row
    try:
        trades = [dict(r) for r in con.execute("SELECT * FROM demo_trade ORDER BY signal_ts")]
        sigs = [
            dict(r)
            for r in con.execute(
                "SELECT ts, kind, link_id, symbol, setup, payload FROM exec_audit WHERE kind = 'signal' AND ts <= ? ORDER BY ts",
                (now_ms,),
            )
        ]
    finally:
        con.close()
    return trades, sigs


def _f(x: float | None, nd: int = 3, sign: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x:+.{nd}f}" if sign else f"{x:.{nd}f}"


def _day(ms: int | None) -> str:
    return "—" if ms is None else datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def smoke_lines(rows: list[dict[str, Any]]) -> list[str]:
    out = ["сетап | закритих | зіставлено | не зіставлено (причини) | розбіжні рівні | link_id збігся"]
    for s, m in pr.by_setup(rows):
        out.append(f"{s} | {m['n']} | {m['matched']} | {m['unmatched']} {m['reasons'] or ''} | {m['conflict']} | {m['link_same']}")
    return out


def run_lines(rows: list[dict[str, Any]], lim: dict[str, Any]) -> list[str]:
    out = [
        "A. Відношення k = |вхід − стоп| / |вхід сигналу − стоп сигналу| (вхід = fill угоди)",
        "сетап | n зіст. | мін | p10 | p25 | медіана | p75 | p90 | макс | k<0.5 (частка)",
    ]
    groups = pr.by_setup(rows)
    for s, m in groups:
        q = m["k_q"]
        if q is None:
            out.append(f"{s} | 0 | —")
            continue
        qs = " | ".join(f"{q[p]:.2f}" for p in (0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0))
        out.append(f"{s} | {m['matched']} | {qs} | {m['k_low']} ({m['k_low_share']:.0%})")
    out += [
        "",
        "B. Середній R: як є (усі закриті; зіставлені), у планових одиницях (зіставлені); без найкращої угоди",
        "сетап | n | R як є (усі) | без найкр. | n зіст. | R як є | без найкр. | R план. | без найкр. | ΣR як є | ΣR план. | наближених | прапорець",
    ]
    for s, m in groups:
        out.append(
            f"{s} | {m['n']} | {_f(m['mean_r_all'])} | {_f(m['mean_r_all_wo_best'])} | {m['matched']} | {_f(m['mean_r'])} | "
            f"{_f(m['mean_r_wo_best'])} | {_f(m['mean_r_plan'])} | {_f(m['mean_r_plan_wo_best'])} | {_f(m['sum_r'], 2)} | "
            f"{_f(m['sum_r_plan'], 2)} | {m['approx']} | {'ЗНАК ЗМІНЮЄТЬСЯ' if m['flag'] else ''}"
        )
    out += ["", "C. Найкраща угода (за R як є) по сетапу: монета, сигнал UTC, R як є, k, R план."]
    for s, m in groups:
        b = m["best"]
        if b:
            out.append(f"{s} | {b['coin']} | {_day(b['signal_ts'])} | {_f(b['r'], 2)} | {_f(b['k'], 2, False)} | {_f(b['r_plan'], 2)}")
    out += [
        "",
        "D. Не зіставлені угоди та розбіжні рівні",
        *(
            f"{s}: не зіставлено {m['unmatched']} {m['reasons'] or ''}; розбіжних ключів {m['conflict']}; link_id збігся {m['link_same']} з {m['n']}"
            for s, m in groups
        ),
        "",
        f"E. Ліміт стопа 10 %: ключів сигналів з придатними рівнями {lim['signals']}",
        f"плановий > 10 %, пропозиція ≤ 10 % (проходять лише завдяки перерахованому входу): {len(lim['through'])}; "
        f"із них рядок у demo_trade {lim['through_trades']}, закритих {lim['through_closed']}",
    ]
    for x in lim["through"]:
        out.append(
            f"  {x['setup']} {x['coin']} {x['timeframe']} {x['side']} {_day(x['signal_ts'])}: план {x['plan']:.1%}, "
            f"пропозиція {x['prop']:.1%}, угода {x['status'] or '—'}"
        )
    out.append(f"довідково, плановий ≤ 10 %, пропозиція > 10 % (відмова через перерахований вхід): {len(lim['reverse'])}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=("smoke", "run"), required=True)
    ap.add_argument("--db", type=Path, default=DB)
    ap.add_argument("--cache-dir", type=Path, default=CACHE)
    ap.add_argument("--now", help="cutoff, ISO UTC (default: the run minute)")
    ap.add_argument("--tag", default=None)
    a = ap.parse_args(argv)
    t0 = time.time()
    if a.now:
        now_ms = int(datetime.fromisoformat(a.now).replace(tzinfo=UTC).timestamp() * 1000)
    else:
        now_ms = int(t0 // 60 * 60 * 1000)
    trades, sigs = load(a.db, now_ms)
    rows = pr.rows_for(trades, sigs, now_ms)
    head = [
        f"зріз now = {_day(now_ms)} UTC; demo_trade рядків {len(trades)}, exec_audit signal рядків {len(sigs)}, закритих із R {len(rows)}"
    ]
    lines = head + (smoke_lines(rows) if a.stage == "smoke" else run_lines(rows, pr.stop_limit(sigs, trades, now_ms)))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    lines.append(f"[{time.time() - t0:.1f} s, peak RSS {rss:.0f} MB]")
    text = "\n".join(lines)
    print(text)
    if a.stage == "run":
        a.cache_dir.mkdir(parents=True, exist_ok=True)
        path = a.cache_dir / f"{a.tag or 'run-' + datetime.fromtimestamp(now_ms / 1000, UTC).strftime('%Y%m%dT%H%M')}.txt"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        tmp.replace(path)
        print(f"-> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
