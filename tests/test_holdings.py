"""Fund holdings Phase 1: records, watchlist linkage, math, isolation.

Covers the plan section 9.1-9.4 (records / watchlist linkage / math /
user isolation) against the real API. All DB writes go to a temp file
(app.DB_PATH patched in setUp); the real fund.db is never touched.
TestClient is used without a context manager so the lifespan background
loops never start. Upstream-touching background helpers are stubbed in
setUp (no network in tests): _schedule_user_refresh, _refresh_estimates,
_prewarm_one_guarded, _fetch_holders_bg, _resolve_fund_name.
"""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app, cn, frozen_time

CODE_A = "000001"
CODE_B = "000002"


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


def _seed_holding(uid, code, buy_date, shares, cost, note=""):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO user_holdings(user_id, fund_code, buy_date, shares, "
        "cost_amount, note, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (uid, code, buy_date, shares, cost, note,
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


def _seed_est(uid, entries, ts=None):
    """entries: [{fund_code, est_nav, nav_date, prev_dwjz}].

    ts: cache timestamp (epoch seconds); defaults to now. Pass the
    frozen moment's timestamp when the test pins time, so the seeded
    estimate counts as "today's estimate" for that moment.
    """
    app._est_cache[uid] = (ts if ts is not None else time.time(), {"funds": entries})


async def _noop_async(*args, **kwargs):
    return None


class HoldingsTestCase(unittest.TestCase):
    def setUp(self):
        global _TMPDIR, _TMP_DB
        _TMPDIR = tempfile.TemporaryDirectory()
        _TMP_DB = Path(_TMPDIR.name) / "test.db"
        patch.object(app, "DB_PATH", _TMP_DB).start()
        app.init_db()
        self.uid_a = _mk_user("alice", "password1")
        self.uid_b = _mk_user("bob", "password2")
        self.ca = _login("alice", "password1")
        self.cb = _login("bob", "password2")
        # Stub every background/upstream helper the endpoints may kick.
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
        _TMPDIR.cleanup()

    # -- records ------------------------------------------------------
    def test_post_creates_holding_and_auto_joins_watchlist_uncategorized(self):
        r = self.ca.post("/api/holdings", json={
            "fund_code": CODE_A, "fund_name": "华夏成长",
            "buy_date": "2026-11-20", "shares": "100", "cost_amount": "1000",
            "note": "首笔"})
        self.assertEqual(r.status_code, 200, r.text)
        hid = r.json()["id"]
        wl = self.ca.get("/api/watchlist").json()["funds"]
        self.assertEqual(len(wl), 1)
        self.assertEqual(wl[0]["fund_code"], CODE_A)
        self.assertEqual(wl[0]["fund_name"], "华夏成长")
        self.assertEqual(wl[0]["category"], "")
        got = self.ca.get("/api/holdings").json()
        self.assertEqual(got["summary"]["fund_count"], 1)
        self.assertEqual(len(got["funds"][0]["records"]), 1)
        self.assertEqual(got["funds"][0]["records"][0]["id"], hid)
        self.assertEqual(got["funds"][0]["group_name"], "未分组")
        self.assertEqual(got["funds"][0]["group_id"], "")

    def test_post_existing_watchlist_fund_no_duplicate(self):
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        r = self.ca.post("/api/holdings", json={
            "fund_code": CODE_A, "buy_date": "2026-11-20",
            "shares": "10", "cost_amount": "100"})
        self.assertEqual(r.status_code, 200, r.text)
        wl = self.ca.get("/api/watchlist").json()["funds"]
        self.assertEqual(len(wl), 1)

    def test_post_validation_rejects_bad_input(self):
        base = {"fund_code": CODE_A, "buy_date": "2026-11-20",
                "shares": "100", "cost_amount": "1000"}
        for bad, field in [
                ({"fund_code": "123"}, "bad code"),
                ({"fund_code": "abcdef"}, "bad code"),
                ({"shares": "0"}, "zero shares"),
                ({"shares": "-5"}, "negative shares"),
                ({"shares": "1.12345"}, "5dp shares"),
                ({"shares": "abc"}, "nan shares"),
                ({"cost_amount": "0"}, "zero cost"),
                ({"cost_amount": "-100"}, "negative cost"),
                ({"buy_date": "20/11/2026"}, "bad date"),
                ({"note": "x" * 201}, "long note")]:
            with self.subTest(field=field):
                r = self.ca.post("/api/holdings", json={**base, **bad})
                self.assertEqual(r.status_code, 400, (field, r.text))
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={**base, "buy_date": "2026-12-01"})
            self.assertEqual(r.status_code, 400, r.text)

    def test_post_defaults_buy_date_to_today(self):
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "shares": "10", "cost_amount": "100"})
        self.assertEqual(r.status_code, 200, r.text)
        rec = self.ca.get("/api/holdings").json()["funds"][0]["records"][0]
        self.assertEqual(rec["buy_date"], "2026-11-30")

    def test_post_same_day_multiple_records_allowed(self):
        for _ in range(2):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "buy_date": "2026-11-20",
                "shares": "10", "cost_amount": "100"})
            self.assertEqual(r.status_code, 200, r.text)
        recs = self.ca.get("/api/holdings").json()["funds"][0]["records"]
        self.assertEqual(len(recs), 2)

    def test_put_updates_fields_and_rejects_immutable(self):
        hid = _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        r = self.ca.put(f"/api/holdings/{hid}", json={
            "shares": "120", "cost_amount": "1100",
            "buy_date": "2026-11-21", "note": "加仓"})
        self.assertEqual(r.status_code, 200, r.text)
        rec = self.ca.get("/api/holdings").json()["funds"][0]["records"][0]
        self.assertEqual((rec["shares"], rec["cost_amount"],
                          rec["buy_date"], rec["note"]),
                         ("120", "1100", "2026-11-21", "加仓"))
        for bad in ({"fund_code": CODE_B}, {"user_id": "2"},
                    {"shares": "0"}, {"buy_date": "2026-12-01"}, {}):
            with self.subTest(bad=bad):
                with frozen_time(cn(2026, 11, 30, 10, 0)):
                    r = self.ca.put(f"/api/holdings/{hid}", json=bad)
                self.assertEqual(r.status_code, 400, (bad, r.text))
        r = self.ca.put("/api/holdings/99999", json={"shares": "5"})
        self.assertEqual(r.status_code, 404)

    def test_delete_record_keeps_watchlist(self):
        hid = _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        r = self.ca.delete(f"/api/holdings/{hid}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.ca.get("/api/watchlist").json()["funds"]), 1)
        got = self.ca.get("/api/holdings").json()
        self.assertEqual(got["funds"], [])
        self.assertEqual(got["summary"]["fund_count"], 0)
        self.assertEqual(got["summary"]["total_cost"], 0)
        r = self.ca.delete(f"/api/holdings/{hid}")
        self.assertEqual(r.status_code, 404)

    def test_decimal_precision_not_float(self):
        for _ in range(3):
            _seed_holding(self.uid_a, CODE_A, "2026-11-20", "0.0001", "0.01")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["total_shares"], "0.0003")
        self.assertEqual(f["total_cost"], 0.03)

    # -- watchlist linkage --------------------------------------------
    def test_watchlist_delete_blocked_with_holdings(self):
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        r = self.ca.delete(f"/api/watchlist/{item_id}")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("FUND_HAS_HOLDINGS", r.text)
        self.assertEqual(len(self.ca.get("/api/watchlist").json()["funds"]), 1)
        hid = self.ca.get("/api/holdings").json()["funds"][0]["records"][0]["id"]
        self.assertEqual(self.ca.delete(f"/api/holdings/{hid}").status_code, 200)
        r = self.ca.delete(f"/api/watchlist/{item_id}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.ca.get("/api/watchlist").json()["funds"], [])

    def test_watchlist_delete_without_holdings_ok(self):
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        self.assertEqual(self.ca.delete(f"/api/watchlist/{item_id}").status_code, 200)
        r = self.ca.delete("/api/watchlist/99999")
        self.assertEqual(r.status_code, 404)

    def test_category_move_and_delete_sync_to_holdings(self):
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        r = self.ca.post(f"/api/watchlist/{item_id}/category",
                         json={"category": "沪深300"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("沪深300", "沪深300"))
        r = self.ca.post("/api/categories/delete", json={"name": "沪深300"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("", "未分组"))

    # -- math / NAV ----------------------------------------------------
    def _seed_two_records_a(self):
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_holding(self.uid_a, CODE_A, "2026-11-25", "50", "600")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_nav(CODE_A, 12.0, 11.5)

    def test_get_intraday_uses_truenav_estimate(self):
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.ca.get("/api/holdings").json()
        f, s = got["funds"][0], got["summary"]
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]),
                         (12.5, "estimate", "2026-11-27"))
        self.assertEqual(f["total_shares"], "150")
        self.assertEqual(f["total_cost"], 1600)
        self.assertEqual(f["avg_cost"], 10.6667)
        self.assertEqual(f["market_value"], 1875.0)
        self.assertEqual(f["profit"], 275.0)
        self.assertEqual(f["profit_rate"], 17.19)
        self.assertEqual(f["day_profit"], 150.0)
        self.assertEqual(f["holding_days"], 10)
        self.assertEqual(s["total_market_value"], 1875.0)
        self.assertEqual(s["total_cost"], 1600)
        self.assertEqual(s["total_profit"], 275.0)
        self.assertEqual(s["total_profit_rate"], 17.19)
        self.assertEqual(s["total_day_profit"], 150.0)
        self.assertEqual((s["fund_count"], s["valued_fund_count"]), (1, 1))

    def test_get_after_close_uses_estimate_before_official_nav(self):
        # 16:00 Monday, today's official NAV not yet published
        # (nav_cache still dated 2026-11-27): use today's TrueNAV
        # estimate for NAV and day P&L, marked as an estimate.
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 16, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 16, 0)):
            f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["nav"], f["nav_type"]), (12.5, "estimate"))
        self.assertEqual(f["market_value"], 1875.0)
        self.assertEqual(f["profit"], 275.0)
        self.assertEqual(f["profit_rate"], 17.19)
        self.assertEqual(f["day_profit"], 150.0)

    def test_get_after_close_uses_official_nav_once_published(self):
        # Same evening, but today's official NAV (dated 2026-11-30) is
        # now in nav_cache: switch to official for NAV and day P&L.
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_holding(self.uid_a, CODE_A, "2026-11-25", "50", "600")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_nav(CODE_A, 12.2, 11.5, nav_date="2026-11-30",
                  prev_date="2026-11-27")
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 21, 30).timestamp())
        with frozen_time(cn(2026, 11, 30, 21, 30)):
            f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]),
                         (12.2, "official", "2026-11-30"))
        self.assertEqual(f["market_value"], 1830.0)
        self.assertEqual(f["profit"], 230.0)
        self.assertEqual(f["profit_rate"], 14.38)
        self.assertEqual(f["day_profit"], 105.0)

    def test_get_after_close_ignores_stale_estimate(self):
        # Estimate cached yesterday (Friday) is not today's estimate:
        # fall back to the latest official NAV.
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 27, 15, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 16, 0)):
            f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["nav"], f["nav_type"]), (12.0, "official"))
        self.assertEqual(f["day_profit"], 75.0)

    def test_dividend_mode_default_set_and_isolation(self):
        # Default is cash; setting reinvest persists and shows in GET.
        self._seed_two_records_a()
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["dividend_mode"], "cash")
        r = self.ca.put(f"/api/holdings/{CODE_A}/dividend-mode",
                        json={"dividend_mode": "reinvest"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["dividend_mode"], "reinvest")
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["dividend_mode"], "reinvest")
        # Someone else's fund: B holds nothing of CODE_A.
        self.assertEqual(self.cb.put(
            f"/api/holdings/{CODE_A}/dividend-mode",
            json={"dividend_mode": "reinvest"}).status_code, 404)
        # A fund the user does not hold cannot be set either.
        self.assertEqual(self.ca.put(
            f"/api/holdings/{CODE_B}/dividend-mode",
            json={"dividend_mode": "reinvest"}).status_code, 404)
        # Invalid mode value rejected, stored value unchanged.
        self.assertEqual(self.ca.put(
            f"/api/holdings/{CODE_A}/dividend-mode",
            json={"dividend_mode": "foo"}).status_code, 400)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["dividend_mode"], "reinvest")

    def test_get_non_trading_day_uses_official_nav(self):
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 28, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 28, 10, 0)):  # Saturday
            f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["nav"], f["nav_type"]), (12.0, "official"))

    def test_get_nav_missing_renders_unavailable(self):
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.ca.get("/api/holdings").json()
        f, s = got["funds"][0], got["summary"]
        self.assertEqual((f["nav"], f["nav_type"], f["nav_date"]), (None, None, None))
        self.assertIsNone(f["market_value"])
        self.assertIsNone(f["profit"])
        self.assertIsNone(f["day_profit"])
        self.assertIsNone(s["total_market_value"])
        self.assertIsNone(s["total_profit"])
        self.assertEqual(s["total_cost"], 1000)
        self.assertEqual(s["fund_count"], 1)
        self.assertEqual(s["valued_fund_count"], 0)

    def test_get_summary_mixes_valued_and_unvalued(self):
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        _seed_holding(self.uid_a, CODE_B, "2026-11-22", "10", "500")
        _seed_watch(self.uid_a, [(CODE_B, "另一只", "")])
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.ca.get("/api/holdings").json()
        s = got["summary"]
        self.assertEqual(got["funds"][0]["fund_code"], CODE_A)  # valued first
        self.assertEqual(s["total_market_value"], 1875.0)
        self.assertEqual(s["total_cost"], 2100)
        self.assertEqual(s["total_profit"], 275.0)
        self.assertEqual(s["total_profit_rate"], 13.1)
        self.assertEqual(s["total_day_profit"], 150.0)
        self.assertEqual((s["fund_count"], s["valued_fund_count"]), (2, 1))

    # -- isolation / auth ----------------------------------------------
    def test_user_isolation(self):
        hid = _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        self.assertEqual(self.cb.get("/api/holdings").json()["funds"], [])
        self.assertEqual(self.cb.get("/api/holdings").json()["summary"]["fund_count"], 0)
        self.assertEqual(self.cb.put(f"/api/holdings/{hid}", json={"shares": "5"}).status_code, 404)
        self.assertEqual(self.cb.delete(f"/api/holdings/{hid}").status_code, 404)
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        self.assertEqual(self.cb.delete(f"/api/watchlist/{item_id}").status_code, 404)
        # B can hold the same fund independently; A's data is untouched.
        r = self.cb.post("/api/holdings", json={
            "fund_code": CODE_A, "fund_name": "华夏成长",
            "buy_date": "2026-11-20", "shares": "10", "cost_amount": "100"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.ca.get("/api/holdings").json()["funds"][0]["records"]), 1)
        self.assertEqual(len(self.cb.get("/api/holdings").json()["funds"][0]["records"]), 1)

    def test_unauthenticated_401(self):
        c = TestClient(app.app)
        self.assertEqual(c.get("/api/holdings").status_code, 401)
        self.assertEqual(c.post("/api/holdings", json={
            "fund_code": CODE_A, "shares": "1", "cost_amount": "1"}).status_code, 401)
        self.assertEqual(c.put("/api/holdings/1", json={"shares": "1"}).status_code, 401)
        self.assertEqual(c.delete("/api/holdings/1").status_code, 401)


if __name__ == "__main__":
    unittest.main()
