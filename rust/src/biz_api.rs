//! Watchlist / categories / holdings (read + write), app.py parity.
//! Background name-resolve / prewarm / holders fetch are later blocks:
//! mutations only enqueue prewarm_queue + invalidate/refresh caches.
use crate::auth;
use crate::common::*;
use crate::dec::Dec;
use crate::timeutil;
use crate::AppState;
use axum::{
    body::Bytes,
    extract::{ConnectInfo, Path, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;

pub const RESERVED: [&str; 2] = ["全部", "未分组"];

fn category_order(conn: &Connection, uid: i64, table: &str) -> Vec<String> {
    let sql = format!("SELECT name FROM {table} WHERE user_id=?1 ORDER BY sort_order, name");
    let Ok(mut stmt) = conn.prepare(&sql) else { return Vec::new() };
    let Ok(rows) = stmt.query_map([uid], |r| r.get::<_, String>(0)) else {
        return Vec::new() };
    rows.flatten().collect()
}
fn check_category_name(category: &str, allow_empty: bool) -> Result<(), Response> {
    if category.is_empty() && !allow_empty {
        return Err(err(StatusCode::BAD_REQUEST, "分类名需 1-20 个字符"));
    }
    if char_len(category) > 20 {
        return Err(err(StatusCode::BAD_REQUEST,
                       if allow_empty { "分类名最多 20 个字符" }
                       else { "分类名需 1-20 个字符" }));
    }
    if RESERVED.contains(&category) {
        return Err(err(StatusCode::BAD_REQUEST, "该分类名已被系统占用"));
    }
    Ok(())
}
fn ensure_category(conn: &Connection, uid: i64, table: &str, name: &str) {
    let sql = format!(
        "INSERT OR IGNORE INTO {table}(user_id, name, sort_order) VALUES(?1,?2,\
         (SELECT COALESCE(MAX(sort_order),-1)+1 FROM {table} WHERE user_id=?1))");
    let _ = conn.execute(&sql, rusqlite::params![uid, name]);
}

// ---------------- watchlist ----------------
pub async fn get_watchlist(State(st): State<AppState>, headers: HeaderMap,
                           ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let mut rows: Vec<(i64, String, String, i64, String)> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, fund_code, fund_name, sort_order, category FROM user_funds \
         WHERE user_id=?1 ORDER BY sort_order, id") {
        if let Ok(rs) = stmt.query_map([uid], |r| Ok((
            r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?,
            r.get::<_, i64>(3)?, r.get::<_, Option<String>>(4)?.unwrap_or_default()))) {
            rows = rs.flatten().collect();
        }
    }
    let cats = category_order(&conn, uid, "user_categories");
    let idx: HashMap<&str, usize> = cats.iter().enumerate()
        .map(|(i, c)| (c.as_str(), i)).collect();
    rows.sort_by_key(|r| {
        if r.4.is_empty() { (1usize, 0usize, r.3, r.0) }
        else { (0, idx.get(r.4.as_str()).copied().unwrap_or(idx.len()), r.3, r.0) }
    });
    ok_json(json!({
        "funds": rows.iter().map(|r| json!({
            "id": r.0, "fund_code": r.1, "fund_name": r.2,
            "sort_order": r.3, "category": r.4})).collect::<Vec<_>>(),
        "categories": cats}))
}

pub async fn add_watchlist(State(st): State<AppState>, headers: HeaderMap,
                           ConnectInfo(peer): ConnectInfo<SocketAddr>,
                           body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let code_raw = match req_str(&m, "fund_code") { Ok(v) => v, Err(r) => return r };
    let cat_raw = match opt_str(&m, "category", "") { Ok(v) => v, Err(r) => return r };
    let name_raw = match opt_str(&m, "fund_name", "") { Ok(v) => v, Err(r) => return r };
    let code = code_raw.trim().to_string();
    if !valid_fund_code(&code) {
        return err(StatusCode::BAD_REQUEST, "基金代码需为 6 位数字");
    }
    let category = cat_raw.trim().to_string();
    if let Err(r) = check_category_name(&category, true) { return r; }
    let name = {
        let n = truncate_chars(name_raw.trim(), 60);
        if n.is_empty() { code.clone() } else { n }
    };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let inserted = conn.execute(
        "INSERT INTO user_funds(user_id, fund_code, fund_name, sort_order, category, created_at) \
         VALUES(?1,?2,?3,(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_funds \
         WHERE user_id=?1 AND category=?4),?4,?5)",
        rusqlite::params![uid, code, name, category, auth::now_iso()]);
    if inserted.is_err() {
        return err(StatusCode::CONFLICT, "该基金已在列表中");
    }
    let item_id = conn.last_insert_rowid();
    if !category.is_empty() {
        ensure_category(&conn, uid, "user_categories", &category);
    }
    let _ = conn.execute(
        "INSERT INTO prewarm_queue(fund_code, status, priority, attempts, updated_at) \
         VALUES(?1,'pending',1,0,?2) ON CONFLICT(fund_code) DO UPDATE SET priority=1",
        rusqlite::params![code, auth::now_epoch_f64()]);
    crate::schedule_user_refresh_warm(&st, uid, Some(&code));
    ok_json(json!({"ok": true, "id": item_id, "fund_code": code,
                   "fund_name": name, "category": category}))
}

pub async fn delete_watchlist(State(st): State<AppState>, headers: HeaderMap,
                              ConnectInfo(peer): ConnectInfo<SocketAddr>,
                              Path(item_id): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let item_id = match path_id(&item_id) { Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let exists: bool = conn.query_row(
        "SELECT 1 FROM user_funds WHERE id=?1 AND user_id=?2",
        rusqlite::params![item_id, uid], |_| Ok(())).is_ok();
    if !exists {
        return err(StatusCode::NOT_FOUND, "记录不存在");
    }
    let _ = conn.execute("DELETE FROM user_funds WHERE id=?1 AND user_id=?2",
                         rusqlite::params![item_id, uid]);
    crate::schedule_user_refresh(&st, uid);
    ok_json(json!({"ok": true}))
}

pub async fn reorder_watchlist(State(st): State<AppState>, headers: HeaderMap,
                               ConnectInfo(peer): ConnectInfo<SocketAddr>,
                               body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let cat_raw = match opt_str(&m, "category", "") { Ok(v) => v, Err(r) => return r };
    let category = cat_raw.trim().to_string();
    let ids: Vec<i64> = match m.get("ids") {
        Some(Value::Array(a)) => {
            let mut out = Vec::new();
            for v in a {
                let parsed = match v {
                    Value::Number(n) => n.as_i64()
                        .or_else(|| n.as_f64().map(|f| f as i64)),
                    Value::String(s) => s.trim().parse::<i64>().ok(),
                    Value::Bool(b) => Some(*b as i64),
                    _ => None,
                };
                match parsed {
                    Some(i) => out.push(i),
                    None => return err(StatusCode::BAD_REQUEST,
                                       "基金列表不匹配，请刷新后重试"),
                }
            }
            out
        }
        Some(_) => return err422("ids", "Input should be a valid list"),
        None => return err422("ids", "Field required"),
    };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let mut existing: Vec<i64> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id FROM user_funds WHERE user_id=?1 AND category=?2") {
        if let Ok(rs) = stmt.query_map(rusqlite::params![uid, category],
                                       |r| r.get::<_, i64>(0)) {
            existing = rs.flatten().collect();
        }
    }
    if ids.len() != existing.len()
        || ids.iter().collect::<HashSet<_>>() != existing.iter().collect::<HashSet<_>>() {
        return err(StatusCode::BAD_REQUEST, "基金列表不匹配，请刷新后重试");
    }
    for (pos, item_id) in ids.iter().enumerate() {
        let _ = conn.execute(
            "UPDATE user_funds SET sort_order=?1 WHERE id=?2 AND user_id=?3 AND category=?4",
            rusqlite::params![pos as i64, item_id, uid, category]);
    }
    st.est_cache.lock().unwrap().remove(&uid);
    ok_json(json!({"ok": true, "updated": ids.len()}))
}

// ---------------- categories (watchlist + holdings namespaces) ----------------
fn parse_names(m: &serde_json::Map<String, Value>) -> Result<Vec<String>, Response> {
    match m.get("names") {
        Some(Value::Array(a)) => {
            let mut names = Vec::new();
            for v in a {
                match v.as_str() {
                    Some(s) if !s.trim().is_empty() => names.push(s.trim().to_string()),
                    _ => return Err(err(StatusCode::BAD_REQUEST, "分类名不能为空")),
                }
            }
            if names.len() != names.iter().collect::<HashSet<_>>().len() {
                return Err(err(StatusCode::BAD_REQUEST, "分类名不能重复"));
            }
            Ok(names)
        }
        Some(_) => Err(err422("names", "Input should be a valid list")),
        None => Err(err422("names", "Field required")),
    }
}
async fn reorder_categories_impl(st: AppState, headers: HeaderMap,
                                 peer: SocketAddr, body: Bytes,
                                 table: &'static str) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let names = match parse_names(&m) { Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let existing: HashSet<String> = category_order(&conn, uid, table).into_iter().collect();
    if names.iter().cloned().collect::<HashSet<_>>() != existing {
        return err(StatusCode::BAD_REQUEST, "分类列表不匹配，请刷新后重试");
    }
    let mut updated = 0usize;
    for (pos, name) in names.iter().enumerate() {
        let sql = format!("UPDATE {table} SET sort_order=?1 WHERE user_id=?2 AND name=?3");
        updated += conn.execute(&sql, rusqlite::params![pos as i64, uid, name])
            .unwrap_or(0);
    }
    if table == "user_categories" {
        st.est_cache.lock().unwrap().remove(&uid);
    }
    ok_json(json!({"ok": true, "updated": updated}))
}
pub async fn reorder_categories(State(st): State<AppState>, headers: HeaderMap,
                                ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                body: Bytes) -> Response {
    reorder_categories_impl(st, headers, peer, body, "user_categories").await
}
pub async fn reorder_holding_categories(State(st): State<AppState>, headers: HeaderMap,
                                        ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                        body: Bytes) -> Response {
    reorder_categories_impl(st, headers, peer, body, "user_holding_categories").await
}

async fn create_category_impl(st: AppState, headers: HeaderMap, peer: SocketAddr,
                              body: Bytes, table: &'static str) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let raw = match req_str(&m, "name") { Ok(v) => v, Err(r) => return r };
    let name = raw.trim().to_string();
    if let Err(r) = check_category_name(&name, false) { return r; }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let exists: bool = conn.query_row(
        &format!("SELECT 1 FROM {table} WHERE user_id=?1 AND name=?2"),
        rusqlite::params![uid, name], |_| Ok(())).is_ok();
    if exists {
        return err(StatusCode::BAD_REQUEST, "分类已存在");
    }
    ensure_category(&conn, uid, table, &name);
    if table == "user_categories" {
        st.est_cache.lock().unwrap().remove(&uid);
    }
    ok_json(json!({"ok": true, "name": name}))
}
pub async fn create_category(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>,
                             body: Bytes) -> Response {
    create_category_impl(st, headers, peer, body, "user_categories").await
}
pub async fn create_holding_category(State(st): State<AppState>, headers: HeaderMap,
                                     ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                     body: Bytes) -> Response {
    create_category_impl(st, headers, peer, body, "user_holding_categories").await
}

async fn rename_category_impl(st: AppState, headers: HeaderMap, peer: SocketAddr,
                              body: Bytes, table: &'static str,
                              member_table: &'static str) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let old_raw = match req_str(&m, "old") { Ok(v) => v, Err(r) => return r };
    let new_raw = match req_str(&m, "new") { Ok(v) => v, Err(r) => return r };
    let old = old_raw.trim().to_string();
    let new = new_raw.trim().to_string();
    if let Err(r) = check_category_name(&new, false) { return r; }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let has = |name: &str| conn.query_row(
        &format!("SELECT 1 FROM {table} WHERE user_id=?1 AND name=?2"),
        rusqlite::params![uid, name], |_| Ok(())).is_ok();
    if !has(&old) {
        return err(StatusCode::NOT_FOUND, "分类不存在");
    }
    if new != old && has(&new) {
        return err(StatusCode::BAD_REQUEST, "分类已存在");
    }
    let _ = conn.execute(
        &format!("UPDATE {table} SET name=?1 WHERE user_id=?2 AND name=?3"),
        rusqlite::params![new, uid, old]);
    let _ = conn.execute(
        &format!("UPDATE {member_table} SET category=?1 WHERE user_id=?2 AND category=?3"),
        rusqlite::params![new, uid, old]);
    if table == "user_categories" {
        st.est_cache.lock().unwrap().remove(&uid);
    }
    ok_json(json!({"ok": true, "name": new}))
}
pub async fn rename_category(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>,
                             body: Bytes) -> Response {
    rename_category_impl(st, headers, peer, body,
                         "user_categories", "user_funds").await
}
pub async fn rename_holding_category(State(st): State<AppState>, headers: HeaderMap,
                                     ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                     body: Bytes) -> Response {
    rename_category_impl(st, headers, peer, body,
                         "user_holding_categories", "user_holding_prefs").await
}

async fn delete_category_impl(st: AppState, headers: HeaderMap, peer: SocketAddr,
                              body: Bytes, table: &'static str,
                              member_table: &'static str) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let raw = match req_str(&m, "name") { Ok(v) => v, Err(r) => return r };
    let name = raw.trim().to_string();
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let exists: bool = conn.query_row(
        &format!("SELECT 1 FROM {table} WHERE user_id=?1 AND name=?2"),
        rusqlite::params![uid, name], |_| Ok(())).is_ok();
    if !exists {
        return err(StatusCode::NOT_FOUND, "分类不存在");
    }
    let _ = conn.execute(
        &format!("UPDATE {member_table} SET category='' WHERE user_id=?1 AND category=?2"),
        rusqlite::params![uid, name]);
    let _ = conn.execute(
        &format!("DELETE FROM {table} WHERE user_id=?1 AND name=?2"),
        rusqlite::params![uid, name]);
    if table == "user_categories" {
        st.est_cache.lock().unwrap().remove(&uid);
    }
    ok_json(json!({"ok": true}))
}
pub async fn delete_category(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>,
                             body: Bytes) -> Response {
    delete_category_impl(st, headers, peer, body,
                         "user_categories", "user_funds").await
}
pub async fn delete_holding_category(State(st): State<AppState>, headers: HeaderMap,
                                     ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                     body: Bytes) -> Response {
    delete_category_impl(st, headers, peer, body,
                         "user_holding_categories", "user_holding_prefs").await
}

pub async fn set_category(State(st): State<AppState>, headers: HeaderMap,
                          ConnectInfo(peer): ConnectInfo<SocketAddr>,
                          Path(item_id): Path<String>, body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let item_id = match path_id(&item_id) { Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let cat_raw = match req_str(&m, "category") { Ok(v) => v, Err(r) => return r };
    let category = cat_raw.trim().to_string();
    if let Err(r) = check_category_name(&category, true) { return r; }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let updated = conn.execute(
        "UPDATE user_funds SET category=?1 WHERE id=?2 AND user_id=?3",
        rusqlite::params![category, item_id, uid]).unwrap_or(0);
    if updated == 0 {
        return err(StatusCode::NOT_FOUND, "记录不存在");
    }
    if !category.is_empty() {
        ensure_category(&conn, uid, "user_categories", &category);
    }
    let _ = conn.execute(
        "UPDATE user_funds SET sort_order=(SELECT COALESCE(MAX(sort_order),-1)+1 \
         FROM user_funds WHERE user_id=?1 AND category=?2 AND id<>?3) \
         WHERE id=?3 AND user_id=?1",
        rusqlite::params![uid, category, item_id]);
    st.est_cache.lock().unwrap().remove(&uid);
    ok_json(json!({"ok": true, "category": category}))
}

// ---------------- holdings ----------------
fn parse_holding_decimal(raw: &str, field: &str) -> Result<Dec, Response> {
    Dec::parse(raw).ok_or_else(||
        err(StatusCode::BAD_REQUEST, &format!("{field}格式错误")))
}
fn check_amount(raw: &str) -> Result<Dec, Response> {
    let v = parse_holding_decimal(raw, "持有金额")?;
    if !v.is_positive() {
        return Err(err(StatusCode::BAD_REQUEST, "持有金额必须大于 0"));
    }
    Ok(v)
}
fn check_profit(raw: &str) -> Result<Dec, Response> {
    parse_holding_decimal(raw, "持有收益")
}
fn check_days(raw: &str) -> Result<i64, Response> {
    let s = raw.trim().replace('_', "");
    let days: i64 = s.parse().map_err(|_|
        err(StatusCode::BAD_REQUEST, "持有时间需为整数天数"))?;
    if !(0..=36500).contains(&days) {
        return Err(err(StatusCode::BAD_REQUEST, "持有时间需为 0–36500 天"));
    }
    Ok(days)
}
fn entry_nav(conn: &Connection, code: &str) -> Option<Dec> {
    let dwjz: Option<f64> = conn.query_row(
        "SELECT dwjz FROM nav_cache WHERE fund_code=?1", [code],
        |r| r.get::<_, Option<f64>>(0)).ok().flatten();
    dwjz.filter(|v| *v != 0.0).and_then(Dec::from_f64)
}
fn holding_convert(amount: Dec, profit: Dec, days: i64, nav: Dec,
                   today: timeutil::Date) -> Option<(String, String, String)> {
    let shares = amount.div_quantize4(&nav)?;
    let cost = amount.sub(&profit)?;
    Some((shares.dec_str(), cost.dec_str(), today.add(-days).iso()))
}
fn cn_today() -> timeutil::Date {
    timeutil::cn(auth::now_epoch_f64() as i64).date
}

pub async fn add_holding(State(st): State<AppState>, headers: HeaderMap,
                         ConnectInfo(peer): ConnectInfo<SocketAddr>,
                         body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let code_raw = match req_str(&m, "fund_code") { Ok(v) => v, Err(r) => return r };
    let mv_raw = match req_str(&m, "market_value") { Ok(v) => v, Err(r) => return r };
    let profit_raw = match req_str(&m, "profit") { Ok(v) => v, Err(r) => return r };
    let days_raw = match req_str(&m, "holding_days") { Ok(v) => v, Err(r) => return r };
    let mode_raw = match opt_str(&m, "dividend_mode", "reinvest") {
        Ok(v) => v, Err(r) => return r };
    let overwrite = match opt_bool(&m, "overwrite", false) {
        Ok(v) => v, Err(r) => return r };
    let code = code_raw.trim().to_string();
    if !valid_fund_code(&code) {
        return err(StatusCode::BAD_REQUEST, "基金代码需为 6 位数字");
    }
    let amount = match check_amount(&mv_raw) { Ok(v) => v, Err(r) => return r };
    let profit = match check_profit(&profit_raw) { Ok(v) => v, Err(r) => return r };
    let days = match check_days(&days_raw) { Ok(v) => v, Err(r) => return r };
    let mode = {
        let mm = mode_raw.trim();
        if mm.is_empty() { "reinvest".to_string() } else { mm.to_string() }
    };
    if mode != "cash" && mode != "reinvest" {
        return err(StatusCode::BAD_REQUEST, "分红方式需为 cash 或 reinvest");
    }
    let Some(cost) = amount.sub(&profit) else {
        return err(StatusCode::BAD_REQUEST, "持有金额格式错误");
    };
    if !cost.is_positive() {
        return err(StatusCode::BAD_REQUEST, "持有收益不能大于等于持有金额");
    }
    let today = cn_today();
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let nav = entry_nav(&conn, &code);
    let (shares, cost_s, buy_date, pending, pending_amount, nav_type) = match nav {
        None => ("0".to_string(), cost.dec_str(), today.add(-days).iso(),
                 true, Some(amount.dec_str()), Value::Null),
        Some(nav) => {
            let Some((shares, cost_s, buy_date)) =
                holding_convert(amount, profit, days, nav, today) else {
                return err(StatusCode::BAD_REQUEST, "持有金额格式错误");
            };
            if Dec::parse(&shares).map(|s| !s.is_positive()).unwrap_or(true) {
                return err(StatusCode::BAD_REQUEST, "换算份额必须大于 0");
            }
            (shares, cost_s, buy_date, false, None, json!("official"))
        }
    };
    let dup: bool = conn.query_row(
        "SELECT 1 FROM user_holdings WHERE user_id=?1 AND fund_code=?2 LIMIT 1",
        rusqlite::params![uid, code], |_| Ok(())).is_ok();
    if dup && !overwrite {
        return err(StatusCode::BAD_REQUEST, "该基金已有持仓记录，请在持仓详情页编辑");
    }
    if dup {
        let _ = conn.execute(
            "DELETE FROM user_holdings WHERE user_id=?1 AND fund_code=?2",
            rusqlite::params![uid, code]);
    }
    let now = auth::now_iso();
    let _ = conn.execute(
        "INSERT INTO user_holdings(user_id, fund_code, buy_date, shares, cost_amount, \
         shares_pending, pending_amount, created_at, updated_at) \
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?8)",
        rusqlite::params![uid, code, buy_date, shares, cost_s,
                          pending as i64, pending_amount, now]);
    let hid = conn.last_insert_rowid();
    let _ = conn.execute(
        "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, updated_at) \
         VALUES(?1,?2,?3,?4) ON CONFLICT(user_id, fund_code) DO UPDATE SET \
         dividend_mode=excluded.dividend_mode, updated_at=excluded.updated_at",
        rusqlite::params![uid, code, mode, auth::now_iso()]);
    let _ = conn.execute(
        "INSERT INTO prewarm_queue(fund_code, status, priority, attempts, updated_at) \
         VALUES(?1,'pending',1,0,?2) ON CONFLICT(fund_code) DO UPDATE SET priority=1",
        rusqlite::params![code, auth::now_epoch_f64()]);
    crate::schedule_user_refresh_warm(&st, uid, Some(&code));
    ok_json(json!({"ok": true, "id": hid, "fund_code": code,
                   "shares": if pending { Value::Null } else { json!(shares) },
                   "shares_pending": pending, "cost_amount": cost_s,
                   "buy_date": buy_date, "nav_type": nav_type,
                   "dividend_mode": mode}))
}

pub async fn update_holding(State(st): State<AppState>, headers: HeaderMap,
                            ConnectInfo(peer): ConnectInfo<SocketAddr>,
                            Path(holding_id): Path<String>,
                            body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let holding_id = match path_id(&holding_id) { Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let fund_code = match opt_nullable_str(&m, "fund_code") {
        Ok(v) => v, Err(r) => return r };
    let user_id = match opt_nullable_str(&m, "user_id") {
        Ok(v) => v, Err(r) => return r };
    if fund_code.is_some() || user_id.is_some() {
        return err(StatusCode::BAD_REQUEST, "基金代码与用户不可修改");
    }
    let mv = match opt_nullable_str(&m, "market_value") {
        Ok(v) => v, Err(r) => return r };
    let pf = match opt_nullable_str(&m, "profit") { Ok(v) => v, Err(r) => return r };
    let hd = match opt_nullable_str(&m, "holding_days") {
        Ok(v) => v, Err(r) => return r };
    let mut amount = match mv { Some(s) => match check_amount(&s) {
        Ok(v) => Some(v), Err(r) => return r }, None => None };
    let profit = match pf { Some(s) => match check_profit(&s) {
        Ok(v) => Some(v), Err(r) => return r }, None => None };
    let days = match hd { Some(s) => match check_days(&s) {
        Ok(v) => Some(v), Err(r) => return r }, None => None };
    if amount.is_none() && profit.is_none() && days.is_none() {
        return err(StatusCode::BAD_REQUEST, "没有可修改的字段");
    }
    let today = cn_today();
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let row = conn.query_row(
        "SELECT fund_code, shares, cost_amount, shares_pending, pending_amount \
         FROM user_holdings WHERE id=?1 AND user_id=?2",
        rusqlite::params![holding_id, uid],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, String>(2)?, r.get::<_, i64>(3)?,
                r.get::<_, Option<String>>(4)?)));
    let Ok((code, shares_s, cost_s, pending_i, pending_amount_s)) = row else {
        return err(StatusCode::NOT_FOUND, "记录不存在");
    };
    let mut sets: Vec<String> = Vec::new();
    let mut params: Vec<Value> = Vec::new();
    let push = |sets: &mut Vec<String>, params: &mut Vec<Value>,
                    col: &str, v: Value| {
        params.push(v);
        sets.push(format!("{col}=?{}", params.len()));
    };
    if amount.is_some() || profit.is_some() {
        let was_pending = pending_i != 0;
        let nav = entry_nav(&conn, &code);
        if was_pending && nav.is_none() {
            let cur_cost = Dec::parse(&cost_s).unwrap_or(Dec::zero());
            let cur_amount = pending_amount_s.as_deref()
                .and_then(Dec::parse).unwrap_or(Dec::zero());
            let amount_v = amount.unwrap_or(cur_amount);
            let profit_v = match profit {
                Some(p) => p,
                None => match amount_v.sub(&cur_cost) {
                    Some(v) => v,
                    None => return err(StatusCode::BAD_REQUEST, "持有金额格式错误"),
                },
            };
            let Some(cost) = amount_v.sub(&profit_v) else {
                return err(StatusCode::BAD_REQUEST, "持有金额格式错误");
            };
            if !cost.is_positive() {
                return err(StatusCode::BAD_REQUEST, "持有收益不能大于等于持有金额");
            }
            push(&mut sets, &mut params, "cost_amount", json!(cost.dec_str()));
            push(&mut sets, &mut params, "pending_amount", json!(amount_v.dec_str()));
        } else {
            let Some(nav) = nav else {
                return err(StatusCode::BAD_REQUEST, "该基金暂无确认净值，无法修改持仓");
            };
            if was_pending && amount.is_none() {
                amount = pending_amount_s.as_deref().and_then(Dec::parse);
            }
            let cur_shares = Dec::parse(&shares_s).unwrap_or(Dec::zero());
            let cur_cost = Dec::parse(&cost_s).unwrap_or(Dec::zero());
            let amount_v = match amount {
                Some(a) => a,
                None => match cur_shares.mul(&nav) {
                    Some(v) => v,
                    None => return err(StatusCode::BAD_REQUEST, "持有金额格式错误"),
                },
            };
            let profit_v = match profit {
                Some(p) => p,
                None => match amount_v.sub(&cur_cost) {
                    Some(v) => v,
                    None => return err(StatusCode::BAD_REQUEST, "持有金额格式错误"),
                },
            };
            let Some(cost) = amount_v.sub(&profit_v) else {
                return err(StatusCode::BAD_REQUEST, "持有金额格式错误");
            };
            if !cost.is_positive() {
                return err(StatusCode::BAD_REQUEST, "持有收益不能大于等于持有金额");
            }
            let Some((shares, cost_s2, _)) =
                holding_convert(amount_v, profit_v, 0, nav, today) else {
                return err(StatusCode::BAD_REQUEST, "持有金额格式错误");
            };
            if Dec::parse(&shares).map(|s| !s.is_positive()).unwrap_or(true) {
                return err(StatusCode::BAD_REQUEST, "换算份额必须大于 0");
            }
            push(&mut sets, &mut params, "shares", json!(shares));
            push(&mut sets, &mut params, "cost_amount", json!(cost_s2));
            if was_pending {
                push(&mut sets, &mut params, "shares_pending", json!(0));
                push(&mut sets, &mut params, "pending_amount", Value::Null);
            }
        }
    }
    if let Some(days) = days {
        push(&mut sets, &mut params, "buy_date", json!(today.add(-days).iso()));
    }
    push(&mut sets, &mut params, "updated_at", json!(auth::now_iso()));
    let sql = format!("UPDATE user_holdings SET {} WHERE id=?{} AND user_id=?{}",
                      sets.join(", "), params.len() + 1, params.len() + 2);
    let mut sql_params: Vec<rusqlite::types::Value> = params.iter().map(|v| match v {
        Value::String(s) => rusqlite::types::Value::Text(s.clone()),
        Value::Number(n) => rusqlite::types::Value::Integer(n.as_i64().unwrap_or(0)),
        _ => rusqlite::types::Value::Null,
    }).collect();
    sql_params.push(holding_id.into());
    sql_params.push(uid.into());
    let _ = conn.execute(&sql, rusqlite::params_from_iter(sql_params.iter()));
    ok_json(json!({"ok": true, "id": holding_id}))
}

pub async fn delete_holding(State(st): State<AppState>, headers: HeaderMap,
                            ConnectInfo(peer): ConnectInfo<SocketAddr>,
                            Path(holding_id): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let holding_id = match path_id(&holding_id) { Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let deleted = conn.execute(
        "DELETE FROM user_holdings WHERE id=?1 AND user_id=?2",
        rusqlite::params![holding_id, uid]).unwrap_or(0);
    if deleted == 0 {
        return err(StatusCode::NOT_FOUND, "记录不存在");
    }
    ok_json(json!({"ok": true}))
}

pub async fn set_dividend_mode(State(st): State<AppState>, headers: HeaderMap,
                               ConnectInfo(peer): ConnectInfo<SocketAddr>,
                               Path(fund_code): Path<String>,
                               body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let mode_raw = match req_str(&m, "dividend_mode") { Ok(v) => v, Err(r) => return r };
    let code = fund_code.trim().to_string();
    if !valid_fund_code(&code) {
        return err(StatusCode::BAD_REQUEST, "基金代码需为 6 位数字");
    }
    let mode = mode_raw.trim().to_string();
    if mode != "cash" && mode != "reinvest" {
        return err(StatusCode::BAD_REQUEST, "分红方式需为 cash 或 reinvest");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let has: bool = conn.query_row(
        "SELECT 1 FROM user_holdings WHERE user_id=?1 AND fund_code=?2 LIMIT 1",
        rusqlite::params![uid, code], |_| Ok(())).is_ok();
    if !has {
        return err(StatusCode::NOT_FOUND, "该基金暂无持仓记录");
    }
    let _ = conn.execute(
        "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, updated_at) \
         VALUES(?1,?2,?3,?4) ON CONFLICT(user_id, fund_code) DO UPDATE SET \
         dividend_mode=excluded.dividend_mode, updated_at=excluded.updated_at",
        rusqlite::params![uid, code, mode, auth::now_iso()]);
    ok_json(json!({"fund_code": code, "dividend_mode": mode}))
}

pub async fn set_holding_category(State(st): State<AppState>, headers: HeaderMap,
                                  ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                  Path(fund_code): Path<String>,
                                  body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let cat_raw = match req_str(&m, "category") { Ok(v) => v, Err(r) => return r };
    let code = fund_code.trim().to_string();
    if !valid_fund_code(&code) {
        return err(StatusCode::BAD_REQUEST, "基金代码需为 6 位数字");
    }
    let category = cat_raw.trim().to_string();
    if let Err(r) = check_category_name(&category, true) { return r; }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let has: bool = conn.query_row(
        "SELECT 1 FROM user_holdings WHERE user_id=?1 AND fund_code=?2 LIMIT 1",
        rusqlite::params![uid, code], |_| Ok(())).is_ok();
    if !has {
        return err(StatusCode::NOT_FOUND, "该基金暂无持仓记录");
    }
    if !category.is_empty() {
        ensure_category(&conn, uid, "user_holding_categories", &category);
    }
    let _ = conn.execute(
        "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, category, updated_at) \
         VALUES(?1,?2,'reinvest',?3,?4) ON CONFLICT(user_id, fund_code) DO UPDATE SET \
         category=excluded.category, updated_at=excluded.updated_at",
        rusqlite::params![uid, code, category, auth::now_iso()]);
    let _ = conn.execute(
        "INSERT OR IGNORE INTO user_holding_cat_migrated(user_id, migrated_at) VALUES(?1,?2)",
        rusqlite::params![uid, auth::now_iso()]);
    ok_json(json!({"fund_code": code, "category": category}))
}

// ---- GET /api/holdings aggregate (cache reads only) ----
fn money(v: Option<Dec>) -> Value {
    match v {
        Some(d) => json!(timeutil::py_round(d.to_f64(), 2)),
        None => Value::Null,
    }
}
struct TotalsItem { group: String, cost: Dec, mv: Option<Dec>,
                    day: Option<Dec>, pending: bool }
fn holding_totals(items: &[&TotalsItem]) -> Value {
    let mut total_cost = Dec::zero();
    let mut valued_mv = Dec::zero();
    let mut valued_cost = Dec::zero();
    let mut valued_day = Dec::zero();
    let mut valued_day_mv = Dec::zero();
    let (mut n_valued, mut n_day) = (0usize, 0usize);
    let (mut up, mut down, mut flat) = (0i64, 0i64, 0i64);
    for it in items {
        total_cost = total_cost.add(&it.cost).unwrap_or(total_cost);
        if let Some(mv) = it.mv {
            valued_mv = valued_mv.add(&mv).unwrap_or(valued_mv);
            valued_cost = valued_cost.add(&it.cost).unwrap_or(valued_cost);
            n_valued += 1;
        }
        if let Some(day) = it.day {
            valued_day = valued_day.add(&day).unwrap_or(valued_day);
            if let Some(mv) = it.mv {
                valued_day_mv = valued_day_mv.add(&mv).unwrap_or(valued_day_mv);
            }
            n_day += 1;
        }
        match it.day.map(|d| timeutil::py_round(d.to_f64(), 2)) {
            Some(d) if d > 0.0 => up += 1,
            Some(d) if d < 0.0 => down += 1,
            _ => flat += 1,
        }
    }
    let profit = if n_valued > 0 { valued_mv.sub(&valued_cost) } else { None };
    let day_den = valued_day_mv.sub(&valued_day).unwrap_or(Dec::zero());
    json!({
        "market_value": if n_valued > 0 { money(Some(valued_mv)) } else { Value::Null },
        "cost": money(Some(total_cost)),
        "profit": money(profit),
        "profit_rate": match profit {
            Some(p) if !valued_cost.is_zero() =>
                json!(timeutil::py_round(p.to_f64() / valued_cost.to_f64() * 100.0, 2)),
            _ => Value::Null },
        "day_profit": if n_day > 0 { money(Some(valued_day)) } else { Value::Null },
        "day_profit_rate": if n_day > 0 && !day_den.is_zero() {
            json!(timeutil::py_round(valued_day.to_f64() / day_den.to_f64() * 100.0, 2))
        } else { Value::Null },
        "fund_count": items.len(),
        "valued_fund_count": n_valued,
        "up_count": up, "down_count": down, "flat_count": flat,
    })
}

fn backfill_pending(conn: &Connection, uid: i64) {
    let mut rows: Vec<(i64, String, Option<String>)> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, fund_code, pending_amount FROM user_holdings \
         WHERE user_id=?1 AND shares_pending=1") {
        if let Ok(rs) = stmt.query_map([uid], |r| Ok((
            r.get::<_, i64>(0)?, r.get::<_, String>(1)?,
            r.get::<_, Option<String>>(2)?))) {
            rows = rs.flatten().collect();
        }
    }
    for (id, code, pending_amount) in rows {
        let (Some(nav), Some(amount)) =
            (entry_nav(conn, &code), pending_amount.as_deref().and_then(Dec::parse))
            else { continue };
        let Some(shares) = amount.div_quantize4(&nav) else { continue };
        if !shares.is_positive() { continue; }
        let _ = conn.execute(
            "UPDATE user_holdings SET shares=?1, shares_pending=0, \
             pending_amount=NULL, updated_at=?2 WHERE id=?3 AND user_id=?4",
            rusqlite::params![shares.dec_str(), auth::now_iso(), id, uid]);
    }
}
fn migrate_holding_categories(conn: &Connection, uid: i64) {
    let migrated: bool = conn.query_row(
        "SELECT 1 FROM user_holding_cat_migrated WHERE user_id=?1",
        [uid], |_| Ok(())).is_ok();
    if migrated { return; }
    let mut funds: Vec<String> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT DISTINCT fund_code FROM user_holdings WHERE user_id=?1") {
        if let Ok(rs) = stmt.query_map([uid], |r| r.get::<_, String>(0)) {
            funds = rs.flatten().collect();
        }
    }
    let mut watch: HashMap<String, String> = HashMap::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT fund_code, category FROM user_funds WHERE user_id=?1") {
        if let Ok(rs) = stmt.query_map([uid], |r| Ok((
            r.get::<_, String>(0)?,
            r.get::<_, Option<String>>(1)?.unwrap_or_default()))) {
            watch = rs.flatten().collect();
        }
    }
    for code in &funds {
        let cat = watch.get(code).cloned().unwrap_or_default();
        if !cat.is_empty() {
            ensure_category(conn, uid, "user_holding_categories", &cat);
        }
        let _ = conn.execute(
            "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, category, updated_at) \
             VALUES(?1,?2,'reinvest',?3,?4) ON CONFLICT(user_id, fund_code) DO UPDATE SET \
             category=excluded.category, updated_at=excluded.updated_at",
            rusqlite::params![uid, code, cat, auth::now_iso()]);
    }
    let _ = conn.execute(
        "INSERT OR IGNORE INTO user_holding_cat_migrated(user_id, migrated_at) VALUES(?1,?2)",
        rusqlite::params![uid, auth::now_iso()]);
}

