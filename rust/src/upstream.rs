//! Upstream adapter layer: port of upstream_registry.py (46 sources) +
//! app.py upstream_get / _validate_upstream_payload.
//! Shadow default: transport disabled => zero real upstream calls.
//! Enable explicitly with FUND_UPSTREAM_ENABLE=1 (curl transport).

use crate::timeutil::*;
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Condvar, Mutex};

#[derive(Clone, Debug)]
pub struct SourceSpec {
    pub key: &'static str, pub name: &'static str, pub provider: &'static str,
    pub purpose: &'static str, pub role: &'static str, pub group: &'static str,
    pub per_min: i64, pub concurrency: i64, pub breaker_fails: i64,
    pub breaker_secs: i64, pub timeout_cap: f64, pub min_interval: f64,
    pub gate_group: Option<&'static str>, pub silence_group: Option<&'static str>,
}
#[allow(clippy::too_many_arguments)]
const fn spec(key: &'static str, name: &'static str, provider: &'static str,
    purpose: &'static str, role: &'static str, group: &'static str,
    per_min: i64, concurrency: i64, breaker_fails: i64, breaker_secs: i64,
    timeout_cap: f64, min_interval: f64,
    gate_group: Option<&'static str>, silence_group: Option<&'static str>) -> SourceSpec {
    SourceSpec { key, name, provider, purpose, role, group, per_min, concurrency,
        breaker_fails, breaker_secs, timeout_cap, min_interval, gate_group, silence_group }
}
pub const SPECS: &[SourceSpec] = &[
    spec("em_search","东财基金搜索","东方财富","基金搜索、基金类型（FTYPE，QDII/债基判定）","主源","基金搜索",60,4,3,60,10.0,0.0,None,None),
    spec("em_fundcode","东财全量基金代码表","东方财富","fundcode_search.js 全量代码表（搜索兜底，24h 缓存）","兜底","基金搜索",2,1,3,60,30.0,0.0,None,None),
    spec("em_nav","东财官方净值 lsjz","东方财富","基金官方净值与涨跌幅（含 β 回测净值历史）","主源","基金净值",180,6,3,60,15.0,0.0,None,None),
    spec("em_holdings","东财前十大持仓 jjcc","东方财富","基金最新披露前十大重仓股与报告期","主源","基金持仓",60,4,3,60,15.0,0.0,None,None),
    spec("em_pingzhong","东财 pingzhongdata","东方财富","股票仓位（未披露补齐）、持仓市场映射","主源","股票仓位",30,3,3,60,30.0,0.0,None,None),
    spec("em_trends","东财分时 trends2","东方财富","股票分钟分时（估值曲线）；美/日/韩/台股主源，A/港股备用（push2 系静默中，见 SILENCE_GROUPS）","备用","分时曲线",60,4,3,60,15.0,0.0,None,Some("em_push")),
    spec("em_ulist","东财批量行情 ulist","东方财富","日/韩股持仓批量行情（新浪不覆盖；push2delay 静默中）","主源","股票行情",30,3,3,60,15.0,0.0,None,Some("em_push")),
    spec("twse","台湾证交所/柜买 OpenAPI","台湾证交所","台股最新一日行情（TWSE 上市 + TPEx 上柜，零鉴权；QDII 台股持仓兜底）","兜底","股票行情",12,2,3,60,15.0,0.0,None,None),
    spec("yahoo_quotes","Yahoo 日韩行情","Yahoo Finance","日/韩股最新一日行情（东财 ulist 失败时兜底，仅 176/177）","兜底","股票行情",30,3,3,300,15.0,0.0,Some("yahoo"),None),
    spec("em_f10","东财 F10 行业","东方财富","A股持仓行业（板块识别，证监会行业）","主源","行业板块",120,2,3,60,10.0,0.3,Some("f10"),None),
    spec("em_kline","东财股票日线","东方财富","股票日线收盘价（β 校准/可信度回测；push2 主机静默中）","主源","股票日线",60,5,3,60,15.0,0.0,None,Some("em_push")),
    spec("em_kline_his","东财股票日线（历史主机）","东方财富","股票日线 kline（push2his 主机；量潮成交额日更，静默中）","主源","股票日线",60,5,3,60,15.0,0.0,None,Some("em_push")),
    spec("em_sector_flow","东财板块资金流 clist","东方财富","行业板块主力净流入榜（push2 主机，静默中）","主源","排行榜",6,1,3,60,15.0,0.0,None,Some("em_push")),
    spec("tx_sector_flow","腾讯板块资金流 getRank","腾讯","行业（申万 31）/概念（约 811）板块主力净流入榜；东财 push2 静默/失败时兜底，腾讯主力口径与东财不混比","兜底","排行榜",12,2,3,120,10.0,0.2,Some("tencent_rank"),None),
    spec("tx_stock_flow","腾讯个股资金流 getBoardRankList","腾讯","全市场个股主力净流入榜（约 5580 只分页快照，5 分钟缓存；腾讯主力口径）","主源","排行榜",30,2,3,300,10.0,0.1,Some("tencent_rank"),None),
    spec("em_rank","东财排行榜 rankhandler","东方财富","全市场基金涨跌数据（涨幅榜/波动率榜池子）","主源","排行榜",12,2,3,60,30.0,0.0,None,None),
    spec("em_suggest","东财代码联想","东方财富","指数与日/韩/台股代码解析","主源","其他",60,4,3,60,10.0,0.0,None,None),
    spec("em_jbgk","东财 F10 基金概况","东方财富","联接基金跟踪标的、互认基金 ISIN 查询","主源","其他",30,3,3,60,15.0,0.0,None,None),
    spec("cifm_isin","中基协/基金公司页 ISIN","cifm.com","互认基金 ISIN 兜底查询","兜底","其他",12,2,3,60,10.0,0.0,None,None),
    spec("sina","新浪行情","新浪","A/港/美股持仓实时行情（港股 rt_hk 实时前缀，含盘前盘后，估值核心）","主源","股票行情",120,6,3,60,10.0,0.0,None,None),
    spec("yahoo_nav","Yahoo 净值","Yahoo Finance","香港互认基金净值（东财无此数据）","主源","基金净值",30,3,3,300,15.0,0.0,Some("yahoo"),None),
        spec("yahoo_index","Yahoo 指数日线","Yahoo Finance","美股指数日线（^VXN/^NDX 等，美股页；与互认基金净值分开熔断，MRF 常年 404 不再拖停指数）","主源","股票日线",6,2,3,300,15.0,0.0,Some("yahoo"),None),
spec("yahoo_trends","Yahoo 分时","Yahoo Finance","股票 1 分钟分时（最后兜底；A/港股延迟约 15 分钟）","兜底","分时曲线",60,4,3,120,15.0,0.0,Some("yahoo"),None),
    spec("tencent","腾讯分时/日线","腾讯","A/港股分钟分时实时主源（估值曲线）+ ifzq 日线兜底","主源","分时曲线",120,4,12,15,10.0,0.0,None,None),
    spec("ipapi","IP 归属地","ip-api.com","登录 IP 省市（管理页用户列表）","主源","其他",30,2,3,60,5.0,0.0,None,None),
    spec("danjuan_nav","蛋卷净值","蛋卷基金","基金官方净值第二源（东财 lsjz 失败/缺失时兜底，涨跌幅按相邻净值自算；免费免登录低频）","兜底","基金净值",30,2,3,60,10.0,0.5,None,None),
    spec("xueqiu","雪球行情","雪球","A/港/美股实时报价备胎（匿名 cookie 播种，风控强只低频兜底，不进分钟轮转）","兜底","股票行情",12,1,3,300,10.0,1.0,None,None),
    spec("fuyao_nav","同花顺净值","同花顺","基金官方净值（东财 lsjz 与蛋卷均失败时兜底，涨跌幅按相邻净值自算）","兜底","基金净值",60,4,3,60,15.0,0.0,Some("fuyao"),None),
    spec("fuyao_holdings","同花顺持仓","同花顺","基金前十大持仓（东财 jjcc 失败时兜底）","兜底","基金持仓",60,4,3,60,15.0,0.0,Some("fuyao"),None),
    spec("overseas_holdings","天天基金海外档案","天天基金","QDII 海外持仓（东财 jjcc 与同花顺均为空时兜底，仅试点基金）","兜底","基金持仓",30,3,3,60,15.0,0.0,None,None),
    spec("fuyao_asset","同花顺资产配置","同花顺","股票仓位（东财 pingzhongdata 失败时兜底）","兜底","股票仓位",60,4,3,60,15.0,0.0,Some("fuyao"),None),
    spec("fuyao_kline","同花顺日线","同花顺","A股日线收盘价（东财日线失败时兜底，仅A股）","兜底","股票日线",60,4,3,60,15.0,0.0,Some("fuyao"),None),
    spec("fuyao_snapshot","同花顺A股快照","同花顺","A股实时行情（新浪失败时兜底，仅A股）","兜底","股票行情",60,4,3,60,15.0,0.0,Some("fuyao"),None),
    spec("fuyao_industry","同花顺行业配置","同花顺","基金行业配置（东财 F10 行业失败时兜底，基金层面口径）","兜底","行业板块",60,4,3,60,15.0,0.0,Some("fuyao"),None),
    spec("sse_shares","上交所ETF份额","上海证券交易所","宽基资金：沪市 ETF 每日基金份额（官方规模披露）","主源","宽基资金",12,2,3,60,15.0,0.0,None,None),
    spec("szse_shares","深交所ETF份额","深圳证券交易所","宽基资金：深市 ETF 每日基金份额（官方规模披露 xlsx）","主源","宽基资金",12,2,3,60,15.0,0.0,None,None),
    spec("sina_kline","新浪K线","新浪","宽基资金：沪深300日线收盘 + ETF 5分钟成交（尾盘占比/同进度倍数）","主源","宽基资金",30,3,3,60,15.0,0.0,None,None),
    spec("ths_bk","同花顺板块指数","同花顺","细主题板块指数实时+日线（bk today/last，涨跌与连涨天数）","主源","行业板块",120,6,3,60,10.0,0.0,None,None),
    spec("ths_f10_concept","同花顺F10概念","同花顺","A股逐股概念标签（细主题股票映射回填，限速增量；200 空=软限流）","主源","行业板块",120,2,3,60,10.0,0.3,Some("f10"),None),
    spec("sina_sector","新浪板块成分","新浪","锂矿/CXO 节点成分股（细主题映射补充，同花顺无同名指数）","主源","行业板块",30,3,3,60,10.0,0.0,None,None),
    spec("baostock","Baostock 成交额","Baostock","A股量潮指数成交额日更兜底（socket 协议，单连接串行）","兜底","其他",12,1,3,60,60.0,0.0,None,None),
    spec("ocrspace","OCR.space 识别","OCR.space","持仓截图 OCR（用户触发，免费额度）","主源","其他",30,2,3,60,30.0,0.0,None,None),
    spec("baro_eastmoney","晴雨表·东财股吧","东方财富","大A晴雨表社区渠道（每交易日 16:30 采集）","主源","晴雨表",300,10,3,60,12.0,0.0,Some("barometer"),None),
    spec("baro_sina","晴雨表·新浪股吧","新浪","大A晴雨表社区渠道（每交易日 16:30 采集）","主源","晴雨表",180,5,3,60,12.0,0.0,Some("barometer"),None),
    spec("baro_ths","晴雨表·同花顺","同花顺","大A晴雨表社区渠道（每交易日 16:30 采集）","主源","晴雨表",120,3,3,60,12.0,0.0,Some("barometer"),None),
    spec("baro_taoguba","晴雨表·淘股吧","淘股吧","大A晴雨表社区渠道（每交易日 16:30 采集）","主源","晴雨表",180,6,3,60,12.0,0.0,Some("barometer"),None),];
