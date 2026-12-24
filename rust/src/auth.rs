//! Auth primitives compatible with Python app.py:
//! password = PBKDF2-HMAC-SHA256(password, salt=16B hex, 200_000),
//! stored "salt_hex$dk_hex"; email code hash = sha256("email:purpose:code").
//! SHA-256 implemented locally (no new crates); vectors in tests.
use std::io::Read;
use std::time::{SystemTime, UNIX_EPOCH};

const K: [u32; 64] = [
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];

pub fn sha256(data: &[u8]) -> [u8; 32] {
    let mut h: [u32; 8] = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,
                            0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    let bitlen = (data.len() as u64) * 8;
    let mut msg = data.to_vec();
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
            let ch = (e & f) ^ (!e & g);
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

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}
pub fn unhex(s: &str) -> Option<Vec<u8>> {
    if s.len() % 2 != 0 { return None; }
    (0..s.len()).step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i+2], 16).ok()).collect()
}
fn hmac_sha256(key: &[u8], data: &[u8]) -> [u8; 32] {
    let mut k = if key.len() > 64 { sha256(key).to_vec() } else { key.to_vec() };
    k.resize(64, 0);
    let ipad: Vec<u8> = k.iter().map(|b| b ^ 0x36).collect();
    let opad: Vec<u8> = k.iter().map(|b| b ^ 0x5c).collect();
    let mut inner = ipad; inner.extend_from_slice(data);
    let ih = sha256(&inner);
    let mut outer = opad; outer.extend_from_slice(&ih);
    sha256(&outer)
}
pub fn pbkdf2_sha256(password: &[u8], salt: &[u8], iters: u32) -> [u8; 32] {
    let mut block = salt.to_vec();
    block.extend_from_slice(&1u32.to_be_bytes());
    let mut u = hmac_sha256(password, &block);
    let mut out = u;
    for _ in 1..iters {
        u = hmac_sha256(password, &u);
        for i in 0..32 { out[i] ^= u[i]; }
    }
    out
}

pub fn random_bytes(n: usize) -> Vec<u8> {
    let mut buf = vec![0u8; n];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut buf))
        .expect("urandom");
    buf
}
pub fn hash_password(password: &str) -> String {
    let salt = random_bytes(16);
    let dk = pbkdf2_sha256(password.as_bytes(), &salt, 200_000);
    format!("{}${}", hex(&salt), hex(&dk))
}
pub fn check_password(password: &str, stored: &str) -> bool {
    let Some((salt_hex, dk_hex)) = stored.split_once('$') else { return false };
    let Some(salt) = unhex(salt_hex) else { return false };
    let dk = pbkdf2_sha256(password.as_bytes(), &salt, 200_000);
    // constant-time compare of hex strings (hmac.compare_digest mirror)
    let calc = hex(&dk);
    if calc.len() != dk_hex.len() { return false; }
    calc.bytes().zip(dk_hex.bytes()).fold(0u8, |acc, (a, b)| acc | (a ^ b)) == 0
}
/// secrets.token_urlsafe(32): 32 random bytes, base64url, no padding.
pub fn session_token() -> String {
    const T: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let b = random_bytes(32);
    let mut out = String::new();
    for chunk in b.chunks(3) {
        let n = chunk.len();
        let v = chunk.iter().fold(0u32, |a, x| (a << 8) | *x as u32) << (8 * (3 - n));
        for i in 0..(n + 1) {
            out.push(T[((v >> (18 - 6 * i)) & 63) as usize] as char);
        }
    }
    out
}
pub fn email_code() -> String {
    loop {
        let b = random_bytes(4);
        let v = u32::from_be_bytes([b[0], b[1], b[2], b[3]]);
        if v < 4_294_000_000 { return format!("{:06}", v % 1_000_000); }
    }
}
pub fn code_hash(email: &str, purpose: &str, code: &str) -> String {
    hex(&sha256(format!("{email}:{purpose}:{code}").as_bytes()))
}

