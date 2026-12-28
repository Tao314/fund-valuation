//! Background workers (phase 3 block 2): quote warm + own minute
//! point recorder, trends rotation, estimates warm, rank flow-board
//! warm, hourly prune. Ports of app.py _quote_warm_loop /
//! _record_fund_minute_points / _trends_warm_loop / _est_warm_loop /
//! _rank_warm_loop (flow boards) / _maybe_prune_trends_cache.
//!
//! Master switch FUND_BG_ENABLE=1 (default off): shadow must not
//! double-run upstream fetches or double-write against Python.
//! Write-back additionally requires FUND_WRITE_ENABLE=1 and upstream
//! fetches FUND_UPSTREAM_ENABLE=1, so each leg can be enabled alone.
//! Loops are plain threads (all store work is blocking); intervals,
//! slices and result strings mirror Python.
use crate::bond::*;
use crate::core;
use crate::curve::{index_latest_chg, usable_trends_payload};
use crate::estimates::*;
use crate::fetchers::{sector_theme, HoldingsPayload};
use crate::quotes::*;
use crate::store::{holding_has_minute_data, in_trading_window, trends_from_json, Store};
use crate::timeutil::*;
use crate::{now_epoch, AppState};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::sync::{Condvar, Mutex};
use std::time::Duration;

/// Peak-memory jobs (beta daily/backfill, barometer collection) run
/// one at a time behind `BgState::peak_gate`, like the Python build
/// where the GIL serialized them; parallel runs stacked large JSON
/// buffers and peaked ~524MiB on 2026-12-28. Beta computes are
/// additionally capped globally (daily loop is serial, backfill used
/// 2 threads, ensure_beta spawned unbounded).
pub const BETA_MAX_CONCURRENT: usize = 2;

extern "C" {
    /// mimalloc: aggressively return freed memory to the OS.
    fn mi_collect(force: bool);
}

/// Force-return freed peak-task memory to the OS. With mimalloc as
/// the global allocator glibc malloc_trim is a no-op, so call
/// mimalloc's own collect/purge after peak jobs finish.
pub fn reclaim_memory() {
    unsafe { mi_collect(true) }
}

pub const TRENDS_ROTATION_SLICES: usize = 15;
pub const TRENDS_ROTATION_TICK: i64 = 60;

#[derive(Clone, Default)]
pub struct WorkerStat {
    pub last_run: Option<f64>,
    pub last_result: Option<String>,
    pub next_run: Option<f64>,
    pub current: Option<String>,
}

pub struct BgState {
    pub enabled: bool,
    status: Mutex<HashMap<String, WorkerStat>>,
    warm_fill_pending: Mutex<HashSet<String>>,
    warm_fill_running: Mutex<bool>,
    rotation_cursor: Mutex<usize>,
    minute_last_ts: Mutex<i64>,
    last_prune_at: Mutex<f64>,
    morning_done_day: Mutex<Option<String>>,
    rank_computing: Mutex<HashMap<String, bool>>,
    pub rank_started: Mutex<HashMap<String, f64>>,
    pub beta_running: Mutex<HashSet<String>>,
    pub beta_fail_at: Mutex<HashMap<String, f64>>,
    pub daily_fail_until: Mutex<HashMap<String, f64>>,
    pub prewarm_paused_until: Mutex<f64>,
    pub prewarm_consec_fail: Mutex<i64>,
    pub prewarm_inflight: Mutex<HashSet<String>>,
    pub prewarm_current: Mutex<Option<String>>,
    pub sector_sina_at: Mutex<f64>,
    pub sector_recomputed_at: Mutex<f64>,
    pub market_us_cache: Mutex<Option<(f64, Value, bool)>>,
    pub market_cn_cache: Mutex<Option<(f64, Value)>>,
    pub market_cn_refreshing: Mutex<bool>,
    pub etf_sp_cache: Mutex<(f64, Option<String>, Option<Value>)>,
    pub etf_sp_refreshing: Mutex<bool>,
    pub fundcode_cache: Mutex<(f64, Vec<(String,String,String,String)>)>,
    pub beta_last_daily: Mutex<Option<String>>,
    /// Serializes peak-memory jobs: beta daily, beta backfill batch,
    /// barometer collection. Holders must not nest.
    pub peak_gate: Mutex<()>,
    beta_slots: (Mutex<usize>, Condvar),
}

/// RAII beta-compute slot; dropping releases one of
/// BETA_MAX_CONCURRENT concurrent computes.
pub struct BetaSlot<'a> {
    bg: &'a BgState,
}
impl Drop for BetaSlot<'_> {
    fn drop(&mut self) {
        let (lock, cvar) = &self.bg.beta_slots;
        *lock.lock().unwrap() -= 1;
        cvar.notify_one();
    }
}
impl BgState {
    pub fn new(enabled: bool) -> Self {
        BgState {
            enabled,
            status: Mutex::new(HashMap::new()),
            warm_fill_pending: Mutex::new(HashSet::new()),
            warm_fill_running: Mutex::new(false),
            rotation_cursor: Mutex::new(0),
            minute_last_ts: Mutex::new(0),
            last_prune_at: Mutex::new(0.0),
            morning_done_day: Mutex::new(None),
            rank_computing: Mutex::new(HashMap::new()),
            rank_started: Mutex::new(HashMap::new()),
            beta_running: Mutex::new(HashSet::new()),
            beta_fail_at: Mutex::new(HashMap::new()),
            daily_fail_until: Mutex::new(HashMap::new()),
            prewarm_paused_until: Mutex::new(0.0),
            prewarm_consec_fail: Mutex::new(0),
            prewarm_inflight: Mutex::new(HashSet::new()),
            prewarm_current: Mutex::new(None),
            sector_sina_at: Mutex::new(0.0),
            sector_recomputed_at: Mutex::new(0.0),
            market_us_cache: Mutex::new(None),
            market_cn_cache: Mutex::new(None),
            market_cn_refreshing: Mutex::new(false),
            etf_sp_cache: Mutex::new((0.0, None, None)),
            etf_sp_refreshing: Mutex::new(false),
            fundcode_cache: Mutex::new((0.0, Vec::new())),
            beta_last_daily: Mutex::new(None),
            peak_gate: Mutex::new(()),
            beta_slots: (Mutex::new(0), Condvar::new()),
        }
    }
    /// Block until a beta-compute slot is free.
    pub fn acquire_beta_slot(&self) -> BetaSlot<'_> {
        let (lock, cvar) = &self.beta_slots;
        let mut used = lock.lock().unwrap();
        while *used >= BETA_MAX_CONCURRENT {
            used = cvar.wait(used).unwrap();
        }
        *used += 1;
        BetaSlot { bg: self }
    }
    pub fn from_env() -> Self {
        Self::new(std::env::var("FUND_BG_ENABLE")
            .map(|v| v.trim() == "1").unwrap_or(false))
    }
    /// _wstat mirror.
    pub fn wstat(&self, name: &str, last_run: Option<f64>,
                 last_result: Option<String>, next_run: Option<f64>) {
        let mut map = self.status.lock().unwrap();
        let st = map.entry(name.to_string()).or_default();
        if last_run.is_some() { st.last_run = last_run; }
        if last_result.is_some() { st.last_result = last_result; }
        if next_run.is_some() { st.next_run = next_run; }
    }
    pub fn wstat_current(&self, name: &str, current: Option<String>) {
        self.status.lock().unwrap().entry(name.to_string())
            .or_default().current = current;
    }
    pub fn stat(&self, name: &str) -> WorkerStat {
        self.status.lock().unwrap().get(name).cloned().unwrap_or_default()
    }
    pub fn set_rank_computing(&self, key: &str, computing: bool) {
        self.rank_computing.lock().unwrap()
            .insert(key.to_string(), computing);
    }
    /// Per-board compute lock (Python _rank_lock): true = caller owns
    /// the compute slot for this board.
    pub fn rank_try_begin(&self, key: &str) -> bool {
        let mut map = self.rank_computing.lock().unwrap();
        if map.get(key).copied().unwrap_or(false) {
            false
        } else {
            map.insert(key.to_string(), true);
            self.rank_started.lock().unwrap().insert(
                key.to_string(), crate::now_epoch() as f64);
            true
        }
    }
    pub fn rank_computing(&self, key: &str) -> bool {
        self.rank_computing.lock().unwrap().get(key).copied().unwrap_or(false)
    }
}

fn jitter_ms(seed: u64, max_ms: u64) -> u64 {
    // deterministic pseudo-jitter (Python random.uniform equivalent role)
    let x = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
    (x >> 33) % (max_ms + 1)
}

/// _schedule_warm_fill: deduped codes, one serial worker; upstream
/// budgets pace it. No-op when upstream is disabled (nothing to fill
/// with; avoids thread churn on every stale read in shadow).
pub fn schedule_warm_fill(store: &Store, codes: &[String]) {
    if codes.is_empty() || !store.client.enabled() { return; }
    {
        let mut pending = store.bg.warm_fill_pending.lock().unwrap();
        for c in codes {
            if !c.is_empty() { pending.insert(c.clone()); }
        }
        if pending.is_empty() { return; }
    }
    {
        let mut running = store.bg.warm_fill_running.lock().unwrap();
        if *running { return; }
        *running = true;
    }
    let store = store.clone();
    std::thread::spawn(move || {
        loop {
            let code = {
                let mut pending = store.bg.warm_fill_pending.lock().unwrap();
                match pending.iter().next().cloned() {
                    Some(c) => { pending.remove(&c); c }
                    None => break,
                }
            };
            let now = now_epoch();
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                store.holdings_for(&code, now);
                store.market_map_refresh(&code, now);
            }));
        }
        *store.bg.warm_fill_running.lock().unwrap() = false;
        // codes queued between drain and flag clear
        let left: Vec<String> = store.bg.warm_fill_pending.lock().unwrap()
            .iter().cloned().collect();
        if !left.is_empty() {
            schedule_warm_fill(&store, &left);
        }
    });
}

