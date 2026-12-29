from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

from wyoming_ja_common.transcript_logger import TranscriptJsonlLogger


class TestTranscriptLogger(unittest.TestCase):
    def test_append_and_rotate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "transcripts.jsonl"
            logger = TranscriptJsonlLogger(log_path, enabled=True, max_kb=64)
            # Fill just past 64 KB to trigger 1-generation rotation
            long_text = "あ" * 1000
            for i in range(30):
                logger.record(
                    model="test-model",
                    raw=long_text,
                    cleaned=f"{long_text}{i}",
                    audio_sec=1.23,
                    trimmed_sec=0.95,
                    infer_ms=123.4,
                )

            self.assertTrue(log_path.exists())
            self.assertTrue(logger.backup_path.exists())
            first_line = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(first_line["model"], "test-model")
            self.assertTrue(first_line["changed"])
            self.assertEqual(first_line["infer_ms"], 123)

    def test_disabled_does_not_create_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "disabled.jsonl"
            logger = TranscriptJsonlLogger(log_path, enabled=False)
            logger.record(
                model="m",
                raw="a",
                cleaned="a",
                audio_sec=1.0,
                trimmed_sec=1.0,
                infer_ms=10.0,
            )
            self.assertFalse(log_path.exists())


if __name__ == "__main__":
    unittest.main()
