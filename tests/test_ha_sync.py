from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

from wyoming_ja_common.ha_sync import (
    SUPERVISOR_HA_WS_URL,
    HaEntitySyncManager,
    build_ha_ws_url,
    resolve_ha_ws_config,
)


class TestHaSync(unittest.TestCase):
    def test_build_ha_ws_url(self) -> None:
        self.assertEqual(build_ha_ws_url(""), "")
        self.assertEqual(
            build_ha_ws_url("http://homeassistant.local:8123"),
            "ws://homeassistant.local:8123/api/websocket",
        )
        self.assertEqual(
            build_ha_ws_url("https://ha.example.com/"),
            "wss://ha.example.com/api/websocket",
        )
        self.assertEqual(
            build_ha_ws_url("ws://192.168.1.10:8123/api/websocket"),
            "ws://192.168.1.10:8123/api/websocket",
        )
        self.assertEqual(
            build_ha_ws_url("http://ignored:8123", "wss://override.example/api/websocket"),
            "wss://override.example/api/websocket",
        )
        self.assertEqual(
            build_ha_ws_url("ws://supervisor/core/websocket"),
            "ws://supervisor/core/websocket",
        )

    def test_resolve_ha_ws_config(self) -> None:
        # Standalone Docker requires both HA_URL and HA_TOKEN
        self.assertIsNone(resolve_ha_ws_config("docker", env={}))
        self.assertIsNone(resolve_ha_ws_config("docker", env={"HA_URL": "http://ha:8123"}))
        self.assertIsNone(resolve_ha_ws_config("docker", env={"HA_TOKEN": "tok"}))
        self.assertEqual(
            resolve_ha_ws_config(
                "docker",
                env={"HA_URL": "http://ha:8123", "HA_TOKEN": "llat"},
            ),
            ("ws://ha:8123/api/websocket", "llat", "direct"),
        )
        # Standalone Docker ignores SUPERVISOR_TOKEN
        self.assertIsNone(
            resolve_ha_ws_config("docker", env={"SUPERVISOR_TOKEN": "sup"})
        )

        # HA add-on mode falls back to Supervisor proxy
        self.assertEqual(
            resolve_ha_ws_config("ha_addon", env={"SUPERVISOR_TOKEN": "sup"}),
            (SUPERVISOR_HA_WS_URL, "sup", "supervisor"),
        )
        # Direct credentials take precedence even in ha_addon mode if explicitly provided
        self.assertEqual(
            resolve_ha_ws_config(
                "ha_addon",
                env={
                    "SUPERVISOR_TOKEN": "sup",
                    "HA_URL": "https://ha.local",
                    "HA_TOKEN": "llat",
                },
            ),
            ("wss://ha.local/api/websocket", "llat", "direct"),
        )

    def test_sync_once_skips_without_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = HaEntitySyncManager(
                enabled=True,
                cache_path=Path(tmp) / "cache.json",
                mode="docker",
            )
            ok, changed = asyncio.run(mgr.sync_once())
            self.assertFalse(ok)
            self.assertFalse(changed)


if __name__ == "__main__":
    unittest.main()
