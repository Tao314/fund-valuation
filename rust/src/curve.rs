//! Curve merge: port of _fund_curve/_index_curve/_usable_trends_payload/
//! _merge_own_points/_compute_series assembly. Pure given trends/quotes/own.
use crate::bond::*;
use crate::core;
use crate::estimates::*;
use crate::fetchers::{BkIndex, Trends};
use crate::quotes::{index_quote_symbol, Quote};
use crate::timeutil::*;
use serde_json::{json, Map, Value};
use std::collections::HashMap;

pub fn fund_curve(holdings: &[Holding],
                  trends_by_code: &HashMap<String, Option<Trends>>,
                  start_ts: i64, residual_pct: f64) -> Vec<(i64, f64)> {
    let mut per_stock: Vec<(f64, Vec<(i64, f64)>)> = Vec::new();
    for h in holdings {
        if h.weight == 0.0 { continue; }
        let Some(tr) = trends_by_code.get(&h.code).and_then(|v| v.as_ref())
            else { continue };
        let Some(pre) = tr.pre_close.filter(|p| *p != 0.0) else { continue };
        let pts: Vec<(i64, f64)> = tr.points.iter()
            .filter(|(ts, _)| *ts >= start_ts)
            .map(|(ts, close)| (*ts, (close - pre) / pre * 100.0)).collect();
        if !pts.is_empty() { per_stock.push((h.weight, pts)); }
    }
    if per_stock.is_empty() { return Vec::new(); }
    let mut grid: Vec<i64> = per_stock.iter()
        .flat_map(|(_, pts)| pts.iter().map(|(ts, _)| *ts)).collect();
    grid.sort(); grid.dedup();
    let mut idx = vec![0usize; per_stock.len()];
    let mut last: Vec<Option<f64>> = vec![None; per_stock.len()];
    let mut buckets: std::collections::BTreeMap<i64, f64> = Default::default();
    for ts in grid {
        let (mut total, mut any) = (0.0, false);
        let (mut wchg, mut quoted_w) = (0.0, 0.0);
        for i in 0..per_stock.len() {
            let (w, pts) = &per_stock[i];
            while idx[i] < pts.len() && pts[idx[i]].0 <= ts {
                last[i] = Some(pts[idx[i]].1);
                idx[i] += 1;
            }
            if let Some(v) = last[i] {
                total += w * v / 100.0;
                wchg += w * v;
                quoted_w += w;
                any = true;
            }
        }
        if any && residual_pct > 0.0 && quoted_w > 0.0 {
            total += residual_pct * (wchg / quoted_w) / 100.0;
        }
        if any {
            buckets.insert((ts.div_euclid(300)) * 300, py_round(total, 2));
        }
    }
    buckets.into_iter().collect()
}
pub fn index_curve(tr: Option<&Trends>, start_ts: i64) -> Vec<(i64, f64)> {
    let Some(tr) = tr else { return Vec::new() };
    let Some(pre) = tr.pre_close.filter(|p| *p != 0.0) else { return Vec::new() };
    let mut buckets: std::collections::BTreeMap<i64, f64> = Default::default();
    for (ts, close) in &tr.points {
        if *ts >= start_ts {
            buckets.insert(ts.div_euclid(300) * 300,
                py_round((close - pre) / pre * 100.0, 2));
        }
    }
    buckets.into_iter().collect()
}
pub fn index_latest_chg(tr: Option<&Trends>) -> Option<f64> {
    let tr = tr?;
    let pre = tr.pre_close.filter(|p| *p != 0.0)?;
    let last = tr.points.last()?;
    Some((last.1 - pre) / pre * 100.0)
}
/// _usable_trends_payload cleaning (pre-open template / future / lunch).
pub fn usable_trends_payload(secid: &str, date_str: &str,
                             payload: Option<Trends>,
                             fetched_at: Option<f64>, now_ts: i64)
    -> Option<Trends> {
    let payload = payload?;
    if payload.points.is_empty() { return None; }
    let prefix = secid.split('.').next().unwrap_or("");
    if let Some(fetched) = fetched_at {
        if ["0", "1", "2", "116"].contains(&prefix) {
            let fetched_cn = cn(fetched as i64);
            if fetched_cn.date.iso() == date_str
                && fetched_cn.date.weekday() < 5 && fetched_cn.mins() < 570 {
                return None;
            }
        }
    }
    let mut points = Vec::new();
    for (ts, close) in payload.points {
        if ts > now_ts + 120 { continue; }
        if ["0", "1", "2", "116", "176"].contains(&prefix) {
            let mins = cn(ts).mins();
            if prefix == "116" {
                if mins > 720 && mins < 780 { continue; }
                // HK half day: no afternoon session, points after
                // the 12:00 close are forward-fill -- drop them.
                if mins > 720 && is_hk_half_day(cn(ts).date) { continue; }
            } else if prefix == "176" {
                if mins > 630 && mins < 690 { continue; }
            } else if mins > 690 && mins < 780 { continue; }
        }
        points.push((ts, close));
    }
    if points.is_empty() { return None; }
    points.sort_by_key(|p| p.0);
    Some(Trends { pre_close: payload.pre_close, points })
}
pub fn series_window_start(now_cn: DateTime) -> i64 {
    let mut day = DateTime { date: now_cn.date, hour: 0, min: 0, sec: 0 };
    if !(day.date.weekday() < 5 && now_cn.mins() >= 570) {
        day.date = day.date.add(-1);
        while day.date.weekday() >= 5 { day.date = day.date.add(-1); }
    }
    epoch_at(day, 8)
}

