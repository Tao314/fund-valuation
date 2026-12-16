"""宽基资金动向 evidence card UI (decision layer phase 2, v3.5.0).

Static placement/version guardrails plus a node render pass over the
market-page JS block for the three signal states, pending partial day,
same-progress baseline accumulation, and the empty-data placeholder.
"""
import re
import shutil
import subprocess
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "app.py").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


class TestEtfFlowCardPlacement(unittest.TestCase):
    def test_card_on_top_of_cn_subpage_with_tabs_moved(self):
        cn = HTML[HTML.index('id="market-cn"'):HTML.index('id="view-detail"')]
        cards = cn.split('<div class="card"')
        # cards[1] = 宽基资金动向 (first), cards[2] = 大A晴雨表,
        # cards[3] = 板块总览 (2026-12-16 细主题), cards[4] = VolumeTide.
        self.assertIn('id="etf-flow-card"', cards[1])
        self.assertIn("宽基资金动向", cards[1])
        self.assertEqual(cards[1].count('class="chip-row market-tabs"'), 1)
        self.assertLess(cards[1].index('class="chip-row market-tabs"'),
                        cards[1].index("宽基资金动向"))
        self.assertNotIn('class="chip-row market-tabs"', cards[2])
        self.assertIn('id="barometer-card"', cards[2])
        self.assertIn('id="sector-overview-card"', cards[3])
        self.assertIn('id="mk-cn-latest"', cards[4])
        # 预测与验证 merged into the VolumeTide card bottom: the CN
        # subpage has exactly four cards （宽基/晴雨表/板块总览/量潮）.
        self.assertEqual(len(cards), 5)
        self.assertIn("<h4>预测与验证（亿元）</h4>", cards[4])
        self.assertLess(cards[4].index('id="mk-cn-updated"'),
                        cards[4].index("<h4>预测与验证（亿元）</h4>"))
        self.assertNotIn("大A晴雨表情绪曲线待 60 天回填完成后加入", cn)
        self.assertEqual(HTML.count('class="chip-row market-tabs"'), 2)

    def test_load_wiring_and_method_note(self):
        self.assertIn('if (which === "cn") { loadEtfFlow(); loadBarometer(); loadSectorOverview(); loadMarketCn(); }',
                      HTML)
        self.assertIn('api("/api/market/etf-flow")', HTML)
        self.assertIn("份额盘后公布；净申购 = 份额变动 × 单位净值", HTML)
        self.assertIn("A′：沪深300五日跌≥3%且F5分位≥90", HTML)
        self.assertIn("D：沪深300二十日涨≥8%且F5分位≥90", HTML)
        self.assertIn(".ef-pct-threshold { position: absolute; left: 90%;",
                      HTML)

    def test_no_position_action_advice(self):
        block = HTML[HTML.index("function renderEtfFlow"):
                     HTML.index("async function loadEtfFlow")]
        self.assertNotIn("加仓", block)
        self.assertNotIn("减仓", block)

    def test_version_synced_in_four_places(self):
        self.assertIn('APP_VERSION = "v3.6.0"', APP)
        self.assertIn('<div class="es-ver">v3.6.0</div>', HTML)
        self.assertIn('<div class="es-date">2026-12-16</div>', HTML)
        self.assertIn('<span id="app-version">版本 v3.6.0 · 更新于 2026-12-16</span>',
                      HTML)
        self.assertIn("### v3.6.0（2026-12-16）", README)
        # Evolution + README list v3.6.0 above v3.5.0.
        self.assertLess(HTML.index('<div class="es-ver">v3.6.0</div>'),
                        HTML.index('<div class="es-ver">v3.5.0</div>'))
        self.assertLess(README.index("### v3.6.0"), README.index("### v3.5.0"))
        self.assertIn('<div class="es-ver">v3.5.0</div>', HTML)
        self.assertIn('<div class="es-date">2026-12-12</div>', HTML)
        self.assertIn("新增宽基资金动向：20 只宽基 ETF 净申购、F5 分位与 "
                      "A′/D 信号状态，盘中同进度量能", HTML)
        self.assertIn("### v3.5.0（2026-12-12）", README)
        self.assertIn("- 新增宽基资金动向：20 只宽基 ETF 净申购、F5 分位与 "
                      "A′/D 信号状态，盘中同进度量能。", README)
        # Evolution + README list v3.5.0 above v3.4.0.
        self.assertLess(HTML.index('<div class="es-ver">v3.5.0</div>'),
                        HTML.index('<div class="es-ver">v3.4.0</div>'))
        self.assertLess(README.index("### v3.5.0"), README.index("### v3.4.0"))


