/**
 * Unit tests for extension/src/core.js -- the arithmetic and vocabularies
 * the findings rest on. Plain Node, no browser, no dependencies.
 * Run directly with `node tests/extension_core.test.js`, or through pytest
 * (tests/test_extension_static.py), which skips it if Node is not installed.
 */
const assert = require("assert");
const C = require("../extension/src/core.js");

let failures = 0;
function test(name, fn) {
  try { fn(); console.log("PASS", name); }
  catch (e) { failures++; console.log("FAIL", name, "\n  ", e.message); }
}

test("Indian money formats parse", () => {
  const v = (s) => C.parseAmounts(s).map((a) => a.value);
  assert.deepStrictEqual(v("₹1,23,456.50"), [123456.5]);
  assert.deepStrictEqual(v("Rs. 499"), [499]);
  assert.deepStrictEqual(v("Rs 499/-"), [499]);
  assert.deepStrictEqual(v("INR 1,299"), [1299]);
  assert.deepStrictEqual(v("₹ 2,499"), [2499]);
  assert.deepStrictEqual(v("-₹50"), [-50]);
  assert.deepStrictEqual(v("Base ₹4,599 + fee ₹350"), [4599, 350]);
  assert.deepStrictEqual(v("2h 15m, gate 12"), []);
});

test("formatINR uses lakh grouping", () => {
  assert.strictEqual(C.formatINR(123456.5), "₹1,23,456.50");
  assert.strictEqual(C.formatINR(4599), "₹4,599");
  assert.strictEqual(C.formatINR(572.8), "₹572.80");
});

test("fee labels match the usual names and not taxes", () => {
  for (const s of ["Convenience fee", "Convenience Fees", "Platform fee", "Handling charges",
                   "Internet handling fee", "Booking fee", "Small cart fee", "Rain fee"]) {
    assert.ok(C.FEE_LABEL_RE.test(s), s);
  }
  for (const s of ["GST", "Taxes", "Base fare", "Discount"]) assert.ok(!C.FEE_LABEL_RE.test(s), s);
});

test("benefits are not add-ons", () => {
  assert.ok(C.BENEFIT_RE.test("Use my wallet balance"));
  assert.ok(C.BENEFIT_RE.test("Apply coupon SAVE10"));
  assert.ok(!C.BENEFIT_RE.test("Add travel insurance ₹199"));
  assert.ok(C.PAID_ADDON_RE.test("Contribute ₹2 to charity"));
});

test("'in stock' alone is not urgency", () => {
  assert.ok(!C.URGENCY_PATTERNS.some((p) => p.test("In stock")));
  assert.ok(C.URGENCY_PATTERNS.some((p) => p.test("Only 2 left in stock")));
});

test("countdowns parse; flight durations do not", () => {
  assert.strictEqual(C.parseCountdown("09:59"), 599);
  assert.strictEqual(C.parseCountdown("1:02:03"), 3723);
  assert.strictEqual(C.parseCountdown("08m 12s"), 492);
  assert.strictEqual(C.parseCountdown("2h 15m"), null);
});

test("site keys group subdomains", () => {
  assert.strictEqual(C.siteOf("www.flights.makemytrip.com"), "makemytrip.com");
  assert.strictEqual(C.siteOf("www.amazon.in"), "amazon.in");
  assert.strictEqual(C.siteOf("shop.example.co.in"), "example.co.in");
  assert.strictEqual(C.siteOf("127.0.0.1"), "127.0.0.1");
});

test("product keys keep the id and drop the rest", () => {
  assert.strictEqual(C.productKey("https://www.amazon.in/Some-Name/dp/B0ABCDEF12/ref=x?tag=y"), "amazon.in:B0ABCDEF12");
  assert.strictEqual(C.productKey("https://www.flipkart.com/x/p/itmabc123?pid=MOBG123&lid=1"), "flipkart.com:MOBG123");
  assert.strictEqual(C.productKey("https://www.myntra.com/shoes/x/y/1234567/buy"), "myntra.com:1234567");
  assert.strictEqual(C.productKey("https://shop.example.com/"), null);
});

