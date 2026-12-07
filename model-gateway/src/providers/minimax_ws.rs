use std::{
    collections::{HashMap, VecDeque},
    sync::Arc,
    time::{Duration, Instant},
};

use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use tokio::{
    net::TcpStream,
    sync::{Mutex, mpsc},
};
use tokio_tungstenite::{
    MaybeTlsStream, WebSocketStream, connect_async,
    tungstenite::{Message, client::IntoClientRequest, http::HeaderValue},
};
use tracing::{debug, warn};

const MINIMAX_WS_URL: &str = "wss://api.minimaxi.com/ws/v1/t2a_v2";
const SLOT_IDLE_TTL: Duration = Duration::from_secs(45);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const RECV_TIMEOUT: Duration = Duration::from_secs(12);

type WsStream = WebSocketStream<MaybeTlsStream<TcpStream>>;

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct MiniMaxSlotKey {
    pub api_key: String,
    pub model: String,
    pub voice_id: String,
    pub speed_milli: Option<i64>,
    pub pitch: Option<i32>,
    pub volume_milli: Option<i64>,
    pub english_normalization: Option<bool>,
    pub language_boost: String,
    pub sample_rate: u32,
}

impl MiniMaxSlotKey {
    pub fn new(
        api_key: String,
        model: String,
        voice_id: String,
        speed: Option<f64>,
        language_boost: String,
        sample_rate: u32,
    ) -> Self {
        Self {
            api_key,
            model,
            voice_id,
            speed_milli: speed.map(|s| (s * 1000.0).round() as i64),
            pitch: None,
            volume_milli: None,
            english_normalization: None,
            language_boost,
            sample_rate,
        }
    }

    pub fn with_voice_options(
        mut self,
        pitch: Option<i32>,
        volume: Option<f64>,
        english_normalization: Option<bool>,
    ) -> Self {
        self.pitch = pitch;
        self.volume_milli = volume.map(|v| (v * 1000.0).round() as i64);
        self.english_normalization = english_normalization;
        self
    }
}

struct WarmSlot {
    ws: WsStream,
    last_used: Instant,
}

#[derive(Clone)]
pub struct MiniMaxWsPool {
    slots: Arc<Mutex<HashMap<MiniMaxSlotKey, VecDeque<WarmSlot>>>>,
    in_flight_warms: Arc<Mutex<HashMap<MiniMaxSlotKey, usize>>>,
    target_warm_size: Arc<Mutex<usize>>,
}

impl MiniMaxWsPool {
    pub fn new(target_warm_size: usize) -> Self {
        Self {
            slots: Arc::new(Mutex::new(HashMap::new())),
            in_flight_warms: Arc::new(Mutex::new(HashMap::new())),
            target_warm_size: Arc::new(Mutex::new(target_warm_size)),
        }
    }

    pub async fn set_target_warm_size(&self, size: usize) {
        *self.target_warm_size.lock().await = size;
    }

    pub async fn warm_slot_count(&self) -> usize {
        let guard = self.slots.lock().await;
        guard.values().map(VecDeque::len).sum()
    }

    pub async fn prewarm(&self, key: MiniMaxSlotKey) {
        let target = *self.target_warm_size.lock().await;
        if target == 0 || key.api_key.is_empty() {
            return;
        }
        self.prune_expired().await;

        let needed = {
            let guard = self.slots.lock().await;
            let have = guard.get(&key).map(VecDeque::len).unwrap_or(0);
            let warming = *self.in_flight_warms.lock().await.get(&key).unwrap_or(&0);
            target.saturating_sub(have + warming)
        };

        for _ in 0..needed {
            let pool = self.clone();
            let k = key.clone();
            {
                let mut inflight = pool.in_flight_warms.lock().await;
                *inflight.entry(k.clone()).or_insert(0) += 1;
            }
            tokio::spawn(async move {
                let res = connect_minimax_slot(&k).await;
                {
                    let mut inflight = pool.in_flight_warms.lock().await;
                    if let Some(c) = inflight.get_mut(&k) {
                        *c = c.saturating_sub(1);
                        if *c == 0 {
                            inflight.remove(&k);
                        }
                    }
                }
                match res {
                    Ok(ws) => {
                        pool.return_slot(k, ws).await;
                    }
                    Err(err) => {
                        debug!("MiniMax prewarm failed: {err}");
                    }
                }
            });
        }
    }

