"""
API keys stored in the database (2.17, WS2).

What was wrong before: keys were a comma-separated environment variable. They
sat in plaintext wherever the environment was visible, one key could not be
revoked without restarting with a new list, nothing recorded when a key was
last used, and "admin" meant "every organisation" -- so an organisation's own
admin key could reach other organisations' audits.

Now:
  * A key looks like  ult_<key_id>_<secret>.  The key_id is public (it is safe
    in logs and on reports); only HMAC-SHA256(KEY_PEPPER, secret) is stored.
  * Each key has ONE organisation and ONE role (member, org_admin,
    superadmin). The organisation is taken from the key, never from the
    request.
  * Revocation is a timestamp. The next request with that key gets 401.
  * Keys from the old API_KEYS variable can be imported without reissuing
    them (import_env_keys). They are hashed the same way; the plaintext is
    never written to the database.
"""
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import List, Optional, Tuple

from . import config

ROLES = ("member", "org_admin", "superadmin")
_KEY_RE = re.compile(r"^ult_([0-9a-f]{12})_([A-Za-z0-9_-]{32,80})$")
_DEV_PEPPER = "development-only-pepper-never-use-in-production"


class KeyError_(ValueError):
    pass


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _pepper() -> bytes:
    return (config.KEY_PEPPER or _DEV_PEPPER).encode("utf-8")


def hash_secret(secret: str) -> str:
    return hmac.new(_pepper(), secret.encode("utf-8"), hashlib.sha256).hexdigest()


def _legacy_key_id(raw: str) -> str:
    """A stable public id for a key imported from API_KEYS (which has no id
    of its own): derived from the key, so the same key always maps to it."""
    return "L" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:11]


def split_key(candidate: str) -> Optional[Tuple[str, str]]:
    """(key_id, secret) for a well-formed key; (legacy id, whole key) for an
    imported one; None for anything that cannot be a key."""
    if not candidate or len(candidate) > 200:
        return None
    try:
        candidate.encode("ascii")
    except UnicodeEncodeError:
        return None
    m = _KEY_RE.match(candidate)
    if m:
        return m.group(1), m.group(2)
    if len(candidate) >= 16:
        return _legacy_key_id(candidate), candidate
    return None


def create_key(db, org: str, role: str = "member", label: str = "", created_by: Optional[str] = None,
               expires_days: Optional[int] = None) -> Tuple[str, "object"]:
    """Make a key. Returns (plaintext, row). The plaintext is shown ONCE."""
    from .models import ApiKey
    org = (org or "").strip().lower()
    if not config._ORG_NAME.match(org):
        raise KeyError_("Organisation names are lowercase letters, digits, '-' or '_' (max 40).")
    # The public demo's runs belong to no customer: a key for that name
    # would see (and, as org_admin, delete) them.
    if org == (config.DEMO_ORG or "").lower():
        raise KeyError_(f"'{org}' is reserved for the public demo.")
    if role not in ROLES:
        raise KeyError_(f"Role must be one of {', '.join(ROLES)}.")
    key_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    row = ApiKey(key_id=key_id, secret_hash=hash_secret(secret), org=org, role=role,
                 label=(label or "")[:120], created_by=created_by,
                 expires_at=_utcnow() + timedelta(days=expires_days) if expires_days else None)
    db.add(row)
    db.commit()
    return f"ult_{key_id}_{secret}", row


def import_env_keys(db) -> List[str]:
    """Copy the keys in API_KEYS into the database, hashed, with the role they
    had (admin keys of the default team become superadmin, other admin keys
    org_admin, the rest member). Returns the key ids imported."""
    from .models import ApiKey
    done = []
    for raw in config.API_KEYS:
        key_id, secret = split_key(raw) or (None, None)
        if not key_id or db.query(ApiKey).filter_by(key_id=key_id).first():
            continue
        org = config.KEY_ORGS.get(raw, config.DEFAULT_ORG)
        role = env_role(raw, org)
        db.add(ApiKey(key_id=key_id, secret_hash=hash_secret(secret), org=org, role=role,
                      label="imported from API_KEYS", created_by="import-env"))
        done.append(key_id)
    db.commit()
    return done


