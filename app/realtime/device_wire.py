"""WebSocket wire serializer and auth helpers for hardware voice devices (/ws/device)."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import WebSocket
from loguru import logger
from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketOutputTransport,
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

ControlCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def is_device_authorized(websocket: WebSocket, expected_token: str) -> bool:
    """Validate optional shared device token from Authorization header or query param."""
    if not expected_token:
        return True

    auth_header = websocket.headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
        if hmac.compare_digest(candidate, expected_token):
            return True

    query_token = websocket.query_params.get("token", "").strip()
    if query_token and hmac.compare_digest(query_token, expected_token):
        return True

    return False


class DeviceWebSocketSerializer(FrameSerializer):
    """Serialize raw 16 kHz PCM16 binary frames and JSON control/event text frames.

    Protocol (see sisyphus-voice/docs/spec/device-protocol-v1.md):
    - Binary frames: raw PCM16 LE mono audio at ``sample_rate`` (default 16 kHz).
    - Text frames: JSON objects with a ``type`` field.
      Inbound ``{"type": "mic", "open": bool}`` is mapped to
      ``InputTransportMessageFrame`` for ``MicGateProcessor``.
      Inbound ``hello``, ``ping``, and ``interrupt`` are dispatched to
      ``on_control_message``; ``interrupt`` also emits an ``InterruptionFrame``.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        num_channels: int = 1,
        on_control_message: ControlCallback | None = None,
        on_audio: Callable[[str, int], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._sample_rate = sample_rate
        self._num_channels = num_channels
        self._on_control_message = on_control_message
        self._on_audio = on_audio

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if self.should_ignore_frame(frame):
            return None

        if isinstance(frame, OutputAudioRawFrame):
            if not frame.audio:
                return None
            if self._on_audio is not None:
                self._on_audio("out", len(frame.audio))
            return bytes(frame.audio)

        if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
            return json.dumps(frame.message, ensure_ascii=False)

        if isinstance(frame, InterruptionFrame):
            return json.dumps({"type": "voice.speech.cancel", "reason": "barge_in"}, ensure_ascii=False)

        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, (bytes, bytearray)):
            if not data:
                return None
            if self._on_audio is not None:
                self._on_audio("in", len(data))
            return InputAudioRawFrame(
                audio=bytes(data),
                sample_rate=self._sample_rate,
                num_channels=self._num_channels,
            )

        if not isinstance(data, str):
            return None

        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            logger.warning("Ignoring non-JSON text frame on /ws/device")
            return None

        if not isinstance(payload, dict):
            return None

        msg_type = payload.get("type")
        if msg_type == "mic":
            if self._on_control_message is not None:
                result = self._on_control_message(payload)
                if inspect.isawaitable(result):
                    await result
            mic_msg: dict[str, Any] = {"type": "mic", "open": bool(payload.get("open"))}
            if payload.get("discard"):
                mic_msg["discard"] = True
            return InputTransportMessageFrame(message=mic_msg)

        if msg_type in ("hello", "ping", "interrupt"):
            if self._on_control_message is not None:
                result = self._on_control_message(payload)
                if inspect.isawaitable(result):
                    await result
            if msg_type == "interrupt":
                return InterruptionFrame()
            return None

        return InputTransportMessageFrame(message=payload)


