"""Tests for S4 media-plane PCM16 volume ducking & pause/resume in PreSynthQueueProcessor."""

from __future__ import annotations

import array
import unittest

from app.realtime.pre_synth_queue import scale_pcm16_gain


class PreSynthDuckingTests(unittest.TestCase):
    def test_scale_pcm16_gain_ducks_amplitude_cleanly(self) -> None:
        raw = array.array("h", [10000, -10000, 0, 32767, -32768]).tobytes()
        ducked = scale_pcm16_gain(raw, 0.3)
        out = array.array("h")
        out.frombytes(ducked)
        self.assertEqual(list(out), [3000, -3000, 0, 9830, -9830])

    def test_scale_pcm16_gain_passthrough_and_mute(self) -> None:
        raw = array.array("h", [1234, -5678]).tobytes()
        self.assertEqual(scale_pcm16_gain(raw, 1.0), raw)
        self.assertEqual(scale_pcm16_gain(raw, 0.0), b"\x00" * len(raw))


if __name__ == "__main__":
    unittest.main()
