"""Drive a pipecat ``TTSService`` one utterance at a time, outside any pipeline.

``PreSynthQueueProcessor`` wants a plain object with ``run_tts(text, context_id)``
yielding audio frames. A pipecat ``TTSService`` is not that: it is a frame
processor that only works once it has been set up and started inside a
pipeline (that is where it learns its output sample rate, creates its audio
contexts and opens its connection). Calling ``run_tts`` on a service that was
merely constructed fails -- HTTP services such as OpenRouter crash with
``range() arg 3 must not be zero`` -- so before this adapter existed no
spoken reply ever reached the speaker.

``StandaloneTTS`` keeps the simple contract and uses the supported way of
driving a service: each utterance goes through a one-shot mini pipeline
``[tts, collector]`` (the same mechanism ``app.model_lab_preview.preview_speech``
has always used), and the collected audio frames are yielded back. A fresh
service is built per utterance, so no connection or state is shared between
the concurrent synthesis lanes, and a cancelled (barge-in) utterance leaves
nothing behind.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from loguru import logger
from pipecat.frames.frames import EndFrame, Frame, TTSAudioRawFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.tts_service import TTSService
from pipecat.workers.runner import WorkerRunner

from app.gateway_client import GatewayTtsResult, GatewayUnavailableError, stream_tts_via_gateway

# The rate the media plane's output transport runs at (pipecat's default); the
# transport resamples anything else, so this only picks what the service targets.
DEFAULT_OUTPUT_SAMPLE_RATE = PipelineParams().audio_out_sample_rate


@dataclass(frozen=True)
class DirectGatewayTTSConfig:
    """Parameters for bypassing per-sentence Pipecat mini-pipelines via Rust gateway."""

    gateway_url: str
    profile: str = "zh-en-mixed"
    preferred_provider: str | None = None
    disable_hedge: bool = True
    model: str | None = None
    voice: str | None = None
    speed: float | None = None
    pitch: int | None = None
    volume: float | None = None
    language_boost: str | None = None
    english_normalization: bool | None = None
    instructions: str | None = None


def _consume_result(task: asyncio.Task) -> None:
    """Retrieve a detached pipeline's outcome so a late failure is not reported as never-retrieved."""
    if not task.cancelled():
        task.exception()


_SYNTH_DONE = object()


class _AudioCollector(FrameProcessor):
    def __init__(self, chunk_queue: asyncio.Queue[TTSAudioRawFrame | object]) -> None:
        super().__init__()
        self._chunk_queue = chunk_queue

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSAudioRawFrame):
            self._chunk_queue.put_nowait(frame)
        await self.push_frame(frame, direction)


class StandaloneTTS:
    """``run_tts``/``stop`` facade over direct Rust gateway streaming or a Pipecat ``TTSService``."""

    def __init__(
        self,
        service_factory: Callable[[], TTSService],
        *,
        sample_rate: int = DEFAULT_OUTPUT_SAMPLE_RATE,
        direct_gateway_resolver: Callable[[], DirectGatewayTTSConfig | None] | None = None,
        on_gateway_selected: Callable[[GatewayTtsResult], None] | None = None,
    ) -> None:
        self._service_factory = service_factory
        self._sample_rate = sample_rate
        self._direct_gateway_resolver = direct_gateway_resolver
        self._on_gateway_selected = on_gateway_selected

    async def _run_direct_gateway(
        self,
        cfg: DirectGatewayTTSConfig,
        text: str,
        context_id: str,
    ) -> AsyncIterator[TTSAudioRawFrame]:
        recorded = False
        async for pcm_chunk, meta in stream_tts_via_gateway(
            cfg.gateway_url,
            text=text,
            profile=cfg.profile,
            preferred_provider=cfg.preferred_provider,
            disable_hedge=cfg.disable_hedge,
            model=cfg.model,
            voice=cfg.voice,
            speed=cfg.speed,
            pitch=cfg.pitch,
            volume=cfg.volume,
            language_boost=cfg.language_boost,
            english_normalization=cfg.english_normalization,
            instructions=cfg.instructions,
            sample_rate=self._sample_rate,
        ):
            if not recorded:
                recorded = True
                if self._on_gateway_selected is not None:
                    self._on_gateway_selected(meta)
            yield TTSAudioRawFrame(
                audio=pcm_chunk,
                sample_rate=meta.sample_rate,
                num_channels=1,
                context_id=context_id,
            )

    async def run_tts(self, text: str, context_id: str) -> AsyncIterator[TTSAudioRawFrame]:
        gw_cfg = self._direct_gateway_resolver() if self._direct_gateway_resolver is not None else None
        if gw_cfg is not None and gw_cfg.gateway_url:
            yielded_gw = False
            try:
                async for frame in self._run_direct_gateway(gw_cfg, text, context_id):
                    yielded_gw = True
                    yield frame
                if yielded_gw:
                    return
            except GatewayUnavailableError as exc:
                logger.debug(f"[standalone-tts] Rust gateway unavailable ({exc}); falling back to Pipecat TTS")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[standalone-tts] Rust gateway stream failed ({exc}); falling back to Pipecat TTS")
                if yielded_gw:
                    return

        chunk_queue: asyncio.Queue[TTSAudioRawFrame | object] = asyncio.Queue()
        collector = _AudioCollector(chunk_queue)
        worker = PipelineWorker(
            Pipeline([self._service_factory(), collector]),
            cancel_on_idle_timeout=False,
            params=PipelineParams(audio_out_sample_rate=self._sample_rate),
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)

        run_task = asyncio.ensure_future(runner.run())
        run_task.add_done_callback(lambda _t: chunk_queue.put_nowait(_SYNTH_DONE))
        try:
            await worker.queue_frame(TTSSpeakFrame(text))
            await worker.queue_frame(EndFrame())
            while True:
                item = await chunk_queue.get()
                if item is _SYNTH_DONE:
                    break
                yield item  # type: ignore[misc]
            run_task.result()
        except asyncio.CancelledError:
            # Barge-in: give control back at once and leave the mini pipeline
            # to finish on its own. Its EndFrame is already queued, so it winds
            # down by itself once the in-flight request returns (a few seconds
            # at worst); cancelling or awaiting it instead would stall the user
            # being heard behind that request, and pipecat's runner does not
            # reliably unwind when cancelled mid-request.
            run_task.add_done_callback(_consume_result)
            raise

    async def stop(self, frame: object) -> None:
        # Nothing outlives a single utterance, so there is nothing to release.
        return None
