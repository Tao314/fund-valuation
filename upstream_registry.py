"""上游接口统一管理（2026-12-18，Tristan 定：每个接口要有个管理）。

单一事实源：所有上游源在此登记（名称/用途/请求预算/并发/熔断/超时），
app.py 的 upstream_get、OCR、IP 归属地、Baostock 与 barometer 晴雨表
四渠道全部经本模块的 manager 放行与记账，不再散落硬编码。

机制：
- 请求预算：每源令牌桶（容量=每分钟预算，允许突发到预算、持续超预算
  自动排队 pacing；预计等待超过上限则快速失败走兜底，不硬打、不挂死）。
- 并发：每源在途上限（另有 app 全局 20 上限）；同 provider 可共享
  gate_group（如 fuyao/yahoo/F10 合并限流）。
- 熔断：连续失败 N 次抑制 S 秒（参数在登记表，腾讯 12 次/15s 特例保留）。
- 限流自动降速：近 5 分钟失败率 >=50%（样本>=4）逐级降速（预算与并发
  逐级减半、最低 1），失败率回落或连续成功后逐级回升，不硬打。
- 东财 push2 系静默：push2/push2his/push2delay 自 2026-11-底起在 sj2
  长期 502（封禁态），整组静默 7 天（状态落库、重启不丢）；到期只放行
  1 个试探请求，其余仍抑制——试探通了进入 24h 低频接回（6/分钟、
  并发 1，期间连续失败 3 次再静默），仍封再静默 7 天。lsjz 净值等
  非 push2 主机不受影响。
- 健康状态：每源最近成功/失败、失败率、当前量/预算、熔断/静默状态，
  供管理页「上游接口」区展示（manager.snapshot）。

本模块不依赖 app.py（barometer 也要用，避免循环导入）；静默状态的
落库由 app 注入 persist 回调。
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse


class UpstreamSuppressed(RuntimeError):
    """请求被统一管理抑制（静默/熔断/预算/并发），未发出。调用方走兜底。"""

    def __init__(self, key: str, reason: str):
        super().__init__(f"upstream suppressed: {key} {reason}")
        self.key = key
        self.reason = reason


@dataclass(frozen=True)
class SourceSpec:
    key: str
    name: str
    provider: str
    purpose: str
    role: str                # 主源 / 兜底 / 备用
    group: str               # 管理页分组
    per_min: int             # 请求预算（次/分钟，令牌桶容量同此值）
    concurrency: int         # 在途并发上限
    breaker_fails: int = 3   # 连续失败熔断阈值
    breaker_secs: int = 60   # 熔断抑制秒数
    timeout_cap: float = 15  # 单请求超时上限（秒）
    min_interval: float = 0.0  # 相邻请求开始最小间隔（秒）
    gate_group: Optional[str] = None  # 共享限流组（见 GATE_GROUPS）
    silence_group: Optional[str] = None  # 静默组（见 SILENCE_GROUPS）


# 共享限流组：同 provider 多接口合并算预算/并发，避免逐接口各打一份。
# per_min/concurrency 为整组上限；成员自身预算同时生效（取更严者）。
GATE_GROUPS = {
    "fuyao": {"per_min": 120, "concurrency": 4},
    "yahoo": {"per_min": 60, "concurrency": 4},   # Yahoo 429 门槛低
    "f10": {"per_min": 120, "concurrency": 2},    # 东财/同花顺 F10 礼貌抓取
    "barometer": {"per_min": 600, "concurrency": 24},
    # 腾讯榜单域（proxy.finance.qq.com，与分钟线 ifzq 不同主机）：
    # 板块榜 + 个股榜合并限流，整组低频，防两榜同刷叠加打爆。
    "tencent_rank": {"per_min": 30, "concurrency": 2},
}

# 登记表：预算依据 2026-12-18 实测口径——腾讯分钟线约 93/分钟 4 并发
# （唯一要盯，预算 120 留余量）；新浪批量报价余量大（5 请求/分钟量级）；
# 同花顺 F10 软限流（200 空）；Yahoo 429 门槛低；东财 lsjz 未封。
SPECS = [
    SourceSpec("em_search", "东财基金搜索", "东方财富",
               "基金搜索、基金类型（FTYPE，QDII/债基判定）", "主源",
               "基金搜索", 60, 4, timeout_cap=10),
    SourceSpec("em_fundcode", "东财全量基金代码表", "东方财富",
               "fundcode_search.js 全量代码表（搜索兜底，24h 缓存）", "兜底",
               "基金搜索", 2, 1, timeout_cap=30),
    SourceSpec("em_nav", "东财官方净值 lsjz", "东方财富",
               "基金官方净值与涨跌幅（含 β 回测净值历史）", "主源",
               "基金净值", 180, 6),
    SourceSpec("em_holdings", "东财前十大持仓 jjcc", "东方财富",
               "基金最新披露前十大重仓股与报告期", "主源",
               "基金持仓", 60, 4),
    SourceSpec("em_pingzhong", "东财 pingzhongdata", "东方财富",
               "股票仓位（未披露补齐）、持仓市场映射", "主源",
               "股票仓位", 30, 3, timeout_cap=30),
    SourceSpec("em_trends", "东财分时 trends2", "东方财富",
               "股票分钟分时（估值曲线）；美/日/韩/台股主源，A/港股备用"
               "（push2 系静默中，见 SILENCE_GROUPS）", "备用",
               "分时曲线", 60, 4, silence_group="em_push"),
    SourceSpec("em_ulist", "东财批量行情 ulist", "东方财富",
               "日/韩股持仓批量行情（新浪不覆盖；push2delay 静默中）", "主源",
               "股票行情", 30, 3, silence_group="em_push"),
    SourceSpec("twse", "台湾证交所/柜买 OpenAPI", "台湾证交所",
               "台股最新一日行情（TWSE 上市 + TPEx 上柜，零鉴权；QDII 台股持仓兜底）",
               "兜底", "股票行情", 12, 2),
    SourceSpec("yahoo_quotes", "Yahoo 日韩行情", "Yahoo Finance",
               "日/韩股最新一日行情（东财 ulist 失败时兜底，仅 176/177）", "兜底",
               "股票行情", 30, 3, breaker_secs=300, gate_group="yahoo"),
    SourceSpec("em_f10", "东财 F10 行业", "东方财富",
               "A股持仓行业（板块识别，证监会行业）", "主源",
               "行业板块", 120, 2, timeout_cap=10, min_interval=0.3,
               gate_group="f10"),
    SourceSpec("em_kline", "东财股票日线", "东方财富",
               "股票日线收盘价（β 校准/可信度回测；push2 主机静默中）", "主源",
               "股票日线", 60, 5, silence_group="em_push"),
    SourceSpec("em_kline_his", "东财股票日线（历史主机）", "东方财富",
               "股票日线 kline（push2his 主机；量潮成交额日更，静默中）", "主源",
               "股票日线", 60, 5, silence_group="em_push"),
    SourceSpec("em_sector_flow", "东财板块资金流 clist", "东方财富",
               "行业板块主力净流入榜（push2 主机，静默中）", "主源",
               "排行榜", 6, 1, silence_group="em_push"),
    SourceSpec("tx_sector_flow", "腾讯板块资金流 getRank", "腾讯",
               "行业（申万 31）/概念（约 811）板块主力净流入榜；东财 push2 "
               "静默/失败时兜底，腾讯主力口径与东财不混比", "兜底",
               "排行榜", 12, 2, breaker_secs=120, timeout_cap=10,
               min_interval=0.2, gate_group="tencent_rank"),
    SourceSpec("tx_stock_flow", "腾讯个股资金流 getBoardRankList", "腾讯",
               "全市场个股主力净流入榜（约 5580 只分页快照，5 分钟缓存；"
               "腾讯主力口径）", "主源",
               "排行榜", 30, 2, breaker_secs=300, timeout_cap=10,
               min_interval=0.1, gate_group="tencent_rank"),
    SourceSpec("em_rank", "东财排行榜 rankhandler", "东方财富",
               "全市场基金涨跌数据（涨幅榜/波动率榜池子）", "主源",
               "排行榜", 12, 2, timeout_cap=30),
    SourceSpec("em_suggest", "东财代码联想", "东方财富",
               "指数与日/韩/台股代码解析", "主源",
               "其他", 60, 4, timeout_cap=10),
    SourceSpec("em_jbgk", "东财 F10 基金概况", "东方财富",
               "联接基金跟踪标的、互认基金 ISIN 查询", "主源",
               "其他", 30, 3),
    SourceSpec("cifm_isin", "中基协/基金公司页 ISIN", "cifm.com",
               "互认基金 ISIN 兜底查询", "兜底",
               "其他", 12, 2, timeout_cap=10),
    SourceSpec("sina", "新浪行情", "新浪",
               "A/港/美股持仓实时行情（港股 rt_hk 实时前缀，含盘前盘后，估值核心）",
               "主源", "股票行情", 120, 6, timeout_cap=10),
    SourceSpec("yahoo_nav", "Yahoo 净值", "Yahoo Finance",
               "香港互认基金净值（东财无此数据）", "主源",
               "基金净值", 30, 3, breaker_secs=300, gate_group="yahoo"),
    SourceSpec("yahoo_trends", "Yahoo 分时", "Yahoo Finance",
               "股票 1 分钟分时（最后兜底；A/港股延迟约 15 分钟）", "兜底",
               "分时曲线", 60, 4, breaker_secs=120, gate_group="yahoo"),
    SourceSpec("tencent", "腾讯分时/日线", "腾讯",
               "A/港股分钟分时实时主源（估值曲线）+ ifzq 日线兜底", "主源",
               "分时曲线", 120, 4, breaker_fails=12, breaker_secs=15,
               timeout_cap=10),
    SourceSpec("ipapi", "IP 归属地", "ip-api.com",
               "登录 IP 省市（管理页用户列表）", "主源",
               "其他", 30, 2, timeout_cap=5),
    SourceSpec("fuyao_nav", "同花顺净值", "同花顺",
               "基金官方净值（东财 lsjz 失败时兜底，涨跌幅按相邻净值自算）", "兜底",
               "基金净值", 60, 4, gate_group="fuyao"),
    SourceSpec("fuyao_holdings", "同花顺持仓", "同花顺",
               "基金前十大持仓（东财 jjcc 失败时兜底）", "兜底",
               "基金持仓", 60, 4, gate_group="fuyao"),
    SourceSpec("overseas_holdings", "天天基金海外档案", "天天基金",
               "QDII 海外持仓（东财 jjcc 与同花顺均为空时兜底，仅试点基金）", "兜底",
               "基金持仓", 30, 3),
    SourceSpec("fuyao_asset", "同花顺资产配置", "同花顺",
               "股票仓位（东财 pingzhongdata 失败时兜底）", "兜底",
               "股票仓位", 60, 4, gate_group="fuyao"),
    SourceSpec("fuyao_kline", "同花顺日线", "同花顺",
               "A股日线收盘价（东财日线失败时兜底，仅A股）", "兜底",
               "股票日线", 60, 4, gate_group="fuyao"),
    SourceSpec("fuyao_snapshot", "同花顺A股快照", "同花顺",
               "A股实时行情（新浪失败时兜底，仅A股）", "兜底",
               "股票行情", 60, 4, gate_group="fuyao"),
    SourceSpec("fuyao_industry", "同花顺行业配置", "同花顺",
               "基金行业配置（东财 F10 行业失败时兜底，基金层面口径）", "兜底",
               "行业板块", 60, 4, gate_group="fuyao"),
    SourceSpec("sse_shares", "上交所ETF份额", "上海证券交易所",
               "宽基资金：沪市 ETF 每日基金份额（官方规模披露）", "主源",
               "宽基资金", 12, 2),
    SourceSpec("szse_shares", "深交所ETF份额", "深圳证券交易所",
               "宽基资金：深市 ETF 每日基金份额（官方规模披露 xlsx）", "主源",
               "宽基资金", 12, 2),
    SourceSpec("sina_kline", "新浪K线", "新浪",
               "宽基资金：沪深300日线收盘 + ETF 5分钟成交（尾盘占比/同进度倍数）",
               "主源", "宽基资金", 30, 3),
    SourceSpec("ths_bk", "同花顺板块指数", "同花顺",
               "细主题板块指数实时+日线（bk today/last，涨跌与连涨天数）", "主源",
               "行业板块", 120, 6, timeout_cap=10),
    SourceSpec("ths_f10_concept", "同花顺F10概念", "同花顺",
               "A股逐股概念标签（细主题股票映射回填，限速增量；200 空=软限流）",
               "主源", "行业板块", 120, 2, timeout_cap=10, min_interval=0.3,
               gate_group="f10"),
    SourceSpec("sina_sector", "新浪板块成分", "新浪",
               "锂矿/CXO 节点成分股（细主题映射补充，同花顺无同名指数）", "主源",
               "行业板块", 30, 3, timeout_cap=10),
    SourceSpec("baostock", "Baostock 成交额", "Baostock",
               "A股量潮指数成交额日更兜底（socket 协议，单连接串行）", "兜底",
               "其他", 12, 1, timeout_cap=60),
    SourceSpec("ocrspace", "OCR.space 识别", "OCR.space",
               "持仓截图 OCR（用户触发，免费额度）", "主源",
               "其他", 30, 2, timeout_cap=30),
    SourceSpec("baro_eastmoney", "晴雨表·东财股吧", "东方财富",
               "大A晴雨表社区渠道（每交易日 16:30 采集）", "主源",
               "晴雨表", 300, 10, timeout_cap=12, gate_group="barometer"),
    SourceSpec("baro_sina", "晴雨表·新浪股吧", "新浪",
               "大A晴雨表社区渠道（每交易日 16:30 采集）", "主源",
               "晴雨表", 180, 5, timeout_cap=12, gate_group="barometer"),
    SourceSpec("baro_ths", "晴雨表·同花顺", "同花顺",
               "大A晴雨表社区渠道（每交易日 16:30 采集）", "主源",
               "晴雨表", 120, 3, timeout_cap=12, gate_group="barometer"),
    SourceSpec("baro_taoguba", "晴雨表·淘股吧", "淘股吧",
               "大A晴雨表社区渠道（每交易日 16:30 采集）", "主源",
               "晴雨表", 180, 6, timeout_cap=12, gate_group="barometer"),
]
SPEC_BY_KEY = {s.key: s for s in SPECS}
SOURCE_KEYS = [s.key for s in SPECS]

# 分组顺序（管理页）：组内主源+兜底同列，缺兜底一眼可见。
GROUP_ORDER = ["基金净值", "基金持仓", "股票仓位", "分时曲线", "股票行情",
               "股票日线", "宽基资金", "基金搜索", "排行榜", "行业板块",
               "晴雨表", "其他"]
SOURCE_GROUPS = [(g, [s.key for s in SPECS if s.group == g])
                 for g in GROUP_ORDER]
# 数据流异常判定核心路径（与既有口径一致）。
CRITICAL_SOURCES = ("sina", "em_nav", "em_holdings", "em_trends", "em_ulist")

# 静默组：按主机整组静默。push2delay 与 push2/push2his 同为 sj2 502
# 封禁态（2026-12-15 实测），一并静默，否则 trends/ulist 仍逐次硬打。
SILENCE_GROUPS = {
    "em_push": {
        "hosts": ("push2.eastmoney.com", "push2his.eastmoney.com",
                  "push2delay.eastmoney.com"),
        "silence_days": 7,
        "probation_secs": 86400,       # 试探通后低频接回 24h
        "probation_per_min": 6,
        "probation_concurrency": 1,
        "reason": "sj2 长期 502（封禁态），静默 7 天后单发试探",
    },
}
_HOST_TO_SILENCE = {h: g for g, cfg in SILENCE_GROUPS.items()
                    for h in cfg["hosts"]}

FLOW_WINDOW = 600        # 数据流异常判定窗口（秒，与既有口径一致）
_ADAPT_WINDOW = 300      # 降速判定窗口（秒）
_ADAPT_MIN_SAMPLES = 4
_ADAPT_FAIL_RATE = 0.5   # 失败率达到即降一级
_ADAPT_RECOVER_RATE = 0.2
_MAX_THROTTLE_LEVEL = 3  # 预算/并发逐级减半，最低 1/8


def classify(url: str) -> str:
    """URL -> 登记表 key。未登记的返回 'other'（管理页会暴露，须补登记）。"""
    u = url or ""
    if "fundsuggest.eastmoney.com" in u:
        return "em_search"
    if "fundcode_search.js" in u:
        return "em_fundcode"
    if "api.fund.eastmoney.com/f10/lsjz" in u:
        return "em_nav"
    if "FundArchivesDatas" in u:
        return "em_holdings"
    if "pingzhongdata" in u:
        return "em_pingzhong"
    if "trends2/get" in u:
        return "em_trends"
    if "ulist.np/get" in u:
        return "em_ulist"
    if "CompanySurvey" in u:
        return "em_f10"
    if "ifzq.gtimg.cn" in u:  # fqkline 含 "kline/get"，须先于东财日线判定
        return "tencent"
    if "kline/get" in u:
        if "push2his.eastmoney.com" in u:
            return "em_kline_his"
        return "em_kline"
    if "rankhandler" in u:
        return "em_rank"
    if "clist/get" in u:
        return "em_sector_flow"
    if "proxy.finance.qq.com" in u and "rank/pt/getRank" in u:
        return "tx_sector_flow"
    if "proxy.finance.qq.com" in u and "rank/hs/getBoardRankList" in u:
        return "tx_stock_flow"
    if "searchapi.eastmoney.com" in u:
        return "em_suggest"
    if "jbgk_" in u:
        return "em_jbgk"
    if "cifm.com" in u:
        return "cifm_isin"
    if "hq.sinajs.cn" in u:
        return "sina"
    if "finance.yahoo.com" in u:
        if "interval=1d" in u and urlparse(u).path.endswith((".T", ".KS")):
            return "yahoo_quotes"
        return "yahoo_trends" if "interval=1m" in u else "yahoo_nav"
    if "ip-api.com" in u:
        return "ipapi"
    if "api.ocr.space" in u:
        return "ocrspace"
    if "fuyao.aicubes.cn" in u:
        if "performance/nav" in u:
            return "fuyao_nav"
        if "portfolio/holdings" in u:
            return "fuyao_holdings"
        if "portfolio/asset-allocation" in u:
            return "fuyao_asset"
        if "prices/historical" in u:
            return "fuyao_kline"
        if "prices/snapshot" in u:
            return "fuyao_snapshot"
        if "portfolio/industry-allocation" in u:
            return "fuyao_industry"
        return "other"
    if "overseas.1234567.com.cn" in u:
        return "overseas_holdings"
    if "openapi.twse.com.tw" in u or "www.tpex.org.tw/openapi" in u:
        return "twse"
    if "query.sse.com.cn" in u:
        return "sse_shares"
    if "szse.cn/api/report" in u:
        return "szse_shares"
    if "quotes.sina.cn" in u:
        return "sina_kline"
    if "d.10jqka.com.cn/v6/line/bk_" in u:
        return "ths_bk"
    if "basic.10jqka.com.cn" in u and "concept.html" in u:
        return "ths_f10_concept"
    if "vip.stock.finance.sina.com.cn" in u and "getHQNodeData" in u:
        return "sina_sector"
    if "guba.eastmoney.com" in u or "gbapi.eastmoney.com" in u:
        return "baro_eastmoney"
    if "guba.sina.cn" in u:
        return "baro_sina"
    if "10jqka.com.cn" in u:
        return "baro_ths"
    if "tgb.cn" in u:
        return "baro_taoguba"
    return "other"


def silence_group_of(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    host = urlparse(url).hostname or ""
    return _HOST_TO_SILENCE.get(host)


@dataclass
class Ticket:
    key: str
    gate_group: Optional[str] = None
    silence_group: Optional[str] = None
    probe: bool = False
    started_at: float = field(default_factory=time.time)


class _Bucket:
    __slots__ = ("tokens", "updated_at")

    def __init__(self, capacity: float, now: float):
        self.tokens = capacity
        self.updated_at = now


class UpstreamManager:
    """放行（预算/并发/熔断/静默）+ 记账（健康/降速）+ 状态快照。

    线程安全：app 事件循环与 barometer 线程池共用同一实例。
    stats/breaker 字典对象恒定（app 侧旧引用兼容），reset 只清空内容。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.stats: dict = {}
        self.breaker: dict = {}
        self._in_flight: dict = {}
        self._gate_in_flight: dict = {}
        self._buckets: dict = {}
        self._gate_buckets: dict = {}
        self._last_start: dict = {}
        self._request_ts: dict = {}   # key -> deque[ts]（近 60s 量）
        self._throttle: dict = {}     # key -> {level, changed_at, consec_ok}
        self._silence: dict = {}      # group -> state dict（落库）
        self._persist = None          # callable(state_dict) 由 app 注入

    # ---------------------------------------------------------- 持久化
    def set_persist(self, fn) -> None:
        self._persist = fn

    def import_silence_state(self, state: Optional[dict]) -> None:
        with self._lock:
            if isinstance(state, dict):
                for group, st in state.items():
                    if group in SILENCE_GROUPS and isinstance(st, dict) \
                            and st.get("state") in ("silenced", "probation"):
                        st = dict(st)
                        # 试探在途时进程崩溃/重启：名额释放，到期可再试探，
                        # 不能因落库的 probe_in_flight 永久卡死。
                        st["probe_in_flight"] = False
                        self._silence[group] = st

    def export_silence_state(self) -> dict:
        with self._lock:
            return {g: dict(st) for g, st in self._silence.items()}

    def _persist_locked(self) -> None:
        if self._persist is not None:
            try:
                self._persist({g: dict(st)
                               for g, st in self._silence.items()})
            except Exception:
                pass  # 落库失败不拖垮数据调用；内存态仍生效

    def reset_for_tests(self) -> None:
        with self._lock:
            self.stats.clear()
            self.breaker.clear()
            self._in_flight.clear()
            self._gate_in_flight.clear()
            self._buckets.clear()
            self._gate_buckets.clear()
            self._last_start.clear()
            self._request_ts.clear()
            self._throttle.clear()
            self._silence.clear()

    # ---------------------------------------------------------- 静默
    def _silence_disabled(self) -> bool:
        return os.environ.get("FUND_UPSTREAM_SILENCE_OFF") == "1"

    def _ensure_silence_locked(self, group: str, now: float) -> dict:
        """首次触及静默组时起算 7 天并落库（部署后第一请求/看管理页）。"""
        st = self._silence.get(group)
        if st is None:
            cfg = SILENCE_GROUPS[group]
            st = {"state": "silenced", "since": now,
                  "until": now + cfg["silence_days"] * 86400,
                  "probe_in_flight": False, "probation_fails": 0}
            self._silence[group] = st
            self._persist_locked()
        return st

    def _silence_status_locked(self, group: str, now: float) -> dict:
        """{state: silenced|probe_ready|probation|normal, until}，含到期推进。"""
        if self._silence_disabled():
            return {"state": "normal", "until": None}
        st = self._ensure_silence_locked(group, now)
        if st["state"] == "silenced":
            if now >= st["until"]:
                return {"state": "probe_ready", "until": st["until"]}
            return {"state": "silenced", "until": st["until"]}
        if st["state"] == "probation":
            if now >= st["until"]:
                del self._silence[group]
                self._persist_locked()
                return {"state": "normal", "until": None}
            return {"state": "probation", "until": st["until"]}
        return {"state": "normal", "until": None}

    def is_silenced_url(self, url: str, now: Optional[float] = None) -> bool:
        """该 URL 当前是否被静默抑制（试探就绪时返回 False，由 acquire
        决定谁拿到唯一的试探名额）。供兜底链提前跳过、免无谓重试。"""
        group = silence_group_of(url)
        if not group:
            return False
        with self._lock:
            return self._silence_status_locked(
                group, now or time.time())["state"] == "silenced"

    # ---------------------------------------------------------- 有效参数
    def _throttle_level_locked(self, key: str) -> int:
        return (self._throttle.get(key) or {}).get("level", 0)

    def _effective_locked(self, spec: SourceSpec, now: float,
                          silence_state: Optional[str] = None,
                          silence_group: Optional[str] = None):
        """(eff_per_min, eff_concurrency)：降速与低频接回叠加取严。"""
        level = self._throttle_level_locked(spec.key)
        per_min = max(1, spec.per_min >> level)
        conc = max(1, spec.concurrency >> level)
        if silence_state == "probation" and silence_group:
            cfg = SILENCE_GROUPS[silence_group]
            per_min = min(per_min, cfg["probation_per_min"])
            conc = min(conc, cfg["probation_concurrency"])
        return per_min, conc

    # ---------------------------------------------------------- 放行
    def _try_acquire_locked(self, key: str, url: Optional[str],
                            now: float):
        """(ticket|None, wait_secs, suppress_reason|None)。"""
        spec = SPEC_BY_KEY.get(key)
        if spec is None:  # 未登记源：不放行，逼补登记（管理页暴露）
            return None, 0.0, "unregistered source"
        group = silence_group_of(url)
        silence_state = None
        if group:
            status = self._silence_status_locked(group, now)
            silence_state = status["state"]
            if silence_state == "silenced":
                return None, 0.0, (
                    f"silenced until {int(status['until'])} "
                    f"({SILENCE_GROUPS[group]['reason']})")
            if silence_state == "probe_ready" and \
                    self._silence[group].get("probe_in_flight"):
                return None, 0.0, "silence probe in flight"
        br = self.breaker.get(key)
        if br and now < br.get("open_until", 0):
            return None, 0.0, "circuit open"
        eff_per_min, eff_conc = self._effective_locked(
            spec, now, silence_state, group)
        waits = []
        if self._in_flight.get(key, 0) >= eff_conc:
            waits.append(0.2)
        gate = spec.gate_group
        if gate and self._gate_in_flight.get(gate, 0) >= \
                GATE_GROUPS[gate]["concurrency"]:
            waits.append(0.2)
        if spec.min_interval:
            wait = self._last_start.get(key, 0.0) + spec.min_interval - now
            if wait > 0:
                waits.append(wait)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Bucket(float(spec.per_min), now)
        self._refill(bucket, eff_per_min, spec.per_min, now)
        if bucket.tokens < 1.0:
            waits.append((1.0 - bucket.tokens) / (eff_per_min / 60.0))
        gate_bucket = None
        if gate:
            gate_bucket = self._gate_buckets.get(gate)
            if gate_bucket is None:
                gate_bucket = self._gate_buckets[gate] = _Bucket(
                    float(GATE_GROUPS[gate]["per_min"]), now)
            self._refill(gate_bucket, GATE_GROUPS[gate]["per_min"],
                         GATE_GROUPS[gate]["per_min"], now)
            if gate_bucket.tokens < 1.0:
                waits.append((1.0 - gate_bucket.tokens)
                             / (GATE_GROUPS[gate]["per_min"] / 60.0))
        if waits:
            return None, max(waits), None
        # 全部通过才消费：令牌、在途、试探名额。
        bucket.tokens -= 1.0
        if gate_bucket is not None:
            gate_bucket.tokens -= 1.0
        self._in_flight[key] = self._in_flight.get(key, 0) + 1
        if gate:
            self._gate_in_flight[gate] = \
                self._gate_in_flight.get(gate, 0) + 1
        self._last_start[key] = now
        ts = self._request_ts.setdefault(key, deque())
        ts.append(now)
        while ts and ts[0] < now - 60:
            ts.popleft()
        probe = silence_state == "probe_ready"
        if probe:
            self._silence[group]["probe_in_flight"] = True
            self._persist_locked()
        return Ticket(key=key, gate_group=gate, silence_group=group,
                      probe=probe), 0.0, None

    @staticmethod
    def _refill(bucket: _Bucket, eff_per_min: int, capacity: int,
                now: float) -> None:
        elapsed = max(0.0, now - bucket.updated_at)
        bucket.tokens = min(float(capacity),
                            bucket.tokens + elapsed * eff_per_min / 60.0)
        bucket.updated_at = now

    async def acquire(self, key: str, url: Optional[str] = None,
                      max_wait: float = 10.0) -> Ticket:
        """异步放行：预算/并发排队 pacing，静默/熔断/超等待快速失败。"""
        deadline = time.monotonic() + max_wait
        while True:
            with self._lock:
                ticket, wait, reason = self._try_acquire_locked(
                    key, url, time.time())
            if ticket is not None:
                return ticket
            if reason is not None:
                raise UpstreamSuppressed(key, reason)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamSuppressed(
                    key, "budget/concurrency wait exceeded")
            await asyncio.sleep(min(wait, remaining, 0.25))

    def acquire_sync(self, key: str, url: Optional[str] = None,
                     max_wait: float = 30.0) -> Ticket:
        """同步放行（barometer 线程池 / IP 归属地 / Baostock）。"""
        deadline = time.monotonic() + max_wait
        while True:
            with self._lock:
                ticket, wait, reason = self._try_acquire_locked(
                    key, url, time.time())
            if ticket is not None:
                return ticket
            if reason is not None:
                raise UpstreamSuppressed(key, reason)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamSuppressed(
                    key, "budget/concurrency wait exceeded")
            time.sleep(min(wait, remaining, 0.25))

    def release(self, ticket: Optional[Ticket]) -> None:
        if ticket is None:
            return
        with self._lock:
            self._in_flight[ticket.key] = max(
                0, self._in_flight.get(ticket.key, 0) - 1)
            if ticket.gate_group:
                self._gate_in_flight[ticket.gate_group] = max(
                    0, self._gate_in_flight.get(ticket.gate_group, 0) - 1)

    # ---------------------------------------------------------- 记账
    def breaker_open(self, key: str) -> bool:
        with self._lock:
            br = self.breaker.get(key)
            return bool(br and time.time() < br.get("open_until", 0))

    def note_breaker(self, key: str, ok: bool) -> None:
        """仅熔断记账（兼容旧 _breaker_note；正常路径走 record）。"""
        with self._lock:
            self._note_breaker_locked(key, ok, time.time())

    def _note_breaker_locked(self, key: str, ok: bool, now: float) -> None:
        if ok:
            self.breaker.pop(key, None)
            return
        spec = SPEC_BY_KEY.get(key)
        fails_cap = spec.breaker_fails if spec else 3
        secs = spec.breaker_secs if spec else 60
        br = self.breaker.setdefault(key, {"fails": 0, "open_until": 0.0})
        br["fails"] += 1
        if br["fails"] >= fails_cap:
            br["open_until"] = now + secs

    def record(self, key: str, ok: bool, err: Optional[str] = None,
               ticket: Optional[Ticket] = None) -> None:
        """一次上游调用结果：健康统计 + 熔断 + 自动降速 + 静默推进。"""
        now = time.time()
        with self._lock:
            st = self.stats.setdefault(key, {
                "ok": 0, "fail": 0, "last_ok": None, "last_fail": None,
                "last_error": None, "consec_fail": 0, "events": []})
            if ok:
                st["ok"] += 1
                st["last_ok"] = now
                st["consec_fail"] = 0
            else:
                st["fail"] += 1
                st["last_fail"] = now
                st["consec_fail"] += 1
                st["last_error"] = (err or "")[:300] or None
            st["events"].append((now, ok))
            cutoff = now - FLOW_WINDOW - 60
            while st["events"] and st["events"][0][0] < cutoff:
                st["events"].pop(0)
            self._note_breaker_locked(key, ok, now)
            self._adapt_locked(key, ok, now)
            if ticket is not None and ticket.silence_group:
                self._silence_outcome_locked(ticket, ok, now)

    def _adapt_locked(self, key: str, ok: bool, now: float) -> None:
        th = self._throttle.setdefault(
            key, {"level": 0, "changed_at": 0.0, "consec_ok": 0})
        th["consec_ok"] = th["consec_ok"] + 1 if ok else 0
        events = [(ts, o) for ts, o in
                  (self.stats.get(key) or {}).get("events", [])
                  if now - ts <= _ADAPT_WINDOW]
        samples = len(events)
        fail_rate = (sum(1 for _, o in events if not o) / samples
                     if samples else 0.0)
        if not ok and samples >= _ADAPT_MIN_SAMPLES \
                and fail_rate >= _ADAPT_FAIL_RATE \
                and th["level"] < _MAX_THROTTLE_LEVEL \
                and now - th["changed_at"] >= 20:
            th["level"] += 1
            th["changed_at"] = now
            th["consec_ok"] = 0
        elif ok and th["level"] > 0 and now - th["changed_at"] >= 60 and (
                th["consec_ok"] >= 10
                or (samples >= _ADAPT_MIN_SAMPLES
                    and fail_rate < _ADAPT_RECOVER_RATE)):
            th["level"] -= 1
            th["changed_at"] = now
            th["consec_ok"] = 0

    def _silence_outcome_locked(self, ticket: Ticket, ok: bool,
                                now: float) -> None:
        group = ticket.silence_group
        cfg = SILENCE_GROUPS[group]
        st = self._silence.get(group)
        if st is None:
            return
        if ticket.probe:
            st["probe_in_flight"] = False
            if ok:
                st.update({"state": "probation",
                           "until": now + cfg["probation_secs"],
                           "probation_fails": 0})
            else:
                st.update({"state": "silenced", "since": now,
                           "until": now + cfg["silence_days"] * 86400})
            self._persist_locked()
        elif st.get("state") == "probation":
            if ok:
                st["probation_fails"] = 0
            else:
                st["probation_fails"] = st.get("probation_fails", 0) + 1
                if st["probation_fails"] >= 3:
                    st.update({"state": "silenced", "since": now,
                               "until": now + cfg["silence_days"] * 86400,
                               "probation_fails": 0})
                    self._persist_locked()

    # ---------------------------------------------------------- 快照
    def snapshot(self, now: Optional[float] = None) -> list:
        """每源一行管理状态（管理页「上游接口」区数据源）。"""
        now = now or time.time()
        out = []
        with self._lock:
            for spec in SPECS:
                st = self.stats.get(spec.key) or {}
                events = [(ts, o) for ts, o in st.get("events", [])
                          if now - ts <= _ADAPT_WINDOW]
                samples = len(events)
                fail_rate = (round(sum(1 for _, o in events if not o)
                                   / samples, 3) if samples else None)
                # 该源是否落在静默主机上（按登记用途判定：push2 系源）
                sil = None
                if spec.silence_group:
                    sil = self._silence_status_locked(
                        spec.silence_group, now)
                eff_per_min, eff_conc = self._effective_locked(
                    spec, now, sil["state"] if sil else None,
                    spec.silence_group)
                br = self.breaker.get(spec.key) or {}
                breaker_until = br.get("open_until") or None
                if breaker_until and breaker_until <= now:
                    breaker_until = None
                level = self._throttle_level_locked(spec.key)
                ts = self._request_ts.get(spec.key) or deque()
                used_last_min = sum(1 for t in ts if now - t <= 60)
                if sil and sil["state"] == "silenced":
                    health = "静默"
                elif sil and sil["state"] == "probe_ready":
                    health = "待试探"
                elif sil and sil["state"] == "probation":
                    health = "低频接回"
                elif breaker_until:
                    health = "熔断"
                elif level > 0:
                    health = f"降速L{level}"
                elif st.get("consec_fail", 0) >= 1 and \
                        (st.get("last_fail") or 0) > (st.get("last_ok") or 0):
                    health = "异常"
                elif st.get("ok") or st.get("fail"):
                    health = "正常"
                else:
                    health = "无记录"
                out.append({
                    "key": spec.key, "name": spec.name,
                    "provider": spec.provider, "purpose": spec.purpose,
                    "role": spec.role, "group": spec.group,
                    "budget_per_min": spec.per_min,
                    "eff_per_min": eff_per_min,
                    "used_last_min": used_last_min,
                    "concurrency": spec.concurrency,
                    "eff_concurrency": eff_conc,
                    "in_flight": self._in_flight.get(spec.key, 0),
                    "breaker_fails": spec.breaker_fails,
                    "breaker_secs": spec.breaker_secs,
                    "breaker_until": breaker_until,
                    "throttle_level": level,
                    "silence_state": sil["state"] if sil else None,
                    "silence_until": sil["until"] if sil else None,
                    "health": health,
                    "success_count": st.get("ok", 0),
                    "fail_count": st.get("fail", 0),
                    "consec_fail": st.get("consec_fail", 0),
                    "fail_rate_5m": fail_rate,
                    "last_ok": st.get("last_ok"),
                    "last_fail": st.get("last_fail"),
                    "last_error": st.get("last_error"),
                })
        return out

    def data_flow_ok(self, now: Optional[float] = None) -> bool:
        """既有数据流异常判定（核心源 10 分钟内全失败才异常）。"""
        now = now or time.time()
        fails = successes = 0
        consec_bad = False
        with self._lock:
            for key in CRITICAL_SOURCES:
                st = self.stats.get(key)
                if not st:
                    continue
                if st["consec_fail"] >= 3:
                    consec_bad = True
                for ts, ok in st["events"]:
                    if now - ts <= FLOW_WINDOW:
                        if ok:
                            successes += 1
                        else:
                            fails += 1
        if successes > 0:
            return True
        if fails >= 5:
            return False
        if consec_bad and fails >= 3:
            return False
        return True


manager = UpstreamManager()
