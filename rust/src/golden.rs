//! Golden-fixture runner: `fund-valuation-rs golden <fixture.json>`.
//! Pure compute only — no DB, no upstream. The same fixture is fed to the
//! Python reference by scripts/golden_compare.py (temp DB + monkeypatched
//! fetch boundaries, fixed clock) and diffed per fund per field.
use crate::bond::{BetaRow, Holding};
use crate::curve::{compute_series, SeriesContext, SeriesFundInput};
use crate::estimates::{compute_estimates, EstimatesContext, FundInput};
use crate::fetchers::{BkIndex, HoldingsPayload, Nav, Trends};
use crate::quotes::Quote;
use serde_json::{json, Map, Value};
use std::collections::HashMap;

fn s(v: Option<&Value>) -> Option<String> {
    v.and_then(|x| x.as_str()).map(|x| x.to_string())
}
fn f(v: Option<&Value>) -> Option<f64> { v.and_then(|x| x.as_f64()) }
fn b(v: Option<&Value>) -> bool { v.and_then(|x| x.as_bool()).unwrap_or(false) }
fn holdings(v: Option<&Value>) -> Vec<Holding> {
    v.and_then(|x| x.as_array()).map(|a| a.iter()
        .filter_map(|h| serde_json::from_value(h.clone()).ok()).collect())
        .unwrap_or_default()
}
fn beta(v: Option<&Value>) -> Option<BetaRow> {
    let v = v.filter(|x| x.is_object())?;
    Some(BetaRow {
        alpha: f(v.get("alpha")), beta: f(v.get("beta")),
        n: v.get("n").and_then(|x| x.as_i64()).unwrap_or(0),
        mae_raw: f(v.get("mae_raw")), mae_cal: f(v.get("mae_cal")),
        proxy_code: s(v.get("proxy_code")),
    })
}
fn feeder(v: Option<&Value>) -> Option<(Option<String>, Option<String>)> {
    let v = v.filter(|x| x.is_object())?;
    Some((s(v.get("index_name")), s(v.get("secid"))))
}
fn pairs(v: Option<&Value>) -> Vec<(i64, f64)> {
    v.and_then(|x| x.as_array()).map(|a| a.iter().filter_map(|p| {
        Some((p.get(0)?.as_i64()?, p.get(1)?.as_f64()?))
    }).collect()).unwrap_or_default()
}
fn theme_weights(v: Option<&Value>) -> Vec<(String, f64)> {
    v.and_then(|x| x.as_array()).map(|a| a.iter().filter_map(|p| {
        Some((p.get(0)?.as_str()?.to_string(), p.get(1)?.as_f64()?))
    }).collect()).unwrap_or_default()
}
fn syms(v: Option<&Value>) -> Vec<Option<String>> {
    v.and_then(|x| x.as_array()).map(|a| a.iter()
        .map(|x| x.as_str().map(|y| y.to_string())).collect())
        .unwrap_or_default()
}
fn quote(v: &Value) -> Quote {
    Quote {
        name: s(v.get("name")), prev_close: f(v.get("prev_close")),
        current: f(v.get("current")), change_pct: f(v.get("change_pct")),
        current_ext: f(v.get("current_ext")),
        change_pct_ext: f(v.get("change_pct_ext")),
        quote_time: s(v.get("quote_time")),
    }
}
fn trends(v: Option<&Value>) -> Option<Trends> {
    let v = v.filter(|x| x.is_object())?;
    Some(Trends { pre_close: f(v.get("pre_close")),
                  points: pairs(v.get("points")) })
}
fn bk(v: Option<&Value>) -> Option<BkIndex> {
    let v = v.filter(|x| x.is_object())?;
    Some(BkIndex {
        date: s(v.get("date")).unwrap_or_default(),
        change_pct: f(v.get("change_pct")),
        streak: v.get("streak").and_then(|x| x.as_i64()).unwrap_or(0),
        is_today: b(v.get("is_today")),
    })
}

