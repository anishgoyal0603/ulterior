"""
Regression tests for the ninth code review (November 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from app import config, models
from app.db import SessionLocal, init_db
from capture.funnel_walker import FunnelTrace
from capture.state_extractor import ButtonInfo, CheckboxState, PageState, URGENCY_PATTERNS

ROOT = Path(__file__).parent.parent


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


def _state(step, text="", price=None, checkboxes=None, buttons=None, urgency=None):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=[], checkboxes=checkboxes or [], buttons=buttons or [],
                     full_text=text, urgency_phrases_found=urgency or [], raw_html="", price_currency="₹")


def _btn(text):
    return ButtonInfo(text=text, role="neutral", bbox=None, font_size_px=14.0, bg_color="",
                      text_color="", contrast_ratio=21.0)


# ------------------------------------------------------------ 3. zero with paise

@pytest.mark.parametrize("name,page", [("Delivery Fee", "Phone Case ₹299. Delivery Fee: ₹0.00"),
                                       ("Shipping Fee", "Laptop $602. $0.00 shipping fee"),
                                       ("Delivery Fee", "Delivery Fee Rs. 0.00")])
def test_a_zero_with_paise_is_not_a_charge(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is False


# ------------------------------------------------------------ 4. subscribe

def test_a_newsletter_on_a_one_time_checkout_is_not_a_subscription():
    from detectors.layer1_flow import detect_subscription_trap
    t = FunnelTrace("t", states=[_state("offer", "PhotoEditor Pro ₹999 one-time\nGet Pro", 999.0, buttons=[_btn("Get Pro")]),
                                 _state("checkout", "PhotoEditor Pro ₹999\nTotal ₹999\nSubscribe to our newsletter", 999.0)])
    assert detect_subscription_trap(t) == []


def test_subscribe_for_a_one_off_extra_is_not_saas_billing():
    from detectors.layer1_flow import detect_saas_billing
    from detectors.vocab import is_recurring_label
    assert not is_recurring_label("Subscribe for priority shipping ₹49")
    cb = CheckboxState("x", "Subscribe for priority shipping ₹49", True, True)
    assert detect_saas_billing(FunnelTrace("t", states=[_state("c", checkboxes=[cb])])) == []


def test_a_membership_banner_elsewhere_does_not_make_join_now_a_plan():
    from detectors.layer1_flow import _first_commitment_state
    text = "Prime Membership ₹149/month\n" + "x " * 300 + "\nLoyalty club: earn points\nJoin now"
    assert _first_commitment_state(FunnelTrace("t", states=[_state("p", text, buttons=[_btn("Join now")])]))[0] is None


# ------------------------------------------------------------ 5. recover_jobs race

def test_a_recovery_sweep_never_overwrites_a_job_another_worker_changed(monkeypatch):
    from app import tasks
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(tzinfo=None)
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="x", status="running", org="race", heartbeat_at=old, attempts=1,
                              request_json='{"adapter_name": "x"}')
        db.add(job)
        db.commit()
        jid = job.id

    # Between the sweep reading the row and writing it, another worker
    # re-claims the job (new heartbeat, attempt 2).
    real_expunge = SessionLocal.class_.expunge_all
    done = {"v": False}

    def reclaim_then_expunge(self):
        real_expunge(self)
        if done["v"]:
            return
        done["v"] = True
        with SessionLocal() as other:
            row = other.get(models.AuditJob, jid)
            row.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
            row.attempts = 2
            other.commit()
    monkeypatch.setattr(SessionLocal.class_, "expunge_all", reclaim_then_expunge)
    tasks.recover_jobs(dispatch_pending=False)
    monkeypatch.setattr(SessionLocal.class_, "expunge_all", real_expunge)
    with SessionLocal() as db:
        row = db.get(models.AuditJob, jid)
        assert row.status == "running" and row.attempts == 2


def test_a_stale_job_is_still_requeued():
    from app import tasks
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(tzinfo=None)
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="x", status="running", org="race2", heartbeat_at=old, attempts=1,
                              request_json='{"adapter_name": "x"}')
        db.add(job)
        db.commit()
        jid = job.id
    tasks.recover_jobs(dispatch_pending=False)
    with SessionLocal() as db:
        assert db.get(models.AuditJob, jid).status == "pending"


# ------------------------------------------------------------ 6. DP-02 thresholds

@pytest.mark.parametrize("label", ["Free Gift Wrap (on orders above ₹499)",
                                   "Complimentary Express Delivery on orders over ₹999"])
def test_a_free_perk_with_an_order_threshold_is_not_a_charge(label):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    cb = CheckboxState("g", label, True, True)
    assert detect_basket_sneaking_and_prechecked(FunnelTrace("t", states=[_state("c", checkboxes=[cb])])) == []


# ------------------------------------------------------------ 7. EMI in brackets

@pytest.mark.parametrize("text", ["Order Total ₹457\nYou pay ₹152 (No-Cost EMI)",
                                  "Order Total ₹457\nAmount payable\n₹152 (No-Cost EMI)"])
def test_an_emi_note_in_brackets_does_not_replace_the_total(text):
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", text)) == 457.0


# ------------------------------------------------------------ 9. mini-cart

@pytest.mark.parametrize("label", ["2 items · ₹598", "1 item | ₹299", "1 item ₹299"])
def test_mini_cart_readouts_without_a_dash(label):
    from detectors.layer1_rules import detect_bait_and_switch
    t = FunnelTrace("t", states=[_state("e", buttons=[_btn(label)]), _state("c", price=457.0)])
    assert detect_bait_and_switch(t) == []


# ------------------------------------------------------------ 11. parity, lookahead

def test_taking_the_risk_is_confirmshaming_on_the_server_too():
    from detectors.layer3_language import _offline_confirm_shaming
    assert _offline_confirm_shaming(["No, I'll take the risk"])


def test_spelled_out_timers_are_read():
    from detectors.layer1_rules import detect_fake_urgency
    text = "Offer ends in: 04 hours 22 minutes 18 seconds"
    urgent = [p for p in URGENCY_PATTERNS if re.search(p, text, re.IGNORECASE)]
    s = _state("p", text, urgency=urgent)
    v = detect_fake_urgency(FunnelTrace("t", reload_pairs={"p": (s, s)}))
    assert v and v[0].evidence["first_load_value"] == "4:22:18"


# ------------------------------------------------------------ front ends (static)

def test_front_end_fixes_are_in_place():
    detect = (ROOT / "extension" / "src" / "detect.js").read_text(encoding="utf-8")
    assert '.replace(THRESHOLD_CLAUSE_RE, " ").replace(/\\([^)]*\\)/g, " ")' in detect
    assert "upi|wallet|bank|card|scan|qr" in detect
    assert "C.TOTAL_LABELS.some((re) => re.test(fast(row)))" in detect
    core = (ROOT / "extension" / "src" / "core.js").read_text(encoding="utf-8")
    assert 'kind: "lower"' in core
    chart = (ROOT / "extension" / "src" / "chart.js").read_text(encoding="utf-8")
    assert "Math.round(hi - pad) !== Math.round(lo + pad)" in chart
    bg = (ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    assert "samePage" in bg
