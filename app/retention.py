"""
Retention enforcement.

Attack this closes: an attacker (or just normal use) can queue audits
repeatedly, and each one writes full-page PNG screenshots to disk plus rows
to the database, with nothing ever removing them. Rate limiting slows that
down but does not bound it -- at 5 audits/minute the storage grows forever.
Unbounded growth is both a denial-of-service path (fill the disk, the app
and the database stop working) and a privacy problem (captured page content
lingers indefinitely; see the privacy audit in the README).

Two independent bounds, because either alone can be defeated:
  - RETENTION_DAYS: age-based. Stops slow accumulation over months.
  - MAX_STORED_AUDITS: count-based. Stops a fast burst filling the disk
    before anything is old enough to expire.
"""

import logging
import os
import shutil
from datetime import datetime, timedelta, timezone

from .db import SessionLocal
from .models import AuditJob, DeletionRecord, ExtensionReport, PriceObservation, ViolationRecord
from . import config

logger = logging.getLogger(__name__)


def job_evidence_dir(job_id: int) -> str:
    from capture.funnel_walker import DEFAULT_EVIDENCE_DIR
    return os.path.join(DEFAULT_EVIDENCE_DIR, f"job_{int(job_id)}")


def evidence_of(job: AuditJob):
    """Everything on disk that belongs to this audit, read BEFORE its rows are
    deleted (the rows say where the screenshots are)."""
    return ([v.screenshot_path for v in job.violations if v.screenshot_path], job_evidence_dir(job.id))


def remove_evidence(evidence) -> None:
    """Delete files gathered by evidence_of(). Call it only AFTER the database
    commit succeeded: deleting first meant a failed commit left the audit
    rows in place with their screenshots gone, and Verify evidence reported
    "Incomplete" for ever."""
    paths, folder = evidence
    removed = 0
    for path in paths:
        try:
            if os.path.isfile(path):
                os.remove(path)
                removed += 1
        except OSError:
            pass
    if folder and os.path.isdir(folder):
        removed += sum(len(files) for _, _, files in os.walk(folder))
    shutil.rmtree(folder, ignore_errors=True)
    _remove_attempt_folders_of(folder)
    return removed


# ------------------------------------------------------- verified deletion
#
# 2.17 (RET1). Every deletion -- by the API, an organisation purge, the
# operator's global purge or the retention sweep -- goes through
# delete_jobs(), which removes the rows, then the files, then CHECKS that
# nothing of the audit is left (its row, its findings, its folder, attempt
# folders, every screenshot path a finding named) and writes a
# DeletionRecord saying so. The record holds no audited content.

def delete_jobs(db, jobs, reason: str, deleted_by: str = "system") -> dict:
    """Delete these audits completely and record the proof. Commits."""
    plan = []
    for job in jobs:
        plan.append((job.id, job.org, len(job.violations), evidence_of(job)))
        # The usage ledger keeps what limits and /usage need -- status and
        # cost, no audited content -- so deleting an audit does not reset
        # the daily limits or erase the organisation's spend.
        _keep_usage(db, job)
        db.delete(job)          # cascade removes the findings
    db.commit()
    return _finish_deletions(plan, reason, deleted_by)


def _keep_usage(db, job) -> None:
    """Copy what the usage ledger needs from an audit about to be deleted."""
    from .models import UsageRecord
    # This organisation's newest row for this id: on an older SQLite file an
    # id can have been used twice, and the older audit's row must not be
    # overwritten with the newer one's cost.
    ledger = (db.query(UsageRecord).filter(UsageRecord.job_id == job.id, UsageRecord.org == job.org)
              .order_by(UsageRecord.id.desc()).first())
    if ledger is not None and job.created_at and ledger.created_at and ledger.created_at < job.created_at - timedelta(minutes=1):
        ledger = None        # an older audit that had the same id
    if ledger is None:
        ledger = UsageRecord(job_id=job.id, org=job.org, created_at=job.created_at, hosts=_hosts_of(job))
        db.add(ledger)
    ledger.status = job.status
    ledger.cost_json = job.cost_json


def _hosts_of(job) -> str:
    import json
    from urllib.parse import urlsplit
    from .domains import normalise
    try:
        targets = json.loads(job.request_json or "{}").get("target_urls") or []
    except ValueError:
        targets = []
    return json.dumps(sorted({normalise(urlsplit(t).hostname or "") for t in targets}))