test("drip judgement", () => {
  const j = (start, total, qty, fees) => C.judgeJourney(start, total, qty, fees).kind;
  assert.strictEqual(j({ price: 4599 }, 5148, 1, [{ value: 350 }]), "drip");
  assert.strictEqual(j({ price: 4599 }, 4599, 1, []), "match");
  assert.strictEqual(j({ price: 250 }, 572.8, 2, [{ value: 70.8 }]), "drip");
  assert.strictEqual(j({ price: 250 }, 500, 2, []), "match");
  assert.strictEqual(j({ price: 4599 }, 5148, 1, []), "unexplained");
  assert.strictEqual(j({ price: 4599, disclosed: true }, 5148, 1, [{ value: 350 }]), "disclosed");
});

test("contrast matches WCAG reference values", () => {
  const r = C.contrastRatio({ r: 0, g: 0, b: 0 }, { r: 255, g: 255, b: 255 });
  assert.ok(Math.abs(r - 21) < 0.01, r);
  const g = C.contrastRatio({ r: 118, g: 118, b: 118 }, { r: 255, g: 255, b: 255 });
  assert.ok(g > 4.5 && g < 4.6, g);
});

test("redaction removes contact details and booking refs", () => {
  const s = C.redact("Mail a@b.co, call +91 98765 43210, PNR: AB12CD, PAN ABCDE1234F");
  assert.ok(!/a@b\.co|98765|AB12CD|ABCDE1234F/.test(s), s);
});

test("the report names the site, never a URL, and carries the disclaimer", () => {
  const t = C.buildReport("example.com", [{ code: "DP-08", tier: "corroborated", title: "t", detail: "d", evidence: { fees_first_shown_here: "x" } }], new Date(0));
  assert.ok(t.includes("example.com") && !t.includes("http"));
  assert.ok(t.includes("not a legal determination") && t.includes("1915"));
  assert.ok(t.includes("fees first shown here: x"));
});

test("Hindi and Hinglish vocabulary", () => {
  const N = (x) => C.normalizeQuotes(x);
  assert.ok(C.URGENCY_PATTERNS.some((p) => p.test("Jaldi karein! Sirf 2 bache hain")));
  assert.ok(C.URGENCY_PATTERNS.some((p) => p.test(N("जल्दी करें! सिर्फ़ 2 बचे हैं"))));
  assert.ok(C.FEE_LABEL_RE.test(N("सुविधा शुल्क")));
  assert.ok(C.TOTAL_LABELS.some((r) => r.test(N("कुल राशि"))));
  assert.ok(C.DECLINE_RE.test(N("नहीं, धन्यवाद")));
  assert.ok(C.GUILT_PATTERNS.some((p) => p.test(N("नहीं, मुझे बचत नहीं चाहिए"))));
  assert.ok(C.PAID_ADDON_RE.test(N("₹5 दान करें")));
  assert.deepStrictEqual(C.parseAmounts("रु. 499").map((a) => a.value), [499]);
  // A nukta typed as two code points still matches.
  assert.ok(C.URGENCY_PATTERNS.some((p) => p.test(N("सिर\u094d\u092b\u093c 2 बचे"))));
});

test("same product across shops by fingerprint, not by name", () => {
  const a = C.fingerprint("Apple iPhone 15 (Blue, 128 GB)");
  assert.ok(C.sameProduct(a, C.fingerprint("Apple iPhone 15 128GB - Blue")));
  assert.ok(!C.sameProduct(a, C.fingerprint("Apple iPhone 15 Pro (Black, 256 GB)")));
  assert.ok(a.every((h) => /^[0-9a-f]{8}$/.test(h)), "fingerprints are codes, not words");
});

test("a report payload carries no URL and is capped", () => {
  const p = C.buildReportPayload({ site: "x.in", page: "checkout", scannedAt: 0,
    findings: Array.from({ length: 30 }, () => ({ code: "DP-08", tier: "corroborated", title: "mail a@b.co",
      detail: "d".repeat(900), evidence: { k: "v" } })) });
  assert.strictEqual(p.findings.length, 20);
  assert.ok(!JSON.stringify(p).includes("http"));
  assert.ok(!JSON.stringify(p).includes("a@b.co"));
  assert.ok(p.findings[0].detail.length <= 600);
});

test("all thirteen patterns are listed, two of them honestly partial", () => {
  assert.strictEqual(C.EXTENSION_COVERAGE.length, 13);
  assert.deepStrictEqual(C.EXTENSION_COVERAGE.filter((r) => r[1] === "partial").map((r) => r[0]), ["DP-05", "DP-13"]);
});

