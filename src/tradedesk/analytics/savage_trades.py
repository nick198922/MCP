"""Clean table of Savage Traderrr's published trades (card IDEA-20261219-savage-system, item 1).

Pure functions, no I/O. Input rows are the chart-reading records of ``EXTRACT-BRIEF.md`` (one line per position
box) plus the time the post became public (``announce_ms``). Two steps:

1. ``merge_duplicates``: the same trade re-posted on several charts is merged (same asset and side, entry within a
   relative tolerance, entry times within a window, or an explicit ``same as <id>`` note).
2. ``move_check``: on 1-minute bars of the trade's venue, find the entry fill near the read entry time and the first
   bar where price moved 0.5R away from the entry in EITHER direction (R = |entry - stop|). The trade counts as
   "announced before the move" only if that bar opened at or after the announcement (a move inside the announcement
   minute counts as before it: conservative).

Bars are ``(open_ms, high, low)`` tuples, oldest first. Prices in quote units (USDT); times in epoch ms (UTC).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

MINUTE_MS = 60_000
CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}
_SAME_AS = re.compile(r"same as\s+([A-Za-z0-9]{6,10})")


def asset_of(symbol: str) -> str:
    """``BYBIT:BTCUSDT.P`` -> ``BTC``; ``BINANCE:ETHUSDT`` -> ``ETH``. Unknown shapes are returned upper-cased."""
    s = symbol.split(":")[-1].upper()
    s = s.removesuffix(".P")
    for q in ("USDT", "USDC", "USD", "PERP"):
        if s.endswith(q) and len(s) > len(q):
            return s[: -len(q)]
    return s


def same_as_ids(note: str | None) -> list[str]:
    """Chart ids named in a ``same as <id>`` note."""
    return _SAME_AS.findall(note or "")


@dataclass
class Trade:
    """One position box read from one chart. ``entry_ms`` and ``precision_min`` come from the chart's time axis."""

    key: str  # "<chart id>#<n>"
    chart: str
    post: str
    asset: str
    venue_symbol: str
    side: str  # "long" | "short"
    entry: float
    stop: float | None
    target: float | None
    entry_ms: int
    precision_min: int
    announce_ms: int | None  # None = no known announcement (stream trade with no spoken entry in the notes)
    result_visible: bool | None
    confidence: str
    source: str
    note: str = ""
    announce_source: str = ""  # "post" | "live post" | "upload" (no public post known) | "stream" (said live)
    # opened live on a stream: attempts of one stream never merge with each other, and an on-air member with a stop is
    # its group's best (the fill time was seen on air; snapshots read it from a coarse time axis)
    on_air: bool = False


@dataclass
class Merged:
    """One trade after merging its re-posts. Values come from the best-read member (confidence, then precision)."""

    members: list[Trade]
    best: Trade
    announce_ms: int | None  # earliest known announcement of any member
    result_visible_first: bool | None  # as read on the earliest post(s)
    result_visible_any: bool | None
    extra: dict[str, Any] = field(default_factory=dict)


def _close(a: Trade, b: Trade, price_tol: float, min_window_min: int) -> bool:
    if a.asset != b.asset or a.side != b.side:
        return False
    if abs(a.entry - b.entry) > price_tol * max(a.entry, b.entry):
        return False
    window = max(a.precision_min + b.precision_min, min_window_min) * MINUTE_MS
    return abs(a.entry_ms - b.entry_ms) <= window


