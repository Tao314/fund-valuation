//! fund-valuation Rust rewrite — phase 3 (auth/business writes,
//! fetch-cache write-back, background workers; shadow read-only by
//! default: FUND_WRITE_ENABLE / FUND_BG_ENABLE / FUND_UPSTREAM_ENABLE
//! each opt-in). Compatibility contract: same SQLite DB, same API
//! paths/fields, same static frontend. Python stays rollback.
#[allow(dead_code)] mod core;
#[allow(dead_code)] mod timeutil;
#[allow(dead_code)] mod upstream;
#[allow(dead_code)] mod bond;
#[allow(dead_code)] mod quotes;
#[allow(dead_code)] mod fetchers;
#[allow(dead_code)] mod estimates;
#[allow(dead_code)] mod curve;
#[allow(dead_code)] mod store;
#[allow(dead_code)] mod golden;
mod dec;
mod writeback;
mod flow;
mod workers;
mod auth;
mod common;
mod auth_api;
mod biz_api;
mod admin_api;
#[allow(dead_code)] mod beta;
#[allow(dead_code)] mod rank;
#[allow(dead_code)] mod market;
#[allow(dead_code)] mod barometer;
mod misc_api;
mod gbk;
mod fallback;
#[allow(dead_code)] mod barometer_core; // primitives used by baro_pipeline
#[allow(dead_code)] mod baro_scoring;
#[allow(dead_code)] mod baro_fairness;
#[allow(dead_code)] mod baro_fetch;
#[allow(dead_code)] mod baro_pipeline;

use axum::{
    extract::{ConnectInfo, Query, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Json, Response},
    routing::{delete, get, post, put},
    Router,
};
use std::net::SocketAddr;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

pub(crate) const APP_VERSION: &str = "v3.6.0";
const SECTOR_FLOW_TTL: i64 = 60;
const STOCK_FLOW_TTL: i64 = 300;
const RETURNS_TTL: i64 = 12 * 3600;
const QDII_US_TTL: i64 = 7 * 86400;
const VOL_TTL: i64 = 24 * 3600;
const SERIES_STALE_MAX: i64 = 120;
const EST_TTL: i64 = 30;
const EST_MAX_AGE: i64 = 600;
const SERIES_TTL: i64 = 30;
const SERIES_EMPTY_TTL: i64 = 5;

#[derive(Clone)]
pub(crate) struct AppState {
    pub(crate) db_path: Arc<String>,
    pub(crate) static_dir: Arc<String>,
    pub(crate) email_auth: bool,
    pub(crate) write_enabled: bool,
    pub(crate) feedback_dir: Arc<String>,
    pub(crate) base_dir: Arc<String>,
    pub(crate) store: Arc<store::Store>,
    pub(crate) est_cache: Arc<Mutex<HashMap<i64, (i64, Value)>>>,
    pub(crate) series_cache: Arc<Mutex<HashMap<i64, (i64, Map<String, Value>)>>>,
    pub(crate) est_running: Arc<Mutex<HashSet<i64>>>,
    pub(crate) series_running: Arc<Mutex<HashSet<i64>>>,
    pub(crate) bg_enabled: bool,
    /// admin system-status count stats, 60s cache (Python
    /// _admin_stats_cache): (at_epoch, db_path, stats sans prewarm)
    pub(crate) admin_stats_cache: Arc<Mutex<Option<(f64, String, Value)>>>,
    /// Parsed rank_cache payloads keyed by board, validated by
    /// fetched_at: returns_all is ~2.7MB JSON / ~15k rows, re-parsing
    /// it per request was the top allocator under load (p50 210ms).
    pub(crate) board_cache: Arc<Mutex<HashMap<String, (String, Arc<Value>)>>>,
    /// Global cold-compute gate (estimates+series): bounds concurrent
    /// heavy computes regardless of how many uids go cold at once.
    pub(crate) compute_gate: Arc<(Mutex<usize>, Condvar)>,
}

/// RAII permit for AppState::compute_gate. Background refreshes
/// cap at 4 concurrent heavy computes, foreground cold estimates
/// at 6, so bg warm loops can never starve a user-facing cold
/// compute of a slot. sj2 has 2 cores and upstream budgets cap
/// useful parallelism well below that; extra concurrency only
/// multiplies scoped threads / curl children / heap churn.
pub(crate) struct ComputePermit(Arc<(Mutex<usize>, Condvar)>);
impl ComputePermit {
    pub(crate) fn acquire(gate: &Arc<(Mutex<usize>, Condvar)>,
                          limit: usize) -> Self {
        let (lock, cv) = &**gate;
        let mut n = lock.lock().unwrap();
        while *n >= limit { n = cv.wait(n).unwrap(); }
        *n += 1;
        ComputePermit(gate.clone())
    }
}
impl Drop for ComputePermit {
    fn drop(&mut self) {
        let (lock, cv) = &*self.0;
        *lock.lock().unwrap() -= 1;
        cv.notify_one();
    }
}

