"""Tests for the Xiaomi MiMo TTS provider integration.

Covers the three integration surfaces of the provider pool wiring:

- Model Provider pool registration (``CAPABILITY_PROVIDERS`` + the
  ``available_models`` catalog for provider ``mimo``).
- Settings wiring (``MIMO_API_KEY`` -> ``settings.mimo_api_key``).
- The streaming chat-completions ``run_tts`` decode path, against a fake
  openai-style client -- no network and no real key needed. The live wire
  contract is documented in app/mimo_tts_services.py's docstring
  (derived from Xiaomi's official docs and deliberately NOT claimed as
  live-verified from this repo), so these tests pin the code to that
  documented contract.
"""

import asyncio
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import model_providers as model_providers_module
from app.config import load_settings
from app.mimo_tts_services import (
    MIMO_DEFAULT_TTS_MODEL,
    MIMO_DEFAULT_VOICE,
    MIMO_TTS_MODELS,
    MIMO_TTS_SAMPLE_RATE,
    MIMO_TTS_VOICES,
    MIMO_VOICECLONE_MODEL,
    MIMO_VOICEDESIGN_MODEL,
    MimoTTSService,
    build_mimo_tts,
)
from app.model_adapters import _cloud_adapter_for
from app.model_providers import CAPABILITY_PROVIDERS, available_models
from pipecat.frames.frames import ErrorFrame, TTSAudioRawFrame


def _audio_chunk(pcm: bytes) -> SimpleNamespace:
    """One docs-shaped SSE chunk: choices[0].delta.audio = {"data": b64}."""
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(audio={"data": base64.b64encode(pcm).decode("ascii")})
            )
        ]
    )


def _empty_chunk() -> SimpleNamespace:
    """A chunk with choices but no audio payload (kept-but-skipped shape)."""
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(audio=None))])


async def _drain(async_gen) -> list:
    frames = []
    async for frame in async_gen:
        frames.append(frame)
    return frames


class _FakeStream:
    """Minimal openai-SDK AsyncStream stand-in (aiter + close)."""

    def __init__(self, chunks: list) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)

    async def close(self) -> None:
        self.closed = True


class _FakeCompletions:
    """Records chat.completions.create kwargs; returns chunks or raises."""

    def __init__(self, chunks: list | None = None, error: Exception | None = None) -> None:
        self._chunks = chunks or []
        self._error = error
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return _FakeStream(self._chunks)


class _FakeClient:
    """The only MimoTTSService surface run_tts touches: chat.completions."""

    def __init__(self, completions: _FakeCompletions) -> None:
        self.chat = SimpleNamespace(completions=completions)

    async def close(self) -> None:
        pass


def _build_service(**kwargs) -> MimoTTSService:
    with patch.dict(os.environ, {"MIMO_API_KEY": "test-key"}, clear=False):
        return build_mimo_tts(load_settings(), **kwargs)


