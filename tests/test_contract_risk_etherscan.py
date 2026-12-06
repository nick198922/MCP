"""contract_risk open_source cross-check with Etherscan V2 verified source (contract/getsourcecode).

Etherscan bodies are the DOCUMENTATION-DERIVED samples in tests/fixtures/etherscan_v2_docs_2026-11-19.json behind
httpx.MockTransport; the key is a test-only dummy that must never reach the envelope."""

import copy
import json

import httpx
from mcp import Client

from test_contract_risk import (
    ES_TEST_KEY,
    ES_UNVERIFIED,
    ES_VERIFIED,
    NOW,
    SHIB,
    SHIB_BODY,
    by_name,
    call,
    clean_token,
    make_server,
)
from test_contract_risk_solana import JUP, JUP_PAIRS
from test_contract_risk_solana import LIVE as SOL_LIVE
from tradedesk.analytics import contract_risk as cr

IMPL = "0x" + "4" * 40


def es_body(base, **item):
    body = copy.deepcopy(base)
    body["result"][0] |= item
    return body


def shib_body(**token):
    body = copy.deepcopy(SHIB_BODY)
    body["result"][SHIB] |= token
    return body


def merged(token, es_item):
    es = cr.parse_etherscan_source(es_item) if es_item is not None else None
    return cr.cross_check_source(cr.assess(token, now=NOW), es)


def no_key_anywhere(env):
    assert ES_TEST_KEY not in json.dumps(env)
    assert all("apikey" not in e["args"] for e in env["evidence"])


# ---------- pure analytics ----------


def test_parse_reads_only_explicit_answers():
    assert cr.parse_etherscan_source(ES_VERIFIED["result"][0]) == {"verified": True, "proxy": False, "implementation": None}
    assert cr.parse_etherscan_source(ES_UNVERIFIED["result"][0])["verified"] is False
    proxy = es_body(ES_VERIFIED, Proxy="1", Implementation="0x" + "Ab" * 20)["result"][0]
    assert cr.parse_etherscan_source(proxy) == {"verified": True, "proxy": True, "implementation": "0x" + "ab" * 20}
    assert cr.parse_etherscan_source(es_body(ES_VERIFIED, Implementation="not an address")["result"][0])["implementation"] is None
    # Shapes that are neither Etherscan's verified nor its "not verified" answer stay unknown, never pass or fail.
    for item in (
        {},
        None,
        "x",
        {"SourceCode": "", "ABI": "[]"},
        {"SourceCode": "contract A {}", "ABI": cr.NOT_VERIFIED_ABI},
        {"SourceCode": "contract A {}"},
        {"SourceCode": None, "ABI": cr.NOT_VERIFIED_ABI},
    ):
        assert cr.parse_etherscan_source(item)["verified"] is None, item


def test_agree_pass():
    res = merged(clean_token(), ES_VERIFIED["result"][0])
    c = by_name(res)["open_source"]
    assert c["verdict"] == "pass" and c["severity"] == "critical"
    assert c["sources"] == {"goplus": {"verdict": "pass", "value": True}, "etherscan": {"verdict": "pass", "value": True}}
    assert res["source_verification"] == {
        "provider": "etherscan",
        "available": True,
        "disagreements": [],
        "verified": True,
        "proxy": False,
        "implementation": None,
    }
    assert res["overall"] == "unknown"  # no honeypot.is here: the cross-checked four cannot pass; open_source can
    assert "open_source" not in res["unknown"]


def test_disagree_goplus_pass_etherscan_not_verified_fails():
    res = merged(clean_token(), ES_UNVERIFIED["result"][0])
    c = by_name(res)["open_source"]
    assert c["verdict"] == "fail" and c["value"] is False
    assert c["detail"].startswith("verdict from Etherscan") and "not verified" in c["detail"]
    assert res["source_verification"]["disagreements"] == [{"check": "open_source", "goplus": ["pass", True], "etherscan": ["fail", False]}]
    assert "open_source" in res["critical_failed"] and res["overall"] == "fail"


def test_disagree_goplus_closed_etherscan_verified_stays_fail():
    res = merged(clean_token(is_open_source="0"), ES_VERIFIED["result"][0])
    c = by_name(res)["open_source"]
    assert c["verdict"] == "fail" and c["value"] is False  # an Etherscan pass never upgrades a GoPlus fail
    assert c["detail"].startswith("verdict from GoPlus")
    assert res["source_verification"]["disagreements"] == [{"check": "open_source", "goplus": ["fail", False], "etherscan": ["pass", True]}]


