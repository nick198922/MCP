"""Signals of the other demo setups stopped by capacity while S3 positions were open (accounting, not an edge test).

IDEA-20261030-demo-setups-depth, item «S3 — скільки придатних сигналів інших сетапів зупинили позиції S3» (for
Q-20261221-1; audit 29.12). Registration: the card's section «Попередня реєстрація — S3, сигнали інших сетапів,
зупинені місткістю при відкритих позиціях S3». Pure functions, no I/O; times are unix ms passed in.

- ``fine_category`` / ``categories``: the demo's violation texts as categories, with the slot and cap texts split by
  whether S3 can cause them (the shared reserve can, a setup's own slots cannot);
- ``classify``: one key (``link_id``) from its first-cycle candidates (``s17_slot_stops.pair_first_cycle``);
- ``occupancy`` / ``open_at``: the interval a demo row or option leg holds a place in the open-positions cap;
- ``at_risk_today``: the per-setup count of the day's trades at risk as of t (``demo_trader._today`` / ``_at_risk``);
- ``cycles`` / ``admitted_without_s3``: the one-step counterfactual «without the S3 positions» of one demo cycle (no
  carry-over between cycles: a descriptive upper bound);
- ``admitted_sequential`` / ``hold_times``: the registered sequential counterfactual, where each admitted key holds its
  place for its setup's holding time H.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .course_s14_ema import DAY_MS
from .s17_slot_stops import Candidate
from .sample_pace import reason_category

OWN_SLOTS = 2  # demo_trader.OWN_SLOTS (read-only copy)
RESERVE_SLOTS = 3  # demo_trader.RESERVE_SLOTS
DAY_CAP = 21  # guard.GuardConfig.max_trades_per_day
POS_CAP_SWITCH_MS = 1_794_384_120_000  # 2026-11-11 08:02 UTC: the open-positions cap went 15 -> 25 (report 18.11)
CYCLE_GAP_MS = 120_000  # decision rows of one demo cycle (all setups) are at most this apart
STRUCT_CATS = frozenset({"stop_wide", "rr_low", "levels", "at_level", "score_low"})
CAP = frozenset({"positions_max", "reserve_slots"})  # registered capacity S3 can take: the primary class
WIDE = CAP | {"day_caps", "account_risk"}  # sensitivity
WIDE_MODELLED = CAP | {"day_caps"}  # the wide counterfactual relieves these; account_risk is not modelled
ELIGIBLE = ("placed", "cap_only", "cap_wide", "cap_plus_other", "same_coin", "other")
_N_RE = re.compile(r"^(\d+) open positions = max")
_T_RE = re.compile(r"^(\d+) trades at risk today = max")
_RESERVE = re.compile(r"trades at risk today: its \d+ slots and the reserve of \d+ are taken")
_ACCOUNT_RISK = re.compile(r"^(open risk |margin |maintenance |open size )")
OPEN_STATUSES = ("open", "unknown", "pending", "closing")

__all__ = [
    "CAP",
    "WIDE",
    "ELIGIBLE",
    "KeyClass",
    "Span",
    "SlotRow",
    "CycleState",
    "Stopped",
    "pos_cap",
    "fine_category",
    "categories",
    "classify",
    "positions_text",
    "trades_text",
    "occupancy",
    "open_at",
    "at_risk_today",
    "reserve_used",
    "cycles",
    "admitted_without_s3",
    "Cycle",
    "admitted_sequential",
    "quantile",
    "hold_times",
]


def pos_cap(t: int) -> int:
    """The guard's open-positions cap at time ``t``."""
    return 15 if t < POS_CAP_SWITCH_MS else 25


def fine_category(text: str) -> str:
    """``sample_pace.reason_category`` with the texts S3 can cause split from those it cannot: ``reserve_slots`` (the
    shared reserve is taken) vs ``own_slots``; ``day_caps`` (trades at risk / entries today) vs ``hour_cap``;
    ``account_risk`` (open risk, margin, maintenance, open size of the account) vs ``trade_risk`` (this order's risk,
    notional, the day's realised loss). The reserve text («its 2 slots and the reserve of 3 are taken») is matched
    here first: ``reason_category`` misses it («slots are taken» is not a substring) and calls it ``other``."""
    if _RESERVE.search(text):
        return "reserve_slots"
    cat = reason_category(text)
    if cat == "setup_slots":
        return "own_slots"
    if cat == "day_caps":
        return "hour_cap" if "orders in the last hour" in text else "day_caps"
    if cat == "risk_caps":
        return "account_risk" if _ACCOUNT_RISK.search(text) else "trade_risk"
    return cat


