//! Fetch fallbacks (phase 3 block 4): Fuyao holdings/position/industry,
//! QDII overseas-archive holdings, MRF ISIN/Yahoo NAV. Order and
//! budgets mirror app.py exactly; every call goes through
//! upstream::UpstreamClient (registry budget/breaker accounting:
//! fuyao_* shared gate 120/min, overseas_holdings 30/min,
//! em_jbgk/cifm_isin/yahoo_* for MRF). Disabled upstream = no calls.
use crate::bond::Holding;
use crate::fetchers::{fuyao_enabled, fuyao_get, short_industry,
                      HoldingsPayload, Nav};
use crate::quotes::fnum;
use crate::timeutil::*;
use crate::upstream::UpstreamClient;
use serde_json::Value;
use std::collections::HashMap;
use std::sync::Mutex;

// ---------------- Fuyao holdings / position / industry ----------------
pub fn fuyao_holding_code(item: &Value) -> Option<String> {
    let mut ticker = item.get("ticker").and_then(|v| v.as_str())
        .unwrap_or("").trim().to_string();
    let thscode = item.get("thscode").and_then(|v| v.as_str())
        .unwrap_or("").trim().to_string();
    if ticker.is_empty() {
        if let Some((head, _)) = thscode.split_once('.') {
            ticker = head.to_string();
        }
    }
    if ticker.is_empty() { return None; }
    let suffix = thscode.rsplit('.').next().unwrap_or("")
        .to_ascii_uppercase();
    if suffix == "HK" && ticker.bytes().all(|b| b.is_ascii_digit()) {
        return Some(format!("{ticker:0>5}"));
    }
    if ticker.bytes().all(|b| b.is_ascii_alphabetic()) {
        return Some(ticker.to_ascii_uppercase());
    }
    Some(ticker)
}
fn fuyao_date(v: Option<&Value>) -> Option<String> {
    fnum(v).map(|ms| cn((ms / 1000.0) as i64).date.iso())
}
/// _fuyao_holdings_raw parse: (payload, stock_ratio_pct).
pub fn parse_fuyao_holdings(node: &Value)
    -> (HoldingsPayload, Option<f64>) {
    let mut items: Vec<Value> = node.get("item")
        .and_then(|v| v.as_array()).cloned().unwrap_or_default()
        .into_iter().filter(|v| v.is_object()).collect();
    items.sort_by(|a, b| {
        let ka = fnum(a.get("investment_rank")).unwrap_or(999.0);
        let kb = fnum(b.get("investment_rank")).unwrap_or(999.0);
        ka.partial_cmp(&kb).unwrap_or(std::cmp::Ordering::Equal)
    });
    let mut holdings = Vec::new();
    for it in &items {
        let Some(hcode) = fuyao_holding_code(it) else { continue };
        let Some(weight) = fnum(it.get("hold_ratio")) else { continue };
        holdings.push(Holding::new(&hcode,
            it.get("stock_name").and_then(|v| v.as_str())
                .unwrap_or("").trim(), weight));
    }
    holdings.truncate(10);
    let report_date = items.first()
        .and_then(|it| fuyao_date(it.get("end_date_ms")));
    let report_label = report_date.as_ref().and_then(|d| {
        let y: i64 = d.get(..4)?.parse().ok()?;
        let m: i64 = d.get(5..7)?.parse().ok()?;
        Some(format!("{y}年{}季度", (m - 1) / 3 + 1))
    });
    let ratio = match node.get("stock_ratio_pct") {
        Some(v) if v.is_number() => v.as_f64(),
        _ => None,
    };
    (HoldingsPayload { holdings, report_label, report_date,
                       source: Some("fuyao".into()), stale: false },
     ratio)
}
pub fn fetch_fuyao_holdings_raw(client: &UpstreamClient, code: &str,
                                now: i64)
    -> Option<(HoldingsPayload, Option<f64>)> {
    if !fuyao_enabled() { return None; }
    let node = fuyao_get(client,
        &format!("/api/fund/portfolio/holdings?thscode={code}.OF"), now)?;
    Some(parse_fuyao_holdings(&node))
}
/// fetch_stock_position_fuyao: holdings stock_ratio_pct first, then
/// asset-allocation first numeric stock_ratio_pct.
pub fn parse_fuyao_asset_position(node: &Value) -> Option<f64> {
    for it in node.get("item").and_then(|v| v.as_array())
        .cloned().unwrap_or_default() {
        if let Some(v) = it.get("stock_ratio_pct")
            .filter(|v| v.is_number()).and_then(|v| v.as_f64()) {
            return Some(v);
        }
    }
    None
}
pub fn fetch_stock_position_fuyao(client: &UpstreamClient, code: &str,
                                  now: i64) -> Option<f64> {
    if let Some((_, ratio)) = fetch_fuyao_holdings_raw(client, code, now) {
        if ratio.is_some() { return ratio; }
    }
    if !fuyao_enabled() { return None; }
    let node = fuyao_get(client, &format!(
        "/api/fund/portfolio/asset-allocation?thscode={code}.OF"), now)?;
    parse_fuyao_asset_position(&node)
}
/// fetch_industry_allocation_fuyao parse: newest period, largest ratio.
pub fn parse_fuyao_industry(node: &Value) -> Option<Value> {
    let mut by_period: HashMap<String, Vec<(f64, String)>> =
        HashMap::new();
    for it in node.get("item").and_then(|v| v.as_array())
        .cloned().unwrap_or_default() {
        let Some(ratio) = fnum(it.get("ratio_pct")) else { continue };
        let name = it.get("industry_name").and_then(|v| v.as_str())
            .unwrap_or("").trim().to_string();
        let period = it.get("report_period").and_then(|v| v.as_str())
            .unwrap_or("").to_string();
        if !name.is_empty() && ratio > 0.0 {
            by_period.entry(period).or_default().push((ratio, name));
        }
    }
    let mut periods: Vec<String> = by_period.keys().cloned().collect();
    periods.sort_by(|a, b| b.cmp(a));
    let period = periods.first()?;
    let (ratio, name) = by_period[period].iter()
        .max_by(|a, b| a.0.partial_cmp(&b.0)
            .unwrap_or(std::cmp::Ordering::Equal))?;
    Some(serde_json::json!({"name": short_industry(name),
        "share_pct": py_round(*ratio, 1), "change_pct": Value::Null}))
}
static FUYAO_IND_CACHE: Mutex<Option<HashMap<String, (i64, Option<Value>)>>>
    = Mutex::new(None);
