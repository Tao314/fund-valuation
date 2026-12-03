// Holdings summary card display (2026-12-03):
// - total card: two columns kept; "N只 · X涨Y跌[Z平]" in the 总资产
//   label row (label left, count right), amount below; P&L % after the
//   money (no parens, signed, fund-card format); bottom grid gone.
// - per-category detail blocks inside the total card: one two-column
//   block per category (name + MV left, P&L + % right), no count split.
// - per-category headers: count sits with the 市值 label in .gt-sum.
// - 390px: label row, top row, category blocks and group-sum items
//   must fit the 342px card inner width (390 - 12 page - 12 card
//   padding, both sides).
// Run: node tests/test_holdings_summary_display.js
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

// -- old bottom grid is gone; count line is in -------------------------
assert(!html.includes("hold-sum-grid"), "hold-sum-grid must be gone");
assert(!html.includes('id="hold-sum-cost"'), "hold-sum-cost must be gone");
assert(!html.includes('id="hold-sum-rate"'), "hold-sum-rate must be gone");
assert(html.includes('id="hold-sum-count"'), "hold-sum-count line missing");
assert(html.includes('id="hold-sum-total"'), "hold-sum-total missing");
// count must sit in the 总资产 label row, not under the amount
assert(html.includes('<div class="hold-sum-label-row"><div class="hold-sum-label">总资产</div><div class="hold-sum-count" id="hold-sum-count">'),
  "count must be in the 总资产 label row");
assert(!html.includes('<div class="hold-sum-total" id="hold-sum-total">--</div><div class="hold-sum-count"'),
  "count must not sit under the amount");
assert(html.includes('id="hold-sum-cats"'), "hold-sum-cats container missing");

// -- CSS ----------------------------------------------------------------
const countCss = html.match(/\.hold-sum-count \{[^}]*\}/);
assert(countCss, ".hold-sum-count CSS missing");
assert(countCss[0].includes("font-size: 12px"), "count line must be 12px");
const labelRowCss = html.match(/\.hold-sum-label-row \{[^}]*\}/);
assert(labelRowCss, ".hold-sum-label-row CSS missing");
for (const rule of ["display: flex", "justify-content: space-between"]) {
  assert(labelRowCss[0].includes(rule), `.hold-sum-label-row CSS missing ${rule}`);
}
const catsCss = html.match(/\.hold-sum-cats \{[^}]*\}/);
assert(catsCss && catsCss[0].includes("border-top:"), ".hold-sum-cats must have a divider border-top");
const gtSumCss = html.match(/\.gt-sum \{[^}]*\}/);
assert(gtSumCss, ".gt-sum CSS missing");
for (const rule of ["display: flex", "flex-wrap: wrap", "font-size: 12px"]) {
  assert(gtSumCss[0].includes(rule), `.gt-sum CSS missing ${rule}`);
}
const topCss = html.match(/\.hold-sum-top \{[^}]*\}/);
assert(topCss && topCss[0].includes("flex-wrap: wrap"),
  ".hold-sum-top must wrap on overflow");

