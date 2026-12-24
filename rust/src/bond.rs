//! Bond-ETF proxy selection + estimate: port of app.py _bond_* (2026-12-18
//! combined_proxy + 2026-12-22 disclosed-holdings strong signal).
use crate::core;
use crate::quotes::Quote;
use std::collections::HashMap;

#[derive(Clone, Debug, serde::Deserialize, serde::Serialize)]
pub struct Holding {
    pub code: String,
    #[serde(default)] pub name: String,
    pub weight: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub market: Option<String>,
    /// preserve any extra disclosure fields for detail passthrough
    #[serde(flatten)] pub extra: serde_json::Map<String, serde_json::Value>,
}
impl Holding {
    pub fn new(code: &str, name: &str, weight: f64) -> Self {
        Holding { code: code.into(), name: name.into(), weight,
                  market: None, extra: Default::default() }
    }
}

/// code -> (trends secid, sina symbol, display name)
pub fn proxy_catalog(code: &str) -> Option<(&'static str, &'static str, &'static str)> {
    Some(match code {
        "511260" => ("1.511260", "sh511260", "十年国债ETF国泰"),
        "511010" => ("1.511010", "sh511010", "5年国债ETF国泰"),
        "511090" => ("1.511090", "sh511090", "30年国债ETF鹏扬"),
        "511520" => ("1.511520", "sh511520", "政金债ETF富国"),
        "159649" => ("0.159649", "sz159649", "国开债ETF华安"),
        "159650" => ("0.159650", "sz159650", "国开债ETF博时"),
        "511360" => ("1.511360", "sh511360", "短融ETF海富通"),
        "511200" => ("1.511200", "sh511200", "信用债ETF华夏"),
        "511030" => ("1.511030", "sh511030", "公司债ETF平安"),
        "511220" => ("1.511220", "sh511220", "城投债ETF海富通"),
        "511380" => ("1.511380", "sh511380", "可转债ETF博时"),
        "511060" => ("1.511060", "sh511060", "5年地方债ETF海富通"),
        "511270" => ("1.511270", "sh511270", "10年地方债ETF海富通"),
        "159816" => ("0.159816", "sz159816", "0-4年地方债ETF鹏华"),
        _ => return None,
    })
}
pub const PROXY_CODES: &[&str] = &["511260","511010","511090","511520","159649",
    "159650","511360","511200","511030","511220","511380","511060","511270","159816"];
pub fn proxy_symbols() -> Vec<String> {
    let mut v: Vec<String> = PROXY_CODES.iter()
        .map(|c| proxy_catalog(c).unwrap().1.to_string()).collect();
    v.sort();
    v
}
pub fn proxy_fallback(code: &str) -> Option<&'static str> {
    if code == "511200" { Some("511030") } else { None }
}
pub fn is_bond_proxy_ftype(ftype: Option<&str>) -> bool {
    let t = ftype.unwrap_or("");
    t.contains("债券") || t.contains("指数型-固收")
}
pub fn prod_bond_proxy_code(ftype: &str) -> &'static str {
    for (k, code) in [("可转债","511380"),("中短债","511360"),("短债","511360"),
                      ("信用","511200"),("城投","511220"),("地方债","511060")] {
        if ftype.contains(k) { return code; }
    }
    "511260"
}

fn bench_components(benchmark: Option<&str>) -> Vec<(String, Option<f64>)> {
    let Some(b) = benchmark.filter(|s| !s.is_empty()) else { return Vec::new() };
    b.split(['+', '＋']).map(|part| {
        // [*×xX]\s*(\d+(?:\.\d+)?)\s*%
        let mut weight = None;
        for (i, ch) in part.char_indices() {
            if ['*', '×', 'x', 'X'].contains(&ch) {
                let rest = part[i + ch.len_utf8()..].trim_start();
                let num: String = rest.chars()
                    .take_while(|c| c.is_ascii_digit() || *c == '.').collect();
                if !num.is_empty() && rest[num.len()..].trim_start().starts_with('%') {
                    weight = num.parse::<f64>().ok();
                    break;
                }
            }
        }
        (part.trim().to_string(), weight)
    }).collect()
}
fn bench_weight(benchmark: Option<&str>, pats: &[&str]) -> f64 {
    let comps = bench_components(benchmark);
    if comps.is_empty() { return 0.0; }
    let mut total = 0.0;
    for (text, w) in &comps {
        if pats.iter().any(|p| text.contains(p)) {
            total += w.unwrap_or(if comps.len() == 1 { 100.0 } else { 0.0 });
        }
    }
    total
}
const CREDIT_PATS: &[&str] = &["信用债","公司债","企业债","产业债","中高等级",
    "高收益债","科创债","民企债","信用类"];