def _finish_deletions(plan, reason: str, deleted_by: str) -> dict:
    files = verified = 0
    records = []
    for job_id, org, n_violations, evidence in plan:
        removed = remove_evidence(evidence)
        ok, leftovers = verify_deleted(job_id, evidence)
        files += removed
        verified += int(ok)
        records.append(DeletionRecord(job_id=job_id, org=org, reason=reason, deleted_by=deleted_by,
                                      rows_removed=1 + n_violations, files_removed=removed,
                                      verified=int(ok), detail="; ".join(leftovers)[:2000] or None))
        if not ok:
            logger.error("Deletion of audit %s is incomplete: %s", job_id, leftovers)
    if records:
        with SessionLocal() as log_db:
            log_db.add_all(records)
            log_db.commit()
    return {"jobs_deleted": len(plan), "violations_deleted": sum(p[2] for p in plan),
            "files_removed": files, "verified": verified}


def verify_deleted(job_id: int, evidence, db=None) -> tuple:
    """(True, []) when nothing of this audit remains; else what does. Pass
    `db` to reuse a session (deletion_report checks many at once)."""
    import glob
    leftovers = []

    def _rows(session):
        if session.get(AuditJob, job_id) is not None:
            leftovers.append("audit row")
        n = session.query(ViolationRecord).filter(ViolationRecord.job_id == job_id).count()
        if n:
            leftovers.append(f"{n} finding row(s)")

    if db is not None:
        _rows(db)
    else:
        with SessionLocal() as own:
            _rows(own)
    paths, folder = evidence
    if folder and os.path.exists(folder):
        leftovers.append("evidence folder")
    if folder and glob.glob(glob.escape(str(folder).rstrip("/\\")) + ".a*.tmp"):
        leftovers.append("attempt folder")
    left_files = [p for p in paths if p and os.path.exists(p)]
    if left_files:
        leftovers.append(f"{len(left_files)} screenshot file(s)")
    return (not leftovers), leftovers


def _remove_attempt_folders_of(folder) -> None:
    """job_<id>.a<n>.tmp folders a crashed or running attempt left beside
    job_<id>/. An explicit delete is a request to remove the audit's
    screenshots NOW, not after the 24-hour sweep."""
    import glob
    if not folder:
        return
    for path in glob.glob(glob.escape(str(folder).rstrip("/\\")) + ".a*.tmp"):
        shutil.rmtree(path, ignore_errors=True)


def delete_job_evidence(job: AuditJob) -> None:
    """Remove EVERY screenshot an audit took, not only the ones a finding
    points at. The walker saves a full-page PNG for every step into the job's
    own folder; deleting just the violations' files left clean steps, clean
    audits and failed audits on disk forever."""
    for v in job.violations:
        if not v.screenshot_path:
            continue
        try:
            if os.path.isfile(v.screenshot_path):
                os.remove(v.screenshot_path)
        except OSError:
            pass
    shutil.rmtree(job_evidence_dir(job.id), ignore_errors=True)
    _remove_attempt_folders_of(job_evidence_dir(job.id))


_delete_evidence_files = delete_job_evidence   # older name, kept for callers