pub fn spec_by_key(key: &str) -> Option<&'static SourceSpec> {
    SPECS.iter().find(|s| s.key == key)
}
pub const GATE_GROUPS: &[(&str, i64, i64)] = &[
    ("fuyao", 120, 4), ("yahoo", 60, 4), ("f10", 120, 2),
    ("barometer", 600, 24), ("tencent_rank", 30, 2),
];
pub fn gate_group(name: &str) -> Option<(i64, i64)> {
    GATE_GROUPS.iter().find(|g| g.0 == name).map(|g| (g.1, g.2))
}
pub const GROUP_ORDER: &[&str] = &["基金净值","基金持仓","股票仓位","分时曲线","股票行情",
    "股票日线","宽基资金","基金搜索","排行榜","行业板块","晴雨表","其他"];
pub const CRITICAL_SOURCES: &[&str] = &["sina","em_nav","em_holdings","em_trends","em_ulist"];
pub const SILENCE_HOSTS: &[&str] = &["push2.eastmoney.com","push2his.eastmoney.com",
    "push2delay.eastmoney.com"];
pub const SILENCE_DAYS: i64 = 7;
pub const PROBATION_SECS: f64 = 86400.0;
pub const PROBATION_PER_MIN: i64 = 6;
pub const PROBATION_CONCURRENCY: i64 = 1;
pub const SILENCE_REASON: &str = "sj2 长期 502（封禁态），静默 7 天后单发试探";
const FLOW_WINDOW: f64 = 600.0;
const ADAPT_WINDOW: f64 = 300.0;
const ADAPT_MIN_SAMPLES: usize = 4;
const ADAPT_FAIL_RATE: f64 = 0.5;
const ADAPT_RECOVER_RATE: f64 = 0.2;
const MAX_THROTTLE_LEVEL: i64 = 3;

pub fn classify(url: &str) -> &'static str {
    let u = url;
    let has = |s: &str| u.contains(s);
    if has("fundsuggest.eastmoney.com") { return "em_search"; }
    if has("fundcode_search.js") { return "em_fundcode"; }
    if has("api.fund.eastmoney.com/f10/lsjz") { return "em_nav"; }
    if has("FundArchivesDatas") { return "em_holdings"; }
    if has("pingzhongdata") { return "em_pingzhong"; }
    if has("trends2/get") { return "em_trends"; }
    if has("ulist.np/get") { return "em_ulist"; }
    if has("CompanySurvey") { return "em_f10"; }
    if has("ifzq.gtimg.cn") { return "tencent"; }
    if has("kline/get") {
        return if has("push2his.eastmoney.com") { "em_kline_his" } else { "em_kline" };
    }
    if has("rankhandler") { return "em_rank"; }
    if has("clist/get") { return "em_sector_flow"; }
    if has("proxy.finance.qq.com") && has("rank/pt/getRank") { return "tx_sector_flow"; }
    if has("proxy.finance.qq.com") && has("rank/hs/getBoardRankList") { return "tx_stock_flow"; }
    if has("searchapi.eastmoney.com") { return "em_suggest"; }
    if has("jbgk_") { return "em_jbgk"; }
    if has("cifm.com") { return "cifm_isin"; }
    if has("hq.sinajs.cn") { return "sina"; }
    if has("finance.yahoo.com") {
        // Index symbols (^VXN/^NDX, raw or %5E-encoded) get their own
        // breaker: MRF NAV 404s must not silence the US market page.
        if has("chart/%5E") || has("chart/%5e") || has("chart/^") {
            return "yahoo_index";
        }
        let path = url_path(u);
        if has("interval=1d") && (path.ends_with(".T") || path.ends_with(".KS")) {
            return "yahoo_quotes";
        }
        return if has("interval=1m") { "yahoo_trends" } else { "yahoo_nav" };
    }
    if has("ip-api.com") { return "ipapi"; }
    if has("api.ocr.space") { return "ocrspace"; }
    if has("fuyao.aicubes.cn") {
        if has("performance/nav") { return "fuyao_nav"; }
        if has("portfolio/holdings") { return "fuyao_holdings"; }
        if has("portfolio/asset-allocation") { return "fuyao_asset"; }
        if has("prices/historical") { return "fuyao_kline"; }
        if has("prices/snapshot") { return "fuyao_snapshot"; }
        if has("portfolio/industry-allocation") { return "fuyao_industry"; }
        return "other";
    }
    if has("danjuanfunds.com") { return "danjuan_nav"; }
    if has("xueqiu.com") { return "xueqiu"; }
    if has("overseas.1234567.com.cn") { return "overseas_holdings"; }
    if has("openapi.twse.com.tw") || has("www.tpex.org.tw/openapi") { return "twse"; }
    if has("query.sse.com.cn") { return "sse_shares"; }
    if has("szse.cn/api/report") { return "szse_shares"; }
    if has("quotes.sina.cn") { return "sina_kline"; }
    if has("d.10jqka.com.cn/v6/line/bk_") { return "ths_bk"; }
    if has("basic.10jqka.com.cn") && has("concept.html") { return "ths_f10_concept"; }
    if has("vip.stock.finance.sina.com.cn") && has("getHQNodeData") { return "sina_sector"; }
    if has("guba.eastmoney.com") || has("gbapi.eastmoney.com") { return "baro_eastmoney"; }
    if has("guba.sina.cn") { return "baro_sina"; }
    if has("10jqka.com.cn") { return "baro_ths"; }
    if has("tgb.cn") { return "baro_taoguba"; }
    "other"
}
pub fn url_host(url: &str) -> String {
    let rest = url.split("://").nth(1).unwrap_or(url);
    rest.split(['/', '?', '#']).next().unwrap_or("")
        .split('@').last().unwrap_or("").split(':').next().unwrap_or("")
        .to_ascii_lowercase()
}
pub fn url_path(url: &str) -> String {
    let rest = url.split("://").nth(1).unwrap_or(url);
    match rest.find('/') {
        Some(i) => rest[i..].split(['?', '#']).next().unwrap_or("").to_string(),
        None => String::new(),
    }
}
pub fn query_param(url: &str, name: &str) -> Option<String> {
    let q = url.split('?').nth(1)?;
    for part in q.split('&') {
        let mut it = part.splitn(2, '=');
        if it.next() == Some(name) { return it.next().map(|s| s.to_string()); }
    }
    None
}
pub fn silence_group_of(url: Option<&str>) -> Option<&'static str> {
    let url = url?;
    if SILENCE_HOSTS.contains(&url_host(url).as_str()) { Some("em_push") } else { None }
}

#[derive(Clone, Debug)]
pub struct Ticket {
    pub key: String, pub gate_group: Option<String>,
    pub silence_group: Option<String>, pub probe: bool,
}
#[derive(Clone, Debug)]
pub struct Suppressed { pub key: String, pub reason: String }
impl std::fmt::Display for Suppressed {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        write!(f, "upstream suppressed: {} {}", self.key, self.reason)
    }
}

#[derive(Clone, Default)]
struct Stats { ok: i64, fail: i64, last_ok: Option<f64>, last_fail: Option<f64>,
    last_error: Option<String>, consec_fail: i64, events: VecDeque<(f64, bool)> }
#[derive(Clone, Default)]
struct Breaker { fails: i64, open_until: f64 }
#[derive(Clone)]
struct Bucket { tokens: f64, updated_at: f64 }
#[derive(Clone, Default)]
struct Throttle { level: i64, changed_at: f64, consec_ok: i64 }
#[derive(Clone, Debug)]
pub struct SilenceState { pub state: String, pub since: Option<f64>,
    pub until: f64, pub probe_in_flight: bool, pub probation_fails: i64 }

