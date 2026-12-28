//! 大A晴雨表 store/API/schedule (phase 3 block 3).
//!
//! Ported: barometer/store.py (api_payload, legacy import, source
//! cache prune, forum maps), app.py due/next-slot gates (trading day
//! 16:30 CST, empty-table immediate run), runner bookkeeping.
//!
//! Collection+scoring integrated (baro_fetch/baro_scoring/
//! baro_fairness/baro_pipeline): run_once mirrors
//! barometer/runner.py + store.py. Shadow gates: caller (workers)
//! requires FUND_BG_ENABLE; run_once itself fails closed unless
//! FUND_UPSTREAM_ENABLE (client) and FUND_WRITE_ENABLE (writer)
//! are both on, so shadow default dials no upstream and writes
//! no row/cache/mappings. The >=3 fresh platforms + minimum
//! fresh sources gate lives in baro_pipeline::build_snapshot;
//! a failed round writes no daily row (source cache/mappings
//! may already be persisted for 45-min resume, as in Python).
use crate::store::Store;
use crate::timeutil::*;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::Mutex;

pub const METHOD_VERSION: &str =
    "community_text_four_channel_grassroots_three_trading_day_v3";
pub const SIGNAL_KEYS: &[&str] = &["optimism", "fomo", "panic",
    "newcomer", "intensity", "attention"];
pub const SHADOW_UPSTREAM_GATE: &str =
    "barometer shadow: FUND_UPSTREAM_ENABLE off, collection skipped (no upstream dialled, no row written)";
pub const SHADOW_WRITE_GATE: &str =
    "barometer shadow: FUND_WRITE_ENABLE off, collection skipped (no upstream dialled, no row written)";

