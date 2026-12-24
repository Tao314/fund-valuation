//! Barometer scoring core (block A): full port of
//! barometer/common.py + barometer/lexicon.py + barometer/scoring.py.
//!
//! Interface mirrors Python: dict -> serde_json::Value, function names
//! snake_case identical to Python, datetimes -> epoch seconds (i64,
//! CN = UTC+8 for wall-clock fields), dates -> crate::timeutil::Date.
//! A post Value carries "published" as epoch seconds (number) or an ISO
//! string parseable by parse_time; "publishTime" is the ISO string as in
//! Python. Posts without a parseable "published" behave like Python
//! posts whose "published" is not a datetime (age = LOOKBACK_DAYS,
//! trading day = None), even if "publishTime" is present.
//!
//! External Python dependencies, handled without touching other files:
//! - trading_calendar: the SSE 2025/2026 holiday ranges are embedded
//!   below (is_trading_day/calendar_mode/latest_trading_day/
//!   previous_trading_days); scoring.trading_day_gap keeps its own
//!   max(1, ..) semantics under the Python name.
//! - history_engine: MEASURED/ESTIMATED constants and
//!   normalized_weighted_average are reproduced here.
//! - sector_catalog: PARENT_SECTORS and the 30 leaf sector->parent keys
//!   (the only fields aggregate_sector_parents reads) are embedded.
//! - channel_fairness_model.aggregate_channel_fairness belongs to the
//!   fairness block, so score_fair_group/_summarize_fairness take it as
//!   an injected &FairAggregator parameter (extra trailing argument vs
//!   Python; everything else mirrors). No numbers are fabricated here.
//!
//! Regexes in lexicon.py are pure literal alternations, matched by the
//! hand-written alt_* helpers (leftmost match, first alternative wins,
//! like Python re). No regex crate is available in Cargo.toml.
//! Python dict insertion order is preserved wherever it can affect
//! results (source/platform grouping, sampling buckets); JSON object
//! key order in returned Values follows serde_json's Map.

use crate::timeutil::{cn, epoch_at, py_round, Date, DateTime};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::sync::atomic::{AtomicI64, Ordering};

// ---------------------------------------------------------------- lexicon
pub const VERSION: i64 = 6;
pub const LOOKBACK_DAYS: i64 = 30;
pub const TRADING_DAY_WEIGHTS: [f64; 3] = [0.50, 0.30, 0.20];
pub const TRADING_WINDOW_SIZE: usize = 3;
pub const ACTIVITY_VELOCITY_WEIGHT: f64 = 0.85;
pub const ACTIVITY_BREADTH_WEIGHT: f64 = 1.0 - ACTIVITY_VELOCITY_WEIGHT;
pub const AUTHOR_DAILY_LIMIT: i64 = 3;
pub const ESTIMATED_SOURCE_DAY_LIMIT: i64 = 8;
pub const COLLECTOR_PAGE_LIMIT: i64 = 3;
pub const EASTMONEY_PAGE_SIZE: i64 = 100;
pub const SINA_PAGE_SIZE: i64 = 50;
pub const TAOGUBA_PAGE_SIZE: i64 = 20;
pub const THS_CURSOR_PAGE_LIMIT: i64 = 1;
pub const MEASURED: &str = "measured";
pub const ESTIMATED: &str = "estimated";
pub const FAIR_CHANNELS: [&str; 4] = ["eastmoney", "sina", "ths", "taoguba"];
pub const FAIRNESS_MODEL_VERSION: &str = "channel_equal_four_seats_v1";
pub const FAIR_SIGNAL_KEYS: [&str; 6] =
    ["optimism", "fomo", "panic", "newcomer", "intensity", "attention"];
pub const FAIR_SIGNAL_BASELINES: &[(&str, f64)] = &[
    ("optimism", 50.0), ("fomo", 50.0), ("panic", 0.0),
    ("newcomer", 50.0), ("intensity", 50.0), ("attention", 50.0),
];
/// sector_catalog.PARENT_SECTORS (insertion order preserved).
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
/// sector_catalog.SECTORS leaf key -> parentKey (only field read here).
pub const SECTOR_PARENT_KEYS: &[(&str, &str)] = &[
    ("optical_interconnect", "technology"), ("pcb", "technology"),
    ("ai_compute", "technology"), ("ai_apps", "technology"),
    ("chip_design", "technology"), ("semi_equipment_materials", "technology"),
    ("telecom_network", "technology"), ("media_games", "technology"),
    ("industrial_robotics", "advanced_manufacturing"),
    ("aerospace_defense", "advanced_manufacturing"),
    ("baijiu", "consumer"), ("food_beverage", "consumer"),
    ("home_appliances", "consumer"), ("innovative_drugs", "healthcare"),
    ("medical_devices", "healthcare"), ("battery_storage", "new_energy_auto"),
    ("solar_pv", "new_energy_auto"), ("new_energy_vehicles", "new_energy_auto"),
    ("auto_parts_smart_drive", "new_energy_auto"),
    ("banks", "finance_infrastructure"),
    ("nonbank_finance", "finance_infrastructure"),
    ("property_developers", "finance_infrastructure"),
    ("infrastructure", "finance_infrastructure"),
    ("gold", "resources_utilities"), ("industrial_metals", "resources_utilities"),
    ("basic_chemicals", "resources_utilities"),
    ("power_operators", "resources_utilities"),
    ("grid_equipment", "resources_utilities"),
    ("hog_farming", "agriculture"), ("seeds", "agriculture"),
];
pub const PLATFORM_NAMES: &[(&str, &str)] = &[("eastmoney", "东方财富股吧"), ("sina", "新浪股吧"), ("ths", "同花顺板块社区"), ("taoguba", "淘股吧")];
pub const MARKET_EASTMONEY_SOURCES: &[(&str, &str)] = &[("zssh000001", "上证指数吧"), ("zssz399001", "深证成指吧"), ("zssz399006", "创业板指吧")];
pub const POSITIVE: &[(&str, i64)] = &[("跌不动", 2), ("利空出尽", 3), ("黄金坑", 3), ("涨停", 3), ("封板", 3), ("起飞", 3), ("翻倍", 3), ("暴涨", 3), ("大涨", 3), ("普涨", 2), ("补涨", 2), ("牛市", 3), ("主升", 3), ("新高", 3), ("突破", 3), ("反转", 2), ("反包", 3), ("大阳线", 2), ("走强", 2), ("回暖", 1), ("连板", 3), ("大肉", 3), ("吃肉", 3), ("抄底", 3), ("加仓", 3), ("满仓", 3), ("梭哈", 3), ("上车", 3), ("买入", 3), ("看多", 3), ("利好", 3), ("低吸", 3), ("龙头", 3), ("必涨", 3), ("赚钱", 3), ("发财", 3), ("洗盘", 2), ("看好", 1), ("上涨", 1), ("反弹", 1), ("机会", 1), ("强势", 1), ("拿住", 1), ("格局", 1), ("回本", 1), ("红盘", 1), ("稳了", 1), ("继续涨", 1), ("牛股", 2)];
pub const NEGATIVE: &[(&str, i64)] = &[("看不出来资金在跑路", -3), ("看不出资金在跑路", -3), ("资金正在跑路", -3), ("资金在跑路", -3), ("不要盲目加仓", -2), ("别盲目加仓", -2), ("卖出当前标的", -3), ("卖出当前股票", -3), ("卖出这只股票", -3), ("突破不了", -2), ("没有龙头", -2), ("放量下杀", -3), ("放量下跌", -3), ("资金跑路", -3), ("不要加仓", -2), ("盲目加仓", -2), ("不建议追涨", -2), ("不要追高", -2), ("不能追高", -2), ("谨慎追高", -1), ("避免追高", -2), ("关灯吃面", -3), ("杀猪盘", -3), ("跌停", -3), ("暴跌", -3), ("崩盘", -3), ("清仓", -3), ("割肉", -3), ("爆仓", -3), ("退市", -3), ("完蛋", -3), ("血亏", -3), ("大面", -3), ("跑路", -3), ("诈骗", -3), ("套死", -3), ("腰斩", -3), ("大跌", -2), ("下跌", -2), ("看空", -2), ("利空", -2), ("逃命", -2), ("砸盘", -2), ("出货", -2), ("套牢", -2), ("被套", -2), ("亏损", -2), ("亏死", -2), ("垃圾", -2), ("骗子", -2), ("减仓", -2), ("撤退", -2), ("风险", -2), ("破位", -2), ("跳水", -2), ("阴跌", -2), ("熊市", -2), ("不涨", -1), ("不行", -1), ("弱势", -1), ("难受", -1), ("担心", -1), ("瑟瑟", -1), ("寻底", -1), ("走下坡", -1), ("天天跌", -2), ("只会跌", -2), ("一直跌", -2), ("下杀", -2), ("跌破", -2), ("止损", -2), ("卖出", -2)];
pub const FOMO_WORDS: &[&str] = &["梭哈", "满仓", "上车", "追涨", "追高", "踏空", "涨停", "翻倍", "起飞", "冲进去", "冲", "抢筹", "加仓", "最后机会", "来不及", "错过", "龙头", "必涨", "抄底", "低吸", "拿住", "格局", "抢跑"];
pub const PANIC_WORDS: &[&str] = &["资金在跑路", "资金跑路", "割肉", "清仓", "跌停", "崩", "完了", "完蛋", "跑路", "逃命", "套死", "爆仓", "救命", "血亏", "腰斩", "关灯吃面", "大跌", "暴跌", "亏死", "退市", "瀑布", "踩踏"];
pub const NEWCOMER_WORDS: &[&str] = &["小白", "新手", "新人", "求问", "请教", "能买吗", "还能买吗", "怎么走", "怎么办", "怎么操作", "如何", "开户", "不懂", "求带", "求解", "什么是", "懂的说说", "老师", "第一次", "哪位知道", "能不能买", "可以买吗", "目标价", "成本价", "解套", "仓位多少", "现在进", "能上车吗", "该卖吗", "该买吗"];
pub const QUESTION_WORDS: &[&str] = &["买", "卖", "仓", "成本", "解套", "进场", "上车", "目标", "走势", "操作", "持有", "补仓", "止损", "怎么办", "怎么走"];
pub const INTENSE_WORDS: &[&str] = &["绝对", "肯定", "必须", "完蛋", "必涨", "必跌", "疯了", "天哪", "卧槽", "梭哈", "暴涨", "暴跌", "涨停", "跌停", "翻倍", "崩盘", "救命", "全线", "普涨", "大涨", "大跌", "爆发"];
pub const SPAM_WORDS: &[&str] = &["加微信", "加薇", "进群", "加群", "电话", "领取资料", "老师带", "带你操作", "免费领取", "开户链接", "彩票", "广告合作", "私信领取", "扫码", "公众号", "扣666", "扣888", "扣999", "课程报名"];
pub const MARKETING_WORDS: &[&str] = &["点赞关注", "点赞", "关注我", "关注", "盘中操作", "今日上车", "带大家", "挑战翻倍", "粉丝", "直播", "花姐", "老师", "私信"];
pub const MARKETING_CALLS: &[&str] = &["点赞关注", "关注我", "盘中操作", "今日上车", "带大家", "私信", "评论区"];
pub const SKEPTICAL_MARKERS: &[&str] = &["就是个名", "徒有虚名", "名不副实", "所谓", "呵呵", "就这"];
pub const UNCERTAINTY_MARKERS: &[&str] = &["看不懂", "不明白", "怎么理解", "什么意思", "说不清"];
pub const AUTHOR_BLOCK_WORDS: &[&str] = &["官方", "基金", "ETF", "证券", "投顾", "首席", "研究", "研报", "财经", "情报", "机构", "数据宝", "交易所", "智库", "媒体", "荐股", "带单", "财富号"];
pub const NEGATION_WORDS: &[&str] = &["不", "没", "没有", "别", "莫", "勿", "避免", "不能", "不要", "谨慎"];
pub const NEGATION_SUFFIXES: &[&str] = &["不了", "不成", "失败", "无望"];
pub const CAUTION_PREFIXES: &[&str] = &["盲目", "冲动", "随便"];
pub const PERSONA_EVIDENCE_KEYS: &[&str] = &["baoma", "novice", "retail"];
pub const SIGNAL_KEYS: &[&str] = &["optimism", "fomo", "newcomer", "intensity", "attention"];
pub const LOW_INFORMATION: &[&str] = &["牛", "赞", "呵呵", "哈哈", "打卡", "支持", "收到", "早安", "晚安", "签到", "谢谢", "路过", "转发", "666", "888", "早上好"];
pub const HOUSEHOLD_EXPLICIT_ALTS: &[&str] = &["宝妈", "宝宝", "孩子", "小孩", "奶粉", "学费", "家庭", "家里", "生活费", "买菜", "房贷", "车贷", "老公", "老婆", "母婴", "养老", "退休", "工资", "存款", "闲钱", "攒钱"];
pub const HOUSEHOLD_CAUTIOUS_ALTS: &[&str] = &["稳健", "长期持有", "长线", "分红", "股息", "定投", "价值投资", "拿着不动", "不折腾", "低风险", "保本", "每个月", "每月投入", "闲钱投资", "养老钱"];
pub const NOVICE_EVIDENCE_ALTS: &[&str] = &["新手", "小白", "第一次", "刚入市", "刚开户", "不懂", "求教", "请教", "请问", "老师", "大神", "怎么", "如何", "为什么", "为何", "怎么办", "能买吗", "能不能买", "该不该", "要不要", "多少买", "怎么看", "啥意思", "什么意思", "解套吗", "补仓吗", "卖吗"];
pub const NOVICE_MARKET_CONTEXT_ALTS: &[&str] = &["股票", "个股", "板块", "仓位", "成本", "均线", "分红", "除权", "涨停", "跌停", "买", "卖", "补仓", "解套"];
pub const RETAIL_ACTION_ALTS: &[&str] = &["买入", "卖出", "加仓", "减仓", "补仓", "清仓", "满仓", "半仓", "持仓", "仓位", "成本", "做T", "止损", "止盈", "抄底", "追涨", "套牢", "解套", "看多", "看空", "突破", "支撑", "压力", "量能", "均线", "主力", "庄家", "洗盘", "出货", "筹码", "技术面", "基本面", "龙虎榜", "集合竞价", "涨停", "跌停", "龙头", "资金流", "换仓"];
pub const GRASSROOTS_VOICE_ALTS: &[&str] = &["我", "咱", "兄弟", "老师", "求问", "请教", "怎么办", "能买吗", "能卖吗", "该买吗", "该卖吗", "套了", "被套", "成本", "回本", "解套", "求安慰", "梭哈", "满仓", "加仓", "补仓", "减仓", "卖飞", "踏空", "割肉", "拿不住", "上车", "下车", "明天", "今天", "救命", "慌", "难受", "第一次", "小白", "新手", "看不懂", "不懂"];
pub const PROFESSIONAL_STYLE_ALTS: &[&str] = &["复盘", "投研", "研究框架", "产业链", "估值", "基本面", "研报", "投资策略", "策略报告", "主线梳理", "逻辑梳理", "不构成投资建议", "盘前策略", "盘后策略", "机构观点", "核心标的", "建议关注", "免责声明"];
pub const ABSOLUTE_SIGNAL_WEIGHT: &[(&str, f64)] = &[("optimism", 0.75), ("fomo", 0.75), ("newcomer", 0.7), ("intensity", 0.75), ("attention", 0.5)];

// ------------------------------------------------------------ Value helpers
fn get<'a>(v: &'a Value, key: &str) -> Option<&'a Value> { v.get(key) }
fn py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(false),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}
/// Python str(value): None->"None", True->"True".
fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".to_string(),
        Value::Bool(b) => if *b { "True" } else { "False" }.to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() { i.to_string() }
            else if let Some(u) = n.as_u64() { u.to_string() }
            else {
                let f = n.as_f64().unwrap_or(0.0);
                if f == f.trunc() && f.is_finite() { format!("{:.1}", f) }
                else { format!("{}", f) }
            }
        }
        other => other.to_string(),
    }
}
/// Python str(value or "").
fn s_or_empty(v: Option<&Value>) -> String {
    match v {
        Some(v) if py_truthy(v) => py_str(v),
        _ => String::new(),
    }
}
/// Python float(value) where possible (bool counts, strings parse).
fn f_val(v: &Value) -> Option<f64> {
    match v {
        Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
        Value::Number(n) => n.as_f64(),
        Value::String(s) => {
            let t = s.trim();
            match t {
                "inf" | "+inf" | "Infinity" | "+Infinity" => Some(f64::INFINITY),
                "-inf" | "-Infinity" => Some(f64::NEG_INFINITY),
                "nan" | "NaN" => Some(f64::NAN),
                _ => t.parse::<f64>().ok(),
            }
        }
        _ => None,
    }
}
/// Python float(value or 0).
fn f_or0(v: Option<&Value>) -> f64 {
    match v {
        Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
        _ => 0.0,
    }
}
fn obj(v: &Value) -> Map<String, Value> {
    v.as_object().cloned().unwrap_or_default()
}
fn arr(v: Option<&Value>) -> Vec<Value> {
    v.and_then(|x| x.as_array()).cloned().unwrap_or_default()
}

// ------------------------------------------------------------- char helpers
fn char_len(s: &str) -> usize { s.chars().count() }
fn take_chars(s: &str, n: usize) -> String { s.chars().take(n).collect() }
fn last_chars(s: &str, n: usize) -> String {
    let v: Vec<char> = s.chars().collect();
    let start = v.len().saturating_sub(n);
    v[start..].iter().collect()
}
/// Byte index after advancing `n` chars from byte `from` (clamped).
fn advance_chars(s: &str, from: usize, n: usize) -> usize {
    let mut idx = from;
    for _ in 0..n {
        if idx >= s.len() { break; }
        idx += s[idx..].chars().next().map(|c| c.len_utf8()).unwrap_or(1);
    }
    idx.min(s.len())
}

// ------------------------------------------- literal-alternation "regex" ---
/// Leftmost match of any literal alternative at/after byte `from`;
/// at one position the first alternative in list order wins (Python re).
fn alt_find(text: &str, alts: &[&str], from: usize) -> Option<(usize, usize)> {
    let mut pos = from;
    while pos <= text.len() {
        if pos == text.len() || text.is_char_boundary(pos) {
            for alt in alts {
                if !alt.is_empty() && text[pos..].starts_with(alt) {
                    return Some((pos, pos + alt.len()));
                }
            }
        }
        if pos >= text.len() { break; }
        pos += text[pos..].chars().next().map(|c| c.len_utf8()).unwrap_or(1);
    }
    None
}
fn alt_search(text: &str, alts: &[&str]) -> bool { alt_find(text, alts, 0).is_some() }
/// len(re.findall(pattern, text)): non-overlapping leftmost matches.
fn alt_count(text: &str, alts: &[&str]) -> usize {
    let mut n = 0;
    let mut from = 0;
    while let Some((_, end)) = alt_find(text, alts, from) {
        n += 1;
        from = end;
    }
    n
}
/// re.sub(pattern, " ", text).
fn alt_sub_space(text: &str, alts: &[&str]) -> String {
    let mut out = String::new();
    let mut from = 0;
    while let Some((start, end)) = alt_find(text, alts, from) {
        out.push_str(&text[from..start]);
        out.push(' ');
        from = end;
    }
    out.push_str(&text[from..]);
    out
}
/// (left).{0,gap}(right) search; returns (start, end) of whole match.
/// Python's greedy .{0,gap} prefers the longest gap, mirrored by taking
/// the rightmost right-match start within the gap for each left match,
/// trying left matches left to right.
fn gap_find(text: &str, left: &[&str], gap: usize, right: &[&str])
    -> Option<(usize, usize)>
{
    let mut from = 0;
    while let Some((ls, le)) = alt_find(text, left, from) {
        let limit = advance_chars(text, le, gap);
        // collect right matches starting in [le, limit]
        let mut best: Option<(usize, usize)> = None;
        let mut scan = le;
        while let Some((rs, re)) = alt_find(text, right, scan) {
            if rs > limit { break; }
            best = Some((rs, re));
            scan = advance_chars(text, rs, 1);
            if scan > limit { break; }
        }
        if let Some((_, re)) = best {
            return Some((ls, re));
        }
        from = advance_chars(text, ls, 1);
    }
    None
}
fn gap_search(text: &str, left: &[&str], gap: usize, right: &[&str]) -> bool {
    gap_find(text, left, gap, right).is_some()
}

