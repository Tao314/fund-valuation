"""Morning catch-up warm: first login of the day served from cache.

Regression: the quote-warm loop only recomputed estimates for users
active in the last 10 min, so on a quiet morning the cache was empty
and the first login of the day paid a synchronous cold compute
(p50 4-6s, p95 ~30s in prod). Once per trading day, in the first cycle
after the 09:15 open, users active in the last 24h get a staggered
serial warm (batched, detached so the 40s quote cadence is untouched).
All DB writes go to a temp file; upstream fetchers are mocked.
"""
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests._common import app, cn, frozen_time

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    with app.db() as conn:
        for i in (1, 2, 3):
            conn.execute(
                "INSERT INTO users(username, password_hash, created_at)"
                " VALUES(?, 'x', '2026-01-01')", (f"u{i}",))
            conn.execute(
                "INSERT INTO user_funds(user_id, fund_code, fund_name,"
                " sort_order, created_at)"
                " VALUES(?, '000001', '测试基金', 0, '2026-01-01')", (i,))


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _seed_sessions(rows):
    """rows: [(token, user_id, last_seen_iso_or_None)]; wipes sessions."""
    with app.db() as conn:
        conn.execute("DELETE FROM sessions")
        for token, uid, last in rows:
            conn.execute(
                "INSERT INTO sessions(token, user_id, created_at,"
                " last_seen_at) VALUES(?, ?, '2026-01-01', ?)",
                (token, uid, last))


def _reset_morning_state():
    app._morning_warm_done_day = None
    app._morning_warm_task = None


def _sessions_for(frozen):
    """u1: 12h ago (24h-active, not 10-min); u2: 2 days ago (neither);
    u3: 5 min ago (10-min active)."""
    now_utc = frozen.astimezone(timezone.utc)
    return [
        ("t1", 1, (now_utc - timedelta(hours=12)).isoformat()),
        ("t2", 2, (now_utc - timedelta(days=2)).isoformat()),
        ("t3", 3, (now_utc - timedelta(minutes=5)).isoformat()),
    ]


class TestMorningWarmDue(unittest.TestCase):
    def setUp(self):
        _reset_morning_state()

    def test_due_only_in_0915_0930_slice(self):
        # Monday 2026-11-30 is a CN trading day.
        self.assertTrue(app._morning_warm_due(cn(2026, 11, 30, 9, 15)))
        self.assertTrue(app._morning_warm_due(cn(2026, 11, 30, 9, 29)))
        self.assertFalse(app._morning_warm_due(cn(2026, 11, 30, 9, 30)))
        self.assertFalse(app._morning_warm_due(cn(2026, 11, 30, 9, 14)))
        self.assertFalse(app._morning_warm_due(cn(2026, 11, 30, 10, 0)))

    def test_due_never_off_trading_day_or_us_session(self):
        self.assertFalse(app._morning_warm_due(cn(2026, 11, 28, 9, 16)))
        self.assertFalse(app._morning_warm_due(cn(2026, 11, 30, 22, 0)))

    def test_done_flag_blocks_second_trigger(self):
        app._morning_warm_done_day = "2026-11-30"
        self.assertFalse(app._morning_warm_due(cn(2026, 11, 30, 9, 16)))
        # ... but not the next trading day.
        self.assertTrue(app._morning_warm_due(cn(2026, 12, 1, 9, 16)))


class TestMorningWarm(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_morning_state()

    async def _run_cycle(self, frozen):
        """Run one warm cycle at `frozen` CN time; return (result, calls)
        with the detached morning worker awaited inside the mocks."""
        refresh = AsyncMock()
        with frozen_time(frozen), \
                patch.object(app, "fetch_holdings",
                             new=AsyncMock(return_value={"holdings": []})), \
                patch.object(app, "fetch_stock_market_map",
                             new=AsyncMock(return_value={})), \
                patch.object(app, "_refresh_quotes", new=AsyncMock()), \
                patch.object(app, "_refresh_estimates", new=refresh):
            res = await app._quote_warm_once()
            task = app._morning_warm_task
            if task is not None:
                await task
        calls = [c.args[0] for c in refresh.await_args_list]
        return res, calls

    async def test_morning_warm_covers_24h_active_once(self):
        frozen = cn(2026, 11, 30, 9, 16)
        _seed_sessions(_sessions_for(frozen))
        res, calls = await self._run_cycle(frozen)
        self.assertEqual(res["morning_warm_users"], 1)
        self.assertEqual(res["active_users"], 1)  # u3, 10-min rule
        # Regular warm first (u3), then the detached morning warm (u1);
        # u2 (2 days idle) is warmed by neither.
        self.assertEqual(calls, [3, 1])
        # Second cycle in the same morning window: no repeat.
        res2, calls2 = await self._run_cycle(frozen)
        self.assertEqual(res2["morning_warm_users"], 0)
        self.assertEqual(calls2, [3])

    async def test_no_morning_warm_after_0930(self):
        frozen = cn(2026, 11, 30, 9, 31)
        _seed_sessions(_sessions_for(frozen))
        res, calls = await self._run_cycle(frozen)
        self.assertEqual(res["morning_warm_users"], 0)
        self.assertEqual(calls, [3])

    async def test_no_morning_warm_before_open(self):
        frozen = cn(2026, 11, 30, 9, 10)
        _seed_sessions(_sessions_for(frozen))
        res, calls = await self._run_cycle(frozen)
        self.assertEqual(res["morning_warm_users"], 0)
        self.assertEqual(calls, [3])

    async def test_no_morning_warm_on_non_trading_day(self):
        frozen = cn(2026, 11, 28, 9, 16)  # Saturday
        _seed_sessions(_sessions_for(frozen))
        res, calls = await self._run_cycle(frozen)
        self.assertEqual(res["morning_warm_users"], 0)
        self.assertEqual(calls, [3])

    async def test_fresh_install_warms_everyone_without_morning_extra(self):
        _seed_sessions([])  # no sessions at all
        res, calls = await self._run_cycle(cn(2026, 11, 30, 9, 16))
        self.assertEqual(res["morning_warm_users"], 0)
        self.assertEqual(sorted(calls), [1, 2, 3])

    async def test_morning_warm_staggers_batches(self):
        refresh = AsyncMock()
        sleeps = []

        async def fake_sleep(s):
            sleeps.append(s)

        with patch.object(app, "_refresh_estimates", new=refresh):
            warmed = await app._morning_warm_estimates(
                [1, 2, 3, 4, 5], batch=2, gap_s=5, sleep=fake_sleep)
        self.assertEqual(warmed, [1, 2, 3, 4, 5])
        self.assertEqual([c.args[0] for c in refresh.await_args_list],
                         [1, 2, 3, 4, 5])
        # Breather after #2 and #4 only — not before the first batch,
        # not after the last.
        self.assertEqual(sleeps, [5, 5])
