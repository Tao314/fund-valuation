"""Client version-update prompt (v3.0.0, no version bump).

- Backend: /api/estimates (already polled every refresh cycle) carries
  "version": APP_VERSION; /api/config already carried it at boot.
- Frontend: boot version recorded from /api/config; every estimates
  poll compares; on mismatch a bottom floating bar (Toast family,
  .fv-update-bar) offers 立即刷新 / close, never a forced reload.
- index.html is served with Cache-Control: no-cache (pre-existing).
- The top notice bar (#notice-bar) and its polling are untouched.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app

_TMPDIR = None
_TMP_DB = None


async def _noop_async(*a, **k):
    return None


def _mk_user(db_path, username, password):
    conn = sqlite3.connect(db_path)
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


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _served_html():
    c = TestClient(app.app)
    r = c.get("/")
    assert r.status_code == 200, r.text
    return r.text


def _style(html):
    return html[html.index("<style>"):html.index("</style>")]


class TestVersionPromptBackend(unittest.TestCase):
    def setUp(self):
        # Per-test temp DB, exactly like test_holdings: usernames can
        # stay short, and tearDown's patch.stopall() cannot leak the
        # module-level DB_PATH patch into the next test (unittest runs
        # methods alphabetically, so a module-level patch would be
        # stopped by the first test's tearDown and later logins would
        # read the real fund.db).
        self._tmpdir = tempfile.TemporaryDirectory()
        self._tmp_db = Path(self._tmpdir.name) / "test.db"
        patch.object(app, "DB_PATH", self._tmp_db).start()
        app.init_db()
        self.uid = _mk_user(self._tmp_db, "alice", "password1")
        self.c = _login("alice", "password1")
        # Stub every background/upstream helper the endpoint may kick.
        patch.object(app, "_schedule_user_refresh",
                     lambda *a, **k: None).start()
        patch.object(app, "_refresh_estimates", _noop_async).start()
        patch.object(app, "_prewarm_one_guarded", _noop_async).start()
        patch.object(app, "_fetch_holders_bg", _noop_async).start()
        patch.object(app, "_resolve_fund_name", _noop_async).start()

    def tearDown(self):
        patch.stopall()
        self._tmpdir.cleanup()

    def test_estimates_carries_version(self):
        r = self.c.get("/api/estimates")
        assert r.status_code == 200, r.text
        self.assertEqual(r.json().get("version"), app.APP_VERSION)

    def test_config_carries_version(self):
        r = TestClient(app.app).get("/api/config")
        assert r.status_code == 200, r.text
        self.assertEqual(r.json().get("version"), app.APP_VERSION)

    def test_index_no_cache(self):
        r = TestClient(app.app).get("/")
        assert r.status_code == 200, r.text
        self.assertIn("no-cache", r.headers.get("Cache-Control", ""))


class TestVersionPromptFrontend(unittest.TestCase):
    def setUp(self):
        self.html = _served_html()

    def test_update_bar_markup(self):
        for marker in ('id="fv-update-bar-root"',
                       'checkAppVersion(data.version)',
                       'bootVersion = cfg.version',
                       '已更新到',
                       '立即刷新',
                       'location.reload()',
                       'updateDismissedFor'):
            self.assertIn(marker, self.html, marker)

    def test_update_bar_style_is_bottom_toast(self):
        st = _style(self.html)
        for marker in (".fv-update-bar { position: fixed;",
                       "bottom: calc(24px + env(safe-area-inset-bottom",
                       "background: var(--text-primary);",
                       ".fv-update-bar .fv-update-btn { background: var(--primary);"):
            self.assertIn(marker, st, marker)

    def test_notice_bar_untouched(self):
        # Top notice bar (admin-published messages) must keep working:
        # markup, its amber style, and its 30s polling are all still there.
        for marker in ('id="notice-bar"', "startNoticeTimer",
                       "fetchNotice", "#notice-bar {"):
            self.assertIn(marker, self.html, marker)