@unittest.skipUnless(shutil.which("node"), "node not available")
class TestEtfFlowRender(unittest.TestCase):
    def test_render_states_pending_baseline_and_empty(self):
        script = textwrap.dedent(r"""
            const fs = require("fs");
            const vm = require("vm");
            const assert = require("assert");
            const html = fs.readFileSync("static/index.html", "utf8");
            const start = html.indexOf("/* ---- market page");
            const end = html.indexOf("/* ---- modal + toast");
            assert(start >= 0 && end > start, "market JS block not found");
            const els = {};
            const fakeEl = () => ({ textContent: "", innerHTML: "", style: {},
              dataset: {}, classList: { toggle() {} } });
            const sandbox = {
              document: { querySelectorAll: () => [] },
              $: (id) => els[id] || (els[id] = fakeEl()),
              api: async () => ({}),
              fmtPct: (x) => String(x),
              esc: (x) => String(x ?? "").replace(/[&<>"']/g,
                c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])),
              console,
            };
            vm.createContext(sandbox);
            vm.runInContext(html.slice(start, end)
              + "\n;globalThis.__ef = { renderEtfFlow, efYi };", sandbox);
            const render = sandbox.__ef.renderEtfFlow;
            const series30 = Array.from({length: 30}, (_, i) => ({
              date: "2026-11-" + String(i + 1).padStart(2, "0"),
              net_flow: (i % 3 - 1) * 1e9,
            }));
            series30[29].date = "2026-12-11";
            const base = {
              date: "2026-12-11", coverage: 20, complete: true,
              pending_date: null, pending_coverage: null,
              net_flow: 179.87e8,
              top: { code: "560010", name: "中证1000ETF", net_flow: 55.38e8 },
              flow_5d: 342.01e8, f5: 0.0276, f5_pct: 77.2,
              hs300_5d: -0.004, hs300_20d: 0.012, state: "none",
              tail_ratio: 0.133, series30,
              same_progress: { ratio: 0.87, bucket: "10:35",
                               date: "2026-12-11", baseline_days: 20 },
            };
            const body = () => els["etf-flow-body"].innerHTML;

            render(base);
            assert.strictEqual(els["etf-flow-meta"].textContent, "12-11 · 20/20");
            assert(body().includes('badge neutral">无信号'), body());
            assert(body().includes("模型沉默"), body());
            assert(body().includes("+179.9亿"), body());
            assert(body().includes("中证1000ETF"), body());
            assert(body().includes("+55.4亿"), body());
            assert(body().includes("+342.0亿"), body());
            assert(body().includes("F5 <b>2.76%</b>"), body());
            assert(body().includes("250 日分位 <b>77.2</b>"), body());
            assert(body().includes("ef-pct-threshold"), body());
            assert(body().includes('ef-pct-mark" style="left:77.2%"'), body());
            assert(body().includes("0.87 倍"), body());
            assert(body().includes("12-11 10:35"), body());
            assert(body().includes("13.3%"), body());
            assert(body().includes("12-11 14:30 后"), body());
            assert.strictEqual((body().match(/<rect /g) || []).length, 30);
            assert(body().includes("<span>11-01</span>"), body());
            assert(body().includes("<span>12-11</span>"), body());

            render({ ...base, pending_date: "2026-12-12", pending_coverage: 5 });
            assert(body().includes("12-12 数据更新中（覆盖 5/20）"), body());
            assert.strictEqual(els["etf-flow-meta"].textContent, "12-11 · 20/20");

            render({ ...base, same_progress: { ratio: null, bucket: null,
              date: null, baseline_days: 7 } });
            assert(body().includes("基线攒数中（7/20 天）"), body());

            render({ ...base, state: "a_prime", hs300_5d: -0.042, f5_pct: 92.3 });
            assert(body().includes("A′ 底部信号触发"), body());
            assert(body().includes("沪深300五日 -4.2%"), body());
            assert(body().includes("F5分位 92.3"), body());
            assert(!body().includes("badge warning"), body());

            render({ ...base, state: "d_warn", hs300_20d: 0.091, f5_pct: 95.0 });
            assert(body().includes('badge warning">D 亢奋警告'), body());
            assert(body().includes("沪深300二十日 +9.1%"), body());
            assert(body().includes("F5分位 95.0"), body());

            render({ date: null, complete: false, pending_coverage: 3,
                     same_progress: { ratio: null, baseline_days: 0 },
                     series30: [] });
            assert(body().includes("数据准备中"), body());
            assert.strictEqual(els["etf-flow-meta"].textContent, "覆盖 3/20");

            assert.strictEqual(sandbox.__ef.efYi(-23.27e8), "-23.3亿");
            assert.strictEqual(sandbox.__ef.efYi(0), "0.0亿");
            console.log("etf-flow render ok");
        """)
        r = subprocess.run(["node", "-e", script], cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("etf-flow render ok", r.stdout)


if __name__ == "__main__":
    unittest.main()
