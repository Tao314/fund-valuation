//! Realtime quotes: port of app.py to_sina_symbol / us_quote_with_ext /
//! _refresh_quotes legs (Sina batch rt_hk, plain-hk retry, fuyao snapshot
//! A fallback, Yahoo HK/US, EM ulist JP/KR, TWSE TW, Yahoo JP/KR) and
//! holding_quote_symbol / secid candidates. Parsers are pure; refresh
//! goes through upstream::UpstreamClient (disabled in shadow = no calls).
use crate::bond::Holding;
use crate::timeutil::*;
use crate::upstream::UpstreamClient;
use serde_json::Value;
use std::collections::HashMap;

#[derive(Clone, Debug, Default)]
pub struct Quote {
    pub name: Option<String>, pub prev_close: Option<f64>,
    pub current: Option<f64>, pub change_pct: Option<f64>,
    pub current_ext: Option<f64>, pub change_pct_ext: Option<f64>,
    pub quote_time: Option<String>,
}
impl Quote {
    pub fn simple(change_pct: f64, quote_time: Option<&str>) -> Self {
        Quote { change_pct: Some(change_pct),
                quote_time: quote_time.map(|s| s.to_string()), ..Default::default() }
    }
}

pub fn is_digits(s: &str, n: usize) -> bool {
    s.len() == n && s.bytes().all(|b| b.is_ascii_digit())
}
pub fn to_sina_symbol(code: &str) -> Option<String> {
    let code = code.trim();
    if is_digits(code, 6) {
        // SH: 6/9, 5xxxxx ETF/LOF, 11xxxx convertibles; SZ: 0/3, 15/16, 12xxxx
        let sh = code.starts_with(['6', '9']) || code.starts_with('5')
            || code.starts_with("11");
        return Some(format!("{}{}", if sh { "sh" } else { "sz" }, code));
    }
    if is_digits(code, 5) { return Some(format!("hk{code}")); }
    if !code.is_empty() && code.chars().next().unwrap().is_ascii_alphabetic()
        && code.chars().all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-') {
        return Some(format!("gb_{}", code.to_ascii_lowercase()));
    }
    None
}
pub fn sina_request_symbol(sym: &str) -> String {
    if sym.starts_with("hk") && is_digits(&sym[2..], 5) {
        format!("rt_{sym}")
    } else { sym.to_string() }
}
pub fn market_of_holding(code: &str) -> &'static str {
    let c = code.trim().to_ascii_uppercase();
    if is_digits(&c, 6) { return "A"; }
    if is_digits(&c, 7) { return "债券"; }
    if is_digits(&c, 5) { return "HK"; }
    if c.len() == 12 && c[..2].bytes().all(|b| b.is_ascii_alphabetic())
        && c.bytes().last().map(|b| b.is_ascii_digit()).unwrap_or(false)
        && c.bytes().all(|b| b.is_ascii_alphanumeric()) {
        return match &c[..2] {
            "JP" => "JP", "TW" => "TW", "KR" => "KR",
            "HK" => "HK", "US" => "US", "CN" => "A", _ => "OTHER",
        };
    }
    if !c.is_empty() && c.chars().next().unwrap().is_ascii_alphabetic()
        && c.chars().all(|ch| ch.is_ascii_alphabetic() || ch == '.' || ch == '-') {
        return "US";
    }
    "OTHER"
}
pub fn direct_em_secid(code: &str, market: Option<&str>) -> Option<String> {
    let prefix = match market.unwrap_or("").to_ascii_uppercase().as_str() {
        "JP" => "176", "KR" => "177", "TW" => "178", _ => return None,
    };
    let c = code.trim().to_ascii_uppercase();
    let ok = (c.len() == 4 && c[..3].bytes().all(|b| b.is_ascii_digit())
            && c[3..].bytes().all(|b| b.is_ascii_alphanumeric()))
        || (c.len() == 5 && c[..4].bytes().all(|b| b.is_ascii_digit())
            && c[4..].bytes().all(|b| b.is_ascii_alphabetic()))
        || is_digits(&c, 6);
    // Python regex: [0-9]{4}[A-Z]? | [0-9]{3}[A-Z] | [0-9]{6}
    let ok = ok && !(c.len() == 4 && is_digits(&c, 4) == false
        && !c[3..].bytes().all(|b| b.is_ascii_alphabetic()));
    if ok { Some(format!("{prefix}.{c}")) } else { None }
}
pub fn overseas_quote_symbol(code: &str, market: Option<&str>) -> Option<String> {
    match market.unwrap_or("").to_ascii_uppercase().as_str() {
        "JP" | "KR" | "TW" => direct_em_secid(code, market),
        "HK" | "A" | "US" => to_sina_symbol(code),
        _ => None,
    }
}
fn is_isin(c: &str) -> bool {
    c.len() == 12 && c[..2].bytes().all(|b| b.is_ascii_alphabetic())
        && c.bytes().all(|b| b.is_ascii_alphanumeric())
        && c.bytes().last().map(|b| b.is_ascii_digit()).unwrap_or(false)
}
pub fn em_want_types(code: &str, market_map: Option<&HashMap<String, Option<String>>>)
    -> Option<Vec<&'static str>> {
    let c = code.trim().to_ascii_uppercase();
    if is_isin(&c) {
        return match &c[..2] {
            "JP" => Some(vec!["日股"]), "KR" => Some(vec!["韩股"]),
            "TW" => Some(vec!["台股"]), _ => None,
        };
    }
    if (c.len() == 4 && is_digits(&c, 4))
        || (c.len() == 5 && is_digits(&c[..4], 4)
            && c[4..].bytes().all(|b| b.is_ascii_alphabetic())) {
        return Some(vec!["日股", "台股"]);
    }
    // bare foreign: 6-digit in map with None prefix (KR local)
    if is_digits(&c, 6) {
        if let Some(m) = market_map {
            if let Some(v) = m.get(&c) {
                if v.is_none() { return Some(vec!["韩股"]); }
            }
        }
    }
    None
}
/// holding_quote_symbol with em_secid resolution supplied by caller
/// (DB cache / suggest fetch live in fetchers; None = unresolved).
pub fn holding_quote_symbol(h: &Holding,
                            market_map: Option<&HashMap<String, Option<String>>>,
                            em_secid: Option<String>) -> Option<String> {
    if let Some(m) = h.market.as_deref().filter(|s| !s.trim().is_empty()) {
        return overseas_quote_symbol(&h.code, Some(m));
    }
    if em_want_types(&h.code, market_map).is_some() {
        return em_secid;
    }
    to_sina_symbol(&h.code)
}
pub fn secid_candidates(code: &str,
                        market_map: Option<&HashMap<String, Option<String>>>)
    -> Vec<String> {
    let c = code.trim().to_ascii_uppercase();
    if is_digits(&c, 6) {
        if c.starts_with(['6', '5']) || c.starts_with("11") {
            return vec![format!("1.{c}")];
        }
        if c.starts_with('9') {
            return if c.starts_with("92") {
                vec![format!("0.{c}"), format!("1.{c}")]
            } else { vec![format!("1.{c}")] };
        }
        return vec![format!("0.{c}")];
    }
    if is_digits(&c, 5) { return vec![format!("116.{c}")]; }
    if !c.is_empty() && c.chars().next().unwrap().is_ascii_alphabetic()
        && c.chars().all(|ch| ch.is_ascii_alphanumeric() || ch == '.' || ch == '-') {
        if let Some(pref) = market_map.and_then(|m| m.get(&c)).and_then(|v| v.as_deref()) {
            if ["105", "106", "107"].contains(&pref) {
                return vec![format!("{pref}.{c}")];
            }
        }
        return ["105", "106", "107"].iter().map(|p| format!("{p}.{c}")).collect();
    }
    Vec::new()
}
pub fn tencent_code(secid: &str) -> Option<String> {
    let (prefix, code) = secid.split_once('.')?;
    match prefix {
        "1" => Some(format!("sh{code}")),
        "0" => Some(format!("sz{code}")),
        "116" => Some(format!("hk{code}")),
        "105" | "106" | "107" => Some(format!("us{}", code.to_ascii_uppercase())),
        _ => None,
    }
}
pub fn yahoo_symbol(secid: &str) -> Option<String> {
    let (prefix, code) = secid.split_once('.')?;
    match prefix {
        "105" | "106" | "107" => Some(code.to_ascii_uppercase().replace('.', "-")),
        "116" => Some(format!("{}.HK", code.trim_start_matches('0').to_string()
            .chars().rev().collect::<String>().chars().rev().collect::<String>()
            .as_str().to_string())),
        "1" => Some(format!("{code}.SS")),
        "0" if code.starts_with(['0', '3'])
            || code.starts_with("12") || code.starts_with("15")
            || code.starts_with("16") => Some(format!("{code}.SZ")),
        _ => None,
    }.map(|s| {
        // HK zfill(4) after lstrip 0
        if prefix == "116" {
            let core = code.trim_start_matches('0');
            format!("{:0>4}.HK", core)
        } else { s }
    })
}
pub fn sina_to_secid(sym: &str) -> Option<String> {
    if sym.starts_with("hk") && is_digits(&sym[2..], 5) {
        return Some(format!("116.{}", &sym[2..]));
    }
    if sym.starts_with("gb_") && sym.len() > 3 {
        return Some(format!("105.{}", sym[3..].to_ascii_uppercase()));
    }
    None
}
pub fn index_quote_symbol(secid: Option<&str>) -> Option<String> {
    let (prefix, code) = secid?.split_once('.')?;
    if prefix == "1" && is_digits(code, 6) { return Some(format!("sh{code}")); }
    if prefix == "0" && is_digits(code, 6) { return Some(format!("sz{code}")); }
    None
}

