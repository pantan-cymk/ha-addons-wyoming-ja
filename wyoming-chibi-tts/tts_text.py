"""Surgical Japanese TTS text preprocessing and chibi-yomi-words 3 dictionary support.

Designed with zero heavy dependencies (stdlib only) so it can be unit-tested directly
without torch/chibi-yomi installed while matching upstream chibi-yomi-words 3 rules.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Callable

_LOGGER = logging.getLogger("wyoming_chibi_tts.tts_text")

WORDS_V2_HEADER = "chibi-yomi-words 2"
WORDS_V3_HEADER = "chibi-yomi-words 3"
_VALID_HEADERS = frozenset({WORDS_V2_HEADER, WORDS_V3_HEADER})

_SMALL_KANA = frozenset("ァィゥェォャュョヮ")
_KANA_ONLY_RE = re.compile(r"^[ァ-ヺー]+$")
_SMALL_PAIR_BASES = frozenset(
    "キギシジチニヒビピミリヂフテデウヴツスズクグイ"
)

# ---------------------------------------------------------------------------
# Surgical TTS text preprocessing patterns
# ---------------------------------------------------------------------------
_RE_FENCED_CODE = re.compile(r"```[^\n]*\n?[\s\S]*?```")
_RE_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:https?://|mailto:)[^)]+\)")
_RE_BARE_URL = re.compile(r"https?://[^\s\)\]>」』）】]+")
_RE_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_RE_TABLE_SEP = re.compile(r"^\s*\|?[\s:\-]+\|[\s:\-|]*$")
_RE_BLOCKQUOTE = re.compile(r"^\s*(?:>\s*)+")
_RE_HEADING = re.compile(r"^\s*#{1,6}\s+")
_RE_BULLET = re.compile(r"^\s*[-*•・]\s+")
_RE_HRULE = re.compile(r"^\s*[-*_]{3,}\s*$")
_RE_BOLD_STAR = re.compile(r"\*\*([^\n*]+?)\*\*")
_RE_BOLD_UNDER = re.compile(r"__([^\n_]+?)__")
_RE_STRIKE = re.compile(r"~~([^\n~]+?)~~")
_RE_ITALIC_STAR = re.compile(r"(?<!\*)\*(?!\s)([^\n*]+?)(?<!\s)\*(?!\*)")

# Pictographs, emoji, dingbats, regional indicators, variation selectors, ZWJ, keycap
_RE_EMOJI = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001FAFF"
    "\u231A-\u23FA"
    "\u2600-\u27BF"
    "\uFE0E\uFE0F\u200D\u20E3"
    "]+"
)

# Clock times: HH:MM or HH:MM:SS (requires 2-digit minutes so ratios like 16:9 are untouched)
_RE_TIME = re.compile(
    r"(?<![0-9０-９A-Za-z:/.\-])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![0-9０-９A-Za-z:/.\-])"
)

# Negative numbers: -0.3度, -5℃, (-3.2), 気温は-1度
# Guarded against dates (2026-12-31), ranges (10-20), identifiers (GPIO-12, UTF-8), and double dashes.
_RE_NEGATIVE_NUM = re.compile(
    r"(?<![0-9０-９A-Za-zＡ-Ｚａ-ｚ\-−－])[-−－](\d+(?:\.\d+)?)"
)

# HA sensor units NOT already covered by chibi-yomi's built-in UNITS table.
# Ordered longest-first so compound units match before shorter prefixes.
_UNIT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<=[0-9])\s*(?:μg|ug)/m[3³](?![A-Za-z0-9])"), "マイクログラム毎立方メートル"),
    (re.compile(r"(?<=[0-9])\s*mm/h(?![A-Za-z])"), "ミリ毎時"),
    (re.compile(r"(?<=[0-9])\s*km/h(?![A-Za-z])"), "キロ毎時"),
    (re.compile(r"(?<=[0-9])\s*m/s(?![A-Za-z])"), "メートル毎秒"),
    (re.compile(r"(?<=[0-9])\s*hPa(?![A-Za-z])"), "ヘクトパスカル"),
    (re.compile(r"(?<=[0-9])\s*kWh(?![A-Za-z])"), "キロワットアワー"),
    (re.compile(r"(?<=[0-9])\s*kW(?![A-Za-z])"), "キロワット"),
    (re.compile(r"(?<=[0-9])\s*W(?![A-Za-z])"), "ワット"),
    (re.compile(r"(?<=[0-9])\s*ppm(?![A-Za-z])"), "ピーピーエム"),
    (re.compile(r"(?<=[0-9])\s*ppb(?![A-Za-z])"), "ピーピービー"),
    (re.compile(r"(?<=[0-9])\s*dB(?![A-Za-z])"), "デシベル"),
    (re.compile(r"(?<=[0-9])\s*(?:℃|°[Cc])(?![A-Za-z])"), "度"),
    (re.compile(r"(?<=[0-9])\s*[%％]"), "パーセント"),
)

_RE_MULTI_HSPACE = re.compile(r"[ \t\u3000]+")


def _replace_time(match: re.Match[str]) -> str:
    hour = int(match.group(1))
    minute = int(match.group(2))
    second_raw = match.group(3)
    if second_raw is not None:
        return f"{hour}時{minute}分{int(second_raw)}秒"
    if minute == 0:
        return f"{hour}時"
    return f"{hour}時{minute}分"


def preprocess_tts_text(text: str, *, enabled: bool = True) -> str:
    """Surgically clean LLM/Markdown output and HA sensor notation for chibi-yomi.

    When enabled=False, only strips outer whitespace.
    Intentionally avoids broad numeric/English rewrites so chibi-yomi's neural model
    keeps handling normal decimals (9.7度), years/dates (2026年1月), and English words.
    """
    if not text:
        return ""
    if not enabled:
        return text.strip()

    s = text.replace("\r\n", "\n").replace("\r", "\n")

    # 1. Markdown / URL cleanup
    s = _RE_FENCED_CODE.sub("\n", s)
    s = _RE_MD_IMAGE.sub(r"\1", s)
    s = _RE_MD_LINK.sub(r"\1", s)
    s = _RE_BARE_URL.sub("", s)
    s = _RE_INLINE_CODE.sub(r"\1", s)

    cleaned_lines: list[str] = []
    for raw_line in s.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _RE_HRULE.match(line) or _RE_TABLE_SEP.match(line):
            continue
        # Convert simple Markdown table rows "| A | B |" -> "A、B"
        if line.startswith("|") and line.endswith("|") and line.count("|") >= 2:
            cells = [cell.strip() for cell in line.strip("|").split("|") if cell.strip()]
            line = "、".join(cells)
        else:
            line = _RE_BLOCKQUOTE.sub("", line)
            line = _RE_HEADING.sub("", line)
            line = _RE_BULLET.sub("", line)

        line = _RE_BOLD_STAR.sub(r"\1", line)
        line = _RE_BOLD_UNDER.sub(r"\1", line)
        line = _RE_STRIKE.sub(r"\1", line)
        line = _RE_ITALIC_STAR.sub(r"\1", line)
        line = _RE_EMOJI.sub("", line)

        # 2. Clock times, negative numbers, and HA units
        line = _RE_TIME.sub(_replace_time, line)
        line = _RE_NEGATIVE_NUM.sub(r"マイナス\1", line)
        for pattern, spoken in _UNIT_RULES:
            line = pattern.sub(spoken, line)

        line = _RE_MULTI_HSPACE.sub(" ", line).strip()
        if line:
            cleaned_lines.append(line)

    return "\n".join(cleaned_lines)


# ---------------------------------------------------------------------------
# chibi-yomi-words 3 parser & validation
# ---------------------------------------------------------------------------
def validate_words_v3_entry(word: str, reading: str) -> tuple[str, str]:
    """Pure-Python validator matching chibi_yomi.words.entry (chibi-yomi-words 3).

    Used as fallback when chibi_yomi.words.entry is unavailable (e.g. unit tests without torch).
    """
    w = unicodedata.normalize("NFKC", word)
    r = unicodedata.normalize("NFKC", reading)
    if not w or w != w.strip() or any(c in w for c in "\t\r\n"):
        raise ValueError(f"invalid word: {word!r}")
    if r.count("'") > 1:
        raise ValueError(f"too many accent marks: {reading!r}")

    before, mark, after = r.partition("'")
    kana = before + after
    if not kana or not _KANA_ONLY_RE.fullmatch(kana):
        raise ValueError(f"reading must be katakana with at most one ': {reading!r}")
    if kana[0] in _SMALL_KANA:
        raise ValueError(f"reading cannot start with small kana: {reading!r}")
    if kana[0] == "ー":
        raise ValueError(f"reading cannot start with ー: {reading!r}")
    if mark and after and after[0] in _SMALL_KANA and before and before[-1] in _SMALL_PAIR_BASES:
        raise ValueError(f"accent mark ' placed inside a mora: {reading!r}")

    return w, r


def parse_custom_words_lines(
    lines: list[str],
    *,
    validator: Callable[[str, str], Any] | None = None,
    source_name: str = "custom_words.tsv",
    logger: logging.Logger | None = None,
) -> tuple[list[tuple[str, str]], int]:
    """Parse headerless or chibi-yomi-words 2/3 TSV lines safely, skipping malformed lines.

    Returns (valid_entries, skipped_count). If duplicate keys appear, later entries win.
    """
    log = logger or _LOGGER
    check = validator or validate_words_v3_entry
    deduped: dict[str, tuple[str, str]] = {}
    skipped = 0
    saw_content = False

    for line_no, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not saw_content and stripped in _VALID_HEADERS:
            saw_content = True
            continue
        saw_content = True

        parts = stripped.split("\t")
        if len(parts) != 2:
            skipped += 1
            log.warning(
                "Skipping %s line %d (expected '表記<TAB>ヨミ'): %r",
                source_name,
                line_no,
                stripped,
            )
            continue

        word, reading = parts[0].strip(), parts[1].strip()
        if not word or not reading:
            skipped += 1
            log.warning(
                "Skipping %s line %d (empty word or reading): %r",
                source_name,
                line_no,
                stripped,
            )
            continue

        try:
            validated = check(word, reading)
        except Exception as err:
            skipped += 1
            log.warning(
                "Skipping %s line %d (%r -> %r): %s",
                source_name,
                line_no,
                word,
                reading,
                err,
            )
            continue

        # Use normalized key returned by validator for dedup, preserve validated reading
        if isinstance(validated, tuple) and len(validated) == 2:
            norm_key = str(validated[0])
            norm_reading = str(validated[1])
            deduped[norm_key] = (word, norm_reading)
        else:
            deduped[word] = (word, reading)

    return list(deduped.values()), skipped


class HotReloadCustomWords:
    """Watches custom_words.tsv and atomically rebuilds chibi-yomi Reader.words on change."""

    def __init__(
        self,
        path: Path,
        base_words: Any,
        *,
        validator: Callable[[str, str], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.path = path
        self._base_words = base_words
        self._validator = validator
        self._logger = logger or _LOGGER
        self._sig: tuple[str, int, int] | None = None
        self._initialized = False
        self._entry_count = 0

    @property
    def entry_count(self) -> int:
        return self._entry_count

    def _stat_sig(self) -> tuple[str, int, int] | None:
        try:
            from wyoming_ja_common.watchers import file_sig

            _, sig = file_sig((self.path,))
            return sig
        except ImportError:
            try:
                if not self.path.exists() or not self.path.is_file():
                    return None
                st = self.path.stat()
                return (str(self.path), st.st_mtime_ns, st.st_size)
            except OSError:
                return None

    def sync(self, reader: Any) -> int:
        """Reload custom_words.tsv into reader.words if the file was added, modified, or removed."""
        sig = self._stat_sig()
        if self._initialized and sig == self._sig:
            return self._entry_count

        if sig is None:
            if self._initialized and self._sig is not None:
                self._logger.info(
                    "Custom dictionary removed (%s); reverted to base dictionary",
                    self.path,
                )
            if self._base_words is not None and hasattr(reader, "words"):
                reader.words = self._base_words
            self._sig = None
            self._entry_count = 0
            self._initialized = True
            return 0

        try:
            raw_lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as err:
            self._logger.warning("Failed reading custom dictionary %s: %s", self.path, err)
            return self._entry_count

        entries, skipped = parse_custom_words_lines(
            raw_lines,
            validator=self._validator,
            source_name=str(self.path),
            logger=self._logger,
        )

        if self._base_words is not None and hasattr(self._base_words, "with_words"):
            reader.words = (
                self._base_words.with_words(entries) if entries else self._base_words
            )
        elif hasattr(reader, "add_word"):
            if self._base_words is not None and hasattr(reader, "words"):
                reader.words = self._base_words
            for word, reading in entries:
                reader.add_word(word, reading)

        self._sig = sig
        self._entry_count = len(entries)
        self._initialized = True
        self._logger.info(
            "Loaded %d custom TTS dictionary entries from %s (skipped=%d)",
            len(entries),
            self.path,
            skipped,
        )
        return self._entry_count
