"""Runtime mode detection, dual-mode config loading, and path resolution."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

_LOGGER = logging.getLogger(__name__)

EnvSpec = tuple[str, str]  # (ENV_VAR_NAME, kind)

_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", "n", ""})


def parse_bool(value: Any, default: bool = False) -> bool:
    """Parse boolean value from bool/int/str."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in _TRUE_VALUES:
            return True
        if norm in _FALSE_VALUES:
            return False
    return default


def parse_int(value: Any, default: int) -> int:
    """Parse integer value safely."""
    try:
        if isinstance(value, bool):
            return default
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def parse_float(value: Any, default: float) -> float:
    """Parse float value safely."""
    try:
        if isinstance(value, bool):
            return default
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def parse_str_list(raw: str, *, sep: str = ",") -> list[str]:
    """Parse a string list from a JSON array string or a delimited string.

    Supports JSON arrays (e.g. '["a","b"]'), newline-separated strings,
    or comma-separated strings depending on `sep`.
    """
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [str(item).strip() for item in loaded if str(item).strip()]
        except json.JSONDecodeError:
            pass
    if sep == "\n":
        return [line.strip() for line in text.splitlines() if line.strip()]
    return [part.strip() for part in text.replace("\n", sep).split(sep) if part.strip()]


def parse_env_value(raw: str, kind: str, default: Any) -> Any:
    """Convert an environment variable string according to kind."""
    if kind == "str":
        return raw
    if kind == "str_strip":
        return raw.strip()
    if kind == "bool":
        return parse_bool(raw, default=bool(default))
    if kind == "int":
        return parse_int(raw, default=int(default))
    if kind == "float":
        return parse_float(raw, default=float(default))
    if kind == "list_comma":
        return parse_str_list(raw, sep=",")
    if kind == "list_lines":
        return parse_str_list(raw, sep="\n")
    raise ValueError(f"Unsupported env value kind: {kind!r}")


def resolve_data_dir(default: str = "/data", env: Mapping[str, str] | None = None) -> Path:
    """Resolve persistent data directory from DATA_DIR env var."""
    environ = os.environ if env is None else env
    raw = environ.get("DATA_DIR", "").strip()
    return Path(raw) if raw else Path(default)