fn latest_trading_day(mut d: Date) -> Date {
    while !is_cn_trading_day(d) {
        d = d.add(-1);
    }
    d
}
pub fn api_payload(store: &Store, now: i64) -> Value {
    #[derive(Clone)]
    struct Row { date: String, composite: Option<f64>,
        baoma: Option<f64>, xiaobai: Option<f64>, sanhu: Option<f64>,
        ch: [Option<f64>; 4], coverage: Option<f64>,
        confidence: Option<f64>, sample_posts: Option<i64>,
        source_count: Option<i64>, method_version: Option<String>,
        signals_json: Option<String>, updated_at: String }
    let rows: Vec<Row> = store.query_map(
        "SELECT date,composite,baoma,xiaobai,sanhu,ch_eastmoney,ch_sina,\
         ch_ths,ch_tgb,coverage,confidence,sample_posts,source_count,\
         method_version,signals_json,updated_at FROM barometer_daily \
         ORDER BY date DESC LIMIT 365", &[],
        |r| Ok(Row { date: r.get(0)?, composite: r.get(1)?,
            baoma: r.get(2)?, xiaobai: r.get(3)?, sanhu: r.get(4)?,
            ch: [r.get(5)?, r.get(6)?, r.get(7)?, r.get(8)?],
            coverage: r.get(9)?, confidence: r.get(10)?,
            sample_posts: r.get(11)?, source_count: r.get(12)?,
            method_version: r.get(13)?, signals_json: r.get(14)?,
            updated_at: r.get(15)? }));
    let channels = |r: &Row| json!({"eastmoney": r.ch[0],
        "sina": r.ch[1], "ths": r.ch[2], "tgb": r.ch[3]});
    let mut history: Vec<Value> = rows.iter().rev().map(|r| json!({
        "date": r.date, "composite": r.composite, "baoma": r.baoma,
        "xiaobai": r.xiaobai, "sanhu": r.sanhu,
        "channels": channels(r), "coverage": r.coverage,
        "confidence": r.confidence, "sample_posts": r.sample_posts,
        "source_count": r.source_count})).collect();
    if rows.is_empty() {
        return json!({"latest": null, "history": [], "status": "empty"});
    }
    let head = &rows[0];
    let signals: Value = head.signals_json.as_deref()
        .and_then(|s| serde_json::from_str(s).ok())
        .unwrap_or(json!({}));
    let mut sig = serde_json::Map::new();
    for k in SIGNAL_KEYS {
        sig.insert(k.to_string(),
                   signals.get(k).cloned().unwrap_or(Value::Null));
    }
    let latest = json!({
        "date": head.date, "composite": head.composite,
        "baoma": head.baoma, "xiaobai": head.xiaobai,
        "sanhu": head.sanhu, "channels": channels(head),
        "coverage": head.coverage, "confidence": head.confidence,
        "sample_posts": head.sample_posts,
        "source_count": head.source_count,
        "signals": sig, "method_version": head.method_version,
        "updated_at": head.updated_at});
    let now_cn = cn(now);
    let today = now_cn.date;
    let expected = if is_cn_trading_day(today)
        && (now_cn.hour, now_cn.min) >= (16, 30) {
        today
    } else if is_cn_trading_day(today) {
        latest_trading_day(today.add(-1))
    } else {
        latest_trading_day(today)
    };
    let status = if head.date >= expected.iso() { "ok" } else { "pending" };
    history.shrink_to_fit();
    json!({"latest": latest, "history": history, "status": status})
}
pub fn parse_legacy_payload(text: &str) -> Vec<Value> {
    let mut body = text.trim().to_string();
    if body.starts_with("window.") {
        if let Some((_, rest)) = body.split_once('=') {
            body = rest.trim().trim_end_matches(';').trim().to_string();
        }
    }
    let Ok(data) = serde_json::from_str::<Value>(&body) else {
        return Vec::new() };
    let list = if data.is_object() {
        data["history"].as_array().cloned().unwrap_or_default()
    } else {
        data.as_array().cloned().unwrap_or_default()
    };
    list.into_iter().filter(|p| p.is_object()).collect()
}
fn f_of(v: &Value) -> Option<f64> { crate::quotes::fnum(Some(v)) }
pub fn import_history_points(store: &Store, points: &[Value], now: i64)
    -> usize {
    let mut written = 0usize;
    for point in points {
        let Some(day) = point["date"].as_str() else { continue };
        if Date::parse(day).is_none() { continue; }
        if f_of(&point["composite"]).is_none() { continue; }
        let ch = &point["channels"];
        let signals: HashMap<String, Option<f64>> = SIGNAL_KEYS.iter()
            .map(|k| (k.to_string(), f_of(&point["signals"][k])))
            .collect();
        let detail = json!({"history_point": point,
                            "imported_from": "legacy_6000"});
        let updated = point["capturedAt"].as_str()
            .map(|s| s.to_string())
            .unwrap_or_else(|| cn_iso(now));
        let params = (
            day.to_string(), f_of(&point["composite"]),
            f_of(&point["baoma"]),
            f_of(&point["novice"]).or_else(|| f_of(&point["xiaobai"])),
            f_of(&point["retail"]).or_else(|| f_of(&point["sanhu"])),
            f_of(&ch["eastmoney"]), f_of(&ch["sina"]), f_of(&ch["ths"]),
            f_of(&ch["tgb"]).or_else(|| f_of(&ch["taoguba"])),
            f_of(&point["coverage"]), f_of(&point["confidence"]),
            f_of(&point["samplePosts"])
                .or_else(|| f_of(&point["sample_posts"]))
                .map(|v| v as i64),
            f_of(&point["sourceCount"])
                .or_else(|| f_of(&point["source_count"]))
                .map(|v| v as i64),
            point["methodology"].as_str().unwrap_or("legacy_imported")
                .to_string(),
            serde_json::to_string(&signals).unwrap(),
            detail.to_string(), updated);
        let changed = store.writer.with_conn("barometer legacy", |conn| {
            conn.execute(
                "INSERT OR IGNORE INTO barometer_daily(date,composite,\
                 baoma,xiaobai,sanhu,ch_eastmoney,ch_sina,ch_ths,ch_tgb,\
                 coverage,confidence,sample_posts,source_count,\
                 method_version,signals_json,detail_json,updated_at) \
                 VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,\
                 ?14,?15,?16,?17)",
                rusqlite::params![params.0, params.1, params.2, params.3,
                    params.4, params.5, params.6, params.7, params.8,
                    params.9, params.10, params.11, params.12, params.13,
                    params.14, params.15, params.16])
        });
        if changed.unwrap_or(0) > 0 { written += 1; }
    }
    written
}
pub fn cn_iso(now: i64) -> String {
    let t = cn(now);
    format!("{}T{:02}:{:02}:{:02}+08:00", t.date.iso(),
            t.hour, t.min, t.sec)
}
/// Legacy import when table empty (127.0.0.1:6000; upstream-gated:
/// shadow/upstream-off never dials it).
pub fn maybe_import_legacy(store: &Store, now: i64) -> usize {
    let count = store.query_one(
        "SELECT COUNT(*) FROM barometer_daily", &[],
        |r| r.get::<_, i64>(0)).unwrap_or(0);
    if count > 0 || !store.client.enabled() {
        return 0;
    }
    for path in ["/history.json", "/data/history.json", "/data.js"] {
        let url = format!("http://127.0.0.1:6000{path}");
        if let Ok(resp) = store.client.get(&url, None, 3.0, &[],
                                           now as f64) {
            let points = parse_legacy_payload(&resp.text());
            if !points.is_empty() {
                let written = import_history_points(store, &points, now);
                if written > 0 {
                    store.writer.with_conn("barometer meta", |conn| {
                        conn.execute(
                            "INSERT OR REPLACE INTO barometer_meta\
                             (key,value) VALUES('legacy_imported_at',?1)",
                            [cn_iso(now)])
                    });
                }
                return written;
            }
        }
    }
    0
}
pub fn prune_source_cache(store: &Store, now: i64) {
    let cutoff = cn_iso(now - 72 * 3600);
    store.writer.with_conn("barometer prune", |conn| conn.execute(
        "DELETE FROM barometer_source_cache WHERE fetched_at IS NULL \
         OR fetched_at<?1", [&cutoff]));
}
pub fn table_empty(store: &Store) -> bool {
    store.query_one("SELECT 1 FROM barometer_daily LIMIT 1", &[],
        |r| r.get::<_, i64>(0)).is_none()
}
pub fn has_date(store: &Store, day: &str) -> bool {
    store.query_one("SELECT 1 FROM barometer_daily WHERE date=?1",
        &[&day], |r| r.get::<_, i64>(0)).is_some()
}
pub fn due(now: i64, has_today: bool, empty: bool) -> bool {
    if empty { return true; }
    let t = cn(now);
    is_cn_trading_day(t.date) && (t.hour, t.min) >= (16, 30) && !has_today
}
pub fn next_slot(now: i64) -> i64 {
    let mut day = cn(now).date;
    for _ in 0..370 {
        let slot = epoch_at(DateTime { date: day, hour: 16, min: 30,
                                       sec: 0 }, 8);
        if slot > now && is_cn_trading_day(day) {
            return slot;
        }
        day = day.add(1);
    }
    now + 86400
}
// ---- runner/store integration (barometer/runner.py + store.py) ----

