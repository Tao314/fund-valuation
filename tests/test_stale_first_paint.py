"""Stale first paint, experience first: a user returning after a long
absence (warmer only covers active users) sees the old curve/numbers
immediately — never a 曲线加载中 frame while an old curve exists.
/api/history/today and /api/estimates flag age past _SERIES_STALE_MAX
(120s); the frontend paints the stale series (local cache included)
with a small 更新中 corner mark on the curve, keeps the estimates
updating banner, and re-pulls every 3s until the fresh series lands
and replaces it. Instant open is preserved: responses never wait on
the recompute.
"""
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app

REPO_ROOT = Path(__file__).resolve().parent.parent


class HistoryStaleFlagTests(unittest.IsolatedAsyncioTestCase):
    UID = 71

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

    async def test_89min_old_series_flagged_stale_not_waited(self):
        stale = {"024481": [[1000, 1.0], [2000, 2.0]]}
        app._series_cache[self.UID] = (time.time() - 89 * 60, stale)
        with patch.object(app, "_refresh_series", AsyncMock()):
            result = await app.history_today(session="x")
        self.assertEqual(result["series"], stale)  # still instant
        self.assertTrue(result["stale"])
        self.assertGreaterEqual(result["age_s"], 89 * 60)

    async def test_fresh_series_not_stale(self):
        fresh = {"024481": [[1000, 1.0], [2000, 2.0]]}
        app._series_cache[self.UID] = (time.time() - 10, fresh)
        result = await app.history_today(session="x")
        self.assertFalse(result["stale"])
        self.assertLessEqual(result["age_s"], 10)


class EstimatesStaleFlagTests(unittest.IsolatedAsyncioTestCase):
    UID = 72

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

    async def test_minutes_old_payload_flagged_stale(self):
        app._est_cache[self.UID] = (time.time() - 89 * 60, {"funds": []})
        with patch.object(app, "_refresh_estimates", AsyncMock()):
            result = await app.estimates(session="x")
        self.assertTrue(result["stale"])
        self.assertGreaterEqual(result["age_s"], 89 * 60)

    async def test_fresh_payload_not_stale(self):
        app._est_cache[self.UID] = (time.time() - 10, {"funds": []})
        result = await app.estimates(session="x")
        self.assertFalse(result["stale"])


class FrontendStalePaintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (REPO_ROOT / "static" / "index.html").read_text()

    def test_stale_series_painted_marked_and_repulled(self):
        self.assertIn("HISTORY_STALE_MAX_MS = 120 * 1000", self.html)
        self.assertIn("data.stale", self.html)
        self.assertIn("histStaleTries", self.html)
        # Adopted immediately, stale or not — the 120s bound only
        # drives the corner mark + background re-pull, never painting.
        start = self.html.index("async function loadHistory()")
        body = self.html[start:self.html.index(
            "function scheduleHistoryRefresh()", start)]
        self.assertIn("historySeries = data.series;", body)
        self.assertIn("keepCurrent", body)  # empty never wipes old curve
        self.assertIn("historyUpdating = stale;", body)
        self.assertLess(body.index("historySeries = data.series;"),
                        body.index("++histStaleTries"))
        # Corner mark on the painted old curve, not a loading frame.
        self.assertIn('<span class="sp-updating">更新中</span>', self.html)
        self.assertIn(".sp-updating", self.html)
        self.assertIn("hasPts ? (historyUpdating ?", self.html)

    def test_localstorage_history_paints_at_any_age(self):
        self.assertIn("saved_at: Date.now()", self.html)
        # Same-day cache restores regardless of age; age past the
        # bound (or legacy no saved_at) only sets the updating mark.
        self.assertNotIn(
            "Date.now() - data.saved_at <= HISTORY_STALE_MAX_MS", self.html)
        self.assertIn("Date.now() - data.saved_at > HISTORY_STALE_MAX_MS",
                      self.html)
        self.assertIn("data.date === todayStr()", self.html)

    def test_estimates_updating_banner_and_cache_age(self):
        self.assertIn("数据更新中", self.html)
        self.assertIn("_cache_ts", self.html)


if __name__ == "__main__":
    unittest.main()
