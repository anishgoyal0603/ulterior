"""
2.17 secure-staging work: action policy (AG1), egress isolation (WS1),
logs and backups (OPS1), deletion proof (RET1), domains and limits (DG1),
cost per audit (COST1), and production configuration.
"""
import http.server
import json
import logging
import os
import socket
import socketserver
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from fastapi.testclient import TestClient

from app import config, models
from app.db import SessionLocal, init_db
from capture.funnel_walker import FunnelTrace
from capture.state_extractor import PageState

ROOT = Path(__file__).parent.parent


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


# ------------------------------------------------------------ AG1 action policy

@pytest.mark.parametrize("method,url,body,refused", [
    ("POST", "https://api.razorpay.com/v1/payments/create", None, True),
    ("GET", "https://checkout.razorpay.com/v1/checkout.js", None, False),     # script: allowed
    ("POST", "https://shop.example/checkout/complete", None, True),
    ("POST", "https://shop.example/api/place-order", None, True),
    ("POST", "https://shop.example/api/orders", "{}", True),
    ("PUT", "https://shop.example/bookings/42", None, True),
    ("POST", "https://shop.example/graphql", '{"query":"mutation { placeOrder(cart: 1) { id } }"}', True),
    ("POST", "https://shop.example/graphql", '{"query":"query { cart { total } }"}', False),
    ("POST", "https://shop.example/cart/add", "id=1&qty=1", False),
    ("POST", "https://shop.example/?wc-ajax=add_to_cart", "product_id=9", False),
    ("POST", "https://shop.example/api/price-quote", '{"pin":"452001"}', False),
    ("POST", "https://shop.example/collect", "ev=view", False),                # analytics
    ("POST", "https://shop.example/x", "number=4111 1111 1111 1111", True),    # a card number
    ("POST", "https://shop.example/x", '{"cvv":"123"}', True),
])
def test_read_only_policy(method, url, body, refused):
    from capture.action_policy import decide
    assert bool(decide("read_only", method, url, "xhr", body)) is refused


def test_form_posts_that_navigate_are_refused_except_cart_and_checkout_pages():
    from capture.action_policy import decide
    assert decide("read_only", "POST", "https://shop.example/account/update", "document", "a=1", True)
    assert decide("read_only", "POST", "https://shop.example/cart", "document", "checkout=1", True) is None
    assert decide("read_only", "GET", "https://shop.example/order/confirm?id=1", "document", None, True)
    assert decide("read_only", "GET", "https://api.razorpay.com/pay", "document", None, True)


def test_sandbox_policy_still_refuses_card_data():
    from capture.action_policy import decide
    assert decide("staging_sandbox", "POST", "https://staging.shop.example/checkout/complete") is None
    assert decide("staging_sandbox", "POST", "https://x.example/pay", body="card_number=4242424242424242")


def test_the_policy_is_read_only_unless_every_target_is_a_sandbox_domain():
    from capture.action_policy import policy_for_job
    org = "pol" + uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        db.add(models.VerifiedDomain(org=org, domain="staging.shop.example", token="t",
                                     verified_at=models._utcnow_naive(), sandbox_payments=1))
        db.add(models.VerifiedDomain(org=org, domain="shop.example", token="t", verified_at=models._utcnow_naive()))
        db.commit()
        assert policy_for_job(db, org, ["https://staging.shop.example/p"]) == "staging_sandbox"
        assert policy_for_job(db, org, ["https://staging.shop.example/p", "https://shop.example/q"]) == "read_only"
        assert policy_for_job(db, org, None) == "read_only"
        assert policy_for_job(db, "someone-else", ["https://staging.shop.example/p"]) == "read_only"


