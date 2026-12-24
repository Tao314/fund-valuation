# 端点盘点（app.py vs Rust）

基线 app.py 共 80 个端点（@app.* 装饰器）。Rust 现状分四类：
- 已实现（只读/估值）：第一、二阶段
- 已实现（第三阶段第1块）：鉴权/业务写路径+心跳，写开关 FUND_WRITE_ENABLE=1 才落库，默认影子只读（写接口 503「影子期写路径未启用」，心跳不落库）
- 已实现（第三阶段第3块）：备份7/搜索/OCR/基金详情/市场7，备份写操作同受 FUND_WRITE_ENABLE 开关（默认关写，列表/下载只读可用）

覆盖：已实现 80/80（只读/估值 12 + 第三阶段第1块 51 + 第3块 17），未实现 0。
注：晴雨表端点/store/调度/legacy 导入+四渠道采集打分已实现（baro_* 四模块，run_once 三开关门控），合成金标零差异，真实上游采集待 B 阶段验证（见 SHADOW §6.1）。

| 方法 | 端点 | Python 位置 | Rust 状态 |
|---|---|---|---|
| GET | `/api/config` | app.py:1215 | 已实现（只读/估值） |
| POST | `/api/email/send-code` | app.py:1223 | 已实现（第三阶段第1块） |
| POST | `/api/register` | app.py:1250 | 已实现（第三阶段第1块） |
| POST | `/api/password/reset` | app.py:1287 | 已实现（第三阶段第1块） |
| POST | `/api/email/bind` | app.py:1303 | 已实现（第三阶段第1块） |
| POST | `/api/username/change` | app.py:1320 | 已实现（第三阶段第1块） |
| POST | `/api/login` | app.py:1340 | 已实现（第三阶段第1块） |
| POST | `/api/logout` | app.py:1382 | 已实现（第三阶段第1块） |
| GET | `/api/me` | app.py:1391 | 已实现（只读/估值） |
| GET | `/api/settings` | app.py:1429 | 已实现（第三阶段第1块） |
| POST | `/api/settings` | app.py:1437 | 已实现（第三阶段第1块） |
| POST | `/api/change-password` | app.py:1449 | 已实现（第三阶段第1块） |
| GET | `/api/admin/users` | app.py:1566 | 已实现（第三阶段第1块） |
| POST | `/api/admin/users` | app.py:1623 | 已实现（第三阶段第1块） |
| DELETE | `/api/admin/users/{user_id}` | app.py:1646 | 已实现（第三阶段第1块） |
| POST | `/api/admin/users/{user_id}/password` | app.py:1672 | 已实现（第三阶段第1块） |
| POST | `/api/admin/users/{user_id}/disable` | app.py:1688 | 已实现（第三阶段第1块） |
| POST | `/api/admin/users/{user_id}/enable` | app.py:1710 | 已实现（第三阶段第1块） |
| GET | `/api/admin/ops-logs` | app.py:1723 | 已实现（第三阶段第1块） |
| GET | `/api/admin/login-logs` | app.py:1751 | 已实现（第三阶段第1块） |
| GET | `/api/notice` | app.py:1772 | 已实现（第三阶段第1块） |
| POST | `/api/admin/notice` | app.py:1784 | 已实现（第三阶段第1块） |
| POST | `/api/admin/notice/clear` | app.py:1803 | 已实现（第三阶段第1块） |
| POST | `/api/feedback` | app.py:1853 | 已实现（第三阶段第1块） |
| GET | `/api/feedback/mine` | app.py:1894 | 已实现（第三阶段第1块） |
| POST | `/api/feedback/{ticket_id}/close` | app.py:1905 | 已实现（第三阶段第1块） |
| GET | `/api/feedback/{ticket_id}/screenshot` | app.py:1923 | 已实现（第三阶段第1块） |
| GET | `/api/admin/feedback` | app.py:1949 | 已实现（第三阶段第1块） |
| POST | `/api/admin/feedback/{ticket_id}/processed` | app.py:1960 | 已实现（第三阶段第1块） |
| GET | `/api/features/unseen` | app.py:1989 | 已实现（第三阶段第1块） |
| POST | `/api/features/{key}/seen` | app.py:1999 | 已实现（第三阶段第1块） |
| GET | `/api/admin/backups` | app.py:2213 | 已实现（第三阶段第3块） |
| GET | `/api/admin/drift` | app.py:2219 | 已实现（第三阶段第3块） |
| POST | `/api/admin/backups` | app.py:2255 | 已实现（第三阶段第3块） |
| POST | `/api/admin/backups/upload` | app.py:2271 | 已实现（第三阶段第3块） |
| GET | `/api/admin/backups/{name}/download` | app.py:2333 | 已实现（第三阶段第3块） |
| GET | `/api/backup/download` | app.py:2344 | 已实现（第三阶段第3块） |
| POST | `/api/admin/backups/{name}/restore` | app.py:2373 | 已实现（第三阶段第3块） |
| GET | `/api/search` | app.py:2889 | 已实现（第三阶段第3块） |
| GET | `/api/watchlist` | app.py:8373 | 已实现（第三阶段第1块） |
| POST | `/api/watchlist` | app.py:8496 | 已实现（第三阶段第1块） |
| DELETE | `/api/watchlist/{item_id}` | app.py:8550 | 已实现（第三阶段第1块） |
| POST | `/api/watchlist/reorder` | app.py:8568 | 已实现（第三阶段第1块） |
| POST | `/api/categories/reorder` | app.py:8594 | 已实现（第三阶段第1块） |
| POST | `/api/categories` | app.py:8620 | 已实现（第三阶段第1块） |
| POST | `/api/categories/rename` | app.py:8640 | 已实现（第三阶段第1块） |
| POST | `/api/categories/delete` | app.py:8660 | 已实现（第三阶段第1块） |
| POST | `/api/watchlist/{item_id}/category` | app.py:8673 | 已实现（第三阶段第1块） |
| GET | `/api/holdings` | app.py:9981 | 已实现（第三阶段第1块） |
| POST | `/api/holdings` | app.py:10005 | 已实现（第三阶段第1块） |
| POST | `/api/holdings/ocr` | app.py:10085 | 已实现（第三阶段第3块） |
| PUT | `/api/holdings/{holding_id}` | app.py:10150 | 已实现（第三阶段第1块） |
| DELETE | `/api/holdings/{holding_id}` | app.py:10227 | 已实现（第三阶段第1块） |
| PUT | `/api/holdings/{fund_code}/dividend-mode` | app.py:10239 | 已实现（第三阶段第1块） |
| POST | `/api/holding-categories/reorder` | app.py:10278 | 已实现（第三阶段第1块） |
| POST | `/api/holding-categories` | app.py:10303 | 已实现（第三阶段第1块） |
| POST | `/api/holding-categories/rename` | app.py:10322 | 已实现（第三阶段第1块） |
| POST | `/api/holding-categories/delete` | app.py:10341 | 已实现（第三阶段第1块） |
| PUT | `/api/holdings/{fund_code}/category` | app.py:10353 | 已实现（第三阶段第1块） |
| GET | `/api/estimates` | app.py:10389 | 已实现（只读/估值） |
| GET | `/api/history/today` | app.py:11049 | 已实现（只读/估值） |
| GET | `/api/admin/prewarm` | app.py:13828 | 已实现（第三阶段第1块） |
| GET | `/api/admin/data-sources` | app.py:13919 | 已实现（第三阶段第1块） |
| GET | `/api/admin/system-status` | app.py:13999 | 已实现（第三阶段第1块） |
| GET | `/api/fund/{code}` | app.py:14590 | 已实现（第三阶段第3块） |
| GET | `/api/market/sector-overview` | app.py:15667 | 已实现（第三阶段第3块） |
| POST | `/api/market/sector-watch` | app.py:15727 | 已实现（第三阶段第3块） |
| DELETE | `/api/market/sector-watch` | app.py:15744 | 已实现（第三阶段第3块） |
| GET | `/api/market/us` | app.py:15755 | 已实现（第三阶段第3块） |
| GET | `/api/market/cn` | app.py:15762 | 已实现（第三阶段第3块） |
| GET | `/api/market/etf-flow` | app.py:15769 | 已实现（第三阶段第3块） |
| GET | `/api/market/barometer` | app.py:15827 | 已实现（第三阶段第3块） |
| GET | `/api/rank/sector-flow` | app.py:15853 | 已实现（只读/估值） |
| GET | `/api/rank/stock-flow` | app.py:15869 | 已实现（只读/估值） |
| GET | `/api/rank/returns` | app.py:15880 | 已实现（只读/估值） |
| GET | `/api/rank/qdii-us` | app.py:15904 | 已实现（只读/估值） |
| GET | `/api/rank/vol` | app.py:15949 | 已实现（只读/估值） |
| GET | `/api/rank/qdii-vol` | app.py:15950 | 已实现（只读/估值） |
| GET | `/api/rank/ratio` | app.py:15960 | 已实现（只读/估值） |
| GET | `/` | app.py:15970 | 已实现（只读/估值） |

