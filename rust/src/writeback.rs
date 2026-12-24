//! Fetch-cache write-back to the shared SQLite DB (phase 3 block 2).
//!
//! Python behaviour source: every `fetch_*` in app.py upserts its result
//! into the same cache tables (nav_cache / holdings_cache /
//! fund_market_map_cache / fund_stock_position / fund_type_cache /
//! fund_benchmark / fund_index_map / em_secid_map / stock_industry /
//! stock_trends_cache / rank_cache / fund_minute_points /
//! upstream_state) with the exact ON CONFLICT clauses copied below.
//!
//! Shadow safety: writes only happen when the writer is enabled
//! (FUND_WRITE_ENABLE=1, same switch as the business write paths).
//! Disabled = every method is a no-op and the DB is never even opened
//! read-write, so the shadow process cannot touch the production DB.
//!
//! Connection reuse mirrors Python `_db_conn` (thread-local reused
//! connection, WAL + synchronous=NORMAL + busy_timeout=5000 +
//! cache_size=-8000 + temp_store=MEMORY): one shared connection behind
//! a Mutex, opened lazily on first write, reused for the process life.
//! The Mutex also serializes writers, so concurrent fetch threads
//! cannot interleave partial upserts; WAL lets Python/readers proceed.
use crate::fetchers::{HoldingsPayload, Nav, Trends};
use rusqlite::Connection;
use serde_json::Value;
use std::collections::HashMap;
use std::sync::Mutex;

pub const FUND_MINUTE_POINT_KEEP_DAYS: i64 = 5;

pub struct DbWriter {
    db_path: String,
    enabled: bool,
    conn: Mutex<Option<Connection>>,
}

impl DbWriter {
    pub fn new(db_path: &str, enabled: bool) -> Self {
        DbWriter { db_path: db_path.to_string(), enabled,
                   conn: Mutex::new(None) }
    }
    pub fn enabled(&self) -> bool { self.enabled }

    /// Run `f` on the shared write connection. No-op (returns None)
    /// when disabled or the DB cannot be opened; write failures are
    /// logged and swallowed exactly like Python's cache writers
    /// (a failed cache write must never break the estimate path).
    pub(crate) fn with_conn<T>(&self, what: &str,
                    f: impl FnOnce(&Connection) -> rusqlite::Result<T>)
        -> Option<T> {
        if !self.enabled { return None; }
        let mut guard = self.conn.lock().unwrap();
        if guard.is_none() {
            match Connection::open(&self.db_path) {
                Ok(conn) => {
                    let _ = conn.execute_batch(
                        "PRAGMA journal_mode=WAL; \
                         PRAGMA synchronous=NORMAL; \
                         PRAGMA busy_timeout=5000; \
                         PRAGMA cache_size=-8000; \
                         PRAGMA temp_store=MEMORY;");
                    ensure_cache_schema(&conn);
                    *guard = Some(conn);
                }
                Err(e) => {
                    eprintln!("[writeback] open {} failed: {e}", self.db_path);
                    return None;
                }
            }
        }
        let conn = guard.as_ref().unwrap();
        match f(conn) {
            Ok(v) => Some(v),
            Err(e) => {
                eprintln!("[writeback] {what} failed: {e}");
                None
            }
        }
    }

    pub fn nav(&self, code: &str, nav: &Nav, now: f64) {
        self.with_conn("nav_cache", |conn| {
            conn.execute(
                "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, \
                 prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) \
                 VALUES(?,?,?,?,?,?,?,?) \
                 ON CONFLICT(fund_code) DO UPDATE SET \
                 nav_date=excluded.nav_date, dwjz=excluded.dwjz, \
                 jzzzl=excluded.jzzzl, prev_nav_date=excluded.prev_nav_date, \
                 prev_dwjz=excluded.prev_dwjz, prev_jzzzl=excluded.prev_jzzzl, \
                 fetched_at=excluded.fetched_at",
                rusqlite::params![code, nav.nav_date, nav.dwjz, nav.jzzzl,
                    nav.prev_nav_date, nav.prev_dwjz, nav.prev_jzzzl, now])
        });
    }

