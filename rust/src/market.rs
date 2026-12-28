//! Market endpoints + sector theme refresh + ETF flow (phase 3 b3).
//! Ports app.py sector seed/backfill/overview, holders, market US/CN
//! (VolumeTide), etf-flow pipeline. Baostock has no Rust equivalent:
//! CN refresh uses Eastmoney + Sina only (documented gap, no faked
//! numbers); seed files still import.
use crate::fetchers::*;
use crate::quotes::fnum;
use crate::store::Store;
use crate::timeutil::*;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};

// id,name,bk,kind,aliases,sina_node,csrc,index_note (Python seed)
pub struct ThemeSeed {
    pub id: &'static str, pub name: &'static str, pub bk: &'static str,
    pub kind: &'static str, pub aliases: &'static [&'static str],
    pub sina_node: Option<&'static str>, pub csrc: &'static [&'static str],
    pub note: &'static str,
}
pub const THEME_SEED: &[ThemeSeed] = &[
    ThemeSeed{id:"pcb",name:"PCB",bk:"885959",kind:"concept",aliases:&["885959"],sina_node:None,csrc:&[],note:"PCB概念指数"},
    ThemeSeed{id:"cpo",name:"CPO",bk:"886033",kind:"concept",aliases:&["886033"],sina_node:None,csrc:&[],note:"共封装光学(CPO)指数"},
    ThemeSeed{id:"passive",name:"被动元件",bk:"886112",kind:"concept",aliases:&["886112"],sina_node:None,csrc:&[],note:"MLCC概念指数（被动元件替代口径）"},
    ThemeSeed{id:"semi",name:"半导体",bk:"881121",kind:"industry",aliases:&["885756"],sina_node:None,csrc:&[],note:"半导体行业指数；映射取F10芯片概念"},
    ThemeSeed{id:"advanced_pkg",name:"先进封装",bk:"886009",kind:"concept",aliases:&["886009"],sina_node:None,csrc:&[],note:"先进封装指数"},
    ThemeSeed{id:"ai_compute",name:"AI算力",bk:"885957",kind:"concept",aliases:&["885957"],sina_node:None,csrc:&[],note:"东数西算(算力)指数"},
    ThemeSeed{id:"ai_app",name:"AI应用",bk:"886108",kind:"concept",aliases:&["886108"],sina_node:None,csrc:&[],note:"AI应用指数"},
    ThemeSeed{id:"datacenter",name:"数据中心",bk:"885887",kind:"concept",aliases:&["885887"],sina_node:None,csrc:&[],note:"数据中心(AIDC)指数"},
    ThemeSeed{id:"telecom",name:"通信设备",bk:"881129",kind:"industry",aliases:&["885556"],sina_node:None,csrc:&["电信、广播电视和卫星传输服务"],note:"通信设备行业指数；映射取F10 5G概念"},
    ThemeSeed{id:"robot",name:"机器人",bk:"885517",kind:"concept",aliases:&["885517"],sina_node:None,csrc:&[],note:"机器人概念指数"},
    ThemeSeed{id:"military",name:"军工",bk:"885700",kind:"concept",aliases:&["885700"],sina_node:None,csrc:&[],note:"军工指数"},
    ThemeSeed{id:"nev",name:"新能源汽车",bk:"885431",kind:"concept",aliases:&["885431"],sina_node:None,csrc:&[],note:"新能源汽车指数"},
    ThemeSeed{id:"auto_parts",name:"汽车零部件",bk:"881126",kind:"industry",aliases:&[],sina_node:None,csrc:&["汽车制造业"],note:"汽车零部件行业指数"},
    ThemeSeed{id:"battery",name:"电池",bk:"881281",kind:"industry",aliases:&["885710"],sina_node:None,csrc:&[],note:"电池行业指数；映射取F10锂电池概念"},
    ThemeSeed{id:"solid_battery",name:"固态电池",bk:"886032",kind:"concept",aliases:&["886032"],sina_node:None,csrc:&[],note:"固态电池指数"},
    ThemeSeed{id:"storage",name:"储能",bk:"885921",kind:"concept",aliases:&["885921"],sina_node:None,csrc:&[],note:"储能指数"},
    ThemeSeed{id:"pv",name:"光伏",bk:"881279",kind:"industry",aliases:&["885531"],sina_node:None,csrc:&[],note:"光伏设备行业指数；映射取F10光伏概念"},
    ThemeSeed{id:"lithium_mine",name:"锂矿",bk:"881267",kind:"industry",aliases:&["885922"],sina_node:Some("gn_lk"),csrc:&[],note:"能源金属行业指数（锂矿替代口径）；成分新浪锂矿节点+F10盐湖提锂"},
    ThemeSeed{id:"innovative_drug",name:"创新药",bk:"886015",kind:"concept",aliases:&["886015"],sina_node:None,csrc:&[],note:"创新药指数"},
    ThemeSeed{id:"cxo",name:"CXO",bk:"885927",kind:"concept",aliases:&["885927"],sina_node:Some("gn_CXOgn"),csrc:&[],note:"CRO概念指数（CXO替代口径）；成分新浪CXO节点+F10 CRO概念"},
    ThemeSeed{id:"medical_device",name:"医疗器械",bk:"881144",kind:"industry",aliases:&["885539"],sina_node:None,csrc:&[],note:"医疗器械行业指数；映射取F10医疗器械概念"},
    ThemeSeed{id:"chem_drug",name:"化学制药",bk:"881140",kind:"industry",aliases:&[],sina_node:None,csrc:&["医药制造业"],note:"化学制药行业指数"},
    ThemeSeed{id:"baijiu",name:"白酒",bk:"881273",kind:"industry",aliases:&["885525"],sina_node:None,csrc:&[],note:"白酒行业指数；映射取F10白酒概念"},
    ThemeSeed{id:"food",name:"食品加工",bk:"881134",kind:"industry",aliases:&[],sina_node:None,csrc:&["食品制造业","农副食品加工业"],note:"食品加工制造行业指数"},
    ThemeSeed{id:"appliance",name:"家电",bk:"881131",kind:"industry",aliases:&["885543"],sina_node:None,csrc:&[],note:"白色家电行业指数；映射取F10家用电器概念"},
    ThemeSeed{id:"bank",name:"银行",bk:"881155",kind:"industry",aliases:&[],sina_node:None,csrc:&["货币金融服务"],note:"银行行业指数"},
    ThemeSeed{id:"broker",name:"证券",bk:"881157",kind:"industry",aliases:&[],sina_node:None,csrc:&["资本市场服务"],note:"证券行业指数"},
    ThemeSeed{id:"insurance",name:"保险",bk:"881156",kind:"industry",aliases:&[],sina_node:None,csrc:&["保险业"],note:"保险行业指数"},
    ThemeSeed{id:"realestate",name:"房地产",bk:"881153",kind:"industry",aliases:&[],sina_node:None,csrc:&["房地产业"],note:"房地产行业指数"},
    ThemeSeed{id:"construction",name:"建筑装饰",bk:"881116",kind:"industry",aliases:&[],sina_node:None,csrc:&["土木工程建筑业","建筑装饰、装修和其他建筑业","建筑安装业","房屋建筑业"],note:"建筑装饰行业指数；映射取证监会建筑业"},
    ThemeSeed{id:"coal",name:"煤炭",bk:"881105",kind:"industry",aliases:&["885914"],sina_node:None,csrc:&["煤炭开采和洗选业"],note:"煤炭开采加工行业指数；映射取F10煤炭概念"},
    ThemeSeed{id:"power",name:"电力",bk:"881145",kind:"industry",aliases:&["885936"],sina_node:None,csrc:&["电力、热力生产和供应业"],note:"电力行业指数；映射取F10绿色电力概念"},
    ThemeSeed{id:"grid",name:"电网设备",bk:"881278",kind:"industry",aliases:&[],sina_node:None,csrc:&["电气机械和器材制造业"],note:"电网设备行业指数；映射取证监会电气机械和器材制造业（双归属）"},
    ThemeSeed{id:"precious",name:"贵金属",bk:"881169",kind:"industry",aliases:&[],sina_node:None,csrc:&["有色金属矿采选业"],note:"贵金属行业指数；映射取证监会有色金属矿采选业（双归属）"},
    ThemeSeed{id:"industrial_metal",name:"工业金属",bk:"881168",kind:"industry",aliases:&[],sina_node:None,csrc:&["有色金属冶炼和压延加工业"],note:"工业金属行业指数"},
    ThemeSeed{id:"rare_earth",name:"稀土永磁",bk:"885343",kind:"concept",aliases:&["885343"],sina_node:None,csrc:&[],note:"稀土永磁指数"},
    ThemeSeed{id:"chemical",name:"化工",bk:"881109",kind:"industry",aliases:&[],sina_node:None,csrc:&["化学原料和化学制品制造业"],note:"化学制品行业指数（化工替代口径）"},
    ThemeSeed{id:"hog",name:"猪肉",bk:"885573",kind:"concept",aliases:&["885573"],sina_node:None,csrc:&[],note:"猪肉指数"},
    ThemeSeed{id:"agriculture",name:"农业种植",bk:"885812",kind:"concept",aliases:&["885812"],sina_node:None,csrc:&[],note:"农业种植指数"},
];
pub const MANUAL_PINS: &[(&str, &str)] = &[
    ("300408", "passive"), ("688519", "pcb"),
    ("301511", "pcb"), ("301200", "pcb"),
];
pub fn is_a_share_stock_code(code: &str) -> bool {
    if !(code.len() == 6 && code.bytes().all(|b| b.is_ascii_digit())) {
        return false;
    }
    ["600","601","603","605","688","689","000","001","002","003",
     "300","301","920"].contains(&&code[..3])
        || ["43","83","87","88"].contains(&&code[..2])
}
/// _ensure_sector_tables seed sync (write-enabled only).
pub fn ensure_sector_tables(store: &Store, now: i64) {
    // 2026-12-17 00:00 CST cleanup cutoff
    let cutoff = epoch_at(DateTime {
        date: Date { y: 2026, m: 12, d: 17 }, hour: 0, min: 0, sec: 0 }, 8)
        as f64;
    store.writer.with_conn("sector ensure", |conn| {
        conn.execute(
            "DELETE FROM stock_theme_fetch WHERE status='fail' \
             AND fetched_at<?1", [cutoff])?;
        let fails: Vec<String> = {
            let mut stmt = conn.prepare(
                "SELECT code FROM stock_theme_fetch WHERE status='fail'")?;
            let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
            rows.flatten().collect()
        };
        for code in fails {
            if !is_a_share_stock_code(&code) {
                conn.execute(
                    "DELETE FROM stock_theme_fetch WHERE code=?1", [&code])?;
            }
        }
        for (i, t) in THEME_SEED.iter().enumerate() {
            conn.execute(
                "INSERT INTO sector_theme(id,name,bk_code,kind,sort_weight,\
                 enabled,alias_codes,sina_node,csrc_names,index_note) \
                 VALUES(?1,?2,?3,?4,?5,1,?6,?7,?8,?9) \
                 ON CONFLICT(id) DO UPDATE SET name=excluded.name,\
                 bk_code=excluded.bk_code,kind=excluded.kind,\
                 sort_weight=excluded.sort_weight,enabled=1,\
                 alias_codes=excluded.alias_codes,\
                 sina_node=excluded.sina_node,\
                 csrc_names=excluded.csrc_names,\
                 index_note=excluded.index_note",
                rusqlite::params![t.id, t.name, t.bk, t.kind, (i * 10) as i64,
                    serde_json::to_string(t.aliases).unwrap(),
                    t.sina_node,
                    serde_json::to_string(t.csrc).unwrap(), t.note])?;
        }
        let marks = THEME_SEED.iter().map(|_| "?")
            .collect::<Vec<_>>().join(",");
        conn.execute(&format!(
            "UPDATE sector_theme SET enabled=0 WHERE id NOT IN ({marks})"),
            rusqlite::params_from_iter(THEME_SEED.iter().map(|t| t.id)))?;
        conn.execute("DELETE FROM stock_theme WHERE source='manual'", [])?;
        for (code, tid) in MANUAL_PINS {
            conn.execute(
                "INSERT OR REPLACE INTO stock_theme(code,theme_id,rank,\
                 source,fetched_at) VALUES(?1,?2,0,'manual',?3)",
                rusqlite::params![code, tid, now as f64])?;
        }
        Ok(0)
    });
}
fn holdings_json_codes(raw: &str) -> Vec<(String, f64)> {
    serde_json::from_str::<Vec<Value>>(raw).unwrap_or_default().iter()
        .filter_map(|h| h["code"].as_str()
            .map(|c| (c.to_string(), h["weight"].as_f64().unwrap_or(0.0))))
        .collect()
}
pub fn stock_main_themes_all(store: &Store) -> HashMap<String, String> {
    let rows = store.query_map(
        "SELECT code,theme_id,rank,source FROM stock_theme", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, i64>(2)?, r.get::<_, String>(3)?)));
    let prio = |s: &str| match s {
        "manual" => 0, "sina" => 1, "ths_f10" => 2, "industry" => 3,
        _ => 9,
    };
    let mut best: HashMap<String, ((i64, i64), String)> = HashMap::new();
    for (code, tid, rank, source) in rows {
        if !THEME_SEED.iter().any(|t| t.id == tid) { continue; }
        let key = (prio(&source), rank);
        match best.get(&code) {
            Some((k, _)) if *k <= key => {}
            _ => { best.insert(code, (key, tid)); }
        }
    }
    best.into_iter().map(|(c, (_, t))| (c, t)).collect()
}
/// _stock_industry_themes: {code: CSRC industry theme id}.
pub fn stock_industry_themes_all(store: &Store) -> HashMap<String, String> {
    store.query_map(
        "SELECT code,theme_id FROM stock_theme WHERE source='industry'",
        &[], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))
        .into_iter()
        .filter(|(_, tid)| THEME_SEED.iter().any(|t| t.id == tid))
        .collect()
}
/// _fund_theme_weights_dual: sector-overview attribution weights.
/// Each holding counts toward both its concept main theme and its
/// CSRC industry theme, so industry themes (auto_parts/precious/...)
/// are no longer fully suppressed by F10 concepts (008998: auto
/// manufacturing 51.1% -> auto_parts rank1). Overview/fund_theme
/// only; card display + TrueNAV/beta keep single-main weights.
pub fn fund_theme_weights_dual(holdings: &[(String, f64)],
                               main_map: &HashMap<String, String>,
                               industry_map: &HashMap<String, String>)
    -> Vec<(String, f64)> {
    let mut totals: HashMap<String, f64> = HashMap::new();
    for (code, w) in holdings {
        if *w == 0.0 { continue; }
        let mut tids: Vec<&String> = Vec::new();
        if let Some(t) = main_map.get(code) { tids.push(t); }
        if let Some(t) = industry_map.get(code) {
            if !tids.contains(&t) { tids.push(t); }
        }
        for tid in tids {
            *totals.entry(tid.clone()).or_insert(0.0) += w;
        }
    }
    let mut out: Vec<(String, f64)> = totals.into_iter().collect();
    out.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap()
        .then(crate::fetchers::theme_order(&a.0)
            .cmp(&crate::fetchers::theme_order(&b.0))));
    out
}
/// _sector_mean_streak: trailing same-sign days of theme fund-mean
/// series (history ascending + current); no sample/flat today = 0.
pub fn sector_mean_streak(history_means: &[f64],
                          current: Option<f64>) -> i64 {
    let Some(cur) = current else { return 0 };
    if cur == 0.0 { return 0; }
    let sign: i64 = if cur > 0.0 { 1 } else { -1 };
    let mut n: i64 = 1;
    for v in history_means.iter().rev() {
        if *v == 0.0 || (*v > 0.0) != (sign > 0) { break; }
        n += 1;
    }
    sign * n
}
/// _recompute_fund_themes: full local rebuild (dual attribution),
/// returns fund count.
pub fn recompute_fund_themes(store: &Store, now: i64) -> usize {
    let main_map = stock_main_themes_all(store);
    let industry_map = stock_industry_themes_all(store);
    let rows = store.query_map(
        "SELECT fund_code,holdings_json FROM holdings_cache", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)));
    let mut inserts: Vec<(String, String, f64, i64)> = Vec::new();
    let mut n = 0usize;
    for (fund_code, raw) in rows {
        let holdings = holdings_json_codes(&raw);
        let weights = fund_theme_weights_dual(
            &holdings, &main_map, &industry_map);
        if weights.is_empty() { continue; }
        n += 1;
        for (rank, (tid, w)) in weights.into_iter().take(3).enumerate() {
            inserts.push((fund_code.clone(), tid, py_round(w, 2),
                          rank as i64 + 1));
        }
    }
    store.writer.with_conn("fund_theme recompute", |conn| {
        conn.execute("DELETE FROM fund_theme", [])?;
        for (fc, tid, w, rank) in &inserts {
            conn.execute(
                "INSERT OR REPLACE INTO fund_theme(fund_code,theme_id,\
                 weight_pct,rank,updated_at) VALUES(?1,?2,?3,?4,?5)",
                rusqlite::params![fc, tid, w, rank, now as f64])?;
        }
        Ok(0)
    });
    *store.bg.sector_recomputed_at.lock().unwrap() = now as f64;
    n
}
fn sync_industry_theme_map(store: &Store, now: i64) -> usize {
    let rows = store.query_map(
        "SELECT code,industry FROM stock_industry WHERE industry IS NOT NULL \
         AND industry<>''", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)));
    let mut inserts = Vec::new();
    for (code, industry) in rows {
        if let Some(t) = THEME_SEED.iter()
            .find(|t| t.csrc.contains(&industry.as_str())) {
            inserts.push((code, t.id));
        }
    }
    let n = inserts.len();
    store.writer.with_conn("industry theme sync", |conn| {
        conn.execute("DELETE FROM stock_theme WHERE source='industry'", [])?;
        for (code, tid) in &inserts {
            conn.execute(
                "INSERT OR REPLACE INTO stock_theme(code,theme_id,rank,\
                 source,fetched_at) VALUES(?1,?2,1,'industry',?3)",
                rusqlite::params![code, tid, now as f64])?;
        }
        Ok(0)
    });
    n
}
pub fn parse_sina_sector_codes(text: &str) -> Vec<String> {
    serde_json::from_str::<Vec<Value>>(text).unwrap_or_default().iter()
        .filter_map(|x| x["code"].as_str().map(|s| s.to_string()))
        .filter(|c| c.len() == 6 && c.bytes().all(|b| b.is_ascii_digit()))
        .collect()
}
fn sync_sina_theme_map(store: &Store, now: i64) -> usize {
    let mut total = 0usize;
    for t in THEME_SEED {
        let Some(node) = t.sina_node else { continue };
        let mut codes: Vec<String> = Vec::new();
        let mut failed = false;
        for page in 1..=5 {
            let url = format!("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node={node}");
            match store.client.get(&url, Some("https://finance.sina.com.cn/"),
                                   10.0, &[], now as f64) {
                Ok(resp) => {
                    let batch = parse_sina_sector_codes(&resp.text());
                    let full = batch.len() >= 100;
                    codes.extend(batch);
                    if !full { break; }
                }
                Err(_) => { failed = true; break; }
            }
        }
        if failed || codes.is_empty() { continue; }
        let mut seen = HashSet::new();
        codes.retain(|c| seen.insert(c.clone()));
        total += codes.len();
        store.writer.with_conn("sina theme sync", |conn| {
            conn.execute(
                "DELETE FROM stock_theme WHERE source='sina' AND theme_id=?1",
                [t.id])?;
            for code in &codes {
                conn.execute(
                    "INSERT OR REPLACE INTO stock_theme(code,theme_id,rank,\
                     source,fetched_at) VALUES(?1,?2,1,'sina',?3)",
                    rusqlite::params![code, t.id, now as f64])?;
            }
            Ok(0)
        });
    }
    total
}
pub fn parse_ths_f10_concepts(text: &str) -> Vec<(String, String, i64)> {
    let mut out = Vec::new();
    let mut rest = text;
    while let Some(pos) = rest.find("clid=\"") {
        rest = &rest[pos + 6..];
        let Some(end) = rest.find('"') else { break };
        let clid = &rest[..end];
        if clid.is_empty() || !clid.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let after = &rest[end + 1..];
        let Some(gt) = after.find('>') else { break };
        let name_part = &after[gt + 1..];
        let Some(lt) = name_part.find('<') else { break };
        out.push((clid.to_string(),
                  name_part[..lt].trim().to_string(),
                  out.len() as i64 + 1));
        rest = name_part;
    }
    out
}
/// THS F10 concept page is GBK; decode ignore-errors exactly like
/// Python resp.content.decode("gbk", "ignore") so concept names
/// are correct (clid mapping was already exact).
fn fetch_stock_concepts(store: &Store, code: &str, now: i64)
    -> Result<Vec<(String, i64)>, String> {
    let resp = store.client.get(
        &format!("https://basic.10jqka.com.cn/{code}/concept.html"),
        Some("https://basic.10jqka.com.cn/"), 10.0, &[], now as f64)
        .map_err(|e| format!("transient:{e}"))?;
    let concepts = parse_ths_f10_concepts(&resp.text_gbk_ignore());
    if concepts.is_empty() {
        return Err(format!("transient:ths f10 concept empty: {code}"));
    }
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for (clid, _name, rank) in concepts {
        if let Some(t) = THEME_SEED.iter()
            .find(|t| t.aliases.contains(&clid.as_str())) {
            if seen.insert(t.id) {
                out.push((t.id.to_string(), rank));
            }
        }
    }
    Ok(out)
}
fn sector_backfill_candidates(store: &Store, limit: usize, now: i64)
    -> (Vec<String>, usize) {
    let mut watch_counts: HashMap<String, i64> = HashMap::new();
    for raw in store.query_map(
        "SELECT h.holdings_json FROM holdings_cache h JOIN user_funds u \
         ON u.fund_code=h.fund_code", &[], |r| r.get::<_, String>(0)) {
        for (code, _) in holdings_json_codes(&raw) {
            if is_a_share_stock_code(&code) {
                *watch_counts.entry(code).or_insert(0) += 1;
            }
        }
    }
    let mut all: HashSet<String> = watch_counts.keys().cloned().collect();
    for raw in store.query_map(
        "SELECT holdings_json FROM holdings_cache", &[],
        |r| r.get::<_, String>(0)) {
        for (code, _) in holdings_json_codes(&raw) {
            if is_a_share_stock_code(&code) {
                all.insert(code);
            }
        }
    }
    let fetched: HashMap<String, (f64, String)> = store.query_map(
        "SELECT code,fetched_at,status FROM stock_theme_fetch", &[],
        |r| Ok((r.get::<_, String>(0)?,
                (r.get::<_, f64>(1)?, r.get::<_, String>(2)?))))
        .into_iter().collect();
    let mut pending = Vec::new();
    let mut retry_waiting = 0usize;
    for code in all {
        if let Some((at, status)) = fetched.get(&code) {
            let age = now as f64 - at;
            if status == "ok" && age < 30.0 * 86400.0 { continue; }
            if status == "retry" && age < 3600.0 {
                retry_waiting += 1;
                continue;
            }
            if status != "ok" && status != "retry" && age < 86400.0 {
                continue;
            }
        }
        pending.push(code);
    }
    pending.sort_by(|a, b| {
        (-watch_counts.get(a).copied().unwrap_or(0), a)
            .cmp(&(-watch_counts.get(b).copied().unwrap_or(0), b))
    });
    let remaining = pending.len() + retry_waiting;
    pending.truncate(limit);
    (pending, remaining)
}
/// _sector_backfill_once.
pub fn sector_backfill_once(store: &Store, limit: usize, now: i64) -> Value {
    let mut stats = json!({"sina": 0, "industry": 0, "f10_ok": 0,
        "f10_fail": 0, "f10_retry": 0, "remaining": 0, "funds": 0});
    if now as f64 - *store.bg.sector_sina_at.lock().unwrap() >= 6.0 * 3600.0 {
        stats["sina"] = json!(sync_sina_theme_map(store, now));
        *store.bg.sector_sina_at.lock().unwrap() = now as f64;
    }
    stats["industry"] = json!(sync_industry_theme_map(store, now));
    let (batch, remaining) = sector_backfill_candidates(store, limit, now);
    stats["remaining"] = json!(remaining);
    if !batch.is_empty() {
        // parallel fetch (upstream budgets pace); write serially
        let queue = std::sync::Arc::new(std::sync::Mutex::new(
            std::collections::VecDeque::from(batch)));
        let results = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
        let mut handles = Vec::new();
        for _ in 0..8 {
            let (store, queue, results) =
                (store.clone(), queue.clone(), results.clone());
            handles.push(std::thread::spawn(move || loop {
                let code = queue.lock().unwrap().pop_front();
                let Some(code) = code else { break };
                let r = fetch_stock_concepts(&store, &code, now);
                results.lock().unwrap().push((code, r));
            }));
        }
        for h in handles { let _ = h.join(); }
        let results = results.lock().unwrap().clone();
        let (mut ok, mut fail, mut retry) = (0usize, 0usize, 0usize);
        store.writer.with_conn("sector f10 write", |conn| {
            for (code, r) in &results {
                match r {
                    Err(e) => {
                        let status = if e.starts_with("transient:") {
                            retry += 1; "retry"
                        } else {
                            fail += 1; "fail"
                        };
                        conn.execute(
                            "INSERT OR REPLACE INTO stock_theme_fetch\
                             (code,fetched_at,status) VALUES(?1,?2,?3)",
                            rusqlite::params![code, now as f64, status])?;
                    }
                    Ok(themes) => {
                        ok += 1;
                        conn.execute(
                            "DELETE FROM stock_theme WHERE code=?1 \
                             AND source='ths_f10'", [code])?;
                        for (tid, rank) in themes {
                            conn.execute(
                                "INSERT OR REPLACE INTO stock_theme(code,\
                                 theme_id,rank,source,fetched_at) \
                                 VALUES(?1,?2,?3,'ths_f10',?4)",
                                rusqlite::params![code, tid, rank,
                                                  now as f64])?;
                        }
                        conn.execute(
                            "INSERT OR REPLACE INTO stock_theme_fetch\
                             (code,fetched_at,status) VALUES(?1,?2,'ok')",
                            rusqlite::params![code, now as f64])?;
                    }
                }
            }
            Ok(0)
        });
        stats["f10_ok"] = json!(ok);
        stats["f10_fail"] = json!(fail);
        stats["f10_retry"] = json!(retry);
        stats["remaining"] = json!(remaining.saturating_sub(ok + fail));
    }
    stats["funds"] = json!(recompute_fund_themes(store, now));
    stats
}
/// Distinct enabled-theme bk codes (bk_warm prewarm list).
pub fn sector_bk_codes(store: &Store) -> Vec<String> {
    let mut codes: Vec<String> = store.query_map(
        "SELECT DISTINCT bk_code FROM sector_theme WHERE enabled=1",
        &[], |r| r.get::<_, String>(0));
    if codes.is_empty() {
        codes = THEME_SEED.iter().map(|t| t.bk.to_string()).collect();
    }
    codes.sort(); codes.dedup();
    codes
}
pub fn sector_overview(store: &Store, uid: i64, sort: &str, now: i64,
                       now_iso: &str) -> Result<Value, (u16, String)> {
    // Caliber (2026-12-24, mirrors app.py market_sector_overview):
    // change_pct = equal-weight mean of rank-1 member funds' daily
    // change; published NAV first (returns_all + nav_cache/history
    // same-day rows), else today's self estimate (fund_minute_points
    // latest point, tracked funds only), else excluded from sample.
    // Streak = theme fund NAV-mean history series + current mean.
    if sort != "change" && sort != "streak" {
        return Err((400, "sort 不支持".into()));
    }
    ensure_sector_tables_readonly(store);
    let now_cn = cn(now);
    let target = cn_quote_ref_day(now_cn);
    let target_s = target.iso();
    let themes = store.query_map(
        "SELECT id,name,kind,bk_code,index_note FROM sector_theme \
         WHERE enabled=1 ORDER BY sort_weight", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, String>(2)?, r.get::<_, String>(3)?,
                r.get::<_, Option<String>>(4)?)));
    let themes = if themes.is_empty() {
        THEME_SEED.iter().map(|t| (t.id.to_string(), t.name.to_string(),
            t.kind.to_string(), t.bk.to_string(),
            Some(t.note.to_string()))).collect()
    } else { themes };
    let watched: HashSet<String> = store.query_map(
        "SELECT theme_id FROM user_sector_watch WHERE user_id=?1", &[&uid],
        |r| r.get::<_, String>(0)).into_iter().collect();
    let load_members = |store: &Store| -> HashMap<String, Vec<String>> {
        let mut m: HashMap<String, Vec<String>> = HashMap::new();
        for (tid, fc) in store.query_map(
            "SELECT theme_id,fund_code FROM fund_theme WHERE rank=1",
            &[], |r| Ok((r.get::<_, String>(0)?,
                         r.get::<_, String>(1)?))) {
            m.entry(tid).or_default().push(fc);
        }
        m
    };
    let mut members = load_members(store);
    let stale = store.query_one(
        "SELECT MAX(updated_at) FROM fund_theme", &[],
        |r| r.get::<_, Option<f64>>(0)).flatten();
    if (members.is_empty() || stale.is_none()
        || now as f64 - stale.unwrap() > 86400.0)
        && now as f64 - *store.bg.sector_recomputed_at.lock().unwrap() > 60.0
        && store.writer.enabled() {
        recompute_fund_themes(store, now);
        members = load_members(store);
    }
    // Published NAV daily changes: returns_all full-market dataset
    // (rank_cache). After close / past target day, refresh in the
    // background at 1h caliber so evening NAVs land; serve the
    // current mean meanwhile (never block on upstream).
    let mut published: HashMap<String, f64> = HashMap::new();
    let mut modal_date: Option<String> = None;
    let mut fetched_at: Option<String> = None;
    if let Some((payload, fetched)) = store.query_one(
        "SELECT payload,fetched_at FROM rank_cache \
         WHERE key='returns_all'", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))) {
        fetched_at = Some(fetched);
        if let Ok(v) = serde_json::from_str::<Value>(&payload) {
            let mut date_counts: HashMap<String, usize> = HashMap::new();
            if let Some(rows) = v["rows"].as_array() {
                for r in rows {
                    if let Some(d) = r["date"].as_str() {
                        if !d.is_empty() {
                            *date_counts.entry(d.to_string())
                                .or_insert(0) += 1;
                        }
                        if d == target_s {
                            if let (Some(code), Some(daily)) =
                                (r["code"].as_str(), r["daily"].as_f64()) {
                                published.insert(
                                    code.to_string(), daily);
                            }
                        }
                    }
                }
            }
            modal_date = date_counts.into_iter()
                .max_by_key(|(_, n)| *n).map(|(d, _)| d);
        }
    }
    let returns_fresh = fetched_at.as_deref()
        .and_then(crate::auth::parse_iso)
        .map(|t| now as f64 - t < 3600.0).unwrap_or(false);
    if modal_date.as_deref().map(|d| d < target_s.as_str())
            .unwrap_or(true)
        && !returns_fresh
        && (now_cn.mins() >= 900 || target < now_cn.date)
        && store.writer.enabled() {
        let store2 = store.clone();
        std::thread::spawn(move || {
            crate::rank::board_warm_one(
                &store2, "returns_all", 3600, now);
        });
    }
    let member_codes: Vec<String> = {
        let mut v: Vec<String> = members.values().flatten().cloned()
            .collect::<HashSet<_>>().into_iter().collect();
        v.sort();
        v
    };
    let mut estimates: HashMap<String, f64> = HashMap::new();
    let mut history: HashMap<String, Vec<f64>> = HashMap::new();
    if !member_codes.is_empty() {
        let marks = member_codes.iter().map(|_| "?")
            .collect::<Vec<_>>().join(",");
        let mut params: Vec<&dyn rusqlite::ToSql> =
            vec![&target_s as &dyn rusqlite::ToSql];
        params.extend(member_codes.iter()
            .map(|c| c as &dyn rusqlite::ToSql));
        for (fc, v) in store.query_map(
            &format!("SELECT fund_code,jzzzl FROM nav_cache \
                      WHERE nav_date=? AND jzzzl IS NOT NULL \
                      AND fund_code IN ({marks})"), &params,
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?))) {
            published.insert(fc, v);
        }
        for (fc, v) in store.query_map(
            &format!("SELECT fund_code,change_pct FROM fund_nav_history \
                      WHERE date=? AND change_pct IS NOT NULL \
                      AND fund_code IN ({marks})"), &params,
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?))) {
            published.insert(fc, v);
        }
        if target == now_cn.date {
            let day0 = epoch_at(DateTime {
                date: target, hour: 0, min: 0, sec: 0 }, 8);
            let day1 = day0 + 86400;
            let mut eparams: Vec<&dyn rusqlite::ToSql> =
                vec![&day0 as &dyn rusqlite::ToSql,
                     &day1 as &dyn rusqlite::ToSql];
            eparams.extend(member_codes.iter()
                .map(|c| c as &dyn rusqlite::ToSql));
            for (fc, v) in store.query_map(
                &format!("SELECT fund_code,est_pct \
                          FROM fund_minute_points \
                          WHERE ts>=? AND ts<? \
                          AND fund_code IN ({marks}) ORDER BY ts"),
                &eparams,
                |r| Ok((r.get::<_, String>(0)?,
                        r.get::<_, f64>(1)?))) {
                estimates.insert(fc, v); // latest point wins
            }
        }
        let since = target.add(-45).iso();
        for (tid, n, m) in store.query_map(
            "SELECT f.theme_id,COUNT(*),AVG(h.change_pct) \
             FROM fund_theme f JOIN fund_nav_history h \
             ON h.fund_code=f.fund_code \
             WHERE f.rank=1 AND h.date>=?1 AND h.date<?2 \
             AND h.change_pct IS NOT NULL \
             GROUP BY f.theme_id,h.date ORDER BY h.date",
            &[&since, &target_s],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?,
                    r.get::<_, f64>(2)?))) {
            if n >= 2 {
                history.entry(tid).or_default().push(m);
            }
        }
    }
    let mut items = Vec::new();
    let (mut total_nav, mut total_est) = (0usize, 0usize);
    for (id, name, kind, bk, note) in &themes {
        let codes = members.get(id).cloned().unwrap_or_default();
        let nav_vals: Vec<f64> = codes.iter()
            .filter_map(|c| published.get(c).copied()).collect();
        let est_vals: Vec<f64> = codes.iter()
            .filter(|c| !published.contains_key(*c))
            .filter_map(|c| estimates.get(c).copied()).collect();
        total_nav += nav_vals.len();
        total_est += est_vals.len();
        let sample = nav_vals.len() + est_vals.len();
        let mean = if sample > 0 {
            Some(py_round(
                (nav_vals.iter().sum::<f64>()
                 + est_vals.iter().sum::<f64>()) / sample as f64, 2))
        } else { None };
        let hist = history.get(id).cloned().unwrap_or_default();
        let hist_tail = &hist[hist.len().saturating_sub(25)..];
        items.push(json!({
            "theme_id": id, "name": name, "kind": kind, "bk_code": bk,
            "index_note": note,
            "change_pct": mean,
            "streak": sector_mean_streak(hist_tail, mean),
            "fund_count": codes.len(),
            "sample_count": sample,
            "nav_count": nav_vals.len(),
            "est_count": est_vals.len(),
            "watched": watched.contains(id),
        }));
    }
    let field = if sort == "change" { "change_pct" } else { "streak" };
    items.sort_by(|a, b| {
        let ka = (a["watched"] != true, a[field].is_null(),
                  -(a[field].as_f64().unwrap_or(0.0)),
                  -a["fund_count"].as_i64().unwrap_or(0));
        let kb = (b["watched"] != true, b[field].is_null(),
                  -(b[field].as_f64().unwrap_or(0.0)),
                  -b["fund_count"].as_i64().unwrap_or(0));
        ka.partial_cmp(&kb).unwrap_or(std::cmp::Ordering::Equal)
    });
    let caliber = if total_est == 0 { "主题基金净值均值" }
        else if total_nav == 0 { "主题基金估值均值" }
        else { "主题基金净值/估值均值" };
    Ok(json!({
        "items": items, "total": items.len(), "sort": sort,
        "as_of": target_s,
        "updated_at": now_iso,
        "caliber": caliber,
        "fund_count_note": format!(
            "涨跌为{caliber}（第一归属基金等权均值，当日已公布净值\
             优先、无净值用自算估值，样本数见每行）；连涨按主题基金\
             历史净值均值序列；基金数为本站已收录持仓基金双归属计数\
             （概念主主题+证监会行业主题，前十持仓口径）"),
    }))
}
fn ensure_sector_tables_readonly(_store: &Store) {
    // Python ensures at startup; Rust shadow must not write on read.
    // Overview falls back to the compiled seed when tables are empty.
}

