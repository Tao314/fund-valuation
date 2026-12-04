"""Detail-page performance chart: dividend-reinvested (复权) returns.

008163 南方标普红利低波50ETF联接A paid 12 monthly dividends in the
year to 2026-12-02 (0.088/share). The chart used to divide raw unit NAVs
(DWJZ: -0.50% for 1y); the fund's own app and Eastmoney's rankhandler
both report the reinvested return (+8.02%). The fixture is the fund's
real 243 NAV days from Eastmoney lsjz (DWJZ + FHFCZ per-share dividend),
saved 2026-12-03; no live upstream is called.
"""
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests._common import app

FIX = Path(__file__).parent / "fixtures" / "nav_008163_1y.json"
CODE = "008163"

_TMPDIR = None
_TMP_DB = None


def _load_hist():
    rows = json.loads(FIX.read_text())
    # newest-first 4-tuples, as fetch_nav_history_detail returns them
    return [(r["date"], r["nav"], 0.0, r["div"]) for r in reversed(rows)]


def _window_ret(hist, days):
    """Same target-date lookup as fund_detail's y1: first row on/before
    latest-days, on the adjusted series."""
    adj = dict(app._adjusted_nav_series(hist))
    latest = datetime.strptime(hist[0][0], "%Y-%m-%d").date()
    target = latest - timedelta(days=days)
    old = next(h for h in hist
               if datetime.strptime(h[0], "%Y-%m-%d").date() <= target)
    return (adj[hist[0][0]] / adj[old[0]] - 1) * 100


class AdjustedNavTests(unittest.TestCase):
    def test_008163_1y_is_802(self):
        hist = _load_hist()
        self.assertEqual(len(hist), 243)
        # Fixture sanity: the DWJZ ratio is the old (wrong) number.
        dwjz = (hist[0][1] / hist[-1][1] - 1) * 100
        self.assertAlmostEqual(dwjz, -0.50, places=2)
        # Reinvested 1y must match 南方基金 App / rankhandler: +8.02%.
        self.assertAlmostEqual(_window_ret(hist, 365), 8.02, delta=0.05)

    def test_008163_windows_match_rankhandler(self):
        # Rankhandler (复权口径, calendar-month bases, 2026-12-02):
        # 1m 3.02 / 3m 7.9 / 6m 7.0. Our day-based windows use the same
        # bases here (30/90/180d land on the same trading days except
        # 6m, so check 6m against its calendar base explicitly).
        hist = _load_hist()
        self.assertAlmostEqual(_window_ret(hist, 30), 3.02, delta=0.05)
        self.assertAlmostEqual(_window_ret(hist, 90), 7.9, delta=0.1)
        adj = dict(app._adjusted_nav_series(hist))
        ret_6m_cal = (adj["2026-12-02"] / adj["2026-06-02"] - 1) * 100
        self.assertAlmostEqual(ret_6m_cal, 7.0, delta=0.05)

    def test_no_dividend_fund_unchanged(self):
        # Synthetic steady climber, no dividends: adjusted == DWJZ and
        # every window return equals the plain NAV ratio (bit-identical
        # to the pre-fix chart).
        hist = [(f"2026-11-{d:02d}", 1.0 + 0.01 * (29 - i), 0.0, 0.0)
                for i, d in enumerate(range(30, 0, -1))]
        adj = dict(app._adjusted_nav_series(hist))
        for date, nav, _c, _dv in hist:
            self.assertAlmostEqual(adj[date], nav, places=9)
        self.assertAlmostEqual(_window_ret(hist, 29),
                               (hist[0][1] / hist[-1][1] - 1) * 100, places=9)

    def test_dividend_outside_window_excluded(self):
        # One dividend before the window starts: the window return must
        # equal the DWJZ return (the dividend is not in the window), while
        # the full-period return includes it.
        rows = []
        for i in range(60):
            # 60 days, NAV drifts 1.00 -> 1.10, one 0.05 dividend on day 10
            rows.append((f"2026-10-{i + 1:02d}" if i < 31 else f"2026-11-{i - 30:02d}",
                         1.0 + 0.10 * i / 59, 0.0, 0.05 if i == 9 else 0.0))
        hist = list(reversed(rows))
        adj = dict(app._adjusted_nav_series(hist))
        # Full period includes the dividend: > DWJZ ratio.
        full_adj = (adj[hist[0][0]] / adj[hist[-1][0]] - 1) * 100
        full_dwjz = (hist[0][1] / hist[-1][1] - 1) * 100
        self.assertGreater(full_adj, full_dwjz + 4.0)
        # Window of the last 30 days (no dividend inside): identical.
        win_adj = _window_ret(hist, 30)
        latest = datetime.strptime(hist[0][0], "%Y-%m-%d").date()
        target = latest - timedelta(days=30)
        old = next(h for h in hist
                   if datetime.strptime(h[0], "%Y-%m-%d").date() <= target)
        win_dwjz = (hist[0][1] / old[1] - 1) * 100
        self.assertAlmostEqual(win_adj, win_dwjz, places=9)

    def test_fuyao_style_zero_div_rows(self):
        # fuyao fallback rows carry div 0 (no dividend field): adjusted
        # series falls back to DWJZ.
        hist = [("2026-12-02", 1.10, 0.5, 0.0),
                ("2026-12-01", 1.08, 0.4, 0.0),
                ("2026-11-30", 1.05, 0.3, 0.0)]
        adj = dict(app._adjusted_nav_series(hist))
        for date, nav, _c, _dv in hist:
            self.assertAlmostEqual(adj[date], nav, places=9)


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    conn = sqlite3.connect(_TMP_DB)
    conn.execute(
        "INSERT INTO users(username, password_hash, created_at) VALUES(?,?,?)",
        ("tester", app.hash_password("pw"), "2026-12-03T00:00:00"))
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
    rows = json.loads(FIX.read_text())
    now = time.time()
    with app.db() as conn:
        conn.executemany(
            "INSERT INTO fund_nav_history(fund_code, date, nav, change_pct, div, fetched_at)"
            " VALUES(?,?,?,?,?,?)",
            [(CODE, r["date"], r["nav"], 0.0, r["div"], now) for r in rows])


