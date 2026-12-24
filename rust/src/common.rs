//! Shared helpers for phase-3 write/read API modules.
use crate::auth;
use crate::AppState;
use axum::{
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Json, Response},
};
use rusqlite::Connection;
use serde_json::{json, Map, Value};
use std::net::SocketAddr;

pub fn err(status: StatusCode, detail: &str) -> Response {
    (status, Json(json!({"detail": detail}))).into_response()
}
pub fn err422(field: &str, msg: &str) -> Response {
    // FastAPI validation shape (subset): detail is a list.
    (StatusCode::UNPROCESSABLE_ENTITY, Json(json!({"detail": [
        {"type": "value_error", "loc": ["body", field], "msg": msg}]}))).into_response()
}
/// FastAPI missing required query param shape (verified against
/// the venv FastAPI): 422 detail[{type:missing,loc:[query,field],
/// msg:Field required,input:null}]. Validation runs before the
/// handler, so this precedes auth like Python.
pub fn err422_query_missing(field: &str) -> Response {
    (StatusCode::UNPROCESSABLE_ENTITY, Json(json!({"detail": [
        {"type": "missing", "loc": ["query", field],
         "msg": "Field required", "input": Value::Null}]})))
        .into_response()
}
pub fn ok_json(v: Value) -> Response { Json(v).into_response() }

/// Run a synchronous handler body (upstream curl / SQLite / CPU) on
/// the blocking pool instead of an async worker. Long handlers run
/// inline starved /api/config when several piled up (sector-overview
/// cutover failure); estimates already did this, now every handler
/// that can block for >~50ms goes through here.
pub async fn blocking<F>(f: F) -> Response
where F: FnOnce() -> Response + Send + 'static {
    match tokio::task::spawn_blocking(f).await {
        Ok(r) => r,
        Err(_) => err(StatusCode::INTERNAL_SERVER_ERROR, "内部错误"),
    }
}

pub fn session_cookie(headers: &HeaderMap) -> Option<String> {
    let raw = headers.get(header::COOKIE)?.to_str().ok()?;
    for part in raw.split(';') {
        if let Some(v) = part.trim().strip_prefix("session=") {
            return Some(v.to_string());
        }
    }
    None
}
pub fn peer_ip(peer: Option<SocketAddr>) -> String {
    peer.map(|a| a.ip().to_string()).unwrap_or_default()
}
pub fn client_ip(headers: &HeaderMap, peer: Option<SocketAddr>) -> String {
    let cf = headers.get("cf-connecting-ip").and_then(|v| v.to_str().ok());
    let real = headers.get("x-real-ip").and_then(|v| v.to_str().ok());
    auth::client_ip_from_headers(cf, real, &peer_ip(peer))
}
pub fn user_agent(headers: &HeaderMap) -> String {
    headers.get(header::USER_AGENT).and_then(|v| v.to_str().ok())
        .unwrap_or("").chars().take(200).collect()
}

pub fn open_ro(st: &AppState) -> Result<Connection, Response> {
    let conn = Connection::open_with_flags(&*st.db_path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| err(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string()))?;
    // Match write connections: wait out checkpoint/recovery edges
    // instead of instant SQLITE_BUSY (WAL readers otherwise don't block).
    let _ = conn.execute_batch("PRAGMA busy_timeout=5000;");
    Ok(conn)
}
pub fn open_rw(st: &AppState) -> Result<Connection, Response> {
    let conn = Connection::open(&*st.db_path)
        .map_err(|e| err(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string()))?;
    let _ = conn.execute_batch(
        "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; \
         PRAGMA busy_timeout=5000; PRAGMA cache_size=-8000; PRAGMA temp_store=MEMORY;");
    Ok(conn)
}
/// Shadow switch: write paths only run with FUND_WRITE_ENABLE=1.
pub fn write_guard(st: &AppState) -> Result<(), Response> {
    if st.write_enabled { Ok(()) }
    else { Err(err(StatusCode::SERVICE_UNAVAILABLE, "影子期写路径未启用")) }
}

