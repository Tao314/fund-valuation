"""Fund holdings after the 2026-12-01 rework: amount/profit/days entry,
holdings independent of the watchlist, no note field.

Entry model: POST takes holding amount (market value at the
confirmed NAV), profit (floating P&L vs the confirmed NAV, may be
negative) and holding days; the backend converts them with the fund's
latest official confirmed NAV only (today's TrueNAV estimate is never
used for entry; a fund with no confirmed NAV yet is accepted as
pending — shares wait for the first official NAV, see
_backfill_pending_shares) into shares / cost / buy_date and stores
one opening buy record per fund per user in v1.
PUT edits the same three inputs and re-derives the record. All DB
writes go to a temp file (app.DB_PATH patched in setUp); the real
fund.db is never touched. TestClient is used without a context manager
so the lifespan background loops never start. Upstream-touching
background helpers are stubbed in setUp (no network in tests):
_schedule_user_refresh, _refresh_estimates, _prewarm_one_guarded,
_fetch_holders_bg, _resolve_fund_name.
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

    # -- entry: amount / profit / days ---------------------------------
    def test_post_converts_amount_profit_days(self):
        # Monday 2026-11-30, latest official NAV 12.0: shares =
        # 1875 / 12 = 156.25, cost = 1875 - 275 = 1600, buy_date =
        # today - 10 days. No watchlist row is created.
        _seed_nav(CODE_A, 12.0, 11.5)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1875",
                "profit": "275", "holding_days": "10"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["shares"], "156.25")
        self.assertEqual(r.json()["cost_amount"], "1600")
        self.assertEqual(r.json()["buy_date"], "2026-11-20")
        self.assertEqual(r.json()["nav_type"], "official")
        self.assertEqual(r.json()["dividend_mode"], "reinvest")
        self.assertEqual(self.ca.get("/api/watchlist").json()["funds"], [])
        got = self.ca.get("/api/holdings").json()
        self.assertEqual(got["summary"]["fund_count"], 1)
        rec = got["funds"][0]["records"][0]
        self.assertEqual(rec["id"], r.json()["id"])
        self.assertNotIn("note", rec)
        self.assertEqual(got["funds"][0]["group_name"], "未分组")

    def test_post_accepts_estimate_only_nav_as_pending(self):
        # No confirmed NAV yet (today's TrueNAV estimate alone): the
        # entry is still accepted, as a pending holding — cost needs
        # no NAV (1875 - 275 = 1600), shares wait for the first
        # official NAV. The estimate is never used to value it.
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1875",
                "profit": "275", "holding_days": "10"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["shares"])
        self.assertTrue(r.json()["shares_pending"])
        self.assertEqual(r.json()["cost_amount"], "1600")
        self.assertEqual(r.json()["buy_date"], "2026-11-20")
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.ca.get("/api/holdings").json()
        f, s = got["funds"][0], got["summary"]
        self.assertTrue(f["shares_pending"])
        self.assertIsNone(f["total_shares"])
        self.assertIsNone(f["nav"])
        self.assertIsNone(f["market_value"])
        self.assertIsNone(f["profit"])
        self.assertIsNone(f["confirmed_nav"])
        self.assertIsNone(f["confirmed_amount"])
        self.assertIsNone(f["confirmed_profit"])
        self.assertEqual(f["total_cost"], 1600)
        self.assertEqual((f["pending_amount"], f["pending_profit"]),
                         (1875.0, 275.0))
        self.assertTrue(f["records"][0]["shares_pending"])
        self.assertEqual((s["fund_count"], s["valued_fund_count"],
                          s["pending_fund_count"]), (1, 0, 1))
        self.assertIsNone(s["total_market_value"])
        self.assertEqual(s["total_cost"], 0)

    def test_post_prefers_official_over_estimate(self):
        # Both exist: conversion uses the official NAV (12.0), never
        # today's estimate (12.5). shares = 1875 / 12 = 156.25.
        _seed_nav(CODE_A, 12.0, 11.5)
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1875",
                "profit": "275", "holding_days": "10"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["shares"], r.json()["nav_type"]),
                         ("156.25", "official"))

    def test_post_accepts_without_any_nav_as_pending(self):
        # No NAV anywhere (not even an estimate): same pending path.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1875",
                "profit": "275", "holding_days": "10"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["shares_pending"])
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertTrue(f["shares_pending"])
        self.assertIsNone(f["market_value"])
        self.assertIsNone(f["total_shares"])

    def test_pending_backfills_when_official_nav_lands(self):
        # POST with no NAV -> pending; the first GET after the
        # official NAV lands backfills shares (1875 / 12 = 156.25)
        # and the card recovers on that very read.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1875",
                "profit": "275", "holding_days": "10"})
        self.assertEqual(r.status_code, 200, r.text)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertTrue(f["shares_pending"])
        _seed_nav(CODE_A, 12.0, 11.5)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.ca.get("/api/holdings").json()
        f, s = got["funds"][0], got["summary"]
        self.assertFalse(f["shares_pending"])
        self.assertEqual(f["total_shares"], "156.25")
        self.assertEqual(f["records"][0]["shares"], "156.25")
        self.assertFalse(f["records"][0]["shares_pending"])
        self.assertIsNone(f["pending_amount"])
        self.assertIsNone(f["pending_profit"])
        self.assertEqual((f["market_value"], f["profit"]), (1875.0, 275.0))
        self.assertEqual((f["confirmed_nav"], f["confirmed_amount"],
                          f["confirmed_profit"]), (12.0, 1875.0, 275.0))
        self.assertEqual(s["pending_fund_count"], 0)
        self.assertEqual(s["total_cost"], 1600)
        # The fill persists: a later read stays filled.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["total_shares"], "156.25")

    def test_pending_put_edits_amount_profit_without_nav(self):
        # A pending holding edits amount / profit with no NAV at all:
        # cost recomputes, shares stay pending against the new amount.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1875",
                "profit": "275", "holding_days": "10"})
        hid = r.json()["id"]
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}", json={
                "market_value": "2000", "profit": "400"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertTrue(f["shares_pending"])
        self.assertEqual((f["pending_amount"], f["pending_profit"]),
                         (2000.0, 400.0))
        self.assertEqual(f["total_cost"], 1600)
        self.assertEqual(f["records"][0]["cost_amount"], "1600")
        # Profit alone: amount stays 2000, cost moves to 1900.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}", json={"profit": "100"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertTrue(f["shares_pending"])
        self.assertEqual((f["pending_amount"], f["pending_profit"]),
                         (2000.0, 100.0))
        self.assertEqual(f["total_cost"], 1900)
        # Profit >= amount still rejected; days alone still works.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}", json={"profit": "2000"})
        self.assertEqual(r.status_code, 400, r.text)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}", json={"holding_days": "5"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["records"][0]["buy_date"], "2026-11-25")
        self.assertTrue(f["shares_pending"])

    def test_pending_put_backfills_when_nav_lands(self):
        # NAV lands after entry: the next amount / profit edit
        # converts normally (1875 / 12 = 156.25) and clears pending.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1875",
                "profit": "275", "holding_days": "10"})
        hid = r.json()["id"]
        _seed_nav(CODE_A, 12.0, 11.5)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}", json={"profit": "100"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertFalse(f["shares_pending"])
        self.assertEqual((f["records"][0]["shares"],
                          f["records"][0]["cost_amount"]),
                         ("156.25", "1775"))
        self.assertEqual((f["market_value"], f["profit"]), (1875.0, 100.0))

    def test_pending_excluded_from_summary_totals(self):
        # One valued fund + one pending fund: money totals only cover
        # the valued one, but fund_count still counts the pending one.
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_B, "market_value": "1000",
                "profit": "100", "holding_days": "3"})
        self.assertEqual(r.status_code, 200, r.text)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.ca.get("/api/holdings").json()
        s = got["summary"]
        funds = {f["fund_code"]: f for f in got["funds"]}
        self.assertTrue(funds[CODE_B]["shares_pending"])
        self.assertIsNone(funds[CODE_B]["market_value"])
        self.assertEqual(s["total_market_value"], 1875.0)
        self.assertEqual(s["total_cost"], 1600)
        self.assertEqual(s["total_profit"], 275.0)
        self.assertEqual(s["total_profit_rate"], 17.19)
        self.assertEqual(s["total_day_profit"], 75.0)
        self.assertEqual((s["fund_count"], s["valued_fund_count"],
                          s["pending_fund_count"]), (2, 1, 1))

    def test_post_rejects_duplicate_fund(self):
        # v1: one opening record per fund; a second add is a top-up
        # and is not offered yet.
        _seed_nav(CODE_A, 12.0, 11.5)
        body = {"fund_code": CODE_A, "market_value": "1200",
                "profit": "200", "holding_days": "5"}
        self.assertEqual(self.ca.post("/api/holdings", json=body).status_code, 200)
        r = self.ca.post("/api/holdings", json=body)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(
            len(self.ca.get("/api/holdings").json()["funds"][0]["records"]), 1)

    def test_post_overwrite_replaces_existing_record(self):
        # Screenshot re-import (2026-12-01): overwrite=true deletes
        # the fund's old records in the same transaction and stores
        # the new opening entry; without the flag the duplicate is
        # still a 400.
        _seed_nav(CODE_A, 12.0, 11.5)
        first = {"fund_code": CODE_A, "market_value": "1200",
                 "profit": "200", "holding_days": "5",
                 "dividend_mode": "reinvest"}
        r = self.ca.post("/api/holdings", json=first)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.ca.post("/api/holdings", json=first).status_code, 400)
        self.assertEqual(self.ca.post("/api/holdings", json={**first, "overwrite": False}).status_code, 400)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "2400",
                "profit": "400", "holding_days": "10",
                "dividend_mode": "cash", "overwrite": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["shares"], "200")
        self.assertEqual(r.json()["cost_amount"], "2000")
        self.assertEqual(r.json()["buy_date"], "2026-11-20")
        self.assertEqual(r.json()["dividend_mode"], "cash")
        got = self.ca.get("/api/holdings").json()
        self.assertEqual(got["summary"]["fund_count"], 1)
        recs = got["funds"][0]["records"]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["id"], r.json()["id"])
        self.assertEqual(got["funds"][0]["dividend_mode"], "cash")

    def test_post_overwrite_clears_multiple_and_pending_records(self):
        # Every old record of the fund is dropped — a seeded second
        # record and a pending one (entered with no confirmed NAV) —
        # so only the new entry survives.
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        r = self.ca.post("/api/holdings", json={
            "fund_code": CODE_B, "market_value": "1000",
            "profit": "100", "holding_days": "2"})
        self.assertEqual(r.status_code, 200, r.text)  # pending: no NAV
        self.assertTrue(r.json()["shares_pending"])
        _seed_nav(CODE_A, 12.0, 11.5)
        _seed_nav(CODE_B, 10.0, 9.5)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.post("/api/holdings", json={
                "fund_code": CODE_A, "market_value": "1200",
                "profit": "200", "holding_days": "5", "overwrite": True})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.ca.post("/api/holdings", json={
            "fund_code": CODE_B, "market_value": "2000",
            "profit": "0", "holding_days": "1", "overwrite": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["shares_pending"])
        self.assertEqual(r.json()["shares"], "200")
        got = self.ca.get("/api/holdings").json()
        self.assertEqual(got["summary"]["fund_count"], 2)
        by_code = {f["fund_code"]: f for f in got["funds"]}
        self.assertEqual(len(by_code[CODE_A]["records"]), 1)
        self.assertEqual(len(by_code[CODE_B]["records"]), 1)
        self.assertFalse(by_code[CODE_B]["records"][0]["shares_pending"])

    def test_post_validation_rejects_bad_input(self):
        _seed_nav(CODE_A, 12.0, 11.5)
        base = {"fund_code": CODE_A, "market_value": "1000",
                "profit": "100", "holding_days": "10"}
        for bad, field in [
                ({"fund_code": "123"}, "bad code"),
                ({"fund_code": "abcdef"}, "bad code"),
                ({"market_value": "0"}, "zero amount"),
                ({"market_value": "-100"}, "negative amount"),
                ({"market_value": "abc"}, "nan amount"),
                ({"profit": "abc"}, "nan profit"),
                ({"market_value": "100", "profit": "100"}, "profit == amount"),
                ({"market_value": "100", "profit": "150"}, "profit > amount"),
                ({"holding_days": "-1"}, "negative days"),
                ({"holding_days": "abc"}, "nan days"),
                ({"holding_days": "1.5"}, "fractional days"),
                ({"holding_days": "36501"}, "days too big"),
                ({"dividend_mode": "foo"}, "bad dividend mode")]:
            with self.subTest(field=field):
                r = self.ca.post("/api/holdings", json={**base, **bad})
                self.assertEqual(r.status_code, 400, (field, r.text))

    def test_post_dividend_mode_at_creation(self):
        _seed_nav(CODE_A, 12.0, 11.5)
        _seed_nav(CODE_B, 10.0, 9.5)
        r = self.ca.post("/api/holdings", json={
            "fund_code": CODE_A, "market_value": "1200",
            "profit": "200", "holding_days": "5",
            "dividend_mode": "reinvest"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["dividend_mode"], "reinvest")
        r = self.ca.post("/api/holdings", json={
            "fund_code": CODE_B, "market_value": "1000",
            "profit": "0", "holding_days": "3"})
        self.assertEqual(r.status_code, 200, r.text)
        funds = {f["fund_code"]: f for f in self.ca.get("/api/holdings").json()["funds"]}
        self.assertEqual(funds[CODE_A]["dividend_mode"], "reinvest")
        self.assertEqual(funds[CODE_B]["dividend_mode"], "reinvest")

    def test_post_watchlist_fund_untouched(self):
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_nav(CODE_A, 12.0, 11.5)
        r = self.ca.post("/api/holdings", json={
            "fund_code": CODE_A, "market_value": "1200",
            "profit": "200", "holding_days": "5"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.ca.get("/api/watchlist").json()["funds"]), 1)

    def test_put_recomputes_from_amount_profit_days(self):
        hid = _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_nav(CODE_A, 12.0, 11.5)
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}", json={
                "market_value": "1875", "profit": "275",
                "holding_days": "10"})
        self.assertEqual(r.status_code, 200, r.text)
        rec = self.ca.get("/api/holdings").json()["funds"][0]["records"][0]
        self.assertEqual((rec["shares"], rec["cost_amount"], rec["buy_date"]),
                         ("156.25", "1600", "2026-11-20"))
        self.assertNotIn("note", rec)
        # Days alone: only buy_date moves, no NAV needed.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}", json={"holding_days": "5"})
        self.assertEqual(r.status_code, 200, r.text)
        rec = self.ca.get("/api/holdings").json()["funds"][0]["records"][0]
        self.assertEqual((rec["shares"], rec["cost_amount"], rec["buy_date"]),
                         ("156.25", "1600", "2026-11-25"))
        # Profit alone: amount stays (shares x NAV), cost moves.
        r = self.ca.put(f"/api/holdings/{hid}", json={"profit": "100"})
        self.assertEqual(r.status_code, 200, r.text)
        rec = self.ca.get("/api/holdings").json()["funds"][0]["records"][0]
        self.assertEqual((rec["shares"], rec["cost_amount"]),
                         ("156.25", "1775"))
        for bad in ({"fund_code": CODE_B}, {"user_id": "2"},
                    {"market_value": "0"}, {"profit": "abc"},
                    {"holding_days": "-1"}, {}):
            with self.subTest(bad=bad):
                with frozen_time(cn(2026, 11, 30, 10, 0)):
                    r = self.ca.put(f"/api/holdings/{hid}", json=bad)
                self.assertEqual(r.status_code, 400, (bad, r.text))
        r = self.ca.put("/api/holdings/99999",
                        json={"market_value": "100", "profit": "0",
                              "holding_days": "1"})
        self.assertEqual(r.status_code, 404)

    def test_put_rejects_estimate_only_nav(self):
        # Same rule on edit: estimate alone cannot recompute shares /
        # cost; only a confirmed NAV can.
        hid = _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}",
                            json={"market_value": "1200"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("暂无确认净值", r.text)

    def test_get_confirmed_nav_fields(self):
        # Card figures stay estimate-based (market_value 150 x 12.5),
        # while the confirmed-NAV figures anchor the edit prefill:
        # confirmed_amount = 150 x 12.0 = 1800, confirmed_profit =
        # 1800 - 1600 = 200, dated 2026-11-27.
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 12.5,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["market_value"], f["profit"]), (1875.0, 275.0))
        self.assertEqual((f["confirmed_nav"], f["confirmed_nav_date"]),
                         (12.0, "2026-11-27"))
        self.assertEqual((f["confirmed_amount"], f["confirmed_profit"]),
                         (1800.0, 200.0))

    def test_put_rejects_without_nav_when_recomputing(self):
        hid = _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}",
                            json={"market_value": "1200"})
        self.assertEqual(r.status_code, 400, r.text)
        # Days-only edit needs no NAV and still works.
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            r = self.ca.put(f"/api/holdings/{hid}",
                            json={"holding_days": "3"})
        self.assertEqual(r.status_code, 200, r.text)
        rec = self.ca.get("/api/holdings").json()["funds"][0]["records"][0]
        self.assertEqual(rec["buy_date"], "2026-11-27")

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

    # -- watchlist independence ----------------------------------------
    def test_watchlist_delete_no_longer_blocked_with_holdings(self):
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        r = self.ca.delete(f"/api/watchlist/{item_id}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.ca.get("/api/watchlist").json()["funds"], [])
        # Holdings are untouched by the watchlist delete.
        got = self.ca.get("/api/holdings").json()
        self.assertEqual(got["summary"]["fund_count"], 1)
        self.assertEqual(got["funds"][0]["group_name"], "未分组")

    def test_watchlist_delete_without_holdings_ok(self):
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        self.assertEqual(self.ca.delete(f"/api/watchlist/{item_id}").status_code, 200)
        r = self.ca.delete("/api/watchlist/99999")
        self.assertEqual(r.status_code, 404)

    def test_watchlist_category_change_no_longer_moves_holdings(self):
        # Holdings categories are a separate namespace since 2026-12-01:
        # the first GET copies the watchlist category once, and later
        # watchlist moves / deletes leave the holdings group alone.
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        r = self.ca.post(f"/api/watchlist/{item_id}/category",
                         json={"category": "沪深300"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("沪深300", "沪深300"))
        r = self.ca.post(f"/api/watchlist/{item_id}/category",
                         json={"category": "中证500"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("沪深300", "沪深300"))
        r = self.ca.post("/api/categories/delete", json={"name": "中证500"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("沪深300", "沪深300"))

    # -- holdings categories: separate namespace ----------------------
    def test_holding_categories_crud(self):
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        self.assertEqual(self.ca.get("/api/holdings").json()["categories"], [])
        r = self.ca.post("/api/holding-categories", json={"name": "全球"})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.ca.post("/api/holding-categories", json={"name": "全球"})
        self.assertEqual(r.status_code, 400)
        r = self.ca.post("/api/holding-categories", json={"name": "未分组"})
        self.assertEqual(r.status_code, 400)
        r = self.ca.post("/api/holding-categories", json={"name": "x" * 21})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.ca.get("/api/holdings").json()["categories"], ["全球"])
        r = self.ca.post("/api/holding-categories", json={"name": "国内"})
        self.assertEqual(r.status_code, 200, r.text)
        # set fund category, then rename follows the fund
        r = self.ca.put(f"/api/holdings/{CODE_A}/category", json={"category": "全球"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("全球", "全球"))
        r = self.ca.post("/api/holding-categories/rename", json={"old": "全球", "new": "海外"})
        self.assertEqual(r.status_code, 200, r.text)
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("海外", "海外"))
        r = self.ca.post("/api/holding-categories/rename", json={"old": "海外", "new": "国内"})
        self.assertEqual(r.status_code, 400)
        r = self.ca.post("/api/holding-categories/rename", json={"old": "不存在", "new": "x"})
        self.assertEqual(r.status_code, 404)
        # reorder: order is the returned categories order
        r = self.ca.post("/api/holding-categories/reorder", json={"names": ["国内", "海外"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.ca.get("/api/holdings").json()["categories"], ["国内", "海外"])
        r = self.ca.post("/api/holding-categories/reorder", json={"names": ["国内"]})
        self.assertEqual(r.status_code, 400)
        # delete: fund falls back to ungrouped
        r = self.ca.post("/api/holding-categories/delete", json={"name": "海外"})
        self.assertEqual(r.status_code, 200, r.text)
        d = self.ca.get("/api/holdings").json()
        self.assertEqual(d["categories"], ["国内"])
        self.assertEqual((d["funds"][0]["group_id"], d["funds"][0]["group_name"]), ("", "未分组"))
        r = self.ca.post("/api/holding-categories/delete", json={"name": "海外"})
        self.assertEqual(r.status_code, 404)

    def test_migration_copies_watchlist_categories_once(self):
        _seed_watch(self.uid_a, [(CODE_A, "基金A", "全球"), (CODE_B, "基金B", "")])
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_holding(self.uid_a, CODE_B, "2026-11-20", "200", "2000")
        _seed_holding(self.uid_a, "000003", "2026-11-20", "300", "3000")
        d = self.ca.get("/api/holdings").json()
        by_code = {f["fund_code"]: f for f in d["funds"]}
        self.assertEqual(by_code[CODE_A]["group_id"], "全球")
        self.assertEqual(by_code[CODE_B]["group_id"], "")
        self.assertEqual(by_code["000003"]["group_id"], "")
        self.assertEqual(d["categories"], ["全球"])
        conn = sqlite3.connect(_TMP_DB)
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM user_holding_cat_migrated WHERE user_id=?", (self.uid_a,)).fetchone())
        conn.close()
        # Second GET after a watchlist move: no re-copy.
        item_id = [f for f in self.ca.get("/api/watchlist").json()["funds"]
                   if f["fund_code"] == CODE_A][0]["id"]
        self.ca.post(f"/api/watchlist/{item_id}/category", json={"category": "国内"})
        d2 = self.ca.get("/api/holdings").json()
        by_code2 = {f["fund_code"]: f for f in d2["funds"]}
        self.assertEqual(by_code2[CODE_A]["group_id"], "全球")
        self.assertEqual(d2["categories"], ["全球"])

    def test_migration_never_overwrites_hand_set_category(self):
        # Hand-set before the first GET: migration must not run over it.
        _seed_watch(self.uid_a, [(CODE_A, "基金A", "全球")])
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        r = self.ca.put(f"/api/holdings/{CODE_A}/category", json={"category": "自定义"})
        self.assertEqual(r.status_code, 200, r.text)
        d = self.ca.get("/api/holdings").json()
        self.assertEqual(d["funds"][0]["group_id"], "自定义")
        self.assertEqual(d["categories"], ["自定义"])
        # Hand-set back to ungrouped after migration: never re-copied.
        r = self.ca.put(f"/api/holdings/{CODE_A}/category", json={"category": ""})
        self.assertEqual(r.status_code, 200, r.text)
        d = self.ca.get("/api/holdings").json()
        self.assertEqual((d["funds"][0]["group_id"], d["funds"][0]["group_name"]), ("", "未分组"))
        d = self.ca.get("/api/holdings").json()
        self.assertEqual(d["funds"][0]["group_id"], "")

    def test_set_holding_category_validation_and_isolation(self):
        _seed_watch(self.uid_a, [(CODE_A, "基金A", "全球")])
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        # no holding for this fund -> 404
        r = self.ca.put("/api/holdings/000099/category", json={"category": "全球"})
        self.assertEqual(r.status_code, 404)
        # bad code shape -> 400
        r = self.ca.put("/api/holdings/abc/category", json={"category": "全球"})
        self.assertEqual(r.status_code, 400)
        # reserved name -> 400
        r = self.ca.put(f"/api/holdings/{CODE_A}/category", json={"category": "全部"})
        self.assertEqual(r.status_code, 400)
        # too long -> 400
        r = self.ca.put(f"/api/holdings/{CODE_A}/category", json={"category": "x" * 21})
        self.assertEqual(r.status_code, 400)
        # a new name is created in the holdings list; watchlist untouched
        r = self.ca.put(f"/api/holdings/{CODE_A}/category", json={"category": "海外"})
        self.assertEqual(r.status_code, 200, r.text)
        d = self.ca.get("/api/holdings").json()
        self.assertEqual(d["categories"], ["海外"])
        self.assertEqual(d["funds"][0]["group_id"], "海外")
        w = self.ca.get("/api/watchlist").json()["funds"]
        self.assertEqual(w[0]["category"], "全球")
        # other user: no holding -> 404, and their own list is separate
        r = self.cb.put(f"/api/holdings/{CODE_A}/category", json={"category": "海外"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.cb.get("/api/holdings").json()["categories"], [])
        r = self.cb.post("/api/holding-categories", json={"name": "海外"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.ca.get("/api/holdings").json()["categories"], ["海外"])

    def test_get_holding_without_watchlist_grouped_uncategorized(self):
        # A holding whose fund is not watched: no category, name falls
        # back to the code, group is 未分组.
        _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual((f["group_id"], f["group_name"]), ("", "未分组"))
        self.assertEqual(f["fund_name"], CODE_A)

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
        # Day P&L anchors to the latest official NAV (12.0), not to
        # prev_dwjz (11.5): 150 x (12.5 - 12.0) = 75.
        self.assertEqual(f["day_profit"], 75.0)
        self.assertEqual(f["holding_days"], 10)
        self.assertEqual(s["total_market_value"], 1875.0)
        self.assertEqual(s["total_cost"], 1600)
        self.assertEqual(s["total_profit"], 275.0)
        self.assertEqual(s["total_profit_rate"], 17.19)
        self.assertEqual(s["total_day_profit"], 75.0)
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
        self.assertEqual(f["day_profit"], 75.0)
    def test_estimate_day_profit_anchors_to_latest_official_nav(self):
        # Regression: 2026-12-01, 010390 showed +528.86 day P&L while
        # the estimate was down. The estimate branch used prev_dwjz
        # (the day before the latest official NAV), so it compared
        # today's estimate against the day before yesterday and
        # skipped a day. Day P&L must anchor to the latest official
        # NAV: estimate 11.8 sits below official 12.0 but above
        # prev 11.5, so the day is down (-30), not up (+45).
        self._seed_two_records_a()
        _seed_est(self.uid_a, [{"fund_code": CODE_A, "est_nav": 11.8,
                                "nav_date": "2026-11-27", "prev_dwjz": 11.5}],
                  ts=cn(2026, 11, 30, 10, 0).timestamp())
        with frozen_time(cn(2026, 11, 30, 10, 0)):
            got = self.ca.get("/api/holdings").json()
        f, s = got["funds"][0], got["summary"]
        self.assertEqual((f["nav"], f["nav_type"]), (11.8, "estimate"))
        self.assertEqual(f["day_profit"], -30.0)
        self.assertEqual(s["total_day_profit"], -30.0)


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
        # The fallback NAV is Friday's close, so there is no known
        # Monday move: the day P&L anchors to the NAV itself (0.0),
        # not Friday's +75.0 (anchor fix 2026-12-04).
        self.assertEqual(f["day_profit"], 0.0)

    def test_dividend_mode_default_set_and_isolation(self):
        # Default is reinvest; setting cash persists and shows in GET.
        self._seed_two_records_a()
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["dividend_mode"], "reinvest")
        r = self.ca.put(f"/api/holdings/{CODE_A}/dividend-mode",
                        json={"dividend_mode": "cash"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["dividend_mode"], "cash")
        f = self.ca.get("/api/holdings").json()["funds"][0]
        self.assertEqual(f["dividend_mode"], "cash")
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
        self.assertEqual(f["dividend_mode"], "cash")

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
        # Item 2A: profit rate divides by valued cost only (1600),
        # not total cost (2100, incl. the unvalued fund's 500):
        # 275 / 1600 = 17.19 (was 13.1 on total cost).
        self.assertEqual(s["total_profit_rate"], 17.19)
        self.assertEqual(s["total_day_profit"], 75.0)
        # The unvalued fund has no MV, so the day rate is untouched:
        # 75 / (1875 - 75) = 4.17.
        self.assertEqual(s["total_day_profit_rate"], 4.17)
        self.assertEqual((s["fund_count"], s["valued_fund_count"]), (2, 1))

    # -- isolation / auth ----------------------------------------------
    def test_user_isolation(self):
        hid = _seed_holding(self.uid_a, CODE_A, "2026-11-20", "100", "1000")
        _seed_watch(self.uid_a, [(CODE_A, "华夏成长", "")])
        self.assertEqual(self.cb.get("/api/holdings").json()["funds"], [])
        self.assertEqual(self.cb.get("/api/holdings").json()["summary"]["fund_count"], 0)
        self.assertEqual(self.cb.put(f"/api/holdings/{hid}", json={"profit": "5"}).status_code, 404)
        self.assertEqual(self.cb.delete(f"/api/holdings/{hid}").status_code, 404)
        item_id = self.ca.get("/api/watchlist").json()["funds"][0]["id"]
        self.assertEqual(self.cb.delete(f"/api/watchlist/{item_id}").status_code, 404)
        # B can hold the same fund independently; A's data is untouched.
        _seed_nav(CODE_A, 12.0, 11.5)
        r = self.cb.post("/api/holdings", json={
            "fund_code": CODE_A, "market_value": "1200",
            "profit": "200", "holding_days": "5"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.ca.get("/api/holdings").json()["funds"][0]["records"]), 1)
        self.assertEqual(len(self.cb.get("/api/holdings").json()["funds"][0]["records"]), 1)

    def test_unauthenticated_401(self):
        c = TestClient(app.app)
        self.assertEqual(c.get("/api/holdings").status_code, 401)
        self.assertEqual(c.post("/api/holdings", json={
            "fund_code": CODE_A, "market_value": "1",
            "profit": "0", "holding_days": "0"}).status_code, 401)
        self.assertEqual(c.put("/api/holdings/1", json={"profit": "1"}).status_code, 401)
        self.assertEqual(c.delete("/api/holdings/1").status_code, 401)


if __name__ == "__main__":
    unittest.main()
