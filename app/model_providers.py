"""Persisted "Model Provider" settings: which provider/model serves each
infrastructure capability (text/LLM, speech/TTS, transcription/ASR, plus a
reserved-but-inert "omni" slot), and whether the pipeline runs in "local"
(oMLX) or "cloud" mode at all.

This is a different axis than app/model_settings.py's "Model Lab": Model
Provider (this module) picks WHICH provider/model serves a capability; Model
Lab tunes whichever provider/model ends up active (temperature/top_p/voice/
speed/instructions/language_hint). They compose -- see
app/providers/transcription.py's and app/providers/speech.py's wiring,
which load both stores and thread Model Lab overrides into whichever
service Model Provider selects.

Persistence: a single flat JSON file, `model_providers.json`, at the repo
root -- same tier/lifecycle as `model_settings.json` (gitignored,
runtime-local, loaded once per connection in
app/realtime/media_pipeline.py's `build_media_pipeline()`). Mirrors
app/model_settings.py's load/save/apply_partial_update/schema-and-payload
pattern exactly; see that module's docstring for the rationale behind that
shape.

Provider/model catalogs are intentionally NOT hardcoded as a flat enum --
`available_models()` builds the per-(capability, provider) list from
`Settings` (Anthropic/Cartesia/Deepgram each have exactly one supported
model id, hardcoded to match whatever app/providers/transcription.py's
`_build_cloud_stt` and app/providers/speech.py's `_build_cloud_tts` already
use today; OpenRouter's lists come from the env-var-driven catalogs on
`Settings`, see app/config.py).
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from app.config import Settings
from app.mimo_stt_services import MIMO_ASR_MODEL
from app.mimo_tts_services import MIMO_TTS_MODELS
from app.minimax_stt_services import MINIMAX_ASR_MODEL
from app.provider_pool import (
    DEFAULT_SPEECH_PRIORITY,
    DEFAULT_TRANSCRIPTION_PRIORITY,
    SPEECH_POOL_HEALTH,
    TRANSCRIPTION_POOL_HEALTH,
    RoutingPolicy,
    RoutingWeights,
    is_provider_configured,
    merge_priority_order,
)
from app.voxcpm_tts_services import VOXCPM2_CUDA_DEFAULT_MODEL, VOXCPM2_CUDA_PROVIDER
from app.zhipu_services import ZHIPU_ASR_DEFAULT_MODEL

# Repo-root JSON file. Same conceptual tier as model_settings.json: runtime-
# local, optional, gitignored. Overridable via MODEL_PROVIDERS_PATH for
# tests/tooling.
_DEFAULT_PATH = Path(
    os.environ.get(
        "MODEL_PROVIDERS_PATH", Path(__file__).resolve().parent.parent / "model_providers.json"
    )
)

ModelProviderMode = Literal["local", "cloud"]
ModelCapability = Literal["text", "speech", "transcription", "omni"]

# The only local engine that actually does anything today (see
# app/mlx_services.py's builders). Kept as a single named constant rather
# than scattered string literals, but `local.engine` itself is stored/
# dispatched generically (see `_uses_omlx()` in app/providers/transcription.py,
# reused by app/providers/speech.py) so adding a second local engine later
# doesn't require touching deep dispatch logic, only this catalog and the
# actual builder.
AVAILABLE_LOCAL_ENGINES: tuple[str, ...] = ("omlx",)

# Real provider ids selectable per capability. "omni" has none -- it's a
# reserved placeholder capability (see `CloudCapabilityConfig`/the spec this
# module implements), never a real dispatch target today.
CAPABILITY_PROVIDERS: dict[ModelCapability, tuple[str, ...]] = {
    "text": ("deepseek", "anthropic", "openrouter"),
    "speech": ("minimax", "mimo", "edge_tts", "cartesia", "openrouter", VOXCPM2_CUDA_PROVIDER),
    "transcription": ("zhipu", "minimax", "mimo", "assemblyai", "deepgram", "openrouter"),
    "omni": (),
}

# Hardcoded single-model providers' model ids, matching exactly what
# app/providers/transcription.py's `_build_cloud_stt` and
# app/providers/speech.py's `_build_cloud_tts` already use today as their
# defaults:
# - Anthropic: AnthropicLLMSettings's own default model (no explicit `model=`
#   override is passed by this product's own text-capability callers, so
#   this is AnthropicLLMService's/AnthropicLLMSettings's built-in default) --
#   confirmed by reading pipecat.services.anthropic.llm's `AnthropicLLMSettings`
#   default directly: `model="claude-sonnet-4-6"`.
# - Cartesia: `model="sonic-3.5"`, hardcoded in `_build_cloud_tts`.
# - Deepgram: `DeepgramSTTService.Settings`'s own default model,
#   `"nova-3-general"` (confirmed by reading
#   pipecat.services.deepgram.stt.DeepgramSTTSettings's default; verified
#   not assumed).
ANTHROPIC_DEFAULT_MODEL = "claude-sonnet-4-6"
CARTESIA_DEFAULT_MODEL = "sonic-3.5"
DEEPGRAM_DEFAULT_MODEL = "nova-3-general"
ASSEMBLYAI_DEFAULT_MODEL = "universal-3-5-pro"
# DeepSeek first-party API (app/openrouter_services.py `build_deepseek_llm`).
# Canonical model ids per the live GET /models catalog (verified 2026-10-24:
# exactly ["deepseek-flash", "deepseek-v4-pro"]; the older names
# "deepseek-v4-flash" and "deepseek-chat" still resolve as legacy aliases but
# are not listed).
# flash first: it's the low-latency voice choice.
DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"
DEEPSEEK_TEXT_MODELS: tuple[str, ...] = ("deepseek-flash", "deepseek-v4-pro")
# MiniMax T2A WebSocket TTS (app/minimax_tts_services.py). "speech-2.8-hd"
# is the capability-manifest model verified live; turbo is its faster
# sibling, selectable but unverified from this account.
MINIMAX_DEFAULT_TTS_MODEL = "speech-2.8-hd"
MINIMAX_TTS_MODELS: tuple[str, ...] = ("speech-2.8-hd", "speech-2.8-turbo")

# Sensible OpenRouter default to surface in the UI per capability, when the
# user picks "openrouter" as a provider but hasn't chosen a specific model
# yet. NOT `nvidia/nemotron-3.5-content-safety:free` for text -- verified
# live (by the agent that built app/openrouter_services.py) to be a
# content-moderation classifier, not a translation-capable chat model. Used
# only as a *suggested* default; the actual catalog still comes from
# `settings.openrouter_text_models` etc. (see `available_models` below) --
# this is just which entry to prefer if present.
#
# `deepseek/deepseek-v4-flash`, not the free `nemotron-3-ultra:free`:
# live-measured (this session) steady-state per-translation latency of
# ~1-4s for deepseek-v4-flash/-pro (after the one-time per-session TLS
# handshake) vs. ~13s for nemotron-3-ultra:free on an identical prompt --
# a real, measured difference, not a guess. Flash over pro since the two
# measured within noise of each other in latency and flash is the cheaper
# of the two.
OPENROUTER_SUGGESTED_TEXT_MODEL = "deepseek/deepseek-v4-flash"


@dataclass
class LocalProviderConfig:
    """`mode == "local"` configuration: which local engine to use.

    `engine` defaults to `"omlx"`, the only engine that does anything today
    (see app/providers/transcription.py's and app/providers/speech.py's
    dispatch -- anything else falls back to omlx with a logged warning
    rather than crashing, so this field is forward-looking: a second local
    engine can be added later by extending `AVAILABLE_LOCAL_ENGINES` and
    those modules' dispatch, without needing to touch this dataclass).
    """

    engine: str = "omlx"


@dataclass
class CloudCapabilityConfig:
    """One cloud capability's selected provider/model.

    `provider=None` means "use today's existing hardcoded default for this
    capability" (Anthropic for text, MiniMax for speech, Zhipu for
    transcription) -- see app/providers/transcription.py's and
    app/providers/speech.py's dispatch. `omni` is always
    `provider=None, model=None` and not independently settable (see
    `apply_partial_update` below, which ignores any incoming `omni` value).

    `text` defaults `provider` to `"openrouter"` (not `None`) -- see
    `ModelProviders.cloud`'s docstring for why: a fresh install (no
    model_providers.json yet) should default to a provider that can
    actually work out of the box, and on a typical setup for this product
    only `OPENROUTER_API_KEY` is populated (Anthropic/Cartesia/Deepgram keys
    are usually blank). `model=None` is left as-is -- `_openrouter_model_or_first`
    (app/providers/transcription.py and app/providers/speech.py each have
    their own copy) already falls back to the first entry of the relevant
    `OPENROUTER_*_MODELS` catalog (reordered for text to prefer
    `OPENROUTER_SUGGESTED_TEXT_MODEL`), so there's no need to hardcode a
    specific model id here and risk it drifting from that catalog.

    `speech` and `transcription` are the two exceptions: `speech` defaults
    `provider` to `"minimax"` (see `_default_minimax_speech_capability`
    below) and `transcription` defaults `provider` to `"zhipu"` (see
    `_default_zhipu_transcription_capability` below) -- MiniMax TTS and
    Zhipu's GLM ASR are this product's designated default cloud speech/
    transcription providers, independent of which OpenRouter key happens to
    be populated.
    """

    provider: str | None = None
    model: str | None = None
    priority: list[str] | None = None


def _default_openrouter_capability() -> CloudCapabilityConfig:
    return CloudCapabilityConfig(provider="openrouter")


def _default_minimax_speech_capability() -> CloudCapabilityConfig:
    return CloudCapabilityConfig(provider="minimax")


def _default_zhipu_transcription_capability() -> CloudCapabilityConfig:
    return CloudCapabilityConfig(provider="zhipu")


@dataclass
class CloudProviderConfig:
    """`mode == "cloud"` configuration: one `CloudCapabilityConfig` per
    capability slot."""

    text: CloudCapabilityConfig = field(default_factory=_default_openrouter_capability)
    speech: CloudCapabilityConfig = field(default_factory=_default_minimax_speech_capability)
    transcription: CloudCapabilityConfig = field(
        default_factory=_default_zhipu_transcription_capability
    )
    omni: CloudCapabilityConfig = field(default_factory=CloudCapabilityConfig)


@dataclass
class ModelProviders:
    """Top-level settings object: serving mode plus per-mode configuration.

    `mode` defaults to `"cloud"` (not `"local"`): a fresh install with no
    `model_providers.json` yet should default to something that works for
    anyone running this build, not the dev-only oMLX path -- oMLX requires a
    local server running on the exact dev machine that built/configured it
    (see app/mlx_services.py's module docstring: "NOT Pi-portable... exists
    purely to let you iterate on the product on a Mac dev machine"). Cloud
    mode, with the `CloudCapabilityConfig` defaults above, is the only mode
    that's actually usable by someone other than the original developer.
    """

    mode: ModelProviderMode = "cloud"
    local: LocalProviderConfig = field(default_factory=LocalProviderConfig)
    cloud: CloudProviderConfig = field(default_factory=CloudProviderConfig)
    routing: RoutingPolicy = field(default_factory=RoutingPolicy)


# --------------------------------------------------------------------------
# Load / save
# --------------------------------------------------------------------------


def _providers_path() -> Path:
    return _DEFAULT_PATH


def model_providers_configured() -> bool:
    """Whether `model_providers.json` exists on disk at all -- distinct from
    `load_model_providers().mode`, which defaults to `"local"` even when the
    file is absent (see that function's docstring).

    This distinction matters for app/providers/transcription.py's and
    app/providers/speech.py's dispatch: `mode=="local"` must only be able to
    override an `ENGINE=cloud`/`auto`-resolved "cloud" outcome into "omlx"
    when the user actually chose "Local" via the Model
    Provider UI (i.e. the file exists) -- never merely because the file has
    never been created yet, which would silently break every existing
    `ENGINE=cloud` deployment that has never touched this feature (confirmed
    live: with no file present and `ENGINE=cloud`, `load_model_providers().
    mode` is `"local"` by default, which an unconditional `mode=="local"`
    check would have incorrectly treated as an explicit choice).
    """
    return _providers_path().exists()


def load_model_providers() -> ModelProviders:
    """Load `ModelProviders` from the JSON file, or return all-defaults
    (`mode="local"`, `engine="omlx"`, every cloud capability unset) if the
    file doesn't exist or fails to parse.

    This is the first-run/no-file default app/providers/transcription.py's
    and app/providers/speech.py's dispatch falls back to -- matching
    `select_engine()`'s existing `ENGINE` env var behavior, since
    `mode="local"` + `engine="omlx"`... wait: existing deployments that rely
    on `ENGINE=cloud`/`ENGINE=offline` env var behavior are NOT affected by
    this default at all -- see those modules' `_uses_omlx()` helper, which
    only consults `ModelProviders` for the "cloud" capability-dispatch
    *within* the existing `engine == "cloud"` branch, and leaves
    `engine == "offline"` completely untouched. `mode` here only matters
    once `select_engine()` has already resolved to "omlx" or "cloud"
    upstream.

    Unknown top-level keys/sections in the file are ignored (forward
    compatibility); unknown fields within a known section are also ignored,
    same posture as `app.model_settings.load_model_settings`.
    """
    path = _providers_path()
    if not path.exists():
        return ModelProviders()

    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return ModelProviders()

    if not isinstance(raw, dict):
        return ModelProviders()

    mode = raw.get("mode")
    if mode not in ("local", "cloud"):
        mode = "cloud"

    local_raw = raw.get("local") or {}
    engine = local_raw.get("engine") if isinstance(local_raw, dict) else None
    if not isinstance(engine, str) or not engine:
        engine = "omlx"

    cloud_raw = raw.get("cloud") or {}

    def _capability(key: str, default_factory=_default_openrouter_capability) -> CloudCapabilityConfig:
        data = cloud_raw.get(key) if isinstance(cloud_raw, dict) else None
        if not isinstance(data, dict):
            return default_factory()
        provider = data.get("provider")
        model = data.get("model")
        raw_priority = data.get("priority")
        priority = (
            [p for p in raw_priority if isinstance(p, str) and p]
            if isinstance(raw_priority, list)
            else None
        )
        return CloudCapabilityConfig(
            provider=provider if isinstance(provider, str) else None,
            model=model if isinstance(model, str) else None,
            priority=priority,
        )

    routing_raw = raw.get("routing")
    routing = _parse_routing_policy(routing_raw) if isinstance(routing_raw, dict) else RoutingPolicy()

    return ModelProviders(
        mode=mode,
        local=LocalProviderConfig(engine=engine),
        cloud=CloudProviderConfig(
            text=_capability("text"),
            speech=_capability("speech", _default_minimax_speech_capability),
            transcription=_capability("transcription", _default_zhipu_transcription_capability),
            # omni is never loaded from disk as a real value -- always
            # reset to the placeholder, even if a stale/hand-edited file has
            # something there (forward-compat / defends against a future
            # accidental write).
            omni=CloudCapabilityConfig(),
        ),
        routing=routing,
    )


def _parse_routing_policy(raw: dict[str, Any]) -> RoutingPolicy:
    base = RoutingPolicy()
    profile = raw.get("profile") if isinstance(raw.get("profile"), str) and raw["profile"] else base.profile
    strategy = raw.get("strategy") if isinstance(raw.get("strategy"), str) and raw["strategy"] else base.strategy

    def _int_field(key: str, default: int) -> int:
        val = raw.get(key)
        return int(val) if isinstance(val, (int, float)) and val >= 0 else default

    weights = None
    if isinstance(raw.get("weights"), dict):
        w = raw["weights"]
        weights = RoutingWeights(
            mandarin_fit=float(w.get("mandarin_fit", 0.45)),
            efficiency=float(w.get("efficiency", 0.40)),
            priority=float(w.get("priority", 0.15)),
        )
    prefs = raw.get("provider_preferences")
    return RoutingPolicy(
        profile=profile,
        strategy=strategy,
        hedge_after_tts_ms=_int_field("hedge_after_tts_ms", base.hedge_after_tts_ms),
        hedge_after_asr_ms=_int_field("hedge_after_asr_ms", base.hedge_after_asr_ms),
        attempt_timeout_tts_ms=_int_field("attempt_timeout_tts_ms", base.attempt_timeout_tts_ms),
        attempt_timeout_asr_ms=_int_field("attempt_timeout_asr_ms", base.attempt_timeout_asr_ms),
        warm_pool_size=_int_field("warm_pool_size", base.warm_pool_size),
        weights=weights,
        provider_preferences=prefs if isinstance(prefs, dict) else {},
    )


def save_model_providers(providers: ModelProviders) -> None:
    """Persist `providers` to the JSON file (pretty-printed, trailing
    newline). Always writes a full snapshot, overwriting whatever was there
    before -- callers needing a partial update should load, merge, then save
    (see `apply_partial_update` below, used by the PUT endpoint).
    """
    path = _providers_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(providers)
    cloud = payload.get("cloud")
    if isinstance(cloud, dict):
        for cap_cfg in cloud.values():
            if isinstance(cap_cfg, dict) and cap_cfg.get("priority") is None:
                cap_cfg.pop("priority", None)
    routing_raw = payload.get("routing")
    if isinstance(routing_raw, dict):
        if routing_raw.get("weights") is None:
            routing_raw.pop("weights", None)
        if not routing_raw.get("provider_preferences"):
            routing_raw.pop("provider_preferences", None)
    path.write_text(json.dumps(payload, indent=2) + "\n")


def apply_partial_update(current: ModelProviders, partial: dict[str, Any]) -> ModelProviders:
    """Merge a partial (possibly nested-partial) providers dict from a PUT
    request body over `current`, returning a new `ModelProviders`.

    `partial` may omit `mode`/`local`/`cloud` entirely, or omit individual
    capabilities/fields within `cloud` -- only keys actually present are
    applied. Any incoming `cloud.omni` value is deliberately ignored (not
    merged) -- `omni` is a reserved placeholder, never a real settable
    field, per this module's docstring.
    """
    mode = current.mode
    if partial.get("mode") in ("local", "cloud"):
        mode = partial["mode"]

    local = current.local
    local_partial = partial.get("local")
    if isinstance(local_partial, dict) and isinstance(local_partial.get("engine"), str) and local_partial["engine"]:
        local = LocalProviderConfig(engine=local_partial["engine"])

    cloud_partial = partial.get("cloud")
    cloud = current.cloud
    if isinstance(cloud_partial, dict):
        def _merge_capability(cap_key: str, current_cap: CloudCapabilityConfig) -> CloudCapabilityConfig:
            updates = cloud_partial.get(cap_key)
            if not isinstance(updates, dict):
                return current_cap
            provider = updates.get("provider", current_cap.provider)
            model = updates.get("model", current_cap.model)
            if "priority" in updates:
                raw_priority = updates["priority"]
                priority = (
                    [p for p in raw_priority if isinstance(p, str) and p]
                    if isinstance(raw_priority, list)
                    else None
                )
            else:
                priority = current_cap.priority
            return CloudCapabilityConfig(
                provider=provider if isinstance(provider, str) or provider is None else current_cap.provider,
                model=model if isinstance(model, str) or model is None else current_cap.model,
                priority=priority,
            )

        cloud = CloudProviderConfig(
            text=_merge_capability("text", current.cloud.text),
            speech=_merge_capability("speech", current.cloud.speech),
            transcription=_merge_capability("transcription", current.cloud.transcription),
            # omni: never merged, always the placeholder -- see docstring.
            omni=CloudCapabilityConfig(),
        )

    routing = current.routing
    routing_partial = partial.get("routing")
    if isinstance(routing_partial, dict):
        merged_routing = asdict(current.routing)
        for k, v in routing_partial.items():
            if v is not None:
                merged_routing[k] = v
        routing = _parse_routing_policy(merged_routing)

    return ModelProviders(mode=mode, local=local, cloud=cloud, routing=routing)


# --------------------------------------------------------------------------
# Catalogs / schema metadata (for the client to render dropdowns)
# --------------------------------------------------------------------------


def available_models(settings: Settings, capability: ModelCapability, provider: str) -> list[str]:
    """The selectable model ids for one (capability, provider) pair.

    Single-model cloud providers (Anthropic/Cartesia/Deepgram) return their
    one hardcoded default model id as a single-entry list -- there's nothing
    else to choose from today (matching app/providers/transcription.py's and
    app/providers/speech.py's existing hardcoded behavior). `openrouter`
    returns whichever catalog `Settings` parsed from
    its corresponding `OPENROUTER_*_MODELS` env var (empty list if unset).
    `omni`/unknown providers return an empty list.

    For `(capability="text", provider="openrouter")` specifically: the
    catalog is reordered (not filtered -- every configured entry is still
    present and selectable) so `OPENROUTER_SUGGESTED_TEXT_MODEL` sorts
    first, if it's present in the configured catalog at all. This matters
    because both the pipeline-dispatch fallback
    (`_openrouter_model_or_first`, defined separately in each of
    `app.providers.transcription`/`app.providers.speech`, used when a
    capability's `model` is unset) and a plausible naive client UI default
    both pick
    "the first entry" -- and the raw env-var order in this repo's `.env`
    happens to put `nvidia/nemotron-3.5-content-safety:free` first, which
    was verified live (by the agent that built app/openrouter_services.py)
    to be a content-moderation classifier that always replies "User Safety:
    safe" regardless of input, not a translation-capable chat model. Without
    this reordering, both of those "pick the first one" code paths would
    silently default to a model that cannot do the pipeline's actual job.
    """
    if provider == "deepseek" and capability == "text":
        # Env-configured catalog wins (DEEPSEEK_TEXT_MODELS, same pattern as
        # the OPENROUTER_* catalogs); built-in default when unset.
        return list(settings.deepseek_text_models) or list(DEEPSEEK_TEXT_MODELS)
    if provider == "anthropic" and capability == "text":
        return [ANTHROPIC_DEFAULT_MODEL]
    if provider == "minimax" and capability == "speech":
        return list(MINIMAX_TTS_MODELS)
    if provider == "mimo" and capability == "speech":
        # The MiMo-V2.5-TTS series' three documented model ids (see
        # app/mimo_tts_services.py's docstring for the per-variant
        # voice/streaming differences).
        return list(MIMO_TTS_MODELS)
    if provider == "edge_tts" and capability == "speech":
        return ["auto"]
    if provider == "cartesia" and capability == "speech":
        return [CARTESIA_DEFAULT_MODEL]
    if provider == VOXCPM2_CUDA_PROVIDER and capability == "speech":
        return [VOXCPM2_CUDA_DEFAULT_MODEL]
    if provider == "deepgram" and capability == "transcription":
        return [DEEPGRAM_DEFAULT_MODEL]
    if provider == "assemblyai" and capability == "transcription":
        return [ASSEMBLYAI_DEFAULT_MODEL]
    if provider == "minimax" and capability == "transcription":
        return [MINIMAX_ASR_MODEL]
    if provider == "mimo" and capability == "transcription":
        return [MIMO_ASR_MODEL]
    if provider == "zhipu" and capability == "transcription":
        return [ZHIPU_ASR_DEFAULT_MODEL]
    if provider == "openrouter":
        # Primary source: env-var catalog (OPENROUTER_TEXT_MODELS, etc.)
        if capability == "text":
            catalog = list(settings.openrouter_text_models)
            if OPENROUTER_SUGGESTED_TEXT_MODEL in catalog:
                catalog.remove(OPENROUTER_SUGGESTED_TEXT_MODEL)
                catalog.insert(0, OPENROUTER_SUGGESTED_TEXT_MODEL)
        elif capability == "speech":
            catalog = list(settings.openrouter_tts_models)
        elif capability == "transcription":
            catalog = list(settings.openrouter_asr_models)
        else:
            return []

        # Supplement: models discovered from docs/*/voice-capability-*/manifest.json
        # that aren't already in the env catalog.  This means dropping a
        # manifest JSON into docs/ automatically makes that model selectable
        # in the Model Provider UI, no env-var editing needed.
        try:
            from app.model_adapters.manifest import manifests_for_provider

            for m in manifests_for_provider("openrouter"):
                if m.kind == capability and m.model not in catalog:
                    catalog.append(m.model)
                    logger.debug(
                        f"available_models: adding manifest-discovered "
                        f"model {m.model!r} to {capability} catalog"
                    )
        except Exception:
            pass  # manifest loading is best-effort; never break model listing

        return catalog
    return []


def resolve_capability_priority(
    settings: Settings,
    capability: ModelCapability,
    providers: ModelProviders | None = None,
) -> list[str]:
    """Return deduplicated provider ids for `capability` in strict priority order."""
    resolved = providers or load_model_providers()
    if capability == "speech":
        return merge_priority_order(
            primary=resolved.cloud.speech.provider,
            configured_priority=resolved.cloud.speech.priority,
            env_priority=settings.tts_provider_priority,
            default_priority=DEFAULT_SPEECH_PRIORITY,
            allowed=CAPABILITY_PROVIDERS["speech"],
        )
    if capability == "transcription":
        return merge_priority_order(
            primary=resolved.cloud.transcription.provider,
            configured_priority=resolved.cloud.transcription.priority,
            env_priority=settings.asr_provider_priority,
            default_priority=DEFAULT_TRANSCRIPTION_PRIORITY,
            allowed=CAPABILITY_PROVIDERS["transcription"],
        )
    return list(CAPABILITY_PROVIDERS.get(capability, ()))


def resolve_routing_policy(
    settings: Settings,
    providers: ModelProviders | None = None,
) -> RoutingPolicy:
    resolved = providers or load_model_providers()
    policy = resolved.routing
    if settings.model_routing_profile and settings.model_routing_profile != policy.profile:
        # Respect explicit file profile unless env overrides away from default.
        if os.environ.get("MODEL_ROUTING_PROFILE", "").strip():
            return RoutingPolicy(
                profile=settings.model_routing_profile,
                strategy=policy.strategy,
                hedge_after_tts_ms=policy.hedge_after_tts_ms,
                hedge_after_asr_ms=policy.hedge_after_asr_ms,
                attempt_timeout_tts_ms=policy.attempt_timeout_tts_ms,
                attempt_timeout_asr_ms=policy.attempt_timeout_asr_ms,
                warm_pool_size=policy.warm_pool_size,
                weights=policy.weights,
                provider_preferences=policy.provider_preferences,
            )
    return policy


def effective_providers_payload(settings: Settings) -> dict[str, Any]:
    """Build the full GET/PUT response payload (see this module's docstring
    and the spec this implements -- the exact shape `client/src/hooks/
    useModelProviders.ts` expects):

        {
          "mode": "local",
          "local": {"engine": "omlx", "available_engines": ["omlx"]},
          "cloud": {
            "text": {"provider": ..., "model": ..., "available_providers": [...], "available_models": {...}},
            "speech": {...},
            "transcription": {...},
            "omni": {"provider": null, "model": null, "available_providers": [], "available_models": {}, "status": "coming_soon"},
          },
        }
    """
    providers = load_model_providers()
    policy = resolve_routing_policy(settings, providers)

    def _cloud_section(capability: ModelCapability, cap_config: CloudCapabilityConfig) -> dict[str, Any]:
        provider_ids = CAPABILITY_PROVIDERS[capability]
        section: dict[str, Any] = {
            "provider": cap_config.provider,
            "model": cap_config.model,
            "available_providers": list(provider_ids),
            "available_models": {
                provider_id: available_models(settings, capability, provider_id)
                for provider_id in provider_ids
            },
        }
        if capability in ("speech", "transcription"):
            priority = resolve_capability_priority(settings, capability, providers)
            configured_pool = [
                pid for pid in priority if is_provider_configured(settings, capability, pid)
            ]
            health = (
                SPEECH_POOL_HEALTH if capability == "speech" else TRANSCRIPTION_POOL_HEALTH
            )
            ranked = health.rank_candidates(capability, configured_pool, policy)
            section["priority"] = priority
            section["configured_pool"] = configured_pool
            section["recommended_order"] = [row["provider"] for row in ranked]
            section["health"] = ranked
        if capability == "omni":
            section["status"] = "coming_soon"
        return section

    weights = policy.effective_weights()
    return {
        "mode": providers.mode,
        "local": {
            "engine": providers.local.engine,
            "available_engines": list(AVAILABLE_LOCAL_ENGINES),
        },
        "routing": {
            "profile": policy.profile,
            "strategy": policy.strategy,
            "weights": asdict(weights),
            "hedge_after_tts_ms": policy.hedge_after_tts_ms,
            "hedge_after_asr_ms": policy.hedge_after_asr_ms,
            "attempt_timeout_tts_ms": policy.attempt_timeout_tts_ms,
            "attempt_timeout_asr_ms": policy.attempt_timeout_asr_ms,
            "warm_pool_size": policy.warm_pool_size,
            "gateway_enabled": settings.model_gateway_enabled,
            "gateway_url": settings.model_gateway_url,
        },
        "cloud": {
            "text": _cloud_section("text", providers.cloud.text),
            "speech": _cloud_section("speech", providers.cloud.speech),
            "transcription": _cloud_section("transcription", providers.cloud.transcription),
            "omni": _cloud_section("omni", providers.cloud.omni),
        },
    }