// ------------------------------------------------------------------- SHA256
/// hashlib.sha256 digest (stable_estimated_post_key); no sha2 crate.
fn sha256(data: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2,
    ];
    let mut h: [u32; 8] = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,
                           0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    let mut msg = data.to_vec();
    let bitlen = (data.len() as u64) * 8;
    msg.push(0x80);
    while msg.len() % 64 != 56 { msg.push(0); }
    msg.extend_from_slice(&bitlen.to_be_bytes());
    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([chunk[4*i], chunk[4*i+1], chunk[4*i+2], chunk[4*i+3]]);
        }
        for i in 16..64 {
            let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);
            let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);
            w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh) =
            (h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g; g = f; f = e; e = d.wrapping_add(t1);
            d = c; c = b; b = a; a = t1.wrapping_add(t2);
        }
        for (i, v) in [a, b, c, d, e, f, g, hh].iter().enumerate() {
            h[i] = h[i].wrapping_add(*v);
        }
    }
    let mut out = [0u8; 32];
    for i in 0..8 { out[4*i..4*i+4].copy_from_slice(&h[i].to_be_bytes()); }
    out
}

// -------------------------------------------------------- trading calendar
/// trading_calendar._OFFICIAL_HOLIDAY_RANGES (SSE closures 2025/2026).
const OFFICIAL_HOLIDAY_RANGES: &[(&str, &str)] = &[
    ("2025-01-01","2025-01-01"), ("2025-01-28","2025-02-04"),
    ("2025-04-04","2025-04-06"), ("2025-05-01","2025-05-05"),
    ("2025-05-31","2025-06-02"), ("2025-10-01","2025-10-08"),
    ("2026-01-01","2026-01-03"), ("2026-02-15","2026-02-23"),
    ("2026-04-04","2026-04-06"), ("2026-05-01","2026-05-05"),
    ("2026-06-19","2026-06-21"), ("2026-09-25","2026-09-27"),
    ("2026-10-01","2026-10-07"),
];
fn is_official_holiday(d: Date) -> bool {
    if d.y != 2025 && d.y != 2026 { return false; }
    let iso = d.iso();
    OFFICIAL_HOLIDAY_RANGES.iter().any(|(a, b)| iso.as_str() >= *a && iso.as_str() <= *b)
}
pub fn calendar_mode(d: Date) -> &'static str {
    if d.y == 2025 || d.y == 2026 { "official_sse" } else { "weekday_fallback" }
}
pub fn is_trading_day(d: Date) -> bool {
    d.weekday() < 5 && !is_official_holiday(d)
}
pub fn latest_trading_day(mut d: Date) -> Date {
    while !is_trading_day(d) { d = d.add(-1); }
    d
}
pub fn previous_trading_days(d: Date, count: usize, include_current: bool) -> Vec<Date> {
    let mut cur = if include_current { d } else { d.add(-1) };
    let mut out = Vec::new();
    while out.len() < count {
        if is_trading_day(cur) { out.push(cur); }
        cur = cur.add(-1);
    }
    out
}

// ------------------------------------------------------------------ common
static NOW_EPOCH: AtomicI64 = AtomicI64::new(0);
/// common.NOW (epoch seconds); 0 = unset, falls back to system time.
pub fn now_epoch() -> i64 {
    let v = NOW_EPOCH.load(Ordering::Relaxed);
    if v != 0 { v } else { now_cn() }
}
/// common.now_cn -> epoch seconds.
pub fn now_cn() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64).unwrap_or(0)
}
/// common.set_now.
pub fn set_now(epoch: i64) -> i64 {
    NOW_EPOCH.store(epoch, Ordering::Relaxed);
    epoch
}
fn as_of_or_now(as_of: Option<i64>) -> i64 { as_of.unwrap_or_else(now_epoch) }

pub fn clamp(value: f64, low: f64, high: f64) -> f64 {
    low.max(high.min(value))
}
pub fn round1(value: f64) -> f64 { py_round(clamp(value, 0.0, 100.0), 1) }
/// common.safe_int: int(float(str(raw))) with default on failure.
/// (Python bool -> str "True" -> ValueError -> default; mirrored.)
pub fn safe_int(value: Option<&Value>, default: i64) -> i64 {
    let raw = match value {
        None => return default,
        Some(Value::Null) => return default,
        Some(Value::String(s)) if s.trim().is_empty() => return default,
        Some(v) => v,
    };
    if matches!(raw, Value::Bool(_)) { return default; }
    match f_val(raw) {
        Some(f) if f.is_finite() => f.trunc() as i64,
        _ => default,
    }
}
fn html_unescape(text: &str) -> String {
    // html.unescape: numeric refs plus the common named entities.
    // (Full HTML5 table not reproduced; unknown entities stay literal,
    // as in Python.)
    const NAMED: &[(&str, &str)] = &[
        ("amp","&"),("lt","<"),("gt",">"),("quot","\""),("apos","'"),
        ("nbsp","\u{a0}"),("copy","©"),("reg","®"),("trade","™"),
        ("hellip","…"),("mdash","—"),("ndash","–"),("lsquo","‘"),
        ("rsquo","’"),("ldquo","“"),("rdquo","”"),("laquo","«"),
        ("raquo","»"),("times","×"),("divide","÷"),("plusmn","±"),
        ("deg","°"),("middot","·"),("bull","•"),("cent","¢"),
        ("pound","£"),("yen","¥"),("euro","€"),("sect","§"),
        ("para","¶"),("micro","µ"),("sup2","²"),("sup3","³"),
        ("frac12","½"),("iexcl","¡"),("iquest","¿"),("szlig","ß"),
        ("agrave","à"),("eacute","é"),("ccedil","ç"),("ntilde","ñ"),
        ("ouml","ö"),("uuml","ü"),("auml","ä"),("aring","å"),
        ("oslash","ø"),("ae","æ"),("oe","œ"),("alpha","α"),
        ("beta","β"),("gamma","γ"),("delta","δ"),("pi","π"),
        ("infin","∞"),("ne","≠"),("le","≤"),("ge","≥"),
        ("larr","←"),("uarr","↑"),("rarr","→"),("darr","↓"),
        ("harr","↔"),("minus","−"),("lowast","∗"),("radic","√"),
        ("prop","∝"),("part","∂"),("int","∫"),("asymp","≈"),
        ("equiv","≡"),("isin","∈"),("notin","∉"),("prod","∏"),
        ("sum","∑"),("oplus","⊕"),("otimes","⊗"),("perp","⊥"),
        ("sdot","⋅"),("lceil","⌈"),("rceil","⌉"),("lfloor","⌊"),
        ("rfloor","⌋"),("lang","〈"),("rang","〉"),("loz","◊"),
        ("spades","♠"),("clubs","♣"),("hearts","♥"),("diams","♦"),
    ];
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(i) = rest.find('&') {
        out.push_str(&rest[..i]);
        let tail = &rest[i + 1..];
        let semi = tail.find(';').filter(|&j| j <= 12);
        let mut consumed = None;
        if let Some(j) = semi {
            let name = &tail[..j];
            if let Some(hex) = name.strip_prefix("#x").or_else(|| name.strip_prefix("#X")) {
                if let Ok(n) = u32::from_str_radix(hex, 16) {
                    if let Some(c) = char::from_u32(n) {
                        out.push(c); consumed = Some(j + 2);
                    }
                }
            } else if let Some(dec) = name.strip_prefix('#') {
                if let Ok(n) = dec.parse::<u32>() {
                    if let Some(c) = char::from_u32(n) {
                        out.push(c); consumed = Some(j + 2);
                    }
                }
            } else if let Some((_, rep)) = NAMED.iter().find(|(k, _)| *k == name) {
                out.push_str(rep); consumed = Some(j + 2);
            }
        }
        match consumed {
            Some(n) => rest = &rest[i + n..],
            None => { out.push('&'); rest = &rest[i + 1..]; }
        }
    }
    out.push_str(rest);
    out
}
fn find_ci(haystack: &str, needle: &str, from: usize) -> Option<usize> {
    let h = haystack.to_lowercase();
    let n = needle.to_lowercase();
    // lowercase can change byte lengths for a few chars; only used on
    // ASCII needles in markup, positions of ASCII bytes are stable
    // unless exotic chars precede. Fall back to exact search mismatch.
    h[from.min(h.len())..].find(&n).map(|i| i + from)
        .filter(|&i| i <= haystack.len() && haystack.is_char_boundary(i))
}
/// common.clean_text.
pub fn clean_text(value: Option<&Value>, max_chars: i64) -> String {
    let mut text = html_unescape(&s_or_empty(value));
    // <hx_stock[^>]*>\s*stockName:([^,<]+).*?</hx_stock> -> " \1 "
    loop {
        let Some(start) = find_ci(&text, "<hx_stock", 0) else { break };
        let Some(gt) = text[start..].find('>').map(|i| i + start) else { break };
        let after = &text[gt + 1..];
        let ws = after.len() - after.trim_start().len();
        let name_at = gt + 1 + ws;
        if !text[name_at..].to_lowercase().starts_with("stockname:") { break; }
        let cap_start = name_at + "stockname:".len();
        let cap_end = text[cap_start..]
            .find(|c| c == ',' || c == '<').map(|i| i + cap_start)
            .unwrap_or(text.len());
        if cap_end == cap_start { break; }
        let Some(close) = find_ci(&text, "</hx_stock>", cap_end) else { break };
        let capture = text[cap_start..cap_end].to_string();
        text = format!("{} {} {}", &text[..start], capture, &text[close + "</hx_stock>".len()..]);
    }
    // <hx_at[^>]*>.*?</hx_at> -> " "
    loop {
        let Some(start) = find_ci(&text, "<hx_at", 0) else { break };
        let Some(gt) = text[start..].find('>').map(|i| i + start) else { break };
        let Some(close) = find_ci(&text, "</hx_at>", gt + 1) else { break };
        text = format!("{} {}", &text[..start], &text[close + "</hx_at>".len()..]);
    }
    // <[^>]+> -> " "
    let mut stripped = String::with_capacity(text.len());
    let mut rest = text.as_str();
    while let Some(i) = rest.find('<') {
        stripped.push_str(&rest[..i]);
        match rest[i + 1..].find('>') {
            Some(j) if j > 0 => { stripped.push(' '); rest = &rest[i + 1 + j + 1..]; }
            _ => { stripped.push('<'); rest = &rest[i + 1..]; }
        }
    }
    stripped.push_str(rest);
    let no_zw: String = stripped.chars()
        .filter(|c| *c != '\u{200b}' && *c != '\u{feff}').collect();
    let collapsed = no_zw.split_whitespace().collect::<Vec<_>>().join(" ");
    let truncated = take_chars(&collapsed, max_chars.max(0) as usize);
    truncated.trim_end().to_string()
}
pub fn nested_content(value: Option<&Value>) -> String {
    match value {
        Some(Value::Object(_)) => clean_text(value.and_then(|v| get(v, "content")), 260),
        other => clean_text(other, 260),
    }
}
pub fn normalize_text(text: &str) -> String {
    text.chars()
        .filter(|c| c.is_ascii_alphanumeric() || ('\u{4e00}'..='\u{9fff}').contains(c))
        .collect::<String>().to_lowercase()
}
pub fn valid_text(text: &str) -> bool {
    let compact = normalize_text(text);
    if char_len(&compact) < 4 || LOW_INFORMATION.contains(&compact.as_str()) {
        return false;
    }
    if SPAM_WORDS.iter().any(|w| text.contains(w)) { return false; }
    let marketing_hits = MARKETING_WORDS.iter().filter(|w| text.contains(*w)).count();
    if char_len(&compact) >= 30 && marketing_hits >= 2
        && MARKETING_CALLS.iter().any(|w| text.contains(w)) {
        return false;
    }
    true
}
pub fn grassroots_style_weight(post: &Value) -> f64 {
    if get(post, "certified").map(py_truthy).unwrap_or(false) { return 0.0; }
    let text = s_or_empty(get(post, "title"));
    let compact_length = (char_len(&normalize_text(&text)) as i64)
        .max(safe_int(get(post, "originalLength"), 0));
    let kind = {
        let k = s_or_empty(get(post, "kind"));
        if k.is_empty() { "post".to_string() } else { k }
    };
    let mut weight = if kind == "comment" || kind == "reply" { 1.0 }
        else if compact_length <= 240 { 1.0 }
        else if compact_length <= 600 { 0.45 }
        else { 0.10 };
    let stock_tags = safe_int(get(post, "stockTagCount"), 0).max(0);
    if stock_tags >= 3 { weight *= 0.35; }
    else if stock_tags == 2 { weight *= 0.70; }
    let professional_hits = alt_count(&text, PROFESSIONAL_STYLE_ALTS);
    if professional_hits > 0 {
        weight *= (1.0 - 0.30 * professional_hits as f64).max(0.20);
    }
    if alt_search(&text, GRASSROOTS_VOICE_ALTS) || text.contains('?') || text.contains('？') {
        weight *= 1.15;
    }
    py_round(clamp(weight, 0.0, 1.0), 4)
}
/// common.parse_time -> epoch seconds (fractional part kept internally
/// by parse_time_f64; this truncates toward zero like int()).
pub fn parse_time(value: Option<&Value>) -> Option<i64> {
    parse_time_f64(value).map(|f| f.trunc() as i64)
}
fn parse_time_f64(value: Option<&Value>) -> Option<f64> {
    let v = value?;
    let numeric = match v {
        Value::Number(_) | Value::Bool(_) => true,
        Value::String(s) => {
            let t = s.trim();
            !t.is_empty() && t.chars().all(|c| c.is_ascii_digit())
        }
        _ => false,
    };
    if numeric {
        let mut number = if py_truthy(v) { f_val(v)? } else { 0.0 };
        if number > 10_000_000_000.0 { number /= 1000.0; }
        // datetime.fromtimestamp range guard (year 1..9999 approx)
        if !number.is_finite() || number < -62_167_219_200.0 || number > 253_402_300_799.0 {
            return None;
        }
        return Some(number);
    }
    let text = s_or_empty(Some(v));
    let text = text.trim();
    if text.is_empty() { return None; }
    parse_iso_like(text)
}
fn parse_iso_like(text: &str) -> Option<f64> {
    // datetime.fromisoformat + "%Y-%m-%d %H:%M:%S" / "%Y-%m-%d %H:%M" /
    // "%Y/%m/%d %H:%M". Naive means CN_TZ in parse_time.
    let bytes = text.as_bytes();
    if bytes.len() < 10 { return None; }
    let sep = bytes[4] as char;
    if (sep != '-' && sep != '/') || bytes[7] as char != sep { return None; }
    let y: i64 = text[0..4].parse().ok()?;
    let m: u32 = text[5..7].parse().ok()?;
    let d: u32 = text[8..10].parse().ok()?;
    let date = Date { y, m, d };
    if crate::timeutil::civil_from_days(date.days()) != date { return None; }
    let rest = &text[10..];
    if rest.is_empty() {
        if sep == '/' { return None; }
        return Some(epoch_at(DateTime { date, hour: 0, min: 0, sec: 0 }, 8) as f64);
    }
    let rest = rest.strip_prefix('T').or_else(|| rest.strip_prefix(' '))?;
    if rest.len() < 5 || rest.as_bytes()[2] != b':' { return None; }
    let hour: u32 = rest[0..2].parse().ok()?;
    let min: u32 = rest[3..5].parse().ok()?;
    if hour > 23 || min > 59 { return None; }
    let mut tail = &rest[5..];
    let mut sec: u32 = 0;
    let mut frac = 0.0f64;
    if let Some(t) = tail.strip_prefix(':') {
        if sep == '/' { return None; } // %Y/%m/%d %H:%M has no seconds
        if t.len() < 2 { return None; }
        sec = t[0..2].parse().ok()?;
        if sec > 59 { return None; }
        tail = &t[2..];
        if let Some(t2) = tail.strip_prefix('.') {
            let digits: String = t2.chars().take_while(|c| c.is_ascii_digit()).collect();
            if digits.is_empty() { return None; }
            frac = format!("0.{}", digits).parse().unwrap_or(0.0);
            tail = &t2[digits.len()..];
        }
    }
    let offset_h: f64 = if tail.is_empty() {
        8.0
    } else if tail == "Z" || tail == "z" {
        0.0
    } else if sep == '/' {
        return None;
    } else {
        // +HH:MM[:SS] / +HHMM / +HH
        let sign = match tail.chars().next() {
            Some('+') => 1.0,
            Some('-') => -1.0,
            _ => return None,
        };
        let body = &tail[1..];
        let parts: Vec<&str> = body.split(':').collect();
        let (oh, om): (f64, f64) = match parts.len() {
            1 if body.len() == 2 => (body.parse().ok()?, 0.0),
            1 if body.len() == 4 => (body[0..2].parse().ok()?, body[2..4].parse().ok()?),
            2 | 3 => (parts[0].parse().ok()?, parts[1].parse().ok()?),
            _ => return None,
        };
        if oh > 23.0 || om > 59.0 { return None; }
        sign * (oh + om / 60.0)
    };
    let base = date.days() * 86400 + hour as i64 * 3600 + min as i64 * 60 + sec as i64;
    Some(base as f64 - offset_h * 3600.0 + frac)
}
fn iso_cn(epoch: i64) -> String {
    let dt = cn(epoch);
    format!("{}T{:02}:{:02}:{:02}+08:00", dt.date.iso(), dt.hour, dt.min, dt.sec)
}
pub fn platform_name(platform: &str) -> Option<&'static str> {
    PLATFORM_NAMES.iter().find(|(k, _)| *k == platform).map(|(_, v)| *v)
}
/// common.make_post arguments (Python keyword arguments).
pub struct MakePost<'a> {
    pub post_id: &'a Value,
    pub text: &'a str,
    pub published: i64,
    pub comments: &'a Value,
    pub clicks: &'a Value,
    pub likes: &'a Value,
    pub source_key: &'a str,
    pub source_code: &'a str,
    pub source_name: &'a str,
    pub platform: &'a str,
    pub author_key: &'a Value,
    pub kind: &'a str,
    pub time_inherited: bool,
    pub parent_post_id: &'a Value,
}
pub fn make_post(p: &MakePost) -> Value {
    let mut post = json!({
        "id": format!("{}:{}", p.platform, py_str(p.post_id)),
        "title": p.text,
        "published": p.published,
        "publishTime": iso_cn(p.published),
        "comments": safe_int(Some(p.comments), 0).max(0),
        "clicks": safe_int(Some(p.clicks), 0).max(0),
        "likes": safe_int(Some(p.likes), 0).max(0),
        "sourceKey": p.source_key,
        "sourceCode": p.source_code,
        "source": p.source_name,
        "platform": p.platform,
        // Python KeyErrors on unknown platform; mirrored by null here.
        "platformName": platform_name(p.platform),
        "authorKey": s_or_empty(Some(p.author_key)),
        "kind": p.kind,
        "timeInherited": p.time_inherited,
    });
    if py_truthy(p.parent_post_id) {
        post["parentPostId"] = json!(py_str(p.parent_post_id));
    }
    post
}
pub fn author_daily_admit(
    counts: &mut HashMap<(String, String), i64>,
    author_key: Option<&Value>,
    published: i64,
    limit: i64,
) -> bool {
    let author = {
        let a = s_or_empty(author_key);
        if a.is_empty() { "unknown".to_string() } else { a }
    };
    let bucket = (author, cn(published).date.iso());
    let entry = counts.entry(bucket).or_insert(0);
    if *entry >= limit.max(1) { return false; }
    *entry += 1;
    true
}
pub fn scoring_market_day(as_of: Option<i64>) -> Date {
    let local = cn(as_of_or_now(as_of));
    if is_trading_day(local.date) && (local.hour, local.min) < (15, 10) {
        latest_trading_day(local.date.add(-1))
    } else {
        latest_trading_day(local.date)
    }
}
pub fn scoring_trading_days(as_of: Option<i64>) -> Vec<Date> {
    previous_trading_days(scoring_market_day(as_of), TRADING_WINDOW_SIZE, true)
}
pub fn third_scoring_day(as_of: Option<i64>) -> Date {
    let days = scoring_trading_days(as_of);
    days.last().copied().unwrap_or_else(|| scoring_market_day(as_of))
}
pub fn reached_third_scoring_day(times: &[i64], as_of: Option<i64>) -> bool {
    let boundary = third_scoring_day(as_of);
    times.iter().any(|t| cn(*t).date <= boundary)
}
pub fn page_reaches_third_scoring_day(times: &[i64], as_of: Option<i64>) -> bool {
    if times.is_empty() { return false; }
    let boundary = third_scoring_day(as_of);
    let tail = &times[times.len() - 10.min(times.len())..];
    let reached = tail.iter().filter(|t| cn(**t).date <= boundary).count();
    reached >= 3.min(tail.len())
}
/// common.collection_metadata arguments. `now` defaults to common.NOW.
pub struct CollectionMetadata<'a> {
    pub raw_times: &'a [i64],
    pub posts: &'a [Value],
    pub raw_rows: i64,
    pub page_count: i64,
    pub cap_hit: Option<bool>,
    pub chronological: bool,
    pub fresh_fetched_now: bool,
    pub fetched_at: Option<&'a Value>,
    pub third_day_reached: Option<bool>,
    pub now: Option<i64>,
}
pub fn collection_metadata(m: &CollectionMetadata) -> Value {
    let now = as_of_or_now(m.now);
    let mut observed: Vec<i64> = m.raw_times.to_vec();
    if observed.is_empty() {
        for post in m.posts {
            if let Some(t) = post_published_epoch(post) {
                observed.push(t.trunc() as i64);
            } else if let Some(t) = parse_time(get(post, "publishTime")) {
                observed.push(t);
            }
        }
    }
    let fetched = parse_time(m.fetched_at).unwrap_or(now);
    let cache_age = (now - fetched).max(0);
    let mut days: Vec<String> = observed.iter().map(|t| cn(*t).date.iso()).collect();
    days.sort();
    days.dedup();
    days.reverse();
    json!({
        "rawRows": m.raw_rows.max(0),
        "pageCount": m.page_count.max(0),
        "oldestSeen": observed.iter().min().map(|t| iso_cn(*t)),
        "newestSeen": observed.iter().max().map(|t| iso_cn(*t)),
        "capHit": m.cap_hit,
        "chronological": m.chronological,
        "coverageDays": days,
        "thirdTradingDayReached": match m.third_day_reached {
            Some(v) => v,
            None => !observed.is_empty() && m.chronological
                && reached_third_scoring_day(&observed, Some(now)),
        },
        "freshFetchedNow": m.fresh_fetched_now,
        "cacheAge": cache_age,
        "cacheAgeUnit": "seconds",
    })
}
/// Post "published" as epoch seconds (float): number, or ISO string.
/// None mirrors Python "published is not a datetime".
fn post_published_epoch(post: &Value) -> Option<f64> {
    match get(post, "published") {
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::String(s)) => parse_iso_like(s.trim()),
        _ => None,
    }
}

