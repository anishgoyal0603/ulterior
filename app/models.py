from datetime import datetime, timezone

from sqlalchemy import Column, Integer, String, Float, DateTime, Date, Text, ForeignKey, Index
from sqlalchemy.orm import declarative_base, relationship


def _utcnow_naive():
    """UTC without a tzinfo, like every other timestamp the app writes
    (app/tasks.py _utcnow). The columns are timezone-naive: an aware value
    written to PostgreSQL "timestamp without time zone" is converted to the
    SESSION time zone first, so mixing the two shifted rows by hours."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

Base = declarative_base()


class AuditJob(Base):
    __tablename__ = "audit_jobs"
    # One audit per (workspace, Idempotency-Key). Checking first and inserting
    # second let two identical POSTs arriving together both create a job; the
    # database index is what makes "the same request twice is one audit" true.
    # sqlite_autoincrement: SQLite otherwise hands a deleted audit's id to
    # the next one, and the deletion check then reported the deleted audit
    # as "back". (A database file made by an older build keeps SQLite's
    # default; retention.deletion_report() also tells a reused id apart.)
    __table_args__ = (Index("uq_audit_jobs_org_idempotency", "org", "idempotency_key", unique=True),
                      {"sqlite_autoincrement": True})

    id = Column(Integer, primary_key=True, index=True)
    site_name = Column(String(200))
    adapter_name = Column(String(100))     # which adapter was used
    status = Column(String(20), default="pending")   # pending | running | done | failed
    created_at = Column(DateTime, default=_utcnow_naive)
    completed_at = Column(DateTime, nullable=True)
    error_message = Column(Text, nullable=True)
    # JSON record of how automatic funnel discovery went: which stages it
    # reached, which it could not find, and why. Null for adapter-driven and
    # explicit-URL audits, which have nothing to discover.
    discovery_json = Column(Text, nullable=True)
    # Who gave permission for this audit, recorded before it ran: required for
    # every pasted-URL audit, empty for the registered demo/sandbox sites.
    authorization_json = Column(Text, nullable=True)
    # SHA-256 of every screenshot and of the stored findings, plus one
    # fingerprint over all of it (app/integrity.py). Printed on the report.
    evidence_manifest_json = Column(Text, nullable=True)

    # --- 2.4: ownership, durable jobs, coverage, review -------------------
    # Which organisation owns this audit. NULL = the default team workspace
    # (every audit made before 2.4, and the public demo).
    org = Column(String(80), nullable=True, index=True)
    # Everything needed to run (or re-run) the job, so a restart can resume it.
    request_json = Column(Text, nullable=True)
    attempts = Column(Integer, nullable=True)            # NULL = 0
    heartbeat_at = Column(DateTime, nullable=True)       # updated while running
    cancel_requested = Column(Integer, nullable=True)    # 1 = stop at the next safe point
    # Optional client-chosen key: the same POST sent twice makes one audit.
    idempotency_key = Column(String(80), nullable=True, index=True)
    # Observed / not observed / partially assessed / not assessed, per pattern.
    coverage_json = Column(Text, nullable=True)
    # Who checked the findings against the screenshots before the report went out.
    review_json = Column(Text, nullable=True)
    # 2.17 (COST1): what this audit cost to run -- browser seconds, pages,
    # screenshot bytes, LLM tokens and the estimate made from them.
    cost_json = Column(Text, nullable=True)
    # Which key started it (key id only, never the key).
    created_by_key = Column(String(40), nullable=True)

    # cascade: deleting a job must delete its violations in the same
    # operation. Without this, bulk-deleting children separately and then
    # deleting the parent raises StaleDataError, because the session still
    # holds the loaded children and tries to null their foreign keys.
    #
    # No passive_deletes: with it the ORM skipped loading the children and
    # left their removal to the database -- but the foreign key had no ON
    # DELETE CASCADE, so PostgreSQL refused the delete and SQLite (foreign
    # keys off) left orphan rows. The ORM now deletes the children itself,
    # and the key also cascades for databases created from now on.
    violations = relationship(
        "ViolationRecord", back_populates="job",
        cascade="all, delete-orphan",
    )


class ViolationRecord(Base):
    __tablename__ = "violations"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("audit_jobs.id", ondelete="CASCADE"))
    pattern_code = Column(String(10), index=True)
    pattern_name = Column(String(100))
    step_name = Column(String(100))
    confidence = Column(Float)
    layer = Column(Integer)
    explanation = Column(Text)
    evidence_json = Column(Text)
    screenshot_path = Column(String(300), nullable=True)

    job = relationship("AuditJob", back_populates="violations")


class ExtensionReport(Base):
    """A page a browser-extension user chose to report.

    Sent only when the person switched reporting on in the extension, read
    the exact payload, and pressed Send. Holds the site name and the
    findings -- never a page address, never anything identifying the person
    who sent it (no IP, no account). Bounded by the same retention purge as
    audits.
    """
    __tablename__ = "extension_reports"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime, default=_utcnow_naive, index=True)
    site = Column(String(120), index=True)
    version = Column(String(20))
    page_type = Column(String(20))
    findings_json = Column(Text)


class PriceObservation(Base):
    """One price for one product on one day, sent by an extension user who
    switched community prices on.

    Product id and price only: no URL, no title, no IP, no user. The day is
    set by the server (a client cannot backdate), and history is served as
    the median of each day's reports, so one bad report cannot move it.
    """
    __tablename__ = "price_observations"
    # The queries filter on both columns: one product over a window
    # (/prices/history, /prices/latest) and one day across products
    # (/prices/drops). Single-column indexes made the database pick one and
    # scan the other.
    __table_args__ = (
        Index("ix_price_obs_day_key", "observed_on", "product_key"),
        Index("ix_price_obs_key_day", "product_key", "observed_on"),
    )

    id = Column(Integer, primary_key=True)
    product_key = Column(String(230), index=True)
    site = Column(String(60), index=True)
    price = Column(Float)
    observed_on = Column(Date, index=True)
    created_at = Column(DateTime, default=_utcnow_naive)


class ApiKey(Base):
    """An API key (2.17, WS2). Only a keyed hash of the secret is stored, so a
    database leak does not leak working keys. Every key belongs to exactly
    one organisation and has one role:

      member     -- run and read that organisation's audits
      org_admin  -- also delete that organisation's audits and manage its keys
      superadmin -- the Ulterior operator: every organisation, global purge

    Revoking a key sets revoked_at; it stops working on the next request.
    """
    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True)
    key_id = Column(String(24), unique=True, index=True, nullable=False)   # public part, safe to log
    secret_hash = Column(String(64), nullable=False)                      # HMAC-SHA256(pepper, secret)
    org = Column(String(80), index=True, nullable=False)
    role = Column(String(20), nullable=False, default="member")
    label = Column(String(120), nullable=True)
    created_at = Column(DateTime, default=_utcnow_naive)
    created_by = Column(String(24), nullable=True)                        # key_id of the creator
    expires_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)


class DeletionRecord(Base):
    """Proof that an audit was deleted (2.17, RET1): which audit, whose,
    why, when, by which key, and what was removed and verified gone. Holds no
    audited content -- that is what was deleted."""
    __tablename__ = "deletion_records"
    __table_args__ = {"sqlite_autoincrement": True}     # a proof's id is never reused

    id = Column(Integer, primary_key=True)
    job_id = Column(Integer, index=True)
    org = Column(String(80), index=True)
    reason = Column(String(40))              # api_delete | org_purge | global_purge | retention
    deleted_at = Column(DateTime, default=_utcnow_naive, index=True)
    deleted_by = Column(String(24), nullable=True)   # key_id, or "system"
    rows_removed = Column(Integer, default=0)
    files_removed = Column(Integer, default=0)
    verified = Column(Integer, default=0)    # 1 = nothing of it left in the database or on disk
    detail = Column(Text, nullable=True)


class UsageRecord(Base):
    """One row for every audit ever submitted (2.19): what the daily limits
    and GET /usage count. It is KEPT when the audit is deleted -- deleting
    audits used to reset the 24-hour limits and erase the organisation's
    usage. It holds no audited content: the organisation, when, the host
    names that were asked for, and (copied at deletion) the audit's status
    and cost."""
    __tablename__ = "usage_records"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True)
    job_id = Column(Integer, index=True)
    org = Column(String(80), index=True)
    created_at = Column(DateTime, default=_utcnow_naive, index=True)
    hosts = Column(Text, nullable=True)          # JSON list of normalised host names
    status = Column(String(20), nullable=True)   # copied when the audit is deleted
    cost_json = Column(Text, nullable=True)      # copied when the audit is deleted


class VerifiedDomain(Base):
    """A site an organisation has proved it controls (2.17, DG1), by a DNS TXT
    record or a file on the site. Pasted-URL audits are limited to these."""
    __tablename__ = "verified_domains"
    __table_args__ = (Index("uq_verified_domains_org_domain", "org", "domain", unique=True),)

    id = Column(Integer, primary_key=True)
    org = Column(String(80), index=True, nullable=False)
    domain = Column(String(253), index=True, nullable=False)
    token = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=_utcnow_naive)
    verified_at = Column(DateTime, nullable=True)
    method = Column(String(20), nullable=True)          # dns_txt | http_file | operator
    # Only for a site's own STAGING copy with sandbox payments, set by the
    # Ulterior operator: allows the "staging_sandbox" action policy.
    sandbox_payments = Column(Integer, default=0)
