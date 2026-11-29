"""
Inspect any real, live URL and report what the generic extractor can
already detect out of the box (schema.org price, line items via common
attributes, checkboxes, accept/decline buttons) -- this tells you exactly
how much of a new SiteAdapter needs custom work versus how much is free.

Usage:
    python -m capture.inspect_site https://example.com/product/123

This is the practical answer to "make it work for a new e-commerce or
flight site": run this against the target's key pages first, see what's
already detected for free, then write a small FunnelStep list (see
capture/adapters/demo_ecommerce.py for the pattern) for the parts that
need it.
"""

import sys
from .state_extractor import extract_page_state
from .browser import launch_browser, new_guarded_page, playwright_session
from .page_ready import wait_until_rendered
from app.privacy import redact


def inspect(url: str, headless: bool = True):
    with playwright_session() as p:
        browser = launch_browser(p, headless=headless)
        # Closed on EVERY path: a goto, click or screenshot that throws
        # used to skip the close at the end.
        try:
            page, guard = new_guarded_page(browser)
            page.goto(url, timeout=20000)
            # The same readiness wait the audits use: a fixed 500 ms read
            # client-rendered shops before their price existed, so this
            # report said "no price" about pages an audit would read fine.
            wait_until_rendered(page)
            state = extract_page_state(page, step_name="inspect")
            blocked = list(guard.blocked)
        finally:
            browser.close()

    print(f"\n=== Inspection report for {url} ===\n")
    if blocked:
        # Requests the navigation guard refused (private addresses, other
        # schemes). A page that looks empty here may simply have had its
        # content blocked, which an operator needs to know.
        print(f"Requests blocked by the navigation guard: {len(blocked)}")
        for note in blocked[:20]:
            print(f"  - {redact(note)}")
        print()
    print(f"Price detected: {state.price} (source: {state.price_source})")
    if state.price_source == "not_found":
        print("  -> No schema.org Product/Offer markup or [data-price] found.")
        print("     You'll need a price_selector_override in your SiteAdapter.")
    print(f"\nLine items detected: {len(state.line_items)}")
    for li in state.line_items:
        print(f"  - {redact(li['name'])}: {li['price']}")
    print(f"\nCheckboxes found: {len(state.checkboxes)}")
    for cb in state.checkboxes:
        flag = " <-- PRE-CHECKED" if cb.is_prechecked else ""
        print(f"  - id={cb.id!r} checked={cb.checked} label={redact(cb.label_text[:60])!r}{flag}")
    print(f"\nButtons found: {len(state.buttons)}")
    for b in state.buttons:
        print(f"  - role={b.role} text={redact(b.text[:40])!r} contrast={b.contrast_ratio}")
    print(f"\nUrgency language matched: {state.urgency_phrases_found or 'none'}")
    print("\n=== End of report ===\n")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python -m capture.inspect_site <url>")
        sys.exit(1)
    inspect(sys.argv[1])
