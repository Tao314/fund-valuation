# fund-valuation Rust 改写方案

基线：`~/workspace/goals/fund-valuation-takeover/hidden_files/baseline-2026-12-24.md`
（v3.6.0 / TrueNAV 1.3 / 后端约 2.5 万行 / 80 端点 / 57 表 / 972 测试）

## 约束（Tristan 定）

- API / DB 结构 / 前端 / Agent 协议全兼容；现有 SQLite 沿用
- Python 版留回滚；不动生产、不 push main（阶段验收后另行批准）
- 数值口径 TrueNAV / β / 债基选档逐基金金标比对

## 架构

- axum + tokio + rusqlite(bundled) + serde_json；单二进制，env 同 Python
  （HOST/PORT/EMAIL_AUTH，另 FUND_DB/STATIC_DIR）
- 影子期只读打开共享 DB（SQLITE_OPEN_READ_ONLY），不写、心跳不落库
- `src/core.rs` 纯估值数学（无 IO、无隐式时钟），金标向量单测
- 前端 static/index.html 原样复用；一个数据库一个端口口径不变
  （影子期 Rust 用 8001，切换时接管 8000）

## 阶段

### 第一阶段（本批）
- [x] 骨架：config / me / session 鉴权（401 口径同 FastAPI detail）
- [x] 排行榜只读：returns/vol/ratio/qdii-us/sector-flow/stock-flow
      （读 rank_cache，排序/top30/stale/warming 202 同 Python）
- [x] 曲线只读：history/today 自有分钟点（Python 冷缓存路径口径）
- [x] core.rs：TrueNAV 1.3 半混合、主题归一、股票 β OLS/应用、
      债基 clamp/progress/αβ/代理匹配、merge_own_points + 金标单测
- [x] smoke（临时 DB）+ shadow_compare 双跑比对脚本
- [x] estimates 实时计算（第二阶段完成，见下）

### 第二阶段（已完成，2026-12-24）
- [x] 上游适配层 `src/upstream.rs`：43 源登记表与 upstream_registry.py
      同口径（名称/用途/角色/分组/每分钟预算/并发/熔断/超时上限/最小间隔/
      共享 gate 组）；未登记源不放行；令牌桶+并发+min_interval；
      失败率逐级降速（5 分钟窗/≥4 样本/≥50% 升档至 L3/恢复口径同 Python）；
      东财 push2 系静默 7 天→到期单发试探→24h 低频接回（6/分、并发 1）→
      试探失败/接回期 3 连败再静默；状态可从 DB `upstream_state` 载入；
      200 载荷逐接口校验、data_flow_ok、snapshot 健康口径同 Python。
      影子期默认零真实上游调用：`FUND_UPSTREAM_ENABLE=1` 才启用 curl 传输，
      否则 DisabledTransport 在适配层记账前直接抑制。
- [x] 实时报价 `src/quotes.rs`：新浪批量 200 分片（A/HK rt_hk/US gb_）、
      HK plain hk 重试、东财 ulist、TWSE/TPEx、Yahoo JP/KR/HK/US 回退、
      Fuyao snapshot 兜底（env key）；回退顺序同 Python `_refresh_quotes`；
      代码前缀映射含沪市转债 11xxxx→sh、深市转债 12xxxx→sz；
      闭市/节假日/过期报价日/美股 ext 时段门与解析校验同口径；
      报价缓存 45s TTL、5000 上限、stale-while-revalidate。
- [x] 抓取解析 `src/fetchers.rs`：净值 lsjz（+Fuyao 兜底）、持仓 jjcc、
      基金类型、股票仓位/市场映射 pingzhong、基准 jbgk、联接指数 suggest、
      JP/KR/TW secid suggest、行业 F10、主题 bk 指数、腾讯/东财/Yahoo 分钟线解析。
- [x] estimates 全量 `src/estimates.rs` + `src/store.rs`：/api/estimates
      SWR 缓存（TTL 30s、age_s/stale/_stale_cache/data_flow_ok 同 Python）；
      ETF 联接穿透（批量报价优先、分钟线兜底）、债基选档（持仓强信号优先：
      转债≥40%→511380、超长≥30%→511090、城投≥50%→511220、地方债≥50% 分档、
      信用≥50%→511200/短纸 511360、短融/同业存单≥50%→511360、显式期限加权
      分档，弱信号回退名称+基准）、债基 α/β 缩放与代理不匹配不缩放
      （511200↔511030 链除外）、QDII/MRF 改锚、海外时段门与质量门、
      warming/pending 首帧、TrueNAV 1.3 半混合与 β 校准、主题归一与双主题展示；
      字段与 Python 逐一对齐（金标验证）。
