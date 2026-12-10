"""Admin redesign (v2.1.0, 2026-11-30): user disable/enable, ops log,
backup upload validation, RESTORE-confirmed restore.

All DB writes go to a temp file (app.DB_PATH patched in setUpModule)
and backup files live in a temp BACKUP_DIR; the real fund.db and real
backups are never touched. TestClient is used without a context manager
so the lifespan background loops never start.
"""
import gzip
import io
import sqlite3
from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app

_TMPDIR = None
_TMP_DB = None
_BACKUP_DIR = None


def setUpModule():
    global _TMPDIR, _TMP_DB, _BACKUP_DIR
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    _BACKUP_DIR = Path(_TMPDIR.name) / "backups"
    _BACKUP_DIR.mkdir()
    patch.object(app, "DB_PATH", _TMP_DB).start()
    patch.object(app, "BACKUP_DIR", _BACKUP_DIR).start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _mk_user(username, password, is_admin=False):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO users(username, password_hash, created_at, is_admin) "
        "VALUES(?,?,?,?)",
        (username, app.hash_password(password), "2026-11-26T00:00:00",
         1 if is_admin else 0))
    uid = cur.lastrowid
    conn.commit()
    conn.close()
    return uid


def _login(username, password):
    c = TestClient(app.app)
    r = c.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def _mk_backup_db(path, usernames):
    """A minimal valid backup DB: users table with the given usernames."""
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, "
        "password_hash TEXT, created_at TEXT, is_admin INTEGER DEFAULT 0)")
    # Real fund.db always has user_funds; upload validation requires it.
    conn.execute(
        "CREATE TABLE user_funds(id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL REFERENCES users(id), fund_code TEXT NOT NULL, "
        "fund_name TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL, UNIQUE(user_id, fund_code))")
    for i, name in enumerate(usernames, start=1):
        conn.execute(
            "INSERT INTO users(id, username, password_hash, created_at, is_admin) "
            "VALUES(?,?,?,?,0)", (i, name, app.hash_password("pw123456"),
                                  "2026-11-26T00:00:00"))
    conn.commit()
    conn.close()


def _gz_backup_bytes(usernames):
    tmp = Path(_TMPDIR.name) / "mk-backup.db"
    _mk_backup_db(tmp, usernames)
    raw = tmp.read_bytes()
    tmp.unlink()
    return gzip.compress(raw)


class TestDisableEnable(unittest.TestCase):
    def test_disable_blocks_login_keeps_data_then_enable_restores(self):
        admin = _mk_user("adm_dis", "pw123456", is_admin=True)
        uid = _mk_user("victim1", "pw123456")
        c = _login("adm_dis", "pw123456")
        r = c.post(f"/api/admin/users/{uid}/disable")
        self.assertEqual(r.status_code, 200, r.text)
        conn = sqlite3.connect(_TMP_DB)
        row = conn.execute(
            "SELECT is_disabled, username FROM users WHERE id=?", (uid,)).fetchone()
        conn.close()
        self.assertEqual(row, (1, "victim1"))  # history/data kept
        r = TestClient(app.app).post(
            "/api/login", json={"username": "victim1", "password": "pw123456"})
        self.assertEqual(r.status_code, 401)
        self.assertIn("已停用", r.text)
        r = c.post(f"/api/admin/users/{uid}/enable")
        self.assertEqual(r.status_code, 200, r.text)
        _login("victim1", "pw123456")  # logs in again

    def test_disable_self_and_admin_rejected(self):
        admin = _mk_user("adm_dis2", "pw123456", is_admin=True)
        other_admin = _mk_user("adm_dis3", "pw123456", is_admin=True)
        c = _login("adm_dis2", "pw123456")
        self.assertEqual(c.post(f"/api/admin/users/{admin}/disable").status_code, 400)
        self.assertEqual(c.post(f"/api/admin/users/{other_admin}/disable").status_code, 400)
        self.assertEqual(c.post("/api/admin/users/999999/disable").status_code, 404)

    def test_disable_requires_admin(self):
        uid = _mk_user("plain_dis", "pw123456")
        target = _mk_user("victim2", "pw123456")
        c = _login("plain_dis", "pw123456")
        self.assertEqual(c.post(f"/api/admin/users/{target}/disable").status_code, 403)
        self.assertEqual(TestClient(app.app).post(
            f"/api/admin/users/{target}/disable").status_code, 401)

    def test_list_includes_is_disabled(self):
        _mk_user("adm_dis4", "pw123456", is_admin=True)
        uid = _mk_user("victim3", "pw123456")
        c = _login("adm_dis4", "pw123456")
        r = c.get("/api/admin/users")
        self.assertEqual(r.status_code, 200)
        by_id = {u["id"]: u for u in r.json()["users"]}
        self.assertIn("is_disabled", by_id[uid])
        self.assertFalse(by_id[uid]["is_disabled"])
        c.post(f"/api/admin/users/{uid}/disable")
        by_id = {u["id"]: u for u in c.get("/api/admin/users").json()["users"]}
        self.assertTrue(by_id[uid]["is_disabled"])


