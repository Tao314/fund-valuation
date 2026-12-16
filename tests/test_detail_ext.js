// Detail-page ext row (item 9, 2026-12-04; anchoring moved to the
// backend 2026-12-16). The detail page renders the same pre/post
// estimate row as the card, displaying the backend-anchored
// est_nav_ext as-is (no frontend re-anchoring).
// Run: node tests/test_detail_ext.js
"use strict";
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

// --- static guards: wiring -----------------------------------------------
assert(html.includes("const extHtml = detailExtRow(d);"),
  "renderDetail must build the detail ext row");
assert(html.includes("+ extHtml;"),
  "renderDetail must append the ext row to detail-top");
assert(html.includes(".dt-top .dt-ext { grid-column: 1 / -1;"),
  "detail ext row must span the dt-top grid");
assert(html.includes("function extLabel()"), "extLabel missing");
assert(html.includes("function detailExtRow(d)"), "detailExtRow missing");
assert(html.includes('<b>${f.est_nav_ext ?? "-"}</b>'),
  "card extRow must show backend est_nav_ext as-is");
assert(html.includes('<b>${d.est_nav_ext ?? "-"}</b>'),
  "detail ext row must show backend est_nav_ext as-is");
for (const gone of ["estNavFromPrev", "estNavLive", "function extNav("]) {
  assert(!html.includes(gone), gone + " must be gone (backend anchors now)");
}
assert(html.includes("const dayChg = d.no_stock_holdings ?"),
  "detail main row must keep the no_stock_holdings guard");

// --- extract the session + estimate helpers ------------------------------
const s1 = html.indexOf("const ET_FMT");
const e1 = html.indexOf("function showView(name)");
const s2 = html.indexOf("function fmtPct(v)");
const e2 = html.indexOf("// Intraday estimate sparkline");
assert(s1 >= 0 && e1 > s1 && s2 >= 0 && e2 > s2, "helpers blocks not found");
const block = html.slice(s1, e1) + "\n" + html.slice(s2, e2);
for (const fn of ["function extLabel(", "function detailExtRow(", "function extRow("]) {
  assert(block.includes(fn), fn + " missing from block");
}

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

// Backend-anchored payload (narrow window): est_nav 1.02, ext 1.0251.
function qdiiFund(o) {
  return Object.assign({
    fund_code: "017437", fund_name: "QDII-Test", is_qdii: true, is_mrf: false,
    prev_nav_date: "2026-12-04", prev_dwjz: 1.0, prev_jzzzl: 0.5,
    nav_date: "2026-12-07", dwjz: 1.02, jzzzl: 2.0,
    est_change_pct: 2.0, est_nav: 1.02,
    est_change_pct_ext: 0.5, est_nav_ext: 1.0251,
  }, o);
}

const pre = ctxAt(PRE);
const cardPre = ev(pre, "extRow(" + JSON.stringify(qdiiFund()) + ")");
const dtPre = ev(pre, "detailExtRow(" + JSON.stringify(qdiiFund()) + ")");
assert.ok(dtPre.includes("<b>1.0251</b>"), "detail ext row must show backend est_nav_ext as-is");
assert.ok(dtPre.includes("盘前估值"), "pre-market detail ext row must be labeled 盘前估值");
assert.ok(dtPre.includes("+0.50%"), "detail ext row must show the ext change");
assert.ok(dtPre.includes("dt-ext"), "detail ext row must use the dt-ext class");
assert.ok(cardPre.includes("<b>1.0251</b>") && cardPre.includes("盘前估值"),
  "card ext row must match the detail row");
// Post-market label.
const post = ctxAt(POST);
assert.strictEqual(ev(post, "marketSession(\"us\", new Date())"), "post", "Tue 08:00 Beijing must be US post-market");
assert.ok(ev(post, "detailExtRow(" + JSON.stringify(qdiiFund()) + ")").includes("盘后估值"),
  "post-market detail ext row must be labeled 盘后估值");
// No ext data -> no row, on either surface.
assert.strictEqual(
  ev(pre, "detailExtRow(" + JSON.stringify(qdiiFund({ est_change_pct_ext: null })) + ")"),
  "", "no ext data must render no detail ext row");
assert.strictEqual(
  ev(pre, "extRow(" + JSON.stringify(qdiiFund({ est_change_pct_ext: null, fund_code: "X2" })) + ")"),
  "", "no ext data must render no card ext row");

console.log("test_detail_ext: all detail ext-row cases pass");
