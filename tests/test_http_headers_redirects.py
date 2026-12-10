"""`core.http.Http`: the Accept-Encoding every provider sends, and where a redirect-following client may go.

httpx asks for zstd on its own once the zstandard package is installed (the dev extra has it for the CryptoHFTData
research scripts, review docs/reviews/2026-12-08-cryptohftdata-provider.md item 1), so `Http` pins the header. A
client built with ``follow_redirects=True`` follows only https redirects to public hosts (same review, item 6), never
to a short IPv4 form (``127.1``), and at most ``MAX_REDIRECTS`` hops without retrying a redirect loop
(docs/reviews/2026-12-09-review-leftovers-disk-fold.md, items 1-2). Nor to a local /etc/hosts name or a name that
resolves to a non-global address (standing card item 600); the resolver is faked, no DNS query is made.
"""

from __future__ import annotations

import asyncio
import socket

import httpx
import pytest
import zstandard  # noqa: F401  (installed in the dev extra: the case where httpx would add zstd)

from tradedesk.core import http as http_mod
from tradedesk.core.errors import ProviderError
from tradedesk.core.health import HealthRegistry
from tradedesk.core.http import MAX_REDIRECTS, Http, _short_ipv4


def test_httpx_alone_would_ask_for_zstd():
    # the reason for the pin: without it every provider would now ask for zstd
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    assert "zstd" in client.headers["accept-encoding"]
    client.close()


async def test_accept_encoding_pinned_without_zstd():
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers["accept-encoding"])
        return httpx.Response(200, json={"ok": 1})

    for redirects in (False, True):
        http = Http("test", "https://example.test", transport=httpx.MockTransport(handler), follow_redirects=redirects)
        await http.get_json("/x")
        await http.aclose()
    assert seen == ["gzip, deflate", "gzip, deflate"]
    # a provider may still set its own
    http = Http("test", "https://example.test", transport=httpx.MockTransport(handler), headers={"Accept-Encoding": "identity"})
    await http.get_json("/x")
    await http.aclose()
    assert seen[-1] == "identity"


@pytest.mark.parametrize(
    "location",
    [
        "http://storage.example/obj",  # https downgraded
        "https://127.0.0.1:8000/mcp",  # this server's unauthenticated HTTP mode
        "https://localhost/x",
        "https://api.localhost/x",
        "https://10.1.2.3/x",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/x",
        "https://127.1/x",  # short IPv4 forms: ipaddress does not parse them, the resolver does
        "https://2130706433/x",
        "https://0x7f000001/x",
    ],
)
async def test_redirect_to_unsafe_target_refused(location):
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        if req.url.path == "/download":
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, content=b"secret local page")

    health = HealthRegistry()
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(handler), follow_redirects=True, health=health,
        backoff_base=0.0,
    )  # fmt: skip
    with pytest.raises(ProviderError) as e:
        await http.get_bytes("/download")
    assert e.value.reason == "backend_error" and "refused" in e.value.detail
    assert hits == ["https://example.test/download"]  # not followed, and not retried
    await http.aclose()


async def test_redirect_to_public_https_followed():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/download":
            return httpx.Response(302, headers={"location": "https://storage.example/obj?sig=1"})
        return httpx.Response(200, content=b"PAR1body")

    http = Http("test", "https://example.test", transport=httpx.MockTransport(handler), follow_redirects=True)
    f = await http.get_bytes("/download")
    assert f.data == b"PAR1body"
    await http.aclose()


async def test_relative_redirect_followed():
    """A relative Location gets the host from the join, so the empty-host refusal does not touch it."""
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        if req.url.path == "/download":
            return httpx.Response(302, headers={"location": "/storage/obj?sig=1"})
        return httpx.Response(200, content=b"PAR1body")

    http = Http("test", "https://example.test", transport=httpx.MockTransport(handler), follow_redirects=True)
    f = await http.get_bytes("/download")
    assert f.data == b"PAR1body"
    assert hits == ["https://example.test/download", "https://example.test/storage/obj?sig=1"]
    await http.aclose()


