//! 晴雨表历史 / 板块热度 / 管线纯逻辑（块 D）。
//!
//! Ported from china-retail-barometer (MIT License), via the Python
//! modules `barometer/history_engine.py`, `barometer/sector_heat.py`
//! and `barometer/pipeline.py` (plus the pure helpers they lean on
//! from `trading_calendar.py`, `common.py` scoring-day rules and
//! `fetchers.py` cache predicates). Python dicts map to
//! `serde_json::Value` objects throughout; numbers that Python
//! rounds use bankers rounding (`timeutil::py_round`).
//!
//! Sibling modules (integrated; adapters in score_results_as_of
//! convert BTreeMap->Value, &[String]->&[&str], epoch->Option,
//! inject baro_fairness::aggregate_channel_fairness as
//! FairAggregator into baro_scoring::score_fair_group).
//! Original assumed sibling modules (parallel blocks; this file only calls
//! them, it does not define them). Signatures mirror the Python
//! functions of the same name, with dicts as `Value`, datetimes as
//! epoch seconds (CN = UTC+8) and dates as `timeutil::Date`:
//!
//! ```text
//! crate::baro_scoring::merge_posts(
//!     results: &BTreeMap<String, Value>, source_keys: &[String])
//!     -> Vec<Value>
//! crate::baro_scoring::source_analysis(
//!     posts: &[Value], as_of_epoch: i64, record_type: &str)
//!     -> Option<Value>
//! crate::baro_scoring::build_platform_calibration(
//!     results: &BTreeMap<String, Value>, as_of_epoch: i64,
//!     record_type: &str) -> Value
//! crate::baro_scoring::build_daily_calibrated_source_rows(
//!     results: &BTreeMap<String, Value>,
//!     analyses: &BTreeMap<String, Option<Value>>,
//!     trading_days: &[Date], as_of_epoch: i64) -> Value
//! crate::baro_scoring::analyze_group(
//!     posts: &[Value], calibration: &Value, as_of_epoch: i64,
//!     record_type: &str) -> Value
//! crate::baro_scoring::aggregate_sector_parents(
//!     sectors: &[Value]) -> Vec<Value>
//! crate::baro_scoring::source_public_info(result: &Value) -> Value
//! crate::baro_fairness::score_fair_group(
//!     results: &BTreeMap<String, Value>, source_keys: &[String],
//!     analyses: &BTreeMap<String, Option<Value>>,
//!     daily_rows: &Value,
//!     unit_for_source: &BTreeMap<String, String>,
//!     unit_names: &Value, trading_days: &[Date],
//!     channel_specs: &Value) -> Value
//! crate::baro_fairness::score_personas(
//!     signals: &Value, breadth: f64) -> Value
//! crate::baro_fairness::CHANNEL_MODEL_VERSION: &str
//! ```
//!
//! Integration notes / deliberate deviations:
//! * Registered in main.rs with the sibling baro_* modules;
//!   barometer::run_once is the collection entry point.
//! * The sector catalog and the source-spec plan are injected
//!   (`SectorCatalog`, `SnapshotInput::specs`) instead of read from
//!   Python module globals, preserving catalog/spec order.
//! * `serde_json` without `preserve_order` sorts object keys;
//!   Python insertion order is not preserved in emitted JSON
//!   (semantically identical, byte order differs).
//! * Where Python raises `KeyError`/`ValueError` on malformed
//!   input (missing diagnostics fields, non-numeric strings in
//!   `int(...)`, non-canonical dates), this port falls back to
//!   `null`/0/default or skips the row, except the documented
//!   `Result` errors (unknown record type, invalid as-of/history
//!   date, no scorable text, fresh-source gate).
//! * `accumulate_taoguba_snapshots` keys id-less posts by their
//!   normalized title instead of `sha256(normalized title)`
//!   (no sha2 dependency); the dedupe partition is the same.
//! * Post `published` stays an ISO string in `Value` (Python
//!   holds a `datetime`); `serialize_forum_cache` strips it either
//!   way, exactly like Python.

use crate::timeutil::{civil_from_days, cn, epoch_at, py_round, Date, DateTime};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet, VecDeque};
use std::sync::{mpsc, Arc, Mutex};

#[allow(unused_imports)]
pub use crate::barometer_core::{
    confidence_from_coverage, coverage_details, normalized_weighted_average, CoverageInput,
};

// ----------------------------------------------------------------
// Value helpers (Python truthiness / coercion semantics)
// ----------------------------------------------------------------

fn get<'a>(v: &'a Value, key: &str) -> Option<&'a Value> {
    v.as_object().and_then(|m| m.get(key))
}
fn get2<'a>(v: Option<&'a Value>, key: &str) -> Option<&'a Value> {
    v.and_then(|v| get(v, key))
}
fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|x| x != 0.0).unwrap_or(false),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(m)) => !m.is_empty(),
    }
}
/// Python `float(value)` where it succeeds, else None.
fn fnum(v: Option<&Value>) -> Option<f64> {
    match v {
        Some(Value::Bool(b)) => Some(if *b { 1.0 } else { 0.0 }),
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::String(s)) => s.trim().parse::<f64>().ok(),
        _ => None,
    }
}
fn fnum_or(v: Option<&Value>, default: f64) -> f64 {
    fnum(v).unwrap_or(default)
}
/// sector_heat._number: non-finite also falls back.
fn number(v: Option<&Value>, default: f64) -> f64 {
    match fnum(v) {
        Some(x) if x.is_finite() => x,
        _ => default,
    }
}
/// Python `int(value or default)` for the shapes that occur here.
fn inum(v: Option<&Value>, default: i64) -> i64 {
    if truthy(v) {
        fnum(v).map(|x| x as i64).unwrap_or(default)
    } else {
        default
    }
}
/// Python `str(value or "")`.
fn str_or_empty(v: Option<&Value>) -> String {
    if !truthy(v) {
        return String::new();
    }
    str_py(v)
}
/// Python `str(value)` for scalar shapes; containers render as JSON
/// (Python would render a repr — only hit on malformed input).
fn str_py(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => "None".to_string(),
        Some(Value::Bool(b)) => if *b { "True" } else { "False" }.to_string(),
        Some(Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
    }
}
fn clone_or_null(v: Option<&Value>) -> Value {
    v.cloned().unwrap_or(Value::Null)
}
fn set(v: &mut Value, key: &str, val: Value) {
    if let Some(m) = v.as_object_mut() {
        m.insert(key.to_string(), val);
    }
}
fn merge(base: &Value, overrides: Value) -> Value {
    let mut out = match base.as_object() {
        Some(m) => m.clone(),
        None => Map::new(),
    };
    if let Some(m) = overrides.as_object() {
        for (k, val) in m {
            out.insert(k.clone(), val.clone());
        }
    }
    Value::Object(out)
}
fn array_of(v: Option<&Value>) -> Vec<Value> {
    match v {
        Some(Value::Array(a)) => a.clone(),
        _ => Vec::new(),
    }
}

// ----------------------------------------------------------------
// clamp / round1 (history_engine + sector_heat + common)
// ----------------------------------------------------------------

pub fn clamp(value: f64, low: f64, high: f64) -> f64 {
    // Rust f64::min/max ignore NaN, matching Python
    // max(low, min(high, nan)) == high.
    low.max(high.min(value))
}
fn clamp100(value: f64) -> f64 {
    clamp(value, 0.0, 100.0)
}
/// common/sector_heat round1: round(clamp(value), 1).
pub fn round1(value: f64) -> f64 {
    py_round(clamp100(value), 1)
}
/// history_engine round1(value, default): unparseable -> default.
pub fn round1_opt(value: Option<&Value>, default: f64) -> f64 {
    match fnum(value) {
        Some(x) => round1(x),
        None => round1(default),
    }
}

// ----------------------------------------------------------------
// Trading calendar (trading_calendar.py; SSE 2025/2026 official)
// ----------------------------------------------------------------

const OFFICIAL_HOLIDAY_RANGES: &[(i64, u32, u32, i64, u32, u32)] = &[
    (2025, 1, 1, 2025, 1, 1),
    (2025, 1, 28, 2025, 2, 4),
    (2025, 4, 4, 2025, 4, 6),
    (2025, 5, 1, 2025, 5, 5),
    (2025, 5, 31, 2025, 6, 2),
    (2025, 10, 1, 2025, 10, 8),
    (2026, 1, 1, 2026, 1, 3),
    (2026, 2, 15, 2026, 2, 23),
    (2026, 4, 4, 2026, 4, 6),
    (2026, 5, 1, 2026, 5, 5),
    (2026, 6, 19, 2026, 6, 21),
    (2026, 9, 25, 2026, 9, 27),
    (2026, 10, 1, 2026, 10, 7),
];

pub fn calendar_mode(day: Date) -> &'static str {
    if day.y == 2025 || day.y == 2026 {
        "official_sse"
    } else {
        "weekday_fallback"
    }
}
pub fn is_trading_day(day: Date) -> bool {
    if day.weekday() >= 5 {
        return false;
    }
    if day.y == 2025 || day.y == 2026 {
        for &(sy, sm, sd, ey, em, ed) in OFFICIAL_HOLIDAY_RANGES {
            let start = Date {
                y: sy,
                m: sm,
                d: sd,
            };
            let end = Date {
                y: ey,
                m: em,
                d: ed,
            };
            if day >= start && day <= end {
                return false;
            }
        }
    }
    true
}
pub fn latest_trading_day(mut day: Date) -> Date {
    while !is_trading_day(day) {
        day = day.add(-1);
    }
    day
}
pub fn previous_trading_days(day: Date, count: usize, include_current: bool) -> Vec<Date> {
    let mut out = Vec::new();
    if count == 0 {
        return out;
    }
    let mut current = if include_current { day } else { day.add(-1) };
    while out.len() < count {
        if is_trading_day(current) {
            out.push(current);
        }
        current = current.add(-1);
    }
    out
}
/// trading_calendar.trading_day_gap: 0 when end <= start.
pub fn trading_day_gap_calendar(start: Date, end: Date) -> i64 {
    if end <= start {
        return 0;
    }
    let mut count = 0;
    let mut current = start.add(1);
    while current <= end {
        if is_trading_day(current) {
            count += 1;
        }
        current = current.add(1);
    }
    count
}
/// scoring.trading_day_gap (the one pipeline imports): minimum 1.
pub fn trading_day_gap_scoring(previous: Date, current: Date) -> i64 {
    if current <= previous {
        return 1;
    }
    trading_day_gap_calendar(previous, current).max(1)
}
/// common.scoring_market_day: before 15:10 CN on a trading day the
/// snapshot belongs to the previous completed session.
pub fn scoring_market_day(as_of_epoch: i64) -> Date {
    let local = cn(as_of_epoch);
    if is_trading_day(local.date) && (local.hour, local.min) < (15, 10) {
        latest_trading_day(local.date.add(-1))
    } else {
        latest_trading_day(local.date)
    }
}
/// common.scoring_trading_days: three sessions, newest first.
pub fn scoring_trading_days(as_of_epoch: i64) -> Vec<Date> {
    previous_trading_days(scoring_market_day(as_of_epoch), 3, true)
}

// ----------------------------------------------------------------
// ISO date / datetime parsing (history_engine.as_of_datetime,
// common.parse_time subsets)
// ----------------------------------------------------------------

/// Strict YYYY-MM-DD with a real calendar day.
pub fn parse_date(text: &str) -> Option<Date> {
    let b = text.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    if !b
        .iter()
        .enumerate()
        .all(|(i, c)| i == 4 || i == 7 || c.is_ascii_digit())
    {
        return None;
    }
    let day = Date {
        y: text[0..4].parse().ok()?,
        m: text[5..7].parse().ok()?,
        d: text[8..10].parse().ok()?,
    };
    if !(1..=12).contains(&day.m) || !(1..=31).contains(&day.d) {
        return None;
    }
    if civil_from_days(day.days()) != day {
        return None;
    }
    Some(day)
}

#[derive(Clone, Copy, Debug)]
pub struct ParsedInstant {
    pub epoch_us: i64,
    pub cn_date: Date,
    pub cn_hms: (u32, u32, u32),
    pub cn_micro: u32,
}

fn instant_from_epoch_us(epoch_us: i64) -> ParsedInstant {
    let cn_us = epoch_us + 8 * 3600 * 1_000_000;
    let days = cn_us.div_euclid(86400 * 1_000_000);
    let rem = cn_us.rem_euclid(86400 * 1_000_000);
    ParsedInstant {
        epoch_us,
        cn_date: civil_from_days(days),
        cn_hms: (
            (rem / 3_600_000_000) as u32,
            ((rem % 3_600_000_000) / 60_000_000) as u32,
            ((rem % 60_000_000) / 1_000_000) as u32,
        ),
        cn_micro: (rem % 1_000_000) as u32,
    }
}

/// Parse an ISO date/datetime. Date-only means end-of-day when
/// `date_only_end` (as_of semantics) and midnight otherwise
/// (parse_time semantics). Naive datetimes are CN time.
fn parse_iso_instant(text: &str, date_only_end: bool) -> Option<ParsedInstant> {
    let text = text.trim();
    if let Some(day) = parse_date(text) {
        let (h, mi, s, micro) = if date_only_end {
            (23, 59, 59, 999_999)
        } else {
            (0, 0, 0, 0)
        };
        let epoch = epoch_at(
            DateTime {
                date: day,
                hour: h,
                min: mi,
                sec: s,
            },
            8,
        );
        return Some(instant_from_epoch_us(epoch * 1_000_000 + micro));
    }
    let bytes = text.as_bytes();
    if bytes.len() < 16 || (bytes[10] != b'T' && bytes[10] != b' ') {
        return None;
    }
    let day = parse_date(&text[0..10])?;
    let rest = &text[11..];
    // Split off a trailing Z or ±HH:MM[:SS] offset.
    let (time_part, offset_sec) = if let Some(stripped) = rest.strip_suffix('Z') {
        (stripped, 0i64)
    } else if let Some(pos) = rest.rfind(['+', '-']) {
        if pos == 0 {
            return None;
        }
        let off = &rest[pos..];
        let sign: i64 = if off.starts_with('-') { -1 } else { 1 };
        let mut parts = off[1..].split(':');
        let oh: i64 = parts.next()?.parse().ok()?;
        let om: i64 = parts.next().unwrap_or("0").parse().ok()?;
        let os: i64 = parts.next().unwrap_or("0").parse().ok()?;
        if parts.next().is_some() || oh > 23 || om > 59 || os > 59 {
            return None;
        }
        (&rest[..pos], sign * (oh * 3600 + om * 60 + os))
    } else {
        (rest, 8 * 3600)
    };
    let (hms, micro) = match time_part.split_once('.') {
        Some((hms, frac)) => {
            if frac.is_empty() || !frac.bytes().all(|c| c.is_ascii_digit()) {
                return None;
            }
            let mut digits = frac.to_string();
            digits.truncate(6);
            while digits.len() < 6 {
                digits.push('0');
            }
            (hms, digits.parse::<i64>().ok()?)
        }
        None => (time_part, 0),
    };
    let mut parts = hms.split(':');
    let hour: u32 = parts.next()?.parse().ok()?;
    let min: u32 = parts.next()?.parse().ok()?;
    let sec: u32 = parts.next().unwrap_or("0").parse().ok()?;
    if parts.next().is_some() || hour > 23 || min > 59 || sec > 59 {
        return None;
    }
    let wall = day.days() * 86400 + hour as i64 * 3600 + min as i64 * 60 + sec as i64;
    Some(instant_from_epoch_us(
        (wall - offset_sec) * 1_000_000 + micro,
    ))
}

