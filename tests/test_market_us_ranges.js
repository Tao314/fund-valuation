// Market page US chart: range switcher (1w/1m/3m/6m/1y), 2026-12-02.
// Extracts the market JS block from static/index.html, runs it in a vm
// context with a mini-DOM stub, and asserts frontend-only window slicing:
// no backend call on range switch, per-window re-normalization, x-axis
// and legend follow the range, 1w (~5 trading days) still draws.
// Run: node tests/test_market_us_ranges.js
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

// Canned 1y daily series: 2025-12-02..2026-12-01, weekdays only.
function tradingDays() {
  const out = [];
  const d = new Date(Date.UTC(2025, 11, 2));
  const last = new Date(Date.UTC(2026, 11, 1));
  while (d <= last) {
    const wd = d.getUTCDay();
    if (wd !== 0 && wd !== 6) out.push(d.toISOString().slice(0, 10));
    d.setUTCDate(d.getUTCDate() + 1);
  }
  return out;
}
const dates = tradingDays();
const vxnCloses = dates.map((_, i) => 20 + 25 * Math.abs(Math.sin(i / 9)));
// Last week spans 30 so the VXN 30 threshold line is drawn in the 1w window.
[28, 31, 33, 29, 27].forEach((v, k) => { vxnCloses[dates.length - 5 + k] = v; });
const ndxCloses = dates.map((_, i) => 25000 + 3000 * (i / dates.length) + 200 * Math.sin(i / 5));
const BANDS = [
  { key: "calm", label: "平静", range: "VXN < 20", advice: "正常做" },
  { key: "tense", label: "紧张", range: "20-30", advice: "收紧仓位" },
  { key: "panic", label: "恐慌", range: "30-40", advice: "别割肉" },
  { key: "extreme", label: "极度恐慌", range: "VXN >= 40", advice: "等企稳" },
];
const fullData = {
  vxn: { dates, closes: vxnCloses, latest: 27.26, prev: 30.46, change_pct: -10.51, date: "2026-12-01" },
  ndx: { dates, closes: ndxCloses, latest: 27523.77, prev: 27065.43, change_pct: 1.69, date: "2026-12-01" },
  bands: BANDS, band: BANDS[1], as_of: "2026-12-01", stale: false,
};

// Mini-DOM stub: persistent fake elements, fake range chips.
const els = {};
function fakeEl() {
  return { textContent: "", innerHTML: "", style: {}, dataset: {}, classList: { toggle() {} } };
}
function makeChip(range) {
  return {
    dataset: { marketRange: range },
    classList: { _active: range === "1y", toggle(cls, on) { this._active = !!on; } },
    onclick: null,
  };
}
const rangeChips = ["1w", "1m", "3m", "6m", "1y"].map(makeChip);
let apiCalls = 0;
const sandbox = {
  document: {
    querySelectorAll: (sel) => (sel === "#market-ranges .chip" ? rangeChips : []),
  },
  $: (id) => { if (!els[id]) els[id] = fakeEl(); return els[id]; },
  api: async (url) => { apiCalls++; return fullData; },
  fmtPct: (x) => String(x),
  esc: (x) => String(x),
  console,
};
vm.createContext(sandbox);
vm.runInContext(
  block + "\n;globalThis.__mk = { marketChart, marketSliceRange, MARKET_RANGES, renderMarket, loadMarket, get marketRange() { return marketRange; } };",
  sandbox
);
const mk = sandbox.__mk;