class MimoProviderPoolTests(unittest.TestCase):
    """Pool registration and catalog surface (app/model_providers.py)."""

    def test_provider_registered_in_speech_pool(self) -> None:
        self.assertIn("mimo", CAPABILITY_PROVIDERS["speech"])

    def test_available_models_lists_mimo_tts_series(self) -> None:
        self.assertEqual(
            available_models(load_settings(), "speech", "mimo"), list(MIMO_TTS_MODELS)
        )

    def test_settings_load_mimo_api_key(self) -> None:
        with patch.dict(os.environ, {"MIMO_API_KEY": "test-key"}, clear=False):
            self.assertEqual(load_settings().mimo_api_key, "test-key")

    def test_settings_default_mimo_api_key_is_empty(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(load_settings().mimo_api_key, "")


class BuildMimoTTSTests(unittest.TestCase):
    """Builder defaults and the voicedesign build-time guard."""

    def test_build_mimo_tts_defaults(self) -> None:
        service = _build_service()

        self.assertIsInstance(service, MimoTTSService)
        self.assertEqual(service._model, MIMO_DEFAULT_TTS_MODEL)
        self.assertEqual(service._voice, MIMO_DEFAULT_VOICE)
        self.assertIsNone(service._instructions)

    def test_build_mimo_tts_voicedesign_requires_instructions(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "voice-design description"):
            _build_service(model=MIMO_VOICEDESIGN_MODEL)

    def test_build_mimo_tts_voicedesign_with_instructions_is_accepted(self) -> None:
        service = _build_service(
            model=MIMO_VOICEDESIGN_MODEL, instructions="Give me a young male tone."
        )
        self.assertEqual(service._model, MIMO_VOICEDESIGN_MODEL)


class MimoRunTtsTests(unittest.TestCase):
    """The streaming chat-completions decode path against a fake client."""

    def test_run_tts_streams_pcm_frames_and_request_shape(self) -> None:
        service = _build_service(voice="冰糖", instructions="用开心的语气说")
        completions = _FakeCompletions(
            [_audio_chunk(b"\x01\x00\x02\x00"), _empty_chunk(), _audio_chunk(b"\x03\x00")]
        )
        service._client = _FakeClient(completions)

        frames = asyncio.run(_drain(service.run_tts("你好，世界", "ctx-1")))

        audio_frames = [f for f in frames if isinstance(f, TTSAudioRawFrame)]
        self.assertEqual(len(audio_frames), 2)
        self.assertEqual(audio_frames[0].audio, b"\x01\x00\x02\x00")
        self.assertEqual(audio_frames[1].audio, b"\x03\x00")
        for frame in audio_frames:
            self.assertEqual(frame.sample_rate, MIMO_TTS_SAMPLE_RATE)
            self.assertEqual(frame.num_channels, 1)
            self.assertEqual(frame.context_id, "ctx-1")

        request = completions.calls[0]
        self.assertEqual(request["model"], MIMO_DEFAULT_TTS_MODEL)
        self.assertTrue(request["stream"])
        # Docs-verbatim roles: instructions in the optional user message,
        # the synthesis target in the assistant message.
        self.assertEqual(
            request["messages"],
            [
                {"role": "user", "content": "用开心的语气说"},
                {"role": "assistant", "content": "你好，世界"},
            ],
        )
        self.assertEqual(
            request["extra_body"], {"audio": {"format": "pcm16", "voice": "冰糖"}}
        )
        # The SSE stream is released even on clean completion.
        self.assertTrue(completions.calls)
        self.assertEqual(len(completions.calls), 1)

    def test_run_tts_without_instructions_omits_user_message(self) -> None:
        service = _build_service()
        completions = _FakeCompletions([_audio_chunk(b"\x01\x00")])
        service._client = _FakeClient(completions)

        frames = asyncio.run(_drain(service.run_tts("Hello there", "ctx-2")))

        self.assertEqual(len(frames), 1)
        request = completions.calls[0]
        self.assertEqual(
            request["messages"], [{"role": "assistant", "content": "Hello there"}]
        )

    def test_run_tts_voicedesign_omits_voice_key(self) -> None:
        service = _build_service(
            model=MIMO_VOICEDESIGN_MODEL, instructions="Give me a young male tone."
        )
        completions = _FakeCompletions([_audio_chunk(b"\x01\x00")])
        service._client = _FakeClient(completions)

        frames = asyncio.run(_drain(service.run_tts("Yes, I had a sandwich.", "ctx-3")))

        self.assertEqual(len(frames), 1)
        request = completions.calls[0]
        # voicedesign derives the voice from the user message -- a preset
        # voice id must NOT ride along in the audio object.
        self.assertEqual(request["extra_body"], {"audio": {"format": "pcm16"}})

    def test_run_tts_error_yields_error_frame(self) -> None:
        service = _build_service()
        completions = _FakeCompletions(error=RuntimeError("boom"))
        service._client = _FakeClient(completions)

        frames = asyncio.run(_drain(service.run_tts("你好", "ctx-4")))

        self.assertEqual(len(frames), 1)
        self.assertIsInstance(frames[0], ErrorFrame)


class MimoAdapterVoiceFieldTests(unittest.TestCase):
    """Model Lab cloud:speech voice-field injection for provider mimo."""

    def _with_providers_file(self, model: str | None):
        """Run _cloud_adapter_for('speech') against a temp providers file
        whose speech provider is mimo with the given model."""
        payload = {"mode": "cloud", "cloud": {"speech": {"provider": "mimo", "model": model}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model_providers.json"
            path.write_text(json.dumps(payload))
            with patch.object(model_providers_module, "_DEFAULT_PATH", path):
                return _cloud_adapter_for("speech")

    def _voice_field(self, spec):
        return next(f for f in spec.fields if f.key == "voice")

    def test_preset_model_gets_voice_select(self) -> None:
        spec = self._with_providers_file(MIMO_DEFAULT_TTS_MODEL)
        voice = self._voice_field(spec)
        self.assertEqual(voice.kind, "select")
        self.assertEqual(voice.options, list(MIMO_TTS_VOICES))

    def test_unset_model_defaults_to_voice_select(self) -> None:
        spec = self._with_providers_file(None)
        voice = self._voice_field(spec)
        self.assertEqual(voice.kind, "select")
        self.assertEqual(voice.options, list(MIMO_TTS_VOICES))

    def test_voiceclone_model_keeps_free_text(self) -> None:
        spec = self._with_providers_file(MIMO_VOICECLONE_MODEL)
        voice = self._voice_field(spec)
        self.assertEqual(voice.kind, "text")
        self.assertIsNone(voice.options)
        self.assertIn("data:audio/mpeg;base64", voice.help or "")

    def test_voicedesign_model_keeps_free_text_and_marks_inert(self) -> None:
        spec = self._with_providers_file(MIMO_VOICEDESIGN_MODEL)
        voice = self._voice_field(spec)
        self.assertEqual(voice.kind, "text")
        self.assertIsNone(voice.options)
        self.assertIn("Inert", voice.help or "")


if __name__ == "__main__":
    unittest.main()
