// Header market status on trading holidays (2026-12-04, item 6).
// marketStatusText() used to ignore holidays entirely ("Holidays not
// handled"): on CN holiday weekday 2026-10-01 10:00 the header still
// said A股盘中 / 港股盘中 while the card (item 5, _cn_closed_no_us)
// showed 休市. Now A股 follows CN_HOLIDAYS and 港股 follows the new
// HK_HOLIDAYS (HKEX 2026 full closures — HK trades on some CN holidays
// and closes on some CN trading days, so it must NOT reuse CN_HOLIDAYS).
// The est=None half is already locked by tests/test_weekend_guard.py
// (test_cn_holiday_sends_no_estimate, 2026-10-01 10:00); this file only
// locks the header. Per-fund marketSession("hk") stays weekday-only
// (out of scope for this item).
// Run: node tests/test_market_header_holidays.js
"use strict";
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

// --- static guards ----------------------------------------------------
assert(!html.includes("Holidays not handled"), "stale 'Holidays not handled' note still present");
assert(html.includes("const HK_HOLIDAYS = new Set("), "HK_HOLIDAYS set missing");
assert(html.includes('"2026-04-03"') && html.includes('"2026-12-25"'),
  "HK_HOLIDAYS must include HK-only closures (Good Friday, Christmas)");
// 2026-10-02: CN closed, HK open — HK_HOLIDAYS must not be a copy of CN_HOLIDAYS.
const hkSet = html.match(/const HK_HOLIDAYS = new Set\(\[([\s\S]*?)\]\);/);
assert(hkSet, "HK_HOLIDAYS set not parseable");
assert(!hkSet[1].includes("2026-10-02"), "HK_HOLIDAYS must not contain 2026-10-02 (HK trades that day)");
assert(!hkSet[1].includes("2026-02-16"), "HK_HOLIDAYS must not contain 2026-02-16 (half day, morning trades)");

// --- extract the header-status block -----------------------------------
const start = html.indexOf("function marketStatusText()");
const end = html.indexOf("/* ---- market page");
assert(start >= 0 && end > start, "marketStatusText block not found");
const block = html.slice(start, end);

// --- run marketStatusText() at a frozen local time ---------------------
// marketStatusText() reads browser local time via new Date(); the shim
// freezes no-arg construction to the case moment (construction and
// getters share the host TZ, so the result is TZ-independent) and
// passes arg-ful construction through to the real Date.
const RealDate = Date;
function statusAt(y, mo, d, h, mi) {
  const frozen = new RealDate(y, mo, d, h, mi);
  function FakeDate(...args) {
    return args.length === 0 ? new RealDate(frozen.getTime()) : new RealDate(...args);
  }
  FakeDate.now = () => frozen.getTime();
  FakeDate.parse = RealDate.parse;
  FakeDate.UTC = RealDate.UTC;
  const els = {};
  function fakeEl() {
    return { textContent: "", innerHTML: "", style: {}, dataset: {}, classList: { toggle() {} } };
  }
  const sandbox = {
    Date: FakeDate,
    $: (id) => { if (!els[id]) els[id] = fakeEl(); return els[id]; },
    document: { querySelectorAll: () => [] },
    setInterval: () => 0,
    console,
  };
  vm.createContext(sandbox);
  vm.runInContext(block + "\n;globalThis.__s = marketStatusText();", sandbox);
  return sandbox.__s;
}

// 2026-10-01 (Thu, National Day — CN and HK both closed): the reported case.
assert.deepStrictEqual(
  (({ a, hk }) => ({ a, hk }))(statusAt(2026, 9, 1, 10, 0)),
  { a: "休市", hk: "休市" }, "2026-10-01 10:00");
// Holiday beats pre-open: 08:00 on a holiday is 休市, not 待开.
assert.deepStrictEqual(
  (({ a, hk }) => ({ a, hk }))(statusAt(2026, 9, 1, 8, 0)),
  { a: "休市", hk: "休市" }, "2026-10-01 08:00");
// 2026-04-03 (Fri, Good Friday): HK closed, CN open.
assert.deepStrictEqual(
  (({ a, hk }) => ({ a, hk }))(statusAt(2026, 3, 3, 10, 0)),
  { a: "盘中", hk: "休市" }, "2026-04-03 10:00");
// 2026-12-25 (Fri, Christmas): HK closed, CN open.
assert.deepStrictEqual(
  (({ a, hk }) => ({ a, hk }))(statusAt(2026, 11, 25, 10, 0)),
  { a: "盘中", hk: "休市" }, "2026-12-25 10:00");
// 2026-10-02 (Fri): CN closed, HK open — HK must not reuse CN_HOLIDAYS.
assert.deepStrictEqual(
  (({ a, hk }) => ({ a, hk }))(statusAt(2026, 9, 2, 10, 0)),
  { a: "休市", hk: "盘中" }, "2026-10-02 10:00");
// 2026-02-16 (Mon, Lunar New Year's Eve half day): CN closed, HK
// morning session trades.
assert.deepStrictEqual(
  (({ a, hk }) => ({ a, hk }))(statusAt(2026, 1, 16, 10, 0)),
  { a: "休市", hk: "盘中" }, "2026-02-16 10:00");
// Control: normal Friday 2026-11-27 10:00, both trading.
assert.deepStrictEqual(
  (({ a, hk }) => ({ a, hk }))(statusAt(2026, 10, 27, 10, 0)),
  { a: "盘中", hk: "盘中" }, "2026-11-27 10:00");

console.log("test_market_header_holidays: all header holiday cases pass");