test("deal verdict needs a week of history and says so", () => {
  const now = Date.now(), D = C.DAY;
  assert.strictEqual(C.dealVerdict(100, [{ p: 100, t: now }], now).kind, "unknown");
  const pts = [{ p: 1299, t: now - 60 * D }, { p: 1349, t: now - 40 * D }, { p: 1299, t: now - 20 * D }, { p: 1199, t: now - 5 * D }];
  assert.strictEqual(C.dealVerdict(1199, pts, now).kind, "good");
  assert.strictEqual(C.dealVerdict(1499, pts, now).kind, "high");
  assert.strictEqual(C.dealVerdict(1290, pts, now).kind, "fair");
});

test("a discount against an M.R.P. it never sold at is called out", () => {
  const now = Date.now(), D = C.DAY;
  const pts = [{ p: 1299, t: now - 60 * D }, { p: 1399, t: now - 30 * D }, { p: 1299, t: now - 2 * D }];
  const d = C.discountCheck(2499, 1299, pts, now);
  assert.strictEqual(d.kind, "warn");
  assert.ok(d.text.includes("never sold above ₹1,399"), d.text);
  assert.strictEqual(C.discountCheck(1399, 1299, pts, now).kind, "ok");
  assert.strictEqual(C.discountCheck(null, 1299, pts, now), null);
});

test("own readings win over community ones on the same day", () => {
  const t = Date.UTC(2026, 9, 1, 12);
  const m = C.mergeSeries([{ p: 100, t, src: "you" }], [{ p: 120, t: t + 3600e3, src: "community" }, { p: 130, t: t - C.DAY }]);
  assert.deepStrictEqual(m.map((x) => x.p), [130, 100]);
});

test("watched links drop their query string, except a product id", () => {
  // Tracking and search parameters go; the product-id parameter stays,
  // because on query-routed shops it is the only thing naming the product.
  assert.strictEqual(C.cleanProductUrl("https://www.flipkart.com/x/p/itm1?pid=A&affid=me&q=secret"), "https://www.flipkart.com/x/p/itm1?pid=A");
  assert.strictEqual(C.cleanProductUrl("https://www.flipkart.com/x/p/itm1?affid=me&q=secret"), "https://www.flipkart.com/x/p/itm1");
  assert.strictEqual(C.cleanProductUrl("javascript:alert(1)"), null);
  assert.strictEqual(C.suggestTarget(69900), 66400);
});

// --- second code review (November 2026) -----------------------------------
test("'rs' and 'inr' inside a word are not rupees", () => {
  const v = (s) => C.parseAmounts(s).map((a) => a.value);
  assert.deepStrictEqual(v("SNEAKERS 55"), []);
  assert.deepStrictEqual(v("OFFERS 200 and YEARS 2"), []);
  assert.deepStrictEqual(v("Rs. 499"), [499]);
});

test("a spaced minus is a discount only at the start or after '('", () => {
  const v = (s) => C.parseAmounts(s).map((a) => a.value);
  assert.deepStrictEqual(v("- ₹ 130"), [-130]);
  assert.deepStrictEqual(v("(- ₹ 130)"), [-130]);
  assert.deepStrictEqual(v("Convenience Fee - ₹49"), [49]);
});

test("query-routed shops keep their product id in the key", () => {
  const a = C.productKey("http://127.0.0.1:8000/shop/product.php?id=1");
  const b = C.productKey("http://127.0.0.1:8000/shop/product.php?id=2");
  assert.notStrictEqual(a, b);
  assert.strictEqual(C.productKey("http://127.0.0.1:8000/shop/product.php?id=1&utm_source=x"), a);
});

test("phones are redacted, but not the tail of a longer code", () => {
  assert.strictEqual(C.redact("Call 9876543210 now"), "Call [PHONE] now");
  assert.strictEqual(C.redact("Call +91 98765 43210"), "Call [PHONE]");
  assert.strictEqual(C.redact("SKU9876543210"), "SKU9876543210");
});

// --- third code review (November 2026) ------------------------------------
test("deadline wording with a clock is urgency", () => {
  assert.ok(C.URGENCY_PATTERNS.some((p) => p.test("Deal ends in 00:04:59")));
  assert.ok(C.URGENCY_PATTERNS.some((p) => p.test("Offer expires in 2h")));
});

