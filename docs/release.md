# fund-valuation 发布与部署（release）

> 适用：fund-valuation（Tao314/fund-valuation，main 分支），生产在 sj2（Tristan 的 VPS）。
> 服务：systemd `fund-valuation`，FastAPI + SQLite，监听 127.0.0.1:8000，前置反代做 HTTPS。
> 代码目录：`/opt/fund-valuation/`。配置与代码分开：环境文件在 `/etc/fund-valuation/fund-valuation.env`
> （SMTP、OCRSPACE_API_KEY 等），`git pull` 不碰它、密码不进仓库。
> 本文档只写已定案的现行流程；不确定的地方标“待确认”，不编。

## 1. 版本号规则

- 简化 SemVer（X.Y.Z）：主版本 X.0.0 是重大功能/核心重构/数据模型大改；次版本 x.Y.0 是新增功能、明显改进、页面改版；
  修订号 x.y.Z 是不改变主要功能的优化、一般体验改进、非紧急 bug 修复的集中发布。
- 一天最多一个版本：当天升级类改动合并为一个版本，按当天最高级别升一次，不叠加升号。
- 不升版本、直接推 main：轻微 bug 修正、错字、文案调整；不影响功能的样式细节修正；代码内部整理、
  无用户可感知变化的优化；临时性修复、紧急修复。不升版本的小修不写进版本条目；
  不升版本时当天的更新内容记在当前版本号条目下（演变页 + README 同一版本条目里一起记）。
- 升版本时四处同步，缺一处不上线：`app.py` 的 `APP_VERSION`、演变页（`static/index.html` 内版本条目）、
  `README.md` 的“版本演变”一节、页面页脚版本号（`static/index.html` 内 `#app-version`）。
- 版本备注写给用户看，不写给开发者看：只写新功能、用户能感受到的改进、重要修复、影响范围；
  不写表名、接口名、文件名、代码实现细节、测试数量、内部讨论过程、开发日期。
  每条 10–30 字，尽量一句话，以「新增」「优化」「修复」「调整」开头，描述结果不描述过程。
  一个版本 1–5 条，优先合并同类改动；整个版本条目尽量不超过 100 字，最多 150 字；一个改动只表达一次。
- 待确认：`README.md`“版本演变”一节另有一句旧表述“次号按发版日递增”，与上面 SemVer 口径不一致，以哪条为准待确认。

## 2. 发布前检查（一个批次上线前必须齐）

批次清单（包含哪些 commit）、每项任务已验收、任务间依赖已确认、测试结果、版本备注、
备份已做、健康检查项、回滚方案。缺一项不上线。失败时优先回滚整个批次；能安全拆分时才允许部分回滚。

## 3. sj2 更新命令（root 执行，可直接拷贝）

```bash
cd /opt/fund-valuation
git pull origin main
./venv/bin/pip install -r requirements.txt
systemctl restart fund-valuation
systemctl --no-pager status fund-valuation
curl -s http://127.0.0.1:8000/api/config
```

- 重启时服务短暂中断（约 2 秒）；`fund.db` 在 `.gitignore` 里，不在仓库中，`git pull` 不会覆盖它。
- `curl /api/config` 未登录也可访问，返回当前 `version`，用于核对版本号是否已更新。
- `curl /api/me` 需登录 Cookie，未登录返回 401；带 Cookie 验证登录态正常，例如：

```bash
curl -s http://127.0.0.1:8000/api/me -H "Cookie: session=<登录后的 Cookie>"
```

## 4. 验证项（更新后逐项检查）

- `systemctl status fund-valuation` 显示 active (running)，无报错。
- 页脚版本号与 `/api/config` 返回的 `version` 一致，且与本次发布的版本号一致。
- 打开估值页：页面正常加载，基金卡片、净值、估值数字正常显示；持仓页、自选、排行榜、市场页能打开。
- 本次改动的功能点按验收标准走一遍（例如本次修了某只基金净值，就看该基金是否显示新净值）。
- 版本更新提示：发布新版本后页面底部弹出刷新入口，点刷新后显示新版本。

## 5. 回滚方法

- 回滚以 Git 提交为准，版本号不代表独立部署包。先记下当前 head，再切回上一个 head 并重启：

```bash
cd /opt/fund-valuation
git rev-parse HEAD        # 记下当前 head，出问题时可凭它回到原位
git fetch origin
git checkout <上一版本 head SHA>
systemctl restart fund-valuation
systemctl --no-pager status fund-valuation
```

- 回到最新版：`git checkout main && git pull origin main && systemctl restart fund-valuation`。
- `fund.db` 不在仓库中，回滚代码不会覆盖数据库；数据恢复走管理页「系统备份」的恢复（恢复前会自动备份当前数据）。

## 6. 每周重启 timer

- `systemd/fund-valuation-weekly-restart.service` + `systemd/fund-valuation-weekly-restart.timer`：
  每周日 04:00（Asia/Shanghai，sj2 本地时间）重启一次 `fund-valuation.service`，清掉 Python 内存 arena 高水位
  （排行榜同步曾每 10 分钟解析约 33MB JSON，arena 不还内存导致 RSS 只升不降）。`Persistent=true`，
  机器关机错过触发时间会在开机后补跑一次。重启中断约 2 秒，与正常部署重启相同。

## 7. 备份直下口子

- `GET /api/backup/download?latest=1`：只下载最新一份 `.db.gz` 备份，供生产与云电脑两边同步备份、保持测试库与生产一致。
  管理员 Cookie 专用（未登录 401、非管理员 403）；只支持 `latest=1`，不暴露备份列表，不接受路径/文件名参数。
  系统每天 01:00（Asia/Shanghai）自动备份，保留 10 份。

## 8. 推送纪律

- 推 main 前只核对一次远端 head，复查只验新 head SHA，不逐个文件验 blob SHA；一次推完就收手，不反复验。
- 推送 manifest 只列本次文件；`button-audit.md` 永不入推。
- 小修直接推 main 不用批；功能变动 / 升版本要 Tristan 批。只读操作（查看、核对、测试）不用确认。
- 直接在本地做好、批了直接推 main，不走分支 + PR；分支用完就删、不推 GitHub。

## 9. 首次安装（新机器）

- `bash install.sh`（用 bash 而不用 `./install.sh`：GitHub 推送不保留可执行权限）。
  脚本为 root 执行、幂等：建 venv、装依赖、生成 `/etc/systemd/system/fund-valuation.service`
  （WorkingDirectory 为仓库目录，`uvicorn app:app --host 127.0.0.1 --port 8000`）、
  `daemon-reload` 后 enable 并 restart。环境文件 `/etc/fund-valuation/fund-valuation.env` 需事先配好。
