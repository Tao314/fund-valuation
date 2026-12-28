//! Cache-miss fetchers + parsers (nav/holdings/type/position/market-map/
//! benchmark/feeder-index/industry/bk/trends). Shadow: DB is read-only, so
//! fetched values live in memory only (Python also writes DB caches;
//! write-back lands with stage-3 write paths). All network goes through
//! upstream::UpstreamClient — disabled by default, zero real calls.
use crate::bond::Holding;
use crate::quotes::{fnum, is_digits, tencent_code, yahoo_symbol, Quote};
use crate::timeutil::*;
use crate::upstream::UpstreamClient;
use serde_json::Value;
use std::collections::HashMap;

pub const MANUAL_SECTOR: &[(&str,&str)] = &[
    ("NVDA","半导体"),
    ("AMD","半导体"),
    ("INTC","半导体"),
    ("MU","半导体"),
    ("TSM","半导体"),
    ("AVGO","半导体"),
    ("MRVL","半导体"),
    ("QCOM","半导体"),
    ("TXN","半导体"),
    ("ADI","半导体"),
    ("ONTO","半导体"),
    ("SKHY","半导体"),
    ("ASML","半导体"),
    ("STX","半导体"),
    ("WDC","半导体"),
    ("AMAT","半导体"),
    ("LRCX","半导体"),
    ("KLAC","半导体"),
    ("LITE","光通信"),
    ("COHR","光通信"),
    ("AAPL","消费电子"),
    ("MSFT","软件"),
    ("GOOGL","互联网"),
    ("GOOG","互联网"),
    ("META","互联网"),
    ("AMZN","互联网"),
    ("NFLX","互联网"),
    ("TSLA","汽车"),
    ("LLY","医药"),
    ("UNH","医药"),
    ("JNJ","医药"),
    ("JPM","金融"),
    ("V","金融"),
    ("MA","金融"),
    ("XOM","能源"),
    ("CVX","能源"),
    ("00700","互联网"),
    ("09988","互联网"),
    ("03690","互联网"),
    ("09999","互联网"),
    ("01810","消费电子"),
    ("09868","汽车"),
    ("02015","汽车"),
    ("01211","汽车"),
    ("02318","金融"),
    ("01398","金融"),
    ("00939","金融"),
    ("00388","金融"),
    ("00941","通信"),
    ("01876","消费"),
    ("02020","消费"),
    ("09992","消费"),
    ("02476","半导体"),
    ("2330","半导体"),
    ("005930","半导体"),
    ("000660","半导体"),
    ("285A","半导体"),
    ("7974","消费电子"),
];
pub const INDUSTRY_SHORT: &[(&str,&str)] = &[
    ("计算机、通信和其他电子设备制造业","电子设备"),
    ("电气机械和器材制造业","电气机械"),
    ("专用设备制造业","专用设备"),
    ("通用设备制造业","通用设备"),
    ("汽车制造业","汽车"),
    ("医药制造业","医药"),
    ("化学原料和化学制品制造业","化工"),
    ("化学纤维制造业","化纤"),
    ("非金属矿物制品业","非金属矿物"),
    ("黑色金属冶炼和压延加工业","钢铁"),
    ("有色金属冶炼和压延加工业","有色金属"),
    ("金属制品业","金属制品"),
    ("酒、饮料和精制茶制造业","酒饮料"),
    ("农副食品加工业","农副食品"),
    ("食品制造业","食品"),
    ("纺织服装、服饰业","纺织服装"),
    ("纺织业","纺织"),
    ("橡胶和塑料制品业","橡塑"),
    ("软件和信息技术服务业","软件信息"),
    ("互联网和相关服务","互联网"),
    ("货币金融服务","银行"),
    ("资本市场服务","证券"),
    ("保险业","保险"),
    ("房地产业","房地产"),
    ("土木工程建筑业","建筑"),
    ("电力、热力生产和供应业","电力"),
    ("农、林、牧、渔业","农林牧渔"),
    ("石油和天然气开采业","油气开采"),
    ("煤炭开采和洗选业","煤炭"),
    ("有色金属矿采选业","有色采选"),
    ("黑色金属矿采选业","黑色采选"),
    ("仪器仪表制造业","仪器仪表"),
    ("造纸和纸制品业","造纸"),
    ("印刷和记录媒介复制业","印刷"),
    ("家具制造业","家具"),
    ("皮革、毛皮、羽毛及其制品和制鞋业","皮革制鞋"),
    ("木材加工和木、竹、藤、棕、草制品业","木材加工"),
    ("文教、工美、体育和娱乐用品制造业","文体用品"),
    ("废弃资源综合利用业","环保回收"),
    ("其他制造业","其他制造"),
    ("铁路、船舶、航空航天和其他运输设备制造业","运输设备"),
    ("水上运输业","水运"),
    ("航空运输业","航空"),
    ("道路运输业","公路运输"),
    ("仓储业","仓储"),
    ("批发业","批发"),
    ("零售业","零售"),
    ("住宿业","住宿"),
    ("餐饮业","餐饮"),
    ("电信、广播电视和卫星传输服务","通信"),
    ("广播、电视、电影和影视录音制作业","传媒影视"),
    ("新闻和出版业","出版"),
    ("研究和试验发展","研发"),
    ("专业技术服务业","专业服务"),
    ("商务服务业","商务服务"),
    ("公共设施管理业","公共设施"),
    ("生态保护和环境治理业","环保"),
    ("卫生","卫生"),
    ("教育","教育"),
];
pub const SECTOR_THEMES: &[(&str,&str,&str,&str)] = &[
    ("pcb","PCB","885959","concept"),
    ("cpo","CPO","886033","concept"),
    ("passive","被动元件","886112","concept"),
    ("semi","半导体","881121","industry"),
    ("advanced_pkg","先进封装","886009","concept"),
    ("ai_compute","AI算力","885957","concept"),
    ("ai_app","AI应用","886108","concept"),
    ("datacenter","数据中心","885887","concept"),
    ("telecom","通信设备","881129","industry"),
    ("robot","机器人","885517","concept"),
    ("military","军工","885700","concept"),
    ("nev","新能源汽车","885431","concept"),
    ("auto_parts","汽车零部件","881126","industry"),
    ("battery","电池","881281","industry"),
    ("solid_battery","固态电池","886032","concept"),
    ("storage","储能","885921","concept"),
    ("pv","光伏","881279","industry"),
    ("lithium_mine","锂矿","881267","industry"),
    ("innovative_drug","创新药","886015","concept"),
    ("cxo","CXO","885927","concept"),
    ("medical_device","医疗器械","881144","industry"),
    ("chem_drug","化学制药","881140","industry"),
    ("baijiu","白酒","881273","industry"),
    ("food","食品加工","881134","industry"),
    ("appliance","家电","881131","industry"),
    ("bank","银行","881155","industry"),
    ("broker","证券","881157","industry"),
    ("insurance","保险","881156","industry"),
    ("realestate","房地产","881153","industry"),
    ("construction","建筑装饰","881116","industry"),
    ("coal","煤炭","881105","industry"),
    ("power","电力","881145","industry"),
    ("grid","电网设备","881278","industry"),
    ("precious","贵金属","881169","industry"),
    ("industrial_metal","工业金属","881168","industry"),
    ("rare_earth","稀土永磁","885343","concept"),
    ("chemical","化工","881109","industry"),
    ("hog","猪肉","885573","concept"),
    ("agriculture","农业种植","885812","concept"),
];
pub fn sector_theme(id: &str) -> Option<(&'static str, &'static str, &'static str, &'static str)> {
    SECTOR_THEMES.iter().find(|t| t.0 == id).copied()
}
pub fn theme_order(id: &str) -> usize {
    SECTOR_THEMES.iter().position(|t| t.0 == id).unwrap_or(999)
}
pub fn short_industry(name: &str) -> String {
    if let Some((_, v)) = INDUSTRY_SHORT.iter().find(|(k, _)| *k == name) {
        return v.to_string();
    }
    let chars: Vec<char> = name.chars().collect();
    if chars.len() > 8 && name.ends_with("制造业") && chars.len() - 3 >= 4 {
        return chars[..chars.len() - 3].iter().collect();
    }
    name.to_string()
}
pub fn manual_sector(code: &str) -> Option<&'static str> {
    let up = code.to_ascii_uppercase();
    MANUAL_SECTOR.iter().find(|(k, _)| *k == up || *k == code).map(|(_, v)| *v)
}

