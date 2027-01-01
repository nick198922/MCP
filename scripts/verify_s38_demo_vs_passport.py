"""S38 demo vs its passport (IDEA-20261030-demo-setups-depth, items 6 and 9; the registration goes into the card and is
committed in its own run before ``--stage run``, owner rule 03.11).

    uv run python scripts/verify_s38_demo_vs_passport.py --stage smoke [--cutoff YYYY-MM-DDTHH:MM]  # counts, no outcome
    uv run python scripts/verify_s38_demo_vs_passport.py --stage run --cutoff YYYY-MM-DDTHH:MM      # the registered run
    # the S38 review on the first 100 v5 trades without gold (Q-20261112-1; --first-n replaces --cutoff):
    uv run python scripts/verify_s38_demo_vs_passport.py --stage smoke --first-n 100 \
        --seen-cutoff 2026-12-02T14:00 --seen-cutoff 2026-12-07T17:00                              # counts, no network, no R
    uv run python scripts/verify_s38_demo_vs_passport.py --stage run --first-n 100 \
        --seen-cutoff 2026-12-02T14:00 --seen-cutoff 2026-12-07T17:00 --out-tag s38_review100_<date>
    uv run python scripts/verify_s38_demo_vs_passport.py --stage placebo --first-n 100 --placebo-rows <v2 rows.json>

The closed S38 demo trades (``demo_trade``, read over a ``mode=ro`` connection: nothing is written) closed before
``--cutoff`` are grouped by their ``version`` tag (untagged: the epoch of the open time, ``s12_demo_audit.traded_version``
works for any setup) and set against the S38 passport (``docs/verification/2026-10-30-passport-s38-s39-s40.md``). Per
trade: ``analytics/demo_vs_backtest.replay`` with the live S38 detector on Bybit candles (``scripts/demo_vs_backtest.py``
paged fetch, cached through the S12 script's ``cached`` / ``cached_day``), the entry day's Bybit turnover (the passport
does not exclude a handicap up to about 0.35R for shorts on $1-5M coins, so that group gets its own row; the row
"без $1–5M" is every other S38 trade: >= $5M + < $1M + unknown turnover), fees and exit
slippage against the backtest convention (``s12_demo_audit.exec_costs``), orphaned trades (filled, no close found) with
the scenario «each closed at the initial stop, -1R», missed entries and the shadow plans (``analytics/demo_shadow``).
``--setup S39`` / ``S40`` runs the same comparison against their passports (lines 16 / 17 of the same report; descriptive
while a group has fewer than 30 trades); ``--setup S3`` repeats the 30.10 S3 comparison
(``scripts/verify_s3_demo_vs_passport.py``, same passport numbers) with the fee / exit-slippage rows and the
timeframe x side and break-even-rule splits; ``--setup S14`` sets the S14 demo trades (v3) against the S14 passport
(``docs/verification/2026-10-30-passport-s14-s16.md``) with the same splits and the 1d-branch rows A.1-A.4 of the 09.12
registration (CI by signal bar next to the daily one, «без 1d», «1d», the 1d passport band from ``--s14-band-rows``,
written by ``verify_s14_1d_branch.py --stage band``); ``--setup S16`` sets the S16 demo trades (v3) against the S16
passport of the same report, with the CI by «overlap in time + side» cluster and n_c next to N under the main row
(registration 01.01.2027); ``--seen-cutoff`` (a repeat comparison) adds, per group, the rows of the trades
an earlier comparison saw (closed before it) and of the new ones.
CI: bootstrap clustered by the UTC day of the signal bar (``liquidation_flush.cluster_bootstrap_ci`` through the S12
script's ``stat``). R is per trade risk, not on capital. The passport bands are defined for n = 30: a group with fewer
trades gets no band verdict (✓ / ≈ / ✗), only the neutral line "n < 30: смуга паспорта не застосовна". The setup's n 50
band (CHECKPOINT table) is printed from its config, without a verdict. "open" / "other" and the filled counts are taken
as at the cutoff (``at_cutoff``), so a repeat after a trade closes gives the same counts; the shadow plans too
(``demo_shadow`` with ``now_ms`` = the cutoff: a plan resolved after it counts as open).

Not modelled here: the demo's cap of 2 S38 entries per 4h bar. The passport models it (``BAR_CAP``); the per-trade
replay takes each closed trade alone and cannot see which signals the cap (or the daily slots) turned away.
The smoke stage prints counts and data availability only, never a mean R or any other outcome of the comparison.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import math
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)
import demo_vs_backtest as dvb  # scripts/demo_vs_backtest.py: read-only loaders, paged venue fetch, turnover
import verify_demo_vs_placebo as vp  # protocol v2 deltas and rows (stage placebo of the S38 review)
import verify_s12_demo_vs_passport as v12  # loader by status, candle caches, clustered stat and its format

from tradedesk.analytics import concurrent_bets, demo_shadow, gold_tokens, signal_days
from tradedesk.analytics import s12_demo_audit as audit
from tradedesk.analytics import s14_entry_trend as et
from tradedesk.analytics import s38_demo_review as s38r
from tradedesk.analytics.demo_vs_backtest import TURNOVER_GROUPS, Replay
from tradedesk.analytics.liquidation_flush import cluster_bootstrap_ci
from tradedesk.config import Settings
from tradedesk.core.envelope import Builder
from tradedesk.runtime import Runtime

SETUP = "S38"
DEFAULT_CACHE = "~/.cache/tradedesk-agents/s38-demo-vs-passport"
BAR_CAP = 2  # the demo's limit of S38 entries per 4h signal bar (setup_versions v5)
BAND_N = 30  # the passport bands are defined for 30 trades: no band verdict for a smaller group
PASSPORT_DOC = "docs/verification/2026-10-30-passport-s38-s39-s40.md"
# S38 passport, verdict sample (top-250 and >= $1M, demo filters, cap of 2 per bar, rule B, OOS >= 2025-03): line 15 of
# PASSPORT_DOC (OOS -0.032 [-0.144; +0.084], n 1012; the n = 30 bands 5 / 50 / 95: i.i.d. -0.372 / -0.035 / +0.335,
# sliding -0.535 / -0.086 / +0.576); the same OOS mean and CI on lines 10 and 27.
PASSPORT = audit.Passport(
    "пробій рейнджу вниз і ретест, шорт, 4h; вхід за закриттям сигнальної свічки, ліміт 2 входи на свічку",
    -0.032,
    (-0.144, 0.084),
    (-0.372, -0.035, 0.335),
    (-0.535, -0.086, 0.576),
    None,
    f"{PASSPORT_DOC}:15",
)
PASSPORT_OF = {"v5": "S38"}  # the only S38 version so far (setup_versions v5); another tag has no passport here
# Turnover rows of the same report (line 38: OOS by group; line 9 / 99: the handicap for shorts on $1-5M coins)
TURNOVER_REF = {
    "1to5m": "паспорт OOS −0.162 (n 110, рядок 38); контраст $1–5M − решта OOS −0.146 [−0.395; +0.110] (рядок 9); гандикап шортів до ≈ 0.35R не виключено (рядки 9, 99)",
    "ge5m": "паспорт OOS −0.031 (ge5m), top30 +0.057 (рядок 38)",
}
# S39 / S40 (descriptive runs of the same script, ``--setup``): passport table lines 16 / 17 of PASSPORT_DOC, turnover rows
# lines 57 / 76. S39 has no per-bar cap on the demo (Q-20261115-1), S40 neither.
# n_ref band per setup (printed only; no verdict is taken from it here): (n, i.i.d. p5 / p95, sliding p5 / p95, source).
# The n 50 rows of the CHECKPOINT table (scripts/verify_band_n.py): between 30 and 99 trades the decision band of S3
# (Q-20261030-3) and, by the general demo rule, of the largest n' <= n for the others.
CHECKPOINT_DOC = "docs/CHECKPOINT-2026-11-30.md"
SETUPS: dict[str, dict[str, Any]] = {
    "S38": {
        "passport": PASSPORT,
        "passport_of": PASSPORT_OF,
        "turnover_ref": TURNOVER_REF,
        "bar_cap": BAR_CAP,
        "ref_band": (50, (-0.296, 0.245), (-0.468, 0.374), f"{CHECKPOINT_DOC}:208"),
    },
    "S39": {
        "passport": audit.Passport(
            "провалений свип S3 униз, шорт, 4h; вхід за закриттям сигнальної свічки, без ліміту входів на свічку",
            0.002,
            (-0.236, 0.245),
            (-0.327, -0.007, 0.346),
            (-0.837, -0.030, 1.010),
            None,
            f"{PASSPORT_DOC}:16",
        ),
        "passport_of": {"v5": "S39"},
        "turnover_ref": {
            "1to5m": "паспорт OOS −0.162 (n 102, рядок 57); контраст $1–5M − решта OOS −0.186 [−0.457; +0.102]; гандикап шортів S38 + S39 до ≈ 0.35R не виключено (рядки 9, 99)",
            "ge5m": "паспорт OOS +0.018 (ge5m), top30 +0.051 (рядок 57)",
        },
        "bar_cap": None,
        "ref_band": (50, (-0.256, 0.268), (-0.801, 0.857), f"{CHECKPOINT_DOC}:209"),
    },
    "S40": {
        "passport": audit.Passport(
            "провалений свип S3 угору, лонг, 4h; вхід за закриттям сигнальної свічки, без ліміту входів на свічку",
            0.012,
            (-0.297, 0.322),
            (-0.338, 0.012, 0.388),
            (-0.898, -0.138, 1.492),
            None,
            f"{PASSPORT_DOC}:17",
        ),
        "passport_of": {"v6": "S40"},
        "turnover_ref": {
            "1to5m": "паспорт OOS +0.335 (n 50, рядок 76); контраст OOS +0.342 [−0.152; +0.926]; розвідувально, не висновок",
            "ge5m": "паспорт 2021+ −0.069 (ge5m), top30 +0.053 (рядок 76)",
        },
        "bar_cap": None,
        "ref_band": (50, (-0.262, 0.300), (-0.839, 1.250), f"{CHECKPOINT_DOC}:210"),
    },
    # S3 (repeat of the 30.10 comparison, card item 6): the demo-list passport of docs/verification/2026-10-30-passport-s3.md,
    # top-100 and >= $5M, OOS (line 36: -0.076 [-0.155; +0.004], n 2790; line 100: the n = 30 i.i.d. band; line 200: the
    # sliding band). The same numbers as scripts/verify_s3_demo_vs_passport.py. Every S3 epoch (v1-v3 by open time, and any
    # tag) is set against this one passport, as on 30.10: the passport models only today's break-even rule (v3).
    "S3": {
        "passport": audit.Passport(
            "свип рівня рейнджу і повернення (S3), 4h і 1d, лонг і шорт; вхід за закриттям сигнальної свічки, правило беззбитку B",
            -0.076,
            (-0.155, 0.004),
            (-0.473, -0.087, 0.361),
            (-0.719, -0.102, 0.652),
            None,
            "docs/verification/2026-10-30-passport-s3.md:36,100,200",
        ),
        "passport_of": {"v1": "S3", "v2": "S3", "v3": "S3"},
        "turnover_ref": {
            "1to5m": "паспорт S3 (список демо) покриває лише ≥ $5M: для $1–5M еталона немає, рядок описовий",
            "ge5m": "паспорт S3 топ-100 і ≥ $5M OOS −0.076 (рядок 36)",
        },
        "bar_cap": None,
        "universe": "паспорт: свічки й ранг Binance, топ-100 і ≥ $5M, OOS з 2025-03; демо: Bybit, оборот дня входу з Bybit",
        "splits": True,
        "ref_band": (50, (-0.388, 0.265), (-0.545, 0.494), f"{CHECKPOINT_DOC}:202"),
    },
    # S14 (first comparison, card item 6, 22.11): docs/verification/2026-10-30-passport-s14-s16.md, top-250 and >= $1M,
    # OOS (line 10: -0.049 [-0.188; +0.108], n 1868; line 20: the n = 30 bands, i.i.d. and sliding; line 18: turnover).
    # The passport models rule B (break-even at half the path), i.e. the demo's v3; the S14 demo trades so far are all v3.
    # Both sides on 4h and 1d, so the S3 splits (timeframe x side) are printed too.
    "S14": {
        "passport": audit.Passport(
            "EMA-імпульс (S14), 4h і 1d, лонг і шорт; вхід за закриттям сигнальної свічки, правило беззбитку B",
            -0.049,
            (-0.188, 0.108),
            (-0.455, -0.062, 0.408),
            (-0.830, -0.117, 1.031),
            None,
            "docs/verification/2026-10-30-passport-s14-s16.md:10,20",
        ),
        "passport_of": {"v3": "S14"},
        "turnover_ref": {
            "1to5m": "паспорт S14 $1–5M −0.117 (рядок 18); контраст $1–5M − решта OOS +0.079 [−0.162; +0.322], групу значуще гіршою не виявлено",
            "ge5m": "паспорт S14 ≥ $5M −0.089, top30 −0.096 (рядок 18)",
        },
        "bar_cap": None,
        "splits": True,
        "ref_band": (50, (-0.366, 0.310), (-0.672, 0.691), f"{CHECKPOINT_DOC}:203"),
    },
    # S16 (first comparison, card item 6, registration 01.01.2027): the same passport report, top-250 and >= $1M, OOS
    # (line 27: -0.026 [-0.189; +0.144], n 1092; line 36: the n = 30 bands; line 34: turnover). S16 trades cluster in time
    # (docs/verification/2026-12-23-s16-independent-bets.md: 24 trades = 13 clusters), so under the main row the CI by
    # «overlap in time + side» (concurrent_bets) is printed with n_c next to N (``overlap_ci_line``).
    "S16": {
        "passport": audit.Passport(
            "девіація рейнджу (S16), 4h і 1d, лонг і шорт; вхід за закриттям сигнальної свічки, правило беззбитку B (демо v3)",
            -0.026,
            (-0.189, 0.144),
            (-0.447, -0.039, 0.443),
            (-0.684, -0.032, 0.745),
            None,
            "docs/verification/2026-10-30-passport-s14-s16.md:27,36",
        ),
        "passport_of": {"v3": "S16"},
        "turnover_ref": {
            "1to5m": "паспорт S16: контраст $1–5M − (top30 + ≥ $5M) OOS +0.333 [+0.019; +0.681], змішаний із періодом (у межах 2026 +0.148 [−0.173; +0.482]); групу гіршою не виявлено (рядок 34)",
            "ge5m": "паспорт S16: окремого середнього ≥ $5M у звіті нема (рядок 34)",
        },
        "bar_cap": None,
        "splits": True,
        "overlap_ci": True,
        "ref_band": (50, (-0.361, 0.328), (-0.570, 0.586), f"{CHECKPOINT_DOC}:204"),
    },
}
UNIVERSE_DEFAULT = "паспорт: свічки й оборот Binance, топ-250 і ≥ $1M, OOS з 2025-03; демо: Bybit, монети від $1M, оборот дня входу з Bybit"
UNIVERSE = UNIVERSE_DEFAULT
SPLITS = False  # timeframe x side and break-even-rule rows (S3 trades both sides on 4h and 1d)
OVERLAP_CI = False  # S16: CI by «overlap in time + side» with n_c next to N under the main row
REF_BAND: tuple[int, tuple[float, float], tuple[float, float], str] = SETUPS["S38"]["ref_band"]


def configure(setup: str) -> None:
    """Point the module at one setup's passport (S38 is the default; S39 / S40 only descriptive while n < 30)."""
    global SETUP, PASSPORT, PASSPORT_OF, TURNOVER_REF, BAR_CAP, UNIVERSE, SPLITS, REF_BAND, OVERLAP_CI
    c = SETUPS[setup]
    SETUP, PASSPORT, PASSPORT_OF, TURNOVER_REF, BAR_CAP = setup, c["passport"], c["passport_of"], c["turnover_ref"], c["bar_cap"]
    UNIVERSE, SPLITS, REF_BAND = c.get("universe", UNIVERSE_DEFAULT), bool(c.get("splits")), c["ref_band"]
    OVERLAP_CI = bool(c.get("overlap_ci"))


