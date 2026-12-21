"""Home Assistant local add-on: Tuned Wyoming Protocol STT server for Kanaria v1.0.

Features:
- Dual backend: C++ sherpa-onnx (fast, in-memory, hotwords support) with automatic
  fallback to official Parakeet-Inc/kanaria ONNX Runtime wrapper.
- Adaptive leading/trailing silence trimming + Parapper-style padding (250 ms silence
  + 10 ms fade-in/out) to cut encoder time on padded Echo clips.
- Post-STT Japanese text cleansing (configurable via add-on options):
  * Layer 2: Leading filler removal (explicitly configured via YAML list).
  * Layer 1: Mechanical normalization (NFKC, punctuation/whitespace cleanup).
  * Layer 3: Phrase replacement dictionary (YAML list + optional /share/kanaria-stt/replace.tsv).
- Optional Japanese hotwords boosting via /share/kanaria-stt/hotwords.txt (when using
  backend=sherpa and search=beam).
"""

from __future__ import annotations

def _run_healthcheck(port: int = 10300, expected: bytes = b"kanaria") -> int:
    """Lightweight Wyoming Describe healthcheck executed before heavy imports."""
    import socket as _socket

    try:
        with _socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(b'{"type":"describe"}\n')
            buf = bytearray()
            while len(buf) < 8192:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if expected in buf:
                    return 0
    except OSError:
        return 1
    return 0 if expected in buf else 1


if "--healthcheck" in __import__("sys").argv[1:]:
    raise SystemExit(_run_healthcheck())


import asyncio
import contextlib
import signal
import inspect
import json
import logging
import os
import re
import socket
import sys
import tempfile
import time
import unicodedata
import urllib.request
import wave
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import numpy as np
from huggingface_hub import hf_hub_download
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
from wyoming.ping import Ping, Pong
from wyoming.server import AsyncEventHandler, AsyncServer

_LOGGER = logging.getLogger("wyoming_kanaria_stt")

DATA_DIR = Path("/data")
OPTIONS_PATH = DATA_DIR / "options.json"
KANARIA_REPO_DIR = Path("/app/kanaria")
HOTWORDS_SHARE_PATH = Path("/share/kanaria-stt/hotwords.txt")
REPLACE_SHARE_PATH = Path("/share/kanaria-stt/replace.tsv")

PORT = 10300
TARGET_RATE = 16000
TARGET_WIDTH = 2  # 16-bit signed PCM
TARGET_CHANNELS = 1
MIN_DURATION_SEC = 0.12
PAD_SILENCE_MS = 250
SPEECH_MARGIN_MS = 120
FADE_MS = 10

DEFAULT_LEADING_FILLERS = [
    "えっと",
    "えーっと",
    "えーと",
    "えー",
    "あのー",
    "あのう",
    "うーん",
    "うーんと",
    "んー",
    "おっ",
    "あっ",
    "お、",
    "あ、",
    "え、",
    "あの、",
]

# Punctuation/symbols to strip in Layer 1 (preserves decimal points between digits)
_RE_PUNCT_STRIP = re.compile(r"[。、，？！?!…・「」『』【】（）()\[\]\"'`]+")
_RE_NON_DECIMAL_DOT = re.compile(r"(?<!\d)\.(?!\d)|(?<=\d)\.(?!\d)|(?<!\d)\.(?=\d)")
_RE_NON_NUM_COMMA = re.compile(r"(?<!\d),(?!\d)|(?<=\d),(?!\d)|(?<!\d),(?=\d)")
# Remove spaces adjacent to non-ASCII (Japanese) characters, collapse remaining spaces
_RE_SPACE_AROUND_JP = re.compile(r"(?<=[^\x00-\x7F])\s+|\s+(?=[^\x00-\x7F])")
_RE_MULTI_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class ReplacementRule:
    raw: str
    src: str
    dst: str
    regex: re.Pattern | None = None


@dataclass(frozen=True)
class TextCleanerConfig:
    normalize_text: bool
    strip_leading_fillers: bool
    unconditional_fillers: tuple[str, ...]
    pause_fillers: tuple[str, ...]
    replacements: tuple[ReplacementRule, ...]


