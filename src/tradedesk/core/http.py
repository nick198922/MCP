"""HTTP client with rate limiting, retries, caching and health tracking.

Every provider talks to its API through `Http`, so failures are classified the same way
(see `errors.REASONS`) and every successful call yields an `Evidence` record.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json as jsonlib
import random
import re
import socket
import time
from collections.abc import Callable
from typing import Any

import httpcore
import httpx

from .cache import TTLCache
from .envelope import Evidence, Fetched
from .errors import ProviderError
from .health import HealthRegistry, redact
from .ratelimit import TokenBucket

_SECRET_KEY = re.compile(r"(?i)(key|token|secret|signature|pass)")
_RETRY_STATUS = {429, 500, 502, 503, 504}
# Failures that happen before a single byte of the request leaves this machine (DNS / TCP / TLS, no free pooled
# connection): the server surely never saw the request, so repeating it cannot duplicate a side effect.
_UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# For APIs that report failures inside an HTTP 200 body (GraphQL `errors`, GoPlus codes): a pure function of the decoded
# body returning None when it is usable, or (reason, detail) when it is a failure. A failure is recorded in health once,
# as an error (never also as a success), its detail is scrubbed like any other, and it is never cached.
BodyCheck = Callable[[Any], tuple[str, str] | None]


class _Absent:
    """A cached HTTP 404 (`data_unavailable`): the resource is not there, which is an answer like any other. Kept for
    the call's own TTL so callers on a timer (snapshot every 10 min, ForexFactory's next week until it is published)
    do not hit the host again and count a new failure each time (with `expect_404` it is not a failure at all, see
    `request_json`). Other failures are never cached."""

    __slots__ = ("detail",)

    def __init__(self, detail: str) -> None:
        self.detail = detail


def _retry_after(resp: httpx.Response) -> str | None:
    """Seconds to wait from a 429: the Retry-After header, else Telegram's body field `parameters.retry_after`."""
    header = resp.headers.get("retry-after")
    if header:
        return header
    try:
        value = resp.json().get("parameters", {}).get("retry_after")
    except (ValueError, AttributeError):
        return None
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _clean_args(params: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (params or {}).items() if not _SECRET_KEY.search(str(k))}


def _header_secrets(headers: dict[str, str] | None) -> tuple[str, ...]:
    """Credentials this client sends in its own headers (`api_key`, `x-cg-demo-api-key`, `Authorization: Bearer <k>`),
    so a venue echoing one back in an error body is scrubbed even when the provider passed no `secrets=`. Only the last
    word of the value (the token after a scheme); shorter than 6 chars is skipped, it would garble ordinary text."""
    out = []
    for name, value in (headers or {}).items():
        if _SECRET_KEY.search(name) or name.lower() == "authorization":
            token = str(value).rsplit(" ", 1)[-1]
            if len(token) >= 6:
                out.append(token)
    return tuple(out)


# Redirect hops per request for a client that follows redirects (a download endpoint -> storage is one hop). httpx's
# default 20 would go past a provider's rate limit, which counts attempts, not hops (review 2026-12-08, N2).
MAX_REDIRECTS = 3


class _RedirectRefused(Exception):
    """A redirect to a target ``_refuse_unsafe_redirect`` does not follow."""


def _short_ipv4(host: str) -> bool:
    """True for an IPv4 address in a form ``ipaddress`` does not parse but the resolver does (``127.1``,
    ``2130706433``, ``0x7f000001``): ``inet_aton`` turns it into an address, so a host-name check would let it through."""
    if not host or not set(host) <= set("0123456789abcdefx."):
        return False
    try:
        ipaddress.ip_address(host)
        return False  # a plain dotted quad: checked as an IP literal
    except ValueError:
        pass
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


# Loopback / link-local names from a stock /etc/hosts (Debian, Ubuntu, macOS) that the ``localhost`` check misses.
_LOCAL_NAMES = frozenset({"localhost.localdomain", "ip6-localhost", "ip6-loopback", "ip6-localnet", "ip6-allnodes", "broadcasthost"})
# Upper bound in seconds on the redirect hook's wait for the resolver; on timeout the name counts as not private and
# httpx's own connect (under the client timeout) decides. The wait is not part of httpx's timeout, so it is also cut to
# the client's connect (else read) timeout (``_resolve_budget``): each of the ``MAX_REDIRECTS`` hops adds at most
# min(5 s, that timeout). The executor thread running ``getaddrinfo`` is not cancelled by the timeout.
_RESOLVE_TIMEOUT = 5.0