class TestOpsLog(unittest.TestCase):
    def test_ops_recorded_and_filterable(self):
        _mk_user("adm_ops", "pw123456", is_admin=True)
        uid = _mk_user("opsvictim", "pw123456")
        c = _login("adm_ops", "pw123456")
        c.post(f"/api/admin/users/{uid}/disable")
        c.post("/api/admin/notice", json={"message": "ops-test-notice"})
        r = c.get("/api/admin/ops-logs")
        self.assertEqual(r.status_code, 200)
        actions = [x["action"] for x in r.json()["logs"]]
        self.assertIn("user.disable", actions)
        self.assertIn("notice.publish", actions)
        r = c.get("/api/admin/ops-logs?type=user")
        self.assertTrue(all(x["action"].startswith("user.") for x in r.json()["logs"]))
        self.assertIn("user.disable", [x["action"] for x in r.json()["logs"]])
        r = c.get("/api/admin/ops-logs?type=notice")
        self.assertTrue(all(x["action"].startswith("notice.") for x in r.json()["logs"]))
        r = c.get("/api/admin/ops-logs?date=2999-01-01")
        self.assertEqual(r.json()["logs"], [])

    def test_ops_requires_admin(self):
        _mk_user("plain_ops", "pw123456")
        c = _login("plain_ops", "pw123456")
        self.assertEqual(c.get("/api/admin/ops-logs").status_code, 403)
        self.assertEqual(TestClient(app.app).get("/api/admin/ops-logs").status_code, 401)


class TestBackupUpload(unittest.TestCase):
    def setUp(self):
        for p in _BACKUP_DIR.iterdir():
            p.unlink()

    def _upload(self, client, filename, data):
        return client.post("/api/admin/backups/upload",
                           files={"file": (filename, io.BytesIO(data))})

    def test_valid_gz_joins_backup_list(self):
        _mk_user("adm_up", "pw123456", is_admin=True)
        c = _login("adm_up", "pw123456")
        r = self._upload(c, "fund-backup-20261130-120000.db.gz",
                         _gz_backup_bytes(["upuser1"]))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["backup"]["kind"], "upload")
        names = [b["name"] for b in c.get("/api/admin/backups").json()["backups"]]
        self.assertIn(r.json()["backup"]["name"], names)
        self.assertTrue(r.json()["backup"]["name"].endswith(".db.gz"))

    def test_invalid_uploads_rejected(self):
        _mk_user("adm_up2", "pw123456", is_admin=True)
        c = _login("adm_up2", "pw123456")
        # not gzip
        r = self._upload(c, "x.db.gz", b"not a gzip file at all")
        self.assertEqual(r.status_code, 400)
        # gzip but not sqlite
        r = self._upload(c, "x.db.gz", gzip.compress(b"not a database"))
        self.assertEqual(r.status_code, 400)
        # wrong extension
        r = self._upload(c, "x.txt", _gz_backup_bytes(["u1"]))
        self.assertEqual(r.status_code, 400)
        # sqlite without users table
        tmp = Path(_TMPDIR.name) / "nousers.db"
        conn = sqlite3.connect(tmp)
        conn.execute("CREATE TABLE t(x TEXT)")
        conn.commit()
        conn.close()
        r = self._upload(c, "x.db.gz", gzip.compress(tmp.read_bytes()))
        self.assertEqual(r.status_code, 400)
        self.assertEqual(c.get("/api/admin/backups").json()["backups"], [])

    def test_upload_requires_admin(self):
        _mk_user("plain_up", "pw123456")
        c = _login("plain_up", "pw123456")
        r = self._upload(c, "x.db.gz", _gz_backup_bytes(["u1"]))
        self.assertEqual(r.status_code, 403)


