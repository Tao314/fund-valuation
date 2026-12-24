//! GBK decoding matching Python bytes.decode("gbk", errors=...).
//! Table: gbk_table.rs (text form of gbk_table.bin), generated offline from the Python standard
//! codec (lead 0x81..=0xFE x trail 0x40..=0x7E,0x80..=0xFE, u16 LE
//! codepoint, 0 = unmapped). No encoding crate in the dependency set;
//! 48KiB table keeps Sina/THS Chinese names exact instead of lossy.
include!("gbk_table.rs");
const TRAILS: usize = 190; // 0x40..=0x7E (63) + 0x80..=0xFE (127)
fn trail_idx(b: u8) -> Option<usize> {
    match b {
        0x40..=0x7E => Some((b - 0x40) as usize),
        0x80..=0xFE => Some(63 + (b - 0x80) as usize),
        _ => None,
    }
}
fn decode(bytes: &[u8], replace: bool) -> String {
    let mut out = String::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if b < 0x80 {
            out.push(b as char);
            i += 1;
            continue;
        }
        let mapped = if (0x81..=0xFE).contains(&b) && i + 1 < bytes.len() {
            trail_idx(bytes[i + 1]).and_then(|t| {
                let idx = ((b - 0x81) as usize * TRAILS + t) * 2;
                let cp = u16::from_le_bytes([TABLE[idx], TABLE[idx + 1]]);
                if cp == 0 { None } else { char::from_u32(cp as u32) }
            })
        } else { None };
        match mapped {
            Some(c) => { out.push(c); i += 2; }
            None => {
                if replace { out.push(char::REPLACEMENT_CHARACTER); }
                i += 1;
            }
        }
    }
    out
}
/// Python decode("gbk", errors="replace") — Sina quote bodies.
pub fn decode_gbk_replace(bytes: &[u8]) -> String { decode(bytes, true) }
/// Python decode("gbk", errors="ignore") — THS F10 concept pages.
pub fn decode_gbk_ignore(bytes: &[u8]) -> String { decode(bytes, false) }

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn gbk_names_and_errors() {
        // 贵州茅台 / 腾讯控股 in GBK (Python codec vectors)
        assert_eq!(decode_gbk_replace(
            b"\xb9\xf3\xd6\xdd\xc3\xa9\xcc\xa8"), "贵州茅台");
        assert_eq!(decode_gbk_replace(
            b"\xcc\xda\xd1\xb6\xbf\xd8\xb9\xc9"), "腾讯控股");
        assert_eq!(decode_gbk_replace(b"A\xb9\xf3B"), "A贵B");
        assert_eq!(decode_gbk_replace(b"\x81 A"),
                   "\u{fffd} A");
        assert_eq!(decode_gbk_replace(b"\x80A"), "\u{fffd}A");
        assert_eq!(decode_gbk_replace(b"\x81"), "\u{fffd}");
        assert_eq!(decode_gbk_ignore(b"\x81 A"), " A");
        assert_eq!(decode_gbk_ignore(b"clid=\"123\""), "clid=\"123\"");
    }
}
