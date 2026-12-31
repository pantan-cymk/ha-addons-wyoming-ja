"""Tuned Wyoming Protocol STT server for Kanaria v1.0 (HA add-on & standalone Docker dual-mode).

Features:
- Dual-mode support: auto-detects HA add-on (/data/options.json or SUPERVISOR_TOKEN)
  vs standalone Docker (environment variables, HA_URL/HA_TOKEN, /dic, /logs).
- Dual backend: C++ sherpa-onnx (fast, in-memory, hotwords support) with automatic
  fallback to official Parakeet-Inc/kanaria ONNX Runtime wrapper.
- Adaptive leading/trailing silence trimming + Parapper-style padding (320 ms silence
  + 10 ms fade-in/out).
- Shared Japanese text cleansing pipeline (SudachiPy POS filler removal, reading/1-mora
  fuzzy auto-fix, Layer 1-3 rule-based cleanup, hot-reloaded replace.tsv).
- Optional HA Assist-exposed entity auto-sync via Supervisor proxy or direct HA Core WS API.
- Optional fail-open JSONL transcript logging with 1-generation size rotation.
"""

from __future__ import annotations

import sys

from wyoming_ja_common.healthcheck import resolve_healthcheck_port, run_healthcheck

if "--healthcheck" in sys.argv[1:]:
    raise SystemExit(run_healthcheck(resolve_healthcheck_port(10300), b"kanaria"))


import asyncio
import contextlib
import inspect
import logging
import os
import re
import signal
import tempfile
import time
import wave
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
from huggingface_hub import hf_hub_download
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
from wyoming.ping import Ping, Pong
from wyoming.server import AsyncEventHandler, AsyncServer

from wyoming_ja_common.audio import (
    compute_max_audio_bytes,
    pcm_to_16k_mono_float32,
    trim_and_pad_audio,
)
from wyoming_ja_common.discovery import register_supervisor_discovery
from wyoming_ja_common.ha_sync import HaEntitySyncManager
from wyoming_ja_common.runtime import (
    load_config,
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
)
from wyoming_ja_common.transcript_logger import TranscriptJsonlLogger
from wyoming_ja_common.watchers import resolve_first_existing

_LOGGER = logging.getLogger("wyoming_kanaria_stt")

ADDON_VERSION = "0.6.0"
KANARIA_REPO_DIR = Path("/app/kanaria")

DEFAULT_PORT = 10300
TARGET_RATE = 16000
TARGET_WIDTH = 2  # 16-bit signed PCM
TARGET_CHANNELS = 1
MIN_DURATION_SEC = 0.12
PAD_SILENCE_MS = 320
SPEECH_MARGIN_MS = 120
FADE_MS = 10

_RE_HOTWORD_SCORE = re.compile(r"^(.*?)(?:\s*:?\s*([+-]?\d+(?:\.\d+)?))?\s*$")

DEFAULT_OPTIONS: dict[str, Any] = {
    "backend": "sherpa",
    "encoder": "q8",
    "search": "beam",
    "threads": 2,
    "trim_silence": True,
    "hotwords_score": 2.0,
    "normalize_text": True,
    "sudachi_filler": True,
    "sudachi_reading_fix": True,
    "sudachi_fuzzy_fix": True,
    "sync_ha_entities": True,
    "ha_sync_interval_min": 30,
    "ha_sync_max_terms": 80,
    "ha_sync_hotwords_score": 1.5,
    "strip_leading_fillers": False,
    "leading_fillers": list(DEFAULT_LEADING_FILLERS),
    "replacements": [],
    "log_transcripts": False,
    "log_transcripts_max_kb": 1024,
    "debug": False,
}