// ---------------- holders ----------------
pub fn fetch_fund_holders(store: &Store, code: &str, now: i64)
    -> Option<(i64, Option<String>)> {
    let row = store.query_one(
        "SELECT holder_count,report_date,updated_at FROM fund_holders \
         WHERE fund_code=?1", &[&code],
        |r| Ok((r.get::<_, Option<i64>>(0)?,
                r.get::<_, Option<String>>(1)?, r.get::<_, f64>(2)?)));
    if let Some((Some(count), date, at)) = &row {
        if now as f64 - at < 7.0 * 86400.0 {
            return Some((*count, date.clone()));
        }
    }
    let mut got: Option<(i64, Option<String>)> = None;
    if fuyao_enabled() {
        if let Some(node) = fuyao_get(&store.client, &format!(
            "/api/fund/holders/detail?thscode={code}.OF&merge_scope=merged"),
            now) {
            let items = node["item"].as_array().cloned().unwrap_or_default();
            let merged = items.iter()
                .find(|it| it["merge_scope"] == "merged")
                .or_else(|| items.first());
            if let Some(m) = merged {
                if let Some(amount) = fnum(m.get("holder_amount")) {
                    if amount != 0.0 {
                        got = Some((amount as i64,
                            fnum(m.get("report_date_ms"))
                                .map(|ms| cn((ms / 1000.0) as i64)
                                    .date.iso())));
                    }
                }
            }
        }
    }
    if got.is_none() && store.client.enabled() {
        if let Ok(resp) = store.client.get(
            &format!("https://fundf10.eastmoney.com/jbgk_{code}.html"),
            Some("https://fundf10.eastmoney.com/"), 15.0, &[], now as f64) {
            got = parse_holders_em(&resp.text());
        }
    }
    match got {
        None => row.and_then(|(c, d, _)| c.map(|c| (c, d))),
        Some((count, date)) => {
            store.writer.holders(code, count, date.as_deref(), now as f64);
            Some((count, date))
        }
    }
}
pub fn parse_holders_em(html: &str) -> Option<(i64, Option<String>)> {
    // strip tags + collapse whitespace, then 持有人户数…N 户
    let mut text = String::new();
    let mut in_tag = false;
    for c in html.chars() {
        match c {
            '<' => in_tag = true,
            '>' => { in_tag = false; text.push(' '); }
            _ if !in_tag => text.push(c),
            _ => {}
        }
    }
    let text: String = text.split_whitespace().collect::<Vec<_>>()
        .join(" ");
    let pos = text.find("持有人户数")?;
    let rest: String = text[pos + "持有人户数".len()..]
        .chars().take(40).collect();
    // [^\d]{0,10}([\d,]+)\s*户
    let mut digits = String::new();
    let mut skipped = 0;
    for c in rest.chars() {
        if c.is_ascii_digit() || (c == ',' && !digits.is_empty()) {
            digits.push(c);
        } else if digits.is_empty() {
            skipped += 1;
            if skipped > 10 { return None; }
        } else {
            break;
        }
    }
    let after = &rest[rest.find(&digits)? + digits.len()..];
    if !after.trim_start().starts_with('户') {
        return None;
    }
    digits.replace(',', "").parse::<i64>().ok().map(|n| (n, None))
}
pub fn holder_rank(store: &Store, code: &str) -> Option<(i64, i64)> {
    let known: HashMap<String, i64> = store.query_map(
        "SELECT fund_code,holder_count FROM fund_holders \
         WHERE holder_count IS NOT NULL", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))
        .into_iter().collect();
    let mut lib: HashSet<String> = store.query_map(
        "SELECT DISTINCT fund_code FROM user_funds", &[],
        |r| r.get::<_, String>(0)).into_iter().collect();
    lib.extend(crate::rank::prewarm_pool_codes(store));
    let pool: HashMap<&String, &i64> = known.iter()
        .filter(|(c, _)| lib.contains(*c)).collect();
    let mine = pool.get(&code.to_string())?;
    let rank = 1 + pool.values().filter(|n| *n > mine).count() as i64;
    Some((rank, pool.len() as i64))
}

