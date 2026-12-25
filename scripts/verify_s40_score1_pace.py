#!/usr/bin/env python3
"""S40 «score >= 1» and S28 30th closed trade (IDEA-20261030-demo-setups-depth, item «S28 і S40 — перерахунок темпу
вибірки на 22.12 і рядки CHECKPOINT»; registration «Попередня реєстрація: S40 „бал ≥ 1“ …», 25.12). Accounting only:
the demo's decisions on S40 signals by score and reason (B1), the S40 pace under a score floor of 1 (B2), the passport
pace (B3) and the passport R band (B4) for score >= 1 next to the demo's score >= 2, and the S28 date of the 30th
closed trade (B5). No verdict and no change of the demo's threshold (that is ``execution/`` + ADR 0007, owner only).

    uv run python scripts/verify_s40_score1_pace.py --stage smoke   # row counts, score values, known passport counts; no R
    uv run python scripts/verify_s40_score1_pace.py --stage run     # tables B1-B5 (also <out-dir>/run-<minute>.txt)

No network: the passport cache ``setup_passport/S40`` and the turnover lists (filled earlier through the runtime
providers by ``verify_setup_passport.py``) and the demo DB read-only (``mode=ro``).
"""

from __future__ import annotations

import argparse
import math
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verify_course_s14_ema as s1  # noqa: E402
import verify_s40_s28_s17_sample_pace as base  # noqa: E402
import verify_setup_passport as vsp  # noqa: E402
from common_helpers import rss_mb  # noqa: E402

from tradedesk.analytics import sample_pace as pace  # noqa: E402
from tradedesk.analytics import setup_passport as sp  # noqa: E402

SINCE_B1 = s1.ms("2026-12-01T00:00")
NS = (30, 50, 100)
REF_MAIN_TRADES, REF_OOS_N = 242, 888  # known numbers: 18.11 pace report (main window), passport S40 OOS n
emit = base.emit


def load_passport(a: argparse.Namespace, qv: dict[str, Any]) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """S40 passport rows (4h) and the demo mask without the score floor (period, R:R, stop, turnover, prev-day top-250)."""
    c = base.CONF["S40"]
    T = vsp.load_rows(a.passport_root / "S40")
    keep = np.isin(T["tf"], list(c["tfs"]))
    T = {k: v[keep] for k, v in T.items()}
    turn = np.nan_to_num(T["turn"], nan=-1.0)
    m = (T["t_in"] >= vsp.PASSPORT_MS) & (T["rr"] >= vsp.MIN_RR) & (T["stop_pct"] <= vsp.MAX_STOP) & (turn >= c["floor"])
    return T, m & vsp.in_prev_day_top(T, vsp.top_n_days(qv, c["top"]))


def selections(T: dict[str, np.ndarray], m: np.ndarray) -> dict[str, np.ndarray]:
    s = T["score"]
    p1 = vsp.chain(T, m & (s >= 1))
    return {"ref (бал ≥ 2)": vsp.chain(T, m & (s >= 2)), "P1 (бал ≥ 1)": p1, "E1 (бал 1 у P1)": p1 & (s == 1)}


def pace_table(T: dict[str, np.ndarray], m: np.ndarray) -> dict[str, float]:
    """B3: the pace table of part A for score >= 2 and >= 1; returns the main-window weekly rate per floor."""
    emit("\n## B3. S40: паспорт під відбором демо (4h, топ-250, ≥ $1M, R:R ≥ 1.5, стоп ≤ 10 %), бал ≥ 2 проти бал ≥ 1")
    emit("| бал | вікно | кандидати | пройшли відбір | частка | угоди (ланцюг) | угод / тиждень | 95 % CI (t за тижнями) | тижнів з 0 |")
    emit("|---|---|---|---|---|---|---|---|---|")
    main: dict[str, float] = {}
    for k in (2, 1):
        f = m & (T["score"] >= k)
        ch = vsp.chain(T, f)
        for label, start, n_w in base.WINDOWS:
            inw = (T["t_in"] >= start) & (T["t_in"] < start + n_w * base.W)
            n_c, n_f, n_ch = int(inw.sum()), int((inw & f).sum()), int((inw & ch).sum())
            counts = pace.weekly_counts(T["t_in"][inw & ch].tolist(), start, n_w)
            r = pace.weekly_rate(counts)
            zero = sum(1 for x in counts if x == 0)
            emit(
                f"| ≥ {k} | {label} | {n_c} | {n_f} | {n_f / n_c:.3f} | {n_ch} | {base.fnum(r['mean'])} | "
                f"[{base.fnum(r['lo'])}; {base.fnum(r['hi'])}] | {zero} / {n_w} |"
            )
            if label == base.WINDOWS[0][0]:
                main[f"≥ {k}"] = float(r["mean"])
                if k == 2:
                    emit(f"| контроль | основне: угод {n_ch} (18.11: {REF_MAIN_TRADES}) | | | | | | | |")
    return main


