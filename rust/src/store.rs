//! DB-cache reads + input assembly for estimates/series. Fetch results
//! write back to the shared DB through writeback::DbWriter when
//! FUND_WRITE_ENABLE=1 (Python fetch_* upsert口径); shadow default
//! keeps them in bounded in-memory caches only, DB stays read-only.
use crate::bond::*;
use crate::curve::*;
use crate::estimates::*;
use crate::fetchers::*;
use crate::quotes::*;
use crate::timeutil::*;
use crate::upstream::UpstreamClient;
use crate::workers::BgState;
use crate::writeback::DbWriter;
use rusqlite::Connection;
use serde_json::Value;
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{Arc, Mutex};

pub(crate) fn now_f64() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// FIFO-bounded map mirroring Python dict + _cache_put/_trim_cache:
/// re-inserting a key moves it to the newest end; trim drops oldest.
pub struct BoundedMap<V> {
    map: HashMap<String, V>,
    order: VecDeque<String>,
}
impl<V> Default for BoundedMap<V> {
    fn default() -> Self { BoundedMap { map: HashMap::new(), order: VecDeque::new() } }
}
impl<V> BoundedMap<V> {
    pub fn get(&self, k: &str) -> Option<&V> { self.map.get(k) }
    pub fn contains_key(&self, k: &str) -> bool { self.map.contains_key(k) }
    pub fn len(&self) -> usize { self.map.len() }
    pub fn is_empty(&self) -> bool { self.map.is_empty() }
    pub fn insert(&mut self, k: String, v: V) {
        if self.map.insert(k.clone(), v).is_some() {
            self.order.retain(|x| x != &k);
        }
        self.order.push_back(k);
    }
    pub fn remove(&mut self, k: &str) -> Option<V> {
        self.order.retain(|x| x != k);
        self.map.remove(k)
    }
    pub fn trim(&mut self, cap: usize) {
        while self.map.len() > cap {
            match self.order.pop_front() {
                Some(old) => { self.map.remove(&old); }
                None => break,
            }
        }
    }
    pub fn retain(&mut self, mut f: impl FnMut(&str, &V) -> bool) {
        let drop_keys: Vec<String> = self.map.iter()
            .filter(|(k, v)| !f(k, v)).map(|(k, _)| k.clone()).collect();
        for k in drop_keys { self.remove(&k); }
    }
}

pub struct Caches {
    pub quotes: Mutex<QuoteCache>,
    pub quote_refresh_lock: Mutex<()>,
    pub quote_bg_running: Mutex<bool>,
    pub trends: Mutex<BoundedMap<(f64, Option<Trends>)>>, // secid|date
    pub trends_fail_until: Mutex<BoundedMap<f64>>,
    pub bk: Mutex<BoundedMap<(f64, Option<BkIndex>)>>,
    pub bk_today: Mutex<BoundedMap<(f64, Option<(String, f64, String)>)>>,
    pub bk_last: Mutex<BoundedMap<(String, Vec<(String, f64)>)>>, // cn date, rows
    pub bk_last_fail_at: Mutex<BoundedMap<f64>>,
    pub bk_fail_at: Mutex<BoundedMap<f64>>,
    pub bk_inflight: Mutex<HashSet<String>>,
    pub bk_spawn_running: Mutex<usize>,
    pub nav: Mutex<BoundedMap<Nav>>,
    pub holdings: Mutex<BoundedMap<(HoldingsPayload, f64)>>, // memo 600s
    pub ftype: Mutex<BoundedMap<(Option<String>, f64)>>, // memo 3600s
    pub benchmark: Mutex<BoundedMap<((Option<String>, Option<String>), f64)>>,
    pub benchmark_running: Mutex<HashSet<String>>,
    pub benchmark_fail_at: Mutex<BoundedMap<f64>>,
    pub feeder_index: Mutex<BoundedMap<Option<(Option<String>, Option<String>)>>>,
    pub em_secid: Mutex<BoundedMap<Option<String>>>,
    pub industry: Mutex<BoundedMap<(Option<String>, f64)>>, // memo 3600s
    pub market_map: Mutex<BoundedMap<(Option<HashMap<String, Option<String>>>, f64)>>,
    pub stock_position: Mutex<BoundedMap<(Option<f64>, f64)>>,
    pub secid_fail_at: Mutex<BoundedMap<f64>>, // holding code -> last fail
    pub trends_inflight: Mutex<HashSet<String>>, // secid|date singleflight
    pub us_prefix: Mutex<BoundedMap<String>>, // ticker -> working prefix
}
impl Default for Caches {
    fn default() -> Self {
        Caches {
            quotes: Mutex::new(QuoteCache::default()),
            quote_refresh_lock: Mutex::new(()),
            quote_bg_running: Mutex::new(false),
            trends: Mutex::new(BoundedMap::default()),
            trends_fail_until: Mutex::new(BoundedMap::default()),
            bk: Mutex::new(BoundedMap::default()),
            bk_today: Mutex::new(BoundedMap::default()),
            bk_last: Mutex::new(BoundedMap::default()),
            bk_last_fail_at: Mutex::new(BoundedMap::default()),
            bk_fail_at: Mutex::new(BoundedMap::default()),
            bk_inflight: Mutex::new(HashSet::new()),
            bk_spawn_running: Mutex::new(0),
            nav: Mutex::new(BoundedMap::default()),
            holdings: Mutex::new(BoundedMap::default()),
            ftype: Mutex::new(BoundedMap::default()),
            benchmark: Mutex::new(BoundedMap::default()),
            benchmark_running: Mutex::new(HashSet::new()),
            benchmark_fail_at: Mutex::new(BoundedMap::default()),
            feeder_index: Mutex::new(BoundedMap::default()),
            em_secid: Mutex::new(BoundedMap::default()),
            industry: Mutex::new(BoundedMap::default()),
            market_map: Mutex::new(BoundedMap::default()),
            stock_position: Mutex::new(BoundedMap::default()),
            secid_fail_at: Mutex::new(BoundedMap::default()),
            trends_inflight: Mutex::new(HashSet::new()),
            us_prefix: Mutex::new(BoundedMap::default()),
        }
    }
}
#[derive(Default)]
pub struct QuoteCache {
    pub at: f64,
    pub quotes: HashMap<String, Quote>,
    pub order: VecDeque<String>,
}
impl QuoteCache {
    fn merge(&mut self, fresh: HashMap<String, Quote>, now: f64) {
        for (k, v) in fresh {
            if self.quotes.insert(k.clone(), v).is_none() {
                self.order.push_back(k);
            } else {
                self.order.retain(|x| x != &k);
                self.order.push_back(k);
            }
        }
        while self.quotes.len() > 5000 {
            if let Some(old) = self.order.pop_front() {
                self.quotes.remove(&old);
            } else { break; }
        }
        self.at = now;
    }
    pub fn trim(&mut self, cap: usize) {
        while self.quotes.len() > cap {
            match self.order.pop_front() {
                Some(old) => { self.quotes.remove(&old); }
                None => break,
            }
        }
    }
}

