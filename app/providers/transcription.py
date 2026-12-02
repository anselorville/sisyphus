"""STT provider selection and priority-ordered pooling for the realtime media plane."""

from __future__ import annotations

import asyncio
import io
import time
import wave
from collections.abc import Callable
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor, FrameProcessorSetup
from pipecat.services.assemblyai.stt import AssemblyAISTTService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import SegmentedSTTService, STTService
from pipecat.transcriptions.language import Language

from app.config import Settings
from app.connectivity import has_internet_connection
from app.gateway_client import GatewayUnavailableError, transcribe_via_gateway
from app.local_services import build_local_stt
from app.mimo_stt_services import MIMO_ASR_MODEL, MimoSTTService
from app.minimax_stt_services import MINIMAX_ASR_MODEL, MiniMaxSTTService
from app.mlx_services import build_mlx_stt
from app.model_adapters import omlx_config_model_type
from app.model_providers import (
    ASSEMBLYAI_DEFAULT_MODEL,
    DEEPGRAM_DEFAULT_MODEL,
    CloudProviderConfig,
    load_model_providers,
    model_providers_configured,
    resolve_capability_priority,
    resolve_routing_policy,
)
from app.model_settings import load_model_settings, values_for
from app.openrouter_services import build_stt_from_manifest
from app.provider_pool import (
    TRANSCRIPTION_POOL_HEALTH,
    ProviderPoolHealth,
    RoutingPolicy,
    is_provider_configured,
)
from app.realtime.audio_gate import DiscardTurnAudioFrame
from app.zhipu_services import ZHIPU_ASR_DEFAULT_MODEL, build_zhipu_stt

ASSEMBLYAI_BILINGUAL_PROMPT = "Transcribe Mandarin Chinese and English. The speaker may switch between Chinese and English within the same conversation."

DEFAULT_STT_ATTEMPT_TIMEOUT_S = 10.0
DEFAULT_STREAMING_FALLBACK_GRACE_S = 1.0
_MIN_FALLBACK_SPEECH_PCM_BYTES = 3200  # ~100ms at 16kHz 16-bit mono
_WAV_HEADER_BYTES = 44


def _wav_audio_ms(wav_bytes: bytes, rate: int) -> float:
    """Duration of the PCM payload in a WAV produced by ``_pcm_to_wav``."""
    pcm_len = max(0, len(wav_bytes) - _WAV_HEADER_BYTES)
    return pcm_len / (rate * 2) * 1000.0


STREAMING_STT_PROVIDERS = frozenset({"assemblyai", "deepgram"})


def select_engine(settings: Settings) -> str:
    """Resolve the configured speech engine once for a connection."""
    if settings.engine != "auto":
        return settings.engine
    return "cloud" if has_internet_connection() else "offline"


def _uses_omlx(settings: Settings) -> bool:
    providers = load_model_providers()
    return select_engine(settings) == "omlx" or (
        select_engine(settings) == "cloud"
        and model_providers_configured()
        and providers.mode == "local"
    )


def stt_priority_order(settings: Settings) -> list[str]:
    """Return all configured cloud STT provider ids in strict priority order."""
    providers = load_model_providers()
    priority = resolve_capability_priority(settings, "transcription", providers)
    return [
        pid for pid in priority if is_provider_configured(settings, "transcription", pid)
    ]


def stt_provider_name(settings: Settings) -> str:
    engine = select_engine(settings)
    if engine == "offline":
        return "local"
    if _uses_omlx(settings):
        return "omlx"
    configured = stt_priority_order(settings)
    if configured:
        return configured[0]
    return load_model_providers().cloud.transcription.provider or "zhipu"


def _require(value: str, env_name: str, provider: str) -> None:
    if not value:
        raise RuntimeError(f"Cloud transcription provider '{provider}' requires {env_name}.")


def _openrouter_model_or_first(
    settings: Settings, configured: str | None, capability: str
) -> str:
    if configured:
        return configured
    if settings.openrouter_asr_models:
        return settings.openrouter_asr_models[0]
    raise RuntimeError(
        f"Cloud {capability} provider 'openrouter' has no configured model."
    )


