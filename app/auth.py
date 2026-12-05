"""
API key authentication.

WHY THIS IS THE ROOT FIX: an attacker-mindset pass on this app found that
every endpoint answered without any credential. That single gap is what made
audit enumeration, audit deletion, and mass data destruction possible -- they
were not separate bugs, they were one missing control. Ownership checks
(the classic IDOR fix) are meaningless here because there are no user
accounts to own anything; the correct control at this stage is "can the
caller prove it is authorised to use this service at all."

Design (2.17: see app/keys.py -- keys now live in the database, hashed,
one organisation and one role each, revocable; the API_KEYS variable is a
legacy path for the migration window):
  - Legacy keys were supplied via the API_KEYS env var (comma-separated).
  - Comparison uses secrets.compare_digest to avoid a timing side channel
    that would let an attacker recover a key byte-by-byte.
  - PRODUCTION REFUSES TO START without at least one key (see config.validate),
    so it is impossible to deploy this open by accident.
  - In development, if no keys are configured, auth is disabled so the test
    suite and local work stay frictionless. That asymmetry is deliberate and
    is the same fail-safe pattern used elsewhere in config.py.
  - Read vs write separation: destructive routes additionally require the key
    to be listed in ADMIN_API_KEYS, so a key handed to a dashboard cannot
    wipe the database.
"""

import secrets
from typing import Optional

from fastapi import Header, HTTPException, Request

from . import config


def _key_matches(candidate: str, allowed: list) -> bool:
    """Constant-time comparison against every allowed key."""
    # compare_digest raises TypeError on a str containing any character above
    # U+007F. Header values reach us latin-1 decoded, so `X-API-Key: café`
    # produced a 500 with a full traceback in the log on every attempt -- an
    # unauthenticated way to flood the logs, and it hid real auth failures
    # behind server errors. A key that cannot be one of ours is simply wrong.
    try:
        candidate_bytes = candidate.encode("utf-8")
    except (UnicodeEncodeError, AttributeError):
        return False

    result = False
    for key in allowed:
        # Do NOT short-circuit: compare against all keys so total time does
        # not reveal how many comparisons ran before a match.
        if secrets.compare_digest(candidate_bytes, key.encode("utf-8")):
            result = True
    return result


def _extract_key(authorization: Optional[str], x_api_key: Optional[str]) -> Optional[str]:
    if x_api_key:
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


# ----------------------------------------------------------------- callers
#
# 2.17 (WS2). Who is calling, resolved ONCE per request from the credential:
#
#   key_id -- the public id of the key (never the key itself)
#   org    -- the organisation the key belongs to; never taken from the request
#   role   -- member | org_admin | superadmin
#
# `admin` means superadmin: the Ulterior operator, the only role that sees
# every organisation. Before 2.17 "admin" was any key in ADMIN_API_KEYS, and
# DELETE /audits/{id} and DELETE /audits checked only that -- so an admin key
# of one organisation could delete another organisation's audits, or all of
# them. Deletion is now scoped like every read: an org_admin deletes only its
# own organisation's audits; only a superadmin can purge everything, and only
# with an explicit confirmation.

from dataclasses import dataclass

DEV_KEY_ID = "dev-no-auth"


@dataclass(frozen=True)
class Caller:
    key: str          # the key id (public); kept under this name for older callers
    org: str
    role: str = "member"

    @property
    def key_id(self) -> str:
        return self.key

    @property
    def admin(self) -> bool:
        """Sees and manages every organisation."""
        return self.role == "superadmin"

    @property
    def can_delete(self) -> bool:
        return self.role in ("org_admin", "superadmin")


def _legacy_caller(candidate: str) -> Optional[Caller]:
    """A key from the API_KEYS variable, while legacy keys are allowed."""
    if not config.API_KEYS or not config.ALLOW_LEGACY_ENV_KEYS:
        return None
    if not _key_matches(candidate, config.API_KEYS):
        return None
    from .keys import _legacy_key_id, env_role
    # The listed key itself (the candidate matched one of them in constant time).
    raw = next((k for k in config.API_KEYS if secrets.compare_digest(k.encode("utf-8"), candidate.encode("utf-8"))),
               candidate)
    org = config.KEY_ORGS.get(raw, config.DEFAULT_ORG)
    return Caller(key=_legacy_key_id(raw), org=org, role=env_role(raw, org))


def authenticate(candidate: Optional[str]) -> Optional[Caller]:
    """The caller for this credential, or None."""
    if not candidate:
        return None
    from .keys import lookup
    row = lookup(candidate)
    if row is not None:
        return Caller(key=row.key_id, org=row.org, role=row.role)
    # In the database but revoked, expired or wrong: refused. Falling back to
    # API_KEYS let a key revoked during the migration keep working.
    from .keys import is_known_key
    if is_known_key(candidate):
        return None
    return _legacy_caller(candidate)


def _auth_disabled() -> bool:
    """Development with no keys configured anywhere: the local demo and the
    test suite run without keys. Never in production."""
    return not config.IS_PRODUCTION and not config.API_KEYS


def require_caller(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> Caller:
    candidate = _extract_key(authorization, x_api_key)
    caller = authenticate(candidate)
    if caller is not None:
        request.state.key_id = caller.key_id
        # Into the request's shared dict (see logging_setup.REQUEST_INFO):
        # a context-variable set here is lost when this sync dependency's
        # worker thread returns.
        from .logging_setup import KEY_ID, REQUEST_INFO
        info = REQUEST_INFO.get()
        if isinstance(info, dict):
            info["key_id"] = caller.key_id
        else:
            KEY_ID.set(caller.key_id)
        return caller
    if not candidate and _auth_disabled():
        return Caller(key=DEV_KEY_ID, org=config.DEFAULT_ORG, role="superadmin")
    if config.IS_PRODUCTION and not config.API_KEYS:
        from .keys import active_key_count
        if active_key_count() == 0:
            raise HTTPException(status_code=503, detail="Service misconfigured.")
    raise HTTPException(
        status_code=401,
        detail="Missing, invalid or revoked API key.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_api_key(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> str:
    """For routes that need any valid key and nothing else. Returns the key id."""
    return require_caller(request, authorization, x_api_key).key_id


def require_org_admin(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> Caller:
    """Destructive routes: org_admin (own organisation) or superadmin.
    Enforced here, server-side -- a member key gets 403 whatever the
    dashboard shows."""
    caller = require_caller(request, authorization, x_api_key)
    if not caller.can_delete:
        raise HTTPException(status_code=403, detail="This key is not authorised for destructive operations.")
    return caller


def require_superadmin(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> Caller:
    caller = require_caller(request, authorization, x_api_key)
    if not caller.admin:
        raise HTTPException(status_code=403, detail="Only the Ulterior operator can do this.")
    return caller


# Older names, kept so nothing that imports them breaks.
require_admin_caller = require_org_admin


def require_admin_key(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> str:
    return require_org_admin(request, authorization, x_api_key).key_id


def caller_for_key(key: str) -> Caller:
    """The caller a raw key stands for (tests and scripts)."""
    return authenticate(key) or Caller(key=DEV_KEY_ID, org=config.DEFAULT_ORG, role="superadmin")


def can_see(caller: Caller, job_org: Optional[str]) -> bool:
    if caller.admin:
        return True
    org = job_org or config.DEFAULT_ORG
    # The public demo's runs are the team's to look at.
    return org == caller.org or (caller.org == config.DEFAULT_ORG and org == config.DEMO_ORG)