def _resolve_budget(timeout: object) -> float:
    """Seconds the hook waits for the resolver, from the request's ``timeout`` extension (httpx puts the client's
    ``{"connect", "read", "write", "pool"}`` there): the connect value, else the read value, when a positive number,
    capped at ``_RESOLVE_TIMEOUT``; otherwise (no extension, both None) ``_RESOLVE_TIMEOUT``."""
    if isinstance(timeout, dict):
        for key in ("connect", "read"):
            value = timeout.get(key)
            if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
                try:
                    return min(float(value), _RESOLVE_TIMEOUT)
                except OverflowError:  # an int too large for a float: no usable client value
                    continue
    return _RESOLVE_TIMEOUT


async def _resolve(host: str, port: int) -> list[str]:
    """Addresses ``host`` resolves to through the system resolver (``/etc/hosts`` first, as the connect will use it)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


_NAT64 = (ipaddress.IPv6Network("64:ff9b::/96"), ipaddress.IPv6Network("64:ff9b:1::/48"))


def _non_global(addr: str) -> bool:
    """True when ``addr`` (an IP string; an IPv6 zone id is dropped) is not a global address, or is an IPv6 form that
    carries a non-global IPv4: mapped (``::ffff:127.0.0.1``), IPv4-compatible (``::127.0.0.1``), NAT64
    (``64:ff9b::7f00:1``), 6to4 (``2002:7f00:1::``) or Teredo; ``is_global`` says True for some of these. A string
    that is not an IP address counts as non-global: nothing vouches for it."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return True
    if not ip.is_global:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return False
    embedded = [ip.ipv4_mapped, ip.sixtofour, ip.teredo[1] if ip.teredo else None]
    if int(ip) >> 32 == 0 or any(ip in net for net in _NAT64):
        embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return any(v4 is not None and not v4.is_global for v4 in embedded)


async def _resolves_non_global(host: str, port: int, wait: float) -> str | None:
    """The first non-global address ``host`` resolves to, else None. A resolver failure or no answer within ``wait``
    seconds is None: the name is not refused here; the connect-time check (``_GuardedBackend``) resolves again and
    connects only to vetted addresses."""
    try:
        addrs = await asyncio.wait_for(_resolve(host, port), wait)
    except (OSError, UnicodeError, TimeoutError):  # asyncio.TimeoutError is TimeoutError since 3.11
        return None
    return next((addr for addr in addrs if _non_global(addr)), None)


class _AddressRefused(_RedirectRefused):
    """A connection ``_GuardedBackend`` does not open (the host resolves to a non-global address); like a refused
    redirect it is the same on every attempt, so ``Http._once`` records ``backend_error`` without a retry."""


_MIN_ATTEMPT = 0.25  # seconds; anyio's happy_eyeballs_delay, the stagger httpcore's own backend used before item 607


def _interleave(addrs: list[str]) -> list[str]:
    """Addresses with the families alternating, starting with the family of the resolver's first answer (RFC 8305
    section 4): ``[v6a, v6b, v4a]`` -> ``[v6a, v4a, v6b]``, so a broken family costs one attempt before the other one."""
    first_v6 = ":" in addrs[0]
    same = [a for a in addrs if (":" in a) == first_v6]
    other = [a for a in addrs if (":" in a) != first_v6]
    out: list[str] = []
    for i in range(max(len(same), len(other))):
        out.extend(group[i] for group in (same, other) if i < len(group))
    return out


