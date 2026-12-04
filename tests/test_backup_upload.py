"""Upload-backup endpoint tests.

POST /api/admin/backups/upload — admin session cookie only.
Covers: unauthenticated 401, non-admin 403, wrong extension 400,
non-gzip content 400, gzip-of-non-SQLite 400, SQLite missing a core
table (user_funds) 400, a valid .db.gz upload 200 joining the backup
list (kind "upload", byte-identical on disk, restorable through the
existing restore endpoint), and that every failed upload writes
nothing to BACKUP_DIR.

All DB writes go to a temp file (app.DB_PATH patched in setUpModule)
and backup files live in a temp BACKUP_DIR; the real fund.db and real
backups are never touched. TestClient is used without a context manager
so the lifespan background loops never start.
"""
import gzip
import sqlite3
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


def _mk_valid_backup_bytes():
    """A real gzip-compressed SQLite backup: sqlite3 backup API copy of
    the live (temp) DB, so it carries the full current schema."""
    raw = Path(_TMPDIR.name) / "valid.rawdb"
    src = sqlite3.connect(_TMP_DB)
    try:
        dst = sqlite3.connect(raw)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return gzip.compress(raw.read_bytes())


def _mk_sqlite_bytes(tables):
    """A minimal valid SQLite file containing exactly the given tables."""
    p = Path(_TMPDIR.name) / "mini.db"
    p.unlink(missing_ok=True)
    conn = sqlite3.connect(p)
    try:
        if "users" in tables:
            conn.execute(
                "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, "
                "password_hash TEXT, created_at TEXT, is_admin INTEGER)")
        if "user_funds" in tables:
            conn.execute(
                "CREATE TABLE user_funds(id INTEGER PRIMARY KEY, "
                "user_id INTEGER, fund_code TEXT, fund_name TEXT, "
                "sort_order INTEGER, category TEXT, created_at TEXT)")
        conn.commit()
    finally:
        conn.close()
    return p.read_bytes()


class TestBackupUpload(unittest.TestCase):
    def setUp(self):
        for p in _BACKUP_DIR.iterdir():
            p.unlink()

    def _admin_client(self, username="admin-u"):
        _mk_user(username, "pw123456", is_admin=True)
        return _login(username, "pw123456")

    def test_unauthenticated_401(self):
        c = TestClient(app.app)
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("backup.db.gz", _mk_valid_backup_bytes(),
                                   "application/gzip")})
        self.assertEqual(r.status_code, 401)

    def test_non_admin_403(self):
        _mk_user("plain1", "pw123456")
        c = _login("plain1", "pw123456")
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("backup.db.gz", _mk_valid_backup_bytes(),
                                   "application/gzip")})
        self.assertEqual(r.status_code, 403)

    def test_wrong_extension_400_and_nothing_written(self):
        c = self._admin_client("admin-ext")
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("backup.txt", _mk_valid_backup_bytes(),
                                   "application/gzip")})
        self.assertEqual(r.status_code, 400)
        self.assertIn(".db.gz", r.json()["detail"])
        self.assertEqual(list(_BACKUP_DIR.iterdir()), [])

    def test_not_gzip_400_and_nothing_written(self):
        c = self._admin_client("admin-gz")
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("backup.db.gz", b"this is not gzip",
                                   "application/gzip")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("gzip", r.json()["detail"])
        self.assertEqual(list(_BACKUP_DIR.iterdir()), [])

    def test_gzip_but_not_sqlite_400_and_nothing_written(self):
        c = self._admin_client("admin-sql")
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("backup.db.gz",
                                   gzip.compress(b"hello, not a database"),
                                   "application/gzip")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("SQLite", r.json()["detail"])
        self.assertEqual(list(_BACKUP_DIR.iterdir()), [])

    def test_missing_core_table_400_and_nothing_written(self):
        c = self._admin_client("admin-tbl")
        # Valid SQLite with users but no user_funds: not a system backup.
        raw = gzip.compress(_mk_sqlite_bytes({"users"}))
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("backup.db.gz", raw, "application/gzip")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("user_funds", r.json()["detail"])
        self.assertEqual(list(_BACKUP_DIR.iterdir()), [])

    def test_valid_upload_joins_backup_list(self):
        c = self._admin_client("admin-ok")
        data = _mk_valid_backup_bytes()
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("my-backup.db.gz", data,
                                   "application/gzip")})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        name = body["backup"]["name"]
        self.assertRegex(name, r"^fund-backup-\d{8}-\d{6}\.db\.gz$")
        self.assertEqual(body["backup"]["kind"], "upload")
        # Stored byte-identical under the system naming (not the client name).
        self.assertEqual((_BACKUP_DIR / name).read_bytes(), data)
        # Visible in the backup list, restorable like any other backup.
        listed = c.get("/api/admin/backups").json()["backups"]
        self.assertEqual([b["name"] for b in listed], [name])
        self.assertEqual(listed[0]["kind"], "upload")

    def test_uploaded_backup_restorable(self):
        c = self._admin_client("admin-restore")
        data = _mk_valid_backup_bytes()
        r = c.post("/api/admin/backups/upload",
                   files={"file": ("backup.db.gz", data, "application/gzip")})
        self.assertEqual(r.status_code, 200, r.text)
        name = r.json()["backup"]["name"]
        r = c.post(f"/api/admin/backups/{name}/restore",
                   json={"confirm": "RESTORE"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["restored"], name)
        self.assertTrue(r.json()["pre_restore_backup"].endswith(".db.gz"))


if __name__ == "__main__":
    unittest.main()
