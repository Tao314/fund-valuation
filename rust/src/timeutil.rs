//! Civil-date / timezone helpers (no chrono dependency).
//! CN = UTC+8 fixed, JP/KR = UTC+9, TW = UTC+8, US Eastern with DST rules
//! (2nd Sun Mar 02:00 local -> EDT UTC-4, 1st Sun Nov 02:00 -> EST UTC-5),
//! mirroring Python ZoneInfo for the dates this app trades on.

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Date { pub y: i64, pub m: u32, pub d: u32 }

pub fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let yy = if m <= 2 { y - 1 } else { y };
    let era = if yy >= 0 { yy } else { yy - 399 } / 400;
    let yoe = yy - era * 400;
    let mp = ((m + 9) % 12) as i64;
    let doy = (153 * mp + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}
pub fn civil_from_days(z: i64) -> Date {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    Date { y: if m <= 2 { y + 1 } else { y }, m, d }
}
impl Date {
    pub fn days(self) -> i64 { days_from_civil(self.y, self.m, self.d) }
    pub fn add(self, n: i64) -> Date { civil_from_days(self.days() + n) }
    /// Mon=0 .. Sun=6 (Python weekday()). 1970-01-01 was Thursday (=3).
    pub fn weekday(self) -> i64 { (self.days() + 3).rem_euclid(7) }
    pub fn iso(self) -> String { format!("{:04}-{:02}-{:02}", self.y, self.m, self.d) }
    pub fn parse(s: &str) -> Option<Date> {
        let b = s.as_bytes();
        if b.len() < 10 || b[4] != b'-' || b[7] != b'-' { return None; }
        Some(Date { y: s[0..4].parse().ok()?, m: s[5..7].parse().ok()?, d: s[8..10].parse().ok()? })
    }
}

#[derive(Clone, Copy, Debug)]
pub struct DateTime { pub date: Date, pub hour: u32, pub min: u32, pub sec: u32 }
impl DateTime {
    pub fn mins(&self) -> u32 { self.hour * 60 + self.min }
    pub fn fmt(&self) -> String {
        format!("{} {:02}:{:02}:{:02}", self.date.iso(), self.hour, self.min, self.sec)
    }
    pub fn fmt_hm(&self) -> String {
        format!("{} {:02}:{:02}", self.date.iso(), self.hour, self.min)
    }
}

/// epoch -> wall clock at fixed offset hours.
pub fn at_offset(epoch: i64, offset_h: i64) -> DateTime {
    let t = epoch + offset_h * 3600;
    let days = t.div_euclid(86400);
    let rem = t.rem_euclid(86400);
    DateTime { date: civil_from_days(days), hour: (rem / 3600) as u32,
               min: ((rem % 3600) / 60) as u32, sec: (rem % 60) as u32 }
}
pub fn cn(epoch: i64) -> DateTime { at_offset(epoch, 8) }
pub fn jp_kr(epoch: i64) -> DateTime { at_offset(epoch, 9) }
/// wall clock at fixed offset -> epoch.
pub fn epoch_at(dt: DateTime, offset_h: i64) -> i64 {
    dt.date.days() * 86400 + dt.hour as i64 * 3600 + dt.min as i64 * 60
        + dt.sec as i64 - offset_h * 3600
}

fn nth_sunday(y: i64, m: u32, n: u32) -> Date {
    let first = Date { y, m, d: 1 };
    // weekday Mon=0..Sun=6; days until first Sunday
    let delta = (6 - first.weekday()).rem_euclid(7);
    first.add(delta + 7 * (n as i64 - 1))
}
/// US Eastern offset (hours) at epoch: EDT -4 between 2nd Sun Mar 07:00 UTC
/// and 1st Sun Nov 06:00 UTC, else EST -5.
pub fn et_offset(epoch: i64) -> i64 {
    let y = at_offset(epoch, -5).date.y;
    let start = nth_sunday(y, 3, 2).days() * 86400 + 7 * 3600;
    let end = nth_sunday(y, 11, 1).days() * 86400 + 6 * 3600;
    if epoch >= start && epoch < end { -4 } else { -5 }
}
pub fn et(epoch: i64) -> DateTime { at_offset(epoch, et_offset(epoch)) }
/// ET wall clock -> epoch (ambiguous/nonexistent hour: Python zoneinfo
/// fold=0 picks the earlier/DST interpretation; mirror by trying EDT first
/// when it round-trips, else EST).
pub fn epoch_et(dt: DateTime) -> i64 {
    for off in [-4i64, -5] {
        let e = epoch_at(dt, off);
        let back = et(e);
        if back.date == dt.date && back.hour == dt.hour && back.min == dt.min {
            return e;
        }
    }
    epoch_at(dt, -5)
}

