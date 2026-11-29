/**
 * Ulterior extension -- your watchlist and target prices.
 *
 * You add a product and the price you would pay. When you next open it, or
 * (if you switched community prices on) when someone else's browser sees it
 * at or under your target, Ulterior shows a notification.
 *
 * Kept in storage.local on your device: for each watched product, the
 * product id, the name and link YOU chose to watch (link without its query
 * string, except a product-id parameter such as ?pid= or ?product_id= that
 * the shop needs to open the product -- see C.cleanProductUrl), your target,
 * and the prices seen. Up to 100 products. Removing a
 * product removes all of it.
 */
(function (root) {
  "use strict";
  const C = root.UlteriorCore;
  const ext = (root.browser && root.browser.runtime) ? root.browser : root.chrome;
  const INDEX = "watch_index";
  const MAX = 100;
  const slot = (key) => "watch:" + key;

  /** Change a product index (ph_index / watch_index) through the
   *  background, which applies one change at a time. Two tabs updating the
   *  index together used to read the same list and each write its own copy,
   *  so one product dropped out of the index while its record stayed on disk
   *  -- past "Clear price history" and past the size cap. */
  async function updateIndex(name, add, remove, max) {
    if (root.UlteriorIndexUpdate) return root.UlteriorIndexUpdate(name, add, remove, max);
    try {
      const r = await ext.runtime.sendMessage({ type: "INDEX_UPDATE", name, add, remove: remove || [], max });
      if (r && Array.isArray(r.index)) return r;
    } catch (e) { /* no background (tests): fall through */ }
    const got = await ext.storage.local.get(name);
    let index = (got[name] || []).filter((k) => k !== add && !(remove || []).includes(k));
    if (add) index.push(add);
    let evicted = [];
    if (max && index.length > max) { evicted = index.slice(0, index.length - max); index = index.slice(-max); }
    await ext.storage.local.set({ [name]: index });
    return { index, evicted };
  }

  async function get(key) {
    const r = await ext.storage.local.get(slot(key));
    return r[slot(key)] || null;
  }

  async function list() {
    const idx = (await ext.storage.local.get(INDEX))[INDEX] || [];
    if (!idx.length) return [];
    const got = await ext.storage.local.get(idx.map(slot));
    return idx.map((k) => got[slot(k)]).filter(Boolean);
  }

  async function add(item) {
    if (!item || !item.key || !(item.target > 0)) throw new Error("A product and a target price are needed.");
    const url = C.cleanProductUrl(item.url || "");
    const now = Date.now();
    const old = await get(item.key);
    const entry = Object.assign({}, old || {}, {
      key: item.key, site: item.site || item.key.split(":")[0],
      title: C.clip(C.redact(item.title || item.key), 100), url,
      target: Math.round(item.target * 100) / 100,
      addedAt: old ? old.addedAt : now,
      lastPrice: item.price || (old && old.lastPrice) || null, lastSeen: now,
      startPrice: old ? old.startPrice : (item.price || null),
      alertedPrice: null,
    });
    await ext.storage.local.set({ [slot(item.key)]: entry });
    const { evicted } = await updateIndex(INDEX, item.key, [], MAX);
    if (evicted.length) await ext.storage.local.remove(evicted.map(slot));
    return entry;
  }

  async function remove(key) {
    await ext.storage.local.remove(slot(key));
    await updateIndex(INDEX, null, [key], 0);
  }

  /**
   * A price for a watched product was seen (by you, or by the community
   * check). Returns {item, hit}: hit is true when it is at or under your
   * target and lower than the last price you were alerted about -- so one
   * drop gives one notification, and a further drop gives another.
   */
  async function seen(key, price, source) {
    const item = await get(key);
    if (!item || !(price > 0)) return { item: null, hit: false };
    item.lastPrice = price;
    item.lastSeen = Date.now();
    item.lastSource = source || "you";
    const hit = price <= item.target && (item.alertedPrice === null || item.alertedPrice === undefined || price < item.alertedPrice);
    if (hit) item.alertedPrice = price;
    if (price > item.target) item.alertedPrice = null;   // back above target: the next drop alerts again
    await ext.storage.local.set({ [slot(key)]: item });
    return { item, hit };
  }

  root.UlteriorWatch = { get, list, add, remove, seen, MAX };
})(globalThis);