/// Cached like Python _fuyao_ind_cache: success 86400s, failure 600s.
pub fn fetch_industry_allocation_fuyao(client: &UpstreamClient,
                                       code: &str, now: i64)
    -> Option<Value> {
    {
        let cache = FUYAO_IND_CACHE.lock().unwrap();
        if let Some((ts, sector)) = cache.as_ref()
            .and_then(|m| m.get(code)) {
            let ttl = if sector.is_some() { 86400 } else { 600 };
            if now - ts < ttl { return sector.clone(); }
        }
    }
    let sector = if fuyao_enabled() {
        fuyao_get(client, &format!(
            "/api/fund/portfolio/industry-allocation?thscode={code}.OF"),
            now).and_then(|node| parse_fuyao_industry(&node))
    } else { None };
    FUYAO_IND_CACHE.lock().unwrap()
        .get_or_insert_with(HashMap::new)
        .insert(code.to_string(), (now, sector.clone()));
    sector
}

// ---------------- QDII overseas-archive holdings ----------------
pub const OVERSEAS_HKFCODE_SEED: &[(&str, &str)] = &[
    ("968061", "1002075741"), ("968062", "1002075741"),
    ("968063", "1002075741")];
pub const OVERSEAS_STOCK_SEED: &[(&str, &str, &str)] = &[
    ("taiwan semiconductor manufacturing", "2330", "TW"),
    ("samsung electronics", "005930", "KR"),
    ("sk hynix", "000660", "KR"),
    ("nintendo", "7974", "JP"),
    ("kioxia holdings", "285A", "JP"),
    ("tencent holdings", "00700", "HK"),
    ("zhongji innolight", "300308", "A"),
    ("shengyi technology", "600183", "A"),
    ("netease", "09999", "HK"),
    ("recruit holdings", "6098", "JP")];
