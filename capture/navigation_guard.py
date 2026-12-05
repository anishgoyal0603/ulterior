"""
Enforces the SSRF policy inside the browser, on every request it makes.

WHY THIS EXISTS
---------------
`app/ssrf_guard.validate_target_url` checks a URL once, in the API thread,
before the job is queued. That check is necessary and it is not sufficient,
because it validates a URL the browser has not fetched yet. Between the check
and the fetch, two things can change what is actually retrieved:

  1. **A redirect.** The validated host resolves to a public address, so the
     job is accepted. Chromium then does its own DNS lookup and follows
     whatever `Location:` header comes back -- including
     `http://169.254.169.254/latest/meta-data/`, the cloud metadata endpoint.
     The response body lands in PageState.full_text, gets screenshotted to
     disk, and is quoted back to the caller in the finding evidence. That is a
     classic time-of-check/time-of-use hole, and it hands an attacker the
     instance's IAM credentials.

  2. **A link discovery clicks.** capture/funnel_discovery.py finds its own
     way through a funnel by clicking controls whose text matches an intent.
     A page under the attacker's control can offer
     `<a href="http://10.0.0.5:5432/">Proceed to checkout</a>`, which matches
     the checkout intent, is not on the never-click list, and gets clicked.

Neither is reachable through the pre-flight check, because neither URL exists
when it runs. The only place that can enforce the policy is the browser, at
the moment of the request -- which is what this module does.

WHAT IT DOES
------------
Installs a Playwright route handler on every request the page makes. Each one
is validated against the same `validate_target_url` the API uses, so there is
exactly one definition of "safe to fetch" in the codebase. A request that
fails is aborted, and the reason is recorded so an operator can see WHY a walk
came back thin rather than being told nothing.

Deliberately NOT clever: it validates by the same rules for the top-level
document, sub-resources and redirects alike. A stylesheet from an internal IP
is as much an SSRF as a page from one.
"""

from typing import Callable, List, Optional
import re
from urllib.parse import urljoin, urlparse

from app.ssrf_guard import validate_target_url, UnsafeURLError

# Schemes the browser uses internally that never reach the network and cannot
# address a host. Blocking them would break ordinary pages for no benefit.
_INERT_SCHEMES = {"data", "blob", "about", "javascript"}