// ---------- time (Python datetime isoformat mirrors) ----------
pub fn now_epoch_f64() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64()).unwrap_or(0.0)
}
/// epoch -> "YYYY-MM-DDTHH:MM:SS[.ffffff]+00:00" (isoformat: micros only
/// when nonzero, trailing zeros kept to 6 digits).
pub fn iso_of_epoch(ts: f64) -> String {
    let secs = ts.floor() as i64;
    let micros = ((ts - secs as f64) * 1e6).round() as i64;
    let (secs, micros) = if micros >= 1_000_000 { (secs + 1, micros - 1_000_000) } else { (secs, micros) };
    let dt = crate::timeutil::at_offset(secs, 0);
    if micros > 0 {
        format!("{}T{:02}:{:02}:{:02}.{:06}+00:00",
                dt.date.iso(), dt.hour, dt.min, dt.sec, micros)
    } else {
        format!("{}T{:02}:{:02}:{:02}+00:00", dt.date.iso(), dt.hour, dt.min, dt.sec)
    }
}
pub fn now_iso() -> String { iso_of_epoch(now_epoch_f64()) }
/// _iso(ts): None when falsy.
pub fn iso_opt(ts: Option<f64>) -> Option<String> {
    match ts { Some(t) if t != 0.0 => Some(iso_of_epoch(t)), _ => None }
}
/// Parse ISO8601 to epoch f64; naive treated as UTC (_parse_iso mirror).
pub fn parse_iso(s: &str) -> Option<f64> {
    let b = s.as_bytes();
    if b.len() < 19 { return None; }
    let num = |a: usize, n: usize| -> Option<i64> { s.get(a..a + n)?.parse().ok() };
    if b[4] != b'-' || b[7] != b'-' || (b[10] != b'T' && b[10] != b' ') { return None; }
    let date = crate::timeutil::Date { y: num(0, 4)?, m: num(5, 2)? as u32, d: num(8, 2)? as u32 };
    let mut epoch = date.days() * 86400 + num(11, 2)? * 3600 + num(14, 2)? * 60 + num(17, 2)?;
    let rest = &s[19..];
    let mut frac = 0f64;
    let mut tail = rest;
    if let Some(r) = rest.strip_prefix('.') {
        let digits: String = r.chars().take_while(|c| c.is_ascii_digit()).collect();
        if digits.is_empty() { return None; }
        frac = format!("0.{digits}").parse().ok()?;
        tail = &r[digits.len()..];
    }
    if tail.is_empty() || tail == "Z" {
        // naive = UTC
    } else if tail.len() >= 6 && (tail.starts_with('+') || tail.starts_with('-')) {
        let oh: i64 = tail[1..3].parse().ok()?;
        let om: i64 = tail[4..6].parse().ok()?;
        let delta = oh * 3600 + om * 60;
        epoch += if tail.starts_with('+') { -delta } else { delta };
    } else { return None; }
    Some(epoch as f64 + frac)
}
pub fn latest_iso<'a>(vals: &[Option<&'a str>]) -> Option<&'a str> {
    let mut best: Option<(&str, f64)> = None;
    for v in vals.iter().flatten() {
        if let Some(t) = parse_iso(v) {
            if best.map(|(_, bt)| t > bt).unwrap_or(true) { best = Some((v, t)); }
        }
    }
    best.map(|(v, _)| v)
}

// ---------- client IP ----------
pub fn valid_ip(value: &str) -> String {
    let v = value.trim();
    match v.parse::<std::net::IpAddr>() {
        Ok(ip) => ip.to_string(),
        Err(_) => String::new(),
    }
}
/// CF-Connecting-IP -> X-Real-IP -> peer; invalid header values skipped;
/// X-Forwarded-For never trusted. Peer fallback keeps raw peer string
/// when it is not a valid IP (Python mirror).
pub fn client_ip_from_headers(cf: Option<&str>, real: Option<&str>, peer: &str) -> String {
    for v in [cf, real].into_iter().flatten() {
        let ip = valid_ip(v);
        if !ip.is_empty() { return ip; }
    }
    let ip = valid_ip(peer);
    if !ip.is_empty() { ip } else { peer.trim().to_string() }
}
pub fn is_public_ip(ip: &str) -> bool {
    let Ok(addr) = ip.parse::<std::net::IpAddr>() else { return false };
    match addr {
        std::net::IpAddr::V4(a) => {
            let o = a.octets();
            !(a.is_private() || a.is_loopback() || a.is_link_local()
              || a.is_multicast() || a.is_unspecified() || a.is_broadcast()
              || o[0] == 0 || o[0] >= 240
              || (o[0] == 100 && (64..128).contains(&o[1]))       // CGNAT
              || (o[0] == 192 && o[1] == 0 && o[2] == 2)          // TEST-NET-1
              || (o[0] == 198 && o[1] == 51 && o[2] == 100)       // TEST-NET-2
              || (o[0] == 203 && o[1] == 0 && o[2] == 113)        // TEST-NET-3
              || (o[0] == 198 && (18..20).contains(&o[1]))        // benchmarking
              || (o[0] == 192 && o[1] == 0 && o[2] == 0))         // 192.0.0.0/24
        }
        std::net::IpAddr::V6(a) => {
            let s = a.segments();
            !(a.is_loopback() || a.is_unspecified() || a.is_multicast()
              || (s[0] & 0xfe00) == 0xfc00                        // unique local
              || (s[0] & 0xffc0) == 0xfe80                        // link local
              || (s[0] == 0x2001 && s[1] == 0x0db8))              // documentation
        }
    }
}

