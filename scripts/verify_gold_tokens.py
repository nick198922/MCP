#!/usr/bin/env python3
"""Gold tokens (PAXG / XAUT) in the demo and passport samples: descriptive accounting (IDEA-20261030-demo-setups-depth,
item «токени золота PAXG / XAUT у вибірках демо і паспортів», weekly audit 01.12). Pre-registration: the card item's
sub-bullet «02.12, квант: попередня реєстрація», committed in its own step before ``--stage full`` (owner rule 03.11).

    uv run python scripts/verify_gold_tokens.py --stage count     # stage 0: counts only, never an R
    uv run python scripts/verify_gold_tokens.py --stage full      # the registered rows (next run)

No network. The demo DB is opened ``mode=ro`` only (nothing is written; ``execution/`` is imported for its DB path
constant only). Passports: every candidate row in ``setup_passport/<setup>/cands/*.json`` (a superset of each
passport's verdict sample, OOS and 2021+) and the S12 v4 rows ``s12_modules/S12/rows/*.json`` are scanned for a gold
base, one file at a time. Demo: closed ``demo_trade`` rows with ``closed_ts`` before ``--cutoff`` (registered:
2026-12-02T03:00 UTC), R = ``r_multiple`` (the venue journal: fees and funding in). Output also goes to
``--cache-dir``/<stage>.txt.
"""

from __future__ import annotations

import argparse
import json
import resource
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import common_helpers as cmn  # scripts/common_helpers.py (read-only connection)
import numpy as np

from tradedesk.analytics import gold_tokens as gt
from tradedesk.analytics import s12_demo_audit as audit
from tradedesk.analytics.listing_drift import STABLE_OR_WRAPPED, symbol_eligible
from tradedesk.execution.demo_trader import DEFAULT_DB  # read-only constant

CACHE = Path.home() / ".cache/tradedesk-agents"
CUTOFF = "2026-12-02T03:00"  # registered single cut for every setup
SD_ASSUMED = 1.3  # R, for the registered MDE (2R-target trades); the full run also prints the realised SD
DELTA_FLOOR, SHARE_FLOOR = 0.05, 0.25  # registered materiality labels (gt.materiality)
N_BOOT, SEED = 10_000, 20261202
PASSPORTS = ("S3", "S12", "S14", "S16", "S17", "S23", "S28", "S38", "S39", "S40")
OUT: dict[str, Any] = {}


def emit(line: str = "") -> None:
    print(line, flush=True)
    if OUT.get("f"):
        OUT["f"].write(line + "\n")


def rss() -> str:
    return f"peak RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB"


def ms_of(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp() * 1000)


# ---------------------------------------------------------------- passports (no R is read)


def scan_rows_dir(d: Path) -> tuple[int, int, int, Counter[str]]:
    """(files, rows, gold rows, gold bases) of a directory of per-symbol JSON files; rows from every list-valued key
    whose items carry a 'sym' field; the file name counts as the symbol when a row has none."""
    files = rows = gold = 0
    bases: Counter[str] = Counter()
    for p in sorted(d.glob("*.json")):
        files += 1
        name_gold = gt.is_gold(p.stem)
        data = json.loads(p.read_text())
        parts = data.values() if isinstance(data, dict) else [data]
        for part in parts:
            if not isinstance(part, list):
                continue
            for r in part:
                if not isinstance(r, dict):
                    continue
                rows += 1
                sym = r.get("sym", p.stem)
                if gt.is_gold(sym) or name_gold:
                    gold += 1
                    bases[gt.base_of(sym)] += 1
        del data
    return files, rows, gold, bases


def passports(a: argparse.Namespace) -> None:
    emit("## Паспорти: рядки PAXG / XAUT у кешах кандидатів (усі періоди, надмножина вибірки вердикту)")
    emit("| паспорт | файлів | рядків | з них золото | монети |\n|---|---|---|---|---|")
    dirs = [(s, a.passport_cache / s / "cands") for s in PASSPORTS] + [("S12 v4 (s12_modules)", a.s12_cache / "S12" / "rows")]
    for name, d in dirs:
        if not d.is_dir():
            emit(f"| {name} | — | — | — | кешу нема: {d} |")
            continue
        f, n, g, b = scan_rows_dir(d)
        emit(f"| {name} | {f} | {n} | {g} | {dict(b) or '—'} |")
    emit(f"({rss()})")
    syms = json.loads((a.data_dir / "symbols.json").read_text())
    info = json.loads((a.data_dir / "exchange_info.json").read_text())["info"]
    for s in ("PAXGUSDT", "XAUTUSDT"):
        i = info.get(s) or {}
        emit(
            f"{s}: у списку Binance USD-M {s in syms}; contractType {i.get('contractType')}, underlyingType "
            f"{i.get('underlyingType')}; symbol_eligible {symbol_eligible(s, i.get('contractType'), i.get('underlyingType'))} "
            f"(STABLE_OR_WRAPPED містить {s[:-4]}: {s[:-4] in STABLE_OR_WRAPPED})"
        )


# ---------------------------------------------------------------- demo


def demo_rows(db: str) -> list[dict[str, Any]]:
    con = cmn.connect_ro(db)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute("SELECT * FROM demo_trade WHERE status = 'closed'")]
    finally:
        con.close()


def groups(rows: list[dict[str, Any]], cutoff_ms: int) -> list[tuple[str, list[dict[str, Any]]]]:
    """Per setup, then the S12 entries by the traded version's passport (v4 entry = v4 / v9, the n100 review's base;
    descriptive), then all setups pooled."""
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by[str(r.get("setup"))].append(r)
    out = [(k, by[k]) for k in sorted(by, key=lambda s: (len(s), s))]
    s12 = by.get("S12", [])
    ent = [audit.PASSPORT_OF.get(audit.traded_version(r, now_ms=cutoff_ms)[0], "unknown") for r in s12]
    for pv in sorted(set(ent)):
        out.append((f"S12 вхід {pv} (описово)", [r for r, e in zip(s12, ent, strict=True) if e == pv]))
    out.append(("усі сетапи разом", rows))
    return out


