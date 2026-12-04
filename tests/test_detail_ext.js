// Detail-page ext row (item 9, 2026-12-04).
// The detail page's "当日涨幅" in US pre/post is only the main estimate
// (the previous regular session's move); the card shows the pre/post
// estimate as a separate row. The detail page now renders the same row:
//  1. detailExtRow shares extLabel/extNav with the card extRow, so the
//     label and the item-8 narrow-window anchor are identical.
//  2. renderDetail appends the row (published/live derived without
//     holdings: ext != null already implies US holdings with ext data).
//  3. No ext data renders no row, on either surface.
// Run: node tests/test_detail_ext.js
"use strict";
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

// --- static guards: wiring -----------------------------------------------
// renderDetail computes published/live like the card and appends the row.
assert(html.includes("const published = !!d.nav_date && d.nav_date >= expectedNavDate(d);"),
  "renderDetail must compute published like the card");
assert(html.includes("const live = marketSession(\"us\", new Date()) !== \"closed\";"),
  "renderDetail must derive live from the US session");
assert(html.includes("const extHtml = detailExtRow(d, published, live);"),
  "renderDetail must build the detail ext row");
assert(html.includes("+ extHtml;"),
  "renderDetail must append the ext row to detail-top");
// The row is a full-width dt-ext row under the three stats.
assert(html.includes(".dt-top .dt-ext { grid-column: 1 / -1;"),
  "detail ext row must span the dt-top grid");
// Card extRow and detail row share one label + anchor.
assert(html.includes("function extLabel()"), "extLabel missing");
assert(html.includes("function extNav(f, published, live)"), "extNav missing");
assert(html.includes("function detailExtRow(d, published, live)"), "detailExtRow missing");
assert(html.includes("<b>${extNav(f, published, live)}</b>"),
  "card extRow must route through extNav");
assert(html.includes("<b>${extNav(d, published, live)}</b>"),
  "detail ext row must route through extNav");
// The no-stock guard on the main row stays as the fallback.
assert(html.includes("const dayChg = d.no_stock_holdings ?"),
  "detail main row must keep the no_stock_holdings guard");

// --- extract the session + estimate helpers ------------------------------
const s1 = html.indexOf("const ET_FMT");
const e1 = html.indexOf("function showView(name)");
const s2 = html.indexOf("function fmtPct(v)");
const e2 = html.indexOf("// Intraday estimate sparkline");
assert(s1 >= 0 && e1 > s1 && s2 >= 0 && e2 > s2, "helpers blocks not found");
const block = html.slice(s1, e1) + "\n" + html.slice(s2, e2);
for (const fn of ["function extLabel(", "function extNav(", "function detailExtRow(", "function extRow("]) {
  assert(block.includes(fn), fn + " missing from block");
}

// --- run the block at frozen instants (same as item 8) --------------------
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
const PRE = Date.UTC(2026, 11, 8, 13, 0, 0);   // Tue 21:00 Beijing, ET 08:00 (pre)
const POST = Date.UTC(2026, 11, 8, 0, 0, 0);   // Tue 08:00 Beijing, ET 19:00 Mon (post)

function qdiiFund(o) {
  return Object.assign({
    fund_code: "017437", fund_name: "QDII-Test", is_qdii: true, is_mrf: false,
    prev_nav_date: "2026-12-04", prev_dwjz: 1.0, prev_jzzzl: 0.5,
    nav_date: "2026-12-07", dwjz: 1.02, jzzzl: 2.0,
    est_change_pct: 2.0, est_nav: 1.0404,
    est_change_pct_ext: 0.5, est_nav_ext: 1.0251,
  }, o);
}

const pre = ctxAt(PRE);
// 1. Published + pre: detail row matches the card row (same label, NAV, %).
const cardPre = ev(pre, "extRow(" + JSON.stringify(qdiiFund()) + ", true, true)");
const dtPre = ev(pre, "detailExtRow(" + JSON.stringify(qdiiFund()) + ", true, true)");
assert.ok(dtPre.includes("<b>1.0251</b>"), "detail ext row must show backend est_nav_ext when published+live");
assert.ok(dtPre.includes("盘前估值"), "pre-market detail ext row must be labeled 盘前估值");
assert.ok(dtPre.includes("+0.50%"), "detail ext row must show the ext change");
assert.ok(dtPre.includes("dt-ext"), "detail ext row must use the dt-ext class");
assert.ok(cardPre.includes("<b>1.0251</b>") && cardPre.includes("盘前估值"),
  "card ext row premise: published+live keeps backend anchor");
// 2. Post-market label.
const post = ctxAt(POST);
assert.strictEqual(ev(post, "marketSession(\"us\", new Date())"), "post", "Tue 08:00 Beijing must be US post-market");
assert.ok(ev(post, "detailExtRow(" + JSON.stringify(qdiiFund()) + ", true, true)").includes("盘后估值"),
  "post-market detail ext row must be labeled 盘后估值");
// 3. Unpublished QDII: same anchor as the card (main estimate, 1.0200 * 1.005).
const unpub = qdiiFund({
  nav_date: "2026-12-04", dwjz: 1.0, jzzzl: 0.5,
  prev_nav_date: "2026-12-03", prev_dwjz: 0.99, prev_jzzzl: 0.4,
  est_nav: 1.02, est_nav_ext: 1.0051,
});
assert.ok(ev(pre, "detailExtRow(" + JSON.stringify(unpub) + ", false, true)").includes("<b>1.0251</b>"),
  "unpublished QDII detail ext row must anchor on the main estimate");
assert.ok(ev(pre, "extRow(" + JSON.stringify(unpub) + ", false, true)").includes("<b>1.0251</b>"),
  "card premise: unpublished QDII anchors on the main estimate");
// 4. No ext data -> no row, on either surface.
assert.strictEqual(
  ev(pre, "detailExtRow(" + JSON.stringify(qdiiFund({ est_change_pct_ext: null })) + ", true, true)"),
  "", "no ext data must render no detail ext row");
assert.strictEqual(
  ev(pre, "extRow(" + JSON.stringify(qdiiFund({ est_change_pct_ext: null })) + ", true, true)"),
  "", "no ext data must render no card ext row");

console.log("test_detail_ext: all detail ext-row cases pass");
