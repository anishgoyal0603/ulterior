"""
Regression tests for the eighteenth code review (December 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import json
import logging
import re
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import pytest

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


# ================================================================ 1.1 revoked key + API_KEYS

def test_a_revoked_imported_key_is_not_accepted_through_api_keys(monkeypatch):
    from app import auth, keys
    init_db()
    legacy = "legacy-key-" + uuid.uuid4().hex
    monkeypatch.setattr(config, "API_KEYS", [legacy])
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", True)
    assert auth.authenticate(legacy) is not None              # still only in API_KEYS: accepted
    with SessionLocal() as db:
        imported = keys.import_env_keys(db)
    assert imported
    with SessionLocal() as db:
        row = db.query(models.ApiKey).filter(models.ApiKey.key_id == keys.split_key(legacy)[0]).first()
        assert row is not None
        row.revoked_at = models._utcnow_naive()
        db.commit()
    assert auth.authenticate(legacy) is None                  # revoked: refused, not handed to API_KEYS


# ================================================================ 1.2 top-level extras

def test_secret_named_top_level_extras_are_redacted():
    from app.logging_setup import JsonFormatter, SecretRedactionFilter
    rec = logging.LogRecord("app", logging.INFO, "", 0, "connect", (), None)
    rec.password = "my-db-password"
    rec.token = "raw123token"
    rec.key_id = "abc123def456"
    SecretRedactionFilter().filter(rec)
    line = JsonFormatter().format(rec)
    assert "my-db-password" not in line and "raw123token" not in line
    assert "abc123def456" in line


# ================================================================ 1.3 wall-clock limit

def test_a_job_past_its_time_limit_is_failed_and_stops(monkeypatch):
    from app import tasks
    init_db()
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="ecommerce_clean_demo", status="running", org="slow" + uuid.uuid4().hex[:4],
                              attempts=1, request_json='{"adapter_name": "ecommerce_clean_demo"}')
        db.add(job)
        db.commit()
        jid = job.id
    # Already past the limit, whatever the clock's resolution (Windows
    # ticks every ~16 ms, so 0 could read "not yet").
    monkeypatch.setattr(config, "MAX_AUDIT_SECONDS", -1)
    seen = {}

    def walk(adapter, screenshot_dir=None, should_stop=None):
        seen["stop"] = should_stop()
        return FunnelTrace("t", states=[_state("p", "Lamp ₹299", 299.0)])
    monkeypatch.setattr(tasks, "walk_funnel", walk)
    tasks._run_job(jid, "ecommerce_clean_demo", None, attempt=1)
    with SessionLocal() as db:
        row = db.get(models.AuditJob, jid)
        assert seen["stop"] is True
        assert row.status == "failed" and "MAX_AUDIT_SECONDS" in (row.error_message or "")
        assert not row.violations


def test_the_heartbeat_stops_and_fails_the_job_past_the_limit(monkeypatch):
    import threading
    from app import tasks
    init_db()
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="x", status="running", org="hb" + uuid.uuid4().hex[:4], attempts=1)
        db.add(job)
        db.commit()
        jid = job.id
    monkeypatch.setattr(config, "JOB_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(config, "MAX_AUDIT_SECONDS", -1)
    stop = threading.Event()
    t = threading.Thread(target=tasks._heartbeat, args=(jid, stop, 1))
    t.start()
    t.join(5)
    assert not t.is_alive()
    with SessionLocal() as db:
        assert db.get(models.AuditJob, jid).status == "failed"


def test_cost_is_kept_on_cancelled_and_failed_audits():
    src = (ROOT / "app" / "tasks.py").read_text(encoding="utf-8")
    assert src.count('status="cancelled", site_name=site_name, completed_at=_utcnow(), cost_json=json.dumps(cost)') == 2
    assert 'failed_values["cost_json"] = json.dumps(cost)' in src


# ================================================================ 1.4 GraphQL anywhere

@pytest.mark.parametrize("url,body", [
    ("https://s.example/api/gql",
     json.dumps({"query": "mutation PlaceOrder(" + ", ".join(f"$v{i}: SomeLongInputTypeName!" for i in range(12))
                 + ") { placeOrder(id: $v1) { id } }"})),
    ("https://s.example/api/v1/query", json.dumps({"operationName": "PlaceOrder",
                                                   "extensions": {"persistedQuery": {"sha256Hash": "x"}}})),
    ("https://s.example/storefront/api", "mutation { checkoutComplete(id: 1) { id } }"),
])
def test_graphql_commits_are_refused_wherever_they_are_sent(url, body):
    from capture.action_policy import decide
    assert decide("read_only", "POST", url, body=body)


def test_graphql_reads_and_other_json_are_still_allowed():
    from capture.action_policy import decide
    assert decide("read_only", "POST", "https://s.example/api/v1/query",
                  body=json.dumps({"operationName": "GetCart", "variables": {}})) is None
    assert decide("read_only", "POST", "https://s.example/api/analytics", body=json.dumps({"event": "pay_click"})) is None


def test_a_card_deep_in_a_large_payload_is_found():
    from capture.action_policy import carries_card_data
    body = json.dumps({"padding": "x" * 30000, "payment": {"cardNumber": "4111111111111111"}})
    assert carries_card_data(body)


def test_beacons_keepalive_and_worker_requests_cannot_commit(monkeypatch):
    from test_review_round15 import _TwoHosts, _browse
    page = lambda port: (200, {"Content-Type": "text/html"}, b"""
        <button id=a onclick="navigator.sendBeacon('/checkout/complete', 'x')">a</button>
        <button id=b onclick="fetch('/checkout/complete', {method:'POST', body:'x', keepalive:true})">b</button>
        <button id=c onclick="new Worker(URL.createObjectURL(new Blob(['fetch(\\'' + location.origin +
            '/checkout/complete\\', {method:\\'POST\\', body:\\'x\\'})'], {type:'text/javascript'})))">c</button>
        <button id=d onclick="fetch('/cart/add', {method:'POST', body:'id=1'})">d</button>""")
    s = _TwoHosts({"/": page})

    def actions(pg):
        pg.goto(s.verified + "/")
        for sel in ("#a", "#b", "#c", "#d"):
            pg.click(sel)
            pg.wait_for_timeout(500)

    try:
        _browse(monkeypatch, None, [s.verified], actions)
    finally:
        s.close()
    posts = [p for m, _, p in s.received if m == "POST"]
    assert "/cart/add" in posts
    assert "/checkout/complete" not in posts, posts


# ================================================================ 1.5 usage ledger lookups

def test_deleting_a_newer_audit_with_a_reused_id_keeps_the_older_ledger_row():
    from app import retention
    from app.costs import usage_summary
    init_db()
    org = "reuse" + uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        job = models.AuditJob(status="done", org=org, cost_json=json.dumps({"pages": 5}))
        db.add(job)
        db.commit()
        old = models.UsageRecord(job_id=job.id, org=org, status="done", cost_json=json.dumps({"pages": 2}),
                                 created_at=job.created_at - timedelta(hours=3))
        db.add(old)
        db.add(models.UsageRecord(job_id=job.id, org=org, created_at=job.created_at))
        db.commit()
        retention.delete_jobs(db, [job], "api_delete")
    with SessionLocal() as db:
        rows = db.query(models.UsageRecord).filter(models.UsageRecord.org == org).order_by(models.UsageRecord.id).all()
        assert [json.loads(r.cost_json)["pages"] for r in rows] == [2, 5]
        assert usage_summary(db, org, 1)["organisations"][org]["pages"] == 7


def test_running_audits_cannot_be_deleted():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    block = src[src.index("def delete_audit"):src.index("def delete_audit") + 1500]
    assert 'if job.status in ("pending", "running"):' in block and "status_code=409" in block


# ================================================================ 1.6 limits inside the lock

def test_the_daily_limits_are_checked_inside_the_submit_lock(monkeypatch):
    from app import domains, tasks
    init_db()
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr(config, "MAX_AUDITS_PER_ORG_PER_DAY", 1)
    org = "lock" + uuid.uuid4().hex[:6]
    tasks.submit_audit_job(adapter_name="ecommerce_clean_demo", org=org, enforce_limit=False, daily_limits=True)
    with pytest.raises(domains.LimitExceeded):
        tasks.submit_audit_job(adapter_name="ecommerce_clean_demo", org=org, enforce_limit=False, daily_limits=True)
    src = (ROOT / "app" / "tasks.py").read_text(encoding="utf-8")
    locked = src[src.index("def _submit_locked"):src.index("class TooManyActiveAudits")]
    assert "check_daily_limits(db, org, daily_limits_for)" in locked


# ================================================================ 1.7 Postgres certificate

def test_postgres_uses_a_per_host_certificate_not_snakeoil():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "snakeoil.pem" not in compose and "snakeoil.key" not in compose
    assert "\n  pg-certs:" in compose and "openssl req -new -x509" in compose
    assert "ssl_cert_file=/certs/server.crt" in compose and "service_completed_successfully" in compose


# ================================================================ 1.8 reserved org

def test_the_demo_organisation_cannot_get_a_key():
    from app import keys
    init_db()
    with SessionLocal() as db:
        with pytest.raises(keys.KeyError_):
            keys.create_key(db, config.DEMO_ORG, "org_admin", "x")


# ================================================================ 2.2 / 2.3 DP-08 wording

@pytest.mark.parametrize("page", ["Delivery Fee: ₹40 (free above ₹499)", "Delivery Fee: ₹40 — Free on orders above ₹499",
                                  "Free returns · Delivery Fee ₹40", "No-cost EMI · Delivery Fee ₹40",
                                  "Inclusive of GST · Delivery Fee ₹40"])
def test_honest_fee_disclosures_are_disclosures(page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge("Delivery Fee", page) is True


@pytest.mark.parametrize("name,page", [("Delivery", "Free 2-day delivery"), ("Delivery Fee", "Delivery Fee: ₹40 (FREE)"),
                                       ("Delivery Fee", "No delivery fee")])
def test_free_fees_are_still_not_disclosures(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is False


# ================================================================ 2.4 threshold equal to the total

def test_a_threshold_banner_equal_to_the_total_does_not_cancel_dp08():
    from detectors.layer1_rules import detect_drip_pricing
    first = _state("p", "Steel bottle ₹399\nFree delivery on orders above ₹499\nM.R.P. ₹599", 399.0)
    last = _state("c", "Steel bottle ₹399\nDelivery fee ₹49\nPlatform fee ₹51\nTotal ₹499", 499.0,
                  line_items=[{"name": "Steel bottle", "price": 399.0}, {"name": "Delivery fee", "price": 49.0},
                              {"name": "Platform fee", "price": 51.0}])
    v = detect_drip_pricing(FunnelTrace("t", states=[first, last]))
    assert len(v) == 1 and v[0].evidence["hidden_amount"] == 100.0


# ================================================================ 2.7 tiers

def test_size_alone_is_indicative_for_dp06():
    from detectors.layer2_visual import detect_interface_interference
    from capture.state_extractor import ButtonInfo
    accept = ButtonInfo(text="Yes, add protection", role="accept", bbox={"x": 0, "y": 0, "width": 300, "height": 60},
                        font_size_px=24.0, bg_color="", text_color="", contrast_ratio=21.0)
    decline = ButtonInfo(text="No thanks", role="decline", bbox={"x": 0, "y": 70, "width": 80, "height": 20},
                         font_size_px=12.0, bg_color="", text_color="", contrast_ratio=4.0)
    st = _state("c", "Add device protection for ₹299", buttons=[accept, decline])
    v = detect_interface_interference(FunnelTrace("t", states=[st]))
    assert v and all(x.evidence["evidence_tier"] == "indicative" for x in v), [x.evidence for x in v]


# ================================================================ 2.8 grounding after redaction

def test_a_quote_of_a_redacted_label_is_still_grounded(monkeypatch):
    from detectors import layer3_language
    from capture.state_extractor import ButtonInfo
    label = "No thanks rahul@example.com, I will stay ordinary"
    btn = ButtonInfo(text=label, role="decline", bbox=None,
                     font_size_px=14.0, bg_color="", text_color="", contrast_ratio=21.0)
    st = _state("c", "Offer\n" + label, buttons=[btn])
    monkeypatch.setattr(layer3_language, "_call_anthropic", lambda b, l=(): {"violations": [{
        "pattern_code": "DP-03", "quoted_text": "No thanks [EMAIL_REDACTED], I will stay ordinary",
        "explanation": "Shames the shopper for declining.", "confidence": 0.6}]})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    out = layer3_language.detect_language_patterns(FunnelTrace("t", states=[st]), use_llm=True)
    llm = [v for v in out if v.pattern_code == "DP-03" and (v.evidence or {}).get("source") == "anthropic_api"]
    assert llm, [(v.pattern_code, v.layer, v.evidence) for v in out]


# ================================================================ 2.9 coverage, dedupe, totals

def test_dp07_is_not_assessed_without_a_price_promise():
    from detectors.coverage import assess_coverage
    states = [_state("a", "₹299", 299.0, buttons=[SimpleNamespace(text="Continue")]), _state("b", "₹299", 299.0)]
    cov = {c["code"]: c for c in assess_coverage(FunnelTrace("t", states=states), [])}
    assert cov["DP-07"]["status"] == "not_assessed"
    states[0].buttons = [SimpleNamespace(text="Buy now ₹299")]
    cov = {c["code"]: c for c in assess_coverage(FunnelTrace("t", states=states), [])}
    assert cov["DP-07"]["status"] == "not_observed"


def test_a_pop_up_coming_back_at_several_steps_is_one_finding():
    from detectors.layer1_rules import Violation
    from detectors.dedupe import dedupe_across_steps
    vs = [Violation(pattern_code="DP-10", pattern_name="Nagging", step_name=s, confidence=1.0,
                    evidence={"modal_signature": "sig-1"}, layer=1, explanation="x") for s in ("b", "c", "d")]
    out = dedupe_across_steps(vs)
    assert len(out) == 1 and out[0].evidence["also_seen_at_steps"] == ["c", "d"]


def test_a_wallet_balance_total_is_not_the_order_total():
    from detectors.layer1_rules import _stated_total
    assert _stated_total(_state("c", "Total: ₹457\nTotal Wallet Balance: ₹200")) == 457.0
    assert _stated_total(_state("c", "Balance payable: ₹457")) in (457.0, None)


# ================================================================ 3.1 deletion records

def test_demo_deletion_records_are_pruned(monkeypatch):
    from app import retention
    init_db()
    marker = 900000 + int(uuid.uuid4().int % 99999)
    with SessionLocal() as db:
        db.add(models.DeletionRecord(job_id=marker, org=config.DEMO_ORG, reason="retention", verified=1,
                                     deleted_at=models._utcnow_naive() - timedelta(days=8)))
        db.add(models.DeletionRecord(job_id=marker + 1, org=config.DEMO_ORG, reason="retention", verified=1,
                                     deleted_at=models._utcnow_naive() - timedelta(days=2)))
        db.commit()
    retention.purge_expired()
    with SessionLocal() as db:
        left = {r.job_id for r in db.query(models.DeletionRecord)
                .filter(models.DeletionRecord.job_id.in_([marker, marker + 1]))}
    assert left == {marker + 1}


def test_deletion_report_reuses_one_session(monkeypatch):
    from app import retention
    calls = []
    real = retention.verify_deleted

    def spy(job_id, evidence, db=None):
        calls.append(db is not None)
        return real(job_id, evidence, db=db)
    monkeypatch.setattr(retention, "verify_deleted", spy)
    retention.deletion_report(days=30)
    assert all(calls)


# ================================================================ 3.3 privacy

def test_server_redaction_covers_booking_refs_and_pin_code():
    from app.privacy import redact
    assert "452001" not in redact("pin code 452001")
    for t, ref in (("PNR: AB12CD", "AB12CD"), ("Booking ID 7788ZX99", "7788ZX99"), ("Order ID: OD12345678", "OD12345678")):
        assert ref not in redact(t), redact(t)


def test_privacy_page_discloses_what_outlives_an_audit():
    html = (ROOT / "landing" / "privacy.html").read_text(encoding="utf-8")
    assert "usage record" in html and "deletion record" in html


# ================================================================ 3.4 front ends

def test_front_end_hygiene():
    popup = (ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
    assert 'JSON.parse($("report-json").textContent)' in popup
    demo = (ROOT / "demo" / "demo.js").read_text(encoding="utf-8")
    assert 'job.status === "pending"' in demo
    dash = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    assert '"Idempotency-Key": idem' in dash