ENV_SPECS: dict[str, tuple[str, str]] = {
    "backend": ("BACKEND", "str_strip"),
    "encoder": ("ENCODER", "str_strip"),
    "search": ("SEARCH", "str_strip"),
    "threads": ("THREADS", "int"),
    "trim_silence": ("TRIM_SILENCE", "bool"),
    "hotwords_score": ("HOTWORDS_SCORE", "float"),
    "normalize_text": ("NORMALIZE_TEXT", "bool"),
    "sudachi_filler": ("SUDACHI_FILLER", "bool"),
    "sudachi_reading_fix": ("SUDACHI_READING_FIX", "bool"),
    "sudachi_fuzzy_fix": ("SUDACHI_FUZZY_FIX", "bool"),
    "sync_ha_entities": ("SYNC_HA_ENTITIES", "bool"),
    "ha_sync_interval_min": ("HA_SYNC_INTERVAL_MIN", "int"),
    "ha_sync_max_terms": ("HA_SYNC_MAX_TERMS", "int"),
    "ha_sync_hotwords_score": ("HA_SYNC_HOTWORDS_SCORE", "float"),
    "strip_leading_fillers": ("STRIP_LEADING_FILLERS", "bool"),
    "leading_fillers": ("LEADING_FILLERS", "list_comma"),
    "replacements": ("REPLACEMENTS", "list_lines"),
    "log_transcripts": ("LOG_TRANSCRIPTS", "bool"),
    "log_transcripts_max_kb": ("LOG_TRANSCRIPTS_MAX_KB", "int"),
    "debug": ("DEBUG", "bool"),
}


def ensure_models(data_dir: Path, encoder: str) -> Path:
    """Download Kanaria v1.0 ONNX model files into data_dir/onnx/v1_0 if missing."""
    encoder_file = (
        "onnx/v1_0/encoder.onnx" if encoder == "fp32" else "onnx/v1_0/encoder.q8.onnx"
    )
    files = [
        encoder_file,
        "onnx/v1_0/decoder.onnx",
        "onnx/v1_0/joiner.onnx",
        "onnx/v1_0/tokens.txt",
        "onnx/v1_0/model.json",
    ]
    data_dir.mkdir(parents=True, exist_ok=True)
    for filename in files:
        target = data_dir / filename
        if not target.exists():
            _LOGGER.info("Downloading Parakeet-Inc/kanaria (%s) ...", filename)
            hf_hub_download(
                repo_id="Parakeet-Inc/kanaria",
                filename=filename,
                revision="v1.0",
                local_dir=str(data_dir),
            )
    return data_dir / "onnx" / "v1_0"


