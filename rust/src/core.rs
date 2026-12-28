//! Pure valuation math ported from app.py (TrueNAV 1.3 / beta / bond proxy).
//! No I/O, no implicit clock: callers inject quotes, theme changes, now.
//! Golden vectors in tests mirror tests/test_truenav.py semantics.

/// _residual_pct: undisclosed stock weight.
pub fn residual_pct(stock_position: Option<f64>, coverage: f64) -> f64 {
    match stock_position {
        None => 0.0,
        Some(sp) => (sp - coverage).max(0.0),
    }
}

/// _theme_norm_change: weight-normalised theme change over available themes.
/// `themes`: (weight, Option<change>) top-3; gate on raw weight sum >= 5.
pub fn theme_norm_change(themes: &[(f64, Option<f64>)]) -> Option<f64> {
    let raw_sum: f64 = themes.iter().map(|(w, _)| w).sum();
    if raw_sum < 5.0 {
        return None;
    }
    let (mut num, mut den) = (0.0, 0.0);
    for (w, chg) in themes {
        if let Some(c) = chg {
            num += w * c;
            den += w;
        }
    }
    if den == 0.0 { None } else { Some(num / den) }
}

/// _live_est_pct: disclosed weighted change + residual fill.
/// holdings: (weight_pct, Option<change_pct>) in original order.
/// theme_change: from theme_norm_change; None = TrueNAV 1.2 fallback.
pub fn live_est_pct(
    holdings: &[(f64, Option<f64>)],
    stock_position: Option<f64>,
    theme_change: Option<f64>,
) -> Option<f64> {
    let coverage: f64 = holdings.iter().map(|(w, _)| w).sum();
    let (mut disclosed, mut quoted_w) = (0.0, 0.0);
    for (w, chg) in holdings {
        if let Some(c) = chg {
            disclosed += w * c;
            quoted_w += w;
        }
    }
    if quoted_w == 0.0 {
        return None;
    }
    let est_disclosed = disclosed / 100.0;
    let avg_disclosed = disclosed / quoted_w;
    let residual = residual_pct(stock_position, coverage);
    if residual > 0.0 {
        let avg_residual = match theme_change {
            Some(t) => 0.5 * avg_disclosed + 0.5 * t,
            None => avg_disclosed,
        };
        Some(est_disclosed + residual * avg_residual / 100.0)
    } else {
        Some(est_disclosed)
    }
}

/// _apply_beta: alpha + beta * raw; missing alpha/beta = identity.
pub fn apply_beta(raw: f64, alpha: Option<f64>, beta: Option<f64>) -> f64 {
    match (alpha, beta) {
        (Some(a), Some(b)) => a + b * raw,
        _ => raw,
    }
}

/// _ols_beta: beta clamped [0.5,1.5], alpha clamped [-0.5,0.5] pp.
pub fn ols_beta(xs: &[f64], ys: &[f64]) -> (f64, f64) {
    let n = xs.len() as f64;
    let mx = xs.iter().sum::<f64>() / n;
    let my = ys.iter().sum::<f64>() / n;
    let den: f64 = xs.iter().map(|x| (x - mx).powi(2)).sum();
    let beta = if den == 0.0 {
        1.0
    } else {
        let num: f64 = xs.iter().zip(ys).map(|(x, y)| (x - mx) * (y - my)).sum();
        (num / den).clamp(0.5, 1.5)
    };
    let alpha = (my - beta * mx).clamp(-0.5, 0.5);
    (alpha, beta)
}

/// _clamp_bond_proxy_change: convertible proxy 511380 limit 6pp, else 1pp.
pub fn clamp_bond_proxy_change(proxy_code: &str, change: f64) -> f64 {
    let limit = if proxy_code == "511380" { 6.0 } else { 1.0 };
    change.clamp(-limit, limit)
}

/// _a_share_session_progress: m = CN minutes since midnight (fractional).
pub fn a_share_session_progress(m: f64) -> f64 {
    if m <= 570.0 {
        0.0
    } else if m < 690.0 {
        (m - 570.0) / 240.0
    } else if m < 780.0 {
        0.5
    } else if m < 900.0 {
        0.5 + (m - 780.0) / 240.0
    } else {
        1.0
    }
}

/// _ols_bond_beta: beta clamped [0,3], alpha clamped [-0.05,0.05] pp.
pub fn ols_bond_beta(xs: &[f64], ys: &[f64]) -> (f64, f64) {
    let n = xs.len() as f64;
    let mx = xs.iter().sum::<f64>() / n;
    let my = ys.iter().sum::<f64>() / n;
    let den: f64 = xs.iter().map(|x| (x - mx).powi(2)).sum();
    let beta = if den == 0.0 {
        1.0
    } else {
        let num: f64 = xs.iter().zip(ys).map(|(x, y)| (x - mx) * (y - my)).sum();
        (num / den).clamp(0.0, 3.0)
    };
    let alpha = (my - beta * mx).clamp(-0.05, 0.05);
    (alpha, beta)
}

/// _apply_bond_beta: alpha*progress + beta*clamped_raw; no row = raw.
pub fn apply_bond_beta(
    proxy_code: &str,
    proxy_change: f64,
    alpha: Option<f64>,
    beta: Option<f64>,
    progress: f64,
) -> f64 {
    let raw = clamp_bond_proxy_change(proxy_code, proxy_change);
    match (alpha, beta) {
        (Some(a), Some(b)) => a * progress + b * raw,
        _ => raw,
    }
}

