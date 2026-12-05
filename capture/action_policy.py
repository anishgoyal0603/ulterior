"""
What an audit browser is allowed to DO (2.17, AG1).

NEVER_CLICK (capture/funnel_discovery.py) stops the crawler pressing a button
whose words say "Pay" or "Place order". That is the first line, and it is not
enforcement: a button can say "Continue" and place the order, a script can
post a payment on page load, a link can open the gateway. The enforcement is
here, at the browser's network boundary, on every request -- whatever was
clicked and whatever it was called.

Policies (chosen on the server per audit, app/tasks.py -> policy_for_job):

  read_only (the default, and the only policy in production unless the
  operator granted a sandbox domain)
    1. Nothing is sent to a payment gateway except fetching its scripts and
       images: no request that is not GET/HEAD, and no page navigation to it.
    2. No request that commits an order, payment, booking or subscription:
       a non-GET to a path such as /place-order, /checkout/complete,
       /payments, /orders, /subscribe, /bookings, or a GraphQL mutation named
       placeOrder / createPayment / ...  -- and a GET to such a commit path
       that navigates the page (some sites commit on GET).
    3. No form POST that navigates the page, except adding to a cart.
    4. No request body that carries a card number (Luhn-valid 13-19 digits)
       or a CVV / card-number field, under any policy.

  staging_sandbox (only for a verified STAGING domain the operator marked
  sandbox_payments, for state-changing tests with sandbox payments)
    Rule 4 only. Every non-GET request is still recorded.

Deliberately not "block every POST": shops add to cart, load prices and
record analytics with POST, and refusing those would make the walk report a
different site from the one shoppers see. The rules name what is dangerous.
Every refusal is recorded on the audit with the host and the rule.
"""
import contextvars
import re
from typing import List, Optional
from urllib.parse import unquote, unquote_plus, urlsplit

ACTIVE_POLICY: contextvars.ContextVar = contextvars.ContextVar("ulterior_action_policy", default="read_only")
POLICIES = ("read_only", "staging_sandbox")

# Where an audit may go and where it may write (set with ACTIVE_POLICY by
# app/tasks.py). A dict:
#   "verified": the organisation's verified domains when domain verification
#               is on -- the only hosts a page may be LOADED from (a redirect
#               or a clicked link to any other host is refused) -- or None.
#   "sandbox":  the verified domains marked sandbox_payments. staging_sandbox
#               applies on these hosts ONLY; every other host, a payment
#               gateway included, gets the read_only rules.
# None (no scope): no host restriction, and staging_sandbox applies nowhere.
ACTIVE_SCOPE: contextvars.ContextVar = contextvars.ContextVar("ulterior_audit_scope", default=None)


