"""Wyoming Protocol TTS server for chibi-tts (HA add-on & standalone Docker dual-mode).

v0.3.0:
- chibi-yomi-words 3 custom dictionary support (kanji, short acronyms, accent mark ')
  with automatic hot-reload via HotReloadCustomWords (no restart required).
- Surgical TTS text preprocessing (Markdown/URL/emoji stripping, negative temperature/number
  fix such as -0.3度 -> マイナス0.3度, HA sensor units, HH:MM clock times; toggleable).
- Sentence-level streaming synthesis with configurable inter-sentence pause (ms) for low TTFA.
- Native chibi-tts prosody controls (speed, pitch_range, pitch_shift) and dynamic voice loading.
- Fail-open rotating JSONL utterance logging (chibi-utterances.jsonl) with optional Reading.tokens.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SERVICE_DIR = str(Path(__file__).resolve().parent)
if _SERVICE_DIR not in sys.path:
    sys.path.insert(0, _SERVICE_DIR)

from wyoming_ja_common.healthcheck import resolve_healthcheck_port, run_healthcheck

if "--healthcheck" in sys.argv[1:]:
    raise SystemExit(run_healthcheck(resolve_healthcheck_port(10200), b"chibi-tts"))


import asyncio
import contextlib
import inspect
import logging
import os
import signal
import time
from functools import partial
from typing import Any

import numpy as np
import torch
from huggingface_hub import hf_hub_download
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import Attribution, Describe, Info, TtsProgram, TtsVoice
from wyoming.ping import Ping, Pong
from wyoming.server import AsyncEventHandler, AsyncServer
from wyoming.tts import Synthesize

import chibi_yomi
from chibi_tts import infer as chibi_infer
from chibi_tts import text as chibi_text
from chibi_tts.infer import load as load_tts_model
from chibi_tts.infer import speak as speak_tts
from chibi_tts.text import reader as load_yomi_reader

from tts_text import HotReloadCustomWords, preprocess_tts_text
from wyoming_ja_common.discovery import register_supervisor_discovery
from wyoming_ja_common.runtime import (
    load_config,
    resolve_bind_host_port,
    resolve_data_dir,
    resolve_options_path,
    resolve_tts_paths,
)
from wyoming_ja_common.transcript_logger import TtsUtteranceJsonlLogger

_LOGGER = logging.getLogger("wyoming_chibi_tts")

SERVICE_VERSION = "0.3.0"
DEFAULT_PORT = 10200
DEFAULT_VOICES = ["mio", "yamato"]
VOICES = list(DEFAULT_VOICES)  # Kept for backward compatibility
SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2  # 16-bit signed PCM
CHANNELS = 1
CHUNK_BYTES = 4096  # 2048 samples per chunk
PEAK_LIMIT = 0.99

_NOTHING_TO_READ_ERR = getattr(chibi_yomi, "NothingToRead", None)
_NOTHING_TO_SAY_ERR = getattr(chibi_infer, "NothingToSay", None)
_UTTERANCE_TOO_LONG_ERR = getattr(chibi_infer, "UtteranceTooLong", None)
_EMPTY_SPEECH_ERRORS: tuple[type[BaseException], ...] = tuple(
    err
    for err in (_NOTHING_TO_READ_ERR, _NOTHING_TO_SAY_ERR)
    if isinstance(err, type) and issubclass(err, BaseException)
)

DEFAULT_OPTIONS: dict[str, Any] = {
    "default_voice": "mio",
    "speed": 1.0,
    "pitch_range": 1.0,
    "pitch_shift": 0.0,
    "preprocess_text": True,
    "stream_sentences": True,
    "sentence_pause_ms": 120,
    "log_utterances": False,
    "log_utterances_max_kb": 1024,
    "log_readings": False,
    "threads": 2,
    "debug": False,
}

ENV_SPECS: dict[str, tuple[str, str]] = {
    "default_voice": ("DEFAULT_VOICE", "str_strip"),
    "speed": ("SPEED", "float"),
    "pitch_range": ("PITCH_RANGE", "float"),
    "pitch_shift": ("PITCH_SHIFT", "float"),
    "preprocess_text": ("PREPROCESS_TEXT", "bool"),
    "stream_sentences": ("STREAM_SENTENCES", "bool"),
    "sentence_pause_ms": ("SENTENCE_PAUSE_MS", "int"),
    "log_utterances": ("LOG_UTTERANCES", "bool"),
    "log_utterances_max_kb": ("LOG_UTTERANCES_MAX_KB", "int"),
    "log_readings": ("LOG_READINGS", "bool"),
    "threads": ("THREADS", "int"),
    "debug": ("DEBUG", "bool"),
}


def resolve_available_voices(model: Any) -> list[str]:
    """Dynamically resolve voice names from model.config.voices with safe fallback."""
    cfg = getattr(model, "config", None)
    voices = getattr(cfg, "voices", None)
    if voices:
        resolved = [str(v).strip() for v in voices if str(v).strip()]
        if resolved:
            return resolved
    return list(DEFAULT_VOICES)


def ensure_models(data_dir: Path) -> tuple[Path, Path, Path]:
    """Download chibi-tts and chibi-yomi checkpoints into data_dir if missing."""
    tts_dir = data_dir / "chibi-tts"
    yomi_dir = data_dir / "chibi-yomi"
    tts_dir.mkdir(parents=True, exist_ok=True)
    yomi_dir.mkdir(parents=True, exist_ok=True)

    for filename in ("model.safetensors", "config.json"):
        if not (tts_dir / filename).exists():
            _LOGGER.info("Downloading simulacra-inc/chibi-tts/%s ...", filename)
            hf_hub_download(
                repo_id="simulacra-inc/chibi-tts",
                filename=filename,
                local_dir=str(tts_dir),
            )

    for filename in ("model.safetensors", "config.json", "words.tsv"):
        if not (yomi_dir / filename).exists():
            _LOGGER.info("Downloading simulacra-inc/chibi-yomi/%s ...", filename)
            hf_hub_download(
                repo_id="simulacra-inc/chibi-yomi",
                filename=filename,
                local_dir=str(yomi_dir),
            )

    return tts_dir, yomi_dir, yomi_dir / "words.tsv"


def detect_native_speak_params() -> set[str]:
    """Inspect supported keyword parameters of chibi_tts.infer.speak."""
    try:
        return set(inspect.signature(speak_tts).parameters.keys())
    except Exception:
        return set()


def detect_native_speed_param() -> str | None:
    """Check whether chibi_tts.infer.speak accepts a native speed parameter."""
    params = detect_native_speak_params()
    for candidate in ("speed", "length_scale", "rate"):
        if candidate in params:
            return candidate
    return None


def supports_sentence_streaming(model: Any, yomi: Any) -> bool:
    """Return True if upstream chibi-tts/chibi-yomi stage APIs are available for streaming."""
    cfg = getattr(model, "config", None)
    return (
        callable(getattr(chibi_infer, "utterance", None))
        and callable(getattr(chibi_text, "sentences", None))
        and callable(getattr(chibi_text, "finished", None))
        and callable(getattr(chibi_text, "shorter", None))
        and callable(getattr(chibi_text, "model_input", None))
        and callable(getattr(yomi, "read", None))
        and isinstance(getattr(cfg, "max_tokens", None), int)
    )


def get_yomi_entry_validator():
    """Return upstream chibi_yomi.words.entry if installed, else None (fallback used)."""
    try:
        from chibi_yomi import words as yomi_words

        fn = getattr(yomi_words, "entry", None)
        if callable(fn):
            return fn
    except Exception:
        pass
    return None


def wsola_time_stretch(
    audio: np.ndarray,
    speed: float,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Pitch-preserving WSOLA time-stretching in pure NumPy.

    speed > 1.0 makes speech faster (shorter); speed < 1.0 makes speech slower (longer).
    """
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if abs(speed - 1.0) < 1e-3 or x.size < int(sample_rate * 0.06):
        return x

    # 30 ms Hann window, 15 ms synthesis hop (50% overlap -> COLA exact), +-10 ms search
    win_len = int(round(sample_rate * 0.030))
    if win_len % 2 != 0:
        win_len += 1
    hs = win_len // 2
    ha = hs * float(speed)
    delta = int(round(sample_rate * 0.010))

    if x.size <= win_len + hs:
        return x

    window = np.hanning(win_len + 1)[:-1].astype(np.float32)

    out_len = max(win_len, int(round(x.size / float(speed))))
    out = np.zeros(out_len + win_len, dtype=np.float32)
    norm = np.zeros(out_len + win_len, dtype=np.float32)

    out[:win_len] += x[:win_len] * window
    norm[:win_len] += window

    prev_src = 0
    out_pos = hs
    step = 1
    max_start = x.size - win_len

    while out_pos < out_len:
        target_src = int(round(step * ha))
        if target_src >= max_start:
            break

        ref_start = prev_src + hs
        if ref_start + win_len <= x.size:
            ref = x[ref_start : ref_start + win_len]
            s_min = max(0, target_src - delta)
            s_max = min(max_start, target_src + delta)

            if s_max > s_min:
                seg = x[s_min : s_max + win_len]
                num_cand = s_max - s_min + 1
                cand = np.lib.stride_tricks.as_strided(
                    seg,
                    shape=(num_cand, win_len),
                    strides=(seg.strides[0], seg.strides[0]),
                )
                ref_sub = ref[::2]
                cand_sub = cand[:, ::2]
                corr = cand_sub @ ref_sub
                energy = np.sqrt(np.sum(cand_sub * cand_sub, axis=1) + 1e-12)
                best_offset = int(np.argmax(corr / energy))
                best_src = s_min + best_offset
            else:
                best_src = target_src
        else:
            best_src = target_src

        frame = x[best_src : best_src + win_len]
        out[out_pos : out_pos + win_len] += frame * window
        norm[out_pos : out_pos + win_len] += window

        prev_src = best_src
        out_pos += hs
        step += 1

    valid_len = min(out_pos + hs, out.size)
    out = out[:valid_len]
    norm = norm[:valid_len]
    mask = norm > 1e-4
    out[mask] /= norm[mask]
    return np.clip(out, -1.0, 1.0).astype(np.float32)


