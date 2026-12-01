"""Feedback tickets (2026-12-01): submit / mine / close / admin triage.

No email anywhere in this flow (Tristan 2026-12-01), so nothing here
asserts about mail. All DB writes go to a temp file (app.DB_PATH
patched in setUp); screenshots go to a temp dir (app.FEEDBACK_DIR
patched); the real fund.db is never touched. TestClient is used
without a context manager so the lifespan loops never start.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app

# Minimal PNG: only the magic bytes matter for _feedback_image_ext.
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 10
TXT = b"not an image at all"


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


def _submit(client, desc="页面打不开", **kw):
    data = {"description": desc, "page": "main", "app_version": "v3.0.0"}
    data.update(kw)
    return client.post("/api/feedback", data=data)


class FeedbackTestCase(unittest.TestCase):
    def setUp(self):
        global _TMPDIR, _TMP_DB
        _TMPDIR = tempfile.TemporaryDirectory()
        _TMP_DB = Path(_TMPDIR.name) / "test.db"
        patch.object(app, "DB_PATH", _TMP_DB).start()
        patch.object(app, "FEEDBACK_DIR",
                     Path(_TMPDIR.name) / "feedback_shots").start()
        app.init_db()
        _mk_user("admin", "password3", admin=True)
        self.uid_a = _mk_user("alice", "password1")
        self.uid_b = _mk_user("bob", "password2")
        self.ca = _login("alice", "password1")
        self.cb = _login("bob", "password2")
        self.cadmin = _login("admin", "password3")

    def tearDown(self):
        patch.stopall()
        _TMPDIR.cleanup()

    # -- submit ------------------------------------------------------
    def test_submit_requires_login(self):
        r = TestClient(app.app).post(
            "/api/feedback", data={"description": "x"})
        self.assertEqual(r.status_code, 401)

    def test_submit_empty_description_rejected(self):
        r = _submit(self.ca, desc="   ")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.ca.get("/api/feedback/mine").json()["tickets"], [])

    def test_submit_ok_and_mine_lists_newest_first(self):
        r = _submit(self.ca)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"id": 1, "status": "pending"})
        r2 = _submit(self.ca, desc="第二条", page="holdings")
        self.assertEqual(r2.json()["id"], 2)
        mine = self.ca.get("/api/feedback/mine").json()["tickets"]
        self.assertEqual([t["id"] for t in mine], [2, 1])
        t = mine[1]
        self.assertEqual(t["description"], "页面打不开")
        self.assertEqual(t["status"], "pending")
        self.assertEqual(t["page"], "main")
        self.assertEqual(t["app_version"], "v3.0.0")
        self.assertTrue(t["user_agent"])  # auto-captured from headers
        self.assertFalse(t["has_screenshot"])
        self.assertEqual(t["user_id"], self.uid_a)

    def test_mine_isolated_per_user(self):
        _submit(self.ca)
        self.assertEqual(self.cb.get("/api/feedback/mine").json()["tickets"], [])
        _submit(self.cb, desc="bob 的")
        self.assertEqual(len(self.cb.get("/api/feedback/mine").json()["tickets"]), 1)

    # -- screenshots ---------------------------------------------------
    def test_submit_with_png_screenshot(self):
        r = self.ca.post("/api/feedback",
                         data={"description": "带图", "page": "main"},
                         files={"screenshot": ("shot.png", PNG, "image/png")})
        self.assertEqual(r.status_code, 200, r.text)
        tid = r.json()["id"]
        mine = self.ca.get("/api/feedback/mine").json()["tickets"]
        self.assertTrue(mine[0]["has_screenshot"])
        shot = self.ca.get(f"/api/feedback/{tid}/screenshot")
        self.assertEqual(shot.status_code, 200, shot.text)
        self.assertEqual(shot.headers["content-type"], "image/png")
        self.assertEqual(shot.content, PNG)
        # File on disk under FEEDBACK_DIR, named by ticket id.
        self.assertTrue((app.FEEDBACK_DIR / f"{tid}.png").is_file())
        conn = sqlite3.connect(_TMP_DB)
        row = conn.execute(
            "SELECT screenshot_path FROM feedback_tickets WHERE id=?",
            (tid,)).fetchone()
        conn.close()
        self.assertEqual(row[0], f"feedback_shots/{tid}.png")

    def test_submit_non_image_rejected(self):
        r = self.ca.post("/api/feedback",
                         data={"description": "假图"},
                         files={"screenshot": ("x.txt", TXT, "text/plain")})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.ca.get("/api/feedback/mine").json()["tickets"], [])

    def test_screenshot_access_owner_or_admin_only(self):
        r = self.ca.post("/api/feedback",
                         data={"description": "带图"},
                         files={"screenshot": ("shot.png", PNG, "image/png")})
        tid = r.json()["id"]
        self.assertEqual(self.cb.get(f"/api/feedback/{tid}/screenshot").status_code, 404)
        self.assertEqual(self.cadmin.get(f"/api/feedback/{tid}/screenshot").status_code, 200)
        # No-screenshot ticket: 404 even for the owner.
        tid2 = _submit(self.ca, desc="无图").json()["id"]
        self.assertEqual(self.ca.get(f"/api/feedback/{tid2}/screenshot").status_code, 404)

    # -- close (owner) ---------------------------------------------------
    def test_close_flow(self):
        tid = _submit(self.ca).json()["id"]
        self.assertEqual(self.cb.post(f"/api/feedback/{tid}/close").status_code, 404)
        r = self.ca.post(f"/api/feedback/{tid}/close")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"ok": True, "status": "closed"})
        self.assertEqual(self.ca.post(f"/api/feedback/{tid}/close").status_code, 400)
        mine = self.ca.get("/api/feedback/mine").json()["tickets"]
        self.assertEqual(mine[0]["status"], "closed")

    def test_close_processed_ticket_allowed(self):
        tid = _submit(self.ca).json()["id"]
        self.assertEqual(
            self.cadmin.post(f"/api/admin/feedback/{tid}/processed").status_code, 200)
        self.assertEqual(self.ca.post(f"/api/feedback/{tid}/close").status_code, 200)

    def test_close_missing_ticket_404(self):
        self.assertEqual(self.ca.post("/api/feedback/999/close").status_code, 404)

    # -- admin -----------------------------------------------------------
    def test_admin_list_and_processed_flow(self):
        tid = _submit(self.ca).json()["id"]
        _submit(self.cb, desc="bob 的")
        self.assertEqual(self.ca.get("/api/admin/feedback").status_code, 403)
        all_t = self.cadmin.get("/api/admin/feedback").json()["tickets"]
        self.assertEqual([t["id"] for t in all_t], [2, 1])
        self.assertEqual(all_t[1]["username"], "alice")
        self.assertEqual(all_t[0]["username"], "bob")
        # Only the admin can mark processed; only from pending.
        self.assertEqual(
            self.ca.post(f"/api/admin/feedback/{tid}/processed").status_code, 403)
        r = self.cadmin.post(f"/api/admin/feedback/{tid}/processed")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"ok": True, "status": "processed"})
        self.assertEqual(
            self.cadmin.post(f"/api/admin/feedback/{tid}/processed").status_code, 400)
        self.assertEqual(
            self.cadmin.post("/api/admin/feedback/999/processed").status_code, 404)
        all_t = self.cadmin.get("/api/admin/feedback").json()["tickets"]
        self.assertEqual(all_t[1]["status"], "processed")


if __name__ == "__main__":
    unittest.main()