pub fn fuyao_enabled() -> bool {
    std::env::var("FUYAO_API_KEY").map(|v| !v.trim().is_empty()).unwrap_or(false)
}
pub fn fuyao_get(client: &UpstreamClient, path: &str, now: i64) -> Option<Value> {
    let key = std::env::var("FUYAO_API_KEY").ok()?;
    let resp = client.get(&format!("https://fuyao.aicubes.cn{path}"), None, 15.0,
        &[("X-api-key".to_string(), key)], now as f64).ok()?;
    let data = resp.json()?;
    if data.get("code").and_then(|v| v.as_i64()) != Some(0) { return None; }
    Some(data.get("data").cloned().unwrap_or(Value::Null))
}
pub fn fetch_snapshot_fuyao(client: &UpstreamClient, symbols: &[String], now: i64)
    -> HashMap<String, Quote> {
    let mut ths_of: HashMap<String, String> = HashMap::new();
    for s in symbols {
        if (s.starts_with("sh") || s.starts_with("sz")) && is_digits(&s[2..], 6) {
            ths_of.insert(format!("{}.{}", &s[2..],
                if s.starts_with("sh") { "SH" } else { "SZ" }), s.clone());
        }
    }
    if ths_of.is_empty() { return HashMap::new(); }
    let mut codes: Vec<String> = ths_of.keys().cloned().collect();
    codes.sort();
    let Some(node) = fuyao_get(client,
        &format!("/api/a-share/prices/snapshot?thscodes={}", codes.join(",")), now)
        else { return HashMap::new() };
    let qtime = cn(now).fmt();
    let mut out = HashMap::new();
    for it in node.get("item").and_then(|v| v.as_array()).cloned().unwrap_or_default() {
        let Some(sym) = it.get("thscode").and_then(|v| v.as_str())
            .and_then(|c| ths_of.get(c)) else { continue };
        let (Some(mut cur), Some(prev)) =
            (fnum(it.get("last_price")), fnum(it.get("prev_price"))) else { continue };
        if cur <= 0.0 && prev > 0.0 { cur = prev; }
        if prev > 0.0 && cur > 0.0 {
            let chg = fnum(it.get("price_change_ratio_pct"))
                .unwrap_or((cur - prev) / prev * 100.0);
            out.insert(sym.clone(), Quote {
                name: None, prev_close: Some(prev), current: Some(cur),
                change_pct: Some(chg), quote_time: Some(qtime.clone()),
                ..Default::default() });
        }
    }
    out
}

pub fn parse_jsonp(text: &str) -> Option<Value> {
    let start = text.find('{')?;
    let end = text.rfind('}')?;
    serde_json::from_str(&text[start..=end]).ok()
}

// ---------------- nav / holdings / type / position ----------------
#[derive(Clone, Debug, Default)]
pub struct Nav {
    pub nav_date: Option<String>, pub dwjz: Option<f64>, pub jzzzl: Option<f64>,
    pub prev_nav_date: Option<String>, pub prev_dwjz: Option<f64>,
    pub prev_jzzzl: Option<f64>, pub stale: bool,
}
pub fn parse_nav_lsjz(data: &Value) -> Option<Nav> {
    let items = data.get("Data")?.get("LSJZList")?.as_array()?;
    let item = items.first()?;
    let prev = items.get(1);
    let f = |v: Option<&Value>| -> Option<f64> {
        match v { Some(Value::String(s)) if !s.is_empty() => s.parse().ok(),
                  Some(Value::Number(n)) => n.as_f64(), _ => None }
    };
    Some(Nav {
        nav_date: item.get("FSRQ").and_then(|v| v.as_str()).map(|s| s.to_string()),
        dwjz: Some(f(item.get("DWJZ"))?),
        jzzzl: Some(f(item.get("JZZZL")).unwrap_or(0.0)),
        prev_nav_date: prev.and_then(|p| p.get("FSRQ"))
            .and_then(|v| v.as_str()).map(|s| s.to_string()),
        prev_dwjz: prev.and_then(|p| f(p.get("DWJZ"))),
        prev_jzzzl: prev.map(|p| f(p.get("JZZZL")).unwrap_or(0.0)),
        stale: false,
    })
}
/// Danjuan nav history items -> [(date, nav)] newest first.
/// Tolerates date as "2026-12-25" / "2026/12/25" / epoch-ms number and
/// nav as string/number under "nav" or "value". Change pct is NOT
/// taken from the payload; callers self-compute from adjacent navs.
pub fn parse_danjuan_nav_items(data: &Value) -> Vec<(String, f64)> {
    let mut rows: Vec<(String, f64)> = Vec::new();
    let Some(items) = data.get("data").and_then(|d| d.get("items"))
        .and_then(|v| v.as_array()) else { return rows };
    for it in items {
        let date = match it.get("date") {
            Some(Value::String(s)) => {
                let s = s.trim().replace('/', "-");
                if s.len() >= 10 { Some(s[..10].to_string()) } else { None }
            }
            Some(Value::Number(n)) => n.as_f64().map(|ms| {
                let secs = if ms > 1e11 { (ms / 1000.0) as i64 }
                    else { ms as i64 };
                cn(secs).date.iso()
            }),
            _ => None,
        };
        let nav = fnum(it.get("nav")).or_else(|| fnum(it.get("value")));
        if let (Some(d), Some(n)) = (date, nav) {
            if n > 0.0 && !rows.iter().any(|(rd, _)| *rd == d) {
                rows.push((d, n));
            }
        }
    }
    rows.sort_by(|a, b| b.0.cmp(&a.0));
    rows
}
fn nav_change(cur: f64, base: Option<f64>) -> f64 {
    match base {
        Some(b) if b != 0.0 => py_round((cur / b - 1.0) * 100.0, 2),
        _ => 0.0,
    }
}
pub fn nav_from_danjuan_items(items: &[(String, f64)]) -> Option<Nav> {
    let (date, dwjz) = items.first()?;
    let prev = items.get(1);
    let prev2 = items.get(2);
    Some(Nav {
        nav_date: Some(date.clone()), dwjz: Some(*dwjz),
        jzzzl: Some(nav_change(*dwjz, prev.map(|p| p.1))),
        prev_nav_date: prev.map(|p| p.0.clone()),
        prev_dwjz: prev.map(|p| p.1),
        prev_jzzzl: prev.map(|p| nav_change(p.1, prev2.map(|p| p.1))),
        stale: false,
    })
}
fn fetch_danjuan_items(client: &UpstreamClient, code: &str, page: usize,
                       size: usize, now: i64) -> Vec<(String, f64)> {
    let url = format!(
        "https://danjuanfunds.com/djapi/fund/nav/history/{code}?page={page}&size={size}");
    match client.get(&url, Some(&format!("https://danjuanfunds.com/fund/{code}")),
                     10.0, &[], now as f64) {
        Ok(resp) => resp.json().map(|d| parse_danjuan_nav_items(&d))
            .unwrap_or_default(),
        Err(_) => Vec::new(),
    }
}
/// Danjuan second source for latest nav (EM lsjz failed/missing).
pub fn fetch_nav_danjuan(client: &UpstreamClient, code: &str, now: i64)
    -> Option<Nav> {
    nav_from_danjuan_items(&fetch_danjuan_items(client, code, 1, 5, now))
}
/// Danjuan nav-change history [(date, jzzzl)] newest first, change
/// self-computed from adjacent navs (one extra older row fetched).
/// Empty vec on total failure.
pub fn fetch_nav_history_danjuan(client: &UpstreamClient, code: &str,
                                 days: usize, now: i64)
    -> Vec<(String, f64)> {
    let want = days + 1;
    let mut items: Vec<(String, f64)> = Vec::new();
    let mut page = 1usize;
    while items.len() < want && page <= 10 {
        let size = (want - items.len()).clamp(5, 100);
        let batch = fetch_danjuan_items(client, code, page, size, now);
        if batch.is_empty() { break; }
        let before = items.len();
        for row in batch {
            if !items.iter().any(|(d, _)| *d == row.0) { items.push(row); }
        }
        if items.len() == before { break; }
        page += 1;
    }
    items.sort_by(|a, b| b.0.cmp(&a.0));
    let mut rows = Vec::new();
    for i in 0..items.len().saturating_sub(1) {
        rows.push((items[i].0.clone(),
                   nav_change(items[i].1, Some(items[i + 1].1))));
    }
    rows.truncate(days);
    rows
}