fn cache_put<T>(cache: &Mutex<HashMap<i64, (i64, T)>>, uid: i64, val: (i64, T)) {
    let mut c = cache.lock().unwrap();
    c.insert(uid, val);
    while c.len() > 256 {
        let oldest = c.iter().min_by_key(|(_, (at, _))| *at).map(|(k, _)| *k);
        match oldest { Some(k) => { c.remove(&k); } None => break }
    }
}
pub(crate) fn spawn_est_refresh(st: &AppState, uid: i64) {
    if !st.est_running.lock().unwrap().insert(uid) { return; }
    let st = st.clone();
    std::thread::spawn(move || {
        let _permit = ComputePermit::acquire(&st.compute_gate, 4);
        let store = st.store.clone();
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
            store.compute_estimates(uid, now_epoch())
        }));
        match result {
            Ok(payload) => cache_put(&st.est_cache, uid, (now_epoch(), payload)),
            Err(_) => eprintln!("[estimates] background refresh failed for uid {uid}"),
        }
        st.est_running.lock().unwrap().remove(&uid);
    });
}
pub(crate) fn spawn_series_refresh(st: &AppState, uid: i64) {
    if !st.series_running.lock().unwrap().insert(uid) { return; }
    let st = st.clone();
    std::thread::spawn(move || {
        let _permit = ComputePermit::acquire(&st.compute_gate, 4);
        let store = st.store.clone();
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
            store.compute_series(uid, now_epoch())
        }));
        match result {
            Ok(mut series) => {
                let now = now_epoch();
                {
                    let cache = st.series_cache.lock().unwrap();
                    if let Some((at, old)) = cache.get(&uid) {
                        if now - at <= 1800 {
                            for (code, pts) in series.iter_mut() {
                                if pts.is_null() {
                                    if let Some(old_pts) = old.get(code) {
                                        if old_pts.as_array().map(|a| !a.is_empty()).unwrap_or(false) {
                                            *pts = old_pts.clone();
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                for pts in series.values_mut() {
                    if pts.is_null() { *pts = json!([]); }
                }
                cache_put(&st.series_cache, uid, (now, series));
            }
            Err(_) => eprintln!("[history] background refresh failed for uid {uid}"),
        }
        st.series_running.lock().unwrap().remove(&uid);
    });
}

/// Synchronous estimates refresh for warm loops (Python
/// _refresh_estimates): singleflight via est_running, result lands
/// in the SWR cache. Returns false when a refresh is in flight.
pub(crate) fn refresh_estimates_now(st: &AppState, uid: i64) -> bool {
    if !st.est_running.lock().unwrap().insert(uid) { return false; }
    let _permit = ComputePermit::acquire(&st.compute_gate, 4);
    let store = st.store.clone();
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        store.compute_estimates(uid, now_epoch())
    }));
    match result {
        Ok(payload) => cache_put(&st.est_cache, uid, (now_epoch(), payload)),
        Err(_) => eprintln!("[estimates] warm refresh failed for uid {uid}"),
    }
    st.est_running.lock().unwrap().remove(&uid);
    true
}

/// Python _schedule_user_refresh: invalidate caches and recompute
/// estimates/series in background; warm_code also warms the new
/// fund's holdings minute trends (_warm_fund_trends).
pub(crate) fn schedule_user_refresh(st: &AppState, uid: i64) {
    schedule_user_refresh_warm(st, uid, None);
}
pub(crate) fn schedule_user_refresh_warm(st: &AppState, uid: i64,
                                        warm_code: Option<&str>) {
    st.est_cache.lock().unwrap().remove(&uid);
    st.series_cache.lock().unwrap().remove(&uid);
    spawn_est_refresh(st, uid);
    spawn_series_refresh(st, uid);
    if let Some(code) = warm_code {
        if st.store.client.enabled() {
            let store = st.store.clone();
            let code = code.to_string();
            std::thread::spawn(move || {
                workers::warm_fund_trends(&store, &code, now_epoch());
            });
        }
    }
}

pub(crate) fn now_epoch() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs() as i64
}

fn open_db(path: &str) -> Result<Connection, String> {
    // Shadow phase: strictly read-only, never writes the shared DB.
    // busy_timeout matches the write connections (WAL readers normally
    // never block, but checkpoint/recovery edges should wait, not fail
    // instantly with SQLITE_BUSY).
    let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| e.to_string())?;
    let _ = conn.execute_batch("PRAGMA busy_timeout=5000;");
    Ok(conn)
}

fn err(status: StatusCode, detail: &str) -> Response {
    (status, Json(json!({"detail": detail}))).into_response()
}



fn rank_cache_get(st: &AppState, key: &str) -> Option<(Arc<Value>, String)> {
    let conn = open_db(&st.db_path).ok()?;
    // Cheap freshness probe first: payload column only read+parsed
    // when fetched_at changed since the cached parse.
    let fetched: String = conn
        .query_row("SELECT fetched_at FROM rank_cache WHERE key=?1",
                   [key], |r| r.get(0))
        .ok()?;
    if let Some((at, payload)) = st.board_cache.lock().unwrap().get(key) {
        if *at == fetched { return Some((payload.clone(), fetched)); }
    }
    let payload: String = conn
        .query_row("SELECT payload FROM rank_cache WHERE key=?1",
                   [key], |r| r.get(0))
        .ok()?;
    let parsed = Arc::new(serde_json::from_str::<Value>(&payload).ok()?);
    let mut cache = st.board_cache.lock().unwrap();
    if cache.len() >= 32 { cache.clear(); }
    cache.insert(key.to_string(), (fetched.clone(), parsed.clone()));
    Some((parsed, fetched))
}

