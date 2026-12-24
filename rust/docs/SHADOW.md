# fund Rust 影子双跑与切流方案（只写方案，未部署）

状态：第 4 块收尾时点。端点 80/80、金标逐字段零差异（见 PLAN）。
本文是部署/验收/切流/回滚的操作方案；任何一步执行前需 Tristan 批准，
尤其开启真实上游、写共享 DB、切流。密钥只写环境变量名，不写值。

## 1. 部署位置与形态

- 机器：与 Python 同机 sj2（同 DB、同上游出口，parity 才可比）。
- 目录：独立目录放 Rust 二进制（如 `/opt/fund-valuation-rs/`），
  不覆盖 Python 代码目录；`STATIC_DIR` 指向现有 `static/`（前端原样）。
- 端口：影子期 `HOST=127.0.0.1 PORT=8001`，不对外、不进反代；
  Python 继续 8000 对外。切流时 Rust 接管 8000（见 §7）。
- DB：`FUND_DB` 指向生产 `fund.db` 绝对路径。影子默认只读打开
  （SQLITE_OPEN_READ_ONLY），写连接不打开（见 §2 开关组合）。
- 进程：独立 systemd unit（影子期手动启停即可），日志单独文件，
  与 Python 日志分开；重启策略 on-failure，内存/CPU 用
  systemd 或 `ps` 采样记录，与 Python 基线（RSS 162MB、CPU 均值
  3.9%、启动约 5s）同口径对比。
- 环境变量（名）：`HOST/PORT/FUND_DB/STATIC_DIR/EMAIL_AUTH`、
  三开关（§2）、`FUYAO_API_KEY/EM_SUGGEST_TOKEN/OCRSPACE_API_KEY`、
  `SMTP_HOST/PORT/USER/PASS/FROM/SSL`、`FEEDBACK_DIR/FUND_BASE_DIR`、
  可选 `FUND_SILENCE_STATE_PATH`（影子期静默状态走文件不写 DB）、
  `FUND_UPSTREAM_SILENCE_OFF`（默认不设，与 Python 同口径）。
  注意：Python 的 suggest token 内嵌源码，Rust 必须由
  `EM_SUGGEST_TOKEN` 提供，缺失时联接/secid 抓取解析降级。

## 2. 共享 DB 读写分工与开关组合（防双写/双打上游）

三开关默认全关：`FUND_WRITE_ENABLE`（业务写+抓取回写+心跳落库）、
`FUND_BG_ENABLE`（后台轮转/预热/prune/榜单/备份等）、
`FUND_UPSTREAM_ENABLE`（真实上游；关时适配层记账前抑制，零调用）。

| 阶段 | WRITE | BG | UPSTREAM | DB | 说明 |
|---|---|---|---|---|---|
| A 影子只读（默认） | 0 | 0 | 0 | 共享只读 | 只读缓存计算；写接口 503、心跳不落库；零上游 |
| B 影子上游比对（限时批准） | 0 | 0 | 1 | 共享只读 | 按需抓取进内存不回写；与 Python 双打上游，须限时长/限账号 |
| C 写路径演练 | 1 | 0/1 | 0/1 | **副本 DB** | 绝不在共享生产 DB 上开 WRITE 演练 |
| D 切流后 | 1 | 1 | 1 | 共享（Rust 独占） | Python 已停（见 §7），三开关全开 |
| 禁止 | 1 | 1 | 1 | 共享且 Python 在跑 | 双写+双后台+双上游：分钟点/榜单/备份/心跳统计/静默状态互相覆盖，上游预算翻倍有封禁风险 |

- B 阶段预算注意：上游登记表预算/熔断是进程内状态，两进程各算
  一份，合计可达登记预算 2 倍；东财 push2 静默状态 Rust 走
  `FUND_SILENCE_STATE_PATH` 文件，与 Python DB 内状态可能不一致，
  比对时记录。B 阶段只在盘中短窗、单账号比对，跑完关 UPSTREAM。
- A 阶段差异预期：Rust 只读 DB 缓存、无实时报价刷新，估值可能
  比 Python 旧一拍；这是时序差异不是逻辑差异，分类方法见 §4。

## 3. 流量比对方法

脚本：`rust/scripts/shadow_compare.py`（只读 GET，不打印 token）。

```bash
# SESSION 为已登录会话 cookie 值（从浏览器取，不进代码/日志/报告）
SESSION=<token> python3 rust/scripts/shadow_compare.py \
  http://127.0.0.1:8000 http://127.0.0.1:8001
```

- 覆盖：config/me/estimates/history-today/rank 五榜+资金流三榜，
  逐端点状态码+字段 diff（浮点容差 1e-9，跳过 age_s/started_at/
  eta_seconds 等易变字段）。退出码非 0 = 有差异。
- 登录态：两边同 DB 同 session 表，同一 cookie 两边都认；
  用 Tristan 本人账号或专用比对账号（自选/持仓覆盖普通/QDII/
  MRF/债基/联接/FOF 各至少一只，比对才有代表性）。
