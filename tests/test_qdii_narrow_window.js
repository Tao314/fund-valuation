// QDII narrow window (item 8, 2026-12-04; anchoring moved to the
// backend 2026-12-16). On the evening a QDII NAV publishes, while the
// US is still in pre-market, regular change is still yesterday's US
// session move -- already inside the just-published NAV. The backend
// (_anchored_est_navs, tests/test_qdii_anchor_backend.py) now anchors
// est_nav/est_nav_ext once for card + detail + holdings; the frontend
// must display them as-is and never re-anchor (that would double-anchor
// now that the values arrive anchored).
// Run: node tests/test_qdii_narrow_window.js
"use strict";
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

// --- static guards: no frontend re-anchoring ------------------------------
for (const gone of ["estNavFromPrev", "estNavLive", "estNavExtFromPrev",
                    "estNavExtUnpublished", "function extNav("]) {
  assert(!html.includes(gone), gone + " must be gone (backend anchors now)");
}
// All three card branches show backend est_nav directly.
assert.strictEqual(
  (html.match(/<b>\$\{f\.est_nav \?\? "-"\}<\/b> \$\{fmtPct\(f\.est_change_pct\)\}/g) || []).length,
  3, "all three card branches must show backend est_nav as-is");
// extRow takes no published/live flags anymore.
assert.strictEqual((html.match(/\$\{extRow\(f\)\}/g) || []).length, 3,
  "all three extRow call sites must be extRow(f)");

// --- extract the session + estimate helpers ------------------------------
const s1 = html.indexOf("const ET_FMT");
const e1 = html.indexOf("function showView(name)");
const s2 = html.indexOf("function fmtPct(v)");
const e2 = html.indexOf("// Intraday estimate sparkline");
assert(s1 >= 0 && e1 > s1 && s2 >= 0 && e2 > s2, "helpers blocks not found");
const block = html.slice(s1, e1) + "\n" + html.slice(s2, e2);
assert(block.includes("function extRow("), "extRow missing from block");

const RealDate = Date;
function ctxAt(utcMs) {
  const frozen = new RealDate(utcMs);
  function FakeDate(...args) {
    return args.length === 0 ? new RealDate(frozen.getTime()) : new RealDate(...args);
  }
  FakeDate.now = () => frozen.getTime();
  FakeDate.parse = RealDate.parse;
  FakeDate.UTC = RealDate.UTC;
  const sandbox = { Date: FakeDate, console };
  vm.createContext(sandbox);
  vm.runInContext(block, sandbox);
  return sandbox;
}
function ev(ctx, expr) {
  vm.runInContext("globalThis.__r = (" + expr + ");", ctx);
  return ctx.__r;
}
const PRE = Date.UTC(2026, 11, 8, 13, 0, 0);   // Tue 21:00 Beijing, ET 08:00
const TRADE = Date.UTC(2026, 11, 8, 15, 0, 0); // Tue 23:00 Beijing, ET 10:00

// Backend payload in the narrow window: est_nav already re-anchored on
// prev NAV (1.0000 * 1.02 = 1.02, not the double-counted 1.0404),
// est_nav_ext on the published NAV (1.02 * 1.005 = 1.0251).
function qdiiFund(o) {
  return Object.assign({
    fund_code: "017437", fund_name: "QDII-Test", is_qdii: true, is_mrf: false,
    holdings: [{ code: "AAPL", name: "Apple", weight: 60 }],
    us_holiday: false, cn_closed: false, cn_preopen: false,
    prev_nav_date: "2026-12-04", prev_dwjz: 1.0, prev_jzzzl: 0.5,
    nav_date: "2026-12-07", dwjz: 1.02, jzzzl: 2.0,
    est_change_pct: 2.0, est_nav: 1.02,
    est_change_pct_ext: 0.5, est_nav_ext: 1.0251,
  }, o);
}

const pre = ctxAt(PRE);
const stPre = ev(pre, "fundMarketStatus(" + JSON.stringify(qdiiFund()) + ", new Date())");
assert.strictEqual(stPre.session, "pre", "Tue 21:00 Beijing must be US pre-market");
assert.ok(!["closed", "preopen", "lunch"].includes(stPre.session), "pre must count as live");

// Ext row displays the backend-anchored value unchanged, labeled 盘前估值.
const extPre = ev(pre, "extRow(" + JSON.stringify(qdiiFund()) + ")");
assert.ok(extPre.includes("<b>1.0251</b>"), "ext row must show backend est_nav_ext as-is");
assert.ok(extPre.includes("盘前估值"), "pre-market ext row must be labeled 盘前估值");

// Regular session premise (backend keeps latest-NAV anchor then).
const trade = ctxAt(TRADE);
const stTrade = ev(trade, "fundMarketStatus(" + JSON.stringify(qdiiFund()) + ", new Date())");
assert.strictEqual(stTrade.session, "trading", "Tue 23:00 Beijing must be US regular session");

// No ext data -> no row.
assert.strictEqual(
  ev(pre, "extRow(" + JSON.stringify(qdiiFund({ est_change_pct_ext: null, fund_code: "X1" })) + ")"),
  "", "no ext data must render no ext row");

console.log("test_qdii_narrow_window: frontend displays backend-anchored values");
