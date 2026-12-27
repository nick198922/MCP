"""Entry vs control selection and the weighted AUC of item 4 of IDEA-20261219-savage-system ("what he saw at entry").

Pure functions, no I/O: the runner (``scripts/verify_savage_entry_factors.py``) passes data and time in. Minutes are
integer epoch minutes (``epoch_ms // 60_000``), the minute ``m`` is the bar opening at ``m``; every price feature at
``m`` reads closed bars ``<= m - 1`` only. Returns are decimals (0.01 = 1 %).

Implements the pre-registration of 2026-12-21 (card, item 4, "Контроль M", "Контроль C1", stability (б) "C2"):

* trade eligibility: precision <= 5 min, NYSE day (``holidays`` passed in), t0 in 06:30-12:30 ET, t0 = min(fill minute,
  entry minute); dedup per side by single linkage (gap <= max(precisions, 30 min)) after the eligibility filter;
* candidates per trade: minutes of NYSE days of the same part (train / test) in the same 30-minute ET bucket, more than
  60 min from any of his trades (built by the caller, see ``candidate_ok``);
* greedy control selection with ``numpy.random.default_rng(seed)``: per trade one permutation of its candidates
  (tie-break), for M a stable sort by the price-state distance and a 0.5 SD caliper, then constraints: minute not taken,
  >= ``MIN_GAP_MIN`` (5, registration fix 21.12 (3); was 15) min from every taken control, one control per day per
  trade, stop at K = 5; neighbour buckets (earlier, then later) only if k_i < K;
* naive trade-table times are UTC (``parse_utc_ms``);
* weighted Mann-Whitney AUC (control weight 1/k_i), day-block bootstrap, sha256 of the control-minute list;
* power of the gate on a frozen day / k_i structure (``gate_power``, registration 27.12), simulated scores only;
* the factor stage of the registered single run (card item 4, "Фактори основної моделі P", "Модель", registration
  27.12): factors P1-P12 / Q1-Q5 at t0 from closed data only (``entry_factors``), the L2 model standardised on the
  train part (``fit_model``), the weighted AUC with its day-block CI (``evaluate``), the gate verdict
  (``gate_verdict``), single-factor stability, own-bucket and top-day variants.
"""

from __future__ import annotations

import hashlib
import math
from bisect import bisect_left, insort
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from statistics import NormalDist
from zoneinfo import ZoneInfo

import numpy as np

from tradedesk.analytics import agg_flow
from tradedesk.analytics.spot_book_history import WARM_MS

ET = ZoneInfo("America/New_York")
MINUTE_MS = 60_000
SEED = 20261221
K = 5
CALIPER_SD = 0.5
# between any two controls (of any trade); registration fix 21.12 (3): 15 -> 5, because with correct UTC times his entries
# crowd 09:30-11:00 ET and a 15-min gap left 3 of 25 test trades with k_i = 0 even without the caliper (capacity.py)
MIN_GAP_MIN = 5
EXCL_MIN = 60  # candidates lie more than this from any of his trades
DEDUP_MIN = 30
MAX_PREC_MIN = 5
WIN_START_ET = 6 * 60 + 30  # minutes of the ET day
WIN_END_ET = 12 * 60 + 30  # exclusive
BUCKET_MIN = 30
N_BUCKETS = (WIN_END_ET - WIN_START_ET) // BUCKET_MIN
C1_RANGE_MIN = 0.005  # C1 situation: range of [m-61, m-1] >= 0.5 % of close(m-1)
MODES = ("M", "C1", "C2")


@dataclass(frozen=True)
class Trade:
    id: int
    t0: int  # epoch minute
    prec: int
    side: int  # +1 long, -1 short
    live: bool = False
    ann: bool | None = None


@dataclass
class Selection:
    trade: Trade
    part: str
    controls: list[int] = field(default_factory=list)
    own_bucket: int = -1
    n_cand_own: int = 0  # candidates in the own bucket after the mode filter (C1: situation side == trade side)
    fallback: bool = False  # neighbour buckets were searched (k_i < K after the own bucket)

    @property
    def k(self) -> int:
        return len(self.controls)


def to_minute(ms: int) -> int:
    return int(ms) // MINUTE_MS


def minute_dt(m: int) -> datetime:
    return datetime.fromtimestamp(m * 60, UTC)


def parse_utc_ms(s: str | None) -> int | None:
    """Epoch ms of an ISO time string of the trade table. A string without an offset (``entry_time_utc`` and
    ``fill_time_utc`` in ``savage_trades.parquet`` are naive) is UTC, never the local zone of the process: naive
    ``astimezone`` would read it in the server zone (EET/EEST) and shift every t0 by 2-3 h (critic B, 2026-12-21)."""
    if not s:
        return None
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def et_day_and_minute(m: int) -> tuple[date, int]:
    """ET calendar date and minute of the ET day of epoch minute ``m``."""
    t = minute_dt(m).astimezone(ET)
    return t.date(), t.hour * 60 + t.minute


def in_session_window(m: int, holidays: Iterable[date] | frozenset[date]) -> bool:
    """True if ``m`` lies on an NYSE day (weekday, not a holiday) in ET 06:30-12:30 (end exclusive)."""
    d, mod = et_day_and_minute(m)
    return d.weekday() < 5 and d not in holidays and WIN_START_ET <= mod < WIN_END_ET


def bucket_of(m: int) -> int | None:
    """30-minute ET bucket index 0..11 of the 06:30-12:30 window, or None outside it."""
    _, mod = et_day_and_minute(m)
    if not WIN_START_ET <= mod < WIN_END_ET:
        return None
    return (mod - WIN_START_ET) // BUCKET_MIN


def trade_t0(fill_ms: int | None, entry_ms: int | None) -> int | None:
    """t0 = min(fill minute, entry minute), whichever exists (registration fix 21.12, critic B item 6)."""
    ms = [to_minute(x) for x in (fill_ms, entry_ms) if x is not None]
    return min(ms) if ms else None


def conservative_t0(entry_ms: int | None, fill_ms: int | None, prec: int) -> int | None:
    """Robustness (zh): t0 = entry minute - precision (fill minute - precision if the entry time is missing), so every
    window ends strictly before the decision."""
    base = entry_ms if entry_ms is not None else fill_ms
    return None if base is None else to_minute(base) - int(prec)


