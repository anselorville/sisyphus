import asyncio
import unittest

from pipecat.frames.frames import (
    InputAudioRawFrame,
    InputTransportMessageFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection

from app.realtime.audio_gate import (
    ClientControlBridgeProcessor,
    DiscardTurnAudioFrame,
    MicGateProcessor,
    MicStateFrame,
)
from app.realtime.events import EventSequence, RealtimeEvent


class CapturingMicGate(MicGateProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.emitted: list[object] = []

    async def push_frame(
        self,
        frame,
        direction: FrameDirection = FrameDirection.DOWNSTREAM,
    ) -> None:
        self.emitted.append(frame)


class MicGateProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def test_mic_messages_emit_turn_frames_in_order_and_are_consumed(self) -> None:
        processor = CapturingMicGate()

        await processor.process_frame(
            InputTransportMessageFrame(message={"type": "mic", "open": True}),
            FrameDirection.DOWNSTREAM,
        )
        await processor.process_frame(
            InputTransportMessageFrame(message={"type": "mic", "open": False}),
            FrameDirection.DOWNSTREAM,
        )
        await asyncio.sleep(0.25)

        self.assertEqual(
            [type(frame) for frame in processor.emitted],
            [
                MicStateFrame,
                VADUserStartedSpeakingFrame,
                UserStartedSpeakingFrame,
                MicStateFrame,
                VADUserStoppedSpeakingFrame,
                UserStoppedSpeakingFrame,
            ],
        )
        self.assertEqual(
            [frame.open for frame in processor.emitted if isinstance(frame, MicStateFrame)],
            [True, False],
        )

    async def test_audio_arriving_during_close_grace_is_forwarded_then_closed_audio_is_silent(self) -> None:
        processor = CapturingMicGate()
        await processor.process_frame(
            InputTransportMessageFrame(message={"type": "mic", "open": True}),
            FrameDirection.DOWNSTREAM,
        )
        await processor.process_frame(
            InputTransportMessageFrame(message={"type": "mic", "open": False}),
            FrameDirection.DOWNSTREAM,
        )

        grace_audio = InputAudioRawFrame(audio=b"tail", sample_rate=16000, num_channels=1)
        await processor.process_frame(grace_audio, FrameDirection.DOWNSTREAM)
        await asyncio.sleep(0.25)
        closed_audio = InputAudioRawFrame(audio=b"noise", sample_rate=16000, num_channels=1)
        await processor.process_frame(closed_audio, FrameDirection.DOWNSTREAM)

        audio_frames = [
            frame for frame in processor.emitted if isinstance(frame, InputAudioRawFrame)
        ]
        self.assertEqual([frame.audio for frame in audio_frames], [b"tail", b"\x00" * 5])

    async def test_mic_close_with_discard_skips_stop_frames_and_emits_discard(self) -> None:
        processor = CapturingMicGate()
        await processor.process_frame(
            InputTransportMessageFrame(message={"type": "mic", "open": True}),
            FrameDirection.DOWNSTREAM,
        )
        await processor.process_frame(
            InputTransportMessageFrame(message={"type": "mic", "open": False, "discard": True}),
            FrameDirection.DOWNSTREAM,
        )
        await asyncio.sleep(0.15)

        self.assertEqual(
            [type(frame) for frame in processor.emitted],
            [
                MicStateFrame,
                VADUserStartedSpeakingFrame,
                UserStartedSpeakingFrame,
                MicStateFrame,
                DiscardTurnAudioFrame,
            ],
        )


class CapturingControlBridge(ClientControlBridgeProcessor):
    def __init__(self, sink) -> None:
        super().__init__(sink, EventSequence())
        self.emitted: list[object] = []

    async def push_frame(
        self,
        frame,
        direction: FrameDirection = FrameDirection.DOWNSTREAM,
    ) -> None:
        self.emitted.append(frame)


class ClientControlBridgeProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def test_elevation_response_translates_to_realtime_event_and_is_consumed(self) -> None:
        events: list[RealtimeEvent] = []

        async def sink(event: RealtimeEvent) -> None:
            events.append(event)

        bridge = CapturingControlBridge(sink)
        await bridge.process_frame(
            InputTransportMessageFrame(
                message={"type": "elevation.response", "request_id": " req-42 ", "allow": True}
            ),
            FrameDirection.DOWNSTREAM,
        )

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].type, "diplomacy.elevation.response")
        self.assertEqual(events[0].source, "pipecat")
        self.assertEqual(events[0].payload, {"request_id": "req-42", "allow": True})
        self.assertEqual(bridge.emitted, [])

    async def test_malformed_elevation_response_is_ignored_and_other_frames_pass_through(self) -> None:
        events: list[RealtimeEvent] = []
        bridge = CapturingControlBridge(lambda event: events.append(event))

        await bridge.process_frame(
            InputTransportMessageFrame(message={"type": "elevation.response", "request_id": "", "allow": "yes"}),
            FrameDirection.DOWNSTREAM,
        )
        mic_frame = InputTransportMessageFrame(message={"type": "mic", "open": True})
        await bridge.process_frame(mic_frame, FrameDirection.DOWNSTREAM)

        self.assertEqual(events, [])
        self.assertEqual(bridge.emitted, [mic_frame])


if __name__ == "__main__":
    unittest.main()
