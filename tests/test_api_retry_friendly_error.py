"""Frontend fetch failure UX (2026-12-17).

Safari surfaced a raw English "Load failed" under the estimates list
after a transient fetch failure (service restart window). Reads now
retry twice with growing delays, writes never replay blindly, and no
raw English error message is shown anywhere: server Chinese detail is
kept, everything else becomes a plain Chinese hint.
"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

NODE_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const html = fs.readFileSync("static/index.html", "utf8");
const start = html.indexOf("// Browser/network failures");
const end = html.indexOf("function setErr");
assert(start >= 0 && end > start, "api retry block not found");
const delays = [];
const sandbox = {
  console,
  setTimeout: (fn, ms) => { delays.push(ms); fn(); return 0; },
  fetch: async () => { throw new Error("Load failed"); },
};
vm.createContext(sandbox);
vm.runInContext(html.slice(start, end) +
  ";globalThis.__x = { api, friendlyError };", sandbox);
const { api, friendlyError } = sandbox.__x;
const okResp = (data) => ({ ok: true, status: 200, json: async () => data });
const errResp = (status, detail) => ({
  ok: false, status, json: async () => ({ detail }),
});

(async () => {
  // GET: two network failures then success; retry hint fires twice,
  // delays grow.
  let calls = 0; const hints = [];
  sandbox.fetch = async () => {
    calls++;
    if (calls < 3) throw new Error("Load failed");
    return okResp({ funds: [] });
  };
  const data = await api("/api/estimates",
    { onRetry: (n) => hints.push(n) });
  assert.deepStrictEqual(data, { funds: [] });
  assert.strictEqual(calls, 3);
  assert.deepStrictEqual(hints, [1, 2]);
  assert.deepStrictEqual(delays, [600, 1500]);

  // GET: persistent failure -> Chinese hint, never "Load failed".
  calls = 0;
  sandbox.fetch = async () => { calls++; throw new Error("Load failed"); };
  await assert.rejects(api("/api/estimates"),
    (e) => e.message === "网络异常，点刷新重试");
  assert.strictEqual(calls, 3);

  // GET: transient 502 (restart window) retries too.
  calls = 0;
  sandbox.fetch = async () => {
    calls++;
    return calls < 2 ? errResp(502, "") : okResp({ ok: 1 });
  };
  assert.deepStrictEqual(await api("/api/market"), { ok: 1 });
  assert.strictEqual(calls, 2);

  // 401 with Chinese detail: no retry, message preserved (login flow
  // keys off it).
  calls = 0;
  sandbox.fetch = async () => { calls++; return errResp(401, "请先登录"); };
  await assert.rejects(api("/api/me"),
    (e) => e.message === "请先登录");
  assert.strictEqual(calls, 1);

  // Writes never replay: one attempt, Chinese hint.
  calls = 0;
  sandbox.fetch = async () => { calls++; throw new Error("Failed to fetch"); };
  await assert.rejects(api("/api/watchlist", { method: "POST" }),
    (e) => e.message === "网络异常，请稍后重试");
  assert.strictEqual(calls, 1);

  // friendlyError mapping.
  assert.strictEqual(friendlyError(new Error("Load failed")),
    "网络异常，请稍后重试");
  assert.strictEqual(friendlyError(new Error("基金已在自选中")),
    "基金已在自选中");
  assert.strictEqual(friendlyError(new Error("请求失败 503")),
    "网络异常，请稍后重试");
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "node not available")
class TestApiRetryFriendlyError(unittest.TestCase):
    def test_retry_and_friendly_error_behavior(self):
        r = subprocess.run(["node", "-e", NODE_SCRIPT], cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ok", r.stdout)

    def test_no_raw_error_message_displayed(self):
        # Direct-display patterns only; e.message inspection such as
        # includes("已在") / includes("登录") stays legitimate.
        for pat in (r"\.textContent = (?:e|err)\.message",
                    r"esc\((?:e|err)\.message\)",
                    r"set(?:Admin)?Err\((?:e|err)\.message\)",
                    r"r\.error = e\.message"):
            self.assertIsNone(re.search(pat, HTML), pat)
        self.assertNotIn("Load failed", HTML)

    def test_estimates_retry_hint_and_clear_on_success(self):
        self.assertIn('onRetry: () => setErr("加载失败，正在重试…")', HTML)
        self.assertIn('setErr(friendlyError(e, "网络异常，点刷新重试"))', HTML)
        # Success path clears the hint.
        load = HTML[HTML.index("async function loadEstimates()"):]
        self.assertIn('setErr("");', load[:2000])


if __name__ == "__main__":
    unittest.main()
