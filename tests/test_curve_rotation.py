"""Base-curve rotation + own minute points mechanism (2026-12-18).

Tristan定案: Tencent minute trends are the base curve, refreshed for
every tracked fund (watchlist union holdings) by a 10-minute staggered
rotation; between rotation turns the fund's own per-minute estimate
points (batch quotes, fund_minute_points) fill the tail after the
base curve's last point. Opening the page must show a curve whose
end equals the estimate number, without a trends fetch per holding.

Covers: merge semantics (strictly-after, no dupes, own-only),
recorder session/guards/calibration/feeder/bond/dedupe/prune,
series merge + own-only + terminal guard, cold history/today
returning own points without waiting, force-refresh bypassing a
fresh trends cache, tracked-fund union scope, and the detail-page
frontend口径. All DB writes go to a temp file; upstream is mocked.
"""
import asyncio
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests._common import REPO_ROOT, app, cn, frozen_time

_TMPDIR = None


def setUpModule():
    global _TMPDIR
    _TMPDIR = tempfile.TemporaryDirectory()
    patch.object(app, "DB_PATH",
                 Path(_TMPDIR.name) / "test.db").start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _reset_points():
    app._minute_point_last_ts = 0
    with app.db() as conn:
        conn.execute("DELETE FROM fund_minute_points")
        conn.execute("DELETE FROM fund_beta")
        conn.execute("DELETE FROM fund_type_cache")
        conn.execute("DELETE FROM fund_stock_position")
        conn.execute("DELETE FROM stock_trends_cache")


def _a_fund(code="024481", weight=50.0):
    return {"code": code, "name": "测试基金",
            "holdings": [{"code": "600519", "name": "贵州茅台",
                          "weight": weight}],
            "syms": ["sh600519"], "source": "jjcc",
            "report_date": "2026-09-30", "index_secid": None}


A_QUOTES = {"sh600519": {"name": "贵州茅台", "prev_close": 1500.0,
                         "current": 1530.0, "change_pct": 2.0,
                         "quote_time": "2026-11-24 10:00:00"}}


class TestMergeOwnPoints(unittest.TestCase):
    def test_own_only_after_base_tail_strictly(self):
        base = [[1000, 0.5], [1600, 0.8]]
        own = [[900, 0.4], [1600, 0.9], [1660, 1.0], [1720, 1.1]]
        # At/before the base tail: dropped (base authoritative, no
        # duplicate timestamp); strictly after: appended in order.
        self.assertEqual(app._merge_own_points(base, own),
                         [[1000, 0.5], [1600, 0.8],
                          [1660, 1.0], [1720, 1.1]])

    def test_no_base_own_is_the_curve(self):
        own = [[1000, 0.5], [1060, 0.6]]
        self.assertEqual(app._merge_own_points([], own), own)
        self.assertEqual(app._merge_own_points(None, own), own)

    def test_no_own_base_unchanged(self):
        base = [[1000, 0.5]]
        self.assertEqual(app._merge_own_points(base, []), base)
        self.assertEqual(app._merge_own_points([], []), [])


