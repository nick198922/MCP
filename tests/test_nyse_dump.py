"""Pure rules of analytics/nyse_dump.py: no lookahead, mirror symmetry, the registered order of stop and target."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from tradedesk.analytics import nyse_dump as nd

FIX = Path(__file__).parent / "fixtures" / "bybit_btcusdt_1m_2026-12-11_nyse.json"


def real_day() -> nd.Day:
    """Bybit BTCUSDT perp 1m, 2026-12-11 14:00-16:00 UTC (09:00-11:00 New York), the trade of stream 407."""
    a = np.array(json.loads(FIX.read_text())["rows"], dtype=float)
    return nd.Day(a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5], 30)


def noise(rng: np.random.Generator, n: int = 420, sd: float = 0.0008) -> nd.Day:
    c = 50_000 * np.exp(np.cumsum(rng.normal(0, sd, n)))
    o = np.concatenate([[50_000.0], c[:-1]])
    w = np.abs(rng.normal(0, sd / 3, (2, n)))
    return nd.Day(o, np.maximum(o, c) * (1 + w[0]), np.minimum(o, c) * (1 - w[1]), c, rng.uniform(1, 5, n), 30)


def test_stream_407_day_gives_his_long() -> None:
    e, why = nd.dump_entry(real_day())
    assert why == "ok" and e is not None
    assert e.side == 1 and e.ext == 66  # 16:06 UTC+1, the 45 617.4 low
    assert e.stop == pytest.approx(45_617.4 * (1 - nd.BUFFER))
    assert 45_850 < e.fill < 45_970 and 46_300 < e.target < 46_400
    assert nd.walk(real_day(), e, 120) == (e.target, "target")


def test_stream_407_short_he_missed() -> None:
    e, why = nd.break_entry(real_day())
    assert why == "ok" and e is not None and e.side == -1
    assert -e.fill < 46_400 and -e.stop > 46_600


def test_entries_do_not_read_after_the_fill() -> None:
    rng = np.random.default_rng(1)
    seen = 0
    for _ in range(150):
        d = noise(rng)
        for f in (nd.dump_entry, nd.break_entry):
            e, _ = f(d)
            if e is None:
                continue
            seen += 1
            k = e.sig + 2
            d2 = replace(d, **{x: np.concatenate([getattr(d, x)[:k], getattr(d, x)[k:] * 1.07]) for x in ("o", "h", "low", "c", "v")})
            assert f(d2)[0] == e
    assert seen > 50


def test_short_is_the_mirror_of_the_long() -> None:
    rng = np.random.default_rng(2)
    n = 0
    for _ in range(100):
        d = noise(rng)
        e, _ = nd.break_entry(d)
        m = nd.Day(1e5 - d.o, 1e5 - d.low, 1e5 - d.h, 1e5 - d.c, d.v, 30)
        g, _ = nd.break_entry(m)
        if e and g:
            n += 1
            assert g.side == -e.side and g.sig == e.sig
    assert n > 20


def test_random_walk_has_no_gross_edge() -> None:
    rng = np.random.default_rng(3)
    r = []
    for _ in range(3000):
        d = noise(rng)
        e, _ = nd.break_entry(d)
        if e:
            r.append(nd.r_of(e, nd.walk(d, e, 420)[0])[0])
    assert len(r) > 800
    assert abs(np.mean(r)) < 3.5 * np.std(r) / len(r) ** 0.5


def test_walk_stop_first_and_gap() -> None:
    f = np.full(10, 100.0)
    d = nd.Day(f.copy(), f + 5, f - 5, f.copy(), f, 2)
    e = nd.Entry(1, 3, 100.0, 98.0, 103.0, 2)
    assert nd.walk(d, e, 10) == (98.0, "stop")
    o = f.copy()
    o[5] = 97.0
    d = nd.Day(o, f + 1, np.minimum(f - 1, o), f, f, 2)
    assert nd.walk(d, e, 10) == (97.0, "stop")
    d = nd.Day(f, f + 1, f - 1, f, f, 2)
    assert nd.walk(d, e, 10) == (100.0, "time")
    assert nd.walk(d, e, 10, target=101.0) == (101.0, "target")


def test_r_of_costs() -> None:
    e = nd.Entry(1, 3, 100.0, 98.0, 103.0, 2)
    g, c = nd.r_of(e, 103.0, 0.001, 0.002)
    assert g == pytest.approx(1.5) and c == pytest.approx((0.1 + 0.206) / 2)


def test_exhausted() -> None:
    e = nd.Entry(1, 45, 100.0, 98.0, 103.0, 41)  # extreme in the third 5m bar
    net = np.zeros(60)
    net[30:35] = -10
    net[40:45] = -4
    assert nd.exhausted(net, e, 30) is True
    net[40:45] = -8
    assert nd.exhausted(net, e, 30) is False
    assert nd.exhausted(-net, e, 30) is None  # nothing was sold
    assert nd.exhausted(net, replace(e, ext=33), 30) is None


def test_round_levels() -> None:
    assert nd.round_step(46_000) == 1000 and nd.round_step(1500) == 20 and nd.round_step(150) == 2
    assert nd.near_round(45_617, 45_918)  # 46 000 is 0.18 % above the entry
    assert nd.near_round(44_900, 45_300)  # 45 000 was swept
    assert not nd.near_round(45_300, 45_500)