def _wave_to_pcm_bytes(
    wave: Any,
    *,
    speed: float = 1.0,
    apply_wsola: bool = False,
    peak: float = PEAK_LIMIT,
) -> bytes:
    """Convert model waveform tensor/array to 24 kHz 16-bit mono PCM bytes with peak limiting."""
    if hasattr(wave, "detach"):
        audio = wave.detach().cpu().numpy()
    else:
        audio = np.asarray(wave)

    audio = np.squeeze(audio).astype(np.float32)
    if audio.size == 0:
        return b""

    if apply_wsola:
        audio = wsola_time_stretch(audio, speed=speed, sample_rate=SAMPLE_RATE)

    loudest = float(np.max(np.abs(audio)))
    if loudest > peak and loudest > 0.0:
        audio = audio * (peak / loudest)

    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    return pcm.tobytes()


def synthesize_sentence_piece(
    model: Any,
    yomi: Any,
    piece: str,
    voice: str,
    *,
    speed: float = 1.0,
    pitch_range: float = 1.0,
    pitch_shift: float = 0.0,
    seed_start: int = 0,
) -> tuple[bytes, list[str], int]:
    """Synthesize a single sentence (recursively splitting if too long) via chibi-tts stage APIs.

    Returns (pcm_bytes, reading_tokens_list, next_seed).
    """
    token_margin = int(getattr(chibi_infer, "TOKEN_MARGIN", 12))
    limit = int(model.config.max_tokens) - token_margin
    utterance_fn = chibi_infer.utterance
    model_input_fn = chibi_text.model_input
    shorter_fn = chibi_text.shorter

    waves: list[bytes] = []
    tokens_list: list[str] = []
    seed_cursor = int(seed_start)

    def _say(subpiece: str) -> None:
        nonlocal seed_cursor
        try:
            reading = yomi.read(subpiece)
        except _EMPTY_SPEECH_ERRORS:
            return
        if reading is None:
            return

        reading_tokens = getattr(reading, "tokens", None)
        symbols, ids, stress = model_input_fn(tuple(reading.symbols), tuple(reading.pitch))
        if len(ids) <= limit:
            try:
                with torch.inference_mode():
                    wave, _ = utterance_fn(
                        model,
                        ids,
                        stress,
                        voice,
                        speed=speed,
                        pitch_shift=pitch_shift,
                        seed=seed_cursor,
                        pitch_range=pitch_range,
                    )
            except Exception as err:
                if _UTTERANCE_TOO_LONG_ERR is not None and isinstance(err, _UTTERANCE_TOO_LONG_ERR):
                    pass
                else:
                    raise
            else:
                pcm_part = _wave_to_pcm_bytes(wave, speed=speed, apply_wsola=False, peak=PEAK_LIMIT)
                if pcm_part:
                    waves.append(pcm_part)
                    if reading_tokens:
                        tokens_list.append(str(reading_tokens))
                    seed_cursor += 1
                return

        parts = shorter_fn(subpiece)
        if not parts:
            raise ValueError(f"one word is too long to speak: {subpiece[:40]!r}")
        for part in parts:
            _say(part)

    _say(piece)
    return b"".join(waves), tokens_list, seed_cursor