// ---------------- Sina parsing ----------------
const MONTHS: &[&str] = &["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
pub fn parse_ext_timestamp(s: &str, now_et: DateTime) -> Option<DateTime> {
    // 'Nov 19 07:59PM EST'
    let parts: Vec<&str> = s.trim().split_whitespace().collect();
    if parts.len() < 3 { return None; }
    let month = MONTHS.iter().position(|m| *m == parts[0])? as u32 + 1;
    let day: u32 = parts[1].parse().ok()?;
    let t = parts[2];
    let (hm, ampm) = if let Some(x) = t.strip_suffix("AM") { (x, "AM") }
        else if let Some(x) = t.strip_suffix("PM") { (x, "PM") }
        else { return None };
    let (hh, mm) = hm.split_once(':')?;
    let hour = hh.parse::<u32>().ok()? % 12 + if ampm == "PM" { 12 } else { 0 };
    let minute: u32 = mm.parse().ok()?;
    let cand = Date { y: now_et.date.y, m: month, d: day };
    let diff = cand.days() - now_et.date.days();
    let date = if diff > 183 { Date { y: now_et.date.y - 1, ..cand } }
        else if -diff > 183 { Date { y: now_et.date.y + 1, ..cand } }
        else { cand };
    Some(DateTime { date, hour, min: minute, sec: 0 })
}
fn last_regular_close(now_et: DateTime) -> DateTime {
    let close_hour = if is_us_early_close(now_et.date) { 13 } else { 16 };
    let mut d = DateTime { date: now_et.date, hour: close_hour, min: 0, sec: 0 };
    if epoch_et(d) > epoch_et(now_et) { d.date = d.date.add(-1); }
    while d.date.weekday() >= 5 || is_us_holiday(d.date) { d.date = d.date.add(-1); }
    d.hour = if is_us_early_close(d.date) { 13 } else { 16 };
    d
}
pub fn us_quote_with_ext(fields: &[&str], now_et: DateTime) -> Option<Quote> {
    let mut cur: f64 = fields.get(1)?.parse().ok()?;
    let prev: f64 = fields.get(26).filter(|s| !s.is_empty())
        .and_then(|s| s.parse().ok()).unwrap_or(cur);
    let mut change_pct: f64 = fields.get(2).filter(|s| !s.is_empty())
        .and_then(|s| s.parse().ok()).unwrap_or(0.0);
    if cur <= 0.0 && prev > 0.0 { cur = prev; change_pct = 0.0; }
    if is_us_holiday(now_et.date) {
        change_pct = 0.0; cur = prev;
    } else if let Some(qt) = fields.get(3) {
        // Beijing timestamp read in ET must be >= ref day
        if let Some(qd) = Date::parse(qt.trim()) {
            let hms: Vec<&str> = qt.trim().split_whitespace().collect();
            let (hh, mm, ss) = if hms.len() > 1 {
                let p: Vec<&str> = hms[1].split(':').collect();
                (p.first().and_then(|s| s.parse().ok()).unwrap_or(0),
                 p.get(1).and_then(|s| s.parse().ok()).unwrap_or(0),
                 p.get(2).and_then(|s| s.parse().ok()).unwrap_or(0))
            } else { (0, 0, 0) };
            let epoch = epoch_at(DateTime { date: qd, hour: hh, min: mm, sec: ss }, 8);
            if et(epoch).date < us_quote_ref_day(now_et) {
                change_pct = 0.0; cur = prev;
            }
        }
    }
    let (mut current_ext, mut change_pct_ext) = (None, None);
    let sess = us_session(now_et);
    if sess != "trading" && !is_us_holiday(now_et.date) && fields.len() > 24
        && !fields[21].is_empty() {
        if let Ok(ext_price) = fields[21].parse::<f64>() {
            if let Some(ext_dt) = parse_ext_timestamp(fields[24], now_et) {
                if ext_price > 0.0 && prev > 0.0 {
                    let use_ext = if (sess == "pre" || sess == "post")
                        && ext_dt.date == now_et.date { true }
                    else if sess == "closed"
                        && epoch_et(ext_dt) >= epoch_et(last_regular_close(now_et))
                        && epoch_et(now_et) - epoch_et(ext_dt) <= 4 * 86400 { true }
                    else { false };
                    if use_ext {
                        current_ext = Some(ext_price);
                        change_pct_ext = Some((ext_price - prev) / prev * 100.0);
                    }
                }
            }
        }
    }
    Some(Quote {
        name: fields.first().map(|s| s.to_string()),
        prev_close: Some(prev), current: Some(cur),
        change_pct: Some(change_pct), current_ext, change_pct_ext,
        quote_time: fields.get(3).map(|s| s.to_string()),
    })
}
fn parse_hk_fields(fields: &[&str], now_cn: DateTime) -> Option<Quote> {
    let prev: f64 = fields.get(3)?.parse().ok()?;
    let mut cur: f64 = fields.get(6)?.parse().ok()?;
    if cur <= 0.0 && prev > 0.0 { cur = prev; }
    let mut chg = if prev != 0.0 { (cur - prev) / prev * 100.0 } else { 0.0 };
    if let Some(qd) = fields.get(17).and_then(|s| Date::parse(s)) {
        if qd < cn_quote_ref_day(now_cn) { chg = 0.0; cur = prev; }
    }
    Some(Quote {
        name: fields.get(1).map(|s| s.to_string()),
        prev_close: Some(prev), current: Some(cur), change_pct: Some(chg),
        quote_time: if fields.len() > 18 {
            Some(format!("{} {}", fields[17], fields[18]))
        } else { None },
        ..Default::default()
    })
}
fn parse_a_fields(fields: &[&str], now_cn: DateTime) -> Option<Quote> {
    let prev: f64 = fields.get(2)?.parse().ok()?;
    let mut cur: f64 = fields.get(3)?.parse().ok()?;
    if cur <= 0.0 && prev > 0.0 { cur = prev; }
    let mut chg = if prev != 0.0 { (cur - prev) / prev * 100.0 } else { 0.0 };
    if is_cn_holiday(now_cn.date) {
        chg = 0.0; cur = prev;
    } else if let Some(qd) = fields.get(30).and_then(|s| Date::parse(s)) {
        if qd < cn_quote_ref_day(now_cn) { chg = 0.0; cur = prev; }
    }
    Some(Quote {
        name: fields.first().map(|s| s.to_string()),
        prev_close: Some(prev), current: Some(cur), change_pct: Some(chg),
        quote_time: if fields.len() > 31 {
            Some(format!("{} {}", fields[30], fields[31]))
        } else { None },
        ..Default::default()
    })
}
/// Parse one Sina hq response body (GBK-decoded by caller via
/// Response::text_gbk, matching Python decode("gbk","replace")).
pub fn parse_sina_body(text: &str, now_cn: DateTime, now_et: DateTime)
    -> HashMap<String, Quote> {
    let mut out = HashMap::new();
    for line in text.lines() {
        let line = line.trim();
        let Some(rest) = line.strip_prefix("var hq_str_") else { continue };
        let Some((sym, rest)) = rest.split_once("=\"") else { continue };
        let Some(body) = rest.strip_suffix("\";") else { continue };
        let mut sym = sym.to_string();
        if let Some(s) = sym.strip_prefix("rt_hk") { sym = format!("hk{s}"); }
        let fields: Vec<&str> = body.split(',').collect();
        let q = if sym.starts_with("gb_") {
            us_quote_with_ext(&fields, now_et)
        } else if sym.starts_with("hk") {
            parse_hk_fields(&fields, now_cn)
        } else {
            parse_a_fields(&fields, now_cn)
        };
        if let Some(q) = q { out.insert(sym, q); }
    }
    out
}

// ---------------- other legs' parsers ----------------
pub fn fnum(v: Option<&Value>) -> Option<f64> {
    match v {
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::String(s)) => s.trim().parse().ok(),
        _ => None,
    }
}
pub fn parse_em_ulist(data: &Value, group: &[String], now_cn: DateTime, qtime: &str)
    -> HashMap<String, Quote> {
    let mut out = HashMap::new();
    let rows = data.get("data").and_then(|d| d.get("diff"))
        .and_then(|d| d.as_array()).cloned().unwrap_or_default();
    let want: HashMap<String, String> = group.iter()
        .filter_map(|s| s.split_once('.').map(|(_, c)| (c.to_string(), s.clone())))
        .collect();
    for r in &rows {
        let code = r.get("f12").map(|v| match v {
            Value::String(s) => s.clone(),
            other => other.to_string(),
        }).unwrap_or_default();
        let Some(secid) = want.get(&code) else { continue };
        let prefix = secid.split('.').next().unwrap_or("");
        let (mut cur, prev, mut chg) = (fnum(r.get("f2")), fnum(r.get("f18")), fnum(r.get("f3")));
        if let (Some(c), Some(p)) = (cur, prev) {
            if p != 0.0 && c <= 0.0 { cur = Some(p); chg = Some(0.0); }
        }
        if let (Some(c), Some(p)) = (cur, prev) {
            if c != 0.0 && p != 0.0 && (prefix == "176" || prefix == "177") {
                if let Some(ts) = fnum(r.get("f124")).filter(|t| *t != 0.0) {
                    if jp_kr(ts as i64).date < jp_kr_quote_ref_day(now_cn) {
                        chg = Some(0.0); cur = Some(p);
                    }
                }
            }
        }
        if let (Some(c), Some(p)) = (cur, prev) {
            if c != 0.0 && p != 0.0 {
                out.insert(secid.clone(), Quote {
                    name: r.get("f14").and_then(|v| v.as_str()).map(|s| s.to_string()),
                    prev_close: Some(p), current: Some(c),
                    change_pct: Some(chg.unwrap_or((c - p) / p * 100.0)),
                    quote_time: Some(qtime.to_string()), ..Default::default()
                });
            }
        }
    }
    out
}
pub fn tw_roc_to_iso(s: Option<&Value>) -> Option<String> {
    let s = match s { Some(Value::String(x)) => x.trim().to_string(),
                      Some(other) => other.to_string(), None => return None };
    if s.bytes().all(|b| b.is_ascii_digit()) && (s.len() == 7 || s.len() == 5) {
        let y: i64 = s[..3].parse::<i64>().ok()? + 1911;
        if s.len() == 7 { Some(format!("{y}-{}-{}", &s[3..5], &s[5..])) }
        else { Some(format!("{y}-{}", &s[3..5])) }
    } else { None }
}
fn tw_num(v: Option<&Value>) -> Option<f64> {
    let s = match v { Some(Value::String(x)) => x.trim().replace(',', ""),
                      Some(Value::Number(n)) => return n.as_f64(),
                      _ => return None };
    if ["", "-", "--", "N/A", "X"].contains(&s.as_str()) { return None; }
    s.parse().ok()
}
/// TWSE/TPEx row -> quote; None when not today / unusable (never replay).
pub fn parse_twse_row(row: &Value, market: &str, today: Date, qtime: &str)
    -> Option<Quote> {
    if tw_roc_to_iso(row.get("Date"))?.as_str() != today.iso().as_str() {
        return None;
    }
    let (close_f, change_f, name_f) = if market == "twse" {
        ("ClosingPrice", "Change", "Name")
    } else { ("Close", "Change", "CompanyName") };
    let close = tw_num(row.get(close_f))?;
    let chg = tw_num(row.get(change_f))?;
    if close <= 0.0 { return None; }
    let prev = close - chg;
    if prev <= 0.0 { return None; }
    Some(Quote {
        name: row.get(name_f).and_then(|v| v.as_str())
            .map(|s| s.trim().to_string()).filter(|s| !s.is_empty()),
        prev_close: Some(prev), current: Some(close),
        change_pct: Some(chg / prev * 100.0),
        quote_time: Some(qtime.to_string()), ..Default::default()
    })
}
pub fn yahoo_em_symbol(secid: &str) -> Option<String> {
    let (prefix, code) = secid.split_once('.')?;
    let suffix = match prefix { "176" => ".T", "177" => ".KS", _ => return None };
    if code.is_empty() { return None; }
    Some(format!("{}{}", code.to_ascii_uppercase(), suffix))
}
pub fn parse_yahoo_chart_meta(data: &Value) -> Option<(f64, f64, Option<i64>, Option<String>)> {
    let meta = data.get("chart")?.get("result")?.as_array()?.first()?.get("meta")?;
    let cur = fnum(meta.get("regularMarketPrice"))?;
    let prev = fnum(meta.get("chartPreviousClose"))
        .or_else(|| fnum(meta.get("previousClose")))?;
    let rmt = fnum(meta.get("regularMarketTime")).map(|t| t as i64);
    let name = meta.get("shortName").and_then(|v| v.as_str())
        .or_else(|| meta.get("longName").and_then(|v| v.as_str()))
        .map(|s| s.to_string());
    Some((cur, prev, rmt, name))
}

