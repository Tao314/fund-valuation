"""No-NAV card note + detail stale + over-age cache flag (item 11, 2026-12-04).

Backend: _estimate_one returns stale (same rule as _compute_estimates:
False for no-stock funds, else nav/holdings/quotes stale); fund_detail
passes it through; /api/estimates flags a served payload older than
_EST_MAX_AGE (600s) with _stale_cache ("昨日缓存"), reusing the existing
banner + per-card tag. A merely stale payload (61s, refresh failing)
is NOT flagged -- only the over-age one is.
Frontend (static guards on the served page): non-MRF no-NAV valuation
cards get one weak-hint "估值暂不可用" line (same wording/markup as the
holdings card); the detail meta line appends "数据可能过期" when stale.
MRF keeps its own note; the 502 rule is untouched.
All DB writes go to a temp file; upstream fetchers are mocked.
Run: python3 -m pytest tests/test_no_nav_stale_item11.py -q
"""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests._common import app, cn, frozen_time

NAV_FRESH = {"nav_date": "2026-11-26", "dwjz": 1.0288, "jzzzl": 0.12,
             "prev_nav_date": "2026-11-25", "prev_dwjz": 1.0276,
             "prev_jzzzl": 0.05, "stale": False}
NAV_STALE = dict(NAV_FRESH, stale=True)
US_HOLDINGS = [{"code": "AAPL", "name": "苹果", "weight": 10.0}]
QUOTES_EXT = {"gb_AAPL": {"name": "苹果", "prev_close": 270.0,
                          "current": 266.25, "change_pct": -1.39,
                          "change_pct_ext": 0.5,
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


def _login_client():
    c = TestClient(app.app)
    r = c.post("/api/login", json={"username": "tester", "password": "pw"})
    assert r.status_code == 200, r.text
    return c


def _seed_history():
    now = time.time()
    with app.db() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO fund_nav_history(fund_code, date, nav, change_pct, div, fetched_at)"
            " VALUES(?,?,?,?,?,?)",
            [("024481", "2026-11-26", 1.0288, 0.12, 0.0, now),
             ("024481", "2026-11-25", 1.0276, 0.05, 0.0, now)])


class _MockOne:
    """Mocked fetchers for _estimate_one (cf. test_detail_ext)."""
    nav = NAV_FRESH
    holdings = US_HOLDINGS
    holdings_stale = False
    quotes = QUOTES_EXT
    quotes_fresh = True

    def __init__(self):
        self._saved = {}
        for name in ("fetch_nav", "fetch_holdings", "fetch_stock_market_map",
                     "holding_quote_symbol", "fetch_stock_position",
                     "fetch_quotes", "fetch_fund_type", "resolve_fund_index",
                     "_beta_row", "_ensure_beta"):
            self._saved[name] = getattr(app, name)
        self._quote_at = app._quote_cache["at"]

    def __enter__(self):
        async def fake_nav(code, *a):
            return dict(self.nav)

        async def fake_holdings(code):
            return {"holdings": [dict(h) for h in self.holdings],
                    "report_label": "2026年三季报",
                    "report_date": "2026-09-30", "stale": self.holdings_stale}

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
        app._quote_cache["at"] = time.time() if self.quotes_fresh else 0.0
        return self

    def __exit__(self, *exc):
        for name, fn in self._saved.items():
            setattr(app, name, fn)
        app._quote_cache["at"] = self._quote_at
        return False


class TestEstimateOneStale(unittest.IsolatedAsyncioTestCase):
    async def test_nav_stale_passthrough(self):
        m = _MockOne()
        m.nav = NAV_STALE
        with m, frozen_time(cn(2026, 12, 1, 10, 0)):
            est = await app._estimate_one("024481", "测试基金")
        self.assertTrue(est["stale"])

    async def test_holdings_stale_passthrough(self):
        m = _MockOne()
        m.holdings_stale = True
        with m, frozen_time(cn(2026, 12, 1, 10, 0)):
            est = await app._estimate_one("024481", "测试基金")
        self.assertTrue(est["stale"])

    async def test_quotes_stale_passthrough(self):
        m = _MockOne()
        m.quotes_fresh = False
        with m, frozen_time(cn(2026, 12, 1, 10, 0)):
            est = await app._estimate_one("024481", "测试基金")
        self.assertTrue(est["stale"])

    async def test_all_fresh_not_stale(self):
        with _MockOne(), frozen_time(cn(2026, 12, 1, 10, 0)):
            est = await app._estimate_one("024481", "测试基金")
        self.assertFalse(est["stale"])

    async def test_no_stock_stale_false(self):
        # Same rule as _compute_estimates: no-stock funds never stale.
        m = _MockOne()
        m.nav = NAV_STALE
        m.holdings = []
        with m, frozen_time(cn(2026, 12, 1, 10, 0)):
            est = await app._estimate_one("024481", "测试基金")
        self.assertTrue(est["no_stock_holdings"])
        self.assertFalse(est["stale"])


_EST = {"fund_type": "混合型基金", "is_mrf": False, "bond_est": False,
        "no_stock_holdings": False, "est_change_pct": -0.16, "est_nav": 1.0272,
        "est_change_pct_ext": 0.05, "est_nav_ext": 1.0293,
        "nav_date": "2026-11-26", "dwjz": 1.0288, "jzzzl": 0.12,
        "prev_nav_date": "2026-11-25", "prev_dwjz": 1.0276, "prev_jzzzl": 0.05,
        "coverage_pct": 10.0, "report_label": "2026年三季报",
        "report_date": "2026-09-30"}


def _get_detail(est):
    with (patch.object(app, "_estimate_one", AsyncMock(return_value=est)),
          patch.object(app, "fetch_daily_closes", AsyncMock(return_value={})),
          patch.object(app, "resolve_fund_index", AsyncMock(return_value=None)),
          patch.object(app, "fetch_holdings",
                       AsyncMock(return_value={"holdings": []})),
          patch.object(app, "fetch_fund_holders", AsyncMock(return_value=None))):
        return _login_client().get("/api/fund/024481")


class FundDetailStaleTests(unittest.TestCase):
    def test_detail_passes_stale_true(self):
        _seed_history()
        r = _get_detail(dict(_EST, stale=True))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["stale"])

    def test_detail_passes_stale_false(self):
        _seed_history()
        r = _get_detail(dict(_EST, stale=False))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["stale"])


