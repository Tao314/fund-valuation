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
import os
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
    # 本文件测 push2his->push2 双主机兜底逻辑（非静默期行为）；
    # 2026-12-18 起 push2 系默认静默 7 天，静默本身见
    # test_upstream_registry，这里显式关闭静默测兜底链。
    os.environ["FUND_UPSTREAM_SILENCE_OFF"] = "1"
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
    os.environ.pop("FUND_UPSTREAM_SILENCE_OFF", None)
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
        # Offline by default: the Baostock/Sina fallbacks must never hit
        # the real network in tests that only exercise the EM path.
        self._bs_patch = patch.object(
            app, "_fetch_baostock_amount", AsyncMock(return_value={}))
        self._bs_patch.start()
        self._sina_patch = patch.object(
            app, "_fetch_sina_today_amount", AsyncMock(return_value={}))
        self._sina_patch.start()

    async def asyncTearDown(self):
        await _cancel_refresh()
        self._bs_patch.stop()
        self._sina_patch.stop()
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
        # Offline by default: the Baostock/Sina fallbacks must never hit
        # the real network in tests that only exercise the EM path.
        self._bs_patch = patch.object(
            app, "_fetch_baostock_amount", AsyncMock(return_value={}))
        self._bs_patch.start()
        self._sina_patch = patch.object(
            app, "_fetch_sina_today_amount", AsyncMock(return_value={}))
        self._sina_patch.start()

    async def asyncTearDown(self):
        await _cancel_refresh()
        self._bs_patch.stop()
        self._sina_patch.stop()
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


# Real Baostock amounts verified live on 2026-12-04: 12-01 legs sum to
# the seed's 18995.6; 12-02 SH 835437352073.20 yuan matches the earlier
# push2his capture digit for digit. Sina amounts are the real 12-04
# close values (93416027 / 108910041 万元).
BS_SH = {"2026-12-01": 8872.962630005, "2026-12-02": 8354.373520732,
         "2026-12-03": 7287.199190266}
BS_SZ = {"2026-12-01": 10122.6842761619, "2026-12-02": 9828.3823051967,
         "2026-12-03": 8995.5038952569}
SINA_TODAY = {"1.000001": 9341.6027, "0.399106": 10891.0041}


async def _bs_side_effect(code, beg, end):
    return {"sh.000001": dict(BS_SH), "sz.399106": dict(BS_SZ)}[code]


