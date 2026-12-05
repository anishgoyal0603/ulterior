"""
WS2: tenant isolation, scoped and revocable keys (2.17).

Two independent organisations (A and B), each with a member key and an
org_admin key, plus the operator (superadmin). Every route that reads,
changes or deletes customer data is called with one organisation's keys
against the other organisation's data, and must behave exactly as if that
data did not exist. The two DELETE routes the external audit flagged --
DELETE /audits/{id} and DELETE /audits -- are covered first.
"""
import json
import sys
import uuid
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from fastapi.testclient import TestClient
from fastapi.routing import APIRoute

from app import config, keys, models
from app.db import SessionLocal, init_db
from app.main import app
from app.middleware import limiter


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


@pytest.fixture
def world(monkeypatch):
    """Fresh organisations and keys for each test; legacy env keys off, so
    only the database keys authenticate."""
    monkeypatch.setattr(config, "API_KEYS", ["legacy-key-that-is-not-used-here-0000"])
    monkeypatch.setattr(config, "KEY_ORGS", {})
    monkeypatch.setattr(config, "ADMIN_API_KEYS", [])
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", False)
    monkeypatch.setattr(config, "RUN_AUDIT_WORKERS", False)
    monkeypatch.setattr(config, "RATE_LIMIT_DELETE_PER_HOUR", 1000)
    limiter.reset()
    tag = uuid.uuid4().hex[:6]
    w = {"a": f"orga{tag}", "b": f"orgb{tag}"}
    with SessionLocal() as db:
        for side in ("a", "b"):
            w[side + "_member"], _ = keys.create_key(db, w[side], "member", "test")
            w[side + "_admin"], _ = keys.create_key(db, w[side], "org_admin", "test")
        w["operator"], _ = keys.create_key(db, "team", "superadmin", "test")
    w["client"] = TestClient(app, raise_server_exceptions=False)
    yield w
    with SessionLocal() as db:
        for j in db.query(models.AuditJob).filter(models.AuditJob.org.in_((w["a"], w["b"]))):
            if j.status in ("pending", "running"):
                j.status = "cancelled"
        db.commit()


def _h(key):
    return {"X-API-Key": key}


def _done_job(org, site="Shop"):
    with SessionLocal() as db:
        job = models.AuditJob(adapter_name="self-serve", site_name=site, status="done", org=org,
                              evidence_manifest_json=json.dumps({"fingerprint": "x" * 64, "screenshots": [],
                                                                 "findings_sha256": "", "findings_count": 1}))
        db.add(job)
        db.commit()
        db.add(models.ViolationRecord(job_id=job.id, pattern_code="DP-02", pattern_name="Basket Sneaking",
                                      step_name="cart", confidence=1.0, layer=1, explanation="Pre-ticked.",
                                      evidence_json='{"evidence_tier": "provable"}'))
        db.commit()
        return job.id


def _exists(job_id):
    with SessionLocal() as db:
        return db.get(models.AuditJob, job_id) is not None


# ------------------------------------------------------------ the two DELETE routes

def test_an_org_admin_cannot_delete_another_organisations_audit(world):
    c, a_job, b_job = world["client"], _done_job(world["a"]), _done_job(world["b"])
    r = c.delete(f"/audits/{b_job}", headers=_h(world["a_admin"]))
    assert r.status_code == 404 and _exists(b_job), "cross-tenant delete must look like a missing audit"
    assert c.delete(f"/audits/{a_job}", headers=_h(world["a_admin"])).status_code == 204
    assert not _exists(a_job)


def test_a_member_key_cannot_delete_at_all(world):
    c, a_job = world["client"], _done_job(world["a"])
    assert c.delete(f"/audits/{a_job}", headers=_h(world["a_member"])).status_code == 403
    assert c.delete("/audits", headers=_h(world["a_member"])).status_code == 403
    assert _exists(a_job)


def test_an_organisation_purge_never_reaches_another_organisation(world):
    c = world["client"]
    a1, a2, b1 = _done_job(world["a"]), _done_job(world["a"]), _done_job(world["b"])
    r = c.delete("/audits", headers=_h(world["a_admin"]))
    assert r.status_code == 200 and r.json()["scope"] == "org"
    assert not _exists(a1) and not _exists(a2) and _exists(b1)


def test_the_global_purge_is_operator_only_and_needs_confirmation(world, monkeypatch):
    c = world["client"]
    assert c.delete("/audits?scope=all", headers=_h(world["a_admin"])).status_code == 403
    assert c.delete("/audits?scope=all&confirm=DELETE-EVERY-ORGANISATION",
                    headers=_h(world["a_admin"])).status_code == 403
    assert c.delete("/audits?scope=all", headers=_h(world["operator"])).status_code == 400
    # The confirmed operator purge works -- without wiping the shared test database.
    import app.main as main
    seen = {}

    def fake_delete(db, jobs, reason, by):
        seen.update(n=len(jobs), reason=reason, by=by)
        return {"jobs_deleted": len(jobs), "violations_deleted": 0, "files_removed": 0, "verified": len(jobs)}
    monkeypatch.setattr(main, "delete_jobs", fake_delete)
    r = c.delete("/audits?scope=all&confirm=DELETE-EVERY-ORGANISATION", headers=_h(world["operator"]))
    assert r.status_code == 200 and seen["reason"] == "global_purge"


# ------------------------------------------------------------ every data route