pub fn fetch_nav_upstream(client: &UpstreamClient, code: &str, now: i64) -> Option<Nav> {
    let url = format!("https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=2");
    if let Ok(resp) = client.get(&url,
        Some(&format!("https://fund.eastmoney.com/f10/jjjz_{code}.html")),
        10.0, &[], now as f64) {
        if let Some(nav) = resp.json().and_then(|d| parse_nav_lsjz(&d)) {
            return Some(nav);
        }
    }
    // EM failed/missing -> danjuan (free second source) -> fuyao.
    if let Some(nav) = fetch_nav_danjuan(client, code, now) {
        return Some(nav);
    }
    if fuyao_enabled() {
        let node = fuyao_get(client, &format!(
            "/api/fund/performance/nav?thscode={code}.OF&range=month&nav_type=unit"), now)?;
        let mut items: Vec<Value> = node.get("item").and_then(|v| v.as_array())
            .cloned().unwrap_or_default().into_iter()
            .filter(|it| it.get("unit_nav").map(|v| !v.is_null()).unwrap_or(false))
            .collect();
        items.sort_by(|a, b| fnum(a.get("nav_date")).unwrap_or(0.0)
            .partial_cmp(&fnum(b.get("nav_date")).unwrap_or(0.0)).unwrap());
        let last = items.last()?;
        let prev = items.get(items.len().wrapping_sub(2));
        let prev2 = items.get(items.len().wrapping_sub(3));
        let dwjz = fnum(last.get("unit_nav"))?;
        let prev_dwjz = prev.and_then(|p| fnum(p.get("unit_nav")));
        let prev2_dwjz = prev2.and_then(|p| fnum(p.get("unit_nav")));
        let chg = |cur: Option<f64>, base: Option<f64>| match (cur, base) {
            (Some(c), Some(b)) if c != 0.0 && b != 0.0 =>
                py_round((c / b - 1.0) * 100.0, 2),
            _ => 0.0,
        };
        let date = |it: Option<&Value>| it.and_then(|i| fnum(i.get("nav_date")))
            .map(|ms| cn((ms / 1000.0) as i64).date.iso());
        return Some(Nav {
            nav_date: date(Some(last)), dwjz: Some(dwjz),
            jzzzl: Some(chg(Some(dwjz), prev_dwjz)),
            prev_nav_date: date(prev), prev_dwjz,
            prev_jzzzl: prev.map(|_| chg(prev_dwjz, prev2_dwjz)),
            stale: false,
        });
    }
    None
}

// ---------------- xueqiu quote (registered fallback, not wired) ----------------
// Anonymous-cookie seeding + quote fetcher. NOT hooked into the
// production quote chain: seeding from sj2 is currently WAF-blocked
// (homepage returns a challenge page, no xq_a_token, quote answers
// 400016; verified 2026-12-28), so wiring it in would only add
// failing calls on sina outages. Registered in upstream management
// (12/min, concurrency 1); enable in refresh_quotes once seeding
// works again. Never enters the minute rotation.
pub fn xueqiu_symbol(sym: &str) -> Option<String> {
    if (sym.starts_with("sh") || sym.starts_with("sz"))
        && is_digits(&sym[2..], 6) {
        return Some(sym.to_ascii_uppercase());
    }
    if sym.starts_with("hk") && is_digits(&sym[2..], 5) {
        return Some(format!("HK{}", &sym[2..]));
    }
    if let Some(rest) = sym.strip_prefix("gb_") {
        if !rest.is_empty()
            && rest.chars().all(|c| c.is_ascii_alphanumeric() || c == '.') {
            return Some(rest.to_ascii_uppercase());
        }
    }
    None
}
/// Set-Cookie headers -> Cookie header value; None unless a non-empty
/// xq_a_token was planted (WAF-only acw_tc does not count).
pub fn cookie_header_from_set_cookies(headers: &[(String, String)])
    -> Option<String> {
    let mut pairs: Vec<String> = Vec::new();
    let mut has_token = false;
    for (k, v) in headers {
        if !k.eq_ignore_ascii_case("set-cookie") { continue; }
        let pair = v.split(';').next().unwrap_or("").trim();
        let Some((name, value)) = pair.split_once('=') else { continue };
        if value.is_empty() { continue; }
        if name == "xq_a_token" { has_token = true; }
        if !pairs.iter().any(|p| p.starts_with(&format!("{name}="))) {
            pairs.push(pair.to_string());
        }
    }
    if has_token && !pairs.is_empty() { Some(pairs.join("; ")) } else { None }
}
pub fn xueqiu_auth_failed(data: &Value) -> bool {
    match data.get("error_code") {
        Some(Value::String(s)) => s != "0",
        Some(Value::Number(n)) => n.as_i64() != Some(0),
        _ => false,
    }
}
pub fn parse_xueqiu_quote(data: &Value) -> Option<Quote> {
    let q = data.get("data")?.get("quote")?;
    let cur = fnum(q.get("current"))?;
    let prev = fnum(q.get("last_close"))?;
    if cur <= 0.0 || prev <= 0.0 { return None; }
    let chg = fnum(q.get("percent"))
        .unwrap_or_else(|| (cur - prev) / prev * 100.0);
    Some(Quote {
        name: q.get("name").and_then(|v| v.as_str()).map(|s| s.to_string()),
        prev_close: Some(prev), current: Some(cur),
        change_pct: Some(chg),
        quote_time: fnum(q.get("timestamp"))
            .map(|ms| cn((ms / 1000.0) as i64).fmt()),
        ..Default::default()
    })
}
static XUEQIU_COOKIE: std::sync::Mutex<Option<(String, i64)>> =
    std::sync::Mutex::new(None);