pub async fn get_holdings(State(st): State<AppState>, headers: HeaderMap,
                          ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    // Python writes here (backfill/migrate) — only when write-enabled.
    let conn = if st.write_enabled {
        let c = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
        backfill_pending(&c, uid);
        migrate_holding_categories(&c, uid);
        c
    } else {
        match open_ro(&st) { Ok(c) => c, Err(r) => return r }
    };
    // warm estimates in background when cache cold/stale (Python rule)
    {
        let cache = st.est_cache.lock().unwrap();
        let stale = match cache.get(&uid) {
            None => true,
            Some((at, _)) => crate::now_epoch() - at > 60,
        };
        drop(cache);
        if stale { crate::spawn_est_refresh(&st, uid); }
    }
    let today = cn_today();
    let trading = timeutil::is_cn_trading_day(today);
    // est cache snapshot for nav_map
    let (est_at, est_payload) = {
        let cache = st.est_cache.lock().unwrap();
        cache.get(&uid).cloned().map(|(at, p)| (Some(at), Some(p)))
            .unwrap_or((None, None))
    };
    let est_today = est_at.map(|at|
        timeutil::cn(at).date == today).unwrap_or(false);
    let mut est_by_code: HashMap<String, Value> = HashMap::new();
    if let Some(p) = &est_payload {
        if let Some(funds) = p.get("funds").and_then(|v| v.as_array()) {
            for f in funds {
                if let Some(code) = f.get("fund_code").and_then(|v| v.as_str()) {
                    est_by_code.insert(code.to_string(), f.clone());
                }
            }
        }
    }
    // grouped rows
    #[derive(Default)]
    struct Agg {
        records: Vec<Value>, shares: Option<Dec>, shares_scale: i32,
        cost: Option<Dec>, first_date: Option<String>,
        pending: bool, pending_amount: Option<Dec>,
    }
    let mut order: Vec<String> = Vec::new();
    let mut by_code: HashMap<String, Agg> = HashMap::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, fund_code, buy_date, shares, cost_amount, shares_pending, \
         pending_amount, created_at, updated_at FROM user_holdings \
         WHERE user_id=?1 ORDER BY buy_date, id") {
        if let Ok(rs) = stmt.query_map([uid], |r| Ok((
            r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?,
            r.get::<_, String>(3)?, r.get::<_, String>(4)?, r.get::<_, i64>(5)?,
            r.get::<_, Option<String>>(6)?, r.get::<_, String>(7)?,
            r.get::<_, String>(8)?))) {
            for row in rs.flatten() {
                let (id, code, buy_date, shares_s, cost_s, pending_i,
                     pending_amount_s, created, updated) = row;
                if !by_code.contains_key(&code) { order.push(code.clone()); }
                let agg = by_code.entry(code).or_default();
                let shares = Dec::parse(&shares_s).unwrap_or(Dec::zero());
                let scale = shares_s.split('.').nth(1)
                    .map(|f| f.len() as i32).unwrap_or(0);
                agg.shares_scale = agg.shares_scale.max(scale);
                agg.shares = Some(match agg.shares {
                    Some(s) => s.add(&shares).unwrap_or(s), None => shares });
                let cost = Dec::parse(&cost_s).unwrap_or(Dec::zero());
                agg.cost = Some(match agg.cost {
                    Some(c) => c.add(&cost).unwrap_or(c), None => cost });
                if pending_i != 0 {
                    agg.pending = true;
                    if agg.pending_amount.is_none() {
                        agg.pending_amount = pending_amount_s.as_deref()
                            .and_then(Dec::parse);
                    }
                }
                if agg.first_date.as_deref().map(|d| buy_date.as_str() < d)
                    .unwrap_or(true) {
                    agg.first_date = Some(buy_date.clone());
                }
                agg.records.push(json!({
                    "id": id, "buy_date": buy_date, "shares": shares_s,
                    "cost_amount": cost_s, "shares_pending": pending_i != 0,
                    "created_at": created, "updated_at": updated}));
            }
        }
    }
    let mut meta: HashMap<String, String> = HashMap::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT fund_code, fund_name FROM user_funds WHERE user_id=?1") {
        if let Ok(rs) = stmt.query_map([uid], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, String>(1)?))) {
            meta = rs.flatten().collect();
        }
    }
    let cats = category_order(&conn, uid, "user_holding_categories");
    let cat_idx: HashMap<&str, usize> = cats.iter().enumerate()
        .map(|(i, c)| (c.as_str(), i)).collect();
    let mut prefs: HashMap<String, String> = HashMap::new();
    let mut pref_cats: HashMap<String, String> = HashMap::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT fund_code, dividend_mode, category FROM user_holding_prefs \
         WHERE user_id=?1") {
        if let Ok(rs) = stmt.query_map([uid], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, String>(1)?,
            r.get::<_, Option<String>>(2)?.unwrap_or_default()))) {
            for (code, mode, cat) in rs.flatten() {
                prefs.insert(code.clone(), mode);
                pref_cats.insert(code, cat);
            }
        }
    }
    // nav rows
    struct NavRow { nav_date: Option<String>, dwjz: Option<f64>,
                    prev_dwjz: Option<f64> }
    let mut nav_rows: HashMap<String, NavRow> = HashMap::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT fund_code, nav_date, dwjz, prev_dwjz FROM nav_cache") {
        if let Ok(rs) = stmt.query_map([], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?,
            r.get::<_, Option<f64>>(2)?, r.get::<_, Option<f64>>(3)?))) {
            for (code, nav_date, dwjz, prev_dwjz) in rs.flatten() {
                if by_code.contains_key(&code) {
                    nav_rows.insert(code, NavRow { nav_date, dwjz, prev_dwjz });
                }
            }
        }
    }
    let mut funds: Vec<Value> = Vec::new();
    let mut items: Vec<TotalsItem> = Vec::new();
    let mut n_pending = 0usize;
    for code in &order {
        let agg = &by_code[code];
        let cat = pref_cats.get(code).cloned().unwrap_or_default();
        let pending = agg.pending;
        if pending { n_pending += 1; }
        let row = nav_rows.get(code);
        let est = est_by_code.get(code);
        let prev: Option<f64> = row.and_then(|r| r.prev_dwjz)
            .or_else(|| est.and_then(|e| e.get("prev_dwjz")).and_then(|v| v.as_f64()));
        // nav_map precedence
        let (mut nav, mut nav_type, mut nav_date, mut prev_anchor):
            (Option<Dec>, Option<&str>, Option<String>, Option<f64>) =
            if let Some(r) = row.filter(|r| r.dwjz.map(|v| v != 0.0).unwrap_or(false)
                                         && r.nav_date.as_deref() == Some(&today.iso())) {
                (Dec::from_f64(r.dwjz.unwrap()), Some("official"),
                 r.nav_date.clone(), prev)
            } else if trading && est_today
                && est.and_then(|e| e.get("est_nav")).and_then(|v| v.as_f64())
                    .map(|v| v != 0.0).unwrap_or(false) {
                let e = est.unwrap();
                let est_prev = row.and_then(|r| r.dwjz).filter(|v| *v != 0.0).or(prev);
                (Dec::from_f64(e["est_nav"].as_f64().unwrap()), Some("estimate"),
                 e.get("nav_date").and_then(|v| v.as_str()).map(|s| s.to_string()),
                 est_prev)
            } else if let Some(r) = row.filter(|r| r.dwjz.map(|v| v != 0.0).unwrap_or(false)) {
                let nav = Dec::from_f64(r.dwjz.unwrap());
                (nav, Some("official"), r.nav_date.clone(),
                 if prev.is_some() { r.dwjz } else { None })
            } else {
                (None, None, None, prev)
            };
        let q = agg.shares.unwrap_or(Dec::zero());
        let c = agg.cost.unwrap_or(Dec::zero());
        if pending {
            nav = None; nav_type = None; nav_date = None; prev_anchor = None;
        }
        let mv = nav.and_then(|n| q.mul(&n));
        let profit = mv.and_then(|m| m.sub(&c));
        let day = match (mv, prev_anchor) {
            (Some(_), Some(p)) => Dec::from_f64(p)
                .and_then(|pd| nav.and_then(|n| n.sub(&pd)))
                .and_then(|diff| q.mul(&diff)),
            _ => None,
        };
        items.push(TotalsItem {
            group: cat.clone(),
            cost: if pending { Dec::zero() } else { c },
            mv, day, pending });
        let (onav, onav_date) = if pending { (None, None) } else {
            match row.filter(|r| r.dwjz.map(|v| v != 0.0).unwrap_or(false)) {
                Some(r) => (Dec::from_f64(r.dwjz.unwrap()), r.nav_date.clone()),
                None => (None, None),
            }
        };
        let cmv = onav.and_then(|n| q.mul(&n));
        let cprofit = cmv.and_then(|m| m.sub(&c));
        let pend_amt = agg.pending_amount;
        let first = agg.first_date.clone().unwrap_or_default();
        let holding_days = timeutil::Date::parse(&first)
            .map(|d| today.days() - d.days()).unwrap_or(0);
        funds.push(json!({
            "fund_code": code,
            "fund_name": meta.get(code).cloned().unwrap_or_else(|| code.clone()),
            "group_id": cat,
            "group_name": if cat.is_empty() { "未分组".to_string() } else { cat.clone() },
            "nav": nav.map(|n| n.to_f64()),
            "nav_type": nav_type,
            "nav_date": nav_date,
            "confirmed_nav": onav.map(|n| n.to_f64()),
            "confirmed_nav_date": onav_date,
            "confirmed_amount": money(cmv),
            "confirmed_profit": money(cprofit),
            "dividend_mode": prefs.get(code).cloned()
                .unwrap_or_else(|| "reinvest".into()),
            "shares_pending": pending,
            "pending_amount": if pending { money(pend_amt) } else { Value::Null },
            "pending_profit": if pending {
                money(pend_amt.and_then(|a| a.sub(&c))) } else { Value::Null },
            "total_shares": if pending { Value::Null }
                else { json!(q.str_scaled(agg.shares_scale)) },
            "total_cost": money(Some(c)),
            "avg_cost": if q.is_zero() { Value::Null }
                else { json!(timeutil::py_round(c.to_f64() / q.to_f64(), 4)) },
            "market_value": money(mv),
            "profit": money(profit),
            "profit_rate": match profit {
                Some(p) if !c.is_zero() =>
                    json!(timeutil::py_round(p.to_f64() / c.to_f64() * 100.0, 2)),
                _ => Value::Null },
            "day_profit": money(day),
            "holding_days": holding_days,
            "records": agg.records,
        }));
    }
    funds.sort_by(|a, b| {
        let ga = a["group_id"].as_str().unwrap_or("");
        let gb = b["group_id"].as_str().unwrap_or("");
        let ka = (if ga.is_empty() { 1 } else { 0 },
                  cat_idx.get(ga).copied().unwrap_or(cat_idx.len()));
        let kb = (if gb.is_empty() { 1 } else { 0 },
                  cat_idx.get(gb).copied().unwrap_or(cat_idx.len()));
        ka.cmp(&kb).then_with(|| {
            let ma = a["market_value"].as_f64().unwrap_or(0.0);
            let mb = b["market_value"].as_f64().unwrap_or(0.0);
            mb.partial_cmp(&ma).unwrap_or(std::cmp::Ordering::Equal)
        })
    });
    let all: Vec<&TotalsItem> = items.iter().collect();
    let tot = holding_totals(&all);
    // groups in first-appearance order
    let mut group_order: Vec<String> = Vec::new();
    for it in &items {
        if !group_order.contains(&it.group) { group_order.push(it.group.clone()); }
    }
    let groups: Vec<Value> = group_order.iter().map(|g| {
        let members: Vec<&TotalsItem> = items.iter()
            .filter(|it| &it.group == g).collect();
        let mut obj = holding_totals(&members).as_object().cloned().unwrap_or_default();
        let mut out = serde_json::Map::new();
        out.insert("group_id".into(), json!(g));
        out.insert("group_name".into(),
                   json!(if g.is_empty() { "未分组" } else { g.as_str() }));
        out.insert("pending_fund_count".into(),
                   json!(members.iter().filter(|m| m.pending).count()));
        out.append(&mut obj);
        Value::Object(out)
    }).collect();
    let summary = json!({
        "total_market_value": tot["market_value"],
        "total_cost": tot["cost"],
        "total_profit": tot["profit"],
        "total_profit_rate": tot["profit_rate"],
        "profit_estimated": funds.iter().any(|f|
            f["nav_type"] == "estimate" && !f["market_value"].is_null()),
        "total_day_profit": tot["day_profit"],
        "total_day_profit_rate": tot["day_profit_rate"],
        "fund_count": tot["fund_count"],
        "valued_fund_count": tot["valued_fund_count"],
        "pending_fund_count": n_pending,
        "up_count": tot["up_count"], "down_count": tot["down_count"],
        "flat_count": tot["flat_count"],
        "groups": groups,
    });
    ok_json(json!({"summary": summary, "funds": funds, "categories": cats}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn holding_input_checks() {
        assert!(check_amount("100.00").is_ok());
        assert!(check_amount("0").is_err());
        assert!(check_amount("abc").is_err());
        assert!(check_profit("-5").is_ok());
        assert_eq!(check_days("30").unwrap(), 30);
        assert!(check_days("1.5").is_err());
        assert!(check_days("-1").is_err());
        assert!(check_days("36501").is_err());
    }
    #[test]
    fn convert_matches_python() {
        // amount 10000 profit 500 nav 1.25 -> shares 8000, cost 9500
        let today = timeutil::Date { y: 2026, m: 12, d: 24 };
        let (shares, cost, buy) = holding_convert(
            Dec::parse("10000").unwrap(), Dec::parse("500").unwrap(), 30,
            Dec::parse("1.25").unwrap(), today).unwrap();
        assert_eq!((shares.as_str(), cost.as_str(), buy.as_str()),
                   ("8000", "9500", "2026-11-24"));
    }
}
