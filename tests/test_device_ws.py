"""Tests for /ws/device hardware WebSocket endpoint and serializer."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    TTSAudioRawFrame,
)
from starlette.websockets import WebSocketDisconnect

from app.realtime.device_wire import DeviceWebSocketSerializer, is_device_authorized


class _FakeWebSocket:
    def __init__(self, headers: dict[str, str] | None = None, query_params: dict[str, str] | None = None) -> None:
        self.headers = headers or {}
        self.query_params = query_params or {}


class DeviceWireSerializerTests(unittest.IsolatedAsyncioTestCase):
    async def test_binary_audio_deserializes_to_16k_mono_pcm(self) -> None:
        serializer = DeviceWebSocketSerializer(sample_rate=16000, num_channels=1)
        pcm = b"\x01\x02" * 320
        frame = await serializer.deserialize(pcm)
        self.assertIsInstance(frame, InputAudioRawFrame)
        assert isinstance(frame, InputAudioRawFrame)
        self.assertEqual(frame.audio, pcm)
        self.assertEqual(frame.sample_rate, 16000)
        self.assertEqual(frame.num_channels, 1)

    async def test_empty_binary_returns_none(self) -> None:
        serializer = DeviceWebSocketSerializer()
        self.assertIsNone(await serializer.deserialize(b""))

    async def test_mic_json_maps_to_input_transport_message(self) -> None:
        serializer = DeviceWebSocketSerializer()
        frame = await serializer.deserialize(json.dumps({"type": "mic", "open": True}))
        self.assertIsInstance(frame, InputTransportMessageFrame)
        assert isinstance(frame, InputTransportMessageFrame)
        self.assertEqual(frame.message, {"type": "mic", "open": True})

        discard_frame = await serializer.deserialize(json.dumps({"type": "mic", "open": False, "discard": True}))
        self.assertIsInstance(discard_frame, InputTransportMessageFrame)
        assert isinstance(discard_frame, InputTransportMessageFrame)
        self.assertEqual(discard_frame.message, {"type": "mic", "open": False, "discard": True})

    async def test_hello_ping_and_interrupt_dispatch_callbacks(self) -> None:
        seen: list[str] = []

        async def _on_ctrl(payload: dict) -> None:
            seen.append(str(payload.get("type")))

        serializer = DeviceWebSocketSerializer(on_control_message=_on_ctrl)
        self.assertIsNone(await serializer.deserialize('{"type":"hello"}'))
        self.assertIsNone(await serializer.deserialize('{"type":"ping"}'))
        intr = await serializer.deserialize('{"type":"interrupt"}')
        self.assertIsInstance(intr, InterruptionFrame)
        self.assertEqual(seen, ["hello", "ping", "interrupt"])

    async def test_serialize_audio_and_json_frames(self) -> None:
        serializer = DeviceWebSocketSerializer()
        tts = TTSAudioRawFrame(audio=b"\x10\x20\x30\x40", sample_rate=16000, num_channels=1)
        self.assertEqual(await serializer.serialize(tts), b"\x10\x20\x30\x40")

        raw = OutputAudioRawFrame(audio=b"\xaa\xbb", sample_rate=16000, num_channels=1)
        self.assertEqual(await serializer.serialize(raw), b"\xaa\xbb")

        msg = OutputTransportMessageFrame(message={"type": "agent.transcript", "text": "你好"})
        serialized = await serializer.serialize(msg)
        self.assertEqual(json.loads(serialized), {"type": "agent.transcript", "text": "你好"})

        cancel = await serializer.serialize(InterruptionFrame())
        self.assertEqual(json.loads(cancel), {"type": "voice.speech.cancel", "reason": "barge_in"})

    def test_device_token_auth_checks_bearer_and_query(self) -> None:
        self.assertTrue(is_device_authorized(_FakeWebSocket(), ""))
        self.assertFalse(is_device_authorized(_FakeWebSocket(), "secret-1"))
        self.assertTrue(is_device_authorized(_FakeWebSocket(headers={"authorization": "Bearer secret-1"}), "secret-1"))
        self.assertTrue(is_device_authorized(_FakeWebSocket(query_params={"token": "secret-1"}), "secret-1"))
        self.assertFalse(is_device_authorized(_FakeWebSocket(headers={"authorization": "Bearer wrong"}), "secret-1"))


class DeviceWebSocketEndpointTests(unittest.TestCase):
    def test_ws_device_rejects_bad_token(self) -> None:
        from app.config import load_settings
        from app.server import app

        base = load_settings()
        authed = SimpleNamespace(**{**base.__dict__, "device_token": "topsecret"})
        client = TestClient(app)
        with patch("app.api.realtime.load_settings", return_value=authed):
            with self.assertRaises(WebSocketDisconnect):
                with client.websocket_connect("/ws/device?token=nope"):
                    pass

    def test_ws_device_handshake_and_ping_without_real_stt_tts(self) -> None:
        from app.config import load_settings
        from app.server import app

        base = load_settings()
        open_settings = SimpleNamespace(**{**base.__dict__, "device_token": ""})
        client = TestClient(app)

        class _FakeWorker:
            async def cancel(self) -> None:
                return None

        def _fake_worker(websocket, settings, serializer, **kwargs):
            # Trigger control callback directly via serializer in a fake runner
            self._serializer = serializer
            return _FakeWorker()

        class _FakeRunner:
            def __init__(self, handle_sigint=False):
                self.worker = None

            async def add_workers(self, worker):
                self.worker = worker

            async def run(self):
                # Consume two frames via serializer directly to verify endpoint wiring
                return None

        async def _run_dummy(websocket, settings, serializer, **kwargs):
            await serializer.deserialize(json.dumps({"type": "hello"}))
            await serializer.deserialize(json.dumps({"type": "ping"}))

        with (
            patch("app.api.realtime.load_settings", return_value=open_settings),
            patch("app.api.realtime.build_device_websocket_worker") as mock_worker,
            patch("app.api.realtime.WorkerRunner") as mock_runner_cls,
        ):
            captured = {}

            def _capture_worker(websocket, settings, serializer, **kwargs):
                captured["serializer"] = serializer
                return _FakeWorker()

            class _InlineRunner:
                def __init__(self, handle_sigint=False):
                    pass

                async def add_workers(self, worker):
                    pass

                async def run(self):
                    raw_hello = await ws_ref["ws"].receive_text()
                    await captured["serializer"].deserialize(raw_hello)
                    raw_ping = await ws_ref["ws"].receive_text()
                    await captured["serializer"].deserialize(raw_ping)

            ws_ref = {}
            orig_build = _capture_worker

            def _capture_with_ws(websocket, settings, serializer, **kwargs):
                ws_ref["ws"] = websocket
                return orig_build(websocket, settings, serializer, **kwargs)

            mock_worker.side_effect = _capture_with_ws
            mock_runner_cls.side_effect = _InlineRunner

            with client.websocket_connect("/ws/device") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "type": "hello",
                            "protocol_version": "1.1",
                            "board": "esp32-s3-n16r8-kit",
                            "ip": "192.168.1.77",
                            "fw": "0.1.1",
                            "capabilities": {"ota_http": True, "ota_port": 80},
                        }
                    )
                )
                welcome = json.loads(ws.receive_text())
                self.assertEqual(welcome["type"], "welcome")
                self.assertEqual(welcome["protocol_version"], "1.1")
                self.assertEqual(welcome["turn_mode"], "manual")
                self.assertIn("sidecar_connected", welcome)
                self.assertEqual(welcome["audio"]["sample_rate"], 16000)

                from app.debug_hub import HUB

                devices = HUB.active_devices()
                self.assertTrue(
                    any(d["meta"].get("ota_url") == "http://192.168.1.77" for d in devices)
                )

                ws.send_text(json.dumps({"type": "ping"}))
                pong = json.loads(ws.receive_text())
                self.assertEqual(pong, {"type": "pong"})

    def test_ws_device_serializes_concurrent_text_and_binary_sends(self) -> None:
        from app.config import load_settings
        from app.server import app

        base = load_settings()
        open_settings = SimpleNamespace(**{**base.__dict__, "device_token": ""})
        client = TestClient(app)

        class _FakeWorker:
            async def cancel(self) -> None:
                return None

        with (
            patch("app.api.realtime.load_settings", return_value=open_settings),
            patch("app.api.realtime.build_device_websocket_worker") as mock_worker,
            patch("app.api.realtime.WorkerRunner") as mock_runner_cls,
        ):
            ws_ref: dict = {}
            captured: dict = {}
            overlap_state = {"in_flight": 0, "max_concurrent": 0}

            def _capture_with_ws(websocket, settings, serializer, **kwargs):
                orig_wrapped_send = websocket.send

                async def _probe_send(message: dict) -> None:
                    # Wait for the lock around the original raw send is inside orig_wrapped_send;
                    # to observe inner serialization, wrap raw_ws_send before? Instead we check
                    # by patching Starlette WebSocket.send on the instance? No: websocket.send IS
                    # _locked_ws_send, so we check that two concurrent send_text / send_bytes calls
                    # running after wrapping never overlap inside the underlying raw send.
                    await orig_wrapped_send(message)

                ws_ref["ws"] = websocket
                captured["serializer"] = serializer
                return _FakeWorker()

            class _ConcurrentSendRunner:
                def __init__(self, handle_sigint=False):
                    pass

                async def add_workers(self, worker):
                    pass

                async def run(self):
                    ws = ws_ref["ws"]
                    # Extract closure cell raw_ws_send inside _locked_ws_send and instrument it
                    # to assert mutual exclusion across await points.
                    locked_send = ws.send
                    raw_cell = None
                    for cell in locked_send.__closure__ or ():
                        if callable(cell.cell_contents) and not isinstance(cell.cell_contents, asyncio.Lock):
                            raw_cell = cell.cell_contents
                            break
                    assert raw_cell is not None

                    async def _SlowRawSend(msg: dict) -> None:
                        overlap_state["in_flight"] += 1
                        if overlap_state["in_flight"] > overlap_state["max_concurrent"]:
                            overlap_state["max_concurrent"] = overlap_state["in_flight"]
                        await asyncio.sleep(0.01)
                        try:
                            await raw_cell(msg)
                        finally:
                            overlap_state["in_flight"] -= 1

                    # Rebind raw_ws_send inside _locked_ws_send to test the lock's mutual exclusion.
                    for cell in locked_send.__closure__ or ():
                        if callable(cell.cell_contents) and not isinstance(cell.cell_contents, asyncio.Lock):
                            cell.cell_contents = _SlowRawSend
                            break

                    raw_hello = await ws.receive_text()
                    # Fire binary TTS frames concurrently with ping/pong text frames
                    await asyncio.gather(
                        ws.send_bytes(b"\x01\x02" * 320),
                        ws.send_bytes(b"\x03\x04" * 320),
                        captured["serializer"].deserialize(raw_hello),
                        ws.send_bytes(b"\x05\x06" * 320),
                    )
                    raw_ping = await ws.receive_text()
                    await asyncio.gather(
                        captured["serializer"].deserialize(raw_ping),
                        ws.send_bytes(b"\x07\x08" * 320),
                    )

            mock_worker.side_effect = _capture_with_ws
            mock_runner_cls.side_effect = _ConcurrentSendRunner

            with client.websocket_connect("/ws/device") as ws:
                ws.send_text(json.dumps({"type": "hello", "board": "esp32-s3-n16r8-kit"}))
                ws.send_text(json.dumps({"type": "ping"}))
                received_types: set[str] = set()
                received_bin = 0
                for _ in range(6):
                    msg = ws.receive()
                    if msg.get("text"):
                        received_types.add(json.loads(msg["text"])["type"])
                    elif msg.get("bytes"):
                        received_bin += 1
                self.assertEqual(received_types, {"welcome", "pong"})
                self.assertEqual(received_bin, 4)
                self.assertEqual(overlap_state["max_concurrent"], 1)

    def test_paced_device_output_bursts_headroom_and_flushes_tail(self) -> None:
        from unittest.mock import MagicMock

        from pipecat.frames.frames import OutputAudioRawFrame, StartFrame, TTSStoppedFrame
        from pipecat.processors.frame_processor import FrameDirection
        from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams
        from app.realtime.device_wire import DeviceWebSocketSerializer, PacedDeviceWebsocketOutputTransport

        sent: list[bytes] = []

        class _FakeClient:
            is_closing = False
            is_connected = True

            async def setup(self, _frame):
                return None

            async def send(self, data):
                if isinstance(data, (bytes, bytearray)):
                    sent.append(bytes(data))

        serializer = DeviceWebSocketSerializer(sample_rate=16000, num_channels=1)
        params = FastAPIWebsocketParams(
            audio_out_enabled=True,
            audio_out_sample_rate=16000,
            audio_out_channels=1,
            audio_out_10ms_chunks=4,
            add_wav_header=False,
            fixed_audio_packet_size=1280,
            serializer=serializer,
        )
        out = PacedDeviceWebsocketOutputTransport(
            transport=MagicMock(),
            client=_FakeClient(),
            params=params,
            burst_seconds=0.64,
            pacing_ratio=0.95,
            max_lead_seconds=1.5,
        )

        async def _run() -> float:
            out._sample_rate = 16000
            t0 = asyncio.get_running_loop().time()
            # 16 chunks * 40ms = 640ms initial burst must complete with ~0 sleep
            for _ in range(16):
                ok = await out.write_audio_frame(
                    OutputAudioRawFrame(audio=b"\x01\x02" * 640, sample_rate=16000, num_channels=1)
                )
                self.assertTrue(ok)
            burst_elapsed = asyncio.get_running_loop().time() - t0
            # TTSStoppedFrame arriving ahead of MediaSender audio queue must NOT reset pacing
            saved_origin = out._burst_start_monotonic
            await out.process_frame(TTSStoppedFrame(), FrameDirection.DOWNSTREAM)
            self.assertEqual(out._burst_start_monotonic, saved_origin)
            # Partial trailing 640B chunk sits in buffer until _flush_audio_tail flushes it
            await out.write_audio_frame(
                OutputAudioRawFrame(audio=b"\x03\x04" * 320, sample_rate=16000, num_channels=1)
            )
            self.assertEqual(len(sent), 16)
            await out._flush_audio_tail()
            out._reset_pacing()
            return burst_elapsed

        burst_elapsed = asyncio.run(_run())
        self.assertLess(burst_elapsed, 0.15)
        self.assertEqual(len(sent), 17)
        self.assertEqual(len(sent[-1]), 640)

    def test_browser_wire_forwards_voice_turn_ignored_and_hub_reaps_duplicate_device(self) -> None:
        from app.debug_hub import DebugHub
        from app.realtime.browser_wire import browser_message_for_sidecar_event
        from app.realtime.events import RealtimeEvent

        ev = RealtimeEvent(
            event_id="e-1",
            sequence=1,
            interaction_id="dev-1",
            source="swarm",
            type="voice.turn.ignored",
            timestamp="2026-12-09T07:50:00Z",
            payload={"reason": "too_short", "text": "嗯。"},
        )
        wire = browser_message_for_sidecar_event(ev)
        self.assertEqual(
            wire,
            {
                "type": "voice.turn.ignored",
                "timestamp": "2026-12-09T07:50:00Z",
                "reason": "too_short",
                "text": "嗯。",
            },
        )

        hub = DebugHub()
        hub.open_session("dev-old", "device", {"device_id": "aa:bb:cc"})
        hub.open_session("dev-new", "device", {"device_id": "aa:bb:cc"})
        closed = hub.close_stale_device_sessions("aa:bb:cc", except_sid="dev-new")
        self.assertEqual(closed, ["dev-old"])
        active = hub.active_devices()
        self.assertEqual([d["session_id"] for d in active], ["dev-new"])


if __name__ == "__main__":
    unittest.main()