def synthesize_pcm(
    model: Any,
    yomi: Any,
    text: str,
    voice: str,
    speed: float = 1.0,
    native_speed_param: str | None = None,
    *,
    pitch_range: float = 1.0,
    pitch_shift: float = 0.0,
    native_speak_params: set[str] | None = None,
) -> tuple[bytes, float]:
    """Synthesize speech with chibi-tts speak() and return (24 kHz 16-bit mono PCM bytes, elapsed_ms)."""
    cleaned = text.strip()
    if not cleaned:
        return b"", 0.0

    t0 = time.monotonic()
    supported = detect_native_speak_params() if native_speak_params is None else native_speak_params
    kwargs: dict[str, Any] = {}
    use_wsola = abs(speed - 1.0) >= 1e-3
    if use_wsola and native_speed_param is not None:
        if native_speed_param == "length_scale":
            kwargs["length_scale"] = 1.0 / speed
        else:
            kwargs[native_speed_param] = speed
        use_wsola = False

    if "pitch_range" in supported and abs(pitch_range - 1.0) >= 1e-4:
        kwargs["pitch_range"] = pitch_range
    if "pitch_shift" in supported and abs(pitch_shift) >= 1e-4:
        kwargs["pitch_shift"] = pitch_shift

    try:
        with torch.inference_mode():
            wave, _ = speak_tts(model, yomi, cleaned, voice, **kwargs)
    except _EMPTY_SPEECH_ERRORS:
        _LOGGER.debug("Nothing to read/say for input: %r", cleaned)
        return b"", (time.monotonic() - t0) * 1000.0

    pcm_bytes = _wave_to_pcm_bytes(wave, speed=speed, apply_wsola=use_wsola, peak=PEAK_LIMIT)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    return pcm_bytes, elapsed_ms


