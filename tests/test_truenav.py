"""TrueNAV core regression tests (1.3 half-blend included; stubbed, no network).

Every expected number below was hand-computed from the formulas in
app.py and cross-checked once against the live code before being pinned
here. If a value in app.py changes, these tests must fail — that is the
point: a silent drift in the estimate, the beta calibration or the
credibility tier must never reach main unnoticed.
"""
import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests._common import CN_TZ, app

# Fixed (est, actual) pairs used for the OLS beta pin.
PAIRS = [(1.0, 1.2), (2.0, 2.1), (-1.0, -0.8), (0.5, 0.6), (3.0, 2.9)]
# Hand-computed OLS for PAIRS: beta = 8.6/9.2, alpha = 1.2 - beta*1.1.
BETA = 8.6 / 9.2
ALPHA = 1.2 - BETA * 1.1


class TestLiveEstimate(unittest.TestCase):
    HOLDINGS = [
        {"weight": 40.0},
        {"weight": 30.0},
        {"weight": 20.0},
        {"weight": 10.0},
    ]
    SYMS = ["sh600000", "sz000001", "hk00700", "gb_NVDA"]
    QUOTES = {
        "sh600000": {"change_pct": 2.0},
        "sz000001": {"change_pct": -1.0},
        "hk00700": {"change_pct": 0.5},
        "gb_NVDA": {"change_pct": 4.0},
    }

    def test_full_coverage_weighted_sum(self):
        # (40*2 + 30*-1 + 20*0.5 + 10*4) / 100 = 1.0; residual 0
        # (stock_position 95 < coverage 100).
        est, coverage = app._live_est_pct(
            self.HOLDINGS, self.SYMS, self.QUOTES, 95.0
        )
        self.assertAlmostEqual(est, 1.0)
        self.assertAlmostEqual(coverage, 100.0)

    def test_residual_fill_moves_at_disclosed_average(self):
        # Top-3 only: coverage 90, residual 10 (position 100 - 90).
        # Disclosed weighted change = 60, avg = 60/90; est = 0.6 + 10*avg/100.
        est, coverage = app._live_est_pct(
            self.HOLDINGS[:3], self.SYMS[:3], self.QUOTES, 100.0
        )
        self.assertAlmostEqual(est, 2.0 / 3.0)
        self.assertAlmostEqual(coverage, 90.0)

    def test_missing_quote_is_not_renormalized(self):
        # Only sh600000 quoted: est = 40*2/100 = 0.8. Coverage still
        # counts the unquoted weight (100), so the estimate is a
        # partial-coverage number, never silently rescaled to 100%.
        est, coverage = app._live_est_pct(
            self.HOLDINGS, self.SYMS,
            {"sh600000": {"change_pct": 2.0}}, None,
        )
        self.assertAlmostEqual(est, 0.8)
        self.assertAlmostEqual(coverage, 100.0)

    def test_residual_half_blend_with_theme(self):
        # TrueNAV 1.3: coverage 90, residual 10, disclosed avg 60/90,
        # theme norm change 3.0 -> residual moves at
        # 0.5*(60/90) + 0.5*3.0 = 11/6; est = 0.6 + 10*(11/6)/100.
        est, coverage = app._live_est_pct(
            self.HOLDINGS[:3], self.SYMS[:3], self.QUOTES, 100.0,
            theme_change=3.0,
        )
        self.assertAlmostEqual(est, 0.6 + 11.0 / 60.0)
        self.assertAlmostEqual(coverage, 90.0)

    def test_residual_blend_fallback_without_theme(self):
        # theme_change=None (mapping <5% / bk failed / A-share closed)
        # must reproduce the 1.2 disclosed-average fill exactly.
        est, _ = app._live_est_pct(
            self.HOLDINGS[:3], self.SYMS[:3], self.QUOTES, 100.0,
            theme_change=None,
        )
        self.assertAlmostEqual(est, 2.0 / 3.0)

    def test_residual_pct_floor_and_unknown_position(self):
        self.assertEqual(app._residual_pct(90.0, 100.0), 10.0)
        self.assertEqual(app._residual_pct(100.0, 95.0), 0.0)
        self.assertEqual(app._residual_pct(90.0, None), 0.0)


