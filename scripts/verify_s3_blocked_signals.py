"""Signals of the other demo setups stopped by capacity while S3 positions were open (IDEA-20261030-demo-setups-depth,
audit 29.12, for Q-20261221-1).

Registration: the card's section «Попередня реєстрація — S3, сигнали інших сетапів, зупинені місткістю при відкритих
позиціях S3». Accounting, not an edge test. Reads the demo DB read-only (``mode=ro``); no network.

    uv run python scripts/verify_s3_blocked_signals.py --stage count
    uv run python scripts/verify_s3_blocked_signals.py --stage run --out ~/.cache/tradedesk-agents/s3-blocked-signals/run.txt

``count`` (stage 0) prints only data presence, integrity counts, the number of keys, of eligible keys and of keys
stopped only by capacity while an S3 position was open, cycle counts and the holding times H; no counterfactual, no
class table, no R. ``run`` computes the registered numbers; it refuses while ``GUARDED`` (src/, scripts/, the tests,
the card, pyproject.toml, uv.lock) has uncommitted changes or git fails (``--allow-dirty``: tests only), always writes
``--out`` (default ``<cache-dir>/run.txt``, never overwritten) and records the commit and the guard flag in its first
line. A run that breaks off leaves a partial file that blocks a rerun: report it as is with the reason, never delete it
silently (card rule); rerun into ``run-2.txt``. If the break was a code error whose fix needs a new commit, the report
names both commits and shows the fix diff; a fix that touches the class counting, the counterfactual, H or the
thresholds goes back to critic B before the rerun. The sequential counterfactual uses H = the per-setup MEAN holding time (Little's law); the
median and p25 / p75 are sensitivity rows.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import common_helpers as cmn  # noqa: E402
import demo_vs_backtest as dvb  # noqa: E402

from tradedesk.analytics import demo_shadow  # noqa: E402
from tradedesk.analytics import s3_blocked_signals as sb  # noqa: E402
from tradedesk.analytics import s17_slot_stops as ss  # noqa: E402
from tradedesk.analytics.course_s14_ema import DAY_MS  # noqa: E402
from tradedesk.analytics.sample_pace import poisson_ci  # noqa: E402
from tradedesk.analytics.setup_passport import mean_ci  # noqa: E402

DEFAULT_DB = "/var/lib/tradedesk-mcp/tradedesk.sqlite"
DEFAULT_CACHE = Path.home() / ".cache/tradedesk-agents/s3-blocked-signals"


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp() * 1000)


W0 = ms("2026-10-31T00:00")  # registered window start
CUTOFF = ms("2026-12-29T00:00")  # registered cut-off (exclusive) of decisions, rows and shadow plans
N_BOOT, SEED = 10_000, 20261030
MIN_N = 10
BANDS = (0.05, 0.15)  # registered: q < 0.05 ✓, < 0.15 ≈, else ✗
MIN_SCORE_BY_SETUP = {"S28": 1}  # demo_trader.MIN_SCORE_BY_SETUP (read-only copy); else MIN_SCORE 2
GOLD = ("PAXG", "XAUT")
SAMPLE_DONE_S3 = 30  # demo_trader.SAMPLE_DONE["S3"]
NEG_MAX = 0.05  # registered: ◯ if N - open < 0 (or N < M) in >= 5 % of cap_only keys with positions_max
# paths whose uncommitted changes refuse a registered run: all code producing the numbers (the runner, this analytics
# module and its imports s17_slot_stops, sample_pace, setup_passport, demo_shadow, course_s14_ema; scripts
# demo_vs_backtest, common_helpers), the tests and the card with the registration
GUARDED = (
    "src/",
    "scripts/",
    "tests/test_s3_blocked_signals.py",
    "docs/ideas/IDEA-20261030-demo-setups-depth.md",
    "pyproject.toml",  # the numpy version moves the bootstrap CI (review B, 29.12)
    "uv.lock",
)
LINES: list[str] = []
OUT: Any = None  # the --out file, written line by line
OUT_SPEC: tuple[Path, str] | None = None  # (path, mode) of --out, opened by the first emit


def emit(s: str = "") -> None:
    global OUT
    print(s, flush=True)
    LINES.append(s)
    if OUT is None and OUT_SPEC is not None:
        OUT = open(OUT_SPEC[0], OUT_SPEC[1], encoding="utf-8")  # noqa: SIM115
    if OUT is not None:
        OUT.write(s + "\n")
        OUT.flush()


def iso(t: int | None) -> str:
    return "—" if t is None else datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def ms_of(x: Any) -> int | None:
    if x is None:
        return None
    v = int(x)
    return v * 1000 if v < 100_000_000_000 else v


def min_score(setup: str) -> int:
    return MIN_SCORE_BY_SETUP.get(setup, 2)


def base_of(symbol: str) -> str:
    return symbol.split("/")[0]


def load(db: str, cutoff: int) -> dict[str, Any]:
    """Audit rows of the setups other than S3 by link_id, the first ``sent`` time of every link_id, the demo_trade rows
    (slot state columns only) and the option legs; everything with ts < ``cutoff``."""
    con = cmn.connect_ro(db)
    try:
        by: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        setup_of: dict[str, str] = {}
        sym: dict[str, str] = {}
        first_sent: dict[str, int] = {}
        dec: list[tuple[int, int | None, int | None]] = []  # every decision / sent row (all setups, gold): ts, N, T
        for rid, ts, kind, lid, symbol, setup, payload in con.execute(
            "SELECT id, ts, kind, link_id, symbol, setup, payload FROM exec_audit WHERE link_id IS NOT NULL AND ts < ? "
            "AND kind IN ('signal','refused','skipped','sent') ORDER BY id",
            (cutoff,),
        ):
            if kind == "sent":
                first_sent.setdefault(lid, int(ts))
            p = json.loads(payload or "{}") if kind != "sent" else {}
            if kind != "signal":
                viol = [str(v) for v in p.get("violations") or ()]
                dec.append((int(ts), sb.positions_text(viol), sb.trades_text(viol)))
            if setup == "S3":
                continue
            by[lid][kind].append({"id": rid, "ts": int(ts), "link_id": lid, "payload": p})
            setup_of.setdefault(lid, str(setup))
            if symbol:
                sym.setdefault(lid, str(symbol))
        n_dec = con.execute("SELECT COUNT(*) FROM exec_audit WHERE kind IN ('skipped','refused')").fetchone()[0]
        cols = ("link_id", "symbol", "setup", "status", "signal_ts", "opened_ts", "closed_ts", "be_ts", "pnl_usd", "risk_usd")
        trades = [dict(zip(cols, r, strict=True)) for r in con.execute(f"SELECT {', '.join(cols)} FROM demo_trade")]
        lcols = ("link_id", "pair_id", "setup", "status", "placed_ts", "closed_ts")
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        legs = (
            [dict(zip(lcols, r, strict=True)) for r in con.execute(f"SELECT {', '.join(lcols)} FROM demo_option_leg")]
            if "demo_option_leg" in names
            else []
        )
        return {
            "audit": by,
            "setup": setup_of,
            "symbol": sym,
            "sent": first_sent,
            "dec": dec,
            "trades": trades,
            "legs": legs,
            "n_dec": int(n_dec),
        }
    finally:
        con.close()


def first_ts(a: dict[str, list[dict[str, Any]]]) -> int | None:
    ts = [r["ts"] for k in ("refused", "skipped", "sent") for r in a.get(k, [])]
    return min(ts) if ts else None


def state(d: dict[str, Any], cutoff: int) -> dict[str, Any]:
    """S3 spans (rows and legs), every span (for the integrity check), S3 spans per base coin, slot rows, the time of
    the 30th closed S3 trade."""
    s3_links = {t["link_id"] for t in d["trades"] if t["setup"] == "S3"}
    s3, every, by_coin, slots = [], [], defaultdict(list), []
    hold: dict[str, list[int]] = defaultdict(list)
    hold_filled: dict[str, list[int]] = defaultdict(list)
    for t in d["trades"]:
        opened, closed = ms_of(t["opened_ts"]), ms_of(t["closed_ts"])
        start = d["sent"].get(t["link_id"]) or opened
        if start is not None and start >= cutoff:
            continue
        closed = closed if closed is not None and closed < cutoff else None
        status = str(t["status"]) if closed is not None or ms_of(t["closed_ts"]) is None else "open"
        sp = sb.occupancy(start, closed, status, cutoff)
        lost = closed is not None and (t["pnl_usd"] or 0.0) < -0.1 * (t["risk_usd"] or 0.0)  # slot state only
        opened = opened if opened is not None and opened < cutoff else None
        be = ms_of(t["be_ts"])
        slots.append(sb.SlotRow(str(t["setup"]), start, opened, closed, be if be is not None and be < cutoff else None, lost, status))
        if sp is None:
            continue
        every.append(sp)
        if t["setup"] == "S3":
            s3.append(sp)
            by_coin[base_of(str(t["symbol"]))].append(sp)
        elif closed is not None and W0 <= sp.start < cutoff:  # registered H: ended place-holding spans started in the window
            hold[str(t["setup"])].append(sp.end - sp.start)
            if status == "closed" and opened is not None:
                hold_filled[str(t["setup"])].append(closed - opened)
    for x in d["legs"]:
        placed, closed = ms_of(x["placed_ts"]), ms_of(x["closed_ts"])
        closed = closed if closed is not None and closed < cutoff else None
        status = str(x["status"]) if closed is not None or ms_of(x["closed_ts"]) is None else "open"
        sp = sb.occupancy(placed, closed, status, cutoff)
        if sp is None:
            continue
        every.append(sp)
        if x["pair_id"] in s3_links or x["setup"] == "S3":
            s3.append(sp)
    s3_closed = sorted(
        ms_of(t["closed_ts"]) for t in d["trades"] if t["setup"] == "S3" and t["status"] == "closed" and ms_of(t["closed_ts"]) is not None
    )
    s3_closed = [c for c in s3_closed if c < cutoff]
    done = s3_closed[SAMPLE_DONE_S3 - 1] if len(s3_closed) >= SAMPLE_DONE_S3 else None
    return {
        "s3": s3,
        "every": every,
        "by_coin": by_coin,
        "slots": slots,
        "sample_done": done,
        "hold": dict(hold),
        "hold_filled": dict(hold_filled),
    }


def classify_all(d: dict[str, Any], st: dict[str, Any]) -> dict[str, sb.KeyClass]:
    out = {}
    for lid, a in d["audit"].items():
        t0 = first_ts(a)
        if t0 is None or not (W0 <= t0 < CUTOFF):
            continue
        dec = [*a.get("refused", []), *a.get("skipped", [])]
        cands = ss.pair_first_cycle(a.get("signal", []), dec)
        coin = base_of(d["symbol"].get(lid, ""))

        def holds(t: int, coin: str = coin) -> bool:
            return sb.open_at(st["by_coin"].get(coin, []), t) > 0

        out[lid] = sb.classify(lid, cands, bool(a.get("sent")), min_score(d["setup"][lid]), holds)
    return out


def split_gold(d: dict[str, Any], cls: dict[str, sb.KeyClass]) -> tuple[dict[str, sb.KeyClass], int]:
    main = {k: v for k, v in cls.items() if base_of(d["symbol"].get(k, "")) not in GOLD}
    return main, len(cls) - len(main)


def decision_ts(d: dict[str, Any], k: sb.KeyClass) -> int:
    if k.best is not None:
        return k.best.ts
    return first_ts(d["audit"][k.link_id]) or 0


def stopped_keys(cls: dict[str, sb.KeyClass], st: dict[str, Any], names: tuple[str, ...] = ("cap_only",)) -> list[sb.KeyClass]:
    return [k for k in cls.values() if k.cls in names and k.best is not None and sb.open_at(st["s3"], k.best.ts) >= 1]


def cycle_table(d: dict[str, Any]) -> tuple[dict[int, int], dict[int, tuple[int, int | None, int | None]]]:
    """Cycles of every decision / sent row (all setups, gold included): ts -> cycle, cycle -> (end ts, max N, max T)."""
    dec = d["dec"]
    cyc = sb.cycles([x[0] for x in dec])
    of: dict[int, int] = {}
    end: dict[int, tuple[int, int | None, int | None]] = {}

    def mx(a: int | None, b: int | None) -> int | None:
        return b if a is None else (a if b is None else max(a, b))

    for (ts, n, t), c in zip(dec, cyc, strict=True):
        of[ts] = c
        e, n0, t0 = end.get(c, (ts, None, None))
        end[c] = (max(e, ts), mx(n0, n), mx(t0, t))
    return of, end


def counterfactual(
    cls: dict[str, sb.KeyClass], st: dict[str, Any], d: dict[str, Any], wide: bool, hold: dict[str, int], hold_pooled: int
) -> dict[str, Any]:
    """Admitted keys of the sequential counterfactual (registered) and of the one-step one (no carry-over, upper bound);
    the number of cycles with a stopped key, from every decision row (registered) and from the keys' ``best`` only."""
    names = ("cap_only", "cap_wide") if wide else ("cap_only",)
    keys = stopped_keys(cls, st, names)
    of, end = cycle_table(d)
    groups: dict[int, list[sb.KeyClass]] = defaultdict(list)
    for k in keys:
        groups[of[k.best.ts]].append(k)
    cyc: list[sb.Cycle] = []
    one: set[str] = set()
    for c, ks in groups.items():
        t_end, n_text, t_text = end[c]
        used = sb.at_risk_today(st["slots"], t_end)
        cs = sb.CycleState(
            n_text=n_text,
            pos_max=sb.pos_cap(t_end),
            n3=sb.open_at(st["s3"], t_end),
            reserve=sb.reserve_used(used),
            r3=used["S3"],
            s3_reserve=st["sample_done"] is None or t_end < st["sample_done"],
            t_text=t_text,
        )
        stopped = tuple(sb.Stopped(k.link_id, k.best.score, k.best.rr, k.cats, hold.get(d["setup"][k.link_id], hold_pooled)) for k in ks)
        cyc.append(sb.Cycle(t_end, stopped, cs))
        one |= set(sb.admitted_without_s3(stopped, cs, wide))
    every = [k for k in cls.values() if k.best is not None]
    old = sb.cycles([k.best.ts for k in every])
    old_of = {k.link_id: c for k, c in zip(every, old, strict=True)}
    return {
        "seq": set(sb.admitted_sequential(cyc, CUTOFF, wide)),
        "one": one,
        "n_cyc": len(groups),
        "n_cyc_best": len({old_of[k.link_id] for k in keys}),
    }