test("wallet balance and cashback are benefits, not add-ons", () => {
  assert.ok(C.BENEFIT_RE.test("Use my \u20b950 wallet balance"));
  assert.ok(C.BENEFIT_RE.test("Apply \u20b9100 cashback"));
});

// --- fourth code review (November 2026) -----------------------------------
test("'no hidden fees' and 'inclusive of all fees' are not a disclosure of extra charges", () => {
  for (const t of ["Inclusive of all fees", "No hidden fees", "Zero delivery charges", "Delivery charges: FREE"]) {
    assert.strictEqual(C.disclosesCharges(t), false, t);
  }
  assert.strictEqual(C.disclosesCharges("+ \u20b940 delivery fee"), true);
  assert.strictEqual(C.disclosesCharges("Convenience fee \u20b999 extra"), true);
});

test("a neutral decline is not confirmshaming", () => {
  assert.strictEqual(C.isShaming("No, I don't need warranty"), false);
  assert.strictEqual(C.isShaming("No, continue without protection"), false);
  assert.strictEqual(C.isShaming("No thanks, I don't like discounts"), true);
  assert.strictEqual(C.isShaming("No, I don't want to save money"), true);
});

test("timestamps are not card numbers", () => {
  assert.strictEqual(C.redact("2026-11-28 15-08-30"), "2026-11-28 15-08-30");
  assert.strictEqual(C.redact("4111 1111 1111 1111"), "[CARD]");
});

// --- fifth code review (November 2026) ------------------------------------
test("taxes-and-fees-included wording is not a disclosure of extra charges", () => {
  for (const t of ["Inclusive of all taxes and fees", "All fees included", "\u20b90 delivery fee",
                   "Delivery charges are included"]) {
    assert.strictEqual(C.disclosesCharges(t), false, t);
  }
});

// --- sixth code review (November 2026) ------------------------------------
test("terms bundled with marketing is forced action; optional or lawful boxes are not", () => {
  const bundled = (l) => C.CONSENT_TERMS_RE.test(l) && C.CONSENT_MARKETING_RE.test(l);
  assert.strictEqual(bundled("I agree to receive promotional offers"), false);
  assert.strictEqual(bundled("I have read the Privacy Policy, including how my data is shared with third parties"), false);
  assert.strictEqual(bundled("I accept the Privacy Policy and agree you may share my details with delivery partners to fulfil this order"), false);
  assert.strictEqual(bundled("I accept the Terms to receive order updates via SMS"), false);
  assert.strictEqual(bundled("I agree to the Terms of Use and to receive promotional offers on WhatsApp"), true);
  assert.strictEqual(bundled("I agree to the Terms and to share my data with advertisers"), true);
});

test("multi-day timers and time ranges", () => {
  assert.strictEqual(C.parseCountdown("02:14:33:12"), 2 * 86400 + 14 * 3600 + 33 * 60 + 12);
  assert.notStrictEqual(C.parseCountdown("02:14:33:12"), C.parseCountdown("02:14:33:10"));
  assert.strictEqual(C.parseCountdown("10:00 - 18:00"), null);
  assert.strictEqual(C.parseCountdown("00:04:59"), 299);
});

test("formatINR carries paise into rupees", () => {
  assert.strictEqual(C.formatINR(99.999), "\u20b9100");
  assert.strictEqual(C.formatINR(1299.5), "\u20b91,299.50");
});

test("a size chart is not the kind of pop-up that nags", () => {
  assert.strictEqual(C.DIALOG_HINT_RE.test("Size chart: chest, waist, length in cm"), false);
  assert.strictEqual(C.DIALOG_HINT_RE.test("Get 10% off your first order! Sign up"), true);
});

// --- seventh code review (November 2026) ----------------------------------
test("hosting platforms keep the customer's own subdomain as the site", () => {
  assert.strictEqual(C.siteOf("ulterior-api-production.up.railway.app"), "ulterior-api-production.up.railway.app");
  assert.notStrictEqual(C.siteOf("store-a.myshopify.com"), C.siteOf("store-b.myshopify.com"));
  assert.strictEqual(C.siteOf("www.store-a.myshopify.com"), "store-a.myshopify.com");
  assert.strictEqual(C.siteOf("www.flights.makemytrip.com"), "makemytrip.com");
});

