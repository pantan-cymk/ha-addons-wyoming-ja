"""Unit and regression tests for wyoming-chibi-tts/tts_text.py."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))
sys.path.insert(0, str(REPO_ROOT / "wyoming-chibi-tts"))

from tts_text import (
    HotReloadCustomWords,
    parse_custom_words_lines,
    preprocess_tts_text,
    validate_words_v3_entry,
)

try:
    from chibi_yomi import words as _real_chibi_yomi_words

    HAS_CHIBI_YOMI = callable(getattr(_real_chibi_yomi_words, "entry", None))
except Exception:
    _real_chibi_yomi_words = None
    HAS_CHIBI_YOMI = False


class TestTtsPreprocess(unittest.TestCase):
    def test_negative_temperature_and_numbers(self) -> None:
        # Confirmed Phase 1 real-container bug: chibi-yomi dropped '-' in '-0.3度'
        self.assertEqual(
            preprocess_tts_text("明日の自宅は晴れ、最高9.7度、最低-0.3度です。"),
            "明日の自宅は晴れ、最高9.7度、最低マイナス0.3度です。",
        )
        self.assertEqual(preprocess_tts_text("-5℃"), "マイナス5度")
        self.assertEqual(preprocess_tts_text("気温は -3.2°C です。"), "気温は マイナス3.2度 です。")
        self.assertEqual(preprocess_tts_text("前日比-2.5%"), "前日比マイナス2.5パーセント")
        self.assertEqual(preprocess_tts_text("最低−1.5度"), "最低マイナス1.5度")

    def test_negative_number_guards_no_false_positives(self) -> None:
        # Dates, numeric ranges, identifiers, and hyphenated English must NOT be rewritten
        for untouched in (
            "2026-12-31",
            "10-20度",
            "Wi-Fi",
            "GPIO-12",
            "UTF-8",
            "03-1234-5678",
        ):
            self.assertEqual(preprocess_tts_text(untouched), untouched)

    def test_ha_units_and_non_interference(self) -> None:
        self.assertEqual(preprocess_tts_text("気圧は1013hPaです。"), "気圧は1013ヘクトパスカルです。")
        self.assertEqual(preprocess_tts_text("消費電力は350W、累計12.5 kWhです。"), "消費電力は350ワット、累計12.5キロワットアワーです。")
        self.assertEqual(preprocess_tts_text("ピーク電力は1.8kWです。"), "ピーク電力は1.8キロワットです。")
        self.assertEqual(preprocess_tts_text("雨量5mm/h、風速3.2m/s、時速60km/h。"), "雨量5ミリ毎時、風速3.2メートル毎秒、時速60キロ毎時。")
        self.assertEqual(preprocess_tts_text("CO2は650ppm、騒音42dB、PM2.5は12μg/m3。"), "CO2は650ピーピーエム、騒音42デシベル、PM2.5は12マイクログラム毎立方メートル。")
        self.assertEqual(preprocess_tts_text("降水確率は31%です。"), "降水確率は31パーセントです。")
        # Non-interference on words/models chibi-yomi already handles well
        for preserved in (
            "Windows 11 は AI の機能を活用したオペレーティングシステムです。",
            "SuicaはJR東日本が発行するIC乗車カードです。",
            "5G通信と4K映像",
            "10Windows",
            "2026年1月から12月下旬までの統計では前年比17倍です。",
        ):
            self.assertEqual(preprocess_tts_text(preserved), preserved)

    def test_clock_times_and_ratio_guard(self) -> None:
        self.assertEqual(preprocess_tts_text("アラームを07:00に設定しました。"), "アラームを7時に設定しました。")
        self.assertEqual(preprocess_tts_text("次は07:30です。"), "次は7時30分です。")
        self.assertEqual(preprocess_tts_text("現在12:34:56です。"), "現在12時34分56秒です。")
        # Aspect ratios must not be treated as clock times
        self.assertEqual(preprocess_tts_text("画面比率は16:9です。"), "画面比率は16:9です。")
        self.assertEqual(preprocess_tts_text("比率は4:3です。"), "比率は4:3です。")

    def test_markdown_urls_emoji_and_toggle(self) -> None:
        md = (
            "## 今日の予定 😀\n"
            "- **買い物**: [メモ](https://example.com/list)\n"
            "- `リビング` の温度は 22.5℃\n"
            "> 注意: https://status.example.org を確認\n"
            "```python\nprint('ignore')\n```\n"
            "| 部屋 | 状態 |\n"
            "| --- | --- |\n"
            "| 書斎 | オン |\n"
        )
        cleaned = preprocess_tts_text(md)
        self.assertNotIn("##", cleaned)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("print('ignore')", cleaned)
        self.assertNotIn("😀", cleaned)
        self.assertIn("今日の予定", cleaned)
        self.assertIn("買い物: メモ", cleaned)
        self.assertIn("リビング の温度は 22.5度", cleaned)
        self.assertIn("書斎、オン", cleaned)

        # Emoji-only becomes empty string (triggers instant silent fallback)
        self.assertEqual(preprocess_tts_text("😀🔔✨"), "")

        # Toggle disabled preserves input (trimmed only)
        self.assertEqual(
            preprocess_tts_text("  **最低-0.3℃**  ", enabled=False),
            "**最低-0.3℃**",
        )


class TestWordsV3AndHotReload(unittest.TestCase):
    def test_parse_headerless_and_v3_header_with_malformed_skip(self) -> None:
        lines = [
            "chibi-yomi-words 3",
            "# comment",
            "書斎\tショサイ",
            "玄関\tゲ'ンカン",
            "JR\tジェイア'ール",
            "AI\tエーア'イ",
            "Suica\tス'イカ",
            "bad_no_tab",
            "空読み\t",
            "ひらがな不可\tしょさい",
            "二重アクセント\tア'クセ'ント",
            "小書き先頭\tャマ",
            "長音先頭\tーテスト",
            "モーラ内アクセント\tキ'ャット",
            "書斎\tショ'サイ",  # duplicate overrides earlier entry
        ]
        with self.assertLogs("wyoming_chibi_tts.tts_text", level=logging.WARNING):
            entries, skipped = parse_custom_words_lines(lines)

        self.assertEqual(skipped, 7)
        entry_map = dict(entries)
        self.assertEqual(entry_map["書斎"], "ショ'サイ")
        self.assertEqual(entry_map["玄関"], "ゲ'ンカン")
        self.assertEqual(entry_map["JR"], "ジェイア'ール")
        self.assertEqual(entry_map["AI"], "エーア'イ")
        self.assertEqual(entry_map["Suica"], "ス'イカ")

        # Headerless format also works identically
        entries2, skipped2 = parse_custom_words_lines(["IC\tアイシ'ー", "LED\tエルイーディ'ー"])
        self.assertEqual(skipped2, 0)
        self.assertEqual(dict(entries2), {"IC": "アイシ'ー", "LED": "エルイーディ'ー"})

    def test_hot_reload_custom_words_lifecycle(self) -> None:
        class _FakeWords:
            def __init__(self, mapping: dict[str, str]) -> None:
                self.readings = dict(mapping)

            def with_words(self, items: list[tuple[str, str]]) -> "_FakeWords":
                merged = dict(self.readings)
                for w, r in items:
                    merged[w] = r
                return _FakeWords(merged)

        class _FakeReader:
            def __init__(self) -> None:
                self.words = _FakeWords({"hello": "ハロー"})

        with tempfile.TemporaryDirectory() as tmp:
            custom_path = Path(tmp) / "custom_words.tsv"
            reader = _FakeReader()
            base_words = reader.words
            watcher = HotReloadCustomWords(custom_path, base_words)

            # 1. File does not exist yet
            self.assertEqual(watcher.sync(reader), 0)
            self.assertEqual(reader.words.readings, {"hello": "ハロー"})

            # 2. Create custom_words.tsv with kanji + short acronym + accent
            custom_path.write_text("書斎\tショサイ\nJR\tジェイア'ール\n", encoding="utf-8")
            self.assertEqual(watcher.sync(reader), 2)
            self.assertEqual(reader.words.readings["書斎"], "ショサイ")
            self.assertEqual(reader.words.readings["JR"], "ジェイア'ール")
            self.assertEqual(reader.words.readings["hello"], "ハロー")

            # 3. Edit file (bump mtime/size)
            custom_path.write_text("chibi-yomi-words 3\n書斎\tショ'サイ\n", encoding="utf-8")
            st = custom_path.stat()
            os.utime(custom_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            self.assertEqual(watcher.sync(reader), 1)
            self.assertEqual(reader.words.readings["書斎"], "ショ'サイ")
            self.assertNotIn("JR", reader.words.readings)

            # 4. Delete file -> cleanly reverts to base_words
            custom_path.unlink()
            self.assertEqual(watcher.sync(reader), 0)
            self.assertIs(reader.words, base_words)
            self.assertEqual(reader.words.readings, {"hello": "ハロー"})

    @unittest.skipUnless(HAS_CHIBI_YOMI, "chibi_yomi not installed in this environment")
    def test_real_chibi_yomi_words_v3_entry_compatibility(self) -> None:
        assert _real_chibi_yomi_words is not None
        entries, skipped = parse_custom_words_lines(
            [
                "chibi-yomi-words 3",
                "書斎\tショサイ",
                "玄関\tゲ'ンカン",
                "JR\tジェイア'ール",
                "Suica\tス'イカ",
                "bad\tひらがな",
            ],
            validator=_real_chibi_yomi_words.entry,
        )
        self.assertEqual(skipped, 1)
        self.assertEqual(len(entries), 4)
        # Ensure our fallback validator agrees on valid cases
        for word, reading in entries:
            self.assertEqual(validate_words_v3_entry(word, reading)[1], reading)


if __name__ == "__main__":
    unittest.main()
