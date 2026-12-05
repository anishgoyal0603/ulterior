"""
Regression tests for the nineteenth code review (December 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import re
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


def _state(step, text="", price=None, line_items=None, buttons=None, links=None):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=[], buttons=buttons or [], links=links or [],
                     full_text=text, urgency_phrases_found=[p for p in URGENCY_PATTERNS
                                                            if re.search(p, text, re.IGNORECASE)],
                     raw_html="", price_currency="₹")


def _saas(*labels):
    from test_review_round15 import _saas as s
    return s(*labels)


def _sneaking(*labels):
    from test_review_round15 import _sneaking as s
    return s(*labels)


# ================================================================ 1. idempotency TOCTOU

def test_a_reused_key_whose_audit_failed_is_checked_like_a_new_audit(monkeypatch):
    """The key's audit failed: the new audit must still be verified and
    counted. The pre-lock lookup is gone; the lookup inside the lock decides."""
    from app import keys
    from app.main import app
    from app.middleware import limiter
    init_db()
    monkeypatch.setattr(config, "REQUIRE_DOMAIN_VERIFICATION", True)
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr(config, "MAX_ACTIVE_AUDITS_PER_ORG", 100)
    monkeypatch.setattr(config, "MAX_AUDITS_PER_ORG_PER_DAY", 1)
    limiter.reset()
    org = "toctou" + uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        key, _ = keys.create_key(db, org, "org_admin", "t")
    c = TestClient(app, raise_server_exceptions=False)
    body = {"adapter_name": "ecommerce_clean_demo"}
    first = c.post("/audits", json=body, headers={"X-API-Key": key, "Idempotency-Key": "k1"})
    assert first.status_code == 200, first.text
    # Retry while it exists: the same audit, not counted again.
    again = c.post("/audits", json=body, headers={"X-API-Key": key, "Idempotency-Key": "k1"})
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    # It fails; the same key now makes a NEW audit, which is held to the limit.
    with SessionLocal() as db:
        db.get(models.AuditJob, first.json()["id"]).status = "failed"
        db.commit()
    retry = c.post("/audits", json=body, headers={"X-API-Key": key, "Idempotency-Key": "k1"})
    assert retry.status_code == 429, retry.text
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "retry_of_existing" not in src


def test_domain_verification_is_never_skipped_for_an_idempotent_request():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    block = src[src.index("def create_audit"):src.index("def get_audit")]
    assert "if config.REQUIRE_DOMAIN_VERIFICATION and payload.target_urls:" in block


# ================================================================ 1. compose

def test_compose_forwards_every_operational_setting():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    api = compose[compose.index("\n  api:"):compose.index("\n  worker:")]
    worker = compose[compose.index("\n  worker:"):compose.index("\n  egress:")]
    for name in ("DELETION_RECORD_DAYS", "USAGE_RECORD_DAYS", "MAX_AUDITS_PER_DOMAIN_PER_DAY",
                 "MAX_AUDITS_PER_ORG_PER_DAY", "MAX_STORED_DEMO_AUDITS", "PUBLIC_DEMO_ENABLED",
                 "REQUIRE_DOMAIN_VERIFICATION"):
        assert f"      {name}: ${{{name}:-" in api, name
    for name in ("MAX_AUDIT_SECONDS", "COST_INR_PER_BROWSER_MINUTE", "COST_INR_PER_GB_STORED_MONTH",
                 "COST_INR_PER_MTOK_IN", "COST_INR_PER_MTOK_OUT"):
        assert f"      {name}: ${{{name}:-" in worker, name


def test_pg_certs_regenerates_a_half_written_pair_with_a_san():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "[ ! -s /certs/server.key ] || [ ! -s /certs/server.crt ]" in compose
    assert 'subjectAltName=DNS:postgres' in compose


# ================================================================ 2. DP-08 wording

@pytest.mark.parametrize("name,page", [("Delivery Fee", "Delivery Fee\nFREE"), ("Delivery Fee", "Delivery Fee\n₹0"),
                                       ("Convenience Fee", "Convenience Fee\n0%"),
                                       ("Delivery Charges", "Delivery\nFREE")])
def test_a_key_value_row_saying_free_is_not_a_disclosed_charge(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is False


@pytest.mark.parametrize("name,page", [("Delivery Fee", "Delivery Fee: ₹40\nFree returns"),
                                       ("Delivery Fee", "Delivery Fee\n₹40"),
                                       ("Delivery Fee", "Inclusive of all taxes + Delivery Fee ₹40"),
                                       ("Delivery Fee", "Incl. GST - Delivery Fee ₹40")])
def test_disclosed_fees_stay_disclosed(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is True


@pytest.mark.parametrize("text", ["Small cart fee on orders under ₹499", "orders below ₹499", "less than ₹499"])
def test_under_and_below_thresholds_are_not_charges(text):
    from detectors.vocab import positive_amounts, strip_non_charge_amounts
    assert positive_amounts(strip_non_charge_amounts(text)) == []


def test_an_mrp_in_its_own_tag_does_not_state_the_total():
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", "Steel bottle ₹399\nM.R.P.\n₹499", 399.0)
    last = _state("c", "Steel bottle ₹399\nDelivery fee ₹49\nPlatform fee ₹51\nTotal ₹499", 499.0,
                  line_items=[{"name": "Steel bottle", "price": 399.0}, {"name": "Delivery fee", "price": 49.0},
                              {"name": "Platform fee", "price": 51.0}])
    assert len(detect_drip_pricing(FunnelTrace("t", states=[first, last]))) == 1


# ================================================================ 2. free trials and "-free"

@pytest.mark.parametrize("label", ["Start my 7-day free trial (auto-renews monthly)",
                                   "Pro membership — first month free, billed monthly"])
def test_a_trial_that_turns_into_a_plan_is_dp12(label):
    assert len(_saas(label)) == 1


@pytest.mark.parametrize("label", ["Free monthly membership", "Complimentary monthly membership"])
def test_free_plans_are_still_not_charges(label):
    assert _saas(label) == []


@pytest.mark.parametrize("label", ["Add worry-free travel insurance", "Add travel insurance (hassle-free claims)"])
def test_hyphenated_free_does_not_make_an_add_on_free(label):
    assert len(_sneaking(label)) == 1


# ================================================================ 2. DP-07 coverage = detector

def _btn(text):
    return SimpleNamespace(text=text)


def test_dp07_coverage_uses_the_detectors_own_promise_rules():
    from detectors.coverage import assess_coverage

    def status(states):
        return {c["code"]: c for c in assess_coverage(FunnelTrace("t", states=states), [])}["DP-07"]["status"]

    nxt = _state("b", "₹4,999", 4999.0)
    # Excluded "promises": a cart readout, a coupon, an add-on, several fares.
    for buttons in ([_btn("Cart ₹299")], [_btn("Apply ₹50 coupon")], [_btn("Add warranty ₹49")],
                    [_btn("Book ₹4,199"), _btn("Book ₹4,599"), _btn("Book ₹5,050")]):
        assert status([_state("a", "x", 299.0, buttons=buttons), nxt]) == "not_assessed", buttons
    # A real promise on a page with no price of its own still counts.
    assert status([_state("a", "Results", None, buttons=[_btn("Book ₹4,999")]), nxt]) == "not_observed"


# ================================================================ 3. privacy

@pytest.mark.parametrize("text", ["Your PNR status", "Booking reference cannot be changed", "Enter your Order ID number"])
def test_ordinary_words_after_a_reference_label_are_kept(text):
    from app.privacy import redact
    assert redact(text) == text


@pytest.mark.parametrize("text,ref", [("PNR: AB12CD", "AB12CD"), ("PNR ABCDEF", "ABCDEF"),
                                      ("Order ID: od12345678", "od12345678"), ("pin code 452 001", "452 001")])
def test_codes_are_still_redacted(text, ref):
    from app.privacy import redact
    assert ref not in redact(text)


def test_version_and_readme_are_current():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert re.search(r'version="2\.(2[3-9]|[3-9]\d)\.\d+"', src)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Release status (2.17" not in readme


def test_extension_cleanups_are_in_place():
    detect = (ROOT / "extension" / "src" / "detect.js").read_text(encoding="utf-8")
    sub = detect[detect.index("function subscriptionFindings"):]
    sub = sub[:sub.index("\n  }\n")]
    assert "const body = fast(document.body).slice(0, 40000);" not in sub
    assert "C.normalizeQuotes(String(document.body.innerText" in sub
    assert "C.TRIAL_CONVERTS_RE.test(fast(c))" in sub
    assert "(prevEl + \" \" + prevText)" in detect
