//! Admin + notice + feedback + features + system/data-source status.
use crate::auth;
use crate::common::*;
use crate::timeutil;
use crate::upstream;
use crate::AppState;
use axum::{
    body::Bytes,
    extract::{ConnectInfo, Path, Query, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::net::SocketAddr;

fn ip_region(st: &AppState, conn: &Connection, ip: Option<&str>) -> String {
    let Some(ip) = ip.filter(|s| !s.is_empty()) else {
        return "暂无记录".into();
    };
    if !auth::is_public_ip(ip) {
        return "内网/未知".into();
    }
    let row = conn.query_row(
        "SELECT country, region, city, fetched_at FROM ip_geo WHERE ip=?1",
        [ip], |r| Ok((r.get::<_, Option<String>>(0)?,
                       r.get::<_, Option<String>>(1)?,
                       r.get::<_, Option<String>>(2)?,
                       r.get::<_, f64>(3)?))).ok();
    let need_fetch = match &row {
        None => true,
        Some((_, region, city, fetched)) =>
            region.as_deref().unwrap_or("").is_empty()
            && city.as_deref().unwrap_or("").is_empty()
            && auth::now_epoch_f64() - fetched >= 7.0 * 86400.0,
    };
    let (country, region, city) = if need_fetch {
        // Python fetches via ip-api (upstream budget ipapi). Shadow /
        // upstream-disabled: no fetch, no cache write -> 未知.
        if !(st.write_enabled && st.store.client.enabled()) {
            return "未知".into();
        }
        let url = format!(
            "http://ip-api.com/json/{ip}?lang=zh-CN&fields=status,country,regionName,city");
        let got = st.store.client.get(&url, None, 2.0, &[], auth::now_epoch_f64())
            .ok().and_then(|resp| resp.json())
            .filter(|d| d.get("status").and_then(|v| v.as_str()) == Some("success"))
            .map(|d| (
                d.get("country").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                d.get("regionName").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                d.get("city").and_then(|v| v.as_str()).unwrap_or("").to_string()));
        let (country, region, city) = got.unwrap_or_default();
        if let Ok(rw) = open_rw(st) {
            let _ = rw.execute(
                "INSERT INTO ip_geo(ip, country, region, city, fetched_at) \
                 VALUES(?1,?2,?3,?4,?5) ON CONFLICT(ip) DO UPDATE SET \
                 country=excluded.country, region=excluded.region, \
                 city=excluded.city, fetched_at=excluded.fetched_at",
                rusqlite::params![ip, country, region, city, auth::now_epoch_f64()]);
        }
        (country, region, city)
    } else {
        let (c, r, ci, _) = row.unwrap();
        (c.unwrap_or_default(), r.unwrap_or_default(), ci.unwrap_or_default())
    };
    let mut parts: Vec<&str> = Vec::new();
    if !country.is_empty() && country != "中国" { parts.push(&country); }
    if !region.is_empty() { parts.push(&region); }
    if !city.is_empty() && city != region { parts.push(&city); }
    if parts.is_empty() { "未知".into() } else { parts.join(" ") }
}

pub async fn admin_list_users(State(st): State<AppState>, headers: HeaderMap,
                              ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    blocking(move || admin_list_users_inner(st, headers, peer)).await
}
fn admin_list_users_inner(st: AppState, headers: HeaderMap,
                              peer: SocketAddr) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let now = auth::now_epoch_f64();
    type Row = (i64, String, i64, i64, String, Option<String>, Option<i64>,
                Option<String>, i64, Option<String>, i64, Option<String>,
                Option<String>, Option<String>, Option<String>);
    let mut rows: Vec<Row> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT u.id, u.username, u.is_admin, u.is_disabled, u.created_at, u.email, \
         u.total_online_seconds, u.last_active_at, \
         (SELECT COUNT(*) FROM user_funds WHERE user_id=u.id), \
         (SELECT MAX(created_at) FROM login_log WHERE user_id=u.id AND success=1), \
         (SELECT COUNT(*) FROM login_log WHERE user_id=u.id AND success=1), \
         (SELECT MAX(last_seen_at) FROM sessions WHERE user_id=u.id), \
         (SELECT last_ip FROM sessions WHERE user_id=u.id \
          AND last_ip IS NOT NULL AND last_ip<>'' \
          ORDER BY COALESCE(last_seen_at, created_at) DESC, created_at DESC LIMIT 1), \
         (SELECT ip FROM login_log WHERE user_id=u.id AND success=1 ORDER BY id DESC LIMIT 1), \
         (SELECT ip FROM login_log WHERE user_id=u.id ORDER BY id DESC LIMIT 1) \
         FROM users u ORDER BY u.created_at, u.id") {
        if let Ok(rs) = stmt.query_map([], |r| Ok((
            r.get(0)?, r.get(1)?, r.get::<_, Option<i64>>(2)?.unwrap_or(0),
            r.get::<_, Option<i64>>(3)?.unwrap_or(0), r.get(4)?,
            r.get::<_, Option<String>>(5)?, r.get::<_, Option<i64>>(6)?,
            r.get::<_, Option<String>>(7)?, r.get(8)?,
            r.get::<_, Option<String>>(9)?, r.get(10)?,
            r.get::<_, Option<String>>(11)?, r.get::<_, Option<String>>(12)?,
            r.get::<_, Option<String>>(13)?, r.get::<_, Option<String>>(14)?))) {
            rows = rs.flatten().collect();
        }
    }
    let mut users = Vec::new();
    for r in rows {
        let last_seen_at = auth::latest_iso(
            &[r.11.as_deref(), r.7.as_deref()]).map(|s| s.to_string());
        let online = last_seen_at.as_deref().and_then(auth::parse_iso)
            .map(|t| now - t <= auth::ONLINE_WINDOW).unwrap_or(false);
        let mut last_logins: Vec<Value> = Vec::new();
        if let Ok(mut stmt) = conn.prepare(
            "SELECT created_at FROM login_log WHERE user_id=?1 AND success=1 \
             ORDER BY id DESC LIMIT 2") {
            if let Ok(rs) = stmt.query_map([r.0], |x| x.get::<_, String>(0)) {
                last_logins = rs.flatten().map(|s| json!(s)).collect();
            }
        }
        let session_ip = r.12.clone().filter(|s| !s.is_empty());
        let last_ip = session_ip.clone()
            .or_else(|| r.13.clone().filter(|s| !s.is_empty()))
            .or_else(|| r.14.clone().filter(|s| !s.is_empty()));
        users.push(json!({
            "id": r.0, "username": r.1, "is_admin": r.2 != 0,
            "is_disabled": r.3 != 0, "created_at": r.4, "fund_count": r.8,
            "last_login": r.9, "email": r.5, "online": online,
            "last_seen_at": last_seen_at,
            "last_ip": last_ip,
            "last_ip_source": if session_ip.is_some() { json!("session") }
                else if last_ip.is_some() { json!("login_log") } else { Value::Null },
            "ip_region": ip_region(&st, &conn, last_ip.as_deref()),
            "total_online_seconds": r.6.unwrap_or(0),
            "login_count": r.10, "last_logins": last_logins,
        }));
    }
    ok_json(json!({"users": users}))
}

