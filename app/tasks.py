"""
Background job execution for audit runs.

A full funnel walk takes anywhere from a few seconds (local fixtures) to
a couple of minutes (a real multi-step checkout with network latency), so
this cannot run inside the HTTP request. This module uses a simple
in-process ThreadPoolExecutor -- deliberately, so it's something you can
run and verify with zero extra infrastructure (no Redis, no separate
worker process) while building and testing.

DURABLE JOBS (2.4). The database is the queue: every audit is stored with
everything needed to run it (request_json) before any thread touches it.
Threads only CLAIM a job with an atomic "pending -> running" update, so two
workers -- in one process or several -- can never run the same audit twice.
A running job writes a heartbeat; a job whose heartbeat stops (the server
restarted, the worker was killed) is put back in the queue, up to
JOB_MAX_ATTEMPTS, and then marked failed with a plain explanation. Pending
jobs left behind by a restart are picked up again by the sweep. No Redis,
no new service: PostgreSQL is already required in production.
"""

import asyncio
import json
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
from typing import List, Optional

import os
from urllib.parse import urlsplit

from capture.funnel_walker import walk_funnel, DEFAULT_EVIDENCE_DIR
from capture.funnel_discovery import walk_discovered_funnel
from capture.adapters.base import SiteAdapter, FunnelStep
from detectors.pipeline import audit
from .db import SessionLocal
from .models import AuditJob, ViolationRecord
from .registry import ADAPTER_REGISTRY
from .privacy import redact, redact_evidence, redact_list
from .integrity import build_manifest
from . import config
from sqlalchemy import func
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from detectors.coverage import assess_coverage
from .ssrf_guard import validate_target_url, UnsafeURLError

logger = logging.getLogger(__name__)

def _prepare_worker_thread():
    """Make sure a Playwright browser can actually be launched from this thread.

    WINDOWS ONLY, and it is the difference between the demo working and the
    demo failing on every Windows machine.

    Playwright's sync API starts its driver as a SUBPROCESS. Creating a
    subprocess from asyncio on Windows requires a Proactor event loop; a
    Selector loop raises NotImplementedError. Uvicorn installs
    WindowsSelectorEventLoopPolicy at startup, and that policy is
    process-wide -- so when Playwright calls asyncio.new_event_loop() in this
    worker thread it gets a Selector loop and cannot spawn its driver. The
    audit then fails with NotImplementedError on Windows while working
    perfectly on Linux and in CI, which is exactly the shape of bug that
    survives a green test suite.

    Setting the policy here rather than at import time is deliberate: uvicorn
    sets it during startup, after this module is imported, so an import-time
    call would simply be overwritten. By the time a worker thread runs, the
    server's own loop already exists and keeps running -- changing the policy
    only affects loops created afterwards, which is precisely Playwright's.
    """
    if sys.platform == "win32":
        policy = getattr(asyncio, "WindowsProactorEventLoopPolicy", None)
        if policy is not None and not isinstance(asyncio.get_event_loop_policy(), policy):
            asyncio.set_event_loop_policy(policy())


_executor = ThreadPoolExecutor(max_workers=config.AUDIT_WORKERS, initializer=_prepare_worker_thread)
_queued_lock = threading.Lock()
_queued: set = set()     # job ids handed to this process's executor and not yet finished


def _build_adhoc_adapter(target_urls: List[str]) -> SiteAdapter:
    """
    Self-serve mode: turn a list of user-pasted URLs into a SiteAdapter with
    no code required, one FunnelStep per URL. Every URL is SSRF-validated
    HERE, before the job is even queued -- fail fast, don't burn a worker
    slot on a request that was always going to be rejected.
    """
    steps = []
    for i, url in enumerate(target_urls, start=1):
        validate_target_url(url)  # raises UnsafeURLError, caught by the caller
        steps.append(FunnelStep(name=f"step_{i}", url=url))
    # The host only. split("/")[2] kept "?token=..." when a URL had no path
    # ("https://shop.example?token=secret"), and site_name is printed on the
    # report and stored for the audit's lifetime.
    site_name = (urlsplit(target_urls[0]).hostname or "self-serve audit") if target_urls else "self-serve audit"
    return SiteAdapter(site_name=site_name, funnel_steps=steps)