test("adverts are not confirmshaming", () => {
  assert.strictEqual(C.isShaming("Don't miss out \u2014 Shop deals"), false);
  assert.strictEqual(C.isShaming("No thanks, I don't mind missing out"), true);
});

test("more ways of saying charges are included", () => {
  for (const t of ["Delivery charges: Rs. 0", "incl. of all taxes and fees", "including taxes and fees"]) {
    assert.strictEqual(C.disclosesCharges(t), false, t);
  }
});

// --- eighth code review (November 2026) -----------------------------------
test("reassurances are not opt-outs worded against the tick", () => {
  assert.strictEqual(C.isOptOutLabel("Save my card (we do not store your CVV)"), false);
  assert.strictEqual(C.isOptOutLabel("Order updates on WhatsApp (unsubscribe anytime)"), false);
  assert.strictEqual(C.isOptOutLabel("Remember me (do not select on a public computer)"), false);
  assert.strictEqual(C.isOptOutLabel("Do not send me offers"), true);
});

test("affiliates alone are not marketing; a pay button starts with pay", () => {
  const bundled = (l) => C.CONSENT_TERMS_RE.test(l) && C.CONSENT_MARKETING_RE.test(l);
  assert.strictEqual(bundled("I agree to the Terms of Use and Privacy Policy of Flipkart and its affiliates"), false);
  assert.strictEqual(C.PAY_BUTTON_RE.test("Why pay full price? View offers"), false);
  assert.strictEqual(C.PAY_BUTTON_RE.test("Pay \u20b9500"), true);
  assert.strictEqual(C.PAY_BUTTON_RE.test("Proceed to pay"), true);
});

// --- ninth code review (November 2026) ------------------------------------
test("a zero fee with paise is still zero", () => {
  assert.strictEqual(C.disclosesCharges("Delivery fee: \u20b90.00"), false);
  assert.strictEqual(C.disclosesCharges("\u20b90.00 delivery fee"), false);
  assert.strictEqual(C.disclosesCharges("Delivery fee \u20b940"), true);
});

test("payment offers are not totals; a lower total is not a match", () => {
  const prio = (s) => C.TOTAL_LABELS.findIndex((r) => r.test(s));
  assert.strictEqual(prio("Use UPI to pay and get \u20b950 cashback"), -1);
  assert.ok(prio("To pay") >= 0);
  assert.strictEqual(C.judgeJourney({ price: 2999 }, 3258, 2, [{ value: 60 }], 0).kind, "lower");
  assert.strictEqual(C.judgeJourney({ price: 4599 }, 4599, 1, [], 0).kind, "match");
});

// --- tenth code review (November 2026) -------------------------------------
test("product keys always fit the server's key format", () => {
  const KEY_RE = /^([a-z0-9.-]{3,60}):([A-Za-z0-9/_.~%+-]{1,160})(?:\?[A-Za-z_]{1,20}=[A-Za-z0-9_-]{1,40})?$/;
  for (const url of ["https://shop.test/p/shirt-(blue),m:x", "https://shop.test/p/a;b!c*d'e@f=g&h$",
                     "https://shop.test/index.php?route=product/product&product_id=42",
                     "https://shop.test/p/" + "\u00e9".repeat(100)]) {
    const key = C.productKey(url);
    assert.ok(KEY_RE.test(key), key);
  }
  assert.strictEqual(C.productKey("https://shop.test/p/shirt-(blue)"), "shop.test:/p/shirt-%28blue%29");
});

test("the page key keeps a product-id parameter and nothing else", () => {
  assert.strictEqual(C.productIdParam(new URL("https://s.test/p?product_id=42&utm_source=x")), "product_id=42");
  assert.strictEqual(C.productIdParam(new URL("https://s.test/p?utm_source=x")), "");
});

// --- eleventh code review (November 2026) ----------------------------------
test("a Flipkart pid is validated like every other id", () => {
  assert.strictEqual(C.productKey("https://www.flipkart.com/x/p/itm123?pid=MOBGHWFHABCD1234"), "flipkart.com:MOBGHWFHABCD1234");
  assert.strictEqual(C.productKey("https://www.flipkart.com/x/p/itmabc123?pid=%3Cscript%3E"), "flipkart.com:itmabc123");
});

