// Market page 390px overflow (2026-12-02, Tristan 真机截图）:
// - CN forecast table: 4 nowrap columns overflowed the card and the 混合
//   column was clipped at the viewport edge. Fixed with a .tbl-scroll
//   wrapper (overflow-x:auto) + tighter .mk-table on <=720px screens.
// - CN chart: bars/bands must stay inside the SVG viewBox with breathing
//   room at both edges (first bar fully visible, last band not flush).
// - US chart (举一反三）: same .mk-chart container, lines must stay in bounds.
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
  esc: (x) => String(x),
  console,
};
vm.createContext(sandbox);
vm.runInContext(
  block + "\n;globalThis.__mk = { marketChart, marketCnChart, renderMarket };",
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
// Worst row: date "12-02 周三" + three "14992–18911" ranges at 12px
// (CJK 12px, digit/dash ~6.6px), 4px side padding per cell.
const rowW = (5 * 6.6 + 4 + 2 * 12) + 3 * (11 * 6.6) + 8 * 4;
assert(rowW <= 342, "forecast row ~" + rowW.toFixed(0) + "px must fit 342px at 390px");

// --- stale US label names the last trading day (Bug 1 frontend) ---
assert(block.includes("截至上个交易日"),
  "renderMarket shows 截至上个交易日 when stale");

console.log("test_market_overflow: all assertions passed");
