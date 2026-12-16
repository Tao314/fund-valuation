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


if __name__ == "__main__":
    unittest.main()
