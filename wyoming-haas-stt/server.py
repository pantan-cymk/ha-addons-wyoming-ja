"""Wyoming Protocol STT server for Haas-ja-v1.5 via speech.cpp (HA add-on & Docker dual-mode).

Features:
- Dual-mode support: auto-detects HA add-on (/data/options.json or SUPERVISOR_TOKEN)
  vs standalone Docker (environment variables, HA_URL/HA_TOKEN, /dic, /logs).
- Runs speech.cpp (`speech serve`) as a managed local subprocess (CPU / ggml).
- Supports quantization selection (q4_k, q5_k, q6_k, q8_0, f16) from sakasegawa/Haas-ja-v1.5-GGUF.
- Supports Haas-ja-v1.5 output styles: `intended` and `verbatim`.
- Supports Focus Mode (speaker conditioning) via speaker.wav or speaker.gguf.
- Shared Japanese text cleansing pipeline (SudachiPy POS filler removal, reading/1-mora
  fuzzy auto-fix, Layer 1-3 rule-based cleanup, hot-reloaded keywords.txt / replace.tsv).
- Optional HA Assist-exposed entity auto-sync via Supervisor proxy or direct HA Core WS API.
- Optional fail-open JSONL transcript logging with 1-generation size rotation.
"""

from __future__ import annotations

import sys

from wyoming_ja_common.healthcheck import resolve_healthcheck_port, run_healthcheck

if "--healthcheck" in sys.argv[1:]:
    raise SystemExit(run_healthcheck(resolve_healthcheck_port(10300), b"haas"))


import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from functools import partial
from pathlib import Path
from typing import Any

from huggingface_hub import hf_hub_download
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
from wyoming.ping import Ping, Pong
from wyoming.server import AsyncEventHandler, AsyncServer

from wyoming_ja_common.audio import (
    compute_max_audio_bytes,
    float32_to_wav_bytes,
    pcm_to_16k_mono_float32,
    trim_and_pad_audio,
)
from wyoming_ja_common.discovery import register_supervisor_discovery
from wyoming_ja_common.ha_sync import HaEntitySyncManager
from wyoming_ja_common.runtime import (
    load_config,
    parse_int,
    resolve_bind_host_port,
    resolve_data_dir,
    resolve_options_path,
    resolve_stt_paths,
)
from wyoming_ja_common.text_cleaner import (
    DEFAULT_LEADING_FILLERS,
    HotReloadReplaceRules,
    SudachiPostProcessor,
    TextCleanerConfig,
    build_text_cleaner_config,
    clean_transcript,
    load_active_keywords,
)
from wyoming_ja_common.transcript_logger import TranscriptJsonlLogger
from wyoming_ja_common.watchers import HotReloadFileList

_LOGGER = logging.getLogger("wyoming_haas_stt")

ADDON_VERSION = "0.3.0"
DEFAULT_WYOMING_PORT = 10300
DEFAULT_SPEECH_HOST = "127.0.0.1"
DEFAULT_SPEECH_PORT = 18080
SAMPLE_RATE = 16000
MIN_DURATION_SEC = 0.12
PAD_SILENCE_MS = 100
SPEECH_MARGIN_MS = 120
FADE_MS = 10

HF_REPO_ID = "sakasegawa/Haas-ja-v1.5-GGUF"
QUANT_FILES: dict[str, str] = {
    "q4_k": "Haas-629M-ja-v1.5-Q4_K.gguf",
    "q5_k": "Haas-629M-ja-v1.5-Q5_K.gguf",
    "q6_k": "Haas-629M-ja-v1.5-Q6_K.gguf",
    "q8_0": "Haas-629M-ja-v1.5-Q8_0.gguf",
    "f16": "Haas-629M-ja-v1.5-F16.gguf",
}