/// current_user_id mirror: 401s + heartbeat (write-enabled only; shadow
/// read-only never writes). Returns (uid, token).
pub fn current_user(st: &AppState, headers: &HeaderMap,
                    peer: Option<SocketAddr>) -> Result<(i64, String), Response> {
    let Some(token) = session_cookie(headers) else {
        return Err(err(StatusCode::UNAUTHORIZED, "未登录"));
    };
    if st.write_enabled {
        let conn = open_rw(st)?;
        let row = conn.query_row(
            "SELECT user_id, last_seen_at, last_ip FROM sessions WHERE token=?1",
            [&token],
            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Option<String>>(1)?,
                    r.get::<_, Option<String>>(2)?)));
        let Ok((uid, last_seen, last_ip)) = row else {
            return Err(err(StatusCode::UNAUTHORIZED, "会话已失效，请重新登录"));
        };
        heartbeat(&conn, &token, uid, last_seen.as_deref(),
                  last_ip.as_deref(), &client_ip(headers, peer));
        Ok((uid, token))
    } else {
        let conn = open_ro(st)?;
        let uid: Result<i64, _> = conn.query_row(
            "SELECT user_id FROM sessions WHERE token=?1", [&token], |r| r.get(0));
        match uid {
            Ok(uid) => Ok((uid, token)),
            Err(_) => Err(err(StatusCode::UNAUTHORIZED, "会话已失效，请重新登录")),
        }
    }
}
pub fn heartbeat(conn: &Connection, token: &str, uid: i64,
                 last_seen_at: Option<&str>, last_ip: Option<&str>,
                 client_ip: &str) {
    heartbeat_at(conn, token, uid, last_seen_at, last_ip, client_ip,
                 auth::now_epoch_f64());
}
pub fn heartbeat_at(conn: &Connection, token: &str, uid: i64,
                    last_seen_at: Option<&str>, last_ip: Option<&str>,
                    client_ip: &str, now: f64) {
    let ip_changed = !client_ip.is_empty() && Some(client_ip) != last_ip;
    let last_seen = last_seen_at.and_then(auth::parse_iso);
    // Peek prev_active for the credit decision; the CAS update below is
    // the user-level claim (parallel session already claimed -> no credit
    // because its last_active_at no longer matches prev_raw... credit was
    // computed from the same prev, but only the CAS winner applies it).
    let prev_raw: Option<Option<String>> = conn.query_row(
        "SELECT last_active_at FROM users WHERE id=?1", [uid],
        |r| r.get::<_, Option<String>>(0)).ok();
    let Some(prev_raw) = prev_raw else {
        // user row gone: still stamp session like Python (row is None
        // skips user update, session update runs).
        if auth::heartbeat_credit(now, last_seen, ip_changed, None).is_some() {
            let _ = conn.execute(
                "UPDATE sessions SET last_seen_at=?1, \
                 last_ip=COALESCE(NULLIF(?2,''), last_ip) WHERE token=?3",
                rusqlite::params![auth::iso_of_epoch(now), client_ip, token]);
        }
        return;
    };
    let prev = prev_raw.as_deref().and_then(auth::parse_iso);
    let Some(credit) = auth::heartbeat_credit(now, last_seen, ip_changed, prev)
        else { return };
    let now_iso = auth::iso_of_epoch(now);
    match &prev_raw {
        None => {
            let _ = conn.execute(
                "UPDATE users SET last_active_at=?1, \
                 total_online_seconds = total_online_seconds + ?2 \
                 WHERE id=?3 AND last_active_at IS NULL",
                rusqlite::params![now_iso, credit, uid]);
        }
        Some(prev_s) => {
            let _ = conn.execute(
                "UPDATE users SET last_active_at=?1, \
                 total_online_seconds = total_online_seconds + ?2 \
                 WHERE id=?3 AND last_active_at=?4",
                rusqlite::params![now_iso, credit, uid, prev_s]);
        }
    }
    let _ = conn.execute(
        "UPDATE sessions SET last_seen_at=?1, \
         last_ip=COALESCE(NULLIF(?2,''), last_ip) WHERE token=?3",
        rusqlite::params![now_iso, client_ip, token]);
}

pub fn require_admin(st: &AppState, headers: &HeaderMap,
                     peer: Option<SocketAddr>) -> Result<i64, Response> {
    let (uid, _) = current_user(st, headers, peer)?;
    let conn = open_ro(st)?;
    let is_admin: i64 = conn.query_row(
        "SELECT is_admin FROM users WHERE id=?1", [uid], |r| r.get(0))
        .unwrap_or(0);
    if is_admin == 0 {
        return Err(err(StatusCode::FORBIDDEN, "需要管理员权限"));
    }
    Ok(uid)
}

