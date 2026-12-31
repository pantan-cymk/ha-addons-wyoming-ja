from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

from wyoming_ja_common.ha_sync import HaEntitySyncManager
from wyoming_ja_common.text_cleaner import (
    HotReloadReplaceRules,
    SudachiPostProcessor,
    _count_morae,
    _is_edit_distance_1,
    _normalize_reading_key,
    _parse_hotword_phrases,
    _parse_keyword_entries,
    build_text_cleaner_config,
    clean_transcript,
    load_active_keywords,
    parse_replacement_entry,
)
from wyoming_ja_common.watchers import HotReloadFileList

HAS_SUDACHI = importlib.util.find_spec("sudachipy") is not None
REQUIRE_FULL = os.environ.get("REQUIRE_FULL_TESTS", "").strip().lower() in ("1", "true", "yes")


class _FakeMorpheme:
    def __init__(
        self,
        surface: str,
        reading: str,
        pos: tuple[str, ...],
        normalized: str | None = None,
    ) -> None:
        self._surface = surface
        self._reading = reading
        self._pos = pos
        self._normalized = normalized if normalized is not None else surface

    def surface(self) -> str:
        return self._surface

    def normalized_form(self) -> str:
        return self._normalized

    def reading_form(self) -> str:
        return self._reading

    def part_of_speech(self) -> tuple[str, ...]:
        return self._pos


class _FakeTokenizer:
    def __init__(self, table: dict[str, list[_FakeMorpheme]]) -> None:
        self._table = table

    def tokenize(self, text: str, _mode=None) -> list[_FakeMorpheme]:
        if text in self._table:
            return self._table[text]
        return [_FakeMorpheme(text, text, ("名詞", "普通名詞"))]


def _make_mock_sudachi(
    table: dict[str, list[_FakeMorpheme]],
    *,
    enable_filler: bool = True,
    enable_reading_fix: bool = True,
    enable_fuzzy_fix: bool = True,
    hotwords_candidates: tuple[Path, ...] = (),
    keywords_candidates: tuple[Path, ...] = (),
    extra_keywords: tuple[str, ...] = (),
    prefer_keywords: bool = False,
    ha_sync: HaEntitySyncManager | None = None,
) -> SudachiPostProcessor:
    """Build a SudachiPostProcessor wired to a deterministic fake tokenizer (works without sudachipy)."""
    proc = SudachiPostProcessor.__new__(SudachiPostProcessor)
    proc.enable_filler = enable_filler
    proc.enable_reading_fix = enable_reading_fix
    proc.enable_fuzzy_fix = enable_fuzzy_fix and enable_reading_fix
    proc.hotwords_candidates = tuple(hotwords_candidates)
    proc.keywords_candidates = tuple(keywords_candidates)
    proc.extra_keywords = tuple(extra_keywords)
    proc.prefer_keywords = prefer_keywords
    proc.ha_sync = ha_sync
    proc.available = True
    proc._tokenizer = _FakeTokenizer(table)
    proc._split_mode = None
    proc._lock = threading.Lock()
    proc._sources_sig = None
    proc._reading_map = {}
    proc._fuzzy_entries = ()
    if proc.enable_reading_fix:
        proc._refresh_reading_map_locked()
    return proc


