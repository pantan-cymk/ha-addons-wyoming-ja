"""Wyoming Protocol STT server for Third Intelligence Haas-ja-v1.5 via speech.cpp.

Features:
- Runs speech.cpp (`speech serve`) as a managed local subprocess (CPU / ggml)
- Supports quantization selection (q4_k, q5_k, q6_k, q8_0, f16) from sakasegawa/Haas-ja-v1.5-GGUF
- Supports Haas-ja-v1.5 output styles: `intended` (filler/restart removal) and `verbatim`
- Supports Focus Mode (speaker conditioning) via /share/haas-stt/speaker.wav or speaker.gguf
- Supports custom vocabulary (`keywords` option + hot-reloaded /share/stt-dic/keywords.txt
  with fallback to /share/haas-stt/keywords.txt)
- Adaptive silence trimming (with silent-clip skip) + Kanaria-compatible Japanese text cleansing:
  * NFKC -> SudachiPy (POS filler removal + conservative reading-based auto-fix)
  * Layer 2: Leading filler rules (supplementary YAML list, disabled by default)
  * Layer 1: Mechanical normalization (punctuation/whitespace cleanup)
  * Layer 3: Phrase replacement dictionary (YAML list + hot-reloaded /share/stt-dic/replace.tsv
    with fallback to /share/haas-stt/replace.tsv)
- Optional fail-open JSONL transcript logging (/share/haas-stt/transcripts.jsonl)
  with 1-generation size rotation, written after sending the Wyoming Transcript event.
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
from datetime import datetime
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

ADDON_VERSION = "0.3.0"
OPTIONS_PATH = Path("/data/options.json")
DATA_DIR = Path("/data")

SHARED_DIC_DIR = Path("/share/stt-dic")
LEGACY_SHARE_DIR = Path("/share/haas-stt")
LEGACY_KANARIA_SHARE_DIR = Path("/share/kanaria-stt")

KEYWORDS_CANDIDATES = (
    SHARED_DIC_DIR / "keywords.txt",
    LEGACY_SHARE_DIR / "keywords.txt",
)
HOTWORDS_CANDIDATES = (
    SHARED_DIC_DIR / "hotwords.txt",
    LEGACY_KANARIA_SHARE_DIR / "hotwords.txt",
)
REPLACE_CANDIDATES = (
    SHARED_DIC_DIR / "replace.tsv",
    LEGACY_SHARE_DIR / "replace.tsv",
)
SPEAKER_GGUF_FILE = LEGACY_SHARE_DIR / "speaker.gguf"
SPEAKER_WAV_FILE = LEGACY_SHARE_DIR / "speaker.wav"
TRANSCRIPTS_LOG_PATH = LEGACY_SHARE_DIR / "transcripts.jsonl"

WYOMING_PORT = 10300
SPEECH_HOST = "127.0.0.1"
SPEECH_PORT = 18080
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
    "おっ、",
    "あっ、",
    "お、",
    "あ、",
    "え、",
    "あの、",
]

# Greetings & command interjections that must NEVER be stripped by Sudachi filler removal
_SUDACHI_PROTECTED_TOKENS = frozenset({
    "おはよう",
    "おはようございます",
    "おやすみ",
    "おやすみなさい",
    "こんにちは",
    "こんばんは",
    "ありがとう",
    "ありがとうございます",
    "はい",
    "いいえ",
    "うん",
    "ううん",
    "どうぞ",
    "すみません",
    "ごめんなさい",
    "ストップ",
    "キャンセル",
    "スキップ",
    "スヌーズ",
    "ポーズ",
    "おっと",
})

# Short hesitation interjections sometimes tagged as (感動詞, 一般) instead of (感動詞, フィラー)
_SUDACHI_HESITATION_INTERJECTIONS = frozenset({
    "あっ",
    "あー",
    "あぁ",
    "ああ",
    "おっ",
    "おー",
    "えっ",
    "えー",
    "えぇ",
    "えーと",
    "えっと",
    "えーっと",
    "あのー",
    "あのう",
    "うーん",
    "うーんと",
    "んー",
    "んっ",
    "ん",
})

# Layer-1 punctuation/symbols to strip (exact match with wyoming-kanaria-stt; preserves ー, -, decimal dots)
_RE_PUNCT_STRIP = re.compile(r"[。、，？！?!…・「」『』【】（）()\[\]\"'`]+")
_RE_NON_DECIMAL_DOT = re.compile(r"(?<!\d)\.(?!\d)|(?<=\d)\.(?!\d)|(?<!\d)\.(?=\d)")
_RE_NON_NUM_COMMA = re.compile(r"(?<!\d),(?!\d)|(?<=\d),(?!\d)|(?<!\d),(?=\d)")
_RE_SPACE_AROUND_JP = re.compile(r"(?<=[^\x00-\x7F])\s+|\s+(?=[^\x00-\x7F])")
_RE_MULTI_SPACE = re.compile(r"\s+")
_RE_PURE_KATAKANA = re.compile(r"^[ァ-ヶー]+$")
_RE_HOTWORD_SCORE = re.compile(r"^(.*?)(?:\s*:?\s*([+-]?\d+(?:\.\d+)?))?\s*$")


@dataclass(frozen=True)
class ReplacementRule:
    raw: str
    src: str
    dst: str
    regex: re.Pattern | None = None


@dataclass(frozen=True)
class TextCleanerConfig:
    normalize_text: bool
    sudachi_filler: bool
    sudachi_reading_fix: bool
    sudachi_fuzzy_fix: bool
    strip_leading_fillers: bool
    unconditional_fillers: tuple[str, ...]
    pause_fillers: tuple[str, ...]
    base_replacements: tuple[ReplacementRule, ...]


def resolve_first_existing(candidates: tuple[Path, ...]) -> Path | None:
    """Return the first existing file path from candidates (shared path first, legacy fallback)."""
    for candidate in candidates:
        try:
            if candidate.exists() and candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _file_sig(candidates: tuple[Path, ...]) -> tuple[Path | None, tuple[str, int, int] | None]:
    active = resolve_first_existing(candidates)
    if active is None:
        return None, None
    try:
        st = active.stat()
        return active, (str(active), st.st_mtime_ns, st.st_size)
    except OSError:
        return None, None


def load_options() -> dict[str, Any]:
    defaults: dict[str, Any] = {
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
    if OPTIONS_PATH.exists():
        try:
            loaded = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update(loaded)
        except Exception as exc:
            _LOGGER.warning("Failed to parse %s: %s", OPTIONS_PATH, exc)
    return defaults


# ------------------------------------------------------------------------------
# Post-STT Japanese text cleaner (synchronized with wyoming-kanaria-stt v0.5.0)
# ------------------------------------------------------------------------------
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
        if not pattern_str:
            return None
        try:
            compiled = re.compile(pattern_str)
            return ReplacementRule(raw=line, src=pattern_str, dst=dst, regex=compiled)
        except re.error as err:
            _LOGGER.warning("Invalid regex in replacement %r: %s", raw_entry, err)
            return None

    return ReplacementRule(raw=line, src=src, dst=dst, regex=None)


def _hiragana_to_katakana(text: str) -> str:
    chars = []
    for ch in text:
        code = ord(ch)
        if 0x3041 <= code <= 0x3096:
            chars.append(chr(code + 0x60))
        else:
            chars.append(ch)
    return "".join(chars)


def _normalize_reading_key(reading: str) -> str:
    """Normalize a Katakana reading for conservative exact-match lookup."""
    kata = _hiragana_to_katakana(unicodedata.normalize("NFKC", reading)).strip()
    kata = kata.replace("ー", "").replace(" ", "").replace("\u3000", "")
    return kata


def _parse_hotword_phrases(raw_path: Path) -> list[str]:
    if not raw_path.exists():
        return []
    phrases: list[str] = []
    seen: set[str] = set()
    try:
        for raw_line in raw_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = _RE_HOTWORD_SCORE.match(line)
            phrase = (m.group(1) if m else line).strip().rstrip(":").strip()
            compact = "".join(phrase.split())
            if compact and compact not in seen:
                seen.add(compact)
                phrases.append(compact)
    except Exception as err:
        _LOGGER.warning("Failed to read hotwords from %s: %s", raw_path, err)
    return phrases


def _parse_keyword_entries(raw_lines: list[str]) -> list[tuple[str, list[str]]]:
    """Parse Haas-style 'written=reading1,reading2' lines into (written, [readings])."""
    entries: list[tuple[str, list[str]]] = []
    for raw_line in raw_lines:
        line = str(raw_line).strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            written, readings_part = line.split("=", 1)
            written = written.strip()
            readings = [
                r.strip()
                for r in re.split(r"[,、]", readings_part)
                if r.strip()
            ]
        else:
            written = line
            readings = []
        if written:
            entries.append((written, readings))
    return entries


class HotReloadFileList:
    """Watches an external text file (shared path first, legacy fallback) and reloads on change."""

    def __init__(self, candidates: tuple[Path, ...] | Path) -> None:
        if isinstance(candidates, Path):
            self.candidates: tuple[Path, ...] = (candidates,)
        else:
            self.candidates = tuple(candidates)
        self._sig: tuple[str, int, int] | None = None
        self._active_path: Path | None = None
        self._lines: list[str] = []

    @property
    def active_path(self) -> Path | None:
        return self._active_path

    def get_lines(self) -> list[str]:
        active, sig = _file_sig(self.candidates)
        if active is None or sig is None:
            if self._sig is not None:
                _LOGGER.info("Dictionary file removed (%s)", self._active_path)
                self._sig = None
                self._active_path = None
                self._lines = []
            return []

        if sig != self._sig:
            lines: list[str] = []
            try:
                for raw in active.read_text(encoding="utf-8").splitlines():
                    s = raw.strip()
                    if s and not s.startswith("#"):
                        lines.append(s)
                self._sig = sig
                self._active_path = active
                self._lines = lines
                _LOGGER.info("Loaded %d entries from %s", len(lines), active)
            except OSError as exc:
                _LOGGER.warning("Failed reading %s: %s", active, exc)
        return self._lines


class HotReloadReplaceRules:
    """Watches /share/stt-dic/replace.tsv (with legacy fallback) and reloads automatically."""

    def __init__(self, candidates: tuple[Path, ...] | Path) -> None:
        if isinstance(candidates, Path):
            self.candidates: tuple[Path, ...] = (candidates,)
        else:
            self.candidates = tuple(candidates)
        self._sig: tuple[str, int, int] | None = None
        self._active_path: Path | None = None
        self._rules: tuple[ReplacementRule, ...] = ()

    @property
    def active_path(self) -> Path | None:
        return self._active_path

    def get_rules(self) -> tuple[ReplacementRule, ...]:
        active, sig = _file_sig(self.candidates)
        if active is None or sig is None:
            if self._sig is not None:
                _LOGGER.info("Replacement dictionary removed (%s)", self._active_path)
                self._sig = None
                self._active_path = None
                self._rules = ()
            return ()

        if sig != self._sig:
            parsed_rules: list[ReplacementRule] = []
            try:
                for line in active.read_text(encoding="utf-8").splitlines():
                    rule = parse_replacement_entry(line)
                    if rule is not None:
                        parsed_rules.append(rule)
                self._sig = sig
                self._active_path = active
                self._rules = tuple(parsed_rules)
                _LOGGER.info(
                    "Loaded %d replacement rules from %s",
                    len(self._rules),
                    active,
                )
            except OSError as err:
                _LOGGER.warning("Failed to read %s: %s", active, err)
        return self._rules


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


_SMALL_KANA = frozenset("ァィゥェォャュョヮヵヶ")
_FUZZY_MIN_MORAE = 5
_FUZZY_SKIP_EDGE_POS = frozenset({"助詞", "助動詞", "補助記号", "記号", "空白", "接続詞"})
_RE_ENTITY_ID_LIKE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_RE_PURE_DIGITS_OR_PUNCT = re.compile(r"^[0-9０-９\W_]+$")
HA_ENTITIES_CACHE_PATH = DATA_DIR / "ha_entities_cache.json"
HA_WS_URL = "ws://supervisor/core/websocket"

try:
    from rapidfuzz.distance import Levenshtein as _rf_levenshtein
except Exception:
    _rf_levenshtein = None


def _count_morae(katakana: str) -> int:
    """Count Japanese morae in a normalized Katakana string (small kana do not add a mora)."""
    return sum(1 for ch in katakana if ch not in _SMALL_KANA)


def _is_edit_distance_1(a: str, b: str) -> bool:
    """Fast check whether Levenshtein distance between a and b is exactly 1."""
    if a == b:
        return False
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if _rf_levenshtein is not None:
        return _rf_levenshtein.distance(a, b, score_cutoff=1) == 1
    if la == lb:
        diffs = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                diffs += 1
                if diffs > 1:
                    return False
        return diffs == 1
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            j += 1
    return True


def _clean_ha_phrase(raw: object) -> str | None:
    """Normalize and filter a Home Assistant entity/area name or alias for STT dictionaries."""
    if not isinstance(raw, str):
        return None
    s = unicodedata.normalize("NFKC", raw).strip()
    s = _RE_MULTI_SPACE.sub(" ", s)
    if len(s) < 2 or len(s) > 24:
        return None
    if _RE_ENTITY_ID_LIKE.match(s) or _RE_PURE_DIGITS_OR_PUNCT.match(s):
        return None
    return s


class HaAuthInvalidError(RuntimeError):
    """Raised when Supervisor WebSocket authentication is rejected (auth_invalid)."""


class HaEntitySyncManager:
    """Syncs Assist-exposed entity names, aliases, and area names via Supervisor WebSocket API.

    Design guarantees:
    - Strictly Fail-open: never blocks startup or transcription if HA Core is unavailable.
    - Persists last synced terms to /data/ha_entities_cache.json for cold-boot availability.
    - Tracks an integer version counter so Sudachi / Haas keywords detect updates in O(1).
    """

    def __init__(
        self,
        enabled: bool,
        max_terms: int = 80,
        interval_min: int = 30,
        cache_path: Path = HA_ENTITIES_CACHE_PATH,
        ws_url: str = HA_WS_URL,
    ) -> None:
        self.enabled = enabled
        self.max_terms = max(1, int(max_terms))
        self.interval_sec = max(60, int(interval_min) * 60)
        self.cache_path = cache_path
        self.ws_url = ws_url
        self._lock = threading.Lock()
        self._terms: tuple[str, ...] = ()
        self._version: int = 0
        self._auth_failed: bool = False

        if self.enabled:
            self._load_cache()

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def get_terms(self) -> tuple[str, ...]:
        if not self.enabled:
            return ()
        with self._lock:
            return self._terms

    def _load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
            raw_terms = payload.get("terms") if isinstance(payload, dict) else None
            if isinstance(raw_terms, list):
                cleaned: list[str] = []
                seen: set[str] = set()
                for item in raw_terms:
                    p = _clean_ha_phrase(item)
                    if p and p not in seen:
                        seen.add(p)
                        cleaned.append(p)
                        if len(cleaned) >= self.max_terms:
                            break
                if cleaned:
                    with self._lock:
                        self._terms = tuple(cleaned)
                        self._version += 1
                    _LOGGER.info(
                        "Loaded %d cached Home Assistant Assist terms from %s",
                        len(cleaned),
                        self.cache_path,
                    )
        except Exception as err:
            _LOGGER.warning("Failed to load HA entities cache %s: %s", self.cache_path, err)

    def _save_cache(self, terms: tuple[str, ...]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_path.with_suffix(".json.tmp")
            payload = {
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "terms": list(terms),
            }
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, self.cache_path)
        except OSError as err:
            _LOGGER.warning("Failed to save HA entities cache %s: %s", self.cache_path, err)

    def _set_terms(self, terms: list[str]) -> bool:
        new_tuple = tuple(terms[: self.max_terms])
        with self._lock:
            if new_tuple == self._terms:
                return False
            self._terms = new_tuple
            self._version += 1
        self._save_cache(new_tuple)
        return True

    @staticmethod
    async def _ws_call(ws, req_id: int, payload: dict) -> object:
        msg = dict(payload)
        msg["id"] = req_id
        await ws.send(json.dumps(msg))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            data = json.loads(raw)
            if not isinstance(data, dict):
                continue
            if data.get("type") == "result" and data.get("id") == req_id:
                if not data.get("success", False):
                    err_info = data.get("error") or {}
                    raise RuntimeError(
                        f"HA WS command {payload.get('type')} failed: {err_info}"
                    )
                return data.get("result")

    async def fetch_exposed_terms(self, token: str) -> list[str]:
        import websockets

        async with websockets.connect(
            self.ws_url,
            open_timeout=10,
            close_timeout=5,
            max_size=16 * 1024 * 1024,
        ) as ws:
            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            if first.get("type") == "auth_required":
                await ws.send(json.dumps({"type": "auth", "access_token": token}))
                auth_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            else:
                auth_resp = first

            if auth_resp.get("type") == "auth_invalid":
                raise HaAuthInvalidError(str(auth_resp.get("message", "auth_invalid")))
            if auth_resp.get("type") != "auth_ok":
                raise RuntimeError(f"Unexpected HA WS auth response: {auth_resp}")

            req_id = 1
            exposed_ids: list[str] = []
            try:
                expose_res = await self._ws_call(
                    ws, req_id, {"type": "homeassistant/expose_entity/list"}
                )
                req_id += 1
                exposed_map = (
                    expose_res.get("exposed_entities", {})
                    if isinstance(expose_res, dict)
                    else {}
                )
                if isinstance(exposed_map, dict):
                    for eid, assistants in exposed_map.items():
                        if isinstance(assistants, dict) and assistants.get("conversation") is True:
                            exposed_ids.append(str(eid))
            except Exception as err:
                _LOGGER.debug("homeassistant/expose_entity/list unavailable (%s)", err)

            area_terms: list[str] = []
            try:
                areas_res = await self._ws_call(
                    ws, req_id, {"type": "config/area_registry/list"}
                )
                req_id += 1
                if isinstance(areas_res, list):
                    for area in areas_res:
                        if not isinstance(area, dict):
                            continue
                        for candidate in [area.get("name"), *(area.get("aliases") or [])]:
                            p = _clean_ha_phrase(candidate)
                            if p:
                                area_terms.append(p)
            except Exception as err:
                _LOGGER.debug("config/area_registry/list unavailable (%s)", err)

            primary_entity_terms: list[str] = []
            fallback_entity_terms: list[str] = []
            missing_name_ids: set[str] = set()

            if exposed_ids:
                entries_res = None
                try:
                    entries_res = await self._ws_call(
                        ws,
                        req_id,
                        {
                            "type": "config/entity_registry/get_entries",
                            "entity_ids": exposed_ids,
                        },
                    )
                    req_id += 1
                except Exception as err:
                    _LOGGER.debug("config/entity_registry/get_entries failed (%s)", err)

                if isinstance(entries_res, dict):
                    for eid in exposed_ids:
                        entry = entries_res.get(eid)
                        if not isinstance(entry, dict):
                            missing_name_ids.add(eid)
                            continue
                        has_any_name = False
                        for alias in entry.get("aliases") or []:
                            p = _clean_ha_phrase(alias)
                            if p:
                                primary_entity_terms.append(p)
                        custom_name = _clean_ha_phrase(entry.get("name"))
                        if custom_name:
                            primary_entity_terms.append(custom_name)
                            has_any_name = True
                        else:
                            orig_name = _clean_ha_phrase(entry.get("original_name"))
                            if orig_name:
                                fallback_entity_terms.append(orig_name)
                                has_any_name = True
                        if not has_any_name:
                            missing_name_ids.add(eid)
                else:
                    missing_name_ids.update(exposed_ids)

            if missing_name_ids:
                try:
                    states_res = await self._ws_call(ws, req_id, {"type": "get_states"})
                    req_id += 1
                    if isinstance(states_res, list):
                        for st in states_res:
                            if not isinstance(st, dict):
                                continue
                            eid = st.get("entity_id")
                            if eid in missing_name_ids:
                                attrs = st.get("attributes")
                                if isinstance(attrs, dict):
                                    fn = _clean_ha_phrase(attrs.get("friendly_name"))
                                    if fn:
                                        fallback_entity_terms.append(fn)
                except Exception as err:
                    _LOGGER.debug("get_states fallback failed (%s)", err)

            merged: list[str] = []
            seen: set[str] = set()
            for bucket in (primary_entity_terms, area_terms, fallback_entity_terms):
                for phrase in bucket:
                    if phrase not in seen:
                        seen.add(phrase)
                        merged.append(phrase)
                        if len(merged) >= self.max_terms:
                            return merged
            return merged

    async def sync_once(self) -> tuple[bool, bool]:
        """Attempt one sync. Returns (succeeded, changed)."""
        if not self.enabled or self._auth_failed:
            return False, False
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            _LOGGER.debug("SUPERVISOR_TOKEN not set; skipping HA entity sync")
            return False, False
        try:
            terms = await self.fetch_exposed_terms(token)
        except HaAuthInvalidError as err:
            self._auth_failed = True
            _LOGGER.warning(
                "Home Assistant API authentication failed (%s). "
                "Rebuild or reinstall this add-on so Supervisor grants homeassistant_api permission; "
                "continuing with manual dictionaries only.",
                err,
            )
            return False, False
        except ImportError:
            self._auth_failed = True
            _LOGGER.warning(
                "websockets library not installed; disabling HA entity auto-sync."
            )
            return False, False
        except Exception as err:
            _LOGGER.warning("Home Assistant entity sync failed (will retry): %s", err)
            return False, False

        changed = self._set_terms(terms)
        if changed:
            _LOGGER.info(
                "Synced %d Assist-exposed terms from Home Assistant (max=%d)",
                len(self._terms),
                self.max_terms,
            )
        else:
            _LOGGER.debug(
                "Home Assistant Assist terms unchanged (%d terms)",
                len(self._terms),
            )
        return True, changed

    async def run_loop(self, on_change=None) -> None:
        """Background sync loop with cold-boot retry backoff."""
        if not self.enabled:
            return
        if not os.environ.get("SUPERVISOR_TOKEN"):
            _LOGGER.debug("SUPERVISOR_TOKEN not set; HA entity sync loop disabled")
            return

        await asyncio.sleep(3.0)
        retry_delays = (15, 30, 60)
        attempt = 0
        synced_once = False

        while not self._auth_failed:
            ok, changed = await self.sync_once()
            if ok:
                synced_once = True
                attempt = 0
                if changed and on_change is not None:
                    try:
                        on_change(self.get_terms())
                    except Exception as err:
                        _LOGGER.debug("on_change callback failed: %s", err)
                await asyncio.sleep(self.interval_sec)
            elif self._auth_failed:
                return
            else:
                if not synced_once:
                    delay = retry_delays[min(attempt, len(retry_delays) - 1)]
                    attempt += 1
                    await asyncio.sleep(delay)
                else:
                    await asyncio.sleep(self.interval_sec)


class SudachiPostProcessor:
    """Lightweight SudachiPy (small) morphological filler remover & conservative reading/fuzzy fixer."""

    def __init__(
        self,
        enable_filler: bool,
        enable_reading_fix: bool,
        enable_fuzzy_fix: bool = True,
        hotwords_candidates: tuple[Path, ...] = HOTWORDS_CANDIDATES,
        keywords_candidates: tuple[Path, ...] = KEYWORDS_CANDIDATES,
        extra_keywords: tuple[str, ...] = (),
        prefer_keywords: bool = False,
        ha_sync: HaEntitySyncManager | None = None,
    ) -> None:
        self.enable_filler = enable_filler
        self.enable_reading_fix = enable_reading_fix
        self.enable_fuzzy_fix = enable_fuzzy_fix and enable_reading_fix
        self.hotwords_candidates = tuple(hotwords_candidates)
        self.keywords_candidates = tuple(keywords_candidates)
        self.extra_keywords = tuple(extra_keywords)
        self.prefer_keywords = prefer_keywords
        self.ha_sync = ha_sync
        self.available = False
        self._tokenizer = None
        self._split_mode = None
        self._lock = threading.Lock()
        self._sources_sig: tuple | None = None
        self._reading_map: dict[str, str] = {}
        self._fuzzy_entries: tuple[tuple[str, str], ...] = ()

        if not (enable_filler or enable_reading_fix):
            return

        t0 = time.monotonic()
        try:
            import sudachipy

            dict_obj = sudachipy.Dictionary(dict="small")
            if hasattr(dict_obj, "tokenizer"):
                self._tokenizer = dict_obj.tokenizer()
            else:
                self._tokenizer = dict_obj.create()

            if hasattr(sudachipy, "SplitMode"):
                self._split_mode = sudachipy.SplitMode.C
            elif hasattr(sudachipy, "Tokenizer") and hasattr(sudachipy.Tokenizer, "SplitMode"):
                self._split_mode = sudachipy.Tokenizer.SplitMode.C
            else:
                self._split_mode = None

            self.available = True
            if self.enable_reading_fix:
                self._refresh_reading_map_locked()
            _LOGGER.info(
                "SudachiPy (small) ready in %.0fms (filler=%s, reading_fix=%s, fuzzy_fix=%s, "
                "reading_targets=%d, fuzzy_targets=%d, rapidfuzz=%s)",
                (time.monotonic() - t0) * 1000.0,
                self.enable_filler,
                self.enable_reading_fix,
                self.enable_fuzzy_fix,
                len(self._reading_map),
                len(self._fuzzy_entries),
                _rf_levenshtein is not None,
            )
        except Exception as err:
            _LOGGER.warning(
                "SudachiPy unavailable (%s); continuing with rule-based cleansing only.",
                err,
            )
            self.available = False

    @property
    def reading_target_count(self) -> int:
        with self._lock:
            return len(self._reading_map)

    @property
    def fuzzy_target_count(self) -> int:
        with self._lock:
            return len(self._fuzzy_entries)

    def refresh(self) -> None:
        """Force a thread-safe check/reload of reading targets (e.g. after HA entity sync)."""
        if not (self.available and self.enable_reading_fix):
            return
        with self._lock:
            self._refresh_reading_map_locked()

    def _tokenize_locked(self, text: str):
        assert self._tokenizer is not None
        if self._split_mode is not None:
            return self._tokenizer.tokenize(text, self._split_mode)
        return self._tokenizer.tokenize(text)

    def _morpheme_reading(self, m) -> str:
        reading = ""
        try:
            reading = m.reading_form() or ""
        except Exception:
            reading = ""
        if not reading or reading == "*":
            reading = _hiragana_to_katakana(m.surface())
        return reading

    def phrase_to_reading(self, phrase: str) -> str:
        """Return pure Katakana reading for a phrase (preserving ー), or '' if unavailable."""
        if not phrase:
            return ""
        if not self.available:
            kata = _hiragana_to_katakana(unicodedata.normalize("NFKC", phrase)).strip()
            return kata if _RE_PURE_KATAKANA.match(kata) else ""
        with self._lock:
            morphemes = self._tokenize_locked(phrase)
            raw = "".join(self._morpheme_reading(m) for m in morphemes)
        kata = _hiragana_to_katakana(unicodedata.normalize("NFKC", raw)).replace(" ", "").replace("\u3000", "")
        return kata if _RE_PURE_KATAKANA.match(kata) else ""

    def _register_phrase_locked(self, new_map: dict[str, str], phrase: str) -> None:
        morphemes = self._tokenize_locked(phrase)
        raw_reading = "".join(self._morpheme_reading(m) for m in morphemes)
        key = _normalize_reading_key(raw_reading)
        if len(key) >= 3 and _RE_PURE_KATAKANA.match(key):
            new_map.setdefault(key, phrase)

    def _register_keyword_entries_locked(
        self,
        new_map: dict[str, str],
        entries: list[tuple[str, list[str]]],
    ) -> None:
        for written, explicit_readings in entries:
            for r in explicit_readings:
                key = _normalize_reading_key(r)
                if len(key) >= 3 and _RE_PURE_KATAKANA.match(key):
                    new_map.setdefault(key, written)
            self._register_phrase_locked(new_map, written)

    def _refresh_reading_map_locked(self) -> None:
        if not (self.available and self.enable_reading_fix):
            return

        hw_path, hw_sig = _file_sig(self.hotwords_candidates)
        kw_path, kw_sig = _file_sig(self.keywords_candidates)
        ha_ver = self.ha_sync.version if self.ha_sync is not None else -1
        combined_sig = (hw_sig, kw_sig, self.extra_keywords, ha_ver)

        if combined_sig == self._sources_sig:
            return

        hw_phrases = _parse_hotword_phrases(hw_path) if hw_path is not None else []
        kw_file_lines: list[str] = []
        if kw_path is not None:
            try:
                kw_file_lines = kw_path.read_text(encoding="utf-8").splitlines()
            except OSError as err:
                _LOGGER.warning("Failed to read keywords from %s: %s", kw_path, err)
        kw_entries = _parse_keyword_entries(list(self.extra_keywords) + kw_file_lines)
        ha_terms = self.ha_sync.get_terms() if self.ha_sync is not None else ()

        new_map: dict[str, str] = {}
        if self.prefer_keywords:
            self._register_keyword_entries_locked(new_map, kw_entries)
            for phrase in hw_phrases:
                self._register_phrase_locked(new_map, phrase)
        else:
            for phrase in hw_phrases:
                self._register_phrase_locked(new_map, phrase)
            self._register_keyword_entries_locked(new_map, kw_entries)

        for phrase in ha_terms:
            self._register_phrase_locked(new_map, phrase)

        fuzzy_entries = tuple(
            (key, canonical)
            for key, canonical in new_map.items()
            if _count_morae(key) >= _FUZZY_MIN_MORAE
        )

        self._sources_sig = combined_sig
        self._reading_map = new_map
        self._fuzzy_entries = fuzzy_entries
        _LOGGER.debug(
            "Sudachi reading-fix table loaded (%d exact, %d fuzzy; hotwords=%s, keywords=%s, ha_terms=%d)",
            len(self._reading_map),
            len(self._fuzzy_entries),
            hw_path,
            kw_path,
            len(ha_terms),
        )

    @staticmethod
    def _is_filler_morpheme(surface: str, normalized: str, pos: tuple[str, ...]) -> bool:
        if not pos:
            return False
        if surface in _SUDACHI_PROTECTED_TOKENS or normalized in _SUDACHI_PROTECTED_TOKENS:
            return False

        pos0 = pos[0] if len(pos) > 0 else ""
        pos1 = pos[1] if len(pos) > 1 else ""

        if pos0 == "感動詞" and pos1 == "フィラー":
            return True

        if pos0 == "感動詞" and (
            surface in _SUDACHI_HESITATION_INTERJECTIONS
            or normalized in _SUDACHI_HESITATION_INTERJECTIONS
        ):
            return True

        return False

    def _fuzzy_lookup_locked(self, key: str) -> str | None:
        """Guarded 1-mora Levenshtein lookup (>= 5 morae, unique match only)."""
        if not self.enable_fuzzy_fix or not self._fuzzy_entries:
            return None
        if key in self._reading_map or not _RE_PURE_KATAKANA.match(key):
            return None
        if _count_morae(key) < _FUZZY_MIN_MORAE:
            return None

        klen = len(key)
        matched_canonical: str | None = None
        for target_key, canonical in self._fuzzy_entries:
            if abs(len(target_key) - klen) > 1:
                continue
            if _is_edit_distance_1(key, target_key):
                if matched_canonical is not None and matched_canonical != canonical:
                    return None
                matched_canonical = canonical
        return matched_canonical

    def process(self, text: str) -> str:
        if not text or not self.available:
            return text

        t0 = time.monotonic()
        with self._lock:
            if self.enable_reading_fix:
                self._refresh_reading_map_locked()

            morphemes = list(self._tokenize_locked(text))
            if not morphemes:
                return text

            dropped_fillers: list[str] = []
            kept: list[tuple[str, str, tuple[str, ...]]] = []

            if self.enable_filler:
                just_dropped = False
                for m in morphemes:
                    surf = m.surface()
                    norm = m.normalized_form() if hasattr(m, "normalized_form") else surf
                    pos = tuple(m.part_of_speech())
                    if self._is_filler_morpheme(surf, norm, pos):
                        dropped_fillers.append(surf)
                        just_dropped = True
                        continue
                    if just_dropped and surf in ("ー", "、", ",", "…", " ", "\u3000"):
                        continue
                    just_dropped = False
                    kept.append((surf, self._morpheme_reading(m), pos))
            else:
                for m in morphemes:
                    kept.append((m.surface(), self._morpheme_reading(m), tuple(m.part_of_speech())))

            reading_fixes: list[str] = []
            fuzzy_fixes: list[str] = []
            if self.enable_reading_fix and self._reading_map and kept:
                out_surfaces: list[str] = []
                n = len(kept)
                i = 0
                while i < n:
                    surf_i, _, pos_i = kept[i]
                    pos0 = pos_i[0] if pos_i else ""
                    matched_span = 0
                    replacement_word = ""

                    if pos0 not in _FUZZY_SKIP_EDGE_POS:
                        max_span = min(4, n - i)
                        exact_found = False

                        # Pass 1: Exact Katakana reading match (all spans before any fuzzy attempt)
                        for span in range(max_span, 0, -1):
                            last_pos0 = kept[i + span - 1][2][0] if kept[i + span - 1][2] else ""
                            if span > 1 and last_pos0 in ("補助記号", "記号", "空白"):
                                continue
                            span_surf = "".join(kept[k][0] for k in range(i, i + span))
                            span_read = "".join(kept[k][1] for k in range(i, i + span))
                            key = _normalize_reading_key(span_read)
                            if len(key) >= 3 and key in self._reading_map:
                                exact_found = True
                                canonical = self._reading_map[key]
                                matched_span = span
                                if span_surf != canonical:
                                    replacement_word = canonical
                                    reading_fixes.append(f"{span_surf}->{canonical}")
                                else:
                                    replacement_word = span_surf
                                break

                        # Pass 2: Guarded 1-mora fuzzy match (>= 5 morae, unique hit, no edge particles)
                        if not exact_found and self.enable_fuzzy_fix and self._fuzzy_entries:
                            for span in range(max_span, 0, -1):
                                last_pos0 = kept[i + span - 1][2][0] if kept[i + span - 1][2] else ""
                                if last_pos0 in _FUZZY_SKIP_EDGE_POS:
                                    continue
                                span_surf = "".join(kept[k][0] for k in range(i, i + span))
                                span_read = "".join(kept[k][1] for k in range(i, i + span))
                                key = _normalize_reading_key(span_read)
                                canonical = self._fuzzy_lookup_locked(key)
                                if canonical is not None and span_surf != canonical:
                                    matched_span = span
                                    replacement_word = canonical
                                    fuzzy_fixes.append(f"{span_surf}~>{canonical}")
                                    break

                    if matched_span > 0:
                        out_surfaces.append(replacement_word)
                        i += matched_span
                    else:
                        out_surfaces.append(surf_i)
                        i += 1
                result = "".join(out_surfaces)
            else:
                result = "".join(item[0] for item in kept)

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if dropped_fillers or reading_fixes or fuzzy_fixes:
            _LOGGER.debug(
                "Sudachi post-process in %.2fms: dropped_fillers=%s, reading_fixes=%s, fuzzy_fixes=%s",
                elapsed_ms,
                dropped_fillers,
                reading_fixes,
                fuzzy_fixes,
            )
        return result


def build_text_cleaner_config(opts: dict[str, Any]) -> TextCleanerConfig:
    """Build normalized filler lists and base replacement rules from add-on options."""
    normalize_text = bool(opts.get("normalize_text", True))
    sudachi_filler = bool(opts.get("sudachi_filler", True))
    sudachi_reading_fix = bool(opts.get("sudachi_reading_fix", True))
    sudachi_fuzzy_fix = bool(opts.get("sudachi_fuzzy_fix", True))
    strip_leading_fillers = bool(opts.get("strip_leading_fillers", False))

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

    return TextCleanerConfig(
        normalize_text=normalize_text,
        sudachi_filler=sudachi_filler,
        sudachi_reading_fix=sudachi_reading_fix,
        sudachi_fuzzy_fix=sudachi_fuzzy_fix,
        strip_leading_fillers=strip_leading_fillers,
        unconditional_fillers=tuple(unconditional),
        pause_fillers=tuple(pause_required),
        base_replacements=tuple(rules),
    )


def load_active_keywords(
    base_keywords: list[str],
    keywords_watcher: HotReloadFileList,
    ha_sync: HaEntitySyncManager | None = None,
    sudachi: SudachiPostProcessor | None = None,
) -> list[str]:
    merged: list[str] = []
    seen_lines: set[str] = set()
    seen_written: set[str] = set()

    for raw in list(base_keywords) + keywords_watcher.get_lines():
        if not isinstance(raw, str):
            continue
        item = raw.strip()
        if not item or item.startswith("#") or "\n" in item or "\r" in item:
            continue
        written = item.split("=", 1)[0].strip()
        if item not in seen_lines:
            seen_lines.add(item)
            if written:
                seen_written.add(written)
            merged.append(item)

    if ha_sync is not None and ha_sync.enabled:
        for term in ha_sync.get_terms():
            if term in seen_written:
                continue
            reading = sudachi.phrase_to_reading(term) if sudachi is not None else ""
            entry = f"{term}={reading}" if (reading and reading != term) else term
            if entry not in seen_lines:
                seen_lines.add(entry)
                seen_written.add(term)
                merged.append(entry)

    return merged


def clean_transcript(
    text: str,
    cfg: TextCleanerConfig,
    sudachi: SudachiPostProcessor | None = None,
    replace_watcher: HotReloadReplaceRules | None = None,
) -> str:
    """Apply Japanese post-STT cleansing (exact Kanaria v0.5.0 pipeline order):
    NFKC -> Sudachi (POS fillers + reading fix) -> Layer 2 leading fillers
    -> Layer 1 punctuation/space norm -> Layer 3 replacement dictionary.
    """
    s = text.strip()
    if not s:
        return ""

    if cfg.normalize_text:
        s = unicodedata.normalize("NFKC", s)

    # Sudachi morphological filler removal & conservative reading-based auto-fix
    if sudachi is not None and sudachi.available:
        s = sudachi.process(s).strip()
        if not s:
            return ""

    # Layer 2: Supplementary leading filler removal BEFORE stripping commas/spaces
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

    # Layer 3: User replacement dictionary (YAML + hot-reloaded /share/stt-dic/replace.tsv)
    if s:
        active_rules = list(cfg.base_replacements)
        if replace_watcher is not None:
            active_rules.extend(replace_watcher.get_rules())
        if active_rules:
            for rule in active_rules:
                if rule.regex is not None:
                    s = rule.regex.sub(rule.dst, s)
                else:
                    s = s.replace(rule.src, rule.dst)
            s = s.strip()

    return s


# ------------------------------------------------------------------------------
# Audio conversion & adaptive silence trimming (with silent-clip skip)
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
        audio = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 4:
        audio = np.frombuffer(pcm_bytes, dtype="<i4").astype(np.float32) / 2147483648.0
    elif width == 1:
        audio = (np.frombuffer(pcm_bytes, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported sample width: {width}")

    if channels > 1:
        usable = (audio.size // channels) * channels
        audio = audio[:usable].reshape(-1, channels).mean(axis=1)

    if rate != SAMPLE_RATE and audio.size > 1:
        new_len = max(1, int(round(audio.size * SAMPLE_RATE / rate)))
        old_idx = np.linspace(0.0, audio.size - 1, num=audio.size, dtype=np.float64)
        new_idx = np.linspace(0.0, audio.size - 1, num=new_len, dtype=np.float64)
        audio = np.interp(new_idx, old_idx, audio).astype(np.float32)

    return np.clip(audio, -1.0, 1.0).astype(np.float32)


def trim_and_pad_audio(
    samples: np.ndarray,
    trim_silence: bool = True,
) -> tuple[np.ndarray, bool]:
    """Trim excessive leading/trailing silence and return (audio, has_speech)."""
    if samples.size == 0:
        return samples, False

    peak = float(np.max(np.abs(samples)))
    if peak < 0.0015:
        return np.zeros(0, dtype=np.float32), False

    if trim_silence and samples.size > int(SAMPLE_RATE * 0.4):
        frame_len = int(SAMPLE_RATE * 0.020)
        hop_len = int(SAMPLE_RATE * 0.010)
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

            margin = int(SAMPLE_RATE * (SPEECH_MARGIN_MS / 1000.0))
            start_sample = max(0, int(active[0]) * hop_len - margin)
            end_sample = min(
                samples.size,
                int(active[-1]) * hop_len + frame_len + margin,
            )
            samples = samples[start_sample:end_sample].copy()

    fade_len = min(int(SAMPLE_RATE * (FADE_MS / 1000.0)), samples.size // 2)
    if fade_len > 1:
        ramp = np.linspace(0.0, 1.0, num=fade_len, dtype=np.float32)
        samples = samples.copy()
        samples[:fade_len] *= ramp
        samples[-fade_len:] *= ramp[::-1]

    pad_len = int(SAMPLE_RATE * (PAD_SILENCE_MS / 1000.0))
    padded = np.pad(samples, (pad_len, pad_len), mode="constant")

    min_len = int(SAMPLE_RATE * MIN_DURATION_SEC)
    if padded.size < min_len:
        padded = np.pad(padded, (0, min_len - padded.size), mode="constant")

    return padded.astype(np.float32), True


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
            if not self._audio_buf:
                self._audio_rate = chunk.rate
                self._audio_width = chunk.width
                self._audio_channels = chunk.channels
            self._audio_buf.extend(chunk.audio)
            return True

        if AudioStop.is_type(event.type):
            pcm = bytes(self._audio_buf)
            rate = self._audio_rate
            width = self._audio_width
            channels = self._audio_channels
            self._audio_buf.clear()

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

        raw_audio = pcm_to_16k_mono_float32(pcm_bytes, rate, width, channels)
        raw_sec = raw_audio.size / float(SAMPLE_RATE)
        if raw_sec < 0.05:
            _LOGGER.debug("Audio too short (%.3fs), returning empty transcript", raw_sec)
            return "", None

        audio, has_speech = trim_and_pad_audio(raw_audio, trim_silence=self.trim_silence)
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
    opts = load_options()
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
    keywords_watcher = HotReloadFileList(KEYWORDS_CANDIDATES)
    initial_kw_lines = keywords_watcher.get_lines()
    replace_watcher = HotReloadReplaceRules(REPLACE_CANDIDATES)
    initial_file_rules = replace_watcher.get_rules()
    transcript_logger = TranscriptJsonlLogger(
        path=TRANSCRIPTS_LOG_PATH,
        enabled=log_transcripts,
        max_kb=log_transcripts_max_kb,
    )

    ha_sync = HaEntitySyncManager(
        enabled=sync_ha_entities,
        max_terms=ha_sync_max_terms,
        interval_min=ha_sync_interval_min,
    )

    sudachi = SudachiPostProcessor(
        enable_filler=cleaner_cfg.sudachi_filler,
        enable_reading_fix=cleaner_cfg.sudachi_reading_fix,
        enable_fuzzy_fix=cleaner_cfg.sudachi_fuzzy_fix,
        hotwords_candidates=HOTWORDS_CANDIDATES,
        keywords_candidates=KEYWORDS_CANDIDATES,
        extra_keywords=tuple(base_keywords),
        prefer_keywords=True,
        ha_sync=ha_sync,
    )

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

    uri = f"tcp://0.0.0.0:{WYOMING_PORT}"
    server = AsyncServer.from_uri(uri)
    _LOGGER.info(
        "Ready on %s (quant=%s, mode=%s, threads=%d, trim_silence=%s, focus=%s, "
        "keywords=%d+%d[%s], ha_sync=%s[cached=%d], normalize=%s, "
        "sudachi=%s[filler=%s,reading_fix=%s,fuzzy=%s,targets=%d/%d], "
        "fillers=%d+%d, replacements=%d+%d[%s], log_transcripts=%s[%dKB])",
        uri,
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
        log_transcripts_max_kb,
    )

    discovery_task = asyncio.create_task(register_supervisor_discovery(WYOMING_PORT))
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