// ---------------- market US ----------------
fn seed_path(base_dir: &str, name: &str) -> String {
    format!("{base_dir}/data/{name}")
}
pub fn market_us_load(store: &Store, base_dir: &str)
    -> (Vec<String>, Vec<f64>, Vec<f64>) {
    let mut rows = store.query_map(
        "SELECT date,vxn,ndx FROM market_us_series ORDER BY date", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?,
                r.get::<_, f64>(2)?)));
    if rows.is_empty() {
        if let Ok(text) = std::fs::read_to_string(
            seed_path(base_dir, "market_us_seed.json")) {
            if let Ok(seed) = serde_json::from_str::<Vec<Value>>(&text) {
                let inserts: Vec<(String, f64, f64)> = seed.iter()
                    .filter_map(|r| Some((r["date"].as_str()?.to_string(),
                        r["vxn"].as_f64()?, r["ndx"].as_f64()?)))
                    .collect();
                store.writer.with_conn("market_us seed", |conn| {
                    for (d, v, n) in &inserts {
                        conn.execute(
                            "INSERT OR IGNORE INTO market_us_series\
                             (date,vxn,ndx) VALUES(?1,?2,?3)",
                            rusqlite::params![d, v, n])?;
                    }
                    Ok(0)
                });
                rows = if store.writer.enabled() {
                    store.query_map(
                        "SELECT date,vxn,ndx FROM market_us_series \
                         ORDER BY date", &[],
                        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?,
                                r.get::<_, f64>(2)?)))
                } else { inserts };
            }
        }
    }
    (rows.iter().map(|r| r.0.clone()).collect(),
     rows.iter().map(|r| r.1).collect(),
     rows.iter().map(|r| r.2).collect())
}
fn fetch_yahoo_index_daily(store: &Store, symbol: &str, now: i64)
    -> BTreeMap<String, f64> {
    for host in ["query1", "query2"] {
        let url = format!("https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}?range=1y&interval=1d");
        if let Ok(resp) = store.client.get(&url, None, 15.0, &[], now as f64) {
            if let Some(data) = resp.json() {
                let out = crate::beta::parse_yahoo_daily(
                    &data, et_offset(now));
                if out.len() >= 2 { return out; }
            }
        }
    }
    BTreeMap::new()
}
pub const VXN_BANDS: &[(&str, &str, &str, &str)] = &[
    ("calm", "平静", "20 以下", "正常做，趋势健康时拿着就行"),
    ("tense", "紧张", "20–30", "收紧仓位，别追科技热门股"),
    ("panic", "恐慌", "30–40", "别割肉，分批看机会，等企稳再动手"),
    ("extreme", "极度恐慌", "40 以上", "极端恐慌区，止跌企稳后再分批，别一把梭"),
];
fn vxn_band(v: f64) -> Value {
    let b = if v < 20.0 { VXN_BANDS[0] } else if v < 30.0 { VXN_BANDS[1] }
        else if v < 40.0 { VXN_BANDS[2] } else { VXN_BANDS[3] };
    json!({"key": b.0, "label": b.1, "range": b.2, "advice": b.3})
}
fn series_payload(series: &BTreeMap<String, f64>) -> Value {
    let dates: Vec<&String> = series.keys().collect();
    let closes: Vec<f64> = series.values().copied().collect();
    let (latest, prev) = (closes[closes.len() - 1], closes[closes.len() - 2]);
    json!({"dates": dates, "closes": closes, "latest": latest,
        "prev": prev,
        "change_pct": if prev != 0.0 {
            json!(py_round((latest - prev) / prev * 100.0, 2))
        } else { Value::Null },
        "date": dates[dates.len() - 1]})
}
pub fn market_us_build(vxn: &BTreeMap<String, f64>,
                       ndx: &BTreeMap<String, f64>)
    -> Result<Value, String> {
    if vxn.len() < 2 || ndx.len() < 2 {
        return Err("yahoo index series too short".into());
    }
    let vxn_p = series_payload(vxn);
    let ndx_p = series_payload(ndx);
    let as_of = std::cmp::max(vxn_p["date"].as_str().unwrap_or(""),
                              ndx_p["date"].as_str().unwrap_or(""));
    Ok(json!({"as_of": as_of, "vxn": vxn_p, "ndx": ndx_p,
        "band": vxn_band(vxn_p["latest"].as_f64().unwrap_or(0.0)),
        "bands": VXN_BANDS.iter().map(|b| json!({
            "key": b.0, "label": b.1, "range": b.2, "advice": b.3}))
            .collect::<Vec<_>>()}))
}
/// (payload, stale) or Err(503 detail).
pub fn market_us_payload(store: &Store, base_dir: &str, now: i64)
    -> Result<(Value, bool), String> {
    {
        let cache = store.bg.market_us_cache.lock().unwrap();
        if let Some((at, payload, fresh)) = &*cache {
            // negative cache: upstream-down payload (DB only) is
            // cached 300s so every request does not re-pay the
            // Yahoo fetch; fresh payload 3600s as before
            let ttl = if *fresh { 3600.0 } else { 300.0 };
            if crate::store::now_f64() - at < ttl {
                return Ok((payload.clone(), !fresh));
            }
        }
    }
    let (dates, v, n) = market_us_load(store, base_dir);
    let mut merged: BTreeMap<String, (f64, f64)> = dates.iter()
        .zip(v.iter().zip(n.iter())).map(|(d, (a, b))| (d.clone(), (*a, *b)))
        .collect();
    let mut fresh = false;
    if store.client.enabled() {
        let (fv, fn_) = std::thread::scope(|scope| {
            let h1 = scope.spawn(
                || fetch_yahoo_index_daily(store, "^VXN", now));
            let h2 = scope.spawn(
                || fetch_yahoo_index_daily(store, "^NDX", now));
            (h1.join().unwrap_or_default(),
             h2.join().unwrap_or_default())
        });
        if fv.len() >= 2 && fn_.len() >= 2 {
            for (d, a) in &fv {
                if let Some(b) = fn_.get(d) {
                    merged.insert(d.clone(), (*a, *b));
                }
            }
            fresh = true;
            let items: Vec<(String, f64, f64)> = merged.iter()
                .map(|(d, (a, b))| (d.clone(), *a, *b)).collect();
            store.writer.with_conn("market_us upsert", |conn| {
                for (d, a, b) in &items {
                    conn.execute(
                        "INSERT OR REPLACE INTO market_us_series\
                         (date,vxn,ndx) VALUES(?1,?2,?3)",
                        rusqlite::params![d, a, b])?;
                }
                Ok(0)
            });
        }
    }
    let vxn: BTreeMap<String, f64> = merged.iter()
        .map(|(d, (a, _))| (d.clone(), *a)).collect();
    let ndx: BTreeMap<String, f64> = merged.iter()
        .map(|(d, (_, b))| (d.clone(), *b)).collect();
    match market_us_build(&vxn, &ndx) {
        Ok(payload) => {
            *store.bg.market_us_cache.lock().unwrap() =
                Some((crate::store::now_f64(), payload.clone(), fresh));
            Ok((payload, !fresh))
        }
        Err(_) => {
            let cache = store.bg.market_us_cache.lock().unwrap();
            match &*cache {
                Some((_, payload, _)) => Ok((payload.clone(), true)),
                None => Err("美股行情暂不可用，请稍后重试".into()),
            }
        }
    }
}

