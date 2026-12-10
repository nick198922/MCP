#!/usr/bin/env python3
"""S14: the 1d branch apart and trend_ok on the entry bar (weekly audit 08.12; bookkeeping, no demo R).

Registration: docs/ideas/IDEA-20261030-demo-setups-depth.md, section «Попередня реєстрація: S14, гілка 1d і trend_ok на
свічці входу». Two stages, neither prints a demo R:

  count  part C: every S14 demo trade with a fill (status closed / open) signalled before --cutoff, its Bybit candles
         (the live window of 999 bars up to the signal bar, cached per file), and ``analytics/s14_entry_trend``: is
         ``trend_ok`` still met on the signal (entry) bar? Counts by side and timeframe. DB read-only.
  band   part A.3: the passport's n = 30 band of the 1d rows (the passport verdict sample V = top-250 >= $1M + demo
         selection, its own chain, OOS from 2025-03, tf 1d; shorts and both sides), from the passport cache
         (~/.cache/tradedesk-agents/setup_passport/S14/cands); plus the 1d-only chain (``--tf 1d`` of the passport)
         as a descriptive row. Passport R only. Writes the verdict-sample 1d rows to ``band_1d_rows.json`` in the
         cache dir for ``verify_s38_demo_vs_passport.py --setup S14 --stage run`` (A.3 / A.4 rows).

  uv run python scripts/verify_s14_1d_branch.py --stage count --cutoff 2026-12-09T15:40
  uv run python scripts/verify_s14_1d_branch.py --stage band
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common_helpers as cmn  # noqa: E402
import demo_vs_backtest as dvb  # noqa: E402
import verify_s12_demo_vs_passport as v12  # noqa: E402

from tradedesk.analytics import s14_entry_trend as et  # noqa: E402
from tradedesk.analytics import setup_signals as ss  # noqa: E402
from tradedesk.analytics.demo_vs_backtest import LIVE_WINDOW  # noqa: E402
from tradedesk.analytics.setup_signals import TF_MS  # noqa: E402

DEFAULT_CACHE = "~/.cache/tradedesk-agents/s14-1d-branch"
FILLED = ("closed", "open")


def ms(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC).timestamp() * 1000)


def load(db: str, cutoff_ms: int) -> tuple[list[dict[str, Any]], Counter[str]]:
    """(S14 rows with a fill signalled before the cutoff, counts of the other statuses); read-only."""
    con = cmn.connect_ro(db)
    try:
        con.row_factory = sqlite3.Row
        rows = [
            dict(r) for r in con.execute("SELECT * FROM demo_trade WHERE setup = 'S14' AND signal_ts < ? ORDER BY signal_ts", (cutoff_ms,))
        ]
    finally:
        con.close()
    other = Counter(str(r.get("status")) for r in rows if r.get("status") not in FILLED)
    return [r for r in rows if r.get("status") in FILLED], other


def stage_count(db: str, cutoff_ms: int, cache: Path, venue: str = "bybit") -> list[str]:
    """``venue``: the candle venue (the journal's 'bybit-demo' has no public candles; the S38 script uses 'bybit')."""
    rows, other = load(db, cutoff_ms)
    from tradedesk.config import Settings
    from tradedesk.core.envelope import Builder
    from tradedesk.runtime import Runtime

    rt = Runtime(dataclasses.replace(Settings.from_env(), db_path=""))
    b = Builder()
    fetch = v12.cached(dvb.venue_fetch(rt, b, venue), cache, venue)
    res: list[tuple[dict[str, Any], et.EntryTrend]] = []

    async def go() -> None:
        try:
            for n, r in enumerate(rows, 1):
                tf_ms = TF_MS[str(r["timeframe"])]
                sig = int(r["signal_ts"])
                raw = await fetch(str(r["symbol"]), str(r["timeframe"]), sig - (LIVE_WINDOW - 1) * tf_ms, sig + tf_ms - 1)
                res.append((r, et.entry_trend(dvb.to_bars(raw, tf_ms), str(r["side"]), sig, ss.S14_PARAMS)))
                if n % 10 == 0 or n == len(rows):
                    print(f"  {n}/{len(rows)} rss {cmn.rss_mb():.0f} MB", flush=True)
        finally:
            await rt.aclose()

    asyncio.run(go())
    out = [
        f"S14 демо, угоди із заповненням (closed / open), сигнал до {datetime.fromtimestamp(cutoff_ms / 1000, UTC):%Y-%m-%d %H:%M} UTC: "
        f"{len(rows)}; інші статуси (поза лічбою): {dict(sorted(other.items())) or 'нема'}",
        f"збої провайдера: {len(b.missing)}" + (f" ({b.missing[:3]})" if b.missing else ""),
    ]
    groups: dict[tuple[str, str], list[et.EntryTrend]] = {}
    for r, x in res:
        groups.setdefault((str(r["side"]), str(r["timeframe"])), []).append(x)
    for side in ("long", "short"):
        sub = [x for (sd, _), xs in groups.items() if sd == side for x in xs]
        if sub:
            out.append(et.count_text(f"{side} усі", et.count(sub, ss.S14_PARAMS.trend_bars)))
        for (sd, tf), xs in sorted(groups.items()):
            if sd == side:
                out.append("  " + et.count_text(f"{side} {tf}", et.count(xs, ss.S14_PARAMS.trend_bars)))
    out.append(et.count_text("усі", et.count([x for _, x in res], ss.S14_PARAMS.trend_bars)))
    by_status = Counter((str(r["status"]), x.reproduced and x.at_entry is False) for r, x in res)
    out.append(f"за статусом (status, trend_ok невиконано на вході): {dict(sorted(by_status.items()))}")
    return out


BAND_SAMPLE = "вибірка вердикту паспорта S14 (топ-250 попереднього дня, ≥ $1M, відбір демо, спільний ланцюг), OOS ≥ 2025-03, tf 1d, R B у порядку t_in"


def band_doc(rows: dict[str, Any], check: dict[str, Any], made: str) -> dict[str, Any]:
    """The ``band_1d_rows.json`` document (checked on read by ``s14_entry_trend.band_file_problem``)."""
    return {
        "format": et.BAND_FILE_FORMAT,
        "setup": et.BAND_FILE_SETUP,
        "passport_check": check,
        "sample": BAND_SAMPLE,
        "made": made,
        "rows": rows,
    }


def write_atomic(path: Path, text: str) -> None:
    """Write through a temp file in the same directory and ``replace``: a cut-off write never leaves a half file (temp
    name unique per process and call, removed on error: ``cmn.replace_text``)."""
    cmn.replace_text(path, text, encoding="utf-8")


def stage_band(
    passport: Path, s1_cache: Path, data_dir: Path, rows_out: dict[str, Any] | None = None, check_out: dict[str, Any] | None = None
) -> list[str]:
    """``rows_out`` (if given) gets the passport R of the verdict-sample 1d rows by label (``band_1d_rows.json``, read
    by ``verify_s38_demo_vs_passport.py --setup S14 --stage run`` for A.3 / A.4); ``check_out`` gets the n and E[R] of
    the whole verdict sample (OOS), the passport check written next to them."""
    import verify_course_s14_ema as s1
    import verify_setup_passport as vsp

    from tradedesk.analytics import setup_passport as sp

    out: list[str] = []
    qv = s1.daily_qv(s1_cache, data_dir, s1.eligible_syms(data_dir))
    for tf_only in (None, "1d"):
        vsp.OUT["tf"] = tf_only
        T = vsp.load_rows(passport)
        floor = vsp.SETUPS["S14"][2]
        period = T["t_in"] >= vsp.PASSPORT_MS
        demo = (T["rr"] >= vsp.MIN_RR) & (T["stop_pct"] <= vsp.MAX_STOP) & (T["score"] >= vsp.MIN_SCORE)
        turn5 = np.nan_to_num(T["turn"], nan=-1) >= floor
        in_top = vsp.in_prev_day_top(T, vsp.top_n_days(qv, vsp.top_n_of("S14")))
        V = vsp.chain(T, period & demo & turn5 & in_top, vsp.BAR_CAP.get("S14"))
        OOS = T["t_in"] >= vsp.OOS_MS
        chain_name = "спільний ланцюг 4h+1d (вибірка вердикту паспорта)" if tf_only is None else "власний ланцюг лише 1d (--tf 1d, описово)"
        if tf_only is None:
            r = vsp.ci(T, V & OOS)
            if check_out is not None:
                check_out.update(n=int(r["n"]), mean=float(r["m"]))
            out.append(
                f"звірка з паспортом (вердикт OOS топ-250; там n 1868, −0.049 [−0.188; +0.108]): n {int(r['n'])}, {r['m']:+.3f} [{r['lo']:+.3f}; {r['hi']:+.3f}]"
            )
        for lab, m in (("1d шорти", V & OOS & (T["tf"] == "1d") & (T["side"] == "short")), ("1d обидва боки", V & OOS & (T["tf"] == "1d"))):
            idx = np.flatnonzero(m)
            v, days = et.finite_rows(T["t_in"][idx], T["B"][idx])  # days over the same finite rows as n (review 09.12, п. 4)
            if rows_out is not None and tf_only is None:
                rows_out[lab] = {"r": [float(x) for x in v], "days": days}
            r = vsp.ci(T, m)
            line = f"{chain_name}, {lab}, OOS: n {v.size}, днів сигналу {days}, E[R] {r['m']:+.3f} [{r['lo']:+.3f}; {r['hi']:+.3f}]"
            if v.size >= 30:
                bnd = sp.r_band(v, 30, reps=vsp.N_BOOT, seed=vsp.SEED)
                line += (
                    f"; смуга n 30: i.i.d. {bnd['iid_p5']:+.3f} / {bnd['iid_p50']:+.3f} / {bnd['iid_p95']:+.3f}, "
                    f"ковзні {int(bnd['windows'])} вікон {bnd['roll_p5']:+.3f} / {bnd['roll_p50']:+.3f} / {bnd['roll_p95']:+.3f} "
                    f"(неперекривних вікон {et.non_overlapping_windows(v.size, 30)})"
                )
            else:
                line += "; n < 30 — смуги нема"
            out.append(line)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=("count", "band"), required=True)
    ap.add_argument("--db", default=dvb.DEFAULT_DB)
    ap.add_argument("--cutoff", default="2026-12-09T15:40", help="count: signals before this UTC minute (registered)")
    ap.add_argument("--cache-dir", default=DEFAULT_CACHE)
    ap.add_argument("--passport", default="~/.cache/tradedesk-agents/setup_passport/S14")
    ap.add_argument("--s1-cache", default="~/.cache/tradedesk-agents/course_s14_ema")
    ap.add_argument("--data-dir", default="~/.cache/tradedesk-agents/funding_crowding")
    a = ap.parse_args(argv)
    cache = Path(a.cache_dir).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    t0 = datetime.now(UTC)
    if a.stage == "count":
        lines = stage_count(a.db, ms(a.cutoff), cache)
    else:
        rows: dict[str, Any] = {}
        check: dict[str, Any] = {}
        lines = stage_band(Path(a.passport).expanduser(), Path(a.s1_cache).expanduser(), Path(a.data_dir).expanduser(), rows, check)
        doc = band_doc(rows, check, f"{t0:%Y-%m-%d %H:%M} UTC")
        write_atomic(cache / "band_1d_rows.json", json.dumps(doc, ensure_ascii=False))
        sizes = ", ".join(f"{k} {len(v['r'])}" for k, v in rows.items())
        bad = et.band_file_problem(doc)
        lines.append(f"рядки смуги 1d: {cache / 'band_1d_rows.json'} ({sizes}); перевірка файлу: {bad or 'придатний'}")
    head = f"verify_s14_1d_branch --stage {a.stage} at {t0:%Y-%m-%d %H:%M} UTC; peak rss {cmn.rss_mb():.0f} MB"
    text = "\n".join([head, *lines]) + "\n"
    (cache / f"{a.stage}.txt").write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