def host_covered(domains, host: str) -> bool:
    """Is `host` one of these domains or a subdomain of one ("www." ignored)?"""
    host = (host or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return any(host == d or host.endswith("." + d) for d in (domains or ()))

PAYMENT_HOSTS = (
    "razorpay.com", "paytm.in", "paytm.com", "payu.in", "payu.com", "payumoney.com", "cashfree.com",
    "ccavenue.com", "billdesk.com", "juspay.in", "instamojo.com", "phonepe.com", "easebuzz.in",
    "stripe.com", "stripe.network", "paypal.com", "braintreegateway.com", "adyen.com", "checkout.com",
    "worldpay.com", "authorize.net", "squareup.com", "klarna.com", "afterpay.com", "simpl.com",
    "getsimpl.com", "lazypay.in", "zestmoney.in", "mobikwik.com", "airpay.co.in", "atomtech.in",
    "pinelabs.com", "pine-labs.com", "worldline.com", "icicibank.com", "hdfcbank.com", "sbi.co.in",
    "axisbank.com", "kotak.com", "npci.org.in", "visa.com", "mastercard.com", "cardinalcommerce.com",
)

_COMMIT_WORDS = r"(?:order|booking|payment|purchase|checkout|subscription|reservation|transaction)s?"
_COMMIT_PATH = re.compile(
    r"(?:^|[/_\-.])(?:place|submit|confirm|complete|create|finali[sz]e|process|authori[sz]e|capture)"
    r"[-_/]?" + _COMMIT_WORDS + r"(?:$|[/_\-.?])"
    r"|(?:^|/)(?:pay|payments?|paynow|pay-now|charges?|transactions?|purchase|buy-?now|subscribe|subscriptions?|"
    r"bookings?|orders?|reservations?)(?:/|$)"
    r"|(?:^|/)checkout/(?:complete|confirm|submit|pay|place|process|finali[sz]e)(?:/|$)",
    re.IGNORECASE)
# 4000, not 200, characters: a real checkout mutation declares its typed
# variables first ("mutation PlaceOrder($checkoutId: ID!, $billingAddress:
# AddressInput!, ...)"), which ran past 200. And a persisted query carries no
# "mutation" at all -- only its operationName.
_COMMIT_OPERATION = (r"(?:(?:place|submit|confirm|complete|create)(?:Order|Booking|Payment|Purchase|Checkout|"
                     r"Subscription|Reservation)|pay|subscribe|purchase|bookNow|checkoutComplete)")
_GRAPHQL_COMMIT = re.compile(
    r"mutation[\s\S]{0,4000}?\b" + _COMMIT_OPERATION + r"\w*"
    r"|[\"']operationName[\"']\s*:\s*[\"']" + _COMMIT_OPERATION + r"\w*[\"']",
    re.IGNORECASE)
# What a GraphQL request body looks like, wherever it is sent (/api/gql,
# /api/v1/query, /storefront/api ...): the URL need not say "graphql".
_GRAPHQL_BODY = re.compile(r"^\s*(?:mutation\b|query\b|[{\[][\s\S]*?(?:mutation\b|[\"'](?:query|operationName)[\"']\s*:))",
                           re.IGNORECASE)
_BODY_SCAN = 256 * 1024
_CART_PATH = re.compile(r"(?:add[-_]?to[-_]?(?:cart|bag|basket)|(?:cart|bag|basket)/(?:add|update|change)|"
                        r"addtocart|add_to_cart|wishlist)", re.IGNORECASE)
_CART_PAGE = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:cart|basket|bag|checkout|checkouts)(?:/[A-Za-z0-9_-]*)?/?$",
                        re.IGNORECASE)
_CARD_FIELD = re.compile(r"(?:^|[\"'&{,\s])(?:cvv2?|cvc2?|card[-_]?(?:number|no|num)|cardnumber|ccnum|cc[-_]?number|"
                         r"card[-_]?cvv|security[-_]?code)[\"']?\s*[:=]", re.IGNORECASE)
_DIGIT_RUN = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def carries_card_data(body: Optional[str]) -> bool:
    if not body:
        return False
    # unquote_plus: an HTML form sends "4111 1111 1111 1111" as
    # "4111+1111+1111+1111", which unquote() left as it was. The first
    # 256 KB: a large JSON checkout payload put the card past 20,000 bytes.
    text = unquote_plus(body[:_BODY_SCAN])
    if _CARD_FIELD.search(text):
        return True
    for m in _DIGIT_RUN.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and digits[0] in "2345678" and _luhn(digits):
            return True
    return False


def is_payment_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in PAYMENT_HOSTS)


