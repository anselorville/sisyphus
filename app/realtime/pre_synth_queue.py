"""Pre-synthesis scheduler: concurrent TTS with in-order playback.

Why this exists: the TTS service serializes every utterance (a single
WebSocket connection cannot interleave two synthesis requests, so
`run_tts` holds an asyncio.Lock). That means utterance B's synthesis does
not even start until A's audio fully arrives -- the user hears a pause
between sentences equal to the *full* synthesis time of the previous one,
not just its playback.

This processor fixes that with a pre-synthesis pool:

  SpeechQueue ──┬─ worker[0] (own TTS connection) ─┐
                ├─ worker[1] (own TTS connection) ─┼─► ordered audio buffer ─► downstream
                └─ worker[2] (own TTS connection) ─┘

- N workers each own an independent TTS service instance (hence N
  independent WebSocket connections, each with its own lock).
- Every worker pulls the next speech request and synthesizes it to audio
  chunks tagged with its sequence number.
- A single playback coroutine drains the chunks IN SEQUENCE ORDER, so
  utterance A's audio is always played before B's, but B was already
  synthesized while A was still playing -- no inter-sentence pause from
  waiting on synthesis.

Barge-in (`UserStartedSpeakingFrame`) cancels synthesis and playback and
drops unplayed audio, matching the old single-consumer behavior.
"""

from __future__ import annotations

import array
import asyncio
import sys
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InterruptionFrame,
    StartFrame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
    UserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.tts_service import TTSService

from .speech_queue import QueueClosed, SpeechQueue, SpeechRequest

DEFAULT_DUCK_GAIN = 0.3


