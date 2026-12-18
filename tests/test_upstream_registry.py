"""上游接口统一管理（2026-12-18）：登记表完整性、push2 系静默/试探/
低频接回、预算与并发、熔断、失败率自动降速、管理页状态区。"""
import asyncio
import time
import unittest
from unittest.mock import patch

from tests._common import app
import upstream_registry as reg

mgr = reg.manager
PUSH2_URL = "https://push2.eastmoney.com/api/qt/clist/get?pn=1"
PUSH2HIS_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
                "?secid=1.600519")
PUSH2DELAY_URL = "https://push2delay.eastmoney.com/api/qt/ulist.np/get?secids=176.7203"
LSJZ_URL = ("https://api.fund.eastmoney.com/f10/lsjz"
            "?fundCode=000001&pageIndex=1&pageSize=2")


class RegistryTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_persist = mgr._persist
        self.persisted = []
        mgr.set_persist(lambda state: self.persisted.append(state))
        mgr.reset_for_tests()

    def tearDown(self):
        mgr.reset_for_tests()
        mgr.set_persist(self._saved_persist)


class TestCatalog(RegistryTestCase):
    def test_every_spec_grouped_once_with_budget(self):
        grouped = [k for _g, keys in reg.SOURCE_GROUPS for k in keys]
        self.assertEqual(sorted(grouped), sorted(reg.SOURCE_KEYS))
        self.assertEqual(len(grouped), len(set(grouped)))
        for spec in reg.SPECS:
            self.assertGreater(spec.per_min, 0, spec.key)
            self.assertGreater(spec.concurrency, 0, spec.key)
            self.assertTrue(spec.name and spec.purpose, spec.key)

    def test_classify_covers_all_call_sites(self):
        cases = {
            "https://fund.eastmoney.com/js/fundcode_search.js": "em_fundcode",
            "https://www.cifm.com/fund/968061/": "cifm_isin",
            "https://api.ocr.space/parse/image": "ocrspace",
            PUSH2_URL: "em_sector_flow",
            PUSH2HIS_URL: "em_kline_his",
            PUSH2DELAY_URL: "em_ulist",
            LSJZ_URL: "em_nav",
            "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh600519":
                "tencent",
            "https://guba.eastmoney.com/list,600519.html": "baro_eastmoney",
            "https://guba.sina.cn/api/?x=1": "baro_sina",
            "https://c.10jqka.com.cn/x": "baro_ths",
            "https://www.tgb.cn/quotes/600519": "baro_taoguba",
        }
        for url, key in cases.items():
            self.assertEqual(reg.classify(url), key, url)
            self.assertIn(key, reg.SPEC_BY_KEY)

    def test_tencent_daily_payload_not_recorded_as_failure(self):
        class Resp:
            content = b'{"data":{"sh600519":{"qfqday":[["2026-12-17",1,2]]}}}'
            text = content.decode()

            def json(self):
                import json
                return json.loads(self.text)
        ok, _ = app._validate_upstream_payload(
            "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh600519",
            Resp())
        self.assertTrue(ok)


class TestPush2Silence(RegistryTestCase):
    def test_push2_family_silenced_lsjz_unaffected(self):
        for url in (PUSH2_URL, PUSH2HIS_URL, PUSH2DELAY_URL):
            with self.assertRaises(reg.UpstreamSuppressed) as cm:
                mgr.acquire_sync(reg.classify(url), url, max_wait=0)
            self.assertIn("silenced", str(cm.exception))
        # lsjz 净值不受影响
        ticket = mgr.acquire_sync("em_nav", LSJZ_URL, max_wait=0)
        mgr.release(ticket)
        # 静默状态已落库（persist 回调收到 7 天期）
        self.assertTrue(self.persisted)
        state = self.persisted[-1]["em_push"]
        self.assertEqual(state["state"], "silenced")
        self.assertAlmostEqual(state["until"] - state["since"],
                               7 * 86400, delta=5)
        # 管理快照：push2 系源显示静默，lsjz 不显示
        snap = {r["key"]: r for r in mgr.snapshot()}
        for key in ("em_trends", "em_ulist", "em_kline", "em_kline_his",
                    "em_sector_flow"):
            self.assertEqual(snap[key]["health"], "静默", key)
            self.assertIsNotNone(snap[key]["silence_until"], key)
        self.assertIsNone(snap["em_nav"]["silence_state"])

    def _expire_silence(self):
        mgr.acquire_sync("em_nav", LSJZ_URL, max_wait=0)  # ensure state
        mgr._silence["em_push"]["until"] = time.time() - 1

    def test_probe_single_flight_then_resilence_on_failure(self):
        with self.assertRaises(reg.UpstreamSuppressed):
            mgr.acquire_sync("em_sector_flow", PUSH2_URL, max_wait=0)
        self._expire_silence()
        probe = mgr.acquire_sync("em_sector_flow", PUSH2_URL, max_wait=0)
        self.assertTrue(probe.probe)
        # 试探在途时其余请求仍抑制（单发）
        with self.assertRaises(reg.UpstreamSuppressed):
            mgr.acquire_sync("em_kline_his", PUSH2HIS_URL, max_wait=0)
        mgr.record("em_sector_flow", False, "HTTP 502", probe)
        mgr.release(probe)
        # 试探失败 -> 再静默 7 天
        with self.assertRaises(reg.UpstreamSuppressed) as cm:
            mgr.acquire_sync("em_sector_flow", PUSH2_URL, max_wait=0)
        self.assertIn("silenced", str(cm.exception))
        until = mgr._silence["em_push"]["until"]
        self.assertAlmostEqual(until - time.time(), 7 * 86400, delta=60)

    def test_probe_success_probation_low_rate_then_normal(self):
        with self.assertRaises(reg.UpstreamSuppressed):
            mgr.acquire_sync("em_sector_flow", PUSH2_URL, max_wait=0)
        self._expire_silence()
        probe = mgr.acquire_sync("em_kline_his", PUSH2HIS_URL, max_wait=0)
        mgr.record("em_kline_his", True, ticket=probe)
        mgr.release(probe)
        snap = {r["key"]: r for r in mgr.snapshot()}
        self.assertEqual(snap["em_kline_his"]["health"], "低频接回")
        self.assertEqual(snap["em_kline_his"]["eff_per_min"], 6)
        self.assertEqual(snap["em_kline_his"]["eff_concurrency"], 1)
        # 低频接回期间连续失败 3 次 -> 再静默
        for _ in range(3):
            t = mgr.acquire_sync("em_kline_his", PUSH2HIS_URL, max_wait=0)
            mgr.record("em_kline_his", False, "HTTP 502", t)
            mgr.release(t)
        with self.assertRaises(reg.UpstreamSuppressed):
            mgr.acquire_sync("em_kline_his", PUSH2HIS_URL, max_wait=0)