def _fenced(job_id: int, attempt: int):
    """The WHERE clause that makes a write belong to one attempt: the row is
    still running, still on this attempt, and nobody asked it to stop. A
    worker that stalled past JOB_STALE_SECONDS and was replaced can then no
    longer finish over the top of its replacement."""
    return [AuditJob.id == job_id, AuditJob.status == "running", AuditJob.attempts == attempt]


def _run_job(job_id: int, adapter_name: Optional[str], target_urls: Optional[List[str]],
             use_llm: bool = False, auto_discover: bool = False, attempt: Optional[int] = None):
    import shutil
    db = SessionLocal()
    final_dir = os.path.join(DEFAULT_EVIDENCE_DIR, f"job_{job_id}")
    work_dir = None
    scope_tokens = []
    cost = None          # what the run cost, kept on cancelled and failed audits too
    try:
        job = db.get(AuditJob, job_id)
        if job is None:
            return      # deleted before a worker reached it
        if job.status == "cancelled":
            return      # cancelled between the claim and now
        if attempt is None:
            # Called directly (tests, scripts): claim it here, as a worker would.
            if job.status != "running":
                job.status = "running"
                job.attempts = (job.attempts or 0) + 1
                job.heartbeat_at = _utcnow()
                db.commit()
            attempt = job.attempts or 0
            if not job.attempts:
                job.attempts = attempt = 1
                db.commit()

        import time as _deadline_time
        deadline = _deadline_time.monotonic() + config.MAX_AUDIT_SECONDS

        def should_stop() -> bool:
            """Checked by the walker before every step, so "Stop this audit"
            stops the browser within one page instead of after the walk --
            and so does losing the job to another attempt, or running past
            MAX_AUDIT_SECONDS."""
            # ">=": on Windows the monotonic clock ticks every ~16 ms, so a
            # check made in the same tick as the start read "not yet".
            if _deadline_time.monotonic() >= deadline:
                _time_out(job_id, attempt)
                return True
            with SessionLocal() as check:
                row = check.get(AuditJob, job_id)
                return (row is None or bool(row.cancel_requested) or row.status != "running"
                        or (row.attempts or 0) != attempt)

        # Screenshots go in a folder of THIS ATTEMPT's own, and only become
        # the audit's evidence (job_<id>/) once this attempt's results are
        # committed. Two attempts of one job (a stalled worker and its
        # replacement) used to write into the same folder at once, and a
        # failed attempt's extra screenshots stayed next to the next one's.
        work_dir = os.path.join(DEFAULT_EVIDENCE_DIR, f"job_{job_id}.a{attempt}.tmp")
        shutil.rmtree(work_dir, ignore_errors=True)

        # AG1: what the browser may do is decided here, on the server, from
        # the organisation's verified domains -- never by the page or the
        # request. Read-only unless EVERY target is a verified staging domain
        # the operator marked as using sandbox payments.
        from capture.action_policy import ACTIVE_POLICY, ACTIVE_SCOPE, policy_for_job, scope_for_job
        scope_tokens.append((ACTIVE_POLICY, ACTIVE_POLICY.set(policy_for_job(db, job.org, target_urls))))
        # ...and per HOST: with domain verification on, pages load only from
        # the organisation's verified domains (a redirect to another site is
        # refused), and the sandbox applies only on its sandbox domains.
        # Both are put back when the job ends: a worker thread runs many
        # jobs, and the next one must not start inside this one's scope.
        scope_tokens.append((ACTIVE_SCOPE, ACTIVE_SCOPE.set(
            scope_for_job(db, job.org, target_urls, config.REQUIRE_DOMAIN_VERIFICATION))))
        # COST1: measure this run.
        import time as _time
        from .costs import estimate, folder_bytes, start_llm_meter
        llm_meter = start_llm_meter()
        walk_started = _time.monotonic()

        if auto_discover and target_urls:
            # Discovery mode: one URL in, and the crawler finds its own way to
            # the checkout. The URL was already SSRF-validated in
            # submit_audit_job before this job row was created.
            trace = walk_discovered_funnel(target_urls[0], screenshot_dir=work_dir,
                                           should_stop=should_stop)
            site_name = trace.site_name
        else:
            if adapter_name:
                adapter = ADAPTER_REGISTRY[adapter_name]
            else:
                adapter = _build_adhoc_adapter(target_urls)
            trace = walk_funnel(adapter, screenshot_dir=work_dir, should_stop=should_stop)
            site_name = adapter.site_name

        # A stopped walk is not analysed: findings from half a funnel would
        # read as a complete audit.
        violations = [] if getattr(trace, "cancelled", False) else audit(trace, use_llm=use_llm)
        cost = estimate(_time.monotonic() - walk_started, len(getattr(trace, "states", []) or []),
                        folder_bytes(work_dir), llm_meter)

        db.expire_all()
        job = db.get(AuditJob, job_id)
        if job is None:
            # Deleted while the browser was walking: write nothing.
            logger.info("Audit job %s was deleted while running; its results were discarded", job_id)
            return

        # Cancelled while the browser was walking: stop here, before any
        # finding is written. The screenshots already taken are kept (until
        # the retention period ends) in case the person wants to look.
        if job.cancel_requested:
            done = db.execute(sa_update(AuditJob).where(*_fenced(job_id, attempt)).values(
                status="cancelled", site_name=site_name, completed_at=_utcnow(), cost_json=json.dumps(cost),
                error_message=("Cancelled before it finished. No findings were recorded; "
                               "screenshots taken so far are kept until the retention period ends."))).rowcount
            if done == 1:
                # Promoted while the row is still locked by this UPDATE, so a
                # DELETE /audits/{id} cannot slip in between and have its
                # folder removal undone by a late promote.
                _promote(work_dir, final_dir)
                work_dir = None
            _commit_or_discard(db, final_dir if done == 1 else None)
            return

        safe_discovery = None
        if trace.discovery:
            # The notes quote button and link text straight off the audited
            # page ("Clicked 'Deliver to Rahul Sharma, +91 98765 43210' ...").
            # Every other captured string is redacted before it reaches the
            # database; this one was not, so a logged-in checkout leaked a name
            # and phone number into audit_jobs and back out through the API.
            safe_discovery = dict(trace.discovery)
            for field in ("notes", "stages_reached", "stages_not_found"):
                if isinstance(safe_discovery.get(field), list):
                    safe_discovery[field] = redact_list(safe_discovery[field])

        # Screenshot paths as they will be once promoted to job_<id>/.
        def final_path(path):
            return os.path.join(final_dir, os.path.basename(path)) if path else path

        records, stored = [], []
        for v in violations:
            # PRIVACY: everything derived from captured page content is
            # redacted before it touches the database. Numeric evidence
            # (prices, contrast ratios, pixel dimensions) survives intact —
            # that's the actual proof of a violation and carries no PII.
            evidence_json = json.dumps(redact_evidence(v.evidence))
            shot = (trace.screenshots.get(v.step_name.split(" -> ")[-1].strip())
                    or trace.screenshots.get(v.step_name.split(" -> ")[0].strip()))
            records.append(ViolationRecord(
                job_id=job_id, pattern_code=v.pattern_code, pattern_name=v.pattern_name,
                step_name=v.step_name, confidence=v.confidence, layer=v.layer,
                explanation=redact(v.explanation),
                evidence_json=evidence_json,
                # "cart -> checkout": the finding shows on the LAST page named
                # (where the fee appears), so that is the screenshot it cites.
                screenshot_path=final_path(shot),
            ))
            stored.append({
                "pattern_code": v.pattern_code, "step_name": v.step_name,
                "layer": v.layer, "confidence": v.confidence,
                "explanation": redact(v.explanation), "evidence": json.loads(evidence_json),
            })

        # ONE fenced write: the row becomes "done" only if it is still this
        # attempt's, still running and not asked to stop -- and the findings
        # go in the same transaction. If another attempt took the job over,
        # or it was cancelled at the last moment, nothing of this attempt is
        # written (before, both attempts inserted findings, doubling every
        # count and overwriting the evidence manifest).
        won = db.execute(sa_update(AuditJob).where(
            *_fenced(job_id, attempt),
            func.coalesce(AuditJob.cancel_requested, 0) == 0,
        ).values(
            status="done", completed_at=_utcnow(), site_name=site_name,
            discovery_json=json.dumps(safe_discovery) if safe_discovery is not None else AuditJob.discovery_json,
            # Fingerprint the evidence exactly as stored, in the same commit
            # as the findings, so a report can later be checked against it.
            evidence_manifest_json=json.dumps(build_manifest(job_id, site_name, trace.screenshots, stored)),
            # What each of the 13 patterns could and could not be checked on.
            coverage_json=json.dumps(assess_coverage(trace, [s_["pattern_code"] for s_ in stored])),
            cost_json=json.dumps(cost),
        )).rowcount
        if won != 1:
            db.rollback()
            # Cancelled between the check above and this write: the row is
            # still this attempt's and still "running", with cancel_requested
            # set. Left alone it stayed "running" until the stale-job sweep;
            # it is cancelled now, the same way as the branch above.
            stopped = db.execute(sa_update(AuditJob).where(
                *_fenced(job_id, attempt),
                func.coalesce(AuditJob.cancel_requested, 0) == 1,
            ).values(
                status="cancelled", site_name=site_name, completed_at=_utcnow(), cost_json=json.dumps(cost),
                error_message=("Cancelled before it finished. No findings were recorded; "
                               "screenshots taken so far are kept until the retention period ends."))).rowcount
            if stopped == 1:
                _promote(work_dir, final_dir)
                work_dir = None
                _commit_or_discard(db, final_dir)
                logger.info("Audit job %s was cancelled as it finished; its findings were discarded", job_id)
                return
            db.rollback()
            logger.info("Audit job %s attempt %s lost the job (replaced, cancelled or deleted); "
                        "its results were discarded", job_id, attempt)
            return
        db.add_all(records)
        db.flush()
        # The evidence folder is put in place BEFORE the commit, while this
        # transaction still holds the job row:
        #   * a client that sees "done" can verify the evidence at once (it
        #     used to read a folder still being moved, and got "incomplete");
        #   * if the move fails, the transaction rolls back and the job is
        #     marked failed below -- it used to be "done" already, with the
        #     screenshots then deleted by the cleanup in `finally`;
        #   * a DELETE waits for this commit, so it removes the promoted
        #     folder instead of being followed by a promote that brings the
        #     deleted screenshots back.
        _promote(work_dir, final_dir)
        work_dir = None
        _commit_or_discard(db, final_dir)
    except Exception as e:
        # SECURITY: never persist or return the raw exception/traceback to a
        # client. A DB connection failure raises an error whose text contains
        # the full connection string INCLUDING the password, and SQLAlchemy
        # traces embed it too. The full detail goes to the server log (where
        # an operator can see it); the client gets only the exception type.
        logger.exception("Audit job %s failed", job_id)

        # Roll back first: after a failed commit every later statement on
        # this session raises, and half-added findings must not be flushed
        # alongside status="failed".
        try:
            db.rollback()
        except Exception:
            logger.exception("Rollback failed for audit job %s", job_id)

        message = (f"Audit failed ({type(e).__name__}). "
                   f"See server logs for details (job id {job_id}).")
        # Fenced too: a stalled attempt that fails late must not mark failed
        # a job its replacement is running or has finished.
        where = _fenced(job_id, attempt) if attempt is not None else [AuditJob.id == job_id]
        failed_values = dict(status="failed", completed_at=_utcnow(), error_message=message)
        if cost is not None:
            failed_values["cost_json"] = json.dumps(cost)
        try:
            db.execute(sa_update(AuditJob).where(*where).values(**failed_values))
            db.commit()
        except Exception:
            logger.exception("Could not mark audit job %s failed on its own session", job_id)
            try:
                with SessionLocal() as recovery:
                    recovery.execute(sa_update(AuditJob).where(*where).values(
                        status="failed", error_message=message))
                    recovery.commit()
            except Exception:
                logger.exception("Audit job %s could not be marked failed at all", job_id)
    finally:
        for var, token in reversed(scope_tokens):
            try:
                var.reset(token)
            except Exception:
                pass
        db.close()
        # Whatever did not become the audit's evidence goes: a lost, failed or
        # deleted attempt leaves no stray screenshots behind.
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