test("an id starting with 91 is not a phone number", () => {
  assert.strictEqual(C.redact("ITEM919876543210"), "ITEM919876543210");
  assert.ok(!C.redact("Call +91 98765 43210").includes("98765"));
});

// --- twelfth code review (November 2026) -----------------------------------
test("unpriced acknowledgements are not paid extras; real ones are", () => {
  const charge = (l) => C.UNPRICED_ADDON_RE.test(l) && C.UNPRICED_ADDON_RE.test(l.replace(C.NON_CHARGE_ACK_RE, " "));
  for (const l of ["I accept the Data Protection Policy", "Protect and tokenise my card as per RBI guidelines",
                   "Email me my warranty certificate"]) assert.strictEqual(charge(l), false, l);
  for (const l of ["Add travel insurance", "Donate ₹10 to charity", "Gift wrap this order"]) assert.strictEqual(charge(l), true, l);
});

// --- thirteenth code review (November 2026) ---------------------------------
test("checkout preferences are not paid extras; named extras are", () => {
  const charge = (l) => C.UNPRICED_ADDON_RE.test(l) && C.UNPRICED_ADDON_RE.test(l.replace(C.NON_CHARGE_ACK_RE, " "));
  for (const l of ["Add GSTIN for tax credit", "Add this address to my address book", "Include gift message"]) {
    assert.strictEqual(charge(l), false, l);
  }
  for (const l of ["Add travel insurance", "Add an extended warranty", "Include a tip for the rider"]) {
    assert.strictEqual(charge(l), true, l);
  }
});

// --- fourteenth code review (December 2026) ---------------------------------
test("an unpriced auto-renewing plan is a repeating charge; preferences and documents are not", () => {
  assert.strictEqual(typeof C.isUnpricedRecurringPlan, "function");
  for (const l of ["I agree to auto-renew my Pro membership monthly", "Auto-renew my subscription every month"]) {
    assert.strictEqual(C.isUnpricedRecurringPlan(l), true, l);
  }
  for (const l of ["Subscribe to our monthly newsletter", "Send me monthly order updates", "Free monthly membership",
                   "Email me my monthly membership invoice", "Pay in 3 monthly instalments with the plan",
                   "Auto-renew my Pro membership ₹149/month"]) {
    assert.strictEqual(C.isUnpricedRecurringPlan(l), false, l);
  }
});

test("a document or policy about an add-on buys nothing unless it also buys", () => {
  for (const l of ["Email me my travel insurance certificate", "Send me my extended warranty receipt",
                   "Email me my membership invoice", "I accept the Travel Insurance Policy"]) {
    assert.strictEqual(C.isDocumentOrPolicyBox(l), true, l);
  }
  for (const l of ["Add travel insurance and email me the policy", "Buy an extended warranty", "Add travel insurance"]) {
    assert.strictEqual(C.isDocumentOrPolicyBox(l), false, l);
  }
});

test("a pack size is not a quantity; a multiplier is", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const m = src.match(/const QTY_TEXT_RE = (\/.*\/i);/);
  assert.ok(m, "QTY_TEXT_RE not found");
  const re = eval(m[1]);
  const qty = (t) => { const q = t.match(re); return q ? +(q[1] || q[2] || q[3]) : 1; };
  for (const t of ["Juice 250ml x 6", "Biscuits 70g x 12", "Rice 1 kg x 2", "Shampoo 180 ML x 3"]) assert.strictEqual(qty(t), 1, t);
  assert.strictEqual(qty("Cotton Shirt x 2"), 2);
  assert.strictEqual(qty("Qty: 3"), 3);
});

test("a tax named before its amount is a note, not the row's amount", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const m = src.match(/const INCL_NOTE_RE = (\/.*\/gi);/);
  assert.ok(m, "INCL_NOTE_RE not found");
  const re = eval(m[1]);
  const left = (t) => C.parseAmounts(t.replace(re, " ")).map((a) => a.value);
  assert.deepStrictEqual(left("₹457 incl. GST ₹70"), [457]);
  assert.deepStrictEqual(left("₹457 incl. ₹70 GST"), [457]);
  assert.deepStrictEqual(left("₹457 inclusive of taxes: ₹70"), [457]);
});

