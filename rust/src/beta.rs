//! Daily closes / NAV history / beta backfill (phase 3 block 3).
//! Ports app.py fetch_daily_closes (EM kline -> Tencent ifzq -> fuyao
//! -> Yahoo), fetch_nav_history(+detail), _holding_daily_changes
//! (FOF sub-fund NAV change), compute_fund_beta / _compute_bond_beta,
//! _ensure_beta, _beta_loop/_beta_backfill_* semantics.
use crate::bond::*;
use crate::core;
use crate::estimates::{fund_theme_weights, theme_norm_change};
use crate::fetchers::*;
use crate::quotes::*;
use crate::store::Store;
use crate::timeutil::*;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};

pub const BETA_WINDOW: usize = 60;
pub const BETA_MIN_N: usize = 20;
pub const BOND_BETA_MIN_N: usize = 40;
pub const BETA_TTL: f64 = 86400.0;
pub const BACKFILL_BATCH: usize = 60;

pub fn is_mrf_code(code: &str) -> bool {
    code.starts_with("968") || code.starts_with("969")
}
fn fnum_v(v: Option<&Value>) -> Option<f64> { crate::quotes::fnum(v) }
fn fuyao_date(ms: Option<&Value>) -> Option<String> {
    let ms = fnum_v(ms)?;
    Some(cn((ms / 1000.0) as i64).date.iso())
}

/// fetch_nav_history: [(date, jzzzl)] newest first; partial lsjz kept,
/// total failure -> fuyao year fallback, else Err (Python raises).
pub fn fetch_nav_history(store: &Store, code: &str, days: usize, now: i64)
    -> Result<Vec<(String, f64)>, String> {
    let mut rows: Vec<(String, f64)> = Vec::new();
    let mut page = 1usize;
    let mut failed = false;
    while rows.len() < days && page <= 6 {
        let url = format!("https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex={page}&pageSize=20");
        match store.client.get(&url,
            Some(&format!("https://fund.eastmoney.com/f10/jjjz_{code}.html")),
            10.0, &[], now as f64) {
            Ok(resp) => {
                let items = resp.json()
                    .and_then(|d| d.get("Data").and_then(|x| x.get("LSJZList"))
                        .and_then(|x| x.as_array()).cloned());
                match items {
                    Some(items) if !items.is_empty() => {
                        for it in &items {
                            if let (Some(d), Some(c)) = (
                                it.get("FSRQ").and_then(|v| v.as_str()),
                                fnum_v(it.get("JZZZL")).or(Some(0.0))) {
                                // Python float(JZZZL or 0): "" -> 0 via or
                                let c = if it.get("JZZZL")
                                    .map(|v| v.as_str() == Some(""))
                                    .unwrap_or(false) { 0.0 } else { c };
                                rows.push((d.to_string(), c));
                            }
                        }
                    }
                    _ => break,
                }
            }
            Err(_) => { failed = true; break; }
        }
        page += 1;
    }
    if rows.is_empty() {
        // EM lsjz total failure/empty -> danjuan -> fuyao.
        let dj = fetch_nav_history_danjuan(&store.client, code, days, now);
        if !dj.is_empty() { return Ok(dj); }
        if fuyao_enabled() {
            return Ok(fetch_nav_history_fuyao(store, code, days, now));
        }
        if failed {
            return Err("nav history unavailable".into());
        }
    }
    rows.truncate(days);
    Ok(rows)
}
fn fetch_nav_history_fuyao(store: &Store, code: &str, days: usize, now: i64)
    -> Vec<(String, f64)> {
    let Some(node) = fuyao_get(&store.client, &format!(
        "/api/fund/performance/nav?thscode={code}.OF&range=year&nav_type=unit"),
        now) else { return Vec::new() };
    let mut items: Vec<Value> = node.get("item").and_then(|v| v.as_array())
        .cloned().unwrap_or_default().into_iter()
        .filter(|it| fnum_v(it.get("unit_nav")).is_some()).collect();
    items.sort_by(|a, b| fnum_v(a.get("nav_date")).unwrap_or(0.0)
        .partial_cmp(&fnum_v(b.get("nav_date")).unwrap_or(0.0)).unwrap());
    let mut rows = Vec::new();
    for i in 1..items.len() {
        let cur = fnum_v(items[i].get("unit_nav")).unwrap();
        let base = fnum_v(items[i - 1].get("unit_nav")).unwrap();
        if base != 0.0 {
            if let Some(d) = fuyao_date(items[i].get("nav_date")) {
                rows.push((d, py_round((cur / base - 1.0) * 100.0, 2)));
            }
        }
    }
    rows.reverse();
    rows.truncate(days);
    rows
}

/// _nav_history_cached: fresh (24h, div non-null) rows or None.
pub fn nav_history_cached(store: &Store, code: &str, days: usize, now: i64)
    -> Option<Vec<(String, f64, Option<f64>, Option<f64>)>> {
    let rows = store.query_map(
        "SELECT date,nav,change_pct,div,fetched_at FROM fund_nav_history \
         WHERE fund_code=?1 ORDER BY date DESC", &[&code], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, f64>(1)?,
            r.get::<_, Option<f64>>(2)?, r.get::<_, Option<f64>>(3)?,
            r.get::<_, f64>(4)?)));
    if rows.is_empty() { return None; }
    let max_fetched = rows.iter().map(|r| r.4).fold(f64::MIN, f64::max);
    if now as f64 - max_fetched < 86400.0
        && rows.iter().all(|r| r.3.is_some()) {
        return Some(rows.into_iter().take(days)
            .map(|r| (r.0, r.1, r.2, r.3)).collect());
    }
    None
}

