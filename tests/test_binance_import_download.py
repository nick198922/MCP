"""`scripts/binance_import.py fetch`: the prepared trade-history file is downloaded through `core.http.Http`
(invariant 2), so it gets the same redirect guard as the providers: at most MAX_REDIRECTS https hops to public hosts,
a refused redirect or an HTTP error is reported and nothing is saved (item 598, review
docs/reviews/2026-12-09-redirect-hardening-core.md, "Що перевірено самостійно"). No network: a fake signed client and
an httpx.MockTransport."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import binance_import as bn  # noqa: E402

URL = "https://bin-prod-user-rebate-bucket.example/download?id=1"


class FakeBinance:
    def fapiPrivateGetTradeAsynId(self, params):  # noqa: N802 (ccxt's name)
        assert params == {"downloadId": "777"}
        return {"status": "completed", "url": URL}


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(bn, "STATE", tmp_path)
    monkeypatch.setattr(bn, "client", lambda env: FakeBinance())
    (tmp_path / "downloads.json").write_text(
        json.dumps({"requests": [{"from": "2024-10-19", "to": "2025-10-18", "downloadId": "777", "asked": 1}]})
    )
    return tmp_path


def _transport(hits: list[str], location: str, final: httpx.Response) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        if req.url.host == "bin-prod-user-rebate-bucket.example":
            return httpx.Response(302, headers={"location": location})
        return final

    return httpx.MockTransport(handler)


def test_fetch_follows_redirect_to_storage_and_saves_zip(state, capsys):
    hits: list[str] = []
    body = b"PK\x03\x04archive"
    t = _transport(hits, "https://storage.example/obj?X-Amz-Signature=abc", httpx.Response(200, content=body))
    assert bn.fetch("unused.env", transport=t) == 0
    assert hits == [URL, "https://storage.example/obj?X-Amz-Signature=abc"]
    assert (state / "trades_2024-10-19_2025-10-18.zip").read_bytes() == body
    saved = json.loads((state / "downloads.json").read_text())["requests"][0]
    assert saved["file"] == "trades_2024-10-19_2025-10-18.zip"
    assert f"saved trades_2024-10-19_2025-10-18.zip ({len(body)} bytes)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("location", "final", "reason"),
    [
        ("https://127.0.0.1:8000/mcp", httpx.Response(200, content=b"local page"), "backend_error"),  # refused redirect
        ("https://storage.example/obj", httpx.Response(403, content=b"<Error>AccessDenied</Error>"), "auth"),
    ],
)
def test_fetch_failure_is_reported_and_nothing_saved(state, capsys, location, final, reason):
    hits: list[str] = []
    rc = bn.fetch("unused.env", transport=_transport(hits, location, final))
    assert rc == 1
    assert not list(state.glob("trades_*"))  # an error body is never saved as a trades file
    assert "file" not in json.loads((state / "downloads.json").read_text())["requests"][0]  # fetch retries it later
    assert f"download failed ({reason}" in capsys.readouterr().out
    if reason == "backend_error":
        assert hits == [URL]  # the local target is never requested
