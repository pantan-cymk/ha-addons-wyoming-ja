"""Wyoming Protocol STT server for Third Intelligence Haas-ja-v1.5 via speech.cpp.

Features:
- Runs speech.cpp (`speech serve`) as a managed local subprocess (CPU / ggml)
- Supports quantization selection (q4_k, q5_k, q6_k, q8_0, f16) from sakasegawa/Haas-ja-v1.5-GGUF
- Supports Haas-ja-v1.5 output styles: `intended` (filler/restart removal) and `verbatim`
- Supports Focus Mode (speaker conditioning) via /share/haas-stt/speaker.wav or speaker.gguf
- Supports custom vocabulary (`keywords` option + hot-reloaded /share/haas-stt/keywords.txt)
- Adaptive silence trimming + optional 3-layer Japanese text cleansing for Home Assistant Assist
- Lightweight `--healthcheck` mode and clean SIGTERM/SIGINT shutdown
"""

from __future__ import annotations


def _run_healthcheck(port: int = 10300, expected: bytes = b"haas") -> int:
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
import io
import json
import logging
import os
import re
import signal
import socket
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import wave
from dataclasses import dataclass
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

_LOGGER = logging.getLogger("wyoming_haas_stt")

OPTIONS_PATH = Path("/data/options.json")
DATA_DIR = Path("/data")
SHARE_DIR = Path("/share/haas-stt")

KEYWORDS_FILE = SHARE_DIR / "keywords.txt"
REPLACE_FILE = SHARE_DIR / "replace.tsv"
SPEAKER_GGUF_FILE = SHARE_DIR / "speaker.gguf"
SPEAKER_WAV_FILE = SHARE_DIR / "speaker.wav"

WYOMING_PORT = 10300
SPEECH_HOST = "127.0.0.1"
SPEECH_PORT = 18080
SAMPLE_RATE = 16000

HF_REPO_ID = "sakasegawa/Haas-ja-v1.5-GGUF"
QUANT_FILES: dict[str, str] = {
    "q4_k": "Haas-629M-ja-v1.5-Q4_K.gguf",
    "q5_k": "Haas-629M-ja-v1.5-Q5_K.gguf",
    "q6_k": "Haas-629M-ja-v1.5-Q6_K.gguf",
    "q8_0": "Haas-629M-ja-v1.5-Q8_0.gguf",
    "f16": "Haas-629M-ja-v1.5-F16.gguf",
}

DEFAULT_FILLERS = [
    "えっと",
    "えーっと",
    "えーと",
    "えー",
    "あのー",
    "あのう",
    "うーん",
    "うーんと",
    "んー",
    "おっ、",
    "あっ、",
    "お、",
    "あ、",
    "え、",
    "あの、",
]

# Layer-1 punctuation/symbol regexes (preserving decimal dots like 3.5 and colons like 7:30)
_PUNCT_STRIP_RE = re.compile(r"[。、，．！？!?「」『』（）()［］\[\]【】…・〜～♪]+")
_PERIOD_NON_DECIMAL_RE = re.compile(r"(?<!\d)\.(?!\d)")
_JP_CHAR_CLASS = r"\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF\u3005\u30FC"
_SPACE_BETWEEN_JP_RE = re.compile(rf"(?<=[{_JP_CHAR_CLASS}])\s+(?=[{_JP_CHAR_CLASS}])")
_SPACE_BEFORE_JP_RE = re.compile(rf"(?<=[0-9A-Za-z])\s+(?=[{_JP_CHAR_CLASS}])")
_SPACE_AFTER_JP_RE = re.compile(rf"(?<=[{_JP_CHAR_CLASS}])\s+(?=[0-9A-Za-z])")
_MULTI_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ReplacementRule:
    pattern: str
    replacement: str
    is_regex: bool = False
    compiled: re.Pattern[str] | None = None


@dataclass
class TextCleanerConfig:
    normalize_text: bool
    strip_leading_fillers: bool
    filler_patterns: list[re.Pattern[str]]
    base_replacements: list[ReplacementRule]


def load_options() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "quantization": "q4_k",
        "transcript_mode": "intended",
        "threads": 2,
        "trim_silence": True,
        "focus_mode": False,
        "keywords": [],
        "normalize_text": True,
        "strip_leading_fillers": False,
        "leading_fillers": list(DEFAULT_FILLERS),
        "replacements": [],
        "debug": False,
    }
    if OPTIONS_PATH.exists():
        try:
            loaded = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update(loaded)
        except Exception as exc:
            _LOGGER.warning("Failed to parse %s: %s", OPTIONS_PATH, exc)
    return defaults