pub fn run(path: &str) -> Result<String, String> {
    let text = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    let fixture: Value = serde_json::from_str(&text).map_err(|e| e.to_string())?;
    let mut out = Map::new();
    let scenarios = fixture.get("scenarios").and_then(|v| v.as_array())
        .ok_or("fixture.scenarios missing")?;
    for sc in scenarios {
        let name = s(sc.get("name")).unwrap_or_default();
        let now = sc.get("now_epoch").and_then(|v| v.as_i64())
            .ok_or("scenario.now_epoch missing")?;
        let quotes: HashMap<String, Quote> = sc.get("quotes")
            .and_then(|v| v.as_object()).map(|o| o.iter()
                .map(|(k, v)| (k.clone(), quote(v))).collect())
            .unwrap_or_default();
        let industries: HashMap<String, Option<String>> = sc.get("industries")
            .and_then(|v| v.as_object()).map(|o| o.iter()
                .map(|(k, v)| (k.clone(), v.as_str().map(|x| x.to_string())))
                .collect()).unwrap_or_default();
        let bk_by_code: HashMap<String, Option<BkIndex>> = sc.get("bk_by_code")
            .and_then(|v| v.as_object()).map(|o| o.iter()
                .map(|(k, v)| (k.clone(), bk(Some(v)))).collect())
            .unwrap_or_default();
        let trends_by_code: HashMap<String, Option<Trends>> =
            sc.get("trends_by_code").and_then(|v| v.as_object())
                .map(|o| o.iter().map(|(k, v)| (k.clone(), trends(Some(v))))
                    .collect()).unwrap_or_default();
        let index_trends: HashMap<String, Option<Trends>> =
            sc.get("index_trends").and_then(|v| v.as_object())
                .map(|o| o.iter().map(|(k, v)| (k.clone(), trends(Some(v))))
                    .collect()).unwrap_or_default();
        let mut fund_inputs: Vec<FundInput> = Vec::new();
        let mut series_inputs: Vec<SeriesFundInput> = Vec::new();
        for fund in sc.get("funds").and_then(|v| v.as_array())
            .cloned().unwrap_or_default() {
            let nav_v = fund.get("nav").cloned().unwrap_or(json!({}));
            let hold_v = fund.get("hold").cloned().unwrap_or(json!({}));
            let input = FundInput {
                id: fund.get("id").and_then(|v| v.as_i64()).unwrap_or(0),
                code: s(fund.get("code")).unwrap_or_default(),
                name: s(fund.get("name")).unwrap_or_default(),
                category: s(fund.get("category")).unwrap_or_default(),
                nav: Nav {
                    nav_date: s(nav_v.get("nav_date")), dwjz: f(nav_v.get("dwjz")),
                    jzzzl: f(nav_v.get("jzzzl")),
                    prev_nav_date: s(nav_v.get("prev_nav_date")),
                    prev_dwjz: f(nav_v.get("prev_dwjz")),
                    prev_jzzzl: f(nav_v.get("prev_jzzzl")),
                    stale: b(nav_v.get("stale")),
                },
                hold: HoldingsPayload {
                    holdings: holdings(hold_v.get("holdings")),
                    report_label: s(hold_v.get("report_label")),
                    report_date: s(hold_v.get("report_date")),
                    source: s(hold_v.get("source")),
                    stale: b(hold_v.get("stale")),
                },
                syms: syms(fund.get("syms")),
                stock_position: f(fund.get("stock_position")),
                ftype: s(fund.get("ftype")),
                feeder_index: feeder(fund.get("feeder_index")),
                feeder_trends_chg: f(fund.get("feeder_trends_chg")),
                feeder_trends_quote_time: s(fund.get("feeder_trends_quote_time")),
                bond_name: s(fund.get("bond_name"))
                    .unwrap_or_else(|| s(fund.get("name")).unwrap_or_default()),
                bond_benchmark: s(fund.get("bond_benchmark")),
                bond_holdings: holdings(fund.get("bond_holdings")),
                beta_row: beta(fund.get("beta_row")),
                bond_beta_row: beta(fund.get("bond_beta_row")),
                theme_weights: theme_weights(fund.get("theme_weights")),
                sector_fuyao: fund.get("sector_fuyao").cloned()
                    .filter(|v| !v.is_null()),
            };
            let sv = fund.get("series").cloned().unwrap_or(json!({}));
            let get = |k: &str| sv.get(k).or_else(|| fund.get(k));
            series_inputs.push(SeriesFundInput {
                code: input.code.clone(), name: input.name.clone(),
                holdings: holdings(sv.get("holdings")
                    .or_else(|| hold_v.get("holdings"))),
                syms: syms(get("syms")),
                stock_position: f(get("stock_position")),
                ftype: s(get("ftype")),
                feeder_index: feeder(get("feeder_index")),
                bond_name: s(get("bond_name")).unwrap_or_else(|| input.name.clone()),
                bond_benchmark: s(get("bond_benchmark")),
                bond_holdings: holdings(get("bond_holdings")),
                beta_row: beta(get("beta_row")),
                bond_beta_row: beta(get("bond_beta_row")),
                theme_weights: theme_weights(get("theme_weights")),
                own_points: pairs(sv.get("own_points")),
                est_history: pairs(sv.get("est_history")),
                failed: b(sv.get("failed")),
            });
            fund_inputs.push(input);
        }
        let categories: Vec<String> = sc.get("categories")
            .and_then(|v| v.as_array()).map(|a| a.iter()
                .filter_map(|x| x.as_str().map(|y| y.to_string())).collect())
            .unwrap_or_default();
        let refresh = sc.get("refresh_seconds")
            .and_then(|v| v.as_i64()).unwrap_or(60);
        let est_ctx = EstimatesContext {
            quotes: quotes.clone(), industries, bk_by_code: bk_by_code.clone(),
            quotes_stale: b(sc.get("quotes_stale")), now_epoch: now,
        };
        let estimates = compute_estimates(&fund_inputs, &est_ctx,
                                          categories, refresh);
        let series_ctx = SeriesContext {
            trends_by_code, index_trends, quotes, bk_by_code,
            now_epoch: now,
        };
        let series = compute_series(&series_inputs, &series_ctx);
        out.insert(name, json!({"estimates": estimates,
                                "series": Value::Object(series)}));
    }
    Ok(Value::Object(out).to_string())
}
