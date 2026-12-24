//! Ranking boards full compute + prewarm queue (phase 3 block 3).
//! Ports fetch_returns_all/fetch_qdii_rows/compute_qdii_us/
//! compute_vol2/_prewarm_* from app.py. Flow boards stay in flow.rs.
use crate::beta::*;
use crate::bond::is_bond_proxy_ftype;
use crate::fetchers::fetch_pingzhong;
use crate::quotes::fnum;
use crate::timeutil::py_round;
use crate::store::Store;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

pub const RANK_REF: &str = "https://fund.eastmoney.com/data/fundranking.html";
pub const PERIOD_FIELDS: &[(&str, &str)] = &[
    ("daily", "daily"), ("1w", "w1"), ("1m", "m1"), ("3m", "m3"),
    ("6m", "m6"), ("1y", "y1"), ("ytd", "ytd"),
];
pub const VOL_WINDOWS: &[(&str, usize, usize)] = &[
    ("1m", 20, 15), ("3m", 60, 40), ("6m", 120, 80), ("1y", 250, 120),
];

pub fn parse_rank_rows(text: &str) -> Vec<Value> {
    let mut rows = Vec::new();
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'"' {
            if let Some(end) = text[i + 1..].find('"') {
                let inner = &text[i + 1..i + 1 + end];
                let head_ok = inner.len() > 7
                    && inner[..6].bytes().all(|b| b.is_ascii_digit())
                    && inner.as_bytes()[6] == b',';
                if head_ok {
                    let f: Vec<&str> = inner.split(',').collect();
                    if f.len() >= 16 {
                        let num = |s: &str| s.parse::<f64>()
                            .map(|v| json!(v)).unwrap_or(Value::Null);
                        rows.push(json!({
                            "code": f[0], "name": f[1], "date": f[3],
                            "nav": num(f[4]), "daily": num(f[6]),
                            "w1": num(f[7]), "m1": num(f[8]),
                            "m3": num(f[9]), "m6": num(f[10]),
                            "y1": num(f[11]), "ytd": num(f[14]),
                        }));
                    }
                }
                i += end + 2;
                continue;
            }
        }
        i += 1;
    }
    rows
}
fn rankhandler_page(store: &Store, ft: &str, page: usize, pn: usize,
                    timeout: f64, now: i64) -> Option<String> {
    let url = format!("https://fund.eastmoney.com/data/rankhandler.aspx?op=ph&dt=kf&ft={ft}&rs=&gs=0&sc=zzf&st=desc&sd=&ed=&qdii=&tabSubtype=,,,,,&pi={page}&pn={pn}&dx=1&v=0.123456");
    for _ in 0..2 {
        if let Ok(resp) = store.client.get(&url, Some(RANK_REF), timeout,
                                           &[], now as f64) {
            return Some(resp.text());
        }
    }
    None
}
pub fn fetch_returns_all(store: &Store, ft: &str, now: i64)
    -> Result<Vec<Value>, String> {
    let first = rankhandler_page(store, ft, 1, 5000, 60.0, now)
        .filter(|t| !t.is_empty())
        .ok_or_else(|| "empty rank data".to_string())?;
    let total: usize = {
        let mut total = 5000usize;
        if let Some(pos) = first.find("allRecords:") {
            let rest = &first[pos + 11..];
            let digits: String = rest.chars()
                .take_while(|c| c.is_ascii_digit()).collect();
            if let Ok(n) = digits.parse() { total = n; }
        }
        total
    };
    let pages = ((total as f64) / 5000.0).ceil().max(1.0) as usize;
    let mut texts = vec![first];
    if pages > 1 {
        // parallel later pages; failures skipped (partial board)
        let mut handles = Vec::new();
        for p in 2..=pages {
            let store = store.clone();
            let ft = ft.to_string();
            handles.push(std::thread::spawn(move || {
                rankhandler_page(&store, &ft, p, 5000, 60.0, now)
            }));
        }
        for h in handles {
            if let Ok(Some(t)) = h.join() {
                if !t.is_empty() { texts.push(t); }
            }
        }
    }
    let mut rows = Vec::new();
    for t in &texts { rows.extend(parse_rank_rows(t)); }
    if rows.is_empty() {
        return Err("empty rank data".into());
    }
    Ok(rows)
}
pub fn compute_returns_payload(store: &Store, cat: &str, now: i64,
                               now_iso: &str) -> Result<Value, String> {
    let rows = fetch_returns_all(store, cat, now)?;
    Ok(json!({"rows": rows, "updated_at": now_iso, "cat": cat}))
}
fn fetch_qdii_rows(store: &Store, now: i64) -> Result<Vec<Value>, String> {
    for _ in 0..2 {
        if let Some(text) = rankhandler_page(store, "qdii", 1, 500, 30.0, now) {
            let rows = parse_rank_rows(&text);
            if !rows.is_empty() { return Ok(rows); }
        }
    }
    Err("empty qdii data".into())
}
pub fn is_us_holding(code: &str,
                     market_map: &HashMap<String, Option<String>>) -> bool {
    let c = code.trim().to_ascii_uppercase();
    if c.len() == 12 && c[..2].bytes().all(|b| b.is_ascii_alphabetic())
        && c.bytes().all(|b| b.is_ascii_alphanumeric())
        && c.bytes().last().map(|b| b.is_ascii_digit()).unwrap_or(false) {
        return &c[..2] == "US";
    }
    if (c.len() == 5 || c.len() == 6)
        && c.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    if !c.is_empty() && c.chars().next().unwrap().is_ascii_alphabetic()
        && c.chars().all(|ch| ch.is_ascii_alphabetic()
            || ch == '.' || ch == '-') {
        return matches!(market_map.get(&c).and_then(|v| v.as_deref()),
                        Some("105") | Some("106") | Some("107"));
    }
    false
}
pub fn compute_qdii_us(store: &Store, now: i64, now_iso: &str)
    -> Result<Value, String> {
    let qdii = fetch_qdii_rows(store, now)?;
    let total = qdii.len();
    let queue = std::sync::Arc::new(std::sync::Mutex::new(
        std::collections::VecDeque::from(qdii)));
    let results = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let mut handles = Vec::new();
    for _ in 0..5 {
        let (store, queue, results) =
            (store.clone(), queue.clone(), results.clone());
        handles.push(std::thread::spawn(move || loop {
            let row = queue.lock().unwrap().pop_front();
            let Some(r) = row else { break };
            let code = r["code"].as_str().unwrap_or("").to_string();
            let hold = store.holdings_for(&code, now);
            let mmap = store.market_map_for(&code, now);
            let total_w: f64 = hold.holdings.iter().map(|h| h.weight).sum();
            let item = if hold.holdings.is_empty() || total_w <= 0.0 {
                None
            } else if total_w < 5.0 {
                Some(json!({"_low_coverage": true}))
            } else if mmap.is_none() {
                None
            } else {
                let mmap = mmap.unwrap();
                let us_w: f64 = hold.holdings.iter()
                    .filter(|h| is_us_holding(&h.code, &mmap))
                    .map(|h| h.weight).sum();
                Some(json!({"code": r["code"], "name": r["name"],
                    "us_pct": py_round(us_w, 1),
                    "coverage": py_round(total_w, 2),
                    "y1": r["y1"], "report_label": hold.report_label}))
            };
            if let Some(item) = item {
                results.lock().unwrap().push(item);
            }
        }));
    }
    for h in handles { let _ = h.join(); }
    let results = results.lock().unwrap().clone();
    let excluded = results.iter()
        .filter(|x| x.get("_low_coverage").is_some()).count();
    let mut items: Vec<Value> = results.into_iter()
        .filter(|x| x.get("_low_coverage").is_none()).collect();
    items.sort_by(|a, b| b["us_pct"].as_f64().unwrap_or(0.0)
        .partial_cmp(&a["us_pct"].as_f64().unwrap_or(0.0)).unwrap());
    items.truncate(30);
    Ok(json!({"updated_at": now_iso, "total": total,
              "excluded_low_coverage": excluded, "items": items}))
}

