"""Static checks for the holdings page after the 2026-12-01 rework.

Entry is now amount / profit / days (no date / shares / cost / note
inputs, no add-buy-record button); holdings are independent of the
watchlist (no FUND_HAS_HOLDINGS anywhere in the page, no auto-join
copy); the page still has the holdings nav tab, summary card, add /
detail drawers and the dividend-mode selector. The evolution page
entry keeps its history but the v3.0.0 entry must also record the
rework.
"""
import re
import unittest
from pathlib import Path

HTML = Path(__file__).resolve().parent.parent / "static" / "index.html"


class HoldingsPageTestCase(unittest.TestCase):
    def setUp(self):
        self.page = HTML.read_text(encoding="utf-8")
        self.js = self.page[self.page.index("<script>"):self.page.index("</script>")]

    def _count(self, pat):
        return len(re.findall(pat, self.page))

    # -- structure -----------------------------------------------------
    def test_nav_and_summary_still_present(self):
        self.assertIn('id="nav-holdings"', self.page)
        self.assertIn('class="hold-sum-top"', self.page)
        self.assertIn('id="hold-sum-total"', self.page)
        self.assertIn('id="hold-groups"', self.page)
        self.assertIn("loadHoldings", self.js)
        self.assertIn("renderHoldings", self.js)

    def test_new_entry_fields_present(self):
        for fid in ("hold-add-amount", "hold-add-profit", "hold-add-days"):
            self.assertIn(f'id="{fid}"', self.page)
        self.assertIn("持有金额", self.page)
        self.assertIn("持有收益", self.page)
        self.assertIn("持有时间", self.page)
        self.assertIn("hold-add-div-sel", self.page)

    def test_old_entry_fields_gone(self):
        for fid in ("hold-add-date", "hold-add-shares", "hold-add-cost", "hold-add-note"):
            self.assertNotIn(f'id="{fid}"', self.page)
        self.assertNotIn("hold-detail-add", self.page)
        self.assertNotIn("hold-rec-note", self.page)
        self.assertNotIn("添加买入记录", self.page)

    def test_note_and_intercept_fully_gone(self):
        # FUND_HAS_HOLDINGS still appears in the evolution-page
        # history text (it records what v3.0.0 used to do), so scope
        # the live-code check to the script; "note" still exists in
        # unrelated page parts (footer-note, rank-note), so scope it
        # to holdings payloads/code.
        self.assertNotIn("FUND_HAS_HOLDINGS", self.js)
        self.assertNotIn('"note"', self.js)
        self.assertNotIn("r.note", self.js)
        self.assertNotIn("note:", self.js)
        self.assertNotIn("自动加入估值页自选", self.page)

    # -- wiring --------------------------------------------------------
    def test_add_save_posts_new_payload(self):
        self.assertIn('market_value: amount', self.js)
        self.assertIn('profit, holding_days: days', self.js)
        self.assertIn('"/api/holdings"', self.js)
        self.assertIn('method: "POST"', self.js)
        self.assertIn('method: "PUT"', self.js)
        self.assertIn("dividend_mode: divMode", self.js)

    def test_edit_opens_alone_detail_closed(self):
        # The edit drawer opens from the detail drawer; both share
        # .cat-overlay z-index 60 and the detail overlay is later in
        # the DOM, so openHoldAdd('edit') must close the detail drawer
        # first (after the missing-record guard) and only then show
        # the edit overlay. closeHoldDetail() clears holdDetailCode,
        # so save/cancel lands back on the holdings list instead of
        # reopening the detail drawer (saveHoldAdd only reopens when
        # holdDetailCode / holdAddReturnCode is set).
        start = self.js.index("function openHoldAdd")
        body = self.js[start:self.js.index("function closeHoldAdd", start)]
        self.assertIn('if (mode === "edit") closeHoldDetail();', body)
        self.assertLess(body.index("if (!f || !r) return;"),
                        body.index("closeHoldDetail();"))
        self.assertLess(body.index("closeHoldDetail();"),
                        body.index('\"hold-add-overlay\").style.display = \"\";'))
        save = self.js[self.js.index("async function saveHoldAdd"):]
        self.assertIn("else if (holdDetailCode)", save)

    def test_drawer_markup_once(self):
        # Drawers share .cat-drawer and are identified by aria-label.
        self.assertEqual(self._count('aria-label="添加持仓"'), 1)
        self.assertEqual(self._count('aria-label="持仓详情"'), 1)
        self.assertEqual(self._count('id="hold-add-div-sel"'), 1)
        self.assertEqual(self._count('id="hold-div-sel"'), 1)

    # -- evolution page -------------------------------------------------
    def test_evolution_entry_records_rework(self):
        self.assertIn("金额/收益/天数", self.page)
        self.assertIn("与自选彻底独立", self.page)
        self.assertIn("去掉备注", self.page)


if __name__ == "__main__":
    unittest.main()