    pub fn holdings(&self, code: &str, hold: &HoldingsPayload, now: f64) {
        // Python only caches a non-empty disclosure (jjcc/fuyao/overseas).
        if hold.holdings.is_empty() { return; }
        let json = serde_json::to_string(&hold.holdings)
            .unwrap_or_else(|_| "[]".into());
        self.with_conn("holdings_cache", |conn| {
            conn.execute(
                "INSERT INTO holdings_cache(fund_code, holdings_json, \
                 report_label, report_date, source, fetched_at) \
                 VALUES(?,?,?,?,?,?) \
                 ON CONFLICT(fund_code) DO UPDATE SET \
                 holdings_json=excluded.holdings_json, \
                 report_label=excluded.report_label, \
                 report_date=excluded.report_date, \
                 source=excluded.source, fetched_at=excluded.fetched_at",
                rusqlite::params![code, json, hold.report_label,
                    hold.report_date, hold.source, now])
        });
    }

    /// _market_map_db_put: empty parse stays memory-only.
    /// resolve_mrf_symbol cache: success permanent, failure 1 day
    /// (TTL judged by reader); same ON CONFLICT as Python.
    pub fn mrf_symbol(&self, code: &str, isin: Option<&str>,
                      symbol: Option<&str>, now: f64) {
        self.with_conn("mrf_symbol_map", |conn| {
            conn.execute(
                "INSERT INTO mrf_symbol_map(fund_code, isin,                  yahoo_symbol, resolved_at) VALUES(?,?,?,?)                  ON CONFLICT(fund_code) DO UPDATE SET                  isin=excluded.isin,                  yahoo_symbol=excluded.yahoo_symbol,                  resolved_at=excluded.resolved_at",
                rusqlite::params![code, isin, symbol, now])
        });
    }
    /// fetch_overseas_holdings daily-check bookkeeping (UPDATE only:
    /// seed rows are created by Python schema init / ensure below).
    pub fn overseas_status(&self, code: &str, status: &str, now: f64) {
        self.with_conn("overseas_fund_map", |conn| {
            conn.execute(
                "UPDATE overseas_fund_map SET last_checked_at=?,                  last_status=? WHERE fund_code=?",
                rusqlite::params![now, status, code])
        });
    }

    pub fn market_map(&self, code: &str,
                      mmap: &HashMap<String, Option<String>>, now: f64) {
        if mmap.is_empty() { return; }
        let json = serde_json::to_string(mmap).unwrap_or_else(|_| "{}".into());
        self.with_conn("fund_market_map_cache", |conn| {
            conn.execute(
                "INSERT INTO fund_market_map_cache(fund_code, map_json, \
                 fetched_at) VALUES(?,?,?) ON CONFLICT(fund_code) DO \
                 UPDATE SET map_json=excluded.map_json, \
                 fetched_at=excluded.fetched_at",
                rusqlite::params![code, json, now])
        });
    }

    /// fetch_stock_position: NULL pct is the failure cache (retry after
    /// HOLDINGS_TTL); caller keeps the old value instead when one exists.
    pub fn stock_position(&self, code: &str, pct: Option<f64>, now: f64) {
        self.with_conn("fund_stock_position", |conn| {
            conn.execute(
                "INSERT INTO fund_stock_position(fund_code, stock_pct, \
                 fetched_at) VALUES(?,?,?) ON CONFLICT(fund_code) DO \
                 UPDATE SET stock_pct=excluded.stock_pct, \
                 fetched_at=excluded.fetched_at",
                rusqlite::params![code, pct, now])
        });
    }

    pub fn fund_type(&self, code: &str, ftype: &str, now: f64) {
        self.with_conn("fund_type_cache", |conn| {
            conn.execute(
                "INSERT INTO fund_type_cache(fund_code, ftype, fetched_at) \
                 VALUES(?,?,?) ON CONFLICT(fund_code) DO UPDATE SET \
                 ftype=excluded.ftype, fetched_at=excluded.fetched_at",
                rusqlite::params![code, ftype, now])
        });
    }

    /// _refresh_fund_benchmark: partial parse never overwrites a known
    /// field with NULL (COALESCE), fetched_at always advances.
    pub fn benchmark(&self, code: &str, benchmark: Option<&str>,
                     fund_name: Option<&str>, now: f64) {
        if benchmark.is_none() && fund_name.is_none() { return; }
        self.with_conn("fund_benchmark", |conn| {
            conn.execute(
                "INSERT INTO fund_benchmark(fund_code, benchmark, \
                 fund_name, fetched_at) VALUES(?,?,?,?) \
                 ON CONFLICT(fund_code) DO UPDATE SET \
                 benchmark=COALESCE(excluded.benchmark, \
                 fund_benchmark.benchmark), \
                 fund_name=COALESCE(excluded.fund_name, \
                 fund_benchmark.fund_name), \
                 fetched_at=excluded.fetched_at",
                rusqlite::params![code, benchmark, fund_name, now])
        });
    }