/// history_engine.as_of_datetime, rendered as CN ISO text.
pub fn as_of_datetime(text: &str) -> Result<String, String> {
    let parsed =
        parse_iso_instant(text, true).ok_or_else(|| format!("无效的 as_of 日期：{text}"))?;
    Ok(format_instant_cn(&parsed))
}
fn format_instant_cn(parsed: &ParsedInstant) -> String {
    let (h, mi, s) = parsed.cn_hms;
    if parsed.cn_micro == 0 {
        format!("{}T{h:02}:{mi:02}:{s:02}+08:00", parsed.cn_date.iso())
    } else {
        format!(
            "{}T{h:02}:{mi:02}:{s:02}.{:06}+08:00",
            parsed.cn_date.iso(),
            parsed.cn_micro
        )
    }
}
fn cn_iso(epoch: i64) -> String {
    let t = cn(epoch);
    format!(
        "{}T{:02}:{:02}:{:02}+08:00",
        t.date.iso(),
        t.hour,
        t.min,
        t.sec
    )
}
/// history_engine.visible_at: strictly excludes future text;
/// age must lie within [0, lookback_days].
pub fn visible_at(
    published_epoch_us: i64,
    as_of: &str,
    lookback_days: i64,
) -> Result<bool, String> {
    let cutoff =
        parse_iso_instant(as_of, true).ok_or_else(|| format!("无效的 as_of 日期：{as_of}"))?;
    let age_us = cutoff.epoch_us - published_epoch_us;
    Ok(age_us >= 0 && age_us <= lookback_days * 86400 * 1_000_000)
}
/// common.parse_time subset -> epoch microseconds.
fn parse_time_epoch_us(value: Option<&Value>) -> Option<i64> {
    match value {
        Some(Value::Number(_)) => {
            let mut n = fnum(value)?;
            if n > 10_000_000_000.0 {
                n /= 1000.0;
            }
            Some((n * 1_000_000.0) as i64)
        }
        Some(Value::String(s)) => {
            let text = s.trim();
            if !text.is_empty() && text.bytes().all(|c| c.is_ascii_digit()) {
                let mut n: f64 = text.parse().ok()?;
                if n > 10_000_000_000.0 {
                    n /= 1000.0;
                }
                return Some((n * 1_000_000.0) as i64);
            }
            // "%Y/%m/%d %H:%M" fallback shape.
            let normalized = if text.len() >= 10 && text.as_bytes()[4] == b'/' {
                let mut t = text.to_string();
                t.replace_range(4..5, "-");
                if t.len() >= 8 {
                    t.replace_range(7..8, "-");
                }
                t
            } else {
                text.to_string()
            };
            parse_iso_instant(&normalized, false).map(|p| p.epoch_us)
        }
        _ => None,
    }
}

// ----------------------------------------------------------------
// history_engine.py
// ----------------------------------------------------------------

pub const HISTORY_SCHEMA_VERSION: i64 = 5;
pub const HISTORY_LIMIT: i64 = 365;
pub const SCORE_KEYS: [&str; 4] = ["baoma", "novice", "retail", "composite"];
/// history_engine SIGNAL_KEYS (six, panic included). Pipeline's
/// lexicon SIGNAL_KEYS has five; see PIPELINE_SIGNAL_KEYS.
pub const HISTORY_SIGNAL_KEYS: [&str; 6] = [
    "optimism",
    "fomo",
    "panic",
    "newcomer",
    "intensity",
    "attention",
];
pub const MEASURED: &str = "measured";
pub const ESTIMATED: &str = "estimated";
pub const QUALITY_MEASURED: &str = "measured";
pub const QUALITY_USABLE: &str = "usable";
pub const QUALITY_PROVISIONAL: &str = "provisional";
pub const MIN_ARCHIVE_COMPLETENESS: f64 = 70.0;
pub const MIN_ESTIMATED_CONFIDENCE: i64 = 55;
pub const MIN_RECENT_PUBLISHED_PLATFORMS: i64 = 2;

pub fn record_type_of(point: &Value) -> &'static str {
    let explicit = str_or_empty(get(point, "type")).to_lowercase();
    if explicit == MEASURED {
        return MEASURED;
    }
    if explicit == ESTIMATED {
        return ESTIMATED;
    }
    let mode = str_or_empty(get(point, "mode")).to_lowercase();
    if truthy(get(point, "isEstimated")) || mode == "estimated" || mode == "retrospective" {
        return ESTIMATED;
    }
    // 旧版无类型的点来自当日一键更新，应按实测保护。
    MEASURED
}

pub fn quality_status_of(point: &Value) -> &'static str {
    if record_type_of(point) == MEASURED {
        return QUALITY_MEASURED;
    }
    let explicit = str_or_empty(get(point, "qualityStatus")).to_lowercase();
    if explicit == QUALITY_USABLE {
        return QUALITY_USABLE;
    }
    if explicit == QUALITY_PROVISIONAL {
        return QUALITY_PROVISIONAL;
    }
    let confidence = fnum_or(get(point, "confidence"), 0.0);
    if confidence >= MIN_ESTIMATED_CONFIDENCE as f64 {
        QUALITY_USABLE
    } else {
        QUALITY_PROVISIONAL
    }
}

/// history_engine.retrospective_quality: frozen three-gate check.
pub fn retrospective_quality(
    archive_completeness: Option<f64>,
    confidence: i64,
    recent_published_platform_count: Option<i64>,
    recent_published_platforms: Option<&[String]>,
) -> (&'static str, Value) {
    let archive_pct = py_round(
        clamp(archive_completeness.unwrap_or(0.0), 0.0, 1.0) * 100.0,
        1,
    );
    let platform_count = recent_published_platform_count.unwrap_or(0).max(0);
    let platforms: Vec<String> = recent_published_platforms
        .unwrap_or(&[])
        .iter()
        .filter(|s| !s.is_empty())
        .cloned()
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    let checks = [
        (
            "archiveCompleteness",
            archive_pct >= MIN_ARCHIVE_COMPLETENESS,
        ),
        ("confidence", confidence >= MIN_ESTIMATED_CONFIDENCE),
        (
            "recent7PublishedPlatformCount",
            platform_count >= MIN_RECENT_PUBLISHED_PLATFORMS,
        ),
    ];
    let reasons: Vec<&str> = checks
        .iter()
        .filter(|(_, passed)| !passed)
        .map(|(key, _)| *key)
        .collect();
    let status = if reasons.is_empty() {
        QUALITY_USABLE
    } else {
        QUALITY_PROVISIONAL
    };
    (
        status,
        json!({
            "archiveCompleteness": archive_pct,
            "archiveCompletenessThreshold": MIN_ARCHIVE_COMPLETENESS,
            "confidence": confidence,
            "confidenceThreshold": MIN_ESTIMATED_CONFIDENCE,
            "recent7PublishedPlatformCount": platform_count,
            "recent7PublishedPlatformThreshold": MIN_RECENT_PUBLISHED_PLATFORMS,
            "recent7PublishedPlatforms": platforms,
            "publishedWindowDays": 7,
            "usesPublishedAt": true,
            "passed": reasons.is_empty(),
            "failedChecks": reasons,
        }),
    )
}

fn scores_of(values: &Value) -> Value {
    let mut out = Map::new();
    for key in SCORE_KEYS {
        let v = fnum_or(get(values, key), 0.0);
        out.insert(key.to_string(), json!(py_round(clamp100(v), 0) as i64));
    }
    Value::Object(out)
}
fn signals_of(values: &Value) -> Value {
    let mut out = Map::new();
    for key in HISTORY_SIGNAL_KEYS {
        out.insert(key.to_string(), json!(round1_opt(get(values, key), 50.0)));
    }
    for key in ["heat", "breadth"] {
        if get(values, key).is_some() {
            out.insert(key.to_string(), json!(round1_opt(get(values, key), 50.0)));
        }
    }
    Value::Object(out)
}
fn object_or_null(v: Option<&Value>) -> Option<&Value> {
    v.filter(|v| v.is_object())
}
fn first_not_null<'a>(a: Option<&'a Value>, b: Option<&'a Value>) -> Option<&'a Value> {
    match a {
        Some(v) if !v.is_null() => Some(v),
        _ => b,
    }
}
fn available_of(item: &Value, default: bool) -> bool {
    match get(item, "available") {
        Some(v) => truthy(Some(v)),
        None => default,
    }
}

const HEAT_MODEL_KEYS: [&str; 30] = [
    "version",
    "status",
    "marketAnchor",
    "activityIndex",
    "volumeFactor",
    "relativeLatent",
    "heatTier",
    "percentile",
    "robustZ",
    "reliability",
    "dispersionGate",
    "crossSectionMedian",
    "crossSectionMAD",
    "crossSectionP90P10",
    "noiseFloor",
    "rawRelativeHeat",
    "rawFinalHeat",
    "rawAbsoluteHeat",
    "temporalSmoothing",
    "temporalAlpha",
    "temporalGapDays",
    "temporalEffectiveAlpha",
    "relativeDailyCap",
    "finalDailyCap",
    "weights",
    "previousRelativeHeat",
    "previousFinalHeat",
    "usesMarketPrice",
    "formalPersonaScoresChanged",
    "rankEligible",
];
const FAIRNESS_KEYS: [&str; 7] = [
    "modelVersion",
    "reliabilityPercent",
    "confidenceLabel",
    "weightedCompanyCoverage",
    "rankEligible",
    "stabilityBand",
    "flags",
];

/// history_engine.compact_sector_snapshot.
pub fn compact_sector_snapshot(
    item: &Value,
    record_type: &str,
    archive_completeness: Option<f64>,
) -> Value {
    let metrics = object_or_null(get(item, "metrics"));
    let scores = object_or_null(get(item, "scores"))
        .cloned()
        .unwrap_or(json!({}));
    let signals = object_or_null(get(item, "signals"))
        .cloned()
        .unwrap_or(json!({}));
    let source_count = inum(get2(metrics, "sourceCount"), 0);
    let platform_count = inum(get2(metrics, "platformCount"), 0);
    let sample_posts = inum(get2(metrics, "samplePosts"), 0);
    let available = available_of(item, sample_posts > 0);
    let details = coverage_details(&CoverageInput {
        platform_count,
        expected_platform_count: 3,
        source_count,
        expected_source_count: inum(get(item, "expectedSourceCount"), 5),
        sector_count: if available { 1 } else { 0 },
        expected_sector_count: 1,
        sample_posts,
        fresh_source_count: None,
        archive_completeness: if record_type == ESTIMATED {
            archive_completeness
        } else {
            None
        },
    });
    let heat_model = object_or_null(get(item, "heatModel"));
    let mut compact_heat_model = Map::new();
    for key in HEAT_MODEL_KEYS {
        if let Some(v) = get2(heat_model, key) {
            compact_heat_model.insert(key.to_string(), v.clone());
        }
    }
    let display_heat = first_not_null(get(item, "heat"), get(&signals, "heat"));
    let legacy_heat = first_not_null(get(item, "legacyHeat"), get(&signals, "heat"));
    let absolute_heat = first_not_null(get(item, "absoluteHeat"), legacy_heat);
    let relative_heat = first_not_null(get(item, "relativeHeat"), None);
    let mut representatives = Vec::new();
    for company in array_of(get(item, "representativeCompanies"))
        .iter()
        .take(3)
    {
        if !company.is_object() {
            continue;
        }
        let mut row = Map::new();
        for key in ["code", "name", "role"] {
            if let Some(v) = get(company, key) {
                row.insert(key.to_string(), v.clone());
            }
        }
        representatives.push(Value::Object(row));
    }
    let key = str_or_empty(get(item, "key"));
    let name = {
        let n = str_or_empty(get(item, "name"));
        if n.is_empty() {
            key.clone()
        } else {
            n
        }
    };
    let mut result = json!({
        "key": key,
        "name": name,
        "parentKey": str_or_empty(get(item, "parentKey")),
        "parentName": str_or_empty(get(item, "parentName")),
        "description": str_or_empty(get(item, "description")),
        "representativeCompanies": representatives,
        "available": available,
        "scores": scores_of(&scores),
        "signals": signals_of(&signals),
        "heat": round1_opt(display_heat, 50.0),
        "legacyHeat": round1_opt(legacy_heat, 50.0),
        "absoluteHeat": round1_opt(absolute_heat, 50.0),
        "relativeHeat": round1_opt(relative_heat, 50.0),
        "heatRank": match get(item, "heatRank") {
            Some(v) if !v.is_null() => json!(inum(Some(v), 0)),
            _ => Value::Null,
        },
        "heatTier": str_or_empty(get(item, "heatTier")),
        "direction": round1_opt(get(&signals, "optimism"), 50.0),
        "coverage": details["score"].clone(),
        "confidence": confidence_from_coverage(&details, record_type),
        "samplePosts": sample_posts,
        "platformCount": platform_count,
        "sourceCount": source_count,
    });
    if let Some(fairness) = object_or_null(get2(metrics, "fairness")) {
        let mut row = Map::new();
        for k in FAIRNESS_KEYS {
            if let Some(v) = get(fairness, k) {
                row.insert(k.to_string(), v.clone());
            }
        }
        set(&mut result, "fairness", Value::Object(row));
    }
    if !compact_heat_model.is_empty() {
        set(&mut result, "heatModel", Value::Object(compact_heat_model));
    }
    if truthy(get(item, "catalogVersion")) {
        set(
            &mut result,
            "catalogVersion",
            json!(str_py(get(item, "catalogVersion"))),
        );
    }
    result
}

#[derive(Clone, Debug)]
pub struct HistoryPointInput {
    pub as_of: String,
    pub scores: Value,
    pub signals: Value,
    pub sectors: Vec<Value>,
    pub platform_count: i64,
    pub expected_platform_count: i64,
    pub source_count: i64,
    pub expected_source_count: i64,
    pub sector_count: i64,
    pub expected_sector_count: i64,
    pub sample_posts: i64,
    pub record_type: String,
    pub fresh_source_count: Option<i64>,
    pub archive_completeness: Option<f64>,
    pub recent_published_platform_count: Option<i64>,
    pub recent_published_platforms: Option<Vec<String>>,
    /// ISO text; None -> `now_epoch` rendered in CN time.
    pub captured_at: Option<String>,
    pub now_epoch: i64,
    pub methodology: String,
}
impl Default for HistoryPointInput {
    fn default() -> Self {
        HistoryPointInput {
            as_of: String::new(),
            scores: json!({}),
            signals: json!({}),
            sectors: Vec::new(),
            platform_count: 0,
            expected_platform_count: 0,
            source_count: 0,
            expected_source_count: 0,
            sector_count: 0,
            expected_sector_count: 0,
            sample_posts: 0,
            record_type: MEASURED.to_string(),
            fresh_source_count: None,
            archive_completeness: None,
            recent_published_platform_count: None,
            recent_published_platforms: None,
            captured_at: None,
            now_epoch: 0,
            methodology: "community_text_three_trading_days_v1".to_string(),
        }
    }
}

/// history_engine.build_history_point.
pub fn build_history_point(input: &HistoryPointInput) -> Result<Value, String> {
    if input.record_type != MEASURED && input.record_type != ESTIMATED {
        return Err(format!("未知历史类型：{}", input.record_type));
    }
    let cutoff = parse_iso_instant(&input.as_of, true)
        .ok_or_else(|| format!("无效的 as_of 日期：{}", input.as_of))?;
    let details = coverage_details(&CoverageInput {
        platform_count: input.platform_count,
        expected_platform_count: input.expected_platform_count,
        source_count: input.source_count,
        expected_source_count: input.expected_source_count,
        sector_count: input.sector_count,
        expected_sector_count: input.expected_sector_count,
        sample_posts: input.sample_posts,
        fresh_source_count: input.fresh_source_count,
        archive_completeness: input.archive_completeness,
    });
    let confidence = confidence_from_coverage(&details, &input.record_type);
    let measured = input.record_type == MEASURED;
    let (quality_status, quality_details) = if measured {
        (
            QUALITY_MEASURED,
            json!({"passed": true, "basis": "daily_measured_snapshot"}),
        )
    } else {
        retrospective_quality(
            input.archive_completeness,
            confidence,
            input.recent_published_platform_count,
            input.recent_published_platforms.as_deref(),
        )
    };
    let compact_sectors: Vec<Value> = input
        .sectors
        .iter()
        .map(|item| compact_sector_snapshot(item, &input.record_type, input.archive_completeness))
        .collect();
    let catalog_versions: BTreeSet<String> = compact_sectors
        .iter()
        .filter(|item| truthy(get(item, "catalogVersion")))
        .map(|item| str_py(get(item, "catalogVersion")))
        .collect();
    let clean_scores = scores_of(&input.scores);
    let captured_text = input
        .captured_at
        .clone()
        .unwrap_or_else(|| cn_iso(input.now_epoch));
    let mut result = json!({
        "schemaVersion": HISTORY_SCHEMA_VERSION,
        "date": cutoff.cn_date.iso(),
        "heat": round1_opt(get(&input.signals, "heat"), 50.0),
        "direction": round1_opt(get(&input.signals, "optimism"), 50.0),
        "signals": signals_of(&input.signals),
        "sectors": compact_sectors,
        "type": input.record_type,
        "source": if measured { "daily_snapshot" } else { "retrospective_text_reconstruction" },
        "mode": if measured { "daily" } else { "retrospective" },
        "isEstimated": !measured,
        "coverage": details["score"].clone(),
        "confidence": confidence,
        "qualityStatus": quality_status,
        "qualityDetails": quality_details,
        "samplePosts": input.sample_posts.max(0),
        "platformCount": input.platform_count.max(0),
        "sourceCount": input.source_count.max(0),
        "sectorCount": input.sector_count.max(0),
        "coverageDetails": details,
        "asOf": format_instant_cn(&cutoff),
        "capturedAt": captured_text,
        "methodology": input.methodology,
        "tradingDay": is_trading_day(cutoff.cn_date),
        "calendarMode": calendar_mode(cutoff.cn_date),
    });
    for key in SCORE_KEYS {
        set(&mut result, key, clean_scores[key].clone());
    }
    if catalog_versions.len() == 1 {
        let only = catalog_versions.into_iter().next().unwrap();
        set(&mut result, "sectorCatalogVersion", json!(only));
    }
    Ok(result)
}