def prepare_hotwords_file(
    raw_path: Path | None,
    tokens_path: Path,
    out_path: Path,
    extra_phrases: tuple[str, ...] | list[str] = (),
    extra_score: float = 1.5,
) -> Path | None:
    """Convert manual hotwords + optional HA synced phrases into sherpa-onnx token lines."""
    has_manual = raw_path is not None and raw_path.exists()
    if not has_manual and not extra_phrases:
        return None

    vocab: set[str] = set()
    max_tok_len = 1
    for line in tokens_path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        tok = parts[0]
        if tok.startswith("<") and tok.endswith(">"):
            continue
        vocab.add(tok)
        if len(tok) > max_tok_len:
            max_tok_len = len(tok)

    def _tokenize_phrase(compact: str) -> list[str] | None:
        tokens: list[str] = []
        idx = 0
        while idx < len(compact):
            matched = None
            end_max = min(len(compact), idx + max_tok_len)
            for end in range(end_max, idx, -1):
                cand = compact[idx:end]
                if cand in vocab:
                    matched = cand
                    break
            if matched is None:
                return None
            tokens.append(matched)
            idx += len(matched)
        return tokens if tokens else None

    prepared: list[str] = []
    seen_compact: set[str] = set()
    manual_count = 0
    synced_count = 0

    if has_manual and raw_path is not None:
        for lineno, raw_line in enumerate(
            raw_path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue

            m = _RE_HOTWORD_SCORE.match(line)
            phrase = (m.group(1) if m else line).strip()
            score_str = m.group(2) if m else None

            phrase = phrase.rstrip(":").strip()
            compact = "".join(phrase.split())
            if not compact or compact in seen_compact:
                continue

            tokens = _tokenize_phrase(compact)
            if tokens is None:
                _LOGGER.warning(
                    "Skipping hotword line %d (%r): contains character not in tokens.txt",
                    lineno,
                    raw_line,
                )
                continue

            seen_compact.add(compact)
            entry = " ".join(tokens)
            if score_str:
                entry = f"{entry} :{score_str}"
            prepared.append(entry)
            manual_count += 1

    extra_score_str = f"{float(extra_score):.2f}".rstrip("0").rstrip(".")
    for raw_phrase in extra_phrases:
        compact = "".join(str(raw_phrase).split())
        if not compact or compact in seen_compact:
            continue
        tokens = _tokenize_phrase(compact)
        if tokens is None:
            _LOGGER.debug(
                "Skipping HA synced hotword (%r): contains character not in tokens.txt",
                raw_phrase,
            )
            continue
        seen_compact.add(compact)
        prepared.append(f"{' '.join(tokens)} :{extra_score_str}")
        synced_count += 1

    if not prepared:
        return None

    out_path.write_text("\n".join(prepared) + "\n", encoding="utf-8")
    _LOGGER.info(
        "Prepared %d hotwords (manual=%d from %s, ha_synced=%d) -> %s",
        len(prepared),
        manual_count,
        raw_path or "none",
        synced_count,
        out_path,
    )
    return out_path


class SherpaKanariaEngine:
    """In-memory C++ sherpa-onnx engine for Kanaria v1.0."""

    name = "sherpa"

    def __init__(
        self,
        model_dir: Path,
        encoder: str,
        search: str,
        threads: int,
        hotwords_file: Path | None,
        hotwords_score: float,
        debug: bool,
    ) -> None:
        import sherpa_onnx

        encoder_path = model_dir / (
            "encoder.onnx" if encoder == "fp32" else "encoder.q8.onnx"
        )
        decoding_method = (
            "modified_beam_search" if search == "beam" else "greedy_search"
        )

        sig = inspect.signature(sherpa_onnx.OfflineRecognizer.from_transducer)
        valid_params = set(sig.parameters.keys())

        kwargs: dict[str, Any] = {
            "tokens": str(model_dir / "tokens.txt"),
            "encoder": str(encoder_path),
            "decoder": str(model_dir / "decoder.onnx"),
            "joiner": str(model_dir / "joiner.onnx"),
            "num_threads": max(1, threads),
            "sample_rate": TARGET_RATE,
            "feature_dim": 80,
            "decoding_method": decoding_method,
            "provider": "cpu",
            "debug": debug,
        }
        if decoding_method == "modified_beam_search":
            kwargs["max_active_paths"] = 4
            if hotwords_file and "hotwords_file" in valid_params:
                kwargs["hotwords_file"] = str(hotwords_file)
                if "hotwords_score" in valid_params:
                    kwargs["hotwords_score"] = float(hotwords_score)
        elif hotwords_file:
            _LOGGER.info(
                "Hotwords file found (%s) but search=%s; set search=beam to enable hotword boosting.",
                hotwords_file,
                search,
            )

        filtered = {k: v for k, v in kwargs.items() if k in valid_params}
        _LOGGER.info(
            "Initializing sherpa-onnx OfflineRecognizer (%s, decoding=%s, threads=%d, hotwords=%s)",
            encoder_path.name,
            decoding_method,
            threads,
            bool(filtered.get("hotwords_file")),
        )
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(**filtered)

    def recognize(self, samples: np.ndarray) -> str:
        stream = self._recognizer.create_stream()
        stream.accept_waveform(TARGET_RATE, samples)
        self._recognizer.decode_stream(stream)
        return str(stream.result.text).strip()


class OfficialKanariaEngine:
    """Official Parakeet-Inc/kanaria Python ONNX Runtime wrapper."""

    name = "official"

    def __init__(
        self,
        model_dir: Path,
        encoder: str,
        search: str,
        threads: int,
    ) -> None:
        for p in (
            str(KANARIA_REPO_DIR),
            str(KANARIA_REPO_DIR / "examples" / "v1_0" / "python"),
        ):
            if p not in sys.path:
                sys.path.insert(0, p)

        try:
            from examples.v1_0.python.kanaria import Kanaria
        except ImportError:
            from kanaria import Kanaria

        sig = inspect.signature(Kanaria.__init__)
        params = set(sig.parameters.keys())
        _LOGGER.debug("Kanaria.__init__ signature: %s", sig)

        kwargs: dict[str, Any] = {}
        if "search" in params:
            kwargs["search"] = search
        if "precision" in params:
            kwargs["precision"] = encoder
        elif "encoder" in params:
            kwargs["encoder"] = encoder
        elif "encoder_type" in params:
            kwargs["encoder_type"] = encoder
        for thread_key in ("threads", "encoder_threads", "num_threads"):
            if thread_key in params:
                kwargs[thread_key] = max(1, threads)
                break

        _LOGGER.info(
            "Initializing official Kanaria from %s with kwargs=%s",
            model_dir,
            kwargs,
        )
        self._asr = Kanaria(str(model_dir), **kwargs)
        self._tmp_dir = "/dev/shm" if os.path.isdir("/dev/shm") else None

    def recognize(self, samples: np.ndarray) -> str:
        pcm16 = np.clip(samples * 32767.0, -32768.0, 32767.0).astype("<i2")
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=".wav", dir=self._tmp_dir, delete=False
            ) as tmp:
                tmp_path = tmp.name
            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(TARGET_CHANNELS)
                wf.setsampwidth(TARGET_WIDTH)
                wf.setframerate(TARGET_RATE)
                wf.writeframes(pcm16.tobytes())

            result = self._asr(tmp_path)
            if isinstance(result, str):
                return result.strip()
            if hasattr(result, "text"):
                return str(result.text).strip()
            if isinstance(result, dict) and "text" in result:
                return str(result["text"]).strip()
            return str(result).strip()
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def build_engine(
    backend: str,
    model_dir: Path,
    encoder: str,
    search: str,
    threads: int,
    hotwords_file: Path | None,
    hotwords_score: float,
    debug: bool,
):
    """Initialize requested backend, falling back from sherpa to official on error."""
    if backend == "sherpa":
        try:
            engine = SherpaKanariaEngine(
                model_dir=model_dir,
                encoder=encoder,
                search=search,
                threads=threads,
                hotwords_file=hotwords_file,
                hotwords_score=hotwords_score,
                debug=debug,
            )
            warmup = np.zeros(int(TARGET_RATE * 0.6), dtype=np.float32)
            warmup[1600:4800] = 0.002 * np.sin(
                np.linspace(0, 2 * np.pi * 40, 3200, dtype=np.float32)
            )
            t0 = time.monotonic()
            engine.recognize(warmup)
            _LOGGER.info(
                "sherpa-onnx engine ready (warmup=%.0fms)",
                (time.monotonic() - t0) * 1000.0,
            )
            return engine
        except Exception as err:
            _LOGGER.warning(
                "sherpa-onnx backend failed to initialize (%s); falling back to official backend.",
                err,
            )

    engine = OfficialKanariaEngine(
        model_dir=model_dir,
        encoder=encoder,
        search=search,
        threads=threads,
    )
    warmup = np.zeros(int(TARGET_RATE * 0.6), dtype=np.float32)
    t0 = time.monotonic()
    engine.recognize(warmup)
    _LOGGER.info(
        "official Kanaria engine ready (warmup=%.0fms)",
        (time.monotonic() - t0) * 1000.0,
    )
    return engine