def band_table(T: dict[str, np.ndarray], S: dict[str, np.ndarray]) -> None:
    """B4: OOS passport R band (rule B, fees in, per trade risk) and descriptive E[R] per selection."""
    oos = T["t_in"] >= vsp.OOS_MS
    emit("\n## B4. S40: смуга середнього R паспорта (OOS ≥ 2025-03-01, правило B, з комісіями, на ризик угоди)")
    emit("| відбір | період | угод | E[R] | 95 % CI (тижні) |")
    emit("|---|---|---|---|---|")
    for name, sel in S.items():
        for lab, per in (("OOS", oos), ("2021+", np.ones_like(oos)), ("IS", ~oos)):
            r = vsp.ci(T, sel & per)
            emit(f"| {name} | {lab} | {int(r['n'])} | {r['m']:+.3f} | [{r['lo']:+.3f}; {r['hi']:+.3f}] |")
    emit("\n| відбір | n | i.i.d. p5 / p50 / p95 | ковзна p5 / p50 / p95 (вікон) | смуга рішення |")
    emit("|---|---|---|---|---|")
    for name, sel in S.items():
        idx = np.flatnonzero(sel & oos)
        idx = idx[np.argsort(T["t_in"][idx], kind="stable")]
        v = T["B"][idx]
        v = v[np.isfinite(v)]
        for n in NS:
            b = sp.r_band(v, n, reps=vsp.N_BOOT, seed=vsp.SEED)
            lo, hi = min(b["iid_p5"], b["roll_p5"]), max(b["iid_p95"], b["roll_p95"])
            emit(
                f"| {name} (OOS n {v.size}) | {n} | {b['iid_p5']:+.3f} / {b['iid_p50']:+.3f} / {b['iid_p95']:+.3f} | "
                f"{b['roll_p5']:+.3f} / {b['roll_p50']:+.3f} / {b['roll_p95']:+.3f} ({int(b['windows'])}) | {lo:+.3f} … {hi:+.3f} |"
            )
    p1 = S["P1 (бал ≥ 1)"] & oos
    ref = S["ref (бал ≥ 2)"] & oos
    emit(f"частка угод балу 1 у P1 (OOS): {(p1 & (T['score'] == 1)).sum() / max(1, p1.sum()):.1%}")
    emit(
        f"угоди ref, витіснені ланцюгом P1 (монета зайнята угодою балу 1), OOS: {int((ref & ~S['P1 (бал ≥ 1)']).sum())} з {int(ref.sum())}"
    )
    emit(
        f"контроль: ref OOS n {int(ref.sum())} (паспорт {REF_OOS_N}); смуга n 30 CHECKPOINT: i.i.d. −0.338 … +0.388, ковзна −0.898 … +1.492"
    )


def decisions(audit: list[dict[str, Any]], since: int, now: int, label: str) -> dict[str, int]:
    """B1: decisions of the signals first seen in [since, now) by category and by score."""
    sd = pace.score_decisions(audit, since, now)
    n_rows = sum(1 for r in audit if r["kind"] == "signal" and since <= r["ts"] < now)
    cnt = Counter(v["decision"] for v in sd.values())
    emit(f"\n## B1. S40: рішення демо щодо сигналів, {label} (унікальні link_id {len(sd)}; рядків `signal` {n_rows})")
    emit("| рішення | n | частка |")
    emit("|---|---|---|")
    for cat, k in cnt.most_common():
        emit(f"| {base.CAT_UA.get(cat, cat)} | {k} | {k / max(1, len(sd)):.2f} |")
    scores = sorted({v["score"] for v in sd.values() if v["score"] is not None})
    cats = [c for c, _ in cnt.most_common()]
    emit("\n| бал \\ рішення | " + " | ".join(base.CAT_UA.get(c, c) for c in cats) + " | усього |")
    emit("|---|" + "---|" * (len(cats) + 1))
    for s in [*scores, None]:
        row = [sum(1 for v in sd.values() if v["score"] == s and v["decision"] == c) for c in cats]
        if sum(row):
            emit(f"| {'невідомо (вхід / без рядка рішення)' if s is None else s} | " + " | ".join(map(str, row)) + f" | {sum(row)} |")
    s1_only = sum(1 for v in sd.values() if v["score"] == 1 and v["score_only"])
    entered = cnt.get("entered", 0)
    emit(f"**бал рівно 1, структурні перевірки пройдено (відмова лише за балом): {s1_only}**; входів: {entered}")
    return {"score1_only": s1_only, "entered": entered, "n": len(sd)}


