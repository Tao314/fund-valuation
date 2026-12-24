//! Auth write paths: register/login/logout/password/email-code/settings.
//! Field/status/error-text parity with app.py.
use crate::auth;
use crate::common::*;
use crate::AppState;
use axum::{
    body::Bytes,
    extract::{ConnectInfo, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Json, Response},
};
use rusqlite::Connection;
use serde_json::json;
use std::net::SocketAddr;

const SESSION_DAYS: i64 = 30;
const EMAIL_CODE_TTL: f64 = 600.0;
const EMAIL_CODE_COOLDOWN: f64 = 60.0;
const EMAIL_CODE_DAILY_MAX: i64 = 10;
const EMAIL_CODE_MAX_ATTEMPTS: i64 = 5;

fn set_session_cookie(resp: Response, token: &str) -> Response {
    let mut resp = resp;
    resp.headers_mut().insert(header::SET_COOKIE,
        format!("session={token}; HttpOnly; Max-Age={}; Path=/; SameSite=Lax",
                SESSION_DAYS * 86400).parse().unwrap());
    resp
}
pub fn norm_email(email: &str) -> Result<String, Response> {
    let email = email.trim().to_lowercase();
    // ^[^@\s]+@[^@\s]+\.[^@\s]+$
    let valid = {
        let parts: Vec<&str> = email.split('@').collect();
        parts.len() == 2 && !parts[0].is_empty()
            && !email.chars().any(|c| c.is_whitespace())
            && parts[1].contains('.')
            && !parts[1].starts_with('.') && !parts[1].ends_with('.')
    };
    if valid { Ok(email) } else { Err(err(StatusCode::BAD_REQUEST, "邮箱格式不正确")) }
}
fn require_email_auth(st: &AppState) -> Result<(), Response> {
    if st.email_auth { Ok(()) }
    else { Err(err(StatusCode::NOT_FOUND, "功能未启用")) }
}

fn issue_code(conn: &Connection, email: &str, purpose: &str) -> Result<(), Response> {
    let now = auth::now_epoch_f64();
    let created: Option<f64> = conn.query_row(
        "SELECT created_at FROM email_codes WHERE email=?1 AND purpose=?2",
        rusqlite::params![email, purpose], |r| r.get(0)).ok();
    if let Some(c) = created {
        if now - c < EMAIL_CODE_COOLDOWN {
            let retry = (EMAIL_CODE_COOLDOWN - (now - c)) as i64 + 1;
            return Err(err(StatusCode::TOO_MANY_REQUESTS,
                           &format!("发送太频繁，请 {retry} 秒后再试")));
        }
    }
    // CN day start
    let cn = crate::timeutil::cn(now as i64);
    let day_start = crate::timeutil::epoch_at(
        crate::timeutil::DateTime { date: cn.date, hour: 0, min: 0, sec: 0 }, 8) as f64;
    let sent_today: i64 = conn.query_row(
        "SELECT COUNT(*) FROM email_code_log WHERE email=?1 AND sent_at>=?2",
        rusqlite::params![email, day_start], |r| r.get(0)).unwrap_or(0);
    if sent_today >= EMAIL_CODE_DAILY_MAX {
        return Err(err(StatusCode::TOO_MANY_REQUESTS,
                       "今日验证码发送次数已达上限，请明天再试"));
    }
    let code = auth::email_code();
    let _ = conn.execute(
        "INSERT INTO email_codes(email, purpose, code_hash, expires_at, attempts, created_at) \
         VALUES(?1,?2,?3,?4,0,?5) ON CONFLICT(email, purpose) DO UPDATE SET \
         code_hash=excluded.code_hash, expires_at=excluded.expires_at, \
         attempts=0, created_at=excluded.created_at",
        rusqlite::params![email, purpose, auth::code_hash(email, purpose, &code),
                          now + EMAIL_CODE_TTL, now]);
    let _ = conn.execute(
        "INSERT INTO email_code_log(email, purpose, sent_at) VALUES(?1,?2,?3)",
        rusqlite::params![email, purpose, now]);
    if auth::send_code_mail(email, purpose, &code).is_err() {
        let _ = conn.execute(
            "DELETE FROM email_codes WHERE email=?1 AND purpose=?2",
            rusqlite::params![email, purpose]);
        let _ = conn.execute(
            "DELETE FROM email_code_log WHERE id=(SELECT MAX(id) FROM email_code_log WHERE email=?1)",
            [email]);
        return Err(err(StatusCode::BAD_GATEWAY, "邮件发送失败，请稍后重试"));
    }
    Ok(())
}

