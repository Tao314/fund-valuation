// Market page 390px overflow (2026-12-02, Tristan 真机截图）:
// - CN forecast table: 4 nowrap columns overflowed the card and the 混合
//   column was clipped at the viewport edge. Fixed with a .tbl-scroll
//   wrapper (overflow-x:auto) + tighter .mk-table on <=720px screens.
// - CN chart: bars/bands must stay inside the SVG viewBox with breathing
//   room at both edges (first bar fully visible, last band not flush).
// - US chart (举一反三）: same .mk-chart container, lines must stay in bounds.
// - 2026-12-04: window narrowed to 10 history + 5 forecast days, and the
//   table became 15 rows (past 10 + future 5) with mixed interval, actual
//   turnover and a hit/miss verdict. Chart x positions and the table must
//   still fit 390px without scrolling.
// Run: node tests/test_market_overflow.js
"use strict";
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");
const start = html.indexOf("/* ---- market page");
const end = html.indexOf("/* ---- modal + toast");
assert(start >= 0 && end > start, "market JS block not found");
const block = html.slice(start, end);

function dayList(startISO, n) {
  const out = [];
  const d = new Date(startISO + "T00:00:00Z");
  while (out.length < n) {
    const wd = d.getUTCDay();
    if (wd !== 0 && wd !== 6) out.push(d.toISOString().slice(0, 10));
    d.setUTCDate(d.getUTCDate() + 1);
  }
  return out;
}
const histDates = dayList("2026-10-21", 30);
const futDates = dayList("2026-12-02", 5);
const actual = [];
for (let i = 0; i < 30; i++) actual.push(Math.round(12000 + 4000 * Math.abs(Math.sin(i / 5))));
function mkBand(base, spread) {
  const lo = [], mid = [], hi = [];
  for (let i = 0; i < 35; i++) {
    const c = base - i * 60;
    lo.push(Math.round(c - spread)); mid.push(Math.round(c)); hi.push(Math.round(c + spread));
  }
  return { lo, mid, hi };
}
const cnData = {
  actual,
  bands: { A: mkBand(17000, 2000), B: mkBand(16500, 3000), M: mkBand(16750, 2200) },
  ma20: actual.map((_, i) => Math.round(16000 + 500 * Math.sin(i / 6))),
  dates: histDates, future_dates: futDates,
};

// Mini-DOM stub: only the selectors the market block touches at load.
const els = {};
function fakeEl() {
  return { textContent: "", innerHTML: "", style: {}, dataset: {}, classList: { toggle() {} } };
}
const sandbox = {
  document: { querySelectorAll: () => [] },
  $: (id) => { if (!els[id]) els[id] = fakeEl(); return els[id]; },
  api: async () => ({}),
  fmtPct: (x) => String(x),
  fmtYi: (x) => String(x),
  esc: (x) => String(x),
  console,
};
vm.createContext(sandbox);
vm.runInContext(
  block + "\n;globalThis.__mk = { marketChart, marketCnChart, renderMarket, renderMarketCn };",
  sandbox
);
const mk = sandbox.__mk;

function svgCoords(svg) {
  // Every x coordinate in rects, lines, polygon/polyline points.
  const xs = [];
  for (const m of svg.matchAll(/<rect x="([\d.]+)"[^>]*width="([\d.]+)"/g)) {
    xs.push(parseFloat(m[1]), parseFloat(m[1]) + parseFloat(m[2]));
  }
  // Horizontal lines are axes, not data: skip them (the baseline starts at 0).
  for (const m of svg.matchAll(/<line x1="([\d.]+)" y1="([\d.]+)"[^>]*x2="([\d.]+)" y2="([\d.]+)"/g)) {
    if (m[2] !== m[4]) xs.push(parseFloat(m[1]), parseFloat(m[3]));
  }
  for (const m of svg.matchAll(/points="([^"]+)"/g)) {
    for (const pt of m[1].trim().split(/\s+/)) xs.push(parseFloat(pt.split(",")[0]));
  }
  return xs;
}

