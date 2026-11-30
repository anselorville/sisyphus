use std::sync::Arc;

use axum::{
    Json, Router,
    body::Body,
    extract::State,
    http::{HeaderMap, HeaderValue, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use base64::{Engine as _, engine::general_purpose::STANDARD as B64};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio_stream::wrappers::ReceiverStream;

use crate::{
    config::{Capability, DEFAULT_MINIMAX_TTS_MODEL, DEFAULT_MINIMAX_TTS_VOICE, SharedConfig},
    hedge::{execute_asr_hedged, execute_tts_hedged},
    pool::ProviderPoolHealth,
    providers::{
        minimax_ws::{MiniMaxSlotKey, MiniMaxWsPool},
        tts::TtsAttemptRequest,
    },
};

#[derive(Clone)]
pub struct AppState {
    pub config: SharedConfig,
    pub http: reqwest::Client,
    pub minimax_pool: MiniMaxWsPool,
    pub speech_health: ProviderPoolHealth,
    pub asr_health: ProviderPoolHealth,
}

pub fn build_router(state: AppState) -> Router {
    Router::new()
        .route("/health", get(health_handler))
        .route("/v1/tts/stream", post(tts_stream_handler))
        .route("/v1/asr/transcribe", post(asr_transcribe_handler))
        .route("/v1/pool/status", get(pool_status_handler))
        .route("/v1/pool/reload", post(pool_reload_handler))
        .route("/v1/pool/reset", post(pool_reset_handler))
        .with_state(Arc::new(state))
}

async fn health_handler(State(state): State<Arc<AppState>>) -> Json<Value> {
    let warm_slots = state.minimax_pool.warm_slot_count().await;
    let cfg = state.config.read().await;
    Json(json!({
        "status": "ok",
        "service": "sisyphus-model-gateway",
        "profile": cfg.providers_file.routing.profile,
        "strategy": cfg.providers_file.routing.strategy,
        "warm_minimax_slots": warm_slots,
    }))
}

#[derive(Debug, Deserialize)]
pub struct TtsStreamPayload {
    pub text: String,
    pub profile: Option<String>,
    pub provider: Option<String>,
    pub model: Option<String>,
    pub voice: Option<String>,
    pub speed: Option<f64>,
    pub instructions: Option<String>,
    pub sample_rate: Option<u32>,
}

async fn tts_stream_handler(
    State(state): State<Arc<AppState>>,
    Json(payload): Json<TtsStreamPayload>,
) -> Response {
    if payload.text.trim().is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "text must not be empty" })),
        )
            .into_response();
    }

    let cfg = {
        let mut guard = state.config.write().await;
        guard.reload_if_changed();
        guard.clone()
    };
    let policy = &cfg.providers_file.routing;
    let profile = payload
        .profile
        .clone()
        .unwrap_or_else(|| policy.profile.clone());

    let candidates: Vec<(String, String)> = if let Some(explicit) = payload.provider.as_deref().filter(|s| !s.is_empty()) {
        if !cfg.credentials.is_provider_configured(Capability::Speech, explicit) {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "error": format!("Speech provider '{explicit}' is not configured") })),
            )
                .into_response();
        }
        let m = cfg.resolved_model(Capability::Speech, explicit, payload.model.as_deref());
        vec![(explicit.to_string(), m)]
    } else {
        let pool = cfg.configured_pool(Capability::Speech);
        let ranked = state.speech_health.rank_candidates(
            Capability::Speech,
            &pool,
            policy,
            Some(&profile),
        );
        ranked
            .into_iter()
            .map(|r| {
                let m = cfg.resolved_model(Capability::Speech, &r.provider, None);
                (r.provider, m)
            })
            .collect()
    };

    let sample_rate = payload.sample_rate.unwrap_or(24000);
    let req = TtsAttemptRequest {
        text: payload.text,
        model: String::new(),
        voice: payload.voice,
        speed: payload.speed,
        instructions: payload.instructions,
        profile,
        sample_rate,
    };

    let winner = match execute_tts_hedged(
        candidates,
        req,
        &cfg,
        &state.http,
        &state.minimax_pool,
        &state.speech_health,
        policy.hedge_after_tts_ms,
        policy.attempt_timeout_tts_ms,
    )
    .await
    {
        Ok(w) => w,
        Err(err) => {
            return (
                StatusCode::BAD_GATEWAY,
                Json(json!({ "error": err })),
            )
                .into_response();
        }
    };

    let stream = ReceiverStream::new(winner.stream);
    let body = Body::from_stream(
        tokio_stream::StreamExt::map(stream, |res| {
            res.map_err(|e| std::io::Error::new(std::io::ErrorKind::Other, e))
        }),
    );

    let mut headers = HeaderMap::new();
    headers.insert("Content-Type", HeaderValue::from_static("audio/pcm"));
    if let Ok(v) = HeaderValue::from_str(&winner.provider) {
        headers.insert("X-Gateway-Provider", v);
    }
    if let Ok(v) = HeaderValue::from_str(&winner.model) {
        headers.insert("X-Gateway-Model", v);
    }
    if let Ok(v) = HeaderValue::from_str(&winner.ttfb_ms.to_string()) {
        headers.insert("X-Gateway-TTFB-Ms", v);
    }
    if let Ok(v) = HeaderValue::from_str(if winner.hedged { "1" } else { "0" }) {
        headers.insert("X-Gateway-Hedged", v);
    }
    if let Ok(v) = HeaderValue::from_str(&sample_rate.to_string()) {
        headers.insert("X-Gateway-Sample-Rate", v);
    }
    if let Ok(v) = HeaderValue::from_str(&winner.attempts.len().to_string()) {
        headers.insert("X-Gateway-Attempts", v);
    }

    (StatusCode::OK, headers, body).into_response()
}

