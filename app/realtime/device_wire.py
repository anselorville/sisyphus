"""WebSocket wire serializer and auth helpers for hardware voice devices (/ws/device)."""

from __future__ import annotations

import hmac
import inspect
import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import WebSocket
from loguru import logger
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer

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