// ---------------- refresh orchestration ----------------
pub const SINA_QUOTE_CHUNK: usize = 200;
pub const QUOTE_TTL: f64 = 45.0;

fn get_json(client: &UpstreamClient, url: &str, referer: Option<&str>,
            timeout: f64, now: f64) -> Option<Value> {
    client.get(url, referer, timeout, &[], now).ok()?.json()
}

pub const TWSE_SNAPSHOT_TTL: i64 = 600;
static TWSE_SNAPSHOT_CACHE: std::sync::Mutex<
    Option<HashMap<String, (i64, Vec<Value>)>>> =
    std::sync::Mutex::new(None);
/// _fetch_twse_snapshot: one full-market daily file cached 10 min
/// per URL (budget: cache hit makes no upstream call, like Python).
/// Failure/empty/non-list -> None and is NOT cached.
pub fn fetch_twse_snapshot(client: &UpstreamClient, url: &str,
                           now: i64) -> Option<Vec<Value>> {
    {
        let cache = TWSE_SNAPSHOT_CACHE.lock().unwrap();
        if let Some((at, rows)) = cache.as_ref()
            .and_then(|m| m.get(url)) {
            if now - at < TWSE_SNAPSHOT_TTL {
                return Some(rows.clone());
            }
        }
    }
    let rows = get_json(client, url, None, 15.0, now as f64)?
        .as_array().cloned()?;
    if rows.is_empty() { return None; }
    TWSE_SNAPSHOT_CACHE.lock().unwrap()
        .get_or_insert_with(HashMap::new)
        .insert(url.to_string(), (now, rows.clone()));
    Some(rows)
}
#[cfg(test)]
pub fn twse_snapshot_cache_clear() {
    *TWSE_SNAPSHOT_CACHE.lock().unwrap() = None;
}

