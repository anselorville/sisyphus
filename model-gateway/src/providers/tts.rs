use base64::{Engine as _, engine::general_purpose::STANDARD as B64};
use bytes::Bytes;
use futures_util::StreamExt;
use reqwest::Client;
use serde_json::{Value, json};
use tokio::sync::mpsc;

use crate::{
    audio::{downmix_and_resample_pcm16, parse_wav_pcm16},
    config::{
        Capability, DEFAULT_CARTESIA_TTS_VOICE, DEFAULT_MIMO_TTS_VOICE, DEFAULT_MINIMAX_TTS_VOICE,
        GatewayConfig,
    },
    providers::minimax_ws::{MiniMaxSlotKey, MiniMaxWsPool},
};

#[derive(Debug, Clone)]
pub struct TtsAttemptRequest {
    pub text: String,
    pub model: String,
    pub voice: Option<String>,
    pub speed: Option<f64>,
    pub pitch: Option<i32>,
    pub volume: Option<f64>,
    pub language_boost: Option<String>,
    pub english_normalization: Option<bool>,
    pub instructions: Option<String>,
    pub profile: String,
    pub sample_rate: u32,
}

pub fn resolved_minimax_language_boost(profile: &str, explicit: Option<&str>) -> String {
    if let Some(v) = explicit.map(str::trim).filter(|s| !s.is_empty()) {
        return v.to_string();
    }
    match profile {
        "zh" | "zh-en-mixed" => "Chinese".to_string(),
        "en" => "English".to_string(),
        _ => "auto".to_string(),
    }
}

pub fn resolved_tts_voice(provider: &str, explicit_voice: Option<&str>) -> String {
    if let Some(v) = explicit_voice.map(str::trim).filter(|s| !s.is_empty()) {
        return v.to_string();
    }
    match provider {
        "minimax" => DEFAULT_MINIMAX_TTS_VOICE.to_string(),
        "mimo" => DEFAULT_MIMO_TTS_VOICE.to_string(),
        "cartesia" => DEFAULT_CARTESIA_TTS_VOICE.to_string(),
        _ => String::new(),
    }
}

pub async fn start_tts_stream(
    provider: &str,
    req: TtsAttemptRequest,
    cfg: &GatewayConfig,
    http: &Client,
    minimax_pool: &MiniMaxWsPool,
) -> Result<mpsc::Receiver<Result<Bytes, String>>, String> {
    match provider {
        "minimax" => {
            let api_key = &cfg.credentials.minimax_api_key;
            if api_key.is_empty() {
                return Err("MINIMAX_API_KEY not configured".to_string());
            }
            let lang_boost =
                resolved_minimax_language_boost(&req.profile, req.language_boost.as_deref());
            let key = MiniMaxSlotKey::new(
                api_key.clone(),
                req.model,
                resolved_tts_voice("minimax", req.voice.as_deref()),
                req.speed,
                lang_boost,
                req.sample_rate,
            )
            .with_voice_options(req.pitch, req.volume, req.english_normalization);
            Ok(minimax_pool.synthesize_stream(key, req.text).await)
        }
        "mimo" => {
            let api_key = &cfg.credentials.mimo_api_key;
            if api_key.is_empty() {
                return Err("MIMO_API_KEY not configured".to_string());
            }
            let base = cfg.credentials.mimo_base_url.clone();
            let api_key = api_key.clone();
            let http = http.clone();
            let (tx, rx) = mpsc::channel::<Result<Bytes, String>>(32);
            tokio::spawn(async move {
                if let Err(err) = stream_mimo_tts(&http, &base, &api_key, req, &tx).await {
                    let _ = tx.send(Err(err)).await;
                }
            });
            Ok(rx)
        }
        "VoxCPM2-CUDA" => {
            let base = cfg.credentials.voxcpm2_cuda_base_url.clone();
            if base.is_empty() {
                return Err("VOXCPM2_CUDA_BASE_URL not configured".to_string());
            }
            let seed = cfg.credentials.voxcpm2_cuda_seed;
            let cfg_val = cfg.credentials.voxcpm2_cuda_cfg_value;
            let steps = cfg.credentials.voxcpm2_cuda_inference_timesteps;
            let voice_design = cfg.credentials.voxcpm2_cuda_voice_design.clone();
            let http = http.clone();
            let (tx, rx) = mpsc::channel::<Result<Bytes, String>>(32);
            tokio::spawn(async move {
                if let Err(err) =
                    stream_voxcpm_tts(&http, &base, seed, cfg_val, steps, &voice_design, req, &tx)
                        .await
                {
                    let _ = tx.send(Err(err)).await;
                }
            });
            Ok(rx)
        }
        "cartesia" => {
            let api_key = &cfg.credentials.cartesia_api_key;
            if api_key.is_empty() {
                return Err("CARTESIA_API_KEY not configured".to_string());
            }
            let api_key = api_key.clone();
            let lang = cfg.credentials.cartesia_language.clone();
            let http = http.clone();
            let (tx, rx) = mpsc::channel::<Result<Bytes, String>>(32);
            tokio::spawn(async move {
                if let Err(err) = stream_cartesia_tts(&http, &api_key, &lang, req, &tx).await {
                    let _ = tx.send(Err(err)).await;
                }
            });
            Ok(rx)
        }
        "openrouter" => {
            let api_key = &cfg.credentials.openrouter_api_key;
            if api_key.is_empty() {
                return Err("OPENROUTER_API_KEY not configured".to_string());
            }
            let api_key = api_key.clone();
            let http = http.clone();
            let model = cfg.resolved_model(Capability::Speech, "openrouter", Some(&req.model));
            let (tx, rx) = mpsc::channel::<Result<Bytes, String>>(32);
            tokio::spawn(async move {
                if let Err(err) = stream_openrouter_tts(&http, &api_key, model, req, &tx).await {
                    let _ = tx.send(Err(err)).await;
                }
            });
            Ok(rx)
        }
        other => Err(format!("Unsupported TTS provider in gateway: {other}")),
    }
}

