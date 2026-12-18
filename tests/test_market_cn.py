"""Market page: CN (VolumeTide 量潮模型), 2026-12-02; V1.1 2026-12-03.

/api/market/cn serves the A-share total-turnover interval forecast:
method A (log-trend + AR(1)), method B (20d MA slope), mixed =
dynamic-weight blend with MA5/MA20 state correction; interval =
asymmetric rolling [q10, q90] quantiles of trailing-120 signed errors.
Tests are offline: the seed series is the bundled Baostock file, and
upstream_get is mocked with canned Eastmoney kline payloads.
All DB writes go to a temp file.
"""
import asyncio
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from tests._common import FakeResp, REPO_ROOT, app

_TMPDIR = None
_TMP_DB = None

SEED = json.loads((REPO_ROOT / "data" / "market_cn_turnover_seed.json").read_text())
SEED_DATES = [r["date"] for r in SEED]
SEED_VALUES = [float(r["amount_yi"]) for r in SEED]


def setUpModule():
    # 东财 kline 刷新测的是非静默期行为；push2 系静默（2026-12-18）
    # 本身见 test_upstream_registry。
    os.environ["FUND_UPSTREAM_SILENCE_OFF"] = "1"
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    now = datetime.now(timezone.utc).isoformat()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO users(username, password_hash, created_at, is_admin)"
            " VALUES('admin','x','2026-11-26',1)")
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at)"
            " VALUES('t1',1,'2026-11-26',?)", (now,))


def tearDownModule():
    os.environ.pop("FUND_UPSTREAM_SILENCE_OFF", None)
    patch.stopall()
    _TMPDIR.cleanup()


def _reset_cache():
    app._MARKET_CN_CACHE.update(payload=None, fetched_at=0.0)
    app._MARKET_CN_REFRESH_TASK = None


async def _drain_refresh():
    """Await the background refresh task, if one was triggered."""
    t = app._MARKET_CN_REFRESH_TASK
    if t is not None:
        await asyncio.gather(t, return_exceptions=True)


async def _cancel_refresh():
    """Cancel a still-pending background refresh (a test that only checks
    the fast request path must not let the task outlive its mock)."""
    t = app._MARKET_CN_REFRESH_TASK
    if t is not None and not t.done():
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    app._MARKET_CN_REFRESH_TASK = None


def _kline_json(amount_yuan):
    """Canned Eastmoney kline payload: one day, f51 date / f57 amount."""
    return json.dumps({"data": {"klines": [f"2026-12-02,{amount_yuan}"]}})