def test_the_browser_enforces_it_whatever_the_button_says(monkeypatch, tmp_path):
    """A page whose innocent-looking buttons post an order and submit a form:
    the server never receives either; adding to the cart still works."""
    pytest.importorskip("playwright")
    from capture.browser import launch_browser, new_guarded_page, playwright_session
    received = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = (b"<html><body><button id=a onclick=\"fetch('/checkout/complete',{method:'POST',body:'x'})\">"
                    b"Continue</button><button id=b onclick=\"fetch('/cart/add',{method:'POST',body:'id=1'})\">"
                    b"Add</button><form id=f method=post action=/place-order><button id=c>Next</button></form>"
                    b"</body></html>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            received.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(config, "EGRESS_PROXY", False)
    monkeypatch.setattr(config, "EGRESS_PROXY_URL", "")
    try:
        with playwright_session() as p:
            browser = launch_browser(p)
            page, guard = new_guarded_page(browser, trusted_origins=[origin])
            page.goto(origin + "/")
            for sel in ("#a", "#b", "#c"):
                page.click(sel)
                page.wait_for_timeout(400)
            browser.close()
    finally:
        srv.shutdown()
    assert "/cart/add" in received
    assert "/checkout/complete" not in received and "/place-order" not in received
    assert guard.policy == "read_only" and guard.actions.refused_count == 2 and guard.actions.refused


# ------------------------------------------------------------ WS1 egress

def test_the_standalone_proxy_serves_only_private_clients():
    from capture.egress_proxy import _private_client
    assert _private_client("127.0.0.1") and _private_client("172.18.0.5") and _private_client("10.1.2.3")
    assert not _private_client("8.8.8.8") and not _private_client("") and not _private_client("2606:4700::1")


def test_the_proxy_can_listen_where_the_workers_can_reach_it():
    from capture.egress_proxy import EgressProxy
    from scripts.verify_isolation import _proxy_get, _proxy_connect
    proxy = EgressProxy(trusted_hostports=set(), listen_host="127.0.0.1", listen_port=0)
    proxy.start()
    url = f"http://127.0.0.1:{proxy.port}"
    for target in ("http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:5432/", "http://10.0.0.1/",
                   "http://[fd00::1]/", "http://[::ffff:169.254.169.254]/"):
        assert _proxy_get(url, target) == 403, target
    assert " 403 " in f" {_proxy_connect(url, '169.254.169.254:443')} "


def test_compose_puts_the_browsers_on_a_network_with_no_way_out():
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    worker = text[text.index("\n  worker:"):text.index("\n  egress:")]
    assert "networks: [backend]" in worker and "EGRESS_PROXY_URL: http://egress:8899" in worker
    assert "internal: true" in text[text.index("\nnetworks:"):]
    assert "python -m capture.egress_proxy" in text


def test_production_requires_the_proxy_read_only_and_domain_checks(monkeypatch):
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["https://a.com"])
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://a.com")
    monkeypatch.setattr(config, "API_KEYS", [])
    monkeypatch.setattr(config, "KEY_PEPPER", "p" * 48)
    monkeypatch.setattr(config, "EGRESS_PROXY", False)
    monkeypatch.setattr(config, "EGRESS_PROXY_URL", "")
    monkeypatch.setattr(config, "ACTION_POLICY", "staging_sandbox")
    monkeypatch.setattr(config, "REQUIRE_DOMAIN_VERIFICATION", False)
    with pytest.raises(config.ConfigError) as e:
        config.validate()
    for word in ("EGRESS_PROXY", "ACTION_POLICY", "REQUIRE_DOMAIN_VERIFICATION"):
        assert word in str(e.value)
    monkeypatch.setattr(config, "EGRESS_PROXY_URL", "http://egress:8899")
    monkeypatch.setattr(config, "ACTION_POLICY", "read_only")
    monkeypatch.setattr(config, "REQUIRE_DOMAIN_VERIFICATION", True)
    config.validate()


# ------------------------------------------------------------ DG1 domains and limits

def test_domain_verification_by_dns_or_file():
    from app import domains
    org = "dom" + uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        row = domains.start(db, org, "https://www.Shop.Example.com/path")
        assert row.domain == "shop.example.com"
        want = f"ulterior-verify={row.token}"
        assert domains.check(row, txt_lookup=lambda n: [want], http_fetch=lambda d: "") == (True, "dns_txt")
        assert domains.check(row, txt_lookup=lambda n: [], http_fetch=lambda d: row.token) == (True, "http_file")
        assert domains.check(row, txt_lookup=lambda n: ["ulterior-verify=wrong"], http_fetch=lambda d: "x")[0] is False
    for bad in ("localhost", "10.0.0.1", "a", "bad_domain.example.com"):
        with pytest.raises(ValueError):
            domains.validate_domain(bad)