pub struct Manager {
    stats: HashMap<String, Stats>,
    breaker: HashMap<String, Breaker>,
    in_flight: HashMap<String, i64>,
    gate_in_flight: HashMap<String, i64>,
    buckets: HashMap<String, Bucket>,
    gate_buckets: HashMap<String, Bucket>,
    last_start: HashMap<String, f64>,
    request_ts: HashMap<String, VecDeque<f64>>,
    throttle: HashMap<String, Throttle>,
    silence: HashMap<String, SilenceState>,
    silence_off: bool,
    persist: Option<Arc<dyn Fn(&Value) + Send + Sync>>,
    /// Silence state awaiting persistence. The persist callback does
    /// DB/file IO (writer busy_timeout up to 5s); it must never run
    /// while the manager Mutex is held or data_flow_ok (/api/config)
    /// queues behind it. Callers drain this after dropping the lock
    /// (UpstreamClient::with_manager).
    pending_persist: Option<Value>,
}
impl Default for Manager { fn default() -> Self { Self::new() } }
impl Manager {
    pub fn new() -> Self {
        Manager { stats: HashMap::new(), breaker: HashMap::new(),
            in_flight: HashMap::new(), gate_in_flight: HashMap::new(),
            buckets: HashMap::new(), gate_buckets: HashMap::new(),
            last_start: HashMap::new(), request_ts: HashMap::new(),
            throttle: HashMap::new(), silence: HashMap::new(),
            silence_off: std::env::var("FUND_UPSTREAM_SILENCE_OFF").map(|v| v == "1").unwrap_or(false),
            persist: None, pending_persist: None }
    }
    pub fn set_silence_off(&mut self, off: bool) { self.silence_off = off; }
    pub fn set_persist(&mut self, f: impl Fn(&Value) + Send + Sync + 'static) {
        self.persist = Some(Arc::new(f));
    }
    /// Drain a deferred silence-state persist, if any. The returned
    /// callback must be invoked only after the manager lock is dropped.
    pub fn take_pending_persist(&mut self)
        -> Option<(Arc<dyn Fn(&Value) + Send + Sync>, Value)> {
        match (self.persist.clone(), self.pending_persist.take()) {
            (Some(cb), Some(state)) => Some((cb, state)),
            _ => None,
        }
    }
    pub fn import_silence_state(&mut self, state: &Value) {
        if let Some(obj) = state.as_object() {
            for (group, st) in obj {
                if group != "em_push" { continue; }
                let s = st.get("state").and_then(|v| v.as_str()).unwrap_or("");
                if s != "silenced" && s != "probation" { continue; }
                self.silence.insert(group.clone(), SilenceState {
                    state: s.to_string(),
                    since: st.get("since").and_then(|v| v.as_f64()),
                    until: st.get("until").and_then(|v| v.as_f64()).unwrap_or(0.0),
                    probe_in_flight: false, // crash recovery, as Python
                    probation_fails: st.get("probation_fails").and_then(|v| v.as_i64()).unwrap_or(0),
                });
            }
        }
    }
    pub fn export_silence_state(&self) -> Value {
        let mut out = serde_json::Map::new();
        for (g, st) in &self.silence {
            out.insert(g.clone(), json!({"state": st.state, "since": st.since,
                "until": st.until, "probe_in_flight": st.probe_in_flight,
                "probation_fails": st.probation_fails}));
        }
        Value::Object(out)
    }
    /// Queue (do not run) a silence-state persist; see pending_persist.
    /// Latest state wins: the export is the full silence map.
    fn persist_locked(&mut self) {
        if self.persist.is_some() {
            self.pending_persist = Some(self.export_silence_state());
        }
    }
    pub fn reset_for_tests(&mut self) {
        self.stats.clear(); self.breaker.clear(); self.in_flight.clear();
        self.gate_in_flight.clear(); self.buckets.clear(); self.gate_buckets.clear();
        self.last_start.clear(); self.request_ts.clear(); self.throttle.clear();
        self.silence.clear();
    }
    fn ensure_silence(&mut self, group: &str, now: f64) -> &mut SilenceState {
        if !self.silence.contains_key(group) {
            self.silence.insert(group.to_string(), SilenceState {
                state: "silenced".into(), since: Some(now),
                until: now + SILENCE_DAYS as f64 * 86400.0,
                probe_in_flight: false, probation_fails: 0 });
            self.persist_locked();
        }
        self.silence.get_mut(group).unwrap()
    }
    /// (state, until): silenced|probe_ready|probation|normal, with expiry advance.
    fn silence_status(&mut self, group: &str, now: f64) -> (String, Option<f64>) {
        if self.silence_off { return ("normal".into(), None); }
        let st = self.ensure_silence(group, now).clone();
        match st.state.as_str() {
            "silenced" => {
                if now >= st.until { ("probe_ready".into(), Some(st.until)) }
                else { ("silenced".into(), Some(st.until)) }
            }
            "probation" => {
                if now >= st.until {
                    self.silence.remove(group);
                    self.persist_locked();
                    ("normal".into(), None)
                } else { ("probation".into(), Some(st.until)) }
            }
            _ => ("normal".into(), None),
        }
    }
    pub fn is_silenced_url(&mut self, url: &str, now: f64) -> bool {
        match silence_group_of(Some(url)) {
            None => false,
            Some(g) => self.silence_status(g, now).0 == "silenced",
        }
    }
    fn throttle_level(&self, key: &str) -> i64 {
        self.throttle.get(key).map(|t| t.level).unwrap_or(0)
    }
    fn effective(&self, spec: &SourceSpec, silence_state: Option<&str>) -> (i64, i64) {
        let level = self.throttle_level(spec.key);
        let mut per_min = (spec.per_min >> level).max(1);
        let mut conc = (spec.concurrency >> level).max(1);
        if silence_state == Some("probation") {
            per_min = per_min.min(PROBATION_PER_MIN);
            conc = conc.min(PROBATION_CONCURRENCY);
        }
        (per_min, conc)
    }
    fn refill(bucket: &mut Bucket, eff_per_min: i64, capacity: i64, now: f64) {
        // Callers pass a base `now` captured at compute start, which can
        // be stale vs another thread's fresher refill. Never rewind
        // updated_at (that would mint extra tokens for the next caller).
        if now <= bucket.updated_at { return; }
        let elapsed = now - bucket.updated_at;
        bucket.tokens = (bucket.tokens + elapsed * eff_per_min as f64 / 60.0)
            .min(capacity as f64);
        bucket.updated_at = now;
    }
    /// (ticket, wait_secs, suppress_reason) — mirror of _try_acquire_locked.
    pub fn try_acquire(&mut self, key: &str, url: Option<&str>, now: f64)
        -> (Option<Ticket>, f64, Option<String>) {
        let Some(spec) = spec_by_key(key) else {
            return (None, 0.0, Some("unregistered source".into()));
        };
        let spec = spec.clone();
        let group = silence_group_of(url);
        let mut silence_state: Option<String> = None;
        if let Some(g) = group {
            let (state, until) = self.silence_status(g, now);
            if state == "silenced" {
                return (None, 0.0, Some(format!(
                    "silenced until {} ({})", until.unwrap_or(0.0) as i64, SILENCE_REASON)));
            }
            if state == "probe_ready"
                && self.silence.get(g).map(|s| s.probe_in_flight).unwrap_or(false) {
                return (None, 0.0, Some("silence probe in flight".into()));
            }
            silence_state = Some(state);
        }
        if let Some(br) = self.breaker.get(key) {
            if now < br.open_until {
                return (None, 0.0, Some("circuit open".into()));
            }
        }
        let (eff_per_min, eff_conc) = self.effective(&spec, silence_state.as_deref());
        let mut waits: Vec<f64> = Vec::new();
        if self.in_flight.get(key).copied().unwrap_or(0) >= eff_conc { waits.push(0.2); }
        let gate = spec.gate_group;
        if let Some(g) = gate {
            let (_, gconc) = gate_group(g).unwrap();
            if self.gate_in_flight.get(g).copied().unwrap_or(0) >= gconc { waits.push(0.2); }
        }
        if spec.min_interval > 0.0 {
            let wait = self.last_start.get(key).copied().unwrap_or(0.0)
                + spec.min_interval - now;
            // Cap at min_interval: a stale base `now` (last_start in its
            // future) must not inflate the wait past the interval itself.
            if wait > 0.0 { waits.push(wait.min(spec.min_interval)); }
        }
        let bucket = self.buckets.entry(key.to_string())
            .or_insert(Bucket { tokens: spec.per_min as f64, updated_at: now });
        Self::refill(bucket, eff_per_min, spec.per_min, now);
        if bucket.tokens < 1.0 {
            waits.push((1.0 - bucket.tokens) / (eff_per_min as f64 / 60.0));
        }
        if let Some(g) = gate {
            let (gper, _) = gate_group(g).unwrap();
            let gb = self.gate_buckets.entry(g.to_string())
                .or_insert(Bucket { tokens: gper as f64, updated_at: now });
            Self::refill(gb, gper, gper, now);
            if gb.tokens < 1.0 {
                waits.push((1.0 - gb.tokens) / (gper as f64 / 60.0));
            }
        }
        if !waits.is_empty() {
            return (None, waits.into_iter().fold(0.0f64, f64::max), None);
        }
        self.buckets.get_mut(key).unwrap().tokens -= 1.0;
        if let Some(g) = gate { self.gate_buckets.get_mut(g).unwrap().tokens -= 1.0; }
        *self.in_flight.entry(key.to_string()).or_insert(0) += 1;
        if let Some(g) = gate {
            *self.gate_in_flight.entry(g.to_string()).or_insert(0) += 1;
        }
        self.last_start.insert(key.to_string(), now);
        let ts = self.request_ts.entry(key.to_string()).or_default();
        ts.push_back(now);
        while ts.front().map(|t| *t < now - 60.0).unwrap_or(false) { ts.pop_front(); }
        let probe = silence_state.as_deref() == Some("probe_ready");
        if probe {
            if let Some(g) = group {
                if let Some(st) = self.silence.get_mut(g) { st.probe_in_flight = true; }
                self.persist_locked();
            }
        }
        (Some(Ticket { key: key.to_string(),
            gate_group: gate.map(|s| s.to_string()),
            silence_group: group.map(|s| s.to_string()), probe }), 0.0, None)
    }
    // NOTE: no blocking acquire() on Manager. Waiting for budget /
    // concurrency / min_interval sleeps in UpstreamClient::acquire_ticket
    // with the manager Mutex released, re-trying try_acquire each round.
    // (The old Manager::acquire slept up to 10s under the caller's lock,
    // stalling data_flow_ok /api/config, and its frozen base `now` meant
    // token/min_interval waits could never progress anyway.)
    pub fn release(&mut self, ticket: Option<&Ticket>) {
        let Some(t) = ticket else { return };
        if let Some(v) = self.in_flight.get_mut(&t.key) { *v = (*v - 1).max(0); }
        if let Some(g) = &t.gate_group {
            if let Some(v) = self.gate_in_flight.get_mut(g) { *v = (*v - 1).max(0); }
        }
    }
    pub fn breaker_open(&self, key: &str, now: f64) -> bool {
        self.breaker.get(key).map(|b| now < b.open_until).unwrap_or(false)
    }
    fn note_breaker(&mut self, key: &str, ok: bool, now: f64) {
        if ok { self.breaker.remove(key); return; }
        let (cap, secs) = spec_by_key(key)
            .map(|s| (s.breaker_fails, s.breaker_secs)).unwrap_or((3, 60));
        let br = self.breaker.entry(key.to_string()).or_default();
        br.fails += 1;
        if br.fails >= cap { br.open_until = now + secs as f64; }
    }
    pub fn note_breaker_pub(&mut self, key: &str, ok: bool, now: f64) {
        self.note_breaker(key, ok, now);
    }
    pub fn record(&mut self, key: &str, ok: bool, err: Option<&str>,
                  ticket: Option<&Ticket>, now: f64) {
        {
            let st = self.stats.entry(key.to_string()).or_default();
            if ok { st.ok += 1; st.last_ok = Some(now); st.consec_fail = 0; }
            else {
                st.fail += 1; st.last_fail = Some(now); st.consec_fail += 1;
                st.last_error = err.map(|e| e.chars().take(300).collect::<String>())
                    .filter(|e| !e.is_empty());
            }
            st.events.push_back((now, ok));
            while st.events.front().map(|(ts, _)| *ts < now - FLOW_WINDOW - 60.0)
                .unwrap_or(false) { st.events.pop_front(); }
        }
        self.note_breaker(key, ok, now);
        self.adapt(key, ok, now);
        if let Some(t) = ticket {
            if t.silence_group.is_some() { self.silence_outcome(t, ok, now); }
        }
    }
    fn adapt(&mut self, key: &str, ok: bool, now: f64) {
        let events: Vec<bool> = self.stats.get(key).map(|st| st.events.iter()
            .filter(|(ts, _)| now - ts <= ADAPT_WINDOW).map(|(_, o)| *o).collect())
            .unwrap_or_default();
        let samples = events.len();
        let fail_rate = if samples > 0 {
            events.iter().filter(|o| !**o).count() as f64 / samples as f64
        } else { 0.0 };
        let th = self.throttle.entry(key.to_string()).or_default();
        th.consec_ok = if ok { th.consec_ok + 1 } else { 0 };
        if !ok && samples >= ADAPT_MIN_SAMPLES && fail_rate >= ADAPT_FAIL_RATE
            && th.level < MAX_THROTTLE_LEVEL && now - th.changed_at >= 20.0 {
            th.level += 1; th.changed_at = now; th.consec_ok = 0;
        } else if ok && th.level > 0 && now - th.changed_at >= 60.0
            && (th.consec_ok >= 10
                || (samples >= ADAPT_MIN_SAMPLES && fail_rate < ADAPT_RECOVER_RATE)) {
            th.level -= 1; th.changed_at = now; th.consec_ok = 0;
        }
    }
    fn silence_outcome(&mut self, ticket: &Ticket, ok: bool, now: f64) {
        let Some(group) = &ticket.silence_group else { return };
        if !self.silence.contains_key(group) { return; }
        let mut persist = false;
        {
            let st = self.silence.get_mut(group).unwrap();
            if ticket.probe {
                st.probe_in_flight = false;
                if ok {
                    st.state = "probation".into();
                    st.until = now + PROBATION_SECS;
                    st.probation_fails = 0;
                } else {
                    st.state = "silenced".into();
                    st.since = Some(now);
                    st.until = now + SILENCE_DAYS as f64 * 86400.0;
                }
                persist = true;
            } else if st.state == "probation" {
                if ok { st.probation_fails = 0; }
                else {
                    st.probation_fails += 1;
                    if st.probation_fails >= 3 {
                        st.state = "silenced".into();
                        st.since = Some(now);
                        st.until = now + SILENCE_DAYS as f64 * 86400.0;
                        st.probation_fails = 0;
                        persist = true;
                    }
                }
            }
        }
        if persist { self.persist_locked(); }
    }
    pub fn snapshot(&mut self, now: f64) -> Vec<Value> {
        let mut out = Vec::new();
        for spec in SPECS {
            let st = self.stats.get(spec.key).cloned().unwrap_or_default();
            let events: Vec<bool> = st.events.iter()
                .filter(|(ts, _)| now - ts <= ADAPT_WINDOW).map(|(_, o)| *o).collect();
            let samples = events.len();
            let fail_rate = if samples > 0 {
                json!(py_round(events.iter().filter(|o| !**o).count() as f64
                    / samples as f64, 3))
            } else { Value::Null };
            let sil = spec.silence_group.map(|g| self.silence_status(g, now));
            let (eff_per_min, eff_conc) = self.effective(
                spec, sil.as_ref().map(|s| s.0.as_str()));
            let br = self.breaker.get(spec.key);
            let mut breaker_until = br.map(|b| b.open_until).filter(|u| *u != 0.0);
            if breaker_until.map(|u| u <= now).unwrap_or(false) { breaker_until = None; }
            let level = self.throttle_level(spec.key);
            let used_last_min = self.request_ts.get(spec.key)
                .map(|ts| ts.iter().filter(|t| now - **t <= 60.0).count()).unwrap_or(0);
            let sil_state = sil.as_ref().map(|s| s.0.as_str());
            let health = if sil_state == Some("silenced") { "静默".to_string() }
                else if sil_state == Some("probe_ready") { "待试探".into() }
                else if sil_state == Some("probation") { "低频接回".into() }
                else if breaker_until.is_some() { "熔断".into() }
                else if level > 0 { format!("降速L{level}") }
                else if st.consec_fail >= 1
                    && st.last_fail.unwrap_or(0.0) > st.last_ok.unwrap_or(0.0) {
                    "异常".into()
                } else if st.ok > 0 || st.fail > 0 { "正常".into() }
                else { "无记录".into() };
            out.push(json!({
                "key": spec.key, "name": spec.name, "provider": spec.provider,
                "purpose": spec.purpose, "role": spec.role, "group": spec.group,
                "budget_per_min": spec.per_min, "eff_per_min": eff_per_min,
                "used_last_min": used_last_min, "concurrency": spec.concurrency,
                "eff_concurrency": eff_conc,
                "in_flight": self.in_flight.get(spec.key).copied().unwrap_or(0),
                "breaker_fails": spec.breaker_fails, "breaker_secs": spec.breaker_secs,
                "breaker_until": breaker_until, "throttle_level": level,
                "silence_state": sil.as_ref().map(|s| s.0.clone()),
                "silence_until": sil.as_ref().and_then(|s| s.1),
                "health": health, "success_count": st.ok, "fail_count": st.fail,
                "consec_fail": st.consec_fail, "fail_rate_5m": fail_rate,
                "last_ok": st.last_ok, "last_fail": st.last_fail,
                "last_error": st.last_error,
            }));
        }
        out
    }
    pub fn data_flow_ok(&self, now: f64) -> bool {
        let (mut fails, mut successes, mut consec_bad) = (0, 0, false);
        for key in CRITICAL_SOURCES {
            let Some(st) = self.stats.get(*key) else { continue };
            if st.consec_fail >= 3 { consec_bad = true; }
            for (ts, ok) in &st.events {
                if now - ts <= FLOW_WINDOW {
                    if *ok { successes += 1; } else { fails += 1; }
                }
            }
        }
        if successes > 0 { return true; }
        if fails >= 5 { return false; }
        if consec_bad && fails >= 3 { return false; }
        true
    }
}

