//! Remaining endpoints (phase 3 block 3): backups/drift/search/OCR/
//! fund detail/market. Fields/status/error text mirror app.py.
//! Backup writes obey the shadow switch (write_guard) like every
//! other write path; list/download are read-only.
use crate::beta::*;
use crate::common::*;
use crate::fetchers::{fuyao_enabled, short_industry, url_encode};
use crate::timeutil::py_round;
use crate::store::Store;
use crate::timeutil::*;
use crate::{now_epoch, AppState};
use axum::body::Bytes;
use axum::extract::{ConnectInfo, Path, Query, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;
use std::path::{Path as FsPath, PathBuf};

fn backup_dir(st: &AppState) -> PathBuf {
    FsPath::new(&*st.db_path).parent()
        .map(|p| p.join("backups"))
        .unwrap_or_else(|| PathBuf::from("backups"))
}
pub fn backup_name_ok(name: &str) -> bool {
    // ^fund-backup-\d{8}-\d{6}\.db(\.gz)?$
    let Some(rest) = name.strip_prefix("fund-backup-") else {
        return false };
    let (stamp, ext) = if let Some(s) = rest.strip_suffix(".db.gz") {
        (s, true)
    } else if let Some(s) = rest.strip_suffix(".db") {
        (s, false)
    } else { return false };
    let _ = ext;
    stamp.len() == 15 && stamp.as_bytes()[8] == b'-'
        && stamp[..8].bytes().all(|b| b.is_ascii_digit())
        && stamp[9..].bytes().all(|b| b.is_ascii_digit())
}
fn sidecar(path: &FsPath) -> PathBuf {
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let stem = name.strip_suffix(".gz").unwrap_or(&name);
    let stem = stem.strip_suffix(".db").unwrap_or(stem);
    path.with_file_name(format!("{stem}.json"))
}
fn backup_entry(path: &FsPath) -> Value {
    let meta: Value = std::fs::read_to_string(sidecar(path))
        .ok().and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(json!({}));
    let created_at = meta["created_at"].as_str()
        .filter(|s| !s.is_empty()).map(|s| s.to_string())
        .unwrap_or_else(|| {
            let name = path.file_name().unwrap_or_default()
                .to_string_lossy().to_string();
            let stamp = name.strip_prefix("fund-backup-")
                .and_then(|r| r.strip_suffix(".db.gz")
                    .or_else(|| r.strip_suffix(".db")));
            match stamp.and_then(|s| {
                let d = Date::parse(&format!("{}-{}-{}",
                    &s[0..4], &s[4..6], &s[6..8]))?;
                let (h, m, sec) = (s[9..11].parse().ok()?,
                                   s[11..13].parse().ok()?,
                                   s[13..15].parse().ok()?);
                Some(crate::barometer::cn_iso(epoch_at(
                    DateTime { date: d, hour: h, min: m, sec }, 8)))
            }) {
                Some(v) => v,
                None => {
                    let mtime = std::fs::metadata(path)
                        .and_then(|m| m.modified()).ok()
                        .and_then(|t| t.duration_since(
                            std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_secs() as i64).unwrap_or(0);
                    crate::barometer::cn_iso(mtime)
                }
            }
        });
    json!({
        "name": path.file_name().unwrap_or_default().to_string_lossy(),
        "created_at": created_at,
        "kind": meta["kind"].as_str().filter(|s| !s.is_empty())
            .unwrap_or("manual"),
        "size_bytes": std::fs::metadata(path).map(|m| m.len())
            .unwrap_or(0),
        "app_version": meta["app_version"].as_str().unwrap_or(""),
        "compressed": path.to_string_lossy().ends_with(".gz"),
    })
}
pub fn list_backups(st: &AppState) -> Vec<Value> {
    let dir = backup_dir(st);
    let Ok(entries) = std::fs::read_dir(&dir) else { return Vec::new() };
    let mut paths: Vec<PathBuf> = entries.flatten()
        .map(|e| e.path())
        .filter(|p| p.file_name()
            .map(|n| backup_name_ok(&n.to_string_lossy()))
            .unwrap_or(false))
        .collect();
    paths.sort_by(|a, b| b.file_name().cmp(&a.file_name()));
    paths.iter().map(|p| backup_entry(p)).collect()
}
fn prune_backups(st: &AppState) {
    for e in list_backups(st).into_iter().skip(10) {
        let p = backup_dir(st).join(e["name"].as_str().unwrap_or(""));
        let _ = std::fs::remove_file(sidecar(&p));
        let _ = std::fs::remove_file(&p);
    }
}
/// Real gzip compression matching Python gzip.open (level 9) via
/// the system gzip (same dependency gunzip already uses for
/// restore). Falls back to stored blocks if gzip is unavailable,
/// so a backup is never lost to a missing binary. Restore accepts
/// both this and legacy stored packages (gunzip handles either).
/// Streaming file->file gzip: chunked copy both ways, never holds
/// the raw DB or the compressed package in memory (the whole-buffer
/// version peaked ~500MB on a 337MB DB and thrash-killed the
/// service under a MemoryHigh cap, 2026-12-28).
pub fn gzip_file(src: &FsPath, dst: &FsPath) -> Result<(), String> {
    use std::io::{BufReader, BufWriter};
    let spawned = std::process::Command::new("gzip")
        .args(["-9", "-c"]).stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null()).spawn();
    if let Ok(mut child) = spawned {
        let mut stdin = child.stdin.take().unwrap();
        let mut stdout = child.stdout.take().unwrap();
        let src_owned = src.to_path_buf();
        let writer = std::thread::spawn(move || -> std::io::Result<()> {
            let mut f = BufReader::new(std::fs::File::open(&src_owned)?);
            std::io::copy(&mut f, &mut stdin)?;
            Ok(())
        });
        let out_file = std::fs::File::create(dst)
            .map_err(|e| e.to_string())?;
        let mut out = BufWriter::new(out_file);
        let copied = std::io::copy(&mut stdout, &mut out)
            .and_then(|n| std::io::Write::flush(&mut out).map(|_| n));
        let status = child.wait().map_err(|e| e.to_string())?;
        let wrote = writer.join().unwrap_or(Err(
            std::io::Error::new(std::io::ErrorKind::Other, "writer")));
        if status.success() && wrote.is_ok()
            && copied.map(|n| n >= 18).unwrap_or(false) {
            return Ok(());
        }
        let _ = std::fs::remove_file(dst);
    }
    gzip_stored_file(src, dst)
}
/// Streaming stored-block gzip fallback (see gzip_stored).
fn gzip_stored_file(src: &FsPath, dst: &FsPath) -> Result<(), String> {
    use std::io::{BufReader, BufWriter, Read, Write};
    let mut f = BufReader::new(
        std::fs::File::open(src).map_err(|e| e.to_string())?);
    let mut out = BufWriter::new(
        std::fs::File::create(dst).map_err(|e| e.to_string())?);
    let result = (|| -> std::io::Result<()> {
        out.write_all(&[0x1f, 0x8b, 8, 0, 0, 0, 0, 0, 0, 255])?;
        let mut crc = 0xFFFF_FFFFu32;
        let mut total: u64 = 0;
        let mut buf = vec![0u8; 65535];
        loop {
            let mut n = 0;
            while n < buf.len() {
                let r = f.read(&mut buf[n..])?;
                if r == 0 { break; }
                n += r;
            }
            let last = n < buf.len();
            out.write_all(&[if last { 1 } else { 0 }])?;
            out.write_all(&(n as u16).to_le_bytes())?;
            out.write_all(&(!(n as u16)).to_le_bytes())?;
            out.write_all(&buf[..n])?;
            crc = crc32_update(crc, &buf[..n]);
            total += n as u64;
            if last { break; }
        }
        out.write_all(&(!crc).to_le_bytes())?;
        out.write_all(&(total as u32).to_le_bytes())?;
        out.flush()
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(dst);
    }
    result.map_err(|e| e.to_string())
}
/// gzip with stored (uncompressed) deflate blocks: valid gzip,
/// kept as fallback + legacy-package compatibility fixture.
pub fn gzip_stored(data: &[u8]) -> Vec<u8> {
    let mut out = vec![0x1f, 0x8b, 8, 0, 0, 0, 0, 0, 0, 255];
    for (i, chunk) in data.chunks(65535).enumerate() {
        let last = (i + 1) * 65535 >= data.len();
        out.push(if last { 1 } else { 0 });
        let len = chunk.len() as u16;
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&(!len).to_le_bytes());
        out.extend_from_slice(chunk);
    }
    if data.is_empty() {
        out.extend_from_slice(&[1, 0, 0, 255, 255]);
    }
    out.extend_from_slice(&crc32(data).to_le_bytes());
    out.extend_from_slice(&(data.len() as u32).to_le_bytes());
    out
}
fn crc32(data: &[u8]) -> u32 {
    !crc32_update(0xFFFF_FFFF, data)
}
fn crc32_update(mut crc: u32, data: &[u8]) -> u32 {
    for &b in data {
        crc ^= b as u32;
        for _ in 0..8 {
            crc = if crc & 1 != 0 {
                (crc >> 1) ^ 0xEDB8_8320
            } else { crc >> 1 };
        }
    }
    crc
}
pub fn gunzip(data: &[u8]) -> Result<Vec<u8>, String> {
    use std::io::Write;
    let mut child = std::process::Command::new("gzip")
        .args(["-dc"]).stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn().map_err(|e| e.to_string())?;
    // write stdin on a thread: decompressed output can exceed the
    // stdout pipe buffer while we are still feeding input
    let mut stdin = child.stdin.take().unwrap();
    let owned = data.to_vec();
    let writer = std::thread::spawn(move || {
        let _ = stdin.write_all(&owned);
    });
    let out = child.wait_with_output().map_err(|e| e.to_string())?;
    let _ = writer.join();
    if out.status.success() {
        return Ok(out.stdout);
    }
    return Err("gzip decompress failed".into());
}
fn stamp_name(epoch: i64) -> String {
    let t = cn(epoch);
    format!("fund-backup-{:04}{:02}{:02}-{:02}{:02}{:02}.db.gz",
            t.date.y, t.date.m, t.date.d, t.hour, t.min, t.sec)
}
pub fn make_backup(st: &AppState, kind: &str, now: i64)
    -> Result<Value, String> {
    let dir = backup_dir(st);
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let mut stamp = now;
    let (name, dest) = loop {
        let name = stamp_name(stamp);
        let dest = dir.join(&name);
        let legacy = dir.join(name.replace(".db.gz", ".db"));
        if !dest.exists() && !legacy.exists() {
            break (name, dest);
        }
        stamp += 1;
    };
    let raw = dir.join(format!("{name}.rawtmp"));
    let result = (|| -> Result<(), String> {
        let src = rusqlite::Connection::open(&*st.db_path)
            .map_err(|e| e.to_string())?;
        let _ = src.execute_batch("PRAGMA busy_timeout=5000;");
        let mut dst = rusqlite::Connection::open(&raw)
            .map_err(|e| e.to_string())?;
        let _ = dst.execute_batch("PRAGMA busy_timeout=5000;");
        let backup = rusqlite::backup::Backup::new(&src, &mut dst)
            .map_err(|e| e.to_string())?;
        backup.run_to_completion(100, std::time::Duration::from_millis(10),
                                 None).map_err(|e| e.to_string())?;
        drop(backup);
        drop(dst);
        drop(src);
        gzip_file(&raw, &dest)?;
        Ok(())
    })();
    let _ = std::fs::remove_file(&raw);
    result?;
    let meta = json!({
        "created_at": crate::barometer::cn_iso(now),
        "app_version": crate::APP_VERSION, "kind": kind,
        "size_bytes": std::fs::metadata(&dest).map(|m| m.len())
            .unwrap_or(0),
        "compressed": true});
    std::fs::write(sidecar(&dest), meta.to_string())
        .map_err(|e| e.to_string())?;
    prune_backups(st);
    let mut entry = meta;
    entry["name"] = json!(name);
    Ok(entry)
}
fn validate_db_bytes(data: &[u8], tmp: &FsPath)
    -> Result<HashSet<String>, String> {
    if data.len() < 16 || &data[..16] != b"SQLite format 3\0" {
        return Err("备份文件不是有效的 SQLite 数据库".into());
    }
    std::fs::write(tmp, data).map_err(|e| e.to_string())?;
    let conn = rusqlite::Connection::open_with_flags(tmp,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|_| "备份文件不是有效的 SQLite 数据库".to_string())?;
    let ok: String = conn.query_row("PRAGMA integrity_check", [],
        |r| r.get(0))
        .map_err(|_| "备份文件不是有效的 SQLite 数据库".to_string())?;
    if ok != "ok" {
        return Err("备份文件完整性校验失败".into());
    }
    let mut stmt = conn.prepare(
        "SELECT name FROM sqlite_master WHERE type='table'")
        .map_err(|e| e.to_string())?;
    let tables: HashSet<String> = stmt.query_map([], |r| r.get(0))
        .map_err(|e| e.to_string())?.flatten().collect();
    Ok(tables)
}
pub fn restore_backup(st: &AppState, name: &str, now: i64)
    -> Result<Value, String> {
    let dir = backup_dir(st);
    let path = dir.join(name);
    let tmp = dir.join(format!("{name}.restore-tmp"));
    let result = (|| -> Result<Value, String> {
        let data = if name.ends_with(".gz") {
            let raw = std::fs::read(&path).map_err(|e| e.to_string())?;
            gunzip(&raw).map_err(|_|
                "备份文件解压失败，不是有效的 gzip 备份".to_string())?
        } else {
            std::fs::read(&path).map_err(|e| e.to_string())?
        };
        let tables = validate_db_bytes(&data, &tmp)?;
        if !tables.contains("users") {
            return Err("备份文件缺少 users 表，不是有效的系统备份".into());
        }
        let pre = make_backup(st, "pre-restore", now)?;
        let src = rusqlite::Connection::open(&tmp)
            .map_err(|e| e.to_string())?;
        let mut dst = rusqlite::Connection::open(&*st.db_path)
            .map_err(|e| e.to_string())?;
        let _ = dst.execute_batch("PRAGMA busy_timeout=10000");
        let backup = rusqlite::backup::Backup::new(&src, &mut dst)
            .map_err(|e| e.to_string())?;
        backup.run_to_completion(100, std::time::Duration::from_millis(10),
                                 None).map_err(|e| e.to_string())?;
        drop(backup);
        // migrations: schema ensure (cache tables + write schema)
        crate::writeback::ensure_cache_schema(&dst);
        ensure_write_schema(&dst);
        Ok(pre)
    })();
    let _ = std::fs::remove_file(&tmp);
    result
}

pub async fn admin_backups(State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    ok_json(json!({"backups": list_backups(&st)}))
}
pub async fn admin_drift(State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Query(q): Query<HashMap<String, String>>) -> Response {
    blocking(move || admin_drift_inner(st, headers, peer, q)).await
}
fn admin_drift_inner(st: AppState, headers: HeaderMap,
    peer: SocketAddr,
    q: HashMap<String, String>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let threshold: f64 = q.get("threshold")
        .and_then(|v| v.parse().ok()).unwrap_or(1.0);
    if threshold <= 0.0 || threshold > 10.0 {
        return err(StatusCode::BAD_REQUEST, "阈值须在 0–10 之间");
    }
    let store = &st.store;
    let mut names: Vec<(String, String)> = store.query_map(
        "SELECT fund_code,MIN(fund_name) FROM user_funds GROUP BY fund_code",
        &[], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)));
    let known: HashSet<String> = names.iter().map(|n| n.0.clone()).collect();
    for code in store.query_map(
        "SELECT DISTINCT fund_code FROM user_holdings", &[],
        |r| r.get::<_, String>(0)) {
        if !known.contains(&code) {
            names.push((code.clone(), code));
        }
    }
    let mut beta: HashMap<String, BetaStored> = HashMap::new();
    for code in store.query_map("SELECT fund_code FROM fund_beta", &[],
                                |r| r.get::<_, String>(0)) {
        if let Some(row) = beta_stored(store, "fund_beta", &code) {
            beta.insert(code, row);
        }
    }
    for code in store.query_map(
        "SELECT fund_code FROM fund_bond_beta WHERE n>0", &[],
        |r| r.get::<_, String>(0)) {
        if let Some(row) = beta_stored(store, "fund_bond_beta", &code) {
            beta.insert(code, row);
        }
    }
    let rows = drift_rows(&beta, &names, threshold);
    let over = rows.iter().filter(|r| r["status"] == "over").count();
    let unknown = rows.iter().filter(|r| r["status"] == "unknown").count();
    ok_json(json!({"threshold": threshold, "window_days": 60,
        "total": rows.len(), "over_count": over,
        "unknown_count": unknown, "funds": rows}))
}
fn log_admin(st: &AppState, uid: i64, action: &str, target: &str,
             detail: &str) {
    if let Ok(conn) = open_rw(st) {
        log_admin_op(&conn, uid, action, Some("backup"), Some(target.to_string()), Some(detail));
    }
}
pub async fn admin_backup_create(State(st): State<AppState>,
    headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    blocking(move || admin_backup_create_inner(st, headers, peer)).await
}
fn admin_backup_create_inner(st: AppState,
    headers: HeaderMap,
    peer: SocketAddr) -> Response {
    let uid = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    if let Err(r) = write_guard(&st) { return r; }
    match make_backup(&st, "manual", now_epoch()) {
        Ok(entry) => {
            st.store.bg.wstat("backup", Some(now_epoch() as f64),
                Some(format!("manual backup {}",
                    entry["name"].as_str().unwrap_or(""))), None);
            log_admin(&st, uid, "backup.create",
                      entry["name"].as_str().unwrap_or(""), "manual");
            ok_json(json!({"ok": true, "backup": entry}))
        }
        Err(e) => {
            st.store.writer.log_error("backup",
                &format!("manual backup failed: {e}"), now_epoch() as f64);
            err(StatusCode::INTERNAL_SERVER_ERROR,
                &format!("备份失败：{e}"))
        }
    }
}
pub struct Part { pub name: String, pub filename: Option<String>,
                  pub content_type: String, pub data: Vec<u8> }
