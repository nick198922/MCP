"""Hourly Coinalyze funding bars (Binance '.A') against Binance's own settlements (standing-improvements item 538;
report docs/verification/2026-12-04-coinalyze-hourly-funding.md).

    uv run python scripts/verify_coinalyze_hourly_funding.py BTC.json ETH.json --out ~/.cache/tradedesk-agents/coinalyze-hourly/result.json

Each positional argument is a SAVED response of ``perps_funding_history`` with ``source="coinalyze"``,
``interval="hourly"`` (the envelope ``{ok, data: {rows, symbol, ...}, evidence, as_of, ...}``); the files are read as
JSON data only. The Coinalyze key stays with the MCP service: this script makes no Coinalyze call.

Binance settlements come from ``perps_funding_history`` source="exchanges" (``binanceusdm``, ``include_series``,
``days_back`` 31) through ``build_server()`` in process (public data, no key), cached as JSON under ``--cache-dir``
(``--refresh`` re-fetches; the script stops when a cached history was fetched before the saved response it is
compared with, ``analytics.coinalyze_recon.stale_reference``). The comparison itself is ``analytics.coinalyze_recon.hourly_funding_check``: the bar that
starts at a settlement hour should close at the settled rate; what the other bars and the opens hold is measured.
The still-open last bar (its hour not over at the fetch time ``as_of``) and the bars before the first settlement in
the rows are left out. Tolerance: float noise only (``ABS_TOL``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from mcp import Client

from tradedesk.analytics.coinalyze_recon import as_of_seconds, hourly_funding_check, stale_reference, verdict
from tradedesk.server import build_server

ABS_TOL = 1e-12  # decimals per interval; Binance publishes 8 decimals (1e-8), so this only absorbs x0.01 float noise
DAYS_BACK = 31
CACHE = Path.home() / ".cache" / "tradedesk-agents" / "coinalyze-hourly"


def hhmm(ts: int | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) if ts is not None else "-"


def load_saved(path: Path) -> dict[str, Any]:
    """The saved envelope -> {base, symbol, rows, as_of (unix s), args (the Coinalyze request)}."""
    env = json.loads(path.read_text())
    d = env.get("data") or {}
    symbol = str(d.get("symbol") or "")
    if not env.get("ok") or not d.get("rows") or not symbol.endswith("USDT_PERP.A") or d.get("interval") != "hourly":
        raise SystemExit(f"{path}: not a Binance '.A' hourly funding response with rows")
    as_of_s = as_of_seconds(env.get("as_of"))
    if as_of_s is None:
        raise SystemExit(f"{path}: as_of missing or unparseable ({env.get('as_of')!r})")
    as_of = int(as_of_s)
    ev = next((e for e in env.get("evidence") or [] if e.get("provider") == "coinalyze"), {})
    return {"base": symbol.removesuffix("USDT_PERP.A"), "symbol": symbol, "rows": d["rows"], "as_of": as_of, "args": ev.get("args")}


async def binance_settlements(base: str, cache: Path, refresh: bool) -> dict[str, Any]:
    p = cache / f"binance_{base}.json"
    if p.exists() and not refresh:
        return json.loads(p.read_text())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    server, rt = build_server()
    args = {
        "base": base,
        "source": "exchanges",
        "exchanges": ["binanceusdm"],
        "include_hyperliquid": False,
        "include_series": True,
        "days_back": DAYS_BACK,
    }
    try:
        async with Client(server) as c:
            res = await c.call_tool("perps_funding_history", args)
    finally:
        await rt.aclose()
    data = res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)
    env = data["result"] if set(data) == {"result"} else data
    venue = next((v for v in (env.get("data") or {}).get("venues") or [] if v.get("venue") == "binanceusdm"), None)
    if not env.get("ok") or venue is None:
        raise SystemExit(f"Binance {base}: no settlements (missing={env.get('missing')})")
    got = {
        "args": args,
        "as_of": env.get("as_of"),
        "warnings": env.get("warnings"),
        "series": [[e["ts_ms"], e["rate"]] for e in venue["series"]],
    }
    p.write_text(json.dumps(got))
    return got


def report(saved: dict[str, Any], bn: dict[str, Any], res: dict[str, Any]) -> list[str]:
    s, f, h, ev = res["settlement"], res["fill"], res["hours"], res["evaluated"]
    sh = res["settlements"]
    close_v = verdict({"n": s["with_bar"], "share": s["close_eq_rate"] / s["with_bar"] if s["with_bar"] else None})
    fill_v = verdict({"n": f["n"], "share": f["both"] / f["n"] if f["n"] else None})
    lines = [
        f"\n{saved['symbol']} (saved {hhmm(saved['as_of'])} UTC; Binance fetched {bn['as_of']})",
        f"  hourly rows {h['rows']}, span {h['span']} h, missing hours {h['missing']} {[hhmm(t) for t in h['missing_hours']]}",
        f"  evaluated closed bars {ev['bars']} ({hhmm(ev['first'])}..{hhmm(ev['last'])}), head excluded {res['head_excluded']}, "
        "open bars (start, close, last settled rate) " + str([(hhmm(b["ts"]), b["close"], b["last"]) for b in res["open_bars"]]),
        f"  Binance settlements {sh['n']} in {DAYS_BACK} d, spacing (h: count) {sh['spacing_hours']}, max jitter {sh['max_jitter_ms']} ms, "
        f"same hour {sh['same_hour']}",
        f"  settlement bars: {s['n']} settlements in window, with bar {s['with_bar']}, without {s['without_bar']}; "
        f"close = settled rate {s['close_eq_rate']}/{s['with_bar']} {close_v} (informative {s['informative_close_eq_rate']}/{s['informative']})",
        f"    open = previous rate {s['open_eq_prev']}, = new rate {s['open_eq_rate']}, neither {s['open_other']} "
        f"(informative bars: prev {s['informative_open_eq_prev']}, new {s['informative_open_eq_rate']} of {s['informative']}); "
        f"high/low = max/min(open, close) {s['hl_envelope']}/{s['with_bar']}",
        f"  fill bars: {f['n']}; close = last settled rate {f['close_eq_last']}, open=high=low=close {f['flat']}, both {f['both']} {fill_v}; "
        f"informative (next rate differs) {f['informative']}: close = last {f['informative_close_eq_last']}, = next {f['informative_close_eq_next']}",
    ]
    for kind, items in res["mismatches"].items():
        for m in items:
            lines.append(f"    mismatch {kind} {hhmm(m['ts'])}: " + ", ".join(f"{k}={v}" for k, v in m.items() if k != "ts"))
    return lines


async def main_async(a: argparse.Namespace, saved_all: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"abs_tol": ABS_TOL, "symbols": {}}
    lines: list[str] = []
    for saved in saved_all:
        bn = await binance_settlements(saved["base"], a.cache_dir, a.refresh)
        # the cache is keyed by coin only: a response saved after it would be compared with a stale "last rate"
        stale = stale_reference(bn.get("as_of"), saved["as_of"])
        if stale:
            raise SystemExit(
                f"{saved['symbol']}: the Binance cache ({a.cache_dir / ('binance_' + saved['base'] + '.json')}) does not cover "
                f"the saved response of {hhmm(saved['as_of'])} UTC: {stale}; rerun with --refresh"
            )
        res = hourly_funding_check(saved["rows"], [(t, r) for t, r in bn["series"]], saved["as_of"], ABS_TOL)
        out["symbols"][saved["symbol"]] = {
            "saved_as_of": saved["as_of"],
            "coinalyze_args": saved["args"],
            "binance_as_of": bn["as_of"],
            **res,
        }
        lines += report(saved, bn, res)
    print("\n".join(lines))
    out["lines"] = lines
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("saved", nargs="+", help="saved perps_funding_history source=coinalyze interval=hourly responses (JSON)")
    ap.add_argument("--cache-dir", default=str(CACHE), help="Binance settlements cache")
    ap.add_argument("--refresh", action="store_true", help="re-fetch Binance instead of the cache")
    ap.add_argument("--out", default=str(CACHE / "result.json"), help="full result as JSON")
    a = ap.parse_args()
    a.cache_dir = Path(a.cache_dir).expanduser()
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    saved_all = [load_saved(Path(p).expanduser()) for p in a.saved]
    res = asyncio.run(main_async(a, saved_all))
    out = Path(a.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1, default=str))
    print(f"full result: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