def projection_rows(rates: dict[str, float], have: int, today: datetime) -> None:
    emit(f"| оцінка | подій / тиждень | днів до 30 | дата 30 | P(≥ {base.TARGET - have}) до 31.03.2027 |")
    emit("|---|---|---|---|---|")
    days_dl = (base.DEADLINE - today).total_seconds() / 86400
    for k, lam in rates.items():
        d = pace.days_to_reach(base.TARGET, have, lam)
        date = "ніколи" if math.isinf(d) else f"{today + timedelta(days=d):%Y-%m-%d}"
        emit(f"| {k} | {lam * 7:.2f} | {base.fnum(d, '{:.0f}')} | {date} | {pace.prob_reach(base.TARGET - have, lam, days_dl):.3f} |")


def s40_pace(
    trades: list[dict[str, Any]], audit: list[dict[str, Any]], b1_all: dict[str, int], main: dict[str, float], now: int, today: datetime
) -> None:
    """B2: the S40 demo pace under a score floor of 1, two descriptive estimates."""
    first = base.demo_start(audit)
    days = (now - first) / pace.DAY_MS
    sent = {r["link_id"]: r["ts"] for r in sorted(audit, key=lambda r: -r["ts"]) if r["kind"] == "sent"}
    closed = base.demo_events(trades, sent, 0, now)["closed"]
    k_up = b1_all["entered"] + b1_all["score1_only"]
    lo, hi = pace.poisson_ci(k_up)
    ratio = main["≥ 1"] / main["≥ 2"] if main["≥ 2"] else math.nan
    emit(
        f"\n## B2. S40: темп за порогу 1 (описово), від {datetime.fromtimestamp(first / 1000, UTC):%Y-%m-%d}, {days:.1f} дня, закритих {closed}"
    )
    emit(
        f"(i) верхня межа: входи {b1_all['entered']} + бал 1 без інших відмов {b1_all['score1_only']} = {k_up} → "
        f"{k_up / days * 7:.2f} / тиждень, точний 95 % CI [{lo / days * 7:.2f}; {hi / days * 7:.2f}] (ігнорує ємність і час утримання)"
    )
    emit(
        f"(ii) темп закритих демо {closed / days * 7:.2f} / тиждень × паспорт бал ≥ 1 / бал ≥ 2 = {ratio:.2f} → {closed / days * 7 * ratio:.2f} / тиждень"
    )
    projection_rows(
        {
            "(i) верхня межа, точка": k_up / days,
            "(i) верхня межа, верхня 95 %": hi / days,
            "(ii) масштаб паспорта": closed / days * ratio,
            "довідково: бал ≥ 2, точка (частина A)": closed / days,
        },
        closed,
        today,
    )


def s28_closed(db: str, now: int, today: datetime) -> None:
    """B5: the S28 date of the 30th closed (not filled) trade."""
    trades, _ = base.demo_rows(db, "S28")
    closed = [t for t in trades if t["status"] == "closed" and (base.ms_of(t["closed_ts"]) or 0) < now]
    since = [t for t in closed if base.ms_of(t["closed_ts"]) >= base.S28_SCORE1_MS]
    days = (now - base.S28_SCORE1_MS) / pace.DAY_MS
    lo, hi = pace.poisson_ci(len(since))
    holds = [(base.ms_of(t["closed_ts"]) - base.ms_of(t["opened_ts"])) / pace.DAY_MS for t in closed if t["opened_ts"]]
    emit(f"\n## B5. S28: 30-та закрита угода; закритих усього {len(closed)}, з 10.11 {len(since)} за {days:.1f} дня")
    emit(
        f"темп {len(since) / days * 7:.2f} / тиждень, точний 95 % CI [{lo / days * 7:.2f}; {hi / days * 7:.2f}]; медіана днів відкриття → закриття {statistics.median(holds):.1f} (n {len(holds)})"
    )
    projection_rows({"(а) точка": len(since) / days, "(б) верхня 95 %": hi / days}, len(closed), today)


