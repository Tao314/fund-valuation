"""Drift monitor v1 (2026-12-03): /api/admin/drift + drift_rows().

Metric reuses the stored fund_beta backtest MAE: mean |TrueNAV daily
change − official JZZZL| over the past 60 NAV days, calibrated MAE
preferred, flagged when MAE > 1.0 percentage points. Pure DB reads —
no live calls. All fixtures are hand-built fund_beta rows, so the
expected MAE / threshold verdicts are exact by construction.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app


def _mk_user(username, password, admin=False):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO users(username, password_hash, created_at) "
        "VALUES(?,?,?)",
        (username, app.hash_password(password), "2026-11-26T00:00:00"))
    uid = cur.lastrowid
    if admin:
        conn.execute("UPDATE users SET is_admin=1 WHERE id=?", (uid,))
    conn.commit()
    conn.close()
    return uid


def _login(username, password):
    c = TestClient(app.app)
    r = c.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def _add_fund(uid, code, name):
    conn = sqlite3.connect(_TMP_DB)
    conn.execute(
        "INSERT INTO user_funds(user_id, fund_code, fund_name, created_at) "
        "VALUES(?,?,?,?)", (uid, code, name, "2026-12-03T00:00:00"))
    conn.commit()
    conn.close()


def _add_holding(uid, code):
    conn = sqlite3.connect(_TMP_DB)
    conn.execute(
        "INSERT INTO user_holdings(user_id, fund_code, buy_date, shares, "
        "cost_amount, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
        (uid, code, "2026-11-01", "100", "1000",
         "2026-12-03T00:00:00", "2026-12-03T00:00:00"))
    conn.commit()
    conn.close()


def _add_beta(code, alpha, beta, n, mae_raw, mae_cal):
    conn = sqlite3.connect(_TMP_DB)
    conn.execute(
        "INSERT INTO fund_beta(fund_code, alpha, beta, n, mae_raw, mae_cal, "
        "updated_at) VALUES(?,?,?,?,?,?,?)",
        (code, alpha, beta, n, mae_raw, mae_cal, 1764720000.0))
    conn.commit()
    conn.close()


class DriftRowsTestCase(unittest.TestCase):
    def test_threshold_verdicts_and_sort(self):
        beta = {
            "000001": {"mae_cal": 1.23, "mae_raw": 1.50, "n": 58},
            "000002": {"mae_cal": 0.42, "mae_raw": 0.61, "n": 60},
            "000003": {"mae_cal": None, "mae_raw": 0.85, "n": 45},
            "000004": None,
            "000005": {"mae_cal": None, "mae_raw": None, "n": 0},
            "000006": {"mae_cal": 1.0, "mae_raw": 1.10, "n": 60},
        }
        names = {c: f"基金{c}" for c in beta}
        rows = app.drift_rows(beta, names)
        by_code = {r["fund_code"]: r for r in rows}
        # Calibrated MAE preferred; strictly greater than 1.0 flags.
        self.assertEqual(by_code["000001"]["mae"], 1.23)
        self.assertEqual(by_code["000001"]["status"], "over")
        self.assertEqual(by_code["000002"]["status"], "ok")
        # No calibrated MAE -> falls back to raw MAE.
        self.assertEqual(by_code["000003"]["mae"], 0.85)
        self.assertEqual(by_code["000003"]["status"], "ok")
        # No row / n=0 -> unknown, never flagged.
        self.assertEqual(by_code["000004"]["status"], "unknown")
        self.assertIsNone(by_code["000004"]["mae"])
        self.assertEqual(by_code["000005"]["status"], "unknown")
        # Exactly at threshold is not over (strict >).
        self.assertEqual(by_code["000006"]["status"], "ok")
        # Order: over first, then MAE desc, unknown last.
        self.assertEqual([r["fund_code"] for r in rows],
                         ["000001", "000006", "000003", "000002",
                          "000004", "000005"])

    def test_threshold_param_respected(self):
        beta = {"000001": {"mae_cal": 1.23, "mae_raw": 1.50, "n": 58}}
        rows = app.drift_rows(beta, {"000001": "基金000001"}, threshold=2.0)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertFalse(rows[0]["over_threshold"])


class DriftApiTestCase(unittest.TestCase):
    def setUp(self):
        global _TMPDIR, _TMP_DB
        _TMPDIR = tempfile.TemporaryDirectory()
        _TMP_DB = Path(_TMPDIR.name) / "test.db"
        patch.object(app, "DB_PATH", _TMP_DB).start()
        app.init_db()
        _mk_user("admin", "password3", admin=True)
        self.uid = _mk_user("alice", "password1")
        self.cadmin = _login("admin", "password3")
        self.cuser = _login("alice", "password1")

    def tearDown(self):
        patch.stopall()
        _TMPDIR.cleanup()

    def test_admin_drift_lists_watchlist_and_holding_only(self):
        _add_fund(self.uid, "000001", "超阈值基金")
        _add_fund(self.uid, "000002", "正常基金")
        _add_fund(self.uid, "000003", "无校准基金")
        _add_fund(self.uid, "000004", "无回测基金")
        _add_holding(self.uid, "000007")  # holding-only: name falls back to code
        _add_beta("000001", 0.01, 1.0, 58, 1.50, 1.23)
        _add_beta("000002", 0.0, 1.0, 60, 0.61, 0.42)
        _add_beta("000003", None, None, 45, 0.85, None)
        _add_beta("000007", 0.02, 1.0, 55, 2.30, 2.10)
        r = self.cadmin.get("/api/admin/drift")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["threshold"], 1.0)
        self.assertEqual(d["window_days"], 60)
        self.assertEqual(d["total"], 5)
        self.assertEqual(d["over_count"], 2)
        self.assertEqual(d["unknown_count"], 1)
        by_code = {f["fund_code"]: f for f in d["funds"]}
        self.assertEqual(by_code["000001"]["mae"], 1.23)
        self.assertTrue(by_code["000001"]["over_threshold"])
        self.assertEqual(by_code["000002"]["mae"], 0.42)
        self.assertFalse(by_code["000002"]["over_threshold"])
        self.assertEqual(by_code["000003"]["mae"], 0.85)
        self.assertEqual(by_code["000004"]["status"], "unknown")
        self.assertEqual(by_code["000007"]["fund_name"], "000007")
        self.assertEqual(by_code["000007"]["mae"], 2.10)
        self.assertEqual([f["fund_code"] for f in d["funds"]][:2],
                         ["000007", "000001"])

    def test_threshold_query_param(self):
        _add_fund(self.uid, "000001", "超阈值基金")
        _add_beta("000001", 0.01, 1.0, 58, 1.50, 1.23)
        r = self.cadmin.get("/api/admin/drift?threshold=2.0")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["over_count"], 0)
        self.assertEqual(r.json()["funds"][0]["status"], "ok")

    def test_threshold_validation(self):
        self.assertEqual(self.cadmin.get("/api/admin/drift?threshold=0").status_code, 400)
        self.assertEqual(self.cadmin.get("/api/admin/drift?threshold=99").status_code, 400)

    def test_requires_admin(self):
        self.assertEqual(self.cuser.get("/api/admin/drift").status_code, 403)
        self.assertEqual(TestClient(app.app).get("/api/admin/drift").status_code, 401)

    def test_empty_watchlist(self):
        r = self.cadmin.get("/api/admin/drift")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"threshold": 1.0, "window_days": 60,
                                    "total": 0, "over_count": 0,
                                    "unknown_count": 0, "funds": []})


if __name__ == "__main__":
    unittest.main()