def categories(c: Candidate) -> frozenset[str]:
    """Fine categories of a candidate's violations, ``decided`` (the guard's «already decided») dropped."""
    return frozenset(fine_category(v) for v in c.violations) - {"decided"}


@dataclass(frozen=True)
class KeyClass:
    """``cls``: one of ``ELIGIBLE`` | ineligible | unmatched. ``best``: the eligible candidate the demo ranks first."""

    link_id: str
    cls: str
    best: Candidate | None
    cats: frozenset[str]


def classify(
    link_id: str, cands: Sequence[Candidate] | None, placed: bool, min_score: int, s3_holds_coin: Callable[[int], bool]
) -> KeyClass:
    """Class of one key: ``placed`` wins, then ``unmatched`` (``cands`` None); eligible = score >= ``min_score`` and no
    structural violation, ``best`` = first by (score desc, R:R desc, stable). By ``best``'s categories: all in ``CAP``
    -> cap_only; all in ``WIDE`` with one outside CAP -> cap_wide; some in WIDE plus another -> cap_plus_other; only
    ``already_in`` and ``s3_holds_coin(best.ts)`` -> same_coin; else other (``lower rank`` included). No eligible
    candidate -> ineligible."""
    if placed:
        return KeyClass(link_id, "placed", None, frozenset())
    if cands is None:
        return KeyClass(link_id, "unmatched", None, frozenset())
    ok = [c for c in cands if c.score >= min_score and not (categories(c) & STRUCT_CATS)]
    if not ok:
        return KeyClass(link_id, "ineligible", None, frozenset())
    best = sorted(ok, key=lambda c: (-c.score, -c.rr))[0]
    cats = categories(best)
    if cats and cats <= CAP:
        cls = "cap_only"
    elif cats and cats <= WIDE:
        cls = "cap_wide"
    elif cats & WIDE:
        cls = "cap_plus_other"
    elif cats == {"already_in"} and s3_holds_coin(best.ts):
        cls = "same_coin"
    else:
        cls = "other"
    return KeyClass(link_id, cls, best, cats)


def _num(rx: re.Pattern[str], violations: Sequence[str]) -> int | None:
    for v in violations:
        m = rx.match(v)
        if m:
            return int(m.group(1))
    return None


def positions_text(violations: Sequence[str]) -> int | None:
    """N of «N open positions = max» (None if absent)."""
    return _num(_N_RE, violations)


def trades_text(violations: Sequence[str]) -> int | None:
    """T of «T trades at risk today = max» (None if absent)."""
    return _num(_T_RE, violations)


@dataclass(frozen=True)
class Span:
    """A place held in the open-positions cap from ``start`` (inclusive) to ``end`` (exclusive)."""

    start: int
    end: int


def occupancy(start_ms: int | None, closed_ms: int | None, status: str, cutoff_ms: int) -> Span | None:
    """Place held by a demo row or an option leg as of ``cutoff_ms``: from ``start_ms`` (first ``sent``, else the fill;
    a leg's ``placed_ts``) to ``closed_ms``, capped at the cut-off; a row still open / unknown / pending / closing
    without a close holds it to the cut-off; any other row without a close holds nothing. None: no start before the
    cut-off or an empty interval."""
    if start_ms is None or start_ms >= cutoff_ms:
        return None
    if closed_ms is not None:
        end = min(closed_ms, cutoff_ms)
    elif status in OPEN_STATUSES:
        end = cutoff_ms
    else:
        return None
    return Span(start_ms, end) if end > start_ms else None


def open_at(spans: Sequence[Span], t: int) -> int:
    """How many spans hold a place at ``t``."""
    return sum(1 for s in spans if s.start <= t < s.end)


@dataclass(frozen=True)
class SlotRow:
    """A demo_trade row as the day's slots see it: ``start`` = first sent (else the fill), ``opened`` = the fill time,
    ``closed`` = the close (sync) time, ``be`` = break-even time, ``lost`` = closed with a loss above a tenth of its
    risk (``demo_trader._at_risk``), ``final`` = the status at the cut-off."""

    setup: str
    start: int | None
    opened: int | None
    closed: int | None
    be: int | None
    lost: bool
    final: str


