#!/usr/bin/env python3
"""S17 1d: share of limit placements filled within N days of the signal bar's close, passport and demo on one rule
(IDEA-20261030-demo-setups-depth, item «S17 — частка заповнення на фіксованому горизонті»; registration of
2026-12-29 in the card's «Прогрес»). Accounting only: no R or P&L is read or printed.

    uv run python scripts/verify_s17_fill_horizon.py --stage smoke   # files, sample sizes, known number (no N-day share)
    uv run python scripts/verify_s17_fill_horizon.py --stage run --out ~/.cache/tradedesk-agents/s17-fill-horizon/run.txt

No network: the S17 passport cache (``setup_passport/S17/cands``, written by ``verify_setup_passport.py S17 --stage
run`` through the runtime providers), the 1h and turnover caches it used (``course_s14_ema``, ``funding_crowding``)
and the demo DB read-only (``mode=ro``). Rule: ``analytics.fill_horizon`` (anchor = signal bar close; filled within
N = fill before anchor + N; denominator = placements whose horizon has passed; younger ones apart). The passport side
is the verdict sample of the 31.10 passport (``--tf 1d``: top-100 and >= $5M + the demo's selection, chain held from
the placement); each coin's «now» is the end of its 1h data, so a horizon past it is censored.
"""

from __future__ import annotations

import argparse
import dataclasses
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verify_course_s14_ema as s1  # noqa: E402
import verify_setup_passport as vsp  # noqa: E402
from common_helpers import connect_ro, rss_mb  # noqa: E402

from tradedesk.analytics import checkpoint as cp  # noqa: E402
from tradedesk.analytics import fill_horizon as fh  # noqa: E402

DAY_MS = fh.DAY_MS
DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
CACHE = Path.home() / ".cache/tradedesk-agents"
PRIMARY = cp.S17_FILL_HORIZON_DAYS  # registered 29.12: 14 days
SENSITIVITY = (7, 30)  # registered side rows (descriptive)
CHECK = 90  # the limit's own wait: with no censoring it must give the passport's 284 / 320 (OOS)
GUARDED = (
    "src/",
    "scripts/",
    "tests/test_fill_horizon.py",
    "docs/ideas/IDEA-20261030-demo-setups-depth.md",
    "pyproject.toml",
    "uv.lock",
)
LINES: list[str] = []
OUT: Any = None


def emit(s: str = "") -> None:
    print(s, flush=True)
    LINES.append(s)
    if OUT is not None:
        OUT.write(s + "\n")
        OUT.flush()