/// _tracked_funds: watchlist union holdings, deduped, sorted.
pub fn tracked_funds(store: &Store) -> Vec<(String, String)> {
    let mut names: HashMap<String, String> = HashMap::new();
    for (code, name) in store.query_map(
        "SELECT fund_code,fund_name FROM user_funds", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))) {
        if !name.is_empty() && name != code {
            names.entry(code).or_insert(name);
        }
    }
    let mut codes: HashSet<String> = store.query_map(
        "SELECT DISTINCT fund_code FROM user_funds", &[],
        |r| r.get::<_, String>(0)).into_iter().collect();
    codes.extend(store.query_map(
        "SELECT DISTINCT fund_code FROM user_holdings", &[],
        |r| r.get::<_, String>(0)));
    let mut codes: Vec<String> = codes.into_iter().collect();
    codes.sort();
    codes.into_iter()
        .map(|c| (c.clone(), names.get(&c).cloned().unwrap_or(c)))
        .collect()
}

pub struct WarmInput {
    pub code: String,
    pub name: String,
    pub hold: HoldingsPayload,
    pub mmap: Option<HashMap<String, Option<String>>>,
}

/// _warm_holdings_inputs: bulk DB reads (any age), stale served
/// immediately, missing/stale queued to the single fill worker;
/// only funds with no holdings row at all fetch inline (4-wide).
pub fn warm_holdings_inputs(store: &Store,
                            tracked: &[(String, String)], now: i64)
    -> Vec<WarmInput> {
    let codes: Vec<String> = tracked.iter().map(|(c, _)| c.clone()).collect();
    let mut hold_rows: HashMap<String, (String, Option<String>,
        Option<String>, Option<String>, f64)> = HashMap::new();
    let mut mmap_rows: HashMap<String, (String, f64)> = HashMap::new();
    if !codes.is_empty() {
        let marks = codes.iter().map(|_| "?").collect::<Vec<_>>().join(",");
        let params: Vec<&dyn rusqlite::ToSql> = codes.iter()
            .map(|c| c as &dyn rusqlite::ToSql).collect();
        for (code, json, label, date, source, fetched) in store.query_map(
            &format!("SELECT fund_code,holdings_json,report_label,\
                      report_date,source,fetched_at FROM holdings_cache \
                      WHERE fund_code IN ({marks})"), &params,
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, Option<String>>(3)?,
                    r.get::<_, Option<String>>(4)?, r.get::<_, f64>(5)?))) {
            hold_rows.insert(code, (json, label, date, source, fetched));
        }
        for (code, json, fetched) in store.query_map(
            &format!("SELECT fund_code,map_json,fetched_at FROM \
                      fund_market_map_cache WHERE fund_code IN ({marks})"),
            &params,
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                    r.get::<_, f64>(2)?))) {
            mmap_rows.insert(code, (json, fetched));
        }
    }
    let mut out: Vec<WarmInput> = Vec::new();
    let mut missing: Vec<usize> = Vec::new();
    let mut fill: Vec<String> = Vec::new();
    for (code, name) in tracked {
        let memo = {
            let cache = store.caches.holdings.lock().unwrap();
            cache.get(code).and_then(|(h, at)| {
                if now as f64 - at < 600.0 && !h.stale {
                    Some(h.clone())
                } else { None }
            })
        };
        let hold = if let Some(h) = memo {
            Some(h)
        } else if let Some((json, label, date, source, fetched)) =
            hold_rows.get(code) {
            let stale = now as f64 - fetched >= 86400.0;
            if stale { fill.push(code.clone()); }
            Some(HoldingsPayload {
                holdings: serde_json::from_str(json).unwrap_or_default(),
                report_label: label.clone(), report_date: date.clone(),
                source: source.clone(), stale })
        } else {
            missing.push(out.len());
            None
        };
        let mut mmap: Option<HashMap<String, Option<String>>> = None;
        let mem_hit = {
            let cache = store.caches.market_map.lock().unwrap();
            cache.get(code).map(|(m, at)| (m.clone(), *at))
        };
        if let Some((m, at)) = mem_hit {
            mmap = m;
            if now as f64 - at >= 86400.0 { fill.push(code.clone()); }
        } else if let Some((json, fetched)) = mmap_rows.get(code) {
            if let Ok(map) = serde_json::from_str::<
                HashMap<String, Option<String>>>(json) {
                let mut cache = store.caches.market_map.lock().unwrap();
                cache.insert(code.clone(), (Some(map.clone()), *fetched));
                cache.trim(1024);
                drop(cache);
                if now as f64 - fetched >= 86400.0 {
                    fill.push(code.clone());
                }
                mmap = Some(map);
            }
        }
        out.push(WarmInput {
            code: code.clone(), name: name.clone(),
            hold: hold.unwrap_or(HoldingsPayload {
                stale: true, ..Default::default() }),
            mmap,
        });
    }
    // missing holdings fetch inline, 4-wide (Python Semaphore(4))
    for chunk in missing.chunks(4) {
        let fetched: Vec<(usize, HoldingsPayload)> =
            std::thread::scope(|scope| {
                let handles: Vec<_> = chunk.iter().map(|&idx| {
                    let code = out[idx].code.clone();
                    scope.spawn(move || (idx, store.holdings_for(&code, now)))
                }).collect();
                handles.into_iter()
                    .map(|h| h.join().unwrap_or_else(|_| (0, HoldingsPayload {
                        stale: true, ..Default::default() })))
                    .collect()
            });
        for (idx, hold) in fetched {
            if idx < out.len() { out[idx].hold = hold; }
        }
    }
    for input in &out {
        if input.mmap.is_none() && input.hold.holdings.iter()
            .any(|h| is_digits(h.code.trim(), 6)) {
            fill.push(input.code.clone());
        }
    }
    if !fill.is_empty() {
        schedule_warm_fill(store, &fill);
    }
    out
}

/// _active_uids: (uids with heartbeat within window, session rows).
pub fn active_uids(store: &Store, window: i64, now: i64)
    -> (Vec<i64>, usize) {
    let rows: Vec<(i64, Option<String>)> = store.query_map(
        "SELECT user_id,last_seen_at FROM sessions", &[],
        |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Option<String>>(1)?)));
    let total = rows.len();
    let mut active: Vec<i64> = Vec::new();
    for (uid, last_seen) in rows {
        if let Some(ts) = last_seen.as_deref()
            .and_then(crate::auth::parse_iso) {
            if now as f64 - ts <= window as f64 && !active.contains(&uid) {
                active.push(uid);
            }
        }
    }
    active.sort();
    (active, total)
}

pub struct PerFund {
    pub code: String,
    pub name: String,
    pub holdings: Vec<Holding>,
    pub syms: Vec<Option<String>>,
    pub source: Option<String>,
    pub report_date: Option<String>,
    pub index_secid: Option<String>,
}

/// _quote_warm_once.
pub fn quote_warm_once(st: &AppState, now: i64) -> Value {
    let store = &st.store;
    let tracked = tracked_funds(store);
    let codes: Vec<String> = tracked.iter().map(|(c, _)| c.clone()).collect();
    let uids: Vec<i64> = store.query_map(
        "SELECT DISTINCT user_id FROM user_funds", &[],
        |r| r.get::<_, i64>(0));
    let mut syms: HashSet<String> = HashSet::new();
    let mut warm_uids: Vec<i64> = Vec::new();
    let mut morning_uids: Vec<i64> = Vec::new();
    let mut minute_points = 0usize;
    if !codes.is_empty() {
        let mut per_fund: Vec<PerFund> = Vec::new();
        for input in warm_holdings_inputs(store, &tracked, now) {
            let fund_syms = store.syms_for(&input.hold.holdings,
                                           input.mmap.as_ref(), now);
            for s in fund_syms.iter().flatten() { syms.insert(s.clone()); }
            let mut index_secid = None;
            if is_feeder(&input.name, &input.hold.holdings) {
                if let Some((_, secid)) = store.feeder_index_cached(&input.code) {
                    if let Some(isym) = index_quote_symbol(secid.as_deref()) {
                        syms.insert(isym);
                    }
                    index_secid = secid;
                }
            }
            per_fund.push(PerFund {
                code: input.code, name: input.name,
                holdings: input.hold.holdings, syms: fund_syms,
                source: input.hold.source,
                report_date: input.hold.report_date,
                index_secid,
            });
        }
        for s in proxy_symbols() { syms.insert(s); }
        let sym_list: Vec<String> = syms.iter().cloned().collect();
        let quotes = if sym_list.is_empty() {
            HashMap::new()
        } else {
            let q = store.refresh_quotes_now(&sym_list, now);
            store.bg.wstat("quote_warm", Some(now_epoch() as f64),
                Some(format!("refreshed {} symbols for {} funds",
                             sym_list.len(), codes.len())), None);
            q
        };
        minute_points = record_minute_points(store, &per_fund, &quotes, now);
        let (active, n_sessions) = active_uids(store, 600, now);
        warm_uids = if n_sessions > 0 {
            uids.iter().copied().filter(|u| active.contains(u)).collect()
        } else { uids.clone() };
        for uid in &warm_uids {
            crate::refresh_estimates_now(st, *uid);
        }
        // morning catch-up, once per CN trading day 09:15-09:30
        let now_cn = cn(now);
        let due = {
            let done = store.bg.morning_done_day.lock().unwrap();
            done.as_deref() != Some(now_cn.date.iso().as_str())
                && (555..570).contains(&now_cn.mins())
                && in_trading_window(now)
        };
        if due {
            *store.bg.morning_done_day.lock().unwrap() =
                Some(now_cn.date.iso());
            let (active24, _) = active_uids(store, 86400, now);
            morning_uids = uids.iter().copied()
                .filter(|u| active24.contains(u) && !warm_uids.contains(u))
                .collect();
            if !morning_uids.is_empty() {
                let st2 = st.clone();
                let muids = morning_uids.clone();
                std::thread::spawn(move || {
                    for (i, uid) in muids.iter().enumerate() {
                        if i > 0 && i % 5 == 0 {
                            std::thread::sleep(Duration::from_secs(5));
                        }
                        crate::refresh_estimates_now(&st2, *uid);
                    }
                });
            }
        }
    } else {
        store.bg.wstat("quote_warm", Some(now_epoch() as f64),
                       Some("no tracked funds".into()), None);
    }
    json!({"funds": codes.len(), "symbols": syms.len(),
           "users": uids.len(), "active_users": warm_uids.len(),
           "morning_warm_users": morning_uids.len(),
           "minute_points": minute_points})
}

