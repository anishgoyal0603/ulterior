"""
Regression tests for the fifteenth code review (December 2026).
Each test reproduces a reported failure and fails if it returns.
"""
import http.server
import json
import logging
import os
import re
import socketserver
import subprocess
import sys
import threading
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from app import config, models
from app.db import SessionLocal, init_db
from capture.funnel_walker import FunnelTrace
from capture.state_extractor import CheckboxState, PageState, URGENCY_PATTERNS

ROOT = Path(__file__).parent.parent


def _state(step, text="", price=None, line_items=None, checkboxes=None):
    return PageState(url="http://shop.test/" + step, step_name=step, price=price, price_source="dom",
                     line_items=line_items or [], checkboxes=checkboxes or [], buttons=[],
                     full_text=text, urgency_phrases_found=[p for p in URGENCY_PATTERNS
                                                            if re.search(p, text, re.IGNORECASE)],
                     raw_html="", price_currency="₹")


def _box(label, cid="x"):
    cb = CheckboxState(cid, label, True, True)
    cb.input_type = "checkbox"
    cb.group = ""
    return cb


def _saas(*labels):
    from detectors.layer1_flow import detect_saas_billing
    return detect_saas_billing(FunnelTrace("t", states=[_state("c", checkboxes=[_box(l, f"b{i}") for i, l in
                                                                                enumerate(labels)])]))


def _sneaking(*labels):
    from detectors.layer1_rules import detect_basket_sneaking_and_prechecked
    return detect_basket_sneaking_and_prechecked(
        FunnelTrace("t", states=[_state("c", checkboxes=[_box(l, f"b{i}") for i, l in enumerate(labels)])]))


def _drip(first, last):
    from detectors.layer1_rules import detect_drip_pricing
    return detect_drip_pricing(FunnelTrace("t", states=[first, last]))


# ================================================================ 1.1 CI

_APP_VARS = ("APP_ENV", "DATABASE_URL", "API_KEYS", "ADMIN_API_KEYS", "KEY_PEPPER", "ALLOW_LEGACY_ENV_KEYS",
             "REQUIRE_DOMAIN_VERIFICATION", "ACTION_POLICY", "EGRESS_PROXY", "EGRESS_PROXY_URL",
             "EGRESS_PROXY_URL_TRUSTED", "CORS_ALLOW_ORIGINS", "PUBLIC_BASE_URL", "ALLOW_LOCAL_TARGETS")


