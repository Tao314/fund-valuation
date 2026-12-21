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
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests._common import CN_TZ, FakeResp, app, cn

_TMPDIR = None


def setUpModule():
    # 东财 trends2 兜底顺序测的是非静默期行为；push2 系静默
    # （2026-12-18）本身见 test_upstream_registry。
    os.environ["FUND_UPSTREAM_SILENCE_OFF"] = "1"
    global _TMPDIR
    _TMPDIR = tempfile.TemporaryDirectory()
    patch.object(app, "DB_PATH", Path(_TMPDIR.name) / "test.db").start()
    app.init_db()


def tearDownModule():
    os.environ.pop("FUND_UPSTREAM_SILENCE_OFF", None)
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

        with patch.object(app, "upstream_get", fake_get), \
                patch.object(app, "_TENCENT_TRENDS_RETRY_BACKOFF", 0):
            out = asyncio.run(app.fetch_stock_trends("1.600519", today))
        self.assertEqual(len(out["points"]), 2)
        # Tencent gets one retry before Eastmoney backup.
        self.assertIn("ifzq", calls[0])
        self.assertIn("ifzq", calls[1])
        self.assertIn("eastmoney", calls[2])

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

    def test_trends_ttl_is_rotation_cycle(self):
        # 2026-12-18 mechanism: base trends refresh by rotation
        # (1/15 slice per 60s tick since 2026-12-21) and own minute points
        # fill the tail, so the DB cache TTL is the rotation cycle
        # itself -- page reads never refetch per holding on open.
        self.assertEqual(app.TRENDS_TTL, 900)
        self.assertEqual(app._trends_ttl(cn(2026, 12, 15, 10, 0)), 900)
        self.assertEqual(app._warm_interval(cn(2026, 12, 15, 10, 0)), 60)
        self.assertEqual(
            app._warm_interval(cn(2026, 12, 15, 10, 0))
            * app._TRENDS_ROTATION_SLICES,
            app.TRENDS_TTL)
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



class _FakeHTTPError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.response = type("R", (), {"status_code": status})()


class TestTencentRateLimitRetry(unittest.TestCase):
    def test_retry_once_then_success_with_log(self):
        today = _today()
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            if len(calls) == 1:
                raise _FakeHTTPError(501)
            body = _tencent_body("sh600519", today.replace("-", ""))
            return FakeResp(text=body, content=body.encode())

        out_io = io.StringIO()
        with patch.object(app, "upstream_get", fake_get), \
                patch.object(app, "_TENCENT_TRENDS_RETRY_BACKOFF", 0), \
                contextlib.redirect_stdout(out_io):
            out = asyncio.run(app._fetch_tencent_trends("1.600519", today))
        self.assertEqual(len(out["points"]), 12)
        self.assertEqual(len(calls), 2)
        log = out_io.getvalue()
        self.assertIn("tencent attempt 1/2 failed", log)
        self.assertIn("_FakeHTTPError", log)
        self.assertIn("status=501", log)

    def test_retry_exhausted_returns_none(self):
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            raise _FakeHTTPError(501)

        out_io = io.StringIO()
        with patch.object(app, "upstream_get", fake_get), \
                patch.object(app, "_TENCENT_TRENDS_RETRY_BACKOFF", 0), \
                contextlib.redirect_stdout(out_io):
            out = asyncio.run(
                app._fetch_tencent_trends("1.600519", _today()))
        self.assertIsNone(out)
        self.assertEqual(len(calls), 2)
        self.assertIn("attempt 2/2 failed", out_io.getvalue())

    def test_circuit_open_not_retried(self):
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            raise app._upstream_reg.UpstreamSuppressed(
                "tencent", "circuit open")

        with patch.object(app, "upstream_get", fake_get), \
                patch.object(app, "_TENCENT_TRENDS_RETRY_BACKOFF", 0), \
                contextlib.redirect_stdout(io.StringIO()):
            out = asyncio.run(
                app._fetch_tencent_trends("1.600519", _today()))
        self.assertIsNone(out)
        self.assertEqual(len(calls), 1)

    def test_tencent_concurrency_capped_at_four(self):
        # 并发上限在登记表 tencent 一行（4），由 upstream_get 统一放行；
        # mock HTTP client 层才能测到真实 gate（mock upstream_get 会绕过）。
        today = _today()
        state = {"active": 0, "peak": 0}
        app._upstream_manager.reset_for_tests()

        class FakeClient:
            async def get(self, url, headers=None, timeout=None):
                code = url.split("code=", 1)[1]
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                await asyncio.sleep(0.05)
                state["active"] -= 1
                body = _tencent_body(code, today.replace("-", ""))
                return FakeResp(text=body, content=body.encode())

        async def run_all():
            return await asyncio.gather(*[
                app._fetch_tencent_trends(f"1.6005{i:02d}", today)
                for i in range(12)])

        try:
            with patch.object(app, "_http_client", lambda: FakeClient()), \
                    contextlib.redirect_stdout(io.StringIO()):
                outs = asyncio.run(run_all())
        finally:
            app._upstream_manager.reset_for_tests()
        self.assertTrue(all(o and len(o["points"]) == 12 for o in outs))
        self.assertLessEqual(state["peak"], 4)
        self.assertEqual(
            app._upstream_reg.SPEC_BY_KEY["tencent"].concurrency, 4)
        self.assertEqual(app._trends_warm_sem._value, 4)

    def test_tencent_breaker_threshold_and_short_window(self):
        app._upstream_breaker.clear()
        try:
            for _ in range(11):
                app._breaker_note("tencent", False)
            self.assertFalse(app._breaker_open("tencent"))
            app._breaker_note("tencent", False)
            self.assertTrue(app._breaker_open("tencent"))
            import time as _time
            self.assertLessEqual(
                app._upstream_breaker["tencent"]["open_until"]
                - _time.time(), 15)
        finally:
            app._upstream_breaker.clear()

    def test_concurrent_same_secid_singleflight(self):
        today = _today()
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            await asyncio.sleep(0.05)
            body = _tencent_body("sh600519", today.replace("-", ""))
            return FakeResp(text=body, content=body.encode())

        async def run_both():
            return await asyncio.gather(
                app.fetch_stock_trends("1.600519", today),
                app.fetch_stock_trends("1.600519", today))

        app._trends_fail_until.clear()
        with app.db() as conn:
            conn.execute("DELETE FROM stock_trends_cache")
        with patch.object(app, "upstream_get", fake_get), \
                contextlib.redirect_stdout(io.StringIO()):
            a, b = asyncio.run(run_both())
        self.assertEqual(len(calls), 1)
        self.assertEqual(a, b)


