"""CN non-trading-day guard for the valuation page (2026-12-04, item 5).

Regression: Saturday 2026-11-28 10:00 with the same inputs as Friday
10:00, _compute_estimates returned the identical est_change_pct (+0.13%,
beta-calibrated): Sina replays Friday's A-share quotes on Saturday and
_cn_quote_ref_day accepts them (ref day rolls back to Friday), and
_preopen_no_us is False on weekends, so nothing cleared the estimate.
The card then showed Friday's move as a fresh 预估, with an 估算偏差
that was mostly beta alpha, and the sparkline rolled its session day
back to Friday without a date label.

Fix: _cn_closed_no_us — CN non-trading day (weekend / CN holiday) with
no US holdings — clears the estimate in _compute_estimates /
_estimate_one (est None, cn_closed flag; card shows 休市·暂无估值)
and empties the series (card shows 今日休市). A QDII fund's US leg is
exempt: its Friday US session is the valid estimate of the unpublished
Friday NAV, so pure-US funds keep their estimate. Feeders and bond
funds lose the closed-day estimate too (their Friday index/proxy move
is a replay); a US-index feeder is not exempt — with empty holdings
the card cannot tell it from an A-index feeder, so showing its
estimate under 休市 would contradict the card state.
All DB writes go to a temp file; upstream fetchers are mocked.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests.test_preopen as tp
from tests._common import REPO_ROOT, app, cn, frozen_time

# Friday-replay quotes: Sina serves the same Friday row on Saturday.
REPLAY_QUOTE = {"name": "贵州茅台", "prev_close": 1500.0, "current": 1522.5,
                "change_pct": 1.50, "quote_time": "2026-11-27 15:00"}

_TMPDIR = None
_TMP_DB = None
_SAVED_QUOTE = None


def setUpModule():
    global _TMPDIR, _TMP_DB, _SAVED_QUOTE
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO users(username, password_hash, created_at, is_admin)"
            " VALUES('admin','x','2026-11-26',1)")
        conn.execute(
            "INSERT INTO user_funds(user_id, fund_code, fund_name, sort_order, created_at)"
            " VALUES(1,'024481','测试基金',0,'2026-11-26')")
    _SAVED_QUOTE = dict(tp.QUOTES["sh600519"])
    tp.QUOTES["sh600519"] = dict(REPLAY_QUOTE)


def tearDownModule():
    tp.QUOTES["sh600519"] = _SAVED_QUOTE
    patch.stopall()
    _TMPDIR.cleanup()


def _freeze(year, month, day, hour, minute):
    return frozen_time(cn(year, month, day, hour, minute))


class _MockTrends:
    """Mocked fetch_holding_trends for _compute_series tests."""

    def __init__(self, trends):
        self.trends = trends
        self._saved = None

    def __enter__(self):
        self._saved = app.fetch_holding_trends

        async def fake_trends(code, mmap, date_str, name=None, market=None, **kw):
            return self.trends.get(code)

        app.fetch_holding_trends = fake_trends
        return self

    def __exit__(self, *exc):
        app.fetch_holding_trends = self._saved
        return False


class _MockFeeder:
    """Mocked index resolution + index trends for feeder-fund tests."""

    def __init__(self, secid, chg_pct):
        self.secid = secid
        self.chg_pct = chg_pct
        self._saved = {}

    def __enter__(self):
        self._saved = {"resolve_fund_index": app.resolve_fund_index,
                       "fetch_stock_trends": app.fetch_stock_trends}
        ts = int(cn(2026, 11, 27, 15, 0).timestamp())

        async def fake_idx(code):
            return {"index_name": "测试指数", "secid": self.secid}

        async def fake_trends(secid, date_str, **kw):
            return {"pre_close": 100.0,
                    "points": [[ts, 100.0 + self.chg_pct]]}

        app.resolve_fund_index = fake_idx
        app.fetch_stock_trends = fake_trends
        return self

    def __exit__(self, *exc):
        for name, fn in self._saved.items():
            setattr(app, name, fn)
        return False


class TestCnClosedNoUs(unittest.TestCase):
    def test_saturday_a_is_closed(self):
        self.assertTrue(app._cn_closed_no_us(cn(2026, 11, 28, 10, 0), tp.HOLDINGS))

    def test_saturday_us_is_not_closed(self):
        self.assertFalse(app._cn_closed_no_us(cn(2026, 11, 28, 10, 0), tp.US_HOLDINGS))

    def test_saturday_mixed_is_not_closed(self):
        # Any US leg keeps the fund out of the guard (QDII exception is
        # decided by holdings; a mixed fund keeps its estimate).
        self.assertFalse(app._cn_closed_no_us(
            cn(2026, 11, 28, 10, 0), tp.HOLDINGS + tp.US_HOLDINGS))

    def test_saturday_empty_holdings_count_as_non_us(self):
        self.assertTrue(app._cn_closed_no_us(cn(2026, 11, 28, 10, 0), []))

    def test_sunday_is_closed(self):
        self.assertTrue(app._cn_closed_no_us(cn(2026, 11, 29, 10, 0), tp.HOLDINGS))

    def test_cn_holiday_weekday_is_closed(self):
        self.assertTrue(app._cn_closed_no_us(cn(2026, 10, 1, 10, 0), tp.HOLDINGS))

    def test_friday_is_not_closed(self):
        self.assertFalse(app._cn_closed_no_us(cn(2026, 11, 27, 10, 0), tp.HOLDINGS))

    def test_friday_preopen_is_not_closed(self):
        # Trading day before the open is pre-open, not a closed day.
        self.assertFalse(app._cn_closed_no_us(cn(2026, 11, 27, 9, 12), tp.HOLDINGS))


class TestComputeEstimatesWeekend(unittest.IsolatedAsyncioTestCase):
    async def test_saturday_a_replay_sends_no_estimate(self):
        # Reported case: same inputs as Friday 10:00 gave +0.13%.
        with tp._MockUpstream(), _freeze(2026, 11, 28, 10, 0):
            payload = await app._compute_estimates(1)
        (fund,) = payload["funds"]
        self.assertTrue(fund["cn_closed"])
        self.assertFalse(fund["cn_preopen"])
        self.assertIsNone(fund["est_change_pct"])
        self.assertIsNone(fund["est_nav"])
        self.assertEqual(fund["dwjz"], 1.0288)
        # Sector move is Friday's replay too — name/share stay, move drops.
        self.assertIsNone(fund["sector"]["change_pct"])

    async def test_same_inputs_friday_show_calibrated_estimate(self):
        # Control: Friday 10:00 with the replay quotes is a live estimate.
        with tp._MockUpstream(), _freeze(2026, 11, 27, 10, 0):
            payload = await app._compute_estimates(1)
        (fund,) = payload["funds"]
        self.assertFalse(fund["cn_closed"])
        self.assertEqual(fund["est_change_pct"], 0.13)
        self.assertEqual(fund["est_nav"], 1.0301)
        self.assertEqual(fund["sector"]["change_pct"], 1.5)

    async def test_cn_holiday_sends_no_estimate(self):
        # 2026-10-01 (Thu, National Day): raw 0.00% + alpha must not
        # become a fake -0.02% estimate either.
        with tp._MockUpstream(), _freeze(2026, 10, 1, 10, 0):
            payload = await app._compute_estimates(1)
        (fund,) = payload["funds"]
        self.assertTrue(fund["cn_closed"])
        self.assertIsNone(fund["est_change_pct"])
        self.assertIsNone(fund["est_nav"])

    async def test_saturday_us_holdings_keep_estimate(self):
        # QDII exception: Friday's US session is the valid estimate of
        # the unpublished Friday NAV (ET 2026-11-27 is an early close,
        # not a holiday, so us_holiday stays False).
        with tp._MockUpstream() as m, _freeze(2026, 11, 28, 10, 0):
            m.holdings = tp.US_HOLDINGS
            payload = await app._compute_estimates(1)
        (fund,) = payload["funds"]
        self.assertFalse(fund["cn_closed"])
        self.assertFalse(fund["us_holiday"])
        self.assertEqual(fund["est_change_pct"], -0.16)

    async def test_friday_us_index_feeder_estimates(self):
        # Feeder path itself works (also covers the today_et fix in
        # _compute_estimates): Friday 2026-12-04, US index +1.00%.
        # (2026-11-27 is Thanksgiving in ET, so the US-index feeder
        # would be holiday-gated that day instead.)
        with tp._MockUpstream() as m, _MockFeeder("105.IXIC", 1.0), \
                _freeze(2026, 12, 4, 10, 0):
            m.holdings = []
            payload = await app._compute_estimates(1)
        (fund,) = payload["funds"]
        self.assertFalse(fund["cn_closed"])
        self.assertEqual(fund["est_change_pct"], 1.0)

    async def test_saturday_us_index_feeder_sends_no_estimate(self):
        # Closed-day nulling covers feeders too: Friday's index move is
        # a replay for the card, and with empty holdings the card cannot
        # tell a US-index feeder from an A-index one.
        with tp._MockUpstream() as m, _MockFeeder("105.IXIC", 1.0), \
                _freeze(2026, 11, 28, 10, 0):
            m.holdings = []
            payload = await app._compute_estimates(1)
        (fund,) = payload["funds"]
        self.assertTrue(fund["cn_closed"])
        self.assertIsNone(fund["est_change_pct"])

    async def test_saturday_a_index_feeder_sends_no_estimate(self):
        with tp._MockUpstream() as m, _MockFeeder("1.000300", 0.5), \
                _freeze(2026, 11, 28, 10, 0):
            m.holdings = []
            payload = await app._compute_estimates(1)
        (fund,) = payload["funds"]
        self.assertTrue(fund["cn_closed"])
        self.assertIsNone(fund["est_change_pct"])


class TestEstimateOneWeekend(unittest.IsolatedAsyncioTestCase):
    async def test_saturday_a_sends_no_estimate(self):
        with tp._MockUpstream(), _freeze(2026, 11, 28, 10, 0):
            est = await app._estimate_one("024481", "测试基金")
        self.assertTrue(est["cn_closed"])
        self.assertIsNone(est["est_change_pct"])
        self.assertIsNone(est["est_nav"])

    async def test_friday_shows_calibrated_estimate(self):
        with tp._MockUpstream(), _freeze(2026, 11, 27, 10, 0):
            est = await app._estimate_one("024481", "测试基金")
        self.assertFalse(est["cn_closed"])
        self.assertEqual(est["est_change_pct"], 0.13)


class TestSeriesWeekend(unittest.IsolatedAsyncioTestCase):
    def _trends(self):
        # Friday session points (Beijing): A 09:30/10:00, US 22:00/23:00.
        return {
            "600519": {"pre_close": 1500.0, "points": [
                [int(cn(2026, 11, 27, 9, 30).timestamp()), 1522.5],
                [int(cn(2026, 11, 27, 10, 0).timestamp()), 1522.5]]},
            "AAPL": {"pre_close": 270.0, "points": [
                [int(cn(2026, 11, 27, 22, 0).timestamp()), 267.3],
                [int(cn(2026, 11, 27, 23, 0).timestamp()), 266.25]]},
        }

    async def test_saturday_a_series_empty(self):
        # No Friday session replayed as today's curve.
        with tp._MockUpstream(), _MockTrends(self._trends()), \
                _freeze(2026, 11, 28, 10, 0):
            series = await app._compute_series(1)
        self.assertEqual(series["024481"], [])

    async def test_friday_a_series_has_points(self):
        with tp._MockUpstream(), _MockTrends(self._trends()), \
                _freeze(2026, 11, 27, 10, 0):
            series = await app._compute_series(1)
        self.assertGreaterEqual(len(series["024481"]), 2)

    async def test_saturday_us_series_kept(self):
        # US leg: Friday's session genuinely ran overnight into
        # Saturday, same as a weekday pre-open curve.
        with tp._MockUpstream() as m, _MockTrends(self._trends()), \
                _freeze(2026, 11, 28, 10, 0):
            m.holdings = tp.US_HOLDINGS
            series = await app._compute_series(1)
        self.assertGreaterEqual(len(series["024481"]), 2)


class TestFrontendWeekend(unittest.TestCase):
    def test_card_shows_closed_note(self):
        html = (REPO_ROOT / "static" / "index.html").read_text()
        self.assertIn("cn_closed", html)
        self.assertIn("休市·暂无估值", html)

    def test_sparkline_shows_closed(self):
        html = (REPO_ROOT / "static" / "index.html").read_text()
        self.assertIn("f.cn_closed", html)
        self.assertIn("今日休市", html)


if __name__ == "__main__":
    unittest.main()
