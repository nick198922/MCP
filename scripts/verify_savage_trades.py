"""Clean table of Savage Traderrr's published trades with the "announced before the move" flag.

Card: docs/ideas/IDEA-20261219-savage-system.md, item 1 (data only, no verdict). Report:
docs/verification/2026-12-19-savage-trades.md.

Inputs (untrusted data, read as data only), all under ``--savage-dir``:
  trades-extracted.jsonl         chart readings of public TradingView snapshots up to 08.12 (EXTRACT-BRIEF.md)
  trades-extracted-live.jsonl    the same format for charts posted after 08.12 (optional)
  posts-2026-12-07.json          post id -> {date, text} for the old snapshots
  public-live.jsonl              posts after 08.12 with their chart ids
Trades opened live on his streams come from ``--stream-trades`` (default
docs/verification/2026-12-20-savage-stream-trades.csv): one row per position opened on a stream, read from the
stream notes (docs/library/savage-streams/, streams/<id>/notes.json); ``announce_utc`` is the moment he said on the
stream that he was in (video mark + the stream's t0), empty when the notes carry no such statement. Attempts of one
stream are never merged with each other.
The announcement time of a chart is the earliest public post that carries it (TradingView upload time only when no
post is known). 1m bars of the trade's own venue come through the runtime providers: Binance USD-M / spot from
data.binance.vision daily files (REST ``klines_range`` when the file is not out yet), Bybit through ccxt. One JSON
file per (venue, symbol, UTC day) under ``<cache-dir>/k1m/``; days not yet over are never cached.

Usage:
  uv run python scripts/verify_savage_trades.py --cache-dir ~/.cache/tradedesk-agents/savage \
      --savage-dir ~/.cache/tradedesk-agents/savage [--no-net] [--limit N]
Outputs savage_trades.parquet (csv when pyarrow is missing) and savage_trades_members.csv in --cache-dir, and a
compact summary on stdout (also written to savage_trades_summary.txt).
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import csv
import json
import logging
import sys
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common_helpers import read_json, rss_mb, write_json  # noqa: E402

from tradedesk.analytics.savage_trades import (  # noqa: E402
    MINUTE_MS,
    Merged,
    MoveCheck,
    Trade,
    asset_of,
    merge_duplicates,
    move_check,
)

CACHE_VERSION = 1
DAY_MS = 86_400_000
TAIL_MS = 6 * 3_600_000  # bars kept after the announcement, for the information columns only
MAX_SPAN_DAYS = 10


def iso_ms(s: str) -> int:
    """'2026-07-06T13:45' (UTC, naive) or an ISO string with offset -> epoch ms."""
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return int(d.timestamp() * 1000)


def ms_iso(ms: int | None) -> str | None:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M")


def upload_ms(s: str) -> int:
    """TradingView upload stamp: ISO ('2026-07-01T09:20:42Z') or RFC 2822 ('Mon, 07 Dec 2026 15:46:31 GMT')."""
    if s[:1].isdigit():
        return iso_ms(s)
    return int(parsedate_to_datetime(s).timestamp() * 1000)


def load_jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def announce_times(sdir: Path) -> dict[str, int]:
    """chart id -> earliest public post time (ms) over the old posts json and the live posts."""
    out: dict[str, int] = {}
    for r in load_jsonl(sdir / "public-live.jsonl"):
        t = iso_ms(r["date"])
        for c in r.get("charts") or []:
            out[c["id"]] = min(out.get(c["id"], t), t)
    return out


def load_trades(sdir: Path) -> tuple[list[Trade], collections.Counter]:
    posts = read_json(sdir / "posts-2026-12-07.json")
    live_ann = announce_times(sdir)
    stats: collections.Counter = collections.Counter()
    trades: list[Trade] = []
    for src in ("trades-extracted.jsonl", "trades-extracted-live.jsonl"):
        for r in load_jsonl(sdir / src):
            stats[f"rows {src}"] += 1
            if r.get("kind") != "trade":
                stats[f"no-trade rows {src}"] += 1
                continue
            if r.get("entry") is None or r.get("entry_time_utc") is None or r.get("side") not in ("long", "short"):
                stats["trade rows without entry/time/side"] += 1
                continue
            cands = [upload_ms(r["uploaded"])] if r.get("uploaded") else []
            p = posts.get(str(r.get("post"))) if isinstance(posts, dict) else None
            ann_src = "upload"
            if r["id"] in live_ann:
                cands, ann_src = [live_ann[r["id"]]], "live post"
            elif p and p.get("date"):
                cands, ann_src = [iso_ms(p["date"])], "post"
            if not cands:
                stats["trade rows without any time"] += 1
                continue
            stats[f"announce from {ann_src}"] += 1
            trades.append(
                Trade(
                    key=f"{r['id']}#{r.get('n', 1)}",
                    chart=r["id"],
                    post=str(r.get("post")),
                    asset=asset_of(r["symbol"]),
                    venue_symbol=r["symbol"],
                    side=r["side"],
                    entry=float(r["entry"]),
                    stop=None if r.get("stop") is None else float(r["stop"]),
                    target=None if r.get("target") is None else float(r["target"]),
                    entry_ms=iso_ms(r["entry_time_utc"]),
                    precision_min=int(r.get("entry_time_precision_min") or 15),
                    announce_ms=cands[0],
                    result_visible=r.get("result_visible"),
                    confidence=r.get("confidence") or "low",
                    source=src,
                    note=r.get("note") or "",
                    announce_source=ann_src,
                )
            )
    return trades, stats


def load_stream_trades(path: Path) -> tuple[list[Trade], collections.Counter]:
    """Positions opened live on his streams (curated csv, see the module docstring)."""
    stats: collections.Counter = collections.Counter()
    trades: list[Trade] = []
    if not path.exists():
        return trades, stats
    with path.open(newline="") as fh:
        for r in csv.DictReader(fh):
            stats["rows stream csv"] += 1
            ann = iso_ms(r["announce_utc"]) if r["announce_utc"] else None
            stats["stream rows with a spoken entry" if ann is not None else "stream rows without a spoken entry"] += 1
            trades.append(
                Trade(
                    key=f"{r['stream_id']}#{r['n']}",
                    chart=r["stream_id"],
                    post="stream",
                    asset=asset_of(r["symbol"]),
                    venue_symbol=r["symbol"],
                    side=r["side"],
                    entry=float(r["entry"]),
                    stop=float(r["stop"]) if r["stop"] else None,
                    target=float(r["target"]) if r["target"] else None,
                    entry_ms=iso_ms(r["entry_time_utc"]),
                    precision_min=int(r["entry_time_precision_min"]),
                    announce_ms=ann,
                    result_visible=False,  # opened on air, before the result
                    confidence=r["confidence"] or "low",
                    source="stream",
                    note=r["note"],
                    announce_source="stream" if ann is not None else "",
                    on_air=True,
                )
            )
    return trades, stats


# --------------------------------------------------------------------------- 1m bars


def venue_of(symbol: str) -> tuple[str, str] | None:
    """TradingView symbol -> (venue key, venue symbol) or None if we have no 1m source."""
    ex, _, s = symbol.upper().partition(":")
    if ex == "BYBIT" and s.endswith("USDT.P"):
        return "bybit_perp", s.removesuffix(".P")
    if ex in ("BINANCE", "UNKNOWN") and s.endswith("USDT.P"):
        # charts after 08.12 show no exchange in the header: Binance USD-M is the proxy (BTC perps differ by a few USD)
        return "binance_um", s.removesuffix(".P")
    if ex == "BINANCE" and s.endswith("USDT"):
        return "binance_spot", s
    return None


class Bars:
    """Per-day 1m bar cache ``k1m/<venue>/<symbol>/<YYYY-MM-DD>.json`` = {"v", "src", "rows": [[ms, high, low]]}."""

    def __init__(self, rt: Any, cache: Path, no_net: bool) -> None:
        self.rt, self.cache, self.no_net = rt, cache / "k1m", no_net
        self.today_ms = int(time.time() * 1000) // DAY_MS * DAY_MS
        self.stats: collections.Counter = collections.Counter()

    def path(self, venue: str, sym: str, day_ms: int) -> Path:
        return self.cache / venue / sym / (datetime.fromtimestamp(day_ms / 1000, UTC).strftime("%Y-%m-%d") + ".json")

    async def day(self, venue: str, sym: str, day_ms: int) -> list[list[float]] | None:
        if day_ms > self.today_ms:
            return None
        p = self.path(venue, sym, day_ms)
        if p.exists():
            try:
                obj = read_json(p)
                if isinstance(obj, dict) and obj.get("v") == CACHE_VERSION and isinstance(obj.get("rows"), list):
                    self.stats["day from cache"] += 1
                    return obj["rows"]
            except ValueError:
                pass
        if self.no_net:
            self.stats["day missing (no-net)"] += 1
            return None
        for attempt in range(4):
            rows, src = await self._fetch(venue, sym, day_ms)
            if rows is not None:
                break
            await asyncio.sleep(5 * (attempt + 1))
        if rows is None:
            self.stats[f"day unavailable {venue}"] += 1
            return None
        complete = len(rows) >= 1440
        if day_ms < self.today_ms and complete:
            write_json(p, {"v": CACHE_VERSION, "src": src, "rows": rows})
        self.stats[f"day fetched {src}{'' if complete else ' (partial)'}"] += 1
        return rows

    async def _fetch(self, venue: str, sym: str, day_ms: int) -> tuple[list[list[float]] | None, str]:
        from tradedesk.core.errors import ProviderError

        day = datetime.fromtimestamp(day_ms / 1000, UTC).strftime("%Y-%m-%d")
        end = day_ms + DAY_MS
        try:
            if venue in ("binance_um", "binance_spot"):
                bv = self.rt.binance_vision
                fn = bv.um_klines_daily if venue == "binance_um" else bv.spot_klines_daily
                try:
                    f = await fn(sym, "1m", day)
                    return [[int(r[0]), float(r[2]), float(r[3])] for r in f.data if day_ms <= r[0] < end], "vision"
                except ProviderError as e:
                    if e.reason != "data_unavailable":
                        raise
                rest = self.rt.binance_futures if venue == "binance_um" else self.rt.binance_spot
                f = await rest.klines_range(sym, "1m", day_ms, end, max_pages=4)
                return [[int(r[0]), float(r[2]), float(r[3])] for r in f.data["rows"]], "rest"
            if venue == "bybit_perp":
                ccxt_sym = sym.removesuffix("USDT") + "/USDT:USDT"
                rows: dict[int, list[float]] = {}
                for since in (day_ms, day_ms + 1000 * MINUTE_MS):
                    until = min(since + 1000 * MINUTE_MS, end) - 1
                    f = await self.rt.exchanges.ohlcv("bybit", ccxt_sym, "1m", 1000, since, until)
                    for r in f.data:
                        if day_ms <= r[0] < end:
                            rows[int(r[0])] = [int(r[0]), float(r[2]), float(r[3])]
                return [rows[k] for k in sorted(rows)], "bybit-ccxt"
        except ProviderError as e:
            self.stats[f"provider error {venue} {e.reason}"] += 1
            return None, "error"
        return None, "no source"

    async def window(self, venue: str, sym: str, start_ms: int, end_ms: int) -> list[tuple[int, float, float]]:
        out: list[tuple[int, float, float]] = []
        d = start_ms // DAY_MS * DAY_MS
        while d < end_ms:
            rows = await self.day(venue, sym, d)
            for t, h, low in rows or []:
                if start_ms <= t < end_ms:
                    out.append((int(t), h, low))
            d += DAY_MS
        return out


# --------------------------------------------------------------------------- table


async def check_one(bars: Bars | None, m: Merged) -> tuple[MoveCheck, str | None]:
    b = m.best
    v = venue_of(b.venue_symbol)
    if v is None:
        return MoveCheck(None, f"no 1m source for {b.venue_symbol}"), None
    if bars is None:
        return MoveCheck(None, "bars not loaded"), v[0]
    start = b.entry_ms - (b.precision_min + 2) * MINUTE_MS
    ann = m.announce_ms
    end = max(ann if ann is not None else b.entry_ms, b.entry_ms) + TAIL_MS
    end = min(end, b.entry_ms + MAX_SPAN_DAYS * DAY_MS)
    w = await bars.window(v[0], v[1], start, end)
    if not w:
        return MoveCheck(None, "no 1m bars fetched for the window"), v[0]
    mc = move_check(
        w,
        side=b.side,
        entry=b.entry,
        stop=b.stop,
        target=b.target,
        entry_ms=b.entry_ms,
        precision_min=b.precision_min,
        announce_ms=ann if ann is not None else b.entry_ms,
    )
    if ann is None:  # fill and 0.5R times still informative; the flag needs an announcement
        mc.announced_before_move, mc.reason = None, "no announcement time (not said on the stream)"
    return mc, v[0]


def row_of(i: int, m: Merged, mc: MoveCheck, venue: str | None) -> dict[str, Any]:
    b = m.best
    r_usd = abs(b.entry - b.stop) if b.stop is not None else None
    live = [t for t in m.members if t.source == "stream"]
    ann_src = next((t.announce_source for t in m.members if t.announce_ms is not None), None)
    return {
        "trade_id": i,
        "asset": b.asset,
        "is_btc": b.asset == "BTC",
        "venue_symbol": b.venue_symbol,
        "bars_venue": venue,
        "side": b.side,
        "entry_time_utc": ms_iso(b.entry_ms),
        "entry_time_precision_min": b.precision_min,
        "fill_time_utc": ms_iso(mc.fill_ms),
        "fill_minus_read_min": None if mc.fill_ms is None else round((mc.fill_ms - b.entry_ms) / MINUTE_MS),
        "entry": b.entry,
        "stop": b.stop,
        "target": b.target,
        "r_usd": r_usd,
        "rr_plan": (abs(b.target - b.entry) / r_usd) if (r_usd and b.target is not None) else None,
        "announce_utc": ms_iso(m.announce_ms),
        "announce_source": ann_src,
        "delay_min": None if (mc.fill_ms is None or m.announce_ms is None) else round((m.announce_ms - mc.fill_ms) / MINUTE_MS),
        "announced_before_move": mc.announced_before_move,
        "move_reason": mc.reason,
        "fav_05r_utc": ms_iso(mc.fav_ms),
        "adv_05r_utc": ms_iso(mc.adv_ms),
        "stop_hit_utc": ms_iso(mc.stop_ms),
        "target_hit_utc": ms_iso(mc.target_ms),
        "missing_bars": mc.missing_bars,
        "result_visible": m.result_visible_first,
        "result_visible_any": m.result_visible_any,
        "confidence": b.confidence,
        "n_members": len(m.members),
        "source": ",".join(sorted({t.source.removesuffix(".jsonl") for t in m.members})),
        "charts": ",".join(t.key for t in m.members),
        "posts": ",".join(sorted({t.post for t in m.members})),
        "best_chart": b.key,
        "live_on_stream": bool(live),
        "stream_ids": ",".join(t.key for t in live) or None,
        "note": b.note or None,
    }


def write_table(rows: list[dict], cache: Path) -> str:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq

        p = cache / "savage_trades.parquet"
        tmp = p.with_suffix(".tmp")
        pq.write_table(pa.Table.from_pylist(rows), tmp)
        tmp.replace(p)
        return str(p)
    except ImportError:
        p = cache / "savage_trades.csv"
        with p.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        return str(p)


def summary(stats: collections.Counter, trades: list[Trade], merged: list[Merged], rows: list[dict], bars_stats) -> list[str]:
    out = ["== inputs"]
    out += [f"  {k}: {v}" for k, v in sorted(stats.items())]
    out.append(f"  trade rows used: {len(trades)}  -> merged trades: {len(merged)}")
    out.append(f"  merged groups with >1 member: {sum(len(m.members) > 1 for m in merged)}")
    for grp, sel in (("BTC", lambda r: r["is_btc"]), ("alts", lambda r: not r["is_btc"])):
        rs = [r for r in rows if sel(r)]
        out.append(f"== {grp}: {len(rs)} trades")
        if not rs:
            continue
        out.append("  side: " + str(dict(collections.Counter(r["side"] for r in rs))))
        out.append("  venue: " + str(dict(collections.Counter(r["venue_symbol"] for r in rs))))
        n_stop, n_target = sum(r["stop"] is not None for r in rs), sum(r["target"] is not None for r in rs)
        out.append(f"  with stop: {n_stop}, with target: {n_target}")
        out.append("  result_visible (first post): " + str(dict(collections.Counter(str(r["result_visible"]) for r in rs))))
        out.append("  announced_before_move: " + str(dict(collections.Counter(str(r["announced_before_move"]) for r in rs))))
        out.append("  move_reason: " + str(dict(collections.Counter(r["move_reason"] for r in rs))))
        ct = collections.Counter((str(r["result_visible"]), str(r["announced_before_move"])) for r in rs)
        out.append("  cross (result_visible, announced_before_move): " + str(dict(sorted(ct.items()))))
        out.append("  source: " + str(dict(collections.Counter(r["source"] for r in rs))))
        lv = [r for r in rs if r["live_on_stream"]]
        out.append(
            f"  live on stream: {len(lv)} (merged with a post/snapshot: {sum(r['n_members'] > 1 for r in lv)}); "
            "announced_before_move: " + str(dict(collections.Counter(str(r["announced_before_move"]) for r in lv)))
        )
        out.append("  live move_reason: " + str(dict(collections.Counter(r["move_reason"] for r in lv))))
        fm = sorted(r["fill_minus_read_min"] for r in lv if r["fill_minus_read_min"] is not None)
        if fm:
            out.append(f"  live fill - read time, min: {fm}")
        for r in lv:
            out.append(
                f"  LIVE {r['entry_time_utc']} {r['side']:5} e {r['entry']} s {r['stop']} fill {r['fill_time_utc']} "
                f"ann {r['announce_utc']} ({r['announce_source']}) before={r['announced_before_move']} "
                f"fav {r['fav_05r_utc']} adv {r['adv_05r_utc']} [{r['charts']}]"
            )
        per_month = collections.Counter(r["entry_time_utc"][:7] for r in rs)
        out.append("  per month: " + str(dict(sorted(per_month.items()))))
        d = sorted(r["delay_min"] for r in rs if r["delay_min"] is not None)
        if d:
            out.append(f"  delay fill->post, min: median {d[len(d) // 2]}, p10 {d[len(d) // 10]}, p90 {d[9 * len(d) // 10]}")
        ab = [r for r in rs if r["announced_before_move"]]
        for r in ab:
            out.append(
                f"  BEFORE: {r['entry_time_utc']} {r['side']} entry {r['entry']} stop {r['stop']} "
                f"post {r['announce_utc']} ({r['announce_source']}) "
                f"delay {r['delay_min']} min, first fav {r['fav_05r_utc']} adv {r['adv_05r_utc']} charts {r['charts']}"
            )
    out.append("== bars: " + str(dict(bars_stats)))
    return out


async def check_all(bars: Bars | None, merged: list[Merged]) -> list[dict]:
    rows, t0 = [], time.time()
    try:
        for i, m in enumerate(merged):
            mc, venue = await check_one(bars, m)
            rows.append(row_of(i, m, mc, venue))
            if (i + 1) % 20 == 0:
                print(f"  {i + 1}/{len(merged)} {time.time() - t0:.0f}s rss {rss_mb():.0f} MB", flush=True)
    finally:
        if bars is not None and bars.rt is not None:
            await bars.rt.aclose()
    return rows


def run(a: argparse.Namespace) -> None:
    cache, sdir = Path(a.cache_dir).expanduser(), Path(a.savage_dir).expanduser()
    trades, stats = load_trades(sdir)
    st_trades, st_stats = load_stream_trades(Path(a.stream_trades))
    trades += st_trades
    stats.update(st_stats)
    merged = merge_duplicates(trades)
    if a.limit:
        merged = merged[: a.limit]
    print(f"trades {len(trades)} merged {len(merged)} rss {rss_mb():.0f} MB", flush=True)
    bars = None
    if not a.no_net or (cache / "k1m").exists():
        rt = None
        if not a.no_net:
            from tradedesk.server import build_server

            _, rt = build_server()
            logging.getLogger("httpx").setLevel(logging.WARNING)
        bars = Bars(rt, cache, a.no_net)
    t0 = time.time()
    rows = asyncio.run(check_all(bars, merged))
    path = write_table(rows, cache)
    with (cache / "savage_trades_members.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "trade_id",
                "chart",
                "post",
                "source",
                "side",
                "entry",
                "stop",
                "entry_time_utc",
                "announce_utc",
                "result_visible",
                "confidence",
            ]
        )
        for i, m in enumerate(merged):
            for t in m.members:
                w.writerow(
                    [
                        i,
                        t.key,
                        t.post,
                        t.source,
                        t.side,
                        t.entry,
                        t.stop,
                        ms_iso(t.entry_ms),
                        ms_iso(t.announce_ms),
                        t.result_visible,
                        t.confidence,
                    ]
                )
    lines = summary(stats, trades, merged, rows, bars.stats if bars else {})
    lines.append(f"table: {path}  rows {len(rows)}  peak rss {rss_mb():.0f} MB  {time.time() - t0:.0f}s")
    if not a.limit:
        (cache / "savage_trades_summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cache-dir", default=str(Path.home() / ".cache/tradedesk-agents/savage"))
    ap.add_argument("--savage-dir", default=str(Path.home() / ".cache/tradedesk-agents/savage"))
    ap.add_argument(
        "--stream-trades",
        default=str(Path(__file__).resolve().parents[1] / "docs/verification/2026-12-20-savage-stream-trades.csv"),
        help="curated csv of positions opened live on his streams",
    )
    ap.add_argument("--no-net", action="store_true", help="use cached 1m bars only")
    ap.add_argument("--limit", type=int, default=0, help="only the first N merged trades (smoke)")
    a = ap.parse_args()
    run(a)


if __name__ == "__main__":
    main()