def _old_payload(age):
    return (time.time() - age,
            {"funds": [], "categories": [], "refresh_seconds": 60,
             "version": app.APP_VERSION, "disclaimer": "x"})


class EstimatesOverAgeTests(unittest.TestCase):
    def _get_with_old_cache(self, age):
        saved_cache = dict(app._est_cache)
        saved_tasks = dict(app._est_tasks)
        try:
            app._est_cache[1] = _old_payload(age)
            with patch.object(app, "_compute_estimates",
                              AsyncMock(side_effect=RuntimeError("upstream down"))):
                return _login_client().get("/api/estimates")
        finally:
            app._est_cache.clear()
            app._est_cache.update(saved_cache)
            app._est_tasks.clear()
            app._est_tasks.update(saved_tasks)

    def test_over_age_flagged_yesterday_cache(self):
        r = self._get_with_old_cache(601)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertTrue(d["_stale_cache"])
        self.assertEqual(d["funds"], [])  # old payload still served

    def test_just_stale_not_flagged(self):
        # 61s: past _EST_STALE_MAX (waits for the failed recompute) but
        # under _EST_MAX_AGE -- served, not labelled 昨日缓存.
        r = self._get_with_old_cache(61)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["_stale_cache"])


class ServedPageItem11Tests(unittest.TestCase):
    def _html(self):
        r = TestClient(app.app).get("/")
        assert r.status_code == 200, r.text
        return r.text

    def test_no_nav_note_wiring(self):
        html = self._html()
        # Non-MRF no-NAV valuation card: one weak-hint line, same
        # wording/markup as the holdings card (fc-note).
        self.assertIn(
            "const noNavNote = (!pendingFund && !f.is_mrf && f.dwjz == null)\n"
            "        ? `<div class=\"fc-row\"><span class=\"fc-label fc-note\">"
            "估值暂不可用</span></div>` : \"\";",
            html)
        self.assertIn("      ${rows}\n      ${noNavNote}\n", html)

    def test_detail_stale_wiring(self):
        html = self._html()
        self.assertIn(
            "if (d.stale && !d.no_stock_holdings) subParts.push(\"数据可能过期\");",
            html)

    def test_mrf_note_untouched(self):
        html = self._html()
        self.assertIn(": (f.is_mrf && f.dwjz == null)", html)
        self.assertIn("互认基金 · 净值不可用", html)


if __name__ == "__main__":
    unittest.main()