class TestTextCleaner(unittest.TestCase):
    def test_parse_replacement_entry(self) -> None:
        self.assertIsNone(parse_replacement_entry("# comment"))
        self.assertIsNone(parse_replacement_entry("   "))
        self.assertIsNone(parse_replacement_entry("missing_separator"))
        self.assertIsNone(parse_replacement_entry("re:[invalid => x"))

        r1 = parse_replacement_entry("残りしか => 残り時間")
        assert r1 is not None
        self.assertEqual((r1.src, r1.dst, r1.regex), ("残りしか", "残り時間", None))

        r_arrow = parse_replacement_entry("残りさま -> 残り時間")
        assert r_arrow is not None
        self.assertEqual((r_arrow.src, r_arrow.dst, r_arrow.regex), ("残りさま", "残り時間", None))

        r2 = parse_replacement_entry("大麻\tタイマー")
        assert r2 is not None
        self.assertEqual((r2.src, r2.dst), ("大麻", "タイマー"))

        r3 = parse_replacement_entry("re:(\\d+)ふん => \\1分")
        assert r3 is not None and r3.regex is not None
        self.assertEqual(r3.regex.sub(r3.dst, "3ふん"), "3分")

    def test_mora_count_and_edit_distance_1(self) -> None:
        # Small kana do not add a mora
        self.assertEqual(_count_morae("シャー"), 2)
        self.assertEqual(_count_morae("カンリョウ"), 4)  # 4 morae -> excluded from 5-mora fuzzy fix
        self.assertEqual(_count_morae("ダイバー"), 4)
        self.assertEqual(_count_morae("マンガンデンチ"), 7)
        self.assertEqual(_count_morae("シーリングライト"), 8)

        # Edit distance == 1 checks (exact match = False, sub/ins/del = True, dist>=2 = False)
        self.assertFalse(_is_edit_distance_1("タイマ", "タイマ"))
        self.assertTrue(_is_edit_distance_1("ワンガンデンチ", "マンガンデンチ"))
        self.assertTrue(_is_edit_distance_1("ヒリングライト", "シリングライト"))
        self.assertTrue(_is_edit_distance_1("シリングライ", "シリングライト"))
        self.assertFalse(_is_edit_distance_1("ダイバ", "タイマ"))  # 2 substitutions
        self.assertFalse(_is_edit_distance_1("アイウ", "アイウエオ"))

    def test_reading_key_and_dictionary_parsers(self) -> None:
        self.assertEqual(_normalize_reading_key("たいまー"), "タイマ")
        self.assertEqual(_normalize_reading_key("シーリング ライト"), "シリングライト")

        entries = _parse_keyword_entries(["# c", "タイマー=タイマー,タイマ", "人感センサー"])
        self.assertEqual(entries, [("タイマー", ["タイマー", "タイマ"]), ("人感センサー", [])])

        with tempfile.TemporaryDirectory() as tmp:
            hw = Path(tmp) / "hotwords.txt"
            hw.write_text("# comment\nタイマー :2.0\n人感 センサー :1.5\nタイマー :3.0\n", encoding="utf-8")
            self.assertEqual(_parse_hotword_phrases(hw), ["タイマー", "人感センサー"])

    def test_clean_transcript_layers(self) -> None:
        cfg = build_text_cleaner_config(
            {
                "normalize_text": True,
                "strip_leading_fillers": True,
                "replacements": ["にせと => にセット"],
            }
        )
        self.assertEqual(
            clean_transcript("えーと、タイマーを ３．５分 にせと。", cfg),
            "タイマーを3.5分にセット",
        )
        self.assertEqual(clean_transcript("おっ、電気をつけて！", cfg), "電気をつけて")
        self.assertEqual(clean_transcript("24.5度にして。", cfg), "24.5度にして")
        # Pause-required single-char/comma filler must NOT strip normal words starting with お
        self.assertEqual(clean_transcript("お皿について調べて。", cfg), "お皿について調べて")
        self.assertEqual(clean_transcript("お、キュウリについて調べてる。", cfg), "キュウリについて調べてる")

    def test_stt_golden_fixtures(self) -> None:
        fixture_path = REPO_ROOT / "tests" / "fixtures" / "stt_golden.jsonl"
        lines = [
            line for line in fixture_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        self.assertGreaterEqual(len(lines), 10)
        for line in lines:
            case = json.loads(line)
            with self.subTest(case_id=case["id"]):
                cfg = build_text_cleaner_config(
                    {
                        "normalize_text": case.get("normalize_text", True),
                        "strip_leading_fillers": case.get("strip_leading_fillers", False),
                        "replacements": case.get("replacements", []),
                    }
                )
                actual = clean_transcript(case["input"], cfg)
                self.assertEqual(actual, case["expected"])

    def test_hot_reload_replace_and_keywords_with_ha_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rep = Path(tmp) / "replace.tsv"
            rep.write_text("あかり\t照明\n", encoding="utf-8")
            watcher = HotReloadReplaceRules(rep)
            cfg = build_text_cleaner_config({"normalize_text": True, "replacements": []})
            self.assertEqual(clean_transcript("あかりをつけて", cfg, replace_watcher=watcher), "照明をつけて")

            rep.write_text("あかり\tリビング照明\n", encoding="utf-8")
            self.assertEqual(
                clean_transcript("あかりをつけて", cfg, replace_watcher=watcher),
                "リビング照明をつけて",
            )

            kw_file = Path(tmp) / "keywords.txt"
            kw_file.write_text("# header\nタイマー=タイマー,タイマ\n", encoding="utf-8")
            kw_watcher = HotReloadFileList(kw_file)

            ha_sync = HaEntitySyncManager(
                enabled=True,
                cache_path=Path(tmp) / "ha_cache.json",
                mode="docker",
            )
            ha_sync._set_terms(["タイマー", "書斎"])
            mock_sudachi = _make_mock_sudachi(
                {"書斎": [_FakeMorpheme("書斎", "ショサイ", ("名詞", "普通名詞"))]}
            )

            merged = load_active_keywords(
                ["エアコン=エアコン"],
                kw_watcher,
                ha_sync=ha_sync,
                sudachi=mock_sudachi,
            )
            # Manual entries take priority (タイマー not duplicated), HA term gets reading appended
            self.assertEqual(
                merged,
                ["エアコン=エアコン", "タイマー=タイマー,タイマ", "書斎=ショサイ"],
            )

    def test_sudachi_logic_with_mock_tokenizer_guards_and_fuzzy(self) -> None:
        """Exercises filler protection, multi-morpheme reading fix, and 5-mora fuzzy guards without sudachipy."""
        with tempfile.TemporaryDirectory() as tmp:
            hw = Path(tmp) / "hotwords.txt"
            hw.write_text(
                "タイマー :2.0\nマンガン電池 :2.0\nシーリングライト :2.0\n音量 :2.0\n",
                encoding="utf-8",
            )
            table = {
                # Dictionaries
                "タイマー": [_FakeMorpheme("タイマー", "タイマー", ("名詞", "普通名詞"))],
                "マンガン電池": [_FakeMorpheme("マンガン電池", "マンガンデンチ", ("名詞", "普通名詞"))],
                "シーリングライト": [_FakeMorpheme("シーリングライト", "シーリングライト", ("名詞", "普通名詞"))],
                "音量": [_FakeMorpheme("音量", "オンリョウ", ("名詞", "普通名詞"))],
                # Sentences
                "えーと、電気をあのー消して": [
                    _FakeMorpheme("えーと", "エート", ("感動詞", "フィラー")),
                    _FakeMorpheme("、", "、", ("補助記号", "読点")),
                    _FakeMorpheme("電気", "デンキ", ("名詞", "普通名詞")),
                    _FakeMorpheme("を", "ヲ", ("助詞", "格助詞")),
                    _FakeMorpheme("あのー", "アノー", ("感動詞", "フィラー")),
                    _FakeMorpheme("消して", "ケシテ", ("動詞", "一般")),
                ],
                "おはようおっとあの電気": [
                    _FakeMorpheme("おはよう", "オハヨウ", ("感動詞", "一般")),
                    _FakeMorpheme("おっと", "オット", ("感動詞", "一般")),
                    _FakeMorpheme("あの", "アノ", ("連体詞", "*")),
                    _FakeMorpheme("電気", "デンキ", ("名詞", "普通名詞")),
                ],
                "湾岸電池を買って": [
                    _FakeMorpheme("湾岸", "ワンガン", ("名詞", "普通名詞")),
                    _FakeMorpheme("電池", "デンチ", ("名詞", "普通名詞")),
                    _FakeMorpheme("を", "ヲ", ("助詞", "格助詞")),
                    _FakeMorpheme("買って", "カッテ", ("動詞", "一般")),
                ],
                "完了を上げて": [
                    _FakeMorpheme("完了", "カンリョウ", ("名詞", "普通名詞")),
                    _FakeMorpheme("を", "ヲ", ("助詞", "格助詞")),
                    _FakeMorpheme("上げて", "アゲテ", ("動詞", "一般")),
                ],
                "ダイバーの残り時間": [
                    _FakeMorpheme("ダイバー", "ダイバー", ("名詞", "普通名詞")),
                    _FakeMorpheme("の", "ノ", ("助詞", "格助詞")),
                    _FakeMorpheme("残り時間", "ノコリジカン", ("名詞", "普通名詞")),
                ],
            }
            proc = _make_mock_sudachi(table, hotwords_candidates=(hw,))

            # Mid-sentence & leading fillers removed
            self.assertEqual(proc.process("えーと、電気をあのー消して"), "電気を消して")
            # Protected tokens & non-filler 連体詞 never stripped
            self.assertEqual(proc.process("おはようおっとあの電気"), "おはようおっとあの電気")
            # 5+ mora unique 1-mora fuzzy fix works across 2 morphemes (ワンガン+デンチ ~> マンガンデンチ)
            self.assertEqual(proc.process("湾岸電池を買って"), "マンガン電池を買って")
            # 4-mora guard prevents 完了 -> 音量 and ダイバー -> タイマー
            self.assertEqual(proc.process("完了を上げて"), "完了を上げて")
            self.assertEqual(proc.process("ダイバーの残り時間"), "ダイバーの残り時間")

            # Ambiguous fuzzy match (two distinct 5+ mora targets at edit distance 1) must be skipped
            hw2 = Path(tmp) / "hotwords_ambig.txt"
            hw2.write_text("カキクケコ :2.0\nカキクケサ :2.0\n", encoding="utf-8")
            table2 = {
                "カキクケコ": [_FakeMorpheme("カキクケコ", "カキクケコ", ("名詞", "普通名詞"))],
                "カキクケサ": [_FakeMorpheme("カキクケサ", "カキクケサ", ("名詞", "普通名詞"))],
                "カキクケシ": [_FakeMorpheme("カキクケシ", "カキクケシ", ("名詞", "普通名詞"))],
            }
            proc_ambig = _make_mock_sudachi(table2, hotwords_candidates=(hw2,))
            self.assertEqual(proc_ambig.process("カキクケシ"), "カキクケシ")

    def test_sudachi_real_integration(self) -> None:
        if not HAS_SUDACHI:
            if REQUIRE_FULL:
                self.fail("REQUIRE_FULL_TESTS=1 but sudachipy is not installed")
            self.skipTest("sudachipy not installed in this environment")

        with tempfile.TemporaryDirectory() as tmp:
            hw = Path(tmp) / "hotwords.txt"
            hw.write_text(
                "タイマー :2.0\nシーリングライト :2.0\n音量 :2.0\n",
                encoding="utf-8",
            )
            proc = SudachiPostProcessor(
                enable_filler=True,
                enable_reading_fix=True,
                enable_fuzzy_fix=True,
                hotwords_candidates=(hw,),
            )
            self.assertTrue(proc.available)
            self.assertNotIn("えーと", proc.process("えーと、電気をつけて"))
            self.assertIn("タイマー", proc.process("大麻を十五分にセット"))
            self.assertIn("シーリングライト", proc.process("ヒーリングライトをつけて"))
            # Protected words must remain intact
            self.assertEqual(proc.process("おはよう"), "おはよう")
            self.assertEqual(proc.process("おやすみ"), "おやすみ")
            self.assertEqual(proc.process("あの電気を消して"), "あの電気を消して")
            self.assertEqual(proc.process("おっとこっちか"), "おっとこっちか")
            # 4-mora short word must not be fuzzy-mangled
            self.assertIn("完了", proc.process("完了しました"))


if __name__ == "__main__":
    unittest.main()