#[derive(Clone, Default)]
pub struct SeriesFundInput {
    pub code: String, pub name: String, pub holdings: Vec<Holding>,
    pub syms: Vec<Option<String>>, pub stock_position: Option<f64>,
    pub ftype: Option<String>,
    pub feeder_index: Option<(Option<String>, Option<String>)>,
    pub bond_name: String, pub bond_benchmark: Option<String>,
    pub bond_holdings: Vec<Holding>,
    pub beta_row: Option<BetaRow>, pub bond_beta_row: Option<BetaRow>,
    pub theme_weights: Vec<(String, f64)>,
    pub own_points: Vec<(i64, f64)>,
    pub est_history: Vec<(i64, f64)>, // legacy fallback rows (ts>=start)
    pub failed: bool,
}
pub struct SeriesContext {
    pub trends_by_code: HashMap<String, Option<Trends>>,
    pub index_trends: HashMap<String, Option<Trends>>, // by secid
    pub quotes: HashMap<String, Quote>,
    pub bk_by_code: HashMap<String, Option<BkIndex>>,
    pub now_epoch: i64,
}

/// _compute_series assembly (pass1+pass2) given fetched trends/quotes.
/// Returns {code: [[ts,pct],...]}; failed fund -> None value (caller keeps
/// previous cache), mirroring Python.
pub fn compute_series(inputs: &[SeriesFundInput], ctx: &SeriesContext)
    -> Map<String, Value> {
    let now_cn = cn(ctx.now_epoch);
    let now_et = et(ctx.now_epoch);
    let us_holiday_today = is_us_holiday(now_et.date);
    let start_ts = series_window_start(now_cn);
    let mut series = Map::new();
    for input in inputs {
        let code = &input.code;
        if input.failed {
            series.insert(code.clone(), Value::Null);
            continue;
        }
        let holdings = &input.holdings;
        if us_holiday_fund(now_et, holdings)
            || cn_closed_no_us(now_cn, holdings)
            || preopen_no_us(now_cn, holdings) {
            series.insert(code.clone(), json!([]));
            continue;
        }
        let raw_cov: f64 = holdings.iter().map(|h| h.weight).sum();
        let raw_pts = fund_curve(holdings, &ctx.trends_by_code, start_ts,
            core::residual_pct(input.stock_position, raw_cov));
        let holdings_curve = !raw_pts.is_empty();
        // feeder/bond candidacy mirrors pass1: feeder only when no
        // holdings curve and _is_feeder; bond proxy evaluated for
        // feeder/bond candidate funds with bond ftype (ftype_codes).
        let feeder_candidate = !holdings_curve && is_feeder(&input.name, holdings);
        let mut feeder_secid: Option<String> = None;
        let mut skip_fallback = false;
        if feeder_candidate {
            if let Some((_, Some(secid))) = &input.feeder_index {
                if ["105", "106", "107"].contains(&secid.split('.').next().unwrap_or(""))
                    && us_holiday_today {
                    skip_fallback = true;
                } else {
                    feeder_secid = Some(secid.clone());
                }
            }
        }
        let bond_candidate = (feeder_candidate || !holdings_curve)
            && is_bond_proxy_ftype(input.ftype.as_deref());
        // Python: bond_proxy built for ftype_codes (bond_codes|feeder_codes)
        // with bond ftype regardless of holdings curve; bond_codes are
        // no-curve non-feeder funds. A bond fund WITH holdings curve is
        // not in ftype_codes, so no bond final point either.
        let bond_proxy: Option<(&'static str, &'static str, &'static str, &'static str)> =
            if bond_candidate {
                let c = bond_proxy_code_for(&input.bond_name,
                    input.bond_benchmark.as_deref(),
                    input.ftype.as_deref().unwrap_or(""),
                    Some(&input.bond_holdings));
                let cat = proxy_catalog(c).unwrap();
                Some((c, cat.0, cat.1, cat.2))
            } else { None };
        let quoted_w = quoted_weight(holdings, &input.syms, &ctx.quotes);
        let mut pts: Vec<(i64, f64)> = Vec::new();
        let mut bond_curve = false;
        let mut pts_is_raw = false;
        if let Some(secid) = &feeder_secid {
            pts = index_curve(ctx.index_trends.get(secid).and_then(|v| v.as_ref()),
                start_ts);
        }
        if pts.is_empty() {
            if let Some((pcode, psecd, _, _)) = bond_proxy {
                if quoted_w == 0.0 {
                    let mut code_used = pcode;
                    pts = index_curve(
                        ctx.index_trends.get(psecd).and_then(|v| v.as_ref()),
                        start_ts);
                    if pts.is_empty() {
                        if let Some(fb) = proxy_fallback(pcode) {
                            code_used = fb;
                            let fb_secid = proxy_catalog(fb).unwrap().0;
                            pts = index_curve(ctx.index_trends.get(fb_secid)
                                .and_then(|v| v.as_ref()), start_ts);
                        }
                    }
                    if !pts.is_empty() {
                        bond_curve = true;
                        let row = if bond_beta_matches(
                            input.bond_beta_row.as_ref(), code_used) {
                            input.bond_beta_row.as_ref()
                        } else { None };
                        pts = pts.iter().map(|(ts, v)| {
                            let progress = core::a_share_session_progress(
                                cn(*ts).mins() as f64 + cn(*ts).sec as f64 / 60.0);
                            (*ts, py_round(apply_bond_beta(
                                core::clamp_bond_proxy_change(code_used, *v),
                                row, progress), 2))
                        }).collect();
                    }
                }
            }
        }
        if pts.is_empty() {
            pts = raw_pts.clone();
            pts_is_raw = true;
        }
        let own: Vec<(i64, f64)> = if skip_fallback { Vec::new() }
            else { input.own_points.clone() };
        if pts.is_empty() && own.is_empty() && !skip_fallback {
            let mut buckets: std::collections::BTreeMap<i64, f64> = Default::default();
            for (ts, pct) in &input.est_history {
                buckets.insert(ts.div_euclid(300) * 300, *pct);
            }
            pts = buckets.into_iter().collect();
            pts_is_raw = false;
        }
        if !pts.is_empty() || !own.is_empty() {
            // theme change for final point
            let top3: Vec<(String, f64)> =
                input.theme_weights.iter().take(3).cloned().collect();
            let mut changes: HashMap<String, Option<f64>> = HashMap::new();
            for (tid, _) in &top3 {
                let chg = crate::fetchers::sector_theme(tid).and_then(|meta| {
                    ctx.bk_by_code.get(meta.2).and_then(|v| v.as_ref())
                        .filter(|bk| bk.is_today).and_then(|bk| bk.change_pct)
                });
                changes.insert(tid.clone(), chg);
            }
            let theme_change = theme_norm_change(&top3, &changes);
            let (mut est_pct, coverage) = live_est_pct(holdings, &input.syms,
                &ctx.quotes, input.stock_position, theme_change);
            let mut feeder_final = false;
            if coverage == 0.0 && is_feeder(&input.name, holdings) {
                let isym = index_quote_symbol(feeder_secid.as_deref());
                let iq = isym.as_ref().and_then(|s| ctx.quotes.get(s));
                let chg = iq.and_then(|q| q.change_pct).or_else(|| {
                    feeder_secid.as_ref().and_then(|secid| index_latest_chg(
                        ctx.index_trends.get(secid).and_then(|v| v.as_ref())))
                });
                if let Some(chg) = chg {
                    est_pct = chg;
                    feeder_final = true;
                }
            }
            let mut bond_final = false;
            if !feeder_final && bond_proxy.is_some() && quoted_w == 0.0 {
                let progress = core::a_share_session_progress(
                    now_cn.mins() as f64 + now_cn.sec as f64 / 60.0);
                let got = bond_proxy_estimate(0.0,
                    input.ftype.as_deref().unwrap_or(""), &ctx.quotes,
                    &input.bond_name, input.bond_benchmark.as_deref(),
                    input.bond_beta_row.as_ref(), progress,
                    Some(&input.bond_holdings));
                if let Some(got) = got {
                    est_pct = got.est;
                    bond_final = true;
                } else if let Some((pcode, psecd, _, _)) = bond_proxy {
                    let mut code_used = pcode;
                    let mut chg = index_latest_chg(
                        ctx.index_trends.get(psecd).and_then(|v| v.as_ref()));
                    if chg.is_none() {
                        if let Some(fb) = proxy_fallback(pcode) {
                            code_used = fb;
                            chg = index_latest_chg(ctx.index_trends
                                .get(proxy_catalog(fb).unwrap().0)
                                .and_then(|v| v.as_ref()));
                        }
                    }
                    if let Some(chg) = chg {
                        let row = if bond_beta_matches(
                            input.bond_beta_row.as_ref(), code_used) {
                            input.bond_beta_row.as_ref()
                        } else { None };
                        est_pct = apply_bond_beta(
                            core::clamp_bond_proxy_change(code_used, chg),
                            row, progress);
                        bond_final = true;
                    }
                }
            }
            if coverage > 0.0 && !bond_final {
                est_pct = apply_beta(est_pct, input.beta_row.as_ref());
            }
            if holdings_curve && !bond_curve && pts_is_raw
                && coverage > 0.0 && !pts.is_empty() {
                if let Some(row) = &input.beta_row {
                    if row.alpha.is_some() && row.beta.is_some() {
                        pts = pts.iter().map(|(ts, v)| {
                            (*ts, py_round(apply_beta(*v, Some(row)), 2))
                        }).collect();
                    }
                }
            }
            // HK half day: HK-dominant fund (or HK-index feeder)
            // has no afternoon session -- merge drops post-12:00
            // base/own points and the final point clamps to the
            // close instead of flat-extending to now (2026-12-24
            // 006810). A-dominant funds keep afternoon points.
            let feeder_hk = feeder_secid.as_deref()
                .map(|s| s.split('.').next() == Some("116"))
                .unwrap_or(false);
            let cutoff = hk_half_close_epoch(now_cn)
                .filter(|_| hk_dominant(holdings) || feeder_hk);
            let mut merged = core::merge_own_points(
                &pts, &own, Some(ctx.now_epoch), cutoff);
            let val = py_round(est_pct, 2);
            let final_ts = cutoff.map(|c| ctx.now_epoch.min(c))
                .unwrap_or(ctx.now_epoch);
            if merged.is_empty() {
                merged.push((final_ts, val));
            } else if final_ts > merged.last().unwrap().0 {
                merged.push((final_ts, val));
            } else {
                let last = merged.last_mut().unwrap();
                last.1 = val;
            }
            series.insert(code.clone(), json!(merged.iter()
                .map(|(ts, v)| json!([ts, v])).collect::<Vec<_>>()));
        } else {
            series.insert(code.clone(), json!([]));
        }
    }
    series
}

