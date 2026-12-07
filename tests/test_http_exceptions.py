"""`Http._once` turns every httpx exception into a `ProviderError` (CLAUDE.md invariant 1: tools never raise).

httpx.InvalidURL and httpx.StreamError are not subclasses of httpx.HTTPError, and a non-ASCII header value raises a
plain UnicodeEncodeError, so before the fix they escaped `_once` raw instead of landing in a tool's `missing`.
httpx.CookieConflict is mapped defensively: httpx 0.28 raises it only from `Cookies.get()`, never while sending, so
its test raises it through the mock transport.
"""

from __future__ import annotations

import httpx
import pytest

from tradedesk.core.errors import ProviderError
from tradedesk.core.health import HealthRegistry
from tradedesk.core.http import Http

SECRET = "SKEYabc123xyz789"


def make_http(handler, **kw):
    health = HealthRegistry()
    kw.setdefault("backoff_base", 0.0)
    http = Http("test", "https://example.test/api", transport=httpx.MockTransport(handler), health=health, **kw)
    return http, health


def _raising(exc: Exception):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise exc

    return handler, calls


@pytest.mark.parametrize(
    ("exc", "reason", "attempts"),
    [
        (httpx.InvalidURL("Invalid port: 'x'"), "config", 1),  # deterministic, request never sent: no retry
        (httpx.CookieConflict("Multiple cookies exist with name=sid"), "config", 1),
        (httpx.StreamConsumed(), "network", 3),  # like other transport errors: retried (retries=2)
        (httpx.StreamClosed(), "network", 3),
    ],
)
async def test_non_http_error_exceptions_become_provider_error(exc, reason, attempts):
    handler, calls = _raising(exc)
    http, health = make_http(handler)
    with pytest.raises(ProviderError) as ei:
        await http.get_json("/x")
    assert ei.value.reason == reason
    assert type(exc).__name__ in ei.value.detail
    assert calls["n"] == attempts
    snap = health.snapshot()["providers"]["test"]
    assert snap["last_reason"] == reason
    assert snap["failures"] == 1  # recorded once, not once per attempt


async def test_stream_error_not_retried_when_unsent_only():
    handler, calls = _raising(httpx.StreamConsumed())
    http, _ = make_http(handler, retry_unsent_only=True)
    with pytest.raises(ProviderError) as ei:
        await http.post_json("/send", json={"text": "hi"})
    assert ei.value.reason == "network"
    assert calls["n"] == 1  # the body may already have gone out


async def test_get_bytes_maps_invalid_url_too():
    handler, _ = _raising(httpx.InvalidURL("bad"))
    http, _ = make_http(handler)
    with pytest.raises(ProviderError) as ei:
        await http.get_bytes("/archive.zip")
    assert ei.value.reason == "config"


async def test_real_invalid_url_from_httpx_is_mapped():
    """An unparsable URL built by httpx itself (not a mocked raise) is caught too."""
    handler, calls = _raising(AssertionError("must not be sent"))
    http, _ = make_http(handler)
    with pytest.raises(ProviderError) as ei:
        await http.get_json("https://example.test:notaport/x")
    assert ei.value.reason == "config"
    assert calls["n"] == 0


@pytest.mark.parametrize(
    "url",
    [
        f"https://example.test/v2/{SECRET}/rpc",  # key in the path (Alchemy-style): only the exact-secret scrub helps
        f"https://example.test/api?apikey={SECRET}",  # key=value: also caught by redact
    ],
)
async def test_secret_in_url_is_scrubbed_from_detail_and_health(url):
    handler, _ = _raising(httpx.InvalidURL(f"Invalid URL {url!r}"))
    http, health = make_http(handler, secrets=(SECRET,))
    with pytest.raises(ProviderError) as ei:
        await http.get_json("/x")
    assert SECRET not in ei.value.detail
    assert SECRET not in str(ei.value)
    assert SECRET not in (health.snapshot()["providers"]["test"]["last_detail"] or "")


async def test_non_ascii_header_value_is_config_error():
    """A key from the environment with a non-ASCII character (Cyrillic layout, smart quotes) makes httpx raise
    UnicodeEncodeError while building the lazy client: deterministic, nothing sent, so `config` without retry."""
    key = "ключ123456"
    handler, calls = _raising(AssertionError("must not be sent"))
    http, health = make_http(handler, headers={"api_key": key})
    with pytest.raises(ProviderError) as ei:
        await http.get_json("/x")
    assert ei.value.reason == "config"
    assert "UnicodeEncodeError" in ei.value.detail
    assert key not in ei.value.detail
    assert calls["n"] == 0
    snap = health.snapshot()["providers"]["test"]
    assert snap["failures"] == 1
    assert key not in (snap["last_detail"] or "")


async def test_secret_in_stream_error_is_scrubbed():
    handler, _ = _raising(httpx.StreamError(f"stream for https://example.test/v2/{SECRET}/rpc closed"))
    http, _ = make_http(handler, secrets=(SECRET,))
    with pytest.raises(ProviderError) as ei:
        await http.get_json("/x")
    assert ei.value.reason == "network"
    assert SECRET not in ei.value.detail
