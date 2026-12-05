"""
Regression tests for the pre-deployment hardening checks: config fail-fast,
security headers, sanitized errors with correlation IDs, and rate limiting.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import logging
import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app
from app.middleware import limiter, SlidingWindowLimiter
from app import config


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


@pytest.fixture
def client(monkeypatch):
    limiter.reset()
    # These tests are about the per-minute rate limit, not the per-workspace
    # cap on simultaneous audits (tested in test_saas_foundations.py).
    monkeypatch.setattr(config, "MAX_ACTIVE_AUDITS_PER_ORG", 1000)
    return TestClient(app, raise_server_exceptions=False)


# --- Check 4: security headers ---------------------------------------------

def test_security_headers_present(client):
    # /healthz, not "/": the root now serves the landing page (HTML), which
    # correctly gets the document policy tested below. This test is about
    # what every API response carries, so it asks an API route.
    r = client.get("/healthz")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Referrer-Policy"] == "no-referrer"


def test_hsts_absent_outside_production(client):
    # HSTS over plain HTTP is meaningless and can lock devs out of localhost.
    assert not config.IS_PRODUCTION
    r = client.get("/healthz")
    assert "Strict-Transport-Security" not in r.headers


# --- Check 3: error handling ------------------------------------------------

def test_correlation_id_on_every_response(client):
    for path in ("/healthz", "/"):
        r = client.get(path)
        assert len(r.headers.get("X-Correlation-ID", "")) > 0, path


def test_the_root_serves_the_landing_page_under_the_document_policy(client):
    """The public address is the first impression, so "/" is a page now. It
    must still carry the strict HTML policy: no third-party origin may run
    code or be framed, and the legal disclaimer must be on it."""
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    csp = r.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp
    assert "frame-ancestors 'self'" in csp
    assert "script-src 'self'" in csp and "https:" not in csp
    assert r.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert "not a legal determination" in r.text
    # Its assets are served, and a machine probe still has a JSON answer.
    for asset in ("/landing/landing.css", "/landing/landing.js"):
        assert client.get(asset).status_code == 200, asset
    assert client.get("/healthz").json() == {"status": "ok"}


def test_404_includes_correlation_id(client):
    r = client.get("/audits/999999")
    assert r.status_code == 404
    assert r.json()["correlation_id"]


def test_500_leaks_nothing(client):
    @app.get("/__leak_probe")
    def _probe():
        raise RuntimeError("password=SUPERSECRET host=10.0.0.5 /srv/app/secret.py")

    logging.disable(logging.CRITICAL)
    try:
        r = client.get("/__leak_probe")
    finally:
        logging.disable(logging.NOTSET)

    assert r.status_code == 500
    body = r.text
    assert "SUPERSECRET" not in body
    assert "/srv/app" not in body
    assert "10.0.0.5" not in body
    assert "Traceback" not in body
    assert r.json()["correlation_id"]


# --- Check 5: rate limiting -------------------------------------------------

def test_audit_endpoint_rate_limited(client):
    codes = [
        client.post("/audits", json={"adapter_name": "ecommerce_clean_demo"}).status_code
        for _ in range(config.RATE_LIMIT_AUDIT_PER_MINUTE + 2)
    ]
    assert codes.count(429) >= 2
    assert codes.count(200) == config.RATE_LIMIT_AUDIT_PER_MINUTE


def test_rate_limit_response_has_retry_after(client):
    for _ in range(config.RATE_LIMIT_AUDIT_PER_MINUTE + 1):
        r = client.post("/audits", json={"adapter_name": "ecommerce_clean_demo"})
    assert r.status_code == 429
    assert r.headers["Retry-After"]


class _FakeClock:
    """A clock that only moves when the test says so.

    The version of these tests that used the real clock passed on Linux and
    FAILED on Windows: `time.monotonic()` there advances in ~15.6 ms steps, so
    two back-to-back calls return the identical float and nothing had "aged"
    between them. A limiter test whose result depends on how fast the host's
    timer ticks is not testing the limiter.
    """

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_a_zero_width_window_never_blocks():
    """Nothing can be inside a window of zero length, so every hit is allowed.
    This is the boundary case, and it is asserted with a frozen clock so it
    means the same thing on every platform."""
    clock = _FakeClock()
    lim = SlidingWindowLimiter(clock=clock)
    assert lim.check("k", limit=1, window_seconds=0) is True
    assert lim.check("k", limit=1, window_seconds=0) is True


def test_a_hit_inside_the_window_is_blocked():
    clock = _FakeClock()
    lim = SlidingWindowLimiter(clock=clock)
    assert lim.check("k", limit=1, window_seconds=60) is True
    clock.advance(59)
    assert lim.check("k", limit=1, window_seconds=60) is False, (
        "a second request 59 seconds into a 60-second window must be refused"
    )


def test_the_window_actually_expires_once_time_passes():
    """The behaviour the old test was reaching for, now actually exercised:
    the limiter must FORGET a hit, not merely refuse a fast second one."""
    clock = _FakeClock()
    lim = SlidingWindowLimiter(clock=clock)
    assert lim.check("k", limit=1, window_seconds=60) is True
    clock.advance(61)
    assert lim.check("k", limit=1, window_seconds=60) is True, (
        "the first hit is older than the window and must no longer count"
    )


def test_keys_do_not_share_a_budget():
    """One noisy client must not rate-limit everybody else."""
    clock = _FakeClock()
    lim = SlidingWindowLimiter(clock=clock)
    assert lim.check("client-a", limit=1, window_seconds=60) is True
    assert lim.check("client-a", limit=1, window_seconds=60) is False
    assert lim.check("client-b", limit=1, window_seconds=60) is True


# --- Check 1: config fail-fast ----------------------------------------------

def _valid_keys(monkeypatch):
    keys = ["k" * 32]
    monkeypatch.setattr(config, "API_KEYS", keys)
    monkeypatch.setattr(config, "ADMIN_API_KEYS", keys)
    monkeypatch.setattr(config, "_raw_admin", keys[0])          # set explicitly, as production requires
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://a.com")
    # 2.17: env keys only during the migration window, and a pepper always.
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", True)
    monkeypatch.setattr(config, "KEY_PEPPER", "p" * 48)
    monkeypatch.setattr(config, "REQUIRE_DOMAIN_VERIFICATION", True)     # the production default
    monkeypatch.setattr(config, "ACTION_POLICY", "read_only")


def test_production_requires_explicit_admin_keys_and_a_public_demo_url(monkeypatch):
    _valid_keys(monkeypatch)
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["https://a.com"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "_raw_admin", "")
    with pytest.raises(config.ConfigError, match="ADMIN_API_KEYS is not set"):
        config.validate()
    monkeypatch.setattr(config, "_raw_admin", "k" * 32)
    monkeypatch.setattr(config, "PUBLIC_DEMO_ENABLED", True)
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "http://127.0.0.1:8000")
    with pytest.raises(config.ConfigError, match="PUBLIC_BASE_URL"):
        config.validate()


def test_production_rejects_sqlite(monkeypatch):
    _valid_keys(monkeypatch)
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "DATABASE_URL", "sqlite:///./x.db")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["https://a.com"])
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./x.db")
    with pytest.raises(config.ConfigError, match="SQLite"):
        config.validate()


def test_production_rejects_wildcard_cors(monkeypatch):
    _valid_keys(monkeypatch)
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["*"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    with pytest.raises(config.ConfigError, match=r"\*"):
        config.validate()


def test_production_requires_db_tls(monkeypatch):
    _valid_keys(monkeypatch)
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@h/d")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["https://a.com"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d")
    with pytest.raises(config.ConfigError, match="sslmode"):
        config.validate()


def test_valid_production_config_passes(monkeypatch):
    _valid_keys(monkeypatch)
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["https://a.com"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    config.validate()


def test_debug_defaults_off():
    assert config.DEBUG is False


# --- New: authentication is mandatory in production ------------------------

def test_production_refuses_to_start_without_api_keys(monkeypatch):
    """2.17: keys live in the database, so "no key at all" is checked at
    startup once the database is up -- and the server refuses to serve."""
    from app import keys
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "API_KEYS", [])
    monkeypatch.setattr(config, "ADMIN_API_KEYS", [])
    monkeypatch.setattr(keys, "active_key_count", lambda max_age=30.0: 0)
    with pytest.raises(RuntimeError, match="No API key exists"):
        keys.require_usable_keys()
    monkeypatch.setattr(keys, "active_key_count", lambda max_age=30.0: 1)
    keys.require_usable_keys()


def test_production_refuses_plaintext_env_keys_and_a_missing_pepper(monkeypatch):
    _valid_keys(monkeypatch)
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["https://a.com"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", False)
    with pytest.raises(config.ConfigError, match="plaintext keys"):
        config.validate()
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", True)
    monkeypatch.setattr(config, "KEY_PEPPER", "")
    with pytest.raises(config.ConfigError, match="KEY_PEPPER"):
        config.validate()


def test_production_rejects_short_api_keys(monkeypatch):
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(config, "API_KEYS", ["short"])
    monkeypatch.setattr(config, "ADMIN_API_KEYS", ["short"])
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    monkeypatch.setattr(config, "CORS_ALLOW_ORIGINS", ["https://a.com"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d?sslmode=require")
    with pytest.raises(config.ConfigError, match="brute-forceable"):
        config.validate()


def test_a_demo_run_does_not_rate_limit_itself(client):
    """The demo stopped mid-presentation with "Lost contact with the server
    (429)". Nothing was lost: the page had rate-limited ITSELF.

    Status polling runs every 900ms while an audit walks the funnel, and
    neither that poll nor any static file matched a route rule -- so they
    shared one 60-per-minute bucket with the stylesheets, the scripts and the
    storefront inside the iframe. A page load, an iframe, two audits and one
    refresh is about fifty requests. Two more runs and the demo dies in front
    of whoever is watching.

    This walks a realistic rehearsal and asserts none of it is refused.
    """
    for _ in range(3):
        for path in ("/demo/", "/demo/demo.css", "/demo/demo.js",
                     "/storefront-clean/cart.html", "/storefront/cart.html"):
            assert client.get(path).status_code != 429, f"{path} was rate limited"

    # Two audits' worth of polling, at 900ms over ~10s each.
    for _ in range(30):
        assert client.get("/demo-audit/999999").status_code != 429, (
            "status polling was rate limited during a normal demo run"
        )


def test_the_expensive_endpoints_are_still_limited(client):
    """The budgets were raised for cheap requests only. Launching a headless
    browser for an unauthenticated caller is the thing the limiter exists for,
    and it must still stop."""
    from app import config
    codes = [
        client.post("/demo-audit", json={"adapter_name": "hosted_clean_demo"}).status_code
        for _ in range(config.RATE_LIMIT_AUDIT_PER_MINUTE + 3)
    ]
    assert 429 in codes, "the public demo endpoint no longer has a limit"
