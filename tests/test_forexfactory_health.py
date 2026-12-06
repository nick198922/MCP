"""ForexFactory's next week answers 404 until it is published (late in the week). Live 2026-12-03 system_health showed
`forexfactory` degraded, 3 failures of 6 calls, all HTTP 404 on ff_calendar_nextweek.json. That 404 is "not published
yet": still data_unavailable for the caller, cached for the TTL, but not a failure in health (and so no false alert)."""

import httpx
import pytest

from tradedesk.alerts.health import evaluate_health
from tradedesk.core.errors import ProviderError
from tradedesk.core.health import HealthRegistry
from tradedesk.core.http import Http
from tradedesk.providers.forexfactory import BASE_URL, NEXT_WEEK, THIS_WEEK, ForexFactory

ROWS = [{"title": "CPI m/m", "country": "USD", "date": "2026-12-10T08:30:00-05:00", "impact": "High"}]


def make_ff(handler, **kw):
    health = HealthRegistry()
    kw.setdefault("backoff_base", 0.0)
    kw.setdefault("retries", 0)
    http = Http("forexfactory", BASE_URL, transport=httpx.MockTransport(handler), health=health, **kw)
    return ForexFactory(http), health


def hstate(health):
    return health.snapshot()["providers"]["forexfactory"]


async def test_next_week_404_is_data_unavailable_cached_and_not_a_failure():
    seen = {"n": 0}

    def handler(req):
        seen["n"] += 1
        return httpx.Response(404, text="Not Found")

    ff, health = make_ff(handler)
    for _ in range(3):
        with pytest.raises(ProviderError) as ei:
            await ff.next_week()
        assert ei.value.reason == "data_unavailable" and "404" in ei.value.detail
    h = hstate(health)
    assert seen["n"] == 1  # cached for the TTL as before: one request
    assert (h["calls"], h["failures"], h["consecutive_failures"], h["status"]) == (1, 0, 0, "ok")
    assert h["last_reason"] is None and h["last_ok_at"] is None  # neither a failure nor a success


async def test_next_week_404_without_cache_counts_each_call_as_answered():
    ff, health = make_ff(lambda req: httpx.Response(404, text="Not Found"), cache_scale=0.0)
    for _ in range(4):
        with pytest.raises(ProviderError) as ei:
            await ff.next_week()
        assert ei.value.reason == "data_unavailable"
    h = hstate(health)
    assert (h["calls"], h["failures"], h["status"]) == (4, 0, "ok")


async def test_this_week_404_is_still_a_failure():
    ff, health = make_ff(lambda req: httpx.Response(404, text="Not Found"))
    with pytest.raises(ProviderError) as ei:
        await ff.this_week()
    assert ei.value.reason == "data_unavailable"
    h = hstate(health)
    assert (h["calls"], h["failures"], h["last_reason"]) == (1, 1, "data_unavailable")


def _raise_connect(req):
    raise httpx.ConnectError("boom", request=req)


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (lambda req: httpx.Response(429, text="slow down"), "rate_limited"),
        (lambda req: httpx.Response(503, text="down"), "backend_error"),
        (lambda req: httpx.Response(403, text="blocked"), "auth"),
        (_raise_connect, "network"),
        (lambda req: httpx.Response(200, text="<html>oops</html>", headers={"content-type": "text/html"}), "backend_error"),
    ],
)
async def test_next_week_other_errors_still_count_as_failures(handler, reason):
    ff, health = make_ff(handler)
    with pytest.raises(ProviderError) as ei:
        await ff.next_week()
    assert ei.value.reason == reason
    h = hstate(health)
    assert (h["calls"], h["failures"], h["last_reason"]) == (1, 1, reason)


async def test_expected_404s_neither_raise_nor_clear_a_health_alert():
    """Only next-week 404s: no alert at all. A real failure streak (this week 503 x3) is announced; next-week 404s
    after it keep the streak (they prove the host answers, not that the calendar is served), so no false recovery;
    the next real success ends it."""
    mode = {"this": "503"}

    def handler(req):
        if req.url.path == NEXT_WEEK:
            return httpx.Response(404, text="Not Found")
        assert req.url.path == THIS_WEEK
        return httpx.Response(503, text="down") if mode["this"] == "503" else httpx.Response(200, json=ROWS)

    ff, health = make_ff(handler, cache_scale=0.0)
    for _ in range(5):
        with pytest.raises(ProviderError):
            await ff.next_week()
    state, fired = evaluate_health(health.snapshot()["providers"], {}, now_ts=1_000)
    assert fired == [] and "forexfactory" not in state  # still good: nothing announced, nothing stored

    for _ in range(3):
        with pytest.raises(ProviderError):
            await ff.this_week()
    state, fired = evaluate_health(health.snapshot()["providers"], state, now_ts=2_000)
    assert [a.metric["bad"] for a in fired] == [True] and hstate(health)["consecutive_failures"] == 3

    for _ in range(3):
        with pytest.raises(ProviderError):
            await ff.next_week()
    h = hstate(health)
    assert (h["consecutive_failures"], h["status"], h["last_reason"]) == (3, "down", "backend_error")
    state, fired = evaluate_health(health.snapshot()["providers"], state, now_ts=4_000)
    assert fired == [] and state["forexfactory"].bad  # no false "знову працює"

    mode["this"] = "ok"
    assert (await ff.this_week()).data == ROWS
    state, fired = evaluate_health(health.snapshot()["providers"], state, now_ts=6_000)
    assert [a.metric["bad"] for a in fired] == [False] and hstate(health)["status"] == "ok"


async def test_default_404_unchanged_for_other_calls():
    health = HealthRegistry()
    http = Http("x", "https://example.test", transport=httpx.MockTransport(lambda r: httpx.Response(404)), health=health)
    with pytest.raises(ProviderError) as ei:
        await http.get_json("/a", ttl=10)
    assert ei.value.reason == "data_unavailable"
    assert health.snapshot()["providers"]["x"]["failures"] == 1