// ---------------- transport + upstream_get ----------------
#[derive(Clone, Debug, Default)]
pub struct Response {
    pub status: u16, pub body: Vec<u8>,
    /// Response headers (lowercased names); only populated when the
    /// caller opted in via the X-Fund-Dump-Headers pseudo-header
    /// (xueqiu cookie seeding needs Set-Cookie). Empty otherwise.
    pub headers: Vec<(String, String)>,
}
pub const DUMP_HEADERS_PSEUDO: &str = "X-Fund-Dump-Headers";
/// Split curl dump-header output (one or more HTTP header blocks,
/// redirects included) from the body. Returns (headers, body).
pub fn split_dumped_headers(raw: &[u8]) -> (Vec<(String, String)>, Vec<u8>) {
    let mut headers = Vec::new();
    let mut rest = raw;
    while rest.starts_with(b"HTTP/") {
        let Some(pos) = rest.windows(4).position(|w| w == b"\r\n\r\n")
            .map(|p| (p, 4))
            .or_else(|| rest.windows(2).position(|w| w == b"\n\n")
                .map(|p| (p, 2))) else { break };
        let (block, sep) = pos;
        for line in String::from_utf8_lossy(&rest[..block]).lines().skip(1) {
            if let Some((k, v)) = line.split_once(':') {
                headers.push((k.trim().to_ascii_lowercase(),
                              v.trim().to_string()));
            }
        }
        rest = &rest[block + sep..];
    }
    (headers, rest.to_vec())
}
impl Response {
    pub fn text(&self) -> String { String::from_utf8_lossy(&self.body).into_owned() }
    /// Python resp.content.decode("gbk", errors="replace") (Sina).
    pub fn text_gbk(&self) -> String {
        crate::gbk::decode_gbk_replace(&self.body)
    }
    /// Python resp.content.decode("gbk", "ignore") (THS F10).
    pub fn text_gbk_ignore(&self) -> String {
        crate::gbk::decode_gbk_ignore(&self.body)
    }
    pub fn json(&self) -> Option<Value> { serde_json::from_slice(&self.body).ok() }
}
#[derive(Debug)]
pub struct TransportError { pub message: String, pub connect: bool }
pub trait Transport: Send + Sync {
    fn get(&self, url: &str, headers: &[(String, String)], timeout: f64)
        -> Result<Response, TransportError>;
    fn post_multipart(&self, _url: &str, _fields: &[(String, String)],
        _file_field: &str, _filename: &str, _content_type: &str,
        _data: &[u8], _timeout: f64) -> Result<Response, TransportError> {
        Err(TransportError { message: "post unsupported".into(), connect: false })
    }
    fn enabled(&self) -> bool { true }
}
pub struct DisabledTransport;
impl Transport for DisabledTransport {
    fn get(&self, _u: &str, _h: &[(String, String)], _t: f64)
        -> Result<Response, TransportError> {
        Err(TransportError { message: "upstream disabled (shadow)".into(), connect: false })
    }
    fn enabled(&self) -> bool { false }
}
/// Fixture transport for tests/golden: exact-URL or substring -> response.
pub struct FixtureTransport {
    pub routes: Vec<(String, u16, Vec<u8>)>,
    /// substring -> response headers (e.g. Set-Cookie for seeding tests)
    pub header_routes: Vec<(String, Vec<(String, String)>)>,
    pub calls: Mutex<Vec<String>>,
}
impl FixtureTransport {
    pub fn new(routes: Vec<(String, u16, Vec<u8>)>) -> Self {
        FixtureTransport { routes, header_routes: Vec::new(),
                           calls: Mutex::new(Vec::new()) }
    }
    fn headers_for(&self, url: &str) -> Vec<(String, String)> {
        for (pat, hs) in &self.header_routes {
            if url == pat || url.contains(pat.as_str()) { return hs.clone(); }
        }
        Vec::new()
    }
}
impl Transport for FixtureTransport {
    fn post_multipart(&self, url: &str, _f: &[(String, String)],
        _ff: &str, _fn: &str, _ct: &str, _d: &[u8], _t: f64)
        -> Result<Response, TransportError> {
        self.calls.lock().unwrap().push(url.to_string());
        for (pat, status, body) in &self.routes {
            if url == pat || url.contains(pat.as_str()) {
                return Ok(Response { status: *status, body: body.clone(),
                    headers: self.headers_for(url) });
            }
        }
        Err(TransportError { message: format!("fixture: no route for {url}"), connect: false })
    }
    fn get(&self, url: &str, _h: &[(String, String)], _t: f64)
        -> Result<Response, TransportError> {
        self.calls.lock().unwrap().push(url.to_string());
        for (pat, status, body) in &self.routes {
            if url == pat || url.contains(pat.as_str()) {
                return Ok(Response { status: *status, body: body.clone(),
                    headers: self.headers_for(url) });
            }
        }
        Err(TransportError { message: format!("fixture: no route for {url}"), connect: false })
    }
}
/// Real transport via curl subprocess. Decision (block 4, see
/// docs/SHADOW.md): KEEP curl for shadow/cutover, do not switch to
/// reqwest/hyper+rustls now. Reasons: Transport is a sync trait
/// called from many threads (reqwest-blocking panics inside a tokio
/// runtime; hyper async needs a block_on bridge with deadlock
/// risk); a TLS stack adds a large dependency tree + binary growth
/// and needs vendoring for offline sj2 builds; SMTP and gzip
/// already depend on system tools, so curl is not a new class of
/// dependency; per-source budgets cap spawn rate. Risks accepted:
/// no connection reuse, spawn overhead per request, curl must exist
/// on the host (cutover precondition), timeout exit 28 cannot split
/// connect vs read (connect-class 6/7 retried once like Python,
/// timeout not retried), OCR image via temp file. Revisit if
/// parity shows spawn CPU/latency mattering.
/// URL/headers go through stdin config (-K -), never argv/logs.
/// Only constructed when FUND_UPSTREAM_ENABLE=1; shadow default
/// never reaches the network.
pub struct CurlTransport;
impl Transport for CurlTransport {
    fn get(&self, url: &str, headers: &[(String, String)], timeout: f64)
        -> Result<Response, TransportError> {
        use std::io::Write;
        use std::process::{Command, Stdio};
        let esc = |s: &str| s.replace('\\', "\\\\").replace('"', "\\\"");
        let dump_headers = headers.iter()
            .any(|(k, _)| k.eq_ignore_ascii_case(DUMP_HEADERS_PSEUDO));
        let mut cfg = format!("url = \"{}\"\nmax-time = {}\nconnect-timeout = {}\nsilent\nshow-error\nlocation\nmax-redirs = 5\n",
            esc(url), timeout, timeout.min(10.0));
        if dump_headers { cfg += "dump-header = \"-\"\n"; }
        for (k, v) in headers {
            if k.eq_ignore_ascii_case(DUMP_HEADERS_PSEUDO) { continue; }
            cfg += &format!("header = \"{}: {}\"\n", esc(k), esc(v));
        }
        cfg += "write-out = \"\\n__HTTP_STATUS__%{http_code}\"\n";
        let mut child = Command::new("curl").args(["-K", "-"])
            .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped())
            .spawn().map_err(|e| TransportError {
                message: format!("curl spawn: {e}"), connect: true })?;
        child.stdin.take().unwrap().write_all(cfg.as_bytes())
            .map_err(|e| TransportError { message: e.to_string(), connect: false })?;
        let out = child.wait_with_output()
            .map_err(|e| TransportError { message: e.to_string(), connect: false })?;
        if !out.status.success() {
            let code = out.status.code().unwrap_or(-1);
            // curl 6=resolve, 7=connect: transient connect class (Python retries
            // ConnectError/ConnectTimeout once). 28=timeout is not retried:
            // curl cannot split connect vs read timeout by exit code.
            return Err(TransportError {
                message: format!("curl exit {code}: {}",
                    String::from_utf8_lossy(&out.stderr).trim()),
                connect: code == 6 || code == 7 });
        }
        let marker = b"\n__HTTP_STATUS__";
        let pos = out.stdout.windows(marker.len()).rposition(|w| w == marker)
            .ok_or_else(|| TransportError { message: "curl: no status".into(), connect: false })?;
        let status: u16 = String::from_utf8_lossy(&out.stdout[pos + marker.len()..])
            .trim().parse().unwrap_or(0);
        let raw = &out.stdout[..pos];
        let (resp_headers, body) = if dump_headers {
            split_dumped_headers(raw)
        } else { (Vec::new(), raw.to_vec()) };
        Ok(Response { status, body, headers: resp_headers })
    }

    fn post_multipart(&self, url: &str, fields: &[(String, String)],
        file_field: &str, filename: &str, content_type: &str,
        data: &[u8], timeout: f64) -> Result<Response, TransportError> {
        use std::io::Write;
        use std::process::{Command, Stdio};
        // Image bytes via temp file; form fields (incl. API key) only in
        // curl stdin config, never argv/logs.
        let tmp = std::env::temp_dir().join(format!(
            "fund-ocr-{}-{}", std::process::id(),
            std::time::SystemTime::now().duration_since(
                std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0)));
        std::fs::write(&tmp, data).map_err(|e| TransportError {
            message: e.to_string(), connect: false })?;
        let esc = |s: &str| s.replace('\\', "\\\\").replace('"', "\\\"")
            .replace('\n', " ").replace('\r', " ");
        let safe_name: String = filename.chars()
            .filter(|c| *c != '"' && *c != '\\' && *c != ';').collect();
        let safe_ct: String = content_type.chars()
            .filter(|c| c.is_ascii_alphanumeric() || "/-._+".contains(*c))
            .collect();
        let mut cfg = format!("url = \"{}\"\nmax-time = {}\nconnect-timeout = {}\nsilent\nshow-error\n",
            esc(url), timeout, timeout.min(10.0));
        cfg += &format!("header = \"User-Agent: {}\"\n", UA);
        for (k, v) in fields {
            cfg += &format!("form = \"{}={}\"\n", esc(k), esc(v));
        }
        cfg += &format!("form = \"{}=@{};filename={};type={}\"\n",
            esc(file_field), esc(&tmp.to_string_lossy()),
            if safe_name.is_empty() { "upload.png".into() } else { safe_name },
            if safe_ct.is_empty() { "application/octet-stream".into() } else { safe_ct });
        cfg += "write-out = \"\\n__HTTP_STATUS__%{http_code}\"\n";
        let run = (|| -> Result<Response, TransportError> {
            let mut child = Command::new("curl").args(["-K", "-"])
                .stdin(Stdio::piped()).stdout(Stdio::piped())
                .stderr(Stdio::piped()).spawn()
                .map_err(|e| TransportError {
                    message: format!("curl spawn: {e}"), connect: true })?;
            child.stdin.take().unwrap().write_all(cfg.as_bytes())
                .map_err(|e| TransportError {
                    message: e.to_string(), connect: false })?;
            let out = child.wait_with_output()
                .map_err(|e| TransportError {
                    message: e.to_string(), connect: false })?;
            if !out.status.success() {
                let code = out.status.code().unwrap_or(-1);
                return Err(TransportError {
                    message: format!("curl exit {code}"),
                    connect: code == 6 || code == 7 });
            }
            let marker = b"\n__HTTP_STATUS__";
            let pos = out.stdout.windows(marker.len()).rposition(|w| w == marker)
                .ok_or_else(|| TransportError {
                    message: "curl: no status".into(), connect: false })?;
            let status: u16 = String::from_utf8_lossy(
                &out.stdout[pos + marker.len()..]).trim().parse().unwrap_or(0);
            Ok(Response { status, body: out.stdout[..pos].to_vec(), headers: Vec::new() })
        })();
        let _ = std::fs::remove_file(&tmp);
        run
    }
}

