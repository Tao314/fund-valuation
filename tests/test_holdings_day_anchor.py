"""Day-P&L anchor for the fallback to the latest official NAV
(2026-12-04 fix, Tristan 08:54: pre-open with no today's estimate,
day P&L shows 0).

Incident: 2026-12-04 08:40, before open, holdings showed day P&L
-375.35 (-0.42%); 006810 (QDII/HK leg, 19843.5419 shares) showed
-261.93. Root cause: _holding_nav_map's third branch -- no today's
estimate and no official NAV published today -- returned
prev=prev_dwjz, so day = 12-03 NAV - 12-02 NAV = yesterday's move.
The fix anchors that branch to the latest official NAV itself
(prev=nav), so day = 0; the displayed NAV, nav_type and nav_date are
unchanged. 006810 is itself the QDII leg of the incident, so this
covers QDII falling into the third branch too: _holding_nav_map has
no fund-type distinction.

Cases mirror /tmp/repro_day_pnl.py (not committed): A pre-open
no-est, B pre-open with-est, C Saturday, D post-close estimate,
E official NAV published. All DB writes go to a temp file (app.DB_PATH
patched in setUp); the real fund.db is never touched. Upstream
helpers are stubbed in setUp (no network in tests).
"""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app, cn, frozen_time

CODE = "006810"
SHARES = "19843.5419"
COST = "37009.28"


def _mk_user(username, password):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO users(username, password_hash, created_at) "
        "VALUES(?,?,?)",
        (username, app.hash_password(password), "2026-11-26T00:00:00"))
    uid = cur.lastrowid
    conn.commit()
    conn.close()
    return uid


def _login(username, password):
    c = TestClient(app.app)
    r = c.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


async def _noop_async(*args, **kwargs):
    return None