    pub async fn prune_expired(&self) {
        let now = Instant::now();
        let mut guard = self.slots.lock().await;
        for q in guard.values_mut() {
            while let Some(front) = q.front() {
                if now.duration_since(front.last_used) > SLOT_IDLE_TTL {
                    q.pop_front();
                } else {
                    break;
                }
            }
        }
        guard.retain(|_, q| !q.is_empty());
    }

    async fn pop_slot(&self, key: &MiniMaxSlotKey) -> Option<WsStream> {
        let now = Instant::now();
        let mut guard = self.slots.lock().await;
        let q = guard.get_mut(key)?;
        while let Some(slot) = q.pop_back() {
            if now.duration_since(slot.last_used) <= SLOT_IDLE_TTL {
                return Some(slot.ws);
            }
        }
        None
    }

    async fn return_slot(&self, key: MiniMaxSlotKey, ws: WsStream) {
        let target = *self.target_warm_size.lock().await;
        if target == 0 {
            return;
        }
        let mut guard = self.slots.lock().await;
        let q = guard.entry(key).or_default();
        if q.len() < target {
            q.push_back(WarmSlot {
                ws,
                last_used: Instant::now(),
            });
        }
    }

    pub async fn synthesize_stream(
        &self,
        key: MiniMaxSlotKey,
        text: String,
    ) -> mpsc::Receiver<Result<Bytes, String>> {
        let (tx, rx) = mpsc::channel::<Result<Bytes, String>>(32);
        let pool = self.clone();

        tokio::spawn(async move {
            let mut ws = match pool.pop_slot(&key).await {
                Some(existing) => existing,
                None => match connect_minimax_slot(&key).await {
                    Ok(fresh) => fresh,
                    Err(err) => {
                        let _ = tx.send(Err(err)).await;
                        return;
                    }
                },
            };

            // Replenish warm pool immediately so concurrent utterances / next turn stay warm.
            pool.prewarm(key.clone()).await;

            let req = json!({
                "event": "task_continue",
                "text": text,
            });
            if let Err(err) = ws.send(Message::Text(req.to_string().into())).await {
                let _ = tx.send(Err(format!("MiniMax WS send failed: {err}"))).await;
                pool.prewarm(key).await;
                return;
            }

            let mut clean = false;
            loop {
                let frame = match tokio::time::timeout(RECV_TIMEOUT, ws.next()).await {
                    Ok(Some(Ok(msg))) => msg,
                    Ok(Some(Err(err))) => {
                        let _ = tx.send(Err(format!("MiniMax WS recv error: {err}"))).await;
                        break;
                    }
                    Ok(None) => {
                        let _ = tx.send(Err("MiniMax WS closed unexpectedly".to_string())).await;
                        break;
                    }
                    Err(_) => {
                        let _ = tx.send(Err("MiniMax WS chunk timed out".to_string())).await;
                        break;
                    }
                };

                let txt = match frame {
                    Message::Text(t) => t,
                    Message::Ping(p) => {
                        let _ = ws.send(Message::Pong(p)).await;
                        continue;
                    }
                    Message::Close(_) => {
                        let _ = tx.send(Err("MiniMax WS closed by server".to_string())).await;
                        break;
                    }
                    _ => continue,
                };

                let parsed: Value = match serde_json::from_str(&txt) {
                    Ok(v) => v,
                    Err(err) => {
                        let _ = tx.send(Err(format!("MiniMax invalid JSON: {err}"))).await;
                        break;
                    }
                };

                if let Some(base) = parsed.get("base_resp")
                    && let Some(code) = base.get("status_code").and_then(Value::as_i64)
                    && code != 0
                {
                    let msg = base
                        .get("status_msg")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown");
                    let _ = tx
                        .send(Err(format!("MiniMax error code={code}: {msg}")))
                        .await;
                    break;
                }

                if let Some(audio_hex) = parsed
                    .get("data")
                    .and_then(|d| d.get("audio"))
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                {
                    match hex::decode(audio_hex) {
                        Ok(pcm) if !pcm.is_empty() => {
                            if tx.send(Ok(Bytes::from(pcm))).await.is_err() {
                                // Downstream dropped (barge-in or hedge lost): discard dirty socket & replenish.
                                warn!("MiniMax WS stream cancelled mid-utterance; dropping dirty slot");
                                let _ = ws.close(None).await;
                                pool.prewarm(key).await;
                                return;
                            }
                        }
                        Ok(_) => {}
                        Err(err) => {
                            let _ = tx.send(Err(format!("MiniMax hex decode failed: {err}"))).await;
                            break;
                        }
                    }
                }

                if parsed.get("is_final").and_then(Value::as_bool) == Some(true) {
                    clean = true;
                    break;
                }
            }

            if clean {
                pool.return_slot(key, ws).await;
            } else {
                let _ = ws.close(None).await;
                pool.prewarm(key).await;
            }
        });

        rx
    }
}