def transcribe_pcm(
    engine,
    model_name: str,
    pcm_bytes: bytes,
    rate: int,
    width: int,
    channels: int,
    trim_silence: bool,
    cleaner_cfg: TextCleanerConfig,
    sudachi: SudachiPostProcessor | None,
    replace_watcher: HotReloadReplaceRules | None,
) -> tuple[str, dict[str, Any] | None]:
    """Convert, optionally trim/pad, transcribe, and cleanse Japanese output."""
    raw_samples = pcm_to_16k_mono_float32(
        pcm_bytes, rate, width, channels, target_rate=TARGET_RATE
    )
    raw_dur = raw_samples.size / TARGET_RATE
    if raw_dur < 0.05:
        _LOGGER.debug("Audio too short (%.3fs), returning empty transcript", raw_dur)
        return "", None

    samples, has_speech = trim_and_pad_audio(
        raw_samples,
        trim_silence=trim_silence,
        sample_rate=TARGET_RATE,
        pad_silence_ms=PAD_SILENCE_MS,
        speech_margin_ms=SPEECH_MARGIN_MS,
        fade_ms=FADE_MS,
        min_duration_sec=MIN_DURATION_SEC,
    )
    if not has_speech or samples.size == 0:
        _LOGGER.info("Skipped %.2fs silent audio", raw_dur)
        return "", None

    proc_dur = samples.size / TARGET_RATE
    t0 = time.monotonic()
    raw_text = engine.recognize(samples)
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    cleaned = clean_transcript(
        raw_text,
        cleaner_cfg,
        sudachi=sudachi,
        replace_watcher=replace_watcher,
    )
    if cleaned != raw_text:
        _LOGGER.info(
            "Transcribed %.2fs -> %.2fs audio in %.0fms [%s]: raw=%r -> clean=%r",
            raw_dur,
            proc_dur,
            elapsed_ms,
            engine.name,
            raw_text,
            cleaned,
        )
    else:
        _LOGGER.info(
            "Transcribed %.2fs -> %.2fs audio in %.0fms [%s]: %s",
            raw_dur,
            proc_dur,
            elapsed_ms,
            engine.name,
            cleaned,
        )
    log_payload = {
        "model": model_name,
        "raw": raw_text,
        "cleaned": cleaned,
        "audio_sec": raw_dur,
        "trimmed_sec": proc_dur,
        "infer_ms": elapsed_ms,
    }
    return cleaned, log_payload