def load_options() -> dict:
    """Read Home Assistant add-on options from /data/options.json."""
    defaults = {
        "backend": "sherpa",
        "encoder": "q8",
        "search": "beam",
        "threads": 2,
        "trim_silence": True,
        "hotwords_score": 2.0,
        "normalize_text": True,
        "strip_leading_fillers": True,
        "leading_fillers": list(DEFAULT_LEADING_FILLERS),
        "replacements": [],
        "debug": False,
    }
    if OPTIONS_PATH.exists():
        try:
            loaded = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update(loaded)
        except Exception as err:
            _LOGGER.warning("Failed to read %s, using defaults: %s", OPTIONS_PATH, err)
    return defaults


def parse_replacement_entry(raw_entry: str) -> ReplacementRule | None:
    """Parse a single replacement rule ('src => dst', 'src -> dst', or tab-separated)."""
    line = raw_entry.strip()
    if not line or line.startswith("#"):
        return None

    src = ""
    dst = ""
    for sep in ("=>", "->", "\t"):
        if sep in line:
            left, right = line.split(sep, 1)
            src = left.strip()
            dst = right.strip()
            break
    else:
        _LOGGER.warning(
            "Ignoring invalid replacement rule %r (expected '変換前 => 変換後')",
            raw_entry,
        )
        return None

    if not src:
        return None

    if src.startswith("re:"):
        pattern_str = src[3:].strip()
        try:
            compiled = re.compile(pattern_str)
            return ReplacementRule(raw=line, src=pattern_str, dst=dst, regex=compiled)
        except re.error as err:
            _LOGGER.warning("Invalid regex in replacement %r: %s", raw_entry, err)
            return None

    return ReplacementRule(raw=line, src=src, dst=dst, regex=None)


def build_text_cleaner_config(opts: dict) -> TextCleanerConfig:
    """Build normalized filler lists and replacement rules from options + /share TSV."""
    normalize_text = bool(opts.get("normalize_text", True))
    strip_leading_fillers = bool(opts.get("strip_leading_fillers", True))

    raw_fillers = opts.get("leading_fillers", DEFAULT_LEADING_FILLERS)
    if isinstance(raw_fillers, str):
        raw_fillers = [x.strip() for x in raw_fillers.split(",") if x.strip()]
    elif not isinstance(raw_fillers, list):
        raw_fillers = list(DEFAULT_LEADING_FILLERS)

    unconditional: list[str] = []
    pause_required: list[str] = []
    for item in raw_fillers:
        token = unicodedata.normalize("NFKC", str(item)).strip()
        if not token:
            continue
        if token.endswith(("、", ",", "。", " ")):
            base = token.rstrip("、,。 ").strip()
            if base and base not in pause_required:
                pause_required.append(base)
        elif len(token) == 1:
            if token not in pause_required:
                pause_required.append(token)
        else:
            if token not in unconditional:
                unconditional.append(token)

    unconditional.sort(key=len, reverse=True)
    pause_required.sort(key=len, reverse=True)

    rules: list[ReplacementRule] = []
    raw_repls = opts.get("replacements", [])
    if isinstance(raw_repls, str):
        raw_repls = [x.strip() for x in raw_repls.splitlines() if x.strip()]
    elif not isinstance(raw_repls, list):
        raw_repls = []

    for entry in raw_repls:
        parsed = parse_replacement_entry(str(entry))
        if parsed is not None:
            rules.append(parsed)

    if REPLACE_SHARE_PATH.exists():
        file_count = 0
        try:
            for line in REPLACE_SHARE_PATH.read_text(encoding="utf-8").splitlines():
                parsed = parse_replacement_entry(line)
                if parsed is not None:
                    rules.append(parsed)
                    file_count += 1
            if file_count > 0:
                _LOGGER.info(
                    "Loaded %d replacement rules from %s",
                    file_count,
                    REPLACE_SHARE_PATH,
                )
        except Exception as err:
            _LOGGER.warning("Failed to read %s: %s", REPLACE_SHARE_PATH, err)

    return TextCleanerConfig(
        normalize_text=normalize_text,
        strip_leading_fillers=strip_leading_fillers,
        unconditional_fillers=tuple(unconditional),
        pause_fillers=tuple(pause_required),
        replacements=tuple(rules),
    )


