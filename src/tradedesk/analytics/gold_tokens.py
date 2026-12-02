"""Gold tokens (PAXG / XAUT) in the demo and passport samples: descriptive accounting (IDEA-20261030-demo-setups-depth,
item «токени золота PAXG / XAUT у вибірках демо і паспортів», weekly audit 01.12).

Pure functions, no I/O; time is a parameter. R is a decimal multiple of the trade's risk (1.0 = 1R). Nothing here
is a test of an edge of gold or of a setup: it splits a sample into gold / not gold and reports both.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

import numpy as np

GOLD = frozenset({"PAXG", "XAUT"})  # gold-backed tokens; the venue labels them crypto (Bybit symbolType)
QUOTES = ("USDT", "USDC", "USD")
SHARE_EPS = 1e-9  # |sum R| below this: the share of the sum is undefined


def base_of(symbol: Any) -> str:
    """Base coin of a venue symbol: 'XAUT/USDT:USDT' -> 'XAUT', 'PAXGUSDT' -> 'PAXG', 'paxg' -> 'PAXG'."""
    s = str(symbol or "").split("/")[0].split(":")[0].upper()
    for q in QUOTES:
        if s.endswith(q) and len(s) > len(q):
            return s[: -len(q)]
    return s


def is_gold(symbol: Any) -> bool:
    return base_of(symbol) in GOLD


def closed_before(rows: Iterable[Mapping[str, Any]], cutoff_ms: int) -> list[Mapping[str, Any]]:
    """Closed demo rows with a close strictly before ``cutoff_ms`` and a finite ``r_multiple``; nothing after the
    cutoff can enter, so the result at a cutoff never changes when later rows change."""
    out = []
    for r in rows:
        if r.get("status") != "closed" or r.get("closed_ts") is None or int(r["closed_ts"]) >= cutoff_ms:
            continue
        x = r.get("r_multiple")
        if x is None or not math.isfinite(float(x)):
            continue
        out.append(r)
    return out


@dataclass(frozen=True)
class GoldSplit:
    n_all: int
    n_gold: int
    n_without: int
    mean_all: float | None
    mean_without: float | None  # the primary row (registration 02.12)
    mean_gold: float | None
    sum_all: float
    sum_gold: float
    share_of_sum: float | None  # sum_gold / sum_all; None when |sum_all| < SHARE_EPS (sign of a share is then meaningless)
    delta: float | None  # mean_all - mean_without: how much gold moves the setup's mean


def _mean(v: Sequence[float]) -> float | None:
    return float(sum(v) / len(v)) if v else None


def gold_split(r: Sequence[float], gold: Sequence[bool]) -> GoldSplit:
    """Split R values by the gold flag; ``r`` and ``gold`` are aligned."""
    if len(r) != len(gold):
        raise ValueError("r and gold must have the same length")
    g = [float(x) for x, f in zip(r, gold, strict=True) if f]
    o = [float(x) for x, f in zip(r, gold, strict=True) if not f]
    a = [float(x) for x in r]
    s_all, s_gold = float(sum(a)), float(sum(g))
    m_all, m_wo = _mean(a), _mean(o)
    return GoldSplit(
        n_all=len(a),
        n_gold=len(g),
        n_without=len(o),
        mean_all=m_all,
        mean_without=m_wo,
        mean_gold=_mean(g),
        sum_all=s_all,
        sum_gold=s_gold,
        share_of_sum=None if abs(s_all) < SHARE_EPS else s_gold / s_all,
        delta=None if m_all is None or m_wo is None else m_all - m_wo,
    )


def cluster_mean_ci(
    values: Sequence[float], clusters: Sequence[Any], *, n_boot: int = 10_000, seed: int = 0, alpha: float = 0.05
) -> tuple[float, float] | None:
    """Percentile CI of the pooled mean, resampling whole clusters (e.g. the UTC day of the signal); None with fewer
    than 2 clusters."""
    if len(values) != len(clusters):
        raise ValueError("values and clusters must have the same length")
    keys = sorted({str(c) for c in clusters})
    if len(keys) < 2:
        return None
    idx = {k: i for i, k in enumerate(keys)}
    s = np.zeros(len(keys))
    n = np.zeros(len(keys))
    for v, c in zip(values, clusters, strict=True):
        s[idx[str(c)]] += float(v)
        n[idx[str(c)]] += 1
    rng = np.random.default_rng(seed)
    draw = rng.integers(0, len(keys), size=(n_boot, len(keys)))
    means = s[draw].sum(axis=1) / n[draw].sum(axis=1)
    return float(np.quantile(means, alpha / 2)), float(np.quantile(means, 1 - alpha / 2))


def mde(sd: float, n1: int, n0: int, *, alpha: float = 0.05, power: float = 0.80) -> float:
    """Two-sided minimal detectable difference of two means (normal approximation, i.i.d.), in the units of ``sd``;
    inf when a group is empty."""
    if n1 <= 0 or n0 <= 0:
        return math.inf
    z = NormalDist().inv_cdf(1 - alpha / 2) + NormalDist().inv_cdf(power)
    return z * sd * math.sqrt(1 / n1 + 1 / n0)


def materiality(s: GoldSplit, *, delta_floor: float = 0.05, share_floor: float = 0.25) -> str:
    """Registered label (02.12, before any R): 'суттєво' when gold moves the setup mean by at least ``delta_floor`` R
    or carries at least ``share_floor`` of |sum R|; 'несуттєво' otherwise; 'нема золота' without gold trades. A label of
    the bookkeeping, not a test."""
    if s.n_gold == 0:
        return "нема золота"
    big_delta = s.delta is not None and abs(s.delta) >= delta_floor
    big_share = s.share_of_sum is not None and abs(s.share_of_sum) >= share_floor
    return "суттєво" if big_delta or big_share else "несуттєво"
