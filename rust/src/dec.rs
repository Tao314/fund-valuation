//! Exact decimal for holdings money/shares (Python Decimal semantics for
//! the operations holdings use): coeff * 10^-exp, i128 coeff.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Dec { pub coeff: i128, pub exp: i32 }

impl Dec {
    pub fn zero() -> Self { Dec { coeff: 0, exp: 0 } }
    pub fn is_zero(&self) -> bool { self.coeff == 0 }
    pub fn is_positive(&self) -> bool { self.coeff > 0 }
    fn norm(mut self) -> Self {
        if self.coeff == 0 { return Dec::zero(); }
        while self.exp > 0 && self.coeff % 10 == 0 { self.coeff /= 10; self.exp -= 1; }
        self
    }
    /// Python Decimal(str) subset: sign, digits, '.', exponent, underscores
    /// between digits. Rejects inf/nan/empty (caller maps to 400 格式错误).
    pub fn parse(raw: &str) -> Option<Dec> {
        let s = raw.trim();
        if s.is_empty() { return None; }
        let (sign, rest) = match s.strip_prefix('-') {
            Some(r) => (-1i128, r),
            None => (1i128, s.strip_prefix('+').unwrap_or(s)),
        };
        let (mant, exp_part) = match rest.find(['e', 'E']) {
            Some(i) => (&rest[..i], rest[i + 1..].parse::<i32>().ok()?),
            None => (rest, 0),
        };
        if exp_part.abs() > 60 { return None; }
        let mut digits = String::new();
        let mut frac = 0i32;
        let mut seen_dot = false;
        let mut seen_digit = false;
        let chars: Vec<char> = mant.chars().collect();
        for (i, c) in chars.iter().enumerate() {
            match c {
                '0'..='9' => { digits.push(*c); seen_digit = true; if seen_dot { frac += 1; } }
                '.' if !seen_dot => seen_dot = true,
                '_' if seen_digit && chars.get(i + 1).map(|n| n.is_ascii_digit()).unwrap_or(false) => {}
                _ => return None,
            }
        }
        if !seen_digit { return None; }
        let digits = digits.trim_start_matches('0');
        if digits.len() > 34 { return None; }
        let coeff: i128 = if digits.is_empty() { 0 } else { digits.parse().ok()? };
        Some(Dec { coeff: sign * coeff, exp: frac - exp_part }.norm())
    }
    pub fn from_f64(v: f64) -> Option<Dec> {
        if !v.is_finite() { return None; }
        // Python Decimal(str(dwjz)): shortest repr round-trip.
        Dec::parse(&format!("{v}"))
    }
    fn aligned(&self, exp: i32) -> Option<i128> {
        let d = exp - self.exp;
        if d < 0 { return None; }
        self.coeff.checked_mul(10i128.checked_pow(d as u32)?)
    }
    pub fn add(&self, o: &Dec) -> Option<Dec> {
        let exp = self.exp.max(o.exp);
        Some(Dec { coeff: self.aligned(exp)?.checked_add(o.aligned(exp)?)?, exp }.norm())
    }
    pub fn sub(&self, o: &Dec) -> Option<Dec> {
        self.add(&Dec { coeff: o.coeff.checked_neg()?, exp: o.exp })
    }
    pub fn mul(&self, o: &Dec) -> Option<Dec> {
        Some(Dec { coeff: self.coeff.checked_mul(o.coeff)?, exp: self.exp + o.exp }.norm())
    }
    pub fn to_f64(&self) -> f64 {
        self.coeff as f64 * 10f64.powi(-self.exp)
    }
    /// _dec_str: plain, no trailing zeros/exponent.
    pub fn dec_str(&self) -> String {
        let d = self.norm();
        if d.coeff == 0 { return "0".into(); }
        let neg = d.coeff < 0;
        let digits = d.coeff.unsigned_abs().to_string();
        let body = if d.exp <= 0 {
            format!("{}{}", digits, "0".repeat((-d.exp) as usize))
        } else if (digits.len() as i32) > d.exp {
            let cut = digits.len() - d.exp as usize;
            format!("{}.{}", &digits[..cut], &digits[cut..])
        } else {
            format!("0.{}{}", "0".repeat((d.exp as usize) - digits.len()), digits)
        };
        if neg { format!("-{body}") } else { body }
    }
    /// str(Decimal) for total_shares: Python keeps exponent form for
    /// sums like Decimal('100.0000')+... -> '100.0000'? Sum of 4dp shares
    /// keeps scale. Our norm drops it; holdings shares are stored via
    /// _dec_str (already stripped), so str(sum) scale = max input scale.
    /// Caller tracks scale separately when needed; default dec_str.
    pub fn str_scaled(&self, scale: i32) -> String {
        if scale <= 0 { return self.dec_str(); }
        let scaled = match self.aligned(scale) { Some(v) => v, None => return self.dec_str() };
        let neg = scaled < 0;
        let digits = format!("{:0>width$}", scaled.unsigned_abs().to_string(),
                             width = scale as usize + 1);
        let cut = digits.len() - scale as usize;
        let body = format!("{}.{}", &digits[..cut], &digits[cut..]);
        if neg { format!("-{body}") } else { body }
    }
    /// (amount/nav) quantized 4dp ROUND_HALF_UP; both positive here.
    pub fn div_quantize4(&self, nav: &Dec) -> Option<Dec> {
        if nav.coeff <= 0 || self.coeff < 0 { return None; }
        // value*10^4 = coeff*10^(nav.exp - exp + 4) / nav.coeff
        let shift = nav.exp - self.exp + 4;
        let (num, den) = if shift >= 0 {
            (self.coeff.checked_mul(10i128.checked_pow(shift as u32)?)?, nav.coeff)
        } else {
            (self.coeff, nav.coeff.checked_mul(10i128.checked_pow((-shift) as u32)?)?)
        };
        let q = num / den;
        let r = num % den;
        let q = if 2 * r >= den { q + 1 } else { q };
        Some(Dec { coeff: q, exp: 4 }.norm())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parse_and_str() {
        assert_eq!(Dec::parse(" 100.50 ").unwrap().dec_str(), "100.5");
        assert_eq!(Dec::parse("1e3").unwrap().dec_str(), "1000");
        assert_eq!(Dec::parse(".5").unwrap().dec_str(), "0.5");
        assert_eq!(Dec::parse("-0.0010").unwrap().dec_str(), "-0.001");
        assert!(Dec::parse("inf").is_none());
        assert!(Dec::parse("abc").is_none());
        assert!(Dec::parse("").is_none());
        assert_eq!(Dec::parse("1_000.00").unwrap().dec_str(), "1000");
    }
    #[test]
    fn arith() {
        let a = Dec::parse("10000").unwrap();
        let p = Dec::parse("-123.45").unwrap();
        assert_eq!(a.sub(&p).unwrap().dec_str(), "10123.45");
        let nav = Dec::parse("1.2345").unwrap();
        // 10000/1.2345 = 8100.4455... -> 8100.4455 (4dp half-up)
        assert_eq!(a.div_quantize4(&nav).unwrap().dec_str(), "8100.4455");
        // exact half: 1/8=0.125 -> 0.1250 -> strip 0.125; 0.00005 case:
        let tiny = Dec::parse("0.00005").unwrap();
        assert_eq!(tiny.div_quantize4(&Dec::parse("1").unwrap()).unwrap().dec_str(), "0.0001");
        assert_eq!(Dec::parse("2.5").unwrap().mul(&nav).unwrap().dec_str(), "3.08625");
    }
}
