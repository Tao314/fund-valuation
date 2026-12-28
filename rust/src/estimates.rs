//! /api/estimates compute: port of app.py _compute_estimates loop +
//! anchoring/session guards. Pure: caller injects nav/holdings/quotes/
//! themes/bk/beta rows and now_epoch (fixture-friendly, no I/O).
use crate::bond::*;
use crate::core;
use crate::fetchers::{sector_theme, short_industry, BkIndex, HoldingsPayload, Nav};
use crate::quotes::{market_of_holding, Quote};
use crate::timeutil::*;
use serde_json::{json, Map, Value};
use std::collections::HashMap;

pub fn frontend_market(code: &str) -> Option<&'static str> {
    let c = code.trim();
    if crate::quotes::is_digits(c, 6) { return Some("a"); }
    if crate::quotes::is_digits(c, 5) { return Some("hk"); }
    if c.chars().next().map(|ch| ch.is_ascii_alphabetic()).unwrap_or(false) {
        return Some("us");
    }
    None
}
pub fn market_session(market: &str, now_cn: DateTime) -> &'static str {
    let weekday = now_cn.date.weekday() < 5;
    let mins = now_cn.mins();
    match market {
        "a" => {
            if !weekday || is_cn_holiday(now_cn.date) { return "closed"; }
            if mins < 570 { "preopen" }
            else if mins < 690 { "trading" }
            else if mins < 780 { "lunch" }
            else if mins < 900 { "trading" }
            else { "closed" }
        }
        "hk" => {
            if !weekday { return "closed"; }
            if mins < 570 { "preopen" }
            else if mins < 720 { "trading" }
            else if is_hk_half_day(now_cn.date) { "closed" }
            else if mins < 780 { "lunch" }
            else if mins < 960 { "trading" }
            else { "closed" }
        }
        _ => {
            // us via ET
            let epoch = epoch_at(now_cn, 8);
            let now_et = et(epoch);
            if is_us_holiday(now_et.date) { return "closed"; }
            if now_et.date.weekday() < 5 {
                let emins = now_et.mins();
                let close = us_close_mins(now_et.date);
                if (240..570).contains(&emins) { return "pre"; }
                if emins >= 570 && emins < close { return "trading"; }
                if emins >= close && emins < 1200 { return "post"; }
            }
            "postext"
        }
    }
}
/// _hk_dominant: HK weight over half of the known-market disclosed
/// weight (count share when weights are all zero). Bonds/OTHER do
/// not vote; an A-dominant fund with an HK sleeve is unaffected by
/// the HK half-day afternoon closure.
pub fn hk_dominant(holdings: &[Holding]) -> bool {
    let (mut hk_w, mut total_w) = (0.0f64, 0.0f64);
    let (mut hk_c, mut total_c) = (0usize, 0usize);
    for h in holdings {
        let m = h.market.as_deref().unwrap_or("").trim().to_ascii_uppercase();
        let m = if ["A","HK","US","JP","KR","TW"].contains(&m.as_str()) {
            m
        } else {
            market_of_holding(&h.code).to_string()
        };
        if !["A","HK","US","JP","KR","TW"].contains(&m.as_str()) { continue; }
        total_w += h.weight;
        total_c += 1;
        if m == "HK" { hk_w += h.weight; hk_c += 1; }
    }
    if total_w > 0.0 { return hk_w * 2.0 > total_w; }
    total_c > 0 && hk_c * 2 > total_c
}
pub fn fund_session(now_cn: DateTime, holdings: &[Holding],
                    us_holiday: bool, cn_closed: bool) -> &'static str {
    if us_holiday || cn_closed { return "closed"; }
    let mut sessions: Vec<&'static str> = Vec::new();
    for h in holdings {
        if let Some(m) = frontend_market(&h.code) {
            let s = market_session(m, now_cn);
            if !sessions.contains(&s) { sessions.push(s); }
        }
    }
    for s in ["trading", "pre", "post", "postext", "lunch", "preopen"] {
        if sessions.contains(&s) { return s; }
    }
    "closed"
}
fn prev_cn_trading_day(d: Date) -> Date {
    let mut d = d.add(-1);
    while !is_cn_trading_day(d) { d = d.add(-1); }
    d
}
pub fn expected_nav_date(is_qdii: bool, is_mrf: bool, now_cn: DateTime) -> Date {
    let today = now_cn.date;
    let session_day = if today.weekday() < 5 { today }
        else { last_cn_trading_day(today) };
    if is_qdii || is_mrf { prev_cn_trading_day(session_day) } else { session_day }
}
#[allow(clippy::too_many_arguments)]
pub fn anchored_est_navs(nav: &Nav, est_pct: Option<f64>, est_pct_ext: f64,
                         show_ext: bool, is_qdii: bool, is_mrf: bool,
                         holdings: &[Holding], us_holiday: bool,
                         cn_closed: bool, now_cn: DateTime)
    -> (Option<f64>, Option<f64>) {
    let (dwjz, prev) = (nav.dwjz, nav.prev_dwjz);
    let mut est_nav = match (dwjz, est_pct) {
        (Some(d), Some(e)) if d != 0.0 => Some(d * (1.0 + e / 100.0)),
        _ => None,
    };
    let mut est_nav_ext = if show_ext {
        dwjz.filter(|d| *d != 0.0).map(|d| d * (1.0 + est_pct_ext / 100.0))
    } else { None };
    let published = nav.nav_date.as_deref()
        .map(|d| d >= expected_nav_date(is_qdii, is_mrf, now_cn).iso().as_str())
        .unwrap_or(false);
    let session = fund_session(now_cn, holdings, us_holiday, cn_closed);
    let live = !["closed", "preopen", "lunch"].contains(&session);
    if published && (!live || session == "pre") {
        if let (Some(p), Some(e)) = (prev, est_pct) {
            if p != 0.0 { est_nav = Some(p * (1.0 + e / 100.0)); }
        }
    }
    if show_ext && dwjz.map(|d| d != 0.0).unwrap_or(false) {
        if published && !live {
            if let Some(p) = prev.filter(|p| *p != 0.0) {
                est_nav_ext = Some(p * (1.0 + est_pct_ext / 100.0));
            }
        } else if !published && (is_qdii || is_mrf) {
            if let Some(en) = est_nav.filter(|v| *v != 0.0) {
                est_nav_ext = Some(en * (1.0 + est_pct_ext / 100.0));
            }
        }
    }
    (est_nav, est_nav_ext)
}
pub fn preopen_no_us(now_cn: DateTime, holdings: &[Holding]) -> bool {
    if now_cn.date.weekday() >= 5 { return false; }
    let mins = now_cn.mins();
    if mins >= 570 { return false; }
    let mut markets: Vec<String> = Vec::new();
    for h in holdings {
        let m = h.market.as_deref().unwrap_or("").trim().to_ascii_uppercase();
        let m = if ["JP","KR","TW","HK","US","A"].contains(&m.as_str()) { m }
            else { market_of_holding(&h.code).to_string() };
        if !markets.contains(&m) { markets.push(m); }
    }
    if markets.iter().any(|m| m == "US") { return false; }
    if mins >= 480 && markets.iter().any(|m| m == "JP" || m == "KR") {
        return false;
    }
    true
}
pub fn cn_closed_no_us(now_cn: DateTime, holdings: &[Holding]) -> bool {
    if is_cn_trading_day(now_cn.date) { return false; }
    !holdings.iter().any(|h| market_of_holding(&h.code) == "US")
}
pub fn us_holiday_fund(now_et: DateTime, holdings: &[Holding]) -> bool {
    is_us_holiday(now_et.date) && !holdings.is_empty()
        && holdings.iter().all(|h| market_of_holding(&h.code) == "US")
}
pub fn overseas_estimate_ok(coverage: f64, quoted_w: f64,
                            report_date: Option<&str>, today: Date)
    -> (bool, Option<&'static str>) {
    if coverage <= 0.0 {
        return (false, Some("暂无持仓数据，仅显示官方净值"));
    }
    if quoted_w < 0.5 * coverage {
        return (false, Some("行情不足，仅显示官方净值"));
    }
    if let Some(rd) = report_date {
        match Date::parse(rd) {
            Some(rd) => {
                if today.days() - rd.days() > 180 {
                    return (false, Some("持仓报告过旧，仅显示官方净值"));
                }
            }
            None => return (false, Some("持仓报告日期异常，仅显示官方净值")),
        }
    }
    (true, None)
}
pub fn is_feeder(fund_name: &str, holdings: &[Holding]) -> bool {
    fund_name.contains("ETF联接") || holdings.is_empty()
}
/// _live_est_pct over (weight, Option<change>) + theme half-blend.
pub fn live_est_pct(holdings: &[Holding], syms: &[Option<String>],
                    quotes: &HashMap<String, Quote>,
                    stock_position: Option<f64>,
                    theme_change: Option<f64>) -> (f64, f64) {
    let pairs: Vec<(f64, Option<f64>)> = holdings.iter().zip(syms.iter())
        .map(|(h, sym)| (h.weight,
            sym.as_ref().and_then(|s| quotes.get(s)).and_then(|q| q.change_pct)))
        .collect();
    let coverage: f64 = pairs.iter().map(|(w, _)| w).sum();
    // core::live_est_pct returns None when nothing quoted; Python returns
    // 0.0 in that case (est_pct starts 0, residual needs quoted_w>0).
    let est = core::live_est_pct(&pairs, stock_position, theme_change)
        .unwrap_or(0.0);
    (est, coverage)
}
pub fn quoted_weight(holdings: &[Holding], syms: &[Option<String>],
                     quotes: &HashMap<String, Quote>) -> f64 {
    let mut w = 0.0;
    for (h, sym) in holdings.iter().zip(syms.iter()) {
        if let Some(q) = sym.as_ref().and_then(|s| quotes.get(s)) {
            if q.change_pct.map(|c| c != 0.0).unwrap_or(false) { w += h.weight; }
        }
    }
    w
}
pub fn theme_norm_change(weights: &[(String, f64)],
                         changes: &HashMap<String, Option<f64>>) -> Option<f64> {
    let pairs: Vec<(f64, Option<f64>)> = weights.iter()
        .map(|(tid, w)| (*w, changes.get(tid).copied().flatten())).collect();
    core::theme_norm_change(&pairs)
}
pub fn fund_theme_weights(holdings: &[Holding],
                          main_map: &HashMap<String, String>)
    -> Vec<(String, f64)> {
    let mut totals: HashMap<String, f64> = HashMap::new();
    for h in holdings {
        if let Some(tid) = main_map.get(&h.code) {
            if h.weight != 0.0 {
                *totals.entry(tid.clone()).or_insert(0.0) += h.weight;
            }
        }
    }
    let mut out: Vec<(String, f64)> = totals.into_iter().collect();
    out.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap()
        .then(crate::fetchers::theme_order(&a.0)
            .cmp(&crate::fetchers::theme_order(&b.0))));
    out
}
pub fn sector_display_themes(weights: &[(String, f64)]) -> Vec<(String, f64)> {
    if weights.is_empty() || weights[0].1 < 5.0 { return Vec::new(); }
    let mut out = vec![weights[0].clone()];
    if weights.len() > 1 && weights[1].1 >= 5.0 { out.push(weights[1].clone()); }
    out
}

