"""The one-off review of S38 on its first 100 closed demo trades without gold (owner decision Q-20261112-1 «тримати,
перегляд на 100»; weekly audit 08.12).

Pure functions, no I/O; time is a parameter. The registration lives in ``docs/ideas/IDEA-20261030-demo-setups-depth.md``
(section «Попередня реєстрація: перегляд S38 на 100 угодах»), the band in ``docs/CHECKPOINT-2026-11-30.md`` (row «Демо
S38»; ``scripts/verify_band_n.py S38``, recomputed 09.12): the mean R of 100 trades of the S38 passport (OOS top-250 and
>= $1M, demo selection, cap 2 per bar, rule B; n 1012) is i.i.d. -0.220 .. +0.163 and sliding (913 windows) -0.373 ..
+0.333. The rule: the mean strictly below -0.373 -> «нижче»; strictly above +0.333 -> «вище» (not evidence of an edge);
otherwise, equality included -> «узгоджується». Only this decision on the first 100 is one-off; later S38 comparisons
follow the general demo rule of the CHECKPOINT.

The sample: closed S38 demo trades of version v5 (``ver``: the ``version`` tag or, untagged, the epoch of the open time,
``s12_demo_audit.traded_version``; the caller adds it) with a close time and a finite ``r_multiple``, **without PAXG /
XAUT** (``gold_tokens.is_gold``; rule of 02.12: the S38 passport excludes gold by construction), ordered by
``s3_demo_review.order_key`` (close time, open time, link id), the first 100. Trades closed after the 100th never change
the selection. R is ``r_multiple`` of the demo journal (venue P&L with fees and funding / risk from the fill) = ``r_demo``;
per trade risk, not on capital.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from tradedesk.analytics import gold_tokens
from tradedesk.analytics import s3_demo_review as s3r

SETUP = "S38"
VERSION = "v5"
REVIEW_N = 100
# docs/CHECKPOINT-2026-11-30.md, row «Демо S38» (scripts/verify_band_n.py S38, 10 000 draws, seed 20261030)
BAND_IID_N100: tuple[float, float] = (-0.220, 0.163)
BAND_SLIDING_N100: tuple[float, float] = (-0.373, 0.333)
FLOOR = BAND_SLIDING_N100[0]  # -0.373: strictly below -> «нижче»
CEILING = BAND_SLIDING_N100[1]  # +0.333: strictly above -> «вище» (not an edge)
# the cutoffs of the earlier looks (02.12 and 07.12 comparisons): seen / seen at 07.12 / new rows (UTC)
SEEN_BOUNDS_UTC: tuple[str, ...] = ("2026-12-02T14:00", "2026-12-07T17:00")
KNOWN_DAY = "2026-12-04"  # the signal day known before the registration (audit 08.12): its own descriptive row
SHARE_EPS = 1e-9

DECISION_EARLY = "рано: n < 100, рішення не виноситься"
DECISION_BELOW = "✗ нижче смуги рішення"
DECISION_ABOVE = "✗ вище смуги рішення (не доказ переваги)"
DECISION_INSIDE = "✓ узгоджується зі смугою рішення (тримати v5 як є)"


def _finite(x: Any) -> bool:
    try:
        return x is not None and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def _base_row(row: Mapping[str, Any]) -> bool:
    return (
        row.get("setup", SETUP) == SETUP
        and row.get("status", "closed") == "closed"
        and row.get("closed_ts") is not None
        and _finite(row.get("r_multiple"))
        and row.get("ver") == VERSION
    )


def in_review(row: Mapping[str, Any]) -> bool:
    """A trade of the review population: closed S38 v5 with a close time and an R, not on PAXG / XAUT."""
    return _base_row(row) and not gold_tokens.is_gold(row.get("symbol"))


def is_gold_review(row: Mapping[str, Any]) -> bool:
    """A closed S38 v5 trade with an R on PAXG / XAUT: only in the descriptive row «з золотом»."""
    return _base_row(row) and gold_tokens.is_gold(row.get("symbol"))


def sample(rows: Sequence[Mapping[str, Any]], n: int = REVIEW_N) -> list[Mapping[str, Any]]:
    """The first ``n`` review trades in ``s3_demo_review.order_key`` order (all of them when there are fewer)."""
    return s3r.first_n(list(rows), n, keep=in_review)


def effective_cutoff(smp: Sequence[Mapping[str, Any]], n: int = REVIEW_N) -> int | None:
    """Close of the ``n``-th trade + 1 ms (open / orphaned / missed are counted at it); None while fewer than ``n``."""
    return int(smp[n - 1]["closed_ts"]) + 1 if len(smp) >= n else None


def ties_at(rows: Iterable[Mapping[str, Any]], ms: int) -> int:
    """Review trades closed on exactly this millisecond (the order key, not the outcome, breaks the tie)."""
    return sum(1 for r in rows if in_review(r) and int(r["closed_ts"]) == ms)


def gold_rows(rows: Iterable[Mapping[str, Any]], cutoff_ms: int) -> list[Mapping[str, Any]]:
    """Gold S38 v5 trades closed strictly before ``cutoff_ms`` (``order_key`` order)."""
    return sorted((r for r in rows if is_gold_review(r) and int(r["closed_ts"]) < cutoff_ms), key=s3r.order_key)


def sample_hash(rows: Sequence[Mapping[str, Any]]) -> str:
    """sha1 (12 hex) of the sorted link ids (the same function as the S3 review)."""
    return s3r.sample_hash(list(rows))


def decision(mean: float | None, n: int) -> str:
    """Q-20261112-1 on the first ``REVIEW_N`` trades: strict inequalities, a mean equal to a threshold is inside."""
    if mean is None or n < REVIEW_N:
        return DECISION_EARLY
    if mean < FLOOR:
        return DECISION_BELOW
    if mean > CEILING:
        return DECISION_ABOVE
    return DECISION_INSIDE


def band_label(mean: float) -> str:
    """Descriptive position against the n 100 bands (the decision band is the wider sliding one)."""
    if BAND_IID_N100[0] <= mean <= BAND_IID_N100[1]:
        return "всередині i.i.d.-смуги n 100"
    if FLOOR <= mean <= CEILING:
        return "≈ поза i.i.d., всередині ковзної n 100 (на межі, не аргумент)"
    return "поза ковзною смугою n 100"


def mde80(ci: tuple[float, float] | None) -> float | None:
    """MDE at 80 % power from a 95 % CI: 2.8 x (hi - lo) / 3.92."""
    return None if ci is None else 2.8 * (ci[1] - ci[0]) / 3.92


def segment(ts_ms: int, bounds: Sequence[int]) -> int:
    """Index of the half-open interval of ``ts_ms`` among sorted ``bounds``: 0 = before the first, len = at/after the last."""
    return bisect_right(sorted(bounds), int(ts_ms))


def segment_labels(bounds_txt: Sequence[str]) -> list[str]:
    """['< b1', '[b1; b2)', ..., '≥ bk'] for the closes split by the earlier looks."""
    out = [f"< {bounds_txt[0]}"]
    out += [f"[{a}; {b})" for a, b in zip(bounds_txt, bounds_txt[1:], strict=False)]
    return [*out, f"≥ {bounds_txt[-1]}"]


def signal_day(row: Mapping[str, Any]) -> str:
    """UTC date of the signal bar (the CI cluster)."""
    return datetime.fromtimestamp(int(row["signal_ts"]) / 1000, UTC).date().isoformat()


@dataclass(frozen=True)
class BestDay:
    n_days: int
    day: str | None
    n: int
    total: float
    share: float | None  # of the sum R of all rows; None when that sum <= 0
    rest: list[Mapping[str, Any]] = field(default_factory=list)


def best_day(rows: Sequence[Mapping[str, Any]], key: str = "r_demo") -> BestDay:
    """The signal day with the largest sum of ``key`` (a tie goes to the earlier day) and the rows without it."""
    sums: dict[str, float] = defaultdict(float)
    cnt: dict[str, int] = defaultdict(int)
    vals = [(r, float(r[key])) for r in rows if _finite(r.get(key))]
    for r, x in vals:
        d = signal_day(r)
        sums[d] += x
        cnt[d] += 1
    if not sums:
        return BestDay(0, None, 0, 0.0, None, [])
    day = min(sums, key=lambda d: (-sums[d], d))
    total = sum(x for _, x in vals)
    share = sums[day] / total if total > SHARE_EPS else None
    return BestDay(len(sums), day, cnt[day], sums[day], share, [r for r in rows if signal_day(r) != day])


def without_day(rows: Sequence[Mapping[str, Any]], day: str = KNOWN_DAY) -> list[Mapping[str, Any]]:
    return [r for r in rows if signal_day(r) != day]


def link_diff(run_ids: Iterable[str], db_ids: Iterable[str]) -> tuple[list[str], list[str]]:
    """Link ids only in the run's sample and only in the sample rebuilt from the DB now (both sorted)."""
    a, b = {str(x) for x in run_ids}, {str(x) for x in db_ids}
    return sorted(a - b), sorted(b - a)


def filter_by_link(rows: Iterable[Mapping[str, Any]], link_ids: Iterable[str]) -> tuple[list[Mapping[str, Any]], list[str]]:
    """Placebo ``rows.json`` rows of the sample (by ``link_id``) and the sample ids missing there (sorted)."""
    ids = {str(x) for x in link_ids}
    kept = [r for r in rows if str(r.get("link_id")) in ids]
    return kept, sorted(ids - {str(r.get("link_id")) for r in kept})