pub const OVERSEAS_MAX_REPORT_AGE_DAYS: i64 = 180;
pub const OVERSEAS_CHECK_TTL: i64 = 86400;
pub const OVERSEAS_PAGESIZE: i64 = 5;

#[derive(Clone, Debug, Default)]
pub struct OverseasRow {
    pub name: String, pub weight: f64, pub region: String,
    // Python row shape; page report_date is the one judged
    #[allow(dead_code)] pub report_date: Option<String>,
}
#[derive(Clone, Debug, Default)]
pub struct OverseasPage {
    pub holdings: Vec<OverseasRow>, pub report_date: Option<String>,
    pub page_count: i64, #[allow(dead_code)] pub total_count: i64,
}
pub fn parse_overseas_jsonp(text: &str) -> Option<Value> {
    let t = text.trim().trim_end_matches(';').trim();
    let open = t.find('(')?;
    let name = &t[..open];
    if name.is_empty() || !name.chars().next()
        .map(|c| c.is_ascii_alphabetic() || c == '_' || c == '$')
        .unwrap_or(false)
        || !name.chars().all(|c| c.is_ascii_alphanumeric()
                             || c == '_' || c == '$') {
        return None;
    }
    let close = t.rfind(')')?;
    if close <= open { return None; }
    serde_json::from_str(&t[open + 1..close]).ok()
}
/// parse_overseas_holdings: None = unusable (bad JSONP / Code != "1");
/// empty Data is a valid empty page.
pub fn parse_overseas_holdings(text: &str) -> Option<OverseasPage> {
    let data = parse_overseas_jsonp(text)?;
    if !data.is_object()
        || data.get("Code").and_then(|v| v.as_str()) != Some("1") {
        return None;
    }
    let mut holdings = Vec::new();
    for r in data.get("Data").and_then(|v| v.as_array())
        .cloned().unwrap_or_default() {
        let Some(w) = fnum(r.get("PCTNV")) else { continue };
        let name = r.get("ITEMNAME").and_then(|v| v.as_str())
            .unwrap_or("").trim().to_string();
        if name.is_empty() || w <= 0.0 { continue; }
        holdings.push(OverseasRow {
            name, weight: w,
            region: r.get("IREGION").and_then(|v| v.as_str())
                .unwrap_or("").trim().to_string(),
            report_date: r.get("ENDDATE").and_then(|v| v.as_str())
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty()) });
    }
    let page_count = fnum(data.get("PageCount"))
        .map(|v| v as i64).unwrap_or(1).max(1);
    let total_count = fnum(data.get("TotalCount"))
        .map(|v| v as i64).unwrap_or(holdings.len() as i64);
    Some(OverseasPage { holdings,
        report_date: data.get("Date").and_then(|v| v.as_str())
            .map(|s| s.trim().to_string()).filter(|s| !s.is_empty()),
        page_count, total_count })
}
pub fn overseas_quarter_label(report_date: Option<&str>)
    -> Option<String> {
    let d = Date::parse(report_date?)?;
    Some(format!("{}年{}季度", d.y, (d.m - 1) / 3 + 1))
}
/// _overseas_quarter_ends: most recent n quarter-ends whose disclosure
/// would exist (on the quarter-end day itself, previous quarter).
pub fn overseas_quarter_ends(today: Date, n: usize) -> Vec<String> {
    let (mut yy, mut mm) = match today.m {
        1..=3 => (today.y - 1, 12),
        4..=6 => (today.y, 3),
        7..=9 => (today.y, 6),
        _ => (today.y, 9),
    };
    let mut ends = Vec::new();
    for _ in 0..n {
        let last = match mm { 3 => 31, 6 => 30, 9 => 30, _ => 31 };
        ends.push(format!("{yy:04}-{mm:02}-{last:02}"));
        mm -= 3;
        if mm <= 0 { mm += 12; yy -= 1; }
    }
    ends
}
pub fn overseas_name_key(name: &str) -> String {
    name.split_whitespace().collect::<Vec<_>>().join(" ")
        .to_lowercase()
}
pub fn overseas_seed_lookup(name_en: &str)
    -> Option<(String, String)> {
    let key = overseas_name_key(name_en);
    OVERSEAS_STOCK_SEED.iter().find(|(k, _, _)| *k == key)
        .map(|(_, c, m)| (c.to_string(), m.to_string()))
}
/// _overseas_map_holding; lookup does DB row first, then seed
/// (mirroring _overseas_lookup_map). Unmapped: empty code, region
/// market only for JP/KR/TW, weight kept for the quality gate.
pub fn overseas_map_holding(
    row: &OverseasRow,
    lookup: &dyn Fn(&str) -> Option<(String, String)>) -> Holding {
    let (code, market) = match lookup(&row.name) {
        Some((c, m)) => (c, Some(m)),
        None => (String::new(), match row.region.trim() {
            "日本" => Some("JP".to_string()),
            "韩国" => Some("KR".to_string()),
            "中国台湾" => Some("TW".to_string()),
            _ => None,
        }),
    };
    let mut h = Holding::new(&code, &row.name, row.weight);
    h.market = market;
    h.extra.insert("region".into(),
                   Value::String(row.region.clone()));
    h
}