def _commit_or_discard(db, promoted_dir) -> None:
    """Commit; if that fails, the promoted folder belongs to nothing."""
    import shutil
    try:
        db.commit()
    except Exception:
        if promoted_dir:
            shutil.rmtree(promoted_dir, ignore_errors=True)
        raise


def _promote(work_dir: str, final_dir: str) -> None:
    """Make this attempt's screenshots the audit's evidence folder."""
    import shutil
    if not work_dir or not os.path.isdir(work_dir):
        return
    shutil.rmtree(final_dir, ignore_errors=True)
    try:
        os.replace(work_dir, final_dir)
    except OSError:
        # Across filesystems: copy. A copy that fails half-way (disk full)
        # must not leave half an evidence folder behind for a failed job.
        try:
            shutil.copytree(work_dir, final_dir, dirs_exist_ok=True)
        except Exception:
            shutil.rmtree(final_dir, ignore_errors=True)
            raise
        shutil.rmtree(work_dir, ignore_errors=True)


def submit_audit_job(adapter_name: Optional[str] = None, target_urls: Optional[List[str]] = None,
                     use_llm: bool = False, auto_discover: bool = False,
                     authorization: Optional[dict] = None, org: Optional[str] = None,
                     idempotency_key: Optional[str] = None, enforce_limit: bool = True,
                     created_by_key: Optional[str] = None, daily_limits: bool = False) -> int:
    if not adapter_name and not target_urls:
        raise ValueError("Provide either adapter_name or target_urls.")
    if adapter_name and target_urls:
        raise ValueError("Provide adapter_name OR target_urls, not both.")

    if adapter_name and adapter_name not in ADAPTER_REGISTRY:
        raise ValueError(f"Unknown adapter '{adapter_name}'. Available: {list(ADAPTER_REGISTRY)}")

    if target_urls:
        # Validate BEFORE queuing -- an unsafe URL should never even become
        # a job row, let alone reach a worker thread.
        for url in target_urls:
            validate_target_url(url)  # raises UnsafeURLError on anything unsafe

    request_json = json.dumps({"adapter_name": adapter_name, "target_urls": target_urls,
                               "use_llm": bool(use_llm), "auto_discover": bool(auto_discover)})

    def same_request(row) -> bool:
        try:
            return json.loads(row.request_json or "null") == json.loads(request_json)
        except ValueError:
            return False

    db = SessionLocal()
    # The per-workspace limit is a count followed by an insert. Two requests
    # at once both counted 2 of 3 and both inserted. They now take turns:
    # in this process with a lock, across processes (PostgreSQL) with a
    # transaction-scoped advisory lock on the workspace.
    with _submit_lock:
        return_id = _submit_locked(db, org, idempotency_key, same_request, request_json, adapter_name,
                                   authorization, enforce_limit, created_by_key,
                                   daily_limits_for=(target_urls or []) if daily_limits else None)
    if return_id is None:
        raise RuntimeError("audit was not created")
    job_id, created = return_id
    if created and config.RUN_AUDIT_WORKERS:
        dispatch(job_id)
    return job_id