pub async fn admin_create_user(State(st): State<AppState>, headers: HeaderMap,
                               ConnectInfo(peer): ConnectInfo<SocketAddr>,
                               body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let username_raw = match req_str(&m, "username") { Ok(v) => v, Err(r) => return r };
    let password = match req_str(&m, "password") { Ok(v) => v, Err(r) => return r };
    let email_raw = match opt_nullable_str(&m, "email") { Ok(v) => v, Err(r) => return r };
    let username = username_raw.trim().to_string();
    if char_len(&username) < 3 || char_len(&username) > 32 {
        return err(StatusCode::BAD_REQUEST, "用户名需 3-32 个字符");
    }
    if char_len(&password) < 6 {
        return err(StatusCode::BAD_REQUEST, "密码至少 6 位");
    }
    let email = match email_raw.as_deref().map(|e| e.trim()).filter(|e| !e.is_empty()) {
        Some(e) => match crate::auth_api::norm_email(e) {
            Ok(v) => Some(v), Err(r) => return r },
        None => None,
    };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    if conn.execute(
        "INSERT INTO users(username, password_hash, created_at, email) VALUES(?1,?2,?3,?4)",
        rusqlite::params![username, auth::hash_password(&password),
                          auth::now_iso(), email]).is_err() {
        return err(StatusCode::CONFLICT, "用户名或邮箱已存在");
    }
    let uid = conn.last_insert_rowid();
    log_admin_op(&conn, admin_id, "user.create", Some("user"),
                 Some(uid.to_string()), Some(&username));
    ok_json(json!({"ok": true, "user_id": uid, "username": username, "email": email}))
}

pub async fn admin_delete_user(State(st): State<AppState>, headers: HeaderMap,
                               ConnectInfo(peer): ConnectInfo<SocketAddr>,
                               Path(user_id): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let user_id = match path_id(&user_id) { Ok(v) => v, Err(r) => return r };
    if user_id == admin_id {
        return err(StatusCode::BAD_REQUEST, "不能删除自己");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let row = conn.query_row(
        "SELECT username, is_admin FROM users WHERE id=?1", [user_id],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<i64>>(1)?.unwrap_or(0))));
    let Ok((username, is_admin)) = row else {
        return err(StatusCode::NOT_FOUND, "用户不存在");
    };
    if is_admin != 0 {
        return err(StatusCode::BAD_REQUEST, "不能删除管理员");
    }
    log_admin_op(&conn, admin_id, "user.delete", Some("user"),
                 Some(user_id.to_string()), Some(&username));
    for table in ["sessions", "user_funds", "user_holdings", "user_holding_prefs",
                  "user_holding_categories", "user_holding_cat_migrated",
                  "user_categories"] {
        let _ = conn.execute(&format!("DELETE FROM {table} WHERE user_id=?1"),
                             [user_id]);
    }
    let _ = conn.execute("DELETE FROM users WHERE id=?1", [user_id]);
    st.est_cache.lock().unwrap().remove(&user_id);
    st.series_cache.lock().unwrap().remove(&user_id);
    ok_json(json!({"ok": true}))
}

