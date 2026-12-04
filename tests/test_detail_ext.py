"""Detail-page ext row + no-holdings est (item 9, 2026-12-04).

Backend: _estimate_one computes the extended-hours estimate with the
same loop as /api/estimates (US ext-vs-regular choice, residual fill,
raw -- no beta), and returns est_change_pct_ext / est_nav_ext; a fund
with no stock holdings (and no feeder/bond fallback) gets
est_change_pct / est_nav None instead of _live_est_pct's 0.00%.
fund_detail passes the ext fields through.
All DB writes go to a temp file; upstream fetchers are mocked.
"""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests._common import app, cn, frozen_time

NAV = {"nav_date": "2026-11-26", "dwjz": 1.0288, "jzzzl": 0.12,
       "prev_nav_date": "2026-11-25", "prev_dwjz": 1.0276,
       "prev_jzzzl": 0.05, "stale": False}
US_HOLDINGS = [{"code": "AAPL", "name": "苹果", "weight": 10.0}]
# Pre-market quotes: regular change still yesterday's -1.39%, ext +0.50%.
QUOTES_EXT = {"gb_AAPL": {"name": "苹果", "prev_close": 270.0,
                          "current": 266.25, "change_pct": -1.39,
                          "change_pct_ext": 0.5,
                          "quote_time": "2026-11-26 16:00"}}
# Regular session: no ext print at all.
QUOTES_REG = {"gb_AAPL": {"name": "苹果", "prev_close": 270.0,
                          "current": 266.25, "change_pct": -1.39,
                          "quote_time": "2026-11-26 16:00"}}
BETA_ROW = {"fund_code": "024481", "alpha": -0.02, "beta": 1.0, "n": 60,
            "mae_raw": 0.5, "mae_cal": 0.4, "updated_at": 9999999999}

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    conn = sqlite3.connect(_TMP_DB)
    conn.execute(
        "INSERT INTO users(username, password_hash, created_at) VALUES(?,?,?)",
        ("tester", app.hash_password("pw"), "2026-11-26T00:00:00"))
    conn.execute(
        "INSERT INTO user_funds(user_id, fund_code, fund_name, sort_order, created_at)"
        " VALUES(1,'024481','测试基金',0,'2026-11-26')")
    conn.commit()
    conn.close()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _seed_history():
    now = time.time()
    with app.db() as conn:
        conn.executemany(
            "INSERT INTO fund_nav_history(fund_code, date, nav, change_pct, div, fetched_at)"
            " VALUES(?,?,?,?,?,?)",
            [("024481", "2026-11-26", 1.0288, 0.12, 0.0, now),
             ("024481", "2026-11-25", 1.0276, 0.05, 0.0, now)])


class _MockUpstream:
    """Mocked fetchers + beta row for _estimate_one (cf. test_preopen)."""
    holdings = US_HOLDINGS
    quotes = QUOTES_EXT

    def __init__(self):
        self._saved = {}
        for name in ("fetch_nav", "fetch_holdings", "fetch_stock_market_map",
                     "holding_quote_symbol", "fetch_stock_position",
                     "fetch_quotes", "fetch_fund_type", "resolve_fund_index",
                     "_beta_row", "_ensure_beta"):
            self._saved[name] = getattr(app, name)

    def __enter__(self):
        async def fake_nav(code, *a):
            return dict(NAV)

        async def fake_holdings(code):
            return {"holdings": [dict(h) for h in self.holdings],
                    "report_label": "2026年三季报",
                    "report_date": "2026-09-30", "stale": False}

        async def fake_mmap(code):
            return {}

        async def fake_sym(h, mmap):
            return "gb_" + h["code"]

        async def fake_position(code):
            return 10.0

        async def fake_quotes(symbols):
            return dict(self.quotes)

        async def fake_ftype(code):
            return "混合型基金"

        async def fake_index(code):
            return None

        app.fetch_nav = fake_nav
        app.fetch_holdings = fake_holdings
        app.fetch_stock_market_map = fake_mmap
        app.holding_quote_symbol = fake_sym
        app.fetch_stock_position = fake_position
        app.fetch_quotes = fake_quotes
        app.fetch_fund_type = fake_ftype
        app.resolve_fund_index = fake_index
        app._beta_row = lambda code: dict(BETA_ROW)
        app._ensure_beta = lambda code: None
        return self

    def __exit__(self, *exc):
        for name, fn in self._saved.items():
            setattr(app, name, fn)
        return False