- 节奏：盘中每 30–60 分钟跑一轮并存档输出（日期+时段命名），
  盘前/午休/收盘后/晚间美股时段各至少一轮；B 阶段上游开启时
  加密到每 10 分钟一轮。差异先同分钟复跑一次排除时序抖动。
- 补充手工比对（脚本未覆盖）：基金详情、market us/cn/etf-flow/
  barometer、sector-overview、search（含缺 q 应 422）、
  admin system-status/data-sources；页面肉眼比对卡片/曲线。

## 4. Parity 验收标准

观察期 **≥2 周**，且覆盖：盘中（开盘/午休/尾盘）、盘后
（15:00–16:30 净值公布、16:30 晴雨表）、晚间美股时段、
周末、至少一个节假日（CN 或 US）；无节假日落在观察期则延长
或用金标节假日场景替代并记录。全部满足才可申请切流：

- 状态码/字段集：逐端点完全一致（易变字段除外）。
- 逐基金数值（同分钟复跑后）：dwjz/prev_dwjz/nav_date 精确；
  est_change_pct/est_nav 绝对差 ≤0.01（pp/元，显示精度）；
  coverage/share_pct ≤0.1；sector/themes 名称精确；
  曲线点时间戳集合一致、值差 ≤0.01；排行榜顺序一致、
  数值相对差 ≤1e-6；barometer 存量数据精确（同 DB 读）。
- A 阶段允许的时序差异：报价/曲线落后一拍导致的估值差，
  须能由缓存年龄解释且 B 阶段同条件消失；解释不了按逻辑差异计。
- 零未解释差异连续 ≥5 个交易日；每个差异有记录（时段/基金/
  字段/分类/处置），逻辑差异修复后重新计连续天数。
- 性能：同机 RSS、盘中 CPU、启动 ready、estimates/history
  p50/p95 不劣于 Python 基线量级（记录实测，不估算）。
- 上游：B 阶段无新增封禁/熔断异常，请求量在登记预算内。

## 5. 写路径验证（副本 DB，不碰生产）

1. 复制生产 DB 到演练目录（SQLite backup API 或停写时拷贝），
   Rust 指副本、WRITE=1、UPSTREAM=0 先跑 `smoke_write.py` 类流程。
2. 手工清单：注册/登录/登出/改密/绑邮箱（SMTP log 模式）、
   自选/分类/持仓 CRUD+分红方式、工单提交/关闭/截图、
   管理用户/通知、功能红点、设置、搜索、备份创建→下载→
   上传→恢复（新 gzip 包与旧 stored 包各一次）、OCR fixture 图。
3. 双副本对照：同一操作序列分别打 Python 副本与 Rust 副本，
   比对关键表行（users/user_funds/holdings/feedback/session
   心跳统计口径）；心跳在线时长不双计、IP 来源标注一致。
4. BG 演练（副本+UPSTREAM=0/1 分开）：自有点、轮转、榜单预热、
   prune、每日备份、β 回填、ETF flow、market CN 刷新各触发一次，
   查 DB 写入与日志，无双写冲突、无假数。

## 6. 切流前置条件（未满足不切流）

1. **晴雨表四渠道采集+打分**（已移植，待真实上游验证）：
   baro_fetch/baro_scoring/baro_fairness/baro_pipeline 四模块
   （13066 行）已注册，barometer::run_once 按 runner.py+store.py
   接真管线（载 forum maps/source cache/history→308 源四平台
   并行采集→≥3 新鲜平台门→snapshot_to_row/upsert_daily）；
   三开关门控不变（BG+UPSTREAM+WRITE 全开才采集落库，影子
   默认零上游零写）。合成金标已通：scripts/baro_golden_compare.py
   290 源/5904 帖，Python score_results_as_of vs Rust 同路径
   35583 字段容差 1e-9 零差异。剩余前置：B/C 阶段真实上游
   跑至少一轮 16:30（副本 DB 写演练先行），与 Python 同日
   composite/channels/coverage 对照（采集时点不同文本集会
   略差，量级应一致、无渠道整片缺失/假数）；观察期内
   barometer status 保持 ok。Python 边车方案不再需要。
2. **market CN Baostock 腿**（替代评估，2026-12-24）：
   Python 用法（app.py _baostock_amount_sync）：仅当东财
   push2his/push2 按 beg..end 区间漏掉 want 交易日时，才对
   漏日腿（sh.000001/sz.399106）查 Baostock date,amount
   回填，从不覆盖东财已有日；单 socket 非线程安全，全局锁
   串行 login→query→logout，60s 超时，失败/未装包返回 {}
   静默降级。Rust 现状（market.rs BAOSTOCK_GAP）：东财区间
   主源（本身可回填任意历史区间）+ Sina 当日补（15:00 后），
   缺 Baostock 这一层兜底。替代面核查：腾讯 ifzq 日线与
   新浪 K 线只有成交量（手）无成交额，不能等价替代 amount；
   Tushare 等需 token/积分；AkShare 本质仍是东财/新浪接口
   封装。真等价只有三条：(a) 接受缺口——东财双 host+重试
   已覆盖绝大多数日，风险集中在 push2 系静默期（7 天）与
   东财漏日叠加时量潮停在旧 as_of（页面 stale 标注、不造
   假数，静默结束东财区间查询自动补齐缺口日）；(b) 移植
   Baostock 私有 socket 协议（无官方 Rust SDK，须按 Python
   包报文格式实现 login/query/logout+压缩/校验，单连接
   串行+超时，估计 2–4 人日+协议变更风险）；(c) 切流后
   保留 Python 小边车只跑量潮回填（与晴雨表边车不同，
   此项频率低、写同一 market_cn_turnover 表）。建议先 (a)
   观察一个静默周期内实际缺日，再定 (b)/(c)；切流前定版。