def ref_band_line() -> str:
    """The setup's n_ref band from its config (printed so the report does not take it by hand; no verdict here)."""
    n, iid, sl, src = REF_BAND
    return f"смуга n={n} ({src}): i.i.d. [{iid[0]:+.3f}; {iid[1]:+.3f}], ковзна [{sl[0]:+.3f}; {sl[1]:+.3f}] (лише друк, вердикту за нею скрипт не виносить)"


def at_cutoff(g: dict[str, list[dict[str, Any]]], cutoff_ms: int) -> dict[str, list[dict[str, Any]]]:
    """``load_s12``'s groups with "open" and "other" as they stood at the cutoff, not by today's status.

    A trade filled before the cutoff and not closed before it (``opened_ts < cutoff <= closed_ts``, or still open) is
    "open"; a trade with status open but filled at or after the cutoff is "other" (not filled yet then). Status open
    without an open time stays "open"; status closed without a close time stays "other", as ``load_s12`` put it.
    Closed, missed and orphaned stay as loaded (missed / orphaned carry no time of the status change)."""

    def was_open(r: dict[str, Any]) -> bool:
        o, c = r.get("opened_ts"), r.get("closed_ts")
        if r.get("status") == "open":
            return o is None or int(o) < cutoff_ms
        # a closed trade here has closed_ts >= cutoff (load_s12 put the ones closed before it in "closed") or none. A
        # closed row without a close time cannot be placed against the cutoff (it may have closed before it), so it is
        # not counted open: it stays in "other", as load_s12 left it before at_cutoff existed.
        return r.get("status") == "closed" and c is not None and o is not None and int(o) < cutoff_ms

    pool = sorted(g["open"] + g["other"], key=lambda r: int(r["signal_ts"]))
    return {**g, "open": [r for r in pool if was_open(r)], "other": [r for r in pool if not was_open(r)]}


def cap_text(pb: Counter[int]) -> str:
    if BAR_CAP is None:
        return f"ліміту входів на свічку для {SETUP} немає"
    return f"свічок понад ліміт {BAR_CAP}: {sum(v for k, v in pb.items() if k > BAR_CAP)}"


def open_sources(venue: str, cache: Path) -> tuple[Any, Builder, dvb.Fetch, dvb.DayFetch]:
    """(runtime to close, builder with the failures, cached candle fetch, cached Bybit daily fetch); tests replace it."""
    rt = Runtime(dataclasses.replace(Settings.from_env(), db_path=""))
    b = Builder()
    return rt, b, v12.cached(dvb.venue_fetch(rt, b, venue), cache, venue), v12.cached_day(dvb.bybit_day_fetch(rt, b), cache)


def classify(rows: list[dict[str, Any]], now_ms: int) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        v, src = audit.traded_version(r, now_ms=now_ms)
        out.append({**r, "ver": v, "ver_src": src, "passport": PASSPORT_OF.get(v)})
    return out


def ver_name(ver: str, src: str) -> str:
    return f"{ver} (тег)" if src == "column" else f"{ver} (без тегу, за {src})"


async def replay_with_turnover(rows: list[dict[str, Any]], fetch: dvb.Fetch, day: dvb.DayFetch, now_ms: int) -> list[Replay]:
    reps = await dvb.replay_all(rows, fetch, now_ms)
    return await dvb.add_turnover(rows, reps, day, now_ms)