def clean_transcript(text: str, cfg: TextCleanerConfig) -> str:
    """Apply Japanese post-STT cleansing (Layer 2 fillers -> Layer 1 norm -> Layer 3 replace)."""
    s = text.strip()
    if not s:
        return ""

    if cfg.normalize_text:
        s = unicodedata.normalize("NFKC", s)

    # Layer 2: Leading filler removal BEFORE stripping commas/spaces
    if cfg.strip_leading_fillers and (cfg.unconditional_fillers or cfg.pause_fillers):
        for _ in range(3):
            changed = False
            for filler in cfg.pause_fillers:
                if s.startswith(filler):
                    rest = s[len(filler) :]
                    if rest and rest[0] in ("、", ",", " ", "\u3000"):
                        candidate = rest.lstrip("、, \u3000")
                        if candidate:
                            s = candidate
                            changed = True
                            break
            if changed:
                continue

            for filler in cfg.unconditional_fillers:
                if s.startswith(filler):
                    rest = s[len(filler) :]
                    candidate = rest.lstrip("、, \u3000")
                    if candidate:
                        s = candidate
                        changed = True
                        break
            if not changed:
                break

    # Layer 1: Mechanical normalization (punctuation & whitespace)
    if cfg.normalize_text:
        s = _RE_PUNCT_STRIP.sub("", s)
        s = _RE_NON_DECIMAL_DOT.sub("", s)
        s = _RE_NON_NUM_COMMA.sub("", s)
        s = _RE_SPACE_AROUND_JP.sub("", s)
        s = _RE_MULTI_SPACE.sub(" ", s).strip()

    # Layer 3: User replacement dictionary
    if cfg.replacements and s:
        for rule in cfg.replacements:
            if rule.regex is not None:
                s = rule.regex.sub(rule.dst, s)
            else:
                s = s.replace(rule.src, rule.dst)
        s = s.strip()

    return s