3. **传输层**：保留 curl 子进程（定案理由见 upstream.rs 注释：
   同步 trait 与 reqwest-blocking/hyper 异步桥接风险、依赖树与
   离线构建、SMTP/gzip 同为系统工具依赖、预算封顶 spawn 率）。
   前置：sj2 上 `curl`/`gzip` 存在且版本可用（部署时核对）；
   风险：无连接复用、spawn 开销、超时 28 不分连接/读
   （连接类 6/7 重试一次、超时不重试，与 Python 略异）、
   OCR 临时文件。parity 性能不达标再评估 ureq+rustls。
4. 环境变量齐套（§1 名单），尤其 `EM_SUGGEST_TOKEN`
   （Python 内嵌、Rust 靠 env）与 `FUYAO_API_KEY`；
   缺失项的降级面在比对记录中注明。
5. Fuyao 持仓/仓位/行业、海外持仓、MRF ISIN/Yahoo 已移植
   （顺序/预算同 Python，解析单测覆盖），但**未做真实上游
   验证**（零真实上游约束）：B 阶段须专项观察 968/969 MRF、
   QDII 海外试点基金、Fuyao 兜底触发日的数值。
6. 备份恢复演练通过（§5），且切流前有最新生产备份可回滚。
7. 已知小差异接受清单：OCR NFKC 常用映射非全表（生僻兼容
   字符可能不折叠）、FastAPI 422 detail 简化（搜索缺 q 已对齐）、
   Yahoo 回退顺序执行延迟略高、admin ip_region 上游关时显未知。

## 7. 切流步骤（批准后，选盘后/周末窗口）

1. 切流前一天：全量备份生产 DB+代码版本记录；确认 §4/§6 全绿。
2. 停 Python 服务（保留 unit 与代码不删）；确认 8000 释放、
   无残留后台任务写 DB。
3. Rust 以 WRITE=1 BG=1 UPSTREAM=1、PORT=8000 启动
   （env 与 §1 一致，静默状态改走 DB 口径）。
4. 冒烟：登录、estimates、history、rank、market、barometer
   （存量）、search、备份列表；查日志无 panic/上游异常。
5. 观察首个交易日全时段：盘中估值/曲线、15:35 β、16:30
   晴雨表 16:30 采集落库、榜单预热、分钟点落库、备份 01:00。
6. 稳定 ≥1 周后再议 Python 退役（删 unit/代码另行批准）。

## 8. 回滚步骤

触发：估值大面积错误、写路径损坏数据、上游封禁、性能不可用、
晴雨表/榜单停更且无法当日修复。
1. 停 Rust（先关 BG/UPSTREAM 防继续写/打上游，再停进程）。
2. 评估 DB：若写入已污染，用切流前备份恢复（接受窗口内
   用户写入丢失，须 Tristan 确认）；未污染则直接沿用现 DB
   （表结构兼容，Rust 写入行 Python 可读）。
3. Python 原 unit 启动接管 8000，冒烟同 §7.4。
4. 记录故障时段/差异样本，修复后重新走 §4 观察期（可缩短
   须批准），不直接二次切流。

## 9. 风险清单

- 双写/双后台/双上游（§2 禁止组合）→ 开关纪律+启动日志核对。
- 上游封禁：B 阶段双打、静默状态不一致 → 限时、单账号、记录。
- 时序差异误判逻辑差异（或反之）→ 同分钟复跑+缓存年龄分类。
- MRF/海外/Fuyao 兜底未真实验证 → B 阶段专项观察（§6.5）。
- 晴雨表真实采集未验证 / Baostock 缺日 → §6.1 观察轮次与
  §6.2 定版前不切流。
- curl/gzip 缺失或版本差异 → 部署前核对，gzip 有 stored 回退，
  curl 无回退（上游全断但只读缓存仍服务）。
- GBK 表（48KiB，Python codec 生成）与上游实际编码偏差 →
  报价中文名比对纳入 §3 手工项。
- 节假日表静态输入过期 → 观察期覆盖节假日、年初更新表。
- session/心跳统计口径 → §5 双副本对照。
- 备份包兼容：新 gzip -9 与旧 stored 均可恢复（单测+演练）。
- 性能回退（spawn/无连接复用）→ §4 性能门槛，不过不切。
