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
        tts::{TtsAttemptRequest, resolved_minimax_language_boost, resolved_tts_voice},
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
    pub preferred_provider: Option<String>,
    pub disable_hedge: Option<bool>,
    pub model: Option<String>,
    pub voice: Option<String>,
    pub speed: Option<f64>,
    pub pitch: Option<i32>,
    pub volume: Option<f64>,
    pub language_boost: Option<String>,
    pub english_normalization: Option<bool>,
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

    let preferred = payload
        .preferred_provider
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());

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
        let mut ordered: Vec<(String, String)> = ranked
            .into_iter()
            .map(|r| {
                let model_override = if preferred == Some(r.provider.as_str()) {
                    payload.model.as_deref()
                } else {
                    None
                };
                let m = cfg.resolved_model(Capability::Speech, &r.provider, model_override);
                (r.provider, m)
            })
            .collect();
        if let Some(pref) = preferred {
            if let Some(pos) = ordered.iter().position(|(p, _)| p == pref) {
                let item = ordered.remove(pos);
                ordered.insert(0, item);
            } else if cfg.credentials.is_provider_configured(Capability::Speech, pref) {
                let m = cfg.resolved_model(Capability::Speech, pref, payload.model.as_deref());
                ordered.insert(0, (pref.to_string(), m));
            }
        }
        ordered
    };

    // Session-pinned TTS disables cross-provider racing by default so a single
    // conversation never switches voices mid-reply, while still keeping ordered
    // failover backups if the pinned provider errors out.
    let hedge_after_ms = match payload.disable_hedge {
        Some(true) => 0,
        Some(false) => policy.hedge_after_tts_ms,
        None if preferred.is_some() => 0,
        None => policy.hedge_after_tts_ms,
    };

    let sample_rate = payload.sample_rate.unwrap_or(24000);
    let requested_voice = payload.voice.clone();
    let req = TtsAttemptRequest {
        text: payload.text,
        model: String::new(),
        voice: payload.voice,
        speed: payload.speed,
        pitch: payload.pitch,
        volume: payload.volume,
        language_boost: payload.language_boost,
        english_normalization: payload.english_normalization,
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
        hedge_after_ms,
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

    let resolved_voice = resolved_tts_voice(&winner.provider, requested_voice.as_deref());
    let mut headers = HeaderMap::new();
    headers.insert("Content-Type", HeaderValue::from_static("audio/pcm"));
    if let Ok(v) = HeaderValue::from_str(&winner.provider) {
        headers.insert("X-Gateway-Provider", v);
    }
    if let Ok(v) = HeaderValue::from_str(&winner.model) {
        headers.insert("X-Gateway-Model", v);
    }
    if !resolved_voice.is_empty() {
        if let Ok(v) = HeaderValue::from_str(&resolved_voice) {
            headers.insert("X-Gateway-Voice", v);
        }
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
            let resolved_model = if model.is_empty() {
                DEFAULT_MINIMAX_TTS_MODEL.to_string()
            } else {
                model
            };
            let lang_boost = resolved_minimax_language_boost(&policy.profile, None);
            Some(vec![
                MiniMaxSlotKey::new(
                    guard.credentials.minimax_api_key.clone(),
                    resolved_model.clone(),
                    DEFAULT_MINIMAX_TTS_VOICE.to_string(),
                    None,
                    lang_boost.clone(),
                    16000,
                ),
                MiniMaxSlotKey::new(
                    guard.credentials.minimax_api_key.clone(),
                    resolved_model,
                    DEFAULT_MINIMAX_TTS_VOICE.to_string(),
                    None,
                    lang_boost,
                    24000,
                ),
            ])
        } else {
            None
        }
    };
    if let Some(keys) = warm_key {
        for k in keys {
            state.minimax_pool.prewarm(k).await;
        }
    }
    pool_status_handler(State(state)).await
}