const XUEQIU_COOKIE_TTL: i64 = 3600;
fn seed_xueqiu_cookie(client: &UpstreamClient, now: i64) -> Option<String> {
    let resp = client.get("https://xueqiu.com/", None, 15.0,
        &[(crate::upstream::DUMP_HEADERS_PSEUDO.to_string(), "1".into()),
          ("Accept".to_string(), "text/html".into())],
        now as f64).ok()?;
    let cookie = cookie_header_from_set_cookies(&resp.headers);
    if cookie.is_none() {
        client.record_outcome("https://xueqiu.com/", false,
            Some("seed_blocked: no xq_a_token"), now as f64);
    }
    if let Some(c) = &cookie {
        *XUEQIU_COOKIE.lock().unwrap() = Some((c.clone(), now));
    }
    cookie
}
fn xueqiu_cookie(client: &UpstreamClient, now: i64, force_reseed: bool)
    -> Option<String> {
    if !force_reseed {
        if let Some((c, ts)) = XUEQIU_COOKIE.lock().unwrap().clone() {
            if now - ts < XUEQIU_COOKIE_TTL { return Some(c); }
        }
    }
    seed_xueqiu_cookie(client, now)
}
/// One-symbol xueqiu quote with seed + one reseed-retry on auth
/// failure (400016). Currently unused in production (see above).
#[allow(dead_code)]
pub fn fetch_quote_xueqiu(client: &UpstreamClient, sym: &str, now: i64)
    -> Option<Quote> {
    let xsym = xueqiu_symbol(sym)?;
    for attempt in 0..2 {
        let cookie = xueqiu_cookie(client, now, attempt > 0)?;
        let url = format!(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol={xsym}&extend=detail");
        let resp = client.get(&url,
            Some(&format!("https://xueqiu.com/S/{xsym}")), 10.0,
            &[("Cookie".to_string(), cookie)], now as f64).ok()?;
        let data = resp.json()?;
        if xueqiu_auth_failed(&data) {
            *XUEQIU_COOKIE.lock().unwrap() = None;
            continue;
        }
        return parse_xueqiu_quote(&data);
    }
    None
}

#[derive(Clone, Debug, Default)]
pub struct HoldingsPayload {
    pub holdings: Vec<Holding>, pub report_label: Option<String>,
    pub report_date: Option<String>, pub source: Option<String>, pub stale: bool,
}
fn strip_tags(html: &str) -> String {
    let mut out = String::new();
    let mut in_tag = false;
    for c in html.chars() {
        match c {
            '<' => in_tag = true,
            '>' => in_tag = false,
            _ if !in_tag => out.push(c),
            _ => {}
        }
    }
    out
}
/// parse_holdings: jjcc apidata content table.
pub fn parse_holdings(text: &str) -> HoldingsPayload {
    let html = match text.find("content:\"") {
        Some(i) => {
            let rest = &text[i + 9..];
            // greedy to last quote before , or } (Python re.S greedy)
            let mut end = rest.len();
            for (j, _) in rest.match_indices('"') {
                let after = rest[j + 1..].trim_start();
                if after.starts_with(',') || after.starts_with('}') { end = j; }
            }
            rest[..end].replace("\\\"", "\"")
        }
        None => text.to_string(),
    };
    let report_label = find_quarter_label(&html);
    let report_date = html.find("截止至：").and_then(|i| {
        let rest = &html[i..];
        let start = rest.find('>')? + 1;
        let end = rest[start..].find('<')? + start;
        let d = rest[start..end].trim().to_string();
        if d.len() >= 8 { Some(d) } else { None }
    });
    // table rows: split on <tr, cells on <td/<th
    let mut holdings = Vec::new();
    for row_html in html.split("<tr").skip(1) {
        let row_html = row_html.split("</tr>").next().unwrap_or("");
        let mut cells: Vec<String> = Vec::new();
        for cell in row_html.split("<t").skip(1) {
            if !(cell.starts_with('d') || cell.starts_with('h')) { continue; }
            let Some(gt) = cell.find('>') else { continue };
            let inner = &cell[gt + 1..];
            let inner = inner.split("</t").next().unwrap_or(inner);
            cells.push(strip_tags(inner).trim().to_string());
        }
        if cells.len() >= 7
            && !cells[0].is_empty() && cells[0].bytes().all(|b| b.is_ascii_digit())
            && !cells[1].is_empty() {
            if let Some(w) = parse_weight_pct(&cells[6]) {
                holdings.push(Holding::new(cells[1].trim(), cells[2].trim(), w));
            }
        }
    }
    holdings.truncate(10);
    HoldingsPayload { holdings, report_label, report_date,
                      source: None, stale: false }
}
fn find_quarter_label(html: &str) -> Option<String> {
    // (\d{4}年\d季度)
    let chars: Vec<char> = html.chars().collect();
    for i in 0..chars.len().saturating_sub(7) {
        if chars[i..i + 4].iter().all(|c| c.is_ascii_digit())
            && chars[i + 4] == '年' && chars[i + 5].is_ascii_digit()
            && chars[i + 6] == '季' && chars[i + 7] == '度' {
            return Some(chars[i..i + 8].iter().collect());
        }
    }
    None
}
fn parse_weight_pct(s: &str) -> Option<f64> {
    let pct = s.find('%')?;
    let before = &s[..pct];
    let num: String = before.chars().rev()
        .take_while(|c| c.is_ascii_digit() || *c == '.' || *c == ' ')
        .collect::<String>().chars().rev().collect();
    num.trim().parse().ok()
}
pub fn fetch_holdings_upstream(client: &UpstreamClient, code: &str, now: i64)
    -> Option<HoldingsPayload> {
    let url = format!("https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jjcc&code={code}&topline=10&year=&month=&rt=0.1");
    if let Ok(resp) = client.get(&url,
        Some(&format!("https://fundf10.eastmoney.com/ccmx_{code}.html")),
        10.0, &[], now as f64) {
        let mut parsed = parse_holdings(&resp.text());
        if !parsed.holdings.is_empty() {
            parsed.source = Some("jjcc".into());
            return Some(parsed);
        }
    }
    // Eastmoney jjcc failed/empty -> fuyao fallback (only non-empty
    // cached, mirroring Python). Overseas-archive leg runs in
    // store::holdings_for (needs DB maps/status bookkeeping).
    if let Some((parsed, _ratio)) =
        crate::fallback::fetch_fuyao_holdings_raw(client, code, now) {
        if !parsed.holdings.is_empty() {
            return Some(parsed);
        }
    }
    None
}
pub fn parse_fund_type(data: &Value, code: &str) -> Option<String> {
    for d in data.get("Datas")?.as_array()? {
        if d.get("CODE").and_then(|v| v.as_str()) == Some(code) {
            let cat = d.get("CATEGORY").map(|v| match v {
                Value::String(s) => s.clone(), other => other.to_string() });
            if let Some(c) = &cat {
                if c != "700" && c != "780" { continue; }
            }
            if let Some(ft) = d.get("FundBaseInfo").and_then(|b| b.get("FTYPE"))
                .and_then(|v| v.as_str()).filter(|s| !s.is_empty()) {
                return Some(ft.to_string());
            }
            if cat.as_deref() == Some("780") {
                return Some("香港互认基金".into());
            }
            return None;
        }
    }
    None
}
pub fn fetch_fund_type_upstream(client: &UpstreamClient, code: &str, now: i64)
    -> Option<String> {
    let url = format!("https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={code}");
    let resp = client.get(&url, None, 10.0, &[], now as f64).ok()?;
    parse_fund_type(&resp.json()?, code)
}
pub fn parse_stock_position(text: &str) -> Option<f64> {
    let i = text.find("Data_assetAllocation")?;
    let rest = &text[i..];
    let start = rest.find('{')?;
    // find matching }; (JSON object may contain nested braces)
    let bytes = rest.as_bytes();
    let (mut depth, mut end) = (0i32, None);
    for j in start..bytes.len() {
        match bytes[j] {
            b'{' => depth += 1,
            b'}' => { depth -= 1; if depth == 0 { end = Some(j); break; } }
            _ => {}
        }
    }
    let data: Value = serde_json::from_str(&rest[start..=end?]).ok()?;
    for s in data.get("series")?.as_array()? {
        if s.get("name").and_then(|v| v.as_str()) == Some("股票占净比") {
            let vals: Vec<f64> = s.get("data")?.as_array()?.iter()
                .filter_map(|v| v.as_f64()).collect();
            return vals.last().copied();
        }
    }
    None
}
pub fn parse_stock_market_map(text: &str) -> HashMap<String, Option<String>> {
    let mut out = HashMap::new();
    let Some(i) = text.find("stockCodesNew") else { return out };
    let rest = &text[i..];
    let Some(start) = rest.find('[') else { return out };
    let Some(end) = rest[start..].find(']') else { return out };
    let entries: Vec<Value> = serde_json::from_str(&rest[start..=start + end])
        .unwrap_or_default();
    for e in entries {
        let e = e.as_str().unwrap_or("").trim().to_string();
        if e.is_empty() { continue; }
        match e.split_once('.') {
            Some((pref, code)) if !pref.is_empty()
                && pref.bytes().all(|b| b.is_ascii_digit()) => {
                out.insert(code.trim().to_ascii_uppercase(), Some(pref.to_string()));
            }
            _ => { out.insert(e.to_ascii_uppercase(), None); }
        }
    }
    out
}
pub fn fetch_pingzhong(client: &UpstreamClient, code: &str, now: i64) -> Option<String> {
    client.get(&format!("https://fund.eastmoney.com/pingzhongdata/{code}.js"),
        Some("https://fund.eastmoney.com/"), 30.0, &[], now as f64)
        .ok().map(|r| r.text())
}

// ---------------- benchmark / feeder index / industry / bk ----------------
const JBGK_LABELS: &[&str] = &["基金全称","基金简称","基金代码","基金类型","发行日期",
    "成立日期/规模","资产规模","份额规模","基金管理人","基金托管人","基金经理人",
    "基金经理","管理费率","托管费率","销售服务费率","最高认购费率","最高申购费率",
    "最高赎回费率","业绩比较基准","跟踪标的","投资目标","投资理念","投资范围",
    "投资策略","分红政策","收益分配原则","风险收益特征","◆"];
pub fn parse_jbgk_benchmark(text: &str) -> (Option<String>, Option<String>) {
    let txt = strip_tags(text).split_whitespace().collect::<Vec<_>>().join(" ");
    let seg = |label: &str| -> Option<String> {
        let i = txt.find(label)?;
        let s = txt[i + label.len()..].trim_start_matches([' ', ':', '：']);
        let mut cut = s.len();
        for l in JBGK_LABELS {
            if *l != label {
                if let Some(j) = s.find(l) {
                    if j > 0 && j < cut { cut = j; }
                }
            }
        }
        let v: String = s[..cut].trim().chars().take(300).collect();
        if v.is_empty() { None } else { Some(v) }
    };
    (seg("业绩比较基准"), seg("基金全称").or_else(|| seg("基金简称")))
}
pub fn fetch_benchmark_upstream(client: &UpstreamClient, code: &str, now: i64)
    -> (Option<String>, Option<String>) {
    match client.get(&format!("https://fundf10.eastmoney.com/jbgk_{code}.html"),
        Some("https://fundf10.eastmoney.com/"), 15.0, &[], now as f64) {
        Ok(resp) => parse_jbgk_benchmark(&resp.text()),
        Err(_) => (None, None),
    }
}
pub fn parse_benchmark_index_name(text: &str) -> Option<String> {
    let txt = strip_tags(text).split_whitespace().collect::<Vec<_>>().join(" ");
    if let Some(i) = txt.find("跟踪标的") {
        let rest = txt[i + "跟踪标的".len()..].trim_start();
        let token = rest.split_whitespace().next().unwrap_or("");
        if token.contains("指数") { return Some(token.to_string()); }
    }
    if let Some(i) = txt.find("业绩比较基准") {
        let rest = txt[i + "业绩比较基准".len()..].trim_start();
        if let Some(j) = rest.find("指数") {
            return Some(rest[..j + "指数".len()].trim().to_string());
        }
    }
    None
}
pub fn url_encode(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || b"-_.~".contains(&b) {
            out.push(b as char);
        } else { out += &format!("%{b:02X}"); }
    }
    out
}
fn suggest_token() -> String {
    std::env::var("EM_SUGGEST_TOKEN").unwrap_or_default()
}
/// _suggest_index_secid: full name then shorter prefixes; index rows only
/// (QuoteID with numeric prefix, SecurityTypeName contains 指数 when present).
pub fn suggest_index_secid(client: &UpstreamClient, index_name: &str, now: i64)
    -> Option<String> {
    let core = index_name.strip_suffix("指数").unwrap_or(index_name);
    let mut queries: Vec<String> = Vec::new();
    for q in [index_name, core] {
        if !q.is_empty() && !queries.contains(&q.to_string()) {
            queries.push(q.to_string());
        }
    }
    let mut c: Vec<char> = core.chars().collect();
    while c.len() > 4 {
        c.pop();
        let q: String = c.iter().collect();
        if !queries.contains(&q) { queries.push(q); }
    }
    for q in queries {
        let url = format!("https://searchapi.eastmoney.com/api/suggest/get?input={}&type=14&token={}",
            url_encode(&q), suggest_token());
        let Ok(resp) = client.get(&url, Some("https://quote.eastmoney.com/"),
            10.0, &[], now as f64) else { continue };
        let Some(data) = resp.json() else { continue };
        let rows = data.get("QuotationCodeTable").and_then(|t| t.get("Data"))
            .and_then(|d| d.as_array()).cloned().unwrap_or_default();
        for r in &rows {
            let qid = r.get("QuoteID").and_then(|v| v.as_str()).unwrap_or("");
            let name = r.get("Name").and_then(|v| v.as_str()).unwrap_or("");
            let qid_ok = qid.len() == 8
                && ["0.", "1.", "2."].iter().any(|p| qid.starts_with(p))
                && is_digits(&qid[2..], 6);
            if qid_ok && name.chars().count() >= 4
                && (index_name.starts_with(name) || index_name.contains(name)
                    || core.starts_with(name)) {
                return Some(qid.to_string());
            }
        }
    }
    None
}
/// resolve_em_secid suggest leg (JP/KR/TW): exact-name pass then prefix
/// pass, preferred shares never match a common-share name.
pub fn suggest_stock_secid(client: &UpstreamClient, code: &str, name: &str,
                           want_types: &[&str], now: i64) -> Option<String> {
    let c = code.trim().to_ascii_uppercase();
    let mut queries: Vec<String> = Vec::new();
    if (c.len() == 4 || c.len() == 5 || c.len() == 6)
        && c.bytes().take(4).all(|b| b.is_ascii_digit()) {
        queries.push(c.clone());
    }
    let n = name.trim();
    if !n.is_empty() {
        queries.push(n.to_string());
        let mut s: Vec<char> = n.chars().collect();
        while s.len() > 2 {
            s.pop();
            let q: String = s.iter().collect();
            if !queries.contains(&q) { queries.push(q); }
        }
    }
    let norm = |s: &str| -> String {
        s.to_lowercase().chars().filter(|c| c.is_alphanumeric()).collect()
    };
    let name_exact = |a: &str, b: &str| {
        let (a, b) = (norm(a), norm(b));
        !a.is_empty() && a == b
    };
    let name_match = |a: &str, b: &str| -> bool {
        let (a, b) = (a.trim(), b.trim());
        if a.is_empty() || b.is_empty() { return false; }
        if a == b || name_exact(a, b) { return true; }
        let pref = |s: &str| s.contains("优先")
            || s.to_lowercase().contains("preferred");
        if pref(b) || pref(a) { return false; }
        a.starts_with(b) || b.starts_with(a)
    };
    for q in queries {
        let url = format!("https://searchapi.eastmoney.com/api/suggest/get?input={}&type=14&count=10&token={}",
            url_encode(&q), suggest_token());
        let Ok(resp) = client.get(&url, Some("https://quote.eastmoney.com/"),
            10.0, &[], now as f64) else { continue };
        let Some(data) = resp.json() else { continue };
        let rows = data.get("QuotationCodeTable").and_then(|t| t.get("Data"))
            .and_then(|d| d.as_array()).cloned().unwrap_or_default();
        for exact in [true, false] {
            for r in &rows {
                let qid = r.get("QuoteID").and_then(|v| v.as_str()).unwrap_or("");
                let stype = r.get("SecurityTypeName").and_then(|v| v.as_str()).unwrap_or("");
                let rname = r.get("Name").and_then(|v| v.as_str()).unwrap_or("");
                let prefix_ok = ["176.", "177.", "178."].iter()
                    .any(|p| qid.starts_with(p));
                let matched = if exact { name_exact(n, rname) } else { name_match(n, rname) };
                if want_types.contains(&stype) && prefix_ok && matched {
                    return Some(qid.to_string());
                }
            }
        }
    }
    None
}
pub fn fetch_industry_upstream(client: &UpstreamClient, code: &str, now: i64)
    -> Option<String> {
    if let Some(m) = manual_sector(code) { return Some(m.to_string()); }
    if !is_digits(code, 6) { return None; }
    let prefix = if code.starts_with("92") || code.starts_with(['4', '8']) { "BJ" }
        else if code.starts_with(['6', '9', '5']) || code.starts_with("11") { "SH" }
        else { "SZ" };
    // Python retries up to 5 with backoff; adapter budget/breaker bounds it.
    for attempt in 0..5 {
        let url = format!("https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={prefix}{code}");
        match client.get(&url, Some("https://emweb.securities.eastmoney.com/"),
                         10.0, &[], now as f64) {
            Ok(resp) => {
                let data = resp.json()?;
                let jbzl = data.get("jbzl")?;
                let first = if jbzl.is_array() { jbzl.as_array()?.first()? } else { jbzl };
                let raw = first.get("INDUSTRYCSRC1").and_then(|v| v.as_str())
                    .unwrap_or("").trim();
                if raw.is_empty() { return None; }
                let ind = raw.split_once('-').map(|(_, b)| b.trim()).unwrap_or(raw);
                return Some(ind.to_string());
            }
            Err(e) => {
                if e.contains("suppressed") { return None; }
                if attempt < 4 {
                    std::thread::sleep(std::time::Duration::from_secs_f64(
                        [0.5, 1.0, 2.0, 3.0][attempt]));
                }
            }
        }
    }
    None
}

