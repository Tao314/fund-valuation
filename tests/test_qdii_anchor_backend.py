"""Backend estimate re-anchoring (QDII narrow window, 2026-12-16).

The card used to re-anchor est_nav/est_nav_ext in JS; the holdings page
values positions off the backend est_nav, so between a QDII NAV
publishing in the afternoon and the US open that night (~16:00-22:30)
it counted last night's US move twice. _anchored_est_navs now applies
the frontend's old anchoring in the backend (both _compute_estimates
and _estimate_one), and the frontend displays the values as-is.

Numbers mirror tests/test_qdii_narrow_window.js: Friday NAV 1.0000,
Monday NAV 1.0200 (+2.00%, published Tue evening); US pre-market
regular change is still Monday's +2.00%, ext +0.50%.
"""
import sqlite3
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from tests._common import app, cn

US = [{"code": "AAPL", "name": "Apple", "weight": 60.0}]
A = [{"code": "600519", "name": "茅台", "weight": 60.0}]
# Published Tue evening: nav_date Mon 12-07, prev Fri 12-04.
NAV_PUB = {"nav_date": "2026-12-07", "dwjz": 1.02, "prev_dwjz": 1.0}
# Not yet published: dwjz is Friday's.
NAV_UNPUB = {"nav_date": "2026-12-04", "dwjz": 1.0, "prev_dwjz": 0.99}

PRE = cn(2026, 12, 8, 21, 0)     # Tue 21:00 Beijing, ET 08:00 pre-market
TRADE = cn(2026, 12, 8, 23, 0)   # Tue 23:00 Beijing, ET 10:00 regular


def anchor(nav, est, ext, show_ext=True, qdii=True, mrf=False,
           holdings=US, now=PRE):
    return app._anchored_est_navs(
        nav, est, ext, show_ext, is_qdii=qdii, is_mrf=mrf,
        holdings=holdings, us_holiday=False, cn_closed=False, now_cn=now)


class TestAnchoredEstNavs(unittest.TestCase):
    def test_narrow_window_published_pre_no_double_count(self):
        est_nav, est_nav_ext = anchor(NAV_PUB, 2.0, 0.5)
        # prev NAV + Monday move, NOT 1.02 * 1.02 = 1.0404.
        self.assertAlmostEqual(est_nav, 1.02)
        # Ext keeps the published-NAV anchor: 1.02 * 1.005.
        self.assertAlmostEqual(est_nav_ext, 1.0251)

    def test_published_trading_keeps_latest_anchor(self):
        est_nav, est_nav_ext = anchor(NAV_PUB, 1.0, None, show_ext=False,
                                      now=TRADE)
        self.assertAlmostEqual(est_nav, 1.0302)  # today's move off 1.02
        self.assertIsNone(est_nav_ext)

    def test_unpublished_qdii_ext_anchors_on_main_estimate(self):
        est_nav, est_nav_ext = anchor(NAV_UNPUB, 2.0, 0.5)
        self.assertAlmostEqual(est_nav, 1.02)
        self.assertAlmostEqual(est_nav_ext, 1.0251)  # not stale 1.005

    def test_unpublished_mrf_ext_anchors_on_main_estimate(self):
        _, est_nav_ext = anchor(NAV_UNPUB, 2.0, 0.5, qdii=False, mrf=True)
        self.assertAlmostEqual(est_nav_ext, 1.0251)

    def test_unpublished_domestic_ext_keeps_latest_anchor(self):
        # Same-day publisher: dwjz already covers the ext session.
        _, est_nav_ext = anchor(NAV_UNPUB, 2.0, 0.5, qdii=False)
        self.assertAlmostEqual(est_nav_ext, 1.005)

    def test_published_closed_reanchors_both(self):
        # Domestic fund, Wed evening after NAV publish, A closed.
        nav = {"nav_date": "2026-12-09", "dwjz": 1.02, "prev_dwjz": 1.0}
        est_nav, est_nav_ext = anchor(nav, 2.0, 0.5, qdii=False,
                                      holdings=A, now=cn(2026, 12, 9, 20, 0))
        self.assertAlmostEqual(est_nav, 1.02)
        self.assertAlmostEqual(est_nav_ext, 1.005)

    def test_no_prev_nav_falls_back_to_latest_anchor(self):
        nav = {"nav_date": "2026-12-07", "dwjz": 1.02, "prev_dwjz": None}
        est_nav, _ = anchor(nav, 2.0, 0.5)
        self.assertAlmostEqual(est_nav, 1.0404)

    def test_no_estimate_no_values(self):
        self.assertEqual(anchor(NAV_PUB, None, None, show_ext=False),
                         (None, None))


class TestHoldingsNarrowWindow(unittest.TestCase):
    """Holdings page in the narrow window: value must not double-count."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        db = Path(self._tmpdir.name) / "test.db"
        patch.object(app, "DB_PATH", db).start()
        app.init_db()
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, "
            "prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
            "VALUES('017437','2026-12-07',1.02,2.0,'2026-12-04',1.0,0.5,?)",
            (time.time(),))
        conn.commit()
        conn.close()
        self.addCleanup(app._est_cache.clear)

    def tearDown(self):
        patch.stopall()
        self._tmpdir.cleanup()

    def test_holdings_value_not_double_counted(self):
        est_nav, _ = anchor(NAV_PUB, 2.0, 0.5)
        app._est_cache[1] = (PRE.timestamp(), {"funds": [{
            "fund_code": "017437", "est_nav": round(est_nav, 4),
            "nav_date": "2026-12-07", "prev_dwjz": 1.0}]})
        out = app._holding_nav_map(1, ["017437"], now=PRE)
        nav, nav_type, nav_date, day_anchor = out["017437"]
        # Value = published NAV level (1.02), day P&L anchor = same, so
        # day move is ~0 -- not the replayed +2.00% (value 1.0404).
        self.assertEqual(nav, Decimal("1.02"))
        self.assertEqual(day_anchor, 1.02)
        self.assertEqual(nav_type, "estimate")


if __name__ == "__main__":
    unittest.main()