class TestEstimateOneExt(unittest.IsolatedAsyncioTestCase):
    async def test_pre_market_ext_present(self):
        # Fri 2026-11-27 21:00 Beijing = 08:00 ET pre-market.
        with _MockUpstream(), frozen_time(cn(2026, 11, 27, 21, 0)):
            est = await app._estimate_one("024481", "测试基金")
        # Ext: 10% weight x +0.50%, raw (no beta), residual 0.
        self.assertEqual(est["est_change_pct_ext"], 0.05)
        self.assertEqual(est["est_nav_ext"], 1.0293)
        # Main estimate still the previous regular session's move
        # (-0.139 calibrated by alpha -0.02).
        self.assertEqual(est["est_change_pct"], -0.16)

    async def test_regular_session_ext_null(self):
        # Tue 2026-12-01 23:00 Beijing = 10:00 ET regular session.
        with _MockUpstream() as m, frozen_time(cn(2026, 12, 1, 23, 0)):
            m.quotes = QUOTES_REG
            est = await app._estimate_one("024481", "测试基金")
        self.assertIsNone(est["est_change_pct_ext"])
        self.assertIsNone(est["est_nav_ext"])
        self.assertEqual(est["est_change_pct"], -0.16)

    async def test_no_holdings_est_none(self):
        with _MockUpstream() as m, frozen_time(cn(2026, 12, 1, 10, 0)):
            m.holdings = []
            est = await app._estimate_one("024481", "测试基金")
        self.assertTrue(est["no_stock_holdings"])
        self.assertIsNone(est["est_change_pct"])
        self.assertIsNone(est["est_nav"])
        self.assertIsNone(est["est_change_pct_ext"])
        self.assertIsNone(est["est_nav_ext"])


_EST_EXT = {"fund_type": "混合型基金", "is_mrf": False, "bond_est": False,
            "no_stock_holdings": False, "est_change_pct": -0.16, "est_nav": 1.0272,
            "est_change_pct_ext": 0.05, "est_nav_ext": 1.0293,
            "nav_date": "2026-11-26", "dwjz": 1.0288, "jzzzl": 0.12,
            "prev_nav_date": "2026-11-25", "prev_dwjz": 1.0276, "prev_jzzzl": 0.05,
            "coverage_pct": 10.0, "report_label": "2026年三季报",
            "report_date": "2026-09-30"}


class FundDetailExtTests(unittest.TestCase):
    def test_detail_returns_ext_fields(self):
        _seed_history()
        with (patch.object(app, "_estimate_one",
                           AsyncMock(return_value=_EST_EXT)),
              patch.object(app, "fetch_daily_closes",
                           AsyncMock(return_value={})),
              patch.object(app, "resolve_fund_index",
                           AsyncMock(return_value=None)),
              patch.object(app, "fetch_holdings",
                           AsyncMock(return_value={"holdings": []})),
              patch.object(app, "fetch_fund_holders",
                           AsyncMock(return_value=None))):
            c = TestClient(app.app)
            r = c.post("/api/login",
                       json={"username": "tester", "password": "pw"})
            assert r.status_code == 200, r.text
            d = c.get("/api/fund/024481").json()
        self.assertEqual(d["est_change_pct_ext"], 0.05)
        self.assertEqual(d["est_nav_ext"], 1.0293)


if __name__ == "__main__":
    unittest.main()