#[derive(Clone, Debug)]
pub struct BkIndex { pub date: String, pub change_pct: Option<f64>,
                     pub streak: i64, pub is_today: bool }
pub fn parse_bk_today(text: &str, bk: &str) -> Option<(String, f64, String)> {
    let data = parse_jsonp(text)?;
    let node = data.get(&format!("bk_{bk}"))?;
    let current: f64 = match node.get("11") {
        Some(Value::String(s)) => s.parse().ok()?,
        Some(Value::Number(n)) => n.as_f64()?,
        _ => return None,
    };
    let date = node.get("1").map(|v| match v {
        Value::String(s) => s.clone(), other => other.to_string() })
        .unwrap_or_default();
    if !is_digits(&date, 8) || current <= 0.0 { return None; }
    Some((date, current,
          node.get("name").and_then(|v| v.as_str()).unwrap_or("").to_string()))
}
pub fn parse_bk_last(text: &str) -> Vec<(String, f64)> {
    let Some(data) = parse_jsonp(text) else { return Vec::new() };
    let raw = data.get("data").and_then(|v| v.as_str()).unwrap_or("");
    let mut out = Vec::new();
    for row in raw.split(';') {
        let parts: Vec<&str> = row.split(',').collect();
        if parts.len() >= 5 && is_digits(parts[0], 8) {
            if let Ok(close) = parts[4].parse::<f64>() {
                if close > 0.0 { out.push((parts[0].to_string(), close)); }
            }
        }
    }
    out
}
pub fn bk_streak(closes: &[f64]) -> i64 {
    if closes.len() < 2 { return 0; }
    let diffs: Vec<f64> = closes.windows(2).map(|w| w[1] - w[0]).collect();
    let last = *diffs.last().unwrap();
    if last == 0.0 { return 0; }
    let sign = if last > 0.0 { 1 } else { -1 };
    let mut n = 0i64;
    for d in diffs.iter().rev() {
        if *d == 0.0 || (*d > 0.0) != (sign > 0) { break; }
        n += 1;
    }
    sign * n
}
pub fn bk_index_payload(today: Option<(String, f64, String)>,
                        last_rows: &[(String, f64)], today_cn: &str)
    -> Option<BkIndex> {
    let mut rows: Vec<(String, f64)> = last_rows.to_vec();
    if let Some((date, current, _)) = &today {
        if rows.last().map(|r| &r.0) == Some(date) {
            rows.last_mut().unwrap().1 = *current;
        } else if rows.last().map(|r| date > &r.0).unwrap_or(true) {
            rows.push((date.clone(), *current));
        }
    }
    if rows.len() < 2 { return None; }
    let closes: Vec<f64> = rows.iter().map(|r| r.1).collect();
    let change = if closes[closes.len() - 2] != 0.0 {
        Some(py_round((closes[closes.len() - 1] / closes[closes.len() - 2] - 1.0) * 100.0, 2))
    } else { None };
    let is_today = today.as_ref().map(|t| t.0 == today_cn).unwrap_or(false)
        && rows.last().map(|r| r.0 == today_cn).unwrap_or(false);
    Some(BkIndex { date: rows.last().unwrap().0.clone(), change_pct: change,
                   streak: bk_streak(&closes), is_today })
}
pub fn fetch_bk_today(client: &UpstreamClient, bk: &str, now: i64)
    -> Option<(String, f64, String)> {
    client.get(
        &format!("https://d.10jqka.com.cn/v6/line/bk_{bk}/01/today.js"),
        Some("https://q.10jqka.com.cn/"), 10.0, &[], now as f64)
        .ok().and_then(|r| parse_bk_today(&r.text(), bk))
}
pub fn fetch_bk_last_rows(client: &UpstreamClient, bk: &str, now: i64)
    -> Vec<(String, f64)> {
    client.get(
        &format!("https://d.10jqka.com.cn/v6/line/bk_{bk}/01/last.js"),
        Some("https://q.10jqka.com.cn/"), 10.0, &[], now as f64)
        .ok().map(|r| parse_bk_last(&r.text())).unwrap_or_default()
}