/// fetch_nav_history_detail: lsjz paging (0.15s spacing), fuyao
/// tyear/year fallback, DB write-back. Newest first.
pub fn fetch_nav_history_detail(store: &Store, code: &str, days: usize,
                                now: i64)
    -> Vec<(String, f64, Option<f64>, Option<f64>)> {
    if let Some(rows) = nav_history_cached(store, code, days, now) {
        return rows;
    }
    let mut out: Vec<(String, f64, f64, f64)> = Vec::new();
    let pages = ((days as f64) / 20.0).ceil().max(1.0) as usize;
    let mut page = 1usize;
    while out.len() < days && page <= pages {
        let url = format!("https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex={page}&pageSize=20");
        let Ok(resp) = store.client.get(&url,
            Some(&format!("https://fund.eastmoney.com/f10/jjjz_{code}.html")),
            10.0, &[], now as f64) else { break };
        let items = resp.json()
            .and_then(|d| d.get("Data").and_then(|x| x.get("LSJZList"))
                .and_then(|x| x.as_array()).cloned())
            .unwrap_or_default();
        if items.is_empty() { break; }
        for it in &items {
            if let (Some(d), Some(nav)) = (
                it.get("FSRQ").and_then(|v| v.as_str()),
                fnum_v(it.get("DWJZ"))) {
                out.push((d.to_string(), nav,
                    fnum_v(it.get("JZZZL")).unwrap_or(0.0),
                    fnum_v(it.get("FHFCZ")).unwrap_or(0.0)));
            }
        }
        page += 1;
        if out.len() < days && page <= pages {
            std::thread::sleep(std::time::Duration::from_millis(150));
        }
    }
    if out.is_empty() && fuyao_enabled() {
        let rng = if days > 365 { "tyear" } else { "year" };
        if let Some(node) = fuyao_get(&store.client, &format!(
            "/api/fund/performance/nav?thscode={code}.OF&range={rng}&nav_type=unit"),
            now) {
            let mut items: Vec<Value> = node.get("item")
                .and_then(|v| v.as_array()).cloned().unwrap_or_default()
                .into_iter()
                .filter(|it| fnum_v(it.get("unit_nav")).is_some()).collect();
            items.sort_by(|a, b| fnum_v(a.get("nav_date")).unwrap_or(0.0)
                .partial_cmp(&fnum_v(b.get("nav_date")).unwrap_or(0.0))
                .unwrap());
            for i in 0..items.len() {
                let cur = fnum_v(items[i].get("unit_nav")).unwrap();
                let prev = if i > 0 {
                    fnum_v(items[i - 1].get("unit_nav")) } else { None };
                let chg = match prev {
                    Some(p) if p != 0.0 =>
                        py_round((cur / p - 1.0) * 100.0, 2),
                    _ => 0.0,
                };
                if let Some(d) = fuyao_date(items[i].get("nav_date")) {
                    out.push((d, cur, chg, 0.0));
                }
            }
            out.reverse();
        }
    }
    if !out.is_empty() {
        store.writer.nav_history(code, &out, now as f64);
    }
    out.into_iter().take(days)
        .map(|(d, n, c, dv)| (d, n, Some(c), Some(dv))).collect()
}

/// _adjusted_nav_series: [(date, adj)] oldest->newest.
pub fn adjusted_nav_series(
    hist: &[(String, f64, Option<f64>, Option<f64>)])
    -> Vec<(String, f64)> {
    let mut rows: Vec<_> = hist.to_vec();
    rows.sort_by(|a, b| a.0.cmp(&b.0));
    let mut out = Vec::new();
    let (mut prev_nav, mut prev_adj) = (None::<f64>, None::<f64>);
    for (date, nav, _chg, div) in rows {
        let adj = match (prev_nav, prev_adj) {
            (Some(pn), Some(pa)) if pn != 0.0 =>
                pa * (nav + div.unwrap_or(0.0)) / pn,
            _ => nav,
        };
        out.push((date, adj));
        prev_nav = Some(nav);
        prev_adj = Some(adj);
    }
    out
}