DEFAULT_OPTIONS: dict[str, Any] = {
    "quantization": "q4_k",
    "transcript_mode": "intended",
    "threads": 2,
    "trim_silence": True,
    "focus_mode": False,
    "keywords": [],
    "normalize_text": True,
    "sudachi_filler": True,
    "sudachi_reading_fix": True,
    "sudachi_fuzzy_fix": True,
    "sync_ha_entities": True,
    "ha_sync_interval_min": 30,
    "ha_sync_max_terms": 60,
    "strip_leading_fillers": False,
    "leading_fillers": list(DEFAULT_LEADING_FILLERS),
    "replacements": [],
    "log_transcripts": False,
    "log_transcripts_max_kb": 1024,
    "debug": False,
}

ENV_SPECS: dict[str, tuple[str, str]] = {
    "quantization": ("QUANTIZATION", "str_strip"),
    "transcript_mode": ("TRANSCRIPT_MODE", "str_strip"),
    "threads": ("THREADS", "int"),
    "trim_silence": ("TRIM_SILENCE", "bool"),
    "focus_mode": ("FOCUS_MODE", "bool"),
    "keywords": ("KEYWORDS", "list_lines"),
    "normalize_text": ("NORMALIZE_TEXT", "bool"),
    "sudachi_filler": ("SUDACHI_FILLER", "bool"),
    "sudachi_reading_fix": ("SUDACHI_READING_FIX", "bool"),
    "sudachi_fuzzy_fix": ("SUDACHI_FUZZY_FIX", "bool"),
    "sync_ha_entities": ("SYNC_HA_ENTITIES", "bool"),
    "ha_sync_interval_min": ("HA_SYNC_INTERVAL_MIN", "int"),
    "ha_sync_max_terms": ("HA_SYNC_MAX_TERMS", "int"),
    "strip_leading_fillers": ("STRIP_LEADING_FILLERS", "bool"),
    "leading_fillers": ("LEADING_FILLERS", "list_comma"),
    "replacements": ("REPLACEMENTS", "list_lines"),
    "log_transcripts": ("LOG_TRANSCRIPTS", "bool"),
    "log_transcripts_max_kb": ("LOG_TRANSCRIPTS_MAX_KB", "int"),
    "debug": ("DEBUG", "bool"),
}


# ------------------------------------------------------------------------------
# Model download & focus-mode voiceprint preparation
# ------------------------------------------------------------------------------
def ensure_model(data_dir: Path, quantization: str) -> Path:
    quant = quantization.lower().strip()
    if quant not in QUANT_FILES:
        _LOGGER.warning("Unknown quantization %r, falling back to q4_k", quantization)
        quant = "q4_k"

    filename = QUANT_FILES[quant]
    models_dir = data_dir / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    target = models_dir / filename

    if target.exists() and target.stat().st_size > 1_000_000:
        _LOGGER.info(
            "Using cached model: %s (%.1f MB)",
            target,
            target.stat().st_size / (1024 * 1024),
        )
        return target

    _LOGGER.info("Downloading %s from %s ...", filename, HF_REPO_ID)
    t0 = time.monotonic()
    downloaded = hf_hub_download(
        repo_id=HF_REPO_ID,
        filename=filename,
        local_dir=str(models_dir),
    )
    model_path = Path(downloaded)
    _LOGGER.info(
        "Downloaded %s (%.1f MB) in %.1fs",
        model_path.name,
        model_path.stat().st_size / (1024 * 1024),
        time.monotonic() - t0,
    )
    return model_path


