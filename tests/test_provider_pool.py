"""Unit tests for priority-ordered TTS and ASR provider pooling."""

from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pipecat.frames.frames import (
    EndFrame,
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    TTSAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.stt_service import SegmentedSTTService, STTService
from pipecat.services.tts_service import TTSService
from pipecat.workers.runner import WorkerRunner

from app import model_providers as model_providers_module
from app.config import load_settings
from app.gateway_client import GatewayTtsResult, GatewayUnavailableError
from app.model_providers import (
    CloudCapabilityConfig,
    CloudProviderConfig,
    ModelProviders,
    apply_partial_update,
    effective_providers_payload,
    load_model_providers,
    resolve_capability_priority,
    save_model_providers,
)
from app.provider_pool import ProviderPoolHealth, RoutingPolicy
from app.providers.speech import PooledTTSService, build_tts, tts_priority_order
from app.providers.transcription import PooledSTTService, build_stt, stt_priority_order
from app.realtime.standalone_tts import StandaloneTTS


class _FakePipelineTTS(TTSService):
    def __init__(self, name: str, *, fail: bool = False) -> None:
        super().__init__(sample_rate=24000, push_start_frame=True, push_stop_frames=True)
        self.pid = name
        self._fail = fail

    async def run_tts(self, text: str, context_id: str):
        if self._fail:
            yield ErrorFrame(error=f"{self.pid} failed")
            return
        yield TTSAudioRawFrame(
            audio=f"{self.pid}:{text}".encode(),
            sample_rate=24000,
            num_channels=1,
            context_id=context_id,
        )


class _FakeSegmentedSTT(SegmentedSTTService):
    def __init__(self, pid: str, *, text: str = "", error: str | None = None) -> None:
        super().__init__()
        self.pid = pid
        self._text = text
        self._error = error
        self.seen_wavs: list[bytes] = []

    async def run_stt(self, audio: bytes):
        self.seen_wavs.append(audio)
        if self._error:
            yield ErrorFrame(error=self._error)
            return
        if self._text:
            yield TranscriptionFrame(self._text, self._user_id, "2026-01-01T00:00:00Z")


class _FakeStreamingSTT(STTService):
    def __init__(self, *, emit_error: bool = False, emit_text: str | None = None) -> None:
        super().__init__()
        self._emit_error = emit_error
        self._emit_text = emit_text

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._emit_error:
                await self.push_frame(ErrorFrame(error="ws disconnected"), direction)
            elif self._emit_text:
                await self.push_frame(
                    TranscriptionFrame(self._emit_text, "", "2026-01-01T00:00:00Z"),
                    direction,
                )

    async def run_stt(self, audio: bytes):
        if False:
            yield Frame()


class _DownstreamCollector(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.frames: list[Frame] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        await self.push_frame(frame, direction)


def test_priority_resolution_prefers_primary_then_configured_then_defaults() -> None:
    settings = load_settings()
    providers = ModelProviders(
        mode="cloud",
        cloud=CloudProviderConfig(
            speech=CloudCapabilityConfig(
                provider="mimo",
                model="mimo-v2.5-tts",
                priority=["cartesia", "minimax", "mimo", "unknown"],
            ),
            transcription=CloudCapabilityConfig(
                provider="zhipu",
                priority=["minimax", "assemblyai"],
            ),
        ),
    )

    speech_order = resolve_capability_priority(settings, "speech", providers)
    stt_order = resolve_capability_priority(settings, "transcription", providers)

    assert speech_order[:3] == ["mimo", "cartesia", "minimax"]
    assert "unknown" not in speech_order
    assert stt_order[:3] == ["zhipu", "minimax", "assemblyai"]


def test_configured_pools_include_mimo_when_api_key_set() -> None:
    base = load_settings()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "model_providers.json"
        path.write_text(
            json.dumps(
                {
                    "mode": "cloud",
                    "cloud": {
                        "speech": {
                            "provider": "mimo",
                            "model": "mimo-v2.5-tts",
                            "priority": ["mimo", "minimax", "cartesia", "edge_tts"],
                        },
                        "transcription": {
                            "provider": "zhipu",
                            "model": "glm-asr-2512",
                            "priority": ["zhipu", "minimax", "assemblyai"],
                        },
                    },
                }
            )
        )
        with patch.object(model_providers_module, "_DEFAULT_PATH", path):
            settings = replace(
                base,
                engine="cloud",
                mimo_api_key="mimo-key",
                minimax_api_key="mm-key",
                cartesia_api_key="",
                zhipu_api_key="zp-key",
                assemblyai_api_key="aai-key",
                deepgram_api_key="",
                openrouter_api_key="",
                openrouter_tts_models=[],
                openrouter_asr_models=[],
                voxcpm2_cuda_base_url="",
            )
            assert tts_priority_order(settings) == ["mimo", "minimax", "edge_tts"]
            assert stt_priority_order(settings) == ["zhipu", "minimax", "assemblyai", "mimo"]
            payload = effective_providers_payload(settings)
            assert payload["cloud"]["speech"]["configured_pool"] == [
                "mimo",
                "minimax",
                "edge_tts",
            ]
            assert payload["routing"]["profile"] == "zh-en-mixed"
            tts = build_tts(settings)
            stt = build_stt(settings)
            assert isinstance(tts, PooledTTSService)
            assert isinstance(stt, PooledSTTService)
            assert tts._routing_policy.strategy == "adaptive_mandarin_hedged"
            assert stt._routing_policy.strategy == "adaptive_mandarin_hedged"
            assert payload["cloud"]["transcription"]["recommended_order"][-1] == "assemblyai"


def test_pooled_tts_fails_over_by_priority_and_cools_down_broken_provider() -> None:
    now = [100.0]
    health = ProviderPoolHealth(clock=lambda: now[0], base_cooldown_s=30.0)
    calls: list[str] = []

    def factory(pid: str) -> TTSService:
        calls.append(pid)
        return _FakePipelineTTS(pid, fail=(pid == "mimo"))

    async def _run() -> None:
        pool = PooledTTSService(
            providers=["mimo", "minimax", "cartesia"],
            factory_for=factory,
            health=health,
        )
        standalone = StandaloneTTS(lambda: pool)
        chunks1 = [c.audio async for c in standalone.run_tts("你好", "0")]
        assert chunks1 == [b"minimax:\xe4\xbd\xa0\xe5\xa5\xbd"]
        assert calls == ["mimo", "minimax"]
        assert not health.is_available("mimo")

        # Next utterance skips cooled-down mimo and routes directly to minimax
        calls.clear()
        chunks2 = [c.audio async for c in standalone.run_tts("再见", "1")]
        assert chunks2 == [b"minimax:\xe5\x86\x8d\xe8\xa7\x81"]
        assert calls == ["minimax"]

        # Once cooldown expires, mimo is retried first again
        now[0] += 35.0
        assert health.is_available("mimo")

    asyncio.run(_run())


def test_quota_and_auth_errors_apply_long_cooldown() -> None:
    now = [100.0]
    health = ProviderPoolHealth(clock=lambda: now[0], base_cooldown_s=15.0, quota_cooldown_s=1800.0)
    health.record_failure("zhipu", "Error code: 429 - {'code': '1113', 'message': '余额不足'}")
    health.record_failure("other", "503 upstream timeout")
    assert not health.is_available("zhipu")
    assert not health.is_available("other")

    now[0] += 20.0
    assert health.is_available("other")
    assert not health.is_available("zhipu")

    now[0] += 1800.0
    assert health.is_available("zhipu")


def test_pooled_stt_fails_over_segmented_and_streaming_to_buffered_backup() -> None:
    health = ProviderPoolHealth()
    attempts: list[str] = []
    captured_wavs: list[bytes] = []

    def segmented_factory(pid: str) -> STTService:
        attempts.append(pid)
        if pid == "zhipu":
            svc = _FakeSegmentedSTT("zhipu", error="503 unavailable")
        else:
            svc = _FakeSegmentedSTT("minimax", text="打开空调")
        captured_wavs.extend(svc.seen_wavs)
        return svc

    async def _drive_stt_pipeline(pool: PooledSTTService, audio: bytes) -> list[Frame]:
        collector = _DownstreamCollector()
        worker = PipelineWorker(
            Pipeline([pool, collector]),
            cancel_on_idle_timeout=False,
            params=PipelineParams(audio_in_sample_rate=16000),
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        await worker.queue_frame(VADUserStartedSpeakingFrame())
        await worker.queue_frame(InputAudioRawFrame(audio=audio, sample_rate=16000, num_channels=1))
        await worker.queue_frame(VADUserStoppedSpeakingFrame())
        await worker.queue_frame(EndFrame())
        await runner.run()
        return collector.frames

    async def _run_segmented() -> None:
        pool = PooledSTTService(
            providers=["zhipu", "minimax"],
            factory_for=segmented_factory,
            health=health,
        )
        frames = await _drive_stt_pipeline(pool, b"\x01\x02" * 2400)

        tfs = [f for f in frames if isinstance(f, TranscriptionFrame)]
        assert len(tfs) == 1
        assert tfs[0].text == "打开空调"
        assert tfs[0].finalized is True
        assert attempts == ["zhipu", "minimax"]

    asyncio.run(_run_segmented())

    # Streaming WS failure seamlessly recovers using the same turn's buffered PCM WAV
    stream_health = ProviderPoolHealth()
    stream_attempts: list[str] = []

    def streaming_factory(pid: str) -> STTService:
        stream_attempts.append(pid)
        if pid == "assemblyai":
            return _FakeStreamingSTT(emit_error=True)
        return _FakeSegmentedSTT("zhipu", text="今天天气怎么样")

    async def _run_streaming_failover() -> None:
        pool = PooledSTTService(
            providers=["assemblyai", "zhipu"],
            factory_for=streaming_factory,
            health=stream_health,
            streaming_grace_s=0.1,
        )
        frames = await _drive_stt_pipeline(pool, b"\x10\x00" * 3200)

        tfs = [f for f in frames if isinstance(f, TranscriptionFrame)]
        assert len(tfs) == 1
        assert tfs[0].text == "今天天气怎么样"
        assert stream_attempts == ["assemblyai", "zhipu"]
        assert not stream_health.is_available("assemblyai")

    asyncio.run(_run_streaming_failover())


def test_mandarin_fitness_and_efficiency_ranking() -> None:
    health = ProviderPoolHealth()
    policy = RoutingPolicy(profile="zh-en-mixed", strategy="adaptive_mandarin_hedged")

    # Even if assemblyai is first in static list, zh-en-mixed demotes it behind native Mandarin ASRs
    asr_ranked = health.rank_candidates(
        "transcription", ["assemblyai", "zhipu", "mimo", "minimax"], policy
    )
    assert asr_ranked[-1]["provider"] == "assemblyai"
    assert asr_ranked[-1]["mandarin_demoted"] is True
    assert asr_ranked[0]["provider"] in ("zhipu", "mimo", "minimax")

    # Live EWMA latency measurements steer speech ranking toward faster healthy provider
    for _ in range(6):
        health.record_success("minimax", 180.0)
        health.record_success("mimo", 1150.0)
    tts_ranked = health.rank_candidates("speech", ["mimo", "minimax"], policy)
    assert tts_ranked[0]["provider"] == "minimax"
    assert float(tts_ranked[0]["efficiency_score"]) > float(tts_ranked[1]["efficiency_score"])


def test_routing_policy_persists_and_merges_partial_updates() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "model_providers.json"
        with patch.object(model_providers_module, "_DEFAULT_PATH", path):
            initial = load_model_providers()
            assert initial.routing.profile == "zh-en-mixed"
            updated = apply_partial_update(
                initial,
                {"routing": {"profile": "zh", "hedge_after_tts_ms": 400}},
            )
            save_model_providers(updated)
            reloaded = load_model_providers()
            assert reloaded.routing.profile == "zh"
            assert reloaded.routing.hedge_after_tts_ms == 400


def test_pooled_tts_uses_gateway_and_falls_back_when_unavailable() -> None:
    health = ProviderPoolHealth()
    fallback_calls: list[str] = []

    def factory(pid: str) -> TTSService:
        fallback_calls.append(pid)
        return _FakePipelineTTS(pid)

    async def _fake_stream(*_args, **_kwargs):
        meta = GatewayTtsResult(
            provider="minimax", model="speech-2.8-hd", ttfb_ms=160, hedged=False, sample_rate=24000
        )
        yield b"\x01\x00\x02\x00", meta

    async def _unavailable_stream(*_args, **_kwargs):
        raise GatewayUnavailableError("down")
        yield  # pragma: no cover

    async def _run() -> None:
        pool = PooledTTSService(
            providers=["minimax", "mimo"],
            factory_for=factory,
            health=health,
            gateway_url="http://127.0.0.1:7862",
        )
        with patch("app.providers.speech.stream_tts_via_gateway", side_effect=_fake_stream):
            frames = [f async for f in pool.run_tts("你好 Rust", "c1")]
        audio_frames = [f for f in frames if isinstance(f, TTSAudioRawFrame)]
        assert len(audio_frames) == 1
        assert audio_frames[0].audio == b"\x01\x00\x02\x00"
        assert fallback_calls == []

        with patch("app.providers.speech.stream_tts_via_gateway", side_effect=_unavailable_stream):
            standalone = StandaloneTTS(lambda: pool)
            chunks = [c.audio async for c in standalone.run_tts("你好", "c2")]
        assert chunks == [b"minimax:\xe4\xbd\xa0\xe5\xa5\xbd"]
        assert fallback_calls == ["minimax"]

    asyncio.run(_run())


def test_pooled_stt_uses_gateway_for_segmented_pool() -> None:
    health = ProviderPoolHealth()

    async def _run() -> None:
        pool = PooledSTTService(
            providers=["minimax", "mimo", "zhipu"],
            factory_for=lambda pid: _FakeSegmentedSTT(pid, text="fallback"),
            health=health,
            gateway_url="http://127.0.0.1:7862",
        )
        collector = _DownstreamCollector()
        worker = PipelineWorker(
            Pipeline([pool, collector]),
            cancel_on_idle_timeout=False,
            params=PipelineParams(audio_in_sample_rate=16000),
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)

        with patch(
            "app.providers.transcription.transcribe_via_gateway",
            return_value={
                "text": "打开 Rust 网关",
                "provider": "mimo",
                "model": "mimo-v2.5-asr",
                "total_ms": 420,
                "hedged": False,
            },
        ):
            await worker.queue_frame(VADUserStartedSpeakingFrame())
            await worker.queue_frame(
                InputAudioRawFrame(audio=b"\x01\x02" * 2400, sample_rate=16000, num_channels=1)
            )
            await worker.queue_frame(VADUserStoppedSpeakingFrame())
            await worker.queue_frame(EndFrame())
            await runner.run()

        tfs = [f for f in collector.frames if isinstance(f, TranscriptionFrame)]
        assert len(tfs) == 1
        assert tfs[0].text == "打开 Rust 网关"

    asyncio.run(_run())


def test_pooled_stt_tries_next_provider_when_one_returns_empty_transcript() -> None:
    """A provider that hears nothing must not end the turn silently.

    Silence from one ASR is not a provider failure, but the next candidate may
    still transcribe the same utterance -- and a dropped turn with no log is
    indistinguishable from a dead microphone.
    """
    health = ProviderPoolHealth()
    attempts: list[str] = []

    def segmented_factory(pid: str) -> STTService:
        attempts.append(pid)
        return _FakeSegmentedSTT(pid, text="" if pid == "minimax" else "明天天气怎么样")

    async def _run() -> None:
        pool = PooledSTTService(
            providers=["minimax", "zhipu"],
            factory_for=segmented_factory,
            health=health,
        )
        collector = _DownstreamCollector()
        worker = PipelineWorker(
            Pipeline([pool, collector]),
            cancel_on_idle_timeout=False,
            params=PipelineParams(audio_in_sample_rate=16000),
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        await worker.queue_frame(VADUserStartedSpeakingFrame())
        await worker.queue_frame(
            InputAudioRawFrame(audio=b"\x01\x02" * 8000, sample_rate=16000, num_channels=1)
        )
        await worker.queue_frame(VADUserStoppedSpeakingFrame())
        await worker.queue_frame(EndFrame())
        await runner.run()

        tfs = [f for f in collector.frames if isinstance(f, TranscriptionFrame)]
        assert [t.text for t in tfs] == ["明天天气怎么样"]
        assert attempts == ["minimax", "zhipu"]
        # An empty transcript is not the provider's fault, so it stays healthy.
        assert health.is_available("minimax")
        assert not [f for f in collector.frames if isinstance(f, ErrorFrame)]

    asyncio.run(_run())


def test_pooled_stt_gateway_empty_transcript_falls_back_to_python_pool() -> None:
    """An empty gateway transcript falls back instead of silently dropping the turn."""
    health = ProviderPoolHealth()
    attempts: list[str] = []

    def segmented_factory(pid: str) -> STTService:
        attempts.append(pid)
        return _FakeSegmentedSTT(pid, text="今天几号")

    async def _run() -> None:
        pool = PooledSTTService(
            providers=["minimax", "mimo"],
            factory_for=segmented_factory,
            health=health,
            gateway_url="http://127.0.0.1:7862",
        )
        collector = _DownstreamCollector()
        worker = PipelineWorker(
            Pipeline([pool, collector]),
            cancel_on_idle_timeout=False,
            params=PipelineParams(audio_in_sample_rate=16000),
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)

        with patch(
            "app.providers.transcription.transcribe_via_gateway",
            return_value={
                "text": "",
                "provider": "minimax",
                "model": "speech-2.8-asr",
                "total_ms": 380,
                "hedged": False,
            },
        ):
            await worker.queue_frame(VADUserStartedSpeakingFrame())
            await worker.queue_frame(
                InputAudioRawFrame(audio=b"\x01\x02" * 8000, sample_rate=16000, num_channels=1)
            )
            await worker.queue_frame(VADUserStoppedSpeakingFrame())
            await worker.queue_frame(EndFrame())
            await runner.run()

        tfs = [f for f in collector.frames if isinstance(f, TranscriptionFrame)]
        assert [t.text for t in tfs] == ["今天几号"]
        assert attempts == ["minimax"]

    asyncio.run(_run())
