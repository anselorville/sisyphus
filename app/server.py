"""Runnable entrypoint for the Sisyphus Python media plane.

Starts a FastAPI app that:
- Serves the minimal browser fallback client (app/static/index.html) at "/".
- Mounts cohesive API routers under ``app/api/`` (WebRTC, /ws/device,
  status/debug, Model Provider + capability import, and Model Lab).
- Maintains the loopback WebSocket bridge to the TypeScript ``agent-runtime``
  sidecar without ever blocking media I/O when the sidecar is absent.

Run with:

    uv run python -m app.server
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

from app.api.config import configure_config_router, router as config_router
from app.api.model_lab import (
    _chain_audio_stash,
    _pop_chain_audio,
    _stash_chain_audio,
    router as model_lab_router,
)
from app.api.providers import router as providers_router
from app.api.realtime import configure_realtime_router, pcs_map, router as realtime_router
from app.api.status import (
    agent_runtime_status,
    configure_status_router,
    router as status_router,
)
from app.config import Settings, load_settings
from app.debug_hub import install_log_sink
from app.providers import select_engine
from app.realtime.event_bridge import SidecarEventBridge

STATIC_DIR = Path(__file__).parent / "static"


async def _start_event_bridge(settings: Settings) -> SidecarEventBridge | None:
    """Start the sidecar event bridge without ever failing app startup."""
    bridge = SidecarEventBridge(settings.agent_runtime_url)
    try:
        await bridge.start()
    except Exception:
        logger.exception(
            "Failed to start sidecar event bridge (agent runtime unavailable) -- "
            "continuing with the media pipeline only."
        )
        return None
    return bridge


async def _cache_ecology_and_food_state(app: FastAPI, bridge: SidecarEventBridge) -> None:
    """Background task: mirrors last-known sidecar status bands onto ``app.state``."""
    async for event in bridge.events():
        if event.type == "ecology.state.changed":
            state = event.payload.get("state")
            if isinstance(state, str):
                app.state.ecology_status = state
        elif event.type == "budget.updated":
            state = event.payload.get("state")
            if isinstance(state, str):
                app.state.food_status = state


@asynccontextmanager
async def lifespan(app: FastAPI):
    install_log_sink(logger)
    app.state.event_bridge = await _start_event_bridge(_startup_settings)
    app.state.ecology_status = "unknown"
    app.state.food_status = "unknown"

    ecology_food_task: asyncio.Task[None] | None = None
    if app.state.event_bridge is not None:
        ecology_food_task = asyncio.create_task(
            _cache_ecology_and_food_state(app, app.state.event_bridge),
            name="ecology-food-cache",
        )

    yield

    coros = [pc.disconnect() for pc in pcs_map.values()]
    await asyncio.gather(*coros, return_exceptions=True)
    pcs_map.clear()
    if app.state.event_bridge is not None:
        await app.state.event_bridge.close()
    if ecology_food_task is not None:
        if not ecology_food_task.done():
            ecology_food_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await ecology_food_task


app = FastAPI(lifespan=lifespan)
app.state.event_bridge = None
app.state.ecology_status = "unknown"
app.state.food_status = "unknown"
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Preview-Total-Ms", "X-Preview-Audio-Ms"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_startup_settings = load_settings()
_resolved_engine = select_engine(_startup_settings)

configure_status_router(
    app,
    startup_settings=_startup_settings,
    resolved_engine=_resolved_engine,
    pcs_map=pcs_map,
)
configure_realtime_router(app)
configure_config_router(app)

app.include_router(status_router)
app.include_router(config_router)
app.include_router(providers_router)
app.include_router(model_lab_router)
app.include_router(realtime_router)


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


def main() -> None:
    settings = load_settings()
    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    from loguru import logger as _logger

    _logger.remove()
    _logger.add(sys.stderr, level=log_level)
    logger.info(f"Starting Sisyphus voice-agent server on {settings.webrtc_host}:{settings.webrtc_port} (log level: {log_level})")
    uvicorn.run(
        app,
        host=settings.webrtc_host,
        port=settings.webrtc_port,
        log_level=log_level.lower(),
        ws="websockets-sansio",
        ws_per_message_deflate=False,
        ws_ping_interval=None,
    )


__all__ = [
    "app",
    "lifespan",
    "main",
    "agent_runtime_status",
    "_cache_ecology_and_food_state",
    "_chain_audio_stash",
    "_stash_chain_audio",
    "_pop_chain_audio",
]

if __name__ == "__main__":
    main()
