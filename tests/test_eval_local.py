"""Unit tests for scripts/eval_local.py (Wyoming wire codec, waveform sanity, CER, diffing, mock E2E)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import struct
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_eval_module():
    path = REPO_ROOT / "scripts" / "eval_local.py"
    spec = importlib.util.spec_from_file_location("eval_local", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sine_pcm16(seconds: float, rate: int = 24000, amp: float = 0.25) -> bytes:
    n = int(rate * seconds)
    vals = [int(round(amp * 32767.0 * math.sin(2.0 * math.pi * 440.0 * i / rate))) for i in range(n)]
    return struct.pack(f"<{n}h", *vals)


class TestEvalLocal(unittest.TestCase):
    def test_cer_and_normalization(self) -> None:
        mod = _load_eval_module()
        self.assertEqual(mod.compute_cer("明日の天気は？", "明日の天気は"), 0.0)
        self.assertEqual(mod.compute_cer("Windows 11", "windows11"), 0.0)
        self.assertGreater(mod.compute_cer("タイマーの残り時間", "ダイバーの残り時間"), 0.0)
        self.assertEqual(mod.compute_cer("", ""), 0.0)

    def test_waveform_sanity_and_resampling(self) -> None:
        mod = _load_eval_module()

        good_pcm = _sine_pcm16(1.0, rate=24000, amp=0.25)
        ok_res = mod.analyze_pcm16_sanity(good_pcm, 24000, 1, text="十五分のタイマーです。", expect_audio=True)
        self.assertTrue(ok_res["sanity_ok"], ok_res)
        self.assertAlmostEqual(ok_res["duration_s"], 1.0, delta=0.01)

        # Silent audio for speech case fails sanity
        silent_pcm = b"\x00\x00" * 24000
        bad_quiet = mod.analyze_pcm16_sanity(silent_pcm, 24000, 1, text="テストです。", expect_audio=True)
        self.assertFalse(bad_quiet["sanity_ok"])
        self.assertTrue(any("too_quiet" in w for w in bad_quiet["warnings"]))

        # Boundary case expects brief silence -> passes
        short_silence = b"\x00\x00" * 2400  # 0.1s at 24kHz
        ok_boundary = mod.analyze_pcm16_sanity(short_silence, 24000, 1, text="😀🔔", expect_audio=False)
        self.assertTrue(ok_boundary["sanity_ok"], ok_boundary)

        # Resampling 24 kHz -> 16 kHz reduces sample count to 2/3
        pcm_16k = mod.resample_pcm16_to_16k_mono(good_pcm, 24000, 1)
        self.assertEqual(len(pcm_16k) // 2, 16000)

    def test_compare_reports_detects_regressions(self) -> None:
        mod = _load_eval_module()
        prev = {
            "tts_cases": [
                {
                    "id": "case_a",
                    "sanity_ok": True,
                    "ttfa_ms": 200.0,
                    "roundtrip": {"kanaria": {"cer": 0.05, "text": "テスト"}},
                }
            ]
        }
        curr = {
            "tts_cases": [
                {
                    "id": "case_a",
                    "sanity_ok": False,
                    "warnings": ["too_quiet"],
                    "ttfa_ms": 400.0,
                    "roundtrip": {"kanaria": {"cer": 0.30, "text": "別語"}},
                }
            ]
        }
        alerts = mod.compare_reports(curr, prev)
        self.assertTrue(any("[REGRESSION]" in a for a in alerts))
        self.assertTrue(any("[SLOWDOWN]" in a for a in alerts))
        self.assertTrue(any("[CER+" in a for a in alerts))

    def test_wyoming_wire_roundtrip_against_mock_servers(self) -> None:
        mod = _load_eval_module()

        async def _tts_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                ev = await mod.read_wyoming_event(reader, timeout=5.0)
                if ev is None:
                    return
                etype, data, _ = ev
                if etype == "describe":
                    await mod.write_wyoming_event(writer, "info", data={"tts": [{"name": "chibi-tts"}]})
                elif etype == "synthesize":
                    pcm = _sine_pcm16(0.5, rate=24000, amp=0.2)
                    await mod.write_wyoming_event(writer, "audio-start", data={"rate": 24000, "width": 2, "channels": 1})
                    await mod.write_wyoming_event(writer, "audio-chunk", data={"rate": 24000, "width": 2, "channels": 1}, payload=pcm)
                    await mod.write_wyoming_event(writer, "audio-stop")
            finally:
                writer.close()

        async def _stt_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while True:
                    ev = await mod.read_wyoming_event(reader, timeout=5.0)
                    if ev is None:
                        return
                    etype, _, _ = ev
                    if etype == "describe":
                        await mod.write_wyoming_event(writer, "info", data={"asr": [{"name": "mock-stt"}]})
                        return
                    if etype == "audio-stop":
                        await mod.write_wyoming_event(writer, "transcript", data={"text": "十五分のタイマーをセットしました"})
                        return
            finally:
                writer.close()

        async def _run() -> None:
            tts_srv = await asyncio.start_server(_tts_handler, "127.0.0.1", 0)
            stt_srv = await asyncio.start_server(_stt_handler, "127.0.0.1", 0)
            tts_port = tts_srv.sockets[0].getsockname()[1]
            stt_port = stt_srv.sockets[0].getsockname()[1]
            try:
                info = await mod.wyoming_describe("127.0.0.1", tts_port)
                self.assertIsNotNone(info)
                synth = await mod.wyoming_tts_synthesize("127.0.0.1", tts_port, "十五分のタイマーをセットしました。")
                self.assertGreater(len(synth["pcm"]), 0)
                pcm_16k = mod.resample_pcm16_to_16k_mono(synth["pcm"], synth["rate"], synth["channels"])
                stt = await mod.wyoming_stt_transcribe("127.0.0.1", stt_port, pcm_16k)
                self.assertEqual(stt["text"], "十五分のタイマーをセットしました")
                self.assertEqual(mod.compute_cer("十五分のタイマーをセットしました。", stt["text"]), 0.0)
            finally:
                tts_srv.close()
                stt_srv.close()
                await tts_srv.wait_closed()
                await stt_srv.wait_closed()

        asyncio.run(_run())

    def test_eval_cases_fixture_schema(self) -> None:
        cases_path = REPO_ROOT / "tests" / "fixtures" / "eval_cases.json"
        payload = json.loads(cases_path.read_text(encoding="utf-8"))
        cases = payload["cases"]
        self.assertGreaterEqual(len(cases), 8)
        ids = [c["id"] for c in cases]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate case IDs in eval_cases.json")
        self.assertTrue(any(not c["expect_audio"] for c in cases), "Include boundary non-speech cases")


if __name__ == "__main__":
    unittest.main()