// ---------------- daily closes ----------------
fn parse_em_klines(data: &Value) -> BTreeMap<String, f64> {
    let mut out = BTreeMap::new();
    if let Some(klines) = data.get("data").and_then(|d| d.get("klines"))
        .and_then(|v| v.as_array()) {
        for row in klines {
            if let Some(s) = row.as_str() {
                let f: Vec<&str> = s.split(',').collect();
                if f.len() >= 3 {
                    if let Ok(c) = f[2].parse::<f64>() {
                        out.insert(f[0].to_string(), c);
                    }
                }
            }
        }
    }
    out
}
pub fn parse_tencent_daily(data: &Value, sym: &str) -> BTreeMap<String, f64> {
    let mut out = BTreeMap::new();
    let node = data.get("data").and_then(|d| d.get(sym));
    if let Some(node) = node {
        let rows = node.get("qfqday").and_then(|v| v.as_array())
            .or_else(|| node.get("day").and_then(|v| v.as_array()));
        if let Some(rows) = rows {
            for row in rows {
                if let Some(a) = row.as_array() {
                    if a.len() >= 3 {
                        if let (Some(d), Some(c)) = (
                            a[0].as_str(), fnum_v(Some(&a[2]))) {
                            out.insert(d.to_string(), c);
                        }
                    }
                }
            }
        }
    }
    out
}
fn fetch_tencent_daily(store: &Store, secid: &str, days: usize, now: i64)
    -> BTreeMap<String, f64> {
    let Some((prefix, code)) = secid.split_once('.') else {
        return BTreeMap::new() };
    let sym = match prefix {
        "1" => format!("sh{code}"), "0" => format!("sz{code}"),
        "116" => format!("hk{code}"), _ => return BTreeMap::new(),
    };
    if !code.bytes().all(|b| b.is_ascii_digit()) { return BTreeMap::new(); }
    let url = format!("https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{days},qfq",
        days = days + 60);
    store.client.get(&url, None, 15.0, &[], now as f64).ok()
        .and_then(|r| r.json())
        .map(|d| parse_tencent_daily(&d, &sym)).unwrap_or_default()
}
fn fuyao_thscode(secid: &str) -> Option<String> {
    let (prefix, code) = secid.split_once('.')?;
    if !is_digits(code, 6) { return None; }
    match prefix {
        "1" => Some(format!("{code}.SH")),
        "0" if !code.starts_with("92")
            && !code.starts_with('4') && !code.starts_with('8') =>
            Some(format!("{code}.SZ")),
        _ => None,
    }
}
fn fetch_daily_fuyao(store: &Store, secid: &str, now: i64)
    -> BTreeMap<String, f64> {
    let Some(ths) = fuyao_thscode(secid) else { return BTreeMap::new() };
    let end_ms = now as i64 * 1000;
    let start_ms = end_ms - 240 * 86400 * 1000;
    let Some(node) = fuyao_get(&store.client, &format!(
        "/api/a-share/prices/historical?thscode={ths}&interval=1d&adjust=forward&start={start_ms}&end={end_ms}"),
        now) else { return BTreeMap::new() };
    let mut out = BTreeMap::new();
    for it in node.get("item").and_then(|v| v.as_array())
        .cloned().unwrap_or_default() {
        if let (Some(d), Some(c)) = (fuyao_date(it.get("date_ms")),
                                     fnum_v(it.get("close_price"))) {
            if c > 0.0 { out.insert(d, c); }
        }
    }
    out
}
pub fn parse_yahoo_daily(data: &Value, offset_h: i64) -> BTreeMap<String, f64> {
    let mut out = BTreeMap::new();
    let Some(result) = data.get("chart").and_then(|c| c.get("result"))
        .and_then(|r| r.as_array()).and_then(|a| a.first()) else {
        return out };
    let ts = result.get("timestamp").and_then(|v| v.as_array())
        .cloned().unwrap_or_default();
    let quote = result.get("indicators").and_then(|i| i.get("quote"))
        .and_then(|q| q.as_array()).and_then(|a| a.first()).cloned()
        .unwrap_or(Value::Null);
    let closes = quote.get("close").and_then(|v| v.as_array())
        .cloned().unwrap_or_default();
    let adj = result.get("indicators").and_then(|i| i.get("adjclose"))
        .and_then(|q| q.as_array()).and_then(|a| a.first())
        .and_then(|a| a.get("adjclose")).and_then(|v| v.as_array())
        .cloned().unwrap_or_default();
    let series = if adj.len() == ts.len() && !adj.is_empty() {
        adj } else { closes };
    let mut last: Option<f64> = None;
    for (t, c) in ts.iter().zip(series.iter()) {
        let Some(t) = fnum_v(Some(t)) else { continue };
        let c = match fnum_v(Some(c)) {
            Some(c) => c,
            None => match last { Some(l) => l, None => continue },
        };
        last = Some(c);
        if c <= 0.0 { continue; }
        out.insert(at_offset(t as i64, offset_h).date.iso(), c);
    }
    if out.len() < 2 { BTreeMap::new() } else { out }
}
fn fetch_yahoo_daily(store: &Store, secid: &str, days: usize, now: i64)
    -> BTreeMap<String, f64> {
    let Some(symbol) = yahoo_symbol(secid) else { return BTreeMap::new() };
    let prefix = secid.split('.').next().unwrap_or("");
    let offset = match prefix {
        "116" => 8,
        "105" | "106" | "107" => et_offset(now),
        _ => 8,
    };
    let rng = if days > 300 { "2y" } else { "1y" };
    for host in ["query1", "query2"] {
        let url = format!("https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range={rng}");
        if let Ok(resp) = store.client.get(&url, None, 15.0, &[], now as f64) {
            if let Some(data) = resp.json() {
                let out = parse_yahoo_daily(&data, offset);
                if !out.is_empty() { return out; }
            }
        }
    }
    BTreeMap::new()
}

/// fetch_daily_closes with DB cache + 24h no-data backoff.
pub fn fetch_daily_closes(store: &Store, secid: &str, days: usize, now: i64)
    -> BTreeMap<String, f64> {
    let rows = store.query_map(
        "SELECT date,close,fetched_at FROM stock_daily_cache WHERE secid=?1",
        &[&secid], |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?,
                            r.get::<_, f64>(2)?)));
    let mut cached: BTreeMap<String, f64> = rows.iter()
        .map(|r| (r.0.clone(), r.1)).collect();
    let beg_date = cn(now).date.add(-(days as i64 + 30));
    let beg = format!("{:04}{:02}{:02}", beg_date.y, beg_date.m, beg_date.d);
    if !rows.is_empty() {
        let max_fetched = rows.iter().map(|r| r.2).fold(f64::MIN, f64::max);
        if now as f64 - max_fetched < BETA_TTL
            && cached.keys().next().map(|d| d.replace('-', "") <= beg)
                .unwrap_or(false) {
            return cached;
        }
    }
    if store.bg.daily_fail_until.lock().unwrap()
        .get(secid).map(|t| now as f64 <= *t).unwrap_or(false) {
        return cached;
    }
    let mut fresh = BTreeMap::new();
    if store.client.enabled() {
        let url = format!("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&fields1=f1,f2,f3&fields2=f51,f52,f53&klt=101&fqt=1&beg={beg}&end=20500101");
        if let Ok(resp) = store.client.get(&url,
            Some("https://quote.eastmoney.com/"), 15.0, &[], now as f64) {
            if let Some(data) = resp.json() {
                fresh = parse_em_klines(&data);
            }
        }
        if fresh.is_empty() {
            fresh = fetch_tencent_daily(store, secid, days, now);
        }
        if fresh.is_empty() && fuyao_enabled() {
            fresh = fetch_daily_fuyao(store, secid, now);
        }
        if fresh.is_empty() {
            fresh = fetch_yahoo_daily(store, secid, days, now);
        }
    }
    if !fresh.is_empty() {
        store.bg.daily_fail_until.lock().unwrap().remove(secid);
        store.writer.daily_closes(secid, &fresh, now as f64);
        cached.extend(fresh);
    } else if cached.is_empty() && store.client.enabled() {
        store.bg.daily_fail_until.lock().unwrap()
            .insert(secid.to_string(), now as f64 + 86400.0);
    }
    cached
}
pub fn daily_changes(closes: &BTreeMap<String, f64>) -> HashMap<String, f64> {
    let dates: Vec<&String> = closes.keys().collect();
    let mut out = HashMap::new();
    for w in dates.windows(2) {
        let prev = closes[w[0]];
        if prev != 0.0 {
            out.insert(w[1].clone(), (closes[w[1]] - prev) / prev * 100.0);
        }
    }
    out
}
fn fof_name(name: &str) -> bool {
    ["基金", "债券", "混合", "货币", "QDII", "FOF", "联接", "指数型",
     "股票型"].iter().any(|k| name.contains(k))
}
pub fn holding_daily_changes(store: &Store, h: &Holding,
    mmap: Option<&HashMap<String, Option<String>>>, now: i64)
    -> HashMap<String, f64> {
    let c = h.code.trim().to_ascii_uppercase();
    if let Some(direct) = direct_em_secid(&c, h.market.as_deref()) {
        let closes = fetch_daily_closes(store, &direct, 240, now);
        if closes.len() >= 30 {
            store.caches.us_prefix.lock().unwrap().insert(
                c, direct.split('.').next().unwrap_or("").to_string());
            return daily_changes(&closes);
        }
        return HashMap::new();
    }
    let secids: Vec<String> = if em_want_types(&c, mmap).is_some() {
        store.em_secid_for(h, mmap, now).into_iter().collect()
    } else {
        secid_candidates(&c, mmap)
    };
    for secid in &secids {
        let closes = fetch_daily_closes(store, secid, 240, now);
        if closes.len() >= 30 {
            store.caches.us_prefix.lock().unwrap().insert(
                c.clone(), secid.split('.').next().unwrap_or("").to_string());
            return daily_changes(&closes);
        }
    }
    if is_digits(&c, 6) && fof_name(&h.name) {
        if let Ok(rows) = fetch_nav_history(store, &c, BETA_WINDOW + 10, now) {
            if rows.len() >= 30 {
                return rows.into_iter().collect();
            }
        }
    }
    HashMap::new()
}