def resolve_options_path(
    data_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve Home Assistant add-on options.json path."""
    environ = os.environ if env is None else env
    raw = environ.get("OPTIONS_FILE", "").strip()
    if raw:
        return Path(raw)
    base = resolve_data_dir(env=environ) if data_dir is None else data_dir
    return base / "options.json"


def detect_runtime_mode(
    options_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Detect whether running as 'ha_addon' or standalone 'docker'.

    Priority:
    1. Explicit APP_MODE ('ha_addon'/'addon'/'ha' vs 'docker'/'standalone')
    2. Presence of options.json or SUPERVISOR_TOKEN -> 'ha_addon'
    3. Otherwise -> 'docker'
    """
    environ = os.environ if env is None else env
    explicit = environ.get("APP_MODE", "").strip().lower()
    if explicit in ("ha_addon", "addon", "ha"):
        return "ha_addon"
    if explicit in ("docker", "standalone"):
        return "docker"

    opt_path = resolve_options_path(env=environ) if options_path is None else options_path
    if opt_path.exists() or bool(environ.get("SUPERVISOR_TOKEN", "").strip()):
        return "ha_addon"
    return "docker"


def load_config(
    defaults: Mapping[str, Any],
    *,
    env_specs: Mapping[str, EnvSpec],
    options_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    logger: logging.Logger | None = None,
) -> tuple[dict[str, Any], str]:
    """Load configuration with dual-mode support.

    - In 'ha_addon' mode: defaults -> options.json -> explicitly set env vars.
    - In 'docker' mode: defaults -> explicitly set env vars.
    """
    log = logger or _LOGGER
    environ = os.environ if env is None else env
    opt_path = resolve_options_path(env=environ) if options_path is None else options_path
    mode = detect_runtime_mode(options_path=opt_path, env=environ)

    cfg: dict[str, Any] = dict(defaults)

    if mode == "ha_addon" and opt_path.exists():
        try:
            loaded = json.loads(opt_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception as err:
            log.warning("Failed to read %s, using defaults: %s", opt_path, err)

    for key, (env_name, kind) in env_specs.items():
        if env_name not in environ:
            continue
        raw = environ[env_name]
        # Treat empty string for non-str typed env vars as "unset" so compose defaults like FOO=${FOO:-} work smoothly
        if raw == "" and kind not in ("str", "list_comma", "list_lines"):
            continue
        cfg[key] = parse_env_value(raw, kind, cfg.get(key))

    return cfg, mode


def resolve_bind_host_port(
    default_port: int,
    default_host: str = "0.0.0.0",
    env: Mapping[str, str] | None = None,
) -> tuple[str, int]:
    """Resolve listening host and port from HOST / PORT env vars."""
    environ = os.environ if env is None else env
    host = environ.get("HOST", "").strip() or default_host
    port = default_port
    raw_port = environ.get("PORT", "").strip()
    if raw_port:
        parsed = parse_int(raw_port, default_port)
        if 1 <= parsed <= 65535:
            port = parsed
    return host, port


@dataclass(frozen=True)
class SttPaths:
    data_dir: Path
    hotwords_candidates: tuple[Path, ...]
    keywords_candidates: tuple[Path, ...]
    replace_candidates: tuple[Path, ...]
    transcripts_log_path: Path
    speaker_gguf_path: Path
    speaker_wav_path: Path
    ha_entities_cache_path: Path


def resolve_stt_paths(
    mode: str,
    service_name: str,
    data_dir: Path,
    env: Mapping[str, str] | None = None,
) -> SttPaths:
    """Resolve dictionary, log, speaker, and cache paths for STT services.

    - service_name: 'kanaria' or 'haas'
    - ha_addon mode preserves legacy /share/stt-dic/* + /share/{kanaria,haas}-stt/* fallback.
    - docker mode uses clean /dic and /logs defaults with optional per-file env overrides.
    """
    environ = os.environ if env is None else env

    def _override(env_name: str) -> Path | None:
        raw = environ.get(env_name, "").strip()
        return Path(raw) if raw else None

    hw_override = _override("HOTWORDS_FILE")
    kw_override = _override("KEYWORDS_FILE")
    rep_override = _override("REPLACE_FILE")
    log_override = _override("TRANSCRIPTS_LOG_FILE")
    spk_gguf_override = _override("SPEAKER_GGUF_FILE")
    spk_wav_override = _override("SPEAKER_WAV_FILE")

    cache_path = data_dir / "ha_entities_cache.json"

    if mode == "ha_addon":
        shared_dic = Path(environ.get("DIC_DIR", "").strip() or "/share/stt-dic")
        kanaria_dir = Path("/share/kanaria-stt")
        haas_dir = Path("/share/haas-stt")
        service_dir = haas_dir if service_name == "haas" else kanaria_dir
        log_dir_raw = environ.get("LOG_DIR", "").strip()
        default_log = Path(log_dir_raw) / "transcripts.jsonl" if log_dir_raw else service_dir / "transcripts.jsonl"
        speaker_dir_raw = environ.get("SPEAKER_DIR", "").strip()
        speaker_dir = Path(speaker_dir_raw) if speaker_dir_raw else haas_dir

        return SttPaths(
            data_dir=data_dir,
            hotwords_candidates=(hw_override,) if hw_override else (shared_dic / "hotwords.txt", kanaria_dir / "hotwords.txt"),
            keywords_candidates=(kw_override,) if kw_override else (shared_dic / "keywords.txt", haas_dir / "keywords.txt"),
            replace_candidates=(rep_override,) if rep_override else (shared_dic / "replace.tsv", service_dir / "replace.tsv"),
            transcripts_log_path=log_override or default_log,
            speaker_gguf_path=spk_gguf_override or (speaker_dir / "speaker.gguf"),
            speaker_wav_path=spk_wav_override or (speaker_dir / "speaker.wav"),
            ha_entities_cache_path=cache_path,
        )

    dic_dir = Path(environ.get("DIC_DIR", "").strip() or "/dic")
    log_dir = Path(environ.get("LOG_DIR", "").strip() or "/logs")
    speaker_dir = Path(environ.get("SPEAKER_DIR", "").strip() or str(dic_dir))

    return SttPaths(
        data_dir=data_dir,
        hotwords_candidates=(hw_override or (dic_dir / "hotwords.txt"),),
        keywords_candidates=(kw_override or (dic_dir / "keywords.txt"),),
        replace_candidates=(rep_override or (dic_dir / "replace.tsv"),),
        transcripts_log_path=log_override or (log_dir / "transcripts.jsonl"),
        speaker_gguf_path=spk_gguf_override or (speaker_dir / "speaker.gguf"),
        speaker_wav_path=spk_wav_override or (speaker_dir / "speaker.wav"),
        ha_entities_cache_path=cache_path,
    )


@dataclass(frozen=True)
class TtsPaths:
    custom_words_path: Path
    utterances_log_path: Path


def resolve_tts_paths(
    mode: str,
    env: Mapping[str, str] | None = None,
) -> TtsPaths:
    """Resolve custom_words.tsv and utterances JSONL log paths for wyoming-chibi-tts."""
    environ = os.environ if env is None else env
    words_override = environ.get("CUSTOM_WORDS_FILE", "").strip()
    log_override = environ.get("UTTERANCES_LOG_FILE", "").strip()

    if mode == "ha_addon":
        custom_words = Path(words_override) if words_override else Path("/share/chibi-tts/custom_words.tsv")
        log_dir_raw = environ.get("LOG_DIR", "").strip()
        default_log = (
            Path(log_dir_raw) / "utterances.jsonl"
            if log_dir_raw
            else Path("/share/chibi-tts/utterances.jsonl")
        )
        return TtsPaths(
            custom_words_path=custom_words,
            utterances_log_path=Path(log_override) if log_override else default_log,
        )

    dic_dir = Path(environ.get("DIC_DIR", "").strip() or "/dic")
    log_dir = Path(environ.get("LOG_DIR", "").strip() or "/logs")
    return TtsPaths(
        custom_words_path=Path(words_override) if words_override else (dic_dir / "custom_words.tsv"),
        utterances_log_path=Path(log_override) if log_override else (log_dir / "chibi-utterances.jsonl"),
    )


def resolve_tts_custom_words_path(
    mode: str,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve custom_words.tsv path for wyoming-chibi-tts."""
    return resolve_tts_paths(mode, env=env).custom_words_path
