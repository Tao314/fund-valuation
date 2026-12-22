"""Settings redesign + QDII empty-curve copy (2026-11-30, v2.1.0).

- /api/me returns total_online_seconds + last_login/last_logins (reused
  data: heartbeat counter + login_log; last_login is this login, so the
  previous login is last_logins[1]).
- /api/settings accepts 0 (off) and 10/30/60; rejects 5 and 601.
- Served page: account card has the 4 info rows + 3 action rows +
  logout inside settings (not the toolbar); refresh is a 4-option
  capsule selector with no save button/input.
- Empty-curve copy: QDII pre-open shows 美股未开盘·今晚更新, other
  empty data shows 暂无曲线; the loading copy is kept for the
  not-yet-loaded state.

All DB writes go to a temp file (app.DB_PATH patched in setUpModule);
the real fund.db is never touched. TestClient is used without a
context manager so the lifespan background loops never start.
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


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    patch.object(app, "EMAIL_AUTH", True).start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _mk_user(username, password, email=None):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO users(username, password_hash, created_at, email) "
        "VALUES(?,?,?,?)",
        (username, app.hash_password(password), "2026-11-26T00:00:00", email))
    uid = cur.lastrowid
    conn.commit()
    conn.close()
    return uid


def _login(ident, password):
    c = TestClient(app.app)
    r = c.post("/api/login", json={"username": ident, "password": password})
    return c, r


def _served_html():
    c = TestClient(app.app)
    r = c.get("/")
    assert r.status_code == 200
    return r.text


class TestMeStats(unittest.TestCase):
    def test_me_returns_online_seconds_and_logins(self):
        uid = _mk_user("stats1", "pw123456", "stats1@example.com")
        conn = sqlite3.connect(_TMP_DB)
        conn.execute(
            "INSERT INTO login_log(username, user_id, success, ip, user_agent, created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("stats1", uid, 1, "127.0.0.1", "t", "2026-11-29T08:20:00+00:00"))
        conn.execute(
            "UPDATE users SET total_online_seconds=? WHERE id=?", (452100, uid))
        conn.commit()
        conn.close()
        c, r = _login("stats1@example.com", "pw123456")
        self.assertEqual(r.status_code, 200)
        me = c.get("/api/me").json()
        self.assertEqual(me["total_online_seconds"], 452100)
        # last_login is this login; the previous one is last_logins[1].
        self.assertEqual(len(me["last_logins"]), 2)
        self.assertEqual(me["last_login"], me["last_logins"][0])
        self.assertEqual(me["last_logins"][1], "2026-11-29T08:20:00+00:00")

    def test_me_first_login_has_no_previous(self):
        _mk_user("stats2", "pw123456", "stats2@example.com")
        c, r = _login("stats2@example.com", "pw123456")
        self.assertEqual(r.status_code, 200)
        me = c.get("/api/me").json()
        self.assertEqual(me["total_online_seconds"], 0)
        self.assertEqual(len(me["last_logins"]), 1)
        self.assertEqual(me["last_login"], me["last_logins"][0])


class TestRefreshSettings(unittest.TestCase):
    def test_accepts_zero_and_options(self):
        _mk_user("ref1", "pw123456", "ref1@example.com")
        c, r = _login("ref1@example.com", "pw123456")
        self.assertEqual(r.status_code, 200)
        for n in (0, 10, 30, 60):
            r = c.post("/api/settings", json={"refresh_seconds": n})
            self.assertEqual(r.status_code, 200, n)
            self.assertEqual(r.json()["refresh_seconds"], n)
        self.assertEqual(c.get("/api/settings").json()["refresh_seconds"], 60)

    def test_rejects_out_of_range(self):
        _mk_user("ref2", "pw123456", "ref2@example.com")
        c, r = _login("ref2@example.com", "pw123456")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            c.post("/api/settings", json={"refresh_seconds": 5}).status_code, 400)
        self.assertEqual(
            c.post("/api/settings", json={"refresh_seconds": 601}).status_code, 400)


class TestServedPage(unittest.TestCase):
    def test_settings_structure(self):
        html = _served_html()
        # Account card: 6 info rows + 3 action rows + sub-pages.
        for el in ("account-username", "account-email", "account-online",
                   "account-last-login", "account-last-seen",
                   "account-last-ip", "acct-edit-username",
                   "acct-edit-password", "acct-edit-email",
                   "acct-sub-username", "acct-sub-password", "acct-sub-email",
                   "acct-sub-back"):
            self.assertIn(f'id="{el}"', html, el)
        # Refresh: 4-option capsule selector, no input/save button.
        self.assertIn('id="refresh-caps"', html)
        for sec in ("10", "30", "60", "0"):
            self.assertIn(f'data-sec="{sec}"', html, sec)
        self.assertNotIn("save-refresh-btn", html)
        self.assertNotIn('id="refresh-seconds"', html)
        # Logout confirm copy.
        self.assertIn("确定退出当前账户吗？", html)

    def test_logout_lives_in_settings_not_toolbar(self):
        html = _served_html()
        self.assertEqual(html.count('id="logout-btn"'), 1)
        self.assertGreater(html.index('id="logout-btn"'),
                           html.index('id="view-settings"'))
        self.assertLess(html.index('id="logout-btn"'),
                        html.index('id="view-evo"'))
        self.assertIn("退出登录", html)

    def test_empty_curve_copy(self):
        html = _served_html()
        self.assertIn("美股未开盘 · 今晚更新", html)
        self.assertIn("暂无曲线", html)
        self.assertIn("emptyCurveLabel", html)
        self.assertIn("historyLoaded", html)
        # Loading copy kept for the not-yet-loaded state.
        self.assertIn("曲线加载中", html)
        # No yesterday-tail reuse: start_ts handling untouched.
        self.assertNotIn("美股未开盘 · 昨日曲线", html)


class TestSettingsSubtabs(unittest.TestCase):
    def test_two_panels_each_with_tab_row(self):
        html = _served_html()
        settings = html[html.index('id="view-settings"'):html.index('id="view-evo"')]
        # One tab row per panel card: 2 panels x 2 buttons.
        self.assertEqual(settings.count('data-settings-tab='), 4)
        self.assertIn('class="tab-btn settings-tab active" data-settings-tab="account"', settings)
        self.assertIn('class="tab-btn settings-tab active" data-settings-tab="prefs"', settings)
        # Account visible by default, prefs hidden.
        self.assertIn('<div class="card" id="account-card">', settings)
        self.assertIn('<div class="card" id="refresh-card" style="display:none">', settings)
        self.assertIn("function showSettingsTab(which)", html)
        self.assertIn('document.querySelectorAll(".settings-tab")', html)
        # Back from a sub-page restores the active panel, not both.
        self.assertIn("showSettingsTab(currentSettingsTab)", html)
        # All old account/prefs content still present.
        for el in ("account-username", "account-email", "account-online",
                   "account-last-login", "account-last-seen",
                   "account-last-ip", "acct-edit-username",
                   "acct-edit-password", "acct-edit-email", "logout-btn",
                   "refresh-caps"):
            self.assertIn(f'id="{el}"', settings, el)


if __name__ == "__main__":
    unittest.main()