_submit_lock = threading.Lock()


def _submit_locked(db, org, idempotency_key, same_request, request_json, adapter_name,
                   authorization, enforce_limit, created_by_key=None, daily_limits_for=None):
    try:
        if db.get_bind().dialect.name == "postgresql":
            from sqlalchemy import text
            db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"audit-submit:{org or ''}"})
        if idempotency_key:
            existing = (db.query(AuditJob)
                        .filter(AuditJob.idempotency_key == idempotency_key, AuditJob.org == org)
                        .first())
            if existing is not None:
                if existing.status not in ("failed", "cancelled"):
                    # The same request sent twice makes one audit. A
                    # DIFFERENT request under the same key is a client bug,
                    # and answering with the other site's audit would hide it.
                    if not same_request(existing):
                        raise ValueError("This Idempotency-Key was already used for a different audit request. "
                                         "Use a new key for a new request.")
                    return existing.id, False
                # A retry after a failure or a stop is a NEW attempt. Reusing
                # the key used to hand back the dead audit forever. The old
                # row gives the key up so the new one can hold it.
                existing.idempotency_key = None
                db.flush()

        if daily_limits_for is not None:
            # Under the same lock as the insert, so concurrent requests from
            # one organisation cannot both pass the last free slot.
            from .domains import check_daily_limits
            check_daily_limits(db, org, daily_limits_for)

        active = (db.query(AuditJob)
                  .filter(AuditJob.status.in_(("pending", "running")),
                          (AuditJob.org == org) if org is not None else AuditJob.org.is_(None))
                  .count())
        if enforce_limit and active >= config.MAX_ACTIVE_AUDITS_PER_ORG:
            raise TooManyActiveAudits(
                f"{active} audits are already queued or running for this workspace "
                f"(limit {config.MAX_ACTIVE_AUDITS_PER_ORG}). Wait for one to finish."
            )

        job = AuditJob(
            adapter_name=adapter_name or "self-serve", status="pending", org=org,
            idempotency_key=idempotency_key, attempts=0,
            authorization_json=json.dumps(authorization) if authorization else None,
            request_json=request_json,
            # Stored with the row, in the same commit: it used to be written
            # in a second commit, after a worker could already hold the job.
            created_by_key=created_by_key,
        )
        db.add(job)
        try:
            db.flush()
            # The usage ledger row, in the same transaction: it outlives the
            # audit, so deleting audits neither resets the daily limits nor
            # erases /usage.
            from .models import UsageRecord
            from .domains import normalise
            targets = (json.loads(request_json).get("target_urls") or [])
            db.add(UsageRecord(job_id=job.id, org=org,
                               hosts=json.dumps(sorted({normalise(urlsplit(u).hostname or "") for u in targets}))))
            db.commit()
        except IntegrityError:
            # Another request with the same key won the race: it is this audit.
            db.rollback()
            winner = (db.query(AuditJob)
                      .filter(AuditJob.idempotency_key == idempotency_key, AuditJob.org == org)
                      .first()) if idempotency_key else None
            if winner is None:
                raise
            if not same_request(winner):
                raise ValueError("This Idempotency-Key was already used for a different audit request. "
                                 "Use a new key for a new request.")
            return winner.id, False
        db.refresh(job)
        return job.id, True
    finally:
        db.close()