async fn connect_minimax_slot(key: &MiniMaxSlotKey) -> Result<WsStream, String> {
    let mut request = MINIMAX_WS_URL
        .into_client_request()
        .map_err(|e| format!("MiniMax WS URL error: {e}"))?;
    let auth = HeaderValue::from_str(&format!("Bearer {}", key.api_key))
        .map_err(|e| format!("MiniMax invalid key header: {e}"))?;
    request.headers_mut().insert("Authorization", auth);

    let (mut ws, _) = tokio::time::timeout(CONNECT_TIMEOUT, connect_async(request))
        .await
        .map_err(|_| "MiniMax WS connect timeout".to_string())?
        .map_err(|e| format!("MiniMax WS connect failed: {e}"))?;

    let greeting = recv_json(&mut ws).await?;
    if greeting.get("event").and_then(Value::as_str) != Some("connected_success") {
        return Err(format!("MiniMax unexpected greeting: {greeting}"));
    }

    let mut voice_setting = serde_json::Map::new();
    voice_setting.insert("voice_id".to_string(), json!(key.voice_id));
    if let Some(milli) = key.speed_milli {
        voice_setting.insert("speed".to_string(), json!((milli as f64) / 1000.0));
    }
    if let Some(pitch) = key.pitch {
        voice_setting.insert("pitch".to_string(), json!(pitch));
    }
    if let Some(vol_milli) = key.volume_milli {
        voice_setting.insert("vol".to_string(), json!((vol_milli as f64) / 1000.0));
    }

    let mut start_obj = serde_json::Map::new();
    start_obj.insert("event".to_string(), json!("task_start"));
    start_obj.insert("model".to_string(), json!(key.model));
    start_obj.insert("voice_setting".to_string(), Value::Object(voice_setting));
    start_obj.insert(
        "audio_setting".to_string(),
        json!({
            "sample_rate": key.sample_rate,
            "format": "pcm",
            "channel": 1,
        }),
    );
    start_obj.insert("language_boost".to_string(), json!(key.language_boost));
    if let Some(en_norm) = key.english_normalization {
        start_obj.insert("english_normalization".to_string(), json!(en_norm));
    }
    let start_payload = Value::Object(start_obj);
    ws.send(Message::Text(start_payload.to_string().into()))
        .await
        .map_err(|e| format!("MiniMax task_start send failed: {e}"))?;

    let started = recv_json(&mut ws).await?;
    if started.get("event").and_then(Value::as_str) != Some("task_started") {
        return Err(format!("MiniMax task_start rejected: {started}"));
    }
    Ok(ws)
}

async fn recv_json(ws: &mut WsStream) -> Result<Value, String> {
    let msg = tokio::time::timeout(CONNECT_TIMEOUT, ws.next())
        .await
        .map_err(|_| "MiniMax handshake recv timeout".to_string())?
        .ok_or_else(|| "MiniMax WS closed during handshake".to_string())?
        .map_err(|e| format!("MiniMax WS handshake error: {e}"))?;
    let txt = msg
        .into_text()
        .map_err(|e| format!("MiniMax WS non-text handshake: {e}"))?;
    serde_json::from_str(&txt).map_err(|e| format!("MiniMax invalid JSON handshake: {e}"))
}