def test_unknown_is_never_upgraded_and_etherscan_fail_wins():
    c = by_name(merged(clean_token(is_open_source=""), ES_VERIFIED["result"][0]))["open_source"]
    assert c["verdict"] == "unknown"
    res = merged(clean_token(is_open_source=""), ES_UNVERIFIED["result"][0])
    assert by_name(res)["open_source"]["verdict"] == "fail"
    assert res["source_verification"]["disagreements"] == []  # unknown vs fail is not a pass/fail split
    # An unrecognised Etherscan answer is unknown and pulls a GoPlus pass down to unknown (worse verdict).
    res = merged(clean_token(), {"SourceCode": "", "ABI": "[]"})
    assert by_name(res)["open_source"]["verdict"] == "unknown" and res["source_verification"]["verified"] is None


def test_no_etherscan_answer_keeps_goplus_verdict():
    for flag, verdict in (("1", "pass"), ("0", "fail"), ("", "unknown")):
        res = merged(clean_token(is_open_source=flag), None)
        c = by_name(res)["open_source"]
        assert c["verdict"] == verdict, flag
        assert c["sources"]["etherscan"] == {"verdict": "unknown", "value": None}
        assert "rests on GoPlus alone" in c["detail"]
        assert res["source_verification"]["available"] is False and res["source_verification"]["verified"] is None


# ---------- MCP tool ----------


async def test_tool_agree_sends_chain_id_and_lower_case_address():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=copy.deepcopy(ES_VERIFIED))

    srv = make_server(es_handler=handler)
    env = await call(srv, "contract_risk", chain="eth", address="0x95aD61b0a150d79219dCF64E1E6Cc01f0B64C4cE")
    assert env["ok"] is True and env["missing"] == []
    p = seen[0].url.params
    assert (p["chainid"], p["module"], p["action"], p["address"]) == ("1", "contract", "getsourcecode", SHIB)
    assert p["apikey"] == ES_TEST_KEY  # reaches the request ...
    no_key_anywhere(env)  # ... but never the envelope
    c = by_name(env["data"])["open_source"]
    assert c["verdict"] == "pass" and c["sources"]["etherscan"]["verdict"] == "pass"
    assert env["data"]["source_verification"]["available"] is True
    assert not any("Etherscan" in w and "disagree" in w for w in env["warnings"])
    # bsc maps to Etherscan chain id 56.
    await call(srv, "contract_risk", chain="bsc", address=SHIB)
    assert seen[1].url.params["chainid"] == "56"


async def test_tool_disagree_not_verified_fails_and_warns():
    srv = make_server(es_handler=lambda req: httpx.Response(200, json=copy.deepcopy(ES_UNVERIFIED)))
    env = await call(srv, "contract_risk", chain="ethereum", address=SHIB)
    d = env["data"]
    assert env["ok"] is True and by_name(d)["open_source"]["verdict"] == "fail"
    assert "open_source" in d["critical_failed"] and d["overall"] == "fail"
    assert any("GoPlus and Etherscan disagree on open_source" in w and "worse verdict" in w for w in env["warnings"])


NOT_VERIFIED_HINT = "only Etherscan's own verification database"


def hints(env):
    return [w for w in env["warnings"] if NOT_VERIFIED_HINT in w]


async def test_description_states_not_verified_scope():
    # The tool description carries the same scope caveat as the warning, so a model reads it before calling.
    async with Client(make_server()) as c:
        desc = {t.name: t.description for t in (await c.list_tools()).tools}["contract_risk"]
    assert NOT_VERIFIED_HINT in desc
    assert "Sourcify" in desc and "check other verifiers by hand" in desc


async def test_tool_not_verified_hint_once_with_and_without_disagreement():
    # Etherscan's explicit "not verified" covers only its own database: one hint, whether GoPlus says open
    # (a pass vs fail split) or closed (both fail, no disagreement).
    for flag in ("1", "0"):
        srv = make_server(
            goplus_handler=lambda req, f=flag: httpx.Response(200, json=shib_body(is_open_source=f)),
            es_handler=lambda req: httpx.Response(200, json=copy.deepcopy(ES_UNVERIFIED)),
        )
        env = await call(srv, "contract_risk", chain="ethereum", address=SHIB)
        assert by_name(env["data"])["open_source"]["verdict"] == "fail", flag
        found = hints(env)
        assert len(found) == 1, (flag, env["warnings"])
        assert "by hand" in found[0] and "may" in found[0]
        assert "treat the code as closed" in found[0]
        split = env["data"]["source_verification"]["disagreements"] != []
        assert split is (flag == "1")


async def test_tool_not_verified_hint_absent_without_explicit_not_verified():
    for handler in (
        lambda req: httpx.Response(200, json=copy.deepcopy(ES_VERIFIED)),  # verified
        lambda req: httpx.Response(503, text="down"),  # no answer
        lambda req: httpx.Response(200, json=es_body(ES_VERIFIED, SourceCode="", ABI="[]")),  # unrecognised
    ):
        env = await call(make_server(es_handler=handler), "contract_risk", chain="ethereum", address=SHIB)
        assert hints(env) == [], env["warnings"]
    env = await call(make_server(es_key=None), "contract_risk", chain="ethereum", address=SHIB)  # no key
    assert hints(env) == [], env["warnings"]