/// _tenor_of_text: explicit tenor years or None.
pub fn tenor_of_text(text: Option<&str>) -> Option<f64> {
    let text = text.filter(|s| !s.is_empty())?;
    if contains_num_year(text, "30") || text.contains("超长") { return Some(30.0); }
    if let Some(t) = range_tenor(text) { return Some(t); }
    if let Some(t) = explicit_tenor(text) { return Some(t); }
    if ["短债","中短","超短","短融","同业存单"].iter().any(|p| text.contains(p)) {
        return Some(1.0);
    }
    if text.contains("长债") { return Some(8.0); }
    None
}
fn contains_num_year(text: &str, num: &str) -> bool {
    // r"30\s*年"
    let mut search = text;
    while let Some(i) = search.find(num) {
        let rest = search[i + num.len()..].trim_start();
        if rest.starts_with('年') { return true; }
        search = &search[i + num.len()..];
    }
    false
}
fn scan_numbers(text: &str) -> Vec<(usize, usize, f64)> {
    // (start_byte, end_byte, value) for \d+(?:\.\d+)?
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            let start = i;
            while i < bytes.len() && (bytes[i].is_ascii_digit() || bytes[i] == b'.') {
                i += 1;
            }
            if let Ok(v) = text[start..i].trim_end_matches('.').parse::<f64>() {
                out.push((start, i, v));
            }
        } else { i += 1; }
    }
    out
}
fn range_tenor(text: &str) -> Option<f64> {
    // (\d+(?:\.\d+)?)\s*[-~—]\s*(\d+(?:\.\d+)?)\s*年
    let nums = scan_numbers(text);
    for w in nums.windows(2) {
        let between = &text[w[0].1..w[1].0];
        let b = between.trim();
        if b == "-" || b == "~" || b == "—" {
            if text[w[1].1..].trim_start().starts_with('年') {
                return Some((w[0].2 + w[1].2) / 2.0);
            }
        }
    }
    None
}
fn explicit_tenor(text: &str) -> Option<f64> {
    // (\d+(?:\.\d+)?)\s*年期?(?:国债|政金|国开|地方|政策性|农发)
    for (_, end, v) in scan_numbers(text) {
        let rest = text[end..].trim_start();
        if let Some(after) = rest.strip_prefix('年') {
            let after = after.strip_prefix('期').unwrap_or(after);
            if ["国债","政金","国开","地方","政策性","农发"].iter()
                .any(|p| after.starts_with(p)) {
                return Some(v);
            }
        }
    }
    None
}
pub fn bond_tenor(fund_name: &str, benchmark: Option<&str>) -> Option<f64> {
    if let Some(t) = tenor_of_text(Some(fund_name)) { return Some(t); }
    let comps = bench_components(benchmark);
    if comps.is_empty() { return None; }
    let weights: Vec<f64> = comps.iter()
        .map(|(_, w)| w.unwrap_or(if comps.len() == 1 { 100.0 } else { 0.0 }))
        .collect();
    let top = weights.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
    for ((text, _), w) in comps.iter().zip(&weights) {
        if *w == top {
            if let Some(t) = tenor_of_text(Some(text)) { return Some(t); }
        }
    }
    None
}
pub fn is_short_bond(fund_name: &str, benchmark: Option<&str>, ftype: &str) -> bool {
    let t = bond_tenor(fund_name, benchmark);
    ftype == "债券型-中短债"
        || ["短债","中短","超短","短融","同业存单"].iter().any(|p| fund_name.contains(p))
        || t.map(|t| t <= 2.5).unwrap_or(false)
}
pub fn is_rates_bond(fund_name: &str, benchmark: Option<&str>) -> bool {
    let text = format!("{} {}", fund_name, benchmark.unwrap_or(""));
    ["国债","政金","政策性金融","国开","农发","口行","地方政府债","地方债","利率债","同业存单"]
        .iter().any(|p| text.contains(p))
}