#[derive(Clone, Default)]
pub struct FundInput {
    pub id: i64, pub code: String, pub name: String, pub category: String,
    pub nav: Nav, pub hold: HoldingsPayload,
    pub syms: Vec<Option<String>>, pub stock_position: Option<f64>,
    pub ftype: Option<String>,
    pub feeder_index: Option<(Option<String>, Option<String>)>, // (name, secid)
    pub feeder_trends_chg: Option<f64>,
    pub feeder_trends_quote_time: Option<String>,
    pub bond_name: String, pub bond_benchmark: Option<String>,
    pub bond_holdings: Vec<Holding>,
    pub beta_row: Option<BetaRow>, pub bond_beta_row: Option<BetaRow>,
    pub theme_weights: Vec<(String, f64)>,
    pub sector_fuyao: Option<Value>,
}
pub struct EstimatesContext {
    pub quotes: HashMap<String, Quote>,
    pub industries: HashMap<String, Option<String>>,
    pub bk_by_code: HashMap<String, Option<BkIndex>>,
    pub quotes_stale: bool,
    pub now_epoch: i64,
}

fn holding_detail(h: &Holding, change: Option<f64>, change_ext: Option<f64>) -> Value {
    let mut m = Map::new();
    m.insert("code".into(), json!(h.code));
    m.insert("name".into(), json!(h.name));
    m.insert("weight".into(), json!(h.weight));
    if let Some(market) = &h.market {
        m.insert("market".into(), json!(market));
    }
    for (k, v) in &h.extra {
        if !["code", "name", "weight", "market", "change_pct", "change_pct_ext"]
            .contains(&k.as_str()) {
            m.insert(k.clone(), v.clone());
        }
    }
    m.insert("change_pct".into(),
        change.map(|c| json!(py_round(c, 2))).unwrap_or(Value::Null));
    m.insert("change_pct_ext".into(),
        change_ext.map(|c| json!(py_round(c, 2))).unwrap_or(Value::Null));
    Value::Object(m)
}