// ----------------------------------------------------------------- scoring
pub fn merge_posts(results: &Value, source_keys: &[&str]) -> Vec<Value> {
    let mut merged: Vec<Value> = Vec::new();
    let mut identity_seen: HashSet<String> = HashSet::new();
    let mut normalized_seen: HashSet<String> = HashSet::new();
    for source_key in source_keys {
        let posts = results.get(*source_key)
            .and_then(|r| get(r, "posts")).map(|p| arr(Some(p))).unwrap_or_default();
        for post in posts {
            let normalized = normalize_text(&s_or_empty(get(&post, "title")));
            let platform = {
                let p = s_or_empty(get(&post, "platform"));
                if p.is_empty() { "unknown".to_string() } else { p }
            };
            let raw_id = s_or_empty(get(&post, "id"));
            let identity_key = if raw_id.starts_with(&format!("{}:", platform)) {
                raw_id
            } else {
                format!("{}:{}", platform, raw_id)
            };
            if identity_seen.contains(&identity_key)
                || (!normalized.is_empty() && normalized_seen.contains(&normalized)) {
                continue;
            }
            identity_seen.insert(identity_key);
            if !normalized.is_empty() { normalized_seen.insert(normalized); }
            merged.push(post);
        }
    }
    // Python: sorted(..., key=published, reverse=True), stable.
    merged.sort_by(|a, b| {
        let ka = post_published_epoch(a).unwrap_or(f64::NEG_INFINITY);
        let kb = post_published_epoch(b).unwrap_or(f64::NEG_INFINITY);
        kb.partial_cmp(&ka).unwrap_or(std::cmp::Ordering::Equal)
    });
    merged
}
pub fn stable_estimated_post_key(post: &Value) -> [u8; 32] {
    let post_id = s_or_empty(get(post, "id"));
    let fallback = if post_id.is_empty() {
        normalize_text(&s_or_empty(get(post, "title")))
    } else { String::new() };
    let publish = match get(post, "publishTime") {
        Some(v) if py_truthy(v) => py_str(v),
        _ => s_or_empty(get(post, "published")),
    };
    let author = match get(post, "authorKey") {
        Some(v) if py_truthy(v) => py_str(v),
        _ => s_or_empty(get(post, "authorHash")),
    };
    let source_key = {
        let s = s_or_empty(get(post, "sourceKey"));
        if s.is_empty() { "unknown".to_string() } else { s }
    };
    let identity = [source_key, post_id, publish, author, fallback].join("|");
    sha256(identity.as_bytes())
}
fn published_sort_key(post: &Value) -> f64 {
    // Python: post.get("published") or datetime.min(CN)
    post_published_epoch(post).unwrap_or(-62_167_219_200.0 - 8.0 * 3600.0)
}
pub fn apply_author_daily_limit(visible: &[Value]) -> (Vec<Value>, i64) {
    let mut ordered: Vec<Value> = visible.to_vec();
    ordered.sort_by(|a, b| published_sort_key(b)
        .partial_cmp(&published_sort_key(a)).unwrap_or(std::cmp::Ordering::Equal));
    let mut counts: HashMap<(String, String), i64> = HashMap::new();
    let mut limited: Vec<Value> = Vec::new();
    let mut overflow = 0i64;
    for post in ordered {
        let day = post_published_epoch(&post)
            .map(|t| cn(t.trunc() as i64).date.iso())
            .unwrap_or_else(|| "unknown".to_string());
        let author = {
            let a = match get(&post, "authorKey") {
                Some(v) if py_truthy(v) => py_str(v),
                _ => match get(&post, "authorHash") {
                    Some(v) if py_truthy(v) => py_str(v),
                    _ => match get(&post, "id") {
                        Some(v) if py_truthy(v) => py_str(v),
                        _ => normalize_text(&s_or_empty(get(&post, "title"))),
                    },
                },
            };
            a
        };
        let entry = counts.entry((author, day)).or_insert(0);
        if *entry >= AUTHOR_DAILY_LIMIT {
            overflow += 1;
            continue;
        }
        *entry += 1;
        limited.push(post);
    }
    (limited, overflow)
}
pub fn select_analysis_sample(visible: &[Value], record_type: &str)
    -> (Vec<Value>, Value)
{
    let (author_limited, author_overflow) = apply_author_daily_limit(visible);
    if record_type == MEASURED {
        let n = author_limited.len();
        return (author_limited, json!({
            "mode": MEASURED,
            "postsBefore": visible.len(),
            "postsAfterAuthorLimit": n,
            "postsSelected": n,
            "authorOverflowRemoved": author_overflow,
            "sourceDayBucketsCapped": 0,
            "capPerSourcePublishedDay": Value::Null,
        }));
    }
    // by_source_day in first-appearance order
    let mut bucket_keys: Vec<(String, String)> = Vec::new();
    let mut buckets: HashMap<(String, String), Vec<Value>> = HashMap::new();
    for post in &author_limited {
        let day = post_published_epoch(post)
            .map(|t| cn(t.trunc() as i64).date.iso())
            .unwrap_or_else(|| "unknown".to_string());
        let source = {
            let s = s_or_empty(get(post, "sourceKey"));
            if s.is_empty() { "unknown".to_string() } else { s }
        };
        let key = (source, day);
        if !buckets.contains_key(&key) { bucket_keys.push(key.clone()); }
        buckets.entry(key).or_default().push(post.clone());
    }
    let mut selected: Vec<Value> = Vec::new();
    let mut capped_buckets = 0i64;
    for key in &bucket_keys {
        let bucket_posts = &buckets[key];
        if bucket_posts.len() as i64 > ESTIMATED_SOURCE_DAY_LIMIT {
            capped_buckets += 1;
        }
        let mut sorted = bucket_posts.clone();
        sorted.sort_by_key(|p| stable_estimated_post_key(p));
        selected.extend(sorted.into_iter()
            .take(ESTIMATED_SOURCE_DAY_LIMIT as usize));
    }
    selected.sort_by(|a, b| published_sort_key(b)
        .partial_cmp(&published_sort_key(a)).unwrap_or(std::cmp::Ordering::Equal));
    let policy = json!({
        "mode": ESTIMATED,
        "postsBefore": visible.len(),
        "postsAfterAuthorLimit": author_limited.len(),
        "postsSelected": selected.len(),
        "authorOverflowRemoved": author_overflow,
        "sourceDayBucketsCapped": capped_buckets,
        "capPerSourcePublishedDay": ESTIMATED_SOURCE_DAY_LIMIT,
        "selection": "sha256(sourceKey,id,publishTime,authorKey); title only when id missing",
    });
    (selected, policy)
}
fn grassroots_of(post: &Value) -> f64 {
    // float(post.get("grassrootsStyleWeight") or grassroots_style_weight(post))
    match get(post, "grassrootsStyleWeight") {
        Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
        _ => grassroots_style_weight(post),
    }
}
fn author_of(post: &Value) -> String {
    for key in ["authorKey", "authorHash", "id"] {
        if let Some(v) = get(post, key) {
            if py_truthy(v) { return py_str(v); }
        }
    }
    "unknown".to_string()
}
pub fn source_activity_metrics(posts: &[Value], as_of: i64, _record_type: &str)
    -> Value
{
    let window_days = scoring_trading_days(Some(as_of));
    let window_set: BTreeSet<Date> = window_days.iter().copied().collect();
    let mut ordered: Vec<&Value> = posts.iter().filter(|post| {
        post_published_epoch(post).is_some()
            && post_age_days(post, Some(as_of)) >= 0.0
            && published_trading_day(post).map(|d| window_set.contains(&d))
                .unwrap_or(false)
    }).collect();
    ordered.sort_by(|a, b| published_sort_key(b)
        .partial_cmp(&published_sort_key(a)).unwrap_or(std::cmp::Ordering::Equal));
    let mut by_day: BTreeMap<Date, Vec<&Value>> = BTreeMap::new();
    for post in ordered {
        if let Some(day) = published_trading_day(post) {
            by_day.entry(day).or_default().push(post);
        }
    }
    let effective = normalized_trading_day_weights(as_of, &by_day.keys().copied().collect::<Vec<_>>());
    let eff_of = |d: Date| effective.iter().find(|(k, _)| *k == d)
        .map(|(_, w)| *w).unwrap_or(0.0);
    let equivalent = |day_posts: &[&Value]| -> f64 {
        day_posts.iter().map(|post| {
            (if s_or_empty(get(post, "kind")) == "comment" { 0.72 } else { 1.0 })
                * grassroots_of(post)
        }).sum()
    };
    let mut daily_rows: Vec<Value> = Vec::new();
    let mut weighted_daily_posts = 0.0;
    let mut weighted_author_ratio = 0.0;
    let mut all_authors: HashSet<String> = HashSet::new();
    for (index, day) in window_days.iter().enumerate() {
        let empty: Vec<&Value> = Vec::new();
        let day_posts = by_day.get(day).unwrap_or(&empty);
        let eq = equivalent(day_posts);
        let authors: HashSet<String> = day_posts.iter().map(|p| author_of(p)).collect();
        all_authors.extend(authors.iter().cloned());
        let author_ratio = if day_posts.is_empty() { 0.0 }
            else { authors.len() as f64 / day_posts.len() as f64 };
        let w = eff_of(*day);
        weighted_daily_posts += w * eq;
        weighted_author_ratio += w * author_ratio;
        daily_rows.push(json!({
            "date": day.iso(),
            "rawWeight": TRADING_DAY_WEIGHTS[index],
            "effectiveWeight": py_round(w, 6),
            "postCount": day_posts.len(),
            "equivalentPosts": py_round(eq, 3),
            "uniqueAuthors": authors.len(),
            "uniqueAuthorRatio": py_round(author_ratio, 4),
            "available": !day_posts.is_empty(),
        }));
    }
    let empty: Vec<&Value> = Vec::new();
    let anchor_posts = window_days.first()
        .and_then(|d| by_day.get(d)).unwrap_or(&empty);
    let anchor_equivalent = equivalent(anchor_posts);
    let anchor_authors: HashSet<String> =
        anchor_posts.iter().map(|p| author_of(p)).collect();
    let total_window_equivalent: f64 = daily_rows.iter()
        .map(|r| r["equivalentPosts"].as_f64().unwrap_or(0.0)).sum();
    let posting_velocity = weighted_daily_posts.max(0.0);
    let mut eff_obj = Map::new();
    for (day, w) in &effective {
        eff_obj.insert(day.iso(), json!(py_round(*w, 6)));
    }
    json!({
        "method": "three_trading_day_weighted_daily_posts",
        "marketDate": window_days.first().map(|d| d.iso()),
        "tradingDays": window_days.iter().map(|d| d.iso()).collect::<Vec<_>>(),
        "dayWeights": TRADING_DAY_WEIGHTS.to_vec(),
        "availableTradingDayCount": effective.len(),
        "missingTradingDaysExcluded": window_days.len() - effective.len(),
        "effectiveDayWeights": Value::Object(eff_obj),
        "dailyPostCounts": daily_rows,
        "weightedDailyPosts3d": py_round(weighted_daily_posts, 3),
        "totalEquivalentPosts3d": py_round(total_window_equivalent, 3),
        "uniqueAuthors3d": all_authors.len(),
        "uniqueAuthorRatio3d": py_round(weighted_author_ratio, 4),
        "calendarMode": calendar_mode(window_days.first().copied()
            .unwrap_or_else(|| cn(as_of).date)),
        "recent24Equivalent": py_round(anchor_equivalent, 3),
        "effective7Equivalent": py_round(total_window_equivalent, 3),
        "dailyEquivalent": py_round(weighted_daily_posts, 3),
        "uniqueAuthors24": anchor_authors.len(),
        "uniqueAuthorRatio24": py_round(weighted_author_ratio, 4),
        "postingVelocity": py_round(posting_velocity, 3),
        "logPostingVelocity": py_round(posting_velocity.ln_1p(), 6),
        "spanRate": Value::Null,
        "spanHours": Value::Null,
        "spanSamplePosts": 0,
        "lowerBound": false,
        "usesInteractions": false,
        "usesMarketPrice": false,
    })
}
pub fn estimated_attention_score(posts: &[Value], as_of: i64) -> (f64, Value) {
    let metrics = source_activity_metrics(posts, as_of, ESTIMATED);
    let daily_equivalent = metrics["weightedDailyPosts3d"].as_f64().unwrap_or(0.0);
    let activity = round1(
        50.0 + 30.0 * (((daily_equivalent + 2.0) / 10.0).ln() / 1.3).tanh());
    let available = metrics["availableTradingDayCount"].as_i64().unwrap_or(0);
    (activity, json!({
        "method": "three_trading_day_weighted_post_volume",
        "status": if available != 0 { "applied" } else { "unavailable" },
        "reason": if available != 0 { Value::Null }
            else { json!("no_available_trading_day_samples") },
        "dailyEquivalent": py_round(daily_equivalent, 3),
        "weightedDailyPosts3d": py_round(daily_equivalent, 3),
        "tradingDays": metrics["tradingDays"].clone(),
        "effectiveDayWeights": metrics["effectiveDayWeights"].clone(),
        "missingDaysAssumedZero": false,
        "usesFutureDates": false,
    }))
}
pub fn classify_persona_evidence(text: &str)
    -> (Option<&'static str>, Option<&'static str>, String)
{
    let cleaned = text.trim();
    let (label, reason, patterns): (Option<&str>, Option<&str>, &[&[&str]]) =
        if alt_search(cleaned, HOUSEHOLD_EXPLICIT_ALTS) {
            (Some("baoma"), Some("explicit_household"),
             &[HOUSEHOLD_EXPLICIT_ALTS, HOUSEHOLD_CAUTIOUS_ALTS])
        } else if alt_search(cleaned, HOUSEHOLD_CAUTIOUS_ALTS) {
            (Some("baoma"), Some("cautious_household_style"),
             &[HOUSEHOLD_EXPLICIT_ALTS, HOUSEHOLD_CAUTIOUS_ALTS])
        } else if alt_search(cleaned, NOVICE_EVIDENCE_ALTS)
            || ((cleaned.contains('?') || cleaned.contains('？'))
                && alt_search(cleaned, NOVICE_MARKET_CONTEXT_ALTS)) {
            (Some("novice"),
             Some(if alt_search(cleaned, NOVICE_EVIDENCE_ALTS) {
                 "explicit_question_or_learning"
             } else { "market_question" }),
             &[NOVICE_EVIDENCE_ALTS])
        } else if alt_search(cleaned, RETAIL_ACTION_ALTS) {
            (Some("retail"), Some("active_trading_language"),
             &[RETAIL_ACTION_ALTS])
        } else {
            (None, None, &[])
        };
    let mut masked = cleaned.to_string();
    for pattern in patterns {
        masked = alt_sub_space(&masked, pattern);
    }
    let collapsed = masked.split_whitespace().collect::<Vec<_>>().join(" ");
    let masked = collapsed.trim_matches(|c| " ，。！？!?：:；;".contains(c)).to_string();
    (label, reason, masked)
}
pub fn _topic_terms(topic: Option<&Value>, source: Option<&Value>) -> Vec<String> {
    let mut values: Vec<Option<&Value>> = vec![topic];
    match source {
        Some(Value::Object(_)) => {
            let s = source.unwrap();
            values.push(get(s, "name"));
            values.push(get(s, "source"));
            values.push(get(s, "topic"));
        }
        other => values.push(other),
    }
    let generic = ["公开社区", "东方财富股吧", "新浪股吧", "同花顺论股堂", "股吧", "行业吧"];
    let mut terms: Vec<String> = Vec::new();
    for value in values {
        let mut term = s_or_empty(value).trim().to_string();
        for suffix in ["东方财富股吧", "新浪股吧", "同花顺论股堂", "行业吧", "股吧", "吧"] {
            if term.ends_with(suffix) {
                term = term[..term.len() - suffix.len()].trim().to_string();
                break;
            }
        }
        if char_len(&term) >= 2 && !generic.contains(&term.as_str())
            && !terms.contains(&term) {
            terms.push(term.clone());
            for suffix in ["股份有限公司", "股份", "集团"] {
                if term.ends_with(suffix) && char_len(&term) - char_len(suffix) >= 2 {
                    let alias = term[..term.len() - suffix.len()].to_string();
                    if !terms.contains(&alias) { terms.push(alias); }
                }
            }
        }
    }
    terms
}
pub fn trade_switch_adjustment(text: &str, topic: Option<&Value>,
                               source: Option<&Value>) -> i64 {
    let compact: String = text.chars().filter(|c| !c.is_whitespace()).collect();
    // (卖出|清仓|减仓)(当前|这只|本股|手中|持有的)?(标的|股票|个股|票)?
    //   .{0,10}(买入|换入)(别的|其他|其它|另一只|另一个)
    // Optional groups: try every left end position the regex could take.
    let sell_alts = ["卖出", "清仓", "减仓"];
    let mid1 = ["当前", "这只", "本股", "手中", "持有的"];
    let mid2 = ["标的", "股票", "个股", "票"];
    let mut from = 0;
    while let Some((ls, le)) = alt_find(&compact, &sell_alts, from) {
        let mut ends = vec![le];
        if let Some((s, e)) = alt_find(&compact, &mid1, le) {
            if s == le {
                ends.push(e);
                if let Some((s2, e2)) = alt_find(&compact, &mid2, e) {
                    if s2 == e { ends.push(e2); }
                }
            }
        }
        if let Some((s, e)) = alt_find(&compact, &mid2, le) {
            if s == le { ends.push(e); }
        }
        for end in ends {
            // .{0,10}(买入|换入)(别的|...)
            let limit = advance_chars(&compact, end, 10);
            let mut scan = end;
            while let Some((bs, be)) = alt_find(&compact, &["买入", "换入"], scan) {
                if bs > limit { break; }
                if let Some((os, _)) = alt_find(&compact,
                        &["别的", "其他", "其它", "另一只", "另一个"], be) {
                    if os == be { return -3; }
                }
                scan = advance_chars(&compact, bs, 1);
            }
        }
        from = advance_chars(&compact, ls, 1);
    }
    let mut terms = _topic_terms(topic, source);
    terms.sort_by_key(|t| std::cmp::Reverse(char_len(t))); // stable, like Python
    for term in &terms {
        let term_alt = [term.as_str()];
        if let Some((_, sell_end)) = gap_find(&compact, &sell_alts, 8, &term_alt) {
            if alt_search(&compact[sell_end..], &["买入", "换入"]) {
                return -3;
            }
        }
        if let Some((buy_start, _)) =
            gap_find(&compact, &["买入", "加仓", "换入"], 8, &term_alt) {
            if alt_search(&compact[..buy_start], &sell_alts) {
                return 2;
            }
        }
    }
    0
}
pub fn dual_directional_condition(text: &str) -> bool {
    let compact: String = text.chars().filter(|c| !c.is_whitespace()).collect();
    let bullish = gap_search(&compact, &["突破", "站上", "上破", "上涨"], 12,
                             &["买入", "加仓", "持有", "看多", "做多"]);
    let bearish = gap_search(&compact, &["跌破", "破位", "下跌"], 12,
                             &["卖出", "减仓", "清仓", "止损", "看空"]);
    let bearish_scenario = gap_search(&compact, &["如果", "假如", "若", "要是"], 12,
                                      &["下探", "回落", "跌破", "破位", "下跌"]);
    bullish && (bearish || bearish_scenario)
        && alt_search(&compact, &["如果", "假如", "若", "要是", "就", "则", "否则"])
}
pub fn has_negating_prefix(prefix: &str) -> bool {
    let clause = prefix.rsplit(|c| "，,。！？!?；;：:".contains(c))
        .next().unwrap_or(prefix);
    let nearby = last_chars(clause, 5);
    if ["看不出", "没看出", "看不出来", "没看出来"].iter()
        .any(|w| nearby.ends_with(w)) {
        return false;
    }
    NEGATION_WORDS.iter().any(|w| nearby.contains(w))
}
pub fn sentiment_score(text: &str, topic: Option<&Value>,
                       source: Option<&Value>) -> i64 {
    let mut working = text.to_string();
    let mut positive_total = 0.0f64;
    let mut negative_total = 0.0f64;
    let mut entries: Vec<(&str, i64)> =
        POSITIVE.iter().chain(NEGATIVE.iter()).copied().collect();
    entries.sort_by_key(|(phrase, _)| std::cmp::Reverse(char_len(phrase)));
    for (phrase, base_weight) in entries {
        let Some(index) = working.find(phrase) else { continue };
        let prefix = last_chars(&working[..index], 5);
        let suffix = take_chars(&working[index + phrase.len()..], 9);
        let mut weight = base_weight as f64;
        if has_negating_prefix(&prefix) {
            weight = -weight;
        } else if weight > 0.0 && (NEGATION_SUFFIXES.iter()
                .any(|m| suffix.starts_with(m))
            || CAUTION_PREFIXES.iter().any(|m| prefix.contains(m))) {
            weight = -weight.abs();
        } else if weight > 0.0 && SKEPTICAL_MARKERS.iter()
            .any(|m| suffix.contains(m) || prefix.contains(m)) {
            weight = -weight.abs();
        }
        if weight > 0.0 { positive_total += weight; }
        else if weight < 0.0 { negative_total += weight; }
        working = working.replace(phrase, " ");
    }
    let switch = trade_switch_adjustment(text, topic, source);
    if switch > 0 { positive_total += switch as f64; }
    else if switch < 0 { negative_total += switch as f64; }
    let mut total = positive_total + negative_total;
    if positive_total != 0.0 && negative_total != 0.0 { total *= 0.80; }
    if dual_directional_condition(text) { total *= 0.20; }
    if UNCERTAINTY_MARKERS.iter().any(|m| text.contains(m)) { total *= 0.40; }
    (py_round(total, 0) as i64).clamp(-6, 6)
}
pub fn contains_any(text: &str, words: &[&str]) -> bool {
    words.iter().any(|w| text.contains(w))
}
pub fn contains_nonnegated(text: &str, words: &[&str]) -> bool {
    for word in words {
        let mut start = 0;
        while let Some(rel) = text[start..].find(word) {
            let index = start + rel;
            let prefix = last_chars(&text[..index], 5);
            let suffix = take_chars(&text[index + word.len()..], 9);
            if !has_negating_prefix(&prefix)
                && !NEGATION_SUFFIXES.iter().any(|m| suffix.starts_with(m))
                && !CAUTION_PREFIXES.iter().any(|m| prefix.contains(m))
                && !SKEPTICAL_MARKERS.iter().any(|m| suffix.contains(m)) {
                return true;
            }
            start = index + word.len();
        }
    }
    false
}
pub fn newcomer_flag(text: &str) -> bool {
    if contains_any(text, NEWCOMER_WORDS) { return true; }
    (text.contains('?') || text.contains('？')) && contains_any(text, QUESTION_WORDS)
}
pub fn engagement_weight(post: &Value, use_interactions: bool) -> f64 {
    let comments = if use_interactions { f_or0(get(post, "comments")).max(0.0) } else { 0.0 };
    let likes = if use_interactions { f_or0(get(post, "likes")).max(0.0) } else { 0.0 };
    let interaction = (comments.ln_1p() * 0.13 + likes.ln_1p() * 0.08).min(0.65);
    let kind_weight = if s_or_empty(get(post, "kind")) == "comment" { 0.72 } else { 1.0 };
    kind_weight * (1.0 + interaction)
}
pub fn post_age_days(post: &Value, as_of: Option<i64>) -> f64 {
    let as_of = as_of_or_now(as_of);
    match post_published_epoch(post) {
        None => LOOKBACK_DAYS as f64,
        Some(t) => (as_of as f64 - t) / 86400.0,
    }
}
pub fn published_trading_day(post: &Value) -> Option<Date> {
    post_published_epoch(post).map(|t| cn(t.floor() as i64).date)
}
/// Python dict[date, float] in window order.
pub fn normalized_trading_day_weights(as_of: i64, available_days: &[Date])
    -> Vec<(Date, f64)>
{
    let available: BTreeSet<Date> = available_days.iter().copied().collect();
    let raw: Vec<(Date, f64)> = scoring_trading_days(Some(as_of)).iter()
        .enumerate()
        .filter(|(_, day)| available.contains(day))
        .map(|(i, day)| (*day, TRADING_DAY_WEIGHTS[i]))
        .collect();
    let total: f64 = raw.iter().map(|(_, w)| w).sum();
    if total <= 0.0 { return Vec::new(); }
    raw.iter().map(|(d, w)| (*d, w / total)).collect()
}
pub fn trading_day_gap(previous: Date, current: Date) -> i64 {
    if current <= previous { return 1; }
    let mut cursor = previous.add(1);
    let mut count = 0;
    while cursor <= current {
        if is_trading_day(cursor) { count += 1; }
        cursor = cursor.add(1);
    }
    count.max(1)
}
/// scoring.signal_from_rate; None where Python raises ValueError.
pub fn signal_from_rate(rate: f64, kind: &str) -> Option<f64> {
    Some(match kind {
        "fomo" => round1(50.0 + 30.0 * ((rate - 0.06) / 0.07).tanh()),
        "newcomer" => round1(50.0 + 28.0 * ((rate - 0.02) / 0.035).tanh()),
        "intensity" => round1(50.0 + 25.0 * ((rate - 0.18) / 0.16).tanh()),
        _ => return None,
    })
}
/// history_engine.normalized_weighted_average (dependency of scoring).
pub fn normalized_weighted_average(items: &[(f64, Option<f64>)]) -> Option<f64> {
    let usable: Vec<(f64, f64)> = items.iter()
        .filter_map(|(w, v)| v.map(|v| (w.max(0.0), v))).collect();
    let total: f64 = usable.iter().map(|(w, _)| w).sum();
    if total <= 0.0 { return None; }
    Some(usable.iter().map(|(w, v)| w * v).sum::<f64>() / total)
}
pub fn source_analysis(posts: &[Value], as_of: Option<i64>, record_type: &str)
    -> Option<Value>
{
    let as_of = as_of_or_now(as_of);
    let window_days = scoring_trading_days(Some(as_of));
    let window_set: BTreeSet<Date> = window_days.iter().copied().collect();
    let mut eligible: Vec<Value> = Vec::new();
    for original in posts {
        if !valid_text(&s_or_empty(get(original, "title")))
            || !(0.0..=LOOKBACK_DAYS as f64).contains(&post_age_days(original, Some(as_of)))
            || published_trading_day(original).is_none() {
            continue;
        }
        let mut post = original.clone();
        let gw = grassroots_style_weight(&post);
        post["grassrootsStyleWeight"] = json!(gw);
        if gw <= 0.0 { continue; }
        eligible.push(post);
    }
    let visible: Vec<Value> = eligible.iter()
        .filter(|p| published_trading_day(p).map(|d| window_set.contains(&d))
            .unwrap_or(false))
        .cloned().collect();
    let non_trading_excluded = eligible.iter()
        .filter(|p| !is_trading_day(published_trading_day(p).unwrap()))
        .count() as i64;
    let (activity_sample, _) = apply_author_daily_limit(&visible);
    let (sample, mut sampling_policy) = select_analysis_sample(&visible, record_type);
    if sample.is_empty() { return None; }
    let activity_metrics = source_activity_metrics(&activity_sample, as_of, record_type);
    let mut annotated: Vec<Value> = Vec::new();
    for post in &sample {
        let text = s_or_empty(get(post, "title"));
        let topic = match get(post, "topic") {
            Some(v) if py_truthy(v) => Some(v.clone()),
            _ => get(post, "sourceCode").cloned(),
        };
        let source = get(post, "source").cloned();
        let raw = sentiment_score(&text, topic.as_ref(), source.as_ref());
        let (persona, evidence_reason, masked_text) = classify_persona_evidence(&text);
        let masked_raw = if masked_text.is_empty() { 0 }
            else { sentiment_score(&masked_text, topic.as_ref(), source.as_ref()) };
        let mut row = obj(post);
        row.insert("rawScore".into(), json!(raw));
        row.insert("personaEvidence".into(), json!(persona));
        row.insert("personaEvidenceReason".into(), json!(evidence_reason));
        row.insert("maskedEvidenceText".into(), json!(masked_text));
        row.insert("maskedRawScore".into(), json!(masked_raw));
        row.insert("label".into(), json!(
            if raw > 0 { "看多" } else if raw < 0 { "看空" } else { "中性" }));
        row.insert("fomoFlag".into(), json!(contains_nonnegated(&text, FOMO_WORDS)));
        row.insert("panicFlag".into(), json!(contains_nonnegated(&text, PANIC_WORDS)));
        row.insert("newcomerFlag".into(), json!(newcomer_flag(&text)));
        let punct = text.chars().filter(|c| "!！?？".contains(*c)).count();
        row.insert("intenseFlag".into(), json!(
            raw.abs() >= 2 || contains_any(&text, INTENSE_WORDS) || punct >= 2));
        row.insert("tradingDay".into(),
            json!(published_trading_day(post).map(|d| d.iso())));
        annotated.push(Value::Object(row));
    }
    let mut annotated_by_day: BTreeMap<Date, Vec<&Value>> = BTreeMap::new();
    for post in &annotated {
        if let Some(day) = published_trading_day(post) {
            annotated_by_day.entry(day).or_default().push(post);
        }
    }
    let effective_day_weights = normalized_trading_day_weights(
        as_of, &annotated_by_day.keys().copied().collect::<Vec<_>>());
    let eff_of = |d: Date| effective_day_weights.iter()
        .find(|(k, _)| *k == d).map(|(_, w)| *w).unwrap_or(0.0);
    // daily_values in annotated_by_day insertion order; sums below follow
    // that order like Python (float association preserved).
    let mut day_order: Vec<Date> = Vec::new();
    for post in &annotated {
        if let Some(day) = published_trading_day(post) {
            if !day_order.contains(&day) { day_order.push(day); }
        }
    }
    let mut daily_values: Vec<(Date, HashMap<&str, f64>)> = Vec::new();
    for day in &day_order {
        let day_posts = &annotated_by_day[day];
        let mut totals: HashMap<&str, f64> = HashMap::new();
        let mut denominator = 0.0;
        for post in day_posts {
            let weight = engagement_weight(post, false)
                * f_or0(get(post, "grassrootsStyleWeight"));
            denominator += weight;
            let raw = safe_int(get(post, "rawScore"), 0);
            *totals.entry("net").or_insert(0.0) += weight * (raw as f64 / 2.2).tanh();
            for key in ["fomo", "panic", "newcomer", "intense"] {
                let flag = get(post, &format!("{}Flag", key))
                    .map(py_truthy).unwrap_or(false);
                *totals.entry(key).or_insert(0.0) += if flag { weight } else { 0.0 };
            }
        }
        if denominator > 0.0 {
            daily_values.push((*day, totals.iter()
                .map(|(k, v)| (*k, v / denominator)).collect()));
        }
    }
    if daily_values.is_empty() || effective_day_weights.is_empty() {
        return None;
    }
    let mut raw_metrics = Map::new();
    for key in ["net", "fomo", "panic", "newcomer", "intense"] {
        let v: f64 = daily_values.iter()
            .map(|(day, values)| eff_of(*day) * values.get(key).copied().unwrap_or(0.0))
            .sum();
        raw_metrics.insert(key.into(), json!(v));
    }
    let raw_of = |k: &str| raw_metrics[k].as_f64().unwrap_or(0.0);
    {
        let mut raw_day_weights = Map::new();
        let mut eff_obj = Map::new();
        for (i, day) in window_days.iter().enumerate() {
            raw_day_weights.insert(day.iso(), json!(TRADING_DAY_WEIGHTS[i]));
        }
        for (day, w) in &effective_day_weights {
            eff_obj.insert(day.iso(), json!(py_round(*w, 6)));
        }
        let extra = json!({
            "scoringWindow": "latest_three_a_share_trading_days",
            "marketDate": window_days[0].iso(),
            "tradingDays": window_days.iter().map(|d| d.iso()).collect::<Vec<_>>(),
            "rawDayWeights": Value::Object(raw_day_weights),
            "effectiveDayWeights": Value::Object(eff_obj),
            "availableTradingDayCount": effective_day_weights.len(),
            "missingTradingDaysExcluded": window_days.len() - effective_day_weights.len(),
            "nonTradingPostsExcluded": non_trading_excluded,
            "missingDaysAssumedNeutral": false,
        });
        if let (Value::Object(dst), Value::Object(src)) = (&mut sampling_policy, extra) {
            dst.extend(src);
        }
    }
    let median_comments = if record_type == MEASURED {
        let mut vals: Vec<f64> = annotated.iter()
            .map(|p| safe_int(get(p, "comments"), 0) as f64).collect();
        vals.sort_by(|a, b| a.partial_cmp(b).unwrap());
        let n = vals.len();
        if n % 2 == 1 { vals[n / 2] } else { (vals[n / 2 - 1] + vals[n / 2]) / 2.0 }
    } else { 0.0 };
    let daily_equivalent = activity_metrics["weightedDailyPosts3d"]
        .as_f64().unwrap_or(0.0);
    let activity = 50.0 + 30.0 * (((daily_equivalent + 2.0) / 10.0).ln() / 1.3).tanh();
    let interaction = if record_type == MEASURED {
        Some(50.0 + 20.0 * (median_comments.ln_1p() / 3.0).tanh())
    } else { None };
    let attention = round1(activity);
    let attention_baseline = json!({
        "method": "three_trading_day_weighted_post_volume",
        "status": "applied",
        "dailyEquivalent": py_round(daily_equivalent, 3),
        "weightedDailyPosts3d": py_round(daily_equivalent, 3),
        "activityScore": round1(activity),
        "interactionScore": interaction.map(round1),
        "volumeWeight": 1.0,
        "interactionWeight": 0.0,
        "interactionUsedForScoring": false,
        "tradingDays": window_days.iter().map(|d| d.iso()).collect::<Vec<_>>(),
        "effectiveDayWeights": activity_metrics["effectiveDayWeights"].clone(),
        "missingDaysAssumedZero": false,
    });
    let mut signals = json!({
        "optimism": round1(50.0 + 45.0 * raw_of("net")),
        "fomo": signal_from_rate(raw_of("fomo"), "fomo").unwrap(),
        "panic": round1(100.0 * (1.0 - (-raw_of("panic") / 0.12).exp())),
        "newcomer": signal_from_rate(raw_of("newcomer"), "newcomer").unwrap(),
        "intensity": signal_from_rate(raw_of("intense"), "intensity").unwrap(),
        "attention": attention,
    });
    signals["heat"] = json!(round1(
        signals["fomo"].as_f64().unwrap() * 0.30
        + signals["newcomer"].as_f64().unwrap() * 0.15
        + signals["intensity"].as_f64().unwrap() * 0.25
        + signals["attention"].as_f64().unwrap() * 0.30));
    let gw_sum: f64 = annotated.iter()
        .map(|p| f_or0(get(p, "grassrootsStyleWeight"))).sum();
    let daily_raw: Vec<Value> = window_days.iter().enumerate().map(|(index, day)| {
        let day_posts: Vec<&Value> = annotated_by_day.get(day)
            .cloned().unwrap_or_default();
        let values = daily_values.iter().find(|(d, _)| d == day);
        json!({
            "date": day.iso(),
            "rawWeight": TRADING_DAY_WEIGHTS[index],
            "effectiveWeight": py_round(eff_of(*day), 6),
            "sampleCount": (py_round(day_posts.iter()
                .map(|p| f_or0(get(p, "grassrootsStyleWeight"))).sum::<f64>(), 0)
                as i64).max(0),
            "rawSampleCount": day_posts.len(),
            "available": values.is_some(),
            "metrics": values.map(|(_, v)| {
                let mut m = Map::new();
                for key in ["net", "fomo", "panic", "newcomer", "intense"] {
                    m.insert(key.into(),
                        json!(py_round(v.get(key).copied().unwrap_or(0.0), 6)));
                }
                Value::Object(m)
            }),
        })
    }).collect();
    let count_label = |label: &str| annotated.iter()
        .filter(|p| s_or_empty(get(p, "label")) == label).count();
    let recent24 = activity_sample.iter()
        .filter(|p| published_trading_day(p) == Some(window_days[0])).count();
    let mut eff_obj = Map::new();
    for (day, w) in &effective_day_weights {
        eff_obj.insert(day.iso(), json!(py_round(*w, 6)));
    }
    Some(json!({
        "signals": signals,
        "raw": Value::Object(raw_metrics),
        "dailyRaw": daily_raw,
        "posts": annotated,
        "activity": activity_metrics,
        "sampleCount": (py_round(gw_sum, 0) as i64).max(0),
        "rawSampleCount": annotated.len(),
        "grassrootsEffectiveSample": py_round(gw_sum, 3),
        "grassrootsFullWeightShare": py_round(
            annotated.iter()
                .filter(|p| f_or0(get(p, "grassrootsStyleWeight")) >= 0.95)
                .count() as f64 / annotated.len().max(1) as f64, 4),
        "activityPostCount": activity_sample.len(),
        "recent24": recent24,
        "recent7": activity_sample.len(),
        "tradingWindowPosts": activity_sample.len(),
        "currentTradingDayPosts": recent24,
        "tradingWindow": {
            "marketDate": window_days[0].iso(),
            "tradingDays": window_days.iter().map(|d| d.iso()).collect::<Vec<_>>(),
            "rawDayWeights": TRADING_DAY_WEIGHTS.to_vec(),
            "effectiveDayWeights": Value::Object(eff_obj),
            "availableTradingDayCount": effective_day_weights.len(),
            "missingTradingDaysExcluded": window_days.len() - effective_day_weights.len(),
            "nonTradingPostsExcluded": non_trading_excluded,
        },
        "medianComments": median_comments,
        "bullish": count_label("看多"),
        "bearish": count_label("看空"),
        "neutral": count_label("中性"),
        "samplingPolicy": sampling_policy,
        "attentionBaseline": attention_baseline,
    }))
}
pub fn persona_evidence_diagnostics(analyses: &[Value],
                                    baseline_direction: f64, as_of: i64) -> Value {
    let mut owned: Vec<Value> = Vec::new();
    for analysis in analyses {
        for post in arr(get(analysis, "posts")) {
            if PERSONA_EVIDENCE_KEYS.contains(
                &s_or_empty(get(&post, "personaEvidence")).as_str()) {
                owned.push(post);
            }
        }
    }
    let pool: Vec<&Value> = owned.iter().collect();
    let mut candidates = Map::new();
    let mut evidence_counts = Map::new();
    let mut reason_counts = Map::new();
    for persona in PERSONA_EVIDENCE_KEYS.iter().copied() {
        let cohort: Vec<&Value> = pool.iter().copied()
            .filter(|p| s_or_empty(get(p, "personaEvidence")) == persona).collect();
        evidence_counts.insert(persona.into(), json!(cohort.len()));
        let mut reasons: Vec<(String, i64)> = Vec::new();
        for post in &cohort {
            let r = match get(post, "personaEvidenceReason") {
                Some(v) => py_str(v),
                None => "None".to_string(),
            };
            match reasons.iter_mut().find(|(k, _)| *k == r) {
                Some((_, n)) => *n += 1,
                None => reasons.push((r, 1)),
            }
        }
        let mut rmap = Map::new();
        for (k, n) in reasons { rmap.insert(k, json!(n)); }
        reason_counts.insert(persona.into(), Value::Object(rmap));
        let sources: HashSet<String> = cohort.iter().map(|p| {
            let s = s_or_empty(get(p, "sourceKey"));
            if s.is_empty() { "unknown".into() } else { s }
        }).collect();
        let platforms: HashSet<String> = cohort.iter().map(|p| {
            let s = s_or_empty(get(p, "platform"));
            if s.is_empty() { "unknown".into() } else { s }
        }).collect();
        if cohort.is_empty() {
            candidates.insert(persona.into(), json!({
                "available": false, "evidencePosts": 0, "sourceCount": 0,
                "platformCount": 0, "maskedDirectionRaw": Value::Null,
                "evidenceWeight": 0.0, "candidateShrunkDirection": Value::Null,
            }));
            continue;
        }
        let mut weighted_net = 0.0;
        let mut denominator = 0.0;
        for post in &cohort {
            let weight = (if s_or_empty(get(post, "kind")) == "comment" { 0.72 } else { 1.0 })
                * 0.5f64.powf(post_age_days(post, Some(as_of)) / 7.0);
            denominator += weight;
            weighted_net += weight
                * (safe_int(get(post, "maskedRawScore"), 0) as f64 / 2.2).tanh();
        }
        let raw_direction = round1(50.0 + 45.0 * weighted_net / denominator.max(1e-9));
        let sample_ratio = (cohort.len() as f64 / 20.0).min(1.0);
        let source_ratio = (sources.len() as f64 / 3.0).min(1.0);
        let platform_ratio = (platforms.len() as f64 / 2.0).min(1.0);
        let evidence_weight = (sample_ratio * source_ratio * platform_ratio)
            .sqrt().min(0.65);
        let candidate = baseline_direction
            + evidence_weight * (raw_direction - baseline_direction);
        candidates.insert(persona.into(), json!({
            "available": true,
            "evidencePosts": cohort.len(),
            "sourceCount": sources.len(),
            "platformCount": platforms.len(),
            "maskedDirectionRaw": raw_direction,
            "evidenceWeight": py_round(evidence_weight, 3),
            "candidateShrunkDirection": round1(candidate),
        }));
    }
    json!({
        "status": "experimental_not_used_in_formal_scores",
        "formalScoresUnchanged": true,
        "interpretation": {
            "baoma": "家庭/生活资金或稳健长期型表达，不推断真实身份",
            "novice": "明确提问、求教或首次入市型表达",
            "retail": "明确买卖、仓位或主动交易型表达",
        },
        "exclusivePriority": PERSONA_EVIDENCE_KEYS.to_vec(),
        "maskedBeforeCandidateScoring": true,
        "evidenceCounts": Value::Object(evidence_counts),
        "reasonCounts": Value::Object(reason_counts),
        "candidates": Value::Object(candidates),
    })
}
pub fn build_platform_calibration(results: &Value, as_of: Option<i64>,
                                  record_type: &str) -> Value {
    let as_of = as_of_or_now(as_of);
    // platform -> key -> values, first-appearance order
    let mut order: Vec<String> = Vec::new();
    let mut calib: HashMap<String, HashMap<String, Vec<f64>>> = HashMap::new();
    if let Value::Object(map) = results {
        // serde_json Map order = insertion with preserve_order, else
        // sorted; Python iterates results.values() insertion order.
        for source in map.values() {
            let posts = arr(get(source, "posts"));
            let Some(analysis) = source_analysis(&posts, Some(as_of), record_type)
                else { continue };
            let platform = {
                let p = s_or_empty(get(source, "platform"));
                if p.is_empty() { "unknown".into() } else { p }
            };
            if !calib.contains_key(&platform) { order.push(platform.clone()); }
            let entry = calib.entry(platform).or_default();
            for key in SIGNAL_KEYS.iter().copied() {
                entry.entry(key.into()).or_default()
                    .push(analysis["signals"][key].as_f64().unwrap_or(0.0));
            }
            let activity = &analysis["activity"];
            entry.entry("activityVelocity".into()).or_default()
                .push(f_or0(get(activity, "logPostingVelocity")));
            let breadth = match get(activity, "uniqueAuthorRatio3d") {
                Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
                _ => f_or0(get(activity, "uniqueAuthorRatio24")),
            };
            entry.entry("activityBreadth".into()).or_default().push(breadth);
        }
    }
    let mut out = Map::new();
    for platform in order {
        let signals = &calib[&platform];
        let mut smap = Map::new();
        for (key, values) in signals {
            let mut sorted = values.clone();
            sorted.sort_by(|a, b| a.partial_cmp(b).unwrap());
            smap.insert(key.clone(), json!(sorted));
        }
        out.insert(platform, Value::Object(smap));
    }
    Value::Object(out)
}
pub fn percentile_score(values: &[f64], value: f64, low: f64, high: f64) -> f64 {
    if values.len() < 8 { return 50.0; }
    let lower = values.iter().filter(|c| **c < value).count();
    let equal = values.iter().filter(|c| **c == value).count();
    let percentile = (lower as f64 + 0.5 * equal.max(1) as f64) / values.len() as f64;
    low + (high - low) * percentile
}
fn f64_list(v: Option<&Value>) -> Vec<f64> {
    arr(v).iter().filter_map(|x| f_val(x)).collect()
}
pub fn calibrate_source_analysis(analysis: &Value, platform: &str,
                                 calibration: &Value) -> Value {
    let mut signals = obj(&analysis["signals"]);
    let reference = calibration.get(platform).cloned().unwrap_or(Value::Null);
    for key in SIGNAL_KEYS.iter().copied() {
        let absolute = signals.get(key).and_then(|v| f_val(v)).unwrap_or(0.0);
        let ref_values = f64_list(get(&reference, key));
        if ref_values.len() < 8 { continue; }
        let relative = percentile_score(&ref_values, absolute, 20.0, 80.0);
        let absolute_weight = ABSOLUTE_SIGNAL_WEIGHT.iter()
            .find(|(k, _)| *k == key).map(|(_, w)| *w).unwrap_or(0.75);
        signals.insert(key.into(),
            json!(round1(absolute * absolute_weight + relative * (1.0 - absolute_weight))));
    }
    let mut activity = obj(&analysis["activity"]);
    let activity_reference = f64_list(get(&reference, "activityVelocity"));
    let breadth_reference = f64_list(get(&reference, "activityBreadth"));
    if activity_reference.len() >= 8 {
        let velocity_score = percentile_score(&activity_reference,
            f_or0(activity.get("logPostingVelocity")), 15.0, 85.0);
        let breadth_value = match activity.get("uniqueAuthorRatio3d") {
            Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
            _ => f_or0(activity.get("uniqueAuthorRatio24")),
        };
        let breadth_score = if breadth_reference.len() >= 8 {
            percentile_score(&breadth_reference, breadth_value, 25.0, 75.0)
        } else { 50.0 };
        activity.insert("velocityScore".into(), json!(round1(velocity_score)));
        activity.insert("breadthScore".into(), json!(round1(breadth_score)));
        activity.insert("relativeScore".into(), json!(round1(
            ACTIVITY_VELOCITY_WEIGHT * velocity_score
            + ACTIVITY_BREADTH_WEIGHT * breadth_score)));
    } else {
        let relative = round1(signals.get("attention")
            .and_then(|v| f_val(v)).unwrap_or(50.0));
        activity.insert("relativeScore".into(), json!(relative));
        activity.insert("velocityScore".into(), json!(relative));
        activity.insert("breadthScore".into(), json!(50.0));
    }
    activity.insert("platformReferenceCount".into(),
        json!(activity_reference.len()));
    let sig = |k: &str| signals.get(k).and_then(|v| f_val(v)).unwrap_or(0.0);
    signals.insert("heat".into(), json!(round1(
        sig("fomo") * 0.30 + sig("newcomer") * 0.15
        + sig("intensity") * 0.25 + sig("attention") * 0.30)));
    let mut out = obj(analysis);
    out.insert("signals".into(), Value::Object(signals));
    out.insert("activity".into(), Value::Object(activity));
    Value::Object(out)
}
pub fn _daily_absolute_signals(metrics: &Value) -> Value {
    let net = f_or0(get(metrics, "net"));
    let fomo = f_or0(get(metrics, "fomo")).max(0.0);
    let panic = f_or0(get(metrics, "panic")).max(0.0);
    let newcomer = f_or0(get(metrics, "newcomer")).max(0.0);
    let intense = f_or0(get(metrics, "intense")).max(0.0);
    json!({
        "optimism": round1(50.0 + 45.0 * net),
        "fomo": signal_from_rate(fomo, "fomo").unwrap(),
        "panic": round1(100.0 * (1.0 - (-panic / 0.12).exp())),
        "newcomer": signal_from_rate(newcomer, "newcomer").unwrap(),
        "intensity": signal_from_rate(intense, "intensity").unwrap(),
    })
}
pub fn verified_zero_days_for_source(source: &Value, trading_days: &[Date],
                                     as_of: i64) -> BTreeSet<String> {
    let mut out = BTreeSet::new();
    if s_or_empty(get(source, "platform")) == "ths"
        || !get(source, "chronological").map(py_truthy).unwrap_or(false) {
        return out;
    }
    if get(source, "rawRowsEstimated").map(py_truthy).unwrap_or(false) {
        return out;
    }
    let coverage_status = s_or_empty(get(source, "coverageStatus"));
    let coverage_proved = get(source, "thirdTradingDayReached")
            .map(py_truthy).unwrap_or(false)
        || coverage_status == "third_trading_day_reached"
        || coverage_status == "source_exhausted_before_third_trading_day";
    if !coverage_proved { return out; }
    let (Some(oldest), Some(fetched)) = (
        parse_time_f64(get(source, "oldestSeen")),
        parse_time_f64(get(source, "fetchedAt")),
    ) else { return out };
    let market_day = scoring_market_day(Some(as_of));
    let session_complete = epoch_at(
        DateTime { date: market_day, hour: 15, min: 10, sec: 0 }, 8) as f64;
    if fetched < session_complete { return out; }
    let oldest_day = cn(oldest.floor() as i64).date;
    for day in trading_days {
        if oldest_day < *day && *day <= market_day {
            out.insert(day.iso());
        }
    }
    out
}
pub fn build_daily_calibrated_source_rows(
    results: &Value,
    analyses: &Value,
    trading_days: &[Date],
    as_of: i64,
) -> Value {
    // references[platform][day][key] = [values]
    let mut references: HashMap<String, HashMap<String, HashMap<String, Vec<f64>>>>
        = HashMap::new();
    let mut base_rows: Vec<(String, Vec<(String, Value)>)> = Vec::new();
    let results_obj = obj(results);
    for (source_key, source) in &results_obj {
        let platform = {
            let p = s_or_empty(get(source, "platform"));
            if p.is_empty() { "unknown".into() } else { p }
        };
        let analysis = analyses.get(source_key);
        let raw_rows = analysis.map(|a| arr(get(a, "dailyRaw"))).unwrap_or_default();
        let raw_by_day: HashMap<String, Value> = raw_rows.iter()
            .filter(|r| get(r, "date").map(py_truthy).unwrap_or(false))
            .map(|r| (py_str(get(r, "date").unwrap()), r.clone())).collect();
        let activity = analysis.map(|a| a["activity"].clone())
            .unwrap_or(Value::Null);
        let activity_rows = arr(get(&activity, "dailyPostCounts"));
        let activity_by_day: HashMap<String, Value> = activity_rows.iter()
            .filter(|r| get(r, "date").map(py_truthy).unwrap_or(false))
            .map(|r| (py_str(get(r, "date").unwrap()), r.clone())).collect();
        let verified_zeros =
            verified_zero_days_for_source(source, trading_days, as_of);
        let mut source_days: Vec<(String, Value)> = Vec::new();
        for day in trading_days {
            let day_key = day.iso();
            let raw_row = raw_by_day.get(&day_key);
            let empty = Value::Null;
            let activity_row = activity_by_day.get(&day_key).unwrap_or(&empty);
            if let Some(raw_row) = raw_row.filter(|r|
                get(r, "available").map(py_truthy).unwrap_or(false)) {
                let raw_metrics = get(raw_row, "metrics")
                    .filter(|m| m.is_object()).cloned().unwrap_or(json!({}));
                let signals = _daily_absolute_signals(&raw_metrics);
                let volume = match get(activity_row, "equivalentPosts") {
                    Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
                    _ => f_or0(get(activity_row, "postCount")),
                }.max(0.0);
                let post_count = safe_int(get(activity_row, "postCount"),
                    safe_int(get(raw_row, "sampleCount"), 0)).max(0);
                let unique_authors =
                    safe_int(get(activity_row, "uniqueAuthors"), 0).max(0);
                let breadth = if post_count != 0 {
                    unique_authors as f64 / post_count as f64
                } else { 0.0 };
                source_days.push((day_key.clone(), json!({
                    "status": "observed",
                    "sampleCount": safe_int(get(raw_row, "sampleCount"), 0).max(0),
                    "signals": signals,
                    "volume": volume,
                    "uniqueAuthorRatio": breadth,
                })));
                let refs = references.entry(platform.clone()).or_default()
                    .entry(day_key.clone()).or_default();
                if let Value::Object(sig) = &signals {
                    for (k, v) in sig {
                        refs.entry(k.clone()).or_default()
                            .push(v.as_f64().unwrap_or(0.0));
                    }
                }
                refs.entry("volume".into()).or_default().push(volume);
                refs.entry("breadth".into()).or_default().push(breadth);
            } else if verified_zeros.contains(&day_key) {
                source_days.push((day_key.clone(), json!({
                    "status": "verified_zero", "sampleCount": 0, "volume": 0.0,
                })));
                let refs = references.entry(platform.clone()).or_default()
                    .entry(day_key.clone()).or_default();
                refs.entry("volume".into()).or_default().push(0.0);
                refs.entry("breadth".into()).or_default().push(0.0);
            } else {
                source_days.push((day_key.clone(), json!({
                    "status": "unobserved", "sampleCount": 0,
                })));
            }
        }
        base_rows.push((source_key.clone(), source_days));
    }
    let mut calibrated = Map::new();
    for (source_key, source_days) in &base_rows {
        let platform = {
            let p = s_or_empty(get(&results_obj[source_key], "platform"));
            if p.is_empty() { "unknown".into() } else { p }
        };
        let mut days_map = Map::new();
        for (day_key, row) in source_days {
            if s_or_empty(get(row, "status")) != "observed" {
                days_map.insert(day_key.clone(), row.clone());
                continue;
            }
            let reference = references.get(&platform)
                .and_then(|p| p.get(day_key));
            let ref_list = |k: &str| -> Vec<f64> {
                reference.and_then(|r| r.get(k)).cloned().unwrap_or_default()
            };
            let mut signals = obj(&row["signals"]);
            for signal_key in ["optimism", "fomo", "panic", "newcomer", "intensity"] {
                let baseline = FAIR_SIGNAL_BASELINES.iter()
                    .find(|(k, _)| k == &signal_key).map(|(_, v)| *v).unwrap_or(50.0);
                let absolute = signals.get(signal_key)
                    .and_then(|v| f_val(v)).unwrap_or(baseline);
                let values = ref_list(signal_key);
                if values.len() >= 8 {
                    let relative = percentile_score(&values, absolute, 20.0, 80.0);
                    let absolute_weight = ABSOLUTE_SIGNAL_WEIGHT.iter()
                        .find(|(k, _)| k == &signal_key).map(|(_, w)| *w)
                        .unwrap_or(0.75);
                    signals.insert(signal_key.into(), json!(round1(
                        absolute_weight * absolute
                        + (1.0 - absolute_weight) * relative)));
                }
            }
            let volume_values = ref_list("volume");
            let breadth_values = ref_list("breadth");
            if volume_values.len() >= 8 {
                let volume_score = percentile_score(&volume_values,
                    f_or0(get(row, "volume")), 15.0, 85.0);
                let breadth_score = if breadth_values.len() >= 8 {
                    percentile_score(&breadth_values,
                        f_or0(get(row, "uniqueAuthorRatio")), 25.0, 75.0)
                } else { 50.0 };
                signals.insert("attention".into(), json!(round1(
                    ACTIVITY_VELOCITY_WEIGHT * volume_score
                    + ACTIVITY_BREADTH_WEIGHT * breadth_score)));
            } else {
                signals.insert("attention".into(), json!(50.0));
            }
            let mut out_row = obj(row);
            out_row.insert("signals".into(), Value::Object(signals));
            out_row.insert("calibrationReferenceCount".into(),
                json!(volume_values.len()));
            days_map.insert(day_key.clone(), Value::Object(out_row));
        }
        calibrated.insert(source_key.clone(), Value::Object(days_map));
    }
    Value::Object(calibrated)
}
pub fn _fair_source_rows(
    results: &Value,
    source_keys: &[&str],
    analyses: &Value,
    daily_rows: &Value,
    unit_for_source: &Value,
) -> Vec<Value> {
    let mut rows = Vec::new();
    for source_key in source_keys {
        let Some(source) = results.get(*source_key) else { continue };
        if !source.is_object() { continue; }
        let unit_key = s_or_empty(unit_for_source.get(*source_key));
        if unit_key.is_empty() { continue; }
        let platform = {
            let p = s_or_empty(get(source, "platform"));
            if p.is_empty() { "unknown".into() } else { p }
        };
        rows.push(json!({
            "sourceKey": source_key,
            "unitKey": unit_key,
            "companyKey": unit_key,
            "channel": platform,
            "platform": platform,
            "analysis": analyses.get(*source_key)
                .filter(|a| py_truthy(a)).cloned().unwrap_or(json!({})),
            "dailySignals": daily_rows.get(*source_key)
                .cloned().unwrap_or(json!({})),
        }));
    }
    rows
}
/// channel_fairness_model.aggregate_channel_fairness, injected by the
/// fairness block: (source_rows, trading_day_isos, channel_specs) -> fair.
pub type FairAggregator<'a> =
    dyn Fn(&[Value], &[String], &Value) -> Value + 'a;
