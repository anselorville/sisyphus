use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use serde::Serialize;

use crate::config::{Capability, RoutingPolicy};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorKind {
    Auth,
    Quota,
    RateLimit,
    Unreachable,
    Transient,
}

pub fn classify_error_kind(error: &str) -> ErrorKind {
    let low = error.to_lowercase();
    if [
        "401",
        "unauthorized",
        "invalid api key",
        "invalid_key",
        "403",
        "forbidden",
    ]
    .iter()
    .any(|tok| low.contains(tok))
    {
        return ErrorKind::Auth;
    }
    if [
        "1113",
        "2056",
        "余额不足",
        "资源包",
        "insufficient",
        "quota",
        "credit",
        "billing",
    ]
    .iter()
    .any(|tok| low.contains(tok))
    {
        return ErrorKind::Quota;
    }
    if [
        "429",
        "rate limit",
        "rate_limit",
        "too many requests",
    ]
    .iter()
    .any(|tok| low.contains(tok))
    {
        return ErrorKind::RateLimit;
    }
    if [
        "connection refused",
        "error sending request",
        "dns error",
        "host unreachable",
        "network is unreachable",
    ]
    .iter()
    .any(|tok| low.contains(tok))
    {
        return ErrorKind::Unreachable;
    }
    ErrorKind::Transient
}

#[derive(Debug, Clone, Copy)]
pub struct FitnessPrior {
    pub mandarin_fit: f64,
    pub efficiency_prior: f64,
    pub target_latency_ms: f64,
}

pub fn baseline_fitness(cap: Capability, provider: &str, profile: &str) -> FitnessPrior {
    let is_mandarin_scene = profile == "zh-en-mixed" || profile == "zh";
    match cap {
        Capability::Speech => match provider {
            "minimax" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 96.0 } else { 88.0 },
                efficiency_prior: 95.0,
                target_latency_ms: 500.0,
            },
            "mimo" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 92.0 } else { 85.0 },
                efficiency_prior: 84.0,
                target_latency_ms: 1200.0,
            },
            "VoxCPM2-CUDA" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 90.0 } else { 80.0 },
                efficiency_prior: 84.0,
                target_latency_ms: 1200.0,
            },
            "cartesia" => FitnessPrior {
                mandarin_fit: 72.0,
                efficiency_prior: 42.0,
                target_latency_ms: 2000.0,
            },
            "openrouter" => FitnessPrior {
                mandarin_fit: 65.0,
                efficiency_prior: 30.0,
                target_latency_ms: 2500.0,
            },
            _ => FitnessPrior {
                mandarin_fit: 60.0,
                efficiency_prior: 50.0,
                target_latency_ms: 1500.0,
            },
        },
        Capability::Transcription => match provider {
            "zhipu" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 96.0 } else { 82.0 },
                efficiency_prior: 92.0,
                target_latency_ms: 900.0,
            },
            "mimo" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 95.0 } else { 88.0 },
                efficiency_prior: 90.0,
                target_latency_ms: 900.0,
            },
            "minimax" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 96.0 } else { 86.0 },
                efficiency_prior: 92.0,
                target_latency_ms: 900.0,
            },
            "openrouter" => FitnessPrior {
                mandarin_fit: 76.0,
                efficiency_prior: 62.0,
                target_latency_ms: 1500.0,
            },
            "deepgram" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 68.0 } else { 92.0 },
                efficiency_prior: 65.0,
                target_latency_ms: 1500.0,
            },
            "assemblyai" => FitnessPrior {
                mandarin_fit: if is_mandarin_scene { 42.0 } else { 92.0 },
                efficiency_prior: 35.0,
                target_latency_ms: 1500.0,
            },
            _ => FitnessPrior {
                mandarin_fit: 60.0,
                efficiency_prior: 50.0,
                target_latency_ms: 1500.0,
            },
        },
    }
}

#[derive(Debug, Default, Clone)]
pub struct HealthRecord {
    pub calls: u64,
    pub successes: u64,
    pub failures: u64,
    pub consecutive_failures: u32,
    pub cooldown_until: Option<Instant>,
    pub ewma_ttfb_ms: Option<f64>,
    pub ewma_total_ms: Option<f64>,
    pub last_error: Option<String>,
    pub last_error_kind: Option<ErrorKind>,
}

#[derive(Debug, Clone, Serialize)]
pub struct RankedCandidate {
    pub provider: String,
    pub available: bool,
    pub cooldown_remaining_s: f64,
    pub calls: u64,
    pub successes: u64,
    pub failures: u64,
    pub consecutive_failures: u32,
    pub ewma_ttfb_ms: Option<f64>,
    pub ewma_total_ms: Option<f64>,
    pub mandarin_fit: f64,
    pub efficiency_score: f64,
    pub priority_score: f64,
    pub composite_score: f64,
    pub mandarin_demoted: bool,
    pub last_error: Option<String>,
    pub last_error_kind: Option<ErrorKind>,
}

