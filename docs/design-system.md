# fund-valuation 全站设计规范 Design System v1.0

> 来源：Tristan 2026-11-30 定“一定要有个设计规范”；审计（22 项问题）由云电脑代码核查；规范稿由 ChatGPT 起草，对话 https://chatgpt.com/c/6b0ce97d-1490-83ea-b2d3-f4555dd3aa33
> 状态：规范稿待 Tristan 批。批后落进仓库 `docs/design-system.md`，再按六阶段逐项统一。**不升版本、不动业务逻辑，只统一样式。**

## 一、设计原则

1. 小字体、高信息密度，手机屏内展示更多有效信息。
2. 统一视觉语言：所有页面共享色板、字号、圆角、间距和组件 class，禁止单个页面随意创造样式。
3. 明确操作层级：一级仅代表当前页面最重要的操作，二级常规操作，三级轻量动作，选择器独立管理。
4. 功能与视觉一致：颜色代表固定含义，红涨绿跌不混淆，危险红只代表真正不可逆的操作，徽章统一浅底逻辑。
5. 移动端优先：触控尺寸足够，同行元素对齐，不以牺牲可操作性换取密度。

## 二、色板（CSS 变量，禁止业务组件直接新增近似色）

| Token | 色值 | 用途 |
|---|---|---|
| --primary | #2563EB | 一级按钮 |
| --primary-text | #1D4ED8 | 选择器选中态、蓝色文字 |
| --primary-bg | #DBEAFE | 选择器选中背景、浅蓝状态 |
| --primary-hover-bg | #BFDBFE | 浅蓝 hover |
| --primary-border | #93C5FD | 蓝色边界、焦点辅助 |
| --text-primary | #344054 | 正文、核心信息、主标题 |
| --text-secondary | #667085 | 次要文字、说明 |
| --text-muted | #98A2B3 | 弱提示、时间、占位信息 |
| --text-disabled | #D0D5DD | 禁用文字 |
| --bg-page | #F5F6F8 | 页面底色 |
| --bg-card | #FFFFFF | 卡片、弹窗、抽屉 |
| --bg-secondary | #F3F4F6 | 二级按钮、未选中选择器 |
| --bg-hover | #EEF2F6 | 列表 hover |
| --border / --border-subtle | #EAECF0 | 全部边框与分隔线 |
| --success / --success-bg | #07845B / #ECFDF3 | 成功、正常 |
| --warning / --warning-bg / --warning-border | #B45309 / #FFFBEB / #FDE68A | 警告 |
| --danger / --danger-bg / --danger-border | #DC2626 / #FEF2F2 / #FECACA | 不可逆危险操作、报错 |
| --info / --info-bg | #2563EB / #DBEAFE | 信息状态 |
| --up / --down / --flat | #C9362B / #07845B / #667085 | A 股涨跌（固定不变），仅用于涨跌表达，不作通用报错色 |

收敛掉的值：正文 #202939/#475467；背景灰 #F0F2F5/#F2F3F5/#F5F6F8 外的 5 种近似灰；琥珀 #D97706/#F59E0B；浅蓝 #EBF1FF/#EFF6FF/#EEF2FF；报错色与涨跌红分离（.err 改 #DC2626）。

## 三、字号与字重（收敛到 6 档）

| Token | 字号 | 字重 | 用途 |
|---|---|---|---|
| --fs-xs | 11px | 400/500 | 时间、极弱辅助信息 |
| --fs-sm | 12px | 400/500 | 次要文字、说明、空状态、徽章 |
| --fs-base | 13px | 400/500 | 全站默认正文、列表、基金名 |
| --fs-md | 14px | 500/600 | 按钮、卡片标题、重要数据标签 |
| --fs-lg | 16px | 600 | 页面标题、弹窗标题 |
| --fs-xl | 20px | 600 | 核心大数字 |

字重只用 400/500/600。大数字三档：20px/600（核心估值）、16px/600（卡片内次级统计）、13px/500（列表行内数据）。10.5/11.5/12.5px、17/19px 全部收敛掉。

## 四、间距与圆角

