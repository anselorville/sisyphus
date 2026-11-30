#!/usr/bin/env python3
"""Hardware device smoke test: a scripted /ws/device terminal talks to Marcus.

Plays the role of a sisyphus-voice ESP32 terminal against the running backend,
on the real wire protocol: 16 kHz PCM16 mono in 640-byte / 20 ms binary frames
plus JSON control and event frames (sisyphus-voice/docs/spec/
device-protocol-v1.md). Each turn is one press of the talk button -- `mic
open`, the speech streamed in real time, `mic close` -- and every stage is
timed from the moment the button is released.

Like voice-smoke.py it spends a little provider quota and cannot judge how the
conversation feels. Use it to prove the device chain is alive and to catch
protocol and latency regressions without flashing a board.

    scripts/start.sh                          # bring the stack up first
    uv run python scripts/device-smoke.py     # default: one Chinese turn, JSON report
    uv run python scripts/device-smoke.py --text "今天几号?" --voice Tingting
    uv run python scripts/device-smoke.py --suite          # the regression scenarios below
    uv run python scripts/device-smoke.py --turn-mode auto # server-side VAD instead of the button

NOTE: the agent is one conversation shared by every connected client, so a real
device that is connected while this runs also receives (and speaks) the replies.

Exit status is 0 only when the requested scenario(s) passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import av
import httpx
import numpy as np
import websockets

SAMPLE_RATE = 16_000
PACKET_BYTES = 640  # the protocol's fixed frame: 20 ms of s16le mono at 16 kHz
PACKET_SECONDS = PACKET_BYTES / (SAMPLE_RATE * 2)
# Below this RMS (int16 scale) a received frame counts as silence.
AUDIO_RMS_THRESHOLD = 300.0
DEFAULT_TEXT = "你好，请用一句话介绍你自己。"
# After `interrupt` the server may still have audio in flight that it wrote
# before it saw the message, and it needs a moment to answer. Anything slower
# or longer than this is synthesis that was not cancelled.
INTERRUPT_CANCEL_ACK_MAX_MS = 500.0
INTERRUPT_TRAILING_MAX_MS = 400.0


def load_pcm(path: Path) -> np.ndarray:
    """Decode any audio file to mono int16 at 16 kHz."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks: list[np.ndarray] = []
    with av.open(str(path)) as container:
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        raise SystemExit(f"no audio decoded from {path}")
    return np.concatenate(chunks).astype(np.int16)


def synthesize(text: str, voice: str, out_dir: Path) -> np.ndarray:
    """Speak `text` with macOS `say`, as mono int16 at 16 kHz."""
    if sys.platform != "darwin" or shutil.which("say") is None:
        raise SystemExit("--text needs macOS `say`; pass --wav with a recording instead.")
    target = out_dir / "utterance.wav"
    subprocess.run(
        ["say", "-v", voice, "-o", str(target), "--file-format=WAVE", f"--data-format=LEI16@{SAMPLE_RATE}", text],
        check=True,
    )
    return load_pcm(target)


def env_device_token(repo_root: Path) -> str:
    """The optional shared device token, read the way the backend reads it."""
    explicit = os.environ.get("SISYPHUS_DEVICE_TOKEN", "").strip()
    if explicit:
        return explicit
    env_file = repo_root / ".env"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() == "SISYPHUS_DEVICE_TOKEN":
                return value.strip().strip("'\"")
    return ""


