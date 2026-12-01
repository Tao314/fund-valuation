"""Static checks for the valuation-page screenshot import (v3.0.0).

Same OCR.space upload as the holdings import (shared compressOcrImage
+ POST /api/holdings/ocr), but the review table only keeps code + name
and confirming adds each fund to the watchlist via POST /api/watchlist.
Amounts/profits never enter the valuation page; new funds go into the
currently selected category, like the per-category quick add.
"""
import re
import unittest
from pathlib import Path

HTML = Path(__file__).resolve().parent.parent / "static" / "index.html"


class WatchlistOcrPageTestCase(unittest.TestCase):
    def setUp(self):
        self.page = HTML.read_text(encoding="utf-8")
        self.js = self.page[self.page.index("<script>"):self.page.index("</script>")]

    def _fn(self, name, end_marker=None):
        start = self.js.index(f"function {name}")
        end = self.js.index(end_marker, start) if end_marker else len(self.js)
        return self.js[start:end]

    # -- entry ----------------------------------------------------------
    def test_entry_button_beside_quick_add(self):
        self.assertIn('id="wl-ocr-btn"', self.page)
        row = self.page[self.page.index('id="cat-quick-add-btn"') - 120:self.page.index('id="wl-ocr-btn"') + 40]
        self.assertIn('class="secondary"', row)
        self.assertIn('id="cat-quick-add-btn"', row)
        self.assertIn("截图导入", row)

    # -- drawer ---------------------------------------------------------
    def test_drawer_and_upload_present(self):
        for fid in ("wl-ocr-overlay", "wl-ocr-file", "wl-ocr-pick",
                    "wl-ocr-filename", "wl-ocr-run", "wl-ocr-confirm",
                    "wl-ocr-rows", "wl-ocr-err", "wl-ocr-result"):
            self.assertIn(f'id="{fid}"', self.page)
        self.assertIn('accept="image/*"', self.page)
        self.assertIn("截图会上传到 OCR.space 识别", self.page)

    # -- review table: code + name only ---------------------------------
    def test_review_table_only_code_and_name(self):
        head = self.page[self.page.index('id="wl-ocr-overlay"'):self.page.index('id="wl-ocr-rows"')]
        self.assertIn("基金代码", head)
        self.assertIn("基金名称", head)
        for col in ("持有金额", "持有收益", "持有天数", "分红方式"):
            self.assertNotIn(col, head)
        render = self._fn("renderWlOcrRows", "async function confirmWlOcr")
        self.assertIn("已在自选", render)
        self.assertIn("in_watchlist", render)
        run = self._fn("runWlOcr", "function syncWlOcrAll")
        self.assertIn("addedCodes.has", run)
        for token in ("ocr-amount", "ocr-profit", "ocr-days", "ocr-div",
                      "market_value", "holding_days"):
            self.assertNotIn(token, render)
        self.assertIn("wl-ocr-all", self.page)

    # -- upload reuses the holdings OCR path ----------------------------
    def test_reuses_holdings_ocr_upload(self):
        run = self._fn("runWlOcr", "function syncWlOcrAll")
        self.assertIn("compressOcrImage", run)
        self.assertIn('"/api/holdings/ocr"', run)
        self.assertIn("FormData", run)
        self.assertIn("OCRSPACE_API_KEY", run)
        self.assertIn("ignored_names", run)
        self.assertIn("没认出以下基金", run)
        self.assertIn("没认出基金，请换张清晰的截图", run)

    # -- confirm adds to the watchlist, nothing else ---------------------
    def test_confirm_adds_to_watchlist(self):
        body = self._fn("confirmWlOcr", "async function deleteHoldRecord")
        self.assertIn('"/api/watchlist"', body)
        for key in ("fund_code", "fund_name", "category"):
            self.assertIn(key, body)
        self.assertIn("catTargetCategory", body)
        self.assertIn("loadEstimates", body)
        self.assertIn("失败行已保留", body)
        for token in ("market_value", "profit", "holding_days",
                      "dividend_mode", "/api/holdings\""):
            self.assertNotIn(token, body)

    # -- already-in-watchlist rows are badged and uncheckable ------------
    def test_already_in_watchlist_disabled(self):
        render = self._fn("renderWlOcrRows", "async function confirmWlOcr")
        self.assertIn("in_watchlist", render)
        self.assertIn("已在自选", render)
        self.assertIn("disabled", render)
        self.assertIn("addedCodes.has", self.js[self.js.index("async function runWlOcr"):self.js.index("function syncWlOcrAll")])

    # -- per-row delete button removed (2026-12-01) ----------------------
    def test_review_table_no_delete_button(self):
        render = self._fn("renderWlOcrRows", "async function confirmWlOcr")
        self.assertNotIn("data-wl-del", render)
        self.assertNotIn("删除", render)
        self.assertNotIn("data-wl-del", self.js)

    # -- review rows stack on phones like the holdings table ------------
    def test_review_table_stacks_on_phones(self):
        css = self.page[self.page.index(".ocr-table th"):]
        self.assertIn("@media (max-width: 560px)", css)
        self.assertIn(".ocr-table thead { display: none; }", css)
        self.assertIn("grid-template-columns: 28px 1fr 1fr", css)
        self.assertIn("#wl-ocr-rows td:nth-child(2) { grid-column: 2 / -1; }", css)
        render = self._fn("renderWlOcrRows", "async function confirmWlOcr")
        self.assertIn('data-label="基金代码"', render)


if __name__ == "__main__":
    unittest.main()
