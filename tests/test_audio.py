from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
REQUIRE_FULL = os.environ.get("REQUIRE_FULL_TESTS", "").strip().lower() in ("1", "true", "yes")


class TestAudio(unittest.TestCase):
    def _require_numpy(self) -> None:
        if not HAS_NUMPY:
            if REQUIRE_FULL:
                self.fail("REQUIRE_FULL_TESTS=1 but numpy is not installed")
            self.skipTest("numpy not installed in this environment")

    def test_compute_max_audio_bytes(self) -> None:
        self._require_numpy()
        from wyoming_ja_common.audio import HARD_MAX_AUDIO_BYTES, compute_max_audio_bytes

        # 16 kHz, 16-bit, mono, 60s -> 1,920,000 bytes
        self.assertEqual(compute_max_audio_bytes(16000, 2, 1), 16000 * 2 * 1 * 60)
        # Clamps absurdly huge values to hard ceiling
        self.assertEqual(compute_max_audio_bytes(192000, 4, 8, max_seconds=600), HARD_MAX_AUDIO_BYTES)
        # Handles zero/invalid inputs safely
        self.assertGreater(compute_max_audio_bytes(0, 0, 0), 0)

    def test_pcm_convert_and_trim_padding(self) -> None:
        self._require_numpy()
        import numpy as np

        from wyoming_ja_common.audio import (
            float32_to_wav_bytes,
            pcm_to_16k_mono_float32,
            trim_and_pad_audio,
        )

        # Empty input
        self.assertEqual(pcm_to_16k_mono_float32(b"", 16000, 2, 1).size, 0)

        # Silent clip is skipped
        silent = np.zeros(16000, dtype="<i2").tobytes()
        raw = pcm_to_16k_mono_float32(silent, 16000, 2, 1)
        out, has_speech = trim_and_pad_audio(raw, trim_silence=True)
        self.assertFalse(has_speech)
        self.assertEqual(out.size, 0)

        # Tone burst gets different padding between Kanaria (320ms) and Haas (100ms)
        t = np.linspace(0, 0.5, 8000, endpoint=False)
        tone = (0.2 * np.sin(2 * np.pi * 440 * t) * 32767.0).astype("<i2").tobytes()
        samples = pcm_to_16k_mono_float32(tone, 16000, 2, 1)
        kanaria_out, ok_k = trim_and_pad_audio(samples, trim_silence=True, pad_silence_ms=320)
        haas_out, ok_h = trim_and_pad_audio(samples, trim_silence=True, pad_silence_ms=100)
        self.assertTrue(ok_k and ok_h)
        self.assertGreater(kanaria_out.size, haas_out.size)
        self.assertTrue(float32_to_wav_bytes(haas_out).startswith(b"RIFF"))

    def test_pcm_resampling_channels_and_widths(self) -> None:
        self._require_numpy()
        import numpy as np

        from wyoming_ja_common.audio import pcm_to_16k_mono_float32, trim_and_pad_audio

        # 48 kHz stereo 16-bit -> 16 kHz mono (~1/3 sample count)
        n_48k = 24000  # 0.5s at 48 kHz
        t = np.linspace(0, 0.5, n_48k, endpoint=False)
        left = (0.3 * np.sin(2 * np.pi * 440 * t) * 32767.0).astype("<i2")
        right = left.copy()
        stereo = np.stack([left, right], axis=1).reshape(-1).tobytes()
        mono_16k = pcm_to_16k_mono_float32(stereo, 48000, 2, 2, target_rate=16000)
        self.assertEqual(mono_16k.size, 8000)
        self.assertLessEqual(float(np.max(np.abs(mono_16k))), 1.0)

        # 1-byte unsigned PCM and 4-byte int32 PCM
        u8 = np.array([0, 128, 255], dtype=np.uint8).tobytes()
        arr_u8 = pcm_to_16k_mono_float32(u8, 16000, 1, 1)
        self.assertAlmostEqual(float(arr_u8[1]), 0.0, places=3)

        i32 = np.array([0, 1073741824], dtype="<i4").tobytes()
        arr_i32 = pcm_to_16k_mono_float32(i32, 16000, 4, 1)
        self.assertAlmostEqual(float(arr_i32[1]), 0.5, places=3)

        with self.assertRaises(ValueError):
            pcm_to_16k_mono_float32(b"\x00\x00\x00", 16000, 3, 1)

        # trim_silence=False preserves full duration + padding and enforces min_duration_sec
        short_tone = (0.2 * np.ones(400, dtype=np.float32))
        padded, ok = trim_and_pad_audio(
            short_tone, trim_silence=False, pad_silence_ms=10, min_duration_sec=0.12
        )
        self.assertTrue(ok)
        self.assertGreaterEqual(padded.size, int(16000 * 0.12))


if __name__ == "__main__":
    unittest.main()