pub fn _summarize_fairness(
    fair: &Value,
    unit_names: &Value,
    source_rows: &[Value],
    trading_days: &[Date],
    channel_specs: &Value,
    aggregate_channel_fairness: &FairAggregator,
) -> Value {
    let mut diagnostics = obj(&fair["diagnostics"]);
    let mut platform_summary: Vec<Value> = Vec::new();
    for raw in arr(diagnostics.get("platformSummary")) {
        if !raw.is_object() { continue; }
        let key = match get(&raw, "key") {
            Some(v) if py_truthy(v) => py_str(v),
            _ => s_or_empty(get(&raw, "channel")),
        };
        let mut row = obj(&raw);
        row.insert("key".into(), json!(key));
        row.insert("name".into(),
            json!(platform_name(&key).unwrap_or(&key)));
        let volume_eligible = match get(&raw, "allowAttention") {
            Some(v) => py_truthy(v),
            None => key != "ths",
        };
        row.insert("volumeEligible".into(), json!(volume_eligible));
        row.insert("formalWeightMeaning".into(), json!(
            "目标席位固定25%；证据不足部分收缩到中性，不转给其他渠道"));
        platform_summary.push(Value::Object(row));
    }
    diagnostics.insert("platformSummary".into(), json!(platform_summary));
    let mut labelled_units: Vec<(String, Vec<Value>)> = Vec::new();
    if let Some(Value::Object(units)) = diagnostics.get("unitWeights").cloned() {
        for (channel, raw_rows) in &units {
            let rows = match raw_rows {
                Value::Array(rows) => rows.iter()
                    .filter(|r| r.is_object())
                    .map(|r| {
                        let k = s_or_empty(get(r, "key"));
                        let mut row = obj(r);
                        row.insert("name".into(), json!(
                            unit_names.get(&k).map(py_str).unwrap_or(k)));
                        Value::Object(row)
                    }).collect(),
                _ => Vec::new(),
            };
            labelled_units.push((channel.clone(), rows));
        }
    }
    let mut labelled_obj = Map::new();
    for (channel, rows) in &labelled_units {
        labelled_obj.insert(channel.clone(), json!(rows));
    }
    diagnostics.insert("unitWeights".into(), Value::Object(labelled_obj));
    let specs_obj = obj(channel_specs);
    let expected_units = |spec: &Value| -> Vec<String> {
        arr(get(spec, "expectedUnits")).iter().map(py_str).collect()
    };
    let unit_names_obj = obj(unit_names);
    // Python iterates unit_names insertion order (= representative
    // company order); serde Map keys are sorted, so recover that
    // order from the first company-mode spec's expectedUnits
    // (channel order eastmoney/sina/ths/taoguba), then any
    // remaining company units in spec order.
    let mut company_keys: Vec<String> = Vec::new();
    for channel in FAIR_CHANNELS {
        if let Some(spec) = specs_obj.get(channel) {
            if s_or_empty(get(spec, "mode")) == "company" {
                for key in expected_units(spec) {
                    if unit_names_obj.contains_key(&key)
                        && !company_keys.contains(&key) {
                        company_keys.push(key);
                    }
                }
            }
        }
    }
    let mut company_weights: Vec<Value> = Vec::new();
    for company_key in &company_keys {
        let mut target = 0.0;
        let mut influence = 0.0;
        for (channel, spec) in &specs_obj {
            let expected = expected_units(spec);
            if s_or_empty(get(spec, "mode")) != "company"
                || !expected.contains(company_key) {
                continue;
            }
            target += 0.25 / expected.len().max(1) as f64;
            if let Some((_, rows)) =
                labelled_units.iter().find(|(c, _)| c == channel) {
                for row in rows {
                    if s_or_empty(get(row, "key")) == *company_key {
                        influence += f_or0(get(row, "formalInfluence"));
                    }
                }
            }
        }
        company_weights.push(json!({
            "key": company_key,
            "name": unit_names.get(company_key).map(py_str)
                .unwrap_or_else(|| company_key.clone()),
            "targetWeight": py_round(target, 6),
            "effectiveWeight": py_round(influence, 6),
            "neutralisedWeight": py_round((target - influence).max(0.0), 6),
        }));
    }
    diagnostics.insert("companyWeights".into(), json!(company_weights));
    diagnostics.insert("expectedCompanyCount".into(), json!(company_keys.len()));
    let observed_company_keys: HashSet<String> = source_rows.iter()
        .filter(|row| {
            company_keys.contains(&s_or_empty(get(row, "unitKey")))
                && get(&row["analysis"], "sampleCount")
                    .map(py_truthy).unwrap_or(false)
        })
        .map(|row| s_or_empty(get(row, "unitKey"))).collect();
    diagnostics.insert("providedCompanyCount".into(),
        json!(observed_company_keys.len()));
    let daily_diagnostics: Vec<Value> =
        arr(diagnostics.get("effectiveDayWeights")).into_iter()
            .filter(|r| r.is_object()).collect();
    let point_coverage = diagnostics.get("channelPointCoverage").cloned()
        .unwrap_or(Value::Null);
    let coverage = if let Value::Object(pc) = &point_coverage {
        pc.values().filter(|v| v.is_object())
            .map(|v| f_or0(get(v, "optimism"))).sum::<f64>()
            / FAIR_CHANNELS.len().max(1) as f64
    } else { 0.0 };
    let latest_channels = daily_diagnostics.first()
        .map(|d| d["channels"].clone()).unwrap_or(Value::Null);
    let latest_observed = if let Value::Object(lc) = &latest_channels {
        lc.values().filter(|row| row.is_object()
            && s_or_empty(get(row, "status")) == "observed").count()
    } else { 0 };
    let reliability = f_or0(diagnostics.get("reliabilityPercent"));
    let base_composite = fair["scores"].get("composite")
        .and_then(|v| f_val(v)).unwrap_or(50.0);
    let mut sensitivity_values = vec![base_composite];
    for omitted in FAIR_CHANNELS {
        if source_rows.iter().any(|r| s_or_empty(get(r, "channel")) == omitted) {
            let trial_rows: Vec<Value> = source_rows.iter()
                .filter(|r| s_or_empty(get(r, "channel")) != omitted)
                .cloned().collect();
            let days: Vec<String> =
                trading_days.iter().map(|d| d.iso()).collect();
            let trial = aggregate_channel_fairness(
                &trial_rows, &days, channel_specs);
            sensitivity_values.push(trial["scores"].get("composite")
                .and_then(|v| f_val(v)).unwrap_or(50.0));
        }
    }
    let stability_low = sensitivity_values.iter().copied()
        .fold(f64::INFINITY, f64::min);
    let stability_high = sensitivity_values.iter().copied()
        .fold(f64::NEG_INFINITY, f64::max);
    let stability_delta = sensitivity_values.iter()
        .map(|v| (v - base_composite).abs()).fold(0.0f64, f64::max);
    let concentration = diagnostics.get("concentration").cloned()
        .unwrap_or(Value::Null);
    let observed_channels = safe_int(get(&fair["metrics"], "observedChannelCount"), 0);
    let rank_eligible = get(fair, "available").map(py_truthy).unwrap_or(false)
        && observed_channels >= 3
        && coverage >= 0.45
        && latest_observed >= 2
        && reliability >= 20.0
        && stability_delta <= 10.0
        && !get(&concentration, "capBreached").map(py_truthy).unwrap_or(false);
    let confidence_label = if reliability >= 55.0 && coverage >= 0.80
            && observed_channels == 4 && stability_delta <= 5.0 {
        "高"
    } else if reliability >= 20.0 && coverage >= 0.45
            && observed_channels >= 3 && stability_delta <= 10.0 {
        "中"
    } else { "低" };
    diagnostics.insert("modelVersion".into(), json!(FAIRNESS_MODEL_VERSION));
    diagnostics.insert("formalPointEstimateNotSampleWeighted".into(), json!(true));
    diagnostics.insert("formalPointEstimateNotSampleProportionWeighted".into(),
        json!(true));
    diagnostics.insert("sampleCountAffectsOwnNeutralShrinkOnly".into(), json!(true));
    diagnostics.insert("fixedChannelTargetWeight".into(), json!(0.25));
    diagnostics.insert("channelWeightsNeverRedistributed".into(), json!(true));
    diagnostics.insert("weightedCompanyCoverage".into(),
        json!(py_round(coverage, 6)));
    diagnostics.insert("weightedChannelCoverage".into(),
        json!(py_round(coverage, 6)));
    diagnostics.insert("latestObservedCompanyCount".into(),
        json!(observed_company_keys.len()));
    diagnostics.insert("latestObservedChannelCount".into(),
        json!(latest_observed));
    diagnostics.insert("observedChannelCount".into(), json!(observed_channels));
    diagnostics.insert("rankEligible".into(), json!(rank_eligible));
    diagnostics.insert("confidenceLabel".into(), json!(confidence_label));
    diagnostics.insert("stabilityBand".into(), json!({
        "type": "leave_one_channel_out",
        "low": py_round(stability_low, 1),
        "high": py_round(stability_high, 1),
        "maxDelta": py_round(stability_delta, 1),
        "isStatisticalConfidenceInterval": false,
    }));
    Value::Object(diagnostics)
}
pub fn score_fair_group(
    results: &Value,
    source_keys: &[&str],
    analyses: &Value,
    daily_rows: &Value,
    unit_for_source: &Value,
    unit_names: &Value,
    trading_days: &[Date],
    channel_specs: &Value,
    aggregate_channel_fairness: &FairAggregator,
) -> Value {
    let source_rows = _fair_source_rows(
        results, source_keys, analyses, daily_rows, unit_for_source);
    let days: Vec<String> = trading_days.iter().map(|d| d.iso()).collect();
    let mut fair = aggregate_channel_fairness(&source_rows, &days, channel_specs);
    let diagnostics = _summarize_fairness(
        &fair, unit_names, &source_rows, trading_days, channel_specs,
        aggregate_channel_fairness);
    fair["diagnostics"] = diagnostics;
    let volume_rows: Vec<&Value> = source_rows.iter()
        .filter(|row| s_or_empty(get(row, "channel")) != "ths"
            && row["analysis"].is_object())
        .collect();
    let lower_bound: f64 = volume_rows.iter().map(|row| {
        f_or0(get(&row["analysis"]["activity"], "weightedDailyPosts3d"))
    }).sum();
    let expected_volume_units: usize = obj(channel_specs).values()
        .filter(|spec| get(spec, "allowAttention")
            .map(py_truthy).unwrap_or(true))
        .map(|spec| arr(get(spec, "expectedUnits")).len()).sum();
    let observed_volume_units: HashSet<(String, String)> = volume_rows.iter()
        .filter(|row| get(&row["analysis"], "sampleCount")
            .map(py_truthy).unwrap_or(false))
        .map(|row| (s_or_empty(get(row, "channel")),
                    s_or_empty(get(row, "unitKey")))).collect();
    let mut metrics = obj(&fair["metrics"]);
    metrics.insert("coverageAdjustedVolume".into(),
        json!(py_round(lower_bound, 3)));
    metrics.insert("weightedVolumeLowerBound".into(),
        json!(py_round(lower_bound, 3)));
    metrics.insert("volumeCoverage".into(), json!(py_round(
        observed_volume_units.len() as f64
            / expected_volume_units.max(1) as f64, 6)));
    fair["metrics"] = Value::Object(metrics);
    fair
}
pub fn capped_distribution(raw_weights: &[f64], cap: f64, target: f64)
    -> Vec<f64>
{
    if raw_weights.is_empty() || target <= 0.0 {
        return vec![0.0; raw_weights.len()];
    }
    let target = target.min(cap * raw_weights.len() as f64);
    let mut remaining: Vec<usize> = (0..raw_weights.len()).collect();
    let mut result = vec![0.0; raw_weights.len()];
    let mut remaining_target = target;
    while !remaining.is_empty() && remaining_target > 1e-9 {
        let total: f64 = remaining.iter()
            .map(|i| raw_weights[*i].max(1e-9)).sum();
        let mut newly_capped: Vec<usize> = Vec::new();
        for index in &remaining {
            let proposed = remaining_target * raw_weights[*index].max(1e-9) / total;
            if proposed >= cap - 1e-9 {
                result[*index] = cap;
                newly_capped.push(*index);
            }
        }
        if newly_capped.is_empty() {
            for index in &remaining {
                result[*index] =
                    remaining_target * raw_weights[*index].max(1e-9) / total;
            }
            break;
        }
        for index in newly_capped {
            remaining.retain(|i| *i != index);
            remaining_target -= cap;
        }
    }
    result
}
pub fn select_samples(analyses: &[Value], limit: i64, as_of: Option<i64>,
                      record_type: &str) -> Vec<Value> {
    let as_of = as_of_or_now(as_of);
    let mut pool: Vec<Value> = Vec::new();
    for analysis in analyses {
        pool.extend(arr(get(analysis, "posts")));
    }
    pool.sort_by(|a, b| {
        let key = |post: &Value| {
            let age = post_age_days(post, Some(as_of));
            safe_int(get(post, "rawScore"), 0).abs() as f64 * 2.5
                + if record_type == MEASURED {
                    (safe_int(get(post, "comments"), 0) as f64).ln_1p()
                } else { 0.0 }
                + if age <= 1.0 { 2.0 } else { 0.0 }
                - age * 0.05
        };
        key(b).partial_cmp(&key(a)).unwrap_or(std::cmp::Ordering::Equal)
    });
    let mut selected: Vec<Value> = Vec::new();
    let mut platform_counts: HashMap<String, i64> = HashMap::new();
    for post in &pool {
        let platform = {
            let p = s_or_empty(get(post, "platform"));
            if p.is_empty() { "unknown".into() } else { p }
        };
        if *platform_counts.get(&platform).unwrap_or(&0) >= 4 { continue; }
        selected.push(json!({
            "title": get(post, "title").cloned().unwrap_or(Value::Null),
            "label": get(post, "label").cloned().unwrap_or(Value::Null),
            "score": safe_int(get(post, "rawScore"), 0),
            "comments": if record_type == MEASURED {
                safe_int(get(post, "comments"), 0) } else { 0 },
            "clicks": if record_type == MEASURED {
                safe_int(get(post, "clicks"), 0) } else { 0 },
            "source": match get(post, "source") {
                Some(v) if py_truthy(v) => v.clone(),
                _ => json!(platform_name(&platform).unwrap_or("公开社区")),
            },
            "platform": platform,
            "platformName": platform_name(&platform).unwrap_or(&platform),
            "publishTime": get(post, "publishTime").cloned().unwrap_or(Value::Null),
        }));
        *platform_counts.entry(platform).or_insert(0) += 1;
        if selected.len() as i64 >= limit { break; }
    }
    selected
}
pub fn analyze_group(posts: &[Value], calibration: Option<&Value>,
                     as_of: Option<i64>, record_type: &str) -> Value {
    let as_of = as_of_or_now(as_of);
    // by_source in first-appearance order
    let mut source_order: Vec<String> = Vec::new();
    let mut by_source: HashMap<String, Vec<Value>> = HashMap::new();
    for post in posts {
        let key = {
            let s = s_or_empty(get(post, "sourceKey"));
            if s.is_empty() { "unknown".into() } else { s }
        };
        if !by_source.contains_key(&key) { source_order.push(key.clone()); }
        by_source.entry(key).or_default().push(post.clone());
    }
    let mut source_rows: Vec<(String, Value)> = Vec::new();
    for source_key in &source_order {
        let source_posts = &by_source[source_key];
        let Some(mut analysis) =
            source_analysis(source_posts, Some(as_of), record_type) else {
            continue;
        };
        if let Some(calibration) = calibration.filter(|c| py_truthy(c)) {
            let platform = {
                let p = s_or_empty(get(&source_posts[0], "platform"));
                if p.is_empty() {
                    source_key.split(':').next().unwrap_or("").to_string()
                } else { p }
            };
            analysis = calibrate_source_analysis(&analysis, &platform, calibration);
        }
        source_rows.push((source_key.clone(), analysis));
    }
    if source_rows.is_empty() {
        let mut empty = Map::new();
        for key in SIGNAL_KEYS.iter().copied().chain(["heat"]) {
            empty.insert(key.to_string(), json!(50.0));
        }
        empty.insert("panic".into(), json!(0.0));
        let empty = Value::Object(empty);
        return json!({
            "available": false,
            "signals": empty,
            "scores": score_personas(&empty, 50.0),
            "diagnostics": {
                "totalPosts": posts.len(), "recentPosts": 0, "recent7Posts": 0,
                "samplePosts": 0, "bullishPosts": 0, "bearishPosts": 0,
                "neutralPosts": 0, "bullishRatio": 0.0, "bearishRatio": 0.0,
                "fomoRate": 0.0, "panicRate": 0.0, "newcomerRate": 0.0,
                "platformCount": 0, "sourceCount": 0, "activityIndex": 50.0,
                "estimatedDailyPosts": 0.0, "uniqueAuthors24": 0,
                "weightedDailyPosts3d": 0.0, "tradingWindowPosts": 0,
                "uniqueAuthors3d": 0,
                "personaEvidence": persona_evidence_diagnostics(&[], 50.0, as_of),
            },
            "samplePosts": [], "platforms": [], "breadth": 50.0,
        });
    }
    // by_platform (platform = source_key prefix) in first-appearance order
    let mut platform_order: Vec<String> = Vec::new();
    let mut by_platform: HashMap<String, Vec<usize>> = HashMap::new();
    for (i, (source_key, _)) in source_rows.iter().enumerate() {
        let platform = source_key.split(':').next().unwrap_or("").to_string();
        if !by_platform.contains_key(&platform) {
            platform_order.push(platform.clone());
        }
        by_platform.entry(platform).or_default().push(i);
    }
    let mut platform_rows: Vec<Value> = Vec::new();
    let mut reliabilities: Vec<f64> = Vec::new();
    for platform in &platform_order {
        let rows: Vec<&(String, Value)> = by_platform[platform].iter()
            .map(|i| &source_rows[*i]).collect();
        let reliability: Vec<f64> = rows.iter().map(|(_, item)| {
            (item["sampleCount"].as_f64().unwrap_or(0.0) / 20.0).sqrt().min(1.0)
        }).collect();
        let source_cap = if rows.len() == 1 { 1.0 }
            else if rows.len() == 2 { 0.60 } else { 0.55 };
        let source_weights = capped_distribution(&reliability, source_cap, 1.0);
        let mut signals = Map::new();
        for key in SIGNAL_KEYS.iter().copied().chain(["panic", "heat"]) {
            let v: f64 = source_weights.iter().zip(rows.iter())
                .map(|(w, (_, item))| w * item["signals"][key].as_f64().unwrap_or(0.0))
                .sum();
            signals.insert(key.to_string(), json!(round1(v)));
        }
        let mut raw = Map::new();
        for key in ["net", "fomo", "panic", "newcomer", "intense"] {
            let v: f64 = source_weights.iter().zip(rows.iter())
                .map(|(w, (_, item))| w * item["raw"][key].as_f64().unwrap_or(0.0))
                .sum();
            raw.insert(key.into(), json!(v));
        }
        let activity_relative: f64 = source_weights.iter().zip(rows.iter())
            .map(|(w, (_, item))| {
                let rel = match get(&item["activity"], "relativeScore") {
                    Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
                    _ => 50.0,
                };
                w * rel
            }).sum();
        let sample_total: i64 = rows.iter()
            .map(|(_, i)| i["sampleCount"].as_i64().unwrap_or(0)).sum();
        reliabilities.push((sample_total as f64 / 24.0).sqrt().min(1.0));
        platform_rows.push(json!({
            "key": platform,
            "name": platform_name(platform).unwrap_or(platform),
            "activityEligible": platform == "eastmoney" || platform == "sina",
            "signals": Value::Object(signals),
            "raw": Value::Object(raw),
            "sampleCount": sample_total,
            "sourceCount": rows.len(),
            "recent24": rows.iter()
                .map(|(_, i)| i["recent24"].as_i64().unwrap_or(0)).sum::<i64>(),
            "activity": {
                "relativeScore": round1(activity_relative),
                "postingVelocity": py_round(rows.iter().map(|(_, i)|
                    f_or0(get(&i["activity"], "postingVelocity"))).sum::<f64>(), 3),
                "weightedDailyPosts3d": py_round(rows.iter().map(|(_, i)| {
                    match get(&i["activity"], "weightedDailyPosts3d") {
                        Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
                        _ => f_or0(get(&i["activity"], "postingVelocity")),
                    }
                }).sum::<f64>(), 3),
                "uniqueAuthors3d": rows.iter().map(|(_, i)|
                    safe_int(get(&i["activity"], "uniqueAuthors3d"), 0)).sum::<i64>(),
                "uniqueAuthors24": rows.iter().map(|(_, i)|
                    safe_int(get(&i["activity"], "uniqueAuthors24"), 0)).sum::<i64>(),
                "lowerBoundSourceCount": rows.iter().filter(|(_, i)|
                    get(&i["activity"], "lowerBound").map(py_truthy)
                        .unwrap_or(false)).count(),
            },
        }));
    }
    let platform_cap = if platform_rows.len() == 1 { 1.0 }
        else if platform_rows.len() == 2 { 0.65 } else { 0.40 };
    let platform_weights =
        capped_distribution(&reliabilities, platform_cap, 1.0);
    let mut signals = Map::new();
    for key in SIGNAL_KEYS.iter().copied() {
        let items: Vec<(f64, Option<f64>)> = platform_weights.iter()
            .zip(platform_rows.iter())
            .map(|(w, row)| (*w, Some(row["signals"][key].as_f64().unwrap_or(0.0))))
            .collect();
        let value = normalized_weighted_average(&items);
        signals.insert(key.into(), json!(round1(value.unwrap_or(50.0))));
    }
    let panic_items: Vec<(f64, Option<f64>)> = platform_weights.iter()
        .zip(platform_rows.iter())
        .map(|(w, row)| (*w, Some(row["signals"]["panic"].as_f64().unwrap_or(0.0))))
        .collect();
    signals.insert("panic".into(), json!(round1(
        normalized_weighted_average(&panic_items).unwrap_or(0.0))));
    let sig = |m: &Map<String, Value>, k: &str|
        m[k].as_f64().unwrap_or(0.0);
    signals.insert("heat".into(), json!(round1(
        sig(&signals, "fomo") * 0.30 + sig(&signals, "newcomer") * 0.15
        + sig(&signals, "intensity") * 0.25 + sig(&signals, "attention") * 0.30)));
    let activity_items: Vec<(f64, Option<f64>)> = platform_weights.iter()
        .zip(platform_rows.iter())
        .map(|(w, row)| {
            let eligible = get(row, "activityEligible")
                .map(py_truthy).unwrap_or(false);
            let rel = match get(&row["activity"], "relativeScore") {
                Some(v) if py_truthy(v) => f_val(v).unwrap_or(0.0),
                _ => 50.0,
            };
            (if eligible { *w } else { 0.0 }, Some(rel))
        }).collect();
    let activity_index = round1(normalized_weighted_average(&activity_items)
        .unwrap_or_else(|| sig(&signals, "attention")));
    let confidence = (source_rows.len() as f64 / 5.0).min(1.0);
    let hot_share = source_rows.iter()
        .filter(|(_, a)| a["signals"]["heat"].as_f64().unwrap_or(0.0) >= 50.0)
        .count() as f64 / source_rows.len() as f64;
    let breadth = round1(50.0 + (hot_share - 0.5) * 100.0 * confidence);
    let signals_value = Value::Object(signals);
    let scores = score_personas(&signals_value, breadth);
    let annotated: Vec<Value> =
        source_rows.iter().map(|(_, a)| a.clone()).collect();
    let persona_diagnostics = persona_evidence_diagnostics(
        &annotated, signals_value["optimism"].as_f64().unwrap_or(50.0), as_of);
    let sample_count: i64 = annotated.iter()
        .map(|i| i["sampleCount"].as_i64().unwrap_or(0)).sum();
    let bullish: i64 = annotated.iter()
        .map(|i| i["bullish"].as_i64().unwrap_or(0)).sum();
    let bearish: i64 = annotated.iter()
        .map(|i| i["bearish"].as_i64().unwrap_or(0)).sum();
    let neutral: i64 = annotated.iter()
        .map(|i| i["neutral"].as_i64().unwrap_or(0)).sum();
    let raw_weights: Vec<i64> = annotated.iter()
        .map(|i| i["sampleCount"].as_i64().unwrap_or(0)).collect();
    let raw_total = raw_weights.iter().sum::<i64>().max(1);
    let raw_agg = |key: &str| -> f64 {
        raw_weights.iter().zip(annotated.iter())
            .map(|(w, i)| *w as f64 * i["raw"][key].as_f64().unwrap_or(0.0))
            .sum::<f64>() / raw_total as f64
    };
    for (weight, row) in platform_weights.iter().zip(platform_rows.iter_mut()) {
        row["weight"] = json!(py_round(weight * 100.0, 1));
    }
    let mut attention_status: Vec<(String, i64)> = Vec::new();
    let mut attention_reasons: Vec<(String, i64)> = Vec::new();
    for item in &annotated {
        let status = match get(&item["attentionBaseline"], "status") {
            Some(v) if py_truthy(v) => py_str(v),
            _ => "unknown".to_string(),
        };
        match attention_status.iter_mut().find(|(k, _)| *k == status) {
            Some((_, n)) => *n += 1,
            None => attention_status.push((status, 1)),
        }
        if let Some(reason) = get(&item["attentionBaseline"], "reason")
            .filter(|v| py_truthy(v)) {
            let reason = py_str(reason);
            match attention_reasons.iter_mut().find(|(k, _)| *k == reason) {
                Some((_, n)) => *n += 1,
                None => attention_reasons.push((reason, 1)),
            }
        }
    }
    let counter_obj = |pairs: &[(String, i64)]| {
        let mut m = Map::new();
        for (k, n) in pairs { m.insert(k.clone(), json!(n)); }
        Value::Object(m)
    };
    let sampling_rows: Vec<Value> = annotated.iter()
        .map(|i| i["samplingPolicy"].clone()).collect();
    let window_days = scoring_trading_days(Some(as_of));
    let mut daily_count_map: Vec<(String, f64, f64, f64)> = window_days.iter()
        .map(|d| (d.iso(), 0.0, 0.0, 0.0)).collect();
    for item in &annotated {
        for row in arr(get(&item["activity"], "dailyPostCounts")) {
            if !row.is_object() { continue; }
            let day_text = s_or_empty(get(&row, "date"));
            if let Some(entry) =
                daily_count_map.iter_mut().find(|(d, ..)| *d == day_text) {
                entry.1 += safe_int(get(&row, "postCount"), 0).max(0) as f64;
                entry.2 += f_or0(get(&row, "equivalentPosts")).max(0.0);
                entry.3 += safe_int(get(&row, "uniqueAuthors"), 0).max(0) as f64;
            }
        }
    }
    let available_days: Vec<Date> = daily_count_map.iter()
        .filter(|(_, pc, ..)| *pc > 0.0)
        .filter_map(|(d, ..)| Date::parse(d)).collect();
    let group_effective =
        normalized_trading_day_weights(as_of, &available_days);
    let daily_post_counts: Vec<Value> = window_days.iter().enumerate()
        .map(|(index, day)| {
            let entry = daily_count_map.iter()
                .find(|(d, ..)| *d == day.iso()).unwrap();
            json!({
                "date": day.iso(),
                "rawWeight": TRADING_DAY_WEIGHTS[index],
                "effectiveWeight": py_round(group_effective.iter()
                    .find(|(d, _)| d == day).map(|(_, w)| *w).unwrap_or(0.0), 6),
                "postCount": entry.1 as i64,
                "equivalentPosts": py_round(entry.2, 1),
                "uniqueAuthors": entry.3 as i64,
                "available": entry.1 > 0.0,
            })
        }).collect();
    let sum_field = |key: &str| annotated.iter()
        .map(|i| i[key].as_i64().unwrap_or(0)).sum::<i64>();
    let diagnostics = json!({
        "totalPosts": posts.len(),
        "recentPosts": sum_field("recent24"),
        "recent7Posts": sum_field("recent7"),
        "samplePosts": sample_count,
        "bullishPosts": bullish,
        "bearishPosts": bearish,
        "neutralPosts": neutral,
        "bullishRatio": py_round(bullish as f64 / sample_count.max(1) as f64 * 100.0, 1),
        "bearishRatio": py_round(bearish as f64 / sample_count.max(1) as f64 * 100.0, 1),
        "fomoRate": py_round(raw_agg("fomo") * 100.0, 1),
        "panicRate": py_round(raw_agg("panic") * 100.0, 1),
        "newcomerRate": py_round(raw_agg("newcomer") * 100.0, 1),
        "platformCount": platform_rows.len(),
        "sourceCount": source_rows.len(),
        "activityIndex": activity_index,
        "estimatedDailyPosts": py_round(annotated.iter()
            .map(|i| f_or0(get(&i["activity"], "postingVelocity")))
            .sum::<f64>(), 1),
        "weightedDailyPosts3d": py_round(annotated.iter()
            .map(|i| f_or0(get(&i["activity"], "weightedDailyPosts3d")))
            .sum::<f64>(), 1),
        "tradingDays": window_days.iter().map(|d| d.iso()).collect::<Vec<_>>(),
        "dailyPostCounts": daily_post_counts,
        "currentTradingDayPosts": daily_post_counts.first()
            .map(|r| r["postCount"].as_i64().unwrap_or(0)).unwrap_or(0),
        "activityVelocityWeight": ACTIVITY_VELOCITY_WEIGHT,
        "activityBreadthWeight": ACTIVITY_BREADTH_WEIGHT,
        "tradingWindowPosts": annotated.iter()
            .map(|i| safe_int(get(i, "tradingWindowPosts"), 0)).sum::<i64>(),
        "uniqueAuthors3d": annotated.iter()
            .map(|i| safe_int(get(&i["activity"], "uniqueAuthors3d"), 0))
            .sum::<i64>(),
        "uniqueAuthors24": annotated.iter()
            .map(|i| safe_int(get(&i["activity"], "uniqueAuthors24"), 0))
            .sum::<i64>(),
        "activityLowerBoundSourceCount": annotated.iter()
            .filter(|i| get(&i["activity"], "lowerBound")
                .map(py_truthy).unwrap_or(false)).count(),
        "available": true,
        "personaEvidence": persona_diagnostics,
        "samplingPolicy": {
            "mode": record_type,
            "capPerSourcePublishedDay": if record_type != MEASURED {
                json!(ESTIMATED_SOURCE_DAY_LIMIT) } else { Value::Null },
            "postsBefore": sampling_rows.iter()
                .map(|i| safe_int(get(i, "postsBefore"), 0)).sum::<i64>(),
            "postsAfterAuthorLimit": sampling_rows.iter()
                .map(|i| safe_int(get(i, "postsAfterAuthorLimit"), 0)).sum::<i64>(),
            "postsSelected": sampling_rows.iter()
                .map(|i| safe_int(get(i, "postsSelected"), 0)).sum::<i64>(),
            "activityPosts": annotated.iter()
                .map(|i| safe_int(get(i, "activityPostCount"), 0)).sum::<i64>(),
            "sourceDayBucketsCapped": sampling_rows.iter()
                .map(|i| safe_int(get(i, "sourceDayBucketsCapped"), 0)).sum::<i64>(),
            "selectionUsesSentiment": false,
        },
        "attentionBaseline": {
            "mode": record_type,
            "method": "three_trading_day_weighted_post_volume",
            "sourceStatusCounts": counter_obj(&attention_status),
            "fallbackReasons": counter_obj(&attention_reasons),
            "missingDaysAssumedZero": false,
            "tradingDayWeights": TRADING_DAY_WEIGHTS.to_vec(),
            "usesFutureDates": false,
            "usesInteractions": false,
        },
    });
    json!({
        "available": true,
        "signals": signals_value,
        "scores": scores,
        "diagnostics": diagnostics,
        "samplePosts": select_samples(&annotated, 10, Some(as_of), record_type),
        "platforms": platform_rows,
        "breadth": breadth,
    })
}
pub fn score_personas(signals: &Value, breadth: f64) -> Value {
    let getf = |k: &str| signals.get(k).and_then(|v| f_val(v)).unwrap_or(50.0);
    let (optimism, fomo, newcomer, intensity, attention) = (
        getf("optimism"), getf("fomo"), getf("newcomer"),
        getf("intensity"), getf("attention"));
    let baoma = optimism * 0.25 + fomo * 0.25 + newcomer * 0.15
        + intensity * 0.15 + attention * 0.15 + breadth * 0.05;
    let novice = optimism * 0.15 + fomo * 0.20 + newcomer * 0.30
        + intensity * 0.15 + attention * 0.15 + breadth * 0.05;
    let retail = optimism * 0.30 + fomo * 0.20 + newcomer * 0.05
        + intensity * 0.15 + attention * 0.20 + breadth * 0.10;
    let (b, n, r) = (
        py_round(clamp(baoma, 0.0, 100.0), 0) as i64,
        py_round(clamp(novice, 0.0, 100.0), 0) as i64,
        py_round(clamp(retail, 0.0, 100.0), 0) as i64);
    json!({"baoma": b, "novice": n, "retail": r,
           "composite": py_round((b + n + r) as f64 / 3.0, 0) as i64})
}
pub fn source_public_info(result: &Value) -> Value {
    let platform = match get(result, "platform") {
        Some(v) => py_str(v),
        None => "None".to_string(),
    };
    json!({
        "code": get(result, "code").cloned().unwrap_or(Value::Null),
        "name": get(result, "name").cloned().unwrap_or(Value::Null),
        "url": get(result, "url").cloned().unwrap_or(Value::Null),
        "platform": get(result, "platform").cloned().unwrap_or(Value::Null),
        "platformName": platform_name(&platform).unwrap_or(&platform),
        "fresh": get(result, "fresh").map(py_truthy).unwrap_or(false),
        "coverage": {
            "rawRows": safe_int(get(result, "rawRows"), 0),
            "pageCount": safe_int(get(result, "pageCount"), 0),
            "oldestSeen": get(result, "oldestSeen").cloned().unwrap_or(Value::Null),
            "newestSeen": get(result, "newestSeen").cloned().unwrap_or(Value::Null),
            "capHit": get(result, "capHit").cloned().unwrap_or(Value::Null),
            "chronological": get(result, "chronological")
                .map(py_truthy).unwrap_or(false),
            "coverageDays": arr(get(result, "coverageDays")),
            "thirdTradingDayReached": get(result, "thirdTradingDayReached")
                .map(py_truthy).unwrap_or(false),
            "freshFetchedNow": get(result, "freshFetchedNow")
                .map(py_truthy).unwrap_or(false),
            "cacheAge": get(result, "cacheAge").cloned().unwrap_or(Value::Null),
            "coverageStatus": get(result, "coverageStatus")
                .cloned().unwrap_or(Value::Null),
            "paginationMode": get(result, "paginationMode")
                .cloned().unwrap_or(Value::Null),
        },
    })
}
pub fn sector_attention_weights(sectors: &[Value]) -> Vec<f64> {
    if sectors.is_empty() { return Vec::new(); }
    let equal = 1.0 / sectors.len() as f64;
    let reliability: Vec<f64> = sectors.iter().map(|item| {
        let metrics = &item["metrics"];
        let expected = safe_int(get(item, "expectedSourceCount"), 0);
        let expected = if expected != 0 { expected } else { 5 };
        ((f_or0(get(metrics, "sourceCount")) / expected.max(1) as f64).min(1.0)
            * (f_or0(get(metrics, "platformCount"))
                / PLATFORM_NAMES.len() as f64).min(1.0)).sqrt()
    }).collect();
    let reliability_total = reliability.iter().sum::<f64>().max(1e-9);
    let attention: Vec<f64> = sectors.iter().zip(reliability.iter())
        .map(|(item, quality)| {
            let att = item["signals"].get("attention")
                .and_then(|v| f_val(v)).unwrap_or(50.0);
            att.max(1.0) * quality.max(0.15)
        }).collect();
    let total_attention: f64 = attention.iter().sum();
    let raw: Vec<f64> = reliability.iter().zip(attention.iter())
        .map(|(quality, value)| {
            0.5 * quality / reliability_total + 0.5 * value / total_attention
        }).collect();
    capped_distribution(&raw, 2.0 * equal, 1.0)
}
pub fn aggregate_sector_parents(sectors: &[Value]) -> Vec<Value> {
    let mut grouped: HashMap<String, Vec<&Value>> = HashMap::new();
    let mut expected_counts: HashMap<String, i64> = HashMap::new();
    let mut parent_names: HashMap<String, String> = HashMap::new();
    for item in sectors {
        let sector_key = s_or_empty(get(item, "key"));
        let parent_key = {
            let p = s_or_empty(get(item, "parentKey"));
            if p.is_empty() { sector_key.clone() } else { p }
        };
        let parent_name = {
            let n = s_or_empty(get(item, "parentName"));
            if !n.is_empty() { n }
            else {
                let n2 = s_or_empty(get(item, "name"));
                if n2.is_empty() { parent_key.clone() } else { n2 }
            }
        };
        *expected_counts.entry(parent_key.clone()).or_insert(0) += 1;
        parent_names.insert(parent_key.clone(), parent_name);
        if get(item, "available").map(py_truthy).unwrap_or(false) {
            grouped.entry(parent_key).or_default().push(item);
        }
    }
    let mut ordered_parent_keys: Vec<String> =
        PARENT_SECTORS.iter().map(|(k, _)| k.to_string()).collect();
    let mut extra: Vec<String> = grouped.keys()
        .filter(|k| !ordered_parent_keys.contains(k)).cloned().collect();
    extra.sort();
    ordered_parent_keys.extend(extra);
    let mut rows: Vec<Value> = Vec::new();
    for parent_key in &ordered_parent_keys {
        let children: Vec<&Value> =
            grouped.get(parent_key).cloned().unwrap_or_default();
        let expected = expected_counts.get(parent_key).copied()
            .unwrap_or_else(|| SECTOR_PARENT_KEYS.iter()
                .filter(|(_, p)| p == parent_key).count() as i64)
            .max(1);
        let mut signals = Map::new();
        for signal_key in SIGNAL_KEYS.iter().copied().chain(["panic", "heat"]) {
            let baseline = FAIR_SIGNAL_BASELINES.iter()
                .find(|(k, _)| *k == signal_key).map(|(_, v)| *v).unwrap_or(50.0);
            let deviation: f64 = children.iter().map(|child| {
                child["signals"].get(signal_key)
                    .and_then(|v| f_val(v)).unwrap_or(baseline) - baseline
            }).sum::<f64>() / expected as f64;
            signals.insert(signal_key.to_string(),
                json!(round1(baseline + deviation)));
        }
        rows.push(json!({
            "key": parent_key,
            "name": parent_names.get(parent_key).cloned().unwrap_or_else(||
                PARENT_SECTORS.iter().find(|(k, _)| k == parent_key)
                    .map(|(_, v)| v.to_string())
                    .unwrap_or_else(|| parent_key.clone())),
            "available": !children.is_empty(),
            "availableChildCount": children.len(),
            "expectedChildCount": expected,
            "coverage": py_round(children.len() as f64 / expected as f64, 6),
            "childWeight": py_round(1.0 / expected as f64, 6),
            "missingChildrenNeutralised":
                (expected - children.len() as i64).max(0),
            "signals": Value::Object(signals),
        }));
    }
    rows
}

