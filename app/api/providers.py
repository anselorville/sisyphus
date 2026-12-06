"""Model provider pool configuration and voice-capability manifest import routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.capability_import import CapabilityImportError, import_capability_manifest
from app.config import load_settings
from app.gateway_client import fetch_gateway_pool_status, reload_gateway_pool
from app.model_providers import (
    apply_partial_update as apply_providers_partial_update,
    effective_providers_payload,
    load_model_providers,
    save_model_providers,
)

router = APIRouter()


@router.get("/api/model-providers")
async def get_model_providers() -> dict:
    """Return the current effective Model Provider configuration and gateway status."""
    settings = load_settings()
    payload = effective_providers_payload(settings)
    if settings.model_gateway_enabled and settings.model_gateway_url:
        gw_status = await fetch_gateway_pool_status(settings.model_gateway_url)
        if gw_status is not None:
            payload["gateway"] = gw_status
    return payload


@router.put("/api/model-providers")
async def put_model_providers(request: dict) -> dict:
    """Merge a partial Model Provider update, persist it, and reload Rust model-gateway."""
    settings = load_settings()
    current = load_model_providers()
    updated = apply_providers_partial_update(current, request)
    save_model_providers(updated)
    if settings.model_gateway_enabled and settings.model_gateway_url:
        await reload_gateway_pool(settings.model_gateway_url)
    return await get_model_providers()


@router.post("/api/model-providers/import-capability")
async def post_import_capability(request: dict) -> dict:
    """Import a voice-agent-lab capability manifest (v1) and reload Rust model-gateway."""
    settings = load_settings()
    try:
        result = import_capability_manifest(request, settings)
    except CapabilityImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if settings.model_gateway_enabled and settings.model_gateway_url:
        reloaded = await reload_gateway_pool(settings.model_gateway_url)
        result["gateway_reloaded"] = reloaded
    else:
        result["gateway_reloaded"] = False
    return result
