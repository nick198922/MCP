"""How many independent bets sit in simultaneously open demo positions of one setup (weekly audit 22.12, S16).

Pure functions, no I/O; ``now_ms`` is a parameter. Registration: IDEA-20261030-demo-setups-depth, item «S16 — скільки
незалежних ставок у одночасно відкритих позиціях».

A position is a demo row with status 'open' or 'closed' and ``opened_ts <= now``; its interval is
``[opened_ts, end)`` where ``end`` is ``closed_ts`` for a row closed by ``now`` and ``now`` otherwise, so nothing after
``now`` can change a result. Two positions of the same side overlap when ``o_a < e_b and o_b < e_a`` (touching ends do
not). A cluster is a connected component of the overlap graph within a side. R is ``r_multiple`` (risk units of the
trade, not of capital).
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

GOLD = ("PAXG", "XAUT")
POSITION_STATUSES = ("open", "closed")


def _num(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def coin(symbol: Any) -> str:
    return str(symbol or "").split("/")[0].split(":")[0].upper()


def is_gold(symbol: Any) -> bool:
    return coin(symbol) in GOLD


def positions(trades: Iterable[Mapping[str, Any]], now_ms: int, *, setup: str = "S16", gold: bool = False) -> list[dict[str, Any]]:
    """Position intervals as of ``now_ms``, sorted by open time (then link_id)."""
    out: list[dict[str, Any]] = []
    for t in trades:
        if str(t.get("setup")) != setup or str(t.get("status")) not in POSITION_STATUSES:
            continue
        if is_gold(t.get("symbol")) and not gold:
            continue
        o = _num(t.get("opened_ts"))
        if o is None or o > now_ms:
            continue
        c = _num(t.get("closed_ts"))
        closed = str(t.get("status")) == "closed" and c is not None and c <= now_ms
        end = int(c) if closed else int(now_ms)
        r = _num(t.get("r_multiple")) if closed else None
        out.append(
            {
                "link_id": str(t.get("link_id")),
                "coin": coin(t.get("symbol")),
                "side": str(t.get("side")),
                "timeframe": str(t.get("timeframe")),
                "signal_ts": _num(t.get("signal_ts")),
                "open": int(o),
                "end": max(end, int(o)),
                "closed": closed,
                "r": r,
            }
        )
    out.sort(key=lambda p: (p["open"], p["link_id"]))
    return out


def overlaps(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return a["open"] < b["end"] and b["open"] < a["end"]


def concurrent_counts(pos: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """For each closed trade with R: how many other positions of the same side overlap it."""
    out: dict[str, int] = {}
    for p in pos:
        if not p["closed"] or p["r"] is None:
            continue
        out[p["link_id"]] = sum(1 for q in pos if q is not p and q["side"] == p["side"] and overlaps(p, q))
    return out


def clusters(pos: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """Connected components of the overlap graph per side (interval sweep), ordered by first open time."""
    out: list[list[dict[str, Any]]] = []
    for side in sorted({p["side"] for p in pos}):
        cur: list[dict[str, Any]] = []
        reach = -math.inf
        for p in sorted((p for p in pos if p["side"] == side), key=lambda p: (p["open"], p["link_id"])):
            if cur and p["open"] < reach:
                cur.append(dict(p))
                reach = max(reach, p["end"])
            else:
                if cur:
                    out.append(cur)
                cur, reach = [dict(p)], p["end"]
        if cur:
            out.append(cur)
    out.sort(key=lambda c: (c[0]["open"], c[0]["side"]))
    return out


def cluster_of(pos: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """{link_id: index of its cluster in ``clusters(pos)``}: the cluster label of each position (open ones included, so
    an open position still bridges closed ones), for a bootstrap clustered by «overlap in time + side»."""
    return {str(p["link_id"]): i for i, c in enumerate(clusters(pos)) for p in c}


def peak_open(
    pos: Sequence[Mapping[str, Any]], side: str | None = None, lo: int | None = None, hi: int | None = None
) -> tuple[int, int | None]:
    """Largest number of simultaneously open positions (one side or all) and the first moment it is reached.

    Closes are processed before opens at the same instant (half-open intervals). With ``lo``/``hi`` the count is
    taken only at moments in ``[lo, hi)``, including the level already open at ``lo``.
    """
    sel = [p for p in pos if (side is None or p["side"] == side) and p["end"] > p["open"]]
    moments = sorted({p["open"] for p in sel} | ({lo} if lo is not None else set()))
    best, when = 0, None
    for t in moments:
        if (lo is not None and t < lo) or (hi is not None and t >= hi):
            continue
        level = sum(1 for p in sel if p["open"] <= t < p["end"])
        if level > best:
            best, when = level, t
    return best, when


def icc_anova(groups: Sequence[Sequence[float]]) -> float | None:
    """One-way ANOVA intraclass correlation for unequal group sizes; None if undefined."""
    gs = [list(g) for g in groups if len(g) > 0]
    k = len(gs)
    n = sum(len(g) for g in gs)
    if k < 2 or n <= k:
        return None
    grand = sum(sum(g) for g in gs) / n
    means = [sum(g) / len(g) for g in gs]
    ssb = sum(len(g) * (m - grand) ** 2 for g, m in zip(gs, means, strict=True))
    ssw = sum((x - m) ** 2 for g, m in zip(gs, means, strict=True) for x in g)
    msb = ssb / (k - 1)
    msw = ssw / (n - k)
    n0 = (n - sum(len(g) ** 2 for g in gs) / n) / (k - 1)
    den = msb + (n0 - 1) * msw
    if den <= 0:
        return None
    return (msb - msw) / den


def pairwise_corr(groups: Sequence[Sequence[float]]) -> tuple[float | None, int]:
    """Pearson correlation over all ordered within-group pairs (each unordered pair twice); (corr, unordered pairs)."""
    xs: list[float] = []
    ys: list[float] = []
    for g in groups:
        for i, a in enumerate(g):
            for j, b in enumerate(g):
                if i != j:
                    xs.append(a)
                    ys.append(b)
    pairs = len(xs) // 2
    if pairs < 1:
        return None, 0
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None, pairs
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    return sxy / math.sqrt(sxx * syy), pairs


def kish_neff(sizes: Sequence[int], icc: float | None) -> float | None:
    """Kish effective n = N / (1 + (m_w - 1) * max(icc, 0)), m_w = sum(m^2) / sum(m)."""
    n = sum(sizes)
    if n <= 0 or icc is None:
        return None
    mw = sum(m * m for m in sizes) / n
    return n / (1 + (mw - 1) * max(icc, 0.0))


def reading(n_clusters: int, n: int) -> str:
    """Registered reading of n_c / N: <= 0.5 ✓, <= 0.8 ≈, else ✗; ◯ without trades."""
    if n <= 0:
        return "◯"
    q = n_clusters / n
    return "✓" if q <= 0.5 else ("≈" if q <= 0.8 else "✗")


def _mean_sd_se(xs: Sequence[float]) -> dict[str, float | int | None]:
    n = len(xs)
    if n == 0:
        return {"n": 0, "sum": 0.0, "mean": None, "sd": None, "se": None}
    sd = statistics.stdev(xs) if n > 1 else None
    return {"n": n, "sum": sum(xs), "mean": sum(xs) / n, "sd": sd, "se": None if sd is None else sd / math.sqrt(n)}


def _utc_day(ms: float | None) -> str | None:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")


def summary(pos: Sequence[Mapping[str, Any]], side: str | None = None) -> dict[str, Any]:
    """All registered numbers for one side (or both, clusters stay per side)."""
    sel = [p for p in pos if side is None or p["side"] == side]
    conc = concurrent_counts(sel)
    cl = clusters(sel)
    closed_groups = [[p["r"] for p in c if p["closed"] and p["r"] is not None] for c in cl]
    with_closed = [(c, g) for c, g in zip(cl, closed_groups, strict=True) if g]
    rs = [r for _, g in with_closed for r in g]
    sizes = [len(g) for _, g in with_closed]
    icc = icc_anova([g for _, g in with_closed])
    corr, pairs = pairwise_corr([g for _, g in with_closed])
    multi = sum(1 for m in sizes if m >= 2)
    n, nc = len(rs), len(with_closed)
    neff = kish_neff(sizes, icc)
    biggest = max(with_closed, key=lambda cg: (len(cg[1]), -cg[0][0]["open"]), default=None)
    return {
        "n": n,
        "n_clusters": nc,
        "ratio": None if n == 0 else nc / n,
        "reading": reading(nc, n),
        "conc_dist": dict(sorted(Counter(conc.values()).items())),
        "conc_mean": None if not conc else sum(conc.values()) / len(conc),
        "conc_share_any": None if not conc else sum(1 for v in conc.values() if v >= 1) / len(conc),
        "size_dist": dict(sorted(Counter(sizes).items())),
        "incomplete": sum(1 for c, _ in with_closed if any(not p["closed"] for p in c)),
        "open_only_clusters": sum(1 for c, g in zip(cl, closed_groups, strict=True) if not g),
        "biggest": None
        if biggest is None
        else {
            "side": biggest[0][0]["side"],
            "start": min(p["open"] for p in biggest[0]),
            "end": max(p["end"] for p in biggest[0]),
            "size": len(biggest[1]),
            "positions": len(biggest[0]),
        },
        "signal_days": len({_utc_day(p["signal_ts"]) for c, _ in with_closed for p in c if p["closed"] and p["r"] is not None} - {None}),
        "per_trade": _mean_sd_se(rs),
        "per_cluster": _mean_sd_se([sum(g) / len(g) for _, g in with_closed]),
        "icc": icc,
        "corr": corr,
        "pairs": pairs,
        "multi_clusters": multi,
        "unreliable": multi < 3,
        "neff": neff,
        "need_30_clusters": None if nc == 0 else math.ceil(30 * n / nc),
        "need_30_kish": None if not neff else math.ceil(30 * n / neff),
    }