class TestRestoreConfirm(unittest.TestCase):
    def setUp(self):
        for p in _BACKUP_DIR.iterdir():
            p.unlink()

    def test_restore_requires_restore_text(self):
        _mk_user("adm_rs", "pw123456", is_admin=True)
        c = _login("adm_rs", "pw123456")
        name = "fund-backup-20261130-120000.db.gz"
        (_BACKUP_DIR / name).write_bytes(_gz_backup_bytes(["rsuser"]))
        url = f"/api/admin/backups/{name}/restore"
        self.assertEqual(c.post(url, json={}).status_code, 400)
        self.assertEqual(c.post(url, json={"confirm": "restore"}).status_code, 400)
        self.assertEqual(c.post(url, json={"confirm": "DELETE"}).status_code, 400)

    def test_restore_with_restore_replaces_data(self):
        _mk_user("adm_rs2", "pw123456", is_admin=True)
        before = _mk_user("before_user", "pw123456")
        c = _login("adm_rs2", "pw123456")
        name = "fund-backup-20261130-120000.db.gz"
        (_BACKUP_DIR / name).write_bytes(_gz_backup_bytes(["restored_user"]))
        r = c.post(f"/api/admin/backups/{name}/restore",
                   json={"confirm": "RESTORE"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["restored"], name)
        self.assertIn("pre_restore_backup", r.json())
        conn = sqlite3.connect(_TMP_DB)
        names = [x[0] for x in conn.execute("SELECT username FROM users").fetchall()]
        conn.close()
        self.assertIn("restored_user", names)
        self.assertNotIn("before_user", names)
        # The admin session belongs to the pre-restore DB, so the API is
        # no longer authed after restore; check on disk instead that the
        # pre-restore safety backup was created before the replace.
        import json as _json
        kinds = [_json.loads(p.read_text()).get("kind")
                 for p in _BACKUP_DIR.glob("*.json")]
        self.assertIn("pre-restore", kinds)


class TestUserListOrder(unittest.TestCase):
    """User list (v2.1.0, 2026-11-30): online section first, offline below,
    each in registration order; the number shown is the stable user id
    (#id), never a re-enumerated sequence."""

    def _mk_login_log(self, username, uid, created_at):
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO login_log(username, user_id, success, created_at) "
            "VALUES(?,?,1,?)", (username, uid, created_at))
        conn.commit()
        conn.close()

    def _mk_session(self, uid, last_seen_at):
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at) "
            "VALUES(?,?,?,?)",
            (f"tok-{uid}", uid, "2026-11-30T00:00:00", last_seen_at))
        conn.commit()
        conn.close()

    def test_list_in_registration_order_not_last_login(self):
        admin = _mk_user("adm_ord", "pw123456", is_admin=True)
        u1 = _mk_user("ord_first", "pw123456")
        u2 = _mk_user("ord_mid", "pw123456")
        u3 = _mk_user("ord_last", "pw123456")
        # last-registered logged in most recently: must NOT reorder the list
        self._mk_login_log("ord_last", u3, "2026-11-30T10:00:00")
        self._mk_login_log("ord_first", u1, "2026-11-29T10:00:00")
        c = _login("adm_ord", "pw123456")
        r = c.get("/api/admin/users")
        self.assertEqual(r.status_code, 200)
        users = r.json()["users"]
        # the temp DB is shared by the whole file: assert the relative
        # order of just the users created here, and that ids ascend overall
        mine = [u for u in users if u["username"] in
                ("adm_ord", "ord_first", "ord_mid", "ord_last")]
        self.assertEqual([u["username"] for u in mine],
                         ["adm_ord", "ord_first", "ord_mid", "ord_last"])
        self.assertEqual([u["id"] for u in users],
                         sorted(u["id"] for u in users))
        for u in users:
            self.assertNotIn("seq", u)

    def test_online_flag_from_recent_session(self):
        _mk_user("adm_on", "pw123456", is_admin=True)
        u1 = _mk_user("on_user", "pw123456")
        u2 = _mk_user("off_user", "pw123456")
        self._mk_session(u1, datetime.now(timezone.utc).isoformat())
        c = _login("adm_on", "pw123456")
        by_id = {u["id"]: u for u in c.get("/api/admin/users").json()["users"]}
        self.assertTrue(by_id[u1]["online"])
        self.assertFalse(by_id[u2]["online"])

    def test_delete_does_not_renumber(self):
        _mk_user("adm_del", "pw123456", is_admin=True)
        u1 = _mk_user("del_keep1", "pw123456")
        u2 = _mk_user("del_gone", "pw123456")
        u3 = _mk_user("del_keep2", "pw123456")
        c = _login("adm_del", "pw123456")
        self.assertEqual(c.delete(f"/api/admin/users/{u2}").status_code, 200)
        ids = [u["id"] for u in c.get("/api/admin/users").json()["users"]]
        self.assertIn(u1, ids)
        self.assertNotIn(u2, ids)
        self.assertIn(u3, ids)
        self.assertEqual(ids, sorted(ids))