pub enum OverseasPageResult {
    Page(OverseasPage), Limited, Error, ParseFail,
}
/// _overseas_holdings_page: 429/403/circuit-open -> Limited.
pub fn fetch_overseas_page(client: &UpstreamClient, hkfcode: &str,
                           date_str: &str, pageindex: i64, now: i64)
    -> OverseasPageResult {
    let url = format!(
        "https://overseas.1234567.com.cn/overseasapi/OpenApiHander.ashx\
         ?api=HKFDApi&m=MethodJJZH&action=1&hkfcode={hkfcode}\
         &date={date_str}&pageindex={pageindex}\
         &pagesize={OVERSEAS_PAGESIZE}&callback=xxx");
    match client.get(&url, Some("https://overseas.1234567.com.cn/"),
                     15.0, &[], now as f64) {
        Ok(resp) => match parse_overseas_holdings(&resp.text()) {
            Some(p) => OverseasPageResult::Page(p),
            None => OverseasPageResult::ParseFail,
        },
        Err(e) if e == "HTTP 429" || e == "HTTP 403"
            || e.contains("circuit open") => OverseasPageResult::Limited,
        Err(_) => OverseasPageResult::Error,
    }
}

// ---------------- MRF ISIN / Yahoo NAV ----------------
pub const MRF_ISIN_SEED: &[(&str, &str)] = &[
    ("968061", "HK0000555752"), ("968062", "HK0000555760"),
    ("968063", "HK0000555778")];
pub const MRF_YAHOO_SEED: &[(&str, &str)] = &[
    ("968061", "0P0001IVWZ.HK"), ("968062", "0P0001IVX0.HK")];
