"""Market page CN refresh: dual-host kline fetch + honest stale, 2026-12-04.

The daily refresh used to hit only push2.eastmoney.com and silently keep
the old series when it failed, while the handler still reported
stale=False — the page showed data ending 2026-12-01 with no expiry mark.
Now _fetch_em_index_amount tries push2his then push2 (one retry each),
and the payload is stale whenever the series ends before the last trading
day whose data should exist (15:00 close rule). Tests are offline:
upstream_get is mocked; DB writes go to a temp file.
"""
import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from tests._common import FakeResp, REPO_ROOT, app, cn, frozen_time

SEED = json.loads((REPO_ROOT / "data" / "market_cn_turnover_seed.json").read_text())
SEED_DATES = [r["date"] for r in SEED]
SEED_VALUES = [float(r["amount_yi"]) for r in SEED]

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    now = datetime.now(timezone.utc).isoformat()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO users(username, password_hash, created_at, is_admin)"
            " VALUES('admin','x','2026-11-26',1)")
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at)"
            " VALUES('t1',1,'2026-11-26',?)", (now,))


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _reset_cache():
    app._MARKET_CN_CACHE.update(payload=None, fetched_at=0.0)
    app._MARKET_CN_REFRESH_TASK = None


async def _drain_refresh():
    """Await the background refresh task, if one was triggered."""
    t = app._MARKET_CN_REFRESH_TASK
    if t is not None:
        await asyncio.gather(t, return_exceptions=True)


async def _cancel_refresh():
    """Cancel a still-pending background refresh (a test that only checks
    the fast request path must not let the task outlive its mock)."""
    t = app._MARKET_CN_REFRESH_TASK
    if t is not None and not t.done():
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    app._MARKET_CN_REFRESH_TASK = None


def _kline_multi(amount_yuan, days):
    """Canned kline payload for several days (f51 date / f57 amount)."""
    return json.dumps({"data": {"klines": [
        f"{d},{amount_yuan}" for d in days]}})


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _reset_cache()

    async def asyncTearDown(self):
        await _cancel_refresh()
        with app.db() as conn:
            conn.execute("DELETE FROM market_cn_turnover WHERE date > '2026-12-01'")
            conn.execute("DELETE FROM market_cn_forecasts")
        _reset_cache()

    async def test_push2his_down_push2_ok_advances(self):
        """push2his fails on both attempts, push2 answers: series advances."""
        calls = {"his": 0, "push2": 0}

        async def _get(url, **kw):
            if "push2his.eastmoney.com" in url:
                calls["his"] += 1
                raise httpx.ReadTimeout("timeout")
            if "push2.eastmoney.com" in url:
                calls["push2"] += 1
                if "1.000001" in url:
                    return FakeResp(_kline_multi(900000000000,
                                                 ["2026-12-02", "2026-12-03", "2026-12-04"]))
                return FakeResp(_kline_multi(800000000000,
                                             ["2026-12-02", "2026-12-03", "2026-12-04"]))
            raise AssertionError(f"unexpected url {url}")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            data = await app.market_cn(session="t1")
            # the request answers fast from the DB: no live fetch yet
            self.assertEqual(calls, {"his": 0, "push2": 0})
            self.assertEqual(data["as_of"], "2026-12-01")
            self.assertTrue(data["stale"])
            await _drain_refresh()
            data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-04")
        self.assertEqual(data["latest"], 17000.0)
        # push2his retried once (2 calls per leg), then push2 took over
        self.assertEqual(calls["his"], 4)
        self.assertEqual(calls["push2"], 2)

    async def test_push2his_ok_push2_never_called(self):
        """push2his answers on the first try: push2 is not touched."""
        calls = {"his": 0, "push2": 0}

        async def _get(url, **kw):
            if "push2his.eastmoney.com" in url:
                calls["his"] += 1
                if "1.000001" in url:
                    return FakeResp(_kline_multi(900000000000, ["2026-12-02"]))
                return FakeResp(_kline_multi(800000000000, ["2026-12-02"]))
            calls["push2"] += 1
            raise AssertionError("push2 must not be called")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            data = await app.market_cn(session="t1")
            self.assertEqual(calls, {"his": 0, "push2": 0})
            self.assertEqual(data["as_of"], "2026-12-01")
            await _drain_refresh()
            data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-02")
        self.assertEqual(calls["his"], 2)
        self.assertEqual(calls["push2"], 0)

    async def test_retry_within_host(self):
        """push2his fails once per leg then answers: the retry saves it."""
        calls = {"his": 0}
        seen = set()

        async def _get(url, **kw):
            if "push2his.eastmoney.com" in url:
                calls["his"] += 1
                key = "1.000001" if "1.000001" in url else "0.399106"
                if key not in seen:
                    seen.add(key)
                    raise httpx.ReadTimeout("timeout")
                amt = 900000000000 if key == "1.000001" else 800000000000
                return FakeResp(_kline_multi(amt, ["2026-12-02"]))
            raise AssertionError(f"unexpected url {url}")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            data = await app.market_cn(session="t1")
            self.assertEqual(calls["his"], 0)
            self.assertEqual(data["as_of"], "2026-12-01")
            await _drain_refresh()
            data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-02")
        self.assertEqual(calls["his"], 4)

    async def test_both_hosts_down_fast_return_and_stale(self):
        """502/timeout on both hosts: the request still answers fast from
        the DB with stale=True, and the background attempt leaves the
        series untouched."""
        calls = {"n": 0}

        async def _get(url, **kw):
            calls["n"] += 1
            raise httpx.ReadTimeout("timeout")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            data = await app.market_cn(session="t1")
            self.assertEqual(calls["n"], 0)
            self.assertEqual(data["as_of"], "2026-12-01")
            self.assertTrue(data["stale"])
            await _drain_refresh()
        # background attempt tried both hosts x both legs (2 x 2 x 2)
        self.assertEqual(calls["n"], 8)
        dates, _ = app._market_cn_load_series()
        self.assertEqual(len(dates), 524)

    async def test_one_leg_down_no_incomplete_date(self):
        """SH answers but SZ is down on both hosts: no partial date appended."""
        async def _get(url, **kw):
            if "0.399106" in url:
                raise httpx.ReadTimeout("timeout")
            if "1.000001" in url:
                return FakeResp(_kline_multi(900000000000, ["2026-12-02"]))
            raise AssertionError(f"unexpected url {url}")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            data = await app.market_cn(session="t1")
            self.assertEqual(data["as_of"], "2026-12-01")
            self.assertTrue(data["stale"])
            await _drain_refresh()
        dates, _ = app._market_cn_load_series()
        self.assertEqual(len(dates), 524)

    async def test_cache_hit_recomputes_stale(self):
        """A cached payload ending 2026-12-01 reads stale on the next hit."""
        async def _down(url, **kw):
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)):
            first = await app.market_cn(session="t1")
        self.assertTrue(first["stale"])
        calls = 0

        async def _count(url, **kw):
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("down")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_count)):
            second = await app.market_cn(session="t1")
        self.assertEqual(calls, 0)
        self.assertTrue(second["stale"])
        self.assertEqual(second["as_of"], "2026-12-01")


