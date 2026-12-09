"""`core.http.Http`: the Accept-Encoding every provider sends, and where a redirect-following client may go.

httpx asks for zstd on its own once the zstandard package is installed (the dev extra has it for the CryptoHFTData
research scripts, review docs/reviews/2026-12-08-cryptohftdata-provider.md item 1), so `Http` pins the header. A
client built with ``follow_redirects=True`` follows only https redirects to public hosts (same review, item 6), never
to a short IPv4 form (``127.1``), and at most ``MAX_REDIRECTS`` hops without retrying a redirect loop
(docs/reviews/2026-12-09-review-leftovers-disk-fold.md, items 1-2).
"""

from __future__ import annotations

import httpx
import pytest
import zstandard  # noqa: F401  (installed in the dev extra: the case where httpx would add zstd)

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