/// Parse ISO8601 fetched_at (Python datetime.fromisoformat output) to epoch.
/// Handles +00:00 / Z / naive (treated UTC, matching _cache_fresh fallback=False
/// is approximated: naive returns None -> stale).
fn parse_iso_epoch(s: &str) -> Option<i64> {
    // YYYY-MM-DDTHH:MM:SS[.frac][+HH:MM|Z]
    let b = s.as_bytes();
    if b.len() < 19 { return None; }
    let num = |a: usize, n: usize| -> Option<i64> { s.get(a..a + n)?.parse().ok() };
    let (y, mo, d) = (num(0, 4)?, num(5, 2)?, num(8, 2)?);
    let (h, mi, sec) = (num(11, 2)?, num(14, 2)?, num(17, 2)?);
    // days since epoch (Howard Hinnant algorithm)
    let yy = if mo <= 2 { y - 1 } else { y };
    let era = if yy >= 0 { yy } else { yy - 399 } / 400;
    let yoe = yy - era * 400;
    let mp = (mo + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146097 + doe - 719468;
    let mut epoch = days * 86400 + h * 3600 + mi * 60 + sec;
    let rest = &s[19..];
    if let Some(pos) = rest.find(['+', '-']) {
        let off = &rest[pos..];
        if off.len() >= 6 {
            let oh: i64 = off[1..3].parse().ok()?;
            let om: i64 = off[4..6].parse().ok()?;
            let delta = oh * 3600 + om * 60;
            epoch += if off.starts_with('+') { -delta } else { delta };
        }
    } else if !rest.starts_with('Z') && !rest.is_empty() && !rest.starts_with('.') {
        return None;
    }
    Some(epoch)
}

fn cache_fresh(fetched_at: &str, ttl: i64) -> bool {
    parse_iso_epoch(fetched_at).map(|t| now_epoch() - t < ttl).unwrap_or(false)
}

fn warming(st: &AppState, key: &str) -> Response {
    let base = match key {
        "sector_flow" | "sector_flow_concept" | "stock_flow" => 30,
        "qdii_us_v3" => 240,
        k if k.starts_with("vol") => 200,
        "returns_all" => 100,
        _ => 60,
    };
    let now = now_epoch() as f64;
    let started = st.store.bg.rank_started.lock().unwrap()
        .get(key).copied().unwrap_or(now);
    let eta = (base as f64 - (now - started)).max(10.0) as i64;
    (StatusCode::ACCEPTED, Json(json!({
        "warming": true, "board": key, "eta_seconds": eta,
        "started_at": started,
    }))).into_response()
}

/// (payload, stale) or None=warming. Stale serves immediately and
/// refreshes in background; missing starts compute, caller sends
/// warming 202. Compute only when BG + write + upstream all on
/// (shadow default: read-only, never writes, never calls upstream).
fn board_payload(st: &AppState, key: &str, ttl: i64) -> Option<(Arc<Value>, bool)> {
    let hit = rank_cache_get(st, key);
    let stale = match &hit {
        Some((_, fetched)) => !cache_fresh(fetched, ttl),
        None => true,
    };
    if stale && st.bg_enabled && st.store.writer.enabled() {
        let store = st.store.clone();
        let key2 = key.to_string();
        std::thread::spawn(move || {
            rank::board_warm_one(&store, &key2, ttl, now_epoch());
        });
    }
    let (payload, _) = hit?;
    Some((payload, stale))
}

async fn index(State(st): State<AppState>) -> Response {
    match std::fs::read(format!("{}/index.html", st.static_dir)) {
        Ok(bytes) => ([(header::CONTENT_TYPE, "text/html; charset=utf-8"),
                       (header::CACHE_CONTROL, "no-cache, must-revalidate")], bytes).into_response(),
        Err(_) => err(StatusCode::NOT_FOUND, "index.html not found"),
    }
}

async fn config(State(st): State<AppState>) -> Json<Value> {
    Json(json!({"email_auth": st.email_auth, "version": APP_VERSION,
                "data_flow_ok": st.store.client.data_flow_ok(now_epoch() as f64)}))
}

async fn me(State(st): State<AppState>, headers: HeaderMap,
            ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (uid, token) = match common::current_user(&st, &headers, Some(peer)) { Ok(v) => v, Err(r) => return r };
    let Ok(conn) = open_db(&st.db_path) else { return err(StatusCode::INTERNAL_SERVER_ERROR, "db") };
    let user = conn.query_row(
        "SELECT username, is_admin, email, total_online_seconds, last_active_at \
         FROM users WHERE id=?1", [uid],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?,
                r.get::<_, Option<String>>(2)?, r.get::<_, Option<i64>>(3)?,
                r.get::<_, Option<String>>(4)?)));
    let Ok((username, is_admin, email, online, last_active)) = user else {
        return err(StatusCode::UNAUTHORIZED, "会话已失效，请重新登录");
    };
    let sess: Option<(Option<String>, Option<String>)> = conn.query_row(
        "SELECT last_seen_at, last_ip FROM sessions WHERE token=?1", [&token],
        |r| Ok((r.get(0)?, r.get(1)?))).ok();
    let mut last_logins: Vec<Value> = Vec::new();
    let mut login_ip: Option<String> = None;
    if let Ok(mut stmt) = conn.prepare(
        "SELECT created_at, ip FROM login_log WHERE user_id=?1 AND success=1 \
         ORDER BY id DESC LIMIT 2") {
        if let Ok(rows) = stmt.query_map([uid],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?))) {
            for (i, (created, ip)) in rows.flatten().enumerate() {
                if i == 0 { login_ip = ip; }
                last_logins.push(json!(created));
            }
        }
    }
    let login_count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM login_log WHERE user_id=?1 AND success=1",
        [uid], |r| r.get(0)).unwrap_or(0);
    let session_ip = sess.as_ref().and_then(|s| s.1.clone());
    let last_ip = session_ip.clone().or_else(|| login_ip.clone());
    let last_seen = [last_active, sess.and_then(|s| s.0)].into_iter().flatten().max();
    Json(json!({
        "user_id": uid, "username": username, "is_admin": is_admin != 0,
        "email": email, "email_auth": st.email_auth,
        "total_online_seconds": online.unwrap_or(0),
        "last_login": last_logins.first().cloned().unwrap_or(Value::Null),
        "last_logins": last_logins, "login_count": login_count,
        "last_seen_at": last_seen, "last_ip": last_ip,
        "last_ip_source": if session_ip.is_some() { json!("session") }
            else if last_ip.is_some() { json!("login_log") } else { Value::Null },
    })).into_response()
}

fn flow_response(payload: &Value, stale: bool, kind: &str) -> Value {
    let em_label = match kind {
        "industry" => "东方财富·东财行业",
        "concept" => "东方财富·东财概念",
        _ => "东方财富",
    };
    let raw_items = payload.get("items").cloned().unwrap_or(json!([]));
    let total = raw_items.as_array().map(|a| a.len()).unwrap_or(0);
    let items: Vec<Value> = raw_items.as_array().cloned().unwrap_or_default()
        .into_iter().enumerate().map(|(i, mut x)| {
            if let Some(o) = x.as_object_mut() {
                let mut ranked = Map::new();
                ranked.insert("rank".into(), json!(i + 1));
                ranked.append(o);
                Value::Object(ranked)
            } else { x }
        }).collect();
    json!({
        "updated_at": payload.get("updated_at").cloned().unwrap_or(Value::Null),
        "total": total, "stale": stale,
        "kind": payload.get("kind").cloned().unwrap_or(json!(kind)),
        "source": payload.get("source").cloned().unwrap_or(json!("eastmoney")),
        "source_label": payload.get("source_label").cloned().unwrap_or(json!(em_label)),
        "caliber": payload.get("caliber").cloned()
            .unwrap_or(json!("主力=超大单+大单净流入（东财分档）")),
        "fallback": payload.get("fallback").and_then(|v| v.as_bool()).unwrap_or(false),
        "total_boards": payload.get("total_boards").cloned().unwrap_or(Value::Null),
        "items": items,
    })
}