pub async fn admin_reset_password(State(st): State<AppState>, headers: HeaderMap,
                                  ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                  Path(user_id): Path<String>,
                                  body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let user_id = match path_id(&user_id) { Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let password = match req_str(&m, "password") { Ok(v) => v, Err(r) => return r };
    if char_len(&password) < 6 {
        return err(StatusCode::BAD_REQUEST, "密码至少 6 位");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let exists: bool = conn.query_row("SELECT 1 FROM users WHERE id=?1",
                                      [user_id], |_| Ok(())).is_ok();
    if !exists {
        return err(StatusCode::NOT_FOUND, "用户不存在");
    }
    let _ = conn.execute("UPDATE users SET password_hash=?1 WHERE id=?2",
                         rusqlite::params![auth::hash_password(&password), user_id]);
    let _ = conn.execute("DELETE FROM sessions WHERE user_id=?1", [user_id]);
    log_admin_op(&conn, admin_id, "user.password", Some("user"),
                 Some(user_id.to_string()), None);
    ok_json(json!({"ok": true}))
}

pub async fn admin_disable_user(State(st): State<AppState>, headers: HeaderMap,
                                ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                Path(user_id): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let user_id = match path_id(&user_id) { Ok(v) => v, Err(r) => return r };
    if user_id == admin_id {
        return err(StatusCode::BAD_REQUEST, "不能停用自己");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let row = conn.query_row(
        "SELECT username, is_admin FROM users WHERE id=?1", [user_id],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<i64>>(1)?.unwrap_or(0))));
    let Ok((username, is_admin)) = row else {
        return err(StatusCode::NOT_FOUND, "用户不存在");
    };
    if is_admin != 0 {
        return err(StatusCode::BAD_REQUEST, "不能停用管理员");
    }
    let _ = conn.execute("UPDATE users SET is_disabled=1 WHERE id=?1", [user_id]);
    let _ = conn.execute("DELETE FROM sessions WHERE user_id=?1", [user_id]);
    log_admin_op(&conn, admin_id, "user.disable", Some("user"),
                 Some(user_id.to_string()), Some(&username));
    st.est_cache.lock().unwrap().remove(&user_id);
    st.series_cache.lock().unwrap().remove(&user_id);
    ok_json(json!({"ok": true}))
}

pub async fn admin_enable_user(State(st): State<AppState>, headers: HeaderMap,
                               ConnectInfo(peer): ConnectInfo<SocketAddr>,
                               Path(user_id): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let user_id = match path_id(&user_id) { Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let username: Option<String> = conn.query_row(
        "SELECT username FROM users WHERE id=?1", [user_id],
        |r| r.get::<_, String>(0)).ok();
    let Some(username) = username else {
        return err(StatusCode::NOT_FOUND, "用户不存在");
    };
    let _ = conn.execute("UPDATE users SET is_disabled=0 WHERE id=?1", [user_id]);
    log_admin_op(&conn, admin_id, "user.enable", Some("user"),
                 Some(user_id.to_string()), Some(&username));
    ok_json(json!({"ok": true}))
}

fn query_limit(q: &HashMap<String, String>) -> Result<i64, Response> {
    match q.get("limit") {
        None => Ok(200),
        Some(s) => s.parse::<i64>()
            .map(|n| n.clamp(1, 500))
            .map_err(|_| err422("limit", "Input should be a valid integer")),
    }
}
pub async fn admin_ops_logs(State(st): State<AppState>, headers: HeaderMap,
                            ConnectInfo(peer): ConnectInfo<SocketAddr>,
                            Query(q): Query<HashMap<String, String>>) -> Response {
    blocking(move || admin_ops_logs_inner(st, headers, peer, q)).await
}
fn admin_ops_logs_inner(st: AppState, headers: HeaderMap,
                            peer: SocketAddr,
                            q: HashMap<String, String>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let limit = match query_limit(&q) { Ok(v) => v, Err(r) => return r };
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let mut conds: Vec<String> = Vec::new();
    let mut params: Vec<rusqlite::types::Value> = Vec::new();
    if let Some(t) = q.get("type").filter(|s| !s.is_empty()) {
        params.push(format!("{}.%", t.trim()).into());
        conds.push(format!("action LIKE ?{}", params.len()));
    }
    if let Some(d) = q.get("date").filter(|s| !s.is_empty()) {
        params.push(d.trim().to_string().into());
        conds.push(format!("substr(created_at, 1, 10) = ?{}", params.len()));
    }
    params.push(limit.into());
    let where_sql = if conds.is_empty() { String::new() }
        else { format!("WHERE {}", conds.join(" AND ")) };
    let sql = format!(
        "SELECT admin_username, action, target_type, target_id, detail, created_at \
         FROM admin_ops_log {where_sql} ORDER BY id DESC LIMIT ?{}", params.len());
    let mut logs = Vec::new();
    if let Ok(mut stmt) = conn.prepare(&sql) {
        if let Ok(rs) = stmt.query_map(
            rusqlite::params_from_iter(params.iter()), |r| Ok(json!({
                "admin": r.get::<_, Option<String>>(0)?,
                "action": r.get::<_, String>(1)?,
                "target_type": r.get::<_, Option<String>>(2)?,
                "target_id": r.get::<_, Option<String>>(3)?,
                "detail": r.get::<_, Option<String>>(4)?,
                "created_at": r.get::<_, String>(5)?}))) {
            logs = rs.flatten().collect();
        }
    }
    ok_json(json!({"logs": logs}))
}

pub async fn admin_login_logs(State(st): State<AppState>, headers: HeaderMap,
                              ConnectInfo(peer): ConnectInfo<SocketAddr>,
                              Query(q): Query<HashMap<String, String>>) -> Response {
    blocking(move || admin_login_logs_inner(st, headers, peer, q)).await
}
fn admin_login_logs_inner(st: AppState, headers: HeaderMap,
                              peer: SocketAddr,
                              q: HashMap<String, String>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let limit = match query_limit(&q) { Ok(v) => v, Err(r) => return r };
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let mut logs = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT username, user_id, success, ip, user_agent, created_at \
         FROM login_log ORDER BY id DESC LIMIT ?1") {
        if let Ok(rs) = stmt.query_map([limit], |r| Ok(json!({
            "username": r.get::<_, String>(0)?,
            "user_id": r.get::<_, Option<i64>>(1)?,
            "success": r.get::<_, i64>(2)? != 0,
            "ip": r.get::<_, Option<String>>(3)?,
            "user_agent": truncate_chars(
                &r.get::<_, Option<String>>(4)?.unwrap_or_default(), 120),
            "created_at": r.get::<_, String>(5)?}))) {
            logs = rs.flatten().collect();
        }
    }
    ok_json(json!({"logs": logs}))
}

// ---------------- notice ----------------
pub async fn get_notice(State(st): State<AppState>, headers: HeaderMap,
                        ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = current_user(&st, &headers, Some(peer)) { return r; }
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let row = conn.query_row(
        "SELECT message, created_at FROM admin_notice WHERE id=1", [],
        |r| Ok((r.get::<_, String>(0)?,
                r.get::<_, rusqlite::types::Value>(1)?))).ok();
    match row {
        None => ok_json(json!({"message": null, "created_at": null})),
        Some((message, created)) => {
            let created = match created {
                rusqlite::types::Value::Real(f) => json!(f),
                rusqlite::types::Value::Integer(i) => json!(i),
                rusqlite::types::Value::Text(s) => json!(s),
                _ => Value::Null,
            };
            ok_json(json!({"message": message, "created_at": created}))
        }
    }
}
pub async fn admin_publish_notice(State(st): State<AppState>, headers: HeaderMap,
                                  ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                  body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let raw = match req_str(&m, "message") { Ok(v) => v, Err(r) => return r };
    let msg = raw.trim().to_string();
    if msg.is_empty() {
        return err(StatusCode::BAD_REQUEST, "通知内容不能为空");
    }
    if char_len(&msg) > 500 {
        return err(StatusCode::BAD_REQUEST, "通知内容最多 500 字");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let _ = conn.execute(
        "INSERT INTO admin_notice(id, message, created_at) VALUES(1,?1,?2) \
         ON CONFLICT(id) DO UPDATE SET message=excluded.message, \
         created_at=excluded.created_at",
        rusqlite::params![msg, auth::now_epoch_f64()]);
    log_admin_op(&conn, admin_id, "notice.publish", Some("notice"),
                 Some("1".into()), Some(&truncate_chars(&msg, 120)));
    ok_json(json!({"ok": true}))
}
pub async fn admin_clear_notice(State(st): State<AppState>, headers: HeaderMap,
                                ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let _ = conn.execute("DELETE FROM admin_notice WHERE id=1", []);
    log_admin_op(&conn, admin_id, "notice.clear", Some("notice"),
                 Some("1".into()), None);
    ok_json(json!({"ok": true}))
}

// ---------------- feedback ----------------
fn feedback_image_ext(raw: &[u8]) -> Option<&'static str> {
    if raw.starts_with(b"\x89PNG\r\n\x1a\n") { return Some("png"); }
    if raw.starts_with(b"\xff\xd8\xff") { return Some("jpg"); }
    if raw.starts_with(b"GIF87a") || raw.starts_with(b"GIF89a") { return Some("gif"); }
    if raw.starts_with(b"BM") { return Some("bmp"); }
    if raw.len() >= 12 && &raw[0..4] == b"RIFF" && &raw[8..12] == b"WEBP" {
        return Some("webp");
    }
    None
}
struct Part { name: String, filename: Option<String>, data: Vec<u8> }
fn parse_multipart(body: &[u8], content_type: &str) -> Option<Vec<Part>> {
    let boundary = content_type.split("boundary=").nth(1)?
        .trim().trim_matches('"').to_string();
    let delim = format!("--{boundary}").into_bytes();
    let mut parts = Vec::new();
    let mut starts: Vec<usize> = Vec::new();
    let mut i = 0;
    while i + delim.len() <= body.len() {
        if &body[i..i + delim.len()] == delim.as_slice() {
            starts.push(i);
            i += delim.len();
        } else { i += 1; }
    }
    for w in starts.windows(2) {
        let seg = &body[w[0] + delim.len()..w[1]];
        let seg = if seg.starts_with(b"\r\n") { &seg[2..] }
            else if seg.starts_with(b"\n") { &seg[1..] } else { seg };
        let seg = if seg.ends_with(b"\r\n") { &seg[..seg.len() - 2] }
            else if seg.ends_with(b"\n") { &seg[..seg.len() - 1] } else { seg };
        let split = seg.windows(4).position(|x| x == b"\r\n\r\n")
            .map(|p| (p, 4))
            .or_else(|| seg.windows(2).position(|x| x == b"\n\n").map(|p| (p, 2)))?;
        let head = String::from_utf8_lossy(&seg[..split.0]).to_lowercase();
        let data = seg[split.0 + split.1..].to_vec();
        let name = head.split("name=\"").nth(1)
            .and_then(|s| s.split('"').next())?.to_string();
        let filename = head.split("filename=\"").nth(1)
            .and_then(|s| s.split('"').next()).map(|s| s.to_string());
        parts.push(Part { name, filename, data });
    }
    Some(parts)
}
pub async fn submit_feedback(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>,
                             body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let ct = headers.get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok()).unwrap_or("");
    let Some(parts) = parse_multipart(&body, ct) else {
        return err422("description", "Field required");
    };
    let field = |name: &str| parts.iter().find(|p| p.name == name)
        .map(|p| String::from_utf8_lossy(&p.data).to_string());
    let Some(description) = field("description") else {
        return err422("description", "Field required");
    };
    let desc = description.trim().to_string();
    if desc.is_empty() {
        return err(StatusCode::BAD_REQUEST, "问题描述不能为空");
    }
    if char_len(&desc) > 2000 {
        return err(StatusCode::BAD_REQUEST, "问题描述最多 2000 字");
    }
    let shot = parts.iter().find(|p| p.name == "screenshot"
                                 && p.filename.is_some());
    let (raw, ext) = match shot {
        Some(p) if !p.data.is_empty() => {
            match feedback_image_ext(&p.data) {
                Some(ext) => (Some(p.data.clone()), Some(ext)),
                None => return err(StatusCode::BAD_REQUEST, "不是有效的图片文件"),
            }
        }
        _ => (None, None),
    };
    let page = truncate_chars(&field("page").unwrap_or_default(), 100);
    let app_version = {
        let v = truncate_chars(&field("app_version").unwrap_or_default(), 50);
        if v.is_empty() { crate::APP_VERSION.to_string() } else { v }
    };
    let now = auth::now_iso();
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let _ = conn.execute(
        "INSERT INTO feedback_tickets(user_id, description, screenshot_path, \
         page, app_version, user_agent, status, created_at, updated_at) \
         VALUES(?1,?2,NULL,?3,?4,?5,'pending',?6,?6)",
        rusqlite::params![uid, desc, page, app_version,
                          truncate_chars(&user_agent(&headers), 200), now]);
    let tid = conn.last_insert_rowid();
    if let (Some(raw), Some(ext)) = (raw, ext) {
        let dir = std::path::Path::new(&*st.feedback_dir);
        if std::fs::create_dir_all(dir).is_ok()
            && std::fs::write(dir.join(format!("{tid}.{ext}")), &raw).is_ok() {
            let _ = conn.execute(
                "UPDATE feedback_tickets SET screenshot_path=?1 WHERE id=?2",
                rusqlite::params![format!("feedback_shots/{tid}.{ext}"), tid]);
        }
    }
    ok_json(json!({"id": tid, "status": "pending"}))
}
fn feedback_dict(r: &rusqlite::Row, with_username: bool) -> rusqlite::Result<Value> {
    let mut d = json!({
        "id": r.get::<_, i64>(0)?, "user_id": r.get::<_, i64>(1)?,
        "description": r.get::<_, String>(2)?,
        "has_screenshot": r.get::<_, Option<String>>(3)?
            .map(|s| !s.is_empty()).unwrap_or(false),
        "page": r.get::<_, String>(4)?, "app_version": r.get::<_, String>(5)?,
        "user_agent": r.get::<_, String>(6)?, "status": r.get::<_, String>(7)?,
        "created_at": r.get::<_, String>(8)?, "updated_at": r.get::<_, String>(9)?,
    });
    if with_username {
        d["username"] = json!(r.get::<_, Option<String>>(10)?);
    }
    Ok(d)
}
const FEEDBACK_COLS: &str = "f.id, f.user_id, f.description, f.screenshot_path, \
    f.page, f.app_version, f.user_agent, f.status, f.created_at, f.updated_at";