pub const UA: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36";
const UPSTREAM_MAX_CONC: i64 = 20;

pub struct UpstreamClient {
    pub manager: Mutex<Manager>,
    transport: Box<dyn Transport>,
    sem: (Mutex<i64>, Condvar),
}
impl UpstreamClient {
    pub fn new(transport: Box<dyn Transport>) -> Self {
        UpstreamClient { manager: Mutex::new(Manager::new()), transport,
            sem: (Mutex::new(0), Condvar::new()) }
    }
    pub fn from_env() -> Self {
        if std::env::var("FUND_UPSTREAM_ENABLE").map(|v| v == "1").unwrap_or(false) {
            Self::new(Box::new(CurlTransport))
        } else {
            Self::new(Box::new(DisabledTransport))
        }
    }
    pub fn enabled(&self) -> bool { self.transport.enabled() }
    /// Run `f` under the manager Mutex, then run any deferred silence
    /// persist (DB/file IO) after the lock is dropped.
    fn with_manager<R>(&self, f: impl FnOnce(&mut Manager) -> R) -> R {
        let (r, pending) = {
            let mut mgr = self.manager.lock().unwrap();
            let r = f(&mut mgr);
            (r, mgr.take_pending_persist())
        };
        if let Some((cb, state)) = pending { cb(&state); }
        r
    }
    pub fn data_flow_ok(&self, now: f64) -> bool {
        self.with_manager(|m| m.data_flow_ok(now))
    }
    pub fn is_silenced_url(&self, url: &str, now: f64) -> bool {
        self.with_manager(|m| m.is_silenced_url(url, now))
    }
    pub fn snapshot(&self, now: f64) -> Vec<Value> {
        self.with_manager(|m| m.snapshot(now))
    }
    /// Wait (max 10s, as before) for a budget/concurrency/min_interval
    /// ticket, sleeping with the manager Mutex RELEASED between
    /// try_acquire rounds so data_flow_ok/record/release never queue
    /// behind a waiter. Shared by get() and post_multipart(); the curl
    /// transport itself already ran lock-free and still does.
    /// Effective `now` advances with real elapsed time from the
    /// caller's base epoch, so token refill / min_interval progress
    /// during the wait (the old frozen base made them wait the full
    /// 10s and then suppress).
    fn acquire_ticket(&self, key: &str, url: Option<&str>, now_epoch: f64)
        -> Result<Ticket, String> {
        let start = std::time::Instant::now();
        let deadline = start + std::time::Duration::from_secs(10);
        loop {
            let eff_now = now_epoch + start.elapsed().as_secs_f64();
            let (ticket, wait, reason) =
                self.with_manager(|m| m.try_acquire(key, url, eff_now));
            if let Some(t) = ticket { return Ok(t); }
            if let Some(r) = reason {
                return Err(Suppressed { key: key.to_string(), reason: r }
                    .to_string());
            }
            let remaining = deadline.saturating_duration_since(
                std::time::Instant::now());
            if remaining.is_zero() {
                return Err(Suppressed { key: key.to_string(),
                    reason: "budget/concurrency wait exceeded".into() }
                    .to_string());
            }
            std::thread::sleep(std::time::Duration::from_secs_f64(
                wait.min(remaining.as_secs_f64()).min(0.25)));
        }
    }
    fn sem_acquire(&self) {
        let (lock, cvar) = &self.sem;
        let mut n = lock.lock().unwrap();
        while *n >= UPSTREAM_MAX_CONC { n = cvar.wait(n).unwrap(); }
        *n += 1;
    }
    fn sem_release(&self) {
        let (lock, cvar) = &self.sem;
        *lock.lock().unwrap() -= 1;
        cvar.notify_one();
    }