def smoke(a: argparse.Namespace, qv: dict[str, Any], now: int) -> None:
    T, m = load_passport(a, qv)
    vals, cnt = np.unique(T["score"][m], return_counts=True)
    emit(
        f"S40 паспорт: рядків 4h {T['t_in'].size}; значення балу в масці відбору (до ланцюга): {dict(zip(vals.tolist(), cnt.tolist(), strict=True))}"
    )
    S = selections(T, m)
    oos = T["t_in"] >= vsp.OOS_MS
    for name, sel in S.items():
        emit(f"{name}: угод 2021+ {int(sel.sum())}, OOS {int((sel & oos).sum())}")
    emit(f"контроль: ref OOS {int((S['ref (бал ≥ 2)'] & oos).sum())} (паспорт {REF_OOS_N})")
    trades, audit = base.demo_rows(a.db, "S40")
    kinds = Counter(r["kind"] for r in audit)
    dec_rows = [r for r in audit if r["kind"] in ("refused", "skipped")]
    with_score = sum(1 for r in dec_rows if "score" in (r["payload"] or {}))
    emit(
        f"S40 демо: рядків demo_trade {len(trades)}; exec_audit за видом {dict(kinds)}; рядків рішення з полем score {with_score} з {len(dec_rows)}"
    )
    t28, _ = base.demo_rows(a.db, "S28")
    emit(f"S28 демо: рядків demo_trade {len(t28)}; статуси {sorted({str(t['status']) for t in t28})}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=("smoke", "run"), required=True)
    ap.add_argument("--passport-root", type=Path, default=Path.home() / ".cache/tradedesk-agents/setup_passport")
    ap.add_argument("--s1-cache", type=Path, default=Path.home() / ".cache/tradedesk-agents/course_s14_ema")
    ap.add_argument("--data-dir", type=Path, default=Path.home() / ".cache/tradedesk-agents/funding_crowding")
    ap.add_argument("--out-dir", type=Path, default=Path.home() / ".cache/tradedesk-agents/s40-score1-pace")
    ap.add_argument("--db", default=base.DEFAULT_DB)
    ap.add_argument("--now-ms", type=int, help="as-of clock, unix ms (default: now)")
    a = ap.parse_args()
    t0 = time.time()
    now = a.now_ms or int(time.time() * 1000)
    today = datetime.fromtimestamp(now / 1000, UTC)
    a.out_dir.mkdir(parents=True, exist_ok=True)
    emit(f"verify_s40_score1_pace --stage {a.stage}; as-of {today:%Y-%m-%d %H:%M} UTC (now_ms {now})")
    qv = s1.daily_qv(a.s1_cache, a.data_dir, s1.eligible_syms(a.data_dir))
    emit(f"обороти: {len(qv)} монет; {time.time() - t0:.1f} с; rss {rss_mb():.0f} MB")
    if a.stage == "smoke":
        smoke(a, qv, now)
        emit(f"smoke: дані читаються; чисел результату не друкую; {time.time() - t0:.1f} с; peak rss {rss_mb():.0f} MB")
        (a.out_dir / "smoke.txt").write_text("\n".join(base.LINES) + "\n")
        return 0
    trades, audit = base.demo_rows(a.db, "S40")
    decisions(audit, SINCE_B1, now, "з 2026-12-01")
    b1_all = decisions(audit, 0, now, "за весь час на демо")
    T, m = load_passport(a, qv)
    main_rates = pace_table(T, m)
    s40_pace(trades, audit, b1_all, main_rates, now, today)
    band_table(T, selections(T, m))
    del T, m
    s28_closed(a.db, now, today)
    emit(f"\n{time.time() - t0:.1f} с; peak rss {rss_mb():.0f} MB")
    (a.out_dir / f"run-{today:%Y%m%dT%H%M}.txt").write_text("\n".join(base.LINES) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