pub async fn my_feedback(State(st): State<AppState>, headers: HeaderMap,
                         ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let mut tickets = Vec::new();
    let sql = format!("SELECT {FEEDBACK_COLS} FROM feedback_tickets f \
                       WHERE f.user_id=?1 ORDER BY f.id DESC");
    if let Ok(mut stmt) = conn.prepare(&sql) {
        if let Ok(rs) = stmt.query_map([uid], |r| feedback_dict(r, false)) {
            tickets = rs.flatten().collect();
        }
    }
    ok_json(json!({"tickets": tickets}))
}
pub async fn close_feedback(State(st): State<AppState>, headers: HeaderMap,
                            ConnectInfo(peer): ConnectInfo<SocketAddr>,
                            Path(ticket_id): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let ticket_id = match path_id(&ticket_id) { Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let status: Option<String> = conn.query_row(
        "SELECT status FROM feedback_tickets WHERE id=?1 AND user_id=?2",
        rusqlite::params![ticket_id, uid], |r| r.get(0)).ok();
    match status.as_deref() {
        None => err(StatusCode::NOT_FOUND, "工单不存在"),
        Some("closed") => err(StatusCode::BAD_REQUEST, "工单已关闭"),
        Some(_) => {
            let _ = conn.execute(
                "UPDATE feedback_tickets SET status='closed', updated_at=?1 WHERE id=?2",
                rusqlite::params![auth::now_iso(), ticket_id]);
            ok_json(json!({"ok": true, "status": "closed"}))
        }
    }
}
pub async fn feedback_screenshot(State(st): State<AppState>, headers: HeaderMap,
                                 ConnectInfo(peer): ConnectInfo<SocketAddr>,
                                 Path(ticket_id): Path<String>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let ticket_id = match path_id(&ticket_id) { Ok(v) => v, Err(r) => return r };
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let row = conn.query_row(
        "SELECT screenshot_path, user_id FROM feedback_tickets WHERE id=?1",
        [ticket_id], |r| Ok((r.get::<_, Option<String>>(0)?,
                              r.get::<_, i64>(1)?))).ok();
    let Some((Some(path), owner)) = row else {
        return err(StatusCode::NOT_FOUND, "截图不存在");
    };
    if path.is_empty() {
        return err(StatusCode::NOT_FOUND, "截图不存在");
    }
    let is_admin: i64 = conn.query_row(
        "SELECT is_admin FROM users WHERE id=?1", [uid],
        |r| r.get::<_, Option<i64>>(0)).ok().flatten().unwrap_or(0);
    if owner != uid && is_admin == 0 {
        return err(StatusCode::NOT_FOUND, "截图不存在");
    }
    let name = std::path::Path::new(&path).file_name()
        .map(|s| s.to_string_lossy().to_string()).unwrap_or_default();
    let file = std::path::Path::new(&*st.feedback_dir).join(&name);
    let Ok(bytes) = std::fs::read(&file) else {
        return err(StatusCode::NOT_FOUND, "截图不存在");
    };
    let media = match name.rsplit('.').next().unwrap_or("") {
        "png" => "image/png", "jpg" => "image/jpeg", "gif" => "image/gif",
        "bmp" => "image/bmp", "webp" => "image/webp", _ => "image/png",
    };
    ([(header::CONTENT_TYPE, media)], bytes).into_response()
}
pub async fn admin_list_feedback(State(st): State<AppState>, headers: HeaderMap,
                                 ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let mut tickets = Vec::new();
    let sql = format!("SELECT {FEEDBACK_COLS}, u.username FROM feedback_tickets f \
                       LEFT JOIN users u ON u.id=f.user_id ORDER BY f.id DESC");
    if let Ok(mut stmt) = conn.prepare(&sql) {
        if let Ok(rs) = stmt.query_map([], |r| feedback_dict(r, true)) {
            tickets = rs.flatten().collect();
        }
    }
    ok_json(json!({"tickets": tickets}))
}
pub async fn admin_mark_feedback_processed(
    State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(ticket_id): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let admin_id = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let ticket_id = match path_id(&ticket_id) { Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let status: Option<String> = conn.query_row(
        "SELECT status FROM feedback_tickets WHERE id=?1",
        [ticket_id], |r| r.get(0)).ok();
    match status.as_deref() {
        None => err(StatusCode::NOT_FOUND, "工单不存在"),
        Some("pending") => {
            let _ = conn.execute(
                "UPDATE feedback_tickets SET status='processed', updated_at=?1 WHERE id=?2",
                rusqlite::params![auth::now_iso(), ticket_id]);
            log_admin_op(&conn, admin_id, "feedback.processed",
                         Some("feedback"), Some(ticket_id.to_string()), None);
            ok_json(json!({"ok": true, "status": "processed"}))
        }
        Some(_) => err(StatusCode::BAD_REQUEST, "只有待处理的工单可以标为已处理"),
    }
}

// ---------------- features ----------------
const FEATURE_KEYS: [&str; 1] = ["feedback"];
pub async fn unseen_features(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let mut seen: Vec<String> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT feature_key FROM feature_seen WHERE user_id=?1") {
        if let Ok(rs) = stmt.query_map([uid], |r| r.get::<_, String>(0)) {
            seen = rs.flatten().collect();
        }
    }
    ok_json(json!({"unseen": FEATURE_KEYS.iter()
        .filter(|k| !seen.iter().any(|s| s == *k)).collect::<Vec<_>>()}))
}
pub async fn mark_feature_seen(State(st): State<AppState>, headers: HeaderMap,
                               ConnectInfo(peer): ConnectInfo<SocketAddr>,
                               Path(key): Path<String>) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    if !FEATURE_KEYS.contains(&key.as_str()) {
        return err(StatusCode::BAD_REQUEST, "未知功能");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let _ = conn.execute(
        "INSERT INTO feature_seen(user_id, feature_key, seen_at) VALUES(?1,?2,?3) \
         ON CONFLICT(user_id, feature_key) DO UPDATE SET seen_at=excluded.seen_at",
        rusqlite::params![uid, key, auth::now_iso()]);
    ok_json(json!({"ok": true, "key": key}))
}

// ---------------- prewarm / data-sources / system-status ----------------
fn prewarm_enabled() -> bool {
    std::env::var("PREWARM_ENABLED").map(|v| v.trim() != "0").unwrap_or(true)
}
fn prewarm_per_min() -> f64 {
    let v: f64 = std::env::var("PREWARM_PER_MIN").ok()
        .and_then(|s| s.trim().parse().ok()).unwrap_or(1.0);
    if v <= 0.0 { 1.0 } else { v }
}
fn prewarm_counts(conn: &Connection) -> Value {
    let mut counts = serde_json::Map::new();
    counts.insert("done".into(), json!(0));
    counts.insert("pending".into(), json!(0));
    counts.insert("failed".into(), json!(0));
    if let Ok(mut stmt) = conn.prepare(
        "SELECT status, COUNT(*) FROM prewarm_queue GROUP BY status") {
        if let Ok(rs) = stmt.query_map([], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, i64>(1)?))) {
            for (status, n) in rs.flatten() {
                counts.insert(status, json!(n));
            }
        }
    }
    let total: i64 = counts.values().filter_map(|v| v.as_i64()).sum();
    counts.insert("total".into(), json!(total));
    Value::Object(counts)
}
fn prewarm_next_code(conn: &Connection) -> Option<String> {
    let now = auth::now_epoch_f64();
    let mut rows: Vec<(String, String, i64, f64)> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT fund_code, status, attempts, updated_at FROM prewarm_queue \
         WHERE status IN ('pending', 'failed') \
         ORDER BY priority DESC, attempts ASC, updated_at ASC") {
        if let Ok(rs) = stmt.query_map([], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, String>(1)?,
            r.get::<_, i64>(2)?, r.get::<_, f64>(3)?))) {
            rows = rs.flatten().collect();
        }
    }
    for (code, status, attempts, updated) in rows {
        if status == "failed" {
            if now - updated >= 86400.0 { return Some(code); }
            continue;
        }
        if now - updated >= (60.0 * attempts as f64).min(1800.0) {
            return Some(code);
        }
    }
    None
}
pub async fn admin_prewarm(State(st): State<AppState>, headers: HeaderMap,
                           ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let counts = prewarm_counts(&conn);
    let paused_until = *st.store.bg.prewarm_paused_until.lock().unwrap();
    let paused = paused_until > auth::now_epoch_f64();
    ok_json(json!({"enabled": prewarm_enabled(), "per_min": prewarm_per_min(),
                   "total": counts["total"], "done": counts["done"],
                   "pending": counts["pending"], "failed": counts["failed"],
                   "paused": paused,
                   "paused_until": if paused {
                       json!(auth::iso_of_epoch(paused_until))
                   } else { Value::Null }}))
}