// ---------- own minute points ----------
const MINUTE_POINT_SESSIONS: &[(&str, i64, &[(u32, u32)])] = &[
    ("JP", 9, &[(540, 690), (750, 930)]),
    ("KR", 9, &[(540, 930)]),
    ("TW", 8, &[(540, 810)]),
];

pub fn market_trading_now(market: &str, now: i64) -> bool {
    if ["A", "HK", "US"].contains(&market) {
        return market_session(&market.to_ascii_lowercase(), cn(now))
            == "trading";
    }
    let Some((_, offset, segments)) = MINUTE_POINT_SESSIONS.iter()
        .find(|(m, _, _)| *m == market) else { return false };
    let local = at_offset(now, *offset);
    if local.date.weekday() >= 5 { return false; }
    let mins = local.mins();
    segments.iter().any(|(o, c)| *o <= mins && mins < *c)
}

fn holding_markets(holdings: &[Holding]) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for h in holdings {
        let m = h.market.as_deref().unwrap_or("").trim().to_ascii_uppercase();
        let m = if ["A", "HK", "US", "JP", "KR", "TW"].contains(&m.as_str()) {
            m
        } else {
            market_of_holding(&h.code).to_string()
        };
        if !out.contains(&m) { out.push(m); }
    }
    out
}

fn index_market(secid: Option<&str>) -> Option<&'static str> {
    match secid?.split('.').next()? {
        "0" | "1" | "2" => Some("A"),
        "116" => Some("HK"),
        "105" | "106" | "107" => Some("US"),
        _ => None,
    }
}

/// _record_fund_minute_points: one point per tracked fund per minute
/// bucket, card口径 (live_est_pct + TrueNAV 1.3 theme blend from the
/// bk memory cache only + beta; feeder/bond branches; session and
/// overseas-quality guards). Inputs are DB-cache only — the recorder
/// adds no upstream requests beyond the batch quotes. Returns points
/// written (0 when the bucket was already recorded).
pub fn record_minute_points(store: &Store, per_fund: &[PerFund],
                            quotes: &HashMap<String, Quote>, now: i64)
    -> usize {
    let minute_ts = now.div_euclid(60) * 60;
    {
        let last = store.bg.minute_last_ts.lock().unwrap();
        if minute_ts <= *last { return 0; }
    }
    let now_cn = cn(now);
    let us_holiday_today = is_us_holiday(et(now).date);
    // fund types bulk from DB cache
    let all_codes: Vec<String> = per_fund.iter().map(|f| f.code.clone()).collect();
    let mut ftypes: HashMap<String, Option<String>> = HashMap::new();
    if !all_codes.is_empty() {
        let marks = all_codes.iter().map(|_| "?").collect::<Vec<_>>().join(",");
        let params: Vec<&dyn rusqlite::ToSql> = all_codes.iter()
            .map(|c| c as &dyn rusqlite::ToSql).collect();
        for (code, ft) in store.query_map(
            &format!("SELECT fund_code,ftype FROM fund_type_cache \
                      WHERE fund_code IN ({marks})"), &params,
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?))) {
            ftypes.insert(code, ft);
        }
    }
    struct Cand<'a> { f: &'a PerFund, coverage: f64, feeder: bool }
    let mut cands: Vec<Cand> = Vec::new();
    for f in per_fund {
        let coverage: f64 = f.holdings.iter().map(|h| h.weight).sum();
        let feeder = coverage == 0.0 && is_feeder(&f.name, &f.holdings);
        if feeder {
            let Some(market) = index_market(f.index_secid.as_deref())
                else { continue };
            if !market_trading_now(market, now) { continue; }
            if market == "US" && us_holiday_today { continue; }
        } else if !f.holdings.is_empty() {
            if preopen_no_us(now_cn, &f.holdings)
                || cn_closed_no_us(now_cn, &f.holdings)
                || us_holiday_fund(et(now), &f.holdings) {
                continue;
            }
            if is_hk_half_day(now_cn.date) && now_cn.mins() >= 720
                && hk_dominant(&f.holdings) {
                // HK half day: no afternoon session. HK-dominant
                // funds record nothing after 12:00 (2026-12-24
                // 006810 flat tail); A-dominant funds fall through.
                continue;
            }
            if !holding_markets(&f.holdings).iter()
                .any(|m| market_trading_now(m, now)) {
                let ftype = ftypes.get(&f.code).cloned().flatten();
                if !(is_bond_proxy_ftype(ftype.as_deref())
                    && market_trading_now("A", now)) {
                    continue;
                }
            }
        } else {
            continue;
        }
        cands.push(Cand { f, coverage, feeder });
    }
    if cands.is_empty() {
        *store.bg.minute_last_ts.lock().unwrap() = minute_ts;
        return 0;
    }
    let codes: Vec<String> = cands.iter().map(|c| c.f.code.clone()).collect();
    let marks = codes.iter().map(|_| "?").collect::<Vec<_>>().join(",");
    let params: Vec<&dyn rusqlite::ToSql> = codes.iter()
        .map(|c| c as &dyn rusqlite::ToSql).collect();
    let mut spos: HashMap<String, Option<f64>> = HashMap::new();
    for (code, pct) in store.query_map(
        &format!("SELECT fund_code,stock_pct FROM fund_stock_position \
                  WHERE fund_code IN ({marks})"), &params,
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<f64>>(1)?))) {
        spos.insert(code, pct);
    }
    let beta_map = |table: &str| -> HashMap<String, BetaRow> {
        let extra = if table == "fund_bond_beta" { ",proxy_code" }
                    else { ",NULL" };
        store.query_map(
            &format!("SELECT fund_code,alpha,beta,n,mae_raw,mae_cal{extra} \
                      FROM {table} WHERE fund_code IN ({marks})"), &params,
            |r| Ok((r.get::<_, String>(0)?, BetaRow {
                alpha: r.get(1)?, beta: r.get(2)?, n: r.get(3)?,
                mae_raw: r.get(4)?, mae_cal: r.get(5)?,
                proxy_code: r.get(6)?,
            }))).into_iter().collect()
    };
    let betas = beta_map("fund_beta");
    let bond_betas = beta_map("fund_bond_beta");
    let ind_codes: Vec<String> = {
        let mut s: Vec<String> = cands.iter()
            .flat_map(|c| c.f.holdings.iter().map(|h| h.code.clone()))
            .filter(|c| !c.is_empty()).collect();
        s.sort(); s.dedup(); s
    };
    let main_themes = store.main_themes(&ind_codes);
    // theme blend only while CN session can make bk is_today; bk from
    // memory cache only (no new upstream from the recorder)
    let mut theme_change: HashMap<String, Option<f64>> = HashMap::new();
    if is_cn_trading_day(now_cn.date) && now_cn.mins() >= 570 {
        for cand in &cands {
            let weights = fund_theme_weights(&cand.f.holdings, &main_themes);
            let top3: Vec<(String, f64)> =
                weights.iter().take(3).cloned().collect();
            let mut changes: HashMap<String, Option<f64>> = HashMap::new();
            for (tid, _) in &top3 {
                let chg = sector_theme(tid).and_then(|meta| {
                    store.bk_cached(meta.2, now)
                        .filter(|bk| bk.is_today)
                        .and_then(|bk| bk.change_pct)
                });
                changes.insert(tid.clone(), chg);
            }
            theme_change.insert(cand.f.code.clone(),
                                theme_norm_change(&top3, &changes));
        }
    }
    let mut rows: Vec<(String, i64, f64)> = Vec::new();
    for cand in &cands {
        let f = cand.f;
        let ftype = ftypes.get(&f.code).cloned().flatten()
            .unwrap_or_default();
        let is_mrf = ftype == "香港互认基金"
            || f.code.starts_with("968") || f.code.starts_with("969");
        let mut est_pct: Option<f64> = None;
        let mut bond_applied = false;
        if cand.feeder {
            let sym = index_quote_symbol(f.index_secid.as_deref());
            let q = sym.as_ref().and_then(|s| quotes.get(s));
            if let Some(chg) = q.and_then(|q| q.change_pct) {
                est_pct = Some(chg);
            } else if let Some(secid) = &f.index_secid {
                // latest cached trends point, DB only
                let date_str = now_cn.date.iso();
                let tr = store.query_one(
                    "SELECT payload,fetched_at FROM stock_trends_cache \
                     WHERE secid=?1 AND date=?2",
                    &[secid, &date_str],
                    |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)))
                    .and_then(|(payload, fetched)| {
                        let v: Value = serde_json::from_str(&payload).ok()?;
                        usable_trends_payload(secid, &date_str,
                            trends_from_json(&v), Some(fetched), now)
                    });
                est_pct = index_latest_chg(tr.as_ref());
            }
        } else {
            let (live, _) = live_est_pct(&f.holdings, &f.syms, quotes,
                spos.get(&f.code).copied().flatten(),
                theme_change.get(&f.code).copied().flatten());
            est_pct = Some(live);
            if is_bond_proxy_ftype(Some(&ftype)) {
                let (bname, bbench, bhold) =
                    store.bond_context_cached(&f.code, &f.name);
                let progress = core::a_share_session_progress(
                    now_cn.mins() as f64 + now_cn.sec as f64 / 60.0);
                if let Some(got) = bond_proxy_estimate(
                    quoted_weight(&f.holdings, &f.syms, quotes), &ftype,
                    quotes, &bname, bbench.as_deref(),
                    bond_betas.get(&f.code), progress, Some(&bhold)) {
                    if !market_trading_now("A", now) { continue; }
                    est_pct = Some(got.est);
                    bond_applied = true;
                    // Python _ensure_beta here: beta compute is a
                    // later block; recorder does not schedule it.
                }
            }
            if est_pct.is_some() && f.source.as_deref() == Some("overseas")
                && !bond_applied {
                let quoted_w: f64 = f.holdings.iter().zip(f.syms.iter())
                    .filter(|(_, sym)| sym.as_ref()
                        .map(|s| quotes.contains_key(s)).unwrap_or(false))
                    .map(|(h, _)| h.weight).sum();
                let (ok, _) = overseas_estimate_ok(cand.coverage, quoted_w,
                    f.report_date.as_deref(), now_cn.date);
                if !ok { est_pct = None; }
            }
            if let Some(e) = est_pct {
                if !bond_applied && !is_mrf && cand.coverage > 0.0 {
                    est_pct = Some(apply_beta(e, betas.get(&f.code)));
                }
            }
        }
        if let Some(e) = est_pct {
            rows.push((f.code.clone(), minute_ts, py_round(e, 2)));
        }
    }
    let written = store.writer.minute_points(&rows);
    store.writer.prune_minute_points(now as f64);
    *store.bg.minute_last_ts.lock().unwrap() = minute_ts;
    // shadow (write off): rows computed but not landed; report landed
    written
}