_EST = {"fund_type": "指数型", "is_mrf": False, "bond_est": False,
        "no_stock_holdings": False, "est_change_pct": 0.0, "est_nav": 1.1188,
        "est_change_pct_ext": None, "est_nav_ext": None,
        "nav_date": "2026-12-02", "dwjz": 1.1188, "jzzzl": -0.13,
        "prev_nav_date": "2026-12-01", "prev_dwjz": 1.1203, "prev_jzzzl": 0.55,
        "coverage_pct": 100.0, "report_label": None, "report_date": None}


class FundDetailAdjustedTests(unittest.TestCase):
    def test_detail_y1_and_adj_nav(self):
        _seed_history()
        with (patch.object(app, "_estimate_one", AsyncMock(return_value=_EST)),
              patch.object(app, "fetch_daily_closes", AsyncMock(return_value={})),
              patch.object(app, "resolve_fund_index", AsyncMock(return_value=None)),
              patch.object(app, "fetch_holdings",
                           AsyncMock(return_value={"holdings": []})),
              patch.object(app, "fetch_fund_holders", AsyncMock(return_value=None))):
            r = _login_client().get(f"/api/fund/{CODE}")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        # 1y on the reinvested series: +8.02%, not the DWJZ -0.50%.
        self.assertAlmostEqual(d["y1_return"], 8.02, delta=0.05)
        self.assertFalse(d["warming"])
        nav_hist = d["nav_history"]
        self.assertEqual(len(nav_hist), 243)
        newest = nav_hist[0]
        # NAV table still shows the unit NAV (DWJZ); adj_nav is separate.
        self.assertEqual(newest["date"], "2026-12-02")
        self.assertAlmostEqual(newest["nav"], 1.1188, places=4)
        self.assertAlmostEqual(newest["adj_nav"], 1.2146, delta=0.001)
        # Series base: adjusted == DWJZ on the oldest cached day.
        oldest = nav_hist[-1]
        self.assertEqual(oldest["date"], "2025-12-02")
        self.assertAlmostEqual(oldest["adj_nav"], oldest["nav"], places=4)


if __name__ == "__main__":
    unittest.main()