// ------------------------------------------------------------------- tests
// Golden vectors generated by running the Python originals
// (barometer/common.py+lexicon.py+scoring.py) on the fixtures below;
// numeric tolerance 1e-9.
#[cfg(test)]
mod tests {
    use super::*;
    const AS_OF: i64 = 1798101000; // 2026-12-24 16:30 CN
    fn close(a: f64, b: f64) {
        assert!((a - b).abs() <= 1e-9, "{} != {}", a, b);
    }
    fn close_v(v: &Value, b: f64) { close(v.as_f64().unwrap(), b); }
    fn epoch(s: &str) -> i64 { parse_time(Some(&json!(s))).unwrap() }
    fn post(id: i64, title: &str, when: &str, author: &str) -> Value {
        post_src(id, title, when, author, "eastmoney:zssh000001", "eastmoney")
    }
    fn post_src(id: i64, title: &str, when: &str, author: &str,
                source_key: &str, platform: &str) -> Value {
        json!({
            "id": format!("{}:{}", platform, id), "title": title,
            "published": epoch(when),
            "publishTime": format!("{}:00+08:00", when.replace(' ', "T")),
            "comments": 0, "clicks": 0, "likes": 0,
            "sourceKey": source_key,
            "sourceCode": source_key.split(':').nth(1).unwrap(),
            "source": "上证指数吧", "platform": platform,
            "authorKey": author, "kind": "post",
        })
    }
    fn fixture_a() -> Vec<Value> {
        let mut a = vec![
            post(1, "大涨涨停，满仓上车看多", "2026-12-24 10:00", "a1"),
            post(2, "新手求问，能买吗？成本多少", "2026-12-24 11:00", "a2"),
            post(3, "宝妈的闲钱，稳健定投拿着不动，看好长期", "2026-12-24 12:00", "a3"),
            post(4, "暴跌清仓割肉，太难受了", "2026-12-23 10:00", "a1"),
            post(5, "突破站上就买入，跌破就卖出止损", "2026-12-23 11:00", "a4"),
            post(6, "龙头强势继续涨，赚钱了", "2026-12-22 10:00", "a5"),
            post(7, "垃圾股天天跌，套牢亏损", "2026-12-22 11:00", "a6"),
            post(8, "大涨看多满仓", "2026-12-20 10:00", "a7"),
            post(9, "加微信进群领取资料", "2026-12-24 13:00", "a8"),
            post(10, "大涨看多", "2026-12-24 14:00", "a9"),
        ];
        a[0]["comments"] = json!(10); a[0]["likes"] = json!(5);
        a[1]["comments"] = json!(3);
        a[3]["comments"] = json!(20);
        a[5]["kind"] = json!("comment");
        a[9]["certified"] = json!(true);
        a
    }
    fn fixture_b() -> Vec<Value> {
        let mut b = vec![
            post_src(1, "普涨回暖，机会来了", "2026-12-24 10:30", "b1",
                     "sina:sh000001", "sina"),
            post_src(2, "下跌破位减仓担心", "2026-12-23 10:30", "b2",
                     "sina:sh000001", "sina"),
            post_src(3, "小白第一次开户，请教老师怎么操作", "2026-12-24 12:30", "b3",
                     "sina:sh000001", "sina"),
        ];
        b[0]["comments"] = json!(7);
        b
    }

