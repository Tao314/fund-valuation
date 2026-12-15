"""Realtime trends primary (Tencent ifzq) + Sina quote chunking.

2026-12-15: Eastmoney trends2 unreachable from s-sj2, Yahoo A/HK
minute data lags ~15min, TRENDS_TTL was 300s -> intraday curve
lagged 15-20min. Tencent ifzq minute data is realtime for A/HK
(verified live: HK last point 11:33 at 11:32 Beijing, pre_close in
qt[4]) and becomes the primary for A/HK today; Eastmoney backup,
Yahoo last. Sina hq quotes are chunked at SINA_QUOTE_CHUNK symbols
per request so a ~900-symbol URL cannot truncate HK/US into the
delayed Yahoo fallback. HTTP layer (upstream_get) is stubbed with
recorded-shape payloads; parsing/ordering logic runs for real.
"""
import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tests._common import CN_TZ, FakeResp, app, cn

_TMPDIR = None


def setUpModule():
    global _TMPDIR
    _TMPDIR = tempfile.TemporaryDirectory()
    patch.object(app, "DB_PATH", Path(_TMPDIR.name) / "test.db").start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _today():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


def _tencent_body(code, date_compact, pre_close="1539.80"):
    rows = [f"09{30 + i:02d} {1535.0 + i:.2f} {1000 + i} {1000000 + i}.00"
            for i in range(12)]
    qt = ["1", "name", code, "1546.00", pre_close] + ["0"] * 26
    return json.dumps({"code": 0, "msg": "", "data": {code: {
        "data": {"data": rows, "date": date_compact},
        "qt": {code: qt}}}})


class TestTencentTrendsParse(unittest.TestCase):
    def _fetch(self, secid, date_str, body):
        async def fake_get(url, **kw):
            # Bare host only: web.ifzq.gtimg.cn is WAF-blocked (501)
            # from s-sj2 (2026-12-15), bare ifzq serves the same shape.
            self.assertIn("https://ifzq.gtimg.cn/", url)
            self.assertNotIn("web.ifzq", url)
            return FakeResp(text=body, content=body.encode())
        with patch.object(app, "upstream_get", fake_get):
            return asyncio.run(app._fetch_tencent_trends(secid, date_str))

    def test_a_share_rows_and_pre_close(self):
        out = self._fetch("1.600519", "2026-12-15",
                          _tencent_body("sh600519", "20261215"))
        self.assertEqual(out["pre_close"], 1539.80)
        self.assertEqual(len(out["points"]), 12)
        ts0 = int(cn(2026, 12, 15, 9, 30).timestamp())
        self.assertEqual(out["points"][0], [ts0, 1535.0])
        self.assertEqual(out["points"][-1][1], 1546.0)

    def test_hk_rows(self):
        out = self._fetch("116.00700", "2026-12-15",
                          _tencent_body("hk00700", "20261215", "351.200"))
        self.assertEqual(out["pre_close"], 351.2)
        self.assertEqual(len(out["points"]), 12)

    def test_stale_session_date_rejected(self):
        # Weekend: Tencent still serves Friday rows; serving them
        # under Saturday's date would misdate every point.
        out = self._fetch("1.600519", "2026-12-12",
                          _tencent_body("sh600519", "20261211"))
        self.assertIsNone(out)


class TestTrendsSourceOrder(unittest.TestCase):
    def setUp(self):
        app._trends_fail_until.clear()
        with app.db() as conn:
            conn.execute("DELETE FROM stock_trends_cache")

    def test_a_share_today_tencent_primary_no_eastmoney(self):
        today = _today()
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            if "ifzq" in url:
                body = _tencent_body("sh600519", today.replace("-", ""))
                return FakeResp(text=body, content=body.encode())
            raise AssertionError(f"unexpected upstream: {url}")

        with patch.object(app, "upstream_get", fake_get):
            out = asyncio.run(app.fetch_stock_trends("1.600519", today))
        self.assertEqual(len(out["points"]), 12)
        self.assertEqual(len(calls), 1)
        self.assertIn("ifzq", calls[0])

    def test_a_share_tencent_fail_eastmoney_backup(self):
        today = _today()
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            if "ifzq" in url:
                raise RuntimeError("boom")
            body = json.dumps({"data": {"preClose": 10.0, "trends": [
                f"{today} 09:30,10.0,10.1,10.2,9.9,100,1000,10.05",
                f"{today} 09:31,10.1,10.2,10.3,10.0,100,1000,10.15"]}})
            return FakeResp(text=body, content=body.encode())

        with patch.object(app, "upstream_get", fake_get):
            out = asyncio.run(app.fetch_stock_trends("1.600519", today))
        self.assertEqual(len(out["points"]), 2)
        self.assertIn("ifzq", calls[0])
        self.assertIn("eastmoney", calls[1])

    def test_us_keeps_eastmoney_then_yahoo(self):
        today = _today()
        calls = []
        ts = int(cn(2026, 12, 15, 22, 30).timestamp())

        async def fake_get(url, **kw):
            calls.append(url)
            if "eastmoney" in url:
                raise RuntimeError("throttled")
            if "yahoo" in url:
                body = json.dumps({"chart": {"result": [{
                    "meta": {"chartPreviousClose": 127.53},
                    "timestamp": [ts, ts + 60],
                    "indicators": {"quote": [{"close": [123.6, 123.8]}]},
                }]}})
                return FakeResp(text=body, content=body.encode())
            raise AssertionError(f"unexpected upstream: {url}")

        with patch.object(app, "upstream_get", fake_get):
            out = asyncio.run(app.fetch_stock_trends("105.NVDA", today))
        self.assertEqual(out["pre_close"], 127.53)
        self.assertFalse(any("ifzq" in u for u in calls))

    def test_trends_ttl_60_in_trading_window(self):
        self.assertEqual(app.TRENDS_TTL, 60)
        self.assertEqual(app._trends_ttl(cn(2026, 12, 15, 10, 0)), 60)
        self.assertEqual(app._trends_ttl(cn(2026, 12, 13, 10, 0)),
                         app.TRENDS_TTL_OFF)  # Sunday


class TestSinaQuoteChunking(unittest.TestCase):
    def test_450_symbols_three_requests_all_parsed(self):
        syms = [f"sh{600000 + i}" for i in range(450)]
        urls = []
        today = _today()

        async def fake_get(url, **kw):
            urls.append(url)
            asked = url.split("list=", 1)[1].split(",")
            lines = []
            for s in asked:
                fields = ["name", "10.0", "9.9", "10.1"] + ["0"] * 26 \
                    + [today, "11:30:00"]
                lines.append(f'var hq_str_{s}="{",".join(fields)}";')
            text = "\n".join(lines)
            return FakeResp(text=text, content=text.encode("gbk"))

        app._quote_cache.update(at=0, quotes={})
        with patch.object(app, "upstream_get", fake_get):
            out = asyncio.run(app._refresh_quotes(syms))
        self.assertEqual(len(urls), 3)
        for u in urls:
            self.assertLessEqual(len(u.split("list=", 1)[1].split(",")),
                                 app.SINA_QUOTE_CHUNK)
        self.assertEqual(len(out), 450)
        self.assertAlmostEqual(out["sh600000"]["current"], 10.1)


if __name__ == "__main__":
    unittest.main()


class TestTrendsConcurrency(unittest.TestCase):
    def test_trends_semaphore_wide_enough_for_cold_curve(self):
        self.assertGreaterEqual(app._trends_sem._value, 10)
