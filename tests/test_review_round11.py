"""
Regression tests for the eleventh code review (November 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from app import models
from app.db import SessionLocal, init_db
from capture.funnel_walker import FunnelTrace
from capture.state_extractor import ButtonInfo, CheckboxState, PageState, URGENCY_PATTERNS

ROOT = Path(__file__).parent.parent


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


def _state(step, text="", price=None, line_items=None, checkboxes=None, buttons=None, cur="₹", html=""):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=checkboxes or [], buttons=buttons or [],
                     full_text=text, urgency_phrases_found=[p for p in URGENCY_PATTERNS
                                                            if re.search(p, text, re.IGNORECASE)],
                     raw_html=html, price_currency=cur)


def _btn(text, role="neutral", bbox=None, contrast=21.0, font=14.0):
    return ButtonInfo(text=text, role=role, bbox=bbox, font_size_px=font, bg_color="",
                      text_color="", contrast_ratio=contrast)


# ------------------------------------------------------------ 1.1 promote, delete

def test_a_failed_promote_leaves_the_job_failed_not_done(monkeypatch):
    from app import tasks
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="ecommerce_clean_demo", status="running", org="promote",
                              attempts=1, request_json='{"adapter_name": "ecommerce_clean_demo"}')
        db.add(job)
        db.commit()
        jid = job.id
    monkeypatch.setattr(tasks, "walk_funnel", lambda adapter, screenshot_dir=None, should_stop=None:
                        FunnelTrace("t", states=[_state("p", "Lamp ₹299", 299.0)]))

    def broken(work_dir, final_dir):
        raise OSError("disk full")
    monkeypatch.setattr(tasks, "_promote", broken)
    tasks._run_job(jid, "ecommerce_clean_demo", None, attempt=1)
    with SessionLocal() as db:
        assert db.get(models.AuditJob, jid).status == "failed"


def test_promote_happens_before_the_commit():
    src = (ROOT / "app" / "tasks.py").read_text(encoding="utf-8")
    success = src[src.index("db.add_all(records)"):]
    assert success.index("_promote(work_dir, final_dir)") < success.index("_commit_or_discard(db, final_dir)")


def test_deleting_an_audit_removes_its_attempt_folders(tmp_path, monkeypatch):
    import capture.funnel_walker as fw
    from app import retention
    monkeypatch.setattr(fw, "DEFAULT_EVIDENCE_DIR", str(tmp_path))
    (tmp_path / "job_77").mkdir()
    (tmp_path / "job_77.a1.tmp").mkdir()
    (tmp_path / "job_77.a2.tmp").mkdir()
    (tmp_path / "job_771.a1.tmp").mkdir()          # another audit: kept
    retention.delete_job_evidence(SimpleNamespace(id=77, violations=[]))
    assert sorted(os.listdir(tmp_path)) == ["job_771.a1.tmp"]


# ------------------------------------------------------------ 1.2 discovery

def test_continue_to_payment_is_navigation_but_pay_is_never_pressed():
    from capture.funnel_discovery import _is_forbidden
    assert _is_forbidden("Continue to Payment") is None
    assert _is_forbidden("Proceed to payment") is None
    for label in ("Pay now", "Make payment", "Confirm payment", "Complete payment", "Pay ₹499"):
        assert _is_forbidden(label), label


def test_a_login_wall_is_not_blamed_on_bot_protection(tmp_path):
    pytest.importorskip("playwright")
    from capture.funnel_discovery import walk_discovered_funnel
    page = tmp_path / "login.html"
    page.write_text("<html><body><h1>Swag Labs</h1><input type='text' placeholder='Username'>"
                    "<input type='password' placeholder='Password'><button>Login</button></body></html>",
                    encoding="utf-8")
    trace = walk_discovered_funnel("file://" + str(page), screenshot_dir=str(tmp_path / "s"),
                                   reload_delay_seconds=0)
    notes = " ".join(trace.discovery["notes"]).lower()
    assert "sign in" in notes and "bot protection" not in notes


# ------------------------------------------------------------ 1.3 hardening

def test_an_id_starting_with_91_is_not_a_phone_number():
    from app.privacy import redact
    assert redact("ITEM919876543210") == "ITEM919876543210"
    assert "98765" not in redact("Call +91 98765 43210")


def test_model_timestamps_are_naive_utc():
    from app.models import _utcnow_naive
    assert _utcnow_naive().tzinfo is None


def test_the_proxy_refuses_credentials_in_a_url():
    from capture.egress_proxy import EgressProxy
    import socket
    proxy = EgressProxy(resolver=lambda h, p: ["93.184.216.34"], ip_allowed=lambda ip: True)
    proxy.start()
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as s:
        s.sendall(b"GET http://user:pw@example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        assert " 400 " in s.recv(200).decode("latin-1", "replace")


# ------------------------------------------------------------ 2.1 quantity

@pytest.mark.parametrize("text,qty", [
    ("Hurry! 14 people are viewing this\nPhone Case ₹299\nDelivery ₹49\nTotal ₹348", 1),
    ("Group bookings up to 9 passengers\nFare ₹4,599\nTotal ₹4,800", 1),
    ("Size 20 x 15 cm\nTotal ₹500", 1),
    ("Serves 4 people\nTotal ₹500", 1),
    ("2 Adults\nBase fare ₹9,000\nTotal ₹9,400", 2),
    ("Movie tickets x 2\nTotal ₹1,118", 2),
])
def test_quantity_comes_from_the_order_not_the_page(text, qty):
    from detectors.layer1_rules import _quantity
    assert _quantity(text) == qty


def test_a_viewing_counter_does_not_silence_drip_pricing():
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", "Phone Case ₹299", 299.0)
    last = _state("c", "14 people are viewing this\nPhone Case ₹299\nPlatform fee ₹49\nTotal ₹348", 348.0,
                  line_items=[{"name": "Phone Case", "price": 299.0}, {"name": "Platform fee", "price": 49.0}])
    assert [v.pattern_code for v in detect_drip_pricing(FunnelTrace("t", states=[first, last]))] == ["DP-08"]


# ------------------------------------------------------------ 2.2 DP-02

@pytest.mark.parametrize("label", ["Interest-free EMI", "Worry-free delivery", "Hassle-free returns",
                                   "Risk-free trial", "Interest free EMI"])
def test_hyphenated_free_is_not_a_decline_choice(label):
    from detectors.vocab import DECLINE_CHOICE_RE
    assert not DECLINE_CHOICE_RE.search(label)
    assert DECLINE_CHOICE_RE.search("Free delivery")


@pytest.mark.parametrize("label,fires", [
    ("Complimentary travel insurance (cover up to ₹5,00,000)", False),
    ("Free screen protection up to ₹10,000", False),
    ("Travel insurance ₹199 (cover up to ₹5,00,000)", True),
])
def test_a_benefit_cap_is_not_a_price(label, fires):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    cb = CheckboxState("i", label, True, True)
    assert bool(detect_basket_sneaking_and_prechecked(FunnelTrace("t", states=[_state("c", checkboxes=[cb])]))) is fires


# ------------------------------------------------------------ 2.3 totals, coverage

@pytest.mark.parametrize("text,total", [
    ("Total ₹899 ₹0", 0.0),
    ("Total ₹457 - ₹50", 457.0),
    ("Order Total ₹457\nTotal ₹299 — Save ₹50 when you pay via UPI", 457.0),
    ("Cart total ₹0.00\nOrder Total ₹457", 457.0),
])
def test_stated_total_edge_cases(text, total):
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", text)) == total


def test_currency_aliases():
    from detectors.layer1_rules import _same_currency
    assert _same_currency("US$", "$") and _same_currency("रु.", "₹") and not _same_currency("$", "₹")


def test_coverage_agrees_with_the_drip_detector():
    from detectors.coverage import assess_coverage
    dollars = FunnelTrace("t", states=[_state("p", "Lamp ₹299", 299.0),
                                       _state("c", "Lamp $9\nShipping $2\nTotal $11", 11.0, cur="$",
                                              line_items=[{"name": "Lamp", "price": 9.0},
                                                          {"name": "Shipping", "price": 2.0}])])
    cov = next(c for c in assess_coverage(dollars, []) if c["code"] == "DP-08")
    assert cov["status"] == "not_assessed" and "currenc" in cov["note"]
    tickets = FunnelTrace("t", states=[_state("p", "Ticket ₹500 per ticket", 500.0),
                                       _state("c", "2 Tickets ₹1,000\nTotal ₹1,000", 1000.0,
                                              line_items=[{"name": "2 Tickets", "price": 1000.0}])])
    assert next(c for c in assess_coverage(tickets, []) if c["code"] == "DP-08")["status"] == "not_observed"


# ------------------------------------------------------------ 2.4 LLM wording

@pytest.mark.parametrize("text", ["This violates India's CCPA Guidelines.", "The button is illegal.",
                                  "This is unlawful confirmshaming."])
def test_model_explanations_never_state_a_legal_conclusion(text):
    from detectors.layer3_language import _safe_explanation
    out = _safe_explanation({"explanation": text}, "DP-03", "x", "anthropic_api")
    assert not re.search(r"violat|illegal|unlawful", out, re.IGNORECASE) and "resembles" in out


@pytest.mark.parametrize("link", ["bit.ly/phish", "t.me/scam", "evil.dev", "https://x.test/a"])
def test_any_domain_is_scrubbed(link):
    from detectors.layer3_language import _safe_explanation
    out = _safe_explanation({"explanation": f"The wording shames the shopper, see {link}"}, "DP-03", "x",
                            "anthropic_api")
    assert link not in out


def test_the_prompt_forbids_legal_conclusions():
    from detectors.layer3_language import SYSTEM_PROMPT
    assert "resembles" in SYSTEM_PROMPT and "illegal" in SYSTEM_PROMPT


# ------------------------------------------------------------ 2.5 DP-05, DP-01, DP-06, DPAF

def test_compact_plan_cards_above_a_footer_heading_keep_their_buttons():
    from detectors.layer1_flow import _text_near_button
    text = ("Basic ₹99/month\nSubscribe\nPro ₹499/month\nSubscribe\n" + "x " * 300
            + "\nSubscribe\nGet our newsletter\nSubscribe")
    s = _state("p", text)
    near = [_text_near_button(s, _btn("Subscribe"), occurrence=o, total=3) for o in range(3)]
    # The window ends 80 characters past the button's own line.
    assert near[0][:-80].endswith("Basic ₹99/month\nSubscribe")
    assert near[1][:-80].endswith("Pro ₹499/month\nSubscribe")
    assert near[2][:-80].endswith("Get our newsletter\nSubscribe") or "newsletter" in near[2]


def test_a_timer_after_a_blank_line_is_read():
    from detectors.layer1_rules import detect_fake_urgency
    s = _state("p", "Offer ends in\n\n00:04:59")
    v = detect_fake_urgency(FunnelTrace("t", reload_pairs={"p": (s, s)}))
    assert v and v[0].evidence["first_load_value"] == "00:04:59"


def test_a_close_icon_is_not_the_accept_button():
    from detectors.layer2_visual import detect_interface_interference
    box = lambda x, w=100, h=40: {"x": x, "y": 0, "width": w, "height": h}
    decline = _btn("No thanks", role="decline", bbox=box(0, 60, 20), contrast=2.0, font=10.0)
    close = _btn("×", bbox=box(70, 200, 200), font=30.0)
    s = _state("p", "Add insurance for ₹199", buttons=[decline, close])
    assert detect_interface_interference(FunnelTrace("t", states=[s])) == []


def test_dpaf_findings_are_reported_once_across_spa_steps():
    from detectors.layer1_rules import run_layer1
    html = "<script>document.oncontextmenu = () => false;</script>"
    states = [_state(n, html=html) for n in ("a", "b", "c")]
    found = [v for v in run_layer1(FunnelTrace("t", states=states)) if v.pattern_code == "DPAF-OB-PC"]
    assert len(found) == 1 and found[0].evidence["also_seen_at_steps"] == ["b", "c"]


# ------------------------------------------------------------ 3. front ends (static)

def test_front_end_fixes_are_in_place():
    detect = (ROOT / "extension" / "src" / "detect.js").read_text(encoding="utf-8")
    assert "(?<!interest )(?<!hassle )" in detect and "BENEFIT_CAP_RE" in detect
    assert '.replace(/\\([^)]*\\)/g, " ")\n      .replace(SAVING_CLAUSE_RE, " "));' in detect
    assert "function beginScan()" in detect and '(el.textContent || "").length <= 900' in detect
    content = (ROOT / "extension" / "src" / "content.js").read_text(encoding="utf-8")
    assert "function leftTheScannedPage()" in content and "D.beginScan();" in content
    bg = (ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    assert "globalThis.__ulteriorManual = true" in bg
    popup = (ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    clear = popup[popup.index('$("clear-history")'):]
    assert "current.history = null;" in clear and "saveCurrent();" in clear
    core = (ROOT / "extension" / "src" / "core.js").read_text(encoding="utf-8")
    assert 'if (pid && /^[A-Za-z0-9_-]{1,40}$/.test(pid))' in core
    assert "(?<![A-Za-z0-9])\\+?91" in core
    watchlist = (ROOT / "extension" / "watchlist.js").read_text(encoding="utf-8")
    assert "gen !== renderGeneration" in watchlist
    dash = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    assert "a.download = `ulterior-audit-${jobId}.pdf`;" in dash and "if (selectedJobId !== jobId) return;" in dash
    privacy = (ROOT / "landing" / "privacy.html").read_text(encoding="utf-8")
    assert "the link without anything after" not in privacy
    arch = (ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "92 Python tests" not in arch
    assert "offline_stub" not in (ROOT / "README.md").read_text(encoding="utf-8")
