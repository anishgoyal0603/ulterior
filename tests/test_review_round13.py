"""
Regression tests for the thirteenth code review (November 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import re
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from capture.funnel_walker import FunnelTrace
from capture.state_extractor import CheckboxState, PageState, URGENCY_PATTERNS

ROOT = Path(__file__).parent.parent


def _state(step, text="", price=None, line_items=None, checkboxes=None):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=checkboxes or [], buttons=[],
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


# ------------------------------------------------------------ 1.1 several products

def test_a_second_product_is_not_a_hidden_charge():
    first = _state("p", "Wireless Headphones ₹2,999", 2999.0)
    last = _state("c", "2 items\nWireless Headphones ₹2,999\nUSB-C Cable ₹199\nTotal: ₹3,198", 3198.0,
                  line_items=[{"name": "Wireless Headphones", "price": 2999.0}, {"name": "USB-C Cable", "price": 199.0}])
    assert _drip(first, last) == []


def test_a_fee_on_a_multi_product_basket_is_still_reported_alone():
    first = _state("p", "Wireless Headphones ₹2,999", 2999.0)
    last = _state("c", "Wireless Headphones ₹2,999\nUSB-C Cable ₹199\nPlatform fee ₹49\nTotal: ₹3,247", 3247.0,
                  line_items=[{"name": "Wireless Headphones", "price": 2999.0}, {"name": "USB-C Cable", "price": 199.0},
                              {"name": "Platform fee", "price": 49.0}])
    v = _drip(first, last)
    assert len(v) == 1 and v[0].evidence["hidden_amount"] == 49.0
    assert v[0].evidence["undisclosed_line_items"] == ["Platform fee"]


# ------------------------------------------------------------ 1.2 component totals

@pytest.mark.parametrize("text,total", [
    ("Total Base Fare: ₹4,599\nAirline Taxes & Fees: ₹650\nSubtotal: ₹5,249", 5249.0),
    ("Total Item Price ₹1,299\nDelivery ₹49\nSubtotal ₹1,348", 1348.0),
    ("Total Product Price ₹999\nTotal: ₹1,048", 1048.0),
    ("Total Base Fare ₹4,599", 4599.0),            # nothing better stated: still a fallback
])
def test_component_totals_rank_below_a_real_total(text, total):
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", text)) == total


# ------------------------------------------------------------ 1.3 unpriced preferences

@pytest.mark.parametrize("label", ["Add GSTIN for tax credit", "Add GST details",
                                   "Add this address to my address book", "Include gift message",
                                   "Enrol in loyalty membership (no fee)",
                                   "Free Priority Shipping (₹49 value)", "Complimentary Gift (₹99 worth)"])
def test_unpriced_preferences_are_not_paid_extras(label):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    assert detect_basket_sneaking_and_prechecked(FunnelTrace("t", states=[_state("c", checkboxes=[_box(label)])])) == []


@pytest.mark.parametrize("label", ["Add travel insurance", "Add an extended warranty", "Include a tip for the rider"])
def test_real_unpriced_extras_still_count(label):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    assert len(detect_basket_sneaking_and_prechecked(FunnelTrace("t", states=[_state("c", checkboxes=[_box(label)])]))) == 1


# ------------------------------------------------------------ 2.1 fee name variants

@pytest.mark.parametrize("name,page,named", [
    ("Delivery Charges", "Phone Case ₹299. Delivery ₹49", True),
    ("Platform Fees", "Phone Case ₹299. Platform Fee ₹20", True),
    ("Delivery Charges", "Phone Case ₹299. Inclusive of all delivery charges.", False),
    ("Delivery Charges", "Phone Case ₹299. Free delivery", False),
])
def test_a_fee_named_up_front_under_a_shorter_name(name, page, named):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is named


def test_delivery_charges_disclosed_as_delivery_is_not_drip():
    first = _state("p", "Phone Case ₹299. Delivery ₹49", 299.0)
    last = _state("c", "Phone Case ₹299\nDelivery Charges ₹49\nTotal ₹348", 348.0,
                  line_items=[{"name": "Phone Case", "price": 299.0}, {"name": "Delivery Charges", "price": 49.0}])
    assert _drip(first, last) == []


# ------------------------------------------------------------ 2.2 DP-12 peers

def test_a_zero_setup_fee_does_not_make_a_paid_plan_free():
    from detectors.layer1_flow import detect_saas_billing
    monthly = _box("Monthly Plan — ₹199/month", True, "m", "plan", "radio")
    annual = _box("Annual Plan — ₹0 setup fee, ₹1,999/year", False, "a", "plan", "radio")
    assert detect_saas_billing(FunnelTrace("t", states=[_state("c", checkboxes=[monthly, annual])])) == []


# ------------------------------------------------------------ 3. proxy, dashboard

@pytest.mark.parametrize("target", ["example.com", "example.com:abc", "[::1"])
def test_a_connect_without_a_port_gets_a_400(target):
    from capture.egress_proxy import EgressProxy
    proxy = EgressProxy(resolver=lambda h, p: ["93.184.216.34"], ip_allowed=lambda ip: True)
    proxy.start()
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as s:
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        assert " 400 " in s.recv(200).decode("latin-1", "replace")


def test_front_end_fixes_are_in_place():
    detect = (ROOT / "extension" / "src" / "detect.js").read_text(encoding="utf-8")
    assert "nonChargeStripped(labelTextFor(el, true))" in detect and "INCL_NOTE_RE" in detect
    assert "(?:worth|value)\\b/gi" in detect and "no\\s+fees?" in detect
    core = (ROOT / "extension" / "src" / "core.js").read_text(encoding="utf-8")
    assert "gstin|gst\\s+(?:details|number|no\\.?)|address\\s+book" in core
    assert "(?:add|include)\\s+(?:this\\s+|an?\\s+|the\\s+|my\\s+)?" in core
    popup = (ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    nulled = popup[popup.index("if (!results) {"):]
    assert '$("scan").disabled = false;' in nulled[:600]
    content = (ROOT / "extension" / "src" / "content.js").read_text(encoding="utf-8")
    assert "cur.sec > expected + 3" in content
    dash = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    boot = dash[dash.index("async function boot()"):]
    assert boot.index("const gen = workspaceGeneration;") < boot.index("showConnectionError(failed.reason)")
    assert "?v=20261127" not in (ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
