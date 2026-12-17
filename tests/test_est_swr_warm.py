"""Estimates stale-while-revalidate + active-user payload warmer.

Regression: /api/estimates waited synchronously for a full recompute
whenever the per-user payload was older than _EST_STALE_MAX (60s), so
opening the valuation page took seconds even though quotes / holdings
/ NAV were all pre-warmed -- only the finished payload was cold. Now a
cached payload is served immediately at any age (age_s reports the
staleness, the frontend quietly re-pulls until the background refresh
lands), /api/history/today follows the same rule, and a background
est_warm loop keeps recently-active users' payloads fresh during
trading hours. All DB writes go to a temp file; refreshes are stubbed.
"""
import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests._common import app

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    with app.db() as conn:
        for i in range(1, 51):
            conn.execute(
                "INSERT INTO users(username, password_hash, created_at)"
                " VALUES(?, 'x', '2026-01-01')", (f"u{i}",))


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _payload(marker):
    return {"funds": [], "categories": [], "refresh_seconds": 60,
            "version": app.APP_VERSION, "disclaimer": "x",
            "marker": marker}


class EstimatesSwrTests(unittest.IsolatedAsyncioTestCase):
    UID = 7

    async def asyncSetUp(self):
        self._orig_uid = app.current_user_id
        app.current_user_id = lambda session: self.UID
        app._est_cache.clear()
        app._est_tasks.clear()

    async def asyncTearDown(self):
        app.current_user_id = self._orig_uid
        for t in list(app._est_tasks.values()):
            t.cancel()
        app._est_tasks.clear()
        app._est_cache.clear()

    def _seed(self, age, marker="stale"):
        app._est_cache[self.UID] = (time.time() - age, _payload(marker))

    async def test_stale_payload_served_without_waiting(self):
        # Age 120s: past the old 60s wait cliff. The refresh is stubbed
        # as a 30s sleeper -- if the handler still awaited it, the
        # wait_for below would time out instead of returning the cache.
        self._seed(120)

        async def slow_refresh(uid):
            await asyncio.sleep(30)

        with patch.object(app, "_refresh_estimates", slow_refresh):
            result = await asyncio.wait_for(
                app.estimates(session="x"), timeout=5)
        self.assertEqual(result["marker"], "stale")
        self.assertGreaterEqual(result["age_s"], 100)
        self.assertFalse(result["_stale_cache"])
        # ... and the background refresh was kicked off, not awaited.
        self.assertIn(self.UID, app._est_tasks)

    async def test_very_old_payload_flagged_stale_cache(self):
        self._seed(700)
        with patch.object(app, "_refresh_estimates", AsyncMock()):
            result = await app.estimates(session="x")
        self.assertEqual(result["marker"], "stale")
        self.assertTrue(result["_stale_cache"])
        self.assertGreaterEqual(result["age_s"], 700)

    async def test_fresh_payload_triggers_no_refresh(self):
        self._seed(10, marker="fresh")
        with patch.object(app, "_refresh_estimates", AsyncMock()):
            result = await app.estimates(session="x")
        self.assertEqual(result["marker"], "fresh")
        self.assertFalse(result["_stale_cache"])
        self.assertLessEqual(result["age_s"], 10)
        self.assertNotIn(self.UID, app._est_tasks)


class SeriesSwrTests(unittest.IsolatedAsyncioTestCase):
    UID = 8

    async def asyncSetUp(self):
        self._orig_uid = app.current_user_id
        app.current_user_id = lambda session: self.UID
        app._series_cache.clear()
        app._series_tasks.clear()

    async def asyncTearDown(self):
        app.current_user_id = self._orig_uid
        for t in list(app._series_tasks.values()):
            t.cancel()
        app._series_tasks.clear()
        app._series_cache.clear()

    async def test_very_stale_series_served_without_waiting(self):
        # Age 300s: past the old _SERIES_STALE_MAX (120s) wait cliff.
        stale = {"024481": [[1000, 1.0], [2000, 2.0]]}
        app._series_cache[self.UID] = (time.time() - 300, stale)

        async def slow_refresh(uid):
            await asyncio.sleep(30)

        with patch.object(app, "_refresh_series", slow_refresh):
            result = await asyncio.wait_for(
                app.history_today(session="x"), timeout=5)
        # Served instantly, but flagged stale past _SERIES_STALE_MAX
        # so the frontend does not paint the old line as live.
        self.assertEqual(result["series"], stale)
        self.assertTrue(result["stale"])
        self.assertGreaterEqual(result["age_s"], 300)
        self.assertIn(self.UID, app._series_tasks)