pub const US_HOLIDAYS: &[(i64, u32, u32)] = &[
    (2025,12,25),
    (2026,1,1),(2026,1,19),(2026,2,16),(2026,4,3),(2026,5,25),(2026,6,19),
    (2026,7,3),(2026,9,7),(2026,11,26),(2026,12,25),
    (2027,1,1),(2027,1,18),(2027,2,15),(2027,3,26),(2027,5,31),(2027,6,18),
    (2027,7,5),(2027,9,6),(2027,11,25),(2027,12,24),
];
pub const US_EARLY_CLOSE: &[(i64, u32, u32)] = &[(2026,11,27),(2026,12,24),(2027,11,26)];
/// HKEX half-day trading (morning only, close 12:00 HKT): Eve of
/// Lunar New Year, Christmas Eve, New Year's Eve. 2026 per HKEX
/// CT/075/25; 2027 same three eves -- extend yearly. Mirrors
/// app.py HK_HALF_DAYS (2026-02-16 is also a CN holiday;
/// 2026-09-25 is a full HK session, not a half day).
pub const HK_HALF_DAYS: &[(i64, u32, u32)] = &[
    (2026,2,16),(2026,12,24),(2026,12,31),
    (2027,2,5),(2027,12,24),(2027,12,31),
];
pub const CN_HOLIDAYS: &[(i64, u32, u32)] = &[
    (2026,1,1),
    (2026,2,16),(2026,2,17),(2026,2,18),(2026,2,19),(2026,2,20),(2026,2,23),
    (2026,4,6),(2026,5,1),(2026,5,4),(2026,5,5),(2026,6,19),(2026,9,25),
    (2026,10,1),(2026,10,2),(2026,10,5),(2026,10,6),(2026,10,7),
];
fn in_set(set: &[(i64, u32, u32)], d: Date) -> bool {
    set.iter().any(|&(y, m, dd)| y == d.y && m == d.m && dd == d.d)
}
pub fn is_us_holiday(d: Date) -> bool { in_set(US_HOLIDAYS, d) }
pub fn is_us_early_close(d: Date) -> bool { in_set(US_EARLY_CLOSE, d) }
pub fn is_cn_holiday(d: Date) -> bool { in_set(CN_HOLIDAYS, d) }
pub fn is_hk_half_day(d: Date) -> bool { in_set(HK_HALF_DAYS, d) }
/// Epoch of the 12:00 HK half-day close on now_cn's date, or None.
/// Points strictly after it are not HK session data.
pub fn hk_half_close_epoch(now_cn: DateTime) -> Option<i64> {
    if !is_hk_half_day(now_cn.date) { return None; }
    Some(epoch_at(DateTime { date: now_cn.date, hour: 12, min: 0, sec: 0 }, 8))
}
pub fn is_us_trading_day(d: Date) -> bool { d.weekday() < 5 && !is_us_holiday(d) }
pub fn is_cn_trading_day(d: Date) -> bool { d.weekday() < 5 && !is_cn_holiday(d) }
pub fn us_close_mins(d: Date) -> u32 { if is_us_early_close(d) { 780 } else { 960 } }
pub fn last_us_trading_day(mut d: Date) -> Date {
    while !is_us_trading_day(d) { d = d.add(-1); } d
}
pub fn last_cn_trading_day(mut d: Date) -> Date {
    while !is_cn_trading_day(d) { d = d.add(-1); } d
}
pub fn us_quote_ref_day(now_et: DateTime) -> Date {
    if now_et.mins() >= 570 { last_us_trading_day(now_et.date) }
    else { last_us_trading_day(now_et.date.add(-1)) }
}
pub fn cn_quote_ref_day(now_cn: DateTime) -> Date {
    if now_cn.mins() >= 570 { last_cn_trading_day(now_cn.date) }
    else { last_cn_trading_day(now_cn.date.add(-1)) }
}
pub fn jp_kr_quote_ref_day(now_cn: DateTime) -> Date {
    let today = now_cn.date;
    if today.weekday() >= 5 { return today; }
    if now_cn.mins() >= 480 { return today; }
    let mut d = today.add(-1);
    while d.weekday() >= 5 { d = d.add(-1); }
    d
}
/// us_session: pre/trading/post/closed in ET.
pub fn us_session(now_et: DateTime) -> &'static str {
    if is_us_holiday(now_et.date) || now_et.date.weekday() >= 5 { return "closed"; }
    let mins = now_et.mins();
    if (240..570).contains(&mins) { return "pre"; }
    let close = us_close_mins(now_et.date);
    if mins >= 570 && mins < close { return "trading"; }
    if mins >= close && mins < 1200 { return "post"; }
    "closed"
}

