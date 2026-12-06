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

4 h / 1 h symbols (item 572, docs/verification/2026-12-06-coinalyze-hourly-funding-4h-1h.md):

    uv run python scripts/verify_coinalyze_hourly_funding.py --pick 3 --out ~/.cache/tradedesk-agents/coinalyze-hourly-4h1h/result.json --cache-dir ~/.cache/tradedesk-agents/coinalyze-hourly-4h1h

``--pick N`` chooses, at run time, the N USDT perps with the largest 24 h quote volume among those Binance currently
lists with a 4 h and with a 1 h funding interval (``rt.exchanges.funding_intervals`` / ``tickers`` / ``markets`` of
``binanceusdm``; non-crypto underlyings, Binance ``underlyingType`` != COIN, are skipped; ``pick_by_interval``) and
writes the choice to ``picked.json``. For each it saves the Coinalyze answer of ``perps_funding_history`` (hourly, 30
days) as ``coinalyze_<BASE>.json``, asked from the running MCP service (``TRADEDESK_MCP_URL``, which holds the key;
this process has none), and only then re-fetches the Binance settlements (as with ``--refresh``), so the reference
always covers the saved response. The interval in force is read from the settlement timestamps, not from the listing:
the counts are also split by it (``by_interval``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import resource
import sys
import time
from pathlib import Path
from typing import Any

from mcp import Client

from tradedesk.analytics.coinalyze_recon import as_of_seconds, hourly_funding_check, pick_by_interval, stale_reference, verdict
from tradedesk.analytics.derivatives import parse_interval_hours
from tradedesk.server import build_server

ABS_TOL = 1e-12  # decimals per interval; Binance publishes 8 decimals (1e-8), so this only absorbs x0.01 float noise
DAYS_BACK = 31
CACHE = Path.home() / ".cache" / "tradedesk-agents" / "coinalyze-hourly"
MCP_URL = os.environ.get("TRADEDESK_MCP_URL", "http://127.0.0.1:8000/mcp")
PICK_HOURS = (4.0, 1.0)
CZ_PACE_S = 3.0  # Coinalyze free tier ~40 requests / min per key, shared with the collector


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _envelope(res: Any) -> dict[str, Any]:
    data = res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)
    return data["result"] if set(data) == {"result"} else data


async def pick_symbols(n: int, cache: Path) -> dict[str, Any]:
    """The N most traded 4 h and 1 h USDT perps Binance lists now (see the module docstring); saved as picked.json."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    server, rt = build_server()
    try:
        iv = (await rt.exchanges.funding_intervals("binanceusdm")).data or {}
        tk = (await rt.exchanges.tickers("binanceusdm")).data or {}
        mk = (await rt.exchanges.markets("binanceusdm")).data or {}
    finally:
        await rt.aclose()
    intervals = {s: parse_interval_hours(e.get("interval"), 0.0) for s, e in iv.items() if isinstance(e, dict)}
    volumes = {s: (t or {}).get("quoteVolume") for s, t in tk.items()}
    exclude = {s for s, m in mk.items() if ((m or {}).get("info") or {}).get("underlyingType") not in (None, "COIN")}
    listed: dict[str, int] = {}
    for h in intervals.values():
        listed[f"{h:g}"] = listed.get(f"{h:g}", 0) + 1
    got = {
        "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rule": f"top {n} by 24 h quote volume among USDT perps Binance lists with that funding interval; underlyingType != COIN skipped",
        "listed_by_hours": dict(sorted(listed.items())),
        "excluded_non_coin": len(exclude),
        "picked": {f"{h:g}": pick_by_interval(intervals, volumes, h, n, exclude) for h in PICK_HOURS},
    }
    (cache / "picked.json").write_text(json.dumps(got, indent=1))
    return got


async def fetch_coinalyze(base: str, cache: Path) -> Path:
    """Save the live perps_funding_history (Coinalyze, hourly, 30 d) answer of the MCP service for ``base``."""
    args = {"base": base, "source": "coinalyze", "interval": "hourly", "days_back": 30}
    async with Client(MCP_URL) as c:
        env = _envelope(await c.call_tool("perps_funding_history", args))
    p = cache / f"coinalyze_{base}.json"
    p.write_text(json.dumps(env))
    rows = len((env.get("data") or {}).get("rows") or [])
    print(f"  coinalyze {base}: ok={env.get('ok')} rows={rows} missing={env.get('missing')} rss={rss_mb():.0f} MB", flush=True)
    return p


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
        f"high/low = max/min(open, close) {s['hl_envelope']}/{s['with_bar']}; close = NEXT settlement's rate {s['close_eq_next']} "
        f"(informative {s['informative_close_eq_next']}/{s['informative_next']})",
        f"  fill bars: {f['n']}; close = last settled rate {f['close_eq_last']}, open=high=low=close {f['flat']}, both {f['both']} {fill_v}; "
        f"informative (next rate differs) {f['informative']}: close = last {f['informative_close_eq_last']}, = next {f['informative_close_eq_next']}",
    ]
    for iv, d in res.get("by_interval", {}).items():
        lines.append(
            f"    interval {iv} h: settlement bars {d['settlement_close_eq_rate']}/{d['settlement_bars']} close = rate, "
            f"fill bars {d['fill_both']}/{d['fill_bars']} = last rate and flat"
        )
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
    ap.add_argument("saved", nargs="*", help="saved perps_funding_history source=coinalyze interval=hourly responses (JSON)")
    ap.add_argument("--cache-dir", default=str(CACHE), help="Binance settlements cache")
    ap.add_argument("--refresh", action="store_true", help="re-fetch Binance instead of the cache")
    ap.add_argument("--pick", type=int, default=0, help="also pick N live 4 h and N 1 h symbols and fetch them (see docstring)")
    ap.add_argument("--out", default=str(CACHE / "result.json"), help="full result as JSON")
    a = ap.parse_args()
    a.cache_dir = Path(a.cache_dir).expanduser()
    a.cache_dir.mkdir(parents=True, exist_ok=True)
    paths = [Path(p).expanduser() for p in a.saved]
    if a.pick > 0:
        sel = asyncio.run(pick_symbols(a.pick, a.cache_dir))
        print(f"listed intervals (h: symbols) {sel['listed_by_hours']}, non-coin skipped {sel['excluded_non_coin']}")
        for h, items in sel["picked"].items():
            print(f"  {h} h: " + ", ".join(f"{d['base']} ({d['quote_volume'] / 1e6:.0f}M USDT)" for d in items))
        for items in sel["picked"].values():
            for d in items:
                paths.append(asyncio.run(fetch_coinalyze(d["base"], a.cache_dir)))
                time.sleep(CZ_PACE_S)
        a.refresh = True  # the Binance reference is fetched after every saved response
    if not paths:
        ap.error("give saved responses or --pick N")
    saved_all = [load_saved(p) for p in paths]
    res = asyncio.run(main_async(a, saved_all))
    out = Path(a.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1, default=str))
    print(f"full result: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
