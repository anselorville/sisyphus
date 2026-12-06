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


if __name__ == "__main__":
    unittest.main()
