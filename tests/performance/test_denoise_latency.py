"""Latency and processing-time benchmarks for local 16 kHz / 10 ms denoising.

Verifies the numeric constraints from docs/spec/local-denoise-design.md:
- Algorithmic delay target <= 10 ms (hard ceiling <= 20 ms)
- Per-20 ms chunk processing duration p95 < 2.0 ms on Apple M4
- Disabled vs enabled overhead delta measured explicitly
"""

from __future__ import annotations

import array
import asyncio
import random
import time

import pytest
from pipecat.frames.frames import InputAudioRawFrame, StartFrame
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_transport import TransportParams

from app.realtime.audio_denoise import (
    DENOISE_FRAME_SAMPLES,
    DENOISE_SAMPLE_RATE,
    LocalDenoiseFilter,
)
from app.realtime.performance import percentile_ms

PROCESSING_ITERATIONS = 2000
ALGORITHMIC_DELAY_TARGET_MS = 10.0
ALGORITHMIC_DELAY_MAX_MS = 20.0
PROCESSING_P95_BUDGET_MS = 2.0
EVENT_LOOP_LAG_P95_BUDGET_MS = 20.0


class _TimedInputTransport(BaseInputTransport):
    async def start(self, frame: StartFrame) -> None:
        await super().start(frame)
        await self.set_transport_ready(frame)


@pytest.mark.asyncio
async def test_denoise_algorithmic_delay_within_budget() -> None:
    """Measure algorithmic delay via broadband burst cross-correlation at 16 kHz."""
    filt = LocalDenoiseFilter(enabled=True)
    await filt.start(DENOISE_SAMPLE_RATE)

    rng = random.Random(123)
    burst = [rng.randint(-12000, 12000) for _ in range(320)]  # 20 ms broadband burst

    full_in: list[int] = []
    full_out: list[int] = []
    for idx in range(25):  # 25 * 20 ms = 500 ms
        samples = burst if idx == 8 else [0] * 320
        raw = array.array("h", samples).tobytes()
        denoised = await filt.filter(raw)
        assert len(denoised) == 640
        full_in.extend(samples)
        full_out.extend(array.array("h", denoised))

    await filt.stop()

    start = 8 * 320
    end = start + 320
    best_lag = 0
    best_corr = -1e30
    for lag in range(0, 480):
        corr = sum(full_in[k] * full_out[k + lag] for k in range(start, end))
        if corr > best_corr:
            best_corr = corr
            best_lag = lag

    delay_ms = best_lag / (DENOISE_SAMPLE_RATE / 1000.0)
    print(f"PERF_METRIC denoise_algorithmic_delay_samples={best_lag}")
    print(f"PERF_METRIC denoise_algorithmic_delay_ms={delay_ms:.3f}")

    assert best_lag == DENOISE_FRAME_SAMPLES or delay_ms <= ALGORITHMIC_DELAY_TARGET_MS
    assert delay_ms <= ALGORITHMIC_DELAY_MAX_MS