pub fn parse_multipart(body: &[u8], content_type: &str)
    -> Option<Vec<Part>> {
    let boundary = content_type.split("boundary=").nth(1)?
        .trim().trim_matches('"').to_string();
    let delim = format!("--{boundary}").into_bytes();
    let mut starts = Vec::new();
    let mut i = 0;
    while i + delim.len() <= body.len() {
        if &body[i..i + delim.len()] == delim.as_slice() {
            starts.push(i);
            i += delim.len();
        } else { i += 1; }
    }
    let mut parts = Vec::new();
    for w in starts.windows(2) {
        let seg = &body[w[0] + delim.len()..w[1]];
        let seg = seg.strip_prefix(b"\r\n")
            .or_else(|| seg.strip_prefix(b"\n")).unwrap_or(seg);
        let seg = seg.strip_suffix(b"\r\n")
            .or_else(|| seg.strip_suffix(b"\n")).unwrap_or(seg);
        let (head_end, sep) = seg.windows(4)
            .position(|x| x == b"\r\n\r\n").map(|p| (p, 4))
            .or_else(|| seg.windows(2).position(|x| x == b"\n\n")
                .map(|p| (p, 2)))?;
        let head = String::from_utf8_lossy(&seg[..head_end]).to_string();
        let head_l = head.to_lowercase();
        let name = head_l.split("name=\"").nth(1)?
            .split('"').next()?.to_string();
        let filename = head_l.split("filename=\"").nth(1)
            .and_then(|s| s.split('"').next()).map(|s| s.to_string());
        let part_ct = head_l.lines()
            .find(|l| l.starts_with("content-type:"))
            .map(|l| l["content-type:".len()..].trim().to_string())
            .unwrap_or_default();
        parts.push(Part { name, filename, content_type: part_ct,
                          data: seg[head_end + sep..].to_vec() });
    }
    Some(parts)
}
pub async fn admin_backup_upload(State(st): State<AppState>,
    headers: HeaderMap, ConnectInfo(peer): ConnectInfo<SocketAddr>,
    body: Bytes) -> Response {
    blocking(move || admin_backup_upload_inner(st, headers, peer, body)).await
}
fn admin_backup_upload_inner(st: AppState,
    headers: HeaderMap, peer: SocketAddr,
    body: Bytes) -> Response {
    let uid = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    if let Err(r) = write_guard(&st) { return r; }
    let ct = headers.get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok()).unwrap_or("");
    let parts = parse_multipart(&body, ct).unwrap_or_default();
    let Some(file) = parts.iter().find(|p| p.name == "file") else {
        return err422("file", "Field required");
    };
    let filename = file.filename.clone().unwrap_or_default();
    if !filename.trim().ends_with(".db.gz") {
        return err(StatusCode::BAD_REQUEST, "只接受 .db.gz 备份文件");
    }
    let raw = &file.data;
    if raw.len() > 500 * 1024 * 1024 {
        return err(StatusCode::BAD_REQUEST, "备份文件过大（上限 500MB）");
    }
    if raw.len() < 2 || raw[..2] != [0x1f, 0x8b] {
        return err(StatusCode::BAD_REQUEST, "备份文件不是有效的 gzip 备份");
    }
    let dir = backup_dir(&st);
    if std::fs::create_dir_all(&dir).is_err() {
        return err(StatusCode::INTERNAL_SERVER_ERROR, "备份目录不可写");
    }
    let data = match gunzip(raw) {
        Ok(d) => d,
        Err(_) => return err(StatusCode::BAD_REQUEST,
            "备份文件解压失败，不是有效的 gzip 备份"),
    };
    let tmp = dir.join(format!("upload-{}.tmpdb", now_epoch()));
    let tables = match validate_db_bytes(&data, &tmp) {
        Ok(t) => t,
        Err(e) => {
            let _ = std::fs::remove_file(&tmp);
            return err(StatusCode::BAD_REQUEST, &e);
        }
    };
    let _ = std::fs::remove_file(&tmp);
    let mut missing: Vec<&str> = ["users", "user_funds"].into_iter()
        .filter(|t| !tables.contains(*t)).collect();
    missing.sort();
    if !missing.is_empty() {
        return err(StatusCode::BAD_REQUEST, &format!(
            "备份文件缺少核心表（{}），不是有效的系统备份",
            missing.join("、")));
    }
    let now = now_epoch();
    let mut stamp = now;
    let (dest_name, dest) = loop {
        let name = stamp_name(stamp);
        let dest = dir.join(&name);
        if !dest.exists() { break (name, dest); }
        stamp += 1;
    };
    if std::fs::write(&dest, raw).is_err() {
        return err(StatusCode::INTERNAL_SERVER_ERROR, "备份写入失败");
    }
    let meta = json!({
        "created_at": crate::barometer::cn_iso(now),
        "app_version": crate::APP_VERSION, "kind": "upload",
        "size_bytes": raw.len(), "compressed": true});
    let _ = std::fs::write(sidecar(&dest), meta.to_string());
    prune_backups(&st);
    log_admin(&st, uid, "backup.upload", &dest_name, "");
    let mut backup = meta;
    backup["name"] = json!(dest_name);
    ok_json(json!({"ok": true, "backup": backup}))
}
fn download_response(path: &FsPath, name: &str, media: &str) -> Response {
    match std::fs::read(path) {
        Ok(bytes) => ([
            (header::CONTENT_TYPE, media.to_string()),
            (header::CONTENT_DISPOSITION,
             format!("attachment; filename=\"{name}\"")),
        ], bytes).into_response(),
        Err(_) => err(StatusCode::NOT_FOUND, "备份不存在"),
    }
}
pub async fn admin_backup_download(State(st): State<AppState>,
    headers: HeaderMap, ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(name): Path<String>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    if !backup_name_ok(&name) {
        return err(StatusCode::BAD_REQUEST, "备份文件名不合法");
    }
    let path = backup_dir(&st).join(&name);
    if !path.is_file() {
        return err(StatusCode::NOT_FOUND, "备份不存在");
    }
    download_response(&path, &name, "application/octet-stream")
}
pub async fn backup_download_latest(State(st): State<AppState>,
    headers: HeaderMap, ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Query(q): Query<HashMap<String, String>>) -> Response {
    if let Err(r) = require_admin(&st, &headers, Some(peer)) { return r; }
    let latest: i64 = q.get("latest").and_then(|v| v.parse().ok())
        .unwrap_or(1);
    if latest != 1 {
        return err(StatusCode::BAD_REQUEST,
                   "仅支持 latest=1（只下载最新备份）");
    }
    let gz: Vec<Value> = list_backups(&st).into_iter()
        .filter(|e| e["name"].as_str().map(|n| n.ends_with(".gz"))
            .unwrap_or(false)).collect();
    let Some(name) = gz.first()
        .and_then(|e| e["name"].as_str().map(|s| s.to_string())) else {
        return err(StatusCode::NOT_FOUND, "暂无备份");
    };
    if !backup_name_ok(&name) {
        return err(StatusCode::NOT_FOUND, "备份不存在");
    }
    let path = backup_dir(&st).join(&name);
    if !path.is_file() {
        return err(StatusCode::NOT_FOUND, "备份不存在");
    }
    download_response(&path, &name, "application/gzip")
}
pub async fn admin_backup_restore(State(st): State<AppState>,
    headers: HeaderMap, ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(name): Path<String>, body: Bytes) -> Response {
    blocking(move || admin_backup_restore_inner(st, headers, peer, name, body)).await
}
fn admin_backup_restore_inner(st: AppState,
    headers: HeaderMap, peer: SocketAddr,
    name: String, body: Bytes) -> Response {
    let uid = match require_admin(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    if let Err(r) = write_guard(&st) { return r; }
    let confirm = serde_json::from_slice::<Value>(&body).ok()
        .and_then(|v| v["confirm"].as_str().map(|s| s.to_string()))
        .unwrap_or_default();
    if confirm != "RESTORE" {
        return err(StatusCode::BAD_REQUEST, "恢复需输入 RESTORE 确认");
    }
    if !backup_name_ok(&name) {
        return err(StatusCode::BAD_REQUEST, "备份文件名不合法");
    }
    if !backup_dir(&st).join(&name).is_file() {
        return err(StatusCode::NOT_FOUND, "备份不存在");
    }
    match restore_backup(&st, &name, now_epoch()) {
        Ok(pre) => {
            st.est_cache.lock().unwrap().clear();
            st.series_cache.lock().unwrap().clear();
            let pre_name = pre["name"].as_str().unwrap_or("").to_string();
            log_admin(&st, uid, "backup.restore", &name,
                      &format!("pre-restore {pre_name}"));
            ok_json(json!({"ok": true, "restored": name,
                "pre_restore_backup": pre_name,
                "note": "已恢复；会话来自恢复后的数据库，如当前会话不在其中请重新登录"}))
        }
        Err(e) => err(StatusCode::BAD_REQUEST, &e),
    }
}

// ---------------- search ----------------
pub fn is_fund_entry(d: &Value) -> bool {
    match d.get("CATEGORY") {
        Some(c) if !c.is_null() => {
            let s = c.as_str().map(|s| s.to_string())
                .unwrap_or_else(|| c.to_string());
            s == "700" || s == "780"
        }
        _ => d.get("FundBaseInfo").map(|v| !v.is_null()).unwrap_or(false),
    }
}
fn fundcode_list(store: &Store, now: i64)
    -> Vec<(String, String, String, String)> {
    {
        let cache = store.bg.fundcode_cache.lock().unwrap();
        if !cache.1.is_empty() && now as f64 - cache.0 < 86400.0 {
            return cache.1.clone();
        }
    }
    let mut rows = Vec::new();
    if store.client.enabled() {
        if let Ok(resp) = store.client.get(
            "https://fund.eastmoney.com/js/fundcode_search.js",
            None, 30.0, &[], now as f64) {
            let text = resp.text();
            if let Some(start) = text.find("var r = ") {
                let rest = &text[start + 8..];
                if let Some(end) = rest.rfind("];") {
                    if let Ok(list) = serde_json::from_str::<Vec<Value>>(
                        &rest[..end + 1]) {
                        rows = list.iter().filter_map(|r| {
                            let a = r.as_array()?;
                            if a.len() <= 4 { return None; }
                            let code = a[0].as_str()?;
                            let name = a[2].as_str()?;
                            if code.is_empty() || name.is_empty() {
                                return None;
                            }
                            Some((code.to_string(),
                                a[1].as_str().unwrap_or("").to_string(),
                                name.to_string(),
                                a[4].as_str().unwrap_or("").to_string()))
                        }).collect();
                    }
                }
            }
        }
    }
    if !rows.is_empty() {
        *store.bg.fundcode_cache.lock().unwrap() =
            (now as f64, rows.clone());
        rows
    } else {
        store.bg.fundcode_cache.lock().unwrap().1.clone()
    }
}
pub fn match_fundcode(rows: &[(String, String, String, String)], q: &str)
    -> Vec<Value> {
    let qu = q.trim().to_uppercase();
    if qu.is_empty() { return Vec::new(); }
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for (code, _abbr, name, _full) in rows {
        if code.starts_with(&qu) && seen.insert(code.clone()) {
            out.push(json!({"code": code, "name": name}));
        }
        if out.len() >= 20 { return out; }
    }
    for (code, abbr, name, full) in rows {
        if seen.contains(code) { continue; }
        if name.contains(&qu) || abbr.contains(&qu) || full.contains(&qu) {
            out.push(json!({"code": code, "name": name}));
            seen.insert(code.clone());
        }
        if out.len() >= 20 { return out; }
    }
    out
}
pub async fn search(State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Query(q): Query<HashMap<String, String>>) -> Response {
    blocking(move || search_inner(st, headers, peer, q)).await
}
fn search_inner(st: AppState, headers: HeaderMap,
    peer: SocketAddr,
    q: HashMap<String, String>) -> Response {
    // Python: q: str required -> FastAPI 422 before handler/auth.
    // q="" present is valid and returns empty results.
    let Some(query) = q.get("q").cloned() else {
        return err422_query_missing("q");
    };
    if let Err(r) = current_user(&st, &headers, Some(peer)) { return r; }
    let query = query.trim();
    if query.is_empty() {
        return ok_json(json!({"results": []}));
    }
    let now = now_epoch();
    let url = format!("https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={}",
        url_encode(query));
    let primary = if st.store.client.enabled() {
        st.store.client.get(&url, None, 10.0, &[], now as f64)
            .ok().and_then(|r| r.json())
    } else { None };
    match primary {
        Some(data) => {
            let results: Vec<Value> = data["Datas"].as_array()
                .cloned().unwrap_or_default().iter()
                .filter(|d| d["CODE"].as_str()
                    .map(|s| !s.is_empty()).unwrap_or(false)
                    && is_fund_entry(d))
                .take(20)
                .map(|d| json!({"code": d["CODE"], "name": d["NAME"]}))
                .collect();
            ok_json(json!({"results": results}))
        }
        None => {
            let rows = fundcode_list(&st.store, now);
            ok_json(json!({"results": match_fundcode(&rows, query),
                           "fallback": true}))
        }
    }
}

// ---------------- OCR ----------------
pub fn looks_like_image(raw: &[u8]) -> bool {
    raw.starts_with(b"\x89PNG\r\n\x1a\n")
        || raw.starts_with(b"\xff\xd8\xff")
        || raw.starts_with(b"GIF87a") || raw.starts_with(b"GIF89a")
        || raw.starts_with(b"BM")
        || (raw.len() >= 12 && &raw[..4] == b"RIFF"
            && &raw[8..12] == b"WEBP")
}
fn dec_str(v: f64) -> String {
    // amounts have exactly 2 decimals in OCR text
    let s = format!("{v:.2}");
    s.trim_end_matches('0').trim_end_matches('.').to_string()
}
/// _ocr_amounts: [(signed, value)] with jammed/detached sign fixes.
pub fn ocr_amounts(line: &str) -> Vec<(bool, f64)> {
    // split "0.00-2,593.80" -> "0.00 -2,593.80"
    let chars: Vec<char> = line.chars().collect();
    let mut fixed = String::new();
    for (i, c) in chars.iter().enumerate() {
        if *c == '-' && i > 0 && chars[i - 1].is_ascii_digit() {
            // lookahead amount-like
            let rest: String = chars[i + 1..].iter().collect();
            if amount_prefix(&rest) {
                fixed.push(' ');
            }
        }
        fixed.push(*c);
    }
    // reattach detached sign "- 9,650.06"
    let mut line2 = String::new();
    let fc: Vec<char> = fixed.chars().collect();
    for (i, c) in fc.iter().enumerate() {
        if (*c == '+' || *c == '-') && i + 1 < fc.len()
            && fc[i + 1] == ' ' {
            let mut j = i + 1;
            while j < fc.len() && fc[j] == ' ' { j += 1; }
            if j < fc.len() && fc[j].is_ascii_digit() {
                line2.push(*c);
                continue;
            }
        }
        if *c == ' ' && i > 0 && (fc[i - 1] == '+' || fc[i - 1] == '-')
            && fc[..i].iter().filter(|x| **x != ' ').last()
                .map(|x| *x == '+' || *x == '-').unwrap_or(false) {
            // space right after a sign that we kept: check next digit
            let mut j = i;
            while j < fc.len() && fc[j] == ' ' { j += 1; }
            if j < fc.len() && fc[j].is_ascii_digit() {
                continue;
            }
        }
        line2.push(*c);
    }
    scan_amounts(&line2)
}
fn amount_prefix(s: &str) -> bool {
    // \d[\d,]*\.\d{2}(?![\d%])
    let b = s.as_bytes();
    if b.is_empty() || !b[0].is_ascii_digit() { return false; }
    let mut i = 0;
    while i < b.len() && (b[i].is_ascii_digit() || b[i] == b',') { i += 1; }
    if i >= b.len() || b[i] != b'.' { return false; }
    i + 2 < b.len() + 1 && i + 2 <= b.len()
        && b.get(i + 1).map(|c| c.is_ascii_digit()).unwrap_or(false)
        && b.get(i + 2).map(|c| c.is_ascii_digit()).unwrap_or(false)
        && !b.get(i + 3).map(|c| c.is_ascii_digit() || *c == b'%')
            .unwrap_or(false)
}
fn scan_amounts(line: &str) -> Vec<(bool, f64)> {
    let b = line.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < b.len() {
        let start_ok = i == 0
            || !(b[i - 1].is_ascii_digit() || b[i - 1] == b'.');
        if start_ok && (b[i].is_ascii_digit()
            || ((b[i] == b'+' || b[i] == b'-')
                && b.get(i + 1).map(|c| c.is_ascii_digit())
                    .unwrap_or(false))) {
            let signed = b[i] == b'+' || b[i] == b'-';
            let mut j = if signed { i + 1 } else { i };
            let int_start = j;
            while j < b.len() && (b[j].is_ascii_digit() || b[j] == b',') {
                j += 1;
            }
            if j > int_start && j < b.len() && b[j] == b'.'
                && b.get(j + 1).map(|c| c.is_ascii_digit()).unwrap_or(false)
                && b.get(j + 2).map(|c| c.is_ascii_digit()).unwrap_or(false)
                && !b.get(j + 3)
                    .map(|c| c.is_ascii_digit() || *c == b'%')
                    .unwrap_or(false) {
                let tok = &line[i..j + 3];
                if let Ok(v) = tok.replace(',', "").parse::<f64>() {
                    out.push((signed, v));
                }
                i = j + 3;
                continue;
            }
        }
        i += 1;
    }
    out
}
fn ocr_codes(line: &str) -> Vec<String> {
    let b = line.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i + 6 <= b.len() {
        if b[i..i + 6].iter().all(|c| c.is_ascii_digit())
            && (i == 0 || !b[i - 1].is_ascii_digit())
            && !b.get(i + 6).map(|c| c.is_ascii_digit()).unwrap_or(false) {
            out.push(line[i..i + 6].to_string());
            i += 6;
        } else {
            i += 1;
        }
    }
    out
}
const OCR_LABELS: &[&str] = &["持有金额", "持有收益", "持有市值",
    "累计收益", "当日收益", "基金代码", "市值", "份额", "净值",
    "日涨幅", "涨跌幅", "累计净值"];
pub fn ocr_name(line: &str) -> String {
    let mut s = line.to_string();
    for code in ocr_codes(line) {
        s = s.replace(&code, " ");
    }
    // strip amounts (rescan on the fixed line is close enough: use
    // raw tokens)
    for (_, _) in ocr_amounts(line) {}
    let mut cleaned = String::new();
    {
        // remove amount tokens by scanning
        let b = s.as_bytes();
        let mut i = 0;
        while i < b.len() {
            let start_ok = i == 0
                || !(b[i - 1].is_ascii_digit() || b[i - 1] == b'.');
            if start_ok && (b[i].is_ascii_digit()
                || ((b[i] == b'+' || b[i] == b'-')
                    && b.get(i + 1).map(|c| c.is_ascii_digit())
                        .unwrap_or(false))) {
                let signed = b[i] == b'+' || b[i] == b'-';
                let mut j = if signed { i + 1 } else { i };
                while j < b.len() && (b[j].is_ascii_digit() || b[j] == b',') {
                    j += 1;
                }
                if j < b.len() && b[j] == b'.'
                    && b.get(j + 1).map(|c| c.is_ascii_digit())
                        .unwrap_or(false)
                    && b.get(j + 2).map(|c| c.is_ascii_digit())
                        .unwrap_or(false)
                    && !b.get(j + 3)
                        .map(|c| c.is_ascii_digit() || *c == b'%')
                        .unwrap_or(false) {
                    cleaned.push(' ');
                    i = j + 3;
                    continue;
                }
            }
            // push one UTF-8 char
            let ch_len = utf8_len(b[i]);
            cleaned.push_str(&s[i..(i + ch_len).min(s.len())]);
            i += ch_len;
        }
    }
    s = cleaned;
    for lab in OCR_LABELS {
        s = s.replace(lab, " ");
    }
    for c in [':', '：', '·', '•', '-', '–', '—', '|', '/', '\\'] {
        s = s.replace(c, " ");
    }
    s.split_whitespace()
        .filter(|w| !is_numeric_token(w))
        .collect::<Vec<_>>().join(" ")
}
fn utf8_len(b: u8) -> usize {
    if b < 0x80 { 1 } else if b >> 5 == 0b110 { 2 }
    else if b >> 4 == 0b1110 { 3 } else { 4 }
}
fn is_numeric_token(w: &str) -> bool {
    // [+-]?[\d,]*\.?\d+%?
    let w = w.strip_suffix('%').unwrap_or(w);
    let w = w.strip_prefix(['+', '-']).unwrap_or(w);
    !w.is_empty() && w.chars().all(|c| c.is_ascii_digit()
        || c == ',' || c == '.')
        && w.chars().last().map(|c| c.is_ascii_digit()).unwrap_or(false)
        && w.matches('.').count() <= 1
}
fn cjk_count(s: &str) -> usize {
    s.chars().filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c)).count()
}
pub fn ocr_name_line(line: &str) -> String {
    let mut name = ocr_name(&line.replace("清仓", " "));
    if name.is_empty() { return String::new(); }
    let truncated = name.ends_with('…') || name.ends_with("...");
    if truncated {
        while name.ends_with('…') || name.ends_with("...") {
            if name.ends_with('…') { name.pop(); }
            else { name.truncate(name.len() - 3); }
        }
    }
    let cjk = cjk_count(&name);
    if name.chars().last().map(|c| c.is_ascii_alphabetic())
        .unwrap_or(false) {
        return if cjk >= 3 { name } else { String::new() };
    }
    if (name.ends_with('）') || name.ends_with(')'))
        && cjk >= 6 && !name.chars().any(|c| c.is_ascii_digit()) {
        return name;
    }
    if cjk >= 8 && name.chars().all(|c|
        ('\u{4e00}'..='\u{9fff}').contains(&c)) {
        return name;
    }
    if truncated && cjk >= 6 && name.chars().all(|c|
        ('\u{4e00}'..='\u{9fff}').contains(&c)) {
        return name;
    }
    String::new()
}
const OCR_TAIL: &[&str] = &["纳斯达克", "上证指数", "深证成指",
    "恒生指数", "道琼斯", "标普500", "批量加减仓", "新增持有",
    "管理组合", "添加资产"];
