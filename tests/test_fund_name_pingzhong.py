"""Fund name resolution: pingzhongdata second source + placeholder backfill.

017437 华宝纳斯达克精选股票发起式(QDII)C: FundSearchAPI returns empty
Datas, so the name stayed a bare-code placeholder in user_funds; the
pingzhongdata .js file carries fS_name. _resolve_fund_name now falls
back to it, and the next GET /api/watchlist offers placeholder rows
for a background resolve (once per row; failed rows cool down 24h).
Upstream is mocked; no live calls.
"""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests._common import FakeResp, app

CODE = "017437"
NAME = "华宝纳斯达克精选股票发起式(QDII)C"

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _mk_user(username):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO users(username, password_hash, created_at) VALUES(?,?,?)",
        (username, app.hash_password("pw"), "2026-11-26T00:00:00"))
    uid = cur.lastrowid
    conn.commit()
    conn.close()
    return uid


def _login(username):
    c = TestClient(app.app)
    r = c.post("/api/login", json={"username": username, "password": "pw"})
    assert r.status_code == 200, r.text
    return c


def _seed_fund(uid, code, name):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO user_funds(user_id, fund_code, fund_name, sort_order,"
        " category, created_at) VALUES(?,?,?,?,?,?)",
        (uid, code, name, 0, "", "2026-11-26T00:00:00"))
    item_id = cur.lastrowid
    conn.commit()
    conn.close()
    return item_id


def _fund_name(uid, code):
    with app.db() as conn:
        row = conn.execute(
            "SELECT fund_name FROM user_funds WHERE user_id=? AND fund_code=?",
            (uid, code)).fetchone()
    return row["fund_name"] if row else None


def _router(fundsearch_datas, pingzhong_text):
    """AsyncMock side effect routing by URL; records every call."""
    calls = []

    async def _fake(url, **kwargs):
        calls.append(url)
        if "FundSearchAPI" in url:
            return FakeResp(text=json.dumps({"Datas": fundsearch_datas}))
        if "pingzhongdata" in url:
            return FakeResp(text=pingzhong_text)
        raise AssertionError(f"unexpected upstream URL: {url}")

    _fake.calls = calls
    return _fake


def _wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class TestPingzhongFallback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.uid = _mk_user(f"u{time.time_ns()}")
        app._name_resolve_failed_at.clear()
        app._name_resolve_inflight.clear()

    async def test_fundsearch_empty_pingzhongdata_has_name(self):
        item_id = _seed_fund(self.uid, CODE, CODE)
        fake = _router([], f'fS_name = "{NAME}";\nvar x = 1;')
        with patch.object(app, "upstream_get", AsyncMock(side_effect=fake)):
            await app._resolve_fund_name(item_id, CODE)
        self.assertEqual(_fund_name(self.uid, CODE), NAME)
        self.assertTrue(any("pingzhongdata" in u for u in fake.calls))

    async def test_fundsearch_hit_never_calls_pingzhongdata(self):
        item_id = _seed_fund(self.uid, CODE, CODE)
        datas = [{"CODE": CODE, "NAME": "东财给的名字", "CATEGORY": "700"}]
        fake = _router(datas, f'fS_name = "{NAME}";')
        with patch.object(app, "upstream_get", AsyncMock(side_effect=fake)):
            await app._resolve_fund_name(item_id, CODE)
        self.assertEqual(_fund_name(self.uid, CODE), "东财给的名字")
        self.assertFalse(any("pingzhongdata" in u for u in fake.calls))

    async def test_frontend_name_never_overwritten(self):
        item_id = _seed_fund(self.uid, CODE, "我自己起的名字")
        datas = [{"CODE": CODE, "NAME": "东财给的名字", "CATEGORY": "700"}]
        fake = _router(datas, f'fS_name = "{NAME}";')
        with patch.object(app, "upstream_get", AsyncMock(side_effect=fake)):
            await app._resolve_fund_name(item_id, CODE)
        self.assertEqual(_fund_name(self.uid, CODE), "我自己起的名字")


class TestPlaceholderBackfill(unittest.TestCase):
    def setUp(self):
        app._name_resolve_failed_at.clear()
        app._name_resolve_inflight.clear()

    def test_watchlist_read_backfills_placeholder(self):
        username = f"w{time.time_ns()}"
        uid = _mk_user(username)
        client = _login(username)
        _seed_fund(uid, CODE, CODE)
        fake = _router([], f'fS_name = "{NAME}";')
        with patch.object(app, "upstream_get", AsyncMock(side_effect=fake)):
            r = client.get("/api/watchlist")
            self.assertEqual(r.status_code, 200, r.text)
            ok = _wait_for(lambda: _fund_name(uid, CODE) == NAME)
        self.assertTrue(ok, "placeholder was not backfilled after GET /api/watchlist")
        self.assertEqual(_fund_name(uid, CODE), NAME)

    def test_failed_resolve_not_retried_on_next_read(self):
        username = f"f{time.time_ns()}"
        uid = _mk_user(username)
        client = _login(username)
        _seed_fund(uid, CODE, CODE)
        fake = _router([], "var Data_netWorthTrend = [];")
        with patch.object(app, "upstream_get", AsyncMock(side_effect=fake)):
            r = client.get("/api/watchlist")
            self.assertEqual(r.status_code, 200, r.text)
            # One attempt = FundSearch + pingzhongdata; wait for it to land.
            self.assertTrue(_wait_for(lambda: len(fake.calls) >= 2))
            n_calls = len(fake.calls)
            r = client.get("/api/watchlist")
            self.assertEqual(r.status_code, 200, r.text)
            time.sleep(0.3)
        self.assertEqual(len(fake.calls), n_calls,
                         "failed resolve was re-offered on the next read")
        self.assertEqual(_fund_name(uid, CODE), CODE)
