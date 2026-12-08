"""`core.http.Http`: the Accept-Encoding every provider sends, and where a redirect-following client may go.

httpx asks for zstd on its own once the zstandard package is installed (the dev extra has it for the CryptoHFTData
research scripts, review docs/reviews/2026-12-08-cryptohftdata-provider.md item 1), so `Http` pins the header. A
client built with ``follow_redirects=True`` follows only https redirects to public hosts (same review, item 6).
"""

from __future__ import annotations

import httpx
import pytest
import zstandard  # noqa: F401  (installed in the dev extra: the case where httpx would add zstd)

from tradedesk.core.errors import ProviderError
from tradedesk.core.health import HealthRegistry
from tradedesk.core.http import Http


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