def eligible(rows: Iterable[Mapping], holidays: frozenset[date], freeze_minute: int) -> list[Trade]:
    """Eligible trades sorted by (t0, id). ``rows``: dicts with ``id``, ``side`` ('long' / 'short'), ``fill_ms``,
    ``entry_ms`` (epoch ms or None), ``prec`` (minutes or None), ``live``, ``ann``. Only t0 < ``freeze_minute``."""
    out = []
    for r in rows:
        prec = r.get("prec")
        t0 = trade_t0(r.get("fill_ms"), r.get("entry_ms"))
        if prec is None or prec > MAX_PREC_MIN or t0 is None or t0 >= freeze_minute:
            continue
        if r.get("side") not in ("long", "short") or not in_session_window(t0, holidays):
            continue
        out.append(Trade(int(r["id"]), t0, int(prec), 1 if r["side"] == "long" else -1, bool(r.get("live")), r.get("ann")))
    return sorted(out, key=lambda t: (t.t0, t.id))


def dedup(trades: Sequence[Trade], window_min: int = DEDUP_MIN) -> tuple[list[Trade], list[list[int]]]:
    """Single linkage per side over trades sorted by t0: a trade within max(both precisions, ``window_min``) minutes of
    the previous same-side trade joins its cluster; the first trade of each cluster is kept. Returns (kept, clusters
    with more than one member as id lists)."""
    kept: list[Trade] = []
    clusters: list[list[int]] = []
    last: dict[int, tuple[Trade, int]] = {}
    for t in sorted(trades, key=lambda x: (x.t0, x.id)):
        prev = last.get(t.side)
        if prev is not None and t.t0 - prev[0].t0 <= max(t.prec, prev[0].prec, window_min):
            ci = prev[1]
            clusters[ci].append(t.id)
        else:
            ci = len(clusters)
            clusters.append([t.id])
            kept.append(t)
        last[t.side] = (t, ci)
    return kept, [c for c in clusters if len(c) > 1]


def part_of(m: int, split_minute: int) -> str:
    return "train" if m < split_minute else "test"


@dataclass(frozen=True)
class ShareCut:
    day: date  # the test part is t0 >= 00:00 UTC of this day
    rule: str  # "share" (30 % binds), "n_min" (shifted earlier to N), "fallback" (the old date kept)
    n_train: int
    n_test: int


def share_cut(
    t0_minutes: Sequence[int],
    cut_days: Sequence[date],
    fallback_day: date,
    share: float = 0.30,
    n_min: int = 34,
    train_min: int = 60,
) -> ShareCut:
    """Cut of amendment 21.12 (4): walking back from the latest ``cut_days`` (NYSE days), the first day whose test part
    (t0 >= its 00:00 UTC; the latest trades) holds >= ``share`` of all trades AND >= ``n_min``; i.e. the 30 % cut,
    shifted earlier to ``n_min`` when 30 % gives fewer. Kept only if the train part then has >= ``train_min`` trades;
    otherwise (or if no day qualifies) ``fallback_day`` with its counts. Uses times only (no factor values)."""
    ts = sorted(t0_minutes)
    n = len(ts)

    def counts(d: date) -> tuple[int, int]:
        cut = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()) // 60
        n_tr = bisect_left(ts, cut)
        return n_tr, n - n_tr

    for d in sorted(set(cut_days), reverse=True):
        n_tr, n_te = counts(d)
        if n_te >= share * n and n_te >= n_min:
            if n_tr >= train_min:
                return ShareCut(d, "share" if _latest_share_day(ts, cut_days, share) == d else "n_min", n_tr, n_te)
            break
    n_tr, n_te = counts(fallback_day)
    return ShareCut(fallback_day, "fallback", n_tr, n_te)


def _latest_share_day(ts: Sequence[int], cut_days: Sequence[date], share: float) -> date | None:
    """Latest day whose test part holds >= ``share`` of the trades (the unshifted 30 % cut)."""
    n = len(ts)
    for d in sorted(set(cut_days), reverse=True):
        cut = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()) // 60
        if n - bisect_left(ts, cut) >= share * n:
            return d
    return None


def far_from_trades(m: int, trade_minutes_sorted: Sequence[int], excl_min: int = EXCL_MIN) -> bool:
    """True if ``m`` is more than ``excl_min`` minutes from every minute in the sorted list."""
    i = bisect_left(trade_minutes_sorted, m - excl_min)
    return i >= len(trade_minutes_sorted) or trade_minutes_sorted[i] > m + excl_min


def returns_at(close: Mapping[int, float], m: int) -> tuple[float, float] | None:
    """(r15, r60) at minute m: close(m-1)/close(m-16) - 1 and close(m-1)/close(m-61) - 1; None if a close is missing."""
    c1, c16, c61 = close.get(m - 1), close.get(m - 16), close.get(m - 61)
    if c1 is None or c16 is None or c61 is None or c16 <= 0 or c61 <= 0:
        return None
    return c1 / c16 - 1.0, c1 / c61 - 1.0


def price_state(close: Mapping[int, float], m: int, d: int) -> tuple[float, float] | None:
    """z(m; d) = (d * r15, d * r60)."""
    r = returns_at(close, m)
    return None if r is None else (d * r[0], d * r[1])


def reference_sd(close: Mapping[int, float], minutes: Iterable[int]) -> tuple[float, float]:
    """Sample SD (ddof=1) of r15 and r60 over ``minutes`` (the registered set: every minute of NYSE days of the train
    part in ET 06:30-12:30); minutes without a state are skipped."""
    rs = [r for r in (returns_at(close, m) for m in minutes) if r is not None]
    if len(rs) < 2:
        raise ValueError("need at least two minutes with a price state")
    a = np.asarray(rs, dtype=float)
    return float(a[:, 0].std(ddof=1)), float(a[:, 1].std(ddof=1))


def distance(za: tuple[float, float], zb: tuple[float, float], sd: tuple[float, float]) -> float:
    return math.hypot((za[0] - zb[0]) / sd[0], (za[1] - zb[1]) / sd[1])


