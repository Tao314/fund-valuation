"""MRF NAV fuyao second source (2026-12-02).

968061 12-01 NAV was published but Yahoo/Morningstar still showed 11-30,
so the card never updated. fetch_mrf_nav now consults fuyao when Yahoo
fails or is no newer than the cached NAV, and keeps whichever nav_date
is newer. No FUYAO_API_KEY on the test box, so fuyao is mocked; whether
fuyao really has 968061's 12-01 NAV is verified on sj2 after deploy.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from tests._common import app, cn, FakeResp

CODE = "968061"

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    with app.db() as conn:
        # Seed the Yahoo symbol so resolve_mrf_symbol never hits the network.
        conn.execute(
            "INSERT INTO mrf_symbol_map(fund_code, isin, yahoo_symbol, resolved_at)"
            " VALUES(?,?,?,?)",
            (CODE, "HK0000555752", "0P0001IVWZ.HK", time.time()))


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _yahoo_chart(dates_closes):
    """FakeResp with Yahoo chart JSON for [(date, close), ...]."""
    ts = [int(cn(d.year, d.month, d.day, 12).timestamp()) for d, _ in dates_closes]
    closes = [c for _, c in dates_closes]
    body = json.dumps({"chart": {"result": [{"timestamp": ts,
                                              "indicators": {"quote": [{"close": closes}]}}]}})
    return FakeResp(text=body, content=body.encode())


def _nav(date, dwjz, prev_date, prev_dwjz):
    return {"nav_date": date, "dwjz": dwjz,
            "jzzzl": round((dwjz - prev_dwjz) / prev_dwjz * 100, 2) if prev_dwjz else 0.0,
            "prev_nav_date": prev_date, "prev_dwjz": prev_dwjz, "prev_jzzzl": None}


class TestFetchMrfNavFuyao(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with app.db() as conn:
            conn.execute("DELETE FROM nav_cache WHERE fund_code=?", (CODE,))

    def _seed_cache(self, nav_date, dwjz, prev_date, prev_dwjz, age=3600):
        with app.db() as conn:
            conn.execute(
                "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl,"
                " prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (CODE, nav_date, dwjz, 0.0, prev_date, prev_dwjz, None,
                 time.time() - age))

    def _cached_row(self):
        with app.db() as conn:
            return conn.execute(
                "SELECT nav_date, dwjz FROM nav_cache WHERE fund_code=?",
                (CODE,)).fetchone()

    async def test_yahoo_fresh_skips_fuyao(self):
        """Yahoo newer than cache -> fuyao never consulted."""
        from datetime import date
        self._seed_cache("2026-11-27", 18.48, "2026-11-26", 17.86)
        yahoo = _yahoo_chart([(date(2026, 11, 27), 18.48),
                              (date(2026, 11, 30), 19.19)])
        fuyao = AsyncMock(return_value=_nav("2026-12-01", 19.45,
                                            "2026-11-30", 19.19))
        with patch.object(app, "FUYAO_ENABLED", True), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(return_value=yahoo)), \
                patch.object(app, "fetch_nav_fuyao", new=fuyao):
            out = await app.fetch_mrf_nav(CODE)
        self.assertEqual(out["nav_date"], "2026-11-30")
        self.assertEqual(out["dwjz"], 19.19)
        self.assertFalse(out["stale"])
        fuyao.assert_not_awaited()

    async def test_yahoo_lagging_fuyao_newer_wins(self):
        """The reported bug: Yahoo stuck at 11-30, fuyao has 12-01."""
        from datetime import date
        self._seed_cache("2026-11-30", 19.19, "2026-11-27", 18.48)
        yahoo = _yahoo_chart([(date(2026, 11, 27), 18.48),
                              (date(2026, 11, 30), 19.19)])
        with patch.object(app, "FUYAO_ENABLED", True), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(return_value=yahoo)), \
                patch.object(app, "fetch_nav_fuyao",
                             new=AsyncMock(return_value=_nav(
                                 "2026-12-01", 19.45, "2026-11-30", 19.19))):
            out = await app.fetch_mrf_nav(CODE)
        self.assertEqual(out["nav_date"], "2026-12-01")
        self.assertEqual(out["dwjz"], 19.45)
        self.assertFalse(out["stale"])
        row = self._cached_row()
        self.assertEqual(row["nav_date"], "2026-12-01")
        self.assertEqual(row["dwjz"], 19.45)

    async def test_yahoo_down_fuyao_wins(self):
        self._seed_cache("2026-11-30", 19.19, "2026-11-27", 18.48)
        with patch.object(app, "FUYAO_ENABLED", True), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(side_effect=Exception("yahoo down"))), \
                patch.object(app, "fetch_nav_fuyao",
                             new=AsyncMock(return_value=_nav(
                                 "2026-12-01", 19.45, "2026-11-30", 19.19))):
            out = await app.fetch_mrf_nav(CODE)
        self.assertEqual(out["nav_date"], "2026-12-01")
        self.assertFalse(out["stale"])

    async def test_both_down_returns_stale_cache(self):
        self._seed_cache("2026-11-30", 19.19, "2026-11-27", 18.48)
        with patch.object(app, "FUYAO_ENABLED", True), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(side_effect=Exception("yahoo down"))), \
                patch.object(app, "fetch_nav_fuyao",
                             new=AsyncMock(return_value=None)):
            out = await app.fetch_mrf_nav(CODE)
        self.assertEqual(out["nav_date"], "2026-11-30")
        self.assertTrue(out["stale"])

    async def test_both_down_no_cache_raises_502(self):
        with patch.object(app, "FUYAO_ENABLED", True), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(side_effect=Exception("yahoo down"))), \
                patch.object(app, "fetch_nav_fuyao",
                             new=AsyncMock(return_value=None)):
            with self.assertRaises(HTTPException) as cm:
                await app.fetch_mrf_nav(CODE)
        self.assertEqual(cm.exception.status_code, 502)

    async def test_fuyao_disabled_yahoo_lagging_keeps_yahoo(self):
        """FUYAO_ENABLED False: behavior unchanged, fuyao untouched."""
        from datetime import date
        self._seed_cache("2026-11-30", 19.19, "2026-11-27", 18.48)
        yahoo = _yahoo_chart([(date(2026, 11, 27), 18.48),
                              (date(2026, 11, 30), 19.19)])
        fuyao = AsyncMock(return_value=_nav("2026-12-01", 19.45,
                                            "2026-11-30", 19.19))
        with patch.object(app, "FUYAO_ENABLED", False), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(return_value=yahoo)), \
                patch.object(app, "fetch_nav_fuyao", new=fuyao):
            out = await app.fetch_mrf_nav(CODE)
        self.assertEqual(out["nav_date"], "2026-11-30")
        self.assertFalse(out["stale"])
        fuyao.assert_not_awaited()

    async def test_fuyao_older_than_yahoo_loses(self):
        from datetime import date
        self._seed_cache("2026-11-30", 19.19, "2026-11-27", 18.48)
        yahoo = _yahoo_chart([(date(2026, 11, 27), 18.48),
                              (date(2026, 11, 30), 19.19)])
        with patch.object(app, "FUYAO_ENABLED", True), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(return_value=yahoo)), \
                patch.object(app, "fetch_nav_fuyao",
                             new=AsyncMock(return_value=_nav(
                                 "2026-11-27", 18.48, "2026-11-26", 17.86))):
            out = await app.fetch_mrf_nav(CODE)
        self.assertEqual(out["nav_date"], "2026-11-30")
        self.assertEqual(out["dwjz"], 19.19)

    async def test_never_moves_backwards(self):
        """Cache already has 12-01 (from fuyao); lagging Yahoo must not
        overwrite it when fuyao is down today."""
        from datetime import date
        self._seed_cache("2026-12-01", 19.45, "2026-11-30", 19.19)
        yahoo = _yahoo_chart([(date(2026, 11, 27), 18.48),
                              (date(2026, 11, 30), 19.19)])
        with patch.object(app, "FUYAO_ENABLED", True), \
                patch.object(app, "upstream_get",
                             new=AsyncMock(return_value=yahoo)), \
                patch.object(app, "fetch_nav_fuyao",
                             new=AsyncMock(return_value=None)):
            out = await app.fetch_mrf_nav(CODE)
        self.assertEqual(out["nav_date"], "2026-12-01")
        self.assertEqual(out["dwjz"], 19.45)
        self.assertFalse(out["stale"])


if __name__ == "__main__":
    unittest.main()