- 间距 4px 步进：4/8/12/16/20/24px。页面左右边距 12px（≤359px 时 8px）；模块上下间距 12px；卡片内 padding 12px；卡片间 margin-bottom 12px；卡片标题与内容 8px；列表行 padding 8px 12px；弹窗内容 16px；同行按钮间距 6px（2026-11-30 Tristan 纠正：按钮间隙统一 6px）。卡片间隙 12px 不变；空 .err 占位用 :empty 隐藏，不造成假间隙。不许再用 7/9/10/11px 当标准。
- 圆角：徽章 6px；按钮/输入框/选择器/下拉 8px；卡片/弹窗/抽屉 12px；16px 不作常规圆角（抽屉 .cat-drawer 从 16px 改 12px）。

## 五、按钮

- 一级：蓝底 #2563EB 白字，14px/600，高 44px，圆角 8px，水平 padding 16px，**常驻页面最多 1 个**（条件展开的编辑器/抽屉内可再有 1 个，如管理页通知编辑器内发布、估值页绑定横幅/分类抽屉内保存；2026-11-30 以估值页为准）。
- 二级：浅灰底 #F3F4F6 深字 #374151，14px/500，高 44px，圆角 8px。常规操作（刷新、编辑、绑定、添加、备份）。
- 三级：透明底，默认灰字 #6B7280（链接类才蓝字 #1D4ED8），13px/500，高 32px，圆角 8px，水平 padding 12px。轻量操作（移除、取消、展开、查看详情）。
- 危险：实心红 #DC2626 白字，14px/600，高 32px（弹窗内 44px），圆角 8px。**只给真正不可逆的删除**；恢复备份不算不可逆（恢复前自动备份），用普通确认。
- 选择器：三套同值，按场景分名，不合并（2026-11-30 以估值页为准）：.tab-btn（导航/详情/演变切换）、.chip（排行榜/详情窗口/刷新胶囊）、.cat-pill（分类）；全部高 32px，13px，圆角 8px；选中浅蓝底 #DBEAFE 蓝字 #1D4ED8，未选中浅灰底深字。≤359px 时横向滚动或折行，不许只缩 .tab-btn。（2026-12-01 排序切换「默认顺序 / 按涨跌幅」已删，.selector 与 .sort-toggle 随之删除，估值只留默认顺序。）
- 图标按钮：统一 32×32px，圆角 8px，图标 18px 灰色 #667085；密码眼睛 .pwd-toggle 例外 40×40，贴合 44px 输入框（见十九）。
- Mini：28px 淘汰，统一 32px 高、12px 字（.btn-secondary.btn-sm 或 .btn-tertiary）。
- **裸 button 禁令**：所有业务按钮必须显式声明 class（.btn-primary/.btn-secondary/.btn-tertiary/.btn-danger/.icon-btn/.tab-btn/.chip/.cat-pill），基础 button 只负责结构，不再默认一级蓝。

每页一级按钮归属：
| 页面 | 一级归属 |
|---|---|
| 排行榜 | 无；逐行添加改三级 |
| 搜索结果 | 无；添加改二级/三级 |
| 设置页 | 无固定一级（自动刷新胶囊点选即保存；各二级页面各一个一级提交） |
| 管理页 | 立即备份（唯一一级） |
| 估值页/持仓页（未来） | 按当前主任务定，可无一级 |

## 六、卡片

统一：白底、圆角 12px、padding 12px、margin-bottom 12px、边框 1px #EAECF0、默认无阴影；标题 14px/600、颜色 #344054，标题与内容间距 8px。.card/.fund-card/.ds-group/.evo-ver/.cat-drawer 共用此基础，只改内容布局。卡片标题层级：页面标题 16px/600，卡片/分组标题 14px/600，正文 13px，辅助说明 12px。

## 七、徽章与胶囊

- .badge 统一：12px/500，最小高 24px，圆角 6px，padding 4px 8px，**浅底 + 对应色文字**：信息 #DBEAFE/#1D4ED8、成功 #ECFDF3/#07845B、警告 #FFFBEB/#B45309、错误 #FEF2F2/#DC2626、中性 #F3F4F6/#667085。取消 .ds-badge 绿/红实心；5 处 999px 徽章全部改 6px。
- 选择器不是徽章，不用 .badge，用选择器 class（.tab-btn/.chip/.cat-pill，8px 圆角）。

