"""
Regression tests for the eighth code review (November 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from capture.funnel_walker import FunnelTrace
from capture.state_extractor import ButtonInfo, CheckboxState, PageState

ROOT = Path(__file__).parent.parent


def _state(step, text="", price=None, line_items=None, checkboxes=None, buttons=None, links=None):
    s = PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                  line_items=line_items or [], checkboxes=checkboxes or [], buttons=buttons or [],
                  full_text=text, urgency_phrases_found=[], raw_html="", price_currency="₹")
    if links:
        s.links = links
    return s


def _btn(text):
    return ButtonInfo(text=text, role="neutral", bbox=None, font_size_px=14.0, bg_color="",
                      text_color="", contrast_ratio=21.0)


# ------------------------------------------------------------ 1. DP-07 mini-cart

@pytest.mark.parametrize("label", ["0 item(s) - $0.00", "1 item(s) - ₹299", "Cart ₹299", "My Bag ₹1,200"])
def test_a_header_mini_cart_is_not_a_price_promise(label):
    from detectors.layer1_rules import detect_bait_and_switch
    t = FunnelTrace("t", states=[_state("entry", buttons=[_btn(label)]), _state("cart", price=602.0)])
    assert detect_bait_and_switch(t) == []


def test_a_real_priced_buy_button_is_still_checked():
    from detectors.layer1_rules import detect_bait_and_switch
    t = FunnelTrace("t", states=[_state("r", buttons=[_btn("Book now ₹4,199")]), _state("rev", price=4599.0)])
    assert len(detect_bait_and_switch(t)) == 1


# ------------------------------------------------------------ 2. DP-11 reassurances

@pytest.mark.parametrize("label,flagged", [
    ("Save my card for faster checkout (we do not store your CVV)", False),
    ("Send me WhatsApp order updates (unsubscribe anytime)", False),
    ("Remember me (do not select on a public computer)", False),
    ("Do not send me offers", True),
    ("Unsubscribe me from the newsletter", True),
])
def test_only_an_opt_out_that_negates_the_tick_is_trick_wording(label, flagged):
    from detectors.layer3_language import _offline_trick_wording
    found = _offline_trick_wording(_state("c", checkboxes=[CheckboxState("x", label, True, True)]))
    assert bool(found) is flagged


# ------------------------------------------------------------ 3. DP-08 named charges

@pytest.mark.parametrize("name,page,named", [
    ("Delivery", "Phone Case ₹299. Delivery Rs. 49", True),
    ("Delivery Charges", "Phone Case ₹299. Inclusive of all delivery charges.", False),
    ("Convenience fee", "Including convenience fee", False),
    ("Delivery Fee", "Phone Case ₹299. ₹0 delivery fee", False),
    ("Delivery", "Phone Case ₹299. Delivery is free above ₹499.", False),
    ("Delivery", "Delivery ₹49", True),
])
def test_named_charges(name, page, named):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is named


# ------------------------------------------------------------ 5. totals

@pytest.mark.parametrize("text", ["Order Total ₹457\nOr you pay ₹152/month with No-Cost EMI",
                                  "Total ₹457\nGST Total ₹82", "Total ₹457\nShipping Total ₹49"])
def test_emi_and_component_totals_do_not_replace_the_total(text):
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", text)) == 457.0


# ------------------------------------------------------------ 7. DP-04 partners

@pytest.mark.parametrize("label,fires", [
    ("I accept the Privacy Policy and agree to share my details with payment partners to process this order", False),
    ("I accept the Privacy Policy and agree to share my details with airline partners to issue this ticket", False),
    ("I agree to the Terms of Use and Privacy Policy of Flipkart and its affiliates", False),
    ("I agree to the Terms and to share my data with our partners for offers", True),
    ("I agree to the Terms of Use and to share my data with third-party advertisers", True),
])
def test_transaction_partners_are_lawful_marketing_partners_are_not(label, fires):
    from detectors.layer1_flow import detect_forced_action
    cb = CheckboxState("c", label, False, False, required=True)
    assert bool(detect_forced_action(FunnelTrace("t", states=[_state("c", checkboxes=[cb])]))) is fires


# ------------------------------------------------------------ 10. coverage

def test_an_unitemised_checkout_is_not_assessed_for_drip_pricing():
    from detectors.coverage import assess_coverage
    t = FunnelTrace("t", states=[_state("p", "Item ₹299", price=299.0), _state("c", "Total ₹457", price=457.0)])
    assert next(c for c in assess_coverage(t, []) if c["code"] == "DP-08")["status"] == "not_assessed"


# ------------------------------------------------------------ 12. rogue links, config

def test_executable_links_with_fragments_and_honest_mac_installers():
    from detectors.layer1_flow import detect_rogue_malware_framing
    hidden = SimpleNamespace(href="https://x.test/player.exe#top", text="Watch now")
    honest = SimpleNamespace(href="https://x.test/app.dmg", text="macOS (.dmg)")
    found = detect_rogue_malware_framing(FunnelTrace("t", states=[_state("p", links=[hidden, honest])]))
    quoted = " ".join(str(v.evidence) for v in found)
    assert "player.exe" in quoted and "app.dmg" not in quoted


def test_production_rejects_a_base_url_without_a_host_and_schemeless_origins(monkeypatch):
    from app import config
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("API_KEYS", "team:" + "a" * 40)
    monkeypatch.setenv("ADMIN_API_KEYS", "a" * 40)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/x?sslmode=require")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://")
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "example.com")
    cfg = importlib.reload(config)
    try:
        with pytest.raises(Exception) as e:
            cfg.validate()
        assert "PUBLIC_BASE_URL" in str(e.value) and "CORS_ALLOW_ORIGINS" in str(e.value)
    finally:
        for k in ("APP_ENV", "API_KEYS", "ADMIN_API_KEYS", "DATABASE_URL", "PUBLIC_BASE_URL", "CORS_ALLOW_ORIGINS"):
            monkeypatch.delenv(k, raising=False)
        importlib.reload(config)


# ------------------------------------------------------------ front ends (static)

def test_front_end_fixes_are_in_place():
    detect = (ROOT / "extension" / "src" / "detect.js").read_text(encoding="utf-8")
    assert "b.innerText || b.textContent" in detect and "QTY_CONTROL" in detect
    assert "queue.shift()" in detect and "\\/\\d{5,}\\/buy" in detect
    journey = (ROOT / "extension" / "src" / "journey.js").read_text(encoding="utf-8")
    assert 'several && verdict.kind !== "drip"' in journey
    bg = (ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    assert "!autoRuns(info.url)" in bg
    dash = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    assert "loadReports()]))" in dash