def _chunks(ids, size=500):
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def purge_expired() -> int:
    """Remove audits past the age limit and any beyond the count cap.
    Returns the number of audits removed."""
    db = SessionLocal()
    removed = 0
    doomed = []          # evidence to delete once the commit has succeeded
    try:
        # 1. Age-based purge
        if config.RETENTION_DAYS > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=config.RETENTION_DAYS)
            # created_at is stored naive-UTC by the model default; compare naive.
            cutoff_naive = cutoff.replace(tzinfo=None)
            expired = (db.query(AuditJob)
                       .filter(AuditJob.created_at < cutoff_naive,
                               AuditJob.status.notin_(("pending", "running")))
                       .all())
            for job in expired:
                doomed.append((job.id, job.org, len(job.violations), evidence_of(job)))
                _keep_usage(db, job)
                db.delete(job)   # cascade removes violations
                removed += 1
            # SessionLocal has autoflush off: without this the count below
            # still sees the rows deleted above, double-counts them, and
            # leaves the real overflow in place.
            db.flush()

        # 2a. Public demo runs have their own, small cap. They come from an
        #     unauthenticated endpoint; sharing one cap with customers meant a
        #     burst of demo traffic could push real audits (and their
        #     evidence) out of the database.
        demo = (AuditJob.org == config.DEMO_ORG)
        if config.MAX_STORED_DEMO_AUDITS > 0:
            extra_demo = (db.query(AuditJob).filter(demo).count() - config.MAX_STORED_DEMO_AUDITS)
            if extra_demo > 0:
                for job in (db.query(AuditJob)
                            .filter(demo, AuditJob.status.notin_(("pending", "running")))
                            .order_by(AuditJob.created_at.asc()).limit(extra_demo).all()):
                    doomed.append((job.id, job.org, len(job.violations), evidence_of(job)))
                    _keep_usage(db, job)
                    db.delete(job)
                    removed += 1
                db.flush()

        # 2b. Count-based cap on everything else: keep only the newest MAX_STORED_AUDITS
        not_demo = (AuditJob.org.is_(None) | (AuditJob.org != config.DEMO_ORG))
        if config.MAX_STORED_AUDITS > 0:
            total = db.query(AuditJob).filter(not_demo).count()
            excess = total - config.MAX_STORED_AUDITS
            if excess > 0:
                oldest = (
                    db.query(AuditJob)
                    .filter(not_demo, AuditJob.status.notin_(("pending", "running")))
                    .order_by(AuditJob.created_at.asc())
                    .limit(excess)
                    .all()
                )
                for job in oldest:
                    doomed.append((job.id, job.org, len(job.violations), evidence_of(job)))
                    _keep_usage(db, job)
                    db.delete(job)
                    removed += 1

        # The usage ledger outlives audits (limits and /usage), but not for
        # ever: USAGE_RECORD_DAYS for customers, a day for the public demo
        # (only its daily limits need it).
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        from .models import UsageRecord
        if config.USAGE_RECORD_DAYS > 0:
            (db.query(UsageRecord).filter(UsageRecord.created_at < now_naive - timedelta(days=config.USAGE_RECORD_DAYS))
             .delete(synchronize_session=False))
        (db.query(UsageRecord).filter(UsageRecord.org == config.DEMO_ORG,
                                      UsageRecord.created_at < now_naive - timedelta(days=1))
         .delete(synchronize_session=False))
        # Deletion proofs: a week for public-demo runs (evicted all the
        # time, and nobody's data), DELETION_RECORD_DAYS for customers.
        (db.query(DeletionRecord).filter(DeletionRecord.org == config.DEMO_ORG,
                                         DeletionRecord.deleted_at < now_naive - timedelta(days=7))
         .delete(synchronize_session=False))
        if config.DELETION_RECORD_DAYS > 0:
            (db.query(DeletionRecord)
             .filter(DeletionRecord.deleted_at < now_naive - timedelta(days=config.DELETION_RECORD_DAYS))
             .delete(synchronize_session=False))

        # Community prices: their own, longer age limit, and a count cap.
        if config.COMMUNITY_RETENTION_DAYS > 0:
            old = (datetime.now(timezone.utc) - timedelta(days=config.COMMUNITY_RETENTION_DAYS)).date()
            (db.query(PriceObservation).filter(PriceObservation.observed_on < old)
             .delete(synchronize_session=False))
        if config.MAX_PRICE_OBSERVATIONS > 0:
            extra = db.query(PriceObservation).count() - config.MAX_PRICE_OBSERVATIONS
            if extra > 0:
                ids = [r.id for r in db.query(PriceObservation.id).order_by(PriceObservation.id.asc()).limit(extra)]
                # In chunks: SQLite refuses an IN list longer than its
                # variable limit (999 on older builds).
                for chunk in _chunks(ids):
                    (db.query(PriceObservation).filter(PriceObservation.id.in_(chunk))
                     .delete(synchronize_session=False))

        # Extension reports: the same age limit, and their own count cap.
        # (Not counted in the return value, which is about audits.)
        if config.RETENTION_DAYS > 0:
            (db.query(ExtensionReport)
             .filter(ExtensionReport.created_at < cutoff_naive)
             .delete(synchronize_session=False))
        if config.MAX_STORED_EXTENSION_REPORTS > 0:
            total = db.query(ExtensionReport).count()
            excess = total - config.MAX_STORED_EXTENSION_REPORTS
            if excess > 0:
                ids = [r.id for r in db.query(ExtensionReport.id)
                       .order_by(ExtensionReport.created_at.asc()).limit(excess)]
                for chunk in _chunks(ids):
                    (db.query(ExtensionReport).filter(ExtensionReport.id.in_(chunk))
                     .delete(synchronize_session=False))

        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    if doomed:
        _finish_deletions(doomed, "retention", "system")
    _remove_abandoned_attempt_folders()
    try:
        reconcile_storage()
    except Exception:
        logger.exception("Storage reconciliation failed")
    return removed


