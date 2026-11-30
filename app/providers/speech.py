"""TTS provider selection and priority-ordered pooling for the realtime media plane."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    EndFrame,
    ErrorFrame,
    Frame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language
from pipecat.utils.tracing.service_decorators import traced_tts
from pipecat.workers.runner import WorkerRunner

from app.config import Settings
from app.edge_tts_services import EDGE_TTS_DEFAULT_VOICE, build_edge_tts
from app.gateway_client import GatewayUnavailableError, stream_tts_via_gateway
from app.local_services import build_local_tts
from app.mimo_tts_services import build_mimo_tts
from app.minimax_tts_services import build_minimax_tts
from app.mlx_services import build_mlx_tts
from app.model_adapters import omlx_config_model_type
from app.model_providers import (
    CARTESIA_DEFAULT_MODEL,
    CloudProviderConfig,
    load_model_providers,
    resolve_capability_priority,
    resolve_routing_policy,
)
from app.model_settings import load_model_settings, values_for
from app.openrouter_services import build_openrouter_tts
from app.provider_pool import (
    SPEECH_POOL_HEALTH,
    ProviderPoolHealth,
    RoutingPolicy,
    is_provider_configured,
)
from app.voxcpm_tts_services import VOXCPM2_CUDA_PROVIDER, build_voxcpm2_cuda_tts

from .transcription import _uses_omlx, select_engine

CARTESIA_DEFAULT_VOICE = "47c38ca4-5f35-497b-b1a3-415245fb35e1"
# Marcus talks Chinese by default; a wrong locale makes Cartesia mispronounce
# everything (an `EN` locale turned a Chinese sentence into gibberish). Override
# with CARTESIA_LANGUAGE (any pipecat `Language` code, e.g. "en", "zh", "ja").
CARTESIA_DEFAULT_LANGUAGE = Language.ZH

DEFAULT_TTS_ATTEMPT_TIMEOUT_S = 8.0


def cartesia_language() -> Language:
    raw = os.environ.get("CARTESIA_LANGUAGE", "").strip()
    if not raw:
        return CARTESIA_DEFAULT_LANGUAGE
    try:
        return Language(raw.lower())
    except ValueError as exc:
        raise RuntimeError(f"CARTESIA_LANGUAGE={raw!r} is not a supported language code.") from exc


_OPENROUTER_TTS_DEFAULT_VOICE = {"microsoft/mai-voice-2": "en-US-Harper:MAI-Voice-2"}


def tts_priority_order(settings: Settings) -> list[str]:
    """Return all configured cloud TTS provider ids in strict priority order."""
    providers = load_model_providers()
    priority = resolve_capability_priority(settings, "speech", providers)
    return [pid for pid in priority if is_provider_configured(settings, "speech", pid)]


def tts_provider_name(settings: Settings) -> str:
    engine = select_engine(settings)
    if engine == "offline":
        return "local"
    if _uses_omlx(settings):
        return "omlx"
    configured = tts_priority_order(settings)
    if configured:
        return configured[0]
    return load_model_providers().cloud.speech.provider or "minimax"


def _require(value: str, env_name: str, provider: str) -> None:
    if not value:
        raise RuntimeError(f"Cloud speech provider '{provider}' requires {env_name}.")


def _openrouter_model_or_first(settings: Settings, configured: str | None) -> str:
    if configured:
        return configured
    if settings.openrouter_tts_models:
        return settings.openrouter_tts_models[0]
    raise RuntimeError("Cloud speech provider 'openrouter' has no configured model.")


def _build_cloud_tts_for_provider(
    settings: Settings,
    provider: str,
    cloud: CloudProviderConfig,
) -> TTSService:
    """Build one concrete cloud TTS service for `provider`.

    Model Lab overrides (`voice`, `speed`, `instructions_template`) and
    `cloud.speech.model` apply when building the configured primary provider;
    failover backups use clean provider defaults so mismatched vendor voice IDs
    or models never break fallback synthesis.
    """
    is_primary = provider == (cloud.speech.provider or "minimax")
    model = cloud.speech.model if is_primary else None
    values = values_for("cloud:speech", load_model_settings()) if is_primary else {}
    voice = values.get("voice")
    speed = values.get("speed")
    instructions = values.get("instructions_template")

    if provider == "minimax":
        _require(settings.minimax_api_key, "MINIMAX_API_KEY", provider)
        return build_minimax_tts(
            settings,
            model=model,
            voice=voice,
            speed=speed,
        )
    if provider == "mimo":
        _require(settings.mimo_api_key, "MIMO_API_KEY", provider)
        return build_mimo_tts(
            settings,
            model=model,
            voice=voice,
            instructions=instructions,
            speed=speed,
        )
    if provider == "edge_tts":
        return build_edge_tts(default_voice=voice or EDGE_TTS_DEFAULT_VOICE)
    if provider == VOXCPM2_CUDA_PROVIDER:
        if not settings.voxcpm2_cuda_base_url:
            raise RuntimeError(
                "Cloud speech provider 'VoxCPM2-CUDA' requires VOXCPM2_CUDA_BASE_URL."
            )
        return build_voxcpm2_cuda_tts(
            settings, voice_design=settings.voxcpm2_cuda_voice_design
        )
    if provider == "openrouter":
        _require(settings.openrouter_api_key, "OPENROUTER_API_KEY", provider)
        resolved_model = _openrouter_model_or_first(settings, model)
        resolved_voice = voice or _OPENROUTER_TTS_DEFAULT_VOICE.get(resolved_model)
        if not resolved_voice:
            raise RuntimeError("Cloud speech provider 'openrouter' requires a configured voice.")
        return build_openrouter_tts(
            settings,
            model=resolved_model,
            voice=resolved_voice,
            default_instructions=instructions,
            speed=speed,
            temperature=values.get("temperature"),
            top_p=values.get("top_p"),
        )

    _require(settings.cartesia_api_key, "CARTESIA_API_KEY", provider)
    overrides: dict[str, float] = {}
    if speed is not None:
        overrides["speed"] = speed
    return CartesiaTTSService(
        api_key=settings.cartesia_api_key,
        settings=CartesiaTTSService.Settings(
            model=model or CARTESIA_DEFAULT_MODEL,
            voice=voice or CARTESIA_DEFAULT_VOICE,
            language=cartesia_language(),
            **overrides,
        ),
    )


def _build_cloud_tts(settings: Settings, cloud: CloudProviderConfig) -> TTSService:
    provider = cloud.speech.provider or "minimax"
    return _build_cloud_tts_for_provider(settings, provider, cloud)


_STREAM_DONE = object()


class _CandidateCollector(FrameProcessor):
    def __init__(
        self,
        chunk_queue: asyncio.Queue[TTSAudioRawFrame | object],
        err_event: asyncio.Event | None = None,
        on_stopped: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._chunk_queue = chunk_queue
        self.chunks: list[TTSAudioRawFrame] = []
        self.errors: list[str] = []
        self._err_event = err_event
        self._on_stopped = on_stopped

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSAudioRawFrame):
            self.chunks.append(frame)
            self._chunk_queue.put_nowait(frame)
        elif isinstance(frame, TTSStoppedFrame):
            if self._on_stopped is not None:
                self._on_stopped()
        elif isinstance(frame, ErrorFrame):
            self.errors.append(frame.error)
            if self._err_event is not None and not self.chunks:
                self._err_event.set()
                self._chunk_queue.put_nowait(_STREAM_DONE)
        await self.push_frame(frame, direction)


class _ErrorWatcher(FrameProcessor):
    def __init__(
        self,
        err_event: asyncio.Event,
        errors: list[str],
        chunk_queue: asyncio.Queue[TTSAudioRawFrame | object],
    ) -> None:
        super().__init__()
        self._err_event = err_event
        self._errors = errors
        self._chunk_queue = chunk_queue

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, ErrorFrame):
            self._errors.append(frame.error)
            self._err_event.set()
            self._chunk_queue.put_nowait(_STREAM_DONE)
        await self.push_frame(frame, direction)


def _consume_detached_task(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()


async def _stream_tts_candidate(
    service: TTSService,
    text: str,
    *,
    sample_rate: int,
    timeout_s: float,
) -> AsyncIterator[TTSAudioRawFrame]:
    err_event = asyncio.Event()
    chunk_queue: asyncio.Queue[TTSAudioRawFrame | object] = asyncio.Queue()
    end_queued = False
    worker_ref: list[PipelineWorker] = []

    def _queue_end_once() -> None:
        nonlocal end_queued
        if not end_queued and worker_ref:
            end_queued = True
            asyncio.ensure_future(worker_ref[0].queue_frame(EndFrame()))

    collector = _CandidateCollector(chunk_queue, err_event, on_stopped=_queue_end_once)
    err_watcher = _ErrorWatcher(err_event, collector.errors, chunk_queue)
    worker = PipelineWorker(
        Pipeline([err_watcher, service, collector]),
        cancel_on_idle_timeout=False,
        params=PipelineParams(audio_out_sample_rate=sample_rate),
    )
    worker_ref.append(worker)
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    await worker.queue_frame(TTSSpeakFrame(text))
    run_task = asyncio.ensure_future(runner.run())
    run_task.add_done_callback(lambda _t: chunk_queue.put_nowait(_STREAM_DONE))
    yielded = False
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await worker.cancel()
                run_task.add_done_callback(_consume_detached_task)
                raise RuntimeError(f"TTS timed out after {timeout_s:.1f}s")
            try:
                item = await asyncio.wait_for(chunk_queue.get(), timeout=remaining)
            except TimeoutError:
                await worker.cancel()
                run_task.add_done_callback(_consume_detached_task)
                raise RuntimeError(f"TTS timed out after {timeout_s:.1f}s") from None
            if item is _STREAM_DONE:
                if err_event.is_set() and not yielded:
                    if not run_task.done():
                        await worker.cancel()
                        await asyncio.wait({run_task}, timeout=0.5)
                        if not run_task.done():
                            run_task.add_done_callback(_consume_detached_task)
                    raise RuntimeError("; ".join(collector.errors) if collector.errors else "TTS failed")
                if not run_task.done():
                    _queue_end_once()
                    continue
                break
            yielded = True
            yield item  # type: ignore[misc]
        run_task.result()
    except asyncio.CancelledError:
        if not run_task.done():
            await worker.cancel()
            run_task.add_done_callback(_consume_detached_task)
        raise

    if collector.errors and not yielded:
        raise RuntimeError("; ".join(collector.errors))
    if not yielded:
        raise RuntimeError("TTS produced zero audio frames")


async def _run_tts_candidate(
    service: TTSService,
    text: str,
    *,
    sample_rate: int,
    timeout_s: float,
) -> list[TTSAudioRawFrame]:
    return [
        chunk
        async for chunk in _stream_tts_candidate(
            service, text, sample_rate=sample_rate, timeout_s=timeout_s
        )
    ]


class PooledTTSService(TTSService):
    """Mandarin/efficiency-ranked cloud TTS pool with Rust gateway delegation & failover."""

    def __init__(
        self,
        *,
        providers: list[str],
        factory_for: Callable[[str], TTSService],
        health: ProviderPoolHealth | None = None,
        attempt_timeout_s: float = DEFAULT_TTS_ATTEMPT_TIMEOUT_S,
        synthesize_fn: Callable[[TTSService, str, int], Any] | None = None,
        sample_rate: int = 24000,
        gateway_url: str | None = None,
        routing_policy: RoutingPolicy | None = None,
        gateway_voice: str | None = None,
        gateway_speed: float | None = None,
        gateway_instructions: str | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault(
            "settings",
            TTSSettings(model="pooled", voice="pooled", language=Language.ZH),
        )
        super().__init__(
            sample_rate=sample_rate,
            push_start_frame=True,
            push_stop_frames=True,
            **kwargs,
        )
        self._providers = list(providers)
        self._factory_for = factory_for
        self._health = health or SPEECH_POOL_HEALTH
        self._attempt_timeout_s = attempt_timeout_s
        self._synthesize_fn = synthesize_fn
        self._gateway_url = gateway_url
        self._routing_policy = routing_policy or RoutingPolicy(strategy="strict_priority")
        self._gateway_voice = gateway_voice
        self._gateway_speed = gateway_speed
        self._gateway_instructions = gateway_instructions

    def can_generate_metrics(self) -> bool:
        return True

    @property
    def priority_providers(self) -> list[str]:
        return list(self._providers)

    @traced_tts
    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame, None]:
        ranked = self._health.rank_candidates("speech", self._providers, self._routing_policy)
        candidates = [str(row["provider"]) for row in ranked]
        failures: list[str] = []
        await self.start_ttfb_metrics()
        await self.start_tts_usage_metrics(text)
        out_rate = self.sample_rate or 24000

        if self._gateway_url and self._synthesize_fn is None:
            started = time.monotonic()
            yielded_gw = False
            gw_provider: str | None = None
            try:
                async for pcm_chunk, meta in stream_tts_via_gateway(
                    self._gateway_url,
                    text=text,
                    profile=self._routing_policy.profile,
                    voice=self._gateway_voice,
                    speed=self._gateway_speed,
                    instructions=self._gateway_instructions,
                    sample_rate=out_rate,
                ):
                    gw_provider = meta.provider
                    if not yielded_gw:
                        await self.stop_ttfb_metrics()
                        yielded_gw = True
                    yield TTSAudioRawFrame(
                        audio=pcm_chunk,
                        sample_rate=meta.sample_rate,
                        num_channels=1,
                        context_id=context_id,
                    )
                if yielded_gw:
                    if gw_provider:
                        self._health.record_success(
                            gw_provider, (time.monotonic() - started) * 1000.0
                        )
                    return
            except GatewayUnavailableError as exc:
                logger.debug(f"[tts-pool] Rust gateway unavailable ({exc}); falling back to Python pool")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[tts-pool] Rust gateway failed ({exc}); falling back to Python pool")
                if yielded_gw:
                    yield ErrorFrame(error=str(exc))
                    return

        for idx, pid in enumerate(candidates):
            started = time.monotonic()
            yielded_any = False
            try:
                service = self._factory_for(pid)
                if self._synthesize_fn is not None:
                    chunks = await self._synthesize_fn(service, text, out_rate)
                    if not chunks:
                        raise RuntimeError("TTS produced empty chunks")
                    await self.stop_ttfb_metrics()
                    for chunk in chunks:
                        yielded_any = True
                        yield TTSAudioRawFrame(
                            audio=chunk.audio,
                            sample_rate=chunk.sample_rate,
                            num_channels=chunk.num_channels,
                            context_id=context_id,
                        )
                else:
                    async for chunk in _stream_tts_candidate(
                        service,
                        text,
                        sample_rate=out_rate,
                        timeout_s=self._attempt_timeout_s,
                    ):
                        if not yielded_any:
                            await self.stop_ttfb_metrics()
                            yielded_any = True
                        yield TTSAudioRawFrame(
                            audio=chunk.audio,
                            sample_rate=chunk.sample_rate,
                            num_channels=chunk.num_channels,
                            context_id=context_id,
                        )
                if not yielded_any:
                    raise RuntimeError("TTS produced empty chunks")
                elapsed_ms = (time.monotonic() - started) * 1000.0
                self._health.record_success(pid, elapsed_ms)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_msg = str(exc)
                self._health.record_failure(pid, err_msg)
                failures.append(f"{pid}: {err_msg}")
                if yielded_any:
                    yield ErrorFrame(error=err_msg)
                    return
                next_pid = candidates[idx + 1] if idx + 1 < len(candidates) else "none"
                logger.warning(
                    f"[tts-pool] provider={pid} failed ({err_msg}), next_priority={next_pid}"
                )

        yield ErrorFrame(error=f"All pooled TTS providers failed: {'; '.join(failures)}")


def build_tts(settings: Settings, *, sample_rate: int = 24000) -> TTSService:
    """Build the configured TTS provider (or priority-ordered cloud TTS pool)."""
    engine = select_engine(settings)
    if engine == "offline":
        return build_local_tts(settings)
    if _uses_omlx(settings):
        model_type = omlx_config_model_type(settings, settings.omlx_tts_model)
        values = values_for(f"omlx:{model_type}", load_model_settings()) if model_type else {}
        return build_mlx_tts(
            settings,
            voice=values.get("voice"),
            default_instructions=values.get("instructions"),
            speed=values.get("speed"),
            temperature=values.get("temperature"),
            top_p=values.get("top_p"),
            top_k=values.get("top_k"),
            repetition_penalty=values.get("repetition_penalty"),
        )

    providers = load_model_providers()
    cloud = providers.cloud
    pool = tts_priority_order(settings)
    if not pool:
        # Preserve explicit credential error from the selected single provider.
        return _build_cloud_tts(settings, cloud)

    policy = resolve_routing_policy(settings, providers)
    values = values_for("cloud:speech", load_model_settings())
    return PooledTTSService(
        providers=pool,
        factory_for=lambda pid: _build_cloud_tts_for_provider(settings, pid, cloud),
        attempt_timeout_s=max(1.0, policy.attempt_timeout_tts_ms / 1000.0),
        sample_rate=sample_rate,
        gateway_url=settings.model_gateway_url if settings.model_gateway_enabled else None,
        routing_policy=policy,
        gateway_voice=values.get("voice"),
        gateway_speed=values.get("speed"),
        gateway_instructions=values.get("instructions_template"),
    )
