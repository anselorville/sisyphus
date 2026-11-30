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