## 八、输入框与下拉

- 输入框：高 44px（原 42px 改 44px，与按钮同行对齐），字号 16px（估值页实际值，防 iOS 聚焦自动缩放；2026-11-30 以估值页为准），圆角 8px，边框 1px #EAECF0，padding 12px，placeholder #98A2B3；聚焦边框 #2563EB，错误边框 #DC2626，禁用底 #F3F4F6。.select 保持 13px。
- 下拉新增 .select：高 44px，13px，圆角 8px，边框 #EAECF0，选项 padding 8px 12px，选中浅蓝底 #DBEAFE，hover #F3F4F6。

## 九、横幅与通知条

统一 .banner：padding 10px 12px，圆角 8px，字号 12px，行高 1.5，margin-bottom 12px。五种状态只换颜色：信息 #DBEAFE/#1D4ED8、成功 #ECFDF3/#07845B、警告 #FFFBEB/#B45309、错误 #FEF2F2/#DC2626、中性 #F3F4F6/#667085。估值页另有两条居中窄横幅（昨日缓存琥珀、数据流异常红，max-width 520px、居中、加粗）与标题栏通知条，同色系不同版式，保留（2026-11-30 以估值页为准）。

## 十、弹窗与 Toast（替代原生 confirm/alert）

- Modal：白底、圆角 12px、padding 16px、标题 16px/600、正文 13px/行高 1.6、按钮高 44px 间距 8px、最大宽 420px、手机端左右留 16px。取消二级；确认一级或二级；不可逆删除用危险红确认；恢复备份用蓝色确认（执行前已自动备份）。
- Toast：底 #344054 白字，12px，圆角 8px，padding 10px 12px，展示 2–3 秒，手机端底部安全区上方。只做轻量反馈。
- 替换规则：alert() → Toast 或 Modal；confirm() → 自定义 Confirm Modal；6 处原生调用全部替换。

## 十一、空状态与分隔线

- 空状态：列表空态用 .empty-state（12px、颜色 #98A2B3、padding 24px 12px、居中）；估值页行内空提示用 .muted（12px 弱灰，行内），两者同色同字号（2026-11-30 以估值页为准）。
- 分隔线统一 #EAECF0；行 padding 统一 8px 12px（原 7/9/10px 收敛）。

## 十二、响应式（小屏）

- 手机优先；不靠缩小字号和触控面积解决拥挤。
- 图标按钮统一 32×32（密码眼睛 .pwd-toggle 40×40 例外，见十九），普通按钮 44px，三级/选择器 32px，不因窄屏降低触控高度。
- 选择器 ≤359px 横向滚动或折行；卡片 360px 以下页面边距可 8px，卡片内 padding 仍 12px；表格优先列表化，必要时横向滚动；重要数字不压到 11px 以下。

## 十三、22 项审计问题逐条定稿