## 已知差异（本块）
- 写路径默认关：FUND_WRITE_ENABLE!=1 时写接口 503、心跳不落库、logout 只清 cookie 不删 session 行；GET /api/holdings 的 pending 回填/分类迁移、admin 用户 ip_geo 抓取回写同样只在写开启时做。
- 后台副作用：第3块补齐 β 每日重算/过期回填、排行榜全量计算（returns/vol/qdii-us/资金流三榜）+每小时预热、prewarm 执行、每日备份、ETF flow 流水线、sector themes（fund_theme/stock_theme）刷新、market CN 刷新、晴雨表调度（均 FUND_BG_ENABLE 开才跑，写库受 FUND_WRITE_ENABLE、上游受 FUND_UPSTREAM_ENABLE，默认全关）。
- admin 用户 ip_region：上游未启用（FUND_UPSTREAM_ENABLE!=1）或写关时不抓 ip-api，公网 IP 无缓存显「未知」；Python 会尝试抓取。
- system-status：quote/est/trends/rank worker 为真实状态（FUND_BG_ENABLE=1 且循环跑过后；关时 null 同影子口径），prewarm/backup/beta/etf_flow/barometer 循环未移植仍 null（backup/beta 带 last_* 派生值）；boards computing 为资金流三榜真实计算态（其余榜恒 false）；stats 计数缓存 60s 同 Python、缺表计 0（Python 会报错）；文件树根目录 FUND_BASE_DIR（默认 STATIC_DIR 上级）。
- SMTP 经系统 curl 子进程（密钥走 stdin config，不进 argv/日志）；SMTP_HOST 空为 log 模式（验证码打日志，同 Python）。
- FastAPI 422 校验 detail 为简化数组（字段/文案近似）；业务错误状态码/文案与 Python 对齐。
- 密码哈希与 Python 完全兼容：PBKDF2-HMAC-SHA256、200000 轮、salt 16B hex、存 salt$dk_hex，旧用户可直接登录（单测含 Python 生成向量）。
- 晴雨表：四渠道采集+全打分已移植并接 run_once（≥3 新鲜平台门、影子三开关默认关不打上游不写库）；scripts/baro_golden_compare.py 合成 fixture 35583 字段零差异（容差 1e-9）。剩余为真实上游一轮验证，见 docs/SHADOW.md §6.1。
- market CN：Baostock 无 Rust 等价未实现（保留标注 BAOSTOCK_GAP），只做东财+Sina 两腿补数，不造假数；影响与选项见 SHADOW §6.2。
- 备份 gzip 真压缩（系统 gzip -9，同 Python gzip.open；失败回退 stored 块保可用）；恢复/上传兼容新压缩包与旧 stored 包。解压走系统 gzip 子进程。
- 新浪报价/成交额 GBK（replace）、THS F10 概念页 GBK（ignore）均已正确解码（gbk.rs 表格，Python codec 生成），中文名准确。
- OCR 名称规范化 NFKC 为常用映射扩展版（全角/圈字/罗马数字/分数/连字/半角假名/方块单位/ enclosed CJK 等），仍非完整 Unicode NFKC 表（生僻兼容字/组合序列）；密钥只读环境变量 OCRSPACE_API_KEY，经 curl stdin config 传递，不进 argv/日志。
- 搜索缺 q 参数：422 同 FastAPI（type=missing, loc=[query,q]，先于鉴权）；q="" 返回空结果。
- 抓取兜底已补齐：Fuyao 持仓/仓位/行业、QDII 海外档案持仓、MRF ISIN/Yahoo 净值（顺序/预算同 Python；真实上游未验证，影子 B 阶段专项观察）。
- 传输层保留 curl 子进程（定案理由/风险见 docs/SHADOW.md §6.3）；TWSE/TPEx 10 分钟快照缓存已加。