class TestRecorder(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_points()

    async def test_a_session_records_beta_calibrated_point(self):
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_beta(fund_code, alpha, beta, n,"
                " updated_at) VALUES('024481', 0.1, 1.5, 60, 0)")
        # Tue 2026-11-24 10:00 CN, in session. Raw est = 50% * 2% =
        # 1.0; card口径 calibrated = 0.1 + 1.5 * 1.0 = 1.6.
        n = await app._record_fund_minute_points(
            [_a_fund()], A_QUOTES, now_cn=cn(2026, 11, 24, 10, 0))
        self.assertEqual(n, 1)
        ts = int(cn(2026, 11, 24, 10, 0).timestamp())
        self.assertEqual(app._own_minute_points(["024481"], ts - 60),
                         {"024481": [[ts, 1.6]]})
        # Same minute bucket again (40s quote cycle): deduped.
        n2 = await app._record_fund_minute_points(
            [_a_fund()], A_QUOTES, now_cn=cn(2026, 11, 24, 10, 0))
        self.assertEqual(n2, 0)

    async def test_no_record_preopen_lunch_weekend(self):
        for moment in (cn(2026, 11, 24, 9, 15),    # pre-open
                       cn(2026, 11, 24, 12, 0),    # A lunch
                       cn(2026, 11, 24, 15, 30),   # after A close
                       cn(2026, 11, 28, 10, 0)):   # Saturday
            _reset_points()
            n = await app._record_fund_minute_points(
                [_a_fund()], A_QUOTES, now_cn=moment)
            self.assertEqual(n, 0, moment)

    async def test_hk_session_records_through_a_lunch(self):
        fund = {"code": "000001", "name": "港股基金",
                "holdings": [{"code": "00700", "name": "腾讯",
                              "weight": 50.0}],
                "syms": ["hk00700"], "source": "jjcc",
                "report_date": "2026-09-30", "index_secid": None}
        quotes = {"hk00700": {"change_pct": 1.0}}
        # 11:45 CN: A lunch, HK still trading.
        n = await app._record_fund_minute_points(
            [fund], quotes, now_cn=cn(2026, 11, 24, 11, 45))
        self.assertEqual(n, 1)
        pts = app._own_minute_points(["000001"], 0)["000001"]
        self.assertEqual(pts[0][1], 0.5)

    async def test_us_session_records_at_night(self):
        fund = {"code": "000002", "name": "QDII基金",
                "holdings": [{"code": "AAPL", "name": "苹果",
                              "weight": 50.0}],
                "syms": ["gb_aapl"], "source": "jjcc",
                "report_date": "2026-09-30", "index_secid": None}
        quotes = {"gb_aapl": {"change_pct": -1.0}}
        # Tue 22:30 Beijing = Tue 09:30 ET (EST): US just opened.
        n = await app._record_fund_minute_points(
            [fund], quotes, now_cn=cn(2026, 11, 24, 22, 30))
        self.assertEqual(n, 1)
        # Daytime Beijing: US closed, no point.
        _reset_points()
        n = await app._record_fund_minute_points(
            [fund], quotes, now_cn=cn(2026, 11, 24, 10, 0))
        self.assertEqual(n, 0)

    async def test_feeder_point_from_batch_index_quote(self):
        fund = {"code": "110022", "name": "易方达沪深300ETF联接A",
                "holdings": [], "syms": [], "source": None,
                "report_date": None, "index_secid": "1.000300"}
        quotes = {"sh000300": {"change_pct": 0.8,
                               "quote_time": "2026-11-24 10:00:00"}}
        n = await app._record_fund_minute_points(
            [fund], quotes, now_cn=cn(2026, 11, 24, 10, 0))
        self.assertEqual(n, 1)
        self.assertEqual(
            app._own_minute_points(["110022"], 0)["110022"][0][1], 0.8)

    async def test_bond_point_from_proxy_quote(self):
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_type_cache(fund_code, ftype,"
                " fetched_at) VALUES('004103', '债券型-长债', 0)")
        fund = {"code": "004103", "name": "债券基金",
                "holdings": [{"code": "2600002", "name": "债券A",
                              "weight": 80.0}],
                "syms": [None], "source": "jjcc",
                "report_date": "2026-09-30", "index_secid": None}
        quotes = {"sh511260": {"change_pct": 0.05}}
        n = await app._record_fund_minute_points(
            [fund], quotes, now_cn=cn(2026, 11, 24, 10, 0))
        self.assertEqual(n, 1)
        self.assertEqual(
            app._own_minute_points(["004103"], 0)["004103"][0][1], 0.05)

    async def test_old_points_pruned(self):
        now = cn(2026, 11, 24, 10, 0)
        old_ts = int((now - timedelta(days=10)).timestamp())
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('024481', ?, 0.5)",
                (old_ts,))
        await app._record_fund_minute_points(
            [_a_fund()], A_QUOTES, now_cn=now)
        pts = app._own_minute_points(["024481"], 0)["024481"]
        self.assertTrue(all(ts > old_ts for ts, _ in pts))
        self.assertEqual(len(pts), 1)