def test_pasted_url_audits_need_a_verified_domain(monkeypatch):
    from app import keys
    from app.main import app
    from app.middleware import limiter
    monkeypatch.setattr(config, "REQUIRE_DOMAIN_VERIFICATION", True)
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr(config, "API_KEYS", ["unused-legacy-key-000000000000"])
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", False)
    monkeypatch.setattr(config, "MAX_ACTIVE_AUDITS_PER_ORG", 100)
    limiter.reset()
    org = "dg" + uuid.uuid4().hex[:6]
    import app.ssrf_guard as guard
    monkeypatch.setattr(guard, "_resolve", lambda host: ["93.184.216.34"], raising=False)
    monkeypatch.setattr("app.tasks.validate_target_url", lambda u: u)
    with SessionLocal() as db:
        key, _ = keys.create_key(db, org, "org_admin", "t")
    c = TestClient(app, raise_server_exceptions=False)
    body = {"target_urls": ["https://shop.example.com/p"],
            "authorization": {"owner_name": "Asha", "organisation": "Shop Ltd", "authority": "owner", "confirmed": True}}
    r = c.post("/audits", json=body, headers={"X-API-Key": key})
    assert r.status_code == 403 and "not a verified domain" in r.json()["detail"]
    with SessionLocal() as db:
        db.add(models.VerifiedDomain(org=org, domain="example.com", token="t", verified_at=models._utcnow_naive()))
        db.commit()
    r = c.post("/audits", json=body, headers={"X-API-Key": key})
    assert r.status_code == 200, r.text                       # a subdomain of a verified domain
    assert r.json()["status"] == "pending"
    monkeypatch.setattr(config, "MAX_AUDITS_PER_DOMAIN_PER_DAY", 1)
    r = c.post("/audits", json=body, headers={"X-API-Key": key})
    assert r.status_code == 429 and "last 24 hours" in r.json()["detail"]
    with SessionLocal() as db:
        for j in db.query(models.AuditJob).filter(models.AuditJob.org == org):
            j.status = "cancelled"
        db.commit()


# ------------------------------------------------------------ COST1

def test_each_audit_records_what_it_cost(monkeypatch):
    from app import tasks
    from app.costs import add_llm_usage
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="ecommerce_clean_demo", status="running", org="cost" + uuid.uuid4().hex[:4],
                              attempts=1, request_json='{"adapter_name": "ecommerce_clean_demo"}')
        db.add(job)
        db.commit()
        jid, org = job.id, job.org

    def walk(adapter, screenshot_dir=None, should_stop=None):
        add_llm_usage(1000, 200)
        return FunnelTrace("t", states=[PageState(url="u", step_name="p", price=299.0, price_source="dom",
                                                  line_items=[], checkboxes=[], buttons=[], full_text="Lamp ₹299",
                                                  urgency_phrases_found=[], raw_html="")])
    monkeypatch.setattr(tasks, "walk_funnel", walk)
    tasks._run_job(jid, "ecommerce_clean_demo", None, attempt=1)
    with SessionLocal() as db:
        cost = json.loads(db.get(models.AuditJob, jid).cost_json)
        from app.costs import usage_summary
        summary = usage_summary(db, org, 1)
    assert cost["pages"] == 1 and cost["llm_input_tokens"] == 1000 and cost["llm_output_tokens"] == 200
    assert cost["estimated_inr"]["llm"] > 0 and cost["estimated_inr"]["total"] >= cost["estimated_inr"]["llm"]
    assert summary["organisations"][org]["audits"] == 1


# ------------------------------------------------------------ OPS1 logs

