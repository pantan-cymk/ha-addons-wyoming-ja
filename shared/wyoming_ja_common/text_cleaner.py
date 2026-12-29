"""Shared Japanese post-STT text cleansing, SudachiPy processor, and replace watcher."""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .ha_sync import HaEntitySyncManager
from .watchers import HotReloadFileList, file_sig

_LOGGER = logging.getLogger(__name__)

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

# Layer-1 punctuation/symbols to strip (preserves ー, -, decimal dots between digits)
_RE_PUNCT_STRIP = re.compile(r"[。、，？！?!…・「」『』【】（）()\[\]\"'`]+")
_RE_NON_DECIMAL_DOT = re.compile(r"(?<!\d)\.(?!\d)|(?<=\d)\.(?!\d)|(?<!\d)\.(?=\d)")
_RE_NON_NUM_COMMA = re.compile(r"(?<!\d),(?!\d)|(?<=\d),(?!\d)|(?<!\d),(?=\d)")
_RE_SPACE_AROUND_JP = re.compile(r"(?<=[^\x00-\x7F])\s+|\s+(?=[^\x00-\x7F])")
_RE_MULTI_SPACE = re.compile(r"\s+")
_RE_PURE_KATAKANA = re.compile(r"^[ァ-ヶー]+$")
_RE_HOTWORD_SCORE = re.compile(r"^(.*?)(?:\s*:?\s*([+-]?\d+(?:\.\d+)?))?\s*$")

_SMALL_KANA = frozenset("ァィゥェォャュョヮヵヶ")
_FUZZY_MIN_MORAE = 5
_FUZZY_SKIP_EDGE_POS = frozenset({"助詞", "助動詞", "補助記号", "記号", "空白", "接続詞"})

try:
    from rapidfuzz.distance import Levenshtein as _rf_levenshtein
except Exception:
    _rf_levenshtein = None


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


class HotReloadReplaceRules:
    """Watches replace.tsv (with optional legacy fallback) and reloads automatically."""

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
        active, sig = file_sig(self.candidates)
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


class SudachiPostProcessor:
    """Lightweight SudachiPy (small) morphological filler remover & conservative reading/fuzzy fixer."""

    def __init__(
        self,
        enable_filler: bool,
        enable_reading_fix: bool,
        enable_fuzzy_fix: bool = True,
        hotwords_candidates: tuple[Path, ...] = (),
        keywords_candidates: tuple[Path, ...] = (),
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
        kata = (
            _hiragana_to_katakana(unicodedata.normalize("NFKC", raw))
            .replace(" ", "")
            .replace("\u3000", "")
        )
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

        hw_path, hw_sig = file_sig(self.hotwords_candidates)
        kw_path, kw_sig = file_sig(self.keywords_candidates)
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
    """Build normalized filler lists and base replacement rules from config options."""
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
    """Apply Japanese post-STT cleansing:
    NFKC -> Sudachi (POS fillers + reading fix) -> Layer 2 leading fillers
    -> Layer 1 punctuation/space norm -> Layer 3 replacement dictionary.
    """
    s = text.strip()
    if not s:
        return ""

    if cfg.normalize_text:
        s = unicodedata.normalize("NFKC", s)

    # Sudachi morphological filler removal & conservative reading-based auto-fix
    # Run BEFORE punctuation removal so POS tagging can leverage commas/periods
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

    # Layer 3: User replacement dictionary (YAML/env + hot-reloaded replace.tsv)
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
