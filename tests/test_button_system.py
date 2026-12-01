"""Design System v1.0 button + token contract (2026-11-30, supersedes the
2026-11-28 ChatGPT button scheme).

Static contract of the served page, no backend change:
- :root tokens (spec section 15); bare button is structural only
  (secondary look), never primary blue; explicit tiers .btn-primary
  (solid blue #2563EB/600/44px), .btn-secondary (gray #F3F4F6),
  .btn-tertiary (transparent gray, link-type blue), .btn-danger
  (solid red #DC2626, irreversible deletes only);
- selectors: four same-valued variants kept by scene, not merged
  (2026-11-30, valuation page is the standard): .tab-btn for nav /
  detail / evo tabs, .selector for sort, .chip for rank / detail
  windows / refresh capsules, .cat-pill for categories, .sort-toggle
  button; all 32px/13px, 8px rounded-square, unselected gray,
  selected light-blue var(--primary-bg) + blue var(--primary-text);
- icon buttons 40x40, 8px; pwd-toggle 40x40;
- .rk-add is secondary small (no per-row primary); .fc-remove is
  tertiary 13px/32px; inputs 44px; .badge light 12px/6px;
- no native confirm()/alert()/prompt() anywhere in the served page
  (custom Modal/Toast instead); no 999px radius in <style>;
- admin page has one always-visible primary (立即备份) plus one more
  inside the collapsed notice editor (发布); settings page
  itself has no primary (each account edit sub-page has one).

The served page is fetched with TestClient (temp DB, as in the other
frontend-marker tests); the real fund.db is never touched.
"""
import re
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