class TestTrendsRotationScope(unittest.TestCase):
    def test_rotation_covers_all_tracked_funds_in_slices(self):
        # 2026-12-18: the active-users-only warm is replaced by a
        # rotation over every tracked fund (watchlist union
        # holdings, idle users included). One tick force-refreshes
        # one strided slice; _TRENDS_ROTATION_SLICES ticks cover it.
        now = datetime.now(timezone.utc)
        with app.db() as conn:
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM user_funds")
            conn.execute("DELETE FROM user_holdings")
            conn.execute("DELETE FROM users")
            for uid in (1, 2):
                conn.execute(
                    "INSERT INTO users(id, username, password_hash,"
                    " created_at) VALUES(?,?,?,?)",
                    (uid, f"u{uid}", "x", "2026-01-01"))
                conn.execute(
                    "INSERT INTO user_funds(user_id, fund_code, fund_name,"
                    " sort_order, created_at) VALUES(?,?,?,?,?)",
                    (uid, f"00000{uid}", f"fund{uid}", 0, "2026-01-01"))
            # Holdings-only fund (nobody watches it): still tracked.
            conn.execute(
                "INSERT INTO user_holdings(user_id, fund_code, buy_date,"
                " shares, cost_amount, created_at, updated_at)"
                " VALUES(2,'000003','2026-01-01','100','100',"
                "'2026-01-01','2026-01-01')")
            conn.execute(
                "INSERT INTO sessions(token, user_id, created_at,"
                " last_seen_at) VALUES('ta',1,'2026-01-01',?)",
                (now.isoformat(),))
            conn.execute(
                "INSERT INTO sessions(token, user_id, created_at,"
                " last_seen_at) VALUES('tb',2,'2026-01-01',?)",
                ((now - timedelta(hours=2)).isoformat(),))

        warmed = []
        stock_warmed = []
        holding_by_fund = {"000001": "600519", "000002": "000001",
                           "000003": "000002"}

        async def fake_holdings(code):
            return {"holdings": [{
                "code": holding_by_fund[code],
                "weight": 10.0, "name": "x", "market": None}]}

        async def fake_mmap(code):
            return {}

        async def fake_holding_trends(code, mmap, date_str, name, market,
                                      force=False):
            warmed.append((code, force))
            return {"pre_close": 1.0, "points": [[1, 1.0]]}

        async def fake_stock_trends(secid, date_str, force=False, **kw):
            stock_warmed.append((secid, force))
            return {"pre_close": 1.0, "points": [[1, 1.0]]}

        saved_cursor = app._trends_rotation_cursor
        app._trends_rotation_cursor = 0
        try:
            with patch.object(app, "_in_trading_window",
                              lambda now=None: True), \
                    patch.object(app, "fetch_holdings", fake_holdings), \
                    patch.object(app, "fetch_stock_market_map", fake_mmap), \
                    patch.object(app, "fetch_holding_trends",
                                 fake_holding_trends), \
                    patch.object(app, "fetch_stock_trends",
                                 fake_stock_trends), \
                    contextlib.redirect_stdout(io.StringIO()):
                outs = [asyncio.run(
                    app._trends_warm_once(now=cn(2026, 11, 24, 10, 0)))
                    for _ in range(app._TRENDS_ROTATION_SLICES)]
        finally:
            app._trends_rotation_cursor = saved_cursor
            with app.db() as conn:
                conn.execute("DELETE FROM sessions")
                conn.execute("DELETE FROM user_funds")
                conn.execute("DELETE FROM user_holdings")
                conn.execute("DELETE FROM users")
        # Every tick: all 3 tracked funds in scope (idle + holdings-
        # only included), exactly one slice refreshed.
        for out in outs:
            self.assertEqual(out["funds"], 3)
            self.assertFalse(out["skipped"])
            self.assertLessEqual(out["secids"], out["total_secids"])
        self.assertEqual([o["slice"] for o in outs], list(range(app._TRENDS_ROTATION_SLICES)))
        # All ticks cover each holding exactly once, always forced.
        self.assertEqual(sorted(c for c, _f in warmed),
                         ["000001", "000002", "600519"])
        self.assertTrue(all(f for _c, f in warmed))
        # Bond-proxy secids ride the same rotation, also forced.
        self.assertTrue(stock_warmed)
        self.assertTrue(all(f for _s, f in stock_warmed))


