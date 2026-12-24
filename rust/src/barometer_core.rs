
//! Barometer scoring primitives ported in block 4 (pure functions,
//! Python golden vectors in tests): common.clamp/round1,
//! scoring.signal_from_rate, fairness_model.score_personas,
//! history_engine.normalized_weighted_average/coverage_details/
//! confidence_from_coverage.
//!
//! Full pipeline now integrated via baro_fetch/baro_scoring/
//! baro_fairness/baro_pipeline + barometer::run_once (shadow-
//! gated); these primitives are re-exported by baro_pipeline.
use crate::timeutil::py_round;
use serde_json::{json, Value};

pub fn clamp(v: f64, lo: f64, hi: f64) -> f64 {
    lo.max(hi.min(v))
}
pub fn clamp100(v: f64) -> f64 { clamp(v, 0.0, 100.0) }
/// common.round1: round(clamp(value), 1), Python bankers rounding.
pub fn round1(v: f64) -> f64 { py_round(clamp100(v), 1) }

/// scoring.signal_from_rate; None for unknown kind (Python raises).
pub fn signal_from_rate(rate: f64, kind: &str) -> Option<f64> {
    Some(match kind {
        "fomo" => round1(50.0 + 30.0 * ((rate - 0.06) / 0.07).tanh()),
        "newcomer" =>
            round1(50.0 + 28.0 * ((rate - 0.02) / 0.035).tanh()),
        "intensity" =>
            round1(50.0 + 25.0 * ((rate - 0.18) / 0.16).tanh()),
        _ => return None,
    })
}
/// fairness_model.score_personas (signals default 50).
pub fn score_personas(optimism: f64, fomo: f64, newcomer: f64,
                      intensity: f64, attention: f64, breadth: f64)
    -> Value {
    let baoma = optimism * 0.25 + fomo * 0.25 + newcomer * 0.15
        + intensity * 0.15 + attention * 0.15 + breadth * 0.05;
    let novice = optimism * 0.15 + fomo * 0.20 + newcomer * 0.30
        + intensity * 0.15 + attention * 0.15 + breadth * 0.05;
    let retail = optimism * 0.30 + fomo * 0.20 + newcomer * 0.05
        + intensity * 0.15 + attention * 0.20 + breadth * 0.10;
    let (b, n, r) = (
        py_round(clamp100(baoma), 0) as i64,
        py_round(clamp100(novice), 0) as i64,
        py_round(clamp100(retail), 0) as i64);
    json!({"baoma": b, "novice": n, "retail": r,
           "composite": py_round((b + n + r) as f64 / 3.0, 0) as i64})
}
/// history_engine.normalized_weighted_average: renormalise over
/// observed only; no observation -> None (never inject default 50).
pub fn normalized_weighted_average(items: &[(f64, Option<f64>)])
    -> Option<f64> {
    let usable: Vec<(f64, f64)> = items.iter()
        .filter_map(|(w, v)| v.map(|v| (w.max(0.0), v))).collect();
    let total: f64 = usable.iter().map(|(w, _)| w).sum();
    if total <= 0.0 { return None; }
    Some(usable.iter().map(|(w, v)| w * v).sum::<f64>() / total)
}
#[derive(Clone, Copy, Default)]
pub struct CoverageInput {
    pub platform_count: i64, pub expected_platform_count: i64,
    pub source_count: i64, pub expected_source_count: i64,
    pub sector_count: i64, pub expected_sector_count: i64,
    pub sample_posts: i64, pub fresh_source_count: Option<i64>,
    pub archive_completeness: Option<f64>,
}
/// history_engine.coverage_details (same keys/rounding).
pub fn coverage_details(inp: &CoverageInput) -> Value {
    let pe = inp.expected_platform_count.max(1);
    let se = inp.expected_source_count.max(1);
    let xe = inp.expected_sector_count.max(1);
    let pr = (inp.platform_count.max(0) as f64 / pe as f64).min(1.0);
    let sr = (inp.source_count.max(0) as f64 / se as f64).min(1.0);
    let xr = (inp.sector_count.max(0) as f64 / xe as f64).min(1.0);
    let target = (se * 8).max(24);
    let sample_ratio = (inp.sample_posts.max(0) as f64
        / target as f64).sqrt().min(1.0);
    let archive = inp.archive_completeness
        .map(|a| clamp(a, 0.0, 1.0));
    let mut weighted = 0.28 * pr + 0.34 * sr + 0.24 * xr
        + 0.14 * sample_ratio;
    if let Some(a) = archive {
        weighted = 0.75 * weighted + 0.25 * a;
    }
    let mut out = json!({
        "score": py_round(clamp100(weighted * 100.0), 1),
        "platformCount": inp.platform_count.max(0),
        "expectedPlatformCount": pe,
        "platformRatio": py_round(pr * 100.0, 1),
        "sourceCount": inp.source_count.max(0),
        "expectedSourceCount": se,
        "sourceRatio": py_round(sr * 100.0, 1),
        "sectorCount": inp.sector_count.max(0),
        "expectedSectorCount": xe,
        "sectorRatio": py_round(xr * 100.0, 1),
        "samplePosts": inp.sample_posts.max(0),
        "sampleTarget": target,
        "sampleRatio": py_round(sample_ratio * 100.0, 1),
    });
    if let Some(fresh) = inp.fresh_source_count {
        let fresh = fresh.max(0).min(inp.source_count.max(0));
        out["freshSourceCount"] = json!(fresh);
        out["freshSourceRatio"] =
            json!(py_round(fresh as f64 / se as f64 * 100.0, 1));
    }
    if let Some(a) = archive {
        out["archiveCompleteness"] = json!(py_round(a * 100.0, 1));
    }
    out
}
/// history_engine.confidence_from_coverage.
pub fn confidence_from_coverage(details: &Value,
                                record_type: &str) -> i64 {
    let coverage = round1(details["score"].as_f64().unwrap_or(0.0));
    let expected = details["expectedSourceCount"].as_i64()
        .unwrap_or(1).max(1);
    if record_type == "measured" {
        let value = if details.get("freshSourceCount").is_some() {
            let fresh_ratio = (details["freshSourceCount"]
                .as_i64().unwrap_or(0).max(0) as f64
                / expected as f64).min(1.0);
            coverage * 0.72 + fresh_ratio * 100.0 * 0.28
        } else { coverage };
        return py_round(clamp100(value), 0) as i64;
    }
    let archive_ratio = details["archiveCompleteness"]
        .as_f64().unwrap_or(0.0) / 100.0;
    let value = coverage * (0.62 + 0.23 * archive_ratio);
    py_round(clamp100(value).min(85.0), 0) as i64
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn python_golden_vectors() {
        assert_eq!(signal_from_rate(0.06, "fomo"), Some(50.0));
        assert_eq!(signal_from_rate(0.13, "fomo"), Some(72.8));
        assert_eq!(signal_from_rate(0.02, "newcomer"), Some(50.0));
        assert_eq!(signal_from_rate(0.18, "intensity"), Some(50.0));
        assert_eq!(signal_from_rate(0.0, "fomo"), Some(29.2));
        assert_eq!(signal_from_rate(0.1, "bogus"), None);
        assert_eq!(score_personas(60.0, 70.0, 40.0, 55.0, 65.0, 50.0),
            json!({"baoma": 59, "novice": 56, "retail": 60,
                   "composite": 58}));
        assert_eq!(score_personas(50.0, 50.0, 50.0, 50.0, 50.0, 50.0),
            json!({"baoma": 50, "novice": 50, "retail": 50,
                   "composite": 50}));
        assert_eq!(normalized_weighted_average(
            &[(1.0, Some(10.0)), (3.0, Some(20.0)),
              (-1.0, Some(99.0)), (5.0, None)]), Some(17.5));
        assert_eq!(normalized_weighted_average(&[(0.0, Some(10.0))]),
                   None);
        let d = coverage_details(&CoverageInput {
            platform_count: 4, expected_platform_count: 4,
            source_count: 10, expected_source_count: 20,
            sector_count: 5, expected_sector_count: 10,
            sample_posts: 80, fresh_source_count: Some(10),
            archive_completeness: None });
        assert_eq!(d["score"], 66.9);
        assert_eq!(d["sampleRatio"], 70.7);
        assert_eq!(confidence_from_coverage(&d, "measured"), 62);
        let d2 = coverage_details(&CoverageInput {
            platform_count: 4, expected_platform_count: 4,
            source_count: 20, expected_source_count: 20,
            sector_count: 10, expected_sector_count: 10,
            sample_posts: 160, fresh_source_count: None,
            archive_completeness: Some(0.5) });
        assert_eq!(d2["score"], 87.5);
        assert_eq!(confidence_from_coverage(&d2, "estimated"), 64);
    }
}