#[derive(Debug, Clone)]
pub struct ProviderPoolHealth {
    records: Arc<Mutex<HashMap<String, HealthRecord>>>,
    base_cooldown_s: f64,
    max_cooldown_s: f64,
    quota_cooldown_s: f64,
}

impl Default for ProviderPoolHealth {
    fn default() -> Self {
        Self {
            records: Arc::new(Mutex::new(HashMap::new())),
            base_cooldown_s: 15.0,
            max_cooldown_s: 180.0,
            quota_cooldown_s: 1800.0,
        }
    }
}

impl ProviderPoolHealth {
    pub fn record_success(&self, provider: &str, ttfb_ms: f64, total_ms: f64) {
        let mut guard = self.records.lock().expect("pool lock poisoned");
        let rec = guard.entry(provider.to_string()).or_default();
        rec.calls += 1;
        rec.successes += 1;
        rec.consecutive_failures = 0;
        rec.cooldown_until = None;
        rec.last_error = None;
        rec.last_error_kind = None;
        if ttfb_ms >= 0.0 {
            rec.ewma_ttfb_ms = Some(match rec.ewma_ttfb_ms {
                Some(prev) => prev * 0.7 + ttfb_ms * 0.3,
                None => ttfb_ms,
            });
        }
        if total_ms >= 0.0 {
            rec.ewma_total_ms = Some(match rec.ewma_total_ms {
                Some(prev) => prev * 0.7 + total_ms * 0.3,
                None => total_ms,
            });
        }
    }

    pub fn record_failure(&self, provider: &str, error: &str) {
        let now = Instant::now();
        let kind = classify_error_kind(error);
        let mut guard = self.records.lock().expect("pool lock poisoned");
        let rec = guard.entry(provider.to_string()).or_default();
        rec.calls += 1;
        rec.failures += 1;
        rec.consecutive_failures = rec.consecutive_failures.saturating_add(1);
        rec.last_error = Some(error.to_string());
        rec.last_error_kind = Some(kind);

        let backoff_s = match kind {
            ErrorKind::Auth | ErrorKind::Quota => self.quota_cooldown_s,
            ErrorKind::Unreachable => {
                let mult = 2f64.powi((rec.consecutive_failures.saturating_sub(1)).min(4) as i32);
                (120.0 * mult).min(600.0)
            }
            ErrorKind::RateLimit => {
                let mult = 2f64.powi((rec.consecutive_failures.saturating_sub(1)).min(10) as i32);
                (30.0 * mult).min(self.max_cooldown_s)
            }
            ErrorKind::Transient => {
                let mult = 2f64.powi((rec.consecutive_failures.saturating_sub(1)).min(10) as i32);
                (self.base_cooldown_s * mult).min(self.max_cooldown_s)
            }
        };
        rec.cooldown_until = Some(now + Duration::from_secs_f64(backoff_s));
    }

    pub fn reset(&self) {
        let mut guard = self.records.lock().expect("pool lock poisoned");
        guard.clear();
    }

