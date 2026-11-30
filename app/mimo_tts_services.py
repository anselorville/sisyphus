"""Xiaomi MiMo TTS (MiMo-V2.5-TTS series) streaming chat-completions TTS.

Docs (contract source, Chinese):
https://mimo.mi.com/docs/zh-CN/quick-start/usage-guide/audio/speech-synthesis-v2.5

MiMo's speech-synthesis API is *chat-completions shaped* (OpenAI-compatible
transport, Bearer MIMO_API_KEY, base https://api.xiaomimimo.com/v1): the
text to synthesize rides in an ``assistant``-role message -- NOT a ``user``
one -- optional natural-language style instructions ride in a preceding
``user``-role message, and audio parameters ride in a top-level ``audio``
object of an otherwise-standard POST /chat/completions:

    {
      "model": "mimo-v2.5-tts",
      "messages": [
        {"role": "user", "content": "<style instructions, optional>"},
        {"role": "assistant", "content": "<text to synthesize>"}
      ],
      "audio": {"format": "pcm16", "voice": "<preset voice id>"},
      "stream": true
    }

Streaming (SSE): each data chunk carries base64-encoded 24kHz PCM16LE mono
audio in ``choices[0].delta.audio["data"]``; concatenated chunks form the
full utterance (this is exactly what ``run_tts`` yields as
``TTSAudioRawFrame``s). Non-streaming instead wraps the same audio in a WAV
container in ``choices[0].message.audio.data`` -- unused here: this is a
realtime pipeline and ``mimo-v2.5-tts``' documented low-latency streaming
is the whole point of adding the provider.

Model variants (selectable via the Model Provider UI, see
app/model_providers.py's ``MIMO_TTS_MODELS``):

- ``mimo-v2.5-tts``: preset voices (``audio.voice`` = one of
  ``MIMO_TTS_VOICES``); the only variant whose streaming is real.
- ``mimo-v2.5-tts-voicedesign``: the voice is *designed* from the required
  ``user``-message text description (Model Lab ``instructions_template``);
  ``audio.voice`` is NOT sent; per the docs, streaming is degraded to a
  compatibility mode that returns the whole utterance as one end-of-
  inference burst -- fine for this code path (one chunk), just not low
  latency.
- ``mimo-v2.5-tts-voiceclone``: ``audio.voice`` is instead a
  ``data:audio/mpeg;base64,...`` (or ``audio/wav``) data-URI sample, max
  10MB, passed through the same Model Lab ``voice`` field verbatim; same
  degraded streaming as voicedesign.

Style control: the Model Lab ``cloud:speech`` ``instructions_template``
value maps verbatim onto the ``user`` message -- MiMo's documented
"natural language control" mechanism (the docs' own examples are free-form
Chinese/English delivery descriptions).

VERIFICATION STATUS -- derived from the official docs page above, NOT
live-verified from this repo (no MIMO_API_KEY configured here at time of
writing). Explicitly unverified live: error-path wire shapes, actual
time-to-first-chunk, whether an audio-less chunk stream can occur mid-
utterance, and both non-preset model variants' behavior. The docs state
billing is 限时免费 (limited-time free) as of the page's 2026-07-15 update.
"""

from __future__ import annotations

import base64
import os
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from loguru import logger
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language
from pipecat.utils.tracing.service_decorators import traced_tts

from app.config import Settings

# Xiaomi MiMo's OpenAI-compatible API roots: standard platform keys talk to
# api.xiaomimimo.com/v1, whereas Token Plan keys ("tp-...") authenticate against
# token-plan-cn.xiaomimimo.com/v1 (overridable via MIMO_BASE_URL).
MIMO_BASE_URL = "https://api.xiaomimimo.com/v1"
MIMO_TOKEN_PLAN_CN_BASE_URL = "https://token-plan-cn.xiaomimimo.com/v1"