pub async fn admin_data_sources(State(st): State<AppState>, headers: HeaderMap,
                                ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let now = auth::now_epoch_f64();
    let snap: HashMap<String, Value> = {
        st.store.client.snapshot(now).into_iter()
            .filter_map(|row| {
                let k = row.get("key").and_then(|k| k.as_str())?.to_string();
                Some((k, row))
            }).collect()
    };
    let fuyao_configured = std::env::var("FUYAO_API_KEY")
        .map(|v| !v.trim().is_empty()).unwrap_or(false);
    let ocr_configured = std::env::var("OCRSPACE_API_KEY")
        .map(|v| !v.trim().is_empty()).unwrap_or(false);
    let iso = |v: &Value| -> Value {
        match auth::iso_opt(v.as_f64()) {
            Some(s) => json!(s), None => Value::Null }
    };
    let mut by_key: HashMap<String, Value> = HashMap::new();
    let mut items: Vec<Value> = Vec::new();
    for spec in upstream::SPECS {
        let row = snap.get(spec.key).cloned().unwrap_or(json!({}));
        let unconfigured = (spec.key.starts_with("fuyao_") && !fuyao_configured)
            || (spec.key == "ocrspace" && !ocr_configured);
        let ok = row["success_count"].as_i64().unwrap_or(0);
        let fail = row["fail_count"].as_i64().unwrap_or(0);
        let status = if unconfigured { "未配置" }
            else if ok == 0 && fail == 0 { "无记录" }
            else if row["last_ok"].as_f64().unwrap_or(0.0)
                >= row["last_fail"].as_f64().unwrap_or(0.0) { "成功" }
            else { "失败" };
        let last_time = {
            let t = row["last_ok"].as_f64().unwrap_or(0.0)
                .max(row["last_fail"].as_f64().unwrap_or(0.0));
            match auth::iso_opt(if t == 0.0 { None } else { Some(t) }) {
                Some(s) => json!(s), None => Value::Null }
        };
        let item = json!({
            "key": spec.key, "name": spec.name, "provider": spec.provider,
            "purpose": spec.purpose, "role": spec.role,
            "last_status": status, "last_time": last_time,
            "last_error": if status == "失败" { row["last_error"].clone() }
                          else { Value::Null },
            "success_count": ok, "fail_count": fail,
            "health": if unconfigured { json!("未配置") } else { row["health"].clone() },
            "budget_per_min": row["budget_per_min"],
            "eff_per_min": row["eff_per_min"],
            "used_last_min": row["used_last_min"],
            "concurrency": row["concurrency"],
            "eff_concurrency": row["eff_concurrency"],
            "in_flight": row["in_flight"],
            "breaker_fails": row["breaker_fails"],
            "breaker_secs": row["breaker_secs"],
            "breaker_until": iso(&row["breaker_until"]),
            "throttle_level": row["throttle_level"],
            "silence_state": row["silence_state"],
            "silence_until": iso(&row["silence_until"]),
            "fail_rate_5m": row["fail_rate_5m"],
            "consec_fail": row["consec_fail"],
            "last_ok": iso(&row["last_ok"]),
            "last_fail": iso(&row["last_fail"]),
            "last_fail_error": row["last_error"],
        });
        by_key.insert(spec.key.to_string(), item.clone());
        items.push(item);
    }
    let mut groups = Vec::new();
    for gname in upstream::GROUP_ORDER {
        let members: Vec<Value> = upstream::SPECS.iter()
            .filter(|s| s.group == *gname)
            .filter_map(|s| by_key.get(s.key).cloned()).collect();
        let ran: Vec<&Value> = members.iter()
            .filter(|m| ["成功", "失败"].contains(
                &m["last_status"].as_str().unwrap_or(""))).collect();
        let gstatus = if ran.iter().any(|m| m["last_status"] == "成功") { "正常" }
            else if !ran.is_empty() { "异常" } else { "无记录" };
        groups.push(json!({
            "group": gname,
            "has_fallback": members.iter().any(|m| m["role"] == "兜底"),
            "group_status": gstatus,
            "sources": members,
        }));
    }
    ok_json(json!({"version": crate::APP_VERSION,
                   "now": auth::iso_of_epoch(now),
                   "data_flow_ok": st.store.client.data_flow_ok(now),
                   "fuyao_configured": fuyao_configured,
                   "sources": items, "groups": groups}))
}

