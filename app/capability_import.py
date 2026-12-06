"""Import voice-agent-lab capability manifests into Sisyphus provider/settings stores.

Implements `docs/spec/voice-capability-contract.md` (schema_version=1).
"""

from __future__ import annotations

import os
from typing import Any

from app.config import Settings
from app.model_providers import (
    CAPABILITY_PROVIDERS,
    ModelCapability,
    apply_partial_update,
    effective_providers_payload,
    load_model_providers,
    resolve_capability_priority,
    save_model_providers,
)
from app.model_settings import (
    apply_partial_update as apply_settings_update,
    load_model_settings,
    save_model_settings,
)
from app.provider_pool import is_provider_configured


class CapabilityImportError(ValueError):
    """Raised when an incoming capability manifest fails contract validation."""


_KIND_TO_CAPABILITY: dict[str, ModelCapability] = {
    "tts": "speech",
    "asr": "transcription",
}


def _extract_applied_parameters(kind: str, raw_params: Any) -> dict[str, Any]:
    if not isinstance(raw_params, dict):
        return {}
    applied: dict[str, Any] = {}
    if kind == "tts":
        voice = raw_params.get("voice_id") or raw_params.get("voice")
        if isinstance(voice, str) and voice.strip():
            applied["voice"] = voice.strip()
        speed = raw_params.get("speed")
        if isinstance(speed, (int, float)) and not isinstance(speed, bool):
            applied["speed"] = float(speed)
        instructions = raw_params.get("instructions")
        if isinstance(instructions, str) and instructions.strip():
            applied["instructions_template"] = instructions.strip()
    elif kind == "asr":
        language = raw_params.get("language")
        if isinstance(language, str) and language.strip():
            applied["language_hint"] = language.strip()
    return applied


def import_capability_manifest(manifest: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Validate a voice-capability v1 manifest and promote it into Sisyphus config."""
    if not isinstance(manifest, dict):
        raise CapabilityImportError("Capability manifest must be a JSON object.")

    schema_version = manifest.get("schema_version")
    if schema_version != 1 or isinstance(schema_version, bool):
        raise CapabilityImportError(f"Unsupported manifest schema_version: {schema_version!r} (expected 1).")

    raw_kind = manifest.get("kind")
    if not isinstance(raw_kind, str) or raw_kind not in _KIND_TO_CAPABILITY:
        raise CapabilityImportError(f"Unsupported manifest kind: {raw_kind!r} (expected 'tts' or 'asr').")
    capability = _KIND_TO_CAPABILITY[raw_kind]

    provider = manifest.get("provider")
    allowed = CAPABILITY_PROVIDERS[capability]
    if not isinstance(provider, str) or not provider.strip():
        raise CapabilityImportError("Manifest 'provider' must be a non-empty string.")
    provider = provider.strip()
    if provider not in allowed:
        raise CapabilityImportError(
            f"Unsupported {capability} provider '{provider}'; expected one of: {', '.join(allowed)}."
        )

    model = manifest.get("model")
    if not isinstance(model, str) or not model.strip():
        raise CapabilityImportError("Manifest 'model' must be a non-empty string.")
    model = model.strip()

    current = load_model_providers()
    existing_priority = resolve_capability_priority(settings, capability, current)
    promoted_priority = [provider] + [p for p in existing_priority if p != provider]

    updated_providers = apply_partial_update(
        current,
        {
            "cloud": {
                capability: {
                    "provider": provider,
                    "model": model,
                    "priority": promoted_priority,
                }
            }
        },
    )
    save_model_providers(updated_providers)

    applied_params = _extract_applied_parameters(raw_kind, manifest.get("parameters"))
    if applied_params:
        adapter_id = f"cloud:{capability}"
        current_settings = load_model_settings()
        updated_settings = apply_settings_update(current_settings, {adapter_id: applied_params})
        save_model_settings(updated_settings)

    api_key_env = manifest.get("api_key_env")
    env_var = api_key_env.strip() if isinstance(api_key_env, str) and api_key_env.strip() else None
    key_configured = is_provider_configured(settings, capability, provider) or bool(
        env_var and os.environ.get(env_var, "").strip()
    )

    return {
        "ok": True,
        "capability": capability,
        "provider": provider,
        "model": model,
        "adapter_id": manifest.get("adapter_id"),
        "api_key_env": env_var,
        "api_key_configured": key_configured,
        "applied_parameters": applied_params,
        "providers": effective_providers_payload(settings),
    }