impl Clone for Store {
    fn clone(&self) -> Self {
        Store { db_path: self.db_path.clone(), client: self.client.clone(),
                caches: self.caches.clone(), writer: self.writer.clone(),
                bg: self.bg.clone() }
    }
}
pub struct Store {
    pub db_path: Arc<String>,
    pub client: Arc<UpstreamClient>,
    pub caches: Arc<Caches>,
    pub writer: Arc<DbWriter>,
    pub bg: Arc<BgState>,
}
impl Store {
    pub(crate) fn conn(&self) -> Option<Connection> {
        let conn = Connection::open_with_flags(&*self.db_path,
            rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
        let _ = conn.execute_batch("PRAGMA busy_timeout=5000;");
        Some(conn)
    }
    pub(crate) fn query_map<T, F: Fn(&rusqlite::Row) -> rusqlite::Result<T>>(
        &self, sql: &str, params: &[&dyn rusqlite::ToSql], f: F) -> Vec<T> {
        let Some(conn) = self.conn() else { return Vec::new() };
        let Ok(mut stmt) = conn.prepare(sql) else { return Vec::new() };
        let Ok(rows) = stmt.query_map(params, f) else { return Vec::new() };
        rows.flatten().collect()
    }
    pub(crate) fn query_one<T, F: Fn(&rusqlite::Row) -> rusqlite::Result<T>>(
        &self, sql: &str, params: &[&dyn rusqlite::ToSql], f: F) -> Option<T> {
        self.query_map(sql, params, f).into_iter().next()
    }

    // ---------- quote cache (fetch_quotes SWR) ----------
    pub fn fetch_quotes(&self, symbols: &[String], now: i64)
        -> HashMap<String, Quote> {
        let mut symbols: Vec<String> = symbols.to_vec();
        symbols.sort(); symbols.dedup();
        if symbols.is_empty() { return HashMap::new(); }
        {
            let cache = self.caches.quotes.lock().unwrap();
            if symbols.iter().all(|s| cache.quotes.contains_key(s)) {
                let stale = now as f64 - cache.at >= QUOTE_TTL;
                let out: HashMap<String, Quote> = symbols.iter()
                    .map(|s| (s.clone(), cache.quotes[s].clone())).collect();
                drop(cache);
                if stale && self.client.enabled() {
                    self.spawn_quote_refresh(symbols, now);
                }
                return out;
            }
        }
        let _guard = self.caches.quote_refresh_lock.lock().unwrap();
        {
            let cache = self.caches.quotes.lock().unwrap();
            if symbols.iter().all(|s| cache.quotes.contains_key(s))
                && now as f64 - cache.at < QUOTE_TTL {
                return symbols.iter()
                    .map(|s| (s.clone(), cache.quotes[s].clone())).collect();
            }
        }
        if self.client.enabled() {
            let t0 = std::time::Instant::now();
            let (fresh, sina_failed) = refresh_quotes(&self.client, &symbols, now);
            let mut cache = self.caches.quotes.lock().unwrap();
            if !fresh.is_empty() || !sina_failed {
                // completion time, not fetch start: a slow batch must
                // not land already expired (QUOTE_TTL 45s)
                cache.merge(fresh, now as f64 + t0.elapsed().as_secs_f64());
            }
            symbols.iter().filter_map(|s| cache.quotes.get(s)
                .map(|q| (s.clone(), q.clone()))).collect()
        } else {
            let cache = self.caches.quotes.lock().unwrap();
            symbols.iter().filter_map(|s| cache.quotes.get(s)
                .map(|q| (s.clone(), q.clone()))).collect()
        }
    }
    fn spawn_quote_refresh(&self, symbols: Vec<String>, now: i64) {
        {
            let mut running = self.caches.quote_bg_running.lock().unwrap();
            if *running { return; }
            *running = true;
        }
        let store = self.clone();
        std::thread::spawn(move || {
            let _guard = store.caches.quote_refresh_lock.lock().unwrap();
            let t0 = std::time::Instant::now();
            let (fresh, sina_failed) = refresh_quotes(&store.client, &symbols, now);
            let mut cache = store.caches.quotes.lock().unwrap();
            if !fresh.is_empty() || !sina_failed {
                cache.merge(fresh, now as f64 + t0.elapsed().as_secs_f64());
            }
            *store.caches.quote_bg_running.lock().unwrap() = false;
        });
    }
    /// _refresh_quotes under the refresh lock (quote warm cycle):
    /// always fetches upstream when enabled, merges FIFO-capped, and
    /// returns the requested symbols present in cache afterwards.
    pub fn refresh_quotes_now(&self, symbols: &[String], now: i64)
        -> HashMap<String, Quote> {
        let mut symbols: Vec<String> = symbols.to_vec();
        symbols.sort(); symbols.dedup();
        if symbols.is_empty() { return HashMap::new(); }
        if !self.client.enabled() {
            let cache = self.caches.quotes.lock().unwrap();
            return symbols.iter().filter_map(|s| cache.quotes.get(s)
                .map(|q| (s.clone(), q.clone()))).collect();
        }
        let _guard = self.caches.quote_refresh_lock.lock().unwrap();
        let t0 = std::time::Instant::now();
        let (fresh, sina_failed) = refresh_quotes(&self.client, &symbols, now);
        let mut cache = self.caches.quotes.lock().unwrap();
        if !fresh.is_empty() || !sina_failed {
            cache.merge(fresh, now as f64 + t0.elapsed().as_secs_f64());
        }
        symbols.iter().filter_map(|s| cache.quotes.get(s)
            .map(|q| (s.clone(), q.clone()))).collect()
    }
    pub fn quotes_stale(&self, now: i64) -> bool {
        now as f64 - self.caches.quotes.lock().unwrap().at >= QUOTE_TTL
    }
    /// Test/golden seam: seed quote cache directly.
    pub fn seed_quotes(&self, quotes: HashMap<String, Quote>, now: i64) {
        self.caches.quotes.lock().unwrap().merge(quotes, now as f64);
    }

    // ---------- per-fund cached inputs ----------
    // TTLs mirror app.py: NAV_TTL 600, HOLDINGS_TTL 86400 (holdings /
    // market_map / stock_position), FUND_TYPE_TTL & INDUSTRY_TTL &
    // FUND_BENCHMARK_TTL 30d, INDUSTRY_FAIL_TTL 600, feeder/em_secid
    // failure retry 86400, memos holdings 600 / industry+ftype 3600.
    pub(crate) fn nav_for(&self, code: &str, now: i64) -> Nav {
        self.nav_for_named(code, "", now)
    }
    pub(crate) fn nav_for_named(&self, code: &str, name: &str,
                                now: i64) -> Nav {
        if let Some(n) = self.caches.nav.lock().unwrap().get(code) {
            return n.clone();
        }
        let row = self.query_one(
            "SELECT nav_date,dwjz,jzzzl,prev_nav_date,prev_dwjz,prev_jzzzl,fetched_at \
             FROM nav_cache WHERE fund_code=?1", &[&code], |r| {
            Ok((r.get::<_, Option<String>>(0)?, r.get::<_, Option<f64>>(1)?,
                r.get::<_, Option<f64>>(2)?, r.get::<_, Option<String>>(3)?,
                r.get::<_, Option<f64>>(4)?, r.get::<_, Option<f64>>(5)?,
                r.get::<_, f64>(6)?))
        });
        if let Some((nd, dw, jz, pnd, pdw, pjz, fetched)) = &row {
            if now as f64 - fetched < 600.0 && pdw.is_some() {
                return Nav { nav_date: nd.clone(), dwjz: *dw, jzzzl: *jz,
                    prev_nav_date: pnd.clone(), prev_dwjz: *pdw,
                    prev_jzzzl: *pjz, stale: false };
            }
        }
        if self.client.enabled() && crate::fallback::is_mrf_code(code) {
            // fetch_mrf_nav: Yahoo first, fuyao second when Yahoo
            // fails or is no newer than cached; newer nav_date wins,
            // a lagging source never overwrites a newer cached NAV.
            let cached = row.as_ref().map(|(nd, dw, jz, pnd, pdw, pjz, _)|
                Nav { nav_date: nd.clone(), dwjz: *dw, jzzzl: *jz,
                      prev_nav_date: pnd.clone(), prev_dwjz: *pdw,
                      prev_jzzzl: *pjz, stale: true });
            let yahoo_nav = self.resolve_mrf_symbol(code, name, now)
                .and_then(|sym| crate::fallback::fetch_mrf_nav_yahoo_symbol(
                    &self.client, &sym, now));
            let fuyao_nav = if fuyao_enabled() && (yahoo_nav.is_none()
                || cached.as_ref().map(|c| {
                    yahoo_nav.as_ref()
                        .and_then(|y| y.nav_date.as_deref())
                        .unwrap_or("") <= c.nav_date.as_deref()
                        .unwrap_or("") }).unwrap_or(false)) {
                crate::fallback::fetch_nav_fuyao(&self.client, code, now)
            } else { None };
            let live = yahoo_nav.is_some() || fuyao_nav.is_some();
            let mut candidates: Vec<Nav> = [yahoo_nav, fuyao_nav, cached]
                .into_iter().flatten()
                .filter(|n| n.dwjz.map(|d| d != 0.0).unwrap_or(false))
                .collect();
            if !candidates.is_empty() {
                // Python max by nav_date: first max wins ties.
                let mut best = candidates.remove(0);
                for c in candidates {
                    if c.nav_date.as_deref().unwrap_or("")
                        > best.nav_date.as_deref().unwrap_or("") {
                        best = c;
                    }
                }
                if !live {
                    best.stale = true;
                    return best;
                }
                best.stale = false;
                self.writer.nav(code, &best, now as f64);
                self.caches.nav.lock().unwrap()
                    .insert(code.to_string(), best.clone());
                return best;
            }
        } else if self.client.enabled() {
            if let Some(nav) = fetch_nav_upstream(&self.client, code, now) {
                self.writer.nav(code, &nav, now as f64);
                self.caches.nav.lock().unwrap().insert(code.to_string(), nav.clone());
                return nav;
            }
        }
        match row {
            Some((nd, dw, jz, pnd, pdw, pjz, _)) => Nav {
                nav_date: nd, dwjz: dw, jzzzl: jz, prev_nav_date: pnd,
                prev_dwjz: pdw, prev_jzzzl: pjz, stale: true },
            None => Nav { stale: true, ..Default::default() },
        }
    }
    pub(crate) fn holdings_for(&self, code: &str, now: i64) -> HoldingsPayload {
        if let Some((h, at)) = self.caches.holdings.lock().unwrap().get(code) {
            if now as f64 - at < 600.0 && !h.stale {
                return h.clone();
            }
        }
        let row = self.query_one(
            "SELECT holdings_json,report_label,report_date,source,fetched_at \
             FROM holdings_cache WHERE fund_code=?1", &[&code], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?, r.get::<_, Option<String>>(3)?,
                r.get::<_, f64>(4)?))
        });
        let parse = |json: &str| -> Vec<Holding> {
            serde_json::from_str::<Vec<Holding>>(json).unwrap_or_default()
        };
        if let Some((json, label, date, source, fetched)) = &row {
            if now as f64 - fetched < 86400.0 {
                let payload = HoldingsPayload { holdings: parse(json),
                    report_label: label.clone(), report_date: date.clone(),
                    source: source.clone(), stale: false };
                self.caches.holdings.lock().unwrap()
                    .insert(code.to_string(), (payload.clone(), now as f64));
                return payload;
            }
        }
        if self.client.enabled() {
            if let Some(h) = fetch_holdings_upstream(&self.client, code, now) {
                self.writer.holdings(code, &h, now as f64);
                self.caches.holdings.lock().unwrap()
                    .insert(code.to_string(), (h.clone(), now as f64));
                return h;
            }
            // QDII overseas fallback: jjcc and fuyao both empty.
            // Only a validated result serves; cache write never
            // regresses to an older report_date (_cache_holdings),
            // but the payload still serves fresh like Python.
            let (overseas, _status) =
                self.fetch_overseas_holdings(code, now);
            if let Some(h) = overseas.filter(|h| !h.holdings.is_empty()) {
                let older = match (&row, &h.report_date) {
                    (Some((_, _, Some(old), _, _)), Some(new)) =>
                        new < old,
                    _ => false,
                };
                if !older {
                    self.writer.holdings(code, &h, now as f64);
                }
                self.caches.holdings.lock().unwrap()
                    .insert(code.to_string(), (h.clone(), now as f64));
                return h;
            }
        }
        match row {
            Some((json, label, date, source, _)) => HoldingsPayload {
                holdings: parse(&json), report_label: label, report_date: date,
                source, stale: true },
            None => HoldingsPayload { stale: true, ..Default::default() },
        }
    }
    /// resolve_mrf_symbol: DB cache (success permanent, failure
    /// 1 day), ISIN from DB -> jbgk/cifm -> seed, Yahoo search by
    /// ISIN (any listing) -> Yahoo seed -> code -> name.
    fn resolve_mrf_symbol(&self, code: &str, name: &str, now: i64)
        -> Option<String> {
        use crate::fallback::*;
        let row = self.query_one(
            "SELECT isin,yahoo_symbol,resolved_at FROM mrf_symbol_map \
             WHERE fund_code=?1", &[&code], |r| Ok((
                r.get::<_, Option<String>>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, f64>(2)?)));
        if let Some((_, Some(sym), _)) = &row {
            return Some(sym.clone());
        }
        if let Some((_, None, resolved)) = &row {
            if now as f64 - resolved < MRF_FAIL_TTL as f64 {
                return None;
            }
        }
        let isin = row.as_ref().and_then(|(i, _, _)| i.clone())
            .or_else(|| fetch_mrf_isin(&self.client, code, now))
            .or_else(|| MRF_ISIN_SEED.iter()
                .find(|(c, _)| *c == code).map(|(_, v)| v.to_string()));
        let mut symbol = isin.as_ref().and_then(|i|
            yahoo_search_symbol(&self.client, i, false, now));
        if symbol.is_none() {
            symbol = MRF_YAHOO_SEED.iter().find(|(c, _)| *c == code)
                .map(|(_, v)| v.to_string());
        }
        if symbol.is_none() {
            symbol = yahoo_search_symbol(&self.client, code, true, now);
        }
        if symbol.is_none() && !name.is_empty() {
            symbol = yahoo_search_symbol(&self.client, name, true, now);
        }
        self.writer.mrf_symbol(code, isin.as_deref(),
                               symbol.as_deref(), now as f64);
        symbol
    }
    fn overseas_hkfcode(&self, code: &str) -> Option<String> {
        if let Some((_, v)) = crate::fallback::OVERSEAS_HKFCODE_SEED
            .iter().find(|(c, _)| *c == code) {
            return Some(v.to_string());
        }
        self.query_one(
            "SELECT hkfcode FROM overseas_fund_map WHERE fund_code=?1",
            &[&code], |r| r.get::<_, String>(0))
    }
    fn overseas_lookup(&self, name_en: &str)
        -> Option<(String, String)> {
        let key = crate::fallback::overseas_name_key(name_en);
        if key.is_empty() { return None; }
        if let Some(v) = self.query_one(
            "SELECT code,market FROM overseas_stock_map \
             WHERE name_key=?1", &[&key], |r| Ok((
                r.get::<_, String>(0)?, r.get::<_, String>(1)?))) {
            return Some(v);
        }
        crate::fallback::overseas_seed_lookup(name_en)
    }
    /// fetch_overseas_holdings: pilot seed/DB map only, at most one
    /// check/day/fund on failure, quarter-ends newest first, pages
    /// merged, report >180d rejected. Returns (payload, status).
    fn fetch_overseas_holdings(&self, code: &str, now: i64)
        -> (Option<HoldingsPayload>, String) {
        use crate::fallback::*;
        let Some(hkfcode) = self.overseas_hkfcode(code) else {
            return (None, "not_pilot".into());
        };
        if let Some((checked, status)) = self.query_one(
            "SELECT last_checked_at,last_status FROM overseas_fund_map \
             WHERE fund_code=?1", &[&code], |r| Ok((
                r.get::<_, Option<f64>>(0)?,
                r.get::<_, Option<String>>(1)?))) {
            if let (Some(at), Some(st)) = (checked, &status) {
                if now as f64 - at < OVERSEAS_CHECK_TTL as f64
                    && st != "ok" {
                    return (None, st.clone());
                }
            }
        }
        let today = cn(now).date;
        let (mut status, mut payload) = ("empty_table".to_string(), None);
        for qdate in overseas_quarter_ends(today, 4) {
            let page0 = match fetch_overseas_page(
                &self.client, &hkfcode, &qdate, 0, now) {
                OverseasPageResult::Page(p) => p,
                OverseasPageResult::Limited => {
                    status = "http_limited".into(); break; }
                OverseasPageResult::Error => {
                    status = "http_error".into(); break; }
                OverseasPageResult::ParseFail => {
                    status = "parse_fail".into(); break; }
            };
            if page0.holdings.is_empty() { continue; }
            let mut rows = page0.holdings.clone();
            for pi in 1..page0.page_count {
                match fetch_overseas_page(
                    &self.client, &hkfcode, &qdate, pi, now) {
                    OverseasPageResult::Page(pg) =>
                        rows.extend(pg.holdings),
                    _ => break,
                }
            }
            let report_date = page0.report_date.clone()
                .unwrap_or_else(|| qdate.clone());
            let age = Date::parse(&report_date)
                .map(|d| today.days() - d.days())
                .unwrap_or(OVERSEAS_MAX_REPORT_AGE_DAYS + 1);
            if age > OVERSEAS_MAX_REPORT_AGE_DAYS {
                status = "stale_report".into();
                break;
            }
            let mapped: Vec<Holding> = rows.iter().take(10)
                .map(|r| overseas_map_holding(
                    r, &|n| self.overseas_lookup(n))).collect();
            if !mapped.iter().any(|h| h.weight > 0.0) {
                status = "empty_table".into();
                continue;
            }
            payload = Some(HoldingsPayload {
                holdings: mapped,
                report_label: overseas_quarter_label(
                    Some(&report_date)),
                report_date: Some(report_date),
                source: Some("overseas".into()), stale: false });
            status = "ok".into();
            break;
        }
        self.writer.overseas_status(code, &status, now as f64);
        (payload, status)
    }
    /// fetch_stock_market_map SWR: fresh memory/DB returns; stale DB
    /// row serves immediately and queues the single warm-fill worker;
    /// missing fetches pingzhong twice and writes back (non-empty).
    pub(crate) fn market_map_for(&self, code: &str, now: i64)
        -> Option<HashMap<String, Option<String>>> {
        self.market_map_inner(code, now, false)
    }
    pub(crate) fn market_map_refresh(&self, code: &str, now: i64)
        -> Option<HashMap<String, Option<String>>> {
        self.market_map_inner(code, now, true)
    }
    fn market_map_inner(&self, code: &str, now: i64, refresh: bool)
        -> Option<HashMap<String, Option<String>>> {
        let mut stale: Option<HashMap<String, Option<String>>> = None;
        if let Some((m, at)) = self.caches.market_map.lock().unwrap().get(code) {
            if now as f64 - at < 86400.0 && !refresh {
                return m.clone();
            }
            stale = m.clone();
        }
        if stale.is_none() {
            let row = self.query_one(
                "SELECT map_json,fetched_at FROM fund_market_map_cache WHERE fund_code=?1",
                &[&code], |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)));
            if let Some((json, fetched)) = row {
                if let Ok(map) = serde_json::from_str::<
                    HashMap<String, Option<String>>>(&json) {
                    let mut cache = self.caches.market_map.lock().unwrap();
                    cache.insert(code.to_string(), (Some(map.clone()), fetched));
                    cache.trim(1024);
                    drop(cache);
                    if now as f64 - fetched < 86400.0 && !refresh {
                        return Some(map);
                    }
                    stale = Some(map);
                }
            }
        }
        if stale.is_some() && !refresh {
            crate::workers::schedule_warm_fill(self, &[code.to_string()]);
            return stale;
        }
        if self.client.enabled() {
            for _ in 0..2 {
                if let Some(text) = fetch_pingzhong(&self.client, code, now) {
                    let map = parse_stock_market_map(&text);
                    self.writer.market_map(code, &map, now as f64);
                    let mut cache = self.caches.market_map.lock().unwrap();
                    cache.insert(code.to_string(),
                                 (Some(map.clone()), now as f64));
                    cache.trim(1024);
                    return Some(map);
                }
            }
        }
        stale
    }
    pub(crate) fn stock_position_for(&self, code: &str, now: i64) -> Option<f64> {
        if let Some((v, at)) = self.caches.stock_position.lock().unwrap().get(code) {
            if now as f64 - at < 86400.0 { return *v; }
        }
        let row = self.query_one(
            "SELECT stock_pct,fetched_at FROM fund_stock_position WHERE fund_code=?1",
            &[&code], |r| Ok((r.get::<_, Option<f64>>(0)?, r.get::<_, f64>(1)?)));
        if let Some((pct, fetched)) = &row {
            if now as f64 - fetched < 86400.0 { return *pct; }
        }
        if !self.client.enabled() {
            return row.and_then(|(pct, _)| pct);
        }
        let mut pct = fetch_pingzhong(&self.client, code, now)
            .and_then(|text| parse_stock_position(&text));
        if pct.is_none() && fuyao_enabled() {
            // pingzhongdata failed/absent -> fuyao (holdings ratio,
            // then asset-allocation; budget fuyao_holdings/asset)
            pct = crate::fallback::fetch_stock_position_fuyao(
                &self.client, code, now);
        }
        if pct.is_none() {
            if let Some((old, _)) = &row {
                if old.is_some() { return *old; } // keep last known
            }
        }
        // Success or NULL failure cache, both land like Python.
        self.writer.stock_position(code, pct, now as f64);
        self.caches.stock_position.lock().unwrap()
            .insert(code.to_string(), (pct, now as f64));
        pct
    }
    pub(crate) fn ftype_for(&self, code: &str, now: i64) -> Option<String> {
        if let Some((v, at)) = self.caches.ftype.lock().unwrap().get(code) {
            if now as f64 - at < 3600.0 { return v.clone(); }
        }
        let row = self.query_one(
            "SELECT ftype,fetched_at FROM fund_type_cache WHERE fund_code=?1",
            &[&code], |r| Ok((r.get::<_, Option<String>>(0)?, r.get::<_, f64>(1)?)));
        if let Some((ft, fetched)) = &row {
            if now as f64 - fetched < 30.0 * 86400.0 {
                self.caches.ftype.lock().unwrap()
                    .insert(code.to_string(), (ft.clone(), now as f64));
                return ft.clone();
            }
        }
        if self.client.enabled() {
            if let Some(ft) = fetch_fund_type_upstream(&self.client, code, now) {
                self.writer.fund_type(code, &ft, now as f64);
                self.caches.ftype.lock().unwrap()
                    .insert(code.to_string(), (Some(ft.clone()), now as f64));
                return Some(ft);
            }
        }
        row.and_then(|(ft, _)| ft)
    }
    /// _ftype_cached: DB only, any age ("" when unknown -> None here).
    pub(crate) fn ftype_cached(&self, code: &str) -> Option<String> {
        if let Some((v, at)) = self.caches.ftype.lock().unwrap().get(code) {
            if crate::now_epoch() as f64 - at < 3600.0 { return v.clone(); }
        }
        self.query_one(
            "SELECT ftype FROM fund_type_cache WHERE fund_code=?1",
            &[&code], |r| r.get::<_, Option<String>>(0)).flatten()
    }
    pub(crate) fn beta_row(&self, table: &str, code: &str) -> Option<BetaRow> {
        let sql = if table == "fund_bond_beta" {
            "SELECT alpha,beta,n,mae_raw,mae_cal,proxy_code FROM fund_bond_beta WHERE fund_code=?1"
        } else {
            "SELECT alpha,beta,n,mae_raw,mae_cal,NULL FROM fund_beta WHERE fund_code=?1"
        };
        self.query_one(sql, &[&code], |r| Ok(BetaRow {
            alpha: r.get(0)?, beta: r.get(1)?, n: r.get(2)?,
            mae_raw: r.get(3)?, mae_cal: r.get(4)?, proxy_code: r.get(5)?,
        }))
    }
    /// _ensure_fund_benchmark: cached row (possibly stale/None) right
    /// away; missing/stale schedules one background refresh (3600s
    /// failure backoff). The estimate path never waits on F10.
    pub(crate) fn benchmark_for(&self, code: &str, now: i64)
        -> (Option<String>, Option<String>) {
        if let Some((v, at)) = self.caches.benchmark.lock().unwrap().get(code) {
            if now as f64 - at < 60.0 { return v.clone(); }
        }
        let row = self.query_one(
            "SELECT benchmark,fund_name,fetched_at FROM fund_benchmark WHERE fund_code=?1",
            &[&code], |r| Ok((r.get::<_, Option<String>>(0)?,
                              r.get::<_, Option<String>>(1)?,
                              r.get::<_, f64>(2)?)));
        let cached = row.as_ref().map(|(b, n, _)| (b.clone(), n.clone()));
        let fresh = match &row {
            Some((bench, _, fetched)) => {
                let age = now as f64 - fetched;
                (age < 30.0 * 86400.0 && bench.is_some())
                    || (age < 86400.0 && bench.is_none())
            }
            None => false,
        };
        if !fresh && self.client.enabled() {
            let fail_at = self.caches.benchmark_fail_at.lock().unwrap()
                .get(code).copied().unwrap_or(0.0);
            if now as f64 - fail_at >= 3600.0
                && self.caches.benchmark_running.lock().unwrap()
                    .insert(code.to_string()) {
                let store = self.clone();
                let code2 = code.to_string();
                std::thread::spawn(move || {
                    let (bench, name) = fetch_benchmark_upstream(
                        &store.client, &code2, now);
                    let done = crate::now_epoch() as f64;
                    if bench.is_some() || name.is_some() {
                        store.writer.benchmark(&code2, bench.as_deref(),
                                               name.as_deref(), done);
                        store.caches.benchmark_fail_at.lock().unwrap()
                            .remove(&code2);
                        // merge with any known fields (COALESCE口径)
                        let old = store.query_one(
                            "SELECT benchmark,fund_name FROM fund_benchmark \
                             WHERE fund_code=?1", &[&code2],
                            |r| Ok((r.get::<_, Option<String>>(0)?,
                                    r.get::<_, Option<String>>(1)?)));
                        let merged = match old {
                            Some((b, n)) => (b.or(bench), n.or(name)),
                            None => (bench, name),
                        };
                        store.caches.benchmark.lock().unwrap()
                            .insert(code2.clone(), (merged, done));
                    } else {
                        store.caches.benchmark_fail_at.lock().unwrap()
                            .insert(code2.clone(), done);
                    }
                    store.caches.benchmark_running.lock().unwrap()
                        .remove(&code2);
                });
            }
        }
        cached.unwrap_or((None, None))
    }
    /// _bond_context inputs from DB caches only (recorder): name wins
    /// from caller, benchmark + disclosed holdings from cache rows.
    pub(crate) fn bond_context_cached(&self, code: &str, fund_name: &str)
        -> (String, Option<String>, Vec<Holding>) {
        let row = self.query_one(
            "SELECT benchmark,fund_name FROM fund_benchmark WHERE fund_code=?1",
            &[&code], |r| Ok((r.get::<_, Option<String>>(0)?,
                              r.get::<_, Option<String>>(1)?)));
        let (bench, cached_name) = match row {
            Some((b, n)) => (b, n), None => (None, None),
        };
        let name = if !fund_name.is_empty() && fund_name != code {
            fund_name.to_string()
        } else {
            cached_name.unwrap_or_else(|| fund_name.to_string())
        };
        let holdings = self.query_one(
            "SELECT holdings_json FROM holdings_cache WHERE fund_code=?1",
            &[&code], |r| r.get::<_, String>(0))
            .and_then(|j| serde_json::from_str::<Vec<Holding>>(&j).ok())
            .unwrap_or_default();
        (name, bench, holdings)
    }
    pub(crate) fn feeder_index_for(&self, code: &str, now: i64)
        -> Option<(Option<String>, Option<String>)> {
        if let Some(v) = self.caches.feeder_index.lock().unwrap().get(code) {
            return v.clone();
        }
        let row = self.query_one(
            "SELECT index_name,secid,fetched_at FROM fund_index_map WHERE fund_code=?1",
            &[&code], |r| Ok((r.get::<_, Option<String>>(0)?,
                              r.get::<_, Option<String>>(1)?, r.get::<_, f64>(2)?)));
        if let Some((name, secid, fetched)) = &row {
            if secid.is_some() { return Some((name.clone(), secid.clone())); }
            if now as f64 - fetched < 86400.0 {
                return if name.is_some() {
                    Some((name.clone(), None))
                } else { None };
            }
        }
        if self.client.enabled() {
            let name = client_get_text(&self.client,
                &format!("https://fundf10.eastmoney.com/jbgk_{code}.html"),
                Some("https://fundf10.eastmoney.com/"), 15.0, now)
                .and_then(|t| parse_benchmark_index_name(&t));
            let secid = name.as_deref()
                .and_then(|n| suggest_index_secid(&self.client, n, now));
            self.writer.fund_index(code, name.as_deref(),
                                   secid.as_deref(), now as f64);
            let out = if secid.is_some() || name.is_some() {
                Some((name, secid))
            } else { None };
            self.caches.feeder_index.lock().unwrap()
                .insert(code.to_string(), out.clone());
            return out;
        }
        None
    }
    /// _fund_index_cached: DB only, never upstream (quote warm).
    pub(crate) fn feeder_index_cached(&self, code: &str)
        -> Option<(Option<String>, Option<String>)> {
        let row = self.query_one(
            "SELECT index_name,secid FROM fund_index_map WHERE fund_code=?1",
            &[&code], |r| Ok((r.get::<_, Option<String>>(0)?,
                              r.get::<_, Option<String>>(1)?)))?;
        if row.1.is_some() { Some(row) } else { None }
    }
    pub(crate) fn em_secid_for(&self, h: &Holding,
                    mmap: Option<&HashMap<String, Option<String>>>, now: i64)
        -> Option<String> {
        let want = em_want_types(&h.code, mmap)?;
        let c = h.code.trim().to_ascii_uppercase();
        if let Some(v) = self.caches.em_secid.lock().unwrap().get(&c) {
            return v.clone();
        }
        let row = self.query_one(
            "SELECT secid,fetched_at FROM em_secid_map WHERE code=?1", &[&c],
            |r| Ok((r.get::<_, Option<String>>(0)?, r.get::<_, f64>(1)?)));
        if let Some((secid, fetched)) = &row {
            if secid.is_some() { return secid.clone(); }
            if now as f64 - fetched < 86400.0 { return None; }
        }
        if self.client.enabled() {
            let want_refs: Vec<&str> = want.clone();
            let secid = suggest_stock_secid(&self.client, &c, &h.name,
                &want_refs, now);
            self.writer.em_secid(&c, Some(&h.name), secid.as_deref(),
                                 now as f64);
            self.caches.em_secid.lock().unwrap()
                .insert(c, secid.clone());
            return secid;
        }
        None
    }
    pub(crate) fn syms_for(&self, holdings: &[Holding],
                mmap: Option<&HashMap<String, Option<String>>>, now: i64)
        -> Vec<Option<String>> {
        holdings.iter().map(|h| {
            let em = if h.market.as_deref().map(|m| !m.trim().is_empty())
                .unwrap_or(false) { None }
                else { self.em_secid_for(h, mmap, now) };
            holding_quote_symbol(h, mmap, em)
        }).collect()
    }
    pub(crate) fn industry_for(&self, code: &str, now: i64) -> Option<String> {
        if let Some(m) = manual_sector(code) { return Some(m.to_string()); }
        if !is_digits(code, 6) { return None; }
        if let Some((v, at)) = self.caches.industry.lock().unwrap().get(code) {
            if now as f64 - at < 3600.0 { return v.clone(); }
        }
        let row = self.query_one(
            "SELECT industry,fetched_at FROM stock_industry WHERE code=?1",
            &[&code], |r| Ok((r.get::<_, Option<String>>(0)?, r.get::<_, f64>(1)?)));
        if let Some((ind, fetched)) = &row {
            let age = now as f64 - fetched;
            if ind.as_deref().map(|s| !s.is_empty()).unwrap_or(false)
                && age < 30.0 * 86400.0 {
                self.caches.industry.lock().unwrap()
                    .insert(code.to_string(), (ind.clone(), now as f64));
                return ind.clone();
            }
            if ind.as_deref().map(|s| s.is_empty()).unwrap_or(true) && age < 600.0 {
                return None;
            }
        }
        if self.client.enabled() {
            let ind = fetch_industry_upstream(&self.client, code, now);
            if let Some(ind) = ind {
                self.writer.industry(code, &ind, now as f64);
                self.caches.industry.lock().unwrap()
                    .insert(code.to_string(), (Some(ind.clone()), now as f64));
                return Some(ind);
            }
            // failure: keep stale resolved industry, else "" fail cache
            if let Some((ind, _)) = &row {
                if ind.as_deref().map(|s| !s.is_empty()).unwrap_or(false) {
                    self.caches.industry.lock().unwrap()
                        .insert(code.to_string(), (ind.clone(), now as f64));
                    return ind.clone();
                }
            }
            self.writer.industry(code, "", now as f64);
            return None;
        }
        row.and_then(|(ind, _)| ind).filter(|s| !s.is_empty())
    }
    pub(crate) fn main_themes(&self, codes: &[String]) -> HashMap<String, String> {
        if codes.is_empty() { return HashMap::new(); }
        let marks = codes.iter().map(|_| "?").collect::<Vec<_>>().join(",");
        let sql = format!("SELECT code,theme_id,rank,source FROM stock_theme WHERE code IN ({marks})");
        let params: Vec<&dyn rusqlite::ToSql> = codes.iter()
            .map(|c| c as &dyn rusqlite::ToSql).collect();
        let rows = self.query_map(&sql, &params, |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, String>(1)?,
            r.get::<_, i64>(2)?, r.get::<_, String>(3)?)));
        let mut best: HashMap<String, ((i64, i64), String)> = HashMap::new();
        for (code, tid, rank, source) in rows {
            if sector_theme(&tid).is_none() { continue; }
            let prio = match source.as_str() {
                "manual" => 0, "sina" => 1, "ths_f10" => 2, "industry" => 3,
                _ => 9,
            };
            let key = (prio, rank);
            let cur = best.get(&code);
            if cur.map(|(k, _)| key < *k).unwrap_or(true) {
                best.insert(code, (key, tid));
            }
        }
        best.into_iter().map(|(c, (_, t))| (c, t)).collect()
    }
    /// bk index cache (sector-overview cutover fix). Python splits
    /// today.js (60s) from last.js (per CN day); the old Rust port
    /// fetched both on every 60s expiry and stamped the entry with
    /// the request-start time, so a 39-bk sweep slower than 60s
    /// landed already expired and every request re-swept upstream.
    /// Now: split caches, completion timestamps, positive TTL
    /// 300s with stale-while-revalidate, negative TTL 120s,
    /// last.js daily + failure backoff, per-bk singleflight.
    /// TTLs are deliberately gentle: 10jqka IP-bans burst sweeps
    /// (observed on both the cloud box and sj2, 403 for minutes),
    /// and a 5-min-stale sector change beats nulls. bk_warm
    /// refreshes behind the SWR cache in production.
    pub(crate) fn bk_for(&self, bk: &str, now: i64) -> Option<BkIndex> {
        self.bk_for_wait(bk, now,
            std::time::Instant::now() + std::time::Duration::from_secs(12))
    }
    fn bk_age_ok(at: f64, v: &Option<BkIndex>, now_f: f64) -> bool {
        now_f - at < if v.is_some() { 300.0 } else { 120.0 }
    }
    fn bk_for_wait(&self, bk: &str, now: i64,
                   deadline: std::time::Instant) -> Option<BkIndex> {
        let now_f = (now as f64).max(now_f64());
        let hit = self.caches.bk.lock().unwrap().get(bk).cloned();
        if let Some((at, v)) = &hit {
            if Self::bk_age_ok(*at, v, now_f) { return v.clone(); }
            if v.is_some() {
                // stale positive: serve now, refresh in background
                self.bk_spawn_refresh(bk);
                return v.clone();
            }
        }
        if !self.client.enabled() {
            return hit.and_then(|(_, v)| v);
        }
        if self.bk_claim(bk) {
            let v = self.bk_refresh_claimed(bk);
            self.bk_release(bk);
            return v;
        }
        // another thread is fetching this bk: wait for its fill
        // (bounded by the caller's budget), then serve what we have
        loop {
            std::thread::sleep(std::time::Duration::from_millis(25));
            let hit = self.caches.bk.lock().unwrap().get(bk).cloned();
            if let Some((at, v)) = &hit {
                if Self::bk_age_ok(*at, v, now_f64()) { return v.clone(); }
            }
            if std::time::Instant::now() >= deadline {
                return hit.and_then(|(_, v)| v);
            }
        }
    }
    fn bk_claim(&self, bk: &str) -> bool {
        self.caches.bk_inflight.lock().unwrap().insert(bk.to_string())
    }
    fn bk_release(&self, bk: &str) {
        self.caches.bk_inflight.lock().unwrap().remove(bk);
    }
    fn bk_spawn_refresh(&self, bk: &str) {
        if !self.client.enabled() { return; }
        let fail_at = self.caches.bk_fail_at.lock().unwrap()
            .get(bk).copied().unwrap_or(0.0);
        if now_f64() - fail_at < 120.0 { return; }
        {
            // bound SWR refresh threads: excess stale bk retry on
            // the next request / bk_warm cycle instead of piling
            // 39 threads onto the ths_bk ticket queue
            let mut n = self.caches.bk_spawn_running.lock().unwrap();
            if *n >= 6 { return; }
            *n += 1;
        }
        if !self.bk_claim(bk) {
            *self.caches.bk_spawn_running.lock().unwrap() -= 1;
            return;
        }
        let store = self.clone();
        let bk = bk.to_string();
        std::thread::spawn(move || {
            let _ = std::panic::catch_unwind(
                std::panic::AssertUnwindSafe(
                    || store.bk_refresh_claimed(&bk)));
            store.bk_release(&bk);
            *store.caches.bk_spawn_running.lock().unwrap() -= 1;
        });
    }
    /// Fetch today.js (+ last.js when the CN day rolled or missing)
    /// in parallel and update the caches. Caller holds the bk claim.
    fn bk_refresh_claimed(&self, bk: &str) -> Option<BkIndex> {
        let now = crate::now_epoch();
        let today_cn = cn(now).date.iso().replace('-', "");
        let need_last = {
            let last = self.caches.bk_last.lock().unwrap();
            let fresh = last.get(bk)
                .map(|(d, rows)| d == &today_cn && !rows.is_empty())
                .unwrap_or(false);
            if fresh { false } else {
                let fail_at = self.caches.bk_last_fail_at.lock().unwrap()
                    .get(bk).copied().unwrap_or(0.0);
                // no daily rows at all: payload stays None until
                // last.js lands, retry at the negative TTL (120s);
                // stale rows serve meanwhile, so a long backoff is
                // fine and gentler upstream
                let has_rows = last.get(bk)
                    .map(|(_, r)| !r.is_empty()).unwrap_or(false);
                now_f64() - fail_at >= if has_rows { 600.0 } else { 120.0 }
            }
        };
        let (today, last_rows) = std::thread::scope(|scope| {
            let h_today = scope.spawn(
                || fetch_bk_today(&self.client, bk, now));
            let h_last = if need_last {
                Some(scope.spawn(
                    || fetch_bk_last_rows(&self.client, bk, now)))
            } else { None };
            (h_today.join().unwrap_or(None),
             h_last.map(|h| h.join().unwrap_or_default()))
        });
        let done = now_f64();
        {
            let mut c = self.caches.bk_today.lock().unwrap();
            c.insert(bk.to_string(), (done, today.clone()));
            c.trim(1024);
        }
        let rows: Vec<(String, f64)> = match last_rows {
            Some(rows) if !rows.is_empty() => {
                let mut c = self.caches.bk_last.lock().unwrap();
                c.insert(bk.to_string(), (today_cn.clone(), rows.clone()));
                c.trim(1024);
                self.caches.bk_last_fail_at.lock().unwrap().remove(bk);
                rows
            }
            Some(_) => {
                self.caches.bk_last_fail_at.lock().unwrap()
                    .insert(bk.to_string(), done);
                // yesterday's daily rows still give change/streak
                self.caches.bk_last.lock().unwrap().get(bk)
                    .map(|(_, r)| r.clone()).unwrap_or_default()
            }
            None => self.caches.bk_last.lock().unwrap().get(bk)
                .map(|(_, r)| r.clone()).unwrap_or_default(),
        };
        let payload = bk_index_payload(today, &rows, &today_cn);
        match payload {
            Some(v) => {
                let mut c = self.caches.bk.lock().unwrap();
                c.insert(bk.to_string(), (done, Some(v.clone())));
                c.trim(1024);
                self.caches.bk_fail_at.lock().unwrap().remove(bk);
                Some(v)
            }
            None => {
                let old = self.caches.bk.lock().unwrap().get(bk).cloned();
                match old {
                    Some((_, Some(v))) => {
                        // keep serving stale; back off refresh 120s
                        self.caches.bk_fail_at.lock().unwrap()
                            .insert(bk.to_string(), done);
                        Some(v)
                    }
                    _ => {
                        let mut c = self.caches.bk.lock().unwrap();
                        c.insert(bk.to_string(), (done, None));
                        c.trim(1024);
                        None
                    }
                }
            }
        }
    }
    /// Many bk at once under a total time budget: fresh/stale hits
    /// return immediately (stale triggers bg refresh); cold misses
    /// fetch on 3 workers (10jqka IP-bans burst sweeps at the
    /// registry concurrency 6; background fill can afford slow)
    /// and the caller stops
    /// waiting at the budget — workers keep filling the cache, so
    /// the next request is hot. Missing at budget = cached/None.
    pub(crate) fn bk_many(&self, bks: &[String], budget_secs: f64)
        -> HashMap<String, Option<BkIndex>> {
        let started = std::time::Instant::now();
        let mut out: HashMap<String, Option<BkIndex>> = HashMap::new();
        let mut queue: Vec<String> = Vec::new();
        let mut seen: HashSet<String> = HashSet::new();
        for bk in bks {
            if !seen.insert(bk.clone()) { continue; }
            let hit = self.caches.bk.lock().unwrap().get(bk).cloned();
            match hit {
                Some((at, v)) if Self::bk_age_ok(at, &v, now_f64()) => {
                    out.insert(bk.clone(), v);
                }
                Some((_, Some(v))) => {
                    self.bk_spawn_refresh(bk);
                    out.insert(bk.clone(), Some(v));
                }
                _ if self.client.enabled() => queue.push(bk.clone()),
                _ => { out.insert(bk.clone(), None); }
            }
        }
        if queue.is_empty() { return out; }
        // Partial data already in hand: do not make the caller wait
        // the full cold budget for the missing tail (observed on
        // sj2: 12s sector-overview every negative-TTL expiry while
        // the ban lifted). Workers keep filling past the deadline.
        let any_positive = out.values().any(|v| v.is_some());
        let budget = if any_positive {
            budget_secs.min(3.0)
        } else { budget_secs };
        let deadline = started
            + std::time::Duration::from_secs_f64(budget);
        let (tx, rx) = std::sync::mpsc::channel::<(String, Option<BkIndex>)>();
        let queue = std::sync::Arc::new(std::sync::Mutex::new(
            std::collections::VecDeque::from(queue)));
        for _ in 0..3.min(queue.lock().unwrap().len()) {
            let (store, queue, tx) = (self.clone(), queue.clone(), tx.clone());
            std::thread::spawn(move || loop {
                let bk = queue.lock().unwrap().pop_front();
                let Some(bk) = bk else { break };
                let v = store.bk_for_wait(&bk, crate::now_epoch(), deadline);
                let _ = tx.send((bk, v));
            });
        }
        drop(tx);
        loop {
            let remaining = deadline.saturating_duration_since(
                std::time::Instant::now());
            if remaining.is_zero() { break; }
            match rx.recv_timeout(remaining) {
                Ok((bk, v)) => { out.insert(bk, v); }
                Err(_) => break,
            }
        }
        for bk in bks {
            out.entry(bk.clone()).or_insert_with(|| {
                self.caches.bk.lock().unwrap().get(bk)
                    .and_then(|(_, v)| v.clone())
            });
        }
        out
    }
    /// bk from memory cache only (minute recorder: no new upstream).
    pub(crate) fn bk_cached(&self, bk: &str, now: i64) -> Option<BkIndex> {
        let cache = self.caches.bk.lock().unwrap();
        let (at, v) = cache.get(bk)?;
        if (now as f64).max(now_f64()) - at < 300.0 { v.clone() } else { None }
    }
    fn bk_map(&self, weights_list: &[Vec<(String, f64)>], now: i64)
        -> HashMap<String, Option<BkIndex>> {
        let mut need: HashSet<String> = HashSet::new();
        for weights in weights_list {
            for (tid, _) in sector_display_themes(weights) {
                if let Some(meta) = sector_theme(&tid) {
                    need.insert(meta.2.to_string());
                }
            }
            let top3: Vec<(String, f64)> = weights.iter().take(3).cloned().collect();
            if top3.iter().map(|(_, w)| w).sum::<f64>() >= 5.0 {
                for (tid, _) in &top3 {
                    if let Some(meta) = sector_theme(tid) {
                        need.insert(meta.2.to_string());
                    }
                }
            }
        }
        let _ = now;
        let need: Vec<String> = need.into_iter().collect();
        self.bk_many(&need, 8.0)
    }

    // ---------- estimates ----------
    pub fn compute_estimates(&self, uid: i64, now: i64) -> Value {
        let rows = self.query_map(
            "SELECT id,fund_code,fund_name,category,sort_order FROM user_funds \
             WHERE user_id=?1 ORDER BY sort_order,id", &[&uid], |r| Ok((
                r.get::<_, i64>(0)?, r.get::<_, String>(1)?,
                r.get::<_, String>(2)?, r.get::<_, Option<String>>(3)?,
                r.get::<_, i64>(4)?)));
        let cats: Vec<String> = self.query_map(
            "SELECT name FROM user_categories WHERE user_id=?1 ORDER BY sort_order,name",
            &[&uid], |r| r.get::<_, String>(0));
        let refresh = self.query_one(
            "SELECT refresh_seconds FROM users WHERE id=?1", &[&uid],
            |r| r.get::<_, Option<i64>>(0)).flatten().unwrap_or(60);
        let mut rows = rows;
        let cat_idx: HashMap<String, usize> = cats.iter().enumerate()
            .map(|(i, c)| (c.clone(), i)).collect();
        rows.sort_by_key(|r| {
            let cat = r.3.clone().unwrap_or_default();
            if cat.is_empty() { (1, 0, r.4, r.0) }
            else { (0, *cat_idx.get(&cat).unwrap_or(&cat_idx.len()), r.4, r.0) }
        });
        // per-fund inputs (parallel via scoped threads, chunked:
        // unbounded fan-out x concurrent uids was a thread/heap
        // multiplier; 8 in flight per compute is plenty IO wait)
        let mut inputs: Vec<FundInput> = Vec::new();
        for chunk in rows.chunks(8) {
        std::thread::scope(|scope| {
            let handles: Vec<_> = chunk.iter().map(|r| {
                scope.spawn(move || {
                    let code = &r.1;
                    let nav = self.nav_for_named(code, &r.2, now);
                    let hold = self.holdings_for(code, now);
                    let mmap = self.market_map_for(code, now);
                    let syms = self.syms_for(&hold.holdings, mmap.as_ref(), now);
                    let stock_position = self.stock_position_for(code, now);
                    FundInput {
                        id: r.0, code: code.clone(), name: r.2.clone(),
                        category: r.3.clone().unwrap_or_default(),
                        nav, hold, syms, stock_position,
                        ..Default::default()
                    }
                })
            }).collect();
            for h in handles { inputs.push(h.join().unwrap()); }
        });
        }
        // feeder candidates + symbols
        let mut all_symbols: Vec<String> = inputs.iter()
            .flat_map(|i| i.syms.iter().flatten().cloned()).collect();
        all_symbols.extend(proxy_symbols());
        for input in inputs.iter_mut() {
            let cov: f64 = input.hold.holdings.iter().map(|h| h.weight).sum();
            if cov == 0.0 && is_feeder(&input.name, &input.hold.holdings) {
                input.feeder_index = self.feeder_index_for(&input.code, now);
                if let Some((_, secid)) = &input.feeder_index {
                    if let Some(isym) = index_quote_symbol(secid.as_deref()) {
                        all_symbols.push(isym);
                    }
                }
            }
        }
        let quotes = self.fetch_quotes(&all_symbols, now);
        // feeder trends fallback chg when quote missing
        let date_str = cn(now).date.iso();
        for input in inputs.iter_mut() {
            if let Some((_, Some(secid))) = &input.feeder_index.clone() {
                let isym = index_quote_symbol(Some(secid));
                let has_q = isym.as_ref().and_then(|s| quotes.get(s))
                    .map(|q| q.change_pct.is_some()).unwrap_or(false);
                if !has_q {
                    let tr = self.stock_trends(secid, &date_str, false, now);
                    input.feeder_trends_chg = index_latest_chg(tr.as_ref());
                    if input.feeder_trends_chg.is_some() {
                        if let Some(tr) = &tr {
                            if let Some((ts, _)) = tr.points.last() {
                                input.feeder_trends_quote_time =
                                    Some(cn(*ts).fmt_hm());
                            }
                        }
                    }
                }
            }
        }
        // industries + themes + types + bond context + beta
        let ind_codes: Vec<String> = {
            let mut s: Vec<String> = inputs.iter()
                .flat_map(|i| i.hold.holdings.iter().map(|h| h.code.clone()))
                .collect();
            s.sort(); s.dedup(); s
        };
        let industries: HashMap<String, Option<String>> = ind_codes.iter()
            .map(|c| (c.clone(), self.industry_for(c, now))).collect();
        let main_themes = self.main_themes(&ind_codes);
        for input in inputs.iter_mut() {
            input.theme_weights =
                fund_theme_weights(&input.hold.holdings, &main_themes);
            input.ftype = self.ftype_for(&input.code, now);
            let (bench, bench_name) = self.benchmark_for(&input.code, now);
            input.bond_benchmark = bench;
            input.bond_name = if !input.name.is_empty() && input.name != input.code {
                input.name.clone()
            } else { bench_name.unwrap_or_else(|| input.name.clone()) };
            input.bond_holdings = self.holdings_for(&input.code, now).holdings;
            input.beta_row = self.beta_row("fund_beta", &input.code);
            input.bond_beta_row = self.beta_row("fund_bond_beta", &input.code);
            input.sector_fuyao = self.sector_fuyao_for(
                &input.code, &input.hold.holdings, &industries, now);
        }
        // Python _ensure_beta per fund (bg+write gated inside;
        // shadow default never computes or writes)
        for input in inputs.iter() {
            crate::beta::ensure_beta(self, &input.code, now);
        }
        let weights_list: Vec<Vec<(String, f64)>> =
            inputs.iter().map(|i| i.theme_weights.clone()).collect();
        let bk_by_code = self.bk_map(&weights_list, now);
        let ctx = EstimatesContext {
            quotes, industries, bk_by_code,
            quotes_stale: self.quotes_stale(now), now_epoch: now,
        };
        crate::estimates::compute_estimates(&inputs, &ctx, cats, refresh)
    }

    /// _estimate_one: single-fund estimate, same input assembly as
    /// compute_estimates (feeder/bond/beta/theme/bk/quotes stale).
    pub fn estimate_one(&self, code: &str, name: &str, now: i64) -> Value {
        let nav = self.nav_for_named(code, name, now);
        let hold = self.holdings_for(code, now);
        let mmap = self.market_map_for(code, now);
        let syms = self.syms_for(&hold.holdings, mmap.as_ref(), now);
        let stock_position = self.stock_position_for(code, now);
        let mut input = FundInput {
            id: 0, code: code.to_string(), name: name.to_string(),
            category: String::new(), nav, hold, syms, stock_position,
            ..Default::default()
        };
        let mut all_symbols: Vec<String> =
            input.syms.iter().flatten().cloned().collect();
        all_symbols.extend(proxy_symbols());
        let cov: f64 = input.hold.holdings.iter().map(|h| h.weight).sum();
        if cov == 0.0 && is_feeder(&input.name, &input.hold.holdings) {
            input.feeder_index = self.feeder_index_for(code, now);
            if let Some((_, secid)) = &input.feeder_index {
                if let Some(isym) = index_quote_symbol(secid.as_deref()) {
                    all_symbols.push(isym);
                }
            }
        }
        let quotes = self.fetch_quotes(&all_symbols, now);
        let date_str = cn(now).date.iso();
        if let Some((_, Some(secid))) = &input.feeder_index.clone() {
            let isym = index_quote_symbol(Some(secid));
            let has_q = isym.as_ref().and_then(|s| quotes.get(s))
                .map(|q| q.change_pct.is_some()).unwrap_or(false);
            if !has_q {
                let tr = self.stock_trends(secid, &date_str, false, now);
                input.feeder_trends_chg = index_latest_chg(tr.as_ref());
                if input.feeder_trends_chg.is_some() {
                    if let Some(tr) = &tr {
                        if let Some((ts, _)) = tr.points.last() {
                            input.feeder_trends_quote_time =
                                Some(cn(*ts).fmt_hm());
                        }
                    }
                }
            }
        }
        let ind_codes: Vec<String> = {
            let mut v: Vec<String> = input.hold.holdings.iter()
                .map(|h| h.code.clone()).collect();
            v.sort(); v.dedup(); v
        };
        let industries: HashMap<String, Option<String>> = ind_codes.iter()
            .map(|c| (c.clone(), self.industry_for(c, now))).collect();
        let main_themes = self.main_themes(&ind_codes);
        input.theme_weights =
            fund_theme_weights(&input.hold.holdings, &main_themes);
        input.ftype = self.ftype_for(code, now);
        let (bench, bench_name) = self.benchmark_for(code, now);
        input.bond_benchmark = bench;
        input.bond_name = if !input.name.is_empty() && input.name != input.code {
            input.name.clone()
        } else { bench_name.unwrap_or_else(|| input.name.clone()) };
        input.bond_holdings = self.holdings_for(code, now).holdings;
        input.beta_row = self.beta_row("fund_beta", code);
        input.bond_beta_row = self.beta_row("fund_bond_beta", code);
        input.sector_fuyao = self.sector_fuyao_for(
            code, &input.hold.holdings, &industries, now);
        let weights_list = vec![input.theme_weights.clone()];
        let bk_by_code = self.bk_map(&weights_list, now);
        let ctx = EstimatesContext {
            quotes, industries, bk_by_code,
            quotes_stale: self.quotes_stale(now), now_epoch: now,
        };
        crate::estimates::compute_fund(&input, &ctx)
    }

    /// Fuyao industry-allocation fallback: only when coverage > 0
    /// and no per-stock industry resolved (Python sec_w empty).
    fn sector_fuyao_for(&self, code: &str, holdings: &[Holding],
                        industries: &HashMap<String, Option<String>>,
                        now: i64) -> Option<Value> {
        if !self.client.enabled() || !fuyao_enabled() {
            return None;
        }
        let coverage: f64 = holdings.iter().map(|h| h.weight).sum();
        if coverage <= 0.0 { return None; }
        let any_industry = holdings.iter().any(|h| h.weight != 0.0
            && industries.get(&h.code)
                .map(|v| v.is_some()).unwrap_or(false));
        if any_industry { return None; }
        crate::fallback::fetch_industry_allocation_fuyao(
            &self.client, code, now)
    }

    // ---------- trends ----------
    pub fn stock_trends(&self, secid: &str, date_str: &str, stale_ok: bool,
                        now: i64) -> Option<Trends> {
        self.stock_trends_force(secid, date_str, false, stale_ok, now)
    }
    /// _fetch_stock_trends_once: force (rotation slice) bypasses the
    /// fresh-cache return; per-secid failure backoff still applies.
    /// Poison rows are deleted (write-enabled) and refreshed.
    pub fn stock_trends_force(&self, secid: &str, date_str: &str,
                              force: bool, stale_ok: bool,
                              now: i64) -> Option<Trends> {
        // singleflight (Python fetch_stock_trends): concurrent page +
        // rotation requests for one (secid, date) share one fetch.
        // Waiters poll the DB/memory cache the fetcher fills; after
        // 30s they fall through and fetch themselves (never wedge).
        let flight_key = format!("{secid}|{date_str}");
        let leader = self.caches.trends_inflight.lock().unwrap()
            .insert(flight_key.clone());
        if !leader {
            for _ in 0..600 {
                std::thread::sleep(std::time::Duration::from_millis(50));
                if !self.caches.trends_inflight.lock().unwrap()
                    .contains(&flight_key) {
                    break;
                }
            }
            // serve whatever the leader landed, without refetching
            return self.stock_trends_cached(secid, date_str, now);
        }
        let out = self.stock_trends_once(secid, date_str, force,
                                         stale_ok, now);
        self.caches.trends_inflight.lock().unwrap().remove(&flight_key);
        out
    }
    /// DB/memory cache only (singleflight waiter path).
    fn stock_trends_cached(&self, secid: &str, date_str: &str, now: i64)
        -> Option<Trends> {
        if let Some((_, v)) = self.caches.trends.lock().unwrap()
            .get(&format!("{secid}|{date_str}")) {
            if v.is_some() { return v.clone(); }
        }
        let row = self.query_one(
            "SELECT payload,fetched_at FROM stock_trends_cache \
             WHERE secid=?1 AND date=?2",
            &[&secid, &date_str],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)))?;
        let v: Value = serde_json::from_str(&row.0).ok()?;
        usable_trends_payload(secid, date_str, trends_from_json(&v),
                              Some(row.1), now)
    }
    fn stock_trends_once(&self, secid: &str, date_str: &str,
                         force: bool, stale_ok: bool,
                         now: i64) -> Option<Trends> {
        let t0 = std::time::Instant::now();
        let today_str = cn(now).date.iso();
        let row = self.query_one(
            "SELECT payload,fetched_at FROM stock_trends_cache WHERE secid=?1 AND date=?2",
            &[&secid, &date_str], |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)));
        let cleaned = row.as_ref().and_then(|(payload, fetched)| {
            let v: Value = serde_json::from_str(payload).ok()?;
            usable_trends_payload(secid, date_str, trends_from_json(&v),
                Some(*fetched), now)
        });
        if row.is_some() && cleaned.is_none() {
            // pre-open template poison row: delete, never serve
            self.writer.delete_trends(secid, date_str);
        }
        if cleaned.is_some() && !force
            && (stale_ok || date_str < today_str.as_str()
                || now as f64 - row.as_ref().unwrap().1 < trends_ttl(now)) {
            return cleaned;
        }
        // in-memory fetched payload
        let mem_key = format!("{secid}|{date_str}");
        if let Some((at, v)) = self.caches.trends.lock().unwrap().get(&mem_key) {
            if !force && (stale_ok || now as f64 - at < trends_ttl(now)) {
                return v.clone();
            }
        }
        let fallback = |store: &Self| -> Option<Trends> {
            if cleaned.is_some() { return cleaned.clone(); }
            let latest = store.query_one(
                "SELECT payload,fetched_at,date FROM stock_trends_cache \
                 WHERE secid=?1 ORDER BY date DESC LIMIT 1", &[&secid], |r| Ok((
                    r.get::<_, String>(0)?, r.get::<_, f64>(1)?,
                    r.get::<_, String>(2)?)));
            latest.and_then(|(payload, fetched, date)| {
                let v: Value = serde_json::from_str(&payload).ok()?;
                usable_trends_payload(secid, &date, trends_from_json(&v),
                    Some(fetched), now)
            })
        };
        if !self.client.enabled() {
            return fallback(self);
        }
        if (now as f64) < self.caches.trends_fail_until.lock().unwrap()
            .get(secid).copied().unwrap_or(0.0) {
            return fallback(self);
        }
        let prefix = secid.split('.').next().unwrap_or("");
        let mut payload: Option<Trends> = None;
        let mut short_payload = false;
        let mut tencent_tried = false;
        if date_str == today_str && ["0", "1", "116"].contains(&prefix) {
            tencent_tried = true;
            match fetch_tencent_trends(&self.client, secid, date_str, now) {
                TrendsFetch::Payload(tr) => payload = Some(tr),
                TrendsFetch::Short => short_payload = true,
                TrendsFetch::None => {}
            }
            payload = usable_trends_payload(secid, date_str, payload,
                Some(now as f64), now);
        }
        if payload.is_none() {
            for host in ["push2his", "push2delay"] {
                if self.client.is_silenced_url(
                    &format!("https://{host}.eastmoney.com/"), now as f64) {
                    continue;
                }
                let url = format!("https://{host}.eastmoney.com/api/qt/stock/trends2/get?secid={secid}&fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13&fields2=f51,f52,f53,f54,f55,f56,f57,f58&iscr=0&iscca=0");
                if let Ok(resp) = self.client.get(&url,
                    Some("https://quote.eastmoney.com/"), 8.0, &[], now as f64) {
                    if let Some(tr) = resp.json().and_then(|d| parse_em_trends(&d)) {
                        payload = usable_trends_payload(secid, date_str,
                            Some(tr), Some(now as f64), now);
                        if payload.is_some() { break; }
                    }
                }
            }
        }
        if payload.is_none() && date_str == today_str {
            payload = usable_trends_payload(secid, date_str,
                fetch_yahoo_trends(&self.client, secid, now),
                Some(now as f64), now);
            if payload.is_none() && !tencent_tried {
                match fetch_tencent_trends(&self.client, secid, date_str, now) {
                    TrendsFetch::Payload(tr) => payload = Some(tr),
                    TrendsFetch::Short => short_payload = true,
                    TrendsFetch::None => {}
                }
                payload = usable_trends_payload(secid, date_str, payload,
                    Some(now as f64), now);
            }
        }
        if let Some(mut tr) = payload.filter(|t| !t.points.is_empty()) {
            if tr.pre_close.map(|p| p == 0.0).unwrap_or(true)
                && ["0","1","116","105","106","107"].contains(&prefix) {
                let code = secid.split_once('.').map(|(_, c)| c).unwrap_or("");
                if let Some(sym) = to_sina_symbol(code) {
                    let cache = self.caches.quotes.lock().unwrap();
                    if let Some(q) = cache.quotes.get(&sym) {
                        tr.pre_close = q.prev_close.or_else(|| {
                            match (q.current, q.change_pct) {
                                (Some(c), Some(ch)) if c != 0.0 =>
                                    Some(c / (1.0 + ch / 100.0)),
                                _ => None,
                            }
                        });
                    }
                }
            }
            self.caches.trends_fail_until.lock().unwrap().remove(secid);
            self.writer.trends(secid, date_str, &tr, now as f64);
            self.caches.trends.lock().unwrap()
                .insert(mem_key, (now as f64 + t0.elapsed().as_secs_f64(),
                                  Some(tr.clone())));
            return Some(tr);
        }
        self.caches.trends_fail_until.lock().unwrap().insert(secid.to_string(),
            now as f64 + t0.elapsed().as_secs_f64()
                + if short_payload { 24.0 * 3600.0 } else { 120.0 });
        fallback(self)
    }
    pub(crate) fn holding_trends(&self, h: &Holding,
                      mmap: Option<&HashMap<String, Option<String>>>,
                      date_str: &str, now: i64) -> Option<Trends> {
        self.holding_trends_force(h, mmap, date_str, false, true, now)
    }
    /// fetch_holding_trends: no-minute-data classes never spend an
    /// upstream request; total failure backs off TRENDS_TTL per code
    /// (page path only; force/stale_ok bypass, as Python).
    pub(crate) fn holding_trends_force(&self, h: &Holding,
                      mmap: Option<&HashMap<String, Option<String>>>,
                      date_str: &str, force: bool, stale_ok: bool,
                      now: i64) -> Option<Trends> {
        if !holding_has_minute_data(&h.code, mmap, h.market.as_deref()) {
            return None;
        }
        let c = h.code.trim().to_ascii_uppercase();
        if !force && !stale_ok {
            let fail_at = self.caches.secid_fail_at.lock().unwrap()
                .get(&c).copied().unwrap_or(0.0);
            if now as f64 - fail_at < trends_ttl(now) {
                return None;
            }
        }
        if let Some(secid) = direct_em_secid(&h.code, h.market.as_deref()) {
            let tr = self.stock_trends_force(&secid, date_str, force,
                                             stale_ok, now);
            let tr = tr.filter(|t| !t.points.is_empty());
            if tr.is_none() {
                self.caches.secid_fail_at.lock().unwrap()
                    .insert(c, now as f64);
            }
            return tr;
        }
        if em_want_types(&h.code, mmap).is_some() {
            if let Some(secid) = self.em_secid_for(h, mmap, now) {
                let tr = self.stock_trends_force(&secid, date_str, force,
                                                 stale_ok, now);
                if tr.as_ref().map(|t| !t.points.is_empty()).unwrap_or(false) {
                    return tr;
                }
            }
            self.caches.secid_fail_at.lock().unwrap()
                .insert(c, now as f64);
            return None;
        }
        // US tickers: remembered working prefix first (Python
        // _us_prefix_cache), else candidates in order.
        let mut candidates = secid_candidates(&h.code, mmap);
        if let Some(pref) = self.caches.us_prefix.lock().unwrap()
            .get(&c).cloned() {
            let known = format!("{pref}.{c}");
            candidates.retain(|x| x != &known);
            candidates.insert(0, known);
        }
        for secid in candidates {
            let tr = self.stock_trends_force(&secid, date_str, force,
                                             stale_ok, now);
            if tr.as_ref().map(|t| !t.points.is_empty()).unwrap_or(false) {
                if let Some((pref, _)) = secid.split_once('.') {
                    if ["105", "106", "107"].contains(&pref) {
                        self.caches.us_prefix.lock().unwrap()
                            .insert(c.clone(), pref.to_string());
                    }
                }
                return tr;
            }
        }
        self.caches.secid_fail_at.lock().unwrap()
            .insert(c, now as f64);
        None
    }

    // ---------- series ----------
    pub fn compute_series(&self, uid: i64, now: i64)
        -> serde_json::Map<String, Value> {
        let now_cn = cn(now);
        let date_str = now_cn.date.iso();
        let start_ts = series_window_start(now_cn);
        let mut fund_rows: Vec<(String, String)> = self.query_map(
            "SELECT fund_code,fund_name FROM user_funds WHERE user_id=?1",
            &[&uid], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)));
        let held: Vec<String> = self.query_map(
            "SELECT DISTINCT fund_code FROM user_holdings WHERE user_id=?1",
            &[&uid], |r| r.get::<_, String>(0));
        let seen: HashSet<String> = fund_rows.iter().map(|r| r.0.clone()).collect();
        for code in held.iter().filter(|c| !seen.contains(*c)) {
            let name = self.query_one(
                "SELECT fund_name FROM user_funds WHERE fund_code=?1 \
                 AND fund_name<>'' AND fund_name<>fund_code LIMIT 1",
                &[code], |r| r.get::<_, String>(0))
                .unwrap_or_else(|| code.clone());
            fund_rows.push((code.clone(), name));
        }
        // inputs
        struct Raw {
            code: String, name: String, holdings: Vec<Holding>,
            mmap: Option<HashMap<String, Option<String>>>,
            syms: Vec<Option<String>>, stock_position: Option<f64>,
        }
        let mut raws: Vec<Raw> = Vec::new();
        for chunk in fund_rows.chunks(8) {
        std::thread::scope(|scope| {
            let handles: Vec<_> = chunk.iter().map(|(code, name)| {
                scope.spawn(move || {
                    let hold = self.holdings_for(code, now);
                    let mmap = self.market_map_for(code, now);
                    let syms = self.syms_for(&hold.holdings, mmap.as_ref(), now);
                    Raw { code: code.clone(), name: name.clone(),
                        holdings: hold.holdings, mmap, syms,
                        stock_position: self.stock_position_for(code, now) }
                })
            }).collect();
            for h in handles { raws.push(h.join().unwrap()); }
        });
        }
        // trends per unique holding code (first mmap/name/market wins)
        let mut uniq: Vec<(String, Holding, Option<HashMap<String, Option<String>>>)> =
            Vec::new();
        for raw in &raws {
            for h in &raw.holdings {
                if !uniq.iter().any(|(c, _, _)| c == &h.code) {
                    uniq.push((h.code.clone(), h.clone(), raw.mmap.clone()));
                }
            }
        }
        let mut trends_by_code: HashMap<String, Option<Trends>> = HashMap::new();
        for chunk in uniq.chunks(8) {
        std::thread::scope(|scope| {
            let date_ref = &date_str;
            let handles: Vec<_> = chunk.iter().map(|(code, h, mmap)| {
                scope.spawn(move || {
                    (code.clone(), self.holding_trends(h, mmap.as_ref(), date_ref, now))
                })
            }).collect();
            for h in handles {
                let (code, tr) = h.join().unwrap();
                trends_by_code.insert(code, tr);
            }
        });
        }
        // feeder/bond index trends + quotes
        let mut inputs: Vec<SeriesFundInput> = Vec::new();
        let mut index_secids: HashSet<String> = HashSet::new();
        let mut all_symbols: Vec<String> = raws.iter()
            .flat_map(|r| r.syms.iter().flatten().cloned()).collect();
        all_symbols.extend(proxy_symbols());
        for raw in &raws {
            let raw_cov: f64 = raw.holdings.iter().map(|h| h.weight).sum();
            let curve = fund_curve(&raw.holdings, &trends_by_code, start_ts,
                crate::core::residual_pct(raw.stock_position, raw_cov));
            let feeder_candidate = curve.is_empty()
                && is_feeder(&raw.name, &raw.holdings);
            let feeder_index = if feeder_candidate {
                self.feeder_index_for(&raw.code, now)
            } else { None };
            if let Some((_, Some(secid))) = &feeder_index {
                index_secids.insert(secid.clone());
                if let Some(isym) = index_quote_symbol(Some(secid)) {
                    all_symbols.push(isym);
                }
            }
            let ftype = self.ftype_for(&raw.code, now);
            let (bench, bench_name) = self.benchmark_for(&raw.code, now);
            let bond_name = if !raw.name.is_empty() && raw.name != raw.code {
                raw.name.clone()
            } else { bench_name.unwrap_or_else(|| raw.name.clone()) };
            let bond_holdings = self.holdings_for(&raw.code, now).holdings;
            if curve.is_empty() && is_bond_proxy_ftype(ftype.as_deref()) {
                let c = bond_proxy_code_for(&bond_name, bench.as_deref(),
                    ftype.as_deref().unwrap_or(""), Some(&bond_holdings));
                index_secids.insert(proxy_catalog(c).unwrap().0.to_string());
                if let Some(fb) = proxy_fallback(c) {
                    index_secids.insert(proxy_catalog(fb).unwrap().0.to_string());
                }
            }
            inputs.push(SeriesFundInput {
                code: raw.code.clone(), name: raw.name.clone(),
                holdings: raw.holdings.clone(), syms: raw.syms.clone(),
                stock_position: raw.stock_position, ftype,
                feeder_index, bond_name, bond_benchmark: bench,
                bond_holdings,
                beta_row: self.beta_row("fund_beta", &raw.code),
                bond_beta_row: self.beta_row("fund_bond_beta", &raw.code),
                ..Default::default()
            });
        }
        let mut index_trends: HashMap<String, Option<Trends>> = HashMap::new();
        for secid in &index_secids {
            index_trends.insert(secid.clone(),
                self.stock_trends(secid, &date_str, true, now));
        }
        let quotes = self.fetch_quotes(&all_symbols, now);
        // own points + est_history + themes
        let codes: Vec<String> = inputs.iter().map(|i| i.code.clone()).collect();
        let own = self.own_minute_points(&codes, start_ts);
        let ind_codes: Vec<String> = {
            let mut s: Vec<String> = inputs.iter()
                .flat_map(|i| i.holdings.iter().map(|h| h.code.clone())).collect();
            s.sort(); s.dedup(); s
        };
        let main_themes = self.main_themes(&ind_codes);
        for input in inputs.iter_mut() {
            input.own_points = own.get(&input.code).cloned().unwrap_or_default();
            input.theme_weights = fund_theme_weights(&input.holdings, &main_themes);
            input.est_history = self.query_map(
                "SELECT ts,est_change_pct FROM est_history \
                 WHERE fund_code=?1 AND ts>=?2 ORDER BY ts",
                &[&input.code, &start_ts],
                |r| Ok((r.get::<_, i64>(0)?, r.get::<_, f64>(1)?)));
        }
        let weights_list: Vec<Vec<(String, f64)>> =
            inputs.iter().map(|i| i.theme_weights.clone()).collect();
        let bk_by_code = self.bk_map(&weights_list, now);
        let ctx = SeriesContext { trends_by_code, index_trends, quotes,
            bk_by_code, now_epoch: now };
        crate::curve::compute_series(&inputs, &ctx)
    }
    /// _hk_half_cutoffs: {code: 12:00 close epoch} for HK-dominant
    /// (or HK-index feeder) funds on an HK half day, else empty.
    /// DB caches only -- history_today merges/paints own points on
    /// every poll, so pre-fix afternoon own points in the DB must
    /// not resurrect the flat tail compute_series filtered.
    pub fn hk_half_cutoffs(&self, codes: &[String], now: i64)
        -> HashMap<String, i64> {
        let Some(cutoff) = hk_half_close_epoch(cn(now)) else {
            return HashMap::new();
        };
        if codes.is_empty() { return HashMap::new(); }
        let marks = codes.iter().map(|_| "?").collect::<Vec<_>>().join(",");
        let params: Vec<&dyn rusqlite::ToSql> = codes.iter()
            .map(|c| c as &dyn rusqlite::ToSql).collect();
        let mut holdings_by: HashMap<String, Vec<Holding>> = HashMap::new();
        for (code, json) in self.query_map(
            &format!("SELECT fund_code,holdings_json FROM holdings_cache \
                      WHERE fund_code IN ({marks})"), &params,
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))) {
            holdings_by.insert(code,
                serde_json::from_str::<Vec<Holding>>(&json)
                    .unwrap_or_default());
        }
        let mut index_by: HashMap<String, Option<String>> = HashMap::new();
        for (code, secid) in self.query_map(
            &format!("SELECT fund_code,secid FROM fund_index_map \
                      WHERE fund_code IN ({marks})"), &params,
            |r| Ok((r.get::<_, String>(0)?,
                    r.get::<_, Option<String>>(1)?))) {
            index_by.insert(code, secid);
        }
        let mut out = HashMap::new();
        for code in codes {
            let holdings = holdings_by.get(code)
                .map(|v| &v[..]).unwrap_or(&[]);
            let feeder_hk = holdings.is_empty() && index_by.get(code)
                .and_then(|s| s.as_deref())
                .map(|s| s.split('.').next() == Some("116"))
                .unwrap_or(false);
            if hk_dominant(holdings) || feeder_hk {
                out.insert(code.clone(), cutoff);
            }
        }
        out
    }
    pub fn own_minute_points(&self, codes: &[String], start_ts: i64)
        -> HashMap<String, Vec<(i64, f64)>> {
        let mut out: HashMap<String, Vec<(i64, f64)>> =
            codes.iter().map(|c| (c.clone(), Vec::new())).collect();
        if codes.is_empty() { return out; }
        let marks = codes.iter().map(|_| "?").collect::<Vec<_>>().join(",");
        let sql = format!("SELECT fund_code,ts,est_pct FROM fund_minute_points \
                           WHERE fund_code IN ({marks}) AND ts>=? ORDER BY ts");
        let mut params: Vec<&dyn rusqlite::ToSql> = codes.iter()
            .map(|c| c as &dyn rusqlite::ToSql).collect();
        params.push(&start_ts);
        for (code, ts, pct) in self.query_map(&sql, &params, |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, f64>(2)?))) {
            out.entry(code).or_default().push((ts, pct));
        }
        out
    }
}