def decide(policy: str, method: str, url: str, resource_type: str = "", body: Optional[str] = None,
           is_navigation: bool = False, sandbox_domains=None) -> Optional[str]:
    """None to allow, or the reason the request is refused.

    `sandbox_domains`: where staging_sandbox applies. None means "the whole
    audit" (direct callers); NavigationGuard always passes the audit's own
    sandbox domains, so a sandbox staging site that redirects to production
    or posts to a live gateway gets the read_only rules there."""
    method = (method or "GET").upper()
    parts = urlsplit(url)
    # The query string too: a GET form puts "?card_number=...&cvv=..." there.
    # A named card field anywhere; a bare Luhn-valid number only when the
    # request submits something (a page load or a write) -- a 16-digit
    # product or session id on an image URL is not a card.
    query = parts.query or ""
    navigating = is_navigation or resource_type == "document"
    if carries_card_data(body) or (query and (
            _CARD_FIELD.search(unquote_plus(query)) or
            ((method not in _SAFE_METHODS or navigating) and carries_card_data(query)))):
        return "card data in a request"
    host = parts.hostname or ""
    if policy == "staging_sandbox" and (sandbox_domains is None or (
            host_covered(sandbox_domains, host) and not is_payment_host(host))):
        return None
    path = unquote(parts.path or "/")
    navigates = is_navigation or resource_type == "document"
    if is_payment_host(host) and (method not in _SAFE_METHODS or navigates):
        return "payment gateway"
    if method not in _SAFE_METHODS:
        # Commits are refused FIRST, and the add-to-cart exemption reads the
        # PATH only: "POST /place-order?from=wishlist" and a GraphQL
        # placeOrder sent to "/graphql?src=add_to_cart" used to pass as
        # cart actions because the query string said so.
        if _COMMIT_PATH.search(path):
            return "order/payment/booking commit"
        if body and ("graphql" in (path + host).lower() or _GRAPHQL_BODY.match(body[:_BODY_SCAN])) \
                and _GRAPHQL_COMMIT.search(body[:_BODY_SCAN]):
            return "order/payment/booking commit (GraphQL)"
        if _CART_PATH.search(path):
            return None
        if navigates and not _CART_PAGE.match(path):
            # A form posted to /cart or /checkout (Shopify's cart form, which
            # carries the "Check out" button) only moves to the next page.
            return "form submission"
        return None
    if navigates and _COMMIT_PATH.search(path) and re.search(
            r"(?:place|submit|confirm|complete|pay|process|finali[sz]e)", path, re.IGNORECASE):
        return "order/payment/booking commit"
    return None


class ActionLog:
    """What the policy refused, and how many state-changing requests it let
    through (method + host only, never bodies)."""

    def __init__(self, policy: str):
        self.policy = policy
        self.refused: List[str] = []
        self.refused_count = 0
        self.allowed_writes = 0

    def note_refusal(self, reason: str, method: str, url: str) -> str:
        self.refused_count += 1
        host = urlsplit(url).hostname or "?"
        note = f"Refused a {method} request to '{host}' ({reason}) -- this audit is {self.policy.replace('_', '-')}."
        if note not in self.refused:
            self.refused.append(note)
        return note


def scope_for_job(db, org: Optional[str], target_urls: Optional[List[str]], require_verification: bool) -> Optional[dict]:
    """The ACTIVE_SCOPE for one audit (see above). Adapter (fixture) audits
    have no target URLs and no scope."""
    if not target_urls or not org:
        return None
    try:
        from app.models import VerifiedDomain
        rows = (db.query(VerifiedDomain)
                .filter(VerifiedDomain.org == org, VerifiedDomain.verified_at.isnot(None)).all())
        return {"verified": tuple(r.domain for r in rows) if require_verification else None,
                "sandbox": tuple(r.domain for r in rows if r.sandbox_payments)}
    except Exception:
        # Unknown: no sandbox anywhere and, if verification is required,
        # nowhere to go -- never "anything goes".
        return {"verified": () if require_verification else None, "sandbox": ()}


def policy_for_job(db, org: Optional[str], target_urls: Optional[List[str]]) -> str:
    """read_only, unless EVERY target URL is on a verified domain of this
    organisation that the operator marked sandbox_payments -- and never in
    production unless that is so. Adapter (fixture) audits are read_only."""
    if not target_urls or not org:
        return "read_only"
    try:
        from app.domains import verified_for
        for url in target_urls:
            row = verified_for(db, org, urlsplit(url).hostname or "")
            if row is None or not row.sandbox_payments:
                return "read_only"
        return "staging_sandbox"
    except Exception:
        return "read_only"