    #[test]
    fn golden_sentiment_and_persona() {
        let cases = [
            ("大涨涨停，满仓上车看多", 6), ("暴跌清仓割肉，太难受了", -6),
            ("不要加仓，谨慎追高", -3), ("龙头天天跌", 1),
            ("突破就买入，跌破就卖出", 0), ("看不懂，为什么涨停又大跌", 0),
            ("所谓龙头，就这？", -3), ("卖出当前股票，买入别的标的", -2),
            ("没有龙头，弱势寻底", -4), ("资金在跑路，关灯吃面", -6),
            ("稳了，继续涨，红盘回本", 4), ("突破不了，卖出止损", -6),
        ];
        for (text, want) in cases {
            assert_eq!(sentiment_score(text, None, None), want, "{}", text);
        }
        assert_eq!(sentiment_score("卖出贵州茅台，买入宁德时代",
            Some(&json!("贵州茅台")), None), -2);
        assert_eq!(sentiment_score("卖出宁德时代，买入贵州茅台",
            Some(&json!("贵州茅台")), None), 2);
        assert_eq!(sentiment_score("清仓上证指数，换入别的",
            None, Some(&json!("上证指数吧"))), -6);
        assert_eq!(classify_persona_evidence("宝妈的闲钱，稳健定投，看好"),
            (Some("baoma"), Some("explicit_household"), "的 ， ，看好".into()));
        assert_eq!(classify_persona_evidence("每月定投，低风险保本"),
            (Some("baoma"), Some("cautious_household_style"), "每月".into()));
        assert_eq!(classify_persona_evidence("新手求问能买吗，成本多少"),
            (Some("novice"), Some("explicit_question_or_learning"),
             "求问 ，成本多少".into()));
        assert_eq!(classify_persona_evidence("满仓持仓，成本十块，止损位在哪"),
            (Some("retail"), Some("active_trading_language"),
             "十块， 位在哪".into()));
        assert_eq!(classify_persona_evidence("今天天气不错，出去走走"),
            (None, None, "今天天气不错，出去走走".into()));
        assert_eq!(classify_persona_evidence("孩子学费要交了，股票套牢了"),
            (Some("baoma"), Some("explicit_household"),
             "要交了，股票套牢了".into()));
        assert!(newcomer_flag("能买吗") && newcomer_flag("走势如何？")
            && !newcomer_flag("大涨"));
        assert!(!contains_nonnegated("不要满仓", FOMO_WORDS));
        assert!(contains_nonnegated("满仓上车", FOMO_WORDS));
    }
    #[test]
    fn golden_common() {
        assert_eq!(clean_text(Some(&json!(
            "<hx_stock code=\"x\">stockName:贵州茅台,600519</hx_stock> 大涨 &amp; 涨停 <b>看多</b>")), 260),
            "贵州茅台 大涨 & 涨停 看多");
        assert_eq!(clean_text(Some(&json!("<hx_at>某人</hx_at>hello   world&#33;")), 260),
            "hello world!");
        assert!(valid_text("大涨看多满仓上车"));
        assert!(!valid_text("加微信进群"));
        assert!(!valid_text("签到"));
        assert!(!valid_text("点赞关注我，盘中操作带大家今日上车私信我，这是一个很长的营销文本啊朋友们快来看看"));
        close(grassroots_style_weight(&json!({"title": "我满仓了，怎么办？"})), 1.0);
        let long = format!("复盘投研产业链估值基本面研报投资策略{}", "分析".repeat(200));
        close(grassroots_style_weight(&json!({"title": long})), 0.09);
        close(grassroots_style_weight(&json!({"title": "x".repeat(700),
            "kind": "comment", "stockTagCount": 3})), 0.35);
        close(grassroots_style_weight(&json!({"title": "大涨", "certified": true})), 0.0);
        assert_eq!(parse_time(Some(&json!(1766622600000i64))), Some(1766622600));
        assert_eq!(parse_time(Some(&json!("2026-12-24 16:30"))), Some(AS_OF));
        assert_eq!(parse_time(Some(&json!("2026/12/24 16:30"))), Some(AS_OF));
        assert_eq!(parse_time(Some(&json!("bad"))), None);
        assert_eq!(parse_time(Some(&json!(""))), None);
        assert_eq!(scoring_market_day(Some(AS_OF)).iso(), "2026-12-24");
        assert_eq!(scoring_market_day(Some(epoch("2026-12-24 10:00"))).iso(), "2026-12-23");
        assert_eq!(scoring_market_day(Some(epoch("2026-12-26 12:00"))).iso(), "2026-12-25");
        assert_eq!(scoring_market_day(Some(epoch("2026-10-01 12:00"))).iso(), "2026-09-30");
        let days: Vec<String> = scoring_trading_days(Some(AS_OF))
            .iter().map(|d| d.iso()).collect();
        assert_eq!(days, ["2026-12-24", "2026-12-23", "2026-12-22"]);
        assert_eq!(third_scoring_day(Some(AS_OF)).iso(), "2026-12-22");
        let mp = make_post(&MakePost {
            post_id: &json!(1), text: "大涨", published: epoch("2026-12-24 10:00"),
            comments: &json!("3"), clicks: &Value::Null, likes: &json!(2),
            source_key: "eastmoney:zssh000001", source_code: "zssh000001",
            source_name: "上证指数吧", platform: "eastmoney",
            author_key: &json!("a1"), kind: "post", time_inherited: false,
            parent_post_id: &json!(""),
        });
        assert_eq!(mp["id"], "eastmoney:1");
        assert_eq!(mp["publishTime"], "2026-12-24T10:00:00+08:00");
        assert_eq!(mp["comments"], 3);
        assert_eq!(mp["platformName"], "东方财富股吧");
        let meta = collection_metadata(&CollectionMetadata {
            raw_times: &[epoch("2026-12-22 10:00"), epoch("2026-12-24 10:00")],
            posts: &[], raw_rows: 50, page_count: 2, cap_hit: Some(false),
            chronological: true, fresh_fetched_now: true,
            fetched_at: Some(&json!(AS_OF)), third_day_reached: None,
            now: Some(AS_OF),
        });
        assert_eq!(meta["oldestSeen"], "2026-12-22T10:00:00+08:00");
        assert_eq!(meta["coverageDays"], json!(["2026-12-24", "2026-12-22"]));
        assert_eq!(meta["thirdTradingDayReached"], true);
        assert_eq!(meta["cacheAge"], 0);
    }
    #[test]
    fn golden_primitives() {
        let capped = capped_distribution(&[0.9, 0.05, 0.05], 0.55, 1.0);
        close(capped[0], 0.55); close(capped[1], 0.225); close(capped[2], 0.225);
        assert_eq!(capped_distribution(&[1.0, 1.0, 1.0, 1.0], 0.4, 1.0),
                   vec![0.25; 4]);
        assert!(capped_distribution(&[], 0.5, 1.0).is_empty());
        assert_eq!(capped_distribution(&[0.0, 0.0], 0.6, 1.0), vec![0.5, 0.5]);
        close(percentile_score(&[10.,20.,30.,40.,50.,60.,70.,80.], 50., 20., 80.), 53.75);
        close(percentile_score(&[1., 2., 3.], 2., 20., 80.), 50.0);
        close(percentile_score(&[0.,10.,20.,30.,40.,50.,60.,70.,80.,90.], 95., 15., 85.), 88.5);
        assert_eq!(score_personas(&json!({"optimism":60,"fomo":70,"newcomer":40,
            "intensity":55,"attention":65}), 50.0),
            json!({"baoma":59,"novice":56,"retail":60,"composite":58}));
        close(signal_from_rate(0.06, "fomo").unwrap(), 50.0);
        close(signal_from_rate(0.13, "fomo").unwrap(), 72.8);
        close(signal_from_rate(0.0, "newcomer").unwrap(), 35.5);
        close(signal_from_rate(0.5, "intensity").unwrap(), 74.1);
        assert_eq!(signal_from_rate(0.1, "bogus"), None);
        close(engagement_weight(&json!({"comments":10,"likes":5}), true),
              1.4550671430020325);
        close(engagement_weight(&json!({"kind":"comment"}), false), 0.72);
        let a = fixture_a();
        close(post_age_days(&a[0], Some(AS_OF)), 0.2708333333333333);
        assert_eq!(published_trading_day(&a[0]).unwrap().iso(), "2026-12-24");
        let days = scoring_trading_days(Some(AS_OF));
        assert_eq!(trading_day_gap(days[2], days[0]), 2);
        let w = normalized_trading_day_weights(AS_OF, &[days[0], days[2]]);
        close(w[0].1, 0.7142857142857143);
        close(w[1].1, 0.28571428571428575);
        // sha256 stable key (Python hexdigest of fixture A post 1)
        let key = stable_estimated_post_key(&a[0]);
        let hex: String = key.iter().map(|b| format!("{:02x}", b)).collect();
        assert_eq!(hex,
            "132302eafaf143a4a92972f1ec5d877e7501c8255da92bb6ead7e74f47870a0e");
    }
    #[test]
    fn golden_source_analysis() {
        let a = fixture_a();
        for record_type in [MEASURED, ESTIMATED] {
            let r = source_analysis(&a, Some(AS_OF), record_type).unwrap();
            let s = &r["signals"];
            close_v(&s["optimism"], 52.5); close_v(&s["fomo"], 79.7);
            close_v(&s["panic"], 71.3); close_v(&s["newcomer"], 78.0);
            close_v(&s["intensity"], 74.3); close_v(&s["attention"], 33.4);
            close_v(&s["heat"], 64.2);
            close_v(&r["raw"]["net"], 0.055181911081125704);
            close_v(&r["raw"]["fomo"], 0.2503875968992248);
            close_v(&r["raw"]["panic"], 0.15);
            close_v(&r["raw"]["newcomer"], 0.16666666666666666);
            close_v(&r["raw"]["intense"], 0.5166666666666666);
            assert_eq!(r["sampleCount"], 7);
            assert_eq!(r["bullish"], 3); assert_eq!(r["bearish"], 2);
            assert_eq!(r["neutral"], 2); assert_eq!(r["recent24"], 3);
            close_v(&r["activity"]["weightedDailyPosts3d"], 2.444);
            close_v(&r["activity"]["logPostingVelocity"], 1.236634);
            assert_eq!(r["activity"]["uniqueAuthors3d"], 6);
            assert_eq!(r["dailyRaw"][0]["metrics"]["net"], 0.47237);
            assert_eq!(r["dailyRaw"][1]["metrics"]["net"], -0.495741);
            assert_eq!(r["dailyRaw"][2]["metrics"]["fomo"], 0.418605);
            let annot: Vec<(i64, Value, i64)> = r["posts"].as_array().unwrap()
                .iter().map(|p| (p["rawScore"].as_i64().unwrap(),
                    p["personaEvidence"].clone(),
                    p["maskedRawScore"].as_i64().unwrap())).collect();
            assert_eq!(annot, vec![
                (1, json!("baoma"), 1), (0, json!("novice"), 0),
                (6, json!("retail"), 6), (0, json!("retail"), -2),
                (-6, json!("retail"), -6), (-6, json!("retail"), -6),
                (6, json!("retail"), 5)]);
        }
        let b = source_analysis(&fixture_b(), Some(AS_OF), MEASURED).unwrap();
        close_v(&b["signals"]["optimism"], 46.6);
        close_v(&b["signals"]["heat"], 48.3);
        close_v(&b["raw"]["net"], -0.0753507861797093);
        assert_eq!(b["dailyRaw"][2]["available"], false);
        close_v(&b["dailyRaw"][0]["effectiveWeight"], 0.625);
        let (score, meta) = estimated_attention_score(&a, AS_OF);
        close(score, 35.2);
        close_v(&meta["weightedDailyPosts3d"], 2.944);
        assert!(source_analysis(&[], Some(AS_OF), MEASURED).is_none());
    }
    #[test]
    fn golden_analyze_group() {
        let mut posts = fixture_a();
        posts.extend(fixture_b());
        let g = analyze_group(&posts, None, Some(AS_OF), MEASURED);
        assert_eq!(g["available"], true);
        let s = &g["signals"];
        close_v(&s["optimism"], 50.2); close_v(&s["fomo"], 59.7);
        close_v(&s["newcomer"], 78.0); close_v(&s["intensity"], 74.5);
        close_v(&s["attention"], 32.2); close_v(&s["panic"], 43.1);
        close_v(&s["heat"], 57.9);
        assert_eq!(g["scores"],
            json!({"baoma":58,"novice":61,"retail":54,"composite":58}));
        close_v(&g["breadth"], 50.0);
        assert_eq!(g["platforms"][0]["weight"], 60.4);
        assert_eq!(g["platforms"][1]["weight"], 39.6);
        let d = &g["diagnostics"];
        assert_eq!(d["totalPosts"], 13); assert_eq!(d["samplePosts"], 10);
        assert_eq!(d["bullishPosts"], 4); assert_eq!(d["bearishPosts"], 3);
        close_v(&d["fomoRate"], 17.5); close_v(&d["panicRate"], 10.5);
        close_v(&d["newcomerRate"], 21.0);
        close_v(&d["weightedDailyPosts3d"], 4.1);
        assert_eq!(d["currentTradingDayPosts"], 5);
        let persona = &d["personaEvidence"];
        assert_eq!(persona["evidenceCounts"],
            json!({"baoma":1,"novice":2,"retail":6}));
        close_v(&persona["candidates"]["baoma"]["maskedDirectionRaw"], 69.2);
        close_v(&persona["candidates"]["baoma"]["evidenceWeight"], 0.091);
        close_v(&persona["candidates"]["retail"]["candidateShrunkDirection"], 43.5);
        assert_eq!(g["samplePosts"][0]["title"], "大涨涨停，满仓上车看多");
        let empty = analyze_group(&[], None, Some(AS_OF), MEASURED);
        assert_eq!(empty["available"], false);
        close_v(&empty["signals"]["panic"], 0.0);
        assert_eq!(empty["scores"]["composite"], 50);
    }
    #[test]
    fn golden_sampling_merge_calibration() {
        let a = fixture_a();
        let b = fixture_b();
        let results = json!({
            "s1": {"posts": [a[0].clone(), a[1].clone()]},
            "s2": {"posts": [
                {"id": "sina:99", "platform": "sina",
                 "title": a[0]["title"], "published": a[0]["published"]},
                b[0].clone()]},
        });
        let merged = merge_posts(&results, &["s1", "s2"]);
        let ids: Vec<&str> = merged.iter()
            .map(|p| p["id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["eastmoney:2", "sina:1", "eastmoney:1"]);
        let many: Vec<Value> = (0..12).map(|i|
            post(100 + i, &format!("大涨看多第{}帖", i), "2026-12-24 10:00",
                 &format!("u{}", i))).collect();
        let (selected, policy) = select_analysis_sample(&many, ESTIMATED);
        let ids: Vec<&str> = selected.iter()
            .map(|p| p["id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["eastmoney:103", "eastmoney:109", "eastmoney:108",
            "eastmoney:101", "eastmoney:100", "eastmoney:102",
            "eastmoney:107", "eastmoney:104"]);
        assert_eq!(policy["sourceDayBucketsCapped"], 1);
        let same: Vec<Value> = (0..5).map(|i|
            post(200 + i, "大涨看多", "2026-12-24 10:00", "same")).collect();
        let (limited, overflow) = apply_author_daily_limit(&same);
        assert_eq!((limited.len(), overflow), (3, 2));
        // platform calibration + daily rows + calibrate
        let results = json!({
            "eastmoney:zssh000001": {"platform": "eastmoney", "posts": a},
            "sina:sh000001": {"platform": "sina", "posts": b},
        });
        let cal = build_platform_calibration(&results, Some(AS_OF), MEASURED);
        assert_eq!(cal["eastmoney"]["optimism"], json!([52.5]));
        assert_eq!(cal["sina"]["activityVelocity"], json!([0.965081]));
        let analyses = json!({
            "eastmoney:zssh000001":
                source_analysis(&fixture_a(), Some(AS_OF), MEASURED).unwrap(),
            "sina:sh000001":
                source_analysis(&fixture_b(), Some(AS_OF), MEASURED).unwrap(),
        });
        let days = scoring_trading_days(Some(AS_OF));
        let daily = build_daily_calibrated_source_rows(
            &results, &analyses, &days, AS_OF);
        let row = &daily["eastmoney:zssh000001"]["2026-12-24"];
        close_v(&row["signals"]["optimism"], 71.3);
        close_v(&row["signals"]["fomo"], 80.0);
        close_v(&row["signals"]["attention"], 50.0);
        close_v(&daily["eastmoney:zssh000001"]["2026-12-22"]["volume"], 1.72);
        assert_eq!(daily["sina:sh000001"]["2026-12-22"]["status"], "unobserved");
        let mut fake = Map::new();
        for key in ["optimism","fomo","newcomer","intensity","attention",
                    "activityVelocity","activityBreadth"] {
            fake.insert(key.into(), json!([10,20,30,40,50,60,70,80]));
        }
        let fake_cal = json!({"eastmoney": Value::Object(fake)});
        let calibrated = calibrate_source_analysis(
            &analyses["eastmoney:zssh000001"], "eastmoney", &fake_cal);
        close_v(&calibrated["signals"]["optimism"], 54.7);
        close_v(&calibrated["signals"]["attention"], 39.8);
        close_v(&calibrated["signals"]["heat"], 65.9);
        close_v(&calibrated["activity"]["relativeScore"], 20.7);
        assert_eq!(calibrated["activity"]["platformReferenceCount"], 8);
        let zeros = verified_zero_days_for_source(&json!({
            "platform": "eastmoney", "chronological": true,
            "thirdTradingDayReached": true,
            "oldestSeen": "2026-12-21T10:00:00+08:00",
            "fetchedAt": "2026-12-24T16:30:00+08:00",
        }), &days, AS_OF);
        assert_eq!(zeros.len(), 3);
    }
    #[test]
    fn golden_sector_and_public_info() {
        let sectors = vec![
            json!({"key":"pcb","parentKey":"technology",
                "parentName":"科技与数字经济","available":true,
                "signals":{"optimism":70,"fomo":60,"newcomer":50,
                    "intensity":55,"attention":65,"panic":10,"heat":60},
                "metrics":{"sourceCount":4,"platformCount":3},
                "expectedSourceCount":5}),
            json!({"key":"banks","parentKey":"finance_infrastructure",
                "parentName":"金融地产基建","available":true,
                "signals":{"optimism":40,"fomo":45,"newcomer":50,
                    "intensity":50,"attention":45,"panic":20,"heat":46},
                "metrics":{"sourceCount":2,"platformCount":2},
                "expectedSourceCount":5}),
        ];
        let weights = sector_attention_weights(&sectors);
        close(weights[0], 0.6742056731247306);
        close(weights[1], 0.3257943268752694);
        let parents = aggregate_sector_parents(&sectors);
        assert_eq!(parents.len(), 8);
        assert_eq!(parents[0]["key"], "technology");
        close_v(&parents[0]["signals"]["optimism"], 70.0);
        assert_eq!(parents[1]["expectedChildCount"], 2);
        assert_eq!(parents[1]["available"], false);
        close_v(&parents[1]["signals"]["panic"], 0.0);
        close_v(&parents[4]["childWeight"], 0.25);
        let info = source_public_info(&json!({"code":"x","name":"n",
            "platform":"ths","fresh":true,"rawRows":"12"}));
        assert_eq!(info["platformName"], "同花顺板块社区");
        assert_eq!(info["coverage"]["rawRows"], 12);
        assert_eq!(info["url"], Value::Null);
    }
    #[test]
    fn fair_group_injection_plumbing() {
        // Not a Python golden: aggregate_channel_fairness is the fairness
        // block's; here a stub verifies score_fair_group/_summarize wiring.
        let stub = |_rows: &[Value], _days: &[String], _specs: &Value| {
            json!({"available": true,
                   "scores": {"composite": 55.0},
                   "metrics": {"observedChannelCount": 4},
                   "diagnostics": {"reliabilityPercent": 60.0,
                       "channelPointCoverage": {
                           "eastmoney": {"optimism": 0.9},
                           "sina": {"optimism": 0.9},
                           "ths": {"optimism": 0.9},
                           "taoguba": {"optimism": 0.9}},
                       "effectiveDayWeights": [{"channels": {
                           "eastmoney": {"status": "observed"},
                           "sina": {"status": "observed"}}}],
                       "platformSummary": [{"key": "ths"}],
                       "unitWeights": {}}})
        };
        let results = json!({"eastmoney:a": {"platform": "eastmoney"}});
        let analyses = json!({"eastmoney:a": {"sampleCount": 5,
            "activity": {"weightedDailyPosts3d": 2.5}}});
        let days = scoring_trading_days(Some(AS_OF));
        let fair = score_fair_group(&results, &["eastmoney:a"], &analyses,
            &json!({}), &json!({"eastmoney:a": "a"}), &json!({"a": "甲"}),
            &days, &json!({"eastmoney": {"mode": "company",
                "expectedUnits": ["a"]}}), &stub);
        assert_eq!(fair["diagnostics"]["modelVersion"],
                   "channel_equal_four_seats_v1");
        assert_eq!(fair["diagnostics"]["confidenceLabel"], "高");
        assert_eq!(fair["diagnostics"]["rankEligible"], true);
        close_v(&fair["metrics"]["weightedVolumeLowerBound"], 2.5);
        close_v(&fair["metrics"]["volumeCoverage"], 1.0);
    }
}