def stage_count(a: argparse.Namespace) -> None:
    t0 = time.time()
    d = load(a.db, CUTOFF)
    st = state(d, CUTOFF)
    cls = classify_all(d, st)
    main, gold = split_gold(d, cls)
    emit(f"вікно {iso(W0)} … {iso(CUTOFF)} UTC; БД {a.db} (mode=ro)")
    emit(
        f"рядків рішення exec_audit усього {d['n_dec']} (ліміт лоадера demo_vs_backtest {dvb.MAX_ROWS}: {'ok' if d['n_dec'] <= dvb.MAX_ROWS else 'ПЕРЕВИЩЕНО'})"
    )
    emit(
        f"рядків demo_trade {len(d['trades'])} (S3 {sum(t['setup'] == 'S3' for t in d['trades'])}); ніг {len(d['legs'])}; інтервалів займання S3 {len(st['s3'])}"
    )
    emit(f"30-та закрита S3 (канал резерву вимикається): {iso(st['sample_done'])}")
    by_setup = Counter(d["setup"][k] for k in main)
    emit(f"ключів у вікні (без золота) {len(main)}; золото {gold}; за сетапом {dict(sorted(by_setup.items()))}")
    unm = sum(k.cls == "unmatched" for k in main.values())
    emit(
        f"незіставлених {unm} з {len(main)} ({unm / max(1, len(main)):.1%}); неприйнятних (ineligible) {sum(k.cls == 'ineligible' for k in main.values())}"
    )
    elig = [k for k in main.values() if k.cls in sb.ELIGIBLE]
    s28_1 = sum(1 for k in elig if d["setup"][k.link_id] == "S28" and k.best is not None and k.best.score == 1)
    emit(f"n_elig (придатні) {len(elig)}; з них S28 з балом рівно 1: {s28_1}")
    stopped = stopped_keys(main, st)
    emit(f"n_stop (cap_only, відкрита ≥ 1 позиція S3 у момент рішення) {len(stopped)}")
    of, end = cycle_table(d)
    every = [k for k in main.values() if k.best is not None]
    old_of = dict(zip((k.link_id for k in every), sb.cycles([k.best.ts for k in every]), strict=True))
    emit(
        f"циклів рядків рішень усього {len(end)}; циклів з ключами n_stop {len({of[k.best.ts] for k in stopped})} (з усіх рядків рішень), "
        f"{len({old_of[k.link_id] for k in stopped})} (лише з best ключів)"
    )
    for p, name in ((0.5, "H p50 (чутливість)"), ("mean", "H середнє (основна, закон Літтла)")):
        h, hp, n_pool = sb.hold_times(st["hold"], p, MIN_N)
        emit(
            f"{name} (дні; інтервалів {n_pool}): загальна {hp / DAY_MS:.2f}; "
            + ", ".join(
                f"{s} {h[s] / DAY_MS:.2f} (n {len(st['hold'][s])}{'' if len(st['hold'][s]) >= MIN_N else ' < 10: загальна'})"
                for s in sorted(h)
            )
        )
    emit(f"час {time.time() - t0:.1f} с, peak RSS {cmn.rss_mb():.0f} MB")


