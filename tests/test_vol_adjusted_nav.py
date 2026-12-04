"""Volatility board: dividend-reinvested (复权) returns.

008163 南方标普红利低波50ETF联接A paid 12 monthly dividends in the
year to 2026-12-02 (0.088/share). The volatility board used to divide
raw unit NAVs (DWJZ): its 1y return read -0.50% and its 1y vol was
inflated by the 12 ex-dividend NAV drops. The board now uses the same
reinvested series as the detail-page performance chart
(_adjusted_nav_series): 1y +8.02%, vol 11.94.

Fixture: tests/fixtures/nav_008163_1y.json — the fund's real 243 NAV
days from Eastmoney lsjz (DWJZ + FHFCZ per-share dividend), saved
2026-12-03. The old path is fed a synthetic Data_netWorthTrend built
from the same DWJZs; no live upstream is called.
"""
import json
import random
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests._common import app

FIX = Path(__file__).parent / "fixtures" / "nav_008163_1y.json"
CODE = "008163"


def _load_hist():
    rows = json.loads(FIX.read_text())
    # newest-first 4-tuples, as fetch_nav_history_detail returns them
    return [(r["date"], r["nav"], 0.0, r["div"]) for r in reversed(rows)]


def _pingzhong_text(hist):
    """Synthetic Data_netWorthTrend from DWJZ history, as pingzhongdata
    serves it: y = DWJZ, equityReturn = DWJZ daily change in %. The
    first point's return (vs the pre-trend day) is not in the fixture,
    so it is 0.0; it only enters the 1y window, where one ~0 point
    among 243 moves vol by <0.01 (checked: old 1y vol 12.22 at 2dp,
    4dp and full precision alike)."""
    rows = list(reversed(hist))  # oldest -> newest
    pts = []
    for i, (date, nav, _c, _dv) in enumerate(rows):
        er = 0.0 if i == 0 else (nav / rows[i - 1][1] - 1) * 100
        pts.append({"x": 0, "y": nav, "equityReturn": er})
    return "Data_netWorthTrend = " + json.dumps(pts) + ";"


def _synthetic_hist(days, div_day=None, seed=7):
    """Smooth random-walk climber, newest-first 4-tuples. div_day is
    the (oldest-first) index of a single 0.05/share dividend, or None."""
    random.seed(seed)
    nav = 1.0
    rows = []
    for i in range(days):
        nav *= 1 + random.uniform(-0.004, 0.005)
        rows.append(((date(2026, 1, 1) + timedelta(days=i)).isoformat(),
                     round(nav, 4), 0.0, 0.05 if i == div_day else 0.0))
    return list(reversed(rows))


class VolAdjustedTests(unittest.TestCase):
    def test_008163_1y_before_after(self):
        hist = _load_hist()
        old = app._parse_vol_windows(_pingzhong_text(hist))
        new = app._vol_windows_from_hist(hist)
        # DWJZ 1y return is the old (wrong) number; reinvested matches
        # 南方基金 App / rankhandler: +8.02%.
        self.assertAlmostEqual(old["1y"]["ret"], -0.50, places=2)
        self.assertAlmostEqual(new["1y"]["ret"], 8.02, delta=0.05)
        # The 12 ex-dividend drops inflated the old vol; the reinvested
        # series removes them, so vol falls and the ratio flips positive.
        self.assertAlmostEqual(old["1y"]["vol"], 12.22, delta=0.05)
        self.assertAlmostEqual(new["1y"]["vol"], 11.94, delta=0.05)
        self.assertLess(new["1y"]["vol"], old["1y"]["vol"])
        self.assertAlmostEqual(old["1y"]["ratio"], -0.04, places=2)
        self.assertAlmostEqual(new["1y"]["ratio"], 0.67, delta=0.05)

    def test_008163_all_windows_ret_up(self):
        # Every window's return rises: dividends only add to the
        # reinvested series (1m 2.58->3.05, 3m 6.25->7.55, 6m 7.24->9.41).
        hist = _load_hist()
        old = app._parse_vol_windows(_pingzhong_text(hist))
        new = app._vol_windows_from_hist(hist)
        for label in ("1m", "3m", "6m", "1y"):
            self.assertIn(label, new)
            self.assertGreater(new[label]["ret"], old[label]["ret"])
        self.assertAlmostEqual(new["1m"]["ret"], 3.05, delta=0.05)
        self.assertAlmostEqual(new["3m"]["ret"], 7.55, delta=0.05)
        self.assertAlmostEqual(new["6m"]["ret"], 9.41, delta=0.05)

    def test_no_dividend_fund_unchanged(self):
        # 261 days, no dividends: adjusted == DWJZ, so every window is
        # bit-identical to the old pingzhongdata path (the first trend
        # point's 0.0 return is excluded from all windows: 1y takes
        # the last 250 of 261 returns).
        hist = _synthetic_hist(261)
        old = app._parse_vol_windows(_pingzhong_text(hist))
        new = app._vol_windows_from_hist(hist)
        self.assertEqual(set(new), set(old))
        for label in old:
            self.assertEqual(new[label], old[label], label)

    def test_dividend_outside_window_excluded(self):
        # One dividend inside the 1y window but before the 1m window
        # starts: the 1m return must equal the DWJZ return (the
        # dividend is not in the window), while the 1y return includes
        # it. Guards against LJJZ-style leakage of pre-window dividends
        # into the window.
        hist = _synthetic_hist(260, div_day=50)
        old = app._parse_vol_windows(_pingzhong_text(hist))
        new = app._vol_windows_from_hist(hist)
        self.assertAlmostEqual(new["1m"]["ret"], old["1m"]["ret"], places=2)
        self.assertGreater(new["1y"]["ret"], old["1y"]["ret"] + 4.0)

    def test_short_history_returns_none(self):
        hist = [("2026-12-02", 1.10, 0.5, 0.0),
                ("2026-12-01", 1.08, 0.4, 0.0),
                ("2026-11-30", 1.05, 0.3, 0.0)]
        self.assertIsNone(app._vol_windows_from_hist(hist))
        self.assertIsNone(app._parse_vol_windows("no trend here"))


class FetchVolWindowsTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefers_hist_path(self):
        hist = _load_hist()
        with (patch.object(app, "fetch_nav_history_detail",
                           AsyncMock(return_value=hist)) as mock_hist,
              patch.object(app, "fetch_pingzhong_text",
                           AsyncMock(return_value="")) as mock_pz):
            w = await app.fetch_vol_windows(CODE)
        mock_hist.assert_called_once_with(CODE, 300)
        mock_pz.assert_not_called()
        self.assertAlmostEqual(w["1y"]["ret"], 8.02, delta=0.05)
        self.assertAlmostEqual(w["1y"]["vol"], 11.94, delta=0.05)
        self.assertIs(w["1y"]["adjusted"], True)

    async def test_falls_back_to_pingzhong(self):
        hist = _load_hist()
        text = _pingzhong_text(hist)
        with (patch.object(app, "fetch_nav_history_detail",
                           AsyncMock(return_value=[])),
              patch.object(app, "fetch_pingzhong_text",
                           AsyncMock(return_value=text))):
            w = await app.fetch_vol_windows(CODE)
        self.assertAlmostEqual(w["1y"]["ret"], -0.50, places=2)
        self.assertAlmostEqual(w["1y"]["vol"], 12.22, delta=0.05)
        self.assertIs(w["1y"]["adjusted"], False)

    async def test_hist_without_window_falls_back(self):
        # 3 days of history yield no window; pingzhong fills in.
        hist = _load_hist()
        text = _pingzhong_text(hist)
        with (patch.object(app, "fetch_nav_history_detail",
                           AsyncMock(return_value=hist[:3])),
              patch.object(app, "fetch_pingzhong_text",
                           AsyncMock(return_value=text))):
            w = await app.fetch_vol_windows(CODE)
        self.assertAlmostEqual(w["1y"]["ret"], -0.50, places=2)
        self.assertIs(w["1y"]["adjusted"], False)


class Vol2BoardAdjustedTests(unittest.IsolatedAsyncioTestCase):
    async def test_board_passes_adjusted_flag(self):
        # Fallback rows must reach the API with adjusted=False so the
        # frontend can tag them 未含分红; reinvested rows carry True.
        payload = {
            "updated_at": "2026-12-04T10:00:00+08:00", "cat": "all",
            "total": 2, "pool_size": 2,
            "items": [
                {"code": "008163", "name": "南方标普红利低波50ETF联接A",
                 "w": {"1y": {"ret": -0.50, "vol": 12.22, "ratio": -0.04,
                              "points": 243}},
                 "y1": -0.5, "periods_hit": ["1y"], "adjusted": False},
                {"code": "000001", "name": "无分红基金",
                 "w": {"1y": {"ret": 8.02, "vol": 11.94, "ratio": 0.67,
                              "points": 243}},
                 "y1": 8.0, "periods_hit": ["1y"], "adjusted": True},
            ],
        }
        with patch.object(app, "_board_payload",
                          AsyncMock(return_value=(payload, False))):
            data = await app._vol2_board("all", "1y", "vol", reverse=False)
        by_code = {r["code"]: r for r in data["items"]}
        self.assertIs(by_code["008163"]["adjusted"], False)
        self.assertIs(by_code["000001"]["adjusted"], True)
        # numbers untouched by the flag plumbing
        self.assertAlmostEqual(by_code["008163"]["ret"], -0.50, places=2)
        self.assertAlmostEqual(by_code["008163"]["vol"], 12.22, delta=0.05)

    async def test_board_defaults_adjusted_true(self):
        # Pre-change cached payloads have no flag: render untagged.
        payload = {
            "updated_at": "2026-12-04T10:00:00+08:00", "cat": "all",
            "total": 1, "pool_size": 1,
            "items": [
                {"code": "000001", "name": "无分红基金",
                 "w": {"1y": {"ret": 5.0, "vol": 10.0, "ratio": 0.5,
                              "points": 200}},
                 "y1": 5.0, "periods_hit": ["1y"]},
            ],
        }
        with patch.object(app, "_board_payload",
                          AsyncMock(return_value=(payload, False))):
            data = await app._vol2_board("all", "1y", "vol", reverse=False)
        self.assertIs(data["items"][0]["adjusted"], True)


if __name__ == "__main__":
    unittest.main()