def resolve_mimo_base_url(api_key: str) -> str:
    explicit = os.environ.get("MIMO_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    if api_key.strip().startswith("tp-"):
        return MIMO_TOKEN_PLAN_CN_BASE_URL
    return MIMO_BASE_URL

# The three documented MiMo-V2.5-TTS series model ids (see module
# docstring). "mimo-v2.5-tts" first: it is the preset-voice default and
# the only variant whose streaming is real low-latency rather than a
# compatibility-mode single burst.
MIMO_DEFAULT_TTS_MODEL = "mimo-v2.5-tts"
MIMO_VOICEDESIGN_MODEL = "mimo-v2.5-tts-voicedesign"
MIMO_VOICECLONE_MODEL = "mimo-v2.5-tts-voiceclone"
MIMO_TTS_MODELS: tuple[str, ...] = (
    MIMO_DEFAULT_TTS_MODEL,
    MIMO_VOICEDESIGN_MODEL,
    MIMO_VOICECLONE_MODEL,
)

# Streaming output is documented as "24kHz PCM16LE mono"; PCM16 chunks are
# yielded raw (no container), so the service advertises 24000/1 to Pipecat.
MIMO_TTS_SAMPLE_RATE = 24000

# Preset voices (docs' 预置音色列表, verbatim ids -- four are Chinese words).
# mimo_default's concrete voice is cluster-dependent (China cluster: 冰糖;
# others: Mia), which is exactly why it stays a selectable option.
MIMO_DEFAULT_VOICE = "mimo_default"
MIMO_TTS_VOICES: tuple[str, ...] = (
    "mimo_default",
    "冰糖",
    "茉莉",
    "苏打",
    "白桦",
    "Mia",
    "Chloe",
    "Milo",
    "Dean",
)

# Same connect-timeout rationale as OPENROUTER_CONNECT_TIMEOUT_SECS in
# app/openrouter_services.py: the openai SDK's default httpx client keeps a
# 5s connect budget, and a slow TLS handshake on an otherwise-healthy
# route then surfaces as a misleading APITimeoutError. 15s is generous
# without affecting the read/write budget of actual response streaming.
MIMO_CONNECT_TIMEOUT_SECS = 15.0


class MimoTTSService(TTSService):
    """Streaming TTS over MiMo's chat-completions speech-synthesis API.

    One independent HTTP request per utterance (no persistent connection
    to keep warm or resync, unlike ``MiniMaxWSTTSService``), so barge-in
    cancellation is just the async generator being closed -- the openai
    SDK stream is closed in ``run_tts``'s ``finally``.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = MIMO_DEFAULT_TTS_MODEL,
        voice: str = MIMO_DEFAULT_VOICE,
        instructions: str | None = None,
        base_url: str | None = None,
        **kwargs: Any,
    ) -> None:
        # push_start_frame/push_stop_frames: the base class brackets the
        # yielded audio in TTSStarted/StoppedFrames itself (same flags
        # MiniMaxWSTTSService uses), so run_tts only yields audio frames.
        resolved_base = (base_url or resolve_mimo_base_url(api_key)).rstrip("/")
        kwargs.setdefault(
            "settings",
            TTSSettings(model=model, voice=voice, language=Language.ZH),
        )
        super().__init__(
            sample_rate=MIMO_TTS_SAMPLE_RATE,
            push_start_frame=True,
            push_stop_frames=True,
            **kwargs,
        )
        self._api_key = api_key
        self._model = model
        self._voice = voice
        self._instructions = instructions
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=resolved_base,
            # Same rebuild-with-explicit-timeout pattern as
            # OpenRouterTTSService: AsyncOpenAI's default client keeps a 5s
            # connect timeout; a longer connect budget avoids flaky
            # handshake timeouts while leaving the 600s read/write budget
            # untouched. keepalive_expiry=None: never expire pooled
            # connections between conversational turns.
            http_client=DefaultAsyncHttpxClient(
                limits=httpx.Limits(
                    max_keepalive_connections=100, max_connections=1000, keepalive_expiry=None
                ),
                timeout=httpx.Timeout(600.0, connect=MIMO_CONNECT_TIMEOUT_SECS),
            ),
        )

    def can_generate_metrics(self) -> bool:
        return True

    def _audio_request(self) -> dict[str, Any]:
        """The top-level ``audio`` request object (docs-verbatim shape).

        ``pcm16`` always: the streaming contract's documented concatenable
        raw format. ``voice`` only for the models that take a voice
        selector: voicedesign derives its voice from the user-message
        description instead (sending a preset id there is meaningless and
        the docs' voicedesign examples send no ``voice`` key).
        """
        payload: dict[str, Any] = {"format": "pcm16"}
        if self._model == MIMO_VOICEDESIGN_MODEL:
            return payload
        if self._voice:
            payload["voice"] = self._voice
        return payload

    @traced_tts
    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame, None]:
        logger.debug(f"{self}: Generating TTS [{text}]")
        # Docs-verbatim roles: target text in the assistant message;
        # instructions (when configured) in an optional user message that
        # never reaches the synthesized audio.
        messages: list[dict[str, str]] = []
        if self._instructions:
            messages.append({"role": "user", "content": self._instructions})
        messages.append({"role": "assistant", "content": text})

        try:
            await self.start_ttfb_metrics()
            await self.start_tts_usage_metrics(text)
            stream = await self._client.chat.completions.create(
                model=self._model,
                messages=messages,
                stream=True,
                # The ``audio`` object is not a chat-completions standard
                # parameter the openai SDK models generically (MiMo's own
                # examples pass it as a raw top-level key), so it rides via
                # the SDK's documented vendor escape hatch, merged verbatim
                # into the JSON body.
                extra_body={"audio": self._audio_request()},
            )
            first_chunk = True
            try:
                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    audio = getattr(delta, "audio", None)
                    if not isinstance(audio, dict) or not audio.get("data"):
                        continue
                    pcm_bytes = base64.b64decode(audio["data"])
                    if not pcm_bytes:
                        continue
                    if first_chunk:
                        await self.stop_ttfb_metrics()
                        first_chunk = False
                    yield TTSAudioRawFrame(
                        audio=pcm_bytes,
                        sample_rate=MIMO_TTS_SAMPLE_RATE,
                        num_channels=1,
                        context_id=context_id,
                    )
            finally:
                # Also runs on barge-in (GeneratorExit): releases the SSE
                # connection so a cancelled utterance leaves nothing open.
                await stream.close()
        except Exception as exc:
            logger.error(f"{self}: TTS failed: {exc}")
            yield ErrorFrame(error=f"MiMo TTS failed: {exc}")

    async def cleanup(self):
        """Close the underlying openai/httpx client on service teardown."""
        await super().cleanup()
        await self._client.close()


def build_mimo_tts(
    settings: Settings,
    *,
    model: str | None = None,
    voice: str | None = None,
    instructions: str | None = None,
    speed: float | None = None,
) -> MimoTTSService:
    """Construct the MiMo TTS service pointed at api.xiaomimimo.com.

    ``voice``/``instructions`` come from Model Lab's ``cloud:speech``
    values (``voice`` is a MiMo preset voice id, or -- for the
    voiceclone model -- the data-URI sample; ``instructions`` is the
    ``user``-message delivery description). ``model`` comes from the
    Model Provider selection. Requires ``settings.mimo_api_key``.

    ``speed`` is accepted-but-inert (same posture as
    ``build_openrouter_tts``'s temperature/top_p): MiMo's API has no
    speed field -- the docs' speed mechanism is natural-language control,
    i.e. the ``instructions`` value ("语速稍快" and friends). Deliberately
    not auto-folded into the instructions: silently rewriting a user's
    style text is worse than leaving the knob inert.

    voicedesign guard: the docs make the ``user``-message voice-design
    description *required* for ``mimo-v2.5-tts-voicedesign``; failing
    fast at build time with a pointed message beats a per-utterance
    server error deep inside a live call.
    """
    resolved_model = model or MIMO_DEFAULT_TTS_MODEL
    if resolved_model == MIMO_VOICEDESIGN_MODEL and not instructions:
        raise RuntimeError(
            "Cloud speech provider 'mimo' model 'mimo-v2.5-tts-voicedesign' "
            "requires a voice-design description -- set the Model Lab "
            "cloud:speech Style/Delivery instructions field."
        )
    return MimoTTSService(
        api_key=settings.mimo_api_key,
        model=resolved_model,
        voice=voice or MIMO_DEFAULT_VOICE,
        instructions=instructions,
    )