/// history_engine.upsert_history: same-day measured beats
/// estimated; same type, the new point wins.
pub fn upsert_history(history: &[Value], point: &Value, limit: i64) -> Result<Vec<Value>, String> {
    let incoming_date = str_or_empty(get(point, "date"));
    if parse_date(&incoming_date).is_none() {
        return Err(format!("历史点缺少有效 date：{incoming_date}"));
    }
    let mut by_date: BTreeMap<String, Value> = BTreeMap::new();
    for raw in history {
        if !raw.is_object() {
            continue;
        }
        let key = str_or_empty(get(raw, "date"));
        if parse_date(&key).is_none() {
            continue;
        }
        let replace = match by_date.get(&key) {
            None => true,
            Some(previous) => {
                record_type_of(raw) == MEASURED || record_type_of(previous) == ESTIMATED
            }
        };
        if replace {
            by_date.insert(key, raw.clone());
        }
    }
    let replace = match by_date.get(&incoming_date) {
        None => true,
        Some(existing) => {
            record_type_of(point) == MEASURED || record_type_of(existing) == ESTIMATED
        }
    };
    if replace {
        by_date.insert(incoming_date, point.clone());
    }
    let ordered: Vec<Value> = by_date.into_values().collect();
    let keep = limit.max(1) as usize;
    if ordered.len() > keep {
        Ok(ordered[ordered.len() - keep..].to_vec())
    } else {
        Ok(ordered)
    }
}

/// history_engine.build_history_meta.
pub fn build_history_meta(
    history: &[Value],
    updated_at: Option<&str>,
    now_epoch: i64,
) -> Result<Value, String> {
    let mut valid: Vec<Value> = history
        .iter()
        .filter(|item| item.is_object() && truthy(get(item, "date")))
        .cloned()
        .collect();
    valid.sort_by(|a, b| str_py(get(a, "date")).cmp(&str_py(get(b, "date"))));
    let mut segments: Vec<Value> = Vec::new();
    for item in &valid {
        let kind = record_type_of(item);
        let day_text = str_py(get(item, "date"));
        let methodology = {
            let m = str_or_empty(get(item, "methodology"));
            if m.is_empty() {
                "legacy_unspecified".to_string()
            } else {
                m
            }
        };
        let current_day =
            parse_date(&day_text).ok_or_else(|| format!("历史点缺少有效 date：{day_text}"))?;
        let previous_day = segments
            .last()
            .and_then(|seg| seg["endDate"].as_str())
            .and_then(parse_date);
        // 历史现在只保存交易日；周五到下周一、节前到节后仍属于相邻点。
        let is_contiguous = previous_day.is_some()
            && is_trading_day(current_day)
            && latest_trading_day(current_day.add(-1)) == previous_day.unwrap();
        let starts_new = match segments.last() {
            None => true,
            Some(seg) => {
                seg["type"].as_str() != Some(kind)
                    || seg["methodology"].as_str() != Some(methodology.as_str())
                    || !is_contiguous
            }
        };
        if starts_new {
            segments.push(json!({
                "type": kind,
                "methodology": methodology,
                "startDate": day_text,
                "endDate": day_text,
                "count": 1,
            }));
        } else {
            let seg = segments.last_mut().unwrap();
            let count = seg["count"].as_i64().unwrap_or(0) + 1;
            set(seg, "endDate", json!(day_text));
            set(seg, "count", json!(count));
        }
    }
    let stamp_text = updated_at
        .map(|s| s.to_string())
        .unwrap_or_else(|| cn_iso(now_epoch));
    let count_kind = |kind: &str| valid.iter().filter(|i| record_type_of(i) == kind).count();
    let count_quality = |status: &str| {
        valid
            .iter()
            .filter(|i| record_type_of(i) == ESTIMATED && quality_status_of(i) == status)
            .count()
    };
    let methodologies: BTreeSet<String> = valid
        .iter()
        .map(|i| {
            let m = str_or_empty(get(i, "methodology"));
            if m.is_empty() {
                "legacy_unspecified".to_string()
            } else {
                m
            }
        })
        .collect();
    Ok(json!({
        "schemaVersion": HISTORY_SCHEMA_VERSION,
        "updatedAt": stamp_text,
        "startDate": valid.first().map(|i| str_py(get(i, "date"))),
        "endDate": valid.last().map(|i| str_py(get(i, "date"))),
        "count": valid.len(),
        "measuredCount": count_kind(MEASURED),
        "estimatedCount": count_kind(ESTIMATED),
        "usableEstimatedCount": count_quality(QUALITY_USABLE),
        "provisionalEstimatedCount": count_quality(QUALITY_PROVISIONAL),
        "segments": segments,
        "calendar": "A股交易日；2025/2026按上交所官方休市安排，其他年份按工作日回退。",
        "methodologyBreakCount": methodologies.len().saturating_sub(1),
        "latestMethodology": valid.last().map(|i| {
            let m = str_or_empty(get(i, "methodology"));
            if m.is_empty() { "legacy_unspecified".to_string() } else { m }
        }),
        "note": "实测与回溯分开展示；不同 methodology 段属于不同统计口径，只看各段内变化，不直接比较断点两侧绝对值。",
    }))
}

// ----------------------------------------------------------------
// sector_heat.py (v4 company-equal)
// ----------------------------------------------------------------

pub const HEAT_MODEL_VERSION: &str = "sector_community_heat_v4_company_equal";
pub const TEMPORAL_SMOOTHING: &str = "three_trading_day_signal_with_safety_cap";
pub const TEMPORAL_ALPHA: f64 = 1.0;
pub const TEMPORAL_RELATIVE_DAILY_CAP: f64 = 20.0;
pub const TEMPORAL_FINAL_DAILY_CAP: f64 = 25.0;
pub const ABSOLUTE_ATTENTION_WEIGHT: f64 = 0.75;
pub const VOLUME_ACTIVITY_WEIGHT: f64 = 0.75;
pub const RELATIVE_VOLUME_WEIGHT: f64 = 0.85;
pub const FINAL_RELATIVE_WEIGHT: f64 = 0.65;

pub fn quantile(values: &[f64], probability: f64) -> f64 {
    if values.is_empty() {
        return 0.0;
    }
    let mut ordered = values.to_vec();
    ordered.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    if ordered.len() == 1 {
        return ordered[0];
    }
    let position = clamp(probability, 0.0, 1.0) * (ordered.len() - 1) as f64;
    let lower = position.floor() as usize;
    let upper = position.ceil() as usize;
    if lower == upper {
        return ordered[lower];
    }
    let fraction = position - lower as f64;
    ordered[lower] + fraction * (ordered[upper] - ordered[lower])
}
pub fn midrank_percentile(values: &[f64], value: f64) -> f64 {
    if values.is_empty() {
        return 0.5;
    }
    let lower = values.iter().filter(|c| **c < value).count();
    let equal = values.iter().filter(|c| **c == value).count();
    (lower as f64 + 0.5 * equal.max(1) as f64) / values.len() as f64
}
fn median(values: &[f64]) -> f64 {
    quantile(values, 0.5)
}
fn metric(item: &Value, key: &str, default: f64) -> f64 {
    let metrics = object_or_null(get(item, "metrics"));
    if let Some(v) = get2(metrics, key) {
        return number(Some(v), default);
    }
    number(get(item, key), default)
}

pub fn sector_reliability(item: &Value) -> f64 {
    let metrics = object_or_null(get(item, "metrics"));
    if let Some(fairness) = object_or_null(get2(metrics, "fairness")) {
        let evidence = clamp(
            number(get(fairness, "reliabilityPercent"), 0.0) / 100.0,
            0.0,
            1.0,
        );
        let coverage = clamp(
            number(get(fairness, "weightedCompanyCoverage"), 0.0),
            0.0,
            1.0,
        );
        let stability = object_or_null(get(fairness, "stabilityBand"));
        let max_delta = number(get2(stability, "maxDelta"), 20.0).max(0.0);
        let stability_quality = clamp(1.0 - max_delta / 20.0, 0.35, 1.0);
        return clamp((evidence * coverage).sqrt() * stability_quality, 0.0, 1.0);
    }
    let sample_posts = metric(item, "samplePosts", 0.0).max(0.0);
    let source_count = metric(item, "sourceCount", 0.0).max(0.0);
    let platform_count = metric(item, "platformCount", 0.0).max(0.0) as i64;
    let expected_sources = number(get(item, "expectedSourceCount"), 5.0).max(1.0);
    let sample_quality = if sample_posts > 0.0 {
        (sample_posts / (sample_posts + 40.0)).sqrt()
    } else {
        0.0
    };
    let source_quality = (source_count / expected_sources.min(5.0)).min(1.0);
    let platform_quality: f64 = match platform_count {
        3 => 1.0,
        2 => 0.78,
        1 => 0.45,
        _ => 0.0,
    };
    clamp(
        sample_quality.powf(0.35) * source_quality.powf(0.30) * platform_quality.powf(0.35),
        0.0,
        1.0,
    )
}

pub fn rank_eligible(item: &Value) -> bool {
    let metrics = object_or_null(get(item, "metrics"));
    if let Some(fairness) = object_or_null(get2(metrics, "fairness")) {
        if let Some(v) = get(fairness, "rankEligible") {
            return truthy(Some(v));
        }
    }
    available_of(item, true)
}

#[derive(Clone, Copy, Debug)]
pub struct HeatInputs {
    pub attention: f64,
    pub emotion_heat: f64,
    pub activity_index: f64,
    pub volume_factor: f64,
    pub absolute_heat: f64,
    pub relative_latent: f64,
}
pub fn heat_inputs(item: &Value) -> HeatInputs {
    let signals = object_or_null(get(item, "signals"));
    let attention = number(get2(signals, "attention"), 50.0);
    let emotion_heat = number(
        first_not_null(get(item, "legacyHeat"), get2(signals, "heat")),
        50.0,
    );
    let activity_index = metric(item, "activityIndex", attention);
    let absolute_heat =
        ABSOLUTE_ATTENTION_WEIGHT * attention + (1.0 - ABSOLUTE_ATTENTION_WEIGHT) * emotion_heat;
    let volume_factor =
        VOLUME_ACTIVITY_WEIGHT * activity_index + (1.0 - VOLUME_ACTIVITY_WEIGHT) * attention;
    let relative_latent =
        RELATIVE_VOLUME_WEIGHT * volume_factor + (1.0 - RELATIVE_VOLUME_WEIGHT) * emotion_heat;
    HeatInputs {
        attention,
        emotion_heat,
        activity_index,
        volume_factor,
        absolute_heat,
        relative_latent,
    }
}

pub fn heat_tier(relative_value: f64, has_spread: bool) -> &'static str {
    if !has_spread {
        return "差异不显著";
    }
    if relative_value >= 70.0 {
        "头部热点"
    } else if relative_value >= 58.0 {
        "明显升温"
    } else if relative_value >= 42.0 {
        "市场中段"
    } else if relative_value >= 30.0 {
        "圈层偏窄"
    } else {
        "相对冷门"
    }
}

fn heat_weights() -> Value {
    json!({
        "absoluteAttention": ABSOLUTE_ATTENTION_WEIGHT,
        "absoluteEmotion": py_round(1.0 - ABSOLUTE_ATTENTION_WEIGHT, 2),
        "volumeActivity": VOLUME_ACTIVITY_WEIGHT,
        "volumeAttention": py_round(1.0 - VOLUME_ACTIVITY_WEIGHT, 2),
        "relativeVolume": RELATIVE_VOLUME_WEIGHT,
        "relativeEmotion": py_round(1.0 - RELATIVE_VOLUME_WEIGHT, 2),
        "finalRelative": FINAL_RELATIVE_WEIGHT,
        "finalAbsolute": py_round(1.0 - FINAL_RELATIVE_WEIGHT, 2),
    })
}