def c1_situation(high: Mapping[int, float], low: Mapping[int, float], close: Mapping[int, float], m: int) -> int:
    """C1 situation at minute m: bar m-1 breaks the extreme of the block [m-61, m-2] (below the low -> +1, above the
    high -> -1, both -> 0) and the range of [m-61, m-1] is >= 0.5 % of close(m-1). 0 if no situation or a bar is
    missing. Reads bars <= m-1 only."""
    hs = [high.get(x) for x in range(m - 61, m - 1)]
    ls = [low.get(x) for x in range(m - 61, m - 1)]
    h1, l1, c1 = high.get(m - 1), low.get(m - 1), close.get(m - 1)
    if h1 is None or l1 is None or c1 is None or any(v is None for v in hs) or any(v is None for v in ls) or c1 <= 0:
        return 0
    bh, bl = max(hs), min(ls)  # type: ignore[type-var]
    if (max(bh, h1) - min(bl, l1)) / c1 < C1_RANGE_MIN:
        return 0
    down, up = l1 < bl, h1 > bh
    if down and up:
        return 0
    return 1 if down else (-1 if up else 0)


def select_controls(
    trades: Sequence[Trade],
    split_minute: int,
    cand_by_bucket: Mapping[tuple[str, int], Sequence[int]],
    rng: np.random.Generator,
    *,
    mode: str,
    day_of: Callable[[int], date],
    close: Mapping[int, float] | None = None,
    sd: tuple[float, float] | None = None,
    situation: Mapping[int, int] | None = None,
    k: int = K,
    caliper: float = CALIPER_SD,
    min_gap: int = MIN_GAP_MIN,
) -> list[Selection]:
    """Greedy control selection, trades of the train part first, then the test part, each by increasing t0.

    ``cand_by_bucket[(part, bucket)]``: sorted candidate minutes (NYSE day of that part, ET bucket, > 60 min from his
    trades, data coverage as the trade needs). Mode M: candidates sorted (stable) by the distance of (r15, r60) to the
    trade's (the side cancels: z(m; d) - z(t0; d) = d * (r(m) - r(t0))) after the permutation, kept within ``caliper``
    SD. C1: candidates whose ``situation`` side equals the trade side, permutation order. C2: permutation order. One
    ``rng.permutation`` per searched bucket (own, then earlier, then later neighbour, the latter two only while k_i < k).
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode == "M" and (close is None or sd is None):
        raise ValueError("mode M needs close and sd")
    if mode == "C1" and situation is None:
        raise ValueError("mode C1 needs situation")
    order = sorted(trades, key=lambda t: (part_of(t.t0, split_minute) != "train", t.t0, t.id))
    taken: set[int] = set()
    taken_sorted: list[int] = []
    out: list[Selection] = []
    for t in order:
        part = part_of(t.t0, split_minute)
        b = bucket_of(t.t0)
        sel = Selection(t, part, own_bucket=-1 if b is None else b)
        out.append(sel)
        if b is None:
            continue
        zt = None
        if mode == "M":
            zt = returns_at(close, t.t0)  # type: ignore[arg-type]
            if zt is None:
                continue
        days: set[date] = set()
        for j, bb in enumerate((b, b - 1, b + 1)):
            if j > 0 and (sel.k >= k or not 0 <= bb < N_BUCKETS):
                continue
            if j > 0:
                sel.fallback = True
            pool = list(cand_by_bucket.get((part, bb), ()))
            if mode == "C1":
                pool = [m for m in pool if situation.get(m, 0) == t.side]  # type: ignore[union-attr]
            if j == 0:
                sel.n_cand_own = len(pool)
            perm = rng.permutation(len(pool))
            cands = [pool[i] for i in perm]
            if mode == "M":
                scored = []
                for m in cands:
                    zm = returns_at(close, m)  # type: ignore[arg-type]
                    if zm is None:
                        continue
                    dist = distance(zm, zt, sd)  # type: ignore[arg-type]
                    if dist <= caliper:
                        scored.append((dist, m))
                scored.sort(key=lambda x: x[0])  # stable: ties keep the permutation order
                cands = [m for _, m in scored]
            for m in cands:
                if sel.k >= k:
                    break
                if m in taken:
                    continue
                dm = day_of(m)
                if dm in days:
                    continue
                i = bisect_left(taken_sorted, m - min_gap + 1)
                if i < len(taken_sorted) and taken_sorted[i] < m + min_gap:
                    continue
                sel.controls.append(m)
                days.add(dm)
                taken.add(m)
                insort(taken_sorted, m)
    return out


def control_lines(mode: str, selections: Sequence[Selection]) -> list[str]:
    """Canonical text lines of the control list: mode, part, trade id, side, control minute (ISO UTC)."""
    lines = []
    for s in selections:
        for m in s.controls:
            lines.append(f"{mode}\t{s.part}\t{s.trade.id}\t{s.trade.side:+d}\t{minute_dt(m).strftime('%Y-%m-%dT%H:%MZ')}")
    return lines


def sha256_lines(lines: Sequence[str]) -> str:
    return hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


def inputs_digest(rows: Iterable[Mapping], holidays: Iterable[date]) -> dict[str, str]:
    """sha256 of the inputs the control list depends on: the canonical trade list (id, side, fill minute, entry minute,
    precision; sorted by id) and the holiday calendar. ``--run`` compares them with the committed selection."""
    tl = sorted(
        (
            f"{int(r['id'])}\t{r.get('side')}\t{'' if r.get('fill_ms') is None else to_minute(r['fill_ms'])}\t"
            f"{'' if r.get('entry_ms') is None else to_minute(r['entry_ms'])}\t{r.get('prec')}"
        )
        for r in rows
    )
    return {"trades_sha256": sha256_lines(tl), "holidays_sha256": sha256_lines(sorted(str(d) for d in holidays))}


def balance(selections: Sequence[Selection], close: Mapping[int, float], sd: tuple[float, float]) -> dict[str, float]:
    """Price-state balance of trades vs their controls (controls weighted 1/k_i), in SD units of r15 / r60:
    ``d15``, ``d60`` = weighted mean of control z minus mean of trade z; ``abs15``, ``abs60`` = mean over trades of
    |mean control z - trade z|; ``n`` trades with k_i >= 1 and a state."""
    diffs = []
    for s in selections:
        zt = price_state(close, s.trade.t0, s.trade.side)
        zc = [price_state(close, m, s.trade.side) for m in s.controls]
        zc = [z for z in zc if z is not None]
        if zt is None or not zc:
            continue
        mc = np.mean(np.asarray(zc), axis=0)
        diffs.append(((mc[0] - zt[0]) / sd[0], (mc[1] - zt[1]) / sd[1]))
    if not diffs:
        return {"n": 0, "d15": float("nan"), "d60": float("nan"), "abs15": float("nan"), "abs60": float("nan")}
    a = np.asarray(diffs)
    return {
        "n": len(diffs),
        "d15": float(a[:, 0].mean()),
        "d60": float(a[:, 1].mean()),
        "abs15": float(np.abs(a[:, 0]).mean()),
        "abs60": float(np.abs(a[:, 1]).mean()),
    }


def control_weights(selections: Sequence[Selection]) -> list[tuple[int, float]]:
    """(control minute, weight 1/k_i) for every control; trades with k_i = 0 contribute nothing."""
    return [(m, 1.0 / s.k) for s in selections for m in s.controls]


def weighted_auc(s1: Sequence[float], s0: Sequence[float], w0: Sequence[float] | None = None, w1: Sequence[float] | None = None) -> float:
    """Weighted Mann-Whitney AUC: sum_ij w1_i w0_j (1[s1_i > s0_j] + 0.5 1[=]) / (sum w1 * sum w0). With unit weights
    it is the ordinary AUC."""
    a1, a0 = np.asarray(s1, dtype=float), np.asarray(s0, dtype=float)
    v1 = np.ones(len(a1)) if w1 is None else np.asarray(w1, dtype=float)
    v0 = np.ones(len(a0)) if w0 is None else np.asarray(w0, dtype=float)
    if len(a1) == 0 or len(a0) == 0 or v1.sum() <= 0 or v0.sum() <= 0:
        raise ValueError("need at least one trade and one control with positive weight")
    c = (a1[:, None] > a0[None, :]) + 0.5 * (a1[:, None] == a0[None, :])
    return float(v1 @ c @ v0 / (v1.sum() * v0.sum()))


def day_block_bootstrap(
    s1: Sequence[float],
    day1: Sequence[int],
    s0: Sequence[float],
    w0: Sequence[float],
    day0: Sequence[int],
    n_days: int,
    rng: np.random.Generator,
    n_boot: int = 2000,
    level: float = 0.95,
) -> tuple[float, float, float]:
    """Percentile CI of the weighted AUC under a day-block bootstrap: the ``n_days`` NYSE days of the part are drawn
    with replacement, every trade and control of a drawn day enters with the day's multiplicity. Draws without a trade
    or without a control are dropped. Returns (lower, upper, share of dropped draws)."""
    a1, a0 = np.asarray(s1, dtype=float), np.asarray(s0, dtype=float)
    d1, d0 = np.asarray(day1, dtype=int), np.asarray(day0, dtype=int)
    v0 = np.asarray(w0, dtype=float)
    c = (a1[:, None] > a0[None, :]) + 0.5 * (a1[:, None] == a0[None, :])
    vals = []
    dropped = 0
    for _ in range(n_boot):
        cnt = np.bincount(rng.integers(0, n_days, n_days), minlength=n_days).astype(float)
        m1, m0 = cnt[d1], cnt[d0] * v0
        if m1.sum() <= 0 or m0.sum() <= 0:
            dropped += 1
            continue
        vals.append(m1 @ c @ m0 / (m1.sum() * m0.sum()))
    if not vals:
        return float("nan"), float("nan"), 1.0
    q = (1 - level) / 2
    return float(np.quantile(vals, q)), float(np.quantile(vals, 1 - q)), dropped / n_boot


# ---------------------------------------------------------------- power of the gate on a frozen structure
# Registration 27.12 (card item 4, critic B blocker 1): both powers are recomputed on the frozen day structure, k_i and
# weights 1/k_i of the 32 paired test trades, before any factor value. Simulated scores only, no data values.

GATE_AUC, GATE_LO = 0.65, 0.55
L2_LAMBDA = 0.1
P_FACTORS, P_SIGNAL = 12, 3


@dataclass(frozen=True)
class PowerPart:
    """Frozen structure of one part: ``n_days`` NYSE days, day index of every trade with k_i >= 1 (``d1``), day index
    and weight 1/k_i of every control (``d0``, ``w0``)."""

    n_days: int
    d1: np.ndarray
    d0: np.ndarray
    w0: np.ndarray


def fit_l2_logistic(x: np.ndarray, y: np.ndarray, lam: float = L2_LAMBDA, iters: int = 50) -> np.ndarray:
    """Newton fit of the registered model: mean log-likelihood minus lam/2 * ||beta||^2, intercept unpenalised,
    no sample weights. Returns [intercept, beta...]."""
    xa = np.column_stack([np.ones(len(x)), x])
    b = np.zeros(xa.shape[1])
    pen = np.full(xa.shape[1], lam)
    pen[0] = 0.0
    n = len(y)
    for _ in range(iters):
        pr = 1 / (1 + np.exp(-np.clip(xa @ b, -30, 30)))
        g = xa.T @ (pr - y) / n + pen * b
        h = (xa * (pr * (1 - pr))[:, None]).T @ xa / n + np.diag(pen)
        step = np.linalg.solve(h, g)
        b -= step
        if np.abs(step).max() < 1e-10:
            break
    return b


def bootstrap_lower(
    s1: np.ndarray, d1: np.ndarray, s0: np.ndarray, w0: np.ndarray, d0: np.ndarray, n_days: int, rng: np.random.Generator, n_boot: int
) -> tuple[float, float]:
    """Vectorised 2.5 % percentile of the weighted day-block bootstrap AUC (same estimator as ``day_block_bootstrap``);
    returns (lower bound, share of dropped draws)."""
    c = (s1[:, None] > s0[None, :]) + 0.5 * (s1[:, None] == s0[None, :])
    cnt = np.zeros((n_boot, n_days))
    np.add.at(cnt, (np.repeat(np.arange(n_boot), n_days), rng.integers(0, n_days, n_boot * n_days)), 1.0)
    m1, m0 = cnt[:, d1], cnt[:, d0] * w0[None, :]
    den = m1.sum(1) * m0.sum(1)
    ok = den > 0
    if not ok.any():
        return float("nan"), 1.0
    num = np.einsum("bi,ij,bj->b", m1[ok], c, m0[ok])
    return float(np.quantile(num / den[ok], 0.025)), float(1 - ok.mean())


def _gen(part: PowerPart, mu: np.ndarray, rho: float, rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    p = len(mu)
    u = rng.normal(0, math.sqrt(rho), (part.n_days, p))
    x1 = mu + u[part.d1] + rng.normal(0, math.sqrt(1 - rho), (len(part.d1), p))
    x0 = u[part.d0] + rng.normal(0, math.sqrt(1 - rho), (len(part.d0), p))
    return x1, x0


def gate_power(
    model: str,
    a_true: float,
    rho: float,
    test: PowerPart,
    train: PowerPart,
    rng: np.random.Generator,
    n_sim: int = 2000,
    n_boot: int = 400,
) -> tuple[float, float]:
    """Share of simulations that pass the gate (weighted AUC >= 0.65 and bootstrap lower bound > 0.55) when the true
    AUC of one factor is ``a_true`` (shift sqrt(2) * Phi^-1(a_true), unit variance, day effect with share ``rho``).

    ``direct``: the factor itself is the score. ``fit``: 12 factors, the signal spread over 3, the registered model
    (``fit_l2_logistic``, standardised by train mean / SD) fitted on the train structure and scored on the test one.
    Returns (power, mean share of dropped bootstrap draws)."""
    if model not in ("direct", "fit"):
        raise ValueError(f"model {model!r}")
    delta = math.sqrt(2) * _norm_ppf(a_true)
    hits, drops = 0, []
    for _ in range(n_sim):
        if model == "direct":
            x1, x0 = _gen(test, np.array([delta]), rho, rng)
            s1, s0 = x1[:, 0], x0[:, 0]
        else:
            mu = np.zeros(P_FACTORS)
            mu[:P_SIGNAL] = delta / math.sqrt(P_SIGNAL)
            a1, a0 = _gen(train, mu, rho, rng)
            xtr = np.vstack([a1, a0])
            m, sd = xtr.mean(0), xtr.std(0)
            b = fit_l2_logistic((xtr - m) / sd, np.r_[np.ones(len(a1)), np.zeros(len(a0))])
            x1, x0 = _gen(test, mu, rho, rng)
            s1, s0 = ((x1 - m) / sd) @ b[1:], ((x0 - m) / sd) @ b[1:]
        if weighted_auc(s1, s0, test.w0) < GATE_AUC:
            continue
        lo, dr = bootstrap_lower(s1, test.d1, s0, test.w0, test.d0, test.n_days, rng, n_boot)
        drops.append(dr)
        hits += lo > GATE_LO
    return hits / n_sim, (float(np.mean(drops)) if drops else 0.0)


def _norm_ppf(p: float) -> float:
    return NormalDist().inv_cdf(p)


# ---------------------------------------------------------------- factor stage (registration 27.12, step 3)
# Every factor at t0 reads closed data only: 1m bars <= t0 - 1, aggTrades with ts < t0 (ms of the t0 minute start),
# book rows of minutes t0 - 31 .. t0 - 1 and wall events closed before t0. The t0 minute itself is never read.
# Choices fixed in code before the run (critic C reviews them; none was chosen after seeing a factor value):
# * USD notional = price * qty of each aggTrade; P1 / P3 / P6 / P7 use USD-M, P2 spot;
# * P5: 15-min quote volume of [t0-15, t0) over the median of the 96 contiguous 15-min sums of the 24 h before it
#   ([t0-1455, t0-15)), quote volume of the 1m USD-M archive bars; any missing minute -> None;
# * P6: large = merged same-ms taker run of >= 500 000 USD (agg_flow.large_trades), USD-M;
# * P7: POC = centre of the 10-USD level with the most base volume over [t0-60, t0) (agg_flow.volume_profile poc_mid);
# * Q3: sweep of bar t0-1 beyond the block [t0-61, t0-2] towards the side's entry (long: block low - low(t0-1); short:
#   high(t0-1) - block high), over close(t0-1); positive = swept; Q4: (max high - min low of t0-60 .. t0-1) / close(t0-1);
#   Q5: log(RMS of the 60 1m log returns ending at close(t0-1) / RMS of the 1440 before them).

P_NAMES = tuple(f"P{i}" for i in range(1, 13))
Q_NAMES = tuple(f"Q{i}" for i in range(1, 6))
BOOK_P = ("P8", "P9", "P10", "P11", "P12")
Q_UNDER_M = ("Q3", "Q4", "Q5")  # Q1 / Q2 are balanced by the M selection itself ("Наслідок" of control M)
SIGNED = frozenset({"P1", "P2", "P3", "P4", "P6", "P7", "P8", "P9", "P10", "P11", "P12", "Q1", "Q2", "Q3"})
LARGE_USD = 500_000.0
POC_TICK_USD = 10.0
VOL_WIN_MIN = 15
VOL_BLOCKS = 96
RV_WIN_MIN = 60
RV_PRIOR_MIN = 1440
WALL_LOOKBACK_MIN = 30
STABLE_TRAIN, STABLE_TEST = 0.58, 0.55
FALSE_STABLE_PER_FACTOR = 0.046 * 0.18  # card, "Стабільні фактори": P(false stable) per factor under H0
LIVE_AUC_MIN = 0.60  # card, "Читання ✓": robustness (в) must reach this for item 5
POWER_FIT_MIN = 0.80
N_BOOT_RUN = 2000


@dataclass(frozen=True)
class Bars1m:
    """1m USD-M bars keyed by epoch minute (bar opening at that minute): close, high, low, quote volume in USD."""

    close: Mapping[int, float]
    high: Mapping[int, float]
    low: Mapping[int, float]
    qvol: Mapping[int, float]


def _agg_cols(agg: Mapping | None, start_ms: int, end_ms: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """aggTrades columns inside [start_ms, end_ms); None if the source is missing (``agg`` is None)."""
    if agg is None:
        return None
    ts = np.asarray(agg["ts_ms"], dtype=np.int64)
    m = (ts >= start_ms) & (ts < end_ms)
    return (
        ts[m],
        np.asarray(agg["price"], dtype=float)[m],
        np.asarray(agg["qty"], dtype=float)[m],
        np.asarray(agg["is_buyer_maker"], dtype=bool)[m],
    )


def taker_imbalance(agg: Mapping | None, start_ms: int, end_ms: int) -> float | None:
    """(taker buy - taker sell) / (buy + sell) in USD notional over [start_ms, end_ms); None without data or trades."""
    c = _agg_cols(agg, start_ms, end_ms)
    if c is None:
        return None
    _, px, q, ibm = c
    v = px * q
    buy, sell = float(v[~ibm].sum()), float(v[ibm].sum())
    return None if buy + sell <= 0 else (buy - sell) / (buy + sell)


def large_net_share(agg: Mapping | None, start_ms: int, end_ms: int, min_usd: float = LARGE_USD) -> float | None:
    """Net USD notional of large taker orders (same-ms runs merged, >= ``min_usd``) over all USD notional."""
    c = _agg_cols(agg, start_ms, end_ms)
    if c is None:
        return None
    ts, px, q, ibm = c
    total = float((px * q).sum())
    if total <= 0:
        return None
    big = agg_flow.large_trades(ts, px, q, ibm, start_ms=start_ms, end_ms=end_ms, min_quote=min_usd)
    return sum(b["quote"] if b["side"] == "buy" else -b["quote"] for b in big) / total


def poc_offset(agg: Mapping | None, start_ms: int, end_ms: int, price: float | None, tick: float = POC_TICK_USD) -> float | None:
    """(price - POC) / price, POC = centre of the ``tick`` level with the most base volume over [start_ms, end_ms)."""
    c = _agg_cols(agg, start_ms, end_ms)
    if c is None or price is None or price <= 0:
        return None
    ts, px, q, ibm = c
    vp = agg_flow.volume_profile(ts, px, q, ibm, start_ms=start_ms, end_ms=end_ms, tick=tick)
    return None if vp["poc_mid"] is None else (price - vp["poc_mid"]) / price


def volume_ratio_log(qvol: Mapping[int, float], t0: int) -> float | None:
    """P5: log(quote volume of [t0-15, t0) / median of the 96 15-min sums of [t0-1455, t0-15)); None if any minute is
    missing or a volume is not positive."""

    def block(a: int) -> float | None:
        vs = [qvol.get(x) for x in range(a, a + VOL_WIN_MIN)]
        return None if any(v is None for v in vs) else float(sum(vs))  # type: ignore[arg-type]

    cur = block(t0 - VOL_WIN_MIN)
    prior = [block(t0 - VOL_WIN_MIN * (j + 2)) for j in range(VOL_BLOCKS)]
    if cur is None or any(p is None for p in prior):
        return None
    med = float(np.median(prior))
    return None if cur <= 0 or med <= 0 else math.log(cur / med)


def _rms_logret(close: Mapping[int, float], first: int, last: int) -> float | None:
    """RMS of 1m log returns log(close[m] / close[m-1]) for m in first..last; None if a close is missing."""
    cs = [close.get(x) for x in range(first - 1, last + 1)]
    if any(c is None or c <= 0 for c in cs):
        return None
    r = np.diff(np.log(np.asarray(cs, dtype=float)))
    return float(np.sqrt(np.mean(r * r)))


def price_factors(bars: Bars1m, t0: int, side: int) -> dict[str, float | None]:
    """Q1-Q5 at t0 for side ``side`` (+1 long, -1 short); Q1-Q3 multiplied by the side as registered."""
    out: dict[str, float | None] = dict.fromkeys(Q_NAMES)
    r = returns_at(bars.close, t0)
    if r is not None:
        out["Q1"], out["Q2"] = side * r[0], side * r[1]
    c1, h1, l1 = bars.close.get(t0 - 1), bars.high.get(t0 - 1), bars.low.get(t0 - 1)
    hs = [bars.high.get(x) for x in range(t0 - 61, t0 - 1)]
    ls = [bars.low.get(x) for x in range(t0 - 61, t0 - 1)]
    if c1 and h1 is not None and l1 is not None and None not in hs and None not in ls:
        out["Q3"] = ((min(ls) - l1) if side > 0 else (h1 - max(hs))) / c1  # type: ignore[type-var,operator]
    h60 = [bars.high.get(x) for x in range(t0 - RV_WIN_MIN, t0)]
    l60 = [bars.low.get(x) for x in range(t0 - RV_WIN_MIN, t0)]
    if c1 and None not in h60 and None not in l60:
        out["Q4"] = (max(h60) - min(l60)) / c1  # type: ignore[type-var,operator]
    a = _rms_logret(bars.close, t0 - RV_WIN_MIN, t0 - 1)
    b = _rms_logret(bars.close, t0 - RV_WIN_MIN - RV_PRIOR_MIN, t0 - RV_WIN_MIN - 1)
    if a and b:
        out["Q5"] = math.log(a / b)
    return out


def usable_book_row(row: Mapping | None) -> bool:
    """A fold row counts unless it is from the warm-up (source 'warm' with ``warm_s`` < WARM_MS / 1000)."""
    if not isinstance(row, Mapping):
        return False
    ws = row.get("warm_s")
    return not (row.get("source") == "warm" and (ws is None or ws < WARM_MS // 1000))


def _imb(row: Mapping | None, band: str) -> float | None:
    if not usable_book_row(row):
        return None
    b, a = row.get(f"bid_usd_{band}"), row.get(f"ask_usd_{band}")  # type: ignore[union-attr]
    if b is None or a is None or b + a <= 0:
        return None
    return (b - a) / (b + a)


def warm_row_share(rows: Mapping[int, Mapping], t0: int) -> float:
    """Share of the 31 minutes t0-31 .. t0-1 with a usable fold row from source 'warm' (depth a lower bound there);
    the same rule as the ``--select`` coverage index. Descriptive only (registration 27.12: reported, not a filter)."""
    n = sum(1 for x in range(t0 - WALL_LOOKBACK_MIN - 1, t0) if usable_book_row(rows.get(x)) and rows[x].get("source") == "warm")
    return n / (WALL_LOOKBACK_MIN + 1)


def book_factors(rows: Mapping[int, Mapping], walls: Sequence[Mapping] | None, t0: int) -> dict[str, float | None]:
    """P8-P12 before the side sign. ``rows``: fold rows by epoch minute (``ts // 60``); ``walls``: wall events of every
    hour file meeting [t0-30, t0] (None if any of those files is missing or bad). P12 needs a usable row on every
    minute t0-31 .. t0-1 (unknown != 0)."""
    out: dict[str, float | None] = dict.fromkeys(BOOK_P)
    r1, r16 = rows.get(t0 - 1), rows.get(t0 - 16)
    out["P8"], out["P9"] = _imb(r1, "05"), _imb(r1, "1")
    p8_16 = _imb(r16, "05")
    if out["P8"] is not None and p8_16 is not None:
        out["P10"] = out["P8"] - p8_16
    if usable_book_row(r1) and r1.get("walls_bid") is not None and r1.get("walls_ask") is not None:  # type: ignore[union-attr]
        out["P11"] = float(r1["walls_bid"] - r1["walls_ask"])  # type: ignore[index]
    if walls is not None and all(usable_book_row(rows.get(x)) for x in range(t0 - WALL_LOOKBACK_MIN - 1, t0)):
        lo, hi = (t0 - WALL_LOOKBACK_MIN) * MINUTE_MS, t0 * MINUTE_MS
        n = 0
        for w in walls:
            cm = w.get("close_ms")
            if w.get("reason") == "withdrawn" and cm is not None and lo <= cm < hi:
                n += 1 if w.get("side") == "bid" else (-1 if w.get("side") == "ask" else 0)
        out["P12"] = float(n)
    return out


def entry_factors(
    t0: int,
    side: int,
    bars: Bars1m,
    agg_um: Mapping | None,
    agg_spot: Mapping | None,
    book_rows: Mapping[int, Mapping],
    walls: Sequence[Mapping] | None,
) -> dict[str, float | None]:
    """All registered factors P1-P12 and Q1-Q5 at minute t0 for side ``side`` (None = missing, never 0)."""
    if side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    t_ms = t0 * MINUTE_MS
    w15, w60 = t_ms - 15 * MINUTE_MS, t_ms - 60 * MINUTE_MS
    raw: dict[str, float | None] = {
        "P1": taker_imbalance(agg_um, w15, t_ms),
        "P2": taker_imbalance(agg_spot, w15, t_ms),
        "P3": taker_imbalance(agg_um, w60, t_ms),
        "P5": volume_ratio_log(bars.qvol, t0),
        "P6": large_net_share(agg_um, w15, t_ms),
        "P7": poc_offset(agg_um, w60, t_ms, bars.close.get(t0 - 1)),
        **book_factors(book_rows, walls, t0),
    }
    raw["P4"] = None if raw["P1"] is None or raw["P2"] is None else raw["P2"] - raw["P1"]
    out = {k: (None if raw[k] is None else (side * raw[k] if k in SIGNED else raw[k])) for k in P_NAMES}  # type: ignore[operator]
    out.update(price_factors(bars, t0, side))
    return out


@dataclass(frozen=True)
class Obs:
    """One row of the factor stage: his trade (``y`` = 1) or a control (``y`` = 0) of trade ``tid``; ``day`` is the ET
    date (bootstrap block); ``own`` = the control lies in the trade's own 30-min ET bucket (trades: True)."""

    tid: int
    y: int
    minute: int
    day: date
    x: Mapping[str, float | None]
    own: bool = True


def complete(obs: Iterable[Obs], names: Sequence[str]) -> list[Obs]:
    """Rows with every factor of ``names`` present and finite (registered rule: a row with a missing factor is out)."""
    return [o for o in obs if all(o.x.get(n) is not None and math.isfinite(o.x[n]) for n in names)]  # type: ignore[arg-type]


def paired(obs: Iterable[Obs]) -> list[Obs]:
    """Trades with at least one control among ``obs`` and every control (controls of a dropped trade stay)."""
    obs = list(obs)
    with_ctl = {o.tid for o in obs if o.y == 0}
    return [o for o in obs if o.y == 0 or o.tid in with_ctl]


def orphan_controls(obs: Iterable[Obs]) -> int:
    """Controls whose own trade is not among ``obs`` (it dropped out on a missing factor; they stay in the AUC)."""
    obs = list(obs)
    have = {o.tid for o in obs if o.y == 1}
    return sum(1 for o in obs if o.y == 0 and o.tid not in have)


def drop_cross_cut(obs: Mapping[str, Sequence[Obs]], cut_day: date) -> tuple[dict[str, list[Obs]], dict[str, int]]:
    """Re-split rule of robustness (д) (amendment 27.12 (8), fixed before any factor value): after the trades are
    re-assigned by the new cut, a test control with ET day < ``cut_day`` and a train control with ET day >= ``cut_day``
    are dropped (controls were chosen inside the old parts, so some lie on the other side of the new cut). Trades
    are kept; the weights 1/k_i are counted afterwards over what is left (``obs_weights``). Returns the rows and the
    number dropped per part."""
    out: dict[str, list[Obs]] = {}
    dropped: dict[str, int] = {}
    for part, rows in obs.items():
        wrong = (lambda d: d < cut_day) if part == "test" else (lambda d: d >= cut_day)
        out[part] = [o for o in rows if o.y == 1 or not wrong(o.day)]
        dropped[part] = len(rows) - len(out[part])
    return out, dropped


def obs_weights(obs: Sequence[Obs]) -> np.ndarray:
    """Weight 1 per trade, 1/k_i per control, k_i = controls of the same trade among ``obs`` (after exclusions)."""
    k = Counter(o.tid for o in obs if o.y == 0)
    return np.array([1.0 if o.y == 1 else 1.0 / k[o.tid] for o in obs])


@dataclass(frozen=True)
class Fit:
    names: tuple[str, ...]
    mean: np.ndarray
    sd: np.ndarray
    beta: np.ndarray  # [intercept, coefficients on standardised factors]
    n_trades: int
    n_controls: int


def _matrix(obs: Sequence[Obs], names: Sequence[str]) -> np.ndarray:
    return np.array([[float(o.x[n]) for n in names] for o in obs], dtype=float).reshape(len(obs), len(names))  # type: ignore[arg-type]


def fit_model(train: Sequence[Obs], names: Sequence[str], lam: float = L2_LAMBDA) -> Fit:
    """Registered model on the complete train rows: standardise by train mean / SD (SD 0 -> 1), L2 logistic, no
    sample weights, no tuning."""
    rows = complete(train, names)
    y = np.array([o.y for o in rows], dtype=float)
    if not rows or y.min() == y.max():
        raise ValueError("train needs trades and controls with complete factors")
    x = _matrix(rows, names)
    m, sd = x.mean(0), x.std(0)
    sd = np.where(sd > 0, sd, 1.0)
    b = fit_l2_logistic((x - m) / sd, y, lam)
    return Fit(tuple(names), m, sd, b, int(y.sum()), int(len(y) - y.sum()))


def score(fit: Fit, obs: Sequence[Obs]) -> np.ndarray:
    """Linear score (log-odds without the intercept) of complete rows; the caller passes complete rows only."""
    return ((_matrix(obs, fit.names) - fit.mean) / fit.sd) @ fit.beta[1:]


@dataclass(frozen=True)
class AucResult:
    n_trades: int
    n_controls: int
    n_trade_days: int
    auc: float
    lo: float
    hi: float
    dropped: float  # share of bootstrap draws without a trade or a control


NAN_RESULT = AucResult(0, 0, 0, float("nan"), float("nan"), float("nan"), float("nan"))


def evaluate(scores: Sequence[float], obs: Sequence[Obs], days: Sequence[date], seed: int = SEED, n_boot: int = N_BOOT_RUN) -> AucResult:
    """Weighted AUC (control weight 1/k_i over ``obs``) with the percentile CI of the day-block bootstrap over the
    NYSE ``days`` of the part (every trade and control of a drawn day enters with its multiplicity). Rows must be
    ``paired``; without a trade or a control the result is NaN. ``n_boot`` 0 -> AUC only."""
    s = np.asarray(scores, dtype=float)
    y = np.array([o.y for o in obs])
    if len(obs) == 0 or y.min() == y.max():
        return NAN_RESULT
    w = obs_weights(obs)
    di = {d: i for i, d in enumerate(days)}
    if any(o.day not in di for o in obs):
        raise ValueError("an observation lies outside the bootstrap days")
    dd = np.array([di[o.day] for o in obs])
    t, c = y == 1, y == 0
    auc = weighted_auc(s[t], s[c], w[c])
    if n_boot <= 0:
        lo = hi = dr = float("nan")
    else:
        lo, hi, dr = day_block_bootstrap(s[t], dd[t], s[c], w[c], dd[c], len(days), np.random.default_rng(seed), n_boot)
    return AucResult(int(t.sum()), int(c.sum()), len(set(dd[t].tolist())), auc, lo, hi, dr)


def model_auc(
    train: Sequence[Obs], test: Sequence[Obs], names: Sequence[str], days: Sequence[date], seed: int = SEED, n_boot: int = N_BOOT_RUN
) -> tuple[Fit, AucResult]:
    """Fit on the train part, score the complete paired test rows, weighted AUC and its day-block CI."""
    fit = fit_model(paired(complete(train, names)), names)
    rows = paired(complete(test, names))
    return fit, evaluate(score(fit, rows), rows, days, seed, n_boot) if rows else NAN_RESULT


def single_factor(train: Sequence[Obs], test: Sequence[Obs], name: str) -> dict[str, float | int | bool | None]:
    """Weighted single-factor AUC on train and test; orientation from train (AUC < 0.5 -> the factor is negated);
    ``stable`` = oriented train >= 0.58 and oriented test >= 0.55 (exploratory, no gate)."""
    tr, te = paired(complete(train, [name])), paired(complete(test, [name]))
    out: dict[str, float | int | bool | None] = {"n_train": sum(o.y for o in tr), "n_test": sum(o.y for o in te)}
    a_tr = evaluate([float(o.x[name]) for o in tr], tr, sorted({o.day for o in tr}), n_boot=0).auc if tr else float("nan")  # type: ignore[arg-type]
    a_te = evaluate([float(o.x[name]) for o in te], te, sorted({o.day for o in te}), n_boot=0).auc if te else float("nan")  # type: ignore[arg-type]
    sign = 1.0 if not a_tr < 0.5 else -1.0
    o_tr = a_tr if sign > 0 else 1 - a_tr
    o_te = a_te if sign > 0 else 1 - a_te
    out.update({"auc_train": a_tr, "auc_test": a_te, "sign": sign, "oriented_train": o_tr, "oriented_test": o_te})
    out["stable"] = bool(o_tr >= STABLE_TRAIN and o_te >= STABLE_TEST)
    return out


def false_stable_any(n_factors: int, p: float = FALSE_STABLE_PER_FACTOR) -> float:
    """Probability under H0 that at least one of ``n_factors`` independent factors looks stable."""
    return 1 - (1 - p) ** n_factors


def own_bucket(obs: Sequence[Obs]) -> list[Obs]:
    """Descriptive row (26.12 (6б)): only controls from the trade's own 30-min ET bucket; trades left without one drop."""
    return paired([o for o in obs if o.y == 1 or o.own])


def top_trade_days(obs: Sequence[Obs], n: int = 2) -> list[date]:
    """The ``n`` days with the most trades (ties: the earlier day first)."""
    cnt = Counter(o.day for o in obs if o.y == 1)
    return [d for d, _ in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


def without_days(obs: Sequence[Obs], days: Iterable[date]) -> list[Obs]:
    drop = set(days)
    return paired([o for o in obs if o.day not in drop])


def gate_verdict(auc: float, lo: float, power_fit_075: float, live_auc: float | None = None) -> tuple[str, str]:
    """Registered verdict (27.12): AUC >= 0.65 and CI lower bound > 0.55 -> ✓ (item 5 only if the live-only AUC >= 0.60,
    else "possible publication selection"); failed and fit power at 0.75 >= 0.80 -> ✗ (AUC >= 0.75 rejected, 0.70 not
    excluded); failed with less power, or no AUC -> ◯."""
    if not (math.isfinite(auc) and math.isfinite(lo)):
        return "◯", "no AUC (no paired rows)"
    if auc >= GATE_AUC and lo > GATE_LO:
        if live_auc is not None and math.isfinite(live_auc) and live_auc >= LIVE_AUC_MIN:
            return "✓", "gate passed; live-only AUC >= 0.60: item 5 may start"
        return "✓", "gate passed; possible publication selection (live-only AUC < 0.60 or n/a): item 5 does not start"
    if power_fit_075 >= POWER_FIT_MIN:
        return "✗", "gate failed: discrimination with AUC >= 0.75 rejected, 0.70 not excluded"
    return "◯", "gate failed with fit power at 0.75 < 0.80: too little data"
