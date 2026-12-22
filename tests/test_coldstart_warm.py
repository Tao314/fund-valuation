"""Cold-start warm inputs (2026-12-22 restart gap).

Regression: fetch_stock_market_map cached only in memory, so after a
restart the quote/trends warm loops serially queued ~318
pingzhongdata fetches behind the 30/min em_pingzhong budget -- first
cycle ~13 minutes, own minute points missing 10:30-10:42. The map is
now DB-persisted and warm inputs are bulk-read from DB (stale served,
refill detached), so the recorder is back in the first cycle.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests._common import app, cn, frozen_time

_TMPDIR = None
_TMP_DB = None
HOLDINGS = [{"code": "600519", "name": "贵州茅台", "weight": 50.0}]


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO users(username, password_hash, created_at)"
            " VALUES('u1', 'x', '2026-01-01')")
        conn.execute(
            "INSERT INTO user_funds(user_id, fund_code, fund_name,"
            " sort_order, created_at)"
            " VALUES(1, '000001', '测试基金', 0, '2026-01-01')")


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _seed_caches(age_s):
    fetched = time.time() - age_s
    with app.db() as conn:
        conn.execute("DELETE FROM holdings_cache")
        conn.execute("DELETE FROM fund_market_map_cache")
        conn.execute(
            "INSERT INTO holdings_cache(fund_code, holdings_json,"
            " report_label, report_date, source, fetched_at)"
            " VALUES('000001', ?, '2026年3季度', '2026-09-30', 'jjcc', ?)",
            (json.dumps(HOLDINGS), fetched))
        conn.execute(
            "INSERT INTO fund_market_map_cache(fund_code, map_json,"
            " fetched_at) VALUES('000001', ?, ?)",
            (json.dumps({"600519": "1"}), fetched))
    app._holdings_memo.clear()
    app._market_map_cache.clear()
    app._warm_fill_pending.clear()
    app._warm_fill_task = None


class TestMarketMapDbCache(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_persists_and_restart_reads_db(self):
        _seed_caches(age_s=10 * 86400)
        with app.db() as conn:
            conn.execute("DELETE FROM fund_market_map_cache")
        app._market_map_cache.clear()
        text = 'stockCodesNew=["1.600519","105.NVDA"];'
        with patch.object(app, "fetch_pingzhong_text",
                          new=AsyncMock(return_value=text)) as fetch:
            mmap = await app.fetch_stock_market_map("000001")
        self.assertEqual(mmap, {"600519": "1", "NVDA": "105"})
        fetch.assert_awaited_once()
        # Simulated restart: memory empty, DB fresh -> no upstream.
        app._market_map_cache.clear()
        with patch.object(app, "fetch_pingzhong_text",
                          new=AsyncMock(side_effect=AssertionError)) as f2:
            mmap = await app.fetch_stock_market_map("000001")
        self.assertEqual(mmap, {"600519": "1", "NVDA": "105"})
        f2.assert_not_awaited()

    async def test_stale_db_map_served_and_refill_scheduled(self):
        _seed_caches(age_s=90000)  # > HOLDINGS_TTL
        with patch.object(app, "fetch_pingzhong_text",
                          new=AsyncMock(side_effect=AssertionError)), \
                patch.object(app, "_schedule_warm_fill") as sched:
            mmap = await app.fetch_stock_market_map("000001")
        self.assertEqual(mmap, {"600519": "1"})
        sched.assert_called_once_with(["000001"])


class TestWarmHoldingsInputs(unittest.IsolatedAsyncioTestCase):
    async def test_stale_caches_served_without_upstream(self):
        _seed_caches(age_s=90000)
        tracked = [{"fund_code": "000001", "fund_name": "测试基金"}]
        with patch.object(app, "fetch_holdings",
                          new=AsyncMock(side_effect=AssertionError)), \
                patch.object(app, "fetch_pingzhong_text",
                          new=AsyncMock(side_effect=AssertionError)), \
                patch.object(app, "_schedule_warm_fill") as sched:
            out = await app._warm_holdings_inputs(tracked)
        self.assertEqual(out[0][1]["holdings"], HOLDINGS)
        self.assertTrue(out[0][1]["stale"])
        self.assertEqual(out[0][2], {"600519": "1"})
        sched.assert_called_once()
        self.assertIn("000001", sched.call_args.args[0])

    async def test_missing_holdings_fetched_inline(self):
        _seed_caches(age_s=60)
        with app.db() as conn:
            conn.execute("DELETE FROM holdings_cache")
        tracked = [{"fund_code": "000001", "fund_name": "测试基金"}]
        fresh = {"holdings": HOLDINGS, "report_label": None,
                 "report_date": None, "source": "jjcc", "stale": False}
        with patch.object(app, "fetch_holdings",
                          new=AsyncMock(return_value=fresh)) as fh:
            out = await app._warm_holdings_inputs(tracked)
        fh.assert_awaited_once_with("000001")
        self.assertEqual(out[0][1]["holdings"], HOLDINGS)


class TestQuoteWarmColdStart(unittest.IsolatedAsyncioTestCase):
    async def test_first_cycle_records_point_from_stale_caches(self):
        _seed_caches(age_s=90000)
        app._minute_point_last_ts = 0
        quotes = {"sh600519": {"change_pct": 1.0, "price": 10.0}}
        with frozen_time(cn(2026, 11, 30, 10, 0)), \
                patch.object(app, "fetch_holdings",
                             new=AsyncMock(side_effect=AssertionError)), \
                patch.object(app, "fetch_pingzhong_text",
                             new=AsyncMock(side_effect=AssertionError)), \
                patch.object(app, "_schedule_warm_fill"), \
                patch.object(app, "_refresh_quotes",
                             new=AsyncMock(return_value=quotes)), \
                patch.object(app, "_refresh_estimates", new=AsyncMock()):
            res = await app._quote_warm_once()
        self.assertEqual(res["funds"], 1)
        self.assertGreaterEqual(res["minute_points"], 1)


if __name__ == "__main__":
    unittest.main()
