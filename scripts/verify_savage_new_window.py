"""Item 12 of IDEA-20261219-savage-system: item 11's hypotheses on data items 4-5 never saw ("Попередня реєстрація п. 12").

    uv run python scripts/verify_savage_new_window.py --coverage --set a       # counts only: days, 1m, events, zones
    uv run python scripts/verify_savage_new_window.py --smoke-days 3 --set c   # the walk runs, prints no R
    uv run python scripts/verify_savage_new_window.py --run pos24 --set a      # ONE run per set, after the REG commit

Events: C1 situations of item 5 (``ssf.day_signals`` + ``ssf.dedup_events``, ET [06:30, 12:30), no model-P filter, no
coverage step, no one-position rule: every event is walked on its own, as E136 of item 10). Levels as item 5 taker
(entry = open(m), dist = max(dn, 0.43 %)), management (a) of item 10 (``savage_gap.HIS``), fees Bybit taker and maker.
1m USD-M BTCUSDT from Binance Vision: set (a) through ``verify_savage_entry_factors.k1m_full_day`` (daily archives,
cache ``k1m_full/``); set (c) from the monthly archives cached by ``verify_nyse_dump.py`` (``nyse_dump/k1m/``, read
only). Spot-book folds are only counted: neither registered hypothesis reads them.

Guard of ``--run`` (critic B 28.12, blocker 3; re-review blocker 1): REG commit set and an ancestor of HEAD, the
registered files (``REGISTERED``: every module of events, calendars, 1m loading, management, and the event seed) and the
registration block of the card unchanged since it (the runner without its REG line), a clean tree, the default cache
only, ``nyse_dump_days.json`` with the registered sha256, no earlier result file of the set; after ``collect()`` the
per-day events and missing 1m must match the registered coverage, else nothing is written. The result is written with
``open(..., "x")``. Set (c) also needs the result of (a) without a kill. Kill wins over ✓ when both hold.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import resource
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_savage_setup_filter as sf  # noqa: E402

from tradedesk.analytics import savage_gap as sg  # noqa: E402
from tradedesk.analytics import savage_new_window as nw  # noqa: E402
from tradedesk.analytics import savage_setup_filter as ssf  # noqa: E402
from tradedesk.analytics.savage_detector import HOLIDAYS as HOLIDAYS_A  # noqa: E402

v = sf.v
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE = v.CACHE_ROOT / "savage_new_window"
SPOT_BOOK = v.CACHE_ROOT / "spot_book" / "BTCUSDT"
NYSE_DUMP_K1M = v.CACHE_ROOT / "nyse_dump" / "k1m"
SEED_EVENTS = ROOT / "src" / "tradedesk" / "data" / "events_seed.json"
WINDOW_A = (date(2025, 12, 1), date(2026, 2, 27))
WINDOW_C = (date(2021, 1, 4), date(2025, 6, 27))
FORWARD_FROM = date(2026, 12, 28)
MGMT = sg.HIS  # registration: the best of item 10 on mechanical events (E136), fixed before the run
MGMT_SECONDARY = sg.ITEM5
# stress row (critic B 28.12, finding 11): +0.02 % on stop, breakeven and time exits; no verdict
STOP_SLIP = sg.Fees("bybit_taker_stop_slip", 0.00055, 0.00055, 0.00075)
FEES = (sg.GROSS, sg.BYBIT_TAKER, sg.BYBIT_MAKER, STOP_SLIP)
SEED, N_BOOT, LEVEL = 20261228, 10_000, 0.95
KILL_UPPER = 0.10  # kill: the upper bound of the 95 % CI of the difference < +0.10R
CONFIRM_POINT = 0.05  # ✓ of the difference: Holm rejects 0 and the point estimate >= +0.05R (fix round 28.12)
MIN_ARM = 30
ALPHA = 0.05
HOLM_M = 2  # confirmatory family: pos24 on (c) and pos24 on the forward (b); (a) and the news flag are outside it
SD_R, DESIGN = 1.0, 1.3
FOLD_HOURS = range(11, 18)
# Every file the events, calendars, 1m loading and management of the run come from (critic B re-review 28.12, blocker 1;
# tests/test_verify_savage_new_window.py checks it against the source files of the objects the runner uses).
REGISTERED = (
    "src/tradedesk/analytics/savage_new_window.py",
    "src/tradedesk/analytics/savage_gap.py",
    "src/tradedesk/analytics/savage_setup_filter.py",
    "src/tradedesk/analytics/savage_entry_factors.py",  # c1_situation, in_session_window, et_day_and_minute, WIN_*
    "src/tradedesk/analytics/savage_detector.py",  # HOLIDAYS of (a), EARLY_CLOSES -> ssf.SHORT_DAYS
    "src/tradedesk/analytics/tradfi_offhours.py",  # NYSE_HOLIDAYS / NYSE_EARLY_CLOSES behind both calendars
    "scripts/verify_nyse_open_absorption.py",  # HOLIDAYS and HALF_DAYS of (c)
    "scripts/verify_catalyst_scalp.py",  # NYSE_HOLIDAYS 2021-2026 behind noa.HOLIDAYS
    "scripts/verify_savage_setup_filter.py",  # day_bars, as_ohlc (1m of (a))
    "scripts/verify_savage_entry_factors.py",  # k1m_full_day, CACHE_ROOT (1m of (a))
    "src/tradedesk/data/events_seed.json",  # releases() -> the news flag
)
# Inputs outside git, pinned at registration (28.12): --run refuses on any other content.
NYSE_DUMP_DAYS_SHA256 = "8f42a44404aab1edcc7768943fd8cb65ce90ddd4430cfb5a16e8adaf861e349e"
# sha256 of per_day_digest() of coverage_<set>_2026-12-28.json: the run refuses (writes and prints nothing) if its own
# events per day or missing 1m minutes per day differ, so a change of events is caught by content, not by paths.
PER_DAY_SHA256 = {
    "a": "64ea87799e1c87484b74e8215b7a0dd71cbad9f71e87f0a9cb438400d49d11cb",  # 61 days, 404 events, 0 missing minutes
    "c": "6201bef2f637569b822b4059a2c81dec1020414e072e3cbee638e3c6ffb42884",  # 1 126 days, 7 909 events, 0 missing
}
RUNNER = "scripts/verify_savage_new_window.py"
CARD = "docs/ideas/IDEA-20261219-savage-system.md"
REG_BLOCK_START = "**Попередня реєстрація п. 12"
REG_LINE = "REG: dict = "
# Filled in a separate commit after the registration commit; --run refuses while it is None.
REG: dict = {"registration_commit": "4c7a183b"}


def log(msg: str) -> None:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"[{datetime.now(UTC):%H:%M:%S}] {msg} (peak RSS {rss:.0f} MB)", flush=True)


@dataclass(frozen=True)
class Window:
    name: str
    first: date
    last: date
    holidays: frozenset[date]
    short_days: frozenset[date]
    period: Callable[[str], str]  # ISO day -> stratum of the breakdown (month on (a), year on (c))


def window(name: str) -> Window:
    if name == "a":
        return Window("a", *WINDOW_A, frozenset(HOLIDAYS_A), ssf.SHORT_DAYS, lambda d: d[:7])
    import verify_nyse_open_absorption as noa  # holidays 2021-2026 incl. 2025-01-09, and the early closes

    half = frozenset(date.fromisoformat(s) for s in noa.HALF_DAYS)
    return Window("c", *WINDOW_C, frozenset(noa.HOLIDAYS), half, lambda d: d[:4])


def nyse_days(w: Window) -> list[date]:
    out, d = [], w.first
    while d <= w.last:
        if d.weekday() < 5 and d not in w.holidays:
            out.append(d)
        d += timedelta(days=1)
    return out


def releases(path: Path = SEED_EVENTS) -> list[int]:
    """Epoch minutes of the seed's high-impact USD releases (CPI, NFP, FOMC). Seed dates before 2026-02 are
    approximations (its own _meta note), so on windows (a) and (c) they serve the descriptive count only."""
    doc = json.loads(path.read_text())
    return sorted(int(e["ts"]) // 60 for e in doc["events"] if e.get("kind") in ("cpi", "nfp", "fomc") and e.get("impact") == "high")


class MonthBars:
    """1m USD-M BTCUSDT of the monthly archives cached by verify_nyse_dump (open_ms, o, h, l, c, base vol, taker buy),
    at most two months in memory."""

    def __init__(self, root: Path = NYSE_DUMP_K1M) -> None:
        self.root, self.mem = root, {}

    def month(self, y: int, m: int) -> dict[int, list[float]]:
        if (y, m) not in self.mem:
            p = self.root / f"um_BTCUSDT_{y:04d}-{m:02d}.npy"
            if not p.exists():
                raise SystemExit(f"missing {p}: run scripts/verify_nyse_dump.py --stage fetch first")
            a = np.load(p)
            if len(self.mem) >= 2:
                self.mem.pop(next(iter(self.mem)))
            self.mem[(y, m)] = {int(r[0]) // 60_000: [float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])] for r in a}
        return self.mem[(y, m)]

    def day(self, d: date) -> dict[int, list[float]]:
        """Bars of UTC days D-1 and D by minute, as ``verify_savage_setup_filter.day_bars`` (volume is base, unused)."""
        out: dict[int, list[float]] = {}
        for x in (d - timedelta(days=1), d):
            lo = int(datetime(x.year, x.month, x.day, tzinfo=UTC).timestamp()) // 60
            mon = self.month(x.year, x.month)
            out |= {k: mon[k] for k in range(lo, lo + 1440) if k in mon}
        return out


def fold_day(d: date) -> dict:
    """Hours 11..17 UTC of the spot-book fold of day d: files present, rows, walls (counts only)."""
    files = rows = walls = 0
    for h in FOLD_HOURS:
        p = SPOT_BOOK / f"{d}" / f"{h:02d}.json"
        if not p.exists():
            continue
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        files += 1
        rows += len(doc.get("rows") or [])
        walls += len(doc.get("walls") or [])
    return {"files": files, "rows": rows, "walls": walls}


def event_rows(bars: ssf.Ohlc, d: date, rel: list[int], holidays: frozenset[date] = frozenset(HOLIDAYS_A)) -> list[dict]:
    """Deduplicated C1 events of day d with their covariates and stop distance (both known at entry; no outcome)."""
    out = []
    for e in ssf.dedup_events(ssf.day_signals(bars, d, holidays)):
        p = nw.pos24(bars.high, bars.low, bars.close, e.minute)
        try:
            o, *_ = bars.bar(e.minute)
            _, h1, l1, _ = bars.bar(e.minute - 1)
            lv = ssf.levels(o, l1 if e.side > 0 else h1, e.side)
            dist, dn = lv.dist, lv.dn
        except ssf.MissingBar:
            dist = dn = None
        out.append(
            {
                "minute": e.minute,
                "side": e.side,
                "day": str(e.day),
                "pos24": p,
                "zone": None if p is None else nw.in_zone(e.side, p),
                "day_sign": nw.day_sign(bars.close, e.minute),
                "news": nw.news_flag(e.minute, rel),
                "dist": dist,
                "dn": dn,
            }
        )
    return out


def walk(bars: ssf.Ohlc, ev: dict, mg: sg.Mgmt, short_days: frozenset[date] = ssf.SHORT_DAYS) -> sg.Outcome | None:
    m, d = ev["minute"], ev["side"]
    try:
        o, *_ = bars.bar(m)
        _, h1, l1, _ = bars.bar(m - 1)
        lv = ssf.levels(o, l1 if d > 0 else h1, d)
        end = ssf.session_end_minute(date.fromisoformat(ev["day"]), short_days)
        return sg.simulate(bars, m, d, lv, end, mg, fees=FEES)
    except ssf.MissingBar:
        return None


async def collect(w: Window, days: list[date], with_r: bool) -> tuple[list[dict], Counter, list[dict]]:
    rt = None
    if w.name == "a":
        from tradedesk.server import build_server

        _, rt = build_server()
        logging.getLogger("httpx").setLevel(logging.WARNING)
    mb = MonthBars() if w.name == "c" else None
    rel = releases()
    evs: list[dict] = []
    counts: Counter = Counter()
    per_day: list[dict] = []
    t_start = time.time()
    for i, d in enumerate(days):
        raw = await sf.day_bars(rt, d) if mb is None else mb.day(d)
        bars, _ = sf.as_ohlc(raw)
        rows = event_rows(bars, d, rel, w.holidays)
        lo = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()) // 60 - 1440
        missing = sum(1 for m in range(lo, lo + 2880) if m not in raw)
        per_day.append({"day": str(d), "k1m_missing": missing, "events": len(rows), **fold_day(d)})
        for ev in rows:
            if with_r:
                for mg in (MGMT, MGMT_SECONDARY):
                    out = walk(bars, ev, mg, w.short_days)
                    if out is None:
                        counts[f"missing_bar_{mg.name}"] += 1
                        ev[mg.name] = None
                    else:
                        ev[mg.name] = {"gross": out.gross, "costs": out.costs, "kinds": list(out.kinds)}
            else:
                counts["walk_ok" if walk(bars, ev, MGMT, w.short_days) is not None else "walk_missing_bar"] += 1
        evs.extend(rows)
        if (i + 1) % (10 if w.name == "a" else 100) == 0 or i + 1 == len(days):
            log(f"day {i + 1}/{len(days)} {d} ({time.time() - t_start:.0f} s)")
    return evs, counts, per_day


def nyse_dump_days(cache_dir: Path) -> dict[str, list[str]]:
    """BTC days with an H1 event of verify_nyse_dump (both sides, NYSE clock) and the subset of S (>= 2/3 signs);
    no outcome is computed. Cached once in ``cache_dir/nyse_dump_days.json``."""
    p = cache_dir / "nyse_dump_days.json"
    if p.exists():
        return json.loads(p.read_text())
    import verify_nyse_dump as vnd

    rows, _ = vnd.entries(vnd.Sym.load("BTCUSDT"))
    h1 = [r for r in rows if r["h"] == "H1"]
    doc = {
        "h1": sorted({r["day"] for r in h1}),
        "s": sorted({r["day"] for r in h1 if (vnd.sign_share(r["f"]) or 0) >= 2 / 3}),
    }
    p.write_text(json.dumps(doc))
    return doc


def median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


def coverage_table(w: Window, evs: list[dict], per_day: list[dict], dump: dict[str, list[str]]) -> dict:
    by_period: dict[str, Counter] = defaultdict(Counter)
    for p in per_day:
        c = by_period[w.period(p["day"])]
        c["days"] += 1
        c["days_k1m_complete"] += p["k1m_missing"] == 0
        c["days_fold_7h"] += p["files"] == len(FOLD_HOURS) and p["rows"] >= 60 * len(FOLD_HOURS) - 10
        c["days_fold_any"] += p["files"] > 0 and p["rows"] > 0
    for e in evs:
        c = by_period[w.period(e["day"])]
        c["events"] += 1
        c["pos24_none"] += e["pos24"] is None
        c["zone"] += e["zone"] is True
        c["out"] += e["zone"] is False
        c["news"] += e["news"]
        c["long"] += e["side"] == 1
    tot: Counter = sum(by_period.values(), Counter())
    n_z, n_o = tot["zone"], tot["out"]
    day_set = {p["day"] for p in per_day}
    h1, s = set(dump["h1"]) & day_set, set(dump["s"]) & day_set
    ev_h1 = [e for e in evs if e["day"] in h1]
    level_m = 1 - ALPHA / HOLM_M
    return {
        "by_period": {k: dict(c) for k, c in sorted(by_period.items())},
        "total": dict(tot),
        "dist_median": {
            "zone": median([e["dist"] for e in evs if e["zone"] is True and e["dist"] is not None]),
            "out": median([e["dist"] for e in evs if e["zone"] is False and e["dist"] is not None]),
        },
        "nyse_dump_overlap": {
            "days_h1": len(h1),
            "days_s": len(s),
            "events_on_h1_days": len(ev_h1),
            "zone_on_h1_days": sum(e["zone"] is True for e in ev_h1),
            "out_on_h1_days": sum(e["zone"] is False for e in ev_h1),
        },
        "mde_diff_95": nw.mde_diff(SD_R, DESIGN, n_z, n_o),
        "mde_diff_design2": nw.mde_diff(SD_R, 2.0, n_z, n_o),
        "mde_diff_holm_step1": nw.mde_diff(SD_R, DESIGN, n_z, n_o, level=level_m),
        "mde_diff_holm_step1_design2": nw.mde_diff(SD_R, 2.0, n_z, n_o, level=level_m),
        "mde_zone_mean_95": nw.mde_mean(SD_R, DESIGN, n_z),
        "mde_news_diff_95": nw.mde_diff(SD_R, DESIGN, tot["news"], tot["events"] - tot["news"]),
    }


def net(ev: dict, mg: str, fees: str) -> float | None:
    o = ev.get(mg)
    return None if o is None else o["gross"] - o["costs"][fees]


def arm(evs: list[dict], mg: str, fees: str, keep) -> list[tuple[date, float]]:
    return [(date.fromisoformat(e["day"]), x) for e in evs if keep(e) and (x := net(e, mg, fees)) is not None]


def stat(arms: list[list[tuple[date, float]]], days: list[date]) -> dict:
    sums = [ssf.day_sums(days, a) for a in arms]
    c = ssf.day_block_ci(sums, seed=SEED, n_boot=N_BOOT, level=LEVEL)
    out = {"point": c.point, "lo": c.lo, "hi": c.hi, "n": [len(a) for a in arms], "dropped": c.n_dropped}
    out["p"] = nw.day_block_p(sums, seed=SEED, n_boot=N_BOOT) if all(len(a) for a in arms) else None
    return out


def zone(e: dict) -> bool:
    return e["zone"] is True


def out_(e: dict) -> bool:
    return e["zone"] is False


def analyse(w: Window, evs: list[dict], days: list[date], dump: dict[str, list[str]]) -> dict:
    """Every registered row of pos24 on one set; the verdict uses only ``MGMT/bybit_taker`` ``diff``."""
    res: dict = {}
    for mg in (MGMT.name, MGMT_SECONDARY.name):
        for f in (x.name for x in FEES):
            k = f"{mg}/{f}"
            res[k] = {
                "diff": stat([arm(evs, mg, f, zone), arm(evs, mg, f, out_)], days),
                "zone": stat([arm(evs, mg, f, zone)], days),
                "out": stat([arm(evs, mg, f, out_)], days),
                "all": stat([arm(evs, mg, f, lambda e: e["zone"] is not None)], days),
            }
            for s in (1, -1):  # strata: the sign of the day before t0, and the side
                res[k][f"diff_daysign{s:+d}"] = stat(
                    [
                        arm(evs, mg, f, lambda e, s=s: zone(e) and e["day_sign"] == s),
                        arm(evs, mg, f, lambda e, s=s: out_(e) and e["day_sign"] == s),
                    ],
                    days,
                )
                res[k][f"diff_side{s:+d}"] = stat(
                    [
                        arm(evs, mg, f, lambda e, s=s: zone(e) and e["side"] == s),
                        arm(evs, mg, f, lambda e, s=s: out_(e) and e["side"] == s),
                    ],
                    days,
                )
    prim = f"{MGMT.name}/{sg.BYBIT_TAKER.name}"
    # primary row only: breakdown by month (a) / year (c), and without the BTC days of nyse-dump H1 events (both sides)
    for key in sorted({w.period(str(d)) for d in days}):
        dk = [d for d in days if w.period(str(d)) == key]
        ek = [e for e in evs if w.period(e["day"]) == key]
        res[prim][f"diff_period_{key}"] = stat(
            [arm(ek, MGMT.name, sg.BYBIT_TAKER.name, zone), arm(ek, MGMT.name, sg.BYBIT_TAKER.name, out_)], dk
        )
    drop = set(dump["h1"])
    dk = [d for d in days if str(d) not in drop]
    ek = [e for e in evs if e["day"] not in drop]
    res[prim]["diff_without_nyse_dump_days"] = stat(
        [arm(ek, MGMT.name, sg.BYBIT_TAKER.name, zone), arm(ek, MGMT.name, sg.BYBIT_TAKER.name, out_)], dk
    )
    return res


def verdict(w: Window, res: dict) -> list[str]:
    r = res[f"{MGMT.name}/{sg.BYBIT_TAKER.name}"]
    d, z = r["diff"], r["zone"]
    lines = [
        f"primary ({w.name}): zone - out, {MGMT.name}, Bybit taker: {d['point']:+.3f}R [{d['lo']:+.3f}; {d['hi']:+.3f}] n {d['n']} p {d['p']}"
    ]
    confirm = w.name == "c" and nw.holm({"pos24_c": d["p"]}, alpha=ALPHA, m=HOLM_M)["pos24_c"] and d["point"] >= CONFIRM_POINT
    if min(d["n"]) < MIN_ARM:
        lines.append(f"-> ◯ no verdict: an arm has < {MIN_ARM} events")
    elif d["hi"] < KILL_UPPER:  # registration (re-review 28.12, blocker 2): the kill is checked first and wins over ✓
        tail = f" (kill wins over ✓: Holm rejects 0 and point >= +{CONFIRM_POINT:.2f}R, but the difference is < +{KILL_UPPER:.2f}R)"
        lines.append(f"-> ✗ kill: upper bound < +{KILL_UPPER:.2f}R" + (tail if confirm else ""))
    elif confirm:
        lines.append(f"-> ✓ difference (Holm step 1 of {HOLM_M}, alpha/{HOLM_M}; point >= +{CONFIRM_POINT:.2f}R)")
    elif w.name == "a":
        lines.append(f"-> ◯ descriptive (set (a) is outside the Holm family): difference >= {d['hi']:+.3f}R rejected")
    else:
        lines.append(f"-> ◯ inconclusive, descriptive: difference >= {d['hi']:+.3f}R rejected")
    lines.append(f"zone net, descriptive only ('setup ✓' needs the forward (b)): {z['point']:+.3f}R [{z['lo']:+.3f}; {z['hi']:+.3f}]")
    if nw.mostly_day_direction(d["point"], [r["diff_daysign+1"]["point"], r["diff_daysign-1"]["point"]]):
        lines.append("label: mostly the direction of the day (point difference < half the overall in both day_sign strata)")
    return lines


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)


def show(root: Path, rev: str, path: str) -> str:
    p = _git(root, "show", f"{rev}:{path}")
    return p.stdout if p.returncode == 0 else ""


def strip_reg(text: str) -> str:
    """The runner without its REG line (the only line the REG commit may change)."""
    return "\n".join(x for x in text.splitlines() if not x.startswith(REG_LINE))


def reg_block(text: str) -> str:
    """The registration block of item 12 in the card: from its first line to the next checklist item."""
    lines = text.splitlines()
    start = next((i for i, x in enumerate(lines) if REG_BLOCK_START in x), None)
    if start is None:
        return ""
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("- [")), len(lines))
    return "\n".join(lines[start:end])


def result_files(cache_dir: Path, name: str) -> list[Path]:
    return sorted(cache_dir.glob(f"run_pos24_{name}_*.json"))


def sha256_file(p: Path) -> str | None:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def per_day_digest(per_day: list[dict]) -> str:
    """sha256 of (day, events, k1m_missing) per day, integers and ISO days only (no float, same on every Python)."""
    rows = [[p["day"], int(p["events"]), int(p["k1m_missing"])] for p in per_day]
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def input_refusals(cache_dir: Path, default: Path = DEFAULT_CACHE, dump_sha: str = NYSE_DUMP_DAYS_SHA256) -> list[str]:
    """Refusals of ``--run`` about its inputs outside git: only the default cache (so a fresh ``--cache-dir`` cannot
    hide an earlier run or the result of (a)), and the nyse-dump day list pinned at registration."""
    out = []
    if cache_dir.resolve() != default.resolve():
        out.append(f"--run uses only the default cache {default} (one run per set), not {cache_dir}")
    got = sha256_file(cache_dir / "nyse_dump_days.json")
    if got != dump_sha:
        out.append(f"nyse_dump_days.json sha256 {got} differs from the registered {dump_sha}")
    return out


def per_day_refusal(name: str, per_day: list[dict], pins: dict[str, str] = PER_DAY_SHA256) -> str | None:
    """Refusal after ``collect()`` and before ``analyse()``: events or missing 1m per day differ from the coverage
    counted at registration."""
    got = per_day_digest(per_day)
    if not pins.get(name):
        return f"no registered per-day digest for set ({name})"
    return None if got == pins[name] else f"events / missing 1m per day of set ({name}) differ from the registered coverage ({got})"


def refusals(name: str, cache_dir: Path, reg: str | None = None, root: Path = ROOT) -> list[str]:
    """Every reason the single run of set ``name`` must not start; empty = it may start."""
    reg = REG["registration_commit"] if reg is None else reg
    if not reg:
        return ["REG['registration_commit'] is empty (registration first, run in a later step)"]
    out = []
    if _git(root, "merge-base", "--is-ancestor", reg, "HEAD").returncode != 0:
        out.append(f"registration commit {reg} is not an ancestor of HEAD")
    else:
        if _git(root, "diff", "--quiet", reg, "HEAD", "--", *REGISTERED).returncode != 0:
            out.append(f"registered code changed since {reg}: {', '.join(REGISTERED)}")
        if strip_reg(show(root, reg, RUNNER)) != strip_reg(show(root, "HEAD", RUNNER)):
            out.append(f"{RUNNER} changed since {reg} beyond its REG line")
        blk = reg_block(show(root, reg, CARD))
        if not blk:
            out.append(f"the registration block is not in {CARD} at {reg}")
        elif blk != reg_block(show(root, "HEAD", CARD)):
            out.append(f"the registration block of {CARD} changed since {reg}")
    if _git(root, "status", "--short").stdout.strip():
        out.append("the working tree is dirty")
    if result_files(cache_dir, name):
        out.append(f"set ({name}) already ran: {result_files(cache_dir, name)[0].name} (one run per set)")
    if name == "c":
        prev = result_files(cache_dir, "a")
        if not prev:
            out.append("set (c) runs only after the run of set (a)")
        elif any("✗ kill" in x for x in json.loads(prev[0].read_text()).get("verdict", [])):
            out.append("H2 was killed on set (a): the later sets of H2 are not run (registration)")
    return out


def write_once(path: Path, doc: dict) -> None:
    with open(path, "x") as fh:
        json.dump(doc, fh, indent=1)


async def source_check(days: list[date]) -> list[str]:
    """Daily archives of set (a) against the monthly archives of set (c) on the same days: bars and max |close diff|."""
    from tradedesk.server import build_server

    _, rt = build_server()
    mb, out = MonthBars(), []
    for d in days:
        a, c = await sf.day_bars(rt, d), mb.day(d)
        both = a.keys() & c.keys()
        diff = max((abs(a[k][3] - c[k][3]) for k in both), default=float("nan"))
        out.append(f"source check {d}: daily {len(a)} monthly {len(c)} common {len(both)} max |close diff| {diff:.6f}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--coverage", action="store_true", help="counts only, no R")
    g.add_argument("--smoke-days", type=int, help="walk the events of the first N days of the set, print no R")
    g.add_argument("--run", choices=["pos24"], help="the single registered run of the set")
    ap.add_argument("--set", choices=["a", "c"], default="a", dest="set_name")
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    a = ap.parse_args()
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    w = window(a.set_name)
    days = nyse_days(w)
    if a.run:
        why = refusals(w.name, a.cache_dir) + input_refusals(a.cache_dir)
        if why:
            print("refused:\n  " + "\n  ".join(why))
            return 2
        dump = nyse_dump_days(a.cache_dir)
        log(
            f"run pos24 on set ({w.name}): {len(days)} NYSE days {days[0]} .. {days[-1]}, code {_git(ROOT, 'rev-parse', '--short', 'HEAD').stdout.strip()}"
        )
        evs, counts, per_day = asyncio.run(collect(w, days, with_r=True))
        bad = per_day_refusal(w.name, per_day)
        if bad:  # nothing is analysed, written or printed beyond this line
            print(f"refused: {bad}")
            return 2
        res = analyse(w, evs, days, dump)
        doc = {"mode": f"run_pos24_{w.name}", "reg": REG, "code": _git(ROOT, "rev-parse", "HEAD").stdout.strip(), "counts": dict(counts)}
        doc |= {
            "cache_dir": str(a.cache_dir.resolve()),
            "events_seed_sha256": sha256_file(SEED_EVENTS),
            "nyse_dump_days_sha256": sha256_file(a.cache_dir / "nyse_dump_days.json"),
            "per_day_sha256": per_day_digest(per_day),
        }
        doc |= {"coverage": coverage_table(w, evs, per_day, dump), "result": res, "verdict": verdict(w, res), "events": evs}
        out = a.cache_dir / f"run_pos24_{w.name}_{datetime.now(UTC).date()}.json"
        write_once(out, doc)
        for k, r in res.items():
            for row, x in r.items():
                print(f"{k:32s} {row:30s} {x['point']:+.3f} [{x['lo']:+.3f}; {x['hi']:+.3f}] n {x['n']} p {x['p']}")
        print("\n".join(doc["verdict"]), "->", out)
        log("done")
        return 0
    dump = nyse_dump_days(a.cache_dir)
    if a.smoke_days:
        days = days[: a.smoke_days]
    log(f"set ({w.name}): {len(days)} NYSE days {days[0]} .. {days[-1]}")
    evs, counts, per_day = asyncio.run(collect(w, days, with_r=False))
    cov = coverage_table(w, evs, per_day, dump)
    seed_sha = hashlib.sha256(SEED_EVENTS.read_bytes()).hexdigest()
    mode = "smoke" if a.smoke_days else "coverage"
    doc = {"mode": mode, "set": w.name, "window": [str(w.first), str(w.last)], "counts": dict(counts)}
    doc |= {
        "coverage": cov,
        "per_day": per_day,
        "events_seed_sha256": seed_sha,
        "per_day_sha256": per_day_digest(per_day),
        "code": _git(ROOT, "rev-parse", "--short", "HEAD").stdout.strip(),
    }
    if a.smoke_days and w.name == "c":
        doc["source_check"] = asyncio.run(source_check(nyse_days(window("a"))[:2]))
        print("\n".join(doc["source_check"]))
    out = a.cache_dir / f"{mode}_{w.name}_{datetime.now(UTC).date()}.json"
    out.write_text(json.dumps(doc, indent=1))
    for k, c in cov["by_period"].items():
        print(k, json.dumps(c))
    print("total", json.dumps(cov["total"]))
    print("dist median", cov["dist_median"], "nyse-dump overlap", cov["nyse_dump_overlap"])
    print({k: round(x, 3) for k, x in cov.items() if k.startswith("mde_")})
    print("walk", dict(counts), "->", out)
    log("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