def replay_rows(rows: list[dict[str, Any]], venue: str, cache: Path, now_ms: int) -> tuple[list[Replay], Builder]:
    rt, b, fetch, day = open_sources(venue, cache)

    async def go() -> list[Replay]:
        try:
            return await replay_with_turnover(rows, fetch, day, now_ms)
        finally:
            await rt.aclose()

    return asyncio.run(go()), b


def resolved_cohort(closed: list[dict[str, Any]], pending: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int | None]:
    """Closed trades whose signal came before the first still-unresolved one (open or orphaned at the cutoff).

    Every filled trade signalled before that bar is closed, so this cohort carries no "fast exits close first" selection
    of the closed-only sample (the 28.11 S39 placebo report: +0.19R on 31 closed). Returns (cohort, first pending signal
    ms or None when nothing is pending: then the cohort is every closed trade)."""
    first = min((int(r["signal_ts"]) for r in pending if r.get("signal_ts") is not None), default=None)
    if first is None:
        return list(closed), None
    return [r for r in closed if int(r["signal_ts"]) < first], first


def per_bar(rows: list[dict[str, Any]]) -> Counter[int]:
    """{entries on one 4h signal bar: number of bars} over filled trades (closed, open, orphaned)."""
    return Counter(Counter(int(r["signal_ts"]) for r in rows).values())


def is_new(r: dict[str, Any], seen_ms: int | None) -> bool:
    """Closed at or after the cutoff of an earlier comparison (``--seen-cutoff``): trades that comparison did not see."""
    return seen_ms is not None and int(r.get("closed_ts") or 0) >= seen_ms


def smoke(db: str, cutoff_ms: int, cache: Path, venue: str, now_ms: int | None = None, seen_ms: int | None = None) -> int:
    """Counts, version tags, units and data availability only: no mean, sum, share or verdict of any R."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    g = at_cutoff(v12.load_s12(db, cutoff_ms, SETUP), cutoff_ms)
    closed = classify(g["closed"], cutoff_ms)
    print(f"{SETUP}, cutoff {datetime.fromtimestamp(cutoff_ms / 1000, UTC):%Y-%m-%d %H:%M} UTC")
    print(
        f"closed < cutoff: {len(closed)}; missed {len(g['missed'])}; open {len(g['open'])}; "
        f"orphaned {len(g['orphaned'])}; other {len(g['other'])}"
    )
    print(f"versions (closed): {sorted(Counter((r['ver'], r['ver_src']) for r in closed).items())}")
    for st in ("missed", "open", "orphaned"):
        print(f"versions ({st}): {sorted(Counter((r['ver'], r['ver_src']) for r in classify(g[st], cutoff_ms)).items())}")
    print(f"tags without a passport here (closed): {sorted({r['ver'] for r in closed if r['passport'] is None})}")
    if closed:
        days = sorted({cmn.ymd_ms(int(r["signal_ts"])) for r in closed})
        print(f"signal days {len(days)} ({days[0]} .. {days[-1]}); symbols {len({r['symbol'] for r in closed})}")
    print(f"timeframes {dict(Counter(r['timeframe'] for r in closed))}; venues {dict(Counter(r['venue'] for r in closed))}")
    print(f"sides {dict(Counter(r['side'] for r in closed))}; entry kinds {dict(Counter(str(r.get('entry_kind')) for r in closed))}")
    filled = closed + g["open"] + g["orphaned"]
    pb = per_bar(filled)
    if BAR_CAP is None:
        print(f"filled entries per 4h signal bar (closed + open + orphaned): {sorted(pb.items())}; no per-bar cap for {SETUP}")
    else:
        print(
            f"filled entries per 4h signal bar (closed + open + orphaned): {sorted(pb.items())}; bars above the cap of {BAR_CAP}: "
            f"{sum(v for k, v in pb.items() if k > BAR_CAP)} (the cap is not modelled in the per-trade replay)"
        )
    miss = [
        k
        for k in ("qty", "risk_usd", "fees_usd", "fill", "exit", "exit_reason", "r_multiple", "pnl_usd", "opened_ts")
        if any(r.get(k) is None for r in closed)
    ]
    print(f"columns with a NULL in some closed row: {miss}")
    unit = [
        abs(float(r["pnl_usd"]) / float(r["risk_usd"]) - float(r["r_multiple"]))
        for r in closed
        if r.get("risk_usd") and r.get("pnl_usd") is not None and r.get("r_multiple") is not None
    ]
    print(f"max |pnl/risk - r_multiple| {max(unit, default=float('nan')):.2e} (units check)")
    print(f"orphaned without an open time: {sum(r.get('opened_ts') is None for r in g['orphaned'])}")
    if OVERLAP_CI:  # a count, not an outcome: how many «overlap in time + side» clusters the closed trades form
        lab = concurrent_bets.cluster_of(concurrent_bets.positions(g["closed"] + g["open"], cutoff_ms, setup=SETUP, gold=True))
        nc = len({lab.get(str(r["link_id"]), f"solo:{r['link_id']}") for r in closed})
        print(f"overlap clusters (time + side, positions at the cutoff) among closed: n_c {nc} for N {len(closed)}")
    coh, first = resolved_cohort(closed, classify(g["open"] + g["orphaned"], cutoff_ms))
    first_txt = "none pending" if first is None else f"first pending signal {datetime.fromtimestamp(first / 1000, UTC):%Y-%m-%d %H:%M}"
    print(f"resolved cohort (closed, signal before the first open / orphaned one): {len(coh)}; {first_txt}")
    t0 = time.monotonic()
    reps, b = replay_rows(closed, venue, cache, now)
    avail = Counter("candles and 1h path" if x.verdict not in ("no_data", "unsupported", "pending") else x.verdict for x in reps)
    print(f"replay data (no verdicts, no R): {dict(avail)}; {time.monotonic() - t0:.1f} s")
    print(f"entry-day turnover (Bybit daily candle): { {k: sum(x.turnover_group == k for x in reps) for k in TURNOVER_GROUPS} }")
    if seen_ms is not None:
        new = [(r, x) for r, x in zip(closed, reps, strict=True) if is_new(r, seen_ms)]
        nd = sorted({cmn.ymd_ms(int(r["signal_ts"])) for r, _ in new})
        print(
            f"closed >= seen cutoff {datetime.fromtimestamp(seen_ms / 1000, UTC):%Y-%m-%d %H:%M} UTC: {len(new)} "
            f"(versions {sorted(Counter((r['ver'], r['ver_src']) for r, _ in new).items())}); signal days {len(nd)}"
            f"{f' ({nd[0]} .. {nd[-1]})' if nd else ''}; turnover { {k: sum(x.turnover_group == k for _, x in new) for k in TURNOVER_GROUPS} }"
        )
    print(f"missing: {[f'{m.field}: {m.reason}' for m in b.missing[:5]]}; peak RSS {cmn.rss_mb():.0f} MB")
    return 0


REVIEW_BAND_NOTE = " (смуга n 30, не рішення перегляду; рішення — розділ «Перегляд S38»)"


def band_tail(s: dict[str, Any], review: bool = False) -> str:
    """`` -> <band verdict>`` for a group of at least BAND_N trades, else empty: the passport band is defined for n = 30.

    ``review`` (a --first-n run): the n = 30 marker is labelled as not the review's decision (that one uses the n 100 bands)."""
    if s.get("n", 0) < BAND_N:
        return ""
    return f" -> {audit.band_verdict(s['mean'], PASSPORT)}{REVIEW_BAND_NOTE if review else ''}"


def passport_lines(s: dict[str, Any], review: bool = False) -> list[str]:
    """The comparison of one group's stat with the setup's passport (band of 30, rescaled band, demo minus OOS).

    The band verdict (✓ / ≈ / ✗) is printed only for n >= BAND_N; a smaller group gets a neutral line instead."""
    pp = PASSPORT
    lo, hi = audit.scaled_band(pp, s["n"])
    ci = s.get("ci")
    diff = f"{s['mean'] - pp.oos_mean:+.3f} [{ci[0] - pp.oos_mean:+.3f}; {ci[1] - pp.oos_mean:+.3f}]" if ci else "—"
    out = [
        f"    паспорт {SETUP} OOS {pp.oos_mean:+.3f} [{pp.oos_ci[0]:+.3f}; {pp.oos_ci[1]:+.3f}]; смуга n=30 i.i.d. [{pp.band_iid[0]:+.3f}; "
        f"{pp.band_iid[2]:+.3f}], ковзна [{pp.band_sliding[0]:+.3f}; {pp.band_sliding[2]:+.3f}]{band_tail(s, review)}; "
        f"на n={s['n']} (описово) [{lo:+.3f}; {hi:+.3f}]; демо − OOS {diff}"
    ]
    if s["n"] < BAND_N:
        out.append(f"    n < {BAND_N}: смуга паспорта не застосовна")
    return out


# S14, the 1d branch apart (registration 09.12 in IDEA-20261030-demo-setups-depth, «Попередня реєстрація: S14, гілка 1d
# і trend_ok на свічці входу», A.1-A.4): the passport rows of the 1d band come from verify_s14_1d_branch.py --stage band.
S14_BAND_ROWS = "~/.cache/tradedesk-agents/s14-1d-branch/band_1d_rows.json"
S14_BAND_LABELS = ("1d шорти", "1d обидва боки")  # A.3: the main band (all 1d demo trades so far are shorts), the second


def has_r(r: dict[str, Any], key: str = "r_demo") -> bool:
    """A row with a finite R. The S14 branch rows filter with this everywhere (stat, bar CI, gate, band), so their n
    agree; SQLite stores NaN as NULL, so on journal rows it keeps exactly the rows ``v12.stat`` keeps (``is not None``)."""
    x = r.get(key)
    return x is not None and math.isfinite(float(x))