// ---------------- vol ----------------
fn vol_windows(rets: &[f64], navs: &[f64]) -> Option<Map<String, Value>> {
    let mut out = Map::new();
    for (label, n, min_rets) in VOL_WINDOWS {
        let rs = &rets[rets.len().saturating_sub(*n)..];
        let nv = &navs[navs.len().saturating_sub(n + 1)..];
        if rs.len() < *min_rets || nv.len() < 2 || nv[0] == 0.0 {
            continue;
        }
        let mean = rs.iter().sum::<f64>() / rs.len() as f64;
        let var = rs.iter().map(|x| (x - mean).powi(2)).sum::<f64>()
            / (rs.len() - 1) as f64;
        let vol = py_round(var.sqrt() * 250f64.sqrt(), 2);
        let ret = py_round((nv[nv.len() - 1] / nv[0] - 1.0) * 100.0, 2);
        let ratio = if vol > 0.0 {
            json!(py_round(ret / vol, 2)) } else { Value::Null };
        out.insert(label.to_string(), json!({
            "ret": ret, "vol": vol, "ratio": ratio, "points": rs.len()}));
    }
    if out.is_empty() { None } else { Some(out) }
}
pub fn vol_windows_from_hist(
    hist: &[(String, f64, Option<f64>, Option<f64>)])
    -> Option<Map<String, Value>> {
    let adj: Vec<f64> = adjusted_nav_series(hist)
        .into_iter().map(|(_, a)| a).collect();
    if adj.len() < 2 || adj.iter().any(|a| *a == 0.0) {
        return None;
    }
    let rets: Vec<f64> = adj.windows(2)
        .map(|w| (w[1] / w[0] - 1.0) * 100.0).collect();
    vol_windows(&rets, &adj)
}
pub fn parse_vol_windows(text: &str) -> Option<Map<String, Value>> {
    let start = text.find("Data_netWorthTrend")?;
    let rest = &text[start..];
    let lb = rest.find('[')?;
    let end = rest[lb..].find("];")?;
    let trend: Vec<Value> = serde_json::from_str(&rest[lb..lb + end + 1])
        .ok()?;
    let rets: Vec<f64> = trend.iter()
        .filter_map(|p| fnum(p.get("equityReturn"))).collect();
    let navs: Vec<f64> = trend.iter()
        .filter_map(|p| fnum(p.get("y"))).collect();
    vol_windows(&rets, &navs)
}
fn fetch_vol_windows(store: &Store, code: &str, now: i64)
    -> Option<Map<String, Value>> {
    let hist = fetch_nav_history_detail(store, code, 300, now);
    if !hist.is_empty() {
        if let Some(mut w) = vol_windows_from_hist(&hist) {
            for v in w.values_mut() {
                v["adjusted"] = json!(true);
            }
            return Some(w);
        }
    }
    let text = fetch_pingzhong(&store.client, code, now)?;
    let mut w = parse_vol_windows(&text)?;
    for v in w.values_mut() {
        v["adjusted"] = json!(false);
    }
    Some(w)
}
pub fn compute_vol2(store: &Store, cat: &str, now: i64, now_iso: &str)
    -> Result<Value, String> {
    // returns payload: fresh cache or compute (Python _get_or_compute)
    let ret_key = if cat == "all" { "returns_all".to_string() }
        else { format!("returns_{cat}") };
    let cached = store.query_one(
        "SELECT payload,fetched_at FROM rank_cache WHERE key=?1",
        &[&ret_key.as_str()], |r| Ok((r.get::<_, String>(0)?,
                                      r.get::<_, String>(1)?)));
    let rows: Vec<Value> = match cached {
        Some((payload, fetched)) if crate::auth::parse_iso(&fetched)
            .map(|t| now as f64 - t < 12.0 * 3600.0).unwrap_or(false) => {
            // Move rows out of the parsed payload (no deep clone).
            match serde_json::from_str::<Value>(&payload) {
                Ok(Value::Object(mut m)) => match m.remove("rows") {
                    Some(Value::Array(rows)) => rows,
                    _ => Vec::new(),
                },
                _ => Vec::new(),
            }
        }
        _ => {
            let payload = compute_returns_payload(store, cat, now, now_iso)?;
            store.writer.rank_cache(&ret_key, &payload, now_iso);
            payload["rows"].as_array().cloned().unwrap_or_default()
        }
    };
    let mut pool: Vec<(String, Value, Vec<String>)> = Vec::new();
    let mut index: HashMap<String, usize> = HashMap::new();
    for (period, field) in PERIOD_FIELDS {
        // Sort references; deep-cloning all rows x7 periods was
        // ~7x the payload size in transient heap.
        let mut sorted: Vec<&Value> = rows.iter().collect();
        sorted.sort_by(|a, b| {
            let ka = (a[field].is_null(), -(a[field].as_f64().unwrap_or(0.0)));
            let kb = (b[field].is_null(), -(b[field].as_f64().unwrap_or(0.0)));
            ka.partial_cmp(&kb).unwrap_or(std::cmp::Ordering::Equal)
        });
        for r in sorted.into_iter().take(30) {
            let code = r["code"].as_str().unwrap_or("").to_string();
            if code.is_empty() { continue; }
            match index.get(&code) {
                Some(&i) => pool[i].2.push(period.to_string()),
                None => {
                    index.insert(code.clone(), pool.len());
                    pool.push((code, (*r).clone(), vec![period.to_string()]));
                }
            }
        }
    }
    let pool_size = pool.len();
    let queue = std::sync::Arc::new(std::sync::Mutex::new(
        std::collections::VecDeque::from(pool)));
    let items = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let mut handles = Vec::new();
    for _ in 0..5 {
        let (store, queue, items) =
            (store.clone(), queue.clone(), items.clone());
        handles.push(std::thread::spawn(move || loop {
            let entry = queue.lock().unwrap().pop_front();
            let Some((code, r, periods_hit)) = entry else { break };
            if let Some(w) = fetch_vol_windows(&store, &code, now) {
                let adjusted = w.values().next()
                    .and_then(|v| v["adjusted"].as_bool()).unwrap_or(true);
                items.lock().unwrap().push(json!({
                    "code": code, "name": r["name"], "w": w,
                    "y1": r["y1"], "periods_hit": periods_hit,
                    "adjusted": adjusted}));
            }
        }));
    }
    for h in handles { let _ = h.join(); }
    let items = items.lock().unwrap().clone();
    Ok(json!({"updated_at": now_iso, "cat": cat, "total": pool_size,
              "pool_size": pool_size, "items": items}))
}

