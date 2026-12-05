"""
Regression tests for the seventeenth code review (December 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import re
import socket
import ssl
import sys
import uuid
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import pytest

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


# ================================================================ 1.1 action policy

@pytest.mark.parametrize("method,url,body", [
    ("POST", "https://shop.example/place-order?from=wishlist", "x=1"),
    ("POST", "https://shop.example/checkout/complete?ref=add_to_cart", "x=1"),
    ("POST", "https://shop.example/graphql?src=wishlist", "mutation { placeOrder(id: 1) { id } }"),
])
def test_a_cart_word_in_the_query_does_not_let_a_commit_through(method, url, body):
    from capture.action_policy import decide
    assert decide("read_only", method, url, body=body)


def test_adding_to_the_cart_is_still_allowed():
    from capture.action_policy import decide
    assert decide("read_only", "POST", "https://shop.example/cart/add", body="id=1") is None
    assert decide("read_only", "POST", "https://shop.example/api/add_to_cart", body="id=1") is None


@pytest.mark.parametrize("body", ["number=4111+1111+1111+1111&exp=12%2F30", "pan=4111+1111+1111+1111"])
def test_a_form_encoded_card_number_is_refused(body):
    from capture.action_policy import decide
    for policy in ("read_only", "staging_sandbox"):
        assert decide(policy, "POST", "https://staging.shop.example/pay-step", body=body) == "card data in a request"


def test_card_data_in_a_query_string_is_refused():
    from capture.action_policy import decide
    assert decide("read_only", "GET", "https://shop.example/pay?card_number=4111111111111111", "document",
                  is_navigation=True)
    assert decide("read_only", "GET", "https://shop.example/x?cvv=123", "fetch")
    assert decide("read_only", "GET", "https://shop.example/submit?num=4111+1111+1111+1111", "document",
                  is_navigation=True)
    # A long id on an image is not a card number.
    assert decide("read_only", "GET", "https://cdn.example/i.png?id=4111111111111111", "image") is None


# ================================================================ 1.2 / 1.3 DP-08 lines

@pytest.mark.parametrize("page", ["Phone Case ₹299\nDelivery Fee: ₹40\nFree returns within 7 days",
                                  "Delivery Fee: ₹40 — Free returns", "Delivery Fee: ₹40 (free exchanges)"])
def test_a_disclosed_fee_next_to_a_free_returns_line_is_disclosed(page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge("Delivery Fee", page) is True


def test_a_disclosed_fee_beside_free_returns_is_not_drip():
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", "Phone Case ₹299\nDelivery Fee: ₹40\nFree returns within 7 days", 299.0)
    last = _state("c", "Phone Case ₹299\nDelivery Fee ₹40\nTotal ₹339", 339.0,
                  line_items=[{"name": "Phone Case", "price": 299.0}, {"name": "Delivery Fee", "price": 40.0}])
    assert detect_drip_pricing(FunnelTrace("t", states=[first, last])) == []


@pytest.mark.parametrize("page", ["Phone Case\n₹299\nDelivery to 452001", "₹299\nHome delivery",
                                  "₹299\nStandard delivery"])
def test_the_products_price_on_the_line_above_is_not_the_delivery_price(page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge("Delivery", page) is False


def test_same_line_prices_still_disclose():
    from detectors.layer1_rules import _named_as_a_charge
    for page in ("₹49 standard delivery", "+ ₹49 delivery", "Standard delivery ₹49", "Delivery ₹49"):
        assert _named_as_a_charge("Delivery", page) is True, page


# ================================================================ 1.4 rebates

def _sneaking(*labels):
    from test_review_round15 import _sneaking as s
    return s(*labels)


def _saas(*labels):
    from test_review_round15 import _saas as s
    return s(*labels)


@pytest.mark.parametrize("label", ["Membership rebate -₹50", "Insurance rebate -₹50", "Insurance rebate (- ₹50)"])
def test_a_ticked_rebate_is_not_a_paid_add_on(label):
    assert _sneaking(label) == []


def test_a_promo_credit_beside_a_price_keeps_the_price():
    v = _sneaking("Gift Box ₹199 (-₹50 promo)")
    assert len(v) == 1


def test_a_monthly_rebate_with_a_saving_note_is_not_a_plan():
    assert _saas("Monthly membership rebate -₹50 (save ₹50)") == []
    assert len(_saas("Auto-renew my Pro membership monthly (save ₹100)")) == 1


# ================================================================ 2.1 opt-outs

def test_a_ticked_opt_out_is_trick_wording_not_an_add_on_or_plan():
    assert _sneaking("Do not add Travel Insurance ₹199") == []
    assert _saas("Do not auto-renew my Pro plan ₹499/month") == []
    from detectors.layer3_language import _is_opt_out_label
    assert _is_opt_out_label("Do not add Travel Insurance ₹199")


# ================================================================ 2.3 DP-05 / totals

@pytest.mark.parametrize("text", ["₹149/month. Cancel anytime from your account settings.",
                                  "Cancel at any time", "Cancel online in one click", "How to cancel"])
def test_cancel_anytime_is_a_cancellation_route(text):
    from detectors.layer1_flow import CANCEL_ROUTE_TERMS
    from detectors.vocab import matches_any
    assert matches_any(text, CANCEL_ROUTE_TERMS)


def test_a_payment_offer_on_the_next_line_is_not_the_total():
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", "Order Total\n₹4,599\nYou pay\n₹4,300 (with UPI cashback)")) == 4599.0
    assert _stated_total(_state("c", "Order Total\n₹4,599\nTotal payable\n₹4,599")) == 4599.0


# ================================================================ 2.4 domains

def test_a_trailing_dot_url_normalises():
    from app import domains
    assert domains.normalise("https://shop.example.com./") == "shop.example.com"
    assert domains.validate_domain("https://shop.example.com./x") == "shop.example.com"


def test_a_failed_tls_handshake_closes_its_socket_and_tries_at_most_four(monkeypatch):
    from app import domains
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"93.184.216.{i}", port)) for i in range(1, 20)])
    raws = []

    class Raw:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    def connect(addr, timeout=None, *a, **k):
        r = Raw()
        raws.append(r)
        return r

    class BadContext:
        def wrap_socket(self, raw, server_hostname=None):
            raise ssl.SSLError("handshake failed")

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: BadContext())
    with pytest.raises(Exception):
        domains._http_token("shop.example")
    assert 1 <= len(raws) <= 4 and all(r.closed for r in raws)


def test_a_certificate_error_stops_at_the_first_address(monkeypatch):
    from app import domains
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"93.184.216.{i}", port)) for i in range(1, 4)])
    tried = []

    class Raw:
        def close(self):
            pass

    class BadCert:
        def wrap_socket(self, raw, server_hostname=None):
            raise ssl.SSLCertVerificationError("wrong certificate")

    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout=None, *a, **k: tried.append(addr) or Raw())
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: BadCert())
    with pytest.raises(ssl.SSLCertVerificationError):
        domains._http_token("shop.example")
    assert len(tried) == 1


# ================================================================ 2.5 compose

def test_the_worker_has_shared_memory_and_an_init_process():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    worker = compose[compose.index("\n  worker:"):compose.index("\n  egress:")]
    assert re.search(r"\n    init: true\b", worker)
    assert re.search(r'\n    shm_size: "?1gb"?', worker)


# ================================================================ 3 hygiene

def test_expired_keys_do_not_count_as_usable(monkeypatch):
    from app import keys
    init_db()
    keys._count_cache.update(n=None)
    before = keys.active_key_count(max_age=0)
    with SessionLocal() as db:
        _, row = keys.create_key(db, "exp" + uuid.uuid4().hex[:6], "member", "t")
        row.expires_at = models._utcnow_naive() - timedelta(days=1)
        db.commit()
        key_id = row.key_id
    keys._count_cache.update(n=None)
    try:
        assert keys.active_key_count(max_age=0) == before     # an expired key adds nothing
    finally:
        with SessionLocal() as db:
            db.query(models.ApiKey).filter(models.ApiKey.key_id == key_id).delete()
            db.commit()
        keys._count_cache.update(n=None)


def test_firefox_data_collection_grants_follow_each_switch():
    js = (ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    assert "ext.permissions.remove({ data_collection: firefoxData })" in js
    assert 'holds(["websiteContent"])' in js and 'holds(["browsingActivity"])' in js


def test_readme_no_longer_describes_v2_4_keys_as_current():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "What is in place (version 2.4)" not in readme
    assert "(`API_KEYS=org:key`)" not in readme
    assert "Running the browser worker in its own network, verified on staging." not in readme
