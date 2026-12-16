"""Fund card typography (2026-12-16): no big headline change in the card
head; NAV row numbers share the row font size; estimate row percentage
matches the estimate NAV size."""
import pathlib
import unittest

HTML = (pathlib.Path(__file__).resolve().parent.parent
        / "static" / "index.html").read_text(encoding="utf-8")


class FundCardTypographyTest(unittest.TestCase):
    def test_no_big_headline_change(self):
        self.assertNotIn("fc-chg", HTML)

    def test_nav_row_number_matches_row_size(self):
        self.assertIn(
            ".fund-card .fc-row-nav .fc-val b { font-size: 13px; font-weight: 500; }",
            HTML)
        self.assertEqual(HTML.count('class="fc-row fc-row-nav"'), 6)

    def test_estimate_pct_matches_estimate_nav_size(self):
        self.assertIn(
            ".fund-card .fc-row-est .fc-val .up, .fund-card .fc-row-est .fc-val .down, "
            ".fund-card .fc-row-est .fc-val .flat { font-size: 16px; font-weight: 600; }",
            HTML)
        # 3 estimate branches + ext (pre/post-market) row
        self.assertEqual(HTML.count('class="fc-row fc-row-est"'), 4)

    def test_bond_estimate_label_short(self):
        # （按十年国债ETF国泰估算） wrapped the value onto its own line;
        # the card shows the short proxy kind: （国债ETF估算）.
        self.assertIn("bondProxyShort(f.bond_proxy_name)", HTML)
        self.assertNotIn("（按", HTML)
        self.assertNotIn("无股票持仓估值", HTML)
        self.assertNotIn("净值源暂不可用", HTML)


    def test_updated_badge_is_overlay_not_inline(self):
        # The transient 已更新 badge used to sit inline in the 11px meta
        # line; its 24px min-height stretched the row and the whole card
        # on every refresh. It is now an absolute overlay in the card
        # corner, outside the meta line, so layout never moves.
        self.assertIn(".fund-card { position: relative;", HTML)
        self.assertIn(".fund-card .fc-updated { position: absolute;", HTML)
        self.assertIn('<span class="badge fc-updated">已更新</span>', HTML)
        self.assertNotIn('<div class="fc-meta">${ch ?', HTML)
        self.assertIn('el.querySelector(".fc-updated")', HTML)

    def test_card_height_stable_on_refresh(self):
        # Refresh used to change card height: rows wrapped when the pct
        # widened, the credibility badge stretched its row, the spark
        # box appeared only once the series landed, and a flickering
        # ext row added/removed a whole line. All pinned now.
        self.assertIn("flex-wrap: nowrap; min-height: 28px; }", HTML)
        self.assertIn(".fund-card .fc-spark { position: relative; margin-top: 8px; height: 94px; }", HTML)
        self.assertIn("line-height: 16px; height: 16px;", HTML)  # meta line
        self.assertIn("white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }",
                      HTML)  # fund name single line
        self.assertIn("_extRowCache[f.fund_code]", HTML)
        self.assertIn('emptyCurveLabel(f, preopen)}</span></div>`;', HTML)


if __name__ == "__main__":
    unittest.main()