def _build_cloud_stt_for_provider(
    settings: Settings,
    provider: str,
    cloud: CloudProviderConfig,
) -> STTService:
    """Build one concrete cloud STT service for `provider`."""
    is_primary = provider == (cloud.transcription.provider or "zhipu")
    model = cloud.transcription.model if is_primary else None
    values = values_for("cloud:transcription", load_model_settings())
    language_hint = values.get("language_hint")

    if provider == "openrouter":
        _require(settings.openrouter_api_key, "OPENROUTER_API_KEY", provider)
        return build_stt_from_manifest(
            settings,
            model=_openrouter_model_or_first(settings, model, "transcription"),
            language_hint=language_hint,
        )
    if provider == "minimax":
        _require(settings.minimax_api_key, "MINIMAX_API_KEY", provider)
        return MiniMaxSTTService(
            api_key=settings.minimax_api_key,
            model=model or MINIMAX_ASR_MODEL,
            language_hint=language_hint,
        )
    if provider == "mimo":
        _require(settings.mimo_api_key, "MIMO_API_KEY", provider)
        return MimoSTTService(
            api_key=settings.mimo_api_key,
            model=model or MIMO_ASR_MODEL,
            language_hint=language_hint,
        )
    if provider == "assemblyai":
        _require(settings.assemblyai_api_key, "ASSEMBLYAI_API_KEY", provider)
        return AssemblyAISTTService(
            api_key=settings.assemblyai_api_key,
            settings=AssemblyAISTTService.Settings(
                model=model or ASSEMBLYAI_DEFAULT_MODEL,
                language=None,
                language_detection=None,
                prompt=ASSEMBLYAI_BILINGUAL_PROMPT,
                formatted_finals=True,
                continuous_partials=True,
            ),
        )
    if provider == "deepgram":
        _require(settings.deepgram_api_key, "DEEPGRAM_API_KEY", provider)
        stt_settings: dict[str, object] = {
            "model": model or DEEPGRAM_DEFAULT_MODEL,
            "punctuate": True,
            "smart_format": True,
            "interim_results": True,
        }
        if language_hint:
            try:
                stt_settings["language"] = Language(language_hint.strip().lower())
            except ValueError:
                pass
        return DeepgramSTTService(
            api_key=settings.deepgram_api_key,
            settings=DeepgramSTTService.Settings(**stt_settings),
        )

    _require(settings.zhipu_api_key, "GLM_API_KEY", provider)
    return build_zhipu_stt(
        settings,
        model=model or ZHIPU_ASR_DEFAULT_MODEL,
        language_hint=language_hint,
    )


def _build_cloud_stt(settings: Settings, cloud: CloudProviderConfig) -> STTService:
    provider = cloud.transcription.provider or "zhipu"
    return _build_cloud_stt_for_provider(settings, provider, cloud)


def _pcm_to_wav(pcm_bytes: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setsampwidth(2)
        wav.setnchannels(1)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm_bytes)
    return buf.getvalue()