def test_short_ipv4_forms():
    for host in ("127.1", "2130706433", "0x7f000001", "10.1", "0x7f.1"):
        assert _short_ipv4(host), host
    for host in ("127.0.0.1", "8.8.8.8", "storage.example.com", "cafe", "deadbeef", "", "::1", "a.b"):
        assert not _short_ipv4(host), host


async def test_redirect_to_short_ipv4_names_the_reason():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://127.1/x"})

    http = Http("test", "https://example.test", transport=httpx.MockTransport(handler), follow_redirects=True)
    with pytest.raises(ProviderError) as e:
        await http.get_bytes("/download")
    assert e.value.reason == "backend_error" and "short IPv4" in e.value.detail
    await http.aclose()


@pytest.mark.parametrize(
    "location",
    [
        "https://0177.0.0.1/x",  # leading-zero octets: httpx refuses to parse them (InvalidURL)
        "https://127.000.000.001/x",
        "https://１２７.0.0.1/x",  # full-width digits: not a valid IDNA host name
        "https://xn--/x",  # bad A-label: url.host raises idna.IDNAError (a UnicodeError), review 598 item 1
        "https:\\\\127.0.0.1/x",  # scheme, no host: httpx copies in the origin host, then InvalidURL (598 item 2)
        "https:///x",  # same form, followed to the origin host before; refused, no real storage answers like this
    ],
)
async def test_malformed_redirect_location_is_backend_error(location):
    """A Location httpx cannot parse is the provider's fault, not our configuration: backend_error, no retry
    (review docs/reviews/2026-12-09-redirect-hardening-core.md, item 3). Sent as raw UTF-8 bytes, as on the wire."""
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        if req.url.path == "/download":
            return httpx.Response(302, headers=[(b"location", location.encode())])
        return httpx.Response(200, content=b"secret local page")

    health = HealthRegistry()
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(handler), follow_redirects=True, health=health,
        retries=2, backoff_base=0.0,
    )  # fmt: skip
    with pytest.raises(ProviderError) as e:
        await http.get_bytes("/download")
    assert e.value.reason == "backend_error" and "malformed redirect Location" in e.value.detail
    assert hits == ["https://example.test/download"]  # not followed, and not retried
    p = health.snapshot()["providers"]["test"]
    assert p["failures"] == 1 and p["last_reason"] == "backend_error"
    await http.aclose()


REAL_RESOLVE = http_mod._resolve  # before the autouse stub in tests/conftest.py (no_redirect_dns)


def _redirect_to(location: str, hits: list[str]):
    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        if req.url.path == "/download":
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, content=b"PAR1body")

    return handler


def _fake_resolver(table: dict[str, list[str]], asked: list[tuple[str, int]]):
    async def resolve(host: str, port: int) -> list[str]:
        asked.append((host, port))
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return table[host]

    return resolve


@pytest.mark.parametrize(
    "host",
    ["localhost.localdomain", "ip6-localhost", "ip6-loopback", "ip6-localnet", "ip6-allnodes", "broadcasthost",
     "LOCALHOST.LOCALDOMAIN."],
)  # fmt: skip
async def test_redirect_to_local_hosts_name_refused(host, monkeypatch):
    """Names from a stock /etc/hosts are refused even when the resolver says nothing (item 600)."""
    hits: list[str] = []
    asked: list[tuple[str, int]] = []
    monkeypatch.setattr(http_mod, "_resolve", _fake_resolver({}, asked))
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_redirect_to(f"https://{host}/x", hits)),
        follow_redirects=True, retries=2, backoff_base=0.0,
    )  # fmt: skip
    with pytest.raises(ProviderError) as e:
        await http.get_bytes("/download")
    assert e.value.reason == "backend_error" and "local host name" in e.value.detail
    assert hits == ["https://example.test/download"]  # not followed, and not retried
    assert asked == []  # refused by name, before any lookup
    await http.aclose()


