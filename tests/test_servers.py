"""Unit tests for Kanaria STT, Haas STT, Chibi TTS server logic, and healthcheck without heavy ML deps."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
REQUIRE_FULL = os.environ.get("REQUIRE_FULL_TESTS", "").strip().lower() in ("1", "true", "yes")

from wyoming_ja_common.healthcheck import resolve_healthcheck_port, run_healthcheck
from wyoming_ja_common.text_cleaner import build_text_cleaner_config
from wyoming_ja_common.watchers import HotReloadFileList


def _build_stub_modules() -> dict[str, types.ModuleType]:
    """Build lightweight stub modules for wyoming/huggingface_hub/torch/chibi_* so server.py can be imported."""

    class _FakeEvent:
        def __init__(self, event_type: str, data: dict | None = None, payload: bytes | None = None) -> None:
            self.type = event_type
            self.data = data or {}
            self.payload = payload

    def _make_event_cls(event_type: str):
        class _Cls:
            _etype = event_type

            def __init__(self, **kwargs) -> None:
                for k, v in kwargs.items():
                    setattr(self, k, v)
                self._kwargs = kwargs

            @classmethod
            def is_type(cls, t: str) -> bool:
                return t == cls._etype

            @classmethod
            def from_event(cls, ev: _FakeEvent):
                return cls(**ev.data)

            def event(self) -> _FakeEvent:
                return _FakeEvent(self._etype, dict(self._kwargs))

        return _Cls

    class _FakeAsyncEventHandler:
        def __init__(self, *args, **kwargs) -> None:
            self.written_events: list[_FakeEvent] = []

        async def write_event(self, event: _FakeEvent) -> None:
            self.written_events.append(event)

    class _FakeAsyncServer:
        @classmethod
        def from_uri(cls, uri: str):
            return cls()

    class _FakeVoice:
        def __init__(self, name: str | None = None) -> None:
            self.name = name

    class _FakeSynthesize(_make_event_cls("synthesize")):
        def __init__(self, text: str = "", voice=None) -> None:
            if isinstance(voice, dict):
                voice = _FakeVoice(voice.get("name"))
            super().__init__(text=text, voice=voice)

    class _NothingToRead(ValueError):
        pass

    class _NothingToSay(ValueError):
        pass

    wyoming_mod = types.ModuleType("wyoming")
    wyoming_event = types.ModuleType("wyoming.event")
    wyoming_event.Event = _FakeEvent

    wyoming_asr = types.ModuleType("wyoming.asr")
    wyoming_asr.Transcribe = _make_event_cls("transcribe")
    wyoming_asr.Transcript = _make_event_cls("transcript")

    wyoming_audio = types.ModuleType("wyoming.audio")
    wyoming_audio.AudioStart = _make_event_cls("audio-start")
    wyoming_audio.AudioChunk = _make_event_cls("audio-chunk")
    wyoming_audio.AudioStop = _make_event_cls("audio-stop")

    wyoming_info = types.ModuleType("wyoming.info")
    wyoming_info.Describe = _make_event_cls("describe")
    wyoming_info.Info = _make_event_cls("info")
    wyoming_info.AsrModel = _make_event_cls("asr-model")
    wyoming_info.AsrProgram = _make_event_cls("asr-program")
    wyoming_info.TtsProgram = _make_event_cls("tts-program")
    wyoming_info.TtsVoice = _make_event_cls("tts-voice")
    wyoming_info.Attribution = _make_event_cls("attribution")

    wyoming_ping = types.ModuleType("wyoming.ping")
    wyoming_ping.Ping = _make_event_cls("ping")
    wyoming_ping.Pong = _make_event_cls("pong")

    wyoming_server = types.ModuleType("wyoming.server")
    wyoming_server.AsyncEventHandler = _FakeAsyncEventHandler
    wyoming_server.AsyncServer = _FakeAsyncServer

    wyoming_tts = types.ModuleType("wyoming.tts")
    wyoming_tts.Synthesize = _FakeSynthesize

    hf_mod = types.ModuleType("huggingface_hub")
    hf_mod.hf_hub_download = lambda **kwargs: ""

    torch_mod = types.ModuleType("torch")
    torch_mod.inference_mode = contextlib.nullcontext
    torch_mod.set_num_threads = lambda n: None

    chibi_yomi_mod = types.ModuleType("chibi_yomi")
    chibi_yomi_mod.NothingToRead = _NothingToRead

    chibi_tts_mod = types.ModuleType("chibi_tts")
    chibi_tts_infer = types.ModuleType("chibi_tts.infer")
    chibi_tts_infer.NothingToSay = _NothingToSay
    chibi_tts_infer.load = lambda *a, **kw: None
    chibi_tts_infer.speak = lambda model, yomi, text, voice, speed=1.0: ([], [])
    chibi_tts_text = types.ModuleType("chibi_tts.text")
    chibi_tts_text.reader = lambda *a, **kw: None
    chibi_tts_mod.infer = chibi_tts_infer
    chibi_tts_mod.text = chibi_tts_text

    return {
        "wyoming": wyoming_mod,
        "wyoming.event": wyoming_event,
        "wyoming.asr": wyoming_asr,
        "wyoming.audio": wyoming_audio,
        "wyoming.info": wyoming_info,
        "wyoming.ping": wyoming_ping,
        "wyoming.server": wyoming_server,
        "wyoming.tts": wyoming_tts,
        "huggingface_hub": hf_mod,
        "torch": torch_mod,
        "chibi_yomi": chibi_yomi_mod,
        "chibi_tts": chibi_tts_mod,
        "chibi_tts.infer": chibi_tts_infer,
        "chibi_tts.text": chibi_tts_text,
    }


def _load_service_module(service_dir: str, module_name: str):
    stubs = _build_stub_modules()
    server_path = REPO_ROOT / service_dir / "server.py"
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(module_name, server_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, stubs


class TestHealthcheck(unittest.TestCase):
    def test_resolve_healthcheck_port(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PORT", None)
            self.assertEqual(resolve_healthcheck_port(10200), 10200)
        with mock.patch.dict(os.environ, {"PORT": "10301"}, clear=False):
            self.assertEqual(resolve_healthcheck_port(10300), 10301)
        with mock.patch.dict(os.environ, {"PORT": "invalid"}, clear=False):
            self.assertEqual(resolve_healthcheck_port(10300), 10300)

    def test_run_healthcheck_probe(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(2)

        def _serve_once(reply: bytes) -> None:
            conn, _ = srv.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(reply)

        try:
            t = threading.Thread(
                target=_serve_once,
                args=(b'{"type":"info","data":{"name":"chibi-tts"}}\n',),
                daemon=True,
            )
            t.start()
            self.assertEqual(run_healthcheck(port, b"chibi-tts"), 0)
            t.join(timeout=2)

            t2 = threading.Thread(
                target=_serve_once,
                args=(b'{"type":"info","data":{"name":"other"}}\n',),
                daemon=True,
            )
            t2.start()
            self.assertEqual(run_healthcheck(port, b"chibi-tts"), 1)
            t2.join(timeout=2)
        finally:
            srv.close()

        # Closed port returns 1
        self.assertEqual(run_healthcheck(port, b"chibi-tts"), 1)


class TestKanariaServer(unittest.TestCase):
    def _require_numpy(self) -> None:
        if not HAS_NUMPY:
            if REQUIRE_FULL:
                self.fail("REQUIRE_FULL_TESTS=1 but numpy is not installed")
            self.skipTest("numpy not installed in this environment")

    def test_prepare_hotwords_file(self) -> None:
        self._require_numpy()
        mod, _ = _load_service_module("wyoming-kanaria-stt", "kanaria_server_test")
        with tempfile.TemporaryDirectory() as tmp:
            tokens_path = Path(tmp) / "tokens.txt"
            tokens_path.write_text(
                "<blk> 0\nタイ 1\nマー 2\n人 3\n感 4\n書 5\n斎 6\n",
                encoding="utf-8",
            )
            raw_hw = Path(tmp) / "hotwords.txt"
            raw_hw.write_text(
                "# comment\nタイマー :2.5\n人感\n未知文字語 :2.0\n",
                encoding="utf-8",
            )
            out_path = Path(tmp) / "prepared.txt"
            res = mod.prepare_hotwords_file(
                raw_hw,
                tokens_path,
                out_path,
                extra_phrases=("タイマー", "書斎", "未知"),
                extra_score=1.5,
            )
            self.assertEqual(res, out_path)
            lines = out_path.read_text(encoding="utf-8").splitlines()
            # Manual priority: タイマー keeps :2.5, 人感 has no explicit score, 書斎 gets :1.5, OOV skipped
            self.assertEqual(lines, ["タイ マー :2.5", "人 感", "書 斎 :1.5"])

    def test_kanaria_handler_events_buffer_cap_and_fail_open(self) -> None:
        self._require_numpy()
        import numpy as np

        mod, stubs = _load_service_module("wyoming-kanaria-stt", "kanaria_handler_test")
        info = stubs["wyoming.info"].Info(name="kanaria")
        received_len: list[int] = []

        class _FakeEngine:
            name = "fake"

            def recognize(self, samples: np.ndarray) -> str:
                received_len.append(samples.size)
                return "大麻を十五分にセット。"

        handler = mod.KanariaSttEventHandler(
            info,
            _FakeEngine(),
            "kanaria-fake",
            asyncio.Lock(),
            False,
            build_text_cleaner_config({"normalize_text": True, "replacements": ["大麻 => タイマー"]}),
            None,
            None,
            None,
        )
        # Describe & Ping
        asyncio.run(handler.handle_event(stubs["wyoming.info"].Describe().event()))
        asyncio.run(handler.handle_event(stubs["wyoming.ping"].Ping(text="hi").event()))
        self.assertEqual(handler.written_events[0].type, "info")
        self.assertEqual(handler.written_events[1].type, "pong")

        # Buffer cap test: set override to 4000 bytes (2000 samples = 0.125s at 16kHz), send 10000 bytes
        handler._max_audio_bytes_override = 4000
        tone = (0.3 * np.sin(np.linspace(0, 20, 5000)) * 32767.0).astype("<i2").tobytes()
        asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioStart(rate=16000, width=2, channels=1).event()))
        asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioChunk(rate=16000, width=2, channels=1, audio=tone[:3000]).event()))
        asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioChunk(rate=16000, width=2, channels=1, audio=tone[3000:]).event()))
        self.assertEqual(len(handler._audio), 4000)
        self.assertTrue(handler._audio_truncated)

        asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioStop().event()))
        self.assertEqual(handler.written_events[-1].type, "transcript")
        self.assertEqual(handler.written_events[-1].data["text"], "タイマーを十五分にセット")
        self.assertFalse(handler._audio_truncated)

        # Inference error fails open with empty Transcript
        class _BoomEngine:
            name = "boom"

            def recognize(self, samples):
                raise RuntimeError("boom")

        handler.engine = _BoomEngine()
        asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioChunk(rate=16000, width=2, channels=1, audio=tone[:3000]).event()))
        with self.assertLogs("wyoming_kanaria_stt", level="ERROR") as cm:
            asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioStop().event()))
        self.assertTrue(any("Transcription failed" in msg for msg in cm.output))
        self.assertEqual(handler.written_events[-1].type, "transcript")
        self.assertEqual(handler.written_events[-1].data["text"], "")


class TestHaasServer(unittest.TestCase):
    def _require_numpy(self) -> None:
        if not HAS_NUMPY:
            if REQUIRE_FULL:
                self.fail("REQUIRE_FULL_TESTS=1 but numpy is not installed")
            self.skipTest("numpy not installed in this environment")

    def test_multipart_form_focus_voice_and_cmd(self) -> None:
        self._require_numpy()
        mod, _ = _load_service_module("wyoming-haas-stt", "haas_server_test")

        body, content_type = mod.build_multipart_form(
            fields=[("model", "Haas-ja-v1.5"), ("keywords[]", "タイマー=タイマー"), ("keywords[]", "書斎=ショサイ")],
            file_field="file",
            filename="audio.wav",
            file_bytes=b"RIFFdemo",
        )
        self.assertIn("multipart/form-data; boundary=", content_type)
        self.assertIn(b'name="keywords[]"\r\n\r\n' + "タイマー=タイマー".encode("utf-8"), body)
        self.assertIn(b'name="keywords[]"\r\n\r\n' + "書斎=ショサイ".encode("utf-8"), body)
        self.assertIn(b"RIFFdemo", body)

        backend = mod.SpeechCppBackend(
            model_path=Path("/data/models/Haas.gguf"),
            quantization="q4_k",
            transcript_mode="intended",
            threads=4,
            focus_voice_path=Path("/data/voices/focus.gguf"),
        )
        cmd = backend._build_cmd()
        self.assertIn("--transcript-mode", cmd)
        self.assertIn("intended", cmd)
        self.assertIn("--add-voice", cmd)
        self.assertIn("focus=/data/voices/focus.gguf", cmd)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            model_path = Path(tmp) / "Haas.gguf"
            model_path.write_bytes(b"model")
            gguf = Path(tmp) / "speaker.gguf"
            wav = Path(tmp) / "speaker.wav"

            # Neither exists -> None (Fail-open)
            self.assertIsNone(mod.prepare_focus_voice(model_path, data_dir, gguf, wav))

            # Prebuilt speaker.gguf takes precedence
            gguf.write_bytes(b"gguf-data")
            self.assertEqual(mod.prepare_focus_voice(model_path, data_dir, gguf, wav), gguf)

            # speaker.wav enrollment with cache reuse
            gguf.unlink()
            wav.write_bytes(b"wav-data")

            def _fake_run(args, **kwargs):
                Path(args[-1]).write_bytes(b"enrolled-gguf")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch.object(mod.subprocess, "run", side_effect=_fake_run) as m_run:
                v1 = mod.prepare_focus_voice(model_path, data_dir, gguf, wav)
                self.assertEqual(v1, data_dir / "voices" / "focus.gguf")
                self.assertEqual(m_run.call_count, 1)
                # Second call reuses cache without invoking subprocess
                v2 = mod.prepare_focus_voice(model_path, data_dir, gguf, wav)
                self.assertEqual(v2, v1)
                self.assertEqual(m_run.call_count, 1)

    def test_haas_handler_buffer_cap_and_fail_open(self) -> None:
        self._require_numpy()
        import numpy as np

        mod, stubs = _load_service_module("wyoming-haas-stt", "haas_handler_test")
        info = stubs["wyoming.info"].Info(name="haas")

        class _FakeBackend:
            transcript_mode = "intended"
            quantization = "q4_k"

            def transcribe_wav(self, wav_bytes: bytes, keywords: list[str]) -> str:
                return "明日の天気は?"

        with tempfile.TemporaryDirectory() as tmp:
            kw_watcher = HotReloadFileList(Path(tmp) / "keywords.txt")
            handler = mod.HaasSttEventHandler(
                info,
                _FakeBackend(),
                "haas-fake",
                build_text_cleaner_config({"normalize_text": True}),
                None,
                [],
                kw_watcher,
                None,
                False,
                None,
            )
            handler._max_audio_bytes_override = 4000
            tone = (0.3 * np.sin(np.linspace(0, 20, 5000)) * 32767.0).astype("<i2").tobytes()
            asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioStart(rate=16000, width=2, channels=1).event()))
            asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioChunk(rate=16000, width=2, channels=1, audio=tone).event()))
            self.assertEqual(len(handler._audio_buf), 4000)
            self.assertTrue(handler._audio_truncated)

            asyncio.run(handler.handle_event(stubs["wyoming.audio"].AudioStop().event()))
            self.assertEqual(handler.written_events[-1].type, "transcript")
            self.assertEqual(handler.written_events[-1].data["text"], "明日の天気は")


class TestChibiTtsServer(unittest.TestCase):
    def _require_numpy(self) -> None:
        if not HAS_NUMPY:
            if REQUIRE_FULL:
                self.fail("REQUIRE_FULL_TESTS=1 but numpy is not installed")
            self.skipTest("numpy not installed in this environment")

    def test_wsola_time_stretch_and_empty_speech_errors(self) -> None:
        self._require_numpy()
        import numpy as np

        mod, stubs = _load_service_module("wyoming-chibi-tts", "chibi_server_test")

        # WSOLA speed=1.0 bypass, speed=1.5 shorter, speed=0.75 longer
        t = np.linspace(0, 1.0, 24000, endpoint=False, dtype=np.float32)
        wave = 0.4 * np.sin(2.0 * np.pi * 220.0 * t).astype(np.float32)
        self.assertEqual(mod.wsola_time_stretch(wave, speed=1.0).size, wave.size)

        fast = mod.wsola_time_stretch(wave, speed=1.5)
        slow = mod.wsola_time_stretch(wave, speed=0.75)
        self.assertTrue(np.isfinite(fast).all() and np.isfinite(slow).all())
        self.assertLessEqual(float(np.max(np.abs(fast))), 1.0)
        self.assertAlmostEqual(fast.size / wave.size, 1.0 / 1.5, delta=0.08)
        self.assertAlmostEqual(slow.size / wave.size, 1.0 / 0.75, delta=0.08)

        # Empty/whitespace text returns empty PCM without calling speak_tts
        pcm_empty, _ = mod.synthesize_pcm(None, None, "   ", "mio")
        self.assertEqual(pcm_empty, b"")

        # Both NothingToSay and NothingToRead are caught cleanly
        NothingToSay = stubs["chibi_tts.infer"].NothingToSay
        NothingToRead = stubs["chibi_yomi"].NothingToRead
        self.assertIn(NothingToSay, mod._EMPTY_SPEECH_ERRORS)
        self.assertIn(NothingToRead, mod._EMPTY_SPEECH_ERRORS)

        def _raise_nothing_to_say(*a, **kw):
            raise NothingToSay("only emoji")

        def _raise_nothing_to_read(*a, **kw):
            raise NothingToRead("no kana")

        with mock.patch.object(mod, "speak_tts", side_effect=_raise_nothing_to_say):
            pcm1, _ = mod.synthesize_pcm(None, None, "😀🔔", "mio")
            self.assertEqual(pcm1, b"")

        with mock.patch.object(mod, "speak_tts", side_effect=_raise_nothing_to_read):
            pcm2, _ = mod.synthesize_pcm(None, None, "...", "mio")
            self.assertEqual(pcm2, b"")

    def test_chibi_handler_events_and_voice_fallback(self) -> None:
        self._require_numpy()
        import numpy as np

        mod, stubs = _load_service_module("wyoming-chibi-tts", "chibi_handler_test")
        info = stubs["wyoming.info"].Info(name="chibi-tts")
        called_voices: list[str] = []

        def _fake_speak(model, yomi, text, voice, **kwargs):
            called_voices.append(voice)
            return np.zeros(4800, dtype=np.float32), []

        handler = mod.ChibiTtsEventHandler(
            info,
            None,
            None,
            ["mio", "yamato"],
            "mio",
            1.0,
            "speed",
            asyncio.Lock(),
        )
        with mock.patch.object(mod, "speak_tts", side_effect=_fake_speak):
            ev = stubs["wyoming.tts"].Synthesize(text="テストです。", voice={"name": "unknown_voice"}).event()
            asyncio.run(handler.handle_event(ev))

        self.assertEqual(called_voices, ["mio"])
        types_sent = [e.type for e in handler.written_events]
        self.assertEqual(types_sent[0], "audio-start")
        self.assertEqual(types_sent[-1], "audio-stop")
        self.assertIn("audio-chunk", types_sent)

    def test_chibi_dynamic_voices_streaming_prosody_hotreload_and_jsonl(self) -> None:
        self._require_numpy()
        import json
        import numpy as np
        from wyoming_ja_common.transcript_logger import TtsUtteranceJsonlLogger

        mod, stubs = _load_service_module("wyoming-chibi-tts", "chibi_phase2_test")
        info = stubs["wyoming.info"].Info(name="chibi-tts")

        # Dynamic voice discovery from model.config.voices + fallback
        model = types.SimpleNamespace(
            config=types.SimpleNamespace(voices=["mio", "yamato", "custom_spk"], max_tokens=200)
        )
        self.assertEqual(mod.resolve_available_voices(model), ["mio", "yamato", "custom_spk"])
        self.assertEqual(mod.resolve_available_voices(types.SimpleNamespace()), ["mio", "yamato"])

        # Wire stub stage APIs for sentence-level streaming
        utterance_calls: list[dict[str, object]] = []

        def _fake_sentences(text: str) -> list[str]:
            return [s.strip() for s in text.split("。") if s.strip()]

        def _fake_finished(text: str) -> str:
            return text if text.endswith("。") else text + "。"

        def _fake_model_input(symbols, pitch):
            return symbols, tuple(range(len(symbols))), pitch

        def _fake_utterance(m, ids, stress, voice, speed=1.0, pitch_shift=0.0, seed=0, pitch_range=1.0):
            utterance_calls.append(
                {
                    "voice": voice,
                    "speed": speed,
                    "pitch_shift": pitch_shift,
                    "pitch_range": pitch_range,
                    "seed": seed,
                }
            )
            return np.full(2400, 0.25, dtype=np.float32), {}

        stubs["chibi_tts.text"].sentences = _fake_sentences
        stubs["chibi_tts.text"].finished = _fake_finished
        stubs["chibi_tts.text"].shorter = lambda s: [s[: len(s) // 2], s[len(s) // 2 :]]
        stubs["chibi_tts.text"].model_input = _fake_model_input
        stubs["chibi_tts.infer"].utterance = _fake_utterance
        stubs["chibi_tts.infer"].TOKEN_MARGIN = 12

        class _FakeWords:
            def __init__(self, d: dict[str, str]) -> None:
                self.readings = dict(d)

            def with_words(self, entries: list[tuple[str, str]]) -> "_FakeWords":
                merged = dict(self.readings)
                for w, r in entries:
                    merged[w] = r
                return _FakeWords(merged)

        read_inputs: list[str] = []

        class _FakeYomi:
            def __init__(self) -> None:
                self.words = _FakeWords({"hello": "ハロー"})

            def read(self, piece: str):
                read_inputs.append(piece)
                return types.SimpleNamespace(
                    tokens=f"TOKEN:{piece}",
                    symbols=("<bos>", "a", "<eos>"),
                    pitch=(0, 1, 0),
                )

        with tempfile.TemporaryDirectory() as tmp:
            custom_path = Path(tmp) / "custom_words.tsv"
            custom_path.write_text("書斎\tショサイ\n", encoding="utf-8")
            log_path = Path(tmp) / "chibi-utterances.jsonl"

            yomi = _FakeYomi()
            watcher = mod.HotReloadCustomWords(custom_path, yomi.words)
            utterance_logger = TtsUtteranceJsonlLogger(log_path, enabled=True)

            handler = mod.ChibiTtsEventHandler(
                info,
                model,
                yomi,
                mod.resolve_available_voices(model),
                "mio",
                1.1,
                "speed",
                asyncio.Lock(),
                pitch_range=1.2,
                pitch_shift=0.058,
                preprocess_text=True,
                stream_sentences=True,
                sentence_pause_ms=100,
                log_readings=True,
                custom_words_watcher=watcher,
                utterance_logger=utterance_logger,
            )

            ev = stubs["wyoming.tts"].Synthesize(
                text="最低-0.3℃です。アラームは07:30です。",
                voice={"name": "custom_spk"},
            ).event()
            asyncio.run(handler.handle_event(ev))

            # Hot reload applied custom_words.tsv
            self.assertEqual(yomi.words.readings["書斎"], "ショサイ")
            # Preprocessing converted -0.3℃ and 07:30 before yomi.read()
            self.assertEqual(read_inputs, ["最低マイナス0.3度です", "アラームは7時30分です"])
            # Streaming called utterance() twice with prosody params and incrementing seeds
            self.assertEqual(len(utterance_calls), 2)
            self.assertEqual(utterance_calls[0]["voice"], "custom_spk")
            self.assertEqual(utterance_calls[0]["pitch_range"], 1.2)
            self.assertEqual(utterance_calls[0]["pitch_shift"], 0.058)
            self.assertEqual(utterance_calls[0]["seed"], 0)
            self.assertEqual(utterance_calls[1]["seed"], 1)

            # Audio chunks include 2 sentences (2400*2*2=9600B) + 100ms pause (2400*2=4800B) = 14400B
            total_pcm = sum(len(e.data["audio"]) for e in handler.written_events if e.type == "audio-chunk")
            self.assertEqual(total_pcm, (2400 + 2400 + 2400) * 2)

            # Persistent JSONL utterance log recorded full entry + Reading.tokens
            rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["voice"], "custom_spk")
            self.assertEqual(rows[0]["sentences"], 2)
            self.assertTrue(rows[0]["changed"])
            self.assertEqual(rows[0]["status"], "ok")
            self.assertEqual(
                rows[0]["readings"],
                ["TOKEN:最低マイナス0.3度です", "TOKEN:アラームは7時30分です"],
            )

            # Emoji-only input hits empty_fallback without calling utterance()
            handler.written_events.clear()
            ev_empty = stubs["wyoming.tts"].Synthesize(text="😀🔔✨", voice={"name": "mio"}).event()
            asyncio.run(handler.handle_event(ev_empty))
            self.assertEqual(len(utterance_calls), 2)
            rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[-1]["status"], "empty_fallback")
            self.assertEqual(rows[-1]["sentences"], 0)


if __name__ == "__main__":
    unittest.main()
