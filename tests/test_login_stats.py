"""Login/activity stats口径 (2026-12-22 fix).

Root causes covered:
- Last login/IP came only from login_log (password login), so a
  long-lived session showed weeks-old login time/IP next to 在线.
  Now sessions.last_ip tracks the latest authenticated request and the
  admin card / account page show 上次登录 and 最近活跃 separately.
- total_online_seconds accumulated per session (parallel sessions
  double-counted) and dropped gaps >600s entirely. Now user-level
  dedupe via users.last_active_at, gap credited up to a 600s cap.
- _client_ip trusted X-Forwarded-For's first (spoofable) entry. Now
  CF-Connecting-IP > X-Real-IP > TCP peer; XFF ignored.

All DB writes go to a temp file (app.DB_PATH patched in setUp); the
real fund.db is never touched. IP geolocation is stubbed (no network).
"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.isoformat()


class LoginStatsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test.db"
        patch.object(app, "DB_PATH", self.db_path).start()
        patch.object(app, "_fetch_ip_geo",
                     return_value=("中国", "广东省", "深圳市")).start()
        app.init_db()

    def tearDown(self):
        patch.stopall()
        self._tmpdir.cleanup()

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _mk_user(self, username, password="password3", admin=False):
        conn = self._conn()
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

    def _mk_session(self, uid, token, last_seen=None, last_ip=None):
        conn = self._conn()
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at, "
            "last_ip) VALUES(?,?,?,?,?)",
            (token, uid, "2026-12-08T00:00:00+00:00",
             _iso(last_seen) if last_seen else None, last_ip))
        conn.commit()
        conn.close()

    def _user_row(self, uid):
        conn = self._conn()
        row = conn.execute(
            "SELECT total_online_seconds, last_active_at FROM users "
            "WHERE id=?", (uid,)).fetchone()
        conn.close()
        return row

    def _heartbeat(self, token, uid, now, client_ip=None):
        conn = self._conn()
        sess = conn.execute(
            "SELECT last_seen_at, last_ip FROM sessions WHERE token=?",
            (token,)).fetchone()
        app._heartbeat(conn, token, uid, sess["last_seen_at"],
                       last_ip=sess["last_ip"], client_ip=client_ip,
                       now=now)
        conn.commit()
        conn.close()


class TestClientIp(unittest.TestCase):
    def _req(self, headers, peer="127.0.0.1"):
        return SimpleNamespace(headers=headers,
                               client=SimpleNamespace(host=peer))

    def test_cf_beats_real_ip_beats_peer_xff_ignored(self):
        req = self._req({"cf-connecting-ip": "1.1.1.1",
                         "x-real-ip": "2.2.2.2",
                         "x-forwarded-for": "9.9.9.9, 8.8.8.8"})
        self.assertEqual(app._client_ip(req), "1.1.1.1")
        req = self._req({"x-real-ip": "2.2.2.2",
                         "x-forwarded-for": "9.9.9.9"})
        self.assertEqual(app._client_ip(req), "2.2.2.2")
        req = self._req({"x-forwarded-for": "9.9.9.9"}, peer="3.3.3.3")
        self.assertEqual(app._client_ip(req), "3.3.3.3")

    def test_invalid_header_ip_falls_through(self):
        req = self._req({"cf-connecting-ip": "not-an-ip",
                         "x-real-ip": "2.2.2.2"})
        self.assertEqual(app._client_ip(req), "2.2.2.2")
        req = self._req({"cf-connecting-ip": " 2001:db8::1 "})
        self.assertEqual(app._client_ip(req), "2001:db8::1")


class TestHeartbeatOnlineTime(LoginStatsTestCase):
    def test_parallel_sessions_do_not_double_count(self):
        uid = self._mk_user("multi")
        self._mk_session(uid, "tok-a", last_seen=T0, last_ip="1.1.1.1")
        self._mk_session(uid, "tok-b", last_seen=T0, last_ip="2.2.2.2")
        conn = self._conn()
        conn.execute("UPDATE users SET last_active_at=? WHERE id=?",
                     (_iso(T0), uid))
        conn.commit()
        conn.close()
        # Both sessions heartbeat at T0+120: wall clock is 120s, not 240s.
        self._heartbeat("tok-a", uid, T0 + timedelta(seconds=120),
                        client_ip="1.1.1.1")
        self._heartbeat("tok-b", uid, T0 + timedelta(seconds=120),
                        client_ip="2.2.2.2")
        self.assertEqual(self._user_row(uid)["total_online_seconds"], 120)
        # Next minute from either session credits exactly that minute.
        self._heartbeat("tok-b", uid, T0 + timedelta(seconds=180),
                        client_ip="2.2.2.2")
        row = self._user_row(uid)
        self.assertEqual(row["total_online_seconds"], 180)
        self.assertEqual(row["last_active_at"],
                         _iso(T0 + timedelta(seconds=180)))

    def test_long_gap_credits_cap_not_zero_not_full(self):
        uid = self._mk_user("returner")
        self._mk_session(uid, "tok-r", last_seen=T0)
        conn = self._conn()
        conn.execute("UPDATE users SET last_active_at=? WHERE id=?",
                     (_iso(T0), uid))
        conn.commit()
        conn.close()
        # Returning a day later: capped 600s tail, not 0, not 86400.
        self._heartbeat("tok-r", uid, T0 + timedelta(days=1))
        self.assertEqual(self._user_row(uid)["total_online_seconds"], 600)

    def test_first_heartbeat_credits_zero_and_seeds_clock(self):
        uid = self._mk_user("fresh")
        self._mk_session(uid, "tok-f", last_seen=None)
        self._heartbeat("tok-f", uid, T0, client_ip="1.2.3.4")
        row = self._user_row(uid)
        self.assertEqual(row["total_online_seconds"], 0)
        self.assertEqual(row["last_active_at"], _iso(T0))

    def test_throttle_and_ip_change_bypasses_it(self):
        uid = self._mk_user("throttle")
        self._mk_session(uid, "tok-t", last_seen=T0, last_ip="1.1.1.1")
        conn = self._conn()
        conn.execute("UPDATE users SET last_active_at=? WHERE id=?",
                     (_iso(T0), uid))
        conn.commit()
        conn.close()
        # 30s later, same IP: throttled, nothing written.
        self._heartbeat("tok-t", uid, T0 + timedelta(seconds=30),
                        client_ip="1.1.1.1")
        self.assertEqual(self._user_row(uid)["total_online_seconds"], 0)
        # 30s later, new exit IP: written immediately, 30s credited.
        self._heartbeat("tok-t", uid, T0 + timedelta(seconds=30),
                        client_ip="5.6.7.8")
        conn = self._conn()
        sess = conn.execute(
            "SELECT last_seen_at, last_ip FROM sessions WHERE token='tok-t'"
        ).fetchone()
        conn.close()
        self.assertEqual(sess["last_ip"], "5.6.7.8")
        self.assertEqual(sess["last_seen_at"],
                         _iso(T0 + timedelta(seconds=30)))
        self.assertEqual(self._user_row(uid)["total_online_seconds"], 30)


class TestSessionIpEndToEnd(LoginStatsTestCase):
    def _admin_client(self):
        self._mk_user("admin", admin=True)
        c = TestClient(app.app)
        r = c.post("/api/login", json={"username": "admin",
                                       "password": "password3"},
                   headers={"x-real-ip": "10.0.0.1"})
        assert r.status_code == 200, r.text
        return c

    def _admin_users(self, client):
        r = client.get("/api/admin/users")
        assert r.status_code == 200, r.text
        return {u["username"]: u for u in r.json()["users"]}

    def test_register_stamps_session_ip_and_me_tracks_ip_change(self):
        admin = self._admin_client()
        c = TestClient(app.app)
        r = c.post("/api/register",
                   json={"username": "newbie", "password": "secret6"},
                   headers={"x-real-ip": "1.2.3.4",
                            "x-forwarded-for": "9.9.9.9"})
        self.assertEqual(r.status_code, 200, r.text)
        uid = r.json()["user_id"]
        conn = self._conn()
        sess = conn.execute(
            "SELECT last_seen_at, last_ip FROM sessions WHERE user_id=?",
            (uid,)).fetchone()
        log_ip = conn.execute(
            "SELECT ip FROM login_log WHERE user_id=? AND success=1",
            (uid,)).fetchone()[0]
        conn.close()
        self.assertEqual(sess["last_ip"], "1.2.3.4")
        self.assertIsNotNone(sess["last_seen_at"])
        self.assertEqual(log_ip, "1.2.3.4")  # XFF spoof ignored

        u = self._admin_users(admin)["newbie"]
        self.assertEqual(u["last_ip"], "1.2.3.4")
        self.assertEqual(u["last_ip_source"], "session")
        self.assertIsNotNone(u["last_login"])
        self.assertIsNotNone(u["last_seen_at"])
        self.assertEqual(u["login_count"], 1)

        # Same session, new exit IP (no re-login): /api/me and the
        # session row follow the current IP immediately.
        me = c.get("/api/me", headers={"x-real-ip": "5.6.7.8"}).json()
        self.assertEqual(me["last_ip"], "5.6.7.8")
        self.assertEqual(me["last_ip_source"], "session")
        self.assertIsNotNone(me["last_seen_at"])
        self.assertIsNotNone(me["last_login"])
        self.assertEqual(me["login_count"], 1)
        u = self._admin_users(admin)["newbie"]
        self.assertEqual(u["last_ip"], "5.6.7.8")

    def test_admin_session_ip_beats_login_log_and_fallback_labelled(self):
        admin = self._admin_client()
        # Long-lived session: login_log IP is old, session IP is current.
        uid = self._mk_user("longlived")
        self._mk_session(uid, "tok-l", last_seen=T0, last_ip="8.8.8.8")
        uid2 = self._mk_user("legacy")
        self._mk_session(uid2, "tok-g", last_seen=T0, last_ip=None)
        conn = self._conn()
        conn.execute(
            "INSERT INTO login_log(username, user_id, success, ip, "
            "user_agent, created_at) VALUES(?,?,?,?,?,?)",
            ("longlived", uid, 1, "1.1.1.1", "ua",
             "2026-12-12T00:00:00+00:00"))
        # Legacy session without last_ip: login_log fallback, labelled.
        conn.execute(
            "INSERT INTO login_log(username, user_id, success, ip, "
            "user_agent, created_at) VALUES(?,?,?,?,?,?)",
            ("legacy", uid2, 1, "4.4.4.4", "ua",
             "2026-12-01T00:00:00+00:00"))
        conn.commit()
        conn.close()

        users = self._admin_users(admin)
        u = users["longlived"]
        self.assertEqual(u["last_ip"], "8.8.8.8")
        self.assertEqual(u["last_ip_source"], "session")
        self.assertEqual(u["last_login"], "2026-12-12T00:00:00+00:00")
        self.assertEqual(u["last_seen_at"], _iso(T0))
        self.assertEqual(u["ip_region"], "广东省 深圳市")
        u = users["legacy"]
        self.assertEqual(u["last_ip"], "4.4.4.4")
        self.assertEqual(u["last_ip_source"], "login_log")


class TestMigration(unittest.TestCase):
    def test_old_schema_gains_columns_and_seeds_last_active(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "old.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                "CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,"
                " created_at TEXT NOT NULL);"
                "CREATE TABLE sessions(token TEXT PRIMARY KEY,"
                " user_id INTEGER NOT NULL, created_at TEXT NOT NULL,"
                " last_seen_at TEXT);")
            conn.execute(
                "INSERT INTO users(username, password_hash, created_at) "
                "VALUES('old', 'x', '2026-11-01T00:00:00')")
            conn.execute(
                "INSERT INTO sessions(token, user_id, created_at, "
                "last_seen_at) VALUES('tok', 1, '2026-12-08T00:00:00', ?)",
                (_iso(T0),))
            conn.commit()
            conn.close()
            with patch.object(app, "DB_PATH", db_path):
                app.init_db()
                app.init_db()  # idempotent
            conn = sqlite3.connect(db_path)
            ucols = [r[1] for r in conn.execute("PRAGMA table_info(users)")]
            scols = [r[1] for r in
                     conn.execute("PRAGMA table_info(sessions)")]
            row = conn.execute(
                "SELECT last_active_at, total_online_seconds FROM users "
                "WHERE id=1").fetchone()
            conn.close()
            self.assertIn("last_active_at", ucols)
            self.assertIn("last_ip", scols)
            self.assertEqual(row[0], _iso(T0))  # seeded from session
            self.assertEqual(row[1], 0)         # stock not rewritten


if __name__ == "__main__":
    unittest.main()