// ---------------- beta compute ----------------
#[derive(Clone, Debug)]
pub struct BetaStored {
    pub alpha: Option<f64>, pub beta: Option<f64>, pub n: i64,
    pub mae_raw: Option<f64>, pub mae_cal: Option<f64>,
    pub proxy_code: Option<String>, pub updated_at: Option<f64>,
}
pub fn beta_stored(store: &Store, table: &str, code: &str)
    -> Option<BetaStored> {
    let sql = if table == "fund_bond_beta" {
        "SELECT alpha,beta,n,mae_raw,mae_cal,proxy_code,updated_at \
         FROM fund_bond_beta WHERE fund_code=?1"
    } else {
        "SELECT alpha,beta,n,mae_raw,mae_cal,NULL,updated_at \
         FROM fund_beta WHERE fund_code=?1"
    };
    store.query_one(sql, &[&code], |r| Ok(BetaStored {
        alpha: r.get(0)?, beta: r.get(1)?, n: r.get(2)?,
        mae_raw: r.get(3)?, mae_cal: r.get(4)?, proxy_code: r.get(5)?,
        // non-numeric updated_at reads as None (expired), like Python
        updated_at: r.get::<_, Option<f64>>(6).unwrap_or(None),
    }))
}
fn store_stock(store: &Store, code: &str, alpha: Option<f64>,
               beta: Option<f64>, n: i64, mae_raw: Option<f64>,
               mae_cal: Option<f64>, now: i64) -> BetaStored {
    store.writer.beta(code, alpha, beta, n, mae_raw, mae_cal, now as f64);
    BetaStored { alpha, beta, n, mae_raw, mae_cal, proxy_code: None,
                 updated_at: Some(now as f64) }
}
fn fund_name_cached(store: &Store, code: &str) -> String {
    store.query_one(
        "SELECT fund_name FROM user_funds WHERE fund_code=?1 ORDER BY id LIMIT 1",
        &[&code], |r| r.get::<_, String>(0)).unwrap_or_default()
}
fn bond_selection_cached(store: &Store, code: &str) -> String {
    let (name, bench, holdings) = store.bond_context_cached(code, "");
    let ftype = store.ftype_cached(code).unwrap_or_default();
    bond_proxy_code_for(&name, bench.as_deref(), &ftype, Some(&holdings))
        .to_string()
}

fn compute_bond_beta(store: &Store, code: &str, ftype: &str, now: i64)
    -> BetaStored {
    store_stock(store, code, None, None, 0, None, None, now);
    // benchmark refresh (background path may wait): synchronous fetch
    // when cache stale/missing, like Python awaiting the task.
    let bench_row = store.query_one(
        "SELECT benchmark,fund_name,fetched_at FROM fund_benchmark \
         WHERE fund_code=?1", &[&code], |r| Ok((
            r.get::<_, Option<String>>(0)?, r.get::<_, Option<String>>(1)?,
            r.get::<_, f64>(2)?)));
    let bench_fresh = bench_row.as_ref()
        .map(|r| now as f64 - r.2 < 30.0 * 86400.0).unwrap_or(false);
    if !bench_fresh && store.client.enabled() {
        let (bench, name) = fetch_benchmark_upstream(&store.client, code, now);
        if bench.is_some() || name.is_some() {
            store.writer.benchmark(code, bench.as_deref(), name.as_deref(),
                                   now as f64);
        }
    }
    let (bench, bench_name) = {
        let row = store.query_one(
            "SELECT benchmark,fund_name FROM fund_benchmark WHERE fund_code=?1",
            &[&code], |r| Ok((r.get::<_, Option<String>>(0)?,
                              r.get::<_, Option<String>>(1)?)));
        match row { Some(r) => r, None => (None, None) }
    };
    let mut name = fund_name_cached(store, code);
    if name.is_empty() || name == code {
        name = bench_name.unwrap_or_default();
    }
    let mut holdings = store.holdings_for(code, now).holdings;
    if holdings.is_empty() {
        holdings = store.bond_context_cached(code, &name).2;
    }
    let proxy_code = bond_proxy_code_for(&name, bench.as_deref(), ftype,
                                         Some(&holdings)).to_string();
    let secid = proxy_catalog(&proxy_code).map(|p| p.0).unwrap_or("");
    let mut changes = daily_changes(
        &fetch_daily_closes(store, secid, 240, now));
    if let Some(fb) = proxy_fallback(&proxy_code) {
        let fb_secid = proxy_catalog(fb).map(|p| p.0).unwrap_or("");
        let mut merged = daily_changes(
            &fetch_daily_closes(store, fb_secid, 240, now));
        merged.extend(changes);
        changes = merged;
    }
    let nav_rows = fetch_nav_history(store, code, BETA_WINDOW, now)
        .unwrap_or_default();
    let pairs: Vec<(f64, f64)> = nav_rows.iter()
        .filter_map(|(d, official)| changes.get(d).map(|x| (*x, *official)))
        .collect();
    let n = pairs.len();
    let store_bond = |alpha, beta, n, mae_raw, mae_cal| -> BetaStored {
        store.writer.bond_beta(code, alpha, beta, n, mae_raw, mae_cal,
                               &proxy_code, now as f64);
        BetaStored { alpha, beta, n, mae_raw, mae_cal,
                     proxy_code: Some(proxy_code.clone()),
                     updated_at: Some(now as f64) }
    };
    if n == 0 {
        return store_bond(None, None, 0, None, None);
    }
    let mae_raw = pairs.iter().map(|(x, y)| (x - y).abs()).sum::<f64>()
        / n as f64;
    if n < BOND_BETA_MIN_N {
        return store_bond(None, None, n as i64, Some(mae_raw), None);
    }
    let xs: Vec<f64> = pairs.iter().map(|p| p.0).collect();
    let ys: Vec<f64> = pairs.iter().map(|p| p.1).collect();
    let (alpha, beta) = core::ols_bond_beta(&xs, &ys);
    let mae_cal = pairs.iter()
        .map(|(x, y)| (alpha + beta * x - y).abs()).sum::<f64>() / n as f64;
    store_bond(Some(alpha), Some(beta), n as i64, Some(mae_raw),
               Some(mae_cal))
}

