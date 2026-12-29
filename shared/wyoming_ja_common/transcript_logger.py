"""Fail-open JSONL transcript logger with 1-generation size-based rotation."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


class TranscriptJsonlLogger:
    """Fail-open JSONL transcript logger with 1-generation size-based rotation."""

    def __init__(self, path: Path, enabled: bool, max_kb: int = 1024) -> None:
        self.path = path
        self.enabled = bool(enabled)
        self.max_bytes = max(64, int(max_kb)) * 1024
        self.backup_path = path.with_name(f"{path.name}.1")
        self._lock = threading.Lock()
        self._warned_error = False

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

        entry = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "model": model,
            "raw": raw,
            "cleaned": cleaned,
            "changed": cleaned != raw,
            "audio_sec": round(float(audio_sec), 2),
            "trimmed_sec": round(float(trimmed_sec), 2),
            "infer_ms": int(round(float(infer_ms))),
        }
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
                        "Rotated transcript log %s -> %s (limit=%d KB)",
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
                    "Failed to append transcript log %s (continuing without stopping STT): %s",
                    self.path,
                    err,
                )
                self._warned_error = True