def test_logs_are_json_and_carry_no_secrets(monkeypatch):
    from app.logging_setup import JsonFormatter, SecretRedactionFilter
    monkeypatch.setenv("KEY_PEPPER", "pepper-value-that-must-not-leak-123456")
    rec = logging.LogRecord("t", logging.ERROR, "", 0, "connect failed %s", ("postgresql://u:hunter2@db/x",), None)
    rec.key_id = "abc123"
    rec.event = "x"
    rec.header = "Bearer ult_0123456789ab_" + "s" * 43
    SecretRedactionFilter().filter(rec)
    line = JsonFormatter().format(rec)
    data = json.loads(line)
    assert data["level"] == "ERROR" and data["key_id"] == "abc123" and data["event"] == "x"
    for secret in ("hunter2", "s" * 43):
        assert secret not in line
    rec2 = logging.LogRecord("t", logging.INFO, "", 0, "pepper is pepper-value-that-must-not-leak-123456", (), None)
    SecretRedactionFilter().filter(rec2)
    assert "pepper-value" not in rec2.getMessage()


# ------------------------------------------------------------ OPS1 backups

def _seed_sqlite(url, evidence_dir):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.integrity import build_manifest
    eng = create_engine(url)
    models.Base.metadata.create_all(eng)
    job_dir = Path(evidence_dir) / "job_1"
    job_dir.mkdir(parents=True)
    shot = job_dir / "cart.png"
    shot.write_bytes(b"\x89PNG fake screenshot")
    finding = {"pattern_code": "DP-02", "step_name": "cart", "layer": 1, "confidence": 1.0,
               "explanation": "Pre-ticked.", "evidence": {"evidence_tier": "provable"}}
    manifest = build_manifest(1, "Shop", {"cart": str(shot)}, [finding])
    with Session(eng) as db:
        db.add(models.AuditJob(id=1, adapter_name="x", site_name="Shop", status="done", org="team",
                               evidence_manifest_json=json.dumps(manifest)))
        db.add(models.ViolationRecord(job_id=1, pattern_code="DP-02", pattern_name="Basket Sneaking",
                                      step_name="cart", confidence=1.0, layer=1, explanation="Pre-ticked.",
                                      evidence_json=json.dumps(finding["evidence"])))
        db.commit()
    eng.dispose()


def test_a_backup_restores_and_its_evidence_still_matches(tmp_path, monkeypatch):
    from scripts import backup
    monkeypatch.setenv("BACKUP_PASSPHRASE", "correct horse battery staple")
    url = "sqlite:///" + (tmp_path / "live.db").as_posix()
    evidence = tmp_path / "evidence"
    _seed_sqlite(url, evidence)
    path = backup.create(str(tmp_path / "backups"), url, str(evidence))
    assert b"fake screenshot" not in Path(path).read_bytes()          # encrypted at rest
    report = backup.verify(path)
    assert report["passed"] and report["audits_checked"] == 1 and report["audits_intact"] == 1
    target = "sqlite:///" + (tmp_path / "restored.db").as_posix()
    backup.restore(path, target, str(tmp_path / "restored-evidence"))
    assert backup.table_counts(target)["audit_jobs"] == 1
    assert (tmp_path / "restored-evidence" / "job_1" / "cart.png").read_bytes() == b"\x89PNG fake screenshot"


def test_a_tampered_truncated_or_wrongly_keyed_backup_is_refused(tmp_path, monkeypatch):
    from scripts import backup
    monkeypatch.setenv("BACKUP_PASSPHRASE", "correct horse battery staple")
    url = "sqlite:///" + (tmp_path / "live.db").as_posix()
    _seed_sqlite(url, tmp_path / "evidence")
    path = Path(backup.create(str(tmp_path / "b"), url, str(tmp_path / "evidence")))
    data = bytearray(path.read_bytes())
    tampered = tmp_path / "tampered.ubk"
    data[60] ^= 1
    tampered.write_bytes(bytes(data))
    truncated = tmp_path / "truncated.ubk"
    truncated.write_bytes(path.read_bytes()[:-10])
    for bad in (tampered, truncated):
        with pytest.raises(backup.BackupError):
            backup.verify(str(bad))
    monkeypatch.setenv("BACKUP_PASSPHRASE", "a different passphrase entirely")
    with pytest.raises(backup.BackupError, match="authentication"):
        backup.verify(str(path))


