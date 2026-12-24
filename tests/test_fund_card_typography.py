"""Fund card typography (2026-12-16): no big headline change in the card
head; every row value (NAV / estimate / ext / holdings numbers and
percentages) shares its row label font size (12px)."""
import pathlib
import unittest

HTML = (pathlib.Path(__file__).resolve().parent.parent
        / "static" / "index.html").read_text(encoding="utf-8")


class FundCardTypographyTest(unittest.TestCase):
    def test_no_big_headline_change(self):
        self.assertNotIn("fc-chg", HTML)

    def test_nav_row_number_matches_row_size(self):
        self.assertIn(
            ".fund-card .fc-row-nav .fc-val b { font-size: 12px; font-weight: 500; }",
            HTML)
        self.assertEqual(HTML.count('class="fc-row fc-row-nav"'), 7)  # +pending 更新中 branch

    def test_estimate_pct_matches_estimate_nav_size(self):
        # Tristan 2026-12-16: estimate NAV + pct same size as the
        # label (12px), weight alone carries emphasis; generic
        # value/pct rules match too, so NAV, ext and holdings rows
        # are unified with their labels as well.
        self.assertIn(
            ".fund-card .fc-row-est .fc-val .up, .fund-card .fc-row-est .fc-val .down, "
            ".fund-card .fc-row-est .fc-val .flat { font-size: 12px; font-weight: 600; }",
            HTML)
        self.assertIn(
            ".fund-card .fc-row .fc-val b { font-size: 12px; font-weight: 600;",
            HTML)
        self.assertIn(
            ".fund-card .fc-row .up, .fund-card .fc-row .down, "
            ".fund-card .fc-row .flat { font-size: 12px; font-weight: 500; }",
            HTML)
        self.assertNotIn(".fc-val b { font-size: 16px", HTML)
        self.assertNotIn(".fc-val b { font-size: 14px", HTML)
        # 3 estimate branches + pending 更新中 + ext row
        self.assertEqual(HTML.count('class="fc-row fc-row-est"'), 5)

    def test_bond_estimate_label_short(self):
        # （按十年国债ETF国泰估算） wrapped the value onto its own line;
        # the card shows the short proxy kind: （国债ETF估算）.
        self.assertIn("bondProxyShort(f.bond_proxy_name)", HTML)
        self.assertNotIn("（按", HTML)
        self.assertNotIn("无股票持仓估值", HTML)
        self.assertNotIn("净值源暂不可用", HTML)


    def test_no_updated_badge_left_bar_only(self):
        # The transient 已更新 badge duplicated the left orange bar
        # (.fund-card.changed inset shadow) that already marks a
        # just-changed card; Tristan removed the badge 2026-12-16.
        # The bar stays and still fades after 4s. (The version
        # prompt bar 已更新到 vX is a different feature, untouched.)
        self.assertNotIn("fc-updated", HTML)
        self.assertNotIn(">已更新</span>", HTML)
        self.assertIn(
            ".fund-card.changed { box-shadow: inset 3px 0 0 var(--warning)",
            HTML)
        self.assertIn("el.classList.remove(\"changed\");", HTML)

    def test_card_height_stable_on_refresh(self):
        # Refresh used to change card height: rows wrapped when the pct
        # widened, the credibility badge stretched its row, the spark
        # box appeared only once the series landed, and a flickering
        # ext row added/removed a whole line. Rows are fixed-height
        # and the spark box is fixed at 92px (80 svg + 12 time labels).
        # Row pitch is 24px everywhere (Tristan 2026-12-16, standard =
        # sector meta line to NAV row: meta 16px + 8px margin; data
        # rows tightened to 20px height + 4px margin to match, card
        # got shorter). Headless-Chromium measured 2026-12-16 at
        # 390px: standard/changed/cred hi-mid-lo-none/empty-curve all
        # 228px with pitch 24 between every row (meta/nav/est/spark),
        # ext and diff variants 252px, bond/preopen 132px; no row
        # content overflows its 20px row. The credibility pill centre
        # must equal the label text centre: the label is inline-flex
        # (baseline alignment sat low on desktop fonts) plus a -0.5px
        # optical nudge; headless-Chromium measured at 390px and
        # 1100px, text centre == pill centre == 108.50.
        self.assertIn("margin-top: 4px; font-size: 12px; line-height: 1.25;", HTML)
        self.assertIn(".fc-label { display: inline-flex; align-items: center;", HTML)
        self.assertIn("flex-wrap: nowrap; height: 20px; }", HTML)
        self.assertIn(".fund-card .fc-spark { position: relative; margin-top: 4px; height: 92px; }", HTML)
        self.assertIn("#fund-cards .fund-card .fc-meta + .fc-row { margin-top: 8px; }", HTML)
        self.assertIn("line-height: 16px; height: 16px;", HTML)
        self.assertIn("transform: translateY(-0.5px);", HTML)
        self.assertIn("white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }", HTML)
        self.assertIn("_extRowCache[f.fund_code]", HTML)
        self.assertIn('emptyCurveLabel(f, preopen)}</span></div>`;', HTML)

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
        # (当日净值（日期）) already carries the state; there was no
        # 待确认/未公布 variant to preserve. Rows are fixed-height
        # (24px), so removing the inline tag cannot change card height.
        self.assertNotIn("fc-pub", HTML)
        self.assertNotIn(">已确认</span>", HTML)
        # NAV label is neutral 当日净值（日期）: the date may be
        # yesterday or earlier (QDII T-1), so 今日/昨日 would mismatch.
        self.assertIn("当日净值（${f.nav_date}）", HTML)
        self.assertNotIn("今日净值（", HTML)
        self.assertNotIn("昨日净值（", HTML)


if __name__ == "__main__":
    unittest.main()
