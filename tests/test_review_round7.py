"""
Regression tests for the seventh code review (November 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from capture.funnel_walker import FunnelTrace
from capture.state_extractor import ButtonInfo, CheckboxState, DisclosureLabel, PageState

ROOT = Path(__file__).parent.parent


def _state(step, text="", price=None, line_items=None, checkboxes=None, buttons=None, labels=None):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=checkboxes or [], buttons=buttons or [],
                     full_text=text, urgency_phrases_found=[], raw_html="", price_currency="₹",
                     disclosure_labels=labels or [])


def _btn(text):
    return ButtonInfo(text=text, role="neutral", bbox=None, font_size_px=14.0, bg_color="",
                      text_color="", contrast_ratio=21.0)


# ------------------------------------------------------------ 7. totals

@pytest.mark.parametrize("text", ["Subtotal ₹299\nTotal ₹457\nTotal GST ₹82",
                                  "Total: ₹457\nTotal Taxes: ₹82",
                                  "Total ₹457\nTotal fees ₹109"])
def test_a_tax_or_fee_total_below_the_total_is_a_component(text):
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", text)) == 457.0


# ------------------------------------------------------------ 8. named charges

@pytest.mark.parametrize("page,fires", [
    ("Phone Case ₹299. Delivery to 452001.", True),
    ("Phone Case ₹299. Check delivery", True),
    ("Phone Case ₹299. Home delivery", True),
    ("Phone Case ₹299. Doorstep delivery", True),
    ("Phone Case ₹299 + Delivery ₹49", False),
    ("Phone Case ₹299. Delivery ₹49 extra", False),
    ("Phone Case ₹299. Delivery charges apply", False),
    ("Phone Case ₹299. ₹49 delivery", False),
])
def test_delivery_is_disclosed_only_with_a_price_or_charge_wording(page, fires):
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", page, price=299.0)
    last = _state("c", "Phone Case ₹299\nDelivery ₹49\nTotal ₹348", price=348.0,
                  line_items=[{"name": "Phone Case", "price": 299.0}, {"name": "Delivery", "price": 49.0}])
    assert bool(detect_drip_pricing(FunnelTrace("t", states=[first, last]))) is fires


# ------------------------------------------------------------ 9. DP-04

def test_order_updates_by_sms_are_transactional():
    from detectors.layer1_flow import detect_forced_action
    cb = CheckboxState("s", "I accept the Terms and Conditions to receive order updates via SMS",
                       False, False, required=True)
    assert detect_forced_action(FunnelTrace("t", states=[_state("c", checkboxes=[cb])])) == []
    promo = CheckboxState("p", "I accept the Terms and Conditions and to receive offers via SMS",
                          False, False, required=True)
    assert len(detect_forced_action(FunnelTrace("t", states=[_state("c", checkboxes=[promo])]))) == 1


# ------------------------------------------------------------ 10. DP-07

@pytest.mark.parametrize("button", ["Apply ₹50 coupon", "Earn ₹50 rewards", "Redeem ₹100 voucher"])
def test_coupon_and_reward_buttons_are_not_a_bait(button):
    from detectors.layer1_rules import detect_bait_and_switch
    t = FunnelTrace("t", states=[_state("p", price=299.0, buttons=[_btn("Add to Cart"), _btn(button)]),
                                 _state("c", price=299.0)])
    assert detect_bait_and_switch(t) == []


# ------------------------------------------------------------ 11. DP-05 heading

def test_a_subscribe_heading_does_not_shift_the_footer_button():
    from detectors.layer1_flow import _first_commitment_state
    text = ("Prime Video ₹99/month\n" + "x " * 200 + "\nSubscribe\nEnter your email address below so we can send "
            "you store news, new arrivals and our weekly newsletter.\nSubscribe")
    assert _first_commitment_state(FunnelTrace("t", states=[_state("p", text, buttons=[_btn("Subscribe")])]))[0] is None


# ------------------------------------------------------------ 12. DP-02 worth

@pytest.mark.parametrize("label", ["Complimentary Gift Wrap (worth ₹99)", "Free Insurance (worth ₹199)"])
def test_a_free_perk_with_a_worth_is_not_basket_sneaking(label):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    cb = CheckboxState("g", label, True, True)
    assert detect_basket_sneaking_and_prechecked(FunnelTrace("t", states=[_state("c", checkboxes=[cb])])) == []


# ------------------------------------------------------------ 13. DP-09 tier

def test_one_strong_sponsored_signal_is_indicative():
    from detectors.layer2_visual import detect_disguised_ad_disclosure
    faint_only = DisclosureLabel(text="Sponsored", font_size_px=14.0, contrast_ratio=2.0, bbox=None)
    both = DisclosureLabel(text="Sponsored", font_size_px=9.0, contrast_ratio=2.0, bbox=None)
    v = detect_disguised_ad_disclosure(FunnelTrace("t", states=[_state("p", labels=[faint_only])]))
    assert v and v[0].evidence["evidence_tier"] == "indicative"
    v = detect_disguised_ad_disclosure(FunnelTrace("t", states=[_state("p", labels=[both])]))
    assert v and v[0].evidence["evidence_tier"] == "corroborated"


# ------------------------------------------------------------ 3. server guilt pattern

def test_dont_miss_out_needs_mind_to_be_shaming():
    from detectors.layer3_language import _offline_confirm_shaming
    assert _offline_confirm_shaming(["Don't miss out on deals"]) == []
    assert _offline_confirm_shaming(["No thanks, I don't mind missing out"])


# ------------------------------------------------------------ front ends (static)

def test_front_end_fixes_are_in_place():
    detect = (ROOT / "extension" / "src" / "detect.js").read_text(encoding="utf-8")
    assert "CHECKOUT_WORDS" not in detect and "PRODUCT_ROUTE_RE" in detect
    assert "effectiveOpacity(el) > 0.05" in detect and "REFUSAL_RE" in detect
    assert "WORTH_RE" in detect and 'tier: twoSignals ? "corroborated" : "indicative"' in detect
    popup = (ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    assert 'if ($("report").hidden) $("report-preview").hidden = true;' in popup
    dash = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    assert "loadAdapters().then(() => Promise.all([loadDashboard({keepSelection: true}), loadReports()]))" in dash