def _git(*args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    except OSError as e:
        raise SystemExit(f"git {' '.join(args)} failed: {e}") from e
    if r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed ({r.returncode}): {r.stderr.strip()}")
    return r.stdout


def guard(allow_dirty: bool) -> str:
    """Refuse a registered run with uncommitted changes in the code or the card (``--allow-dirty``: tests only)."""
    head = _git("rev-parse", "HEAD").strip()
    bad = [x for x in _git("status", "--porcelain", "--", *GUARDED).splitlines() if x.strip()]
    if bad and not allow_dirty:
        raise SystemExit(f"uncommitted changes in the registered code / card: {bad}")
    return f"commit {head}; allow_dirty {allow_dirty}; незакомічених шляхів під охороною {len(bad)}"


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def pct(x: float | None) -> str:
    return "—" if x is None or x != x else f"{x:.1%}"


# ---------------------------------------------------------------- passport


def passport_sample(a: argparse.Namespace) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """Rows of the S17 1d passport and the verdict-sample mask V (as ``stage_report`` with ``--tf 1d``: P100)."""
    T = vsp.load_rows(a.passport_root / "S17")
    keep = T["tf"] == "1d"
    T = {k: v[keep] for k, v in T.items()}
    elig = s1.eligible_syms(a.data_dir)
    qv = s1.daily_qv(a.s1_cache, a.data_dir, elig)
    demo = (T["rr"] >= vsp.MIN_RR) & (T["stop_pct"] <= vsp.MAX_STOP) & (T["score"] >= vsp.MIN_SCORE)
    turn5 = np.nan_to_num(T["turn"], nan=-1.0) >= vsp.SETUPS["S17"][2]
    period = T["t_in"] >= vsp.PASSPORT_MS
    in_top = vsp.in_prev_day_top(T, vsp.top_n_days(qv, vsp.top_n_of("S17")))
    V = vsp.chain(T, period & demo & turn5 & in_top, vsp.BAR_CAP.get("S17"))
    T["t_fill"] = np.array([-1 if x is None else int(x) for x in T["t_fill"]], dtype=np.int64)
    return T, V


def data_ends(a: argparse.Namespace, syms: list[str]) -> dict[str, int]:
    """End of each coin's cached 1h data (open of the last bar + 1h), UTC ms."""
    out: dict[str, int] = {}
    for s in syms:
        h1, _ = vsp.load_1h_qv(a.s1_cache, a.data_dir, s)
        out[s] = int(h1.t[-1]) + int(h1.bar_ms) if len(h1) else 0
    return out


def passport_fill(T: dict[str, np.ndarray], m: np.ndarray, ends: dict[str, int] | None, days: int) -> fh.HorizonFill:
    """``fill_horizon`` per coin with «now» = the end of its 1h data (``ends``; None = no censoring), summed."""
    groups: dict[str, list[fh.Placement]] = {}
    for i in np.flatnonzero(m):
        f = int(T["t_fill"][i]) if bool(T["filled"][i]) else None
        groups.setdefault(str(T["sym"][i]), []).append(fh.Placement(int(T["t_in"][i]), f))
    big = 2**62
    return fh.combine(fh.horizon_fill(p, days * DAY_MS, big if ends is None else ends[s]) for s, p in groups.items())


# ---------------------------------------------------------------- demo


def demo_trades(db: str) -> list[dict[str, Any]]:
    con = connect_ro(db)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute("SELECT * FROM demo_trade ORDER BY signal_ts")]
    finally:
        con.close()


def s17_spec(days: int) -> cp.DemoSpec:
    spec = next(s for s in cp.DEMO if s.setup == "S17")
    return dataclasses.replace(spec, fill_horizon_days=days)


def demo_row(trades: list[dict[str, Any]], days: int, now_ms: int) -> dict[str, Any]:
    rows = cp.demo_forward(s17_spec(days), trades, now_ms)
    return next(r for r in rows if r["key"] == f"demo:S17:fill_{days}d")


def demo_current(trades: list[dict[str, Any]], now_ms: int) -> list[dict[str, Any]]:
    """S17 1d rows of the current version, as ``demo_forward`` selects them (for the smoke counts)."""
    spec = s17_spec(PRIMARY)
    return [
        t
        for t in trades
        if cp._setup(t.get("setup")) == "S17" and t.get("timeframe") == spec.timeframe and cp._versioned(t, now_ms) in (spec.versions or ())
    ]


# ---------------------------------------------------------------- stages


def stage_smoke(a: argparse.Namespace) -> None:
    t0 = time.time()
    T, V = passport_sample(a)
    oos = T["t_in"] >= vsp.OOS_MS
    F = T["filled"]
    emit(f"паспорт S17 1d: рядків {T['t_in'].size}; вибірка вердикту 2021+ {int(V.sum())}, OOS {int((V & oos).sum())}")
    emit(
        f"відоме число (паспорт 31.10, OOS): заповнено за весь строк {int((V & oos & F).sum())} з {int((V & oos).sum())} (очікується 284 з 320)"
    )
    syms = sorted({str(s) for s in T["sym"][V]})
    ends = data_ends(a, syms)
    cens = int(sum(1 for i in np.flatnonzero(V & oos) if int(T["t_in"][i]) + PRIMARY * DAY_MS > ends[str(T["sym"][i])]))
    emit(f"монет у вибірці {len(syms)}; кінець 1h-даних від {iso(min(ends.values()))} до {iso(max(ends.values()))}")
    emit(f"OOS-розміщень, чий горизонт {PRIMARY} дн. виходить за кінець 1h-даних монети (цензура): {cens}")
    now = int(time.time() * 1000)
    cur = demo_current(demo_trades(a.db), now)
    by = Counter(str(t.get("status")) for t in cur)
    places, no_anchor = cp.horizon_placements(cur, now)
    passed = sum(1 for p in places if p.anchor_ms + PRIMARY * DAY_MS <= now)
    emit(f"демо S17 1d (поточна версія) на {iso(now)} UTC: рядків {len(cur)}; статуси {dict(sorted(by.items()))}")
    emit(f"демо: розміщень для правила {len(places)} (без якоря {no_anchor}); з минулим горизонтом {PRIMARY} дн. {passed}")
    emit(f"час {time.time() - t0:.1f} с; peak RSS {rss_mb():.0f} MB")