| # | 问题 | 定稿 |
|---|---|---|
| 1 | 排行榜 .rk-add 每行一级蓝 | 改 .btn-tertiary 或 .btn-secondary.btn-sm，32px，取消每行一级 |
| 2 | 搜索/快捷添加结果行一级按钮 | 统一 .btn-secondary.btn-sm 或 .btn-tertiary，取消 44px 一级 |
| 3 | 设置/管理页多个裸 button | 显式 .btn-secondary，每页仅留一个 .btn-primary |
| 4 | 涨跌红与危险红混用、恢复备份用 danger | 涨跌保留 --up #C9362B，危险 --danger #DC2626，恢复备份改普通确认 |
| 5 | .fc-remove 11px/24px | 改 .btn-tertiary，13px/32px/8px，默认灰字 |
| 6 | 图标按钮 40px 与密码眼睛 30px | 统一 .icon-btn 40×40px，8px，图标 18px |
| 7 | 5 处 999px 徽章 | 全改 .badge 6px；选择器改 .selector 8px |
| 8 | 卡片三套规格、抽屉 16px | 共用 12px 圆角、12px padding、12px 外间距 |
| 9 | 13 档字号、大数字三套 | 收敛 11/12/13/14/16/20px，大数字 13/16/20px |
| 10 | 次要灰三套、背景灰七套 | 文字 --text-secondary #667085、弱灰 --text-muted #98A2B3，背景 --bg-page #F5F6F8 等 |
| 11 | 琥珀六值、横幅三套 | 琥珀收敛 #B45309/#FFFBEB/#FDE68A；横幅统一 .banner |
| 12 | 浅蓝底四值 | 选中 --primary-bg #DBEAFE、hover #BFDBFE，删 #EBF1FF/#EFF6FF/#EEF2FF |
| 13 | 按钮五档高度 | 一级/二级 44px、图标 40px、选择器/三级 32px；淘汰 28px mini、24px 移除 |
| 14 | 四套选择器重复、窄屏 Tab 独缩 | 四套保留不合并（值完全相同，按场景分名；2026-11-30 以估值页为准），小屏统一滚动/折行 |
| 15 | .acct-act 48px/直角/透明 | 改 .btn-secondary 或 .btn-tertiary，44px/32px、8px |
| 16 | 输入框 42px、无 select 规范 | 输入框统一 44px，新增 .select |
| 17 | 原生 confirm/alert、抽屉 16px | 全替换自定义 Modal/Toast，抽屉圆角 12px |
| 18 | 分隔线双色、行 padding 7/9/10px | 边界统一 #EAECF0，行 padding 8px 12px |
| 19 | 空状态无统一 class | 新增 .empty-state，12px/--text-muted/24px 纵向 padding |
| 20 | 正文三色、卡片标题层级乱 | 正文 --text-primary #344054，卡片/分组标题 14px/600 |
| 21 | .badge 浅底与 .ds-badge 实心 | 统一 .badge 浅底逻辑，6px；取消实心徽章 |
| 22 | .err 与涨跌红混用 | .err 改 --danger #DC2626 |

## 十四、落地顺序（六阶段，先变量后组件再逐页）

1. **抽 CSS 变量**：在 `<style>` 最顶部建 :root，收敛色板/字号/间距/圆角/边框；先换全局背景、文字、边框、按钮、.err、.badge、.sub/.muted、输入框。不碰业务逻辑。
2. **统一按钮**：建 .btn/.btn-primary/.btn-secondary/.btn-tertiary/.btn-danger/.btn-sm/.icon-btn/.selector；裸 button 改基础结构；全局逐个补 class。先改排行榜、搜索结果、分类快捷添加、设置页、管理页、.acct-act、.fc-remove、.pwd-toggle。
3. **卡片、徽章、选择器**：.card 统一；.cat-drawer 改 12px；.badge 浅底 6px；.ds-badge/.ds-role/.admin-badge 已并入 .badge、.ds-group 已并入 .card（2026-11-30）；999px 逐一检查；四套选择器保留不合并（值同）。
4. **输入框、横幅、弹窗、空状态**：输入框 44px；新增 .select；统一 .banner；建 Modal/Toast 替换 6 处原生调用；建 .empty-state；统一分隔线与行 padding。
5. **字号、间距、层级**：搜 10.5/11.5/12.5px 归档；正文颜色、卡片标题、大数字 13/16/20px；行 padding 与模块间距统一 12px。
6. **全站验收**：无裸 button；常驻页面一级 ≤1 个（条件展开的编辑器内可再有 1 个）；排行榜/搜索添加不再一级蓝；图标按钮全 32×32（密码眼睛 .pwd-toggle 40×40 例外）；四套选择器值全同（按场景分名）；无普通组件 999px；卡片 12px/12px；徽章浅底；报错全 --danger；涨跌仍红涨绿跌；原生 confirm/alert 清零；空状态 .empty-state（列表）/.muted（行内）；颜色全进 Token；≤359px、360px、390px、430px 宽度正常。

## 十五、CSS 变量块（可直接抄进 `<style>` 最顶部）