def merge_duplicates(trades: Sequence[Trade], *, price_tol: float = 0.0015, min_window_min: int = 30) -> list[Merged]:
    """Union-find over trades: link pairs that are ``_close`` or tied by a ``same as`` note (same side, entry within
    0.5 %). Returns merged trades sorted by entry time. Membership is transitive, except that a link is refused when
    it would put two ``on_air`` trades of the same chart (two attempts opened on one stream) in one group.
    ``announce_ms`` of a group is the earliest known announcement; ``None`` when no member has one."""
    n = len(trades)
    parent = list(range(n))
    # charts with an ``on_air`` member in each group: two on-air trades of one chart never share a group
    excl: dict[int, set[str]] = {i: ({trades[i].chart} if trades[i].on_air else set()) for i in range(n)}

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri == rj or excl[ri] & excl[rj]:
            return
        lo, hi = min(ri, rj), max(ri, rj)
        parent[hi] = lo
        excl[lo] = excl[lo] | excl.pop(hi)

    by_chart: dict[str, list[int]] = {}
    for i, t in enumerate(trades):
        by_chart.setdefault(t.chart, []).append(i)
    for i in range(n):
        for j in range(i + 1, n):
            if _close(trades[i], trades[j], price_tol, min_window_min):
                union(i, j)
        for ref in same_as_ids(trades[i].note):
            cands = [
                j
                for j in by_chart.get(ref, [])
                if trades[j].side == trades[i].side
                and trades[j].asset == trades[i].asset
                and abs(trades[j].entry - trades[i].entry) <= 0.005 * trades[i].entry
            ]
            if cands:
                j = min(cands, key=lambda k: abs(trades[k].entry - trades[i].entry))
                union(i, j)
    groups: dict[int, list[Trade]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(trades[i])
    out = []
    for members in groups.values():
        members = sorted(members, key=lambda t: (t.announce_ms is None, t.announce_ms or 0, t.key))
        best = min(
            members,
            key=lambda t: (
                not (t.on_air and t.stop is not None),
                CONFIDENCE_RANK.get(t.confidence, 3),
                t.stop is None,
                t.precision_min,
                t.announce_ms is None,
                t.announce_ms or 0,
            ),
        )
        first_ms = members[0].announce_ms
        first = [t.result_visible for t in members if t.announce_ms == first_ms]
        known = [t.result_visible for t in members if t.result_visible is not None]
        out.append(
            Merged(
                members=members,
                best=best,
                announce_ms=first_ms,
                result_visible_first=_any_known(first),
                result_visible_any=any(known) if known else None,
            )
        )
    out.sort(key=lambda m: (m.best.entry_ms, m.best.key))
    return out


def _any_known(vals: Sequence[bool | None]) -> bool | None:
    known = [v for v in vals if v is not None]
    return any(known) if known else None


@dataclass
class MoveCheck:
    """Result of ``move_check``. Times are bar open times (ms); ``None`` = not reached in the bars given."""

    announced_before_move: bool | None
    reason: str
    fill_ms: int | None = None
    fav_ms: int | None = None  # first bar reaching entry + 0.5R in the trade's direction
    adv_ms: int | None = None  # first bar reaching entry - 0.5R (against the trade)
    stop_ms: int | None = None
    target_ms: int | None = None
    missing_bars: int = 0  # 1m gaps between the fill and the announcement


def move_check(
    bars: Sequence[tuple[int, float, float]],
    *,
    side: str,
    entry: float,
    stop: float | None,
    target: float | None,
    entry_ms: int,
    precision_min: int,
    announce_ms: int,
    touch_tol: float = 0.0003,
    move_r: float = 0.5,
) -> MoveCheck:
    """Was the trade announced before price moved ``move_r`` R from the entry (either direction)?

    The fill is the first bar opening within ``entry_ms ± (precision_min + 1)`` minutes whose range contains the entry
    (± ``touch_tol`` relative). The scan runs from the fill bar on; the fill bar itself counts (intra-bar order is
    unknown). Result ``None`` when there is no stop, no fill, or the bars stop before the announcement without a move.
    Only bars opening before ``max(announce_ms, first move)`` can change the flag."""
    if side not in ("long", "short"):
        return MoveCheck(None, f"bad side {side!r}")
    if stop is None or stop == entry:
        return MoveCheck(None, "no stop on the chart: R undefined")
    if (side == "long") != (stop < entry):
        return MoveCheck(None, "stop on the wrong side of the entry")
    sgn = 1.0 if side == "long" else -1.0
    r = abs(entry - stop)
    fav_lvl, adv_lvl = entry + sgn * move_r * r, entry - sgn * move_r * r
    tol = touch_tol * entry
    lo_ms = entry_ms - (precision_min + 1) * MINUTE_MS
    hi_ms = entry_ms + (precision_min + 1) * MINUTE_MS
    fill_i = None
    for i, (t, h, low) in enumerate(bars):
        if t < lo_ms:
            continue
        if t > hi_ms:
            break
        if low - tol <= entry <= h + tol:
            fill_i = i
            break
    if fill_i is None:
        return MoveCheck(None, f"entry not touched within ±{precision_min + 1} min of the read time")
    res = MoveCheck(None, "", fill_ms=int(bars[fill_i][0]))
    prev_t = None
    for t, h, low in bars[fill_i:]:
        if prev_t is not None and t < announce_ms and t - prev_t > MINUTE_MS:
            res.missing_bars += int((t - prev_t) // MINUTE_MS) - 1
        prev_t = t
        hi_fav = h >= fav_lvl if sgn > 0 else low <= fav_lvl
        hi_adv = low <= adv_lvl if sgn > 0 else h >= adv_lvl
        if hi_fav and res.fav_ms is None:
            res.fav_ms = int(t)
        if hi_adv and res.adv_ms is None:
            res.adv_ms = int(t)
        if res.stop_ms is None and (low <= stop if sgn > 0 else h >= stop):
            res.stop_ms = int(t)
        if target is not None and res.target_ms is None and (h >= target if sgn > 0 else low <= target):
            res.target_ms = int(t)
    moves = [x for x in (res.fav_ms, res.adv_ms) if x is not None]
    first_move = min(moves) if moves else None
    last_bar = int(bars[-1][0])
    if first_move is not None and first_move < announce_ms:
        res.announced_before_move = False
        res.reason = "price moved 0.5R before the post"
    elif first_move is not None:
        res.announced_before_move = True
        res.reason = "post before the 0.5R move"
    elif last_bar + MINUTE_MS >= announce_ms:
        res.announced_before_move = True
        res.reason = "no 0.5R move up to the post"
    else:
        res.reason = "bars end before the post, no move seen"
    return res