pub fn catalog() -> crate::baro_pipeline::SectorCatalog {
    crate::baro_pipeline::SectorCatalog {
        sectors: crate::baro_fetch::sectors_ordered(),
        parent_sector_count: crate::baro_fetch::PARENT_SECTORS.len(),
        catalog_version: crate::baro_fetch::SECTOR_CATALOG_VERSION,
        catalog_id: crate::baro_fetch::SECTOR_CATALOG_ID.to_string(),
    }
}
/// Specs in Python build_source_specs insertion order: market keys
/// first, then per-sector (catalog order) sector keys, first
/// occurrence wins (dict reassign keeps original position).
pub fn ordered_specs(specs: &Value, market_keys: &[String],
                     sector_keys: &Value,
                     catalog: &crate::baro_pipeline::SectorCatalog)
    -> Vec<(String, Value)> {
    let mut seen: HashSet<String> = HashSet::new();
    let mut out: Vec<(String, Value)> = Vec::new();
    let mut push = |key: &str, out: &mut Vec<(String, Value)>| {
        if seen.insert(key.to_string()) {
            if let Some(spec) = specs.get(key) {
                out.push((key.to_string(), spec.clone()));
            }
        }
    };
    for key in market_keys { push(key, &mut out); }
    for (sector_key, _) in &catalog.sectors {
        if let Some(keys) = sector_keys.get(sector_key)
            .and_then(|v| v.as_array()) {
            for key in keys.iter().filter_map(|v| v.as_str()) {
                push(key, &mut out);
            }
        }
    }
    out
}
pub fn load_forum_maps(store: &Store)
    -> crate::baro_fetch::BaroFetchState {
    let mut state = crate::baro_fetch::BaroFetchState::default();
    let rows: Vec<(String, String, String)> = store.query_map(
        "SELECT kind,map_key,value_json FROM barometer_forum_map",
        &[], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)));
    for (kind, key, value) in rows {
        let Ok(parsed) = serde_json::from_str::<Value>(&value)
            else { continue };
        if kind == "sina_bid" {
            state.sina_bids.insert(key, parsed);
        } else {
            state.ths_config.insert(key, parsed);
        }
    }
    state
}
pub fn save_forum_maps(store: &Store, sina: &Map<String, Value>,
                       ths: &Map<String, Value>, now: i64) {
    if sina.is_empty() && ths.is_empty() { return; }
    let rows: Vec<(&str, String, String)> =
        sina.iter().map(|(k, v)| ("sina_bid", k.clone(), v.to_string()))
            .chain(ths.iter().map(|(k, v)|
                ("ths_config", k.clone(), v.to_string()))).collect();
    let updated = cn_iso(now);
    store.writer.with_conn("barometer forum maps", |conn| {
        for (kind, key, value) in &rows {
            conn.execute(
                "INSERT OR REPLACE INTO barometer_forum_map(kind,map_key,value_json,updated_at) VALUES(?1,?2,?3,?4)",
                rusqlite::params![kind, key, value, updated])?;
        }
        Ok(rows.len())
    });
}
pub fn load_source_cache_raw(store: &Store) -> Value {
    let rows: Vec<(String, String)> = store.query_map(
        "SELECT source_key,payload_json FROM barometer_source_cache",
        &[], |r| Ok((r.get(0)?, r.get(1)?)));
    let mut raw = Map::new();
    for (key, payload) in rows {
        if let Ok(parsed) = serde_json::from_str::<Value>(&payload) {
            raw.insert(key, parsed);
        }
    }
    Value::Object(raw)
}
pub fn save_source_cache(store: &Store, serialized: &Value) {
    let Some(obj) = serialized.as_object() else { return };
    let rows: Vec<(String, String, String, Option<String>)> = obj.iter()
        .map(|(key, src)| (key.clone(),
            src["platform"].as_str().unwrap_or("").to_string(),
            src.to_string(),
            src["fetchedAt"].as_str().map(|s| s.to_string()))).collect();
    store.writer.with_conn("barometer source cache", |conn| {
        for (key, platform, payload, fetched) in &rows {
            conn.execute(
                "INSERT OR REPLACE INTO barometer_source_cache(source_key,platform,payload_json,fetched_at) VALUES(?1,?2,?3,?4)",
                rusqlite::params![key, platform, payload, fetched])?;
        }
        Ok(rows.len())
    });
}
pub fn load_history_points(store: &Store) -> Vec<Value> {
    let rows: Vec<(String, Option<String>)> = store.query_map(
        "SELECT date,detail_json FROM barometer_daily ORDER BY date",
        &[], |r| Ok((r.get(0)?, r.get(1)?)));
    rows.into_iter().filter_map(|(_, detail)| {
        let detail: Value = serde_json::from_str(
            detail.as_deref().unwrap_or("{}")).ok()?;
        let point = detail.get("history_point")?.clone();
        if point.is_object()
            && point["date"].as_str().map(|d| !d.is_empty())
                .unwrap_or(false) {
            Some(point)
        } else { None }
    }).collect()
}
/// store.snapshot_to_row: build_snapshot result -> daily row.
pub fn snapshot_to_row(snapshot: &Value) -> Value {
    let point = if snapshot["historyPoint"].is_object() {
        snapshot["historyPoint"].clone()
    } else { json!({}) };
    let diag = &snapshot["diagnostics"];
    let pick = |a: &Value, b: &Value| {
        if a.is_null() { b.clone() } else { a.clone() } };
    let failures: Vec<Value> = snapshot["failures"].as_array()
        .map(|a| a.iter().take(20).cloned().collect())
        .unwrap_or_default();
    json!({
        "date": pick(&point["date"], &snapshot["marketDate"]),
        "composite": snapshot["scores"]["composite"],
        "baoma": snapshot["scores"]["baoma"],
        "xiaobai": snapshot["scores"]["novice"],
        "sanhu": snapshot["scores"]["retail"],
        "channels": if snapshot["channels"].is_object() {
            snapshot["channels"].clone() } else { json!({}) },
        "coverage": pick(&point["coverage"], &diag["coverage"]),
        "confidence": pick(&point["confidence"],
                           &snapshot["confidence"]),
        "sample_posts": pick(&point["samplePosts"],
                             &diag["allSamplePosts"]),
        "source_count": pick(&point["sourceCount"],
                             &diag["sourceCount"]),
        "method_version": if point["methodology"].is_null() {
            json!(METHOD_VERSION)
        } else { point["methodology"].clone() },
        "signals": if snapshot["signals"].is_object() {
            snapshot["signals"].clone() } else { json!({}) },
        "detail": {
            "history_point": point,
            "diagnostics": {
                "platformCount": diag["platformCount"],
                "freshSourceCount": diag["freshSourceCount"],
                "cachedSourceCount": diag["cachedSourceCount"],
                "configuredSourceCount": diag["configuredSourceCount"],
                "availableSectorCount": diag["availableSectorCount"],
                "configuredSectorCount": diag["configuredSectorCount"],
                "fairnessModelVersion": diag["fairnessModelVersion"],
                "sectorCatalogId": diag["sectorCatalogId"],
                "calendarMode": diag["calendarMode"],
            },
            "failures": failures,
        },
        "updated_at": snapshot["updatedAt"],
    })
}
/// store.upsert_daily (overwrite = INSERT OR REPLACE).
pub fn upsert_daily(store: &Store, row: &Value, overwrite: bool,
                    now: i64) -> bool {
    let signals: HashMap<String, Option<f64>> = SIGNAL_KEYS.iter()
        .map(|k| (k.to_string(), f_of(&row["signals"][k]))).collect();
    let ch = &row["channels"];
    let params = (
        row["date"].as_str().unwrap_or("").to_string(),
        f_of(&row["composite"]), f_of(&row["baoma"]),
        f_of(&row["xiaobai"]), f_of(&row["sanhu"]),
        f_of(&ch["eastmoney"]), f_of(&ch["sina"]), f_of(&ch["ths"]),
        f_of(&ch["tgb"]), f_of(&row["coverage"]),
        f_of(&row["confidence"]),
        f_of(&row["sample_posts"]).map(|v| v as i64),
        f_of(&row["source_count"]).map(|v| v as i64),
        row["method_version"].as_str().unwrap_or(METHOD_VERSION)
            .to_string(),
        serde_json::to_string(&signals).unwrap(),
        if row["detail"].is_null() { "{}".to_string() }
            else { row["detail"].to_string() },
        row["updated_at"].as_str().map(|s| s.to_string())
            .unwrap_or_else(|| cn_iso(now)));
    let verb = if overwrite { "INSERT OR REPLACE" }
               else { "INSERT OR IGNORE" };
    let sql = format!(
        "{verb} INTO barometer_daily(date,composite,baoma,xiaobai,sanhu,ch_eastmoney,ch_sina,ch_ths,ch_tgb,coverage,confidence,sample_posts,source_count,method_version,signals_json,detail_json,updated_at) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17)");
    store.writer.with_conn("barometer daily", |conn| {
        conn.execute(&sql, rusqlite::params![
            params.0, params.1, params.2, params.3, params.4,
            params.5, params.6, params.7, params.8, params.9,
            params.10, params.11, params.12, params.13, params.14,
            params.15, params.16])
    }).map(|n| n > 0).unwrap_or(false)
}
/// One collection round (runner.run_once). Fails closed in shadow:
/// upstream or write gate off -> no dial, no write. Otherwise
/// legacy import -> load maps/cache/history -> build_snapshot
/// (>=3 fresh platforms gate inside) -> upsert daily -> save
/// maps -> prune source cache.
pub fn run_once(store: &Store, now: i64) -> Result<Value, String> {
    let imported = maybe_import_legacy(store, now);
    if !store.client.enabled() {
        return Err(SHADOW_UPSTREAM_GATE.to_string());
    }
    if !store.writer.enabled() {
        return Err(SHADOW_WRITE_GATE.to_string());
    }
    // Peak gate: never overlap beta daily/backfill; reclaim freed
    // collection buffers on the way out (success or failure).
    let peak = store.bg.peak_gate.lock().unwrap();
    let result = run_once_locked(store, now, imported);
    drop(peak);
    crate::workers::reclaim_memory();
    result
}