class TooManyActiveAudits(RuntimeError):
    """One organisation already has its share of browsers busy."""


# ------------------------------------------------------------ durable jobs

def dispatch(job_id: int) -> bool:
    """Hand a pending job to this process's workers (at most once)."""
    with _queued_lock:
        if job_id in _queued:
            return False
        _queued.add(job_id)
    _executor.submit(_claim_and_run, job_id)
    return True


def claim(job_id: int) -> Optional[dict]:
    """Atomically move one job from pending to running. Returns its request,
    or None if someone else claimed it, it was cancelled, or it has no stored
    request (made before 2.4)."""
    now = _utcnow()
    with SessionLocal() as db:
        updated = (db.query(AuditJob)
                   .filter(AuditJob.id == job_id, AuditJob.status == "pending",
                           # A row with no stored request cannot run; claiming it
                           # would strand it as "running" until it went stale.
                           AuditJob.request_json.isnot(None))
                   .update({AuditJob.status: "running", AuditJob.heartbeat_at: now,
                            AuditJob.attempts: func.coalesce(AuditJob.attempts, 0) + 1},
                           synchronize_session=False))
        db.commit()
        if updated != 1:
            return None
        job = db.get(AuditJob, job_id)
        if not job.request_json:
            return None
        request = json.loads(job.request_json)
        # Which attempt this worker owns: every later write is fenced on it.
        request["__attempt"] = job.attempts
        return request