// ---------------- trends ----------------
#[derive(Clone, Debug, Default)]
pub struct Trends { pub pre_close: Option<f64>, pub points: Vec<(i64, f64)> }
pub enum TrendsFetch { Payload(Trends), Short, None }

pub fn parse_tencent_trends(data: &Value, tcode: &str, date_str: &str, now: i64)
    -> TrendsFetch {
    let node = data.get("data").and_then(|d| d.get(tcode));
    let Some(node) = node.filter(|n| n.is_object() && !n.as_object().unwrap().is_empty())
        else { return TrendsFetch::None };
    let node_date = node.get("data").and_then(|d| d.get("date"))
        .and_then(|v| v.as_str()).unwrap_or("");
    if !node_date.is_empty() && node_date != date_str.replace('-', "") {
        return TrendsFetch::None;
    }
    let rows = node.get("data").and_then(|d| d.get("data"))
        .and_then(|d| d.as_array()).cloned().unwrap_or_default();
    let qt = node.get("qt").and_then(|q| q.get(tcode))
        .and_then(|q| q.as_array()).cloned().unwrap_or_default();
    let pre_close = qt.get(4).and_then(|v| match v {
        Value::String(s) => s.parse().ok(), Value::Number(n) => n.as_f64(),
        _ => None });
    let is_us = tcode.starts_with("us");
    let Some(date) = Date::parse(date_str) else { return TrendsFetch::None };
    let mut points = Vec::new();
    for line in &rows {
        let Some(line) = line.as_str() else { continue };
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() < 2 || parts[0].len() != 4 { continue; }
        let (Ok(hh), Ok(mm), Ok(close)) = (parts[0][..2].parse::<u32>(),
            parts[0][2..].parse::<u32>(), parts[1].parse::<f64>()) else { continue };
        let dt = DateTime { date, hour: hh, min: mm, sec: 0 };
        let ts = if is_us {
            let mut ts = epoch_et(dt);
            if ts > now + 3600 { ts -= 86400; }
            ts
        } else { epoch_at(dt, 8) };
        points.push((ts, close));
    }
    if points.len() < 10 && is_us { return TrendsFetch::None; }
    if points.len() < 2 { return TrendsFetch::Short; }
    points.sort_by_key(|p| p.0);
    TrendsFetch::Payload(Trends { pre_close, points })
}
pub fn fetch_tencent_trends(client: &UpstreamClient, secid: &str,
                            date_str: &str, now: i64) -> TrendsFetch {
    let Some(tcode) = tencent_code(secid) else { return TrendsFetch::None };
    for attempt in 0..2 {
        match client.get(
            &format!("https://ifzq.gtimg.cn/appstock/app/minute/query?code={tcode}"),
            Some("https://gu.qq.com/"), 10.0, &[], now as f64) {
            Ok(resp) => match resp.json() {
                Some(data) => return parse_tencent_trends(&data, &tcode, date_str, now),
                None => return TrendsFetch::None,
            },
            Err(e) => {
                if attempt == 1 || e.contains("suppressed") {
                    return TrendsFetch::None;
                }
                std::thread::sleep(std::time::Duration::from_secs_f64(0.6));
            }
        }
    }
    TrendsFetch::None
}
pub fn parse_em_trends(data: &Value) -> Option<Trends> {
    let node = data.get("data")?;
    if node.is_null() { return None; }
    let mut points = Vec::new();
    for line in node.get("trends").and_then(|t| t.as_array()).cloned().unwrap_or_default() {
        let Some(line) = line.as_str() else { continue };
        let parts: Vec<&str> = line.split(',').collect();
        if parts.len() < 3 { continue; }
        let Some(date) = Date::parse(parts[0]) else { continue };
        let hm: Vec<&str> = parts[0].split_whitespace().collect();
        let (hh, mm) = if hm.len() > 1 {
            let p: Vec<&str> = hm[1].split(':').collect();
            (p.first().and_then(|s| s.parse().ok()).unwrap_or(0),
             p.get(1).and_then(|s| s.parse().ok()).unwrap_or(0))
        } else { (0, 0) };
        if let Ok(close) = parts[2].parse::<f64>() {
            points.push((epoch_at(DateTime { date, hour: hh, min: mm, sec: 0 }, 8), close));
        }
    }
    if points.is_empty() { return None; }
    Some(Trends { pre_close: fnum(node.get("preClose")), points })
}
pub fn parse_yahoo_trends(data: &Value) -> Option<Trends> {
    let result = data.get("chart")?.get("result")?.as_array()?.first()?;
    let meta = result.get("meta");
    let pre_close = meta.and_then(|m| fnum(m.get("chartPreviousClose")))
        .or_else(|| meta.and_then(|m| fnum(m.get("previousClose"))));
    let timestamps = result.get("timestamp").and_then(|t| t.as_array())
        .cloned().unwrap_or_default();
    let closes = result.get("indicators").and_then(|i| i.get("quote"))
        .and_then(|q| q.as_array()).and_then(|a| a.first())
        .and_then(|q| q.get("close")).and_then(|c| c.as_array())
        .cloned().unwrap_or_default();
    let mut points = Vec::new();
    let mut last: Option<f64> = None;
    for (ts, close) in timestamps.iter().zip(closes.iter()) {
        let c = match fnum(Some(close)) {
            Some(c) => c,
            None => match last { Some(l) => l, None => continue },
        };
        last = Some(c);
        if let Some(ts) = fnum(Some(ts)) { points.push((ts as i64, c)); }
    }
    if points.len() < 2 { return None; }
    points.sort_by_key(|p| p.0);
    Some(Trends { pre_close, points })
}
pub fn fetch_yahoo_trends(client: &UpstreamClient, secid: &str, now: i64)
    -> Option<Trends> {
    let symbol = yahoo_symbol(secid)?;
    for host in ["query1", "query2"] {
        let url = format!("https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d&includePrePost=false");
        if let Ok(resp) = client.get(&url, None, 8.0, &[], now as f64) {
            if let Some(tr) = resp.json().and_then(|d| parse_yahoo_trends(&d)) {
                return Some(tr);
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parsers() {
        let nav = parse_nav_lsjz(&serde_json::json!({"Data":{"LSJZList":[
            {"FSRQ":"2026-12-23","DWJZ":"1.2345","JZZZL":"0.56"},
            {"FSRQ":"2026-12-22","DWJZ":"1.2276","JZZZL":"-0.10"}]}})).unwrap();
        assert_eq!(nav.dwjz, Some(1.2345));
        assert_eq!(nav.prev_dwjz, Some(1.2276));
        let hold = parse_holdings(r#"var apidata={ content:"<table><tr><th>序号</th></tr><tr><td>1</td><td>600519</td><td>贵州茅台</td><td>1</td><td>1</td><td>x</td><td>9.50%</td><td>1</td><td>1</td></tr></table><p>2026年3季度 截止至：<font>2026-09-30</font></p>", arryear:[2026]};"#);
        assert_eq!(hold.holdings.len(), 1);
        assert_eq!(hold.holdings[0].weight, 9.5);
        assert_eq!(hold.report_label.as_deref(), Some("2026年3季度"));
        assert_eq!(hold.report_date.as_deref(), Some("2026-09-30"));
        assert_eq!(parse_stock_position(
            r#"var Data_assetAllocation = {"series":[{"name":"股票占净比","data":[80.1,84.55]}]};"#),
            Some(84.55));
        let mmap = parse_stock_market_map(
            r#"var stockCodesNew = ["105.NVDA","116.00883","ICICIBC"];"#);
        assert_eq!(mmap["NVDA"].as_deref(), Some("105"));
        assert_eq!(mmap["ICICIBC"], None);
        let (bench, name) = parse_jbgk_benchmark(
            "<div>基金全称 某某纯债债券型证券投资基金 业绩比较基准 中证综合债指数收益率*90%+活期存款利率*10% 跟踪标的 无</div>");
        assert_eq!(name.as_deref(), Some("某某纯债债券型证券投资基金"));
        assert!(bench.unwrap().contains("中证综合债"));
        assert_eq!(short_industry("酒、饮料和精制茶制造业"), "酒饮料");
        assert_eq!(manual_sector("NVDA"), Some("半导体"));
        assert!(sector_theme("semi").is_some());
    }
    #[test]
    fn danjuan_nav_parse_and_self_calc() {
        // fixture shape captured from sj2 probe 2026-12-28 (110022)
        let data = serde_json::json!({"data":{"items":[
            {"date":"2026-12-25","nav":"3.1180","percentage":"0.61","value":"3.1180"},
            {"date":"2026-12-24","nav":"3.0990","percentage":"-0.51","value":"3.0990"},
            {"date":"2026-12-23","nav":"3.1150","percentage":"0.1","value":"3.1150"}],
            "current_page":1,"size":5,"total_items":3952},"result_code":0});
        let items = parse_danjuan_nav_items(&data);
        assert_eq!(items.len(), 3);
        let nav = nav_from_danjuan_items(&items).unwrap();
        assert_eq!(nav.nav_date.as_deref(), Some("2026-12-25"));
        assert_eq!(nav.dwjz, Some(3.1180));
        assert_eq!(nav.jzzzl, Some(0.61)); // self-calc, matches EM JZZZL
        assert_eq!(nav.prev_dwjz, Some(3.0990));
        assert_eq!(nav.prev_jzzzl, Some(-0.51));
        // tolerant: slash dates, numeric nav, dup date, bad rows skipped
        let odd = serde_json::json!({"data":{"items":[
            {"date":"2026/12/25","value":3.1180},
            {"date":"2026-12-25","nav":"9.9"},
            {"date":"bad","nav":"1.0"},
            {"date":"2026-12-24","nav":""}]},"result_code":0});
        let items = parse_danjuan_nav_items(&odd);
        assert_eq!(items, vec![("2026-12-25".to_string(), 3.1180)]);
        assert!(parse_danjuan_nav_items(&serde_json::json!({})).is_empty());
    }
    #[test]
    fn xueqiu_seed_and_quote_mock() {
        assert_eq!(xueqiu_symbol("sh600519").as_deref(), Some("SH600519"));
        assert_eq!(xueqiu_symbol("hk00700").as_deref(), Some("HK00700"));
        assert_eq!(xueqiu_symbol("gb_aapl").as_deref(), Some("AAPL"));
        assert_eq!(xueqiu_symbol("176.7974"), None);
        // WAF-only cookie does not count as seeded
        assert_eq!(cookie_header_from_set_cookies(&[
            ("set-cookie".into(), "acw_tc=aaa; Path=/".into())]), None);
        assert_eq!(cookie_header_from_set_cookies(&[
            ("set-cookie".into(), "acw_tc=aaa; Path=/".into()),
            ("set-cookie".into(), "xq_a_token=bbb; Path=/; HttpOnly".into())])
            .as_deref(), Some("acw_tc=aaa; xq_a_token=bbb"));
        assert!(xueqiu_auth_failed(&serde_json::json!(
            {"error_code":"400016"})));
        assert!(!xueqiu_auth_failed(&serde_json::json!({"error_code":0})));
        // full fetcher over fixture transport (no real xueqiu traffic)
        let mut fx = crate::upstream::FixtureTransport::new(vec![
            ("quote.json".into(), 200, br#"{"data":{"quote":{"symbol":"SH600519","current":1523.05,"last_close":1531.0,"percent":-0.52,"timestamp":1766976600000}},"error_code":0}"#.to_vec()),
            ("xueqiu.com/".into(), 200, b"<html>seed</html>".to_vec()),
        ]);
        fx.header_routes = vec![("xueqiu.com/".into(), vec![
            ("set-cookie".into(), "xq_a_token=testtoken; Path=/".into())])];
        let client = UpstreamClient::new(Box::new(fx));
        let q = fetch_quote_xueqiu(&client, "sh600519", 1766976600).unwrap();
        assert_eq!(q.current, Some(1523.05));
        assert_eq!(q.prev_close, Some(1531.0));
        assert_eq!(q.change_pct, Some(-0.52));
    }
    #[test]
    fn bk_and_trends_parse() {
        let today = parse_bk_today(
            r#"quotebridge_v6_line_bk_881121={"bk_881121":{"1":"20261224","11":"110.0","name":"半导体"}}"#,
            "881121").unwrap();
        let last = parse_bk_last(
            r#"x={"data":"20261222,1,1,1,100,1,1;20261223,1,1,1,102,1,1"}"#);
        let payload = bk_index_payload(Some(today), &last, "20261224").unwrap();
        assert!(payload.is_today);
        assert_eq!(payload.change_pct, Some(7.84));
        let data = serde_json::json!({"data":{"sh600519":{
            "data":{"date":"20261224","data":["0930 101.0 1 1","0931 102.0 1 1"]},
            "qt":{"sh600519":["x","x","x","x","100.0"]}}}});
        match parse_tencent_trends(&data, "sh600519", "2026-12-24", 0) {
            TrendsFetch::Payload(tr) => {
                assert_eq!(tr.pre_close, Some(100.0));
                assert_eq!(tr.points.len(), 2);
            }
            _ => panic!("expected payload"),
        }
        // stale session date -> None; 1 point A-share -> Short
        let stale = serde_json::json!({"data":{"sh600519":{
            "data":{"date":"20261223","data":["0930 101.0 1 1","0931 102.0 1 1"]},
            "qt":{"sh600519":[]}}}});
        assert!(matches!(parse_tencent_trends(&stale, "sh600519", "2026-12-24", 0),
            TrendsFetch::None));
    }
}

pub fn fetch_bk_daily_changes(client: &UpstreamClient, bk: &str, now: i64)
    -> std::collections::HashMap<String, f64> {
    let rows = client.get(
        &format!("https://d.10jqka.com.cn/v6/line/bk_{bk}/01/last.js"),
        Some("https://q.10jqka.com.cn/"), 10.0, &[], now as f64)
        .ok().map(|r| parse_bk_last(&r.text())).unwrap_or_default();
    let mut out = std::collections::HashMap::new();
    for w in rows.windows(2) {
        if w[0].1 != 0.0 && w[1].0.len() == 8 {
            out.insert(format!("{}-{}-{}", &w[1].0[0..4], &w[1].0[4..6],
                &w[1].0[6..8]), (w[1].1 / w[0].1 - 1.0) * 100.0);
        }
    }
    out
}