async def _until(predicate: Any, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return bool(predicate())


def _ms(later: float | None, earlier: float) -> float | None:
    return None if later is None else round((later - earlier) * 1000.0, 1)


class Device:
    """One /ws/device connection, seen from the terminal's side."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.session_id: str | None = None
        self.events: list[tuple[float, dict]] = []  # (monotonic time, JSON event)
        self.audio: list[tuple[float, int, float]] = []  # (monotonic time, bytes, rms)
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for msg in self.ws:
                if isinstance(msg, (bytes, bytearray)):
                    samples = np.frombuffer(msg, dtype="<i2").astype(np.float64)
                    rms = math.sqrt(float(np.mean(samples**2))) if samples.size else 0.0
                    self.audio.append((time.monotonic(), len(msg), rms))
                elif isinstance(msg, str):
                    self.events.append((time.monotonic(), json.loads(msg)))
        except websockets.ConnectionClosed:
            pass

    def close(self) -> None:
        self._reader.cancel()

    async def send(self, message: dict) -> None:
        await self.ws.send(json.dumps(message, ensure_ascii=False))

    def of_type(self, event_type: str) -> list[tuple[float, dict]]:
        return [(t, e) for t, e in self.events if e.get("type") == event_type]

    def first(self, event_type: str, since: float | None = None) -> float | None:
        return next((t for t, e in self.of_type(event_type) if since is None or t >= since), None)

    def loud_audio(self, since: float | None = None) -> list[float]:
        return [t for t, _size, rms in self.audio if rms >= AUDIO_RMS_THRESHOLD and (since is None or t >= since)]

    async def wait_event(self, event_type: str, timeout: float, since: float | None = None) -> dict | None:
        await _until(lambda: self.first(event_type, since) is not None, timeout)
        return next((e for t, e in self.of_type(event_type) if since is None or t >= since), None)

    async def handshake(self, turn_mode: str) -> dict:
        await self.send(
            {
                "type": "hello",
                "device_id": "device-smoke",
                "board": "esp32-s3-n16r8-kit",
                "turn_mode": turn_mode,
                "audio": {"format": "pcm_s16le", "sample_rate": SAMPLE_RATE, "channels": 1, "frame_ms": 20},
            }
        )
        welcome = await self.wait_event("welcome", 5.0)
        if welcome is None:
            raise SystemExit("no `welcome` after `hello` -- is this a /ws/device backend?")
        self.session_id = welcome.get("session_id")
        await self.send({"type": "ping"})
        if await self.wait_event("pong", 5.0) is None:
            raise SystemExit("no `pong` after `ping`")
        return welcome

    async def press_and_say(self, pcm: np.ndarray) -> None:
        """Hold the talk button and stream speech at the I2S pace: one frame per 20 ms."""
        await self.send({"type": "mic", "open": True})
        raw = pcm.tobytes()
        for offset in range(0, len(raw), PACKET_BYTES):
            await self.ws.send(raw[offset : offset + PACKET_BYTES].ljust(PACKET_BYTES, b"\0"))
            await asyncio.sleep(PACKET_SECONDS * 0.97)


async def run_turn(
    args: argparse.Namespace, pcm: np.ndarray, *, discard: bool = False, interrupt: bool = False
) -> dict:
    query = f"?token={args.token}" if args.token else ""
    url = f"{args.server.replace('http', 'ws', 1)}/ws/device{query}"
    async with websockets.connect(url, open_timeout=10) as ws:
        device = Device(ws)
        welcome = await device.handshake(args.turn_mode)
        await asyncio.sleep(args.settle)  # let the pipeline come up

        await device.press_and_say(pcm)
        await asyncio.sleep(args.linger)  # the finger stays on the button a moment longer
        released_at = time.monotonic()
        release: dict = {"type": "mic", "open": False}
        if discard:
            release["discard"] = True
        await device.send(release)

        interrupt_sent_at: float | None = None
        if discard:
            await asyncio.sleep(2.0)  # given this long to prove that nothing happens
        elif interrupt:
            if await _until(lambda: bool(device.loud_audio()), 20.0):
                await asyncio.sleep(0.6)  # let the reply get going, as an impatient user would
                interrupt_sent_at = time.monotonic()
                await device.send({"type": "interrupt"})
                await device.wait_event("voice.speech.cancel", 3.0, since=interrupt_sent_at)
                await asyncio.sleep(1.5)  # collect whatever is still in flight
        else:
            await _until(lambda: bool(device.of_type("task.completed") or device.of_type("task.failed")), args.timeout)
            # Synthesis lags the text, so the spoken answer keeps arriving after
            # the task is done: wait until reply audio was heard, then went quiet.
            heard = {"any": False}

            def _reply_finished() -> bool:
                loud = device.loud_audio(since=released_at)
                heard["any"] = heard["any"] or bool(loud)
                return bool(loud) and (time.monotonic() - loud[-1]) >= args.tail

            await _until(_reply_finished, args.audio_timeout)
        device.close()
        return _report(device, welcome, pcm, released_at, interrupt_sent_at, discard)


def _report(
    device: Device,
    welcome: dict,
    pcm: np.ndarray,
    released_at: float,
    interrupt_sent_at: float | None,
    discard: bool,
) -> dict:
    loud = device.loud_audio()
    trailing_ms: float | None = None
    cancel_ack_ms: float | None = None
    if interrupt_sent_at is not None:
        after = [t for t in loud if t >= interrupt_sent_at]
        trailing_ms = round((after[-1] - interrupt_sent_at) * 1000.0, 1) if after else 0.0
        cancel_ack_ms = _ms(device.first("voice.speech.cancel", since=interrupt_sent_at), interrupt_sent_at)

    transcripts = [e.get("text", "") for _t, e in device.of_type("user.transcript")]
    task_events = [e.get("type") for _t, e in device.events if str(e.get("type", "")).startswith("task.")]
    if discard:
        ok = not transcripts and not task_events and not device.audio
    elif interrupt_sent_at is not None:
        ok = bool(loud) and cancel_ack_ms is not None
    else:
        ok = bool(transcripts) and bool(loud)
    return {
        "session_id": welcome.get("session_id"),
        "turn_mode": welcome.get("turn_mode"),
        "speech_ms": round(len(pcm) / (SAMPLE_RATE * 2) * 1000),
        "user_transcripts": transcripts,
        "agent_transcript_lines": [e.get("text", "") for _t, e in device.of_type("agent.transcript")],
        "task_events": task_events,
        "mic_close_to_transcript_ms": _ms(device.first("user.transcript"), released_at),
        "mic_close_to_agent_text_ms": _ms(device.first("agent.transcript"), released_at),
        "mic_close_to_first_audio_ms": _ms(loud[0] if loud else None, released_at),
        "mic_close_to_task_done_ms": _ms(device.first("task.completed"), released_at),
        "reply_audio_packets": len(device.audio),
        "reply_audio_packet_sizes": sorted({size for _t, size, _rms in device.audio}),
        "reply_audio_seconds": round(len(device.audio) * PACKET_SECONDS, 2),
        "cancel_ack_ms": cancel_ack_ms,
        "trailing_audio_after_interrupt_ms": trailing_ms,
        "ok": ok,
    }


# name, what the scripted user says, how the turn ends
SUITE: list[tuple[str, str, dict]] = [
    ("zh-turn", "你好，请用一句话介绍你自己。", {}),
    ("zh-en-mixed", "请用中文一句话解释什么是 WebSocket 和 API Latency。", {}),
    ("discard", "退下吧", {"discard": True}),
    ("interrupt", "请详细介绍一下你都能做什么，举三个具体的例子。", {"interrupt": True}),
]


def _problems(name: str, result: dict) -> list[str]:
    """Return the reasons a suite scenario failed (empty when it passed)."""
    problems: list[str] = []
    if not result["ok"]:
        if name == "discard":
            problems.append("a discarded turn still reached the agent")
        elif name == "interrupt":
            problems.append("the reply never started, or no `voice.speech.cancel` came back")
        else:
            problems.append("no transcript or no reply audio")
    if sizes := [s for s in result["reply_audio_packet_sizes"] if s != PACKET_BYTES]:
        problems.append(f"downlink frames of {sizes} bytes, expected {PACKET_BYTES}")
    if name not in ("discard", "interrupt"):
        if len(result["user_transcripts"]) != 1:
            problems.append(f"one button press became {len(result['user_transcripts'])} turns: {result['user_transcripts']}")
        first_audio = result["mic_close_to_first_audio_ms"]
        if first_audio is not None and first_audio > 6000.0:
            problems.append(f"first reply audio took {first_audio / 1000:.1f}s")
    if name == "zh-en-mixed":
        said = " ".join(result["user_transcripts"]).lower()
        for term in ("websocket", "api"):
            if term not in said:
                problems.append(f"transcript lost the English term {term!r}: {result['user_transcripts']}")
    if name == "interrupt":
        ack, trailing = result["cancel_ack_ms"], result["trailing_audio_after_interrupt_ms"]
        if ack is not None and ack > INTERRUPT_CANCEL_ACK_MAX_MS:
            problems.append(f"`voice.speech.cancel` took {ack:.0f}ms")
        if trailing is not None and trailing > INTERRUPT_TRAILING_MAX_MS:
            problems.append(f"audio kept arriving {trailing:.0f}ms after the interrupt")
    return problems


def _fmt(result: dict) -> str:
    """The per-stage timings of one turn, on one line."""
    if not result["user_transcripts"] and not result["reply_audio_packets"]:
        return "no transcript, no audio"
    stages = []
    for key, label, unit in (
        ("mic_close_to_transcript_ms", "transcript", "s"),
        ("mic_close_to_agent_text_ms", "agent_text", "s"),
        ("mic_close_to_first_audio_ms", "first_audio", "s"),
        ("mic_close_to_task_done_ms", "task_done", "s"),
        ("cancel_ack_ms", "cancel_ack", "ms"),
        ("trailing_audio_after_interrupt_ms", "trailing", "ms"),
    ):
        if (value := result.get(key)) is not None:
            stages.append(f"{label}={value / 1000:.2f}{unit}" if unit == "s" else f"{label}={value:.0f}{unit}")
    stages.append(f"reply={result['reply_audio_seconds']}s")
    return " ".join(stages)


def _server_view(server: str, session_ids: list[str]) -> list[str]:
    """The backend's own per-stage numbers for this run, from the debug hub."""
    try:
        snapshot = httpx.get(f"{server}/api/debug/snapshot", timeout=5.0).json()
    except Exception as exc:  # this cross-check is a convenience; never fail the run on it
        return [f"server view unavailable: {exc!r}"]
    turns = [t for t in snapshot.get("turns", []) if t.get("session") in session_ids]
    if not turns:
        return ["server view: no completed turns recorded for this run"]
    lines = []
    for turn in reversed(turns):
        stages = [
            f"{label}={turn[key]}ms"
            for key, label in (
                ("to_transcript_ms", "transcript"),
                ("to_agent_text_ms", "agent_text"),
                ("to_first_audio_ms", "first_audio"),
                ("to_task_done_ms", "task_done"),
            )
            if turn.get(key) is not None
        ]
        lines.append(f"{turn.get('session')}  \"{(turn.get('user') or '')[:24]}\"  " + " ".join(stages))
    return lines


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default="http://localhost:7860", help="backend base URL")
    parser.add_argument("--text", default=DEFAULT_TEXT, help="what the scripted user says (needs macOS `say`)")
    parser.add_argument("--voice", default="Tingting", help="macOS voice for --text")
    parser.add_argument("--wav", type=Path, help="use this recording instead of synthesizing --text")
    parser.add_argument(
        "--token",
        default=env_device_token(Path(__file__).resolve().parent.parent),
        help="shared device token (default: SISYPHUS_DEVICE_TOKEN from the environment or .env)",
    )
    parser.add_argument(
        "--turn-mode", choices=("manual", "auto"), default="manual", help="how the server decides the user has finished speaking"
    )
    parser.add_argument("--discard", action="store_true", help="release the button with discard: nothing may reach the agent")
    parser.add_argument("--interrupt", action="store_true", help="send an explicit `interrupt` once the reply is playing")
    parser.add_argument("--linger", type=float, default=0.25, help="seconds the finger stays on the button after the speech ends")
    parser.add_argument("--settle", type=float, default=0.5, help="seconds to wait after the handshake before speaking")
    parser.add_argument("--tail", type=float, default=2.0, help="seconds of quiet after the reply audio that end a turn")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for the agent to finish a turn")
    parser.add_argument("--audio-timeout", type=float, default=40.0, help="max seconds to wait for the spoken reply to finish")
    parser.add_argument("--suite", action="store_true", help="run the regression scenarios and report pass/fail")
    args = parser.parse_args()

    try:
        status = httpx.get(f"{args.server}/api/status", timeout=10.0).json()
    except Exception as exc:
        print(f"backend not reachable at {args.server}: {exc}\nStart it with scripts/start.sh", file=sys.stderr)
        return 2
    print(f"backend: stt={status.get('stt_provider')} tts={status.get('tts_provider')} turn_mode={args.turn_mode} (requested)")

    session_ids: list[str] = []

    async def _scenario(text: str, wav: Path | None, **flags: bool) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            pcm = load_pcm(wav) if wav else synthesize(text, args.voice, Path(tmp))
        result = await run_turn(args, pcm, **flags)
        if result["session_id"]:
            session_ids.append(result["session_id"])
        return result

    if not args.suite:
        result = await _scenario(args.text, args.wav, discard=args.discard, interrupt=args.interrupt)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        for line in _server_view(args.server, session_ids):
            print(line)
        return 0 if result["ok"] else 1

    failures = 0
    for name, text, flags in SUITE:
        result = await _scenario(text, None, **flags)
        problems = _problems(name, result)
        failures += bool(problems)
        print(f"{'PASS' if not problems else 'FAIL'}  {name:<13} turns={len(result['user_transcripts'])} {_fmt(result)}")
        if result["user_transcripts"]:
            print(f"      heard: {result['user_transcripts'][0]}")
        for problem in problems:
            print(f"      - {problem}")
    print(f"\n{len(SUITE) - failures}/{len(SUITE)} scenarios passed")
    for line in _server_view(args.server, session_ids):
        print(line)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