    pub fn rank_candidates(
        &self,
        cap: Capability,
        priority_list: &[String],
        policy: &RoutingPolicy,
        profile_override: Option<&str>,
    ) -> Vec<RankedCandidate> {
        let now = Instant::now();
        let guard = self.records.lock().expect("pool lock poisoned");
        let profile = profile_override.unwrap_or(&policy.profile);
        let weights = policy.effective_weights(Some(profile));
        let is_mandarin_scene = profile == "zh-en-mixed" || profile == "zh";
        let strict = policy.strategy == "strict_priority";
        let total = priority_list.len().max(1) as f64;

        let mut rows: Vec<(usize, RankedCandidate)> = priority_list
            .iter()
            .enumerate()
            .map(|(idx, pid)| {
                let rec = guard.get(pid);
                let cooldown_remaining_s = rec
                    .and_then(|r| r.cooldown_until)
                    .map(|until| {
                        if until > now {
                            (until - now).as_secs_f64()
                        } else {
                            0.0
                        }
                    })
                    .unwrap_or(0.0);
                let available = cooldown_remaining_s <= 0.0;

                let mut prior = baseline_fitness(cap, pid, profile);
                if let Some(pref) = policy.provider_preferences.get(pid) {
                    if let Some(m) = pref.mandarin_fit {
                        prior.mandarin_fit = m;
                    }
                    if let Some(e) = pref.efficiency_prior {
                        prior.efficiency_prior = e;
                    }
                }

                let calls = rec.map(|r| r.calls).unwrap_or(0);
                let ewma_ttfb = rec.and_then(|r| r.ewma_ttfb_ms);
                let ewma_total = rec.and_then(|r| r.ewma_total_ms);
                let primary_latency = match cap {
                    Capability::Speech => ewma_ttfb.or(ewma_total),
                    Capability::Transcription => ewma_total.or(ewma_ttfb),
                };

                let efficiency_score = match primary_latency {
                    Some(ms) if calls > 0 => {
                        let live_eff = (100.0 * (-ms / prior.target_latency_ms).exp()).clamp(0.0, 100.0);
                        let alpha = (calls as f64 / 5.0).min(1.0);
                        (1.0 - alpha) * prior.efficiency_prior + alpha * live_eff
                    }
                    _ => prior.efficiency_prior,
                };

                let priority_score = (100.0 - (idx as f64) * (100.0 / total)).max(0.0);
                let failure_penalty = rec
                    .map(|r| (r.consecutive_failures as f64) * 8.0)
                    .unwrap_or(0.0);
                let composite_score = if strict {
                    priority_score
                } else {
                    (weights.mandarin_fit * prior.mandarin_fit
                        + weights.efficiency * efficiency_score
                        + weights.priority * priority_score
                        - failure_penalty)
                        .clamp(0.0, 100.0)
                };

                let mandarin_demoted = !strict && is_mandarin_scene && prior.mandarin_fit < 50.0;

                (
                    idx,
                    RankedCandidate {
                        provider: pid.clone(),
                        available,
                        cooldown_remaining_s: (cooldown_remaining_s * 100.0).round() / 100.0,
                        calls,
                        successes: rec.map(|r| r.successes).unwrap_or(0),
                        failures: rec.map(|r| r.failures).unwrap_or(0),
                        consecutive_failures: rec.map(|r| r.consecutive_failures).unwrap_or(0),
                        ewma_ttfb_ms: ewma_ttfb.map(|v| (v * 10.0).round() / 10.0),
                        ewma_total_ms: ewma_total.map(|v| (v * 10.0).round() / 10.0),
                        mandarin_fit: prior.mandarin_fit,
                        efficiency_score: (efficiency_score * 10.0).round() / 10.0,
                        priority_score: (priority_score * 10.0).round() / 10.0,
                        composite_score: (composite_score * 10.0).round() / 10.0,
                        mandarin_demoted,
                        last_error: rec.and_then(|r| r.last_error.clone()),
                        last_error_kind: rec.and_then(|r| r.last_error_kind),
                    },
                )
            })
            .collect();

        if strict {
            // Healthy first in original priority order, then cooled-down.
            rows.sort_by(|(idx_a, a), (idx_b, b)| {
                b.available
                    .cmp(&a.available)
                    .then_with(|| idx_a.cmp(idx_b))
            });
        } else {
            // Healthy first -> non-demoted Mandarin first -> higher composite score -> original order.
            rows.sort_by(|(idx_a, a), (idx_b, b)| {
                b.available
                    .cmp(&a.available)
                    .then_with(|| a.mandarin_demoted.cmp(&b.mandarin_demoted))
                    .then_with(|| {
                        b.composite_score
                            .partial_cmp(&a.composite_score)
                            .unwrap_or(std::cmp::Ordering::Equal)
                    })
                    .then_with(|| idx_a.cmp(idx_b))
            });
        }

        rows.into_iter().map(|(_, c)| c).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mandarin_and_efficiency_ranking_demotes_assemblyai_for_zh_en_mixed() {
        let health = ProviderPoolHealth::default();
        let policy = RoutingPolicy::default();
        let list = vec![
            "assemblyai".to_string(),
            "zhipu".to_string(),
            "minimax".to_string(),
            "mimo".to_string(),
        ];
        let ranked = health.rank_candidates(Capability::Transcription, &list, &policy, None);
        assert_ne!(ranked[0].provider, "assemblyai");
        assert_eq!(ranked.last().unwrap().provider, "assemblyai");
        assert!(ranked.last().unwrap().mandarin_demoted);
    }

    #[test]
    fn ewma_efficiency_reorders_healthy_speech_providers() {
        let health = ProviderPoolHealth::default();
        let policy = RoutingPolicy::default();
        let list = vec!["mimo".to_string(), "minimax".to_string()];

        // Initially mimo has priority bonus, minimax has higher prior
        for _ in 0..6 {
            health.record_success("minimax", 180.0, 380.0);
            health.record_success("mimo", 1100.0, 1700.0);
        }
        let ranked = health.rank_candidates(Capability::Speech, &list, &policy, None);
        assert_eq!(ranked[0].provider, "minimax");
        assert!(ranked[0].efficiency_score > ranked[1].efficiency_score);
    }

    #[test]
    fn quota_errors_cool_down_for_long_window() {
        let health = ProviderPoolHealth::default();
        health.record_failure("zhipu", "429: 余额不足或无可用资源包");
        let ranked = health.rank_candidates(
            Capability::Transcription,
            &["zhipu".to_string(), "minimax".to_string()],
            &RoutingPolicy::default(),
            None,
        );
        assert_eq!(ranked[0].provider, "minimax");
        assert!(!ranked[1].available);
        assert!(ranked[1].cooldown_remaining_s > 1700.0);
        assert_eq!(ranked[1].last_error_kind, Some(ErrorKind::Quota));
    }

    #[test]
    fn unreachable_lan_errors_cool_down_for_at_least_two_minutes() {
        let health = ProviderPoolHealth::default();
        health.record_failure(
            "VoxCPM2-CUDA",
            "VoxCPM2-CUDA request failed: error sending request for url (http://192.168.2.128:8765/v1/tts/stream)",
        );
        let ranked = health.rank_candidates(
            Capability::Speech,
            &["VoxCPM2-CUDA".to_string(), "minimax".to_string()],
            &RoutingPolicy::default(),
            None,
        );
        assert_eq!(ranked[0].provider, "minimax");
        assert!(!ranked[1].available);
        assert!(ranked[1].cooldown_remaining_s >= 115.0);
        assert_eq!(ranked[1].last_error_kind, Some(ErrorKind::Unreachable));
    }

    #[test]
    fn classify_error_kind_covers_all_variants() {
        assert_eq!(classify_error_kind("HTTP 401 unauthorized"), ErrorKind::Auth);
        assert_eq!(classify_error_kind("HTTP 403 forbidden"), ErrorKind::Auth);
        assert_eq!(classify_error_kind("error 1113 insufficient credit"), ErrorKind::Quota);
        assert_eq!(classify_error_kind("429 too many requests"), ErrorKind::RateLimit);
        assert_eq!(classify_error_kind("connection refused on 127.0.0.1"), ErrorKind::Unreachable);
        assert_eq!(classify_error_kind("upstream gateway timeout"), ErrorKind::Transient);
    }

    #[test]
    fn record_success_clears_failure_cooldown_and_reset_clears_state() {
        let health = ProviderPoolHealth::default();
        health.record_failure("mimo", "429 rate limit");
        let after_fail = health.rank_candidates(
            Capability::Speech,
            &["mimo".to_string(), "minimax".to_string()],
            &RoutingPolicy::default(),
            None,
        );
        assert!(!after_fail[1].available);
        assert_eq!(after_fail[1].provider, "mimo");

        health.record_success("mimo", 150.0, 320.0);
        let after_ok = health.rank_candidates(
            Capability::Speech,
            &["mimo".to_string(), "minimax".to_string()],
            &RoutingPolicy::default(),
            None,
        );
        assert!(after_ok.iter().all(|c| c.available));

        health.record_failure("minimax", "HTTP 401 unauthorized");
        health.reset();
        let after_reset = health.rank_candidates(
            Capability::Speech,
            &["mimo".to_string(), "minimax".to_string()],
            &RoutingPolicy::default(),
            None,
        );
        assert!(after_reset.iter().all(|c| c.available && c.calls == 0));
    }

    #[test]
    fn provider_preferences_override_prior_and_reorders_candidates() {
        let health = ProviderPoolHealth::default();
        let mut policy = RoutingPolicy::default();
        policy.provider_preferences.insert(
            "mimo".to_string(),
            crate::config::ProviderPreferenceOverride {
                mandarin_fit: Some(99.0),
                efficiency_prior: Some(99.0),
                enabled: Some(true),
            },
        );
        let ranked = health.rank_candidates(
            Capability::Speech,
            &["cartesia".to_string(), "mimo".to_string()],
            &policy,
            None,
        );
        assert_eq!(ranked.len(), 2);
        assert_eq!(ranked[0].provider, "mimo");
        assert_eq!(ranked[0].mandarin_fit, 99.0);
        assert_eq!(ranked[0].efficiency_score, 99.0);

        let mut strict_policy = policy.clone();
        strict_policy.strategy = "strict_priority".to_string();
        let strict_ranked = health.rank_candidates(
            Capability::Speech,
            &["cartesia".to_string(), "mimo".to_string()],
            &strict_policy,
            None,
        );
        assert_eq!(strict_ranked[0].provider, "cartesia");
    }
}