def _slot_at(r: SlotRow, t: int, day0: int) -> bool:
    if r.start is None or r.start > t:
        return False
    if r.closed is not None and r.closed <= t:  # its final state was reached by t
        return r.final == "closed" and r.opened is not None and r.opened >= day0 and r.lost
    if r.closed is None and r.final not in OPEN_STATUSES:  # ended at an unrecorded time: holds nothing (as occupancy)
        return False
    # alive at t: only what is known at t decides (a fill by t, a break-even by t), never the later final status
    if r.opened is None or r.opened > t:
        return True  # resting entry at t (any day) counts, and holds risk until filled / gone
    return r.opened >= day0 and not (r.be is not None and r.be <= t)


def at_risk_today(rows: Sequence[SlotRow], t: int) -> Counter[str]:
    """Per setup, the day's trades still at risk at ``t`` (``demo_trader._setup_slots`` as of t): a resting entry of
    any day; a trade filled today until its stop is at break-even; a trade filled today and closed by t only if it
    lost more than a tenth of its risk. Rows not yet started at t do not count, so later rows never change it; a row
    alive at t (no close by t) is judged by its fill and break-even times up to t only, not by its final status (a row
    pending at t and rejected later counts at t). A row without any close whose final status is not open / unknown /
    pending / closing holds nothing, as in ``occupancy``."""
    day0 = t // DAY_MS * DAY_MS
    return Counter(r.setup for r in rows if _slot_at(r, t, day0))


def reserve_used(used: Counter[str]) -> int:
    """Reserve slots held: the trades of each setup above its own ``OWN_SLOTS``."""
    return sum(max(0, n - OWN_SLOTS) for n in used.values())


def cycles(times: Sequence[int], gap_ms: int = CYCLE_GAP_MS) -> list[int]:
    """Cycle index of each time (same order as ``times``): sorted times at most ``gap_ms`` apart share a cycle."""
    order = sorted(range(len(times)), key=lambda i: times[i])
    out = [0] * len(times)
    cyc, last = -1, None
    for i in order:
        if last is None or times[i] - last > gap_ms:
            cyc += 1
        out[i] = cyc
        last = times[i]
    return out


@dataclass(frozen=True)
class CycleState:
    """End-of-cycle state of one demo cycle: ``n_text`` = N of «N open positions = max» (max over the cycle's keys,
    None if no key had it), ``pos_max`` the cap, ``n3`` S3 rows and legs holding a place, ``reserve`` the reserve held
    (``reserve_used`` of every setup), ``r3`` S3 trades in the day's slots, ``s3_reserve`` whether S3 still took the
    reserve (fewer than 30 closed), ``t_text`` = T of «T trades at risk today = max» (None if absent)."""

    n_text: int | None
    pos_max: int
    n3: int
    reserve: int
    r3: int
    s3_reserve: bool
    t_text: int | None


@dataclass(frozen=True)
class Stopped:
    """A stopped eligible key of one cycle: demo rank (score, R:R), its categories and ``hold`` (ms): how long it would
    hold its place once admitted (the setup's registered holding time H; used only by ``admitted_sequential``)."""

    link_id: str
    score: int
    rr: float
    cats: frozenset[str]
    hold: int = 0


