"""
Regression tests for the fourteenth code review (December 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from capture.funnel_walker import FunnelTrace
from capture.state_extractor import CheckboxState, PageState, URGENCY_PATTERNS

ROOT = Path(__file__).parent.parent


def _state(step, text="", price=None, line_items=None, checkboxes=None, buttons=None):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=checkboxes or [], buttons=buttons or [],
                     full_text=text, urgency_phrases_found=[p for p in URGENCY_PATTERNS
                                                            if re.search(p, text, re.IGNORECASE)],
                     raw_html="", price_currency="₹")


def _box(label, checked=True, cid="x", group="", kind="checkbox"):
    cb = CheckboxState(cid, label, checked, checked)
    cb.input_type = kind
    cb.group = group
    return cb


def _drip(first, last):
    from detectors.layer1_rules import detect_drip_pricing
    return detect_drip_pricing(FunnelTrace("t", states=[first, last]))


def _sneaking(*labels):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    boxes = [_box(l, cid=f"b{i}") for i, l in enumerate(labels)]
    return detect_basket_sneaking_and_prechecked(FunnelTrace("t", states=[_state("c", checkboxes=boxes)]))


def _saas(*labels):
    from detectors.layer1_flow import detect_saas_billing
    boxes = [_box(l, cid=f"b{i}") for i, l in enumerate(labels)]
    return detect_saas_billing(FunnelTrace("t", states=[_state("c", checkboxes=boxes)]))


# ------------------------------------------------- 1. products named like extras

@pytest.mark.parametrize("second", ["Premium Phone Case", "Silicone Back Cover", "Express Charger 20W",
                                    "Meal Prep Containers"])
def test_a_product_with_an_add_on_word_in_its_name_is_still_a_product(second):
    first = _state("p", "Smartphone X1 ₹14,999", 14999.0)
    last = _state("c", f"2 items\nSmartphone X1 ₹14,999\n{second} ₹499\nTotal: ₹15,498", 15498.0,
                  line_items=[{"name": "Smartphone X1", "price": 14999.0}, {"name": second, "price": 499.0}])
    assert _drip(first, last) == []


@pytest.mark.parametrize("extra", ["Order Protection", "Extended Warranty", "Gift Wrap", "Device Protection Plan"])
def test_a_hidden_paid_extra_on_a_multi_product_basket_is_still_reported(extra):
    first = _state("p", "Smartphone X1 ₹14,999", 14999.0)
    last = _state("c", f"Smartphone X1 ₹14,999\nPhone Case ₹499\n{extra} ₹99\nTotal: ₹15,597", 15597.0,
                  line_items=[{"name": "Smartphone X1", "price": 14999.0}, {"name": "Phone Case", "price": 499.0},
                              {"name": extra, "price": 99.0}])
    v = _drip(first, last)
    assert len(v) == 1 and v[0].evidence["hidden_amount"] == 99.0, v


# ------------------------------------------------- 2. stem fallback and "— Free"

@pytest.mark.parametrize("name,page", [
    ("Other Charges", "Other ₹20 off with HDFC cards"),
    ("Payment Fee", "Payment ₹20 cashback on UPI"),
    ("Booking Fee", "Booking ₹99 for two"),
    ("Service Charge", "Service ₹49 per visit"),
])
def test_a_generic_stem_alone_does_not_disclose_a_fee(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is False


@pytest.mark.parametrize("name,page", [
    ("Delivery Charges", "Delivery ₹49"),
    ("Platform Fee", "Platform ₹20 extra"),
    ("Convenience Fee", "Convenience fee ₹30"),
    ("Other Charges", "Other charges ₹20 apply"),
])
def test_a_specific_stem_or_a_fee_variant_still_discloses(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is True


@pytest.mark.parametrize("page", ["Delivery — Free", "Delivery – FREE", "Delivery (Free)", "Delivery (₹0)",
                                  "Delivery — included"])
def test_a_fee_stated_free_with_a_dash_or_bracket_is_not_disclosed(page):
    from detectors.layer1_rules import _named_as_a_charge_exactly
    assert _named_as_a_charge_exactly("delivery", page) is False


def test_delivery_shown_free_up_front_then_charged_is_drip():
    first = _state("p", "Kettle ₹457\nDelivery — Free", 457.0)
    last = _state("c", "Kettle ₹457\nDelivery ₹49\nTotal: ₹506", 506.0,
                  line_items=[{"name": "Kettle", "price": 457.0}, {"name": "Delivery", "price": 49.0}])
    v = _drip(first, last)
    assert len(v) == 1 and v[0].evidence["hidden_amount"] == 49.0


# ------------------------------------------------- 3. DP-05 segments, not lines

def test_an_emi_note_on_the_same_line_does_not_hide_the_plan_disclosure():
    from detectors.layer1_flow import _billing_text
    text = "Pro ₹499/month, renews automatically. No-cost EMI on cards"
    out = _billing_text(text)
    assert "₹499/month" in out and "EMI" not in out


def test_a_newsletter_note_on_the_same_line_does_not_hide_the_plan_disclosure():
    from detectors.layer1_flow import _billing_text
    out = _billing_text("Get our newsletter · Plus plan billed monthly")
    assert "billed monthly" in out and "newsletter" not in out
    out = _billing_text("Stay updated with Pro: ₹99/month")
    assert "₹99/month" in out      # a recurring price is never dropped


@pytest.mark.parametrize("text", ["Renewal alerts", "Pro plan with fraud alerts"])
def test_bare_alerts_are_not_a_mailing_list(text):
    from detectors.layer1_flow import NON_COMMITMENT_SUBSCRIBE
    from detectors.vocab import matches_any
    assert matches_any(text, NON_COMMITMENT_SUBSCRIBE) is None


@pytest.mark.parametrize("text", ["Get deal alerts", "Email alerts for restocks", "Restock alerts"])
def test_mail_alerts_still_are(text):
    from detectors.layer1_flow import NON_COMMITMENT_SUBSCRIBE
    from detectors.vocab import matches_any
    assert matches_any(text, NON_COMMITMENT_SUBSCRIBE) is not None


def test_dp05_sees_a_disclosure_that_shares_a_line_with_an_emi_note():
    from detectors.layer1_flow import detect_subscription_trap
    from capture.state_extractor import ButtonInfo
    btn = ButtonInfo(text="Subscribe", role="neutral", bbox=None, font_size_px=14.0, bg_color="",
                     text_color="", contrast_ratio=21.0)
    offer = _state("offer", "StreamBox Pro ₹499/month, renews automatically. No-cost EMI on cards\nSubscribe",
                   499.0, buttons=[btn])
    pay = _state("pay", "Pay ₹499 now\nYour plan renews monthly", 499.0)
    late = [v for v in detect_subscription_trap(FunnelTrace("t", states=[offer, pay]))
            if v.evidence.get("offer_step_disclosed_recurring") is False]
    assert late == []


# ------------------------------------------------- 5. document / policy boxes

@pytest.mark.parametrize("label", ["Email me my travel insurance certificate", "Send me my extended warranty receipt",
                                   "Email me my membership invoice", "I accept the Travel Insurance Policy"])
def test_document_and_policy_boxes_are_not_paid_extras(label):
    assert _sneaking(label) == []


def test_document_boxes_with_a_buying_word_still_count():
    assert len(_sneaking("Add travel insurance and email me the policy")) == 1


def test_a_monthly_invoice_box_is_not_a_repeating_charge():
    assert _saas("Email me my monthly membership invoice") == []


@pytest.mark.parametrize("text,amounts", [
    ("-₹50", []), ("(- ₹50)", []), ("- ₹130", []), ("Rs. 99 cashback -Rs.20", [99.0]),
    ("Fee - ₹49", [49.0]), ("₹49", [49.0]),
])
def test_positive_amounts_ignores_deductions(text, amounts):
    from detectors.vocab import positive_amounts
    assert positive_amounts(text) == amounts


def test_a_credit_alone_is_not_a_priced_extra():
    from detectors.vocab import charges_something
    assert charges_something("Loyalty credit (- ₹50)") is False


# ------------------------------------------------- 4. unpriced recurring plans

@pytest.mark.parametrize("label", ["I agree to auto-renew my Pro membership monthly",
                                   "Auto-renew my subscription every month"])
def test_unpriced_auto_renewing_plans_are_dp12_not_dp02(label):
    assert len(_saas(label)) == 1
    assert _sneaking(label) == []


# ------------------------------------------------- 6. totals and quantities

@pytest.mark.parametrize("text,total", [
    ("Order Total\n₹457 incl. GST", 457.0),
    ("Order Total\n₹457 inclusive of all taxes", 457.0),
    ("Order Total\n₹457 including GST ₹70", 457.0),
    ("Order Total\n₹899 ₹457 incl. taxes", 457.0),
])
def test_a_total_on_its_own_line_with_a_tax_note(text, total):
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", text)) == total


@pytest.mark.parametrize("text", ["Juice 250ml x 6", "Biscuits 70g x 12", "Rice 1 kg x 2", "Juice 250ML x 6"])
def test_a_pack_size_is_not_an_order_quantity(text):
    from detectors.layer1_rules import _quantity
    assert _quantity(text + "\nTotal ₹500") == 1


def test_a_real_multiplier_is_still_a_quantity():
    from detectors.layer1_rules import _quantity
    assert _quantity("Cotton Shirt x 2\nTotal ₹998") == 2


# ------------------------------------------------- 7. cancel at the last moment

def test_a_cancel_that_lands_after_the_check_still_cancels(monkeypatch):
    """The walk finished, the "cancelled?" check said no, and the cancel
    arrived before the fenced "done" write. The job used to stay "running"
    (with cancel_requested set) until the stale-job sweep."""
    from app import models, tasks
    from app.db import SessionLocal, init_db
    init_db()
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="ecommerce_clean_demo", status="running", org="late-cancel",
                              attempts=1, request_json='{"adapter_name": "ecommerce_clean_demo"}')
        db.add(job)
        db.commit()
        jid = job.id
    monkeypatch.setattr(tasks, "walk_funnel", lambda adapter, screenshot_dir=None, should_stop=None:
                        FunnelTrace("t", states=[_state("p", "Lamp ₹299", 299.0)]))
    real_manifest = tasks.build_manifest

    def cancel_now(*a, **kw):
        # Called while the "done" UPDATE is being built: after the check.
        with SessionLocal() as other:
            other.get(models.AuditJob, jid).cancel_requested = 1
            other.commit()
        return real_manifest(*a, **kw)
    monkeypatch.setattr(tasks, "build_manifest", cancel_now)
    tasks._run_job(jid, "ecommerce_clean_demo", None, attempt=1)
    with SessionLocal() as db:
        row = db.get(models.AuditJob, jid)
        assert row.status == "cancelled", row.status
        assert row.completed_at is not None
        assert "Cancelled" in (row.error_message or "")
        assert not row.violations


# ------------------------------------------------- 8. dashboard generations

def test_dashboard_drops_auth_and_errors_from_an_old_workspace():
    js = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    body = js[js.index("async function authFetch"):js.index("function escapeHtml")]
    assert "const gen = workspaceGeneration" in body
    assert re.search(r"if \(gen === workspaceGeneration\) setAuthState\(", body)
    boot = js[js.index("async function boot"):js.index("function connect()")]
    assert "loadCoverage().catch(showConnectionError)" not in boot
    assert re.search(r"loadCoverage\(\)\.catch\(\(e\) => \{ if \(gen === workspaceGeneration\)", boot)
    conn = js[js.index("function connect()"):js.index('document.getElementById("reload").addEventListener')]
    assert re.search(r"finally\(\(\) => \{ if \(gen === workspaceGeneration\) btn\.disabled = false", conn)


# ------------------------------------------------- 9. links in model text

@pytest.mark.parametrize("text", ["Visit HTTPS://evil.example/x now", "go to WWW.evil.com now",
                                  "see Evil-Shop.com today", "open EVIL.COM", "Http://x.y"])
def test_links_in_any_case_are_scrubbed(text):
    from detectors.layer3_language import _URLISH
    assert "[link removed]" in _URLISH.sub("[link removed]", text)


@pytest.mark.parametrize("text", ["ABC Pvt.Ltd", "Mr.Sharma said no", "a Node.js app", "tap decline.In the end"])
def test_ordinary_dotted_words_are_kept(text):
    from detectors.layer3_language import _URLISH
    assert _URLISH.sub("[link removed]", text) == text


# ------------------------------------------------- 10. watchlist page

def test_watchlist_treats_an_error_as_a_failure_and_follows_settings():
    js = (ROOT / "extension" / "watchlist.js").read_text(encoding="utf-8")
    assert "r && !r.error && r.checked !== undefined" in js
    assert 'k === "settings"' in js
    render_tail = js[js.index('$("check-now").hidden = !s.community;'):js.index("let dropsInFlight")]
    assert '$("drops-box").hidden = true' in render_tail


# ------------------------------------------------- 11. hygiene

def test_review_dumps_are_ignored_and_kept_out_of_the_image():
    assert re.search(r"(?m)^audit_dumps/\s*$", (ROOT / ".gitignore").read_text(encoding="utf-8"))
    di = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    for entry in (".git", ".venv", "tests", "audit_dumps", "dist", "*.db"):
        assert entry in di, entry


def test_demo_assets_are_cache_busted_past_september():
    html = (ROOT / "demo" / "index.html").read_text(encoding="utf-8")
    versions = re.findall(r"\?v=(\d{8})", html)
    assert versions and all(v > "20260928" for v in versions), versions
