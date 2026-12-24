//! Barometer four-channel collectors (block C): full port of
//! barometer/fetchers.py + barometer/sector_catalog.py, with the
//! common.py helpers they use (clean_text/valid_text/parse_time/
//! make_post/author_daily_admit/collection_metadata/scoring days)
//! and the lexicon.py constants they reference, inlined so this
//! module is self-contained apart from crate::upstream (HTTP),
//! crate::timeutil (civil dates) and crate::auth::sha256.
//! Trading-day rules mirror barometer/trading_calendar.py
//! (official SSE holidays 2025/2026, weekday fallback otherwise).
//!
//! Python dict -> serde_json::Value throughout. Differences forced
//! by the Value boundary, all deliberate:
//! - post["published"] is epoch seconds (number) instead of a
//!   datetime object; publishTime keeps the exact Python
//!   isoformat() string ("2026-12-11T15:00:00+08:00").
//! - Module globals (common.NOW, SINA_BIDS, THS_CONFIG,
//!   THS_API_BASE) become explicit parameters: `now` is epoch
//!   seconds, the rest live in BaroFetchState (loaded/written back
//!   by the store layer, as in Python).
//! - RuntimeError/ValueError/KeyError -> Err(String) with the same
//!   message text.
//! - serde_json::Map has no preserve_order here, so object key
//!   order in returned Values is sorted, not Python insertion
//!   order (per-sector key lists keep their order).
//! - HTTP goes through upstream::UpstreamClient::get, which owns
//!   registry budget/breaker accounting and classify() routing
//!   (baro_eastmoney/baro_sina/baro_ths/baro_taoguba are already
//!   registered there). Its fixed UA is Chrome/120 where Python
//!   sent Chrome/131, and body decoding is UTF-8 lossy where
//!   Python honoured the response charset; both are upstream-layer
//!   properties, not collector logic.
//!
//! Wired into main.rs; barometer::run_once drives collection
//! behind the BG/UPSTREAM/WRITE shadow gates.

use crate::timeutil::{civil_from_days, cn, days_from_civil, Date};
use crate::upstream::UpstreamClient;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

// ---- lexicon.py constants used by the collectors ----
pub const AUTHOR_DAILY_LIMIT: i64 = 3;
pub const COLLECTOR_PAGE_LIMIT: i64 = 3;
pub const EASTMONEY_PAGE_SIZE: i64 = 100;
pub const SINA_PAGE_SIZE: i64 = 50;
pub const TAOGUBA_PAGE_SIZE: i64 = 20;
pub const THS_CURSOR_PAGE_LIMIT: i64 = 1;
const TRADING_WINDOW_SIZE: usize = 3;

pub fn platform_name(platform: &str) -> &str {
    match platform {
        "eastmoney" => "东方财富股吧",
        "sina" => "新浪股吧",
        "ths" => "同花顺板块社区",
        "taoguba" => "淘股吧",
        other => other,
    }
}

const MARKET_EASTMONEY_SOURCES: &[(&str, &str)] = &[
    ("zssh000001", "上证指数吧"),
    ("zssz399001", "深证成指吧"),
    ("zssz399006", "创业板指吧"),
];

const SPAM_WORDS: &[&str] = &[
    "加微信",
    "加薇",
    "进群",
    "加群",
    "电话",
    "领取资料",
    "老师带",
    "带你操作",
    "免费领取",
    "开户链接",
    "彩票",
    "广告合作",
    "私信领取",
    "扫码",
    "公众号",
    "扣666",
    "扣888",
    "扣999",
    "课程报名",
];
const MARKETING_WORDS: &[&str] = &[
    "点赞关注",
    "点赞",
    "关注我",
    "关注",
    "盘中操作",
    "今日上车",
    "带大家",
    "挑战翻倍",
    "粉丝",
    "直播",
    "花姐",
    "老师",
    "私信",
];
const MARKETING_CALLS: &[&str] = &[
    "点赞关注",
    "关注我",
    "盘中操作",
    "今日上车",
    "带大家",
    "私信",
    "评论区",
];
const AUTHOR_BLOCK_WORDS: &[&str] = &[
    "官方",
    "基金",
    "ETF",
    "证券",
    "投顾",
    "首席",
    "研究",
    "研报",
    "财经",
    "情报",
    "机构",
    "数据宝",
    "交易所",
    "智库",
    "媒体",
    "荐股",
    "带单",
    "财富号",
];
const LOW_INFORMATION: &[&str] = &[
    "转发",
    "签到",
    "打卡",
    "路过",
    "哈哈",
    "呵呵",
    "早上好",
    "早安",
    "晚安",
    "谢谢",
    "收到",
    "支持",
    "牛",
    "赞",
    "666",
    "888",
];

/// Python module globals SINA_BIDS / THS_CONFIG / THS_API_BASE.
/// sina_bids/ths_config are the exact dicts store.py persists.
#[derive(Clone, Debug)]
pub struct BaroFetchState {
    pub sina_bids: Map<String, Value>,
    pub ths_config: Map<String, Value>,
    pub ths_api_base: Option<String>,
    /// Python time.sleep pacing; tests disable it (they patch
    /// time.sleep in Python).
    pub sleep_enabled: bool,
}
impl Default for BaroFetchState {
    fn default() -> Self {
        BaroFetchState {
            sina_bids: Map::new(),
            ths_config: Map::new(),
            ths_api_base: None,
            sleep_enabled: true,
        }
    }
}
impl BaroFetchState {
    fn sleep(&self, secs: f64) {
        if self.sleep_enabled && secs > 0.0 {
            std::thread::sleep(std::time::Duration::from_secs_f64(secs));
        }
    }
}

// ---- Python value semantics helpers ----
/// Python truthiness.
fn py_truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(false),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}
/// Python str(value) for scalars (containers fall back to JSON).
fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".to_string(),
        Value::Bool(b) => if *b { "True" } else { "False" }.to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.to_string()
            } else if let Some(u) = n.as_u64() {
                u.to_string()
            } else {
                let f = n.as_f64().unwrap_or(0.0);
                if f == f.trunc() && f.abs() < 1e16 {
                    format!("{f:.1}")
                } else {
                    format!("{f}")
                }
            }
        }
        other => other.to_string(),
    }
}
/// str(value or ""): falsy -> "".
fn str_or_empty(v: Option<&Value>) -> String {
    if py_truthy(v) {
        py_str(v.unwrap())
    } else {
        String::new()
    }
}
/// spec["key"] with Python KeyError text on absence.
fn req_str(spec: &Value, key: &str) -> Result<String, String> {
    match spec.get(key) {
        Some(v) => Ok(py_str(v)),
        None => Err(format!("KeyError: '{key}'")),
    }
}
/// common.safe_int: int(float(str(raw))), default on failure.
pub fn safe_int(v: Option<&Value>, default: i64) -> i64 {
    let raw: Value = match v {
        None | Some(Value::Null) => json!(default),
        Some(Value::String(s)) if s.trim().is_empty() => json!(default),
        Some(other) => other.clone(),
    };
    // Python float("True") raises -> default; str of containers too.
    let text = match &raw {
        Value::Bool(_) | Value::Array(_) | Value::Object(_) => return default,
        other => py_str(other),
    };
    match text.trim().parse::<f64>() {
        Ok(f) if f.is_finite() => f as i64,
        _ => default,
    }
}

// ---- common.py text helpers ----
fn html_unescape(text: &str) -> String {
    // Python html.unescape (full HTML5 table); numeric refs plus
    // the named entities these community pages actually emit.
    const NAMED: &[(&str, &str)] = &[
        ("amp", "&"),
        ("lt", "<"),
        ("gt", ">"),
        ("quot", "\""),
        ("apos", "'"),
        ("nbsp", "\u{00a0}"),
        ("copy", "©"),
        ("reg", "®"),
        ("trade", "™"),
        ("hellip", "…"),
        ("mdash", "—"),
        ("ndash", "–"),
        ("lsquo", "‘"),
        ("rsquo", "’"),
        ("ldquo", "“"),
        ("rdquo", "”"),
        ("laquo", "«"),
        ("raquo", "»"),
        ("middot", "·"),
        ("bull", "•"),
        ("deg", "°"),
        ("plusmn", "±"),
        ("times", "×"),
        ("divide", "÷"),
        ("yen", "¥"),
        ("cent", "¢"),
        ("pound", "£"),
        ("euro", "€"),
        ("sect", "§"),
        ("para", "¶"),
        ("micro", "µ"),
        ("iexcl", "¡"),
        ("iquest", "¿"),
        ("szlig", "ß"),
        ("agrave", "à"),
        ("aacute", "á"),
        ("eacute", "é"),
        ("egrave", "è"),
        ("ccedil", "ç"),
        ("ntilde", "ñ"),
        ("ouml", "ö"),
        ("uuml", "ü"),
        ("auml", "ä"),
        ("alpha", "α"),
        ("beta", "β"),
        ("gamma", "γ"),
        ("delta", "δ"),
        ("pi", "π"),
        ("sigma", "σ"),
        ("omega", "ω"),
        ("infin", "∞"),
        ("ne", "≠"),
        ("le", "≤"),
        ("ge", "≥"),
        ("larr", "←"),
        ("rarr", "→"),
        ("uarr", "↑"),
        ("darr", "↓"),
        ("harr", "↔"),
        ("minus", "−"),
        ("lowast", "∗"),
        ("radic", "√"),
        ("prop", "∝"),
        ("part", "∂"),
        ("exist", "∃"),
        ("forall", "∀"),
        ("isin", "∈"),
        ("notin", "∉"),
        ("sum", "∑"),
        ("prod", "∏"),
        ("asymp", "≈"),
        ("equiv", "≡"),
        ("oplus", "⊕"),
        ("otimes", "⊗"),
        ("perp", "⊥"),
        ("sdot", "⋅"),
        ("lceil", "⌈"),
        ("rceil", "⌉"),
        ("lfloor", "⌊"),
        ("rfloor", "⌋"),
        ("lang", "〈"),
        ("rang", "〉"),
        ("loz", "◊"),
        ("spades", "♠"),
        ("clubs", "♣"),
        ("hearts", "♥"),
        ("diams", "♦"),
        ("ensp", "\u{2002}"),
        ("emsp", "\u{2003}"),
        ("thinsp", "\u{2009}"),
        ("zwnj", "\u{200c}"),
        ("zwj", "\u{200d}"),
        ("lrm", "\u{200e}"),
        ("rlm", "\u{200f}"),
        ("sbquo", "‚"),
        ("bdquo", "„"),
        ("dagger", "†"),
        ("Dagger", "‡"),
        ("permil", "‰"),
        ("prime", "′"),
        ("Prime", "″"),
        ("oline", "‾"),
        ("frasl", "⁄"),
        ("weierp", "℘"),
        ("image", "ℑ"),
        ("real", "ℜ"),
        ("alefsym", "ℵ"),
        ("crarr", "↵"),
        ("lArr", "⇐"),
        ("uArr", "⇑"),
        ("rArr", "⇒"),
        ("dArr", "⇓"),
        ("hArr", "⇔"),
        ("sub", "⊂"),
        ("sup", "⊃"),
        ("nsub", "⊄"),
        ("sube", "⊆"),
        ("supe", "⊇"),
        ("cap", "∩"),
        ("cup", "∪"),
        ("and", "∧"),
        ("or", "∨"),
        ("empty", "∅"),
        ("nabla", "∇"),
        ("ni", "∋"),
        ("lowbar", "_"),
        ("verbar", "|"),
        ("sol", "/"),
        ("bsol", "\\"),
        ("commat", "@"),
        ("num", "#"),
        ("dollar", "$"),
        ("percnt", "%"),
        ("ast", "*"),
        ("plus", "+"),
        ("comma", ","),
        ("period", "."),
        ("colon", ":"),
        ("semi", ";"),
        ("equals", "="),
        ("quest", "?"),
        ("excl", "!"),
        ("lpar", "("),
        ("rpar", ")"),
        ("lsqb", "["),
        ("rsqb", "]"),
        ("lcub", "{"),
        ("rcub", "}"),
        ("Hat", "^"),
        ("grave", "`"),
        ("tilde", "~"),
        ("check", "✓"),
        ("cross", "✗"),
        ("star", "★"),
        ("phone", "☎"),
        ("female", "♀"),
        ("male", "♂"),
    ];
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(pos) = rest.find('&') {
        out.push_str(&rest[..pos]);
        let tail = &rest[pos..];
        let semi = tail.find(';').filter(|i| *i <= 33);
        let mut consumed = 0usize;
        if let Some(semi) = semi {
            let body = &tail[1..semi];
            if let Some(num) = body.strip_prefix('#') {
                let cp = if let Some(hex) = num.strip_prefix(['x', 'X']) {
                    u32::from_str_radix(hex, 16).ok()
                } else {
                    num.parse::<u32>().ok()
                };
                if let Some(ch) = cp.and_then(char::from_u32) {
                    // Python maps NUL/control refs to U+FFFD-ish
                    // replacements; community text never carries
                    // them, keep the decoded char except NUL.
                    out.push(if ch == '\0' { '\u{fffd}' } else { ch });
                    consumed = semi + 1;
                }
            } else if let Some((_, rep)) = NAMED.iter().find(|(name, _)| *name == body) {
                out.push_str(rep);
                consumed = semi + 1;
            }
        }
        if consumed == 0 {
            out.push('&');
            rest = &tail[1..];
        } else {
            rest = &tail[consumed..];
        }
    }
    out.push_str(rest);
    out
}

/// Case-insensitive ASCII search returning byte index.
fn find_ci(haystack: &str, needle: &str, from: usize) -> Option<usize> {
    let h = haystack.as_bytes();
    let n = needle.as_bytes();
    if n.is_empty() || h.len() < from + n.len() {
        return None;
    }
    (from..=h.len() - n.len()).find(|&i| h[i..i + n.len()].eq_ignore_ascii_case(n))
}

/// common.clean_text.
pub fn clean_text(value: Option<&Value>, max_chars: usize) -> String {
    let raw = match value {
        Some(v) if py_truthy(Some(v)) => py_str(v),
        _ => String::new(),
    };
    clean_text_str(&raw, max_chars)
}
pub fn clean_text_str(raw: &str, max_chars: usize) -> String {
    let mut text = html_unescape(raw);
    // <hx_stock[^>]*>\s*stockName:([^,<]+).*?</hx_stock> -> " name "
    loop {
        let Some(start) = find_ci(&text, "<hx_stock", 0) else {
            break;
        };
        let Some(gt_rel) = text[start..].find('>') else {
            break;
        };
        let inner_start = start + gt_rel + 1;
        let after_ws =
            inner_start + text[inner_start..].len() - text[inner_start..].trim_start().len();
        if !text[after_ws..].starts_with("stockName:") {
            break;
        }
        let name_start = after_ws + "stockName:".len();
        let name_end = text[name_start..]
            .find([',', '<'])
            .map(|i| name_start + i)
            .unwrap_or(text.len());
        if name_end == name_start {
            break;
        }
        let name = text[name_start..name_end].to_string();
        let Some(close_rel) = find_ci(&text, "</hx_stock>", name_end) else {
            break;
        };
        let close_end = close_rel + "</hx_stock>".len();
        text = format!("{} {} {}", &text[..start], name, &text[close_end..]);
    }
    // <hx_at[^>]*>.*?</hx_at> -> " "
    loop {
        let Some(start) = find_ci(&text, "<hx_at", 0) else {
            break;
        };
        let Some(gt_rel) = text[start..].find('>') else {
            break;
        };
        let Some(close_rel) = find_ci(&text, "</hx_at>", start + gt_rel + 1) else {
            break;
        };
        let close_end = close_rel + "</hx_at>".len();
        text = format!("{} {}", &text[..start], &text[close_end..]);
    }
    // <[^>]+> -> " "
    let mut stripped = String::with_capacity(text.len());
    let mut rest = text.as_str();
    while let Some(pos) = rest.find('<') {
        stripped.push_str(&rest[..pos]);
        match rest[pos..].find('>') {
            Some(gt) if gt > 1 => {
                stripped.push(' ');
                rest = &rest[pos + gt + 1..];
            }
            _ => {
                stripped.push('<');
                rest = &rest[pos + 1..];
            }
        }
    }
    stripped.push_str(rest);
    let no_zw: String = stripped
        .chars()
        .filter(|c| *c != '\u{200b}' && *c != '\u{feff}')
        .collect();
    let collapsed = no_zw.split_whitespace().collect::<Vec<_>>().join(" ");
    let truncated: String = collapsed.chars().take(max_chars).collect();
    truncated.trim_end().to_string()
}
pub fn nested_content(value: Option<&Value>) -> String {
    match value {
        Some(Value::Object(_)) => clean_text(value.and_then(|v| v.get("content")), 260),
        other => clean_text(other, 260),
    }
}
pub fn normalize_text(text: &str) -> String {
    text.chars()
        .filter(|c| c.is_ascii_alphanumeric() || ('\u{4e00}'..='\u{9fff}').contains(c))
        .collect::<String>()
        .to_lowercase()
}
pub fn valid_text(text: &str) -> bool {
    let compact = normalize_text(text);
    if compact.chars().count() < 4 || LOW_INFORMATION.contains(&compact.as_str()) {
        return false;
    }
    if SPAM_WORDS.iter().any(|w| text.contains(w)) {
        return false;
    }
    let marketing_hits = MARKETING_WORDS.iter().filter(|w| text.contains(*w)).count();
    if compact.chars().count() >= 30
        && marketing_hits >= 2
        && MARKETING_CALLS.iter().any(|w| text.contains(w))
    {
        return false;
    }
    true
}

