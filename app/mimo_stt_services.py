"""Xiaomi MiMo ASR (mimo-v2.5-asr) segmented transcription service."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator

import httpx
from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.utils.time import time_now_iso8601

from app.mimo_tts_services import resolve_mimo_base_url

MIMO_ASR_MODEL = "mimo-v2.5-asr"


class MimoSTTService(SegmentedSTTService):
    """Segmented STT using Xiaomi MiMo's multimodal chat-completions audio input."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = MIMO_ASR_MODEL,
        language_hint: str | None = None,
        base_url: str | None = None,
    ) -> None:
        super().__init__(settings=STTSettings(model=model, language=None))
        resolved_base = (base_url or resolve_mimo_base_url(api_key)).rstrip("/")
        self._model = model
        self._language_hint = language_hint
        self._client = httpx.AsyncClient(
            base_url=resolved_base,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=httpx.Timeout(30.0, connect=10.0),
        )

    def can_generate_metrics(self) -> bool:
        return True

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        await self.start_processing_metrics()
        try:
            b64 = base64.b64encode(audio).decode("ascii")
            # Verified against MiMo gateway: mimo-v2.5-asr rejects any text part in messages.
            payload = {
                "model": self._model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_audio",
                                "input_audio": {"data": f"data:audio/wav;base64,{b64}"},
                            }
                        ],
                    }
                ],
            }
            response = await self._client.post("/chat/completions", json=payload)
            response.raise_for_status()
            data = response.json()
            text = (
                ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            ).strip()
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
            yield ErrorFrame(error=f"MiMo transcription failed: {exc}")
            return
        finally:
            await self.stop_processing_metrics()

        if text:
            yield TranscriptionFrame(text, self._user_id, time_now_iso8601(), result=data)

    async def cleanup(self) -> None:
        try:
            await super().cleanup()
        finally:
            await self._client.aclose()