/// Board compute dispatch by rank_cache key.
pub fn compute_board(store: &Store, key: &str, now: i64, now_iso: &str)
    -> Result<Value, String> {
    if let Some(cat) = key.strip_prefix("returns_") {
        let cat = if cat == "all" { "all" } else { cat };
        return compute_returns_payload(store, cat, now, now_iso);
    }
    if key == "qdii_us_v3" {
        return compute_qdii_us(store, now, now_iso);
    }
    if key == "vol3_top" {
        return compute_vol2(store, "all", now, now_iso);
    }
    if let Some(cat) = key.strip_prefix("vol3_") {
        return compute_vol2(store, cat, now, now_iso);
    }
    match key {
        "sector_flow" => crate::flow::compute_sector_flow(
            &store.client, "industry", now, now_iso),
        "sector_flow_concept" => crate::flow::compute_sector_flow(
            &store.client, "concept", now, now_iso),
        "stock_flow" => crate::flow::compute_stock_flow(
            &store.client, now, now_iso),
        _ => Err(format!("unknown board {key}")),
    }
}
pub fn board_ttl(key: &str) -> Option<i64> {
    if key.starts_with("returns_") { Some(12 * 3600) }
    else if key.starts_with("vol3_") { Some(24 * 3600) }
    else if key == "qdii_us_v3" { Some(7 * 86400) }
    else if key == "sector_flow" || key == "sector_flow_concept" { Some(60) }
    else if key == "stock_flow" { Some(300) }
    else { None }
}
pub const HOURLY_BOARDS: &[(&str, i64)] = &[
    ("returns_all", 12 * 3600), ("vol3_top", 24 * 3600),
    ("qdii_us_v3", 7 * 86400), ("sector_flow", 60),
    ("sector_flow_concept", 60), ("stock_flow", 300),
];

