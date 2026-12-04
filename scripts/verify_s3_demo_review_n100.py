"""S3 on its first 100 closed demo trades: the one-off review of Q-20261030-3 (IDEA-20261030-demo-setups-depth, item
6; the registration is the card section «Попередня реєстрація: перегляд S3 на 100 угодах», committed in its own step
before ``--stage full``, owner rule 03.11).

    uv run python scripts/verify_s3_demo_review_n100.py --stage register [--cutoff YYYY-MM-DDTHH:MM]   # counts, no R
    uv run python scripts/verify_s3_demo_review_n100.py --stage full --cutoff YYYY-MM-DDTHH:MM         # the registered run

Reads ``demo_trade`` over a ``mode=ro`` connection (nothing is written, no network). The sample, metric, thresholds and
descriptive rows are in ``tradedesk.analytics.s3_demo_review``. ``register`` prints the size of the review population,
its make-up and the pace of closes, never a mean, sum or share of R, nor exit reasons. ``full`` stops unless 100 review
trades closed before ``--cutoff``; it prints the 100th trade, the sample hash, the mean R with a CI clustered by the UTC
day of the signal bar (10 000 draws, seed 20261030), the decision of Q-20261030-3 and the descriptive rows, and writes
the text and the rows to ``--cache-dir`` (``<out-tag>.txt``, ``<out-tag>_rows.json``). The per-trade execution review
(item 9: entry, exits, fees against the backtest) is the existing ``scripts/verify_s38_demo_vs_passport.py --setup S3``
run, descriptive here.
"""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (the script's directory is on sys.path)
import verify_s12_demo_vs_passport as v12  # read-only loader by status, clustered stat and its format

from tradedesk.analytics import s3_demo_review as rv
from tradedesk.analytics import s12_demo_audit as audit
from tradedesk.execution.demo_trader import DEFAULT_DB  # read-only constant

DEFAULT_CACHE = "~/.cache/tradedesk-agents/s3-demo-review-n100"
DAY_MS = 86_400_000
# earlier looks at the same series: the 30.10 comparison (33 trades), the 20.11 repeat (58), the 01.12 audit count (82)
SEEN_CUTS = (
    ("30.10 19:54 (звірка 30.10, 33)", "2026-10-30T19:54"),
    ("20.11 01:00 (повтор 20.11, 58)", "2026-11-20T01:00"),
    ("01.12 18:03 (аудит 01.12, 82)", "2026-12-01T18:03"),
)


def fmt_ms(ms: int) -> str:
    return f"{datetime.fromtimestamp(ms / 1000, UTC):%Y-%m-%d %H:%M:%S}"


def population(db: str, cutoff_ms: int) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """(the S3 rows by status as at the cutoff, the review population closed before it in ``order_key`` order)."""
    g = v12.load_s12(db, cutoff_ms, rv.SETUP)
    return g, sorted((r for r in g["closed"] if rv.in_review(r)), key=rv.order_key)


def counts(rows: list[dict[str, Any]]) -> list[str]:
    """Make-up of a set of trades: no R, no exit."""
    if not rows:
        return ["  (порожньо)"]
    days = sorted({cmn.ymd_ms(int(r["signal_ts"])) for r in rows})
    tf_side = Counter((r.get("timeframe"), r.get("side")) for r in rows)
    return [
        f"  сигнальних днів {len(days)} ({days[0]} .. {days[-1]}); монет {len({r['symbol'] for r in rows})}; угод на монету {sorted(Counter(Counter(r['symbol'] for r in rows).values()).items())}",
        f"  таймфрейм x бік {sorted((f'{a} {b}', n) for (a, b), n in tf_side.items())}",
        f"  вхід {dict(Counter(str(r.get('entry_kind')) for r in rows))}; теги {dict(Counter(rv.tag(r) or '∅' for r in rows))}; venue {dict(Counter(r.get('venue') for r in rows))}",
        f"  XAUT / PAXG {sum(rv.is_gold(r) for r in rows)} {[rv.base(r['symbol']) for r in rows if rv.is_gold(r)]}",
    ]


def register(db: str, cutoff_ms: int) -> list[str]:
    """Counts and pace only (registration step): prints no mean, sum or share of R and no exit reason."""
    g, pop = population(db, cutoff_ms)
    closed = g["closed"]
    out = [f"S3, cutoff {fmt_ms(cutoff_ms)} UTC (БД лише mode=ro; R і виходи не друкуються)"]
    other_tag = [r for r in closed if rv.tag(r) not in rv.REVIEW_TAGS]
    no_r = [r for r in closed if rv.tag(r) in rv.REVIEW_TAGS and r.get("r_multiple") is None]
    out.append(
        f"closed < cutoff: {len(closed)}; у вибірці перегляду (тег ∅ / v3, з r_multiple): {len(pop)}; інший тег {len(other_tag)} "
        f"{sorted(Counter(rv.tag(r) for r in other_tag).items())}; без r_multiple {len(no_r)} {[r['link_id'] for r in no_r]}"
    )
    out.append(f"missed {len(g['missed'])}; open (статус зараз) {len(g['open'])}; orphaned {len(g['orphaned'])}; other {len(g['other'])}")
    out.append(f"до {rv.REVIEW_N}: бракує {max(0, rv.REVIEW_N - len(pop))}")
    if pop:
        out.append(f"перша закрита {fmt_ms(int(pop[0]['closed_ts']))}, остання {fmt_ms(int(pop[-1]['closed_ts']))} UTC")
        for days in (7, 14):
            k = sum(int(r["closed_ts"]) >= cutoff_ms - days * DAY_MS for r in pop)
            rate = k / days
            eta = fmt_ms(cutoff_ms + int((rv.REVIEW_N - len(pop)) / rate * DAY_MS)) if rate and len(pop) < rv.REVIEW_N else "—"
            out.append(f"темп за {days} днів: {k} закритих ({rate * 7:.1f} на тиждень); сота за цим темпом ≈ {eta} UTC")
    for name, cut in SEEN_CUTS:
        c = v12.parse_utc(cut)
        out.append(f"закриті < {name}: {sum(int(r['closed_ts']) < c for r in pop)}")
    out.append("склад вибірки (усі закриті на cutoff):")
    out += counts(pop)
    if len(pop) >= rv.REVIEW_N:
        s = pop[: rv.REVIEW_N]
        out.append(
            f"УВАГА: {rv.REVIEW_N} угод уже закрито; сота {rv.base(s[-1]['symbol'])} {s[-1]['link_id']} {fmt_ms(int(s[-1]['closed_ts']))}, хеш {rv.sample_hash(s)}"
        )
    return out


def line(name: str, rows: list[dict[str, Any]]) -> str:
    return f"{name:<34} {v12.fmt(v12.stat(rows, 'r_multiple'))}"


def seen_lines(s: list[dict[str, Any]]) -> list[str]:
    """Rows of the trades closed between the earlier looks (``SEEN_CUTS``): seen before / new to each look."""
    out, lo, lo_name = [], 0, ""
    for name, cut in SEEN_CUTS:
        c, short = v12.parse_utc(cut), name.split(" (")[0]
        sub = [r for r in s if lo <= int(r["closed_ts"]) < c]
        out.append(line(f"закриті до {short}" if not lo else f"закриті [{lo_name}; {short})", sub))
        lo, lo_name = c, short
    out.append(line(f"закриті від {lo_name}", [r for r in s if int(r["closed_ts"]) >= lo]))
    return out


def full(db: str, cutoff_ms: int) -> tuple[list[str], list[dict[str, Any]]]:
    """The registered review (the card section); stops when fewer than 100 review trades closed before the cutoff."""
    g, pop = population(db, cutoff_ms)
    if len(pop) < rv.REVIEW_N:
        raise SystemExit(f"only {len(pop)} closed S3 review trades before the cutoff, {rv.REVIEW_N} registered")
    s = rv.first_n(pop)
    last = int(s[-1]["closed_ts"])
    eff = last + 1
    out = [f"S3, перегляд на перших {rv.REVIEW_N} закритих угодах (Q-20261030-3), --cutoff {fmt_ms(cutoff_ms)} UTC"]
    ties = sum(int(r["closed_ts"]) == last for r in pop)
    out.append(
        f"сота: {rv.base(s[-1]['symbol'])} {s[-1]['link_id']}, закрита {fmt_ms(last)} UTC (на цій мілісекунді угод {ties}); "
        f"перша {fmt_ms(int(s[0]['closed_ts']))}; хеш вибірки {rv.sample_hash(s)}; ефективний cutoff {eff}"
    )
    in_s = {str(r["link_id"]) for r in s}
    sec = [(rv.base(r["symbol"]), r["link_id"], "у вибірці" if str(r["link_id"]) in in_s else "поза") for r in rv.same_second(pop, last)]
    out.append(f"у тій самій секунді, що сота (порядок — мс, потім opened_ts, link_id): {len(sec)} {sec}")
    after = pop[rv.REVIEW_N :]
    out.append(
        f"угоди вибірки, закриті після сотої до --cutoff (не входять): {[(rv.base(r['symbol']), fmt_ms(int(r['closed_ts']))) for r in after]}"
    )
    no_r = [r for r in g["closed"] if rv.tag(r) in rv.REVIEW_TAGS and r.get("r_multiple") is None and int(r["closed_ts"]) <= last]
    other_tag = [r for r in g["closed"] if rv.tag(r) not in rv.REVIEW_TAGS and int(r["closed_ts"]) <= last]
    out.append(
        f"без r_multiple до сотої: {[r['link_id'] for r in no_r]}; інший тег до сотої (не входять): {[(rv.tag(r), r['link_id']) for r in other_tag]}"
    )
    orph = [r for r in g["orphaned"] if int(r["signal_ts"]) < eff]
    opened = [
        r
        for r in [*g["open"], *g["other"], *after]
        if r.get("opened_ts") is not None and int(r["opened_ts"]) < eff and (r.get("closed_ts") is None or int(r["closed_ts"]) >= eff)
    ]
    out.append(
        f"відкриті на ефективний cutoff: {len(opened)} {[(rv.base(r['symbol']), r.get('timeframe'), r.get('side')) for r in opened]}"
    )
    out.append(f"orphaned із сигналом до ефективного cutoff: {len(orph)} {[(rv.base(r['symbol']), r['link_id']) for r in orph]}")
    out.append("")
    st = v12.stat(s, "r_multiple")
    m = st["mean"]
    out.append("ОСНОВНЕ (рішення):")
    out.append(line(f"усі {rv.REVIEW_N}, R журналу", s))
    out.append(
        f"рішення Q-20261030-3: {rv.decision(m, len(s))} (поріг зняття < {rv.DROP_FLOOR:+.3f}, окрема картка > {rv.CARD_CEILING:+.3f})"
    )
    out.append(f"позиція щодо смуг n 100 (описово): {rv.band_label(m)}")
    if st.get("ci"):
        lo, hi = st["ci"]
        out.append(
            f"нижня межа CI > 0 (перевага демо): {'так' if lo > 0 else 'ні'}; MDE80 з кластерного CI ≈ {(hi - lo) / 3.92 * 2.80:.3f}R"
        )
    out.append("")
    out.append("ЧУТЛИВІСТЬ P&L (звіт 26.11, s12_demo_audit.r_variants; рішення не дає):")
    variants, flagged = audit.r_variants(s)
    out.append(f"  позначені demo_pnl_check: {len(flagged)} {flagged}")
    for name, pairs in variants.items():
        vals = [{"r_multiple": x, "signal_ts": r["signal_ts"]} for r, x in pairs]
        # the thresholds applied to the variant's mean on the same registered 100 (for "без позначених" the mean is over
        # the rest, n < 100): a sensitivity line, the decision is the primary one
        out.append(f"  {line(name, vals)}; пороги до цього середнього: {rv.decision(rv.mean_r(vals), rv.REVIEW_N)}")
    out.append("")
    out.append("ОПИСОВІ РЯДКИ (вердикту не дають):")
    for name, pred in rv.GROUPS:
        sub = [r for r in s if pred(r)]
        extra = f"; стопом {sum(rv.is_stop(r) for r in sub)} з {len(sub)}" if name == "гілка 1d" else ""
        out.append(line(name, sub) + extra)
    out += seen_lines(s)
    out.append(line("без топ-3", rv.without_top(s, 3)))
    out.append(line("без топ-5", rv.without_top(s, 5)))
    out.append(f"виходи: {sorted(Counter(str(r.get('exit_reason')) for r in s).items())}")
    out.append("склад:")
    out += counts(s)
    if orph:
        sc = [
            *({"r_multiple": float(r["r_multiple"]), "signal_ts": r["signal_ts"]} for r in s),
            *({"r_multiple": -1.0, "signal_ts": r["signal_ts"]} for r in orph),
        ]
        out.append(line("сценарій: orphaned = −1R (описово)", sc))
    rows = [
        {
            k: r.get(k)
            for k in (
                "link_id",
                "symbol",
                "timeframe",
                "side",
                "version",
                "entry_kind",
                "exit_reason",
                "signal_ts",
                "opened_ts",
                "closed_ts",
                "r_multiple",
                "pnl_usd",
                "risk_usd",
            )
        }
        for r in s
    ]
    return out, rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", choices=("register", "full"), required=True)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--cutoff", help="UTC YYYY-MM-DDTHH:MM (register: default now; full: required)")
    ap.add_argument("--cache-dir", default=DEFAULT_CACHE)
    ap.add_argument("--out-tag", default="s3_review100", help="full: <tag>.txt / <tag>_rows.json in the cache dir")
    a = ap.parse_args(argv)
    if a.stage == "register":
        cutoff = v12.parse_utc(a.cutoff) if a.cutoff else int(time.time() * 1000)
        print("\n".join(register(a.db, cutoff)))
        return 0
    if not a.cutoff:
        ap.error("--stage full needs --cutoff")
    out, rows = full(a.db, v12.parse_utc(a.cutoff))
    text = "\n".join(out)
    print(text)
    cache = Path(a.cache_dir).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"{a.out_tag}.txt").write_text(text + "\n", encoding="utf-8")
    (cache / f"{a.out_tag}_rows.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"written {cache / a.out_tag}.txt and _rows.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
