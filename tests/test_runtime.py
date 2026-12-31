from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

from wyoming_ja_common.runtime import (
    detect_runtime_mode,
    load_config,
    parse_bool,
    parse_str_list,
    resolve_bind_host_port,
    resolve_stt_paths,
    resolve_tts_custom_words_path,
)


class TestRuntime(unittest.TestCase):
    def test_parse_bool(self) -> None:
        for val in ("true", "TRUE", "1", "yes", "on", True, 1):
            self.assertTrue(parse_bool(val, default=False))
        for val in ("false", "FALSE", "0", "no", "off", "", False, 0):
            self.assertFalse(parse_bool(val, default=True))
        self.assertTrue(parse_bool("unknown", default=True))

    def test_parse_str_list(self) -> None:
        self.assertEqual(parse_str_list('["a", "b", ""]'), ["a", "b"])
        self.assertEqual(parse_str_list("えーと, あのー", sep=","), ["えーと", "あのー"])
        self.assertEqual(parse_str_list("foo => bar\nbaz => qux", sep="\n"), ["foo => bar", "baz => qux"])
        self.assertEqual(parse_str_list("   "), [])

    def test_detect_runtime_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "options.json"
            present = Path(tmp) / "present.json"
            present.write_text("{}", encoding="utf-8")

            self.assertEqual(detect_runtime_mode(missing, env={}), "docker")
            self.assertEqual(detect_runtime_mode(present, env={}), "ha_addon")
            self.assertEqual(
                detect_runtime_mode(missing, env={"SUPERVISOR_TOKEN": "tok"}),
                "ha_addon",
            )
            self.assertEqual(
                detect_runtime_mode(present, env={"APP_MODE": "docker"}),
                "docker",
            )
            self.assertEqual(
                detect_runtime_mode(missing, env={"APP_MODE": "ha_addon"}),
                "ha_addon",
            )

    def test_load_config_dual_mode_precedence(self) -> None:
        defaults = {
            "threads": 2,
            "speed": 1.0,
            "debug": False,
            "voice": "mio",
            "fillers": ["a"],
        }
        env_specs = {
            "threads": ("THREADS", "int"),
            "speed": ("SPEED", "float"),
            "debug": ("DEBUG", "bool"),
            "voice": ("DEFAULT_VOICE", "str_strip"),
            "fillers": ("FILLERS", "list_comma"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            opt_path = Path(tmp) / "options.json"
            opt_path.write_text(
                json.dumps({"threads": 4, "voice": "yamato", "debug": True}),
                encoding="utf-8",
            )

            # HA add-on mode reads options.json
            cfg, mode = load_config(defaults, env_specs=env_specs, options_path=opt_path, env={})
            self.assertEqual(mode, "ha_addon")
            self.assertEqual(cfg["threads"], 4)
            self.assertEqual(cfg["voice"], "yamato")
            self.assertTrue(cfg["debug"])

            # Explicit env overrides options.json in HA add-on mode; empty typed env is ignored
            cfg, mode = load_config(
                defaults,
                env_specs=env_specs,
                options_path=opt_path,
                env={"THREADS": "6", "SPEED": "", "DEBUG": "false"},
            )
            self.assertEqual(mode, "ha_addon")
            self.assertEqual(cfg["threads"], 6)
            self.assertEqual(cfg["speed"], 1.0)
            self.assertFalse(cfg["debug"])

            # Docker mode ignores options.json when APP_MODE=docker
            cfg, mode = load_config(
                defaults,
                env_specs=env_specs,
                options_path=opt_path,
                env={"APP_MODE": "docker", "THREADS": "3", "FILLERS": '["x","y"]'},
            )
            self.assertEqual(mode, "docker")
            self.assertEqual(cfg["threads"], 3)
            self.assertEqual(cfg["voice"], "mio")
            self.assertEqual(cfg["fillers"], ["x", "y"])

    def test_resolve_bind_host_port(self) -> None:
        self.assertEqual(resolve_bind_host_port(10300, env={}), ("0.0.0.0", 10300))
        self.assertEqual(
            resolve_bind_host_port(10300, env={"HOST": "127.0.0.1", "PORT": "10301"}),
            ("127.0.0.1", 10301),
        )
        self.assertEqual(
            resolve_bind_host_port(10300, env={"PORT": "99999"}),
            ("0.0.0.0", 10300),
        )

    def test_resolve_stt_paths_dual_mode(self) -> None:
        data_dir = Path("/data")

        ha_kanaria = resolve_stt_paths("ha_addon", "kanaria", data_dir, env={})
        self.assertEqual(
            ha_kanaria.hotwords_candidates,
            (Path("/share/stt-dic/hotwords.txt"), Path("/share/kanaria-stt/hotwords.txt")),
        )
        self.assertEqual(
            ha_kanaria.replace_candidates,
            (Path("/share/stt-dic/replace.tsv"), Path("/share/kanaria-stt/replace.tsv")),
        )
        self.assertEqual(
            ha_kanaria.transcripts_log_path,
            Path("/share/kanaria-stt/transcripts.jsonl"),
        )

        ha_haas = resolve_stt_paths("ha_addon", "haas", data_dir, env={})
        self.assertEqual(ha_haas.speaker_wav_path, Path("/share/haas-stt/speaker.wav"))
        self.assertEqual(ha_haas.transcripts_log_path, Path("/share/haas-stt/transcripts.jsonl"))

        docker_paths = resolve_stt_paths(
            "docker",
            "haas",
            Path("/srv/data"),
            env={"TRANSCRIPTS_LOG_FILE": "/logs/haas-transcripts.jsonl"},
        )
        self.assertEqual(docker_paths.hotwords_candidates, (Path("/dic/hotwords.txt"),))
        self.assertEqual(docker_paths.keywords_candidates, (Path("/dic/keywords.txt"),))
        self.assertEqual(docker_paths.replace_candidates, (Path("/dic/replace.tsv"),))
        self.assertEqual(docker_paths.speaker_wav_path, Path("/dic/speaker.wav"))
        self.assertEqual(docker_paths.speaker_gguf_path, Path("/dic/speaker.gguf"))
        self.assertEqual(docker_paths.transcripts_log_path, Path("/logs/haas-transcripts.jsonl"))
        self.assertEqual(docker_paths.ha_entities_cache_path, Path("/srv/data/ha_entities_cache.json"))

    def test_resolve_tts_custom_words_path(self) -> None:
        self.assertEqual(
            resolve_tts_custom_words_path("ha_addon", env={}),
            Path("/share/chibi-tts/custom_words.tsv"),
        )
        self.assertEqual(
            resolve_tts_custom_words_path("docker", env={}),
            Path("/dic/custom_words.tsv"),
        )
        self.assertEqual(
            resolve_tts_custom_words_path("docker", env={"DIC_DIR": "/custom-dic"}),
            Path("/custom-dic/custom_words.tsv"),
        )
        self.assertEqual(
            resolve_tts_custom_words_path(
                "ha_addon",
                env={"CUSTOM_WORDS_FILE": "/override/words.tsv"},
            ),
            Path("/override/words.tsv"),
        )

    def test_resolve_tts_paths_dual_mode(self) -> None:
        from wyoming_ja_common.runtime import resolve_tts_paths

        ha_paths = resolve_tts_paths("ha_addon", env={})
        self.assertEqual(ha_paths.custom_words_path, Path("/share/chibi-tts/custom_words.tsv"))
        self.assertEqual(ha_paths.utterances_log_path, Path("/share/chibi-tts/utterances.jsonl"))

        docker_paths = resolve_tts_paths("docker", env={})
        self.assertEqual(docker_paths.custom_words_path, Path("/dic/custom_words.tsv"))
        self.assertEqual(docker_paths.utterances_log_path, Path("/logs/chibi-utterances.jsonl"))

        override_paths = resolve_tts_paths(
            "docker",
            env={"LOG_DIR": "/var/log/wyoming", "UTTERANCES_LOG_FILE": "/tmp/custom.jsonl"},
        )
        self.assertEqual(override_paths.utterances_log_path, Path("/tmp/custom.jsonl"))


if __name__ == "__main__":
    unittest.main()