def _default_backend() -> httpcore.AsyncNetworkBackend:
    """The backend that opens the socket to an already vetted IP address (tests put a fake one here)."""
    return httpcore.AnyIOBackend()


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """httpcore network backend of a client that follows redirects: resolves the host itself, refuses the connection
    when any address is non-global (``_non_global``), else connects to those exact addresses in resolver order, so the
    socket goes where the check looked (no second lookup between check and connect; TLS still verifies the host name,
    which httpcore passes to ``start_tls`` itself). Covers every connection of the client: the provider's own host and
    each redirect hop. A resolver failure is a connect failure (``httpcore.ConnectError`` -> ``network``, retried like
    any DNS failure), never a pass; the lookup and the connect share the connect timeout.
    The vetted addresses are tried one at a time with the families alternating (``_interleave``); every attempt but
    the last gets at most its share of the time left, ``max(left / attempts_left, 0.25 s)``, so an address that hangs
    (an IPv6 route dropping packets) cannot eat the whole timeout. That replaces anyio's happy eyeballs, which raced
    the addresses 250 ms apart: a blackholed first address now costs its share (half of a 30 s timeout with one AAAA
    and one A record) instead of 250 ms, but the next address still connects. Without a timeout (``None``) each attempt
    is unbounded, as in httpcore; ``Http`` always sets one."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore's AsyncNetworkBackend signature)
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        start = time.monotonic()
        try:
            addrs = list(dict.fromkeys(await asyncio.wait_for(_resolve(host, port), timeout)))
        except TimeoutError:
            raise httpcore.ConnectTimeout(f"resolving {host} timed out") from None
        except (OSError, UnicodeError) as e:
            raise httpcore.ConnectError(f"resolving {host} failed: {e}") from None
        if not addrs:
            raise httpcore.ConnectError(f"{host} resolved to no address")
        bad = next((addr for addr in addrs if _non_global(addr)), None)
        if bad is not None:
            raise _AddressRefused(f"connect to {host} refused (resolves to non-global {bad})")
        last: Exception | None = None
        order = _interleave(addrs)
        for i, addr in enumerate(order):
            left = None if timeout is None else max(timeout - (time.monotonic() - start), 0.0)
            if left is not None and i < len(order) - 1:
                left = min(left, max(left / (len(order) - i), _MIN_ATTEMPT))
            try:
                return await self._inner.connect_tcp(addr, port, timeout=left, local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        assert last is not None
        raise last

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _GuardUnavailable(Exception):
    """httpx/httpcore no longer have the private attributes ``_guarded_transport`` sets the backend through."""


def _guarded_transport() -> httpx.AsyncHTTPTransport:
    """httpx's default transport with ``_GuardedBackend`` under its connection pool (httpx has no public parameter for
    the backend, so this goes through ``_pool._network_backend``). When an httpx/httpcore upgrade renames either
    attribute this raises ``_GuardUnavailable`` (``Http`` turns it into a ``config`` failure: no unguarded client)
    instead of setting a new attribute nobody reads. Such a client does not use an ``HTTPS_PROXY`` from the
    environment (an explicit transport turns env proxies off in httpx): the check needs the direct connection; none of
    our hosts sets a proxy."""
    transport = httpx.AsyncHTTPTransport()
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        raise _GuardUnavailable("httpx internals changed: no AsyncHTTPTransport._pool._network_backend")
    pool._network_backend = _GuardedBackend(_default_backend())
    return transport


def _parse_location(resp: httpx.Response) -> httpx.URL:
    """The redirect target of a 3xx answer, or ``_RedirectRefused`` when the Location is malformed. Reads every part
    httpx reads later in ``Client._build_redirect_request`` (which runs after the response hooks, also with
    ``follow_redirects=False``, to fill ``response.next_request``), so a broken Location fails here, as the provider's
    answer, instead of escaping from ``client.request`` as ``InvalidURL`` / ``idna.IDNAError`` that ``Http._once``
    would file as ``config``. No DNS lookup, no scheme or address policy."""
    try:
        location = httpx.URL(resp.headers["location"])
        no_host = bool(location.scheme) and not location.host
        url = resp.request.url.join(location)
        url.host  # noqa: B018  (decodes punycode: idna.IDNAError, a UnicodeError, on a bad A-label such as ``xn--``)
    except (httpx.InvalidURL, UnicodeError) as e:
        raise _RedirectRefused(f"malformed redirect Location refused ({type(e).__name__}: {e})") from None
    if no_host:
        raise _RedirectRefused("malformed redirect Location refused (scheme without a host)")
    return url


async def _check_location(resp: httpx.Response) -> None:
    """Response hook of a client that does not follow redirects: only ``_parse_location`` (a 3xx is returned to the
    caller, nothing is followed, so the target policy of ``_refuse_unsafe_redirect`` does not apply)."""
    if resp.has_redirect_location:
        _parse_location(resp)


async def _refuse_unsafe_redirect(resp: httpx.Response) -> None:
    """Response hook of a client that follows redirects: only to https, never to localhost, a non-global IP literal
    (the unauthenticated HTTP mode of this server listens on 127.0.0.1) or a short IPv4 form such as ``127.1`` (no
    real storage host is named that way). Nor to a local name from ``/etc/hosts`` (``localhost.localdomain``,
    ``ip6-localhost``, ...) or a name that resolves to any non-global address (``127.0.0.1.nip.io``): the name is
    resolved here, before the hop, for an early and clear refusal; a resolver failure is not a refusal here.
    The hook alone does not close DNS rebinding (a public address here, a private one a moment later at connect) nor
    its fail-open twin (a lookup that fails or times out here, then 127.0.0.1 at connect). These are closed at
    connect time by ``_GuardedBackend``, which ``Http`` puts under a redirect-following client built without its own
    ``transport=``: it resolves once, refuses any non-global address and connects to the vetted one. What remains:
    a client given its own transport (tests, ``scripts/binance_import.py`` under test) has only this hook, and the
    hook-time lookup is a second DNS query per hop (the stub resolver usually caches it). A Location
    httpx cannot parse (``0177.0.0.1``, full-width digits) is refused too: the provider's answer is broken, not our
    configuration, so it must not reach the ``config`` branch of ``Http._once``; ``_parse_location`` does that part
    (``url.host`` decodes punycode and raises ``idna.IDNAError`` on ``xn--``; a Location with a scheme but no host,
    ``https:\\\\127.0.0.1/x`` or ``https:///x``, is refused because ``Client._redirect_url`` would copy in the origin
    host outside this hook and, for the backslash form, fail there with ``InvalidURL``). A relative ``/path`` has no
    scheme, gets its host from the join and is followed."""
    if not resp.has_redirect_location:
        return
    url = _parse_location(resp)
    host = (url.host or "").lower().rstrip(".")
    if _short_ipv4(host):
        raise _RedirectRefused(f"redirect to {url.scheme}://{host} refused (short IPv4 form)")
    if _is_ip_literal(host):
        private = _non_global(host)  # also ``[::127.0.0.1]`` / ``[64:ff9b::7f00:1]``, which ``is_global`` lets through
    else:
        private = host == "localhost" or host.endswith(".localhost")
    if url.scheme != "https" or private:
        raise _RedirectRefused(f"redirect to {url.scheme}://{host} refused (https to a public host only)")
    if host in _LOCAL_NAMES:
        raise _RedirectRefused(f"redirect to https://{host} refused (local host name)")
    if host and not _is_ip_literal(host):
        addr = await _resolves_non_global(host, url.port or 443, _resolve_budget(resp.request.extensions.get("timeout")))
        if addr is not None:
            raise _RedirectRefused(f"redirect to https://{host} refused (resolves to non-global {addr})")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class Http:
    def __init__(
        self,
        provider: str,
        base_url: str,
        *,
        rate: float = 5.0,
        burst: int | None = None,
        timeout: float = 10.0,
        retries: int = 2,
        headers: dict[str, str] | None = None,
        cache: TTLCache | None = None,
        cache_scale: float = 1.0,
        health: HealthRegistry | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        backoff_base: float = 0.4,
        secrets: tuple[str, ...] = (),
        retry_unsent_only: bool = False,
        follow_redirects: bool = False,
    ) -> None:
        self.provider = provider
        # Exact strings (API keys sent in headers) scrubbed from every error detail, before health and ProviderError see it.
        self._secrets = tuple(s for s in (*secrets, *_header_secrets(headers)) if s)
        self._client_args: dict[str, Any] = {
            "base_url": base_url,
            "timeout": timeout,
            # Accept-Encoding pinned: httpx adds "zstd" (or "br") on its own whenever the zstandard (brotli) package is
            # installed, and zstandard is in the dev extra for the research scripts; every provider keeps asking for
            # what it always got.
            "headers": {"User-Agent": "tradedesk-mcp/0.1", "Accept-Encoding": "gzip, deflate", **(headers or {})},
            "transport": transport,
            # Off by default (httpx's own default); on for a download endpoint that answers with a redirect to storage.
            "follow_redirects": follow_redirects,
            "max_redirects": MAX_REDIRECTS,
            # httpx parses a 3xx Location even when it does not follow it (response.next_request): _check_location
            # turns a malformed one into backend_error there too.
            "event_hooks": {"response": [_refuse_unsafe_redirect if follow_redirects else _check_location]},
        }
        self._client_obj: httpx.AsyncClient | None = None
        self._limiter = TokenBucket(rate, burst)
        self._retries = retries
        self._cache = cache if cache is not None else TTLCache()
        self._scale = cache_scale
        self._health = health
        self._backoff = backoff_base
        # For non-idempotent calls (Telegram sendMessage): retry only when the server surely did not act on the request,
        # i.e. a connection that never opened (_UNSENT) or an HTTP 429. A read timeout, a dropped connection or a 5xx
        # after the body went out may mean it was already processed, so those fail at once instead of repeating it.
        self._unsent_only = retry_unsent_only
        if health:
            health.register(provider)

    @property
    def _client(self) -> httpx.AsyncClient:
        """Created on first use and re-created after aclose(), so a server can be restarted in-process
        (MCP sessions come and go; the runtime must survive them). A client that follows redirects and has no transport
        of its own gets a fresh ``_guarded_transport()`` (connect-time address check); every other client is as before.
        If that check cannot be installed the call fails as ``config`` (a ``ProviderError``, so a tool still answers)
        rather than going out unguarded."""
        if self._client_obj is None or self._client_obj.is_closed:
            args = self._client_args
            if args["transport"] is None and args["follow_redirects"]:
                try:
                    args = {**args, "transport": _guarded_transport()}
                except _GuardUnavailable as e:
                    raise self._fail("config", str(e)) from None
            self._client_obj = httpx.AsyncClient(**args)
        return self._client_obj

    async def aclose(self) -> None:
        if self._client_obj is not None and not self._client_obj.is_closed:
            await self._client_obj.aclose()
        self._client_obj = None

    def _unsecret(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, "***")
        return text

    def scrub(self, text: str) -> str:
        """Error text without this client's secrets and without key=value pairs (see `health.redact`), max 200 chars.
        Secrets go first: a length cut before it could leave a prefix of a secret behind."""
        return redact(self._unsecret(text))

    def _fail(self, reason: str, detail: str) -> ProviderError:
        detail = self.scrub(detail)
        if self._health:
            self._health.error(self.provider, reason, detail)
        return ProviderError(self.provider, reason, detail)

    async def _once(
        self, method: str, path: str, params: Any, json: Any, *, raw: bool = False, expect_404: bool = False
    ) -> tuple[Any, float]:
        last: ProviderError | None = None
        for attempt in range(self._retries + 1):
            await self._limiter.acquire()
            t0 = time.perf_counter()
            try:
                resp = await self._client.request(method, path, params=params, json=json)
            except httpx.TimeoutException as e:
                last = ProviderError(self.provider, "network", f"timeout: {type(e).__name__}")
                if self._unsent_only and not isinstance(e, _UNSENT):
                    break
            except (httpx.InvalidURL, httpx.CookieConflict, UnicodeError) as e:
                # Deterministic, before anything is sent, the same on every attempt, so no retry: a broken URL (it may
                # carry an API key, scrubbed by _fail), a bad A-label in our base URL (`xn--`: idna.IDNAError, a
                # UnicodeError) or a non-ASCII header value (UnicodeEncodeError from the lazy client; the message names
                # only codec and positions). A malformed redirect Location (bad A-label, `https:\\host`) is the
                # provider's answer, not ours: the response hook of every client (_refuse_unsafe_redirect when it
                # follows redirects, _check_location when not) parses it first and raises _RedirectRefused
                # (backend_error below). CookieConflict is
                # defensive: httpx 0.28 raises it only from Cookies.get(), never while sending. Not ValueError broadly
                # (UnicodeError is one): it would hide parsing bugs.
                raise self._fail("config", f"{type(e).__name__}: {e}") from None
            except _RedirectRefused as e:
                raise self._fail("backend_error", str(e)) from None  # the same answer on every attempt: no retry
            except httpx.TooManyRedirects as e:
                # A redirect loop (or a chain past MAX_REDIRECTS) repeats on every attempt; each retry would cost up to
                # 1 + MAX_REDIRECTS more requests. An HTTPError, so it must come before the generic branch.
                raise self._fail("backend_error", f"TooManyRedirects: {e}") from None
            except (httpx.HTTPError, httpx.StreamError) as e:
                # StreamError (a RuntimeError, not an HTTPError in httpx) is a body that was consumed or closed early.
                last = ProviderError(self.provider, "network", f"{type(e).__name__}: {e}")
                if self._unsent_only and not isinstance(e, _UNSENT):
                    break
            else:
                ms = (time.perf_counter() - t0) * 1000
                code = resp.status_code
                if code < 400:
                    if raw:
                        return resp.content, ms
                    try:
                        return resp.json(), ms
                    except (ValueError, jsonlib.JSONDecodeError):
                        raise self._fail("backend_error", f"non-JSON response ({resp.headers.get('content-type')})") from None
                snippet = self._unsecret(resp.text)[:160].replace("\n", " ")
                if code in (401, 403):
                    raise self._fail("auth", f"HTTP {code}: {snippet}")
                if code == 402:
                    raise self._fail("provider_tier", f"HTTP 402: {snippet}")
                if code == 404:
                    if expect_404:
                        # Still data_unavailable for the caller (and cached as _Absent), but not a failure in health.
                        if self._health:
                            self._health.answered(self.provider)
                        raise ProviderError(self.provider, "data_unavailable", self.scrub(f"HTTP 404: {snippet}"))
                    raise self._fail("data_unavailable", f"HTTP 404: {snippet}")
                if code not in _RETRY_STATUS:
                    raise self._fail("backend_error", f"HTTP {code}: {snippet}")
                reason = "rate_limited" if code == 429 else "backend_error"
                last = ProviderError(self.provider, reason, f"HTTP {code}: {snippet}")
                if self._unsent_only and code != 429:
                    break  # a 5xx may come after the server already acted on the request
                retry_after = _retry_after(resp)
                if retry_after and retry_after.isdigit() and attempt < self._retries:
                    await asyncio.sleep(min(float(retry_after), 5.0))
                    continue
            if attempt < self._retries:
                # Jitter scales with the base (0.1 s at the default 0.4), so backoff_base=0 means no wait at all.
                await asyncio.sleep(min(self._backoff * (2**attempt) + random.random() * self._backoff / 4, 5.0))
        assert last is not None
        raise self._fail(last.reason, last.detail)

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        ttl: float = 0.0,
        tool: str | None = None,
        args: dict[str, Any] | None = None,
        check: BodyCheck | None = None,
        expect_404: bool = False,
    ) -> Fetched:
        """`expect_404`: a 404 means "not published yet" (ForexFactory's next week), not a broken provider. It still
        raises `data_unavailable` and is cached for the TTL, but health counts it via `answered` (a call, not a
        failure). Every other status, a network error and a non-JSON body are failures as usual."""
        key = (self.provider, method, path, tuple(sorted((params or {}).items())), jsonlib.dumps(json, sort_keys=True))
        eff_ttl = ttl * self._scale

        async def fetch() -> Fetched | _Absent:
            try:
                data, ms = await self._once(method, path, params, json, expect_404=expect_404)
            except ProviderError as e:
                if e.reason == "data_unavailable" and eff_ttl > 0:
                    return _Absent(e.detail)  # already recorded in health once by _once (as a failure or as answered)
                raise
            bad = check(data) if check is not None else None
            if bad is not None:
                raise self._fail(*bad)
            if self._health:
                self._health.ok(self.provider, ms)
            ev = Evidence(
                provider=self.provider,
                tool=tool or path,
                args=args if args is not None else _clean_args(params) | ({"body": json} if json else {}),
                latency_ms=int(ms),
            )
            return Fetched(data, ev)

        if eff_ttl <= 0:
            fetched, from_cache = await fetch(), False  # without a TTL fetch() re-raises a 404 instead of _Absent
        else:
            fetched, from_cache = await self._cache.get_or_fetch(key, eff_ttl, fetch)
        if isinstance(fetched, _Absent):
            raise ProviderError(self.provider, "data_unavailable", fetched.detail)
        if from_cache:
            return Fetched(fetched.data, fetched.evidence.model_copy(update={"cached": True}))
        return fetched

    async def get_json(self, path: str, **kw: Any) -> Fetched:
        return await self.request_json("GET", path, **kw)

    async def post_json(self, path: str, **kw: Any) -> Fetched:
        return await self.request_json("POST", path, **kw)

    async def get_bytes(
        self, path: str, *, params: dict[str, Any] | None = None, tool: str | None = None, expect_404: bool = False
    ) -> Fetched:
        """Raw response body (archives, XML listings). Same limiter, retries, error mapping and health as JSON calls;
        never cached in memory (payloads can be large; callers keep their own file cache). `expect_404` as in
        `request_json` (an archive day before the file series starts or not published yet): still `data_unavailable`
        for the caller and never retried, but health counts it via `answered`, not as a failure."""
        data, ms = await self._once("GET", path, params, None, raw=True, expect_404=expect_404)
        if self._health:
            self._health.ok(self.provider, ms)
        return Fetched(data, Evidence(provider=self.provider, tool=tool or path, args=_clean_args(params), latency_ms=int(ms)))