/// sector_heat.calibrate_sector_heats: writes heats in place,
/// returns the cross-section audit summary.
pub fn calibrate_sector_heats(sectors: &mut [Value], market_anchor: Option<f64>) -> Value {
    let available: Vec<usize> = sectors
        .iter()
        .enumerate()
        .filter(|(_, item)| {
            available_of(item, true) && object_or_null(get(item, "signals")).is_some()
        })
        .map(|(i, _)| i)
        .collect();
    if available.is_empty() {
        return json!({
            "version": HEAT_MODEL_VERSION,
            "status": "unavailable",
            "sectorCount": 0,
        });
    }
    let inputs: Vec<HeatInputs> = available
        .iter()
        .map(|&i| heat_inputs(&sectors[i]))
        .collect();
    let rankable: Vec<usize> = available
        .iter()
        .copied()
        .filter(|&i| rank_eligible(&sectors[i]))
        .collect();
    // A very small eligible set cannot define a useful cross-section.
    let reference: &[usize] = if rankable.len() >= 5 {
        &rankable
    } else {
        &available
    };
    let ranking_enabled = rankable.len() >= 5;
    let reference_inputs: Vec<HeatInputs> = reference
        .iter()
        .map(|&i| heat_inputs(&sectors[i]))
        .collect();
    let latent_values: Vec<f64> = reference_inputs.iter().map(|r| r.relative_latent).collect();
    let absolute_values: Vec<f64> = reference_inputs.iter().map(|r| r.absolute_heat).collect();
    let latent_median = median(&latent_values);
    let absolute_median = median(&absolute_values);
    let deviations: Vec<f64> = latent_values
        .iter()
        .map(|v| (v - latent_median).abs())
        .collect();
    let mad = median(&deviations);
    let iqr_scale = (quantile(&latent_values, 0.75) - quantile(&latent_values, 0.25)) / 1.349;
    let robust_scale = (1.4826 * mad).max(iqr_scale).max(2.0);
    let p90_p10 = (quantile(&latent_values, 0.90) - quantile(&latent_values, 0.10)).max(0.0);
    let noise_rows: Vec<f64> = reference
        .iter()
        .map(|&i| {
            let source_count = metric(&sectors[i], "sourceCount", 1.0).max(1.0);
            let platform_count = metric(&sectors[i], "platformCount", 1.0).max(1.0);
            (6.0 / source_count.sqrt()) * (3.0 / platform_count).sqrt()
        })
        .collect();
    let noise_floor = if noise_rows.is_empty() {
        6.0
    } else {
        median(&noise_rows)
    };
    // 差异没有明显超过抽样噪声时不靠硬排名造出大跨度。
    let mut dispersion_gate = clamp((p90_p10 / noise_floor.max(1e-9) - 1.0) / 1.5, 0.0, 1.0);
    if mad <= 1e-9 && p90_p10 <= 1e-9 {
        dispersion_gate = 0.0;
    }
    let anchor = clamp(market_anchor.unwrap_or(absolute_median), 5.0, 95.0);

    #[derive(Clone, Copy)]
    struct Staged {
        row: HeatInputs,
        reliability: f64,
        robust_z: f64,
        percentile: f64,
        relative_heat: f64,
        final_heat: f64,
    }
    let staged: Vec<Staged> = available
        .iter()
        .zip(inputs.iter())
        .map(|(&i, row)| {
            let reliability = sector_reliability(&sectors[i]);
            let robust_z = clamp(
                (row.relative_latent - latent_median) / robust_scale,
                -3.0,
                3.0,
            );
            let z_map = 50.0 + 32.0 * (robust_z / 1.5).tanh();
            let percentile = midrank_percentile(&latent_values, row.relative_latent);
            let rank_map = 15.0 + 70.0 * percentile;
            let relative_heat = 50.0
                + reliability
                    * dispersion_gate
                    * (0.75 * (z_map - 50.0) + 0.25 * (rank_map - 50.0));
            let final_heat = anchor
                + FINAL_RELATIVE_WEIGHT * (relative_heat - 50.0)
                + (1.0 - FINAL_RELATIVE_WEIGHT)
                    * reliability
                    * (row.absolute_heat - absolute_median);
            Staged {
                row: *row,
                reliability,
                robust_z,
                percentile,
                relative_heat,
                final_heat: clamp(final_heat, 5.0, 95.0),
            }
        })
        .collect();

    let mut order: Vec<usize> = (0..available.len())
        .filter(|&pos| rank_eligible(&sectors[available[pos]]))
        .collect();
    order.sort_by(|&a, &b| {
        staged[b]
            .final_heat
            .partial_cmp(&staged[a].final_heat)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| {
                staged[b]
                    .row
                    .relative_latent
                    .partial_cmp(&staged[a].row.relative_latent)
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
    });
    let ranks: HashMap<usize, i64> = order
        .iter()
        .enumerate()
        .map(|(pos, &idx)| (idx, pos as i64 + 1))
        .collect();

    for (pos, &idx) in available.iter().enumerate() {
        let row = staged[pos];
        let legacy = round1(row.row.emotion_heat);
        let relative_value = round1(row.relative_heat);
        let eligible = rank_eligible(&sectors[idx]);
        let tier = if eligible {
            heat_tier(relative_value, dispersion_gate > 0.0 && ranking_enabled)
        } else {
            "数据不足，暂不硬排名"
        };
        let item = &mut sectors[idx];
        set(item, "legacyHeat", json!(legacy));
        set(item, "absoluteHeat", json!(round1(row.row.absolute_heat)));
        set(item, "relativeHeat", json!(relative_value));
        set(item, "heat", json!(round1(row.final_heat)));
        set(
            item,
            "heatRank",
            if dispersion_gate > 0.0 && ranking_enabled && eligible {
                json!(ranks.get(&pos).copied())
            } else {
                Value::Null
            },
        );
        set(item, "heatTier", json!(tier));
        if let Some(metrics) = item
            .as_object_mut()
            .and_then(|m| m.get_mut("metrics"))
            .and_then(|m| m.as_object_mut())
        {
            metrics.insert(
                "heatReliability".to_string(),
                json!(py_round(row.reliability * 100.0, 1)),
            );
        }
        let status = if dispersion_gate > 0.0 && ranking_enabled && eligible {
            "applied"
        } else if !eligible {
            "provisional_not_ranked"
        } else {
            "no_distinguishable_spread"
        };
        set(
            item,
            "heatModel",
            json!({
                "version": HEAT_MODEL_VERSION,
                "status": status,
                "marketAnchor": round1(anchor),
                "legacyEmotionHeat": legacy,
                "absoluteHeat": round1(row.row.absolute_heat),
                "activityIndex": round1(row.row.activity_index),
                "volumeFactor": round1(row.row.volume_factor),
                "relativeLatent": round1(row.row.relative_latent),
                "relativeHeat": round1(row.relative_heat),
                "heatTier": tier,
                "percentile": py_round(row.percentile * 100.0, 1),
                "robustZ": py_round(row.robust_z, 3),
                "reliability": py_round(row.reliability * 100.0, 1),
                "rankEligible": eligible,
                "dispersionGate": py_round(dispersion_gate, 3),
                "crossSectionMedian": py_round(latent_median, 3),
                "crossSectionMAD": py_round(mad, 3),
                "crossSectionP90P10": py_round(p90_p10, 3),
                "noiseFloor": py_round(noise_floor, 3),
                "usesMarketPrice": false,
                "formalPersonaScoresChanged": false,
                "weights": heat_weights(),
            }),
        );
    }

    let available_set: HashSet<usize> = available.iter().copied().collect();
    for (idx, item) in sectors.iter_mut().enumerate() {
        if available_set.contains(&idx) {
            continue;
        }
        let signals = object_or_null(get(item, "signals"));
        let legacy = round1(number(get2(signals, "heat"), 50.0));
        set(item, "legacyHeat", json!(legacy));
        set(item, "absoluteHeat", json!(legacy));
        set(item, "relativeHeat", json!(50.0));
        set(item, "heat", json!(legacy));
        set(item, "heatRank", Value::Null);
        set(item, "heatTier", json!("数据不足"));
        set(
            item,
            "heatModel",
            json!({
                "version": HEAT_MODEL_VERSION,
                "status": "unavailable",
                "usesMarketPrice": false,
                "formalPersonaScoresChanged": false,
            }),
        );
    }

    let final_values: Vec<f64> = available
        .iter()
        .map(|&i| fnum_or(get(&sectors[i], "heat"), 0.0))
        .collect();
    let relative_values: Vec<f64> = available
        .iter()
        .map(|&i| fnum_or(get(&sectors[i], "relativeHeat"), 0.0))
        .collect();
    let range = |values: &[f64]| {
        let max = values.iter().copied().fold(f64::MIN, f64::max);
        let min = values.iter().copied().fold(f64::MAX, f64::min);
        py_round(max - min, 1)
    };
    json!({
        "version": HEAT_MODEL_VERSION,
        "status": if dispersion_gate > 0.0 { "applied" } else { "no_distinguishable_spread" },
        "sectorCount": available.len(),
        "rankEligibleSectorCount": rankable.len(),
        "rankedSectorCount": if dispersion_gate > 0.0 && ranking_enabled { ranks.len() } else { 0 },
        "marketAnchor": round1(anchor),
        "latentMedian": py_round(latent_median, 3),
        "absoluteMedian": py_round(absolute_median, 3),
        "crossSectionMAD": py_round(mad, 3),
        "crossSectionP90P10": py_round(p90_p10, 3),
        "noiseFloor": py_round(noise_floor, 3),
        "dispersionGate": py_round(dispersion_gate, 3),
        "relativeRange": range(&relative_values),
        "finalRange": range(&final_values),
        "usesMarketPrice": false,
        "formalPersonaScoresChanged": false,
    })
}

/// sector_heat.stabilize_sector_heats: prior-day safety cap only
/// (alpha = 1; the three-day signal already carries memory).
pub fn stabilize_sector_heats(
    sectors: &mut [Value],
    prior_sectors: &[Value],
    market_anchor: Option<f64>,
    gap_days: i64,
) -> Value {
    let mut prior_by_key: BTreeMap<String, &Value> = BTreeMap::new();
    for item in prior_sectors {
        if item.is_object() && truthy(get(item, "key")) {
            prior_by_key.insert(str_py(get(item, "key")), item);
        }
    }
    let available: Vec<usize> = sectors
        .iter()
        .enumerate()
        .filter(|(_, item)| available_of(item, true) && truthy(get(item, "key")))
        .map(|(i, _)| i)
        .collect();
    if available.is_empty() || prior_by_key.is_empty() {
        return json!({
            "temporalSmoothing": "not_applied_no_prior_day",
            "temporalAlpha": TEMPORAL_ALPHA,
            "stabilizedSectorCount": 0,
        });
    }
    let gap = gap_days.max(1);
    let effective_alpha = 1.0 - (1.0 - TEMPORAL_ALPHA).powi(gap as i32);
    let relative_cap = TEMPORAL_RELATIVE_DAILY_CAP * gap as f64;
    let final_cap = TEMPORAL_FINAL_DAILY_CAP * gap as f64;
    let first_model = object_or_null(get(&sectors[available[0]], "heatModel"));
    let anchor = clamp(
        market_anchor.unwrap_or_else(|| number(get2(first_model, "marketAnchor"), 50.0)),
        5.0,
        95.0,
    );
    let mut stabilized = 0i64;
    let mut cap_relative_hits = 0i64;
    let mut cap_final_hits = 0i64;
    for &idx in &available {
        let key = str_py(get(&sectors[idx], "key"));
        let Some(prior) = prior_by_key.get(&key).copied() else {
            continue;
        };
        let model = object_or_null(get(&sectors[idx], "heatModel"))
            .cloned()
            .unwrap_or(json!({}));
        let prior_model = object_or_null(get(prior, "heatModel"));
        let raw_relative = number(
            get(&model, "rawRelativeHeat"),
            number(get(&sectors[idx], "relativeHeat"), 50.0),
        );
        let raw_final = number(
            get(&model, "rawFinalHeat"),
            number(get(&sectors[idx], "heat"), anchor),
        );
        let raw_absolute = number(
            get(&model, "rawAbsoluteHeat"),
            number(get(&sectors[idx], "absoluteHeat"), 50.0),
        );
        let prior_relative = number(get(prior, "relativeHeat"), 50.0);
        let prior_final = number(get(prior, "heat"), anchor);
        let prior_anchor = number(get2(prior_model, "marketAnchor"), anchor);

        let unconstrained = effective_alpha * (raw_relative - prior_relative);
        let relative_delta = clamp(unconstrained, -relative_cap, relative_cap);
        if unconstrained.abs() > relative_cap {
            cap_relative_hits += 1;
        }
        let smoothed_relative = clamp100(prior_relative + relative_delta);

        // 只替换最终值中的相对热度分量，绝对热度仍保留当天原始信息。
        let candidate_final =
            raw_final + FINAL_RELATIVE_WEIGHT * (smoothed_relative - raw_relative);
        let prior_centered = prior_final + (anchor - prior_anchor);
        let final_delta = candidate_final - prior_centered;
        let constrained = clamp(final_delta, -final_cap, final_cap);
        if final_delta.abs() > final_cap {
            cap_final_hits += 1;
        }
        let smoothed_final = clamp(prior_centered + constrained, 5.0, 95.0);

        let relative_value = round1(smoothed_relative);
        let tier = heat_tier(relative_value, true);
        let new_model = merge(
            &model,
            json!({
                "rawRelativeHeat": round1(raw_relative),
                "rawFinalHeat": round1(raw_final),
                "rawAbsoluteHeat": round1(raw_absolute),
                "relativeHeat": relative_value,
                "heatTier": tier,
                "marketAnchor": round1(anchor),
                "temporalSmoothing": TEMPORAL_SMOOTHING,
                "temporalAlpha": TEMPORAL_ALPHA,
                "temporalGapDays": gap,
                "temporalEffectiveAlpha": py_round(effective_alpha, 6),
                "relativeDailyCap": TEMPORAL_RELATIVE_DAILY_CAP,
                "finalDailyCap": TEMPORAL_FINAL_DAILY_CAP,
                "previousRelativeHeat": round1(prior_relative),
                "previousFinalHeat": round1(prior_final),
            }),
        );
        let item = &mut sectors[idx];
        set(item, "relativeHeat", json!(relative_value));
        set(item, "heat", json!(round1(smoothed_final)));
        set(item, "heatTier", json!(tier));
        set(item, "heatModel", new_model);
        stabilized += 1;
    }

    let mut order: Vec<usize> = available
        .iter()
        .copied()
        .filter(|&i| {
            matches!(get(&sectors[i], "heat"), Some(v) if !v.is_null())
                && rank_eligible(&sectors[i])
        })
        .collect();
    order.sort_by(|&a, &b| {
        number(get(&sectors[b], "heat"), 0.0)
            .partial_cmp(&number(get(&sectors[a], "heat"), 0.0))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| {
                number(get(&sectors[b], "relativeHeat"), 0.0)
                    .partial_cmp(&number(get(&sectors[a], "relativeHeat"), 0.0))
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
    });
    let final_values: Vec<f64> = order
        .iter()
        .map(|&i| number(get(&sectors[i], "heat"), 0.0))
        .collect();
    let relative_values: Vec<f64> = order
        .iter()
        .map(|&i| number(get(&sectors[i], "relativeHeat"), 0.0))
        .collect();
    let spread = |values: &[f64]| {
        values.iter().copied().fold(f64::MIN, f64::max)
            - values.iter().copied().fold(f64::MAX, f64::min)
    };
    let has_spread =
        order.len() >= 5 && (spread(&final_values) > 1e-9 || spread(&relative_values) > 1e-9);
    for &idx in &available {
        if rank_eligible(&sectors[idx]) {
            continue;
        }
        let item = &mut sectors[idx];
        set(item, "heatRank", Value::Null);
        set(item, "heatTier", json!("数据不足，暂不硬排名"));
        if let Some(model) = item
            .as_object_mut()
            .and_then(|m| m.get_mut("heatModel"))
            .and_then(|m| m.as_object_mut())
        {
            model.insert("status".to_string(), json!("provisional_not_ranked"));
            model.insert("rankEligible".to_string(), json!(false));
            model.insert("heatTier".to_string(), json!("数据不足，暂不硬排名"));
        }
    }
    for (rank, &idx) in order.iter().enumerate() {
        let item = &mut sectors[idx];
        set(
            item,
            "heatRank",
            if has_spread {
                json!(rank as i64 + 1)
            } else {
                Value::Null
            },
        );
        if !has_spread {
            set(item, "heatTier", json!("差异不显著"));
            if let Some(model) = item
                .as_object_mut()
                .and_then(|m| m.get_mut("heatModel"))
                .and_then(|m| m.as_object_mut())
            {
                model.insert("heatTier".to_string(), json!("差异不显著"));
            }
        }
    }
    json!({
        "temporalSmoothing": TEMPORAL_SMOOTHING,
        "temporalAlpha": TEMPORAL_ALPHA,
        "temporalGapDays": gap,
        "temporalEffectiveAlpha": py_round(effective_alpha, 6),
        "relativeDailyCap": TEMPORAL_RELATIVE_DAILY_CAP,
        "finalDailyCap": TEMPORAL_FINAL_DAILY_CAP,
        "stabilizedSectorCount": stabilized,
        "relativeCapHitCount": cap_relative_hits,
        "finalCapHitCount": cap_final_hits,
        "relativeRange": if relative_values.is_empty() { 0.0 } else { py_round(spread(&relative_values), 1) },
        "finalRange": if final_values.is_empty() { 0.0 } else { py_round(spread(&final_values), 1) },
        "usesFutureDates": false,
        "usesMarketPrice": false,
        "formalPersonaScoresChanged": false,
    })
}

// ----------------------------------------------------------------
// pipeline.py
// ----------------------------------------------------------------

pub const VERSION: i64 = 6;
pub const TRADING_DAY_WEIGHTS: [f64; 3] = [0.50, 0.30, 0.20];
/// lexicon SIGNAL_KEYS as seen by pipeline (five; panic appended
/// explicitly where Python writes (*SIGNAL_KEYS, "panic", ...)).
pub const PIPELINE_SIGNAL_KEYS: [&str; 5] =
    ["optimism", "fomo", "newcomer", "intensity", "attention"];
pub const PLATFORM_NAMES: [(&str, &str); 4] = [
    ("eastmoney", "东方财富股吧"),
    ("sina", "新浪股吧"),
    ("ths", "同花顺板块社区"),
    ("taoguba", "淘股吧"),
];
pub const MARKET_EASTMONEY_SOURCES: [(&str, &str); 3] = [
    ("zssh000001", "上证指数吧"),
    ("zssz399001", "深证成指吧"),
    ("zssz399006", "创业板指吧"),
];
pub const SNAPSHOT_METHODOLOGY: &str =
    "community_text_four_channel_grassroots_three_trading_day_v3";
pub const SNAPSHOT_SCORING_MODEL: &str =
    "four_channels_equal_then_units_equal_grassroots_50_30_20_v3";

fn platform_name(platform: &str) -> &str {
    PLATFORM_NAMES
        .iter()
        .find(|(key, _)| *key == platform)
        .map(|(_, name)| *name)
        .unwrap_or(platform)
}
/// scoring.FAIR_SIGNAL_BASELINES.
fn fair_signal_baseline(key: &str) -> f64 {
    if key == "panic" {
        0.0
    } else {
        50.0
    }
}

/// pipeline.channel_scores: missing channel -> null, never a
/// fabricated 50; internal taoguba maps to external tgb.
pub fn channel_scores(scored: &Value) -> Value {
    let broad = object_or_null(get(scored, "broad"));
    let diagnostics = object_or_null(get2(broad, "diagnostics"));
    let fairness = object_or_null(get2(diagnostics, "fairness"));
    let signals = object_or_null(get2(fairness, "channelSignals"));
    let mut available: HashMap<String, bool> = HashMap::new();
    for row in array_of(get2(fairness, "platformSummary")) {
        if row.is_object() {
            available.insert(str_py(get(&row, "key")), truthy(get(&row, "available")));
        }
    }
    let mut out = Map::new();
    for (internal, external) in [
        ("eastmoney", "eastmoney"),
        ("sina", "sina"),
        ("ths", "ths"),
        ("taoguba", "tgb"),
    ] {
        let channel = object_or_null(get2(signals, internal));
        let value = get2(channel, "optimism");
        let shown = match fnum(value) {
            Some(v) if *available.get(internal).unwrap_or(&true) => {
                json!(py_round(v, 1))
            }
            _ => Value::Null,
        };
        out.insert(external.to_string(), shown);
    }
    Value::Object(out)
}

/// pipeline.prepare_history: keep real trading days only, upgrade
/// old-structure sector heats, keep calibrated points as-is.
pub fn prepare_history(history_input: &[Value]) -> Vec<Value> {
    let mut upgraded = Vec::new();
    for raw in history_input {
        if !raw.is_object() {
            continue;
        }
        let mut point = raw.clone();
        if get(&point, "methodology").is_none() {
            set(&mut point, "methodology", json!("legacy_unspecified"));
        }
        let Some(day) = get(&point, "date")
            .and_then(|v| v.as_str())
            .and_then(parse_date)
        else {
            continue;
        };
        if !is_trading_day(day) {
            continue;
        }
        let mut sectors: Vec<Value> = array_of(get(&point, "sectors"))
            .into_iter()
            .filter(|item| item.is_object())
            .collect();
        if !sectors.is_empty() {
            let needs_upgrade = sectors.iter().any(|item| {
                matches!(get(item, "relativeHeat"), None | Some(Value::Null))
                    || object_or_null(get(item, "heatModel")).is_none()
            });
            if needs_upgrade {
                let anchor = if truthy(get(&point, "heat")) {
                    fnum_or(get(&point, "heat"), 50.0)
                } else {
                    50.0
                };
                calibrate_sector_heats(&mut sectors, Some(anchor));
            }
            set(&mut point, "sectors", Value::Array(sectors));
        }
        upgraded.push(point);
    }
    upgraded
}

// ---- fetchers cache predicates / serialization (pure parts) ----

/// fetchers.cache_is_usable: posts present and fetched within 72h
/// (a future fetchedAt also counts, as in Python).
pub fn cache_is_usable(source: &Value, now_epoch: i64) -> bool {
    match parse_time_epoch_us(get(source, "fetchedAt")) {
        Some(fetched) => {
            now_epoch * 1_000_000 - fetched <= 72 * 3600 * 1_000_000 && truthy(get(source, "posts"))
        }
        None => false,
    }
}
/// fetchers.cache_is_recent (default 45 minutes).
pub fn cache_is_recent(source: &Value, now_epoch: i64, minutes: i64) -> bool {
    truthy(get(source, "posts"))
        && match parse_time_epoch_us(get(source, "fetchedAt")) {
            Some(fetched) => now_epoch * 1_000_000 - fetched <= minutes * 60 * 1_000_000,
            None => false,
        }
}
/// fetchers.serialize_forum_cache: drop the datetime `published`.
pub fn serialize_forum_cache(results: &BTreeMap<String, Value>) -> Value {
    let mut out = Map::new();
    for (key, source) in results {
        let mut row = source.clone();
        let posts: Vec<Value> = array_of(get(source, "posts"))
            .into_iter()
            .map(|mut post| {
                if let Some(m) = post.as_object_mut() {
                    m.remove("published");
                }
                post
            })
            .collect();
        set(&mut row, "posts", Value::Array(posts));
        out.insert(key.clone(), row);
    }
    Value::Object(out)
}
/// common.normalize_text.
pub fn normalize_text(text: &str) -> String {
    text.chars()
        .filter(|c| c.is_ascii_alphanumeric() || ('\u{4e00}'..='\u{9fff}').contains(c))
        .collect::<String>()
        .to_lowercase()
}
/// fetchers.accumulate_taoguba_snapshots (see header for the
/// identity-key deviation).
pub fn accumulate_taoguba_snapshots(
    fresh: Value,
    previous: Option<&Value>,
    now_epoch: i64,
) -> Value {
    let Some(previous) = previous.filter(|p| p.is_object()) else {
        return fresh;
    };
    if str_or_empty(get(&fresh, "platform")) != "taoguba" {
        return fresh;
    }
    let cutoff_us = (now_epoch - 10 * 86400) * 1_000_000;
    // Ordered identity map: replacing a post keeps its position,
    // like Python dict assignment.
    let mut combined: Vec<(String, Value, i64)> = Vec::new();
    for source in [previous, &fresh] {
        for raw in array_of(get(source, "posts")) {
            if !raw.is_object() {
                continue;
            }
            let published_us = parse_time_epoch_us(get(&raw, "published"))
                .or_else(|| parse_time_epoch_us(get(&raw, "publishTime")));
            let Some(published_us) = published_us else {
                continue;
            };
            if published_us < cutoff_us {
                continue;
            }
            let mut post = raw.clone();
            if get(&post, "published").is_none() {
                if let Some(t) = get(&post, "publishTime").cloned() {
                    set(&mut post, "published", t);
                }
            }
            let identity = if truthy(get(&post, "id")) {
                str_py(get(&post, "id"))
            } else {
                normalize_text(&str_or_empty(get(&post, "title")))
            };
            match combined.iter_mut().find(|(id, _, _)| *id == identity) {
                Some(slot) => {
                    slot.1 = post;
                    slot.2 = published_us;
                }
                None => combined.push((identity, post, published_us)),
            }
        }
    }
    combined.sort_by(|a, b| b.2.cmp(&a.2));
    let merged: Vec<Value> = combined.into_iter().map(|(_, post, _)| post).collect();
    let count = merged.len();
    let mut out = fresh;
    set(&mut out, "posts", Value::Array(merged));
    set(&mut out, "snapshotAccumulated", json!(true));
    set(&mut out, "snapshotAccumulatedPostCount", json!(count));
    set(&mut out, "volumeIsLowerBound", json!(true));
    out
}

/// Injected sector catalog (sector_catalog.py globals): ordered
/// leaf definitions plus catalog identity. `parent_sector_count`
/// is len(PARENT_SECTORS).
#[derive(Clone, Debug)]
pub struct SectorCatalog {
    pub sectors: Vec<(String, Value)>,
    pub parent_sector_count: usize,
    pub catalog_version: i64,
    pub catalog_id: String,
}

fn ordered_set(map: &mut Vec<(String, String)>, key: String, value: String) {
    match map.iter_mut().find(|(k, _)| *k == key) {
        Some(slot) => slot.1 = value,
        None => map.push((key, value)),
    }
}
fn ordered_to_value(map: &[(String, String)]) -> Value {
    let mut out = Map::new();
    for (k, v) in map {
        out.insert(k.clone(), json!(v));
    }
    Value::Object(out)
}
fn channel_spec(mode: &str, expected_units: &[String], allow_attention: bool) -> Value {
    json!({
        "mode": mode,
        "expectedUnits": expected_units,
        "allowAttention": allow_attention,
    })
}
fn fair_metric_or_zero(fair: &Value, key: &str) -> f64 {
    let metrics = object_or_null(get(fair, "metrics"));
    if truthy(get2(metrics, key)) {
        fnum_or(get2(metrics, key), 0.0)
    } else {
        0.0
    }
}

/// pipeline.score_results_as_of: score one raw-text collection at
/// a fixed instant; no network. Missing sources/platforms/sectors
/// only lower coverage, never enter totals as 50.
pub fn score_results_as_of(
    results: &BTreeMap<String, Value>,
    market_keys: &[String],
    sector_source_keys: &BTreeMap<String, Vec<String>>,
    catalog: &SectorCatalog,
    as_of_epoch: i64,
    record_type: &str,
) -> Result<Value, String> {
    let trading_days = scoring_trading_days(as_of_epoch);
    // Adapters to actual sibling signatures (see module header).
    let results_value = Value::Object(
        results.iter().map(|(k, v)| (k.clone(), v.clone())).collect());
    let fair_aggregator = |rows: &[Value], days: &[String],
                           specs: &Value| -> Value {
        crate::baro_fairness::aggregate_channel_fairness(
            &Value::Array(rows.to_vec()), &json!(days), specs,
            &crate::baro_fairness::DEFAULT_DAY_WEIGHTS)
            .expect("aggregate_channel_fairness")
    };
    let analyses: BTreeMap<String, Option<Value>> = results
        .iter()
        .map(|(key, source)| {
            (
                key.clone(),
                crate::baro_scoring::source_analysis(
                    &array_of(get(source, "posts")),
                    Some(as_of_epoch),
                    record_type,
                ),
            )
        })
        .collect();
    let analyses_value = Value::Object(analyses.iter()
        .map(|(k, v)| (k.clone(), v.clone().unwrap_or(Value::Null)))
        .collect());
    let platform_calibration = crate::baro_scoring::build_platform_calibration(
        &results_value, Some(as_of_epoch), record_type);
    let daily_calibrated_rows = crate::baro_scoring::build_daily_calibrated_source_rows(
        &results_value,
        &analyses_value,
        &trading_days,
        as_of_epoch,
    );
    let visible_source_keys: BTreeSet<String> = analyses
        .iter()
        .filter(|(_, analysis)| analysis.is_some())
        .map(|(key, _)| key.clone())
        .collect();
    let visible_platforms: BTreeSet<String> = visible_source_keys
        .iter()
        .map(|key| {
            let platform = str_or_empty(get(&results[key], "platform"));
            if platform.is_empty() {
                "unknown".to_string()
            } else {
                platform
            }
        })
        .collect();

    let mut sector_indices: Vec<Value> = Vec::new();
    for (sector_key, definition) in &catalog.sectors {
        let keys: Vec<String> = sector_source_keys
            .get(sector_key)
            .cloned()
            .unwrap_or_default();
        let key_refs: Vec<&str> =
            keys.iter().map(|k| k.as_str()).collect();
        let posts = crate::baro_scoring::merge_posts(&results_value, &key_refs);
        let analyzed = crate::baro_scoring::analyze_group(
            &posts,
            Some(&platform_calibration),
            Some(as_of_epoch),
            record_type,
        );
        let representatives: Vec<Value> = array_of(get(definition, "representativeCompanies"))
            .into_iter()
            .filter(|c| c.is_object())
            .take(3)
            .collect();
        let mut company_names: Vec<(String, String)> = Vec::new();
        for company in &representatives {
            let code = str_or_empty(get(company, "code"));
            let name = {
                let n = str_or_empty(get(company, "name"));
                if n.is_empty() {
                    code.clone()
                } else {
                    n
                }
            };
            ordered_set(&mut company_names, code, name);
        }
        let ths_communities: Vec<Value> = array_of(get(definition, "thsCommunities"))
            .into_iter()
            .filter(|c| c.is_object())
            .collect();
        let ths_codes: Vec<String> = ths_communities
            .iter()
            .filter(|c| truthy(get(c, "code")))
            .map(|c| str_py(get(c, "code")))
            .collect();
        let mut unit_names = company_names.clone();
        for item in &ths_communities {
            let code = str_or_empty(get(item, "code"));
            let name = {
                let n = str_or_empty(get(item, "name"));
                if n.is_empty() {
                    code.clone()
                } else {
                    n
                }
            };
            ordered_set(&mut unit_names, code, name);
        }
        let company_codes: Vec<String> =
            company_names.iter().map(|(code, _)| code.clone()).collect();
        let channel_specs = json!({
            "eastmoney": channel_spec("company", &company_codes, true),
            "sina": channel_spec("company", &company_codes, true),
            "ths": channel_spec("sector", &ths_codes, false),
            "taoguba": channel_spec("company", &company_codes, true),
        });
        let mut unit_for_source: BTreeMap<String, String> = BTreeMap::new();
        for source_key in &keys {
            let Some(source) = results.get(source_key) else {
                continue;
            };
            let platform = str_or_empty(get(source, "platform"));
            let mut source_code = str_or_empty(get(source, "code"));
            if source_code.is_empty()
                && ["eastmoney", "sina", "taoguba"].contains(&platform.as_str())
            {
                source_code = source_key
                    .split_once(':')
                    .map(|(_, rest)| rest.to_string())
                    .unwrap_or_else(|| source_key.clone());
            }
            let expected_units: Vec<String> = array_of(get2(
                object_or_null(get(&channel_specs, &platform)),
                "expectedUnits",
            ))
            .iter()
            .map(|v| str_py(Some(v)))
            .collect();
            if expected_units.contains(&source_code) {
                unit_for_source.insert(source_key.clone(), source_code);
            }
        }
        let unit_for_source_value = Value::Object(unit_for_source.iter()
            .map(|(k, v)| (k.clone(), json!(v))).collect());
        let fair = crate::baro_scoring::score_fair_group(
            &results_value,
            &key_refs,
            &analyses_value,
            &daily_calibrated_rows,
            &unit_for_source_value,
            &ordered_to_value(&unit_names),
            &trading_days,
            &channel_specs,
            &fair_aggregator,
        );
        let diagnostics = clone_or_null(get(&analyzed, "diagnostics"));
        let fairness = clone_or_null(get(&fair, "diagnostics"));
        let formal_signals = clone_or_null(get(&fair, "signals"));
        let formal_scores = clone_or_null(get(&fair, "scores"));
        let working_sources: Vec<Value> = keys
            .iter()
            .filter(|key| visible_source_keys.contains(*key))
            .map(|key| crate::baro_scoring::source_public_info(&results[key]))
            .collect();
        let mut platform_summary: HashMap<String, Value> = HashMap::new();
        for row in array_of(get(&fairness, "platformSummary")) {
            if row.is_object() {
                platform_summary.insert(str_py(get(&row, "key")), row);
            }
        }
        let public_platforms: Vec<Value> = array_of(get(&analyzed, "platforms"))
            .iter()
            .map(|row| {
                let summary = platform_summary
                    .get(&str_py(get(row, "key")))
                    .cloned()
                    .unwrap_or(json!({}));
                let weight = |key: &str, default: f64| {
                    py_round(
                        if truthy(get(&summary, key)) {
                            fnum_or(get(&summary, key), 0.0)
                        } else {
                            default
                        } * 100.0,
                        1,
                    )
                };
                merge(
                    row,
                    json!({
                        "weight": weight("emotionWeight", 0.0),
                        "attentionWeight": weight("attentionWeight", 0.0),
                        "targetWeight": weight("targetWeight", 0.25),
                        "formalInfluence": weight("formalInfluence", 0.0),
                        "formalWeightMeaning": "正式情绪/关注影响；缺失部分保留中性席位",
                        "diagnosticOnlyLegacySignals": true,
                    }),
                )
            })
            .collect();
        let definition_name = {
            let n = str_or_empty(get(definition, "name"));
            if n.is_empty() {
                sector_key.clone()
            } else {
                n
            }
        };
        let parent_key = {
            let p = str_or_empty(get(definition, "parentKey"));
            if p.is_empty() {
                sector_key.clone()
            } else {
                p
            }
        };
        let parent_name = {
            let p = str_or_empty(get(definition, "parentName"));
            if p.is_empty() {
                definition_name.clone()
            } else {
                p
            }
        };
        sector_indices.push(json!({
            "key": sector_key,
            "name": definition_name,
            "parentKey": parent_key,
            "parentName": parent_name,
            "description": str_or_empty(get(definition, "description")),
            "representativeCompanies": representatives,
            "catalogVersion": catalog.catalog_version,
            "available": truthy(get(&fair, "available")),
            "expectedSourceCount": keys.len(),
            "scores": formal_scores,
            "signals": formal_signals,
            "heat": clone_or_null(get(&formal_signals, "heat")),
            "direction": clone_or_null(get(&formal_signals, "optimism")),
            "metrics": {
                "recentPosts": clone_or_null(get(&diagnostics, "recentPosts")),
                "recent7Posts": clone_or_null(get(&diagnostics, "recent7Posts")),
                "samplePosts": clone_or_null(get(&diagnostics, "samplePosts")),
                "bullishRatio": clone_or_null(get(&diagnostics, "bullishRatio")),
                "bearishRatio": clone_or_null(get(&diagnostics, "bearishRatio")),
                "fomoRate": clone_or_null(get(&diagnostics, "fomoRate")),
                "panicRate": clone_or_null(get(&diagnostics, "panicRate")),
                "newcomerRate": clone_or_null(get(&diagnostics, "newcomerRate")),
                "activityIndex": fnum_or(get(&formal_signals, "attention"), 50.0),
                "estimatedDailyPosts": fair_metric_or_zero(&fair, "coverageAdjustedVolume"),
                "weightedDailyPosts3d": fair_metric_or_zero(&fair, "coverageAdjustedVolume"),
                "weightedVolumeLowerBound": fair_metric_or_zero(&fair, "weightedVolumeLowerBound"),
                "volumeCoverage": fair_metric_or_zero(&fair, "volumeCoverage"),
                "effectiveSample": fair_metric_or_zero(&fair, "effectiveSample"),
                "tradingDays": trading_days.iter().map(|d| d.iso()).collect::<Vec<_>>(),
                "dailyPostCounts": get(&diagnostics, "dailyPostCounts").cloned().unwrap_or(json!([])),
                "currentTradingDayPosts": get(&diagnostics, "currentTradingDayPosts").cloned().unwrap_or(json!(0)),
                "tradingWindowPosts": get(&diagnostics, "tradingWindowPosts").cloned().unwrap_or(json!(0)),
                "uniqueAuthors24": get(&diagnostics, "uniqueAuthors24").cloned().unwrap_or(json!(0)),
                "uniqueAuthors3d": get(&diagnostics, "uniqueAuthors3d").cloned().unwrap_or(json!(0)),
                "activityLowerBoundSourceCount": get(&diagnostics, "activityLowerBoundSourceCount").cloned().unwrap_or(json!(0)),
                "sourceCount": clone_or_null(get(&diagnostics, "sourceCount")),
                "platformCount": clone_or_null(get(&diagnostics, "platformCount")),
                "personaEvidence": get(&diagnostics, "personaEvidence").cloned().unwrap_or(json!({})),
                "samplingPolicy": get(&diagnostics, "samplingPolicy").cloned().unwrap_or(json!({})),
                "attentionBaseline": get(&diagnostics, "attentionBaseline").cloned().unwrap_or(json!({})),
                "fairness": fairness,
            },
            "platforms": public_platforms,
            "forumSources": working_sources,
            "samplePosts": clone_or_null(get(&analyzed, "samplePosts")),
        }));
    }

    let available_sector_count = sector_indices
        .iter()
        .filter(|item| truthy(get(item, "available")))
        .count();
    let parent_rows = crate::baro_scoring::aggregate_sector_parents(&sector_indices);
    let mut sector_signals: Option<Value> = None;
    let mut sector_scores: Option<Value> = None;
    let mut breadth_score: Option<f64> = None;
    if !parent_rows.is_empty() {
        // 大类严格固定席位：缺失大类保持中性，不把票转送给仍可用的大类。
        let parent_weight = 1.0 / parent_rows.len() as f64;
        let mut signals = Map::new();
        for key in PIPELINE_SIGNAL_KEYS
            .iter()
            .copied()
            .chain(["panic", "heat"])
        {
            let total: f64 = parent_rows
                .iter()
                .map(|item| {
                    parent_weight
                        * fnum_or(
                            get2(object_or_null(get(item, "signals")), key),
                            fair_signal_baseline(key),
                        )
                })
                .sum();
            signals.insert(key.to_string(), json!(round1(total)));
        }
        let hot = parent_rows
            .iter()
            .filter(|item| fnum_or(get2(object_or_null(get(item, "signals")), "heat"), 50.0) > 50.0)
            .count() as f64;
        let cold = parent_rows
            .iter()
            .filter(|item| fnum_or(get2(object_or_null(get(item, "signals")), "heat"), 50.0) < 50.0)
            .count() as f64;
        let breadth = round1(50.0 + 50.0 * (hot - cold) / parent_rows.len() as f64);
        breadth_score = Some(breadth);
        let signals_value = Value::Object(signals);
        sector_scores = Some(crate::baro_fairness::score_personas(
            &signals_value,
            breadth,
        ));
        sector_signals = Some(signals_value);
    }

    let market_key_refs: Vec<&str> =
        market_keys.iter().map(|k| k.as_str()).collect();
    let market_posts =
        crate::baro_scoring::merge_posts(&results_value, &market_key_refs);
    let broad_legacy = crate::baro_scoring::analyze_group(
        &market_posts,
        Some(&platform_calibration),
        Some(as_of_epoch),
        record_type,
    );
    let eastmoney_units: Vec<String> = MARKET_EASTMONEY_SOURCES
        .iter()
        .map(|(code, _)| code.to_string())
        .collect();
    let market_channel_specs = json!({
        "eastmoney": channel_spec("sector", &eastmoney_units, true),
        "sina": channel_spec("sector", &["broad-market".to_string()], true),
        "ths": channel_spec("sector", &["1A0001".to_string()], false),
        "taoguba": channel_spec("sector", &["broad-market".to_string()], true),
    });
    let mut market_unit_for_source: BTreeMap<String, String> = BTreeMap::new();
    for key in market_keys {
        let Some(source) = results.get(key) else {
            continue;
        };
        let unit = if truthy(get(source, "code")) {
            str_py(get(source, "code"))
        } else if key.starts_with("eastmoney:") {
            key.split_once(':')
                .map(|(_, rest)| rest.to_string())
                .unwrap_or_else(|| key.clone())
        } else {
            key.rsplit_once(':')
                .map(|(_, rest)| rest.to_string())
                .unwrap_or_else(|| key.clone())
        };
        market_unit_for_source.insert(key.clone(), unit);
    }
    let mut market_unit_names: Vec<(String, String)> = MARKET_EASTMONEY_SOURCES
        .iter()
        .map(|(code, name)| (code.to_string(), name.to_string()))
        .collect();
    ordered_set(
        &mut market_unit_names,
        "1A0001".to_string(),
        "同花顺上证指数讨论".to_string(),
    );
    ordered_set(
        &mut market_unit_names,
        "broad-market".to_string(),
        "全市场社区席位".to_string(),
    );
    let market_unit_value = Value::Object(market_unit_for_source.iter()
        .map(|(k, v)| (k.clone(), json!(v))).collect());
    let broad_fair = crate::baro_scoring::score_fair_group(
        &results_value,
        &market_key_refs,
        &analyses_value,
        &daily_calibrated_rows,
        &market_unit_value,
        &ordered_to_value(&market_unit_names),
        &trading_days,
        &market_channel_specs,
        &fair_aggregator,
    );
    let broad_diagnostics = merge(
        &clone_or_null(get(&broad_legacy, "diagnostics")),
        json!({
            "activityIndex": fnum_or(
                get2(object_or_null(get(&broad_fair, "signals")), "attention"),
                50.0,
            ),
            "weightedDailyPosts3d": fair_metric_or_zero(&broad_fair, "coverageAdjustedVolume"),
            "fairness": clone_or_null(get(&broad_fair, "diagnostics")),
            "thsMarketFeedFormalEmotionTargetWeight": 0.25,
            "thsMarketFeedFormalAttentionWeight": 0.0,
        }),
    );
    let broad = merge(
        &broad_legacy,
        json!({
            "available": truthy(get(&broad_fair, "available")),
            "signals": clone_or_null(get(&broad_fair, "signals")),
            "scores": clone_or_null(get(&broad_fair, "scores")),
            "breadth": clone_or_null(get(&broad_fair, "breadth")),
            "diagnostics": broad_diagnostics,
        }),
    );
    let broad_available = truthy(get(&broad, "available"));
    if !broad_available && available_sector_count == 0 {
        return Err(format!(
            "{} 没有可用于评分的公开社区文本",
            cn(as_of_epoch).date.iso()
        ));
    }

    let mut market_scores = Map::new();
    let mut persona_total = 0i64;
    for key in ["baoma", "novice", "retail"] {
        let broad_value = if broad_available {
            fnum_or(get2(object_or_null(get(&broad, "scores")), key), 50.0)
        } else {
            50.0
        };
        let sector_value = sector_scores
            .as_ref()
            .map(|s| fnum_or(get(s, key), 50.0))
            .unwrap_or(50.0);
        let value = 0.40 * broad_value + 0.50 * sector_value + 0.10 * breadth_score.unwrap_or(50.0);
        let rounded = py_round(clamp100(value), 0) as i64;
        persona_total += rounded;
        market_scores.insert(key.to_string(), json!(rounded));
    }
    market_scores.insert(
        "composite".to_string(),
        json!(py_round(persona_total as f64 / 3.0, 0) as i64),
    );

    let mut market_signals = Map::new();
    for key in PIPELINE_SIGNAL_KEYS.iter().copied().chain(["panic"]) {
        let baseline = fair_signal_baseline(key);
        let broad_value = if broad_available {
            fnum_or(get2(object_or_null(get(&broad, "signals")), key), baseline)
        } else {
            baseline
        };
        let sector_value = sector_signals
            .as_ref()
            .map(|s| fnum_or(get(s, key), baseline))
            .unwrap_or(baseline);
        market_signals.insert(
            key.to_string(),
            json!(round1(0.40 * broad_value + 0.60 * sector_value)),
        );
    }
    market_signals.insert(
        "breadth".to_string(),
        json!(round1(
            breadth_score.unwrap_or_else(|| fnum_or(get(&broad, "breadth"), 50.0)),
        )),
    );
    let heat_value =
        0.40 * if broad_available {
            fnum_or(get2(object_or_null(get(&broad, "signals")), "heat"), 50.0)
        } else {
            50.0
        } + 0.50
            * sector_signals
                .as_ref()
                .map(|s| fnum_or(get(s, "heat"), 50.0))
                .unwrap_or(50.0)
            + 0.10 * breadth_score.unwrap_or(50.0);
    let market_heat = round1(heat_value);
    market_signals.insert("heat".to_string(), json!(market_heat));

    // 正式三类指数与市场总热度保持原口径；板块页面热度另做一次最终截面校准。
    let sector_heat_audit = calibrate_sector_heats(&mut sector_indices, Some(market_heat));
    sector_indices.sort_by(|a, b| {
        let rank_key = |item: &Value| {
            let fairness = object_or_null(get2(object_or_null(get(item, "metrics")), "fairness"));
            (
                truthy(get2(fairness, "rankEligible")),
                truthy(get(item, "available")),
                inum(get2(object_or_null(get(item, "scores")), "composite"), 0),
            )
        };
        rank_key(b).cmp(&rank_key(a))
    });

    Ok(json!({
        "scores": Value::Object(market_scores),
        "signals": Value::Object(market_signals),
        "sectorIndices": sector_indices,
        "broad": broad,
        "availableSourceKeys": visible_source_keys.iter().collect::<Vec<_>>(),
        "availableSourceCount": visible_source_keys.len(),
        "availablePlatformCount": visible_platforms.len(),
        "availableSectorCount": available_sector_count,
        "availableParentSectorCount": parent_rows
            .iter()
            .filter(|item| truthy(get(item, "available")))
            .count(),
        "parentSectorSummary": parent_rows,
        "availableFreshSourceCount": visible_source_keys
            .iter()
            .filter(|key| truthy(get(&results[*key], "fresh")))
            .count(),
        "sectorHeatAudit": sector_heat_audit,
    }))
}

/// Injected collection plan + state for `build_snapshot`
/// (Python reads these from module globals / store callbacks).
#[derive(Clone, Debug)]
pub struct SnapshotInput {
    pub now_epoch: i64,
    pub cached: BTreeMap<String, Value>,
    pub history: Vec<Value>,
    /// Ordered source specs (fetchers.build_source_specs output).
    pub specs: Vec<(String, Value)>,
    pub market_keys: Vec<String>,
    pub sector_source_keys: BTreeMap<String, Vec<String>>,
    pub catalog: SectorCatalog,
}

fn collect_platform_batch(
    platform: &str,
    worker_count: usize,
    batch: &[Value],
    cached: &BTreeMap<String, Value>,
    now_epoch: i64,
    fetch: &(dyn Fn(&Value) -> Result<Value, String> + Sync),
    persist_mappings: Option<&(dyn Fn() + Sync)>,
) -> (BTreeMap<String, Value>, Vec<String>) {
    let mut local_results: BTreeMap<String, Value> = BTreeMap::new();
    let mut local_failures: Vec<String> = Vec::new();
    if batch.is_empty() {
        return (local_results, local_failures);
    }
    let queue = Arc::new(Mutex::new(batch.iter().cloned().collect::<VecDeque<_>>()));
    let (tx, rx) = mpsc::channel::<(Value, Result<Value, String>)>();
    let mut local_completed = 0usize;
    std::thread::scope(|scope| {
        for _ in 0..worker_count.min(batch.len()) {
            let queue = Arc::clone(&queue);
            let tx = tx.clone();
            scope.spawn(move || loop {
                let spec = {
                    let mut guard = queue.lock().unwrap();
                    guard.pop_front()
                };
                let Some(spec) = spec else { break };
                let result = fetch(&spec);
                if tx.send((spec, result)).is_err() {
                    break;
                }
            });
        }
        drop(tx);
        for (spec, result) in rx {
            local_completed += 1;
            match result {
                Ok(result) => {
                    let key = str_py(get(&spec, "key"));
                    let result = if platform == "taoguba" {
                        accumulate_taoguba_snapshots(result, cached.get(&key), now_epoch)
                    } else {
                        result
                    };
                    local_results.insert(key, result);
                }
                Err(exc) => {
                    local_failures.push(format!(
                        "{}[{}]: {}",
                        str_py(get(&spec, "name")),
                        str_py(get(&spec, "platform")),
                        exc
                    ));
                }
            }
            eprintln!(
                "{} {}/{}",
                platform_name(platform),
                local_completed,
                batch.len()
            );
            if platform == "ths" {
                if let Some(persist) = persist_mappings {
                    persist();
                }
            }
        }
    });
    (local_results, local_failures)
}

/// pipeline.build_snapshot: four platforms in parallel, each with
/// its own low concurrency cap (eastmoney 10 / sina 5 / ths 3 /
/// taoguba 6); 45-minute resume, 72-hour stale fill, and the
/// at-least-3-fresh-platforms gate are Python's exact rules.
/// `fetch` is fetchers.fetch_source; the persist callbacks are
/// store's cache/mapping writers (mappings state lives with the
/// fetch closure, hence no argument).
pub fn build_snapshot(
    input: &SnapshotInput,
    fetch: &(dyn Fn(&Value) -> Result<Value, String> + Sync),
    persist_cache: Option<&(dyn Fn(Value) + Sync)>,
    persist_mappings: Option<&(dyn Fn() + Sync)>,
) -> Result<Value, String> {
    let now = input.now_epoch;
    let market_day = scoring_market_day(now);
    let spec_keys: HashSet<&str> = input.specs.iter().map(|(key, _)| key.as_str()).collect();
    // 中断后 45 分钟内重试时直接续用刚刚成功的来源，只补失败项。
    let mut fresh_results: BTreeMap<String, Value> = BTreeMap::new();
    for (key, value) in &input.cached {
        if spec_keys.contains(key.as_str()) && value.is_object() && cache_is_recent(value, now, 45)
        {
            let mut resumed = value.clone();
            set(&mut resumed, "fresh", json!(true));
            set(&mut resumed, "resumedFromCache", json!(true));
            fresh_results.insert(key.clone(), resumed);
        }
    }
    let total_sources = input.specs.len();
    let mut completed = fresh_results.len();
    eprintln!("需要读取 {total_sources} 个公开社区来源（4个平台）……");
    if completed > 0 {
        eprintln!("已续用本轮刚完成的 {completed} 个来源，只补读取其余来源。");
    }
    let batches: Vec<(&str, usize, Vec<Value>)> = [
        ("eastmoney", 10usize),
        ("sina", 5),
        ("ths", 3),
        ("taoguba", 6),
    ]
    .iter()
    .map(|(platform, workers)| {
        let batch: Vec<Value> = input
            .specs
            .iter()
            .filter(|(key, spec)| {
                str_or_empty(get(spec, "platform")) == *platform && !fresh_results.contains_key(key)
            })
            .map(|(_, spec)| spec.clone())
            .collect();
        (*platform, *workers, batch)
    })
    .collect();

    let mut failures: Vec<String> = Vec::new();
    // 四个站点互不依赖：各站仍遵守自己的低并发上限，但不再串行等待。
    let (platform_tx, platform_rx) =
        mpsc::channel::<(&str, usize, BTreeMap<String, Value>, Vec<String>)>();
    std::thread::scope(|scope| {
        for (platform, workers, batch) in &batches {
            let platform_tx = platform_tx.clone();
            let cached = &input.cached;
            scope.spawn(move || {
                let (local_results, local_failures) = collect_platform_batch(
                    platform,
                    *workers,
                    batch,
                    cached,
                    now,
                    fetch,
                    persist_mappings,
                );
                let _ = platform_tx.send((*platform, batch.len(), local_results, local_failures));
            });
        }
        drop(platform_tx);
        for (platform, batch_len, local_results, local_failures) in platform_rx {
            fresh_results.extend(local_results);
            failures.extend(local_failures);
            completed += batch_len;
            // 每个平台结束即落盘；某站临时变慢或进程中断时，其余完成项可续用。
            let mut partial_cache: BTreeMap<String, Value> = input
                .cached
                .iter()
                .filter(|(_, value)| cache_is_usable(value, now))
                .map(|(key, value)| (key.clone(), value.clone()))
                .collect();
            partial_cache.extend(fresh_results.clone());
            if let Some(persist) = persist_cache {
                persist(serialize_forum_cache(&partial_cache));
            }
            if let Some(persist) = persist_mappings {
                persist();
            }
            eprintln!(
                "{}批次完成；总进度 {}/{}",
                platform_name(platform),
                completed,
                total_sources
            );
        }
    });

    let fresh_platforms: BTreeSet<String> = fresh_results
        .values()
        .filter(|result| truthy(get(result, "posts")))
        .map(|result| str_py(get(result, "platform")))
        .collect();
    let minimum_fresh = 20usize.max((total_sources as f64 * 0.30) as usize);
    if fresh_results.len() < minimum_fresh || fresh_platforms.len() < 3 {
        return Err(format!(
            "新鲜社区源仅成功 {}/{}、{} 个平台；已保留上一次成功结果",
            fresh_results.len(),
            total_sources,
            fresh_platforms.len()
        ));
    }

    let mut results = fresh_results;
    let mut cached_used = 0i64;
    for (key, _) in &input.specs {
        if !results.contains_key(key) {
            if let Some(cached) = input.cached.get(key) {
                if cache_is_usable(cached, now) {
                    let mut stale = cached.clone();
                    set(&mut stale, "fresh", json!(false));
                    set(
                        &mut stale,
                        "staleReason",
                        json!("本次读取失败，使用72小时内缓存"),
                    );
                    results.insert(key.clone(), stale);
                    cached_used += 1;
                }
            }
        }
    }
    if let Some(persist) = persist_cache {
        persist(serialize_forum_cache(&results));
    }
    if let Some(persist) = persist_mappings {
        persist();
    }

    let mut scored = score_results_as_of(
        &results,
        &input.market_keys,
        &input.sector_source_keys,
        &input.catalog,
        now,
        MEASURED,
    )?;
    let market_scores = clone_or_null(get(&scored, "scores"));
    let market_signals = clone_or_null(get(&scored, "signals"));
    let mut sector_indices = array_of(get(&scored, "sectorIndices"));
    let broad = clone_or_null(get(&scored, "broad"));
    let mut history = prepare_history(&input.history);
    let date_key = market_day.iso();
    let prior_point = history
        .iter()
        .filter(|point| {
            point.is_object()
                && str_or_empty(get(point, "date")) < date_key
                && matches!(get(point, "sectors"), Some(Value::Array(_)))
        })
        .fold(None::<&Value>, |best, point| match best {
            None => Some(point),
            Some(current)
                if str_or_empty(get(point, "date")) > str_or_empty(get(current, "date")) =>
            {
                Some(point)
            }
            Some(current) => Some(current),
        })
        .cloned();
    if let Some(prior_point) = prior_point {
        let temporal_gap_days = get(&prior_point, "date")
            .and_then(|v| v.as_str())
            .and_then(parse_date)
            .map(|prior_day| trading_day_gap_scoring(prior_day, market_day))
            .unwrap_or(1);
        let temporal_audit = stabilize_sector_heats(
            &mut sector_indices,
            &array_of(get(&prior_point, "sectors")),
            fnum(get(&market_signals, "heat")),
            temporal_gap_days,
        );
        let merged_audit = merge(
            &clone_or_null(get(&scored, "sectorHeatAudit")),
            temporal_audit,
        );
        set(&mut scored, "sectorHeatAudit", merged_audit);
        set(
            &mut scored,
            "sectorIndices",
            Value::Array(sector_indices.clone()),
        );
    }
    let broad_diagnostics = clone_or_null(get(&broad, "diagnostics"));
    let all_sample_posts = inum(get(&broad_diagnostics, "samplePosts"), 0)
        + sector_indices
            .iter()
            .map(|item| inum(get2(object_or_null(get(item, "metrics")), "samplePosts"), 0))
            .sum::<i64>();
    let history_point = build_history_point(&HistoryPointInput {
        as_of: date_key.clone(),
        scores: market_scores.clone(),
        signals: market_signals.clone(),
        sectors: sector_indices.clone(),
        platform_count: inum(get(&scored, "availablePlatformCount"), 0),
        expected_platform_count: PLATFORM_NAMES.len() as i64,
        source_count: inum(get(&scored, "availableSourceCount"), 0),
        expected_source_count: total_sources as i64,
        sector_count: inum(get(&scored, "availableSectorCount"), 0),
        expected_sector_count: input.catalog.sectors.len() as i64,
        sample_posts: all_sample_posts,
        record_type: MEASURED.to_string(),
        fresh_source_count: Some(inum(get(&scored, "availableFreshSourceCount"), 0)),
        captured_at: Some(cn_iso(now)),
        now_epoch: now,
        methodology: SNAPSHOT_METHODOLOGY.to_string(),
        ..Default::default()
    })?;
    history = upsert_history(&history, &history_point, HISTORY_LIMIT)?;
    let history_meta = build_history_meta(&history, Some(&cn_iso(now)), now)?;

    let mut community_samples: Vec<Value> = array_of(get(&broad, "samplePosts"));
    for item in &sector_indices {
        community_samples.extend(array_of(get(item, "samplePosts")).into_iter().take(2));
    }
    community_samples.sort_by(|a, b| {
        str_or_empty(get(b, "publishTime")).cmp(&str_or_empty(get(a, "publishTime")))
    });
    let platform_counts: Vec<(&str, usize)> = PLATFORM_NAMES
        .iter()
        .map(|(platform, _)| {
            (
                *platform,
                results
                    .values()
                    .filter(|r| str_or_empty(get(r, "platform")) == *platform)
                    .count(),
            )
        })
        .collect();
    let confidence = inum(get(&history_point, "confidence"), 0);
    let sector_fairness = |item: &Value| {
        object_or_null(get2(object_or_null(get(item, "metrics")), "fairness")).cloned()
    };
    let diagnostics = merge(
        &broad_diagnostics,
        json!({
            "marketDate": date_key,
            "scoringTradingDays": scoring_trading_days(now)
                .iter().map(|d| d.iso()).collect::<Vec<_>>(),
            "tradingDayWeights": TRADING_DAY_WEIGHTS,
            "calendarMode": calendar_mode(market_day),
            "sectorSamplePosts": sector_indices.iter().map(|item| {
                inum(get2(object_or_null(get(item, "metrics")), "samplePosts"), 0)
            }).sum::<i64>(),
            "allSamplePosts": all_sample_posts,
            "platformCount": inum(get(&scored, "availablePlatformCount"), 0),
            "sourceCount": inum(get(&scored, "availableSourceCount"), 0),
            "freshSourceCount": inum(get(&scored, "availableFreshSourceCount"), 0),
            "cachedSourceCount": cached_used,
            "collectedSourceCount": results.len(),
            "configuredSourceCount": total_sources,
            "availableSectorCount": inum(get(&scored, "availableSectorCount"), 0),
            "availableParentSectorCount": inum(get(&scored, "availableParentSectorCount"), 0),
            "configuredSectorCount": input.catalog.sectors.len(),
            "configuredParentSectorCount": input.catalog.parent_sector_count,
            "sectorCatalogVersion": input.catalog.catalog_version,
            "sectorCatalogId": input.catalog.catalog_id,
            "sectorSourcePlan": {
                "eastmoneyStocksPerSector": 3,
                "sinaStocksPerSector": 3,
                "taogubaStocksPerSector": 3,
                "thsCommunitiesPerSector": "1-2",
                "thsRelatedScenesDiscovered": true,
                "broadIndustryForumsUsed": false,
                "representativeCompaniesPerSector": 3,
            },
            "parentSectorSummary": get(&scored, "parentSectorSummary")
                .cloned().unwrap_or(json!([])),
            "coverage": clone_or_null(get(&history_point, "coverage")),
            "archiveAddedPosts": 0,
            "archiveExistingPosts": 0,
            "sectorHeatModel": get(&scored, "sectorHeatAudit")
                .cloned().unwrap_or(json!({})),
            "fairnessModelVersion": crate::baro_fairness::CHANNEL_MODEL_VERSION,
            "rankEligibleSectorCount": sector_indices.iter()
                .filter(|item| truthy(get2(sector_fairness(item).as_ref(), "rankEligible")))
                .count(),
            "lowConfidenceSectorCount": sector_indices.iter()
                .filter(|item| {
                    get2(sector_fairness(item).as_ref(), "confidenceLabel")
                        .and_then(|v| v.as_str()) == Some("低")
                })
                .count(),
            "companyEqualWeighting": true,
            "channelEqualWeighting": true,
            "fixedChannelTargetWeight": 0.25,
            "grassrootsStyleWeighting": true,
            "missingEvidenceNeutralised": true,
            "thsExcludedFromFormalVolume": true,
            "chronologicalCoverageSourceCount": results.values()
                .filter(|r| {
                    truthy(get(r, "chronological"))
                        && truthy(get(r, "thirdTradingDayReached"))
                })
                .count(),
            "hotSectorCount": sector_indices.iter()
                .filter(|item| {
                    truthy(get(item, "available"))
                        && fnum(get2(object_or_null(get(item, "signals")), "heat"))
                            .map(|heat| heat >= 50.0)
                            .unwrap_or(false)
                })
                .count(),
        }),
    );
    Ok(json!({
        "version": VERSION,
        "sectorCatalogVersion": input.catalog.catalog_version,
        "sectorCatalogId": input.catalog.catalog_id,
        "methodology": SNAPSHOT_METHODOLOGY,
        "scoringModel": SNAPSHOT_SCORING_MODEL,
        "marketDate": date_key,
        "updatedAt": cn_iso(now),
        "confidence": confidence,
        "scores": market_scores,
        "signals": market_signals,
        "heat": clone_or_null(get(&market_signals, "heat")),
        "direction": clone_or_null(get(&market_signals, "optimism")),
        "diagnostics": diagnostics,
        "community": {
            "sources": input.market_keys.iter()
                .filter(|key| results.contains_key(*key))
                .map(|key| crate::baro_scoring::source_public_info(&results[key]))
                .collect::<Vec<_>>(),
            "samplePosts": community_samples.into_iter().take(12).collect::<Vec<_>>(),
            "platforms": platform_counts.iter().map(|(platform, count)| json!({
                "key": platform,
                "name": platform_name(platform),
                "sourceCount": count,
            })).collect::<Vec<_>>(),
        },
        "sources": {
            "community": "东方财富股吧 · 新浪股吧 · 同花顺板块社区/关联社区 · 淘股吧公开个股讨论",
            "window": "仅最近3个A股交易日文本；先在每个渠道内部按固定单位席位聚合，再以最近50%/上一交易日30%/上两个交易日20%合成；缺失渠道或单位保持中性且不重新分权",
            "tradingCalendar": format!("A股交易日历（{}）；周末与休市帖子不计分，非交易日更新归属最近交易日", calendar_mode(market_day)),
            "marketFormula": "固定席位为大盘社区40% + 板块社区50% + 热度扩散面10%；细分板块在大类内等权、8个大类再等权；缺失席位保持中性并降低置信度，不把权重转送给其余来源",
            "marketPriceUsed": false,
            "rqUsed": false,
            "xueqiuUsed": false,
            "xueqiuNote": "雪球匿名自动访问受登录与官方抓取规则限制，仅保留人工核验，不自动计分",
            "platformCalibration": "每个平台、每个交易日单独做横截面校准；情绪保留70%—75%绝对文本含义，关注度只比较同平台当日分位，避免网页容量制造热度",
            "channelFairness": "东方财富、新浪、同花顺、淘股吧固定各占25%；样本数只通过n/(n+12)决定该席位向中性收缩多少，不制造额外投票权；缺失席位不转让",
            "companyFairness": "东方财富、新浪、淘股吧各自在三家典型公司内固定等权；同花顺按明确配置的板块社区固定等权，概念页和关联场景先合成同花顺这一票",
            "grassrootsVoice": "只判断表达形态，不推断用户智力或真实身份：非认证普通评论、第一人称持仓感受和口语提问保持高权重，机构/官方账号剔除，长篇投研、多股票推广和专业模板对称降权",
            "sectorHeat": "板块主热度由固定渠道的关注度与情绪温度形成，再做同日稳健横截面定位；达到渠道覆盖、有效样本和留一渠道稳定性门槛才给正式名次",
            "sectorActivity": "关注度中发帖声量占85%、独立参与广度占15%；东方财富、新浪与淘股吧的可见时序样本参与，其中淘股吧标为20条匿名页下限；同花顺热门排序流只参与文本情绪，不参与发帖量和关注度",
            "sectorCatalog": format!("细分板块目录 {}（版本{}）：30个细分板块、8个大类，每板块展示3家唯一主归类的典型公司", input.catalog.catalog_id, input.catalog.catalog_version),
            "sectorSourcePlan": format!("共配置{}个公开社区入口；每个细分板块读取三家公司的东方财富、新浪、淘股吧社区，并读取1—2个同花顺板块社区及其关联场景；所有入口先在所属渠道内合并，不会把入口数变成额外渠道票", total_sources),
            "representativeCompanyNote": "典型公司仅用于解释板块边界与定位论坛，不是指数成份股或投资推荐",
        },
        "sectorIndices": sector_indices,
        "history": history,
        "historyMeta": history_meta,
        "historyPoint": history_point,
        "channels": channel_scores(&scored),
        "failures": failures,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn golden_sectors() -> Vec<Value> {
        let rows = [
            (90.0, 80.0, 95.0),
            (70.0, 65.0, 72.0),
            (55.0, 50.0, 58.0),
            (40.0, 42.0, 38.0),
            (25.0, 30.0, 22.0),
            (60.0, 58.0, 63.0),
        ];
        rows.iter()
            .enumerate()
            .map(|(i, (attention, heat, activity))| {
                json!({
                    "key": format!("s{i}"),
                    "name": format!("S{i}"),
                    "parentKey": "p",
                    "parentName": "P",
                    "available": true,
                    "scores": {
                        "baoma": 50 + i, "novice": 51 + i,
                        "retail": 52 + i, "composite": 51 + i,
                    },
                    "signals": {
                        "optimism": 50 + i, "fomo": 40, "panic": 10,
                        "newcomer": 45, "intensity": 55,
                        "attention": attention, "heat": heat,
                    },
                    "heat": heat,
                    "expectedSourceCount": 10,
                    "metrics": {
                        "sourceCount": 8, "platformCount": 3,
                        "samplePosts": 200, "activityIndex": activity,
                        "fairness": {
                            "modelVersion": "x",
                            "reliabilityPercent": 90,
                            "confidenceLabel": "高",
                            "weightedCompanyCoverage": 0.9,
                            "rankEligible": true,
                            "stabilityBand": {"maxDelta": 2},
                            "flags": [],
                        },
                    },
                    "representativeCompanies": [
                        {"code": "000001", "name": "A", "role": "r", "extra": 1}
                    ],
                    "catalogVersion": 3,
                })
            })
            .collect()
    }

    #[test]
    fn calendar_and_as_of_golden() {
        assert_eq!(
            as_of_datetime("2026-12-24").unwrap(),
            "2026-12-24T23:59:59.999999+08:00"
        );
        assert_eq!(
            as_of_datetime("2026-12-24 16:30").unwrap(),
            "2026-12-24T16:30:00+08:00"
        );
        assert_eq!(
            as_of_datetime("2026-12-24T20:30:00+09:00").unwrap(),
            "2026-12-24T19:30:00+08:00"
        );
        let cutoff = parse_iso_instant("2026-12-24", true).unwrap().epoch_us;
        assert!(visible_at(cutoff - 30 * 86400 * 1_000_000, "2026-12-24", 30).unwrap());
        assert!(!visible_at(cutoff - 30 * 86400 * 1_000_000 - 1, "2026-12-24", 30).unwrap());
        assert!(!visible_at(cutoff + 1, "2026-12-24", 30).unwrap());

        let d = |y, m, dd| Date { y, m, d: dd };
        assert!(!is_trading_day(d(2026, 2, 16)));
        assert!(!is_trading_day(d(2025, 10, 1)));
        assert!(is_trading_day(d(2024, 10, 1)));
        assert_eq!(calendar_mode(d(2024, 10, 1)), "weekday_fallback");
        assert_eq!(latest_trading_day(d(2026, 2, 23)), d(2026, 2, 13));
        assert_eq!(
            trading_day_gap_calendar(d(2026, 12, 24), d(2026, 12, 24)),
            0
        );
        assert_eq!(trading_day_gap_scoring(d(2026, 12, 24), d(2026, 12, 24)), 1);
        assert_eq!(trading_day_gap_scoring(d(2026, 12, 24), d(2026, 12, 28)), 2);

        let at = |hour, min| {
            epoch_at(
                DateTime {
                    date: d(2026, 12, 24),
                    hour,
                    min,
                    sec: 0,
                },
                8,
            )
        };
        assert_eq!(scoring_market_day(at(15, 9)), d(2026, 12, 23));
        assert_eq!(scoring_market_day(at(15, 10)), d(2026, 12, 24));
        assert_eq!(
            scoring_trading_days(at(15, 10)),
            vec![d(2026, 12, 24), d(2026, 12, 23), d(2026, 12, 22)]
        );
    }

    #[test]
    fn retrospective_quality_golden() {
        let (status, details) = retrospective_quality(
            Some(0.7),
            55,
            Some(2),
            Some(&[
                "sina".to_string(),
                "eastmoney".to_string(),
                "sina".to_string(),
                String::new(),
            ]),
        );
        assert_eq!(status, "usable");
        assert_eq!(details["archiveCompleteness"], json!(70.0));
        assert_eq!(
            details["recent7PublishedPlatforms"],
            json!(["eastmoney", "sina"])
        );
        assert_eq!(details["passed"], json!(true));
        assert_eq!(details["failedChecks"], json!([]));
        let (status, details) = retrospective_quality(Some(0.699), 54, Some(1), None);
        assert_eq!(status, "provisional");
        assert_eq!(
            details["failedChecks"],
            json!([
                "archiveCompleteness",
                "confidence",
                "recent7PublishedPlatformCount"
            ])
        );
        assert_eq!(
            quality_status_of(&json!({"type": "estimated", "confidence": 55})),
            "usable"
        );
        assert_eq!(
            quality_status_of(&json!({"type": "estimated", "confidence": 54})),
            "provisional"
        );
        assert_eq!(quality_status_of(&json!({})), "measured");
        assert_eq!(
            quality_status_of(&json!({
                "isEstimated": true, "qualityStatus": "usable", "confidence": 0
            })),
            "usable"
        );
    }

    #[test]
    fn sector_heat_calibrate_and_stabilize_golden() {
        let mut sectors = golden_sectors();
        let audit = calibrate_sector_heats(&mut sectors, Some(60.0));
        assert_eq!(audit["status"], json!("applied"));
        assert_eq!(audit["latentMedian"], json!(58.888));
        assert_eq!(audit["absoluteMedian"], json!(56.625));
        assert_eq!(audit["crossSectionMAD"], json!(15.75));
        assert_eq!(audit["crossSectionP90P10"], json!(49.675));
        assert_eq!(audit["noiseFloor"], json!(2.121));
        assert_eq!(audit["relativeRange"], json!(40.9));
        assert_eq!(audit["finalRange"], json!(44.0));
        assert_eq!(audit["rankedSectorCount"], json!(6));
        let heats: Vec<Value> = sectors
            .iter()
            .map(|s| {
                json!([
                    s["legacyHeat"],
                    s["absoluteHeat"],
                    s["relativeHeat"],
                    s["heat"],
                    s["heatRank"],
                    s["heatTier"],
                ])
            })
            .collect();
        assert_eq!(
            heats,
            vec![
                json!([80.0, 87.5, 70.2, 81.9, 1, "头部热点"]),
                json!([65.0, 68.8, 59.8, 69.8, 2, "明显升温"]),
                json!([50.0, 53.8, 47.3, 57.4, 4, "市场中段"]),
                json!([42.0, 40.5, 36.5, 46.6, 5, "圈层偏窄"]),
                json!([30.0, 26.2, 29.3, 37.9, 6, "相对冷门"]),
                json!([58.0, 59.5, 52.7, 62.6, 3, "市场中段"]),
            ]
        );
        assert_eq!(sectors[0]["heatModel"]["percentile"], json!(91.7));
        assert_eq!(sectors[0]["heatModel"]["robustZ"], json!(1.405));
        assert_eq!(sectors[0]["heatModel"]["reliability"], json!(81.0));
        assert_eq!(sectors[0]["metrics"]["heatReliability"], json!(81.0));

        let mut prior = sectors.clone();
        for item in prior.iter_mut() {
            set(item, "relativeHeat", json!(10.0));
            set(item, "heat", json!(20.0));
            let mut model = item["heatModel"].clone();
            set(&mut model, "marketAnchor", json!(50.0));
            set(item, "heatModel", model);
        }
        let stab = stabilize_sector_heats(&mut sectors, &prior, Some(60.0), 1);
        assert_eq!(stab["stabilizedSectorCount"], json!(6));
        assert_eq!(stab["relativeCapHitCount"], json!(5));
        assert_eq!(stab["finalCapHitCount"], json!(1));
        assert_eq!(stab["relativeRange"], json!(0.7));
        assert_eq!(stab["finalRange"], json!(17.1));
        let stabilized: Vec<Value> = sectors
            .iter()
            .map(|s| json!([s["relativeHeat"], s["heat"], s["heatTier"], s["heatRank"]]))
            .collect();
        assert_eq!(
            stabilized,
            vec![
                json!([30.0, 55.0, "圈层偏窄", 1]),
                json!([30.0, 50.4, "圈层偏窄", 2]),
                json!([30.0, 46.2, "圈层偏窄", 4]),
                json!([30.0, 42.4, "圈层偏窄", 5]),
                json!([29.3, 37.9, "相对冷门", 6]),
                json!([30.0, 47.8, "圈层偏窄", 3]),
            ]
        );

        // No distinguishable spread + one unavailable sector.
        let mut flat: Vec<Value> = (0..6)
            .map(|i| {
                json!({
                    "key": format!("f{i}"), "available": true,
                    "signals": {"attention": 50, "heat": 50},
                    "metrics": {"sourceCount": 5, "platformCount": 3, "samplePosts": 100},
                })
            })
            .collect();
        flat.push(json!({
            "key": "off", "available": false, "signals": {"heat": 33.33},
        }));
        let audit = calibrate_sector_heats(&mut flat, Some(50.0));
        assert_eq!(audit["status"], json!("no_distinguishable_spread"));
        assert_eq!(audit["noiseFloor"], json!(2.683));
        assert_eq!(audit["rankedSectorCount"], json!(0));
        assert_eq!(flat[0]["heat"], json!(50.0));
        assert_eq!(flat[0]["heatRank"], Value::Null);
        assert_eq!(flat[0]["heatTier"], json!("差异不显著"));
        assert_eq!(flat[6]["heat"], json!(33.3));
        assert_eq!(flat[6]["relativeHeat"], json!(50.0));
        assert_eq!(flat[6]["heatTier"], json!("数据不足"));
        assert_eq!(flat[6]["heatModel"]["status"], json!("unavailable"));
    }

    #[test]
    fn history_point_golden() {
        let mut sectors = golden_sectors();
        calibrate_sector_heats(&mut sectors, Some(60.0));
        let mut prior = sectors.clone();
        for item in prior.iter_mut() {
            set(item, "relativeHeat", json!(10.0));
            set(item, "heat", json!(20.0));
            let mut model = item["heatModel"].clone();
            set(&mut model, "marketAnchor", json!(50.0));
            set(item, "heatModel", model);
        }
        stabilize_sector_heats(&mut sectors, &prior, Some(60.0), 1);
        let point = build_history_point(&HistoryPointInput {
            as_of: "2026-12-24".to_string(),
            scores: json!({"baoma": 60.4, "novice": 55.5, "retail": 70.5, "composite": 62}),
            signals: json!({
                "optimism": 61.24, "fomo": 40, "panic": 12.34, "newcomer": 45,
                "intensity": 55, "attention": 66, "heat": 63.26, "breadth": 70,
            }),
            sectors,
            platform_count: 4,
            expected_platform_count: 4,
            source_count: 90,
            expected_source_count: 100,
            sector_count: 6,
            expected_sector_count: 30,
            sample_posts: 1234,
            fresh_source_count: Some(80),
            captured_at: Some("2026-12-24T16:30:00+08:00".to_string()),
            methodology: "m_v3".to_string(),
            ..Default::default()
        })
        .unwrap();
        assert_eq!(point["date"], json!("2026-12-24"));
        assert_eq!(point["baoma"], json!(60));
        assert_eq!(point["novice"], json!(56));
        assert_eq!(point["retail"], json!(70));
        assert_eq!(point["heat"], json!(63.3));
        assert_eq!(point["direction"], json!(61.2));
        assert_eq!(point["coverage"], json!(77.4));
        assert_eq!(point["confidence"], json!(78));
        assert_eq!(point["qualityStatus"], json!("measured"));
        assert_eq!(point["sectorCatalogVersion"], json!("3"));
        assert_eq!(point["asOf"], json!("2026-12-24T23:59:59.999999+08:00"));
        assert_eq!(point["signals"]["panic"], json!(12.3));
        assert_eq!(point["signals"]["breadth"], json!(70.0));
        let sector0 = &point["sectors"][0];
        assert_eq!(sector0["heat"], json!(55.0));
        assert_eq!(sector0["relativeHeat"], json!(30.0));
        assert_eq!(sector0["coverage"], json!(93.2));
        assert_eq!(sector0["confidence"], json!(93));
        assert_eq!(sector0["catalogVersion"], json!("3"));
        assert_eq!(
            sector0["representativeCompanies"],
            json!([{"code": "000001", "name": "A", "role": "r"}])
        );
        assert_eq!(sector0["heatModel"]["rawFinalHeat"], json!(81.9));
        assert_eq!(sector0["fairness"]["confidenceLabel"], json!("高"));

        let estimated = build_history_point(&HistoryPointInput {
            as_of: "2026-12-23".to_string(),
            scores: json!({"baoma": 50, "novice": 50, "retail": 50, "composite": 50}),
            signals: json!({"optimism": 50}),
            platform_count: 2,
            expected_platform_count: 4,
            source_count: 10,
            expected_source_count: 100,
            sector_count: 0,
            expected_sector_count: 30,
            sample_posts: 10,
            record_type: ESTIMATED.to_string(),
            archive_completeness: Some(0.8),
            recent_published_platform_count: Some(3),
            recent_published_platforms: Some(vec!["ths".to_string(), "sina".to_string()]),
            captured_at: Some("2026-12-24T16:30:00+08:00".to_string()),
            ..Default::default()
        })
        .unwrap();
        assert_eq!(estimated["coverage"], json!(34.2));
        assert_eq!(estimated["confidence"], json!(27));
        assert_eq!(estimated["qualityStatus"], json!("provisional"));
        assert_eq!(
            estimated["qualityDetails"]["failedChecks"],
            json!(["confidence"])
        );
        assert_eq!(estimated["signals"]["panic"], json!(50.0));
        assert_eq!(
            estimated["source"],
            json!("retrospective_text_reconstruction")
        );
    }

    #[test]
    fn upsert_and_meta_golden() {
        let history = vec![
            json!({"date": "2026-12-23", "type": "estimated", "methodology": "m", "confidence": 60}),
            json!({"date": "2026-12-24", "type": "estimated", "methodology": "m", "confidence": 40}),
            json!({"date": "2026-12-25", "type": "measured", "methodology": "m2"}),
        ];
        let up = upsert_history(
            &history,
            &json!({"date": "2026-12-24", "type": "measured", "methodology": "m"}),
            HISTORY_LIMIT,
        )
        .unwrap();
        assert_eq!(up.len(), 3);
        assert_eq!(up[1]["type"], json!("measured"));
        // Estimated never overwrites measured.
        let up2 = upsert_history(
            &up,
            &json!({"date": "2026-12-24", "type": "estimated", "methodology": "m", "confidence": 99}),
            HISTORY_LIMIT,
        )
        .unwrap();
        assert_eq!(up2, up);
        assert!(upsert_history(&up, &json!({"date": "bad"}), HISTORY_LIMIT).is_err());

        let meta = build_history_meta(&up, Some("2026-12-25T16:30:00+08:00"), 0).unwrap();
        assert_eq!(meta["count"], json!(3));
        assert_eq!(meta["measuredCount"], json!(2));
        assert_eq!(meta["estimatedCount"], json!(1));
        assert_eq!(meta["usableEstimatedCount"], json!(1));
        assert_eq!(meta["provisionalEstimatedCount"], json!(0));
        assert_eq!(meta["methodologyBreakCount"], json!(1));
        assert_eq!(meta["latestMethodology"], json!("m2"));
        assert_eq!(meta["segments"].as_array().unwrap().len(), 3);
        assert_eq!(meta["segments"][0]["type"], json!("estimated"));
    }

    #[test]
    fn channel_scores_and_prepare_history_golden() {
        let channels = channel_scores(&json!({
            "broad": {"diagnostics": {"fairness": {
                "channelSignals": {
                    "eastmoney": {"optimism": 61.24},
                    "sina": {"optimism": null},
                    "ths": {"optimism": 44.44},
                    "taoguba": {"optimism": 70.05},
                },
                "platformSummary": [
                    {"key": "eastmoney", "available": true},
                    {"key": "ths", "available": false},
                ],
            }}}
        }));
        assert_eq!(
            channels,
            json!({"eastmoney": 61.2, "sina": null, "ths": null, "tgb": 70.0})
        );

        let prepared = prepare_history(&[
            json!({
                "date": "2026-12-24", "heat": 60,
                "sectors": [{
                    "key": "a", "available": true,
                    "signals": {"attention": 80, "heat": 70},
                    "metrics": {"sourceCount": 8, "platformCount": 3, "samplePosts": 200},
                }],
            }),
            json!({"date": "2026-12-26", "sectors": []}),
            json!({"date": "bad"}),
            json!({
                "date": "2026-12-23", "methodology": "x",
                "sectors": [{"key": "b", "relativeHeat": 55, "heatModel": {"version": "v"}}],
            }),
        ]);
        assert_eq!(prepared.len(), 2);
        assert_eq!(prepared[0]["methodology"], json!("legacy_unspecified"));
        let upgraded = &prepared[0]["sectors"][0];
        assert_eq!(upgraded["absoluteHeat"], json!(77.5));
        assert_eq!(upgraded["heat"], json!(60.0));
        assert_eq!(upgraded["relativeHeat"], json!(50.0));
        assert_eq!(upgraded["heatTier"], json!("差异不显著"));
        assert_eq!(upgraded["metrics"]["heatReliability"], json!(96.9));
        assert_eq!(prepared[1]["sectors"][0]["relativeHeat"], json!(55));
    }

    #[test]
    fn cache_and_taoguba_accumulate() {
        let now = epoch_at(
            DateTime {
                date: Date {
                    y: 2026,
                    m: 12,
                    d: 24,
                },
                hour: 16,
                min: 30,
                sec: 0,
            },
            8,
        );
        let recent = json!({
            "fetchedAt": "2026-12-24T16:00:00+08:00",
            "posts": [{"id": "x"}],
        });
        assert!(cache_is_recent(&recent, now, 45));
        assert!(cache_is_usable(&recent, now));
        let stale = json!({
            "fetchedAt": "2026-12-21T16:29:00+08:00",
            "posts": [{"id": "x"}],
        });
        assert!(!cache_is_recent(&stale, now, 45));
        assert!(!cache_is_usable(&stale, now));
        assert!(!cache_is_usable(&json!({"posts": []}), now));

        let mut results = BTreeMap::new();
        results.insert(
            "taoguba:000001".to_string(),
            json!({"posts": [{"id": "a", "published": "2026-12-24T10:00:00+08:00", "title": "t"}]}),
        );
        let serialized = serialize_forum_cache(&results);
        assert!(serialized["taoguba:000001"]["posts"][0]
            .get("published")
            .is_none());

        let previous = json!({
            "platform": "taoguba",
            "posts": [
                {"id": "taoguba:1", "title": "old", "publishTime": "2026-12-23T10:00:00+08:00"},
                {"id": "taoguba:2", "title": "keep", "publishTime": "2026-12-22T10:00:00+08:00"},
                {"id": "taoguba:3", "title": "ancient", "publishTime": "2026-12-01T10:00:00+08:00"},
            ],
        });
        let fresh = json!({
            "platform": "taoguba",
            "posts": [
                {"id": "taoguba:1", "title": "new", "publishTime": "2026-12-24T10:00:00+08:00"},
            ],
        });
        let merged = accumulate_taoguba_snapshots(fresh, Some(&previous), now);
        let titles: Vec<&str> = merged["posts"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| p["title"].as_str().unwrap())
            .collect();
        assert_eq!(titles, vec!["new", "keep"]);
        assert_eq!(merged["snapshotAccumulatedPostCount"], json!(2));
        assert_eq!(merged["volumeIsLowerBound"], json!(true));
    }
}