def admitted_without_s3(keys: Sequence[Stopped], st: CycleState, wide: bool = False, held: tuple[int, int, int] = (0, 0, 0)) -> list[str]:
    """Keys one cycle would have admitted with the S3 positions gone (one step, no cascade beyond this cycle).

    Free places: max(0, pos_max - (n_text - n3) - held[0]); free reserve (only while S3 took it): max(0, 3 -
    (max(reserve, 3) - max(0, r3 - 2)) - held[1]); with ``wide``, a free day cap max(0, 21 - (t_text - r3) - held[2]).
    ``held`` = places / reserve slots / day-cap slots still held by keys admitted in earlier cycles (0 for the one-step
    counterfactual). Keys in demo order (score desc, R:R desc); a key is admitted if its categories are all relievable
    (``CAP``, or ``WIDE_MODELLED`` with ``wide``) and each has a free place left; an admission uses a place (when the
    positions cap binds), a reserve slot (if it had ``reserve_slots``) and, with ``wide``, a day-cap slot (when that
    cap binds)."""
    allowed = WIDE_MODELLED if wide else CAP
    free_pos = max(0, st.pos_max - (st.n_text - st.n3) - held[0]) if st.n_text is not None else None
    s3res = max(0, st.r3 - OWN_SLOTS) if st.s3_reserve else 0
    free_res = max(0, RESERVE_SLOTS - (max(st.reserve, RESERVE_SLOTS) - s3res) - held[1])
    free_day = max(0, DAY_CAP - (st.t_text - st.r3) - held[2]) if (wide and st.t_text is not None) else None
    out: list[str] = []
    for k in sorted(keys, key=lambda k: (-k.score, -k.rr)):
        if not k.cats or not k.cats <= allowed:
            continue
        if "positions_max" in k.cats and not free_pos:
            continue
        if "reserve_slots" in k.cats and free_res <= 0:
            continue
        if "day_caps" in k.cats and not free_day:
            continue
        out.append(k.link_id)
        if free_pos is not None:
            free_pos -= 1
        if "reserve_slots" in k.cats:
            free_res -= 1
        if free_day is not None:
            free_day -= 1
    return out


@dataclass(frozen=True)
class Cycle:
    """One demo cycle for the sequential counterfactual: end time ``t``, its stopped keys and its end state."""

    t: int
    keys: tuple[Stopped, ...]
    state: CycleState


def admitted_sequential(cycles: Sequence[Cycle], cutoff_ms: int, wide: bool = False) -> list[str]:
    """Keys admitted by the sequential counterfactual «without the S3 positions»: cycles in time order, each one by
    ``admitted_without_s3`` with the places still held by the keys admitted before. A key admitted at t holds a place
    in the positions cap until min(t + hold, cutoff); a reserve slot (if it had ``reserve_slots``) and, with ``wide``, a
    day-cap slot until min(t + hold, cutoff, the end of t's UTC day) (the day's slots reset at 00:00 UTC). The
    admitted key never displaces a later real trade (second-order effect, not modelled)."""
    alive: list[tuple[int, int, bool]] = []  # (place end, day-slot end, took a reserve slot)
    out: list[str] = []
    for c in sorted(cycles, key=lambda c: c.t):
        held = (
            sum(1 for e, _, _ in alive if e > c.t),
            sum(1 for _, d, r in alive if r and d > c.t),
            sum(1 for _, d, _ in alive if d > c.t) if wide else 0,
        )
        got = admitted_without_s3(c.keys, c.state, wide, held)
        by_id = {k.link_id: k for k in c.keys}
        for lid in got:
            k = by_id[lid]
            end = min(c.t + max(0, k.hold), cutoff_ms)
            alive.append((end, min(end, (c.t // DAY_MS + 1) * DAY_MS), "reserve_slots" in k.cats))
        out.extend(got)
    return out


def quantile(values: Sequence[float], p: float) -> float:
    """Linear-interpolation quantile (numpy's default, type 7); nan for no values."""
    v = sorted(values)
    if not v:
        return float("nan")
    h = (len(v) - 1) * p
    lo = int(h)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (h - lo) * (v[hi] - v[lo])


def hold_times(durations: dict[str, Sequence[int]], p: float | str = "mean", min_n: int = 10) -> tuple[dict[str, int], int, int]:
    """Holding time H per setup from its place-holding durations (ms): ``p = "mean"`` (the registered H: by Little's law
    the number of admissions one freed place takes in a time T is T / E[duration], so the mean, not the median, is the
    centre for a right-skewed duration) or a float = that quantile (sensitivity). A setup with fewer than ``min_n``
    durations gets the pooled statistic over all setups given. Returns (H by setup, pooled H, pooled n); pooled H 0 if
    no data."""

    def stat(v: Sequence[int]) -> int:
        if p == "mean":
            return round(sum(v) / len(v))
        if isinstance(p, str):
            raise ValueError(f"unknown statistic {p!r}")
        return round(quantile(v, p))

    pooled = [x for v in durations.values() for x in v]
    hp = stat(pooled) if pooled else 0
    return {s: (stat(v) if len(v) >= min_n else hp) for s, v in durations.items()}, hp, len(pooled)