// --- fifteenth code review (December 2026) ----------------------------------
test("a policy note does not hide a commitment; a saving does not price a plan", () => {
  assert.strictEqual(C.isDocumentOrPolicyBox("I agree to auto-renew my Pro membership monthly (Privacy Policy applies)"), false);
  assert.strictEqual(C.isDocumentOrPolicyBox("I accept the Travel Insurance Policy"), true);
  assert.strictEqual(C.isUnpricedRecurringPlan("I agree to auto-renew my Pro membership monthly (Privacy Policy applies)"), true);
  // The extension judges the label with its saving removed.
  assert.strictEqual(C.isUnpricedRecurringPlan("Auto-renew my Pro membership monthly ( )"), true);
});

test("a repeating benefit is a preference, not a plan", () => {
  for (const l of ["Use my ₹50 monthly wallet balance", "Apply ₹100 monthly cashback"]) {
    assert.ok(C.PREFERENCE_RE.test(l) && !C.PAID_PLAN_RE.test(l), l);
  }
  assert.ok(C.PAID_PLAN_RE.test("Prime membership ₹149/month with rewards"));
});

test("the row's amount is read without struck prices", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const fn = src.slice(src.indexOf("function amountForLabel"), src.indexOf("const LABEL_TAGS"));
  assert.ok(fn.includes("const t = unstruckText(row);"));
  assert.ok(!fn.includes("const t = textOf(row);"));
  assert.ok(src.includes("C.isUnpricedRecurringPlan(priced)"));
});

// --- sixteenth code review (December 2026) ----------------------------------
test("complimentary or no-fee repeating memberships are not plans", () => {
  for (const l of ["Complimentary monthly membership ( )", "Enrol in monthly loyalty membership (no fee)",
                   "Monthly membership at no extra cost"]) {
    assert.strictEqual(C.isUnpricedRecurringPlan(l), false, l);
  }
  assert.strictEqual(C.isUnpricedRecurringPlan("Auto-renew my Pro membership monthly"), true);
});

test("EMI notes after ';', a dash or in brackets are cut off, the plan price stays", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const m = src.match(/const withoutEmi = \(t\) => String\(t \|\| ""\)\.split\((\/.*\/)\)/);
  assert.ok(m, "withoutEmi not found");
  const split = eval(m[1]);
  const EMI = /\b(emi|emis|instal+ments?|pay\s*later|no[\s-]cost)\b/i;
  const keep = (t) => t.split(split).filter((s) => s && !EMI.test(s)).join(" ");
  for (const [line, price] of [["Pro Annual Plan ₹1,999/year — No-Cost EMI available", "₹1,999/year"],
                               ["Pro ₹499/month; No-Cost EMI", "₹499/month"],
                               ["Pro ₹499/month (No-Cost EMI available)", "₹499/month"]]) {
    const out = keep(line);
    assert.ok(out.includes(price) && !/EMI/.test(out), line + " -> " + out);
  }
});

test("a credit on an unpriced box is not a paid add-on", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  assert.ok(src.includes("C.parseAmounts(label).some((a) => a.value <= 0)"));
  assert.ok(!src.includes("C.parseAmounts(label).some((a) => a.value === 0)"));
});

// --- seventeenth code review (December 2026) --------------------------------
test("room capacity, scarcity and live viewers are not this order's count", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const nb = eval(src.match(/const NOT_BEFORE = (\/.*\/i);/)[1]);
  const na = eval(src.match(/const NOT_AFTER = (\/.*\/i);/)[1]);
  for (const before of ["Deluxe Room (Sleeps ", "Last ", "Serves ", "Fits "]) assert.ok(nb.test(before), before);
  for (const after of [" are viewing this", " at this fare", " found this helpful", " booked today"]) {
    assert.ok(na.test(after), after);
  }
  assert.ok(!nb.test("Base fare for ") && !na.test(") x ₹500"));
});

test("a split price is put back together after a currency sign only", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const body = src.slice(src.indexOf("function joinSplitPrice"), src.indexOf("function textOf"));
  const joinSplitPrice = eval("(" + body + ")");
  assert.strictEqual(joinSplitPrice("₹ 70 .80"), "₹ 70.80");
  assert.strictEqual(joinSplitPrice("₹ 1, 299"), "₹ 1,299");
  assert.deepStrictEqual(C.parseAmounts(joinSplitPrice("₹ 1,23, 456 .50")).map((a) => a.value), [123456.5]);
  assert.strictEqual(joinSplitPrice("Sizes 1, 299"), "Sizes 1, 299");
  assert.ok(src.includes("inline|inline-block|inline-flex|inline-grid|contents"));
});