// ---- time: common.parse_time / isoformat in CN (+08:00) ----
fn valid_date(y: i64, m: u32, d: u32) -> bool {
    (1..=12).contains(&m) && d >= 1 && civil_from_days(days_from_civil(y, m, d)) == Date { y, m, d }
}
fn epoch_cn(y: i64, m: u32, d: u32, hh: u32, mm: u32, ss: f64) -> f64 {
    (days_from_civil(y, m, d) * 86400 + hh as i64 * 3600 + mm as i64 * 60 - 8 * 3600) as f64 + ss
}
/// Python datetime.isoformat() for a CN-aware datetime.
pub fn iso_cn(epoch: f64) -> String {
    let whole = epoch.floor() as i64;
    let micros = ((epoch - whole as f64) * 1e6).round() as i64;
    let (whole, micros) = if micros >= 1_000_000 {
        (whole + 1, micros - 1_000_000)
    } else {
        (whole, micros)
    };
    let dt = cn(whole);
    let base = format!(
        "{}T{:02}:{:02}:{:02}",
        dt.date.iso(),
        dt.hour,
        dt.min,
        dt.sec
    );
    if micros > 0 {
        format!("{base}.{micros:06}+08:00")
    } else {
        format!("{base}+08:00")
    }
}
fn parse_iso_text(text: &str) -> Option<f64> {
    // datetime.fromisoformat subset + the three strptime formats.
    let t = text.trim();
    let bytes = t.as_bytes();
    if bytes.len() < 10 {
        return None;
    }
    let sep = bytes[4] as char;
    if sep != '-' && sep != '/' {
        return None;
    }
    if bytes[7] as char != sep {
        return None;
    }
    let y: i64 = t.get(0..4)?.parse().ok()?;
    let m: u32 = t.get(5..7)?.parse().ok()?;
    let d: u32 = t.get(8..10)?.parse().ok()?;
    if !valid_date(y, m, d) {
        return None;
    }
    if t.len() == 10 {
        // fromisoformat date-only -> midnight (only '-' form).
        return if sep == '-' {
            Some(epoch_cn(y, m, d, 0, 0, 0.0))
        } else {
            None
        };
    }
    let rest = &t[10..];
    let rest = rest.strip_prefix(['T', ' '])?;
    // HH:MM[:SS[.frac]] [tz]
    let (hms, tz_off): (&str, Option<i64>) = {
        let mut split = rest.len();
        for (i, c) in rest.char_indices().skip(5) {
            if c == 'Z' || c == 'z' || c == '+' || c == '-' {
                split = i;
                break;
            }
        }
        let (hms, tz) = rest.split_at(split);
        let tz = tz.trim();
        if tz.is_empty() {
            (hms, None)
        } else if tz == "Z" || tz == "z" {
            (hms, Some(0))
        } else {
            let sign: i64 = if tz.starts_with('-') { -1 } else { 1 };
            let body = tz[1..].replace(':', "");
            if body.len() != 2 && body.len() != 4 {
                return None;
            }
            let th: i64 = body[0..2].parse().ok()?;
            let tm: i64 = if body.len() == 4 {
                body[2..4].parse().ok()?
            } else {
                0
            };
            if th > 23 || tm > 59 {
                return None;
            }
            (hms, Some(sign * (th * 3600 + tm * 60)))
        }
    };
    let parts: Vec<&str> = hms.split(':').collect();
    if parts.len() != 2 && parts.len() != 3 {
        return None;
    }
    let hh: u32 = parts[0].parse().ok()?;
    let mm: u32 = parts[1].parse().ok()?;
    let ss: f64 = if parts.len() == 3 {
        parts[2].parse().ok()?
    } else {
        0.0
    };
    if hh > 23 || mm > 59 || !(0.0..60.0).contains(&ss) {
        return None;
    }
    // '/' form only exists as "%Y/%m/%d %H:%M" in Python.
    if sep == '/' && (parts.len() != 2 || tz_off.is_some()) {
        return None;
    }
    let naive_cn = epoch_cn(y, m, d, hh, mm, ss);
    Some(match tz_off {
        None => naive_cn,
        Some(off) => naive_cn + 8.0 * 3600.0 - off as f64,
    })
}
/// common.parse_time -> epoch seconds (CN-aware result).
pub fn parse_time(value: Option<&Value>) -> Option<f64> {
    let numeric = match value {
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::Bool(b)) => Some(if *b { 1.0 } else { 0.0 }),
        Some(Value::String(s))
            if {
                let t = s.trim();
                !t.is_empty() && t.chars().all(|c| c.is_ascii_digit())
            } =>
        {
            s.trim().parse::<f64>().ok()
        }
        _ => None,
    };
    if let Some(mut number) = numeric {
        if number > 10_000_000_000.0 {
            number /= 1000.0;
        }
        // datetime.fromtimestamp range guard (year 1..=9999).
        if !(-62135596800.0..=253402300799.0).contains(&number) {
            return None;
        }
        return Some(number);
    }
    match value {
        Some(Value::String(s)) if !s.trim().is_empty() => parse_iso_text(s),
        _ => None,
    }
}
fn epoch_value(epoch: f64) -> Value {
    if epoch == epoch.trunc() && epoch.abs() < 9e15 {
        json!(epoch as i64)
    } else {
        json!(epoch)
    }
}

// ---- trading_calendar.py (2025/2026 official SSE holidays) ----
const HOLIDAY_RANGES: &[(&str, &str)] = &[
    ("2025-01-01", "2025-01-01"),
    ("2025-01-28", "2025-02-04"),
    ("2025-04-04", "2025-04-06"),
    ("2025-05-01", "2025-05-05"),
    ("2025-05-31", "2025-06-02"),
    ("2025-10-01", "2025-10-08"),
    ("2026-01-01", "2026-01-03"),
    ("2026-02-15", "2026-02-23"),
    ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"),
    ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
];
pub fn is_trading_day(day: Date) -> bool {
    if day.weekday() >= 5 {
        return false;
    }
    if day.y != 2025 && day.y != 2026 {
        return true;
    }
    let days = day.days();
    !HOLIDAY_RANGES.iter().any(|(a, b)| {
        let (a, b) = (Date::parse(a).unwrap(), Date::parse(b).unwrap());
        days >= a.days() && days <= b.days()
    })
}
fn latest_trading_day(mut day: Date) -> Date {
    while !is_trading_day(day) {
        day = day.add(-1);
    }
    day
}
fn previous_trading_days(day: Date, count: usize) -> Vec<Date> {
    let mut out = Vec::new();
    let mut cur = day;
    while out.len() < count {
        if is_trading_day(cur) {
            out.push(cur);
        }
        cur = cur.add(-1);
    }
    out
}
/// common.scoring_market_day / scoring_trading_days / third day.
pub fn scoring_market_day(now: i64) -> Date {
    let local = cn(now);
    if is_trading_day(local.date) && (local.hour, local.min) < (15, 10) {
        latest_trading_day(local.date.add(-1))
    } else {
        latest_trading_day(local.date)
    }
}
pub fn scoring_trading_days(now: i64) -> Vec<Date> {
    previous_trading_days(scoring_market_day(now), TRADING_WINDOW_SIZE)
}
fn third_scoring_day(now: i64) -> Date {
    let days = scoring_trading_days(now);
    days.last()
        .copied()
        .unwrap_or_else(|| scoring_market_day(now))
}
fn cn_date(epoch: f64) -> Date {
    cn(epoch.floor() as i64).date
}
fn reached_third_scoring_day(times: &[f64], now: i64) -> bool {
    let boundary = third_scoring_day(now);
    times.iter().any(|t| cn_date(*t) <= boundary)
}
fn page_reaches_third_scoring_day(times: &[f64], now: i64) -> bool {
    if times.is_empty() {
        return false;
    }
    let boundary = third_scoring_day(now);
    let tail = &times[times.len().saturating_sub(10)..];
    let reached = tail.iter().filter(|t| cn_date(**t) <= boundary).count();
    reached >= 3.min(tail.len())
}

// ---- common.make_post / author_daily_admit / collection_metadata ----
#[allow(clippy::too_many_arguments)]
fn make_post(
    post_id: &str,
    text: &str,
    published: f64,
    comments: Option<&Value>,
    clicks: Option<&Value>,
    likes: Option<&Value>,
    source_key: &str,
    source_code: &str,
    source_name: &str,
    platform: &str,
    author_key: &str,
    kind: &str,
    time_inherited: bool,
    parent_post_id: &str,
) -> Value {
    let mut post = json!({
        "id": format!("{platform}:{post_id}"),
        "title": text,
        "published": epoch_value(published),
        "publishTime": iso_cn(published),
        "comments": 0.max(safe_int(comments, 0)),
        "clicks": 0.max(safe_int(clicks, 0)),
        "likes": 0.max(safe_int(likes, 0)),
        "sourceKey": source_key,
        "sourceCode": source_code,
        "source": source_name,
        "platform": platform,
        "platformName": platform_name(platform),
        "authorKey": author_key,
        "kind": kind,
        "timeInherited": time_inherited,
    });
    if !parent_post_id.is_empty() {
        post["parentPostId"] = json!(parent_post_id);
    }
    post
}
fn author_daily_admit(
    counts: &mut HashMap<(String, String), i64>,
    author_key: &str,
    published: f64,
    limit: i64,
) -> bool {
    let bucket = (
        if author_key.is_empty() {
            "unknown".to_string()
        } else {
            author_key.to_string()
        },
        cn_date(published).iso(),
    );
    let entry = counts.entry(bucket).or_insert(0);
    if *entry >= 1.max(limit) {
        return false;
    }
    *entry += 1;
    true
}
#[allow(clippy::too_many_arguments)]
fn collection_metadata(
    raw_times: &[f64],
    posts: &[Value],
    raw_rows: i64,
    page_count: i64,
    cap_hit: Option<bool>,
    chronological: bool,
    fresh_fetched_now: bool,
    fetched_at: Option<f64>,
    third_day_reached: Option<bool>,
    now: i64,
) -> Map<String, Value> {
    let mut observed: Vec<f64> = raw_times.to_vec();
    if observed.is_empty() {
        for post in posts {
            let value = match post.get("published") {
                Some(Value::Number(n)) => n.as_f64(),
                _ => parse_time(post.get("publishTime")),
            };
            if let Some(v) = value {
                observed.push(v);
            }
        }
    }
    let fetched = fetched_at.unwrap_or(now as f64);
    let cache_age = 0.max((now as f64 - fetched) as i64);
    let mut coverage_days: Vec<String> = observed.iter().map(|t| cn_date(*t).iso()).collect();
    coverage_days.sort();
    coverage_days.dedup();
    coverage_days.reverse();
    let third = match third_day_reached {
        Some(v) => v,
        None => !observed.is_empty() && chronological && reached_third_scoring_day(&observed, now),
    };
    let mut meta = Map::new();
    meta.insert("rawRows".into(), json!(0.max(raw_rows)));
    meta.insert("pageCount".into(), json!(0.max(page_count)));
    meta.insert(
        "oldestSeen".into(),
        observed
            .iter()
            .copied()
            .reduce(f64::min)
            .map(|t| json!(iso_cn(t)))
            .unwrap_or(Value::Null),
    );
    meta.insert(
        "newestSeen".into(),
        observed
            .iter()
            .copied()
            .reduce(f64::max)
            .map(|t| json!(iso_cn(t)))
            .unwrap_or(Value::Null),
    );
    meta.insert(
        "capHit".into(),
        cap_hit.map(|b| json!(b)).unwrap_or(Value::Null),
    );
    meta.insert("chronological".into(), json!(chronological));
    meta.insert("coverageDays".into(), json!(coverage_days));
    meta.insert("thirdTradingDayReached".into(), json!(third));
    meta.insert("freshFetchedNow".into(), json!(fresh_fetched_now));
    meta.insert("cacheAge".into(), json!(cache_age));
    meta.insert("cacheAgeUnit".into(), json!("seconds"));
    meta
}
fn merge_meta(base: Value, meta: Map<String, Value>) -> Value {
    let mut obj = match base {
        Value::Object(o) => o,
        _ => Map::new(),
    };
    for (k, v) in meta {
        obj.insert(k, v);
    }
    Value::Object(obj)
}

// ---- urllib.parse.urlencode (quote_plus) ----
fn quote_plus(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'_' | b'.' | b'-' | b'~' => {
                out.push(b as char)
            }
            b' ' => out.push('+'),
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}
fn urlencode(pairs: &[(&str, String)]) -> String {
    pairs
        .iter()
        .map(|(k, v)| format!("{}={}", quote_plus(k), quote_plus(v)))
        .collect::<Vec<_>>()
        .join("&")
}
fn sha256_hex(data: &[u8]) -> String {
    crate::auth::sha256(data)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}
