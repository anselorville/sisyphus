"""Tests for multi-endpoint session_id isolation, voice.error, and /api/devices."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api.realtime import _create_session_event_sink, _start_sidecar_forwarder
from app.debug_hub import DebugHub
from app.realtime.events import RealtimeEvent
from app.realtime.queueing import EventPriority


class _FakeBridge:
    def __init__(self, *, connected: bool = True, events: list[RealtimeEvent] | None = None) -> None:
        self.is_connected = connected
        self._events = list(events or [])
        self.sent: list[tuple[RealtimeEvent, EventPriority]] = []

    async def send(self, event: RealtimeEvent, priority: EventPriority) -> None:
        self.sent.append((event, priority))

    async def events(self):
        for ev in self._events:
            yield ev


class _FakeSpeechQueue:
    def __init__(self) -> None:
        self.requests: list[object] = []

    async def enqueue(self, req: object) -> None:
        self.requests.append(req)


class SessionIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_speech_is_isolated_while_webrtc_monitors_device_tasks(self) -> None:
        dev_speech_event = RealtimeEvent(
            event_id="e-dev-tts",
            sequence=1,
            source="swarm",
            type="voice.speech.enqueue",
            timestamp="2026-12-06T00:00:00Z",
            interaction_id="dev-1",
            task_id="task-dev",
            payload={"text": "只有硬件播报", "kind": "final"},
        )
        webrtc_task_event = RealtimeEvent(
            event_id="e-web-task",
            sequence=2,
            source="swarm",
            type="task.created",
            timestamp="2026-12-06T00:00:01Z",
            interaction_id="pc-1",
            task_id="task-web",
            payload={"goal": "桌面任务"},
        )
        dev_task_event = RealtimeEvent(
            event_id="e-dev-task",
            sequence=3,
            source="swarm",
            type="task.created",
            timestamp="2026-12-06T00:00:02Z",
            interaction_id="dev-1",
            task_id="task-dev",
            payload={"goal": "硬件任务"},
        )
        global_topic_event = RealtimeEvent(
            event_id="e-global",
            sequence=4,
            source="swarm",
            type="session.topics.updated",
            timestamp="2026-12-06T00:00:03Z",
            payload={"topics": []},
        )
        bridge = _FakeBridge(
            events=[dev_speech_event, webrtc_task_event, dev_task_event, global_topic_event]
        )

        web_queue = _FakeSpeechQueue()
        dev_queue = _FakeSpeechQueue()
        web_msgs: list[dict] = []
        dev_msgs: list[dict] = []

        async def _send_web(msg: dict) -> None:
            web_msgs.append(msg)

        async def _send_dev(msg: dict) -> None:
            dev_msgs.append(msg)

        web_task = _start_sidecar_forwarder(
            bridge, web_queue, _send_web, session_id="pc-1", endpoint_kind="webrtc"  # type: ignore[arg-type]
        )
        dev_task = _start_sidecar_forwarder(
            bridge, dev_queue, _send_dev, session_id="dev-1", endpoint_kind="device"  # type: ignore[arg-type]
        )
        assert web_task is not None and dev_task is not None
        await asyncio.gather(web_task, dev_task)

        # Strict audio/TTS isolation: dev speech only enters dev's SpeechQueue.
        self.assertEqual(len(dev_queue.requests), 1)
        self.assertEqual(len(web_queue.requests), 0)
        self.assertFalse(any(m.get("type") == "agent.transcript" for m in web_msgs))
        self.assertTrue(any(m.get("type") == "agent.transcript" for m in dev_msgs))

        # Device sees only its own task + global events; WebRTC Serve sees both tagged by session_id.
        dev_task_msgs = [m for m in dev_msgs if m.get("type") == "task.created"]
        self.assertEqual([m.get("task_id") for m in dev_task_msgs], ["task-dev"])
        self.assertTrue(any(m.get("type") == "session.topics.updated" for m in dev_msgs))

        web_task_msgs = [m for m in web_msgs if m.get("type") == "task.created"]
        self.assertEqual(
            [(m.get("task_id"), m.get("session_id")) for m in web_task_msgs],
            [("task-web", "pc-1"), ("task-dev", "dev-1")],
        )

    async def test_event_sink_stamps_interaction_id_and_emits_voice_error_when_sidecar_down(self) -> None:
        sent_client: list[dict] = []

        async def _send_client(msg: dict) -> None:
            sent_client.append(msg)

        disconnected_bridge = _FakeBridge(connected=False)
        sink = _create_session_event_sink(
            disconnected_bridge, _send_client, session_id="dev-abc"  # type: ignore[arg-type]
        )
        await sink(
            RealtimeEvent(
                event_id="e-fin",
                sequence=7,
                source="pipecat",
                type="voice.transcript.final",
                timestamp="2026-12-06T00:00:05Z",
                payload={"text": "今天天气如何"},
            )
        )

        self.assertEqual(disconnected_bridge.sent[0][0].interaction_id, "dev-abc")
        self.assertEqual(
            [m.get("type") for m in sent_client],
            ["user.transcript", "voice.error"],
        )
        self.assertEqual(sent_client[1]["code"], "sidecar_unavailable")
        self.assertTrue(sent_client[1]["recoverable"])

    async def test_notify_empty_turn_emits_stt_empty_and_suppresses_on_transcript(self) -> None:
        sent_client: list[dict] = []

        async def _send_client(msg: dict) -> None:
            sent_client.append(msg)

        bridge = _FakeBridge(connected=True)
        sink = _create_session_event_sink(
            bridge,
            _send_client,
            session_id="dev-empty",  # type: ignore[arg-type]
            notify_empty_turn=True,
            empty_turn_grace_s=0.05,
        )

        # Turn 1: user starts & stops speaking, but no transcript ever arrives -> stt_empty error.
        await sink(
            RealtimeEvent(
                event_id="e-u1-start",
                sequence=1,
                source="pipecat",
                type="voice.user.started",
                timestamp="2026-12-06T00:00:01Z",
                payload={},
            )
        )
        await sink(
            RealtimeEvent(
                event_id="e-u1-stop",
                sequence=2,
                source="pipecat",
                type="voice.user.stopped",
                timestamp="2026-12-06T00:00:02Z",
                payload={},
            )
        )
        await asyncio.sleep(0.1)
        empty_errors = [m for m in sent_client if m.get("type") == "voice.error" and m.get("code") == "stt_empty"]
        self.assertEqual(len(empty_errors), 1)
        self.assertTrue(empty_errors[0]["recoverable"])

        # Turn 2: transcript arrives before grace window -> stt_empty is suppressed.
        sent_client.clear()
        await sink(
            RealtimeEvent(
                event_id="e-u2-start",
                sequence=3,
                source="pipecat",
                type="voice.user.started",
                timestamp="2026-12-06T00:00:03Z",
                payload={},
            )
        )
        await sink(
            RealtimeEvent(
                event_id="e-u2-stop",
                sequence=4,
                source="pipecat",
                type="voice.user.stopped",
                timestamp="2026-12-06T00:00:04Z",
                payload={},
            )
        )
        await sink(
            RealtimeEvent(
                event_id="e-u2-fin",
                sequence=5,
                source="pipecat",
                type="voice.transcript.final",
                timestamp="2026-12-06T00:00:04Z",
                payload={"text": "今天天气怎么样"},
            )
        )
        await asyncio.sleep(0.1)
        self.assertFalse(any(m.get("code") == "stt_empty" for m in sent_client))

    async def test_forwarder_preserves_non_replaceable_progress_flag(self) -> None:
        events = [
            RealtimeEvent(
                event_id="e-p1",
                sequence=1,
                source="swarm",
                type="voice.speech.enqueue",
                timestamp="2026-12-06T00:00:00Z",
                interaction_id="dev-1",
                task_id="t-intro",
                payload={"text": "我是马库斯。", "kind": "progress", "replaceable": False},
            ),
            RealtimeEvent(
                event_id="e-p2",
                sequence=2,
                source="swarm",
                type="voice.speech.enqueue",
                timestamp="2026-12-06T00:00:01Z",
                interaction_id="dev-1",
                task_id="t-intro",
                payload={"text": "有什么需要的？", "kind": "progress", "replaceable": False},
            ),
        ]
        bridge = _FakeBridge(events=events)
        dev_queue = _FakeSpeechQueue()

        async def _send_dev(_msg: dict) -> None:
            return None

        task = _start_sidecar_forwarder(
            bridge, dev_queue, _send_dev, session_id="dev-1", endpoint_kind="device"  # type: ignore[arg-type]
        )
        assert task is not None
        await task
        self.assertEqual(len(dev_queue.requests), 2)
        self.assertFalse(dev_queue.requests[0].replaceable)  # type: ignore[attr-defined]
        self.assertFalse(dev_queue.requests[1].replaceable)  # type: ignore[attr-defined]

    async def test_client_control_bridge_handles_interrupt_for_webrtc_and_device(self) -> None:
        from pipecat.frames.frames import InputTransportMessageFrame, InterruptionFrame
        from pipecat.processors.frame_processor import FrameDirection

        from app.realtime.audio_gate import ClientControlBridgeProcessor

        interrupted: list[str] = []
        pushed: list[object] = []

        async def _on_interrupt() -> None:
            interrupted.append("user_interrupt")

        proc = ClientControlBridgeProcessor(
            event_sink=lambda _ev: None,
            on_interrupt=_on_interrupt,
        )

        async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM) -> None:
            pushed.append(frame)

        proc.push_frame = _capture_push  # type: ignore[method-assign]
        await proc.process_frame(
            InputTransportMessageFrame(message={"type": "interrupt"}),
            FrameDirection.DOWNSTREAM,
        )
        self.assertEqual(interrupted, ["user_interrupt"])
        self.assertEqual(len(pushed), 1)
        self.assertIsInstance(pushed[0], InterruptionFrame)

    def test_webrtc_pipeline_worker_disables_idle_timeout_like_device(self) -> None:
        from app.realtime.media_pipeline import build_pipeline_worker

        with (
            patch(
                "app.realtime.media_pipeline.build_media_pipeline",
                return_value=(object(), {"speech_queue": object()}),
            ),
            patch("app.realtime.media_pipeline._worker_from_pipeline") as mock_worker_from,
        ):
            build_pipeline_worker(object(), object())  # type: ignore[arg-type]
            mock_worker_from.assert_called_once()
            self.assertIs(mock_worker_from.call_args.kwargs.get("cancel_on_idle_timeout"), False)


class DevicesEndpointTests(unittest.TestCase):
    def test_devices_and_status_reflect_active_hardware_terminal(self) -> None:
        from app.server import app

        hub = DebugHub()
        hub.open_session("dev-1", "device", {"peer": "192.168.1.50", "turn_mode": "manual"})
        hub.update_session_meta(
            "dev-1",
            {
                "device_id": "e8:3d:c1:f1:c2:04",
                "board": "esp32-s3-n16r8-kit",
                "fw": "0.1.0",
                "ip": "192.168.1.50",
                "ota_url": "http://192.168.1.50",
            },
        )
        client = TestClient(app)
        with (
            patch("app.api.status.HUB", hub),
        ):
            status_resp = client.get("/api/status").json()
            self.assertEqual(status_resp["active_devices"], 1)

            devices_resp = client.get("/api/devices").json()
            self.assertTrue(devices_resp["serve_mode_recommended"])
            self.assertEqual(len(devices_resp["devices"]), 1)
            self.assertEqual(devices_resp["devices"][0]["session_id"], "dev-1")
            self.assertEqual(devices_resp["devices"][0]["meta"]["ota_url"], "http://192.168.1.50")


if __name__ == "__main__":
    unittest.main()
