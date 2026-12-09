"""The football-data clients of the two Polymarket-sports research scripts follow redirects through `Http`'s own flag.

They used to switch redirects on after construction (``http._client_args["follow_redirects"] = True``), which skipped
the https/public-host hook, so a ``Location: https://127.0.0.1:8000/mcp`` was followed and its body kept as data
(docs/reviews/2026-12-09-redirect-hardening-core.md, item 1). Each script's `stage_fd` runs here against a transport
that redirects every CSV to this server's loopback HTTP mode.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import httpx
import pytest

from tradedesk.core import http as core_http

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import verify_pm_sports_sharp as sharp  # noqa: E402
import verify_pm_sports_step0 as step0  # noqa: E402

LOOPBACK = "https://127.0.0.1:8000/mcp"


def _patched_http(monkeypatch: pytest.MonkeyPatch, module, hits: list[str], *, first_public: bool) -> None:
    """Replace the module's `Http` with one on a MockTransport; keep every argument the script passes (redirect flag
    included), only lift the 1 req/s limit so the test does not wait."""
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        if req.url.host == "127.0.0.1":
            return httpx.Response(200, content=b"secret local page")
        calls["n"] += 1
        if first_public and calls["n"] == 1:  # step0's diagnostic request: a real-looking www -> bare-domain hop
            return httpx.Response(302, headers={"location": "https://football-data.co.uk/mmz4281/2526/E0.csv"})
        return httpx.Response(302, headers={"location": LOOPBACK})

    def make(*args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handler), rate=1000.0, burst=1000, backoff_base=0.0)
        return core_http.Http(*args, **kwargs)

    monkeypatch.setattr(module, "Http", make)
    monkeypatch.setattr(module, "FD_LEAGUES", ("E0", "SP1"))


async def test_sharp_stage_fd_refuses_redirect_to_loopback(monkeypatch, tmp_path):
    hits: list[str] = []
    _patched_http(monkeypatch, sharp, hits, first_public=False)
    monkeypatch.setattr(sharp, "CALIB_SEASONS", ("2324",))
    out = sharp.Out(None)
    await sharp.stage_fd(tmp_path, out)
    assert not any("127.0.0.1" in h for h in hits)
    assert len(hits) == 2  # one request per CSV: refused, not retried
    assert sum("ERROR ProviderError" in s and "refused" in s for s in out.lines) == 2, out.lines
    assert not list((tmp_path / "fd").iterdir())  # nothing from the local page written as a CSV


async def test_step0_stage_fd_refuses_redirect_to_loopback(monkeypatch, tmp_path):
    hits: list[str] = []
    _patched_http(monkeypatch, step0, hits, first_public=True)
    monkeypatch.setattr(step0, "FD_SEASONS", ("2324",))
    out = step0.Out(None)
    await step0.stage_fd(tmp_path, out)
    assert not any("127.0.0.1" in h for h in hits)
    # the diagnostic request shows the redirect without following it, then one refused request per CSV
    assert hits[0] == "https://www.football-data.co.uk/mmz4281/2526/E0.csv" and len(hits) == 3
    assert out.lines[0].startswith("diagnostic GET /mmz4281/2526/E0.csv: HTTP 302, location https://football-data.co.uk/")
    assert sum("ERROR ProviderError" in s and "refused" in s for s in out.lines) == 2, out.lines
    assert not list((tmp_path / "fd").iterdir())


def test_no_script_switches_redirects_on_after_construction():
    """`follow_redirects=True` goes to the `Http` constructor, which also installs the redirect hook; writing the
    private field afterwards follows redirects without it."""
    pattern = re.compile(r"_client_args\s*\[\s*['\"](follow_redirects|event_hooks)['\"]\s*\]\s*=")
    offenders = [
        f"{p.relative_to(ROOT)}:{i}"
        for base in ("scripts", "src")
        for p in (ROOT / base).rglob("*.py")
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert offenders == []