#[cfg(test)]
mod tests {
    use super::*;
    fn epoch_cn(y: i64, mo: u32, d: u32, h: u32, mi: u32) -> i64 {
        epoch_at(DateTime { date: Date { y, m: mo, d }, hour: h, min: mi, sec: 0 }, 8)
    }
    #[test]
    fn usable_cleaning() {
        let open = epoch_cn(2026, 12, 24, 9, 30);
        let lunch = epoch_cn(2026, 12, 24, 12, 0);
        let future = epoch_cn(2026, 12, 24, 15, 0);
        let now = epoch_cn(2026, 12, 24, 10, 0);
        let payload = Trends { pre_close: Some(100.0),
            points: vec![(open, 101.0), (lunch, 102.0), (future, 103.0)] };
        let cleaned = usable_trends_payload("1.600519", "2026-12-24",
            Some(payload.clone()), Some(epoch_cn(2026,12,24,9,45) as f64), now)
            .unwrap();
        assert_eq!(cleaned.points, vec![(open, 101.0)]); // lunch+future dropped
        // pre-open fetched A row rejected whole
        assert!(usable_trends_payload("1.600519", "2026-12-24", Some(payload),
            Some(epoch_cn(2026,12,24,4,50) as f64), now).is_none());
        // HK lunch 12:01-12:59 only (normal day 2026-12-23)
        let hk = Trends { pre_close: Some(100.0), points: vec![
            (epoch_cn(2026,12,23,12,0), 101.0),
            (epoch_cn(2026,12,23,12,30), 102.0),
            (epoch_cn(2026,12,23,13,0), 103.0)] };
        let cleaned = usable_trends_payload("116.00700", "2026-12-23",
            Some(hk), Some(epoch_cn(2026,12,23,13,5) as f64),
            epoch_cn(2026,12,23,13,5)).unwrap();
        assert_eq!(cleaned.points.len(), 2);
        // HK half day 2026-12-24: everything after 12:00 dropped,
        // the 12:00 close point kept.
        let hk_half = Trends { pre_close: Some(100.0), points: vec![
            (epoch_cn(2026,12,24,11,59), 101.0),
            (epoch_cn(2026,12,24,12,0), 101.5),
            (epoch_cn(2026,12,24,13,0), 101.5),
            (epoch_cn(2026,12,24,15,59), 101.5)] };
        let cleaned = usable_trends_payload("116.00700", "2026-12-24",
            Some(hk_half), Some(epoch_cn(2026,12,24,16,0) as f64),
            epoch_cn(2026,12,24,16,0)).unwrap();
        assert_eq!(cleaned.points, vec![
            (epoch_cn(2026,12,24,11,59), 101.0),
            (epoch_cn(2026,12,24,12,0), 101.5)]);
    }
    #[test]
    fn fund_curve_buckets_residual() {
        let start = epoch_cn(2026, 12, 24, 0, 0);
        let t930 = epoch_cn(2026, 12, 24, 9, 30);
        let t934 = epoch_cn(2026, 12, 24, 9, 34);
        let t935 = epoch_cn(2026, 12, 24, 9, 35);
        let mut trends = HashMap::new();
        trends.insert("600519".to_string(), Some(Trends {
            pre_close: Some(100.0), points: vec![(t930, 101.0), (t934, 102.0)] }));
        trends.insert("000001".to_string(), Some(Trends {
            pre_close: Some(10.0), points: vec![(t935, 10.5)] }));
        let holdings = vec![Holding::new("600519", "a", 40.0),
                            Holding::new("000001", "b", 20.0)];
        // residual 30: bucket 9:30 last point is 9:34 (2%): .8+30*2/100=1.4; 9:35:
        // disclosed .4*2/100? wait fwd fill 102 -> .8 + 20*5/100=1.0 =>1.8
        // wchg=40*2+20*5=180 quoted60 avg3 residual .9 => 2.7
        let pts = fund_curve(&holdings, &trends, start, 30.0);
        assert_eq!(pts, vec![(t930, 1.4), (t935, 2.7)]);
    }
    #[test]
    fn series_merge_seam_and_final() {
        let now = epoch_cn(2026, 12, 24, 10, 7);
        let start = series_window_start(cn(now));
        let t1000 = epoch_cn(2026, 12, 24, 10, 0);
        let mut trends = HashMap::new();
        trends.insert("600519".to_string(), Some(Trends {
            pre_close: Some(100.0),
            points: vec![(epoch_cn(2026,12,24,9,30), 101.0), (t1000, 102.0)] }));
        let mut quotes = HashMap::new();
        quotes.insert("sh600519".to_string(), Quote::simple(3.0, Some("2026-12-24 10:07:00")));
        let input = SeriesFundInput {
            code: "000001".into(), name: "A基金".into(),
            holdings: vec![Holding::new("600519", "茅台", 50.0)],
            syms: vec![Some("sh600519".into())],
            own_points: vec![(t1000, 9.9), (epoch_cn(2026,12,24,10,5), 1.4)],
            ..Default::default()
        };
        let ctx = SeriesContext { trends_by_code: trends,
            index_trends: HashMap::new(), quotes, bk_by_code: HashMap::new(),
            now_epoch: now };
        let out = compute_series(&[input], &ctx);
        let pts = out["000001"].as_array().unwrap();
        // base buckets 9:30 .5, 10:00 1.0; own 10:00 dup dropped, 10:05 kept;
        // final point now=10:07 est=50*3/100=1.5
        assert_eq!(pts.len(), 4);
        assert_eq!(pts[2][1], 1.4);
        assert_eq!(pts[3], json!([now, 1.5]));
        assert!(start <= epoch_cn(2026,12,24,9,30));
    }
    #[test]
    fn hk_half_day_series_ends_at_noon_a_fund_unaffected() {
        // 2026-12-24 14:00 CN: HK closed since 12:00 (half day),
        // A still trading. HK fund base+own afternoon flat points
        // must not paint; final point clamps to 12:00. A fund keeps
        // its afternoon points and final point at now.
        let now = epoch_cn(2026, 12, 24, 14, 0);
        let noon = epoch_cn(2026, 12, 24, 12, 0);
        let mut trends = HashMap::new();
        trends.insert("00700".to_string(), Some(Trends {
            pre_close: Some(100.0), points: vec![
                (epoch_cn(2026,12,24,9,30), 100.5),
                (epoch_cn(2026,12,24,11,55), 101.68),
                (epoch_cn(2026,12,24,13,0), 101.68),
                (epoch_cn(2026,12,24,13,55), 101.68)] }));
        trends.insert("600519".to_string(), Some(Trends {
            pre_close: Some(100.0), points: vec![
                (epoch_cn(2026,12,24,9,30), 101.0),
                (epoch_cn(2026,12,24,13,30), 102.0)] }));
        let mut quotes = HashMap::new();
        quotes.insert("hk00700".to_string(),
            Quote::simple(1.68, Some("2026-12-24 12:00:00")));
        quotes.insert("sh600519".to_string(),
            Quote::simple(2.0, Some("2026-12-24 14:00:00")));
        let hk_input = SeriesFundInput {
            code: "006810".into(), name: "港股基金".into(),
            holdings: vec![Holding::new("00700", "腾讯", 50.0)],
            syms: vec![Some("hk00700".into())],
            own_points: vec![(epoch_cn(2026,12,24,13,0), 0.84),
                             (epoch_cn(2026,12,24,13,59), 0.84)],
            ..Default::default()
        };
        let a_input = SeriesFundInput {
            code: "000001".into(), name: "A基金".into(),
            holdings: vec![Holding::new("600519", "茅台", 50.0)],
            syms: vec![Some("sh600519".into())],
            own_points: vec![(epoch_cn(2026,12,24,13,45), 0.9)],
            ..Default::default()
        };
        let ctx = SeriesContext { trends_by_code: trends,
            index_trends: HashMap::new(), quotes, bk_by_code: HashMap::new(),
            now_epoch: now };
        let out = compute_series(&[hk_input, a_input], &ctx);
        let hk_pts = out["006810"].as_array().unwrap();
        assert!(hk_pts.iter().all(|p| p[0].as_i64().unwrap() <= noon),
            "HK half-day curve past noon: {hk_pts:?}");
        assert_eq!(hk_pts.last().unwrap(), &json!([noon, 0.84]));
        let a_pts = out["000001"].as_array().unwrap();
        assert!(a_pts.iter().any(|p| p[0].as_i64().unwrap() > noon),
            "A fund afternoon points must stay: {a_pts:?}");
        assert_eq!(a_pts.last().unwrap(), &json!([now, 1.0]));
    }
}
