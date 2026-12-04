// Holdings summary card display (2026-12-03):
// - total card: reference layout (Tristan's original screenshot):
//   two columns, two rows — line 1 left 总资产 + "N只 · X涨Y跌[Z平]",
//   line 1 right 浮动盈亏 + %; line 2 left amount, line 2 right
//   当日盈亏 + %. P&L % after the money (no parens, signed,
//   fund-card format); bottom grid gone. Gaps are 8px so the two
//   columns fit the 342px inner width at 390px (12px gaps wrapped
//   the side below on the real phone).
// - per-category detail blocks inside the total card: one two-column
//   block per category (name + count split in the label row, MV below;
//   P&L + % right). Everything 12px except % at 11px (2026-12-03:
//   label drops the 总, sizes unified, rows vertically centered).
// - category sections: no summary block at all (title + fund cards
//   only); the per-category figures live in the total card's detail
//   blocks above.
// - 390px: label row, top row and category blocks must fit the 342px
//   card inner width (390 - 12 page - 12 card padding, both sides).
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
assert(!html.includes("gt-sum"), "category section summary (.gt-sum) must be gone");
assert(!html.includes("holdGroupSumHtml"), "holdGroupSumHtml must be gone");
assert(!html.includes("总浮动盈亏"), "总浮动盈亏 must be gone, top label is 浮动盈亏");
assert(html.includes('<div class="hold-sum-row"><span>浮动盈亏</span><b id="hold-sum-profit">'),
  "top P&L label must be 浮动盈亏");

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
const topCss = html.match(/\.hold-sum-top \{[^}]*\}/);
assert(topCss && topCss[0].includes("flex-wrap: wrap"),
  ".hold-sum-top must wrap on overflow");
assert(topCss[0].includes("gap: 8px"), ".hold-sum-top gap must be 8px");
assert(topCss[0].includes("align-items: center"),
  ".hold-sum-top must vertically center its columns");
const sideRowCss = html.match(/\.hold-sum-side \.hold-sum-row \{[^}]*\}/);
assert(sideRowCss && sideRowCss[0].includes("gap: 8px"), ".hold-sum-side row gap must be 8px");
assert(labelRowCss[0].includes("gap: 8px"), ".hold-sum-label-row gap must be 8px");

const totalCss = html.match(/\.hold-sum-total \{[^}]*\}/);
assert(totalCss && totalCss[0].includes("font-size: 12px"), ".hold-sum-total must be 12px, same as everything else");
const sideBCss = html.match(/\.hold-sum-side \.hold-sum-row b \{[^}]*\}/);
assert(sideBCss && sideBCss[0].includes("font-size: 12px"), ".hold-sum-side P&L money must be 12px");
const pctCss = html.match(/\.hold-sum-side \.hold-sum-row b \.pct \{[^}]*\}/);
assert(pctCss && pctCss[0].includes("font-size: 11px"), ".pct inside hold-sum P&L rows must be 11px, one step below money");

