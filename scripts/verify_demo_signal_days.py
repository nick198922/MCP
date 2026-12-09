"""«Один день сигналу — одна ставка» for demo trades closed in a window: descriptive rows, no verdict.

Registration: docs/ideas/IDEA-20261030-demo-setups-depth.md, section «Попередня реєстрація: один день сигналу — одна
ставка». Reads ``demo_trade`` read-only (closed rows with ``r_multiple``, ``closed_ts`` in [--since, --until)), prints
the rows for all trades, shorts, longs and each setup, and for shorts the placebo scope (protocol v2 needs candles and a
passed horizon: the Δ itself comes from ``verify_demo_vs_placebo.py``) with the v2 window that would cover them, as its
``--stage counts`` computes it from every row of the setups (open rows block it). No network.

    uv run python scripts/verify_demo_signal_days.py --since 2026-12-01T18:05 --until 2026-12-08T18:05
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py

from tradedesk.analytics import demo_placebo as dp
from tradedesk.analytics import signal_days as sd
from tradedesk.analytics.setup_signals import TF_MS
from tradedesk.analytics.stuck_demo import hold_ms
from tradedesk.execution.demo_trader import DEFAULT_DB  # read-only constant

DEFAULT_OUT = "~/.cache/tradedesk-agents/demo-signal-days"


def utc_ms(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC).timestamp() * 1000)


def load(db: str, since: int, until: int) -> list[dict[str, Any]]:
    con = cmn.connect_ro(db)
    try:
        con.row_factory = sqlite3.Row
        q = (
            "SELECT * FROM demo_trade WHERE status = 'closed' AND r_multiple IS NOT NULL AND closed_ts >= ? AND closed_ts < ? "
            "ORDER BY closed_ts, link_id"
        )
        return [dict(r) for r in con.execute(q, (since, until))]
    finally:
        con.close()


def load_all(db: str) -> list[dict[str, Any]]:
    """Every ``demo_trade`` row (any status), as ``verify_demo_vs_placebo.read_rows`` reads them for the v2 window."""
    con = cmn.connect_ro(db)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute("SELECT * FROM demo_trade ORDER BY signal_ts")]
    finally:
        con.close()


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def v2_window_line(sub: list[dict[str, Any]], every: list[dict[str, Any]]) -> str | None:
    """The v2 window that would cover the 4h shorts of ``sub``, computed as ``verify_demo_vs_placebo.py --stage counts``
    does: the setups of those shorts, ``--signal-before`` the minute after the last one's signal, every row of those
    setups signalled before it (all sides, timeframes, versions); its placebo horizon over the closed rows and the rows
    that block it (open, or closed without ``closed_ts``: each moves the date later once it closes). None: no such short."""
    inn = [r for r in sub if r.get("side") == "short" and r.get("timeframe") in sd.PLACEBO_TFS and r.get("signal_ts") is not None]
    if not inn:
        return None
    setups = tuple(sorted({str(r["setup"]) for r in inn}))
    sb = max(int(r["signal_ts"]) for r in inn) // 60_000 * 60_000 + 60_000
    closed, _, block = dp.select_signal_window([r for r in every if r.get("signal_ts") is not None], setups, sb)
    hz = dp.placebo_horizon_end([r for r in closed if r.get("timeframe") in TF_MS], TF_MS, hold_ms)
    tfs = ", ".join(f"{k} {v}" for k, v in sorted(Counter(str(r.get("timeframe")) for r in closed).items()))
    blk = f"; блокують {len(block)} незакритих — v2 відмовить, поки вони не закриються" if block else ""
    return (
        f"v2 --setups {','.join(setups)} --signal-before {iso(sb).replace(' ', 'T')}: закритих у вікні {len(closed)} ({tfs}), "
        f"горизонт {iso(hz) if hz is not None else '—'} UTC{blk} (як --stage counts на момент друку)"
    )


def lines(rows: list[dict[str, Any]], now_ms: int, every: list[dict[str, Any]] | None = None) -> list[str]:
    out = []
    groups: list[tuple[str, list[dict[str, Any]]]] = [
        ("усі", rows),
        ("шорти", [r for r in rows if r.get("side") == "short"]),
        ("лонги", [r for r in rows if r.get("side") == "long"]),
    ]
    groups += [(f"{s}", [r for r in rows if r.get("setup") == s]) for s in sorted({str(r.get("setup")) for r in rows})]
    for name, sub in groups:
        d = sd.day_share(sub)
        mean = "—" if d.mean is None else f"{d.mean:+.3f}"
        out.append(f"- {name:<6} n {d.n:>3}, Σ R {d.total:+.2f}, середній R {mean}")
        out.append(f"    {sd.day_share_text(d)}")
        if any(r.get("side") == "short" for r in sub):
            out.append(f"    {sd.placebo_text(sd.placebo_scope(sub, now_ms, TF_MS, hold_ms))}")
            if every is not None and (w := v2_window_line(sub, every)) is not None:
                out.append(f"    {w}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--since", required=True, help="UTC YYYY-MM-DDTHH:MM, closed_ts >= it")
    ap.add_argument("--until", required=True, help="UTC YYYY-MM-DDTHH:MM, closed_ts < it")
    ap.add_argument("--out-dir", default=DEFAULT_OUT)
    ap.add_argument("--tag", default="week")
    a = ap.parse_args(argv)
    since, until = utc_ms(a.since), utc_ms(a.until)
    now = int(time.time() * 1000)
    rows = load(a.db, since, until)
    head = [
        f"# один день сигналу — одна ставка; closed_ts у [{a.since}; {a.until}) UTC; БД mode=ro; "
        f"друк {datetime.fromtimestamp(now / 1000, UTC):%Y-%m-%d %H:%M} UTC",
        "R = r_multiple журналу (на ризик угоди, не на капітал); лише описово, вердикту нема",
    ]
    text = "\n".join(head + lines(rows, now, load_all(a.db)))
    out = Path(a.out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{a.tag}.txt").write_text(text + "\n", encoding="utf-8")
    print(text)
    print(f"-> {out / f'{a.tag}.txt'}; peak RSS {cmn.rss_mb():.0f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
