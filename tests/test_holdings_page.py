"""Holdings Phase 2 page MVP (v3.0.0, no version bump).

Static contract of the served page, no backend change:
- nav: 持仓 sits between 估值 and 设置 (order 估值 -> 持仓 -> 设置);
  showView("holdings") toggles #view-holdings and loads holdings.
- summary card: total market value (20px), total profit, day profit,
  total cost, total profit rate, fund count.
- grouped list: .group-title per category (collapsible), fund cards
  reuse .fund-card/.fc-row; estimate NAV marked 估算, missing NAV
  shows 估值暂不可用 and --.
- drawers reuse .cat-overlay/.cat-drawer: add/edit buy record
  (search fund, buy date, shares, cost, note) + detail drawer
  (record list, per-fund dividend selector cash/reinvest).
- delete-watchlist 409: the backend FUND_HAS_HOLDINGS copy is shown
  as-is (machine code prefix stripped, Chinese sentence kept verbatim).
- version-update prompt from the previous batch is still intact.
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


def _style(html):
    return html[html.index("<style>"):html.index("</style>")]


class TestHoldingsPage(unittest.TestCase):
    def setUp(self):
        self.html = _served_html()

    def test_nav_order(self):
        h = self.html
        i_main = h.index('id="nav-main"')
        i_hold = h.index('id="nav-holdings"')
        i_set = h.index('id="nav-settings"')
        self.assertLess(i_main, i_hold)
        self.assertLess(i_hold, i_set)
        self.assertIn('>持仓</button>', h)

    def test_holdings_view_and_summary(self):
        for marker in ('id="view-holdings"', 'id="hold-sum-total"',
                       'id="hold-sum-profit"', 'id="hold-sum-day"',
                       'id="hold-sum-cost"', 'id="hold-sum-rate"',
                       'id="hold-sum-count"', 'id="hold-groups"',
                       'id="hold-empty"', 'id="hold-add-btn"',
                       'id="hold-err"', '添加持仓'):
            self.assertIn(marker, self.html, marker)

    def test_holdings_drawers(self):
        for marker in ('id="hold-add-overlay"', 'id="hold-add-q"',
                       'id="hold-add-results"', 'id="hold-add-date"',
                       'id="hold-add-shares"', 'id="hold-add-cost"',
                       'id="hold-add-note"', 'id="hold-add-save"',
                       'id="hold-detail-overlay"', 'id="hold-div-sel"',
                       '<option value="cash">现金分红</option>',
                       '<option value="reinvest">红利再投</option>',
                       'id="hold-detail-records"'):
            self.assertIn(marker, self.html, marker)

    def test_holdings_js_wiring(self):
        for marker in ('showView("holdings")', 'loadHoldings()',
                       '"/api/holdings"', '"/api/holdings/" + code + "/dividend-mode"',
                       'nav_type === "estimate"', '估值暂不可用',
                       'toggleHoldGroup', 'openHoldDetail',
                       'deleteHoldRecord', 'saveHoldAdd'):
            self.assertIn(marker, self.html, marker)

    def test_summary_total_is_largest_number(self):
        st = _style(self.html)
        self.assertIn(".hold-sum-total { font-size: 20px;", st)

    def test_delete_watchlist_block_shows_backend_copy(self):
        # The 409 detail starts with the machine code prefix; the UI
        # strips only that prefix and shows the backend sentence as-is.
        self.assertIn("FUND_HAS_HOLDINGS", self.html)
        self.assertIn('msg.replace(/^FUND_HAS_HOLDINGS：/, "")', self.html)

    def test_version_prompt_still_intact(self):
        for marker in ('id="fv-update-bar-root"', 'checkAppVersion',
                       'bootVersion = cfg.version'):
            self.assertIn(marker, self.html, marker)