/// json.dumps(v, ensure_ascii=False, sort_keys=True) approximation
/// (only used for the THS row-identity hash fallback).
fn py_json_dumps_sorted(v: &Value) -> String {
    match v {
        Value::Null => "null".into(),
        Value::Bool(b) => b.to_string(),
        Value::Number(n) => py_str(&Value::Number(n.clone())),
        Value::String(s) => serde_json::to_string(s).unwrap_or_else(|_| "\"\"".into()),
        Value::Array(a) => format!(
            "[{}]",
            a.iter()
                .map(py_json_dumps_sorted)
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Value::Object(o) => {
            let mut keys: Vec<&String> = o.keys().collect();
            keys.sort();
            format!(
                "{{{}}}",
                keys.iter()
                    .map(|k| format!(
                        "{}: {}",
                        serde_json::to_string(k).unwrap_or_default(),
                        py_json_dumps_sorted(&o[*k])
                    ))
                    .collect::<Vec<_>>()
                    .join(", ")
            )
        }
    }
}

// ---- sector_catalog.py ----
pub const SECTOR_CATALOG_VERSION: i64 = 3;
pub const SECTOR_CATALOG_ID: &str = "thirty_leaf_sectors_v3_ths_communities";
pub const PARENT_SECTORS: &[(&str, &str)] = &[
    ("technology", "科技与数字经济"),
    ("advanced_manufacturing", "高端制造与军工"),
    ("consumer", "消费"),
    ("healthcare", "医药医疗"),
    ("new_energy_auto", "新能源与汽车"),
    ("finance_infrastructure", "金融地产基建"),
    ("resources_utilities", "资源化工与公用"),
    ("agriculture", "农业"),
];
fn parent_name(key: &str) -> &str {
    PARENT_SECTORS
        .iter()
        .find(|(k, _)| *k == key)
        .map(|(_, v)| *v)
        .unwrap_or("")
}
type Company = (&'static str, &'static str, &'static str);
type Community = (&'static str, &'static str);
/// (key, name, parentKey, description, companies, thsCommunities)
/// in Python SECTORS insertion order.
const SECTOR_TABLE: &[(
    &str,
    &str,
    &str,
    &str,
    &[Company],
    &[Community],
)] = &[
    ("optical_interconnect", "CPO/光模块", "technology", "观察高速光模块、光器件及数据中心光互连；不包含普通通信设备、服务器和PCB。CPO是其中的产业主题子集，不代表三家公司全部收入均来自CPO。",
     &[("300308", "中际旭创", "高速光模块龙头"), ("300502", "新易盛", "高性能光模块"), ("300394", "天孚通信", "光器件与光引擎平台")], &[("886033", "CPO概念")]),
    ("pcb", "PCB", "technology", "观察高多层板、HDI和印制电路板制造；不包含芯片、服务器和普通电子零部件。",
     &[("002463", "沪电股份", "高速通信与服务器PCB"), ("300476", "胜宏科技", "高多层板与HDI"), ("002916", "深南电路", "PCB与封装基板综合平台")], &[("885959", "PCB概念")]),
    ("ai_compute", "AI算力", "technology", "观察AI服务器、高性能计算整机、智算中心和算力基础设施；不包含芯片、光模块及PCB。",
     &[("000977", "浪潮信息", "AI服务器"), ("603019", "中科曙光", "高端计算与智算"), ("601138", "工业富联", "AI服务器综合制造")], &[("885957", "AI算力")]),
    ("ai_apps", "AI应用", "technology", "观察直接面向办公、教育和内容创作等场景的AI软件与产品；不包含底层硬件和算力出租。",
     &[("002230", "科大讯飞", "语音与大模型应用"), ("688111", "金山办公", "AI办公软件"), ("300624", "万兴科技", "AIGC创意软件")], &[("886108", "AI应用")]),
    ("chip_design", "芯片设计", "technology", "观察CPU、AI芯片、存储器和MCU等芯片设计；不包含制造设备、材料与晶圆代工。",
     &[("688041", "海光信息", "高端处理器设计"), ("688256", "寒武纪", "智能计算芯片"), ("603986", "兆易创新", "存储与MCU设计")], &[("885756", "芯片设计")]),
    ("semi_equipment_materials", "半导体设备材料", "technology", "观察晶圆制造设备、刻蚀沉积设备和半导体硅片等上游环节；不包含芯片设计。",
     &[("002371", "北方华创", "半导体制造设备"), ("688012", "中微公司", "刻蚀与薄膜设备"), ("688126", "沪硅产业", "半导体硅片")], &[("881121", "半导体设备材料")]),
    ("telecom_network", "通信设备与运营", "technology", "观察运营商、无线与有线网络设备及骨干传输；不包含数据中心光模块主题。",
     &[("600941", "中国移动", "综合通信运营商"), ("000063", "中兴通讯", "通信网络设备"), ("600498", "烽火通信", "光通信系统设备")], &[("881129", "通信")]),
    ("media_games", "传媒游戏", "technology", "观察游戏、长视频和数字内容平台；不包含办公软件和纯硬件公司。",
     &[("002555", "三七互娱", "网络游戏发行运营"), ("002517", "恺英网络", "网络游戏研发运营"), ("300413", "芒果超媒", "长视频与数字内容")], &[("881275", "游戏")]),
    ("industrial_robotics", "机器人与自动化", "advanced_manufacturing", "观察工业机器人、伺服运动控制和精密减速器；不包含仅因使用机器人而被贴概念的制造企业。",
     &[("002747", "埃斯顿", "工业机器人本体"), ("300124", "汇川技术", "工业自动化与伺服"), ("688017", "绿的谐波", "精密减速器")], &[("885517", "机器人")]),
    ("aerospace_defense", "航空航天军工", "advanced_manufacturing", "观察军用飞机、航空发动机和核心航空装备；不包含只有少量军品业务的公司。",
     &[("600760", "中航沈飞", "军用飞机制造"), ("000768", "中航西飞", "大中型军民用飞机"), ("600893", "航发动力", "航空发动机")], &[("885700", "军工")]),
    ("baijiu", "白酒", "consumer", "仅观察白酒生产与品牌经营，不包含啤酒、乳制品和一般食品。",
     &[("600519", "贵州茅台", "高端白酒"), ("000858", "五粮液", "浓香型白酒"), ("600809", "山西汾酒", "清香型白酒")], &[("881273", "白酒")]),
    ("food_beverage", "食品饮料", "consumer", "观察乳制品、调味品、速冻食品等大众食品；不包含白酒和餐饮旅游。",
     &[("600887", "伊利股份", "乳制品"), ("603288", "海天味业", "调味品"), ("603345", "安井食品", "速冻食品")], &[("881134", "食品")]),
    ("home_appliances", "家电", "consumer", "观察白电、厨电及综合家电制造；不包含家居零售和地产后周期材料。",
     &[("000333", "美的集团", "综合家电"), ("000651", "格力电器", "空调与白电"), ("600690", "海尔智家", "全球化白电")], &[("881131", "家电")]),
    ("innovative_drugs", "创新药", "healthcare", "观察拥有自主新药研发和商业化管线的制药企业；不包含CXO及纯仿制药。",
     &[("600276", "恒瑞医药", "创新药研发商业化"), ("688235", "百济神州", "全球化创新药"), ("002422", "科伦药业", "创新药与传统制药综合型")], &[("886015", "创新药")]),
    ("medical_devices", "医疗器械", "healthcare", "观察诊断监护、医学影像和家用医疗器械；不包含医院、眼科等医疗服务。",
     &[("300760", "迈瑞医疗", "诊断与监护设备"), ("688271", "联影医疗", "医学影像设备"), ("002223", "鱼跃医疗", "家用医疗器械")], &[("881144", "医疗器械")]),
    ("battery_storage", "锂电池与储能", "new_energy_auto", "观察动力与储能电芯和电池系统；不包含锂矿、整车与光伏电站。",
     &[("300750", "宁德时代", "动力与储能电池"), ("300014", "亿纬锂能", "动力与储能电芯"), ("002074", "国轩高科", "动力电池系统")], &[("881281", "电池储能")]),
    ("solar_pv", "光伏", "new_energy_auto", "观察硅片、电池片、组件和光伏逆变器；不包含电站运营和电网设备。",
     &[("601012", "隆基绿能", "硅片与组件"), ("688223", "晶科能源", "光伏组件"), ("300274", "阳光电源", "逆变器与储能综合型")], &[("881279", "光伏")]),
    ("new_energy_vehicles", "新能源整车", "new_energy_auto", "观察新能源乘用车品牌和整车制造；不包含动力电池与零部件。",
     &[("002594", "比亚迪", "新能源汽车整车"), ("601127", "赛力斯", "智能新能源汽车"), ("601633", "长城汽车", "综合汽车制造")], &[("885431", "新能源车")]),
    ("auto_parts_smart_drive", "汽车零部件与智能驾驶", "new_energy_auto", "观察智能座舱、辅助驾驶、底盘和综合汽车零部件；不包含整车企业。",
     &[("002920", "德赛西威", "智能座舱与辅助驾驶"), ("601689", "拓普集团", "底盘与汽车零部件"), ("600741", "华域汽车", "综合汽车零部件")], &[("881126", "汽车零部件")]),
    ("banks", "银行", "finance_infrastructure", "仅观察商业银行，不包含券商、保险和互联网金融平台。",
     &[("600036", "招商银行", "股份制商业银行"), ("601398", "工商银行", "国有大型商业银行"), ("002142", "宁波银行", "区域性商业银行")], &[("881155", "银行")]),
    ("nonbank_finance", "券商保险", "finance_infrastructure", "观察券商、保险和互联网证券服务；不包含商业银行。",
     &[("600030", "中信证券", "综合证券公司"), ("300059", "东方财富", "互联网证券综合平台"), ("601318", "中国平安", "综合保险金融")], &[("881157", "证券"), ("881156", "保险")]),
    ("property_developers", "房地产开发", "finance_infrastructure", "观察住宅及商业地产开发；不包含建筑施工、建材和物业服务。",
     &[("600048", "保利发展", "综合地产开发"), ("000002", "万科A", "住宅与综合开发"), ("001979", "招商蛇口", "园区与地产开发")], &[("881153", "房地产")]),
    ("infrastructure", "基建央企", "finance_infrastructure", "观察房建、铁路、公路和大型工程承包；不包含地产开发及单一建材。",
     &[("601668", "中国建筑", "房建与综合基建"), ("601390", "中国中铁", "铁路与综合工程"), ("601800", "中国交建", "交通基础设施")], &[("881116", "基建")]),
    ("gold", "黄金", "resources_utilities", "观察以黄金采选冶炼为核心的企业；不包含仅有少量黄金副产品的综合矿企。",
     &[("600547", "山东黄金", "黄金采选冶炼"), ("600988", "赤峰黄金", "黄金矿业"), ("600489", "中金黄金", "黄金采选冶炼")], &[("881169", "黄金")]),
    ("industrial_metals", "工业金属与稀土", "resources_utilities", "观察铜、钼、钴及稀土等工业金属；不包含纯黄金和钢铁。",
     &[("601899", "紫金矿业", "铜金等综合矿业，主归工业金属"), ("603993", "洛阳钼业", "铜钴钼综合矿业"), ("600111", "北方稀土", "稀土冶炼与材料")], &[("881168", "工业金属"), ("885343", "稀土永磁")]),
    ("basic_chemicals", "基础化工", "resources_utilities", "观察聚氨酯、煤化工、烯烃及大宗化工材料；不包含锂电和半导体专用材料。",
     &[("600309", "万华化学", "聚氨酯与新材料"), ("600426", "华鲁恒升", "煤化工与基础化工"), ("002648", "卫星化学", "烯烃与化工新材料")], &[("881108", "化学原料"), ("881109", "化学制品")]),
    ("power_operators", "电力运营", "resources_utilities", "观察水电、核电、火电及综合发电运营；不包含设备制造和光伏组件。",
     &[("600900", "长江电力", "水电运营"), ("601985", "中国核电", "核电运营"), ("600795", "国电电力", "综合电力运营")], &[("881145", "电力")]),
    ("grid_equipment", "电网设备", "resources_utilities", "观察电网自动化、继电保护、输变电和高压开关设备；不包含发电运营。",
     &[("600406", "国电南瑞", "电网自动化"), ("000400", "许继电气", "继电保护与输变电"), ("600312", "平高电气", "高压开关设备")], &[("881278", "电网")]),
    ("hog_farming", "生猪养殖", "agriculture", "观察生猪育种、养殖和屠宰产业链；不包含种业和以禽类为主的企业。",
     &[("002714", "牧原股份", "生猪养殖"), ("300498", "温氏股份", "畜禽养殖，主归生猪"), ("000876", "新希望", "饲料与养殖综合型")], &[("885573", "生猪")]),
    ("seeds", "种业粮食", "agriculture", "观察水稻、玉米等农作物种子研发和销售；不包含养殖、农机和普通农产品加工。",
     &[("000998", "隆平高科", "水稻与玉米种业"), ("002041", "登海种业", "玉米种业"), ("300087", "荃银高科", "水稻等综合种业")], &[("885812", "农业种植"), ("881101", "种植业与林业")]),
];
fn sector_value(
    name: &str,
    parent_key: &str,
    description: &str,
    companies: &[Company],
    communities: &[Community],
) -> Value {
    let representatives: Vec<Value> = companies
        .iter()
        .map(|(code, n, role)| json!({"code": code, "name": n, "role": role}))
        .collect();
    let source_stocks: Vec<Value> = companies
        .iter()
        .map(|(code, n, _)| json!([code, n]))
        .collect();
    json!({
        "name": name,
        "parentKey": parent_key,
        "parentName": parent_name(parent_key),
        "description": description,
        "representativeCompanies": representatives,
        "industry": Value::Null,
        "sourceStocks": source_stocks.clone(),
        "stocks": source_stocks.clone(),
        "sinaStocks": source_stocks,
        "thsCommunities": communities.iter().map(|(code, n)| {
            json!({"code": code, "name": n, "marketId": 48})
        }).collect::<Vec<_>>(),
    })
}
/// sector_catalog.SECTORS as a Value object.
pub fn sectors() -> Value {
    let mut map = Map::new();
    for (key, name, parent, desc, companies, communities) in SECTOR_TABLE {
        map.insert(
            key.to_string(),
            sector_value(name, parent, desc, companies, communities),
        );
    }
    Value::Object(map)
}
/// SECTORS in Python insertion order (sectors() Value map is
/// key-sorted; pipeline catalog order must match Python).
pub fn sectors_ordered() -> Vec<(String, Value)> {
    SECTOR_TABLE.iter().map(|(key, name, parent, desc, companies, communities)| {
        (key.to_string(), sector_value(name, parent, desc, companies, communities))
    }).collect()
}
/// sector_catalog._validate_catalog (import-time in Python).
pub fn validate_catalog() -> Result<(), String> {
    if SECTOR_TABLE.len() != 30 {
        return Err(format!(
            "细分板块目录应为30项，实际为{}项",
            SECTOR_TABLE.len()
        ));
    }
    let mut company_codes: Vec<&str> = Vec::new();
    for (key, _, parent, _, companies, communities) in SECTOR_TABLE {
        if companies.len() != 3 {
            return Err(format!("{key} 必须恰好配置3家典型公司"));
        }
        if !PARENT_SECTORS.iter().any(|(k, _)| k == parent) {
            return Err(format!("{key} 的 parentKey 无效"));
        }
        for (code, _, _) in *companies {
            if code.len() != 6 || !code.bytes().all(|b| b.is_ascii_digit()) {
                return Err(format!("{key} 存在无效A股代码"));
            }
            company_codes.push(code);
        }
        if communities.is_empty() {
            return Err(format!("{key} 必须至少配置1个同花顺板块社区"));
        }
        for (code, name) in *communities {
            if code.len() != 6 || !code.bytes().all(|b| b.is_ascii_digit()) {
                return Err(format!("{key} 存在无效同花顺板块社区代码"));
            }
            if name.trim().is_empty() {
                return Err(format!("{key} 的同花顺板块社区名称不能为空"));
            }
        }
    }
    let unique: HashSet<&&str> = company_codes.iter().collect();
    if company_codes.len() != unique.len() {
        return Err("典型公司必须唯一主归类，不能跨细分板块重复".into());
    }
    Ok(())
}

// ---- HTTP boundary: fetchers.request_text / request_json ----
// Registry acquire/record/release and classify() routing live in
// UpstreamClient::get; suppressed (breaker/budget/shadow-disabled)
// fails fast without retry, exactly like UpstreamSuppressed.
pub fn request_text(
    client: &UpstreamClient,
    state: &BaroFetchState,
    url: &str,
    platform: &str,
    attempts: i64,
    timeout: f64,
    now: i64,
) -> Result<String, String> {
    let referer = match platform {
        "eastmoney" => "https://guba.eastmoney.com/",
        "sina" => "https://guba.sina.cn/",
        "ths" => "https://t.10jqka.com.cn/",
        "taoguba" => "https://www.tgb.cn/quotes/",
        _ => "https://www.baidu.com/",
    };
    let extra_headers: Vec<(String, String)> = [
        ("Accept", "application/json,text/html;q=0.9,*/*;q=0.8"),
        ("Accept-Language", "zh-CN,zh;q=0.9"),
        ("Accept-Encoding", "identity"),
        ("Connection", "close"),
    ]
    .iter()
    .map(|(k, v)| (k.to_string(), v.to_string()))
    .collect();
    let mut last_error = String::new();
    for attempt in 0..attempts.max(1) {
        match client.get(url, Some(referer), timeout, &extra_headers, now as f64) {
            Ok(resp) => return Ok(resp.text()),
            Err(e) => {
                if e.starts_with("upstream suppressed:") {
                    return Err(format!("读取失败：{url} ({e})"));
                }
                last_error = e;
                if attempt + 1 < attempts {
                    state.sleep(1.2 * 2f64.powi(attempt as i32));
                }
            }
        }
    }
    Err(format!("读取失败：{url} ({last_error})"))
}
pub fn request_json(
    client: &UpstreamClient,
    state: &BaroFetchState,
    url: &str,
    platform: &str,
    attempts: i64,
    timeout: f64,
    now: i64,
) -> Result<Value, String> {
    let text = request_text(client, state, url, platform, attempts, timeout, now)?;
    let payload: Value = serde_json::from_str(&text)
        .map_err(|_| format!("{} 返回了非 JSON 内容", platform_name(platform)))?;
    if !payload.is_object() {
        return Err(format!("{} 返回结构异常", platform_name(platform)));
    }
    Ok(payload)
}

// ---- eastmoney ----
pub fn fetch_eastmoney(
    client: &UpstreamClient,
    state: &BaroFetchState,
    spec: &Value,
    now: i64,
) -> Result<Value, String> {
    let code = req_str(spec, "code")?;
    let label = req_str(spec, "name")?;
    let source_key = req_str(spec, "key")?;
    let page_url = format!("https://guba.eastmoney.com/list,{code}.html");
    let mut all_rows: Vec<Value> = Vec::new();
    let mut raw_times: Vec<f64> = Vec::new();
    let mut raw_rows: i64 = 0;
    let mut page_count: i64 = 0;
    let mut cap_hit: Option<bool> = Some(false);
    let mut coverage_status = "unknown".to_string();
    let mut pagination_mode = "page".to_string();
    let mut target_reached = false;

    for page_number in 1..=COLLECTOR_PAGE_LIMIT {
        let mut payload: Option<Value> = None;
        let mut last_error: Option<String> = None;
        let query = urlencode(&[
            ("code", code.clone()),
            ("sorttype", "1".into()),
            ("ps", EASTMONEY_PAGE_SIZE.to_string()),
            ("p", page_number.to_string()),
            ("from", "CommonBaPost".into()),
            ("deviceid", "2f7f40de-2fb0-4d84-8a31-111111111111".into()),
            ("version", "200".into()),
            ("product", "Guba".into()),
            ("plat", "Web".into()),
        ]);
        let api_url =
            format!("https://gbapi.eastmoney.com/webarticlelist/api/Article/Articlelist?{query}");
        for attempt in 0..3 {
            match request_json(client, state, &api_url, "eastmoney", 1, 10.0, now) {
                Ok(candidate) => {
                    let message = str_or_empty(candidate.get("me")).trim().to_string();
                    let rows_value = candidate.get("re").cloned();
                    if message == "到底啦" {
                        let mut p = candidate.clone();
                        if !rows_value.as_ref().map(|v| v.is_array()).unwrap_or(false) {
                            p["re"] = json!([]);
                        }
                        payload = Some(p);
                        break;
                    }
                    if !rows_value.as_ref().map(|v| v.is_array()).unwrap_or(false) {
                        let me = str_or_empty(candidate.get("me"));
                        last_error = Some(if me.is_empty() {
                            "帖子列表为空".to_string()
                        } else {
                            me
                        });
                    } else if message != "" && message != "操作成功" {
                        last_error = Some(message);
                    } else {
                        payload = Some(candidate);
                        break;
                    }
                    if attempt < 2 {
                        state.sleep(1.0 + attempt as f64);
                    }
                }
                Err(e) => {
                    last_error = Some(e);
                    if attempt < 2 {
                        state.sleep(1.0 + attempt as f64);
                    }
                }
            }
        }
        let payload = match payload {
            Some(p) => p,
            None => {
                if page_number > 1 {
                    return Err(last_error
                        .unwrap_or_else(|| format!("{label} 第 {page_number} 页读取失败")));
                }
                let fallback = (|| -> Result<Value, String> {
                    let page = request_text(client, state, &page_url, "eastmoney", 1, 10.0, now)?;
                    if page.contains("身份核实") {
                        return Err(format!("{label} 触发站点临时身份核实"));
                    }
                    let matched = extract_var_object(&page, "article_list")
                        .ok_or_else(|| format!("{label} 页面没有公开帖子列表"))?;
                    let parsed: Value = serde_json::from_str(&matched)
                        .map_err(|e| format!("JSONDecodeError: {e}"))?;
                    if !parsed.is_object() {
                        return Err("JSONDecodeError: not an object".into());
                    }
                    Ok(parsed)
                })();
                match fallback {
                    Ok(p) => {
                        pagination_mode = "html_single_page_fallback".to_string();
                        cap_hit = None;
                        p
                    }
                    Err(e) => {
                        return Err(last_error.unwrap_or(e));
                    }
                }
            }
        };
        let rows: Vec<Value> = match payload.get("re") {
            Some(Value::Array(a)) => a.clone(),
            _ => Vec::new(),
        };
        page_count += 1;
        raw_rows += rows.len() as i64;
        let mut page_times: Vec<f64> = Vec::new();
        for row in &rows {
            if !row.is_object() {
                continue;
            }
            all_rows.push(row.clone());
            if let Some(observed) = parse_time(row.get("post_publish_time")) {
                raw_times.push(observed);
                page_times.push(observed);
            }
        }
        let reached_target = page_reaches_third_scoring_day(&page_times, now);
        let total_count = safe_int(payload.get("count"), 0);
        let source_exhausted = rows.is_empty()
            || (rows.len() as i64) < EASTMONEY_PAGE_SIZE
            || (total_count > 0 && total_count <= page_number * EASTMONEY_PAGE_SIZE);
        if reached_target {
            target_reached = true;
            coverage_status = "third_trading_day_reached".into();
            break;
        }
        if pagination_mode != "page" {
            coverage_status = "single_page_fallback_unknown".into();
            break;
        }
        if source_exhausted {
            coverage_status = "source_exhausted_before_third_trading_day".into();
            break;
        }
        if page_number == COLLECTOR_PAGE_LIMIT {
            cap_hit = Some(true);
            coverage_status = "page_cap_reached_before_third_trading_day".into();
        }
    }

    let mut posts: Vec<Value> = Vec::new();
    let mut author_day_counts: HashMap<(String, String), i64> = HashMap::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    for row in &all_rows {
        if safe_int(row.get("post_type"), -1) != 0 {
            continue;
        }
        let nickname = str_or_empty(row.get("user_nickname")).trim().to_string();
        if nickname.is_empty() || !str_or_empty(row.get("post_source_id")).trim().is_empty() {
            continue;
        }
        if AUTHOR_BLOCK_WORDS.iter().any(|w| nickname.contains(w)) {
            continue;
        }
        let user_key = {
            let uid = row.get("user_id");
            if py_truthy(uid) {
                py_str(uid.unwrap())
            } else {
                nickname.clone()
            }
        };
        let text = clean_text(row.get("post_title"), 260);
        let published = parse_time(row.get("post_publish_time"));
        if !valid_text(&text) || published.is_none() {
            continue;
        }
        let published = published.unwrap();
        let post_id = {
            let pid = row.get("post_id");
            if py_truthy(pid) {
                py_str(pid.unwrap())
            } else {
                normalize_text(&text)
            }
        };
        if seen_ids.contains(&post_id) {
            continue;
        }
        seen_ids.insert(post_id.clone());
        if !author_daily_admit(
            &mut author_day_counts,
            &user_key,
            published,
            AUTHOR_DAILY_LIMIT,
        ) {
            continue;
        }
        posts.push(make_post(
            &post_id,
            &text,
            published,
            row.get("post_comment_count"),
            row.get("post_click_count"),
            Some(&json!(0)),
            &source_key,
            &code,
            &label,
            "eastmoney",
            &user_key,
            "post",
            false,
            "",
        ));
    }
    let meta = collection_metadata(
        &raw_times,
        &posts,
        raw_rows,
        page_count,
        cap_hit,
        true,
        true,
        Some(now as f64),
        Some(target_reached),
        now,
    );
    let mut result = merge_meta(
        json!({
            "key": source_key, "code": code, "name": label,
            "platform": "eastmoney", "url": page_url, "posts": posts,
            "fetchedAt": iso_cn(now as f64), "fresh": true,
        }),
        meta,
    );
    result["coverageStatus"] = json!(coverage_status);
    result["paginationMode"] = json!(pagination_mode);
    result["rawRowsEstimated"] = json!(false);
    Ok(result)
}
/// re.search(r"var\s+NAME\s*=\s*(\{.*?\});", page, DOTALL)
fn extract_var_object(page: &str, name: &str) -> Option<String> {
    let mut from = 0;
    loop {
        let pos = find_ci(page, "var", from)?;
        let mut i = pos + 3;
        let bytes = page.as_bytes();
        if i >= bytes.len() || !bytes[i].is_ascii_whitespace() {
            from = pos + 3;
            continue;
        }
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if !page[i..].starts_with(name) {
            from = pos + 3;
            continue;
        }
        i += name.len();
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] != b'=' {
            from = pos + 3;
            continue;
        }
        i += 1;
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] != b'{' {
            from = pos + 3;
            continue;
        }
        let end = page[i..].find("};")?;
        return Some(page[i..i + end + 1].to_string());
    }
}

