"""Configuration loading for the Sisyphus voice-agent media plane."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Load .env (if present) before reading any environment variables. This is a
# no-op in environments where the variables are already set (e.g. containers,
# CI) since `override=False` leaves pre-existing env vars untouched.
load_dotenv()

# Cloud API keys are intentionally NOT validated here at module/settings-load
# time. Whether they're required depends entirely on which engine ends up
# selected (see `ENGINE` below and `app/providers/transcription.py`'s
# `select_engine()`) -- a local-only or oMLX-only user should be able to run
# this server with zero cloud keys set. Each provider's own cloud-service
# builder (`app/providers/transcription.py`'s/`app/providers/speech.py`'s
# `_build_cloud_*`) is responsible for validating these are present, and
# only at the point the cloud engine is actually about to be built.
CLOUD_REQUIRED_KEYS = (
    "DEEPGRAM_API_KEY",
    "ASSEMBLYAI_API_KEY",
    "GLM_API_KEY",
    "CARTESIA_API_KEY",
)

# Valid explicit values for the `ENGINE` env var. "auto" preserves the
# original connectivity-probe-based cloud-vs-offline behavior.
VALID_ENGINES = ("auto", "cloud", "offline", "omlx")


@dataclass(frozen=True)
class Settings:
    """Resolved runtime configuration for the voice-agent media plane."""

    # Cloud credentials: may be empty strings if unset -- only validated (in
    # app/providers/) if/when the cloud engine path is actually selected.
    anthropic_api_key: str
    deepgram_api_key: str
    assemblyai_api_key: str
    # Zhipu/BigModel GLM ASR (see app/zhipu_services.py). Env var name
    # (`GLM_API_KEY`, not `ZHIPU_API_KEY`) matches the capability manifest's
    # `api_key_env` (docs/zhipu/voice-capability-1784645068/manifest.json).
    zhipu_api_key: str
    cartesia_api_key: str
    # DeepSeek's own first-party API (https://api.deepseek.com, OpenAI-
    # compatible). Preferred text provider on this network: measured live,
    # TLS handshake 28ms and first streaming token ~0.4s -- vs ~5s TLS and
    # 3-7s first token through openrouter.ai from the same machine.
    deepseek_api_key: str
    # Selectable DeepSeek text-model catalog (env DEEPSEEK_TEXT_MODELS,
    # comma-separated, same pattern as the OPENROUTER_*_MODELS catalogs).
    # Empty means "use the built-in default catalog" (see
    # app/model_providers.py DEEPSEEK_TEXT_MODELS). Note DeepSeek offers
    # TEXT models only -- there is no DeepSeek TTS/ASR, so no
    # DEEPSEEK_TTS_MODELS/DEEPSEEK_ASR_MODELS counterparts exist.
    deepseek_text_models: list[str]
    # MiniMax T2A v2 WebSocket TTS (see app/minimax_tts_services.py --
    # persistent-connection streaming, measured ~0.2-0.3s per-utterance
    # time-to-first-audio from this machine).
    minimax_api_key: str
    # Xiaomi MiMo first-party speech-synthesis API (see
    # app/mimo_tts_services.py -- OpenAI-compatible chat-completions
    # transport, streaming pcm16). Docs: billing 限时免费 at time of
    # writing. Only required when the Model Provider UI selects the
    # "mimo" speech provider.
    mimo_api_key: str
    webrtc_host: str
    webrtc_port: int

    # --- Engine selection ---
    # `engine` is one of VALID_ENGINES. "auto" (default) reproduces the
    # original behavior: probe for internet connectivity at pipeline-build
    # time and pick cloud vs. offline accordingly. "cloud"/"offline" force
    # that choice outright. "omlx" selects the third, Mac-only dev engine
    # (see app/mlx_services.py) -- never auto-selected, since it depends on
    # a local oMLX server that isn't assumed to be running.
    #
    # Backward compatibility: the legacy FORCE_OFFLINE=true/FORCE_ONLINE=true
    # env vars are still honored and mapped internally to
    # engine="offline"/engine="cloud" (see `_resolve_engine` below) if
    # `ENGINE` itself isn't set.
    engine: str

    # --- Turn-taking mode ---
    # "manual" (default): the user turn is bounded by the client's mic button
    # (open = start speaking, close = done -> translate now). VAD never
    # starts/stops turns and never interrupts TTS -- deliberate mic presses
    # are the only interruption source. This is the noisy-environment mode:
    # ambient sound physically cannot start a turn or cut off playback.
    # "auto": fully hands-free -- VAD/transcription start turns and
    # interruptions are enabled (the original real-time behavior).
    turn_mode: str
    # Auto mode only: how long the line must stay quiet before a user turn
    # ends. Pipecat's 0.2s default splits a sentence at any breath (see
    # media_pipeline.build_auto_vad_analyzer). Must be positive.
    turn_end_silence_secs: float

    # --- Offline/local fallback configuration ---
    # See app/connectivity.py for the startup connectivity check and
    # app/local_services.py for how these are used to build the local
    # STT/LLM/TTS services. None of these have required values: they all
    # have sensible defaults appropriate for a Raspberry Pi 5 target, and are
    # only relevant when the local path is actually selected (no internet,
    # or engine="offline").
    whisper_model: str
    ollama_base_url: str
    ollama_model: str
    piper_voice: str
    piper_download_dir: str

    # --- oMLX (Mac-only dev/test engine) configuration ---
    # See app/mlx_services.py. Only relevant when engine="omlx". NOT
    # Pi-portable: oMLX is built on Apple's MLX framework, which only runs
    # on Apple Silicon. This engine exists purely for fast local
    # iteration/testing on a Mac dev machine without spending cloud API
    # credits or needing network access -- it is never the target for the
    # eventual Raspberry Pi deployment (see README.md).
    omlx_base_url: str
    omlx_api_key: str
    omlx_llm_model: str
    omlx_stt_model: str
    omlx_tts_model: str

    # --- OpenRouter (cloud provider) configuration ---
    # See app/openrouter_services.py and app/model_providers.py. OpenRouter
    # is a single account/API key that fronts many third-party models across
    # all three capabilities this pipeline needs (text/LLM, speech/TTS,
    # transcription/ASR) -- unlike Anthropic/Deepgram/Cartesia, which are
    # each a single fixed model family. `openrouter_api_key` has no safe
    # default (a per-account secret, left empty if unset); the three
    # `_models` lists are catalogs of *selectable* model ids for
    # app/model_providers.py's settings UI, comma-split from their env
    # vars -- which one is actually in use per capability is chosen via that
    # settings store, not here. None of these are validated at
    # load_settings() time, for the same reason the existing cloud keys
    # aren't (see CLOUD_REQUIRED_KEYS above): whether OpenRouter is required
    # depends entirely on whether the user has configured it as the provider
    # for some capability via the Model Provider UI.
    openrouter_api_key: str
    openrouter_text_models: list[str]
    openrouter_tts_models: list[str]
    openrouter_asr_models: list[str]

    # --- Agent-runtime sidecar (TypeScript, out-of-process) ---
    # Local-loopback WebSocket the Python media plane bridges realtime events
    # over (see app/realtime/event_bridge.py). No safe reason to point this
    # anywhere but loopback -- PCM audio never crosses it, but transcripts
    # and task state do, so it should never be reachable off-box.
    agent_runtime_url: str

    # --- VoxCPM2-CUDA streaming TTS ---
    # A LAN-hosted VoxCPM2 service exposing `/v1/tts/stream` as SSE, where
    # each chunk is an independent WAV file. Only used when Model Provider
    # selects speech provider `VoxCPM2-CUDA`.
    voxcpm2_cuda_base_url: str
    voxcpm2_cuda_seed: int
    voxcpm2_cuda_cfg_value: float
    voxcpm2_cuda_inference_timesteps: int
    voxcpm2_cuda_voice_design: str
    # Optional shared bearer/query token for hardware WebSocket devices (/ws/device).
    # Empty means LAN-open (no token required).
    device_token: str = ""
    # Priority-ordered provider fallback pools (optional CSV env overrides).
    tts_provider_priority: tuple[str, ...] = ()
    asr_provider_priority: tuple[str, ...] = ()
    # Rust model-gateway sidecar (low-latency warm WS/HTTP2 pool + hedged failover).
    model_gateway_url: str = "http://127.0.0.1:7862"
    model_gateway_enabled: bool = True
    model_routing_profile: str = "zh-en-mixed"
    # Local 16 kHz / 10 ms input noise suppression (SpeexDSP via pyspeex-noise).
    # On by default; suppresses stationary background noise (fan, hum, hiss)
    # and does NOT remove nearby human voices.
    denoise_enabled: bool = True


def _parse_bool_env(name: str, *, default: bool = False) -> bool:
    """Parse a boolean-ish environment variable (case-insensitive).

    When ``default=False`` (the default), recognizes ``"true"/"1"/"yes"/"on"``
    as True and anything else (including unset/empty) as False.
    When ``default=True``, unset/empty resolves to True and only explicit
    ``"false"/"0"/"no"/"off"`` resolves to False.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if default:
        return raw not in ("false", "0", "no", "off")
    return raw in ("true", "1", "yes", "on")


