"""Floating P&L estimate tag (2026-12-04, Tristan 08:56, rule A: tag only,
no change to the calculation).

Backend: summary["profit_estimated"] is True when any fund counted in
total_profit is valued off a TrueNAV estimate (nav_type == "estimate");
official-only, and pending funds (which never use the estimate), leave
it False. Frontend (tests/test_holdings_summary_display.js): the
per-fund card's floating P&L row reuses the nav row's .fc-state estimate
tag when nav_type == "estimate" (the summary card's tag was
removed 2026-12-11; the backend field stays). All DB writes go to a temp file (app.DB_PATH patched
in setUp); the real fund.db is never touched. Upstream helpers are
stubbed in setUp (no network in tests).
"""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app, cn, frozen_time

_TMP_DB = None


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


class ProfitEstimateTagTestCase(unittest.TestCase):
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

    def _seed_fund(self, code, name, shares, cost, nav_date="2026-12-03",
                   dwjz=1.8306, prev_dwjz=1.8438, prev_date="2026-12-02",
                   pending=False, pending_amount=None):
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO user_funds(user_id, fund_code, fund_name, "
            "sort_order, created_at) VALUES(1,?, ?,0,'2026-12-01T00:00:00')",
            (code, name))
        if pending:
            conn.execute(
                "INSERT INTO user_holdings(user_id, fund_code, buy_date, "
                "shares, cost_amount, shares_pending, pending_amount, "
                "created_at, updated_at) VALUES(1,?,'2026-12-01','0',"
                "?,1,?,'2026-12-01T00:00:00','2026-12-01T00:00:00')",
                (code, cost, pending_amount))
        else:
            conn.execute(
                "INSERT INTO user_holdings(user_id, fund_code, buy_date, "
                "shares, cost_amount, shares_pending, pending_amount, "
                "created_at, updated_at) VALUES(1,?,'2026-12-01',"
                "?,?,0,NULL,'2026-12-01T00:00:00','2026-12-01T00:00:00')",
                (code, shares, cost))
            conn.execute(
                "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, "
                "prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (code, nav_date, dwjz, -0.72, prev_date, prev_dwjz, 0.01,
                 time.time()))
        conn.commit()
        conn.close()

    def _seed_est(self, entries, ts):
        app._est_cache[self.uid] = (ts, {"funds": entries})

    def _get(self, moment):
        with frozen_time(moment):
            got = self.c.get("/api/holdings").json()
        return got["funds"], got["summary"]

    def test_estimate_fund_flags_summary(self):
        # 2026-12-04 15:30 post-close, today's estimate 1.82: the only
        # fund is estimate-valued, so the total is estimate-tagged.
        self._seed_fund("006810", "Taikang HK Bank Index C", "19843.5419", "37009.28")
        self._seed_est([{"fund_code": "006810", "est_nav": 1.82,
                         "nav_date": "2026-12-04", "prev_dwjz": 1.8306}],
                       ts=cn(2026, 12, 4, 15, 25).timestamp())
        funds, s = self._get(cn(2026, 12, 4, 15, 30))
        self.assertEqual(funds[0]["nav_type"], "estimate")
        self.assertTrue(s["profit_estimated"])
        self.assertIsNotNone(s["total_profit"])

    def test_official_only_summary_not_flagged(self):
        # 2026-12-04 08:40 pre-open, no estimate: official NAV only.
        self._seed_fund("006810", "Taikang HK Bank Index C", "19843.5419", "37009.28")
        funds, s = self._get(cn(2026, 12, 4, 8, 40))
        self.assertEqual(funds[0]["nav_type"], "official")
        self.assertFalse(s["profit_estimated"])

    def test_mixed_estimate_and_official_flags_summary(self):
        # One estimate fund among official ones is enough: the total
        # mixes both, so it is tagged.
        self._seed_fund("006810", "Taikang HK Bank Index C", "19843.5419", "37009.28")
        self._seed_fund("000001", "Fund One", "1000", "20000",
                        nav_date="2026-12-03", dwjz=20.00, prev_dwjz=19.90,
                        prev_date="2026-12-02")
        self._seed_est([{"fund_code": "006810", "est_nav": 1.82,
                         "nav_date": "2026-12-04", "prev_dwjz": 1.8306}],
                       ts=cn(2026, 12, 4, 15, 25).timestamp())
        funds, s = self._get(cn(2026, 12, 4, 15, 30))
        by_code = {f["fund_code"]: f for f in funds}
        self.assertEqual(by_code["006810"]["nav_type"], "estimate")
        self.assertEqual(by_code["000001"]["nav_type"], "official")
        self.assertTrue(s["profit_estimated"])

    def test_pending_fund_with_estimate_does_not_flag(self):
        # Pending fund has a cached estimate but never uses it (nav /
        # market value forced to None), so it must not tag the total.
        self._seed_fund("006810", "Taikang HK Bank Index C", "19843.5419", "37009.28")
        self._seed_fund("000002", "Fund Two", None, "10000",
                        pending=True, pending_amount="10000")
        self._seed_est([{"fund_code": "000002", "est_nav": 1.50,
                         "nav_date": "2026-12-04", "prev_dwjz": 1.50}],
                       ts=cn(2026, 12, 4, 15, 25).timestamp())
        funds, s = self._get(cn(2026, 12, 4, 15, 30))
        by_code = {f["fund_code"]: f for f in funds}
        self.assertTrue(by_code["000002"]["shares_pending"])
        self.assertIsNone(by_code["000002"]["nav_type"])
        self.assertFalse(s["profit_estimated"])


if __name__ == "__main__":
    unittest.main()