def stage_run(a: argparse.Namespace) -> None:
    global OUT
    head = guard(a.allow_dirty)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    OUT = open(a.out, "x", encoding="utf-8")  # noqa: SIM115  (an existing result refuses the run)
    emit(head)
    t0 = time.time()
    now = int(time.time() * 1000)
    emit(f"verify_s17_fill_horizon --stage run at {iso(now)} UTC (зріз демо = цей момент)")
    T, V = passport_sample(a)
    oos = T["t_in"] >= vsp.OOS_MS
    syms = sorted({str(s) for s in T["sym"][V]})
    ends = data_ends(a, syms)
    full = passport_fill(T, V & oos, None, CHECK)
    emit(f"контроль: паспорт OOS за {CHECK} дн. без цензури {full.k} з {full.n} (звіт 31.10: 284 з 320)")
    trades = demo_trades(a.db)
    emit("")
    emit(
        "| N, днів | рядок | паспорт OOS k / n | частка [95 % Wilson] | паспорт 2021+ k / n | частка [95 % Wilson] | демо k / n | частка [95 % Wilson] | демо: молодших (з них заповнені) |"
    )
    emit("|---|---|---|---|---|---|---|---|---|")
    for days in (PRIMARY, *SENSITIVITY, CHECK):
        po = passport_fill(T, V & oos, ends, days)
        pa = passport_fill(T, V, ends, days)
        d = demo_row(trades, days, now)
        dk = d["counters"]["заповнено за горизонт"]
        lo, hi = d["band"]["wilson"]
        young = next((x for x in d["notes"] if x.startswith("розміщень, чий горизонт")), "")
        yv = young.split(": ", 1)[1] if young else "0"
        kind = "основний (зареєстровано)" if days == PRIMARY else ("контроль" if days == CHECK else "чутливість")
        emit(
            f"| {days} | {kind} | {po.k} / {po.n} (цензура {po.young}) | {pct(po.share)} [{pct(po.lo)}; {pct(po.hi)}] | "
            f"{pa.k} / {pa.n} | {pct(pa.share)} [{pct(pa.lo)}; {pct(pa.hi)}] | {dk} / {d['n']} | {pct(d['metric'])} [{pct(lo)}; {pct(hi)}] | {yv} |"
        )
    emit("")
    d = demo_row(trades, PRIMARY, now)
    emit(f"рядок демо N = {PRIMARY} (без паспорта в коді): " + "; ".join(d["notes"]))
    emit(f"час {time.time() - t0:.1f} с; peak RSS {rss_mb():.0f} MB")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--stage", choices=("smoke", "run"), required=True)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--passport-root", type=Path, default=CACHE / "setup_passport")
    ap.add_argument("--s1-cache", type=Path, default=CACHE / "course_s14_ema")
    ap.add_argument("--data-dir", type=Path, default=CACHE / "funding_crowding")
    ap.add_argument("--cache-dir", type=Path, default=CACHE / "s17-fill-horizon")
    ap.add_argument("--out", type=Path, default=None, help="run: output file (refused if it exists)")
    ap.add_argument("--allow-dirty", action="store_true", help="tests only: run with uncommitted guarded paths")
    a = ap.parse_args(argv)
    if a.stage == "smoke":
        stage_smoke(a)
        return 0
    if a.out is None:
        a.out = a.cache_dir / "run.txt"
    stage_run(a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