pub const MRF_FAIL_TTL: i64 = 86400;
pub fn is_mrf_code(code: &str) -> bool {
    code.starts_with("968") || code.starts_with("969")
}
/// _ISIN_RE HK\d{10} first match.
pub fn find_isin(text: &str) -> Option<String> {
    let b = text.as_bytes();
    if b.len() < 12 { return None; }
    for i in 0..=b.len() - 12 {
        if &b[i..i + 2] == b"HK"
            && b[i + 2..i + 12].iter().all(|c| c.is_ascii_digit()) {
            return Some(text[i..i + 12].to_string());
        }
    }
    None
}
/// _fetch_mrf_isin: EM F10 jbgk, then cifm page (budget: em_jbgk
/// 30/min, cifm_isin 12/min via registry classify).
pub fn fetch_mrf_isin(client: &UpstreamClient, code: &str, now: i64)
    -> Option<String> {
    for (url, referer) in [
        (format!("https://fundf10.eastmoney.com/jbgk_{code}.html"),
         Some("https://fundf10.eastmoney.com/")),
        (format!("https://www.cifm.com/fund/{code}/"), None),
    ] {
        if let Ok(resp) = client.get(&url, referer, 10.0, &[],
                                     now as f64) {
            if let Some(isin) = find_isin(&resp.text()) {
                return Some(isin);
            }
        }
    }
    None
}
pub fn parse_yahoo_search(data: &Value, require_hk: bool)
    -> Option<String> {
    for x in data.get("quotes").and_then(|v| v.as_array())
        .cloned().unwrap_or_default() {
        let sym = x.get("symbol").and_then(|v| v.as_str())
            .unwrap_or("");
        if x.get("quoteType").and_then(|v| v.as_str())
                == Some("MUTUALFUND")
            && (sym.ends_with(".HK") || !require_hk)
            && !sym.is_empty() {
            return Some(sym.to_string());
        }
    }
    None
}
/// _yahoo_search_symbol (yahoo_nav budget via classify).
pub fn yahoo_search_symbol(client: &UpstreamClient, query: &str,
                           require_hk: bool, now: i64)
    -> Option<String> {
    if query.is_empty() { return None; }
    let url = format!(
        "https://query2.finance.yahoo.com/v1/finance/search?q={}\
         &quotesCount=10", crate::fetchers::url_encode(query));
    let resp = client.get(&url, None, 15.0, &[], now as f64).ok()?;
    parse_yahoo_search(&resp.json()?, require_hk)
}
/// _fetch_mrf_nav_yahoo parse: daily closes, CN dates, py rounding.
pub fn parse_yahoo_mrf_nav(data: &Value) -> Option<Nav> {
    let result = data.get("chart")?.get("result")?
        .as_array()?.first()?.clone();
    let closes = result.get("indicators")?.get("quote")?
        .as_array()?.first()?.get("close")?.as_array()?.clone();
    let stamps = result.get("timestamp")?.as_array()?.clone();
    let mut pts: Vec<(String, f64)> = Vec::new();
    for (t, c) in stamps.iter().zip(closes.iter()) {
        if let (Some(ts), Some(close)) = (fnum(Some(t)), fnum(Some(c))) {
            pts.push((cn(ts as i64).date.iso(), close));
        }
    }
    if pts.len() < 2 { return None; }
    let (prev_date, prev_close) = pts[pts.len() - 2].clone();
    let (nav_date, close) = pts[pts.len() - 1].clone();
    let prev_jzzzl = if pts.len() >= 3 && pts[pts.len() - 3].1 != 0.0 {
        Some(py_round((prev_close - pts[pts.len() - 3].1)
                      / pts[pts.len() - 3].1 * 100.0, 2))
    } else { None };
    Some(Nav {
        nav_date: Some(nav_date), dwjz: Some(py_round(close, 4)),
        jzzzl: Some(if prev_close != 0.0 {
            py_round((close - prev_close) / prev_close * 100.0, 2)
        } else { 0.0 }),
        prev_nav_date: Some(prev_date),
        prev_dwjz: Some(py_round(prev_close, 4)),
        prev_jzzzl, stale: false,
    })
}
pub fn fetch_mrf_nav_yahoo_symbol(client: &UpstreamClient,
                                  symbol: &str, now: i64)
    -> Option<Nav> {
    let url = format!(
        "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}\
         ?range=1mo&interval=1d");
    let resp = client.get(&url, None, 15.0, &[], now as f64).ok()?;
    parse_yahoo_mrf_nav(&resp.json()?)
}
/// fetch_nav_fuyao as standalone (MRF second source; same parse as
/// fetch_nav_upstream's fuyao leg).
pub fn fetch_nav_fuyao(client: &UpstreamClient, code: &str, now: i64)
    -> Option<Nav> {
    if !fuyao_enabled() { return None; }
    let node = fuyao_get(client, &format!(
        "/api/fund/performance/nav?thscode={code}.OF&range=month\
         &nav_type=unit"), now)?;
    let mut items: Vec<Value> = node.get("item")
        .and_then(|v| v.as_array()).cloned().unwrap_or_default()
        .into_iter()
        .filter(|it| it.get("unit_nav")
            .map(|v| !v.is_null()).unwrap_or(false)).collect();
    items.sort_by(|a, b| fnum(a.get("nav_date")).unwrap_or(0.0)
        .partial_cmp(&fnum(b.get("nav_date")).unwrap_or(0.0))
        .unwrap_or(std::cmp::Ordering::Equal));
    let last = items.last()?;
    let prev = if items.len() > 1 { items.get(items.len() - 2) }
               else { None };
    let prev2 = if items.len() > 2 { items.get(items.len() - 3) }
                else { None };
    let dwjz = fnum(last.get("unit_nav"))?;
    let prev_dwjz = prev.and_then(|p| fnum(p.get("unit_nav")));
    let prev2_dwjz = prev2.and_then(|p| fnum(p.get("unit_nav")));
    let chg = |cur: Option<f64>, base: Option<f64>| match (cur, base) {
        (Some(c), Some(b)) if c != 0.0 && b != 0.0 =>
            py_round((c / b - 1.0) * 100.0, 2),
        _ => 0.0,
    };
    Some(Nav {
        nav_date: fuyao_date(last.get("nav_date")), dwjz: Some(dwjz),
        jzzzl: Some(chg(Some(dwjz), prev_dwjz)),
        prev_nav_date: prev.and_then(|p| fuyao_date(p.get("nav_date"))),
        prev_dwjz,
        prev_jzzzl: prev.map(|_| chg(prev_dwjz, prev2_dwjz)),
        stale: false,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn fuyao_holdings_parse() {
        // end_date_ms 2026-09-30 CN, ranks out of order, HK/US/A codes
        let node = json!({"stock_ratio_pct": 88.5, "item": [
            {"ticker": "700", "thscode": "700.HK", "stock_name": "腾讯",
             "hold_ratio": 5.0, "investment_rank": 2,
             "end_date_ms": 1790736000000i64},
            {"ticker": "NVDA", "thscode": "NVDA.US",
             "stock_name": "英伟达", "hold_ratio": 8.0,
             "investment_rank": 1, "end_date_ms": 1790736000000i64},
            {"ticker": "", "thscode": "600519.SH",
             "stock_name": "茅台", "hold_ratio": 3.0,
             "investment_rank": 3, "end_date_ms": 1790736000000i64},
            {"ticker": "BAD", "hold_ratio": "x",
             "investment_rank": 4}]});
        let (p, ratio) = parse_fuyao_holdings(&node);
        assert_eq!(ratio, Some(88.5));
        assert_eq!(p.source.as_deref(), Some("fuyao"));
        assert_eq!(p.holdings.len(), 3);
        assert_eq!(p.holdings[0].code, "NVDA");
        assert_eq!(p.holdings[1].code, "00700");
        assert_eq!(p.holdings[2].code, "600519");
        assert_eq!(p.report_date.as_deref(), Some("2026-09-30"));
        assert_eq!(p.report_label.as_deref(), Some("2026年3季度"));
        assert_eq!(parse_fuyao_asset_position(&json!({"item": [
            {"stock_ratio_pct": "x"}, {"stock_ratio_pct": 42.0}]})),
            Some(42.0));
    }
    #[test]
    fn fuyao_industry_newest_period_largest() {
        let node = json!({"item": [
            {"industry_name": "银行", "ratio_pct": 30.0,
             "report_period": "2026Q2"},
            {"industry_name": "医药制造业", "ratio_pct": 12.34,
             "report_period": "2026Q3"},
            {"industry_name": "食品", "ratio_pct": 20.0,
             "report_period": "2026Q3"},
            {"industry_name": "零", "ratio_pct": 0.0,
             "report_period": "2026Q4"}]});
        let sec = parse_fuyao_industry(&node).unwrap();
        assert_eq!(sec["name"], "食品");
        assert_eq!(sec["share_pct"], 20.0);
        assert!(sec["change_pct"].is_null());
    }
    #[test]
    fn overseas_parse_quarter_map() {
        let text = r#"xxx({"Code":"1","Date":"2026-09-30",
            "PageCount":2,"TotalCount":7,"Data":[
            {"ITEMNAME":"Samsung Electronics","IREGION":"韩国",
             "PCTNV":"9.5","ENDDATE":"2026-09-30"},
            {"ITEMNAME":"Unknown Co","IREGION":"日本",
             "PCTNV":2.0,"ENDDATE":"2026-09-30"},
            {"ITEMNAME":"","PCTNV":1.0},
            {"ITEMNAME":"Zero","PCTNV":0}]})"#;
        let page = parse_overseas_holdings(text).unwrap();
        assert_eq!(page.holdings.len(), 2);
        assert_eq!(page.page_count, 2);
        assert_eq!(page.report_date.as_deref(), Some("2026-09-30"));
        assert!(parse_overseas_holdings(
            r#"xxx({"Code":"0","Data":[]})"#).is_none());
        assert_eq!(parse_overseas_holdings(
            r#"xxx({"Code":"1","Data":[]})"#).unwrap()
            .holdings.len(), 0);
        // on quarter-end day, latest candidate is previous quarter
        assert_eq!(overseas_quarter_ends(
            Date { y: 2026, m: 9, d: 30 }, 2),
            vec!["2026-06-30", "2026-03-31"]);
        assert_eq!(overseas_quarter_ends(
            Date { y: 2026, m: 12, d: 24 }, 2),
            vec!["2026-09-30", "2026-06-30"]);
        let h = overseas_map_holding(&page.holdings[0],
            &|n| overseas_seed_lookup(n));
        assert_eq!(h.code, "005930");
        assert_eq!(h.market.as_deref(), Some("KR"));
        assert_eq!(h.extra["region"], "韩国");
        let h2 = overseas_map_holding(&page.holdings[1],
            &|n| overseas_seed_lookup(n));
        assert_eq!(h2.code, "");
        assert_eq!(h2.market.as_deref(), Some("JP"));
        assert_eq!(overseas_quarter_label(Some("2026-09-30"))
            .as_deref(), Some("2026年3季度"));
    }
    #[test]
    fn mrf_isin_search_nav() {
        assert_eq!(find_isin("x HK0000555752 y").as_deref(),
                   Some("HK0000555752"));
        assert_eq!(find_isin("HK123"), None);
        assert!(is_mrf_code("968061") && is_mrf_code("969001"));
        assert!(!is_mrf_code("024481"));
        let data = json!({"quotes": [
            {"symbol": "ABC", "quoteType": "EQUITY"},
            {"symbol": "0P0001IVX1", "quoteType": "MUTUALFUND"},
            {"symbol": "0P0001IVWZ.HK", "quoteType": "MUTUALFUND"}]});
        assert_eq!(parse_yahoo_search(&data, false).as_deref(),
                   Some("0P0001IVX1"));
        assert_eq!(parse_yahoo_search(&data, true).as_deref(),
                   Some("0P0001IVWZ.HK"));
        // closes 10 -> 11 -> 12.1 on CN dates
        let chart = json!({"chart": {"result": [{
            "timestamp": [1790630400i64, 1790716800, 1790803200],
            "indicators": {"quote": [{"close": [10.0, 11.0, 12.1]}]}
        }]}});
        let nav = parse_yahoo_mrf_nav(&chart).unwrap();
        assert_eq!(nav.dwjz, Some(12.1));
        assert_eq!(nav.jzzzl, Some(10.0));
        assert_eq!(nav.prev_jzzzl, Some(10.0));
        assert!(nav.nav_date > nav.prev_nav_date);
    }
}
