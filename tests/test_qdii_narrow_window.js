// QDII narrow window (item 8, 2026-12-04).
// On the evening a QDII NAV publishes, while the US is still in
// pre-market, regular change is still yesterday's US session move --
// already inside the just-published NAV. Two double-counts:
//  1. published + live card used backend est_nav (latest NAV + that move);
//     now estNavLive() re-anchors on prev NAV, like published&&!live.
//  2. unpublished T-1 fund: backend est_nav_ext anchors the pre/post move
//     on the stale NAV, one session behind; now it anchors on the main
//     estimate, which already targets that session's NAV.
// Run: node tests/test_qdii_narrow_window.js
"use strict";
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

// --- static guards: wiring -----------------------------------------------
// Published (live) branch must route through estNavLive, not backend est_nav.
assert(html.includes("${estNavLive(f, published, st)}"),
  "published branch must use estNavLive(f, published, st)");
// Published&&!live branch keeps estNavFromPrev.
assert(html.includes("${estNavFromPrev(f)}</b> ${fmtPct(f.est_change_pct)}"),
  "published&&!live branch must keep estNavFromPrev");
// Only the unpublished branch still uses backend est_nav for the main row.
assert.strictEqual(
  (html.match(/<b>\$\{f\.est_nav \?\? "-"\}<\/b> \$\{fmtPct\(f\.est_change_pct\)\}/g) || []).length,
  1, "only the unpublished branch may use backend est_nav for the main row");
// All three extRow call sites pass the real published/live flags.
assert.strictEqual((html.match(/\$\{extRow\(f, published, live\)\}/g) || []).length, 3,
  "all three extRow call sites must pass (f, published, live)");
assert(!html.includes("extRow(f, true)") && !html.includes("extRow(f, false)"),
  "no stale extRow(f, true/false) call sites");

// --- extract the session + estimate helpers ------------------------------
// Two slices only (both pure function/const declarations, no top-level DOM
// wiring): ET/session helpers, then the card estimate helpers.
const s1 = html.indexOf("const ET_FMT");
const e1 = html.indexOf("function showView(name)");
const s2 = html.indexOf("function fmtPct(v)");
const e2 = html.indexOf("// Intraday estimate sparkline");
assert(s1 >= 0 && e1 > s1 && s2 >= 0 && e2 > s2, "helpers blocks not found");
const block = html.slice(s1, e1) + "\n" + html.slice(s2, e2);
assert(block.includes("function estNavLive("), "estNavLive missing from block");
assert(block.includes("function estNavExtUnpublished("), "estNavExtUnpublished missing from block");

// --- run the block at a frozen instant ------------------------------------
// Frozen instants are absolute UTC ms; US sessions come from Intl ET parts
// (TZ-independent) and the fund holds US stocks only, so the host TZ does
// not matter. Tue 2026-12-08 21:00 Beijing = 08:00 EST (pre-market);
// 23:00 Beijing = 10:00 EST (regular session).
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

// US-only QDII fund; holdings drive fundMarketStatus. Numbers: Friday NAV
// 1.0000, Monday NAV 1.0200 (+2.00%, published Tue evening); in pre-market
// regular change is still Monday's +2.00%, so backend est_nav 1.0404
// (= 1.02 * 1.02) double-counts; pre-market ext +0.50% gives 1.0251.
function qdiiFund(o) {
  return Object.assign({
    fund_code: "017437", fund_name: "QDII-Test", is_qdii: true, is_mrf: false,
    holdings: [{ code: "AAPL", name: "Apple", weight: 60 }],
    us_holiday: false, cn_closed: false, cn_preopen: false,
    prev_nav_date: "2026-12-04", prev_dwjz: 1.0, prev_jzzzl: 0.5,
    nav_date: "2026-12-07", dwjz: 1.02, jzzzl: 2.0,
    est_change_pct: 2.0, est_nav: 1.0404,
    est_change_pct_ext: 0.5, est_nav_ext: 1.0251,
  }, o);
}
// Same numbers, NAV not yet published: dwjz is Friday's 1.0000, est_nav
// 1.0200 is the Monday NAV estimate, backend est_nav_ext 1.0050 anchors
// the pre-market move on the stale Friday NAV.
const unpub = qdiiFund({
  nav_date: "2026-12-04", dwjz: 1.0, jzzzl: 0.5,
  prev_nav_date: "2026-12-03", prev_dwjz: 0.99, prev_jzzzl: 0.4,
  est_nav: 1.02, est_nav_ext: 1.0051,
});

