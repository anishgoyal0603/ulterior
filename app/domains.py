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
    d = (domain or "").strip().lower()
    if "://" in d:
        d = urlsplit(d).hostname or ""
    # After urlsplit: "https://shop.example.com./" has hostname
    # "shop.example.com." and stripping first left that dot in place.
    d = d.rstrip(".")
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
    """The well-known file over HTTPS: resolved ONCE, every address checked
    with the crawler's rules, then connected to that checked address (the
    certificate is still verified for the domain). Resolving again inside
    urllib let a rebinding name pass the check with a public address and be
    fetched from a private one. No redirects, 1 KB, a short timeout, and
    only an HTTP 200 counts."""
    import http.client
    import socket
    import ssl
    from .ssrf_guard import UnsafeURLError, _is_private_or_reserved
    try:
        infos = socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise UnsafeURLError(f"Could not resolve hostname: {domain}") from e
    # IPv4 first (most containers have no IPv6 route), then each address in
    # turn: sorting the strings put "2606:..." before "93.x" and only that
    # one address was tried.
    ips = sorted({i[4][0] for i in infos}, key=lambda ip: (":" in ip, ip))
    if not ips or any(_is_private_or_reserved(ip) for ip in ips):
        raise UnsafeURLError(f"'{domain}' resolves to a private/internal address -- not fetched.")
    import time
    context = ssl.create_default_context()
    last_error = None
    # At most 4 addresses and 15 seconds in all: a zone listing twenty
    # black-holed addresses held a request thread for 200 s.
    deadline = time.monotonic() + 15
    for pinned in ips[:4]:
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            break

        class _Pinned(http.client.HTTPSConnection):
            def connect(self, _ip=pinned):
                raw = socket.create_connection((_ip, 443), timeout=self.timeout)
                try:
                    self.sock = context.wrap_socket(raw, server_hostname=domain)
                except BaseException:
                    raw.close()     # a failed TLS handshake must not leak the socket
                    raise

        conn = _Pinned(domain, 443, timeout=min(10, remaining), context=context)
        try:
            conn.request("GET", WELL_KNOWN_PATH, headers={"User-Agent": "Ulterior-domain-verification/1.0",
                                                          "Host": domain})
            resp = conn.getresponse()
        except ssl.SSLCertVerificationError:
            conn.close()
            raise                   # the certificate is wrong for every address
        except (OSError, http.client.HTTPException) as e:
            last_error = e          # this address did not answer: try the next
            conn.close()
            continue
        try:
            if resp.status != 200:
                raise ValueError(f"HTTP {resp.status}")
            return resp.read(1024).decode("utf-8", "replace")
        finally:
            conn.close()
    raise last_error or OSError(f"could not connect to {domain}")


def _token_in_file(token: str, body: str) -> bool:
    """The file proves control only if a line of it IS the token -- not a
    page that happens to contain it (a search page echoing the query)."""
    return any(line.strip() == token for line in (body or "").splitlines())


def check(row, txt_lookup=None, http_fetch=None) -> Tuple[bool, str]:
    """(verified, method). The lookups are injectable for tests."""
    txt_lookup = txt_lookup or _txt_records
    http_fetch = http_fetch or _http_token
    want = f"{TXT_PREFIX}{row.token}"
    if any(r.strip() == want for r in txt_lookup(f"_ulterior-verify.{row.domain}")):
        return True, "dns_txt"
    try:
        if _token_in_file(row.token, http_fetch(row.domain) or ""):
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


def _recent_usage(db, org: str, since) -> list:
    """[(job_id, [hosts])] for every audit this organisation submitted since
    `since`: from the usage ledger, which survives deletion, plus any live
    audit made before the ledger existed."""
    from .models import AuditJob, UsageRecord
    out, seen = [], set()
    for job_id, hosts in (db.query(UsageRecord.job_id, UsageRecord.hosts)
                          .filter(UsageRecord.org == org, UsageRecord.created_at >= since).all()):
        try:
            out.append((job_id, json.loads(hosts or "[]")))
        except ValueError:
            out.append((job_id, []))
        seen.add(job_id)
    for job_id, rj in (db.query(AuditJob.id, AuditJob.request_json)
                       .filter(AuditJob.org == org, AuditJob.created_at >= since).all()):
        if job_id in seen:
            continue
        try:
            targets = json.loads(rj or "{}").get("target_urls") or []
        except ValueError:
            targets = []
        out.append((job_id, [normalise(urlsplit(t).hostname or "") for t in targets]))
    return out


def check_daily_limits(db, org: str, urls: Iterable[str]) -> None:
    """Per organisation and per domain, over the last 24 hours. Counted from
    the usage ledger, so deleting audits does not reset them; and per
    VERIFIED domain, so "a.shop.example", "b.shop.example" and "shop.example"
    share one limit instead of 20 each."""
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    recent = _recent_usage(db, org, since)
    if len(recent) >= config.MAX_AUDITS_PER_ORG_PER_DAY:
        raise LimitExceeded(f"Your organisation has run {len(recent)} audits in the last 24 hours "
                            f"(limit {config.MAX_AUDITS_PER_ORG_PER_DAY}).")
    keys = set()
    for u in urls or []:
        host = normalise(urlsplit(u).hostname or "")
        row = verified_for(db, org, host)
        keys.add(row.domain if row is not None else host)
    for key in sorted(keys):
        n = sum(1 for _, hosts in recent if any(_covers(key, h) for h in hosts))
        if n >= config.MAX_AUDITS_PER_DOMAIN_PER_DAY:
            raise LimitExceeded(f"'{key}' has been audited {n} times in the last 24 hours "
                                f"(limit {config.MAX_AUDITS_PER_DOMAIN_PER_DAY}).")


class LimitExceeded(Exception):
    pass