def test_no_route_reaches_another_organisations_audit(world):
    c = world["client"]
    a, b = _done_job(world["a"]), _done_job(world["b"])
    for key in (world["a_member"], world["a_admin"]):
        h = _h(key)
        for method, path, body in [
            ("GET", f"/audits/{b}", None),
            ("GET", f"/audits/{b}/report.pdf", None),
            ("GET", f"/audits/{a}/report.pdf?baseline={b}", None),
            ("GET", f"/audits/{b}/verify-evidence", None),
            ("GET", f"/audits/{a}/compare?baseline={b}", None),
            ("GET", f"/audits/{b}/compare?baseline={a}", None),
            ("POST", f"/audits/{b}/cancel", None),
            ("POST", f"/audits/{b}/review", {"reviewer": "Mallory", "outcome": "confirmed", "note": ""}),
        ]:
            r = c.request(method, path, headers=h, json=body)
            assert r.status_code == 404, (method, path, r.status_code)
        listed = {j["id"] for j in c.get("/audits?limit=200", headers=h).json()}
        assert a in listed and b not in listed
    assert c.get("/extension-reports", headers=_h(world["a_admin"])).status_code == 403


def test_summaries_usage_deletions_and_domains_are_per_organisation(world):
    c = world["client"]
    _done_job(world["b"])
    b_del = _done_job(world["b"])
    assert c.delete(f"/audits/{b_del}", headers=_h(world["b_admin"])).status_code == 204
    usage = c.get("/usage", headers=_h(world["a_member"])).json()["organisations"]
    assert world["b"] not in usage
    dels = c.get("/deletions", headers=_h(world["a_admin"])).json()
    assert all(d["org"] == world["a"] for d in dels)
    assert any(d["job_id"] == b_del and d["verified"] for d in c.get("/deletions", headers=_h(world["b_admin"])).json())
    c.post("/domains", headers=_h(world["b_admin"]), json={"domain": f"b-{uuid.uuid4().hex[:6]}.example.com"})
    assert all(d["org"] == world["a"] for d in c.get("/domains", headers=_h(world["a_member"])).json())


# ------------------------------------------------------------ keys

def test_keys_are_scoped_to_their_organisation(world):
    c = world["client"]
    assert c.post("/keys", headers=_h(world["a_admin"]), json={"org": world["b"]}).status_code == 403
    assert c.post("/keys", headers=_h(world["a_admin"]), json={"role": "superadmin"}).status_code == 403
    assert c.post("/keys", headers=_h(world["a_member"]), json={}).status_code == 403
    made = c.post("/keys", headers=_h(world["a_admin"]), json={"label": "ci"}).json()
    assert made["org"] == world["a"] and made["key"].startswith("ult_")
    listed = c.get("/keys", headers=_h(world["a_admin"])).json()
    assert {k["org"] for k in listed} == {world["a"]} and all("key" not in k for k in listed)
    b_key_id = world["b_member"].split("_")[1]
    assert c.delete(f"/keys/{b_key_id}", headers=_h(world["a_admin"])).status_code == 404
    assert c.get("/audits", headers=_h(world["b_member"])).status_code == 200


def test_a_revoked_or_expired_key_stops_working_at_once(world):
    c = world["client"]
    assert c.get("/audits", headers=_h(world["a_member"])).status_code == 200
    key_id = world["a_member"].split("_")[1]
    assert c.delete(f"/keys/{key_id}", headers=_h(world["a_admin"])).status_code == 204
    assert c.get("/audits", headers=_h(world["a_member"])).status_code == 401
    with SessionLocal() as db:
        expired, row = keys.create_key(db, world["a"], "member", "short-lived", expires_days=1)
        row.expires_at = models._utcnow_naive() - timedelta(seconds=1)
        db.commit()
    assert c.get("/audits", headers=_h(expired)).status_code == 401


def test_only_a_keyed_hash_is_stored(world):
    key = world["a_member"]
    key_id, secret = key.split("_")[1], key.split("_", 2)[2]
    with SessionLocal() as db:
        row = db.query(models.ApiKey).filter_by(key_id=key_id).one()
        assert secret not in (row.secret_hash or "") and len(row.secret_hash) == 64
        assert row.secret_hash == keys.hash_secret(secret)


def test_legacy_env_keys_work_only_during_migration(monkeypatch, world):
    c, legacy = world["client"], "legacy-key-" + uuid.uuid4().hex     # the test database outlives a run
    monkeypatch.setattr(config, "API_KEYS", [legacy])
    assert c.get("/audits", headers=_h(legacy)).status_code == 401
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", True)
    monkeypatch.setattr(config, "KEY_ORGS", {legacy: "team"})
    assert c.get("/audits", headers=_h(legacy)).status_code == 200
    # Imported: the same key now works from the database, hashed.
    with SessionLocal() as db:
        keys.import_env_keys(db)
    monkeypatch.setattr(config, "ALLOW_LEGACY_ENV_KEYS", False)
    assert c.get("/audits", headers=_h(legacy)).status_code == 200


def test_every_data_route_requires_a_key(world):
    """No route that touches customer data answers without a key. The public
    ones are listed here on purpose; a new route must be added to one list
    or the other."""
    public = {"/healthz", "/coverage", "/privacy", "/", "/download/ulterior-extension.zip",
              "/extension-reports:POST", "/prices", "/prices/history", "/prices/latest", "/prices/drops",
              "/demo-audit", "/demo-audit/{job_id}", "/docs", "/openapi.json", "/redoc",
              "/docs/oauth2-redirect"}
    c = world["client"]
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.path.startswith("/__"):
            continue          # "/__...": probe routes other test files add to the app
        for method in route.methods - {"HEAD", "OPTIONS"}:
            if route.path in public or f"{route.path}:{method}" in public:
                continue
            path = (route.path.replace("{job_id}", "1").replace("{key_id}", "abcdef123456")
                    .replace("{domain}", "shop.example.com"))
            r = c.request(method, path)
            assert r.status_code in (401, 403), f"{method} {route.path} answered {r.status_code} without a key"
