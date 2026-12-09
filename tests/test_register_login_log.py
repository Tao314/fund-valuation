"""Register writes login_log (2026-12-09 fix): registration is the first
login, so admin stats (last login / login count / IP) must not stay
empty forever for users who only ever use the registration session.

Also covers the admin user list fallbacks: no login-log IP at all ->
ip_region 暂无记录 (a real private IP still shows 内网/未知), and the
backend fields the admin card's 上次登录（活跃）fallback needs
(login_count=0 with last_seen_at present). All DB writes go to a temp
file (app.DB_PATH patched in setUp); the real fund.db is never touched.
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


class RegisterLoginLogTestCase(unittest.TestCase):
    def setUp(self):
        global _TMPDIR, _TMP_DB
        _TMPDIR = tempfile.TemporaryDirectory()
        _TMP_DB = Path(_TMPDIR.name) / "test.db"
        patch.object(app, "DB_PATH", _TMP_DB).start()
        app.init_db()
        _mk_user("admin", "password3", admin=True)
        self.admin = TestClient(app.app)
        r = self.admin.post("/api/login", json={
            "username": "admin", "password": "password3"})
        assert r.status_code == 200, r.text

    def tearDown(self):
        patch.stopall()
        _TMPDIR.cleanup()

    def _admin_users(self):
        r = self.admin.get("/api/admin/users")
        assert r.status_code == 200, r.text
        return {u["username"]: u for u in r.json()["users"]}

    def test_register_writes_success_login_log_with_ip(self):
        c = TestClient(app.app)
        r = c.post("/api/register",
                   json={"username": "newbie", "password": "secret6"},
                   headers={"x-forwarded-for": "1.2.3.4"})
        assert r.status_code == 200, r.text
        uid = r.json()["user_id"]
        conn = sqlite3.connect(_TMP_DB)
        rows = conn.execute(
            "SELECT success, ip FROM login_log WHERE user_id=?",
            (uid,)).fetchall()
        conn.close()
        self.assertEqual(rows, [(1, "1.2.3.4")])
        u = self._admin_users()["newbie"]
        self.assertEqual(u["login_count"], 1)
        self.assertEqual(u["last_ip"], "1.2.3.4")
        self.assertIsNotNone(u["last_login"])
        self.assertNotEqual(u["ip_region"], "暂无记录")

    def test_legacy_user_without_log_gets_zanwu_and_activity_fields(self):
        uid = _mk_user("legacy", "password3")
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at) "
            "VALUES(?,?,?,?)",
            ("tok-legacy", uid, "2026-11-26T00:00:00",
             "2026-12-08T10:00:00+00:00"))
        conn.commit()
        conn.close()
        u = self._admin_users()["legacy"]
        self.assertEqual(u["login_count"], 0)
        self.assertIsNone(u["last_login"])
        # Frontend （活跃）fallback needs last_seen_at alongside count 0.
        self.assertEqual(u["last_seen_at"], "2026-12-08T10:00:00+00:00")
        self.assertFalse(u["last_ip"])
        self.assertEqual(u["ip_region"], "暂无记录")

    def test_private_ip_still_shows_neiwang(self):
        uid = _mk_user("lanuser", "password3")
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO login_log(username, user_id, success, ip, "
            "user_agent, created_at) VALUES(?,?,?,?,?,?)",
            ("lanuser", uid, 1, "192.168.1.10", "ua", "2026-12-01T00:00:00"))
        conn.commit()
        conn.close()
        u = self._admin_users()["lanuser"]
        self.assertEqual(u["login_count"], 1)
        self.assertEqual(u["ip_region"], "内网/未知")

    def test_frontend_fallback_snippet_present(self):
        html = (Path(app.__file__).parent / "static" / "index.html") \
            .read_text(encoding="utf-8")
        self.assertIn("lastLoginTxt", html)
        self.assertIn("（活跃）", html)
        self.assertIn("!u.login_count && u.last_seen_at", html)
        self.assertNotIn(
            'u.last_login ? fmtLocalTime(u.last_login) : "从未登录"', html)


if __name__ == "__main__":
    unittest.main()