const BOARD_LABELS: &[(&str, &str)] = &[
    ("returns_all", "涨幅榜（全部）"), ("returns_gp", "涨幅榜（股票）"),
    ("returns_hh", "涨幅榜（混合）"), ("returns_zq", "涨幅榜（债券）"),
    ("returns_zs", "涨幅榜（指数）"), ("returns_qdii", "涨幅榜（QDII）"),
    ("returns_fof", "涨幅榜（FOF）"),
    ("vol3_top", "波动率/收益波动比池（全部）"), ("vol3_gp", "波动率池（股票）"),
    ("vol3_hh", "波动率池（混合）"), ("vol3_zq", "波动率池（债券）"),
    ("vol3_zs", "波动率池（指数）"), ("vol3_qdii", "波动率池（QDII）"),
    ("vol3_fof", "波动率池（FOF）"), ("qdii_us_v3", "美股占比榜"),
    ("sector_flow", "板块资金流（行业）"),
    ("sector_flow_concept", "板块资金流（概念）"),
    ("stock_flow", "个股资金流"),
];
fn board_label(key: &str) -> &str {
    BOARD_LABELS.iter().find(|(k, _)| *k == key)
        .map(|(_, v)| *v).unwrap_or(key)
}
fn board_ttl(key: &str) -> Option<i64> {
    if key.starts_with("returns_") { Some(12 * 3600) }
    else if key.starts_with("vol3_") { Some(24 * 3600) }
    else if key == "qdii_us_v3" { Some(7 * 86400) }
    else if key == "sector_flow" || key == "sector_flow_concept" { Some(60) }
    else if key == "stock_flow" { Some(300) }
    else { None }
}
fn system_files(base: &str) -> Value {
    fn walk(path: &std::path::Path, rel: &str,
            counter: &mut (usize, bool)) -> Value {
        let name = path.file_name().map(|s| s.to_string_lossy().to_string())
            .unwrap_or_default();
        let mut children: Vec<Value> = Vec::new();
        let mut size: u64 = 0;
        let mut entries: Vec<std::path::PathBuf> = std::fs::read_dir(path)
            .map(|rd| rd.flatten().map(|e| e.path()).collect())
            .unwrap_or_default();
        entries.sort_by_key(|p| {
            let is_dir = p.is_dir();
            (!is_dir, p.file_name().map(|s| s.to_string_lossy().to_lowercase())
                .unwrap_or_default())
        });
        for p in entries {
            if counter.0 >= 500 { counter.1 = true; break; }
            let pname = p.file_name().map(|s| s.to_string_lossy().to_string())
                .unwrap_or_default();
            if ["venv", "__pycache__", ".git"].contains(&pname.as_str()) { continue; }
            counter.0 += 1;
            let child_rel = if rel.is_empty() { pname.clone() }
                else { format!("{rel}/{pname}") };
            let is_symlink = p.symlink_metadata()
                .map(|m| m.file_type().is_symlink()).unwrap_or(false);
            if p.is_dir() && !is_symlink {
                let child = walk(&p, &child_rel, counter);
                size += child["size"].as_u64().unwrap_or(0);
                children.push(child);
            } else {
                let fsize = std::fs::metadata(&p).map(|m| m.len()).unwrap_or(0);
                size += fsize;
                children.push(json!({"name": pname, "path": child_rel,
                                     "is_dir": false, "size": fsize,
                                     "children": []}));
            }
        }
        json!({"name": name, "path": rel, "is_dir": true,
               "size": size, "children": children})
    }
    let base_path = std::path::Path::new(base);
    let mut counter = (0usize, false);
    let mut tree = walk(base_path, "", &mut counter);
    tree["name"] = json!(base_path.file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| base.to_string()));
    json!({"tree": tree, "total_entries": counter.0, "truncated": counter.1})
}
fn last_backup_at(base: &str) -> Option<String> {
    let dir = std::path::Path::new(base).join("backups");
    let mut names: Vec<String> = std::fs::read_dir(&dir).ok()?
        .flatten().map(|e| e.file_name().to_string_lossy().to_string())
        .filter(|n| n.starts_with("fund-backup-")
                 && (n.ends_with(".db") || n.ends_with(".db.gz")))
        .collect();
    names.sort();
    let name = names.pop()?;
    let stem = name.trim_end_matches(".gz").trim_end_matches(".db");
    if let Ok(text) = std::fs::read_to_string(dir.join(format!("{stem}.json"))) {
        if let Ok(meta) = serde_json::from_str::<Value>(&text) {
            if let Some(s) = meta.get("created_at").and_then(|v| v.as_str()) {
                if !s.is_empty() { return Some(s.to_string()); }
            }
        }
    }
    // fund-backup-YYYYMMDD-HHMMSS in CN time
    let stamp = stem.strip_prefix("fund-backup-")?;
    if stamp.len() == 15 {
        return Some(format!("{}-{}-{}T{}:{}:{}+08:00",
            &stamp[0..4], &stamp[4..6], &stamp[6..8],
            &stamp[9..11], &stamp[11..13], &stamp[13..15]));
    }
    None
}

