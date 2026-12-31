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

    def test_fail_open_on_unwritable_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Point path directly at an existing directory so open(..., "ab") raises IsADirectoryError (OSError)
            dir_as_file = Path(tmp) / "as_dir"
            dir_as_file.mkdir()
            logger = TranscriptJsonlLogger(dir_as_file, enabled=True)
            with self.assertLogs("wyoming_ja_common.transcript_logger", level="WARNING"):
                # Must not raise
                logger.record(
                    model="m",
                    raw="テスト",
                    cleaned="テスト",
                    audio_sec=1.0,
                    trimmed_sec=0.8,
                    infer_ms=50.0,
                )
            self.assertTrue(logger._warned_error)

    def test_tts_utterance_logger_append_readings_and_rotate(self) -> None:
        from wyoming_ja_common.transcript_logger import TtsUtteranceJsonlLogger

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "chibi-utterances.jsonl"
            logger = TtsUtteranceJsonlLogger(log_path, enabled=True, max_kb=64)
            long_text = "あ" * 1000
            for i in range(30):
                logger.record(
                    voice="mio",
                    speed=1.05,
                    pitch_range=1.1,
                    pitch_shift=0.058,
                    raw=f"最低-0.3℃ {long_text}",
                    cleaned=f"最低マイナス0.3度 {long_text}{i}",
                    sentences=2,
                    audio_sec=3.45,
                    ttfa_ms=88.4,
                    total_ms=210.7,
                    status="ok",
                    readings=["サイテー/マイナス/レーテンサンド"],
                )

            self.assertTrue(log_path.exists())
            self.assertTrue(logger.backup_path.exists())
            row = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(row["voice"], "mio")
            self.assertTrue(row["changed"])
            self.assertEqual(row["sentences"], 2)
            self.assertEqual(row["ttfa_ms"], 88)
            self.assertEqual(row["total_ms"], 211)
            self.assertEqual(row["status"], "ok")
            self.assertEqual(row["readings"], ["サイテー/マイナス/レーテンサンド"])

            disabled_path = Path(tmp) / "disabled-tts.jsonl"
            disabled = TtsUtteranceJsonlLogger(disabled_path, enabled=False)
            disabled.record(
                voice="mio",
                speed=1.0,
                pitch_range=1.0,
                pitch_shift=0.0,
                raw="a",
                cleaned="a",
                sentences=1,
                audio_sec=0.5,
                ttfa_ms=10.0,
                total_ms=12.0,
            )
            self.assertFalse(disabled_path.exists())


if __name__ == "__main__":
    unittest.main()