class RefreshOnceTests(unittest.IsolatedAsyncioTestCase):
    """_market_cn_refresh_once: the background attempt primitive."""

    async def asyncSetUp(self):
        _reset_cache()

    async def asyncTearDown(self):
        await _cancel_refresh()
        with app.db() as conn:
            conn.execute("DELETE FROM market_cn_turnover WHERE date > '2026-12-01'")
            conn.execute("DELETE FROM market_cn_forecasts")
        _reset_cache()

    async def test_refresh_once_advances_and_recomputes_cache(self):
        """One good attempt appends the missing days and the cached
        payload is fresh on the next open (no request involved)."""
        async def _get(url, **kw):
            if "1.000001" in url:
                return FakeResp(_kline_multi(900000000000,
                                             ["2026-12-02", "2026-12-03", "2026-12-04"]))
            return FakeResp(_kline_multi(800000000000,
                                         ["2026-12-02", "2026-12-03", "2026-12-04"]))

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            with frozen_time(cn(2026, 12, 4, 16, 0)):
                ok = await app._market_cn_refresh_once()
        self.assertTrue(ok)
        data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-04")
        self.assertEqual(data["latest"], 17000.0)

    async def test_refresh_once_false_when_down(self):
        """Both hosts down: refresh_once reports False, series untouched."""
        async def _get(url, **kw):
            raise httpx.ReadTimeout("timeout")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)):
            with frozen_time(cn(2026, 12, 4, 16, 0)):
                ok = await app._market_cn_refresh_once()
        self.assertFalse(ok)
        dates, _ = app._market_cn_load_series()
        self.assertEqual(len(dates), 524)


class ExpectedAsofTests(unittest.TestCase):
    def test_after_close_today(self):
        self.assertEqual(app._cn_expected_asof(cn(2026, 12, 4, 15, 30)), "2026-12-04")

    def test_before_close_previous_day(self):
        self.assertEqual(app._cn_expected_asof(cn(2026, 12, 4, 14, 59)), "2026-12-03")

    def test_weekend_friday(self):
        self.assertEqual(app._cn_expected_asof(cn(2026, 12, 5, 16, 0)), "2026-12-04")
        self.assertEqual(app._cn_expected_asof(cn(2026, 12, 6, 10, 0)), "2026-12-04")
        self.assertEqual(app._cn_expected_asof(cn(2026, 12, 7, 10, 0)), "2026-12-04")

    def test_stale_boundary(self):
        self.assertFalse(app._market_cn_is_stale(app._cn_expected_asof()))
        self.assertTrue(app._market_cn_is_stale("2020-01-02"))


if __name__ == "__main__":
    unittest.main()