_TIMED_OUT_MESSAGE = ("Stopped: the audit took longer than the {secs}-second limit (MAX_AUDIT_SECONDS). "
                      "No findings were recorded.")


def _time_out(job_id: int, attempt: Optional[int]) -> None:
    """Mark a job that ran past MAX_AUDIT_SECONDS failed (fenced to this
    attempt). should_stop() then sees it is no longer running and the walker
    stops at its next step; the result write is refused by the fence."""
    try:
        with SessionLocal() as db:
            where = _fenced(job_id, attempt) if attempt is not None else [AuditJob.id == job_id,
                                                                        AuditJob.status == "running"]
            db.execute(sa_update(AuditJob).where(*where).values(
                status="failed", completed_at=_utcnow(),
                error_message=_TIMED_OUT_MESSAGE.format(secs=config.MAX_AUDIT_SECONDS)))
            db.commit()
    except Exception:
        logger.exception("Could not time out audit job %s", job_id)


def _heartbeat(job_id: int, stop: threading.Event, attempt: Optional[int] = None) -> None:
    import time as _t
    started = _t.monotonic()
    while not stop.wait(config.JOB_HEARTBEAT_SECONDS):
        # A heartbeat says "making progress". Past the wall-clock limit it
        # stops saying so: the job is failed, and a browser hung on a hostile
        # page no longer looks healthy for ever.
        if _t.monotonic() - started >= config.MAX_AUDIT_SECONDS:
            logger.warning("Audit job %s passed MAX_AUDIT_SECONDS; marking it failed", job_id)
            _time_out(job_id, attempt)
            return
        try:
            with SessionLocal() as db:
                # Only this attempt's heartbeat keeps the job alive.
                q = db.query(AuditJob).filter(AuditJob.id == job_id, AuditJob.status == "running")
                if attempt is not None:
                    q = q.filter(AuditJob.attempts == attempt)
                q \
                  .update({AuditJob.heartbeat_at: _utcnow()}, synchronize_session=False)
                db.commit()
        except Exception:
            logger.exception("Heartbeat failed for audit job %s", job_id)


