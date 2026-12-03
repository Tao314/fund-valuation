"""VolumeTide V1.1 (2026-12-03): dynamic weights, MA5/MA20 state
correction, asymmetric rolling-quantile intervals.

Strict rolling backtest against the benchmarks from the numpy reference
(ChatGPT P0, other chat): windows are the last 59 / 119 / 249 origins
(target dates in (start, 2026-12-01]). Tolerances: 1-day MAPE +-0.1pp,
coverage/direction +-1.0pp; 5-day MAPE +-0.15pp, coverage +-1.5pp.
The numpy reference's 5-day MAE-interval width is the trailing-60 MAE of
the 5-day errors (x sqrt(5)); the 1-day numbers match it exactly.
"""
import json
import unittest

from tests._common import REPO_ROOT, app

SEED = json.loads((REPO_ROOT / "data" / "market_cn_turnover_seed.json").read_text())
SEED_DATES = [r["date"] for r in SEED]
SEED_VALUES = [float(r["amount_yi"]) for r in SEED]

# (origins, mape1, cov1, mape5, cov5, dir1) per window.
V0 = ((59, 10.59, 66.1, 8.97, 100.0, 55.9),
      (119, 10.37, 60.5, 10.43, 97.4, 54.6),
      (249, 10.10, 57.0, 10.84, 94.7, 53.4))
V1B = ((59, 10.47, 67.8, 8.98, 100.0, 54.2),
       (119, 10.07, 62.2, 10.35, 97.4, 56.3),
       (249, 9.63, 60.2, 10.60, 94.7, 53.8))
V2A = ((59, 10.11, 67.8, 8.08, 100.0, 57.6),
       (119, 9.48, 65.5, 8.70, 99.1, 54.6),
       (249, 8.71, 67.1, 9.16, 96.7, 55.0))
V3B = ((59, 10.59, 84.7, 8.97, 92.7, 55.9),
       (119, 10.37, 83.2, 10.43, 87.8, 54.6),
       (249, 10.10, 80.3, 10.84, 82.9, 53.4))
COMBO = ((59, 10.09, 88.1, 8.04, 90.9, 57.6),
         (119, 9.44, 84.9, 8.70, 89.6, 52.9),
         (249, 8.72, 85.1, 9.09, 86.1, 55.8))


def _check(test, history, table):
    for n, mape1, cov1, mape5, cov5, dir1 in table:
        s = app._vt_window_stats(history, n)
        test.assertEqual(s["n1"], n)
        test.assertAlmostEqual(s["mape1"], mape1, delta=0.1)
        test.assertAlmostEqual(s["cov1"], cov1, delta=1.5)
        test.assertAlmostEqual(s["mape5"], mape5, delta=0.15)
        test.assertAlmostEqual(s["cov5"], cov5, delta=1.5)
        test.assertAlmostEqual(s["dir1"], dir1, delta=1.0)


class TestVtV11Backtest(unittest.TestCase):
    def test_v0_baseline(self):
        r = app._vt_roll(SEED_DATES, SEED_VALUES, use_weights=False,
                         use_correction=False, use_quantile=False)
        _check(self, r["history"], V0)

    def test_v1b_dynamic_weights(self):
        r = app._vt_roll(SEED_DATES, SEED_VALUES, use_weights=True,
                         use_correction=False, use_quantile=False)
        _check(self, r["history"], V1B)

    def test_v2a_state_correction(self):
        r = app._vt_roll(SEED_DATES, SEED_VALUES, use_weights=False,
                         use_correction=True, use_quantile=False)
        _check(self, r["history"], V2A)

    def test_v3b_quantile_intervals(self):
        r = app._vt_roll(SEED_DATES, SEED_VALUES, use_weights=False,
                         use_correction=False, use_quantile=True)
        _check(self, r["history"], V3B)

    def test_combo(self):
        r = app._vt_roll(SEED_DATES, SEED_VALUES)
        _check(self, r["history"], COMBO)

    def test_live_weights_and_lambdas_sane(self):
        r = app._vt_roll(SEED_DATES, SEED_VALUES)
        live = r["live"]
        for w in (live["w1"], live["w5"]):
            self.assertGreaterEqual(w, 0.2)
            self.assertLessEqual(w, 0.8)
        for lam in (live["lam1"], live["lam5"]):
            self.assertGreaterEqual(lam, 0.0)
            self.assertLessEqual(lam, 1.5)
        # Frozen live values (verified against the prototype rolling pass).
        self.assertAlmostEqual(live["w1"], 0.5422, delta=0.01)
        self.assertAlmostEqual(live["w5"], 0.4809, delta=0.01)
        self.assertAlmostEqual(live["lam1"], 0.4723, delta=0.01)
        self.assertAlmostEqual(live["lam5"], 0.5969, delta=0.01)


class TestVtV11Helpers(unittest.TestCase):
    def test_quantile_linear_interpolation(self):
        self.assertEqual(app._vt_quantile([], 0.1), 0.0)
        self.assertEqual(app._vt_quantile([7.0], 0.9), 7.0)
        vals = [1.0, 2.0, 3.0, 4.0]
        self.assertAlmostEqual(app._vt_quantile(vals, 0.10), 1.3)
        self.assertAlmostEqual(app._vt_quantile(vals, 0.50), 2.5)
        self.assertAlmostEqual(app._vt_quantile(vals, 0.90), 3.7)

    def test_inv_mae_weight(self):
        self.assertEqual(app._vt_inv_mae_weight([], []), 0.5)
        self.assertAlmostEqual(
            app._vt_inv_mae_weight([10.0, 10.0], [10.0, 10.0]), 0.5)
        # A twice as accurate as B -> w_A = 2/3.
        self.assertAlmostEqual(
            app._vt_inv_mae_weight([10.0, 10.0], [20.0, 20.0]), 2 / 3)
        # Clamped at 0.8 even when A is 10x as accurate.
        self.assertEqual(
            app._vt_inv_mae_weight([1.0, 1.0], [10.0, 10.0]), 0.8)

    def test_fit_lambda(self):
        self.assertEqual(app._vt_fit_lambda([]), 0.0)
        self.assertEqual(app._vt_fit_lambda([(0.0, 0.5)]), 0.0)
        self.assertAlmostEqual(
            app._vt_fit_lambda([(0.1, 0.05), (0.2, 0.10)]), 0.5)
        # Negative slope clamps to 0, steep slope clamps to 1.5.
        self.assertEqual(app._vt_fit_lambda([(0.1, -0.05)]), 0.0)
        self.assertEqual(app._vt_fit_lambda([(0.1, 0.5)]), 1.5)


if __name__ == "__main__":
    unittest.main()
