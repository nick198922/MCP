"""`Http.get_bytes(expect_404=True)`: an archive day that is not there (Binance Vision before a file series starts, or
yesterday not yet published) is `data_unavailable` for the caller, never retried, and not a failure in health. Before
item 609 `get_bytes` had no `expect_404`, so one `liquidation_map` call could log up to 60 binance_vision failures
(review 2026-12-11, finding 5). Without the flag a 404 stays a failure, as for JSON calls."""

from __future__ import annotations

import httpx
import pytest

from tradedesk.core.errors import ProviderError
from tradedesk.core.health import HealthRegistry
from tradedesk.core.http import Http


def make_http(handler, **kw):
    health = HealthRegistry()
    kw.setdefault("backoff_base", 0.0)
    kw.setdefault("retries", 2)
    http = Http("vision", "https://data.example.test", transport=httpx.MockTransport(handler), health=health, **kw)
    return http, health


def counting(status: int, body: bytes = b"<Error><Code>NoSuchKey</Code></Error>"):
    seen = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["n"] += 1
        return httpx.Response(status, content=body)

    return handler, seen


def hstate(health: HealthRegistry) -> dict:
    return health.snapshot()["providers"]["vision"]


async def test_404_with_expect_404_is_unavailable_not_retried_and_not_a_failure():
    handler, seen = counting(404)
    http, health = make_http(handler)
    for _ in range(3):
        with pytest.raises(ProviderError) as ei:
            await http.get_bytes("/day.zip", expect_404=True)
        assert ei.value.reason == "data_unavailable" and "404" in ei.value.detail
    assert seen["n"] == 3  # one request per call: no retry, and get_bytes never caches
    h = hstate(health)
    assert (h["calls"], h["failures"], h["consecutive_failures"], h["status"]) == (3, 0, 0, "ok")
    assert h["last_reason"] is None and h["last_ok_at"] is None  # neither a failure nor a success


async def test_404_without_expect_404_is_still_a_failure():
    handler, seen = counting(404)
    http, health = make_http(handler)
    for _ in range(3):
        with pytest.raises(ProviderError) as ei:
            await http.get_bytes("/day.zip")
        assert ei.value.reason == "data_unavailable"
    assert seen["n"] == 3  # a 404 is not retried either way
    h = hstate(health)
    assert (h["calls"], h["failures"], h["consecutive_failures"], h["status"]) == (3, 3, 3, "down")
    assert h["last_reason"] == "data_unavailable"


async def test_expected_404_keeps_a_real_failure_streak():
    """A 404 proves the host answers, not that it serves data: it neither starts nor ends a failure streak."""
    mode = {"status": 503}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(mode["status"], content=b"x")

    http, health = make_http(handler, retries=0)
    with pytest.raises(ProviderError):
        await http.get_bytes("/day.zip", expect_404=True)
    mode["status"] = 404
    with pytest.raises(ProviderError):
        await http.get_bytes("/day.zip", expect_404=True)
    h = hstate(health)
    assert (h["calls"], h["failures"], h["consecutive_failures"], h["last_reason"]) == (2, 1, 1, "backend_error")


@pytest.mark.parametrize(("status", "reason", "attempts"), [(503, "backend_error", 3), (403, "auth", 1), (500, "backend_error", 3)])
async def test_other_errors_with_expect_404_still_count_as_failures(status, reason, attempts):
    handler, seen = counting(status)
    http, health = make_http(handler)
    with pytest.raises(ProviderError) as ei:
        await http.get_bytes("/day.zip", expect_404=True)
    assert ei.value.reason == reason and seen["n"] == attempts
    h = hstate(health)
    assert (h["calls"], h["failures"], h["last_reason"]) == (1, 1, reason)


async def test_200_with_expect_404_is_a_normal_success():
    handler, _ = counting(200, b"PK\x03\x04zip")
    http, health = make_http(handler)
    f = await http.get_bytes("/day.zip", expect_404=True)
    assert f.data == b"PK\x03\x04zip" and f.evidence.provider == "vision"
    h = hstate(health)
    assert (h["calls"], h["failures"], h["status"]) == (1, 0, "ok") and h["last_ok_at"] is not None