class ChibiTtsEventHandler(AsyncEventHandler):
    """Handle Wyoming events for chibi-tts."""

    def __init__(
        self,
        wyoming_info: Info,
        model: Any,
        yomi: Any,
        voices: list[str],
        default_voice: str,
        speed: float,
        native_speed_param: str | None,
        synth_lock: asyncio.Lock,
        *args,
        pitch_range: float = 1.0,
        pitch_shift: float = 0.0,
        preprocess_text: bool = True,
        stream_sentences: bool = True,
        sentence_pause_ms: int = 120,
        log_readings: bool = False,
        custom_words_watcher: HotReloadCustomWords | None = None,
        utterance_logger: TtsUtteranceJsonlLogger | None = None,
        native_speak_params: set[str] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.wyoming_info = wyoming_info
        self.model = model
        self.yomi = yomi
        self.voices = voices
        self.default_voice = default_voice
        self.speed = speed
        self.native_speed_param = native_speed_param
        self.synth_lock = synth_lock
        self.pitch_range = pitch_range
        self.pitch_shift = pitch_shift
        self.preprocess_text = preprocess_text
        self.stream_sentences = stream_sentences
        self.sentence_pause_ms = max(0, int(sentence_pause_ms))
        self.log_readings = bool(log_readings)
        self.custom_words_watcher = custom_words_watcher
        self.utterance_logger = utterance_logger
        self.native_speak_params = native_speak_params

    async def _send_pcm_chunks(self, pcm: bytes) -> None:
        for i in range(0, len(pcm), CHUNK_BYTES):
            await self.write_event(
                AudioChunk(
                    rate=SAMPLE_RATE,
                    width=SAMPLE_WIDTH,
                    channels=CHANNELS,
                    audio=pcm[i : i + CHUNK_BYTES],
                ).event()
            )

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self.wyoming_info.event())
            return True

        if Ping.is_type(event.type):
            ping = Ping.from_event(event)
            await self.write_event(Pong(text=ping.text).event())
            return True

        if not Synthesize.is_type(event.type):
            return True

        request = Synthesize.from_event(event)
        requested_voice = (
            request.voice.name
            if request.voice and request.voice.name
            else self.default_voice
        )
        voice = requested_voice if requested_voice in self.voices else self.default_voice

        raw_text = request.text or ""
        cleaned_text = preprocess_tts_text(raw_text, enabled=self.preprocess_text)

        t0 = time.monotonic()
        ttfa_ms: float | None = None
        total_pcm_bytes = 0
        spoken_sentences = 0
        reading_tokens: list[str] = []
        status = "ok"
        audio_started = False

        async with self.synth_lock:
            if self.custom_words_watcher is not None:
                self.custom_words_watcher.sync(self.yomi)

            if not cleaned_text:
                status = "empty_fallback"
            elif self.stream_sentences and supports_sentence_streaming(self.model, self.yomi):
                sentence_list = chibi_text.sentences(chibi_text.finished(cleaned_text))
                if not sentence_list:
                    status = "empty_fallback"
                else:
                    pause_bytes = (
                        bytes(int(round(SAMPLE_RATE * self.sentence_pause_ms / 1000.0)) * SAMPLE_WIDTH)
                        if self.sentence_pause_ms > 0
                        else b""
                    )
                    seed_cursor = 0
                    for sent in sentence_list:
                        try:
                            pcm_part, sent_tokens, seed_cursor = await asyncio.to_thread(
                                synthesize_sentence_piece,
                                self.model,
                                self.yomi,
                                sent,
                                voice,
                                speed=self.speed,
                                pitch_range=self.pitch_range,
                                pitch_shift=self.pitch_shift,
                                seed_start=seed_cursor,
                            )
                        except Exception:
                            _LOGGER.exception("Sentence synthesis failed for piece: %r", sent)
                            status = "error"
                            break

                        if not pcm_part:
                            continue

                        if not audio_started:
                            await self.write_event(
                                AudioStart(
                                    rate=SAMPLE_RATE,
                                    width=SAMPLE_WIDTH,
                                    channels=CHANNELS,
                                ).event()
                            )
                            audio_started = True
                            ttfa_ms = (time.monotonic() - t0) * 1000.0
                        elif pause_bytes:
                            await self._send_pcm_chunks(pause_bytes)
                            total_pcm_bytes += len(pause_bytes)

                        await self._send_pcm_chunks(pcm_part)
                        total_pcm_bytes += len(pcm_part)
                        spoken_sentences += 1
                        if sent_tokens:
                            reading_tokens.extend(sent_tokens)

                    if not audio_started and status == "ok":
                        status = "empty_fallback"
            else:
                try:
                    pcm, _ = await asyncio.to_thread(
                        synthesize_pcm,
                        self.model,
                        self.yomi,
                        cleaned_text,
                        voice,
                        self.speed,
                        self.native_speed_param,
                        pitch_range=self.pitch_range,
                        pitch_shift=self.pitch_shift,
                        native_speak_params=self.native_speak_params,
                    )
                except Exception:
                    _LOGGER.exception("Synthesis failed for text: %r", cleaned_text)
                    pcm = b""
                    status = "error"

                if pcm:
                    await self.write_event(
                        AudioStart(
                            rate=SAMPLE_RATE,
                            width=SAMPLE_WIDTH,
                            channels=CHANNELS,
                        ).event()
                    )
                    audio_started = True
                    ttfa_ms = (time.monotonic() - t0) * 1000.0
                    await self._send_pcm_chunks(pcm)
                    total_pcm_bytes = len(pcm)
                    spoken_sentences = 1
                elif status == "ok":
                    status = "empty_fallback"

        if not audio_started:
            await self.write_event(
                AudioStart(
                    rate=SAMPLE_RATE,
                    width=SAMPLE_WIDTH,
                    channels=CHANNELS,
                ).event()
            )
            silence = bytes((SAMPLE_RATE // 10) * SAMPLE_WIDTH)
            ttfa_ms = (time.monotonic() - t0) * 1000.0
            await self._send_pcm_chunks(silence)
            total_pcm_bytes = len(silence)

        await self.write_event(AudioStop().event())

        total_ms = (time.monotonic() - t0) * 1000.0
        if ttfa_ms is None:
            ttfa_ms = total_ms
        audio_sec = (total_pcm_bytes / SAMPLE_WIDTH) / SAMPLE_RATE if total_pcm_bytes else 0.0

        _LOGGER.info(
            "Synthesized (%s, speed=%.2f, sentences=%d, status=%s) %.2fs audio in %.0fms (ttfa=%.0fms): %s",
            voice,
            self.speed,
            spoken_sentences,
            status,
            audio_sec,
            total_ms,
            ttfa_ms,
            cleaned_text or raw_text,
        )
        if reading_tokens and (self.log_readings or _LOGGER.isEnabledFor(logging.DEBUG)):
            _LOGGER.info("Reading.tokens: %s", " | ".join(reading_tokens))

        if self.utterance_logger is not None:
            self.utterance_logger.record(
                voice=voice,
                speed=self.speed,
                pitch_range=self.pitch_range,
                pitch_shift=self.pitch_shift,
                raw=raw_text,
                cleaned=cleaned_text,
                sentences=spoken_sentences,
                audio_sec=audio_sec,
                ttfa_ms=ttfa_ms,
                total_ms=total_ms,
                status=status,
                readings=reading_tokens if (self.log_readings and reading_tokens) else None,
            )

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
    paths = resolve_tts_paths(mode)

    debug = bool(opts.get("debug", False))
    threads = max(1, min(16, int(opts.get("threads", 2))))
    speed = max(0.5, min(2.0, float(opts.get("speed", 1.0))))
    pitch_range = max(0.0, min(3.0, float(opts.get("pitch_range", 1.0))))
    pitch_shift = max(-0.5, min(0.5, float(opts.get("pitch_shift", 0.0))))
    preprocess_text = bool(opts.get("preprocess_text", True))
    stream_sentences = bool(opts.get("stream_sentences", True))
    sentence_pause_ms = max(0, min(1000, int(opts.get("sentence_pause_ms", 120))))
    log_utterances = bool(opts.get("log_utterances", False))
    log_utterances_max_kb = max(64, int(opts.get("log_utterances_max_kb", 1024)))
    log_readings = bool(opts.get("log_readings", False))
    requested_default_voice = str(opts.get("default_voice", "mio")).strip()

    os.environ["OMP_WAIT_POLICY"] = "PASSIVE"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if debug:
        _LOGGER.setLevel(logging.DEBUG)
    for noisy in ("httpcore", "httpcore2", "httpx", "httpx2", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    torch.set_num_threads(threads)

    tts_dir, yomi_dir, base_words_path = ensure_models(data_dir)
    _LOGGER.info("Loading chibi-tts (%s) and chibi-yomi (%s) ...", tts_dir, yomi_dir)
    model = load_tts_model(str(tts_dir))
    yomi = load_yomi_reader(str(yomi_dir), str(base_words_path))

    voices = resolve_available_voices(model)
    default_voice = requested_default_voice if requested_default_voice in voices else voices[0]

    custom_words_watcher = HotReloadCustomWords(
        paths.custom_words_path,
        getattr(yomi, "words", None),
        validator=get_yomi_entry_validator(),
        logger=_LOGGER,
    )
    custom_words_watcher.sync(yomi)

    utterance_logger = TtsUtteranceJsonlLogger(
        paths.utterances_log_path,
        enabled=log_utterances,
        max_kb=log_utterances_max_kb,
    )

    native_speak_params = detect_native_speak_params()
    native_speed_param = detect_native_speed_param()
    streaming_active = stream_sentences and supports_sentence_streaming(model, yomi)
    speed_mode = (
        "bypass"
        if abs(speed - 1.0) < 1e-3
        else (f"native:{native_speed_param}" if native_speed_param else "wsola")
    )

    _LOGGER.info(
        "Warming up model with voice '%s' (speed=%.2f [%s], pitch_range=%.2f, pitch_shift=%.3f, streaming=%s) ...",
        default_voice,
        speed,
        speed_mode,
        pitch_range,
        pitch_shift,
        streaming_active,
    )
    _, warmup_ms = synthesize_pcm(
        model,
        yomi,
        "準備が完了しました。",
        default_voice,
        speed=speed,
        native_speed_param=native_speed_param,
        pitch_range=pitch_range,
        pitch_shift=pitch_shift,
        native_speak_params=native_speak_params,
    )
    _LOGGER.info("Warmup completed in %.0fms", warmup_ms)

    attribution = Attribution(
        name="Simulacra Inc. (chibi-tts)",
        url="https://github.com/simulacra-inc/chibi-tts",
    )
    wyoming_info = Info(
        tts=[
            TtsProgram(
                name="chibi-tts",
                description="Small Japanese TTS (chibi-tts + chibi-yomi, 24 kHz)",
                attribution=attribution,
                installed=True,
                version=SERVICE_VERSION,
                voices=[
                    TtsVoice(
                        name=v,
                        description=f"chibi-tts ({v})",
                        attribution=attribution,
                        installed=True,
                        version=SERVICE_VERSION,
                        languages=["ja", "ja_JP"],
                    )
                    for v in voices
                ],
            )
        ]
    )

    uri = f"tcp://{host}:{port}"
    synth_lock = asyncio.Lock()
    server = AsyncServer.from_uri(uri)
    discovery_task = asyncio.create_task(
        register_supervisor_discovery(port, mode=mode, logger=_LOGGER)
    )

    _LOGGER.info(
        "Ready on %s (mode=%s, data_dir=%s, custom_words=%s[%d], voices=%s, default=%s, "
        "speed=%.2f [%s], pitch_range=%.2f, pitch_shift=%.3f, preprocess=%s, streaming=%s[pause=%dms], "
        "log_utterances=%s[%s,%dKB], log_readings=%s, threads=%d)",
        uri,
        mode,
        data_dir,
        paths.custom_words_path,
        custom_words_watcher.entry_count,
        voices,
        default_voice,
        speed,
        speed_mode,
        pitch_range,
        pitch_shift,
        preprocess_text,
        streaming_active,
        sentence_pause_ms,
        log_utterances,
        paths.utterances_log_path,
        log_utterances_max_kb,
        log_readings,
        threads,
    )
    run_task = asyncio.create_task(
        server.run(
            partial(
                ChibiTtsEventHandler,
                wyoming_info,
                model,
                yomi,
                voices,
                default_voice,
                speed,
                native_speed_param,
                synth_lock,
                pitch_range=pitch_range,
                pitch_shift=pitch_shift,
                preprocess_text=preprocess_text,
                stream_sentences=stream_sentences,
                sentence_pause_ms=sentence_pause_ms,
                log_readings=log_readings,
                custom_words_watcher=custom_words_watcher,
                utterance_logger=utterance_logger,
                native_speak_params=native_speak_params,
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
        with contextlib.suppress(asyncio.CancelledError):
            await discovery_task
        if hasattr(server, "stop"):
            with contextlib.suppress(Exception):
                await server.stop()


if __name__ == "__main__":
    asyncio.run(main())
