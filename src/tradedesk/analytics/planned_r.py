"""Demo R in units of the planned stop (weekly audit 22.12, card IDEA-20261030-demo-setups-depth).

The demo's ``r_multiple`` is venue P&L / ``risk_usd``, and ``risk_usd`` is recomputed from the fill: the entry is the
price a minute or two after the signal bar's close while the stop stays at the signal's level. When the price moves
toward the stop in those minutes the denominator shrinks and one trade can carry a whole setup. These pure functions
match each closed demo trade to its ``exec_audit`` row of kind ``signal`` (planned ``entry`` / ``stop`` of the signal
bar) and restate R over the planned risk. Accounting only: no market hypothesis, no CI. No I/O; ``now_ms`` cuts every
input, so rows after it never change a result.
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

FEE = 0.00055  # Bybit USDT-perp taker fee per side, decimal: the demo's own risk formula (execution.guard.TAKER_FEE)
MAX_STOP_PCT = 0.10  # execution.guard.GuardConfig.max_stop_pct: |entry - stop| / entry above it is refused
RATIO_LOW = 0.5  # the audit's threshold: the trade's stop distance under half of the planned one
REL_TOL = 1e-9
FIRST = ("S12", "S39")  # printed first (audit 22.12)

Key = tuple[str, str, str, str, int]


def _num(x: Any) -> float | None:
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def coin(symbol: Any) -> str:
    """'1000PEPE/USDT:USDT' -> '1000PEPE' (ccxt unified symbol, as both demo tables store it)."""
    return str(symbol or "").split("/")[0].split(":")[0].upper()


def trade_key(t: Mapping[str, Any]) -> Key | None:
    ts = _num(t.get("signal_ts"))
    if ts is None:
        return None
    return (coin(t.get("symbol")), str(t.get("setup") or ""), str(t.get("timeframe") or ""), str(t.get("side") or ""), int(ts))


def _payload(row: Mapping[str, Any]) -> dict[str, Any]:
    p = row.get("payload")
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except (ValueError, RecursionError):
            return {}
    return p if isinstance(p, dict) else {}


def signal_record(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """One ``exec_audit`` row of kind 'signal' -> {key, ts, link_id, entry, stop, p_entry, p_stop}; None if unusable."""
    if row.get("kind") != "signal":
        return None
    p = _payload(row)
    sig = p.get("signal")
    if not isinstance(sig, dict):
        return None
    ts = _num(sig.get("signal_ts"))
    when = _num(row.get("ts"))
    if ts is None or when is None:
        return None
    prop = p.get("proposal") if isinstance(p.get("proposal"), dict) else {}
    key = (
        coin(row.get("symbol")),
        str(sig.get("setup") or row.get("setup") or ""),
        str(sig.get("timeframe") or ""),
        str(sig.get("side") or ""),
        int(ts),
    )
    return {
        "key": key,
        "ts": int(when),
        "link_id": row.get("link_id"),
        "entry": _num(sig.get("entry")),
        "stop": _num(sig.get("stop")),
        "p_entry": _num(prop.get("entry")),
        "p_stop": _num(prop.get("stop")),
    }


def signal_index(rows: Iterable[Mapping[str, Any]], now_ms: int) -> dict[Key, list[dict[str, Any]]]:
    """Signal records with ``ts <= now_ms`` grouped by key, each group sorted by ``ts``."""
    out: dict[Key, list[dict[str, Any]]] = {}
    for r in rows:
        rec = signal_record(r)
        if rec is not None and rec["ts"] <= now_ms:
            out.setdefault(rec["key"], []).append(rec)
    for v in out.values():
        v.sort(key=lambda x: x["ts"])
    return out


def _same(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=0.0)


def pick(group: Sequence[dict[str, Any]], opened_ts: Any) -> tuple[dict[str, Any], bool]:
    """(record, conflicting): all equal levels -> the last record; different -> the last with ``ts <= opened_ts``
    (no ``opened_ts`` or none before it -> the last overall)."""
    first = group[0]
    if all(_same(g["entry"], first["entry"]) and _same(g["stop"], first["stop"]) for g in group):
        return group[-1], False
    op = _num(opened_ts)
    before = [g for g in group if op is not None and g["ts"] <= op]
    return (before[-1] if before else group[-1]), True


def planned_ok(side: str, entry: float | None, stop: float | None) -> bool:
    if entry is None or stop is None or entry <= 0 or stop <= 0:
        return False
    return (entry - stop > 0) if side == "long" else (stop - entry > 0) if side == "short" else False


def closed_trades(trades: Iterable[Mapping[str, Any]], now_ms: int) -> list[Mapping[str, Any]]:
    out = []
    for t in trades:
        c = _num(t.get("closed_ts"))
        if t.get("status") == "closed" and _num(t.get("r_multiple")) is not None and c is not None and c <= now_ms:
            out.append(t)
    return out


def restate(t: Mapping[str, Any], idx: Mapping[Key, Sequence[dict[str, Any]]]) -> dict[str, Any]:
    """One closed trade -> its row: R as is, and if matched the ratio k and R in planned units."""
    r = float(t["r_multiple"])
    key = trade_key(t)
    row: dict[str, Any] = {
        "setup": str(t.get("setup") or ""),
        "coin": coin(t.get("symbol")),
        "side": t.get("side"),
        "signal_ts": key[4] if key else None,
        "link_id": t.get("link_id"),
        "r": r,
        "matched": False,
        "reason": None,
        "conflict": False,
        "link_same": None,
        "k": None,
        "r_plan": None,
        "approx": False,
    }
    group = idx.get(key) if key else None
    if not group:
        row["reason"] = "no_signal_row"
        return row
    rec, row["conflict"] = pick(group, t.get("opened_ts"))
    row["link_same"] = rec.get("link_id") == t.get("link_id")
    side = str(t.get("side") or "")
    se, ss = rec["entry"], rec["stop"]
    if not planned_ok(side, se, ss):
        row["reason"] = "bad_planned_levels"
        return row
    assert se is not None and ss is not None
    entry = _num(t.get("fill")) or _num(t.get("entry"))
    stop = _num(t.get("stop"))
    if entry is None or stop is None:
        row["reason"] = "no_trade_levels"
        return row
    plan = abs(se - ss)
    k = abs(entry - stop) / plan
    pnl, qty = _num(t.get("pnl_usd")), _num(t.get("qty"))
    if pnl is not None and qty is not None and qty > 0:
        r_plan = pnl / (qty * (plan + FEE * (se + ss)))
    else:
        r_plan, row["approx"] = r * k, True
    row.update(matched=True, k=k, r_plan=r_plan)
    return row


def rows_for(trades: Iterable[Mapping[str, Any]], signal_rows: Iterable[Mapping[str, Any]], now_ms: int) -> list[dict[str, Any]]:
    idx = signal_index(signal_rows, now_ms)
    return [restate(t, idx) for t in closed_trades(trades, now_ms)]


def _q(xs: Sequence[float], p: float) -> float:
    """Linear-interpolated quantile of sorted ``xs`` (numpy's default)."""
    if len(xs) == 1:
        return xs[0]
    h = (len(xs) - 1) * p
    lo = math.floor(h)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (h - lo)


def mean_without_best(xs: Sequence[float]) -> float | None:
    """Mean after dropping the single largest value; None with fewer than two values."""
    if len(xs) < 2:
        return None
    return (math.fsum(xs) - max(xs)) / (len(xs) - 1)


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Per-group accounting: counts, ratio distribution, share k < 0.5, mean R as is / planned, each without the best."""
    m = [r for r in rows if r["matched"]]
    ks = sorted(float(r["k"]) for r in m)
    ra = [float(r["r"]) for r in rows]
    rm = [float(r["r"]) for r in m]
    rp = [float(r["r_plan"]) for r in m]
    best = max(m, key=lambda r: float(r["r"])) if m else None
    out: dict[str, Any] = {
        "n": len(rows),
        "matched": len(m),
        "unmatched": len(rows) - len(m),
        "reasons": {k: sum(1 for r in rows if r["reason"] == k) for k in sorted({r["reason"] for r in rows if r["reason"]})},
        "conflict": sum(1 for r in m if r["conflict"]),
        "link_same": sum(1 for r in rows if r["link_same"]),
        "approx": sum(1 for r in m if r["approx"]),
        "k_q": {p: _q(ks, p) for p in (0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0)} if ks else None,
        "k_low": sum(1 for k in ks if k < RATIO_LOW),
        "k_low_share": (sum(1 for k in ks if k < RATIO_LOW) / len(ks)) if ks else None,
        "mean_r_all": statistics.fmean(ra) if ra else None,
        "mean_r_all_wo_best": mean_without_best(ra),
        "mean_r": statistics.fmean(rm) if rm else None,
        "mean_r_wo_best": mean_without_best(rm),
        "mean_r_plan": statistics.fmean(rp) if rp else None,
        "mean_r_plan_wo_best": mean_without_best(rp),
        "sum_r": math.fsum(rm),
        "sum_r_plan": math.fsum(rp),
        "best": None if best is None else {k: best[k] for k in ("coin", "signal_ts", "r", "k", "r_plan", "link_id")},
    }
    a, b = out["mean_r_wo_best"], out["mean_r_plan_wo_best"]
    out["flag"] = a is not None and b is not None and out["mean_r"] is not None and (out["mean_r"] > 0) != (b > 0)
    return out


def setup_order(setups: Iterable[str]) -> list[str]:
    s = set(setups)
    return [x for x in FIRST if x in s] + sorted(s - set(FIRST))


def by_setup(rows: Sequence[Mapping[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """[(setup, summary)] with S12 and S39 first, then by name, and ('усі', summary of all rows) last."""
    out = [(s, summary([r for r in rows if r["setup"] == s])) for s in setup_order(r["setup"] for r in rows)]
    return out + [("усі", summary(rows))]


def stop_dist(entry: float | None, stop: float | None) -> float | None:
    if entry is None or stop is None or entry <= 0:
        return None
    return abs(entry - stop) / entry


def stop_limit(signal_rows: Iterable[Mapping[str, Any]], trades: Iterable[Mapping[str, Any]], now_ms: int) -> dict[str, Any]:
    """Signals (last record of each key with ``ts <= now_ms``) whose planned stop is > 10 % of the signal entry but whose
    proposal (entry recomputed at the market) is <= 10 %, and the reverse; with how many became trades / closed."""
    by_link = {t.get("link_id"): t for t in trades}
    through: list[dict[str, Any]] = []
    reverse: list[dict[str, Any]] = []
    n = 0
    for key, group in signal_index(signal_rows, now_ms).items():
        rec = group[-1]
        plan, prop = stop_dist(rec["entry"], rec["stop"]), stop_dist(rec["p_entry"], rec["p_stop"])
        if plan is None or prop is None:
            continue
        n += 1
        t = by_link.get(rec["link_id"])
        c = None if t is None else _num(t.get("closed_ts"))
        item = {
            "setup": key[1],
            "coin": key[0],
            "timeframe": key[2],
            "side": key[3],
            "signal_ts": key[4],
            "plan": plan,
            "prop": prop,
            "trade": t is not None,  # a demo_trade row exists for its link_id (any status)
            "status": None if t is None else t.get("status"),
            "closed": t is not None and t.get("status") == "closed" and c is not None and c <= now_ms,
        }
        if plan > MAX_STOP_PCT >= prop:
            through.append(item)
        elif prop > MAX_STOP_PCT >= plan:
            reverse.append(item)
    return {
        "signals": n,
        "through": through,
        "through_trades": sum(1 for x in through if x["trade"]),
        "through_closed": sum(1 for x in through if x["closed"]),
        "reverse": reverse,
    }


def _r3(x: float | None) -> str:
    """Signed, 3 decimals; the sign comes from the unrounded value, so -0.0003 prints «-0.000», not «+0.000»."""
    if x is None:
        return "—"
    return ("-" if x < 0 else "+") + f"{abs(round(x, 3)):.3f}"


def _ymd(ms: Any) -> str:
    v = _num(ms)
    return "—" if v is None else datetime.fromtimestamp(v / 1000, UTC).strftime("%Y-%m-%d")


def checkpoint_note(
    closed: Sequence[Mapping[str, Any]],
    signal_rows: Iterable[Mapping[str, Any]] | None,
    now_ms: int,
    *,
    index: Mapping[Key, Sequence[dict[str, Any]]] | None = None,
) -> str | None:
    """The two rows the audit of 22.12 asked next to every mean demo R (registered in IDEA-20261030-demo-setups-depth,
    «Попередня реєстрація: R у планових одиницях»): the mean without the best trade (as is, on the row's own sample
    ``closed``) and the mean in units of the planned stop (``restate`` over the ``exec_audit`` signal rows, matched trades
    only) with and without its best trade, the median ratio k and the share k < 0.5. ``signal_rows`` None = exec_audit
    not read: only the «as is» part. ``index``: ``signal_index(signal_rows, now_ms)`` built once by a caller that writes
    many notes from the same rows (None = build it here). Descriptive: it changes neither the sample, n, the mean nor
    any label. None when ``closed`` is empty."""
    if not closed:
        return None
    idx = index if index is not None else signal_index(signal_rows or [], now_ms)
    rows = [restate(t, idx) for t in closed if _num(t.get("r_multiple")) is not None]
    if not rows:
        return None
    s = summary(rows)
    best = max(rows, key=lambda r: float(r["r"]))
    head = (
        f"R у планових одиницях стопа (облік, аудит 22.12): середній R як є {_r3(s['mean_r_all'])}, без найкращої угоди "
        f"{_r3(s['mean_r_all_wo_best'])} (найкраща — {best['coin']}, сигнал {_ymd(best['signal_ts'])}, {_r3(best['r'])}R"
    )
    if signal_rows is None:
        return head + "); планові одиниці — exec_audit не прочитано; лише облік: вибірку, n, середній R і вердикт не змінено"
    if best["matched"]:
        head += f", k {best['k']:.2f}, у планових {_r3(best['r_plan'])}R"
    text = head + f"); зіставлено з сигналом {s['matched']} з {s['n']}"
    if s["matched"]:
        assert s["k_q"] is not None
        text += (
            f": у планових одиницях {_r3(s['mean_r_plan'])}, без найкращої {_r3(s['mean_r_plan_wo_best'])} (як є на них же "
            f"{_r3(s['mean_r'])}, без найкращої {_r3(s['mean_r_wo_best'])}; «без найкращої» відкидає найкращу угоду у своєму "
            "вимірі, тож у планових і як є це можуть бути різні угоди); k = |вхід − стоп| / |вхід сигналу − стоп сигналу|: "
            f"медіана {s['k_q'][0.5]:.2f}, мін {s['k_q'][0.0]:.2f}, k < {RATIO_LOW} — {s['k_low']} ({100 * s['k_low_share']:.0f} %)"
        )
        if s["approx"]:
            text += f"; без pnl_usd / qty (R · k, без комісій) {s['approx']}"
        if s["flag"]:
            text += "; без найкращої угоди в планових одиницях знак інший, ніж як є: середнє тримається на стиснутому знаменнику"
    return text + "; лише облік: вибірку, n, середній R і вердикт не змінено"
