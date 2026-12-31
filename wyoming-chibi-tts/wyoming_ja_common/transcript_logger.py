"""Fail-open rotating JSONL loggers for STT transcripts and TTS utterances."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)


class RotatingJsonlLogger:
    """Fail-open JSONL logger with 1-generation size-based rotation."""

    def __init__(
        self,
        path: Path,
        enabled: bool,
        max_kb: int = 1024,
        *,
        label: str = "log",
        service_kind: str = "service",
    ) -> None:
        self.path = path
        self.enabled = bool(enabled)
        self.max_bytes = max(64, int(max_kb)) * 1024
        self.backup_path = path.with_name(f"{path.name}.1")
        self._label = label
        self._service_kind = service_kind
        self._lock = threading.Lock()
        self._warned_error = False

    def append(self, entry: dict[str, Any]) -> None:
        if not self.enabled:
            return

        line_bytes = (
            json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")

        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    cur_size = self.path.stat().st_size
                except FileNotFoundError:
                    cur_size = 0
                if cur_size > 0 and cur_size + len(line_bytes) > self.max_bytes:
                    os.replace(self.path, self.backup_path)
                    _LOGGER.info(
                        "Rotated %s %s -> %s (limit=%d KB)",
                        self._label,
                        self.path,
                        self.backup_path,
                        self.max_bytes // 1024,
                    )
                with self.path.open("ab") as fh:
                    fh.write(line_bytes)
                self._warned_error = False
        except OSError as err:
            if not self._warned_error:
                _LOGGER.warning(
                    "Failed to append %s %s (continuing without stopping %s): %s",
                    self._label,
                    self.path,
                    self._service_kind,
                    err,
                )
                self._warned_error = True


class TranscriptJsonlLogger(RotatingJsonlLogger):
    """Fail-open JSONL transcript logger for STT services."""

    def __init__(self, path: Path, enabled: bool, max_kb: int = 1024) -> None:
        super().__init__(
            path,
            enabled,
            max_kb=max_kb,
            label="transcript log",
            service_kind="STT",
        )

    def record(
        self,
        *,
        model: str,
        raw: str,
        cleaned: str,
        audio_sec: float,
        trimmed_sec: float,
        infer_ms: float,
    ) -> None:
        if not self.enabled:
            return

        self.append(
            {
                "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                "model": model,
                "raw": raw,
                "cleaned": cleaned,
                "changed": cleaned != raw,
                "audio_sec": round(float(audio_sec), 2),
                "trimmed_sec": round(float(trimmed_sec), 2),
                "infer_ms": int(round(float(infer_ms))),
            }
        )


class TtsUtteranceJsonlLogger(RotatingJsonlLogger):
    """Fail-open JSONL utterance logger for TTS services."""

    def __init__(self, path: Path, enabled: bool, max_kb: int = 1024) -> None:
        super().__init__(
            path,
            enabled,
            max_kb=max_kb,
            label="utterance log",
            service_kind="TTS",
        )

    def record(
        self,
        *,
        voice: str,
        speed: float,
        pitch_range: float,
        pitch_shift: float,
        raw: str,
        cleaned: str,
        sentences: int,
        audio_sec: float,
        ttfa_ms: float,
        total_ms: float,
        status: str = "ok",
        readings: list[str] | None = None,
    ) -> None:
        if not self.enabled:
            return

        entry: dict[str, Any] = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "voice": voice,
            "speed": round(float(speed), 3),
            "pitch_range": round(float(pitch_range), 3),
            "pitch_shift": round(float(pitch_shift), 3),
            "raw": raw,
            "cleaned": cleaned,
            "changed": cleaned != raw,
            "sentences": int(sentences),
            "audio_sec": round(float(audio_sec), 2),
            "ttfa_ms": int(round(float(ttfa_ms))),
            "total_ms": int(round(float(total_ms))),
            "status": status,
        }
        if readings is not None:
            entry["readings"] = list(readings)
        self.append(entry)