class TestTrackedFundsUnion(unittest.TestCase):
    def test_watchlist_union_holdings(self):
        with app.db() as conn:
            conn.execute("DELETE FROM user_funds")
            conn.execute("DELETE FROM user_holdings")
            conn.execute("DELETE FROM users")
            conn.execute(
                "INSERT INTO users(id, username, password_hash,"
                " created_at) VALUES(1, 'u1', 'x', '2026-01-01')")
            conn.execute(
                "INSERT INTO user_funds(user_id, fund_code, fund_name,"
                " sort_order, created_at)"
                " VALUES(1, '000001', '自选基金', 0, '2026-01-01')")
            for code in ("000001", "000002"):
                conn.execute(
                    "INSERT INTO user_holdings(user_id, fund_code,"
                    " buy_date, shares, cost_amount, created_at,"
                    " updated_at) VALUES(1, ?, '2026-01-01', '100',"
                    " '100', '2026-01-01', '2026-01-01')", (code,))
        try:
            tracked = app._tracked_funds()
        finally:
            with app.db() as conn:
                conn.execute("DELETE FROM user_funds")
                conn.execute("DELETE FROM user_holdings")
                conn.execute("DELETE FROM users")
        self.assertEqual([t["fund_code"] for t in tracked],
                         ["000001", "000002"])
        self.assertEqual(tracked[0]["fund_name"], "自选基金")
        self.assertEqual(tracked[1]["fund_name"], "000002")


class _SeriesMocks:
    """Mocked upstreams for _compute_series at Tue 10:00 CN."""

    def __init__(self, trends):
        self.trends = trends
        self._saved = {}

    def __enter__(self):
        names = ("fetch_holdings", "fetch_stock_market_map",
                 "holding_quote_symbol", "fetch_stock_position",
                 "fetch_holding_trends", "fetch_quotes",
                 "fetch_fund_type", "resolve_fund_index",
                 "fetch_stock_trends", "_ensure_beta", "_beta_row")
        self._saved = {n: getattr(app, n) for n in names}
        trends = self.trends

        async def fake_holdings(code):
            return {"holdings": [{"code": "600519", "name": "贵州茅台",
                                  "weight": 50.0}],
                    "report_label": None, "report_date": "2026-09-30",
                    "source": "jjcc", "stale": False}

        async def fake_mmap(code):
            return {}

        async def fake_sym(h, mmap):
            return "sh600519"

        async def fake_position(code):
            return 50.0

        async def fake_holding_trends(code, mmap, date_str, name=None,
                                      market=None, force=False, stale_ok=False):
            return trends

        async def fake_quotes(symbols):
            return dict(A_QUOTES)

        async def fake_ftype(code):
            return "混合型-偏股"

        app.fetch_holdings = fake_holdings
        app.fetch_stock_market_map = fake_mmap
        app.holding_quote_symbol = fake_sym
        app.fetch_stock_position = fake_position
        app.fetch_holding_trends = fake_holding_trends
        app.fetch_quotes = fake_quotes
        app.fetch_fund_type = fake_ftype
        app._ensure_beta = lambda code: None
        app._beta_row = lambda code: None
        return self

    def __exit__(self, *exc):
        for name, fn in self._saved.items():
            setattr(app, name, fn)
        return False


def _seed_series_user():
    with app.db() as conn:
        conn.execute("DELETE FROM user_funds")
        conn.execute("DELETE FROM user_holdings")
        conn.execute("DELETE FROM users")
        conn.execute(
            "INSERT INTO users(id, username, password_hash, created_at)"
            " VALUES(1, 'u1', 'x', '2026-01-01')")
        conn.execute(
            "INSERT INTO user_funds(user_id, fund_code, fund_name,"
            " sort_order, created_at)"
            " VALUES(1, '024481', '测试基金', 0, '2026-01-01')")