def _parse_csv_env(name: str) -> list[str]:
    """Parse a comma-separated env var into a list of trimmed, non-empty
    strings. Returns an empty list if unset/empty -- callers (currently
    app/model_providers.py's schema) treat an empty catalog as "OpenRouter
    has no selectable models for this capability", not an error.
    """
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _float_env(name: str, default: float) -> float:
    """Parse a positive float from an environment variable. Unset or blank means `default`."""
    raw = os.environ.get(name, "").strip()
    value = float(raw) if raw else default
    if value <= 0:
        raise ValueError(f"{name} must be a positive number of seconds, got {raw!r}")
    return value


def _resolve_engine() -> str:
    """Resolve the effective `engine` value from `ENGINE` and/or the legacy
    `FORCE_OFFLINE`/`FORCE_ONLINE` booleans.

    Precedence: an explicit `ENGINE` env var always wins. If `ENGINE` isn't
    set, fall back to the legacy booleans (`FORCE_OFFLINE=true` ->
    "offline", `FORCE_ONLINE=true` -> "cloud"). If neither is set, default
    to "auto" (the original connectivity-probe behavior).

    Raises:
        RuntimeError: if `ENGINE` is set to an unrecognized value, or if
            both legacy `FORCE_OFFLINE` and `FORCE_ONLINE` are true.
    """
    raw_engine = os.environ.get("ENGINE", "").strip().lower()
    if raw_engine:
        if raw_engine not in VALID_ENGINES:
            raise RuntimeError(
                f"ENGINE must be one of {VALID_ENGINES}, got: {raw_engine!r}"
            )
        return raw_engine

    force_offline = _parse_bool_env("FORCE_OFFLINE")
    force_online = _parse_bool_env("FORCE_ONLINE")
    if force_offline and force_online:
        raise RuntimeError(
            "FORCE_OFFLINE and FORCE_ONLINE cannot both be set to true -- "
            "pick at most one (or neither, to auto-detect), or use ENGINE instead."
        )
    if force_offline:
        return "offline"
    if force_online:
        return "cloud"
    return "auto"


