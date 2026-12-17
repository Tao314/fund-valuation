"""HK realtime quotes via Sina rt_hk prefix (2026-12-17).

Live evidence from sj2 09:49 CST: plain hk00939 stuck at the 09:20
auction print (9.875, -0.05%) while rt_hk00939 carried 09:49:28
(9.805, -0.76%), matching Tencent ifzq minute/qt. Tencent qt.gtimg.cn
HK is ~15min delayed (09:33 stamp at 09:49); Eastmoney push2delay
ulist 502s from sj2. So HK quotes request rt_hk##### first, plain
hk##### (delayed) second, Yahoo last.
"""
import unittest
from unittest.mock import patch

from tests._common import app, cn, frozen_time, FakeResp

RT_LINE = ('var hq_str_rt_hk00939="CCB,建设银行,9.875,9.880,9.875,9.740,'
           '9.805,-0.075,-0.759,9.800,9.805,380199282.630,38744008,6.791,'
           '0.000,10.485,7.002,2026/12/17,09:49:28,30|3,N|Y|Y";')
PLAIN_LINE = ('var hq_str_hk00939="CCB,建设银行,9.875,9.880,9.875,9.875,'
              '9.875,-0.005,-0.051,9.85000,9.87500,32469000,3288000,'
              '0.000,0.000,10.485,7.002,2026/12/17,09:20";')


class TestHkRealtimeQuotes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app._quote_cache.update(at=0.0, quotes={})

    def tearDown(self):
        app._quote_cache.update(at=0.0, quotes={})

    def test_request_symbol_mapping(self):
        self.assertEqual(app._sina_request_symbol("hk00939"), "rt_hk00939")
        self.assertEqual(app._sina_request_symbol("sh600000"), "sh600000")
        self.assertEqual(app._sina_request_symbol("gb_NVDA"), "gb_NVDA")

    async def test_rt_hk_requested_and_parsed_to_cache_key(self):
        calls = []

        async def fake(url, referer=None, timeout=10, headers=None):
            calls.append(url)
            assert "hq.sinajs.cn" in url
            return FakeResp(text=RT_LINE, content=RT_LINE.encode("gbk"))

        with patch.object(app, "upstream_get", fake), \
                frozen_time(cn(2026, 12, 17, 9, 50)):
            out = await app._refresh_quotes(["hk00939"])
        self.assertIn("list=rt_hk00939", calls[0])
        self.assertEqual(len(calls), 1)  # no plain/Yahoo fallback needed
        q = out["hk00939"]
        self.assertAlmostEqual(q["current"], 9.805)
        self.assertAlmostEqual(q["change_pct"], -0.759, places=2)
        self.assertEqual(q["quote_time"], "2026/12/17 09:49:28")

    async def test_rt_empty_falls_back_to_plain_hk(self):
        calls = []

        async def fake(url, referer=None, timeout=10, headers=None):
            calls.append(url)
            if "rt_hk00939" in url:
                return FakeResp(text='var hq_str_rt_hk00939="";',
                                content=b'var hq_str_rt_hk00939="";')
            return FakeResp(text=PLAIN_LINE,
                            content=PLAIN_LINE.encode("gbk"))

        with patch.object(app, "upstream_get", fake), \
                frozen_time(cn(2026, 12, 17, 9, 50)):
            out = await app._refresh_quotes(["hk00939"])
        self.assertIn("list=rt_hk00939", calls[0])
        self.assertIn("list=hk00939", calls[1])
        self.assertAlmostEqual(out["hk00939"]["current"], 9.875)