// ---------- trends rotation ----------
/// _holding_market: A/HK/US/JP/KR/TW for session filtering.
pub fn holding_market(code: &str,
                      mmap: Option<&HashMap<String, Option<String>>>,
                      market: Option<&str>) -> Option<&'static str> {
    let c = code.trim().to_ascii_uppercase();
    let m = market.unwrap_or("").trim().to_ascii_uppercase();
    for known in ["A", "HK", "US", "JP", "KR", "TW"] {
        if m == known { return Some(match known {
            "A" => "A", "HK" => "HK", "US" => "US",
            "JP" => "JP", "KR" => "KR", _ => "TW",
        }); }
    }
    if let Some(want) = em_want_types(&c, mmap) {
        return match want.first().copied() {
            Some("日股") => Some("JP"),
            Some("韩股") => Some("KR"),
            Some("台股") => Some("TW"),
            _ => None,
        };
    }
    if is_digits(&c, 6) { return Some("A"); }
    if is_digits(&c, 5) { return Some("HK"); }
    if !c.is_empty() && c.chars().next().unwrap().is_ascii_alphabetic()
        && c.chars().all(|ch| ch.is_ascii_alphanumeric()
            || ch == '.' || ch == '-') {
        return Some("US");
    }
    None
}

/// _rotation_market_active: session plus post-close grace; unknown
/// market stays in the pool (fail open). Closed-market DB rows keep
/// serving stale_ok; only the upstream refresh waits.
pub fn rotation_market_active(market: Option<&str>, now: i64) -> bool {
    let Some(market) = market else { return true };
    let now_cn = cn(now);
    let mins = now_cn.mins();
    match market {
        "A" => is_cn_trading_day(now_cn.date) && (570..=990).contains(&mins),
        "HK" => now_cn.date.weekday() < 5
            && (570..=if is_hk_half_day(now_cn.date) { 750 } else { 990 })
                .contains(&mins),
        "US" => {
            let now_et = et(now);
            if !is_us_trading_day(now_et.date) { return false; }
            let emins = now_et.mins();
            (570..=us_close_mins(now_et.date) + 60).contains(&emins)
        }
        "JP" | "KR" | "TW" => {
            let Some((_, offset, segments)) = MINUTE_POINT_SESSIONS.iter()
                .find(|(m, _, _)| *m == market) else { return true };
            let local = at_offset(now, *offset);
            if local.date.weekday() >= 5 { return false; }
            let lmins = local.mins();
            segments[0].0.saturating_sub(15) <= lmins
                && lmins <= segments[segments.len() - 1].1 + 45
        }
        _ => true,
    }
}

pub fn secid_market(secid: &str) -> Option<&'static str> {
    match secid.split('.').next().unwrap_or("") {
        "0" | "1" | "2" => Some("A"),
        "116" => Some("HK"),
        "105" | "106" | "107" => Some("US"),
        "176" => Some("JP"),
        "177" => Some("KR"),
        "178" => Some("TW"),
        _ => None,
    }
}

/// Strided slice pool[cursor::15] (pure, unit-tested).
pub fn rotation_slice<T: Clone>(pool: &[T], cursor: usize) -> Vec<T> {
    pool.iter().skip(cursor % TRENDS_ROTATION_SLICES)
        .step_by(TRENDS_ROTATION_SLICES).cloned().collect()
}

#[derive(Clone)]
enum PoolEntry {
    Holding { code: String,
              mmap: Option<HashMap<String, Option<String>>>,
              holding: Holding },
    Secid(String),
}
impl PoolEntry {
    fn sort_key(&self) -> (&'static str, String) {
        match self {
            PoolEntry::Holding { code, .. } => ("holding", code.clone()),
            PoolEntry::Secid(s) => ("secid", s.clone()),
        }
    }
}

/// _trends_warm_once: one 1/15 strided slice per tick, 4-wide,
/// excluded counted deduped by code.
pub fn trends_warm_once(st: &AppState, now: i64) -> Value {
    let store = &st.store;
    maybe_prune(st, now);
    let slice_idx = *store.bg.rotation_cursor.lock().unwrap()
        % TRENDS_ROTATION_SLICES;
    if !in_trading_window(now) {
        store.bg.wstat("trends_warm", Some(now_epoch() as f64),
            Some("outside trading window, skipped".into()), None);
        return json!({"funds": 0, "secids": 0, "total_secids": 0,
                      "skipped": true, "active_users": 0,
                      "slice": slice_idx});
    }
    let rows = tracked_funds(store);
    let (active_uids, _) = active_uids(store, 600, now);
    let mut pool: Vec<PoolEntry> = Vec::new();
    let mut excluded_no_minute: HashSet<String> = HashSet::new();
    let mut excluded_off_session: HashSet<String> = HashSet::new();
    let mut n = 0usize;
    if !rows.is_empty() {
        let date_str = cn(now).date.iso();
        let mut uniq: HashMap<String, PoolEntry> = HashMap::new();
        let mut feeder_codes: Vec<String> = Vec::new();
        for input in warm_holdings_inputs(store, &rows, now) {
            for h in &input.hold.holdings {
                if h.weight == 0.0 || uniq.contains_key(&h.code) {
                    continue;
                }
                if !holding_has_minute_data(&h.code, input.mmap.as_ref(),
                                            h.market.as_deref()) {
                    excluded_no_minute.insert(h.code.clone());
                    continue;
                }
                if !rotation_market_active(
                    holding_market(&h.code, input.mmap.as_ref(),
                                   h.market.as_deref()), now) {
                    excluded_off_session.insert(h.code.clone());
                    continue;
                }
                uniq.insert(h.code.clone(), PoolEntry::Holding {
                    code: h.code.clone(), mmap: input.mmap.clone(),
                    holding: h.clone(),
                });
            }
            if is_feeder(&input.name, &input.hold.holdings) {
                feeder_codes.push(input.code.clone());
            }
        }
        pool = uniq.into_values().collect();
        let mut secids: HashSet<String> = PROXY_CODES.iter()
            .map(|c| proxy_catalog(c).unwrap().0.to_string()).collect();
        for fc in &feeder_codes {
            if let Some((_, Some(secid))) = store.feeder_index_for(fc, now) {
                secids.insert(secid);
            }
        }
        let mut active_secids: Vec<String> = Vec::new();
        for secid in &secids {
            if rotation_market_active(secid_market(secid), now) {
                active_secids.push(secid.clone());
            } else {
                excluded_off_session.insert(secid.clone());
            }
        }
        pool.extend(active_secids.into_iter().map(PoolEntry::Secid));
        pool.sort_by_key(|e| e.sort_key());
        let chunk = rotation_slice(&pool, slice_idx);
        *store.bg.rotation_cursor.lock().unwrap() += 1;
        // 4-wide warm (Python _trends_warm_sem), jittered starts
        for group in chunk.chunks(4) {
            std::thread::scope(|scope| {
                for (i, entry) in group.iter().enumerate() {
                    let date_ref = &date_str;
                    scope.spawn(move || {
                        std::thread::sleep(Duration::from_millis(
                            jitter_ms(now as u64 + i as u64, 300)));
                        match entry {
                            PoolEntry::Holding { mmap, holding, .. } => {
                                store.holding_trends_force(
                                    holding, mmap.as_ref(), date_ref,
                                    true, false, now);
                            }
                            PoolEntry::Secid(secid) => {
                                store.stock_trends_force(
                                    secid, date_ref, true, false, now);
                            }
                        }
                    });
                }
            });
        }
        n = chunk.len();
        store.bg.wstat("trends_warm", Some(now_epoch() as f64),
            Some(format!(
                "rotation slice {}/{}: refreshed {}/{} secids for {} funds \
                 (excluded {} no-minute, {} off-session)",
                slice_idx + 1, TRENDS_ROTATION_SLICES, n, pool.len(),
                rows.len(), excluded_no_minute.len(),
                excluded_off_session.len())), None);
    } else {
        store.bg.wstat("trends_warm", Some(now_epoch() as f64),
                       Some("no tracked funds".into()), None);
    }
    json!({"funds": rows.len(), "secids": n, "total_secids": pool.len(),
           "skipped": false, "active_users": active_uids.len(),
           "slice": slice_idx,
           "excluded_no_minute": excluded_no_minute.len(),
           "excluded_off_session": excluded_off_session.len()})
}