/// compute_fund_beta. None = ineligible (n=0 negative cache stored).
pub fn compute_fund_beta(store: &Store, code: &str, now: i64)
    -> Option<BetaStored> {
    if is_mrf_code(code) {
        store_stock(store, code, None, None, 0, None, None, now);
        return None;
    }
    let ftype = store.ftype_for(code, now).unwrap_or_default();
    if ftype.contains("货币") {
        store_stock(store, code, None, None, 0, None, None, now);
        return None;
    }
    if is_bond_proxy_ftype(Some(&ftype)) {
        return Some(compute_bond_beta(store, code, &ftype, now));
    }
    let hold = store.holdings_for(code, now);
    let holdings = &hold.holdings;
    let coverage: f64 = holdings.iter().map(|h| h.weight).sum();
    if coverage <= 0.0 {
        store_stock(store, code, None, None, 0, None, None, now);
        return None;
    }
    let mmap = store.market_map_for(code, now);
    let stock_position = store.stock_position_for(code, now);
    let residual = core::residual_pct(stock_position, coverage);
    let nav_rows = fetch_nav_history(store, code, BETA_WINDOW, now)
        .unwrap_or_default();
    let mut changes: HashMap<String, HashMap<String, f64>> = HashMap::new();
    for h in holdings {
        changes.insert(h.code.clone(),
            holding_daily_changes(store, h, mmap.as_ref(), now));
    }
    // TrueNAV 1.3 half-blend replay
    let mut theme_weights: Vec<(String, f64)> = Vec::new();
    let mut theme_daily: HashMap<String, HashMap<String, f64>> =
        HashMap::new();
    if residual > 0.0 {
        let codes: Vec<String> = holdings.iter()
            .map(|h| h.code.clone()).filter(|c| !c.is_empty()).collect();
        let main_themes = store.main_themes(&codes);
        theme_weights = fund_theme_weights(holdings, &main_themes);
        theme_weights.truncate(3);
        if theme_weights.iter().map(|w| w.1).sum::<f64>() >= 5.0 {
            for (tid, _) in &theme_weights {
                if let Some(meta) = sector_theme(tid) {
                    theme_daily.insert(tid.clone(),
                        fetch_bk_daily_changes(&store.client, meta.2, now));
                }
            }
        } else {
            theme_weights = Vec::new();
        }
    }
    let mut pairs: Vec<(f64, f64)> = Vec::new();
    for (nav_date, official) in &nav_rows {
        let (mut num, mut quoted_w) = (0.0, 0.0);
        for h in holdings {
            if let Some(chg) = changes.get(&h.code)
                .and_then(|m| m.get(nav_date)) {
                num += h.weight * chg;
                quoted_w += h.weight;
            }
        }
        if quoted_w < 0.5 * coverage { continue; }
        let mut disclosed_avg = if quoted_w != 0.0 {
            num / quoted_w } else { 0.0 };
        let theme_change = theme_norm_change(&theme_weights,
            &theme_weights.iter().map(|(tid, _)| (tid.clone(),
                theme_daily.get(tid).and_then(|m| m.get(nav_date)).copied()))
                .collect());
        if let Some(tc) = theme_change {
            disclosed_avg = 0.5 * disclosed_avg + 0.5 * tc;
        }
        let est = num / 100.0
            + if quoted_w != 0.0 { residual * disclosed_avg / 100.0 }
              else { 0.0 };
        pairs.push((est, *official));
    }
    let n = pairs.len();
    if n == 0 {
        store_stock(store, code, None, None, 0, None, None, now);
        return None;
    }
    let mae_raw = pairs.iter().map(|(e, o)| (e - o).abs()).sum::<f64>()
        / n as f64;
    if n < BETA_MIN_N {
        return Some(store_stock(store, code, None, None, n as i64,
                                Some(mae_raw), None, now));
    }
    let xs: Vec<f64> = pairs.iter().map(|p| p.0).collect();
    let ys: Vec<f64> = pairs.iter().map(|p| p.1).collect();
    let (alpha, beta) = core::ols_beta(&xs, &ys);
    let mae_cal = pairs.iter()
        .map(|(e, o)| (alpha + beta * e - o).abs()).sum::<f64>() / n as f64;
    Some(store_stock(store, code, Some(alpha), Some(beta), n as i64,
                     Some(mae_raw), Some(mae_cal), now))
}

