from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

from wyoming_ja_common.text_cleaner import (
    HotReloadReplaceRules,
    SudachiPostProcessor,
    build_text_cleaner_config,
    clean_transcript,
    load_active_keywords,
    parse_replacement_entry,
)
from wyoming_ja_common.watchers import HotReloadFileList

HAS_SUDACHI = importlib.util.find_spec("sudachipy") is not None


class TestTextCleaner(unittest.TestCase):
    def test_parse_replacement_entry(self) -> None:
        self.assertIsNone(parse_replacement_entry("# comment"))
        self.assertIsNone(parse_replacement_entry("   "))
        r1 = parse_replacement_entry("残りしか => 残り時間")
        self.assertIsNotNone(r1)
        assert r1 is not None
        self.assertEqual((r1.src, r1.dst, r1.regex), ("残りしか", "残り時間", None))

        r2 = parse_replacement_entry("大麻\tタイマー")
        assert r2 is not None
        self.assertEqual((r2.src, r2.dst), ("大麻", "タイマー"))

        r3 = parse_replacement_entry("re:(\\d+)ふん => \\1分")
        assert r3 is not None and r3.regex is not None
        self.assertEqual(r3.regex.sub(r3.dst, "3ふん"), "3分")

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
        # Decimal point preserved, trailing period removed
        self.assertEqual(clean_transcript("24.5度にして。", cfg), "24.5度にして")

    def test_hot_reload_replace_and_keywords(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rep = Path(tmp) / "replace.tsv"
            rep.write_text("あかり\t照明\n", encoding="utf-8")
            watcher = HotReloadReplaceRules(rep)
            cfg = build_text_cleaner_config({"normalize_text": True, "replacements": []})
            self.assertEqual(clean_transcript("あかりをつけて", cfg, replace_watcher=watcher), "照明をつけて")

            rep.write_text("あかり\t電気\n", encoding="utf-8")
            # Bump mtime/size explicitly by ensuring different content length
            rep.write_text("あかり\tリビング照明\n", encoding="utf-8")
            self.assertEqual(
                clean_transcript("あかりをつけて", cfg, replace_watcher=watcher),
                "リビング照明をつけて",
            )

            kw_file = Path(tmp) / "keywords.txt"
            kw_file.write_text("# header\nタイマー=タイマー,タイマ\n", encoding="utf-8")
            kw_watcher = HotReloadFileList(kw_file)
            merged = load_active_keywords(["エアコン=エアコン"], kw_watcher)
            self.assertEqual(merged, ["エアコン=エアコン", "タイマー=タイマー,タイマ"])

    @unittest.skipUnless(HAS_SUDACHI, "sudachipy not installed in this environment")
    def test_sudachi_filler_and_reading_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hw = Path(tmp) / "hotwords.txt"
            hw.write_text("タイマー :2.0\n", encoding="utf-8")
            proc = SudachiPostProcessor(
                enable_filler=True,
                enable_reading_fix=True,
                enable_fuzzy_fix=True,
                hotwords_candidates=(hw,),
            )
            self.assertTrue(proc.available)
            self.assertNotIn("えーと", proc.process("えーと、電気をつけて"))
            self.assertIn("タイマー", proc.process("大麻を3分にセット"))


if __name__ == "__main__":
    unittest.main()