class BaostockFallbackTests(unittest.IsolatedAsyncioTestCase):
    """Eastmoney down: Baostock backfills history, Sina fills today."""

    async def asyncSetUp(self):
        _reset_cache()
        self._bs_patch = patch.object(
            app, "_fetch_baostock_amount", AsyncMock(return_value={}))
        self._bs_patch.start()
        self._sina_patch = patch.object(
            app, "_fetch_sina_today_amount", AsyncMock(return_value={}))
        self._sina_patch.start()

    async def asyncTearDown(self):
        await _cancel_refresh()
        self._bs_patch.stop()
        self._sina_patch.stop()
        with app.db() as conn:
            conn.execute("DELETE FROM market_cn_turnover WHERE date > '2026-12-01'")
            conn.execute("DELETE FROM market_cn_forecasts")
        _reset_cache()

    async def test_em_down_baostock_advances_to_1203(self):
        """Both EM hosts down, Baostock answers 12-02/12-03, Sina empty:
        the series advances to 12-03 (Baostock has no 12-04 yet)."""
        async def _down(url, **kw):
            raise httpx.ReadTimeout("timeout")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)), \
             patch.object(app, "_fetch_baostock_amount",
                          AsyncMock(side_effect=_bs_side_effect)), \
             frozen_time(cn(2026, 12, 4, 16, 0)):
            data = await app.market_cn(session="t1")
            self.assertEqual(data["as_of"], "2026-12-01")
            self.assertTrue(data["stale"])
            await _drain_refresh()
            data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-03")
        self.assertEqual(data["latest"], 16282.7)
        self.assertTrue(data["stale"])  # 12-04 still missing
        dates, values = app._market_cn_load_series()
        self.assertEqual(values[dates.index("2026-12-02")], 18182.8)

    async def test_baostock_no_today_sina_fills_it(self):
        """Baostock stops at 12-03, Sina answers today: series to 12-04."""
        async def _down(url, **kw):
            raise httpx.ReadTimeout("timeout")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)), \
             patch.object(app, "_fetch_baostock_amount",
                          AsyncMock(side_effect=_bs_side_effect)), \
             patch.object(app, "_fetch_sina_today_amount",
                          AsyncMock(return_value=dict(SINA_TODAY))), \
             frozen_time(cn(2026, 12, 4, 16, 0)):
            await app.market_cn(session="t1")
            await _drain_refresh()
            data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-04")
        self.assertEqual(data["latest"], 20232.6)
        self.assertFalse(data["stale"])

    async def test_all_three_down_series_unchanged(self):
        """EM + Baostock + Sina all down: series untouched, stale=True."""
        async def _down(url, **kw):
            raise httpx.ReadTimeout("timeout")

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)), \
             frozen_time(cn(2026, 12, 4, 16, 0)):
            data = await app.market_cn(session="t1")
            self.assertEqual(data["as_of"], "2026-12-01")
            self.assertTrue(data["stale"])
            await _drain_refresh()
        dates, _ = app._market_cn_load_series()
        self.assertEqual(len(dates), 524)

    async def test_baostock_amounts_match_seed_caliber(self):
        """Truncate the series to 2026-11-27 (last trading day before the
        11-28 weekend), then let Baostock refill: its 12-01 legs must sum
        to the seed's 18995.6 — same caliber."""
        # Load once first: a fresh temp DB seeds on first load, so the
        # DELETE must run after the seed is in place, not before it.
        app._market_cn_load_series()
        with app.db() as conn:
            conn.execute("DELETE FROM market_cn_turnover WHERE date > '2026-11-27'")
        try:
            dates, values = app._market_cn_load_series()
            self.assertEqual(dates[-1], "2026-11-27")

            async def _down(url, **kw):
                raise httpx.ReadTimeout("timeout")

            with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)), \
                 patch.object(app, "_fetch_baostock_amount",
                              AsyncMock(side_effect=_bs_side_effect)), \
                 patch.object(app, "_fetch_sina_today_amount",
                              AsyncMock(return_value={})), \
                 frozen_time(cn(2026, 12, 4, 16, 0)):
                dates, values = await app._market_cn_refresh_series(dates, values)
            self.assertEqual(dates[-1], "2026-12-03")
            self.assertEqual(values[dates.index("2026-12-01")], 18995.6)
            self.assertEqual(values[dates.index("2026-12-02")], 18182.8)
            self.assertEqual(values[dates.index("2026-12-03")], 16282.7)
        finally:
            with app.db() as conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO market_cn_turnover(date, amount_yi)"
                    " VALUES(?,?)",
                    [(r["date"], float(r["amount_yi"])) for r in SEED
                     if r["date"] > "2026-11-28"])

    async def test_sina_not_called_before_close(self):
        """At 10:00 Baostock fills 12-02/12-03 but Sina must not be asked:
        a partial intraday amount must never be stored as the day's."""
        async def _down(url, **kw):
            raise httpx.ReadTimeout("timeout")

        sina = AsyncMock(return_value=dict(SINA_TODAY))
        with patch.object(app, "upstream_get", AsyncMock(side_effect=_down)), \
             patch.object(app, "_fetch_baostock_amount",
                          AsyncMock(side_effect=_bs_side_effect)), \
             patch.object(app, "_fetch_sina_today_amount", sina), \
             frozen_time(cn(2026, 12, 4, 10, 0)):
            await app.market_cn(session="t1")
            await _drain_refresh()
            data = await app.market_cn(session="t1")
        self.assertEqual(sina.await_count, 0)
        self.assertEqual(data["as_of"], "2026-12-03")

    async def test_per_leg_fill_em_sh_ok_sz_down(self):
        """EM SH answers 12-02, SZ down: Baostock fills only the SZ leg."""
        async def _get(url, **kw):
            if "0.399106" in url:
                raise httpx.ReadTimeout("timeout")
            if "1.000001" in url:
                return FakeResp(_kline_multi(900000000000, ["2026-12-02"]))
            raise AssertionError(f"unexpected url {url}")

        async def _bs(code, beg, end):
            if code == "sz.399106":
                return {"2026-12-02": 9828.3823051967,
                        "2026-12-03": 8995.5038952569}
            return {"2026-12-01": 8872.962630005,
                    "2026-12-03": 7287.199190266}

        with patch.object(app, "upstream_get", AsyncMock(side_effect=_get)), \
             patch.object(app, "_fetch_baostock_amount",
                          AsyncMock(side_effect=_bs)), \
             frozen_time(cn(2026, 12, 4, 16, 0)):
            await app.market_cn(session="t1")
            await _drain_refresh()
            data = await app.market_cn(session="t1")
        self.assertEqual(data["as_of"], "2026-12-03")
        dates, values = app._market_cn_load_series()
        # 12-02 mixes EM SH (9000.0) with Baostock SZ; 12-01 has no SZ
        # leg so its seed value is untouched.
        self.assertEqual(values[dates.index("2026-12-02")], 18828.4)
        self.assertEqual(values[dates.index("2026-12-01")], 18995.6)

    async def test_baostock_sync_parses_and_converts(self):
        """The sync parser: yuan -> 亿元, login failure -> {}."""
        import sys

        class _DF:
            def __init__(self, rows):
                self._rows = rows

            def to_dict(self, *a, **k):
                return self._rows

        class _Res:
            error_code = "0"

            def __init__(self, rows):
                self._rows = rows

            def get_data(self):
                return _DF(self._rows)

        class _FakeBS:
            def __init__(self, fail_login=False):
                self.fail_login = fail_login

            def login(self):
                class _R:
                    error_code = "1" if self.fail_login else "0"
                return _R()

            def logout(self):
                pass

            def query_history_k_data_plus(self, code, fields, start_date,
                                          end_date, frequency, adjustflag):
                rows = {"sh.000001": [
                    {"date": "2026-12-01", "amount": 887296263000.50}],
                    "sz.399106": [
                    {"date": "2026-12-01", "amount": 1012268427616.19}]}[code]
                return _Res(rows)

        with patch.dict(sys.modules, {"baostock": _FakeBS()}):
            out = await asyncio.to_thread(
                app._baostock_amount_sync, "sh.000001", "20261201", "20261201")
        self.assertEqual(out, {"2026-12-01": 8872.962630005})
        with patch.dict(sys.modules, {"baostock": _FakeBS(fail_login=True)}):
            out = await asyncio.to_thread(
                app._baostock_amount_sync, "sh.000001", "20261201", "20261201")
        self.assertEqual(out, {})

    async def test_concurrent_baostock_calls_serialized(self):
        """Two Baostock queries at once must not overlap: the library
        shares one socket and concurrent login/query corrupts it."""
        import sys
        import threading
        import time

        state = {"cur": 0, "max": 0, "lock": threading.Lock()}

        class _DF2:
            def to_dict(self, *a, **k):
                return [{"date": "2026-12-02", "amount": 100000000000.0}]

        class _Res2:
            error_code = "0"

            def get_data(self):
                return _DF2()

        class _FakeBS2:
            def login(self):
                class _R:
                    error_code = "0"
                return _R()

            def logout(self):
                pass

            def query_history_k_data_plus(self, *a, **k):
                with state["lock"]:
                    state["cur"] += 1
                    state["max"] = max(state["max"], state["cur"])
                time.sleep(0.05)
                with state["lock"]:
                    state["cur"] -= 1
                return _Res2()

        # asyncSetUp mocks _fetch_baostock_amount; stop that patch so
        # the real function (and the fake module) is exercised here.
        self._bs_patch.stop()
        try:
            with patch.dict(sys.modules, {"baostock": _FakeBS2()}):
                r = await asyncio.gather(
                    app._fetch_baostock_amount("sh.000001", "20261202", "20261202"),
                    app._fetch_baostock_amount("sz.399106", "20261202", "20261202"))
        finally:
            self._bs_patch.start()
        self.assertEqual(state["max"], 1)
        self.assertEqual(r, [{"2026-12-02": 1000.0}, {"2026-12-02": 1000.0}])


if __name__ == "__main__":
    unittest.main()