#[derive(Debug, Deserialize)]
pub struct AsrTranscribePayload {
    pub audio_b64: String,
    pub language_hint: Option<String>,
    pub profile: Option<String>,
    pub provider: Option<String>,
    pub model: Option<String>,
}

#[derive(Debug, Serialize)]
struct AsrResponse {
    text: String,
    provider: String,
    model: String,
    total_ms: u64,
    hedged: bool,
    attempts: Vec<crate::hedge::AttemptLog>,
}

async fn asr_transcribe_handler(
    State(state): State<Arc<AppState>>,
    Json(payload): Json<AsrTranscribePayload>,
) -> Response {
    let wav_bytes = match B64.decode(payload.audio_b64.trim()) {
        Ok(b) if !b.is_empty() => b,
        Ok(_) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "error": "audio_b64 decoded to empty bytes" })),
            )
                .into_response();
        }
        Err(err) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "error": format!("invalid base64 audio: {err}") })),
            )
                .into_response();
        }
    };

    let cfg = {
        let mut guard = state.config.write().await;
        guard.reload_if_changed();
        guard.clone()
    };
    let policy = &cfg.providers_file.routing;
    let profile = payload
        .profile
        .clone()
        .unwrap_or_else(|| policy.profile.clone());

    let candidates: Vec<(String, String)> = if let Some(explicit) = payload.provider.as_deref().filter(|s| !s.is_empty()) {
        if !cfg.credentials.is_provider_configured(Capability::Transcription, explicit) {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "error": format!("ASR provider '{explicit}' is not configured") })),
            )
                .into_response();
        }
        let m = cfg.resolved_model(Capability::Transcription, explicit, payload.model.as_deref());
        vec![(explicit.to_string(), m)]
    } else {
        let pool = cfg.configured_pool(Capability::Transcription);
        let ranked = state.asr_health.rank_candidates(
            Capability::Transcription,
            &pool,
            policy,
            Some(&profile),
        );
        ranked
            .into_iter()
            .map(|r| {
                let m = cfg.resolved_model(Capability::Transcription, &r.provider, None);
                (r.provider, m)
            })
            .collect()
    };

    match execute_asr_hedged(
        candidates,
        wav_bytes,
        payload.language_hint,
        &cfg,
        &state.http,
        &state.asr_health,
        policy.hedge_after_asr_ms,
        policy.attempt_timeout_asr_ms,
    )
    .await
    {
        Ok(winner) => (
            StatusCode::OK,
            Json(AsrResponse {
                text: winner.text,
                provider: winner.provider,
                model: winner.model,
                total_ms: winner.total_ms,
                hedged: winner.hedged,
                attempts: winner.attempts,
            }),
        )
            .into_response(),
        Err(err) => (StatusCode::BAD_GATEWAY, Json(json!({ "error": err }))).into_response(),
    }
}

async fn pool_status_handler(State(state): State<Arc<AppState>>) -> Json<Value> {
    let cfg = {
        let mut guard = state.config.write().await;
        guard.reload_if_changed();
        guard.clone()
    };
    let policy = &cfg.providers_file.routing;
    let speech_pool = cfg.configured_pool(Capability::Speech);
    let asr_pool = cfg.configured_pool(Capability::Transcription);

    let speech_ranked =
        state
            .speech_health
            .rank_candidates(Capability::Speech, &speech_pool, policy, None);
    let asr_ranked =
        state
            .asr_health
            .rank_candidates(Capability::Transcription, &asr_pool, policy, None);

    let warm_slots = state.minimax_pool.warm_slot_count().await;

    Json(json!({
        "routing": {
            "profile": policy.profile,
            "strategy": policy.strategy,
            "weights": policy.effective_weights(None),
            "hedge_after_tts_ms": policy.hedge_after_tts_ms,
            "hedge_after_asr_ms": policy.hedge_after_asr_ms,
            "attempt_timeout_tts_ms": policy.attempt_timeout_tts_ms,
            "attempt_timeout_asr_ms": policy.attempt_timeout_asr_ms,
            "warm_pool_size": policy.warm_pool_size,
        },
        "warm_minimax_slots": warm_slots,
        "speech": speech_ranked,
        "transcription": asr_ranked,
    }))
}

async fn pool_reload_handler(State(state): State<Arc<AppState>>) -> Json<Value> {
    let warm_key = {
        let mut guard = state.config.write().await;
        guard.force_reload();
        let policy = &guard.providers_file.routing;
        state
            .minimax_pool
            .set_target_warm_size(policy.warm_pool_size)
            .await;
        if !guard.credentials.minimax_api_key.is_empty() {
            let model = guard.resolved_model(Capability::Speech, "minimax", None);
            let lang_boost = match policy.profile.as_str() {
                "zh" => "Chinese",
                "en" => "English",
                _ => "auto",
            };
            Some(MiniMaxSlotKey::new(
                guard.credentials.minimax_api_key.clone(),
                if model.is_empty() {
                    DEFAULT_MINIMAX_TTS_MODEL.to_string()
                } else {
                    model
                },
                DEFAULT_MINIMAX_TTS_VOICE.to_string(),
                None,
                lang_boost.to_string(),
                24000,
            ))
        } else {
            None
        }
    };
    if let Some(k) = warm_key {
        state.minimax_pool.prewarm(k).await;
    }
    pool_status_handler(State(state)).await
}

async fn pool_reset_handler(State(state): State<Arc<AppState>>) -> Json<Value> {
    state.speech_health.reset();
    state.asr_health.reset();
    Json(json!({ "ok": true }))
}