class TestSeriesMerge(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_points()
        _seed_series_user()

    def tearDown(self):
        with app.db() as conn:
            conn.execute("DELETE FROM user_funds")
            conn.execute("DELETE FROM users")

    async def test_base_plus_own_tail_plus_live_final(self):
        day = cn(2026, 11, 24)
        t0930 = int(day.replace(hour=9, minute=30).timestamp())
        t0950 = int(day.replace(hour=9, minute=50).timestamp())
        t0955 = int(day.replace(hour=9, minute=55).timestamp())
        # Base curve buckets end 09:50 (rotation up to ~10min old);
        # own points at 09:50 (dup, dropped) and 09:55 (tail).
        trends = {"pre_close": 1500.0, "points": [
            [t0930, 1515.0], [t0950, 1522.5]]}
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('024481', ?, 0.9)",
                (t0950,))
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('024481', ?, 0.95)",
                (t0955,))
        with _SeriesMocks(trends), frozen_time(cn(2026, 11, 24, 10, 0)):
            series = await app._compute_series(1)
        pts = series["024481"]
        stamps = [ts for ts, _ in pts]
        self.assertEqual(len(stamps), len(set(stamps)))  # no dupes
        self.assertIn([t0955, 0.95], pts)                # own tail
        # Final point = live estimate (50% * 2% = 1.0), after the tail.
        self.assertEqual(pts[-1][1], 1.0)
        self.assertGreater(pts[-1][0], t0955)

    async def test_own_only_when_base_missing(self):
        day = cn(2026, 11, 24)
        t0955 = int(day.replace(hour=9, minute=55).timestamp())
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('024481', ?, 0.95)",
                (t0955,))
        with _SeriesMocks(None), frozen_time(cn(2026, 11, 24, 10, 0)):
            series = await app._compute_series(1)
        pts = series["024481"]
        self.assertGreaterEqual(len(pts), 2)   # curve exists
        self.assertEqual(pts[0], [t0955, 0.95])
        self.assertEqual(pts[-1][1], 1.0)      # live final point

    async def test_terminal_preopen_never_merges_own(self):
        # Own points from yesterday must not paint as today's curve
        # before the open (existing terminal guard wins).
        t_yday = int(cn(2026, 11, 23, 14, 0).timestamp())
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('024481', ?, 0.95)",
                (t_yday,))
        with _SeriesMocks(None), frozen_time(cn(2026, 11, 24, 9, 0)):
            series = await app._compute_series(1)
        self.assertEqual(series["024481"], [])


class TestHistoryColdPath(unittest.IsolatedAsyncioTestCase):
    async def test_cold_returns_own_points_without_waiting(self):
        _reset_points()
        _seed_series_user()
        now_cn = app.datetime.now(app.CN_TZ)
        ts = int(now_cn.timestamp()) // 60 * 60
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('024481', ?, 0.95)",
                (ts,))
        app._series_cache.clear()
        app._series_tasks.clear()
        started = []

        async def fake_refresh(uid):
            started.append(uid)

        try:
            with patch.object(app, "current_user_id", lambda s: 1), \
                    patch.object(app, "_refresh_series", fake_refresh):
                result = await asyncio.wait_for(
                    app.history_today(session="x"), timeout=5)
                await asyncio.sleep(0)
        finally:
            app._series_cache.clear()
            app._series_tasks.clear()
            with app.db() as conn:
                conn.execute("DELETE FROM user_funds")
                conn.execute("DELETE FROM users")
        # Own points paint immediately, marked updating; the merged
        # recompute runs in the background, never blocking the open.
        self.assertEqual(result["series"]["024481"], [[ts, 0.95]])
        self.assertTrue(result["stale"])
        self.assertEqual(started, [1])


