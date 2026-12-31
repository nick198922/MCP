"""Item 16 of IDEA-20261219-savage-system: aggregated spot book delta (CoinGlass minute polls) at C1 events, detector
dumps and session highs / lows, next to the price move over 1-4 h. Descriptive; spec in the card, «Попередня реєстрація
п. 16» (31.12).

    uv run python scripts/verify_savage_p16_agg_delta.py --stage count [--end-day 2026-12-31]
    uv run python scripts/verify_savage_p16_agg_delta.py --stage run --reg-commit <sha> --out <new file.json> \
        [--end-day 2026-12-31]

``count`` prints only event counts and book coverage (no book value, no return). ``run`` refuses unless the registration
commit is an ancestor of HEAD, the guarded code is unchanged since it and clean in the tree, and ``--out`` is new.
Data: CoinGlass live polls (``scripts/coinglass_live.py``, read-only), 1m Binance USD-M BTCUSDT through
``rt.binance_futures`` (per-UTC-day cache of complete days under ``--cache-dir``), detector table
``/var/lib/tradedesk-mcp/savage_detector/factors.csv`` (read-only). No key.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agg_spot_depth_calibration import read_coinglass  # noqa: E402
from common_helpers import read_json, rss_mb, write_json  # noqa: E402

from tradedesk.analytics import agg_spot_depth as asd  # noqa: E402
from tradedesk.analytics import savage_p16_agg_delta as p16  # noqa: E402
from tradedesk.analytics import savage_setup_filter as ssf  # noqa: E402
from tradedesk.analytics.savage_detector import HOLIDAYS  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CG_DIR = Path("/home/tradedesk/private/data/coinglass/live")
FACTORS = Path("/var/lib/tradedesk-mcp/savage_detector/factors.csv")
CACHE = Path.home() / ".cache" / "tradedesk-agents" / "savage_p16_agg_delta"
CARD = "docs/ideas/IDEA-20261219-savage-system.md"
REG_MARK = "Попередня реєстрація п. 16"
FIRST_DAY = date(2026, 12, 11)  # first CoinGlass live file
LOOKS = {date(2026, 12, 31): 1, date(2027, 1, 8): 2}  # registered end days (look 2 = last day of the plan)
BOOK = {"05": "depth_spot_all_BTC_r0.5", "1": "depth_spot_all_BTC_r1"}
GUARDED = (
    "src/tradedesk/analytics/savage_p16_agg_delta.py",
    "scripts/verify_savage_p16_agg_delta.py",
    "src/tradedesk/analytics/savage_setup_filter.py",
    "src/tradedesk/analytics/savage_entry_factors.py",
    "src/tradedesk/analytics/savage_detector.py",
    "src/tradedesk/analytics/tradfi_offhours.py",
    "src/tradedesk/analytics/agg_spot_depth.py",
    "scripts/agg_spot_depth_calibration.py",
    "scripts/agg_spot_depth.py",
    "pyproject.toml",
    "uv.lock",
)


def emit(s: str) -> None:
    print(s, flush=True)


# ---------------------------------------------------------------- guard


def git(*args: str, root: Path = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)


def refusals(reg: str | None, out: Path | None, root: Path = ROOT) -> list[str]:
    """Reasons to refuse ``--stage run`` (empty list = go)."""
    bad = []
    if not reg:
        bad.append("--reg-commit is required")
    if out is None:
        bad.append("--out is required")
    elif out.exists():
        bad.append(f"{out} exists (one run only)")
    if bad:
        return bad
    if git("merge-base", "--is-ancestor", reg, "HEAD", root=root).returncode != 0:
        bad.append(f"{reg} is not an ancestor of HEAD")
    d = git("diff", "--quiet", reg, "HEAD", "--", *GUARDED, root=root)
    if d.returncode != 0:
        bad.append(f"guarded files changed since {reg} (git diff rc {d.returncode})")
    s = git("status", "--porcelain", "--", *GUARDED, root=root)
    if s.returncode != 0 or s.stdout.strip():
        bad.append(f"uncommitted guarded files or git error: {s.stdout.strip() or s.stderr.strip()}")
    c = git("show", f"{reg}:{CARD}", root=root)
    if c.returncode != 0 or REG_MARK not in c.stdout:
        bad.append(f"the card at {reg} has no «{REG_MARK}»")
    return bad


# ---------------------------------------------------------------- data


def et_days(first: date, last: date) -> list[date]:
    out, d = [], first
    while d <= last:
        out.append(d)
        d += timedelta(days=1)
    return out


def load_book(cg_dir: Path) -> tuple[dict[str, p16.Polls], dict[str, Any]]:
    recs = read_coinglass(cg_dir, set(BOOK.values()))
    polls, cov = {}, {}
    for name, key in BOOK.items():
        pts = p16.imbalance_points(asd.coinglass_points(recs, key))
        polls[name] = p16.Polls(pts)
        t = polls[name].t
        cov[name] = {"polls": len(t), "first": t[0] * 60 if t else None, "last": t[-1] * 60 if t else None}
    return polls, cov


async def day_rows(rt, d: date, cache: Path, now_ms: int) -> list[list[float]]:
    """1m USD-M BTCUSDT of UTC day d: [open_ms, o, h, l, c]; complete past days are cached."""
    p = cache / "k1m" / f"{d}.json"
    if p.exists():
        try:
            doc = read_json(p)
            if isinstance(doc, dict) and doc.get("complete") and len(doc.get("rows", [])) == 1440:
                return doc["rows"]
        except (OSError, ValueError):
            pass
    s = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000)
    e = min(s + 86_400_000, now_ms - 60_000)
    if e <= s:
        return []
    f = await rt.binance_futures.klines_range("BTCUSDT", "1m", s, e, max_pages=2)
    rows = [[int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])] for r in f.data["rows"] if int(r[0]) + 60_000 <= now_ms]
    if len(rows) == 1440 and s + 86_400_000 + 3_600_000 <= now_ms:
        write_json(p, {"day": str(d), "complete": True, "source": "binance_futures fapi/v1/klines", "rows": rows})
    return rows


async def load_bars(first: date, last: date, cache: Path, now_ms: int) -> ssf.Ohlc:
    from tradedesk.server import build_server

    _, rt = build_server()
    o, h, lo, c = {}, {}, {}, {}
    for d in et_days(first, last):
        for r in await day_rows(rt, d, cache, now_ms):
            m = r[0] // 60_000
            o[m], h[m], lo[m], c[m] = r[1], r[2], r[3], r[4]
        emit(f"bars {d}: total {len(c)} rss {rss_mb():.0f} MB")
    return ssf.Ohlc(o, h, lo, c)


def detector_dumps(path: Path, days: set[date]) -> list[tuple[int, int, date]]:
    """(anchor = first breaking spot bar, side, day) of the detector's session rows; per date a 'live' row wins over
    'backfill', then the latest run."""
    best: dict[str, dict] = {}
    with path.open(newline="") as f:
        for r in csv.DictReader(f):
            if r.get("phase") != "session":
                continue
            k = r["date"]
            key = (r.get("run_kind") == "live", r.get("run_utc", ""))
            if k not in best or key > (best[k].get("run_kind") == "live", best[k].get("run_utc", "")):
                best[k] = r
    out = []
    for k, r in sorted(best.items()):
        d = date.fromisoformat(k)
        if d not in days or r.get("dump_side") not in ("up", "down") or not r.get("dump_ms"):
            continue
        out.append((int(float(r["dump_ms"])) // 60_000, 1 if r["dump_side"] == "down" else -1, d))
    return out


def anchors(bars: ssf.Ohlc, days: list[date]) -> dict[str, list[tuple[int, int, date]]]:
    out = {"C1": p16.c1_anchors(bars, days, HOLIDAYS), "dump": detector_dumps(FACTORS, set(days)), "extreme": []}
    for d in days:
        out["extreme"] += p16.session_extremes(bars, d, HOLIDAYS, ssf.SHORT_DAYS)
    return out


# ---------------------------------------------------------------- stages


def count_stage(ev: dict, book: dict[str, p16.Polls]) -> None:
    """Counts only: events per kind and how many have a book percentile at the anchor (no value, no return)."""
    for kind, lst in ev.items():
        per_day: dict[str, int] = {}
        with_pct = 0
        for a, _side, d in lst:
            per_day[str(d)] = per_day.get(str(d), 0) + 1
            if book["05"].trailing_pct(a) is not None:
                with_pct += 1
        emit(f"{kind}: n {len(lst)}, days {len(per_day)}, with ±0.5 % percentile {with_pct}")
        emit("  " + ", ".join(f"{k[5:]}:{v}" for k, v in sorted(per_day.items())))


def fmt(x: float | None, nd: int = 3) -> str:
    return "—" if x is None else f"{x:+.{nd}f}"


def run_stage(ev: dict, book: dict[str, p16.Polls], close: dict[int, float]) -> dict:
    rows = {kind: [p16.event_row(kind, a, s, d, book, close) for a, s, d in lst] for kind, lst in ev.items()}
    res: dict[str, Any] = {"rows": rows, "stats": {}}
    c1 = rows["C1"]
    prim = p16.day_block_rho_ci(p16.pairs(c1, "x05", f"y{p16.PRIMARY_H}"))
    res["primary"] = {**prim, "verdict": p16.verdict(prim)}
    emit(
        f"PRIMARY C1 rho(x05, y240): n {prim['n']} days {prim['days']} rho {fmt(prim['rho'])} "
        f"CI [{fmt(prim['lo'])}; {fmt(prim['hi'])}] verdict {res['primary']['verdict']}"
    )
    emit("kind  x     h    n  days   rho     lo      hi")
    for kind, rs in rows.items():
        for xk in ("x05", "x1", "dimb05", "dimb1"):
            for h in p16.HORIZONS:
                ci = p16.day_block_rho_ci(p16.pairs(rs, xk, f"y{h}"))
                res["stats"][f"{kind}|{xk}|{h}"] = ci
                emit(f"{kind:7} {xk:6} {h:3} {ci['n']:4} {ci['days']:3} {fmt(ci['rho'])} {fmt(ci['lo'])} {fmt(ci['hi'])}")
    emit("terciles of x05 (y in bp): kind h tercile n mean median up_share")
    for kind, rs in rows.items():
        for h in p16.HORIZONS:
            for t in p16.tercile_table(p16.pairs(rs, "x05", f"y{h}")):
                res["stats"][f"terc|{kind}|{h}|{t['tercile']}"] = t
                m = None if t["mean"] is None else t["mean"] * 1e4
                md = None if t["median"] is None else t["median"] * 1e4
                emit(f"  {kind:7} {h:3} {t['tercile']:18} {t['n']:3} {fmt(m, 1)} {fmt(md, 1)} {fmt(t['up_share'], 2)}")
    emit("signed percentile at the anchor (x05 + 0.5): kind n mean share>0.5")
    for kind, rs in rows.items():
        xs = [r["x05"] for r in rs if r["x05"] is not None]
        if xs:
            share = sum(1 for x in xs if x > 0) / len(xs)
            emit(f"  {kind:7} {len(xs):4} {sum(xs) / len(xs) + 0.5:.3f} {share:.3f}")
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=("count", "run"), required=True)
    ap.add_argument("--end-day", default="2026-12-31")
    ap.add_argument("--reg-commit")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--cache-dir", type=Path, default=CACHE)
    ap.add_argument("--cg-dir", type=Path, default=CG_DIR)
    a = ap.parse_args(argv)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    end = date.fromisoformat(a.end_day)
    if end not in LOOKS:
        raise SystemExit(f"--end-day must be one of the registered looks {sorted(map(str, LOOKS))}")
    if a.stage == "run":
        ready = (ssf.session_end_minute(end, ssf.SHORT_DAYS) + 1 + max(p16.HORIZONS)) * 60_000
        if time.time() * 1000 < ready:
            raise SystemExit(f"refused: the last 4 h moves of {end} close at {datetime.fromtimestamp(ready / 1000, UTC)}")
        bad = refusals(a.reg_commit, a.out)
        if bad:
            raise SystemExit("refused: " + "; ".join(bad))
        out_f = a.out.open("x")  # claim the file before any number exists
        emit(f"HEAD {git('rev-parse', 'HEAD').stdout.strip()} reg {a.reg_commit} look {LOOKS[end]}")
    if not a.cg_dir.is_dir() or not any(a.cg_dir.glob("*.jsonl")):
        raise SystemExit(f"no CoinGlass live files in {a.cg_dir}")
    now_ms = int(time.time() * 1000)
    book, cov = load_book(a.cg_dir)
    emit(f"book coverage {json.dumps(cov)} rss {rss_mb():.0f} MB")
    days = et_days(FIRST_DAY, end)
    bars = asyncio.run(load_bars(FIRST_DAY - timedelta(days=1), end + timedelta(days=1), a.cache_dir, now_ms))
    ev = anchors(bars, days)
    if a.stage == "count":
        count_stage(ev, book)
        return 0
    res = run_stage(ev, book, dict(bars.close))
    if LOOKS[end] == 2:
        emit("look 2: descriptive update only, the registered verdict is the one of look 1")
        res["primary"]["verdict"] = "look 2: descriptive"
    res["meta"] = {"now_ms": now_ms, "end_day": str(end), "look": LOOKS[end], "reg": a.reg_commit, "coverage": cov}
    json.dump(res, out_f, ensure_ascii=False, default=str)
    out_f.close()
    emit(f"wrote {a.out} rss {rss_mb():.0f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