async fn pool_reset_handler(State(state): State<Arc<AppState>>) -> Json<Value> {
    state.speech_health.reset();
    state.asr_health.reset();
    Json(json!({ "ok": true }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{Router, body::Body, routing::post};
    use serde_json::json;
    use tokio::{net::TcpListener, sync::RwLock};

    use crate::{
        audio::encode_wav_pcm16,
        config::{GatewayConfig, ModelProvidersFile, empty_test_credentials},
    };

    async fn spawn_mock_upstream() -> String {
        async fn chat(Json(body): Json<Value>) -> Response {
            if body.get("stream").and_then(|v| v.as_bool()) == Some(true) {
                let pcm = vec![10u8, 0, 20, 0, 30, 0, 40, 0];
                let sse = format!(
                    "data: {}\n\ndata: [DONE]\n\n",
                    json!({ "choices": [{ "delta": { "audio": { "data": B64.encode(pcm) } } }] })
                );
                return (
                    StatusCode::OK,
                    [("Content-Type", "text/event-stream")],
                    Body::from(sse),
                )
                    .into_response();
            }
            (
                StatusCode::OK,
                Json(json!({ "choices": [{ "message": { "content": "路由集成测试成功" } }] })),
            )
                .into_response()
        }

        let app = Router::new().route("/v1/chat/completions", post(chat));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        format!("http://{addr}/v1")
    }

    async fn spawn_gateway(mimo_base: String) -> String {
        let mut creds = empty_test_credentials();
        creds.mimo_api_key = "mimo-route-test".to_string();
        creds.mimo_base_url = mimo_base;
        let mut file = ModelProvidersFile::default();
        file.cloud.speech.provider = Some("mimo".into());
        file.cloud.transcription.provider = Some("mimo".into());

        let cfg = GatewayConfig::from_parts(
            std::path::PathBuf::from("/nonexistent/model_providers.json"),
            file,
            creds,
        );
        let state = AppState {
            config: Arc::new(RwLock::new(cfg)),
            http: reqwest::Client::new(),
            minimax_pool: MiniMaxWsPool::new(0),
            speech_health: ProviderPoolHealth::default(),
            asr_health: ProviderPoolHealth::default(),
        };
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(listener, build_router(state)).await;
        });
        format!("http://{addr}")
    }

    #[tokio::test]
    async fn routes_health_status_reload_and_reset() {
        let upstream = spawn_mock_upstream().await;
        let gw = spawn_gateway(upstream).await;
        let client = reqwest::Client::new();

        let health: Value = client
            .get(format!("{gw}/health"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(health["status"], "ok");
        assert_eq!(health["service"], "sisyphus-model-gateway");

        let status: Value = client
            .get(format!("{gw}/v1/pool/status"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert!(status.get("speech").is_some());
        assert!(status.get("transcription").is_some());
        assert_eq!(status["speech"][0]["provider"], "mimo");

        let reload: Value = client
            .post(format!("{gw}/v1/pool/reload"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert!(reload.get("routing").is_some());

        let reset: Value = client
            .post(format!("{gw}/v1/pool/reset"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(reset["ok"], true);
    }

    #[tokio::test]
    async fn routes_tts_stream_validation_and_pcm_headers() {
        let upstream = spawn_mock_upstream().await;
        let gw = spawn_gateway(upstream).await;
        let client = reqwest::Client::new();

        let bad_empty = client
            .post(format!("{gw}/v1/tts/stream"))
            .json(&json!({ "text": "   " }))
            .send()
            .await
            .unwrap();
        assert_eq!(bad_empty.status(), reqwest::StatusCode::BAD_REQUEST);

        let bad_provider = client
            .post(format!("{gw}/v1/tts/stream"))
            .json(&json!({ "text": "hello", "provider": "cartesia" }))
            .send()
            .await
            .unwrap();
        assert_eq!(bad_provider.status(), reqwest::StatusCode::BAD_REQUEST);

        let ok = client
            .post(format!("{gw}/v1/tts/stream"))
            .json(&json!({ "text": "你好", "sample_rate": 16000, "preferred_provider": "mimo", "disable_hedge": true }))
            .send()
            .await
            .unwrap();
        assert_eq!(ok.status(), reqwest::StatusCode::OK);
        assert_eq!(ok.headers().get("X-Gateway-Provider").unwrap(), "mimo");
        assert_eq!(ok.headers().get("X-Gateway-Voice").unwrap(), "mimo_default");
        assert_eq!(ok.headers().get("X-Gateway-Sample-Rate").unwrap(), "16000");
        assert_eq!(ok.headers().get("X-Gateway-Hedged").unwrap(), "0");
        let bytes = ok.bytes().await.unwrap();
        assert!(!bytes.is_empty());
    }

    #[tokio::test]
    async fn routes_asr_transcribe_validation_and_success() {
        let upstream = spawn_mock_upstream().await;
        let gw = spawn_gateway(upstream).await;
        let client = reqwest::Client::new();

        let bad_b64 = client
            .post(format!("{gw}/v1/asr/transcribe"))
            .json(&json!({ "audio_b64": "%%%invalid%%%" }))
            .send()
            .await
            .unwrap();
        assert_eq!(bad_b64.status(), reqwest::StatusCode::BAD_REQUEST);

        let empty_b64 = client
            .post(format!("{gw}/v1/asr/transcribe"))
            .json(&json!({ "audio_b64": "" }))
            .send()
            .await
            .unwrap();
        assert_eq!(empty_b64.status(), reqwest::StatusCode::BAD_REQUEST);

        let wav = encode_wav_pcm16(&[0; 320], 16000, 1);
        let ok = client
            .post(format!("{gw}/v1/asr/transcribe"))
            .json(&json!({ "audio_b64": B64.encode(wav), "language_hint": "zh" }))
            .send()
            .await
            .unwrap();
        assert_eq!(ok.status(), reqwest::StatusCode::OK);
        let body: Value = ok.json().await.unwrap();
        assert_eq!(body["text"], "路由集成测试成功");
        assert_eq!(body["provider"], "mimo");
        assert_eq!(body["hedged"], false);
    }
}