def test_old_backups_are_pruned(tmp_path):
    from scripts import backup
    (tmp_path / "ulterior-20200101T000000Z.ubk").write_bytes(b"x")
    (tmp_path / "ulterior-29990101T000000Z.ubk").write_bytes(b"x")
    assert backup.prune(str(tmp_path), 30) == ["ulterior-20200101T000000Z.ubk"]


# ------------------------------------------------------------ RET1 deletion proof

def test_every_deletion_is_verified_and_recorded(tmp_path, monkeypatch):
    import capture.funnel_walker as fw
    from app import retention
    monkeypatch.setattr(fw, "DEFAULT_EVIDENCE_DIR", str(tmp_path))
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="x", status="done", org="del" + uuid.uuid4().hex[:4])
        db.add(job)
        db.commit()
        jid = job.id
        (tmp_path / f"job_{jid}").mkdir()
        (tmp_path / f"job_{jid}" / "a.png").write_bytes(b"x")
        (tmp_path / f"job_{jid}.a1.tmp").mkdir()
        result = retention.delete_jobs(db, [db.get(models.AuditJob, jid)], "api_delete", "k123")
    assert result["verified"] == 1 and not (tmp_path / f"job_{jid}").exists()
    with SessionLocal() as db:
        rec = db.query(models.DeletionRecord).filter_by(job_id=jid).one()
        assert rec.verified == 1 and rec.deleted_by == "k123" and rec.files_removed == 1
    # Something of it comes back (an old restore): the report says so.
    (tmp_path / f"job_{jid}").mkdir()
    rep = retention.deletion_report(1)
    assert any(p["job_id"] == jid for p in rep["problems"])
    cleaned = retention.reconcile_storage()                      # ...and the sweep removes it
    assert cleaned["orphan_folders"] >= 1 and not (tmp_path / f"job_{jid}").exists()


# ------------------------------------------------------------ CRLF

def test_the_windows_crlf_failure_cannot_come_back():
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.html text eol=lf" in attrs and "*.py text eol=lf" in attrs
    src = (ROOT / "tests" / "test_api_surface.py").read_text(encoding="utf-8")
    assert '"is not sent to us" in " ".join(r.text.split())' in src


# ------------------------------------------------------------ operator tools

def test_the_key_cli_creates_lists_and_revokes(capsys):
    from scripts import manage_keys
    org = "cli" + uuid.uuid4().hex[:6]
    assert manage_keys.main(["create", "--org", org, "--role", "org_admin", "--label", "cli test"]) == 0
    out = capsys.readouterr().out
    key = out.split("store it now): ")[1].strip()
    key_id = key.split("_")[1]
    assert manage_keys.main(["list", "--org", org]) == 0 and key_id in capsys.readouterr().out
    from app.keys import lookup
    assert lookup(key).org == org
    assert manage_keys.main(["revoke", key_id]) == 0
    assert lookup(key) is None


def test_the_exposure_scanner_lists_every_delete(tmp_path, capsys):
    from scripts import exposure_check
    log = tmp_path / "railway.log"
    log.write_text('2026-11-20T10:01:02Z 10.0.0.9:5531 - "DELETE /audits/42 HTTP/1.1" 204\n'
                   '2026-11-20T10:01:05Z 10.0.0.9:5531 - "DELETE /audits HTTP/1.1" 200\n'
                   '2026-11-20T10:02:00Z 10.0.0.9:5531 - "GET /audits?limit=20 HTTP/1.1" 200\n', encoding="utf-8")
    assert exposure_check.main([str(log)]) == 0
    out = capsys.readouterr()
    rows = [l for l in out.out.splitlines()[1:] if l]
    assert len(rows) == 3 and sum("DELETE" in r for r in rows) == 2 and "10.0.0.9" in rows[0]
    assert "2 DELETE call(s)" in out.err


def test_the_isolation_check_reports_failures_honestly():
    """Run where the network is NOT isolated (this test machine), the direct
    checks must not claim success they did not see -- unless the machine
    really has no route out."""
    from scripts.verify_isolation import run
    results = {r["check"]: r for r in run("", "http://example.com/", browser=False)}
    assert results["EGRESS_PROXY_URL is configured"]["passed"] is False