fn verify_code(conn: &Connection, email: &str, purpose: &str, code: &str)
    -> Result<(), Response> {
    let code = code.trim();
    let row = conn.query_row(
        "SELECT code_hash, expires_at, attempts FROM email_codes \
         WHERE email=?1 AND purpose=?2",
        rusqlite::params![email, purpose],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?, r.get::<_, i64>(2)?)));
    let Ok((hash, expires, attempts)) = row else {
        return Err(err(StatusCode::BAD_REQUEST, "验证码不存在或已失效，请重新获取"));
    };
    if auth::now_epoch_f64() > expires {
        let _ = conn.execute("DELETE FROM email_codes WHERE email=?1 AND purpose=?2",
                             rusqlite::params![email, purpose]);
        return Err(err(StatusCode::BAD_REQUEST, "验证码已过期，请重新获取"));
    }
    if attempts >= EMAIL_CODE_MAX_ATTEMPTS {
        let _ = conn.execute("DELETE FROM email_codes WHERE email=?1 AND purpose=?2",
                             rusqlite::params![email, purpose]);
        return Err(err(StatusCode::BAD_REQUEST, "验证码错误次数过多，请重新获取"));
    }
    if auth::code_hash(email, purpose, code) != hash {
        let attempts = attempts + 1;
        if attempts >= EMAIL_CODE_MAX_ATTEMPTS {
            let _ = conn.execute("DELETE FROM email_codes WHERE email=?1 AND purpose=?2",
                                 rusqlite::params![email, purpose]);
        } else {
            let _ = conn.execute(
                "UPDATE email_codes SET attempts=?1 WHERE email=?2 AND purpose=?3",
                rusqlite::params![attempts, email, purpose]);
        }
        return Err(err(StatusCode::BAD_REQUEST, "验证码不正确"));
    }
    let _ = conn.execute("DELETE FROM email_codes WHERE email=?1 AND purpose=?2",
                         rusqlite::params![email, purpose]);
    Ok(())
}