@pytest.mark.asyncio
async def test_denoise_20ms_processing_latency_and_enabled_overhead_delta() -> None:
    """Measure 20 ms chunk processing duration (p50/p95/p99/max) and enabled-vs-disabled delta."""
    rng = random.Random(42)
    chunks = [
        array.array("h", [rng.randint(-2000, 2000) for _ in range(320)]).tobytes()
        for _ in range(64)
    ]

    disabled_filter = LocalDenoiseFilter(enabled=False)
    enabled_filter = LocalDenoiseFilter(enabled=True)
    await disabled_filter.start(DENOISE_SAMPLE_RATE)
    await enabled_filter.start(DENOISE_SAMPLE_RATE)

    # Warmup
    for i in range(50):
        await disabled_filter.filter(chunks[i % len(chunks)])
        await enabled_filter.filter(chunks[i % len(chunks)])

    off_ns: list[int] = []
    on_ns: list[int] = []
    for i in range(PROCESSING_ITERATIONS):
        chunk = chunks[i % len(chunks)]

        t0 = time.perf_counter_ns()
        out_off = await disabled_filter.filter(chunk)
        off_ns.append(time.perf_counter_ns() - t0)
        assert out_off is chunk

        t1 = time.perf_counter_ns()
        out_on = await enabled_filter.filter(chunk)
        on_ns.append(time.perf_counter_ns() - t1)
        assert len(out_on) == 640

    await disabled_filter.stop()
    await enabled_filter.stop()

    off_p50 = percentile_ms(off_ns, 50)
    off_p95 = percentile_ms(off_ns, 95)
    on_p50 = percentile_ms(on_ns, 50)
    on_p95 = percentile_ms(on_ns, 95)
    on_p99 = percentile_ms(on_ns, 99)
    on_max = max(on_ns) / 1_000_000
    delta_p50 = on_p50 - off_p50
    delta_p95 = on_p95 - off_p95

    print(f"PERF_METRIC denoise_off_20ms_p50_ms={off_p50:.4f}")
    print(f"PERF_METRIC denoise_off_20ms_p95_ms={off_p95:.4f}")
    print(f"PERF_METRIC denoise_on_20ms_p50_ms={on_p50:.4f}")
    print(f"PERF_METRIC denoise_on_20ms_p95_ms={on_p95:.4f}")
    print(f"PERF_METRIC denoise_on_20ms_p99_ms={on_p99:.4f}")
    print(f"PERF_METRIC denoise_on_20ms_max_ms={on_max:.4f}")
    print(f"PERF_METRIC denoise_overhead_delta_p50_ms={delta_p50:.4f}")
    print(f"PERF_METRIC denoise_overhead_delta_p95_ms={delta_p95:.4f}")

    assert on_p95 < PROCESSING_P95_BUDGET_MS


@pytest.mark.asyncio
async def test_denoise_transport_passthrough_and_event_loop_lag() -> None:
    """Measure BaseInputTransport frame-delivery overhead (None vs enabled) and event-loop lag."""
    rng = random.Random(99)
    raw_frames = [
        array.array("h", [rng.randint(-1500, 1500) for _ in range(320)]).tobytes()
        for _ in range(100)
    ]

    async def _run_transport(audio_in_filter: LocalDenoiseFilter | None) -> float:
        transport = _TimedInputTransport(
            TransportParams(
                audio_in_enabled=True,
                audio_in_sample_rate=DENOISE_SAMPLE_RATE,
                audio_in_channels=1,
                audio_in_passthrough=True,
                audio_in_filter=audio_in_filter,
            )
        )
        frames: list[object] = [
            InputAudioRawFrame(audio=b, sample_rate=DENOISE_SAMPLE_RATE, num_channels=1)
            for b in raw_frames
        ]
        frames.append(SleepFrame(sleep=0.05))
        t0 = time.perf_counter_ns()
        down, _ = await run_test(transport, frames_to_send=frames)
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000
        audio_out = [f for f in down if isinstance(f, InputAudioRawFrame)]
        assert len(audio_out) == len(raw_frames)
        return elapsed_ms

    off_total_ms = await _run_transport(None)
    filt = LocalDenoiseFilter(enabled=True)
    on_total_ms = await _run_transport(filt)

    # Measure Python event-loop lag over 25 real-time 20 ms ticks while denoising
    loop = asyncio.get_running_loop()
    lag_ns: list[int] = []
    rt_filt = LocalDenoiseFilter(enabled=True)
    await rt_filt.start(DENOISE_SAMPLE_RATE)
    for i in range(25):
        target = loop.time() + 0.02
        await asyncio.sleep(0.02)
        lag_s = max(0.0, loop.time() - target)
        await rt_filt.filter(raw_frames[i])
        lag_ns.append(int(lag_s * 1_000_000_000))
    await rt_filt.stop()

    lag_p95_ms = percentile_ms(lag_ns, 95)
    print(f"PERF_METRIC transport_100frames_denoise_off_ms={off_total_ms:.3f}")
    print(f"PERF_METRIC transport_100frames_denoise_on_ms={on_total_ms:.3f}")
    print(f"PERF_METRIC transport_filter_internal_p95_ms={filt.stats.p95_process_ms():.4f}")
    print(f"PERF_METRIC denoise_event_loop_lag_p95_ms={lag_p95_ms:.3f}")

    assert lag_p95_ms < EVENT_LOOP_LAG_P95_BUDGET_MS
