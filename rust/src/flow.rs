//! Sector/stock fund-flow boards: port of app.py 双源段
//! (_parse_em_sector_rows / _parse_tx_sector_rows /
//! _parse_tx_stock_rows / _tx_rank_rows / _compute_sector_flow* /
//! _compute_stock_flow). Eastmoney push2 primary, Tencent fallback;
//! whole-board atomic replacement, calibers never mixed. During the
//! push2 silence window the EM leg is suppressed by the upstream
//! adapter (no request issued) and Tencent serves directly.
use crate::quotes::fnum;
use crate::timeutil::py_round;
use crate::upstream::UpstreamClient;
use serde_json::{json, Value};

pub const EM_FLOW_CALIBER: &str = "主力=超大单+大单净流入（东财分档）";
pub const TX_FLOW_CALIBER: &str =
    "主力=单笔≥20万元或≥6万股（腾讯口径，与东财数值不可直接比较）";
const TX_RANK_PAGE: i64 = 200;
const TX_SECTOR_MAX_PAGES: i64 = 8;
const TX_STOCK_MAX_PAGES: i64 = 32;

fn kind_cfg(kind: &str) -> (&'static str, &'static str, &'static str, &'static str) {
    // (em_fs, tx_board, em_label, tx_label)
    if kind == "concept" {
        ("m:90+t:3", "gn", "东方财富·东财概念", "腾讯·概念板块")
    } else {
        ("m:90+t:2", "hy", "东方财富·东财行业", "腾讯·申万")
    }
}

fn wan_to_yi(v: Option<&Value>) -> Option<f64> {
    fnum(v).map(|n| py_round(n / 10000.0, 2))
}

pub fn parse_em_sector_rows(diff: &[Value]) -> Vec<Value> {
    let mut items = Vec::new();
    for d in diff {
        let Some(name) = d.get("f14").filter(|v| !v.is_null()) else { continue };
        let yi = |k: &str| py_round(
            d.get(k).and_then(|v| v.as_f64()).unwrap_or(0.0) / 1e8, 2);
        items.push(json!({
            "code": d.get("f12").cloned().unwrap_or(Value::Null),
            "name": name,
            "change_pct": fnum(d.get("f3")),
            "main_net": yi("f62"),
            "super_net": yi("f184"),
            "big_net": yi("f66"),
            "main_net_5d": null, "main_net_20d": null,
            "up_count": null, "total_count": null,
            "leader_name": null, "leader_change_pct": null,
        }));
    }
    items
}

pub fn parse_tx_sector_rows(rows: &[Value]) -> Vec<Value> {
    let mut items = Vec::new();
    let mut seen: Vec<Value> = Vec::new();
    for d in rows {
        let Some(name) = d.get("name").and_then(|v| v.as_str())
            .filter(|s| !s.is_empty()) else { continue };
        let code = d.get("code").cloned().unwrap_or(Value::Null);
        if seen.contains(&code) { continue; }
        seen.push(code.clone());
        let (mut up, mut total) = (None, None);
        if let Some(zgb) = d.get("zgb").and_then(|v| v.as_str()) {
            if let Some((a, b)) = zgb.split_once('/') {
                if let (Ok(a), Ok(b)) = (a.parse::<i64>(), b.parse::<i64>()) {
                    up = Some(a); total = Some(b);
                }
            }
        }
        let leader = d.get("lzg").filter(|v| v.is_object());
        let main_net = wan_to_yi(d.get("zljlr"));
        if main_net.is_none() { continue; }
        items.push(json!({
            "code": code, "name": name,
            "change_pct": fnum(d.get("zdf")),
            "main_net": main_net,
            "super_net": null, "big_net": null,
            "main_net_5d": wan_to_yi(d.get("zljlr_d5")),
            "main_net_20d": wan_to_yi(d.get("zljlr_d20")),
            "up_count": up, "total_count": total,
            "leader_name": leader.and_then(|l| l.get("name"))
                .cloned().unwrap_or(Value::Null),
            "leader_change_pct": leader.and_then(|l| fnum(l.get("zdf"))),
        }));
    }
    items
}

