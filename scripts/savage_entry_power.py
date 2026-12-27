"""Power of the item-4 gate on the FROZEN structure of the registered single run (card IDEA-20261219-savage-system,
item 4, "Реєстрація прогону 27.12"; critic B 27.12, blocker 1). Replaces the uncommitted ``mde.py`` for this purpose.

Reads only the frozen files (checked by ``open_gate`` of ``verify_savage_entry_factors.py``: freeze 2026-12-27, cut
2026-10-29, trade table, select json, control lists, book digest): the day of every covered trade, the M control
minutes and k_i. No factor value, no outcome, no AUC on real data: the scores are simulated.

Structure: test part = NYSE days from the cut to the day before the freeze; train part = NYSE days from the first train
trade or control day to the day before the cut (ET dates). Trades with k_i = 0 (test 216, 244; train 142) carry no
control and are left out, as in the registered run. Controls carry weight 1/k_i in the AUC and the bootstrap; the
train fit has no sample weights (the registered model names none).

Deciding numbers (registered before the run): "direct" at AUC 0.70 and "fit" at AUC 0.75, both at rho = 0.3 (the rho of
the N rule); rho = 0 is printed for information. n_sim 2000, n_boot 400 per simulated gate (as in mde_v3), seed
SEED + cell. Output goes to a NEW file (default ``power_<freeze>.txt`` in the cache); an existing file is never
overwritten.

Usage:
  uv run python scripts/savage_entry_power.py --trades <trades_2026-12-27/savage_trades.parquet>
      [--cache-dir ~/.cache/tradedesk-agents/savage_entry_factors] [--book-dir ...] [--quick]
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_savage_entry_factors as v  # noqa: E402

from tradedesk.analytics import savage_entry_factors as sef  # noqa: E402
from tradedesk.analytics.savage_detector import HOLIDAYS  # noqa: E402

CELLS = [(model, rho, a) for model in ("direct", "fit") for rho in (0.3, 0.0) for a in (0.65, 0.70, 0.75)]
DECIDING = {
    ("direct", 0.3, 0.70): "direct power at AUC 0.70 (report only)",
    ("fit", 0.3, 0.75): "fit power at AUC 0.75 (decides whether a fail may be ✗)",
}


def et_day(m: int) -> date:
    return sef.et_day_and_minute(m)[0]


def build_parts(sel: dict, controls_text: str, split: date, freeze: date) -> tuple[sef.PowerPart, sef.PowerPart, dict]:
    """PowerPart of test and train from covered_t0 and the M control lines; pure apart from the calendar."""
    split_min = int(datetime(split.year, split.month, split.day, tzinfo=UTC).timestamp()) // 60
    t0 = {int(i): v._t0_minute(s) for i, s in sel["covered_t0"]}
    ctl: dict[str, dict[int, list[int]]] = {"train": {}, "test": {}}
    for line in controls_text.splitlines():
        f = line.split("\t")
        if len(f) >= 5 and f[0] == "M":
            ctl[f[1]].setdefault(int(f[2]), []).append(v._iso_minute(f[4]))
    first = min(et_day(m) for m in list(t0.values()) + [c for cs in ctl["train"].values() for c in cs])
    days = {"train": v.nyse_days(first, split - timedelta(days=1)), "test": v.nyse_days(split, freeze - timedelta(days=1))}
    parts, info = {}, {}
    for part in ("train", "test"):
        di = {d: i for i, d in enumerate(days[part])}
        tids = sorted(i for i, m in t0.items() if (m >= split_min) == (part == "test") and i in ctl[part])
        d1 = np.array([di[et_day(t0[i])] for i in tids])
        d0, w0 = [], []
        for i in tids:
            cs = ctl[part][i]
            d0 += [di[et_day(c)] for c in cs]
            w0 += [1.0 / len(cs)] * len(cs)
        parts[part] = sef.PowerPart(len(days[part]), d1, np.array(d0), np.array(w0))
        k = [len(ctl[part][i]) for i in tids]
        info[part] = {
            "n_days": len(days[part]),
            "days": f"{days[part][0]} .. {days[part][-1]}",
            "trades": len(tids),
            "trade_days": len(set(d1.tolist())),
            "controls": len(d0),
            "k_hist": {kk: k.count(kk) for kk in sorted(set(k))},
            "max_trades_per_day": int(np.bincount(d1).max()),
        }
    return parts["test"], parts["train"], info


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--cache-dir", default=str(v.DEFAULT_CACHE))
    ap.add_argument("--book-dir", default=str(v.BOOK))
    ap.add_argument("--out", help="output file (default <cache>/power_<freeze>.txt; must not exist)")
    ap.add_argument("--quick", action="store_true", help="smoke: n_sim 50, n_boot 50, no output file")
    a = ap.parse_args()
    a.freeze, a.split, a.limit_days = None, None, 0
    problems, _, frozen = v.open_gate(a)
    if problems:
        print("refuses: frozen inputs differ from the registration:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    freeze, split = date.fromisoformat(v.RUN_REG["freeze"]), date.fromisoformat(v.RUN_REG["split"])
    out = Path(a.out).expanduser() if a.out else Path(a.cache_dir).expanduser() / f"power_{freeze}.txt"
    if not a.quick and out.exists():
        print(f"refuses: {out} exists (registered outputs are never overwritten)", file=sys.stderr)
        return 2
    n_sim, n_boot = (50, 50) if a.quick else (2000, 400)
    test, train, info = build_parts(frozen["sel"], frozen["controls"], split, freeze)
    lines = [
        f"savage_entry_power.py, freeze {freeze}, cut {split}, code {v.git_head()}, n_sim {n_sim}, n_boot {n_boot}, seed {sef.SEED}+cell",
        f"holidays sha256 {sef.sha256_lines(sorted(str(d) for d in HOLIDAYS))}; simulated scores only, no factor values",
    ]
    for part in ("test", "train"):
        lines.append(f"{part}: " + ", ".join(f"{k} {val}" for k, val in info[part].items()))
    if test.d1.size != v.RUN_REG["n_paired_test"]:
        print(f"refuses: {test.d1.size} paired test trades != {v.RUN_REG['n_paired_test']}", file=sys.stderr)
        return 2
    for ln in lines:
        v.log(ln)
    t_start = time.time()
    res = {}
    for cell, (model, rho, auc) in enumerate(CELLS):
        pw, dr = sef.gate_power(model, auc, rho, test, train, np.random.default_rng(sef.SEED + cell), n_sim, n_boot)
        res[(model, rho, auc)] = pw
        ln = f"{model:6s} rho {rho}: A={auc:.2f} power {pw:.3f} (boot dropped {dr:.4f})"
        lines.append(ln)
        v.log(ln)
    se = float(np.sqrt(0.16 / n_sim))
    lines.append(f"MC SE at p = 0.8: {se:.3f}; {time.time() - t_start:.0f}s")
    for key, name in DECIDING.items():
        lines.append(f"REGISTERED {name}: {res[key]:.3f}")
    fit = res[("fit", 0.3, 0.75)]
    lines.append(f"RULE: a failed gate may be read as ✗ only if fit power at 0.75 >= 0.80 -> {'✗ allowed' if fit >= 0.80 else 'only ◯'}")
    for ln in lines[-4:]:
        v.log(ln)
    if a.quick:
        print("quick smoke: no output file written")
        return 0
    text = "\n".join(lines) + "\n"
    out.write_text(text)
    v.log(f"wrote {out}, sha256 {hashlib.sha256(text.encode()).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