pub async fn send_email_code(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>,
                             body: Bytes) -> Response {
    blocking(move || send_email_code_inner(st, headers, peer, body)).await
}
fn send_email_code_inner(st: AppState, headers: HeaderMap,
                             peer: SocketAddr,
                             body: Bytes) -> Response {
    if let Err(r) = require_email_auth(&st) { return r; }
    if let Err(r) = write_guard(&st) { return r; }
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let email_raw = match req_str(&m, "email") { Ok(v) => v, Err(r) => return r };
    let purpose_raw = match req_str(&m, "purpose") { Ok(v) => v, Err(r) => return r };
    let email = match norm_email(&email_raw) { Ok(v) => v, Err(r) => return r };
    let purpose = purpose_raw.trim();
    if !["register", "reset", "bind"].contains(&purpose) {
        return err(StatusCode::BAD_REQUEST, "purpose 不正确");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let owner: Option<i64> = conn.query_row(
        "SELECT id FROM users WHERE email=?1", [&email], |r| r.get(0)).ok();
    match purpose {
        "register" => {
            if owner.is_some() {
                return err(StatusCode::CONFLICT, "该邮箱已注册");
            }
        }
        "reset" => {
            if owner.is_none() { return ok_json(json!({"ok": true})); }
        }
        "bind" => {
            let (uid, _) = match current_user(&st, &headers, Some(peer)) {
                Ok(v) => v, Err(r) => return r };
            let my_email: Option<String> = conn.query_row(
                "SELECT email FROM users WHERE id=?1", [uid],
                |r| r.get::<_, Option<String>>(0)).ok().flatten();
            if my_email.as_deref().map(|e| !e.is_empty()).unwrap_or(false) {
                return err(StatusCode::BAD_REQUEST, "已绑定邮箱，如需更换请联系管理员");
            }
            if let Some(oid) = owner {
                if oid != uid {
                    return err(StatusCode::CONFLICT, "该邮箱已被其他账号使用");
                }
            }
        }
        _ => unreachable!(),
    }
    match issue_code(&conn, &email, purpose) {
        Ok(()) => ok_json(json!({"ok": true})),
        Err(r) => r,
    }
}

fn create_session(conn: &Connection, uid: i64, ip: &str) -> String {
    let token = auth::session_token();
    let now = auth::now_iso();
    let _ = conn.execute(
        "INSERT INTO sessions(token, user_id, created_at, last_seen_at, last_ip) \
         VALUES(?1,?2,?3,?4,?5)",
        rusqlite::params![token, uid, now, now, ip]);
    let _ = conn.execute(
        "UPDATE users SET last_active_at=?1 WHERE id=?2 AND last_active_at IS NULL",
        rusqlite::params![auth::now_iso(), uid]);
    token
}

pub async fn register(State(st): State<AppState>, headers: HeaderMap,
                      ConnectInfo(peer): ConnectInfo<SocketAddr>,
                      body: Bytes) -> Response {
    blocking(move || register_inner(st, headers, peer, body)).await
}
fn register_inner(st: AppState, headers: HeaderMap,
                      peer: SocketAddr,
                      body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let username_raw = match req_str(&m, "username") { Ok(v) => v, Err(r) => return r };
    let password = match req_str(&m, "password") { Ok(v) => v, Err(r) => return r };
    let email_raw = match opt_str(&m, "email", "") { Ok(v) => v, Err(r) => return r };
    let code = match opt_str(&m, "code", "") { Ok(v) => v, Err(r) => return r };
    let username = username_raw.trim().to_string();
    if char_len(&username) < 3 || char_len(&username) > 32 {
        return err(StatusCode::BAD_REQUEST, "用户名需 3-32 个字符");
    }
    if char_len(&password) < 6 {
        return err(StatusCode::BAD_REQUEST, "密码至少 6 位");
    }
    let email = if st.email_auth {
        match norm_email(&email_raw) { Ok(v) => Some(v), Err(r) => return r }
    } else { None };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    if st.email_auth {
        if let Err(r) = verify_code(&conn, email.as_deref().unwrap(), "register", &code) {
            return r;
        }
    }
    let inserted = conn.execute(
        "INSERT INTO users(username, password_hash, created_at, email) VALUES(?1,?2,?3,?4)",
        rusqlite::params![username, auth::hash_password(&password),
                          auth::now_iso(), email]);
    if inserted.is_err() {
        return err(StatusCode::CONFLICT,
                   if st.email_auth { "用户名或邮箱已存在" } else { "用户名已存在" });
    }
    let uid = conn.last_insert_rowid();
    let ip = client_ip(&headers, Some(peer));
    let token = create_session(&conn, uid, &ip);
    log_login(&conn, &username, Some(uid), true, &ip, &user_agent(&headers));
    set_session_cookie(
        Json(json!({"ok": true, "user_id": uid, "username": username,
                    "email": email})).into_response(), &token)
}

pub async fn reset_password(State(st): State<AppState>, body: Bytes) -> Response {
    blocking(move || reset_password_inner(st, body)).await
}
fn reset_password_inner(st: AppState, body: Bytes) -> Response {
    if let Err(r) = require_email_auth(&st) { return r; }
    if let Err(r) = write_guard(&st) { return r; }
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let email_raw = match req_str(&m, "email") { Ok(v) => v, Err(r) => return r };
    let code = match req_str(&m, "code") { Ok(v) => v, Err(r) => return r };
    let new_password = match req_str(&m, "new_password") { Ok(v) => v, Err(r) => return r };
    let email = match norm_email(&email_raw) { Ok(v) => v, Err(r) => return r };
    if char_len(&new_password) < 6 {
        return err(StatusCode::BAD_REQUEST, "密码至少 6 位");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    if let Err(r) = verify_code(&conn, &email, "reset", &code) { return r; }
    let uid: Option<i64> = conn.query_row(
        "SELECT id FROM users WHERE email=?1", [&email], |r| r.get(0)).ok();
    let Some(uid) = uid else {
        return err(StatusCode::BAD_REQUEST, "验证码不正确");
    };
    let _ = conn.execute("UPDATE users SET password_hash=?1 WHERE id=?2",
                         rusqlite::params![auth::hash_password(&new_password), uid]);
    let _ = conn.execute("DELETE FROM sessions WHERE user_id=?1", [uid]);
    ok_json(json!({"ok": true}))
}

pub async fn bind_email(State(st): State<AppState>, headers: HeaderMap,
                        ConnectInfo(peer): ConnectInfo<SocketAddr>,
                        body: Bytes) -> Response {
    blocking(move || bind_email_inner(st, headers, peer, body)).await
}
fn bind_email_inner(st: AppState, headers: HeaderMap,
                        peer: SocketAddr,
                        body: Bytes) -> Response {
    if let Err(r) = require_email_auth(&st) { return r; }
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let email_raw = match req_str(&m, "email") { Ok(v) => v, Err(r) => return r };
    let code = match req_str(&m, "code") { Ok(v) => v, Err(r) => return r };
    let email = match norm_email(&email_raw) { Ok(v) => v, Err(r) => return r };
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let my_email: Option<String> = conn.query_row(
        "SELECT email FROM users WHERE id=?1", [uid],
        |r| r.get::<_, Option<String>>(0)).ok().flatten();
    if my_email.as_deref().map(|e| !e.is_empty()).unwrap_or(false) {
        return err(StatusCode::BAD_REQUEST, "已绑定邮箱，如需更换请联系管理员");
    }
    if let Err(r) = verify_code(&conn, &email, "bind", &code) { return r; }
    if conn.execute("UPDATE users SET email=?1 WHERE id=?2",
                    rusqlite::params![email, uid]).is_err() {
        return err(StatusCode::CONFLICT, "该邮箱已被其他账号使用");
    }
    ok_json(json!({"ok": true, "email": email}))
}

pub async fn change_username(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>,
                             body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let raw = match req_str(&m, "username") { Ok(v) => v, Err(r) => return r };
    let new_name = raw.trim().to_string();
    if char_len(&new_name) < 3 || char_len(&new_name) > 32 {
        return err(StatusCode::BAD_REQUEST, "用户名需 3-32 个字符");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let row = conn.query_row(
        "SELECT username, email FROM users WHERE id=?1", [uid],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?)));
    let Ok((cur_name, email)) = row else {
        return err(StatusCode::BAD_REQUEST, "请先绑定邮箱后再改用户名");
    };
    if email.as_deref().map(|e| e.is_empty()).unwrap_or(true) {
        return err(StatusCode::BAD_REQUEST, "请先绑定邮箱后再改用户名");
    }
    if new_name == cur_name {
        return ok_json(json!({"ok": true, "username": new_name}));
    }
    if conn.execute("UPDATE users SET username=?1 WHERE id=?2",
                    rusqlite::params![new_name, uid]).is_err() {
        return err(StatusCode::CONFLICT, "用户名已存在");
    }
    ok_json(json!({"ok": true, "username": new_name}))
}

pub async fn login(State(st): State<AppState>, headers: HeaderMap,
                   ConnectInfo(peer): ConnectInfo<SocketAddr>,
                   body: Bytes) -> Response {
    blocking(move || login_inner(st, headers, peer, body)).await
}
fn login_inner(st: AppState, headers: HeaderMap,
                   peer: SocketAddr,
                   body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let username_raw = match req_str(&m, "username") { Ok(v) => v, Err(r) => return r };
    let password = match req_str(&m, "password") { Ok(v) => v, Err(r) => return r };
    let ident = username_raw.trim().to_string();
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    type Row = (i64, String, String, Option<String>, i64);
    let fetch = |sql: &str, key: &str| -> Option<Row> {
        conn.query_row(sql, [key], |r| Ok((
            r.get(0)?, r.get(1)?, r.get(2)?,
            r.get::<_, Option<String>>(3)?, r.get::<_, Option<i64>>(4)?.unwrap_or(0)))).ok()
    };
    let sql = "SELECT id, username, password_hash, email, is_disabled FROM users WHERE ";
    let mut row = fetch(&format!("{sql}email=?1"), &ident.to_lowercase());
    let by_email = row.is_some();
    if row.is_none() {
        row = fetch(&format!("{sql}username=?1"), &ident);
    }
    let ip = client_ip(&headers, Some(peer));
    let ua = user_agent(&headers);
    if let Some(r) = &row {
        if r.3.as_deref().map(|e| !e.is_empty()).unwrap_or(false) && !by_email {
            log_login(&conn, &ident, Some(r.0), false, &ip, &ua);
            return err(StatusCode::UNAUTHORIZED, "该账号已绑定邮箱，请使用邮箱登录");
        }
    }
    let Some(r) = row else {
        log_login(&conn, &ident, None, false, &ip, &ua);
        return err(StatusCode::UNAUTHORIZED, "用户名或密码错误");
    };
    if !auth::check_password(&password, &r.2) {
        log_login(&conn, &ident, Some(r.0), false, &ip, &ua);
        return err(StatusCode::UNAUTHORIZED, "用户名或密码错误");
    }
    if r.4 != 0 {
        log_login(&conn, &ident, Some(r.0), false, &ip, &ua);
        return err(StatusCode::UNAUTHORIZED, "该账号已停用，请联系管理员");
    }
    let token = create_session(&conn, r.0, &ip);
    log_login(&conn, &r.1, Some(r.0), true, &ip, &ua);
    set_session_cookie(
        Json(json!({"ok": true, "username": r.1})).into_response(), &token)
}

pub async fn logout(State(st): State<AppState>, headers: HeaderMap) -> Response {
    // Shadow (write disabled): clear cookie only, never delete a
    // production session row.
    if st.write_enabled {
        if let Some(token) = session_cookie(&headers) {
            if let Ok(conn) = open_rw(&st) {
                let _ = conn.execute("DELETE FROM sessions WHERE token=?1", [&token]);
            }
        }
    }
    let mut resp = Json(json!({"ok": true})).into_response();
    resp.headers_mut().insert(header::SET_COOKIE,
        "session=; HttpOnly; Max-Age=0; Path=/; SameSite=Lax".parse().unwrap());
    resp
}

pub async fn get_settings(State(st): State<AppState>, headers: HeaderMap,
                          ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let conn = match open_ro(&st) { Ok(c) => c, Err(r) => return r };
    let n: i64 = conn.query_row(
        "SELECT refresh_seconds FROM users WHERE id=?1", [uid],
        |r| r.get::<_, Option<i64>>(0)).ok().flatten().unwrap_or(60);
    ok_json(json!({"refresh_seconds": n}))
}

pub async fn save_settings(State(st): State<AppState>, headers: HeaderMap,
                           ConnectInfo(peer): ConnectInfo<SocketAddr>,
                           body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let n = match m.get("refresh_seconds") {
        Some(v) if v.as_i64().is_some() => v.as_i64().unwrap(),
        Some(_) => return err422("refresh_seconds", "Input should be a valid integer"),
        None => return err422("refresh_seconds", "Field required"),
    };
    if n != 0 && !(10..=600).contains(&n) {
        return err(StatusCode::BAD_REQUEST, "自动刷新时间需 10-600 秒，0 为关闭");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let _ = conn.execute("UPDATE users SET refresh_seconds=?1 WHERE id=?2",
                         rusqlite::params![n, uid]);
    st.est_cache.lock().unwrap().remove(&uid);
    ok_json(json!({"ok": true, "refresh_seconds": n}))
}

pub async fn change_password(State(st): State<AppState>, headers: HeaderMap,
                             ConnectInfo(peer): ConnectInfo<SocketAddr>,
                             body: Bytes) -> Response {
    blocking(move || change_password_inner(st, headers, peer, body)).await
}
fn change_password_inner(st: AppState, headers: HeaderMap,
                             peer: SocketAddr,
                             body: Bytes) -> Response {
    if let Err(r) = write_guard(&st) { return r; }
    let (uid, token) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let m = match body_map(&body) { Ok(m) => m, Err(r) => return r };
    let old_password = match req_str(&m, "old_password") { Ok(v) => v, Err(r) => return r };
    let new_password = match req_str(&m, "new_password") { Ok(v) => v, Err(r) => return r };
    if char_len(&new_password) < 6 {
        return err(StatusCode::BAD_REQUEST, "密码至少 6 位");
    }
    let conn = match open_rw(&st) { Ok(c) => c, Err(r) => return r };
    let stored: Option<String> = conn.query_row(
        "SELECT password_hash FROM users WHERE id=?1", [uid], |r| r.get(0)).ok();
    match stored {
        Some(h) if auth::check_password(&old_password, &h) => {}
        _ => return err(StatusCode::BAD_REQUEST, "旧密码不正确"),
    }
    let _ = conn.execute("UPDATE users SET password_hash=?1 WHERE id=?2",
                         rusqlite::params![auth::hash_password(&new_password), uid]);
    let _ = conn.execute(
        "DELETE FROM sessions WHERE user_id=?1 AND token<>?2",
        rusqlite::params![uid, token]);
    ok_json(json!({"ok": true}))
}