def _seed_session(uid, age_s):
    """One session row for `uid` last seen `age_s` seconds ago
    (None -> never heartbeated)."""
    last = None
    if age_s is not None:
        last = (datetime.now(timezone.utc)
                - timedelta(seconds=age_s)).isoformat()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at,"
            " last_seen_at) VALUES(?, ?, '2026-01-01', ?)",
            (f"tok-{uid}-{age_s}", uid, last))


class EstWarmSelectionTests(unittest.TestCase):
    def setUp(self):
        with app.db() as conn:
            conn.execute("DELETE FROM sessions")

    def test_window_filter_and_recency_order(self):
        _seed_session(1, 3600)        # 1h ago
        _seed_session(2, 3 * 86400)   # 3d ago
        _seed_session(3, 8 * 86400)   # 8d ago: outside the 7d window
        _seed_session(4, None)        # never heartbeated
        self.assertEqual(app._est_warm_uids(), [1, 2])

    def test_cap_protects_the_box(self):
        for uid in range(10, 45):     # 35 recently-active users
            _seed_session(uid, 7200)
        uids = app._est_warm_uids()
        self.assertEqual(len(uids), app._EST_WARM_MAX_USERS)


class EstWarmOnceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with app.db() as conn:
            conn.execute("DELETE FROM sessions")
        app._est_cache.clear()
        app._est_tasks.clear()

    async def asyncTearDown(self):
        for t in list(app._est_tasks.values()):
            t.cancel()
        app._est_tasks.clear()
        app._est_cache.clear()

    async def test_skips_fresh_and_inflight_warms_stale(self):
        _seed_session(1, 3600)
        _seed_session(2, 7200)
        _seed_session(3, 10800)
        # uid 1: payload still fresh -> skip. uid 2: refresh already in
        # flight -> skip. uid 3: nothing cached -> warmed.
        app._est_cache[1] = (time.time(), _payload("fresh"))
        blocker = asyncio.create_task(asyncio.sleep(30))
        app._est_tasks[2] = blocker
        warmed = []

        async def fake_refresh(uid):
            warmed.append(uid)

        try:
            with patch.object(app, "_in_trading_window",
                              lambda now=None: True), \
                    patch.object(app, "_refresh_estimates", fake_refresh):
                res = await app._est_warm_once(sleep=AsyncMock())
        finally:
            blocker.cancel()
        self.assertEqual(warmed, [3])
        self.assertEqual(res, {"warmed": 1, "skipped": 2, "users": 3})

    async def test_outside_trading_window_is_noop(self):
        _seed_session(1, 3600)
        with patch.object(app, "_in_trading_window",
                          lambda now=None: False), \
                patch.object(app, "_refresh_estimates",
                             AsyncMock()) as stub:
            res = await app._est_warm_once(sleep=AsyncMock())
        self.assertEqual(res["warmed"], 0)
        stub.assert_not_awaited()


class ServedPageSwrTests(unittest.TestCase):
    def test_frontend_catchup_wiring(self):
        r = TestClient(app.app).get("/")
        assert r.status_code == 200, r.text
        html = r.text
        # Bounded stale-payload catch-up in loadEstimates.
        self.assertIn("function noteEstFreshness", html)
        self.assertIn("data.age_s", html)
        self.assertIn("estCatchUpNext = true", html)
        self.assertIn("estCatchUpLeft = 10", html)
        self.assertIn('document.visibilityState !== "visible"', html)
        # est_warm shows on the admin system-status page like the
        # other warm loops (module-overview worker rows).
        self.assertIn('["估值预热", "est_warm"]', html)


if __name__ == "__main__":
    unittest.main()
