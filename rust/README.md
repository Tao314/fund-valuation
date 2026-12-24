# fund-valuation-rs

Rust 改写（影子期，只读共享 SQLite，Python 版留回滚）。
方案与阶段见 `docs/PLAN.md`；影子双跑/切流方案见 `docs/SHADOW.md`（未部署）。

```bash
cargo build --release
cargo test
# 影子运行：上游默认关闭（零真实上游调用），只读 DB 缓存计算
FUND_DB=../fund.db STATIC_DIR=../static PORT=8001 ./target/release/fund-valuation-rs
# 显式开启真实上游（经 43 源适配层预算/熔断/静默；影子双跑批准后才用）
FUND_UPSTREAM_ENABLE=1 FUND_DB=../fund.db STATIC_DIR=../static PORT=8001 ./target/release/fund-valuation-rs
python3 scripts/smoke.py            # 临时 DB 冒烟（上游关闭）
python3 scripts/smoke_write.py      # 写路径冒烟（临时 DB，含影子关/邮箱验证码）
python3 scripts/smoke_bg.py         # 后台任务冒烟（临时 DB，BG+写开、上游关）
python3 scripts/smoke_block3.py     # 第3块冒烟（备份/搜索/OCR/详情/市场）
./venv/bin/python rust/scripts/golden_compare.py   # 仓库根目录：金标逐字段比对
SESSION=<token> python3 scripts/shadow_compare.py  # 与 Python 双跑比对
```

环境变量：`HOST/PORT/EMAIL_AUTH/FUND_DB/STATIC_DIR` 同第一阶段；
`FUND_UPSTREAM_ENABLE=1` 才启用 curl 上游传输（默认禁用）；
`FUND_UPSTREAM_SILENCE_OFF=1` 关闭东财 push2 静默（同 Python）；
`FUND_SILENCE_STATE_PATH` 可选，静默状态持久化到该文件（影子期不写共享 DB）；
`EM_SUGGEST_TOKEN` / `FUYAO_API_KEY` 仅从环境读，不进代码。
`FUND_WRITE_ENABLE=1` 才启用写路径落库（默认影子只读：写接口 503、心跳不落库、
抓取缓存不回写共享 DB、静默状态走文件）；
`FUND_BG_ENABLE=1` 才启动后台任务（报价预热/自有点记录/分钟线轮转/估值预热/
资金流三榜每小时:07 预热/prune，默认关，防与 Python 双跑双打上游双写）；
`SMTP_HOST/PORT/USER/PASS/FROM/SSL` 邮箱验证码（空 HOST=log 模式）；
`FEEDBACK_DIR` 工单截图目录、`FUND_BASE_DIR` 系统状态文件树根目录。