fn compute_beta_guarded(store: &Store, code: &str, now: i64) -> bool {
    // returns true when compute ran (not deduped)
    {
        let mut running = store.bg.beta_running.lock().unwrap();
        if !running.insert(code.to_string()) { return false; }
    }
    // Global beta-compute cap (daily serial + backfill 2 + ensure
    // spawns all share BETA_MAX_CONCURRENT slots).
    let _slot = store.bg.acquire_beta_slot();
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        compute_fund_beta(store, code, now);
    }));
    match result {
        Ok(()) => { store.bg.beta_fail_at.lock().unwrap().remove(code); }
        Err(_) => {
            store.bg.beta_fail_at.lock().unwrap()
                .insert(code.to_string(), now as f64);
            store.writer.log_error("beta",
                &format!("{code}: panic"), now as f64);
        }
    }
    store.bg.beta_running.lock().unwrap().remove(code);
    true
}

/// _ensure_beta: schedule background compute when missing/stale or
/// bond proxy switched. Only when bg+write enabled (shadow safety:
/// Python always; Rust shadow must not write/double-run).
pub fn ensure_beta(store: &Store, code: &str, now: i64) {
    if !store.bg.enabled || !store.writer.enabled() { return; }
    let ftype = store.ftype_cached(code);
    if is_bond_proxy_ftype(ftype.as_deref()) {
        let row = beta_stored(store, "fund_bond_beta", code);
        if let Some(ts) = row.as_ref().and_then(|r| r.updated_at) {
            if now as f64 - ts < BETA_TTL {
                let fitted = row.as_ref()
                    .and_then(|r| r.proxy_code.clone());
                let sel = bond_selection_cached(store, code);
                let chain = matches!(
                    (fitted.as_deref(), sel.as_str()),
                    (Some("511200"), "511030") | (Some("511030"), "511200"));
                if fitted.is_none()
                    || fitted.as_deref() == Some(sel.as_str()) || chain {
                    return;
                }
            }
        }
    } else {
        let ts = beta_stored(store, "fund_beta", code)
            .and_then(|r| r.updated_at);
        if let Some(ts) = ts {
            if now as f64 - ts < BETA_TTL { return; }
        }
    }
    if store.bg.beta_fail_at.lock().unwrap().get(code)
        .map(|t| now as f64 - t < 600.0).unwrap_or(false) {
        return;
    }
    {
        let running = store.bg.beta_running.lock().unwrap();
        if running.contains(code) { return; }
        // Don't queue unbounded threads behind the compute cap;
        // estimates warm re-triggers stale codes later.
        if running.len() >= 8 { return; }
    }
    let store = store.clone();
    let code = code.to_string();
    std::thread::spawn(move || {
        compute_beta_guarded(&store, &code, crate::now_epoch());
    });
}

/// Daily 15:35 recalibration body (watchlist union holdings).
/// Serial per fund; holds the peak gate so the 16:30 barometer
/// collection cannot overlap it, then returns freed memory.
pub fn beta_daily_once(store: &Store, now: i64) -> Value {
    let _peak = store.bg.peak_gate.lock().unwrap();
    let codes: Vec<String> = store.query_map(
        "SELECT fund_code FROM user_funds UNION \
         SELECT fund_code FROM user_holdings", &[],
        |r| r.get::<_, String>(0));
    let mut done = 0;
    for code in &codes {
        if compute_beta_guarded(store, code, now) { done += 1; }
    }
    store.bg.wstat("beta", Some(now as f64),
        Some(format!("daily recalibration for {} funds", codes.len())), None);
    drop(_peak);
    crate::workers::reclaim_memory();
    json!({"codes": codes.len(), "computed": done})
}