@pytest.mark.parametrize(
    "addrs",
    [["10.0.0.5"], ["::1"], ["93.184.216.34", "127.0.0.1"], ["::ffff:127.0.0.1"], ["fe80::1%eth0"]],
)
async def test_redirect_to_name_resolving_non_global_refused(addrs, monkeypatch):
    """A public-looking name (``127.0.0.1.nip.io``) that resolves to any non-global address is refused."""
    hits: list[str] = []
    asked: list[tuple[str, int]] = []
    monkeypatch.setattr(http_mod, "_resolve", _fake_resolver({"storage.example": addrs}, asked))
    health = HealthRegistry()
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_redirect_to("https://storage.example:8443/o", hits)),
        follow_redirects=True, retries=2, backoff_base=0.0, health=health,
    )  # fmt: skip
    with pytest.raises(ProviderError) as e:
        await http.get_bytes("/download")
    assert e.value.reason == "backend_error" and "resolves to non-global" in e.value.detail
    assert hits == ["https://example.test/download"]
    assert asked == [("storage.example", 8443)]
    p = health.snapshot()["providers"]["test"]
    assert p["failures"] == 1 and p["last_reason"] == "backend_error"
    await http.aclose()


async def test_redirect_to_name_resolving_public_followed(monkeypatch):
    hits: list[str] = []
    asked: list[tuple[str, int]] = []
    monkeypatch.setattr(http_mod, "_resolve", _fake_resolver({"storage.example": ["93.184.216.34", "2606:2800::1"]}, asked))
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_redirect_to("https://storage.example/obj", hits)),
        follow_redirects=True,
    )  # fmt: skip
    f = await http.get_bytes("/download")
    assert f.data == b"PAR1body"
    assert hits == ["https://example.test/download", "https://storage.example/obj"]
    assert asked == [("storage.example", 443)]
    await http.aclose()


async def test_ip_literal_redirect_not_resolved(monkeypatch):
    asked: list[tuple[str, int]] = []
    monkeypatch.setattr(http_mod, "_resolve", _fake_resolver({}, asked))
    hits: list[str] = []
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_redirect_to("https://93.184.216.34/obj", hits)),
        follow_redirects=True,
    )  # fmt: skip
    assert (await http.get_bytes("/download")).data == b"PAR1body"
    assert asked == []
    await http.aclose()


async def test_resolver_failure_is_not_a_refusal(monkeypatch):
    """The real `_resolve` (loop.getaddrinfo) failing: the hop goes ahead and httpx decides (here the mock answers)."""
    monkeypatch.setattr(http_mod, "_resolve", REAL_RESOLVE)
    asked: list[str] = []

    async def getaddrinfo(host, port, **kwargs):
        asked.append(host)
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    hits: list[str] = []
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_redirect_to("https://storage.example/obj", hits)),
        follow_redirects=True,
    )  # fmt: skip
    assert (await http.get_bytes("/download")).data == b"PAR1body"
    assert asked == ["storage.example"]
    assert hits == ["https://example.test/download", "https://storage.example/obj"]
    await http.aclose()


async def test_resolver_timeout_is_not_a_refusal(monkeypatch):
    async def slow(host: str, port: int) -> list[str]:
        await asyncio.sleep(10)
        return ["127.0.0.1"]

    monkeypatch.setattr(http_mod, "_resolve", slow)
    monkeypatch.setattr(http_mod, "_RESOLVE_TIMEOUT", 0.01)
    hits: list[str] = []
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_redirect_to("https://storage.example/obj", hits)),
        follow_redirects=True,
    )  # fmt: skip
    assert (await http.get_bytes("/download")).data == b"PAR1body"
    await http.aclose()


async def test_resolver_wait_capped_by_client_timeout(monkeypatch):
    """The hook waits for the resolver no longer than the client's own timeout (review 2026-12-10, N2): with
    ``timeout=0.05`` a hung resolver costs ~0.05 s per hop, not ``_RESOLVE_TIMEOUT``; the hop still goes ahead."""
    asked: list[str] = []

    async def hung(host: str, port: int) -> list[str]:
        asked.append(host)
        await asyncio.sleep(30)
        return ["127.0.0.1"]

    monkeypatch.setattr(http_mod, "_resolve", hung)
    hits: list[str] = []
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_redirect_to("https://storage.example/obj", hits)),
        follow_redirects=True, timeout=0.05,
    )  # fmt: skip
    loop = asyncio.get_running_loop()
    start = loop.time()
    assert (await http.get_bytes("/download")).data == b"PAR1body"
    assert loop.time() - start < 2.0  # the old fixed 5 s wait would exceed this
    assert asked == ["storage.example"]
    assert hits == ["https://example.test/download", "https://storage.example/obj"]
    await http.aclose()


