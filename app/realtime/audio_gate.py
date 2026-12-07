import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import inspect
from typing import Any
from uuid import uuid4

from pipecat.frames.frames import (
    CancelFrame,
    DataFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from .events import EventSequence, RealtimeEvent

EventSink = Callable[[RealtimeEvent], Awaitable[None] | None]


@dataclass
class MicStateFrame(DataFrame):
    """Mic open/close state change emitted downstream with ordered audio/text."""

    open: bool = False


@dataclass
class DiscardTurnAudioFrame(DataFrame):
    """Discard buffered audio/text for the current unfinalized manual mic turn."""


MIC_CLOSE_AUDIO_GRACE_SECONDS = 0.08


class MicGateProcessor(FrameProcessor):
    """Convert manual mic messages into turn frames and gate closed-mic audio."""

    def __init__(self, *, close_grace_seconds: float = MIC_CLOSE_AUDIO_GRACE_SECONDS, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._close_grace_seconds = max(0.0, close_grace_seconds)
        self._mic_open = False
        self._pending_close: asyncio.Task | None = None

    @staticmethod
    def _is_mic_message(frame: InputTransportMessageFrame) -> bool:
        return isinstance(frame.message, dict) and frame.message.get("type") == "mic"

    async def _emit_stop_after_grace(self, direction: FrameDirection) -> None:
        if self._close_grace_seconds > 0:
            await asyncio.sleep(self._close_grace_seconds)
        await self.push_frame(VADUserStoppedSpeakingFrame(), direction)
        await self.push_frame(UserStoppedSpeakingFrame(), direction)
        self._pending_close = None

    async def _cancel_pending_close(self) -> None:
        if self._pending_close is not None and not self._pending_close.done():
            self._pending_close.cancel()
        self._pending_close = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, InputTransportMessageFrame) and self._is_mic_message(frame):
            open_requested = bool(frame.message.get("open"))
            discard_requested = bool(frame.message.get("discard"))
            if open_requested and not self._mic_open:
                self._mic_open = True
                await self._cancel_pending_close()
                await self.push_frame(MicStateFrame(open=True), direction)
                await self.push_frame(VADUserStartedSpeakingFrame(), direction)
                await self.push_frame(UserStartedSpeakingFrame(), direction)
            elif not open_requested:
                was_active = self._mic_open or (self._pending_close is not None)
                self._mic_open = False
                await self._cancel_pending_close()
                if was_active:
                    await self.push_frame(MicStateFrame(open=False), direction)
                    if discard_requested:
                        await self.push_frame(DiscardTurnAudioFrame(), direction)
                    else:
                        self._pending_close = asyncio.ensure_future(
                            self._emit_stop_after_grace(direction)
                        )
            return

        if (
            isinstance(frame, InputAudioRawFrame)
            and not self._mic_open
            and self._pending_close is None
        ):
            frame.audio = b"\x00" * len(frame.audio)
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (CancelFrame, EndFrame)):
            await self._cancel_pending_close()

        await self.push_frame(frame, direction)


class VadTurnFramesProcessor(FrameProcessor):
    """Auto turn mode: announce VAD speech boundaries as user-turn frames.

    ``VADProcessor`` only emits ``VADUserStarted/StoppedSpeakingFrame``. The
    rest of the media plane -- barge-in in the speech queues, the voice
    activity events published to the sidecar -- listens for
    ``UserStarted/StoppedSpeakingFrame``, which in a pipeline with an LLM
    aggregator come from the user turn controller. This pipeline has no
    aggregator, so without this bridge those frames never exist in auto mode
    and the user could not interrupt Marcus by speaking. ``MicGateProcessor``
    does the same job for manual mode (the mic button owns the boundaries).
    """

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            await self.push_frame(UserStartedSpeakingFrame(), direction)
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            await self.push_frame(UserStoppedSpeakingFrame(), direction)


class TTSOutputGateProcessor(FrameProcessor):
    """Hold TTS output while the mic is open and release it at mic close."""

    _GATED_FRAME_TYPES = (TTSStartedFrame, TTSAudioRawFrame, TTSTextFrame, TTSStoppedFrame)

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._holding = False
        self._buffer: list[tuple[Frame, FrameDirection]] = []

    async def _flush(self) -> None:
        buffered, self._buffer = self._buffer, []
        for buffered_frame, buffered_direction in buffered:
            await self.push_frame(buffered_frame, buffered_direction)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, MicStateFrame):
            self._holding = frame.open
            if not frame.open:
                await self._flush()
            return

        if isinstance(frame, InterruptionFrame):
            self._buffer.clear()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (CancelFrame, EndFrame)):
            self._buffer.clear()
            await self.push_frame(frame, direction)
            return

        if self._holding and isinstance(frame, self._GATED_FRAME_TYPES):
            self._buffer.append((frame, direction))
            return

        await self.push_frame(frame, direction)


class ClientControlBridgeProcessor(FrameProcessor):
    """Forward client control messages (e.g. elevation.response, interrupt) into the pipeline."""

    def __init__(
        self,
        event_sink: EventSink,
        sequence: EventSequence | None = None,
        *,
        on_interrupt: Callable[[], Awaitable[None] | None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._event_sink = event_sink
        self._sequence = sequence if sequence is not None else EventSequence()
        self._on_interrupt = on_interrupt

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, InputTransportMessageFrame) and isinstance(frame.message, dict):
            msg_type = frame.message.get("type")
            if msg_type == "interrupt":
                if self._on_interrupt is not None:
                    result = self._on_interrupt()
                    if inspect.isawaitable(result):
                        await result
                await self.push_frame(InterruptionFrame(), direction)
                return
            if msg_type == "elevation.response":
                request_id = frame.message.get("request_id")
                allow = frame.message.get("allow")
                if isinstance(request_id, str) and request_id.strip() and isinstance(allow, bool):
                    event = RealtimeEvent(
                        event_id=str(uuid4()),
                        sequence=self._sequence.next(),
                        source="pipecat",
                        type="diplomacy.elevation.response",
                        timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                        payload={"request_id": request_id.strip(), "allow": allow},
                    )
                    result = self._event_sink(event)
                    if inspect.isawaitable(result):
                        await result
                return

        await self.push_frame(frame, direction)
