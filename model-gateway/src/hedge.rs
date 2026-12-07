use std::time::{Duration, Instant};

use bytes::Bytes;
use reqwest::Client;
use serde::Serialize;
use tokio::sync::mpsc;
use tracing::warn;

use crate::{
    config::GatewayConfig,
    pool::ProviderPoolHealth,
    providers::{
        asr::transcribe_asr,
        minimax_ws::MiniMaxWsPool,
        tts::{TtsAttemptRequest, start_tts_stream},
    },
};

#[derive(Debug, Clone, Serialize)]
pub struct AttemptLog {
    pub provider: String,
    pub model: String,
    pub status: String,
    pub elapsed_ms: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

pub struct TtsWinner {
    pub provider: String,
    pub model: String,
    pub ttfb_ms: u64,
    pub hedged: bool,
    pub stream: mpsc::Receiver<Result<Bytes, String>>,
    pub attempts: Vec<AttemptLog>,
}

pub struct AsrWinner {
    pub text: String,
    pub provider: String,
    pub model: String,
    pub total_ms: u64,
    pub hedged: bool,
    pub attempts: Vec<AttemptLog>,
}

async fn await_first_tts_chunk(
    provider: String,
    model: String,
    req: TtsAttemptRequest,
    cfg: GatewayConfig,
    http: Client,
    minimax_pool: MiniMaxWsPool,
    timeout: Duration,
) -> Result<(Bytes, mpsc::Receiver<Result<Bytes, String>>), String> {
    let mut attempt_req = req;
    attempt_req.model = model;
    let mut rx = tokio::time::timeout(
        timeout,
        start_tts_stream(&provider, attempt_req, &cfg, &http, &minimax_pool),
    )
    .await
    .map_err(|_| format!("{provider} TTS connect timed out"))??;

    let first = tokio::time::timeout(timeout, rx.recv())
        .await
        .map_err(|_| format!("{provider} TTS first-audio timed out after {}ms", timeout.as_millis()))?;
    match first {
        Some(Ok(bytes)) if !bytes.is_empty() => Ok((bytes, rx)),
        Some(Ok(_)) => Err(format!("{provider} TTS returned empty first chunk")),
        Some(Err(err)) => Err(err),
        None => Err(format!("{provider} TTS produced zero audio chunks")),
    }
}

fn forward_tts_stream(
    provider: String,
    started: Instant,
    ttfb_ms: u64,
    first_chunk: Bytes,
    mut upstream_rx: mpsc::Receiver<Result<Bytes, String>>,
    health: ProviderPoolHealth,
) -> mpsc::Receiver<Result<Bytes, String>> {
    let (tx, rx) = mpsc::channel::<Result<Bytes, String>>(32);
    tokio::spawn(async move {
        if tx.send(Ok(first_chunk)).await.is_err() {
            return;
        }
        while let Some(item) = upstream_rx.recv().await {
            match item {
                Ok(chunk) => {
                    if tx.send(Ok(chunk)).await.is_err() {
                        // Downstream client disconnected (barge-in): drop upstream_rx cleanly.
                        return;
                    }
                }
                Err(err) => {
                    health.record_failure(&provider, &err);
                    let _ = tx.send(Err(err)).await;
                    return;
                }
            }
        }
        let total_ms = started.elapsed().as_secs_f64() * 1000.0;
        health.record_success(&provider, ttfb_ms as f64, total_ms);
    });
    rx
}

pub async fn execute_tts_hedged(
    candidates: Vec<(String, String)>,
    req: TtsAttemptRequest,
    cfg: &GatewayConfig,
    http: &Client,
    minimax_pool: &MiniMaxWsPool,
    health: &ProviderPoolHealth,
    hedge_after_ms: u64,
    attempt_timeout_ms: u64,
) -> Result<TtsWinner, String> {
    if candidates.is_empty() {
        return Err("No configured TTS providers available".to_string());
    }
    let timeout = Duration::from_millis(attempt_timeout_ms.max(1000));
    let hedge_delay = Duration::from_millis(hedge_after_ms);
    let mut attempts = Vec::new();
    let mut next_idx = 0usize;

    // Hedged race on top-2 candidates when >= 2 candidates and hedge_after_ms > 0.
    if candidates.len() >= 2 && hedge_after_ms > 0 {
        let (p0, m0) = candidates[0].clone();
        let (p1, m1) = candidates[1].clone();
        next_idx = 2;

        let t0 = Instant::now();
        let mut h0 = tokio::spawn(await_first_tts_chunk(
            p0.clone(),
            m0.clone(),
            req.clone(),
            cfg.clone(),
            http.clone(),
            minimax_pool.clone(),
            timeout,
        ));

        let wait_primary = tokio::time::timeout(hedge_delay, &mut h0).await;
        match wait_primary {
            Ok(Ok(Ok((first_chunk, rx)))) => {
                let ttfb = t0.elapsed().as_millis() as u64;
                attempts.push(AttemptLog {
                    provider: p0.clone(),
                    model: m0.clone(),
                    status: "ok".to_string(),
                    elapsed_ms: ttfb,
                    error: None,
                });
                let stream = forward_tts_stream(p0.clone(), t0, ttfb, first_chunk, rx, health.clone());
                return Ok(TtsWinner {
                    provider: p0,
                    model: m0,
                    ttfb_ms: ttfb,
                    hedged: false,
                    stream,
                    attempts,
                });
            }
            Ok(Ok(Err(err))) => {
                let ms = t0.elapsed().as_millis() as u64;
                health.record_failure(&p0, &err);
                warn!("[tts-hedge] primary={p0} failed fast ({err}); trying {p1}");
                attempts.push(AttemptLog {
                    provider: p0,
                    model: m0,
                    status: "error".to_string(),
                    elapsed_ms: ms,
                    error: Some(err),
                });
                // Continue directly to candidate 1 below without waiting!
                next_idx = 1;
            }
            Ok(Err(join_err)) => {
                let err = format!("primary task panicked: {join_err}");
                health.record_failure(&p0, &err);
                attempts.push(AttemptLog {
                    provider: p0,
                    model: m0,
                    status: "error".to_string(),
                    elapsed_ms: t0.elapsed().as_millis() as u64,
                    error: Some(err),
                });
                next_idx = 1;
            }
            Err(_) => {
                // Soft hedge budget elapsed: start backup p1 concurrently and race!
                let t1 = Instant::now();
                let mut h1 = tokio::spawn(await_first_tts_chunk(
                    p1.clone(),
                    m1.clone(),
                    req.clone(),
                    cfg.clone(),
                    http.clone(),
                    minimax_pool.clone(),
                    timeout,
                ));

                enum RaceSlot {
                    Zero(Result<Result<(Bytes, mpsc::Receiver<Result<Bytes, String>>), String>, tokio::task::JoinError>),
                    One(Result<Result<(Bytes, mpsc::Receiver<Result<Bytes, String>>), String>, tokio::task::JoinError>),
                }

                let mut done0 = false;
                let mut done1 = false;
                while !(done0 && done1) {
                    let event = tokio::select! {
                        r0 = &mut h0, if !done0 => RaceSlot::Zero(r0),
                        r1 = &mut h1, if !done1 => RaceSlot::One(r1),
                    };
                    match event {
                        RaceSlot::Zero(Ok(Ok((first_chunk, rx)))) => {
                            if !done1 {
                                h1.abort();
                            }
                            let ttfb = t0.elapsed().as_millis() as u64;
                            attempts.push(AttemptLog {
                                provider: p0.clone(),
                                model: m0.clone(),
                                status: "ok".to_string(),
                                elapsed_ms: ttfb,
                                error: None,
                            });
                            let stream = forward_tts_stream(p0.clone(), t0, ttfb, first_chunk, rx, health.clone());
                            return Ok(TtsWinner {
                                provider: p0,
                                model: m0,
                                ttfb_ms: ttfb,
                                hedged: true,
                                stream,
                                attempts,
                            });
                        }
                        RaceSlot::One(Ok(Ok((first_chunk, rx)))) => {
                            if !done0 {
                                h0.abort();
                            }
                            let ttfb = t1.elapsed().as_millis() as u64;
                            attempts.push(AttemptLog {
                                provider: p1.clone(),
                                model: m1.clone(),
                                status: "ok".to_string(),
                                elapsed_ms: ttfb,
                                error: None,
                            });
                            let stream = forward_tts_stream(p1.clone(), t1, ttfb, first_chunk, rx, health.clone());
                            return Ok(TtsWinner {
                                provider: p1,
                                model: m1,
                                ttfb_ms: ttfb,
                                hedged: true,
                                stream,
                                attempts,
                            });
                        }
                        RaceSlot::Zero(res) => {
                            done0 = true;
                            let err = match res {
                                Ok(Err(e)) => e,
                                Err(e) => format!("task join error: {e}"),
                                Ok(Ok(_)) => unreachable!(),
                            };
                            health.record_failure(&p0, &err);
                            attempts.push(AttemptLog {
                                provider: p0.clone(),
                                model: m0.clone(),
                                status: "error".to_string(),
                                elapsed_ms: t0.elapsed().as_millis() as u64,
                                error: Some(err),
                            });
                        }
                        RaceSlot::One(res) => {
                            done1 = true;
                            let err = match res {
                                Ok(Err(e)) => e,
                                Err(e) => format!("task join error: {e}"),
                                Ok(Ok(_)) => unreachable!(),
                            };
                            health.record_failure(&p1, &err);
                            attempts.push(AttemptLog {
                                provider: p1.clone(),
                                model: m1.clone(),
                                status: "error".to_string(),
                                elapsed_ms: t1.elapsed().as_millis() as u64,
                                error: Some(err),
                            });
                        }
                    }
                }
            }
        }
    }

    // Sequential fallback for remaining candidates
    for (pid, model) in candidates.into_iter().skip(next_idx) {
        let t0 = Instant::now();
        match await_first_tts_chunk(
            pid.clone(),
            model.clone(),
            req.clone(),
            cfg.clone(),
            http.clone(),
            minimax_pool.clone(),
            timeout,
        )
        .await
        {
            Ok((first_chunk, rx)) => {
                let ttfb = t0.elapsed().as_millis() as u64;
                attempts.push(AttemptLog {
                    provider: pid.clone(),
                    model: model.clone(),
                    status: "ok".to_string(),
                    elapsed_ms: ttfb,
                    error: None,
                });
                let stream = forward_tts_stream(pid.clone(), t0, ttfb, first_chunk, rx, health.clone());
                return Ok(TtsWinner {
                    provider: pid,
                    model,
                    ttfb_ms: ttfb,
                    hedged: false,
                    stream,
                    attempts,
                });
            }
            Err(err) => {
                health.record_failure(&pid, &err);
                attempts.push(AttemptLog {
                    provider: pid,
                    model,
                    status: "error".to_string(),
                    elapsed_ms: t0.elapsed().as_millis() as u64,
                    error: Some(err),
                });
            }
        }
    }

    let summary = attempts
        .iter()
        .map(|a| format!("{}: {}", a.provider, a.error.as_deref().unwrap_or("failed")))
        .collect::<Vec<_>>()
        .join("; ");
    Err(format!("All TTS providers failed: {summary}"))
}

async fn run_asr_attempt(
    provider: String,
    model: String,
    wav_bytes: Vec<u8>,
    language_hint: Option<String>,
    cfg: GatewayConfig,
    http: Client,
    timeout: Duration,
) -> Result<String, String> {
    tokio::time::timeout(
        timeout,
        transcribe_asr(
            &provider,
            &model,
            &wav_bytes,
            language_hint.as_deref(),
            &cfg,
            &http,
        ),
    )
    .await
    .map_err(|_| format!("{provider} ASR timed out after {}ms", timeout.as_millis()))?
}

pub async fn execute_asr_hedged(
    candidates: Vec<(String, String)>,
    wav_bytes: Vec<u8>,
    language_hint: Option<String>,
    cfg: &GatewayConfig,
    http: &Client,
    health: &ProviderPoolHealth,
    hedge_after_ms: u64,
    attempt_timeout_ms: u64,
) -> Result<AsrWinner, String> {
    if candidates.is_empty() {
        return Err("No configured ASR providers available".to_string());
    }
    let timeout = Duration::from_millis(attempt_timeout_ms.max(1000));
    let hedge_delay = Duration::from_millis(hedge_after_ms);
    let mut attempts = Vec::new();
    let mut next_idx = 0usize;

    if candidates.len() >= 2 && hedge_after_ms > 0 {
        let (p0, m0) = candidates[0].clone();
        let (p1, m1) = candidates[1].clone();
        next_idx = 2;

        let t0 = Instant::now();
        let mut h0 = tokio::spawn(run_asr_attempt(
            p0.clone(),
            m0.clone(),
            wav_bytes.clone(),
            language_hint.clone(),
            cfg.clone(),
            http.clone(),
            timeout,
        ));

        match tokio::time::timeout(hedge_delay, &mut h0).await {
            Ok(Ok(Ok(text))) => {
                let total_ms = t0.elapsed().as_millis() as u64;
                health.record_success(&p0, total_ms as f64, total_ms as f64);
                attempts.push(AttemptLog {
                    provider: p0.clone(),
                    model: m0.clone(),
                    status: "ok".to_string(),
                    elapsed_ms: total_ms,
                    error: None,
                });
                return Ok(AsrWinner {
                    text,
                    provider: p0,
                    model: m0,
                    total_ms,
                    hedged: false,
                    attempts,
                });
            }
            Ok(Ok(Err(err))) => {
                health.record_failure(&p0, &err);
                attempts.push(AttemptLog {
                    provider: p0,
                    model: m0,
                    status: "error".to_string(),
                    elapsed_ms: t0.elapsed().as_millis() as u64,
                    error: Some(err),
                });
                next_idx = 1;
            }
            Ok(Err(join_err)) => {
                let err = format!("task join error: {join_err}");
                health.record_failure(&p0, &err);
                attempts.push(AttemptLog {
                    provider: p0,
                    model: m0,
                    status: "error".to_string(),
                    elapsed_ms: t0.elapsed().as_millis() as u64,
                    error: Some(err),
                });
                next_idx = 1;
            }
            Err(_) => {
                let t1 = Instant::now();
                let mut h1 = tokio::spawn(run_asr_attempt(
                    p1.clone(),
                    m1.clone(),
                    wav_bytes.clone(),
                    language_hint.clone(),
                    cfg.clone(),
                    http.clone(),
                    timeout,
                ));

                enum AsrSlot {
                    Zero(Result<Result<String, String>, tokio::task::JoinError>),
                    One(Result<Result<String, String>, tokio::task::JoinError>),
                }

                let mut done0 = false;
                let mut done1 = false;
                while !(done0 && done1) {
                    let event = tokio::select! {
                        r0 = &mut h0, if !done0 => AsrSlot::Zero(r0),
                        r1 = &mut h1, if !done1 => AsrSlot::One(r1),
                    };
                    match event {
                        AsrSlot::Zero(Ok(Ok(text))) => {
                            if !done1 {
                                h1.abort();
                            }
                            let total_ms = t0.elapsed().as_millis() as u64;
                            health.record_success(&p0, total_ms as f64, total_ms as f64);
                            attempts.push(AttemptLog {
                                provider: p0.clone(),
                                model: m0.clone(),
                                status: "ok".to_string(),
                                elapsed_ms: total_ms,
                                error: None,
                            });
                            return Ok(AsrWinner {
                                text,
                                provider: p0,
                                model: m0,
                                total_ms,
                                hedged: true,
                                attempts,
                            });
                        }
                        AsrSlot::One(Ok(Ok(text))) => {
                            if !done0 {
                                h0.abort();
                            }
                            let total_ms = t1.elapsed().as_millis() as u64;
                            health.record_success(&p1, total_ms as f64, total_ms as f64);
                            attempts.push(AttemptLog {
                                provider: p1.clone(),
                                model: m1.clone(),
                                status: "ok".to_string(),
                                elapsed_ms: total_ms,
                                error: None,
                            });
                            return Ok(AsrWinner {
                                text,
                                provider: p1,
                                model: m1,
                                total_ms,
                                hedged: true,
                                attempts,
                            });
                        }
                        AsrSlot::Zero(res) => {
                            done0 = true;
                            let err = match res {
                                Ok(Err(e)) => e,
                                Err(e) => format!("task join error: {e}"),
                                Ok(Ok(_)) => unreachable!(),
                            };
                            health.record_failure(&p0, &err);
                            attempts.push(AttemptLog {
                                provider: p0.clone(),
                                model: m0.clone(),
                                status: "error".to_string(),
                                elapsed_ms: t0.elapsed().as_millis() as u64,
                                error: Some(err),
                            });
                        }
                        AsrSlot::One(res) => {
                            done1 = true;
                            let err = match res {
                                Ok(Err(e)) => e,
                                Err(e) => format!("task join error: {e}"),
                                Ok(Ok(_)) => unreachable!(),
                            };
                            health.record_failure(&p1, &err);
                            attempts.push(AttemptLog {
                                provider: p1.clone(),
                                model: m1.clone(),
                                status: "error".to_string(),
                                elapsed_ms: t1.elapsed().as_millis() as u64,
                                error: Some(err),
                            });
                        }
                    }
                }
            }
        }
    }

    for (pid, model) in candidates.into_iter().skip(next_idx) {
        let t0 = Instant::now();
        match run_asr_attempt(
            pid.clone(),
            model.clone(),
            wav_bytes.clone(),
            language_hint.clone(),
            cfg.clone(),
            http.clone(),
            timeout,
        )
        .await
        {
            Ok(text) => {
                let total_ms = t0.elapsed().as_millis() as u64;
                health.record_success(&pid, total_ms as f64, total_ms as f64);
                attempts.push(AttemptLog {
                    provider: pid.clone(),
                    model: model.clone(),
                    status: "ok".to_string(),
                    elapsed_ms: total_ms,
                    error: None,
                });
                return Ok(AsrWinner {
                    text,
                    provider: pid,
                    model,
                    total_ms,
                    hedged: false,
                    attempts,
                });
            }
            Err(err) => {
                health.record_failure(&pid, &err);
                attempts.push(AttemptLog {
                    provider: pid,
                    model,
                    status: "error".to_string(),
                    elapsed_ms: t0.elapsed().as_millis() as u64,
                    error: Some(err),
                });
            }
        }
    }

    let summary = attempts
        .iter()
        .map(|a| format!("{}: {}", a.provider, a.error.as_deref().unwrap_or("failed")))
        .collect::<Vec<_>>()
        .join("; ");
    Err(format!("All ASR providers failed: {summary}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        Json, Router,
        body::Body,
        extract::State,
        http::StatusCode,
        response::{IntoResponse, Response},
        routing::post,
    };
    use base64::{Engine as _, engine::general_purpose::STANDARD as B64};
    use serde_json::json;
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };
    use tokio::net::TcpListener;

    use crate::{
        audio::encode_wav_pcm16,
        config::{ModelProvidersFile, empty_test_credentials},
    };

    #[derive(Clone, Default)]
    struct MockUpstreamState {
        mimo_delay_ms: u64,
        mimo_status: u16,
        zhipu_delay_ms: u64,
        zhipu_status: u16,
        voxcpm_status: u16,
        mimo_hits: Arc<AtomicUsize>,
        zhipu_hits: Arc<AtomicUsize>,
    }

    async fn mock_mimo_chat(
        State(st): State<MockUpstreamState>,
        Json(body): Json<serde_json::Value>,
    ) -> Response {
        st.mimo_hits.fetch_add(1, Ordering::SeqCst);
        if st.mimo_delay_ms > 0 {
            tokio::time::sleep(Duration::from_millis(st.mimo_delay_ms)).await;
        }
        let status = StatusCode::from_u16(if st.mimo_status == 0 { 200 } else { st.mimo_status })
            .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
        if !status.is_success() {
            return (status, "mock mimo error").into_response();
        }
        if body.get("stream").and_then(|v| v.as_bool()) == Some(true) {
            let pcm = vec![1u8, 0, 2, 0, 3, 0, 4, 0];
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
            Json(json!({ "choices": [{ "message": { "content": "来自米莫的识别" } }] })),
        )
            .into_response()
    }

    async fn mock_zhipu_asr(State(st): State<MockUpstreamState>) -> Response {
        st.zhipu_hits.fetch_add(1, Ordering::SeqCst);
        if st.zhipu_delay_ms > 0 {
            tokio::time::sleep(Duration::from_millis(st.zhipu_delay_ms)).await;
        }
        let status = StatusCode::from_u16(if st.zhipu_status == 0 { 200 } else { st.zhipu_status })
            .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
        if !status.is_success() {
            return (status, "mock zhipu error").into_response();
        }
        (StatusCode::OK, Json(json!({ "text": "来自智谱的识别" }))).into_response()
    }

    async fn mock_voxcpm_tts(State(st): State<MockUpstreamState>) -> Response {
        let status = StatusCode::from_u16(if st.voxcpm_status == 0 { 200 } else { st.voxcpm_status })
            .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
        if !status.is_success() {
            return (status, "mock voxcpm error").into_response();
        }
        let wav = encode_wav_pcm16(&[100, 0, 200, 0, 50, 0, 25, 0], 24000, 1);
        let sse = format!("event: audio\ndata: {}\n\nevent: done\ndata: {{}}\n\n", B64.encode(wav));
        (
            StatusCode::OK,
            [("Content-Type", "text/event-stream")],
            Body::from(sse),
        )
            .into_response()
    }

    async fn spawn_mock_upstream(state: MockUpstreamState) -> String {
        let app = Router::new()
            .route("/v1/chat/completions", post(mock_mimo_chat))
            .route("/zhipu/asr", post(mock_zhipu_asr))
            .route("/v1/tts/stream", post(mock_voxcpm_tts))
            .with_state(state);
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        format!("http://{addr}")
    }

    fn cfg_for_mock(base: &str) -> GatewayConfig {
        let mut creds = empty_test_credentials();
        creds.mimo_api_key = "mimo-test".to_string();
        creds.mimo_base_url = format!("{base}/v1");
        creds.zhipu_api_key = "zhipu-test".to_string();
        creds.zhipu_asr_url = format!("{base}/zhipu/asr");
        creds.voxcpm2_cuda_base_url = base.to_string();
        GatewayConfig::from_parts(
            std::path::PathBuf::from("/nonexistent/model_providers.json"),
            ModelProvidersFile::default(),
            creds,
        )
    }

    #[tokio::test]
    async fn asr_hedged_fast_primary_wins_without_hedge() {
        let st = MockUpstreamState::default();
        let hits_zhipu = st.zhipu_hits.clone();
        let base = spawn_mock_upstream(st).await;
        let cfg = cfg_for_mock(&base);
        let http = Client::new();
        let health = ProviderPoolHealth::default();
        let wav = encode_wav_pcm16(&[0; 320], 16000, 1);

        let winner = execute_asr_hedged(
            vec![
                ("mimo".into(), "mimo-v2.5-asr".into()),
                ("zhipu".into(), "glm-asr-2512".into()),
            ],
            wav,
            Some("zh".to_string()),
            &cfg,
            &http,
            &health,
            500,
            2000,
        )
        .await
        .unwrap();

        assert_eq!(winner.provider, "mimo");
        assert_eq!(winner.text, "来自米莫的识别");
        assert!(!winner.hedged);
        assert_eq!(winner.attempts.len(), 1);
        assert_eq!(hits_zhipu.load(Ordering::SeqCst), 0);
    }

    #[tokio::test]
    async fn asr_hedged_slow_primary_loses_race_to_secondary() {
        let st = MockUpstreamState {
            mimo_delay_ms: 400,
            ..Default::default()
        };
        let base = spawn_mock_upstream(st).await;
        let cfg = cfg_for_mock(&base);
        let http = Client::new();
        let health = ProviderPoolHealth::default();
        let wav = encode_wav_pcm16(&[0; 320], 16000, 1);

        let winner = execute_asr_hedged(
            vec![
                ("mimo".into(), "mimo-v2.5-asr".into()),
                ("zhipu".into(), "glm-asr-2512".into()),
            ],
            wav,
            None,
            &cfg,
            &http,
            &health,
            40,
            2000,
        )
        .await
        .unwrap();

        assert_eq!(winner.provider, "zhipu");
        assert_eq!(winner.text, "来自智谱的识别");
        assert!(winner.hedged);
    }

    #[tokio::test]
    async fn asr_hedged_primary_fast_error_fails_over_immediately_and_marks_unhealthy() {
        let st = MockUpstreamState {
            mimo_status: 429,
            ..Default::default()
        };
        let base = spawn_mock_upstream(st).await;
        let cfg = cfg_for_mock(&base);
        let http = Client::new();
        let health = ProviderPoolHealth::default();
        let wav = encode_wav_pcm16(&[0; 320], 16000, 1);

        let winner = execute_asr_hedged(
            vec![
                ("mimo".into(), "mimo-v2.5-asr".into()),
                ("zhipu".into(), "glm-asr-2512".into()),
            ],
            wav,
            None,
            &cfg,
            &http,
            &health,
            2000,
            2000,
        )
        .await
        .unwrap();

        assert_eq!(winner.provider, "zhipu");
        assert_eq!(winner.attempts.len(), 2);
        assert_eq!(winner.attempts[0].status, "error");
        let ranked = health.rank_candidates(
            crate::config::Capability::Transcription,
            &["mimo".into(), "zhipu".into()],
            &cfg.providers_file.routing,
            None,
        );
        assert_eq!(ranked[0].provider, "zhipu");
        assert!(!ranked[1].available);
    }

    #[tokio::test]
    async fn asr_hedged_all_failed_returns_error_summary() {
        let st = MockUpstreamState {
            mimo_status: 500,
            zhipu_status: 500,
            ..Default::default()
        };
        let base = spawn_mock_upstream(st).await;
        let cfg = cfg_for_mock(&base);
        let http = Client::new();
        let health = ProviderPoolHealth::default();
        let wav = encode_wav_pcm16(&[0; 320], 16000, 1);

        let err = execute_asr_hedged(
            vec![
                ("mimo".into(), "mimo-v2.5-asr".into()),
                ("zhipu".into(), "glm-asr-2512".into()),
            ],
            wav,
            None,
            &cfg,
            &http,
            &health,
            50,
            2000,
        )
        .await
        .err()
        .unwrap();

        assert!(err.contains("All ASR providers failed"));
        assert!(err.contains("mimo"));
        assert!(err.contains("zhipu"));
    }

    #[tokio::test]
    async fn tts_hedged_fast_primary_streams_pcm_and_fails_over_on_error() {
        let st = MockUpstreamState::default();
        let base = spawn_mock_upstream(st).await;
        let cfg = cfg_for_mock(&base);
        let http = Client::new();
        let minimax_pool = MiniMaxWsPool::new(0);
        let health = ProviderPoolHealth::default();

        let req = TtsAttemptRequest {
            text: "你好".into(),
            model: String::new(),
            voice: None,
            speed: None,
            pitch: None,
            volume: None,
            language_boost: None,
            english_normalization: None,
            instructions: None,
            profile: "zh-en-mixed".into(),
            sample_rate: 24000,
        };

        let mut winner = execute_tts_hedged(
            vec![
                ("mimo".into(), "mimo-v2.5-tts".into()),
                ("VoxCPM2-CUDA".into(), "streaming".into()),
            ],
            req.clone(),
            &cfg,
            &http,
            &minimax_pool,
            &health,
            500,
            2000,
        )
        .await
        .unwrap_or_else(|e| panic!("tts failed: {e}"));
        assert_eq!(winner.provider, "mimo");
        assert!(!winner.hedged);
        let first = winner.stream.recv().await.unwrap().unwrap();
        assert!(!first.is_empty());

        // Now fail primary and verify failover to VoxCPM2-CUDA.
        let st2 = MockUpstreamState {
            mimo_status: 500,
            ..Default::default()
        };
        let base2 = spawn_mock_upstream(st2).await;
        let cfg2 = cfg_for_mock(&base2);
        let mut winner2 = execute_tts_hedged(
            vec![
                ("mimo".into(), "mimo-v2.5-tts".into()),
                ("VoxCPM2-CUDA".into(), "streaming".into()),
            ],
            req,
            &cfg2,
            &http,
            &minimax_pool,
            &health,
            500,
            2000,
        )
        .await
        .unwrap_or_else(|e| panic!("tts failover failed: {e}"));
        assert_eq!(winner2.provider, "VoxCPM2-CUDA");
        let chunk2 = winner2.stream.recv().await.unwrap().unwrap();
        assert!(!chunk2.is_empty());

        // Empty candidates error check.
        let empty_err = execute_tts_hedged(
            vec![],
            TtsAttemptRequest {
                text: "hi".into(),
                model: String::new(),
                voice: None,
                speed: None,
                pitch: None,
                volume: None,
                language_boost: None,
                english_normalization: None,
                instructions: None,
                profile: "zh-en-mixed".into(),
                sample_rate: 24000,
            },
            &cfg2,
            &http,
            &minimax_pool,
            &health,
            100,
            1000,
        )
        .await
        .err()
        .unwrap();
        assert!(empty_err.contains("No configured TTS providers"));
    }
}