// ---- sina ----
pub fn sina_symbol(code: &str) -> String {
    if code.starts_with(['5', '6', '9']) {
        format!("sh{code}")
    } else if code.starts_with(['4', '8']) {
        format!("bj{code}")
    } else {
        format!("sz{code}")
    }
}
pub fn discover_sina_bid(
    client: &UpstreamClient,
    state: &mut BaroFetchState,
    code: &str,
    now: i64,
) -> Result<String, String> {
    if let Some(cached) = state.sina_bids.get(code) {
        if py_truthy(Some(cached)) {
            return Ok(py_str(cached));
        }
    }
    let symbol = sina_symbol(code);
    let page_url = format!("https://guba.sina.cn/?s=bar&name={symbol}&from=redirect");
    let page = request_text(client, state, &page_url, "sina", 1, 12.0, now)?;
    if let Some(bid) = extract_sina_bid(&page) {
        state.sina_bids.insert(code.to_string(), json!(bid));
        return Ok(bid);
    }
    Err(format!("新浪股吧未找到 {code} 的公开论坛编号"))
}
fn extract_sina_bid(page: &str) -> Option<String> {
    // Patterns in Python order:
    // ["']bid["']\s*:\s*["']?(\d+) | \bbid\s*[:=]\s*['"]?(\d+)
    // | data-bid=['"](\d+)
    let bytes = page.as_bytes();
    let digits_at = |mut i: usize| -> Option<String> {
        while i < bytes.len()
            && (bytes[i].is_ascii_whitespace() || bytes[i] == b'"' || bytes[i] == b'\'')
        {
            // only one optional quote in the regex; whitespace
            // handling is folded in by callers below
            break;
        }
        let start = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        if i > start {
            Some(page[start..i].to_string())
        } else {
            None
        }
    };
    let skip_ws = |mut i: usize| {
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        i
    };
    // pattern 1
    let mut from = 0;
    while let Some(pos) = find_ci(page, "bid", from) {
        from = pos + 3;
        if pos == 0 || !(bytes[pos - 1] == b'"' || bytes[pos - 1] == b'\'') {
            continue;
        }
        let mut i = pos + 3;
        if i >= bytes.len() || !(bytes[i] == b'"' || bytes[i] == b'\'') {
            continue;
        }
        i = skip_ws(i + 1);
        if i >= bytes.len() || bytes[i] != b':' {
            continue;
        }
        i = skip_ws(i + 1);
        if i < bytes.len() && (bytes[i] == b'"' || bytes[i] == b'\'') {
            i += 1;
        }
        if let Some(bid) = digits_at(i) {
            return Some(bid);
        }
    }
    // pattern 2
    let mut from = 0;
    while let Some(pos) = find_ci(page, "bid", from) {
        from = pos + 3;
        let word_before =
            pos > 0 && (bytes[pos - 1].is_ascii_alphanumeric() || bytes[pos - 1] == b'_');
        if word_before {
            continue;
        }
        let mut i = skip_ws(pos + 3);
        if i >= bytes.len() || !(bytes[i] == b':' || bytes[i] == b'=') {
            continue;
        }
        i = skip_ws(i + 1);
        if i < bytes.len() && (bytes[i] == b'"' || bytes[i] == b'\'') {
            i += 1;
        }
        if let Some(bid) = digits_at(i) {
            return Some(bid);
        }
    }
    // pattern 3
    let mut from = 0;
    while let Some(pos) = find_ci(page, "data-bid=", from) {
        from = pos + 9;
        let i = pos + 9;
        if i < bytes.len() && (bytes[i] == b'"' || bytes[i] == b'\'') {
            if let Some(bid) = digits_at(i + 1) {
                return Some(bid);
            }
        }
    }
    None
}
pub fn truthy(value: Option<&Value>) -> bool {
    // fetchers.truthy (distinct from Python bool()).
    match value {
        Some(Value::Bool(true)) => true,
        _ => matches!(
            str_or_empty(value).trim().to_lowercase().as_str(),
            "1" | "true" | "yes"
        ),
    }
}
pub fn fetch_sina(
    client: &UpstreamClient,
    state: &mut BaroFetchState,
    spec: &Value,
    now: i64,
) -> Result<Value, String> {
    let code = req_str(spec, "code")?;
    let stock_name = req_str(spec, "name")?;
    let label = format!("{stock_name}新浪股吧");
    let source_key = req_str(spec, "key")?;
    let symbol = sina_symbol(&code);
    let page_url = format!("https://guba.sina.cn/?s=bar&name={symbol}&from=redirect");
    let bid = discover_sina_bid(client, state, &code, now)?;
    let mut all_rows: Vec<Value> = Vec::new();
    let mut raw_times: Vec<f64> = Vec::new();
    let mut raw_rows: i64 = 0;
    let mut page_count: i64 = 0;
    let mut cap_hit: Option<bool> = Some(false);
    let mut coverage_status = "unknown".to_string();
    let mut target_reached = false;
    let mut cursor_value = String::new();
    let mut cursor_tid = String::new();
    let mut seen_cursors: HashSet<(String, String)> = HashSet::new();

    for page_number in 1..=COLLECTOR_PAGE_LIMIT {
        let mut pairs: Vec<(&str, String)> = vec![
            ("s", "h5bar".into()),
            ("bid", bid.clone()),
            ("num", SINA_PAGE_SIZE.to_string()),
        ];
        if !cursor_value.is_empty() && !cursor_tid.is_empty() {
            pairs.push(("relate_value", cursor_value.clone()));
            pairs.push(("relate_tid", cursor_tid.clone()));
        }
        let api_url = format!("https://guba.sina.cn/api/?{}", urlencode(&pairs));
        let payload = request_json(client, state, &api_url, "sina", 2, 12.0, now)?;
        let data = payload.get("data").cloned().unwrap_or(json!({}));
        let rows = if data.is_object() {
            data.get("threads").cloned()
        } else {
            None
        };
        let rows: Vec<Value> = match rows {
            Some(Value::Array(a)) => a,
            _ => return Err(format!("{label} 返回结构异常")),
        };
        page_count += 1;
        raw_rows += rows.len() as i64;
        let mut page_times: Vec<f64> = Vec::new();
        for row in &rows {
            if !row.is_object() {
                continue;
            }
            all_rows.push(row.clone());
            let observed = parse_time(first_truthy(row, &["timestamp", "lastctime", "ctime"]));
            if let Some(t) = observed {
                raw_times.push(t);
                page_times.push(t);
            }
        }
        if page_reaches_third_scoring_day(&page_times, now) {
            target_reached = true;
            coverage_status = "third_trading_day_reached".into();
            break;
        }
        if (rows.len() as i64) < SINA_PAGE_SIZE || rows.is_empty() {
            coverage_status = "source_exhausted_before_third_trading_day".into();
            break;
        }
        let last_row = rows.last().cloned().unwrap_or(json!({}));
        let next_value = str_or_empty(last_row.get("timestamp"));
        let next_tid = str_or_empty(last_row.get("tid"));
        let next_cursor = (next_value, next_tid);
        if next_cursor.0.is_empty()
            || next_cursor.1.is_empty()
            || seen_cursors.contains(&next_cursor)
            || next_cursor == (cursor_value.clone(), cursor_tid.clone())
        {
            cap_hit = None;
            coverage_status = "cursor_stalled_before_third_trading_day".into();
            break;
        }
        seen_cursors.insert(next_cursor.clone());
        cursor_value = next_cursor.0;
        cursor_tid = next_cursor.1;
        if page_number == COLLECTOR_PAGE_LIMIT {
            cap_hit = Some(true);
            coverage_status = "page_cap_reached_before_third_trading_day".into();
        }
    }

    let mut posts: Vec<Value> = Vec::new();
    let mut author_day_counts: HashMap<(String, String), i64> = HashMap::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    for row in &all_rows {
        let user = match row.get("user") {
            Some(u @ Value::Object(_)) => u.clone(),
            _ => json!({}),
        };
        if truthy(user.get("verified")) {
            continue;
        }
        let nickname = {
            let nick = user.get("nick");
            if py_truthy(nick) {
                py_str(nick.unwrap())
            } else {
                str_or_empty(user.get("name"))
            }
        };
        if AUTHOR_BLOCK_WORDS.iter().any(|w| nickname.contains(w)) {
            continue;
        }
        let user_key = {
            let uid = user.get("uid");
            if py_truthy(uid) {
                py_str(uid.unwrap())
            } else if !nickname.is_empty() {
                nickname.clone()
            } else if py_truthy(row.get("tid")) {
                py_str(row.get("tid").unwrap())
            } else {
                "unknown".to_string()
            }
        };
        let text = clean_text(
            first_truthy(row, &["title", "content", "long_content"]),
            260,
        );
        let published = parse_time(first_truthy(row, &["timestamp", "lastctime", "ctime"]));
        if !valid_text(&text) || published.is_none() {
            continue;
        }
        let published = published.unwrap();
        let post_id = if py_truthy(row.get("tid")) {
            py_str(row.get("tid").unwrap())
        } else {
            normalize_text(&text)
        };
        if seen_ids.contains(&post_id) {
            continue;
        }
        seen_ids.insert(post_id.clone());
        if !author_daily_admit(
            &mut author_day_counts,
            &user_key,
            published,
            AUTHOR_DAILY_LIMIT,
        ) {
            continue;
        }
        posts.push(make_post(
            &post_id,
            &text,
            published,
            row.get("reply"),
            row.get("views"),
            row.get("like"),
            &source_key,
            &code,
            &label,
            "sina",
            &user_key,
            "post",
            false,
            "",
        ));
    }
    let meta = collection_metadata(
        &raw_times,
        &posts,
        raw_rows,
        page_count,
        cap_hit,
        true,
        true,
        Some(now as f64),
        Some(target_reached),
        now,
    );
    let mut result = merge_meta(
        json!({
            "key": source_key, "code": code, "name": label,
            "platform": "sina", "url": page_url, "posts": posts,
            "fetchedAt": iso_cn(now as f64), "fresh": true,
        }),
        meta,
    );
    result["coverageStatus"] = json!(coverage_status);
    result["paginationMode"] = json!("cursor");
    result["rawRowsEstimated"] = json!(false);
    Ok(result)
}
/// row.get(a) or row.get(b) or ... (first truthy, else last).
fn first_truthy<'a>(row: &'a Value, keys: &[&str]) -> Option<&'a Value> {
    let mut last = None;
    for key in keys {
        let v = row.get(key);
        if py_truthy(v) {
            return v;
        }
        last = v;
    }
    last
}

