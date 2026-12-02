"""Market page: CN (VolumeTide 量潮模型), 2026-12-02.

/api/market/cn serves the A-share total-turnover interval forecast:
method A (log-trend + AR(1)), method B (20d MA slope), mixed = average;
interval = point +/- rolling 1-step backtest MAE (x sqrt(h)).
Tests are offline: the seed series is the bundled Baostock file, and
upstream_get is mocked with canned Eastmoney kline payloads.
All DB writes go to a temp file.
"""
import json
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
    patch.stopall()
    _TMPDIR.cleanup()


def _reset_cache():
    app._MARKET_CN_CACHE.update(payload=None, fetched_at=0.0)


def _kline_json(amount_yuan):
    """Canned Eastmoney kline payload: one day, f51 date / f57 amount."""
    return json.dumps({"data": {"klines": [f"2026-12-02,{amount_yuan}"]}})


class TestVtForecasts(unittest.TestCase):
    def test_flat_series_forecasts_flat(self):
        hist = [15000.0] * 120
        self.assertAlmostEqual(app._vt_forecast_A(hist, 1), 15000.0, delta=150.0)
        self.assertAlmostEqual(app._vt_forecast_B(hist, 1), 15000.0, delta=150.0)

    def test_interval_widens_with_sqrt_h(self):
        p = app._market_cn_compute(SEED_DATES, SEED_VALUES)
        for k in ("A", "B", "M"):
            w1 = p["bands"][k]["hi"][30] - p["bands"][k]["lo"][30]
            w5 = p["bands"][k]["hi"][34] - p["bands"][k]["lo"][34]
            self.assertAlmostEqual(w5 / w1, 5 ** 0.5, delta=0.05)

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
        # Band for day i computed from the series truncated at i must equal
        # the band computed from the full series at the same day.
        i = 400
        y = SEED_VALUES
        mae = app._vt_mae_1step(y, i)
        fa = app._vt_forecast_A(y[i - 120:i], 1)
        fb = app._vt_forecast_B(y[i - 120:i], 1)
        fm = 0.5 * (fa + fb)
        p = app._market_cn_compute(SEED_DATES[:i + 1], y[:i + 1])
        for k, f, m in (("A", fa, mae["A"]), ("B", fb, mae["B"]), ("M", fm, mae["M"])):
            self.assertAlmostEqual(p["bands"][k]["lo"][29], round(f - m), delta=1)
            self.assertAlmostEqual(p["bands"][k]["hi"][29], round(f + m), delta=1)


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
        self.assertEqual((p["bands"]["A"]["lo"][30], p["bands"]["A"]["hi"][30]),
                         (14992, 18911))
        self.assertEqual((p["bands"]["B"]["lo"][34], p["bands"]["B"]["hi"][34]),
                         (10292, 22877))
        self.assertEqual((p["bands"]["M"]["lo"][30], p["bands"]["M"]["hi"][30]),
                         (14607, 18956))
        self.assertEqual((p["bands"]["M"]["lo"][34], p["bands"]["M"]["hi"][34]),
                         (10417, 20143))
        self.assertEqual(p["conclusion"]["key"], "down")
        self.assertEqual(p["coverage30"], {"A": 22, "B": 22, "M": 23})

    def test_series_too_short(self):
        with self.assertRaises(ValueError):
            app._market_cn_compute(SEED_DATES[:100], SEED_VALUES[:100])


class TestMarketCnEndpoint(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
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
        self.assertFalse(data["stale"])
        self.assertEqual(data["bands"]["M"]["lo"][30], 14607)
        self.assertEqual(len(data["dates"]), 30)
        self.assertEqual(len(data["bands"]["M"]["lo"]), 35)

    async def test_second_call_uses_cache(self):
        calls = []

        async def _down(url, **kw):
            calls.append(url)
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            await app.market_cn(session="t1")
            await app.market_cn(session="t1")
        # One refresh (SH + SZ), then the memory cache serves the 2nd call.
        self.assertEqual(len(calls), 2)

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
            self.assertEqual(data["as_of"], "2026-12-02")
            self.assertEqual(data["latest"], 17000.0)
            self.assertEqual(data["future_dates"][0], "2026-12-03")
            dates, _ = app._market_cn_load_series()
            self.assertEqual(len(dates), 525)
        finally:
            with app.db() as conn:
                conn.execute("DELETE FROM market_cn_turnover WHERE date > '2026-12-01'")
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
