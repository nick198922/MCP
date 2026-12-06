"""scripts/dashboard.py, the «Ліквідність» tab (card orderbook-research, item 3a (а)): the «Показати» button runs the MCP
tool market_liquidity_map through scripts/mcp_call.py. Here the subprocess is replaced by a runner that gives the same
call to mcp_call's own session code (`_over`) on a server with the fake exchanges of tests/conftest.py (the captured
Bybit spot book, or a venue that is down), so the page is checked on the tool's real envelope; no network."""

from __future__ import annotations

import asyncio
import copy
import functools
import json
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import dashboard as db  # noqa: E402
import mcp_call  # noqa: E402

from conftest import State  # noqa: E402
from test_liquidity_map import _DownEx, _FixtureEx, _server  # noqa: E402

NOW = 1_796_600_000.0
GO_BYBIT_SPOT = "venue=bybit&kind=spot&asset=BTC&usd=1000000&go=1"


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(db, "_liq_cache", {})


def tool_runner(factory, calls: list | None = None):
    """A `runner` for fetch_liquidity: the argv's tool and JSON arguments go to mcp_call's session on a fake server."""

    def run(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        if calls is not None:
            calls.append((cmd, timeout))
        tool, args = cmd[cmd.index("market_liquidity_map")], json.loads(cmd[cmd.index("market_liquidity_map") + 1])
        code, out = asyncio.run(mcp_call._over(_server(State(), factory), tool, args, False))
        return code, out, ""

    return run


@functools.cache
def _env_text(factory_name: str, query: str) -> str:
    factory = {"fixture": _FixtureEx, "down": _DownEx}[factory_name]
    p = db.parse_liq_query(query)
    exchange, symbol = db.liq_target(p)
    args = json.dumps({"exchange": exchange, "symbol": symbol, "notional_usd": p["usd"]})
    return tool_runner(factory)(["uv", "market_liquidity_map", args], 1)[1]


def envelope(factory_name: str, query: str = GO_BYBIT_SPOT) -> dict:
    """The tool's envelope as mcp_call prints it (cached: the server is built once per case)."""
    return json.loads(_env_text(factory_name, query))


def pages() -> dict[str, str]:
    """The tab's states for the panel-wide rule tests (tests/test_dashboard.py::_all_tab_pages)."""
    go = db.parse_liq_query(GO_BYBIT_SPOT)
    return {
        "liquidity": db.render_liquidity(go, envelope("fixture"), None, NOW),
        "liquidity wait": db.render_liquidity(db.parse_liq_query(""), None, None, NOW),
        "liquidity down": db.render_liquidity(
            db.parse_liq_query("venue=bybit&asset=BTC&go=1"), envelope("down", "venue=bybit&go=1"), None, NOW
        ),
    }


def _lead(page: str) -> str:
    m = re.search(r"<div class='lead'>.*?</div>", page, re.S)
    assert m, page[:300]
    return m.group(0)


def test_opening_the_tab_calls_nothing():
    def boom(cmd, timeout):
        raise AssertionError("no call without the button")

    page = db.liquidity_page("", now=NOW, runner=boom)
    assert "<span class='chip calm'>чекає</span>" in _lead(page) and "натисни «Показати»" in _lead(page)
    assert "<form id='liq-form' method='get' action='/liquidity'><input type='hidden' name='go' value='1'>" in page
    assert "<option value='binance' selected>" in page and "<option value='perp' selected>" in page
    assert "value='BTC'" in page and "value='100000'" in page and "<button class='go' type='submit'>Показати</button>" in page
    assert "<a href='/liquidity' aria-current=page>Ліквідність</a>" in page and "Детально · Ліквідність" in page
    assert db.REFRESH_MARK not in page and "class='tile" not in page and "wide fold" not in page  # no auto-refresh: it would call again
    assert page.count("<b>Застереження</b>") == 1 and page.endswith("</body></html>")


def test_happy_path_on_the_real_bybit_book():
    calls: list = []
    page = db.liquidity_page(GO_BYBIT_SPOT, now=NOW, runner=tool_runner(_FixtureEx, calls))
    # one call: the project's uv runs scripts/mcp_call.py with the tool, its JSON arguments and a large --max-chars
    ((cmd, timeout),) = calls
    assert cmd[1:5] == ["run", "-q", "python", str(db.REPO / "scripts" / "mcp_call.py")] and timeout == db.LIQ_TIMEOUT_S
    assert cmd[5] == "market_liquidity_map" and json.loads(cmd[6]) == {"exchange": "bybit", "symbol": "BTC/USDT", "notional_usd": 1e6}
    assert cmd[7:] == ["--max-chars", str(db.LIQ_MAX_CHARS), "--no-local"]  # never a server in the panel's process
    env = envelope("fixture")
    d = env["data"]
    assert env["ok"] is True and d["symbol"] == "BTC/USDT"
    buy, sell = d["impact"]["buy"], d["impact"]["sell"]
    # rule 1: the lead names both sides' slippage and the spread, in bps as the tool gives them
    lead = _lead(page)
    assert f"маркет-купівля на $1 000 000 — проковзування {buy['slippage_bps_vs_mid']:.2f} б.п." in lead
    assert f"продаж — {sell['slippage_bps_vs_mid']:.2f} б.п. (спред {d['spread_bps']:.2f} б.п.)." in lead
    assert "<td>±1 %</td>" in page and "<td>±5 %</td>" in page
    worst = max(buy["slippage_bps_vs_mid"], sell["slippage_bps_vs_mid"])
    chip = "opp'>дешево" if worst <= db.LIQ_OK_BPS else "ev'>помірно" if worst <= db.LIQ_HIGH_BPS else "risk'>дорого"
    assert f"<span class='chip {chip}</span>" in lead
    # rule 2: five tiles, each with an action line; the nearest walls are the tool's first ones
    tiles = re.findall(r"<div class='tile[^']*'>.*?</div>", page, re.S)
    assert len(tiles) == 5 and all("<span class='act'>" in t for t in tiles)
    assert "Купівля $1 000 000" in tiles[0] and "Продаж $1 000 000" in tiles[1]
    assert db._liq_px(d["walls"]["bid"][0]["price"]) in tiles[3] and "стоп — за нею (не перевірено)" in tiles[3]
    # rule 4: bands, walls and voids folded with a number in the summary; the 5 % band is beyond Bybit spot's book
    ids = re.findall(r"<section class='wide fold' id='([^']+)'>", page)
    assert ids == ["liq-bands", "liq-walls", "liq-voids"] and "<details open" not in page
    assert d["bands"][2]["bid_usd"] is None and "за межею стакана" in page
    assert f"<span class='fs'>знизу {len(d['walls']['bid'])}, зверху {len(d['walls']['ask'])} · найближча " in page
    # rule 5: the caveats once at the bottom, the tool's own notes folded there
    assert page.count("<b>Застереження</b>") == 1 and page.index("</main>") < page.index("<b>Застереження</b>")
    assert f"Примітки інструмента market_liquidity_map (англ.): {len(env['warnings'])}<" in page and "walls can be pulled" in page


def test_venue_down_is_an_explained_state():
    page = db.liquidity_page("venue=bybit&asset=BTC&go=1", now=NOW, runner=tool_runner(_DownEx))
    env = envelope("down", "venue=bybit&go=1")
    assert env["ok"] is False and [m["provider"] for m in env["missing"]] == ["ccxt:bybit"]
    lead = _lead(page)
    assert "<span class='chip risk'>немає даних</span>" in lead and "Інструмент не дав карти Bybit перп USDT BTC" in lead
    assert "біржа не відповіла: спробуй за хвилину або іншу біржу." in lead
    assert "class='tile" not in page and "wide fold" not in page and page.endswith("</body></html>")


def test_unknown_coin_is_a_config_refusal():
    page = db.liquidity_page("venue=bybit&kind=spot&asset=NOPE&go=1", now=NOW, runner=tool_runner(_FixtureEx))
    lead = _lead(page)
    assert "NOPE/USDT: not a market on bybit" in lead and "перевір монету й ринок" in lead


@pytest.mark.parametrize(
    ("runner", "says"),
    [
        (lambda c, t: (_ for _ in ()).throw(subprocess.TimeoutExpired(c, t)), f"інструмент не відповів за {db.LIQ_TIMEOUT_S} с"),
        (lambda c, t: (_ for _ in ()).throw(FileNotFoundError("uv")), "інструмент не вдалося запустити (FileNotFoundError)"),
        (
            lambda c, t: (5, "the call failed after connecting to the MCP server: ReadTimeout", ""),
            "виклик інструмента зірвався: the call failed",
        ),
        (lambda c, t: (2, "", "'x' has no argument(s) y"), "виклик не прийнято: &#x27;x&#x27; has no argument(s) y"),
        (lambda c, t: (0, '{"ok": true, "data": {"mi', ""), "відповідь інструмента не читається (не JSON)"),
        (lambda c, t: (0, "[1, 2]", ""), "відповідь інструмента має несподіваний формат"),
    ],
)
def test_call_failures_never_raise(runner, says):
    page = db.liquidity_page(GO_BYBIT_SPOT, now=NOW, runner=runner)
    lead = _lead(page)
    assert "<span class='chip risk'>немає даних</span>" in lead and says in lead, lead
    assert "натисни «Показати» ще раз за хвилину" in lead and page.endswith("</body></html>")


def test_service_down_is_one_clear_line():
    """Review 07.12, blocker 2: with --no-local mcp_call exits 6 when the MCP service does not answer (a restart, a
    deploy); the page says so in one line instead of showing a map made in the panel's own process."""
    out = "the MCP service at http://127.0.0.1:8000/mcp did not answer (ConnectError: All connection attempts failed); not called"
    page = db.liquidity_page(GO_BYBIT_SPOT, now=NOW, runner=lambda c, t: (6, out, ""))
    lead = _lead(page)
    assert "<span class='chip risk'>немає даних</span>" in lead
    assert "не отримано: служба MCP не відповіла (перезапуск або збій), а панель сама до бірж не ходить." in lead
    assert "ConnectError" not in page and "127.0.0.1:8000" not in page and "class='tile" not in page
    assert "натисни «Показати» ще раз за хвилину" in lead and page.endswith("</body></html>")


def test_one_call_at_a_time_and_a_short_cache():
    n = []

    def run(cmd, timeout):
        n.append(1)
        return 4, "bad", ""

    def fetch(usd: float, now: float):
        return db.fetch_liquidity("bybit", "BTC/USDT", usd, runner=run, now=now, clock=lambda: 0.0)  # an instant call

    with db._liq_lock:  # another request's call is running
        assert fetch(1.0, NOW) == (None, db.LIQ_BUSY)
    assert not n
    assert "<span class='chip calm'>зайнято</span>" in db.render_liquidity(db.parse_liq_query(GO_BYBIT_SPOT), None, db.LIQ_BUSY, NOW)
    first = fetch(1.0, NOW)
    assert first == (None, "інструмент відповів помилкою: bad") and len(n) == 1
    assert fetch(1.0, NOW + db.LIQ_CACHE_S - 1) == first and len(n) == 1  # failures too
    fetch(2.0, NOW + 1)  # another size: a new call
    fetch(1.0, NOW + db.LIQ_CACHE_S + 1)
    assert len(n) == 3 and set(db._liq_cache) == {("bybit", "BTC/USDT", 1.0)}  # the stale entry was dropped


def test_a_slow_call_is_cached_from_its_end():
    """Review 07.12, item 3: a call that took the whole timeout is stamped when it ended, not when it started."""
    n, ticks = [], iter([100.0, 100.0 + db.LIQ_TIMEOUT_S])  # the monotonic clock before and after the call

    def run(cmd, timeout):
        n.append(1)
        raise subprocess.TimeoutExpired(cmd, timeout)

    first = db.fetch_liquidity("bybit", "BTC/USDT", 1.0, runner=run, now=NOW, clock=lambda: next(ticks))
    assert first == (None, f"інструмент не відповів за {db.LIQ_TIMEOUT_S} с")
    assert db._liq_cache[("bybit", "BTC/USDT", 1.0)][0] == NOW + db.LIQ_TIMEOUT_S
    again = NOW + db.LIQ_TIMEOUT_S + db.LIQ_CACHE_S - 1  # a click right after the slow failure: no second call
    assert db.fetch_liquidity("bybit", "BTC/USDT", 1.0, runner=run, now=again) == first and len(n) == 1


@pytest.mark.parametrize(
    ("query", "target"),
    [
        ("", ("binanceusdm", "BTC/USDT:USDT")),
        ("venue=binance&kind=spot&asset=eth", ("binance", "ETH/USDT")),
        ("venue=bybit&kind=perp&asset=SOL", ("bybit", "SOL/USDT:USDT")),
        ("venue=bybit&kind=spot&asset=1000PEPE", ("bybit", "1000PEPE/USDT")),
        ("venue=okx&kind=option", ("binanceusdm", "BTC/USDT:USDT")),  # unknown choices fall back to the defaults
    ],
)
def test_form_fields_map_to_the_tools_exchange_and_symbol(query, target):
    assert db.liq_target(db.parse_liq_query(query)) == target


def test_bad_inputs_are_replaced_and_escaped():
    xss = "<img src=x onerror=alert(1)>"
    for usd in ("-5", "0", "1e-300", "0.5", "1e12", "nan", "inf", "abc"):  # the form's min is $1
        p = db.parse_liq_query(f"usd={usd}")
        assert p["usd"] == db.LIQ_DEFAULT_USD and p["notes"] and "поза межами" in p["notes"][0], usd
    assert db.parse_liq_query("usd=1")["usd"] == 1.0
    for raw in ("ßß", "ﬁx", "ＢＴＣ"):  # .upper() would turn these into SSSS / FIX / a fullwidth coin: refused, not swapped
        p = db.parse_liq_query("asset=" + urllib.parse.quote(raw))
        assert p["asset"] == "BTC" and "не прийнято" in p["notes"][0], raw
    p = db.parse_liq_query("asset=" + xss.replace(" ", "+") + "&usd=250000&go=0")
    assert p["asset"] == "BTC" and p["usd"] == 250_000 and not p["go"] and "не прийнято" in p["notes"][0]
    page = db.render_liquidity(p, None, None, NOW)
    assert "<img" not in page.lower() and "Монету «&lt;IMG SRC=X ONERROR=A» не прийнято" in page and "value='250000'" in page


def test_unexpected_data_still_renders():
    env = {"ok": True, "data": {"impact": "x", "walls": [1], "bands": {"a": 1}, "voids": None, "book_ts_ms": True}, "warnings": [1, "w"]}
    page = db.render_liquidity(db.parse_liq_query(GO_BYBIT_SPOT), env, None, NOW)
    assert "<span class='chip ev'>невідомо</span>" in page and page.endswith("</body></html>")
    assert "(англ.): 1<" in page


@pytest.mark.parametrize("ts", [10**20, -(10**18), 0, db.LIQ_MAX_TS_MS])
def test_a_bad_book_time_keeps_the_page(ts):
    """Review 07.12, blocker 1: the venue's book_ts_ms reaches the page unchecked; out of range it used to raise
    (OSError / ValueError) and blank the whole page. Now the stamp falls back to the envelope's as_of."""
    env = copy.deepcopy(envelope("fixture"))
    env["data"]["book_ts_ms"] = ts
    page = db.render_liquidity(db.parse_liq_query(GO_BYBIT_SPOT), env, None, NOW)
    assert "Карту не вдалося показати" not in page and "маркет-купівля на $1 000 000" in _lead(page)
    assert len(re.findall(r"<div class='tile(?: [^']*)?'>", page)) == 5 and page.endswith("</body></html>")
    as_of = datetime.fromisoformat(env["as_of"])
    assert f"Стакан bybit BTC/USDT на {db.kyiv(as_of)} за Києвом" in page


@pytest.mark.parametrize("as_of", ["0001-01-01T00:00:00+00:00", "9999-12-31T23:59:59-12:00", "not a time", None])
def test_a_bad_as_of_with_a_bad_book_time_drops_only_the_time(as_of):
    env = copy.deepcopy(envelope("fixture"))
    env["data"]["book_ts_ms"], env["as_of"] = 10**20, as_of
    page = db.render_liquidity(db.parse_liq_query(GO_BYBIT_SPOT), env, None, NOW)
    assert "Карту не вдалося показати" not in page and len(re.findall(r"<div class='tile(?: [^']*)?'>", page)) == 5
    assert "Стакан bybit BTC/USDT" in page


def test_liq_run_kills_a_hung_call(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "REPO", tmp_path)
    assert db._liq_run([sys.executable, "-c", "print('{}')"], 30) == (0, "{}\n", "")
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        db._liq_run([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
    assert time.monotonic() - t0 < 10


def test_handler_serves_the_tab(monkeypatch):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    seen = []
    monkeypatch.setattr(db, "fetch_liquidity", lambda *a, **k: seen.append(a) or (None, "x"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), db._Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        out = {}
        for q in ("", "?venue=bybit&kind=spot&asset=ETH&usd=5000&go=1"):
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("GET", "/liquidity" + q, headers={"Host": "127.0.0.1"})
            resp = conn.getresponse()
            out[q] = (resp.status, resp.read().decode())
            conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert all(s == 200 for s, _ in out.values())
    assert seen == [("bybit", "ETH/USDT", 5000.0)]  # only the button's GET calls the tool
    assert "чекає" in out[""][1] and "Карту Bybit спот USDT ETH не отримано: x." in out[list(out)[1]][1]