// ---- ths ----
pub fn ths_market_fallback(code: &str) -> i64 {
    if code == "1A0001" {
        16
    } else if code.starts_with(['5', '6', '9']) {
        17
    } else {
        33
    }
}
pub fn ths_get_json(
    client: &UpstreamClient,
    state: &mut BaroFetchState,
    path_and_query: &str,
    now: i64,
) -> Result<Value, String> {
    if let Some(base) = state.ths_api_base.clone() {
        match request_json(
            client,
            state,
            &format!("{base}{path_and_query}"),
            "ths",
            1,
            8.0,
            now,
        ) {
            Ok(payload) => return Ok(payload),
            Err(_) => state.ths_api_base = None,
        }
    }
    let mut last_error: Option<String> = None;
    for base in ["http://c.10jqka.com.cn", "https://c.10jqka.com.cn"] {
        match request_json(
            client,
            state,
            &format!("{base}{path_and_query}"),
            "ths",
            1,
            8.0,
            now,
        ) {
            Ok(payload) => {
                state.ths_api_base = Some(base.to_string());
                return Ok(payload);
            }
            Err(e) => last_error = Some(e),
        }
    }
    Err(last_error.unwrap_or_else(|| "同花顺公开社区端点不可用".to_string()))
}
pub fn ths_cached_config(state: &BaroFetchState, cache_key: &str, now: i64) -> Option<Value> {
    let value = state.ths_config.get(cache_key)?;
    if !value.is_object() {
        return None;
    }
    let discovered = parse_time(value.get("discoveredAt"))?;
    if now as f64 - discovered > 7.0 * 86400.0 {
        return None;
    }
    Some(value.clone())
}
pub fn discover_ths_forum(
    client: &UpstreamClient,
    state: &mut BaroFetchState,
    spec: &Value,
    now: i64,
) -> Result<Value, String> {
    let cache_key = req_str(spec, "key")?;
    if let Some(cached) = ths_cached_config(state, &cache_key, now) {
        return Ok(cached);
    }
    let forum_code = req_str(spec, "code")?;
    let market_id = safe_int(spec.get("marketId"), ths_market_fallback(&forum_code));
    let forum_name = {
        let n = spec.get("name");
        if py_truthy(n) {
            py_str(n.unwrap())
        } else {
            forum_code.clone()
        }
    };
    let mut related_scenes: Vec<Value> = Vec::new();
    let mut discovery_status = "direct_only".to_string();
    let prefer_scene = match spec.get("preferScene") {
        Some(v) => py_truthy(Some(v)),
        None => true,
    };
    if prefer_scene {
        let query = urlencode(&[
            ("code", forum_code.clone()),
            ("marketId", market_id.to_string()),
            ("source", "stock".into()),
        ]);
        match ths_get_json(
            client,
            state,
            &format!("/lgt/cache/open/api/forum/v2/index?{query}"),
            now,
        ) {
            Ok(payload) => {
                let data = match payload.get("data") {
                    Some(d @ Value::Object(_)) => d.clone(),
                    _ => json!({}),
                };
                let configs = match data.get("function_configs") {
                    Some(c @ Value::Object(_)) => c.clone(),
                    _ => json!({}),
                };
                let raw_scenes = match configs.get("related_scenes") {
                    Some(Value::Array(a)) => a.clone(),
                    _ => Vec::new(),
                };
                for scene in &raw_scenes {
                    if !scene.is_object() {
                        continue;
                    }
                    let scene_code = str_or_empty(scene.get("scene_code")).trim().to_string();
                    let scene_market = safe_int(scene.get("scene_market"), 0);
                    if scene_code.is_empty() || scene_market == 0 {
                        continue;
                    }
                    related_scenes.push(json!({
                        "forumCode": scene_code,
                        "marketId": scene_market,
                        "forumName": ({
                            let n = scene.get("scene_name");
                            if py_truthy(n) { py_str(n.unwrap()) }
                            else { scene_code.clone() }
                        }),
                        "talkCount": 0.max(safe_int(scene.get("talk_num"), 0)),
                    }));
                }
                discovery_status = "metadata_with_related_scenes".into();
            }
            Err(_) => {
                discovery_status = "metadata_unavailable_direct_fallback".into();
            }
        }
    }
    let result = json!({
        "forumCode": forum_code,
        "marketId": market_id,
        "forumName": forum_name,
        "relatedScenes": related_scenes,
        "discoveryStatus": discovery_status,
        "discoveredAt": iso_cn(now as f64),
        "directFallback": related_scenes.is_empty(),
    });
    state.ths_config.insert(cache_key, result.clone());
    Ok(result)
}
pub fn fetch_ths_hot_pages(
    client: &UpstreamClient,
    state: &mut BaroFetchState,
    forum_code: &str,
    market_id: i64,
    now: i64,
) -> Result<(Vec<Value>, i64, bool, String), String> {
    let mut collected: Vec<Value> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut last_score: Option<Value> = None;
    let mut page_count: i64 = 0;
    let mut has_more = false;
    let mut first_path = String::new();
    for _ in 0..THS_CURSOR_PAGE_LIMIT {
        let mut pairs: Vec<(&str, String)> = vec![
            ("code", forum_code.to_string()),
            ("market_id", market_id.to_string()),
            ("page", "1".into()),
            ("page_size", "15".into()),
        ];
        if let Some(score) = &last_score {
            if py_truthy(Some(score)) {
                pairs.push(("last_score", py_str(score)));
            }
        }
        let path = format!(
            "/lgt/post/open/api/forum/content/v1/hot_feed?{}",
            urlencode(&pairs)
        );
        if first_path.is_empty() {
            first_path = path.clone();
        }
        let payload = ths_get_json(client, state, &path, now)?;
        if safe_int(payload.get("status_code"), -1) != 0 {
            let msg = str_or_empty(payload.get("status_msg"));
            return Err(if msg.is_empty() {
                "同花顺社区读取失败".to_string()
            } else {
                msg
            });
        }
        let data = match payload.get("data") {
            Some(d @ Value::Object(_)) => d.clone(),
            _ => json!({}),
        };
        let rows: Vec<Value> = match data.get("feed") {
            Some(Value::Array(a)) => a.clone(),
            _ => Vec::new(),
        };
        page_count += 1;
        let mut added = 0;
        for row in &rows {
            if !row.is_object() {
                continue;
            }
            let info = match row.get("info") {
                Some(i @ Value::Object(_)) => i.clone(),
                _ => json!({}),
            };
            let identity = if py_truthy(info.get("id")) {
                py_str(info.get("id").unwrap())
            } else {
                sha256_hex(py_json_dumps_sorted(row).as_bytes())
            };
            if seen.contains(&identity) {
                continue;
            }
            seen.insert(identity);
            collected.push(row.clone());
            added += 1;
        }
        has_more = py_truthy(data.get("has_more"));
        let next_score = data.get("last_score").cloned();
        let next_is_stale = match (&next_score, &last_score) {
            (None, _) | (Some(Value::Null), _) => true,
            (Some(Value::String(s)), _) if s.is_empty() => true,
            (Some(a), Some(b)) => a == b,
            _ => false,
        };
        if rows.is_empty() || !has_more || added == 0 || next_is_stale {
            break;
        }
        last_score = next_score;
        state.sleep(0.8);
    }
    Ok((collected, page_count, has_more, first_path))
}
pub fn fetch_ths(
    client: &UpstreamClient,
    state: &mut BaroFetchState,
    spec: &Value,
    now: i64,
) -> Result<Value, String> {
    state.sleep(0.5);
    let config = discover_ths_forum(client, state, spec, now)?;
    let forum_code = req_str(&config, "forumCode")?;
    let forum_name = {
        let n = config.get("forumName");
        if py_truthy(n) {
            py_str(n.unwrap())
        } else if py_truthy(spec.get("name")) {
            py_str(spec.get("name").unwrap())
        } else {
            forum_code.clone()
        }
    };
    let label = format!("同花顺{forum_name}");
    let source_key = req_str(spec, "key")?;
    let mut entries: Vec<Value> = vec![json!({
        "forumCode": forum_code,
        "marketId": safe_int(config.get("marketId"), 0),
        "forumName": forum_name,
        "layer": "concept",
    })];
    if let Some(Value::Array(scenes)) = config.get("relatedScenes") {
        for scene in scenes {
            if scene.is_object() {
                let mut entry = scene.clone();
                entry["layer"] = json!("related_scene");
                entries.push(entry);
            }
        }
    }
    let mut feed_rows: Vec<(Value, Value)> = Vec::new();
    let mut page_count: i64 = 0;
    let mut cursor_has_more = false;
    let mut first_path = String::new();
    let entry_count = entries.len();
    for (idx, entry) in entries.iter().enumerate() {
        let (rows, pages, has_more, path) = fetch_ths_hot_pages(
            client,
            state,
            &req_str(entry, "forumCode")?,
            safe_int(entry.get("marketId"), 0),
            now,
        )?;
        page_count += pages;
        cursor_has_more = cursor_has_more || has_more;
        if first_path.is_empty() {
            first_path = path;
        }
        feed_rows.extend(rows.into_iter().map(|r| (r, entry.clone())));
        if idx + 1 != entry_count {
            state.sleep(0.8);
        }
    }
    let api_url = format!("https://c.10jqka.com.cn{first_path}");

    let mut posts: Vec<Value> = Vec::new();
    let mut author_day_counts: HashMap<(String, String), i64> = HashMap::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    let mut raw_times: Vec<f64> = Vec::new();
    let mut ordinary_post_count: i64 = 0;
    let mut ordinary_comment_count: i64 = 0;
    let mut related_scene_post_count: i64 = 0;
    for (row, entry) in &feed_rows {
        if !row.is_object() {
            continue;
        }
        let info = match row.get("info") {
            Some(i @ Value::Object(_)) => i.clone(),
            _ => json!({}),
        };
        let author = match row.get("author") {
            Some(a @ Value::Object(_)) => a.clone(),
            _ => json!({}),
        };
        let stat = match row.get("stat") {
            Some(s @ Value::Object(_)) => s.clone(),
            _ => json!({}),
        };
        let Some(published) = parse_time(info.get("ctime")) else {
            continue;
        };
        raw_times.push(published);
        let post_id = str_or_empty(info.get("id"));
        let author_name = str_or_empty(author.get("name"));
        let author_key = if py_truthy(author.get("id")) {
            py_str(author.get("id").unwrap())
        } else if !author_name.is_empty() {
            author_name.clone()
        } else {
            post_id.clone()
        };
        let is_ordinary_post = str_or_empty(info.get("state")) == "passAudit"
            && str_or_empty(info.get("type")) == "post"
            && safe_int(info.get("community_biz_type"), -1) == 1
            && !py_truthy(author.get("identity_tag"))
            && !py_truthy(author.get("medals"))
            && !py_truthy(author.get("medal"))
            && !AUTHOR_BLOCK_WORDS.iter().any(|w| author_name.contains(w))
            && !py_truthy(row.get("forward"));
        if is_ordinary_post && !seen_ids.contains(&post_id) {
            let full_nested = |value: Option<&Value>| -> String {
                match value {
                    Some(Value::Object(_)) => {
                        clean_text(value.and_then(|v| v.get("content")), 2000)
                    }
                    other => clean_text(other, 2000),
                }
            };
            let full_text = [
                full_nested(row.get("title")),
                full_nested(row.get("abstract")),
            ]
            .iter()
            .filter(|s| !s.is_empty())
            .cloned()
            .collect::<Vec<_>>()
            .join(" ");
            let text = clean_text_str(&full_text, 260);
            if valid_text(&text)
                && author_daily_admit(&mut author_day_counts, &author_key, published, 1)
            {
                seen_ids.insert(post_id.clone());
                let effective_id = if post_id.is_empty() {
                    normalize_text(&text)
                } else {
                    post_id.clone()
                };
                let mut post = make_post(
                    &effective_id,
                    &text,
                    published,
                    stat.get("comment_num"),
                    stat.get("forward_num"),
                    stat.get("like_num"),
                    &source_key,
                    &forum_code,
                    &label,
                    "ths",
                    &author_key,
                    "post",
                    false,
                    "",
                );
                post["originalLength"] = json!(normalize_text(&full_text).chars().count());
                post["stockTagCount"] = json!(match row.get("tags") {
                    Some(Value::Array(tags)) => tags
                        .iter()
                        .filter(|tag| {
                            tag.is_object()
                                && str_or_empty(tag.get("type")).to_lowercase() == "stock"
                        })
                        .count(),
                    _ => 0,
                });
                post["communityLayer"] = entry.get("layer").cloned().unwrap_or(Value::Null);
                post["communityName"] = entry.get("forumName").cloned().unwrap_or(Value::Null);
                post["certified"] = json!(false);
                posts.push(post);
                ordinary_post_count += 1;
                if str_or_empty(entry.get("layer")) == "related_scene" {
                    related_scene_post_count += 1;
                }
            }
        }
        let comment_block = match row.get("comment") {
            Some(c @ Value::Object(_)) => c.clone(),
            _ => json!({}),
        };
        let comments: Vec<Value> = match comment_block.get("comments") {
            Some(Value::Array(a)) => a.clone(),
            _ => Vec::new(),
        };
        for (index, comment) in comments.iter().enumerate() {
            if !comment.is_object() || str_or_empty(comment.get("tag")) != "ordinary" {
                continue;
            }
            let nickname = str_or_empty(comment.get("nickname"));
            if AUTHOR_BLOCK_WORDS.iter().any(|w| nickname.contains(w)) {
                continue;
            }
            let user_key = if py_truthy(comment.get("uid")) {
                py_str(comment.get("uid").unwrap())
            } else if !nickname.is_empty() {
                nickname.clone()
            } else {
                format!("{post_id}:{index}")
            };
            let text = clean_text(comment.get("content"), 180);
            if !valid_text(&text) {
                continue;
            }
            let comment_published = parse_time(first_truthy(
                comment,
                &["ctime", "create_time", "timestamp", "publish_time"],
            ));
            let time_inherited = comment_published.is_none();
            let comment_published = match comment_published {
                Some(t) => {
                    raw_times.push(t);
                    t
                }
                None => published,
            };
            if !author_daily_admit(&mut author_day_counts, &user_key, comment_published, 1) {
                continue;
            }
            let comment_id = if py_truthy(comment.get("id")) {
                py_str(comment.get("id").unwrap())
            } else {
                format!("{post_id}:comment:{index}")
            };
            if seen_ids.contains(&comment_id) {
                continue;
            }
            seen_ids.insert(comment_id.clone());
            let mut post = make_post(
                &comment_id,
                &text,
                comment_published,
                Some(&json!(0)),
                Some(&json!(0)),
                Some(&json!(0)),
                &source_key,
                &forum_code,
                &label,
                "ths",
                &user_key,
                "comment",
                time_inherited,
                &post_id,
            );
            post["originalLength"] = json!(normalize_text(&text).chars().count());
            post["stockTagCount"] = json!(0);
            post["communityLayer"] = entry.get("layer").cloned().unwrap_or(Value::Null);
            post["communityName"] = entry.get("forumName").cloned().unwrap_or(Value::Null);
            post["certified"] = json!(false);
            posts.push(post);
            ordinary_comment_count += 1;
        }
    }
    if feed_rows.is_empty() {
        return Err(format!("{label} 公开热门流为空"));
    }
    let meta = collection_metadata(
        &raw_times,
        &posts,
        feed_rows.len() as i64,
        page_count,
        Some(cursor_has_more),
        false,
        true,
        Some(now as f64),
        None,
        now,
    );
    let mut result = merge_meta(
        json!({
            "key": source_key, "code": forum_code, "name": label,
            "platform": "ths", "url": api_url, "posts": posts,
            "fetchedAt": iso_cn(now as f64), "fresh": true,
        }),
        meta,
    );
    result["coverageStatus"] = json!("non_chronological_hot_feed");
    result["paginationMode"] = json!("last_score_cursor_bounded");
    result["feedType"] = json!("concept_plus_related_scene_hot_feed");
    result["rawRowsEstimated"] = json!(false);
    result["hotFeedCensored"] = json!(true);
    result["ordinaryPostCount"] = json!(ordinary_post_count);
    result["ordinaryCommentCount"] = json!(ordinary_comment_count);
    result["relatedScenePostCount"] = json!(related_scene_post_count);
    result["relatedScenes"] = json!(entries
        .iter()
        .map(|entry| json!({
            "code": entry.get("forumCode").cloned().unwrap_or(Value::Null),
            "marketId": entry.get("marketId").cloned().unwrap_or(Value::Null),
            "name": entry.get("forumName").cloned().unwrap_or(Value::Null),
            "layer": entry.get("layer").cloned().unwrap_or(Value::Null),
        }))
        .collect::<Vec<_>>());
    result["attentionEligible"] = json!(false);
    result["discoveryStatus"] = config
        .get("discoveryStatus")
        .cloned()
        .unwrap_or(Value::Null);
    Ok(result)
}