// ---------- heartbeat / online credit (pure decision) ----------
pub const HEARTBEAT_MIN_INTERVAL: f64 = 60.0;
pub const ONLINE_CREDIT_CAP: f64 = 600.0;
pub const ONLINE_WINDOW: f64 = 300.0;
/// Returns Some(credit_seconds) when a write should happen, None when
/// throttled. prev_active = users.last_active_at epoch (None = first).
pub fn heartbeat_credit(now: f64, last_seen: Option<f64>, ip_changed: bool,
                        prev_active: Option<f64>) -> Option<i64> {
    if let Some(last) = last_seen {
        if !ip_changed && now - last < HEARTBEAT_MIN_INTERVAL { return None; }
    }
    let credit = match prev_active {
        Some(prev) if now > prev => ((now - prev).min(ONLINE_CREDIT_CAP)) as i64,
        _ => 0,
    };
    Some(credit)
}

// ---------- SMTP (env only; secret via curl config stdin, never argv/log) ----------
fn b64(data: &[u8]) -> String {
    const T: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::new();
    for chunk in data.chunks(3) {
        let n = chunk.len();
        let v = chunk.iter().fold(0u32, |a, x| (a << 8) | *x as u32) << (8 * (3 - n));
        for i in 0..4 {
            out.push(if i <= n { T[((v >> (18 - 6 * i)) & 63) as usize] as char } else { '=' });
        }
    }
    out
}
fn curl_quote(s: &str) -> String {
    s.replace('\\', "\\\\").replace('"', "\\\"")
}
/// Mirror of _send_code_mail. SMTP_HOST empty = log mode (Python parity:
/// code to server log, only when real SMTP is not configured).
pub fn send_code_mail(email: &str, purpose: &str, code: &str) -> Result<(), String> {
    let host = std::env::var("SMTP_HOST").unwrap_or_default().trim().to_string();
    if host.is_empty() {
        eprintln!("[email-code] to={email} purpose={purpose} code={code}");
        return Ok(());
    }
    let port: u32 = std::env::var("SMTP_PORT").ok()
        .and_then(|v| v.trim().parse().ok()).unwrap_or(465);
    let user = std::env::var("SMTP_USER").unwrap_or_default().trim().to_string();
    let pass = std::env::var("SMTP_PASS").unwrap_or_default();
    let from = std::env::var("SMTP_FROM").unwrap_or_default().trim().to_string();
    let from = if from.is_empty() { user.clone() } else { from };
    let ssl_env = std::env::var("SMTP_SSL").unwrap_or_default().trim().to_string();
    let use_ssl = if ssl_env.is_empty() { port == 465 } else { ssl_env == "1" };
    let subject = format!("=?utf-8?b?{}?=", b64("【基金自算估值】验证码".as_bytes()));
    let body = format!(
        "Subject: {subject}\r\nFrom: {from}\r\nTo: {email}\r\n\
         MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n\
         您的验证码是：{code}\r\n\r\n验证码 10 分钟内有效，请勿泄露给他人。\r\n\
         如非本人操作，请忽略本邮件。\r\n");
    let tmp = std::env::temp_dir().join(format!(
        "fund-mail-{}.eml", hex(&random_bytes(8))));
    std::fs::write(&tmp, body).map_err(|e| e.to_string())?;
    let scheme = if use_ssl { "smtps" } else { "smtp" };
    let mut cfg = format!(
        "url = \"{scheme}://{}:{port}\"\nmail-from = \"{}\"\nmail-rcpt = \"{}\"\n\
         upload-file = \"{}\"\nmax-time = 15\nsilent\nshow-error\n",
        curl_quote(&host), curl_quote(&from), curl_quote(email),
        curl_quote(&tmp.to_string_lossy()));
    if !use_ssl { cfg.push_str("ssl-reqd\n"); }  // Python starttls()
    if !user.is_empty() {
        cfg.push_str(&format!("user = \"{}:{}\"\n", curl_quote(&user), curl_quote(&pass)));
    }
    let result = (|| -> Result<(), String> {
        use std::io::Write;
        let mut child = std::process::Command::new("curl")
            .args(["-K", "-"])
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn().map_err(|e| e.to_string())?;
        child.stdin.take().unwrap().write_all(cfg.as_bytes())
            .map_err(|e| e.to_string())?;
        let status = child.wait().map_err(|e| e.to_string())?;
        if status.success() { Ok(()) } else { Err("smtp send failed".into()) }
    })();
    let _ = std::fs::remove_file(&tmp);
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sha256_vectors() {
        assert_eq!(hex(&sha256(b"abc")),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        assert_eq!(hex(&sha256(b"")),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    }
    #[test]
    fn pbkdf2_python_compat() {
        // Generated with Python hashlib.pbkdf2_hmac (app.py parameters).
        let stored = "00112233445566778899aabbccddeeff$\
            3a4e0e74328014a7d47b8685b740d658f2db759d6c526f75c208014900a40ef6";
        assert!(check_password("secret123", stored));
        assert!(!check_password("secret124", stored));
        assert!(!check_password("secret123", "garbage"));
        let h = hash_password("hunter22");
        assert!(check_password("hunter22", &h));
        assert_eq!(h.split('$').next().unwrap().len(), 32);
    }
    #[test]
    fn code_hash_vector() {
        assert_eq!(code_hash("a@b.com", "register", "123456"),
            "be23e2358936fe7c706f0ed98a1e12cc320612059eb69533fd3125ce2290a39a");
    }
    #[test]
    fn client_ip_order() {
        assert_eq!(client_ip_from_headers(Some("1.2.3.4"), Some("5.6.7.8"), "9.9.9.9"), "1.2.3.4");
        assert_eq!(client_ip_from_headers(Some("bad"), Some("5.6.7.8"), "9.9.9.9"), "5.6.7.8");
        assert_eq!(client_ip_from_headers(Some(""), None, "9.9.9.9"), "9.9.9.9");
        assert_eq!(client_ip_from_headers(None, None, "127.0.0.1"), "127.0.0.1");
        assert_eq!(client_ip_from_headers(Some("::1"), None, "9.9.9.9"), "::1");
    }
    #[test]
    fn heartbeat_rules() {
        // throttled within 60s, IP change writes immediately
        assert_eq!(heartbeat_credit(1000.0, Some(970.0), false, Some(970.0)), None);
        assert_eq!(heartbeat_credit(1000.0, Some(970.0), true, Some(970.0)), Some(30));
        // first heartbeat ever credits 0
        assert_eq!(heartbeat_credit(1000.0, None, false, None), Some(0));
        // gap capped at 600
        assert_eq!(heartbeat_credit(100000.0, Some(0.0), false, Some(0.0)), Some(600));
        // exact 60s not throttled; delta int truncation
        assert_eq!(heartbeat_credit(1060.9, Some(1000.0), false, Some(1000.0)), Some(60));
    }
    #[test]
    fn iso_roundtrip() {
        assert_eq!(iso_of_epoch(0.0), "1970-01-01T00:00:00+00:00");
        assert_eq!(parse_iso("1970-01-01T00:00:00+00:00"), Some(0.0));
        assert_eq!(parse_iso("2026-12-24T12:00:00+08:00"),
                   parse_iso("2026-12-24T04:00:00+00:00"));
        assert_eq!(parse_iso("2026-12-24T04:00:00"), // naive = UTC
                   parse_iso("2026-12-24T04:00:00+00:00"));
        let t = parse_iso("2026-12-24T04:00:00.123456+00:00").unwrap();
        assert_eq!(iso_of_epoch(t), "2026-12-24T04:00:00.123456+00:00");
        assert_eq!(session_token().len(), 43);
    }
    #[test]
    fn public_ip() {
        assert!(is_public_ip("8.8.8.8"));
        assert!(!is_public_ip("192.168.1.1"));
        assert!(!is_public_ip("100.64.1.1"));
        assert!(!is_public_ip("127.0.0.1"));
        assert!(!is_public_ip("bad"));
    }
}
