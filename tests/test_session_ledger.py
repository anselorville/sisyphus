"""Tests for ConversationSessionLedger, session-pinned TTS, and direct gateway StandaloneTTS."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from app.gateway_client import GatewayTtsResult, GatewayUnavailableError
from app.realtime.events import RealtimeEvent
from app.realtime.session_ledger import ConversationSessionLedger
from app.realtime.standalone_tts import DirectGatewayTTSConfig, StandaloneTTS


class ConversationSessionLedgerTests(unittest.TestCase):
    def test_same_session_within_timeout_and_rotates_after_idle_gap(self) -> None:
        now = [1000.0]
        wall = [1_700_000_000.0]
        ledger = ConversationSessionLedger(
            idle_timeout_s=600.0,
            mono_clock=lambda: now[0],
            wall_clock=lambda: wall[0],
        )

        # Turn 1 opens a new conversation session.
        s1, rot1 = ledger.touch_turn("device:esp32-1")
        self.assertTrue(rot1)
        self.assertEqual(s1.turn_count, 1)

        # Pin TTS provider + voice on first synthesis.
        ledger.pin_tts(
            "device:esp32-1",
            provider="minimax",
            model="speech-2.8-turbo",
            voice="male-qn-badao-jingpin",
        )

        # 5 minutes later (300s <= 600s): still the SAME conversation session & same pinned TTS.
        now[0] += 300.0
        wall[0] += 300.0
        s2, rot2 = ledger.touch_turn("device:esp32-1")
        self.assertFalse(rot2)
        self.assertEqual(s2.session_id, s1.session_id)
        self.assertEqual(s2.turn_count, 2)
        self.assertEqual(s2.pinned_tts_provider, "minimax")
        self.assertEqual(s2.pinned_tts_voice, "male-qn-badao-jingpin")

        # 1 hour later (3600s > 600s): rotates into a NEW conversation session.
        now[0] += 3600.0
        wall[0] += 3600.0
        s3, rot3 = ledger.touch_turn("device:esp32-1")
        self.assertTrue(rot3)
        self.assertNotEqual(s3.session_id, s1.session_id)
        self.assertEqual(s3.turn_count, 1)
        self.assertIsNone(s3.pinned_tts_provider)

        snap = ledger.snapshot()
        self.assertEqual(len(snap["active"]), 1)
        self.assertEqual(snap["active"][0]["session_id"], s3.session_id)
        self.assertEqual(len(snap["recent_closed"]), 1)
        self.assertEqual(snap["recent_closed"][0]["session_id"], s1.session_id)


class DirectGatewayStandaloneTTSTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_gateway_streams_audio_and_pins_session_without_pipecat_worker(self) -> None:
        ledger = ConversationSessionLedger(idle_timeout_s=600.0)
        ledger.touch_turn("device:esp32-1")

        seen_kwargs: dict = {}

        async def _fake_stream(base_url: str, **kwargs):
            seen_kwargs["base_url"] = base_url
            seen_kwargs.update(kwargs)
            meta = GatewayTtsResult(
                provider="minimax",
                model="speech-2.8-turbo",
                ttfb_ms=180,
                hedged=False,
                sample_rate=16000,
                voice="male-qn-badao-jingpin",
            )
            yield b"\x01\x00" * 320, meta
            yield b"\x02\x00" * 320, meta

        factory_called = False

        def _should_not_build_pipecat():
            nonlocal factory_called
            factory_called = True
            raise AssertionError("Pipecat TTSService factory should not be called when direct gateway succeeds")

        tts = StandaloneTTS(
            _should_not_build_pipecat,
            sample_rate=16000,
            direct_gateway_resolver=lambda: DirectGatewayTTSConfig(
                gateway_url="http://127.0.0.1:7862",
                profile="zh-en-mixed",
                preferred_provider="minimax",
                disable_hedge=True,
                model="speech-2.8-turbo",
                voice="male-qn-badao-jingpin",
            ),
            on_gateway_selected=lambda m: ledger.pin_tts(
                "device:esp32-1",
                provider=m.provider,
                model=m.model,
                voice=m.voice,
            ),
        )

        with patch("app.realtime.standalone_tts.stream_tts_via_gateway", _fake_stream):
            frames = [f async for f in tts.run_tts("你好，我是马库斯。", "ctx-1")]

        self.assertFalse(factory_called)
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0].sample_rate, 16000)
        self.assertEqual(seen_kwargs["preferred_provider"], "minimax")
        self.assertTrue(seen_kwargs["disable_hedge"])
        active = ledger.current_session("device:esp32-1")
        assert active is not None
        self.assertEqual(active.pinned_tts_provider, "minimax")
        self.assertEqual(active.pinned_tts_model, "speech-2.8-turbo")
        self.assertEqual(active.pinned_tts_voice, "male-qn-badao-jingpin")

    async def test_event_sink_stamps_conversation_session_id_and_rotation(self) -> None:
        from app.api.realtime import _create_session_event_sink

        now = [100.0]
        ledger = ConversationSessionLedger(idle_timeout_s=600.0, mono_clock=lambda: now[0])
        sent_bridge: list[RealtimeEvent] = []

        class _Bridge:
            is_connected = True

            async def send(self, event, _priority=None) -> None:
                sent_bridge.append(event)

        async def _send_client(_msg: dict) -> None:
            return None

        sink = _create_session_event_sink(
            _Bridge(),  # type: ignore[arg-type]
            _send_client,
            session_id="dev-1",
            session_ledger=ledger,
            endpoint_key_provider=lambda: "device:e8:3d:c1",
        )

        await sink(
            RealtimeEvent(
                event_id="e1",
                sequence=1,
                source="pipecat",
                type="voice.transcript.final",
                timestamp="2026-12-07T00:00:00Z",
                payload={"text": "今天天气怎么样"},
            )
        )
        now[0] += 120.0
        await sink(
            RealtimeEvent(
                event_id="e2",
                sequence=2,
                source="pipecat",
                type="voice.transcript.final",
                timestamp="2026-12-07T00:02:00Z",
                payload={"text": "明天呢"},
            )
        )
        now[0] += 1800.0
        await sink(
            RealtimeEvent(
                event_id="e3",
                sequence=3,
                source="pipecat",
                type="voice.transcript.final",
                timestamp="2026-12-07T00:32:00Z",
                payload={"text": "介绍一下你自己"},
            )
        )

        self.assertEqual(len(sent_bridge), 3)
        c1 = sent_bridge[0].payload["conversation_session_id"]
        c2 = sent_bridge[1].payload["conversation_session_id"]
        c3 = sent_bridge[2].payload["conversation_session_id"]
        self.assertTrue(sent_bridge[0].payload["session_rotated"])
        self.assertEqual(c1, c2)
        self.assertFalse(sent_bridge[1].payload["session_rotated"])
        self.assertNotEqual(c2, c3)
        self.assertTrue(sent_bridge[2].payload["session_rotated"])

    async def test_gateway_unavailable_raises_cleanly_to_fallback_factory(self) -> None:
        async def _down_stream(_base_url: str, **_kwargs):
            raise GatewayUnavailableError("down")
            yield  # pragma: no cover

        called = False

        def _fake_factory():
            nonlocal called
            called = True
            raise RuntimeError("fallback_reached")

        tts = StandaloneTTS(
            _fake_factory,
            sample_rate=16000,
            direct_gateway_resolver=lambda: DirectGatewayTTSConfig(gateway_url="http://127.0.0.1:7862"),
        )
        with patch("app.realtime.standalone_tts.stream_tts_via_gateway", _down_stream):
            with self.assertRaisesRegex(RuntimeError, "fallback_reached"):
                async for _ in tts.run_tts("hi", "ctx-2"):
                    pass
        self.assertTrue(called)


if __name__ == "__main__":
    unittest.main()