class PooledSTTService(STTService):
    """Priority-ordered cloud STT pool with automatic failover & cooldown.

    Always maintains a VAD-delimited PCM utterance buffer alongside the
    highest-priority healthy provider:
    - For segmented HTTP providers (`zhipu`, `minimax`, `openrouter`), runs
      candidates in strict priority order on the captured WAV utterance until one
      succeeds without emitting an `ErrorFrame`.
    - For streaming WebSocket primaries (`assemblyai`, `deepgram`), forwards live
      frames to the streaming service; if it errors or finishes the turn with no
      transcript on non-trivial audio, immediately fails over to the backup
      segmented providers using the already-buffered WAV utterance.
    """

    def __init__(
        self,
        *,
        providers: list[str],
        factory_for: Callable[[str], STTService],
        health: ProviderPoolHealth | None = None,
        attempt_timeout_s: float = DEFAULT_STT_ATTEMPT_TIMEOUT_S,
        streaming_grace_s: float = DEFAULT_STREAMING_FALLBACK_GRACE_S,
        gateway_url: str | None = None,
        routing_policy: RoutingPolicy | None = None,
        language_hint: str | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("settings", STTSettings(model="pooled", language=None))
        super().__init__(**kwargs)
        self._providers = list(providers)
        self._factory_for = factory_for
        self._health = health or TRANSCRIPTION_POOL_HEALTH
        self._attempt_timeout_s = attempt_timeout_s
        self._streaming_grace_s = streaming_grace_s
        self._gateway_url = gateway_url
        self._routing_policy = routing_policy or RoutingPolicy(strategy="strict_priority")
        self._language_hint = language_hint

        self._audio_buffer = bytearray()
        self._audio_buffer_size_1s = 0
        self._user_speaking = False

        self._setup_params: FrameProcessorSetup | None = None
        self._active_streaming_pid: str | None = None
        self._active_streaming: STTService | None = None
        self._streaming_started = False
        self._segmented_services: dict[str, SegmentedSTTService] = {}
        self._turn_started_at = 0.0
        self._turn_got_transcript = False
        self._turn_primary_failed = False
        self._turn_event = asyncio.Event()

    def can_generate_metrics(self) -> bool:
        return True

    @property
    def priority_providers(self) -> list[str]:
        return list(self._providers)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, DiscardTurnAudioFrame):
            self._user_speaking = False
            self._audio_buffer.clear()
            self._turn_got_transcript = False
            self._turn_primary_failed = False
            self._turn_event.set()
            await self.push_frame(frame, direction)
            return
        await super().process_frame(frame, direction)

    async def setup(self, setup: FrameProcessorSetup) -> None:
        self._setup_params = setup
        await super().setup(setup)

    async def start(self, frame: StartFrame) -> None:
        await super().start(frame)
        rate = self.sample_rate or 16000
        self._audio_buffer_size_1s = rate * 2
        await self._ensure_streaming_primary(frame)

    async def _cleanup_segmented_services(self) -> None:
        services = list(self._segmented_services.values())
        self._segmented_services.clear()
        for svc in services:
            try:
                await svc.cleanup()
            except Exception:
                pass

    async def stop(self, frame: EndFrame) -> None:
        await self._stop_streaming_primary(frame)
        await self._cleanup_segmented_services()
        await super().stop(frame)

    async def cancel(self, frame: CancelFrame) -> None:
        if self._active_streaming is not None:
            try:
                await self._active_streaming.process_frame(frame, FrameDirection.DOWNSTREAM)
                await self._active_streaming.cleanup()
            except Exception:
                pass
            self._active_streaming = None
            self._active_streaming_pid = None
        await self._cleanup_segmented_services()
        await super().cancel(frame)

    def _ranked_provider_ids(self) -> list[str]:
        ranked = self._health.rank_candidates(
            "transcription", self._providers, self._routing_policy
        )
        return [str(row["provider"]) for row in ranked]

    async def _ensure_streaming_primary(self, start_frame: StartFrame | None = None) -> None:
        candidates = self._ranked_provider_ids()
        if not candidates:
            return
        top_pid = candidates[0]
        if top_pid not in STREAMING_STT_PROVIDERS:
            if self._active_streaming is not None:
                await self._stop_streaming_primary(EndFrame())
            return
        if self._active_streaming is not None and self._active_streaming_pid == top_pid:
            return
        if self._active_streaming is not None:
            await self._stop_streaming_primary(EndFrame())
        candidate = self._factory_for(top_pid)
        if isinstance(candidate, SegmentedSTTService):
            # Guard in case a custom/mock factory yields a SegmentedSTTService.
            try:
                await candidate.cleanup()
            except Exception:
                pass
            return

        pool_self = self

        async def _intercept_push(frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM) -> None:
            if isinstance(frame, TranscriptionFrame) and frame.text.strip():
                pool_self._turn_got_transcript = True
                elapsed_ms = (
                    (time.monotonic() - pool_self._turn_started_at) * 1000.0
                    if pool_self._turn_started_at > 0
                    else None
                )
                pool_self._health.record_success(top_pid, elapsed_ms)
                pool_self._turn_event.set()
                await pool_self.push_frame(frame, direction)
            elif isinstance(frame, ErrorFrame):
                pool_self._turn_primary_failed = True
                pool_self._health.record_failure(top_pid, frame.error)
                pool_self._turn_event.set()
                logger.warning(
                    f"[stt-pool] streaming primary={top_pid} errored ({frame.error}); "
                    "turn will fail over to buffered backup pool"
                )
            elif isinstance(frame, TranscriptionFrame):
                await pool_self.push_frame(frame, direction)

        candidate.push_frame = _intercept_push  # type: ignore[method-assign]
        if self._setup_params is not None:
            await candidate.setup(self._setup_params)
        if start_frame is not None:
            await candidate.process_frame(start_frame, FrameDirection.DOWNSTREAM)
        self._active_streaming = candidate
        self._active_streaming_pid = top_pid
        self._streaming_started = True

    async def _stop_streaming_primary(self, frame: EndFrame) -> None:
        if self._active_streaming is not None:
            try:
                await self._active_streaming.process_frame(frame, FrameDirection.DOWNSTREAM)
                await self._active_streaming.cleanup()
            except Exception:
                pass
            self._active_streaming = None
            self._active_streaming_pid = None
            self._streaming_started = False

    async def _handle_vad_user_started_speaking(
        self, frame: VADUserStartedSpeakingFrame
    ) -> None:
        await super()._handle_vad_user_started_speaking(frame)
        self._user_speaking = True
        self._turn_started_at = time.monotonic()
        self._turn_got_transcript = False
        self._turn_primary_failed = False
        self._turn_event.clear()
        await self._ensure_streaming_primary(
            StartFrame(audio_in_sample_rate=self.sample_rate or 16000)
            if not self._streaming_started
            else None
        )
        if self._active_streaming is not None and not self._turn_primary_failed:
            try:
                await self._active_streaming.process_frame(frame, FrameDirection.DOWNSTREAM)
            except Exception as exc:
                self._turn_primary_failed = True
                if self._active_streaming_pid:
                    self._health.record_failure(self._active_streaming_pid, str(exc))

    async def _handle_vad_user_stopped_speaking(
        self, frame: VADUserStoppedSpeakingFrame
    ) -> None:
        await super()._handle_vad_user_stopped_speaking(frame)
        self._user_speaking = False
        pcm_bytes = bytes(self._audio_buffer)
        self._audio_buffer.clear()
        rate = self.sample_rate or 16000
        wav_bytes = _pcm_to_wav(pcm_bytes, rate)

        if self._active_streaming is not None and not self._turn_primary_failed:
            try:
                await self._active_streaming.process_frame(frame, FrameDirection.DOWNSTREAM)
                if not self._turn_got_transcript and len(pcm_bytes) >= _MIN_FALLBACK_SPEECH_PCM_BYTES:
                    try:
                        await asyncio.wait_for(
                            self._turn_event.wait(), timeout=self._streaming_grace_s
                        )
                    except TimeoutError:
                        pass
            except Exception as exc:
                self._turn_primary_failed = True
                if self._active_streaming_pid:
                    self._health.record_failure(self._active_streaming_pid, str(exc))

            if self._turn_got_transcript and not self._turn_primary_failed:
                return
            if not self._turn_primary_failed and len(pcm_bytes) >= _MIN_FALLBACK_SPEECH_PCM_BYTES:
                if self._active_streaming_pid:
                    self._health.record_failure(
                        self._active_streaming_pid, "no transcript received before timeout"
                    )
                self._turn_primary_failed = True
            if len(pcm_bytes) < _MIN_FALLBACK_SPEECH_PCM_BYTES and not self._turn_primary_failed:
                return

        if len(pcm_bytes) == 0:
            return

        exclude = self._active_streaming_pid if self._turn_primary_failed else None
        await self._run_segmented_pool(wav_bytes, rate=rate, exclude_pid=exclude)

    async def process_audio_frame(self, frame: AudioRawFrame, direction: FrameDirection) -> None:
        if hasattr(frame, "user_id"):
            self._user_id = frame.user_id
        else:
            self._user_id = ""

        self._audio_buffer += frame.audio
        if (
            not self._user_speaking
            and self._audio_buffer_size_1s > 0
            and len(self._audio_buffer) > self._audio_buffer_size_1s
        ):
            discarded = len(self._audio_buffer) - self._audio_buffer_size_1s
            self._audio_buffer = self._audio_buffer[discarded:]

        if self._active_streaming is not None and not self._turn_primary_failed:
            try:
                await self._active_streaming.process_frame(frame, direction)
            except Exception as exc:
                self._turn_primary_failed = True
                if self._active_streaming_pid:
                    self._health.record_failure(self._active_streaming_pid, str(exc))
                self._turn_event.set()

    async def _run_segmented_pool(
        self,
        wav_bytes: bytes,
        *,
        rate: int,
        exclude_pid: str | None = None,
    ) -> None:
        audio_ms = _wav_audio_ms(wav_bytes, rate)

        if self._gateway_url and exclude_pid is None:
            started = time.monotonic()
            try:
                gw_result = await transcribe_via_gateway(
                    self._gateway_url,
                    wav_bytes=wav_bytes,
                    language_hint=self._language_hint,
                    profile=self._routing_policy.profile,
                )
                gw_pid = str(gw_result.get("provider") or "")
                text = str(gw_result.get("text") or "").strip()
                elapsed_ms = (time.monotonic() - started) * 1000.0
                if gw_pid:
                    self._health.record_success(gw_pid, elapsed_ms)
                if text:
                    from pipecat.utils.time import time_now_iso8601

                    tf = TranscriptionFrame(
                        text, self._user_id, time_now_iso8601(), result=gw_result
                    )
                    tf.finalized = True
                    await self.push_frame(tf, FrameDirection.DOWNSTREAM)
                    return
                # The gateway answered but heard nothing. That is a legitimate
                # result for silence, but it is also exactly what an empty or
                # mis-routed upload looks like -- so say so instead of silently
                # ending the turn, and let the Python pool (a superset of the
                # gateway's providers) take a second look at real speech.
                logger.warning(
                    f"[stt-pool] gateway provider={gw_pid or 'unknown'} returned an empty "
                    f"transcript for {audio_ms:.0f}ms of audio; trying Python pool"
                )
                if len(wav_bytes) - _WAV_HEADER_BYTES < _MIN_FALLBACK_SPEECH_PCM_BYTES:
                    return
            except GatewayUnavailableError as exc:
                logger.debug(
                    f"[stt-pool] Rust gateway unavailable ({exc}); falling back to Python pool"
                )
            except Exception as exc:
                logger.warning(
                    f"[stt-pool] Rust gateway failed ({exc}); falling back to Python pool"
                )

        candidates = [
            pid
            for pid in self._ranked_provider_ids()
            if pid != exclude_pid
        ]
        failures: list[str] = []
        empty_pids: list[str] = []

        for idx, pid in enumerate(candidates):
            candidate = self._segmented_services.get(pid)
            if candidate is None:
                built = self._factory_for(pid)
                if not isinstance(built, SegmentedSTTService):
                    try:
                        await built.cleanup()
                    except Exception:
                        pass
                    continue
                candidate = built
                self._segmented_services[pid] = candidate

            candidate._sample_rate = rate
            candidate._user_id = self._user_id
            started = time.monotonic()
            emitted_frames: list[TranscriptionFrame] = []
            try:
                async def _consume() -> None:
                    async for out in candidate.run_stt(wav_bytes):
                        if isinstance(out, ErrorFrame):
                            raise RuntimeError(out.error)
                        if isinstance(out, TranscriptionFrame) and out.text.strip():
                            out.finalized = True
                            emitted_frames.append(out)

                await asyncio.wait_for(_consume(), timeout=self._attempt_timeout_s)
                elapsed_ms = (time.monotonic() - started) * 1000.0
                self._health.record_success(pid, elapsed_ms)
                if not emitted_frames:
                    # Provider worked but heard nothing: not a failure (silence is
                    # legal), yet it must not end the turn silently -- a later
                    # provider may still transcribe the same utterance.
                    empty_pids.append(pid)
                    next_pid = candidates[idx + 1] if idx + 1 < len(candidates) else "none"
                    logger.warning(
                        f"[stt-pool] provider={pid} returned an empty transcript for "
                        f"{audio_ms:.0f}ms of audio, next_priority={next_pid}"
                    )
                    continue
                for tf in emitted_frames:
                    await self.push_frame(tf, FrameDirection.DOWNSTREAM)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._segmented_services.pop(pid, None)
                try:
                    await candidate.cleanup()
                except Exception:
                    pass
                err_msg = str(exc)
                self._health.record_failure(pid, err_msg)
                failures.append(f"{pid}: {err_msg}")
                next_pid = candidates[idx + 1] if idx + 1 < len(candidates) else "none"
                logger.warning(
                    f"[stt-pool] provider={pid} failed ({err_msg}), next_priority={next_pid}"
                )

        if empty_pids:
            logger.warning(
                f"[stt-pool] no provider heard speech in {audio_ms:.0f}ms of audio "
                f"(empty transcripts from: {', '.join(empty_pids)})"
            )
        if failures:
            await self.push_frame(
                ErrorFrame(error=f"All pooled STT providers failed: {'; '.join(failures)}"),
                FrameDirection.DOWNSTREAM,
            )

    async def run_stt(self, audio: bytes):
        # Satisfies STTService's abstract method; segmentation & pooling run in process_frame.
        if False:
            yield Frame()


def build_stt(settings: Settings) -> STTService:
    """Build the configured STT provider (or priority-ordered cloud STT pool)."""
    engine = select_engine(settings)
    if engine == "offline":
        return build_local_stt(settings)
    if _uses_omlx(settings):
        model_type = omlx_config_model_type(settings, settings.omlx_stt_model)
        values = values_for(f"omlx:{model_type}", load_model_settings()) if model_type else {}
        return build_mlx_stt(settings, language_hint=values.get("language_hint"))

    providers = load_model_providers()
    cloud = providers.cloud
    pool = stt_priority_order(settings)
    if not pool:
        return _build_cloud_stt(settings, cloud)

    policy = resolve_routing_policy(settings, providers)
    values = values_for("cloud:transcription", load_model_settings())
    return PooledSTTService(
        providers=pool,
        factory_for=lambda pid: _build_cloud_stt_for_provider(settings, pid, cloud),
        attempt_timeout_s=max(1.0, policy.attempt_timeout_asr_ms / 1000.0),
        gateway_url=settings.model_gateway_url if settings.model_gateway_enabled else None,
        routing_policy=policy,
        language_hint=values.get("language_hint"),
    )
