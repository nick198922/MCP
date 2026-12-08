"""Do the signals of tradedesk_signals.pine equal those of our detectors? Runs the Pine script with PineTS (run_pine.ts, in
deno, no network for the script itself) over saved candles and compares every signal (bar, entry, stop, target, score) with
``analytics.setup_signals`` and the pre-NYSE POC entries with ``analytics.nyse_open_absorption``.

    uv run python scripts/pine/check_parity.py DATA_DIR      # SYMBOL_4h.json, SYMBOL_1d.json, SYMBOL_5m.json: [ts, o, h, l, c, v]

PineTS is not TradingView: the check covers the logic, the final word on the syntax is TradingView's own compiler."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from tradedesk.analytics import nyse_open_absorption as ny
from tradedesk.analytics import session_stop_hunt as ssh
from tradedesk.analytics import setup_signals as ss
from tradedesk.analytics.course_s14_ema import DAY_MS, Bars
from tradedesk.execution.guard import TAKER_FEE

HERE = Path(__file__).resolve().parent
TF = {"4h": "240", "1d": "D", "5m": "5"}
SKIP = 300  # bars from the start of the data: the ATR / EMA seeds differ a little and fade out


def run_pine(data: Path, symbol: str, tf: str) -> dict[str, dict[int, float]]:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.json"
        cmd = ["uvx", "--quiet", "--from", "deno", "deno", "run", "--no-check", "--node-modules-dir=none", "--allow-read", "--allow-env"]
        cmd += [
            f"--allow-write={tmp}",
            str(HERE / "run_pine.ts"),
            str(HERE / "tradedesk_signals.pine"),
            str(data),
            symbol,
            TF[tf],
            str(out),
        ]
        subprocess.run(cmd, check=True, cwd=tmp, stdout=subprocess.DEVNULL)
        return {k: {int(t): float(v) for t, v in rows} for k, rows in json.loads(out.read_text()).items()}


def reward_risk(s: ss.LiveSignal) -> float:
    gain = abs(s.target - s.entry) - TAKER_FEE * (s.entry + s.target)
    return gain / (abs(s.entry - s.stop) + TAKER_FEE * (s.entry + s.stop))


def ours(b: Bars, tf: str, daily: Bars, btc: Bars, is_btc: bool) -> dict[tuple[str, int, int], list[tuple[float, float, float, float]]]:
    sigs = ss.range_all(b, tf) + ss.s14_all(b, tf)
    sigs += (
        ss.s17_all(b, tf)
        if tf == "1d"
        else ss.s12_all(b, tf) + ss.s28_all(b, tf) + ss.s38_all(b, tf) + ss.s39_all(b, tf) + ss.s40_all(b, tf)
    )
    out: dict[tuple[str, int, int], list[tuple[float, float, float, float]]] = {}
    for s in sigs:
        close = s.signal_ts + b.bar_ms
        cut = [d.slice(0, int(np.searchsorted(d.t + DAY_MS, close, side="right"))) for d in (daily, btc)]
        sc = ss.score(s, reward_risk(s), cut[0], cut[1], is_btc).points
        out.setdefault((s.setup, 1 if s.side == "long" else -1, s.signal_ts), []).append((s.entry, s.stop, s.target, float(sc)))
    return out


def close_to(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return all(abs(x - y) <= 1e-5 * abs(y) for x, y in zip(a[:3], b[:3], strict=True)) and a[3] == b[3]


def check_setups(data: Path, symbol: str, tf: str) -> int:
    load = lambda sym, f, ms: Bars.from_rows([r[:5] for r in json.loads((data / f"{sym}_{f}.json").read_text())], ms)  # noqa: E731
    b = load(symbol, tf, ss.TF_MS[tf])
    ref = ours(b, tf, load(symbol, "1d", DAY_MS), load("BTCUSDT", "1d", DAY_MS), symbol == "BTCUSDT")
    pine = run_pine(data, symbol, tf)
    t0 = int(b.t[SKIP])
    mine = {
        (k.split("|")[0], int(k.split("|")[1]), t): tuple(pine[k[:-1] + str(f)][t] for f in range(4))
        for k, v in pine.items()
        if k.endswith("|0")
        for t in v
    }
    ref = {k: v for k, v in ref.items() if k[2] >= t0}
    mine = {k: v for k, v in mine.items() if k[2] >= t0}
    missing, extra = sorted(set(ref) - set(mine)), sorted(set(mine) - set(ref))
    differ = [k for k in set(ref) & set(mine) if not any(close_to(mine[k], r) for r in ref[k])]
    per = {s: sum(k[0] == s for k in ref) for s in sorted({k[0] for k in ref})}
    print(
        f"{symbol} {tf}: ours {len(ref)} {per}, missing in Pine {len(missing)}, extra {len(extra)}, different levels or score {len(differ)}"
    )
    for name, ks in (("missing", missing), ("extra", extra), ("differ", differ)):
        for k in ks[:4]:
            print("  ", name, k[0], k[1], datetime.fromtimestamp(k[2] / 1000, UTC), ref.get(k), mine.get(k))
    return len(missing) + len(extra) + len(differ)


def check_nyse(data: Path, symbol: str) -> int:
    rows = json.loads((data / f"{symbol}_5m.json").read_text())
    b, vol = ssh.Bars.from_rows([r[:5] for r in rows]), np.array([r[5] for r in rows], dtype=float)
    pine = run_pine(data, symbol, "5m")
    bad = n = entries = 0
    days = sorted({datetime.fromtimestamp(t / 1000, UTC).date() for t in b.t})
    for d in (x for x in days if x.weekday() < 5):  # the Pine script does not know the holidays
        ck = ny.nyse_clock(d)
        e, _, why = ny.find_entry(b, ck, level="poc", vol=vol)
        if why == "gap":
            continue
        n += 1
        got = [t for t in pine["nyEntry"] if ck.open_at <= t < ck.exit_at]
        want = [] if e is None else [ck.block_start + e.entry_idx * ssh.BAR_MS]
        ok = got == want
        if ok and e is not None:
            entries += 1
            t, sgn = got[0], -e.side
            pairs = ((pine["nyEntry"][t], sgn * e.fill), (pine["nyStop"][t], sgn * e.stop), (pine["poc"][t], sgn * e.level))
            ok = all(abs(x - y) <= 1e-6 * abs(y) for x, y in pairs)
        if not ok:
            bad += 1
            print("  ", d, why, want, got)
    print(f"{symbol} 5m: {n} days, {entries} equal POC entries, {bad} days differ")
    return bad


def main() -> int:
    data = Path(sys.argv[1]).resolve()
    bad = 0
    for f in sorted(data.glob("*_*.json")):
        symbol, tf = f.stem.rsplit("_", 1)
        bad += check_nyse(data, symbol) if tf == "5m" else check_setups(data, symbol, tf)
    print("OK" if bad == 0 else f"{bad} differences")
    return int(bad > 0)


if __name__ == "__main__":
    sys.exit(main())
