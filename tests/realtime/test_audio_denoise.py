"""Unit and integration tests for local 16 kHz / 10 ms input audio denoising."""

from __future__ import annotations

import array
import asyncio
import math
import random
import time
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
from pipecat.frames.frames import (
    FilterEnableFrame,
    FilterUpdateSettingsFrame,
    InputAudioRawFrame,
    StartFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_transport import TransportParams

from app.config import load_settings
from app.realtime.audio_denoise import (
    DENOISE_FRAME_BYTES,
    DENOISE_SAMPLE_RATE,
    LocalDenoiseFilter,
    build_local_denoise_filter,
)
from app.realtime.device_wire import DeviceWebSocketSerializer
from app.realtime.media_pipeline import (
    build_device_websocket_pipeline,
    build_media_pipeline,
)


class _PassthroughProcessor(FrameProcessor):
    async def process_frame(self, frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class _FakeTransport:
    def input(self) -> FrameProcessor:
        return _PassthroughProcessor()

    def output(self) -> FrameProcessor:
        return _PassthroughProcessor()


class _RecordingBackend:
    def __init__(self, *, transform=None, delay_s: float = 0.0, fail_on_call: int | None = None) -> None:
        self.calls: list[bytes] = []
        self.closed = False
        self._transform = transform
        self._delay_s = delay_s
        self._fail_on_call = fail_on_call

    def process_10ms(self, frame_bytes: bytes) -> bytes:
        self.calls.append(frame_bytes)
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        if self._fail_on_call is not None and len(self.calls) == self._fail_on_call:
            raise RuntimeError("boom")
        if self._transform is not None:
            return self._transform(frame_bytes)
        # Invert low bit so processed output differs deterministically from input.
        return bytes(b ^ 0x01 for b in frame_bytes)

    def close(self) -> None:
        self.closed = True


class _HarnessInputTransport(BaseInputTransport):
    """Minimal concrete BaseInputTransport that marks itself ready on StartFrame."""

    async def start(self, frame: StartFrame) -> None:
        await super().start(frame)
        await self.set_transport_ready(frame)


def test_denoise_enabled_defaults_to_true_and_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DENOISE_ENABLED", raising=False)
    settings = load_settings()
    assert settings.denoise_enabled is True
    default_filt = build_local_denoise_filter(settings)
    assert isinstance(default_filt, LocalDenoiseFilter)
    assert default_filt.enabled is True

    # Empty or whitespace-only env var also keeps the True default
    for blank in ("", "   "):
        monkeypatch.setenv("DENOISE_ENABLED", blank)
        blank_settings = load_settings()
        assert blank_settings.denoise_enabled is True
        assert isinstance(build_local_denoise_filter(blank_settings), LocalDenoiseFilter)

    # Explicit falsy values disable local denoising
    for falsy in ("false", "0", "no", "off", "FALSE", " Off "):
        monkeypatch.setenv("DENOISE_ENABLED", falsy)
        disabled_settings = load_settings()
        assert disabled_settings.denoise_enabled is False
        assert build_local_denoise_filter(disabled_settings) is None

    # Explicit truthy values keep it enabled
    for truthy in ("true", "1", "yes", "on", "TRUE"):
        monkeypatch.setenv("DENOISE_ENABLED", truthy)
        enabled_settings = load_settings()
        assert enabled_settings.denoise_enabled is True
        filt = build_local_denoise_filter(enabled_settings)
        assert isinstance(filt, LocalDenoiseFilter)
        assert filt.enabled is True

    # Verify other _parse_bool_env flags still default to False when unset
    monkeypatch.delenv("ENGINE", raising=False)
    monkeypatch.delenv("FORCE_OFFLINE", raising=False)
    monkeypatch.delenv("FORCE_ONLINE", raising=False)
    assert load_settings().engine == "auto"


@pytest.mark.asyncio
async def test_disabled_filter_returns_input_bytes_verbatim_without_init() -> None:
    factory = Mock(side_effect=AssertionError("backend must not initialize when disabled"))
    filt = LocalDenoiseFilter(enabled=False, backend_factory=factory)
    await filt.start(DENOISE_SAMPLE_RATE)

    raw_20ms = bytes(range(256)) * 2 + bytes(range(128))
    assert len(raw_20ms) == 640

    out = await filt.filter(raw_20ms)
    assert out is raw_20ms
    assert out == raw_20ms
    factory.assert_not_called()
    assert filt.stats.frames_denoised == 0
    assert filt.stats.frames_bypassed == 1
    await filt.stop()


@pytest.mark.asyncio
async def test_enabled_filter_splits_20ms_into_two_10ms_subframes_and_preserves_length() -> None:
    backend = _RecordingBackend()
    filt = LocalDenoiseFilter(enabled=True, backend_factory=lambda: backend)
    await filt.start(DENOISE_SAMPLE_RATE)

    frame_a = b"\x10\x20" * 160
    frame_b = b"\x30\x40" * 160
    chunk_20ms = frame_a + frame_b
    assert len(chunk_20ms) == 640

    out = await filt.filter(chunk_20ms)
    assert len(out) == 640
    assert out != b""
    assert backend.calls == [frame_a, frame_b]
    assert out == bytes(b ^ 0x01 for b in chunk_20ms)
    assert filt.sample_rate == 16000
    assert filt.stats.frames_denoised == 1
    assert len(filt.stats.timing_samples_ns) == 1

    await filt.stop()
    assert backend.closed is True


@pytest.mark.asyncio
async def test_irregular_chunk_lengths_never_return_empty_and_preserve_order() -> None:
    backend = _RecordingBackend()
    filt = LocalDenoiseFilter(enabled=True, backend_factory=lambda: backend)
    await filt.start(DENOISE_SAMPLE_RATE)

    # Empty input stays empty
    assert await filt.filter(b"") == b""

    # Shorter than 10 ms (160 bytes): must NOT return b""
    short_chunk = b"\xaa\xbb" * 80
    short_out = await filt.filter(short_chunk)
    assert short_out == short_chunk
    assert len(short_out) == len(short_chunk)
    assert backend.calls == []

    # 15 ms (480 bytes): first 320 bytes denoised, trailing 160 bytes appended verbatim
    head = b"\x11\x22" * 160
    tail = b"\x77\x88" * 80
    out_15ms = await filt.filter(head + tail)
    assert len(out_15ms) == 480
    assert out_15ms[:DENOISE_FRAME_BYTES] == bytes(b ^ 0x01 for b in head)
    assert out_15ms[DENOISE_FRAME_BYTES:] == tail
    assert backend.calls == [head]

    await filt.stop()


@pytest.mark.asyncio
async def test_non_16khz_sample_rate_bypasses_without_resampling() -> None:
    factory = Mock(side_effect=AssertionError("must not instantiate backend at 48 kHz"))
    filt = LocalDenoiseFilter(enabled=True, backend_factory=factory)
    await filt.start(48000)

    raw = b"\x01\x02" * 480
    out = await filt.filter(raw)
    assert out is raw
    assert filt.ready is False
    factory.assert_not_called()
    await filt.stop()


@pytest.mark.asyncio
async def test_backend_init_failure_falls_back_to_raw_audio() -> None:
    def _broken_factory():
        raise ImportError("pyspeex_noise missing")

    filt = LocalDenoiseFilter(enabled=True, backend_factory=_broken_factory)
    await filt.start(DENOISE_SAMPLE_RATE)

    assert filt.ready is False
    raw = b"\x12\x34" * 320
    out = await filt.filter(raw)
    assert out is raw
    await filt.stop()


@pytest.mark.asyncio
async def test_backend_runtime_error_and_bad_length_fall_back_to_raw_audio() -> None:
    failing_backend = _RecordingBackend(fail_on_call=2)
    filt = LocalDenoiseFilter(enabled=True, backend_factory=lambda: failing_backend)
    await filt.start(DENOISE_SAMPLE_RATE)

    raw_20ms = b"\x05\x06" * 320
    # Call 2 fails inside the 20 ms chunk -> whole 20 ms chunk falls back to original raw bytes
    out = await filt.filter(raw_20ms)
    assert out is raw_20ms
    assert filt.stats.error_fallbacks == 1
    await filt.stop()

    bad_len_backend = _RecordingBackend(transform=lambda _b: b"\x00" * 100)
    filt2 = LocalDenoiseFilter(enabled=True, backend_factory=lambda: bad_len_backend)
    await filt2.start(DENOISE_SAMPLE_RATE)
    out2 = await filt2.filter(raw_20ms)
    assert out2 is raw_20ms
    assert filt2.stats.error_fallbacks == 1
    await filt2.stop()


@pytest.mark.asyncio
async def test_single_frame_timeout_falls_back_to_raw_audio_and_aborts_chunk() -> None:
    slow_backend = _RecordingBackend(delay_s=0.008)
    filt = LocalDenoiseFilter(
        enabled=True,
        frame_timeout_ms=2.0,
        backend_factory=lambda: slow_backend,
    )
    await filt.start(DENOISE_SAMPLE_RATE)

    raw_20ms = b"\x09\x0a" * 320
    out = await filt.filter(raw_20ms)
    assert out is raw_20ms
    assert filt.stats.timeout_fallbacks == 1
    # Aborted after first 10 ms sub-frame instead of spending another 8 ms on the second
    assert len(slow_backend.calls) == 1
    await filt.stop()


@pytest.mark.asyncio
async def test_control_frames_toggle_filtering_at_runtime() -> None:
    backend = _RecordingBackend()
    filt = LocalDenoiseFilter(enabled=False, backend_factory=lambda: backend)
    await filt.start(DENOISE_SAMPLE_RATE)

    raw = b"\x10\x20" * 320
    assert (await filt.filter(raw)) is raw

    await filt.process_frame(FilterEnableFrame(enable=True))
    assert filt.ready is True
    out = await filt.filter(raw)
    assert out == bytes(b ^ 0x01 for b in raw)

    await filt.process_frame(FilterUpdateSettingsFrame(settings={"enabled": False}))
    assert (await filt.filter(raw)) is raw
    await filt.stop()


@pytest.mark.asyncio
async def test_real_speex_backend_attenuates_steady_noise_and_isolates_sessions() -> None:
    filt_a = LocalDenoiseFilter(enabled=True)
    filt_b = LocalDenoiseFilter(enabled=True)
    await filt_a.start(DENOISE_SAMPLE_RATE)
    await filt_b.start(DENOISE_SAMPLE_RATE)

    rng = random.Random(2026)
    in_rms_vals: list[float] = []
    out_rms_vals: list[float] = []
    for idx in range(100):  # 2 seconds of 20 ms steady noise frames
        samples = [rng.randint(-1200, 1200) for _ in range(320)]
        raw = array.array("h", samples).tobytes()
        denoised = await filt_a.filter(raw)
        assert len(denoised) == 640
        if idx >= 30:
            out_samples = array.array("h", denoised)
            in_rms_vals.append(math.sqrt(sum(x * x for x in samples) / len(samples)))
            out_rms_vals.append(math.sqrt(sum(x * x for x in out_samples) / len(out_samples)))

    mean_in = sum(in_rms_vals) / len(in_rms_vals)
    mean_out = sum(out_rms_vals) / len(out_rms_vals)
    attenuation_db = 20.0 * math.log10((mean_out + 1e-9) / (mean_in + 1e-9))
    assert attenuation_db < -6.0, f"Expected noticeable steady-noise attenuation, got {attenuation_db:.2f} dB"

    # Session B never saw the 2s noise floor, so its output on the same probe frame must differ from A
    probe = array.array("h", [rng.randint(-1200, 1200) for _ in range(320)]).tobytes()
    out_a = await filt_a.filter(probe)
    out_b = await filt_b.filter(probe)
    assert len(out_a) == len(out_b) == 640
    assert out_a != out_b

    await filt_a.stop()
    await filt_b.stop()


@pytest.mark.asyncio
async def test_base_input_transport_integration_keeps_16khz_and_frame_count() -> None:
    filt = LocalDenoiseFilter(enabled=True)
    params = TransportParams(
        audio_in_enabled=True,
        audio_in_sample_rate=16000,
        audio_in_channels=1,
        audio_in_passthrough=True,
        audio_in_filter=filt,
    )
    transport = _HarnessInputTransport(params)

    rng = random.Random(7)
    sent_frames = 25
    frames_to_send: list[object] = [
        InputAudioRawFrame(
            audio=array.array("h", [rng.randint(-1000, 1000) for _ in range(320)]).tobytes(),
            sample_rate=16000,
            num_channels=1,
        )
        for _ in range(sent_frames)
    ]
    # Give BaseInputTransport's background audio task a brief tick to drain before EndFrame.
    frames_to_send.append(SleepFrame(sleep=0.05))

    down_frames, _up_frames = await run_test(transport, frames_to_send=frames_to_send)

    audio_frames = [f for f in down_frames if isinstance(f, InputAudioRawFrame)]
    assert len(audio_frames) == sent_frames
    assert all(f.sample_rate == 16000 and len(f.audio) == 640 for f in audio_frames)
    assert filt.stats.frames_denoised == sent_frames


def test_both_transports_wire_audio_in_filter_per_session_only_when_enabled() -> None:
    base = load_settings()
    disabled_settings = replace(base, denoise_enabled=False)
    enabled_settings = replace(base, denoise_enabled=True)

    webrtc_params: list[TransportParams] = []
    ws_params: list[TransportParams] = []

    def _capture_webrtc(*, webrtc_connection, params, **kwargs):
        webrtc_params.append(params)
        return _FakeTransport()

    def _capture_ws(*, websocket, params, **kwargs):
        ws_params.append(params)
        return _FakeTransport()

    with (
        patch("app.realtime.media_pipeline.SmallWebRTCTransport", side_effect=_capture_webrtc),
        patch("app.realtime.media_pipeline.PacedDeviceWebsocketTransport", side_effect=_capture_ws),
        patch("app.realtime.media_pipeline.build_stt", return_value=_PassthroughProcessor()),
        patch("app.realtime.media_pipeline.build_tts", return_value=_PassthroughProcessor()),
    ):
        # Disabled -> audio_in_filter is None on both transports
        build_media_pipeline(object(), disabled_settings, Mock())
        build_device_websocket_pipeline(object(), disabled_settings, Mock(), DeviceWebSocketSerializer())

        # Enabled -> each call gets its own LocalDenoiseFilter instance
        build_media_pipeline(object(), enabled_settings, Mock())
        build_media_pipeline(object(), enabled_settings, Mock())
        build_device_websocket_pipeline(object(), enabled_settings, Mock(), DeviceWebSocketSerializer())
        build_device_websocket_pipeline(object(), enabled_settings, Mock(), DeviceWebSocketSerializer())

    assert webrtc_params[0].audio_in_filter is None
    assert ws_params[0].audio_in_filter is None

    assert isinstance(webrtc_params[1].audio_in_filter, LocalDenoiseFilter)
    assert isinstance(webrtc_params[2].audio_in_filter, LocalDenoiseFilter)
    assert webrtc_params[1].audio_in_filter is not webrtc_params[2].audio_in_filter

    assert isinstance(ws_params[1].audio_in_filter, LocalDenoiseFilter)
    assert isinstance(ws_params[2].audio_in_filter, LocalDenoiseFilter)
    assert ws_params[1].audio_in_filter is not ws_params[2].audio_in_filter
    assert webrtc_params[1].audio_in_filter is not ws_params[1].audio_in_filter
