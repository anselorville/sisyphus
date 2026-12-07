"""Thin async client for the Rust `sisyphus-model-gateway` daemon.

Keeps one persistent loopback HTTP/1.1 connection pool per event loop so Python
media-plane processors pay ~0.1 ms local dispatch overhead while the Rust
gateway owns warm WebSocket slots, HTTP/2 keep-alive, Mandarin+efficiency
ranking, and hedged racing.
"""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class GatewayTtsResult:
    provider: str
    model: str
    ttfb_ms: int
    hedged: bool
    sample_rate: int
    voice: str = ""


class GatewayUnavailableError(RuntimeError):
    """Raised when the local Rust model gateway cannot be reached."""


_UNAVAILABLE_COOLDOWN_S = 5.0
_clients: dict[tuple[int, str], httpx.AsyncClient] = {}
_unavailable_until: dict[str, float] = {}


def _client_for(base_url: str) -> httpx.AsyncClient:
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    key = (loop_id, base_url.rstrip("/"))
    client = _clients.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            base_url=key[1],
            limits=httpx.Limits(max_keepalive_connections=32, max_connections=64, keepalive_expiry=None),
            timeout=httpx.Timeout(20.0, connect=0.5),
        )
        _clients[key] = client
    return client


def is_gateway_marked_down(base_url: str) -> bool:
    until = _unavailable_until.get(base_url.rstrip("/"), 0.0)
    return time.monotonic() < until


def mark_gateway_down(base_url: str) -> None:
    _unavailable_until[base_url.rstrip("/")] = time.monotonic() + _UNAVAILABLE_COOLDOWN_S


def mark_gateway_up(base_url: str) -> None:
    _unavailable_until.pop(base_url.rstrip("/"), None)


async def stream_tts_via_gateway(
    base_url: str,
    *,
    text: str,
    profile: str = "zh-en-mixed",
    provider: str | None = None,
    preferred_provider: str | None = None,
    disable_hedge: bool | None = None,
    model: str | None = None,
    voice: str | None = None,
    speed: float | None = None,
    pitch: int | None = None,
    volume: float | None = None,
    language_boost: str | None = None,
    english_normalization: bool | None = None,
    instructions: str | None = None,
    sample_rate: int = 24000,
) -> AsyncIterator[tuple[bytes, GatewayTtsResult]]:
    """Stream raw PCM16LE chunks from the Rust gateway."""
    if not base_url or is_gateway_marked_down(base_url):
        raise GatewayUnavailableError("Model gateway disabled or in backoff")

    payload: dict[str, Any] = {
        "text": text,
        "profile": profile,
        "sample_rate": sample_rate,
    }
    if provider:
        payload["provider"] = provider
    if preferred_provider:
        payload["preferred_provider"] = preferred_provider
    if disable_hedge is not None:
        payload["disable_hedge"] = disable_hedge
    if model:
        payload["model"] = model
    if voice:
        payload["voice"] = voice
    if speed is not None:
        payload["speed"] = speed
    if pitch is not None:
        payload["pitch"] = pitch
    if volume is not None:
        payload["volume"] = volume
    if language_boost:
        payload["language_boost"] = language_boost
    if english_normalization is not None:
        payload["english_normalization"] = english_normalization
    if instructions:
        payload["instructions"] = instructions

    client = _client_for(base_url)
    try:
        async with client.stream("POST", "/v1/tts/stream", json=payload) as resp:
            if resp.status_code >= 400:
                detail = (await resp.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"Model gateway TTS HTTP {resp.status_code}: {detail}")
            mark_gateway_up(base_url)
            meta = GatewayTtsResult(
                provider=resp.headers.get("X-Gateway-Provider", "unknown"),
                model=resp.headers.get("X-Gateway-Model", ""),
                ttfb_ms=int(resp.headers.get("X-Gateway-TTFB-Ms", "0") or 0),
                hedged=resp.headers.get("X-Gateway-Hedged") == "1",
                sample_rate=int(resp.headers.get("X-Gateway-Sample-Rate", str(sample_rate)) or sample_rate),
                voice=resp.headers.get("X-Gateway-Voice", ""),
            )
            async for chunk in resp.aiter_bytes(chunk_size=4800):
                if chunk:
                    yield chunk, meta
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        mark_gateway_down(base_url)
        raise GatewayUnavailableError(f"Model gateway unreachable: {exc}") from exc


async def transcribe_via_gateway(
    base_url: str,
    *,
    wav_bytes: bytes,
    language_hint: str | None = None,
    profile: str = "zh-en-mixed",
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Send WAV bytes to the Rust gateway and return `{text, provider, model, total_ms, hedged}`."""
    if not base_url or is_gateway_marked_down(base_url):
        raise GatewayUnavailableError("Model gateway disabled or in backoff")

    payload: dict[str, Any] = {
        "audio_b64": base64.b64encode(wav_bytes).decode("ascii"),
        "profile": profile,
    }
    if language_hint:
        payload["language_hint"] = language_hint
    if provider:
        payload["provider"] = provider
    if model:
        payload["model"] = model

    client = _client_for(base_url)
    try:
        resp = await client.post("/v1/asr/transcribe", json=payload)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        mark_gateway_down(base_url)
        raise GatewayUnavailableError(f"Model gateway unreachable: {exc}") from exc

    if resp.status_code >= 400:
        raise RuntimeError(f"Model gateway ASR HTTP {resp.status_code}: {resp.text}")
    mark_gateway_up(base_url)
    return resp.json()


async def fetch_gateway_pool_status(base_url: str) -> dict[str, Any] | None:
    if not base_url:
        return None
    try:
        resp = await _client_for(base_url).get("/v1/pool/status", timeout=0.6)
        if resp.status_code == 200:
            mark_gateway_up(base_url)
            return resp.json()
    except Exception:
        return None
    return None


async def reload_gateway_pool(base_url: str) -> bool:
    if not base_url:
        return False
    try:
        resp = await _client_for(base_url).post("/v1/pool/reload", timeout=1.0)
        return resp.status_code == 200
    except Exception:
        return False