// ---------------- market CN (VolumeTide) ----------------
fn vt_ols(xs: &[f64], ys: &[f64]) -> (f64, f64) {
    let n = xs.len() as f64;
    let (sx, sy) = (xs.iter().sum::<f64>(), ys.iter().sum::<f64>());
    let sxx: f64 = xs.iter().map(|x| x * x).sum();
    let sxy: f64 = xs.iter().zip(ys).map(|(x, y)| x * y).sum();
    let den = n * sxx - sx * sx;
    let b1 = if den != 0.0 { (n * sxy - sx * sy) / den } else { 0.0 };
    ((sy - b1 * sx) / n, b1)
}
struct FitA { n: usize, b0: f64, b1: f64, rho: f64, rlast: f64 }
fn vt_fit_a(hist: &[f64]) -> FitA {
    let n = hist.len();
    let ly: Vec<f64> = hist.iter().map(|v| v.ln()).collect();
    let xs: Vec<f64> = (0..n).map(|i| i as f64).collect();
    let (b0, b1) = vt_ols(&xs, &ly);
    let resid: Vec<f64> = ly.iter().enumerate()
        .map(|(i, v)| v - (b0 + b1 * i as f64)).collect();
    let den: f64 = resid[..n - 1].iter().map(|r| r * r).sum();
    let rho = if den > 0.0 {
        (0..n - 1).map(|i| resid[i + 1] * resid[i]).sum::<f64>() / den
    } else { 0.0 };
    FitA { n, b0, b1, rho: rho.clamp(-0.95, 0.95),
           rlast: *resid.last().unwrap_or(&0.0) }
}
fn vt_a(fit: &FitA, h: i64) -> f64 {
    (fit.b0 + fit.b1 * (fit.n as i64 - 1 + h) as f64
        + fit.rho.powi(h as i32) * fit.rlast).exp()
}
fn vt_ma20(hist: &[f64]) -> Vec<f64> {
    let mut out = Vec::new();
    let mut s: f64 = hist[..20].iter().sum();
    out.push(s / 20.0);
    for i in 20..hist.len() {
        s += hist[i] - hist[i - 20];
        out.push(s / 20.0);
    }
    out
}
fn vt_fit_b(hist: &[f64]) -> (f64, f64) {
    let ma = vt_ma20(hist);
    let last20 = &ma[ma.len() - 20..];
    let xs: Vec<f64> = (0..20).map(|i| i as f64).collect();
    let (_, b1) = vt_ols(&xs, last20);
    (*last20.last().unwrap(), b1)
}
fn vt_quantile(sorted: &[f64], q: f64) -> f64 {
    if sorted.is_empty() { return 0.0; }
    if sorted.len() == 1 { return sorted[0]; }
    let pos = q * (sorted.len() - 1) as f64;
    let (lo, hi) = (pos.floor() as usize, pos.ceil() as usize);
    if lo == hi { return sorted[lo]; }
    let frac = pos - lo as f64;
    sorted[lo] * (1.0 - frac) + sorted[hi] * frac
}
fn vt_inv_mae_weight(ea: &[f64], eb: &[f64]) -> f64 {
    let mae = |e: &[f64]| if e.is_empty() { 0.0 }
        else { e.iter().map(|x| x.abs()).sum::<f64>() / e.len() as f64 };
    let (ma, mb) = (mae(ea), mae(eb));
    if ma <= 0.0 || mb <= 0.0 { return 0.5; }
    ((1.0 / ma) / (1.0 / ma + 1.0 / mb)).clamp(0.2, 0.8)
}
fn vt_fit_lambda(pairs: &[(f64, f64)]) -> f64 {
    let (mut num, mut den) = (0.0, 0.0);
    for (st, rel) in pairs {
        num += st * rel;
        den += st * st;
    }
    if den <= 0.0 { 0.0 } else { (num / den).clamp(0.0, 1.5) }
}
type Band = (f64, f64, f64);
#[derive(Clone)]
struct Bands3 { a: Band, b: Band, m: Band }
struct HistRec {
    point1: f64, point5: f64, lo1: f64, hi1: f64, lo5: f64, hi5: f64,
    actual: f64, prev: f64, actual5: Option<f64>,
}
struct Roll {
    past: Vec<Bands3>, fut: Vec<Bands3>,
    mae: (f64, f64, f64), history: Vec<HistRec>,
}
fn iso_week(d: Date) -> (i64, i64) {
    // ISO year/week from days (Thursday rule)
    let days = d.days();
    let dow = (days + 3).rem_euclid(7); // Mon=0
    let thursday = days - dow + 3;
    let iso_year = civil_from_days(thursday).y;
    let jan1 = days_from_civil(iso_year, 1, 1);
    let jan1_dow = (jan1 + 3).rem_euclid(7);
    let first_thursday = jan1 - jan1_dow + 3;
    (iso_year, (thursday - first_thursday) / 7 + 1)
}
fn vt_roll(dates: &[String], y: &[f64]) -> Roll {
    let n = y.len();
    let (mut e1a, mut e1b, mut e5a, mut e5b) =
        (Vec::new(), Vec::new(), Vec::new(), Vec::new());
    let (mut ea1, mut ea5, mut eb1, mut eb5) =
        (Vec::new(), Vec::new(), Vec::new(), Vec::new());
    let (mut em1, mut em5) = (Vec::new(), Vec::new());
    let (mut z1, mut z5): (Vec<(f64, f64)>, Vec<(f64, f64)>) =
        (Vec::new(), Vec::new());
    let (mut w1, mut w5) = (0.5f64, 0.5f64);
    let (mut lam1, mut lam5) = (0.0f64, 0.0f64);
    let mut prev_wk: Option<(i64, i64)> = None;
    #[derive(Clone)]
    struct Stored { fa1: f64, fb1: f64, fa5: f64, fb5: f64,
                    base5050_1: f64, base5050_5: f64, st: f64 }
    let mut store_map: HashMap<usize, Stored> = HashMap::new();
    let mut past = Vec::new();
    let mut history = Vec::new();
    let mut live: Option<(FitA, (f64, f64), f64)> = None;
    let band = |point: f64, errs: &[f64]| -> Band {
        let tail = &errs[errs.len().saturating_sub(120)..];
        let mut s = tail.to_vec();
        s.sort_by(|a, b| a.partial_cmp(b).unwrap());
        (point + vt_quantile(&s, 0.10).min(0.0), point,
         point + vt_quantile(&s, 0.90).max(0.0))
    };
    for b in 120..=n {
        let hist = &y[b - 120..b];
        let fa_fit = vt_fit_a(hist);
        let fb_fit = vt_fit_b(hist);
        let (fa1, fb1) = (vt_a(&fa_fit, 1), fb_fit.0 + fb_fit.1);
        let fa5 = (1..=5).map(|h| vt_a(&fa_fit, h)).sum::<f64>() / 5.0;
        let fb5 = (1..=5).map(|h| fb_fit.0 + fb_fit.1 * h as f64)
            .sum::<f64>() / 5.0;
        let st_b = (y[b - 5..b].iter().sum::<f64>() / 5.0)
            / (y[b - 20..b].iter().sum::<f64>() / 20.0) - 1.0;
        if let Some(p) = store_map.get(&(b - 1)).cloned() {
            e1a.push(y[b - 1] - p.fa1);
            e1b.push(y[b - 1] - p.fb1);
            ea1.push(y[b - 1] - p.fa1);
            eb1.push(y[b - 1] - p.fb1);
            em1.push(y[b - 1] - p.base5050_1);
            z1.push((p.st, y[b - 1] / p.base5050_1 - 1.0));
            if b + 4 <= n {
                let a5 = y[b - 1..b + 4].iter().sum::<f64>() / 5.0;
                e5a.push(a5 - p.fa5);
                e5b.push(a5 - p.fb5);
                ea5.push(a5 - p.fa5);
                eb5.push(a5 - p.fb5);
                em5.push(a5 - p.base5050_5);
                z5.push((p.st, a5 / p.base5050_5 - 1.0));
            }
        }
        let wk = Date::parse(&dates[b - 1]).map(iso_week);
        if wk != prev_wk {
            w1 = vt_inv_mae_weight(
                &e1a[e1a.len().saturating_sub(40)..],
                &e1b[e1b.len().saturating_sub(40)..]);
            w5 = vt_inv_mae_weight(
                &e5a[e5a.len().saturating_sub(40)..],
                &e5b[e5b.len().saturating_sub(40)..]);
            prev_wk = wk;
        }
        lam1 = vt_fit_lambda(&z1[z1.len().saturating_sub(120)..]);
        lam5 = vt_fit_lambda(&z5[z5.len().saturating_sub(120)..]);
        let base1 = w1 * fa1 + (1.0 - w1) * fb1;
        let base5 = w5 * fa5 + (1.0 - w5) * fb5;
        let base5050_1 = 0.5 * fa1 + 0.5 * fb1;
        let base5050_5 = 0.5 * fa5 + 0.5 * fb5;
        let point1 = base1 * (1.0 + lam1 * st_b);
        let point5 = base5 * (1.0 + lam5 * st_b);
        let band1 = Bands3 { a: band(fa1, &ea1), b: band(fb1, &eb1),
                             m: band(point1, &em1) };
        let band5 = Bands3 { a: band(fa5, &ea5), b: band(fb5, &eb5),
                             m: band(point5, &em5) };
        store_map.insert(b, Stored { fa1, fb1, fa5, fb5,
            base5050_1, base5050_5, st: st_b });
        if b == n {
            live = Some((fa_fit, fb_fit, st_b));
        } else {
            if b >= n - 30 {
                past.push(band1.clone());
            }
            history.push(HistRec {
                point1, point5,
                lo1: band1.m.0, hi1: band1.m.2,
                lo5: band5.m.0, hi5: band5.m.2,
                actual: y[b], prev: y[b - 1],
                actual5: if b + 5 <= n {
                    Some(y[b..b + 5].iter().sum::<f64>() / 5.0)
                } else { None },
            });
        }
    }
    let (fa_fit, fb_fit, st_n) = live.unwrap();
    let mut fut = Vec::new();
    for h in 1..=5i64 {
        let fa_h = vt_a(&fa_fit, h);
        let fb_h = fb_fit.0 + fb_fit.1 * h as f64;
        let (w, lam, ea, eb, em) = if h == 1 {
            (w1, lam1, &ea1, &eb1, &em1)
        } else {
            (w5, lam5, &ea5, &eb5, &em5)
        };
        let point_h = (w * fa_h + (1.0 - w) * fb_h) * (1.0 + lam * st_n);
        fut.push(Bands3 { a: band(fa_h, ea), b: band(fb_h, eb),
                          m: band(point_h, em) });
    }
    let mae120 = |errs: &[f64]| {
        let tail = &errs[errs.len().saturating_sub(120)..];
        if tail.is_empty() { 0.0 }
        else { tail.iter().map(|e| e.abs()).sum::<f64>() / tail.len() as f64 }
    };
    Roll { past, fut, mae: (mae120(&ea1), mae120(&eb1), mae120(&em1)),
           history }
}
fn vt_window_cov(history: &[HistRec], n_origins: usize) -> (f64, f64) {
    let recs = &history[history.len().saturating_sub(n_origins)..];
    let (mut n1, mut cov1, mut n5, mut cov5) = (0, 0, 0, 0);
    for r in recs {
        n1 += 1;
        if r.lo1 <= r.actual && r.actual <= r.hi1 { cov1 += 1; }
        if let Some(a5) = r.actual5 {
            n5 += 1;
            if r.lo5 <= a5 && a5 <= r.hi5 { cov5 += 1; }
        }
    }
    (if n1 > 0 { 100.0 * cov1 as f64 / n1 as f64 } else { 0.0 },
     if n5 > 0 { 100.0 * cov5 as f64 / n5 as f64 } else { 0.0 })
}
pub fn market_cn_compute(dates: &[String], values: &[f64])
    -> Result<Value, String> {
    let n = values.len();
    if n < 270 {
        return Err("turnover series too short".into());
    }
    let roll = vt_roll(dates, values);
    let past = &roll.past[roll.past.len().saturating_sub(10)..];
    let band_json = |get: fn(&Bands3) -> Band| -> Value {
        json!({
            "lo": past.iter().map(|p| py_round(get(p).0, 0))
                .chain(roll.fut.iter().map(|f| py_round(get(f).0, 0)))
                .collect::<Vec<_>>(),
            "mid": past.iter().map(|p| py_round(get(p).1, 0))
                .chain(roll.fut.iter().map(|f| py_round(get(f).1, 0)))
                .collect::<Vec<_>>(),
            "hi": past.iter().map(|p| py_round(get(p).2, 0))
                .chain(roll.fut.iter().map(|f| py_round(get(f).2, 0)))
                .collect::<Vec<_>>(),
        })
    };
    let mut coverage = (0i64, 0i64, 0i64);
    for (i, p) in roll.past.iter().enumerate() {
        let actual = values[n - 30 + i];
        if p.a.0 <= actual && actual <= p.a.2 { coverage.0 += 1; }
        if p.b.0 <= actual && actual <= p.b.2 { coverage.1 += 1; }
        if p.m.0 <= actual && actual <= p.m.2 { coverage.2 += 1; }
    }
    let ma20_all = vt_ma20(values);
    let ma20 = &ma20_all[ma20_all.len() - 10..];
    let mids5: Vec<f64> = roll.fut.iter().map(|f| py_round(f.m.1, 0))
        .collect();
    let m5 = mids5.iter().sum::<f64>() / mids5.len() as f64;
    let last = values[n - 1];
    let last_md = &dates[n - 1][5..];
    let concl = if m5 < last * 0.95 {
        json!({"key": "down", "text": format!(
            "缩量回落：未来 5 日混合中枢约 {:.2} 万亿，低于 {} 的 {:.2} 万亿",
            m5 / 10000.0, last_md, last / 10000.0)})
    } else if m5 > last * 1.05 {
        json!({"key": "up", "text": format!(
            "量能放大：未来 5 日混合中枢约 {:.2} 万亿，高于 {} 的 {:.2} 万亿",
            m5 / 10000.0, last_md, last / 10000.0)})
    } else {
        json!({"key": "flat", "text": format!(
            "量能持平：未来 5 日混合中枢约 {:.2} 万亿，与 {} 的 {:.2} 万亿接近",
            m5 / 10000.0, last_md, last / 10000.0)})
    };
    let (cov1, cov5) = vt_window_cov(&roll.history, 119);
    let mut fut_dates = Vec::new();
    let mut d = Date::parse(&dates[n - 1]).unwrap();
    while fut_dates.len() < 5 {
        d = d.add(1);
        if is_cn_trading_day(d) {
            fut_dates.push(d.iso());
        }
    }
    Ok(json!({
        "as_of": dates[n - 1],
        "latest": py_round(last, 1), "prev": py_round(values[n - 2], 1),
        "change_pct": if values[n - 2] != 0.0 {
            json!(py_round((last - values[n - 2]) / values[n - 2] * 100.0, 2))
        } else { Value::Null },
        "ma20_last": py_round(ma20[ma20.len() - 1], 1),
        "dates": dates[n - 10..],
        "actual": values[n - 10..].iter().map(|v| py_round(*v, 1))
            .collect::<Vec<_>>(),
        "ma20": ma20.iter().map(|v| py_round(*v, 1)).collect::<Vec<_>>(),
        "future_dates": fut_dates,
        "bands": {"A": band_json(|p| p.a), "B": band_json(|p| p.b),
                  "M": band_json(|p| p.m)},
        "mae": {"A": py_round(roll.mae.0, 1), "B": py_round(roll.mae.1, 1),
                "M": py_round(roll.mae.2, 1)},
        "conclusion": concl,
        "coverage30": {"A": coverage.0, "B": coverage.1, "M": coverage.2},
        "backtest": {"mixed_next_day": py_round(cov1, 1),
                     "mixed_5d": py_round(cov5, 1),
                     "window": format!("120 天回测（截至 {}）", dates[n - 1])},
        "source": "上证+深证成交额（Baostock 种子数据，东财日更）",
    }))
}
pub fn cn_expected_asof(now: i64) -> String {
    let now_cn = cn(now);
    let mut d = now_cn.date;
    if now_cn.hour < 15 {
        d = d.add(-1);
    }
    while !is_cn_trading_day(d) {
        d = d.add(-1);
    }
    d.iso()
}
pub fn market_cn_load(store: &Store, base_dir: &str)
    -> (Vec<String>, Vec<f64>) {
    let mut rows = store.query_map(
        "SELECT date,amount_yi FROM market_cn_turnover ORDER BY date", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)));
    if rows.is_empty() {
        if let Ok(text) = std::fs::read_to_string(
            seed_path(base_dir, "market_cn_turnover_seed.json")) {
            if let Ok(seed) = serde_json::from_str::<Vec<Value>>(&text) {
                let inserts: Vec<(String, f64)> = seed.iter()
                    .filter_map(|r| Some((r["date"].as_str()?.to_string(),
                                          r["amount_yi"].as_f64()?)))
                    .collect();
                store.writer.with_conn("market_cn seed", |conn| {
                    for (d, v) in &inserts {
                        conn.execute(
                            "INSERT OR IGNORE INTO market_cn_turnover\
                             (date,amount_yi) VALUES(?1,?2)",
                            rusqlite::params![d, v])?;
                    }
                    Ok(0)
                });
                rows = if store.writer.enabled() {
                    store.query_map(
                        "SELECT date,amount_yi FROM market_cn_turnover \
                         ORDER BY date", &[],
                        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)))
                } else { inserts };
            }
        }
    }
    (rows.iter().map(|r| r.0.clone()).collect(),
     rows.iter().map(|r| r.1).collect())
}
fn market_cn_verify(store: &Store, payload: &Value, now: i64) -> Value {
    let fut_dates: Vec<String> = payload["future_dates"].as_array()
        .cloned().unwrap_or_default().iter()
        .filter_map(|v| v.as_str().map(|s| s.to_string())).collect();
    let dates: Vec<String> = payload["dates"].as_array()
        .cloned().unwrap_or_default().iter()
        .filter_map(|v| v.as_str().map(|s| s.to_string())).collect();
    let n_past = dates.len();
    let lo = payload["bands"]["M"]["lo"].as_array().cloned().unwrap_or_default();
    let hi = payload["bands"]["M"]["hi"].as_array().cloned().unwrap_or_default();
    let issued_on = cn(now).date.iso();
    let inserts: Vec<(String, f64, f64)> = fut_dates.iter().enumerate()
        .filter_map(|(i, d)| Some((d.clone(),
            lo.get(n_past + i)?.as_f64()?, hi.get(n_past + i)?.as_f64()?)))
        .collect();
    store.writer.with_conn("market_cn verify", |conn| {
        for (d, l, h) in &inserts {
            conn.execute(
                "INSERT OR IGNORE INTO market_cn_forecasts\
                 (date,lo,hi,issued_on) VALUES(?1,?2,?3,?4)",
                rusqlite::params![d, l, h, issued_on])?;
        }
        Ok(0)
    });
    let mut fc: HashMap<String, (f64, f64)> = store.query_map(
        "SELECT date,lo,hi FROM market_cn_forecasts", &[],
        |r| Ok((r.get::<_, String>(0)?,
                (r.get::<_, f64>(1)?, r.get::<_, f64>(2)?))))
        .into_iter().collect();
    if !store.writer.enabled() {
        for (d, l, h) in &inserts {
            fc.entry(d.clone()).or_insert((*l, *h));
        }
    }
    let actual_by: HashMap<String, f64> = dates.iter().cloned()
        .zip(payload["actual"].as_array().cloned().unwrap_or_default()
            .iter().filter_map(|v| v.as_f64())).collect();
    let mut out_rows = Vec::new();
    let (mut hits, mut verified) = (0i64, 0i64);
    for d in dates.iter().chain(fut_dates.iter()) {
        let lo_hi = fc.get(d);
        let actual = actual_by.get(d);
        let verdict = match (lo_hi, actual) {
            (Some((l, h)), Some(a)) => {
                verified += 1;
                if l <= a && a <= h {
                    hits += 1;
                    json!("命中")
                } else if a < l {
                    json!(format!("偏低 {}%",
                        trim_num(py_round((l - a) / l * 100.0, 1))))
                } else {
                    json!(format!("偏高 {}%",
                        trim_num(py_round((a - h) / h * 100.0, 1))))
                }
            }
            _ => Value::Null,
        };
        out_rows.push(json!({"date": d,
            "lo": lo_hi.map(|(l, _)| py_round(*l, 1)),
            "hi": lo_hi.map(|(_, h)| py_round(*h, 1)),
            "actual": actual.map(|a| py_round(*a, 1)),
            "verdict": verdict}));
    }
    out_rows.reverse();
    json!({"rows": out_rows, "hits": hits, "verified": verified})
}
fn trim_num(v: f64) -> String {
    // Python str(round(x,1)) keeps one decimal ("3.0")
    format!("{v:.1}")
}
pub fn market_cn_recompute(store: &Store, base_dir: &str, now: i64)
    -> Result<(Value, bool), String> {
    let (dates, values) = market_cn_load(store, base_dir);
    let mut payload = market_cn_compute(&dates, &values)?;
    payload["verify"] = market_cn_verify(store, &payload, now);
    let stale = payload["as_of"].as_str().unwrap_or("")
        < cn_expected_asof(now).as_str();
    *store.bg.market_cn_cache.lock().unwrap() =
        Some((crate::store::now_f64(), payload.clone()));
    Ok((payload, stale))
}
fn fetch_em_index_amount(store: &Store, secid: &str, beg: &str, end: &str,
                         now: i64) -> BTreeMap<String, f64> {
    for host in ["push2his.eastmoney.com", "push2.eastmoney.com"] {
        if store.client.is_silenced_url(&format!("https://{host}/"),
                                        now as f64) {
            continue;
        }
        for attempt in 0..2 {
            let url = format!("https://{host}/api/qt/stock/kline/get?secid={secid}&klt=101&fqt=1&beg={beg}&end={end}&fields1=f1,f2,f3,f4,f5&fields2=f51,f57");
            if let Ok(resp) = store.client.get(
                &url, Some("https://quote.eastmoney.com/"), 8.0, &[],
                now as f64) {
                if let Some(data) = resp.json() {
                    let mut out = BTreeMap::new();
                    for kl in data["data"]["klines"].as_array()
                        .cloned().unwrap_or_default() {
                        if let Some(s) = kl.as_str() {
                            let f: Vec<&str> = s.split(',').collect();
                            if f.len() >= 2 {
                                if let Ok(amt) = f[1].parse::<f64>() {
                                    if amt > 0.0 {
                                        out.insert(f[0].to_string(),
                                                   amt / 1e8);
                                    }
                                }
                            }
                        }
                    }
                    if !out.is_empty() { return out; }
                }
            }
            if attempt == 0 {
                std::thread::sleep(
                    std::time::Duration::from_millis(500));
            }
        }
    }
    BTreeMap::new()
}
fn fetch_sina_today_amount(store: &Store, now: i64)
    -> HashMap<String, f64> {
    let mut out = HashMap::new();
    if let Ok(resp) = store.client.get(
        "https://hq.sinajs.cn/list=s_sh000001,s_sz399106",
        Some("https://finance.sina.com.cn/"), 8.0, &[], now as f64) {
        let text = resp.text_gbk(); // Python decode("gbk","replace")
        for (sym, secid) in [("s_sh000001", "1.000001"),
                             ("s_sz399106", "0.399106")] {
            let pat = format!("var hq_str_{sym}=\"");
            if let Some(pos) = text.find(&pat) {
                let rest = &text[pos + pat.len()..];
                if let Some(end) = rest.find('"') {
                    let fields: Vec<&str> = rest[..end].split(',').collect();
                    if fields.len() >= 6 {
                        if let Ok(amt) = fields[5].parse::<f64>() {
                            if amt > 0.0 {
                                out.insert(secid.to_string(), amt / 1e4);
                            }
                        }
                    }
                }
            }
        }
    }
    out
}
/// Baostock leg: no Rust equivalent (Python socket protocol via
/// the baostock package). Kept labelled, not faked: EM primary +
/// Sina today supplement only; historical gaps EM misses stay
/// missing until EM/Sina cover them. Impact + options in
/// docs/SHADOW.md (cutover precondition decision).
pub const BAOSTOCK_GAP: &str =
    "market CN Baostock backfill leg not ported (EM+Sina only)";