// --- CN chart: everything inside the viewBox, with breathing room ---
const ch = mk.marketCnChart(cnData);
assert(ch.svg.includes("<svg"), "CN chart renders");
const xs = svgCoords(ch.svg);
assert(xs.length > 50, "CN chart has geometry, got " + xs.length);
const minX = Math.min(...xs), maxX = Math.max(...xs);
assert(minX >= 0, "CN chart min x " + minX + " < 0 (first bar clipped)");
assert(maxX <= 99, "CN chart max x " + maxX + " > 99 (last band flush at edge)");
assert(minX > 0, "CN chart needs left breathing room, min x " + minX);
assert(maxX < 99, "CN chart needs right breathing room, max x " + maxX);

// --- US chart: same container, lines stay in bounds ---
const dates = dayList("2025-12-02", 251);
const vxn = { dates, closes: dates.map((_, i) => 20 + 25 * Math.abs(Math.sin(i / 9))) };
const ndx = { dates, closes: dates.map((_, i) => 25000 + 3000 * (i / dates.length)) };
const us = mk.marketChart(vxn, ndx);
const uxs = svgCoords(us.svg);
assert(uxs.length > 10, "US chart has geometry");
assert(Math.min(...uxs) >= 0 && Math.max(...uxs) <= 100, "US chart out of bounds");