def bar_ci(rows: list[dict[str, Any]], key: str = "r_demo") -> tuple[tuple[float, float] | None, int]:
    """A.1: the cluster bootstrap CI with the cluster «signal bar» (timeframe, signal_ts), and the number of such bars;
    the same rows, seed and draws as the daily ``v12.stat``."""
    pairs = [(float(r[key]), et.bar_key(str(r["timeframe"]), int(r["signal_ts"]))) for r in rows if has_r(r, key)]
    bars = [c for _, c in pairs]
    ci = cluster_bootstrap_ci([v for v, _ in pairs], bars, n_boot=v12.N_BOOT, seed=v12.SEED) if len(pairs) >= 2 else None
    return ci, len(set(bars))


def fin_stat(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """``v12.stat`` over the rows with a finite R (the same rows as ``bar_ci`` and the A.4 gate)."""
    return v12.stat([r for r in rows if has_r(r)], "r_demo")


def load_band_rows(path: Path | None) -> tuple[dict[str, Any] | None, str]:
    """(the parsed, checked ``band_1d_rows.json`` or None, the A.3 header line). A missing, unreadable or foreign file
    gives None and a line saying why; the rows A.1-A.2 go on regardless."""
    redo = "uv run python scripts/verify_s14_1d_branch.py --stage band"
    if path is None or not path.exists():
        return None, f"- A.3 смуга паспорта 1d: файлу {path} нема ({redo})"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as e:  # RecursionError: deeply nested JSON
        return None, f"- A.3: файл смуги непридатний ({path.name}: не читається як JSON, {type(e).__name__}), перезапустити {redo}"
    bad = et.band_file_problem(doc)
    if bad is not None:
        return None, f"- A.3: файл смуги непридатний ({path.name}: {bad}), перезапустити {redo}"
    pc = doc["passport_check"]
    return doc, (
        f"- A.3 смуга паспорта 1d ({path.name}: {doc.get('sample', '?')}; контроль паспорта n {pc['n']}, {float(pc['mean']):+.3f}; "
        f"зроблено {doc.get('made', '?')})"
    )


def ci_pair(rows: list[dict[str, Any]]) -> tuple[str, tuple[float, float] | None]:
    """A.1 line under a row: the CI by signal bar and by signal day with their cluster counts; the wider one decides."""
    s = fin_stat(rows)
    bci, nbar = bar_ci(rows)
    dci = s.get("ci")
    txt = lambda c: "[—]" if c is None else f"[{c[0]:+.3f}; {c[1]:+.3f}]"  # noqa: E731
    if bci is None or dci is None:
        wide, which = (dci or bci), "одного з CI нема (кластерів < 2)"
    elif dci[1] - dci[0] >= bci[1] - bci[0]:
        wide, which = dci, "денний"
    else:
        wide, which = bci, "свічковий (ширший за денний — не так, як очікувала реєстрація)"
    line = (
        f"    CI кластер «свічка сигналу» (timeframe, signal_ts) {txt(bci)}, свічок {nbar}; "
        f"кластер «день сигналу» {txt(dci)}, днів {s.get('days', 0)}; рішення — за ширшим: {which}"
    )
    return line, wide


def overlap_ci(
    rows: list[dict[str, Any]], pos_rows: list[dict[str, Any]], cutoff_ms: int, key: str = "r_demo"
) -> tuple[tuple[float, float] | None, int, int]:
    """(CI clustered by «overlap in time + side», N trades with a finite R, n_c clusters among them). Clusters are built
    from the positions as at the cutoff (``concurrent_bets.positions`` over ``pos_rows``: closed and open rows, so an open
    position still bridges); a trade without a position (no open time) is its own cluster. Same seed and draws as
    ``v12.stat``."""
    lab = concurrent_bets.cluster_of(concurrent_bets.positions(pos_rows, cutoff_ms, setup=SETUP, gold=True))
    pairs = [(float(r[key]), lab.get(str(r["link_id"]), f"solo:{r['link_id']}")) for r in rows if has_r(r, key)]
    cl = [c for _, c in pairs]
    ci = cluster_bootstrap_ci([v for v, _ in pairs], cl, n_boot=v12.N_BOOT, seed=v12.SEED) if len(set(cl)) >= 2 else None
    return ci, len(pairs), len(set(cl))


def overlap_ci_line(rows: list[dict[str, Any]], pos_rows: list[dict[str, Any]], cutoff_ms: int) -> tuple[str, tuple[float, float] | None]:
    """S16 line under the main row: the CI by overlap cluster with n_c next to N, and the daily CI with its days; the
    wider of the two is the one the «advantage» reading (lower bound > 0) uses."""
    s = fin_stat(rows)
    oci, n, nc = overlap_ci(rows, pos_rows, cutoff_ms)
    dci = s.get("ci")
    txt = lambda c: "[—]" if c is None else f"[{c[0]:+.3f}; {c[1]:+.3f}]"  # noqa: E731
    if oci is None or dci is None:
        wide, which = (dci or oci), "одного з CI нема (кластерів < 2)"
    elif dci[1] - dci[0] >= oci[1] - oci[0]:
        wide, which = dci, "денний"
    else:
        wide, which = oci, "за перетином"
    ratio = f"{nc / n:.2f}" if n else "—"
    line = (
        f"    CI кластер «перетин у часі + бік» (позиції на cutoff) {txt(oci)}, N {n}, n_c {nc}, n_c/N {ratio}; "
        f"кластер «день сигналу» {txt(dci)}, днів {s.get('days', 0)}; нижня межа для «переваги» — за ширшим: {which}"
    )
    return line, wide


def band_pos(m: float, band: tuple[float, float]) -> str:
    return "вище" if m > band[1] else ("нижче" if m < band[0] else "всередині")


def s14_branch_lines(rows: list[dict[str, Any]], band_rows: Path | None) -> list[str]:  # noqa: PLR0912 - one linear block
    """Rows A.1-A.4 of the S14 registration 09.12 over the main row's sample (R per trade risk, not on capital)."""
    out = ["", "## S14: гілка 1d окремо (реєстрація 09.12, A.1–A.4; R на ризик угоди, не на капітал)"]
    main = fin_stat(rows)
    line, main_wide = ci_pair(rows)
    out += [f"- A.1 основний рядок, усі {len(rows)}: {v12.fmt(main)}", line]
    no1d = [r for r in rows if r.get("timeframe") != "1d"]
    one = [r for r in rows if r.get("timeframe") == "1d" and has_r(r)]  # closed 1d trades with a finite R
    tfs = "/".join(sorted({str(r.get("timeframe")) for r in no1d})) or "—"
    s_no = fin_stat(no1d)
    line, no_wide = ci_pair(no1d)
    out += [f"- A.2 без 1d ({tfs}, обидва боки): {v12.fmt(s_no)}", line]
    v1, bars_1d = et.finite_rows([int(r["signal_ts"]) for r in one], [float(r["r_demo"]) for r in one])  # 1d: a UTC day is one bar
    d1 = signal_days.day_share(one, key="r_demo", ts_key="signal_ts")
    out.append(f"- A.2 1d (лише 1d-угоди): {v12.fmt(fin_stat(one))}")
    out.append(f"    1d-свічок сигналу {bars_1d} (для 1d день = свічка): {signal_days.day_share_text(d1)}")
    shorts_1d = [r for r in one if r.get("side") == "short"]
    k = len(shorts_1d)
    if k < et.PLACEBO_MIN_SHORTS:
        out.append(f"- 1d-шортів {k} з {et.PLACEBO_MIN_SHORTS}; плацебо 1d ще не рахується")
    else:
        out.append(f"- 1d-шортів {k} ≥ {et.PLACEBO_MIN_SHORTS}: плацебо 1d (п. B) — окремим кроком, протокол v2 з горизонтом 30 діб")
    gate = et.branch_gate(int(v1.size), bars_1d)
    out.append(
        f"- A.4 поріг читання 1d: 1d-угод {v1.size} (≥ {et.BRANCH_MIN_N}), 1d-свічок {bars_1d} (≥ {et.BRANCH_MIN_BARS}) → "
        + ("читається" if gate else "не досягнуто, рядок 1d лише описовий")
    )
    data, head = load_band_rows(band_rows)
    out.append(head)
    # amendment 10.12 (before the first gated reading): with the gate met but fewer than 30 closed 1d shorts (e.g. met by
    # 1d longs) the shorts row is not compared with a band of a small n
    shorts_read = k >= et.SHORTS_BAND_MIN_N
    if data is not None and gate and shorts_read and k != v1.size:
        out.append(
            f"    n_факт смуги шортів = 1d-шортів {k} (смуга для того самого n, що й середнє); поріг A.4 — за всіма 1d-угодами "
            f"{v1.size}; тлумачення правки 09.12, записано 10.12 до першої звірки"
        )
    for lab in S14_BAND_LABELS:
        if data is None:
            break
        pr = data["rows"].get(lab)
        if pr is None:
            out.append(f"    {lab}: у файлі рядків нема")
            continue
        if lab == "1d шорти" and gate and not shorts_read:
            out.append(f"    {lab}: шорти 1d {k} з {et.SHORTS_BAND_MIN_N}: смугу не читаємо (правка 10.12)")
            continue
        # n_fact of a band = the demo rows its mean is over: the 1d shorts for «1d шорти» (k), all 1d trades for «обидва
        # боки»; the gate stays on all 1d trades (A.4). Reading of the 09.12 amendment («n_факт — кількість закритих
        # 1d-угод»), recorded 10.12 before the first reconciliation; printed above when k differs from the 1d count.
        demo = [float(r["r_demo"]) for r in (shorts_1d if lab == "1d шорти" else one)]
        b = et.band_reading(pr["r"], demo, gate, reps=v12.N_BOOT, seed=v12.SEED)
        # «days» of a foreign or edited file may be anything: print it only as a plain int (bool is an int subclass)
        days = pr.get("days")
        days_txt = str(days) if isinstance(days, int) and not isinstance(days, bool) else "?"
        out.append("    " + et.band_text(f"{lab} (днів сигналу паспорта {days_txt})", b, len(pr["r"])))
    n_ref, iid, sl, src = REF_BAND
    if main.get("n") and s_no.get("n"):
        out.append(
            f"- A.4 смуга n {n_ref} ({src}): основний {band_pos(main['mean'], iid)} i.i.d. / {band_pos(main['mean'], sl)} ковзної; "
            f"«без 1d» {band_pos(s_no['mean'], iid)} i.i.d. / {band_pos(s_no['mean'], sl)} ковзної "
            "(основний вище, «без 1d» всередині → першим рядком «надлишок над паспортом тримається на гілці 1d», статус не підвищується)"
        )
        hit = [
            nm
            for nm, bd in (("i.i.d.", iid), ("ковзна", sl))
            if band_pos(main["mean"], bd) == "вище" and band_pos(s_no["mean"], bd) == "всередині"
        ]
        if hit:
            out.append(
                f"- A.4 ПРАПОРЕЦЬ першим рядком звіту (смуга n {n_ref}: {' і '.join(hit)}): основний вище, «без 1d» всередині — "
                "надлишок над паспортом тримається на гілці 1d; статус не підвищується"
            )
    if main_wide is not None and no_wide is not None and main_wide[0] > 0 and no_wide[0] <= 0 <= no_wide[1]:
        out.append(
            "- A.4 ЗАСТЕРЕЖЕННЯ першим рядком звіту: нижня межа ширшого CI основного рядка > 0, а CI «без 1d» містить 0 — "
            "надлишок тримається на гілці 1d; перевагою S14 це не називати"
        )
    return out


def ts_txt(ms: int) -> str:
    return f"{datetime.fromtimestamp(int(ms) / 1000, UTC):%Y-%m-%d %H:%M:%S}"


def bounds_txt(bounds: tuple[int, ...]) -> list[str]:
    return [f"{datetime.fromtimestamp(b / 1000, UTC):%Y-%m-%d %H:%M}" for b in bounds]


def review_population(db: str, now_ms: int) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Every S38 trade closed before ``now_ms`` (classified by version) and the status groups as at ``now_ms``."""
    g = at_cutoff(v12.load_s12(db, now_ms, SETUP), now_ms)
    return classify(g["closed"], now_ms), g


def segment_counts(rows: list[dict[str, Any]], bounds: tuple[int, ...]) -> str:
    labels = s38r.segment_labels(bounds_txt(bounds))
    c = Counter(s38r.segment(int(r["closed_ts"]), bounds) for r in rows)
    return "; ".join(f"{lab}: {c.get(i, 0)}" for i, lab in enumerate(labels))


def smoke_first_n(db: str, n: int, bounds: tuple[int, ...] = (), now_ms: int | None = None) -> int:
    """The S38 review sample now: counts, dates, the n-th trade and the hash once it is closed. No network, no R."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    closed, g = review_population(db, now)
    with_r = [r for r in closed if r.get("r_multiple") is not None]
    gold = s38r.gold_rows(closed, now + 1)
    pop = [r for r in closed if s38r.in_review(r)]
    smp = s38r.sample(closed, n)
    print(f"{SETUP} review on the first {n} v5 trades without gold (counts only, no R); now {ts_txt(now)} UTC; DB mode=ro")
    print(
        f"closed with R: {len(with_r)}; versions {sorted(Counter((r['ver'], r['ver_src']) for r in with_r).items())}; "
        f"missed {len(g['missed'])}; open {len(g['open'])}; orphaned {len(g['orphaned'])}; other {len(g['other'])}"
    )
    gc = Counter(gold_tokens.base_of(r["symbol"]) for r in gold)
    print(
        f"gold v5 closed with R: {len(gold)} (PAXG {gc.get('PAXG', 0)}, XAUT {gc.get('XAUT', 0)}); "
        f"closes {[(gold_tokens.base_of(r['symbol']), ts_txt(int(r['closed_ts']))) for r in gold]}"
    )
    print(f"closed with R, not v5: {sum(r['ver'] != s38r.VERSION for r in with_r)}")
    print(f"review population (v5 without gold): {len(pop)}; versions {sorted(Counter((r['ver'], r['ver_src']) for r in pop).items())}")
    if len(smp) < n:
        print(f"n < {n}: {len(smp)} closed, бракує {n - len(smp)}; the {n}-th trade is not closed yet (--stage run refuses until it is)")
    else:
        h = smp[n - 1]
        hm = int(h["closed_ts"])
        print(
            f"the {n}-th: closed {ts_txt(hm)} UTC, {gold_tokens.base_of(h['symbol'])}, link_id {h['link_id']}; "
            f"trades on its close ms {s38r.ties_at(closed, hm)}; sample hash {s38r.sample_hash(smp)}; cutoff {hm + 1}"
        )
    if smp:
        print(f"sample: first closed {ts_txt(int(smp[0]['closed_ts']))}, last closed {ts_txt(int(smp[-1]['closed_ts']))} UTC")
        if bounds:
            print(f"sample closes by the earlier looks: {segment_counts(smp, bounds)}")
        print(
            f"sample: signal days {len({s38r.signal_day(r) for r in smp})}; symbols {len({r['symbol'] for r in smp})}; "
            f"entry kinds {dict(Counter(str(r.get('entry_kind')) for r in smp))}; "
            f"signal on {s38r.KNOWN_DAY}: {sum(s38r.signal_day(r) == s38r.KNOWN_DAY for r in smp)}"
        )
    print(f"peak RSS {cmn.rss_mb():.0f} MB")
    return 0


def run_first_n(db: str, n: int, cache: Path, venue: str, tag: str, bounds: tuple[int, ...] = (), now_ms: int | None = None) -> int:
    """The registered review: the cutoff is the n-th close + 1 ms; refuses (exit 2, no R) while fewer than n are closed."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    closed, _ = review_population(db, now)
    smp = s38r.sample(closed, n)
    cut = s38r.effective_cutoff(smp, n)
    if cut is None:
        print(f"refused: n < {n} ({len(smp)} closed v5 trades without gold, бракує {n - len(smp)}); the run waits for the {n}-th close")
        return 2
    return run(
        db,
        cut,
        cache,
        venue,
        tag,
        now_ms=now,
        seen_ms=bounds[-1] if bounds else None,
        seen_bounds=bounds or None,
        review_n=n,
        review_hash=s38r.sample_hash(smp),
    )


def review_lines(rows: list[dict[str, Any]], review: dict[str, Any], n: int) -> list[str]:
    """The registered rows of the S38 review: the decision on the first ``n`` without gold and the descriptive rows."""
    stat, fmt = v12.stat, v12.fmt
    smp, gold, outside = review["sample"], review["gold"], review["outside"]
    h = smp[n - 1]
    hm = int(h["closed_ts"])
    out = [f"## Перегляд {SETUP} на перших {n} угодах v5 без PAXG / XAUT (Q-20261112-1; рішення одноразове, пороги строгі)"]
    out.append(
        f"- вибірка: n {len(rows)}; сота: закрита {ts_txt(hm)} UTC, {gold_tokens.base_of(h['symbol'])}, link_id {h['link_id']}; "
        f"угод на мілісекунді сотої {review['ties']}; хеш {s38r.sample_hash(smp)}; cutoff = сота + 1 мс"
    )
    # a review trade closed on the n-th's millisecond with a larger order_key is outside by the key, not by its version
    tie = [r for r in outside if s38r.in_review(r) and int(r["closed_ts"]) == hm]
    rest = [r for r in outside if not (s38r.in_review(r) and int(r["closed_ts"]) == hm)]
    out.append(
        f"- закриті < cutoff поза вибіркою: золото {len(gold)} {dict(Counter(gold_tokens.base_of(r['symbol']) for r in gold))}; "
        f"нічия на мілісекунді сотої (v5 без золота, більший order_key) {len(tie)} {[str(r['link_id']) for r in tie]}; "
        f"не v5 / без R {len(rest)} (версії {sorted(Counter((r['ver'], r['ver_src']) for r in rest).items())})"
    )
    s = stat(rows, "r_demo")
    out.append(f"- усі {len(rows)} (основний рядок; R журналу, на ризик угоди, не на капітал): {fmt(s)}")
    if s.get("n"):
        mde = s38r.mde80(s.get("ci"))
        out.append(
            f"    рішення: {s38r.decision(s['mean'], s['n'])}; {s38r.band_label(s['mean'])}; смуга рішення "
            f"[{s38r.FLOOR:+.3f}; {s38r.CEILING:+.3f}], i.i.d. [{s38r.BAND_IID_N100[0]:+.3f}; {s38r.BAND_IID_N100[1]:+.3f}]; "
            f"MDE80 з кластерного CI {'—' if mde is None else f'{mde:.3f}'}"
        )
    variants, flagged = audit.r_variants(smp)
    for name, pairs in variants.items():
        sv = stat([dict(r, r_var=x) for r, x in pairs], "r_var")
        tail = f" -> {s38r.decision(sv['mean'], sv['n'])}" if sv.get("n") else ""
        out.append(f"- чутливість P&L «{name}»: {fmt(sv)}{tail}")
    out.append(f"    позначених demo_pnl_check: {len(flagged)} (варіант «без позначених» має n < {n}: лише чутливість)")
    gr = [dict(r, r_demo=float(r["r_multiple"])) for r in gold]
    sw = stat(rows + gr, "r_demo")
    dg = f"{sw['mean'] - s['mean']:+.3f}" if s.get("n") and sw.get("n") else "—"
    out.append(
        f"- з золотом (описово, вердикту не дає): {fmt(sw)}; Δ з − без {dg}; золото n {len(gr)}, "
        f"Σ R {sum(float(r['r_demo']) for r in gr):+.2f}"
    )
    bd = s38r.best_day(rows)
    share = "—" if bd.share is None else f"{bd.share:.0%}"
    out.append(f"- днів сигналу {bd.n_days}; найкращий день {bd.day}: n {bd.n}, Σ R {bd.total:+.2f}, частка Σ R {n} угод {share}")
    out.append(f"- без найкращого дня сигналу ({bd.day}; описово): {fmt(stat(bd.rest, 'r_demo'))}")
    out.append(f"- без {s38r.KNOWN_DAY} (описово): {fmt(stat(s38r.without_day(rows), 'r_demo'))}")
    return out


def run_sample(run_rows: Path, n: int) -> tuple[list[str], str] | str:
    """Link ids and hash of the review run's sample from its ``<tag>_rows.json``, or the reason to refuse."""
    if not run_rows.is_file():
        return f"{run_rows} not found: the placebo stage takes the sample of the review run (--stage run --first-n {n})"
    data = json.loads(run_rows.read_text(encoding="utf-8"))
    h = data.get("sample_hash")
    if not h:
        return f"{run_rows} has no sample_hash: not a --first-n review run, the sample cannot be checked"
    if data.get("review_n") != n:
        return f"{run_rows} is a review of n {data.get('review_n')}, not {n}"
    ids = [str(r["link_id"]) for r in data.get("rows") or []]
    if len(ids) != n or s38r.sample_hash([{"link_id": x} for x in ids]) != h:
        return f"{run_rows}: its {len(ids)} rows do not give its sample_hash {h}"
    return ids, str(h)


def placebo_delta(db: str, n: int, path: Path, run_rows: Path, now_ms: int | None = None) -> int:
    """«Δ на 100»: protocol v2 placebo rows of the review run's sample only (by link_id), and the whole v2 window beside it.

    The sample is the one of the run (``run_rows`` = its ``<tag>_rows.json``); the sample rebuilt from the DB now must
    have the same hash, else the stage refuses (exit 2) and lists the difference: a sync that wrote or moved a
    ``closed_ts`` after the run must be named in the report, not silently change «Δ на 100»."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    got = run_sample(run_rows, n)
    if isinstance(got, str):
        print(f"refused: {got}")
        return 2
    ids, run_hash = got
    closed, _ = review_population(db, now)
    smp = s38r.sample(closed, n)
    db_hash = s38r.sample_hash(smp)
    if db_hash != run_hash:
        only_run, only_db = s38r.link_diff(ids, [str(r["link_id"]) for r in smp])
        print(
            f"refused: the sample changed since the run: run hash {run_hash} != DB hash {db_hash} (DB sample n {len(smp)}); "
            f"only in the run {only_run}; only in the DB now {only_db}"
        )
        return 2
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("protocol") != "v2":
        print(f"refused: {path} is not a protocol v2 rows.json")
        return 2
    rows = [r for r in data["rows"] if r.get("setup") == SETUP]
    kept, miss = s38r.filter_by_link(rows, ids)
    print(
        f"{SETUP} review placebo (protocol v2, K {vp.K_WIDE}, {data.get('signal_before')}); sample of {run_rows.name}, "
        f"hash {run_hash} (= DB now); sample rows in rows.json {len(kept)} / {n}; missing {miss[:10]}"
    )
    print(vp.line_v2(f"Δ на {n} (вибірка, за link_id)", vp.deltas(kept, vp.K_WIDE))[0])
    print(vp.line_v2(f"усе вікно v2 {SETUP}", vp.deltas(rows, vp.K_WIDE))[0])
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", choices=("smoke", "run", "placebo"), required=True)
    ap.add_argument("--db", default=dvb.DEFAULT_DB)
    ap.add_argument(
        "--cutoff", help="UTC YYYY-MM-DDTHH:MM; trades closed before it (required for run: the registered minute; smoke: this hour)"
    )
    ap.add_argument("--venue", default="bybit")
    ap.add_argument("--cache-dir", default=DEFAULT_CACHE)
    ap.add_argument("--out-tag", default="s38", help="output names <tag>.txt / <tag>_rows.json in the cache dir")
    ap.add_argument(
        "--setup", choices=sorted(SETUPS), default="S38", help="S38 (default); S39 / S40 / S3 / S14 / S16 against their passports"
    )
    ap.add_argument(
        "--seen-cutoff",
        action="append",
        help="UTC YYYY-MM-DDTHH:MM, the cutoff of an earlier comparison (repeat for several looks): closes split by them get own rows",
    )
    ap.add_argument(
        "--first-n",
        type=int,
        help=(
            f"S38 review (Q-20261112-1): the first N = {s38r.REVIEW_N} closed v5 trades without gold replace --cutoff "
            "(cutoff = N-th close + 1 ms); only the registered N is accepted"
        ),
    )
    ap.add_argument(
        "--placebo-rows",
        help=(
            "rows.json of verify_demo_vs_placebo.py protocol v2: stage placebo (needs --first-n); stage run: the Δ of the "
            "main row's shorts by link_id («один день сигналу — одна ставка»)"
        ),
    )
    ap.add_argument(
        "--run-rows",
        help="stage placebo: <tag>_rows.json of the review run (its link_id and sample_hash); default <cache-dir>/<out-tag>_rows.json",
    )
    ap.add_argument(
        "--s14-band-rows",
        default=S14_BAND_ROWS,
        help="--setup S14, stage run: band_1d_rows.json of verify_s14_1d_branch.py --stage band (passport R of the 1d band, A.3)",
    )
    a = ap.parse_args(argv)
    configure(a.setup)
    bounds = tuple(sorted(v12.parse_utc(x) for x in a.seen_cutoff or ()))
    seen_ms = bounds[-1] if bounds else None
    if a.stage == "placebo" and (a.first_n is None or not a.placebo_rows):
        ap.error("--stage placebo needs --first-n and --placebo-rows")
    if a.first_n is not None:
        if a.cutoff is not None:
            ap.error("--first-n replaces --cutoff: give one of them")
        if a.setup != "S38" or a.first_n != s38r.REVIEW_N:
            ap.error(f"--first-n is registered for --setup S38 only, with N = {s38r.REVIEW_N} (the bands are for n 100)")
        cache = Path(a.cache_dir).expanduser()
        if a.stage == "smoke":
            return smoke_first_n(a.db, a.first_n, bounds)
        if a.stage == "placebo":
            run_rows = Path(a.run_rows).expanduser() if a.run_rows else cache / f"{a.out_tag}_rows.json"
            return placebo_delta(a.db, a.first_n, Path(a.placebo_rows).expanduser(), run_rows)
        cache.mkdir(parents=True, exist_ok=True)
        return run_first_n(a.db, a.first_n, cache, a.venue, a.out_tag, bounds)
    if a.stage == "placebo":
        ap.error("--stage placebo needs --first-n")
    if a.cutoff is None:
        if a.stage == "run":
            ap.error("--stage run needs --cutoff (the minute written in the registration)")
        cutoff_ms = int(time.time() * 1000) // v12.HOUR_MS * v12.HOUR_MS
    else:
        cutoff_ms = int(datetime.strptime(a.cutoff, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC).timestamp() * 1000)
    cache = Path(a.cache_dir).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    if a.stage == "smoke":
        return smoke(a.db, cutoff_ms, cache, a.venue, seen_ms=seen_ms)
    # «один день сигналу — одна ставка» (09.12): with --placebo-rows the shorts of the main row get their v2 Δ by link_id
    pr = Path(a.placebo_rows).expanduser() if a.placebo_rows else None
    sb = Path(a.s14_band_rows).expanduser()
    if len(bounds) > 1:
        return run(a.db, cutoff_ms, cache, a.venue, a.out_tag, seen_ms=seen_ms, seen_bounds=bounds, placebo_rows=pr, s14_band=sb)
    return run(a.db, cutoff_ms, cache, a.venue, a.out_tag, seen_ms=seen_ms, placebo_rows=pr, s14_band=sb)


def run(  # noqa: PLR0912, PLR0915 - one linear report
    db: str,
    cutoff_ms: int,
    cache: Path,
    venue: str,
    tag: str = "s38",
    now_ms: int | None = None,
    seen_ms: int | None = None,
    seen_bounds: tuple[int, ...] | None = None,
    review_n: int | None = None,
    review_hash: str | None = None,
    placebo_rows: Path | None = None,
    s14_band: Path | None = None,
) -> int:
    """The registered comparison: prints the report and writes ``<tag>.txt`` and ``<tag>_rows.json`` to ``cache``.

    ``--setup S14`` adds the rows A.1-A.4 of the 09.12 registration (``s14_branch_lines``); ``s14_band`` is the
    ``band_1d_rows.json`` of ``verify_s14_1d_branch.py --stage band`` (passport R of the 1d band).

    ``review_n`` (the S38 review, ``run_first_n``): the sample is the first ``review_n`` v5 trades without gold closed
    before the cutoff (``s38_demo_review.sample``); it must have the hash ``review_hash`` of the selection that set the
    cutoff, else the run refuses (exit 2, no R). ``seen_bounds`` with two or more looks splits each group by them."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    g = at_cutoff(v12.load_s12(db, cutoff_ms, SETUP), cutoff_ms)  # open / other as at the cutoff: the counts repeat
    closed = classify(g["closed"], cutoff_ms)
    review: dict[str, Any] | None = None
    in_review = review_n is not None
    if review_n is not None:
        smp = s38r.sample(closed, review_n)
        if len(smp) < review_n or (review_hash is not None and s38r.sample_hash(smp) != review_hash):
            print(f"refused: the sample at the cutoff ({len(smp)}, hash {s38r.sample_hash(smp)}) differs from the selection {review_hash}")
            return 2
        ids = {str(r["link_id"]) for r in smp}
        gold = s38r.gold_rows(closed, cutoff_ms)
        gids = {str(r["link_id"]) for r in gold}
        review = {
            "sample": smp,
            "gold": gold,
            "outside": [r for r in closed if str(r["link_id"]) not in ids | gids],
            "ties": s38r.ties_at(closed, int(smp[review_n - 1]["closed_ts"])),
        }
        closed = [dict(r) for r in smp]
    missed = classify(g["missed"], cutoff_ms)
    opened = classify(g["open"], cutoff_ms)
    orph = classify(g["orphaned"], cutoff_ms)
    reps, b = replay_rows(closed, venue, cache, now)
    rows: list[dict[str, Any]] = []
    for r, rp in zip(closed, reps, strict=True):
        keys = ("link_id", "ver", "ver_src", "passport", "entry_kind", "exit_reason", "opened_ts", "closed_ts")
        d = {**rp.as_dict(), **{k: r.get(k) for k in keys}}
        d.update(audit.exec_costs(r))
        rows.append(d)
    stat, fmt = v12.stat, v12.fmt
    raw = {str(r["link_id"]): r for r in closed}
    signals = v12.load_signals(db, cutoff_ms)  # planned levels known by the cutoff (audit 22.12 rows, descriptive)
    L: list[str] = []
    p = L.append
    p(
        f"# {SETUP}: демо проти паспорта; cutoff {datetime.fromtimestamp(cutoff_ms / 1000, UTC):%Y-%m-%d %H:%M} UTC; "
        f"повтор {datetime.fromtimestamp(now / 1000, UTC):%Y-%m-%d %H:%M} UTC, venue {venue}"
    )
    p(
        f"закритих {len(rows)}; версії {sorted(Counter((r['ver'], r['ver_src']) for r in rows).items())}; missed {len(missed)}; "
        f"open {len(opened)}; orphaned {len(orph)}; other {len(g['other'])}"
    )
    p(f"сигнальні дні: {len({cmn.ymd_ms(int(r['signal_ts'])) for r in rows})}; монет {len({r['symbol'] for r in rows})}")
    p(f"паспорт: {PASSPORT.source} ({PASSPORT.entry})")
    p(ref_band_line())
    p("")
    if review is not None and review_n is not None:
        L.extend(review_lines(rows, review, review_n))
        p("")
    p(f"## Пункт 6: R демо (од. демо, на ризик угоди, не на капітал) проти паспорта {SETUP}")
    groups: dict[str, Any] = {}
    for ver, src in sorted({(r["ver"], r["ver_src"]) for r in rows}):
        groups[ver_name(ver, src)] = lambda r, ver=ver, src=src: r["ver"] == ver and r["ver_src"] == src
    for ver in sorted({r["ver"] for r in rows}):
        if len({r["ver_src"] for r in rows if r["ver"] == ver}) > 1:
            groups[f"{ver} разом (тег + без тегу)"] = lambda r, ver=ver: r["ver"] == ver
    all_name = f"усі {len(rows)}"
    groups[all_name] = lambda r: True
    shown: dict[str, Any] = dict(groups)
    if seen_bounds is not None and len(seen_bounds) > 1:
        # several earlier looks: each group split by them (seen at the first, seen at a later one, new), descriptive
        labels = s38r.segment_labels(bounds_txt(seen_bounds))
        for name, f in groups.items():
            for i, lab in enumerate(labels):
                shown[f"{name}: закриті {lab}"] = lambda r, f=f, i=i: f(r) and s38r.segment(int(r.get("closed_ts") or 0), seen_bounds) == i
    elif seen_ms is not None:
        # a repeat comparison: the trades the earlier one saw (closed before --seen-cutoff) and the new ones, descriptive
        seen = f"{datetime.fromtimestamp(seen_ms / 1000, UTC):%Y-%m-%d %H:%M}"
        for name, f in groups.items():
            shown[f"{name}: нові (закриті ≥ {seen})"] = lambda r, f=f: f(r) and is_new(r, seen_ms)
            shown[f"{name}: бачені (закриті < {seen})"] = lambda r, f=f: f(r) and not is_new(r, seen_ms)
    for name, f in shown.items():
        sub = [r for r in rows if f(r)]
        s = stat(sub, "r_demo")
        p(f"- {name:<36} {fmt(s)}")
        pk = {r["passport"] for r in sub}
        if pk == {SETUP} and s.get("n"):
            L.extend(passport_lines(s, in_review))
        elif s.get("n"):
            p(f"    паспорта для версій {sorted(str(x) for x in pk - {SETUP})} тут немає: з паспортом {SETUP} не звіряю")
        if name == all_name:  # registered 09.12 (IDEA-20261030-demo-setups-depth): under the main row only
            if SETUP == "S14":  # A.1: the CI above is the daily one; the lower bound is read off the wider of the two
                p(
                    "    CI тут — кластер «день сигналу»; нижня межа для вердикту — за ширшим з CI день / свічка (розділ «S14: гілка 1d», A.1)"
                )
            if OVERLAP_CI:  # S16 (registration 01.01.2027): n_c next to N, CI by overlap cluster next to the daily one
                L.append(overlap_ci_line(sub, g["closed"] + g["open"], cutoff_ms)[0])
            L.extend(v12.signal_day_lines(sub, placebo_rows))
            L.extend(v12.plan_stop_lines(sub, raw, signals, cutoff_ms))  # audit 22.12: next to every mean demo R
    # orphaned (filled, no close found on the venue): not in the sample; scenario «each closed at the initial stop, −1R»,
    # as in docs/changes/2026-11-12-checkpoint-orphan-stop-scenario.md, descriptive only
    for name, f in groups.items():
        oo = [dict(r, r_demo=-1.0) for r in orph if f(r)]
        if not oo:
            p(f"- orphaned {name}: 0")
            continue
        s2 = stat([r for r in rows if f(r)] + oo, "r_demo")
        tail = ""
        if {r["passport"] for r in oo} == {SETUP} and s2.get("n"):
            tail = band_tail(s2, in_review) or f"; n < {BAND_N}: смуга паспорта не застосовна"
        p(f"- orphaned {name}: {len(oo)}; сценарій «закрито за стопом, −1R» (описово): {fmt(s2)}{tail}")
    # closed-only samples lean to fast exits while trades are open at the cutoff: the fully resolved cohort, descriptive
    coh, first = resolved_cohort([r for r in rows if r["passport"] == SETUP], [r for r in opened + orph if r["passport"] == SETUP])
    since = (
        "відкритих / orphaned на cutoff немає" if first is None else f"сигнал < {datetime.fromtimestamp(first / 1000, UTC):%Y-%m-%d %H:%M}"
    )
    p(f"- розв'язана когорта ({since}; описово, без вердикту) {fmt(stat(coh, 'r_demo'))}")
    if SETUP == "S14":  # registration 09.12, A.1-A.4: over the main row «усі N»
        L.extend(s14_branch_lines(rows, s14_band))
    p("")
    s38 = [r for r in rows if r["passport"] == SETUP]  # the name stays from the S38-only version: trades with this passport
    p(f"## Оборот монети в день входу (денна свічка Bybit, UTC), угоди з паспортом {SETUP}")
    for k, label in (("ge5m", "≥ $5M"), ("1to5m", "$1–5M"), ("lt1m", "< $1M"), ("unknown", "невідомий")):
        s = stat([r for r in s38 if r.get("turnover_group") == k], "r_demo")
        p(f"- оборот {label:<10} {fmt(s)}")
        if k in TURNOVER_REF:
            p(f"    {TURNOVER_REF[k]}")
    # "без $1–5M" = every S38 trade outside the $1-5M group: ge5m + lt1m + unknown turnover (no Bybit daily candle)
    no15 = stat([r for r in s38 if r.get("turnover_group") != "1to5m"], "r_demo")
    p(f"- без $1–5M (= ≥ $5M + < $1M + невідомий; описово)  {fmt(no15)}")
    if no15.get("n"):
        L.extend(passport_lines(no15, in_review))
    m15, m5 = (
        stat([r for r in s38 if r.get("turnover_group") == "1to5m"], "r_demo"),
        stat([r for r in s38 if r.get("turnover_group") == "ge5m"], "r_demo"),
    )
    if m15.get("n") and m5.get("n"):
        p(f"- різниця середніх $1–5M − ≥ $5M (точково, описово): {m15['mean'] - m5['mean']:+.3f}")
    cr = [r for r in s38 if r.get("r_demo") is not None]
    d, ci = audit.contrast_ci(
        [float(r["r_demo"]) for r in cr],
        [r.get("turnover_group") == "1to5m" for r in cr],
        [cmn.ymd_ms(int(r["signal_ts"])) for r in cr],
        n_boot=v12.N_BOOT,
        seed=v12.SEED,
    )
    cis = f"[{ci[0]:+.3f}; {ci[1]:+.3f}]" if ci else "[—]"
    p(f"- контраст $1–5M − без $1–5M, CI кластерами за днем сигналу: {d:+.3f} {cis}")
    p("")
    p(f"## Стійкість і розбивки (описово; R демо, угоди з паспортом {SETUP})")
    top = sorted(s38, key=lambda r: r["r_demo"] or 0.0, reverse=True)
    for k in (3, 5):
        p(f"- без топ-{k}: {fmt(stat(top[k:], 'r_demo'))}")
    for k in ("maker", "taker"):
        p(f"- вхід {k:<6} {fmt(stat([r for r in s38 if r.get('entry_kind') == k], 'r_demo'))}")
    p(f"- угод на монету: {sorted(Counter(Counter(r['symbol'] for r in s38).values()).items())} (к-сть угод: монет)")
    if SPLITS:
        # the 30.10 S3 rows: timeframe, side, timeframe x side, break-even rule (descriptive; n < 10 is unmeasurable)
        split_groups: dict[str, Any] = {}
        for tf in sorted({r["timeframe"] for r in s38}):
            split_groups[tf] = lambda r, tf=tf: r["timeframe"] == tf
        for sd in sorted({r["side"] for r in s38}):
            split_groups[sd] = lambda r, sd=sd: r["side"] == sd
        for tf, sd in sorted({(r["timeframe"], r["side"]) for r in s38}):
            split_groups[f"{tf} {sd}"] = lambda r, tf=tf, sd=sd: r["timeframe"] == tf and r["side"] == sd
        for be in sorted({str(r.get("be_rule")) for r in s38}):
            split_groups[f"беззбиток {be}"] = lambda r, be=be: str(r.get("be_rule")) == be
        for name, f in split_groups.items():
            sub = [r for r in s38 if f(r)]
            p(f"- {name:<14} {fmt(stat(sub, 'r_demo'))}")
            if seen_ms is not None:
                p(f"    нові {fmt(stat([r for r in sub if is_new(r, seen_ms)], 'r_demo'))}")
    pb = per_bar(rows + opened + orph)
    p(f"- входів на 4h-свічку сигналу (закриті + відкриті + orphaned): {sorted(pb.items())}; {cap_text(pb)}")
    p("")
    p(f"## Пункт 9: демо проти бектесту по угодах (угоди з паспортом {SETUP})")
    p(f"вердикти повтору: {sorted(Counter((r['ver'], r['verdict']) for r in rows).items())}")
    p(f"причини розбіжностей: {dict(Counter(x for r in s38 for x in r.get('reasons') or []))}")
    p(f"вхід демо проти закриття свічки (entry_edge_r, + = демо краще) {fmt(stat(s38, 'entry_edge_r'))}")
    p(f"  з них план (plan_edge_r)                                    {fmt(stat(s38, 'plan_edge_r'))}")
    ex = [
        dict(r, exec_r=r["entry_edge_r"] - r["plan_edge_r"])
        for r in s38
        if r.get("entry_edge_r") is not None and r.get("plan_edge_r") is not None
    ]
    p(f"  виконання (entry − plan)                                    {fmt(stat(ex, 'exec_r'))}")
    for k in ("maker", "taker"):
        p(
            f"    виконання, вхід {k:<5}                                    {fmt(stat([r for r in ex if r.get('entry_kind') == k], 'exec_r'))}"
        )
    dmax = lambda key, rs: max((abs(r[key]) for r in rs if r.get(key) is not None), default=float("nan"))  # noqa: E731
    p(f"|Δ стопу| R макс {dmax('stop_diff_r', s38):.3f}; |Δ цілі| R макс {dmax('target_diff_r', s38):.3f}")
    p(f"r_diff (демо − бектест B, од. бектесту) {fmt(stat(s38, 'r_diff'))}")
    p(f"R бектесту B на тих самих угодах {fmt(stat(s38, 'r_bt'))}; Bx {fmt(stat(s38, 'r_bt_fast'))}")
    p(f"R бектесту від заповнення демо {fmt(stat(s38, 'r_bt_fill'))}")
    p(f"виходи демо / бектест: {sorted(Counter((str(r.get('demo_exit')), str(r.get('bt_exit'))) for r in s38).items())}")
    p(f"комісії демо, R {fmt(stat(s38, 'fee_demo_r'))}")
    p(f"комісії моделі бектесту, R {fmt(stat(s38, 'fee_model_r'))}; з фактичним видом входу {fmt(stat(s38, 'fee_entry_kind_r'))}")
    p(f"модель − демо (+ = демо заплатило менше) {fmt(stat(s38, 'fee_diff_r'))}")
    for k in ("stop", "breakeven", "target"):
        sub = [r for r in s38 if r.get("exit_reason") == k]
        p(f"проковзування виходу {k:<9} демо {fmt(stat(sub, 'exit_slip_r'))}")
        p(f"      модель {fmt(stat(sub, 'model_slip_r'))}; демо − модель {fmt(stat(sub, 'slip_diff_r'))}")
    if seen_ms is not None:
        nw = [r for r in s38 if is_new(r, seen_ms)]
        p(f"лише нові угоди (закриті ≥ {datetime.fromtimestamp(seen_ms / 1000, UTC):%Y-%m-%d %H:%M}), описово:")
        p(f"  вердикти повтору {sorted(Counter(r['verdict'] for r in nw).items())}")
        p(f"  entry_edge_r {fmt(stat(nw, 'entry_edge_r'))}")
        p(f"  виконання (entry − plan) {fmt(stat([r for r in ex if is_new(r, seen_ms)], 'exec_r'))}")
        p(f"  r_diff {fmt(stat(nw, 'r_diff'))}")
        p(f"  комісії модель − демо {fmt(stat(nw, 'fee_diff_r'))}")
        p(f"  проковзування виходу демо − модель (усі виходи) {fmt(stat(nw, 'slip_diff_r'))}")
        p(f"  виходи демо / бектест: {sorted(Counter((str(r.get('demo_exit')), str(r.get('bt_exit'))) for r in nw).items())}")
    p("")
    p("## Незаповнені входи (status missed) за версією; заповнено = закриті + відкриті + orphaned")
    for ver in sorted({r["ver"] for r in rows + opened + orph + missed}):
        nf = sum(r["ver"] == ver for r in rows + opened + orph)
        nm = sum(r["ver"] == ver for r in missed)
        share = f"{nf / (nf + nm):.0%}" if nf + nm else "—"
        p(f"- {ver}: заповнено {nf}, не заповнено {nm}, частка заповнення {share} (бектест вважає вхід завжди заповненим)")
    trades, aud, plans, ne_err = dvb.load_not_executed(db)
    trades = [t for t in trades if int(t.get("signal_ts") or 0) < cutoff_ms]
    aud = [x for x in aud if int(x.get("ts") or 0) < cutoff_ms]
    # shadow plans as of the cutoff, not the run time: a plan resolved after the cutoff counts as open, so a repeat repeats
    srows = [x for x in demo_shadow.match_rows(trades, aud, plans, now_ms=cutoff_ms) if x.setup == SETUP and x.decided_ts < cutoff_ms]
    p(
        f"## Невиконані сигнали {SETUP} проти тіньових планів на cutoff (R без беззбитку, од. демо; t-CI з demo_shadow)"
        f"{' — ' + ne_err if ne_err else ''}"
    )
    if srows:
        sm = demo_shadow.summary(srows, now_ms=cutoff_ms)
        for gname, s in sm["groups"].items():
            ci = f"[{s['ci95_r'][0]:+.2f}; {s['ci95_r'][1]:+.2f}]" if s.get("ci95_r") else "[—]"
            mr = f"{s['mean_r']:+.3f}" if s.get("mean_r") is not None else "—"
            p(f"- {gname}: n {s['n']}, з R {s['n_r']}, відкрито {s['open']}, без плану {s['no_plan']}, середній {mr} {ci}")
            for rr in s.get("reasons", [])[:5]:
                mr2 = f"{rr['mean_r']:+.2f}" if rr.get("mean_r") is not None else "—"
                p(f"    · {rr['reason'][:60]}: n {rr['n']}, з R {rr['n_r']}, середній {mr2}")
    else:
        p("рядків немає")
    p("")
    p("## По угодах")
    p("дата | монета | версія | вхід | вихід демо/бт | R демо | R бт B | край входу R | комісії модель−демо R | вердикт | оборот")
    f2 = lambda x: "—" if x is None else f"{x:+.2f}"  # noqa: E731
    for r in rows:
        p(
            f"{cmn.ymd_ms(int(r['signal_ts']))} | {r['symbol'].split('/')[0]} | {ver_name(r['ver'], r['ver_src'])} | {r.get('entry_kind')} | "
            f"{r.get('demo_exit')}/{r.get('bt_exit')} | {f2(r.get('r_demo'))} | {f2(r.get('r_bt'))} | {f2(r.get('entry_edge_r'))} | "
            f"{f2(r.get('fee_diff_r'))} | {r.get('verdict')} {','.join(r.get('reasons') or [])} | {r.get('turnover_group')}"
        )
    p("")
    p(f"відкриті (не входять): {[(x['symbol'].split('/')[0], cmn.ymd_ms(int(x['signal_ts'])), x['ver']) for x in opened]}")
    p(f"orphaned (не входять, лише сценарій −1R): {[(x['symbol'].split('/')[0], cmn.ymd_ms(int(x['signal_ts'])), x['ver']) for x in orph]}")
    if BAR_CAP is not None:
        p(
            f"не змодельовано: ліміт демо {BAR_CAP} входи {SETUP} на 4h-свічку (паспорт його моделює, {PASSPORT_DOC} рядки 5 і 11; повтор "
            "по угодах бере кожну угоду окремо і не бачить, які сигнали відкинув ліміт чи денні слоти)"
        )
    else:
        p(f"не змодельовано: денні слоти демо (повтор по угодах бере кожну угоду {SETUP} окремо)")
    p(UNIVERSE)
    p(f"missing: {[f'{m.field}: {m.reason}' for m in b.missing[:10]]}; warnings {b.warnings[:5]}")
    p(f"seed {v12.SEED}; бутстреп {v12.N_BOOT} кластерами за днем сигналу; peak RSS {cmn.rss_mb():.0f} MB")
    text = "\n".join(L) + "\n"
    print(text, end="")
    (cache / f"{tag}.txt").write_text(text, encoding="utf-8")
    (cache / f"{tag}_rows.json").write_text(
        json.dumps(
            {
                "generated_ms": now,
                "cutoff_ms": cutoff_ms,
                "review_n": review_n,
                "sample_hash": s38r.sample_hash(review["sample"]) if review else None,
                "rows": rows,
            },
            default=str,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
