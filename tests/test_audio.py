from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

HAS_NUMPY = importlib.util.find_spec("numpy") is not None


@unittest.skipUnless(HAS_NUMPY, "numpy not installed in this environment")
class TestAudio(unittest.TestCase):
    def test_pcm_convert_and_trim_padding(self) -> None:
        import numpy as np

        from wyoming_ja_common.audio import (
            float32_to_wav_bytes,
            pcm_to_16k_mono_float32,
            trim_and_pad_audio,
        )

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


if __name__ == "__main__":
    unittest.main()
