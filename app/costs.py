"""
What each audit cost to run (2.17, COST1).

Recorded on the audit when it finishes (AuditJob.cost_json) and summed per
organisation by GET /usage. Measured, not guessed: browser wall-clock time,
pages captured, bytes of evidence stored, and -- when the optional language
pass ran -- the model's own token counts. The rupee figure is an ESTIMATE
from the rates in config (COST_INR_*), which the operator sets from the real
hosting and API bills.
"""
import contextvars
import json
import os
from datetime import datetime, timedelta, timezone

from . import config

# Tokens used by the language pass during the current audit (set per worker thread).
LLM_USAGE: contextvars.ContextVar = contextvars.ContextVar("ulterior_llm_usage", default=None)


def start_llm_meter() -> dict:
    meter = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
    LLM_USAGE.set(meter)
    return meter


def add_llm_usage(input_tokens: int, output_tokens: int) -> None:
    meter = LLM_USAGE.get()
    if meter is not None:
        meter["calls"] += 1
        meter["input_tokens"] += int(input_tokens or 0)
        meter["output_tokens"] += int(output_tokens or 0)


def folder_bytes(path: str) -> int:
    total = 0
    if path and os.path.isdir(path):
        for root, _, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    return total


def estimate(browser_seconds: float, pages: int, evidence_bytes: int, llm: dict) -> dict:
    llm = llm or {"calls": 0, "input_tokens": 0, "output_tokens": 0}
    browser_inr = browser_seconds / 60.0 * config.COST_INR_PER_BROWSER_MINUTE
    storage_inr = (evidence_bytes / 1e9) * config.COST_INR_PER_GB_STORED_MONTH * (config.RETENTION_DAYS or 30) / 30.0
    llm_inr = (llm["input_tokens"] / 1e6 * config.COST_INR_PER_MTOK_IN
               + llm["output_tokens"] / 1e6 * config.COST_INR_PER_MTOK_OUT)
    return {
        "browser_seconds": round(browser_seconds, 1), "pages": pages, "evidence_bytes": evidence_bytes,
        "llm_calls": llm["calls"], "llm_input_tokens": llm["input_tokens"], "llm_output_tokens": llm["output_tokens"],
        "estimated_inr": {"browser": round(browser_inr, 2), "storage": round(storage_inr, 2),
                          "llm": round(llm_inr, 2), "total": round(browser_inr + storage_inr + llm_inr, 2)},
        "rates": "estimate from COST_INR_* settings",
    }


def usage_summary(db, org, days: int) -> dict:
    from .models import AuditJob, UsageRecord
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    q = (db.query(AuditJob.id, AuditJob.org, AuditJob.status, AuditJob.cost_json)
         .filter(AuditJob.created_at >= since))
    if org is not None:
        q = q.filter(AuditJob.org == org)
    entries = []
    live = set()
    for job_id, o, status, cost_json in q.all():
        live.add((job_id, o))
        entries.append((o, status, cost_json))
    # Deleted audits still count: their status and cost were copied to the
    # usage ledger when they were deleted (deleting used to erase /usage).
    lq = (db.query(UsageRecord.job_id, UsageRecord.org, UsageRecord.status, UsageRecord.cost_json)
          .filter(UsageRecord.created_at >= since))
    if org is not None:
        lq = lq.filter(UsageRecord.org == org)
    for job_id, o, status, cost_json in lq.all():
        # A ledger row stands for a deleted audit when it has its status
        # copied (set at deletion). The live audit with the same id -- an id
        # reused on an older SQLite file -- is a different audit.
        if status is not None or (job_id, o) not in live:
            entries.append((o, status or "deleted", cost_json))
    per = {}
    for o, status, cost_json in entries:
        o = o or config.DEFAULT_ORG
        row = per.setdefault(o, {"audits": 0, "finished": 0, "browser_seconds": 0.0, "pages": 0,
                                 "llm_input_tokens": 0, "llm_output_tokens": 0, "estimated_inr": 0.0})
        row["audits"] += 1
        if status == "done":
            row["finished"] += 1
        try:
            c = json.loads(cost_json) if cost_json else None
        except ValueError:
            c = None
        if c:
            row["browser_seconds"] += c.get("browser_seconds", 0)
            row["pages"] += c.get("pages", 0)
            row["llm_input_tokens"] += c.get("llm_input_tokens", 0)
            row["llm_output_tokens"] += c.get("llm_output_tokens", 0)
            row["estimated_inr"] += (c.get("estimated_inr") or {}).get("total", 0)
    for row in per.values():
        row["browser_seconds"] = round(row["browser_seconds"], 1)
        row["estimated_inr"] = round(row["estimated_inr"], 2)
    return {"days": days, "organisations": per}
