use std::{
    collections::HashMap,
    env,
    path::{Path, PathBuf},
    sync::Arc,
    time::SystemTime,
};

use serde::{Deserialize, Serialize};
use tokio::sync::RwLock;

pub const DEFAULT_MINIMAX_TTS_MODEL: &str = "speech-2.8-hd";
pub const DEFAULT_MINIMAX_TTS_VOICE: &str = "male-qn-badao-jingpin";
pub const DEFAULT_MINIMAX_ASR_MODEL: &str = "asr-1.0";
pub const DEFAULT_MIMO_TTS_MODEL: &str = "mimo-v2.5-tts";
pub const DEFAULT_MIMO_TTS_VOICE: &str = "mimo_default";
pub const DEFAULT_MIMO_ASR_MODEL: &str = "mimo-v2.5-asr";
pub const DEFAULT_ZHIPU_ASR_MODEL: &str = "glm-asr-2512";
pub const DEFAULT_CARTESIA_TTS_MODEL: &str = "sonic-3.5";
pub const DEFAULT_CARTESIA_TTS_VOICE: &str = "47c38ca4-5f35-497b-b1a3-415245fb35e1";
pub const DEFAULT_DEEPGRAM_ASR_MODEL: &str = "nova-3-general";

pub const DEFAULT_SPEECH_PRIORITY: &[&str] = &[
    "minimax",
    "mimo",
    "VoxCPM2-CUDA",
    "cartesia",
    "edge_tts",
    "openrouter",
];