// ---------- estimates warm ----------
/// _est_warm_uids: heartbeat within 7d, most recent first, cap 30.
pub fn est_warm_uids(store: &Store, now: i64) -> Vec<i64> {
    let rows: Vec<(i64, Option<String>)> = store.query_map(
        "SELECT user_id,MAX(last_seen_at) FROM sessions \
         WHERE last_seen_at IS NOT NULL GROUP BY user_id", &[],
        |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Option<String>>(1)?)));
    let mut recent: Vec<(f64, i64)> = Vec::new();
    for (uid, last_seen) in rows {
        if let Some(ts) = last_seen.as_deref()
            .and_then(crate::auth::parse_iso) {
            let age = now as f64 - ts;
            if age <= 7.0 * 86400.0 { recent.push((age, uid)); }
        }
    }
    recent.sort_by(|a, b| a.0.partial_cmp(&b.0)
        .unwrap_or(std::cmp::Ordering::Equal));
    recent.into_iter().take(30).map(|(_, uid)| uid).collect()
}

/// _est_warm_once.
pub fn est_warm_once(st: &AppState, now: i64) -> Value {
    if !in_trading_window(now) {
        return json!({"warmed": 0, "skipped": 0, "users": 0});
    }
    let uids = est_warm_uids(&st.store, now);
    let (mut warmed, mut skipped) = (0usize, 0usize);
    for (i, uid) in uids.iter().enumerate() {
        if i > 0 && i % 5 == 0 {
            std::thread::sleep(Duration::from_secs(2));
        }
        if st.est_running.lock().unwrap().contains(uid) {
            skipped += 1;
            continue;
        }
        let fresh = st.est_cache.lock().unwrap().get(uid)
            .map(|(at, _)| now - at <= 30).unwrap_or(false);
        if fresh {
            skipped += 1;
            continue;
        }
        crate::refresh_estimates_now(st, *uid);
        warmed += 1;
    }
    json!({"warmed": warmed, "skipped": skipped, "users": uids.len()})
}

// ---------- rank flow-board warm ----------
/// Seconds until next HH:07 CN (+0-120s jitter), min 60 (Python).
pub fn rank_warm_delay(now: i64) -> i64 {
    let now_cn = cn(now);
    let mut nxt = DateTime { date: now_cn.date, hour: now_cn.hour,
                             min: 7, sec: 0 };
    // Python: (now + 1h).replace(minute=7) — always next hour's :07
    let nxt_epoch = epoch_at(nxt, 8) + 3600;
    nxt = cn(nxt_epoch);
    let _ = nxt;
    let delay = nxt_epoch - now + jitter_ms(now as u64, 120) as i64;
    delay.max(60)
}

// ---------- prune / bounded caches ----------
/// _prune_memory_caches + store caches: caps far above working set;
/// est/series entries older than 1h drop hourly.
pub fn prune_memory_caches(st: &AppState, now: i64) {
    {
        let mut c = st.est_cache.lock().unwrap();
        c.retain(|_, (at, _)| now - *at <= 3600);
        while c.len() > 256 {
            let oldest = c.iter().min_by_key(|(_, (at, _))| *at)
                .map(|(k, _)| *k);
            match oldest { Some(k) => { c.remove(&k); } None => break }
        }
    }
    {
        let mut c = st.series_cache.lock().unwrap();
        c.retain(|_, (at, _)| now - *at <= 3600);
        while c.len() > 256 {
            let oldest = c.iter().min_by_key(|(_, (at, _))| *at)
                .map(|(k, _)| *k);
            match oldest { Some(k) => { c.remove(&k); } None => break }
        }
    }
    let caches = &st.store.caches;
    caches.quotes.lock().unwrap().trim(5000);
    caches.market_map.lock().unwrap().trim(1024);
    caches.bk.lock().unwrap().trim(1024);
    caches.bk_today.lock().unwrap().trim(1024);
    caches.bk_last.lock().unwrap().trim(1024);
    caches.bk_last_fail_at.lock().unwrap().trim(1024);
    caches.bk_fail_at.lock().unwrap().trim(1024);
    caches.ftype.lock().unwrap().trim(4096);
    caches.holdings.lock().unwrap().trim(1024);
    caches.industry.lock().unwrap().trim(4096);
    caches.nav.lock().unwrap().trim(4096);
    caches.benchmark.lock().unwrap().trim(1024);
    caches.benchmark_fail_at.lock().unwrap().trim(1024);
    caches.feeder_index.lock().unwrap().trim(1024);
    caches.em_secid.lock().unwrap().trim(4096);
    caches.stock_position.lock().unwrap().trim(1024);
    caches.trends.lock().unwrap().trim(4096);
    caches.secid_fail_at.lock().unwrap().trim(4096);
    caches.us_prefix.lock().unwrap().trim(1024);
    // expired failure backoffs are dead weight
    caches.trends_fail_until.lock().unwrap()
        .retain(|_, until| *until > now as f64);
}

/// _maybe_prune_trends_cache: hourly gate; memory trim + trends rows
/// older than 30 days. Returns pruned rows when it ran.
pub fn maybe_prune(st: &AppState, now: i64) -> Option<i64> {
    {
        let mut last = st.store.bg.last_prune_at.lock().unwrap();
        if now as f64 - *last < 3600.0 { return None; }
        *last = now as f64;
    }
    prune_memory_caches(st, now);
    let cutoff = cn(now).date.add(-30).iso();
    Some(st.store.writer.prune_trends(&cutoff))
}

// ---------- loops ----------
fn loop_thread<F>(name: &'static str, st: AppState, initial_delay: u64,
                  mut cycle: F)
where F: FnMut(&AppState, i64) -> i64 + Send + 'static {
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(initial_delay));
        loop {
            let started = now_epoch();
            let interval = match std::panic::catch_unwind(
                std::panic::AssertUnwindSafe(|| cycle(&st, started))) {
                Ok(v) => v,
                Err(_) => {
                    st.store.writer.log_error(name, "worker panic",
                                              now_epoch() as f64);
                    st.store.bg.wstat(name, Some(now_epoch() as f64),
                        Some("failed: panic".into()), None);
                    60
                }
            };
            st.store.bg.wstat(name, None, None,
                              Some((now_epoch() + interval) as f64));
            std::thread::sleep(Duration::from_secs(interval.max(1) as u64));
        }
    });
}

/// Seconds until the next of today's/tomorrow's CST slots.
pub fn next_daily_slot_delay(now: i64, slots: &[(u32, u32)]) -> i64 {
    let t = cn(now);
    let mut best = i64::MAX;
    for day_off in [0i64, 1] {
        for (h, m) in slots {
            let slot = epoch_at(DateTime {
                date: t.date.add(day_off), hour: *h, min: *m, sec: 0 }, 8);
            if slot > now { best = best.min(slot - now); }
        }
    }
    if best == i64::MAX { 3600 } else { best.max(60) }
}

