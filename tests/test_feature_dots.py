"""Feature red dots (2026-12-03, WeChat style): per-user seen state.

Endpoints: GET /api/features/unseen, POST /api/features/{key}/seen.
A missing feature_seen row means unseen, so a fresh user sees the dot
until they open the feature once. All DB writes go to a temp file
(app.DB_PATH patched in setUp); the real fund.db is never touched.
TestClient is used without a context manager so the lifespan loops
never start.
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


class FeatureDotsTestCase(unittest.TestCase):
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

    def tearDown(self):
        patch.stopall()
        _TMPDIR.cleanup()

    # -- auth --------------------------------------------------------
    def test_unseen_requires_login(self):
        r = TestClient(app.app).get("/api/features/unseen")
        self.assertEqual(r.status_code, 401)

    def test_seen_requires_login(self):
        r = TestClient(app.app).post("/api/features/feedback/seen")
        self.assertEqual(r.status_code, 401)

    # -- default: unseen, so the new-entry dot shows on launch -------
    def test_feedback_unseen_by_default(self):
        r = self.ca.get("/api/features/unseen")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"unseen": ["feedback"]})

    # -- seen clears the dot -----------------------------------------
    def test_seen_clears_dot(self):
        r = self.ca.post("/api/features/feedback/seen")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"ok": True, "key": "feedback"})
        self.assertEqual(self.ca.get("/api/features/unseen").json(),
                         {"unseen": []})

    def test_seen_idempotent(self):
        for _ in range(2):
            r = self.ca.post("/api/features/feedback/seen")
            self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.ca.get("/api/features/unseen").json(),
                         {"unseen": []})

    # -- per user: one user's seen state never leaks to another ------
    def test_seen_per_user(self):
        self.assertEqual(self.ca.post("/api/features/feedback/seen").status_code, 200)
        self.assertEqual(self.ca.get("/api/features/unseen").json(), {"unseen": []})
        self.assertEqual(self.cb.get("/api/features/unseen").json(),
                         {"unseen": ["feedback"]})

    # -- unknown keys are rejected, never stored ----------------------
    def test_unknown_key_rejected(self):
        r = self.ca.post("/api/features/nope/seen")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.ca.get("/api/features/unseen").json(),
                         {"unseen": ["feedback"]})


if __name__ == "__main__":
    unittest.main()