pub fn compute_fund(input: &FundInput, ctx: &EstimatesContext) -> Value {
    let now_cn = cn(ctx.now_epoch);
    let now_et = et(ctx.now_epoch);
    let holdings = &input.hold.holdings;
    let syms = &input.syms;
    let quotes = &ctx.quotes;
    let mut coverage = 0.0f64;
    let mut est_pct_ext = 0.0f64;
    let mut quote_time: Option<String> = None;
    let mut skipped: Vec<String> = Vec::new();
    let mut detail: Vec<Value> = Vec::new();
    let (mut has_us, mut has_ext) = (false, false);
    let (mut quoted_w_ext, mut wchg_ext) = (0.0f64, 0.0f64);
    for (h, sym) in holdings.iter().zip(syms.iter()) {
        coverage += h.weight;
        let q = sym.as_ref().and_then(|s| quotes.get(s));
        match q {
            Some(q) => {
                let chg_ext = q.change_pct_ext;
                let chg_used = if sym.as_deref().map(|s| s.starts_with("gb_")).unwrap_or(false) {
                    has_us = true;
                    if chg_ext.is_some() { has_ext = true; }
                    chg_ext.unwrap_or(q.change_pct.unwrap_or(0.0))
                } else { q.change_pct.unwrap_or(0.0) };
                est_pct_ext += h.weight * chg_used / 100.0;
                quoted_w_ext += h.weight;
                wchg_ext += h.weight * chg_used;
                if let Some(qt) = &q.quote_time {
                    let better = quote_time.as_ref()
                        .map(|cur| qt.replace('/', "-") > cur.replace('/', "-"))
                        .unwrap_or(true);
                    if better { quote_time = Some(qt.clone()); }
                }
                detail.push(holding_detail(h, q.change_pct, chg_ext));
            }
            None => {
                skipped.push(h.code.clone());
                detail.push(holding_detail(h, None, None));
            }
        }
    }
    let residual = core::residual_pct(input.stock_position, coverage);
    if residual > 0.0 && quoted_w_ext > 0.0 {
        est_pct_ext += residual * (wchg_ext / quoted_w_ext) / 100.0;
    }
    // theme half-blend change (top-3, bk is_today only)
    let top3: Vec<(String, f64)> = input.theme_weights.iter().take(3).cloned().collect();
    let mut theme_changes: HashMap<String, Option<f64>> = HashMap::new();
    for (tid, _) in &top3 {
        let chg = sector_theme(tid).and_then(|meta| {
            ctx.bk_by_code.get(meta.2).and_then(|v| v.as_ref())
                .filter(|bk| bk.is_today).and_then(|bk| bk.change_pct)
        });
        theme_changes.insert(tid.clone(), chg);
    }
    let theme_change = theme_norm_change(&top3, &theme_changes);
    let (mut est_pct_raw, _) = live_est_pct(holdings, syms, quotes,
        input.stock_position, theme_change);
    let mut est_pct: Option<f64> = Some(est_pct_raw);
    let us_holiday = us_holiday_fund(now_et, holdings);
    let cn_preopen = preopen_no_us(now_cn, holdings);
    let cn_closed = cn_closed_no_us(now_cn, holdings);
    // feeder
    let mut feeder_applied = false;
    if coverage == 0.0 && is_feeder(&input.name, holdings) {
        if let Some((index_name, secid)) = &input.feeder_index {
            let us_idx_holiday = secid.as_deref()
                .map(|s| ["105", "106", "107"].contains(&s.split('.').next().unwrap_or("")))
                .unwrap_or(false) && is_us_holiday(now_et.date);
            if secid.is_some() && !us_idx_holiday {
                let isym = crate::quotes::index_quote_symbol(secid.as_deref());
                let iq = isym.as_ref().and_then(|s| quotes.get(s));
                let (chg, fqt) = match iq.and_then(|q| q.change_pct.map(|c| (c, q.quote_time.clone()))) {
                    Some((c, qt)) => (Some(c), qt),
                    None => (input.feeder_trends_chg,
                             input.feeder_trends_quote_time.clone()),
                };
                if let Some(chg) = chg {
                    feeder_applied = true;
                    est_pct_raw = chg;
                    est_pct = Some(chg);
                    coverage = 100.0;
                    detail = vec![json!({
                        "code": secid.as_deref().unwrap_or("").split_once('.')
                            .map(|(_, c)| c).unwrap_or(""),
                        "name": index_name, "weight": 100.0,
                        "change_pct": py_round(chg, 2), "change_pct_ext": null })];
                    skipped = Vec::new();
                    quote_time = fqt;
                }
            }
        }
    }
    // bond proxy
    let mut bond_applied = false;
    let ftype0 = input.ftype.clone().unwrap_or_default();
    let mut bond_proxy_name: Option<&str> = None;
    let mut bond_proxy_code = "511260";
    if !feeder_applied && is_bond_proxy_ftype(Some(&ftype0)) {
        let bond_holdings: &[Holding] = if holdings.is_empty() {
            &input.bond_holdings
        } else { holdings };
        let progress = core::a_share_session_progress(
            now_cn.mins() as f64 + now_cn.sec as f64 / 60.0);
        if let Some(got) = bond_proxy_estimate(
            quoted_weight(holdings, syms, quotes), &ftype0, quotes,
            &input.bond_name, input.bond_benchmark.as_deref(),
            input.bond_beta_row.as_ref(), progress, Some(bond_holdings)) {
            bond_applied = true;
            bond_proxy_code = got.proxy_code;
            bond_proxy_name = Some(got.name);
            est_pct_raw = got.est;
            est_pct = Some(got.est);
            detail = vec![json!({
                "code": &got.symbol[2..], "name": got.name, "weight": 100.0,
                "change_pct": py_round(got.raw, 2), "change_pct_ext": null })];
            skipped = Vec::new();
            quote_time = quotes.get(got.symbol)
                .and_then(|q| q.quote_time.clone());
        }
    }
    // sector (coarse industry, then fine-theme override)
    let raw_coverage: f64 = holdings.iter().map(|h| h.weight).sum();
    let mut sector: Option<Value> = None;
    {
        let (mut sec_w, mut sec_num, mut sec_den):
            (HashMap<String, f64>, HashMap<String, f64>, HashMap<String, f64>) =
            (HashMap::new(), HashMap::new(), HashMap::new());
        for (h, sym) in holdings.iter().zip(syms.iter()) {
            let Some(ind) = ctx.industries.get(&h.code).and_then(|v| v.as_ref())
                else { continue };
            if h.weight == 0.0 { continue; }
            *sec_w.entry(ind.clone()).or_insert(0.0) += h.weight;
            if let Some(q) = sym.as_ref().and_then(|s| quotes.get(s)) {
                if let Some(c) = q.change_pct {
                    *sec_num.entry(ind.clone()).or_insert(0.0) += h.weight * c;
                    *sec_den.entry(ind.clone()).or_insert(0.0) += h.weight;
                }
            }
        }
        if !sec_w.is_empty() && raw_coverage > 0.0 {
            // Python max(sec_w, key=sec_w.get): first max in insertion order.
            // HashMap order differs; tie-break by first holding occurrence.
            let mut order: Vec<String> = Vec::new();
            for h in holdings {
                if let Some(ind) = ctx.industries.get(&h.code).and_then(|v| v.as_ref()) {
                    if sec_w.contains_key(ind) && !order.contains(ind) {
                        order.push(ind.clone());
                    }
                }
            }
            let main_ind = order.iter()
                .max_by(|a, b| sec_w[*a].partial_cmp(&sec_w[*b]).unwrap())
                .unwrap().clone();
            sector = Some(json!({
                "name": short_industry(&main_ind),
                "share_pct": py_round(sec_w[&main_ind], 1),
                "change_pct": sec_den.get(&main_ind).filter(|d| **d != 0.0)
                    .map(|d| py_round(sec_num[&main_ind] / d, 2)),
            }));
        } else if raw_coverage > 0.0 {
            sector = input.sector_fuyao.clone();
        }
        if cn_closed {
            if let Some(s) = sector.as_mut() {
                if let Some(obj) = s.as_object_mut() {
                    obj.insert("change_pct".into(), Value::Null);
                }
            }
        }
        let disp = sector_display_themes(&input.theme_weights);
        if !disp.is_empty() {
            let mut themes = Vec::new();
            for (tid, wt) in &disp {
                if let Some(meta) = sector_theme(tid) {
                    let idx = ctx.bk_by_code.get(meta.2).and_then(|v| v.as_ref());
                    let chg = idx.filter(|bk| bk.is_today && !cn_closed)
                        .and_then(|bk| bk.change_pct);
                    themes.push(json!({
                        "theme_id": tid, "name": meta.1,
                        "share_pct": py_round(*wt, 1), "change_pct": chg,
                        "bk_code": meta.2, "kind": meta.3 }));
                }
            }
            if !themes.is_empty() {
                sector = Some(json!({
                    "name": themes[0]["name"], "share_pct": themes[0]["share_pct"],
                    "change_pct": themes[0]["change_pct"],
                    "themes": themes, "source": "theme" }));
            }
        }
    }
    if cn_preopen || us_holiday || cn_closed {
        est_pct = None;
    }
    let mut degraded_reason: Option<&str> = None;
    if est_pct.is_some() && input.hold.source.as_deref() == Some("overseas")
        && !feeder_applied && !bond_applied {
        let (ok, reason) = overseas_estimate_ok(coverage, quoted_w_ext,
            input.hold.report_date.as_deref(), now_cn.date);
        degraded_reason = reason;
        if !ok { est_pct = None; }
    }
    let show_ext = has_us && has_ext && degraded_reason.is_none();
    let ftype = input.ftype.clone();
    let is_qdii = ftype.as_deref().map(|t| t.contains("QDII")).unwrap_or(false)
        || input.name.contains("QDII");
    let is_mrf = ftype.as_deref() == Some("香港互认基金")
        || input.code.starts_with("968") || input.code.starts_with("969");
    let no_stock_holdings = coverage == 0.0 && !feeder_applied && !bond_applied;
    let warming = no_stock_holdings && input.nav.dwjz.is_none() && !is_mrf
        && !ftype.as_deref().unwrap_or("").contains("货币")
        && !is_bond_proxy_ftype(ftype.as_deref());
    if warming { est_pct = None; }
    let mut beta_applied = false;
    if let Some(e) = est_pct {
        if !feeder_applied && !bond_applied && !no_stock_holdings && !is_mrf {
            let cal = apply_beta(e, input.beta_row.as_ref());
            if cal != e {
                beta_applied = true;
                est_pct = Some(cal);
            }
        }
    }
    let _ = est_pct_raw;
    let (est_nav, est_nav_ext) = anchored_est_navs(&input.nav, est_pct,
        est_pct_ext, show_ext, is_qdii, is_mrf, holdings,
        us_holiday, cn_closed, now_cn);
    let beta_field: Value = if bond_applied && est_pct.is_some()
        && bond_beta_matches(input.bond_beta_row.as_ref(), bond_proxy_code) {
        input.bond_beta_row.as_ref().and_then(|r| r.beta)
            .map(|b| json!(py_round(b, 3))).unwrap_or(Value::Null)
    } else if beta_applied {
        input.beta_row.as_ref().and_then(|r| r.beta)
            .map(|b| json!(py_round(b, 3))).unwrap_or(Value::Null)
    } else { Value::Null };
    json!({
        "id": input.id, "fund_code": input.code, "fund_name": input.name,
        "category": input.category,
        "fund_type": ftype, "is_qdii": is_qdii, "is_mrf": is_mrf,
        "bond_est": bond_applied,
        "no_stock_holdings": no_stock_holdings && !warming,
        "warming": warming,
        "bond_proxy_name": if bond_applied { json!(bond_proxy_name) } else { Value::Null },
        "us_holiday": us_holiday, "cn_preopen": cn_preopen, "cn_closed": cn_closed,
        "nav_date": input.nav.nav_date, "dwjz": input.nav.dwjz,
        "jzzzl": input.nav.jzzzl,
        "prev_nav_date": input.nav.prev_nav_date, "prev_dwjz": input.nav.prev_dwjz,
        "prev_jzzzl": input.nav.prev_jzzzl,
        "est_nav": est_nav.filter(|v| *v != 0.0).map(|v| py_round(v, 4)),
        "est_change_pct": est_pct.map(|e| py_round(e, 2)),
        "credibility": if bond_applied {
                bond_credibility(input.bond_beta_row.as_ref())
            } else if !(feeder_applied || no_stock_holdings || is_mrf) {
                credibility(input.beta_row.as_ref())
            } else { None },
        "beta": beta_field,
        "est_nav_ext": est_nav_ext.filter(|v| *v != 0.0).map(|v| py_round(v, 4)),
        "est_change_pct_ext": if show_ext { json!(py_round(est_pct_ext, 2)) } else { Value::Null },
        "coverage_pct": py_round(coverage, 2),
        "stock_position_pct": input.stock_position.map(|s| py_round(s, 2)),
        "residual_pct": py_round(core::residual_pct(input.stock_position, raw_coverage), 2),
        "report_label": input.hold.report_label,
        "report_date": input.hold.report_date,
        "holdings_source": input.hold.source,
        "degraded_reason": degraded_reason,
        "quote_time": quote_time,
        "stale": if no_stock_holdings { false }
            else { input.nav.stale || input.hold.stale || ctx.quotes_stale },
        "skipped_holdings": skipped, "holdings": detail,
        "sector": sector,
    })
}