class TestFundCurve(unittest.TestCase):
    def test_two_buckets_and_forward_fill(self):
        t0 = int(datetime(2026, 11, 25, 9, 30, tzinfo=CN_TZ).timestamp())
        holdings = [{"code": "A", "weight": 50.0}, {"code": "B", "weight": 50.0}]
        trends = {
            "A": {"pre_close": 10.0, "points": [(t0, 10.2), (t0 + 300, 10.5)]},
            "B": {"pre_close": 20.0, "points": [(t0, 19.8)]},
        }
        curve = app._fund_curve(holdings, trends, t0)
        # t0: 50*2/100 + 50*(-1)/100 = 0.5; t0+300: B forward-filled at
        # -1%, A at 5% -> 2.5 - 0.5 = 2.0.
        self.assertEqual(curve, [[(t0 // 300) * 300, 0.5],
                                 [((t0 + 300) // 300) * 300, 2.0]])

    def test_curve_residual_fill(self):
        t0 = int(datetime(2026, 11, 25, 9, 30, tzinfo=CN_TZ).timestamp())
        holdings = [{"code": "A", "weight": 50.0}]
        trends = {"A": {"pre_close": 10.0, "points": [(t0, 10.2)]}}
        # Disclosed 50% at +2% = 1.0; residual 10% at the same +2% = 0.2.
        curve = app._fund_curve(holdings, trends, t0, residual_pct=10.0)
        self.assertEqual(curve, [[(t0 // 300) * 300, 1.2]])

    def test_curve_empty_without_trends(self):
        t0 = int(datetime(2026, 11, 25, 9, 30, tzinfo=CN_TZ).timestamp())
        self.assertEqual(
            app._fund_curve([{"code": "A", "weight": 50.0}], {}, t0), [])


class TestBetaCalibration(unittest.TestCase):
    def test_ols_beta_fixed_pairs(self):
        alpha, beta = app._ols_beta(PAIRS)
        self.assertAlmostEqual(alpha, ALPHA, places=9)
        self.assertAlmostEqual(beta, BETA, places=9)

    def test_ols_beta_clamps(self):
        # Flat estimates (sxx = 0) -> beta 1.0, alpha clamped to 0.5.
        self.assertEqual(app._ols_beta([(1.0, 10.0), (1.0, 20.0)]), (0.5, 1.0))
        # Perfectly negative slope -> beta clamped to 0.5, alpha to -0.5.
        self.assertEqual(
            app._ols_beta([(0.0, 0.0), (1.0, -1.0), (2.0, -2.0)]), (-0.5, 0.5))

    def test_apply_beta(self):
        self.assertAlmostEqual(
            app._apply_beta(2.0, {"alpha": 0.1, "beta": 0.9}), 1.9)
        self.assertEqual(app._apply_beta(2.0, None), 2.0)
        self.assertEqual(app._apply_beta(2.0, {"alpha": None, "beta": 0.9}), 2.0)

    def test_calibrated_mae_beats_raw_mae(self):
        raw_mae = sum(abs(a - e) for e, a in PAIRS) / len(PAIRS)
        cal_mae = sum(abs(a - (ALPHA + BETA * e)) for e, a in PAIRS) / len(PAIRS)
        self.assertAlmostEqual(raw_mae, 0.14)
        self.assertLess(cal_mae, raw_mae)
        self.assertAlmostEqual(cal_mae, 0.0609, places=3)

    def test_credibility_tiers(self):
        self.assertEqual(app._credibility({"mae_cal": 0.3}), "高")
        self.assertEqual(app._credibility({"mae_cal": 0.31}), "中")
        self.assertEqual(app._credibility({"mae_cal": 0.6}), "中")
        self.assertEqual(app._credibility({"mae_cal": 0.61}), "低")
        self.assertEqual(app._credibility({"mae_raw": 0.5}), "中")
        self.assertIsNone(app._credibility({"mae_cal": None, "mae_raw": None}))
        self.assertIsNone(app._credibility(None))


class TestDailyChanges(unittest.TestCase):
    def test_changes_vs_previous_trading_day(self):
        out = app._daily_changes({
            "2026-11-20": 10.0, "2026-11-21": 11.0, "2026-11-24": 9.9})
        self.assertAlmostEqual(out["2026-11-21"], 10.0)
        self.assertAlmostEqual(out["2026-11-24"], -10.0)

    def test_zero_previous_close_skipped(self):
        out = app._daily_changes({"2026-11-20": 0.0, "2026-11-21": 11.0})
        self.assertEqual(out, {})


class TestThemeBlend(unittest.TestCase):
    def test_norm_change_weighted(self):
        # (30*2 + 10*(-1)) / 40 = 1.25
        self.assertAlmostEqual(
            app._theme_norm_change(
                [("cpo", 30.0), ("pcb", 10.0)],
                {"cpo": 2.0, "pcb": -1.0}),
            1.25)

    def test_norm_change_below_threshold_falls_back(self):
        # Mapped top-3 weight < 5% of NAV: no blend, whatever bk says.
        self.assertIsNone(app._theme_norm_change(
            [("cpo", 3.0), ("pcb", 1.9)], {"cpo": 2.0, "pcb": 2.0}))
        self.assertIsNone(app._theme_norm_change([], {}))
        self.assertIsNone(app._theme_norm_change(None, None))

    def test_norm_change_missing_theme_renormalizes(self):
        # Index not yet published / bk failed for one theme: drop it,
        # renormalize over the rest (backtest口径).
        self.assertAlmostEqual(
            app._theme_norm_change(
                [("cpo", 30.0), ("passive", 10.0)], {"cpo": 2.0}),
            2.0)
        self.assertIsNone(app._theme_norm_change(
            [("cpo", 30.0)], {"cpo": None}))

    def test_blend_changes_live_closed_and_failed(self):
        payloads = {
            "886033": {"is_today": True, "change_pct": 2.0},   # cpo
            "885959": {"is_today": False, "change_pct": 5.0},  # pcb closed
            "886112": None,                                    # passive failed
        }
        fake = AsyncMock(side_effect=lambda bk: payloads[bk])
        with patch.object(app, "_fetch_bk_index", fake):
            out = asyncio.run(app._theme_blend_changes({
                # cpo live + pcb stale (dropped) -> renormalize to cpo
                "000001": [("cpo", 30.0), ("pcb", 10.0)],
                # only stale/failed themes -> fallback
                "000002": [("pcb", 20.0), ("passive", 10.0)],
                # below 5% mapped -> fallback, bk not even fetched for it
                "000003": [("cpo", 4.0)],
            }))
        self.assertAlmostEqual(out["000001"], 2.0)
        self.assertIsNone(out["000002"])
        self.assertIsNone(out["000003"])

    def test_bk_daily_changes_from_last_rows(self):
        rows = [("20261102", 100.0), ("20261103", 102.0),
                ("20261104", 102.0)]
        with patch.object(app, "_fetch_bk_last_rows",
                          AsyncMock(return_value=rows)):
            out = asyncio.run(app._fetch_bk_daily_changes("885959"))
        self.assertEqual(set(out), {"2026-11-03", "2026-11-04"})
        self.assertAlmostEqual(out["2026-11-03"], 2.0)
        self.assertAlmostEqual(out["2026-11-04"], 0.0)


class TestBetaReplayBlend(unittest.TestCase):
    """compute_fund_beta must replay blend50, not freeze the 1.2 beta."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_patch = patch.object(
            app, "DB_PATH", Path(self._tmp.name) / "test.db")
        self._db_patch.start()
        app.init_db()

    def tearDown(self):
        self._db_patch.stop()
        self._tmp.cleanup()

    def test_beta_replay_uses_half_blend_and_daily_fallback(self):
        # Holdings 50% pcb + 10% cpo (coverage 60), stock position 90
        # -> residual 30. Both holdings move x_d, so disclosed avg = x_d.
        # pcb bk moves y_d = -x_d; cpo bk has no history (index not yet
        # published) and must drop out of the norm. Blend est per day:
        # 0.6*x + 0.3*(0.5*x + 0.5*y) = 0.75x + 0.15y = 0.6x.
        # One day has no pcb change either -> 1.2 fill: 0.9x.
        # Official NAV change is set to exactly that, so a correct
        # blend replay fits with mae_raw = 0 (the old 1.2 replay would
        # give 0.9x every day and mae_raw > 0).
        dates = [f"2026-11-{d:02d}" for d in range(2, 27)]  # 25 days
        xs = {d: ((i % 5) - 2) * 1.0 for i, d in enumerate(dates)}
        missing_day = dates[3]
        nav_rows = []
        for d in dates:
            x = xs[d]
            official = 0.9 * x if d == missing_day else 0.6 * x
            nav_rows.append((d, official))
        holdings = [{"code": "600000", "weight": 50.0},
                    {"code": "000001", "weight": 10.0}]
        pcb_daily = {d: -xs[d] for d in dates if d != missing_day}

        async def fake_daily(bk):
            return pcb_daily if bk == "885959" else {}

        with patch.object(app, "fetch_fund_type",
                          AsyncMock(return_value="混合型")), \
             patch.object(app, "fetch_holdings",
                          AsyncMock(return_value={"holdings": holdings})), \
             patch.object(app, "fetch_stock_market_map",
                          AsyncMock(return_value={})), \
             patch.object(app, "fetch_stock_position",
                          AsyncMock(return_value=90.0)), \
             patch.object(app, "fetch_nav_history",
                          AsyncMock(return_value=nav_rows)), \
             patch.object(app, "_holding_daily_changes",
                          AsyncMock(return_value=dict(xs))), \
             patch.object(app, "_stock_main_themes",
                          return_value={"600000": "pcb", "000001": "cpo"}), \
             patch.object(app, "_fetch_bk_daily_changes", fake_daily):
            row = asyncio.run(app.compute_fund_beta("000001"))
        self.assertEqual(row["n"], 25)
        self.assertAlmostEqual(row["mae_raw"], 0.0, places=9)
        self.assertAlmostEqual(row["alpha"], 0.0, places=9)
        self.assertAlmostEqual(row["beta"], 1.0, places=9)


class EvolutionChartSyncTest(unittest.TestCase):
    """演变页 MAE 图/条目/README 数字同步（2026-12-16 刷新窗口）。"""

    def test_four_points_and_no_name_collision(self):
        html = Path("static/index.html").read_text(encoding="utf-8")
        readme = Path("README.md").read_text(encoding="utf-8")
        for v in ("0.879", "0.796", "0.753", "0.738"):
            self.assertIn(v, html)
            self.assertIn(v, readme)
        self.assertIn("TrueNAV 1.3</text>", html)
        self.assertIn("n=2501", html)
        self.assertIn("旧实验：残差/类型路由四步方案", html)
        self.assertIn("旧实验：残差/类型路由四步方案", readme)
        for bad in ("1.3（旧实验）", "1.3 旧实验", "编号复用"):
            self.assertNotIn(bad, html)
            self.assertNotIn(bad, readme)

    def test_roadmap_numbering_after_1_3(self):
        """当前 1.3，路线下一个是 1.4；2026-11 实验不占版本号。"""
        html = Path("static/index.html").read_text(encoding="utf-8")
        readme = Path("README.md").read_text(encoding="utf-8")
        for text in (html, readme):
            self.assertIn("实验记录（2026-11", text)
            self.assertNotIn("TrueNAV 1.4</span><span class=\"badge neutral\">已完成", text)
            self.assertNotIn("TrueNAV 1.4 已完成", text)
            self.assertNotIn("TrueNAV 1.6", text)
        self.assertIn("TrueNAV 1.4</span><span class=\"badge neutral\">待开发", html)
        self.assertIn("TrueNAV 1.5</span><span class=\"badge neutral\">待开发", html)
        self.assertIn("TrueNAV 2.0</span><span class=\"badge neutral\">待开发", html)
        self.assertIn("持仓漂移检测", html)
        self.assertIn("1.4 待开发", readme)
        self.assertIn("1.5 待开发", readme)


if __name__ == "__main__":
    unittest.main()
