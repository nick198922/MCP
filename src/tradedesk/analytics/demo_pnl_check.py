"""Closed demo trades whose recorded P&L disagrees with their prices (pure: no I/O, numbers passed in).

Item 140 of docs/ideas/IDEA-20261102-standing-improvements.md. The demo trader sums the venue's closed-pnl rows into
``pnl_usd`` (fees included) but takes the exit price from the first row only (execution/demo_trader.py), so a trade
closed in parts would carry an exit price and reason that describe only part of the position. Rows whose P&L and prices
disagree are named in scripts/checkpoint_report.py so the owner knows which R values to look at; nothing here changes a
row.

For a ``closed`` ``demo_trade`` row the expected P&L is ``sign · (exit − entry) · qty − fees_usd``: ``sign`` is +1 for
``long`` and −1 for ``short``, ``entry`` is the average fill (``fill``) or, without one, the planned ``entry``, and
``fees_usd`` is subtracted only when the row has it. A row is flagged when ``|pnl_usd − expected|`` exceeds
``max(TOL_FRAC · entry · qty, TOL_USD)``. Rows missing ``pnl_usd``, ``exit``, ``qty`` or both entry prices, or with
another side, are not checked (counted by :func:`unchecked`). A disagreement is a sign to look, not proof of a wrong
R. Every one of the 11 trades flagged among those closed before 03.12 06:11 UTC was funding (below); a partial close
(exit price from the first row only) would show here too, but none was found then. A trade flagged later is not proven
either way: scripts/verify_demo_pnl_mismatch.py (without ``--cutoff``) checks it against public funding.

Found 26.11 (docs/verification/2026-11-26-demo-pnl-mismatch.md, analytics/demo_pnl_funding.py) for the 7 trades
closed before 26.11 16:00 UTC, rechecked 28.11 up to 27.11 22:40 UTC (8 trades) and 03.12 up to 03.12 06:11 UTC (the
report's 03.12 addendum, 11 trades): every flagged trade up to then was funding, not a partial close. Bybit's ``closedPnl`` includes the funding paid or received while the
position was open, and ``fees_usd`` does not, so a trade held through large funding is flagged with ``pnl_usd`` right.
That ``closedPnl`` includes funding is inferred from the data (public funding × qty × price matches every flagged gap
within 0.09 USD), not from venue documentation; docs/verification/2026-11-11-s3-stop-exit-accounting.md had already
named funding the probable cause.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

TOL_FRAC = 0.005  # 0.5 % of the entry notional
TOL_USD = 0.5  # floor of the tolerance, USD
SIGN = {"long": 1.0, "short": -1.0}


def _num(x: object) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return float(x)


def _entry(row: Mapping[str, Any]) -> float | None:
    """The average fill or, without one, the planned entry price."""
    fill = _num(row.get("fill"))
    return fill if fill is not None else _num(row.get("entry"))


def expected_pnl(row: Mapping[str, Any]) -> float | None:
    """``sign · (exit − entry) · qty − fees_usd`` (USD) of one closed row; None when a needed field is missing."""
    sign = SIGN.get(row.get("side"))  # type: ignore[arg-type]
    entry, exit_, qty = _entry(row), _num(row.get("exit")), _num(row.get("qty"))
    if sign is None or entry is None or exit_ is None or qty is None:
        return None
    return sign * (exit_ - entry) * qty - (_num(row.get("fees_usd")) or 0.0)


def _checked(row: Mapping[str, Any]) -> tuple[float, float, float] | None:
    """``(recorded, expected, notional)`` in USD of a ``closed`` row the check can judge; None for any other row.
    The one place that decides which rows are checked: :func:`pnl_mismatches` and :func:`unchecked` both use it."""
    if row.get("status") != "closed":
        return None
    recorded, expected = _num(row.get("pnl_usd")), expected_pnl(row)
    entry, qty = _entry(row), _num(row.get("qty"))
    if recorded is None or expected is None or entry is None or qty is None:  # expected set implies entry and qty set
        return None
    return recorded, expected, abs(entry * qty)


def pnl_mismatches(rows: Iterable[Mapping[str, Any]], tol_frac: float = TOL_FRAC, tol_usd: float = TOL_USD) -> list[dict[str, Any]]:
    """The checked ``closed`` rows whose ``pnl_usd`` is off the price P&L by more than ``max(tol_frac · notional,
    tol_usd)``, largest gap first. Each: ``id`` (link_id), ``setup``, ``symbol``, ``recorded`` and ``expected`` (USD),
    ``gap`` (recorded − expected, USD), ``tol`` (USD)."""
    out: list[dict[str, Any]] = []
    for r in rows:
        checked = _checked(r)
        if checked is None:
            continue
        recorded, expected, notional = checked
        tol = max(tol_frac * notional, tol_usd)
        gap = recorded - expected
        if abs(gap) > tol:
            out.append(
                {
                    "id": r.get("link_id"), "setup": r.get("setup"), "symbol": r.get("symbol"), "recorded": recorded,
                    "expected": expected, "gap": gap, "tol": tol,
                }
            )  # fmt: skip
    return sorted(out, key=lambda t: -abs(t["gap"]))


def unchecked(rows: Iterable[Mapping[str, Any]]) -> int:
    """How many ``closed`` rows lack a field the check needs (P&L, exit, qty, an entry price, a known side)."""
    return sum(1 for r in rows if r.get("status") == "closed" and _checked(r) is None)