```css
:root {
  --primary: #2563EB; --primary-text: #1D4ED8; --primary-bg: #DBEAFE;
  --primary-hover-bg: #BFDBFE; --primary-border: #93C5FD;
  --text-primary: #344054; --text-secondary: #667085;
  --text-muted: #98A2B3; --text-disabled: #D0D5DD;
  --bg-page: #F5F6F8; --bg-card: #FFFFFF;
  --bg-secondary: #F3F4F6; --bg-hover: #EEF2F6;
  --border: #EAECF0; --border-subtle: #EAECF0;
  --success: #07845B; --success-bg: #ECFDF3;
  --warning: #B45309; --warning-bg: #FFFBEB; --warning-border: #FDE68A;
  --danger: #DC2626; --danger-bg: #FEF2F2; --danger-border: #FECACA;
  --info: #2563EB; --info-bg: #DBEAFE;
  --up: #C9362B; --down: #07845B; --flat: #667085;
  --fs-xs: 11px; --fs-sm: 12px; --fs-base: 13px;
  --fs-md: 14px; --fs-lg: 16px; --fs-xl: 20px;
  --fw-normal: 400; --fw-medium: 500; --fw-semibold: 600;
  --space-1: 4px; --space-2: 8px; --space-3: 12px;
  --space-4: 16px; --space-5: 20px; --space-6: 24px;
  --radius-sm: 6px; --radius-md: 8px; --radius-card: 12px; --radius-lg: 16px;
  --btn-height: 44px; --btn-compact-height: 32px; --icon-btn-size: 32px;
  --selector-height: 32px; --input-height: 44px;
  --page-padding: 12px; --card-padding: 12px; --card-gap: 12px;
  --row-padding-y: 8px; --row-padding-x: 12px;
}
```

## 十六、规范文档放哪

仓库 `docs/design-system.md`（本次定稿全文）。以后新功能开发前、UI 修改前，先查它，优先复用已有 Token 和组件 class，禁止新增未定义的颜色、字号、间距、圆角及按钮变体。

## 十七、与已定方案的两处出入（待 Tristan 定）

1. ChatGPT 稿说“管理页一级是立即备份或发布通知，按当前核心任务确定”；管理页改版方案已定一级留给“立即备份”。**按管理页方案：只留立即备份。**
2. ChatGPT 稿说“设置页一级是保存账户信息”；设置页改版已定设置页本身无一级（自动刷新胶囊点选即保存，各二级页面各一个一级提交）。**按设置页改版：设置页本身无一级。**

## 十八、2026-11-30 以估值页为准的修正

任务“以估值页为标准统一全站样式”时，估值页实际现状与本规范初稿有出入的，按估值页改规范：

1. 选择器三套保留不合并（.tab-btn/.chip/.cat-pill，值完全相同，按场景分名；2026-12-01 排序切换删除后 .selector 随之删除）。
2. 输入框字号 16px（防 iOS 聚焦缩放），.select 保持 13px。
3. 横幅保留两条居中窄版（昨日缓存、数据流异常）与标题栏通知条。
4. 空状态分两种：列表空态 .empty-state，行内空提示 .muted。
5. 常驻页面一级最多 1 个；条件展开的编辑器/抽屉内可再有 1 个。
6. 徽章/分组 .ds-badge/.ds-role/.admin-badge 已并入 .badge，.ds-group 已并入 .card；用户分组用估值页 .group-title。
7. 子菜单切换行统一放进面板卡片顶部（演变/设置/管理一致）：.admin-subtabs 行 + .tab-btn，间隙 6px，不单独成卡；切换逻辑按 class 切换，行在各面板卡片内重复一份。

## 十九、2026-12-01 新增规则（Tristan 定）

1. 设置入口统一用滑块图标（sliders），不用齿轮：页头设置按钮、持仓卡片设置按钮、分类编辑按钮都用同一滑块图标。
2. 图标按钮统一 32×32 正方形、图标 18px：页头设置、分类编辑、持仓卡片、刷新共用同一尺寸；密码眼睛 .pwd-toggle 例外 40×40，贴合 44px 输入框。
3. 同一行里的文字、图标、按钮、数字垂直居中对齐，不上下错落；同行只有文字时按基线对齐（不同字号的文字共用一条基线才算对齐）。