def ensure_models(data_dir: Path, encoder: str) -> Path:
    """Download Kanaria v1.0 ONNX model files into /data/onnx/v1_0 if missing."""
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
    raw_path: Path,
    tokens_path: Path,
    out_path: Path,
) -> Path | None:
    """Convert plain Japanese hotwords into space-separated token lines for sherpa-onnx."""
    if not raw_path.exists():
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

    prepared: list[str] = []
    score_pattern = re.compile(r"^(.*?)(?:\s*:?\s*([+-]?\d+(?:\.\d+)?))?\s*$")

    for lineno, raw_line in enumerate(
        raw_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        m = score_pattern.match(line)
        phrase = (m.group(1) if m else line).strip()
        score_str = m.group(2) if m else None

        phrase = phrase.rstrip(":").strip()
        compact = "".join(phrase.split())
        if not compact:
            continue

        tokens: list[str] = []
        idx = 0
        ok = True
        while idx < len(compact):
            matched = None
            end_max = min(len(compact), idx + max_tok_len)
            for end in range(end_max, idx, -1):
                cand = compact[idx:end]
                if cand in vocab:
                    matched = cand
                    break
            if matched is None:
                _LOGGER.warning(
                    "Skipping hotword line %d (%r): character %r not in tokens.txt",
                    lineno,
                    raw_line,
                    compact[idx],
                )
                ok = False
                break
            tokens.append(matched)
            idx += len(matched)

        if ok and tokens:
            entry = " ".join(tokens)
            if score_str:
                entry = f"{entry} :{score_str}"
            prepared.append(entry)

    if not prepared:
        return None

    out_path.write_text("\n".join(prepared) + "\n", encoding="utf-8")
    _LOGGER.info(
        "Prepared %d hotwords from %s -> %s",
        len(prepared),
        raw_path,
        out_path,
    )
    return out_path


def pcm_to_16k_mono_float32(
    pcm_bytes: bytes,
    rate: int,
    width: int,
    channels: int,
) -> np.ndarray:
    """Convert raw PCM bytes to 16 kHz mono float32 array in [-1.0, 1.0]."""
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)

    if width == 2:
        samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 4:
        samples = np.frombuffer(pcm_bytes, dtype="<i4").astype(np.float32) / 2147483648.0
    elif width == 1:
        samples = (
            np.frombuffer(pcm_bytes, dtype=np.uint8).astype(np.float32) - 128.0
        ) / 128.0
    else:
        raise ValueError(f"Unsupported sample width: {width}")

    if channels > 1:
        usable = (samples.size // channels) * channels
        samples = samples[:usable].reshape(-1, channels).mean(axis=1)

    if rate != TARGET_RATE and samples.size > 1:
        new_len = max(1, int(round(samples.size * TARGET_RATE / rate)))
        old_idx = np.linspace(0.0, samples.size - 1, num=samples.size, dtype=np.float64)
        new_idx = np.linspace(0.0, samples.size - 1, num=new_len, dtype=np.float64)
        samples = np.interp(new_idx, old_idx, samples).astype(np.float32)

    return np.clip(samples, -1.0, 1.0).astype(np.float32)


def trim_and_pad_audio(
    samples: np.ndarray,
    trim_silence: bool = True,
) -> tuple[np.ndarray, bool]:
    """Trim excessive leading/trailing silence and add Parapper-style fade + padding."""
    if samples.size == 0:
        return samples, False

    peak = float(np.max(np.abs(samples)))
    if peak < 0.0015:
        return np.zeros(0, dtype=np.float32), False

    if trim_silence and samples.size > int(TARGET_RATE * 0.4):
        frame_len = int(TARGET_RATE * 0.020)
        hop_len = int(TARGET_RATE * 0.010)
        n_frames = 1 + max(0, (samples.size - frame_len) // hop_len)
        if n_frames > 1:
            idx = (
                np.arange(frame_len)[None, :]
                + (np.arange(n_frames) * hop_len)[:, None]
            )
            frames = samples[idx]
            rms = np.sqrt(np.mean(frames * frames, axis=1))
            noise_floor = max(float(np.percentile(rms, 20)), 0.002)
            max_rms = float(np.max(rms))
            threshold = min(max(noise_floor * 3.0, 0.008), max(max_rms * 0.25, 0.003))
            active = np.flatnonzero(rms >= threshold)
            if active.size == 0:
                return np.zeros(0, dtype=np.float32), False

            margin = int(TARGET_RATE * (SPEECH_MARGIN_MS / 1000.0))
            start_sample = max(0, int(active[0]) * hop_len - margin)
            end_sample = min(
                samples.size,
                int(active[-1]) * hop_len + frame_len + margin,
            )
            samples = samples[start_sample:end_sample].copy()

    fade_len = min(int(TARGET_RATE * (FADE_MS / 1000.0)), samples.size // 2)
    if fade_len > 1:
        ramp = np.linspace(0.0, 1.0, num=fade_len, dtype=np.float32)
        samples = samples.copy()
        samples[:fade_len] *= ramp
        samples[-fade_len:] *= ramp[::-1]

    pad_len = int(TARGET_RATE * (PAD_SILENCE_MS / 1000.0))
    padded = np.pad(samples, (pad_len, pad_len), mode="constant")

    min_len = int(TARGET_RATE * MIN_DURATION_SEC)
    if padded.size < min_len:
        padded = np.pad(padded, (0, min_len - padded.size), mode="constant")

    return padded.astype(np.float32), True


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

        kwargs: dict = {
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

        kwargs: dict = {}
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
    pcm_bytes: bytes,
    rate: int,
    width: int,
    channels: int,
    trim_silence: bool,
    cleaner_cfg: TextCleanerConfig,
) -> str:
    """Convert, optionally trim/pad, transcribe, and cleanse Japanese output."""
    raw_samples = pcm_to_16k_mono_float32(pcm_bytes, rate, width, channels)
    raw_dur = raw_samples.size / TARGET_RATE
    if raw_dur < 0.05:
        _LOGGER.debug("Audio too short (%.3fs), returning empty transcript", raw_dur)
        return ""

    samples, has_speech = trim_and_pad_audio(raw_samples, trim_silence=trim_silence)
    if not has_speech or samples.size == 0:
        _LOGGER.info("Skipped %.2fs silent audio", raw_dur)
        return ""

    proc_dur = samples.size / TARGET_RATE
    t0 = time.monotonic()
    raw_text = engine.recognize(samples)
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    cleaned = clean_transcript(raw_text, cleaner_cfg)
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
    return cleaned


async def register_supervisor_discovery(port: int) -> None:
    """Announce this Wyoming service to Home Assistant Supervisor."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        _LOGGER.debug("SUPERVISOR_TOKEN not set; skipping Supervisor discovery")
        return

    await asyncio.sleep(1.0)
    hostname = socket.gethostname()
    uri = f"tcp://{hostname}:{port}"
    payload = json.dumps(
        {
            "service": "wyoming",
            "config": {"uri": uri},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "http://supervisor/discovery",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    def _post() -> None:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()

    try:
        await asyncio.to_thread(_post)
        _LOGGER.info("Registered Wyoming service with Supervisor (%s)", uri)
    except Exception as err:
        _LOGGER.warning(
            "Supervisor discovery failed (%s). You can still add %s manually in Wyoming Protocol.",
            err,
            uri,
        )


class KanariaSttEventHandler(AsyncEventHandler):
    """Handle Wyoming ASR events for Kanaria v1.0."""

    def __init__(
        self,
        wyoming_info: Info,
        engine,
        infer_lock: asyncio.Lock,
        trim_silence: bool,
        cleaner_cfg: TextCleanerConfig,
        *args,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.wyoming_info = wyoming_info
        self.engine = engine
        self.infer_lock = infer_lock
        self.trim_silence = trim_silence
        self.cleaner_cfg = cleaner_cfg

        self._audio = bytearray()
        self._rate = TARGET_RATE
        self._width = TARGET_WIDTH
        self._channels = TARGET_CHANNELS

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
            return True

        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            self._audio.clear()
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
            self._audio.extend(chunk.audio)
            return True

        if AudioStop.is_type(event.type):
            pcm_bytes = bytes(self._audio)
            rate = self._rate
            width = self._width
            channels = self._channels
            self._audio.clear()

            try:
                async with self.infer_lock:
                    text = await asyncio.to_thread(
                        transcribe_pcm,
                        self.engine,
                        pcm_bytes,
                        rate,
                        width,
                        channels,
                        self.trim_silence,
                        self.cleaner_cfg,
                    )
            except Exception:
                _LOGGER.exception("Transcription failed")
                text = ""

            await self.write_event(Transcript(text=text).event())
            return True

        return True


async def main() -> None:
    opts = load_options()
    backend = str(opts.get("backend", "sherpa")).strip()
    if backend not in ("sherpa", "official"):
        backend = "sherpa"
    encoder = str(opts.get("encoder", "q8")).strip()
    if encoder not in ("q8", "fp32"):
        encoder = "q8"
    search = str(opts.get("search", "beam")).strip()
    if search not in ("greedy", "beam"):
        search = "beam"
    threads = max(1, int(opts.get("threads", 2)))
    trim_silence = bool(opts.get("trim_silence", True))
    hotwords_score = float(opts.get("hotwords_score", 2.0))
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
    model_dir = ensure_models(DATA_DIR, encoder)
    hotwords_file = prepare_hotwords_file(
        HOTWORDS_SHARE_PATH,
        model_dir / "tokens.txt",
        DATA_DIR / "hotwords_prepared.txt",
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
                version="1.0",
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

    uri = f"tcp://0.0.0.0:{PORT}"
    infer_lock = asyncio.Lock()
    server = AsyncServer.from_uri(uri)
    discovery_task = asyncio.create_task(register_supervisor_discovery(PORT))

    _LOGGER.info(
        "Ready on %s (backend=%s, encoder=%s, search=%s, threads=%d, trim_silence=%s, "
        "hotwords=%s, normalize=%s, fillers=%d+%d, replacements=%d)",
        uri,
        engine.name,
        encoder,
        search,
        threads,
        trim_silence,
        bool(hotwords_file and engine.name == "sherpa" and search == "beam"),
        cleaner_cfg.normalize_text,
        len(cleaner_cfg.unconditional_fillers) if cleaner_cfg.strip_leading_fillers else 0,
        len(cleaner_cfg.pause_fillers) if cleaner_cfg.strip_leading_fillers else 0,
        len(cleaner_cfg.replacements),
    )
    run_task = asyncio.create_task(
        server.run(
            partial(
                KanariaSttEventHandler,
                wyoming_info,
                engine,
                infer_lock,
                trim_silence,
                cleaner_cfg,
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
