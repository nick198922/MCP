"""Savage margin shorts, item 2: did the Binance borrow rate of the alts he shorted differ from matched controls?

Card: docs/ideas/IDEA-20261227-savage-margin-shorts.md, item 2 (registration «Попередня реєстрація п. 2»).

Pure functions, no I/O. Days are integer UTC day numbers counted from the Unix epoch (day 0 = 1970-01-01). Borrow
rates are decimal fractions PER DAY (CoinGlass ``interest_rate`` is percent per day: divide by 100 before use).

Design: each event (journal date D, coin) is a matched set with up to K controls of the same day. The score of a unit
is a borrow feature known before day D starts (rate of day D - lag and its changes). The matched AUC is the mean
over events of U = share of the event's controls scoring below the event (ties count one half): 0.5 = no
discrimination, 1 = the event always has the higher score.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from statistics import NormalDist
from typing import Any

import numpy as np

from tradedesk.analytics.savage_margin_class import NON_ALT

DAY_MS = 86_400_000

FEATURES = ("level", "ch1", "ch7")

# Units that are never controls (nor events): majors / metals / FX of item 1 plus stablecoins and wrapped majors.
EXCLUDED = NON_ALT | frozenset(
    {
        "USDC",
        "USDT",
        "FDUSD",
        "TUSD",
        "USDP",
        "BUSD",
        "DAI",
        "USDE",
        "USD1",
        "RLUSD",
        "PYUSD",
        "BFUSD",
        "XUSD",
        "AEUR",
        "EURI",
        "PAXG",
        "WBTC",
        "WBETH",
        "BETH",
        "STETH",
    }
)


def day_of_ms(ms: int | float) -> int:
    """UTC day number of an epoch time in milliseconds (floor)."""
    return int(ms // DAY_MS)


def daily_rate_map(rows: Sequence[Mapping[str, Any]]) -> dict[int, float]:
    """CoinGlass 1d rows ``{"time": ms at 00:00 UTC, "interest_rate": percent per day}`` -> {day: fraction per day}.

    Rows with a missing or negative value are skipped; a duplicate day keeps the last row."""
    out: dict[int, float] = {}
    for r in rows:
        t, v = r.get("time"), r.get("interest_rate")
        if t is None or v is None:
            continue
        v = float(v)
        if not math.isfinite(v) or v < 0:
            continue
        out[day_of_ms(int(t))] = v / 100.0
    return out


def _log_change(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return math.log(a / b)


def borrow_features(rates: Mapping[int, float], event_day: int, *, lag: int = 1) -> dict[str, float | None]:
    """Borrow features of a coin for an event on ``event_day``, from the rate rows of days <= event_day - lag only.

    level = r(D - lag); ch1 = ln r(D - lag) / r(D - lag - 1); ch7 = ln r(D - lag) / r(D - lag - 7). A feature is None
    when one of its days has no row (exact day, no forward fill) or a rate is zero for a log change."""
    if lag < 1:
        raise ValueError("lag must be >= 1 (the rate of the event day itself is not known before the day starts)")
    d0 = event_day - lag
    r0 = rates.get(d0)
    return {
        "level": r0,
        "ch1": _log_change(r0, rates.get(d0 - 1)),
        "ch7": _log_change(r0, rates.get(d0 - 7)),
    }


def quantile_bins(values: Mapping[str, float], n_bins: int = 5) -> dict[str, int]:
    """Bin 0..n_bins-1 of each key by the rank of its value (ties by key): bin = floor(rank * n_bins / n)."""
    if n_bins < 1:
        raise ValueError("n_bins must be >= 1")
    order = sorted(values, key=lambda k: (values[k], k))
    n = len(order)
    return {k: (i * n_bins) // n for i, k in enumerate(order)}


def match_controls(
    events: Sequence[str],
    units: Mapping[str, tuple[float, float]],
    *,
    k: int,
    rng: np.random.Generator,
    n_bins: int = 5,
    use_bins: bool = True,
) -> dict[str, list[str]]:
    """Controls of one day's events.

    ``units``: every eligible coin of the day (events included) -> (log turnover, 24h return), both from the bar of
    the day before the event. Bins: quantiles of log turnover over all ``units``. Each event (taken in a random order
    drawn from ``rng``) gets the ``k`` non-event coins of its own turnover bin (any bin if ``use_bins`` is False)
    nearest by |24h return difference|, ties broken by a random key; without replacement within the day. Events
    missing from ``units`` get an empty list."""
    ev = [e for e in events if e in units]
    bins = quantile_bins({c: v[0] for c, v in units.items()}, n_bins) if use_bins else dict.fromkeys(units, 0)
    evset = set(events)
    free = sorted(c for c in units if c not in evset)
    tie = {c: float(x) for c, x in zip(free, rng.random(len(free)), strict=True)}
    used: set[str] = set()
    out: dict[str, list[str]] = {e: [] for e in events}
    for i in rng.permutation(len(ev)):
        e = ev[int(i)]
        cand = [c for c in free if c not in used and bins[c] == bins[e]]
        cand.sort(key=lambda c: (abs(units[c][1] - units[e][1]), tie[c]))
        pick = cand[:k]
        used.update(pick)
        out[e] = pick
    return out


def set_u(event_score: float | None, control_scores: Sequence[float | None]) -> float | None:
    """U of one matched set: share of controls with a score below the event's (ties 0.5). Controls without a score
    are dropped; None when the event has no score or no control has one."""
    if event_score is None:
        return None
    cs = [c for c in control_scores if c is not None]
    if not cs:
        return None
    below = sum(1.0 for c in cs if c < event_score) + 0.5 * sum(1.0 for c in cs if c == event_score)
    return below / len(cs)


def matched_auc(us: Sequence[float]) -> float | None:
    """Mean U over matched sets (the matched-set AUC); None with no sets."""
    return float(np.mean(us)) if len(us) else None


def null_se(n_controls: Sequence[int]) -> float | None:
    """Standard error of the matched AUC under H0 (event exchangeable within its set, no ties, independent sets):
    U of a set with k controls is uniform on {0, 1/k, ..., 1}, variance (k + 2) / (12 k)."""
    ks = [k for k in n_controls if k >= 1]
    if not ks:
        return None
    return math.sqrt(sum((k + 2) / (12.0 * k) for k in ks)) / len(ks)


def z_gate(m_tests: int, alpha: float = 0.05) -> float:
    """Two-sided normal quantile with Bonferroni over ``m_tests``: z_{1 - alpha / (2 m)}."""
    return NormalDist().inv_cdf(1.0 - alpha / (2.0 * m_tests))


def mde_auc(se: float, *, m_tests: int = 3, alpha: float = 0.05, power: float = 0.80) -> float:
    """Minimum detectable AUC - 0.5 at ``power`` with a Bonferroni two-sided test over ``m_tests`` features."""
    return (z_gate(m_tests, alpha) + NormalDist().inv_cdf(power)) * se


def permutation_p(
    sets: Sequence[tuple[float, Sequence[float]]],
    observed: float,
    *,
    n_perm: int = 10_000,
    seed: int = 20261227,
) -> float | None:
    """One-sided permutation p-value for AUC >= ``observed``: in each set (event score, control scores, all present)
    the event label goes to a uniformly drawn member; p = (1 + #{perm AUC >= observed}) / (1 + n_perm)."""
    good = [(e, list(cs)) for e, cs in sets if cs]
    if not good:
        return None
    rng = np.random.default_rng(seed)
    members = [np.asarray([e, *cs], dtype=float) for e, cs in good]
    sizes = np.asarray([m.size for m in members])
    # U of member j against the others of its set, precomputed per set.
    u_tab = []
    for m in members:
        less = (m[None, :] < m[:, None]).sum(axis=1)
        ties = (m[None, :] == m[:, None]).sum(axis=1) - 1
        u_tab.append((less + 0.5 * ties) / (m.size - 1))
    hits = 0
    for _ in range(n_perm):
        pick = (rng.random(len(members)) * sizes).astype(int)
        auc = float(np.mean([u_tab[i][pick[i]] for i in range(len(members))]))
        if auc >= observed - 1e-12:
            hits += 1
    return (1 + hits) / (1 + n_perm)


def feature_verdict(auc: float | None, ci: tuple[float, float] | None, *, gate_auc: float = 0.65, gate_lo: float = 0.55) -> bool:
    """Gate of one feature (main card item 4): AUC >= 0.65 and lower CI bound > 0.55."""
    return auc is not None and ci is not None and auc >= gate_auc and ci[0] > gate_lo


def overall_verdict(
    results: Mapping[str, Mapping[str, Any]],
    *,
    mde: float | None,
    max_mde: float = 0.15,
    kill_auc: float = 0.60,
) -> str:
    """Registered decision rule over the features' ``{"auc", "ci"}``:

    '✓' if any feature passes ``feature_verdict``; else '◯' if underpowered (``mde`` None or > ``max_mde``); else
    '✗' if every feature has AUC < ``kill_auc`` (the card's kill criterion); else '≈' if the best feature has a lower
    CI bound > 0.5; else '◯'."""
    if any(feature_verdict(r.get("auc"), r.get("ci")) for r in results.values()):
        return "✓"
    if mde is None or mde > max_mde:
        return "◯"
    aucs = [r.get("auc") for r in results.values() if r.get("auc") is not None]
    if not aucs or all(a < kill_auc for a in aucs):
        return "✗" if aucs else "◯"
    best = max((r for r in results.values() if r.get("auc") is not None), key=lambda r: r["auc"])
    if best.get("ci") is not None and best["ci"][0] > 0.5:
        return "≈"
    return "◯"


def score_sets(
    matches: Mapping[Any, Sequence[Any]],
    score: Callable[[Any], float | None],
) -> list[tuple[Any, float, list[float]]]:
    """(event key, event score, control scores present) for each event with a score and at least one scored control."""
    out = []
    for e, cs in matches.items():
        se = score(e)
        if se is None:
            continue
        sc = [s for s in (score(c) for c in cs) if s is not None]
        if sc:
            out.append((e, se, sc))
    return out