/// _refresh_quotes: fetch legs in Python order, return fresh quotes only.
/// Caller merges into cache. fuyao snapshot leg needs an API key: when
/// FUYAO_API_KEY is set in env it is sent as header (see fetchers).
pub fn refresh_quotes(client: &UpstreamClient, symbols: &[String], now_epoch: i64)
    -> (HashMap<String, Quote>, bool) {
    let mut symbols: Vec<String> = symbols.to_vec();
    symbols.sort(); symbols.dedup();
    let now_cn = cn(now_epoch);
    let now_et = et(now_epoch);
    let qtime = now_cn.fmt();
    let sina_syms: Vec<String> = symbols.iter().filter(|s| !s.contains('.')).cloned().collect();
    let em_syms: Vec<String> = symbols.iter().filter(|s| s.contains('.')).cloned().collect();
    let mut quotes: HashMap<String, Quote> = HashMap::new();
    if !em_syms.is_empty() {
        let tw: Vec<String> = em_syms.iter()
            .filter(|s| s.split('.').next() == Some("178")).cloned().collect();
        for secid in &tw {
            let code = secid.split_once('.').map(|(_, c)| c).unwrap_or(secid);
            for (market, url, code_f) in [
                ("twse", "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code"),
                ("tpex", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", "SecuritiesCompanyCode"),
            ] {
                let Some(rows) = fetch_twse_snapshot(
                    client, url, now_epoch) else { continue };
                let row = rows.iter().find(|r| r.get(code_f)
                    .map(|v| v.as_str().unwrap_or("").trim().eq_ignore_ascii_case(code))
                    .unwrap_or(false));
                if let Some(row) = row {
                    if let Some(q) = parse_twse_row(row, market, now_cn.date, &qtime) {
                        quotes.insert(secid.clone(), q);
                    }
                    break; // listed: expired row also stops (Python break)
                }
            }
        }
        let other: Vec<String> = em_syms.iter()
            .filter(|s| s.split('.').next() != Some("178")).cloned().collect();
        if !other.is_empty() {
            // group by prefix
            let mut by_prefix: HashMap<String, Vec<String>> = HashMap::new();
            for s in &other {
                by_prefix.entry(s.split('.').next().unwrap_or("").to_string())
                    .or_default().push(s.clone());
            }
            let mut prefixes: Vec<String> = by_prefix.keys().cloned().collect();
            prefixes.sort();
            for prefix in prefixes {
                let group = &by_prefix[&prefix];
                let url = format!("https://push2delay.eastmoney.com/api/qt/ulist.np/get?secids={}&fields=f2,f3,f12,f14,f18,f124&fltt=2",
                    group.join(","));
                if let Some(data) = get_json(client, &url,
                    Some("https://quote.eastmoney.com/"), 15.0, now_epoch as f64) {
                    quotes.extend(parse_em_ulist(&data, group, now_cn, &qtime));
                }
            }
            let missing_jpkr: Vec<String> = other.iter()
                .filter(|s| ["176", "177"].contains(&s.split('.').next().unwrap_or(""))
                    && !quotes.contains_key(*s)).cloned().collect();
            for secid in missing_jpkr {
                let Some(ysym) = yahoo_em_symbol(&secid) else { continue };
                for host in ["query1", "query2"] {
                    let url = format!("https://{host}.finance.yahoo.com/v8/finance/chart/{ysym}?range=1d&interval=1d");
                    let Some(data) = get_json(client, &url, None, 15.0, now_epoch as f64)
                        else { continue };
                    let Some((cur, prev, rmt, name)) = parse_yahoo_chart_meta(&data)
                        else { break };
                    if prev <= 0.0 || cur <= 0.0 { break; }
                    let Some(rmt) = rmt else { break };
                    if jp_kr(rmt).date != now_cn.date { break; }
                    quotes.insert(secid.clone(), Quote {
                        name, prev_close: Some(prev), current: Some(cur),
                        change_pct: Some((cur - prev) / prev * 100.0),
                        quote_time: Some(qtime.clone()), ..Default::default() });
                    break;
                }
            }
        }
    }
    if sina_syms.is_empty() { return (quotes, false); }
    let mut sina_failed = false;
    for chunk in sina_syms.chunks(SINA_QUOTE_CHUNK) {
        let list = chunk.iter().map(|c| sina_request_symbol(c))
            .collect::<Vec<_>>().join(",");
        match client.get(&format!("https://hq.sinajs.cn/list={list}"),
                         Some("https://finance.sina.com.cn/"), 10.0, &[],
                         now_epoch as f64) {
            Ok(resp) => quotes.extend(parse_sina_body(&resp.text_gbk(), now_cn, now_et)),
            Err(_) => sina_failed = true,
        }
    }
    // missing HK retry on plain hk feed
    let missing_hk: Vec<String> = sina_syms.iter()
        .filter(|s| !quotes.contains_key(*s) && s.starts_with("hk")).cloned().collect();
    for chunk in missing_hk.chunks(SINA_QUOTE_CHUNK) {
        match client.get(&format!("https://hq.sinajs.cn/list={}", chunk.join(",")),
                         Some("https://finance.sina.com.cn/"), 10.0, &[],
                         now_epoch as f64) {
            Ok(resp) => {
                for (sym, q) in parse_sina_body(&resp.text_gbk(), now_cn, now_et) {
                    if chunk.contains(&sym) { quotes.insert(sym, q); }
                }
            }
            Err(_) => sina_failed = true,
        }
    }
    // fuyao A-share snapshot fallback
    if crate::fetchers::fuyao_enabled() {
        let missing_a: Vec<String> = sina_syms.iter()
            .filter(|s| !quotes.contains_key(*s)
                && (s.starts_with("sh") || s.starts_with("sz"))
                && is_digits(&s[2..], 6)).cloned().collect();
        if !missing_a.is_empty() {
            quotes.extend(crate::fetchers::fetch_snapshot_fuyao(
                client, &missing_a, now_epoch));
        }
    }
    // Yahoo HK/US fallback
    let missing_hk_us: Vec<String> = sina_syms.iter()
        .filter(|s| !quotes.contains_key(*s)
            && (s.starts_with("hk") || s.starts_with("gb_"))).cloned().collect();
    for sym in missing_hk_us {
        let Some(secid) = sina_to_secid(&sym) else { continue };
        let Some(ysym) = yahoo_symbol(&secid) else { continue };
        for host in ["query1", "query2"] {
            let url = format!("https://{host}.finance.yahoo.com/v8/finance/chart/{ysym}?interval=1d&range=1d");
            let Some(data) = get_json(client, &url, None, 15.0, now_epoch as f64)
                else { continue };
            let Some((mut cur, prev, rmt, name)) = parse_yahoo_chart_meta(&data)
                else { break };
            if prev <= 0.0 || cur <= 0.0 { break; }
            let mut chg = (cur - prev) / prev * 100.0;
            if sym.starts_with("gb_") {
                if is_us_holiday(now_et.date) { chg = 0.0; cur = prev; }
                else if let Some(rmt) = rmt {
                    if et(rmt).date < us_quote_ref_day(now_et) { chg = 0.0; cur = prev; }
                }
            }
            quotes.insert(sym.clone(), Quote {
                name, prev_close: Some(prev), current: Some(cur),
                change_pct: Some(chg),
                quote_time: rmt.map(|t| cn(t).fmt()), ..Default::default() });
            break;
        }
    }
    (quotes, sina_failed)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn cn_dt(y: i64, mo: u32, d: u32, h: u32, mi: u32) -> DateTime {
        DateTime { date: Date { y, m: mo, d }, hour: h, min: mi, sec: 0 }
    }
    #[test]
    fn symbol_mapping() {
        assert_eq!(to_sina_symbol("600519").as_deref(), Some("sh600519"));
        assert_eq!(to_sina_symbol("110059").as_deref(), Some("sh110059")); // 沪转债
        assert_eq!(to_sina_symbol("123456").as_deref(), Some("sz123456")); // 深转债
        assert_eq!(to_sina_symbol("511260").as_deref(), Some("sh511260"));
        assert_eq!(to_sina_symbol("159649").as_deref(), Some("sz159649"));
        assert_eq!(to_sina_symbol("00700").as_deref(), Some("hk00700"));
        assert_eq!(to_sina_symbol("NVDA").as_deref(), Some("gb_nvda"));
        assert_eq!(to_sina_symbol("2600002"), None);
        assert_eq!(sina_request_symbol("hk00700"), "rt_hk00700");
        assert_eq!(sina_request_symbol("sh600519"), "sh600519");
        assert_eq!(secid_candidates("110059", None), vec!["1.110059"]);
        assert_eq!(secid_candidates("123456", None), vec!["0.123456"]);
        assert_eq!(secid_candidates("920001", None), vec!["0.920001", "1.920001"]);
        assert_eq!(yahoo_symbol("116.00700").as_deref(), Some("0700.HK"));
        assert_eq!(yahoo_symbol("105.BRK.B").as_deref(), Some("BRK-B"));
        assert_eq!(market_of_holding("2600002"), "债券");
    }
    #[test]
    fn sina_parse_a_hk_us() {
        let now_cn = cn_dt(2026, 12, 24, 10, 0);
        let now_et = et(epoch_at(now_cn, 8));
        // A: name,open,prev,cur,...,date(30),time(31)
        let mut a = vec!["茅台","100","100","101"];
        a.resize(30, "0"); a.push("2026-12-24"); a.push("10:00:00");
        // HK rt: en,cn,open,prev,high,low,cur,chg,chg%,...,date17,time18
        let mut hk = vec!["TENCENT","腾讯","500","500","510","495","505","5","1"];
        hk.resize(17, "0"); hk.push("2026-12-24"); hk.push("10:00:00");
        let body = format!("var hq_str_sh600519=\"{}\";\nvar hq_str_rt_hk00700=\"{}\";",
            a.join(","), hk.join(","));
        let q = parse_sina_body(&body, now_cn, now_et);
        assert!((q["sh600519"].change_pct.unwrap() - 1.0).abs() < 1e-9);
        assert!((q["hk00700"].change_pct.unwrap() - 1.0).abs() < 1e-9);
        assert_eq!(q["hk00700"].quote_time.as_deref(), Some("2026-12-24 10:00:00"));
        // stale A date (before ref day) -> 0
        let mut a2 = a.clone(); a2[30] = "2026-12-22";
        let q2 = parse_sina_body(&format!("var hq_str_sh600519=\"{}\";", a2.join(",")),
            now_cn, now_et);
        assert_eq!(q2["sh600519"].change_pct, Some(0.0));
        // pre-open cur=0 -> prev, 0%
        let mut a3 = a.clone(); a3[3] = "0";
        let q3 = parse_sina_body(&format!("var hq_str_sh600519=\"{}\";", a3.join(",")),
            cn_dt(2026,12,24,9,0), now_et);
        assert_eq!(q3["sh600519"].change_pct, Some(0.0));
    }
    #[test]
    fn us_ext_and_holiday() {
        // 2026-12-23 18:00 ET post session, ext print same day
        let now_et = cn_dt(2026, 12, 23, 18, 0);
        let mut f = vec!["NVDA","100","0","2026-12-24 05:00:00"];
        f.resize(21, "0"); f.push("102"); // 21 ext price
        f.resize(24, "0"); f.push("Dec 23 05:59PM EST"); // 24
        f.resize(26, "0"); f.push("100"); // 26 prev
        let q = us_quote_with_ext(&f, now_et).unwrap();
        assert!((q.change_pct_ext.unwrap() - 2.0).abs() < 1e-9);
        // regular session: no ext
        let q2 = us_quote_with_ext(&f, cn_dt(2026,12,23,11,0)).unwrap();
        assert!(q2.change_pct_ext.is_none());
        // holiday 2026-12-25: regular change forced 0
        let mut f2 = f.clone(); f2[2] = "1.5";
        let q3 = us_quote_with_ext(&f2, cn_dt(2026,12,25,11,0)).unwrap();
        assert_eq!(q3.change_pct, Some(0.0));
    }
    #[test]
    fn twse_snapshot_cache_ttl() {
        twse_snapshot_cache_clear();
        let url = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL";
        let rows = vec![serde_json::json!({"Code": "2330"})];
        TWSE_SNAPSHOT_CACHE.lock().unwrap()
            .get_or_insert_with(HashMap::new)
            .insert(url.to_string(), (1000, rows));
        // disabled upstream: cache hit serves, expired misses
        let client = UpstreamClient::new(
            Box::new(crate::upstream::DisabledTransport));
        assert_eq!(fetch_twse_snapshot(&client, url, 1599)
            .map(|r| r.len()), Some(1));
        assert!(fetch_twse_snapshot(&client, url, 1600).is_none());
        twse_snapshot_cache_clear();
    }
    #[test]
    fn twse_and_ulist() {
        let row = serde_json::json!({"Date":"1151224","Code":"2330","Name":"台积电",
            "ClosingPrice":"1000.00","Change":"10.00"});
        let q = parse_twse_row(&row, "twse", Date{y:2026,m:12,d:24}, "t").unwrap();
        assert!((q.change_pct.unwrap() - 10.0/990.0*100.0).abs() < 1e-9);
        assert!(parse_twse_row(&row, "twse", Date{y:2026,m:12,d:25}, "t").is_none());
        let data = serde_json::json!({"data":{"diff":[
            {"f12":"7974","f14":"Nintendo","f2":110.0,"f18":100.0,"f3":10.0,
             "f124": epoch_at(cn_dt(2026,12,24,10,0),8)}]}});
        let out = parse_em_ulist(&data, &["176.7974".to_string()],
            cn_dt(2026,12,24,10,0), "2026-12-24 10:00:00");
        assert_eq!(out["176.7974"].change_pct, Some(10.0));
    }
}