async fn rank_sector_flow(State(st): State<AppState>, headers: HeaderMap,
                          ConnectInfo(peer): ConnectInfo<SocketAddr>,
                          Query(q): Query<HashMap<String, String>>) -> Response {
    common::blocking(move || rank_sector_flow_inner(st, headers, peer, q)).await
}
fn rank_sector_flow_inner(st: AppState, headers: HeaderMap,
                          peer: SocketAddr,
                          q: HashMap<String, String>) -> Response {
    if let Err(r) = common::current_user(&st, &headers, Some(peer)) { return r; }
    let kind = q.get("kind").map(|s| s.as_str()).unwrap_or("industry");
    if kind != "industry" && kind != "concept" {
        return err(StatusCode::BAD_REQUEST, "kind 不支持");
    }
    let key = if kind == "industry" { "sector_flow" } else { "sector_flow_concept" };
    match board_payload(&st, key, SECTOR_FLOW_TTL) {
        None => warming(&st, key),
        Some((p, stale)) => Json(flow_response(&p, stale, kind)).into_response(),
    }
}

async fn rank_stock_flow(State(st): State<AppState>, headers: HeaderMap,
                         ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    common::blocking(move || rank_stock_flow_inner(st, headers, peer)).await
}
fn rank_stock_flow_inner(st: AppState, headers: HeaderMap,
                         peer: SocketAddr) -> Response {
    if let Err(r) = common::current_user(&st, &headers, Some(peer)) { return r; }
    match board_payload(&st, "stock_flow", STOCK_FLOW_TTL) {
        None => warming(&st, "stock_flow"),
        Some((p, stale)) => Json(flow_response(&p, stale, "stock")).into_response(),
    }
}

const PERIOD_FIELDS: &[(&str, &str)] = &[
    ("daily", "daily"), ("1w", "w1"), ("1m", "m1"), ("3m", "m3"),
    ("6m", "m6"), ("1y", "y1"), ("ytd", "ytd"),
];
const RANK_CATS: &[&str] = &["all", "gp", "hh", "zq", "zs", "qdii", "fof"];