class NavigationGuard:
    """Blocks any browser request the SSRF policy would refuse.

    `allow_file` exists for the local fixture suite, which loads pages over
    file:// -- it is False by default and the tests that need it pass it
    explicitly, so a production crawl can never read the server's disk.
    """

    def __init__(self, allow_file: bool = False, trusted_origins=None, policy: str = None):
        from .action_policy import ACTIVE_POLICY, ACTIVE_SCOPE, ActionLog, POLICIES
        self.allow_file = allow_file
        # AG1: what the browser may DO, enforced on every request below.
        # Unknown values fall back to read_only -- never to "anything goes".
        chosen = policy or ACTIVE_POLICY.get()
        self.policy = chosen if chosen in POLICIES else "read_only"
        self.actions = ActionLog(self.policy)
        # Where it may go (DG1) and where the sandbox applies (AG1), per host.
        # With no scope, staging_sandbox applies on NO host: a guard built
        # without the audit's scope is read-only, never permissive.
        scope = ACTIVE_SCOPE.get() or {}
        self.verified_domains = scope.get("verified")
        self.sandbox_domains = tuple(scope.get("sandbox") or ())
        # Exact scheme://host:port origins configured by the server itself
        # (see SiteAdapter.trusted_origin). Never derived from user input.
        self.trusted_origins = {_origin(o) for o in (trusted_origins or []) if o}
        self.blocked: List[str] = []
        self.websockets = "unguarded"   # becomes "routed" or "disabled" in install()

    def _is_allowed(self, url: str) -> bool:
        scheme = (urlparse(url).scheme or "").lower()
        if scheme in _INERT_SCHEMES:
            return True
        if scheme == "file":
            return self.allow_file
        if self.trusted_origins and _origin(url) in self.trusted_origins:
            return True
        try:
            validate_target_url(url)
            return True
        except UnsafeURLError:
            return False
        except Exception:
            # An unexpected failure in the validator must not open the gate.
            return False

    def _action_refusal(self, request):
        """The action policy's verdict on this request (None = allowed).
        Any error reading the request refuses a state-changing one."""
        from .action_policy import decide
        method = "GET"
        try:
            method = (request.method or "GET").upper()
            body = None
            if method not in ("GET", "HEAD", "OPTIONS"):
                try:
                    body = request.post_data
                except Exception:
                    body = None
            try:
                nav = bool(request.is_navigation_request())
            except Exception:
                nav = False
            reason = decide(self.policy, method, request.url, getattr(request, "resource_type", "") or "",
                            body, nav, sandbox_domains=self.sandbox_domains)
            if reason is None and method not in ("GET", "HEAD", "OPTIONS"):
                self.actions.allowed_writes += 1
            return reason
        except Exception:
            return "unreadable request" if method not in ("GET", "HEAD", "OPTIONS") else None

    def _host_refusal(self, url: str) -> Optional[str]:
        """Why a PAGE at this URL is out of the audit's scope, or None."""
        if self.verified_domains is None:
            return None
        from .action_policy import host_covered
        if (urlparse(url).scheme or "").lower() not in ("http", "https"):
            return None
        if host_covered(self.verified_domains, urlparse(url).hostname or ""):
            return None
        return "not a verified domain of this organisation"

    @staticmethod
    def _is_page_load(request) -> bool:
        try:
            if (request.resource_type or "") != "document":
                return False
            frame = request.frame
            return frame is None or frame.parent_frame is None
        except Exception:
            return True

    def _scope_refusal(self, request) -> Optional[str]:
        """With domain verification on, a page may only be LOADED from the
        organisation's verified domains. A redirect or a clicked link to any
        other host would otherwise crawl, screenshot and report on a site
        nobody proved they control. Sub-resources (scripts, images, iframes)
        are not pages and are left to the address and action rules."""
        if self.verified_domains is None or not self._is_page_load(request):
            return None
        return self._host_refusal(request.url)

    def install(self, page) -> None:
        """`page` may be a Page or a BrowserContext; capture/browser.py
        passes the context so that popups are guarded too."""
        def refuse_page(route, url, reason):
            host = urlparse(url).hostname or url
            note = f"Did not open a page on '{host}' -- {reason}."
            if note not in self.blocked:
                self.blocked.append(note)
            try:
                route.abort("blockedbyclient")
            except Exception:
                pass

        def handler(route):
            url = route.request.url
            out_of_scope = self._scope_refusal(route.request)
            if out_of_scope:
                refuse_page(route, url, out_of_scope)
                return
            if (self.verified_domains is not None and self._is_page_load(route.request)
                    and self._is_allowed(url) and not self._action_refusal(route.request)):
                # A redirect is followed by the browser WITHOUT passing
                # through this handler again, so a verified page answering
                # "302 -> another site" took the audit there. The whole chain
                # is walked here first, hop by hop with redirects not
                # followed, and refused at the first hop that leaves scope --
                # before anything is sent to that host. Only then is the
                # first answer handed to the browser. (If a server answers
                # differently the second time, the framenavigated check below
                # still closes the page before anything is captured.)
                try:
                    first = route.fetch(max_redirects=0)
                except Exception:
                    try:
                        route.abort()
                    except Exception:
                        pass
                    return
                resp, current = first, url
                for _hop in range(10):
                    location = resp.headers.get("location") if 300 <= resp.status < 400 else None
                    if not location:
                        break
                    target = urljoin(current, location)
                    reason = self._host_refusal(target)
                    if reason is None and not self._is_allowed(target):
                        reason = "it resolves somewhere this crawler must not go"
                    if reason:
                        refuse_page(route, target, reason)
                        return
                    try:
                        resp = route.fetch(url=target, max_redirects=0,
                                           method="GET" if resp.status in (301, 302, 303) else None)
                    except Exception:
                        break       # e.g. http -> https: left to the framenavigated check
                    current = target
                try:
                    route.fulfill(response=first)
                except Exception:
                    pass
                return
            if self._is_allowed(url):
                refusal = self._action_refusal(route.request)
                if refusal:
                    note = self.actions.note_refusal(refusal, route.request.method, url)
                    if note not in self.blocked:
                        self.blocked.append(note)
                    try:
                        route.abort("blockedbyclient")
                    except Exception:
                        pass
                    return
                try:
                    route.continue_()
                except Exception:
                    pass
                return
            # Record the host, not the full URL: the path of a blocked
            # internal request is exactly the sort of thing not worth
            # persisting, and the host is what an operator needs to see.
            host = urlparse(url).hostname or url
            note = f"Blocked a request to '{host}' -- it resolves somewhere this crawler must not go."
            if note not in self.blocked:
                self.blocked.append(note)
            try:
                route.abort()
            except Exception:
                pass

        page.route("**/*", handler)

        if self.verified_domains is not None:
            def on_navigated(frame):
                try:
                    if frame.parent_frame is not None:
                        return
                    reason = self._host_refusal(frame.url)
                    if reason is None:
                        return
                    host = urlparse(frame.url).hostname or frame.url
                    note = f"Left a page on '{host}' -- {reason}; nothing on it was captured."
                    if note not in self.blocked:
                        self.blocked.append(note)
                    frame.page.goto("about:blank")
                except Exception:
                    pass

            if hasattr(page, "new_page"):          # a BrowserContext
                page.on("page", lambda pg: pg.on("framenavigated", on_navigated))
                for existing in list(getattr(page, "pages", []) or []):
                    existing.on("framenavigated", on_navigated)
            else:
                page.on("framenavigated", on_navigated)

        # WebSockets never pass through page.route(), so they get their own
        # gate with the same rules (Playwright 1.48+). On an older Playwright
        # the page's WebSocket constructor is removed instead: an audit does
        # not need live sockets, and an unchecked one is a way around the
        # guard.
        if hasattr(page, "route_web_socket"):
            def ws_handler(ws):
                url = ws.url
                as_http = ("http" + url[2:]) if url.lower().startswith("ws") else url
                if self._is_allowed(as_http):
                    try:
                        ws.connect_to_server()
                    except Exception:
                        pass
                    return
                host = urlparse(url).hostname or url
                note = f"Blocked a WebSocket to '{host}' -- it resolves somewhere this crawler must not go."
                if note not in self.blocked:
                    self.blocked.append(note)
                try:
                    ws.close(code=1008, reason="blocked by audit policy")
                except Exception:
                    pass

            page.route_web_socket(re.compile(r".*"), ws_handler)
            self.websockets = "routed"
        else:
            page.add_init_script(_NO_WEBSOCKET_SCRIPT)
            self.websockets = "disabled"


_NO_WEBSOCKET_SCRIPT = """
(() => {
  const Blocked = function () { throw new Error("WebSockets are disabled during an audit"); };
  try { Object.defineProperty(window, "WebSocket", { value: Blocked, configurable: false, writable: false }); }
  catch (e) { window.WebSocket = Blocked; }
})();
"""


def _origin(url: str) -> str:
    u = urlparse(url)
    scheme = (u.scheme or "").lower()
    if scheme in ("ws", "wss"):
        scheme = "http" if scheme == "ws" else "https"
    port = u.port or (443 if scheme == "https" else 80)
    return f"{scheme}://{(u.hostname or '').lower()}:{port}"


def install_navigation_guard(page, allow_file: bool = False, trusted_origins=None,
                             policy: str = None) -> NavigationGuard:
    guard = NavigationGuard(allow_file=allow_file, trusted_origins=trusted_origins, policy=policy)
    guard.install(page)
    return guard
