"""Pure speech media plane for one realtime WebRTC connection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from fastapi import WebSocket
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport

from app.config import Settings
from app.gateway_client import GatewayTtsResult
from app.latency import build_latency_observer
from app.model_providers import load_model_providers, resolve_routing_policy
from app.model_settings import load_model_settings, values_for
from app.providers import build_stt, build_tts, select_engine

from .audio_denoise import build_local_denoise_filter
from .audio_gate import (
    ClientControlBridgeProcessor,
    MicGateProcessor,
    TTSOutputGateProcessor,
    VadTurnFramesProcessor,
)
from .device_wire import PacedDeviceWebsocketTransport
from .events import EventSequence, RealtimeEvent
from .pre_synth_queue import PreSynthQueueProcessor
from .session_ledger import ConversationSessionLedger
from .speech_queue import SpeechQueue
from .standalone_tts import DirectGatewayTTSConfig, StandaloneTTS
from .transcription import EventSink, SpeechInputProcessor, TranscriptEventProcessor
from .turn_detection import SEMANTIC_BUFFER_FLUSH_TIMEOUT_SECONDS, SemanticBufferProcessor
from .voice_activity import VoiceActivityEventProcessor

if TYPE_CHECKING:
    from pipecat.audio.vad.silero import SileroVADAnalyzer


def _ignore_event(_event: RealtimeEvent) -> None:
    return None


def build_auto_vad_analyzer(settings: Settings) -> SileroVADAnalyzer:
    """The Silero VAD that decides where a user turn ends in auto mode.

    Pipecat's default stop_secs (0.2s) closes a speech segment at any short
    breath, so one sentence such as "你好，请用一句话介绍你自己" was transcribed and
    answered as two turns. TURN_END_SILENCE_SECS (default 0.5s) is how long the
    line must stay quiet before the user counts as done. Barge-in starts on VAD
    start events, which this does not change.
    """
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    return SileroVADAnalyzer(params=VADParams(stop_secs=settings.turn_end_silence_secs))


def _build_direct_gateway_resolver(
    settings: Settings,
    *,
    session_ledger: ConversationSessionLedger | None,
    endpoint_key_provider: Callable[[], str] | None,
) -> tuple[Callable[[], DirectGatewayTTSConfig | None], Callable[[GatewayTtsResult], None]]:
    """Resolve session-pinned Rust gateway TTS params and record the winning voice."""

    def _resolve() -> DirectGatewayTTSConfig | None:
        if not settings.model_gateway_enabled or not settings.model_gateway_url:
            return None
        if select_engine(settings) != "cloud":
            return None
        if getattr(settings, "tts_provider", "") == "omlx":
            return None

        providers = load_model_providers()
        policy = resolve_routing_policy(settings, providers)
        cloud_speech = providers.cloud.speech
        values = values_for("cloud:speech", load_model_settings())

        preferred_provider = cloud_speech.provider or "minimax"
        model = cloud_speech.model
        voice = values.get("voice")

        if session_ledger is not None and endpoint_key_provider is not None:
            endpoint_key = endpoint_key_provider()
            active = session_ledger.current_session(endpoint_key)
            if active is not None and active.pinned_tts_provider:
                preferred_provider = active.pinned_tts_provider
                if active.pinned_tts_model:
                    model = active.pinned_tts_model
                if not voice and active.pinned_tts_voice:
                    voice = active.pinned_tts_voice

        return DirectGatewayTTSConfig(
            gateway_url=settings.model_gateway_url,
            profile=policy.profile,
            preferred_provider=preferred_provider,
            disable_hedge=True,
            model=model,
            voice=voice,
            speed=values.get("speed"),
            pitch=values.get("pitch"),
            volume=values.get("volume"),
            language_boost=values.get("language_boost"),
            english_normalization=values.get("english_normalization"),
            instructions=values.get("instructions_template"),
        )

    def _on_selected(meta: GatewayTtsResult) -> None:
        if session_ledger is None or endpoint_key_provider is None:
            return
        if not meta.provider or meta.provider == "unknown":
            return
        session_ledger.pin_tts(
            endpoint_key_provider(),
            provider=meta.provider,
            model=meta.model or None,
            voice=meta.voice or None,
        )

    return _resolve, _on_selected


def build_transport_media_pipeline(
    transport: BaseTransport,
    settings: Settings,
    agent_link: object | None,
    event_sink: EventSink | None = None,
    speech_queue: SpeechQueue | None = None,
    *,
    turn_mode_override: str | None = None,
    output_sample_rate: int | None = None,
    mic_close_grace_seconds: float | None = None,
    sequence: EventSequence | None = None,
    session_ledger: ConversationSessionLedger | None = None,
    endpoint_key_provider: Callable[[], str] | None = None,
) -> tuple[Pipeline, dict[str, object]]:
    """Build the STT -> agent-link -> TTS media plane over any Pipecat transport."""
    stt = build_stt(settings)
    sink = event_sink or _ignore_event
    # One sequence for every event this process originates (or per connection
    # when callers don't share one), so the sidecar sees gap-free numbering.
    sequence = sequence if sequence is not None else EventSequence()
    transcript_events = TranscriptEventProcessor(sink, sequence)
    voice_activity = VoiceActivityEventProcessor(sink, sequence)
    speech_queue = speech_queue if speech_queue is not None else SpeechQueue()
    gw_resolver, gw_on_selected = _build_direct_gateway_resolver(
        settings,
        session_ledger=session_ledger,
        endpoint_key_provider=endpoint_key_provider,
    )

    def _build_standalone_tts() -> StandaloneTTS:
        if output_sample_rate is not None:
            return StandaloneTTS(
                lambda: build_tts(settings, sample_rate=output_sample_rate),
                sample_rate=output_sample_rate,
                direct_gateway_resolver=gw_resolver,
                on_gateway_selected=gw_on_selected,
            )
        return StandaloneTTS(
            lambda: build_tts(settings),
            direct_gateway_resolver=gw_resolver,
            on_gateway_selected=gw_on_selected,
        )

    processors: list[object] = [
        transport.input(),
        stt,
        voice_activity,
        SemanticBufferProcessor(flush_timeout=SEMANTIC_BUFFER_FLUSH_TIMEOUT_SECONDS),
        transcript_events,
        SpeechInputProcessor(agent_link),
        # PreSynthQueueProcessor replaces the old SpeechQueueProcessor +
        # inline TTS stage: it synthesizes speech requests concurrently
        # (N independent TTS connections) and plays audio in request order,
        # so sentence B does not wait for sentence A's synthesis to finish.
        PreSynthQueueProcessor(speech_queue, tts_factory=_build_standalone_tts),
        transport.output(),
    ]
    effective_turn_mode = turn_mode_override if turn_mode_override in ("manual", "auto") else settings.turn_mode
    if effective_turn_mode == "manual":
        mic_gate = (
            MicGateProcessor(close_grace_seconds=mic_close_grace_seconds)
            if mic_close_grace_seconds is not None
            else MicGateProcessor()
        )
        processors.insert(1, mic_gate)
        processors.insert(-1, TTSOutputGateProcessor())
    elif effective_turn_mode == "auto":
        from pipecat.processors.audio.vad_processor import VADProcessor

        processors.insert(1, VADProcessor(vad_analyzer=build_auto_vad_analyzer(settings)))
        # VADProcessor only emits VAD* frames; barge-in needs the user-turn frames.
        processors.insert(2, VadTurnFramesProcessor())

    # Translate client control messages (e.g. UI Allow/Deny clicks, explicit
    # interrupt) ahead of MicGateProcessor/VADProcessor in both WebRTC and
    # device WebSocket pipelines.
    processors.insert(
        1,
        ClientControlBridgeProcessor(
            sink,
            sequence,
            on_interrupt=lambda: speech_queue.cancel_current("user_interrupt"),
        ),
    )

    return Pipeline(processors), {
        "transport": transport,
        "stt": stt,
        "transcript_events": transcript_events,
        "voice_activity": voice_activity,
        "speech_queue": speech_queue,
    }


def build_media_pipeline(
    connection: SmallWebRTCConnection,
    settings: Settings,
    agent_link: object | None,
    event_sink: EventSink | None = None,
    speech_queue: SpeechQueue | None = None,
    *,
    sequence: EventSequence | None = None,
    session_ledger: ConversationSessionLedger | None = None,
    endpoint_key_provider: Callable[[], str] | None = None,
) -> tuple[Pipeline, dict[str, object]]:
    """Build the STT -> agent-link -> TTS media plane for one WebRTC connection."""
    audio_in_filter = build_local_denoise_filter(settings)
    transport = SmallWebRTCTransport(
        webrtc_connection=connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_filter=audio_in_filter,
        ),
    )
    return build_transport_media_pipeline(
        transport,
        settings,
        agent_link,
        event_sink=event_sink,
        speech_queue=speech_queue,
        sequence=sequence,
        session_ledger=session_ledger,
        endpoint_key_provider=endpoint_key_provider,
    )


def build_device_websocket_pipeline(
    websocket: WebSocket,
    settings: Settings,
    agent_link: object | None,
    serializer: FrameSerializer,
    event_sink: EventSink | None = None,
    speech_queue: SpeechQueue | None = None,
    *,
    turn_mode: str = "manual",
    sample_rate: int = 16000,
    packet_bytes: int = 1280,
    sequence: EventSequence | None = None,
    session_ledger: ConversationSessionLedger | None = None,
    endpoint_key_provider: Callable[[], str] | None = None,
) -> tuple[Pipeline, dict[str, object]]:
    """Build the media plane for a hardware device over FastAPI WebSocket."""
    chunks_10ms = max(2, packet_bytes // max(1, (sample_rate // 100) * 2))
    audio_in_filter = build_local_denoise_filter(settings)
    transport = PacedDeviceWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_in_sample_rate=sample_rate,
            audio_in_channels=1,
            audio_in_filter=audio_in_filter,
            audio_out_enabled=True,
            audio_out_sample_rate=sample_rate,
            audio_out_channels=1,
            audio_out_10ms_chunks=chunks_10ms,
            add_wav_header=False,
            fixed_audio_packet_size=packet_bytes,
            serializer=serializer,
        ),
    )
    return build_transport_media_pipeline(
        transport,
        settings,
        agent_link,
        event_sink=event_sink,
        speech_queue=speech_queue,
        turn_mode_override=turn_mode,
        output_sample_rate=sample_rate,
        mic_close_grace_seconds=0.02,
        sequence=sequence,
        session_ledger=session_ledger,
        endpoint_key_provider=endpoint_key_provider,
    )


def _worker_from_pipeline(
    pipeline: Pipeline,
    resources: dict[str, object],
    speech_queue_sink: list[SpeechQueue] | None,
    *,
    cancel_on_idle_timeout: bool = True,
) -> PipelineWorker:
    if speech_queue_sink is not None:
        speech_queue_sink.append(resources["speech_queue"])  # type: ignore[arg-type]
    return PipelineWorker(
        pipeline,
        cancel_on_idle_timeout=cancel_on_idle_timeout,
        observers=[build_latency_observer()],
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
    )


def build_pipeline_worker(
    webrtc_connection: SmallWebRTCConnection,
    settings: Settings,
    agent_link: object | None = None,
    event_sink: EventSink | None = None,
    *,
    speech_queue_sink: list[SpeechQueue] | None = None,
    sequence: EventSequence | None = None,
    session_ledger: ConversationSessionLedger | None = None,
    endpoint_key_provider: Callable[[], str] | None = None,
) -> PipelineWorker:
    pipeline, resources = build_media_pipeline(
        webrtc_connection,
        settings,
        agent_link,
        event_sink=event_sink,
        sequence=sequence,
        session_ledger=session_ledger,
        endpoint_key_provider=endpoint_key_provider,
    )
    return _worker_from_pipeline(
        pipeline,
        resources,
        speech_queue_sink,
        cancel_on_idle_timeout=False,
    )


def build_device_websocket_worker(
    websocket: WebSocket,
    settings: Settings,
    serializer: FrameSerializer,
    agent_link: object | None = None,
    event_sink: EventSink | None = None,
    *,
    speech_queue_sink: list[SpeechQueue] | None = None,
    transport_sink: list[FastAPIWebsocketTransport] | None = None,
    turn_mode: str = "manual",
    sequence: EventSequence | None = None,
    session_ledger: ConversationSessionLedger | None = None,
    endpoint_key_provider: Callable[[], str] | None = None,
) -> PipelineWorker:
    pipeline, resources = build_device_websocket_pipeline(
        websocket,
        settings,
        agent_link,
        serializer,
        event_sink=event_sink,
        turn_mode=turn_mode,
        sequence=sequence,
        session_ledger=session_ledger,
        endpoint_key_provider=endpoint_key_provider,
    )
    if transport_sink is not None:
        transport_sink.append(resources["transport"])  # type: ignore[arg-type]
    return _worker_from_pipeline(
        pipeline,
        resources,
        speech_queue_sink,
        cancel_on_idle_timeout=False,
    )
