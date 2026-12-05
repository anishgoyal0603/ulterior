/**
 * Ulterior extension -- toolbar popup.
 *
 * SECURITY: everything shown here came from a page the person visited, and a
 * page being flagged has a motive to put markup in its button labels. Every
 * value goes in through textContent or createElement; nothing here assigns
 * HTML strings. The popup runs with the extension's privileges, so an XSS
 * here would be worse than one on the shop's own page.
 *
 * NETWORK: sendReport() below is the only network call in the extension. It
 * runs only when the person has (1) switched reporting on, which asks the
 * browser for a separate permission, (2) pressed "Report this page", (3) read
 * the exact payload, and (4) pressed Send.
 */
(function () {
  "use strict";
  const C = globalThis.UlteriorCore;
  const ext = (globalThis.browser && globalThis.browser.runtime) ? globalThis.browser : globalThis.chrome;
  const $ = (id) => document.getElementById(id);
  const DEFAULTS = { overlay: true, history: true, priceCheck: true, report: false, community: false };
  const REPORT_PERMISSION = { origins: [C.REPORT_ORIGIN + "/*"] };
  const IS_FIREFOX = !!(globalThis.browser && globalThis.browser.runtime && globalThis.browser.runtime.getBrowserInfo);

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = String(text);
    return n;
  }

  let tabId = null;
  let current = null;
  let settings = Object.assign({}, DEFAULTS);

  async function resolveTab() {
    // ?tab=<id> lets the test suite open the popup for a specific tab.
    const q = new URLSearchParams(location.search).get("tab");
    if (q && /^\d+$/.test(q)) return { id: Number(q), url: "" };
    const [tab] = await ext.tabs.query({ active: true, currentWindow: true });
    return tab || null;
  }

  function renderFindings(findings) {
    const host = $("findings");
    host.replaceChildren();
    for (const f of findings) {
      const card = el("div", "f");
      const meta = el("div", "meta");
      meta.append(el("span", "code", f.code), el("span", "tier " + f.tier, f.tier),
                  el("span", "pname", C.PATTERN_NAMES[f.code] || ""));
      card.append(meta, el("p", "t", f.title), el("p", "d", f.detail || ""));
      host.append(card);
    }
  }

  function renderJourney(j) {
    const box = $("journey");
    if (!j) { box.hidden = true; return; }
    box.hidden = false;
    const kv = $("journey-kv");
    kv.replaceChildren();
    const rows = [
      ["You picked", `${j.start} at ${j.at}`],
      ["Taken from", j.source],
      [j.qty > 1 ? `Expected for ${j.qty}` : "Expected", j.expected],
      ["Total here", j.total],
    ];
    if (j.fees) rows.push(["Fees on this step", j.fees]);
    for (const [k, v] of rows) kv.append(el("dt", "", k), el("dd", "", v));
  }

  let period = 90;

  function historyText(h) {
    if (!h || h.count < 1) return "";
    if (h.count === 1) return `First time you've opened this product. Ulterior will remember today's ${h.current}.`;
    if (h.currentValue > h.lowestValue) return `You saw it for ${h.lowest} on ${h.lowestOn}. Seen ${h.count} times since ${h.since}.`;
    return `The lowest you've seen since ${h.since} (${h.count} visits; highest ${h.highest}).`;
  }

  /** The price check: verdict, chart with periods, the real-discount check,
   *  a plain list of the same prices, and the watch form. */
  function renderPrice(results) {
    const box = $("price");
    const pr = results.price;
    if (!pr) { box.hidden = true; return; }
    box.hidden = false;
    const v = $("verdict");
    v.textContent = pr.verdict.label;
    v.className = "verdict " + pr.verdict.kind;
    $("verdict-detail").textContent = `${C.formatINR(pr.current)} now. ${pr.verdict.detail}`;
    $("history-text").textContent = historyText(results.history);
    const disc = $("discount");
    disc.hidden = !pr.discount;
    if (pr.discount) { disc.textContent = pr.discount.text; disc.className = "disc " + pr.discount.kind; }
    const draw = () => globalThis.UlteriorChart.draw($("chart"), pr.series, { days: period, target: pr.target, tooltip: $("tip") });
    for (const b of $("periods").querySelectorAll("button")) {
      b.setAttribute("aria-pressed", String(Number(b.dataset.days) === period));
      b.onclick = () => { period = Number(b.dataset.days); renderPrice(results); };
    }
    draw();
    const list = $("pricelist");
    list.replaceChildren();
    for (const x of pr.series.slice().reverse().slice(0, 60)) {
      list.append(el("li", "", `${new Date(x.t).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" })}: ` +
        `${C.formatINR(x.p)} (${x.src === "community" ? "community" : "you"})`));
    }
    $("watch-form").hidden = !!pr.target;
    $("watching").hidden = !pr.target;
    if (pr.target) $("watching-text").textContent = `Watching - alert at ${C.formatINR(pr.target)} or less.`;
    // The typed target belongs to one product: on a single-page shop the
    // next product starts from its own suggestion, not the last one's number.
    else if (!$("target").value || $("target").dataset.key !== pr.key) {
      $("target").value = String(C.suggestTarget(pr.current));
      $("target").dataset.key = pr.key || "";
    }
    $("price-source").textContent = pr.community
      ? `Includes community prices from ${pr.community} day${pr.community === 1 ? "" : "s"}.`
      : "Prices you have seen, kept on this device.";
  }

  function renderCompare(results) {
    const box = $("compare");
    if (!results.productTitle) { box.hidden = true; return; }
    box.hidden = false;
    const ul = $("elsewhere");
    ul.replaceChildren();
    const seen = (results.history && results.history.elsewhere) || [];
    const here = results.history ? results.history.currentValue : null;
    for (const s of seen) {
      const li = el("li");
      const cheaper = here && s.priceValue < here ? " - cheaper" : "";
      li.append(el("span", "", `You saw it on ${s.site} (${s.on})`), el("b", "", s.price + cheaper));
      ul.append(li);
    }
    ul.hidden = seen.length === 0;
    const links = $("compare-links");
    links.replaceChildren();
    for (const l of C.compareLinks(results.productTitle, results.site)) {
      const a = el("a", "", l.name);
      a.href = l.url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      links.append(a);
    }
  }

  function renderNotes(notes) {
    const ul = $("notes");
    ul.replaceChildren();
    for (const n of notes || []) ul.append(el("li", n.kind === "ok" ? "ok" : "", n.text));
  }

  function renderCoverage() {
    const ul = $("coverage");
    ul.replaceChildren();
    for (const [code, level, what] of C.EXTENSION_COVERAGE) {
      const li = el("li");
      li.append(el("b", "", code), el("span", "lvl " + level, level), el("span", "", what));
      ul.append(li);
    }
  }

  function render(results) {
    current = results;
    // The popup re-renders whenever the page's results change. A report
    // preview the person is reading stays open; if what would be sent has
    // changed, the preview shows the new version (what is sent is always
    // what is shown).
    if (!$("report-preview").hidden) {
      if (!results || !(results.findings || []).length) {
        // Nothing left to report: the server refuses an empty report, so
        // the preview (and its Send button) goes away.
        $("report-preview").hidden = true;
      } else {
        const next = JSON.stringify(C.buildReportPayload(results), null, 2);
        // Only a change in WHAT would be reported counts; the capture time
        // moves on every scan and is not news.
        const withoutTime = (t) => String(t).replace(/"captured_at":\s*"[^"]*"/, "");
        if (withoutTime(next) !== withoutTime($("report-json").textContent)) {
          $("report-status").textContent = "The page changed, so this preview was updated.";
        }
        $("report-json").textContent = next;
      }
    }
    if (!results) {
      $("results").hidden = true;
      $("not-scanned").hidden = false;
      // The results were cleared (another page of an app, a new site): the
      // Scan button is usable again. It stayed disabled on "Scanning…".
      $("scan").disabled = false;
      $("scan").textContent = "Scan this page";
      return;
    }
    $("not-scanned").hidden = true;
    $("results").hidden = false;
    $("site").textContent = results.site || "";
    const n = results.findings.length;
    const summary = $("summary");
    summary.textContent = n === 0 ? "Nothing to flag on this page."
      : n === 1 ? "1 thing to check on this page" : `${n} things to check on this page`;
    summary.classList.toggle("clean", n === 0);
    renderFindings(results.findings);
    renderJourney(results.journey);
    renderPrice(results);
    renderCompare(results);
    renderNotes(results.notes);
    $("report").hidden = !(settings.report && n > 0);
    // Reporting switched off (or nothing to report) closes an open preview
    // too, rather than leaving a Send button that can do nothing.
    if ($("report").hidden) $("report-preview").hidden = true;
  }

  async function load() {
    const tab = await resolveTab();
    if (!tab) { render(null); return; }
    tabId = tab.id;
    try {
      if (tab.url) $("site").textContent = C.siteOf(new URL(tab.url).hostname);
    } catch (e) { /* browser's own page */ }
    if (tab.url && !/^https?:/.test(tab.url)) {
      $("not-scanned-text").textContent = "Ulterior only reads web pages.";
      $("scan").hidden = true;
    }
    const key = "tab:" + tabId;
    const got = await ext.storage.session.get(key);
    render(got[key] || null);
    ext.storage.onChanged.addListener((changes, area) => {
      if (area === "session" && changes[key]) render(changes[key].newValue || null);
    });
  }

  async function saveSettings() {
    await ext.storage.local.set({ settings });
  }

  async function loadSettings() {
    const got = await ext.storage.local.get("settings");
    settings = Object.assign({}, DEFAULTS, got.settings || {});
    // Reporting needs the browser permission too; if it was removed in the
    // browser's settings, the switch follows.
    // On Firefox each switch also needs its own data-collection grant
    // ("websiteContent" for reports, "browsingActivity" for community).
    const holds = async (data) => {
      const want = IS_FIREFOX ? Object.assign({ data_collection: data }, REPORT_PERMISSION) : REPORT_PERMISSION;
      try { return await ext.permissions.contains(want); } catch (e) { return false; }
    };
    if (settings.report) settings.report = await holds(["websiteContent"]);
    if (settings.community) settings.community = await holds(["browsingActivity"]);
    $("opt-overlay").checked = !!settings.overlay;
    $("opt-history").checked = !!settings.history;
    $("opt-pricecheck").checked = !!settings.priceCheck;
    $("opt-report").checked = !!settings.report;
    $("opt-community").checked = !!settings.community;
    $("opt-overlay").addEventListener("change", () => { settings.overlay = $("opt-overlay").checked; saveSettings(); });
    $("opt-history").addEventListener("change", () => { settings.history = $("opt-history").checked; saveSettings(); });
    $("opt-pricecheck").addEventListener("change", () => { settings.priceCheck = $("opt-pricecheck").checked; saveSettings(); });
    $("opt-report").addEventListener("change", () => toggleNetworked("report", $("opt-report"), ["websiteContent"]));
    $("opt-community").addEventListener("change", () => toggleNetworked("community", $("opt-community"), ["browsingActivity"]));
  }

  /**
   * Reporting and community prices are the two things that talk to the
   * Ulterior server. Each is off until switched on, and switching either on
   * asks the browser for permission to reach that one address. The
   * permission is given back when both are off again.
   */
  async function toggleNetworked(name, box, firefoxData) {
    if (box.checked) {
      const ask = IS_FIREFOX ? Object.assign({ data_collection: firefoxData }, REPORT_PERMISSION) : REPORT_PERMISSION;
      let granted = false;
      try { granted = await ext.permissions.request(ask); } catch (e) { granted = false; }
      box.checked = granted;
      settings[name] = granted;
    } else {
      settings[name] = false;
      // Firefox: give back this switch's own data-collection grant at once.
      if (IS_FIREFOX) {
        try { await ext.permissions.remove({ data_collection: firefoxData }); } catch (e) { /* not held */ }
      }
      if (!settings.report && !settings.community) {
        try { await ext.permissions.remove(REPORT_PERMISSION); } catch (e) { /* already gone */ }
      }
    }
    await saveSettings();
    if (current) render(current);
  }

  async function sendReport(payload) {
    const r = await fetch(C.REPORT_ORIGIN + C.REPORT_PATH, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      credentials: "omit",
    });
    if (!r.ok) throw new Error(`The server answered ${r.status}.`);
    return r.json();
  }

  $("scan").addEventListener("click", async () => {
    const btn = $("scan");
    btn.disabled = true;
    btn.textContent = "Scanning…";
    const r = await ext.runtime.sendMessage({ type: "SCAN_TAB", tabId });
    if (!r || !r.ok) {
      btn.disabled = false;
      btn.textContent = "Scan this page";
      $("not-scanned-text").textContent = "The browser did not allow a scan of this page.";
    }
  });

  $("rescan").addEventListener("click", () => {
    ext.tabs.sendMessage(tabId, { type: "RESCAN" }).catch(() => {});
  });

  async function copy(text, button, done) {
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = done;
    } catch (e) {
      button.textContent = "Copy failed";
    }
  }

  $("copy").addEventListener("click", () => {
    if (!current) return;
    copy(C.buildReport(current.site, current.findings, new Date(current.scannedAt || Date.now())), $("copy"), "Copied ✓");
  });

  $("diagnostics").addEventListener("click", () => {
    copy(C.buildDiagnostics(current), $("diagnostics"), "Diagnostics copied ✓");
  });

  $("report").addEventListener("click", () => {
    if (!current) return;
    $("report-json").textContent = JSON.stringify(C.buildReportPayload(current), null, 2);
    $("report-preview").hidden = false;
    $("report-status").textContent = "";
  });
  $("report-cancel").addEventListener("click", () => { $("report-preview").hidden = true; });
  $("report-send").addEventListener("click", async () => {
    if (!current || !settings.report || !(current.findings || []).length) return;
    const btn = $("report-send");
    btn.disabled = true;
    try {
      // Exactly what the person just read in the preview -- not a fresh
      // build from a page that may have changed since.
      let shown;
      try { shown = JSON.parse($("report-json").textContent); } catch (e) { shown = null; }
      if (!shown) throw new Error("the preview could not be read; open it again.");
      const r = await sendReport(shown);
      $("report-status").textContent = `Sent. Thank you - report #${Number(r.id)} will be reviewed by a person.`;
      $("report-preview").hidden = true;
    } catch (e) {
      $("report-status").textContent = `Not sent: ${e.message}`;
    } finally {
      btn.disabled = false;
    }
  });

  $("watch").addEventListener("click", async () => {
    const pr = current && current.price;
    const t = parseFloat($("target").value);
    if (!pr || !(t > 0)) return;
    await globalThis.UlteriorWatch.add({ key: pr.key, title: pr.title, url: pr.url, price: pr.current, target: t });
    pr.target = t;
    saveCurrent();
    renderPrice(current);
  });
  $("unwatch").addEventListener("click", async () => {
    const pr = current && current.price;
    if (!pr) return;
    await globalThis.UlteriorWatch.remove(pr.key);
    pr.target = null;
    saveCurrent();
    renderPrice(current);
  });
  // The tab's stored results carry the watch target too: without this the
  // popup, opened again on the same page, offered "Watch" for a product
  // already being watched.
  function saveCurrent() {
    if (tabId === null || !current) return;
    ext.storage.session.set({ ["tab:" + tabId]: current }).catch(() => {});
  }
  $("open-watchlist").addEventListener("click", () => {
    ext.tabs.create({ url: ext.runtime.getURL("watchlist.html") });
  });

  $("clear-history").addEventListener("click", async () => {
    await globalThis.UlteriorHistory.clearAll();
    $("clear-history").textContent = "Price history cleared";
    $("history-text").textContent = "";
    // The tab's stored results still carried the old readings, so the chart
    // came back when the popup was opened again. Drop your own readings from
    // them (community prices are not yours to clear). No rescan: that would
    // record this visit again straight after you cleared it.
    if (current) {
      current.history = null;
      const pr = current.price;
      if (pr && Array.isArray(pr.series)) {
        pr.series = pr.series.filter((x) => x && x.src && x.src !== "you");
        // The verdict and the discount check were worked out from the
        // readings just deleted ("Lowest price in 60 days" over an empty
        // chart). Work them out again from what is left -- community prices
        // and today's price, as the page itself does with no history.
        const basis = pr.series.length ? pr.series : [{ p: pr.current, t: Date.now(), src: "you" }];
        pr.verdict = C.dealVerdict(pr.current, basis);
        pr.discount = C.discountCheck(pr.mrp, pr.current, basis);
      }
      saveCurrent();
      render(current);                  // price, comparison and the rest
    }
    // The corner panel on the page shows the same readings: redraw it there
    // too, without recording this visit again.
    if (tabId !== null) ext.tabs.sendMessage(tabId, { type: "HISTORY_CLEARED" }).catch(() => {});
  });

  renderCoverage();
  loadSettings().then(load);
})();
