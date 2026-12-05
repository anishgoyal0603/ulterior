"""
Domain ownership verification and per-domain limits (2.17, DG1).

A pasted-URL audit sends a real browser to someone's site. Before 2.17 the
only safeguard was a permission record the caller typed in -- a statement,
not proof. Now (always in production) the organisation must first prove it
controls the domain, the way search consoles and certificate authorities do:

  * DNS:  a TXT record  _ulterior-verify.<domain>  =  ulterior-verify=<token>
  * HTTP: a file  https://<domain>/.well-known/ulterior-verify.txt  containing the token

A verified domain covers its subdomains. Audits are also limited per domain
and per organisation per day, so one customer cannot point the crawler at a
site hundreds of times.
"""
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Tuple
from urllib.parse import urlsplit

from . import config

_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
WELL_KNOWN_PATH = "/.well-known/ulterior-verify.txt"
TXT_PREFIX = "ulterior-verify="


def normalise(domain: str) -> str:
    d = (domain or "").strip().lower().rstrip(".")
    if "://" in d:
        d = urlsplit(d).hostname or ""
    if d.startswith("www."):
        d = d[4:]
    return d


def validate_domain(domain: str) -> str:
    d = normalise(domain)
    labels = d.split(".")
    if len(d) > 253 or len(labels) < 2 or not all(_LABEL.match(l) for l in labels) or labels[-1].isdigit():
        raise ValueError("Give a domain name such as shop.example.com (no IP addresses, no paths).")
    return d


def start(db, org: str, domain: str):
    from .models import VerifiedDomain
    d = validate_domain(domain)
    row = db.query(VerifiedDomain).filter_by(org=org, domain=d).first()
    if row is None:
        row = VerifiedDomain(org=org, domain=d, token=secrets.token_hex(16))
        db.add(row)
        db.commit()
    return row


def describe(row) -> dict:
    return {
        "domain": row.domain, "org": row.org, "verified": bool(row.verified_at),
        "verified_at": row.verified_at, "method": row.method, "sandbox_payments": bool(row.sandbox_payments),
        "how_to_verify": {
            "dns_txt": {"name": f"_ulterior-verify.{row.domain}", "value": f"{TXT_PREFIX}{row.token}"},
            "http_file": {"url": f"https://{row.domain}{WELL_KNOWN_PATH}", "content": row.token},
        },
        "crawler_ip": config.EGRESS_PUBLIC_IP or None,
    }


def _txt_records(name: str):
    try:
        import dns.resolver
    except ImportError:
        return []
    try:
        answers = dns.resolver.resolve(name, "TXT", lifetime=8)
    except Exception:
        return []
    out = []
    for r in answers:
        out.append(b"".join(getattr(r, "strings", [])).decode("utf-8", "replace"))
    return out


def _http_token(domain: str) -> str:
    """The well-known file, fetched with the same address rules as the
    crawler, no redirects, a small size cap and a short timeout."""
    import urllib.request
    from .ssrf_guard import validate_target_url
    url = f"https://{domain}{WELL_KNOWN_PATH}"
    validate_target_url(url)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": "Ulterior-domain-verification/1.0"})
    with opener.open(req, timeout=10) as resp:
        return resp.read(1024).decode("utf-8", "replace")


def check(row, txt_lookup=None, http_fetch=None) -> Tuple[bool, str]:
    """(verified, method). The lookups are injectable for tests."""
    txt_lookup = txt_lookup or _txt_records
    http_fetch = http_fetch or _http_token
    want = f"{TXT_PREFIX}{row.token}"
    if any(r.strip() == want for r in txt_lookup(f"_ulterior-verify.{row.domain}")):
        return True, "dns_txt"
    try:
        if row.token in (http_fetch(row.domain) or ""):
            return True, "http_file"
    except Exception:
        pass
    return False, ""


def _covers(domain: str, host: str) -> bool:
    host = normalise(host)
    return host == domain or host.endswith("." + domain)


def verified_for(db, org: str, host: str):
    from .models import VerifiedDomain
    rows = (db.query(VerifiedDomain)
            .filter(VerifiedDomain.org == org, VerifiedDomain.verified_at.isnot(None)).all())
    best = None
    for r in rows:
        if _covers(r.domain, host) and (best is None or len(r.domain) > len(best.domain)):
            best = r
    return best


def require_verified(db, org: str, urls: Iterable[str]) -> list:
    """The verified-domain rows covering every URL, or ValueError naming the
    first host that is not covered."""
    rows = []
    for url in urls:
        host = urlsplit(url).hostname or ""
        row = verified_for(db, org, host)
        if row is None:
            raise ValueError(
                f"'{host}' is not a verified domain of your organisation. Prove you control it "
                f"first: POST /domains {{\"domain\": \"{normalise(host)}\"}}, publish the token, "
                f"then POST /domains/{normalise(host)}/verify.")
        rows.append(row)
    return rows


def check_daily_limits(db, org: str, urls: Iterable[str]) -> None:
    """Per organisation and per domain, over the last 24 hours."""
    from .models import AuditJob
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    recent = (db.query(AuditJob.request_json)
              .filter(AuditJob.org == org, AuditJob.created_at >= since).all())
    if len(recent) >= config.MAX_AUDITS_PER_ORG_PER_DAY:
        raise LimitExceeded(f"Your organisation has run {len(recent)} audits in the last 24 hours "
                            f"(limit {config.MAX_AUDITS_PER_ORG_PER_DAY}).")
    hosts = {normalise(urlsplit(u).hostname or "") for u in urls}
    for host in hosts:
        n = 0
        for (rj,) in recent:
            try:
                targets = (json.loads(rj or "{}").get("target_urls") or [])
            except ValueError:
                continue
            if any(normalise(urlsplit(t).hostname or "") == host for t in targets):
                n += 1
        if n >= config.MAX_AUDITS_PER_DOMAIN_PER_DAY:
            raise LimitExceeded(f"'{host}' has been audited {n} times in the last 24 hours "
                                f"(limit {config.MAX_AUDITS_PER_DOMAIN_PER_DAY}).")


class LimitExceeded(Exception):
    pass