pub fn beta_expired_codes(store: &Store, limit: usize, now: i64)
    -> (Vec<String>, usize) {
    let rows: Vec<String> = store.query_map(
        "SELECT b.fund_code FROM fund_beta b \
         LEFT JOIN (SELECT DISTINCT fund_code FROM user_funds) w \
         ON w.fund_code=b.fund_code \
         WHERE typeof(b.updated_at) NOT IN ('integer','real') \
         OR b.updated_at<=0 \
         ORDER BY (w.fund_code IS NULL), b.fund_code", &[],
        |r| r.get::<_, String>(0));
    let total = rows.len();
    let mut runnable = Vec::new();
    for code in rows {
        if store.bg.beta_fail_at.lock().unwrap().get(&code)
            .map(|t| now as f64 - t < 600.0).unwrap_or(false) {
            continue;
        }
        if store.bg.beta_running.lock().unwrap().contains(&code) {
            continue;
        }
        runnable.push(code);
    }
    runnable.truncate(limit);
    (runnable, total)
}
fn structurally_unquotable(store: &Store, code: &str, now: i64) -> bool {
    let hold = store.holdings_for(code, now);
    let coverage: f64 = hold.holdings.iter().map(|h| h.weight).sum();
    if coverage <= 0.0 { return false; }
    let mut quotable = 0.0;
    for h in &hold.holdings {
        let c = h.code.trim().to_ascii_uppercase();
        let digits56 = (c.len() == 5 || c.len() == 6)
            && c.bytes().all(|b| b.is_ascii_digit());
        let ticker = !c.is_empty()
            && c.chars().next().unwrap().is_ascii_alphabetic()
            && c.chars().all(|ch| ch.is_ascii_alphanumeric()
                || ch == '.' || ch == '-');
        let isin_jp_kr_tw = c.len() == 12
            && ["JP", "KR", "TW"].contains(&&c[..2]);
        if digits56 || ticker || isin_jp_kr_tw {
            quotable += h.weight;
        }
    }
    quotable < 0.5 * coverage
}
pub fn beta_backfill_one(store: &Store, code: &str, now: i64) -> bool {
    {
        let mut running = store.bg.beta_running.lock().unwrap();
        if !running.insert(code.to_string()) { return false; }
    }
    let _slot = store.bg.acquire_beta_slot();
    let old = beta_stored(store, "fund_beta", code);
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        compute_fund_beta(store, code, now);
    }));
    let ok = match result {
        Err(_) => {
            store.bg.beta_fail_at.lock().unwrap()
                .insert(code.to_string(), now as f64);
            store.writer.log_error("beta-backfill",
                &format!("{code}: panic"), now as f64);
            false
        }
        Ok(()) => {
            let new = beta_stored(store, "fund_beta", code);
            let clobbered = new.as_ref().map(|r| r.n == 0).unwrap_or(false)
                && old.as_ref().map(|r| r.n > 0).unwrap_or(false);
            if clobbered {
                let ftype = store.ftype_cached(code).unwrap_or_default();
                if is_mrf_code(code) || ftype.contains("货币")
                    || is_bond_proxy_ftype(Some(&ftype)) {
                    store.bg.beta_fail_at.lock().unwrap().remove(code);
                    true
                } else {
                    let structural =
                        structurally_unquotable(store, code, now);
                    let old = old.unwrap();
                    let updated = if structural { now as f64 } else { 0.0 };
                    store.writer.with_conn("fund_beta restore", |conn| {
                        conn.execute(
                            "UPDATE fund_beta SET alpha=?1,beta=?2,n=?3,\
                             mae_raw=?4,mae_cal=?5,updated_at=?6 \
                             WHERE fund_code=?7",
                            rusqlite::params![old.alpha, old.beta, old.n,
                                old.mae_raw, old.mae_cal, updated, code])
                    });
                    if structural {
                        store.bg.beta_fail_at.lock().unwrap().remove(code);
                        true
                    } else {
                        store.bg.beta_fail_at.lock().unwrap()
                            .insert(code.to_string(), now as f64);
                        false
                    }
                }
            } else {
                store.bg.beta_fail_at.lock().unwrap().remove(code);
                true
            }
        }
    };
    store.bg.beta_running.lock().unwrap().remove(code);
    ok
}
/// _beta_backfill_once: batch <=60, concurrency 2. Defers while a
/// peak job (beta daily / barometer) holds the gate instead of
/// stacking buffers on top of it; the loop retries in 300s.
pub fn beta_backfill_once(store: &Store, limit: usize, now: i64) -> Value {
    let Ok(_peak) = store.bg.peak_gate.try_lock() else {
        let (_, remaining) = beta_expired_codes(store, 0, now);
        return json!({"processed": 0, "ok": 0, "failed": 0,
                      "remaining": remaining, "deferred": true});
    };
    let (codes, remaining) = beta_expired_codes(store, limit, now);
    let mut ok = 0usize;
    if !codes.is_empty() {
        // two worker threads pulling from the batch (semaphore=2)
        let queue = std::sync::Arc::new(std::sync::Mutex::new(
            std::collections::VecDeque::from(codes.clone())));
        let ok_count = std::sync::Arc::new(std::sync::Mutex::new(0usize));
        let mut handles = Vec::new();
        for _ in 0..2 {
            let (store, queue, ok_count) =
                (store.clone(), queue.clone(), ok_count.clone());
            handles.push(std::thread::spawn(move || loop {
                let code = queue.lock().unwrap().pop_front();
                match code {
                    Some(code) => {
                        if beta_backfill_one(&store, &code, now) {
                            *ok_count.lock().unwrap() += 1;
                        }
                    }
                    None => break,
                }
            }));
        }
        for h in handles { let _ = h.join(); }
        ok = *ok_count.lock().unwrap();
    }
    let processed = codes.len();
    let (_, remaining_after) = if processed > 0 {
        beta_expired_codes(store, 0, now)
    } else { (Vec::new(), remaining) };
    let stats = json!({"processed": processed, "ok": ok,
        "failed": processed - ok, "remaining": remaining_after});
    store.bg.wstat("beta_backfill", Some(now as f64),
        Some(format!("processed={processed} ok={ok} failed={} remaining={remaining_after}",
            processed - ok)), None);
    drop(_peak);
    if processed > 0 { crate::workers::reclaim_memory(); }
    stats
}

