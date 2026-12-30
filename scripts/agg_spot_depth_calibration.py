"""Calibrate our aggregated spot depth against CoinGlass's live minute polls (IDEA-20261219-savage-system item 17): on
the minutes both exist, the correlation (over lags of whole minutes), the median offset and a least-squares line of
bids - asks, plus the same for each side, per comparison below.

    uv run python scripts/agg_spot_depth_calibration.py [--cg-dir ~/private/data/coinglass/live] [--start ...] [--end ...]
        [--db /var/lib/tradedesk-mcp/tradedesk.sqlite] [--out calibration.json]

Comparisons (ours -> CoinGlass series of scripts/coinglass_live.py): all our spot venues at +-0.5 / 1 / 2 % (BTC) and
+-1 % (ETH) against CoinGlass's aggregated spot depth (``exchange_list=ALL``, more venues than ours, so the level
differs and the correlation is what carries over), and per venue Binance / Coinbase +-1 % against CoinGlass's own
single-venue BTC series. ``venues_seen`` says which of our venues had rows in the overlap, ``cut_share`` the share of
our minutes where at least one venue's book did not reach the band (analytics/agg_spot_depth.py). Each comparison runs
twice, labelled ``[narrow]`` (the default series: a cut venue at its widest band both sides reach) and ``[visible]``
(what each side shows, the series before review 2026-12-30), so the cost of the symmetric cut is visible.

Reads the store READ-ONLY and the CoinGlass files; no network, no key. Default window: the whole span of the CoinGlass
files.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agg_spot_depth as script  # noqa: E402
from common_helpers import connect_ro  # noqa: E402

from tradedesk.analytics import agg_spot_depth as asd  # noqa: E402

CG_DIR = Path.home() / "private" / "data" / "coinglass" / "live"
# (label, base, our venues, band key, CoinGlass series)
COMPARISONS = (
    ("BTC all spot +-0.5 %", "BTC", asd.SPOT_VENUES, "05", "depth_spot_all_BTC_r0.5"),
    ("BTC all spot +-1 %", "BTC", asd.SPOT_VENUES, "1", "depth_spot_all_BTC_r1"),
    ("BTC all spot +-2 %", "BTC", asd.SPOT_VENUES, "2", "depth_spot_all_BTC_r2"),
    ("ETH all spot +-1 %", "ETH", asd.SPOT_VENUES, "1", "depth_spot_all_ETH_r1"),
    ("BTC Binance spot +-1 %", "BTC", ("binance",), "1", "depth_spot_binance_BTC_r1"),
    ("BTC Coinbase +-1 %", "BTC", ("coinbase",), "1", "depth_spot_coinbase_BTC_r1"),
)
CUT_MODES = ("narrow", "visible")  # of asd.CUT_MODES; 'drop' is 'narrow' minus the narrowed venues


def read_coinglass(cg_dir: Path, keys: set[str]) -> list[dict[str, Any]]:
    """The poll lines of ``keys`` from every ``<day>.jsonl`` (other series are skipped before parsing)."""
    out: list[dict[str, Any]] = []
    marks = tuple(f'"{k}"' for k in keys)  # a cheap pre-filter; the key itself is checked after parsing
    for path in sorted(cg_dir.glob("*.jsonl")):
        with path.open() as f:
            for line in f:
                if any(m in line for m in marks):
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("k") in keys:
                        out.append(rec)
    return out


def _r(x: float | None, nd: int = 3) -> float | None:
    return None if x is None else round(x, nd)


# Time scales compared: raw minutes (lags -5..+5 min), then 15-min and 60-min means (lags -1..+1 bucket).
SCALES = (("1m", 60, range(-5, 6)), ("15m", 900, range(-1, 2)), ("60m", 3600, range(-1, 2)))


def _rounded(d: dict[str, Any] | None) -> dict[str, Any] | None:
    return None if d is None else {k: (_r(v) if isinstance(v, float) else v) for k, v in d.items()}


def compare(ours: list[dict[str, Any]], cg: dict[int, tuple[float, float]], key: str) -> dict[str, Any]:
    """Calibration of delta, bids and asks of one band at each scale of ``SCALES``; USD figures in millions."""
    rows = [r for r in ours if r[f"delta_usd_{key}"] is not None]
    res: dict[str, Any] = {
        "our_minutes": len(rows),
        "cg_minutes": len(cg),
        "venues_seen": sorted({v for r in rows for v in r[f"venues_{key}"]}),
        "cut_share": _r(sum(1 for r in rows if r[f"cut_{key}"]) / len(rows)) if rows else None,
    }
    for name, ours_of, cg_of in (
        ("delta", lambda r: r[f"delta_usd_{key}"], lambda v: v[0] - v[1]),
        ("bids", lambda r: r[f"bid_usd_{key}"], lambda v: v[0]),
        ("asks", lambda r: r[f"ask_usd_{key}"], lambda v: v[1]),
    ):
        mine = {r["ts"]: ours_of(r) / 1e6 for r in rows}
        theirs = {t: cg_of(v) / 1e6 for t, v in cg.items()}
        res[name] = {}
        for label, step, lags in SCALES:
            a, b = (mine, theirs) if step == 60 else (asd.bucket_means(mine, step), asd.bucket_means(theirs, step))
            c = asd.calibrate(a, b, lags=lags, step=step)
            res[name][label] = {
                "lag0": _rounded(c["lag0"]),
                "best": _rounded(c["best"]),
                "r_by_lag": {lag: _r(d["r"]) for lag, d in c["by_lag"].items()},
            }
    return res


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=script.DEFAULT_DB)
    p.add_argument("--cg-dir", type=Path, default=CG_DIR)
    p.add_argument("--start", help="ISO, UTC by default (default: first CoinGlass poll)")
    p.add_argument("--end", help="ISO, UTC by default (default: now)")
    p.add_argument("--out", type=Path)
    a = p.parse_args(argv)
    now = int(time.time())
    recs = read_coinglass(a.cg_dir, {c[4] for c in COMPARISONS})
    if not recs:
        print(f"no CoinGlass polls in {a.cg_dir}")
        return 1
    start = script.parse_ts(a.start) if a.start else min(int(r["t"]) for r in recs) // 1000 // 60 * 60
    end = script.parse_ts(a.end) if a.end else now
    con = connect_ro(a.db, timeout=30)
    try:
        rows = script.load_rows(con, start, end, list(asd.SPOT_VENUES))
    finally:
        con.close()
    report: dict[str, Any] = {"window": [start, end], "comparisons": {}}
    for label, base, venues, key, cg_key in COMPARISONS:
        cg = {t: v for t, v in asd.coinglass_points(recs, cg_key).items() if start <= t < end}
        for mode in CUT_MODES:
            ours = asd.aggregate(rows, now=now, base=base, venues=venues, cut=mode)
            report["comparisons"][f"{label} [{mode}]"] = {"cg_series": cg_key, **compare(ours, cg, key)}
    if a.out:
        a.out.write_text(json.dumps(report, indent=1) + "\n")
    print(summary(report))
    return 0


def summary(report: dict[str, Any]) -> str:
    """One line per comparison and scale: pairs, r of the delta at lag 0 and at the best lag, its median offset and
    slope (USD M), and the median ratio ours / CoinGlass of the bids and the asks."""
    out = []
    for label, c in report["comparisons"].items():
        head = f"{label} vs {c['cg_series']}: venues {'+'.join(c['venues_seen']) or 'none'}, cut {c['cut_share']}"
        out.append(head)
        for scale in (s[0] for s in SCALES):
            d0, db = c["delta"][scale]["lag0"], c["delta"][scale]["best"] or {}
            out.append(
                f"  {scale:>3}: n {d0['n']}, delta r {d0['r']} (best lag {db.get('lag')}: {db.get('r')}), offset {d0['offset_median']},"
                f" slope {d0['slope']}; bids r {c['bids'][scale]['lag0']['r']} ratio {c['bids'][scale]['lag0']['ratio_median']},"
                f" asks r {c['asks'][scale]['lag0']['r']} ratio {c['asks'][scale]['lag0']['ratio_median']}"
            )
    return "\n".join(out)


if __name__ == "__main__":
    sys.exit(main())