// -- helpers ------------------------------------------------------------
// same formatters as the page (copied verbatim from index.html)
function fmtYuan(v) { if (v == null) return "--"; return "¥" + Number(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function fmtYuanSigned(v) { if (v == null) return "--"; const s = (v > 0 ? "+" : v < 0 ? "-" : "") + "¥" + Math.abs(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); return `<span class="${v > 0 ? "up" : v < 0 ? "down" : "flat"}">${s}</span>`; }
function fmtPctPlain(v) { if (v == null) return "--"; const s = (v > 0 ? "+" : "") + v.toFixed(2) + "%"; return `<span class="${v > 0 ? "up" : v < 0 ? "down" : "flat"}">${s}</span>`; }
const esc = (x) => String(x);

const start = html.indexOf("function holdCountHtml");
const end = html.indexOf("function renderHoldings(data)");
assert(start >= 0 && end > start, "holdings count helpers not found");
const sandbox = { fmtYuan, fmtYuanSigned, fmtPctPlain, esc };
vm.createContext(sandbox);
vm.runInContext(html.slice(start, end), sandbox);
const { holdCountHtml, holdGroupSumHtml, holdSumCatsHtml } = sandbox;

assert.strictEqual(holdCountHtml(9, 2, 5, 2),
  `<span>9只</span> · <span class="up">2涨</span><span class="down">5跌</span><span class="flat">2平</span>`);
assert.strictEqual(holdCountHtml(9, 5, 4, 0),
  `<span>9只</span> · <span class="up">5涨</span><span class="down">4跌</span>`);
assert.strictEqual(holdCountHtml(3, 0, 0, 3), `<span>3只</span>`);
assert.strictEqual(holdCountHtml(0, 0, 0, 0), "");

const gsA = { fund_count: 3, up_count: 1, down_count: 2, flat_count: 0, market_value: 107000, profit: -28000, profit_rate: -20.74, day_profit: -150, day_profit_rate: -0.14 };
assert.strictEqual(holdGroupSumHtml(gsA),
  `<div class="gt-sum"><span class="gt-sum-item">市值 <b>¥107,000.00</b></span>` +
  `<span class="gt-sum-item"><span>3只</span> · <span class="up">1涨</span><span class="down">2跌</span></span>` +
  `<span class="gt-sum-item">浮动盈亏 <b><span class="down">-¥28,000.00</span> <span class="down">-20.74%</span></b></span>` +
  `<span class="gt-sum-item">当日盈亏 <b><span class="down">-¥150.00</span> <span class="down">-0.14%</span></b></span></div>`);
// no valued fund: only the count shows (pending-only group still counts)
assert.strictEqual(holdGroupSumHtml({ fund_count: 2, up_count: 0, down_count: 0, flat_count: 2, market_value: null }),
  `<div class="gt-sum"><span class="gt-sum-item"><span>2只</span></span></div>`);
assert.strictEqual(holdGroupSumHtml(null), "");
assert.strictEqual(holdGroupSumHtml({ market_value: null }), "");
assert(!holdGroupSumHtml({ market_value: 107000, profit: -28000, profit_rate: -20.74, day_profit: null, day_profit_rate: null }).includes("当日盈亏"),
  "day item must be omitted when day profit is not computable");

// -- per-category detail blocks in the total card -----------------------
const catA = { group_name: "稳健理财", market_value: 90337.61, profit: -19885.18, profit_rate: -18.04, day_profit: 44.40, day_profit_rate: 0.05 };
const catB = { group_name: "激进", market_value: 50000, profit: 1000, profit_rate: 2.00, day_profit: null, day_profit_rate: null };
const catsHtml = holdSumCatsHtml([catA, catB]);
assert(catsHtml.startsWith('<div class="hold-sum-cats">'), "cats must be wrapped in .hold-sum-cats");
assert(catsHtml.includes("稳健理财") && catsHtml.includes("¥90,337.61"), "cat block must show name + MV");
assert(catsHtml.includes("浮动盈亏") && catsHtml.includes("-¥19,885.18") && catsHtml.includes("-18.04%"), "cat block must show profit + %");
assert(catsHtml.includes("+¥44.40") && catsHtml.includes("+0.05%"), "cat block must show day profit + %");
assert(!catsHtml.includes("涨") && !catsHtml.includes("跌"), "cat blocks must not repeat the count split");
assert(catsHtml.indexOf("激进") > catsHtml.indexOf("稳健理财"), "cats must follow group order");
assert(!holdSumCatsHtml([catB]).includes("当日盈亏"), "day row must be omitted when day profit is not computable");
assert.strictEqual(holdSumCatsHtml([]), "");
assert.strictEqual(holdSumCatsHtml(null), "");
assert.strictEqual(holdSumCatsHtml([{ group_name: "空", market_value: null }]), "");

// -- 390px width budget -------------------------------------------------
// char-width model (conservative): digit/ASCII 0.55em, CJK 1em,
// space/comma/period/· 0.28em. Card inner width at 390px = 342.
function w(text, px) {
  let total = 0;
  for (const ch of text) {
    if (ch === " " || ch === "," || ch === "." || ch === "·") total += 0.28 * px;
    else if (/[\u4e00-\u9fff]/.test(ch)) total += 1.0 * px;
    else total += 0.55 * px;
  }
  return total;
}
const INNER = 342;
// total row: left column is the wider of the amount (20px) and the
// label row (label 12px + gap 12 + count 12px); right side is the
// longest P&L row (label 12px + gap 12 + money + % at 13px)
const labelRow = w("总资产", 12) + 12 + w("9只 · 3涨6跌", 12);
const left = Math.max(w("¥153,974.71", 20), labelRow);
const rightRow = w("总浮动盈亏", 12) + 12 + w("-¥43,394.71 -21.99%", 13);
assert(left + 12 + rightRow <= INNER,
  `total row overflows at 390px: ${left + 12 + rightRow}`);
assert(labelRow <= INNER, "label row overflows");
// category block: name + MV left, longest P&L row right
const catLeft = Math.max(w("稳健理财", 12), w("¥90,337.61", 20));
const catRight = w("浮动盈亏", 12) + 12 + w("-¥19,885.18 -18.04%", 13);
assert(catLeft + 12 + catRight <= INNER,
  `category block overflows at 390px: ${catLeft + 12 + catRight}`);
// group-sum items are nowrap units inside a wrapping flex row
for (const item of ["市值 ¥154,114.19", "浮动盈亏 -¥43,255.23 -21.92%", "当日盈亏 -¥547.43 -0.35%"]) {
  assert(w(item, 12) <= INNER, `gt-sum item overflows: ${item}`);
}
console.log("holdings summary display: OK");
