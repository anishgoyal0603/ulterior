"""
The Chrome extension, loaded into a real Chromium and walked through
shopping and booking flows.

Version 0.1 of the extension could not be loaded at all: its manifest named
icons/icon16.png, icon48.png and icon128.png, and the icons folder did not
exist, so "Load unpacked" stopped at "Could not load icon". Nothing in the
suite loaded the extension, so nothing noticed. These tests load it the way
a person does and drive it through the flows it exists for.

The shops are fictional pages in tests/extension_fixtures/. They are served
from 127.0.0.1, so the test copy of the extension has its auto-run list
pointed there; the shipped manifest is untouched (and a test checks it never
mentions localhost).
"""
import functools
import http.server
import json
import shutil
import socket
import socketserver
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
EXT = ROOT / "extension"
FIXTURES = Path(__file__).parent / "extension_fixtures"

pytestmark = pytest.mark.ui

AUTO_RUN_DIRS = ["travel", "movies", "shop", "deal", "modal", "xss", "forced", "subs",
                 "search", "nag", "scare", "hindi"]   # not "plain"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    handler = functools.partial(_Quiet, directory=str(FIXTURES))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", port), handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(scope="module")
def ext_dir(tmp_path_factory):
    """A copy of the real extension with the auto-run list pointed at the
    fixture server. Everything else is the shipped code, byte for byte."""
    d = tmp_path_factory.mktemp("ext") / "extension"
    shutil.copytree(EXT, d)
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    # 127.0.0.1 and localhost are two different "sites" to the extension,
    # which is what the cross-shop price comparison test needs.
    m["content_scripts"][0]["matches"] = ([f"http://127.0.0.1/{x}/*" for x in AUTO_RUN_DIRS]
                                          + [f"http://localhost/{x}/*" for x in AUTO_RUN_DIRS])
    # Lets the test reach tabs by URL and stand in for the activeTab grant a
    # person gives by clicking the toolbar button.
    m["host_permissions"] = ["http://127.0.0.1/*", "http://localhost/*"]
    (d / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return d


@pytest.fixture(scope="module")
def ctx(ext_dir, tmp_path_factory):
    from playwright.sync_api import sync_playwright
    args = [f"--disable-extensions-except={ext_dir}", f"--load-extension={ext_dir}"]
    profile = tmp_path_factory.mktemp("profile")
    with sync_playwright() as p:
        try:
            # Extensions need Chromium's new headless mode.
            context = p.chromium.launch_persistent_context(str(profile), channel="chromium",
                                                           headless=True, args=args)
        except Exception:
            # Older Playwright (the pinned 1.47) has no "chromium" channel;
            # the same new headless mode is reachable through the flag.
            context = p.chromium.launch_persistent_context(str(profile), headless=False,
                                                           args=args + ["--headless=new"])
        sw = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
        context.sw = sw
        context.ext_id = sw.url.split("/")[2]
        yield context
        context.close()


@pytest.fixture
def fresh(ctx):
    """Every test starts with an empty session and no saved history."""
    ctx.sw.evaluate("""async () => {
        await chrome.storage.session.clear();
        await chrome.storage.local.clear();
        await chrome.storage.session.setAccessLevel({accessLevel: 'TRUSTED_AND_UNTRUSTED_CONTEXTS'});
    }""")
    for pg in ctx.pages[1:]:
        pg.close()
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.errors = errors
    yield page
    page.close()


def results_for(ctx, url_part, wait_ms=6000, want=None):
    """The results the extension stored for the tab whose URL contains
    url_part, polled until `want(results)` is true or time runs out."""
    import time
    deadline = time.time() + wait_ms / 1000
    last = None
    while time.time() < deadline:
        last = ctx.sw.evaluate("""async (part) => {
            const tabs = await chrome.tabs.query({});
            const tab = tabs.find(t => (t.url || '').includes(part));
            if (!tab) return null;
            const got = await chrome.storage.session.get('tab:' + tab.id);
            const r = got['tab:' + tab.id];
            return r ? Object.assign({tabId: tab.id}, r) : {tabId: tab.id, missing: true};
        }""", url_part)
        if last and not last.get("missing") and (want is None or want(last)):
            return last
        time.sleep(0.25)
    return last


def codes(r):
    return sorted(f["code"] for f in (r or {}).get("findings", []))


def open_popup(ctx, tab_id):
    pg = ctx.new_page()
    pg.goto(f"chrome-extension://{ctx.ext_id}/popup.html?tab={tab_id}")
    pg.wait_for_timeout(500)
    return pg


# ------------------------------------------------------------------ loading

def test_the_extension_loads_and_its_worker_runs(ctx):
    assert ctx.ext_id and len(ctx.ext_id) == 32
    assert ctx.sw.evaluate("typeof globalThis.UlteriorCore") == "object"


# ------------------------------------------------------- booking a flight

def test_drip_pricing_is_caught_across_a_flight_booking(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/travel/results.html")
    page.wait_for_timeout(700)
    page.click("#pick")                                    # the ₹4,599 fare
    page.wait_for_url("**/review.html")
    r = results_for(ctx, "review.html", want=lambda r: "DP-08" in codes(r))
    assert "DP-08" in codes(r), r
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "₹4,599" in drip["title"] and "₹5,148" in drip["title"], drip
    assert "Convenience fee ₹350" in drip["detail"], drip
    # "Only 3 seats left" / "up to 9 passengers" are not the passenger
    # count, and a "free above ₹9,999" condition is not a fee.
    assert "9,999" not in drip["detail"] and "for 3" not in drip["title"], drip
    assert drip["tier"] == "corroborated"
    # The insurance was picked for the shopper, and saying no is a guilt trip.
    assert "DP-02" in codes(r) and "DP-03" in codes(r), codes(r)
    assert r["journey"]["start"] == "₹4,599"
    assert page.errors == []


def test_two_adults_and_a_one_line_order_total_are_read(ctx, fresh, site):
    """"Base fare for 2 Adults" is the passenger count ("for" used to be
    ignored), and "Order Total: ₹9,548" in ONE element is the total (the
    threshold filter used to erase it because it starts with "Order")."""
    page = fresh
    page.goto(f"{site}/travel/results2.html")
    page.wait_for_timeout(700)
    page.click("#pick")                                    # ₹4,599 per person
    page.wait_for_url("**/review2.html")
    r = results_for(ctx, "review2.html", want=lambda r: "DP-08" in codes(r))
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "₹4,599 x 2" in drip["title"] and "₹9,548" in drip["title"], drip
    assert "₹350 of the ₹350 difference" in drip["detail"], drip
    assert "Convenience fee ₹350" in drip["detail"], drip


def test_a_countdown_that_restarts_on_reload_is_caught(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/deal/fake-timer.html")
    page.wait_for_timeout(5000)                              # first reading
    r = results_for(ctx, "fake-timer", wait_ms=1000)
    assert "DP-01" not in codes(r), "one visit cannot prove a fake timer"
    page.wait_for_timeout(3000)
    page.reload()
    r = results_for(ctx, "fake-timer", wait_ms=9000, want=lambda r: "DP-01" in codes(r))
    assert "DP-01" in codes(r), r
    f = next(f for f in r["findings"] if f["code"] == "DP-01")
    assert f["tier"] == "corroborated" and "started over" in f["title"]


def test_an_honest_countdown_is_left_alone(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/deal/honest-timer.html")
    page.wait_for_timeout(5000)
    page.wait_for_timeout(3000)
    page.reload()
    page.wait_for_timeout(6000)
    r = results_for(ctx, "honest-timer", wait_ms=1000)
    assert "DP-01" not in codes(r), r["findings"]


# ------------------------------------------------------------ movie tickets

def test_ticket_fees_and_a_pre_ticked_donation_are_caught(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/movies/seats.html")
    page.wait_for_timeout(700)
    page.click("#book")                                  # "Book 2 tickets · ₹500"
    page.wait_for_url("**/summary.html")
    r = results_for(ctx, "summary.html", want=lambda r: "DP-08" in codes(r))
    assert "DP-08" in codes(r), r
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "₹500" in drip["title"] and "₹572.80" in drip["title"], drip
    donation = [f for f in r["findings"] if f["code"] == "DP-02"]
    assert donation and "charity" in donation[0]["detail"], r["findings"]


# ------------------------------------------------------------ an honest shop

def test_an_honest_shop_gets_no_findings_and_a_clean_note(ctx, fresh, site):
    """The false-alarm check: MRP struck through, "In stock", EMI text, a
    pre-ticked wallet balance and WhatsApp updates are all normal."""
    page = fresh
    page.goto(f"{site}/shop/product.html")
    page.wait_for_timeout(900)
    r = results_for(ctx, "product.html", want=lambda r: r.get("page") == "product")
    assert r["page"] == "product", r
    assert codes(r) == [], r["findings"]
    assert r["history"]["current"] == "₹1,299", r["history"]   # not the ₹2,499 MRP

    page.click("#buy")
    page.wait_for_url("**/checkout.html")
    r = results_for(ctx, "checkout.html", want=lambda r: r.get("page") == "checkout" and r.get("notes"))
    assert codes(r) == [], r["findings"]
    assert any(n["kind"] == "ok" for n in r["notes"]), r["notes"]


def test_app_style_markup_split_prices_and_custom_checkboxes(ctx, fresh, site):
    """Real shops render with script, split "₹" "799" ".00" into three
    spans, and draw checkboxes as <div role=checkbox>. The checks have to
    read that, not just tidy <input> elements."""
    page = fresh
    page.goto(f"{site}/shop/app-product.html")
    r = results_for(ctx, "app-product.html", want=lambda r: r.get("page") == "product")
    assert r["page"] == "product" and r["history"]["current"] == "₹799", r
    page.click("#go")
    page.wait_for_url("**/app-cart.html")
    r = results_for(ctx, "app-cart.html", want=lambda r: "DP-08" in codes(r) and "DP-02" in codes(r))
    assert "DP-02" in codes(r) and "DP-08" in codes(r), r
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "Platform Fee ₹20" in drip["detail"] and "Handling Fee ₹9" in drip["detail"], drip
    assert r["total"]["value"] == "₹863", r["total"]


def test_stock_claims_are_notes_not_findings(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/shop/product.html")
    r = results_for(ctx, "product.html", want=lambda r: r.get("notes"))
    assert codes(r) == []
    assert any("Only 3 left" in n["text"] for n in r["notes"]), r["notes"]


# ---------------------------------------------------- interface interference

def test_a_barely_visible_no_thanks_is_caught(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/modal/insurance.html")
    r = results_for(ctx, "insurance.html", want=lambda r: "DP-06" in codes(r))
    assert "DP-06" in codes(r), r
    f = next(f for f in r["findings"] if f["code"] == "DP-06")
    assert "no thanks" in f["detail"]
    assert float(f["evidence"]["decline_contrast"].split(":")[0]) < 3.0
    # Compared with the real call to action, not the modal's × close icon.
    assert f["evidence"]["accept_option"] == "Yes, protect my phone", f


# ---------------------------------------------------------- price history

def test_price_history_remembers_what_you_saw_and_can_be_cleared(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/shop/product.html?p=1499")
    results_for(ctx, "product.html", want=lambda r: r.get("history"))
    page.goto(f"{site}/shop/product.html?p=1299")
    r = results_for(ctx, "product.html", want=lambda r: (r.get("history") or {}).get("count") == 2)
    h = r["history"]
    assert h["count"] == 2 and h["lowest"] == "₹1,299" and h["highest"] == "₹1,499", h

    stored = ctx.sw.evaluate("chrome.storage.local.get(null)")
    blob = json.dumps(stored)
    assert "Steel water bottle" not in blob, "a product title was stored"
    assert "?p=" not in blob, "a URL with its query string was stored"

    popup = open_popup(ctx, r["tabId"])
    assert "₹1,499" in popup.inner_text("#history-text")
    popup.click("#clear-history")
    popup.wait_for_timeout(300)
    assert ctx.sw.evaluate("chrome.storage.local.get(null)").get("ph_index") is None
    # ...and the tab's stored results drop the cleared readings at once, so
    # the popup opened again does not show them (eleventh review).
    stored_tab = ctx.sw.evaluate("(k) => chrome.storage.session.get(k).then(r => r[k])", "tab:%d" % r["tabId"])
    assert stored_tab.get("history") is None, stored_tab.get("history")
    # At most today's price (what the page shows now), never the cleared ₹1,499.
    mine = [x["p"] for x in (stored_tab.get("price") or {}).get("series", []) if x.get("src") == "you"]
    assert 1499 not in mine and len(mine) <= 1, mine
    # Twelfth review: the verdict was recomputed (not "lowest in N days" from
    # the deleted readings), and the page's refresh did not record the visit
    # again.
    assert "1,499" not in json.dumps((stored_tab.get("price") or {}).get("verdict"))
    page.wait_for_timeout(800)
    assert ctx.sw.evaluate("chrome.storage.local.get(null)").get("ph_index") is None
    popup.close()


def test_turning_history_off_stops_recording(ctx, fresh, site):
    ctx.sw.evaluate("chrome.storage.local.set({settings: {overlay: true, history: false}})")
    page = fresh
    page.goto(f"{site}/shop/product.html")
    page.wait_for_timeout(1500)
    stored = ctx.sw.evaluate("chrome.storage.local.get(null)")
    assert not any(k.startswith("ph:") for k in stored), stored


# ---------------------------------------------------------- popup & overlay

def test_the_popup_shows_the_findings_and_copies_a_clean_report(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/travel/results.html")
    page.wait_for_timeout(600)
    page.click("#pick")
    page.wait_for_url("**/review.html")
    r = results_for(ctx, "review.html", want=lambda r: "DP-08" in codes(r))
    popup = open_popup(ctx, r["tabId"])
    text = popup.inner_text("body")
    assert "Drip Pricing" in text and "Basket Sneaking" in text
    assert "₹4,599" in popup.inner_text("#journey")
    report = popup.evaluate("""() => UlteriorCore.buildReport('skyhop.example',
        [{code:'DP-08', tier:'corroborated', title:'t', detail:'d', evidence:{a:'b'}}], new Date())""")
    assert "1915" in report and "not a legal determination" in report
    popup.close()


def test_the_on_page_alert_appears_with_the_count(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/movies/summary.html")
    page.wait_for_selector("ulterior-alert", state="attached", timeout=6000)
    assert int(page.get_attribute("ulterior-alert", "data-count")) >= 1
    # A closed shadow root: the shop's scripts cannot read or restyle it.
    assert page.evaluate("document.querySelector('ulterior-alert').shadowRoot") is None


def test_hostile_markup_in_a_label_stays_text(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/xss/page.html")
    r = results_for(ctx, "xss/page.html", want=lambda r: "DP-02" in codes(r))
    assert "<img" in json.dumps(r["findings"]), "the label text should be kept verbatim, as text"
    popup = open_popup(ctx, r["tabId"])
    assert popup.evaluate("window.__pwned") is None
    assert popup.query_selector("#findings img") is None
    assert "<img" in popup.inner_text("#findings")
    popup.close()


# ------------------------------------------------------- unsupported sites

def test_an_unlisted_site_is_not_read_until_you_ask(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/plain/page.html")
    page.wait_for_timeout(1500)
    r = results_for(ctx, "plain/page.html", wait_ms=800)
    assert r is None or r.get("missing"), "the extension read a site that is not on its list"

    popup = open_popup(ctx, r["tabId"])
    assert popup.is_visible("#scan")
    popup.click("#scan")
    r = results_for(ctx, "plain/page.html", want=lambda r: "DP-02" in codes(r))
    assert "DP-02" in codes(r), r
    popup.close()


# ------------------------------------------------- the patterns added in 2.1

def test_forced_action_bundled_consent(ctx, fresh, site):
    fresh.goto(f"{site}/forced/signup.html")
    r = results_for(ctx, "forced/signup.html", want=lambda r: "DP-04" in codes(r))
    f = next(f for f in r["findings"] if f["code"] == "DP-04")
    assert f["tier"] == "corroborated" and "marketing" in f["title"], f


def test_forced_action_app_wall_and_its_honest_twin(ctx, fresh, site):
    fresh.goto(f"{site}/forced/appwall.html")
    r = results_for(ctx, "forced/appwall.html", want=lambda r: "DP-04" in codes(r))
    assert "DP-04" in codes(r), r
    fresh.goto(f"{site}/forced/appwall-ok.html")
    fresh.wait_for_timeout(1800)
    r = results_for(ctx, "appwall-ok.html", wait_ms=1500)
    assert "DP-04" not in codes(r), "a wall with 'Continue on website' is not forced"


def test_subscription_trap_fine_print_and_no_cancel_route(ctx, fresh, site):
    fresh.goto(f"{site}/subs/trial.html")
    r = results_for(ctx, "subs/trial.html", want=lambda r: codes(r).count("DP-05") == 2)
    tiers = sorted(f["tier"] for f in r["findings"] if f["code"] == "DP-05")
    assert tiers == ["corroborated", "indicative"], r["findings"]
    fresh.goto(f"{site}/subs/honest.html")
    fresh.wait_for_timeout(1800)
    r = results_for(ctx, "subs/honest.html", wait_ms=1500)
    assert "DP-05" not in codes(r), r["findings"]


def test_bait_and_switch_price_rises_in_the_cart(ctx, fresh, site):
    fresh.goto(f"{site}/shop/bait-product.html")
    results_for(ctx, "bait-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/bait-cart.html")
    r = results_for(ctx, "bait-cart.html", want=lambda r: "DP-07" in codes(r))
    f = next(f for f in r["findings"] if f["code"] == "DP-07")
    assert "₹549" in f["title"] and "₹499" in f["title"], f
    assert "DP-08" not in codes(r), "the rise is the item's own price, not a fee"


def test_proceeding_from_the_cart_keeps_the_price_you_picked(ctx, fresh, site):
    """"Proceed to checkout" under a cart "Subtotal ₹348" used to replace the
    ₹299 the shopper picked, hiding the fees already in that subtotal."""
    fresh.goto(f"{site}/shop/flow-product.html")
    results_for(ctx, "flow-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/flow-cart.html")
    results_for(ctx, "flow-cart.html", wait_ms=1500)
    fresh.click("#proceed")
    fresh.wait_for_url("**/flow-checkout.html")
    r = results_for(ctx, "flow-checkout.html", want=lambda r: "DP-08" in codes(r))
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "₹299" in drip["title"] and "₹457" in drip["title"], drip


def test_a_quantity_beside_the_name_is_not_a_price_rise(ctx, fresh, site):
    fresh.goto(f"{site}/shop/qty-product.html")
    results_for(ctx, "qty-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/qty-cart.html")
    r = results_for(ctx, "qty-cart.html", wait_ms=2500)
    assert "DP-07" not in codes(r), r["findings"]


def test_optional_marketing_and_lawful_notices_are_not_forced_action(ctx, fresh, site):
    fresh.goto(f"{site}/forced/optional.html")
    r = results_for(ctx, "forced/optional.html", wait_ms=3000, want=lambda r: r.get("page") is not None)
    assert r and not r.get("missing"), r
    assert "DP-04" not in codes(r), r["findings"]
    # "(we do not store your CVV)", "(unsubscribe anytime)" are reassurances,
    # not an opt-out worded against its own tick.
    assert "DP-11" not in codes(r), r["findings"]


def test_a_no_thanks_faded_with_opacity_is_caught(ctx, fresh, site):
    fresh.goto(f"{site}/modal/faded.html")
    r = results_for(ctx, "faded.html", want=lambda r: "DP-06" in codes(r))
    f = next(f for f in r["findings"] if f["code"] == "DP-06")
    assert float(f["evidence"]["decline_contrast"].split(":")[0]) < 3.0, f


def test_a_bag_product_page_is_a_product_page(ctx, fresh, site):
    """"Laptop Bag" in the heading and "Customer reviews" below it made the
    extension treat a product page as a cart: no price check, no journey.
    Promotional "Don't miss out" buttons are not confirmshaming, and an
    opacity:0 quick-view is not on screen at all."""
    fresh.goto(f"{site}/shop/laptop-bag.html")
    r = results_for(ctx, "laptop-bag.html", want=lambda r: r.get("page") == "product")
    assert r.get("page") == "product" and r["history"]["current"] == "₹1,499", r
    assert not {"DP-03", "DP-06", "DP-09"} & set(codes(r)), r["findings"]


def test_notes_beside_amounts_and_emi_lines_do_not_replace_the_total(ctx, fresh, site):
    """"₹457 (You save ₹100)" is a total of ₹457; "₹49 (Free above ₹499)" is
    a ₹49 fee; "Or you pay ₹152/month" and "Choose how to pay / Wallet ₹50"
    are not the total."""
    fresh.goto(f"{site}/shop/notes-product.html")
    results_for(ctx, "notes-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/notes-checkout.html")
    r = results_for(ctx, "notes-checkout.html", want=lambda r: "DP-08" in codes(r))
    assert r["total"]["value"] == "₹457", r.get("total")
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "₹299" in drip["title"] and "₹457" in drip["title"], drip
    assert "Delivery fee ₹49" in drip["detail"], drip


def test_a_plan_card_that_mentions_emi_is_still_a_subscription(ctx, fresh, site):
    fresh.goto(f"{site}/subs/emi-plan.html")
    r = results_for(ctx, "subs/emi-plan.html", want=lambda r: "DP-05" in codes(r))
    assert "DP-05" in codes(r), r["findings"]


def test_label_notes_upi_offers_and_threshold_perks_are_read_right(ctx, fresh, site):
    """"Order Total (You save ₹100)" beside ₹457 is ₹457; "Delivery fee (Save
    ₹40)" beside FREE is no fee; "Use UPI to pay and get ₹50 cashback" is
    not the total; "Free Gift Wrap (on orders above ₹499)" adds nothing."""
    fresh.goto(f"{site}/shop/labels-product.html")
    results_for(ctx, "labels-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/labels-checkout.html")
    r = results_for(ctx, "labels-checkout.html", want=lambda r: "DP-08" in codes(r))
    assert r["total"]["value"] == "₹457", r.get("total")
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "Delivery" not in drip["detail"] and "₹158 of the ₹158" in drip["detail"], drip
    assert "DP-02" not in codes(r), r["findings"]


def test_savings_no_cost_emi_and_free_rows_are_not_charges(ctx, fresh, site):
    """Tenth review: "FREE <small>You save ₹40</small>" is no delivery fee;
    "Free gift wrap (₹50 cashback)" and "Save ₹100 with complimentary
    warranty" are not paid extras; a pre-selected "No-Cost EMI" radio is a
    way to pay, not the shop declining for you."""
    fresh.goto(f"{site}/shop/r10-product.html")
    results_for(ctx, "r10-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r10-checkout.html")
    r = results_for(ctx, "r10-checkout.html", want=lambda r: r.get("total"))
    assert r["total"]["value"] == "₹899", r.get("total")
    assert "DP-02" not in codes(r) and "DP-08" not in codes(r) and "DP-12" not in codes(r), r["findings"]


def test_unbracketed_savings_free_wording_and_an_app_shell(ctx, fresh, site):
    """Eleventh review: "Delivery Fee — Save ₹40" beside FREE is no fee and
    "Order Total — You save ₹100" beside ₹1,299 is ₹1,299; "Interest-free
    EMI" and "Worry-free ... (₹79)" are not refusals; and a pop-up inside a
    position:fixed app shell is still seen."""
    fresh.goto(f"{site}/shop/r11-product.html")
    results_for(ctx, "r11-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r11-checkout.html")
    r = results_for(ctx, "r11-checkout.html", want=lambda r: r.get("total"))
    assert r["total"]["value"] == "₹1,299", r.get("total")
    assert "DP-02" not in codes(r) and "DP-08" not in codes(r), r["findings"]
    debug = r.get("debug") or {}
    assert str(debug.get("Pop-ups on screen", "0")) != "0", debug


def test_fare_tiers_acknowledgements_struck_fees_and_split_offers(ctx, fresh, site):
    """Twelfth review: a dearer "(Free cancellation) ₹5,099" option is not a
    "no" beside the cheaper default; unpriced policy / RBI tokenisation /
    certificate boxes are not paid extras; "<s>₹40</s> FREE" is free; and
    "You pay | ₹4,159 with UPI cashback" is not the total."""
    fresh.goto(f"{site}/shop/r12-product.html")
    results_for(ctx, "r12-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r12-checkout.html")
    r = results_for(ctx, "r12-checkout.html", want=lambda r: r.get("total"))
    assert r["total"]["value"] == "₹4,599", r.get("total")
    assert "DP-02" not in codes(r) and "DP-08" not in codes(r), r["findings"]


def test_struck_label_prices_value_notes_preferences_and_tax_notes(ctx, fresh, site):
    """Thirteenth review: "Gift wrap: <s>₹49</s> FREE", "(₹49 value)",
    "Add GSTIN", "address book", "gift message" and "(no fee)" are not paid
    extras; "₹457 <small>incl. ₹82 GST</small>" is a ₹457 total."""
    fresh.goto(f"{site}/shop/r13-product.html")
    results_for(ctx, "r13-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r13-checkout.html")
    r = results_for(ctx, "r13-checkout.html", want=lambda r: r.get("total"))
    assert r["total"]["value"] == "₹457", r.get("total")
    assert "DP-02" not in codes(r) and "DP-08" not in codes(r), r["findings"]


def test_document_boxes_paytm_offers_numeric_conditions_and_named_tax_notes(ctx, fresh, site):
    """Fourteenth review: "Email me my travel insurance certificate" and "I
    accept the Travel Insurance Policy" buy nothing; "You pay ₹430 via Paytm"
    is an offer, not the total; "<s>₹499</s> FREE above <b>₹49</b>" is a free
    delivery row (₹49 is a condition, not inside "₹499"); and "₹457 incl. GST
    ₹70" is a ₹457 total."""
    fresh.goto(f"{site}/shop/r14-product.html")
    results_for(ctx, "r14-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r14-checkout.html")
    r = results_for(ctx, "r14-checkout.html", want=lambda r: r.get("total"))
    assert r["total"]["value"] == "₹457", r.get("total")
    assert "DP-02" not in codes(r) and "DP-08" not in codes(r), r["findings"]
    assert not any(f["value"] == "₹49" for f in r.get("fees", [])), r.get("fees")


def test_an_unpriced_auto_renewing_plan_box_is_a_repeating_charge(ctx, fresh, site):
    """Fourteenth review: "I agree to auto-renew my Pro membership monthly"
    was dropped as a preference ("agree"), and "Auto-renew my subscription
    every month" was not reported at all. Both are DP-12; the newsletter box
    is nothing."""
    fresh.goto(f"{site}/subs/r14-autorenew.html")
    r = results_for(ctx, "subs/r14-autorenew.html", want=lambda r: codes(r).count("DP-12") >= 2)
    dp12 = [f for f in r["findings"] if f["code"] == "DP-12"]
    assert len(dp12) == 2, r["findings"]
    assert not any("newsletter" in f["detail"] for f in dp12)
    assert "DP-02" not in codes(r), r["findings"]


def test_a_struck_fee_with_a_saving_note_and_repeating_benefits(ctx, fresh, site):
    """Fifteenth review: "Delivery Fee <s>₹40</s> FREE <small>You save
    <b>₹40</b></small>" is free, not a ₹40 fee; a monthly wallet balance and
    a monthly rebate are not repeating charges."""
    fresh.goto(f"{site}/shop/r15-product.html")
    results_for(ctx, "r15-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r15-checkout.html")
    r = results_for(ctx, "r15-checkout.html", want=lambda r: r.get("total"))
    assert r["total"]["value"] == "₹457", r.get("total")
    assert not any(f["value"] == "₹40" for f in r.get("fees", [])), r.get("fees")
    assert not {"DP-02", "DP-08", "DP-12"} & set(codes(r)), r["findings"]


def test_auto_renewing_plans_with_a_saving_or_a_policy_note_are_repeating_charges(ctx, fresh, site):
    """Fifteenth review: "(save ₹100)" and "(Privacy Policy applies)" hid
    DP-12; "Apply ₹100 monthly cashback" is a benefit, not a plan."""
    fresh.goto(f"{site}/subs/r15-plans.html")
    r = results_for(ctx, "subs/r15-plans.html", want=lambda r: codes(r).count("DP-12") >= 2)
    dp12 = [f for f in r["findings"] if f["code"] == "DP-12"]
    assert len(dp12) == 2, r["findings"]
    assert not any("cashback" in f["detail"] for f in dp12)


def test_split_span_prices_rebates_and_complimentary_plans(ctx, fresh, site):
    """Sixteenth review: "<span>₹</span><span>70</span><span>.80</span>" is
    ₹70.80 (joined with spaces it read as ₹70 and the fee was lost); a
    "-₹50" rebate is not a paid add-on; a complimentary monthly membership
    is not a repeating charge."""
    fresh.goto(f"{site}/shop/r16-product.html")
    results_for(ctx, "r16-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r16-checkout.html")
    r = results_for(ctx, "r16-checkout.html", want=lambda r: r.get("total") and r.get("fees"))
    assert r["total"]["value"] == "₹527.80", r.get("total")
    assert any(f["value"] == "₹70.80" for f in r.get("fees", [])), r.get("fees")
    assert not {"DP-02", "DP-12"} & set(codes(r)), r["findings"]


def test_inline_block_and_flex_split_prices_and_a_ticked_opt_out(ctx, fresh, site):
    """Seventeenth review: inline-block and flex split prices ("₹" "70"
    ".80") are one price; a ticked "Do not add Travel Insurance ₹199" is
    trick wording (DP-11), not a paid add-on (DP-02)."""
    fresh.goto(f"{site}/shop/r17-product.html")
    results_for(ctx, "r17-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r17-checkout.html")
    r = results_for(ctx, "r17-checkout.html", want=lambda r: r.get("total") and r.get("fees"))
    assert r["total"]["value"] == "₹527.80", r.get("total")
    assert any(f["value"] == "₹70.80" for f in r.get("fees", [])), r.get("fees")
    assert "DP-02" not in codes(r), r["findings"]
    assert "DP-11" in codes(r), r["findings"]


def test_one_text_node_fees_and_totals_and_hidden_or_repeated_wording(ctx, fresh, site):
    """Eighteenth review: "₹40 · Free above ₹499" is a ₹40 fee (not ₹499);
    "₹497 incl. ₹82 GST" is a ₹497 total (not ₹82); a hidden checkbox's
    wording is not reported, and the same wording twice is one finding."""
    fresh.goto(f"{site}/shop/r18-product.html")
    results_for(ctx, "r18-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r18-checkout.html")
    r = results_for(ctx, "r18-checkout.html", want=lambda r: r.get("total") and r.get("fees"))
    assert r["total"]["value"] == "₹497", r.get("total")
    assert [f["value"] for f in r.get("fees", [])] == ["₹40"], r.get("fees")
    dp11 = [f for f in r["findings"] if f["code"] == "DP-11"]
    assert len(dp11) == 1, dp11
    assert "not receiving updates" not in json.dumps(dp11)


def test_bracketed_notes_value_notes_ticked_opt_outs_and_styled_boxes(ctx, fresh, site):
    """Nineteenth review: "₹457 incl. ₹82 GST" on the product page is ₹457;
    "<b>₹457</b> <small>(₹82 GST)</small>" is a ₹457 total; "FREE (₹40
    value)" is free; an unticked "Do not send me offers" does not hide the
    ticked one; a visually hidden box with a <label for> is still seen."""
    fresh.goto(f"{site}/shop/r19-product.html")
    p = results_for(ctx, "r19-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/r19-checkout.html")
    r = results_for(ctx, "r19-checkout.html", want=lambda r: r.get("total"))
    assert r["total"]["value"] == "₹457", r.get("total")
    assert not any(f["value"] == "₹40" for f in r.get("fees", [])), r.get("fees")
    assert "DP-08" not in codes(r), r["findings"]
    dp11 = [f for f in r["findings"] if f["code"] == "DP-11"]
    texts = json.dumps(dp11)
    assert "Do not send me offers" in texts, dp11
    assert "marketing calls" in texts, dp11


def test_a_cheaper_second_item_is_not_called_a_match(ctx, fresh, site):
    fresh.goto(f"{site}/shop/multi-product.html")
    results_for(ctx, "multi-product.html", want=lambda r: r.get("page") == "product")
    fresh.click("#buy")
    fresh.wait_for_url("**/multi-cart.html")
    r = results_for(ctx, "multi-cart.html", want=lambda r: r.get("notes"))
    assert not any("matches the price" in n["text"] for n in r["notes"]), r["notes"]


def test_a_hash_jump_keeps_the_results_of_a_page_scanned_by_hand(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/plain/page.html")
    page.wait_for_timeout(1200)
    r = results_for(ctx, "plain/page.html", wait_ms=800)
    popup = open_popup(ctx, r["tabId"])
    popup.click("#scan")
    r = results_for(ctx, "plain/page.html", want=lambda r: "DP-02" in codes(r))
    popup.close()
    page.evaluate("location.hash = 'details'")
    page.evaluate("history.replaceState(null, '', location.pathname + '?utm_source=mail#details')")
    page.wait_for_timeout(800)
    r = results_for(ctx, "plain/page.html", wait_ms=800)
    assert r and "DP-02" in codes(r), r


def test_hard_to_see_sponsored_labels_and_readable_ones(ctx, fresh, site):
    fresh.goto(f"{site}/search/results.html")
    r = results_for(ctx, "search/results.html", want=lambda r: "DP-09" in codes(r))
    assert "2" in next(f for f in r["findings"] if f["code"] == "DP-09")["title"]
    fresh.goto(f"{site}/search/readable.html")
    r = results_for(ctx, "search/readable.html", want=lambda r: r.get("notes"))
    assert "DP-09" not in codes(r)
    assert any("sponsored" in n["text"] for n in r["notes"])


def test_a_pop_up_that_comes_back_after_closing_is_nagging(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/nag/page.html")
    page.wait_for_selector("#pop", state="visible")
    page.wait_for_timeout(2000)                         # let a scan see it
    page.click("#close")
    page.wait_for_timeout(2000)                         # a scan sees it gone
    page.wait_for_selector("#pop", state="visible", timeout=8000)
    r = results_for(ctx, "nag/page.html", wait_ms=8000, want=lambda r: "DP-10" in codes(r))
    f = next(f for f in r["findings"] if f["code"] == "DP-10")
    assert f["evidence"]["shown_again_after_closing"] == "1", f


def test_a_pop_up_shown_once_is_not_nagging(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/nag/page.html")
    page.wait_for_selector("#pop", state="visible")
    page.wait_for_timeout(2500)
    r = results_for(ctx, "nag/page.html", wait_ms=1000)
    assert "DP-10" not in codes(r)


def test_a_virus_scare_with_a_download_is_rogue_malware(ctx, fresh, site):
    fresh.goto(f"{site}/scare/page.html")
    r = results_for(ctx, "scare/page.html", want=lambda r: "DP-13" in codes(r))
    f = next(f for f in r["findings"] if f["code"] == "DP-13")
    assert f["evidence"]["executable_link"] == "cleaner.apk", f
    # Presentation only: never above indicative, as on the server.
    assert f["tier"] == "indicative", f


def test_a_hindi_checkout_is_read_too(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/hindi/product.html")
    r = results_for(ctx, "hindi/product.html", want=lambda r: r.get("page") == "product")
    assert r["history"]["current"] == "₹699", r
    assert any("जल्दी" in n["text"] or "सिर्फ़" in n["text"] for n in r["notes"]), r["notes"]
    page.click("#buy")
    page.wait_for_url("**/hindi/checkout.html")
    r = results_for(ctx, "hindi/checkout.html",
                    want=lambda r: {"DP-02", "DP-03", "DP-08"} <= set(codes(r)))
    assert {"DP-02", "DP-03", "DP-08"} <= set(codes(r)), r
    drip = next(f for f in r["findings"] if f["code"] == "DP-08")
    assert "₹40" in drip["detail"] and "शुल्क" in drip["detail"], drip


def test_the_same_stock_claim_days_apart_becomes_an_indicative_finding(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/shop/product.html")
    results_for(ctx, "shop/product.html", want=lambda r: r.get("history"))
    # Pretend that visit was yesterday.
    ctx.sw.evaluate("""async () => {
        const all = await chrome.storage.local.get(null);
        for (const [k, v] of Object.entries(all)) {
            if (!k.startsWith('ph:') || !v.claims) continue;
            v.claims = v.claims.map(c => Object.assign(c, {t: c.t - 26 * 3600 * 1000}));
            v.pts = v.pts.map(p => Object.assign(p, {t: p.t - 26 * 3600 * 1000}));
            await chrome.storage.local.set({[k]: v});
        }
    }""")
    page.reload()
    r = results_for(ctx, "shop/product.html", want=lambda r: "DP-01" in codes(r))
    f = next(f for f in r["findings"] if f["code"] == "DP-01")
    assert f["tier"] == "indicative" and "Only 3 left" in f["title"], f


def test_price_comparison_across_two_shops(ctx, fresh, site):
    """localhost and 127.0.0.1 are different sites to the extension: the
    same phone seen on both shows up as 'seen elsewhere', by fingerprint."""
    port = site.rsplit(":", 1)[1]
    page = fresh
    page.goto(f"http://localhost:{port}/shop/compare-a.html")
    results_for(ctx, "compare-a.html", want=lambda r: r.get("history"))
    page.goto(f"{site}/shop/compare-b.html")
    r = results_for(ctx, "compare-b.html", want=lambda r: (r.get("history") or {}).get("elsewhere"))
    seen = r["history"]["elsewhere"]
    assert seen and seen[0]["site"] == "localhost" and seen[0]["price"] == "₹69,900", seen
    popup = open_popup(ctx, r["tabId"])
    text = popup.inner_text("#compare")
    assert "localhost" in text and "cheaper" in text, text
    assert popup.query_selector_all("#compare-links a"), "no compare links"
    assert all(a.get_attribute("rel") == "noopener noreferrer" for a in popup.query_selector_all("#compare-links a"))
    blob = json.dumps(ctx.sw.evaluate("chrome.storage.local.get(null)"))
    assert "iPhone" not in blob and "iphone" not in blob, "a product name was stored"
    popup.close()


def test_the_popup_lists_all_thirteen_patterns_honestly(ctx, fresh, site):
    fresh.goto(f"{site}/shop/product.html")
    r = results_for(ctx, "shop/product.html")
    popup = open_popup(ctx, r["tabId"])
    rows = popup.query_selector_all("#coverage li")
    assert len(rows) == 13
    text = popup.text_content("#coverage").lower()   # inside a closed <details>
    assert text.count("partial") == 2, "DP-05 and DP-13 are partial and must say so"
    popup.close()


def test_one_site_cannot_read_another_sites_session_memory(ctx):
    """The background hands a page only its own site's session memory: the
    price you picked on one shop is not readable by another shop's page."""
    allowed = lambda key, url: ctx.sw.evaluate("([k, u]) => allowedKey(k, {url: u, tab: {}})", [key, url])
    assert allowed("journey:makemytrip.com", "https://www.makemytrip.com/flight/review")
    assert allowed("timer:makemytrip.com/flight/review:0", "https://flights.makemytrip.com/x")
    assert not allowed("journey:makemytrip.com", "https://www.goibibo.com/flights")
    assert not allowed("tab:12", "https://www.makemytrip.com/")
    assert not allowed("journey:makemytrip.com.evil.in", "https://www.makemytrip.com/")


def test_diagnostics_name_what_was_read(ctx, fresh, site):
    fresh.goto(f"{site}/travel/results.html")
    fresh.wait_for_timeout(500)
    fresh.click("#pick")
    fresh.wait_for_url("**/review.html")
    r = results_for(ctx, "review.html", want=lambda r: "DP-08" in codes(r))
    popup = open_popup(ctx, r["tabId"])
    text = popup.evaluate("tab => UlteriorCore.buildDiagnostics(tab)", r)
    assert "Total read: ₹5,148" in text and "Convenience fee ₹350" in text and "Page type: checkout" in text
    popup.close()


# ------------------------------------------------------ price tracking (2.2)

def _seed_history(ctx, key, points):
    """points: [(days_ago, price)]"""
    ctx.sw.evaluate("""async ([key, pts]) => {
        const now = Date.now();
        await chrome.storage.local.set({['ph:' + key]: {pts: pts.map(([d, p]) => ({p, t: now - d * 86400000})), fp: [], claims: []},
                                        ph_index: [key]});
    }""", [key, points])


def test_a_product_page_gets_a_price_check_even_with_no_findings(ctx, fresh, site):
    fresh.goto(f"{site}/shop/product.html")
    r = results_for(ctx, "shop/product.html", want=lambda r: r.get("price"))
    assert r["price"]["verdict"]["kind"] == "unknown"
    fresh.wait_for_selector("ulterior-alert[data-mode=price]", state="attached", timeout=5000)
    assert fresh.get_attribute("ulterior-alert", "data-verdict") == "unknown"


def test_history_gives_a_verdict_and_exposes_a_fake_mrp_discount(ctx, fresh, site):
    _seed_history(ctx, "127.0.0.1:/shop/product.html", [(60, 1399), (40, 1349), (20, 1399), (6, 1349)])
    fresh.goto(f"{site}/shop/product.html")          # ₹1,299 now, "M.R.P. ₹2,499"
    r = results_for(ctx, "shop/product.html", want=lambda r: r.get("price") and r["price"]["verdict"]["kind"] != "unknown")
    pr = r["price"]
    assert pr["verdict"]["kind"] == "good" and "Lowest" in pr["verdict"]["label"], pr["verdict"]
    assert pr["mrp"] == 2499
    assert pr["discount"]["kind"] == "warn" and "never sold above ₹1,399" in pr["discount"]["text"], pr["discount"]
    popup = open_popup(ctx, r["tabId"])
    assert "Lowest" in popup.text_content("#verdict")   # drawn uppercase by CSS
    assert popup.query_selector("#chart path.pc-line"), "no price line drawn"
    assert len(popup.query_selector_all("#pricelist li")) == 5, "the same prices must be readable as a list"
    popup.close()


def test_watching_a_price_and_being_alerted_once_per_drop(ctx, fresh, site):
    page = fresh
    page.goto(f"{site}/shop/product.html?p=1499&utm=secret")
    r = results_for(ctx, "shop/product.html", want=lambda r: r.get("price"))
    popup = open_popup(ctx, r["tabId"])
    popup.fill("#target", "1400")
    popup.click("#watch")
    popup.wait_for_selector("#watching", state="visible")
    popup.close()
    item = ctx.sw.evaluate("chrome.storage.local.get('watch:127.0.0.1:/shop/product.html')")["watch:127.0.0.1:/shop/product.html"]
    assert item["target"] == 1400 and item["url"].endswith("/shop/product.html"), item
    assert "secret" not in json.dumps(item), "the watched link kept its query string"

    log = lambda: ctx.sw.evaluate("chrome.storage.local.get('alerts_log')").get("alerts_log") or []
    assert log() == []
    page.goto(f"{site}/shop/product.html?p=1399")         # under target: alert
    results_for(ctx, "shop/product.html", want=lambda r: r.get("price") and r["price"]["current"] == 1399)
    page.wait_for_timeout(800)
    assert len(log()) == 1 and log()[0]["price"] == 1399, log()
    page.reload()                                          # same price: no second alert
    page.wait_for_timeout(2000)
    assert len(log()) == 1, log()
    page.goto(f"{site}/shop/product.html?p=1299")         # lower again: alert
    results_for(ctx, "shop/product.html", want=lambda r: r.get("price") and r["price"]["current"] == 1299)
    page.wait_for_timeout(800)
    assert len(log()) == 2 and log()[0]["price"] == 1299, log()


def test_the_watchlist_page_lists_and_removes(ctx, fresh, site):
    fresh.goto(f"{site}/shop/product.html")
    r = results_for(ctx, "shop/product.html", want=lambda r: r.get("price"))
    popup = open_popup(ctx, r["tabId"])
    popup.fill("#target", "999")
    popup.click("#watch")
    popup.wait_for_selector("#watching", state="visible")
    popup.close()
    wl = ctx.new_page()
    wl.goto(f"chrome-extension://{ctx.ext_id}/watchlist.html")
    wl.wait_for_selector(".item")
    assert "Steel water bottle" in wl.inner_text(".item h2")
    assert "₹999" in wl.inner_text(".item")
    wl.click(".item button:has-text('Remove')")
    wl.wait_for_selector("#empty", state="visible")
    wl.close()


def test_the_price_check_can_be_switched_off(ctx, fresh, site):
    ctx.sw.evaluate("chrome.storage.local.set({settings: {overlay: true, history: true, priceCheck: false}})")
    fresh.goto(f"{site}/shop/product.html")
    results_for(ctx, "shop/product.html", want=lambda r: r.get("price"))
    fresh.wait_for_timeout(800)
    assert fresh.query_selector("ulterior-alert") is None