class TestVtForecasts(unittest.TestCase):
    def test_flat_series_forecasts_flat(self):
        hist = [15000.0] * 120
        self.assertAlmostEqual(app._vt_forecast_A(hist, 1), 15000.0, delta=150.0)
        self.assertAlmostEqual(app._vt_forecast_B(hist, 1), 15000.0, delta=150.0)

    def test_interval_is_asymmetric_quantile(self):
        # V1.1: intervals are rolling [q10, q90] quantiles, not MAE x sqrt(h).
        # Widths no longer scale with sqrt(h), and the band is asymmetric.
        p = app._market_cn_compute(SEED_DATES, SEED_VALUES)
        for k in ("A", "B", "M"):
            w1 = p["bands"][k]["hi"][10] - p["bands"][k]["lo"][10]
            w5 = p["bands"][k]["hi"][14] - p["bands"][k]["lo"][14]
            self.assertGreater(w1, 0)
            self.assertGreater(w5, 0)
            self.assertLess(w5 / w1, 1.5)
        lo, mid, hi = (p["bands"]["M"]["lo"][10], p["bands"]["M"]["mid"][10],
                       p["bands"]["M"]["hi"][10])
        self.assertNotEqual(mid - lo, hi - mid)
        self.assertEqual((lo, mid, hi), (13687, 17383, 20174))

    def test_next_trading_days_skip_weekend(self):
        self.assertEqual(
            [d.isoformat() for d in app._vt_next_trading_days(date(2026, 12, 1), 5)],
            ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"])

    def test_next_trading_days_skip_holiday(self):
        # 2026-09-25 is a CN holiday; 10-01/02/05/06/07 too.
        self.assertEqual(
            [d.isoformat() for d in app._vt_next_trading_days(date(2026, 9, 24), 5)],
            ["2026-09-28", "2026-09-29", "2026-09-30", "2026-10-08", "2026-10-09"])

    def test_rolling_uses_no_future_data(self):
        # The 1-day band for day i must not change when one more day of
        # data is appended after i (the band uses only data up to i).
        i = 400
        p1 = app._market_cn_compute(SEED_DATES[:i + 1], SEED_VALUES[:i + 1])
        p2 = app._market_cn_compute(SEED_DATES[:i + 2], SEED_VALUES[:i + 2])
        for k in ("A", "B", "M"):
            self.assertEqual(p1["bands"][k]["lo"][9], p2["bands"][k]["lo"][8])
            self.assertEqual(p1["bands"][k]["mid"][9], p2["bands"][k]["mid"][8])
            self.assertEqual(p1["bands"][k]["hi"][9], p2["bands"][k]["hi"][8])


class TestVtRealSeries(unittest.TestCase):
    def test_reproduces_verified_forecast(self):
        p = app._market_cn_compute(SEED_DATES, SEED_VALUES)
        self.assertEqual(p["as_of"], "2026-12-01")
        self.assertEqual(p["latest"], 18995.6)
        self.assertEqual(p["ma20_last"], 16617.8)
        self.assertEqual(p["mae"], {"A": 1959.5, "B": 2814.2, "M": 2174.7})
        self.assertEqual(p["future_dates"],
                         ["2026-12-02", "2026-12-03", "2026-12-04",
                          "2026-12-07", "2026-12-08"])
        self.assertEqual((p["bands"]["A"]["lo"][10], p["bands"]["A"]["hi"][10]),
                         (13848, 19830))
        self.assertEqual((p["bands"]["B"]["lo"][14], p["bands"]["B"]["hi"][14]),
                         (11795, 19069))
        self.assertEqual((p["bands"]["M"]["lo"][10], p["bands"]["M"]["hi"][10]),
                         (13687, 20174))
        self.assertEqual((p["bands"]["M"]["lo"][14], p["bands"]["M"]["hi"][14]),
                         (12360, 18431))
        # display window is the last 10 trading days + 5 forecast days
        self.assertEqual(len(p["dates"]), 10)
        self.assertEqual(len(p["bands"]["M"]["lo"]), 15)
        self.assertEqual(p["conclusion"]["key"], "down")
        self.assertEqual(p["coverage30"], {"A": 24, "B": 25, "M": 24})
        self.assertEqual(p["backtest"],
                         {"mixed_next_day": 84.9, "mixed_5d": 89.6,
                          "window": "120 天回测（截至 2026-12-01）"})

    def test_series_too_short(self):
        with self.assertRaises(ValueError):
            app._market_cn_compute(SEED_DATES[:100], SEED_VALUES[:100])


class TestMarketCnEndpoint(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_cache()
        # Offline by default: the Baostock/Sina fallbacks must never hit
        # the real network in tests that only exercise the EM path.
        self._bs_patch = patch.object(
            app, "_fetch_baostock_amount", AsyncMock(return_value={}))
        self._bs_patch.start()
        self._sina_patch = patch.object(
            app, "_fetch_sina_today_amount", AsyncMock(return_value={}))
        self._sina_patch.start()

    async def asyncTearDown(self):
        await _cancel_refresh()
        self._bs_patch.stop()
        self._sina_patch.stop()
        with app.db() as conn:
            conn.execute("DELETE FROM market_cn_turnover WHERE date > '2026-12-01'")
            conn.execute("DELETE FROM market_cn_forecasts")
        _reset_cache()

    async def test_unauthenticated_401(self):
        with self.assertRaises(HTTPException) as ctx:
            await app.market_cn(session=None)
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_returns_payload_from_seed_when_upstream_down(self):
        async def _down(url, **kw):
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-01")
        # Honest stale (2026-12-04): the seed ends 2026-12-01, older than
        # the last trading day whose data should exist, so the page must
        # show （数据可能过期） instead of looking fresh.
        self.assertTrue(data["stale"])
        self.assertEqual(data["bands"]["M"]["lo"][10], 13687)
        self.assertEqual(len(data["dates"]), 10)
        self.assertEqual(len(data["bands"]["M"]["lo"]), 15)

    async def test_second_call_uses_cache(self):
        calls = []

        async def _down(url, **kw):
            calls.append(url)
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            await app.market_cn(session="t1")
            await app.market_cn(session="t1")
            # The request path never touches upstream; the background
            # refresh makes the calls, and only once per trigger.
            self.assertEqual(len(calls), 0)
            await _drain_refresh()
        # One background attempt when everything is down: 2 legs x 2 hosts
        # x 2 attempts; the memory cache serves the 2nd call.
        self.assertEqual(len(calls), 8)

    async def test_refresh_appends_new_day(self):
        async def _get(url, **kw):
            if "1.000001" in url:
                return FakeResp(_kline_json(900000000000))
            if "0.399106" in url:
                return FakeResp(_kline_json(800000000000))
            raise AssertionError(f"unexpected url {url}")

        try:
            with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
                data = await app.market_cn(session="t1")
                # fast answer from the DB; the new day lands in the background
                self.assertEqual(data["as_of"], "2026-12-01")
                await _drain_refresh()
                data = await app.market_cn(session="t1")
            self.assertEqual(data["as_of"], "2026-12-02")
            self.assertEqual(data["latest"], 17000.0)
            self.assertEqual(data["future_dates"][0], "2026-12-03")
            dates, _ = app._market_cn_load_series()
            self.assertEqual(len(dates), 525)
        finally:
            await _cancel_refresh()
            with app.db() as conn:
                conn.execute("DELETE FROM market_cn_turnover WHERE date > '2026-12-01'")
                conn.execute("DELETE FROM market_cn_forecasts")
            _reset_cache()

    async def test_stale_on_compute_failure(self):
        async def _down(url, **kw):
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            good = await app.market_cn(session="t1")
        # Expire the cache but keep the payload: a failed recompute must
        # serve the previously good payload marked stale.
        app._MARKET_CN_CACHE["fetched_at"] = 0.0
        with patch.object(app, "_market_cn_load_series",
                          side_effect=RuntimeError("db down")):
            data = await app.market_cn(session="t1")
        self.assertEqual(data["stale"], True)
        self.assertEqual(data["as_of"], good["as_of"])

    async def test_503_when_nothing_cached(self):
        with patch.object(app, "_market_cn_load_series",
                          side_effect=RuntimeError("db down")):
            with self.assertRaises(HTTPException) as ctx:
                await app.market_cn(session="t1")
        self.assertEqual(ctx.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