#[derive(Default, Debug)]
pub struct HoldingWeights {
    pub convertible: f64, pub ultralong: f64, pub chengtou: f64,
    pub localgov: f64, pub credit: f64, pub short: f64,
    pub tenor_w: f64, pub tenor_avg: Option<f64>,
}
pub fn bond_holding_weights(holdings: &[Holding]) -> HoldingWeights {
    let mut out = HoldingWeights::default();
    let (mut tenor_w, mut tenor_sum) = (0.0, 0.0);
    for h in holdings {
        let w = h.weight;
        if w <= 0.0 { continue; }
        let name = &h.name;
        if name.contains("转债") || name.contains("可转换") { out.convertible += w; }
        if name.contains("超长") || contains_num_year(name, "30")
            || contains_num_year(name, "50")
            || name.contains("30国债") || name.contains("50国债") {
            out.ultralong += w;
        }
        if name.contains("城投") { out.chengtou += w; }
        if name.contains("地方政府债") || name.contains("地方债") { out.localgov += w; }
        if CREDIT_PATS.iter().any(|p| name.contains(p))
            || ["中期票据","短期融资券","超短期融资券"].iter().any(|p| name.contains(p)) {
            out.credit += w;
        }
        if ["短融","超短融","同业存单","短期融资"].iter().any(|p| name.contains(p)) {
            out.short += w;
        }
        if let Some(t) = tenor_of_text(Some(name)) {
            tenor_w += w;
            tenor_sum += w * t;
        }
    }
    out.tenor_w = tenor_w;
    out.tenor_avg = if tenor_w > 0.0 { Some(tenor_sum / tenor_w) } else { None };
    out
}
pub fn bond_holding_proxy(holdings: &[Holding], fund_name: &str,
                          benchmark: Option<&str>, ftype: &str) -> Option<&'static str> {
    if holdings.is_empty() { return None; }
    let w = bond_holding_weights(holdings);
    if w.convertible >= 40.0 { return Some("511380"); }
    if w.ultralong >= 30.0 { return Some("511090"); }
    if w.chengtou >= 50.0 { return Some("511220"); }
    if w.localgov >= 50.0 {
        let t = bond_tenor(fund_name, benchmark);
        if t.map(|t| t >= 8.0).unwrap_or(false) { return Some("511270"); }
        if t.map(|t| t <= 2.5).unwrap_or(false) { return Some("159816"); }
        return Some("511060");
    }
    if w.credit >= 50.0 {
        if w.short >= 30.0 || is_short_bond(fund_name, benchmark, ftype) {
            return Some("511360");
        }
        return Some("511200");
    }
    if w.short >= 50.0 { return Some("511360"); }
    if w.tenor_w >= 50.0 {
        if let Some(t) = w.tenor_avg {
            if t >= 15.0 { return Some("511090"); }
            if t >= 6.5 { return Some("511260"); }
            if t >= 4.0 { return Some("511010"); }
            if t >= 2.5 { return Some("159649"); }
            return Some("511360");
        }
    }
    None
}
pub fn bond_proxy_code_for(fund_name: &str, benchmark: Option<&str>,
                           ftype: &str, holdings: Option<&[Holding]>) -> &'static str {
    let name = fund_name;
    let bench = benchmark.unwrap_or("");
    if let Some(h) = holdings {
        if let Some(code) = bond_holding_proxy(h, name, benchmark, ftype) {
            return code;
        }
    }
    if name.contains("转债") || name.contains("可转换")
        || bench_weight(benchmark, &["转债", "可转换"]) >= 40.0 {
        return "511380";
    }
    if name.contains("城投") || bench_weight(benchmark, &["城投"]) >= 50.0 {
        return "511220";
    }
    if name.contains("地方政府债") || name.contains("地方债")
        || bench_weight(benchmark, &["地方政府债", "地方债"]) >= 50.0 {
        let t = bond_tenor(name, benchmark);
        if t.map(|t| t >= 8.0).unwrap_or(false) { return "511270"; }
        if t.map(|t| t <= 2.5).unwrap_or(false) { return "159816"; }
        return "511060";
    }
    if CREDIT_PATS.iter().any(|p| name.contains(p))
        || bench_weight(benchmark, CREDIT_PATS) >= 50.0 {
        return if is_short_bond(name, benchmark, ftype) { "511360" } else { "511200" };
    }
    if let Some(t) = bond_tenor(name, benchmark) {
        if t >= 15.0 { return "511090"; }
        if t >= 6.5 {
            let text = format!("{name} {bench}");
            return if ["政金","政策性","国开"].iter().any(|p| text.contains(p)) {
                "511520"
            } else { "511260" };
        }
        if t >= 4.0 { return "511010"; }
        if t >= 2.5 { return "159649"; }
        if ftype.contains("指数型-固收") && is_rates_bond(name, benchmark) {
            return "159650";
        }
        return "511360";
    }
    if is_short_bond(name, benchmark, ftype) { return "511360"; }
    prod_bond_proxy_code(ftype)
}