pub const DEFAULT_TRANSCRIPTION_PRIORITY: &[&str] = &[
    "minimax",
    "mimo",
    "zhipu",
    "openrouter",
    "deepgram",
    "assemblyai",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Capability {
    Speech,
    Transcription,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RoutingWeights {
    #[serde(default = "default_w_mandarin")]
    pub mandarin_fit: f64,
    #[serde(default = "default_w_efficiency")]
    pub efficiency: f64,
    #[serde(default = "default_w_priority")]
    pub priority: f64,
}

fn default_w_mandarin() -> f64 {
    0.45
}
fn default_w_efficiency() -> f64 {
    0.40
}
fn default_w_priority() -> f64 {
    0.15
}

impl Default for RoutingWeights {
    fn default() -> Self {
        Self {
            mandarin_fit: default_w_mandarin(),
            efficiency: default_w_efficiency(),
            priority: default_w_priority(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProviderPreferenceOverride {
    pub mandarin_fit: Option<f64>,
    pub efficiency_prior: Option<f64>,
    pub enabled: Option<bool>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RoutingPolicy {
    #[serde(default = "default_profile")]
    pub profile: String,
    #[serde(default = "default_strategy")]
    pub strategy: String,
    #[serde(default = "default_hedge_tts_ms")]
    pub hedge_after_tts_ms: u64,
    #[serde(default = "default_hedge_asr_ms")]
    pub hedge_after_asr_ms: u64,
    #[serde(default = "default_attempt_timeout_tts_ms")]
    pub attempt_timeout_tts_ms: u64,
    #[serde(default = "default_attempt_timeout_asr_ms")]
    pub attempt_timeout_asr_ms: u64,
    #[serde(default = "default_warm_pool_size")]
    pub warm_pool_size: usize,
    #[serde(default)]
    pub weights: Option<RoutingWeights>,
    #[serde(default)]
    pub provider_preferences: HashMap<String, ProviderPreferenceOverride>,
}

fn default_profile() -> String {
    "zh-en-mixed".to_string()
}
fn default_strategy() -> String {
    "adaptive_mandarin_hedged".to_string()
}
fn default_hedge_tts_ms() -> u64 {
    500
}
fn default_hedge_asr_ms() -> u64 {
    1000
}
fn default_attempt_timeout_tts_ms() -> u64 {
    8000
}
fn default_attempt_timeout_asr_ms() -> u64 {
    10000
}
fn default_warm_pool_size() -> usize {
    2
}

impl Default for RoutingPolicy {
    fn default() -> Self {
        Self {
            profile: default_profile(),
            strategy: default_strategy(),
            hedge_after_tts_ms: default_hedge_tts_ms(),
            hedge_after_asr_ms: default_hedge_asr_ms(),
            attempt_timeout_tts_ms: default_attempt_timeout_tts_ms(),
            attempt_timeout_asr_ms: default_attempt_timeout_asr_ms(),
            warm_pool_size: default_warm_pool_size(),
            weights: None,
            provider_preferences: HashMap::new(),
        }
    }
}

impl RoutingPolicy {
    pub fn effective_weights(&self, profile_override: Option<&str>) -> RoutingWeights {
        if let Some(w) = &self.weights {
            return w.clone();
        }
        let profile = profile_override.unwrap_or(&self.profile);
        match profile {
            "en" => RoutingWeights {
                mandarin_fit: 0.10,
                efficiency: 0.70,
                priority: 0.20,
            },
            "balanced" => RoutingWeights {
                mandarin_fit: 0.25,
                efficiency: 0.55,
                priority: 0.20,
            },
            _ => RoutingWeights::default(),
        }
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct CapabilityJsonConfig {
    pub provider: Option<String>,
    pub model: Option<String>,
    pub priority: Option<Vec<String>>,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct CloudJsonConfig {
    #[serde(default)]
    pub speech: CapabilityJsonConfig,
    #[serde(default)]
    pub transcription: CapabilityJsonConfig,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct ModelProvidersFile {
    #[serde(default)]
    pub cloud: CloudJsonConfig,
    #[serde(default)]
    pub routing: RoutingPolicy,
}

#[derive(Debug, Clone)]
pub struct EnvCredentials {
    pub minimax_api_key: String,
    pub mimo_api_key: String,
    pub mimo_base_url: String,
    pub zhipu_api_key: String,
    pub cartesia_api_key: String,
    pub cartesia_language: String,
    pub deepgram_api_key: String,
    pub openrouter_api_key: String,
    pub openrouter_tts_models: Vec<String>,
    pub openrouter_asr_models: Vec<String>,
    pub voxcpm2_cuda_base_url: String,
    pub voxcpm2_cuda_seed: i64,
    pub voxcpm2_cuda_cfg_value: f64,
    pub voxcpm2_cuda_inference_timesteps: i64,
    pub voxcpm2_cuda_voice_design: String,
    pub tts_provider_priority: Vec<String>,
    pub asr_provider_priority: Vec<String>,
}

impl EnvCredentials {
    pub fn from_env() -> Self {
        let mimo_api_key = env_str("MIMO_API_KEY");
        let explicit_mimo_base = env_str("MIMO_BASE_URL");
        let mimo_base_url = if !explicit_mimo_base.is_empty() {
            explicit_mimo_base.trim_end_matches('/').to_string()
        } else if mimo_api_key.trim().starts_with("tp-") {
            "https://token-plan-cn.xiaomimimo.com/v1".to_string()
        } else {
            "https://api.xiaomimimo.com/v1".to_string()
        };

        let cartesia_lang = {
            let v = env_str("CARTESIA_LANGUAGE");
            if v.is_empty() { "zh".to_string() } else { v }
        };

        let voice_design = {
            let v = env_str("VOXCPM2_CUDA_VOICE_DESIGN");
            if v.is_empty() {
                "一位沉稳的男性，声音清晰自然，音色稳定".to_string()
            } else {
                v
            }
        };

        Self {
            minimax_api_key: env_str("MINIMAX_API_KEY"),
            mimo_api_key,
            mimo_base_url,
            zhipu_api_key: env_str("GLM_API_KEY"),
            cartesia_api_key: env_str("CARTESIA_API_KEY"),
            cartesia_language: cartesia_lang,
            deepgram_api_key: env_str("DEEPGRAM_API_KEY"),
            openrouter_api_key: env_str("OPENROUTER_API_KEY"),
            openrouter_tts_models: parse_csv_env("OPENROUTER_TTS_MODELS"),
            openrouter_asr_models: parse_csv_env("OPENROUTER_ASR_MODELS"),
            voxcpm2_cuda_base_url: env_str("VOXCPM2_CUDA_BASE_URL")
                .trim_end_matches('/')
                .to_string(),
            voxcpm2_cuda_seed: env_str("VOXCPM2_CUDA_SEED").parse().unwrap_or(42),
            voxcpm2_cuda_cfg_value: env_str("VOXCPM2_CUDA_CFG_VALUE").parse().unwrap_or(2.0),
            voxcpm2_cuda_inference_timesteps: env_str("VOXCPM2_CUDA_INFERENCE_TIMESTEPS")
                .parse()
                .unwrap_or(5),
            voxcpm2_cuda_voice_design: voice_design,
            tts_provider_priority: parse_csv_env("TTS_PROVIDER_PRIORITY"),
            asr_provider_priority: parse_csv_env("ASR_PROVIDER_PRIORITY"),
        }
    }

    pub fn is_provider_configured(&self, cap: Capability, provider: &str) -> bool {
        match cap {
            Capability::Speech => match provider {
                "minimax" => !self.minimax_api_key.is_empty(),
                "mimo" => !self.mimo_api_key.is_empty(),
                "cartesia" => !self.cartesia_api_key.is_empty(),
                "VoxCPM2-CUDA" => !self.voxcpm2_cuda_base_url.is_empty(),
                "openrouter" => {
                    !self.openrouter_api_key.is_empty() && !self.openrouter_tts_models.is_empty()
                }
                // edge_tts requires Python edge-tts websocket protocol / currently 403;
                // handled only when explicitly present in Python fallback.
                _ => false,
            },
            Capability::Transcription => match provider {
                "minimax" => !self.minimax_api_key.is_empty(),
                "mimo" => !self.mimo_api_key.is_empty(),
                "zhipu" => !self.zhipu_api_key.is_empty(),
                "openrouter" => {
                    !self.openrouter_api_key.is_empty() && !self.openrouter_asr_models.is_empty()
                }
                "deepgram" => !self.deepgram_api_key.is_empty(),
                // assemblyai is streaming-WS only; handled in Python fallback if needed.
                _ => false,
            },
        }
    }
}

#[derive(Debug, Clone)]
pub struct GatewayConfig {
    pub credentials: EnvCredentials,
    pub providers_path: PathBuf,
    pub providers_file: ModelProvidersFile,
    pub last_mtime: Option<SystemTime>,
}

impl GatewayConfig {
    pub fn load(providers_path: PathBuf) -> Self {
        let credentials = EnvCredentials::from_env();
        let (providers_file, last_mtime) = read_providers_file(&providers_path);
        Self {
            credentials,
            providers_path,
            providers_file,
            last_mtime,
        }
    }

    pub fn reload_if_changed(&mut self) -> bool {
        let mtime = std::fs::metadata(&self.providers_path)
            .and_then(|m| m.modified())
            .ok();
        if mtime != self.last_mtime {
            let (file, new_mtime) = read_providers_file(&self.providers_path);
            self.providers_file = file;
            self.last_mtime = new_mtime;
            return true;
        }
        false
    }

    pub fn force_reload(&mut self) {
        let (file, mtime) = read_providers_file(&self.providers_path);
        self.providers_file = file;
        self.last_mtime = mtime;
    }

    pub fn configured_pool(&self, cap: Capability) -> Vec<String> {
        let (cap_cfg, env_prio, default_prio) = match cap {
            Capability::Speech => (
                &self.providers_file.cloud.speech,
                &self.credentials.tts_provider_priority,
                DEFAULT_SPEECH_PRIORITY,
            ),
            Capability::Transcription => (
                &self.providers_file.cloud.transcription,
                &self.credentials.asr_provider_priority,
                DEFAULT_TRANSCRIPTION_PRIORITY,
            ),
        };

        let mut seen = Vec::<String>::new();
        let mut push_unique = |p: &str| {
            let p = p.trim();
            if p.is_empty() || seen.iter().any(|x| x == p) {
                return;
            }
            if !self.credentials.is_provider_configured(cap, p) {
                return;
            }
            if let Some(pref) = self.providers_file.routing.provider_preferences.get(p)
                && pref.enabled == Some(false)
            {
                return;
            }
            seen.push(p.to_string());
        };

        if let Some(primary) = &cap_cfg.provider {
            push_unique(primary);
        }
        if let Some(prio) = &cap_cfg.priority {
            for p in prio {
                push_unique(p);
            }
        }
        for p in env_prio {
            push_unique(p);
        }
        for p in default_prio {
            push_unique(p);
        }
        seen
    }

    pub fn resolved_model(&self, cap: Capability, provider: &str, request_model: Option<&str>) -> String {
        if let Some(m) = request_model.filter(|s| !s.trim().is_empty()) {
            return m.trim().to_string();
        }
        let cap_cfg = match cap {
            Capability::Speech => &self.providers_file.cloud.speech,
            Capability::Transcription => &self.providers_file.cloud.transcription,
        };
        if cap_cfg.provider.as_deref() == Some(provider)
            && let Some(m) = cap_cfg.model.as_deref().filter(|s| !s.trim().is_empty())
        {
            return m.trim().to_string();
        }
        match (cap, provider) {
            (Capability::Speech, "minimax") => DEFAULT_MINIMAX_TTS_MODEL.to_string(),
            (Capability::Speech, "mimo") => DEFAULT_MIMO_TTS_MODEL.to_string(),
            (Capability::Speech, "cartesia") => DEFAULT_CARTESIA_TTS_MODEL.to_string(),
            (Capability::Speech, "VoxCPM2-CUDA") => "streaming".to_string(),
            (Capability::Speech, "openrouter") => self
                .credentials
                .openrouter_tts_models
                .first()
                .cloned()
                .unwrap_or_else(|| "microsoft/mai-voice-2".to_string()),
            (Capability::Transcription, "minimax") => DEFAULT_MINIMAX_ASR_MODEL.to_string(),
            (Capability::Transcription, "mimo") => DEFAULT_MIMO_ASR_MODEL.to_string(),
            (Capability::Transcription, "zhipu") => DEFAULT_ZHIPU_ASR_MODEL.to_string(),
            (Capability::Transcription, "deepgram") => DEFAULT_DEEPGRAM_ASR_MODEL.to_string(),
            (Capability::Transcription, "openrouter") => self
                .credentials
                .openrouter_asr_models
                .first()
                .cloned()
                .unwrap_or_else(|| "qwen/qwen3-asr-flash-2026-02-10".to_string()),
            _ => String::new(),
        }
    }
}

pub type SharedConfig = Arc<RwLock<GatewayConfig>>;

pub fn default_providers_path() -> PathBuf {
    let explicit = env_str("MODEL_PROVIDERS_PATH");
    if !explicit.is_empty() {
        return PathBuf::from(explicit);
    }
    let cwd_candidate = Path::new("model_providers.json");
    if cwd_candidate.exists() {
        return cwd_candidate.to_path_buf();
    }
    Path::new("../model_providers.json").to_path_buf()
}

fn read_providers_file(path: &Path) -> (ModelProvidersFile, Option<SystemTime>) {
    let mtime = std::fs::metadata(path).and_then(|m| m.modified()).ok();
    let content = match std::fs::read_to_string(path) {
        Ok(c) => c,
        Err(_) => return (ModelProvidersFile::default(), mtime),
    };
    let parsed = serde_json::from_str::<ModelProvidersFile>(&content).unwrap_or_default();
    (parsed, mtime)
}

fn env_str(name: &str) -> String {
    env::var(name).unwrap_or_default().trim().to_string()
}

fn parse_csv_env(name: &str) -> Vec<String> {
    env::var(name)
        .unwrap_or_default()
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .collect()
}