/// (funds, ignored, named)
pub fn parse_ocr_holdings(text: &str)
    -> (Vec<Value>, i64, Vec<Value>) {
    let normalized: String = text.chars().map(|c| match c {
        '，' => ',', '．' => '.', '＋' => '+', '－' => '-', _ => c,
    }).collect();
    let lines: Vec<&str> = normalized.lines().collect();
    let mut anchors: Vec<(usize, bool, String)> = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let codes = ocr_codes(line);
        if !codes.is_empty() {
            for code in codes {
                anchors.push((i, true, code));
            }
        } else {
            let name = ocr_name_line(line);
            if !name.is_empty() {
                anchors.push((i, false, name));
            }
        }
    }
    let (mut funds, mut named) = (Vec::new(), Vec::new());
    let (mut seen, mut seen_names) = (HashSet::new(), HashSet::new());
    let mut ignored = 0i64;
    for (pos, (li, is_code, key)) in anchors.iter().enumerate() {
        if *is_code && seen.contains(key) {
            ignored += 1;
            continue;
        }
        if !*is_code && seen_names.contains(key) {
            ignored += 1;
            continue;
        }
        let mut end = anchors.get(pos + 1).map(|a| a.0)
            .unwrap_or(lines.len());
        if end <= *li { end = li + 1; }
        let mut amounts = Vec::new();
        for (j, ln) in lines[*li..end].iter().enumerate() {
            if j > 0 && OCR_TAIL.iter().any(|m| ln.contains(m)) {
                break;
            }
            amounts.extend(ocr_amounts(ln));
        }
        if amounts.is_empty() && *li > 0
            && ocr_codes(lines[li - 1]).is_empty() {
            amounts.extend(ocr_amounts(lines[li - 1]));
        }
        let unsigned: Vec<f64> = amounts.iter()
            .filter(|(s, _)| !s).map(|(_, v)| *v).collect();
        let max_unsigned = unsigned.iter().copied()
            .fold(f64::MIN, f64::max);
        if unsigned.is_empty() || max_unsigned == 0.0 {
            ignored += 1;
            continue;
        }
        let signed: Vec<f64> = amounts.iter()
            .filter(|(s, _)| *s).map(|(_, v)| *v).collect();
        let profit = if signed.len() >= 2 {
            dec_str(signed[1])
        } else if signed.len() == 1 {
            dec_str(signed[0])
        } else { "0".to_string() };
        if *is_code {
            seen.insert(key.clone());
            funds.push(json!({"fund_code": key,
                "name": ocr_name(lines[*li]),
                "amount": dec_str(max_unsigned), "profit": profit}));
        } else {
            seen_names.insert(key.clone());
            named.push(json!({"name": key,
                "amount": dec_str(max_unsigned), "profit": profit}));
        }
    }
    (funds, ignored, named)
}
/// NFKC common-case expansion (not the full Unicode table):
/// full-width ASCII/brackets, ideographic space, half-width kana,
/// circled/parenthesised digits+letters, roman numerals,
/// super/subscripts, vulgar fractions, ligatures, squared units
/// and enclosed CJK (table generated from Python unicodedata),
/// plus singletons OCR fund names actually hit. Remaining gap:
/// rare compatibility ideographs / combining sequences.
fn nfkc_basic(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '\u{3000}' => out.push(' '),
            '（' => out.push('('),
            '）' => out.push(')'),
            c if ('\u{ff01}'..='\u{ff5e}').contains(&c) =>
                out.push(char::from_u32(c as u32 - 0xfee0)
                    .unwrap_or(c)),
            // half-width kana FF61..FF9F
            c if ('\u{ff61}'..='\u{ff9f}').contains(&c) => {
                const KANA: &str = "。「」、・ヲァィゥェォャュョッーアイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワン\u{3099}\u{309a}";
                let idx = (c as u32 - 0xff61) as usize;
                out.push(KANA.chars().nth(idx).unwrap_or(c));
            }
            // circled digits ①..⑳ -> 1..20
            c if ('\u{2460}'..='\u{2473}').contains(&c) =>
                out.push_str(&(c as u32 - 0x2460 + 1).to_string()),
            // digit+period ⒈..⒛ -> 1. .. 20.
            c if ('\u{2488}'..='\u{249b}').contains(&c) => {
                out.push_str(&(c as u32 - 0x2488 + 1).to_string());
                out.push('.');
            }
            // parenthesised letters ⒜..⒵
            c if ('\u{249c}'..='\u{24b5}').contains(&c) => {
                out.push('(');
                out.push(char::from_u32(c as u32 - 0x249c
                    + 'a' as u32).unwrap_or(c));
                out.push(')');
            }
            // circled letters Ⓐ..Ⓩ ⓐ..ⓩ
            c if ('\u{24b6}'..='\u{24cf}').contains(&c) =>
                out.push(char::from_u32(c as u32 - 0x24b6
                    + 'A' as u32).unwrap_or(c)),
            c if ('\u{24d0}'..='\u{24e9}').contains(&c) =>
                out.push(char::from_u32(c as u32 - 0x24d0
                    + 'a' as u32).unwrap_or(c)),
            '⓪' => out.push('0'),
            // roman numerals
            c if ('\u{2160}'..='\u{216b}').contains(&c) =>
                out.push_str(["I","II","III","IV","V","VI","VII",
                    "VIII","IX","X","XI","XII"]
                    [(c as u32 - 0x2160) as usize]),
            c if ('\u{2170}'..='\u{217b}').contains(&c) =>
                out.push_str(["i","ii","iii","iv","v","vi","vii",
                    "viii","ix","x","xi","xii"]
                    [(c as u32 - 0x2170) as usize]),
            // superscripts / subscripts
            '⁰' => out.push('0'), '¹' => out.push('1'),
            '²' => out.push('2'), '³' => out.push('3'),
            c if ('\u{2074}'..='\u{2079}').contains(&c) =>
                out.push(char::from_u32(c as u32 - 0x2074
                    + '4' as u32).unwrap_or(c)),
            c if ('\u{2080}'..='\u{2089}').contains(&c) =>
                out.push(char::from_u32(c as u32 - 0x2080
                    + '0' as u32).unwrap_or(c)),
            'ª' => out.push('a'), 'º' => out.push('o'),
            'µ' => out.push('μ'), 'ſ' => out.push('s'),
            'K' => out.push('K'), 'Å' => out.push_str("Å"),
            'Ω' => out.push('Ω'),
            '℃' => out.push_str("°C"), '℉' => out.push_str("°F"),
            '№' => out.push_str("No"), '™' => out.push_str("TM"),
            '℮' => out.push('e'), 'ℯ' => out.push('e'),
            'ﬀ' => out.push_str("ff"), 'ﬁ' => out.push_str("fi"),
            'ﬂ' => out.push_str("fl"), 'ﬃ' => out.push_str("ffi"),
            'ﬄ' => out.push_str("ffl"), 'ﬅ' => out.push_str("st"),
            'ﬆ' => out.push_str("st"),
            // vulgar fractions (fraction slash U+2044 like Python)
            '¼' => out.push_str("1\u{2044}4"),
            '½' => out.push_str("1\u{2044}2"),
            '¾' => out.push_str("3\u{2044}4"),
            '⅓' => out.push_str("1\u{2044}3"),
            '⅔' => out.push_str("2\u{2044}3"),
            '⅕' => out.push_str("1\u{2044}5"),
            '⅖' => out.push_str("2\u{2044}5"),
            '⅗' => out.push_str("3\u{2044}5"),
            '⅘' => out.push_str("4\u{2044}5"),
            '⅙' => out.push_str("1\u{2044}6"),
            '⅚' => out.push_str("5\u{2044}6"),
            '⅛' => out.push_str("1\u{2044}8"),
            '⅜' => out.push_str("3\u{2044}8"),
            '⅝' => out.push_str("5\u{2044}8"),
            '⅞' => out.push_str("7\u{2044}8"),
            '⅐' => out.push_str("1\u{2044}7"),
            '⅑' => out.push_str("1\u{2044}9"),
            '⅒' => out.push_str("1\u{2044}10"),
            '↉' => out.push_str("0\u{2044}3"),
            c => match nfkc_enclosed(c) {
                Some(v) => out.push_str(v),
                None => out.push(c),
            },
        }
    }
    out
}
fn nfkc_enclosed(c: char) -> Option<&'static str> {
    Some(match c {
        '\u{3200}' => "(ᄀ)",
        '\u{3201}' => "(ᄂ)",
        '\u{3202}' => "(ᄃ)",
        '\u{3203}' => "(ᄅ)",
        '\u{3204}' => "(ᄆ)",
        '\u{3205}' => "(ᄇ)",
        '\u{3206}' => "(ᄉ)",
        '\u{3207}' => "(ᄋ)",
        '\u{3208}' => "(ᄌ)",
        '\u{3209}' => "(ᄎ)",
        '\u{320a}' => "(ᄏ)",
        '\u{320b}' => "(ᄐ)",
        '\u{320c}' => "(ᄑ)",
        '\u{320d}' => "(ᄒ)",
        '\u{320e}' => "(가)",
        '\u{320f}' => "(나)",
        '\u{3210}' => "(다)",
        '\u{3211}' => "(라)",
        '\u{3212}' => "(마)",
        '\u{3213}' => "(바)",
        '\u{3214}' => "(사)",
        '\u{3215}' => "(아)",
        '\u{3216}' => "(자)",
        '\u{3217}' => "(차)",
        '\u{3218}' => "(카)",
        '\u{3219}' => "(타)",
        '\u{321a}' => "(파)",
        '\u{321b}' => "(하)",
        '\u{321c}' => "(주)",
        '\u{321d}' => "(오전)",
        '\u{321e}' => "(오후)",
        '\u{3220}' => "(一)",
        '\u{3221}' => "(二)",
        '\u{3222}' => "(三)",
        '\u{3223}' => "(四)",
        '\u{3224}' => "(五)",
        '\u{3225}' => "(六)",
        '\u{3226}' => "(七)",
        '\u{3227}' => "(八)",
        '\u{3228}' => "(九)",
        '\u{3229}' => "(十)",
        '\u{322a}' => "(月)",
        '\u{322b}' => "(火)",
        '\u{322c}' => "(水)",
        '\u{322d}' => "(木)",
        '\u{322e}' => "(金)",
        '\u{322f}' => "(土)",
        '\u{3230}' => "(日)",
        '\u{3231}' => "(株)",
        '\u{3232}' => "(有)",
        '\u{3233}' => "(社)",
        '\u{3234}' => "(名)",
        '\u{3235}' => "(特)",
        '\u{3236}' => "(財)",
        '\u{3237}' => "(祝)",
        '\u{3238}' => "(労)",
        '\u{3239}' => "(代)",
        '\u{323a}' => "(呼)",
        '\u{323b}' => "(学)",
        '\u{323c}' => "(監)",
        '\u{323d}' => "(企)",
        '\u{323e}' => "(資)",
        '\u{323f}' => "(協)",
        '\u{3240}' => "(祭)",
        '\u{3241}' => "(休)",
        '\u{3242}' => "(自)",
        '\u{3243}' => "(至)",
        '\u{3244}' => "問",
        '\u{3245}' => "幼",
        '\u{3246}' => "文",
        '\u{3247}' => "箏",
        '\u{3250}' => "PTE",
        '\u{3251}' => "21",
        '\u{3252}' => "22",
        '\u{3253}' => "23",
        '\u{3254}' => "24",
        '\u{3255}' => "25",
        '\u{3256}' => "26",
        '\u{3257}' => "27",
        '\u{3258}' => "28",
        '\u{3259}' => "29",
        '\u{325a}' => "30",
        '\u{325b}' => "31",
        '\u{325c}' => "32",
        '\u{325d}' => "33",
        '\u{325e}' => "34",
        '\u{325f}' => "35",
        '\u{3260}' => "ᄀ",
        '\u{3261}' => "ᄂ",
        '\u{3262}' => "ᄃ",
        '\u{3263}' => "ᄅ",
        '\u{3264}' => "ᄆ",
        '\u{3265}' => "ᄇ",
        '\u{3266}' => "ᄉ",
        '\u{3267}' => "ᄋ",
        '\u{3268}' => "ᄌ",
        '\u{3269}' => "ᄎ",
        '\u{326a}' => "ᄏ",
        '\u{326b}' => "ᄐ",
        '\u{326c}' => "ᄑ",
        '\u{326d}' => "ᄒ",
        '\u{326e}' => "가",
        '\u{326f}' => "나",
        '\u{3270}' => "다",
        '\u{3271}' => "라",
        '\u{3272}' => "마",
        '\u{3273}' => "바",
        '\u{3274}' => "사",
        '\u{3275}' => "아",
        '\u{3276}' => "자",
        '\u{3277}' => "차",
        '\u{3278}' => "카",
        '\u{3279}' => "타",
        '\u{327a}' => "파",
        '\u{327b}' => "하",
        '\u{327c}' => "참고",
        '\u{327d}' => "주의",
        '\u{327e}' => "우",
        '\u{3280}' => "一",
        '\u{3281}' => "二",
        '\u{3282}' => "三",
        '\u{3283}' => "四",
        '\u{3284}' => "五",
        '\u{3285}' => "六",
        '\u{3286}' => "七",
        '\u{3287}' => "八",
        '\u{3288}' => "九",
        '\u{3289}' => "十",
        '\u{328a}' => "月",
        '\u{328b}' => "火",
        '\u{328c}' => "水",
        '\u{328d}' => "木",
        '\u{328e}' => "金",
        '\u{328f}' => "土",
        '\u{3290}' => "日",
        '\u{3291}' => "株",
        '\u{3292}' => "有",
        '\u{3293}' => "社",
        '\u{3294}' => "名",
        '\u{3295}' => "特",
        '\u{3296}' => "財",
        '\u{3297}' => "祝",
        '\u{3298}' => "労",
        '\u{3299}' => "秘",
        '\u{329a}' => "男",
        '\u{329b}' => "女",
        '\u{329c}' => "適",
        '\u{329d}' => "優",
        '\u{329e}' => "印",
        '\u{329f}' => "注",
        '\u{32a0}' => "項",
        '\u{32a1}' => "休",
        '\u{32a2}' => "写",
        '\u{32a3}' => "正",
        '\u{32a4}' => "上",
        '\u{32a5}' => "中",
        '\u{32a6}' => "下",
        '\u{32a7}' => "左",
        '\u{32a8}' => "右",
        '\u{32a9}' => "医",
        '\u{32aa}' => "宗",
        '\u{32ab}' => "学",
        '\u{32ac}' => "監",
        '\u{32ad}' => "企",
        '\u{32ae}' => "資",
        '\u{32af}' => "協",
        '\u{32b0}' => "夜",
        '\u{32b1}' => "36",
        '\u{32b2}' => "37",
        '\u{32b3}' => "38",
        '\u{32b4}' => "39",
        '\u{32b5}' => "40",
        '\u{32b6}' => "41",
        '\u{32b7}' => "42",
        '\u{32b8}' => "43",
        '\u{32b9}' => "44",
        '\u{32ba}' => "45",
        '\u{32bb}' => "46",
        '\u{32bc}' => "47",
        '\u{32bd}' => "48",
        '\u{32be}' => "49",
        '\u{32bf}' => "50",
        '\u{32c0}' => "1月",
        '\u{32c1}' => "2月",
        '\u{32c2}' => "3月",
        '\u{32c3}' => "4月",
        '\u{32c4}' => "5月",
        '\u{32c5}' => "6月",
        '\u{32c6}' => "7月",
        '\u{32c7}' => "8月",
        '\u{32c8}' => "9月",
        '\u{32c9}' => "10月",
        '\u{32ca}' => "11月",
        '\u{32cb}' => "12月",
        '\u{32cc}' => "Hg",
        '\u{32cd}' => "erg",
        '\u{32ce}' => "eV",
        '\u{32cf}' => "LTD",
        '\u{32d0}' => "ア",
        '\u{32d1}' => "イ",
        '\u{32d2}' => "ウ",
        '\u{32d3}' => "エ",
        '\u{32d4}' => "オ",
        '\u{32d5}' => "カ",
        '\u{32d6}' => "キ",
        '\u{32d7}' => "ク",
        '\u{32d8}' => "ケ",
        '\u{32d9}' => "コ",
        '\u{32da}' => "サ",
        '\u{32db}' => "シ",
        '\u{32dc}' => "ス",
        '\u{32dd}' => "セ",
        '\u{32de}' => "ソ",
        '\u{32df}' => "タ",
        '\u{32e0}' => "チ",
        '\u{32e1}' => "ツ",
        '\u{32e2}' => "テ",
        '\u{32e3}' => "ト",
        '\u{32e4}' => "ナ",
        '\u{32e5}' => "ニ",
        '\u{32e6}' => "ヌ",
        '\u{32e7}' => "ネ",
        '\u{32e8}' => "ノ",
        '\u{32e9}' => "ハ",
        '\u{32ea}' => "ヒ",
        '\u{32eb}' => "フ",
        '\u{32ec}' => "ヘ",
        '\u{32ed}' => "ホ",
        '\u{32ee}' => "マ",
        '\u{32ef}' => "ミ",
        '\u{32f0}' => "ム",
        '\u{32f1}' => "メ",
        '\u{32f2}' => "モ",
        '\u{32f3}' => "ヤ",
        '\u{32f4}' => "ユ",
        '\u{32f5}' => "ヨ",
        '\u{32f6}' => "ラ",
        '\u{32f7}' => "リ",
        '\u{32f8}' => "ル",
        '\u{32f9}' => "レ",
        '\u{32fa}' => "ロ",
        '\u{32fb}' => "ワ",
        '\u{32fc}' => "ヰ",
        '\u{32fd}' => "ヱ",
        '\u{32fe}' => "ヲ",
        '\u{32ff}' => "令和",
        '\u{3300}' => "アパート",
        '\u{3301}' => "アルファ",
        '\u{3302}' => "アンペア",
        '\u{3303}' => "アール",
        '\u{3304}' => "イニング",
        '\u{3305}' => "インチ",
        '\u{3306}' => "ウォン",
        '\u{3307}' => "エスクード",
        '\u{3308}' => "エーカー",
        '\u{3309}' => "オンス",
        '\u{330a}' => "オーム",
        '\u{330b}' => "カイリ",
        '\u{330c}' => "カラット",
        '\u{330d}' => "カロリー",
        '\u{330e}' => "ガロン",
        '\u{330f}' => "ガンマ",
        '\u{3310}' => "ギガ",
        '\u{3311}' => "ギニー",
        '\u{3312}' => "キュリー",
        '\u{3313}' => "ギルダー",
        '\u{3314}' => "キロ",
        '\u{3315}' => "キログラム",
        '\u{3316}' => "キロメートル",
        '\u{3317}' => "キロワット",
        '\u{3318}' => "グラム",
        '\u{3319}' => "グラムトン",
        '\u{331a}' => "クルゼイロ",
        '\u{331b}' => "クローネ",
        '\u{331c}' => "ケース",
        '\u{331d}' => "コルナ",
        '\u{331e}' => "コーポ",
        '\u{331f}' => "サイクル",
        '\u{3320}' => "サンチーム",
        '\u{3321}' => "シリング",
        '\u{3322}' => "センチ",
        '\u{3323}' => "セント",
        '\u{3324}' => "ダース",
        '\u{3325}' => "デシ",
        '\u{3326}' => "ドル",
        '\u{3327}' => "トン",
        '\u{3328}' => "ナノ",
        '\u{3329}' => "ノット",
        '\u{332a}' => "ハイツ",
        '\u{332b}' => "パーセント",
        '\u{332c}' => "パーツ",
        '\u{332d}' => "バーレル",
        '\u{332e}' => "ピアストル",
        '\u{332f}' => "ピクル",
        '\u{3330}' => "ピコ",
        '\u{3331}' => "ビル",
        '\u{3332}' => "ファラッド",
        '\u{3333}' => "フィート",
        '\u{3334}' => "ブッシェル",
        '\u{3335}' => "フラン",
        '\u{3336}' => "ヘクタール",
        '\u{3337}' => "ペソ",
        '\u{3338}' => "ペニヒ",
        '\u{3339}' => "ヘルツ",
        '\u{333a}' => "ペンス",
        '\u{333b}' => "ページ",
        '\u{333c}' => "ベータ",
        '\u{333d}' => "ポイント",
        '\u{333e}' => "ボルト",
        '\u{333f}' => "ホン",
        '\u{3340}' => "ポンド",
        '\u{3341}' => "ホール",
        '\u{3342}' => "ホーン",
        '\u{3343}' => "マイクロ",
        '\u{3344}' => "マイル",
        '\u{3345}' => "マッハ",
        '\u{3346}' => "マルク",
        '\u{3347}' => "マンション",
        '\u{3348}' => "ミクロン",
        '\u{3349}' => "ミリ",
        '\u{334a}' => "ミリバール",
        '\u{334b}' => "メガ",
        '\u{334c}' => "メガトン",
        '\u{334d}' => "メートル",
        '\u{334e}' => "ヤード",
        '\u{334f}' => "ヤール",
        '\u{3350}' => "ユアン",
        '\u{3351}' => "リットル",
        '\u{3352}' => "リラ",
        '\u{3353}' => "ルピー",
        '\u{3354}' => "ルーブル",
        '\u{3355}' => "レム",
        '\u{3356}' => "レントゲン",
        '\u{3357}' => "ワット",
        '\u{3358}' => "0点",
        '\u{3359}' => "1点",
        '\u{335a}' => "2点",
        '\u{335b}' => "3点",
        '\u{335c}' => "4点",
        '\u{335d}' => "5点",
        '\u{335e}' => "6点",
        '\u{335f}' => "7点",
        '\u{3360}' => "8点",
        '\u{3361}' => "9点",
        '\u{3362}' => "10点",
        '\u{3363}' => "11点",
        '\u{3364}' => "12点",
        '\u{3365}' => "13点",
        '\u{3366}' => "14点",
        '\u{3367}' => "15点",
        '\u{3368}' => "16点",
        '\u{3369}' => "17点",
        '\u{336a}' => "18点",
        '\u{336b}' => "19点",
        '\u{336c}' => "20点",
        '\u{336d}' => "21点",
        '\u{336e}' => "22点",
        '\u{336f}' => "23点",
        '\u{3370}' => "24点",
        '\u{3371}' => "hPa",
        '\u{3372}' => "da",
        '\u{3373}' => "AU",
        '\u{3374}' => "bar",
        '\u{3375}' => "oV",
        '\u{3376}' => "pc",
        '\u{3377}' => "dm",
        '\u{3378}' => "dm2",
        '\u{3379}' => "dm3",
        '\u{337a}' => "IU",
        '\u{337b}' => "平成",
        '\u{337c}' => "昭和",
        '\u{337d}' => "大正",
        '\u{337e}' => "明治",
        '\u{337f}' => "株式会社",
        '\u{3380}' => "pA",
        '\u{3381}' => "nA",
        '\u{3382}' => "μA",
        '\u{3383}' => "mA",
        '\u{3384}' => "kA",
        '\u{3385}' => "KB",
        '\u{3386}' => "MB",
        '\u{3387}' => "GB",
        '\u{3388}' => "cal",
        '\u{3389}' => "kcal",
        '\u{338a}' => "pF",
        '\u{338b}' => "nF",
        '\u{338c}' => "μF",
        '\u{338d}' => "μg",
        '\u{338e}' => "mg",
        '\u{338f}' => "kg",
        '\u{3390}' => "Hz",
        '\u{3391}' => "kHz",
        '\u{3392}' => "MHz",
        '\u{3393}' => "GHz",
        '\u{3394}' => "THz",
        '\u{3395}' => "μl",
        '\u{3396}' => "ml",
        '\u{3397}' => "dl",
        '\u{3398}' => "kl",
        '\u{3399}' => "fm",
        '\u{339a}' => "nm",
        '\u{339b}' => "μm",
        '\u{339c}' => "mm",
        '\u{339d}' => "cm",
        '\u{339e}' => "km",
        '\u{339f}' => "mm2",
        '\u{33a0}' => "cm2",
        '\u{33a1}' => "m2",
        '\u{33a2}' => "km2",
        '\u{33a3}' => "mm3",
        '\u{33a4}' => "cm3",
        '\u{33a5}' => "m3",
        '\u{33a6}' => "km3",
        '\u{33a7}' => "m∕s",
        '\u{33a8}' => "m∕s2",
        '\u{33a9}' => "Pa",
        '\u{33aa}' => "kPa",
        '\u{33ab}' => "MPa",
        '\u{33ac}' => "GPa",
        '\u{33ad}' => "rad",
        '\u{33ae}' => "rad∕s",
        '\u{33af}' => "rad∕s2",
        '\u{33b0}' => "ps",
        '\u{33b1}' => "ns",
        '\u{33b2}' => "μs",
        '\u{33b3}' => "ms",
        '\u{33b4}' => "pV",
        '\u{33b5}' => "nV",
        '\u{33b6}' => "μV",
        '\u{33b7}' => "mV",
        '\u{33b8}' => "kV",
        '\u{33b9}' => "MV",
        '\u{33ba}' => "pW",
        '\u{33bb}' => "nW",
        '\u{33bc}' => "μW",
        '\u{33bd}' => "mW",
        '\u{33be}' => "kW",
        '\u{33bf}' => "MW",
        '\u{33c0}' => "kΩ",
        '\u{33c1}' => "MΩ",
        '\u{33c2}' => "a.m.",
        '\u{33c3}' => "Bq",
        '\u{33c4}' => "cc",
        '\u{33c5}' => "cd",
        '\u{33c6}' => "C∕kg",
        '\u{33c7}' => "Co.",
        '\u{33c8}' => "dB",
        '\u{33c9}' => "Gy",
        '\u{33ca}' => "ha",
        '\u{33cb}' => "HP",
        '\u{33cc}' => "in",
        '\u{33cd}' => "KK",
        '\u{33ce}' => "KM",
        '\u{33cf}' => "kt",
        '\u{33d0}' => "lm",
        '\u{33d1}' => "ln",
        '\u{33d2}' => "log",
        '\u{33d3}' => "lx",
        '\u{33d4}' => "mb",
        '\u{33d5}' => "mil",
        '\u{33d6}' => "mol",
        '\u{33d7}' => "PH",
        '\u{33d8}' => "p.m.",
        '\u{33d9}' => "PPM",
        '\u{33da}' => "PR",
        '\u{33db}' => "sr",
        '\u{33dc}' => "Sv",
        '\u{33dd}' => "Wb",
        '\u{33de}' => "V∕m",
        '\u{33df}' => "A∕m",
        '\u{33e0}' => "1日",
        '\u{33e1}' => "2日",
        '\u{33e2}' => "3日",
        '\u{33e3}' => "4日",
        '\u{33e4}' => "5日",
        '\u{33e5}' => "6日",
        '\u{33e6}' => "7日",
        '\u{33e7}' => "8日",
        '\u{33e8}' => "9日",
        '\u{33e9}' => "10日",
        '\u{33ea}' => "11日",
        '\u{33eb}' => "12日",
        '\u{33ec}' => "13日",
        '\u{33ed}' => "14日",
        '\u{33ee}' => "15日",
        '\u{33ef}' => "16日",
        '\u{33f0}' => "17日",
        '\u{33f1}' => "18日",
        '\u{33f2}' => "19日",
        '\u{33f3}' => "20日",
        '\u{33f4}' => "21日",
        '\u{33f5}' => "22日",
        '\u{33f6}' => "23日",
        '\u{33f7}' => "24日",
        '\u{33f8}' => "25日",
        '\u{33f9}' => "26日",
        '\u{33fa}' => "27日",
        '\u{33fb}' => "28日",
        '\u{33fc}' => "29日",
        '\u{33fd}' => "30日",
        '\u{33fe}' => "31日",
        '\u{33ff}' => "gal",
        _ => return None,
    })
}
pub fn ocr_norm_name(name: &str, loose: bool) -> String {
    let mut s: String = nfkc_basic(name).chars()
        .filter(|c| !c.is_whitespace()).collect();
    s = s.replace("QDIl", "QDII");
    if s.ends_with("累计") {
        s.truncate(s.len() - "累计".len());
    }
    if loose {
        for tok in ["美元现汇", "美元现钞", "人民币", "美元",
                    "灵活配置", "(QDII)"] {
            s = s.replace(tok, "");
        }
    }
    s
}
const OCR_TAIL_TOKENS: &[&str] = &["美元现汇", "美元现钞", "人民币",
    "美元", "港币", "灵活配置", "灵活", "混合型", "股票型", "债券型",
    "指数型", "货币", "混合", "股票", "债券", "指数", "(QDII)",
    "QDII", "累计"];