    /// resolve_fund_index: failures cached too (retry after a day).
    pub fn fund_index(&self, code: &str, index_name: Option<&str>,
                      secid: Option<&str>, now: f64) {
        self.with_conn("fund_index_map", |conn| {
            conn.execute(
                "INSERT INTO fund_index_map(fund_code, index_name, secid, \
                 fetched_at) VALUES(?,?,?,?) ON CONFLICT(fund_code) DO \
                 UPDATE SET index_name=excluded.index_name, \
                 secid=excluded.secid, fetched_at=excluded.fetched_at",
                rusqlite::params![code, index_name, secid, now])
        });
    }

    /// resolve_em_secid: failures cached and retried after a day.
    pub fn em_secid(&self, code: &str, name: Option<&str>,
                    secid: Option<&str>, now: f64) {
        self.with_conn("em_secid_map", |conn| {
            conn.execute(
                "INSERT INTO em_secid_map(code, name, secid, fetched_at) \
                 VALUES(?,?,?,?) ON CONFLICT(code) DO UPDATE SET \
                 name=excluded.name, secid=excluded.secid, \
                 fetched_at=excluded.fetched_at",
                rusqlite::params![code, name, secid, now])
        });
    }

    /// fetch_industry: resolved industry, or "" as the 10-minute
    /// failure cache when no stale resolved row exists.
    pub fn industry(&self, code: &str, industry: &str, now: f64) {
        self.with_conn("stock_industry", |conn| {
            conn.execute(
                "INSERT INTO stock_industry(code, industry, fetched_at) \
                 VALUES(?,?,?) ON CONFLICT(code) DO UPDATE SET \
                 industry=excluded.industry, \
                 fetched_at=excluded.fetched_at",
                rusqlite::params![code, industry, now])
        });
    }

    pub fn trends(&self, secid: &str, date: &str, tr: &Trends, now: f64) {
        if tr.points.is_empty() { return; }
        let payload = serde_json::json!({
            "pre_close": tr.pre_close,
            "points": tr.points.iter()
                .map(|(ts, c)| serde_json::json!([ts, c]))
                .collect::<Vec<_>>(),
        }).to_string();
        self.with_conn("stock_trends_cache", |conn| {
            conn.execute(
                "INSERT INTO stock_trends_cache(secid, date, payload, \
                 fetched_at) VALUES(?,?,?,?) ON CONFLICT(secid, date) DO \
                 UPDATE SET payload=excluded.payload, \
                 fetched_at=excluded.fetched_at",
                rusqlite::params![secid, date, payload, now])
        });
    }

    /// Poison (pre-open template) row delete, _fetch_stock_trends_once.
    pub fn delete_trends(&self, secid: &str, date: &str) {
        self.with_conn("stock_trends_cache delete", |conn| {
            conn.execute(
                "DELETE FROM stock_trends_cache WHERE secid=?1 AND date=?2",
                rusqlite::params![secid, date])
        });
    }

    /// rank_cache_set: fetched_at is UTC ISO (Python now_iso()).
    pub fn rank_cache(&self, key: &str, payload: &Value, fetched_at_iso: &str) {
        let text = payload.to_string();
        self.with_conn("rank_cache", |conn| {
            conn.execute(
                "INSERT INTO rank_cache(key, payload, fetched_at) \
                 VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET \
                 payload=excluded.payload, fetched_at=excluded.fetched_at",
                rusqlite::params![key, text, fetched_at_iso])
        });
    }

    /// _record_fund_minute_points insert leg (one bucket, upsert).
    pub fn minute_points(&self, rows: &[(String, i64, f64)]) -> usize {
        if rows.is_empty() { return 0; }
        self.with_conn("fund_minute_points", |conn| {
            let tx = conn.unchecked_transaction()?;
            {
                let mut stmt = tx.prepare(
                    "INSERT INTO fund_minute_points(fund_code, ts, est_pct) \
                     VALUES(?,?,?) ON CONFLICT(fund_code, ts) DO UPDATE SET \
                     est_pct=excluded.est_pct")?;
                for (code, ts, pct) in rows {
                    stmt.execute(rusqlite::params![code, ts, pct])?;
                }
            }
            tx.commit()?;
            Ok(rows.len())
        }).unwrap_or(0)
    }