#[derive(Clone, Debug, Default)]
pub struct BetaRow {
    pub alpha: Option<f64>, pub beta: Option<f64>, pub n: i64,
    pub mae_raw: Option<f64>, pub mae_cal: Option<f64>,
    pub proxy_code: Option<String>,
}
/// _bond_beta_matches: row must carry alpha+beta; fitted proxy must match
/// current (511200<->511030 one chain); empty fitted = matches.
pub fn bond_beta_matches(row: Option<&BetaRow>, proxy_code: &str) -> bool {
    let Some(row) = row else { return false };
    if row.alpha.is_none() || row.beta.is_none() { return false; }
    match row.proxy_code.as_deref() {
        None | Some("") => true,
        Some(f) if f == proxy_code => true,
        Some(f) => (f == "511200" && proxy_code == "511030")
            || (f == "511030" && proxy_code == "511200"),
    }
}
pub fn apply_bond_beta(clamped: f64, row: Option<&BetaRow>, progress: f64) -> f64 {
    match row {
        Some(r) if r.alpha.is_some() && r.beta.is_some() =>
            r.alpha.unwrap() * progress + r.beta.unwrap() * clamped,
        _ => clamped,
    }
}
pub fn bond_credibility(row: Option<&BetaRow>) -> Option<&'static str> {
    let row = row?;
    let mae = row.mae_cal.or(row.mae_raw)?;
    Some(if mae <= 0.05 { "高" } else if mae <= 0.15 { "中" } else { "低" })
}
pub fn credibility(row: Option<&BetaRow>) -> Option<&'static str> {
    let row = row?;
    let mae = row.mae_cal.or(row.mae_raw)?;
    Some(if mae <= 0.3 { "高" } else if mae <= 0.6 { "中" } else { "低" })
}
pub fn apply_beta(est: f64, row: Option<&BetaRow>) -> f64 {
    match row {
        Some(r) if r.alpha.is_some() && r.beta.is_some() =>
            r.alpha.unwrap() + r.beta.unwrap() * est,
        _ => est,
    }
}