@pytest.mark.parametrize(
    ("timeout", "expected"),
    [
        ({"connect": 2.0, "read": 7.0, "write": 7.0, "pool": 7.0}, 2.0),
        ({"connect": 30.0, "read": 30.0, "write": 30.0, "pool": 30.0}, http_mod._RESOLVE_TIMEOUT),
        ({"connect": None, "read": 1.5, "write": None, "pool": None}, 1.5),
        ({"connect": None, "read": None, "write": None, "pool": None}, http_mod._RESOLVE_TIMEOUT),
        ({"connect": 0, "read": None}, http_mod._RESOLVE_TIMEOUT),
        ({"connect": True, "read": None}, http_mod._RESOLVE_TIMEOUT),
        (None, http_mod._RESOLVE_TIMEOUT),
        ("10", http_mod._RESOLVE_TIMEOUT),
        ({"connect": 10**400, "read": None}, http_mod._RESOLVE_TIMEOUT),
    ],
)
def test_resolve_budget(timeout, expected):
    """Connect value, else read value, capped at `_RESOLVE_TIMEOUT`; anything else falls back to the default."""
    assert http_mod._resolve_budget(timeout) == pytest.approx(expected)


def test_resolve_budget_reads_httpx_request_extension():
    """httpx puts the client timeout into `request.extensions["timeout"]` as a dict; the budget reads that shape."""
    client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=1.25), transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    req = client.build_request("GET", "https://example.test/x")
    assert http_mod._resolve_budget(req.extensions.get("timeout")) == pytest.approx(1.25)


async def test_real_resolve_reads_getaddrinfo(monkeypatch):
    """`_resolve` returns the host part of each sockaddr from loop.getaddrinfo (IPv4 and IPv6 forms)."""

    async def getaddrinfo(host, port, **kwargs):
        assert kwargs.get("type") == socket.SOCK_STREAM
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    assert await REAL_RESOLVE("storage.example", 443) == ["10.0.0.5", "::1"]


def _chain(hits: list[str], hops: int):
    """/download, then /hop/1 ... /hop/<hops> on a public https host, then a 200 body."""

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.path)
        n = 0 if req.url.path == "/download" else int(req.url.path.rsplit("/", 1)[-1])
        if n < hops:
            return httpx.Response(302, headers={"location": f"https://storage.example/hop/{n + 1}"})
        return httpx.Response(200, content=b"PAR1body")

    return handler


async def test_redirects_up_to_the_cap_are_followed():
    hits: list[str] = []
    http = Http("test", "https://example.test", transport=httpx.MockTransport(_chain(hits, MAX_REDIRECTS)), follow_redirects=True)
    f = await http.get_bytes("/download")
    assert f.data == b"PAR1body" and len(hits) == 1 + MAX_REDIRECTS
    await http.aclose()


async def test_too_many_redirects_fail_without_retry():
    """One hop past the cap: backend_error at once, even with retries left (each retry would cost 1 + 3 requests)."""
    hits: list[str] = []
    health = HealthRegistry()
    http = Http(
        "test", "https://example.test", transport=httpx.MockTransport(_chain(hits, MAX_REDIRECTS + 1)),
        follow_redirects=True, retries=2, backoff_base=0.0, health=health,
    )  # fmt: skip
    with pytest.raises(ProviderError) as e:
        await http.get_bytes("/download")
    assert e.value.reason == "backend_error" and "TooManyRedirects" in e.value.detail
    assert len(hits) == 1 + MAX_REDIRECTS  # not httpx's 20, and no second attempt
    p = health.snapshot()["providers"]["test"]
    assert p["failures"] == 1 and p["last_reason"] == "backend_error"  # recorded once, not once per attempt
    await http.aclose()


async def test_every_client_caps_redirects_also_after_aclose():
    for redirects in (False, True):
        http = Http("test", "https://example.test", follow_redirects=redirects)
        assert http._client.max_redirects == MAX_REDIRECTS
        await http.aclose()
        assert http._client.max_redirects == MAX_REDIRECTS  # the lazily re-created client keeps it
        await http.aclose()
