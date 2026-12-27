"""End-to-end check of CLAUDE.md invariant 1 for the tools that read or write the local SQLite store.

Sibling of test_tools_never_raise.py (same arguments, failing transports and ccxt stubs, so no real network): every
registered tool whose body touches `rt.store` (directly or through a module-level helper in `tools/`) is called through
a real MCP client while the store is
  - `none`: switched off (`db_path=""` -> `rt.store is None`);
  - `empty`: a freshly migrated database with no rows;
  - `missing_dir`: `db_path` inside a directory that does not exist yet;
  - `unreachable`: `db_path` under a regular file, so `Store.init()` raises (the server starts on a good store, then
    the tools see one that cannot be opened; in production the lifespan opens the store first, so the closest real
    case is an sqlite error at query time: locked file, disk I/O, full disk).
A separate test covers that query-time case for every store tool (`QUERY_GUARDED`, which must equal the scan).
A tool must return the envelope (`ok` true or false), never an error result.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import ccxt
import httpx
import pytest
from mcp import Client

from conftest import NOW
from test_server import EXPECTED_TOOLS
from test_tools_never_raise import ARGS, SKIP, _AllTransports, _FailingEx
from tradedesk.config import Settings
from tradedesk.runtime import Runtime
from tradedesk.server import build_server
from tradedesk.store import Store

TOOLS_DIR = Path(__file__).resolve().parents[1] / "src" / "tradedesk" / "tools"
MODES = ("none", "empty", "missing_dir", "unreachable")

# Tools that still raise in a store mode (none now; the 28 of docs/changes/2026-11-06-tools-no-store.md were fixed by
# `tools._util.store_ready`, docs/changes/2026-11-06-store-init-guard.md).
KNOWN_RAISERS: dict[str, set[str]] = {mode: set() for mode in MODES}

# Tools whose store queries are wrapped in `except STORE_ERRORS` (journal, events, rules, positions, plans, paper books,
# history, liquidations, system_health): all of STORE_TOOLS, see test_store_tool_discovery.
QUERY_GUARDED = {
    "alerts_recent",
    "assistant_paper_open",
    "assistant_paper_status",
    "demo_status",
    "event_study",
    "events_add",
    "events_list",
    "forecast_log_status",
    "funding_zscore",
    "iv_rank",
    "journal_add",
    "journal_close",
    "journal_list",
    "journal_stats",
    "liquidation_map",
    "liquidations_summary",
    "margin_borrow_events",
    "margin_borrow_scan",
    "market_regime",
    "ohlcv_history",
    "paper_carry_status",
    "plan_add",
    "plan_link",
    "plan_list",
    "plan_review",
    "positions_add",
    "positions_close",
    "positions_list",
    "positions_risk",
    "range_detect",
    "rules_add",
    "rules_disable",
    "rules_list",
    "rules_test",
    "skew_percentile",
    "system_health",
}

# Guarded tools that do not report `missing: store` on a query error with the test ARGS: five return before their first
# store query (providers fail first in `assistant_paper_open`, `liquidation_map` and `margin_borrow_scan`, whose store
# failures with live data are in test_liq_map_tool.py / test_margin_borrow.py; `events_add` has no time, `rules_test`
# has no expression); `paper_carry_status` catches the error per book and reports it as `paper_carry:<book>`.
# range_detect's view='setup' (the former range_setup) reads live bars by default: its source='store' path has its own
# test below.
NO_QUERY_WITH_ARGS = {"assistant_paper_open", "events_add", "liquidation_map", "margin_borrow_scan", "rules_test", "paper_carry_status"}

# Guarded tools that still have other data when the store fails, so they report `missing: store` with ok=true.
PARTIAL_ON_STORE_ERROR = {"system_health"}


def _touches_store(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Attribute) and n.attr == "store" and isinstance(n.value, ast.Name) and n.value.id == "rt" for n in ast.walk(node)
    )


def _called_names(node: ast.AST) -> set[str]:
    return {n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


def _is_tool(fn: ast.AST) -> bool:
    return any(
        isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool" for d in getattr(fn, "decorator_list", [])
    )


def store_tools() -> set[str]:
    """Names of registered tools in `tools/` that use `rt.store`, directly or via module-level helpers (any module)."""
    trees = [ast.parse(p.read_text(encoding="utf-8")) for p in sorted(TOOLS_DIR.glob("*.py"))]
    helpers = {  # module-level and nested (inside register) helpers alike
        n.name: n
        for tree in trees
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name != "register" and not _is_tool(n)
    }
    using = {name for name, n in helpers.items() if _touches_store(n)}
    grown = True
    while grown:  # helpers that call a store-using helper use the store too
        new = {name for name, n in helpers.items() if name not in using and _called_names(n) & using}
        using |= new
        grown = bool(new)
    found: set[str] = set()
    for tree in trees:
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and _is_tool(fn):
                if _touches_store(fn) or _called_names(fn) & using:
                    found.add(fn.name)
    return found


STORE_TOOLS = store_tools()


async def _runtime(tmp_path, mode: str) -> Runtime:
    if mode == "none":
        db_path = ""
    elif mode == "missing_dir":
        db_path = str(tmp_path / "not" / "there" / "yet.sqlite")
    else:
        db_path = str(tmp_path / "store.sqlite")
    if mode == "empty":
        pre = Store(db_path)
        await pre.init()  # migrated, no rows
        await pre.aclose()

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="injected outage")

    rt = Runtime(
        Settings(http_retries=0, http_retry_backoff=0.0, cache_scale=0.0, db_path=db_path),
        transports=_AllTransports(httpx.MockTransport(handler)),
        exchange_factory=lambda ex_id: _FailingEx(ex_id, ccxt.ExchangeNotAvailable),
    )
    rt.now = lambda: NOW
    return rt


class _QueryFailingStore:
    """Opens like the real store, then every store method fails the way a locked or broken database file does."""

    def __init__(self, inner: Store) -> None:
        self._inner = inner

    async def init(self) -> None:
        await self._inner.init()

    async def aclose(self) -> None:
        await self._inner.aclose()

    def __getattr__(self, name: str):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        async def fail(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        return fail


async def _call_store_tools(
    tmp_path, mode: str, names: set[str] | None = None
) -> tuple[int, dict[str, str], dict[str, str], dict[str, dict]]:
    """Call each store tool once; returns (called, raised {name: error}, no_envelope {name: payload}, envelopes)."""
    rt = await _runtime(tmp_path, "empty" if mode == "query_error" else mode)
    srv, _ = build_server(rt)
    raised: dict[str, str] = {}
    no_envelope: dict[str, str] = {}
    envelopes: dict[str, dict] = {}
    called = 0
    async with Client(srv) as c:
        if mode == "unreachable":
            blocker = tmp_path / "a_file"
            blocker.write_text("not a directory")
            await rt.store.aclose()
            rt.store = Store(blocker / "store.sqlite")  # init() cannot create the parent: it is a file
        elif mode == "query_error":
            rt.store = _QueryFailingStore(rt.store)
        tools = {t.name: t for t in (await c.list_tools()).tools}
        for name in sorted(STORE_TOOLS if names is None else names):
            if name in SKIP:
                continue
            required = set(tools[name].input_schema.get("required", []))
            args = ARGS.get(name, {})
            assert required <= set(args), f"{name}: add minimal arguments for {sorted(required - set(args))} to ARGS"
            res = await c.call_tool(name, args)
            called += 1
            text = res.content[0].text if res.content else ""
            if res.is_error:
                raised[name] = text[:300]
                continue
            data = res.structured_content
            if data is None:
                data = json.loads(text)
            if set(data) == {"result"}:
                data = data["result"]
            if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
                no_envelope[name] = str(data)[:200]
            else:
                envelopes[name] = data
    return called, raised, no_envelope, envelopes


@pytest.mark.parametrize("mode", MODES)
async def test_no_store_tool_raises(tmp_path, mode):
    called, raised, no_envelope, _ = await _call_store_tools(tmp_path, mode)
    assert called == len(STORE_TOOLS - set(SKIP))
    assert set(raised) == KNOWN_RAISERS[mode], f"tools that raised: {raised}"
    assert not no_envelope, f"tools without an envelope: {no_envelope}"


async def test_store_query_error_goes_to_missing(tmp_path):
    """An sqlite error at query time (the real case: the lifespan has opened the store) is `missing`, not an error."""
    called, raised, no_envelope, envelopes = await _call_store_tools(tmp_path, "query_error", QUERY_GUARDED)
    assert called == len(QUERY_GUARDED)
    assert not raised, f"tools that raised: {raised}"
    assert not no_envelope, f"tools without an envelope: {no_envelope}"
    failed = {n for n, env in envelopes.items() if ("store", "backend_error") in {(m["field"], m["reason"]) for m in env["missing"]}}
    assert failed == QUERY_GUARDED - NO_QUERY_WITH_ARGS
    assert all(envelopes[n]["ok"] is False for n in failed - PARTIAL_ON_STORE_ERROR)
    health = envelopes["system_health"]
    assert health["ok"] is True and health["data"]["store"]["status"] == "error" and health["data"]["health"] is not None
    assert {m["field"] for m in envelopes["paper_carry_status"]["missing"]} >= {"paper_carry:A", "paper_carry:B"}
    detail = next(m["detail"] for m in envelopes["journal_list"]["missing"] if m["field"] == "store")
    assert detail == "OperationalError: disk I/O error"


async def test_store_off_is_reported_in_missing(tmp_path):
    """With the store off, the journal tools say so in `missing` instead of returning an empty list."""
    rt = await _runtime(tmp_path, "none")
    srv, _ = build_server(rt)
    async with Client(srv) as c:
        res = await c.call_tool("journal_list", {})
    data = res.structured_content
    data = data.get("result", data)
    assert data["ok"] is False
    assert [(m["provider"], m["reason"]) for m in data["missing"]] == [("tradedesk", "config")]


def test_store_tool_discovery():
    """The AST scan finds the store tools (a broken scan would make the test above vacuous)."""
    assert STORE_TOOLS <= EXPECTED_TOOLS
    assert {"journal_add", "journal_list", "rules_add", "positions_list", "plan_add", "liquidations_summary"} <= STORE_TOOLS
    assert len(STORE_TOOLS) >= 32  # 36 until four store tools were removed 2026-11-18 (docs/changes/2026-11-18-mcp-remove-six.md)
    assert set().union(*KNOWN_RAISERS.values()) <= STORE_TOOLS
    assert QUERY_GUARDED == STORE_TOOLS, f"store tools without a query-error check: {sorted(STORE_TOOLS - QUERY_GUARDED)}"


@pytest.mark.parametrize("mode", ["query_error", "unreachable"])
async def test_range_setup_store_source_never_raises(tmp_path, mode):
    """range_detect(view='setup') (the former range_setup) with source='store': its default is live, so the scan above
    (the default view='ranges') never reaches the store through it."""
    rt = await _runtime(tmp_path, "empty")
    srv, _ = build_server(rt)
    async with Client(srv) as c:
        if mode == "unreachable":
            blocker = tmp_path / "a_file"
            blocker.write_text("not a directory")
            await rt.store.aclose()
            rt.store = Store(blocker / "store.sqlite")
        else:
            rt.store = _QueryFailingStore(rt.store)
        res = await c.call_tool("range_detect", {**ARGS["range_detect"], "view": "setup", "source": "store"})
    assert not res.is_error, res.content[0].text[:300] if res.content else ""
    data = res.structured_content
    data = data.get("result", data)
    assert data["ok"] is False
    assert ("store", "backend_error") in {(m["field"], m["reason"]) for m in data["missing"]}


@pytest.mark.parametrize("mode", ["query_error", "unreachable"])
async def test_paper_carry_status_manual_store_failure_never_raises(tmp_path, mode):
    """paper_carry_status(strategy='manual') (the former carry_paper_status; the scan above calls the default engine books)."""
    rt = await _runtime(tmp_path, "empty")
    srv, _ = build_server(rt)
    async with Client(srv) as c:
        if mode == "unreachable":
            blocker = tmp_path / "a_file"
            blocker.write_text("not a directory")
            await rt.store.aclose()
            rt.store = Store(blocker / "store.sqlite")
        else:
            rt.store = _QueryFailingStore(rt.store)
        res = await c.call_tool("paper_carry_status", {"strategy": "manual", "include_closed": True})
    assert not res.is_error, res.content[0].text[:300] if res.content else ""
    data = res.structured_content
    data = data.get("result", data)
    assert data["ok"] is False and data["data"] is None
    assert ("store", "backend_error") in {(m["field"], m["reason"]) for m in data["missing"]}