    /// Multipart POST through the manager (OCR.space). Records transport
    /// and HTTP failures; caller records payload-level success/failure
    /// via record_outcome (Python _ocrspace_text semantics).
    pub fn post_multipart(&self, url: &str, fields: &[(String, String)],
        file_field: &str, filename: &str, content_type: &str,
        data: &[u8], timeout: f64, now_epoch: f64)
        -> Result<Response, String> {
        if !self.enabled() {
            return Err(format!("upstream suppressed: {} upstream disabled (shadow)",
                classify(url)));
        }
        let key = classify(url);
        let cap = spec_by_key(key).map(|s| s.timeout_cap).unwrap_or(15.0);
        let ticket = self.acquire_ticket(key, Some(url), now_epoch)?;
        self.sem_acquire();
        let r = self.transport.post_multipart(url, fields, file_field,
            filename, content_type, data, timeout.min(cap));
        self.sem_release();
        let result = match r {
            Ok(resp) if resp.status < 400 => Ok(resp),
            Ok(resp) => {
                let e = format!("HTTP {}", resp.status);
                self.with_manager(|m| m.record(
                    key, false, Some(&e), Some(&ticket), now_epoch));
                Err(e)
            }
            Err(e) => {
                self.with_manager(|m| m.record(
                    key, false, Some(&e.message), Some(&ticket), now_epoch));
                Err(e.message)
            }
        };
        self.with_manager(|m| m.release(Some(&ticket)));
        result
    }
    pub fn record_outcome(&self, url: &str, ok: bool, err: Option<&str>,
                          now_epoch: f64) {
        let key = classify(url);
        self.with_manager(|m| m.record(key, ok, err, None, now_epoch));
    }
    /// Mirror of app.upstream_get. now_epoch injectable for tests.
    pub fn get(&self, url: &str, referer: Option<&str>, timeout: f64,
               extra_headers: &[(String, String)], now_epoch: f64)
        -> Result<Response, String> {
        if !self.enabled() {
            return Err(format!("upstream suppressed: {} upstream disabled (shadow)",
                classify(url)));
        }
        let mut headers = vec![("User-Agent".to_string(), UA.to_string())];
        if let Some(r) = referer { headers.push(("Referer".into(), r.to_string())); }
        headers.extend(extra_headers.iter().cloned());
        let key = classify(url);
        let cap = spec_by_key(key).map(|s| s.timeout_cap).unwrap_or(15.0);
        let eff_timeout = timeout.min(cap);
        let ticket = self.acquire_ticket(key, Some(url), now_epoch)?;
        let result = (|| -> Result<Response, String> {
            let mut resp: Option<Response> = None;
            for attempt in 0..2 {
                self.sem_acquire();
                let r = self.transport.get(url, &headers, eff_timeout);
                self.sem_release();
                match r {
                    Ok(resp_ok) if resp_ok.status < 400 => { resp = Some(resp_ok); break; }
                    Ok(resp_ok) => {
                        let e = format!("HTTP {}", resp_ok.status);
                        self.with_manager(|m| m.record(
                            key, false, Some(&e), Some(&ticket), now_epoch));
                        return Err(e);
                    }
                    Err(e) if e.connect && attempt == 0 => {
                        std::thread::sleep(std::time::Duration::from_secs_f64(0.5));
                        continue;
                    }
                    Err(e) => {
                        self.with_manager(|m| m.record(
                            key, false, Some(&e.message), Some(&ticket),
                            now_epoch));
                        return Err(e.message);
                    }
                }
            }
            let resp = resp.unwrap();
            let (ok, err) = validate_payload(url, &resp, now_epoch as i64);
            self.with_manager(|m| m.record(
                key, ok, err.as_deref(), Some(&ticket), now_epoch));
            Ok(resp)
        })();
        self.with_manager(|m| m.release(Some(&ticket)));
        result
    }
}

const EMPTY_ERR: &str = "200 空数据（疑似软限流）";
const BAD_JSON_ERR: &str = "200 非 JSON 响应（疑似软限流）";