// ---------- JSON body helpers (FastAPI/Pydantic-ish) ----------
pub fn body_map(bytes: &[u8]) -> Result<Map<String, Value>, Response> {
    if bytes.is_empty() { return Ok(Map::new()); }
    match serde_json::from_slice::<Value>(bytes) {
        Ok(Value::Object(m)) => Ok(m),
        _ => Err(err422("", "Input should be a valid dictionary")),
    }
}
pub fn req_str(m: &Map<String, Value>, key: &str) -> Result<String, Response> {
    match m.get(key) {
        Some(Value::String(s)) => Ok(s.clone()),
        Some(_) => Err(err422(key, "Input should be a valid string")),
        None => Err(err422(key, "Field required")),
    }
}
pub fn opt_str(m: &Map<String, Value>, key: &str, default: &str) -> Result<String, Response> {
    match m.get(key) {
        None => Ok(default.to_string()),
        Some(Value::String(s)) => Ok(s.clone()),
        Some(Value::Null) => Err(err422(key, "Input should be a valid string")),
        Some(_) => Err(err422(key, "Input should be a valid string")),
    }
}
pub fn opt_nullable_str(m: &Map<String, Value>, key: &str)
    -> Result<Option<String>, Response> {
    match m.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.clone())),
        Some(_) => Err(err422(key, "Input should be a valid string")),
    }
}
pub fn opt_bool(m: &Map<String, Value>, key: &str, default: bool) -> Result<bool, Response> {
    match m.get(key) {
        None => Ok(default),
        Some(Value::Bool(b)) => Ok(*b),
        Some(_) => Err(err422(key, "Input should be a valid boolean")),
    }
}
pub fn char_len(s: &str) -> usize { s.chars().count() }
pub fn truncate_chars(s: &str, n: usize) -> String { s.chars().take(n).collect() }
pub fn valid_fund_code(code: &str) -> bool {
    code.len() == 6 && code.bytes().all(|b| b.is_ascii_digit())
}
pub fn path_id(s: &str) -> Result<i64, Response> {
    s.parse::<i64>().map_err(|_| err422("", "Input should be a valid integer"))
}

// ---------- admin audit ----------
pub fn admin_name(conn: &Connection, admin_id: i64) -> String {
    conn.query_row("SELECT username FROM users WHERE id=?1", [admin_id],
                   |r| r.get::<_, String>(0)).unwrap_or_default()
}
pub fn log_admin_op(conn: &Connection, admin_id: i64, action: &str,
                    target_type: Option<&str>, target_id: Option<String>,
                    detail: Option<&str>) {
    let name = admin_name(conn, admin_id);
    let _ = conn.execute(
        "INSERT INTO admin_ops_log(admin_id, admin_username, action, \
         target_type, target_id, detail, created_at) VALUES(?1,?2,?3,?4,?5,?6,?7)",
        rusqlite::params![admin_id, name, action, target_type, target_id,
                          detail, auth::now_iso()]);
}
pub fn log_login(conn: &Connection, username: &str, user_id: Option<i64>,
                 success: bool, ip: &str, ua: &str) {
    let _ = conn.execute(
        "INSERT INTO login_log(username, user_id, success, ip, user_agent, created_at) \
         VALUES(?1,?2,?3,?4,?5,?6)",
        rusqlite::params![username, user_id, success as i64, ip,
                          truncate_chars(ua, 200), auth::now_iso()]);
}