pub fn compute_estimates(inputs: &[FundInput], ctx: &EstimatesContext,
                         categories: Vec<String>, refresh_seconds: i64) -> Value {
    json!({
        "funds": inputs.iter().map(|i| compute_fund(i, ctx)).collect::<Vec<_>>(),
        "categories": categories,
        "refresh_seconds": refresh_seconds,
        "version": "v3.6.0",
        "disclaimer": "自算估值，仅供参考，以基金公司公布净值为准",
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn ctx(now: i64, quotes: HashMap<String, Quote>) -> EstimatesContext {
        EstimatesContext { quotes, industries: HashMap::new(),
            bk_by_code: HashMap::new(), quotes_stale: false, now_epoch: now }
    }
    fn epoch_cn(y: i64, mo: u32, d: u32, h: u32, mi: u32) -> i64 {
        epoch_at(DateTime { date: Date { y, m: mo, d }, hour: h, min: mi, sec: 0 }, 8)
    }
    #[test]
    fn hk_half_day_session_and_dominant() {
        let at = |y, mo, d, h, mi| cn(epoch_cn(y, mo, d, h, mi));
        // Half day 2026-12-24: HK trading to 12:00, closed after
        // (no lunch, no afternoon); A unaffected.
        assert_eq!(market_session("hk", at(2026,12,24,11,59)), "trading");
        assert_eq!(market_session("hk", at(2026,12,24,12,0)), "closed");
        assert_eq!(market_session("hk", at(2026,12,24,13,0)), "closed");
        assert_eq!(market_session("a", at(2026,12,24,12,0)), "lunch");
        assert_eq!(market_session("a", at(2026,12,24,13,0)), "trading");
        // Normal day: HK lunch then afternoon trading.
        assert_eq!(market_session("hk", at(2026,12,23,12,30)), "lunch");
        assert_eq!(market_session("hk", at(2026,12,23,13,0)), "trading");
        // Other half days: 2026-12-31, 2027-02-05 (Lunar New Year eve).
        assert_eq!(market_session("hk", at(2026,12,31,14,0)), "closed");
        assert_eq!(market_session("hk", at(2027,2,5,14,0)), "closed");
        // Dominant = HK over half the disclosed known-market weight.
        assert!(hk_dominant(&[Holding::new("00700", "腾讯", 50.0)]));
        assert!(hk_dominant(&[Holding::new("00700", "腾讯", 60.0),
                              Holding::new("600519", "茅台", 40.0)]));
        assert!(!hk_dominant(&[Holding::new("00700", "腾讯", 40.0),
                               Holding::new("600519", "茅台", 60.0)]));
        assert!(!hk_dominant(&[Holding::new("600519", "茅台", 50.0)]));
        assert!(!hk_dominant(&[]));
    }
    #[test]
    fn qdii_anchor_and_ext() {
        // QDII US fund, NAV published for expected date, CN evening US pre:
        // est_nav re-anchors on prev NAV.
        let mut input = FundInput {
            id: 1, code: "000001".into(), name: "某某QDII".into(),
            nav: Nav { nav_date: Some("2026-12-22".into()), dwjz: Some(2.0),
                jzzzl: Some(1.0), prev_nav_date: Some("2026-12-21".into()),
                prev_dwjz: Some(1.98), prev_jzzzl: Some(0.5), stale: false },
            ftype: Some("QDII-混合偏股".into()),
            ..Default::default()
        };
        input.hold.holdings = vec![Holding::new("NVDA", "英伟达", 50.0)];
        input.syms = vec![Some("gb_nvda".into())];
        let mut quotes = HashMap::new();
        quotes.insert("gb_nvda".into(), Quote {
            change_pct: Some(2.0), change_pct_ext: Some(3.0),
            quote_time: Some("2026-12-24 05:00:00".into()), ..Default::default() });
        // 2026-12-24 20:00 CN = 07:00 ET pre-market; expected QDII NAV date
        // = prev CN trading day = 2026-12-23; nav_date 12-22 < expected ->
        // unpublished: est_nav on dwjz, ext anchored on est_nav.
        let out = compute_fund(&input, &ctx(epoch_cn(2026,12,24,20,0), quotes.clone()));
        assert_eq!(out["est_change_pct"], 1.0);
        assert_eq!(out["est_nav"], 2.02);
        assert_eq!(out["est_change_pct_ext"], 1.5);
        // ext = est_nav*(1+1.5%) = 2.0503
        assert_eq!(out["est_nav_ext"], 2.0503);
        // published case: nav_date = 2026-12-23 (expected), session pre ->
        // main re-anchors prev, ext stays dwjz anchor (published+live)
        input.nav.nav_date = Some("2026-12-23".into());
        let out2 = compute_fund(&input, &ctx(epoch_cn(2026,12,24,20,0), quotes));
        assert_eq!(out2["est_nav"], 1.9998); // 1.98*1.01
        assert_eq!(out2["est_nav_ext"], 2.03); // 2.0*1.015
    }
    #[test]
    fn warming_and_closed() {
        let input = FundInput { id: 2, code: "000002".into(),
            name: "新基金".into(), ..Default::default() };
        // weekday trading hours, no nav/holdings -> warming
        let out = compute_fund(&input, &ctx(epoch_cn(2026,12,24,10,0), HashMap::new()));
        assert_eq!(out["warming"], true);
        assert_eq!(out["no_stock_holdings"], false);
        assert!(out["est_change_pct"].is_null());
        // preopen A fund -> est None, cn_preopen true
        let mut a = FundInput { id: 3, code: "000003".into(), name: "A基金".into(),
            nav: Nav { dwjz: Some(1.0), ..Default::default() }, ..Default::default() };
        a.hold.holdings = vec![Holding::new("600519", "茅台", 10.0)];
        a.syms = vec![Some("sh600519".into())];
        let mut quotes = HashMap::new();
        quotes.insert("sh600519".into(), Quote::simple(1.0, Some("2026-12-23 15:00:00")));
        let out2 = compute_fund(&a, &ctx(epoch_cn(2026,12,24,9,0), quotes));
        assert_eq!(out2["cn_preopen"], true);
        assert!(out2["est_change_pct"].is_null());
    }
}