function th30(ch) {
  const m = ch.labels.match(/top:([\d.]+)%">30<\/span>/);
  return m ? parseFloat(m[1]) : null;
}

(async () => {
  // --- pure slicing ---
  assert.deepStrictEqual(Object.keys(mk.MARKET_RANGES), ["1w", "1m", "3m", "6m", "1y"]);
  assert.strictEqual(mk.MARKET_RANGES["1w"].days, 7);
  assert.strictEqual(mk.MARKET_RANGES["1m"].days, 30);
  assert.strictEqual(mk.MARKET_RANGES["3m"].days, 90);
  assert.strictEqual(mk.MARKET_RANGES["6m"].days, 180);
  assert.strictEqual(mk.MARKET_RANGES["1y"].days, 365);
  const vxn = { dates, closes: vxnCloses };
  const ndx = { dates, closes: ndxCloses };
  assert.strictEqual(mk.marketSliceRange(vxn, 365).dates.length, dates.length);
  const s6 = mk.marketSliceRange(vxn, 180);
  assert(s6.dates.length >= 120 && s6.dates.length <= 135, "6m ~130 pts, got " + s6.dates.length);
  const s3 = mk.marketSliceRange(vxn, 90);
  assert(s3.dates.length >= 60 && s3.dates.length <= 70, "3m ~65 pts, got " + s3.dates.length);
  const s1 = mk.marketSliceRange(vxn, 30);
  assert(s1.dates.length >= 20 && s1.dates.length <= 23, "1m ~21 pts, got " + s1.dates.length);
  const sw = mk.marketSliceRange(vxn, 7);
  assert(sw.dates.length >= 3 && sw.dates.length <= 7, "1w ~5 pts, got " + sw.dates.length);
  assert.strictEqual(sw.dates[sw.dates.length - 1], "2026-12-01");
  assert.strictEqual(vxn.dates.length, dates.length, "slicing must not mutate input");

  // --- chart on the 1w window draws, x-axis follows the window ---
  const chw = mk.marketChart(sw, mk.marketSliceRange(ndx, 7));
  assert(chw.svg.includes("<polyline"), "1w chart has polylines");
  assert(chw.svg.includes("#B45309") && chw.svg.includes("#2563EB"), "both series drawn");
  assert.strictEqual(chw.start, sw.dates[0]);
  assert.strictEqual(chw.end, "2026-12-01");

  // --- normalization is per-window: VXN 30 line sits elsewhere in 1w than 1y ---
  const t1y = th30(mk.marketChart(vxn, ndx));
  const tw = th30(chw);
  assert(t1y !== null && tw !== null, "30 line present in both windows");
  assert(Math.abs(t1y - tw) > 1, "30 line repositioned per window: 1y " + t1y + "% vs 1w " + tw + "%");

  // --- single-point window must not throw ---
  const one = mk.marketChart(
    { dates: ["2026-12-01"], closes: [27.26] },
    { dates: ["2026-12-01"], closes: [27523.77] }
  );
  assert(one.svg.includes("<svg"), "single point renders");

  // --- full render + click simulation: no backend call on range switch ---
  await mk.loadMarket();
  assert.strictEqual(apiCalls, 1, "loadMarket fetches once");
  assert.strictEqual(els["mk-x-start"].textContent, "2025-12-02");
  assert.strictEqual(els["mk-x-end"].textContent, "2026-12-01");
  assert.strictEqual(els["mk-range-label"].textContent, "过去一年日线");
  assert.strictEqual(els["mk-vxn-num"].textContent, "27.26");
  const chart1y = els["mk-chart"].innerHTML;
  assert(chart1y.includes("<svg"), "1y chart rendered");

  assert.strictEqual(typeof rangeChips[0].onclick, "function", "1w chip has handler");
  rangeChips[0].onclick();
  assert.strictEqual(apiCalls, 1, "range switch must not refetch");
  assert.strictEqual(mk.marketRange, "1w");
  assert.strictEqual(els["mk-x-start"].textContent, "2026-11-24");
  assert.strictEqual(els["mk-x-end"].textContent, "2026-12-01");
  assert.strictEqual(els["mk-range-label"].textContent, "近一周日线");
  assert(els["mk-chart"].innerHTML.includes("<svg"), "1w chart re-rendered");
  assert.notStrictEqual(els["mk-chart"].innerHTML, chart1y, "1w chart differs from 1y chart");
  assert.strictEqual(rangeChips[0].classList._active, true, "1w chip active");
  assert.strictEqual(rangeChips[4].classList._active, false, "1y chip inactive");

  rangeChips[4].onclick();
  assert.strictEqual(apiCalls, 1, "switch back must not refetch");
  assert.strictEqual(els["mk-x-start"].textContent, "2025-12-02");
  assert.strictEqual(els["mk-range-label"].textContent, "过去一年日线");

  // --- HTML: 5 chips, 1y active by default ---
  for (const r of ["1w", "1m", "3m", "6m", "1y"]) {
    assert(html.includes('data-market-range="' + r + '"'), "chip " + r + " present");
  }
  assert(html.includes('class="chip active" data-market-range="1y"'), "1y active by default");

  console.log("test_market_us_ranges: all assertions passed");
})().catch((e) => { console.error(e); process.exit(1); });