fn ocr_tail_explainable(tail: &str) -> bool {
    let mut s = tail;
    let mut sorted: Vec<&&str> = OCR_TAIL_TOKENS.iter().collect();
    sorted.sort_by_key(|t| std::cmp::Reverse(t.chars().count()));
    while !s.is_empty() {
        let mut matched = false;
        for tok in &sorted {
            if let Some(rest) = s.strip_prefix(**tok) {
                s = rest;
                matched = true;
                break;
            }
        }
        if matched { continue; }
        if s.chars().count() == 1
            && "ABCDEFGHIT".contains(s) {
            return true;
        }
        if OCR_TAIL_TOKENS.iter().any(|t| t.starts_with(s)) {
            return true;
        }
        return false;
    }
    true
}
pub fn ocr_prefix_match(ocr_name: &str, official: &str) -> bool {
    let want = ocr_norm_name(ocr_name, false);
    let got = ocr_norm_name(official, false);
    if want.chars().count() < 6 { return false; }
    if got.starts_with(&want) { return true; }
    let mut n = 0usize; // byte offset of LCP
    for (a, b) in want.chars().zip(got.chars()) {
        if a != b { break; }
        n += a.len_utf8();
    }
    if cjk_count(&want[..n]) < 6 { return false; }
    ocr_tail_explainable(&want[n..]) && ocr_tail_explainable(&got[n..])
}
fn ocr_lookup_code(store: &Store, name: &str,
                   prefer: &HashSet<String>, now: i64) -> Option<String> {
    if !store.client.enabled() { return None; }
    let url = format!("https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={}",
        url_encode(name));
    let data = store.client.get(&url, None, 10.0, &[], now as f64)
        .ok()?.json()?;
    let cands: Vec<Value> = data["Datas"].as_array()
        .cloned().unwrap_or_default().into_iter()
        .filter(|d| d["CODE"].as_str().map(|s| !s.is_empty())
            .unwrap_or(false) && is_fund_entry(d)).collect();
    let want = ocr_norm_name(name, false);
    for d in &cands {
        if ocr_norm_name(d["NAME"].as_str().unwrap_or(""), false) == want {
            return d["CODE"].as_str().map(|s| s.to_string());
        }
    }
    let want_loose = ocr_norm_name(name, true);
    let loose: Vec<&Value> = cands.iter()
        .filter(|d| ocr_norm_name(d["NAME"].as_str().unwrap_or(""), true)
            == want_loose).collect();
    if !loose.is_empty() {
        for d in &loose {
            if d["NAME"].as_str().unwrap_or("").contains("人民币") {
                return d["CODE"].as_str().map(|s| s.to_string());
            }
        }
        return loose[0]["CODE"].as_str().map(|s| s.to_string());
    }
    let prefix: Vec<&Value> = cands.iter()
        .filter(|d| ocr_prefix_match(name,
            d["NAME"].as_str().unwrap_or(""))).collect();
    if prefix.is_empty() { return None; }
    if prefix.len() == 1 {
        return prefix[0]["CODE"].as_str().map(|s| s.to_string());
    }
    let held: Vec<&&Value> = prefix.iter()
        .filter(|d| d["CODE"].as_str()
            .map(|c| prefer.contains(c)).unwrap_or(false)).collect();
    if held.len() == 1 {
        return held[0]["CODE"].as_str().map(|s| s.to_string());
    }
    let loose_names: HashSet<String> = prefix.iter()
        .map(|d| ocr_norm_name(d["NAME"].as_str().unwrap_or(""), true))
        .collect();
    if loose_names.len() == 1 {
        for d in &prefix {
            if d["NAME"].as_str().unwrap_or("").contains("人民币") {
                return d["CODE"].as_str().map(|s| s.to_string());
            }
        }
        return prefix[0]["CODE"].as_str().map(|s| s.to_string());
    }
    None
}
fn ocrspace_text(st: &AppState, raw: &[u8], filename: &str,
                 content_type: &str) -> Result<String, Response> {
    // Key only from env, passed via curl stdin config (never argv/log).
    let key = std::env::var("OCRSPACE_API_KEY").unwrap_or_default();
    let url = "https://api.ocr.space/parse/image";
    let fields = vec![
        ("apikey".to_string(), key),
        ("language".to_string(), "chs".to_string()),
        ("OCREngine".to_string(), "2".to_string()),
        ("isOverlayRequired".to_string(), "false".to_string()),
    ];
    let resp = st.store.client.post_multipart(url, &fields, "file",
        if filename.is_empty() { "upload.png" } else { filename },
        if content_type.is_empty() { "application/octet-stream" }
        else { content_type },
        raw, 30.0, now_epoch() as f64)
        .map_err(|_| err(StatusCode::BAD_GATEWAY,
            "识别服务暂时不可用，请稍后再试"))?;
    let Some(payload) = resp.json() else {
        st.store.client.record_outcome(url, false, Some("非 JSON 响应"),
                                       now_epoch() as f64);
        return Err(err(StatusCode::BAD_GATEWAY,
            "识别服务返回异常，请稍后再试"));
    };
    if payload["IsErroredOnProcessing"].as_bool().unwrap_or(false) {
        st.store.client.record_outcome(url, false,
            Some("IsErroredOnProcessing"), now_epoch() as f64);
        return Err(err(StatusCode::BAD_GATEWAY,
            "识别失败，请换一张更清晰的截图再试"));
    }
    st.store.client.record_outcome(url, true, None, now_epoch() as f64);
    Ok(payload["ParsedResults"].as_array()
        .and_then(|a| a.first())
        .and_then(|r| r["ParsedText"].as_str())
        .unwrap_or("").to_string())
}
pub async fn holdings_ocr(State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    blocking(move || holdings_ocr_inner(st, headers, peer, body)).await
}
fn holdings_ocr_inner(st: AppState, headers: HeaderMap,
    peer: SocketAddr, body: Bytes) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    if std::env::var("OCRSPACE_API_KEY")
        .map(|v| v.trim().is_empty()).unwrap_or(true) {
        return err(StatusCode::SERVICE_UNAVAILABLE,
                   "未配置 OCR 识别服务，请联系管理员");
    }
    let ct = headers.get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok()).unwrap_or("");
    let parts = parse_multipart(&body, ct).unwrap_or_default();
    let Some(file) = parts.iter().find(|p| p.name == "file") else {
        return err422("file", "Field required");
    };
    if file.data.is_empty() {
        return err(StatusCode::BAD_REQUEST, "图片文件为空");
    }
    if file.data.len() > 1024 * 1024 {
        return err(StatusCode::BAD_REQUEST, "图片过大（上限 1MB）");
    }
    if !looks_like_image(&file.data) {
        return err(StatusCode::BAD_REQUEST, "不是有效的图片文件");
    }
    let text = match ocrspace_text(&st, &file.data,
        file.filename.as_deref().unwrap_or("upload.png"),
        &file.content_type) {
        Ok(t) => t, Err(r) => return r,
    };
    let (mut funds, ignored, named) = parse_ocr_holdings(&text);
    let now = now_epoch();
    let mut ignored_names = Vec::new();
    let mut known: HashSet<String> = funds.iter()
        .filter_map(|f| f["fund_code"].as_str().map(|s| s.to_string()))
        .collect();
    let mut prefer: HashSet<String> = st.store.query_map(
        "SELECT fund_code FROM user_holdings WHERE user_id=?1", &[&uid],
        |r| r.get::<_, String>(0)).into_iter().collect();
    prefer.extend(st.store.query_map(
        "SELECT fund_code FROM user_funds WHERE user_id=?1", &[&uid],
        |r| r.get::<_, String>(0)));
    for cand in named {
        let name = cand["name"].as_str().unwrap_or("");
        match ocr_lookup_code(&st.store, name, &prefer, now) {
            None => ignored_names.push(json!(name)),
            Some(code) => {
                if known.insert(code.clone()) {
                    funds.push(json!({"fund_code": code, "name": name,
                        "amount": cand["amount"],
                        "profit": cand["profit"]}));
                }
            }
        }
    }
    let held: HashSet<String> = st.store.query_map(
        "SELECT fund_code FROM user_holdings WHERE user_id=?1", &[&uid],
        |r| r.get::<_, String>(0)).into_iter().collect();
    for f in funds.iter_mut() {
        let has = f["fund_code"].as_str()
            .map(|c| held.contains(c)).unwrap_or(false);
        f["has_holdings"] = json!(has);
    }
    ok_json(json!({"funds": funds, "ignored": ignored,
                   "ignored_names": ignored_names}))
}