class PacedDeviceWebsocketOutputTransport(FastAPIWebsocketOutputTransport):
    """Drift-free, burst-headroom WebSocket audio output for ESP32 hardware devices.

    Pipecat's stock ``FastAPIWebsocketOutputTransport._write_audio_sleep`` resets
    ``_next_send_time = now + interval`` whenever ``asyncio.sleep`` overshoots by
    even 1 ms, causing cumulative ~3-4% slow drift relative to the hardware's
    16 kHz I2S crystal and starving the device jitter buffer mid-sentence.

    This subclass fixes that by:
    1. Immediately bursting the first ``burst_seconds`` (default 0.64 s) of each
       utterance so the ESP32's 128 KB PSRAM ring fills within ~20 ms of LAN time.
    2. Anchoring subsequent sleep deadlines to the burst's monotonic origin (zero
       cumulative drift) at ``pacing_ratio`` (default 0.95x), capped at
       ``max_lead_seconds`` (default 1.5 s) ahead of real time so Wi-Fi jitter
       spikes (50-200 ms) stay absorbed while barge-in remains instantaneous.
    3. Avoiding premature pacing resets when ``TTSStoppedFrame`` arrives at
       ``process_frame`` ahead of audio still queued inside ``MediaSender``;
       pacing resets only on ``InterruptionFrame`` / ``EndFrame`` or natural
       inter-utterance idle gaps (``idle_reset_seconds``).
    """

    def __init__(
        self,
        transport,
        client,
        params: FastAPIWebsocketParams,
        *,
        burst_seconds: float = 0.64,
        pacing_ratio: float = 0.95,
        max_lead_seconds: float = 1.5,
        idle_reset_seconds: float = 0.25,
        **kwargs: Any,
    ) -> None:
        super().__init__(transport, client, params, **kwargs)
        self._burst_seconds = max(0.0, burst_seconds)
        self._pacing_ratio = max(0.5, min(1.0, pacing_ratio))
        self._max_lead_seconds = max(self._burst_seconds, max_lead_seconds)
        self._idle_reset_seconds = max(0.05, idle_reset_seconds)
        self._burst_start_monotonic: float = 0.0
        self._burst_audio_seconds: float = 0.0
        self._last_write_monotonic: float = 0.0

    def _reset_pacing(self) -> None:
        self._burst_start_monotonic = 0.0
        self._burst_audio_seconds = 0.0
        self._last_write_monotonic = 0.0

    async def _flush_audio_tail(self) -> None:
        if not self._audio_send_buffer:
            return
        even_len = len(self._audio_send_buffer) & ~1
        if even_len > 0 and self._client.is_connected and not self._client.is_closing:
            tail = bytes(self._audio_send_buffer[:even_len])
            del self._audio_send_buffer[:even_len]
            await self._client.send(tail)
        self._audio_send_buffer.clear()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, InterruptionFrame):
            self._reset_pacing()
        elif isinstance(frame, EndFrame):
            await self._flush_audio_tail()
            self._reset_pacing()
        await super().process_frame(frame, direction)

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        if self._client.is_closing or not self._client.is_connected:
            return False

        audio_bytes = frame.audio
        if not audio_bytes:
            return True

        out_frame = OutputAudioRawFrame(
            audio=audio_bytes,
            sample_rate=self.sample_rate,
            num_channels=self._params.audio_out_channels,
        )
        await self._write_frame(out_frame)

        bytes_per_sec = max(1, self.sample_rate * 2 * self._params.audio_out_channels)
        chunk_seconds = len(audio_bytes) / bytes_per_sec
        await self._pace_after_write(chunk_seconds)
        return True

    async def _pace_after_write(self, chunk_seconds: float) -> None:
        now = time.monotonic()
        if (
            self._burst_start_monotonic == 0.0
            or (now - self._last_write_monotonic) > self._idle_reset_seconds
        ):
            self._burst_start_monotonic = now
            self._burst_audio_seconds = 0.0
        self._burst_audio_seconds += chunk_seconds
        target_elapsed = max(
            0.0,
            (self._burst_audio_seconds - self._burst_seconds) * self._pacing_ratio,
            self._burst_audio_seconds - self._max_lead_seconds,
        )
        sleep_duration = (self._burst_start_monotonic + target_elapsed) - now
        if sleep_duration > 0.0:
            await asyncio.sleep(sleep_duration)
        self._last_write_monotonic = time.monotonic()


class PacedDeviceWebsocketTransport(FastAPIWebsocketTransport):
    """FastAPIWebsocketTransport using PacedDeviceWebsocketOutputTransport for /ws/device."""

    def __init__(
        self,
        websocket: WebSocket,
        params: FastAPIWebsocketParams,
        input_name: str | None = None,
        output_name: str | None = None,
        *,
        burst_seconds: float = 0.64,
        pacing_ratio: float = 0.95,
        max_lead_seconds: float = 1.5,
    ) -> None:
        super().__init__(websocket, params, input_name=input_name, output_name=output_name)
        self._output = PacedDeviceWebsocketOutputTransport(
            self,
            self._client,
            self._params,
            burst_seconds=burst_seconds,
            pacing_ratio=pacing_ratio,
            max_lead_seconds=max_lead_seconds,
            name=self._output_name,
        )