/// One board warm: fresh skips; stale/missing computes + rank_cache
/// write-back; failure keeps stale. "fresh"|"done"|"stale"|"failed"|
/// "computing".
pub fn board_warm_one(store: &Store, key: &str, ttl: i64, now: i64)
    -> &'static str {
    board_warm_one_src(store, key, ttl, now, "rank")
}
/// source_prefix: "rank" on-demand (Python _board_payload),
/// "rank-warm" hourly loop (Python _rank_warm_loop).
pub fn board_warm_one_src(store: &Store, key: &str, ttl: i64, now: i64,
                          source_prefix: &str) -> &'static str {
    let fetched = store.query_one(
        "SELECT fetched_at FROM rank_cache WHERE key=?1", &[&key],
        |r| r.get::<_, String>(0));
    if let Some(f) = &fetched {
        if crate::auth::parse_iso(f)
            .map(|t| now as f64 - t < ttl as f64).unwrap_or(false) {
            return "fresh";
        }
    }
    if !store.bg.rank_try_begin(key) { return "computing"; }
    let now_iso = crate::auth::iso_of_epoch(now as f64);
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        compute_board(store, key, now, &now_iso)
    }));
    store.bg.set_rank_computing(key, false);
    match result {
        Ok(Ok(payload)) => {
            store.writer.rank_cache(key, &payload, &now_iso);
            "done"
        }
        Ok(Err(e)) => {
            store.writer.log_error(&format!("{source_prefix}:{key}"),
                &format!("background compute failed: {e}"), now as f64);
            if fetched.is_some() { "stale" } else { "failed" }
        }
        Err(_) => {
            store.writer.log_error(&format!("{source_prefix}:{key}"),
                "background compute failed: panic", now as f64);
            if fetched.is_some() { "stale" } else { "failed" }
        }
    }
}
pub fn rank_warm_all_once(store: &Store, now: i64) -> Value {
    let mut out = Map::new();
    for (key, ttl) in HOURLY_BOARDS {
        out.insert(key.to_string(),
                   json!(board_warm_one_src(store, key, *ttl, now, "rank-warm")));
    }
    Value::Object(out)
}