pub struct BondEstimate {
    pub proxy_code: &'static str,
    pub secid: &'static str, pub symbol: &'static str, pub name: &'static str,
    pub est: f64, pub raw: f64,
}
/// _bond_proxy_estimate. progress = a_share_session_progress(now_cn).
pub fn bond_proxy_estimate(quoted_w: f64, ftype: &str,
                           quotes: &HashMap<String, Quote>,
                           fund_name: &str, benchmark: Option<&str>,
                           beta_row: Option<&BetaRow>, progress: f64,
                           holdings: Option<&[Holding]>) -> Option<BondEstimate> {
    if quoted_w != 0.0 || !is_bond_proxy_ftype(Some(ftype)) { return None; }
    let mut code = bond_proxy_code_for(fund_name, benchmark, ftype, holdings);
    let mut proxy = proxy_catalog(code).unwrap();
    let mut q = quotes.get(proxy.1);
    if q.map(|q| q.change_pct.is_none()).unwrap_or(true) {
        if let Some(fb) = proxy_fallback(code) {
            code = fb;
            proxy = proxy_catalog(code).unwrap();
            q = quotes.get(proxy.1);
        }
    }
    let q = q?;
    let change = q.change_pct?;
    let raw = core::clamp_bond_proxy_change(code, change);
    let row = if bond_beta_matches(beta_row, code) { beta_row } else { None };
    let est = apply_bond_beta(raw, row, progress);
    Some(BondEstimate { proxy_code: code, secid: proxy.0, symbol: proxy.1,
                        name: proxy.2, est, raw })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn h(name: &str, w: f64) -> Holding { Holding::new("000000", name, w) }
    #[test]
    fn holding_strong_signals() {
        // 004103 type: ultralong >=30 wins over name/benchmark
        let hs = vec![h("超长特别国债", 45.0), h("30年期国债", 33.0)];
        assert_eq!(bond_proxy_code_for("某某纯债", Some("中证综合债指数"), "债券型-长债", Some(&hs)), "511090");
        assert_eq!(bond_proxy_code_for("x", None, "债券型-混合二级",
            Some(&[h("可转债A", 41.0)])), "511380");
        assert_eq!(bond_proxy_code_for("x", None, "债券型-长债",
            Some(&[h("城投债", 55.0)])), "511220");
        assert_eq!(bond_proxy_code_for("10年地方债基金", None, "债券型-长债",
            Some(&[h("地方政府债", 60.0)])), "511270");
        assert_eq!(bond_proxy_code_for("x", None, "债券型-长债",
            Some(&[h("地方债", 60.0)])), "511060");
        assert_eq!(bond_proxy_code_for("x", None, "债券型-长债",
            Some(&[h("信用债", 60.0)])), "511200");
        assert_eq!(bond_proxy_code_for("x", None, "债券型-长债",
            Some(&[h("信用债", 60.0), h("短期融资券", 35.0)])), "511360");
        assert_eq!(bond_proxy_code_for("x", None, "债券型-长债",
            Some(&[h("同业存单", 55.0)])), "511360");
        // explicit tenor weighted: 5年期国债 60% -> tenor_w 60 avg 5 -> 511010
        assert_eq!(bond_proxy_code_for("x", None, "债券型-长债",
            Some(&[h("5年期国债", 60.0)])), "511010");
        // weak signal falls back to name/benchmark
        assert_eq!(bond_proxy_code_for("某某短债", None, "债券型-中短债",
            Some(&[h("信用债", 20.0)])), "511360");
    }
    #[test]
    fn name_benchmark_selection() {
        assert_eq!(bond_proxy_code_for("某某可转债", None, "债券型-混合二级", None), "511380");
        assert_eq!(bond_proxy_code_for("某某纯债", Some("中证转债指数收益率*50%+中债综合*50%"), "债券型-长债", None), "511380");
        assert_eq!(bond_proxy_code_for("某某纯债", Some("中证转债指数收益率*20%+中债综合*80%"), "债券型-长债", None), "511260");
        assert_eq!(bond_proxy_code_for("某某信用债", None, "债券型-长债", None), "511200");
        assert_eq!(bond_proxy_code_for("某某短债信用", None, "债券型-中短债", None), "511360");
        assert_eq!(bond_proxy_code_for("某某30年国债", None, "指数型-固收", None), "511090");
        assert_eq!(bond_proxy_code_for("某某政金债", Some("7-10年政金债指数"), "指数型-固收", None), "511520");
        assert_eq!(bond_proxy_code_for("某某国开债", Some("2-4年国开债指数"), "指数型-固收", None), "159649");
        assert_eq!(bond_proxy_code_for("某某国开债", Some("1-3年国开债指数"), "指数型-固收", None), "159650");
        assert_eq!(bond_proxy_code_for("某某同业存单", None, "指数型-固收", None), "159650");
        assert_eq!(bond_proxy_code_for("某某纯债", None, "债券型-长债", None), "511260");
        assert_eq!(bond_proxy_code_for("某某纯债", None, "货币型", None), "511260");
        assert!(!is_bond_proxy_ftype(Some("货币型-普通货币")));
        assert!(is_bond_proxy_ftype(Some("指数型-固收")));
    }
    #[test]
    fn beta_match_and_unscaled() {
        let row = BetaRow { alpha: Some(0.01), beta: Some(1.8), n: 60,
            mae_raw: Some(0.2), mae_cal: Some(0.04),
            proxy_code: Some("511260".into()) };
        assert!(!bond_beta_matches(Some(&row), "511090")); //换档旧β不套
        assert!(bond_beta_matches(Some(&row), "511260"));
        let credit = BetaRow { proxy_code: Some("511200".into()), ..row.clone() };
        assert!(bond_beta_matches(Some(&credit), "511030"));
        assert!(!bond_beta_matches(None, "511260"));
        assert_eq!(bond_credibility(Some(&row)), Some("高"));
        // estimate with mismatched beta = clamped raw unscaled
        let mut quotes = HashMap::new();
        quotes.insert("sh511090".to_string(), Quote {
            name: None, prev_close: Some(100.0), current: Some(100.256),
            change_pct: Some(0.256), current_ext: None, change_pct_ext: None,
            quote_time: Some("2026-12-24 10:00:00".into()) });
        let hs = vec![h("超长特别国债", 78.0)];
        let got = bond_proxy_estimate(0.0, "债券型-长债", &quotes, "004103型",
            Some("中证综合债"), Some(&row), 1.0, Some(&hs)).unwrap();
        assert_eq!(got.proxy_code, "511090");
        assert!((got.est - 0.256).abs() < 1e-12);
        let row2 = BetaRow { proxy_code: Some("511090".into()), ..row };
        let got2 = bond_proxy_estimate(0.0, "债券型-长债", &quotes, "004103型",
            None, Some(&row2), 1.0, Some(&hs)).unwrap();
        assert!((got2.est - (0.01 + 1.8 * 0.256)).abs() < 1e-12);
        // quoted holding -> no proxy
        assert!(bond_proxy_estimate(10.0, "债券型-长债", &quotes, "x", None, None, 1.0, None).is_none());
    }
}