def load_settings() -> Settings:
    """Read configuration from the environment.

    Note: cloud API keys (ANTHROPIC_API_KEY/DEEPGRAM_API_KEY/CARTESIA_API_KEY)
    are deliberately NOT validated here -- they're read as-is (possibly
    empty strings) and only checked for presence in each provider's own
    cloud-service builder (app/providers/), at the point the cloud engine is
    actually selected and about to be built. This lets local-only/oMLX-only
    users run the server with zero cloud keys configured.

    Raises:
        RuntimeError: if `WEBRTC_PORT` isn't a valid integer, or if `ENGINE`
            (or the legacy `FORCE_OFFLINE`/`FORCE_ONLINE` pair) is invalid --
            see `_resolve_engine`.
    """
    try:
        webrtc_port = int(os.environ.get("WEBRTC_PORT", "7860"))
    except ValueError as exc:
        raise RuntimeError(
            f"WEBRTC_PORT must be an integer, got: {os.environ.get('WEBRTC_PORT')!r}"
        ) from exc

    try:
        voxcpm2_cuda_seed = int(os.environ.get("VOXCPM2_CUDA_SEED", "42"))
    except ValueError as exc:
        raise RuntimeError(
            "VOXCPM2_CUDA_SEED must be an integer, got: "
            f"{os.environ.get('VOXCPM2_CUDA_SEED')!r}"
        ) from exc
    try:
        voxcpm2_cuda_cfg_value = float(os.environ.get("VOXCPM2_CUDA_CFG_VALUE", "2.0"))
    except ValueError as exc:
        raise RuntimeError(
            "VOXCPM2_CUDA_CFG_VALUE must be a float, got: "
            f"{os.environ.get('VOXCPM2_CUDA_CFG_VALUE')!r}"
        ) from exc
    try:
        voxcpm2_cuda_inference_timesteps = int(
            os.environ.get("VOXCPM2_CUDA_INFERENCE_TIMESTEPS", "5")
        )
    except ValueError as exc:
        raise RuntimeError(
            "VOXCPM2_CUDA_INFERENCE_TIMESTEPS must be an integer, got: "
            f"{os.environ.get('VOXCPM2_CUDA_INFERENCE_TIMESTEPS')!r}"
        ) from exc

    engine = _resolve_engine()

    return Settings(
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        deepgram_api_key=os.environ.get("DEEPGRAM_API_KEY", ""),
        assemblyai_api_key=os.environ.get("ASSEMBLYAI_API_KEY", ""),
        zhipu_api_key=os.environ.get("GLM_API_KEY", ""),
        cartesia_api_key=os.environ.get("CARTESIA_API_KEY", ""),
        deepseek_api_key=os.environ.get("DEEPSEEK_API_KEY", ""),
        deepseek_text_models=_parse_csv_env("DEEPSEEK_TEXT_MODELS"),
        minimax_api_key=os.environ.get("MINIMAX_API_KEY", ""),
        mimo_api_key=os.environ.get("MIMO_API_KEY", ""),
        webrtc_host=os.environ.get("WEBRTC_HOST", "0.0.0.0"),
        webrtc_port=webrtc_port,
        engine=engine,
        # "manual" is the shipping default: real-time VAD turn-taking proved
        # unusable in noisy environments (ambient noise starts turns, feeds
        # the ASR garbage, and cuts off TTS playback), so the mic button owns
        # utterance boundaries unless TURN_MODE=auto explicitly opts back in.
        turn_mode=(
            os.environ.get("TURN_MODE", "manual").strip().lower()
            if os.environ.get("TURN_MODE", "manual").strip().lower() in ("manual", "auto")
            else "manual"
        ),
        turn_end_silence_secs=_float_env("TURN_END_SILENCE_SECS", 0.5),
        # "small" is a reasonable multilingual faster-whisper model for a Pi
        # 5: noticeably better accuracy than "base"/"tiny" while still
        # CPU-feasible. Tune down to "base"/"tiny" (faster, less accurate) or
        # up to "medium" (slower, more accurate) once tested on real hardware.
        whisper_model=os.environ.get("WHISPER_MODEL", "small"),
        # Ollama's default local server address and OpenAI-compatible API path.
        ollama_base_url=os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
        # A small instruct model realistically capable of running on a Pi 5.
        # The user must `ollama pull` this (or whatever they override it
        # with) themselves -- see README.md.
        ollama_model=os.environ.get("OLLAMA_MODEL", "qwen2.5:1.5b"),
        # Piper voice model identifier (downloaded automatically on first use
        # if not already present in piper_download_dir).
        piper_voice=os.environ.get("PIPER_VOICE", "en_US-lessac-medium"),
        piper_download_dir=os.environ.get("PIPER_DOWNLOAD_DIR", "./models/piper"),
        # oMLX (Mac-only dev engine) -- see app/mlx_services.py. The default
        # base_url/models match a stock oMLX install with its three default
        # models loaded; omlx_api_key has no safe default (it's a per-install
        # secret) and is left empty if unset, only required when engine="omlx".
        omlx_base_url=os.environ.get("OMLX_BASE_URL", "http://127.0.0.1:6789/v1"),
        omlx_api_key=os.environ.get("OMLX_API_KEY", ""),
        omlx_llm_model=os.environ.get("OMLX_LLM_MODEL", "Qwen3.5-4B-MLX-4bit"),
        omlx_stt_model=os.environ.get("OMLX_STT_MODEL", "Qwen3-ASR-1.7B-8bit"),
        omlx_tts_model=os.environ.get("OMLX_TTS_MODEL", "VoxCPM2-8bit"),
        # Agent-runtime sidecar bridge (see app/realtime/event_bridge.py).
        # Default matches the sidecar's own default listen address/path.
        agent_runtime_url=os.environ.get("AGENT_RUNTIME_URL", "ws://127.0.0.1:7861/events"),
        # OpenRouter (cloud provider) -- see app/openrouter_services.py and
        # app/model_providers.py. No safe default for the API key (a
        # per-account secret, left empty if unset); the three catalogs
        # default to empty lists if their env vars are unset.
        openrouter_api_key=os.environ.get("OPENROUTER_API_KEY", ""),
        openrouter_text_models=_parse_csv_env("OPENROUTER_TEXT_MODELS"),
        openrouter_tts_models=_parse_csv_env("OPENROUTER_TTS_MODELS"),
        openrouter_asr_models=_parse_csv_env("OPENROUTER_ASR_MODELS"),
        voxcpm2_cuda_base_url=os.environ.get(
            "VOXCPM2_CUDA_BASE_URL", "http://192.168.2.128:8765"
        ).rstrip("/"),
        voxcpm2_cuda_seed=voxcpm2_cuda_seed,
        voxcpm2_cuda_cfg_value=voxcpm2_cuda_cfg_value,
        voxcpm2_cuda_inference_timesteps=voxcpm2_cuda_inference_timesteps,
        voxcpm2_cuda_voice_design=os.environ.get(
            "VOXCPM2_CUDA_VOICE_DESIGN",
            "一位沉稳的男性，声音清晰自然，音色稳定",
        ).strip(),
        device_token=os.environ.get("SISYPHUS_DEVICE_TOKEN", "").strip(),
        tts_provider_priority=tuple(_parse_csv_env("TTS_PROVIDER_PRIORITY")),
        asr_provider_priority=tuple(_parse_csv_env("ASR_PROVIDER_PRIORITY")),
        model_gateway_url=os.environ.get("MODEL_GATEWAY_URL", "http://127.0.0.1:7862").strip().rstrip("/"),
        model_gateway_enabled=os.environ.get("MODEL_GATEWAY_ENABLED", "true").strip().lower()
        not in ("0", "false", "no", "off"),
        model_routing_profile=os.environ.get("MODEL_ROUTING_PROFILE", "zh-en-mixed").strip()
        or "zh-en-mixed",
        denoise_enabled=_parse_bool_env("DENOISE_ENABLED", default=True),
    )