- [x] 曲线合并全量 `src/curve.rs`：腾讯分钟线打底（stale_ok 同日 DB 行
      直接用、东财/Yahoo 回退、失败退避）+ 自有分钟点补尾 + 实时最终点；
      接缝去重/时序、盘前模板行/未来点/午休假点剔除；/api/history/today
      SWR（TTL 30/5s、age_s/stale=更新中、冷缓存自有点立即画、缓存轮询
      合并新自有点、失败基金保留 ≤30 分钟旧曲线）。
- [x] 金标比对：`fixtures/golden.json` 合成脱敏 fixture（固定时钟/报价/
      持仓/净值/β/主题，5 场景 25 基金案例：普通股票、ETF 联接、FOF、
      纯债/短债/信用（511200 缺失→511030 链）/长债/超长债 004103 型/
      转债基/城投/地方债、QDII 未公布与已公布改锚+ext、港股、MRF、
      海外门关闭降级、warming 冷基金、CN 盘前/休市、美股休市、曲线接缝）；
      `scripts/golden_compare.py` 同一 fixture 喂 Python 参考实现
      （临时目录副本+临时 DB+冻结时钟+仅 mock 抓取边界，零真实上游）
      与 Rust `golden` 子命令，逐基金逐字段 diff，浮点容差 1e-9。

#### 金标运行
```bash
cargo build --release   # rust/ 目录
./venv/bin/python rust/scripts/golden_compare.py   # 仓库根目录
```

#### 已知差异 / 未做项（第二阶段范围外，第三阶段处理）
- 影子期 DB 只读（第2块已补回写，写开关默认关）：抓取结果回写共享 DB
  需 `FUND_WRITE_ENABLE=1`，静默状态同开关落 upstream_state，
  否则走 `FUND_SILENCE_STATE_PATH` 文件。
- 后台任务（第2块已补报价/自有点/轮转/estimates/资金流三榜/prune，
  总开关默认关）：β 回填、returns/vol/qdii 排行榜预热、晴雨表采集、
  接口健康页数据生产未移植（其余排行榜仍读 rank_cache）。
- Fuyao 持仓/资产/行业配置兜底、海外持仓抓取、MRF ISIN/Yahoo 净值抓取
  （第4块已补齐，见下；真实上游验证待影子 B 阶段）。
- 上游传输用系统 curl 子进程（URL/头经 stdin config，不进进程列表），
  非原生 TLS 客户端；curl 无法区分连接/读超时，超时不重试
  （Python 仅连接类错误重试一次，此处连接类 exit 6/7 重试、超时不重试）。
- 新浪 GBK 响应（第4块已正确解码，报价中文名准确）。
- suggest token 不硬编码，须环境变量 `EM_SUGGEST_TOKEN` 提供
  （Python 源码内嵌；Rust 侧默认空，联接/secid 解析抓取时需配置）。
- TWSE/TPEx 全市场文件（第4块已加 10 分钟快照缓存）；
  Yahoo 回退腿顺序执行（Python 并发 gather），预算口径不变、延迟略高。

### 第三阶段
- [x] 第1块（2026-12-24）：鉴权写路径（注册/登录/登出/改密/邮箱验证码/
  绑邮箱/改用户名/设置）+ session 心跳与在线统计（60s 节流/IP 变化立即写/
  CF→X-Real-IP→peer 不信 XFF/用户级去重/min(delta,600)/首次计 0/在线窗 300s/
  管理页 IP 取最近活跃 session 回退 login_log 标注来源）；业务写路径
  自选/分类/持仓（含分类/分红方式）/工单/管理（用户/通知/系统状态/
  上游健康/榜单状态/prewarm）/功能红点。端点盘点 docs/ENDPOINTS.md
  （63/80 已实现，未实现 17 为备份/OCR/搜索/基金详情/市场）。
  密码 PBKDF2-HMAC-SHA256 200k salt$hex 与 Python 兼容。
  写开关 FUND_WRITE_ENABLE=1 才落库（默认影子只读、写接口 503、心跳不落库）；
  SMTP 密钥只读环境变量、经 curl stdin config 发送。
