"""Market page: US (VXN + Nasdaq-100), 2026-12-02.

/api/market/us serves Yahoo chart 1y daily closes for ^VXN and ^NDX
plus the VXN band. Tests are offline: upstream_get is mocked with
canned Yahoo chart payloads. All DB writes go to a temp file.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from tests._common import FakeResp, app, et

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    # No bundled seed in these tests: the DB starts empty so the
    # no-data 503 path stays testable (seed loading has its own test).
    patch.object(app, "_MARKET_US_SEED",
                 Path(_TMPDIR.name) / "no-seed.json").start()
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


def _yahoo_chart(symbol, closes, meta_price=0.0):
    """Canned Yahoo chart result: 2026-11-27/11-30/12-01 closes."""
    ts = [int(et(2026, 11, 27, 12).timestamp()),
          int(et(2026, 11, 30, 12).timestamp()),
          int(et(2026, 12, 1, 12).timestamp())]
    return json.dumps({"chart": {"result": [{
        "meta": {"symbol": symbol, "regularMarketPrice": meta_price,
                 "chartPreviousClose": 1.0},
        "timestamp": ts,
        "indicators": {"quote": [{"close": closes}]},
    }], "error": None}})


VXN_JSON = _yahoo_chart("^VXN", [32.10, 30.46, 27.26], meta_price=33.34)
NDX_JSON = _yahoo_chart("^NDX", [26100.5, 27065.43, 27523.77],
                        meta_price=27523.77)


def _upstream_ok(url, **kw):
    if "^VXN" in url or "%5EVXN" in url:
        return FakeResp(VXN_JSON)
    if "^NDX" in url or "%5ENDX" in url:
        return FakeResp(NDX_JSON)
    raise AssertionError(f"unexpected url {url}")


def _reset_cache():
    app._MARKET_US_CACHE.update(payload=None, fetched_at=0.0)


class TestVxnBand(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(app._vxn_band(19.99)["key"], "calm")
        self.assertEqual(app._vxn_band(20)["key"], "tense")
        self.assertEqual(app._vxn_band(29.99)["key"], "tense")
        self.assertEqual(app._vxn_band(30)["key"], "panic")
        self.assertEqual(app._vxn_band(39.99)["key"], "panic")
        self.assertEqual(app._vxn_band(40)["key"], "extreme")
        self.assertIsNone(app._vxn_band(None))
        self.assertEqual(len(app._VXN_BANDS), 4)


class TestFetchYahooIndexDaily(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_cache()

    async def test_parses_series_ignores_meta(self):
        with patch.object(app, "upstream_get",
                          AsyncMock(side_effect=_upstream_ok)):
            out = await app._fetch_yahoo_index_daily("^VXN")
        self.assertEqual(out, {"2026-11-27": 32.10, "2026-11-30": 30.46,
                               "2026-12-01": 27.26})

    async def test_null_close_forward_filled(self):
        payload = _yahoo_chart("^VXN", [32.10, None, 27.26])

        async def _get(url, **kw):
            return FakeResp(payload)

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            out = await app._fetch_yahoo_index_daily("^VXN")
        self.assertEqual(out["2026-11-30"], 32.10)

    async def test_query1_fails_query2_works(self):
        calls = []

        async def _get(url, **kw):
            calls.append(url)
            if "query1" in url:
                raise httpx.ConnectError("down")
            return FakeResp(VXN_JSON)

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            out = await app._fetch_yahoo_index_daily("^VXN")
        self.assertEqual(out["2026-12-01"], 27.26)
        self.assertTrue(any("query2" in c for c in calls))

    async def test_both_hosts_fail_empty(self):
        async def _get(url, **kw):
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            self.assertEqual(await app._fetch_yahoo_index_daily("^VXN"), {})


class TestMarketUsEndpoint(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_cache()
        with app.db() as conn:
            conn.execute("DELETE FROM market_us_series")

    async def test_returns_series_band_and_change(self):
        with patch.object(app, "upstream_get",
                          AsyncMock(side_effect=_upstream_ok)):
            data = await app.market_us(session="t1")
        self.assertEqual(data["as_of"], "2026-12-01")
        self.assertFalse(data["stale"])
        self.assertEqual(data["vxn"]["latest"], 27.26)
        self.assertEqual(data["vxn"]["prev"], 30.46)
        self.assertAlmostEqual(data["vxn"]["change_pct"], -10.51, places=2)
        self.assertEqual(data["ndx"]["latest"], 27523.77)
        self.assertEqual(data["band"]["key"], "tense")
        self.assertEqual(len(data["bands"]), 4)
        self.assertEqual(len(data["vxn"]["dates"]), 3)

    async def test_cached_within_ttl_no_refetch(self):
        calls = []

        async def _get(url, **kw):
            calls.append(url)
            return _upstream_ok(url)

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            await app.market_us(session="t1")
            await app.market_us(session="t1")
        self.assertEqual(len(calls), 2)  # one per symbol; 2nd call cached

    async def test_failure_serves_stale(self):
        with patch.object(app, "upstream_get",
                          AsyncMock(side_effect=_upstream_ok)):
            first = await app.market_us(session="t1")
        app._MARKET_US_CACHE["fetched_at"] = 0.0

        async def _down(url, **kw):
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            data = await app.market_us(session="t1")
        self.assertTrue(data["stale"])
        self.assertEqual(data["vxn"]["latest"], first["vxn"]["latest"])

    async def test_failure_no_cache_503(self):
        async def _down(url, **kw):
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            with self.assertRaises(app.HTTPException) as cm:
                await app.market_us(session="t1")
        self.assertEqual(cm.exception.status_code, 503)

    async def test_unauthenticated_401(self):
        with self.assertRaises(app.HTTPException) as cm:
            await app.market_us(session=None)
        self.assertEqual(cm.exception.status_code, 401)


def _yahoo_chart_pairs(symbol, pairs):
    """Canned Yahoo chart result from explicit [(date, close)] pairs."""
    ts = [int(et(int(d[:4]), int(d[5:7]), int(d[8:10]), 12).timestamp())
          for d, _ in pairs]
    closes = [c for _, c in pairs]
    return json.dumps({"chart": {"result": [{
        "meta": {"symbol": symbol, "regularMarketPrice": 0.0,
                 "chartPreviousClose": 1.0},
        "timestamp": ts,
        "indicators": {"quote": [{"close": closes}]},
    }], "error": None}})


_FOUR_DAYS = [("2026-11-27", 32.10), ("2026-11-30", 30.46),
              ("2026-12-01", 27.26), ("2026-12-02", 25.10)]
_FOUR_DAYS_NDX = [("2026-11-27", 26100.5), ("2026-11-30", 27065.43),
                  ("2026-12-01", 27523.77), ("2026-12-02", 27900.0)]


def _upstream_4d(url, **kw):
    if "^VXN" in url or "%5EVXN" in url:
        return FakeResp(_yahoo_chart_pairs("^VXN", _FOUR_DAYS))
    if "^NDX" in url or "%5ENDX" in url:
        return FakeResp(_yahoo_chart_pairs("^NDX", _FOUR_DAYS_NDX))
    raise AssertionError(f"unexpected url {url}")


class TestMarketUsPersistence(unittest.IsolatedAsyncioTestCase):
    """Bug 1 (2026-12-02): the series must survive a restart in the DB,
    not just the in-memory cache; Yahoo down after a restart serves the
    last stored series stale, and 503 only when nothing was ever stored."""

    def setUp(self):
        _reset_cache()
        with app.db() as conn:
            conn.execute("DELETE FROM market_us_series")

    def test_seed_loads_when_table_empty(self):
        seed = Path(app.__file__).resolve().parent / "data" / "market_us_seed.json"
        with patch.object(app, "_MARKET_US_SEED", seed):
            dates, v, n = app._market_us_load_series()
        self.assertEqual(len(dates), 251)
        self.assertEqual(dates[0], "2025-12-02")
        self.assertEqual(dates[-1], "2026-12-01")
        self.assertEqual(v[-1], 27.26)
        self.assertEqual(n[-1], 27523.77)
        # Second call reads the DB, not the file.
        dates2, _, _ = app._market_us_load_series()
        self.assertEqual(dates2, dates)

    async def test_restart_serves_persisted_series_stale(self):
        with patch.object(app, "upstream_get",
                          AsyncMock(side_effect=_upstream_ok)):
            first = await app.market_us(session="t1")
        # Simulate a restart: memory cache gone, DB keeps the rows.
        _reset_cache()

        async def _down(url, **kw):
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            data = await app.market_us(session="t1")
        self.assertTrue(data["stale"])
        self.assertEqual(data["as_of"], "2026-12-01")
        self.assertEqual(data["vxn"]["latest"], first["vxn"]["latest"])
        self.assertEqual(data["ndx"]["latest"], first["ndx"]["latest"])

    async def test_refresh_appends_new_day(self):
        with patch.object(app, "upstream_get",
                          AsyncMock(side_effect=_upstream_ok)):
            first = await app.market_us(session="t1")
        self.assertEqual(first["as_of"], "2026-12-01")
        app._MARKET_US_CACHE["fetched_at"] = 0.0
        with patch.object(app, "upstream_get",
                          AsyncMock(side_effect=_upstream_4d)):
            data = await app.market_us(session="t1")
        self.assertFalse(data["stale"])
        self.assertEqual(data["as_of"], "2026-12-02")
        self.assertEqual(len(data["vxn"]["dates"]), 4)
        self.assertEqual(data["vxn"]["latest"], 25.10)


if __name__ == "__main__":
    unittest.main()