def _child_env(**overrides):
    """The current environment without this app's settings, plus `overrides`.
    Not a bare {"PATH": ...}: on Windows a child Python without SystemRoot
    cannot import asyncio (WinError 10106 from _overlapped)."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in _APP_VARS}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(overrides)
    return env


def _ci_steps():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    steps = []
    for block in re.split(r"\n      - name: ", text)[1:]:
        name = block.splitlines()[0].strip()
        env = dict(re.findall(r"\n          ([A-Z_]+): \"?([^\n\"]*)\"?", block.split("        run:")[0]))
        run = re.search(r"\n        run: (.+)", block)
        steps.append((name, env, run.group(1).strip() if run else ""))
    return steps


def test_every_production_config_check_in_ci_passes():
    """The CI step set APP_ENV=production with API_KEYS and no KEY_PEPPER,
    which 2.17 refuses: python-tests failed on every push."""
    checks = [s for s in _ci_steps() if s[1].get("APP_ENV") == "production" and "config.validate()" in s[2]]
    assert len(checks) >= 2
    for name, env, run in checks:
        full = _child_env(**env)
        code = re.search(r'python -c "(.+)"', run).group(1)
        out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=full, capture_output=True,
                             text=True, timeout=60)
        assert out.returncode == 0, (name, out.stdout[-500:], out.stderr[-1500:])


# ================================================================ 1.2 compose

def test_compose_makes_the_first_key_before_the_api_starts():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "docker compose run --rm api python -m scripts.manage_keys create" in compose
    assert "docker compose exec api python -m scripts.manage_keys create" not in compose
    doc = (ROOT / "docs" / "security" / "SECURE_STAGING.md").read_text(encoding="utf-8")
    assert "docker compose run --rm api python -m scripts.manage_keys create" in doc


def test_manage_keys_works_on_an_empty_database(tmp_path):
    db = tmp_path / "fresh.db"
    env = _child_env(APP_ENV="development", DATABASE_URL=f"sqlite:///{db.as_posix()}", KEY_PEPPER="p" * 48)
    out = subprocess.run([sys.executable, "-m", "scripts.manage_keys", "create", "--org", "team",
                          "--role", "superadmin", "--label", "operator"],
                         cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-1500:]
    assert "KEY (shown once" in out.stdout


def test_the_worker_can_reach_the_llm_through_the_egress_proxy():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    worker = compose[compose.index("\n  worker:"):compose.index("\n  egress:")]
    assert "LLM_PROXY_URL: http://egress:8899" in worker
    assert "networks: [backend]" in worker


def test_the_llm_client_uses_the_proxy_when_one_is_set(monkeypatch):
    import anthropic
    from detectors import layer3_language
    seen = {}

    class Fake:
        def __init__(self, **kw):
            seen.update(kw)
            self.messages = SimpleNamespace(create=lambda **k: SimpleNamespace(
                content=[SimpleNamespace(text='{"findings": []}')], usage=None))

    monkeypatch.setattr(anthropic, "Anthropic", Fake)
    monkeypatch.setattr(config, "LLM_PROXY_URL", "http://egress:8899")
    layer3_language._call_anthropic(["No thanks"], [])
    assert seen.get("http_client") is not None
    seen.clear()
    monkeypatch.setattr(config, "LLM_PROXY_URL", "")
    layer3_language._call_anthropic(["No thanks"], [])
    assert "http_client" not in seen


# ================================================================ 1.3 scope

def test_the_sandbox_applies_only_on_sandbox_hosts():
    from capture.action_policy import decide
    sandbox = ("staging.shop.example",)
    assert decide("staging_sandbox", "POST", "https://staging.shop.example/checkout/complete",
                  sandbox_domains=sandbox) is None
    # Off the sandbox host: the read_only rules.
    assert decide("staging_sandbox", "POST", "https://shop.example/checkout/complete", sandbox_domains=sandbox)
    assert decide("staging_sandbox", "POST", "https://api.razorpay.com/v1/payments", sandbox_domains=sandbox)
    # No scope at all: sandbox nowhere.
    assert decide("staging_sandbox", "POST", "https://staging.shop.example/checkout/complete", sandbox_domains=())


def test_the_audit_scope_comes_from_the_organisations_domains():
    from capture.action_policy import scope_for_job
    init_db()
    org = "scope" + uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        db.add(models.VerifiedDomain(org=org, domain="shop.example", token="t",
                                     verified_at=models._utcnow_naive(), sandbox_payments=0))
        db.add(models.VerifiedDomain(org=org, domain="staging.other.example", token="u",
                                     verified_at=models._utcnow_naive(), sandbox_payments=1))
        db.add(models.VerifiedDomain(org=org, domain="unproven.example", token="v"))
        db.commit()
        on = scope_for_job(db, org, ["https://shop.example/p"], True)
        off = scope_for_job(db, org, ["https://shop.example/p"], False)
        none = scope_for_job(db, org, None, True)
    assert sorted(on["verified"]) == ["shop.example", "staging.other.example"]
    assert on["sandbox"] == ("staging.other.example",)
    assert off["verified"] is None and none is None


def _guard(scope, policy=None, trusted=()):
    from capture.action_policy import ACTIVE_SCOPE
    from capture.navigation_guard import NavigationGuard
    token = ACTIVE_SCOPE.set(scope)
    try:
        return NavigationGuard(trusted_origins=list(trusted), policy=policy)
    finally:
        ACTIVE_SCOPE.reset(token)


def _req(url, rtype="document", top=True):
    frame = SimpleNamespace(parent_frame=None if top else object())
    return SimpleNamespace(url=url, resource_type=rtype, frame=frame, method="GET",
                           is_navigation_request=lambda: True, post_data=None)


def test_pages_load_only_from_verified_domains():
    g = _guard({"verified": ("shop.example",), "sandbox": ()})
    assert g._scope_refusal(_req("https://shop.example/p")) is None
    assert g._scope_refusal(_req("https://www.shop.example/p")) is None
    assert g._scope_refusal(_req("https://checkout.shop.example/pay")) is None
    assert g._scope_refusal(_req("https://unverified-competitor.com/checkout"))
    # Scripts and iframes are not pages.
    assert g._scope_refusal(_req("https://cdn.example.net/app.js", rtype="script")) is None
    assert g._scope_refusal(_req("https://widget.example.net/", top=False)) is None
    # No scope (verification off): no restriction.
    assert _guard(None)._scope_refusal(_req("https://anything.example/")) is None


def test_the_job_runner_sets_the_scope(monkeypatch):
    from app import tasks
    from capture.action_policy import ACTIVE_SCOPE
    init_db()
    org = "runner" + uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        db.add(models.VerifiedDomain(org=org, domain="shop.example", token="t", verified_at=models._utcnow_naive()))
        job = models.AuditJob(adapter_name="self-serve", status="running", org=org, attempts=1,
                              request_json=json.dumps({"target_urls": ["https://shop.example/p"]}))
        db.add(job)
        db.commit()
        jid = job.id
    seen = {}

    def walk(adapter, screenshot_dir=None, should_stop=None):
        seen["scope"] = ACTIVE_SCOPE.get()
        return FunnelTrace("t", states=[_state("p", "Lamp ₹299", 299.0)])
    monkeypatch.setattr(tasks, "walk_funnel", walk)
    monkeypatch.setattr(tasks, "validate_target_url", lambda u: u)
    monkeypatch.setattr(config, "REQUIRE_DOMAIN_VERIFICATION", True)
    before = ACTIVE_SCOPE.get()
    tasks._run_job(jid, None, ["https://shop.example/p"], attempt=1)
    assert seen["scope"]["verified"] == ("shop.example",)
    # ...and put back afterwards: the worker thread's next job starts clean.
    assert ACTIVE_SCOPE.get() == before


class _TwoHosts:
    """One server reachable as 127.0.0.1 (the "verified" host) and as
    localhost (any other host)."""

    def __init__(self, routes):
        received = self.received = []
        port_box = {}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self):
                received.append((self.command, self.headers.get("Host", "").split(":")[0], self.path))
                out = routes.get(self.path)
                if callable(out):
                    out = out(port_box["port"])
                status, headers, body = out or (200, {"Content-Type": "text/html"}, b"<p>ok</p>")
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._reply()

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self._reply()

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.port = port_box["port"] = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.verified = f"http://127.0.0.1:{self.port}"
        self.other = f"http://localhost:{self.port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _browse(monkeypatch, scope, origins, actions, policy=None):
    pytest.importorskip("playwright")
    from capture.action_policy import ACTIVE_POLICY, ACTIVE_SCOPE
    from capture.browser import launch_browser, new_guarded_page, playwright_session
    monkeypatch.setattr(config, "EGRESS_PROXY", False)
    monkeypatch.setattr(config, "EGRESS_PROXY_URL", "")
    t1 = ACTIVE_SCOPE.set(scope)
    t2 = ACTIVE_POLICY.set(policy or "read_only")
    try:
        with playwright_session() as p:
            browser = launch_browser(p)
            page, guard = new_guarded_page(browser, trusted_origins=list(origins))
            result = actions(page)
            browser.close()
    finally:
        ACTIVE_SCOPE.reset(t1)
        ACTIVE_POLICY.reset(t2)
    return guard, result


def test_a_redirect_or_link_to_an_unverified_site_is_not_followed(monkeypatch):
    redirect = lambda port: (302, {"Location": f"http://localhost:{port}/other"}, b"")
    two_hop = lambda port: (302, {"Location": f"http://127.0.0.1:{port}/hop"}, b"")
    hop = lambda port: (302, {"Location": f"http://localhost:{port}/other2"}, b"")
    link = lambda port: (200, {"Content-Type": "text/html"},
                         f'<a id=go href="http://localhost:{port}/clicked">Checkout</a>'.encode())
    s = _TwoHosts({"/": redirect, "/two": two_hop, "/hop": hop, "/links": link})

    def actions(page):
        urls = []
        for path in ("/", "/two", "/links"):
            try:
                page.goto(s.verified + path)
            except Exception:
                pass
            page.wait_for_timeout(300)
            if path == "/links":
                try:
                    page.click("#go", timeout=2000)
                except Exception:
                    pass
                page.wait_for_timeout(500)
            urls.append(page.url)
        return urls

    try:
        guard, urls = _browse(monkeypatch, {"verified": ("127.0.0.1",), "sandbox": ()},
                              [s.verified, s.other], actions)
    finally:
        s.close()
    hosts_hit = [(h, p) for _, h, p in s.received]
    assert ("localhost", "/other") not in hosts_hit           # a one-hop redirect is never followed
    assert ("localhost", "/clicked") not in hosts_hit         # nor a link
    assert not any("localhost" in u for u in urls), urls      # nothing is left open on the other host
    assert any("not a verified domain" in b for b in guard.blocked), guard.blocked


def test_a_sandbox_audit_cannot_write_to_another_host(monkeypatch):
    page_html = lambda port: (200, {"Content-Type": "text/html"}, (
        "<button id=a onclick=\"fetch('/checkout/complete',{method:'POST',body:'x'})\">Same host</button>"
        f"<button id=b onclick=\"fetch('http://localhost:{port}/checkout/complete',{{method:'POST',body:'x'}})\">"
        "Other host</button>").encode())
    s = _TwoHosts({"/": page_html})

    def actions(page):
        page.goto(s.verified + "/")
        for sel in ("#a", "#b"):
            page.click(sel)
            page.wait_for_timeout(400)

    try:
        guard, _ = _browse(monkeypatch, {"verified": None, "sandbox": ("127.0.0.1",)},
                           [s.verified, s.other], actions, policy="staging_sandbox")
    finally:
        s.close()
    posts = [(h, p) for m, h, p in s.received if m == "POST"]
    assert ("127.0.0.1", "/checkout/complete") in posts
    assert ("localhost", "/checkout/complete") not in posts
    assert guard.actions.refused_count == 1


# ================================================================ 1.4 DP-12

@pytest.mark.parametrize("label", ["Monthly loyalty rebate -₹50", "Monthly loyalty rebate (- ₹50)",
                                   "Use my ₹50 monthly wallet balance", "Apply ₹100 monthly cashback",
                                   "Monthly plan ₹0"])
def test_credits_and_repeating_benefits_are_not_repeating_charges(label):
    assert _saas(label) == []


@pytest.mark.parametrize("label", ["Prime membership ₹149/month with rewards", "Pro plan ₹199/month",
                                   "Auto-renew my Pro membership monthly (save ₹100)"])
def test_real_plans_still_are(label):
    assert len(_saas(label)) == 1


# ================================================================ 1.5 DP-08

@pytest.mark.parametrize("name,page", [
    ("Delivery", "Standard delivery ₹49"),
    ("Delivery Fee", "Express delivery fee ₹99"),
    ("Delivery Fee", "Cash on delivery fee ₹40"),
])
def test_a_delivery_tier_with_a_price_discloses_the_fee(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is True


@pytest.mark.parametrize("name,page", [
    ("Delivery Fee", "Delivery Fee: ₹40 FREE"),
    ("Convenience Fee", "0% convenience fee"),
    ("Delivery", "Cash on delivery available"),
    ("Delivery", "Express delivery by Tue"),
])
def test_struck_free_and_zero_percent_fees_do_not_disclose_a_charge(name, page):
    from detectors.layer1_rules import _named_as_a_charge
    assert _named_as_a_charge(name, page) is False


def test_standard_delivery_shown_up_front_is_not_drip():
    first = _state("p", "Kettle ₹457\nStandard delivery ₹49", 457.0)
    last = _state("c", "Kettle ₹457\nDelivery ₹49\nTotal: ₹506", 506.0,
                  line_items=[{"name": "Kettle", "price": 457.0}, {"name": "Delivery", "price": 49.0}])
    assert _drip(first, last) == []


@pytest.mark.parametrize("second", ["Philips LED Bulb 9W (2 Year Warranty)", "Parker Fine Tip Pen"])
def test_products_named_with_warranty_or_tip_are_products(second):
    first = _state("p", "Phone Case ₹299", 299.0)
    last = _state("c", f"2 items\nPhone Case ₹299\n{second} ₹199\nTotal: ₹498", 498.0,
                  line_items=[{"name": "Phone Case", "price": 299.0}, {"name": second, "price": 199.0}])
    assert _drip(first, last) == []


@pytest.mark.parametrize("row", ["Extended Warranty", "Warranty", "Delivery tip", "Tip for your rider"])
def test_warranty_and_tip_rows_are_still_charges(row):
    from detectors.vocab import CHARGE_ADDON_ROW_RE
    assert CHARGE_ADDON_ROW_RE.search(row)


# ================================================================ 2.1 dashboard

def test_dashboard_shows_the_servers_403_reason_and_never_locks_on_it():
    js = (ROOT / "dashboard" / "dashboard.js").read_text(encoding="utf-8")
    body = js[js.index("async function authFetch"):js.index("function escapeHtml")]
    assert "if (r.status === 403 && key)" not in body
    forbidden = body[body.index("if (r.status === 403)"):body.index("if (r.status === 401)")]
    assert "body.detail" in forbidden and "ForbiddenError(detail" in forbidden
    assert "setAuthState" not in forbidden
    dl = js[js.index("async function downloadReport"):js.index("async function downloadReport") + 2600]
    assert "const gen = workspaceGeneration" in dl
    assert dl.count("if (gen !== workspaceGeneration) return;") >= 2
    assert "r.status === 401 || r.status === 403" not in dl


# ================================================================ 2.2 domains and limits

def test_the_verification_file_must_hold_the_token_on_a_line_of_its_own():
    from app import domains
    row = SimpleNamespace(domain="shop.example", token="abc123token")
    assert domains.check(row, txt_lookup=lambda n: [], http_fetch=lambda d: "abc123token\n")[0]
    assert domains.check(row, txt_lookup=lambda n: [], http_fetch=lambda d: "  abc123token  ")[0]
    for page in ("<p>No results for abc123token</p>", "xabc123tokenx", ""):
        assert not domains.check(row, txt_lookup=lambda n: [], http_fetch=lambda d, p=page: p)[0], page


def test_the_verification_fetch_connects_to_the_address_it_checked(monkeypatch):
    """Resolved once, checked, then connected to THAT address: urllib
    resolved again and a rebinding name could be fetched from 127.0.0.1."""
    import socket
    from app import domains
    from app.ssrf_guard import UnsafeURLError
    calls = []

    def fake_getaddrinfo(host, port, *a, **k):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(UnsafeURLError):
        domains._http_token("rebind.example")
    connected = []
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
    monkeypatch.setattr(socket, "create_connection",
                        lambda addr, timeout=None, *a, **k: connected.append(addr) or (_ for _ in ()).throw(OSError("stop")))
    with pytest.raises(OSError):
        domains._http_token("shop.example")
    assert connected == [("93.184.216.34", 443)]


def test_domain_checks_have_their_own_small_rate_limit():
    from app.middleware import _ROUTE_LIMITS
    rule = next(r for r in _ROUTE_LIMITS if r[4] == "POST:domain-verify")
    assert rule[0] == "POST" and rule[2]() <= 10 and rule[5]("/domains/shop.example/verify")
    assert not rule[5]("/domains")


def _ledger_org(n_jobs, hosts=("shop.example",)):
    from app import tasks
    init_db()
    org = "ledger" + uuid.uuid4().hex[:6]
    ids = []
    for i in range(n_jobs):
        ids.append(tasks.submit_audit_job(target_urls=[f"https://{hosts[i % len(hosts)]}/p{i}"], org=org,
                                          enforce_limit=False))
    return org, ids


def test_deleting_audits_does_not_reset_the_daily_limits(monkeypatch):
    from app import domains, retention
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr("app.tasks.validate_target_url", lambda u: u)
    monkeypatch.setattr(config, "MAX_AUDITS_PER_DOMAIN_PER_DAY", 2)
    org, ids = _ledger_org(2)
    with SessionLocal() as db:
        with pytest.raises(domains.LimitExceeded):
            domains.check_daily_limits(db, org, ["https://shop.example/x"])
        retention.delete_jobs(db, db.query(models.AuditJob).filter(models.AuditJob.org == org).all(), "api_delete")
    with SessionLocal() as db:
        assert db.query(models.AuditJob).filter(models.AuditJob.org == org).count() == 0
        with pytest.raises(domains.LimitExceeded):
            domains.check_daily_limits(db, org, ["https://shop.example/x"])


def test_subdomains_of_one_verified_domain_share_its_limit(monkeypatch):
    from app import domains
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr("app.tasks.validate_target_url", lambda u: u)
    monkeypatch.setattr(config, "MAX_AUDITS_PER_DOMAIN_PER_DAY", 2)
    org, _ = _ledger_org(2, hosts=("a.shop.example", "b.shop.example"))
    with SessionLocal() as db:
        db.add(models.VerifiedDomain(org=org, domain="shop.example", token="t", verified_at=models._utcnow_naive()))
        db.commit()
        with pytest.raises(domains.LimitExceeded):
            domains.check_daily_limits(db, org, ["https://c.shop.example/x"])


def test_usage_keeps_deleted_audits_and_their_cost(monkeypatch):
    from app import retention
    from app.costs import usage_summary
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr("app.tasks.validate_target_url", lambda u: u)
    org, ids = _ledger_org(1)
    with SessionLocal() as db:
        job = db.get(models.AuditJob, ids[0])
        job.status = "done"
        job.cost_json = json.dumps({"browser_seconds": 12.0, "pages": 3, "estimated_inr": {"total": 1.5}})
        db.commit()
        retention.delete_jobs(db, [job], "api_delete")
    with SessionLocal() as db:
        u = usage_summary(db, org, 1)["organisations"][org]
    assert u["audits"] == 1 and u["finished"] == 1 and u["pages"] == 3 and u["estimated_inr"] == 1.5


def test_built_in_audits_count_towards_the_organisations_limit(monkeypatch):
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    block = src[src.index("def create_audit"):src.index("def get_audit")]
    assert "if payload.target_urls and (config.REQUIRE_DOMAIN_VERIFICATION" not in block
    # (round 18 moved the check inside the submit lock: built-in audits are
    # passed to it with an empty URL list)
    assert "daily_limits=daily_limits" in block
    tasks_src = (ROOT / "app" / "tasks.py").read_text(encoding="utf-8")
    assert "daily_limits_for=(target_urls or []) if daily_limits else None" in tasks_src


def test_the_submitting_key_is_stored_with_the_audit_in_one_commit(monkeypatch):
    from app import tasks
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    init_db()
    jid = tasks.submit_audit_job(adapter_name="ecommerce_clean_demo", org="ck" + uuid.uuid4().hex[:6],
                                 enforce_limit=False, created_by_key="abc123def456")
    with SessionLocal() as db:
        assert db.get(models.AuditJob, jid).created_by_key == "abc123def456"
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "job.created_by_key = caller.key_id" not in src


# ================================================================ 2.3 DP-05 / DP-12 wording

@pytest.mark.parametrize("line,keep", [
    ("Pro Annual Plan ₹1,999/year — No-Cost EMI available", "₹1,999/year"),
    ("Pro ₹499/month; No-Cost EMI", "₹499/month"),
    ("Pro ₹499/month (No-Cost EMI available)", "₹499/month"),
])
def test_emi_notes_after_a_dash_semicolon_or_bracket_do_not_hide_the_price(line, keep):
    from detectors.layer1_flow import _billing_text
    out = _billing_text(line)
    assert keep in out and "EMI" not in out


@pytest.mark.parametrize("text", ["₹499 year-end sale", "Win ₹500 weekly in our newsletter", "₹999 yearbook"])
def test_promotions_are_not_recurring_prices(text):
    from detectors.layer1_flow import _recurring_price
    assert _recurring_price(text) is None


@pytest.mark.parametrize("text", ["₹499/month", "₹199 a month", "₹999 per year", "₹99 monthly", "Rs. 1,499/yr",
                                  "billed annually"])
def test_recurring_prices_still_are(text):
    from detectors.layer1_flow import _recurring_price
    assert _recurring_price(text) is not None


def test_a_policy_note_does_not_hide_an_auto_renewing_plan():
    label = "I agree to auto-renew my Pro membership monthly (Privacy Policy applies)"
    from detectors.vocab import is_document_or_policy_box
    assert not is_document_or_policy_box(label)
    assert len(_saas(label)) == 1


# ================================================================ 2.4 operations

def test_uvicorn_logs_are_json_too(monkeypatch):
    from app import logging_setup
    lg = logging.getLogger("uvicorn.access")
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(message)s"))
    lg.addHandler(h)
    try:
        logging_setup.configure_logging("json")
        assert isinstance(h.formatter, logging_setup.JsonFormatter)
    finally:
        lg.removeHandler(h)


def test_secrets_inside_nested_log_extras_are_redacted():
    from app.logging_setup import JsonFormatter, SecretRedactionFilter
    rec = logging.LogRecord("t", logging.INFO, "", 0, "request", (), None)
    rec.request = {"headers": {"Authorization": "Bearer abcdefghijklmnop"},
                   "urls": ["postgresql://u:hunter2@db/x"]}
    SecretRedactionFilter().filter(rec)
    line = JsonFormatter().format(rec)
    assert "abcdefghijklmnop" not in line and "hunter2" not in line


def test_a_failed_last_used_write_does_not_reject_a_valid_key(monkeypatch):
    from app import keys
    init_db()
    with SessionLocal() as db:
        plaintext, row = keys.create_key(db, "lu" + uuid.uuid4().hex[:6], "member", "t")
        key_id = row.key_id
    from sqlalchemy.orm import Session
    real_commit = Session.commit

    def broken_commit(self):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(Session, "commit", broken_commit)
    try:
        found = keys.lookup(plaintext)
    finally:
        monkeypatch.setattr(Session, "commit", real_commit)
    assert found is not None and found.key_id == key_id


def test_audit_ids_are_never_reused_on_a_new_sqlite_database(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    eng = create_engine(f"sqlite:///{(tmp_path / 'ids.db').as_posix()}")
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    with S() as db:
        a, b = models.AuditJob(status="done"), models.AuditJob(status="done")
        db.add_all([a, b])
        db.commit()
        last = b.id
        db.delete(b)
        db.commit()
        c = models.AuditJob(status="done")
        db.add(c)
        db.commit()
        assert c.id > last


def test_a_reused_id_is_not_reported_as_a_deleted_audit_coming_back(monkeypatch):
    from app import retention
    init_db()
    with SessionLocal() as db:
        job = models.AuditJob(status="done", org="reuse" + uuid.uuid4().hex[:6])
        db.add(job)
        db.commit()
        db.add(models.DeletionRecord(job_id=job.id, org=job.org, reason="api_delete", verified=1,
                                     deleted_at=job.created_at - timedelta(minutes=5)))
        db.commit()
        jid = job.id
    report = retention.deletion_report(days=1)
    assert not any(p["job_id"] == jid for p in report["problems"])
    with SessionLocal() as db:
        db.delete(db.get(models.AuditJob, jid))
        db.commit()


# ================================================================ 3 hygiene

def test_watchlist_cooldown_starts_only_while_community_is_on():
    js = (ROOT / "extension" / "watchlist.js").read_text(encoding="utf-8")
    assert "if (communityEnabled) dropsAt = Date.now();" in js


def test_the_api_version_is_current():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert 'version="2.4.0"' not in src
    assert re.search(r'version="2\.(19|[2-9]\d)\.\d+"', src)


def test_config_files_keep_lf_on_windows():
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    for entry in (".gitattributes", ".gitignore", ".dockerignore", ".env.example", "requirements*.txt"):
        assert re.search(rf"(?m)^{re.escape(entry)} text eol=lf$", attrs), entry