/// Spawn all background loops. Caller gates on FUND_BG_ENABLE.
/// Write actions no-op with FUND_WRITE_ENABLE off (DbWriter) and
/// upstream calls fail closed with FUND_UPSTREAM_ENABLE off; the
/// backup loop additionally checks write_enabled (file writes).
pub fn spawn_all(st: AppState) {
    // quote warm: 40s trading / 300s off
    loop_thread("quote_warm", st.clone(),
        5 + jitter_ms(now_epoch() as u64, 5000) / 1000,
        |st, now| {
            match std::panic::catch_unwind(
                std::panic::AssertUnwindSafe(|| quote_warm_once(st, now))) {
                Ok(_) => {}
                Err(_) => {
                    st.store.writer.log_error("quote-warm", "panic",
                                              now_epoch() as f64);
                    st.store.bg.wstat("quote_warm",
                        Some(now_epoch() as f64),
                        Some("failed: panic".into()), None);
                }
            }
            if in_trading_window(now_epoch()) { 40 } else { 300 }
        });
    // trends rotation: 60s tick trading (net of slice duration) / 900 off
    loop_thread("trends_warm", st.clone(),
        10 + jitter_ms(now_epoch() as u64 + 1, 10000) / 1000,
        |st, now| {
            let started = now_epoch();
            let _ = trends_warm_once(st, now);
            if in_trading_window(now_epoch()) {
                (TRENDS_ROTATION_TICK - (now_epoch() - started)).max(5)
            } else { 900 }
        });
    // estimates warm: 50s trading / 300s off
    loop_thread("est_warm", st.clone(),
        15 + jitter_ms(now_epoch() as u64 + 2, 5000) / 1000,
        |st, now| {
            let res = est_warm_once(st, now);
            st.store.bg.wstat("est_warm", Some(now_epoch() as f64),
                Some(format!("warmed {} of {} active users ({} skipped)",
                    res["warmed"], res["users"], res["skipped"])), None);
            if in_trading_window(now_epoch()) { 50 } else { 300 }
        });
    // rank boards (returns/vol/qdii/flow): hourly at :07
    loop_thread("rank_warm", st.clone(),
        5 + jitter_ms(now_epoch() as u64 + 3, 10000) / 1000,
        |st, now| {
            let _ = crate::rank::rank_warm_all_once(&st.store, now);
            let delay = rank_warm_delay(now_epoch());
            st.store.bg.wstat("rank_warm", Some(now_epoch() as f64),
                Some("hourly board check done".into()),
                Some((now_epoch() + delay) as f64));
            delay
        });
    // beta daily recalibration: after 15:35 CST, once per day
    loop_thread("beta", st.clone(),
        30 + jitter_ms(now_epoch() as u64 + 4, 60000) / 1000,
        |st, now| {
            let t = cn(now);
            let today = t.date.iso();
            let done = st.store.bg.beta_last_daily.lock().unwrap()
                .as_deref() == Some(today.as_str());
            if !done && (t.hour, t.min) >= (15, 35) {
                crate::beta::beta_daily_once(&st.store, now);
                *st.store.bg.beta_last_daily.lock().unwrap() =
                    Some(today);
            }
            600
        });
    // beta expired-marker backfill
    loop_thread("beta_backfill", st.clone(), 45, |st, now| {
        let stats = crate::beta::beta_backfill_once(
            &st.store, crate::beta::BACKFILL_BATCH, now);
        let remaining = stats["remaining"].as_u64().unwrap_or(0);
        let processed = stats["processed"].as_u64().unwrap_or(0);
        if remaining == 0 { 3600 } else if processed == 0 { 300 }
        else { 5 }
    });
    // prewarm queue
    if crate::rank::prewarm_enabled() {
        loop_thread("prewarm", st.clone(),
            20 + jitter_ms(now_epoch() as u64 + 5, 10000) / 1000,
            |st, now| {
                let interval = (60.0 / crate::rank::prewarm_per_min())
                    .max(1.0);
                let paused_until =
                    *st.store.bg.prewarm_paused_until.lock().unwrap();
                if now as f64 >= paused_until {
                    let counts = crate::rank::prewarm_counts(&st.store);
                    let total = counts["total"].as_i64().unwrap_or(0);
                    // pool sync: 60s when queue empty else 600s
                    static LAST_SYNC: std::sync::Mutex<i64> =
                        std::sync::Mutex::new(0);
                    let mut last = LAST_SYNC.lock().unwrap();
                    if now - *last >= if total == 0 { 60 } else { 600 } {
                        *last = now;
                        drop(last);
                        crate::rank::prewarm_sync_pool(&st.store, now);
                    } else { drop(last); }
                    match crate::rank::prewarm_next_code(&st.store, now) {
                        Some(code) => crate::rank::prewarm_one_guarded(
                            &st.store, &code, now_epoch()),
                        None => st.store.bg.wstat("prewarm",
                            Some(now as f64),
                            Some("queue empty / all in backoff".into()),
                            None),
                    }
                }
                let jitter = 0.9 + (jitter_ms(now as u64, 200) as f64)
                    / 1000.0;
                (interval * jitter) as i64
            });
    } else {
        st.store.bg.wstat("prewarm", Some(now_epoch() as f64),
                          Some("disabled".into()), None);
    }
    // daily backup 01:00 CST (+ initial when none); write-gated
    loop_thread("backup", st.clone(), 15, |st, now| {
        if st.write_enabled {
            let existing = crate::misc_api::list_backups(st);
            let t = cn(now);
            let due_daily = (t.hour, t.min) >= (1, 0)
                && !existing.iter().any(|b| {
                    b["kind"].as_str() == Some("auto")
                        && b["created_at"].as_str()
                            .map(|c| c.starts_with(&t.date.iso()))
                            .unwrap_or(false)
                });
            if existing.is_empty() || due_daily {
                let kind = if existing.is_empty() { "auto" } else { "auto" };
                match crate::misc_api::make_backup(st, kind, now) {
                    Ok(entry) => st.store.bg.wstat("backup",
                        Some(now as f64),
                        Some(format!("{} backup {}",
                            if existing.is_empty() { "initial" }
                            else { "daily" },
                            entry["name"].as_str().unwrap_or(""))),
                        None),
                    Err(e) => {
                        st.store.writer.log_error("backup",
                            &format!("auto backup failed: {e}"),
                            now as f64);
                        st.store.bg.wstat("backup", Some(now as f64),
                            Some(format!("failed: {e}")), None);
                    }
                }
            }
        }
        // sleep until next 01:00 CST
        let t = cn(now_epoch());
        let mut slot = epoch_at(DateTime { date: t.date, hour: 1,
                                           min: 0, sec: 0 }, 8);
        if slot <= now_epoch() { slot += 86400; }
        (slot - now_epoch()).max(60)
    });
    // ETF flow pipeline 08:30/18:30/21:00 CST (+ catch-up at start)
    loop_thread("etf_flow", st.clone(),
        20 + jitter_ms(now_epoch() as u64 + 6, 5000) / 1000,
        |st, now| {
            let out = crate::market::etf_flow_once(
                &st.store, &st.base_dir, now);
            let latest = &out["latest"];
            st.store.bg.wstat("etf_flow", Some(now as f64),
                Some(format!("latest {} coverage {}/20 state {}",
                    latest["date"].as_str().unwrap_or("-"),
                    latest["coverage"].as_i64().unwrap_or(0),
                    latest["state"].as_str().unwrap_or("-"))), None);
            next_daily_slot_delay(now_epoch(), &[(8, 30), (18, 30),
                                                 (21, 0)])
        });
    // barometer 16:30 trading days (run_once gates on UPSTREAM+WRITE)
    loop_thread("barometer", st.clone(),
        25 + jitter_ms(now_epoch() as u64 + 7, 5000) / 1000,
        |st, now| {
            crate::barometer::maybe_import_legacy(&st.store, now);
            let today = cn(now).date.iso();
            let due = crate::barometer::due(now,
                crate::barometer::has_date(&st.store, &today),
                crate::barometer::table_empty(&st.store));
            if due {
                match crate::barometer::run_once(&st.store, now) {
                    Ok(_) => st.store.bg.wstat("barometer",
                        Some(now as f64), Some("collected".into()), None),
                    Err(e) => {
                        st.store.writer.log_error("barometer", &e,
                                                  now as f64);
                        st.store.bg.wstat("barometer", Some(now as f64),
                            Some(format!("failed: {e}")), None);
                    }
                }
            }
            (crate::barometer::next_slot(now_epoch()) - now_epoch())
                .max(60)
        });
    // sector themes (fund_theme/stock_theme refresh)
    if std::env::var("SECTOR_THEMES_ENABLED")
        .map(|v| v.trim() != "0").unwrap_or(true) {
        loop_thread("sector_themes", st.clone(),
            30 + jitter_ms(now_epoch() as u64 + 8, 5000) / 1000,
            |st, now| {
                crate::market::ensure_sector_tables(&st.store, now);
                let stats = crate::market::sector_backfill_once(
                    &st.store, 300, now);
                st.store.bg.wstat("sector_themes", Some(now as f64),
                    Some(format!(
                        "f10_ok={} f10_fail={} f10_retry={} remaining={} funds={}",
                        stats["f10_ok"], stats["f10_fail"],
                        stats["f10_retry"], stats["remaining"],
                        stats["funds"])), None);
                let remaining = stats["remaining"].as_u64().unwrap_or(0);
                let attempted = stats["f10_ok"].as_u64().unwrap_or(0)
                    + stats["f10_fail"].as_u64().unwrap_or(0)
                    + stats["f10_retry"].as_u64().unwrap_or(0);
                if remaining == 0 { 6 * 3600 }
                else if attempted == 0 { 300 } else { 60 }
            });
    } else {
        st.store.bg.wstat("sector_themes", Some(now_epoch() as f64),
                          Some("disabled".into()), None);
    }
    // bk index prewarm: keep sector-overview / estimates bk cache
    // hot so requests never pay the 39-bk cold sweep. Gentle
    // cadence (10jqka IP-bans bursts): 120s sleep trading against
    // the 300s positive TTL, 600s off-hours / when fully banned.
    // Cold fill budget 120s in background.
    loop_thread("bk_warm", st.clone(), 3, |st, now| {
        let _ = now;
        if !st.store.client.enabled() {
            st.store.bg.wstat("bk_warm", Some(now_epoch() as f64),
                Some("upstream disabled".into()), None);
            return 300;
        }
        let codes = crate::market::sector_bk_codes(&st.store);
        let got = st.store.bk_many(&codes, 120.0);
        let ok = got.values().filter(|v| v.is_some()).count();
        st.store.bg.wstat("bk_warm", Some(now_epoch() as f64),
            Some(format!("bk {ok}/{} cached", codes.len())), None);
        if ok == 0 {
            // 10jqka IP-ban territory: stop poking it for 10 min
            // so the ban can lift; breaker + negative cache pace
            // the request path meanwhile
            return 600;
        }
        if ok < codes.len() {
            // partial fill (ban lifting): retry before the 120s
            // negative TTL expires so requests do not pay the
            // synchronous sweep
            return 90;
        }
        if in_trading_window(now_epoch()) { 120 } else { 600 }
    });
    // market CN turnover refresh after 15:30 CST
    loop_thread("market_cn_refresh", st, 15, |st, now| {
        let t = cn(now);
        if (t.hour, t.min) >= (15, 30) {
            let ok = crate::market::market_cn_refresh_once(
                &st.store, &st.base_dir, now);
            st.store.bg.wstat("market_cn_refresh", Some(now as f64),
                Some(if ok { "series current".into() }
                     else { "upstream down, retrying".into() }), None);
            if ok {
                return next_daily_slot_delay(now_epoch(), &[(15, 30)]);
            }
            return 900;
        }
        next_daily_slot_delay(now, &[(15, 30)])
    });
    eprintln!("[bg] workers spawned (quote/trends/est/rank/beta/prewarm/backup/etf/barometer/sector/market-cn)");
}