/// Python round(x, digits): round-half-even on the exact binary value.
pub fn py_round(x: f64, digits: usize) -> f64 {
    if !x.is_finite() { return x; }
    format!("{:.*}", digits, x).parse::<f64>().unwrap_or(x)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn dates_and_dst() {
        // 2026-12-24 is Thursday
        assert_eq!(Date { y: 2026, m: 12, d: 24 }.weekday(), 3);
        assert_eq!(civil_from_days(days_from_civil(2026, 2, 28)).iso(), "2026-02-28");
        // DST 2026: Mar 8 spring, Nov 1 fall
        let mar8_0800utc = epoch_at(DateTime { date: Date{y:2026,m:3,d:8}, hour:8,min:0,sec:0 }, 0);
        assert_eq!(et_offset(mar8_0800utc), -4);
        let nov1_0800utc = epoch_at(DateTime { date: Date{y:2026,m:11,d:1}, hour:8,min:0,sec:0 }, 0);
        assert_eq!(et_offset(nov1_0800utc), -5);
        // CN noon = 04:00 UTC
        let noon = epoch_at(DateTime { date: Date{y:2026,m:12,d:24}, hour:12,min:0,sec:0 }, 8);
        assert_eq!(cn(noon).hour, 12);
        assert_eq!(et(noon).hour, 23); // previous day 23:00 EST
        assert_eq!(et(noon).date.iso(), "2026-12-23");
        assert_eq!(epoch_et(et(noon)), noon);
    }
    #[test]
    fn hk_half_days() {
        for (y, m, d) in [(2026,2,16),(2026,12,24),(2026,12,31),
                          (2027,2,5),(2027,12,24),(2027,12,31)] {
            assert!(is_hk_half_day(Date { y, m, d }), "{y}-{m}-{d}");
        }
        // 2026-09-25: CN holiday, full HK session -- not a half day
        assert!(!is_hk_half_day(Date { y: 2026, m: 9, d: 25 }));
        assert!(!is_hk_half_day(Date { y: 2026, m: 12, d: 23 }));
        let noon = hk_half_close_epoch(DateTime {
            date: Date { y: 2026, m: 12, d: 24 }, hour: 14, min: 0, sec: 0 })
            .unwrap();
        assert_eq!(cn(noon).hour, 12);
        assert_eq!(cn(noon).date.iso(), "2026-12-24");
        assert!(hk_half_close_epoch(DateTime {
            date: Date { y: 2026, m: 12, d: 23 }, hour: 14, min: 0, sec: 0 })
            .is_none());
    }
    #[test]
    fn bankers_round() {
        assert_eq!(py_round(2.5, 0), 2.0);
        assert_eq!(py_round(3.5, 0), 4.0);
        assert_eq!(py_round(0.125, 2), 0.12);
        assert_eq!(py_round(0.375, 2), 0.38);
        assert_eq!(py_round(-0.001, 2), 0.0);
    }
}
