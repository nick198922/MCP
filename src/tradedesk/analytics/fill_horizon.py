"""Fill share of resting-limit placements within a fixed horizon (IDEA-20261030-demo-setups-depth, item «S17 — частка
заповнення на фіксованому горизонті»; registration of 2026-12-29 in the card's «Прогрес»).

The checkpoint row «S17 1d: частка заповнення» counts a placement only once its 90-day limit deadline has passed, so
for months it shows nothing. This module counts a placement as soon as a fixed horizon (``horizon_ms``, registered:
14 days) from its anchor has passed, and asks only «filled within the horizon?». The same rule serves both sides:

* anchor: the close of the signal bar (the passport places the limit there; the demo a little later, so its own
  horizon is at most minutes shorter); equals ``rest_until`` minus the limit's wait for S17;
* filled within the horizon: a known fill time ``fill_ms`` with ``fill_ms < anchor_ms + horizon_ms`` and
  ``fill_ms <= now_ms`` (a fill after ``now_ms`` is unknown at ``now_ms``);
* in the denominator: every placement whose horizon has passed (``anchor_ms + horizon_ms <= now_ms``), filled or
  not; younger placements are counted apart (``young``, ``young_filled``), never in the share, so early fills of
  young placements cannot lift it (right censoring);
* a placement known to be filled but with an unknown fill time (``known=False``) is out of both counts and
  counted in ``unknown`` once its horizon has passed (in ``young`` / ``young_filled`` before).

Pure: no I/O, time is a parameter. Wilson 95 % interval as in ``catalyst_scalp.wilson_ci``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .catalyst_scalp import wilson_ci

DAY_MS = 86_400_000


@dataclass(frozen=True)
class Placement:
    anchor_ms: int  # close of the signal bar, UTC ms
    fill_ms: int | None  # fill time, UTC ms; None = not filled (as far as the source knows)
    known: bool = True  # False: filled, fill time unknown


@dataclass(frozen=True)
class HorizonFill:
    k: int  # filled within the horizon, among the placements whose horizon has passed
    n: int  # placements whose horizon has passed
    lo: float  # Wilson 95 % (nan for n = 0)
    hi: float
    young: int  # horizon not passed yet (not in the share)
    young_filled: int  # of those, already filled by now (descriptive)
    unknown: int  # horizon passed, filled at an unknown time: out of k and n

    @property
    def share(self) -> float | None:
        return self.k / self.n if self.n else None


def horizon_fill(placements: Iterable[Placement], horizon_ms: int, now_ms: int) -> HorizonFill:
    """Placements filled within ``horizon_ms`` of their anchor, over those whose horizon has passed by ``now_ms``."""
    if horizon_ms <= 0:
        raise ValueError("horizon_ms must be positive")
    k = n = young = young_filled = unknown = 0
    for p in placements:
        end = p.anchor_ms + horizon_ms
        filled_now = (not p.known) or (p.fill_ms is not None and p.fill_ms <= now_ms)
        if end > now_ms:
            young += 1
            young_filled += int(filled_now)
            continue
        if not p.known:
            unknown += 1
            continue
        n += 1
        k += int(p.fill_ms is not None and p.fill_ms <= now_ms and p.fill_ms < end)
    lo, hi = wilson_ci(k, n)
    return HorizonFill(k=k, n=n, lo=lo, hi=hi, young=young, young_filled=young_filled, unknown=unknown)


def combine(parts: Iterable[HorizonFill]) -> HorizonFill:
    """Sum of per-group counts (the passport: one group per coin, each with ``now_ms`` = the end of its 1h data, so
    a placement whose horizon runs past the coin's data is censored as ``young``), with the Wilson CI of the sum."""
    k = n = young = young_filled = unknown = 0
    for h in parts:
        k, n, unknown = k + h.k, n + h.n, unknown + h.unknown
        young, young_filled = young + h.young, young_filled + h.young_filled
    lo, hi = wilson_ci(k, n)
    return HorizonFill(k=k, n=n, lo=lo, hi=hi, young=young, young_filled=young_filled, unknown=unknown)