// ---------------- prewarm ----------------
pub fn prewarm_enabled() -> bool {
    std::env::var("PREWARM_ENABLED").map(|v| v != "0").unwrap_or(true)
}
pub fn prewarm_per_min() -> f64 {
    std::env::var("PREWARM_PER_MIN").ok()
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| *v > 0.0).unwrap_or(1.0)
}
pub fn prewarm_pool_codes(store: &Store) -> HashSet<String> {
    let mut codes: HashSet<String> = store.query_map(
        "SELECT DISTINCT fund_code FROM user_funds", &[],
        |r| r.get::<_, String>(0)).into_iter().collect();
    let rows = store.query_map(
        "SELECT key,payload FROM rank_cache", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)));
    for (key, payload) in rows {
        let Ok(payload) = serde_json::from_str::<Value>(&payload) else {
            continue };
        if key.starts_with("returns_") {
            let empty: Vec<Value> = Vec::new();
            let all = payload["rows"].as_array().unwrap_or(&empty);
            for (_, field) in PERIOD_FIELDS {
                let mut sorted: Vec<&Value> = all.iter().collect();
                sorted.sort_by(|a, b| {
                    let ka = (a[field].is_null(),
                              -(a[field].as_f64().unwrap_or(0.0)));
                    let kb = (b[field].is_null(),
                              -(b[field].as_f64().unwrap_or(0.0)));
                    ka.partial_cmp(&kb).unwrap_or(std::cmp::Ordering::Equal)
                });
                for r in sorted.into_iter().take(30) {
                    if let Some(c) = r["code"].as_str() {
                        codes.insert(c.to_string());
                    }
                }
            }
        } else if key.starts_with("vol3_") || key == "qdii_us_v3" {
            for item in payload["items"].as_array().cloned().unwrap_or_default() {
                if let Some(c) = item["code"].as_str() {
                    codes.insert(c.to_string());
                }
            }
        }
    }
    codes
}
pub fn prewarm_sync_pool(store: &Store, now: i64) -> usize {
    let codes = prewarm_pool_codes(store);
    if codes.is_empty() { return 0; }
    let have: HashSet<String> = store.query_map(
        "SELECT fund_code FROM prewarm_queue", &[],
        |r| r.get::<_, String>(0)).into_iter().collect();
    let new: Vec<&String> = codes.iter().filter(|c| !have.contains(*c))
        .collect();
    let n = new.len();
    store.writer.with_conn("prewarm sync", |conn| {
        for c in &new {
            conn.execute(
                "INSERT OR IGNORE INTO prewarm_queue(fund_code,status,\
                 priority,attempts,updated_at) VALUES(?1,'pending',0,0,?2)",
                rusqlite::params![c, now as f64])?;
        }
        conn.execute(
            "UPDATE prewarm_queue SET priority=0 WHERE priority=1 \
             AND status='pending' AND fund_code NOT IN \
             (SELECT fund_code FROM user_funds)", [])
    });
    n
}
pub fn prewarm_counts(store: &Store) -> Value {
    let rows = store.query_map(
        "SELECT status,COUNT(*) FROM prewarm_queue GROUP BY status", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)));
    let (mut done, mut pending, mut failed) = (0i64, 0i64, 0i64);
    for (s, n) in rows {
        match s.as_str() {
            "done" => done = n, "pending" => pending = n,
            "failed" => failed = n, _ => {}
        }
    }
    json!({"done": done, "pending": pending, "failed": failed,
           "total": done + pending + failed})
}
pub fn prewarm_next_code(store: &Store, now: i64) -> Option<String> {
    let rows = store.query_map(
        "SELECT fund_code,status,attempts,updated_at FROM prewarm_queue \
         WHERE status IN ('pending','failed') \
         ORDER BY priority DESC,attempts ASC,updated_at ASC", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, i64>(2)?, r.get::<_, f64>(3)?)));
    for (code, status, attempts, updated) in rows {
        if status == "failed" {
            if now as f64 - updated >= 86400.0 { return Some(code); }
            continue;
        }
        if now as f64 - updated >= (60 * attempts).min(1800) as f64 {
            return Some(code);
        }
    }
    None
}
fn prewarm_one(store: &Store, code: &str, now: i64) -> Result<(), String> {
    let hold = store.holdings_for(code, now);
    if hold.stale && hold.holdings.is_empty() {
        return Err(format!("holdings unavailable for {code}"));
    }
    let nav = store.nav_for(code, now);
    if nav.dwjz.is_none() && store.client.enabled() {
        // Python fetch_nav raises 502 with no cache; Rust nav_for is
        // best-effort, so surface the same failure here.
        let cached = store.query_one(
            "SELECT fund_code FROM nav_cache WHERE fund_code=?1", &[&code],
            |r| r.get::<_, String>(0));
        if cached.is_none() {
            return Err(format!("nav unavailable for {code}"));
        }
    }
    let _ = store.stock_position_for(code, now);
    let ftype = store.ftype_for(code, now).unwrap_or_default();
    let coverage: f64 = hold.holdings.iter().map(|h| h.weight).sum();
    let is_bond = is_bond_proxy_ftype(Some(&ftype));
    let definitive_skip = is_mrf_code(code) || ftype.contains("货币")
        || (coverage <= 0.0 && !is_bond);
    let beta_usable = |store: &Store| -> bool {
        if is_bond {
            beta_stored(store, "fund_bond_beta", code)
                .and_then(|r| r.updated_at)
                .map(|ts| now as f64 - ts < BETA_TTL).unwrap_or(false)
        } else {
            match beta_stored(store, "fund_beta", code) {
                Some(r) => r.updated_at
                    .map(|ts| now as f64 - ts < BETA_TTL).unwrap_or(false)
                    && (r.n > 0 || definitive_skip),
                None => false,
            }
        }
    };
    if !beta_usable(store) {
        // wait for an in-flight lazy compute instead of duplicating
        for _ in 0..600 {
            if !store.bg.beta_running.lock().unwrap().contains(code) {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(500));
        }
        if !beta_usable(store) {
            let _ = compute_fund_beta(store, code, now);
        }
    }
    let mmap = store.market_map_for(code, now);
    let date_str = crate::timeutil::cn(now).date.iso();
    for h in &hold.holdings {
        if h.weight != 0.0 {
            let _ = store.holding_trends(h, mmap.as_ref(), &date_str, now);
        }
    }
    let _ = crate::market::fetch_fund_holders(store, code, now);
    if is_bond {
        if beta_stored(store, "fund_bond_beta", code).is_none() {
            return Err(format!(
                "bond beta row missing after compute for {code}"));
        }
        return Ok(());
    }
    match beta_stored(store, "fund_beta", code) {
        None => Err(format!("beta row missing after compute for {code}")),
        Some(r) if r.n == 0 && !definitive_skip =>
            Err(format!("beta pairs empty for {code} (upstream data missing?)")),
        _ => Ok(()),
    }
}
pub fn prewarm_one_guarded(store: &Store, code: &str, now: i64) {
    {
        let mut inflight = store.bg.prewarm_inflight.lock().unwrap();
        if !inflight.insert(code.to_string()) { return; }
    }
    *store.bg.prewarm_current.lock().unwrap() = Some(code.to_string());
    store.bg.wstat_current("prewarm", Some(code.to_string()));
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        prewarm_one(store, code, now)
    }));
    match result {
        Ok(Ok(())) => {
            *store.bg.prewarm_consec_fail.lock().unwrap() = 0;
            store.writer.with_conn("prewarm done", |conn| conn.execute(
                "UPDATE prewarm_queue SET status='done',updated_at=?1 \
                 WHERE fund_code=?2", rusqlite::params![now as f64, code]));
            store.bg.wstat("prewarm", Some(now as f64),
                Some(format!("done {code}")), None);
            store.bg.wstat_current("prewarm", None);
        }
        other => {
            let msg = match other {
                Ok(Err(e)) => e,
                _ => "panic".to_string(),
            };
            let consec = {
                let mut c = store.bg.prewarm_consec_fail.lock().unwrap();
                *c += 1;
                *c
            };
            store.writer.log_error("prewarm", &format!("{code}: {msg}"),
                                   now as f64);
            store.bg.wstat("prewarm", Some(now as f64),
                Some(format!("failed {code}: {msg}")), None);
            store.bg.wstat_current("prewarm", None);
            store.writer.with_conn("prewarm fail", |conn| conn.execute(
                "UPDATE prewarm_queue SET attempts=attempts+1,updated_at=?1,\
                 status=CASE WHEN attempts+1>=10 THEN 'failed' \
                 ELSE 'pending' END WHERE fund_code=?2",
                rusqlite::params![now as f64, code]));
            if consec >= 3 {
                *store.bg.prewarm_paused_until.lock().unwrap() =
                    now as f64 + 1800.0;
                *store.bg.prewarm_consec_fail.lock().unwrap() = 0;
            }
        }
    }
    *store.bg.prewarm_current.lock().unwrap() = None;
    store.bg.prewarm_inflight.lock().unwrap().remove(code);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rank_rows_parse() {
        let text = r#"var rankData={datas:["000001,基金甲,FOF,2026-12-24,1.5,,0.5,1,2,3,4,5,,,6,extra","bad"],allRecords:12345};"#;
        let rows = parse_rank_rows(text);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["code"], "000001");
        assert_eq!(rows[0]["y1"], 5.0);
        assert_eq!(rows[0]["ytd"], 6.0);
    }
    #[test]
    fn us_holding_rules() {
        let mut mmap = HashMap::new();
        mmap.insert("NVDA".into(), Some("105".into()));
        mmap.insert("ICICIBC".into(), None);
        assert!(is_us_holding("NVDA", &mmap));
        assert!(!is_us_holding("ICICIBC", &mmap));
        assert!(!is_us_holding("600519", &mmap));
        assert!(is_us_holding("US67066G1040", &mmap));
        assert!(!is_us_holding("HK00700X1014", &mmap));
    }
    #[test]
    fn vol_windows_min() {
        // 30 points of +0.1% daily: 1m window ok, 3m omitted
        let mut hist = Vec::new();
        let mut nav = 1.0;
        for i in 0..30 {
            hist.push((format!("2026-11-{:02}", i + 1), nav,
                       Some(0.1), Some(0.0)));
            nav *= 1.001;
        }
        let w = vol_windows_from_hist(&hist).unwrap();
        assert!(w.contains_key("1m"));
        assert!(!w.contains_key("3m"));
        assert_eq!(w["1m"]["vol"], 0.0);
        assert!(w["1m"]["ratio"].is_null());
    }
}
