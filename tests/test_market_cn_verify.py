"""Market page CN: 10+5 display window + forecast verify table, 2026-12-04.

The chart shows the last 10 trading days + 5 forecast days (was 30+5);
the model, backtest and MAE are untouched — only the displayed slice
changed. The table is now 15 rows (past 10 + future 5) with first-issued
mixed intervals, actual turnover and a hit/miss verdict; the summary
counts the last 10 verified days. Tests are offline: the seed series plus
canned forecast rows; DB writes go to a temp file.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._common import REPO_ROOT, app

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


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _payload():
    return app._market_cn_compute(SEED_DATES, SEED_VALUES)


class WindowTests(unittest.TestCase):
    def test_display_window_is_10_plus_5(self):
        p = _payload()
        self.assertEqual(len(p["dates"]), 10)
        self.assertEqual(p["dates"], SEED_DATES[-10:])
        self.assertEqual(len(p["actual"]), 10)
        self.assertEqual(len(p["ma20"]), 10)
        for k in ("A", "B", "M"):
            self.assertEqual(len(p["bands"][k]["lo"]), 15)
            self.assertEqual(len(p["bands"][k]["mid"]), 15)
            self.assertEqual(len(p["bands"][k]["hi"]), 15)
        # first future day is the same interval as before the window change
        self.assertEqual(
            (p["bands"]["M"]["lo"][10], p["bands"]["M"]["mid"][10],
             p["bands"]["M"]["hi"][10]), (13687, 17383, 20174))

    def test_model_and_backtest_unchanged(self):
        p = _payload()
        self.assertEqual(p["coverage30"], {"A": 24, "B": 25, "M": 24})
        self.assertEqual(p["backtest"]["window"], "120 天回测（截至 2026-12-01）")
        self.assertAlmostEqual(p["backtest"]["mixed_next_day"], 84.9)
        self.assertAlmostEqual(p["backtest"]["mixed_5d"], 89.6)
        self.assertEqual(p["conclusion"]["key"], "down")
        self.assertEqual(p["future_dates"],
                         ["2026-12-02", "2026-12-03", "2026-12-04",
                          "2026-12-07", "2026-12-08"])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        with app.db() as conn:
            conn.execute("DELETE FROM market_cn_forecasts")

    def test_first_issue_wins(self):
        p = _payload()
        v1 = app._market_cn_verify(p)
        # a later recompute with different bands must not overwrite
        p2 = json.loads(json.dumps(p))
        p2["bands"]["M"]["lo"] = [x + 1000 for x in p["bands"]["M"]["lo"]]
        p2["bands"]["M"]["hi"] = [x + 1000 for x in p["bands"]["M"]["hi"]]
        v2 = app._market_cn_verify(p2)
        with app.db() as conn:
            rows = conn.execute(
                "SELECT date, lo, hi FROM market_cn_forecasts"
                " WHERE date = '2026-12-02'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["lo"], rows[0]["hi"]),
                         (float(p["bands"]["M"]["lo"][10]),
                          float(p["bands"]["M"]["hi"][10])))
        self.assertEqual(v1["rows"], v2["rows"])

    def test_past_rows_verdicts_and_future_rows_dashes(self):
        actual = dict(zip(SEED_DATES[-10:], SEED_VALUES[-10:]))
        d1, d2, d3 = SEED_DATES[-10], SEED_DATES[-9], SEED_DATES[-8]
        with app.db() as conn:
            conn.executemany(
                "INSERT INTO market_cn_forecasts(date, lo, hi, issued_on)"
                " VALUES(?,?,?,?)",
                [(d1, actual[d1] * 0.9, actual[d1] * 1.1, "2026-11-17"),
                 (d2, actual[d2] * 1.2, actual[d2] * 1.3, "2026-11-18"),
                 (d3, actual[d3] * 0.7, actual[d3] * 0.8, "2026-11-19")])
        v = app._market_cn_verify(_payload())
        self.assertEqual(len(v["rows"]), 15)
        self.assertEqual([r["date"] for r in v["rows"]],
                         ["2026-12-08", "2026-12-07", "2026-12-04",
                          "2026-12-03", "2026-12-02"]
                         + list(reversed(SEED_DATES[-10:])))
        # newest first: future 5d on top, oldest past day last
        self.assertEqual(v["rows"][0]["date"], "2026-12-08")
        self.assertEqual(v["rows"][-1]["date"], SEED_DATES[-10])
        by_date = {r["date"]: r for r in v["rows"]}
        self.assertEqual(by_date[d1]["verdict"], "命中")
        self.assertEqual(by_date[d1]["actual"], round(actual[d1], 1))
        self.assertEqual(by_date[d2]["verdict"], "偏低 16.7%")
        self.assertEqual(by_date[d3]["verdict"], "偏高 25.0%")
        # past dates with no first-issued record show dashes, not a verdict
        for d in SEED_DATES[-7:]:
            self.assertIsNone(by_date[d]["lo"])
            self.assertIsNone(by_date[d]["hi"])
            self.assertIsNone(by_date[d]["verdict"])
            self.assertEqual(by_date[d]["actual"], round(actual[d], 1))
        # future rows: interval issued, actual and verdict still --
        for d in ["2026-12-02", "2026-12-03", "2026-12-04",
                  "2026-12-07", "2026-12-08"]:
            self.assertIsNotNone(by_date[d]["lo"])
            self.assertIsNotNone(by_date[d]["hi"])
            self.assertIsNone(by_date[d]["actual"])
            self.assertIsNone(by_date[d]["verdict"])
        # summary counts only rows with both a first-issued record and
        # an actual: 1 hit out of 3 verified
        self.assertEqual((v["hits"], v["verified"]), (1, 3))


if __name__ == "__main__":
    unittest.main()