// ---- taoguba ----
pub fn fetch_taoguba(
    client: &UpstreamClient,
    state: &BaroFetchState,
    spec: &Value,
    now: i64,
) -> Result<Value, String> {
    let code = req_str(spec, "code")?;
    let prefix = if code.starts_with(['5', '6', '9']) {
        "sh"
    } else {
        "sz"
    };
    let full_code = format!("{prefix}{code}");
    let source_key = req_str(spec, "key")?;
    let source_name = format!(
        "淘股吧{}讨论",
        if py_truthy(spec.get("name")) {
            py_str(spec.get("name").unwrap())
        } else {
            code.clone()
        }
    );
    let url = format!("https://www.tgb.cn/quotes/{full_code}");
    let page = request_text(client, state, &url, "taoguba", 2, 12.0, now)?;
    let matched = extract_cool_attr(&page)
        .ok_or_else(|| format!("{source_name} 页面没有公开最新讨论数据"))?;
    let raw_value: Value =
        serde_json::from_str(&matched).map_err(|_| format!("{source_name} 最新讨论结构异常"))?;
    let rows: Vec<Value> = match raw_value {
        Value::Array(a) => a,
        _ => Vec::new(),
    };
    if rows.is_empty() {
        return Err(format!("{source_name} 公开最新讨论为空"));
    }
    let mut posts: Vec<Value> = Vec::new();
    let mut raw_times: Vec<f64> = Vec::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    let mut author_day_counts: HashMap<(String, String), i64> = HashMap::new();
    let mut excluded_certified: i64 = 0;
    for row in &rows {
        if !row.is_object() {
            continue;
        }
        let Some(published) = parse_time(row.get("actionDate")) else {
            continue;
        };
        raw_times.push(published);
        let user_title = match row.get("userTitle") {
            Some(u @ Value::Object(_)) => u.clone(),
            _ => json!({}),
        };
        if safe_int(row.get("auth"), 0) > 0
            || !str_or_empty(user_title.get("title")).trim().is_empty()
        {
            excluded_certified += 1;
            continue;
        }
        let delete_flag = {
            let v = row.get("deleteFlag");
            if py_truthy(v) {
                py_str(v.unwrap())
            } else {
                "N".to_string()
            }
        };
        if !matches!(
            delete_flag.to_uppercase().as_str(),
            "" | "N" | "0" | "FALSE"
        ) {
            continue;
        }
        let author_name = clean_text(row.get("userName"), 60);
        if AUTHOR_BLOCK_WORDS.iter().any(|w| author_name.contains(w)) {
            excluded_certified += 1;
            continue;
        }
        let post_id = ["rID", "riD", "newTopicID"]
            .iter()
            .find(|k| py_truthy(row.get(k)))
            .map(|k| py_str(row.get(k).unwrap()))
            .unwrap_or_default();
        if post_id.is_empty() || seen_ids.contains(&post_id) {
            continue;
        }
        let raw_subject = str_or_empty(row.get("subject"));
        let raw_body = str_or_empty(row.get("body"));
        let raw_html = [raw_subject.as_str(), raw_body.as_str()]
            .iter()
            .filter(|s| !s.is_empty())
            .cloned()
            .collect::<Vec<_>>()
            .join(" ");
        let rtype = {
            let v = row.get("rType");
            if py_truthy(v) {
                py_str(v.unwrap())
            } else {
                str_or_empty(row.get("rtype"))
            }
        };
        let kind = if rtype.to_uppercase() == "R" {
            "reply"
        } else {
            "post"
        };
        let text = clean_text_str(
            if kind == "reply" {
                &raw_body
            } else {
                &raw_html
            },
            260,
        );
        if !valid_text(&text) {
            continue;
        }
        let author_key = if py_truthy(row.get("userID")) {
            py_str(row.get("userID").unwrap())
        } else if !author_name.is_empty() {
            author_name.clone()
        } else {
            post_id.clone()
        };
        if !author_daily_admit(&mut author_day_counts, &author_key, published, 2) {
            continue;
        }
        seen_ids.insert(post_id.clone());
        let mut post = make_post(
            &post_id,
            &text,
            published,
            row.get("replyNum"),
            row.get("viewNum"),
            row.get("usefulNum"),
            &source_key,
            &code,
            &source_name,
            "taoguba",
            &author_key,
            kind,
            false,
            "",
        );
        post["originalLength"] = json!(normalize_text(&clean_text_str(&raw_html, 4000))
            .chars()
            .count());
        post["stockTagCount"] = json!(count_stock_font_tags(&raw_html));
        post["certified"] = json!(false);
        post["anonymousPublicInitialPage"] = json!(true);
        posts.push(post);
    }
    let third_reached = reached_third_scoring_day(&raw_times, now);
    let meta = collection_metadata(
        &raw_times,
        &posts,
        rows.len() as i64,
        1,
        Some(rows.len() as i64 >= TAOGUBA_PAGE_SIZE),
        true,
        true,
        Some(now as f64),
        Some(third_reached),
        now,
    );
    let mut result = merge_meta(
        json!({
            "key": source_key, "code": code, "name": source_name,
            "platform": "taoguba", "url": url, "posts": posts,
            "fetchedAt": iso_cn(now as f64), "fresh": true,
        }),
        meta,
    );
    result["coverageStatus"] = json!(if third_reached {
        "third_day_reached"
    } else {
        "anonymous_page_cap_lower_bound"
    });
    result["paginationMode"] = json!("anonymous_initial_page_only");
    result["feedType"] = json!("latest_stock_discussion");
    result["rawRowsEstimated"] = json!(false);
    result["volumeIsLowerBound"] = json!(true);
    result["excludedCertifiedCount"] = json!(excluded_certified);
    result["attentionEligible"] = json!(true);
    Ok(result)
}
/// var coolAttr = (\[.*?\]);\s*var tempFeedID, loose fallback
/// var coolAttr = (\[.*?\])\s*;
fn extract_cool_attr(page: &str) -> Option<String> {
    let start = find_var_array_start(page, "coolAttr")?;
    // strict: expand to each "];" until followed by var tempFeedID
    let mut search = start;
    while let Some(rel) = page[search..].find("];") {
        let close = search + rel;
        let after = &page[close + 2..];
        let after_ws = after.trim_start();
        if after_ws.starts_with("var")
            && after_ws[3..].starts_with(char::is_whitespace)
            && after_ws
                .trim_start_matches("var")
                .trim_start()
                .starts_with("tempFeedID")
        {
            return Some(page[start..=close].to_string());
        }
        search = close + 2;
    }
    // loose: first "]\s*;"
    let mut search = start;
    while let Some(rel) = page[search..].find(']') {
        let close = search + rel;
        let after = page[close + 1..].trim_start();
        if after.starts_with(';') {
            return Some(page[start..=close].to_string());
        }
        search = close + 1;
    }
    None
}
fn find_var_array_start(page: &str, name: &str) -> Option<usize> {
    let mut from = 0;
    loop {
        let pos = find_ci(page, "var", from)?;
        let bytes = page.as_bytes();
        let mut i = pos + 3;
        if i >= bytes.len() || !bytes[i].is_ascii_whitespace() {
            from = pos + 3;
            continue;
        }
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if !page[i..].starts_with(name) {
            from = pos + 3;
            continue;
        }
        i += name.len();
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] != b'=' {
            from = pos + 3;
            continue;
        }
        i += 1;
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i < bytes.len() && bytes[i] == b'[' {
            return Some(i);
        }
        from = pos + 3;
    }
}
/// len(re.findall(r"<font[^>]*color\s*=\s*['\"]?#?4793F1", html, I))
fn count_stock_font_tags(html: &str) -> usize {
    let mut count = 0;
    let mut from = 0;
    while let Some(start) = find_ci(html, "<font", from) {
        from = start + 5;
        let tag_end = html[start..]
            .find('>')
            .map(|i| start + i)
            .unwrap_or(html.len());
        let mut search = start + 5;
        while let Some(cpos) = find_ci(html, "color", search) {
            if cpos >= tag_end {
                break;
            }
            let bytes = html.as_bytes();
            let mut i = cpos + 5;
            while i < html.len() && bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            if i < html.len() && bytes[i] == b'=' {
                i += 1;
                while i < html.len() && bytes[i].is_ascii_whitespace() {
                    i += 1;
                }
                if i < html.len() && (bytes[i] == b'\'' || bytes[i] == b'"') {
                    i += 1;
                }
                if i < html.len() && bytes[i] == b'#' {
                    i += 1;
                }
                if html[i..].len() >= 6 && html[i..i + 6].eq_ignore_ascii_case("4793F1") {
                    count += 1;
                    from = i + 6;
                    break;
                }
            }
            search = cpos + 5;
        }
    }
    count
}

