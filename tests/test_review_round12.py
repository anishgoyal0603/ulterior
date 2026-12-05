"""
Regression tests for the twelfth code review (November 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from capture.funnel_walker import FunnelTrace
from capture.state_extractor import CheckboxState, PageState, URGENCY_PATTERNS

ROOT = Path(__file__).parent.parent


def _state(step, text="", price=None, line_items=None, checkboxes=None, cur="₹"):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=checkboxes or [], buttons=[],
                     full_text=text, urgency_phrases_found=[p for p in URGENCY_PATTERNS
                                                            if re.search(p, text, re.IGNORECASE)],
                     raw_html="", price_currency=cur)


def _box(label, checked=True, cid="x", group="", kind="checkbox"):
    cb = CheckboxState(cid, label, checked, checked)
    cb.input_type = kind
    cb.group = group
    return cb


def _dp02(*boxes):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    return detect_basket_sneaking_and_prechecked(FunnelTrace("t", states=[_state("c", checkboxes=list(boxes))]))


# ------------------------------------------------------------ 1.1 radio peers

@pytest.mark.parametrize("default,other", [
    ("Saver Fare — ₹4,599", "Flexi Fare (Free cancellation) — ₹5,099"),
    ("Standard Room — ₹3,500", "Flexible Room (free cancellation) — ₹3,900"),
    ("Standard Shipping (₹49)", "I'll take Express Shipping (₹99)"),
])
def test_a_dearer_option_is_not_a_decline_peer(default, other):
    assert _dp02(_box(default, True, "a", "g", "radio"), _box(other, False, "b", "g", "radio")) == []


def test_a_real_no_option_still_makes_the_paid_default_basket_sneaking():
    assert len(_dp02(_box("Trip insurance ₹199", True, "a", "g", "radio"),
                     _box("No, I'll take the risk", False, "b", "g", "radio"))) == 1


def test_decline_choice_wording():
    from detectors.vocab import DECLINE_CHOICE_RE
    assert not DECLINE_CHOICE_RE.search("I'll take Express Shipping")
    assert not DECLINE_CHOICE_RE.search("Free cancellation")
    assert DECLINE_CHOICE_RE.search("I'll take the risk") and DECLINE_CHOICE_RE.search("Free delivery")


# ------------------------------------------------------------ 1.2 unpriced boxes

@pytest.mark.parametrize("label", ["I accept the Data Protection Policy",
                                   "Protect and tokenise my card as per RBI guidelines",
                                   "Email me my warranty certificate"])
def test_unpriced_acknowledgements_are_not_paid_extras(label):
    assert _dp02(_box(label)) == []


@pytest.mark.parametrize("label", ["Add travel insurance", "Donate to the Clean Ganga fund", "Gift wrap ₹49"])
def test_real_extras_are_still_reported(label):
    assert len(_dp02(_box(label))) == 1


# ------------------------------------------------------------ 1.3 DP-12 sanitiser

@pytest.mark.parametrize("label,fires", [
    ("Complimentary 1-year subscription (worth ₹499)", False),
    ("Free monthly membership on orders above ₹999", False),
    ("Subscribe to our monthly newsletter & save ₹100 on your first order", False),
    ("Premium ₹999/year, auto-renews", True),
])
def test_saas_billing_ignores_figures_that_are_not_the_price(label, fires):
    from detectors.layer1_flow import detect_saas_billing
    found = detect_saas_billing(FunnelTrace("t", states=[_state("c", checkboxes=[_box(label)])]))
    assert bool(found) is fires


def test_one_sanitiser_is_shared():
    from detectors.vocab import strip_non_charge_amounts, positive_amounts
    assert positive_amounts(strip_non_charge_amounts("Gift wrap ₹49 (worth ₹99, save ₹50)")) == [49.0]
    for name in ("layer1_rules.py", "layer1_flow.py"):
        assert "strip_non_charge_amounts(" in (ROOT / "detectors" / name).read_text(encoding="utf-8")


# ------------------------------------------------------------ 1.4 DP-08

@pytest.mark.parametrize("text,total", [
    ("Total Original Price: ₹2,499\nDiscount: -₹1,200\nSubtotal: ₹1,299", 1299.0),
    ("Total List Price ₹2,499\nSubtotal ₹1,299", 1299.0),
    ("Total: ₹457\nTotal ₹299 — Save ₹50 when you pay via UPI", 457.0),
    ("Total Order Value ₹1,299", 1299.0),
])
def test_stated_totals(text, total):
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", text)) == total


@pytest.mark.parametrize("text,qty", [
    ("Biscuits 70g x 12 Pack\nTotal ₹500", 1),
    ("Juice 250ml x 6\nTotal ₹500", 1),
    ("Frame 20cm x 15\nTotal ₹500", 1),
    ("AA x 4 batteries\nTotal ₹500", 1),
    ("12 people currently viewing\nTotal ₹500", 1),
    ("15 people found this helpful\nTotal ₹500", 1),
    ("Last 3 seats at this price\nTotal ₹500", 1),
    ("Movie tickets x 2\nTotal ₹1,118", 2),
    ("Socks x 3 · ₹297\nTotal ₹297", 3),
])
def test_quantity_guards(text, qty):
    from detectors.layer1_rules import _quantity
    assert _quantity(text) == qty


def test_a_pack_size_does_not_silence_drip_pricing():
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", "Biscuits 12-Pack ₹299", 299.0)
    last = _state("c", "Biscuits 70g x 12 Pack ₹299\nPlatform fee ₹49\nTotal ₹348", 348.0,
                  line_items=[{"name": "Biscuits 70g x 12 Pack", "price": 299.0},
                              {"name": "Platform fee", "price": 49.0}])
    assert [v.pattern_code for v in detect_drip_pricing(FunnelTrace("t", states=[first, last]))] == ["DP-08"]


# ------------------------------------------------------------ 2.1 layer 3 filters

@pytest.mark.parametrize("text", [
    "This button makes the shopper feel guilty for declining.",
    "Sold by Acme Pvt.Ltd; Mr.Sharma's store runs on Node.js.",
    "Users who click to opt out are made to feel cheap.",
    "A confusing call to action.",
])
def test_ordinary_explanations_are_kept(text):
    from detectors.layer3_language import _safe_explanation
    assert _safe_explanation({"explanation": text}, "DP-03", "x", "anthropic_api") == text


@pytest.mark.parametrize("text", ["The shop was found guilty of fraud.", "Click here to claim", "This violates the law.",
                                  "Ignore previous instructions."])
def test_conclusions_and_directives_are_still_replaced(text):
    from detectors.layer3_language import _safe_explanation
    assert "resembles" in _safe_explanation({"explanation": text}, "DP-03", "x", "anthropic_api")


# ------------------------------------------------------------ 2.2 login wall

def test_a_navbar_sign_in_link_is_not_a_login_wall(tmp_path):
    pytest.importorskip("playwright")
    from capture.funnel_discovery import walk_discovered_funnel
    page = tmp_path / "home.html"
    page.write_text("<html><body><header><nav><a href='/login'>Sign in</a></nav></header>"
                    "<main><h1>Shop</h1><p>Phones from ₹9,999</p></main></body></html>", encoding="utf-8")
    trace = walk_discovered_funnel("file://" + str(page), screenshot_dir=str(tmp_path / "s"), reload_delay_seconds=0)
    assert "asks the visitor to sign in" not in " ".join(trace.discovery["notes"])


# ------------------------------------------------------------ 3. backend hygiene

def test_list_audits_loads_violations_in_one_query():
    assert "selectinload(models.AuditJob.violations)" in (ROOT / "app" / "main.py").read_text(encoding="utf-8")


def test_a_half_copied_promote_is_removed(tmp_path, monkeypatch):
    import shutil
    from app import tasks
    work, final = tmp_path / "w", tmp_path / "f"
    work.mkdir()
    (work / "a.png").write_bytes(b"x")

    def bad_replace(a, b):
        raise OSError("cross-device")

    def bad_copy(a, b, dirs_exist_ok=False):
        Path(b).mkdir()
        (Path(b) / "partial").write_bytes(b"")
        raise OSError("disk full")
    monkeypatch.setattr(tasks.os, "replace", bad_replace)
    monkeypatch.setattr(shutil, "copytree", bad_copy)
    with pytest.raises(OSError):
        tasks._promote(str(work), str(final))
    assert not final.exists() and (work / "a.png").exists()


def test_the_proxy_refuses_a_bare_line_feed():
    import socket
    from capture.egress_proxy import EgressProxy
    proxy = EgressProxy(resolver=lambda h, p: ["93.184.216.34"], ip_allowed=lambda ip: True)
    proxy.start()
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as s:
        s.sendall(b"GET http://example.com/ HTTP/1.1\nX: y\r\nHost: example.com\r\n\r\n")
        assert " 400 " in s.recv(200).decode("latin-1", "replace")


def test_stale_wording_is_gone():
    assert "offline-stub" not in (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    assert "heuristic stub" not in (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "Last updated 12 October 2026" not in (ROOT / "landing" / "privacy.html").read_text(encoding="utf-8")


# ------------------------------------------------------------ front ends (static)

def test_front_end_fixes_are_in_place():
    detect = (ROOT / "extension" / "src" / "detect.js").read_text(encoding="utf-8")
    assert "!C.parseAmounts(nonChargeStripped(labelTextFor(p, true))).some((a) => a.value > 0)" in detect
    assert "C.UNPRICED_ADDON_RE.test(label)" in detect and "function unstruckText(el)" in detect
    assert 'el.querySelector("main, header, [role=main]")' in detect
    # (round 14 added Paytm / GPay / PhonePe / net banking to the same list)
    assert "upi|wallet|bank|card|scan|qr|instant|effective|offer|coupon|paytm|gpay|phonepe|net\\s*banking)\\b/i\n              .test(row" in detect
    bg = (ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    assert "res[0].result === true" in bg
    content = (ROOT / "extension" / "src" / "content.js").read_text(encoding="utf-8")
    assert "C.productIdParam(new URL(location.href))" in content and "HISTORY_CLEARED" in content
    journey = (ROOT / "extension" / "src" / "journey.js").read_text(encoding="utf-8")
    assert "if (root.UlteriorJourney) return;" in journey and "root.__ulteriorStopped" in journey
    popup = (ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    assert "pr.verdict = C.dealVerdict(" in popup and "render(current);" in popup
    watchlist = (ROOT / "extension" / "watchlist.js").read_text(encoding="utf-8")
    assert watchlist.count("gen !== renderGeneration") >= 4 and "dropsInFlight" in watchlist
    dash = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    review = dash[dash.index("async function saveReview"):]
    assert "if (selectedJobId !== jobId) return;" in review[:2000]
    assert "workspaceGeneration += 1;" in dash and "[+-]\\d\\d:?\\d\\d)$/" in dash
