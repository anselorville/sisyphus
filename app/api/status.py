"""Status, local oMLX lifecycle, and /debug snapshot routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import FileResponse
from loguru import logger

from app.config import Settings, load_settings
from app.debug_hub import HUB
from app.gateway_client import fetch_gateway_pool_status
from app.realtime.session_ledger import SESSION_LEDGER
from app.providers import (
    select_engine,
    stt_priority_order,
    stt_provider_name,
    tts_priority_order,
    tts_provider_name,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

router = APIRouter()

_app_ref: FastAPI | None = None
_startup_settings: Settings = load_settings()
_resolved_engine: str = select_engine(_startup_settings)
_active_pcs: dict[str, Any] = {}


def configure_status_router(
    app: FastAPI,
    *,
    startup_settings: Settings,
    resolved_engine: str,
    pcs_map: dict[str, Any],
) -> None:
    """Bind the FastAPI app state and startup settings used by status handlers."""
    global _app_ref, _startup_settings, _resolved_engine, _active_pcs
    _app_ref = app
    _startup_settings = startup_settings
    _resolved_engine = resolved_engine
    _active_pcs = pcs_map


def refresh_runtime_settings() -> tuple[Settings, str]:
    """Re-read env-backed settings after a runtime config update."""
    global _startup_settings, _resolved_engine
    _startup_settings = load_settings()
    _resolved_engine = select_engine(_startup_settings)
    return _startup_settings, _resolved_engine


@router.get("/api/status")
async def status() -> dict[str, Any]:
    """Report the media-plane product and resolved speech providers."""
    payload: dict[str, Any] = {
        "product": "voice-agent",
        "stt_provider": stt_provider_name(_startup_settings),
        "tts_provider": tts_provider_name(_startup_settings),
        "turn_mode": _startup_settings.turn_mode,
        "denoise_enabled": _startup_settings.denoise_enabled,
        "gateway_enabled": _startup_settings.model_gateway_enabled,
        "active_devices": len(HUB.active_devices()),
    }
    return payload


@router.get("/api/devices")
async def list_devices() -> dict[str, Any]:
    """List currently connected ESP32/hardware voice terminals for Serve/Monitor clients."""
    devices = HUB.active_devices()
    return {
        "devices": devices,
        "serve_mode_recommended": len(devices) > 0,
        "session_ledger": SESSION_LEDGER.snapshot(),
    }


@router.get("/api/agent-runtime/status")
async def agent_runtime_status() -> dict:
    """Combined health snapshot: the Pipecat media plane plus sidecar link status."""
    state = _app_ref.state if _app_ref is not None else None
    bridge = getattr(state, "event_bridge", None) if state is not None else None
    return {
        "media": {
            "status": "ok",
            "engine": _resolved_engine,
            "stt_provider": stt_provider_name(_startup_settings),
            "tts_provider": tts_provider_name(_startup_settings),
            "stt_pool": stt_priority_order(_startup_settings),
            "tts_pool": tts_priority_order(_startup_settings),
            "active_connections": len(_active_pcs),
        },
        "sidecar": {
            "configured": bridge is not None,
            "connected": bool(bridge is not None and bridge.is_connected),
        },
        "ecology": getattr(state, "ecology_status", "unknown") if state is not None else "unknown",
        "food": getattr(state, "food_status", "unknown") if state is not None else "unknown",
    }


def _local_engine_roles(settings: Settings) -> dict[str, str]:
    return {
        settings.omlx_llm_model: "llm",
        settings.omlx_stt_model: "stt",
        settings.omlx_tts_model: "tts",
    }


def _require_omlx_configured(settings: Settings) -> None:
    if not settings.omlx_base_url or not settings.omlx_api_key:
        raise HTTPException(
            status_code=400,
            detail="oMLX is not configured (OMLX_BASE_URL/OMLX_API_KEY) -- "
            "local model management is unavailable.",
        )


async def _fetch_local_engine_status(settings: Settings) -> dict:
    roles = _local_engine_roles(settings)
    try:
        async with httpx.AsyncClient(
            base_url=settings.omlx_base_url,
            headers={"Authorization": f"Bearer {settings.omlx_api_key}"},
            timeout=10.0,
        ) as client:
            response = await client.get("/models/status")
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPError as exc:
        logger.warning(f"oMLX status check failed (server unreachable?): {exc}")
        return {
            "available": False,
            "models": [{"id": model_id, "role": role, "loaded": None} for model_id, role in roles.items()],
        }

    by_id = {model["id"]: model for model in data.get("models", [])}
    return {
        "available": True,
        "models": [
            {
                "id": model_id,
                "role": role,
                "loaded": bool(by_id[model_id]["loaded"]) if model_id in by_id else None,
            }
            for model_id, role in roles.items()
        ],
    }


async def _set_local_engine_loaded(settings: Settings, *, loaded: bool) -> dict:
    _require_omlx_configured(settings)
    roles = _local_engine_roles(settings)
    action = "load" if loaded else "unload"
    async with httpx.AsyncClient(
        base_url=settings.omlx_base_url,
        headers={"Authorization": f"Bearer {settings.omlx_api_key}"},
        timeout=60.0,
    ) as client:
        for model_id in roles:
            try:
                response = await client.post(f"/models/{model_id}/{action}")
                response.raise_for_status()
            except httpx.HTTPError as exc:
                logger.error(f"oMLX {action} failed for {model_id}: {exc}")
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to {action} oMLX model {model_id!r}: {exc}",
                ) from exc

    return await _fetch_local_engine_status(settings)


@router.get("/api/local-engine/status")
async def local_engine_status() -> dict:
    """Report load state of the 3 configured oMLX models (LLM/STT/TTS)."""
    settings = load_settings()
    if not settings.omlx_base_url or not settings.omlx_api_key:
        roles = _local_engine_roles(settings)
        return {
            "available": False,
            "models": [{"id": model_id, "role": role, "loaded": None} for model_id, role in roles.items()],
        }
    return await _fetch_local_engine_status(settings)


@router.post("/api/local-engine/start")
async def local_engine_start() -> dict:
    """Load all 3 configured oMLX models."""
    return await _set_local_engine_loaded(load_settings(), loaded=True)


@router.post("/api/local-engine/stop")
async def local_engine_stop() -> dict:
    """Unload all 3 configured oMLX models."""
    return await _set_local_engine_loaded(load_settings(), loaded=False)


@router.get("/debug", include_in_schema=False)
async def debug_page():
    return FileResponse(STATIC_DIR / "debug.html")


@router.get("/api/debug/snapshot")
async def debug_snapshot(since: int = 0, limit: int = 120) -> dict:
    """One JSON document with sessions, per-turn timing, events, logs, and gateway ranking."""
    settings = load_settings()
    snap = HUB.snapshot(since=since, limit=max(1, min(limit, 500)))
    state = _app_ref.state if _app_ref is not None else None
    bridge = getattr(state, "event_bridge", None) if state is not None else None
    snap["stack"] = {
        "engine": _resolved_engine,
        "turn_mode": settings.turn_mode,
        "stt_pool": stt_priority_order(settings),
        "tts_pool": tts_priority_order(settings),
        "sidecar_connected": bool(bridge is not None and bridge.is_connected),
        "ecology": getattr(state, "ecology_status", "unknown") if state is not None else "unknown",
        "food": getattr(state, "food_status", "unknown") if state is not None else "unknown",
        "gateway_enabled": settings.model_gateway_enabled,
        "gateway_url": settings.model_gateway_url,
    }
    snap["gateway"] = (
        await fetch_gateway_pool_status(settings.model_gateway_url) if settings.model_gateway_enabled else None
    )
    return snap