async fn stream_mimo_tts(
    http: &Client,
    base: &str,
    api_key: &str,
    req: TtsAttemptRequest,
    tx: &mpsc::Sender<Result<Bytes, String>>,
) -> Result<(), String> {
    let mut messages = Vec::new();
    if let Some(instr) = req.instructions.as_deref().filter(|s| !s.trim().is_empty()) {
        messages.push(json!({ "role": "user", "content": instr }));
    }
    messages.push(json!({ "role": "assistant", "content": req.text }));

    let mut audio_obj = serde_json::Map::new();
    audio_obj.insert("format".to_string(), json!("pcm16"));
    if req.model != "mimo-v2.5-tts-voicedesign" {
        let voice = req
            .voice
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| DEFAULT_MIMO_TTS_VOICE.to_string());
        audio_obj.insert("voice".to_string(), json!(voice));
    }

    let body = json!({
        "model": req.model,
        "messages": messages,
        "audio": Value::Object(audio_obj),
        "stream": true,
    });

    let resp = http
        .post(format!("{base}/chat/completions"))
        .bearer_auth(api_key)
        .json(&body)
        .send()
        .await
        .map_err(|e| format!("MiMo TTS request failed: {e}"))?;

    if !resp.status().is_success() {
        let status = resp.status();
        let err_body = resp.text().await.unwrap_or_default();
        return Err(format!("MiMo TTS HTTP {status}: {err_body}"));
    }

    let mut stream = resp.bytes_stream();
    let mut line_buf = String::new();
    let mut got_audio = false;

    while let Some(item) = stream.next().await {
        let chunk = item.map_err(|e| format!("MiMo TTS stream error: {e}"))?;
        line_buf.push_str(&String::from_utf8_lossy(&chunk));

        while let Some(pos) = line_buf.find('\n') {
            let line = line_buf[..pos].trim().to_string();
            line_buf.drain(..=pos);
            if !line.starts_with("data:") {
                continue;
            }
            let data = line[5..].trim();
            if data.is_empty() || data == "[DONE]" {
                continue;
            }
            let obj: Value = match serde_json::from_str(data) {
                Ok(v) => v,
                Err(_) => continue,
            };
            if let Some(b64) = obj
                .get("choices")
                .and_then(Value::as_array)
                .and_then(|a| a.first())
                .and_then(|c| c.get("delta"))
                .and_then(|d| d.get("audio"))
                .and_then(|a| a.get("data"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                let pcm = B64
                    .decode(b64)
                    .map_err(|e| format!("MiMo base64 decode failed: {e}"))?;
                if !pcm.is_empty() {
                    let out = downmix_and_resample_pcm16(&pcm, 24000, 1, req.sample_rate);
                    got_audio = true;
                    if tx.send(Ok(Bytes::from(out))).await.is_err() {
                        return Ok(());
                    }
                }
            }
        }
    }

    if !got_audio {
        return Err("MiMo TTS returned zero audio chunks".to_string());
    }
    Ok(())
}