/// drift_rows pure port.
pub fn drift_rows(beta_by_code: &HashMap<String, BetaStored>,
                  names: &[(String, String)], threshold: f64) -> Vec<Value> {
    let mut rows: Vec<Value> = Vec::new();
    for (code, name) in names {
        let beta = beta_by_code.get(code);
        let mae_cal = beta.and_then(|b| b.mae_cal);
        let mae_raw = beta.and_then(|b| b.mae_raw);
        let mae = mae_cal.or(mae_raw);
        let n = beta.map(|b| b.n).unwrap_or(0);
        if mae.is_none() || n <= 0 {
            rows.push(json!({"fund_code": code, "fund_name": name,
                "mae": null, "mae_raw": mae_raw, "mae_cal": mae_cal,
                "n": n, "window_days": 60, "over_threshold": false,
                "status": "unknown"}));
        } else {
            let mae = mae.unwrap();
            rows.push(json!({"fund_code": code, "fund_name": name,
                "mae": py_round(mae, 2),
                "mae_raw": mae_raw.map(|v| py_round(v, 2)),
                "mae_cal": mae_cal.map(|v| py_round(v, 2)),
                "n": n, "window_days": 60,
                "over_threshold": mae > threshold,
                "status": if mae > threshold { "over" } else { "ok" }}));
        }
    }
    rows.sort_by(|a, b| {
        let key = |r: &Value| (r["status"] != "over",
            r["mae"].is_null(), -(r["mae"].as_f64().unwrap_or(0.0)));
        key(a).partial_cmp(&key(b)).unwrap_or(std::cmp::Ordering::Equal)
    });
    rows
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn daily_and_adjusted() {
        let mut closes = BTreeMap::new();
        closes.insert("2026-12-22".into(), 100.0);
        closes.insert("2026-12-23".into(), 101.0);
        closes.insert("2026-12-24".into(), 99.99);
        let ch = daily_changes(&closes);
        assert!((ch["2026-12-23"] - 1.0).abs() < 1e-9);
        assert!((ch["2026-12-24"] + 1.0).abs() < 1e-9);
        // dividend: nav 1.0 -> 0.9 + div 0.1 = adj flat
        let hist = vec![
            ("2026-12-23".into(), 0.9, Some(-10.0), Some(0.1)),
            ("2026-12-22".into(), 1.0, Some(0.0), Some(0.0))];
        let adj = adjusted_nav_series(&hist);
        assert!((adj[1].1 - 1.0).abs() < 1e-9);
    }
    #[test]
    fn tencent_and_yahoo_parse() {
        let data: Value = serde_json::from_str(
            r#"{"data":{"sh600519":{"qfqday":[["2026-12-23","1","101"],["2026-12-24","1","102"]]}}}"#).unwrap();
        let out = parse_tencent_daily(&data, "sh600519");
        assert_eq!(out["2026-12-24"], 102.0);
        let y: Value = serde_json::from_str(
            r#"{"chart":{"result":[{"timestamp":[0,86400],"indicators":{"quote":[{"close":[10,null]}],"adjclose":[{"adjclose":[9,9.9]}]}}]}}"#).unwrap();
        let out = parse_yahoo_daily(&y, 8);
        assert_eq!(out.len(), 2);
        assert!(out.values().any(|v| *v == 9.9));
    }
    #[test]
    fn drift_sort() {
        let mut beta = HashMap::new();
        beta.insert("000001".into(), BetaStored { alpha: None, beta: None,
            n: 60, mae_raw: Some(2.0), mae_cal: Some(1.5),
            proxy_code: None, updated_at: Some(1.0) });
        beta.insert("000002".into(), BetaStored { alpha: None, beta: None,
            n: 0, mae_raw: None, mae_cal: None,
            proxy_code: None, updated_at: Some(1.0) });
        let rows = drift_rows(&beta, &[
            ("000002".into(), "b".into()), ("000001".into(), "a".into())], 1.0);
        assert_eq!(rows[0]["status"], "over");
        assert_eq!(rows[1]["status"], "unknown");
    }

    #[test]
    fn backfill_round_fixture() {
        // temp DB + fixture lsjz + seeded daily closes: one expired
        // fund_beta row recomputes offline, marker clears.
        use std::sync::Arc;
        let path = std::env::temp_dir().join(format!(
            "fund-beta-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let path = path.to_string_lossy().to_string();
        let now = epoch_at(DateTime {
            date: Date { y: 2026, m: 12, d: 24 },
            hour: 17, min: 0, sec: 0 }, 8);
        // 70 trading-ish days ending 2026-12-24, stock +1%/day wiggle
        let mut dates = Vec::new();
        let mut d = Date { y: 2026, m: 12, d: 24 };
        while dates.len() < 70 {
            if d.weekday() < 5 { dates.push(d); }
            d = d.add(-1);
        }
        dates.reverse();
        let closes: Vec<f64> = (0..70).map(|i|
            100.0 * (1.0 + 0.01 * ((i % 5) as f64 - 2.0))).collect();
        // lsjz pages (newest first, 20/page): official = 0.9*stock chg
        let mut items: Vec<Value> = Vec::new();
        for i in (1..70).rev() {
            let chg = (closes[i] / closes[i - 1] - 1.0) * 100.0;
            items.push(json!({"FSRQ": dates[i].iso(),
                "DWJZ": "1.0000",
                "JZZZL": format!("{:.2}", chg * 0.9)}));
        }
        let mut routes = Vec::new();
        for page in 1..=4usize {
            let chunk: Vec<Value> = items.iter()
                .skip((page - 1) * 20).take(20).cloned().collect();
            routes.push((format!("pageIndex={page}&"),
                200u16,
                json!({"Data": {"LSJZList": chunk}}).to_string()
                    .into_bytes()));
        }
        let store = Store {
            db_path: Arc::new(path.clone()),
            client: Arc::new(crate::upstream::UpstreamClient::new(
                Box::new(crate::upstream::FixtureTransport::new(routes)))),
            caches: Arc::new(crate::store::Caches::default()),
            writer: Arc::new(crate::writeback::DbWriter::new(&path, true)),
            bg: Arc::new(crate::workers::BgState::new(true)),
        };
        let conn = rusqlite::Connection::open(&path).unwrap();
        conn.execute_batch(
            "CREATE TABLE user_funds(id INTEGER PRIMARY KEY, user_id INTEGER,\
             fund_code TEXT, fund_name TEXT);
             CREATE TABLE holdings_cache(fund_code TEXT PRIMARY KEY,\
             holdings_json TEXT, report_label TEXT, report_date TEXT,\
             source TEXT, fetched_at REAL);
             CREATE TABLE fund_type_cache(fund_code TEXT PRIMARY KEY,\
             ftype TEXT, fetched_at REAL);
             INSERT INTO user_funds VALUES(1,1,'000001','测试股票基金');")
            .unwrap();
        crate::writeback::ensure_cache_schema(&conn);
        conn.execute("INSERT INTO holdings_cache VALUES('000001',?1,\
            '2026年三季报','2026-09-30',NULL,?2)",
            rusqlite::params![
                r#"[{"code":"600519","name":"茅台","weight":90.0}]"#,
                now as f64]).unwrap();
        conn.execute("INSERT INTO fund_type_cache VALUES\
            ('000001','股票型',?1)", [now as f64]).unwrap();
        conn.execute("INSERT INTO fund_beta(fund_code,alpha,beta,n,\
            mae_raw,mae_cal,updated_at) VALUES('000001',0,1,0,NULL,NULL,0)",
            []).unwrap();
        for (dt, c) in dates.iter().zip(closes.iter()) {
            conn.execute("INSERT INTO stock_daily_cache \
                VALUES('1.600519',?1,?2,?3)",
                rusqlite::params![dt.iso(), c, now as f64]).unwrap();
        }
        drop(conn);
        let stats = beta_backfill_once(&store, 60, now);
        assert_eq!(stats["processed"], 1, "{stats}");
        assert_eq!(stats["remaining"], 0, "{stats}");
        let row = beta_stored(&store, "fund_beta", "000001").unwrap();
        assert!(row.n >= 20, "n={}", row.n);
        assert!(row.beta.unwrap() > 0.5 && row.beta.unwrap() < 1.5);
        assert!(row.updated_at.unwrap() > 0.0);
        let _ = std::fs::remove_file(&path);
    }
}

