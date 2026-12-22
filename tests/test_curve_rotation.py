"""Base-curve rotation + own minute points mechanism (2026-12-18).

Tristan定案: Tencent minute trends are the base curve, refreshed for
every tracked fund (watchlist union holdings) by a staggered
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
        # fetched_at must be post-open today: rows fetched before
        # 09:30 are rejected whole as pre-open templates, so a plain
        # time.time() fixture fails when the suite runs pre-open.
        fetched = max(time.time(), app.datetime.now(app.CN_TZ).replace(
            hour=9, minute=31, second=0, microsecond=0).timestamp())
        with app.db() as conn:
            conn.execute(
                "INSERT INTO stock_trends_cache VALUES('1.600519', ?,"
                " ?, ?)", (today, _json.dumps(payload), fetched))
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
        # Old but post-open: time.time() - 3600 lands before the
        # 09:30 open when the suite runs 09:30-10:30 on a weekday,
        # and the pre-open-template guard then (correctly) rejects
        # the row whole. Pin fetched_at to today's 09:31 instead;
        # stale_ok serves it however old it is.
        fetched = app.datetime.now(app.CN_TZ).replace(
            hour=9, minute=31, second=0, microsecond=0).timestamp()
        with app.db() as conn:
            conn.execute(
                "INSERT INTO stock_trends_cache VALUES('1.600519', ?,"
                " ?, ?)", (today, _json.dumps(payload), fetched))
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



class TestNoMinuteCodeClass(unittest.IsolatedAsyncioTestCase):
    """2026-12-18 fix 1: bond/convertible holdings have no Tencent
    minute data; they must never enter the rotation or any other
    trends fetch path. Feeder indexes / bond-proxy ETFs are secid
    entries and keep their fetch."""

    def test_classifier(self):
        for code in ("600519", "000001", "300308", "688981", "920001",
                     "511380", "511260", "159915", "180101", "508001",
                     "399006", "00700", "NVDA"):
            self.assertTrue(app._holding_has_minute_data(code), code)
        for code in ("113050", "123456",    # convertibles SH/SZ
                     "019547", "102401",    # pure bonds
                     "204001",              # repo
                     "2600002", ""):        # 7-digit bond / empty
            self.assertFalse(app._holding_has_minute_data(code), code)
        # KR bare code disambiguated by the market map, TW by market.
        self.assertTrue(app._holding_has_minute_data(
            "005930", {"005930": None}))
        self.assertEqual(app._holding_market(
            "005930", {"005930": None}), "KR")
        self.assertTrue(app._holding_has_minute_data(
            "2330", {}, "TW"))
        self.assertFalse(app._holding_has_minute_data(
            "113050", {}, "A"))

    async def test_holding_fetch_never_hits_upstream_for_bonds(self):
        calls = []

        async def fake_stock_trends(secid, date_str, force=False,
                                    stale_ok=False):
            calls.append(secid)
            return {"pre_close": 1.0, "points": [[1, 1.0]]}

        with patch.object(app, "fetch_stock_trends", fake_stock_trends):
            for code in ("113050", "019547", "2600002"):
                out = await app.fetch_holding_trends(
                    code, None, "2026-12-18", force=True)
                self.assertIsNone(out, code)
        self.assertEqual(calls, [])

    async def test_short_payload_not_retried_and_backs_off_a_day(self):
        import json as _json
        _reset_points()
        today = app.datetime.now(app.CN_TZ).strftime("%Y-%m-%d")
        secid = "1.688999"
        app._trends_fail_until.pop(secid, None)
        body = _json.dumps({"code": 0, "data": {"sh688999": {
            "data": {"data": [], "date": today.replace("-", "")},
            "qt": {"sh688999": ["1", "x", "688999", "0", "10.0"]
                   + ["0"] * 26}}}})
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            if "ifzq" in url:
                from tests._common import FakeResp
                return FakeResp(text=body, content=body.encode())
            raise RuntimeError("down")

        try:
            with patch.object(app, "upstream_get", fake_get), \
                    patch.object(app._upstream_manager,
                                 "is_silenced_url", lambda url: False):
                out = await app.fetch_stock_trends(secid, today)
                self.assertIsNone(out)
                # Tencent once (no retry), then fallbacks; the secid
                # is now backed off ~24h, so a forced rotation turn
                # spends zero upstream requests.
                self.assertEqual(
                    sum("ifzq" in u for u in calls), 1, calls)
                self.assertGreater(
                    app._trends_fail_until[secid] - time.time(),
                    23 * 3600)
                n_calls = len(calls)
                out = await app.fetch_stock_trends(
                    secid, today, force=True)
                self.assertIsNone(out)
                self.assertEqual(len(calls), n_calls)
        finally:
            app._trends_fail_until.pop(secid, None)


class TestPreopenPoisonPayload(unittest.IsolatedAsyncioTestCase):
    """2026-12-18 fix 2: pre-open template rows (lunch points, 15:00
    future tail) must not serve as the day's base curve or block the
    own-point merge, and must self-clean on read."""

    def _ts(self, day, hh, mm):
        return int(day.replace(hour=hh, minute=mm).timestamp())

    def test_usable_payload_guards(self):
        day = cn(2026, 12, 11)   # Friday
        pts = [[self._ts(day, 9, 30), 10.0],
               [self._ts(day, 11, 30), 10.1],
               [self._ts(day, 12, 0), 10.1],    # A lunch fake
               [self._ts(day, 13, 0), 10.2],
               [self._ts(day, 15, 0), 10.3]]
        payload = {"pre_close": 10.0, "points": pts}
        # Fetched 04:47 pre-open: rejected whole.
        self.assertIsNone(app._usable_trends_payload(
            "1.600519", "2026-12-11", payload,
            fetched_at=self._ts(day, 4, 47),
            now_ts=self._ts(day, 10, 0)))
        # Fetched in session, read at 10:00: lunch + future dropped.
        out = app._usable_trends_payload(
            "1.600519", "2026-12-11", payload,
            fetched_at=self._ts(day, 9, 35),
            now_ts=self._ts(day, 10, 0))
        self.assertEqual([p[0] for p in out["points"]],
                         [self._ts(day, 9, 30)])
        # Read after close: lunch dropped, endpoints kept.
        out = app._usable_trends_payload(
            "1.600519", "2026-12-11", payload,
            fetched_at=self._ts(day, 15, 5),
            now_ts=self._ts(day, 16, 0))
        self.assertEqual(
            [p[0] for p in out["points"]],
            [self._ts(day, 9, 30), self._ts(day, 11, 30),
             self._ts(day, 13, 0), self._ts(day, 15, 0)])
        # HK lunch is 12:01-12:59; 12:00 endpoint kept.
        hk = {"pre_close": 1.0, "points": [
            [self._ts(day, 12, 0), 1.0], [self._ts(day, 12, 30), 1.0],
            [self._ts(day, 13, 0), 1.0]]}
        out = app._usable_trends_payload(
            "116.00700", "2026-12-11", hk,
            fetched_at=self._ts(day, 13, 5),
            now_ts=self._ts(day, 14, 0))
        self.assertEqual(len(out["points"]), 2)

    async def test_poison_row_deleted_not_served_stale_ok(self):
        import json as _json
        _reset_points()
        day = cn(2026, 12, 11)
        payload = {"pre_close": 10.0, "points": [
            [self._ts(day, 9, 30), 10.0], [self._ts(day, 12, 0), 10.0],
            [self._ts(day, 15, 0), 10.0]]}
        with app.db() as conn:
            conn.execute(
                "INSERT INTO stock_trends_cache VALUES('1.600519',"
                " '2026-12-11', ?, ?)",
                (_json.dumps(payload), self._ts(day, 4, 47)))
        app._trends_fail_until.pop("1.600519", None)

        async def fake_get(url, **kw):
            raise RuntimeError("down")

        try:
            with patch.object(app, "upstream_get", fake_get), \
                    patch.object(app._upstream_manager,
                                 "is_silenced_url", lambda url: False):
                out = await app.fetch_stock_trends(
                    "1.600519", "2026-12-11", stale_ok=True)
            self.assertIsNone(out)   # poison never served
            with app.db() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM stock_trends_cache"
                    " WHERE secid='1.600519'"
                    " AND date='2026-12-11'").fetchone()
            self.assertEqual(row[0], 0)   # and it self-cleaned
        finally:
            app._trends_fail_until.pop("1.600519", None)

    async def test_future_template_never_cached(self):
        _reset_points()
        today = app.datetime.now(app.CN_TZ).strftime("%Y-%m-%d")
        secid = "1.688998"
        app._trends_fail_until.pop(secid, None)
        now = int(time.time())

        async def fake_tencent(s, d):
            return {"pre_close": 10.0,
                    "points": [[now + 3600, 10.0], [now + 7200, 10.0]]}

        async def fake_get(url, **kw):
            raise RuntimeError("down")

        try:
            with patch.object(app, "_fetch_tencent_trends",
                              fake_tencent), \
                    patch.object(app, "upstream_get", fake_get), \
                    patch.object(app._upstream_manager,
                                 "is_silenced_url", lambda url: False):
                out = await app.fetch_stock_trends(secid, today)
            self.assertIsNone(out)
            with app.db() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM stock_trends_cache"
                    " WHERE secid=?", (secid,)).fetchone()
            self.assertEqual(row[0], 0)
        finally:
            app._trends_fail_until.pop(secid, None)

    def test_merge_drops_future_base_tail(self):
        base = [[1000, 0.5], [19000, 0.9]]   # 15:00 template tail
        own = [[1600, 0.6], [2200, 0.7]]
        self.assertEqual(
            app._merge_own_points(base, own, now_ts=2500),
            [[1000, 0.5], [1600, 0.6], [2200, 0.7]])


class TestRotationPoolFiltering(unittest.IsolatedAsyncioTestCase):
    """Rotation pool: no-minute code classes out, closed markets
    out, feeder/bond-proxy secids in during their session."""

    async def _run_rotation(self, now):
        _reset_points()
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
                " VALUES(1, '000001', '混合基金', 0, '2026-01-01')")
        warmed, stock_warmed = [], []

        async def fake_holdings(code):
            return {"holdings": [
                {"code": "600519", "name": "贵州茅台", "weight": 10.0},
                {"code": "113050", "name": "某转债", "weight": 10.0},
                {"code": "019547", "name": "某国债", "weight": 10.0},
                {"code": "NVDA", "name": "英伟达", "weight": 10.0}]}

        async def fake_mmap(code):
            return {}

        async def fake_holding_trends(code, mmap, date_str, name,
                                      market, force=False):
            warmed.append(code)
            return {"pre_close": 1.0, "points": [[1, 1.0]]}

        async def fake_stock_trends(secid, date_str, force=False,
                                    **kw):
            stock_warmed.append(secid)
            return {"pre_close": 1.0, "points": [[1, 1.0]]}

        saved = app._trends_rotation_cursor
        app._trends_rotation_cursor = 0
        try:
            with patch.object(app, "_in_trading_window",
                              lambda now=None: True), \
                    patch.object(app, "fetch_holdings", fake_holdings), \
                    patch.object(app, "fetch_stock_market_map",
                                 fake_mmap), \
                    patch.object(app, "fetch_holding_trends",
                                 fake_holding_trends), \
                    patch.object(app, "fetch_stock_trends",
                                 fake_stock_trends):
                outs = [await app._trends_warm_once(now=now)
                        for _ in range(app._TRENDS_ROTATION_SLICES)]
        finally:
            app._trends_rotation_cursor = saved
            with app.db() as conn:
                conn.execute("DELETE FROM user_funds")
                conn.execute("DELETE FROM users")
        return warmed, stock_warmed, outs

    async def test_cn_session_pool(self):
        warmed, stock_warmed, outs = await self._run_rotation(
            cn(2026, 11, 24, 10, 0))   # Tue CN session, US closed
        self.assertEqual(warmed, ["600519"])
        # Bond-proxy ETFs (511380 convertible proxy etc.) still ride.
        self.assertIn("1.511380", stock_warmed)
        self.assertIn("1.511260", stock_warmed)
        self.assertTrue(all(o["excluded_no_minute"] == 2
                            for o in outs))
        self.assertTrue(all(o["excluded_off_session"] >= 1
                            for o in outs))   # NVDA

    async def test_us_session_pool(self):
        warmed, stock_warmed, outs = await self._run_rotation(
            cn(2026, 11, 24, 22, 30))  # Tue night Beijing, US open
        self.assertEqual(warmed, ["NVDA"])
        # A-share bond proxies wait for the CN session.
        self.assertNotIn("1.511260", stock_warmed)
        self.assertTrue(all(o["excluded_no_minute"] == 2
                            for o in outs))


class TestDailyNoDataBackoff(unittest.IsolatedAsyncioTestCase):
    """Daily-closes fallback chain: a secid with no closes anywhere
    and nothing cached backs off 24h instead of re-running
    Eastmoney/Tencent/fuyao/Yahoo on every beta/prewarm pass."""

    async def test_empty_daily_backs_off(self):
        secid = "1.113050"
        with app.db() as conn:
            conn.execute(
                "DELETE FROM stock_daily_cache WHERE secid=?",
                (secid,))
        app._daily_fail_until.pop(secid, None)
        calls = []

        async def fake_get(url, **kw):
            calls.append(url)
            raise RuntimeError("down")

        try:
            with patch.object(app, "upstream_get", fake_get), \
                    patch.object(app, "FUYAO_ENABLED", False), \
                    patch.object(app, "_fetch_yahoo_daily_closes",
                                 AsyncMock(return_value={})):
                self.assertEqual(
                    await app.fetch_daily_closes(secid, days=5), {})
                n = len(calls)
                self.assertGreater(n, 0)
                self.assertEqual(
                    await app.fetch_daily_closes(secid, days=5), {})
                self.assertEqual(len(calls), n)   # no re-hammering
        finally:
            app._daily_fail_until.pop(secid, None)


if __name__ == "__main__":
    unittest.main()