async fn stream_voxcpm_tts(
    http: &Client,
    base: &str,
    seed: i64,
    cfg_value: f64,
    steps: i64,
    voice_design: &str,
    req: TtsAttemptRequest,
    tx: &mpsc::Sender<Result<Bytes, String>>,
) -> Result<(), String> {
    let design = voice_design.trim();
    let request_text = if design.is_empty() {
        req.text.clone()
    } else if design.starts_with('(') && design.ends_with(')') {
        format!("{design}{}", req.text)
    } else {
        format!("({design}){}", req.text)
    };

    let resp = http
        .post(format!("{base}/v1/tts/stream"))
        .json(&json!({
            "text": request_text,
            "seed": seed,
            "cfg_value": cfg_value,
            "inference_timesteps": steps,
        }))
        .send()
        .await
        .map_err(|e| format!("VoxCPM2-CUDA request failed: {e}"))?;

    if !resp.status().is_success() {
        let status = resp.status();
        let err_body = resp.text().await.unwrap_or_default();
        return Err(format!("VoxCPM2-CUDA HTTP {status}: {err_body}"));
    }

    let mut stream = resp.bytes_stream();
    let mut line_buf = String::new();
    let mut current_event: Option<String> = None;
    let mut got_audio = false;

    while let Some(item) = stream.next().await {
        let chunk = item.map_err(|e| format!("VoxCPM2-CUDA stream error: {e}"))?;
        line_buf.push_str(&String::from_utf8_lossy(&chunk));

        while let Some(pos) = line_buf.find('\n') {
            let line = line_buf[..pos].trim().to_string();
            line_buf.drain(..=pos);
            if line.is_empty() {
                continue;
            }
            if let Some(ev) = line.strip_prefix("event:") {
                current_event = Some(ev.trim().to_string());
                continue;
            }
            if let Some(data) = line.strip_prefix("data:") {
                let data = data.trim();
                if current_event.as_deref() == Some("done") || data.starts_with('{') {
                    return if got_audio {
                        Ok(())
                    } else {
                        Err("VoxCPM2-CUDA produced zero audio chunks".to_string())
                    };
                }
                let wav_bytes = B64
                    .decode(data)
                    .map_err(|e| format!("VoxCPM2-CUDA base64 error: {e}"))?;
                let decoded = parse_wav_pcm16(&wav_bytes)?;
                let pcm = downmix_and_resample_pcm16(
                    &decoded.pcm,
                    decoded.sample_rate,
                    decoded.channels,
                    req.sample_rate,
                );
                if !pcm.is_empty() {
                    got_audio = true;
                    if tx.send(Ok(Bytes::from(pcm))).await.is_err() {
                        return Ok(());
                    }
                }
            }
        }
    }

    if !got_audio {
        return Err("VoxCPM2-CUDA produced zero audio chunks".to_string());
    }
    Ok(())
}

async fn stream_cartesia_tts(
    http: &Client,
    api_key: &str,
    language: &str,
    req: TtsAttemptRequest,
    tx: &mpsc::Sender<Result<Bytes, String>>,
) -> Result<(), String> {
    let voice_id = req
        .voice
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| DEFAULT_CARTESIA_TTS_VOICE.to_string());
    let resp = http
        .post("https://api.cartesia.ai/tts/bytes")
        .header("X-API-Key", api_key)
        .header("Cartesia-Version", "2024-06-10")
        .json(&json!({
            "model_id": req.model,
            "transcript": req.text,
            "voice": { "mode": "id", "id": voice_id },
            "language": language,
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": req.sample_rate,
            },
        }))
        .send()
        .await
        .map_err(|e| format!("Cartesia TTS request failed: {e}"))?;

    if !resp.status().is_success() {
        let status = resp.status();
        let err_body = resp.text().await.unwrap_or_default();
        return Err(format!("Cartesia HTTP {status}: {err_body}"));
    }

    let mut stream = resp.bytes_stream();
    let mut got_audio = false;
    while let Some(item) = stream.next().await {
        let chunk = item.map_err(|e| format!("Cartesia stream error: {e}"))?;
        if !chunk.is_empty() {
            got_audio = true;
            if tx.send(Ok(chunk)).await.is_err() {
                return Ok(());
            }
        }
    }
    if !got_audio {
        return Err("Cartesia produced zero audio bytes".to_string());
    }
    Ok(())
}

async fn stream_openrouter_tts(
    http: &Client,
    api_key: &str,
    model: String,
    req: TtsAttemptRequest,
    tx: &mpsc::Sender<Result<Bytes, String>>,
) -> Result<(), String> {
    let default_voice = if model == "microsoft/mai-voice-2" {
        "en-US-Harper:MAI-Voice-2"
    } else {
        "alloy"
    };
    let voice = req
        .voice
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| default_voice.to_string());

    let mut payload = serde_json::Map::new();
    payload.insert("model".to_string(), json!(model));
    payload.insert("input".to_string(), json!(req.text));
    payload.insert("voice".to_string(), json!(voice));
    payload.insert("response_format".to_string(), json!("pcm"));
    if let Some(instr) = req.instructions.filter(|s| !s.trim().is_empty()) {
        payload.insert("instructions".to_string(), json!(instr));
    }
    if let Some(speed) = req.speed {
        payload.insert("speed".to_string(), json!(speed));
    }

    let resp = http
        .post("https://openrouter.ai/api/v1/audio/speech")
        .bearer_auth(api_key)
        .json(&Value::Object(payload))
        .send()
        .await
        .map_err(|e| format!("OpenRouter TTS request failed: {e}"))?;

    if !resp.status().is_success() {
        let status = resp.status();
        let err_body = resp.text().await.unwrap_or_default();
        return Err(format!("OpenRouter TTS HTTP {status}: {err_body}"));
    }

    let mut stream = resp.bytes_stream();
    let mut got_audio = false;
    while let Some(item) = stream.next().await {
        let chunk = item.map_err(|e| format!("OpenRouter TTS stream error: {e}"))?;
        if !chunk.is_empty() {
            got_audio = true;
            if tx.send(Ok(chunk)).await.is_err() {
                return Ok(());
            }
        }
    }
    if !got_audio {
        return Err("OpenRouter TTS produced zero audio bytes".to_string());
    }
    Ok(())
}