def env_role(raw: str, org: str) -> str:
    from .auth import _key_matches
    if not _key_matches(raw, config.ADMIN_API_KEYS):
        return "member"
    return "superadmin" if org == config.DEFAULT_ORG else "org_admin"


def revoke_key(db, key_id: str, org: Optional[str] = None) -> bool:
    """Revoke. With `org`, only a key of that organisation (an org admin
    cannot revoke another organisation's keys -- it answers "not found")."""
    from .models import ApiKey
    q = db.query(ApiKey).filter(ApiKey.key_id == key_id)
    if org is not None:
        q = q.filter(ApiKey.org == org)
    row = q.first()
    if not row:
        return False
    if row.revoked_at is None:
        row.revoked_at = _utcnow()
        db.commit()
    return True


# ----------------------------------------------------------------- lookup

_LAST_USED_EVERY = timedelta(minutes=5)


def lookup(candidate: str):
    """The active ApiKey row for this credential, or None. Constant-time on
    the secret; the key_id lookup is an index hit and the id is public."""
    from .db import SessionLocal
    from .models import ApiKey
    parts = split_key(candidate)
    if not parts:
        return None
    key_id, secret = parts
    try:
        with SessionLocal() as db:
            row = db.query(ApiKey).filter(ApiKey.key_id == key_id).first()
            expected = row.secret_hash if row else hash_secret("x" * 43)   # same work either way
            ok = hmac.compare_digest(expected, hash_secret(secret))
            if not row or not ok or row.revoked_at is not None:
                return None
            now = _utcnow()
            if row.expires_at is not None and row.expires_at <= now:
                return None
            found = SimpleNamespace(key_id=row.key_id, org=row.org, role=row.role)
            if row.last_used_at is None or now - row.last_used_at > _LAST_USED_EVERY:
                # Telemetry only: a write that fails (a locked SQLite file, a
                # read-only replica) must not turn a valid key into a 401.
                try:
                    row.last_used_at = now
                    db.commit()
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    logging.getLogger(__name__).warning("Could not record last use of key %s", key_id)
            return found
    except Exception:
        # A database fault must not be read as "valid".
        return None


def is_known_key(candidate: str) -> bool:
    """Does the database hold a key with this credential's key id -- active
    or not? A revoked or expired key must be refused outright, never handed
    on to the API_KEYS fallback (which still holds it during a migration)."""
    from .db import SessionLocal
    from .models import ApiKey
    parts = split_key(candidate)
    if not parts:
        return False
    try:
        with SessionLocal() as db:
            return db.query(ApiKey.id).filter(ApiKey.key_id == parts[0]).first() is not None
    except Exception:
        return True          # unknown: refuse rather than fall back


_count_cache = {"at": 0.0, "n": None}
_count_lock = threading.Lock()


def active_key_count(max_age: float = 30.0) -> int:
    from .db import SessionLocal
    from .models import ApiKey
    with _count_lock:
        if _count_cache["n"] is not None and time.monotonic() - _count_cache["at"] < max_age:
            return _count_cache["n"]
    try:
        with SessionLocal() as db:
            # Expired keys are not usable: they must not let production start.
            now = _utcnow()
            n = (db.query(ApiKey)
                 .filter(ApiKey.revoked_at.is_(None),
                         ApiKey.expires_at.is_(None) | (ApiKey.expires_at > now))
                 .count())
    except Exception:
        n = 0
    with _count_lock:
        _count_cache.update(at=time.monotonic(), n=n)
    return n


def require_usable_keys() -> None:
    """Production refuses to serve with no way to authenticate. Called at
    startup, after the database exists."""
    if not config.IS_PRODUCTION:
        return
    legacy = bool(config.API_KEYS) and config.ALLOW_LEGACY_ENV_KEYS
    if not legacy and active_key_count(max_age=0) == 0:
        raise RuntimeError(
            "No API key exists. Create the operator key first:\n"
            "    python -m scripts.manage_keys create --org team --role superadmin --label operator\n"
            "(or import the old ones: python -m scripts.manage_keys import-env)")