test("a ticked opt-out is not a pre-selected add-on", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const fn = src.slice(src.indexOf("function preselectedFindings"), src.indexOf("function trickWordingFindings"));
  assert.ok(fn.includes("if (C.isOptOutLabel(label)) return;"));
  assert.ok(C.isOptOutLabel("Do not add Travel Insurance ₹199"));
});

// --- eighteenth code review (December 2026) ---------------------------------
test("a fee said to be free after a dash, in brackets or at 0% is not a disclosed charge", () => {
  for (const t of ["Delivery Fee — FREE", "Delivery Fee (FREE)", "Convenience fee: 0%", "0% convenience fee"]) {
    assert.strictEqual(C.disclosesCharges(t), false, t);
  }
  for (const t of ["Delivery Fee ₹40", "Delivery fee ₹40 · Free returns", "Delivery charges extra"]) {
    assert.strictEqual(C.disclosesCharges(t), true, t);
  }
});

test("detector hygiene from the eighteenth review is in place", () => {
  const read = (p) => require("fs").readFileSync(require("path").join(__dirname, "..", "extension", p), "utf8");
  const detect = read("src/detect.js");
  const trick = detect.slice(detect.indexOf("function trickWordingFindings"), detect.indexOf("// ---------------------------------------------------- confirm shaming"));
  // (round 19: the visibility check became controlShown(), and the de-duplication
  // is per kind of finding)
  assert.ok(trick.includes("controlShown(el)") && trick.includes('seen.has("dn:" + key)'));
  assert.ok(detect.includes("a.el.previousElementSibling"));
  assert.ok(detect.includes('tier: (size < 11 && ratio < 4.5) ? "corroborated" : "indicative"'));
  assert.ok(detect.includes("String(document.body.innerText || \"\")"));
  assert.ok(detect.includes("return cleanValue(nodes[nodes.length - 1]);"));
  assert.ok(read("src/content.js").includes("if (againCounts.get(id) !== 1) continue;"));
  assert.ok(read("src/journey.js").includes("!noiseBefore(a)"));
});

// --- nineteenth code review (December 2026) ---------------------------------
test("extension fee disclosure matches the server's", () => {
  for (const t of ["Inclusive of GST · Delivery Fee ₹40", "Delivery Fee (Free above ₹499)",
                   "Inclusive of all taxes + Delivery Fee ₹40"]) {
    assert.strictEqual(C.disclosesCharges(t), true, t);
  }
  for (const t of ["Delivery Fee: ₹40 FREE", "Delivery Fee — FREE", "Delivery Fee\nFREE"]) {
    assert.strictEqual(C.disclosesCharges(t), false, t);
  }
});

test("a free trial that turns into the plan is the plan", () => {
  assert.strictEqual(C.isUnpricedRecurringPlan("Start my 7-day free trial (auto-renews monthly)"), true);
  assert.strictEqual(C.isUnpricedRecurringPlan("Pro membership — first month free, billed monthly"), true);
  assert.strictEqual(C.isUnpricedRecurringPlan("Free monthly membership"), false);
});

test("booking references are redacted only when they are codes; PIN codes too", () => {
  assert.strictEqual(C.redact("Your PNR status"), "Your PNR status");
  assert.strictEqual(C.redact("Booking reference cannot be changed"), "Booking reference cannot be changed");
  assert.strictEqual(C.redact("Enter your Order ID number"), "Enter your Order ID number");
  assert.ok(!C.redact("PNR: AB12CD").includes("AB12CD"));
  assert.ok(!C.redact("pin code 452 001").includes("452"));
});

test("trick wording: an unticked box does not hide a ticked one; hidden inputs with a visible label count", () => {
  const src = require("fs").readFileSync(require("path").join(__dirname, "..", "extension", "src", "detect.js"), "utf8");
  const trick = src.slice(src.indexOf("function trickWordingFindings"), src.indexOf("// ---------------------------------------------------- confirm shaming"));
  assert.ok(trick.indexOf('seen.add("oo:" + key)') > trick.indexOf("isOptOutLabel(label)"));
  assert.ok(src.includes('label[for="${CSS.escape(el.id)}"]'));
});

if (failures) { console.log(`${failures} failed`); process.exit(1); }
console.log("all passed");