/// Refresh append (Eastmoney + Sina today; Baostock gap above).
pub fn market_cn_refresh_once(store: &Store, base_dir: &str, now: i64)
    -> bool {
    let (dates, values) = market_cn_load(store, base_dir);
    if dates.is_empty() { return false; }
    let before = (dates[dates.len() - 1].clone(), values[values.len() - 1]);
    let last = Date::parse(&dates[dates.len() - 1]).unwrap();
    let today = cn(now).date;
    if last.days() > today.days() { return false; }
    let beg = format!("{:04}{:02}{:02}", last.y, last.m, last.d);
    let end = format!("{:04}{:02}{:02}", today.y, today.m, today.d);
    let mut sh = fetch_em_index_amount(store, "1.000001", &beg, &end, now);
    let mut sz = fetch_em_index_amount(store, "0.399106", &beg, &end, now);
    let mut want = Vec::new();
    let mut d = last;
    while d.days() <= today.days() {
        if is_cn_trading_day(d) { want.push(d.iso()); }
        d = d.add(1);
    }
    let today_iso = today.iso();
    if want.contains(&today_iso)
        && (!sh.contains_key(&today_iso) || !sz.contains_key(&today_iso))
        && cn(now).hour >= 15 {
        let sina = fetch_sina_today_amount(store, now);
        if !sh.contains_key(&today_iso) {
            if let Some(v) = sina.get("1.000001") {
                sh.insert(today_iso.clone(), *v);
            }
        }
        if !sz.contains_key(&today_iso) {
            if let Some(v) = sina.get("0.399106") {
                sz.insert(today_iso.clone(), *v);
            }
        }
    }
    let new_dates: Vec<String> = sh.keys()
        .filter(|d| sz.contains_key(*d)).cloned().collect();
    if new_dates.is_empty() {
        return dates[dates.len() - 1] >= cn_expected_asof(now);
    }
    let rows: Vec<(String, f64)> = new_dates.iter()
        .map(|d| (d.clone(), py_round(sh[d] + sz[d], 1))).collect();
    store.writer.with_conn("market_cn append", |conn| {
        for (d, v) in &rows {
            conn.execute(
                "INSERT OR REPLACE INTO market_cn_turnover(date,amount_yi) \
                 VALUES(?1,?2)", rusqlite::params![d, v])?;
        }
        Ok(0)
    });
    let (dates2, values2) = market_cn_load(store, base_dir);
    if !dates2.is_empty()
        && (dates2[dates2.len() - 1].clone(), values2[values2.len() - 1])
            != before {
        let _ = market_cn_recompute(store, base_dir, now);
    }
    dates2.last().map(|d| d.as_str() >= cn_expected_asof(now).as_str())
        .unwrap_or(false)
}
pub fn market_cn_payload(store: &Store, base_dir: &str, now: i64)
    -> Result<(Value, bool), String> {
    {
        let cache = store.bg.market_cn_cache.lock().unwrap();
        if let Some((at, payload)) = &*cache {
            if now as f64 - at < 3600.0 {
                let stale = payload["as_of"].as_str().unwrap_or("")
                    < cn_expected_asof(now).as_str();
                return Ok((payload.clone(), stale));
            }
        }
    }
    match market_cn_recompute(store, base_dir, now) {
        Ok((payload, stale)) => {
            if stale && store.bg.enabled && store.writer.enabled()
                && store.client.enabled() {
                let mut refreshing =
                    store.bg.market_cn_refreshing.lock().unwrap();
                if !*refreshing {
                    *refreshing = true;
                    let store2 = store.clone();
                    let base = base_dir.to_string();
                    std::thread::spawn(move || {
                        let _ = market_cn_refresh_once(
                            &store2, &base, crate::now_epoch());
                        *store2.bg.market_cn_refreshing.lock().unwrap()
                            = false;
                    });
                }
            }
            Ok((payload, stale))
        }
        Err(_) => {
            let cache = store.bg.market_cn_cache.lock().unwrap();
            match &*cache {
                Some((_, payload)) => Ok((payload.clone(), true)),
                None => Err("A股量潮数据暂不可用，请稍后重试".into()),
            }
        }
    }
}