/// Create phase-3 tables / add missing columns (write-enabled startup
/// only; mirrors the relevant part of Python init_db, incl. admin
/// promotion by ADMIN_USERNAME). Existing production DB: no-ops.
pub fn ensure_write_schema(conn: &Connection) {
    let _ = conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS users(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,\
           password_hash TEXT NOT NULL, created_at TEXT NOT NULL,\
           refresh_seconds INTEGER NOT NULL DEFAULT 60,\
           is_admin INTEGER NOT NULL DEFAULT 0,\
           is_disabled INTEGER NOT NULL DEFAULT 0, email TEXT,\
           total_online_seconds INTEGER NOT NULL DEFAULT 0, last_active_at TEXT);\
         CREATE TABLE IF NOT EXISTS sessions(\
           token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,\
           created_at TEXT NOT NULL, last_seen_at TEXT, last_ip TEXT);\
         CREATE TABLE IF NOT EXISTS user_funds(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,\
           fund_code TEXT NOT NULL, fund_name TEXT NOT NULL,\
           sort_order INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,\
           category TEXT NOT NULL DEFAULT '', UNIQUE(user_id, fund_code));\
         CREATE TABLE IF NOT EXISTS user_categories(\
           user_id INTEGER NOT NULL, name TEXT NOT NULL,\
           sort_order INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, name));\
         CREATE TABLE IF NOT EXISTS user_holdings(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,\
           fund_code TEXT NOT NULL, buy_date TEXT NOT NULL,\
           shares TEXT NOT NULL, cost_amount TEXT NOT NULL,\
           created_at TEXT NOT NULL, updated_at TEXT NOT NULL,\
           shares_pending INTEGER NOT NULL DEFAULT 0, pending_amount TEXT);\
         CREATE TABLE IF NOT EXISTS user_holding_prefs(\
           user_id INTEGER NOT NULL, fund_code TEXT NOT NULL,\
           dividend_mode TEXT NOT NULL DEFAULT 'reinvest',\
           updated_at TEXT NOT NULL, category TEXT NOT NULL DEFAULT '');\
         CREATE UNIQUE INDEX IF NOT EXISTS idx_holding_prefs_user_fund \
           ON user_holding_prefs(user_id, fund_code);\
         CREATE TABLE IF NOT EXISTS user_holding_categories(\
           user_id INTEGER NOT NULL, name TEXT NOT NULL,\
           sort_order INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, name));\
         CREATE TABLE IF NOT EXISTS user_holding_cat_migrated(\
           user_id INTEGER PRIMARY KEY, migrated_at TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS login_log(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL,\
           user_id INTEGER, success INTEGER NOT NULL, ip TEXT,\
           user_agent TEXT, created_at TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS email_codes(\
           email TEXT NOT NULL, purpose TEXT NOT NULL, code_hash TEXT NOT NULL,\
           expires_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,\
           created_at REAL NOT NULL, PRIMARY KEY(email, purpose));\
         CREATE TABLE IF NOT EXISTS email_code_log(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL,\
           purpose TEXT NOT NULL, sent_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS admin_notice(\
           id INTEGER PRIMARY KEY CHECK(id=1), message TEXT NOT NULL,\
           created_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS admin_ops_log(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER,\
           admin_username TEXT, action TEXT NOT NULL, target_type TEXT,\
           target_id TEXT, detail TEXT, created_at TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS feedback_tickets(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,\
           description TEXT NOT NULL, screenshot_path TEXT,\
           page TEXT NOT NULL DEFAULT '', app_version TEXT NOT NULL DEFAULT '',\
           user_agent TEXT NOT NULL DEFAULT '',\
           status TEXT NOT NULL DEFAULT 'pending',\
           created_at TEXT NOT NULL, updated_at TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS feature_seen(\
           user_id INTEGER NOT NULL, feature_key TEXT NOT NULL,\
           seen_at TEXT NOT NULL, PRIMARY KEY(user_id, feature_key));\
         CREATE TABLE IF NOT EXISTS ip_geo(\
           ip TEXT PRIMARY KEY, country TEXT, region TEXT, city TEXT,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS prewarm_queue(\
           fund_code TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',\
           priority INTEGER NOT NULL DEFAULT 0,\
           attempts INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS nav_cache(\
           fund_code TEXT PRIMARY KEY, nav_date TEXT, dwjz REAL, jzzzl REAL,\
           prev_nav_date TEXT, prev_dwjz REAL, prev_jzzzl REAL,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS rank_cache(\
           key TEXT PRIMARY KEY, payload TEXT NOT NULL, fetched_at TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS system_errors(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,\
           source TEXT NOT NULL, message TEXT NOT NULL);");
    // add missing columns on pre-existing tables
    for (table, col, ddl) in [
        ("users", "refresh_seconds", "INTEGER NOT NULL DEFAULT 60"),
        ("users", "is_admin", "INTEGER NOT NULL DEFAULT 0"),
        ("users", "is_disabled", "INTEGER NOT NULL DEFAULT 0"),
        ("users", "email", "TEXT"),
        ("users", "total_online_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("users", "last_active_at", "TEXT"),
        ("sessions", "last_seen_at", "TEXT"),
        ("sessions", "last_ip", "TEXT"),
        ("user_funds", "category", "TEXT NOT NULL DEFAULT ''"),
        ("user_holdings", "shares_pending", "INTEGER NOT NULL DEFAULT 0"),
        ("user_holdings", "pending_amount", "TEXT"),
        ("user_holding_prefs", "category", "TEXT NOT NULL DEFAULT ''"),
    ] {
        let cols: Vec<String> = conn.prepare(&format!("PRAGMA table_info({table})"))
            .and_then(|mut s| s.query_map([], |r| r.get::<_, String>(1))
                .map(|rows| rows.flatten().collect()))
            .unwrap_or_default();
        if !cols.is_empty() && !cols.iter().any(|c| c == col) {
            let _ = conn.execute(
                &format!("ALTER TABLE {table} ADD COLUMN {col} {ddl}"), []);
        }
    }
    let _ = conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email)", []);
    let admin_name = std::env::var("ADMIN_USERNAME")
        .unwrap_or_else(|_| "allen314".into());
    let admin_name = admin_name.trim();
    if !admin_name.is_empty() {
        let _ = conn.execute(
            "UPDATE users SET is_admin=1 WHERE username=?1", [admin_name]);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn test_conn() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        ensure_write_schema(&conn);
        conn.execute("INSERT INTO users(id,username,password_hash,created_at) \
                      VALUES(1,'u1','x','2026-01-01')", []).unwrap();
        conn.execute("INSERT INTO sessions(token,user_id,created_at) \
                      VALUES('t1',1,'2026-01-01')", []).unwrap();
        conn.execute("INSERT INTO sessions(token,user_id,created_at) \
                      VALUES('t2',1,'2026-01-01')", []).unwrap();
        conn
    }
    #[test]
    fn heartbeat_db_rules() {
        let conn = test_conn();
        // first heartbeat: credit 0, stamps session+user
        heartbeat_at(&conn, "t1", 1, None, None, "1.2.3.4", 1000.0);
        let (total, active): (i64, String) = conn.query_row(
            "SELECT total_online_seconds, last_active_at FROM users WHERE id=1",
            [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
        assert_eq!(total, 0);
        assert_eq!(auth::parse_iso(&active), Some(1000.0));
        let (seen, ip): (String, String) = conn.query_row(
            "SELECT last_seen_at, last_ip FROM sessions WHERE token='t1'",
            [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
        assert_eq!(ip, "1.2.3.4");
        // parallel session 30s later, same IP: its own last_seen is None
        // so it writes, but user-level credit only counts the 30s gap once
        heartbeat_at(&conn, "t2", 1, None, None, "1.2.3.4", 1030.0);
        let total: i64 = conn.query_row(
            "SELECT total_online_seconds FROM users WHERE id=1", [],
            |r| r.get(0)).unwrap();
        assert_eq!(total, 30);
        // t1 again within 60s of its last_seen, same IP: throttled, no credit
        heartbeat_at(&conn, "t1", 1, Some(&seen), Some("1.2.3.4"), "1.2.3.4", 1050.0);
        let total: i64 = conn.query_row(
            "SELECT total_online_seconds FROM users WHERE id=1", [],
            |r| r.get(0)).unwrap();
        assert_eq!(total, 30);
        // IP change writes immediately despite throttle; gap from 1030 = 30
        heartbeat_at(&conn, "t1", 1, Some(&seen), Some("1.2.3.4"), "5.6.7.8", 1060.0);
        let (total, ip): (i64, String) = conn.query_row(
            "SELECT (SELECT total_online_seconds FROM users WHERE id=1), \
             (SELECT last_ip FROM sessions WHERE token='t1')", [],
            |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
        assert_eq!((total, ip.as_str()), (60, "5.6.7.8"));
        // long gap capped at 600
        heartbeat_at(&conn, "t1", 1, Some(&auth::iso_of_epoch(1060.0)),
                     Some("5.6.7.8"), "5.6.7.8", 1060.0 + 86400.0);
        let total: i64 = conn.query_row(
            "SELECT total_online_seconds FROM users WHERE id=1", [],
            |r| r.get(0)).unwrap();
        assert_eq!(total, 660);
    }
}