if __name__ == "__main__":
    unittest.main()


class TestTrendsConcurrency(unittest.TestCase):
    def test_trends_semaphore_wide_enough_for_cold_curve(self):
        self.assertGreaterEqual(app._trends_sem._value, 10)


class TestEarlySessionCurve(unittest.TestCase):
    """2026-12-16: curve empty at 09:49, appeared 09:53, then lagged
    minutes. Causes: Tencent payloads with <10 points (first ~10min
    of the session) were rejected, and an all-empty series sat in the
    SWR cache for the full TTL while the page polled every 60s."""

    def test_tencent_five_points_early_session_accepted(self):
        rows = [f"093{i} {1535.0 + i:.2f} 1000 1000000.00"
                for i in range(5)]
        qt = ["1", "name", "sh600519", "1539.00", "1539.80"] + ["0"] * 26
        body = json.dumps({"code": 0, "msg": "", "data": {"sh600519": {
            "data": {"data": rows, "date": "20261216"},
            "qt": {"sh600519": qt}}}})

        async def fake_get(url, **kw):
            return FakeResp(text=body, content=body.encode())

        with patch.object(app, "upstream_get", fake_get):
            out = asyncio.run(
                app._fetch_tencent_trends("1.600519", "2026-12-16"))
        self.assertIsNotNone(out)
        self.assertEqual(len(out["points"]), 5)
        self.assertEqual(out["pre_close"], 1539.80)

    def test_empty_series_revalidates_fast(self):
        import time as _time
        started = []

        async def fake_refresh(uid):
            started.append(uid)

        async def run_case(series, age):
            started.clear()
            app._series_cache.clear()
            app._series_tasks.clear()
            app._series_cache[1] = (_time.time() - age, series)
            with patch.object(app, "current_user_id", lambda s: 1), \
                    patch.object(app, "_refresh_series", fake_refresh):
                await app.history_today(session="x")
                await asyncio.sleep(0)
            return bool(started)

        # All-empty aged 6s: refresh (empty TTL 5s), not served stale
        # for the full series TTL.
        self.assertTrue(asyncio.run(run_case({"024481": []}, 6)))
        # Non-empty aged 6s: still fresh under the 30s series TTL.
        pts = [[1, 0.1], [2, 0.2]]
        self.assertFalse(asyncio.run(run_case({"024481": pts}, 6)))
        # Non-empty aged 31s: refresh.
        self.assertTrue(asyncio.run(run_case({"024481": pts}, 31)))
        app._series_cache.clear()
        app._series_tasks.clear()

    def test_frontend_curve_catchup_wired(self):
        html = (Path(app.__file__).parent / "static" / "index.html") \
            .read_text(encoding="utf-8")
        self.assertIn("function scheduleHistoryRefresh()", html)
        self.assertIn("anyEmpty ? 8000 : 20000", html)
        self.assertIn("scheduleHistoryRefresh();", html)