# ------------------------------------------------------------------------------
# Post-STT 3-layer Japanese text cleaner (compatible with wyoming-kanaria-stt)
# ------------------------------------------------------------------------------
def parse_replacement_entry(raw_entry: str) -> ReplacementRule | None:
    line = raw_entry.strip()
    if not line or line.startswith("#"):
        return None
    if "=>" in line:
        src, dst = line.split("=>", 1)
    elif "\t" in line:
        src, dst = line.split("\t", 1)
    else:
        return None

    src = src.strip()
    dst = dst.strip()
    if not src:
        return None

    if src.startswith("re:"):
        pat_str = src[3:].strip()
        if not pat_str:
            return None
        try:
            compiled = re.compile(pat_str)
        except re.error as exc:
            _LOGGER.warning("Invalid regex replacement %r: %s", raw_entry, exc)
            return None
        return ReplacementRule(pattern=pat_str, replacement=dst, is_regex=True, compiled=compiled)

    return ReplacementRule(pattern=src, replacement=dst, is_regex=False)


def _compile_filler_patterns(fillers: list[str]) -> list[re.Pattern[str]]:
    cleaned: list[tuple[str, bool]] = []
    seen: set[tuple[str, bool]] = set()
    for raw in fillers:
        if not isinstance(raw, str):
            continue
        item = unicodedata.normalize("NFKC", raw).strip()
        if not item:
            continue
        require_pause = item.endswith(("、", ","))
        token = item.rstrip("、,").strip()
        if not token:
            continue
        if len(token) == 1:
            require_pause = True
        key = (token, require_pause)
        if key not in seen:
            seen.add(key)
            cleaned.append(key)

    cleaned.sort(key=lambda x: len(x[0]), reverse=True)
    patterns: list[re.Pattern[str]] = []
    for token, require_pause in cleaned:
        esc = re.escape(token)
        if require_pause:
            pat = re.compile(rf"^{esc}(?:[、,。\s]+)")
        else:
            pat = re.compile(rf"^{esc}(?:[、,。\s]*)(?=\S)")
        patterns.append(pat)
    return patterns


def build_text_cleaner_config(opts: dict[str, Any]) -> TextCleanerConfig:
    raw_fillers = opts.get("leading_fillers")
    if not isinstance(raw_fillers, list):
        raw_fillers = list(DEFAULT_FILLERS)
    filler_patterns = _compile_filler_patterns(raw_fillers)

    base_rules: list[ReplacementRule] = []
    raw_repls = opts.get("replacements")
    if isinstance(raw_repls, list):
        for entry in raw_repls:
            if isinstance(entry, str):
                rule = parse_replacement_entry(entry)
                if rule is not None:
                    base_rules.append(rule)

    return TextCleanerConfig(
        normalize_text=bool(opts.get("normalize_text", True)),
        strip_leading_fillers=bool(opts.get("strip_leading_fillers", False)),
        filler_patterns=filler_patterns,
        base_replacements=base_rules,
    )