pub fn parse_tx_stock_rows(rows: &[Value]) -> Vec<Value> {
    let mut items = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for d in rows {
        let (Some(name), Some(raw_code)) = (
            d.get("name").and_then(|v| v.as_str()).filter(|s| !s.is_empty()),
            d.get("code").and_then(|v| v.as_str()).filter(|s| !s.is_empty()),
        ) else { continue };
        let lower = raw_code.to_ascii_lowercase();
        let code = ["sh", "sz", "bj"].iter()
            .find(|p| lower.starts_with(**p))
            .map(|p| raw_code[p.len()..].to_string())
            .unwrap_or_else(|| raw_code.to_string());
        if seen.contains(&code) { continue; }
        seen.push(code.clone());
        let main_net = wan_to_yi(d.get("zljlr"));
        if main_net.is_none() { continue; }
        let (in5, out5) = (fnum(d.get("zllr_d5")), fnum(d.get("zllc_d5")));
        items.push(json!({
            "code": code, "name": name,
            "change_pct": fnum(d.get("zdf")),
            "price": fnum(d.get("zxj")),
            "main_net": main_net,
            "main_net_5d": match (in5, out5) {
                (Some(a), Some(b)) => json!(py_round((a - b) / 10000.0, 2)),
                _ => Value::Null,
            },
            "turnover_yi": wan_to_yi(d.get("turnover")),
        }));
    }
    items
}

/// _tx_rank_rows: page through a Tencent rank board. Python batches
/// 4 pages concurrently (registry concurrency 2 paces); Rust fetches
/// sequentially through the same adapter budgets — same requests,
/// bounded rate, slightly higher latency (known-diff style).
fn tx_rank_rows(client: &UpstreamClient, now: i64,
                url_for_offset: &dyn Fn(i64) -> String,
                max_pages: i64) -> Result<(i64, Vec<Value>), String> {
    let one = |offset: i64| -> Result<(Option<i64>, Vec<Value>), String> {
        let resp = client.get(&url_for_offset(offset),
                              Some("https://gu.qq.com/"), 10.0, &[],
                              now as f64)?;
        let data = resp.json().ok_or("tencent rank bad json")?;
        if data.get("code").and_then(|v| v.as_i64()) != Some(0) {
            return Err(format!("tencent rank code={:?}",
                               data.get("code")));
        }
        let node = data.get("data").cloned().unwrap_or(json!({}));
        let rows = node.get("rank_list").and_then(|v| v.as_array())
            .cloned().unwrap_or_default();
        if rows.is_empty() {
            return Err("empty tencent rank page".into());
        }
        Ok((fnum(node.get("total")).map(|t| t as i64), rows))
    };
    let (total, mut rows) = one(0)?;
    let total = total.unwrap_or(rows.len() as i64);
    let offsets: Vec<i64> = (TX_RANK_PAGE..total).step_by(TX_RANK_PAGE as usize)
        .collect();
    if offsets.len() as i64 + 1 > max_pages {
        return Err(format!(
            "tencent rank total {total} exceeds {max_pages} pages"));
    }
    for offset in offsets {
        let (_, page_rows) = one(offset)?;
        rows.extend(page_rows);
    }
    Ok((total, rows))
}

fn top50(mut items: Vec<Value>) -> Vec<Value> {
    items.sort_by(|a, b| {
        let fa = a.get("main_net").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let fb = b.get("main_net").and_then(|v| v.as_f64()).unwrap_or(0.0);
        fb.partial_cmp(&fa).unwrap_or(std::cmp::Ordering::Equal)
    });
    items.truncate(50);
    items
}

