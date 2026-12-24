//! Fairness aggregation ported from `barometer/fairness_model.py`
//! (company-first) and `barometer/channel_fairness_model.py`
//! (four-channel equal seats). Pure functions, no I/O.
//!
//! Interface mirrors Python: dicts/lists become `serde_json::Value`,
//! public function names and every output field name are unchanged.
//! Python `ValueError` becomes `Err(String)` with the same message.
//! Python keyword arguments with defaults become [`SectorOptions`]
//! (company-first) or an explicit `day_weights` slice (channel).
//!
//! Deliberate divergences (JSON cannot express the Python input):
//! - trading days arrive as strings (`"2026-08-06"`; basic
//!   `"20260806"` and ISO week dates are also accepted, matching
//!   `date.fromisoformat`), not `datetime.date` objects;
//! - `score_personas` falls back to the 50.0 default for a present
//!   but non-numeric signal where Python `float(...)` would raise;
//! - a non-object source row in `companies_from_source_analyses`
//!   errors as a missing `companyKey` where Python would raise
//!   `AttributeError`;
//! - object key iteration follows serde_json's sorted map order
//!   where Python follows insertion order (only observable when two
//!   distinct raw keys normalise to the same day/platform).
//!
//! Wired into main.rs; aggregate_channel_fairness is injected
//! into baro_scoring::score_fair_group by baro_pipeline.
//! Golden vectors from Python are in the tests below.

use crate::timeutil::py_round;
use serde_json::{json, Map, Value};
use std::borrow::Borrow;
use std::collections::{BTreeSet, HashMap, HashSet};

// ---- constants (fairness_model.py) ----
pub const COMPANY_MODEL_VERSION: &str = "company_first_fairness_v1";
pub const DEFAULT_DAY_WEIGHTS: [f64; 3] = [0.50, 0.30, 0.20];
pub const EXPECTED_COMPANY_COUNT: i64 = 3;
pub const COMPANY_INFLUENCE_CAP: f64 = 0.40;
pub const THS_EMOTION_CAP: f64 = 0.15;
pub const PLATFORM_SAMPLE_PRIOR: f64 = 12.0;

// ---- constants (channel_fairness_model.py) ----
pub const CHANNEL_MODEL_VERSION: &str = "channel_equal_four_seats_v1";
pub const CHANNELS: [&str; 4] = ["eastmoney", "sina", "ths", "taoguba"];
pub const CHANNEL_TARGET_WEIGHT: f64 = 0.25;
pub const SAMPLE_PRIOR: f64 = 12.0;

pub const EMOTION_KEYS: [&str; 5] = ["optimism", "fomo", "panic", "newcomer", "intensity"];
pub const SIGNAL_KEYS: [&str; 6] = [
    "optimism",
    "fomo",
    "panic",
    "newcomer",
    "intensity",
    "attention",
];
const ATTENTION: usize = 5;

fn baseline(idx: usize) -> f64 {
    if SIGNAL_KEYS[idx] == "panic" {
        0.0
    } else {
        50.0
    }
}

// ---- Python scalar semantics over Value ----

fn py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|x| x != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Python `str(value)` for the scalar shapes JSON can carry.
fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                return i.to_string();
            }
            if let Some(u) = n.as_u64() {
                return u.to_string();
            }
            let x = n.as_f64().unwrap_or(0.0);
            if x == x.trunc() && x.abs() < 1e16 {
                format!("{x:.1}")
            } else if x != 0.0 && !(1e-4..1e16).contains(&x.abs()) {
                // Python repr switches to exponent form here.
                let s = format!("{x:e}");
                match s.split_once('e') {
                    Some((m, e)) => {
                        let e: i64 = e.parse().unwrap_or(0);
                        format!("{m}e{e:+03}")
                    }
                    None => s,
                }
            } else {
                format!("{x}")
            }
        }
        Value::Array(a) => {
            let items: Vec<String> = a.iter().map(py_repr).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(o) => {
            let items: Vec<String> = o
                .iter()
                .map(|(k, v)| format!("{}: {}", py_repr(&json!(k)), py_repr(v)))
                .collect();
            format!("{{{}}}", items.join(", "))
        }
    }
}

fn py_repr(v: &Value) -> String {
    match v {
        Value::String(s) => format!("'{s}'"),
        _ => py_str(v),
    }
}

/// Python `str(a or b or ... or "")`: first truthy operand.
fn py_str_or(values: &[Option<&Value>]) -> String {
    for v in values.iter().flatten() {
        if py_truthy(v) {
            return py_str(v);
        }
    }
    String::new()
}

/// Python `float(value)` where it succeeds, else `None`.
/// Non-finite results are returned; callers decide (see safe_float).
fn py_float(v: &Value) -> Option<f64> {
    match v {
        Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
        Value::Number(n) => n.as_f64(),
        Value::String(s) => {
            let t = s.trim().replace('_', "");
            if t.is_empty() {
                return None;
            }
            t.parse::<f64>().ok()
        }
        _ => None,
    }
}

/// `_safe_float`: unparseable or non-finite becomes the default.
fn safe_float(v: Option<&Value>, default: f64) -> f64 {
    match v.and_then(py_float) {
        Some(x) if x.is_finite() => x,
        _ => default,
    }
}

fn safe_f64(x: f64, default: f64) -> f64 {
    if x.is_finite() {
        x
    } else {
        default
    }
}

fn clamp(v: f64, low: f64, high: f64) -> f64 {
    low.max(high.min(v))
}

fn clamp100(v: f64) -> f64 {
    clamp(v, 0.0, 100.0)
}

fn round1(v: f64) -> f64 {
    py_round(clamp100(v), 1)
}

fn round_n(v: f64, digits: usize) -> f64 {
    py_round(v, digits)
}

/// Python 3.12+ built-in sum() over floats uses Neumaier
/// compensated summation; mirror it where Python calls sum()
/// (explicit += accumulation in Python stays naive here too).
trait PySum: Iterator {
    fn py_sum(self) -> f64
    where
        Self: Sized,
        Self::Item: Borrow<f64>,
    {
        let mut sum = 0.0f64;
        let mut comp = 0.0f64;
        for item in self {
            let x = *item.borrow();
            let t = sum + x;
            if sum.abs() >= x.abs() {
                comp += (sum - t) + x;
            } else {
                comp += (x - t) + sum;
            }
            sum = t;
        }
        sum + comp
    }
}
impl<I: Iterator> PySum for I {}

fn as_obj(v: Option<&Value>) -> Option<&Map<String, Value>> {
    v.and_then(|x| x.as_object())
}

fn as_arr(v: Option<&Value>) -> Option<&Vec<Value>> {
    v.and_then(|x| x.as_array())
}

/// `date.fromisoformat(text).isoformat()` for JSON string/number days.
fn normalise_day(v: &Value) -> Result<String, String> {
    let text = py_str_or(&[Some(v)]);
    let text = text.trim();
    if text.is_empty() {
        return Err("trading day cannot be empty".to_string());
    }
    parse_iso_day(text).ok_or_else(|| format!("Invalid isoformat string: '{text}'"))
}

