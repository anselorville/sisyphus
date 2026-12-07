mod audio;
mod config;
mod hedge;
mod pool;
mod providers;
mod routes;

use std::{env, sync::Arc, time::Duration};

use reqwest::Client;
use tokio::{net::TcpListener, sync::RwLock};
use tracing::{info, warn};
use tracing_subscriber::EnvFilter;

use crate::{
    config::{
        Capability, DEFAULT_MINIMAX_TTS_MODEL, DEFAULT_MINIMAX_TTS_VOICE, GatewayConfig,
        default_providers_path,
    },
    pool::ProviderPoolHealth,
    providers::{
        minimax_ws::{MiniMaxSlotKey, MiniMaxWsPool},
        tts::resolved_minimax_language_boost,
    },
    routes::{AppState, build_router},
};

#[tokio::main]
async fn main() {
    let _ = dotenvy::dotenv();
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| EnvFilter::new("sisyphus_model_gateway=info")),
        )
        .init();

    let providers_path = default_providers_path();
    let cfg = GatewayConfig::load(providers_path.clone());
    let warm_pool_size = cfg.providers_file.routing.warm_pool_size;

    let http = Client::builder()
        .pool_idle_timeout(None)
        .pool_max_idle_per_host(16)
        .tcp_nodelay(true)
        .connect_timeout(Duration::from_secs(8))
        .build()
        .expect("failed to build reqwest client");

    let minimax_pool = MiniMaxWsPool::new(warm_pool_size);
    let shared_cfg = Arc::new(RwLock::new(cfg));

    // Pre-warm MiniMax WS slots and keep them fresh in background.
    {
        let cfg_bg = shared_cfg.clone();
        let ws_pool_bg = minimax_pool.clone();
        tokio::spawn(async move {
            loop {
                let key_opt = {
                    let mut guard = cfg_bg.write().await;
                    guard.reload_if_changed();
                    let policy = &guard.providers_file.routing;
                    if !guard.credentials.minimax_api_key.is_empty() {
                        let model = guard.resolved_model(Capability::Speech, "minimax", None);
                        let resolved_model = if model.is_empty() {
                            DEFAULT_MINIMAX_TTS_MODEL.to_string()
                        } else {
                            model
                        };
                        let lang_boost = resolved_minimax_language_boost(&policy.profile, None);
                        Some((
                            policy.warm_pool_size,
                            vec![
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
                            ],
                        ))
                    } else {
                        None
                    }
                };
                if let Some((size, keys)) = key_opt {
                    ws_pool_bg.set_target_warm_size(size).await;
                    for key in keys {
                        ws_pool_bg.prewarm(key).await;
                    }
                }
                tokio::time::sleep(Duration::from_secs(20)).await;
            }
        });
    }

    let host = env::var("MODEL_GATEWAY_HOST").unwrap_or_else(|_| "127.0.0.1".to_string());
    let port: u16 = env::var("MODEL_GATEWAY_PORT")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(7862);
    let addr = format!("{host}:{port}");

    let listener = TcpListener::bind(&addr)
        .await
        .unwrap_or_else(|e| panic!("failed to bind {addr}: {e}"));
    info!(
        "sisyphus-model-gateway listening on http://{addr} (providers_path={})",
        providers_path.display()
    );

    let state = AppState {
        config: shared_cfg,
        http,
        minimax_pool,
        speech_health: ProviderPoolHealth::default(),
        asr_health: ProviderPoolHealth::default(),
    };

    if let Err(err) = axum::serve(listener, build_router(state)).await {
        warn!("gateway server exited with error: {err}");
    }
}