pub fn compute_sector_flow_em(client: &UpstreamClient, kind: &str,
                              now: i64, now_iso: &str)
    -> Result<Value, String> {
    let (em_fs, _, em_label, _) = kind_cfg(kind);
    // ut is Eastmoney's fixed public web token (same value app.py
    // sends); env override keeps it out of the binary if rotated.
    let ut = std::env::var("EM_CLIST_UT")
        .unwrap_or_else(|_| "bd1d9ddb04089700cf9c27f6f742628".into());
    let url = format!(
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=50&po=1&np=1\
         &ut={ut}&fltt=2&invt=2&fid=f62&fs={em_fs}\
         &fields=f12,f14,f3,f62,f184,f66,f69,f72");
    let resp = client.get(&url, Some("https://quote.eastmoney.com/"),
                          15.0, &[], now as f64)?;
    let data = resp.json().ok_or("em sector flow bad json")?;
    let diff = data.get("data").and_then(|d| d.get("diff"))
        .and_then(|v| v.as_array()).cloned().unwrap_or_default();
    let items = parse_em_sector_rows(&diff);
    if items.is_empty() { return Err("empty sector flow".into()); }
    Ok(json!({"items": items, "updated_at": now_iso, "kind": kind,
              "source": "eastmoney", "source_label": em_label,
              "caliber": EM_FLOW_CALIBER, "fallback": false,
              "total_boards": null}))
}

pub fn compute_sector_flow_tx(client: &UpstreamClient, kind: &str,
                              now: i64, now_iso: &str)
    -> Result<Value, String> {
    let (_, tx_board, _, tx_label) = kind_cfg(kind);
    let (total, rows) = tx_rank_rows(client, now, &|offset| format!(
        "https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank\
         ?board_type={tx_board}&sort_type=priceRatio&direct=down\
         &offset={offset}&count={TX_RANK_PAGE}"), TX_SECTOR_MAX_PAGES)?;
    let items = top50(parse_tx_sector_rows(&rows));
    if items.is_empty() { return Err("empty tencent sector flow".into()); }
    Ok(json!({"items": items, "updated_at": now_iso, "kind": kind,
              "source": "tencent", "source_label": tx_label,
              "caliber": TX_FLOW_CALIBER, "fallback": true,
              "total_boards": total}))
}

/// _compute_sector_flow: EM first (silence suppresses without a
/// request), Tencent fallback, both failing = error (caller keeps
/// serving the previous labeled cache).
pub fn compute_sector_flow(client: &UpstreamClient, kind: &str,
                           now: i64, now_iso: &str)
    -> Result<Value, String> {
    let kind = if kind == "concept" { "concept" } else { "industry" };
    match compute_sector_flow_em(client, kind, now, now_iso) {
        Ok(v) => Ok(v),
        Err(em_err) => compute_sector_flow_tx(client, kind, now, now_iso)
            .map_err(|tx_err| format!(
                "sector flow unavailable: em={em_err} tx={tx_err}")),
    }
}

pub fn compute_stock_flow(client: &UpstreamClient, now: i64,
                          now_iso: &str) -> Result<Value, String> {
    let (total, rows) = tx_rank_rows(client, now, &|offset| format!(
        "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/\
         getBoardRankList?_appver=11.17.0&board_code=aStock\
         &sort_type=turnover&direct=down&offset={offset}\
         &count={TX_RANK_PAGE}"), TX_STOCK_MAX_PAGES)?;
    let items = top50(parse_tx_stock_rows(&rows));
    if items.is_empty() { return Err("empty tencent stock flow".into()); }
    Ok(json!({"items": items, "updated_at": now_iso, "kind": "stock",
              "source": "tencent", "source_label": "腾讯·个股",
              "caliber": TX_FLOW_CALIBER, "fallback": false,
              "total_boards": total}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_rows() {
        let em = parse_em_sector_rows(&[json!({
            "f12": "BK0475", "f14": "银行", "f3": 1.25,
            "f62": 123456789.0, "f184": 50000000.0, "f66": -10000000.0})]);
        assert_eq!(em[0]["main_net"], 1.23);
        assert_eq!(em[0]["super_net"], 0.5);
        assert_eq!(em[0]["big_net"], -0.1);
        assert!(em[0]["main_net_5d"].is_null());

        let tx = parse_tx_sector_rows(&[
            json!({"code": "sw1", "name": "银行", "zdf": "1.2",
                   "zljlr": "12345.6", "zljlr_d5": "20000",
                   "zgb": "30/42",
                   "lzg": {"name": "招商银行", "zdf": "2.5"}}),
            json!({"code": "sw1", "name": "银行dup", "zljlr": "1"}),
            json!({"code": "sw2", "name": "无主力"}),
        ]);
        assert_eq!(tx.len(), 1); // dedupe + main_net None dropped
        assert_eq!(tx[0]["main_net"], 1.23);
        assert_eq!(tx[0]["main_net_5d"], 2.0);
        assert_eq!(tx[0]["up_count"], 30);
        assert_eq!(tx[0]["leader_name"], "招商银行");

        let st = parse_tx_stock_rows(&[
            json!({"code": "sh600519", "name": "贵州茅台", "zdf": 1.0,
                   "zxj": 1500.0, "zljlr": 50000, "zllr_d5": 80000,
                   "zllc_d5": 30000, "turnover": 123456}),
            json!({"code": "600519", "name": "dup", "zljlr": 1}),
        ]);
        assert_eq!(st.len(), 1);
        assert_eq!(st[0]["code"], "600519");
        assert_eq!(st[0]["main_net"], 5.0);
        assert_eq!(st[0]["main_net_5d"], 5.0);
        assert_eq!(st[0]["turnover_yi"], 12.35);
    }

    #[test]
    fn disabled_upstream_errors_without_network() {
        let client = UpstreamClient::from_env();
        if client.enabled() { return; } // env-dependent; shadow default off
        assert!(compute_sector_flow(&client, "industry", 0, "t").is_err());
        assert!(compute_stock_flow(&client, 0, "t").is_err());
    }
}