class DayAnchorTestCase(unittest.TestCase):
    def setUp(self):
        global _TMP_DB
        self._tmpdir = tempfile.TemporaryDirectory()
        _TMP_DB = Path(self._tmpdir.name) / "test.db"
        patch.object(app, "DB_PATH", _TMP_DB).start()
        app.init_db()
        self.uid = _mk_user("alice", "password1")
        self.c = _login("alice", "password1")
        patch.object(app, "_schedule_user_refresh",
                     lambda *a, **k: None).start()
        patch.object(app, "_refresh_estimates", _noop_async).start()
        patch.object(app, "_prewarm_one_guarded", _noop_async).start()
        patch.object(app, "_fetch_holders_bg", _noop_async).start()
        patch.object(app, "_resolve_fund_name", _noop_async).start()
        self.addCleanup(app._est_cache.clear)
        self.addCleanup(app._est_tasks.clear)

    def tearDown(self):
        patch.stopall()
        self._tmpdir.cleanup()

    def _seed_006810(self, nav_date="2026-12-03", dwjz=1.8306,
                     prev_dwjz=1.8438, prev_date="2026-12-02"):
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO user_funds(user_id, fund_code, fund_name, "
            "sort_order, created_at) VALUES(1,'006810',"
            "'泰康香港银行指数C',0,'2026-12-01T00:00:00')")
        conn.execute(
            "INSERT INTO user_holdings(user_id, fund_code, buy_date, "
            "shares, cost_amount, shares_pending, pending_amount, "
            "created_at, updated_at) VALUES(1,'006810','2026-12-01',"
            "?,?,0,NULL,'2026-12-01T00:00:00','2026-12-01T00:00:00')",
            (SHARES, COST))
        conn.execute(
            "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, "
            "prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
            "VALUES('006810',?,?,?, ?,?,?,?)",
            (nav_date, dwjz, -0.72, prev_date, prev_dwjz, 0.01,
             time.time()))
        conn.commit()
        conn.close()

    def _seed_est(self, entries, ts):
        app._est_cache[self.uid] = (ts, {"funds": entries})

    def _get(self, moment):
        with frozen_time(moment):
            got = self.c.get("/api/holdings").json()
        return got["funds"][0], got["summary"]

    def test_preopen_without_estimate_day_zero(self):
        # Repro A: 2026-12-04 08:40, trading day, no estimate cache.
        # Was -261.93 (yesterday's move); now 0. Displayed NAV stays
        # the latest official one: 1.8306, official, 2026-12-03.
        self._seed_006810()
        f, s = self._get(cn(2026, 12, 4, 8, 40))
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]),
                         (1.8306, "official", "2026-12-03"))
        self.assertEqual(f["market_value"], 36325.59)
        self.assertEqual(f["profit"], -683.69)
        self.assertEqual(f["day_profit"], 0.0)
        self.assertEqual(s["total_day_profit"], 0.0)
        self.assertEqual(s["total_day_profit_rate"], 0.0)
        self.assertEqual((s["up_count"], s["down_count"], s["flat_count"]),
                         (0, 0, 1))

    def test_preopen_with_estimate_day_zero_unchanged(self):
        # Repro B: same moment, today's estimate cached (1.8306, flat
        # vs the latest official NAV): day was already 0.0, stays 0.0.
        self._seed_006810()
        self._seed_est([{"fund_code": CODE, "est_nav": 1.8306,
                         "nav_date": "2026-12-04", "prev_dwjz": 1.8306}],
                       ts=cn(2026, 12, 4, 8, 35).timestamp())
        f, s = self._get(cn(2026, 12, 4, 8, 40))
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]),
                         (1.8306, "estimate", "2026-12-04"))
        self.assertEqual(f["day_profit"], 0.0)
        self.assertEqual(s["total_day_profit"], 0.0)

    def test_saturday_day_zero(self):
        # Repro C: 2026-12-05 10:00 Saturday, non-trading day, no
        # estimate. Was -261.93 (Friday's move replayed); now 0.
        self._seed_006810()
        f, s = self._get(cn(2026, 12, 5, 10, 0))
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]),
                         (1.8306, "official", "2026-12-03"))
        self.assertEqual(f["day_profit"], 0.0)
        self.assertEqual(s["total_day_profit"], 0.0)
        self.assertEqual((s["up_count"], s["down_count"], s["flat_count"]),
                         (0, 0, 1))

    def test_postclose_estimate_day_unchanged(self):
        # Repro D: 2026-12-04 15:30 post-close, today's estimate 1.82
        # off the latest official 1.8306: day stays -210.34.
        self._seed_006810()
        self._seed_est([{"fund_code": CODE, "est_nav": 1.82,
                         "nav_date": "2026-12-04", "prev_dwjz": 1.8306}],
                       ts=cn(2026, 12, 4, 15, 25).timestamp())
        f, s = self._get(cn(2026, 12, 4, 15, 30))
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]),
                         (1.82, "estimate", "2026-12-04"))
        self.assertEqual(f["market_value"], 36115.25)
        self.assertEqual(f["day_profit"], -210.34)
        self.assertEqual(s["total_day_profit"], -210.34)
        self.assertEqual(s["total_day_profit_rate"], -0.58)
        self.assertEqual((s["up_count"], s["down_count"], s["flat_count"]),
                         (0, 1, 0))

    def test_official_published_day_unchanged(self):
        # Repro E: 2026-12-04 22:00, today's official NAV (1.82)
        # published: day is today's published move, stays -210.34.
        self._seed_006810(nav_date="2026-12-04", dwjz=1.82,
                          prev_dwjz=1.8306, prev_date="2026-12-03")
        f, s = self._get(cn(2026, 12, 4, 22, 0))
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]),
                         (1.82, "official", "2026-12-04"))
        self.assertEqual(f["market_value"], 36115.25)
        self.assertEqual(f["day_profit"], -210.34)
        self.assertEqual(s["total_day_profit"], -210.34)
        self.assertEqual(s["total_day_profit_rate"], -0.58)


if __name__ == "__main__":
    unittest.main()
