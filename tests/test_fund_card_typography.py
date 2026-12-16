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
        # ext row added/removed a whole line. Rows are fixed-height
        # (24px = tallest content, the mid credibility badge at
        # padding 2px) and the spark box is fixed at 92px (80 svg +
        # 12 time labels). Headless-Chromium measured 2026-12-16:
        # regular/changed/cred variants/empty-curve/holiday all
        # 240px, vs 254px with the earlier min-height pinning and
        # 248px natural height before it.
        self.assertIn("flex-wrap: nowrap; height: 24px; }", HTML)
        self.assertIn(".fund-card .fc-spark { position: relative; margin-top: 6px; height: 92px; }", HTML)
        self.assertIn("line-height: 16px; height: 16px;", HTML)  # meta line
        self.assertIn("white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }",
                      HTML)  # fund name single line
        self.assertIn("_extRowCache[f.fund_code]", HTML)
        self.assertIn('emptyCurveLabel(f, preopen)}</span></div>`;', HTML)

    def test_updated_badge_not_between_meta_and_row(self):
        # The changed badge used to sit between .fc-meta and the first
        # .fc-row, breaking the "#fund-cards .fc-meta + .fc-row"
        # adjacent selector: margin-top fell 10px -> 6px and the card
        # was 4px shorter while the red bar showed (measured 250 vs
        # 254px), then grew back when the badge was removed. The
        # badge now appends at the card end; the bar itself is an
        # inset box-shadow and never affected layout.
        self.assertIn(
            '.fund-card.changed { box-shadow: inset 3px 0 0 var(--warning)',
            HTML)
        self.assertNotIn(
            '</div>${ch ? \'<span class="badge fc-updated">', HTML)
        self.assertIn(
            'sparklineHtml(f, published, st.session === "preopen")}'
            '${ch ? \'<span class="badge fc-updated">已更新</span>\' : ""}',
            HTML)

    def test_credibility_tag_colors_and_unified_style(self):
        # High used to be green, clashing with red-up/green-down
        # semantics; mid alone had a border. Tiers now amber/pale
        # amber-gray/gray (no blue/green), all borderless, and the
        # same padding/radius/weight (12px/500, 2px 8px, 6px).
        self.assertIn(
            ".fc-cred-hi { background: var(--warning-bg); "
            "color: var(--warning); }", HTML)
        self.assertIn(
            ".fc-cred-mid { background: color-mix(in srgb, "
            "var(--warning-bg) 45%, var(--bg-secondary)); "
            "color: color-mix(in srgb, var(--warning) 45%, "
            "var(--text-secondary)); }", HTML)
        self.assertIn(
            ".fc-cred-lo { background: var(--bg-secondary); "
            "color: var(--text-secondary); }", HTML)
        self.assertNotIn("border:", HTML.split(".fc-cred-hi")[1]
                         .split(".fc-val")[0])
        # The published-NAV row carries no 已确认 tag anymore: a
        # published NAV is official by definition and the date label
        # (今日净值/昨日净值) already carries the state; there was no
        # 待确认/未公布 variant to preserve. Rows are fixed-height
        # (24px), so removing the inline tag cannot change card height.
        self.assertNotIn("fc-pub", HTML)
        self.assertNotIn(">已确认</span>", HTML)


if __name__ == "__main__":
    unittest.main()