// ---------------- ETF flow ----------------
pub const ETF_SH: &[&str] = &["510300","510310","510330","510050",
    "510180","510500","512500","512100","560010","588000","588080",
    "510100","515800","560050"];
pub const ETF_SZ: &[&str] = &["159919","159845","159629","159915",
    "159977","159901"];
pub fn etf_codes() -> Vec<&'static str> {
    ETF_SH.iter().chain(ETF_SZ.iter()).copied().collect()
}
pub fn etf_adj_delta(shares: f64, shares_prev: f64, nav: f64,
                     nav_prev: f64) -> f64 {
    let sr = shares / shares_prev;
    let nr = nav / nav_prev;
    let inv = nav_prev / nav;
    if (sr - 1.0).abs() > 0.15
        && ((sr - inv).abs() / inv < 0.08
            || ((nr - 1.0).abs() > 0.22 && (sr - 1.0) * (nr - 1.0) < 0.0)) {
        shares - shares_prev * inv
    } else {
        shares - shares_prev
    }
}
pub fn etf_state(f5_pct: Option<f64>, hs5: Option<f64>,
                 hs20: Option<f64>) -> &'static str {
    match f5_pct {
        None => "none",
        Some(p) if p < 90.0 => "none",
        _ => {
            if hs5.map(|v| v <= -0.03).unwrap_or(false) {
                "a_prime"
            } else if hs20.map(|v| v >= 0.08).unwrap_or(false) {
                "d_warn"
            } else { "none" }
        }
    }
}
fn etf_import_seed(store: &Store, base_dir: &str) -> usize {
    let Ok(text) = std::fs::read_to_string(
        seed_path(base_dir, "etf_flow_seed.json")) else { return 0 };
    let Ok(seed) = serde_json::from_str::<Value>(&text) else { return 0 };
    let dates = seed["dates"].as_array().cloned().unwrap_or_default();
    let names = seed["names"].clone();
    let mut rows: Vec<(String, String, Option<f64>, Option<f64>,
                       Option<String>)> = Vec::new();
    for code in seed["codes"].as_array().cloned().unwrap_or_default() {
        let Some(code) = code.as_str() else { continue };
        let shares = seed["shares"][code].as_array().cloned()
            .unwrap_or_default();
        let nav = seed["nav"][code].as_array().cloned().unwrap_or_default();
        for i in 0..dates.len() {
            rows.push((dates[i].as_str().unwrap_or("").to_string(),
                code.to_string(),
                shares.get(i).and_then(|v| v.as_f64()),
                nav.get(i).and_then(|v| v.as_f64()),
                names[code].as_str().map(|s| s.to_string())));
        }
    }
    let hs_dates = seed["hs300_dates"].as_array().cloned().unwrap_or_default();
    let hs_close = seed["hs300_close"].as_array().cloned().unwrap_or_default();
    let hs: Vec<(String, f64)> = hs_dates.iter().zip(hs_close.iter())
        .filter_map(|(d, c)| Some((d.as_str()?.to_string(), c.as_f64()?)))
        .collect();
    let n = rows.len();
    store.writer.with_conn("etf seed", |conn| {
        for (d, c, s, nv, name) in &rows {
            conn.execute(
                "INSERT OR IGNORE INTO etf_flow_daily\
                 (date,code,shares,nav,name) VALUES(?1,?2,?3,?4,?5)",
                rusqlite::params![d, c, s, nv, name])?;
        }
        for (d, c) in &hs {
            conn.execute(
                "INSERT OR IGNORE INTO etf_flow_index(date,hs300_close) \
                 VALUES(?1,?2)", rusqlite::params![d, c])?;
        }
        Ok(0)
    });
    n
}
/// _etf_flow_recompute: rebuild agg from raw tables.
pub fn etf_recompute(store: &Store, now: i64) -> usize {
    #[derive(Clone)]
    struct Day { shares: Option<f64>, nav: Option<f64>,
                 name: Option<String> }
    let mut raw: BTreeMap<String, HashMap<String, Day>> = BTreeMap::new();
    for (date, code, shares, nav, name) in store.query_map(
        "SELECT date,code,shares,nav,name FROM etf_flow_daily", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, Option<f64>>(2)?, r.get::<_, Option<f64>>(3)?,
                r.get::<_, Option<String>>(4)?))) {
        raw.entry(date).or_default().insert(code,
            Day { shares, nav, name });
    }
    let index: HashMap<String, f64> = store.query_map(
        "SELECT date,hs300_close FROM etf_flow_index", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)))
        .into_iter().collect();
    let mut minute: HashMap<String, HashMap<String, f64>> = HashMap::new();
    for (date, bucket, cum) in store.query_map(
        "SELECT date,bucket,cum_amount FROM etf_flow_minute", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, f64>(2)?))) {
        minute.entry(date).or_default().insert(bucket, cum);
    }
    let codes = etf_codes();
    let dates: Vec<String> = raw.keys().cloned().collect();
    let (mut flow, mut aum, mut top, mut coverage) = (
        HashMap::<String, f64>::new(), HashMap::<String, f64>::new(),
        HashMap::<String, (String, Option<String>, f64)>::new(),
        HashMap::<String, usize>::new());
    for (i, d) in dates.iter().enumerate() {
        let day = &raw[d];
        let have: Vec<&&str> = codes.iter().filter(|c| {
            day.get(**c).map(|x| x.shares.is_some() && x.nav.is_some())
                .unwrap_or(false)
        }).collect();
        coverage.insert(d.clone(), have.len());
        if have.len() < codes.len() { continue; }
        aum.insert(d.clone(), codes.iter()
            .map(|c| day[*c].shares.unwrap() * day[*c].nav.unwrap()).sum());
        if i == 0 { continue; }
        let prev = &raw[&dates[i - 1]];
        if coverage[&dates[i - 1]] < codes.len() { continue; }
        let mut per_code: Vec<(&str, f64)> = Vec::new();
        for c in &codes {
            let delta = etf_adj_delta(day[*c].shares.unwrap(),
                prev[*c].shares.unwrap(), day[*c].nav.unwrap(),
                prev[*c].nav.unwrap());
            per_code.push((c, delta * day[*c].nav.unwrap()));
        }
        flow.insert(d.clone(), per_code.iter().map(|p| p.1).sum());
        let tc = per_code.iter()
            .max_by(|a, b| a.1.partial_cmp(&b.1).unwrap()).unwrap();
        top.insert(d.clone(), (tc.0.to_string(),
                               day[tc.0].name.clone(), tc.1));
    }
    let mut f5: HashMap<String, f64> = HashMap::new();
    for i in 5..dates.len() {
        let win = &dates[i - 4..=i];
        if win.iter().all(|w| flow.contains_key(w))
            && aum.contains_key(&dates[i - 5]) {
            f5.insert(dates[i].clone(),
                win.iter().map(|w| flow[w]).sum::<f64>()
                    / aum[&dates[i - 5]]);
        }
    }
    let f5_dates: Vec<&String> = dates.iter().filter(|d| f5.contains_key(*d))
        .collect();
    let mut rows = Vec::new();
    for (i, d) in dates.iter().enumerate() {
        let complete = flow.contains_key(d);
        let pct = if let Some(v) = f5.get(d) {
            let j = f5_dates.iter().position(|x| *x == d).unwrap();
            if j >= 249 {
                let window = &f5_dates[j - 249..=j];
                Some(100.0 * window.iter()
                    .filter(|x| f5[**x] <= *v).count() as f64 / 250.0)
            } else { None }
        } else { None };
        let leg = |n: usize| -> Option<f64> {
            if i < n { return None; }
            let cur = index.get(d)?;
            let base = index.get(&dates[i - n])?;
            Some(cur / base - 1.0)
        };
        let (hs5, hs20) = (leg(5), leg(20));
        let mins = minute.get(d);
        let day_amount = mins.and_then(|m| m.get("15:00").copied());
        let tail = match (day_amount, mins.and_then(|m| m.get("14:30"))) {
            (Some(da), Some(m1430)) if da != 0.0 =>
                Some((da - m1430) / da),
            _ => None,
        };
        let (tc, tname, tflow) = top.get(d)
            .map(|(c, n, f)| (Some(c.clone()), n.clone(), Some(*f)))
            .unwrap_or((None, None, None));
        rows.push((d.clone(), coverage[d] as i64, complete as i64,
            flow.get(d).copied(), tc, tname, tflow,
            aum.get(d).copied(), f5.get(d).copied(), pct, hs5, hs20,
            if complete { Some(etf_state(pct, hs5, hs20).to_string()) }
            else { None },
            tail, day_amount));
    }
    let n = rows.len();
    store.writer.with_conn("etf recompute", |conn| {
        conn.execute("DELETE FROM etf_flow_agg", [])?;
        for r in &rows {
            conn.execute(
                "INSERT INTO etf_flow_agg(date,coverage,complete,net_flow,\
                 top_code,top_name,top_flow,aum,f5,f5_pct,hs300_5d,\
                 hs300_20d,state,tail_ratio,day_amount,updated_at) \
                 VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,\
                 ?14,?15,?16)",
                rusqlite::params![r.0, r.1, r.2, r.3, r.4, r.5, r.6, r.7,
                    r.8, r.9, r.10, r.11, r.12, r.13, r.14, now as f64])?;
        }
        Ok(0)
    });
    n
}
pub fn parse_sse(payload: &Value) -> HashMap<String, (f64, Option<String>)> {
    let mut out = HashMap::new();
    for row in payload["result"].as_array().cloned().unwrap_or_default() {
        let code = row["SEC_CODE"].as_str().unwrap_or("").trim();
        if ETF_SH.contains(&code) {
            if let Some(vol) = fnum(row.get("TOT_VOL")) {
                let name = row["SEC_NAME"].as_str()
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty());
                out.insert(code.to_string(), (vol * 10000.0, name));
            }
        }
    }
    out
}
/// SZSE xlsx via system unzip -p + inline-string XML cell scan.
pub fn parse_szse_xlsx(content: &[u8])
    -> BTreeMap<String, HashMap<String, (f64, Option<String>)>> {
    use std::io::Write;
    let mut out: BTreeMap<String, HashMap<String, (f64, Option<String>)>> =
        BTreeMap::new();
    let tmp = std::env::temp_dir().join(format!(
        "fund-szse-{}-{}", std::process::id(),
        std::time::SystemTime::now().duration_since(
            std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0)));
    if std::fs::write(&tmp, content).is_err() { return out; }
    let run = std::process::Command::new("unzip")
        .args(["-p", &tmp.to_string_lossy(), "xl/worksheets/sheet1.xml"])
        .output();
    let _ = std::fs::remove_file(&tmp);
    let Ok(run) = run else { return out };
    if !run.status.success() { return out; }
    let xml = String::from_utf8_lossy(&run.stdout).into_owned();
    for row_xml in xml.split("<row").skip(1) {
        let row_end = row_xml.find("</row>").unwrap_or(row_xml.len());
        let row_xml = &row_xml[..row_end];
        let mut cells: Vec<String> = Vec::new();
        let mut rest = row_xml;
        while let Some(pos) = rest.find("<c ") .or_else(|| rest.find("<c>")) {
            rest = &rest[pos..];
            let Some(cell_end) = rest.find("</c>") else { break };
            let cell = &rest[..cell_end];
            let text = extract_xml_text(cell, "t")
                .or_else(|| extract_xml_text(cell, "v"))
                .unwrap_or_default();
            cells.push(text.trim().to_string());
            rest = &rest[cell_end + 4..];
        }
        if cells.len() < 4 { continue; }
        let (d, code, name, shares) =
            (&cells[0], &cells[1], &cells[2], &cells[3]);
        let date_ok = d.len() == 10
            && d.as_bytes().get(4) == Some(&b'-')
            && d.as_bytes().get(7) == Some(&b'-');
        if ETF_SZ.contains(&code.as_str()) && date_ok {
            if let Ok(v) = shares.replace(',', "").parse::<f64>() {
                out.entry(d.clone()).or_default().insert(code.clone(),
                    (v, if name.is_empty() { None }
                        else { Some(name.clone()) }));
            }
        }
    }
    let _ = std::io::stdout().flush();
    out
}
fn extract_xml_text(xml: &str, tag: &str) -> Option<String> {
    let open = format!("<{tag}>");
    let pos = xml.find(&open)?;
    let rest = &xml[pos + open.len()..];
    let end = rest.find(&format!("</{tag}>"))?;
    Some(xml_unescape(&rest[..end]))
}
fn xml_unescape(s: &str) -> String {
    s.replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", "\"").replace("&apos;", "'")
        .replace("&amp;", "&")
}
pub fn parse_sina_kline(text: &str) -> Vec<Value> {
    let t = text.trim();
    let Some(start) = t.find("=([") else { return Vec::new() };
    let rest = &t[start + 2..];
    let Some(end) = rest.rfind("]);") .or_else(|| rest.rfind("])")) else {
        return Vec::new() };
    serde_json::from_str(&rest[..end + 1]).unwrap_or_default()
}
fn etf_upsert_daily(store: &Store, day: &str, code: &str,
                    shares: Option<f64>, nav: Option<f64>,
                    name: Option<&str>) {
    store.writer.with_conn("etf daily upsert", |conn| conn.execute(
        "INSERT INTO etf_flow_daily(date,code,shares,nav,name) \
         VALUES(?1,?2,?3,?4,?5) ON CONFLICT(date,code) DO UPDATE SET \
         shares=COALESCE(excluded.shares,shares),\
         nav=COALESCE(excluded.nav,nav),\
         name=COALESCE(excluded.name,name)",
        rusqlite::params![day, code, shares, nav, name]));
}
fn etf_fetch_minutes(store: &Store, code: &str, now: i64)
    -> Vec<(String, String, f64)> {
    let sym = format!("{}{code}", if ETF_SH.contains(&code) { "sh" }
        else { "sz" });
    let url = format!("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/CN_MarketDataService.getKLineData?symbol={sym}&scale=5&ma=no&datalen=1023");
    let Ok(resp) = store.client.get(&url,
        Some("https://finance.sina.com.cn/"), 20.0, &[], now as f64)
    else { return Vec::new() };
    parse_sina_kline(&resp.text()).iter().filter_map(|b| {
        let day = b["day"].as_str()?;
        if day.len() >= 16 {
            Some((day[..10].to_string(), day[11..16].to_string(),
                  fnum(b.get("amount")).unwrap_or(0.0)))
        } else { None }
    }).collect()
}
/// All 20 ETF minute bars in parallel (3 workers = sina_kline
/// concurrency; Python gathers all 20). Serial was 57s on the
/// etf-flow handler path; 5 workers expired in the ticket wait.
fn etf_minutes_all(store: &Store, now: i64)
    -> HashMap<String, Vec<(String, String, f64)>> {
    let queue = std::sync::Arc::new(std::sync::Mutex::new(
        std::collections::VecDeque::from(etf_codes())));
    let results = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let mut handles = Vec::new();
    for _ in 0..3 {
        let (store, queue, results) =
            (store.clone(), queue.clone(), results.clone());
        handles.push(std::thread::spawn(move || loop {
            let code = queue.lock().unwrap().pop_front();
            let Some(code) = code else { break };
            let bars = etf_fetch_minutes(&store, code, now);
            if !bars.is_empty() {
                results.lock().unwrap().push((code.to_string(), bars));
            }
        }));
    }
    for h in handles { let _ = h.join(); }
    let out = results.lock().unwrap().clone().into_iter().collect();
    out
}
pub fn etf_basket_cum(per_code: &HashMap<String, Vec<(String, String, f64)>>)
    -> BTreeMap<String, BTreeMap<String, f64>> {
    let mut by_day: BTreeMap<String,
        HashMap<String, HashMap<String, f64>>> = BTreeMap::new();
    for (code, bars) in per_code {
        let mut days: HashMap<String, HashMap<String, f64>> = HashMap::new();
        for (d, bucket, amount) in bars {
            days.entry(d.clone()).or_default()
                .insert(bucket.clone(), *amount);
        }
        for (d, buckets) in days {
            if buckets.len() >= 40 {
                by_day.entry(d).or_default().insert(code.clone(), buckets);
            }
        }
    }
    let mut out = BTreeMap::new();
    for (d, codes) in by_day {
        if codes.len() < etf_codes().len() { continue; }
        let mut buckets: Vec<String> = codes.values()
            .flat_map(|cb| cb.keys().cloned()).collect();
        buckets.sort();
        buckets.dedup();
        let mut cum: HashMap<String, f64> = codes.keys()
            .map(|c| (c.clone(), 0.0)).collect();
        let mut curve = BTreeMap::new();
        for bucket in buckets {
            for (c, cb) in &codes {
                *cum.get_mut(c).unwrap() += cb.get(&bucket).copied()
                    .unwrap_or(0.0);
            }
            curve.insert(bucket, cum.values().sum());
        }
        out.insert(d, curve);
    }
    out
}
/// _etf_flow_once.
pub fn etf_flow_once(store: &Store, base_dir: &str, now: i64) -> Value {
    let today = cn(now).date;
    let empty = store.query_one(
        "SELECT COUNT(*) FROM etf_flow_daily", &[],
        |r| r.get::<_, i64>(0)).unwrap_or(0) == 0;
    let seeded = if empty { etf_import_seed(store, base_dir) } else { 0 };
    let have: HashSet<(String, String)> = store.query_map(
        "SELECT date,code FROM etf_flow_daily WHERE shares IS NOT NULL \
         AND nav IS NOT NULL", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))
        .into_iter().collect();
    let mut want = Vec::new();
    for back in (0..=14).rev() {
        let d = today.add(-back);
        if is_cn_trading_day(d) {
            want.push(d.iso());
        }
    }
    let missing: Vec<String> = want.into_iter().filter(|d| {
        etf_codes().iter()
            .filter(|c| have.contains(&(d.clone(), c.to_string())))
            .count() < etf_codes().len()
    }).collect();
    let (mut n_sse, mut n_szse, mut n_nav) = (0usize, 0usize, 0usize);
    if !missing.is_empty() && store.client.enabled() {
        for d in &missing {
            let url = format!("https://query.sse.com.cn/commonQuery.do?isPagination=true&pageHelp.pageSize=10000&pageHelp.pageNo=1&pageHelp.beginPage=1&pageHelp.cacheSize=1&pageHelp.endPage=1&sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE={d}");
            match store.client.get(&url, Some("https://www.sse.com.cn/"),
                                   20.0, &[], now as f64) {
                Ok(resp) => {
                    if let Some(payload) = resp.json() {
                        let got = parse_sse(&payload);
                        n_sse += got.len();
                        for (code, (shares, name)) in got {
                            etf_upsert_daily(store, d, &code, Some(shares),
                                             None, name.as_deref());
                        }
                    }
                }
                Err(e) => store.writer.log_error("etf-flow",
                    &format!("sse {d}: {e}"), now as f64),
            }
            std::thread::sleep(std::time::Duration::from_millis(300));
        }
        let url = format!("https://www.szse.cn/api/report/ShowReport?SHOWTYPE=xlsx&CATALOGID=scsj_fund_jjgm&TABKEY=tab1&txtStart={}&txtEnd={}&jjlb=ETF&random=0.42",
            missing[0], missing[missing.len() - 1]);
        match store.client.get(&url,
            Some("https://www.szse.cn/market/fund/volume/etf/index.html"),
            30.0, &[], now as f64) {
            Ok(resp) => {
                for (d, codes) in parse_szse_xlsx(&resp.body) {
                    if missing.contains(&d) {
                        for (code, (shares, name)) in codes {
                            etf_upsert_daily(store, &d, &code,
                                Some(shares), None, name.as_deref());
                            n_szse += 1;
                        }
                    }
                }
            }
            Err(e) => store.writer.log_error("etf-flow",
                &format!("szse: {e}"), now as f64),
        }
        for code in etf_codes() {
            if missing.iter().all(|d|
                have.contains(&(d.clone(), code.to_string()))) {
                continue;
            }
            let navs = etf_fetch_nav(store, code, now);
            for (d, nav) in navs {
                if missing.contains(&d) {
                    etf_upsert_daily(store, &d, code, None, Some(nav), None);
                    n_nav += 1;
                }
            }
            std::thread::sleep(std::time::Duration::from_millis(200));
        }
    }
    if store.client.enabled() {
        let url = "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/CN_MarketDataService.getKLineData?symbol=sh000300&scale=240&ma=no&datalen=30";
        if let Ok(resp) = store.client.get(url,
            Some("https://finance.sina.com.cn/"), 20.0, &[], now as f64) {
            let closes: Vec<(String, f64)> = parse_sina_kline(&resp.text())
                .iter().filter_map(|b| Some((
                    b["day"].as_str()?.get(..10)?.to_string(),
                    fnum(b.get("close"))?))).collect();
            store.writer.with_conn("etf hs300", |conn| {
                for (d, c) in &closes {
                    conn.execute(
                        "INSERT INTO etf_flow_index(date,hs300_close) \
                         VALUES(?1,?2) ON CONFLICT(date) DO UPDATE SET \
                         hs300_close=excluded.hs300_close",
                        rusqlite::params![d, c])?;
                }
                Ok(0)
            });
        }
    }
    let per_code: HashMap<String, Vec<(String, String, f64)>> =
        if store.client.enabled() {
            etf_minutes_all(store, now)
        } else { HashMap::new() };
    let curves = if per_code.len() == 20 {
        etf_basket_cum(&per_code)
    } else { BTreeMap::new() };
    let minute_days = curves.len();
    store.writer.with_conn("etf minute", |conn| {
        for (d, curve) in &curves {
            for (b, v) in curve {
                conn.execute(
                    "INSERT INTO etf_flow_minute(date,bucket,cum_amount) \
                     VALUES(?1,?2,?3) ON CONFLICT(date,bucket) DO UPDATE \
                     SET cum_amount=excluded.cum_amount",
                    rusqlite::params![d, b, v])?;
            }
        }
        Ok(0)
    });
    etf_recompute(store, now);
    let latest = store.query_one(
        "SELECT date,coverage,complete,state FROM etf_flow_agg \
         ORDER BY date DESC LIMIT 1", &[],
        |r| Ok(json!({"date": r.get::<_, String>(0)?,
                      "coverage": r.get::<_, i64>(1)?,
                      "complete": r.get::<_, i64>(2)?,
                      "state": r.get::<_, Option<String>>(3)?})));
    json!({"seeded": seeded, "missing": missing,
           "fetched": {"sse": n_sse, "szse": n_szse, "nav": n_nav},
           "minute_days": minute_days, "latest": latest})
}
fn etf_fetch_nav(store: &Store, code: &str, now: i64)
    -> BTreeMap<String, f64> {
    let url = format!("https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=15");
    if let Ok(resp) = store.client.get(&url,
        Some(&format!("https://fund.eastmoney.com/f10/jjjz_{code}.html")),
        10.0, &[], now as f64) {
        if let Some(data) = resp.json() {
            let out: BTreeMap<String, f64> = data["Data"]["LSJZList"]
                .as_array().cloned().unwrap_or_default().iter()
                .filter_map(|it| Some((it["FSRQ"].as_str()?.to_string(),
                                       fnum(it.get("DWJZ"))?)))
                .collect();
            if !out.is_empty() { return out; }
        }
    }
    let nav = store.nav_for(code, now);
    let mut out = BTreeMap::new();
    if let (Some(d), Some(v)) = (nav.nav_date, nav.dwjz) {
        out.insert(d, v);
    }
    if let (Some(d), Some(v)) = (nav.prev_nav_date, nav.prev_dwjz) {
        out.insert(d, v);
    }
    out
}
fn etf_baseline(store: &Store, before: &str)
    -> (usize, Option<HashMap<String, f64>>) {
    let days: Vec<String> = store.query_map(
        "SELECT date FROM etf_flow_minute WHERE bucket='15:00' \
         AND date<?1 ORDER BY date DESC LIMIT 20", &[&before],
        |r| r.get::<_, String>(0));
    if days.len() < 20 {
        return (days.len(), None);
    }
    let marks = days.iter().map(|_| "?").collect::<Vec<_>>().join(",");
    let rows = store.query_map(&format!(
        "SELECT bucket,cum_amount FROM etf_flow_minute \
         WHERE date IN ({marks})"),
        &days.iter().map(|d| d as &dyn rusqlite::ToSql).collect::<Vec<_>>(),
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)));
    let mut sums: HashMap<String, (f64, usize)> = HashMap::new();
    for (b, v) in rows {
        let e = sums.entry(b).or_insert((0.0, 0));
        e.0 += v;
        e.1 += 1;
    }
    (20, Some(sums.into_iter().filter(|(_, (_, c))| *c == 20)
        .map(|(b, (s, c))| (b, s / c as f64)).collect()))
}
fn etf_sp_refresh(store: &Store, today: &str, now: i64)
    -> Option<BTreeMap<String, f64>> {
    let per_code = etf_minutes_all(store, now);
    let curves = if per_code.len() == 20 {
        etf_basket_cum(&per_code)
    } else { BTreeMap::new() };
    let cum = curves.get(today).cloned();
    // completion timestamp, positive and negative alike
    *store.bg.etf_sp_cache.lock().unwrap() = (
        crate::store::now_f64(), Some(today.to_string()),
        cum.as_ref().map(|c| serde_json::to_value(c).unwrap()));
    cum
}
pub fn etf_same_progress(store: &Store, now: i64) -> Value {
    let now_cn = cn(now);
    let mut today = now_cn.date.iso();
    let mut cum: Option<BTreeMap<String, f64>> = None;
    if is_cn_trading_day(now_cn.date)
        && (now_cn.hour, now_cn.min) >= (9, 35)
        && store.client.enabled() {
        // (age_ok, cached cum) — negative entries (cum None) are
        // cached too: without them every request re-paid the
        // 20-code fetch whenever the basket was incomplete
        let (age_ok, cached_cum) = {
            let c = store.bg.etf_sp_cache.lock().unwrap();
            if c.1.as_deref() == Some(today.as_str()) {
                (crate::store::now_f64() - c.0 < 60.0,
                 c.2.clone().and_then(|v| serde_json::from_value(v).ok()))
            } else { (false, None) }
        };
        if age_ok {
            cum = cached_cum;
        } else if cached_cum.is_some() {
            // stale-while-revalidate: serve stale, refresh behind
            cum = cached_cum;
            let mut refreshing =
                store.bg.etf_sp_refreshing.lock().unwrap();
            if !*refreshing {
                *refreshing = true;
                let store2 = store.clone();
                let today2 = today.clone();
                std::thread::spawn(move || {
                    let _ = std::panic::catch_unwind(
                        std::panic::AssertUnwindSafe(|| {
                            etf_sp_refresh(&store2, &today2,
                                           crate::now_epoch());
                        }));
                    *store2.bg.etf_sp_refreshing.lock().unwrap() = false;
                });
            }
        } else {
            cum = etf_sp_refresh(store, &today, now);
        }
    }
    if cum.is_none() {
        let latest = store.query_one(
            "SELECT MAX(date) FROM etf_flow_minute WHERE bucket='15:00'",
            &[], |r| r.get::<_, Option<String>>(0)).flatten();
        if let Some(latest) = latest {
            cum = Some(store.query_map(
                "SELECT bucket,cum_amount FROM etf_flow_minute \
                 WHERE date=?1", &[&latest],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)))
                .into_iter().collect());
            today = latest;
        }
    }
    let (days, curve) = match &cum {
        Some(_) => etf_baseline(store, &today),
        None => (0, None),
    };
    let (Some(cum), Some(curve)) = (cum, curve) else {
        return json!({"ratio": null, "bucket": null, "date": null,
                      "baseline_days": days});
    };
    let bucket = cum.keys().max().cloned().unwrap_or_default();
    match curve.get(&bucket) {
        Some(mean) if *mean != 0.0 => json!({
            "ratio": py_round(cum[&bucket] / mean, 3),
            "bucket": bucket, "date": today, "baseline_days": 20}),
        _ => json!({"ratio": null, "bucket": null, "date": null,
                    "baseline_days": days}),
    }
}
/// GET /api/market/etf-flow payload.
pub fn etf_flow_payload(store: &Store, now: i64, now_iso: &str) -> Value {
    #[derive(Clone)]
    struct Agg { date: String, coverage: i64, complete: i64,
        net_flow: Option<f64>, top_code: Option<String>,
        top_name: Option<String>, top_flow: Option<f64>,
        f5: Option<f64>, f5_pct: Option<f64>, hs5: Option<f64>,
        hs20: Option<f64>, state: Option<String>,
        tail: Option<f64>, day_amount: Option<f64> }
    let rows: Vec<Agg> = store.query_map(
        "SELECT date,coverage,complete,net_flow,top_code,top_name,\
         top_flow,f5,f5_pct,hs300_5d,hs300_20d,state,tail_ratio,\
         day_amount FROM etf_flow_agg ORDER BY date DESC LIMIT 40", &[],
        |r| Ok(Agg { date: r.get(0)?, coverage: r.get(1)?,
            complete: r.get(2)?, net_flow: r.get(3)?, top_code: r.get(4)?,
            top_name: r.get(5)?, top_flow: r.get(6)?, f5: r.get(7)?,
            f5_pct: r.get(8)?, hs5: r.get(9)?, hs20: r.get(10)?,
            state: r.get(11)?, tail: r.get(12)?, day_amount: r.get(13)? }));
    let index: HashMap<String, f64> = store.query_map(
        "SELECT date,hs300_close FROM etf_flow_index \
         ORDER BY date DESC LIMIT 40", &[],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?)))
        .into_iter().collect();
    let complete: Vec<&Agg> = rows.iter().filter(|r| r.complete != 0)
        .collect();
    let pending = rows.first().filter(|r| r.complete == 0);
    let mut base = json!({
        "pending_date": pending.map(|r| r.date.clone()),
        "pending_coverage": pending.map(|r| r.coverage),
        "same_progress": etf_same_progress(store, now),
        "updated_at": now_iso,
    });
    if complete.is_empty() {
        base["date"] = Value::Null;
        base["coverage"] = json!(pending.map(|r| r.coverage).unwrap_or(0));
        base["complete"] = json!(false);
        for k in ["net_flow", "top", "flow_5d", "f5", "f5_pct",
                  "hs300_close", "hs300_5d", "hs300_20d", "state",
                  "tail_ratio", "day_amount"] {
            base[k] = Value::Null;
        }
        base["series30"] = json!([]);
        return base;
    }
    let head = complete[0];
    let flow_5d = if rows.len() >= 5
        && rows[..5].iter().all(|r| r.complete != 0)
        && rows[0].date == head.date {
        json!(py_round(rows[..5].iter()
            .map(|r| r.net_flow.unwrap_or(0.0)).sum(), 0))
    } else { Value::Null };
    let r = |v: Option<f64>, nd: usize| v.map(|x| py_round(x, nd));
    base["date"] = json!(head.date);
    base["coverage"] = json!(head.coverage);
    base["complete"] = json!(true);
    base["net_flow"] = json!(py_round(head.net_flow.unwrap_or(0.0), 0));
    base["top"] = json!({"code": head.top_code, "name": head.top_name,
        "net_flow": py_round(head.top_flow.unwrap_or(0.0), 0)});
    base["flow_5d"] = flow_5d;
    base["f5"] = json!(r(head.f5, 6));
    base["f5_pct"] = json!(r(head.f5_pct, 1));
    base["hs300_close"] = json!(index.get(&head.date));
    base["hs300_5d"] = json!(r(head.hs5, 6));
    base["hs300_20d"] = json!(r(head.hs20, 6));
    base["state"] = json!(head.state);
    base["tail_ratio"] = json!(r(head.tail, 4));
    base["day_amount"] = json!(r(head.day_amount, 0));
    let mut series: Vec<Value> = complete[..complete.len().min(30)]
        .iter().map(|x| json!({"date": x.date,
            "net_flow": py_round(x.net_flow.unwrap_or(0.0), 0)}))
        .collect();
    series.reverse();
    base["series30"] = json!(series);
    base
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sector_seed_and_f10() {
        assert_eq!(THEME_SEED.len(), 39);
        assert!(is_a_share_stock_code("600519"));
        assert!(!is_a_share_stock_code("510300"));
        let concepts = parse_ths_f10_concepts(
            "<a clid=\"886033\">共封装光学(CPO)</a><a clid=\"885959\">PCB</a>");
        assert_eq!(concepts.len(), 2);
        assert_eq!(concepts[0].2, 1);
    }
    #[test]
    fn etf_split_and_state() {
        // 2:1 split: shares double, nav halves -> zero delta
        assert!(etf_adj_delta(200.0, 100.0, 0.5, 1.0).abs() < 1e-9);
        assert_eq!(etf_adj_delta(110.0, 100.0, 1.0, 1.0), 10.0);
        assert_eq!(etf_state(Some(95.0), Some(-0.04), Some(0.1)), "a_prime");
        assert_eq!(etf_state(Some(95.0), Some(0.0), Some(0.1)), "d_warn");
        assert_eq!(etf_state(Some(50.0), Some(-0.04), None), "none");
    }
    #[test]
    fn cn_compute_shape() {
        let mut dates = Vec::new();
        let mut values = Vec::new();
        let mut d = Date { y: 2025, m: 1, d: 1 };
        while dates.len() < 300 {
            if d.weekday() < 5 {
                dates.push(d.iso());
                values.push(10000.0 + dates.len() as f64 * 5.0);
            }
            d = d.add(1);
        }
        let p = market_cn_compute(&dates, &values).unwrap();
        assert_eq!(p["bands"]["M"]["mid"].as_array().unwrap().len(), 15);
        assert_eq!(p["future_dates"].as_array().unwrap().len(), 5);
    }
    #[test]
    fn dual_attribution_and_mean_streak() {
        // 008998 shape: auto-manufacturing holdings map to nev/robot
        // concepts but auto_parts industry; dual weights rank
        // auto_parts first (51.1 > nev 39.3 > robot 25.6).
        let holdings: Vec<(String, f64)> = vec![
            ("301550".into(), 10.33), ("000700".into(), 9.71),
            ("603009".into(), 9.32), ("301225".into(), 9.23),
            ("603926".into(), 7.04), ("301529".into(), 5.50),
            ("688322".into(), 5.74)];
        let main: HashMap<String, String> = [
            ("301550", "robot"), ("000700", "nev"), ("603009", "nev"),
            ("301225", "nev"), ("603926", "robot"), ("301529", "nev"),
            ("688322", "semi"),
        ].iter().map(|(c, t)| (c.to_string(), t.to_string())).collect();
        let industry: HashMap<String, String> = [
            "301550", "000700", "603009", "301225", "603926", "301529",
        ].iter().map(|c| (c.to_string(), "auto_parts".to_string()))
            .collect();
        let w = fund_theme_weights_dual(&holdings, &main, &industry);
        assert_eq!(w[0].0, "auto_parts");
        assert!((w[0].1 - 51.13).abs() < 0.01);
        assert_eq!(w[1].0, "nev");
        // every seed theme has a mapping source (alias/sina/csrc):
        // grid/precious/construction must not be source-less again
        for t in THEME_SEED {
            assert!(!t.aliases.is_empty() || t.sina_node.is_some()
                    || !t.csrc.is_empty(), "{}", t.id);
        }
        assert_eq!(sector_mean_streak(&[1.0, 2.0, -1.0], Some(3.0)), 1);
        assert_eq!(sector_mean_streak(&[1.0, 2.0], Some(3.0)), 3);
        assert_eq!(sector_mean_streak(&[-1.0, -2.0], Some(-0.5)), -3);
        assert_eq!(sector_mean_streak(&[1.0], None), 0);
        assert_eq!(sector_mean_streak(&[1.0], Some(0.0)), 0);
    }
    #[test]
    fn holders_parse() {
        let got = parse_holders_em(
            "<td>持有人户数</td><td>12,345 户</td>").unwrap();
        assert_eq!(got.0, 12345);
    }
}
