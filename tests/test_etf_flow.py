"""宽基资金 etf-flow data layer (decision layer phase 1, 2026-12-12).

Covers: A′/D state boundaries, F5/percentile recompute on synthetic
data, incomplete-day no-numbers rule, split （折算） correction, seed
import idempotence + the 2026-12-07..12-11 anchor values, exchange
payload parsers, same-progress baseline gating, and the
/api/market/etf-flow payload shape. All DB writes go to a temp file;
upstream fetches are stubbed (offline).
"""
import asyncio
import io
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests._common import app, cn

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


def _reset():
    with app.db() as conn:
        for t in ("etf_flow_daily", "etf_flow_index", "etf_flow_agg",
                  "etf_flow_minute"):
            conn.execute(f"DELETE FROM {t}")
    app._ETF_FLOW_SP_CACHE.update(at=0.0, today=None, cum=None)


def _weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _insert_day(conn, day, shares_by_code, nav=1.0, skip=()):
    for code in app.ETF_FLOW_CODES:
        if code in skip:
            continue
        conn.execute(
            "INSERT INTO etf_flow_daily(date, code, shares, nav, name)"
            " VALUES(?,?,?,?,?)",
            (day, code, shares_by_code.get(code, 1e9), nav, code))


class TestStateBoundaries(unittest.TestCase):
    def test_a_prime_exact_thresholds(self):
        self.assertEqual(app._etf_flow_state(90, -0.03, 0.0), "a_prime")

    def test_pct_below_90_never_fires(self):
        self.assertEqual(app._etf_flow_state(89.9, -0.05, 0.10), "none")

    def test_d_warn_exact_thresholds(self):
        self.assertEqual(app._etf_flow_state(90, 0.0, 0.08), "d_warn")

    def test_a_prime_wins_over_d(self):
        self.assertEqual(app._etf_flow_state(95, -0.04, 0.09), "a_prime")

    def test_missing_legs(self):
        self.assertEqual(app._etf_flow_state(None, -0.05, 0.10), "none")
        self.assertEqual(app._etf_flow_state(90, None, 0.09), "d_warn")
        self.assertEqual(app._etf_flow_state(90, -0.01, 0.01), "none")