/// _bond_beta_matches: stored proxy must match current (511200<->511030 chain).
pub fn bond_beta_matches(stored: Option<&str>, current: &str) -> bool {
    match stored {
        None | Some("") => true,
        Some(s) if s == current => true,
        Some(s) => {
            (s == "511200" && current == "511030")
                || (s == "511030" && current == "511200")
        }
    }
}

/// _merge_own_points: base authoritative; append own points strictly after
/// base tail; drop base future tail beyond now+120s. cutoff_ts (HK
/// half-day 12:00 close for an HK-dominant fund) drops base and own
/// points strictly after it, so pre-fix afternoon points never paint.
pub fn merge_own_points(
    base: &[(i64, f64)],
    own: &[(i64, f64)],
    now_ts: Option<i64>,
    cutoff_ts: Option<i64>,
) -> Vec<(i64, f64)> {
    let keep = |ts: i64| {
        now_ts.map(|now| ts <= now + 120).unwrap_or(true)
            && cutoff_ts.map(|cut| ts <= cut).unwrap_or(true)
    };
    let base: Vec<(i64, f64)> = base.iter().cloned()
        .filter(|(ts, _)| keep(*ts)).collect();
    let own: Vec<(i64, f64)> = own.iter().cloned()
        .filter(|(ts, _)| keep(*ts)).collect();
    if own.is_empty() {
        return base;
    }
    if base.is_empty() {
        return own;
    }
    let tail = base[base.len() - 1].0;
    let mut out = base;
    out.extend(own.into_iter().filter(|(ts, _)| *ts > tail));
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    fn approx(a: f64, b: f64) { assert!((a - b).abs() < 1e-9, "{a} vs {b}"); }

    #[test]
    fn truenav_half_blend() {
        // coverage 60, stock_position 90 -> residual 30
        // disclosed = (40*1 + 20*2)/100 = 0.8; avg_disclosed = 80/60
        // theme 0.5 -> avg_residual = 0.5*1.333+0.25; est = 0.8+30*avg/100
        let h = [(40.0, Some(1.0)), (20.0, Some(2.0))];
        let est = live_est_pct(&h, Some(90.0), Some(0.5)).unwrap();
        approx(est, 0.8 + 30.0 * (0.5 * (80.0 / 60.0) + 0.25) / 100.0);
        // no theme -> 1.2 fallback
        let est2 = live_est_pct(&h, Some(90.0), None).unwrap();
        approx(est2, 0.8 + 30.0 * (80.0 / 60.0) / 100.0);
        // no stock_position -> residual 0
        approx(live_est_pct(&h, None, Some(0.5)).unwrap(), 0.8);
        // unquoted holding counts in coverage, not renormalised
        let h2 = [(40.0, Some(1.0)), (20.0, None)];
        approx(live_est_pct(&h2, Some(60.0), None).unwrap(), 0.4);
        assert!(live_est_pct(&[(40.0, None)], Some(90.0), None).is_none());
    }

    #[test]
    fn theme_gate() {
        assert!(theme_norm_change(&[(4.9, Some(1.0))]).is_none());
        // raw sum >=5 but one missing: renormalise over available
        approx(theme_norm_change(&[(4.0, Some(1.0)), (4.0, None)]).unwrap(), 1.0);
        approx(theme_norm_change(&[(6.0, Some(1.0)), (2.0, Some(3.0))]).unwrap(), 1.5);
    }

    #[test]
    fn beta_and_bond() {
        approx(apply_beta(2.0, Some(0.1), Some(1.2)), 2.5);
        approx(apply_beta(2.0, None, Some(1.2)), 2.0);
        let (a, b) = ols_beta(&[1.0, 2.0, 3.0], &[1.0, 2.0, 3.0]);
        approx(a, 0.0); approx(b, 1.0);
        // 004103-style: ultralong proxy 511090 +0.256, beta ~1.8 (leverage)
        approx(apply_bond_beta("511090", 0.256, Some(0.0), Some(1.8), 1.0), 0.4608);
        approx(clamp_bond_proxy_change("511260", 2.5), 1.0);
        approx(clamp_bond_proxy_change("511380", 2.5), 2.5);
        approx(a_share_session_progress(690.0), 0.5);
        approx(a_share_session_progress(780.0), 0.5);
        approx(a_share_session_progress(900.0), 1.0);
        assert!(bond_beta_matches(Some("511200"), "511030"));
        assert!(!bond_beta_matches(Some("511260"), "511090"));
    }

    #[test]
    fn merge_points() {
        let base = [(100, 1.0), (200, 2.0), (10_000, 9.9)];
        let own = [(200, 2.1), (300, 3.0)];
        // future base tail dropped (now=250), equal-ts own dropped
        assert_eq!(merge_own_points(&base, &own, Some(250), None),
                   vec![(100, 1.0), (200, 2.0), (300, 3.0)]);
        assert_eq!(merge_own_points(&[], &own, None, None), own.to_vec());
        // HK half-day cutoff: points strictly after it dropped from
        // both base and own; the cutoff point itself is kept.
        assert_eq!(merge_own_points(&base, &own, None, Some(200)),
                   vec![(100, 1.0), (200, 2.0)]);
    }
}