// ---- build_source_specs / fetch_source / cache helpers ----
fn stock_pairs(value: Option<&Value>) -> Vec<(String, String)> {
    let mut rows: Vec<(String, String)> = Vec::new();
    let items: Vec<Value> = match value {
        Some(v @ Value::Object(_)) => vec![v.clone()],
        Some(Value::Array(a)) if a.len() >= 2 && !a[0].is_array() && !a[0].is_object() => {
            vec![Value::Array(a.clone())]
        }
        Some(Value::Array(a)) => a.clone(),
        _ => return rows,
    };
    for item in &items {
        let (code, name) = if item.is_object() {
            let code = str_or_empty(item.get("code")).trim().to_string();
            let name = {
                let n = item.get("name");
                if py_truthy(n) {
                    py_str(n.unwrap())
                } else {
                    code.clone()
                }
            };
            (code, name.trim().to_string())
        } else if let Value::Array(pair) = item {
            if pair.len() < 2 {
                continue;
            }
            (
                py_str(&pair[0]).trim().to_string(),
                py_str(&pair[1]).trim().to_string(),
            )
        } else {
            continue;
        };
        if !code.is_empty() {
            rows.push((code.clone(), if name.is_empty() { code } else { name }));
        }
    }
    rows
}
/// Returns (specs, market_keys, sector_keys) like Python.
pub fn build_source_specs() -> Result<(Value, Vec<String>, Value), String> {
    validate_catalog()?;
    let mut specs = Map::new();
    let mut market_keys: Vec<String> = Vec::new();
    let mut sector_keys = Map::new();

    for (code, name) in MARKET_EASTMONEY_SOURCES {
        let key = format!("eastmoney:{code}");
        specs.insert(
            key.clone(),
            json!({"key": key, "platform": "eastmoney",
                   "code": code, "name": name}),
        );
        market_keys.push(key);
    }
    let ths_market_key = "ths:market:1A0001".to_string();
    specs.insert(
        ths_market_key.clone(),
        json!({"key": ths_market_key, "platform": "ths",
               "code": "1A0001", "name": "上证指数讨论",
               "marketId": 16, "preferScene": false}),
    );
    market_keys.push(ths_market_key);

    for (sector_key, name, parent, desc, companies, communities) in SECTOR_TABLE {
        let definition = sector_value(name, parent, desc, companies, communities);
        let mut keys: Vec<String> = Vec::new();
        let mut source_stocks = stock_pairs(
            definition
                .get("sourceStocks")
                .filter(|v| py_truthy(Some(v)))
                .or_else(|| definition.get("stocks")),
        );
        if source_stocks.is_empty() {
            source_stocks = stock_pairs(definition.get("representativeCompanies"))
                .into_iter()
                .take(2)
                .collect();
        }
        if source_stocks.is_empty() {
            return Err(format!("板块 {sector_key} 没有可用的论坛采集公司"));
        }
        let industry_rows = stock_pairs(definition.get("industry"));
        let eastmoney_sources: Vec<(String, String)> = industry_rows
            .into_iter()
            .take(1)
            .chain(source_stocks.iter().cloned())
            .collect();
        for (code, name) in &eastmoney_sources {
            let key = format!("eastmoney:{code}");
            specs.insert(
                key.clone(),
                json!({"key": key, "platform": "eastmoney",
                "code": code,
                "name": if name.ends_with('吧') {
                    name.clone()
                } else {
                    format!("{name}吧")
                }}),
            );
            if !keys.contains(&key) {
                keys.push(key);
            }
        }
        let sina_stocks = {
            let rows = stock_pairs(definition.get("sinaStocks"));
            if rows.is_empty() {
                source_stocks.iter().take(1).cloned().collect()
            } else {
                rows
            }
        };
        for (sina_code, sina_name) in &sina_stocks {
            let sina_key = format!("sina:{sina_code}");
            specs.insert(
                sina_key.clone(),
                json!({"key": sina_key, "platform": "sina",
                       "code": sina_code, "name": sina_name}),
            );
            if !keys.contains(&sina_key) {
                keys.push(sina_key);
            }
        }
        let ths_rows = match definition.get("thsCommunities") {
            Some(Value::Array(a)) if !a.is_empty() => a.clone(),
            _ => return Err(format!("板块 {sector_key} 没有配置同花顺板块社区")),
        };
        for community in &ths_rows {
            if !community.is_object() {
                continue;
            }
            let ths_code = str_or_empty(community.get("code")).trim().to_string();
            if ths_code.is_empty() {
                continue;
            }
            let ths_key = format!("ths:sector:{sector_key}:{ths_code}");
            specs.insert(
                ths_key.clone(),
                json!({"key": ths_key, "platform": "ths",
                       "code": ths_code,
                       "name": ({
                           let n = community.get("name");
                           if py_truthy(n) { py_str(n.unwrap()) }
                           else { name.to_string() }
                       }),
                       "marketId": safe_int(community.get("marketId"), 48),
                       "preferScene": true,
                       "sectorKey": sector_key}),
            );
            keys.push(ths_key);
        }
        for (taoguba_code, taoguba_name) in &source_stocks {
            let taoguba_key = format!("taoguba:{taoguba_code}");
            specs.insert(
                taoguba_key.clone(),
                json!({"key": taoguba_key, "platform": "taoguba",
                       "code": taoguba_code, "name": taoguba_name,
                       "sectorKey": sector_key}),
            );
            if !keys.contains(&taoguba_key) {
                keys.push(taoguba_key);
            }
        }
        sector_keys.insert(sector_key.to_string(), json!(keys));
    }
    Ok((
        Value::Object(specs),
        market_keys,
        Value::Object(sector_keys),
    ))
}
pub fn fetch_source(
    client: &UpstreamClient,
    state: &mut BaroFetchState,
    spec: &Value,
    now: i64,
) -> Result<Value, String> {
    let platform = req_str(spec, "platform")?;
    match platform.as_str() {
        "eastmoney" => fetch_eastmoney(client, state, spec, now),
        "sina" => fetch_sina(client, state, spec, now),
        "ths" => fetch_ths(client, state, spec, now),
        "taoguba" => fetch_taoguba(client, state, spec, now),
        other => Err(format!("未知平台：{other}")),
    }
}
pub fn cache_is_usable(source: &Value, now: i64) -> bool {
    match parse_time(source.get("fetchedAt")) {
        Some(fetched) if now as f64 - fetched <= 72.0 * 3600.0 => py_truthy(source.get("posts")),
        _ => false,
    }
}
pub fn cache_is_recent(source: &Value, minutes: i64, now: i64) -> bool {
    py_truthy(source.get("posts"))
        && parse_time(source.get("fetchedAt"))
            .map(|fetched| now as f64 - fetched <= minutes as f64 * 60.0)
            .unwrap_or(false)
}
pub fn accumulate_taoguba_snapshots(fresh: Value, previous: Option<&Value>, now: i64) -> Value {
    if str_or_empty(fresh.get("platform")) != "taoguba"
        || previous.map(|p| !p.is_object()).unwrap_or(true)
    {
        return fresh;
    }
    let previous = previous.unwrap();
    let cutoff = now as f64 - 10.0 * 86400.0;
    let mut combined: Vec<(String, Value)> = Vec::new();
    for source in [previous, &fresh] {
        let posts = match source.get("posts") {
            Some(Value::Array(a)) => a.clone(),
            _ => Vec::new(),
        };
        for raw in &posts {
            if !raw.is_object() {
                continue;
            }
            let mut post = raw.clone();
            let published = match post.get("published") {
                Some(Value::Number(n)) => n.as_f64(),
                _ => parse_time(post.get("publishTime")),
            };
            let Some(published) = published else { continue };
            if published < cutoff {
                continue;
            }
            post["published"] = epoch_value(published);
            let identity = if py_truthy(post.get("id")) {
                py_str(post.get("id").unwrap())
            } else {
                sha256_hex(normalize_text(&str_or_empty(post.get("title"))).as_bytes())
            };
            if let Some(slot) = combined.iter_mut().find(|(k, _)| *k == identity) {
                slot.1 = post;
            } else {
                combined.push((identity, post));
            }
        }
    }
    let mut merged: Vec<Value> = combined.into_iter().map(|(_, v)| v).collect();
    // Python sorted(..., key=published, reverse=True): stable.
    merged.sort_by(|a, b| {
        let pa = a.get("published").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let pb = b.get("published").and_then(|v| v.as_f64()).unwrap_or(0.0);
        pb.partial_cmp(&pa).unwrap_or(std::cmp::Ordering::Equal)
    });
    let count = merged.len();
    let mut result = fresh;
    result["posts"] = json!(merged);
    result["snapshotAccumulated"] = json!(true);
    result["snapshotAccumulatedPostCount"] = json!(count);
    result["volumeIsLowerBound"] = json!(true);
    result
}
pub fn restore_forum_cache(raw: &Value, now: i64) -> Value {
    let mut restored = Map::new();
    let Some(raw_obj) = raw.as_object() else {
        return Value::Object(restored);
    };
    for (old_key, source) in raw_obj {
        if !source.is_object() {
            continue;
        }
        let platform = {
            let p = source.get("platform");
            if py_truthy(p) {
                py_str(p.unwrap())
            } else {
                "eastmoney".to_string()
            }
        };
        let mut key = {
            let k = source.get("key");
            if py_truthy(k) {
                py_str(k.unwrap())
            } else {
                old_key.clone()
            }
        };
        if !key.contains(':') {
            key = format!("{platform}:{key}");
        }
        let mut posts: Vec<Value> = Vec::new();
        if let Some(Value::Array(items)) = source.get("posts") {
            for item in items {
                if !item.is_object() {
                    continue;
                }
                let Some(published) = parse_time(item.get("publishTime")) else {
                    continue;
                };
                let mut post = item.clone();
                post["published"] = epoch_value(published);
                post["platform"] = json!(if py_truthy(item.get("platform")) {
                    py_str(item.get("platform").unwrap())
                } else {
                    platform.clone()
                });
                post["platformName"] = json!(if py_truthy(item.get("platformName")) {
                    py_str(item.get("platformName").unwrap())
                } else {
                    platform_name(&platform).to_string()
                });
                post["sourceKey"] = json!(if py_truthy(item.get("sourceKey")) {
                    py_str(item.get("sourceKey").unwrap())
                } else {
                    key.clone()
                });
                let kind = if py_truthy(item.get("kind")) {
                    py_str(item.get("kind").unwrap())
                } else {
                    "post".to_string()
                };
                post["timeInherited"] = json!(if item.get("timeInherited").is_some() {
                    py_truthy(item.get("timeInherited"))
                } else {
                    platform == "ths" && kind == "comment"
                });
                post["kind"] = json!(kind);
                posts.push(post);
            }
        }
        let raw_rows = safe_int(source.get("rawRows"), posts.len() as i64);
        let page_count = safe_int(
            source.get("pageCount"),
            if posts.is_empty() { 0 } else { 1 },
        );
        let cap_hit = match source.get("capHit") {
            Some(Value::Bool(b)) => Some(*b),
            Some(_) => None,
            None => None,
        };
        let chronological = if source.get("chronological").is_some() {
            py_truthy(source.get("chronological"))
        } else {
            matches!(platform.as_str(), "eastmoney" | "sina" | "taoguba")
        };
        let mut metadata = collection_metadata(
            &[],
            &posts,
            raw_rows,
            page_count,
            cap_hit,
            chronological,
            false,
            parse_time(source.get("fetchedAt")),
            None,
            now,
        );
        for field in [
            "rawRows",
            "pageCount",
            "oldestSeen",
            "newestSeen",
            "capHit",
            "chronological",
            "coverageDays",
            "thirdTradingDayReached",
        ] {
            if let Some(v) = source.get(field) {
                metadata.insert(field.to_string(), v.clone());
            }
        }
        metadata.insert("freshFetchedNow".into(), json!(false));
        metadata.insert(
            "rawRowsEstimated".into(),
            json!(match source.get("rawRowsEstimated") {
                Some(v) => py_truthy(Some(v)),
                None => source.get("rawRows").is_none(),
            }),
        );
        let mut entry = source.clone();
        for (k, v) in metadata {
            entry[k] = v;
        }
        entry["coverageStatus"] = json!(if py_truthy(source.get("coverageStatus")) {
            py_str(source.get("coverageStatus").unwrap())
        } else {
            "legacy_cache_unknown".to_string()
        });
        entry["key"] = json!(key.clone());
        entry["platform"] = json!(platform);
        entry["posts"] = json!(posts);
        restored.insert(key, entry);
    }
    Value::Object(restored)
}
pub fn serialize_forum_cache(results: &Value) -> Value {
    let mut serializable = Map::new();
    if let Some(obj) = results.as_object() {
        for (key, source) in obj {
            let posts: Vec<Value> = match source.get("posts") {
                Some(Value::Array(items)) => items
                    .iter()
                    .map(|item| {
                        let mut post = item.clone();
                        if let Some(o) = post.as_object_mut() {
                            o.remove("published");
                        }
                        post
                    })
                    .collect(),
                _ => Vec::new(),
            };
            let mut entry = source.clone();
            entry["posts"] = json!(posts);
            serializable.insert(key.clone(), entry);
        }
    }
    Value::Object(serializable)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::upstream::FixtureTransport;

    // Python golden: tests/test_barometer_fetchers.py fixtures run
    // through barometer.fetchers with NOW=2026-12-11 16:40 +08:00
    // (scoring days 12-11/12-10/12-09), HTTP stubbed at
    // request_text/request_json/ths_get_json. Here the same
    // payloads ride FixtureTransport: zero real upstream.
    const NOW: i64 = 1796978400; // 2026-12-11T16:40:00+08:00

    fn client(routes: Vec<(&str, u16, String)>) -> UpstreamClient {
        UpstreamClient::new(Box::new(FixtureTransport::new(
            routes
                .into_iter()
                .map(|(p, s, b)| (p.to_string(), s, b.into_bytes()))
                .collect(),
        )))
    }
    fn state() -> BaroFetchState {
        BaroFetchState {
            sleep_enabled: false,
            ..Default::default()
        }
    }
    fn strip_published(mut v: Value) -> Value {
        if let Some(posts) = v.get_mut("posts").and_then(|p| p.as_array_mut()) {
            for post in posts {
                if let Some(o) = post.as_object_mut() {
                    o.remove("published");
                }
            }
        }
        v
    }
    fn em_row(i: i64, when: &str) -> Value {
        json!({"post_type": 0, "user_nickname": format!("股友{i}"),
               "user_id": format!("u{i}"),
               "post_title": format!("今天大盘走势怎么看大家聊聊第{i}帖"),
               "post_publish_time": when, "post_id": format!("em{i}"),
               "post_comment_count": 3, "post_click_count": 100})
    }
    fn sina_row(i: i64, when: &str) -> Value {
        json!({"tid": format!("s{i}"),
               "title": format!("茅台今天走势如何大家说说第{i}帖"),
               "timestamp": when, "reply": 2, "views": 50, "like": 1,
               "user": {"uid": format!("su{i}"),
                        "nick": format!("新浪股友{i}"),
                        "verified": false}})
    }
    fn ths_row(rid: &str, aid: &str) -> Value {
        json!({"info": {"id": rid, "state": "passAudit", "type": "post",
                        "community_biz_type": 1,
                        "ctime": "2026-12-11 15:00:00"},
               "author": {"id": aid, "name": format!("同花顺股友{aid}")},
               "stat": {"comment_num": 1, "forward_num": 0, "like_num": 2},
               "title": {"content": "半导体板块今天还能追吗大家聊聊"},
               "abstract": {"content": "量能放大了有点犹豫"},
               "tags": [{"type": "stock"}],
               "comment": {"comments": [{
                   "id": format!("{rid}c1"), "tag": "ordinary",
                   "uid": format!("{aid}x"), "nickname": "评论员甲",
                   "content": "我先观望两天再说吧",
                   "ctime": "2026-12-11 15:10:00"}]}})
    }
    fn tgb_row(i: i64, when: &str) -> Value {
        json!({"actionDate": when, "userName": format!("淘股友{i}"),
               "userID": format!("tu{i}"), "rID": format!("t{i}"),
               "subject": "今天这票怎么看",
               "body": format!("量价配合还不错第{i}帖"),
               "auth": 0, "deleteFlag": "N", "userTitle": {},
               "replyNum": 1, "viewNum": 80, "usefulNum": 0,
               "rType": "T"})
    }

    #[test]
    fn eastmoney_golden_and_pagination_and_fallback_error() {
        let spec = json!({"key": "eastmoney:zssh000001",
                          "platform": "eastmoney",
                          "code": "zssh000001", "name": "上证指数吧"});
        let payload = json!({"me": "操作成功", "count": 5, "re": [
            em_row(1, "2026-12-11 15:00:00"),
            em_row(2, "2026-12-10 15:00:00"),
            em_row(3, "2026-12-09 15:00:00"),
            em_row(4, "2026-12-09 14:00:00"),
            em_row(5, "2026-12-09 13:00:00")]});
        let c = client(vec![("gbapi.eastmoney.com", 200, payload.to_string())]);
        let result = strip_published(fetch_eastmoney(&c, &state(), &spec, NOW).unwrap());
        assert_eq!(result["platform"], "eastmoney");
        assert_eq!(result["posts"].as_array().unwrap().len(), 5);
        assert_eq!(result["coverageStatus"], "third_trading_day_reached");
        assert_eq!(result["thirdTradingDayReached"], true);
        assert_eq!(result["rawRows"], 5);
        assert_eq!(result["pageCount"], 1);
        assert_eq!(result["capHit"], false);
        assert_eq!(result["oldestSeen"], "2026-12-09T13:00:00+08:00");
        assert_eq!(result["newestSeen"], "2026-12-11T15:00:00+08:00");
        assert_eq!(
            result["coverageDays"],
            json!(["2026-12-11", "2026-12-10", "2026-12-09"])
        );
        assert_eq!(result["fetchedAt"], "2026-12-11T16:40:00+08:00");
        assert_eq!(
            result["posts"][0],
            json!({
            "id": "eastmoney:em1",
            "title": "今天大盘走势怎么看大家聊聊第1帖",
            "publishTime": "2026-12-11T15:00:00+08:00",
            "comments": 3, "clicks": 100, "likes": 0,
            "sourceKey": "eastmoney:zssh000001",
            "sourceCode": "zssh000001", "source": "上证指数吧",
            "platform": "eastmoney", "platformName": "东方财富股吧",
            "authorKey": "u1", "kind": "post", "timeInherited": false})
        );

        // full page -> page 2
        let page1 = json!({"me": "操作成功", "count": 150, "re":
            (0..100).map(|i| em_row(i, "2026-12-11 15:00:00"))
                .collect::<Vec<_>>()});
        let page2 = json!({"me": "操作成功", "count": 150,
                           "re": [em_row(1000, "2026-12-09 15:00:00")]});
        let c = client(vec![
            ("&p=2&", 200, page2.to_string()),
            ("&p=1&", 200, page1.to_string()),
        ]);
        let result = fetch_eastmoney(&c, &state(), &spec, NOW).unwrap();
        assert_eq!(result["pageCount"], 2);
        assert_eq!(result["posts"].as_array().unwrap().len(), 101);

        // API failure + identity-check HTML fallback -> Err
        let c = client(vec![
            ("gbapi.eastmoney.com", 500, "boom".into()),
            (
                "guba.eastmoney.com/list",
                200,
                "<html>身份核实</html>".into(),
            ),
        ]);
        assert!(fetch_eastmoney(&c, &state(), &spec, NOW).is_err());
    }

    #[test]
    fn sina_golden_cursor_and_malformed() {
        let spec = json!({"key": "sina:600519", "platform": "sina",
                          "code": "600519", "name": "贵州茅台"});
        let payload = json!({"data": {"threads": [
            sina_row(1, "2026-12-11 15:00:00"),
            sina_row(2, "2026-12-10 15:00:00")]}});
        let c = client(vec![
            ("bid=4567", 200, payload.to_string()),
            ("guba.sina.cn/?s=bar", 200, "{\"bid\": 4567}".into()),
        ]);
        let mut st = state();
        let result = strip_published(fetch_sina(&c, &mut st, &spec, NOW).unwrap());
        assert_eq!(st.sina_bids["600519"], "4567");
        assert_eq!(result["name"], "贵州茅台新浪股吧");
        assert_eq!(result["posts"].as_array().unwrap().len(), 2);
        assert_eq!(result["posts"][0]["platform"], "sina");
        assert_eq!(result["posts"][0]["id"], "sina:s1");
        assert_eq!(result["posts"][0]["platformName"], "新浪股吧");
        assert_eq!(
            result["coverageStatus"],
            "source_exhausted_before_third_trading_day"
        );
        assert_eq!(result["thirdTradingDayReached"], false);

        // cursor pagination
        let page1 = json!({"data": {"threads":
            (0..50).map(|i| sina_row(i, "2026-12-11 15:00:00"))
                .collect::<Vec<_>>()}});
        let page2 = json!({"data": {"threads":
            [sina_row(999, "2026-12-09 15:00:00")]}});
        let c = client(vec![
            ("relate_tid=s49", 200, page2.to_string()),
            ("guba.sina.cn/api", 200, page1.to_string()),
        ]);
        let mut st = state();
        st.sina_bids.insert("600519".into(), json!("4567"));
        let result = fetch_sina(&c, &mut st, &spec, NOW).unwrap();
        assert_eq!(result["coverageStatus"], "third_trading_day_reached");
        assert_eq!(result["posts"].as_array().unwrap().len(), 51);
        assert_eq!(result["pageCount"], 2);

        // malformed payload
        let c = client(vec![(
            "guba.sina.cn/api",
            200,
            json!({"data": {"threads": "oops"}}).to_string(),
        )]);
        let mut st = state();
        st.sina_bids.insert("600519".into(), json!("4567"));
        assert!(fetch_sina(&c, &mut st, &spec, NOW).is_err());
    }

    #[test]
    fn ths_golden_cursor_limit_and_error() {
        let spec = json!({"key": "ths:sector:semi:885961",
                          "platform": "ths", "code": "885961",
                          "name": "半导体", "marketId": 48,
                          "preferScene": true});
        let index = json!({"data": {"function_configs":
            {"related_scenes": [{"scene_code": "300001",
                                 "scene_market": 33,
                                 "scene_name": "芯片概念",
                                 "talk_num": 10}]}}});
        let feed = |code: &str| {
            json!({"status_code": 0, "data": {
                "feed": [ths_row(&format!("ths{code}"),
                                 &format!("a{code}"))],
                "has_more": false, "last_score": null}})
            .to_string()
        };
        let c = client(vec![
            ("/forum/v2/index", 200, index.to_string()),
            ("code=885961", 200, feed("885961")),
            ("code=300001", 200, feed("300001")),
        ]);
        let mut st = state();
        let result = strip_published(fetch_ths(&c, &mut st, &spec, NOW).unwrap());
        assert_eq!(result["platform"], "ths");
        assert_eq!(result["ordinaryPostCount"], 2);
        assert_eq!(result["relatedScenePostCount"], 1);
        assert_eq!(result["ordinaryCommentCount"], 2);
        assert_eq!(result["posts"].as_array().unwrap().len(), 4);
        assert_eq!(result["discoveryStatus"], "metadata_with_related_scenes");
        assert_eq!(result["coverageStatus"], "non_chronological_hot_feed");
        assert_eq!(result["rawRows"], 2);
        assert_eq!(result["pageCount"], 2);
        assert_eq!(result["posts"][0]["id"], "ths:ths885961");
        assert_eq!(result["posts"][0]["originalLength"], 24);
        assert_eq!(result["posts"][0]["stockTagCount"], 1);
        assert_eq!(result["posts"][0]["communityLayer"], "concept");
        assert_eq!(result["posts"][1]["kind"], "comment");
        assert_eq!(result["posts"][1]["parentPostId"], "ths885961");
        assert_eq!(result["posts"][2]["communityLayer"], "related_scene");
        assert_eq!(
            st.ths_config["ths:sector:semi:885961"]["relatedScenes"][0]["forumCode"],
            "300001"
        );

        // THS_CURSOR_PAGE_LIMIT == 1 even with has_more
        let payload = json!({"status_code": 0, "data": {
            "feed": [ths_row("ths1", "a1")],
            "has_more": true, "last_score": 12345}});
        let c = client(vec![("hot_feed", 200, payload.to_string())]);
        let mut st = state();
        let (rows, pages, has_more, _) =
            fetch_ths_hot_pages(&c, &mut st, "885961", 48, NOW).unwrap();
        assert_eq!(pages, 1);
        assert!(has_more);
        assert_eq!(rows.len(), 1);

        // error status
        let c = client(vec![(
            "hot_feed",
            200,
            json!({"status_code": 1, "status_msg": "社区读取失败"}).to_string(),
        )]);
        let mut st = state();
        assert_eq!(
            fetch_ths_hot_pages(&c, &mut st, "885961", 48, NOW).unwrap_err(),
            "社区读取失败"
        );
    }

    #[test]
    fn taoguba_golden_and_missing() {
        let spec = json!({"key": "taoguba:600519",
                          "platform": "taoguba", "code": "600519",
                          "name": "贵州茅台"});
        let rows: Vec<Value> = (0..20).map(|i| tgb_row(i, "2026-12-11 15:00:00")).collect();
        let page = format!(
            "<script>var coolAttr = {}; var tempFeedID = 1;</script>",
            Value::Array(rows)
        );
        let c = client(vec![("tgb.cn/quotes/sh600519", 200, page)]);
        let result = strip_published(fetch_taoguba(&c, &state(), &spec, NOW).unwrap());
        assert_eq!(result["platform"], "taoguba");
        assert_eq!(result["name"], "淘股吧贵州茅台讨论");
        assert_eq!(result["posts"].as_array().unwrap().len(), 20);
        assert_eq!(result["capHit"], true); // TAOGUBA_PAGE_SIZE == 20
        assert_eq!(result["coverageStatus"], "anonymous_page_cap_lower_bound");
        assert_eq!(
            result["posts"][0],
            json!({
            "id": "taoguba:t0",
            "title": "今天这票怎么看 量价配合还不错第0帖",
            "publishTime": "2026-12-11T15:00:00+08:00",
            "comments": 1, "clicks": 80, "likes": 0,
            "sourceKey": "taoguba:600519", "sourceCode": "600519",
            "source": "淘股吧贵州茅台讨论", "platform": "taoguba",
            "platformName": "淘股吧", "authorKey": "tu0",
            "kind": "post", "timeInherited": false,
            "originalLength": 17, "stockTagCount": 0,
            "certified": false, "anonymousPublicInitialPage": true})
        );
        assert_eq!(result["posts"][19]["originalLength"], 18);

        let c = client(vec![("tgb.cn", 200, "<html>没有数据</html>".into())]);
        assert!(fetch_taoguba(&c, &state(), &spec, NOW).is_err());
    }

    #[test]
    fn specs_catalog_and_dispatch_golden() {
        validate_catalog().unwrap();
        let all = sectors();
        assert_eq!(all.as_object().unwrap().len(), 30);
        assert_eq!(all["baijiu"]["name"], "白酒");
        assert_eq!(all["baijiu"]["parentName"], "消费");
        assert_eq!(all["baijiu"]["industry"], Value::Null);
        assert_eq!(
            all["baijiu"]["sourceStocks"],
            json!([
                ["600519", "贵州茅台"],
                ["000858", "五粮液"],
                ["600809", "山西汾酒"]
            ])
        );
        assert_eq!(
            all["baijiu"]["thsCommunities"],
            json!([{"code": "881273", "name": "白酒", "marketId": 48}])
        );
        let (specs, market_keys, sector_keys) = build_source_specs().unwrap();
        assert_eq!(specs.as_object().unwrap().len(), 308);
        assert_eq!(
            market_keys,
            vec![
                "eastmoney:zssh000001",
                "eastmoney:zssz399001",
                "eastmoney:zssz399006",
                "ths:market:1A0001"
            ]
        );
        let count = |platform: &str| {
            specs
                .as_object()
                .unwrap()
                .values()
                .filter(|s| s["platform"] == platform)
                .count()
        };
        assert_eq!(count("eastmoney"), 93);
        assert_eq!(count("sina"), 90);
        assert_eq!(count("ths"), 35);
        assert_eq!(count("taoguba"), 90);
        assert_eq!(sector_keys.as_object().unwrap().len(), 30);
        assert_eq!(
            sector_keys["baijiu"],
            json!([
                "eastmoney:600519",
                "eastmoney:000858",
                "eastmoney:600809",
                "sina:600519",
                "sina:000858",
                "sina:600809",
                "ths:sector:baijiu:881273",
                "taoguba:600519",
                "taoguba:000858",
                "taoguba:600809"
            ])
        );
        assert_eq!(sector_keys["nonbank_finance"].as_array().unwrap().len(), 11);
        assert_eq!(specs["eastmoney:600519"]["name"], "贵州茅台吧");
        assert_eq!(specs["ths:sector:baijiu:881273"]["marketId"], 48);

        let c = client(vec![]);
        let mut st = state();
        assert_eq!(
            fetch_source(
                &c,
                &mut st,
                &json!({"key": "x:1", "platform": "nope",
                        "code": "1", "name": "x"}),
                NOW,
            )
            .unwrap_err(),
            "未知平台：nope"
        );
    }

    #[test]
    fn helpers_and_cache_golden() {
        assert_eq!(
            clean_text_str("<p>茅台&amp;五粮液</p>  今天<b>走势</b>如何", 260),
            "茅台&五粮液 今天 走势 如何"
        );
        assert_eq!(
            clean_text_str(
                "<hx_stock id=\"1\">stockName:贵州茅台,600519</hx_stock>还能追吗<hx_at>某人</hx_at>大家聊聊",
                260
            ),
            "贵州茅台 还能追吗 大家聊聊"
        );
        assert_eq!(clean_text_str(&"啊".repeat(300), 260).chars().count(), 260);
        assert!(!valid_text("涨停"));
        assert!(!valid_text("加微信带你操作赚钱了大家"));
        assert!(valid_text("今天大盘走势怎么看大家聊聊"));
        assert_eq!(normalize_text("AbC 茅台!600519"), "abc茅台600519");
        assert_eq!(safe_int(Some(&json!("3.9")), 0), 3);
        assert_eq!(safe_int(None, 0), 0);
        assert_eq!(safe_int(Some(&json!(-2.7)), 0), -2);
        assert_eq!(safe_int(Some(&json!(true)), 0), 0);
        assert_eq!(
            iso_cn(parse_time(Some(&json!("2026-12-11 15:00:00"))).unwrap()),
            "2026-12-11T15:00:00+08:00"
        );
        assert_eq!(
            iso_cn(parse_time(Some(&json!("2026/12/11 15:00"))).unwrap()),
            "2026-12-11T15:00:00+08:00"
        );
        assert!(parse_time(Some(&json!("bad"))).is_none());
        let days: Vec<String> = scoring_trading_days(NOW).iter().map(|d| d.iso()).collect();
        assert_eq!(days, vec!["2026-12-11", "2026-12-10", "2026-12-09"]);

        // cache usable/recent + serialize/restore round-trip
        let source = json!({"key": "taoguba:600519",
                            "platform": "taoguba",
                            "fetchedAt": iso_cn(NOW as f64),
                            "posts": [{"id": "taoguba:t0",
                                       "publishTime": "2026-12-11T15:00:00+08:00",
                                       "published": NOW,
                                       "title": "x"}]});
        assert!(cache_is_usable(&source, NOW));
        assert!(cache_is_recent(&source, 45, NOW));
        assert!(!cache_is_recent(&source, 45, NOW + 3600));
        let serialized = serialize_forum_cache(&json!({"taoguba:600519": source}));
        assert!(serialized["taoguba:600519"]["posts"][0]
            .get("published")
            .is_none());
        let restored = restore_forum_cache(&serialized, NOW);
        let entry = &restored["taoguba:600519"];
        assert_eq!(entry["freshFetchedNow"], false);
        assert_eq!(entry["posts"][0]["platformName"], "淘股吧");
        assert_eq!(entry["posts"][0]["kind"], "post");
        // accumulate dedupes by id, fresh wins
        let fresh = json!({"platform": "taoguba", "posts": [
            {"id": "taoguba:t0", "title": "新",
             "publishTime": "2026-12-11T15:00:00+08:00"}]});
        let merged = accumulate_taoguba_snapshots(
            fresh,
            Some(&json!({"platform": "taoguba", "posts": [
                {"id": "taoguba:t0", "title": "旧",
                 "publishTime": "2026-12-11T14:00:00+08:00"},
                {"id": "taoguba:t9", "title": "更旧",
                 "publishTime": "2026-12-10T14:00:00+08:00"}]})),
            NOW,
        );
        assert_eq!(merged["snapshotAccumulatedPostCount"], 2);
        assert_eq!(merged["posts"][0]["title"], "新");
    }
}