def reconcile_storage() -> dict:
    """Remove what belongs to no audit (2.17, RET1): evidence folders whose
    audit row is gone (a delete that crashed between the database and the
    disk, a restore of an older database) and finding rows whose audit is
    gone. Each removal is recorded like any other deletion."""
    from capture.funnel_walker import DEFAULT_EVIDENCE_DIR
    import re as _re
    orphans = []
    with SessionLocal() as db:
        try:
            names = os.listdir(DEFAULT_EVIDENCE_DIR)
        except OSError:
            names = []
        for name in names:
            m = _re.fullmatch(r"job_(\d+)", name)
            if m and db.get(AuditJob, int(m.group(1))) is None:
                orphans.append((int(m.group(1)), None, 0, ([], os.path.join(DEFAULT_EVIDENCE_DIR, name))))
        stray = (db.query(ViolationRecord)
                 .filter(~ViolationRecord.job_id.in_(db.query(AuditJob.id))).count())
        if stray:
            (db.query(ViolationRecord).filter(~ViolationRecord.job_id.in_(db.query(AuditJob.id)))
             .delete(synchronize_session=False))
            db.commit()
    result = _finish_deletions(orphans, "orphan_cleanup", "system") if orphans else {"jobs_deleted": 0}
    return {"orphan_folders": len(orphans), "orphan_findings": stray, **result}


def deletion_report(days: int = 30) -> dict:
    """Re-check every deletion of the last `days`: is anything of those
    audits back (a restore, a crashed promote)? Used by
    scripts/verify_deletions.py and safe to run any time."""
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    rows = []
    with SessionLocal() as db:
        recs = (db.query(DeletionRecord).filter(DeletionRecord.deleted_at >= since)
                .order_by(DeletionRecord.deleted_at.desc()).all())
        for r in recs:
            # A database file from an older build lets SQLite give a deleted
            # audit's id to a NEW audit. That audit is not the deleted one
            # coming back.
            live = db.get(AuditJob, r.job_id)
            if live is not None and live.created_at and r.deleted_at and live.created_at > r.deleted_at:
                rows.append({"job_id": r.job_id, "org": r.org, "reason": r.reason, "deleted_at": str(r.deleted_at),
                             "verified_then": bool(r.verified), "still_gone": True, "leftovers": [],
                             "note": "id reused by a newer audit"})
                continue
            ok, leftovers = verify_deleted(r.job_id, ([], job_evidence_dir(r.job_id)), db=db)
            rows.append({"job_id": r.job_id, "org": r.org, "reason": r.reason, "deleted_at": str(r.deleted_at),
                         "verified_then": bool(r.verified), "still_gone": ok, "leftovers": leftovers})
    return {"days": days, "deletions": len(rows), "all_still_gone": all(x["still_gone"] for x in rows),
            "problems": [x for x in rows if not x["still_gone"] or not x["verified_then"]]}


def _remove_abandoned_attempt_folders(max_age_seconds: int = 24 * 3600) -> None:
    """An attempt writes to job_<id>.a<n>.tmp and promotes it on success; a
    worker killed mid-walk leaves its folder behind. Remove day-old ones."""
    import time
    from capture.funnel_walker import DEFAULT_EVIDENCE_DIR
    try:
        names = os.listdir(DEFAULT_EVIDENCE_DIR)
    except OSError:
        return
    now = time.time()
    for name in names:
        if not (name.startswith("job_") and name.endswith(".tmp")):
            continue
        path = os.path.join(DEFAULT_EVIDENCE_DIR, name)
        try:
            if now - os.path.getmtime(path) > max_age_seconds:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    count = purge_expired()
    print(f"Retention purge removed {count} audit(s).")