class HotReloadFileList:
    """Watches an external text file in /share and reloads when mtime/size changes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._sig: tuple[int, int] | None = None
        self._lines: list[str] = []

    def get_lines(self) -> list[str]:
        try:
            st = self.path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            if self._sig is not None:
                self._sig = None
                self._lines = []
            return []

        if sig != self._sig:
            lines: list[str] = []
            try:
                for raw in self.path.read_text(encoding="utf-8").splitlines():
                    s = raw.strip()
                    if s and not s.startswith("#"):
                        lines.append(s)
                self._sig = sig
                self._lines = lines
                _LOGGER.info("Loaded %d entries from %s", len(lines), self.path)
            except OSError as exc:
                _LOGGER.warning("Failed reading %s: %s", self.path, exc)
        return self._lines


def load_active_replacements(
    cfg: TextCleanerConfig,
    replace_watcher: HotReloadFileList,
) -> list[ReplacementRule]:
    rules = list(cfg.base_replacements)
    for line in replace_watcher.get_lines():
        rule = parse_replacement_entry(line)
        if rule is not None:
            rules.append(rule)
    return rules


def load_active_keywords(
    base_keywords: list[str],
    keywords_watcher: HotReloadFileList,
) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for raw in list(base_keywords) + keywords_watcher.get_lines():
        if not isinstance(raw, str):
            continue
        item = raw.strip()
        if not item or item.startswith("#") or "\n" in item or "\r" in item:
            continue
        if item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


def clean_transcript(
    text: str,
    cfg: TextCleanerConfig,
    replacements: list[ReplacementRule],
) -> str:
    if not text:
        return ""

    out = text.strip()

    # Layer 2 before punctuation removal so pause-delimited fillers like "お、" work reliably
    if cfg.strip_leading_fillers and cfg.filler_patterns:
        work = unicodedata.normalize("NFKC", out)
        for _ in range(3):
            changed = False
            for pat in cfg.filler_patterns:
                new_work = pat.sub("", work, count=1).lstrip()
                if new_work != work and new_work:
                    work = new_work
                    changed = True
                    break
            if not changed:
                break
        out = work

    # Layer 1: NFKC + punctuation removal + Japanese whitespace cleanup
    if cfg.normalize_text:
        out = unicodedata.normalize("NFKC", out)
        out = _PUNCT_STRIP_RE.sub("", out)
        out = _PERIOD_NON_DECIMAL_RE.sub("", out)
        out = _SPACE_BETWEEN_JP_RE.sub("", out)
        out = _SPACE_BEFORE_JP_RE.sub("", out)
        out = _SPACE_AFTER_JP_RE.sub("", out)
        out = _MULTI_SPACE_RE.sub(" ", out).strip()

    # Layer 3: explicit replacement dictionary
    for rule in replacements:
        if rule.is_regex and rule.compiled is not None:
            out = rule.compiled.sub(rule.replacement, out)
        else:
            out = out.replace(rule.pattern, rule.replacement)

    return out.strip()


# ------------------------------------------------------------------------------
# Audio conversion & adaptive silence trimming
# ------------------------------------------------------------------------------
def pcm_to_16k_mono_float32(
    pcm_bytes: bytes,
    rate: int,
    width: int,
    channels: int,
) -> np.ndarray:
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)

    if width == 2:
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    elif width == 4:
        audio = np.frombuffer(pcm_bytes, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif width == 1:
        audio = (np.frombuffer(pcm_bytes, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported sample width: {width}")

    if channels > 1:
        usable = (len(audio) // channels) * channels
        audio = audio[:usable].reshape(-1, channels).mean(axis=1)

    if rate != SAMPLE_RATE and len(audio) > 1:
        target_len = max(1, int(round(len(audio) * SAMPLE_RATE / rate)))
        x_old = np.linspace(0.0, 1.0, len(audio), endpoint=False)
        x_new = np.linspace(0.0, 1.0, target_len, endpoint=False)
        audio = np.interp(x_new, x_old, audio).astype(np.float32)

    return audio.astype(np.float32, copy=False)


def trim_and_pad_audio(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Adaptive RMS silence trimming with gentle fade and short padding."""
    if len(audio) < int(sample_rate * 0.4):
        return audio

    frame_len = int(sample_rate * 0.02)  # 20 ms
    num_frames = len(audio) // frame_len
    if num_frames < 5:
        return audio

    frames = audio[: num_frames * frame_len].reshape(num_frames, frame_len)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak = float(np.max(rms))
    if peak < 1e-4:
        return audio

    noise_floor = float(np.percentile(rms, 15))
    threshold = max(0.004, noise_floor * 3.0, peak * 0.06)
    active = np.where(rms >= threshold)[0]
    if len(active) == 0:
        return audio

    lead_frames = 8   # 160 ms
    trail_frames = 10  # 200 ms
    start_f = max(0, int(active[0]) - lead_frames)
    end_f = min(num_frames, int(active[-1]) + 1 + trail_frames)
    trimmed = audio[start_f * frame_len : end_f * frame_len].copy()

    fade_samples = min(int(sample_rate * 0.015), len(trimmed) // 4)
    if fade_samples > 0:
        ramp = np.linspace(0.0, 1.0, fade_samples, dtype=np.float32)
        trimmed[:fade_samples] *= ramp
        trimmed[-fade_samples:] *= ramp[::-1]

    pad = np.zeros(int(sample_rate * 0.08), dtype=np.float32)
    return np.concatenate([pad, trimmed, pad])


def float32_to_wav_bytes(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> bytes:
    clipped = np.clip(audio, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16)
    return buf.getvalue()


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
        _LOGGER.info("Using cached model: %s (%.1f MB)", target, target.stat().st_size / (1024 * 1024))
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


def prepare_focus_voice(model_path: Path, data_dir: Path) -> Path | None:
    """Resolve or generate a speech.cpp voiceprint file for Focus Mode."""
    if SPEAKER_GGUF_FILE.exists() and SPEAKER_GGUF_FILE.stat().st_size > 0:
        _LOGGER.info("Focus Mode: using prebuilt voiceprint %s", SPEAKER_GGUF_FILE)
        return SPEAKER_GGUF_FILE

    if not SPEAKER_WAV_FILE.exists():
        _LOGGER.warning(
            "focus_mode is enabled, but neither %s nor %s exists. "
            "Place a 3-30s single-speaker WAV at %s and restart to activate Focus Mode.",
            SPEAKER_GGUF_FILE,
            SPEAKER_WAV_FILE,
            SPEAKER_WAV_FILE,
        )
        return None

    voices_dir = data_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    voice_out = voices_dir / "focus.gguf"
    meta_file = voices_dir / "focus.meta.json"

    st = SPEAKER_WAV_FILE.stat()
    cur_meta = {
        "wav_path": str(SPEAKER_WAV_FILE),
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

    _LOGGER.info("Focus Mode: enrolling speaker from %s ...", SPEAKER_WAV_FILE)
    t0 = time.monotonic()
    tmp_out = voices_dir / "focus.gguf.tmp"
    proc = subprocess.run(
        ["speech", "voice", str(model_path), str(SPEAKER_WAV_FILE), str(tmp_out)],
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
    _LOGGER.info("Focus Mode: enrolled speaker voiceprint in %.2fs -> %s", time.monotonic() - t0, voice_out)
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
        host: str = SPEECH_HOST,
        port: int = SPEECH_PORT,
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


# ------------------------------------------------------------------------------
# Supervisor Discovery & Wyoming Handler
# ------------------------------------------------------------------------------
async def register_supervisor_discovery(port: int) -> None:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return

    hostname = socket.gethostname()
    payload = json.dumps(
        {
            "service": "wyoming",
            "config": {"uri": f"tcp://{hostname}:{port}"},
        }
    ).encode("utf-8")

    def _post() -> bool:
        req = urllib.request.Request(
            "http://supervisor/discovery",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return 200 <= resp.status < 300
        except Exception as exc:
            _LOGGER.debug("Supervisor discovery attempt failed: %s", exc)
            return False

    for attempt in range(5):
        ok = await asyncio.to_thread(_post)
        if ok:
            _LOGGER.info("Registered Wyoming discovery with Supervisor (tcp://%s:%d)", hostname, port)
            return
        await asyncio.sleep(2.0 * (attempt + 1))


class HaasSttEventHandler(AsyncEventHandler):
    def __init__(
        self,
        wyoming_info: Info,
        backend: SpeechCppBackend,
        cleaner_cfg: TextCleanerConfig,
        base_keywords: list[str],
        keywords_watcher: HotReloadFileList,
        replace_watcher: HotReloadFileList,
        trim_silence: bool,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.wyoming_info = wyoming_info
        self.backend = backend
        self.cleaner_cfg = cleaner_cfg
        self.base_keywords = base_keywords
        self.keywords_watcher = keywords_watcher
        self.replace_watcher = replace_watcher
        self.trim_silence = trim_silence

        self._audio_buf = bytearray()
        self._audio_rate = SAMPLE_RATE
        self._audio_width = 2
        self._audio_channels = 1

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
            return True

        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            self._audio_rate = start.rate
            self._audio_width = start.width
            self._audio_channels = start.channels
            self._audio_buf.clear()
            return True

        if AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            self._audio_rate = chunk.rate
            self._audio_width = chunk.width
            self._audio_channels = chunk.channels
            self._audio_buf.extend(chunk.audio)
            return True

        if AudioStop.is_type(event.type):
            pcm = bytes(self._audio_buf)
            self._audio_buf.clear()
            text = await asyncio.to_thread(
                self._run_transcription,
                pcm,
                self._audio_rate,
                self._audio_width,
                self._audio_channels,
            )
            await self.write_event(Transcript(text=text).event())
            return True

        return True

    def _run_transcription(
        self,
        pcm_bytes: bytes,
        rate: int,
        width: int,
        channels: int,
    ) -> str:
        if not pcm_bytes:
            return ""

        t0 = time.monotonic()
        audio = pcm_to_16k_mono_float32(pcm_bytes, rate, width, channels)
        raw_sec = len(audio) / float(SAMPLE_RATE)
        if raw_sec < 0.05:
            return ""

        if self.trim_silence:
            audio = trim_and_pad_audio(audio, SAMPLE_RATE)
        proc_sec = len(audio) / float(SAMPLE_RATE)

        wav_bytes = float32_to_wav_bytes(audio, SAMPLE_RATE)
        keywords = load_active_keywords(self.base_keywords, self.keywords_watcher)
        replacements = load_active_replacements(self.cleaner_cfg, self.replace_watcher)

        try:
            raw_text = self.backend.transcribe_wav(wav_bytes, keywords)
        except Exception as exc:
            _LOGGER.error("Transcription failed: %s", exc)
            return ""

        clean_text = clean_transcript(raw_text, self.cleaner_cfg, replacements)
        elapsed = time.monotonic() - t0
        rtfx = raw_sec / elapsed if elapsed > 0 else 0.0

        if clean_text != raw_text:
            _LOGGER.info(
                "Transcribed %.2fs (trimmed %.2fs) in %.2fs (RTFx=%.2f, mode=%s, quant=%s): raw=%r -> clean=%r",
                raw_sec,
                proc_sec,
                elapsed,
                rtfx,
                self.backend.transcript_mode,
                self.backend.quantization,
                raw_text,
                clean_text,
            )
        else:
            _LOGGER.info(
                "Transcribed %.2fs (trimmed %.2fs) in %.2fs (RTFx=%.2f, mode=%s, quant=%s): %r",
                raw_sec,
                proc_sec,
                elapsed,
                rtfx,
                self.backend.transcript_mode,
                self.backend.quantization,
                clean_text,
            )
        return clean_text


async def main() -> None:
    opts = load_options()
    level = logging.DEBUG if opts.get("debug") else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    for noisy in ("httpcore", "httpcore2", "httpx", "httpx2", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    quant = str(opts.get("quantization", "q4_k")).lower()
    transcript_mode = str(opts.get("transcript_mode", "intended")).lower()
    if transcript_mode not in ("intended", "verbatim"):
        transcript_mode = "intended"
    threads = max(1, min(16, int(opts.get("threads", 2))))
    trim_silence = bool(opts.get("trim_silence", True))
    focus_mode = bool(opts.get("focus_mode", False))

    base_keywords = [
        k for k in (opts.get("keywords") or []) if isinstance(k, str) and k.strip()
    ]
    cleaner_cfg = build_text_cleaner_config(opts)
    keywords_watcher = HotReloadFileList(KEYWORDS_FILE)
    replace_watcher = HotReloadFileList(REPLACE_FILE)

    model_path = await asyncio.to_thread(ensure_model, DATA_DIR, quant)
    focus_voice_path: Path | None = None
    if focus_mode:
        focus_voice_path = await asyncio.to_thread(prepare_focus_voice, model_path, DATA_DIR)

    backend = SpeechCppBackend(
        model_path=model_path,
        quantization=quant,
        transcript_mode=transcript_mode,
        threads=threads,
        focus_voice_path=focus_voice_path,
    )
    await asyncio.to_thread(backend.start)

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
                version="0.1.0",
                models=[
                    AsrModel(
                        name=f"haas-ja-v1.5-{quant}",
                        description=f"Haas-ja-v1.5 ({quant.upper()}, {transcript_mode})",
                        attribution=Attribution(
                            name="Third Intelligence",
                            url="https://huggingface.co/third-intelligence/Haas-ja-v1.5",
                        ),
                        installed=True,
                        languages=["ja"],
                        version="1.5",
                    )
                ],
            )
        ]
    )

    server = AsyncServer.from_uri(f"tcp://0.0.0.0:{WYOMING_PORT}")
    _LOGGER.info("Ready on tcp://0.0.0.0:%d", WYOMING_PORT)

    discovery_task = asyncio.create_task(register_supervisor_discovery(WYOMING_PORT))
    run_task = asyncio.create_task(
        server.run(
            partial(
                HaasSttEventHandler,
                wyoming_info,
                backend,
                cleaner_cfg,
                base_keywords,
                keywords_watcher,
                replace_watcher,
                trim_silence,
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
        await asyncio.to_thread(backend.stop)


if __name__ == "__main__":
    asyncio.run(main())