fn run_once_locked(store: &Store, now: i64, imported: usize)
    -> Result<Value, String> {
    let state = Mutex::new(load_forum_maps(store));
    let cached_value = crate::baro_fetch::restore_forum_cache(
        &load_source_cache_raw(store), now);
    let cached: BTreeMap<String, Value> = cached_value.as_object()
        .map(|o| o.iter().map(|(k, v)| (k.clone(), v.clone()))
            .collect())
        .unwrap_or_default();
    let history = load_history_points(store);
    let (specs, market_keys, sector_keys) =
        crate::baro_fetch::build_source_specs()?;
    let catalog = catalog();
    let sector_source_keys: BTreeMap<String, Vec<String>> =
        sector_keys.as_object().map(|o| o.iter().map(|(k, v)| {
            (k.clone(), v.as_array().map(|a| a.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()).unwrap_or_default())
        }).collect()).unwrap_or_default();
    let input = crate::baro_pipeline::SnapshotInput {
        now_epoch: now,
        cached,
        history,
        specs: ordered_specs(&specs, &market_keys, &sector_keys,
                             &catalog),
        market_keys,
        sector_source_keys,
        catalog,
    };
    let client = store.client.clone();
    // fetch_source needs &mut state; clone-per-fetch + merge-back
    // keeps platform parallelism (Python mutates globals under GIL;
    // duplicate discovery races are benign there and here).
    let fetch = |spec: &Value| -> Result<Value, String> {
        let mut local = state.lock().unwrap().clone();
        let result = crate::baro_fetch::fetch_source(
            &client, &mut local, spec, now);
        let mut guard = state.lock().unwrap();
        for (k, v) in local.sina_bids { guard.sina_bids.insert(k, v); }
        for (k, v) in local.ths_config { guard.ths_config.insert(k, v); }
        if local.ths_api_base.is_some() {
            guard.ths_api_base = local.ths_api_base;
        }
        result
    };
    let persist_cache = |serialized: Value| {
        save_source_cache(store, &serialized);
    };
    let persist_mappings = || {
        let (sina, ths) = {
            let guard = state.lock().unwrap();
            (guard.sina_bids.clone(), guard.ths_config.clone())
        };
        save_forum_maps(store, &sina, &ths, now);
    };
    let snapshot = crate::baro_pipeline::build_snapshot(
        &input, &fetch, Some(&persist_cache),
        Some(&persist_mappings))?;
    let row = snapshot_to_row(&snapshot);
    if !upsert_daily(store, &row, true, now) {
        return Err("barometer daily upsert wrote no row".to_string());
    }
    persist_mappings();
    prune_source_cache(store, now);
    Ok(json!({
        "date": row["date"], "composite": row["composite"],
        "confidence": row["confidence"],
        "sample_posts": row["sample_posts"],
        "source_count": row["source_count"],
        "imported": imported,
        "failures": snapshot["failures"].as_array()
            .map(|a| a.len()).unwrap_or(0),
    }))
}
/// Golden fixture runner: `baro-golden <fixture.json>` scores the
/// synthetic results with score_results_as_of (no DB/upstream).
/// Fixture: {as_of_epoch, record_type?, results, market_keys?,
/// sector_source_keys?}; keys default to build_source_specs.
pub fn golden_score_file(path: &str) -> Result<String, String> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| e.to_string())?;
    let fixture: Value = serde_json::from_str(&text)
        .map_err(|e| e.to_string())?;
    let results: BTreeMap<String, Value> = fixture["results"]
        .as_object().ok_or("fixture.results missing")?
        .iter().map(|(k, v)| (k.clone(), v.clone())).collect();
    let (_, default_market, default_sector) =
        crate::baro_fetch::build_source_specs()?;
    let market_keys: Vec<String> = fixture["market_keys"].as_array()
        .map(|a| a.iter().filter_map(|v| v.as_str()
            .map(|s| s.to_string())).collect())
        .unwrap_or(default_market);
    let sector_source_keys: BTreeMap<String, Vec<String>> =
        fixture["sector_source_keys"].as_object()
            .unwrap_or_else(|| default_sector.as_object().unwrap())
            .iter().map(|(k, v)| (k.clone(), v.as_array()
                .map(|a| a.iter().filter_map(|x| x.as_str()
                    .map(|s| s.to_string())).collect())
                .unwrap_or_default())).collect();
    let scored = crate::baro_pipeline::score_results_as_of(
        &results, &market_keys, &sector_source_keys, &catalog(),
        fixture["as_of_epoch"].as_i64()
            .ok_or("fixture.as_of_epoch missing")?,
        fixture["record_type"].as_str().unwrap_or("measured"))?;
    serde_json::to_string(&scored).map_err(|e| e.to_string())
}


