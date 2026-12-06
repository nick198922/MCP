"""Item 534: on SIGTERM uvicorn first waits for open HTTP connections, and only then runs the lifespan shutdown, where the
collector writes what it holds in memory (stream journals, buffered liquidations). With uvicorn's default (no timeout)
an open request that never ends keeps it waiting until systemd's SIGKILL, and those writes never happen.

This is the probable cause of the slow restarts, not a proven one: it is not confirmed on the server (its service log
and the clients connected at the time are unknown). Two levels are shown here:
- uvicorn itself, with a hand-written endless streaming response;
- the real MCP SDK app (mcp 2.3, ``streamable_http_app`` as ``main()`` serves it) with a protocol 2026-07-28 client
  holding ``subscriptions/listen`` open. Per the review's measurement a long tool call blocks the same way, while
  old-protocol (2025-06-18) SSE streams are closed by sse-starlette on shutdown and do not block.

Real uvicorn on a loopback socket (port 0); nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager

import httpx
import uvicorn
from mcp.client import Client
from mcp.server.mcpserver import MCPServer

from tradedesk import server as srv

SYSTEMD_STOP_TIMEOUT_S = 90  # DefaultTimeoutStopSec; tradedesk-mcp.service does not set its own


def _app(state: dict):
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    state["shutdown"].set()  # the server's lifespan: Scheduler.stop() and the jobs' last writes
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b": open\n\n", "more_body": True})
        await state["release"].wait()  # a client's stream that stays open
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    return app


async def _lifespan_shutdown_with_an_open_stream(graceful: float | None, wait: float) -> bool:
    """Stop the server (what SIGTERM does) while a client stream is open; True if the lifespan shutdown ran in ``wait`` s."""
    state = {"shutdown": asyncio.Event(), "release": asyncio.Event()}
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()  # connections queue until uvicorn accepts them: no wait for its start
    port = sock.getsockname()[1]
    config = uvicorn.Config(_app(state), log_level="warning", lifespan="on", timeout_graceful_shutdown=graceful)
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with httpx.AsyncClient() as client, client.stream("GET", f"http://127.0.0.1:{port}/") as resp:
            await anext(resp.aiter_bytes())  # the stream is open
            server.should_exit = True
            try:
                await asyncio.wait_for(state["shutdown"].wait(), wait)
            except TimeoutError:
                return False
            return True
    finally:
        server.force_exit = True
        state["release"].set()
        await asyncio.wait_for(serving, 5)
        sock.close()


async def test_uvicorn_default_never_reaches_the_lifespan_shutdown_while_a_stream_is_open():
    # uvicorn behaviour only: the lifespan shutdown (the collector's last writes) waits on the open response.
    assert await _lifespan_shutdown_with_an_open_stream(graceful=None, wait=1.0) is False


async def test_a_graceful_timeout_runs_the_lifespan_shutdown_despite_an_open_stream():
    assert await _lifespan_shutdown_with_an_open_stream(graceful=0.2, wait=3.0) is True


async def _sdk_lifespan_exit_with_a_listen_client(graceful: float | None, wait: float) -> bool:
    """The real MCP SDK app (``streamable_http_app``, as ``main()`` serves it) with a 2026-07-28 client holding
    ``subscriptions/listen`` open; True if the server's lifespan exited within ``wait`` s of the stop."""
    exited = asyncio.Event()

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            exited.set()  # where build_server's lifespan stops the collector

    mcp = MCPServer("t", lifespan=lifespan)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    config = uvicorn.Config(
        mcp.streamable_http_app(host="127.0.0.1"), log_level="critical", lifespan="on", timeout_graceful_shutdown=graceful
    )
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    listening = asyncio.Event()

    async def client():
        async with Client(url) as c, c.listen(tools_list_changed=True) as sub:
            listening.set()
            async for _ in sub:
                pass

    held = asyncio.create_task(client())
    try:
        await asyncio.wait_for(listening.wait(), 5)
        server.should_exit = True  # what SIGTERM does
        try:
            await asyncio.wait_for(exited.wait(), wait)
        except TimeoutError:
            return False
        return True
    finally:
        server.force_exit = True
        held.cancel()
        await asyncio.wait({held}, timeout=3)
        await asyncio.wait({serving}, timeout=5)
        sock.close()


async def test_sdk_listen_client_blocks_the_lifespan_shutdown_without_a_graceful_timeout():
    # If the SDK starts closing listen streams on shutdown by itself, this fails: then the timeout is no longer needed.
    assert await _sdk_lifespan_exit_with_a_listen_client(graceful=None, wait=1.5) is False


async def test_sdk_listen_client_with_the_graceful_timeout_reaches_the_lifespan_shutdown():
    assert await _sdk_lifespan_exit_with_a_listen_client(graceful=0.3, wait=5.0) is True


def test_graceful_timeout_leaves_the_collector_time_before_systemd_kills():
    # The jobs then close their sockets (CLOSE_TIMEOUT 5 s) and write; that should fit before SIGKILL. The timeout does
    # not bound the lifespan shutdown itself (Scheduler.stop() waits for the jobs without one).
    assert 0 < srv.GRACEFUL_SHUTDOWN_SECONDS <= SYSTEMD_STOP_TIMEOUT_S // 3