fn client_get_text(client: &UpstreamClient, url: &str, referer: Option<&str>,
                   timeout: f64, now: i64) -> Option<String> {
    client.get(url, referer, timeout, &[], now as f64).ok().map(|r| r.text())
}
pub fn trends_from_json(v: &Value) -> Option<Trends> {
    let points = v.get("points")?.as_array()?.iter().filter_map(|p| {
        let a = p.as_array()?;
        Some((a.first()?.as_i64().or_else(|| a.first()?.as_f64().map(|x| x as i64))?,
              a.get(1)?.as_f64()?))
    }).collect();
    Some(Trends { pre_close: fnum(v.get("pre_close")), points })
}
pub fn in_trading_window(now: i64) -> bool {
    let now_cn = cn(now);
    let mins = now_cn.mins();
    let wd = now_cn.date.weekday();
    if is_cn_trading_day(now_cn.date) && (555..=990).contains(&mins) {
        return true;
    }
    let et_date = et(now).date;
    if is_us_trading_day(et_date) {
        if wd < 5 && mins >= 1260 { return true; }
        if (1..=5).contains(&wd) && mins <= 300 {
            if is_us_early_close(et_date) {
                let close_cn = epoch_et(DateTime {
                    date: et_date, hour: 13, min: 0, sec: 0 });
                return now < close_cn;
            }
            return true;
        }
    }
    false
}
pub fn trends_ttl(now: i64) -> f64 {
    if in_trading_window(now) { 900.0 } else { 1800.0 }
}
pub fn holding_has_minute_data(code: &str,
                               mmap: Option<&HashMap<String, Option<String>>>,
                               market: Option<&str>) -> bool {
    let c = code.trim().to_ascii_uppercase();
    let m = market.unwrap_or("").trim().to_ascii_uppercase();
    if ["JP", "KR", "TW", "HK", "US"].contains(&m.as_str()) {
        return !c.is_empty();
    }
    if m == "A" { return a_share_has_minute_data(&c); }
    if em_want_types(&c, mmap).is_some() { return true; }
    if is_digits(&c, 6) { return a_share_has_minute_data(&c); }
    if is_digits(&c, 5) { return true; }
    !c.is_empty() && c.chars().next().unwrap().is_ascii_alphabetic()
        && c.chars().all(|ch| ch.is_ascii_alphanumeric() || ch == '.' || ch == '-')
}
fn a_share_has_minute_data(c: &str) -> bool {
    is_digits(c, 6) && (["00","15","16","18","30","43","50","51","56","58",
        "60","68","83","87","88"].contains(&&c[..2])
        || ["200","302","399","900","920"].contains(&&c[..3]))
}
