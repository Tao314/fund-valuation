"""Static checks for the holdings page after the 2026-12-01 rework.

Entry is now amount / profit / days (no date / shares / cost / note
inputs, no add-buy-record button); holdings are independent of the
watchlist (no FUND_HAS_HOLDINGS anywhere in the page, no auto-join
copy); the page still has the holdings nav tab, summary card, add drawer
and the dividend-mode selector; tapping a card opens nothing (the card
sliders menu is the only entry for modify / delete). The evolution page
entry keeps its history but the v3.0.0 entry must also record the
rework.
"""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

HTML = Path(__file__).resolve().parent.parent / "static" / "index.html"
REPO_ROOT = Path(__file__).resolve().parent.parent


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

    def test_hold_add_category_selector(self):
        # the add/edit drawer has a category selector (holdings
        # categories + 未分组); it syncs from holdingsData.categories
        # and defaults to the fund's current group_id, and saving
        # calls PUT /api/holdings/{code}/category when it changed
        # (add mode: when a category is picked).
        self.assertIn('id="hold-add-cat-sel"', self.page)
        self.assertEqual(self._count('id="hold-add-cat-sel"'), 1)
        start = self.js.index("function syncHoldAddCatSel()")
        body = self.js[start:self.js.index("async function runHoldAddSearch", start)]
        self.assertIn("holdingsData.categories", body)
        self.assertIn("'<option value=\"\">未分组</option>'", body)
        self.assertIn("f.group_id", body)
        self.assertIn("sel.value = cats.includes(cur) ? cur : \"\";", body)
        self.assertIn("syncHoldAddCatSel();", self.js)
        start = self.js.index("async function saveHoldAdd()")
        body = self.js[start:self.js.index("/* ---- holdings screenshot import", start)]
        self.assertIn('const catSel = $("hold-add-cat-sel").value;', body)
        self.assertIn('const curCat = (curFund && curFund.group_id) || "";', body)
        self.assertIn('await api("/api/holdings/" + holdAddFund.code + "/category", { method: "PUT", body: JSON.stringify({ category: catSel }) });', body)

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

    def test_edit_prefills_confirmed_nav_figures(self):
        # The edit drawer must prefill from the confirmed-NAV figures,
        # never the estimate-based card figures: the editable profit
        # is anchored to the confirmed NAV, and the drawer says so.
        start = self.js.index("function openHoldAdd")
        body = self.js[start:self.js.index("function closeHoldAdd", start)]
        self.assertIn("f.confirmed_amount", body)
        self.assertIn("f.confirmed_profit", body)
        self.assertNotIn("f.market_value", body)
        self.assertNotIn("f.profit", body)
        self.assertIn('id="hold-add-nav-note"', self.page)
        self.assertIn("确认净值填写", self.js)
        self.assertIn("当日预估收益由系统计算，不可修改", self.js)

    def test_edit_repick_removed(self):
        # Edit fixes the fund: no 换一只 button or repick handler
        # anywhere on the page (add flow still picks via search).
        self.assertNotIn("换一只", self.page)
        self.assertNotIn("hold-add-repick", self.page)

    def test_card_tap_opens_no_drawer(self):
        # 2026-12-01: tapping a holdings card no longer opens the
        # detail drawer (its edit / delete / dividend actions duplicated
        # the card sliders menu); the drawer, its open/close helpers
        # and the per-record edit/delete are gone, and the card has no
        # click handler at all. Modify / delete live only in the
        # sliders menu (holdMenuEdit / deleteHoldFund); saving never
        # reopens anything.
        self.assertNotIn("openHoldDetail", self.js)
        self.assertNotIn("closeHoldDetail", self.js)
        self.assertNotIn("holdDetailCode", self.js)
        self.assertNotIn("holdAddReturnCode", self.js)
        self.assertNotIn("renderHoldRecords", self.js)
        self.assertNotIn("deleteHoldRecord", self.js)
        self.assertNotIn("hold-detail-overlay", self.page)
        self.assertNotIn('aria-label="持仓详情"', self.page)
        self.assertNotIn('id="hold-div-sel"', self.page)
        self.assertIn("请点卡片右上角滑块菜单修改", self.js)
        body = self.js[self.js.index("function holdCardHtml"):self.js.index("function closeHoldMenus")]
        self.assertNotIn('onclick="openHoldDetail', body)
        self.assertIn("holdMenuEdit(", body)
        self.assertIn("deleteHoldFund(", body)

    def test_drawer_markup_once(self):
        # Drawers share .cat-drawer and are identified by aria-label.
        # The detail drawer is gone (2026-12-01): only the add/edit
        # drawer remains, and its dividend selector is the only one.
        self.assertEqual(self._count('aria-label="添加持仓"'), 1)
        self.assertNotIn('aria-label="持仓详情"', self.page)
        self.assertEqual(self._count('id="hold-add-div-sel"'), 1)
        self.assertNotIn('id="hold-div-sel"', self.page)


    # -- category capsule bar (valuation-style, 2026-12-01) --------------
    def test_hold_cat_bar_present(self):
        self.assertIn('id="hold-cat-bar"', self.page)
        self.assertIn('class="cat-bar" id="hold-cat-bar"', self.page)
        self.assertIn('id="hold-cat-pills"', self.page)
        self.assertIn('class="cat-pills" id="hold-cat-pills"', self.page)
        self.assertIn('id="hold-cat-edit-btn"', self.page)
        self.assertIn('class="cat-edit-btn icon-btn" id="hold-cat-edit-btn"', self.page)
        self.assertIn('aria-label="编辑分类"', self.page)
        # the sliders button reuses the valuation bar's exact svg;
        # 2026-12-01 all settings entries share it, so the svg appears
        # 4x: two cat-edit buttons + header settings + hold-gear
        self.assertEqual(self._count('circle cx="9" cy="6" r="2" fill="#F3F4F6"'), 4)
        self.assertEqual(self._count('class="cat-edit-btn icon-btn"'), 2)

    def test_hold_cat_counts_from_group_id(self):
        # counts are holdings funds per category (group_id, not watchlist
        # category); pill order follows the holdings category list
        # (data.categories from GET /api/holdings), with a first-seen
        # fallback when the list is absent; every holdings category gets
        # a pill, even one with no holdings yet (count 0); 未分组 pill
        # only when some holding has no group_id.
        body = self.js[self.js.index("function renderHoldCatBar"):self.js.index('addEventListener("click"', self.js.index("function renderHoldCatBar"))]
        self.assertIn("const c = f.group_id ||", body)
        self.assertIn("const order = (data.categories || []).slice();", body)
        self.assertNotIn("filter(c => counts[c])", body)
        self.assertIn("if (c && !order.includes(c)) order.push(c);", body)
        self.assertIn('if (uncat) h += pill("", "未分组", uncat);', body)
        self.assertIn('pill(null, "全部", total);', body)
        self.assertIn("pill(c, c, counts[c] || 0);", body)
        self.assertIn('class="cat-pill', body)
        self.assertIn('<span class="n">', body)
        self.assertIn('"__ALL__"', body)

    def test_hold_cat_empty_category_shows_empty_state(self):
        # selecting a holdings category with no funds yet shows an
        # empty state instead of a blank list.
        start = self.js.index("function renderHoldings(data)")
        body = self.js[start:self.js.index("function toggleHoldGroup", start)]
        self.assertIn("if (!groups.length) { $(\"hold-groups\").innerHTML = '<div class=\"empty-state\">该分类下暂无持仓</div>'; return; }", body)

    def test_hold_cat_empty_selection_kept(self):
        # an empty category stays selected: the reset in renderHoldCatBar
        # only fires for categories missing from the full holdings list,
        # and the list now includes empty categories.
        body = self.js[self.js.index("function renderHoldCatBar"):self.js.index('addEventListener("click"', self.js.index("function renderHoldCatBar"))]
        self.assertIn("const order = (data.categories || []).slice();", body)
        self.assertIn('if (holdActiveCat !== null && holdActiveCat !== "" && !order.includes(holdActiveCat)) { holdActiveCat = null; saveHoldActiveCat(); }', body)
        self.assertIn('if (holdActiveCat === "" && !uncat) { holdActiveCat = null; saveHoldActiveCat(); }', body)

    def test_hold_cat_filter_applies_before_grouping(self):
        # renderHoldings renders the bar, then filters funds by
        # holdActiveCat before building groups; summary above stays
        # global and the grouped list never shows filtered-out groups.
        start = self.js.index("function renderHoldings(data)")
        body = self.js[start:self.js.index("function toggleHoldGroup", start)]
        self.assertIn("renderHoldCatBar(data);", body)
        self.assertIn('const visible = holdActiveCat === null ? funds : funds.filter(f => (f.group_id || "") === holdActiveCat);', body)
        self.assertLess(body.index("renderHoldCatBar(data);"),
                        body.index("const visible ="))
        self.assertLess(body.index("const visible ="),
                        body.index("visible.forEach(f =>"))
        self.assertIn('$("hold-sum-total").textContent', body)

    def test_hold_cat_state_separate_from_valuation(self):
        # holdings filter has its own state + storage key; tapping a
        # holdings pill must not touch the valuation activeCat, and
        # re-render is local (no refetch).
        self.assertIn("fv-hold-active-cat:", self.js)
        self.assertIn("let holdActiveCat = null;", self.js)
        start = self.js.index('addEventListener("click", e => {', self.js.index("function renderHoldCatBar"))
        body = self.js[start:self.js.index('("hold-cat-edit-btn")', start)]
        self.assertIn("holdActiveCat = k ===", body)
        self.assertNotIn("activeCat =", body)
        self.assertIn("renderHoldings(holdingsData);", body)
        self.assertNotIn("loadHoldings()", body)

    def test_hold_cat_edit_opens_drawer(self):
        # one category editor drawer overlay (same DOM as valuation),
        # but the holdings button opens it on the holdings list;
        # no second drawer markup, no copied management logic.
        self.assertIn('$("hold-cat-edit-btn").onclick = () => openCatDrawer("holdings");', self.js)
        self.assertEqual(self._count('id="cat-overlay"'), 1)
        # aria-label="编辑分类" is on both edit buttons + the one drawer
        # dialog; the drawer itself must still be exactly one.
        self.assertEqual(self._count('aria-label="编辑分类"'), 3)
        self.assertEqual(self._count('<div class="cat-drawer" role="dialog" aria-label="编辑分类">'), 1)
        self.assertEqual(self._count("function openCatDrawer"), 1)

    def test_hold_cat_drawer_holdings_separate(self):
        # holdings categories are a separate list: the drawer opens on
        # holdingsData.categories (never the valuation list), the
        # scope-filter patch is gone (no holdCatCounts, no
        # catDrawerVisible, no visible subsequence), and the draft is
        # reordered as one plain list. The valuation button keeps the
        # valuation scope and counts.
        self.assertIn('$("cat-edit-btn").onclick = () => openCatDrawer("valuation");', self.js)
        self.assertNotIn("holdCatCounts()", self.js)
        self.assertNotIn("catDrawerVisible", self.js)
        self.assertNotIn("visibleDraftIdxs", self.js)
        self.assertNotIn("moveVisible", self.js)
        self.assertNotIn("仅显示有持仓的分类", self.js)
        self.assertIn("function moveDraft(fromPos, toPos)", self.js)
        start = self.js.index("function openCatDrawer(source)")
        body = self.js[start:self.js.index("function closeCatDrawer", start)]
        self.assertIn('catDrawerSource = source === "holdings" ? "holdings" : "valuation";', body)
        self.assertIn("cats = (holdingsData && holdingsData.categories) || [];", body)
        self.assertIn("catDraftOrig = cats.map((name, i) => ({ key: \"c\" + i, name }));", body)
        self.assertIn("持仓分类与自选分类分开管理", body)
        self.assertIn('cat-all-count").textContent = total + "只";', body)
        # the draft renders the full list (no visible filter) and
        # reorder moves rows in the draft itself.
        start = self.js.index("function renderCatDraft()")
        body = self.js[start:self.js.index('("cat-draft-list").addEventListener("input"', start)]
        self.assertIn("catDraft.map((it, i) => {", body)
        self.assertNotIn("visibleDraftIdxs()", body)
        # a failed save rebuilds the draft in the same page scope.
        start = self.js.index('("cat-save-btn").onclick')
        body = self.js[start:self.js.index("function renderFunds", start)]
        self.assertIn("const names = catDraft.map(d => d.name.trim());", body)
        self.assertIn("openCatDrawer(catDrawerSource);", body)
        # the drawer count is set in exactly one place (openCatDrawer),
        # so no other holdings UI can pick up valuation counts.
        self.assertEqual(self._count(re.escape('cat-all-count").textContent')), 1)

    def test_hold_cat_drawer_uses_holding_categories_api(self):
        # save branches on the drawer source: holdings edits go to
        # /api/holding-categories* (delete / rename / create /
        # reorder), valuation edits still go to /api/categories*.
        start = self.js.index('("cat-save-btn").onclick')
        body = self.js[start:self.js.index("function renderFunds", start)]
        self.assertIn('const apiBase = holdSrc ? "/api/holding-categories" : "/api/categories";', body)
        self.assertIn('await api(apiBase + "/delete", { method: "POST", body: JSON.stringify({ name: o.name }) });', body)
        self.assertIn('await api(apiBase + "/rename", { method: "POST", body: JSON.stringify({ old: o.name, new: d.name }) });', body)
        self.assertIn('await api(apiBase, { method: "POST", body: JSON.stringify({ name: d.name }) });', body)
        self.assertIn('await api(apiBase + "/reorder", { method: "POST", body: JSON.stringify({ names }) });', body)

    def test_hold_cat_add_no_reveal(self):
        # the scope-filter patch (and its reveal-on-add workaround) is
        # gone: adding a name validates against the draft only, and a
        # duplicate errors the same way in both drawers.
        self.assertNotIn("catDrawerVisible", self.js)
        start = self.js.index('$("cat-add-btn").onclick')
        body = self.js[start:self.js.index('$("cat-new-name").addEventListener', start)]
        self.assertIn("validateCatName(name, catDraft.map(d => d.name))", body)
        self.assertNotIn("catDraft.find(d => d.name === name)", body)

    def test_hold_cat_bar_hidden_when_empty(self):
        start = self.js.index("function renderHoldings(data)")
        body = self.js[start:self.js.index("function toggleHoldGroup", start)]
        self.assertIn('$("hold-cat-bar").style.display = "none";', body)
        self.assertIn('$("hold-cat-bar").style.display = "";', body)

    def test_hold_cat_save_remap_and_refresh(self):
        # saving categories remaps the filter on rename (deleted ->
        # 全部) and reloads only the owning page: a holdings save
        # reloads holdings (never estimates), a valuation save reloads
        # estimates (never holdings) — the two lists no longer touch.
        start = self.js.index('("cat-save-btn").onclick')
        body = self.js[start:self.js.index("function renderFunds", start)]
        self.assertIn("holdActiveCat = kept ? kept.name : null;", body)
        self.assertIn("saveHoldActiveCat();", body)
        self.assertIn("activeCat = kept ? kept.name : null;", body)
        self.assertIn("saveActiveCat();", body)
        hold_branch = body[body.index('if (holdSrc) {'):body.index('} else {')]
        self.assertIn("await loadHoldings();", hold_branch)
        self.assertNotIn("loadEstimates()", hold_branch)
        val_branch = body[body.index('} else {'):body.index('} catch (e) {')]
        self.assertIn("await loadEstimates();", val_branch)
        self.assertNotIn("loadHoldings()", val_branch)

    # -- card settings menu (modify / delete, 2026-12-01) -----------------
    def test_hold_card_settings_menu_present(self):
        # every holdings card has a sliders button at top-right (inside
        # .fc-head) that toggles a small menu with 修改 / 删除; the
        # card itself has no click handler (the detail drawer is gone
        # since 2026-12-01), so the menu is the only entry.
        body = self.js[self.js.index("function holdCardHtml"):self.js.index("function closeHoldMenus")]
        self.assertIn('class="fund-card hold-card"', body)
        self.assertIn('class="icon-btn hold-gear"', body)
        self.assertIn('aria-label="设置"', body)
        self.assertIn("toggleHoldMenu(this)", body)
        self.assertIn("event.stopPropagation(); toggleHoldMenu", body)
        self.assertIn('class="hold-menu"', body)
        self.assertIn("holdMenuEdit(", body)
        self.assertIn("deleteHoldFund(", body)
        self.assertIn("修改", body)
        self.assertIn("删除", body)
        # sliders icon, same svg as the capsule-row .cat-edit-btn
        self.assertIn('<line x1="4" y1="6" x2="20" y2="6"/>', body)
        self.assertNotIn('<circle cx="12" cy="12" r="3"/>', body)
        # menu items must not bubble to the card either
        self.assertIn("event.stopPropagation(); holdMenuEdit(", body)
        self.assertIn("event.stopPropagation(); deleteHoldFund(", body)

    def test_hold_menu_toggle_single_open(self):
        start = self.js.index("function toggleHoldMenu")
        body = self.js[start:self.js.index("function holdMenuEdit", start)]
        self.assertIn("closeHoldMenus();", body)
        self.assertIn('menu.classList.add("open")', body)
        self.assertIn('menu.classList.contains("open")', body)
        # outside click / scroll closes the menu
        self.assertIn('!e.target.closest(".hold-menu")', self.js)
        self.assertIn('!e.target.closest(".hold-gear")', self.js)
        self.assertIn('window.addEventListener("scroll", closeHoldMenus, true);', self.js)

    def test_hold_menu_css(self):
        css = self.page[:self.page.index("<script>")]
        self.assertIn(".hold-card { position: relative; }", css)
        self.assertIn(".hold-card { cursor: default; }", css)
        self.assertIn(".hold-menu { position: absolute; top: 52px; right: 12px;", css)
        self.assertIn(".hold-menu.open { display: block; }", css)
        self.assertIn(".hold-menu-del { color: var(--danger); }", css)
        # menu items reuse .btn-tertiary (no new button style)
        self.assertIn(".hold-menu .btn-tertiary { display: block; width: 100%; text-align: left; }", css)

    def test_hold_menu_edit_opens_edit_drawer(self):
        start = self.js.index("function holdMenuEdit")
        body = self.js[start:self.js.index("async function deleteHoldFund", start)]
        self.assertIn('openHoldAdd("edit", code, f.records[0].id);', body)
        self.assertIn("closeHoldMenus();", body)
        self.assertIn("if (!f || !f.records || !f.records.length) return;", body)

    def test_hold_menu_delete_whole_fund(self):
        start = self.js.index("async function deleteHoldFund")
        body = self.js[start:self.js.index('document.addEventListener("click"', start)]
        # danger confirm first, then delete every record of the fund
        # through the existing per-record endpoint, then reload (which
        # re-renders the list and the capsule counts).
        self.assertIn('showConfirmModal({ title: "删除持仓"', body)
        self.assertIn("danger: true", body)
        self.assertIn("全部持仓记录", body)
        self.assertIn('await api("/api/holdings/" + r.id, { method: "DELETE" });', body)
        self.assertIn("await loadHoldings();", body)
        self.assertIn('showToast("已删除")', body)

    # -- missing NAV: pending holdings (2026-12-01) ----------------------
    def test_hold_card_shows_nav_missing_for_pending(self):
        # A pending card says 净值缺失，等待录入 in the NAV row (same
        # row pattern as 估值暂不可用) and -- for shares; market value
        # / profit / day already render -- when null.
        body = self.js[self.js.index("function holdCardHtml"):self.js.index("function closeHoldMenus")]
        self.assertIn("shares_pending", body)
        self.assertIn("净值缺失，等待录入", body)
        self.assertIn('pending ? "--" : f.total_shares', body)

    def test_hold_edit_prefills_pending_amount_profit(self):
        # Edit prefill falls back to the entered amount / profit for a
        # pending fund (confirmed figures still win once a NAV lands).
        start = self.js.index("function openHoldAdd")
        body = self.js[start:self.js.index("function closeHoldAdd", start)]
        self.assertIn("f.pending_amount", body)
        self.assertIn("f.pending_profit", body)

    def test_hold_nav_note_pending(self):
        # Pending edit: amount / profit / days stay editable, the note
        # says shares wait for the NAV; add mode says a no-NAV fund
        # can be saved now and backfilled later.
        start = self.js.index("function syncHoldAddNavNote")
        body = self.js[start:self.js.index("function showHoldPicked", start)]
        self.assertIn("暂无确认净值，份额待净值录入后计算", body)
        self.assertIn("暂无确认净值时可先保存，份额待净值录入后计算", body)

    def test_hold_summary_note_pending(self):
        # Summary note names the pending count; the valuation note
        # still covers the other funds.
        start = self.js.index("function renderHoldings(data)")
        body = self.js[start:self.js.index("function toggleHoldGroup", start)]
        self.assertIn("pending_fund_count", body)
        self.assertIn("只净值缺失，等待录入", body)

    # -- evolution page -------------------------------------------------
    def test_evolution_entry_records_rework(self):
        # 2026-12-01 version-entry rewrite: concise wording, no slashes,
        # no "去掉备注" (dropped as internal detail by the approved rewrite).
        self.assertIn("按金额、收益、天数录入", self.page)
        self.assertIn("持仓与自选独立", self.page)


