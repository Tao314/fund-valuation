"""Holdings summary card display (2026-12-03): count line with up/down
split, P&L percentages (no parens, signed, fund-card format), bottom
grid removed, per-category headers carry the same figures.

Backend: _holding_totals is the single shared computation for the total
card and the per-category groups (summary["groups"]). No live data:
NAV/prev NAV are seeded in nav_cache, frozen time pins the read.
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


def _seed_watch(uid, funds):
    """funds: [(code, name, category)]."""
    conn = sqlite3.connect(_TMP_DB)
    for i, (code, name, cat) in enumerate(funds):
        conn.execute(
            "INSERT INTO user_funds(user_id, fund_code, fund_name, "
            "sort_order, category, created_at) VALUES(?,?,?,?,?,?)",
            (uid, code, name, i, cat, "2026-11-26T00:00:00"))
    conn.commit()
    conn.close()


def _seed_holding(uid, code, buy_date, shares, cost):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO user_holdings(user_id, fund_code, buy_date, shares, "
        "cost_amount, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
        (uid, code, buy_date, shares, cost,
         "2026-11-26T00:00:00", "2026-11-26T00:00:00"))
    hid = cur.lastrowid
    conn.commit()
    conn.close()
    return hid


def _seed_nav(code, dwjz, prev_dwjz, nav_date="2026-11-27", prev_date="2026-11-26"):
    conn = sqlite3.connect(_TMP_DB)
    conn.execute(
        "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, "
        "prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (code, nav_date, dwjz, 0.0, prev_date, prev_dwjz, 0.0, time.time()))
    conn.commit()
    conn.close()


async def _noop_async(*args, **kwargs):
    return None


class HoldingsSummaryDisplayTestCase(unittest.TestCase):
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

    def tearDown(self):
        patch.stopall()
        self._tmpdir.cleanup()

    # 9 funds, 1000 shares each; totals match Tristan's card:
    # MV 154114.19, cost 197369.42, profit -43255.23 (-21.92%),
    # day -547.43 (-0.35%); up 2 / down 5 / flat 2.
    NINE = [
        # code, name, category, cost, nav, prev
        ("000001", "基金一", "指数", "50000", 40.00, 40.10),
        ("000002", "基金二", "指数", "25000", 20.00, 19.90),
        ("000003", "基金三", "指数", "22000", 18.00, 18.00),
        ("000004", "基金四", "指数", "20000", 15.00, 15.20),
        ("000005", "基金五", "指数", "18000", 14.00, 13.95),
        ("000006", "基金六", "债券", "17000", 13.00, 13.05),
        ("000007", "基金七", "债券", "16000", 12.00, 12.00),
        ("000008", "基金八", "债券", "15000", 11.00, 11.10),
        ("000009", "基金九", "债券", "14369.42", 11.11419, 11.36162),
    ]

    def _seed_nine(self):
        _seed_watch(self.uid, [(c, n, cat) for c, n, cat, _, _, _ in self.NINE])
        for code, _n, _cat, cost, nav, prev in self.NINE:
            _seed_holding(self.uid, code, "2026-11-20", "1000", cost)
            _seed_nav(code, nav, prev)

    def test_nine_fund_example(self):
        self._seed_nine()
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.c.get("/api/holdings").json()
        s = got["summary"]
        self.assertEqual(s["total_market_value"], 154114.19)
        self.assertEqual(s["total_cost"], 197369.42)
        self.assertEqual(s["total_profit"], -43255.23)
        self.assertEqual(s["total_profit_rate"], -21.92)
        self.assertEqual(s["total_day_profit"], -547.43)
        self.assertEqual(s["total_day_profit_rate"], -0.35)
        self.assertEqual((s["fund_count"], s["up_count"], s["down_count"],
                          s["flat_count"]), (9, 2, 5, 2))
        groups = {g["group_name"]: g for g in s["groups"]}
        self.assertEqual(set(groups), {"指数", "债券"})
        a = groups["指数"]
        self.assertEqual((a["market_value"], a["cost"], a["profit"],
                          a["profit_rate"]),
                         (107000.0, 135000.0, -28000.0, -20.74))
        self.assertEqual((a["day_profit"], a["day_profit_rate"]), (-150.0, -0.14))
        self.assertEqual((a["fund_count"], a["up_count"], a["down_count"],
                          a["flat_count"]), (5, 2, 2, 1))
        b = groups["债券"]
        self.assertEqual((b["market_value"], b["cost"], b["profit"],
                          b["profit_rate"]),
                         (47114.19, 62369.42, -15255.23, -24.46))
        self.assertEqual((b["day_profit"], b["day_profit_rate"]), (-397.43, -0.84))
        self.assertEqual((b["fund_count"], b["up_count"], b["down_count"],
                          b["flat_count"]), (4, 0, 3, 1))
        # groups reconcile with the total
        self.assertEqual(round(sum(g["market_value"] for g in s["groups"]), 2),
                         s["total_market_value"])
        self.assertEqual(round(sum(g["day_profit"] for g in s["groups"]), 2),
                         s["total_day_profit"])

    def test_split_counts_flat_and_pending(self):
        # up (+10), flat (day 0), pending (no NAV -> flat): 1/0/2
        _seed_watch(self.uid, [("000001", "涨基", ""), ("000002", "平基", ""),
                               ("000003", "待录基", "")])
        _seed_holding(self.uid, "000001", "2026-11-20", "100", "1000")
        _seed_nav("000001", 11.00, 10.90)
        _seed_holding(self.uid, "000002", "2026-11-20", "100", "1000")
        _seed_nav("000002", 10.00, 10.00)
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO user_holdings(user_id, fund_code, buy_date, shares, "
            "cost_amount, shares_pending, pending_amount, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (self.uid, "000003", "2026-11-20", "0", "500", 1, "500",
             "2026-11-26T00:00:00", "2026-11-26T00:00:00"))
        conn.commit()
        conn.close()
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.c.get("/api/holdings").json()
        s = got["summary"]
        self.assertEqual((s["fund_count"], s["valued_fund_count"],
                          s["pending_fund_count"]), (3, 2, 1))
        self.assertEqual((s["up_count"], s["down_count"], s["flat_count"]),
                         (1, 0, 2))
        self.assertEqual(s["total_day_profit"], 10.0)
        self.assertEqual(s["total_market_value"], 2100.0)
        # pending cost stays out of the money totals
        self.assertEqual(s["total_cost"], 2000.0)
        self.assertEqual(len(s["groups"]), 1)
        g = s["groups"][0]
        self.assertEqual(g["group_name"], "未分组")
        self.assertEqual((g["up_count"], g["down_count"], g["flat_count"]),
                         (1, 0, 2))

    def test_empty_holdings(self):
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.c.get("/api/holdings").json()
        s = got["summary"]
        self.assertEqual(s["fund_count"], 0)
        self.assertEqual(s["groups"], [])
        self.assertIsNone(s["total_market_value"])
        self.assertIsNone(s["total_profit_rate"])
        self.assertIsNone(s["total_day_profit_rate"])
        self.assertEqual((s["up_count"], s["down_count"], s["flat_count"]),
                         (0, 0, 0))

    def test_day_rate_none_without_prev_nav(self):
        # valued fund, no prev NAV: day P&L and day rate are both None,
        # the fund counts as flat.
        _seed_watch(self.uid, [("000001", "无昨基", "")])
        _seed_holding(self.uid, "000001", "2026-11-20", "100", "1000")
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, "
            "prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("000001", "2026-11-27", 12.0, 0.0, None, None, 0.0, time.time()))
        conn.commit()
        conn.close()
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.c.get("/api/holdings").json()
        s = got["summary"]
        self.assertEqual(s["total_market_value"], 1200.0)
        self.assertIsNone(s["total_day_profit"])
        self.assertIsNone(s["total_day_profit_rate"])
        self.assertEqual((s["up_count"], s["down_count"], s["flat_count"]),
                         (0, 0, 1))


if __name__ == "__main__":
    unittest.main()
