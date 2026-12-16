"""Unified runtime configuration & API key management routes (/api/config)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException

from app.api.status import refresh_runtime_settings
from app.config import load_settings
from app.env_config import (
    DEFAULT_ENV_PATH,
    SECRET_SPECS_BY_KEY,
    apply_env_updates_to_process,
    build_secrets_summary,
    detect_lan_ips,
    update_env_file,
    validate_runtime_updates,
)
from app.gateway_client import fetch_gateway_pool_status, reload_gateway_pool
from app.providers import select_engine

router = APIRouter()

_app_ref: FastAPI | None = None
_env_path: Path = DEFAULT_ENV_PATH


def configure_config_router(app: FastAPI, *, env_path: Path | None = None) -> None:
    """Bind FastAPI app state and optional `.env` path (overridable in tests)."""
    global _app_ref, _env_path
    _app_ref = app
    if env_path is not None:
        _env_path = env_path


async def _build_config_payload(
    *,
    gateway_reloaded: bool | None = None,
    sidecar_restart_recommended: bool = False,
) -> dict[str, Any]:
    settings = load_settings()
    resolved_engine = select_engine(settings)
    lan_ips = detect_lan_ips()
    port = settings.webrtc_port
    device_ws_urls = [f"ws://{ip}:{port}/ws/device" for ip in lan_ips]
    server_urls = [f"http://{ip}:{port}" for ip in lan_ips]

    state = _app_ref.state if _app_ref is not None else None
    bridge = getattr(state, "event_bridge", None) if state is not None else None
    sidecar_connected = bool(bridge is not None and bridge.is_connected)

    gw_status = (
        await fetch_gateway_pool_status(settings.model_gateway_url)
        if settings.model_gateway_enabled and settings.model_gateway_url
        else None
    )

    payload: dict[str, Any] = {
        "env_path": str(_env_path),
        "env_exists": _env_path.is_file(),
        "runtime": {
            "engine": settings.engine,
            "resolved_engine": resolved_engine,
            "env_engine_override": bool(os.environ.get("ENGINE", "").strip() not in ("", "auto")),
            "turn_mode": settings.turn_mode,
            "denoise_enabled": settings.denoise_enabled,
            "model_routing_profile": settings.model_routing_profile,
            "model_gateway_enabled": settings.model_gateway_enabled,
            "model_gateway_url": settings.model_gateway_url,
            "webrtc_port": port,
            "omlx_base_url": settings.omlx_base_url,
        },
        "secrets": build_secrets_summary(_env_path),
        "network": {
            "lan_ips": lan_ips,
            "device_ws_urls": device_ws_urls,
            "server_urls": server_urls,
            "device_token_configured": bool(settings.device_token),
        },
        "services": {
            "backend": {"ok": True, "port": port},
            "gateway": {
                "enabled": settings.model_gateway_enabled,
                "reachable": gw_status is not None,
                "url": settings.model_gateway_url,
                "warm_minimax_slots": gw_status.get("warm_minimax_slots", 0) if isinstance(gw_status, dict) else 0,
            },
            "sidecar": {
                "configured": bridge is not None,
                "connected": sidecar_connected,
                "url": settings.agent_runtime_url,
            },
        },
    }
    if gateway_reloaded is not None:
        payload["gateway_reloaded"] = gateway_reloaded
    if sidecar_restart_recommended:
        payload["sidecar_restart_recommended"] = True
    return payload


@router.get("/api/config")
async def get_config() -> dict[str, Any]:
    """Return masked secrets, effective runtime settings, LAN pairing URLs, and service health."""
    return await _build_config_payload()


@router.put("/api/config")
async def put_config(request: dict[str, Any]) -> dict[str, Any]:
    """Persist runtime settings and/or API keys to `.env` and hot-reload media plane + Rust gateway."""
    if not isinstance(request, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    updates: dict[str, str] = {}
    touches_sidecar = False
    touches_gateway = False

    runtime = request.get("runtime")
    if runtime is not None:
        if not isinstance(runtime, dict):
            raise HTTPException(status_code=400, detail="'runtime' must be an object")
        try:
            runtime_updates = validate_runtime_updates(runtime)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updates.update(runtime_updates)
        if "MODEL_ROUTING_PROFILE" in runtime_updates:
            touches_gateway = True

    secrets = request.get("secrets")
    if secrets is not None:
        if not isinstance(secrets, dict):
            raise HTTPException(status_code=400, detail="'secrets' must be an object")
        for key, raw_val in secrets.items():
            spec = SECRET_SPECS_BY_KEY.get(key)
            if spec is None:
                raise HTTPException(status_code=400, detail=f"Unsupported secret key: {key!r}")
            if raw_val is None:
                continue
            if not isinstance(raw_val, str):
                raise HTTPException(status_code=400, detail=f"Secret value for {key!r} must be a string")
            cleaned = raw_val.strip()
            updates[key] = cleaned
            if spec.affects_sidecar:
                touches_sidecar = True
            if spec.affects_gateway:
                touches_gateway = True

    if updates:
        update_env_file(_env_path, updates)
        apply_env_updates_to_process(updates)
        refresh_runtime_settings()

    settings = load_settings()
    gateway_reloaded = False
    if touches_gateway and settings.model_gateway_enabled and settings.model_gateway_url:
        gateway_reloaded = await reload_gateway_pool(settings.model_gateway_url)

    return await _build_config_payload(
        gateway_reloaded=gateway_reloaded,
        sidecar_restart_recommended=touches_sidecar,
    )