class HoldingsOcrImportTestCase(unittest.TestCase):
    """Static checks for the holdings screenshot import (2026-12-01):
    entry button next to 添加持仓, upload + review drawer, per-row
    editable fields, client-side compression, error copy, batch
    create reusing POST /api/holdings."""

    def setUp(self):
        self.page = HTML.read_text(encoding="utf-8")
        self.js = self.page[self.page.index("<script>"):self.page.index("</script>")]
        self.readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")

    def test_ocr_entry_button_present(self):
        self.assertIn('id="hold-ocr-btn"', self.page)
        self.assertIn("截图导入", self.page)
        row = self.page[self.page.index('id="hold-add-btn"') - 120:self.page.index('id="hold-ocr-btn"') + 40]
        self.assertIn('class="secondary"', row)
        self.assertIn('id="hold-add-btn"', row)

    def test_ocr_drawer_and_upload_present(self):
        for fid in ("hold-ocr-overlay", "hold-ocr-file", "hold-ocr-pick",
                    "hold-ocr-filename", "hold-ocr-run", "hold-ocr-confirm",
                    "hold-ocr-rows", "hold-ocr-err", "hold-ocr-result"):
            self.assertIn(f'id="{fid}"', self.page)
        self.assertIn('accept="image/*"', self.page)
        self.assertIn("截图会上传到 OCR.space 识别", self.page)

    def test_ocr_review_table_fields(self):
        for head in ("基金代码", "基金名称", "持有金额", "持有收益", "持有天数", "分红方式"):
            self.assertIn(head, self.page)
        self.assertIn("现金分红", self.page)
        self.assertIn("红利再投", self.page)
        self.assertIn("已存在，导入将覆盖", self.js)
        self.assertIn("hold-ocr-all", self.page)

    def test_ocr_existing_rows_checked_and_overwrite(self):
        # 2026-12-01: rows for funds already held are checked by
        # default and import with overwrite=true; the badge says the
        # import will overwrite; the per-row 删除 button is gone
        # (unchecking the row is the way to skip it).
        render = self.js[self.js.index("function renderHoldOcrRows"):self.js.index("async function confirmHoldOcr")]
        self.assertIn("已存在，导入将覆盖", render)
        self.assertNotIn("已有持仓</span>", render)
        self.assertNotIn("data-ocr-del", render)
        self.assertNotIn("删除", render)
        self.assertNotIn("data-ocr-del", self.js)
        confirm = self.js[self.js.index("async function confirmHoldOcr"):self.js.index("/* ---- iOS keyboard")]
        self.assertIn("overwrite: r.has_holdings", confirm)
        run = self.js[self.js.index("async function runHoldOcr"):self.js.index("function syncHoldOcrAll")]
        self.assertIn("checked: true", run)
        self.assertIn("dividend_mode", run)
        sel_all = self.js[self.js.index('$("hold-ocr-all").onchange'):self.js.index('$("hold-ocr-rows").addEventListener("change"')]
        self.assertNotIn("has_holdings", sel_all)

    def test_new_fund_dividend_defaults_to_reinvest(self):
        # 2026-12-01: new funds default to 红利再投 (was 现金分红);
        # funds already held keep their current mode.
        self.assertIn('$("hold-add-div-sel").value = (f && f.dividend_mode) || "reinvest"', self.js)
        run = self.js[self.js.index("async function runHoldOcr"):self.js.index("function syncHoldOcrAll")]
        self.assertIn('div: (cur && cur.dividend_mode) || "reinvest"', run)

    def test_ocr_client_compress(self):
        for token in ("compressOcrImage", "createImageBitmap", "toBlob",
                      "2000", "0.85", "1048576"):
            self.assertIn(token, self.js)

    def test_ocr_small_files_sent_uncompressed(self):
        # 2026-12-01: a 314KB Alipay shot was recompressed needlessly
        # and OCR scrambled the blocks (profit 0, one fund lost), so
        # files under the cap go up untouched; only big files shrink.
        fn = self.js[self.js.index("async function compressOcrImage"):self.js.index("async function runHoldOcr")]
        self.assertIn("950", fn)
        self.assertIn("return file", fn)
        self.assertLess(fn.index("return file"), fn.index("createImageBitmap"))

    def test_ocr_review_table_stacks_on_phones(self):
        # Narrow screens: each review row becomes a stacked card, the
        # name shows in full, every field stays visible without
        # sideways scrolling; the cells carry small labels for the
        # hidden table header.
        css = self.page[self.page.index(".ocr-table th"):]
        self.assertIn("@media (max-width: 560px)", css)
        self.assertIn(".ocr-table thead { display: none; }", css)
        self.assertIn("td[data-label]::before", css)
        self.assertIn(".ocr-name { max-width: none;", css)
        # 2026-12-01: tidy 2-column grid card — name full width on its
        # own line, fields in equal columns, inputs full cell width so
        # 6-digit codes and 2-decimal amounts show in full.
        self.assertIn("grid-template-columns: 28px 1fr 1fr", css)
        self.assertIn(".ocr-table td:nth-child(3) { grid-column: 2 / -1;", css)
        self.assertIn(".ocr-table input, .ocr-table select { width: 100%;", css)
        self.assertIn("font-variant-numeric: tabular-nums", css)
        self.assertNotIn(".ocr-table tr { display: flex;", css)
        render = self.js[self.js.index("function renderHoldOcrRows"):self.js.index("async function confirmHoldOcr")]
        for label in ("基金代码", "持有金额（元）", "持有收益（元）", "持有天数", "分红方式"):
            self.assertIn('data-label="%s"' % label, render)

    def test_ocr_api_call_and_errors(self):
        self.assertIn('"/api/holdings/ocr"', self.js)
        self.assertIn("FormData", self.js)
        self.assertIn("OCRSPACE_API_KEY", self.js)
        self.assertIn("没认出基金，请换张清晰的截图", self.js)
        self.assertIn("ignored_names", self.js)
        self.assertIn("没认出以下基金", self.js)

    def test_ocr_batch_create_reuses_add_api(self):
        start = self.js.index("async function confirmHoldOcr")
        body = self.js[start:self.js.index("/* ---- iOS keyboard", start)]
        self.assertIn('"/api/holdings"', body)
        for key in ("fund_code", "market_value", "profit", "holding_days", "dividend_mode", "overwrite"):
            self.assertIn(key, body)
        self.assertIn("失败行已保留", body)

    def test_ocr_import_goes_to_active_category(self):
        # 2026-12-01: confirming a holdings screenshot import puts
        # the funds into the category currently selected on the
        # holdings page (same rule as the watchlist import); 全部 /
        # 未分组 means ungrouped, so no category call then.
        start = self.js.index("async function confirmHoldOcr")
        body = self.js[start:self.js.index("/* ---- iOS keyboard", start)]
        self.assertIn('const targetCat = holdActiveCat ? holdActiveCat : "";', body)
        self.assertIn('"/api/holdings/" + r.code + "/category"', body)
        self.assertIn("JSON.stringify({ category: targetCat })", body)
        self.assertIn("if (targetCat)", body)

    def test_ocr_import_shows_target_category(self):
        # The review step says which category the batch will land in.
        self.assertIn('id="hold-ocr-target"', self.page)
        self.assertIn("将导入到「", self.js)
        self.assertIn("」分类", self.js)
        self.assertIn("将导入到「未分组」", self.js)

    def test_ocr_import_category_set_after_create(self):
        # The category PUT runs after the create POST and before the
        # row is marked done, so overwrites (already-held funds) get
        # moved into the target category too; a failed PUT keeps the
        # row for retry instead of marking it done.
        start = self.js.index("async function confirmHoldOcr")
        body = self.js[start:self.js.index("/* ---- iOS keyboard", start)]
        post = body.index('"/api/holdings"')
        put = body.index("/category")
        done = body.index("r.done = true")
        self.assertLess(post, put)
        self.assertLess(put, done)

    def test_ocr_entry_recorded_in_version_notes(self):
        self.assertIn("截图导入", self.page)
        v3 = self.readme[self.readme.index("### v3.0.0"):self.readme.index("### v2.1.0")]
        self.assertIn("截图导入", v3)