// --- chart container scales, never a fixed pixel width ---
assert(/\.mk-chart svg \{ width: 100%/.test(html), ".mk-chart svg is width:100%");

// --- forecast table: scroll wrapper + tight small-screen style ---
assert(html.includes('<div class="tbl-scroll"><table class="mk-table">'),
  "CN forecast table wrapped in .tbl-scroll");
assert(/\.tbl-scroll\s*\{[^}]*overflow-x:\s*auto/.test(html),
  ".tbl-scroll has overflow-x:auto");
assert(html.includes(".mk-table { font-size: 12px; }"),
  ".mk-table is 12px on small screens");
assert(html.includes(".mk-table th, .mk-table td { padding: 9px 4px; }"),
  ".mk-table has tight padding on small screens");

// --- 390px fit arithmetic: content width 390-24(page)-24(card)=342.
// Worst row: date "12-02 周三" + mixed "13687–20174" + actual "18995.6"
// + verdict "偏低 12.3%" at 12px (CJK 12px, digit/dash ~6.6px), 4px
// side padding per cell. The .tbl-scroll wrapper is a safety net, but
// the row should fit without scrolling.
const rowW = (5 * 6.6 + 4 + 2 * 12) + (11 * 6.6) + (7 * 6.6) + (2 * 12 + 6 * 6.6) + 8 * 4;
assert(rowW <= 342, "forecast row ~" + rowW.toFixed(0) + "px must fit 342px at 390px");

// --- stale US label names the last trading day (Bug 1 frontend) ---
assert(block.includes("截至上个交易日"),
  "renderMarket shows 截至上个交易日 when stale");

// --- CN chart 10+5 window: 10 bars, bands span 15 points, label on the line ---
const histDates15 = dayList("2026-11-18", 10);
const futDates5 = dayList("2026-12-02", 5);
const actual15 = [];
for (let i = 0; i < 10; i++) actual15.push(Math.round(12000 + 4000 * Math.abs(Math.sin(i / 5))));
function mkBand15(base, spread) {
  const lo = [], mid = [], hi = [];
  for (let i = 0; i < 15; i++) {
    const c = base - i * 60;
    lo.push(Math.round(c - spread)); mid.push(Math.round(c)); hi.push(Math.round(c + spread));
  }
  return { lo, mid, hi };
}
const cnData15 = {
  actual: actual15,
  bands: { A: mkBand15(17000, 2000), B: mkBand15(16500, 3000), M: mkBand15(16750, 2200) },
  ma20: actual15.map((_, i) => Math.round(16000 + 500 * Math.sin(i / 6))),
  dates: histDates15, future_dates: futDates5,
};
const ch15 = mk.marketCnChart(cnData15);
assert((ch15.svg.match(/fill="#64748B"/g) || []).length === 10,
  "10+5 window must draw 10 history bars");
// 3 band polygons (30 points each: 15 fwd + 15 rev) + 3 mid polylines (15)
// + MA20 polyline (10: past bars only, never extended into the forecast)
const pts = [...ch15.svg.matchAll(/points="([^"]+)"/g)].map(m => m[1].trim().split(/\s+/).length);
assert(pts.filter(n => n === 30).length === 3, "3 bands must span 15 points, got " + pts);
assert(pts.filter(n => n === 15).length === 3, "3 mid lines must have 15 points, got " + pts);
assert(pts.filter(n => n === 10).length === 1, "MA20 must have 10 points, got " + pts);
const xs15 = svgCoords(ch15.svg);
assert(Math.min(...xs15) > 0 && Math.max(...xs15) < 99,
  "10+5 chart must stay in bounds with breathing room");
// forecast line at X(9.5) = 67.14; label right edge sits on the same line
assert(ch15.svg.includes('x1="67.14"'), "forecast line must be at X(9.5)=67.14");
assert(ch15.labels.includes("right:32.86%"), "预测起点 label must sit on the line, got " + ch15.labels);

// --- CN table: 15 rows, mixed only, actual + verdict, hit summary ---
assert(html.includes("<h4>预测与验证（亿元）</h4>"), "table subtitle is 预测与验证");
assert(!html.includes("大A晴雨表情绪曲线待 60 天回填完成后加入"),
  "barometer placeholder line removed");
assert(html.indexOf('id="mk-cn-updated"') < html.indexOf("<h4>预测与验证（亿元）</h4>")
  && html.indexOf("<h4>预测与验证（亿元）</h4>") < html.indexOf('id="view-detail"'),
  "prediction/verification subsection sits at the VolumeTide card bottom");
assert(html.includes("<th>日期</th><th>混合区间</th><th>实际成交量</th><th>准不准</th>"),
  "table header is date / mixed / actual / verdict");
const verifyRows = [
  ...histDates15.map((dt, i) => ({
    date: dt, lo: 12000 + i * 100, hi: 18000 + i * 100,
    actual: 15000 + i * 100,
    verdict: i === 0 ? "命中" : (i === 1 ? "偏低 16.7%" : null),
  })),
  ...futDates5.map((dt) => ({ date: dt, lo: 13687, hi: 20174, actual: null, verdict: null })),
].reverse();  // backend serves verify rows newest first
const cnPayload = {
  as_of: "2026-12-01", latest: 18995.6, prev: 17000, change_pct: 1.2,
  ma20_last: 16617.8, dates: histDates15, actual: actual15,
  ma20: cnData15.ma20, bands: cnData15.bands, future_dates: futDates5,
  coverage30: { A: 24, B: 25, M: 24 },
  backtest: { mixed_next_day: 84.9, mixed_5d: 89.6, window: "120 天回测（截至 2026-12-01）" },
  conclusion: { key: "down", text: "缩量回落" },
  verify: { rows: verifyRows, hits: 1, verified: 2 },
  stale: false, source: "上证+深证成交额（Baostock 种子数据，东财日更）",
};
mk.renderMarketCn(cnPayload);
const tbl = els["mk-cn-table"].innerHTML;
assert((tbl.match(/<tr>/g) || []).length === 15, "table must have 15 rows, got " + tbl);
const rowDates = [...tbl.matchAll(/<tr><td>([^<]+)<\/td>/g)].map(m => m[1]);
assert(rowDates.length === 15, "must parse 15 row dates, got " + rowDates.length);
assert(rowDates[0].startsWith("12-08"),
  "first table row must be the newest date 12-08, got " + rowDates[0]);
assert(rowDates[rowDates.length - 1].startsWith("11-18"),
  "last table row must be the oldest date 11-18, got " + rowDates[rowDates.length - 1]);
assert(!tbl.includes("方法A") && !tbl.includes("方法B"), "table must be mixed only");
assert(tbl.includes("13687–20174"), "future rows show the mixed interval");
assert(tbl.includes("命中") && tbl.includes("偏低 16.7%"), "past rows show verdicts");
assert(els["mk-cn-verify"].textContent.includes("命中 1/2"),
  "hit summary must read 命中 1/2, got " + els["mk-cn-verify"].textContent);
assert(els["mk-cn-mix"].innerHTML.includes("1.40"),
  "mixed tomorrow card must show the first future interval (mock M lo[10]=13950), got " + els["mk-cn-mix"].innerHTML);
// --- CN 三卡格式统一（2026-12-04）：标题一行、数值一行、副行两行、日期全格式 ---
assert(html.includes('<div class="mk-label">混合明日区间</div>'),
  "mix card label must drop （万亿）");
assert(!html.includes("混合明日区间（万亿）"), "no card label carries the unit");
// 390px 内宽：(390-24 page-24 card-16 gap)/3-16 pad ≈ 92.7px；数字 13px
// （CJK 13，数字/– 7.15），单位 12px：最长 "1.37–2.02万亿" = 8*7.15+7.15+2*12 = 88.35
const statInner = (390 - 24 - 24 - 16) / 3 - 16;
const mixW = 8 * 7.15 + 7.15 + 2 * 12;
assert(mixW <= statInner, "mix interval ~" + mixW.toFixed(1) + "px must fit " + statInner.toFixed(1) + "px at 390px");
assert(6 * 12 <= statInner, "longest label 混合明日区间 (72px) must fit one line");
const subW = 3 * 12 + 3.3 + 7 * 6.6;
assert(subW <= statInner, "longest sub line 较上一交易日 -18.25% ~" + subW.toFixed(1) + "px must fit");
assert(/#market-cn \.mk-num \{[^}]*font-size:\s*13px/.test(html), "CN card numbers are 13px");
assert(/#market-cn \.mk-num \{[^}]*white-space:\s*nowrap/.test(html), "CN card numbers never wrap");
assert(/#market-cn \.mk-stats \{[^}]*gap:\s*8px/.test(html), "CN card row gap is 8px");
assert(html.includes(".mk-unit"), "unit span exists for smaller unit");
const subL = els["mk-cn-latest-sub"].innerHTML;
assert(subL.includes("较上一交易日") && subL.includes("<br>") && subL.includes("2026-12-01"),
  "latest sub must be 较上一交易日…<br>YYYY-MM-DD, got " + subL);
assert(els["mk-cn-ma20-sub"].innerHTML === "近 20 日平均<br>2026-12-01",
  "ma20 sub must be 近 20 日平均<br>2026-12-01, got " + els["mk-cn-ma20-sub"].innerHTML);
assert(els["mk-cn-mix-sub"].innerHTML === "下一交易日预测区间<br>2026-12-02",
  "mix sub must be 下一交易日预测区间<br>2026-12-02, got " + els["mk-cn-mix-sub"].innerHTML);
assert(!els["mk-cn-ma20-sub"].innerHTML.includes("20 日均值 ·")
  && !els["mk-cn-mix-sub"].innerHTML.includes("混合区间 ·"),
  "subs must not repeat the title");
assert(els["mk-cn-mix"].innerHTML.includes("万亿"), "mix number must carry 万亿");
assert(els["mk-cn-latest"].innerHTML.includes("1.90")
  && els["mk-cn-latest"].innerHTML.includes("万亿"),
  "latest number must be 1.90万亿, got " + els["mk-cn-latest"].innerHTML);

cnPayload.stale = true;
mk.renderMarketCn(cnPayload);
assert(els["mk-cn-updated"].textContent.includes("（数据可能过期）"),
  "stale payload must show （数据可能过期）, got " + els["mk-cn-updated"].textContent);

// --- 市场页美股/A股切换进主卡片（2026-12-04）：不单独成卡，两主卡顶部各一份 ---
assert(!html.includes('id="market-tabs"'), "standalone market-tabs id must be gone");
const tabRows = html.match(/class="chip-row market-tabs"/g) || [];
assert(tabRows.length === 2, "exactly two market tab rows (US + CN main cards), got " + tabRows.length);
const usCard = html.indexOf('id="market-us"');
const cnCard = html.indexOf('id="market-cn"');
const firstRow = html.indexOf('class="chip-row market-tabs"');
const secondRow = html.indexOf('class="chip-row market-tabs"', firstRow + 1);
assert(usCard < firstRow && firstRow < html.indexOf('id="mk-vxn-num"'),
  "US tab row must be the first row of the US main card");
assert(cnCard < secondRow && secondRow < html.indexOf('id="mk-cn-latest"'),
  "CN tab row must be the first row of the CN main card");
assert(html.includes('document.querySelectorAll(".market-tabs .chip")'),
  "tab switching must use the shared .market-tabs class selector");

console.log("test_market_overflow: all assertions passed");