// -- helpers ------------------------------------------------------------
// same formatters as the page (copied verbatim from index.html)
function fmtYuan(v) { if (v == null) return "--"; return "¥" + Number(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function fmtYuanSigned(v) { if (v == null) return "--"; const s = (v > 0 ? "+" : v < 0 ? "-" : "") + "¥" + Math.abs(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); return `<span class="${v > 0 ? "up" : v < 0 ? "down" : "flat"}">${s}</span>`; }
function fmtPctPlain(v) { if (v == null) return "--"; const s = (v > 0 ? "+" : "") + v.toFixed(2) + "%"; return `<span class="pct ${v > 0 ? "up" : v < 0 ? "down" : "flat"}">${s}</span>`; }
const esc = (x) => String(x);

const start = html.indexOf("function holdCountHtml");
const end = html.indexOf("/* holdings card settings menu");
assert(start >= 0 && end > start, "holdings count helpers not found");
const sandbox = { fmtYuan, fmtYuanSigned, fmtPctPlain, esc };
vm.createContext(sandbox);
vm.runInContext(html.slice(start, end), sandbox);
const { holdCountHtml, holdSumCatsHtml, holdCardHtml } = sandbox;

assert.strictEqual(holdCountHtml(9, 2, 5, 2),
  `<span>9只</span> · <span class="up">2涨</span><span class="down">5跌</span><span class="flat">2平</span>`);
assert.strictEqual(holdCountHtml(9, 5, 4, 0),
  `<span>9只</span> · <span class="up">5涨</span><span class="down">4跌</span>`);
assert.strictEqual(holdCountHtml(3, 0, 0, 3),
  `<span>3只</span> · <span class="up">0涨</span><span class="down">0跌</span><span class="flat">3平</span>`);
assert.strictEqual(holdCountHtml(0, 0, 0, 0), "");

// -- per-category detail blocks in the total card -----------------------
const catA = { group_name: "稳健理财", market_value: 90337.61, profit: -19885.18, profit_rate: -18.04, day_profit: 44.40, day_profit_rate: 0.05, fund_count: 4, up_count: 2, down_count: 2, flat_count: 0 };
const catB = { group_name: "激进", market_value: 50000, profit: 1000, profit_rate: 2.00, day_profit: null, day_profit_rate: null, fund_count: 2, up_count: 0, down_count: 0, flat_count: 2 };
const catsHtml = holdSumCatsHtml([catA, catB]);
assert(catsHtml.startsWith('<div class="hold-sum-cats">'), "cats must be wrapped in .hold-sum-cats");
assert(catsHtml.includes("稳健理财") && catsHtml.includes("¥90,337.61"), "cat block must show name + MV");
assert(catsHtml.includes("浮动盈亏") && catsHtml.includes("-¥19,885.18") && catsHtml.includes("-18.04%"), "cat block must show profit + %");
assert(catsHtml.includes("+¥44.40") && catsHtml.includes("+0.05%"), "cat block must show day profit + %");
assert(catsHtml.includes("4只") && catsHtml.includes("2涨") && catsHtml.includes("2跌"), "cat blocks must show the count split");
assert(catsHtml.includes('<div class="hold-sum-label-row"><div class="hold-sum-label">稳健理财</div><div class="hold-sum-count">'), "cat count must sit in the label row");
assert(catsHtml.includes("0涨") && catsHtml.includes("0跌") && catsHtml.includes("2平"),
  "all-flat cat must show 0涨0跌2平");
assert(fmtPctPlain(-18.04).includes('class="pct down"'), "fmtPctPlain must tag % with .pct");
assert(catsHtml.indexOf("激进") > catsHtml.indexOf("稳健理财"), "cats must follow group order");
// both P&L rows always render (2026-12-04, like the total card):
// null shows -- instead of dropping the row
assert(holdSumCatsHtml([catB]).includes("当日盈亏"), "day row must render even when day profit is not computable");
assert(holdSumCatsHtml([catB]).includes("当日盈亏</span><b>--</b>"), "null day profit must show --");
assert.strictEqual(holdSumCatsHtml([]), "");
assert.strictEqual(holdSumCatsHtml(null), "");

// -- unvalued category still renders a row (2026-12-04) --------------
const catPend = { group_name: "待录", market_value: null, profit: null, profit_rate: null, day_profit: null, day_profit_rate: null, fund_count: 1, up_count: 0, down_count: 0, flat_count: 1, pending_fund_count: 1 };
const pendHtml = holdSumCatsHtml([catPend]);
assert(pendHtml.includes("待录"), "pending-only category must still render");
assert(pendHtml.includes("1只") && pendHtml.includes("0涨") && pendHtml.includes("0跌") && pendHtml.includes("1平"),
  "pending-only category must show the count split");
assert(pendHtml.includes("1只净值缺失，等待录入"), "pending-only category must note the missing NAV, same wording as the fund card");
assert(pendHtml.includes("浮动盈亏</span><b>--</b>") && pendHtml.includes("当日盈亏</span><b>--</b>"),
  "unvalued category P&L rows must show --");
// no pending fund, NAV just unavailable: 估值暂不可用
const catNoNav = { group_name: "断档", market_value: null, profit: null, profit_rate: null, day_profit: null, day_profit_rate: null, fund_count: 1, up_count: 0, down_count: 0, flat_count: 1, pending_fund_count: 0 };
assert(holdSumCatsHtml([catNoNav]).includes("估值暂不可用"), "unvalued non-pending category must say 估值暂不可用");
assert(!holdSumCatsHtml([catNoNav]).includes("净值缺失"), "unvalued non-pending category must not claim missing NAV");

// -- 估算 tag on the per-fund card + total card (2026-12-04, rule A) ---
// single card: 浮动盈亏 row reuses the nav row's .fc-state 估算 tag
// (same class, no new style); official NAV shows no tag anywhere.
const estFund = { fund_name: "基金一", fund_code: "000001", group_name: "指数", holding_days: 10, dividend_mode: "reinvest", market_value: 40000, profit: -10000, profit_rate: -20, day_profit: -100, total_shares: "1000", total_cost: 50000, nav: 40, nav_type: "estimate", nav_date: "2026-12-04", shares_pending: false };
const estHtml = holdCardHtml(estFund);
assert.strictEqual((estHtml.match(/<span class="fc-state">估算<\/span>/g) || []).length, 2,
  "estimate card must tag both the 浮动盈亏 row and the 净值 row");
const profitRow = estHtml.split("浮动盈亏")[1].split("fc-row")[0];
assert(profitRow.includes('<span class="fc-state">估算</span>'),
  "estimate card 浮动盈亏 row must carry the 估算 tag");
assert(profitRow.includes("-20.00%"), "estimate card 浮动盈亏 row must still show %");
const offHtml = holdCardHtml({ ...estFund, nav_type: "official" });
assert(!offHtml.includes("估算"), "official card must not carry the 估算 tag");
// total card: tagged iff summary.profit_estimated; the tag reuses
// .fc-state, scoped into the total card (plain .card, not .fund-card).
assert(html.includes(`s.profit_estimated ? ' <span class="fc-state">估算</span>'`),
  "total card must tag 浮动盈亏 when summary.profit_estimated");
const sumFcStateCss = html.match(/\.hold-sum-side \.hold-sum-row b \.fc-state \{[^}]*\}/);
assert(sumFcStateCss && sumFcStateCss[0].includes("font-size: 11px") && sumFcStateCss[0].includes("color: var(--text-muted)"),
  "total card .fc-state must reuse the fund-card tag style (11px muted)");


// -- 390px width budget -------------------------------------------------
// char-width model, calibrated against the real phone (2026-12-03):
// the 12px gaps wrapped the side below the amount on Tristan's
// iPhone, so the model is conservative — digit/ASCII 0.6em, ¥
// full-width 1em (PingFang), CJK 1em, space/comma/period/· 0.28em.
// Card inner width at 390px = 342.
function w(text, px) {
  let total = 0;
  for (const ch of text) {
    if (ch === " " || ch === "," || ch === "." || ch === "·") total += 0.28 * px;
    else if (ch === "¥" || ch === "￥") total += 1.0 * px;
    else if (/[\u4e00-\u9fff]/.test(ch)) total += 1.0 * px;
    else total += 0.6 * px;
  }
  return total;
}
const INNER = 342;
// total card, two columns two rows (reference layout): left column is
// the wider of the amount (12px) and the label row (label 12px + gap 8
// + count 12px); right side is the longest P&L row (label 12px +
// gap 8 + money 12px + % 11px); columns separated by gap 8.
const labelRow = w("总资产", 12) + 8 + w("9只 · 3涨6跌", 12);
const left = Math.max(w("¥153,974.71", 12), labelRow);
const rightRowNoTag = w("浮动盈亏", 12) + 8 + w("-¥43,394.71", 12) + w(" ", 12) + w("-21.99%", 11);
const rightRow = rightRowNoTag + 4 + w("估算", 11); // + 估算 tag when any fund is estimate-valued
assert(left + 8 + rightRow <= INNER,
  `total row overflows at 390px: ${left + 8 + rightRow}`);
assert(labelRow <= INNER, "label row overflows");
// with a flat fund the count grows by one segment; still must fit
const labelRowFlat = w("总资产", 12) + 8 + w("9只 · 3涨5跌1平", 12);
assert(Math.max(w("¥153,974.71", 12), labelRowFlat) + 8 + rightRowNoTag <= INNER,
  "total row with a flat fund overflows at 390px");
// 估算 tag + flat fund: 343.2 vs INNER 342 in this conservative
// model, so the side wraps below (4 rows) instead of squeezing;
// same graceful flex-wrap as the pre-existing flat corner, no
// clipping — each column still fits alone.
assert(Math.max(Math.max(w("¥153,974.71", 12), labelRowFlat), rightRow) <= INNER,
  "total columns must fit alone when the 估算 tag wraps the side below");
// category block: label row (name + count) / MV left, longest P&L row right
const catLabelRow = w("稳健理财", 12) + 8 + w("4只 · 2涨2跌", 12);
const catLeft = Math.max(catLabelRow, w("¥90,337.61", 12));
const catRight = w("浮动盈亏", 12) + 8 + w("-¥19,885.18", 12) + w(" ", 12) + w("-18.04%", 11);
assert(catLabelRow <= INNER, "cat label row overflows");
assert(catLeft + 8 + catRight <= INNER,
  `category block overflows at 390px: ${catLeft + 8 + catRight}`);
// pending-only category block: label row (name + count) / MV -- /
// note left, "--" P&L rows right — all far inside the budget
const pendLabelRow = w("待录", 12) + 8 + w("1只 · 0涨0跌1平", 12);
const pendNote = w("1只净值缺失，等待录入", 12);
const pendRight = w("浮动盈亏", 12) + 8 + w("--", 12);
assert(pendLabelRow <= INNER && pendNote <= INNER, "pending category left column overflows");
assert(Math.max(pendLabelRow, pendNote) + 8 + pendRight <= INNER, "pending category block overflows at 390px");
console.log("holdings summary display: OK");