class TestButtonSystem(unittest.TestCase):
    def setUp(self):
        self.html = _served_html()

    def test_root_tokens(self):
        st = _style(self.html)
        for token in ("--primary: #2563EB;", "--primary-bg: #DBEAFE;",
                      "--text-primary: #344054;", "--text-secondary: #667085;",
                      "--text-muted: #98A2B3;", "--bg-page: #F5F6F8;",
                      "--border: #EAECF0;", "--danger: #DC2626;",
                      "--success: #07845B;", "--warning: #B45309;",
                      "--fs-xs: 11px;", "--fs-xl: 20px;",
                      "--radius-sm: 6px;", "--radius-md: 8px;",
                      "--radius-card: 12px;"):
            self.assertIn(token, st, token)

    def test_tiers(self):
        h = self.html
        # bare button is structural only: secondary look, never primary blue
        self.assertIn("button { padding: 9px 16px; border: 0; border-radius: 8px; "
                      "background: var(--bg-secondary); color: #374151; font-size: 14px; "
                      "font-weight: 500;", h)
        self.assertIn(".btn-primary { background: var(--primary); color: #fff; font-weight: 600; }", h)
        self.assertIn(".btn-secondary { background: var(--bg-secondary); color: #374151; font-weight: 500; }", h)
        self.assertIn(".btn-tertiary { background: transparent; color: var(--text-secondary); font-size: 13px;", h)
        self.assertIn(".btn-danger { background: var(--danger); color: #fff; font-size: 14px; font-weight: 600;", h)
        self.assertIn("button.secondary { background: var(--bg-secondary); color: #374151;", h)
        self.assertIn("button.tertiary { background: transparent; color: var(--text-secondary);", h)
        self.assertIn("button.tertiary.link { color: var(--primary-text); }", h)
        self.assertIn("button.danger { background: var(--danger); color: #fff;", h)
        self.assertIn("button:focus-visible { outline: 2px solid var(--primary);", h)

    def test_selectors_light_blue_8px(self):
        h = self.html
        self.assertIn(".selector { height: 32px; min-height: 32px;", h)
        self.assertIn(".selector.active { background: var(--primary-bg); color: var(--primary-text); }", h)
        for rule in (".tab-btn.active { background: var(--primary-bg); color: var(--primary-text);",
                     ".chip.active { background: var(--primary-bg); color: var(--primary-text);",
                     ".cat-pill.active { background: var(--primary-bg); color: var(--primary-text);",
                     ".sort-toggle button.active { background: var(--primary-bg); color: var(--primary-text);"):
            self.assertIn(rule, h, rule)
        for rule in (".tab-btn {", ".chip {", ".cat-pill {", ".sort-toggle button {"):
            start = h.index(rule)
            self.assertIn("border-radius: 8px;", h[start:start + 400], rule)

    def test_no_mini_danger_conflict(self):
        self.assertNotIn("mini danger", self.html)
        self.assertIn("button.mini.danger { background: var(--danger);", self.html)

    def test_no_green_in_button_chrome(self):
        h = self.html
        self.assertNotIn("border-color: #07845B", h)
        self.assertNotIn("#D9E4DC", h)
        self.assertNotIn("background: #FBFDFC", h)
        # search-result disabled must read as disabled, not selected
        self.assertIn(".search-results button:disabled { background: var(--bg-hover); "
                      "color: var(--text-muted); }", h)

    def test_tertiary_instances(self):
        h = self.html
        self.assertIn('<button class="tertiary link" id="auth-forgot">', h)
        self.assertIn('<button class="tertiary link" id="auth-switch">', h)
        self.assertIn('<button class="btn-tertiary" id="notice-clear-btn">', h)
        self.assertIn('<button class="tertiary" id="logout-btn"', h)
        self.assertIn('<button class="tertiary" id="cat-drawer-close"', h)

    def test_settings_subpage_primaries(self):
        h = self.html
        # v2.1.0 settings redesign: no primary button on the settings
        # page itself — the three edits are list rows opening sub-pages,
        # each with one primary submit.
        self.assertIn('<button class="btn-primary" id="change-username-btn">改用户名</button>', h)
        self.assertIn('<button class="btn-primary" id="change-password-btn">修改密码</button>', h)
        self.assertIn('<button class="btn-primary" id="set-bind-btn">绑定邮箱</button>', h)
        self.assertNotIn('id="save-refresh-btn"', h)

    def test_sort_toggle_uses_selector_class(self):
        h = self.html
        self.assertIn('$("sort-default").className = "selector" + (mode === "default" ? " active" : "");', h)
        self.assertNotIn('className = "secondary" + (mode', h)

    def test_icon_buttons_square_gray(self):
        h = self.html
        self.assertIn("#refresh-btn { width: 40px; height: 40px;", h)
        # 2026-12-01: capsule-row sliders button is 40x32 to match
        # .cat-pill (32px); only header/refresh .icon-btn stays 40x40
        self.assertIn(".cat-edit-btn { flex: none; width: 40px; height: 32px; min-height: 32px;", h)
        # round icon button is gone (50% radius survives only on status dots)
        start = h.index(".cat-edit-btn {")
        self.assertIn("border-radius: 8px;", h[start:start + 300])
        self.assertIn("width: 40px; height: 40px; min-height: 40px;", h[h.index(".pwd-toggle {"):h.index(".pwd-toggle {") + 300])

    def test_cat_edit_btn_matches_pill_height(self):
        # 2026-12-01: the sliders button in the capsule row must sit
        # level with the pills; .cat-pill is 32px tall in code.
        h = self.html
        self.assertIn(".cat-pill { flex: none; min-height: 32px; height: 32px;", h)
        self.assertIn(".cat-edit-btn { flex: none; width: 40px; height: 32px; min-height: 32px;", h)

    def test_rank_add_is_secondary_small(self):
        h = self.html
        self.assertIn(".rk-add { flex: none; min-height: 32px; height: 32px;", h)
        self.assertIn("background: var(--bg-secondary); color: #374151; font-weight: 500;", h)
        self.assertNotIn(".rk-add { flex: none; min-height: 28px;", h)

    def test_no_native_dialogs(self):
        h = self.html
        self.assertNotIn("confirm(", h)
        self.assertNotIn("alert(", h)
        self.assertNotIn("prompt(", h)
        self.assertIn("showConfirmModal(", h)
        self.assertIn("showToast(", h)
        self.assertIn('id="fv-modal-root"', h)

    def test_no_999px_in_style(self):
        self.assertNotIn("999px", _style(self.html))

    def test_badge_input_drawer(self):
        st = _style(self.html)
        self.assertIn(".badge { display: inline-block; background: var(--info-bg); color: var(--primary-text); font-size: 12px;", st)
        self.assertIn("min-height: 44px; }", st)  # inputs 44px
        self.assertIn(".cat-drawer { background: var(--bg-card);", st)
        self.assertIn("border-radius: 12px 12px 0 0;", st)
        self.assertIn(".empty-state { font-size: 12px; color: var(--text-muted);", st)
        self.assertIn(".banner.info { background: var(--info-bg);", st)

    def test_admin_single_primary(self):
        h = self.html
        admin = h[h.index('id="view-admin"'):h.index('id="view-settings"')]
        self.assertEqual(admin.count("btn-primary"), 2)  # 立即备份 + 通知编辑器内发布
        self.assertIn('<button class="btn-primary" id="backup-now-btn">立即备份</button>', admin)
        self.assertIn("每天 01:00 自动备份", admin)
        self.assertNotIn("每天 0 点", admin)
        self.assertNotIn("prewarm-progress", admin)
        self.assertIn('id="admin-panel-users"', admin)
        self.assertIn('id="admin-panel-status"', admin)
        for marker in ('id="admin-user-search"', 'id="admin-user-list"',
                       'id="backup-upload-btn"', 'id="opslog-type"',
                       'id="notice-history-toggle"'):
            self.assertIn(marker, admin, marker)
        # RESTORE typed-confirm lives in the restore modal JS
        self.assertIn('requireInput: "RESTORE"', h)

    def test_evo_tabs_inside_content_card(self):
        # 2026-11-30 Tristan: no separate card for the evo switch; the
        # two buttons sit at the top of each content card (above the
        # title), same .tab-btn style, gap 6px. The row is duplicated in
        # both panels, so it is toggled by class, never by duplicate id.
        h = self.html
        self.assertNotIn('id="evo-tabs"', h)
        self.assertNotIn('id="evo-tab-algo"', h)
        self.assertNotIn('id="evo-tab-soft"', h)
        # No standalone card between view-evo and evo-algo.
        head = h[h.index('id="view-evo"'):h.index('id="evo-algo"')]
        self.assertNotIn('<div class="card">', head)
        # One row in each panel's first card: 2 copies of each button.
        self.assertEqual(h.count('data-evo-tab="algo"'), 2)
        self.assertEqual(h.count('data-evo-tab="soft"'), 2)
        self.assertIn('class="tab-btn evo-tab active" data-evo-tab="algo"', h)
        self.assertIn('class="tab-btn evo-tab active" data-evo-tab="soft"', h)
        self.assertNotIn('class="chip', h[h.index('id="view-evo"'):h.index('id="evo-algo"') + 2000])
        self.assertIn('document.querySelectorAll(".evo-tab").forEach(b => b.classList.toggle("active", b.dataset.evoTab === which));', h)
        # Tabs sit inside the card, before the panel title.
        algo = h[h.index('id="evo-algo"'):h.index('TrueNAV 算法</h3>')]
        self.assertIn('class="admin-subtabs"', algo)
        soft = h[h.index('id="evo-soft"'):h.index('软件版本演变</h3>')]
        self.assertIn('class="admin-subtabs"', soft)

    def test_unified_styles_valuation_standard(self):
        # 2026-11-30: every page unified to the valuation page as it
        # actually is (not the spec draft). Rank explain box is the
        # neutral banner; flow rows match rank rows; settings account
        # rows use tokens; admin list rows use 8px 0 like rank rows;
        # duplicate badge/group definitions are gone (single .badge /
        # .card); evo headings use the valuation title color/weight.
        h = self.html
        st = _style(h)
        self.assertIn(".rk-explain { font-size: 12px; color: var(--text-secondary); background: var(--bg-secondary); border: 0;", st)
        self.assertIn("padding: 10px 12px; line-height: 1.5; margin: 0 0 12px; }", st)
        self.assertIn(".rk-note { font-size: 12px; color: var(--text-muted); line-height: 1.5; margin: 0 0 8px; }", st)
        self.assertIn(".flow-row .rk-num { flex: none; width: 28px; text-align: center; font-size: 14px; font-weight: 600; color: var(--text-muted); }", st)
        self.assertIn(".flow-row .rk-num.top { color: var(--primary); font-weight: 700; font-size: 16px; }", st)
        self.assertIn(".flow-row .rk-sub { font-size: 11px; color: var(--text-muted); margin-top: 1px; }", st)
        self.assertNotIn("#111827", st)
        self.assertNotIn("#202939", h)
        self.assertIn(".acct-row > span:first-child { color: var(--text-secondary);", st)
        self.assertIn(".acct-row > span:last-child { color: var(--text-primary);", st)
        self.assertIn(".admin-user-row { display: flex; align-items: center; gap: 8px; padding: 8px 0;", st)
        self.assertIn(".log-row { display: flex; align-items: baseline; gap: 8px; padding: 8px 0;", st)
        for gone in (".ds-badge", ".ds-role", ".ds-group {", ".admin-badge {",
                     ".au-group {", ".ev-cur {", ".ev-todo {"):
            self.assertNotIn(gone, h, gone)
        self.assertIn(".evo-ver .ev-name { font-size: 14px; font-weight: 600; color: var(--text-primary); }", st)
        self.assertIn(".evo-soft .es-ver { flex: none; width: 52px; font-weight: 600;", st)
        self.assertIn('<span class="badge success">当前</span>', h)
        self.assertIn('<span class="badge neutral">已放弃</span>', h)
        self.assertIn('<span class="badge ${badgeCls}">', h)
        self.assertIn('<span class="badge">管理员</span>', h)
        self.assertIn('class="group-title"', h)

    def test_row_gaps_unified_6px(self):
        # Nav row, sort row, category capsule row, chip rows, detail tabs
        # and admin subtabs all use 6px between buttons (2026-11-30
        # Tristan: all button gaps 6px); the header username / sliders row
        # (.header-user) is also 6px (2026-12-01 header change).
        st = _style(self.html)
        self.assertIn(".toolbar-row1 { display: flex; align-items: center; gap: 6px;", st)
        self.assertIn(".toolbar-row2 { display: flex; align-items: center; gap: 6px;", st)
        self.assertIn(".toolbar-row2 .sort-toggle { display: flex; gap: 6px;", st)
        self.assertIn(".cat-bar { display: flex; align-items: center; gap: 6px;", st)
        self.assertIn(".cat-pills { display: flex; gap: 6px;", st)
        self.assertIn(".dt-tabs { display: flex; gap: 6px;", st)
        self.assertIn(".chip-row { display: flex; gap: 6px;", st)
        self.assertIn(".admin-subtabs { display: flex; gap: 6px;", st)
        self.assertNotIn(".toolbar-row1 { gap: 5px;", st)
        self.assertNotIn(".toolbar-row1 { gap: 4px;", st)
        self.assertNotIn(".toolbar-row1 { display: flex; align-items: center; gap: 8px;", st)

    def test_header_username_and_settings_button(self):
        # 2026-12-01: username moved out of the nav card into the shared
        # sticky header, right side, followed by a settings sliders button;
        # title, username and sliders button share the header row and are vertically
        # centered. Username appears exactly once in the whole page.
        h = self.html
        st = _style(h)
        header = h[h.index("<header>"):h.index("</header>")]
        self.assertIn('<span id="userbox"></span>', header)
        self.assertIn('class="icon-btn" id="header-settings-btn"', header)
        self.assertIn("<svg", header[header.index("header-settings-btn"):])
        # 2026-12-01: all settings entries use the sliders icon, not gear
        self.assertIn('<line x1="4" y1="6" x2="20" y2="6"/>', header[header.index("header-settings-btn"):])
        self.assertNotIn('<circle cx="12" cy="12" r="3"/>', header)
        self.assertIn('$("header-settings-btn").onclick = () => showView("settings");', h)
        self.assertIn(".header-user { display: inline-flex; align-items: center; gap: 6px;", st)
        # username style unchanged: blue, 600, 13px, ellipsis
        self.assertIn("#userbox { flex: none; max-width: 35vw; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--primary); font-weight: 600; font-size: 13px;", st)
        self.assertEqual(h.count('id="userbox"'), 1)
        # toolbar card no longer carries the username
        toolbar = h[h.index('class="card toolbar-card"'):h.index('id="view-main"')]
        self.assertNotIn("userbox", toolbar)
        self.assertNotIn("user-wrap", h)

    def test_nav_settings_tab_removed_single_entry(self):
        # 2026-12-01: settings moved to the header sliders button; the nav "设置"
        # tab is a duplicate entry and must be gone. Settings page itself
        # stays reachable only via the header sliders button.
        h = self.html
        self.assertNotIn("nav-settings", h)
        # five nav tabs remain: 估值/持仓/排行榜/演变/管理
        for tab_id in ("nav-main", "nav-holdings", "nav-rank", "nav-evo", "nav-admin"):
            self.assertIn('id="%s"' % tab_id, h)
        # settings view still reachable via the header sliders button only
        self.assertIn('$("header-settings-btn").onclick = () => showView("settings");', h)
        self.assertIn('$("view-settings").style.display = name === "settings" ? "" : "none";', h)

    def test_card_gap_unified_12px(self):
        # Card-to-card gap is 12px everywhere (.card/.fund-card
        # margin-bottom 12px); empty .err placeholders must not occupy
        # space, otherwise admin/settings get a phantom ~32px gap between
        # the toolbar card and the first card below it.
        st = _style(self.html)
        self.assertIn("margin-bottom: 12px;", st)
        self.assertIn(".err:empty { display: none; }", st)


    def test_same_row_vertical_centering_2026_12_01(self):
        # 2026-12-01: every same-row mix of text / icon / button / number
        # is vertically centered (align-items: center), no staggering.
        # Card head (fund name + 20px change + 32px remove; holdings name +
        # 40px sliders button) was flex-start; module head and evolution
        # version head (heading + 24px badge) were baseline.
        st = _style(self.html)
        self.assertIn(".fund-card .fc-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }", st)
        self.assertIn(".mod-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }", st)
        self.assertIn(".evo-ver .ev-top { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }", st)
        for rule in (
            ".admin-subtabs { display: flex; gap: 6px; margin-bottom: 10px; flex-wrap: wrap; align-items: center; }",
            ".ss-stat { display: flex; justify-content: space-between; gap: 8px; font-size: 13px; padding: 8px 0; border-bottom: 1px solid var(--border); min-width: 0; align-items: center; }",
            ".ft-row { display: flex; justify-content: space-between; gap: 8px; font-size: 12px; color: var(--text-secondary); padding: 8px 0; border-bottom: 1px solid var(--border); min-width: 0; align-items: center; }",
            ".dt-tabs { display: flex; gap: 6px; margin: 12px 0 10px; align-items: center; }",
            ".dt-times { display: flex; justify-content: space-between; font-size: 11px; color: var(--text-muted); padding-top: 2px; align-items: center; }",
            ".dt-legend { font-size: 12px; color: var(--text-secondary); display: flex; gap: 14px; flex-wrap: wrap; margin: 4px 0 6px; align-items: center; }",
            ".dt-row { display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid var(--border); font-size: 13px; color: var(--text-primary); align-items: center; }",
            ".toolbar-row2 .sort-toggle { display: flex; gap: 6px; flex: none; align-items: center; }",
            ".chip-row { display: flex; gap: 6px; overflow-x: auto; padding-bottom: 4px; margin-bottom: 6px; scrollbar-width: none; align-items: center; }",
            ".hold-sum-side .hold-sum-row { display: flex; justify-content: space-between; gap: 12px; font-size: 12px; color: var(--text-secondary); margin-top: 2px; align-items: center; }",
            ".fv-modal-actions { display: flex; gap: 8px; justify-content: flex-end; margin-top: 16px; align-items: center; }",
            ".admin-user-row .au-actions { display: inline-flex; gap: 6px; flex: none; vertical-align: middle; margin-left: 4px; align-items: center; }",
        ):
            self.assertIn(rule, st, rule)
        # pure-text rows stay baseline: mixed-size text shares one
        # baseline, which is what "aligned" means for text.
        self.assertIn(".fund-card .fc-row { display: flex; justify-content: space-between; align-items: baseline;", st)
        self.assertIn(".log-row { display: flex; align-items: baseline; gap: 8px; padding: 8px 0;", st)
        self.assertIn(".hold-rec .hold-rec-line { display: flex; justify-content: space-between; gap: 8px; align-items: baseline; }", st)
        # the three new rules are in the design spec (section 19)
        spec = (Path(__file__).resolve().parent.parent / "docs" / "design-system.md").read_text(encoding="utf-8")
        self.assertIn("设置入口统一用滑块图标", spec)
        self.assertIn("与胶囊同行的图标按钮高度与胶囊一致", spec)
        self.assertIn("垂直居中对齐，不上下错落", spec)


if __name__ == "__main__":
    unittest.main()