fn cn_market_open(now_epoch: i64) -> bool {
    let now = cn(now_epoch);
    is_cn_trading_day(now.date) && (570..=990).contains(&now.mins())
}
/// Port of _validate_upstream_payload (per-interface 200-payload judgement).
pub fn validate_payload(url: &str, resp: &Response, now_epoch: i64)
    -> (bool, Option<String>) {
    let key = classify(url);
    let text = resp.text();
    if resp.body.iter().all(|b| b.is_ascii_whitespace()) {
        return (false, Some(EMPTY_ERR.into()));
    }
    let data = resp.json();
    let bad_json = || (false, Some(BAD_JSON_ERR.into()));
    let empty = || (false, Some(EMPTY_ERR.into()));
    let ok = || (true, None);
    match key {
        "em_search" => match &data {
            None => bad_json(),
            Some(d) if d.get("Datas").map(|v| v.is_array()).unwrap_or(false) => ok(),
            _ => empty(),
        },
        "em_nav" => match &data {
            None => bad_json(),
            Some(d) => {
                let items = d.get("Data").and_then(|v| v.get("LSJZList"));
                match items {
                    Some(Value::Array(a)) if !a.is_empty() => ok(),
                    Some(Value::Array(_)) => {
                        let page = query_param(url, "pageIndex").unwrap_or("1".into());
                        if page != "1" { ok() } else { empty() }
                    }
                    _ => empty(),
                }
            }
        },
        "em_holdings" => {
            let has_content = text.find("content:\"").map(|i| {
                let rest = &text[i + 9..];
                rest.trim_start_matches(|c: char| c != '"').len() > 0
                    && !rest.starts_with('"')
            }).unwrap_or(false);
            if has_content || text.contains("<table") { ok() } else { empty() }
        },
        "em_pingzhong" => {
            if ["Data_assetAllocation","stockCodesNew","Data_netWorthTrend","Data_grandTotal"]
                .iter().any(|s| text.contains(s)) { ok() } else { empty() }
        },
        "em_trends" => match &data {
            Some(d) if d.is_object() => {
                let trends = d.get("data").and_then(|v| v.get("trends"));
                if trends.map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false) { return ok(); }
                let secid = query_param(url, "secid").unwrap_or_default();
                let prefix = secid.split('.').next().unwrap_or("");
                if ["105","106","107"].contains(&prefix) {
                    if us_session(et(now_epoch)) == "trading" { return empty(); }
                } else if cn_market_open(now_epoch) { return empty(); }
                ok()
            }
            _ => bad_json(),
        },
        "em_ulist" | "em_sector_flow" => match &data {
            None => bad_json(),
            Some(d) => {
                let diff = d.get("data").and_then(|v| v.get("diff"));
                if diff.map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false) { ok() } else { empty() }
            }
        },
        "twse" | "sina_sector" => match &data {
            Some(Value::Array(a)) if !a.is_empty() => ok(),
            Some(Value::Array(_)) => empty(),
            _ => bad_json(),
        },
        "em_f10" => match &data {
            None => bad_json(),
            Some(d) if d.get("jbzl").is_some() => ok(),
            _ => empty(),
        },
        "em_kline" | "em_kline_his" => match &data {
            None => bad_json(),
            Some(d) => {
                let k = d.get("data").and_then(|v| v.get("klines"));
                if k.map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false) { ok() } else { empty() }
            }
        },
        "tx_sector_flow" | "tx_stock_flow" => match &data {
            Some(d) if d.is_object() => {
                if d.get("code").and_then(|v| v.as_i64()) != Some(0) {
                    return (false, Some(format!("tencent rank code={} {}",
                        d.get("code").map(|v| v.to_string()).unwrap_or_default(),
                        d.get("msg").and_then(|v| v.as_str()).unwrap_or("")).trim().to_string()));
                }
                let rows = d.get("data").and_then(|v| v.get("rank_list"));
                if rows.map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false) { ok() } else { empty() }
            }
            _ => bad_json(),
        },
        "em_rank" => if text.contains("allRecords") { ok() } else { empty() },
        "em_suggest" => match &data {
            None => bad_json(),
            Some(d) if d.get("QuotationCodeTable").is_some() => ok(),
            _ => empty(),
        },
        "sina" => {
            // any hq_str_X="nonempty"
            let mut found = false;
            for part in text.split("hq_str_").skip(1) {
                if let Some(eq) = part.find("=\"") {
                    let rest = &part[eq + 2..];
                    if let Some(end) = rest.find('"') {
                        if !rest[..end].trim().is_empty() { found = true; break; }
                    }
                }
            }
            if found { ok() } else { empty() }
        },
        "yahoo_nav" => match &data {
            None => bad_json(),
            Some(d) => {
                if url.contains("/v1/finance/search") {
                    if d.get("quotes").map(|v| v.is_array()).unwrap_or(false) {
                        return ok();
                    }
                    return empty();
                }
                let result = d.get("chart").and_then(|v| v.get("result"));
                if result.map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false) { ok() } else { empty() }
            }
        },
        "yahoo_quotes" | "yahoo_index" => match &data {
            None => bad_json(),
            Some(d) => {
                let result = d.get("chart").and_then(|v| v.get("result"));
                if result.map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false) { ok() } else { empty() }
            }
        },
        "yahoo_trends" => match &data {
            Some(d) if d.is_object() => {
                let Some(chart) = d.get("chart").filter(|c| c.is_object()) else {
                    return empty();
                };
                let result = chart.get("result");
                let has_ts = result.and_then(|r| r.as_array())
                    .and_then(|a| a.first())
                    .and_then(|r| r.get("timestamp"))
                    .map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false);
                if has_ts { return ok(); }
                let path = url_path(url);
                if path.ends_with(".SS") || path.ends_with(".SZ") || path.ends_with(".HK") {
                    if cn_market_open(now_epoch) { return empty(); }
                } else if us_session(et(now_epoch)) == "trading" { return empty(); }
                ok()
            }
            _ => bad_json(),
        },
        "tencent" => match &data {
            None => bad_json(),
            Some(d) => {
                let node = d.get("data");
                if url.contains("fqkline") {
                    if node.map(|n| n.is_object() && !n.as_object().unwrap().is_empty())
                        .unwrap_or(false) { return ok(); }
                    return empty();
                }
                let code = query_param(url, "code").unwrap_or_default();
                if node.and_then(|n| n.get(&code)).map(|v| v.is_object()).unwrap_or(false) {
                    ok()
                } else { empty() }
            }
        },
        "fuyao_nav" | "fuyao_holdings" | "fuyao_asset" | "fuyao_kline"
        | "fuyao_snapshot" | "fuyao_industry" => match &data {
            Some(d) if d.is_object() => {
                if d.get("code").and_then(|v| v.as_i64()) != Some(0) {
                    return (false, Some(format!("fuyao code={} {}",
                        d.get("code").map(|v| v.to_string()).unwrap_or_default(),
                        d.get("message").and_then(|v| v.as_str()).unwrap_or("")).trim().to_string()));
                }
                let node = d.get("data");
                if !node.map(|n| n.is_object()).unwrap_or(false) { return empty(); }
                let items = node.unwrap().get("item");
                if key == "fuyao_holdings" {
                    if items.map(|i| i.is_array()).unwrap_or(false) { return ok(); }
                    return empty();
                }
                if items.map(|t| t.as_array().map(|a| !a.is_empty()).unwrap_or(false))
                    .unwrap_or(false) { ok() } else { empty() }
            }
            _ => bad_json(),
        },
        "danjuan_nav" => match &data {
            Some(d) if d.is_object() => {
                if d.get("result_code").and_then(|v| v.as_i64()) != Some(0) {
                    return (false, Some(format!("danjuan result_code={}",
                        d.get("result_code").map(|v| v.to_string())
                            .unwrap_or_default())));
                }
                let items = d.get("data").and_then(|v| v.get("items"));
                if items.map(|t| t.as_array().map(|a| !a.is_empty())
                    .unwrap_or(false)).unwrap_or(false) { ok() } else { empty() }
            }
            _ => bad_json(),
        },
        "xueqiu" => {
            if url.contains("quote.json") {
                match &data {
                    Some(d) if d.is_object() => {
                        let code = d.get("error_code")
                            .map(|v| v.as_str().map(|s| s.to_string())
                                .unwrap_or_else(|| v.to_string()))
                            .unwrap_or_else(|| "0".into());
                        if code != "0" {
                            return (false, Some(format!(
                                "xueqiu error_code={code}")));
                        }
                        let q = d.get("data").and_then(|v| v.get("quote"));
                        if q.map(|v| v.is_object()).unwrap_or(false) {
                            ok()
                        } else { empty() }
                    }
                    _ => bad_json(),
                }
            } else { ok() } // cookie-seed homepage: non-empty checked above
        }
        "overseas_holdings" => {
            let parsed = crate::fetchers::parse_jsonp(&text);
            match parsed {
                Some(d) if d.is_object() => {
                    if d.get("Code").and_then(|v| v.as_str()) != Some("1")
                        || !d.get("Data").map(|v| v.is_array()).unwrap_or(false) {
                        empty()
                    } else { ok() }
                }
                _ => bad_json(),
            }
        },
        "sse_shares" => match &data {
            Some(d) if d.is_object() => {
                if d.get("result").map(|v| v.is_array()).unwrap_or(false) { ok() }
                else { empty() }
            }
            _ => bad_json(),
        },
        "szse_shares" => {
            if resp.body.starts_with(b"PK") { ok() } else { bad_json() }
        },
        "sina_kline" => {
            if text.contains("=(") && !text.contains("(null)") { ok() } else { empty() }
        },
        "ths_bk" => {
            if text.contains("quotebridge_v6_line_bk_")
                && (text.contains("\"name\"") || text.contains("\"data\"")) { ok() }
            else { empty() }
        },
        "ths_f10_concept" => if text.contains("clid=\"") { ok() } else { empty() },
        _ => ok(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn registry_46_and_classify() {
        assert_eq!(SPECS.len(), 46);
        assert_eq!(classify("https://danjuanfunds.com/djapi/fund/nav/history/110022?page=1&size=5"), "danjuan_nav");
        assert_eq!(classify("https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519"), "xueqiu");
        assert_eq!(classify("https://xueqiu.com/"), "xueqiu");
        let dj = spec_by_key("danjuan_nav").unwrap();
        assert_eq!((dj.per_min, dj.concurrency), (30, 2));
        let xq = spec_by_key("xueqiu").unwrap();
        assert_eq!((xq.per_min, xq.concurrency), (12, 1));
        assert_eq!(classify("https://hq.sinajs.cn/list=sh600519"), "sina");
        assert_eq!(classify("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.600519"), "em_kline_his");
        assert_eq!(classify("https://ifzq.gtimg.cn/appstock/app/minute/query?code=sh600519"), "tencent");
        assert_eq!(classify("https://query1.finance.yahoo.com/v8/finance/chart/7974.T?range=1d&interval=1d"), "yahoo_quotes");
        assert_eq!(classify("https://query1.finance.yahoo.com/v8/finance/chart/NVDA?interval=1m&range=1d"), "yahoo_trends");
        assert_eq!(classify("https://query1.finance.yahoo.com/v8/finance/chart/%5EVXN?range=1y&interval=1d"), "yahoo_index");
        assert_eq!(classify("https://query2.finance.yahoo.com/v8/finance/chart/^NDX?range=1y&interval=1d"), "yahoo_index");
        assert_eq!(classify("https://query1.finance.yahoo.com/v8/finance/chart/0P0001ABCD.HK?range=1y&interval=1d"), "yahoo_nav");
        let yi = spec_by_key("yahoo_index").unwrap();
        assert_eq!((yi.per_min, yi.concurrency), (6, 2));
        assert_eq!(classify("https://example.com/x"), "other");
        // tencent breaker special case preserved
        let t = spec_by_key("tencent").unwrap();
        assert_eq!((t.breaker_fails, t.breaker_secs, t.per_min, t.concurrency), (12, 15, 120, 4));
    }
    #[test]
    fn unregistered_and_budget_and_concurrency() {
        let mut m = Manager::new();
        let (_, _, reason) = m.try_acquire("other", Some("https://example.com/"), 1000.0);
        assert_eq!(reason.as_deref(), Some("unregistered source"));
        // em_fundcode budget 2/min, concurrency 1
        let (t1, _, _) = m.try_acquire("em_fundcode", None, 1000.0);
        assert!(t1.is_some());
        let (t2, wait, _) = m.try_acquire("em_fundcode", None, 1000.0);
        assert!(t2.is_none() && wait > 0.0); // concurrency
        m.release(t1.as_ref());
        let (t2, _, _) = m.try_acquire("em_fundcode", None, 1000.0);
        assert!(t2.is_some());
        m.release(t2.as_ref());
        let (t3, wait, _) = m.try_acquire("em_fundcode", None, 1000.0);
        assert!(t3.is_none() && (wait - 30.0).abs() < 0.01); // bucket empty: 1 token / (2/60)
        // min_interval: em_f10 0.3s
        let (a, _, _) = m.try_acquire("em_f10", None, 2000.0);
        m.release(a.as_ref());
        let (b, wait, _) = m.try_acquire("em_f10", None, 2000.1);
        assert!(b.is_none() && (wait - 0.2).abs() < 1e-9);
    }
    #[test]
    fn breaker_and_throttle_adapt() {
        let mut m = Manager::new();
        // 3 fails -> circuit open 60s (sina)
        for i in 0..3 {
            m.record("sina", false, Some("x"), None, 1000.0 + i as f64);
        }
        assert!(m.breaker_open("sina", 1030.0));
        let (_, _, reason) = m.try_acquire("sina", None, 1030.0);
        assert_eq!(reason.as_deref(), Some("circuit open"));
        m.record("sina", true, None, None, 1040.0);
        assert!(!m.breaker_open("sina", 1040.0));
        // adapt: >=4 samples, >=50% fail, 20s spacing -> level up
        let mut m2 = Manager::new();
        for i in 0..4 {
            m2.record("em_nav", i % 2 == 0, None, None, 1000.0 + i as f64 * 30.0);
        }
        // events: ok,fail,ok,fail -> at last fail samples=4 rate=0.5 level 1
        assert_eq!(m2.throttle_level("em_nav"), 1);
        let snap = m2.snapshot(1200.0);
        let row = snap.iter().find(|r| r["key"] == "em_nav").unwrap();
        assert_eq!(row["eff_per_min"], 90);
        assert_eq!(row["health"], "降速L1");
    }
    #[test]
    fn silence_probe_probation() {
        let mut m = Manager::new();
        let url = "https://push2delay.eastmoney.com/api/qt/ulist.np/get?secids=176.7974";
        assert!(m.is_silenced_url(url, 1000.0));
        let (_, _, reason) = m.try_acquire("em_ulist", Some(url), 1000.0);
        assert!(reason.unwrap().starts_with("silenced until"));
        let until = 1000.0 + 7.0 * 86400.0;
        assert!(!m.is_silenced_url(url, until));
        let (probe, _, _) = m.try_acquire("em_ulist", Some(url), until);
        let probe = probe.unwrap();
        assert!(probe.probe);
        // second concurrent probe suppressed
        let (_, _, reason) = m.try_acquire("em_trends",
            Some("https://push2his.eastmoney.com/api/qt/stock/trends2/get?secid=1.600519"), until);
        assert_eq!(reason.as_deref(), Some("silence probe in flight"));
        m.release(Some(&probe));
        m.record("em_ulist", true, None, Some(&probe), until + 1.0);
        // probation: eff 6/min conc 1
        let snap = m.snapshot(until + 2.0);
        let row = snap.iter().find(|r| r["key"] == "em_ulist").unwrap();
        assert_eq!(row["silence_state"], "probation");
        assert_eq!(row["eff_per_min"], 6);
        assert_eq!(row["eff_concurrency"], 1);
        assert_eq!(row["health"], "低频接回");
        // 3 probation fails -> re-silence
        for i in 0..3 {
            let (t, _, _) = m.try_acquire("em_ulist", Some(url), until + 10.0 + i as f64);
            let t = t.unwrap();
            m.release(Some(&t));
            m.record("em_ulist", false, Some("502"), Some(&t), until + 10.0 + i as f64);
        }
        assert!(m.is_silenced_url(url, until + 20.0));
        // export/import roundtrip, probe_in_flight cleared
        let state = m.export_silence_state();
        let mut m2 = Manager::new();
        m2.import_silence_state(&state);
        assert!(m2.is_silenced_url(url, until + 20.0));
        // snapshot has all 46 rows
        assert_eq!(m.snapshot(until + 20.0).len(), 46);
    }
    #[test]
    fn data_flow_and_validate() {
        let mut m = Manager::new();
        assert!(m.data_flow_ok(1000.0));
        for i in 0..5 { m.record("sina", false, None, None, 1000.0 + i as f64); }
        assert!(!m.data_flow_ok(1010.0));
        m.record("em_nav", true, None, None, 1011.0);
        assert!(m.data_flow_ok(1012.0));
        let empty = Response { status: 200, body: b"  ".to_vec(), headers: vec![] };
        assert!(!validate_payload("https://hq.sinajs.cn/list=sh1", &empty, 0).0);
        let sina = Response { status: 200,
            body: b"var hq_str_sh600519=\"a,1,2\";".to_vec(), headers: vec![] };
        assert!(validate_payload("https://hq.sinajs.cn/list=sh600519", &sina, 0).0);
        let sina_empty = Response { status: 200,
            body: b"var hq_str_sh600519=\"\";".to_vec(), headers: vec![] };
        assert!(!validate_payload("https://hq.sinajs.cn/list=sh600519", &sina_empty, 0).0);
    }
    #[test]
    fn dumped_headers_and_new_source_validate() {
        let raw = b"HTTP/1.1 301 Moved\r\nLocation: https://www.xueqiu.com/\r\nSet-Cookie: acw_tc=aaa; Path=/\r\n\r\nHTTP/2 200\r\ncontent-type: text/html\r\nset-cookie: xq_a_token=bbb; Path=/; HttpOnly\r\n\r\n<html>hi</html>";
        let (hs, body) = split_dumped_headers(raw);
        assert_eq!(body, b"<html>hi</html>");
        assert!(hs.iter().any(|(k, v)| k == "set-cookie" && v.starts_with("xq_a_token=")));
        assert!(hs.iter().any(|(k, v)| k == "set-cookie" && v.starts_with("acw_tc=")));
        let dj = Response { status: 200, headers: vec![], body:
            br#"{"data":{"items":[{"date":"2026-12-25","nav":"3.1180"}]},"result_code":0}"#.to_vec() };
        assert!(validate_payload(
            "https://danjuanfunds.com/djapi/fund/nav/history/110022", &dj, 0).0);
        let dj_bad = Response { status: 200, headers: vec![], body:
            br#"{"data":null,"result_code":400}"#.to_vec() };
        assert!(!validate_payload(
            "https://danjuanfunds.com/djapi/fund/nav/history/110022", &dj_bad, 0).0);
        let xq_bad = Response { status: 200, headers: vec![], body:
            br#"{"error_code":"400016","error_description":"x"}"#.to_vec() };
        assert!(!validate_payload(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            &xq_bad, 0).0);
        let xq = Response { status: 200, headers: vec![], body:
            br#"{"data":{"quote":{"symbol":"SH600519","current":1500.0}},"error_code":0}"#.to_vec() };
        assert!(validate_payload(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol=SH600519",
            &xq, 0).0);
    }
    #[test]
    fn disabled_transport_zero_calls() {
        let c = UpstreamClient::new(Box::new(DisabledTransport));
        assert!(!c.enabled());
        assert!(c.get("https://hq.sinajs.cn/list=sh600519", None, 10.0, &[], 1000.0).is_err());
    }
    #[test]
    fn acquire_waits_outside_manager_lock() {
        // tx_sector_flow: min_interval 0.2s, concurrency 2. First ticket
        // stamps last_start=1000; a second acquire must wait ~0.2s for
        // the interval, succeed (effective now advances), and NOT hold
        // the manager Mutex while waiting (data_flow_ok stays fast).
        let client = Arc::new(UpstreamClient::new(
            Box::new(FixtureTransport::new(vec![]))));
        let t1 = client.acquire_ticket("tx_sector_flow", None, 1000.0)
            .expect("first ticket");
        let c2 = client.clone();
        let started = std::time::Instant::now();
        let waiter = std::thread::spawn(move ||
            c2.acquire_ticket("tx_sector_flow", None, 1000.0));
        std::thread::sleep(std::time::Duration::from_millis(50));
        let t0 = std::time::Instant::now();
        assert!(client.data_flow_ok(1000.0));
        assert!(t0.elapsed() < std::time::Duration::from_millis(100),
            "data_flow_ok blocked behind acquire wait: {:?}",
            t0.elapsed());
        let t2 = waiter.join().unwrap().expect("second ticket after wait");
        assert!(started.elapsed() >= std::time::Duration::from_millis(150),
            "min_interval wait not honoured: {:?}", started.elapsed());
        client.with_manager(|m| {
            m.release(Some(&t1)); m.release(Some(&t2));
        });
    }
    #[test]
    fn persist_deferred_until_lock_released() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        // Manager level: triggering ensure_silence queues, not runs.
        let count = Arc::new(AtomicUsize::new(0));
        let c = count.clone();
        let mut m = Manager::new();
        m.set_persist(move |_state: &Value| {
            c.fetch_add(1, Ordering::SeqCst);
        });
        assert!(m.is_silenced_url(
            "https://push2.eastmoney.com/api/qt/clist/get", 1000.0));
        assert_eq!(count.load(Ordering::SeqCst), 0,
            "persist ran under the manager lock");
        let (cb, state) = m.take_pending_persist().expect("queued persist");
        cb(&state);
        assert_eq!(count.load(Ordering::SeqCst), 1);
        assert!(m.take_pending_persist().is_none());
        // Client level: with_manager drains it after dropping the lock.
        let client = UpstreamClient::new(
            Box::new(FixtureTransport::new(vec![])));
        let c2 = count.clone();
        client.manager.lock().unwrap().set_persist(
            move |_state: &Value| { c2.fetch_add(1, Ordering::SeqCst); });
        assert!(client.is_silenced_url(
            "https://push2.eastmoney.com/api/qt/clist/get", 1000.0));
        assert_eq!(count.load(Ordering::SeqCst), 2);
    }
    #[test]
    fn stale_now_does_not_rewind_bucket_or_stall() {
        let mut m = Manager::new();
        // em_f10 min_interval 0.3: stale base now must cap wait at 0.3.
        let (a, _, _) = m.try_acquire("em_f10", None, 2000.0);
        m.release(a.as_ref());
        let (b, wait, _) = m.try_acquire("em_f10", None, 1900.0);
        assert!(b.is_none() && wait <= 0.3 + 1e-9, "wait={wait}");
        // em_fundcode 2/min: drain bucket at 1000, stale try at 900
        // must not rewind updated_at; at 1030 exactly one token refilled.
        for _ in 0..2 {
            let (t, _, _) = m.try_acquire("em_fundcode", None, 1000.0);
            m.release(t.as_ref());
        }
        let (t, wait, _) = m.try_acquire("em_fundcode", None, 900.0);
        assert!(t.is_none() && (wait - 30.0).abs() < 0.01, "wait={wait}");
        let (t, _, _) = m.try_acquire("em_fundcode", None, 1030.0);
        assert!(t.is_some(), "one token should have refilled by 1030");
        m.release(t.as_ref());
    }
}