- [x] 第2块（2026-12-24）：抓取缓存回写（writeback.rs：净值/持仓/
  market_map/仓位/类型/基准 COALESCE/联接指数/em_secid/行业/分钟线/
  rank_cache/自有点/静默状态/system_errors，同 Python 表结构与
  ON CONFLICT 口径，TTL 600/86400/30d/失败缓存同口径；共享连接复用
  WAL+synchronous=NORMAL+busy_timeout，写开关 FUND_WRITE_ENABLE=1
  默认关、影子不打开共享库写连接）+ 后台任务（workers.rs/flow.rs，
  总开关 FUND_BG_ENABLE=1 默认关）：报价预热 40s/300s+自有点记录
  （分钟桶去重、5 天保留、TrueNAV1.3 主题混合走 bk 内存缓存+β、
  DB 缓存只读不新增上游）、分钟线轮转（分片 15、tick 60s、
  TRENDS_TTL 900/1800、excluded 去重计数、短包 24h 退避不重试、
  闭市市场不打上游、盘前模板毒行删除/未来点/午休假点剔除）、
  _warm_holdings_inputs（批量 DB、过期/缺失单 worker 去重填充、
  market_map 落库 SWR）、estimates 预热（7 天活跃 cap30）+晨间
  09:15 预热、资金流三榜 sector_flow/sector_flow_concept/stock_flow
  每小时:07 预热（TTL 60/60/300、东财静默切腾讯、整榜不拼口径）、
  prune（stock_trends_cache date 索引每小时清 30 天前、缓存有界
  淘汰 quote 5000/est·series 256+每小时清过期/market_map·bk 1024/
  管理页计数缓存 60s）；system-status worker 字段接真实状态
  （quote/est/trends/rank last_run/last_result/next_run、boards
  computing）。cargo test 51 绿、金标 1416 字段零差异、
  smoke_bg 临时 DB 冒烟（BG+写开、上游关）通过。
- [x] 第3块（2026-12-24）：β 回填（beta.rs：股票 60 日 OLS/腾讯 ifzq
  日线兜底/FOF 子基金净值日涨跌/结构性不可算停重试/过期标记清零口径；
  债基 α/β 60 日≥40 对、β 钳[0,3]、α 钳±0.05pp/日、换档重拟合、
  代理不匹配不缩放；每日 15:35 重算+过期回填批 60 并发 2）+
  排行榜全量计算（rank.rs：returns/vol/ratio/qdii-us/资金流三榜
  计算+rank_cache 回写+每小时:07 预热+按需 warming 202 真实
  started_at/递减 ETA；prewarm 队列执行 pending/failed/退避/暂停）+
  剩余 17 端点（misc_api.rs/market.rs：备份 7 含每日 01:00 自动/
  上传校验/恢复 pre-restore、drift、搜索+fundcode fallback、
  OCR（密钥只读环境变量、multipart 经上游适配层记账）、基金详情、
  sector-overview/watch、market us/cn/etf-flow/barometer）+
  fund_theme/stock_theme 后台刷新（Sina/行业/F10、6h 节流）+
  ETF flow 流水线（08:30/18:30/21:00）+ market CN 15:30 刷新。
  端点覆盖 80/80。cargo test 66 绿、release 零警告、金标 1416
  字段零差异、smoke/smoke_write/smoke_bg/smoke_block3 全过。
  已知缺口（第5块已补晴雨表，见下）：market CN Baostock
  腿未实现（东财+Sina）；备份 gzip stored 未压缩；F10 GBK 未解码；
  OCR NFKC 手写常用映射。详见 docs/ENDPOINTS.md 已知差异。