// ---------------- fund detail + market handlers ----------------
pub async fn fund_detail(State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(code): Path<String>) -> Response {
    blocking(move || fund_detail_inner(st, headers, peer, code)).await
}
fn fund_detail_inner(st: AppState, headers: HeaderMap,
    peer: SocketAddr,
    code: String) -> Response {
    if let Err(r) = current_user(&st, &headers, Some(peer)) { return r; }
    if !(code.len() == 6 && code.bytes().all(|b| b.is_ascii_digit())) {
        return err(StatusCode::BAD_REQUEST, "基金代码需为 6 位数字");
    }
    let store = st.store.clone();
    let now = now_epoch();
    let mut name = store.query_one(
        "SELECT fund_name FROM user_funds WHERE fund_code=?1 \
         ORDER BY id LIMIT 1", &[&code.as_str()],
        |r| r.get::<_, String>(0))
        .filter(|n| !n.is_empty() && *n != code);
    if name.is_none() && store.client.enabled() {
        let url = format!("https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={code}");
        if let Ok(resp) = store.client.get(&url, None, 10.0, &[],
                                           now as f64) {
            if let Some(data) = resp.json() {
                name = data["Datas"].as_array().cloned().unwrap_or_default()
                    .iter()
                    .find(|d| d["CODE"].as_str() == Some(code.as_str())
                        && is_fund_entry(d))
                    .and_then(|d| d["NAME"].as_str().map(|s| s.to_string()));
            }
        }
    }
    let name = name.unwrap_or_else(|| code.clone());
    let est = store.estimate_one(&code, &name, now);
    crate::beta::ensure_beta(&store, &code, now);
    let hist = nav_history_cached(&store, &code, 750, now);
    let (hist, warming) = match hist {
        Some(h) => (h, false),
        None => {
            if store.bg.enabled && store.writer.enabled() {
                let store2 = store.clone();
                let code2 = code.clone();
                std::thread::spawn(move || {
                    fetch_nav_history_detail(&store2, &code2, 750,
                                             now_epoch());
                });
            }
            (Vec::new(), true)
        }
    };
    let adj_map: HashMap<String, f64> =
        adjusted_nav_series(&hist).into_iter().collect();
    let mut y1 = None;
    if hist.len() >= 2 {
        if let Some(latest) = Date::parse(&hist[0].0) {
            let target = latest.add(-365);
            if let Some(old) = hist.iter()
                .find(|h| Date::parse(&h.0)
                    .map(|d| d.days() <= target.days()).unwrap_or(false)) {
                if let (Some(a), Some(b)) =
                    (adj_map.get(&hist[0].0), adj_map.get(&old.0)) {
                    if *b != 0.0 {
                        y1 = Some(py_round((a / b - 1.0) * 100.0, 2));
                    }
                }
            }
        }
    }
    let closes = fetch_daily_closes(&store, "1.000300", 1100, now);
    let mut hs300 = Vec::new();
    if let Some((_, base)) = closes.iter().next() {
        let base = *base;
        for (hdate, _, _, _) in hist.iter().rev() {
            let c = closes.get(hdate).copied().or_else(|| {
                closes.range(..=hdate.clone()).next_back()
                    .map(|(_, v)| *v)
            });
            if let Some(c) = c {
                if base != 0.0 {
                    hs300.push(json!({"date": hdate,
                        "ret": py_round((c / base - 1.0) * 100.0, 2)}));
                }
            }
        }
    }
    let index_info = store.feeder_index_for(&code, now).map(|(n, secid)| {
        let change = secid.as_deref().and_then(|s| {
            let closes = fetch_daily_closes(&store, s, 240, now);
            let vals: Vec<f64> = closes.values().copied().collect();
            if vals.len() >= 2 && vals[vals.len() - 2] != 0.0 {
                Some(py_round((vals[vals.len() - 1]
                    / vals[vals.len() - 2] - 1.0) * 100.0, 2))
            } else { None }
        });
        json!({"name": n, "secid": secid, "change_pct": change})
    });
    let ftype = est["fund_type"].as_str().unwrap_or("");
    let same_cat_count = [("股票", "gp"), ("混合", "hh"), ("债券", "zq"),
        ("指数", "zs"), ("QDII", "qdii"), ("FOF", "fof")].iter()
        .find(|(k, _)| ftype.contains(k))
        .and_then(|(_, cat)| {
            let key = format!("returns_{cat}");
            store.query_one(
                "SELECT payload FROM rank_cache WHERE key=?1",
                &[&key.as_str()], |r| r.get::<_, String>(0))
                .and_then(|p| serde_json::from_str::<Value>(&p).ok())
                .and_then(|p| p["rows"].as_array().map(|a| a.len()))
        });
    // industries
    let hold = store.holdings_for(&code, now);
    let mut industries: Vec<Value> = Vec::new();
    if !hold.holdings.is_empty() {
        let mmap = store.market_map_for(&code, now);
        let syms = store.syms_for(&hold.holdings, mmap.as_ref(), now);
        let symbols: Vec<String> = syms.iter().flatten().cloned().collect();
        let quotes = store.fetch_quotes(&symbols, now);
        let mut inds: Vec<(String, f64, f64, f64)> = Vec::new();
        for (h, sym) in hold.holdings.iter().zip(syms.iter()) {
            let Some(ind) = store.industry_for(&h.code, now)
                .filter(|s| !s.is_empty()) else { continue };
            if h.weight == 0.0 { continue; }
            let entry = match inds.iter_mut().find(|e| e.0 == ind) {
                Some(e) => e,
                None => { inds.push((ind, 0.0, 0.0, 0.0));
                          inds.last_mut().unwrap() }
            };
            entry.1 += h.weight;
            if let Some(q) = sym.as_ref().and_then(|s| quotes.get(s)) {
                if let Some(c) = q.change_pct {
                    entry.2 += h.weight * c;
                    entry.3 += h.weight;
                }
            }
        }
        industries = inds.into_iter().map(|(k, w, num, den)| json!({
            "name": short_industry(&k), "share_pct": py_round(w, 1),
            "change_pct": if den != 0.0 {
                json!(py_round(num / den, 2)) } else { Value::Null },
        })).collect();
        industries.sort_by(|a, b| b["share_pct"].as_f64().unwrap_or(0.0)
            .partial_cmp(&a["share_pct"].as_f64().unwrap_or(0.0))
            .unwrap());
    }
    if industries.is_empty() && fuyao_enabled()
        && store.client.enabled() {
        if let Some(sec) =
            crate::fallback::fetch_industry_allocation_fuyao(
                &store.client, &code, now) {
            industries = vec![sec];
        }
    }
    let holders = crate::market::fetch_fund_holders(&store, &code, now);
    let rank = holders.as_ref()
        .and_then(|_| crate::market::holder_rank(&store, &code));
    ok_json(json!({
        "fund_code": code, "fund_name": name,
        "fund_type": est["fund_type"],
        "is_qdii": ftype.contains("QDII"),
        "is_mrf": est["is_mrf"], "bond_est": est["bond_est"],
        "no_stock_holdings": est["no_stock_holdings"],
        "est_warming": est["warming"],
        "holdings": est["holdings"],
        "est_change_pct": est["est_change_pct"],
        "est_nav": est["est_nav"],
        "est_change_pct_ext": est["est_change_pct_ext"],
        "est_nav_ext": est["est_nav_ext"],
        "nav_date": est["nav_date"], "dwjz": est["dwjz"],
        "jzzzl": est["jzzzl"], "prev_nav_date": est["prev_nav_date"],
        "prev_dwjz": est["prev_dwjz"], "prev_jzzzl": est["prev_jzzzl"],
        "coverage_pct": est["coverage_pct"], "stale": est["stale"],
        "report_label": est["report_label"],
        "report_date": est["report_date"],
        "y1_return": y1, "warming": warming,
        "nav_history": hist.iter().map(|(d, n, c, _)| json!({
            "date": d, "nav": n, "change": c,
            "adj_nav": adj_map.get(d).map(|v| py_round(*v, 4))}))
            .collect::<Vec<_>>(),
        "hs300": hs300, "index": index_info,
        "same_cat_count": same_cat_count,
        "industries": industries,
        "holders": holders.map(|(count, date)| json!({
            "count": count, "report_date": date,
            "rank": rank.map(|r| r.0), "total": rank.map(|r| r.1)})),
    }))
}
pub async fn market_sector_overview(State(st): State<AppState>,
    headers: HeaderMap, ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Query(q): Query<HashMap<String, String>>) -> Response {
    blocking(move || market_sector_overview_inner(st, headers, peer, q)).await
}
fn market_sector_overview_inner(st: AppState,
    headers: HeaderMap, peer: SocketAddr,
    q: HashMap<String, String>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    let sort = q.get("sort").map(|s| s.as_str()).unwrap_or("change");
    match crate::market::sector_overview(&st.store, uid, sort, now_epoch(),
                                         &crate::auth::now_iso()) {
        Ok(v) => ok_json(v),
        Err((code, msg)) => err(
            StatusCode::from_u16(code).unwrap(), &msg),
    }
}
pub async fn market_sector_watch_add(State(st): State<AppState>,
    headers: HeaderMap, ConnectInfo(peer): ConnectInfo<SocketAddr>,
    body: Bytes) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    if let Err(r) = write_guard(&st) { return r; }
    let theme_id = serde_json::from_slice::<Value>(&body).ok()
        .and_then(|v| v["theme_id"].as_str().map(|s| s.to_string()))
        .unwrap_or_default();
    let exists = st.store.query_one(
        "SELECT id FROM sector_theme WHERE id=?1 AND enabled=1",
        &[&theme_id.as_str()], |r| r.get::<_, String>(0)).is_some()
        || crate::market::THEME_SEED.iter().any(|t| t.id == theme_id);
    if !exists {
        return err(StatusCode::NOT_FOUND, "主题不存在");
    }
    st.store.writer.with_conn("sector watch add", |conn| conn.execute(
        "INSERT OR IGNORE INTO user_sector_watch(user_id,theme_id,\
         created_at) VALUES(?1,?2,?3)",
        rusqlite::params![uid, theme_id, crate::auth::now_iso()]));
    ok_json(json!({"ok": true, "theme_id": theme_id, "watched": true}))
}
pub async fn market_sector_watch_remove(State(st): State<AppState>,
    headers: HeaderMap, ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Query(q): Query<HashMap<String, String>>) -> Response {
    let (uid, _) = match current_user(&st, &headers, Some(peer)) {
        Ok(v) => v, Err(r) => return r };
    if let Err(r) = write_guard(&st) { return r; }
    let theme_id = q.get("theme_id").cloned().unwrap_or_default();
    st.store.writer.with_conn("sector watch remove", |conn| conn.execute(
        "DELETE FROM user_sector_watch WHERE user_id=?1 AND theme_id=?2",
        rusqlite::params![uid, theme_id]));
    ok_json(json!({"ok": true, "theme_id": theme_id, "watched": false}))
}
pub async fn market_us(State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    blocking(move || market_us_inner(st, headers, peer)).await
}
fn market_us_inner(st: AppState, headers: HeaderMap,
    peer: SocketAddr) -> Response {
    if let Err(r) = current_user(&st, &headers, Some(peer)) { return r; }
    match crate::market::market_us_payload(&st.store, &st.base_dir,
                                           now_epoch()) {
        Ok((mut payload, stale)) => {
            payload["stale"] = json!(stale);
            ok_json(payload)
        }
        Err(msg) => err(StatusCode::SERVICE_UNAVAILABLE, &msg),
    }
}
pub async fn market_cn(State(st): State<AppState>, headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    blocking(move || market_cn_inner(st, headers, peer)).await
}
fn market_cn_inner(st: AppState, headers: HeaderMap,
    peer: SocketAddr) -> Response {
    if let Err(r) = current_user(&st, &headers, Some(peer)) { return r; }
    match crate::market::market_cn_payload(&st.store, &st.base_dir,
                                           now_epoch()) {
        Ok((mut payload, stale)) => {
            payload["stale"] = json!(stale);
            ok_json(payload)
        }
        Err(msg) => err(StatusCode::SERVICE_UNAVAILABLE, &msg),
    }
}
pub async fn market_etf_flow(State(st): State<AppState>,
    headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    blocking(move || market_etf_flow_inner(st, headers, peer)).await
}
fn market_etf_flow_inner(st: AppState,
    headers: HeaderMap,
    peer: SocketAddr) -> Response {
    if let Err(r) = current_user(&st, &headers, Some(peer)) { return r; }
    ok_json(crate::market::etf_flow_payload(&st.store, now_epoch(),
                                            &crate::auth::now_iso()))
}
pub async fn market_barometer(State(st): State<AppState>,
    headers: HeaderMap,
    ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    blocking(move || market_barometer_inner(st, headers, peer)).await
}
fn market_barometer_inner(st: AppState,
    headers: HeaderMap,
    peer: SocketAddr) -> Response {
    if let Err(r) = current_user(&st, &headers, Some(peer)) { return r; }
    ok_json(crate::barometer::api_payload(&st.store, now_epoch()))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn backup_name_and_gzip() {
        assert!(backup_name_ok("fund-backup-20261224-010000.db.gz"));
        assert!(backup_name_ok("fund-backup-20261224-010000.db"));
        assert!(!backup_name_ok("../fund-backup-20261224-010000.db.gz"));
        assert!(!backup_name_ok("fund-backup-2026122-010000.db.gz"));
        let data = b"hello sqlite world".repeat(100);
        let gz = gzip_stored(&data);
        assert_eq!(gunzip(&gz).unwrap(), data);
        // streaming file gzip: real compression, round-trips, and
        // legacy stored packages still restore (above)
        let dir = std::env::temp_dir()
            .join(format!("fv-gzip-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let db = dir.join("t.db");
        {
            let conn = rusqlite::Connection::open(&db).unwrap();
            conn.execute_batch(
                "CREATE TABLE t(x); INSERT INTO t VALUES (1),(2),(3);")
                .unwrap();
        }
        let gz_path = dir.join("t.db.gz");
        gzip_file(&db, &gz_path).unwrap();
        let gz2 = std::fs::read(&gz_path).unwrap();
        assert_eq!(&gz2[..2], b"\x1f\x8b");
        let raw = gunzip(&gz2).unwrap();
        let tables = validate_db_bytes(&raw, &dir.join("v.db")).unwrap();
        assert!(tables.contains("t"));
        // stored fallback streams too, incl. exact-block-size input
        let big = vec![7u8; 65535 * 2];
        let big_path = dir.join("big.bin");
        std::fs::write(&big_path, &big).unwrap();
        let big_gz = dir.join("big.gz");
        gzip_stored_file(&big_path, &big_gz).unwrap();
        assert_eq!(gunzip(&std::fs::read(&big_gz).unwrap()).unwrap(), big);
        let _ = std::fs::remove_dir_all(&dir);
    }
    #[test]
    fn ocr_parse_blocks() {
        let text = "易方达蓝筹精选混合 005827\n持有金额 5,294.25 持有收益 +123.45 累计收益 -50.00\n纳斯达克 24479.21";
        let (funds, ignored, named) = parse_ocr_holdings(text);
        assert_eq!(funds.len(), 1);
        assert_eq!(funds[0]["amount"], "5294.25");
        assert_eq!(funds[0]["profit"], "-50");
        assert_eq!(ignored, 0);
        assert!(named.is_empty());
        // jammed columns + detached sign
        let amounts = ocr_amounts("0.00-2,593.80 - 9,650.06");
        assert_eq!(amounts.len(), 3);
        assert!(amounts[1].0 && amounts[2].0);
        // name-only anchor
        let (funds, _, named) = parse_ocr_holdings(
            "华夏移动互联灵活配置混合（QDII）\n10,000.00 +200.00");
        assert!(funds.is_empty());
        assert_eq!(named.len(), 1);
    }
    #[test]
    fn ocr_norm_prefix() {
        assert_eq!(ocr_norm_name("华夏移动互联（QDIl）累计", false),
                   "华夏移动互联(QDII)");
        assert!(ocr_prefix_match("华夏移动互联灵活",
                                 "华夏移动互联混合(QDII)人民币"));
        // NFKC common expansions (Python unicodedata vectors)
        assert_eq!(nfkc_basic("ＡＢＣ１２３（QDII）"), "ABC123(QDII)");
        assert_eq!(nfkc_basic("①⑩⑳Ⓐⓩ⒜"), "11020Az(a)");
        assert_eq!(nfkc_basic("ⅠⅫⅰ"), "IXIIi");
        assert_eq!(nfkc_basic("²³½ﬁ"), "231\u{2044}2fi");
        assert_eq!(nfkc_basic("㎡㎏㊣㈱"), "m2kg正(株)");
        assert_eq!(nfkc_basic("ｱｶ"), "アカ");
    }
}
