"""The one-off review of S3 on its first 100 closed demo trades (owner decision Q-20261030-3, answer 2A of 31.10).

Pure functions, no I/O. The registration lives in ``docs/ideas/IDEA-20261030-demo-setups-depth.md`` (section
«Попередня реєстрація: перегляд S3 на 100 угодах»), the numbers in ``docs/CHECKPOINT-2026-11-30.md`` (row «Демо S3 v3»
and «Смуги n 50 / 100»): the S3 passport band of the mean R of 100 trades (demo list, top-100 and >= $5M, OOS) is
i.i.d. -0.299 .. +0.157 and sliding -0.418 .. +0.307 (p5 .. p95). The rule: the mean R of the first 100 closed trades
strictly below -0.418 -> drop S3 from the demo; strictly above +0.307 -> not evidence of an edge but a separate card
with a pre-registration; otherwise S3 stays an execution control. The rule is applied once.

The sample: closed S3 demo trades whose ``version`` tag is empty (the first 33 and the untagged epochs) or ``v3`` -
every S3 trade the demo has run so far - ordered by (close time, open time, link id), the first 100. A trade without a
close time or without ``r_multiple`` cannot be ordered or measured and is left out (the run lists it). Trades closed
after the 100th never change the selection.

R is ``r_multiple`` of the demo journal (venue P&L with fees and funding / risk from the fill), per trade risk, not on
capital. It equals ``r_demo`` of ``analytics/demo_vs_backtest`` (the metric of the CHECKPOINT row).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from typing import Any

SETUP = "S3"
REVIEW_N = 100
# docs/CHECKPOINT-2026-11-30.md, «Смуги n 50 / 100», row S3 (scripts/verify_band_n.py S3, 10 000 draws, seed 20261030)
BAND_IID_N100: tuple[float, float] = (-0.299, 0.157)
BAND_SLIDING_N100: tuple[float, float] = (-0.418, 0.307)
DROP_FLOOR = BAND_SLIDING_N100[0]  # -0.418: below -> drop S3 (Q-20261030-3)
CARD_CEILING = BAND_SLIDING_N100[1]  # +0.307: above -> a separate card with a pre-registration, not an edge
REVIEW_TAGS = frozenset({"", "v3"})  # the version tags in the review; another tag (a future S3 version) is not
GOLD = frozenset({"XAUT", "PAXG"})  # gold tokens (weekly audit 01.12): descriptive row without them

DECISION_EARLY = "рано"
DECISION_DROP = "зняти S3 з демо"
DECISION_CARD = "окрема картка з передреєстрацією (не доказ переваги)"
DECISION_KEEP = "S3 лишається контролем виконання"


def _num(x: Any) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def tag(row: Mapping[str, Any]) -> str:
    """The ``version`` column as text; NULL -> ''."""
    v = row.get("version")
    return "" if v is None else str(v)


def in_review(row: Mapping[str, Any]) -> bool:
    """A closed S3 trade of the review population: setup S3, status closed, a close time, an R, tag '' or v3."""
    return (
        row.get("setup", SETUP) == SETUP
        and row.get("status", "closed") == "closed"
        and row.get("closed_ts") is not None
        and _num(row.get("r_multiple")) is not None
        and tag(row) in REVIEW_TAGS
    )


def order_key(row: Mapping[str, Any]) -> tuple[int, int, str]:
    """Close time, then open time, then the venue link id: a total order, so ties at one close ms are mechanical."""
    return int(row["closed_ts"]), int(row.get("opened_ts") or 0), str(row.get("link_id") or "")


def first_n(
    rows: list[Mapping[str, Any]], n: int = REVIEW_N, keep: Callable[[Mapping[str, Any]], bool] | None = None
) -> list[Mapping[str, Any]]:
    """The first ``n`` review trades in ``order_key`` order; all of them when there are fewer. ``keep`` is the review
    population (``in_review`` of S3 by default; another setup's review passes its own, e.g. ``s38_demo_review``)."""
    keep = in_review if keep is None else keep
    return sorted((r for r in rows if keep(r)), key=order_key)[:n]


def same_second(rows: list[Mapping[str, Any]], ms: int) -> list[Mapping[str, Any]]:
    """Review trades closed in the same UTC second as ``ms`` (descriptive: ``order_key`` still decides the sample)."""
    return sorted((r for r in rows if in_review(r) and int(r["closed_ts"]) // 1000 == ms // 1000), key=order_key)


def sample_hash(rows: list[Mapping[str, Any]]) -> str:
    """sha1 (12 hex) of the sorted link ids: the run prints it, the report quotes it."""
    return hashlib.sha1("|".join(sorted(str(r["link_id"]) for r in rows)).encode()).hexdigest()[:12]


def mean_r(rows: list[Mapping[str, Any]]) -> float | None:
    v = [x for x in (_num(r.get("r_multiple")) for r in rows) if x is not None]
    return sum(v) / len(v) if v else None


def decision(mean: float | None, n: int) -> str:
    """Q-20261030-3 on the first ``REVIEW_N`` trades: strict inequalities, a mean equal to a floor stays inside."""
    if mean is None or n < REVIEW_N:
        return DECISION_EARLY
    if mean < DROP_FLOOR:
        return DECISION_DROP
    if mean > CARD_CEILING:
        return DECISION_CARD
    return DECISION_KEEP


def band_label(mean: float) -> str:
    """Descriptive position against the n 100 bands (the decision band is the wider sliding one)."""
    if BAND_IID_N100[0] <= mean <= BAND_IID_N100[1]:
        return "✓ всередині i.i.d.-смуги n 100"
    if BAND_SLIDING_N100[0] <= mean <= BAND_SLIDING_N100[1]:
        return "≈ поза i.i.d., всередині ковзної n 100 (на межі, не аргумент)"
    return "✗ поза ковзною смугою n 100"


def base(symbol: Any) -> str:
    """'XAUT/USDT:USDT' -> 'XAUT'."""
    return str(symbol or "").split("/")[0].split(":")[0].upper()


def is_gold(row: Mapping[str, Any]) -> bool:
    return base(row.get("symbol")) in GOLD


def is_stop(row: Mapping[str, Any]) -> bool:
    return str(row.get("exit_reason") or "") == "stop"


# Descriptive groups (no decision): the 1d branch, 4h by side, without gold, by the kind of entry.
GROUPS: tuple[tuple[str, Any], ...] = (
    ("гілка 1d", lambda r: r.get("timeframe") == "1d"),
    ("4h лонги", lambda r: r.get("timeframe") == "4h" and r.get("side") == "long"),
    ("4h шорти", lambda r: r.get("timeframe") == "4h" and r.get("side") == "short"),
    ("без XAUT / PAXG", lambda r: not is_gold(r)),
    ("лише XAUT / PAXG", is_gold),
    ("вхід мейкер", lambda r: r.get("entry_kind") == "maker"),
    ("вхід тейкер", lambda r: r.get("entry_kind") == "taker"),
    ("вхід інший / невідомий", lambda r: r.get("entry_kind") not in ("maker", "taker")),
)


def without_top(rows: list[Mapping[str, Any]], k: int) -> list[Mapping[str, Any]]:
    """``rows`` without the ``k`` largest R (ties broken by ``order_key``)."""
    drop = {id(r) for r in sorted(rows, key=lambda r: (-(_num(r.get("r_multiple")) or 0.0), order_key(r)))[:k]}
    return [r for r in rows if id(r) not in drop]