pub async fn admin_system_status(State(st): State<AppState>, headers: HeaderMap,
                                 ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    blocking(move || admin_system_status_inner(st, headers, peer)).await
}
fn admin_system_status_inner(st: AppState, headers: HeaderMap,
                                 peer: SocketAddr) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let now = auth::now_epoch_f64();
    let today_cn = timeutil::cn(now as i64).date.iso();
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let one = |sql: &str| -> f64 {
        conn.query_row(sql, [], |r| r.get::<_, Option<f64>>(0))
            .ok().flatten().unwrap_or(0.0)
    };
    let one_today = |sql: &str| -> f64 {
        conn.query_row(sql, [&today_cn], |r| r.get::<_, Option<f64>>(0))
            .ok().flatten().unwrap_or(0.0)
    };
    let beta_last_at = auth::iso_opt({
        let v = one("SELECT MAX(updated_at) FROM fund_beta");
        if v == 0.0 { None } else { Some(v) }
    });
    let counts = prewarm_counts(&conn);
    // DB count stats cached 60s (Python _admin_stats_cache); boards,
    // errors, workers and prewarm counts below stay live.
    let cached_stats = {
        let cache = st.admin_stats_cache.lock().unwrap();
        match &*cache {
            Some((at, db, stats))
                if db == &*st.db_path && now - at < 60.0 => {
                let mut stats = stats.clone();
                stats["prewarm"] = counts.clone();
                Some(stats)
            }
            _ => None,
        }
    };
    let stats = if let Some(stats) = cached_stats {
        stats
    } else {
    let stats = json!({
        "users": one("SELECT COUNT(*) FROM users") as i64,
        "watchlist_funds": one("SELECT COUNT(DISTINCT fund_code) FROM user_funds") as i64,
        "watchlist_rows": one("SELECT COUNT(*) FROM user_funds") as i64,
        "holdings_cached": one("SELECT COUNT(*) FROM holdings_cache") as i64,
        "nav_cached": one("SELECT COUNT(*) FROM nav_cache") as i64,
        "beta_ok": one("SELECT COUNT(*) FROM fund_beta WHERE n>0") as i64,
        "beta_skip": one("SELECT COUNT(*) FROM fund_beta WHERE n=0") as i64,
        "bond_beta_ok": one("SELECT COUNT(*) FROM fund_bond_beta WHERE n>0") as i64,
        "beta_last_at": beta_last_at,
        "stock_position_cached": one("SELECT COUNT(*) FROM fund_stock_position") as i64,
        "fund_type_cached": one("SELECT COUNT(*) FROM fund_type_cache") as i64,
        "daily_stocks": one("SELECT COUNT(DISTINCT secid) FROM stock_daily_cache") as i64,
        "daily_rows": one("SELECT COUNT(*) FROM stock_daily_cache") as i64,
        "trends_rows": one("SELECT COUNT(*) FROM stock_trends_cache") as i64,
        "trends_today": one_today(
            "SELECT COUNT(*) FROM stock_trends_cache WHERE date=?1") as i64,
        "industry_cached": one(
            "SELECT COUNT(*) FROM stock_industry WHERE industry IS NOT NULL") as i64,
        "prewarm": counts,
    });
    {
        let mut bare = stats.clone();
        if let Some(obj) = bare.as_object_mut() { obj.remove("prewarm"); }
        *st.admin_stats_cache.lock().unwrap() =
            Some((now, (*st.db_path).clone(), bare));
    }
    stats
    };
    // boards
    let mut board_rows: Vec<(String, String)> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT key, fetched_at FROM rank_cache ORDER BY key") {
        if let Ok(rs) = stmt.query_map([], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, String>(1)?))) {
            board_rows = rs.flatten().collect();
        }
    }
    let mut boards: Vec<Value> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for (key, fetched_at) in &board_rows {
        seen.push(key.clone());
        let ttl = board_ttl(key);
        let fetched_epoch = auth::parse_iso(fetched_at);
        let (fresh, next_refresh) = match (ttl, fetched_epoch) {
            (Some(ttl), Some(t)) => (
                json!(now - t < ttl as f64),
                json!(auth::iso_of_epoch(t + ttl as f64))),
            (Some(_), None) => (json!(false), Value::Null),
            _ => (Value::Null, Value::Null),
        };
        boards.push(json!({
            "key": key, "label": board_label(key), "ready": true,
            "fresh": fresh, "fetched_at": fetched_at,
            "next_refresh": next_refresh,
            "computing": st.store.bg.rank_computing(key)}));
    }
    for key in ["returns_all", "vol3_top", "qdii_us_v3", "sector_flow",
                "sector_flow_concept", "stock_flow"] {
        if !seen.iter().any(|k| k == key) {
            boards.push(json!({
                "key": key, "label": board_label(key), "ready": false,
                "fresh": false, "fetched_at": null, "next_refresh": null,
                "computing": st.store.bg.rank_computing(key)}));
        }
    }
    // workers: real background-loop state (nulls when FUND_BG_ENABLE
    // is off and loops never ran).
    let pending = counts["pending"].as_i64().unwrap_or(0);
    let eta_seconds = if prewarm_enabled() && pending > 0 {
        Some((pending as f64 / prewarm_per_min() * 60.0) as i64)
    } else { None };
    let next_code = prewarm_next_code(&conn);
    let worker = |name: &str, extra: Value| -> Value {
        let stat = st.store.bg.stat(name);
        let mut base = json!({
            "last_run": auth::iso_opt(stat.last_run),
            "last_result": stat.last_result,
            "next_run": auth::iso_opt(stat.next_run)});
        if let (Some(b), Some(e)) = (base.as_object_mut(), extra.as_object()) {
            for (k, v) in e { b.insert(k.clone(), v.clone()); }
        }
        base
    };
    let prewarm_current =
        st.store.bg.prewarm_current.lock().unwrap().clone();
    let pu = *st.store.bg.prewarm_paused_until.lock().unwrap();
    let prewarm_paused = pu > now;
    let prewarm_paused_until = if prewarm_paused {
        json!(auth::iso_of_epoch(pu)) } else { Value::Null };
    let workers = json!({
        "prewarm": worker("prewarm", json!({
            "enabled": prewarm_enabled(), "per_min": prewarm_per_min(),
            "current": prewarm_current, "counts": counts,
            "paused": prewarm_paused, "paused_until": prewarm_paused_until,
            "eta_seconds": eta_seconds,
            "eta_at": eta_seconds.map(|e| auth::iso_of_epoch(now + e as f64)),
            "next_code": next_code})),
        "quote_warm": worker("quote_warm", json!({})),
        "est_warm": worker("est_warm", json!({})),
        "etf_flow": worker("etf_flow", json!({})),
        "barometer": worker("barometer", json!({})),
        "trends_warm": worker("trends_warm", json!({})),
        "rank_warm": worker("rank_warm", json!({})),
        "backup": worker("backup",
            json!({"last_backup_at": last_backup_at(&st.base_dir)})),
        "beta": worker("beta", json!({"last_beta_at": beta_last_at})),
        "beta_backfill": worker("beta_backfill", json!({})),
        "sector_themes": worker("sector_themes", json!({})),
        "market_cn_refresh": worker("market_cn_refresh", json!({})),
    });
    // next tasks
    let cn_now = timeutil::cn(now as i64);
    let mut next_backup_cn = timeutil::DateTime {
        date: cn_now.date, hour: 1, min: 0, sec: 0 };
    if timeutil::epoch_at(next_backup_cn, 8) <= now as i64 {
        next_backup_cn.date = next_backup_cn.date.add(1);
    }
    let mut next_beta_cn = timeutil::DateTime {
        date: cn_now.date, hour: 15, min: 35, sec: 0 };
    if timeutil::epoch_at(next_beta_cn, 8) <= now as i64 {
        next_beta_cn.date = next_beta_cn.date.add(1);
    }
    let mut next_tasks: Vec<Value> = Vec::new();
    if prewarm_enabled() {
        next_tasks.push(json!({
            "name": "排行榜预热补全", "at": auth::iso_of_epoch(now),
            "detail": match &next_code {
                Some(c) => format!("下一只 {c}"),
                None => "队列已空/等待退避".to_string() }}));
    }
    next_tasks.push(json!({
        "name": "每日自动备份",
        "at": auth::iso_of_epoch(timeutil::epoch_at(next_backup_cn, 8) as f64),
        "detail": "每天 01:00（北京时间），保留最近 10 份"}));
    next_tasks.push(json!({
        "name": "β 每日重算",
        "at": auth::iso_of_epoch(timeutil::epoch_at(next_beta_cn, 8) as f64),
        "detail": "每天 15:35（北京时间）重算自选基金 β/可信度"}));
    for (wname, label) in [("quote_warm", "行情预热"),
                           ("trends_warm", "分时预热"),
                           ("rank_warm", "榜单预热检查")] {
        if let Some(at) = workers[wname]["next_run"].as_str() {
            next_tasks.push(json!({
                "name": label, "at": at, "detail": "后台循环"}));
        }
    }
    for b in &boards {
        if let Some(at) = b["next_refresh"].as_str() {
            next_tasks.push(json!({
                "name": format!("榜单刷新 · {}", b["label"].as_str().unwrap_or("")),
                "at": at, "detail": "缓存到期后后台重算"}));
        }
    }
    next_tasks.sort_by(|a, b| a["at"].as_str().unwrap_or("")
        .cmp(b["at"].as_str().unwrap_or("")));
    // errors 24h
    let mut err_groups: Vec<Value> = Vec::new();
    let mut total_24h = 0i64;
    if let Ok(mut stmt) = conn.prepare(
        "SELECT source, COUNT(*), MAX(ts) FROM system_errors WHERE ts>=?1 \
         GROUP BY source ORDER BY COUNT(*) DESC, MAX(ts) DESC") {
        if let Ok(rs) = stmt.query_map([now - 86400.0], |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, i64>(1)?,
            r.get::<_, Option<f64>>(2)?))) {
            for (source, n, last_ts) in rs.flatten() {
                total_24h += n;
                err_groups.push(json!({"source": source, "count": n,
                                       "last_at": auth::iso_opt(last_ts)}));
            }
        }
    }
    let mut err_latest: Vec<Value> = Vec::new();
    if let Ok(mut stmt) = conn.prepare(
        "SELECT ts, source, message FROM system_errors WHERE ts>=?1 \
         ORDER BY ts DESC LIMIT 50") {
        if let Ok(rs) = stmt.query_map([now - 86400.0], |r| Ok(json!({
            "ts": auth::iso_opt(r.get::<_, Option<f64>>(0)?),
            "source": r.get::<_, String>(1)?,
            "message": r.get::<_, String>(2)?}))) {
            err_latest = rs.flatten().collect();
        }
    }
    ok_json(json!({
        "version": crate::APP_VERSION, "now": auth::iso_of_epoch(now),
        "stats": stats, "boards": boards, "workers": workers,
        "next_tasks": next_tasks,
        "errors": {"total_24h": total_24h, "groups": err_groups,
                   "latest": err_latest},
        "files": system_files(&st.base_dir),
    }))
}
