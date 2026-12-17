"""Post-09:30 stale-cache first paint (2026-11-30).

Regression: renderCachedEstimates refused to paint yesterday's payload
after 09:30 (mins >= 570), so the first login of the day stared at an
empty list while the cold compute ran. Now it paints yesterday's
numbers behind a prominent 上一交易日缓存·更新中 banner, with no curve,
until the fresh payload replaces it.

Static contract of the served page, no backend change: the served page
is fetched with TestClient (temp DB, as in the other frontend-marker
tests); the real fund.db is never touched.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app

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


def _served_html():
    c = TestClient(app.app)
    r = c.get("/")
    assert r.status_code == 200, r.text
    return r.text


class TestStaleCacheBanner(unittest.TestCase):
    def test_banner_element_and_copy(self):
        html = _served_html()
        self.assertIn('id="stale-cache-banner"', html)
        self.assertIn("上一交易日缓存", html)
        self.assertIn("更新中", html)
        # Amber warning banner, matching the site's warning colour
        # (notice-time / market-status warn dot) — not the red error
        # banner used for data-flow failures.
        self.assertIn(".stale-cache-banner", html)
        self.assertIn("var(--warning)", html)  # amber via token, not a literal

    def test_post_0930_gate_removed(self):
        html = _served_html()
        self.assertNotIn("|| mins >= 570", html)
        self.assertIn(
            "if (data._cache_date !== prevTradingDay(todayStr())) return;",
            html)

    def test_stale_paint_draws_no_curve(self):
        html = _served_html()
        self.assertIn("if (!data._stale_cache) loadCachedHistory();", html)

    def test_banner_follows_fresh_data(self):
        # Banner is driven in renderFunds (the single funnel for the
        # cached paint and the live load): yesterday-cache copy for
        # _stale_cache, 数据更新中 for same-day minutes-old paint,
        # hidden once fresh data lands.
        html = _served_html()
        self.assertIn('const banner = $("stale-cache-banner");', html)
        self.assertIn("if (data._stale_cache)", html)
        self.assertIn("数据更新中", html)
        self.assertIn('banner.style.display = "none";', html)

    def test_per_card_stale_label_kept(self):
        html = _served_html()
        self.assertIn('metaParts.push("上一交易日缓存")', html)