const pre = ctxAt(PRE);
const stPre = ev(pre, "fundMarketStatus(" + JSON.stringify(qdiiFund()) + ", new Date())");
// Premise: US pre-market counts as live -- that is why the card took the
// published branch at all.
assert.strictEqual(stPre.session, "pre", "Tue 21:00 Beijing must be US pre-market");
assert.ok(!["closed", "preopen", "lunch"].includes(stPre.session), "pre must count as live");

// 1. Published + pre: main row re-anchors on prev NAV (1.0000 * 1.02),
//    NOT the backend double-counted 1.0404. % stays the published day's
//    move (+2.00% == jzzzl for a pure-US fund).
assert.strictEqual(
  ev(pre, "estNavLive(" + JSON.stringify(qdiiFund()) + ", true, " + JSON.stringify(stPre) + ")"),
  "1.0200", "published+pre main estimate must not double-count");
// Ext row, published + live: backend anchor is already right (1.02 * 1.005).
const extPub = ev(pre, "extRow(" + JSON.stringify(qdiiFund()) + ", true, true)");
assert.ok(extPub.includes("<b>1.0251</b>"), "published+live ext row keeps backend est_nav_ext");
assert.ok(extPub.includes("盘前估值"), "pre-market ext row must be labeled 盘前估值");

// 2. Unpublished QDII + pre: backend ext 1.0051 is one session behind;
//    anchor on the main estimate instead (1.0200 * 1.005 = 1.0251).
const extUnpub = ev(pre, "extRow(" + JSON.stringify(unpub) + ", false, true)");
assert.ok(extUnpub.includes("<b>1.0251</b>"), "unpublished QDII ext row must anchor on the main estimate");
assert.ok(!extUnpub.includes("1.0051"), "unpublished QDII ext row must not use the stale-NAV backend value");
// MRF (T+1 publisher) takes the same path.
const mrf = Object.assign({}, unpub, { is_qdii: false, is_mrf: true });
assert.ok(ev(pre, "extRow(" + JSON.stringify(mrf) + ", false, true)").includes("<b>1.0251</b>"),
  "unpublished MRF ext row must anchor on the main estimate");
// Same-day publisher: dwjz already covers the session, backend unchanged.
const dom = Object.assign({}, unpub, { is_qdii: false, is_mrf: false });
assert.ok(ev(pre, "extRow(" + JSON.stringify(dom) + ", false, true)").includes("<b>1.0051</b>"),
  "unpublished same-day fund ext row must keep backend est_nav_ext");
// Published + closed keeps the existing prev-NAV ext anchor (1.0000 * 1.005).
assert.ok(ev(pre, "extRow(" + JSON.stringify(qdiiFund()) + ", true, false)").includes("<b>1.0050</b>"),
  "published+closed ext row must keep estNavExtFromPrev");

// Controls: published + regular session keeps backend est_nav (today's move).
const trade = ctxAt(TRADE);
const stTrade = ev(trade, "fundMarketStatus(" + JSON.stringify(qdiiFund()) + ", new Date())");
assert.strictEqual(stTrade.session, "trading", "Tue 23:00 Beijing must be US regular session");
const liveFund = qdiiFund({ est_change_pct: 1.0, est_nav: 1.0302 });
assert.strictEqual(
  ev(trade, "estNavLive(" + JSON.stringify(liveFund) + ", true, " + JSON.stringify(stTrade) + ")"),
  1.0302, "published+trading must keep backend est_nav (today's move)");
// Unpublished + trading is untouched too (main row still backend est_nav);
// -- covered by the static guard above (only one raw est_nav use).

// Fallbacks: no prev NAV -> backend est_nav (no crash); no main estimate
// -> backend est_nav_ext.
assert.strictEqual(
  ev(pre, "estNavLive(" + JSON.stringify(qdiiFund({ prev_dwjz: null })) + ", true, " + JSON.stringify(stPre) + ")"),
  1.0404, "no prev NAV must fall back to backend est_nav");
const noEst = Object.assign({}, unpub, { est_nav: null });
assert.ok(ev(pre, "extRow(" + JSON.stringify(noEst) + ", false, true)").includes("<b>1.0051</b>"),
  "no main estimate must fall back to backend est_nav_ext");
// No ext data -> no row at all.
assert.strictEqual(
  ev(pre, "extRow(" + JSON.stringify(qdiiFund({ est_change_pct_ext: null })) + ", true, true)"),
  "", "no ext data must render no ext row");

console.log("test_qdii_narrow_window: all narrow-window cases pass");
