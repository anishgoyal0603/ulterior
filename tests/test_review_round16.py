"""
Regression tests for the sixteenth code review (December 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import logging
import re
import socket
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import pytest
from fastapi.testclient import TestClient

from app import config, models
from app.db import SessionLocal, init_db
from capture.funnel_walker import FunnelTrace
from capture.state_extractor import PageState, URGENCY_PATTERNS

ROOT = Path(__file__).parent.parent


def _state(step, text="", price=None, line_items=None):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=[], buttons=[],
                     full_text=text, urgency_phrases_found=[p for p in URGENCY_PATTERNS
                                                            if re.search(p, text, re.IGNORECASE)],
                     raw_html="", price_currency="₹")


# ================================================================ 1.1 uvicorn access log

def test_uvicorn_access_lines_still_format_after_redaction():
    from uvicorn.logging import AccessFormatter
    from app.logging_setup import SecretRedactionFilter
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:5000", "GET", "/audits?key=ult_0123456789ab_" + "s" * 43, "1.1", 200), None)
    assert SecretRedactionFilter().filter(rec)
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(rec)
    assert "GET /audits" in line and "200" in line
    assert "s" * 43 not in line


def test_other_loggers_are_still_flattened_and_redacted():
    from app.logging_setup import SecretRedactionFilter
    rec = logging.LogRecord("app", logging.INFO, "", 0, "db %s", ("postgresql://u:hunter2@db/x",), None)
    SecretRedactionFilter().filter(rec)
    assert rec.args == () and "hunter2" not in rec.getMessage()


# ================================================================ 1.3 quantity + two products

def test_a_second_product_is_not_a_hidden_charge_when_another_has_qty_2():
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", "USB-C Cable ₹199", 199.0)
    last = _state("c", "USB-C Cable (Qty: 2) ₹398\nWireless Headphones ₹2,999\nTotal ₹3,397", 3397.0,
                  line_items=[{"name": "USB-C Cable (Qty: 2)", "price": 398.0},
                              {"name": "Wireless Headphones", "price": 2999.0}])
    assert detect_drip_pricing(FunnelTrace("t", states=[first, last])) == []


def test_a_fee_on_such_a_basket_is_still_reported():
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", "USB-C Cable ₹199", 199.0)
    last = _state("c", "USB-C Cable (Qty: 2) ₹398\nWireless Headphones ₹2,999\nPlatform fee ₹49\nTotal ₹3,446",
                  3446.0, line_items=[{"name": "USB-C Cable (Qty: 2)", "price": 398.0},
                                      {"name": "Wireless Headphones", "price": 2999.0},
                                      {"name": "Platform fee", "price": 49.0}])
    v = detect_drip_pricing(FunnelTrace("t", states=[first, last]))
    assert len(v) == 1 and v[0].evidence["hidden_amount"] == 49.0
    assert " each (" not in v[0].explanation


# ================================================================ 1.5 IPv4 first, then fall back

def test_the_verification_fetch_tries_ipv4_first_then_every_address(monkeypatch):
    from app import domains
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1::1", port, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
    tried = []

    def connect(addr, timeout=None, *a, **k):
        tried.append(addr[0])
        raise OSError("unreachable")
    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(OSError):
        domains._http_token("shop.example")
    assert tried == ["93.184.216.34", "2606:2800:220:1::1"]


# ================================================================ 2.1 key id in logs

def test_the_key_id_reaches_the_endpoint_from_a_sync_dependency(monkeypatch):
    from fastapi import Depends, FastAPI
    from app import auth
    from app.logging_setup import current_key_id
    from app.middleware import CorrelationIdMiddleware
    monkeypatch.setattr(auth, "authenticate",
                        lambda c: auth.Caller(key="k1d000000000", org="team", role="member") if c else None)
    mini = FastAPI()
    mini.add_middleware(CorrelationIdMiddleware)

    @mini.get("/who")
    def who(caller=Depends(auth.require_caller)):
        return {"key_id": current_key_id()}

    r = TestClient(mini).get("/who", headers={"X-API-Key": "anything"})
    assert r.status_code == 200 and r.json()["key_id"] == "k1d000000000"


# ================================================================ 2.2 multi-hop redirects

def test_a_two_hop_redirect_out_of_scope_never_reaches_the_other_host(monkeypatch):
    from test_review_round15 import _TwoHosts, _browse
    two_hop = lambda port: (302, {"Location": f"http://127.0.0.1:{port}/hop"}, b"")
    hop = lambda port: (302, {"Location": f"http://localhost:{port}/other2"}, b"")
    s = _TwoHosts({"/two": two_hop, "/hop": hop})

    def actions(page):
        try:
            page.goto(s.verified + "/two")
        except Exception:
            pass
        page.wait_for_timeout(300)
        return page.url

    try:
        guard, url = _browse(monkeypatch, {"verified": ("127.0.0.1",), "sandbox": ()},
                             [s.verified, s.other], actions)
    finally:
        s.close()
    assert ("localhost", "/other2") not in [(h, p) for _, h, p in s.received]
    assert "localhost" not in url
    assert any("not a verified domain" in b for b in guard.blocked), guard.blocked


def test_an_in_scope_redirect_chain_still_arrives(monkeypatch):
    from test_review_round15 import _TwoHosts, _browse
    a = lambda port: (302, {"Location": "/b"}, b"")
    b = lambda port: (301, {"Location": "/c"}, b"")
    c = lambda port: (200, {"Content-Type": "text/html"}, b"<p id=arrived>here</p>")
    s = _TwoHosts({"/a": a, "/b": b, "/c": c})
    try:
        guard, out = _browse(monkeypatch, {"verified": ("127.0.0.1",), "sandbox": ()}, [s.verified, s.other],
                             lambda page: (page.goto(s.verified + "/a"), page.url, page.inner_text("#arrived"))[1:])
    finally:
        s.close()
    assert out[0].endswith("/c") and out[1] == "here"


# ================================================================ 2.3 wording

@pytest.mark.parametrize("name,page", [
    ("Convenience Fee", "Convenience fee: 0%"), ("Convenience Fee", "Convenience fee (0%)"),
    ("Delivery Fee", "Delivery Fee: ₹40 — FREE"), ("Delivery Fee", "Delivery Fee: ₹40 (FREE)"),
    ("Delivery Fee", "Delivery Fee: ₹40 ₹0"),
])
def test_free_or_zero_fees_written_after_the_name_do_not_disclose_a_charge(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is False


def test_a_price_before_the_delivery_tier_discloses_it():
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge("Delivery", "₹49 standard delivery") is True


def test_an_award_on_the_page_does_not_cancel_a_plan_price():
    from detectors.layer1_flow import _recurring_price
    assert _recurring_price("StreamBox Pro ₹499/month — We won Editor's Choice!") is not None
    page = "StreamBox Pro ₹499/month\n" + "x " * 60 + "\nEnter our contest to win prizes"
    assert _recurring_price(page) is not None
    assert _recurring_price("Win ₹500 weekly in our newsletter") is None


# ================================================================ 2.4 logs and LLM client

def test_values_under_secret_named_keys_are_redacted():
    from app.logging_setup import JsonFormatter, SecretRedactionFilter
    rec = logging.LogRecord("app", logging.INFO, "", 0, "payload", (), None)
    rec.payload = {"password": "my-db-password", "x-api-key": "raw-token-value", "nested": {"token": "abc"},
                   "key_id": "abc123def456", "count": 3}
    SecretRedactionFilter().filter(rec)
    line = JsonFormatter().format(rec)
    for secret in ("my-db-password", "raw-token-value", '"abc"'):
        assert secret not in line
    assert "abc123def456" in line and '"count": 3' in line


def test_the_proxy_http_client_is_closed_after_each_call(monkeypatch):
    import anthropic
    import httpx
    from detectors import layer3_language
    closed = []

    class FakeHttp:
        def __init__(self, **kw):
            pass

        def close(self):
            closed.append("http")

    class Fake:
        def __init__(self, **kw):
            self.messages = SimpleNamespace(create=lambda **k: SimpleNamespace(
                content=[SimpleNamespace(text='{"findings": []}')], usage=None))

    monkeypatch.setattr(httpx, "Client", FakeHttp)
    monkeypatch.setattr(anthropic, "Anthropic", Fake)
    monkeypatch.setattr(config, "LLM_PROXY_URL", "http://egress:8899")
    layer3_language._call_anthropic(["No thanks"], [])
    assert closed == ["http"]


# ================================================================ 3 hygiene

def test_an_idempotent_retry_at_the_daily_limit_returns_the_same_audit(monkeypatch):
    from app import keys
    from app.main import app
    from app.middleware import limiter
    init_db()
    monkeypatch.setattr(config, "REQUIRE_DOMAIN_VERIFICATION", True)
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr(config, "MAX_AUDITS_PER_ORG_PER_DAY", 1)
    monkeypatch.setattr(config, "MAX_ACTIVE_AUDITS_PER_ORG", 100)
    limiter.reset()
    org = "idem" + uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        key, _ = keys.create_key(db, org, "org_admin", "t")
    c = TestClient(app, raise_server_exceptions=False)
    body = {"adapter_name": "ecommerce_clean_demo"}
    first = c.post("/audits", json=body, headers={"X-API-Key": key, "Idempotency-Key": "retry-1"})
    assert first.status_code == 200, first.text
    again = c.post("/audits", json=body, headers={"X-API-Key": key, "Idempotency-Key": "retry-1"})
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"], again.text
    other = c.post("/audits", json=body, headers={"X-API-Key": key, "Idempotency-Key": "retry-2"})
    assert other.status_code == 429
    with SessionLocal() as db:
        for j in db.query(models.AuditJob).filter(models.AuditJob.org == org):
            j.status = "cancelled"
        db.commit()


def test_operations_guide_uses_database_keys():
    doc = (ROOT / "docs" / "operations.md").read_text(encoding="utf-8")
    assert "python -m scripts.manage_keys create" in doc and "KEY_PEPPER" in doc
    assert "API_KEYS=team:<team key>" not in doc
    assert "Still to do before customers run audits themselves" not in doc