def scale_pcm16_gain(audio: bytes, gain: float) -> bytes:
    """Scale signed 16-bit little-endian PCM amplitude cleanly without audioop."""
    if not audio or gain >= 0.999:
        return audio
    if gain <= 0.0:
        return b"\x00" * len(audio)
    usable = len(audio) - (len(audio) % 2)
    samples = array.array("h")
    samples.frombytes(audio[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    for i, sample in enumerate(samples):
        scaled = int(sample * gain)
        if scaled > 32767:
            scaled = 32767
        elif scaled < -32768:
            scaled = -32768
        samples[i] = scaled
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes() + audio[usable:]


class PreSynthQueueProcessor(FrameProcessor):
    """Concurrent TTS pre-synthesis with in-order playback (see module doc)."""

    def __init__(
        self,
        queue: SpeechQueue,
        *,
        tts_factory,
        concurrency: int = 3,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._queue = queue
        self._tts_factory = tts_factory
        self._concurrency = max(1, concurrency)
        self._workers: list[asyncio.Task] = []
        self._playback_task: asyncio.Task | None = None

        # seq -> streaming chunk queue, in request order; playback drains from
        # the lowest available seq immediately as frames arrive.
        self._next_seq = 0
        self._pending: dict[int, asyncio.Queue[TTSAudioRawFrame | None]] = {}
        self._chunk_condition = asyncio.Condition()
        self._closed = False
        # Requests a worker has taken but not finished synthesizing: more
        # audio is on its way while this is non-zero.
        self._in_flight = 0
        # S4 overlap control: reflex-layer volume ducking & pause/resume.
        self._duck_gain = 1.0
        self._paused_event = asyncio.Event()
        self._paused_event.set()

    def set_ducked(self, ducked: bool, *, gain: float = DEFAULT_DUCK_GAIN) -> None:
        """Lower playback gain (~30%) during overlap classification or restore to 100%."""
        self._duck_gain = max(0.0, min(1.0, gain)) if ducked else 1.0

    def set_paused(self, paused: bool) -> None:
        """Pause or resume playback between queued utterances without dropping audio."""
        if paused:
            self._paused_event.clear()
        else:
            self._paused_event.set()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame):
            self._playback_task = self.create_task(self._playback_loop())
            for _ in range(self._concurrency):
                worker = self.create_task(self._synthesis_worker())
                self._workers.append(worker)
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (UserStartedSpeakingFrame, InterruptionFrame)):
            # Barge-in / explicit interrupt: stop synthesis and playback, drop unplayed audio.
            for worker in self._workers:
                await self.cancel_task(worker)
            self._workers = []
            if self._playback_task is not None:
                await self.cancel_task(self._playback_task)
                self._playback_task = None
            self._pending.clear()
            self._next_seq = 0
            self._in_flight = 0
            self._duck_gain = 1.0
            self._paused_event.set()
            await self._queue.cancel_current("barge_in")
            if not isinstance(frame, InterruptionFrame):
                # Dropping our own unplayed audio is not enough: chunks already
                # handed downstream sit in the transport's output buffer and would
                # keep playing for seconds. InterruptionFrame is what makes the
                # output transport flush that buffer, so the user really is heard.
                await self.push_frame(InterruptionFrame())
            if not self._closed:
                self._playback_task = self.create_task(self._playback_loop())
                for _ in range(self._concurrency):
                    worker = self.create_task(self._synthesis_worker())
                    self._workers.append(worker)
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (CancelFrame, EndFrame)):
            self._closed = True
            for worker in self._workers:
                await self.cancel_task(worker)
            self._workers = []
            if self._playback_task is not None:
                await self.cancel_task(self._playback_task)
                self._playback_task = None
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)

    async def _synthesis_worker(self) -> None:
        # Each worker owns an independent TTS instance: the underlying
        # service serializes per-instance (one WS connection), so N workers
        # give us N concurrent synthesis lanes.
        tts = self._tts_factory()
        try:
            while not self._closed:
                try:
                    request = await self._queue.next()
                except QueueClosed:
                    return
                seq = self._next_seq
                self._next_seq += 1
                self._in_flight += 1
                seq_queue: asyncio.Queue[TTSAudioRawFrame | None] = asyncio.Queue()
                async with self._chunk_condition:
                    self._pending[seq] = seq_queue
                    self._chunk_condition.notify_all()
                try:
                    async for frame in tts.run_tts(request.text, str(seq)):
                        if isinstance(frame, TTSAudioRawFrame):
                            seq_queue.put_nowait(frame)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(f"[pre-synth] TTS failed for seq {seq}: {exc}")
                finally:
                    self._in_flight = max(0, self._in_flight - 1)
                    seq_queue.put_nowait(None)
        finally:
            await tts.stop(None)

    async def _playback_loop(self) -> None:
        next_to_play = 0
        try:
            while not self._closed:
                async with self._chunk_condition:
                    while next_to_play not in self._pending and not self._closed:
                        await self._chunk_condition.wait()
                    if self._closed:
                        return
                    seq_queue = self._pending.pop(next_to_play)
                next_to_play += 1
                had_audio = False
                while not self._closed:
                    await self._paused_event.wait()
                    if self._closed:
                        return
                    chunk = await seq_queue.get()
                    if chunk is None:
                        break
                    had_audio = True
                    if self._duck_gain < 0.999 and chunk.audio:
                        chunk = TTSAudioRawFrame(
                            audio=scale_pcm16_gain(chunk.audio, self._duck_gain),
                            sample_rate=chunk.sample_rate,
                            num_channels=chunk.num_channels,
                            context_id=chunk.context_id,
                        )
                    await self.push_frame(chunk)
                # Nothing else is ready or being synthesized: this was the
                # last sentence of the reply. The output transport ends the
                # bot's speaking turn on TTSStoppedFrame right after the
                # audio before it has played; without it, it only notices
                # after a 3 s silence fallback, which keeps the client
                # showing "speaking" long after the agent went quiet.
                if had_audio and next_to_play not in self._pending and self._in_flight == 0:
                    await self.push_frame(TTSStoppedFrame())
        except asyncio.CancelledError:
            return
