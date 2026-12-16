"""Local low-latency audio noise suppression filter for Pipecat input transports.

Uses SpeexDSP's preprocessor via ``pyspeex-noise`` natively at 16 kHz / 10 ms
(160 PCM16 mono samples = 320 bytes per sub-frame):

- Input stays at 16 kHz throughout; no 16 kHz <-> 48 kHz resampling is performed.
- 20 ms chunks (640 bytes, e.g. from ESP32 ``/ws/device`` or WebRTC) are split
  into two 10 ms sub-frames, denoised in order, and concatenated immediately
  without lookahead buffering.
- Never returns empty bytes for non-empty input: if an irregular chunk is not a
  multiple of 320 bytes, complete 10 ms sub-frames are processed and any trailing
  remainder is appended verbatim in original order so output length always
  equals input length.
- Any backend load failure, runtime exception, invalid return length, or
  single-frame timeout falls back to the original raw audio and logs a warning
  so the audio pipeline cannot stall.
- Each session gets its own ``LocalDenoiseFilter`` and SpeexDSP processor state.

Scope note:
    This filter only suppresses stationary background noise (fans, electrical
    hum, steady hiss). It does NOT perform speaker separation and does NOT
    remove nearby human voices.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
import time
from typing import Protocol

from loguru import logger
from pipecat.audio.filters.base_audio_filter import BaseAudioFilter
from pipecat.frames.frames import (
    FilterControlFrame,
    FilterEnableFrame,
    FilterUpdateSettingsFrame,
)

from app.config import Settings
from app.realtime.performance import NS_PER_MS, percentile_ms

DENOISE_SAMPLE_RATE = 16000
DENOISE_FRAME_MS = 10
DENOISE_FRAME_SAMPLES = DENOISE_SAMPLE_RATE // (1000 // DENOISE_FRAME_MS)  # 160
DENOISE_BYTES_PER_SAMPLE = 2  # PCM16 LE mono
DENOISE_FRAME_BYTES = DENOISE_FRAME_SAMPLES * DENOISE_BYTES_PER_SAMPLE  # 320

# Conservative SpeexDSP default (-15 dB): attenuates stationary fan/hum noise
# without clipping speech or introducing musical artifacts.
DEFAULT_NOISE_SUPPRESSION_DB = -15
# Single-frame guard timeout (ms). Typical 20 ms chunk processing on M4 is
# <0.02 ms; exceeding this threshold aborts the chunk and passes raw audio.
DEFAULT_FRAME_TIMEOUT_MS = 5.0
# Minimum interval between repeated runtime fallback warning logs (seconds).
_LOG_THROTTLE_SECS = 5.0


class DenoiseBackend(Protocol):
    """Minimal synchronous 10 ms 16 kHz mono PCM16 denoiser interface."""

    def process_10ms(self, frame_bytes: bytes) -> bytes:
        """Denoise one 10 ms (320-byte) 16 kHz PCM16 mono frame."""
        ...

    def close(self) -> None:
        """Release underlying native state."""
        ...


class SpeexDenoiseBackend:
    """Native 16 kHz / 10 ms SpeexDSP noise suppressor backed by ``pyspeex-noise``.

    Auto-gain control is explicitly disabled (``auto_gain=0``) so quiet room
    noise is never boosted into Silero VAD.
    """

    def __init__(self, *, noise_suppression_db: int = DEFAULT_NOISE_SUPPRESSION_DB) -> None:
        from pyspeex_noise import AudioProcessor

        self._processor: AudioProcessor | None = AudioProcessor(0, noise_suppression_db)

    def process_10ms(self, frame_bytes: bytes) -> bytes:
        if self._processor is None:
            raise RuntimeError("SpeexDenoiseBackend is closed")
        if len(frame_bytes) != DENOISE_FRAME_BYTES:
            raise ValueError(
                f"Expected {DENOISE_FRAME_BYTES} bytes (10 ms @ 16 kHz PCM16), got {len(frame_bytes)}"
            )
        return self._processor.process_10ms(frame_bytes)

    def close(self) -> None:
        self._processor = None


@dataclass
class DenoiseStats:
    """Bounded in-memory processing statistics for one filter instance."""

    frames_in: int = 0
    frames_denoised: int = 0
    frames_bypassed: int = 0
    error_fallbacks: int = 0
    timeout_fallbacks: int = 0
    last_process_ns: int = 0
    timing_samples_ns: deque[int] = field(default_factory=lambda: deque(maxlen=2048))

    def p50_process_ms(self) -> float | None:
        if not self.timing_samples_ns:
            return None
        return percentile_ms(list(self.timing_samples_ns), 50)

    def p95_process_ms(self) -> float | None:
        if not self.timing_samples_ns:
            return None
        return percentile_ms(list(self.timing_samples_ns), 95)


class LocalDenoiseFilter(BaseAudioFilter):
    """Pipecat ``BaseAudioFilter`` applying local 16 kHz / 10 ms noise suppression.

    Disabled by default. When disabled, ``filter()`` returns the original bytes
    object untouched with zero backend initialization.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        noise_suppression_db: int = DEFAULT_NOISE_SUPPRESSION_DB,
        frame_timeout_ms: float = DEFAULT_FRAME_TIMEOUT_MS,
        backend_factory: Callable[[], DenoiseBackend] | None = None,
        timing_window: int = 2048,
    ) -> None:
        if frame_timeout_ms <= 0:
            raise ValueError(f"frame_timeout_ms must be positive, got {frame_timeout_ms!r}")
        self._enabled = bool(enabled)
        self._noise_suppression_db = int(noise_suppression_db)
        self._frame_timeout_ns = int(frame_timeout_ms * NS_PER_MS)
        self._backend_factory = backend_factory or self._default_backend_factory
        self._backend: DenoiseBackend | None = None
        self._sample_rate = 0
        self._started = False
        self._init_failed = False
        self._last_warn_monotonic = 0.0
        self._stats = DenoiseStats(timing_samples_ns=deque(maxlen=max(1, timing_window)))

    def _default_backend_factory(self) -> DenoiseBackend:
        return SpeexDenoiseBackend(noise_suppression_db=self._noise_suppression_db)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def ready(self) -> bool:
        return (
            self._started
            and self._enabled
            and self._sample_rate == DENOISE_SAMPLE_RATE
            and self._backend is not None
        )

    @property
    def stats(self) -> DenoiseStats:
        return self._stats

    def _warn_throttled(self, message: str) -> None:
        now = time.monotonic()
        if (now - self._last_warn_monotonic) >= _LOG_THROTTLE_SECS or self._last_warn_monotonic == 0.0:
            self._last_warn_monotonic = now
            logger.warning(message)

    def _ensure_backend(self) -> None:
        if self._backend is not None or self._init_failed:
            return
        if self._sample_rate != DENOISE_SAMPLE_RATE:
            logger.warning(
                "LocalDenoiseFilter disabled for session: unsupported sample_rate={} Hz "
                "(only native {} Hz is supported; no 48 kHz resampling will be performed)",
                self._sample_rate,
                DENOISE_SAMPLE_RATE,
            )
            return
        try:
            self._backend = self._backend_factory()
        except Exception as exc:
            self._init_failed = True
            self._backend = None
            logger.warning(
                "LocalDenoiseFilter failed to initialize backend ({}: {}); falling back to raw audio",
                exc.__class__.__name__,
                exc,
            )

    async def start(self, sample_rate: int) -> None:
        self._sample_rate = int(sample_rate)
        self._started = True
        self._init_failed = False
        if self._enabled:
            self._ensure_backend()

    async def stop(self) -> None:
        self._started = False
        backend = self._backend
        self._backend = None
        if backend is not None:
            try:
                backend.close()
            except Exception as exc:
                logger.warning("LocalDenoiseFilter error closing backend: {}", exc)

    async def process_frame(self, frame: FilterControlFrame) -> None:
        if isinstance(frame, FilterEnableFrame):
            self._enabled = bool(frame.enable)
            if self._enabled and self._started:
                self._ensure_backend()
        elif isinstance(frame, FilterUpdateSettingsFrame):
            if "enabled" in frame.settings:
                self._enabled = bool(frame.settings["enabled"])
                if self._enabled and self._started:
                    self._ensure_backend()

    async def filter(self, audio: bytes) -> bytes:
        self._stats.frames_in += 1

        if not audio or not self._enabled:
            self._stats.frames_bypassed += 1
            return audio

        backend = self._backend
        if backend is None or self._sample_rate != DENOISE_SAMPLE_RATE:
            self._stats.frames_bypassed += 1
            return audio

        total_len = len(audio)
        full_end = (total_len // DENOISE_FRAME_BYTES) * DENOISE_FRAME_BYTES
        if full_end == 0:
            # Never return empty bytes to buffer; pass short trailing/partial frame verbatim.
            self._stats.frames_bypassed += 1
            return audio

        start_ns = time.perf_counter_ns()
        try:
            out_chunks: list[bytes] = []
            for offset in range(0, full_end, DENOISE_FRAME_BYTES):
                sub_in = audio[offset : offset + DENOISE_FRAME_BYTES]
                sub_out = backend.process_10ms(sub_in)
                if len(sub_out) != DENOISE_FRAME_BYTES:
                    raise ValueError(
                        f"Denoise backend returned {len(sub_out)} bytes for {DENOISE_FRAME_BYTES}-byte frame"
                    )
                elapsed_ns = time.perf_counter_ns() - start_ns
                if elapsed_ns > self._frame_timeout_ns:
                    self._stats.last_process_ns = elapsed_ns
                    self._stats.timing_samples_ns.append(elapsed_ns)
                    self._stats.timeout_fallbacks += 1
                    self._stats.frames_bypassed += 1
                    self._warn_throttled(
                        f"LocalDenoiseFilter frame processing exceeded timeout "
                        f"({elapsed_ns / NS_PER_MS:.2f} ms > {self._frame_timeout_ns / NS_PER_MS:.2f} ms); "
                        f"passing raw audio through"
                    )
                    return audio
                out_chunks.append(sub_out)

            if full_end < total_len:
                # Preserve exact input length and ordering without buffering.
                out_chunks.append(audio[full_end:])

            result = out_chunks[0] if len(out_chunks) == 1 else b"".join(out_chunks)
        except Exception as exc:
            elapsed_ns = time.perf_counter_ns() - start_ns
            self._stats.last_process_ns = elapsed_ns
            self._stats.error_fallbacks += 1
            self._stats.frames_bypassed += 1
            self._warn_throttled(
                f"LocalDenoiseFilter processing failed ({exc.__class__.__name__}: {exc}); "
                f"passing raw audio through"
            )
            return audio

        elapsed_ns = time.perf_counter_ns() - start_ns
        self._stats.last_process_ns = elapsed_ns
        self._stats.timing_samples_ns.append(elapsed_ns)
        self._stats.frames_denoised += 1
        return result


def build_local_denoise_filter(settings: Settings) -> LocalDenoiseFilter | None:
    """Create a per-session ``LocalDenoiseFilter`` when enabled in ``settings``.

    Returns ``None`` when ``settings.denoise_enabled`` is False so the transport
    hot path stays completely unchanged from the non-denoised baseline.
    """
    if not settings.denoise_enabled:
        return None
    return LocalDenoiseFilter(enabled=True)