class TestHistoryHitMerge(unittest.IsolatedAsyncioTestCase):
    async def test_cached_series_gets_own_tail_on_poll(self):
        _reset_points()
        now_ts = int(time.time())
        base = [[now_ts - 600, 0.5], [now_ts - 300, 0.8]]
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('024481', ?, 0.9)",
                (now_ts - 120,))
            conn.execute(
                "INSERT INTO fund_minute_points VALUES('000001', ?, 0.9)",
                (now_ts - 120,))
        # 000001 empty = terminal guard paint; own points must not
        # resurrect it. 024481 gets its tail merged on the poll.
        app._series_cache.clear()
        app._series_tasks.clear()
        app._series_cache[1] = (time.time() - 200,
                                {"024481": [list(p) for p in base],
                                 "000001": []})
        try:
            with patch.object(app, "current_user_id", lambda s: 1), \
                    patch.object(app, "_refresh_series", AsyncMock()):
                result = await app.history_today(session="x")
        finally:
            app._series_cache.clear()
            app._series_tasks.clear()
        self.assertEqual(result["series"]["024481"],
                         base + [[now_ts - 120, 0.9]])
        self.assertEqual(result["series"]["000001"], [])
        self.assertTrue(result["stale"])  # age semantics preserved


class TestForceRefresh(unittest.IsolatedAsyncioTestCase):
    async def test_force_bypasses_fresh_cache(self):
        _reset_points()
        today = app.datetime.now(app.CN_TZ).strftime("%Y-%m-%d")
        payload = {"pre_close": 10.0, "points": [[1000, 10.1]]}
        import json as _json
        with app.db() as conn:
            conn.execute(
                "INSERT INTO stock_trends_cache VALUES('1.600519', ?,"
                " ?, ?)", (today, _json.dumps(payload), time.time()))
        calls = []

        async def fake_tencent(secid, date_str):
            calls.append(secid)
            return {"pre_close": 10.0, "points": [[2000, 10.2]]}

        app._trends_fail_until.clear()
        with patch.object(app, "_fetch_tencent_trends", fake_tencent):
            # Fresh cache: page read serves it, no upstream.
            out = await app.fetch_stock_trends("1.600519", today)
            self.assertEqual(out["points"], [[1000, 10.1]])
            self.assertEqual(calls, [])
            # Rotation turn: force refetches despite the fresh cache.
            out = await app.fetch_stock_trends(
                "1.600519", today, force=True)
            self.assertEqual(out["points"], [[2000, 10.2]])
            self.assertEqual(calls, ["1.600519"])

    async def test_stale_ok_serves_old_db_row_without_upstream(self):
        # 2026-12-18 restart: series compute must rebuild the full-day
        # base curve from DB however old the row is, never refetch
        # every holding through the upstream budget.
        _reset_points()
        today = app.datetime.now(app.CN_TZ).strftime("%Y-%m-%d")
        payload = {"pre_close": 10.0,
                   "points": [[1000, 10.1], [2000, 10.2]]}
        import json as _json
        with app.db() as conn:
            conn.execute(
                "INSERT INTO stock_trends_cache VALUES('1.600519', ?,"
                " ?, ?)", (today, _json.dumps(payload),
                           time.time() - 3600))
        calls = []

        async def fake_tencent(secid, date_str):
            calls.append(secid)
            return {"pre_close": 10.0, "points": [[3000, 10.3]]}

        app._trends_fail_until.clear()
        app._secid_fail_at["600519"] = time.time()
        try:
            with patch.object(app, "_fetch_tencent_trends", fake_tencent):
                out = await app.fetch_stock_trends(
                    "1.600519", today, stale_ok=True)
                self.assertEqual(out["points"], payload["points"])
                out = await app.fetch_holding_trends(
                    "600519", None, today, stale_ok=True)
                self.assertEqual(out["points"], payload["points"])
            self.assertEqual(calls, [])
        finally:
            app._secid_fail_at.pop("600519", None)


class TestDetailFrontend(unittest.TestCase):
    def test_detail_curve_same_koujing(self):
        html = (REPO_ROOT / "static" / "index.html").read_text(
            encoding="utf-8")
        start = html.index("function detailIntradaySvg")
        body = html[start:html.index("function renderSector", start)]
        # Last point overridden with the estimate, on a copy.
        self.assertIn("raw.map(p => [p[0], p[1]])", body)
        self.assertIn("pts[pts.length - 1][1] = f.est_change_pct", body)
        # Holdings-only fund still draws (pseudo-fund fallback).
        sector = html[html.index("function renderSector()"):]
        self.assertIn("est_change_pct: d.est_change_pct", sector[:2000])


if __name__ == "__main__":
    unittest.main()