class KanariaSttEventHandler(AsyncEventHandler):
    """Handle Wyoming ASR events for Kanaria v1.0."""

    def __init__(
        self,
        wyoming_info: Info,
        engine,
        model_name: str,
        infer_lock: asyncio.Lock,
        trim_silence: bool,
        cleaner_cfg: TextCleanerConfig,
        sudachi: SudachiPostProcessor | None,
        replace_watcher: HotReloadReplaceRules | None,
        transcript_logger: TranscriptJsonlLogger | None,
        *args,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.wyoming_info = wyoming_info
        self.engine = engine
        self.model_name = model_name
        self.infer_lock = infer_lock
        self.trim_silence = trim_silence
        self.cleaner_cfg = cleaner_cfg
        self.sudachi = sudachi
        self.replace_watcher = replace_watcher
        self.transcript_logger = transcript_logger

        self._audio = bytearray()
        self._rate = TARGET_RATE
        self._width = TARGET_WIDTH
        self._channels = TARGET_CHANNELS
        self._audio_truncated = False
        self._max_audio_bytes_override: int | None = None

    def _max_audio_bytes(self) -> int:
        if self._max_audio_bytes_override is not None:
            return self._max_audio_bytes_override
        return compute_max_audio_bytes(self._rate, self._width, self._channels)

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self.wyoming_info.event())
            return True

        if Ping.is_type(event.type):
            ping = Ping.from_event(event)
            await self.write_event(Pong(text=ping.text).event())
            return True

        if Transcribe.is_type(event.type):
            self._audio.clear()
            self._audio_truncated = False
            return True

        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            self._audio.clear()
            self._audio_truncated = False
            self._rate = start.rate
            self._width = start.width
            self._channels = start.channels
            return True

        if AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            if not self._audio:
                self._rate = chunk.rate
                self._width = chunk.width
                self._channels = chunk.channels
            max_bytes = self._max_audio_bytes()
            remaining = max_bytes - len(self._audio)
            if remaining > 0:
                if len(chunk.audio) <= remaining:
                    self._audio.extend(chunk.audio)
                else:
                    self._audio.extend(chunk.audio[:remaining])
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
            pcm_bytes = bytes(self._audio)
            rate = self._rate
            width = self._width
            channels = self._channels
            self._audio.clear()
            self._audio_truncated = False

            log_payload: dict[str, Any] | None = None
            try:
                async with self.infer_lock:
                    text, log_payload = await asyncio.to_thread(
                        transcribe_pcm,
                        self.engine,
                        self.model_name,
                        pcm_bytes,
                        rate,
                        width,
                        channels,
                        self.trim_silence,
                        self.cleaner_cfg,
                        self.sudachi,
                        self.replace_watcher,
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


async def main() -> None:
    data_dir = resolve_data_dir()
    options_path = resolve_options_path(data_dir)
    opts, mode = load_config(
        DEFAULT_OPTIONS,
        env_specs=ENV_SPECS,
        options_path=options_path,
        logger=_LOGGER,
    )
    host, port = resolve_bind_host_port(DEFAULT_PORT)
    paths = resolve_stt_paths(mode, "kanaria", data_dir)

    backend = str(opts.get("backend", "sherpa")).strip()
    if backend not in ("sherpa", "official"):
        backend = "sherpa"
    encoder = str(opts.get("encoder", "q8")).strip()
    if encoder not in ("q8", "fp32"):
        encoder = "q8"
    search = str(opts.get("search", "beam")).strip()
    if search not in ("greedy", "beam"):
        search = "beam"
    threads = max(1, min(16, int(opts.get("threads", 2))))
    trim_silence = bool(opts.get("trim_silence", True))
    hotwords_score = float(opts.get("hotwords_score", 2.0))
    sync_ha_entities = bool(opts.get("sync_ha_entities", True))
    ha_sync_interval_min = max(5, int(opts.get("ha_sync_interval_min", 30)))
    ha_sync_max_terms = max(10, int(opts.get("ha_sync_max_terms", 80)))
    ha_sync_hotwords_score = float(opts.get("ha_sync_hotwords_score", 1.5))
    log_transcripts = bool(opts.get("log_transcripts", False))
    log_transcripts_max_kb = max(64, int(opts.get("log_transcripts_max_kb", 1024)))
    debug = bool(opts.get("debug", False))

    os.environ["OMP_NUM_THREADS"] = str(threads)
    os.environ["ORT_NUM_THREADS"] = str(threads)
    os.environ["OMP_WAIT_POLICY"] = "PASSIVE"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if debug:
        _LOGGER.setLevel(logging.DEBUG)
    for noisy in ("httpcore", "httpcore2", "httpx", "httpx2", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    cleaner_cfg = build_text_cleaner_config(opts)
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
        prefer_keywords=False,
        ha_sync=ha_sync,
    )

    model_dir = ensure_models(data_dir, encoder)
    active_hotwords = resolve_first_existing(paths.hotwords_candidates)
    hotwords_file = prepare_hotwords_file(
        active_hotwords,
        model_dir / "tokens.txt",
        data_dir / "hotwords_prepared.txt",
        extra_phrases=ha_sync.get_terms(),
        extra_score=ha_sync_hotwords_score,
    )

    engine = build_engine(
        backend=backend,
        model_dir=model_dir,
        encoder=encoder,
        search=search,
        threads=threads,
        hotwords_file=hotwords_file,
        hotwords_score=hotwords_score,
        debug=debug,
    )

    attribution = Attribution(
        name="Parakeet Inc. (Kanaria v1.0)",
        url="https://huggingface.co/Parakeet-Inc/kanaria",
    )
    model_name = f"kanaria-v1.0-{engine.name}-{encoder}-{search}"
    wyoming_info = Info(
        asr=[
            AsrProgram(
                name="kanaria",
                description="Fast CPU Japanese ASR (Parakeet-Inc/kanaria v1.0)",
                attribution=attribution,
                installed=True,
                version=ADDON_VERSION,
                models=[
                    AsrModel(
                        name=model_name,
                        description=f"Kanaria v1.0 ({engine.name}, {encoder}, {search})",
                        attribution=attribution,
                        installed=True,
                        version="1.0",
                        languages=["ja", "ja_JP"],
                    )
                ],
            )
        ]
    )

    uri = f"tcp://{host}:{port}"
    infer_lock = asyncio.Lock()
    server = AsyncServer.from_uri(uri)
    discovery_task = asyncio.create_task(
        register_supervisor_discovery(port, mode=mode, logger=_LOGGER)
    )
    ha_sync_task = asyncio.create_task(
        ha_sync.run_loop(on_change=lambda _terms: sudachi.refresh())
    )

    _LOGGER.info(
        "Ready on %s (mode=%s, data_dir=%s, backend=%s, encoder=%s, search=%s, threads=%d, "
        "trim_silence=%s, hotwords=%s[%s], ha_sync=%s[cached=%d], normalize=%s, "
        "sudachi=%s[filler=%s,reading_fix=%s,fuzzy=%s,targets=%d/%d], "
        "fillers=%d+%d, replacements=%d+%d[%s], log_transcripts=%s[%s,%dKB])",
        uri,
        mode,
        data_dir,
        engine.name,
        encoder,
        search,
        threads,
        trim_silence,
        bool(hotwords_file and engine.name == "sherpa" and search == "beam"),
        active_hotwords or "none",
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
    run_task = asyncio.create_task(
        server.run(
            partial(
                KanariaSttEventHandler,
                wyoming_info,
                engine,
                model_name,
                infer_lock,
                trim_silence,
                cleaner_cfg,
                sudachi,
                replace_watcher,
                transcript_logger,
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


if __name__ == "__main__":
    asyncio.run(main())
