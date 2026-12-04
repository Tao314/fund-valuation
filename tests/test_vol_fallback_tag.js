// Volatility board fallback caliber tag (item 10):
// - rankRow tags rows whose numbers came from the DWJZ fallback
//   (adjusted === false) with 未含分红, reusing the .fc-state tag style
// - vol/ratio board explains state the reinvested caliber + the tag
// Run: node tests/test_vol_fallback_tag.js
"use strict";
const fs = require("fs");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

assert(html.includes("it.adjusted === false"), "rankRow must check it.adjusted === false");
assert(html.includes('<span class="fc-state">未含分红</span>'), "rankRow must render the 未含分红 tag");
assert(html.includes("${adjTag}"), "rankRow must insert the tag after the fund name");
assert(html.includes(".rank-row .fc-state"), "rank-row tag needs its own .fc-state rule (.fc-state is scoped to .fund-card)");
assert(html.includes("标“未含分红”的行"), "vol/ratio explains must document the tag");
assert(html.includes("收益率按复权净值计算（含分红再投）"), "vol/ratio explains must state the reinvested caliber");
console.log("vol fallback tag: ok");