async def test_tool_disagree_goplus_closed_source_stays_fail():
    srv = make_server(goplus_handler=lambda req: httpx.Response(200, json=shib_body(is_open_source="0")))
    env = await call(srv, "contract_risk", chain="ethereum", address=SHIB)
    c = by_name(env["data"])["open_source"]
    assert c["verdict"] == "fail" and c["sources"]["etherscan"]["verdict"] == "pass"
    assert any("disagree on open_source" in w for w in env["warnings"])


async def test_tool_without_key_makes_no_request_and_keeps_goplus():
    seen = []
    srv = make_server(es_key=None, es_handler=lambda req: seen.append(req) or httpx.Response(200, json=ES_UNVERIFIED))
    env = await call(srv, "contract_risk", chain="ethereum", address=SHIB)
    assert env["ok"] is True and seen == []
    assert [(m["field"], m["provider"], m["reason"]) for m in env["missing"]] == [("open_source", "etherscan", "config")]
    assert "ETHERSCAN_API_KEY" in env["missing"][0]["detail"]
    c = by_name(env["data"])["open_source"]
    assert c["verdict"] == "pass" and c["sources"]["etherscan"]["verdict"] == "unknown"  # GoPlus alone, as before
    assert env["data"]["source_verification"]["available"] is False
    assert any("rests on GoPlus alone" in w and "ETHERSCAN_API_KEY" in w for w in env["warnings"])


async def test_tool_etherscan_failure_is_neither_pass_nor_fail():
    for handler, reason in (
        (lambda req: httpx.Response(503, text="down"), None),
        (lambda req: httpx.Response(200, json={"status": "0", "message": "NOTOK", "result": "Invalid API Key"}), "auth"),
        (lambda req: httpx.Response(200, json={"status": "1", "message": "OK", "result": []}), "backend_error"),
    ):
        for flag, verdict in (("1", "pass"), ("0", "fail")):
            srv = make_server(es_handler=handler, goplus_handler=lambda req, f=flag: httpx.Response(200, json=shib_body(is_open_source=f)))
            env = await call(srv, "contract_risk", chain="ethereum", address=SHIB)
            assert env["ok"] is True
            miss = [m for m in env["missing"] if m["provider"] == "etherscan"]
            assert len(miss) == 1 and miss[0]["field"] == "open_source" and miss[0]["reason"] != "config"
            if reason:
                assert miss[0]["reason"] == reason
            c = by_name(env["data"])["open_source"]
            assert c["verdict"] == verdict and c["sources"]["etherscan"] == {"verdict": "unknown", "value": None}
            assert env["data"]["source_verification"]["disagreements"] == []
            no_key_anywhere(env)


async def test_tool_proxy_claims_only_the_queried_address():
    body = es_body(ES_VERIFIED, Proxy="1", Implementation=IMPL)
    env = await call(make_server(es_handler=lambda req: httpx.Response(200, json=body)), "contract_risk", chain="eth", address=SHIB)
    sv = env["data"]["source_verification"]
    assert sv["verified"] is True and sv["proxy"] is True and sv["implementation"] == IMPL
    c = by_name(env["data"])["open_source"]
    assert c["verdict"] == "pass" and "implementation" in c["detail"] and "not checked" in c["detail"]
    assert any("proxy" in w and "implementation's source is not checked" in w for w in env["warnings"])


async def test_tool_solana_never_calls_etherscan():
    seen = []

    def goplus(req):
        solana = req.url.path.endswith("/solana/token_security")
        return httpx.Response(200, json=copy.deepcopy(SOL_LIVE["jup"] if solana else SHIB_BODY))

    srv = make_server(
        goplus_handler=goplus,
        dex_handler=lambda req: httpx.Response(200, json=JUP_PAIRS),
        es_handler=lambda req: seen.append(req) or httpx.Response(200, json=copy.deepcopy(ES_VERIFIED)),
    )
    # A Solana call never reaches Etherscan (no per-token contract code; open_source is in not_checked) ...
    env = await call(srv, "contract_risk", chain="sol", address=JUP)
    assert env["ok"] is True and seen == [] and "source_verification" not in env["data"]
    assert "etherscan" not in {e["provider"] for e in env["evidence"]} | {m["provider"] for m in env["missing"]}
    assert "open_source" in env["data"]["not_checked"]
    # ... while an EVM call on the same server does, so the spy is wired.
    env = await call(srv, "contract_risk", chain="ethereum", address=SHIB)
    assert len(seen) == 1 and env["data"]["source_verification"]["available"] is True
