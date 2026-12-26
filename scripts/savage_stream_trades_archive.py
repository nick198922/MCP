"""Extend the curated stream-trades csv with BTC positions opened on air from the full stream archive (item A).

Card: docs/ideas/IDEA-20261219-savage-system.md, item 4, amendment of 26.12 (6). Counts only: no factor, no AUC.

The curated csv (docs/verification/2026-12-20-savage-stream-trades.csv, 34 streams) predates the archive notes; this
script appends machine-read rows for streams NOT in it, from ``<streams-dir>/<id>/notes.json`` (``live_trades``), under
rules fixed before any factor value:
  * asset BTC, ``opened_on_stream`` is True (the csv's definition: one row per position opened on a stream);
  * the entry time carries a full date: the first ``YYYY-MM-DDTHH:MM`` in ``entry_time_utc`` (rows with a bare clock
    time or no time are dropped and counted);
  * precision (minutes): a range ``a..b`` / ``a-b`` -> its width (entry time = a, so t0 never moves past the read
    time); a single minute marked ``~`` / ``≈`` / ``approx`` -> 2; otherwise 1;
  * the entry price is the first number 10 000 .. 300 000 in ``entry_price`` / ``entry`` (else dropped and counted);
    the stop the first such number in ``stop`` (else empty, then no fill check and t0 = the read minute);
  * symbol: ``BYBIT:BTCUSDT.P`` when the venue text names Bybit, ``BINANCE:BTCUSDT`` when it says spot, else
    ``BINANCE:BTCUSDT.P`` (the proxy the table uses for charts without a venue).
Rules added after critic B review of 26.12, before any factor value: a time / price / stop field whose text (after
leading spaces) starts with ``null`` or ``not legible`` is missing (the annotator declined to give a value; numbers
after it are candidates, not readings); a time field that starts with ``between`` / ``між`` (optionally after ``~`` /
``≈``) is the range from the first clock time after it to the first clock time after the following ``and`` / ``і`` /
``та``: entry time = range start, precision = its width (a ``between`` inside parentheses after a time read first, e.g.
video timestamps, is not a range).
Notes are untrusted text, read as data only.

Usage:
  uv run python scripts/savage_stream_trades_archive.py [--streams-dir ~/.cache/tradedesk-agents/savage/streams] \
      [--out docs/verification/2026-12-26-savage-stream-trades-archive.csv]
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import savage_rules_rollup as rr  # noqa: E402

CURATED = ROOT / "docs/verification/2026-12-20-savage-stream-trades.csv"
FIELDS = [
    "stream_id",
    "n",
    "symbol",
    "side",
    "entry",
    "stop",
    "target",
    "entry_time_utc",
    "entry_time_precision_min",
    "announce_utc",
    "announce_mark",
    "confidence",
    "note",
]
_ISO = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})(?::\d{2})?Z?(?:\s*(?:\.\.|-|–|—)\s*(?:\d{4}-\d{2}-\d{2}[T ])?(\d{2}):(\d{2}))?")
_APPROX = re.compile(r"[~≈]|approx", re.IGNORECASE)
_NUM = re.compile(r"(?<![\d.])(\d{1,3}(?:[ ,  ]\d{3})+(?:\.\d+)?|\d{5,6}(?:\.\d+)?)(?![\d])")

_NULL = re.compile(r"\s*(?:null|not legible)\b", re.IGNORECASE)
_BETWEEN = re.compile(r"\s*[~≈]?\s*(?:between|між)\b", re.IGNORECASE)
_AND = re.compile(r"\b(?:and|і|та)\b", re.IGNORECASE)
_CLOCK = re.compile(r"(?<![\d:])(?:(\d{4}-\d{2}-\d{2})[T ])?(\d{2}):(\d{2})(?::\d{2})?")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def is_null(raw: object) -> bool:
    """True when the annotator marked the field as missing (text starts with ``null`` / ``not legible``)."""
    return isinstance(raw, str) and _NULL.match(raw) is not None


def price_field(raw: object) -> float | None:
    return None if is_null(raw) else first_price(raw)


def between_time(raw: object, day: str = "") -> tuple[str, int] | None:
    """A leading ``between X and Y`` -> (``YYYY-MM-DDTHH:MM`` of X, width X..Y in minutes); ``day`` for bare clocks."""
    if not isinstance(raw, str):
        return None
    m = _BETWEEN.match(raw)
    if not m:
        return None
    x = _CLOCK.search(raw, m.end())
    if not x:
        return None
    andm = _AND.search(raw, x.end())
    y = _CLOCK.search(raw, andm.end()) if andm else None
    if not y:
        return None
    d = x.group(1) or day
    if not _DAY.fullmatch(d or ""):
        return None
    hx, mx, hy, my = int(x.group(2)), int(x.group(3)), int(y.group(2)), int(y.group(3))
    if max(hx, hy) > 23 or max(mx, my) > 59:
        return None
    width = (hy * 60 + my) - (hx * 60 + mx)
    if width < 0:
        return None
    return f"{d}T{hx:02d}:{mx:02d}", max(width, 1)


def first_price(raw: object, lo: float = 10_000, hi: float = 300_000) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) if lo <= raw <= hi else None
    if not isinstance(raw, str):
        return None
    for m in _NUM.finditer(raw):
        v = float(re.sub(r"[ ,  ]", "", m.group(1)))
        if lo <= v <= hi:
            return v
    return None


def entry_time(raw: object) -> tuple[str, int] | None:
    """(``YYYY-MM-DDTHH:MM``, precision minutes) or None."""
    if not isinstance(raw, str):
        return None
    m = _ISO.search(raw)
    if not m:
        return None
    day, hh, mm = m.group(1), int(m.group(2)), int(m.group(3))
    if hh > 23 or mm > 59:
        return None
    if m.group(4) is not None:
        width = (int(m.group(4)) * 60 + int(m.group(5))) - (hh * 60 + mm)
        if width < 0:
            return None
        prec = max(width, 1)
    else:
        prec = 2 if _APPROX.search(raw[: m.start() + 1]) or _APPROX.search(raw[m.end() : m.end() + 3]) else 1
    return f"{day}T{hh:02d}:{mm:02d}", prec


def read_time(raw: object, day: str) -> tuple[tuple[str, int] | None, str]:
    """Entry time of one archive row under the module rules -> ((time, precision) or None, how it was read)."""
    if not isinstance(raw, str) or is_null(raw):
        return None, ""
    if _BETWEEN.match(raw):
        et = between_time(raw, day)
        return et, f"time 'between X and Y' read as a range: {et is not None}"
    et = entry_time(raw)
    if et is None and _DAY.fullmatch(day):
        # bare clock time ('15:51', '~14:12..14:18'): the stream's own UTC date (streams sit inside the day)
        et = entry_time(re.sub(r"(?<![\d:])(\d{2}:\d{2})", day + r"T\1", raw, count=1))
        if et is not None:
            return et, "time from the stream date + clock"
    return et, ""


def symbol_of(t: dict) -> str:
    txt = " ".join(str(t.get(k) or "") for k in ("exchange", "venue", "instrument")).lower()
    if "bybit" in txt:
        return "BYBIT:BTCUSDT.P"
    if "spot" in txt:
        return "BINANCE:BTCUSDT"
    return "BINANCE:BTCUSDT.P"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--streams-dir", type=Path, default=rr.DEFAULT_STREAMS)
    ap.add_argument("--out", type=Path, default=ROOT / "docs/verification/2026-12-26-savage-stream-trades-archive.csv")
    a = ap.parse_args()
    curated = list(csv.DictReader(CURATED.open(newline="")))
    have = {r["stream_id"] for r in curated}
    stats: collections.Counter = collections.Counter()
    new: list[dict] = []
    for p in sorted(a.streams_dir.glob("*/notes.json")):
        sid = p.parent.name
        if sid in have:
            stats["streams already curated"] += 1
            continue
        stats["streams new"] += 1
        notes = json.loads(p.read_text())
        lt = notes.get("live_trades")
        for i, t in enumerate(lt if isinstance(lt, list) else []):
            if not isinstance(t, dict):
                continue
            if rr.norm_asset(next((t[k] for k in rr.ASSET_KEYS if t.get(k)), None)) != "BTC":
                continue
            stats["BTC trades"] += 1
            if t.get("opened_on_stream") is not True:
                stats["dropped: not opened on stream"] += 1
                continue
            side = rr.norm_side(t.get("side"))
            if side not in ("long", "short"):
                stats["dropped: side"] += 1
                continue
            raw_t = t.get("entry_time_utc") or t.get("entry_utc")
            sday = str(notes.get("date") or "")[:10]
            for k in ("entry_time_utc", "entry_utc", "entry_price", "entry", "stop"):
                if is_null(t.get(k)):
                    stats[f"field marked null / not legible -> missing: {k}"] += 1
            et, how = read_time(raw_t, sday)
            if how:
                stats[how] += 1
            if et is None:
                stats["dropped: no full date-time"] += 1
                continue
            entry = price_field(t.get("entry_price")) or price_field(t.get("entry"))
            if entry is None:
                stats["dropped: no entry price"] += 1
                continue
            stop = price_field(t.get("stop"))
            n = t.get("n") if isinstance(t.get("n"), int) else i + 1
            new.append(
                {
                    "stream_id": sid,
                    "n": n,
                    "symbol": symbol_of(t),
                    "side": side,
                    "entry": entry,
                    "stop": "" if stop is None else stop,
                    "target": "",
                    "entry_time_utc": et[0],
                    "entry_time_precision_min": et[1],
                    "announce_utc": "",
                    "announce_mark": "",
                    "confidence": "low",
                    "note": "archive notes, machine-read (savage_stream_trades_archive.py)",
                }
            )
            stats[f"kept: precision <= 5 min {et[1] <= 5}"] += 1
    a.out.parent.mkdir(parents=True, exist_ok=True)
    with a.out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(curated)
        w.writerows(new)
    for k, v in sorted(stats.items()):
        print(f"  {k}: {v}")
    months = collections.Counter(r["entry_time_utc"][:7] for r in new)
    print("  kept by month:", dict(sorted(months.items())))
    print(f"wrote {a.out}: curated {len(curated)} + archive {len(new)} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
