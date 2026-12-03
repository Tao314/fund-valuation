// Feature red dots + floating customer-service button (2026-12-03):
// - FAB: fixed bottom-right 48px circle, headset icon, red dot on the
//   top-right corner; lives inside #dash (hidden on the login page).
// - Feedback is its own view now (#view-feedback); the settings-page
//   row is gone; the admin feedback tab is untouched.
// - 390px geometry: FAB + dot stay inside the viewport; while the
//   version-update bar is up the FAB rides above it (body.has-update-bar)
//   so the bar's buttons stay clickable.
// - Footer has no buttons, so the FAB at rest cannot cover one.
// Run: node tests/test_feature_dots.js
"use strict";
const fs = require("fs");
const path = require("path");
const assert = require("assert");

const html = fs.readFileSync(path.join(__dirname, "..", "static", "index.html"), "utf8");

// -- FAB markup -------------------------------------------------------
assert(html.includes('class="fab" id="feedback-fab"'), "FAB button missing");
assert(html.includes('id="feedback-fab-dot"'), "FAB red dot missing");
assert(html.includes('class="feature-dot"'), "feature-dot class missing");
// inside #dash (hidden on login page), before the modal root
const dashIdx = html.indexOf('id="dash"');
const fabIdx = html.indexOf('id="feedback-fab"');
const modalIdx = html.indexOf('id="fv-modal-root"');
assert(dashIdx >= 0 && fabIdx > dashIdx && fabIdx < modalIdx,
  "FAB must sit inside #dash, before the modal root");

// -- CSS --------------------------------------------------------------
const fabCss = html.match(/\.fab \{[^}]*\}/);
assert(fabCss, ".fab CSS missing");
for (const rule of ["position: fixed", "right: 16px", "width: 48px",
                    "height: 48px", "border-radius: 50%", "z-index: 50",
                    "env(safe-area-inset-bottom"]) {
  assert(fabCss[0].includes(rule), `.fab CSS missing ${rule}`);
}
assert(!fabCss[0].includes("#DC2626"), "dot red must use var(--danger), not a raw hex");
const dotCss = html.match(/\.feature-dot \{[^}]*\}/);
assert(dotCss, ".feature-dot CSS missing");
for (const rule of ["width: 8px", "height: 8px", "border-radius: 50%",
                    "background: var(--danger)", "top: -3px", "right: -3px"]) {
  assert(dotCss[0].includes(rule), `.feature-dot CSS missing ${rule}`);
}
assert(html.includes("body.has-update-bar .fab"),
  "FAB lift rule for the update bar missing");
assert(html.match(/body\.has-update-bar \.fab \{[^}]*bottom: calc\(88px/),
  "FAB lift must clear the update bar (bottom 88px)");

// -- feedback is its own view; settings row is gone ------------------
assert(html.includes('id="view-feedback"'), "view-feedback missing");
assert(html.includes('id="feedback-panel"'), "feedback-panel missing");
assert(html.includes('id="feedback-back"'), "feedback back button missing");
assert(!html.includes('id="acct-feedback"'), "settings feedback row must be gone");
assert(!html.includes('id="acct-sub-feedback"'), "old settings feedback panel must be gone");
assert(html.includes('id="feedback-desc"'), "feedback form missing from the new view");
assert(html.includes('id="feedback-my-list"'), "my-tickets list missing from the new view");
// admin triage entry stays
assert(html.includes('data-admin-tab="feedback"'), "admin feedback tab must stay");
assert(html.includes('id="admin-feedback-list"'), "admin feedback list must stay");

// -- JS wiring --------------------------------------------------------
assert(html.includes('const FEATURE_DOTS = { feedback:'),
  "FEATURE_DOTS registry missing");
assert(html.includes('refreshFeatureDots()'),
  "refreshFeatureDots missing");
assert(html.includes('markFeatureSeen("feedback")'),
  "FAB click must mark the feature seen");
assert(html.includes('showView("feedback")'),
  "FAB click must open the feedback view");
assert(html.includes('showView(lastViewBeforeFeedback || "main")'),
  "feedback back button must return to the previous view");
assert(html.includes('if (name === "feedback") loadMyFeedback();'),
  "showView must load my tickets for the feedback view");
assert(html.includes('lastViewBeforeFeedback'),
  "lastViewBeforeFeedback tracker missing");
assert(!html.includes('lastViewBeforeSettings'),
  "lastViewBeforeSettings must be fully renamed");
assert(html.includes('startNoticeTimer();\n  refreshFeatureDots();'),
  "dots must load on login (showDash)");
assert(html.includes('document.body.classList.add("has-update-bar")'),
  "update bar must lift the FAB");
assert(html.includes('document.body.classList.remove("has-update-bar")'),
  "dismissing the update bar must drop the FAB back");

// -- 390px geometry ---------------------------------------------------
const VW = 390;
const fabRight = 16, fabSize = 48;
const fabLeft = VW - fabRight - fabSize;          // 326
const fabRightEdge = VW - fabRight;               // 374
assert(fabLeft >= 0 && fabRightEdge <= VW, "FAB must fit the 390px viewport");
const dotOverhang = 3, dotSize = 8;
const dotRightEdge = fabRightEdge + dotOverhang;  // 377
const dotTop = -dotOverhang;                      // above the button top
assert(dotRightEdge <= VW, "red dot must not run off the right edge at 390px");
assert(dotSize === 8, "dot must be 8px");
assert(dotTop < 0, "dot straddles the button corner (WeChat style)");

// -- footer at rest: no buttons for the FAB to cover ------------------
const footer = html.match(/<footer>[\s\S]*?<\/footer>/);
assert(footer, "footer missing");
assert(!footer[0].includes("<button"), "footer must have no buttons");

console.log("test_feature_dots.js: all assertions passed");