class TestUserListFrontend(unittest.TestCase):
    def test_render_splits_online_offline_and_shows_fixed_number(self):
        html = TestClient(app.app).get("/").text
        self.assertIn('adminUserSection("在线"', html)
        self.assertIn('adminUserSection("离线"', html)
        self.assertIn('<span class="au-seq">#${u.id}</span>', html)
        # User groups use the valuation page group-title, not a custom header.
        self.assertIn('class="group-title"', html)
        self.assertNotIn(".au-group", html)
        self.assertNotIn("u.seq", html)

    def test_offline_section_collapsed_by_default(self):
        html = TestClient(app.app).get("/").text
        # Offline list starts collapsed; header row toggles it (holdings-style ▸/▾).
        self.assertIn("let adminOfflineOpen = false;", html)
        self.assertIn('onclick="toggleAdminOffline()"', html)
        self.assertIn("function toggleAdminOffline()", html)
        # Searching auto-expands so matched offline users are not hidden.
        self.assertIn("adminOfflineOpen || !!(adminUserQuery", html)


class TestAdminSubtabs(unittest.TestCase):
    def test_six_panels_each_with_tab_row(self):
        html = TestClient(app.app).get("/").text
        admin = html[html.index('id="view-admin"'):html.index('id="view-settings"')]
        # Feedback tickets (2026-12-01) added a 7th panel: 问题反馈.
        for panel in ("users", "backups", "notice", "opslog", "status", "danger", "feedback"):
            self.assertIn(f'id="admin-panel-{panel}"', admin, panel)
            self.assertIn(f'data-admin-tab="{panel}"', admin, panel)
        # One tab row per panel card: 7 panels x 7 buttons.
        self.assertEqual(admin.count('data-admin-tab='), 49)
        # Users visible by default, the rest hidden.
        self.assertIn('<div class="card" id="admin-panel-users">', admin)
        for panel in ("backups", "notice", "opslog", "status", "danger", "feedback"):
            self.assertIn(f'<div class="card" id="admin-panel-{panel}" style="display:none">', admin, panel)
        self.assertIn("function showAdminTab(which)", html)
        self.assertIn('document.querySelectorAll(".admin-tab")', html)

    def test_status_summary_card_removed(self):
        # The always-visible status summary card above the admin tabs was
        # removed (2026-12-10, Tristan's call); system status lives only
        # in its own sub-tab panel, fed by the same cached payload.
        html = TestClient(app.app).get("/").text
        admin = html[html.index('id="view-admin"'):html.index('id="view-settings"')]
        self.assertNotIn('id="admin-status-card"', admin)
        self.assertNotIn('id="admin-status-badge"', admin)
        self.assertNotIn('id="admin-status-toggle"', admin)
        self.assertIn('id="admin-panel-status"', admin)
        self.assertIn('id="status-modules"', admin)
        self.assertIn("function loadSystemStatus()", html)
        self.assertIn("function renderModuleOverview()", html)


class TestModuleOverview(unittest.TestCase):
    def test_status_endpoint_shape_for_overview(self):
        # The overview only uses existing /api/admin/system-status +
        # /api/admin/data-sources payloads; pin the fields it reads.
        _mk_user("adm_mod", "pw123456", is_admin=True)
        c = _login("adm_mod", "pw123456")
        r = c.get("/api/admin/system-status")
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        for key in ("boards", "workers", "errors", "stats"):
            self.assertIn(key, d, key)
        for w in ("prewarm", "quote_warm", "trends_warm", "rank_warm", "backup", "beta"):
            self.assertIn(w, d["workers"], w)
            self.assertIn("last_result", d["workers"][w], w)
        self.assertIn("total_24h", d["errors"])
        self.assertIn("groups", d["errors"])
        r = c.get("/api/admin/data-sources")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("groups", r.json())
        for g in r.json()["groups"]:
            self.assertIn("group_status", g)

    def test_overview_markers(self):
        html = TestClient(app.app).get("/").text
        for name in ("行情数据", "数据预热", "排行榜预热检查", "行情预热",
                     "分时预热", "β 每日重算", "每日备份", "估值接口", "错误日志"):
            self.assertIn(name, html, name)
        self.assertIn('id="status-modules"', html)
        self.assertIn("function renderModuleOverview()", html)
        self.assertIn("/fail/i.test(", html)
        self.assertIn("lastSystemStatus", html)
        self.assertIn("lastDataSources", html)

if __name__ == "__main__":
    unittest.main()
