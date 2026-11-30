use base64::{Engine as _, engine::general_purpose::STANDARD as B64};
use reqwest::{
    Client,
    multipart::{Form, Part},
};
use serde_json::{Value, json};

use crate::config::GatewayConfig;

const ZHIPU_BILINGUAL_PROMPT: &str = "Transcribe Mandarin Chinese and English. The speaker may switch between Chinese and English within the same conversation.";

pub async fn transcribe_asr(
    provider: &str,
    model: &str,
    wav_bytes: &[u8],
    language_hint: Option<&str>,
    cfg: &GatewayConfig,
    http: &Client,
) -> Result<String, String> {
    match provider {
        "minimax" => {
            let api_key = &cfg.credentials.minimax_api_key;
            if api_key.is_empty() {
                return Err("MINIMAX_API_KEY not configured".to_string());
            }
            let part = Part::bytes(wav_bytes.to_vec())
                .file_name("utterance.wav")
                .mime_str("audio/wav")
                .map_err(|e| format!("MiniMax ASR multipart error: {e}"))?;
            let form = Form::new()
                .text("model", model.to_string())
                .text("response_format", "json".to_string())
                .part("file", part);
            let mut req = http
                .post("https://api.minimax.cn/v1/speech_to_text")
                .bearer_auth(api_key)
                .multipart(form);
            if let Some(hint) = language_hint.filter(|s| !s.trim().is_empty()) {
                req = req.header("language", hint.trim());
            }
            let resp = req
                .send()
                .await
                .map_err(|e| format!("MiniMax ASR request failed: {e}"))?;
            if !resp.status().is_success() {
                let status = resp.status();
                let body = resp.text().await.unwrap_or_default();
                return Err(format!("MiniMax ASR HTTP {status}: {body}"));
            }
            let parsed: Value = resp
                .json()
                .await
                .map_err(|e| format!("MiniMax ASR invalid JSON: {e}"))?;
            let text = parsed
                .get("text")
                .and_then(Value::as_str)
                .map(str::trim)
                .ok_or_else(|| format!("MiniMax ASR missing text: {parsed}"))?;
            Ok(text.to_string())
        }
        "mimo" => {
            let api_key = &cfg.credentials.mimo_api_key;
            if api_key.is_empty() {
                return Err("MIMO_API_KEY not configured".to_string());
            }
            let b64 = B64.encode(wav_bytes);
            // Verified against token-plan-cn.xiaomimimo.com/v1/chat/completions:
            // mimo-v2.5-asr forbids any text content part (gateway injects prompt).
            let body = json!({
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [{
                        "type": "input_audio",
                        "input_audio": {
                            "data": format!("data:audio/wav;base64,{b64}")
                        }
                    }]
                }]
            });
            let resp = http
                .post(format!("{}/chat/completions", cfg.credentials.mimo_base_url))
                .bearer_auth(api_key)
                .json(&body)
                .send()
                .await
                .map_err(|e| format!("MiMo ASR request failed: {e}"))?;
            if !resp.status().is_success() {
                let status = resp.status();
                let body = resp.text().await.unwrap_or_default();
                return Err(format!("MiMo ASR HTTP {status}: {body}"));
            }
            let parsed: Value = resp
                .json()
                .await
                .map_err(|e| format!("MiMo ASR invalid JSON: {e}"))?;
            let text = parsed
                .get("choices")
                .and_then(Value::as_array)
                .and_then(|a| a.first())
                .and_then(|c| c.get("message"))
                .and_then(|m| m.get("content"))
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            Ok(text.to_string())
        }
        "zhipu" => {
            let api_key = &cfg.credentials.zhipu_api_key;
            if api_key.is_empty() {
                return Err("GLM_API_KEY not configured".to_string());
            }
            let part = Part::bytes(wav_bytes.to_vec())
                .file_name("audio.wav")
                .mime_str("audio/wav")
                .map_err(|e| format!("Zhipu ASR multipart error: {e}"))?;
            let mut form = Form::new()
                .text("model", model.to_string())
                .text("prompt", ZHIPU_BILINGUAL_PROMPT.to_string())
                .part("file", part);
            if let Some(hint) = language_hint.filter(|s| !s.trim().is_empty()) {
                form = form.text("language", hint.trim().to_string());
            }
            let resp = http
                .post("https://open.bigmodel.cn/api/paas/v4/audio/transcriptions")
                .bearer_auth(api_key)
                .multipart(form)
                .send()
                .await
                .map_err(|e| format!("Zhipu ASR request failed: {e}"))?;
            if !resp.status().is_success() {
                let status = resp.status();
                let body = resp.text().await.unwrap_or_default();
                return Err(format!("Zhipu ASR HTTP {status}: {body}"));
            }
            let parsed: Value = resp
                .json()
                .await
                .map_err(|e| format!("Zhipu ASR invalid JSON: {e}"))?;
            let text = parsed
                .get("text")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            Ok(text.to_string())
        }
        "openrouter" => {
            let api_key = &cfg.credentials.openrouter_api_key;
            if api_key.is_empty() {
                return Err("OPENROUTER_API_KEY not configured".to_string());
            }
            let b64 = B64.encode(wav_bytes);
            let mut payload = serde_json::Map::new();
            payload.insert("model".to_string(), json!(model));
            payload.insert(
                "input_audio".to_string(),
                json!({ "data": b64, "format": "wav" }),
            );
            if let Some(hint) = language_hint.filter(|s| !s.trim().is_empty()) {
                payload.insert("language".to_string(), json!(hint.trim()));
            }
            let resp = http
                .post("https://openrouter.ai/api/v1/audio/transcriptions")
                .bearer_auth(api_key)
                .json(&Value::Object(payload))
                .send()
                .await
                .map_err(|e| format!("OpenRouter ASR request failed: {e}"))?;
            if !resp.status().is_success() {
                let status = resp.status();
                let body = resp.text().await.unwrap_or_default();
                return Err(format!("OpenRouter ASR HTTP {status}: {body}"));
            }
            let parsed: Value = resp
                .json()
                .await
                .map_err(|e| format!("OpenRouter ASR invalid JSON: {e}"))?;
            let text = parsed
                .get("text")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            Ok(text.to_string())
        }
        "deepgram" => {
            let api_key = &cfg.credentials.deepgram_api_key;
            if api_key.is_empty() {
                return Err("DEEPGRAM_API_KEY not configured".to_string());
            }
            let mut url = format!(
                "https://api.deepgram.com/v1/listen?model={model}&smart_format=true&punctuate=true"
            );
            if let Some(hint) = language_hint.filter(|s| !s.trim().is_empty()) {
                url.push_str(&format!("&language={}", hint.trim()));
            } else {
                url.push_str("&detect_language=true");
            }
            let resp = http
                .post(url)
                .header("Authorization", format!("Token {api_key}"))
                .header("Content-Type", "audio/wav")
                .body(wav_bytes.to_vec())
                .send()
                .await
                .map_err(|e| format!("Deepgram ASR request failed: {e}"))?;
            if !resp.status().is_success() {
                let status = resp.status();
                let body = resp.text().await.unwrap_or_default();
                return Err(format!("Deepgram ASR HTTP {status}: {body}"));
            }
            let parsed: Value = resp
                .json()
                .await
                .map_err(|e| format!("Deepgram ASR invalid JSON: {e}"))?;
            let text = parsed
                .pointer("/results/channels/0/alternatives/0/transcript")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            Ok(text.to_string())
        }
        other => Err(format!("Unsupported ASR provider in gateway: {other}")),
    }
}