if __name__ == "__main__":
    unittest.main()

# fmtYuanSigned is a one-liner: extract its line and run it in node.
FMT_NODE = r"""const fs = require("fs");
const html = fs.readFileSync(__HTML_PATH__, "utf8");
const s = html.indexOf("function fmtYuanSigned");
const line = html.slice(s, html.indexOf("\n", s));
eval(line);
const out = {
  neg: fmtYuanSigned(-9767.59),
  pos: fmtYuanSigned(528.86),
  zero: fmtYuanSigned(0),
  nul: fmtYuanSigned(null),
};
console.log(JSON.stringify(out));
"""


class TestFmtYuanSigned(unittest.TestCase):
    def test_negative_keeps_minus_sign(self):
        # Regression: 2026-12-01, a card showed floating P&L as
        # "¥9,767.59 -28.56%" -- the amount lost its minus sign while
        # the rate kept it. fmtYuanSigned took Math.abs(v) and only
        # prefixed "+" for positives.
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(FMT_NODE.replace("__HTML_PATH__", json.dumps(str(REPO_ROOT / "static" / "index.html"))))
            path = f.name
        try:
            env = dict(os.environ, TZ="Asia/Shanghai")
            r = subprocess.run(["node", path], capture_output=True, text=True, env=env, timeout=30)
        finally:
            os.unlink(path)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip())
        neg = out["neg"].replace(",", "")
        self.assertIn("-\u00a59767.59", neg)
        self.assertIn('class="down"', out["neg"])
        pos = out["pos"].replace(",", "")
        self.assertIn("+\u00a5528.86", pos)
        self.assertIn('class="up"', out["pos"])
        zero = out["zero"].replace(",", "")
        self.assertIn("\u00a50.00", zero)
        self.assertNotIn("+", zero)
        self.assertNotIn("-", zero)
        self.assertEqual(out["nul"], "--")