def _git(root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    except OSError as e:
        raise SystemExit(f"git {' '.join(args)} failed: {e}") from e
    if r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed ({r.returncode}): {r.stderr.strip()}")
    return r.stdout


def git_state(root: Path = ROOT) -> tuple[str, list[str]]:
    """HEAD and the uncommitted (modified, staged or untracked) paths under ``GUARDED``; a failing git refuses."""
    head = _git(root, "rev-parse", "HEAD").strip()
    return head, [x for x in _git(root, "status", "--porcelain", "--", *GUARDED).splitlines() if x.strip()]


def guard(allow_dirty: bool, root: Path = ROOT) -> str:
    """Refuse a registered run with uncommitted changes under ``GUARDED`` (``--allow-dirty``: tests only, recorded)."""
    head, bad = git_state(root)
    if bad and not allow_dirty:
        raise SystemExit(f"uncommitted changes in the registered code / card: {bad}")
    return f"commit {head}; allow_dirty {allow_dirty}; незакомічених шляхів під охороною {len(bad)}"


def isoweek(t: int) -> str:
    y, w, _ = datetime.fromtimestamp(t / 1000, UTC).isocalendar()
    return f"{y}-W{w:02d}"


def share(name: str, flags: list[float], days: list[str], weeks: list[str]) -> dict[str, float]:
    r = mean_ci(flags, days, n_boot=N_BOOT, seed=SEED)
    w = mean_ci(flags, weeks, n_boot=N_BOOT, seed=SEED)
    emit(
        f"{name}: {int(sum(flags))} / {len(flags)} = {r['m']:.3f}; CI за днем [{r['lo']:.3f}; {r['hi']:.3f}] ({int(r['k'])} днів), "
        f"за ISO-тижнем [{w['lo']:.3f}; {w['hi']:.3f}] ({int(w['k'])} тижнів)"
    )
    return {"m": r["m"], "lo": r["lo"], "hi": r["hi"], "wlo": w["lo"], "whi": w["hi"]}


def band_of(m: float) -> str:
    return "✓" if m < BANDS[0] else ("≈" if m < BANDS[1] else "✗")


def band(q: dict[str, float], q_median: dict[str, float] | None = None) -> str:
    """Band of the point q (H = mean); «на межі» if a threshold lies in either CI; «на межі (H)» if the point q at
    H = median falls in another band (registered after review B, 29.12)."""
    v = band_of(q["m"])
    tags = []
    if any(lo < b <= hi for b in BANDS for lo, hi in ((q["lo"], q["hi"]), (q["wlo"], q["whi"]))):
        tags.append("на межі")
    if q_median is not None and band_of(q_median["m"]) != v:
        tags.append(f"на межі (H): при H = p50 {band_of(q_median['m'])}")
    return v + (f" ({'; '.join(tags)})" if tags else "")


def r_line(name: str, rows: list[demo_shadow.ShadowRow]) -> None:
    res = [r for r in rows if r.status == "resolved" and r.r is not None]
    n_open = sum(r.status == "open" for r in rows)
    n_np = sum(r.status == "no_plan" for r in rows)
    if not res:
        emit(f"{name}: рядків {len(rows)}, resolved 0, open {n_open}, no_plan {n_np}")
        return
    v = [float(r.r) for r in res]
    ci = mean_ci(v, [cmn.ymd_ms(r.decided_ts) for r in res], n_boot=N_BOOT, seed=SEED)
    tag = "" if len(v) >= MIN_N else "  ◯ (resolved < 10)"
    emit(
        f"{name}: рядків {len(rows)}, resolved {len(v)} ({int(ci['k'])} днів), E[R] {ci['m']:+.3f} [{ci['lo']:+.3f}; {ci['hi']:+.3f}], "
        f"сума {sum(v):+.2f}R, open {n_open}, no_plan {n_np}{tag}"
    )


def stage_run(a: argparse.Namespace) -> None:
    if time.time() * 1000 < CUTOFF:
        raise SystemExit("run before the registered cut-off")
    head = guard(a.allow_dirty)
    emit(head)  # first line: the commit and the guard flag of this run
    t0 = time.time()
    d = load(a.db, CUTOFF)
    st = state(d, CUTOFF)
    cls = classify_all(d, st)
    main, gold = split_gold(d, cls)
    emit(f"вікно {iso(W0)} … {iso(CUTOFF)} UTC; ключів {len(main)} (золото {gold} окремо); 30-та закрита S3 {iso(st['sample_done'])}")
    if d["n_dec"] > dvb.MAX_ROWS:
        raise SystemExit("decision rows above the loader's MAX_ROWS")
    counts = Counter(k.cls for k in main.values())
    emit(f"класи: {dict(sorted(counts.items()))}")
    elig = [k for k in main.values() if k.cls in sb.ELIGIBLE]
    unm = counts["unmatched"]
    stop = {k.link_id for k in stopped_keys(main, st)}
    emit("## Час утримання H (мс → дні; інтервал займання від sent до закриття, сетапи ≠ S3, старт у вікні, закриті до CUTOFF)")
    # registered H = the per-setup mean (Little's law, review B 29.12); quantiles are sensitivity only
    hq: dict[float | str, tuple[dict[str, int], int, int]] = {p: sb.hold_times(st["hold"], p, MIN_N) for p in ("mean", 0.25, 0.5, 0.75)}
    hm, hpm, n_pool = hq["mean"]

    def at(p: float | str, s: str) -> float:
        return hq[p][0].get(s, hq[p][1]) / DAY_MS

    for s in sorted(set(st["hold"]) | {d["setup"][k.link_id] for k in elig}):
        n_s = len(st["hold"].get(s, []))
        emit(
            f"H {s}: n {n_s}, середнє {at('mean', s):.2f}; p25 / p50 / p75 {at(0.25, s):.2f} / {at(0.5, s):.2f} / {at(0.75, s):.2f} дня"
            f"{'' if n_s >= MIN_N else ' (< 10: загальна)'}"
        )
    fl = [x for v in st["hold_filled"].values() for x in v]
    emit(
        f"H загальна: n {n_pool}, середнє {hpm / DAY_MS:.2f}; p25 / p50 / p75 {hq[0.25][1] / DAY_MS:.2f} / {hq[0.5][1] / DAY_MS:.2f} / "
        f"{hq[0.75][1] / DAY_MS:.2f} дня; довідково заповнені closed (opened → closed): n {len(fl)}, "
        f"медіана {sb.quantile(fl, 0.5) / DAY_MS if fl else float('nan'):.2f} дня"
    )
    cfr = {p: counterfactual(main, st, d, False, h, hp) for p, (h, hp, _) in hq.items()}
    cfw = counterfactual(main, st, d, True, hm, hpm)
    cf = cfr["mean"]["seq"]
    emit(
        f"n_elig {len(elig)}; n_stop {len(stop)}; n_cf {len(cf)} (послідовний, H = середнє); "
        f"n_cf без переносу (верхня оцінка) {len(cfr['mean']['one'])}; n_cf широкий {len(cfw['seq'])} (без переносу {len(cfw['one'])}); "
        f"циклів зі зупиненими: {cfr['mean']['n_cyc']} (усі рядки рішень), {cfr['mean']['n_cyc_best']} (лише best ключів)"
    )
    pos_keys = [k for k in main.values() if k.cls == "cap_only" and "positions_max" in k.cats]
    unread = sum(1 for k in pos_keys if k.best is not None and sb.positions_text(k.best.violations) is None)
    diffs: Counter[int] = Counter()
    below = 0
    for k in pos_keys:
        n = sb.positions_text(k.best.violations) if k.best else None
        if n is None:
            continue
        below += n < sb.pos_cap(k.best.ts)
        diffs[n - sb.open_at(st["every"], k.best.ts)] += 1
    n_read = sum(diffs.values())
    neg = sum(v for x, v in diffs.items() if x < 0)
    days = [cmn.ymd_ms(decision_ts(d, k)) for k in elig]
    wks = [isoweek(decision_ts(d, k)) for k in elig]
    emit("## Частки (основне — q послідовного контрфакту)")
    q = share("q = n_cf / n_elig", [1.0 if k.link_id in cf else 0.0 for k in elig], days, wks)
    share("s = n_stop / n_elig", [1.0 if k.link_id in stop else 0.0 for k in elig], days, wks)
    share("q без переносу (один крок, верхня оцінка)", [1.0 if k.link_id in cfr["mean"]["one"] else 0.0 for k in elig], days, wks)
    q_med: dict[str, float] = {}
    for p in (0.25, 0.5, 0.75):
        r = share(f"q при H = p{int(p * 100)} (чутливість)", [1.0 if k.link_id in cfr[p]["seq"] else 0.0 for k in elig], days, wks)
        q_med = r if p == 0.5 else q_med
    share("q широкий (cap_wide, day_caps; H = середнє)", [1.0 if k.link_id in cfw["seq"] else 0.0 for k in elig], days, wks)
    s28 = {k.link_id for k in elig if d["setup"][k.link_id] == "S28" and k.best is not None and k.best.score == 1}
    el2 = [k for k in elig if k.link_id not in s28]
    emit(
        f"без S28 з балом 1 (рядок за текстом пункту «бал ≥ 2»; вердикт — за основним рядком): виключено {len(s28)}; n_elig {len(el2)}, "
        f"n_stop {sum(k.link_id in stop for k in el2)}, n_cf {sum(k.link_id in cf for k in el2)}"
    )
    share(
        "  q без S28 з балом 1",
        [1.0 if k.link_id in cf else 0.0 for k in el2],
        [cmn.ymd_ms(decision_ts(d, k)) for k in el2],
        [isoweek(decision_ts(d, k)) for k in el2],
    )
    o_reasons = []
    if len(elig) < MIN_N:
        o_reasons.append("n_elig < 10")
    if unm > 0.01 * max(1, len(main)):
        o_reasons.append("unmatched > 1 %")
    if pos_keys and unread >= 0.10 * len(pos_keys):
        o_reasons.append("N не читається в ≥ 10 % cap_only з positions_max")
    if n_read and neg >= NEG_MAX * n_read:
        o_reasons.append("N − відкриті < 0 у ≥ 5 % cap_only з positions_max")
    if n_read and below >= NEG_MAX * n_read:
        o_reasons.append("N < M у ≥ 5 % cap_only з positions_max")
    if n_pool < MIN_N:
        o_reasons.append("H не оцінюється (< 10 інтервалів загалом)")
    emit(
        f"◯-умови: n_elig {len(elig)} (< 10: {len(elig) < MIN_N}); unmatched {unm} / {len(main)}; N не читається {unread} / {len(pos_keys)}; "
        f"N − відкриті < 0: {neg} / {n_read}; N < M: {below} / {n_read}; інтервалів для H {n_pool}"
    )
    emit(f"ВЕРДИКТ за q: {'◯ (' + ', '.join(o_reasons) + ')' if o_reasons else band(q, q_med)}")
    weeks = (CUTOFF - W0) / (7 * DAY_MS)
    lo, hi = poisson_ci(len(cf))
    emit(f"темп n_cf {len(cf) / weeks:.2f} / тиждень [{lo / weeks:.2f}; {hi / weeks:.2f}] за {weeks:.1f} тижня")
    emit("## За сетапом (описово): n_elig / n_stop / n_cf / n_cf без переносу / n_cf широкий / same_coin / own_slots")
    for s in sorted({d["setup"][k.link_id] for k in elig}):
        ks = [k for k in elig if d["setup"][k.link_id] == s]
        emit(
            f"{s}: {len(ks)} / {sum(k.link_id in stop for k in ks)} / {sum(k.link_id in cf for k in ks)} / "
            f"{sum(k.link_id in cfr['mean']['one'] for k in ks)} / {sum(k.link_id in cfw['seq'] for k in ks)} / "
            f"{sum(k.cls == 'same_coin' for k in ks)} / {sum('own_slots' in k.cats for k in ks)}"
        )
    emit("## За періодом (описово; межа ліміту 15 → 25)")
    for name, f in (("до 11.11 08:02", lambda t: t < sb.POS_CAP_SWITCH_MS), ("після", lambda t: t >= sb.POS_CAP_SWITCH_MS)):
        ks = [k for k in elig if f(decision_ts(d, k))]
        emit(f"{name}: n_elig {len(ks)}, n_stop {sum(k.link_id in stop for k in ks)}, n_cf {sum(k.link_id in cf for k in ks)}")
    emit("## Цілісність")
    emit(f"N − (рядки + ноги, відкриті в t) для cap_only з positions_max: {dict(sorted(diffs.items()))}; N < M: {below}")
    res_keys = [k for k in main.values() if k.best is not None and "reserve_slots" in k.cats]
    ok_r = sum(sb.reserve_used(sb.at_risk_today(st["slots"], k.best.ts)) >= sb.RESERVE_SLOTS for k in res_keys)
    emit(f"reserve_slots: зайнятий резерв за demo_trade ≥ 3 у {ok_r} з {len(res_keys)}")
    emit("## Тіньовий R (описово, од. демо без беззбитку, на ризик угоди; не вердикт)")
    trades, aud, plans, err = dvb.load_not_executed(a.db)
    if err:
        emit(f"shadow: {err}")
    trades = [t for t in trades if int(t.get("signal_ts") or 0) < CUTOFF]
    aud = [x for x in aud if int(x.get("ts") or 0) < CUTOFF]
    rows = demo_shadow.match_rows(trades, aud, plans, now_ms=CUTOFF)
    by_key = {(r.link_id, r.decided_ts): r for r in rows if r.group in ("skipped", "refused")}

    def pick(ids: set[str]) -> list[demo_shadow.ShadowRow]:
        out = []
        for lid in sorted(ids):
            k = main[lid]
            r = by_key.get((lid, k.best.ts)) if k.best else None
            out.append(
                r or demo_shadow.ShadowRow("skipped", "", "", lid, "", d["setup"][lid], "", "", k.best.ts if k.best else 0, None, "no_plan")
            )
        return out

    r_line("n_stop", pick(stop))
    r_line("n_cf", pick(cf))
    r_line("n_cf без переносу", pick(cfr["mean"]["one"]))
    r_line("n_cf широкий", pick(cfw["seq"]))
    taken = [r for r in rows if r.group == "taken" and r.setup != "S3" and W0 <= r.decided_ts < CUTOFF and r.link_id in main]
    r_line("еталон taken (ті самі сетапи)", taken)
    for s in sorted({d["setup"][x] for x in cf}):
        v = [float(r.r) for r in pick({x for x in cf if d["setup"][x] == s}) if r.status == "resolved" and r.r is not None]
        emit(f"  n_cf {s}: resolved {len(v)}, середнє {statistics.fmean(v):+.3f}" if v else f"  n_cf {s}: resolved 0")
    s3r = [
        float(t["r_multiple"])
        for t in trades
        if t.get("setup") == "S3"
        and t.get("status") == "closed"
        and t.get("r_multiple") is not None
        and W0 <= (ms_of(t.get("closed_ts")) or 0) < CUTOFF
    ]
    emit(f"S3 закриті у вікні (за closed_ts): n {len(s3r)}, сума r_multiple {sum(s3r):+.2f}R")
    emit(f"час {time.time() - t0:.1f} с, peak RSS {cmn.rss_mb():.0f} MB")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", choices=("count", "run"), required=True)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    ap.add_argument(
        "--out", type=Path, help="write the printed lines here (run: always written, default <cache-dir>/run.txt, must not exist)"
    )
    ap.add_argument("--allow-dirty", action="store_true", help="tests only: skip the committed-registration guard (recorded in the output)")
    a = ap.parse_args(argv)
    if a.stage == "run":
        a.out = a.out or a.cache_dir / "run.txt"
        if a.out.exists():
            raise SystemExit(f"{a.out} exists: a registered run is written once")
    global OUT_SPEC, OUT
    if a.out is not None:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        # opened by the first emit (after the run's guard): run creates it exclusively, so a started run cannot be repeated
        OUT_SPEC = (a.out, "x" if a.stage == "run" else "w")
    try:
        if a.stage == "count":
            stage_count(a)
        else:
            stage_run(a)
    finally:
        if OUT is not None:
            OUT.close()
        OUT, OUT_SPEC = None, None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