def prepare_focus_voice(
    model_path: Path,
    data_dir: Path,
    speaker_gguf_file: Path,
    speaker_wav_file: Path,
) -> Path | None:
    """Resolve or generate a speech.cpp voiceprint file for Focus Mode."""
    if speaker_gguf_file.exists() and speaker_gguf_file.stat().st_size > 0:
        _LOGGER.info("Focus Mode: using prebuilt voiceprint %s", speaker_gguf_file)
        return speaker_gguf_file

    if not speaker_wav_file.exists():
        _LOGGER.warning(
            "focus_mode is enabled, but neither %s nor %s exists. "
            "Place a 3-30s single-speaker WAV at %s and restart to activate Focus Mode.",
            speaker_gguf_file,
            speaker_wav_file,
            speaker_wav_file,
        )
        return None

    voices_dir = data_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    voice_out = voices_dir / "focus.gguf"
    meta_file = voices_dir / "focus.meta.json"

    st = speaker_wav_file.stat()
    cur_meta = {
        "wav_path": str(speaker_wav_file),
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "model": model_path.name,
    }
    if voice_out.exists() and meta_file.exists():
        try:
            old_meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if old_meta == cur_meta:
                _LOGGER.info("Focus Mode: reusing cached voiceprint %s", voice_out)
                return voice_out
        except Exception:
            pass

    _LOGGER.info("Focus Mode: enrolling speaker from %s ...", speaker_wav_file)
    t0 = time.monotonic()
    tmp_out = voices_dir / "focus.gguf.tmp"
    proc = subprocess.run(
        ["speech", "voice", str(model_path), str(speaker_wav_file), str(tmp_out)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not tmp_out.exists():
        _LOGGER.error(
            "Failed to generate focus voiceprint (rc=%d): %s",
            proc.returncode,
            (proc.stderr or proc.stdout).strip(),
        )
        tmp_out.unlink(missing_ok=True)
        return None

    tmp_out.replace(voice_out)
    meta_file.write_text(json.dumps(cur_meta, ensure_ascii=False), encoding="utf-8")
    _LOGGER.info(
        "Focus Mode: enrolled speaker voiceprint in %.2fs -> %s",
        time.monotonic() - t0,
        voice_out,
    )
    return voice_out


# ------------------------------------------------------------------------------
# Managed speech.cpp HTTP backend (`speech serve`)
# ------------------------------------------------------------------------------
def build_multipart_form(
    fields: list[tuple[str, str]],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "audio/wav",
) -> tuple[bytes, str]:
    boundary = f"----wyominghaas{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    b_enc = boundary.encode("ascii")

    for name, value in fields:
        chunks.append(b"--" + b_enc + b"\r\n")
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(value.encode("utf-8") + b"\r\n")

    chunks.append(b"--" + b_enc + b"\r\n")
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode(
            "utf-8"
        )
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    chunks.append(file_bytes + b"\r\n")
    chunks.append(b"--" + b_enc + b"--\r\n")
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class SpeechCppBackend:
    """Manages a local `speech serve` subprocess and sends transcription requests."""

    def __init__(
        self,
        model_path: Path,
        quantization: str,
        transcript_mode: str,
        threads: int,
        focus_voice_path: Path | None = None,
        host: str = DEFAULT_SPEECH_HOST,
        port: int = DEFAULT_SPEECH_PORT,
    ) -> None:
        self.model_path = model_path
        self.quantization = quantization
        self.transcript_mode = transcript_mode
        self.threads = threads
        self.focus_voice_path = focus_voice_path
        self.host = host
        self.port = port
        self.base_url = f"http://{host}:{port}"
        self.model_id = "Haas-ja-v1.5"
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._log_thread: threading.Thread | None = None

    def _build_cmd(self) -> list[str]:
        cmd = [
            "speech",
            "serve",
            str(self.model_path),
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--device",
            "cpu",
            "--threads",
            str(self.threads),
            "--transcript-mode",
            self.transcript_mode,
        ]
        if self.focus_voice_path is not None:
            cmd.extend(["--add-voice", f"focus={self.focus_voice_path}", "--voice", "focus"])
        return cmd

    def _stream_logs(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.rstrip()
            if text:
                _LOGGER.info("[speech.cpp] %s", text)

    def start(self, startup_timeout: float = 180.0) -> None:
        env = os.environ.copy()
        env["SPEECH_NO_UPDATE_CHECK"] = "1"
        cmd = self._build_cmd()
        _LOGGER.info("Starting speech.cpp server: %s", " ".join(cmd))

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        self._log_thread = threading.Thread(
            target=self._stream_logs, args=(self._proc,), daemon=True
        )
        self._log_thread.start()

        deadline = time.monotonic() + startup_timeout
        models_url = f"{self.base_url}/v1/models"
        last_err: Exception | None = None

        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f"speech.cpp server exited unexpectedly during startup (rc={self._proc.returncode})"
                )
            try:
                with urllib.request.urlopen(models_url, timeout=2.0) as resp:
                    if resp.status == 200:
                        payload = json.loads(resp.read().decode("utf-8"))
                        data = payload.get("data") if isinstance(payload, dict) else None
                        if isinstance(data, list) and data and isinstance(data[0], dict):
                            detected_id = data[0].get("id")
                            if isinstance(detected_id, str) and detected_id.strip():
                                self.model_id = detected_id.strip()
                        _LOGGER.info(
                            "speech.cpp server ready (model_id=%s, mode=%s, quant=%s, focus=%s)",
                            self.model_id,
                            self.transcript_mode,
                            self.quantization,
                            bool(self.focus_voice_path),
                        )
                        return
            except Exception as exc:
                last_err = exc
            time.sleep(0.5)

        self.stop()
        raise RuntimeError(f"Timed out waiting for speech.cpp server: {last_err}")

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            _LOGGER.info("Stopping speech.cpp server (pid=%d)...", proc.pid)
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                _LOGGER.warning("speech.cpp server did not exit on SIGTERM; killing.")
                proc.kill()
                proc.wait(timeout=2.0)

    def ensure_running(self) -> None:
        if self._proc is None or self._proc.poll() is not None:
            _LOGGER.warning("speech.cpp server is not running; restarting...")
            self.start()

    def transcribe_wav(self, wav_bytes: bytes, keywords: list[str]) -> str:
        with self._lock:
            self.ensure_running()
            fields: list[tuple[str, str]] = [
                ("model", self.model_id),
                ("language", "ja"),
                ("response_format", "json"),
            ]
            for kw in keywords:
                fields.append(("keywords[]", kw))

            body, content_type = build_multipart_form(
                fields=fields,
                file_field="file",
                filename="audio.wav",
                file_bytes=wav_bytes,
                content_type="audio/wav",
            )
            req = urllib.request.Request(
                f"{self.base_url}/v1/audio/transcriptions",
                data=body,
                headers={"Content-Type": content_type},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=120.0) as resp:
                    raw = resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                raise RuntimeError(
                    f"speech.cpp HTTP {exc.code}: {err_body or exc.reason}"
                ) from exc

            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return str(data.get("text", "")).strip()
            except json.JSONDecodeError:
                pass
            return raw.strip()


class HaasSttEventHandler(AsyncEventHandler):
    def __init__(
        self,
        wyoming_info: Info,
        backend: SpeechCppBackend,
        model_name: str,
        cleaner_cfg: TextCleanerConfig,
        sudachi: SudachiPostProcessor | None,
        base_keywords: list[str],
        keywords_watcher: HotReloadFileList,
        replace_watcher: HotReloadReplaceRules,
        trim_silence: bool,
        transcript_logger: TranscriptJsonlLogger | None,
        ha_sync: HaEntitySyncManager | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.wyoming_info = wyoming_info
        self.backend = backend
        self.model_name = model_name
        self.cleaner_cfg = cleaner_cfg
        self.sudachi = sudachi
        self.base_keywords = base_keywords
        self.keywords_watcher = keywords_watcher
        self.replace_watcher = replace_watcher
        self.trim_silence = trim_silence
        self.transcript_logger = transcript_logger
        self.ha_sync = ha_sync

        self._audio_buf = bytearray()
        self._audio_rate = SAMPLE_RATE
        self._audio_width = 2
        self._audio_channels = 1
        self._audio_truncated = False
        self._max_audio_bytes_override: int | None = None

    def _max_audio_bytes(self) -> int:
        if self._max_audio_bytes_override is not None:
            return self._max_audio_bytes_override
        return compute_max_audio_bytes(
            self._audio_rate, self._audio_width, self._audio_channels
        )

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self.wyoming_info.event())
            return True

        if Ping.is_type(event.type):
            ping = Ping.from_event(event)
            await self.write_event(Pong(text=ping.text).event())
            return True

        if Transcribe.is_type(event.type):
            self._audio_buf.clear()
            self._audio_truncated = False
            return True

        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            self._audio_rate = start.rate
            self._audio_width = start.width
            self._audio_channels = start.channels
            self._audio_buf.clear()
            self._audio_truncated = False
            return True

        if AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            if not self._audio_buf:
                self._audio_rate = chunk.rate
                self._audio_width = chunk.width
                self._audio_channels = chunk.channels
            max_bytes = self._max_audio_bytes()
            remaining = max_bytes - len(self._audio_buf)
            if remaining > 0:
                if len(chunk.audio) <= remaining:
                    self._audio_buf.extend(chunk.audio)
                else:
                    self._audio_buf.extend(chunk.audio[:remaining])
                    if not self._audio_truncated:
                        _LOGGER.warning(
                            "Audio buffer reached limit (%d bytes); truncating excess audio",
                            max_bytes,
                        )
                        self._audio_truncated = True
            elif not self._audio_truncated:
                _LOGGER.warning(
                    "Audio buffer reached limit (%d bytes); ignoring excess audio",
                    max_bytes,
                )
                self._audio_truncated = True
            return True

        if AudioStop.is_type(event.type):
            pcm = bytes(self._audio_buf)
            rate = self._audio_rate
            width = self._audio_width
            channels = self._audio_channels
            self._audio_buf.clear()
            self._audio_truncated = False

            log_payload: dict[str, Any] | None = None
            try:
                text, log_payload = await asyncio.to_thread(
                    self._run_transcription,
                    pcm,
                    rate,
                    width,
                    channels,
                )
            except Exception:
                _LOGGER.exception("Transcription failed")
                text = ""

            await self.write_event(Transcript(text=text).event())

            if (
                log_payload is not None
                and self.transcript_logger is not None
                and self.transcript_logger.enabled
            ):
                await asyncio.to_thread(self.transcript_logger.record, **log_payload)
            return True

        return True

    def _run_transcription(
        self,
        pcm_bytes: bytes,
        rate: int,
        width: int,
        channels: int,
    ) -> tuple[str, dict[str, Any] | None]:
        if not pcm_bytes:
            return "", None

        raw_audio = pcm_to_16k_mono_float32(
            pcm_bytes, rate, width, channels, target_rate=SAMPLE_RATE
        )
        raw_sec = raw_audio.size / float(SAMPLE_RATE)
        if raw_sec < 0.05:
            _LOGGER.debug("Audio too short (%.3fs), returning empty transcript", raw_sec)
            return "", None

        audio, has_speech = trim_and_pad_audio(
            raw_audio,
            trim_silence=self.trim_silence,
            sample_rate=SAMPLE_RATE,
            pad_silence_ms=PAD_SILENCE_MS,
            speech_margin_ms=SPEECH_MARGIN_MS,
            fade_ms=FADE_MS,
            min_duration_sec=MIN_DURATION_SEC,
        )
        if not has_speech or audio.size == 0:
            _LOGGER.info("Skipped %.2fs silent audio", raw_sec)
            return "", None

        proc_sec = audio.size / float(SAMPLE_RATE)
        wav_bytes = float32_to_wav_bytes(audio, SAMPLE_RATE)
        keywords = load_active_keywords(
            self.base_keywords,
            self.keywords_watcher,
            ha_sync=self.ha_sync,
            sudachi=self.sudachi,
        )

        t_infer = time.monotonic()
        try:
            raw_text = self.backend.transcribe_wav(wav_bytes, keywords)
        except Exception as exc:
            _LOGGER.error("Transcription failed: %s", exc)
            return "", None
        infer_ms = (time.monotonic() - t_infer) * 1000.0

        clean_text = clean_transcript(
            raw_text,
            self.cleaner_cfg,
            sudachi=self.sudachi,
            replace_watcher=self.replace_watcher,
        )
        rtfx = raw_sec / (infer_ms / 1000.0) if infer_ms > 0 else 0.0

        if clean_text != raw_text:
            _LOGGER.info(
                "Transcribed %.2fs -> %.2fs audio in %.0fms (RTFx=%.2f, mode=%s, quant=%s): raw=%r -> clean=%r",
                raw_sec,
                proc_sec,
                infer_ms,
                rtfx,
                self.backend.transcript_mode,
                self.backend.quantization,
                raw_text,
                clean_text,
            )
        else:
            _LOGGER.info(
                "Transcribed %.2fs -> %.2fs audio in %.0fms (RTFx=%.2f, mode=%s, quant=%s): %s",
                raw_sec,
                proc_sec,
                infer_ms,
                rtfx,
                self.backend.transcript_mode,
                self.backend.quantization,
                clean_text,
            )

        log_payload: dict[str, Any] = {
            "model": self.model_name,
            "raw": raw_text,
            "cleaned": clean_text,
            "audio_sec": raw_sec,
            "trimmed_sec": proc_sec,
            "infer_ms": infer_ms,
        }
        return clean_text, log_payload


async def main() -> None:
    data_dir = resolve_data_dir()
    options_path = resolve_options_path(data_dir)
    opts, mode = load_config(
        DEFAULT_OPTIONS,
        env_specs=ENV_SPECS,
        options_path=options_path,
        logger=_LOGGER,
    )
    host, port = resolve_bind_host_port(DEFAULT_WYOMING_PORT)
    speech_host = os.environ.get("SPEECH_HOST", "").strip() or DEFAULT_SPEECH_HOST
    speech_port = parse_int(os.environ.get("SPEECH_PORT", ""), DEFAULT_SPEECH_PORT)
    if not (1 <= speech_port <= 65535):
        speech_port = DEFAULT_SPEECH_PORT
    paths = resolve_stt_paths(mode, "haas", data_dir)

    debug = bool(opts.get("debug", False))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if debug:
        _LOGGER.setLevel(logging.DEBUG)
    for noisy in ("httpcore", "httpcore2", "httpx", "httpx2", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    quant = str(opts.get("quantization", "q4_k")).lower().strip()
    if quant not in QUANT_FILES:
        quant = "q4_k"
    transcript_mode = str(opts.get("transcript_mode", "intended")).lower().strip()
    if transcript_mode not in ("intended", "verbatim"):
        transcript_mode = "intended"
    threads = max(1, min(16, int(opts.get("threads", 2))))
    trim_silence = bool(opts.get("trim_silence", True))
    focus_mode = bool(opts.get("focus_mode", False))
    sync_ha_entities = bool(opts.get("sync_ha_entities", True))
    ha_sync_interval_min = max(5, int(opts.get("ha_sync_interval_min", 30)))
    ha_sync_max_terms = max(10, int(opts.get("ha_sync_max_terms", 60)))
    log_transcripts = bool(opts.get("log_transcripts", False))
    log_transcripts_max_kb = max(64, int(opts.get("log_transcripts_max_kb", 1024)))

    base_keywords = [
        k.strip() for k in (opts.get("keywords") or []) if isinstance(k, str) and k.strip()
    ]
    cleaner_cfg = build_text_cleaner_config(opts)
    keywords_watcher = HotReloadFileList(paths.keywords_candidates)
    initial_kw_lines = keywords_watcher.get_lines()
    replace_watcher = HotReloadReplaceRules(paths.replace_candidates)
    initial_file_rules = replace_watcher.get_rules()
    transcript_logger = TranscriptJsonlLogger(
        path=paths.transcripts_log_path,
        enabled=log_transcripts,
        max_kb=log_transcripts_max_kb,
    )

    ha_sync = HaEntitySyncManager(
        enabled=sync_ha_entities,
        max_terms=ha_sync_max_terms,
        interval_min=ha_sync_interval_min,
        cache_path=paths.ha_entities_cache_path,
        mode=mode,
    )

    sudachi = SudachiPostProcessor(
        enable_filler=cleaner_cfg.sudachi_filler,
        enable_reading_fix=cleaner_cfg.sudachi_reading_fix,
        enable_fuzzy_fix=cleaner_cfg.sudachi_fuzzy_fix,
        hotwords_candidates=paths.hotwords_candidates,
        keywords_candidates=paths.keywords_candidates,
        extra_keywords=tuple(base_keywords),
        prefer_keywords=True,
        ha_sync=ha_sync,
    )

    model_path = await asyncio.to_thread(ensure_model, data_dir, quant)
    focus_voice_path: Path | None = None
    if focus_mode:
        focus_voice_path = await asyncio.to_thread(
            prepare_focus_voice,
            model_path,
            data_dir,
            paths.speaker_gguf_path,
            paths.speaker_wav_path,
        )

    backend = SpeechCppBackend(
        model_path=model_path,
        quantization=quant,
        transcript_mode=transcript_mode,
        threads=threads,
        focus_voice_path=focus_voice_path,
        host=speech_host,
        port=speech_port,
    )
    await asyncio.to_thread(backend.start)

    model_name = f"haas-ja-v1.5-{quant}-{transcript_mode}"
    wyoming_info = Info(
        asr=[
            AsrProgram(
                name="haas",
                description="Third Intelligence Haas-ja-v1.5 (GGUF via speech.cpp)",
                attribution=Attribution(
                    name="Third Intelligence / speech.cpp",
                    url="https://huggingface.co/third-intelligence/Haas-ja-v1.5",
                ),
                installed=True,
                version=ADDON_VERSION,
                models=[
                    AsrModel(
                        name=model_name,
                        description=f"Haas-ja-v1.5 ({quant.upper()}, {transcript_mode})",
                        attribution=Attribution(
                            name="Third Intelligence",
                            url="https://huggingface.co/third-intelligence/Haas-ja-v1.5",
                        ),
                        installed=True,
                        languages=["ja", "ja_JP"],
                        version="1.5",
                    )
                ],
            )
        ]
    )

    uri = f"tcp://{host}:{port}"
    server = AsyncServer.from_uri(uri)
    _LOGGER.info(
        "Ready on %s (mode=%s, data_dir=%s, quant=%s, tmode=%s, threads=%d, trim_silence=%s, "
        "focus=%s, keywords=%d+%d[%s], ha_sync=%s[cached=%d], normalize=%s, "
        "sudachi=%s[filler=%s,reading_fix=%s,fuzzy=%s,targets=%d/%d], "
        "fillers=%d+%d, replacements=%d+%d[%s], log_transcripts=%s[%s,%dKB])",
        uri,
        mode,
        data_dir,
        quant,
        transcript_mode,
        threads,
        trim_silence,
        bool(focus_voice_path),
        len(base_keywords),
        len(initial_kw_lines),
        keywords_watcher.active_path or "none",
        sync_ha_entities,
        len(ha_sync.get_terms()),
        cleaner_cfg.normalize_text,
        sudachi.available,
        cleaner_cfg.sudachi_filler,
        cleaner_cfg.sudachi_reading_fix,
        cleaner_cfg.sudachi_fuzzy_fix,
        sudachi.reading_target_count,
        sudachi.fuzzy_target_count,
        len(cleaner_cfg.unconditional_fillers) if cleaner_cfg.strip_leading_fillers else 0,
        len(cleaner_cfg.pause_fillers) if cleaner_cfg.strip_leading_fillers else 0,
        len(cleaner_cfg.base_replacements),
        len(initial_file_rules),
        replace_watcher.active_path or "none",
        transcript_logger.enabled,
        paths.transcripts_log_path,
        log_transcripts_max_kb,
    )

    discovery_task = asyncio.create_task(
        register_supervisor_discovery(port, mode=mode, logger=_LOGGER)
    )
    ha_sync_task = asyncio.create_task(
        ha_sync.run_loop(on_change=lambda _terms: sudachi.refresh())
    )
    run_task = asyncio.create_task(
        server.run(
            partial(
                HaasSttEventHandler,
                wyoming_info,
                backend,
                model_name,
                cleaner_cfg,
                sudachi,
                base_keywords,
                keywords_watcher,
                replace_watcher,
                trim_silence,
                transcript_logger,
                ha_sync,
            )
        )
    )
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str) -> None:
        _LOGGER.info("Received %s, shutting down...", sig_name)
        if not run_task.done():
            run_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except NotImplementedError:
            pass

    try:
        await run_task
    except asyncio.CancelledError:
        pass
    finally:
        discovery_task.cancel()
        ha_sync_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await discovery_task
        with contextlib.suppress(asyncio.CancelledError):
            await ha_sync_task
        if hasattr(server, "stop"):
            with contextlib.suppress(Exception):
                await server.stop()
        await asyncio.to_thread(backend.stop)


if __name__ == "__main__":
    asyncio.run(main())
