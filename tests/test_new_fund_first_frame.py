"""Newly added fund first frame (2026-12-24 008998).

Optimistic placeholder has no holdings/NAV: deriving market status from
empty holdings read 已收盘 mid-session, rows said 估值暂不可用, and the
merged curve (separate cycle) painted with a data-span axis while the
card had no estimate. Placeholder/backend-warming funds must paint
更新中, draw no curve, and quick-add must pull the real estimate at once.
"""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HTML = (REPO_ROOT / "static" / "index.html").read_text()
APP = (REPO_ROOT / "app.py").read_text()

NODE = """const fs = require("fs");
const html = fs.readFileSync(__HTML_PATH__, "utf8");
function fn(name) {
  const s = html.indexOf("function " + name);
  const e = html.indexOf("\\n}\\n", s) + 3;
  return html.slice(s, e);
}
global.CN_HOLIDAYS = new Set(); global.US_HOLIDAYS = new Set(); global.US_EARLY_CLOSE = new Set();
eval(["marketOfCode","etParts","etDateStr","todayStr","marketSession","fundMarketStatus","sparklineHtml"].map(fn).join("\\n"));
global.historySeries = { "008998": [[1798080000, 5.0], [1798080600, 11.45]] };
global.historyUpdating = false;
const pending = { fund_code: "008998", holdings: [], _pending: true, warming: true, est_change_pct: null };
const noon = new Date(2026, 11, 24, 10, 50);
console.log(JSON.stringify({
  status: fundMarketStatus(pending, noon),
  spark: sparklineHtml(pending, false, false),
}));
"""


class TestNewFundFirstFrame(unittest.TestCase):
    def test_pending_status_and_curve_in_node(self):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(NODE.replace("__HTML_PATH__", json.dumps(str(REPO_ROOT / "static" / "index.html"))))
            path = f.name
        try:
            env = dict(os.environ, TZ="Asia/Shanghai")
            r = subprocess.run(["node", path], capture_output=True, text=True, env=env, timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip())
        self.assertEqual(out["status"]["label"], "更新中")
        self.assertEqual(out["status"]["session"], "updating")
        self.assertIn("更新中", out["spark"])
        self.assertNotIn("polyline", out["spark"])
        self.assertNotIn("11.45", out["spark"])

    def test_placeholder_and_quick_add_wiring(self):
        self.assertIn("_pending: true, warming: true", HTML)
        m = re.search(r"async function catQuickAdd\(.*?\n\}\n", HTML, re.S)
        self.assertIsNotNone(m)
        self.assertIn("loadEstimates()", m.group(0))
        self.assertIn("estReloadQueued", HTML)
        self.assertIn("pendingFund", HTML)

    def test_backend_warming_and_detail_holdings(self):
        self.assertIn('"warming": warming', APP)
        self.assertIn('"est_warming": est.get("warming", False)', APP)
        self.assertIn('"holdings": est.get("holdings") or []', APP)
        self.assertIn("holdings: d.holdings || []", HTML)

    def test_holdings_pending_poll(self):
        self.assertIn("holdPendingTries", HTML)
        self.assertIn("净值更新中", HTML)


if __name__ == "__main__":
    unittest.main()
