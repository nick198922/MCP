"""«One signal day — one bet»: how much of a demo sample's mean R rests on a single signal day (weekly audit 08.12).

Pure functions, no I/O; time is a parameter. The registration is in ``docs/ideas/IDEA-20261030-demo-setups-depth.md``,
section «Попередня реєстрація: один день сигналу — одна ставка (облік, усі сетапи демо)». The rows are descriptive
(no verdict, no threshold) and are computed on exactly the sample whose mean R they accompany, with the same R key:

- the number of signal days: distinct UTC dates of ``signal_ts`` (the signal bar's open, ms; the same day as the CI
  cluster); a trade without ``signal_ts`` is not a day, is counted apart and stays in n, the sum and the rest;
- the best day: the date with the largest sum of R (a tie goes to the earlier date); its n and sum;
- its share of the sample's sum of R, only when that sum is > 0 (else None: «—»); it can exceed 100 %;
- the mean R of the trades outside that day (None when none is left).

For shorts, the same-candle placebo Δ (protocol v2, ``scripts/verify_demo_vs_placebo.py``) covers 4h shorts only (the
06.12 registration: a 1d short holds 30 days) and is valid only once the last placebo horizon has passed; ``placebo_scope``
gives the shorts in scope and two lower bounds of that horizon (the v2 run takes every trade of the setups in its window,
so 1d trades and open trades can move it later), ``placebo_text`` the row (the Δ itself comes from the v2 run's rows).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

PLACEBO_TFS: tuple[str, ...] = ("4h",)  # protocol v2 of 06.12: 4h shorts; a 1d short (30-day hold) is out
SUM_EPS = 1e-9


def _r(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def signal_day(ts_ms: Any) -> str | None:
    """UTC date (YYYY-MM-DD) of a ms timestamp; None for a missing or non-numeric one."""
    v = _r(ts_ms)
    return None if v is None else datetime.fromtimestamp(int(v) / 1000, UTC).date().isoformat()


@dataclass(frozen=True)
class DayShare:
    n: int  # trades with a finite R
    mean: float | None
    total: float
    n_days: int
    no_signal: int  # trades with an R but no signal time (not a day; in n, total and the rest)
    best_day: str | None
    best_n: int
    best_total: float
    best_share: float | None  # best_total / total when total > 0
    rest_n: int
    rest_mean: float | None


def day_share(rows: Sequence[Mapping[str, Any]], key: str = "r_multiple", ts_key: str = "signal_ts") -> DayShare:
    """The registered rows over ``rows`` (rows without a finite ``key`` are ignored)."""
    vals = [(signal_day(r.get(ts_key)), x) for r in rows if (x := _r(r.get(key))) is not None]
    sums: dict[str, float] = defaultdict(float)
    cnt: dict[str, int] = defaultdict(int)
    for d, x in vals:
        if d is not None:
            sums[d] += x
            cnt[d] += 1
    n = len(vals)
    total = sum(x for _, x in vals)
    mean = total / n if n else None
    no_sig = sum(1 for d, _ in vals if d is None)
    if not sums:
        return DayShare(n, mean, total, 0, no_sig, None, 0, 0.0, None, n, mean)
    best = min(sums, key=lambda d: (-sums[d], d))
    rest = [x for d, x in vals if d != best]
    share = sums[best] / total if total > SUM_EPS else None
    return DayShare(
        n, mean, total, len(sums), no_sig, best, cnt[best], sums[best], share, len(rest), sum(rest) / len(rest) if rest else None
    )


def day_share_text(d: DayShare) -> str:
    """One Ukrainian line of the rows (descriptive)."""
    if not d.n:
        return "днів сигналу 0 (закритих угод із R немає)"
    share = "—" if d.best_share is None else f"{d.best_share:.0%}"
    rest = "—" if d.rest_mean is None else f"{d.rest_mean:+.3f}"
    head = f"днів сигналу {d.n_days}" + (f" (+ угод без часу сигналу {d.no_signal})" if d.no_signal else "")
    if d.best_day is None:
        return f"{head}; найкращого дня нема; лише описово"
    return (
        f"{head}; найкращий день {d.best_day}: n {d.best_n}, Σ R {d.best_total:+.2f} з {d.total:+.2f} "
        f"(частка {share}); середній R без нього {rest} (n {d.rest_n}); лише описово"
    )


@dataclass(frozen=True)
class PlaceboScope:
    shorts: int  # 4h shorts of the sample with a signal time (in the Δ)
    shorts_1d: int  # 1d shorts: outside the Δ (the 06.12 registration)
    shorts_other: int  # other shorts outside the Δ: no signal time, or another timeframe
    horizon_ms: int | None  # max(signal_ts + bar + hold) over the in-scope shorts: a lower bound for a v2 run
    all_horizon_ms: int | None  # the same over every row of the sample (any side, any known timeframe): v2 waits for it too
    ready: bool | None  # now_ms >= both horizons: still not a promise (open trades block v2); None: no now (time-free text)


def _end(r: Mapping[str, Any], tf_ms: Mapping[str, int], hold: Callable[[str, str], int]) -> int | None:
    ts, tf = _r(r.get("signal_ts")), r.get("timeframe")
    if ts is None or tf not in tf_ms:
        return None
    return int(ts) + int(tf_ms[str(tf)]) + int(hold(str(r.get("setup")), str(tf)))


def placebo_scope(
    rows: Sequence[Mapping[str, Any]],
    now_ms: int | None,
    tf_ms: Mapping[str, int],
    hold: Callable[[str, str], int],
) -> PlaceboScope:
    """Shorts of ``rows`` in the protocol v2 scope and two placebo horizons: over those shorts and over every row of the
    sample (``verify_demo_vs_placebo.py --stage run`` takes every trade of the setups in its signal window, any side and
    timeframe, and refuses until the last one's horizon has passed and while the window holds open trades). Both are
    lower bounds: rows outside ``rows`` (open trades, other versions) can only move the date later. ``now_ms`` None: not
    judged, so a report repeated later on the same cutoff prints the same row."""
    shorts = [r for r in rows if r.get("side") == "short"]
    inn = [r for r in shorts if r.get("timeframe") in PLACEBO_TFS and _r(r.get("signal_ts")) is not None]
    n1d = sum(1 for r in shorts if r.get("timeframe") == "1d")
    ends = [e for r in inn if (e := _end(r, tf_ms, hold)) is not None]
    alls = [e for r in rows if (e := _end(r, tf_ms, hold)) is not None]
    hz, hz_all = (max(ends) if ends else None), (max(alls) if alls else None)
    last = max((h for h in (hz, hz_all) if h is not None), default=None)
    ready = None if now_ms is None else (last is not None and now_ms >= last)
    return PlaceboScope(len(inn), n1d, len(shorts) - len(inn) - n1d, hz, hz_all, ready)


def _utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M")


EXACT = (
    "точну дату дає verify_demo_vs_placebo.py --stage counts: прогін v2 бере всі угоди сетапів у вікні "
    "(лонги й 1d теж) і відмовляє, поки у вікні є відкриті угоди"
)


def placebo_text(scope: PlaceboScope, delta_line: str | None = None) -> str:
    """The shorts row: the v2 Δ line when given, else why it is not here. Never a promise that v2 runs: the dates are
    lower bounds from this sample (``placebo_scope``), the exact one is in ``verify_demo_vs_placebo.py --stage counts``."""
    out = [f"1d {scope.shorts_1d}"] if scope.shorts_1d else []
    out += [f"без часу сигналу / інший таймфрейм {scope.shorts_other}"] if scope.shorts_other else []
    if not scope.shorts:
        tail = f" (шортів поза протоколом v2: {', '.join(out)})" if out else ""
        return f"Δ до плацебо тієї самої свічки: 4h-шортів у вибірці нема{tail}"
    head = f"Δ до плацебо тієї самої свічки (протокол v2, 4h-шортів {scope.shorts}"
    head += f"; шортів поза ним: {', '.join(out)})" if out else ")"
    if delta_line is not None:
        return f"{head}: {delta_line.strip()}"
    hz = _utc(int(scope.horizon_ms or 0))
    later = scope.all_horizon_ms is not None and scope.all_horizon_ms > int(scope.horizon_ms or 0)
    bound = f"не раніше {hz} UTC (горизонт плацебо 4h-шортів вибірки)"
    if later:
        bound += f", а з усіма угодами вибірки — не раніше {_utc(int(scope.all_horizon_ms or 0))} UTC"
    if scope.ready is None:
        return f"{head}: тут без Δ (дати --placebo-rows <rows.json v2>); v2 {bound}; {EXACT}"
    if not scope.ready:
        return f"{head}: ще не можна — v2 {bound}; {EXACT}"
    last = _utc(max(int(scope.horizon_ms or 0), int(scope.all_horizon_ms or 0)))
    return (
        f"{head}: тут не рахується (потрібні свічки); горизонт плацебо угод вибірки минув ({last} UTC), але це ще не дозвіл на v2 — {EXACT}"
    )