#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn legacy_parse_and_due() {
        let pts = parse_legacy_payload(
            "window.INDEX_DATA = {\"history\":[{\"date\":\"2026-12-24\",\
             \"composite\":55.0}]};");
        assert_eq!(pts.len(), 1);
        // 2026-12-24 is Thursday; 17:00 CST due when no row
        let now = epoch_at(DateTime {
            date: Date { y: 2026, m: 12, d: 24 },
            hour: 17, min: 0, sec: 0 }, 8);
        assert!(due(now, false, false));
        assert!(!due(now, true, false));
        assert!(due(now, true, true));
        assert!(next_slot(now) > now);
    }
    #[test]
    fn snapshot_row_and_ordered_specs() {
        let snap = json!({
            "marketDate": "2026-12-24",
            "scores": {"composite": 55, "baoma": 54, "novice": 56,
                       "retail": 55},
            "channels": {"eastmoney": 60.0, "sina": null,
                         "ths": 52.0, "tgb": 58.0},
            "signals": {"optimism": 57.0},
            "confidence": 80, "updatedAt": "2026-12-24T16:30:00+08:00",
            "historyPoint": {"date": "2026-12-24", "coverage": 96.7,
                "confidence": 81, "samplePosts": 100,
                "sourceCount": 300, "methodology": "m"},
            "diagnostics": {"platformCount": 4},
            "failures": ["a", "b"]});
        let row = snapshot_to_row(&snap);
        assert_eq!(row["date"], "2026-12-24");
        assert_eq!(row["xiaobai"], 56);
        assert_eq!(row["coverage"], 96.7);
        assert_eq!(row["confidence"], 81);
        assert_eq!(row["detail"]["failures"].as_array().unwrap().len(), 2);
        let (specs, market, sector) =
            crate::baro_fetch::build_source_specs().unwrap();
        let ordered = ordered_specs(&specs, &market, &sector,
                                    &catalog());
        assert_eq!(ordered.len(),
                   specs.as_object().unwrap().len());
        assert_eq!(ordered[0].0, market[0]);
        let mut seen = HashSet::new();
        assert!(ordered.iter().all(|(k, _)| seen.insert(k.clone())));
    }
    #[test]
    fn run_once_shadow_gates_write_nothing() {
        use std::sync::Arc;
        let mk = |tag: &str, client: crate::upstream::UpstreamClient,
                  write: bool| {
            let path = std::env::temp_dir().join(format!(
                "fund-baro-{tag}-{}.db", std::process::id()));
            let _ = std::fs::remove_file(&path);
            let path = path.to_string_lossy().to_string();
            (Store {
                db_path: Arc::new(path.clone()),
                client: Arc::new(client),
                caches: Arc::new(crate::store::Caches::default()),
                writer: Arc::new(crate::writeback::DbWriter::new(
                    &path, write)),
                bg: Arc::new(crate::workers::BgState::new(false)),
            }, path)
        };
        let now = epoch_at(DateTime {
            date: Date { y: 2026, m: 12, d: 24 },
            hour: 17, min: 0, sec: 0 }, 8);
        // upstream off (writer on): no dial, no DB created
        let (store, path) = mk("up", crate::upstream::UpstreamClient::new(
            Box::new(crate::upstream::DisabledTransport)), true);
        assert_eq!(run_once(&store, now).unwrap_err(),
                   SHADOW_UPSTREAM_GATE);
        assert!(!std::path::Path::new(&path).exists());
        // write off (upstream fixture on): gate before collection
        let (store, path) = mk("wr", crate::upstream::UpstreamClient::new(
            Box::new(crate::upstream::FixtureTransport::new(vec![]))),
            false);
        assert_eq!(run_once(&store, now).unwrap_err(),
                   SHADOW_WRITE_GATE);
        assert!(!std::path::Path::new(&path).exists());
    }
}