def _claim_and_run(job_id: int) -> None:
    try:
        request = claim(job_id)
        if request is None:
            return
        stop = threading.Event()
        beat = threading.Thread(target=_heartbeat, args=(job_id, stop, request.get("__attempt")), daemon=True,
                                name=f"heartbeat-{job_id}")
        beat.start()
        try:
            _run_job(job_id, request.get("adapter_name"), request.get("target_urls"),
                     request.get("use_llm", False), request.get("auto_discover", False),
                     attempt=request.get("__attempt"))
        finally:
            stop.set()
    finally:
        with _queued_lock:
            _queued.discard(job_id)


def _utcnow():
    """Naive UTC, the way the DateTime columns store time. Comparing those
    columns with an AWARE datetime is undefined across databases (SQLite
    compares strings, PostgreSQL converts by session time zone)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def recover_jobs(dispatch_pending: bool = True) -> dict:
    """Put abandoned work back in the queue and start anything still waiting.

    Called at startup and every JOB_SWEEP_SECONDS. A running job whose
    heartbeat is older than JOB_STALE_SECONDS lost its worker: it is retried
    until JOB_MAX_ATTEMPTS, then failed with an explanation. Jobs made before
    2.4 have no stored request and cannot be resumed, so they are failed
    honestly instead of spinning forever."""
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(seconds=config.JOB_STALE_SECONDS)
    stale_before_naive = stale_before.replace(tzinfo=None)
    requeued, failed, started = 0, 0, 0
    with SessionLocal() as db:
        stale = []
        for job in db.query(AuditJob).filter(AuditJob.status == "running").all():
            last = _as_aware(job.heartbeat_at) or _as_aware(job.created_at)
            if last is None or last > stale_before:
                continue
            with _queued_lock:
                if job.id in _queued:
                    continue        # this process is still working on it
            stale.append((job.id, job.heartbeat_at, job.attempts, bool(job.request_json), bool(job.cancel_requested)))
        db.expunge_all()

        # Each change is ONE conditional UPDATE: only if the row is still the
        # same stale "running" row this sweep read (same heartbeat, same
        # attempt). With several workers sweeping, a plain read-modify-write
        # let one worker put a job another had just re-claimed (or finished)
        # back to "pending" -- and two browsers then ran the same audit.
        for jid, heartbeat_at, attempts, has_request, cancel_requested in stale:
            if not has_request:
                values = {"status": "failed", "completed_at": _utcnow(),
                          "error_message": "The server restarted while this audit was running. Please run it again."}
                kind = "failed"
            elif cancel_requested:
                values = {"status": "cancelled", "completed_at": _utcnow(),
                          "error_message": "Cancelled. The worker stopped before it finished."}
                kind = "cancelled"
            elif (attempts or 0) >= config.JOB_MAX_ATTEMPTS:
                values = {"status": "failed", "completed_at": _utcnow(),
                          "error_message": (f"The audit worker stopped {attempts} times while running this "
                                            "audit, so it was not retried again. Please run it again later.")}
                kind = "failed"
            else:
                values = {"status": "pending"}
                kind = "requeued"
            same_row = [AuditJob.id == jid, AuditJob.status == "running",
                        AuditJob.heartbeat_at.is_(None) if heartbeat_at is None else AuditJob.heartbeat_at == heartbeat_at,
                        AuditJob.attempts.is_(None) if attempts is None else AuditJob.attempts == attempts]
            changed = db.execute(sa_update(AuditJob).where(*same_row).values(**values)).rowcount
            db.commit()
            if changed == 1:
                if kind == "requeued":
                    requeued += 1
                elif kind == "failed":
                    failed += 1

        if dispatch_pending:
            # Close the ones that can never run FIRST, then list what to start.
            no_request = [j.id for j in db.query(AuditJob)
                          .filter(AuditJob.status == "pending", AuditJob.request_json.is_(None),
                                  AuditJob.created_at < stale_before_naive).all()]
            for jid in no_request:
                row = db.get(AuditJob, jid)
                row.status, row.completed_at = "failed", _utcnow()
                row.error_message = "The server restarted before this audit started. Please run it again."
                failed += 1
            db.commit()
            pending = [j.id for j in db.query(AuditJob.id)
                       .filter(AuditJob.status == "pending", AuditJob.request_json.isnot(None))
                       .order_by(AuditJob.id).all()]
        else:
            pending = []
    for jid in pending:
        if dispatch(jid):
            started += 1
    if requeued or failed:
        logger.info("Job recovery: %s re-queued, %s failed", requeued, failed)
    return {"requeued": requeued, "failed": failed, "dispatched": started}


def request_cancel(db, job: AuditJob) -> str:
    """Cancel a pending job at once; ask a running one to stop at the next
    safe point. Returns the resulting status."""
    # Atomic, like claim(): "cancel if STILL pending". Read-then-write could
    # cancel a job a worker had just claimed, and the worker then set it back
    # to running.
    done = (db.query(AuditJob)
            .filter(AuditJob.id == job.id, AuditJob.status == "pending")
            .update({AuditJob.status: "cancelled", AuditJob.cancel_requested: 1,
                     AuditJob.completed_at: _utcnow(),
                     AuditJob.error_message: "Cancelled before it started."},
                    synchronize_session=False))
    db.commit()
    if done == 1:
        db.refresh(job)
        return "cancelled"
    asked = (db.query(AuditJob)
             .filter(AuditJob.id == job.id, AuditJob.status == "running")
             .update({AuditJob.cancel_requested: 1}, synchronize_session=False))
    db.commit()
    db.refresh(job)
    return "cancelling" if asked == 1 else job.status


def sweep_loop(stop_event: threading.Event) -> None:
    while not stop_event.wait(config.JOB_SWEEP_SECONDS):
        try:
            recover_jobs()
        except Exception:
            logger.exception("Job recovery sweep failed")