fn days_in_month(y: i64, m: u32) -> u32 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if (y % 4 == 0 && y % 100 != 0) || y % 400 == 0 {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

fn valid_ymd(y: i64, m: u32, d: u32) -> Option<String> {
    if !(1..=9999).contains(&y) || !(1..=12).contains(&m) {
        return None;
    }
    if d < 1 || d > days_in_month(y, m) {
        return None;
    }
    Some(format!("{y:04}-{m:02}-{d:02}"))
}

fn parse_iso_day(text: &str) -> Option<String> {
    let b = text.as_bytes();
    let digits = |s: &str| s.bytes().all(|c| c.is_ascii_digit());
    // YYYY-MM-DD
    if b.len() == 10 && b[4] == b'-' && b[7] == b'-' {
        let (y, m, d) = (&text[0..4], &text[5..7], &text[8..10]);
        if digits(y) && digits(m) && digits(d) {
            return valid_ymd(y.parse().ok()?, m.parse().ok()?, d.parse().ok()?);
        }
        return None;
    }
    // YYYYMMDD (basic format, accepted by date.fromisoformat)
    if b.len() == 8 && digits(text) {
        return valid_ymd(
            text[0..4].parse().ok()?,
            text[4..6].parse().ok()?,
            text[6..8].parse().ok()?,
        );
    }
    // YYYY-Www-D (ISO week date)
    if b.len() == 10 && b[4] == b'-' && b[5] == b'W' && b[8] == b'-' {
        let (y, w, d) = (&text[0..4], &text[6..8], &text[9..10]);
        if !(digits(y) && digits(w) && digits(d)) {
            return None;
        }
        let (y, w, d): (i64, i64, i64) = (y.parse().ok()?, w.parse().ok()?, d.parse().ok()?);
        if !(1..=9999).contains(&y) || !(1..=7).contains(&d) {
            return None;
        }
        // 53 weeks iff Jan 1 is Thursday, or leap year and Wednesday.
        let jan1 = crate::timeutil::Date { y, m: 1, d: 1 };
        let leap = days_in_month(y, 2) == 29;
        let weeks = if jan1.weekday() == 3 || (leap && jan1.weekday() == 2) {
            53
        } else {
            52
        };
        if w < 1 || w > weeks {
            return None;
        }
        // Monday of week 1 is the Monday of the week containing Jan 4.
        let jan4 = crate::timeutil::Date { y, m: 1, d: 4 };
        let monday = jan4.days() - jan4.weekday();
        let date = crate::timeutil::civil_from_days(monday + (w - 1) * 7 + (d - 1));
        return valid_ymd(date.y, date.m, date.d);
    }
    None
}

fn normalise_days(trading_days: &Value) -> Result<Vec<String>, String> {
    let arr = as_arr(Some(trading_days)).cloned().unwrap_or_default();
    arr.iter().map(normalise_day).collect()
}

#[derive(Clone, Copy, PartialEq)]
enum StatusKind {
    Fairness,
    Channel,
}

/// `_normalise_status` (both modules; empty-row inference differs).
fn normalise_status(row: Option<&Map<String, Value>>, kind: StatusKind) -> Result<String, String> {
    let row = match row {
        None => return Ok("unobserved".to_string()),
        Some(r) => r,
    };
    let mut raw = py_str_or(&[row.get("status")])
        .trim()
        .to_lowercase()
        .replace('-', "_");
    raw = match raw.as_str() {
        "zero" | "verifiedzero" => "verified_zero".to_string(),
        "missing" | "unknown" => "unobserved".to_string(),
        "available" => "observed".to_string(),
        _ => raw,
    };
    if raw.is_empty() {
        raw = match kind {
            StatusKind::Fairness => {
                let has_signals = as_obj(row.get("signals"))
                    .map(|s| !s.is_empty())
                    .unwrap_or(false);
                let has_samples = safe_float(row.get("sampleCount"), 0.0) > 0.0;
                if has_signals || has_samples {
                    "observed"
                } else {
                    "unobserved"
                }
            }
            StatusKind::Channel => {
                let signals = as_obj(row.get("signals")).unwrap_or(row);
                let has_signal = SIGNAL_KEYS
                    .iter()
                    .any(|k| signals.get(*k).map(|v| !v.is_null()).unwrap_or(false));
                let has_sample = safe_float(row.get("sampleCount"), 0.0) > 0.0;
                let available = row
                    .get("available")
                    .map(|v| v == &json!(true))
                    .unwrap_or(false);
                if has_signal || has_sample || available {
                    "observed"
                } else {
                    "unobserved"
                }
            }
        }
        .to_string();
    }
    match raw.as_str() {
        "observed" | "verified_zero" | "unobserved" => Ok(raw),
        _ => Err(format!("invalid observation status: '{raw}'")),
    }
}

fn signal_from_rate(rate: f64, kind: &str) -> Result<f64, String> {
    Ok(match kind {
        "fomo" => round1(50.0 + 30.0 * ((rate - 0.06) / 0.07).tanh()),
        "newcomer" => round1(50.0 + 28.0 * ((rate - 0.02) / 0.035).tanh()),
        "intensity" => round1(50.0 + 25.0 * ((rate - 0.18) / 0.16).tanh()),
        _ => return Err(kind.to_string()),
    })
}

/// `fairness_model.score_personas(signals, breadth)`.
pub fn score_personas(signals: &Value, breadth: f64) -> Value {
    let get = |key: &str| -> f64 {
        match as_obj(Some(signals)).and_then(|o| o.get(key)) {
            Some(v) => py_float(v).unwrap_or(50.0),
            None => 50.0,
        }
    };
    let (optimism, fomo, newcomer, intensity, attention) = (
        get("optimism"),
        get("fomo"),
        get("newcomer"),
        get("intensity"),
        get("attention"),
    );
    let baoma = optimism * 0.25
        + fomo * 0.25
        + newcomer * 0.15
        + intensity * 0.15
        + attention * 0.15
        + breadth * 0.05;
    let novice = optimism * 0.15
        + fomo * 0.20
        + newcomer * 0.30
        + intensity * 0.15
        + attention * 0.15
        + breadth * 0.05;
    let retail = optimism * 0.30
        + fomo * 0.20
        + newcomer * 0.05
        + intensity * 0.15
        + attention * 0.20
        + breadth * 0.10;
    let (b, n, r) = (
        py_round(clamp100(baoma), 0) as i64,
        py_round(clamp100(novice), 0) as i64,
        py_round(clamp100(retail), 0) as i64,
    );
    json!({
        "baoma": b,
        "novice": n,
        "retail": r,
        "composite": py_round((b + n + r) as f64 / 3.0, 0) as i64,
    })
}

fn signals_value(values: &[f64; 6], heat: Option<f64>) -> Value {
    let mut obj = Map::new();
    for (i, key) in SIGNAL_KEYS.iter().enumerate() {
        obj.insert(key.to_string(), json!(values[i]));
    }
    if let Some(h) = heat {
        obj.insert("heat".to_string(), json!(h));
    }
    Value::Object(obj)
}

fn heat_of(values: &[f64; 6]) -> f64 {
    round1(values[1] * 0.30 + values[3] * 0.15 + values[4] * 0.25 + values[ATTENTION] * 0.30)
}

// =====================================================================
// fairness_model.py: company-first aggregation
// =====================================================================

/// Keyword arguments of `aggregate_sector_company_first` /
/// `aggregate_source_analyses_company_first`, with Python defaults.
#[derive(Clone, Debug)]
pub struct SectorOptions {
    pub day_weights: Vec<f64>,
    pub expected_company_count: i64,
    pub company_influence_cap: f64,
    pub ths_emotion_cap: f64,
}

impl Default for SectorOptions {
    fn default() -> Self {
        SectorOptions {
            day_weights: DEFAULT_DAY_WEIGHTS.to_vec(),
            expected_company_count: EXPECTED_COMPANY_COUNT,
            company_influence_cap: COMPANY_INFLUENCE_CAP,
            ths_emotion_cap: THS_EMOTION_CAP,
        }
    }
}

fn platform_key(row: &Map<String, Value>) -> String {
    let key = py_str_or(&[row.get("key"), row.get("platform")]);
    let key = if key.is_empty() {
        "unknown".to_string()
    } else {
        key
    };
    key.trim().to_lowercase()
}

fn company_platforms(row: &Map<String, Value>) -> Vec<Map<String, Value>> {
    match row.get("platforms") {
        Some(Value::Object(map)) => map
            .iter()
            .filter_map(|(key, platform)| {
                platform.as_object().map(|p| {
                    // {"key": key, **platform}: platform's own key wins.
                    let mut merged = p.clone();
                    merged
                        .entry("key".to_string())
                        .or_insert_with(|| json!(key));
                    merged
                })
            })
            .collect(),
        Some(Value::Array(items)) => items
            .iter()
            .filter_map(|item| item.as_object().cloned())
            .collect(),
        _ => Vec::new(),
    }
}

fn sample_precision(sample_count: f64, prior: f64) -> f64 {
    let sample_count = sample_count.max(0.0);
    sample_count / (sample_count + prior.max(1e-9))
}

/// `_capped_normalise`: caps that cannot sum to the target leave
/// neutral mass instead of renormalising.
fn capped_normalise(raw_weights: &[f64], caps: &[f64], target: f64) -> Vec<f64> {
    if raw_weights.is_empty() {
        return Vec::new();
    }
    let safe_caps: Vec<f64> = caps
        .iter()
        .map(|c| clamp(safe_f64(*c, 0.0), 0.0, 1.0))
        .collect();
    let mut remaining_target = safe_f64(target, 0.0)
        .max(0.0)
        .min(safe_caps.iter().py_sum());
    let mut result = vec![0.0; raw_weights.len()];
    let mut remaining: Vec<usize> = (0..raw_weights.len()).collect();
    let raw = |i: usize| safe_f64(raw_weights[i], 0.0).max(1e-12);
    while !remaining.is_empty() && remaining_target > 1e-12 {
        let total_raw: f64 = remaining.iter().map(|&i| raw(i)).py_sum();
        let capped: Vec<usize> = remaining
            .iter()
            .copied()
            .filter(|&i| remaining_target * raw(i) / total_raw >= safe_caps[i] - 1e-12)
            .collect();
        if capped.is_empty() {
            for &i in &remaining {
                result[i] = remaining_target * raw(i) / total_raw;
            }
            break;
        }
        for &i in &capped {
            result[i] = safe_caps[i];
            remaining_target = (remaining_target - result[i]).max(0.0);
        }
        remaining.retain(|i| !capped.contains(i));
    }
    result
}

struct PlatformDay {
    platform: String,
    status: String,
    sample_count: i64,
    signals: [Option<f64>; 6],
    volume: Option<f64>,
}

fn platform_day(platform: &Map<String, Value>, day: &str) -> Result<PlatformDay, String> {
    let days = as_obj(platform.get("days")).or_else(|| as_obj(platform.get("daily")));
    let row = days.and_then(|d| as_obj(d.get(day)));
    let status = normalise_status(row, StatusKind::Fairness)?;
    let signals_obj = row.and_then(|r| as_obj(r.get("signals")));
    let mut sample_count = match row {
        Some(r) => (safe_float(r.get("sampleCount"), 0.0) as i64).max(0),
        None => 0,
    };
    if status == "observed"
        && sample_count == 0
        && signals_obj.map(|s| !s.is_empty()).unwrap_or(false)
    {
        sample_count = 1;
    }
    let mut volume = None;
    if let Some(r) = row {
        if status == "observed" || status == "verified_zero" {
            for key in ["volume", "equivalentPosts", "postCount"] {
                if let Some(v) = r.get(key) {
                    if !v.is_null() {
                        volume = Some(safe_float(Some(v), 0.0).max(0.0));
                        break;
                    }
                }
            }
            if status == "verified_zero" && volume.is_none() {
                volume = Some(0.0);
            }
        }
    }
    let mut signals = [None; 6];
    if let Some(s) = signals_obj {
        for (i, key) in SIGNAL_KEYS.iter().enumerate() {
            if let Some(v) = s.get(*key) {
                if !v.is_null() {
                    signals[i] = Some(clamp100(safe_float(Some(v), baseline(i))));
                }
            }
        }
    }
    Ok(PlatformDay {
        platform: platform_key(platform),
        status,
        sample_count,
        signals,
        volume,
    })
}

struct CompanyDay {
    status: String,
    signals: [Option<f64>; 6],
    point_mass: [f64; 6],
    reliability: [f64; 6],
    volume: Option<f64>,
    platforms: Value,
    emotion_rows: Vec<(i64, f64)>, // (sampleCount, weight), weight > 0
}

fn company_day(
    company: &Map<String, Value>,
    day: &str,
    ths_emotion_cap: f64,
    flags: &mut BTreeSet<String>,
) -> Result<CompanyDay, String> {
    let platform_rows: Vec<PlatformDay> = company_platforms(company)
        .iter()
        .map(|p| platform_day(p, day))
        .collect::<Result<_, _>>()?;

    let emotion_idx: Vec<usize> = platform_rows
        .iter()
        .enumerate()
        .filter(|(_, r)| {
            r.status == "observed" && r.sample_count > 0 && (0..5).any(|i| r.signals[i].is_some())
        })
        .map(|(i, _)| i)
        .collect();
    let emotion_raw: Vec<f64> = emotion_idx
        .iter()
        .map(|&i| sample_precision(platform_rows[i].sample_count as f64, PLATFORM_SAMPLE_PRIOR))
        .collect();
    let emotion_caps: Vec<f64> = emotion_idx
        .iter()
        .map(|&i| {
            if platform_rows[i].platform == "ths" {
                ths_emotion_cap
            } else {
                1.0
            }
        })
        .collect();
    let emotion_weights = capped_normalise(&emotion_raw, &emotion_caps, 1.0);
    if emotion_idx
        .iter()
        .zip(&emotion_weights)
        .any(|(&i, &w)| platform_rows[i].platform == "ths" && w >= ths_emotion_cap - 1e-9)
    {
        flags.insert("ths_emotion_capped".to_string());
    }
    if platform_rows.iter().any(|r| r.platform == "ths") {
        flags.insert("ths_excluded_from_volume_attention".to_string());
    }

    // Attention is recomputed without THS hot_feed evidence.
    let attention_idx: Vec<usize> = platform_rows
        .iter()
        .enumerate()
        .filter(|(_, r)| {
            r.platform != "ths"
                && r.status == "observed"
                && r.sample_count > 0
                && r.signals[ATTENTION].is_some()
        })
        .map(|(i, _)| i)
        .collect();
    let attention_raw: Vec<f64> = attention_idx
        .iter()
        .map(|&i| sample_precision(platform_rows[i].sample_count as f64, PLATFORM_SAMPLE_PRIOR))
        .collect();
    let attention_weights = capped_normalise(&attention_raw, &vec![1.0; attention_idx.len()], 1.0);

    // Volumes are company-level platform averages, never sums.
    let volume_rows: Vec<f64> = platform_rows
        .iter()
        .filter(|r| r.platform != "ths" && (r.status == "observed" || r.status == "verified_zero"))
        .filter_map(|r| r.volume)
        .collect();
    let volume = if volume_rows.is_empty() {
        None
    } else {
        Some(volume_rows.iter().py_sum() / volume_rows.len() as f64)
    };

    let mut signals = [None; 6];
    let mut point_mass = [0.0; 6];
    let mut reliability = [0.0; 6];
    for key in 0..5 {
        let eligible: Vec<(usize, f64)> = emotion_idx
            .iter()
            .copied()
            .zip(emotion_weights.iter().copied())
            .filter(|(i, w)| platform_rows[*i].signals[key].is_some() && *w > 0.0)
            .collect();
        let mass: f64 = eligible.iter().map(|(_, w)| w).py_sum();
        if mass <= 0.0 {
            continue;
        }
        let value: f64 = eligible
            .iter()
            .map(|(i, w)| w * platform_rows[*i].signals[key].unwrap())
            .py_sum()
            / mass;
        let effective_n: f64 = eligible
            .iter()
            .map(|(i, w)| w * platform_rows[*i].sample_count as f64)
            .py_sum()
            / mass;
        signals[key] = Some(clamp100(value));
        point_mass[key] = mass;
        reliability[key] = mass * sample_precision(effective_n, PLATFORM_SAMPLE_PRIOR);
    }
    if !attention_idx.is_empty() {
        let mass: f64 = attention_weights.iter().py_sum();
        if mass > 0.0 {
            let value: f64 = attention_idx
                .iter()
                .zip(&attention_weights)
                .map(|(&i, w)| w * platform_rows[i].signals[ATTENTION].unwrap())
                .py_sum()
                / mass;
            let effective_n: f64 = attention_idx
                .iter()
                .zip(&attention_weights)
                .map(|(&i, w)| w * platform_rows[i].sample_count as f64)
                .py_sum()
                / mass;
            signals[ATTENTION] = Some(clamp100(value));
            point_mass[ATTENTION] = mass;
            reliability[ATTENTION] = mass * sample_precision(effective_n, PLATFORM_SAMPLE_PRIOR);
        }
    }

    for (&i, &w) in emotion_idx.iter().zip(&emotion_weights) {
        if platform_rows[i].sample_count <= 2 && w < 0.20 {
            flags.insert("tiny_platform_downweighted".to_string());
        }
    }

    let emotion_weight: HashMap<usize, f64> = emotion_idx
        .iter()
        .copied()
        .zip(emotion_weights.iter().copied())
        .collect();
    let attention_weight: HashMap<usize, f64> = attention_idx
        .iter()
        .copied()
        .zip(attention_weights.iter().copied())
        .collect();
    let platforms = Value::Array(
        platform_rows
            .iter()
            .enumerate()
            .map(|(i, r)| {
                json!({
                    "platform": r.platform,
                    "status": r.status,
                    "sampleCount": r.sample_count,
                    "emotionWeight": round_n(
                        emotion_weight.get(&i).copied().unwrap_or(0.0), 6),
                    "attentionWeight": round_n(
                        attention_weight.get(&i).copied().unwrap_or(0.0), 6),
                    "volumeEligible": r.platform != "ths"
                        && r.volume.is_some(),
                })
            })
            .collect(),
    );

    let status = if platform_rows.iter().any(|r| r.status == "observed") {
        "observed"
    } else if !platform_rows.is_empty() && platform_rows.iter().all(|r| r.status == "verified_zero")
    {
        "verified_zero"
    } else {
        "unobserved"
    }
    .to_string();

    Ok(CompanyDay {
        status,
        signals,
        point_mass,
        reliability,
        volume,
        platforms,
        emotion_rows: emotion_idx
            .iter()
            .zip(&emotion_weights)
            .filter(|(_, &w)| w > 0.0)
            .map(|(&i, &w)| (platform_rows[i].sample_count, w))
            .collect(),
    })
}

fn kish_effective_sample(leaves: &[(f64, i64)]) -> f64 {
    let usable: Vec<(f64, i64)> = leaves
        .iter()
        .map(|(w, c)| (w.max(0.0), (*c).max(0)))
        .filter(|(w, c)| *w > 0.0 && *c > 0)
        .collect();
    if usable.is_empty() {
        return 0.0;
    }
    let total: f64 = usable.iter().map(|(w, _)| w).py_sum();
    let denominator: f64 = usable.iter().map(|(w, c)| w * w / *c as f64).py_sum();
    if denominator > 0.0 {
        total * total / denominator
    } else {
        0.0
    }
}

/// `fairness_model.aggregate_sector_company_first(companies,
/// trading_days, **options)`: platform -> company -> sector per day,
/// then fixed day weights; missing seats stay neutral.
pub fn aggregate_sector_company_first(
    companies: &Value,
    trading_days: &Value,
    options: &SectorOptions,
) -> Result<Value, String> {
    let days = normalise_days(trading_days)?;
    if days.len() != options.day_weights.len() || days.is_empty() {
        return Err("trading_days and day_weights must have the same non-zero length".to_string());
    }
    if days.iter().collect::<HashSet<_>>().len() != days.len() {
        return Err("trading_days must be unique".to_string());
    }
    let raw_weights: Vec<f64> = options
        .day_weights
        .iter()
        .map(|w| safe_f64(*w, 0.0).max(0.0))
        .collect();
    let weight_total: f64 = raw_weights.iter().py_sum();
    if weight_total <= 0.0 {
        return Err("day_weights must contain positive mass".to_string());
    }
    let weights: Vec<f64> = raw_weights.iter().map(|w| w / weight_total).collect();
    let expected = options.expected_company_count;
    if expected <= 0 {
        return Err("expected_company_count must be positive".to_string());
    }
    let cap = options.company_influence_cap;
    if !(0.0 < cap && cap <= 1.0) {
        return Err("company_influence_cap must be in (0, 1]".to_string());
    }
    if 1.0 / expected as f64 > cap + 1e-12 {
        return Err("the requested company cap is impossible for \
             expected_company_count"
            .to_string());
    }
    let ths_cap = options.ths_emotion_cap;
    if !(0.0 <= ths_cap && ths_cap <= 1.0) {
        return Err("ths_emotion_cap must be in [0, 1]".to_string());
    }

    let mut ordered: Vec<Map<String, Value>> = as_arr(Some(companies))
        .map(|a| {
            a.iter()
                .filter_map(|c| c.as_object().cloned())
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    ordered.sort_by(|a, b| {
        let ka = py_str_or(&[a.get("key"), a.get("code"), a.get("name")]);
        let kb = py_str_or(&[b.get("key"), b.get("code"), b.get("name")]);
        ka.cmp(&kb)
    });
    let company_keys: Vec<String> = ordered
        .iter()
        .enumerate()
        .map(|(index, company)| {
            let key = py_str_or(&[company.get("key"), company.get("code"), company.get("name")]);
            if key.is_empty() {
                format!("company-{index}")
            } else {
                key
            }
        })
        .collect();
    if company_keys.iter().collect::<HashSet<_>>().len() != company_keys.len() {
        return Err("company keys must be unique".to_string());
    }
    if ordered.len() as i64 > expected {
        return Err("more company rows supplied than expected_company_count".to_string());
    }

    let mut flags: BTreeSet<String> = BTreeSet::new();
    if (ordered.len() as i64) < expected {
        flags.insert("missing_companies".to_string());
    }
    // company_day_rows[company][day]
    let mut company_day_rows: Vec<Vec<CompanyDay>> = Vec::new();
    for company in &ordered {
        let mut rows = Vec::new();
        for day in &days {
            rows.push(company_day(company, day, ths_cap, &mut flags)?);
        }
        company_day_rows.push(rows);
    }

    let mut evidence_acc = [0.0; 6];
    let mut daily_diagnostics: Vec<Value> = Vec::new();
    // Rounded (weight, coverage, volume) exactly as Python re-reads
    // them from the diagnostics rows for the volume metrics.
    let mut daily_volume: Vec<(f64, f64, Option<f64>)> = Vec::new();
    let mut leaf_samples: Vec<(f64, i64)> = Vec::new();
    let n_companies = company_keys.len();
    let mut company_effective = vec![0.0; n_companies];
    let mut company_reliability_effective = vec![0.0; n_companies];
    let mut company_available_day_mass = vec![0.0; n_companies];
    let mut day_signal_values: Vec<[f64; 6]> = Vec::new();
    let mut day_signal_reliability: Vec<[f64; 6]> = Vec::new();

    for (day_idx, day) in days.iter().enumerate() {
        let day_weight = weights[day_idx];
        let observed: Vec<usize> = (0..n_companies)
            .filter(|&c| company_day_rows[c][day_idx].status == "observed")
            .collect();
        let verified_zero: Vec<usize> = (0..n_companies)
            .filter(|&c| company_day_rows[c][day_idx].status == "verified_zero")
            .collect();
        if observed.is_empty() {
            flags.insert("unobserved_day".to_string());
        }
        if !verified_zero.is_empty() {
            flags.insert("verified_zero_day".to_string());
        }

        let mut values = [0.0; 6];
        let mut reliabilities = [0.0; 6];
        for key in 0..6 {
            let available: Vec<usize> = (0..n_companies)
                .filter(|&c| company_day_rows[c][day_idx].signals[key].is_some())
                .collect();
            let conditional_weight = if available.is_empty() {
                0.0
            } else {
                1.0 / available.len() as f64
            };
            let evidence_value = if available.is_empty() {
                baseline(key)
            } else {
                available
                    .iter()
                    .map(|&c| company_day_rows[c][day_idx].signals[key].unwrap())
                    .py_sum()
                    / available.len() as f64
            };
            // Every expected company owns one fixed seat; a weak or
            // missing seat is pulled to neutral, never donated.
            let mut deviation = 0.0;
            let mut reliability_mass = 0.0;
            for &c in &available {
                let row = &company_day_rows[c][day_idx];
                let point_mass = clamp(row.point_mass[key], 0.0, 1.0);
                let company_reliability = clamp(row.reliability[key], 0.0, 1.0);
                let point_company_weight = point_mass / expected as f64;
                let reliable_company_weight = company_reliability / expected as f64;
                deviation += point_company_weight * (row.signals[key].unwrap() - baseline(key));
                reliability_mass += reliable_company_weight;
                if key == 0 {
                    company_effective[c] += day_weight * point_company_weight;
                    company_reliability_effective[c] += day_weight * reliable_company_weight;
                    company_available_day_mass[c] += day_weight;
                    for (sample_count, platform_weight) in &row.emotion_rows {
                        let leaf_weight = day_weight * (1.0 / expected as f64) * platform_weight;
                        leaf_samples.push((leaf_weight, *sample_count));
                    }
                }
            }
            values[key] = clamp100(baseline(key) + deviation);
            reliabilities[key] = reliability_mass.min(1.0);
            evidence_acc[key] += day_weight * evidence_value;
            if conditional_weight > cap + 1e-12 {
                flags.insert("conditional_company_concentration_high".to_string());
            }
        }
        day_signal_values.push(values);
        day_signal_reliability.push(reliabilities);

        let volume_available: Vec<usize> = (0..n_companies)
            .filter(|&c| company_day_rows[c][day_idx].volume.is_some())
            .collect();
        let volume_value = if volume_available.is_empty() {
            None
        } else {
            Some(
                volume_available
                    .iter()
                    .map(|&c| company_day_rows[c][day_idx].volume.unwrap())
                    .py_sum()
                    / volume_available.len() as f64,
            )
        };
        let weight_r = round_n(day_weight, 6);
        let volume_coverage_r = round_n(volume_available.len() as f64 / expected as f64, 6);
        let volume_r = volume_value.map(|v| round_n(v, 6));
        daily_volume.push((weight_r, volume_coverage_r, volume_r));

        let mut reliability_obj = Map::new();
        let mut coverage_obj = Map::new();
        for key in 0..6 {
            reliability_obj.insert(
                SIGNAL_KEYS[key].to_string(),
                json!(round_n(reliabilities[key], 6)),
            );
            let point_coverage: f64 = (0..n_companies)
                .map(|c| company_day_rows[c][day_idx].point_mass[key])
                .py_sum()
                / expected as f64;
            coverage_obj.insert(
                SIGNAL_KEYS[key].to_string(),
                json!(round_n(point_coverage, 6)),
            );
        }
        daily_diagnostics.push(json!({
            "date": day,
            "weight": weight_r,
            "status": if !observed.is_empty() {
                "observed"
            } else if !verified_zero.is_empty() {
                "verified_zero"
            } else {
                "unobserved"
            },
            "observedCompanyCount": observed.len(),
            "verifiedZeroCompanyCount": verified_zero.len(),
            "unobservedCompanyCount": expected
                - observed.len() as i64
                - verified_zero.len() as i64,
            "companyCoverage": round_n(
                observed.len() as f64 / expected as f64, 6),
            "signalReliability": reliability_obj,
            "signalPointCoverage": coverage_obj,
            "volume": volume_r,
            "volumeCompanyCoverage": volume_coverage_r,
        }));
    }

    let mut final_signals = [0.0; 6];
    let mut evidence_signals = [0.0; 6];
    let mut signal_reliability = [0.0; 6];
    for key in 0..6 {
        final_signals[key] = round1(
            days.iter()
                .enumerate()
                .map(|(d, _)| weights[d] * day_signal_values[d][key])
                .py_sum(),
        );
        signal_reliability[key] = days
            .iter()
            .enumerate()
            .map(|(d, _)| weights[d] * day_signal_reliability[d][key])
            .py_sum();
        evidence_signals[key] = round1(evidence_acc[key]);
    }
    let final_heat = heat_of(&final_signals);
    let evidence_heat = heat_of(&evidence_signals);

    // Breadth is company-equal; missing companies are exactly neutral.
    let mut hot = 0i64;
    let mut cold = 0i64;
    for c in 0..n_companies {
        let mut company_signals = [0.0; 6];
        for key in 0..6 {
            company_signals[key] = days
                .iter()
                .enumerate()
                .map(|(d, _)| {
                    let row = &company_day_rows[c][d];
                    weights[d]
                        * (baseline(key)
                            + row.point_mass[key]
                                * (row.signals[key].unwrap_or_else(|| baseline(key))
                                    - baseline(key)))
                })
                .py_sum();
        }
        let company_heat = company_signals[1] * 0.30
            + company_signals[3] * 0.15
            + company_signals[4] * 0.25
            + company_signals[ATTENTION] * 0.30;
        if company_heat > 50.0 {
            hot += 1;
        } else if company_heat < 50.0 {
            cold += 1;
        }
    }
    let breadth = round1(50.0 + 50.0 * (hot - cold) as f64 / expected as f64);

    let mut weighted_volume_lower_bound = 0.0;
    let mut volume_coverage = 0.0;
    for (weight, coverage, volume) in &daily_volume {
        if let Some(volume) = volume {
            weighted_volume_lower_bound += weight * coverage * volume;
            volume_coverage += weight * coverage;
        }
    }
    let coverage_adjusted_volume = if volume_coverage > 0.0 {
        Some(weighted_volume_lower_bound / volume_coverage)
    } else {
        None
    };

    let effective_sample = kish_effective_sample(&leaf_samples);
    let overall_reliability = signal_reliability.iter().py_sum() / SIGNAL_KEYS.len() as f64;
    if overall_reliability < 0.60 {
        flags.insert("low_reliability".to_string());
    }
    if effective_sample < 20.0 {
        flags.insert("low_effective_sample".to_string());
    }
    if daily_diagnostics
        .iter()
        .any(|r| r["status"] == json!("unobserved"))
    {
        flags.insert("unobserved_day".to_string());
    }

    let mut company_weights: Vec<Value> = Vec::new();
    for (c, key) in company_keys.iter().enumerate() {
        let effective = company_effective[c];
        if effective > cap + 1e-9 {
            flags.insert("company_influence_cap_breached".to_string());
        }
        company_weights.push(json!({
            "key": key,
            "targetWeight": round_n(1.0 / expected as f64, 6),
            "availableDayWeight": round_n(
                company_available_day_mass[c], 6),
            "effectiveWeight": round_n(effective, 6),
            "reliabilityWeight": round_n(
                company_reliability_effective[c], 6),
            "neutralisedWeight": round_n(
                (1.0 / expected as f64 - effective).max(0.0), 6),
        }));
    }
    let missing_slots = expected - n_companies as i64;
    if missing_slots != 0 {
        company_weights.push(json!({
            "key": "__missing__",
            "slotCount": missing_slots,
            "targetWeight": round_n(
                missing_slots as f64 / expected as f64, 6),
            "availableDayWeight": 0.0,
            "effectiveWeight": 0.0,
            "reliabilityWeight": 0.0,
            "neutralisedWeight": round_n(
                missing_slots as f64 / expected as f64, 6),
        }));
    }

    // Python derives shares from the rounded effective weights.
    let effective_weights: Vec<f64> = company_weights
        .iter()
        .filter(|r| r["key"] != json!("__missing__"))
        .map(|r| r["effectiveWeight"].as_f64().unwrap_or(0.0))
        .collect();
    let effective_total: f64 = effective_weights.iter().py_sum();
    let evidence_shares: Vec<f64> = if effective_total > 0.0 {
        effective_weights
            .iter()
            .map(|w| w / effective_total)
            .collect()
    } else {
        Vec::new()
    };
    let max_effective = effective_weights.iter().copied().fold(0.0, f64::max);
    let concentration = json!({
        "companyInfluenceCap": cap,
        "maxFinalCompanyWeight": round_n(max_effective, 6),
        "maxEvidenceShare": round_n(
            evidence_shares.iter().copied().fold(0.0, f64::max), 6),
        "effectiveCompanyHHI": round_n(
            evidence_shares.iter().map(|s| s * s).py_sum(), 6),
        "capBreached": max_effective > cap + 1e-9,
    });

    let mut platform_weights = Map::new();
    for (c, key) in company_keys.iter().enumerate() {
        let mut by_day = Map::new();
        for (d, day) in days.iter().enumerate() {
            by_day.insert(day.clone(), company_day_rows[c][d].platforms.clone());
        }
        platform_weights.insert(key.clone(), Value::Object(by_day));
    }

    let mut reliability_obj = Map::new();
    for key in 0..6 {
        reliability_obj.insert(
            SIGNAL_KEYS[key].to_string(),
            json!(round_n(signal_reliability[key], 6)),
        );
    }
    let final_value = signals_value(&final_signals, Some(final_heat));

    Ok(json!({
        "available": effective_sample > 0.0,
        "modelVersion": COMPANY_MODEL_VERSION,
        "signals": final_value,
        "evidenceSignals": signals_value(
            &evidence_signals, Some(evidence_heat)),
        "scores": score_personas(&final_value, breadth),
        "breadth": breadth,
        "metrics": {
            "weightedVolumeLowerBound": round_n(
                weighted_volume_lower_bound, 6),
            "coverageAdjustedVolume": coverage_adjusted_volume
                .map(|v| round_n(v, 6)),
            "volumeCoverage": round_n(volume_coverage, 6),
            "effectiveSample": round_n(effective_sample, 3),
        },
        "diagnostics": {
            "method": "platform_to_company_to_sector_per_day_then_fixed_day_weights",
            "expectedCompanyCount": expected,
            "providedCompanyCount": n_companies,
            "companyWeights": company_weights,
            "platformWeights": platform_weights,
            "effectiveDayWeights": daily_diagnostics,
            "concentration": concentration,
            "effectiveSample": round_n(effective_sample, 3),
            "reliability": round_n(overall_reliability, 6),
            "reliabilityPercent": round_n(overall_reliability * 100.0, 1),
            "signalReliability": reliability_obj,
            "statusSemantics": {
                "verified_zero": "collector verified a complete stream with zero qualifying posts",
                "unobserved": "collector cannot determine whether qualifying posts existed",
            },
            "flags": flags.iter().collect::<Vec<_>>(),
        },
    }))
}

fn signals_from_raw(
    raw: &Map<String, Value>,
    volume: Option<f64>,
) -> Result<[Option<f64>; 6], String> {
    let net = safe_float(raw.get("net"), 0.0);
    let fomo = safe_float(raw.get("fomo"), 0.0).max(0.0);
    let panic = safe_float(raw.get("panic"), 0.0).max(0.0);
    let newcomer = safe_float(raw.get("newcomer"), 0.0).max(0.0);
    let intense = safe_float(raw.get("intense"), 0.0).max(0.0);
    let mut signals = [None; 6];
    signals[0] = Some(round1(50.0 + 45.0 * net));
    signals[1] = Some(signal_from_rate(fomo, "fomo")?);
    signals[2] = Some(round1(100.0 * (1.0 - (-panic / 0.12).exp())));
    signals[3] = Some(signal_from_rate(newcomer, "newcomer")?);
    signals[4] = Some(signal_from_rate(intense, "intensity")?);
    if let Some(volume) = volume {
        let activity = 50.0 + 30.0 * (((volume.max(0.0) + 2.0) / 10.0).ln() / 1.3).tanh();
        signals[ATTENTION] = Some(round1(activity));
    }
    Ok(signals)
}

fn signals_map_value(signals: &[Option<f64>; 6]) -> Value {
    let mut obj = Map::new();
    for (i, key) in SIGNAL_KEYS.iter().enumerate() {
        if let Some(v) = signals[i] {
            obj.insert(key.to_string(), json!(v));
        }
    }
    Value::Object(obj)
}

/// Rows keyed by `str(item["date"])` (no normalisation), later wins.
fn rows_by_date_str<'a>(items: Option<&'a Vec<Value>>) -> HashMap<String, &'a Map<String, Value>> {
    let mut out = HashMap::new();
    if let Some(items) = items {
        for item in items {
            if let Some(obj) = item.as_object() {
                if let Some(date) = obj.get("date") {
                    if py_truthy(date) {
                        out.insert(py_str(date), obj);
                    }
                }
            }
        }
    }
    out
}

fn verified_zero_days(source: &Map<String, Value>) -> Result<HashSet<String>, String> {
    match source.get("verifiedZeroDays") {
        Some(Value::String(_)) => {
            let v = source.get("verifiedZeroDays").unwrap();
            Ok([normalise_day(v)?].into_iter().collect())
        }
        Some(Value::Array(items)) => items.iter().map(normalise_day).collect(),
        _ => Ok(HashSet::new()),
    }
}

/// `fairness_model.companies_from_source_analyses(source_rows,
/// trading_days)`: pure adapter from `source_analysis`-shaped rows
/// to canonical company rows. Absent `dailyRaw` stays `unobserved`;
/// only caller-verified completeness becomes `verified_zero`.
pub fn companies_from_source_analyses(
    source_rows: &Value,
    trading_days: &Value,
) -> Result<Value, String> {
    let days = normalise_days(trading_days)?;
    // grouped[company] = platform rows in input order
    let mut grouped: Vec<(String, Vec<Value>)> = Vec::new();
    let empty: Vec<Value> = Vec::new();
    let rows = as_arr(Some(source_rows)).unwrap_or(&empty);
    for source in rows {
        let source = match source.as_object() {
            Some(o) => o,
            None => return Err("every source row needs companyKey".to_string()),
        };
        let company_key = py_str_or(&[source.get("companyKey"), source.get("company")])
            .trim()
            .to_string();
        if company_key.is_empty() {
            return Err("every source row needs companyKey".to_string());
        }
        let platform = py_str_or(&[source.get("platform")]).trim().to_lowercase();
        if platform.is_empty() {
            return Err("every source row needs platform".to_string());
        }
        let analysis = as_obj(source.get("analysis")).unwrap_or(source);
        let raw_by_day = rows_by_date_str(as_arr(analysis.get("dailyRaw")));
        let mut daily_signals_by_day: HashMap<String, &Map<String, Value>> = HashMap::new();
        if let Some(map) = as_obj(source.get("dailySignals")) {
            for (day_key, item) in map {
                if let Some(obj) = item.as_object() {
                    let day = normalise_day(&json!(day_key))?;
                    daily_signals_by_day.insert(day, obj);
                }
            }
        }
        let activity = as_obj(analysis.get("activity"));
        let activity_by_day =
            rows_by_date_str(activity.and_then(|a| as_arr(a.get("dailyPostCounts"))));
        let verified_zero = verified_zero_days(source)?;

        let mut platform_days = Map::new();
        for day in &days {
            let raw_row = raw_by_day.get(day).copied();
            let activity_row = activity_by_day.get(day).copied();
            let calibrated = daily_signals_by_day.get(day).copied();
            let entry = if let Some(calibrated) = calibrated {
                let calibrated_signals = as_obj(calibrated.get("signals")).unwrap_or(calibrated);
                let status = normalise_status(Some(calibrated), StatusKind::Fairness)?;
                let mut volume = None;
                for key in ["volume", "equivalentPosts", "postCount"] {
                    if let Some(v) = calibrated.get(key) {
                        if !v.is_null() {
                            volume = Some(safe_float(Some(v), 0.0).max(0.0));
                            break;
                        }
                    }
                }
                if status == "verified_zero" && volume.is_none() {
                    volume = Some(0.0);
                }
                let fallback_count = raw_row
                    .map(|r| safe_float(r.get("sampleCount"), 0.0))
                    .unwrap_or(0.0);
                let mut signals = [None; 6];
                for (i, key) in SIGNAL_KEYS.iter().enumerate() {
                    if let Some(v) = calibrated_signals.get(*key) {
                        if !v.is_null() {
                            signals[i] = Some(clamp100(safe_float(Some(v), baseline(i))));
                        }
                    }
                }
                json!({
                    "status": status,
                    "sampleCount": (safe_float(
                        calibrated.get("sampleCount"), fallback_count)
                        as i64).max(0),
                    "signals": signals_map_value(&signals),
                    "volume": volume,
                })
            } else if let Some(raw_row) =
                raw_row.filter(|r| r.get("available").map(py_truthy).unwrap_or(false))
            {
                let empty_map = Map::new();
                let metrics = as_obj(raw_row.get("metrics")).unwrap_or(&empty_map);
                let volume = activity_row.map(|a| {
                    safe_float(
                        a.get("equivalentPosts"),
                        safe_float(a.get("postCount"), 0.0),
                    )
                });
                json!({
                    "status": "observed",
                    "sampleCount": (safe_float(
                        raw_row.get("sampleCount"), 0.0) as i64).max(0),
                    "signals": signals_map_value(
                        &signals_from_raw(metrics, volume)?),
                    "volume": volume,
                })
            } else if verified_zero.contains(day) {
                json!({
                    "status": "verified_zero",
                    "sampleCount": 0,
                    "volume": 0.0,
                })
            } else {
                json!({"status": "unobserved", "sampleCount": 0})
            };
            platform_days.insert(day.clone(), entry);
        }

        let platform_row = json!({"key": platform, "days": Value::Object(platform_days)});
        match grouped.iter_mut().find(|(k, _)| *k == company_key) {
            Some((_, platforms)) => platforms.push(platform_row),
            None => grouped.push((company_key, vec![platform_row])),
        }
    }

    grouped.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(Value::Array(
        grouped
            .into_iter()
            .map(|(key, mut platforms)| {
                platforms.sort_by(|a, b| {
                    a["key"]
                        .as_str()
                        .unwrap_or("")
                        .cmp(b["key"].as_str().unwrap_or(""))
                });
                json!({"key": key, "platforms": platforms})
            })
            .collect(),
    ))
}

/// `fairness_model.aggregate_source_analyses_company_first`.
pub fn aggregate_source_analyses_company_first(
    source_rows: &Value,
    trading_days: &Value,
    options: &SectorOptions,
) -> Result<Value, String> {
    let companies = companies_from_source_analyses(source_rows, trading_days)?;
    aggregate_sector_company_first(&companies, trading_days, options)
}

// =====================================================================
// channel_fairness_model.py: four immutable 25% channel seats
// =====================================================================

fn precision(sample_count: f64) -> f64 {
    let count = sample_count.max(0.0);
    if count > 0.0 {
        count / (count + SAMPLE_PRIOR)
    } else {
        0.0
    }
}

/// `_signals_from_metrics`: canonical signals win; otherwise the
/// `dailyRaw` metric names. Unparseable canonical values clamp from
/// the safe-float default 0.0 (unlike the fairness adapter, which
/// falls back to each signal's baseline).
fn signals_from_metrics(metrics: &Map<String, Value>) -> Result<[Option<f64>; 6], String> {
    let mut canonical = [None; 6];
    let mut any = false;
    for (i, key) in SIGNAL_KEYS.iter().enumerate() {
        if let Some(v) = metrics.get(*key) {
            if !v.is_null() {
                canonical[i] = Some(clamp100(safe_float(Some(v), 0.0)));
                any = true;
            }
        }
    }
    if any {
        return Ok(canonical);
    }
    if !["net", "fomo", "panic", "newcomer", "intense"]
        .iter()
        .any(|k| metrics.contains_key(*k))
    {
        return Ok([None; 6]);
    }
    let net = safe_float(metrics.get("net"), 0.0);
    let fomo = safe_float(metrics.get("fomo"), 0.0).max(0.0);
    let panic = safe_float(metrics.get("panic"), 0.0).max(0.0);
    let newcomer = safe_float(metrics.get("newcomer"), 0.0).max(0.0);
    let intense = safe_float(metrics.get("intense"), 0.0).max(0.0);
    let mut signals = [None; 6];
    signals[0] = Some(round1(50.0 + 45.0 * net));
    signals[1] = Some(signal_from_rate(fomo, "fomo")?);
    signals[2] = Some(round1(100.0 * (1.0 - (-panic / 0.12).exp())));
    signals[3] = Some(signal_from_rate(newcomer, "newcomer")?);
    signals[4] = Some(signal_from_rate(intense, "intensity")?);
    Ok(signals)
}

#[derive(Clone)]
struct CanonicalObs {
    status: String,
    sample_count: i64,
    signals: [Option<f64>; 6],
}

fn canonical_observation(raw: Option<&Map<String, Value>>) -> Result<CanonicalObs, String> {
    let empty = Map::new();
    let row = raw.unwrap_or(&empty);
    // Python passes None for an empty row: status is unobserved and
    // any signal-shaped fields are ignored.
    let status = normalise_status(
        if row.is_empty() { None } else { Some(row) },
        StatusKind::Channel,
    )?;
    let signals_raw = as_obj(row.get("signals")).unwrap_or(row);
    let mut signals = signals_from_metrics(signals_raw)?;
    let mut sample_count = (safe_float(row.get("sampleCount"), 0.0) as i64).max(0);
    if status == "observed" && signals.iter().any(|s| s.is_some()) && sample_count == 0 {
        sample_count = 1;
    }
    if status != "observed" {
        signals = [None; 6];
    }
    Ok(CanonicalObs {
        status,
        sample_count,
        signals,
    })
}

fn channel_source_days(
    source: &Map<String, Value>,
    days: &[String],
) -> Result<Vec<CanonicalObs>, String> {
    let empty = Map::new();
    let analysis = as_obj(source.get("analysis")).unwrap_or(&empty);
    let daily_value = if as_obj(source.get("dailySignals")).is_some() {
        source.get("dailySignals")
    } else {
        analysis.get("dailySignals")
    };
    let mut daily: HashMap<String, &Map<String, Value>> = HashMap::new();
    if let Some(map) = as_obj(daily_value) {
        for (day_key, item) in map {
            if let Some(obj) = item.as_object() {
                daily.insert(normalise_day(&json!(day_key))?, obj);
            }
        }
    }
    let mut raw_by_day: HashMap<String, &Map<String, Value>> = HashMap::new();
    if let Some(items) = as_arr(analysis.get("dailyRaw")) {
        for item in items {
            if let Some(obj) = item.as_object() {
                if let Some(date) = obj.get("date") {
                    if py_truthy(date) {
                        raw_by_day.insert(normalise_day(date)?, obj);
                    }
                }
            }
        }
    }
    let verified = verified_zero_days(source)?;

    let mut result = Vec::new();
    for day in days {
        if let Some(row) = daily.get(day) {
            result.push(canonical_observation(Some(row))?);
            continue;
        }
        let raw = raw_by_day.get(day).copied();
        let raw_observed = raw
            .map(|r| {
                r.get("available")
                    .map(|v| v == &json!(true))
                    .unwrap_or(false)
                    || r.get("status").and_then(|v| v.as_str()) == Some("observed")
            })
            .unwrap_or(false);
        if let Some(raw) = raw.filter(|_| raw_observed) {
            let metrics = as_obj(raw.get("metrics")).unwrap_or(raw);
            let synthetic = json!({
                "status": "observed",
                "sampleCount": raw.get("sampleCount").cloned()
                    .unwrap_or(json!(0)),
                "signals": signals_map_value(
                    &signals_from_metrics(metrics)?),
            });
            result.push(canonical_observation(synthetic.as_object())?);
        } else if verified.contains(day) {
            result.push(CanonicalObs {
                status: "verified_zero".to_string(),
                sample_count: 0,
                signals: [None; 6],
            });
        } else {
            result.push(CanonicalObs {
                status: "unobserved".to_string(),
                sample_count: 0,
                signals: [None; 6],
            });
        }
    }
    Ok(result)
}

struct ChannelSpec {
    mode: String,
    expected_units: Vec<String>,
    allow_attention: bool,
}

fn parse_specs(channel_specs: &Value) -> Result<Vec<ChannelSpec>, String> {
    let specs = match channel_specs.as_object() {
        Some(o) => o,
        None => return Err("channel_specs must be a mapping".to_string()),
    };
    let missing: Vec<&str> = CHANNELS
        .iter()
        .copied()
        .filter(|c| !specs.contains_key(*c))
        .collect();
    if !missing.is_empty() {
        return Err(format!("missing channel specs: {}", missing.join(", ")));
    }
    let mut unexpected: Vec<&String> = specs
        .keys()
        .filter(|k| !CHANNELS.contains(&k.as_str()))
        .collect();
    unexpected.sort();
    if !unexpected.is_empty() {
        let names: Vec<&str> = unexpected.iter().map(|s| s.as_str()).collect();
        return Err(format!("unexpected channel specs: {}", names.join(", ")));
    }
    let mut parsed = Vec::new();
    for channel in CHANNELS {
        let raw = match specs[channel].as_object() {
            Some(o) => o,
            None => return Err(format!("channel spec for {channel} must be a mapping")),
        };
        let mode = py_str_or(&[raw.get("mode")]).trim().to_lowercase();
        if mode != "company" && mode != "sector" {
            return Err(format!(
                "channel {channel} mode must be 'company' or 'sector'"
            ));
        }
        let expected_raw = match as_arr(raw.get("expectedUnits")) {
            Some(a) => a,
            None => {
                return Err(format!(
                    "channel {channel} expectedUnits must be an \
                     explicit sequence"
                ))
            }
        };
        let expected: Vec<String> = expected_raw
            .iter()
            .map(|item| py_str(item).trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        if expected.is_empty() {
            return Err(format!("channel {channel} expectedUnits cannot be empty"));
        }
        if expected.iter().collect::<HashSet<_>>().len() != expected.len() {
            return Err(format!("channel {channel} expectedUnits must be unique"));
        }
        let allow_attention = match raw.get("allowAttention") {
            Some(v) => py_truthy(v),
            None => true,
        };
        parsed.push(ChannelSpec {
            mode,
            expected_units: expected,
            allow_attention,
        });
    }
    Ok(parsed)
}

struct UnitDay {
    status: String,
    signals: [Option<f64>; 6],
    signal_samples: [i64; 6],
    sample_count: i64,
}

/// `_merge_unit_day`: duplicate views of one unit average equally and
/// keep the max sample count, so copying a source is idempotent.
fn merge_unit_day(rows: &[CanonicalObs]) -> UnitDay {
    let observed: Vec<&CanonicalObs> = rows.iter().filter(|r| r.status == "observed").collect();
    if !observed.is_empty() {
        let mut signals = [None; 6];
        let mut signal_samples = [0i64; 6];
        for key in 0..6 {
            let eligible: Vec<&&CanonicalObs> = observed
                .iter()
                .filter(|r| r.signals[key].is_some())
                .collect();
            if eligible.is_empty() {
                continue;
            }
            signals[key] = Some(
                eligible.iter().map(|r| r.signals[key].unwrap()).py_sum() / eligible.len() as f64,
            );
            signal_samples[key] = eligible.iter().map(|r| r.sample_count).max().unwrap_or(0);
        }
        let sample_count = signal_samples.iter().copied().max().unwrap_or(0);
        return UnitDay {
            status: "observed".to_string(),
            signals,
            signal_samples,
            sample_count,
        };
    }
    let status = if rows.iter().any(|r| r.status == "verified_zero") {
        "verified_zero"
    } else {
        "unobserved"
    }
    .to_string();
    UnitDay {
        status,
        signals: [None; 6],
        signal_samples: [0; 6],
        sample_count: 0,
    }
}

/// `channel_fairness_model.aggregate_channel_fairness(source_rows,
/// trading_days, channel_specs, day_weights=...)`: four immutable
/// 25% seats (eastmoney/sina/ths/taoguba); within a channel every
/// expected unit owns a fixed seat and shrinks by its own
/// `n / (n + 12)` precision. Missing seats stay neutral.
pub fn aggregate_channel_fairness(
    source_rows: &Value,
    trading_days: &Value,
    channel_specs: &Value,
    day_weights: &[f64],
) -> Result<Value, String> {
    let days = normalise_days(trading_days)?;
    if days.len() != 3 || days.iter().collect::<HashSet<_>>().len() != 3 {
        return Err("exactly three unique trading days are required".to_string());
    }
    if day_weights.len() != 3 {
        return Err("day_weights must contain exactly three values".to_string());
    }
    let raw_weights: Vec<f64> = day_weights
        .iter()
        .map(|w| safe_f64(*w, 0.0).max(0.0))
        .collect();
    let total_weight: f64 = raw_weights.iter().py_sum();
    if total_weight <= 0.0 {
        return Err("day_weights must contain positive mass".to_string());
    }
    let weights: Vec<f64> = raw_weights.iter().map(|w| w / total_weight).collect();
    let specs = parse_specs(channel_specs)?;

    let mut flags: BTreeSet<String> = BTreeSet::new();
    // grouped[channel][unit][day] = canonical observations
    let mut grouped: Vec<Vec<Vec<Vec<CanonicalObs>>>> = specs
        .iter()
        .map(|s| {
            s.expected_units
                .iter()
                .map(|_| days.iter().map(|_| Vec::new()).collect())
                .collect()
        })
        .collect();
    let mut ignored_channel_rows = 0usize;
    let empty: Vec<Value> = Vec::new();
    for source in as_arr(Some(source_rows)).unwrap_or(&empty) {
        let source = match source.as_object() {
            Some(o) => o,
            None => continue,
        };
        let channel = py_str_or(&[source.get("channel"), source.get("platform")])
            .trim()
            .to_lowercase();
        let channel_idx = match CHANNELS.iter().position(|c| *c == channel) {
            Some(i) => i,
            None => {
                ignored_channel_rows += 1;
                continue;
            }
        };
        let unit_key = py_str_or(&[
            source.get("unitKey"),
            source.get("companyKey"),
            source.get("sectorKey"),
        ])
        .trim()
        .to_string();
        if unit_key.is_empty() {
            return Err("every recognised source row needs unitKey".to_string());
        }
        let unit_idx = match specs[channel_idx]
            .expected_units
            .iter()
            .position(|u| *u == unit_key)
        {
            Some(i) => i,
            None => {
                flags.insert(format!("{channel}_unexpected_unit_ignored"));
                continue;
            }
        };
        let source_days = channel_source_days(source, &days)?;
        for (day_idx, obs) in source_days.into_iter().enumerate() {
            grouped[channel_idx][unit_idx][day_idx].push(obs);
        }
    }
    if ignored_channel_rows > 0 {
        flags.insert("unknown_channel_rows_ignored".to_string());
    }

    // unit_days[channel][unit][day]
    let mut unit_days: Vec<Vec<Vec<UnitDay>>> = Vec::new();
    for (channel_idx, spec) in specs.iter().enumerate() {
        let mut channel_units = Vec::new();
        for unit_idx in 0..spec.expected_units.len() {
            let mut unit = Vec::new();
            for day_idx in 0..days.len() {
                let rows = &grouped[channel_idx][unit_idx][day_idx];
                if rows.len() > 1 {
                    flags.insert("duplicate_unit_sources_collapsed".to_string());
                }
                unit.push(merge_unit_day(rows));
            }
            channel_units.push(unit);
        }
        unit_days.push(channel_units);
    }

    struct ChannelDay {
        status: String,
        observed_units: usize,
        unit_coverage: f64,
        reliability: [f64; 6],
    }
    let mut channel_day: Vec<Vec<ChannelDay>> = Vec::new();
    let mut channel_signal_values = [[0.0; 6]; 4];
    let mut channel_evidence_values = [[0.0; 6]; 4];
    let mut channel_reliability = [[0.0; 6]; 4];
    let mut channel_point_coverage = [[0.0; 6]; 4];

    for (channel_idx, channel) in CHANNELS.iter().enumerate() {
        let spec = &specs[channel_idx];
        let expected_count = spec.expected_units.len() as f64;
        if !spec.allow_attention {
            flags.insert(format!("{channel}_attention_disabled"));
        }
        let any_rows = grouped[channel_idx]
            .iter()
            .any(|unit| unit.iter().any(|day| !day.is_empty()));
        if !any_rows {
            flags.insert(format!("{channel}_missing"));
        }
        if grouped[channel_idx]
            .iter()
            .any(|unit| unit.iter().all(|day| day.is_empty()))
        {
            flags.insert(format!("{channel}_missing_units"));
        }

        let mut per_day_values: Vec<[f64; 6]> = Vec::new();
        let mut per_day_evidence: Vec<[f64; 6]> = Vec::new();
        let mut per_day_reliability: Vec<[f64; 6]> = Vec::new();
        let mut per_day_coverage: Vec<[f64; 6]> = Vec::new();
        let mut channel_days: Vec<ChannelDay> = Vec::new();
        for day_idx in 0..days.len() {
            let observed_units = (0..spec.expected_units.len())
                .filter(|&u| unit_days[channel_idx][u][day_idx].status == "observed")
                .count();
            let verified_units = (0..spec.expected_units.len())
                .filter(|&u| unit_days[channel_idx][u][day_idx].status == "verified_zero")
                .count();
            let mut values = [0.0; 6];
            let mut evidence = [0.0; 6];
            let mut reliabilities = [0.0; 6];
            let mut coverages = [0.0; 6];
            for signal in 0..6 {
                if signal == ATTENTION && !spec.allow_attention {
                    values[signal] = baseline(signal);
                    evidence[signal] = baseline(signal);
                    reliabilities[signal] = 0.0;
                    coverages[signal] = 0.0;
                    continue;
                }
                let available: Vec<usize> = (0..spec.expected_units.len())
                    .filter(|&u| unit_days[channel_idx][u][day_idx].signals[signal].is_some())
                    .collect();
                let deviation: f64 = available
                    .iter()
                    .map(|&u| {
                        unit_days[channel_idx][u][day_idx].signals[signal].unwrap()
                            - baseline(signal)
                    })
                    .py_sum()
                    / expected_count;
                // Each fixed seat shrinks by that unit's own sample;
                // a high-n neutral unit cannot lend precision.
                let shrunk_deviation: f64 = available
                    .iter()
                    .map(|&u| {
                        let unit = &unit_days[channel_idx][u][day_idx];
                        (unit.signals[signal].unwrap() - baseline(signal))
                            * precision(unit.signal_samples[signal] as f64)
                    })
                    .py_sum()
                    / expected_count;
                evidence[signal] = clamp100(baseline(signal) + deviation);
                values[signal] = clamp100(baseline(signal) + shrunk_deviation);
                coverages[signal] = available.len() as f64 / expected_count;
                reliabilities[signal] = available
                    .iter()
                    .map(|&u| {
                        precision(unit_days[channel_idx][u][day_idx].signal_samples[signal] as f64)
                    })
                    .py_sum()
                    / expected_count;
            }
            let status = if observed_units > 0 {
                "observed"
            } else if verified_units > 0 {
                "verified_zero"
            } else {
                "unobserved"
            }
            .to_string();
            channel_days.push(ChannelDay {
                status,
                observed_units,
                unit_coverage: observed_units as f64 / expected_count,
                reliability: reliabilities,
            });
            per_day_values.push(values);
            per_day_evidence.push(evidence);
            per_day_reliability.push(reliabilities);
            per_day_coverage.push(coverages);
        }
        channel_day.push(channel_days);
        for signal in 0..6 {
            let combine = |per_day: &Vec<[f64; 6]>| -> f64 {
                days.iter()
                    .enumerate()
                    .map(|(d, _)| weights[d] * per_day[d][signal])
                    .py_sum()
            };
            channel_signal_values[channel_idx][signal] = combine(&per_day_values);
            channel_evidence_values[channel_idx][signal] = combine(&per_day_evidence);
            channel_reliability[channel_idx][signal] = combine(&per_day_reliability);
            channel_point_coverage[channel_idx][signal] = combine(&per_day_coverage);
        }
    }

    let mut final_signals = [0.0; 6];
    let mut evidence_signals = [0.0; 6];
    let mut signal_reliability = [0.0; 6];
    for signal in 0..6 {
        let seat = |values: &[[f64; 6]; 4]| -> f64 {
            baseline(signal)
                + (0..4)
                    .map(|c| CHANNEL_TARGET_WEIGHT * (values[c][signal] - baseline(signal)))
                    .py_sum()
        };
        final_signals[signal] = round1(seat(&channel_signal_values));
        evidence_signals[signal] = round1(seat(&channel_evidence_values));
        signal_reliability[signal] = (0..4)
            .map(|c| CHANNEL_TARGET_WEIGHT * channel_reliability[c][signal])
            .py_sum();
    }
    let final_heat = heat_of(&final_signals);
    let evidence_heat = heat_of(&evidence_signals);

    let mut hot = 0i64;
    let mut cold = 0i64;
    for values in &channel_signal_values {
        let channel_heat =
            values[1] * 0.30 + values[3] * 0.15 + values[4] * 0.25 + values[ATTENTION] * 0.30;
        if channel_heat > 50.0 {
            hot += 1;
        } else if channel_heat < 50.0 {
            cold += 1;
        }
    }
    let breadth = round1(50.0 + 50.0 * (hot - cold) as f64 / CHANNELS.len() as f64);

    let mut channel_weights: Vec<Value> = Vec::new();
    let mut platform_summary: Vec<Value> = Vec::new();
    for (channel_idx, channel) in CHANNELS.iter().enumerate() {
        let spec = &specs[channel_idx];
        let formal_influence = CHANNEL_TARGET_WEIGHT
            * channel_reliability[channel_idx]
                .iter()
                .copied()
                .fold(0.0, f64::max);
        let average_reliability =
            channel_reliability[channel_idx].iter().py_sum() / SIGNAL_KEYS.len() as f64;
        let observed_units = (0..spec.expected_units.len())
            .filter(|&u| (0..days.len()).any(|d| unit_days[channel_idx][u][d].status == "observed"))
            .count();
        let weight_row = json!({
            "key": channel,
            "channel": channel,
            "targetWeight": CHANNEL_TARGET_WEIGHT,
            "formalInfluence": round_n(formal_influence, 6),
            "neutralisedWeight": round_n(
                CHANNEL_TARGET_WEIGHT - formal_influence, 6),
            "reliability": round_n(average_reliability, 6),
            "reliabilityPercent": round_n(average_reliability * 100.0, 1),
            "available": observed_units > 0,
        });
        channel_weights.push(weight_row.clone());
        let mut summary = weight_row.as_object().unwrap().clone();
        summary.insert("mode".to_string(), json!(spec.mode));
        summary.insert(
            "expectedUnitCount".to_string(),
            json!(spec.expected_units.len()),
        );
        summary.insert("observedUnitCount".to_string(), json!(observed_units));
        summary.insert("allowAttention".to_string(), json!(spec.allow_attention));
        summary.insert(
            "emotionWeight".to_string(),
            json!(round_n(
                CHANNEL_TARGET_WEIGHT * channel_reliability[channel_idx][0],
                6,
            )),
        );
        summary.insert(
            "attentionWeight".to_string(),
            json!(round_n(
                CHANNEL_TARGET_WEIGHT * channel_reliability[channel_idx][ATTENTION],
                6,
            )),
        );
        platform_summary.push(Value::Object(summary));
    }

    let mut unit_weights = Map::new();
    for (channel_idx, channel) in CHANNELS.iter().enumerate() {
        let spec = &specs[channel_idx];
        let seat = CHANNEL_TARGET_WEIGHT / spec.expected_units.len() as f64;
        let rows: Vec<Value> = spec
            .expected_units
            .iter()
            .enumerate()
            .map(|(unit_idx, unit)| {
                let effective = seat
                    * days
                        .iter()
                        .enumerate()
                        .map(|(d, _)| {
                            let unit_day = &unit_days[channel_idx][unit_idx][d];
                            weights[d]
                                * precision(unit_day.signal_samples[0] as f64)
                                * if unit_day.signals[0].is_some() {
                                    1.0
                                } else {
                                    0.0
                                }
                        })
                        .py_sum();
                json!({
                    "key": unit,
                    "mode": spec.mode,
                    "targetWithinChannel": round_n(
                        1.0 / spec.expected_units.len() as f64, 6),
                    "targetFinalWeight": round_n(seat, 6),
                    "formalInfluence": round_n(effective, 6),
                    "neutralisedWeight": round_n(seat - effective, 6),
                })
            })
            .collect();
        unit_weights.insert(channel.to_string(), Value::Array(rows));
    }

    let mut effective_days: Vec<Value> = Vec::new();
    for (day_idx, day) in days.iter().enumerate() {
        let mut target_weights = Map::new();
        let mut formal_influence = Map::new();
        let mut channels_obj = Map::new();
        for (channel_idx, channel) in CHANNELS.iter().enumerate() {
            target_weights.insert(channel.to_string(), json!(CHANNEL_TARGET_WEIGHT));
            formal_influence.insert(
                channel.to_string(),
                json!(round_n(
                    CHANNEL_TARGET_WEIGHT
                        * weights[day_idx]
                        * channel_day[channel_idx][day_idx].reliability[0],
                    6,
                )),
            );
            let mut reliability_obj = Map::new();
            for signal in 0..6 {
                reliability_obj.insert(
                    SIGNAL_KEYS[signal].to_string(),
                    json!(round_n(
                        channel_day[channel_idx][day_idx].reliability[signal],
                        6,
                    )),
                );
            }
            channels_obj.insert(
                channel.to_string(),
                json!({
                    "status": channel_day[channel_idx][day_idx].status,
                    "observedUnitCount":
                        channel_day[channel_idx][day_idx].observed_units,
                    "unitCoverage": round_n(
                        channel_day[channel_idx][day_idx].unit_coverage,
                        6),
                    "signalReliability": reliability_obj,
                }),
            );
        }
        effective_days.push(json!({
            "date": day,
            "weight": round_n(weights[day_idx], 6),
            "channelTargetWeights": target_weights,
            "channelFormalInfluence": formal_influence,
            "channels": channels_obj,
        }));
    }

    let overall_reliability = signal_reliability.iter().py_sum() / SIGNAL_KEYS.len() as f64;
    if overall_reliability < 0.60 {
        flags.insert("low_reliability".to_string());
    }
    let observed_channel_count = channel_weights
        .iter()
        .filter(|r| r["available"] == json!(true))
        .count();
    if observed_channel_count < CHANNELS.len() {
        flags.insert("missing_channels_neutralised".to_string());
    }

    // Python reads target/formal back from the rounded weight rows.
    let max_target = channel_weights
        .iter()
        .map(|r| r["targetWeight"].as_f64().unwrap_or(0.0))
        .fold(0.0, f64::max);
    let max_formal = channel_weights
        .iter()
        .map(|r| r["formalInfluence"].as_f64().unwrap_or(0.0))
        .fold(0.0, f64::max);
    let concentration = json!({
        "channelInfluenceCap": CHANNEL_TARGET_WEIGHT,
        "maxTargetChannelWeight": round_n(max_target, 6),
        "maxFormalChannelInfluence": round_n(max_formal, 6),
        "targetChannelHHI": round_n(
            channel_weights
                .iter()
                .map(|r| {
                    let w = r["targetWeight"].as_f64().unwrap_or(0.0);
                    w * w
                })
                .py_sum(),
            6),
        "capBreached": max_target > CHANNEL_TARGET_WEIGHT + 1e-12
            || max_formal > CHANNEL_TARGET_WEIGHT + 1e-12,
    });

    let unique_samples: i64 = unit_days
        .iter()
        .flat_map(|units| units.iter())
        .flat_map(|unit| unit.iter())
        .map(|day| day.sample_count)
        .sum();

    let mut reliability_obj = Map::new();
    for signal in 0..6 {
        reliability_obj.insert(
            SIGNAL_KEYS[signal].to_string(),
            json!(round_n(signal_reliability[signal], 6)),
        );
    }
    let mut channel_signals_obj = Map::new();
    let mut channel_coverage_obj = Map::new();
    for (channel_idx, channel) in CHANNELS.iter().enumerate() {
        let rounded: [f64; 6] =
            std::array::from_fn(|signal| round1(channel_signal_values[channel_idx][signal]));
        channel_signals_obj.insert(channel.to_string(), signals_value(&rounded, None));
        let mut coverage = Map::new();
        for signal in 0..6 {
            coverage.insert(
                SIGNAL_KEYS[signal].to_string(),
                json!(round_n(channel_point_coverage[channel_idx][signal], 6)),
            );
        }
        channel_coverage_obj.insert(channel.to_string(), Value::Object(coverage));
    }
    let final_value = signals_value(&final_signals, Some(final_heat));

    Ok(json!({
        "available": observed_channel_count > 0,
        "modelVersion": CHANNEL_MODEL_VERSION,
        "signals": final_value,
        "evidenceSignals": signals_value(
            &evidence_signals, Some(evidence_heat)),
        "scores": score_personas(&final_value, breadth),
        "breadth": breadth,
        "metrics": {
            "rawSampleCount": unique_samples,
            "effectiveSample": round_n(
                unique_samples as f64 * overall_reliability, 3),
            "observedChannelCount": observed_channel_count,
            "channelCoverage": round_n(
                observed_channel_count as f64 / CHANNELS.len() as f64, 6),
        },
        "diagnostics": {
            "method": "fixed_four_channels_then_fixed_units_then_fixed_50_30_20",
            "channelWeights": channel_weights,
            "unitWeights": unit_weights,
            "effectiveDayWeights": effective_days,
            "reliability": round_n(overall_reliability, 6),
            "reliabilityPercent": round_n(overall_reliability * 100.0, 1),
            "signalReliability": reliability_obj,
            "channelSignals": channel_signals_obj,
            "channelPointCoverage": channel_coverage_obj,
            "platformSummary": platform_summary,
            "flags": flags.iter().collect::<Vec<_>>(),
            "concentration": concentration,
            "samplePrior": SAMPLE_PRIOR,
            "statusSemantics": {
                "verified_zero": "collector verified a complete stream with zero qualifying posts",
                "unobserved": "collector cannot determine whether qualifying posts existed",
            },
        },
    }))
}

/// Python alias `aggregate_channel_balanced`.
pub fn aggregate_channel_balanced(
    source_rows: &Value,
    trading_days: &Value,
    channel_specs: &Value,
    day_weights: &[f64],
) -> Result<Value, String> {
    aggregate_channel_fairness(source_rows, trading_days, channel_specs, day_weights)
}

#[cfg(test)]
mod tests {
    use super::*;

    const DAYS: [&str; 3] = ["2026-08-06", "2026-08-05", "2026-08-04"];

    fn days() -> Value {
        json!(DAYS)
    }
    fn sig(v: f64) -> Value {
        sig_att(v, v)
    }
    fn sig_att(v: f64, att: f64) -> Value {
        json!({
            "optimism": v, "fomo": v, "panic": (v - 50.0).max(0.0),
            "newcomer": v, "intensity": v, "attention": att,
        })
    }
    fn obs(v: f64, sample: i64) -> Value {
        json!({"status": "observed", "sampleCount": sample,
               "signals": sig(v)})
    }
    fn obs_att(v: f64, sample: i64, att: f64) -> Value {
        json!({"status": "observed", "sampleCount": sample,
               "signals": sig_att(v, att)})
    }
    fn vz() -> Value {
        json!({"status": "verified_zero"})
    }
    fn unobs() -> Value {
        json!({"status": "unobserved"})
    }
    fn daily(rows: [Value; 3]) -> Value {
        let mut obj = Map::new();
        for (day, row) in DAYS.iter().zip(rows) {
            obj.insert(day.to_string(), row);
        }
        Value::Object(obj)
    }
    fn golden(text: &str) -> Value {
        serde_json::from_str(text).unwrap()
    }

    // Full-output golden vectors generated by the Python models
    // (barometer/fairness_model.py + channel_fairness_model.py,
    // 2026-12-24) for the inputs built in each test below.
    const GOLDEN_CHANNEL_RICH: &str = concat!(
        r#"{"available":true,"breadth":75.0,"diagnostics":{"channelPointCoverage":{"eastmoney":{"attention""#,
        r#":0.5,"fomo":0.6,"intensity":0.5,"newcomer":0.6,"optimism":0.5,"panic":0.6},"sina":{"attention":0"#,
        r#".333333,"fomo":0.333333,"intensity":0.333333,"newcomer":0.333333,"optimism":0.333333,"panic":0.3"#,
        r#"33333},"taoguba":{"attention":1.0,"fomo":1.0,"intensity":1.0,"newcomer":1.0,"optimism":1.0,"pani"#,
        r#"c":1.0},"ths":{"attention":0.0,"fomo":1.0,"intensity":1.0,"newcomer":1.0,"optimism":1.0,"panic":"#,
        r#"1.0}},"channelSignals":{"eastmoney":{"attention":54.8,"fomo":49.6,"intensity":54.8,"newcomer":49"#,
        r#".6,"optimism":54.8,"panic":4.9},"sina":{"attention":51.9,"fomo":51.9,"intensity":51.9,"newcomer""#,
        r#":51.9,"optimism":51.9,"panic":1.9},"taoguba":{"attention":46.6,"fomo":46.6,"intensity":46.6,"new"#,
        r#"comer":46.6,"optimism":46.6,"panic":0.0},"ths":{"attention":50.0,"fomo":84.4,"intensity":84.4,"n"#,
        r#"ewcomer":84.4,"optimism":84.4,"panic":34.4}},"channelWeights":[{"available":true,"channel":"east"#,
        r#"money","formalInfluence":0.084737,"key":"eastmoney","neutralisedWeight":0.165263,"reliability":0"#,
        r#".284473,"reliabilityPercent":28.4,"targetWeight":0.25},{"available":true,"channel":"sina","forma"#,
        r#"lInfluence":0.068625,"key":"sina","neutralisedWeight":0.181375,"reliability":0.2745,"reliability"#,
        r#"Percent":27.4,"targetWeight":0.25},{"available":true,"channel":"ths","formalInfluence":0.235849,"#,
        r#""key":"ths","neutralisedWeight":0.014151,"reliability":0.786164,"reliabilityPercent":78.6,"targe"#,
        r#"tWeight":0.25},{"available":true,"channel":"taoguba","formalInfluence":0.056607,"key":"taoguba","#,
        r#""neutralisedWeight":0.193393,"reliability":0.226429,"reliabilityPercent":22.6,"targetWeight":0.2"#,
        r#"5}],"concentration":{"capBreached":false,"channelInfluenceCap":0.25,"maxFormalChannelInfluence":"#,
        r#"0.235849,"maxTargetChannelWeight":0.25,"targetChannelHHI":0.25},"effectiveDayWeights":[{"channel"#,
        r#"FormalInfluence":{"eastmoney":0.041667,"sina":0.037202,"taoguba":0.017857,"ths":0.117925},"chann"#,
        r#"elTargetWeights":{"eastmoney":0.25,"sina":0.25,"taoguba":0.25,"ths":0.25},"channels":{"eastmoney"#,
        r#"":{"observedUnitCount":2,"signalReliability":{"attention":0.333333,"fomo":0.460317,"intensity":0"#,
        r#".333333,"newcomer":0.460317,"optimism":0.333333,"panic":0.460317},"status":"observed","unitCover"#,
        r#"age":0.666667},"sina":{"observedUnitCount":1,"signalReliability":{"attention":0.297619,"fomo":0."#,
        r#"297619,"intensity":0.297619,"newcomer":0.297619,"optimism":0.297619,"panic":0.297619},"status":""#,
        r#"observed","unitCoverage":0.333333},"taoguba":{"observedUnitCount":1,"signalReliability":{"attent"#,
        r#"ion":0.142857,"fomo":0.142857,"intensity":0.142857,"newcomer":0.142857,"optimism":0.142857,"pani"#,
        r#"c":0.142857},"status":"observed","unitCoverage":1.0},"ths":{"observedUnitCount":1,"signalReliabi"#,
        r#"lity":{"attention":0.0,"fomo":0.943396,"intensity":0.943396,"newcomer":0.943396,"optimism":0.943"#,
        r#"396,"panic":0.943396},"status":"observed","unitCoverage":1.0}},"date":"2026-08-06","weight":0.5}"#,
        r#",{"channelFormalInfluence":{"eastmoney":0.0125,"sina":0.020161,"taoguba":0.01875,"ths":0.070755}"#,
        r#","channelTargetWeights":{"eastmoney":0.25,"sina":0.25,"taoguba":0.25,"ths":0.25},"channels":{"ea"#,
        r#"stmoney":{"observedUnitCount":2,"signalReliability":{"attention":0.166667,"fomo":0.318182,"inten"#,
        r#"sity":0.166667,"newcomer":0.318182,"optimism":0.166667,"panic":0.318182},"status":"observed","un"#,
        r#"itCoverage":0.666667},"sina":{"observedUnitCount":1,"signalReliability":{"attention":0.268817,"f"#,
        r#"omo":0.268817,"intensity":0.268817,"newcomer":0.268817,"optimism":0.268817,"panic":0.268817},"st"#,
        r#"atus":"observed","unitCoverage":0.333333},"taoguba":{"observedUnitCount":1,"signalReliability":{"#,
        r#""attention":0.25,"fomo":0.25,"intensity":0.25,"newcomer":0.25,"optimism":0.25,"panic":0.25},"sta"#,
        r#"tus":"observed","unitCoverage":1.0},"ths":{"observedUnitCount":1,"signalReliability":{"attention"#,
        r#"":0.0,"fomo":0.943396,"intensity":0.943396,"newcomer":0.943396,"optimism":0.943396,"panic":0.943"#,
        r#"396},"status":"observed","unitCoverage":1.0}},"date":"2026-08-05","weight":0.3},{"channelFormalI"#,
        r#"nfluence":{"eastmoney":0.003333,"sina":0.011261,"taoguba":0.02,"ths":0.04717},"channelTargetWeig"#,
        r#"hts":{"eastmoney":0.25,"sina":0.25,"taoguba":0.25,"ths":0.25},"channels":{"eastmoney":{"observed"#,
        r#"UnitCount":1,"signalReliability":{"attention":0.066667,"fomo":0.066667,"intensity":0.066667,"new"#,
        r#"comer":0.066667,"optimism":0.066667,"panic":0.066667},"status":"observed","unitCoverage":0.33333"#,
        r#"3},"sina":{"observedUnitCount":1,"signalReliability":{"attention":0.225225,"fomo":0.225225,"inte"#,
        r#"nsity":0.225225,"newcomer":0.225225,"optimism":0.225225,"panic":0.225225},"status":"observed","u"#,
        r#"nitCoverage":0.333333},"taoguba":{"observedUnitCount":1,"signalReliability":{"attention":0.4,"fo"#,
        r#"mo":0.4,"intensity":0.4,"newcomer":0.4,"optimism":0.4,"panic":0.4},"status":"observed","unitCove"#,
        r#"rage":1.0},"ths":{"observedUnitCount":1,"signalReliability":{"attention":0.0,"fomo":0.943396,"in"#,
        r#"tensity":0.943396,"newcomer":0.943396,"optimism":0.943396,"panic":0.943396},"status":"observed","#,
        r#""unitCoverage":1.0}},"date":"2026-08-04","weight":0.2}],"flags":["duplicate_unit_sources_collaps"#,
        r#"ed","eastmoney_missing_units","eastmoney_unexpected_unit_ignored","low_reliability","ths_attenti"#,
        r#"on_disabled","unknown_channel_rows_ignored"],"method":"fixed_four_channels_then_fixed_units_then"#,
        r#"_fixed_50_30_20","platformSummary":[{"allowAttention":true,"attentionWeight":0.0575,"available":"#,
        r#"true,"channel":"eastmoney","emotionWeight":0.0575,"expectedUnitCount":3,"formalInfluence":0.0847"#,
        r#"37,"key":"eastmoney","mode":"company","neutralisedWeight":0.165263,"observedUnitCount":2,"reliab"#,
        r#"ility":0.284473,"reliabilityPercent":28.4,"targetWeight":0.25},{"allowAttention":true,"attention"#,
        r#"Weight":0.068625,"available":true,"channel":"sina","emotionWeight":0.068625,"expectedUnitCount":"#,
        r#"3,"formalInfluence":0.068625,"key":"sina","mode":"company","neutralisedWeight":0.181375,"observe"#,
        r#"dUnitCount":1,"reliability":0.2745,"reliabilityPercent":27.4,"targetWeight":0.25},{"allowAttenti"#,
        r#"on":false,"attentionWeight":0.0,"available":true,"channel":"ths","emotionWeight":0.235849,"expec"#,
        r#"tedUnitCount":1,"formalInfluence":0.235849,"key":"ths","mode":"sector","neutralisedWeight":0.014"#,
        r#"151,"observedUnitCount":1,"reliability":0.786164,"reliabilityPercent":78.6,"targetWeight":0.25},"#,
        r#"{"allowAttention":true,"attentionWeight":0.056607,"available":true,"channel":"taoguba","emotionW"#,
        r#"eight":0.056607,"expectedUnitCount":1,"formalInfluence":0.056607,"key":"taoguba","mode":"sector""#,
        r#","neutralisedWeight":0.193393,"observedUnitCount":1,"reliability":0.226429,"reliabilityPercent":"#,
        r#"22.6,"targetWeight":0.25}],"reliability":0.392891,"reliabilityPercent":39.3,"samplePrior":12.0,""#,
        r#"signalReliability":{"attention":0.182732,"fomo":0.445818,"intensity":0.418581,"newcomer":0.44581"#,
        r#"8,"optimism":0.418581,"panic":0.445818},"statusSemantics":{"unobserved":"collector cannot determ"#,
        r#"ine whether qualifying posts existed","verified_zero":"collector verified a complete stream with"#,
        r#" zero qualifying posts"},"unitWeights":{"eastmoney":[{"formalInfluence":0.040278,"key":"a","mode"#,
        r#"":"company","neutralisedWeight":0.043056,"targetFinalWeight":0.083333,"targetWithinChannel":0.33"#,
        r#"3333},{"formalInfluence":0.017222,"key":"b","mode":"company","neutralisedWeight":0.066111,"targe"#,
        r#"tFinalWeight":0.083333,"targetWithinChannel":0.333333},{"formalInfluence":0.0,"key":"c","mode":""#,
        r#"company","neutralisedWeight":0.083333,"targetFinalWeight":0.083333,"targetWithinChannel":0.33333"#,
        r#"3}],"sina":[{"formalInfluence":0.068625,"key":"a","mode":"company","neutralisedWeight":0.014708,"#,
        r#""targetFinalWeight":0.083333,"targetWithinChannel":0.333333},{"formalInfluence":0.0,"key":"b","m"#,
        r#"ode":"company","neutralisedWeight":0.083333,"targetFinalWeight":0.083333,"targetWithinChannel":0"#,
        r#".333333},{"formalInfluence":0.0,"key":"c","mode":"company","neutralisedWeight":0.083333,"targetF"#,
        r#"inalWeight":0.083333,"targetWithinChannel":0.333333}],"taoguba":[{"formalInfluence":0.056607,"ke"#,
        r#"y":"forum","mode":"sector","neutralisedWeight":0.193393,"targetFinalWeight":0.25,"targetWithinCh"#,
        r#"annel":1.0}],"ths":[{"formalInfluence":0.235849,"key":"pcb","mode":"sector","neutralisedWeight":"#,
        r#"0.014151,"targetFinalWeight":0.25,"targetWithinChannel":1.0}]}},"evidenceSignals":{"attention":4"#,
        r#"8.4,"fomo":55.0,"heat":53.6,"intensity":57.5,"newcomer":55.0,"optimism":57.5,"panic":11.6},"metr"#,
        r#"ics":{"channelCoverage":1.0,"effectiveSample":341.03,"observedChannelCount":4,"rawSampleCount":8"#,
        r#"68},"modelVersion":"channel_equal_four_seats_v1","scores":{"baoma":58,"composite":58,"novice":58"#,
        r#","retail":59},"signals":{"attention":50.8,"fomo":58.1,"heat":56.2,"intensity":59.4,"newcomer":58"#,
        r#".1,"optimism":59.4,"panic":10.3}}"#
    );
    const GOLDEN_COMPANY_RICH: &str = concat!(
        r#"{"available":true,"breadth":66.7,"diagnostics":{"companyWeights":[{"availableDayWeight":1.0,"eff"#,
        r#"ectiveWeight":0.333333,"key":"company-a","neutralisedWeight":0.0,"reliabilityWeight":0.301847,"t"#,
        r#"argetWeight":0.333333},{"availableDayWeight":1.0,"effectiveWeight":0.333333,"key":"company-b","n"#,
        r#"eutralisedWeight":0.0,"reliabilityWeight":0.075476,"targetWeight":0.333333},{"availableDayWeight"#,
        r#"":0.2,"effectiveWeight":0.066667,"key":"company-c","neutralisedWeight":0.266667,"reliabilityWeig"#,
        r#"ht":0.045833,"targetWeight":0.333333}],"concentration":{"capBreached":false,"companyInfluenceCap"#,
        r#"":0.4,"effectiveCompanyHHI":0.421487,"maxEvidenceShare":0.454545,"maxFinalCompanyWeight":0.33333"#,
        r#"3},"effectiveDayWeights":[{"companyCoverage":0.666667,"date":"2026-08-06","observedCompanyCount""#,
        r#":2,"signalPointCoverage":{"attention":0.666667,"fomo":0.666667,"intensity":0.666667,"newcomer":0"#,
        r#".666667,"optimism":0.666667,"panic":0.666667},"signalReliability":{"attention":0.330645,"fomo":0"#,
        r#".353249,"intensity":0.353249,"newcomer":0.353249,"optimism":0.353249,"panic":0.353249},"status":"#,
        r#""observed","unobservedCompanyCount":0,"verifiedZeroCompanyCount":1,"volume":10.666667,"volumeCom"#,
        r#"panyCoverage":1.0,"weight":0.5},{"companyCoverage":0.666667,"date":"2026-08-05","observedCompany"#,
        r#"Count":2,"signalPointCoverage":{"attention":0.666667,"fomo":0.666667,"intensity":0.666667,"newco"#,
        r#"mer":0.666667,"optimism":0.666667,"panic":0.666667},"signalReliability":{"attention":0.332379,"f"#,
        r#"omo":0.382519,"intensity":0.382519,"newcomer":0.382519,"optimism":0.382519,"panic":0.382519},"st"#,
        r#"atus":"observed","unobservedCompanyCount":1,"verifiedZeroCompanyCount":0,"volume":11.75,"volumeC"#,
        r#"ompanyCoverage":0.666667,"weight":0.3},{"companyCoverage":1.0,"date":"2026-08-04","observedCompa"#,
        r#"nyCount":3,"signalPointCoverage":{"attention":1.0,"fomo":1.0,"intensity":1.0,"newcomer":1.0,"opt"#,
        r#"imism":1.0,"panic":1.0},"signalReliability":{"attention":0.587725,"fomo":0.658882,"intensity":0."#,
        r#"658882,"newcomer":0.658882,"optimism":0.658882,"panic":0.658882},"status":"observed","unobserved"#,
        r#"CompanyCount":0,"verifiedZeroCompanyCount":0,"volume":8.0,"volumeCompanyCoverage":1.0,"weight":0"#,
        r#".2}],"effectiveSample":30.659,"expectedCompanyCount":3,"flags":["conditional_company_concentrati"#,
        r#"on_high","low_reliability","ths_emotion_capped","ths_excluded_from_volume_attention","verified_z"#,
        r#"ero_day"],"method":"platform_to_company_to_sector_per_day_then_fixed_day_weights","platformWeigh"#,
        r#"ts":{"company-a":{"2026-08-04":[{"attentionWeight":0.0,"emotionWeight":0.0,"platform":"eastmoney"#,
        r#"","sampleCount":0,"status":"verified_zero","volumeEligible":true},{"attentionWeight":1.0,"emotio"#,
        r#"nWeight":0.85,"platform":"sina","sampleCount":25,"status":"observed","volumeEligible":true},{"at"#,
        r#"tentionWeight":0.0,"emotionWeight":0.15,"platform":"ths","sampleCount":500,"status":"observed",""#,
        r#"volumeEligible":false}],"2026-08-05":[{"attentionWeight":0.382716,"emotionWeight":0.325309,"plat"#,
        r#"form":"eastmoney","sampleCount":12,"status":"observed","volumeEligible":true},{"attentionWeight""#,
        r#":0.617284,"emotionWeight":0.524691,"platform":"sina","sampleCount":50,"status":"observed","volum"#,
        r#"eEligible":true},{"attentionWeight":0.0,"emotionWeight":0.15,"platform":"ths","sampleCount":500,"#,
        r#""status":"observed","volumeEligible":false}],"2026-08-06":[{"attentionWeight":0.427481,"emotionW"#,
        r#"eight":0.363359,"platform":"eastmoney","sampleCount":24,"status":"observed","volumeEligible":tru"#,
        r#"e},{"attentionWeight":0.572519,"emotionWeight":0.486641,"platform":"sina","sampleCount":100,"sta"#,
        r#"tus":"observed","volumeEligible":true},{"attentionWeight":0.0,"emotionWeight":0.15,"platform":"t"#,
        r#"hs","sampleCount":500,"status":"observed","volumeEligible":false}]},"company-b":{"2026-08-04":[{"#,
        r#""attentionWeight":1.0,"emotionWeight":1.0,"platform":"eastmoney","sampleCount":8,"status":"obser"#,
        r#"ved","volumeEligible":true}],"2026-08-05":[{"attentionWeight":1.0,"emotionWeight":1.0,"platform""#,
        r#":"eastmoney","sampleCount":4,"status":"observed","volumeEligible":true}],"2026-08-06":[{"attenti"#,
        r#"onWeight":1.0,"emotionWeight":1.0,"platform":"eastmoney","sampleCount":2,"status":"observed","vo"#,
        r#"lumeEligible":true}]},"company-c":{"2026-08-04":[{"attentionWeight":0.6,"emotionWeight":0.6,"pla"#,
        r#"tform":"sina","sampleCount":36,"status":"observed","volumeEligible":true},{"attentionWeight":0.4"#,
        r#","emotionWeight":0.4,"platform":"taoguba","sampleCount":12,"status":"observed","volumeEligible":"#,
        r#"true}],"2026-08-05":[{"attentionWeight":0.0,"emotionWeight":0.0,"platform":"sina","sampleCount":"#,
        r#"0,"status":"unobserved","volumeEligible":false},{"attentionWeight":0.0,"emotionWeight":0.0,"plat"#,
        r#"form":"taoguba","sampleCount":0,"status":"unobserved","volumeEligible":false}],"2026-08-06":[{"a"#,
        r#"ttentionWeight":0.0,"emotionWeight":0.0,"platform":"sina","sampleCount":0,"status":"verified_zer"#,
        r#"o","volumeEligible":true},{"attentionWeight":0.0,"emotionWeight":0.0,"platform":"taoguba","sampl"#,
        r#"eCount":0,"status":"verified_zero","volumeEligible":true}]}},"providedCompanyCount":3,"reliabili"#,
        r#"ty":0.416394,"reliabilityPercent":41.6,"signalReliability":{"attention":0.382581,"fomo":0.423156"#,
        r#","intensity":0.423156,"newcomer":0.423156,"optimism":0.423156,"panic":0.423156},"statusSemantics"#,
        r#"":{"unobserved":"collector cannot determine whether qualifying posts existed","verified_zero":"c"#,
        r#"ollector verified a complete stream with zero qualifying posts"}},"evidenceSignals":{"attention""#,
        r#":48.8,"fomo":50.8,"heat":50.2,"intensity":50.8,"newcomer":50.8,"optimism":50.8,"panic":8.8},"met"#,
        r#"rics":{"coverageAdjustedVolume":10.314815,"effectiveSample":30.659,"volumeCoverage":0.9,"weighte"#,
        r#"dVolumeLowerBound":9.283335},"modelVersion":"company_first_fairness_v1","scores":{"baoma":51,"co"#,
        r#"mposite":51,"novice":51,"retail":52},"signals":{"attention":49.1,"fomo":50.6,"heat":50.2,"intens"#,
        r#"ity":50.6,"newcomer":50.6,"optimism":50.6,"panic":6.2}}"#
    );
    const GOLDEN_ADAPTER: &str = concat!(
        r#"[{"key":"a","platforms":[{"days":{"2026-08-04":{"sampleCount":0,"status":"verified_zero","volume"#,
        r#"":0.0},"2026-08-05":{"sampleCount":0,"signals":{},"status":"verified_zero","volume":0.0},"2026-0"#,
        r#"8-06":{"sampleCount":24,"signals":{"attention":63.0,"fomo":70.0,"intensity":70.0,"newcomer":70.0"#,
        r#","optimism":70.0,"panic":20.0},"status":"observed","volume":18.0}},"key":"eastmoney"},{"days":{""#,
        r#"2026-08-04":{"sampleCount":0,"status":"unobserved"},"2026-08-05":{"sampleCount":0,"status":"unob"#,
        r#"served"},"2026-08-06":{"sampleCount":30,"signals":{"attention":69.5,"fomo":72.8,"intensity":69.0"#,
        r#","newcomer":71.3,"optimism":68.0,"panic":39.3},"status":"observed","volume":25.5}},"key":"sina"}"#,
        r#"]},{"key":"b","platforms":[{"days":{"2026-08-04":{"sampleCount":0,"status":"unobserved"},"2026-0"#,
        r#"8-05":{"sampleCount":0,"status":"unobserved"},"2026-08-06":{"sampleCount":80,"signals":{"fomo":3"#,
        r#"7.9,"intensity":50.0,"newcomer":50.0,"optimism":45.5,"panic":15.4},"status":"observed","volume":"#,
        r#"null}},"key":"ths"}]},{"key":"c","platforms":[{"days":{"2026-08-04":{"sampleCount":0,"status":"u"#,
        r#"nobserved"},"2026-08-05":{"sampleCount":0,"status":"unobserved"},"2026-08-06":{"sampleCount":0,""#,
        r#"signals":{"attention":44.0,"optimism":66.0},"status":"observed","volume":7.0}},"key":"taoguba"}]"#,
        r#"}]"#
    );

    #[test]
    fn channel_fairness_rich_golden() {
        // Four channels, company+sector modes, THS attention off,
        // dailyRaw metrics, duplicate unit rows, missing units,
        // verified-zero, unexpected unit and unknown channel rows.
        let specs = json!({
            "eastmoney": {"mode": "company",
                          "expectedUnits": ["a", "b", "c"]},
            "sina": {"mode": "company",
                     "expectedUnits": ["a", "b", "c"]},
            "ths": {"mode": "sector", "expectedUnits": ["pcb"],
                    "allowAttention": false},
            "taoguba": {"mode": "sector", "expectedUnits": ["forum"]},
        });
        let rows = json!([
            {"channel": "eastmoney", "unitKey": "a",
             "dailySignals": daily([obs(80.0, 24), obs(70.0, 12), vz()])},
            {"channel": "eastmoney", "unitKey": "b", "analysis": {
                "dailyRaw": [
                    {"date": DAYS[0], "available": true,
                     "sampleCount": 30,
                     "metrics": {"net": 0.4, "fomo": 0.13,
                                 "panic": 0.06, "newcomer": 0.055,
                                 "intense": 0.34}},
                    {"date": DAYS[1], "available": true,
                     "sampleCount": 10,
                     "metrics": {"net": -0.2, "fomo": 0.02,
                                 "panic": 0.0, "newcomer": 0.01,
                                 "intense": 0.1}},
                ]}},
            {"channel": "eastmoney", "unitKey": "b",
             "dailySignals": daily([obs(60.0, 6), unobs(), obs(40.0, 3)])},
            {"channel": "sina", "unitKey": "a",
             "dailySignals": daily([obs(60.0, 100), obs(55.0, 50),
                                    obs(50.0, 25)])},
            {"channel": "sina", "unitKey": "b",
             "dailySignals": daily([unobs(), unobs(), unobs()])},
            {"channel": "sina", "unitKey": "c",
             "verifiedZeroDays": DAYS},
            {"channel": "ths", "unitKey": "pcb",
             "dailySignals": daily([obs_att(90.0, 200, 100.0),
                                    obs_att(85.0, 200, 100.0),
                                    obs_att(80.0, 200, 100.0)])},
            {"channel": "taoguba", "unitKey": "forum",
             "dailySignals": daily([obs(30.0, 2), obs(35.0, 4),
                                    obs(40.0, 8)])},
            {"channel": "eastmoney", "unitKey": "zzz",
             "dailySignals": daily([obs(100.0, 999), obs(100.0, 999),
                                    obs(100.0, 999)])},
            {"channel": "weibo", "unitKey": "x",
             "dailySignals": daily([obs(100.0, 999), obs(100.0, 999),
                                    obs(100.0, 999)])},
        ]);
        let result =
            aggregate_channel_fairness(&rows, &days(), &specs, &DEFAULT_DAY_WEIGHTS).unwrap();
        assert_eq!(result, golden(GOLDEN_CHANNEL_RICH));
    }

    #[test]
    fn channel_four_equal_seats_and_missing_neutral() {
        let specs = json!({
            "eastmoney": {"mode": "company",
                          "expectedUnits": ["eastmoney-unit"]},
            "sina": {"mode": "company",
                     "expectedUnits": ["sina-unit"]},
            "ths": {"mode": "company", "expectedUnits": ["ths-unit"]},
            "taoguba": {"mode": "company",
                        "expectedUnits": ["taoguba-unit"]},
        });
        let huge = 1_000_000_000_000i64;
        let mk = |channel: &str, v: f64| {
            json!({
                "channel": channel, "unitKey": format!("{channel}-unit"),
                "dailySignals": daily([obs(v, huge), obs(v, huge),
                                       obs(v, huge)]),
            })
        };
        let rows = json!([
            mk("eastmoney", 80.0),
            mk("sina", 60.0),
            mk("ths", 40.0),
            mk("taoguba", 20.0),
        ]);
        let result =
            aggregate_channel_fairness(&rows, &days(), &specs, &DEFAULT_DAY_WEIGHTS).unwrap();
        assert_eq!(result["signals"], serde_json::from_str::<Value>(r#"{"attention":50.0,"fomo":50.0,"heat":50.0,"intensity":50.0,"newcomer":50.0,"optimism":50.0,"panic":10.0}"#).unwrap());
        assert_eq!(result["evidenceSignals"], serde_json::from_str::<Value>(r#"{"attention":50.0,"fomo":50.0,"heat":50.0,"intensity":50.0,"newcomer":50.0,"optimism":50.0,"panic":10.0}"#).unwrap());
        assert_eq!(
            result["scores"],
            serde_json::from_str::<Value>(r#"{"baoma":50,"composite":50,"novice":50,"retail":50}"#)
                .unwrap()
        );
        assert_eq!(result["breadth"], json!(50.0));
        assert_eq!(result["metrics"], serde_json::from_str::<Value>(r#"{"channelCoverage":1.0,"effectiveSample":11999999999856.002,"observedChannelCount":4,"rawSampleCount":12000000000000}"#).unwrap());
        assert_eq!(result["diagnostics"]["channelWeights"],
                   serde_json::from_str::<Value>(r#"[{"available":true,"channel":"eastmoney","formalInfluence":0.25,"key":"eastmoney","neutralisedWeight":0.0,"reliability":1.0,"reliabilityPercent":100.0,"targetWeight":0.25},{"available":true,"channel":"sina","formalInfluence":0.25,"key":"sina","neutralisedWeight":0.0,"reliability":1.0,"reliabilityPercent":100.0,"targetWeight":0.25},{"available":true,"channel":"ths","formalInfluence":0.25,"key":"ths","neutralisedWeight":0.0,"reliability":1.0,"reliabilityPercent":100.0,"targetWeight":0.25},{"available":true,"channel":"taoguba","formalInfluence":0.25,"key":"taoguba","neutralisedWeight":0.0,"reliability":1.0,"reliabilityPercent":100.0,"targetWeight":0.25}]"#).unwrap());
        assert_eq!(result["diagnostics"]["concentration"],
                   serde_json::from_str::<Value>(r#"{"capBreached":false,"channelInfluenceCap":0.25,"maxFormalChannelInfluence":0.25,"maxTargetChannelWeight":0.25,"targetChannelHHI":0.25}"#).unwrap());
        assert_eq!(
            result["diagnostics"]["flags"],
            serde_json::from_str::<Value>(r#"[]"#).unwrap()
        );
        // One channel present: its 25% seat moves optimism
        // 50 -> 57.5, the other three seats stay neutral.
        let rows = json!([mk("eastmoney", 80.0)]);
        let result =
            aggregate_channel_fairness(&rows, &days(), &specs, &DEFAULT_DAY_WEIGHTS).unwrap();
        assert_eq!(result["signals"], serde_json::from_str::<Value>(r#"{"attention":57.5,"fomo":57.5,"heat":57.5,"intensity":57.5,"newcomer":57.5,"optimism":57.5,"panic":7.5}"#).unwrap());
        assert_eq!(
            result["scores"],
            serde_json::from_str::<Value>(r#"{"baoma":58,"composite":58,"novice":58,"retail":58}"#)
                .unwrap()
        );
        assert_eq!(result["breadth"], json!(62.5));
        assert_eq!(result["diagnostics"]["channelWeights"],
                   serde_json::from_str::<Value>(r#"[{"available":true,"channel":"eastmoney","formalInfluence":0.25,"key":"eastmoney","neutralisedWeight":0.0,"reliability":1.0,"reliabilityPercent":100.0,"targetWeight":0.25},{"available":false,"channel":"sina","formalInfluence":0.0,"key":"sina","neutralisedWeight":0.25,"reliability":0.0,"reliabilityPercent":0.0,"targetWeight":0.25},{"available":false,"channel":"ths","formalInfluence":0.0,"key":"ths","neutralisedWeight":0.25,"reliability":0.0,"reliabilityPercent":0.0,"targetWeight":0.25},{"available":false,"channel":"taoguba","formalInfluence":0.0,"key":"taoguba","neutralisedWeight":0.25,"reliability":0.0,"reliabilityPercent":0.0,"targetWeight":0.25}]"#).unwrap());
        assert_eq!(result["diagnostics"]["flags"],
                   serde_json::from_str::<Value>(r#"["low_reliability","missing_channels_neutralised","sina_missing","sina_missing_units","taoguba_missing","taoguba_missing_units","ths_missing","ths_missing_units"]"#).unwrap());
    }

    fn plat(key: &str, rows: [Value; 3], vols: [Option<f64>; 3]) -> Value {
        let mut rows = rows;
        for (row, vol) in rows.iter_mut().zip(vols) {
            if let Some(vol) = vol {
                row["volume"] = json!(vol);
            }
        }
        json!({"key": key, "days": daily(rows)})
    }

    fn rich_companies() -> Value {
        json!([
            {"key": "company-a", "platforms": [
                plat("eastmoney", [obs(80.0, 24), obs(70.0, 12), vz()],
                     [Some(18.0), Some(9.0), None]),
                plat("sina", [obs(60.0, 100), obs(55.0, 50),
                              obs(50.0, 25)],
                     [Some(40.0), Some(30.0), Some(20.0)]),
                plat("ths", [obs_att(95.0, 500, 100.0),
                             obs_att(90.0, 500, 100.0),
                             obs_att(85.0, 500, 100.0)],
                     [Some(999.0), Some(999.0), Some(999.0)]),
            ]},
            {"key": "company-b", "platforms": [
                plat("eastmoney", [obs(30.0, 2), obs(35.0, 4),
                                   obs(40.0, 8)],
                     [Some(3.0), Some(4.0), Some(5.0)]),
            ]},
            {"key": "company-c", "platforms": [
                plat("sina", [vz(), unobs(), obs(65.0, 36)],
                     [None, None, Some(12.0)]),
                plat("taoguba", [vz(), unobs(), obs(45.0, 12)],
                     [None, None, Some(6.0)]),
            ]},
        ])
    }

    #[test]
    fn company_first_rich_golden() {
        // THS capped at 15% emotion and excluded from
        // attention/volume, tiny-sample platform, verified-zero and
        // unobserved days, company-equal seats.
        let result =
            aggregate_sector_company_first(&rich_companies(), &days(), &SectorOptions::default())
                .unwrap();
        assert_eq!(result, golden(GOLDEN_COMPANY_RICH));
    }

    #[test]
    fn company_first_missing_and_ths_only() {
        let companies = rich_companies();
        let two = json!([companies[0].clone(), companies[1].clone()]);
        let result =
            aggregate_sector_company_first(&two, &days(), &SectorOptions::default()).unwrap();
        assert_eq!(result["signals"], serde_json::from_str::<Value>(r#"{"attention":48.7,"fomo":50.1,"heat":49.7,"intensity":50.1,"newcomer":50.1,"optimism":50.1,"panic":5.6}"#).unwrap());
        assert_eq!(result["evidenceSignals"], serde_json::from_str::<Value>(r#"{"attention":48.0,"fomo":50.2,"heat":49.5,"intensity":50.2,"newcomer":50.2,"optimism":50.2,"panic":8.4}"#).unwrap());
        assert_eq!(
            result["scores"],
            serde_json::from_str::<Value>(r#"{"baoma":50,"composite":50,"novice":50,"retail":50}"#)
                .unwrap()
        );
        assert_eq!(result["breadth"], json!(50.0));
        assert_eq!(result["metrics"], serde_json::from_str::<Value>(r#"{"coverageAdjustedVolume":13.025,"effectiveSample":25.489,"volumeCoverage":0.666667,"weightedVolumeLowerBound":8.683338}"#).unwrap());
        assert_eq!(result["diagnostics"]["companyWeights"],
                   serde_json::from_str::<Value>(r#"[{"availableDayWeight":1.0,"effectiveWeight":0.333333,"key":"company-a","neutralisedWeight":0.0,"reliabilityWeight":0.301847,"targetWeight":0.333333},{"availableDayWeight":1.0,"effectiveWeight":0.333333,"key":"company-b","neutralisedWeight":0.0,"reliabilityWeight":0.075476,"targetWeight":0.333333},{"availableDayWeight":0.0,"effectiveWeight":0.0,"key":"__missing__","neutralisedWeight":0.333333,"reliabilityWeight":0.0,"slotCount":1,"targetWeight":0.333333}]"#).unwrap());
        assert_eq!(result["diagnostics"]["concentration"],
                   serde_json::from_str::<Value>(r#"{"capBreached":false,"companyInfluenceCap":0.4,"effectiveCompanyHHI":0.5,"maxEvidenceShare":0.5,"maxFinalCompanyWeight":0.333333}"#).unwrap());
        assert_eq!(result["diagnostics"]["flags"],
                   serde_json::from_str::<Value>(r#"["conditional_company_concentration_high","low_reliability","missing_companies","ths_emotion_capped","ths_excluded_from_volume_attention"]"#).unwrap());

        // THS-only company: emotion point mass is the 15% cap, so a
        // 100 signal in one of three seats moves optimism to 52.5.
        let companies = json!([{"key": "only", "platforms": [
            plat("ths",
                 [obs_att(100.0, 1000, 100.0),
                  obs_att(100.0, 1000, 100.0),
                  obs_att(100.0, 1000, 100.0)],
                 [Some(50.0), Some(50.0), Some(50.0)]),
        ]}]);
        let result =
            aggregate_sector_company_first(&companies, &days(), &SectorOptions::default()).unwrap();
        assert_eq!(result["signals"], serde_json::from_str::<Value>(r#"{"attention":50.0,"fomo":52.5,"heat":51.8,"intensity":52.5,"newcomer":52.5,"optimism":52.5,"panic":2.5}"#).unwrap());
        assert_eq!(
            result["scores"],
            serde_json::from_str::<Value>(r#"{"baoma":53,"composite":53,"novice":53,"retail":53}"#)
                .unwrap()
        );
        assert_eq!(result["metrics"], serde_json::from_str::<Value>(r#"{"coverageAdjustedVolume":null,"effectiveSample":2631.579,"volumeCoverage":0.0,"weightedVolumeLowerBound":0.0}"#).unwrap());
        assert_eq!(result["diagnostics"]["companyWeights"],
                   serde_json::from_str::<Value>(r#"[{"availableDayWeight":1.0,"effectiveWeight":0.05,"key":"only","neutralisedWeight":0.283333,"reliabilityWeight":0.049407,"targetWeight":0.333333},{"availableDayWeight":0.0,"effectiveWeight":0.0,"key":"__missing__","neutralisedWeight":0.666667,"reliabilityWeight":0.0,"slotCount":2,"targetWeight":0.666667}]"#).unwrap());
        assert_eq!(result["diagnostics"]["flags"],
                   serde_json::from_str::<Value>(r#"["conditional_company_concentration_high","low_reliability","missing_companies","ths_emotion_capped","ths_excluded_from_volume_attention"]"#).unwrap());
    }

    fn adapter_rows() -> Value {
        json!([
            {"companyKey": "a", "platform": "EastMoney",
             "dailySignals": {
                 DAYS[0]: {"status": "observed", "sampleCount": 24,
                           "signals": sig_att(70.0, 63.0),
                           "volume": 18},
                 DAYS[1]: {"status": "verified-zero"},
             },
             "verifiedZeroDays": [DAYS[2]]},
            {"companyKey": "a", "platform": "sina", "analysis": {
                "dailyRaw": [
                    {"date": DAYS[0], "available": true,
                     "sampleCount": 30,
                     "metrics": {"net": 0.4, "fomo": 0.13,
                                 "panic": 0.06, "newcomer": 0.055,
                                 "intense": 0.34}},
                    {"date": DAYS[1], "available": false,
                     "sampleCount": 5, "metrics": {"net": 0.9}},
                ],
                "activity": {"dailyPostCounts": [
                    {"date": DAYS[0], "equivalentPosts": 25.5,
                     "postCount": 30}]},
            }},
            {"companyKey": "b", "platform": "ths", "analysis": {
                "dailyRaw": [
                    {"date": DAYS[0], "available": true,
                     "sampleCount": 80,
                     "metrics": {"net": -0.1, "fomo": 0.03,
                                 "panic": 0.02, "newcomer": 0.02,
                                 "intense": 0.18}},
                ]}},
            {"companyKey": "c", "platform": "taoguba",
             "dailySignals": {
                 DAYS[0]: {"signals": {"optimism": 66,
                                       "attention": 44},
                           "postCount": 7},
             }},
        ])
    }

    #[test]
    fn companies_from_source_analyses_golden() {
        // Calibrated dailySignals, dailyRaw+activity conversion,
        // verifiedZeroDays, absent days staying unobserved, and
        // status inference from bare signals.
        let result = companies_from_source_analyses(&adapter_rows(), &days()).unwrap();
        assert_eq!(result, golden(GOLDEN_ADAPTER));
    }

    #[test]
    fn aggregate_source_analyses_company_first_golden() {
        let result = aggregate_source_analyses_company_first(
            &adapter_rows(),
            &days(),
            &SectorOptions::default(),
        )
        .unwrap();
        assert_eq!(result["available"], json!(true));
        assert_eq!(result["modelVersion"], json!("company_first_fairness_v1"));
        assert_eq!(result["signals"], serde_json::from_str::<Value>(r#"{"attention":51.7,"fomo":53.3,"heat":52.8,"intensity":53.2,"newcomer":53.4,"optimism":55.7,"panic":5.4}"#).unwrap());
        assert_eq!(result["evidenceSignals"], serde_json::from_str::<Value>(r#"{"attention":52.6,"fomo":52.3,"heat":53.5,"intensity":54.9,"newcomer":55.2,"optimism":55.1,"panic":11.3}"#).unwrap());
        assert_eq!(
            result["scores"],
            serde_json::from_str::<Value>(r#"{"baoma":53,"composite":52,"novice":52,"retail":52}"#)
                .unwrap()
        );
        assert_eq!(result["breadth"], json!(33.3));
        assert_eq!(result["metrics"], serde_json::from_str::<Value>(r#"{"coverageAdjustedVolume":9.583338,"effectiveSample":4.537,"volumeCoverage":0.5,"weightedVolumeLowerBound":4.791669}"#).unwrap());
        assert_eq!(result["diagnostics"]["companyWeights"],
                   serde_json::from_str::<Value>(r#"[{"availableDayWeight":0.5,"effectiveWeight":0.166667,"key":"a","neutralisedWeight":0.166667,"reliabilityWeight":0.11552,"targetWeight":0.333333},{"availableDayWeight":0.5,"effectiveWeight":0.025,"key":"b","neutralisedWeight":0.308333,"reliabilityWeight":0.021739,"targetWeight":0.333333},{"availableDayWeight":0.5,"effectiveWeight":0.166667,"key":"c","neutralisedWeight":0.166667,"reliabilityWeight":0.012821,"targetWeight":0.333333}]"#).unwrap());
        assert_eq!(result["diagnostics"]["reliability"], json!(0.13791));
        assert_eq!(result["diagnostics"]["flags"],
                   serde_json::from_str::<Value>(r#"["conditional_company_concentration_high","low_effective_sample","low_reliability","ths_emotion_capped","ths_excluded_from_volume_attention","unobserved_day"]"#).unwrap());
    }

    #[test]
    fn score_personas_golden() {
        assert_eq!(
            score_personas(
                &json!({"optimism": 60, "fomo": 70,
                "newcomer": 40, "intensity": 55, "attention": 65}),
                50.0
            ),
            serde_json::from_str::<Value>(r#"{"baoma":59,"composite":58,"novice":56,"retail":60}"#)
                .unwrap()
        );
        assert_eq!(
            score_personas(&json!({}), 50.0),
            serde_json::from_str::<Value>(r#"{"baoma":50,"composite":50,"novice":50,"retail":50}"#)
                .unwrap()
        );
        assert_eq!(
            score_personas(
                &json!({"optimism": 150, "fomo": -20,
                "newcomer": 50, "intensity": 50, "attention": 50}),
                100.0
            ),
            serde_json::from_str::<Value>(r#"{"baoma":60,"composite":62,"novice":54,"retail":71}"#)
                .unwrap()
        );
        // Bankers rounding: 52.5 rounds to 52, as in Python.
        assert_eq!(
            score_personas(
                &json!({"optimism": 52.5, "fomo": 52.5,
                "newcomer": 52.5, "intensity": 52.5,
                "attention": 52.5}),
                52.5
            ),
            serde_json::from_str::<Value>(r#"{"baoma":52,"composite":52,"novice":52,"retail":52}"#)
                .unwrap()
        );
    }

    #[test]
    fn validation_errors_match_python() {
        // Duplicate company keys.
        let companies = json!([{"key": "a", "platforms": []},
                               {"key": "a", "platforms": []}]);
        assert_eq!(
            aggregate_sector_company_first(&companies, &days(), &SectorOptions::default())
                .unwrap_err(),
            "company keys must be unique"
        );
        // Impossible influence cap for three expected companies.
        let options = SectorOptions {
            company_influence_cap: 0.30,
            ..SectorOptions::default()
        };
        assert!(
            aggregate_sector_company_first(&json!([]), &days(), &options)
                .unwrap_err()
                .contains("impossible")
        );
        // Invalid observation status.
        let companies = json!([{"key": "a", "platforms": [
            {"key": "sina", "days": {
                DAYS[0]: {"status": "bogus"}}}]}]);
        assert_eq!(
            aggregate_sector_company_first(&companies, &days(), &SectorOptions::default())
                .unwrap_err(),
            "invalid observation status: 'bogus'"
        );
        // Channel model needs exactly three days and all four specs.
        let specs = json!({"eastmoney": {"mode": "company",
            "expectedUnits": ["a"]}});
        assert_eq!(
            aggregate_channel_fairness(&json!([]), &json!([DAYS[0], DAYS[1]]), &specs, &[0.5, 0.5])
                .unwrap_err(),
            "exactly three unique trading days are required"
        );
        assert_eq!(
            aggregate_channel_fairness(&json!([]), &days(), &specs, &DEFAULT_DAY_WEIGHTS)
                .unwrap_err(),
            "missing channel specs: sina, ths, taoguba"
        );
        // Adapter rows need companyKey and platform.
        assert_eq!(
            companies_from_source_analyses(&json!([{"platform": "sina"}]), &days()).unwrap_err(),
            "every source row needs companyKey"
        );
        assert_eq!(
            companies_from_source_analyses(&json!([{"companyKey": "a"}]), &days()).unwrap_err(),
            "every source row needs platform"
        );
        // Day normalisation accepts basic and week-date forms.
        assert_eq!(normalise_day(&json!("20260806")).unwrap(), "2026-08-06");
        assert_eq!(normalise_day(&json!("2026-W32-4")).unwrap(), "2026-08-06");
        assert!(normalise_day(&json!("2026-02-30")).is_err());
    }
}