def demo_count(a: argparse.Namespace, cutoff_ms: int) -> None:
    rows = gt.closed_before(demo_rows(a.db), cutoff_ms)
    emit(f"\n## Демо: закриті до {a.cutoff} UTC (БД mode=ro; R не друкується)")
    emit("| сетап | закритих | з них золото | монети золота | днів сигналу |\n|---|---|---|---|---|")
    for name, rs in groups(rows, cutoff_ms):
        g = [gt.base_of(r["symbol"]) for r in rs if gt.is_gold(r["symbol"])]
        days = {cmn.ymd_ms(int(r["signal_ts"])) for r in rs}
        emit(f"| {name} | {len(rs)} | {len(g)} | {dict(Counter(g)) or '—'} | {len(days)} |")
    n_g = sum(gt.is_gold(r["symbol"]) for r in rows)
    emit(
        f"MDE₈₀ золото проти решти (SD {SD_ASSUMED}R припущено, α 0.05 двобічно, i.i.d.): {gt.mde(SD_ASSUMED, n_g, len(rows) - n_g):.2f}R при n {n_g} / {len(rows) - n_g}"
    )


def fmt(x: float | None, sign: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x:+.3f}" if sign else f"{x:.3f}"


def demo_full(a: argparse.Namespace, cutoff_ms: int) -> None:
    rows = gt.closed_before(demo_rows(a.db), cutoff_ms)
    emit(f"\n## Демо: закриті до {a.cutoff} UTC, R = r_multiple (журнал біржі, з комісіями й фандингом)")
    emit(
        "| сетап | n | золото n | **E[R] без золота (основний)** | 95 % CI (кластер — день сигналу) | E[R] з золотом (описово) | Δ | E[R] золота | Σ R золота | Σ R усіх | частка Σ R | мітка |"
        "\n|---|---|---|---|---|---|---|---|---|---|---|---|"
    )
    for name, rs in groups(rows, cutoff_ms):
        r = [float(x["r_multiple"]) for x in rs]
        g = [gt.is_gold(x["symbol"]) for x in rs]
        s = gt.gold_split(r, g)
        wo = [x for x, f in zip(rs, g, strict=True) if not f]
        ci = gt.cluster_mean_ci(
            [float(x["r_multiple"]) for x in wo], [cmn.ymd_ms(int(x["signal_ts"])) for x in wo], n_boot=N_BOOT, seed=SEED
        )
        cis = "—" if ci is None else f"[{ci[0]:+.3f}; {ci[1]:+.3f}]"
        share = "—" if s.share_of_sum is None else f"{s.share_of_sum:+.0%}"
        lab = gt.materiality(s, delta_floor=DELTA_FLOOR, share_floor=SHARE_FLOOR)
        emit(
            f"| {name} | {s.n_all} | {s.n_gold} | {fmt(s.mean_without)} | {cis} | {fmt(s.mean_all)} | {fmt(s.delta)} | "
            f"{fmt(s.mean_gold)} | {s.sum_gold:+.2f} | {s.sum_all:+.2f} | {share} | {lab} |"
        )
    gold = [x for x in rows if gt.is_gold(x["symbol"])]
    emit("\n### Угоди на золоті (описово)")
    emit("| сетап | монета | сигнал UTC | бік | вхід | вихід | R |\n|---|---|---|---|---|---|---|")
    for x in sorted(gold, key=lambda x: int(x["signal_ts"])):
        t = datetime.fromtimestamp(int(x["signal_ts"]) / 1000, UTC).strftime("%Y-%m-%d %H:%M")
        emit(
            f"| {x['setup']} | {gt.base_of(x['symbol'])} | {t} | {x.get('side')} | {x.get('entry_kind')} | {x.get('exit_reason')} | {float(x['r_multiple']):+.2f} |"
        )
    rr = np.array([float(x["r_multiple"]) for x in rows])
    sd = float(rr.std(ddof=1)) if rr.size > 1 else float("nan")
    emit(
        f"\nSD R усіх угод {sd:.2f}; MDE₈₀ золото проти решти з цим SD: {gt.mde(sd, len(gold), len(rows) - len(gold)):.2f}R (n {len(gold)} / {len(rows) - len(gold)})"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("count", "full"), required=True)
    ap.add_argument("--cutoff", default=CUTOFF, help="UTC, closed_ts strictly before it")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--passport-cache", type=Path, default=CACHE / "setup_passport")
    ap.add_argument("--s12-cache", type=Path, default=CACHE / "s12_modules")
    ap.add_argument("--data-dir", type=Path, default=CACHE / "funding_crowding")
    ap.add_argument("--cache-dir", type=Path, default=CACHE / "gold_tokens")
    ap.add_argument("--skip-passports", action="store_true")
    a = ap.parse_args()
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    cutoff_ms = ms_of(a.cutoff)
    with (a.cache_dir / f"{a.stage}.txt").open("w") as f:
        OUT["f"] = f
        emit(f"# verify_gold_tokens --stage {a.stage}, cutoff {a.cutoff} UTC, запуск {datetime.now(UTC):%Y-%m-%d %H:%M} UTC")
        if not a.skip_passports:
            passports(a)
        if a.stage == "count":
            demo_count(a, cutoff_ms)
        else:
            demo_full(a, cutoff_ms)
        emit(f"({rss()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