    /// _prune_fund_minute_points: keep ~5 days.
    pub fn prune_minute_points(&self, now_ts: f64) -> i64 {
        let cutoff = (now_ts - FUND_MINUTE_POINT_KEEP_DAYS as f64 * 86400.0) as i64;
        self.with_conn("fund_minute_points prune", |conn| {
            conn.execute("DELETE FROM fund_minute_points WHERE ts < ?1",
                         [cutoff])
                .map(|n| n as i64)
        }).unwrap_or(0)
    }

    /// _prune_trends_cache: drop rows older than 30 days (CN date).
    /// Uses idx_stock_trends_cache_date.
    pub fn prune_trends(&self, cutoff_date: &str) -> i64 {
        self.with_conn("stock_trends_cache prune", |conn| {
            conn.execute("DELETE FROM stock_trends_cache WHERE date < ?1",
                         [cutoff_date])
                .map(|n| n as i64)
        }).unwrap_or(0)
    }

    /// _persist_upstream_silence.
    pub fn upstream_silence(&self, state: &Value) {
        let text = state.to_string();
        self.with_conn("upstream_state", |conn| {
            conn.execute(
                "INSERT INTO upstream_state(key, value) VALUES('silence', ?) \
                 ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [text])
        });
    }


    pub fn beta(&self, code:&str, alpha:Option<f64>, beta:Option<f64>, n:i64,
                mae_raw:Option<f64>, mae_cal:Option<f64>, now:f64) {
        self.with_conn("fund_beta", |conn| conn.execute(
            "INSERT INTO fund_beta(fund_code,alpha,beta,n,mae_raw,mae_cal,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(fund_code) DO UPDATE SET alpha=excluded.alpha,beta=excluded.beta,n=excluded.n,mae_raw=excluded.mae_raw,mae_cal=excluded.mae_cal,updated_at=excluded.updated_at",
            rusqlite::params![code,alpha,beta,n,mae_raw,mae_cal,now]));
    }
    pub fn bond_beta(&self, code:&str, alpha:Option<f64>, beta:Option<f64>, n:i64,
                mae_raw:Option<f64>, mae_cal:Option<f64>, proxy:&str, now:f64) {
        self.with_conn("fund_bond_beta", |conn| conn.execute(
            "INSERT INTO fund_bond_beta(fund_code,alpha,beta,n,mae_raw,mae_cal,proxy_code,updated_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(fund_code) DO UPDATE SET alpha=excluded.alpha,beta=excluded.beta,n=excluded.n,mae_raw=excluded.mae_raw,mae_cal=excluded.mae_cal,proxy_code=excluded.proxy_code,updated_at=excluded.updated_at",
            rusqlite::params![code,alpha,beta,n,mae_raw,mae_cal,proxy,now]));
    }
    pub fn daily_closes(&self, secid:&str, closes:&std::collections::BTreeMap<String,f64>, now:f64) {
        if closes.is_empty() { return; }
        self.with_conn("stock_daily_cache", |conn| {
            let tx=conn.unchecked_transaction()?;
            { let mut st=tx.prepare("INSERT INTO stock_daily_cache(secid,date,close,fetched_at) VALUES(?,?,?,?) ON CONFLICT(secid,date) DO UPDATE SET close=excluded.close,fetched_at=excluded.fetched_at")?;
              for (d,c) in closes { st.execute(rusqlite::params![secid,d,c,now])?; } }
            tx.commit()?; Ok(closes.len())
        });
    }
    pub fn nav_history(&self, code:&str, rows:&[(String,f64,f64,f64)], now:f64) {
        if rows.is_empty() { return; }
        self.with_conn("fund_nav_history", |conn| {
            let tx=conn.unchecked_transaction()?;
            { let mut st=tx.prepare("INSERT INTO fund_nav_history(fund_code,date,nav,change_pct,div,fetched_at) VALUES(?,?,?,?,?,?) ON CONFLICT(fund_code,date) DO UPDATE SET nav=excluded.nav,change_pct=excluded.change_pct,div=excluded.div,fetched_at=excluded.fetched_at")?;
              for (d,n,c,dv) in rows { st.execute(rusqlite::params![code,d,n,c,dv,now])?; } }
            tx.commit()?; Ok(rows.len())
        });
    }
    pub fn holders(&self, code:&str, count:i64, report_date:Option<&str>, now:f64) {
        self.with_conn("fund_holders", |conn| conn.execute(
            "INSERT INTO fund_holders(fund_code,holder_count,report_date,updated_at) VALUES(?,?,?,?) ON CONFLICT(fund_code) DO UPDATE SET holder_count=excluded.holder_count,report_date=excluded.report_date,updated_at=excluded.updated_at",
            rusqlite::params![code,count,report_date,now]));
    }

    /// log_error: dedupe same source+message within 10 min, prune 7d,
    /// never raises. Only when writes are enabled (shadow stays clean).
    pub fn log_error(&self, source: &str, message: &str, now: f64) {
        let msg: String = message.chars().take(500).collect();
        self.with_conn("system_errors", |conn| {
            let last: Option<f64> = conn.query_row(
                "SELECT MAX(ts) FROM system_errors \
                 WHERE source=?1 AND message=?2",
                rusqlite::params![source, msg],
                |r| r.get::<_, Option<f64>>(0)).ok().flatten();
            if let Some(t) = last {
                if now - t < 600.0 { return Ok(0); }
            }
            conn.execute(
                "INSERT INTO system_errors(ts, source, message) \
                 VALUES(?,?,?)",
                rusqlite::params![now, source, msg])?;
            conn.execute("DELETE FROM system_errors WHERE ts < ?1",
                         [now - 7.0 * 86400.0])
        });
    }
}

/// Cache tables + indexes (subset of Python init_db relevant to this
/// block). No-op on a Python-migrated DB; lets a fresh temp DB work.
pub fn ensure_cache_schema(conn: &Connection) {
    let _ = conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS holdings_cache(\
           fund_code TEXT PRIMARY KEY, holdings_json TEXT NOT NULL,\
           report_label TEXT, report_date TEXT, source TEXT,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_market_map_cache(\
           fund_code TEXT PRIMARY KEY, map_json TEXT NOT NULL,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS nav_cache(\
           fund_code TEXT PRIMARY KEY, nav_date TEXT, dwjz REAL,\
           jzzzl REAL, prev_nav_date TEXT, prev_dwjz REAL,\
           prev_jzzzl REAL, fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS overseas_fund_map(           fund_code TEXT PRIMARY KEY, hkfcode TEXT NOT NULL,           last_checked_at REAL, last_status TEXT,           fetched_at REAL NOT NULL);         CREATE TABLE IF NOT EXISTS overseas_stock_map(           name_key TEXT PRIMARY KEY, name TEXT NOT NULL,           code TEXT NOT NULL, market TEXT NOT NULL,           source TEXT NOT NULL,           confirmed INTEGER NOT NULL DEFAULT 0,           fetched_at REAL NOT NULL);         CREATE TABLE IF NOT EXISTS mrf_symbol_map(           fund_code TEXT PRIMARY KEY, isin TEXT,           yahoo_symbol TEXT, resolved_at REAL NOT NULL);         CREATE TABLE IF NOT EXISTS rank_cache(\
           key TEXT PRIMARY KEY, payload TEXT NOT NULL,\
           fetched_at TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_minute_points(\
           fund_code TEXT NOT NULL, ts INTEGER NOT NULL,\
           est_pct REAL NOT NULL, PRIMARY KEY(fund_code, ts));\
         CREATE INDEX IF NOT EXISTS idx_fund_minute_points_ts \
           ON fund_minute_points(ts);\
         CREATE TABLE IF NOT EXISTS stock_trends_cache(\
           secid TEXT NOT NULL, date TEXT NOT NULL,\
           payload TEXT NOT NULL, fetched_at REAL NOT NULL,\
           PRIMARY KEY(secid, date));\
         CREATE INDEX IF NOT EXISTS idx_stock_trends_cache_date \
           ON stock_trends_cache(date);\
         CREATE TABLE IF NOT EXISTS fund_index_map(\
           fund_code TEXT PRIMARY KEY, index_name TEXT, secid TEXT,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS em_secid_map(\
           code TEXT PRIMARY KEY, name TEXT, secid TEXT,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS stock_industry(\
           code TEXT PRIMARY KEY, industry TEXT,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_type_cache(\
           fund_code TEXT PRIMARY KEY, ftype TEXT,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_stock_position(\
           fund_code TEXT PRIMARY KEY, stock_pct REAL,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_benchmark(\
           fund_code TEXT PRIMARY KEY, benchmark TEXT, fund_name TEXT,\
           fetched_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS upstream_state(\
           key TEXT PRIMARY KEY, value TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS system_errors(\
           id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,\
           source TEXT NOT NULL, message TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_beta(\
           fund_code TEXT PRIMARY KEY, alpha REAL, beta REAL,\
           n INTEGER NOT NULL DEFAULT 0, mae_raw REAL, mae_cal REAL,\
           updated_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_bond_beta(\
           fund_code TEXT PRIMARY KEY, alpha REAL, beta REAL,\
           n INTEGER NOT NULL DEFAULT 0, mae_raw REAL, mae_cal REAL,\
           proxy_code TEXT, updated_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_holders(\
           fund_code TEXT PRIMARY KEY, holder_count INTEGER,\
           report_date TEXT, updated_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS fund_nav_history(\
           fund_code TEXT NOT NULL, date TEXT NOT NULL, nav REAL NOT NULL,\
           change_pct REAL, div REAL, fetched_at REAL NOT NULL,\
           PRIMARY KEY(fund_code,date));\
         CREATE TABLE IF NOT EXISTS stock_daily_cache(\
           secid TEXT NOT NULL, date TEXT NOT NULL, close REAL NOT NULL,\
           fetched_at REAL NOT NULL, PRIMARY KEY(secid,date));\
         CREATE TABLE IF NOT EXISTS market_cn_turnover(\
           date TEXT PRIMARY KEY, amount_yi REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS market_cn_forecasts(\
           date TEXT PRIMARY KEY, lo REAL NOT NULL, hi REAL NOT NULL,\
           issued_on TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS market_us_series(\
           date TEXT PRIMARY KEY, vxn REAL NOT NULL, ndx REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS etf_flow_daily(\
           date TEXT NOT NULL, code TEXT NOT NULL, shares REAL, nav REAL,\
           name TEXT, PRIMARY KEY(date,code));\
         CREATE TABLE IF NOT EXISTS etf_flow_index(\
           date TEXT PRIMARY KEY, hs300_close REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS etf_flow_agg(\
           date TEXT PRIMARY KEY, coverage INTEGER NOT NULL,\
           complete INTEGER NOT NULL, net_flow REAL, top_code TEXT,\
           top_name TEXT, top_flow REAL, aum REAL, f5 REAL, f5_pct REAL,\
           hs300_5d REAL, hs300_20d REAL, state TEXT, tail_ratio REAL,\
           day_amount REAL, updated_at REAL NOT NULL);\
         CREATE TABLE IF NOT EXISTS etf_flow_minute(\
           date TEXT NOT NULL, bucket TEXT NOT NULL,\
           cum_amount REAL NOT NULL, PRIMARY KEY(date,bucket));\
         CREATE TABLE IF NOT EXISTS sector_theme(\
           id TEXT PRIMARY KEY, name TEXT NOT NULL, bk_code TEXT NOT NULL,\
           kind TEXT NOT NULL, sort_weight INTEGER NOT NULL DEFAULT 0,\
           enabled INTEGER NOT NULL DEFAULT 1, alias_codes TEXT,\
           sina_node TEXT, csrc_names TEXT, index_note TEXT);\
         CREATE TABLE IF NOT EXISTS stock_theme(\
           code TEXT NOT NULL, theme_id TEXT NOT NULL,\
           rank INTEGER NOT NULL, source TEXT NOT NULL,\
           fetched_at REAL NOT NULL, PRIMARY KEY(code,theme_id,source));\
         CREATE INDEX IF NOT EXISTS idx_stock_theme_code\
           ON stock_theme(code);\
         CREATE TABLE IF NOT EXISTS fund_theme(\
           fund_code TEXT NOT NULL, theme_id TEXT NOT NULL,\
           weight_pct REAL NOT NULL, rank INTEGER NOT NULL,\
           updated_at REAL NOT NULL, PRIMARY KEY(fund_code,theme_id));\
         CREATE TABLE IF NOT EXISTS user_sector_watch(\
           user_id INTEGER NOT NULL, theme_id TEXT NOT NULL,\
           created_at TEXT NOT NULL, PRIMARY KEY(user_id,theme_id));\
         CREATE TABLE IF NOT EXISTS stock_theme_fetch(\
           code TEXT PRIMARY KEY, fetched_at REAL NOT NULL,\
           status TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS barometer_daily(\
           date TEXT PRIMARY KEY, composite REAL, baoma REAL,\
           xiaobai REAL, sanhu REAL, ch_eastmoney REAL, ch_sina REAL,\
           ch_ths REAL, ch_tgb REAL, coverage REAL, confidence REAL,\
           sample_posts INTEGER, source_count INTEGER,\
           method_version TEXT, signals_json TEXT, detail_json TEXT,\
           updated_at TEXT NOT NULL);\
         CREATE TABLE IF NOT EXISTS barometer_source_cache(\
           source_key TEXT PRIMARY KEY, platform TEXT,\
           payload_json TEXT NOT NULL, fetched_at TEXT);\
         CREATE TABLE IF NOT EXISTS barometer_forum_map(\
           kind TEXT NOT NULL, map_key TEXT NOT NULL,\
           value_json TEXT NOT NULL, updated_at TEXT NOT NULL,\
           PRIMARY KEY(kind,map_key));\
         CREATE TABLE IF NOT EXISTS barometer_meta(\
           key TEXT PRIMARY KEY, value TEXT);\
         CREATE INDEX IF NOT EXISTS idx_system_errors_ts \
           ON system_errors(ts);");
    let cols: Vec<String> = conn.prepare("PRAGMA table_info(fund_nav_history)")
        .and_then(|mut st| st.query_map([], |r| r.get::<_, String>(1))
            .map(|rows| rows.flatten().collect())).unwrap_or_default();
    if !cols.is_empty() && !cols.iter().any(|c| c == "div") {
        let _ = conn.execute(
            "ALTER TABLE fund_nav_history ADD COLUMN div REAL", []);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::bond::Holding;

    fn temp_db(tag: &str) -> String {
        let p = std::env::temp_dir()
            .join(format!("fund-wb-{tag}-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&p);
        p.to_string_lossy().to_string()
    }
    fn read_one<T: rusqlite::types::FromSql>(path: &str, sql: &str) -> T {
        let conn = Connection::open_with_flags(
            path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
        conn.query_row(sql, [], |r| r.get(0)).unwrap()
    }

    #[test]
    fn disabled_writer_never_creates_db() {
        let path = temp_db("off");
        let w = DbWriter::new(&path, false);
        w.nav("000001", &Nav { dwjz: Some(1.0), ..Default::default() }, 1.0);
        w.prune_trends("2020-01-01");
        assert!(!std::path::Path::new(&path).exists());
    }

    #[test]
    fn upserts_and_ttl_fields() {
        let path = temp_db("on");
        let w = DbWriter::new(&path, true);
        let nav = Nav { nav_date: Some("2026-12-23".into()),
            dwjz: Some(1.2345), jzzzl: Some(0.56),
            prev_nav_date: Some("2026-12-22".into()),
            prev_dwjz: Some(1.2276), prev_jzzzl: Some(-0.1),
            stale: false };
        w.nav("000001", &nav, 1000.0);
        w.nav("000001", &Nav { dwjz: Some(1.3), ..nav.clone() }, 2000.0);
        assert_eq!(read_one::<f64>(&path,
            "SELECT dwjz FROM nav_cache WHERE fund_code='000001'"), 1.3);
        assert_eq!(read_one::<f64>(&path,
            "SELECT fetched_at FROM nav_cache WHERE fund_code='000001'"),
            2000.0);
        // holdings: empty payload never cached
        w.holdings("000002", &HoldingsPayload::default(), 1.0);
        assert_eq!(read_one::<i64>(&path,
            "SELECT COUNT(*) FROM holdings_cache"), 0);
        let hold = HoldingsPayload {
            holdings: vec![Holding::new("600519", "茅台", 9.5)],
            report_label: Some("2026年3季度".into()),
            report_date: Some("2026-09-30".into()),
            source: Some("jjcc".into()), stale: false };
        w.holdings("000001", &hold, 3000.0);
        let hj: String = read_one(&path,
            "SELECT holdings_json FROM holdings_cache \
             WHERE fund_code='000001'");
        assert!(hj.contains("600519") && hj.contains("9.5"));
        // market map: empty stays out, non-empty lands
        w.market_map("000001", &HashMap::new(), 1.0);
        assert_eq!(read_one::<i64>(&path,
            "SELECT COUNT(*) FROM fund_market_map_cache"), 0);
        let mut mmap = HashMap::new();
        mmap.insert("NVDA".to_string(), Some("105".to_string()));
        mmap.insert("ICICIBC".to_string(), None);
        w.market_map("000001", &mmap, 4000.0);
        assert_eq!(read_one::<f64>(&path,
            "SELECT fetched_at FROM fund_market_map_cache \
             WHERE fund_code='000001'"), 4000.0);
        // stock position failure cache = NULL row
        w.stock_position("000003", None, 5000.0);
        assert_eq!(read_one::<Option<f64>>(&path,
            "SELECT stock_pct FROM fund_stock_position \
             WHERE fund_code='000003'"), None);
        // benchmark COALESCE: partial parse keeps known field
        w.benchmark("000001", Some("中证综合债指数"), Some("某某纯债"), 1.0);
        w.benchmark("000001", None, Some("某某纯债改名"), 2.0);
        assert_eq!(read_one::<String>(&path,
            "SELECT benchmark FROM fund_benchmark \
             WHERE fund_code='000001'"), "中证综合债指数");
        assert_eq!(read_one::<String>(&path,
            "SELECT fund_name FROM fund_benchmark \
             WHERE fund_code='000001'"), "某某纯债改名");
        // failure caches: fund_index / em_secid / industry ""
        w.fund_index("000004", None, None, 10.0);
        w.em_secid("7203", Some("丰田"), None, 10.0);
        w.industry("600519", "", 10.0);
        assert_eq!(read_one::<i64>(&path,
            "SELECT COUNT(*) FROM fund_index_map WHERE secid IS NULL"), 1);
        assert_eq!(read_one::<String>(&path,
            "SELECT industry FROM stock_industry WHERE code='600519'"), "");
        // trends payload shape + prune by date index cutoff
        let tr = Trends { pre_close: Some(100.0),
                          points: vec![(100, 101.0), (160, 102.0)] };
        w.trends("1.600519", "2026-11-01", &tr, 1.0);
        w.trends("1.600519", "2026-12-24", &tr, 2.0);
        assert_eq!(w.prune_trends("2026-11-24"), 1);
        assert_eq!(read_one::<i64>(&path,
            "SELECT COUNT(*) FROM stock_trends_cache"), 1);
        let payload: String = read_one(&path,
            "SELECT payload FROM stock_trends_cache");
        assert!(payload.contains("\"pre_close\":100.0"));
        // minute points upsert dedupe + 5d prune
        assert_eq!(w.minute_points(&[("000001".into(), 1000, 1.23),
                                     ("000001".into(), 1000, 1.24)]), 2);
        assert_eq!(read_one::<f64>(&path,
            "SELECT est_pct FROM fund_minute_points"), 1.24);
        assert_eq!(w.prune_minute_points(1000.0 + 6.0 * 86400.0), 1);
        // rank cache + silence
        w.rank_cache("sector_flow",
                     &serde_json::json!({"items": []}),
                     "2026-12-24T04:00:00+00:00");
        w.upstream_silence(&serde_json::json!({"em_push": {}}));
        assert_eq!(read_one::<i64>(&path,
            "SELECT COUNT(*) FROM rank_cache"), 1);
        assert_eq!(read_one::<i64>(&path,
            "SELECT COUNT(*) FROM upstream_state"), 1);
        // WAL + synchronous=NORMAL on the shared connection
        let mode: String = w.with_conn("pragma", |c| {
            c.query_row("PRAGMA journal_mode", [], |r| r.get(0))
        }).unwrap();
        assert_eq!(mode.to_lowercase(), "wal");
        let sync: i64 = w.with_conn("pragma", |c| {
            c.query_row("PRAGMA synchronous", [], |r| r.get(0))
        }).unwrap();
        assert_eq!(sync, 1); // NORMAL
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn concurrent_writers_serialize() {
        let path = temp_db("conc");
        let w = std::sync::Arc::new(DbWriter::new(&path, true));
        let mut handles = Vec::new();
        for i in 0..8 {
            let w = w.clone();
            handles.push(std::thread::spawn(move || {
                for j in 0..25 {
                    w.fund_type(&format!("{i:02}{j:04}"), "混合型", j as f64);
                }
            }));
        }
        for h in handles { h.join().unwrap(); }
        assert_eq!(read_one::<i64>(&path,
            "SELECT COUNT(*) FROM fund_type_cache"), 200);
        let _ = std::fs::remove_file(&path);
    }
}