class TestRecomputeSynthetic(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_flow_f5_pct_and_a_prime(self):
        days = _weekdays(date(2025, 1, 6), 260)
        with app.db() as conn:
            for i, d in enumerate(days):
                # 510300 gains 1e6 shares/day at nav 1.0 -> flow 1e6/day,
                # plus a one-off +50e6-share jump inside the last window
                # so the final F5 is the series maximum (percentile 100)
                extra = 50e6 if i >= 255 else 0
                _insert_day(conn, d.isoformat(),
                            {"510300": 1e9 + i * 1e6 + extra})
                close = 100.0 if i < 255 else 96.0
                conn.execute(
                    "INSERT INTO etf_flow_index(date, hs300_close)"
                    " VALUES(?,?)", (d.isoformat(), close))
            app._etf_flow_recompute(conn)
            last = conn.execute(
                "SELECT * FROM etf_flow_agg ORDER BY date DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(last["complete"], 1)
        self.assertAlmostEqual(last["net_flow"], 1e6)
        self.assertEqual(last["top_code"], "510300")
        # F5 = (50e6 jump + 5 x 1e6) / aum at window start-1;
        # series maximum -> percentile 100; hs300 5d = -4% -> A′.
        self.assertAlmostEqual(last["f5"], 55e6 / (2e10 + 254e6), places=9)
        self.assertAlmostEqual(last["f5_pct"], 98.4)  # 4 jump-windows above
        self.assertAlmostEqual(last["hs300_5d"], -0.04)
        self.assertEqual(last["state"], "a_prime")

    def test_incomplete_day_produces_no_numbers(self):
        days = _weekdays(date(2026, 1, 5), 8)
        with app.db() as conn:
            for i, d in enumerate(days):
                skip = ("159915",) if i == 6 else ()
                _insert_day(conn, d.isoformat(),
                            {"510300": 1e9 + i * 1e6}, skip=skip)
                conn.execute(
                    "INSERT INTO etf_flow_index(date, hs300_close)"
                    " VALUES(?,100)", (d.isoformat(),))
            app._etf_flow_recompute(conn)
            rows = {r["date"]: r for r in conn.execute(
                "SELECT * FROM etf_flow_agg")}
        bad = rows[days[6].isoformat()]
        self.assertEqual((bad["coverage"], bad["complete"]), (19, 0))
        self.assertIsNone(bad["net_flow"])
        self.assertIsNone(bad["f5"])
        self.assertIsNone(bad["state"])
        # Next day is 20/20 but its flow needs the incomplete prev day.
        nxt = rows[days[7].isoformat()]
        self.assertEqual((nxt["coverage"], nxt["complete"]), (20, 0))
        self.assertIsNone(nxt["net_flow"])

    def test_split_correction_zero_flow(self):
        days = _weekdays(date(2026, 2, 2), 3)
        with app.db() as conn:
            _insert_day(conn, days[0].isoformat(), {"510300": 2e9})
            _insert_day(conn, days[1].isoformat(), {"510300": 2e9})
            # 2:1 split on day 3: shares halve, NAV doubles, no flow.
            for code in app.ETF_FLOW_CODES:
                shares = 1e9 if code == "510300" else 1e9
                nav = 2.0 if code == "510300" else 1.0
                conn.execute(
                    "INSERT INTO etf_flow_daily(date, code, shares, nav, name)"
                    " VALUES(?,?,?,?,?)",
                    (days[2].isoformat(), code, shares, nav, code))
            app._etf_flow_recompute(conn)
            last = conn.execute(
                "SELECT * FROM etf_flow_agg ORDER BY date DESC LIMIT 1"
            ).fetchone()
        self.assertAlmostEqual(last["net_flow"], 0.0, places=6)


class TestSeedAnchors(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_seed_import_idempotent_and_anchors(self):
        with app.db() as conn:
            app._etf_flow_import_seed(conn)
            n1 = conn.execute(
                "SELECT COUNT(*) AS n FROM etf_flow_daily").fetchone()["n"]
            app._etf_flow_import_seed(conn)
            n2 = conn.execute(
                "SELECT COUNT(*) AS n FROM etf_flow_daily").fetchone()["n"]
            app._etf_flow_recompute(conn)
            agg = {r["date"]: r for r in conn.execute(
                "SELECT * FROM etf_flow_agg")}
        self.assertEqual(n1, n2)
        self.assertEqual(n1, 977 * 20)
        anchors = {  # date: (net_flow 亿， f5 %, f5_pct)
            "2026-12-07": (120.51, 3.00, 79.2),
            "2026-12-08": (35.34, 3.12, 79.2),
            "2026-12-09": (-23.27, 3.02, 78.8),
            "2026-12-10": (29.56, 3.08, 78.8),
            "2026-12-11": (179.87, 2.76, 77.2),
        }
        for d, (flow_yi, f5_pct, pct) in anchors.items():
            row = agg[d]
            self.assertEqual(row["complete"], 1, d)
            self.assertAlmostEqual(row["net_flow"] / 1e8, flow_yi, places=2)
            self.assertAlmostEqual(row["f5"] * 100, f5_pct, places=2)
            self.assertAlmostEqual(row["f5_pct"], pct, places=1)
            self.assertEqual(row["state"], "none", d)
        self.assertEqual(agg["2026-12-11"]["top_code"], "560010")


class TestParsers(unittest.TestCase):
    def test_parse_sse(self):
        payload = {"result": [
            {"SEC_CODE": "510300", "SEC_NAME": "300ETF",
             "TOT_VOL": "5977578.77"},
            {"SEC_CODE": "510010", "SEC_NAME": "治理ETF",
             "TOT_VOL": "12652.44"}]}
        got = app._etf_flow_parse_sse(payload)
        self.assertEqual(list(got), ["510300"])  # non-basket filtered
        self.assertAlmostEqual(got["510300"][0], 59775787700.0, delta=1.0)
        self.assertEqual(app._etf_flow_parse_sse({"result": []}), {})

    def test_parse_szse_xlsx(self):
        rows = [("日期", "基金代码", "基金简称", "基金规模(份)"),
                ("2026-12-11", "159915  ", "创业板ETF易方达", "123456789.00"),
                ("2026-12-11", "158000  ", "港股通金融ETF鹏华", "21925835.00")]
        sheet = ('<?xml version="1.0" encoding="UTF-8"?>'
                 '<worksheet xmlns="http://schemas.openxmlformats.org/'
                 'spreadsheetml/2006/main"><sheetData>'
                 + "".join(
                     "<row>" + "".join(
                         f'<c t="inlineStr"><is><t>{c}</t></is></c>'
                         for c in r) + "</row>" for r in rows)
                 + "</sheetData></worksheet>")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("xl/worksheets/sheet1.xml", sheet)
        got = app._etf_flow_parse_szse_xlsx(buf.getvalue())
        self.assertEqual(got["2026-12-11"]["159915"][0], 123456789.0)
        self.assertNotIn("158000", got["2026-12-11"])

    def test_parse_sina_kline(self):
        text = ('var _x=([{"day":"2026-12-11 15:00:00","close":"4.067",'
                '"amount":"66187320.7507"}]);')
        bars = app._etf_flow_parse_sina_kline(text)
        self.assertEqual(len(bars), 1)
        self.assertEqual(app._etf_flow_parse_sina_kline("var _x=(null);"), [])


def _seed_minute_days(conn, days, cum1430=8e9, cum1500=1e10):
    for d in days:
        conn.execute(
            "INSERT INTO etf_flow_minute(date, bucket, cum_amount)"
            " VALUES(?, '14:30', ?)", (d, cum1430))
        conn.execute(
            "INSERT INTO etf_flow_minute(date, bucket, cum_amount)"
            " VALUES(?, '15:00', ?)", (d, cum1500))


class TestSameProgress(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_baseline_short_returns_null_with_days(self):
        days = [d.isoformat() for d in _weekdays(date(2026, 11, 16), 10)]
        with app.db() as conn:
            _seed_minute_days(conn, days)
        with patch.object(app, "_etf_flow_fetch_minutes",
                          AsyncMock(side_effect=RuntimeError("offline"))):
            got = asyncio.run(app._etf_flow_same_progress(
                now=cn(2026, 12, 12, 10, 0)))  # Saturday
        self.assertIsNone(got["ratio"])
        self.assertEqual(got["baseline_days"], 9)  # latest day is target

    def test_baseline_full_gives_ratio(self):
        days = [d.isoformat() for d in _weekdays(date(2026, 11, 2), 21)]
        with app.db() as conn:
            _seed_minute_days(conn, days)
            # target day (last) runs 20% hotter than baseline
            conn.execute(
                "UPDATE etf_flow_minute SET cum_amount=1.2e10"
                " WHERE date=? AND bucket='15:00'", (days[-1],))
        with patch.object(app, "_etf_flow_fetch_minutes",
                          AsyncMock(side_effect=RuntimeError("offline"))):
            got = asyncio.run(app._etf_flow_same_progress(
                now=cn(2026, 12, 12, 10, 0)))
        self.assertEqual(got["baseline_days"], 20)
        self.assertEqual(got["bucket"], "15:00")
        self.assertAlmostEqual(got["ratio"], 1.2)


class TestApiShape(unittest.TestCase):
    def setUp(self):
        _reset()
        with app.db() as conn:
            app._etf_flow_import_seed(conn)
            days = [r["date"] for r in conn.execute(
                "SELECT DISTINCT date FROM etf_flow_daily"
                " ORDER BY date DESC LIMIT 21")]
            _seed_minute_days(conn, sorted(days))
            app._etf_flow_recompute(conn)
        self.client = TestClient(app.app)

    def test_payload(self):
        with patch.object(app, "_etf_flow_fetch_minutes",
                          AsyncMock(side_effect=RuntimeError("offline"))):
            resp = self.client.get("/api/market/etf-flow",
                                   cookies={"session": "t1"})
        self.assertEqual(resp.status_code, 200)
        d = resp.json()
        self.assertEqual(d["date"], "2026-12-11")
        self.assertEqual((d["coverage"], d["complete"]), (20, True))
        self.assertIsNone(d["pending_date"])
        self.assertAlmostEqual(d["net_flow"] / 1e8, 179.87, places=2)
        self.assertEqual(d["top"]["code"], "560010")
        self.assertAlmostEqual(d["flow_5d"] / 1e8, 342.01, places=2)
        self.assertAlmostEqual(d["f5"] * 100, 2.76, places=2)
        self.assertAlmostEqual(d["f5_pct"], 77.2, places=1)
        self.assertAlmostEqual(d["hs300_close"], 3989.75, places=2)
        self.assertEqual(d["state"], "none")
        self.assertAlmostEqual(d["tail_ratio"], 0.2)
        self.assertEqual(len(d["series30"]), 30)
        self.assertEqual(d["series30"][-1]["date"], "2026-12-11")
        self.assertEqual(d["same_progress"]["baseline_days"], 20)

    def test_pending_partial_day_not_padded(self):
        with app.db() as conn:
            _insert_day(conn, "2026-12-14", {},
                        skip=tuple(c for c in app.ETF_FLOW_CODES[5:]))
            app._etf_flow_recompute(conn)
        with patch.object(app, "_etf_flow_fetch_minutes",
                          AsyncMock(side_effect=RuntimeError("offline"))):
            d = self.client.get("/api/market/etf-flow",
                                cookies={"session": "t1"}).json()
        self.assertEqual(d["date"], "2026-12-11")  # headline unchanged
        self.assertEqual(d["pending_date"], "2026-12-14")
        self.assertEqual(d["pending_coverage"], 5)

    def test_unauthenticated_401(self):
        resp = self.client.get("/api/market/etf-flow")
        self.assertEqual(resp.status_code, 401)


if __name__ == "__main__":
    unittest.main()