class TestBudgetBreakerAdapt(RegistryTestCase):
    def test_per_minute_budget(self):
        # em_fundcode 预算 2/分钟：突发 2 次后抑制（不等待时）
        for _ in range(2):
            mgr.release(mgr.acquire_sync("em_fundcode", max_wait=0))
        with self.assertRaises(reg.UpstreamSuppressed):
            mgr.acquire_sync("em_fundcode", max_wait=0)

    def test_concurrency_cap(self):
        tickets = [mgr.acquire_sync("ipapi", max_wait=0) for _ in range(2)]
        with self.assertRaises(reg.UpstreamSuppressed):
            mgr.acquire_sync("ipapi", max_wait=0)
        for t in tickets:
            mgr.release(t)
        mgr.release(mgr.acquire_sync("ipapi", max_wait=0))

    def test_breaker_and_reset(self):
        for _ in range(3):
            mgr.record("sina", False, "boom")
        self.assertTrue(mgr.breaker_open("sina"))
        with self.assertRaises(reg.UpstreamSuppressed) as cm:
            mgr.acquire_sync("sina", "https://hq.sinajs.cn/list=sh600000",
                             max_wait=0)
        self.assertIn("circuit open", str(cm.exception))
        mgr.note_breaker("sina", True)
        self.assertFalse(mgr.breaker_open("sina"))

    def test_tencent_breaker_override_from_registry(self):
        spec = reg.SPEC_BY_KEY["tencent"]
        self.assertEqual((spec.breaker_fails, spec.breaker_secs), (12, 15))
        self.assertEqual(spec.concurrency, 4)
        self.assertGreaterEqual(spec.per_min, 93)  # 实测约 93/分钟

    def test_failure_rate_auto_throttle_and_recovery(self):
        for _ in range(4):
            mgr.record("sina", False, "throttled")
        snap = {r["key"]: r for r in mgr.snapshot()}
        self.assertEqual(snap["sina"]["throttle_level"], 1)
        self.assertEqual(snap["sina"]["eff_per_min"],
                         reg.SPEC_BY_KEY["sina"].per_min // 2)
        self.assertEqual(snap["sina"]["health"], "熔断")  # 熔断优先展示
        # 恢复：冷却期过后连续成功逐级回升
        mgr._throttle["sina"]["changed_at"] = time.time() - 61
        mgr.note_breaker("sina", True)
        for _ in range(10):
            mgr.record("sina", True)
        snap = {r["key"]: r for r in mgr.snapshot()}
        self.assertEqual(snap["sina"]["throttle_level"], 0)
        self.assertEqual(snap["sina"]["eff_per_min"],
                         reg.SPEC_BY_KEY["sina"].per_min)


class TestUpstreamGetIntegration(RegistryTestCase):
    def test_silenced_push2_never_hits_network(self):
        calls = []

        class Client:
            async def get(self, url, headers=None, timeout=None):
                calls.append(url)
                raise AssertionError("network must not be touched")
        with patch.object(app, "_http_client", lambda: Client()):
            with self.assertRaises(reg.UpstreamSuppressed):
                asyncio.run(app.upstream_get(PUSH2_URL))
        self.assertEqual(calls, [])
        # 抑制不记失败
        self.assertEqual((mgr.stats.get("em_sector_flow") or {})
                         .get("fail", 0), 0)

    def test_barometer_suppressed_fast_fail(self):
        from barometer import fetchers
        for _ in range(3):
            mgr.record("baro_sina", False, "boom")
        with patch.object(fetchers.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(RuntimeError):
                fetchers.request_text("https://guba.sina.cn/api/?x=1",
                                      "sina", attempts=2)
        urlopen.assert_not_called()


class TestAdminSurface(RegistryTestCase):
    def test_snapshot_fields_and_frontend_markers(self):
        snap = mgr.snapshot()
        self.assertEqual(len(snap), len(reg.SPECS))
        for row in snap:
            for field in ("budget_per_min", "eff_per_min", "used_last_min",
                          "health", "breaker_until", "silence_state",
                          "last_ok", "last_fail", "last_error"):
                self.assertIn(field, row, (row["key"], field))
        html = (app.STATIC_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="upstream-sources"', html)
        self.assertIn("上游接口", html)
        self.assertIn("function renderUpstreamSources()", html)


if __name__ == "__main__":
    unittest.main()