async fn rank_returns(State(st): State<AppState>, headers: HeaderMap,
                      ConnectInfo(peer): ConnectInfo<SocketAddr>,
                      Query(q): Query<HashMap<String, String>>) -> Response {
    common::blocking(move || rank_returns_inner(st, headers, peer, q)).await
}
fn rank_returns_inner(st: AppState, headers: HeaderMap,
                      peer: SocketAddr,
                      q: HashMap<String, String>) -> Response {
    if let Err(r) = common::current_user(&st, &headers, Some(peer)) { return r; }
    let period = q.get("period").map(|s| s.as_str()).unwrap_or("1y");
    let Some((_, field)) = PERIOD_FIELDS.iter().find(|(p, _)| *p == period) else {
        return err(StatusCode::BAD_REQUEST, "period 不支持");
    };
    let cat = q.get("cat").map(|s| s.as_str()).unwrap_or("all");
    let cat = if RANK_CATS.contains(&cat) { cat } else { "all" };
    let key = if cat == "all" { "returns_all".to_string() } else { format!("returns_{cat}") };
    let Some((payload, stale)) = board_payload(&st, &key, RETURNS_TTL) else {
        return warming(&st, &key);
    };
    // Sort references into the cached payload; deep-cloning ~15k
    // rows per request was pure heap churn (only top 30 are served).
    let empty: Vec<Value> = Vec::new();
    let mut rows: Vec<&Value> = payload.get("rows").and_then(|v| v.as_array())
        .unwrap_or(&empty).iter().collect();
    // Python: sorted(key=(r[field] is None, -(r[field] or 0))) — stable.
    rows.sort_by(|a, b| {
        let fa = a.get(field).and_then(|v| v.as_f64());
        let fb = b.get(field).and_then(|v| v.as_f64());
        (fa.is_none(), -(fa.unwrap_or(0.0))).partial_cmp(&(fb.is_none(), -(fb.unwrap_or(0.0))))
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    let total = rows.len();
    let items: Vec<Value> = rows.iter().take(30).enumerate().map(|(i, r)| {
        let mut m = Map::new();
        m.insert("rank".into(), json!(i + 1));
        for k in ["code", "name", "date", "nav", "daily", "w1", "m1", "m3", "m6", "y1", "ytd"] {
            m.insert(k.into(), r.get(k).cloned().unwrap_or(Value::Null));
        }
        Value::Object(m)
    }).collect();
    Json(json!({"period": period, "cat": cat,
                "updated_at": payload.get("updated_at").cloned().unwrap_or(Value::Null),
                "total": total, "stale": stale, "items": items})).into_response()
}

async fn rank_qdii_us(State(st): State<AppState>, headers: HeaderMap,
                      ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    common::blocking(move || rank_qdii_us_inner(st, headers, peer)).await
}
fn rank_qdii_us_inner(st: AppState, headers: HeaderMap,
                      peer: SocketAddr) -> Response {
    if let Err(r) = common::current_user(&st, &headers, Some(peer)) { return r; }
    let Some((payload, stale)) = board_payload(&st, "qdii_us_v3", QDII_US_TTL) else {
        return warming(&st, "qdii_us_v3");
    };
    let items: Vec<Value> = payload.get("items").and_then(|v| v.as_array())
        .cloned().unwrap_or_default().iter().enumerate().map(|(i, x)| {
            let mut m = x.as_object().cloned().unwrap_or_default();
            let mut out = Map::new();
            out.insert("rank".into(), json!(i + 1));
            out.append(&mut m);
            Value::Object(out)
        }).collect();
    Json(json!({"updated_at": payload.get("updated_at").cloned().unwrap_or(Value::Null),
                "total": payload.get("total").cloned().unwrap_or(Value::Null),
                "stale": stale,
                "excluded_low_coverage": payload.get("excluded_low_coverage").cloned().unwrap_or(json!(0)),
                "items": items})).into_response()
}

fn vol_board(st: &AppState, headers: &HeaderMap, peer: SocketAddr,
             q: &HashMap<String, String>,
             sort_field: &str, reverse: bool) -> Response {
    if let Err(r) = common::current_user(st, headers, Some(peer)) { return r; }
    let cat = q.get("cat").map(|s| s.as_str()).unwrap_or("all");
    let cat = if RANK_CATS.contains(&cat) { cat } else { "all" };
    let window = q.get("window").map(|s| s.as_str()).unwrap_or("1y");
    let window = if ["1m", "3m", "6m", "1y"].contains(&window) { window } else { "1y" };
    let key = if cat == "all" { "vol3_top".to_string() } else { format!("vol3_{cat}") };
    let Some((payload, stale)) = board_payload(st, &key, VOL_TTL) else {
        return warming(&st, &key);
    };
    let mut rows: Vec<Value> = Vec::new();
    for x in payload.get("items").and_then(|v| v.as_array()).cloned().unwrap_or_default() {
        let Some(m) = x.get("w").and_then(|w| w.get(window)) else { continue };
        if m.get(sort_field).map(|v| v.is_null()).unwrap_or(true) { continue; }
        rows.push(json!({
            "code": x.get("code").cloned().unwrap_or(Value::Null),
            "name": x.get("name").cloned().unwrap_or(Value::Null),
            "vol": m.get("vol").cloned().unwrap_or(Value::Null),
            "ret": m.get("ret").cloned().unwrap_or(Value::Null),
            "ratio": m.get("ratio").cloned().unwrap_or(Value::Null),
            "y1": x.get("y1").cloned().unwrap_or(Value::Null),
            "periods_hit": x.get("periods_hit").cloned().unwrap_or(Value::Null),
            "adjusted": x.get("adjusted").cloned().unwrap_or(json!(true)),
        }));
    }
    rows.sort_by(|a, b| {
        let fa = a.get(sort_field).and_then(|v| v.as_f64()).unwrap_or(0.0);
        let fb = b.get(sort_field).and_then(|v| v.as_f64()).unwrap_or(0.0);
        let ord = fa.partial_cmp(&fb).unwrap_or(std::cmp::Ordering::Equal);
        if reverse { ord.reverse() } else { ord }
    });
    let items: Vec<Value> = rows.iter().take(30).enumerate().map(|(i, r)| {
        let mut out = Map::new();
        out.insert("rank".into(), json!(i + 1));
        if let Some(o) = r.as_object() { for (k, v) in o { out.insert(k.clone(), v.clone()); } }
        Value::Object(out)
    }).collect();
    Json(json!({"cat": payload.get("cat").cloned().unwrap_or(json!(cat)),
                "window": window,
                "updated_at": payload.get("updated_at").cloned().unwrap_or(Value::Null),
                "total": payload.get("total").cloned().unwrap_or(Value::Null),
                "pool_size": payload.get("pool_size").cloned()
                    .unwrap_or_else(|| payload.get("total").cloned().unwrap_or(Value::Null)),
                "stale": stale, "items": items})).into_response()
}

async fn rank_vol(State(st): State<AppState>, headers: HeaderMap,
                  ConnectInfo(peer): ConnectInfo<SocketAddr>,
                  Query(q): Query<HashMap<String, String>>) -> Response {
    common::blocking(move || vol_board(&st, &headers, peer, &q, "vol", false)).await
}
async fn rank_ratio(State(st): State<AppState>, headers: HeaderMap,
                    ConnectInfo(peer): ConnectInfo<SocketAddr>,
                    Query(q): Query<HashMap<String, String>>) -> Response {
    common::blocking(move || vol_board(&st, &headers, peer, &q, "ratio", true)).await
}

/// CN (UTC+8) day start epoch.
fn cn_day_start(now: i64) -> i64 {
    (now + 8 * 3600).div_euclid(86400) * 86400 - 8 * 3600
}

/// Merged curve (Tencent base + own tail + final point), SWR like Python:
/// cached series paints immediately (stale flag past 120s = 更新中),
/// own points recorded since compute merge into the tail on every poll;
/// cold cache returns today's own points immediately and recomputes in
/// the background.
async fn history_today(State(st): State<AppState>, headers: HeaderMap,
                       ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    common::blocking(move || history_today_inner(st, headers, peer)).await
}
fn history_today_inner(st: AppState, headers: HeaderMap,
                       peer: SocketAddr) -> Response {
    let (uid, _) = match common::current_user(&st, &headers, Some(peer)) { Ok(v) => v, Err(r) => return r };
    let now = now_epoch();
    let hit = st.series_cache.lock().unwrap().get(&uid).cloned();
    if let Some((computed_at, mut series)) = hit {
        let age = now - computed_at;
        let ttl = if series.values().any(|v| v.as_array().map(|a| a.len() >= 2).unwrap_or(false)) {
            SERIES_TTL
        } else { SERIES_EMPTY_TTL };
        if age > ttl { spawn_series_refresh(&st, uid); }
        let nonempty: Vec<String> = series.iter()
            .filter(|(_, pts)| pts.as_array().map(|a| !a.is_empty()).unwrap_or(false))
            .map(|(c, _)| c.clone()).collect();
        if !nonempty.is_empty() {
            let start = curve::series_window_start(timeutil::cn(now));
            let own = st.store.own_minute_points(&nonempty, start);
            // HK half day: HK-dominant funds merge with the 12:00
            // cutoff (also filters a cached afternoon tail); A
            // funds merge uncut.
            let cutoffs = st.store.hk_half_cutoffs(&nonempty, now);
            if own.values().any(|v| !v.is_empty()) || !cutoffs.is_empty() {
                for code in &nonempty {
                    let base: Vec<(i64, f64)> = series[code].as_array()
                        .map(|a| a.iter().filter_map(|p| {
                            Some((p.get(0)?.as_i64()?, p.get(1)?.as_f64()?))
                        }).collect()).unwrap_or_default();
                    let merged = core::merge_own_points(
                        &base, own.get(code).map(|v| &v[..]).unwrap_or(&[]),
                        Some(now), cutoffs.get(code).copied());
                    series.insert(code.clone(), json!(merged.iter()
                        .map(|(ts, v)| json!([ts, v])).collect::<Vec<_>>()));
                }
            }
        }
        return Json(json!({"series": series, "age_s": age,
                           "stale": age > SERIES_STALE_MAX})).into_response();
    }
    spawn_series_refresh(&st, uid);
    let day_start = cn_day_start(now);
    let codes: Vec<String> = {
        let Ok(conn) = open_db(&st.db_path) else {
            return err(StatusCode::INTERNAL_SERVER_ERROR, "db");
        };
        let mut out = Vec::new();
        if let Ok(mut stmt) = conn.prepare(
            "SELECT fund_code FROM user_funds WHERE user_id=?1 \
             UNION SELECT fund_code FROM user_holdings WHERE user_id=?1") {
            if let Ok(rows) = stmt.query_map([uid], |r| r.get::<_, String>(0)) {
                out = rows.flatten().collect();
            }
        }
        out
    };
    let own = st.store.own_minute_points(&codes, day_start);
    // HK half day cold paint: drop HK-dominant funds' post-12:00
    // own points here too.
    let cutoffs = st.store.hk_half_cutoffs(&codes, now);
    let mut series = Map::new();
    for code in &codes {
        let mut pts = own.get(code).cloned().unwrap_or_default();
        if let Some(cut) = cutoffs.get(code) {
            pts.retain(|(ts, _)| ts <= cut);
        }
        series.insert(code.clone(), json!(pts.iter()
            .map(|(ts, v)| json!([ts, v])).collect::<Vec<_>>()));
    }
    Json(json!({"series": series, "age_s": SERIES_STALE_MAX + 1, "stale": true}))
        .into_response()
}

/// Full estimates compute with Python SWR cache semantics: cached payload
/// serves immediately however old (age_s/_stale_cache/stale flags),
/// background refresh past EST_TTL; cold cache computes synchronously.
/// Cold compute is singleflight via est_running: exactly one caller
/// (handler or spawn_est_refresh) computes per uid, concurrent cold
/// callers wait for the cache fill instead of duplicating the compute
/// (each duplicate queues on upstream budgets/semaphore and multiplies
/// load exactly when upstream is slowest). The claim is released inside
/// the blocking task, so a disconnected waiter/compute caller cannot
/// strand the uid in est_running.
async fn estimates(State(st): State<AppState>, headers: HeaderMap,
                   ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (uid, _) = match common::current_user(&st, &headers, Some(peer)) { Ok(v) => v, Err(r) => return r };
    loop {
        let now = now_epoch();
        let hit = st.est_cache.lock().unwrap().get(&uid).cloned();
        if let Some((computed_at, payload)) = hit {
            let age = now - computed_at;
            if age > EST_TTL { spawn_est_refresh(&st, uid); }
            let mut out = payload.as_object().cloned().unwrap_or_default();
            out.insert("data_flow_ok".into(),
                json!(st.store.client.data_flow_ok(now as f64)));
            out.insert("_stale_cache".into(), json!(age > EST_MAX_AGE));
            out.insert("stale".into(), json!(age > SERIES_STALE_MAX));
            out.insert("age_s".into(), json!(age));
            return Json(Value::Object(out)).into_response();
        }
        if st.est_running.lock().unwrap().insert(uid) {
            // We claimed the cold compute for this uid.
            let store = st.store.clone();
            let est_cache = st.est_cache.clone();
            let est_running = st.est_running.clone();
            let gate = st.compute_gate.clone();
            let payload = tokio::task::spawn_blocking(move || {
                let _permit = ComputePermit::acquire(&gate, 6);
                let result = std::panic::catch_unwind(
                    std::panic::AssertUnwindSafe(
                        || store.compute_estimates(uid, now_epoch())));
                let payload = match result {
                    Ok(payload) => {
                        cache_put(&est_cache, uid, (now_epoch(), payload.clone()));
                        payload
                    }
                    Err(_) => {
                        eprintln!("[estimates] cold compute failed for uid {uid}");
                        json!({"funds": [], "categories": [],
                            "refresh_seconds": 60, "version": APP_VERSION,
                            "disclaimer": "自算估值，仅供参考，以基金公司公布净值为准"})
                    }
                };
                est_running.lock().unwrap().remove(&uid);
                payload
            }).await.unwrap_or_else(|_| json!({"funds": [], "categories": [],
                "refresh_seconds": 60, "version": APP_VERSION,
                "disclaimer": "自算估值，仅供参考，以基金公司公布净值为准"}));
            let mut out = payload.as_object().cloned().unwrap_or_default();
            out.insert("data_flow_ok".into(),
                json!(st.store.client.data_flow_ok(now_epoch() as f64)));
            out.insert("_stale_cache".into(), json!(false));
            out.insert("stale".into(), json!(false));
            out.insert("age_s".into(), json!(0));
            return Json(Value::Object(out)).into_response();
        }
        // Another caller is computing this uid cold: wait for its
        // cache fill (async sleep, no worker held). If that compute
        // fails without caching, the loop re-claims and retries.
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }
}

// worker_threads=16, not the core-count default (2 on sj2): light
// handlers (config/me/index, biz CRUD) still do synchronous SQLite
// on the async worker; every handler that can block on upstream
// curl / heavy DB / CPU goes through common::blocking
// (spawn_blocking) since the sector-overview cutover failure,
// where inline blocking starved /api/config. 32 was cut to 16 for the sj2
// memory budget (962MB total): each extra worker is another stack
// + allocator arena contender under load, and /api/config p99
// stayed in single-digit/low-double-digit ms at 16 in load tests.
// max_blocking_threads caps the spawn_blocking pool (default 512)
// for the same reason; cold computes are gated to 4 anyway.
fn main() {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(16)
        .max_blocking_threads(32)
        .enable_all()
        .build()
        .expect("tokio runtime")
        .block_on(run());
}

async fn run() {
    let args: Vec<String> = std::env::args().collect();
    if args.get(1).map(|a| a.as_str()) == Some("golden") {
        let path = args.get(2).map(|s| s.as_str()).unwrap_or("fixtures/golden.json");
        match golden::run(path) {
            Ok(out) => { println!("{out}"); return; }
            Err(e) => { eprintln!("golden failed: {e}"); std::process::exit(1); }
        }
    }
    if args.get(1).map(|a| a.as_str()) == Some("baro-golden") {
        let path = args.get(2).map(|s| s.as_str())
            .unwrap_or("fixtures/baro_golden.json");
        match barometer::golden_score_file(path) {
            Ok(out) => { println!("{out}"); return; }
            Err(e) => { eprintln!("baro-golden failed: {e}");
                        std::process::exit(1); }
        }
    }
    let db_path = std::env::var("FUND_DB").unwrap_or_else(|_| "fund.db".into());
    let static_dir = std::env::var("STATIC_DIR").unwrap_or_else(|_| "static".into());
    let host = std::env::var("HOST").unwrap_or_else(|_| "127.0.0.1".into());
    let port: u16 = std::env::var("PORT").ok().and_then(|v| v.parse().ok()).unwrap_or(8001);
    // Upstream: disabled unless FUND_UPSTREAM_ENABLE=1 (shadow default
    // zero real upstream calls). Silence state loads from the shared DB
    // (read-only); persistence only to FUND_SILENCE_STATE_PATH if set,
    // never writes the shared DB in shadow.
    let write_enabled = std::env::var("FUND_WRITE_ENABLE")
        .map(|v| v.trim() == "1").unwrap_or(false);
    let bg = Arc::new(workers::BgState::from_env());
    let writer = Arc::new(writeback::DbWriter::new(&db_path, write_enabled));
    let client = upstream::UpstreamClient::from_env();
    {
        let mut mgr = client.manager.lock().unwrap();
        let mut loaded: Option<Value> = None;
        if write_enabled {
            // Python _persist_upstream_silence -> upstream_state table
            let w = writer.clone();
            mgr.set_persist(move |state: &Value| {
                w.upstream_silence(state);
            });
        } else if let Ok(path) = std::env::var("FUND_SILENCE_STATE_PATH") {
            if let Ok(text) = std::fs::read_to_string(&path) {
                loaded = serde_json::from_str(&text).ok();
            }
            mgr.set_persist(move |state: &Value| {
                let tmp = format!("{path}.tmp");
                if std::fs::write(&tmp, state.to_string()).is_ok() {
                    let _ = std::fs::rename(&tmp, &path);
                }
            });
        }
        if loaded.is_none() {
            if let Ok(conn) = open_db(&db_path) {
                if let Ok(text) = conn.query_row(
                    "SELECT value FROM upstream_state WHERE key='silence'",
                    [], |r| r.get::<_, String>(0)) {
                    loaded = serde_json::from_str(&text).ok();
                }
            }
        }
        if let Some(state) = loaded { mgr.import_silence_state(&state); }
    }
    let store = Arc::new(store::Store {
        db_path: Arc::new(db_path.clone()),
        client: Arc::new(client),
        caches: Arc::new(store::Caches::default()),
        writer: writer.clone(),
        bg: bg.clone(),
    });
    if write_enabled {
        // Cutover/test only: create phase-3 tables if missing (no-op on
        // a Python-migrated DB). Shadow default never writes.
        if let Ok(conn) = Connection::open(&db_path) {
            let _ = conn.execute_batch(
                "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; \
                 PRAGMA busy_timeout=5000;");
            common::ensure_write_schema(&conn);
            writeback::ensure_cache_schema(&conn);
        }
    }
    let feedback_dir = std::env::var("FEEDBACK_DIR")
        .unwrap_or_else(|_| "feedback_shots".into());
    let base_dir = std::env::var("FUND_BASE_DIR").unwrap_or_else(|_| {
        std::path::Path::new(&static_dir).parent()
            .filter(|p| !p.as_os_str().is_empty())
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_else(|| ".".into())
    });
    let state = AppState {
        write_enabled,
        feedback_dir: Arc::new(feedback_dir),
        base_dir: Arc::new(base_dir),
        store,
        est_cache: Arc::new(Mutex::new(HashMap::new())),
        series_cache: Arc::new(Mutex::new(HashMap::new())),
        est_running: Arc::new(Mutex::new(HashSet::new())),
        series_running: Arc::new(Mutex::new(HashSet::new())),
        db_path: Arc::new(db_path),
        static_dir: Arc::new(static_dir),
        email_auth: std::env::var("EMAIL_AUTH").map(|v| v.trim() == "1").unwrap_or(false),
        bg_enabled: bg.enabled,
        admin_stats_cache: Arc::new(Mutex::new(None)),
        board_cache: Arc::new(Mutex::new(HashMap::new())),
        compute_gate: Arc::new((Mutex::new(0), Condvar::new())),
    };
    if state.bg_enabled {
        workers::spawn_all(state.clone());
    }
    let app = Router::new()
        .route("/", get(index))
        .route("/api/config", get(config))
        .route("/api/email/send-code", post(auth_api::send_email_code))
        .route("/api/register", post(auth_api::register))
        .route("/api/password/reset", post(auth_api::reset_password))
        .route("/api/email/bind", post(auth_api::bind_email))
        .route("/api/username/change", post(auth_api::change_username))
        .route("/api/login", post(auth_api::login))
        .route("/api/logout", post(auth_api::logout))
        .route("/api/me", get(me))
        .route("/api/settings", get(auth_api::get_settings)
            .post(auth_api::save_settings))
        .route("/api/change-password", post(auth_api::change_password))
        .route("/api/admin/users", get(admin_api::admin_list_users)
            .post(admin_api::admin_create_user))
        .route("/api/admin/users/{user_id}",
            delete(admin_api::admin_delete_user))
        .route("/api/admin/users/{user_id}/password",
            post(admin_api::admin_reset_password))
        .route("/api/admin/users/{user_id}/disable",
            post(admin_api::admin_disable_user))
        .route("/api/admin/users/{user_id}/enable",
            post(admin_api::admin_enable_user))
        .route("/api/admin/ops-logs", get(admin_api::admin_ops_logs))
        .route("/api/admin/login-logs", get(admin_api::admin_login_logs))
        .route("/api/notice", get(admin_api::get_notice))
        .route("/api/admin/notice", post(admin_api::admin_publish_notice))
        .route("/api/admin/notice/clear", post(admin_api::admin_clear_notice))
        .route("/api/feedback", post(admin_api::submit_feedback))
        .route("/api/feedback/mine", get(admin_api::my_feedback))
        .route("/api/feedback/{ticket_id}/close",
            post(admin_api::close_feedback))
        .route("/api/feedback/{ticket_id}/screenshot",
            get(admin_api::feedback_screenshot))
        .route("/api/admin/feedback", get(admin_api::admin_list_feedback))
        .route("/api/admin/feedback/{ticket_id}/processed",
            post(admin_api::admin_mark_feedback_processed))
        .route("/api/features/unseen", get(admin_api::unseen_features))
        .route("/api/features/{key}/seen", post(admin_api::mark_feature_seen))
        .route("/api/watchlist", get(biz_api::get_watchlist)
            .post(biz_api::add_watchlist))
        .route("/api/watchlist/{item_id}", delete(biz_api::delete_watchlist))
        .route("/api/watchlist/reorder", post(biz_api::reorder_watchlist))
        .route("/api/categories/reorder", post(biz_api::reorder_categories))
        .route("/api/categories", post(biz_api::create_category))
        .route("/api/categories/rename", post(biz_api::rename_category))
        .route("/api/categories/delete", post(biz_api::delete_category))
        .route("/api/watchlist/{item_id}/category",
            post(biz_api::set_category))
        .route("/api/holdings", get(biz_api::get_holdings)
            .post(biz_api::add_holding))
        .route("/api/holdings/{holding_id}",
            put(biz_api::update_holding).delete(biz_api::delete_holding))
        .route("/api/holdings/{fund_code}/dividend-mode",
            put(biz_api::set_dividend_mode))
        .route("/api/holding-categories/reorder",
            post(biz_api::reorder_holding_categories))
        .route("/api/holding-categories",
            post(biz_api::create_holding_category))
        .route("/api/holding-categories/rename",
            post(biz_api::rename_holding_category))
        .route("/api/holding-categories/delete",
            post(biz_api::delete_holding_category))
        .route("/api/holdings/{fund_code}/category",
            put(biz_api::set_holding_category))
        .route("/api/estimates", get(estimates))
        .route("/api/history/today", get(history_today))
        .route("/api/admin/prewarm", get(admin_api::admin_prewarm))
        .route("/api/admin/data-sources", get(admin_api::admin_data_sources))
        .route("/api/admin/system-status", get(admin_api::admin_system_status))
        .route("/api/rank/returns", get(rank_returns))
        .route("/api/rank/vol", get(rank_vol))
        .route("/api/rank/qdii-vol", get(rank_vol))
        .route("/api/rank/ratio", get(rank_ratio))
        .route("/api/rank/qdii-us", get(rank_qdii_us))
        .route("/api/rank/sector-flow", get(rank_sector_flow))
        .route("/api/rank/stock-flow", get(rank_stock_flow))
        .route("/api/admin/backups", get(misc_api::admin_backups)
            .post(misc_api::admin_backup_create))
        .route("/api/admin/drift", get(misc_api::admin_drift))
        .route("/api/admin/backups/upload",
            post(misc_api::admin_backup_upload))
        .route("/api/admin/backups/{name}/download",
            get(misc_api::admin_backup_download))
        .route("/api/backup/download",
            get(misc_api::backup_download_latest))
        .route("/api/admin/backups/{name}/restore",
            post(misc_api::admin_backup_restore))
        .route("/api/search", get(misc_api::search))
        .route("/api/holdings/ocr", post(misc_api::holdings_ocr))
        .route("/api/fund/{code}", get(misc_api::fund_detail))
        .route("/api/market/sector-overview",
            get(misc_api::market_sector_overview))
        .route("/api/market/sector-watch",
            post(misc_api::market_sector_watch_add)
            .delete(misc_api::market_sector_watch_remove))
        .route("/api/market/us", get(misc_api::market_us))
        .route("/api/market/cn", get(misc_api::market_cn))
        .route("/api/market/etf-flow", get(misc_api::market_etf_flow))
        .route("/api/market/barometer", get(misc_api::market_barometer))
        .with_state(state.clone());
    let listener = tokio::net::TcpListener::bind((host.as_str(), port)).await.unwrap();
    eprintln!("fund-valuation-rs {APP_VERSION} listening on {host}:{port} \
               write={} bg={} upstream={}",
              state.store.writer.enabled(), state.bg_enabled, state.store.client.enabled());
    axum::serve(listener, app.into_make_service_with_connect_info::<SocketAddr>())
        .await.unwrap();
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn iso_epoch() {
        assert_eq!(parse_iso_epoch("1970-01-01T00:00:00+00:00"), Some(0));
        assert_eq!(parse_iso_epoch("2026-12-24T04:00:00+00:00"),
                   parse_iso_epoch("2026-12-24T12:00:00+08:00"));
        assert_eq!(parse_iso_epoch("garbage"), None);
    }
    #[test]
    fn cn_day() {
        // 2026-12-24 12:00 CST = 04:00 UTC; day start = 2026-12-23 16:00 UTC
        let noon_cst = parse_iso_epoch("2026-12-24T12:00:00+08:00").unwrap();
        assert_eq!(cn_day_start(noon_cst),
                   parse_iso_epoch("2026-12-24T00:00:00+08:00").unwrap());
    }
}