- [x] 第4块（2026-12-24，收尾）：抓取兜底补齐（fallback.rs：
  Fuyao 持仓/仓位（持仓 ratio→资产配置）/行业配置（最新期最大项、
  缓存 86400/600）、QDII 海外档案持仓（试点 seed+DB map、季度
  回溯分页、180 天门、每日检查状态、旧报告不覆盖缓存）、MRF
  ISIN（jbgk→cifm→seed）/Yahoo symbol 解析（ISIN→seed→code→name、
  成功永久/失败 1 天）/Yahoo 净值与 Fuyao 第二源新者胜；顺序与
  预算记账同 Python，写开关关时不回写）+ 传输层定案保留 curl
  （理由/风险见 upstream.rs 注释与 docs/SHADOW.md §6.3）+
  新浪 GBK/THS F10 GBK 正确解码（gbk.rs+48KiB 表，Python codec
  生成）+ TWSE/TPEx 10 分钟快照缓存（失败不缓存）+ 小差异
  （搜索缺 q 422 同 FastAPI 形状且先于鉴权、备份 gzip -9 真压缩
  失败回退 stored 且旧包可恢复、OCR NFKC 常用映射扩至
  圈字/罗马/分数/连字/半角假名/方块单位等）+ 晴雨表纯打分
  原语移植（barometer_core.rs 金标向量；四渠道采集+全打分
  仍未移植，失败关闭，剩余清单+工时见 SHADOW §6.1）+
  影子双跑方案 docs/SHADOW.md（部署/开关组合/比对/parity
  标准/写验证/切流/回滚/风险/前置，只写文档未部署）。
  market CN Baostock 腿无等价保留标注（EM+Sina，SHADOW §6.2）。
  终验：cargo test 73 绿、release 零警告、二进制 8124712 B
  （7.8MB）、smoke/smoke_write/smoke_bg/smoke_block3 全过、
  金标 1416 字段零差异。
- [x] 第5块（2026-12-24，晴雨表集成）：四模块注册 main.rs
  （baro_scoring 3240 + baro_fairness 2837 + baro_fetch 3543 +
  baro_pipeline 3446 = 13066 行）；pipeline 假设签名适配实际
  签名（score_fair_group 在 baro_scoring、FairAggregator 注入
  baro_fairness::aggregate_channel_fairness+DEFAULT_DAY_WEIGHTS、
  merge_posts(&Value,&[&str])、Option epoch/calibration、
  BTreeMap→Value）；barometer::run_once 接真管线（runner.py+
  store.py 口径：legacy 导入→载 forum maps/source cache/history
  →build_source_specs（Python 插入序）/fetch_source（state
  clone+merge 保四平台并行）→build_snapshot（≥3 新鲜平台+
  最少新鲜源门在管线内）→snapshot_to_row/upsert_daily→存
  maps→prune；影子门控沿用三开关：BG 由 workers gate、
  run_once 内 UPSTREAM/WRITE 任一关即失败关闭不打上游不写库）；
  端到端金标 scripts/baro_golden_compare.py（合成 fixture
  290 源/5904 帖/30 板块，Python score_results_as_of vs Rust
  baro-golden 同路径逐字段比对容差 1e-9，35583 字段零差异；
  首跑 244 diff 全为 companyWeights 排序，已按 expectedUnits
  恢复 Python 插入序）。终验：cargo test 104 绿、release
  零警告、二进制 9849832 B（9.4MB）、估值金标 1416 字段
  零差异。未做真实上游采集验证（零上游约束），B 阶段须
  专项观察 16:30 一轮与 Python 同日读数 parity。
- 切流前置：Baostock 定版（评估见 SHADOW §6.2）、
  B 阶段真实上游专项观察（MRF/海外/Fuyao/晴雨表 16:30）、
  ≥2 周 parity（docs/SHADOW.md §4/§6）→ 切流 → Python 退役

## 风险与口径陷阱（金标必须覆盖）

- Python round() bankers rounding；est_nav=0 变 None
- 无报价持仓不归一化；quoted_w 债基口径排除 0 涨跌、海外门含 0
- 主题半混合 5% 门槛看原始权重和；bk 须 is_today
- 基础曲线残差不做半混合，最终点做；曲线最终点 β 条件与卡片 MRF 不对称
- 债基换档旧 β 不套新代理（511200/511030 链除外）
- QDII 改锚 published/live/pre 窄窗口；ext 锚与主锚不对称
- 节假日表（CN/US）静态输入，fixture 固定

## 对比口径（同基线）

同机 sj2、同 DB、同上游预算：RSS 长跑、盘中 CPU、启动 ready、
登录态估值/曲线 p50/p95、逐基金 parity。Python 基线 RSS 162MB、
CPU 平均 3.9%、启动约 5s、腾讯约 50/分钟。