/// _warm_fund_trends: one newly added fund's holdings trends.
pub fn warm_fund_trends(store: &Store, code: &str, now: i64) {
    let hold = store.holdings_for(code, now);
    let mmap = store.market_map_for(code, now);
    let date_str = cn(now).date.iso();
    for h in hold.holdings.iter().filter(|h| h.weight != 0.0) {
        store.holding_trends(h, mmap.as_ref(), &date_str, now);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    fn epoch_cn(y: i64, mo: u32, d: u32, h: u32, mi: u32) -> i64 {
        epoch_at(DateTime { date: Date { y, m: mo, d },
                            hour: h, min: mi, sec: 0 }, 8)
    }

    #[test]
    fn beta_slot_cap_and_peak_gate() {
        let bg = Arc::new(BgState::new(true));
        let s1 = bg.acquire_beta_slot();
        let s2 = bg.acquire_beta_slot();
        // third acquire blocks until a slot frees
        let bg2 = bg.clone();
        let (tx, rx) = std::sync::mpsc::channel();
        let h = std::thread::spawn(move || {
            let _s = bg2.acquire_beta_slot();
            tx.send(()).unwrap();
        });
        assert!(rx.recv_timeout(Duration::from_millis(100)).is_err());
        drop(s1);
        rx.recv_timeout(Duration::from_secs(5)).unwrap();
        h.join().unwrap();
        drop(s2);
        // peak gate is exclusive
        let g = bg.peak_gate.lock().unwrap();
        assert!(bg.peak_gate.try_lock().is_err());
        drop(g);
        assert!(bg.peak_gate.try_lock().is_ok());
        // barometer platforms serial: peak fetch concurrency = max cap
        let max = crate::baro_pipeline::PLATFORM_WORKERS.iter()
            .map(|(_, w)| *w).max().unwrap();
        assert!(max <= 4, "peak barometer concurrency {max} > 4");
    }

    #[test]
    fn rotation_slice_strides() {
        let pool: Vec<i64> = (0..32).collect();
        assert_eq!(rotation_slice(&pool, 0), vec![0, 15, 30]);
        assert_eq!(rotation_slice(&pool, 1), vec![1, 16, 31]);
        assert_eq!(rotation_slice(&pool, 15), vec![0, 15, 30]);
        // full cycle covers every entry exactly once
        let mut all: Vec<i64> = (0..15)
            .flat_map(|c| rotation_slice(&pool, c)).collect();
        all.sort();
        assert_eq!(all, pool);
    }

    #[test]
    fn rotation_session_filter() {
        // 2026-12-24 Thu 10:00 CN: A/HK/JP/KR/TW active, US closed
        let t = epoch_cn(2026, 12, 24, 10, 0);
        assert!(rotation_market_active(Some("A"), t));
        assert!(rotation_market_active(Some("HK"), t));
        assert!(rotation_market_active(Some("JP"), t));
        assert!(rotation_market_active(Some("US"), t) == false);
        assert!(rotation_market_active(None, t)); // fail open
        // 16:40 CN: A grace over (990=16:30), HK same
        let t2 = epoch_cn(2026, 12, 24, 16, 40);
        assert!(!rotation_market_active(Some("A"), t2));
        // 23:00 CN winter = 10:00 ET: US active, A closed
        let t3 = epoch_cn(2026, 12, 24, 23, 0);
        assert!(rotation_market_active(Some("US"), t3));
        assert!(!rotation_market_active(Some("A"), t3));
        // HK half day 2026-12-24: HK rotation stops after the
        // 12:00 close + 30min grace; A rotation unaffected.
        assert!(rotation_market_active(
            Some("HK"), epoch_cn(2026, 12, 24, 12, 20)));
        assert!(!rotation_market_active(
            Some("HK"), epoch_cn(2026, 12, 24, 13, 0)));
        assert!(rotation_market_active(
            Some("A"), epoch_cn(2026, 12, 24, 13, 0)));
        assert!(rotation_market_active(
            Some("HK"), epoch_cn(2026, 12, 23, 13, 0)));
        // weekend: all closed except unknown
        let sat = epoch_cn(2026, 12, 26, 10, 0);
        assert!(!rotation_market_active(Some("A"), sat));
        assert!(!rotation_market_active(Some("HK"), sat));
        assert_eq!(secid_market("116.00700"), Some("HK"));
        assert_eq!(secid_market("176.7203"), Some("JP"));
        assert_eq!(holding_market("600519", None, None), Some("A"));
        assert_eq!(holding_market("00700", None, None), Some("HK"));
        assert_eq!(holding_market("NVDA", None, None), Some("US"));
        assert_eq!(holding_market("7203", None, Some("JP")), Some("JP"));
    }

    #[test]
    fn minute_bucket_dedupe_and_write() {
        // temp DB + writer on, upstream off; fixed CN trading time
        let path = std::env::temp_dir().join(format!(
            "fund-workers-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let path = path.to_string_lossy().to_string();
        let store = Store {
            db_path: Arc::new(path.clone()),
            client: Arc::new(crate::upstream::UpstreamClient::from_env()),
            caches: Arc::new(crate::store::Caches::default()),
            writer: Arc::new(crate::writeback::DbWriter::new(&path, true)),
            bg: Arc::new(BgState::new(true)),
        };
        if store.client.enabled() { return; } // shadow default off
        // seed schema + an old point for prune check
        store.writer.minute_points(&[("000001".into(), 1000, 9.9)]);
        let now = epoch_cn(2026, 12, 24, 10, 7) + 30; // Thu 10:07:30 CN
        let mut quotes = HashMap::new();
        quotes.insert("sh600519".to_string(),
                      Quote::simple(2.0, Some("2026-12-24 10:07:00")));
        let per_fund = vec![PerFund {
            code: "000001".into(), name: "测试基金".into(),
            holdings: vec![Holding::new("600519", "茅台", 50.0)],
            syms: vec![Some("sh600519".into())],
            source: Some("jjcc".into()),
            report_date: Some("2026-09-30".into()),
            index_secid: None,
        }];
        // 50% weight * 2% = 1.0, no beta/theme/stock_position rows
        assert_eq!(record_minute_points(&store, &per_fund, &quotes, now), 1);
        // same bucket again: deduped
        assert_eq!(record_minute_points(&store, &per_fund, &quotes, now + 10), 0);
        // next minute records again
        assert_eq!(record_minute_points(&store, &per_fund, &quotes, now + 60), 1);
        let conn = rusqlite::Connection::open_with_flags(
            &path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
        let rows: Vec<(i64, f64)> = conn.prepare(
            "SELECT ts,est_pct FROM fund_minute_points ORDER BY ts")
            .unwrap().query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
            .unwrap().flatten().collect();
        // old point pruned (>5d), two bucket points at 1.0
        assert_eq!(rows.len(), 2);
        assert!(rows.iter().all(|(_, v)| *v == 1.0));
        assert_eq!(rows[1].0 - rows[0].0, 60);
        // pre-open: no candidate, bucket still advances, nothing written
        let pre = epoch_cn(2026, 12, 25, 8, 0);
        assert_eq!(record_minute_points(&store, &per_fund, &quotes, pre), 0);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn hk_half_day_recorder() {
        // 2026-12-24 HK half day: HK-dominant fund records in the
        // morning, nothing at/after 12:00; A fund records all day.
        let path = std::env::temp_dir().join(format!(
            "fund-workers-hkhalf-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let path = path.to_string_lossy().to_string();
        let store = Store {
            db_path: Arc::new(path.clone()),
            client: Arc::new(crate::upstream::UpstreamClient::from_env()),
            caches: Arc::new(crate::store::Caches::default()),
            writer: Arc::new(crate::writeback::DbWriter::new(&path, true)),
            bg: Arc::new(BgState::new(true)),
        };
        if store.client.enabled() { return; }
        let mut quotes = HashMap::new();
        quotes.insert("hk00700".to_string(),
                      Quote::simple(1.68, Some("2026-12-24 11:59:00")));
        quotes.insert("sh600519".to_string(),
                      Quote::simple(2.0, Some("2026-12-24 13:00:00")));
        let hk_fund = PerFund {
            code: "006810".into(), name: "港股基金".into(),
            holdings: vec![Holding::new("00700", "腾讯", 50.0)],
            syms: vec![Some("hk00700".into())],
            source: Some("jjcc".into()),
            report_date: Some("2026-09-30".into()),
            index_secid: None,
        };
        let a_fund = PerFund {
            code: "000001".into(), name: "A基金".into(),
            holdings: vec![Holding::new("600519", "茅台", 50.0)],
            syms: vec![Some("sh600519".into())],
            source: Some("jjcc".into()),
            report_date: Some("2026-09-30".into()),
            index_secid: None,
        };
        let per_fund = vec![hk_fund, a_fund];
        // 11:59 morning: HK trading, A at lunch -> 1 (HK).
        assert_eq!(record_minute_points(
            &store, &per_fund, &quotes,
            epoch_cn(2026, 12, 24, 11, 59)), 1);
        // 13:00 half-day afternoon: HK closed, A trading -> 1 (A).
        assert_eq!(record_minute_points(
            &store, &per_fund, &quotes,
            epoch_cn(2026, 12, 24, 13, 0)), 1);
        let own = store.own_minute_points(
            &["006810".to_string(), "000001".to_string()], 0);
        assert_eq!(own["006810"].len(), 1);
        assert_eq!(own["006810"][0].0, epoch_cn(2026, 12, 24, 11, 59));
        assert_eq!(own["000001"].len(), 1);
        assert_eq!(own["000001"][0].0, epoch_cn(2026, 12, 24, 13, 0));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn rank_delay_next_hour_07() {
        let t = epoch_cn(2026, 12, 24, 10, 30);
        let delay = rank_warm_delay(t);
        // next 11:07 + jitter 0..120
        assert!((37 * 60..=37 * 60 + 120).contains(&delay), "{delay}");
        let t2 = epoch_cn(2026, 12, 24, 10, 3);
        let delay2 = rank_warm_delay(t2);
        assert!((64 * 60..=64 * 60 + 120).contains(&delay2), "{delay2}");
    }
    fn test_state(tag: &str) -> (AppState, String) {
        let path = std::env::temp_dir().join(format!(
            "fund-workers-{tag}-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let path = path.to_string_lossy().to_string();
        let store = Arc::new(Store {
            db_path: Arc::new(path.clone()),
            client: Arc::new(crate::upstream::UpstreamClient::from_env()),
            caches: Arc::new(crate::store::Caches::default()),
            writer: Arc::new(crate::writeback::DbWriter::new(&path, true)),
            bg: Arc::new(BgState::new(true)),
        });
        let st = AppState {
            db_path: Arc::new(path.clone()),
            static_dir: Arc::new("static".into()),
            email_auth: false,
            write_enabled: true,
            feedback_dir: Arc::new("feedback_shots".into()),
            base_dir: Arc::new(".".into()),
            store,
            est_cache: Arc::new(Mutex::new(HashMap::new())),
            series_cache: Arc::new(Mutex::new(HashMap::new())),
            est_running: Arc::new(Mutex::new(HashSet::new())),
            series_running: Arc::new(Mutex::new(HashSet::new())),
            bg_enabled: true,
            admin_stats_cache: Arc::new(Mutex::new(None)),
            board_cache: Arc::new(Mutex::new(HashMap::new())),
            compute_gate: Arc::new((Mutex::new(0),
                                     std::sync::Condvar::new())),
        };
        (st, path)
    }

    #[test]
    fn trends_rotation_excluded_dedupe() {
        let (st, path) = test_state("rot");
        if st.store.client.enabled() { return; }
        let now = epoch_cn(2026, 12, 24, 10, 0); // Thu CN morning
        // seed schema via writer, then rows
        st.store.writer.fund_type("000001", "混合型", now as f64);
        let conn = rusqlite::Connection::open(&path).unwrap();
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS user_funds(\
               id INTEGER PRIMARY KEY, user_id INTEGER, fund_code TEXT,\
               fund_name TEXT, sort_order INTEGER DEFAULT 0,\
               created_at TEXT, category TEXT DEFAULT '');\
             CREATE TABLE IF NOT EXISTS user_holdings(\
               id INTEGER PRIMARY KEY, user_id INTEGER, fund_code TEXT);\
             CREATE TABLE IF NOT EXISTS sessions(\
               token TEXT PRIMARY KEY, user_id INTEGER,\
               created_at TEXT, last_seen_at TEXT, last_ip TEXT);")
            .unwrap();
        for (code, name) in [("000001", "基金甲"), ("000002", "基金乙"),
                             ("000003", "沪深300ETF联接")] {
            conn.execute(
                "INSERT INTO user_funds(user_id,fund_code,fund_name,\
                 created_at) VALUES(1,?1,?2,'2026-01-01')",
                rusqlite::params![code, name]).unwrap();
        }
        let hold = |items: &[(&str, &str, f64)]| {
            serde_json::to_string(&items.iter()
                .map(|(c, n, w)| Holding::new(c, n, *w))
                .collect::<Vec<_>>()).unwrap()
        };
        // 甲: A active + convertible excluded + US off-session
        // 乙: same US code again (dedupe) ; 联接: empty -> feeder
        for (code, json) in [
            ("000001", hold(&[("600519", "茅台", 50.0),
                              ("113001", "转债", 10.0),
                              ("NVDA", "英伟达", 10.0)])),
            ("000002", hold(&[("NVDA", "英伟达", 20.0)])),
            ("000003", hold(&[])),
        ] {
            conn.execute(
                "INSERT INTO holdings_cache(fund_code,holdings_json,\
                 report_label,report_date,source,fetched_at) \
                 VALUES(?1,?2,'2026年3季度','2026-09-30','jjcc',?3)",
                rusqlite::params![code, json, now as f64]).unwrap();
            conn.execute(
                "INSERT INTO fund_market_map_cache(fund_code,map_json,\
                 fetched_at) VALUES(?1,'{}',?2)",
                rusqlite::params![code, now as f64]).unwrap();
        }
        conn.execute(
            "INSERT INTO fund_index_map(fund_code,index_name,secid,\
             fetched_at) VALUES('000003','沪深300指数','1.000300',?1)",
            [now as f64]).unwrap();
        drop(conn);
        let res = trends_warm_once(&st, now);
        assert_eq!(res["skipped"], false);
        assert_eq!(res["funds"], 3);
        // pool = 1 holding + 14 bond-proxy secids + 1 feeder index
        assert_eq!(res["total_secids"], 16);
        assert_eq!(res["excluded_no_minute"], 1); // 113001 convertible
        assert_eq!(res["excluded_off_session"], 1); // NVDA once, deduped
        assert_eq!(res["slice"], 0);
        assert_eq!(res["secids"], 2); // pool[0], pool[15]
        let res2 = trends_warm_once(&st, now + 60);
        assert_eq!(res2["slice"], 1);
        // outside trading window skips upstream entirely
        let night = epoch_cn(2026, 12, 24, 18, 0);
        // 18:00 CN winter: CN closed, US not yet (05:00 ET) -> skipped
        let res3 = trends_warm_once(&st, night);
        assert_eq!(res3["skipped"], true);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn prune_and_cache_caps() {
        let (st, path) = test_state("prune");
        let now = epoch_cn(2026, 12, 24, 10, 0);
        let tr = crate::fetchers::Trends {
            pre_close: Some(100.0), points: vec![(now, 101.0)] };
        st.store.writer.trends("1.600519", "2026-11-01", &tr, 1.0);
        st.store.writer.trends("1.600519", "2026-12-24", &tr, 2.0);
        // est cache: 300 fresh + 1 expired (>1h)
        {
            let mut c = st.est_cache.lock().unwrap();
            for uid in 0..300 {
                c.insert(uid, (now - uid, json!({})));
            }
            c.insert(9999, (now - 7200, json!({})));
        }
        // market_map / bk / quotes over cap
        {
            let mut c = st.store.caches.market_map.lock().unwrap();
            for i in 0..1100 {
                c.insert(format!("{i:06}"), (Some(HashMap::new()), now as f64));
            }
        }
        {
            let mut c = st.store.caches.bk.lock().unwrap();
            for i in 0..1100 {
                c.insert(format!("{i:06}"), (now as f64, None));
            }
        }
        let mut quotes = HashMap::new();
        for i in 0..5100 {
            quotes.insert(format!("sh{i:06}"), Quote::simple(1.0, None));
        }
        st.store.seed_quotes(quotes, now);
        // first prune runs (hourly gate from 0), deletes 30d+ trends row
        assert_eq!(maybe_prune(&st, now), Some(1));
        assert_eq!(st.est_cache.lock().unwrap().len(), 256);
        assert!(!st.est_cache.lock().unwrap().contains_key(&9999));
        assert_eq!(st.store.caches.market_map.lock().unwrap().len(), 1024);
        assert_eq!(st.store.caches.bk.lock().unwrap().len(), 1024);
        assert_eq!(st.store.caches.quotes.lock().unwrap().quotes.len(), 5000);
        // hourly gate: second call within the hour is a no-op
        assert_eq!(maybe_prune(&st, now + 600), None);
        assert_eq!(maybe_prune(&st, now + 3600), Some(0));
        let _ = std::fs::remove_file(&path);
    }
}
