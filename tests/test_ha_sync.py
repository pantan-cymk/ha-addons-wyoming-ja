from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "shared"))

from wyoming_ja_common.ha_sync import (
    SUPERVISOR_HA_WS_URL,
    HaEntitySyncManager,
    _clean_ha_phrase,
    build_ha_ws_url,
    resolve_ha_ws_config,
)


class _FakeWebSocket:
    """Minimal scripted async WebSocket stub for testing fetch_exposed_terms."""

    def __init__(self, responses: list[dict], *, auth_invalid: bool = False) -> None:
        self._responses = list(responses)
        self._auth_invalid = auth_invalid
        self._queue: list[str] = [json.dumps({"type": "auth_required"})]
        self.sent: list[dict] = []

    async def __aenter__(self) -> _FakeWebSocket:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        msg_type = msg.get("type")
        if msg_type == "auth":
            if self._auth_invalid:
                self._queue.append(json.dumps({"type": "auth_invalid", "message": "Invalid access token"}))
            else:
                self._queue.append(json.dumps({"type": "auth_ok"}))
            return
        req_id = msg.get("id")
        for resp in self._responses:
            if resp.get("cmd") == msg_type:
                self._queue.append(
                    json.dumps(
                        {
                            "id": req_id,
                            "type": "result",
                            "success": resp.get("success", True),
                            "result": resp.get("result"),
                            "error": resp.get("error"),
                        }
                    )
                )
                return
        self._queue.append(json.dumps({"id": req_id, "type": "result", "success": False, "error": {"code": "unknown"}}))

    async def recv(self) -> str:
        return self._queue.pop(0)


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
        self.assertIsNone(
            resolve_ha_ws_config("docker", env={"SUPERVISOR_TOKEN": "sup"})
        )
        self.assertEqual(
            resolve_ha_ws_config("ha_addon", env={"SUPERVISOR_TOKEN": "sup"}),
            (SUPERVISOR_HA_WS_URL, "sup", "supervisor"),
        )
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

    def test_clean_ha_phrase_filters(self) -> None:
        self.assertEqual(_clean_ha_phrase("  リビング　照明 "), "リビング 照明")
        self.assertEqual(_clean_ha_phrase("ＡＩスピーカー"), "AIスピーカー")
        self.assertIsNone(_clean_ha_phrase(None))
        self.assertIsNone(_clean_ha_phrase("a"))  # too short (<2)
        self.assertIsNone(_clean_ha_phrase("あ" * 25))  # too long (>24)
        self.assertIsNone(_clean_ha_phrase("light.living_room"))  # entity_id
        self.assertIsNone(_clean_ha_phrase("12345"))  # pure digits
        self.assertIsNone(_clean_ha_phrase("---"))  # pure punct

    def test_cache_save_cold_boot_and_version_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "ha_entities_cache.json"
            mgr1 = HaEntitySyncManager(enabled=True, max_terms=3, cache_path=cache, mode="docker")
            self.assertEqual(mgr1.version, 0)
            self.assertTrue(mgr1._set_terms(["書斎", "リビング", "人感センサー", "余剰"]))
            self.assertEqual(mgr1.version, 1)
            self.assertEqual(mgr1.get_terms(), ("書斎", "リビング", "人感センサー"))
            self.assertTrue(cache.exists())

            # Identical update does not bump version
            self.assertFalse(mgr1._set_terms(["書斎", "リビング", "人感センサー"]))
            self.assertEqual(mgr1.version, 1)

            # Cold boot loads persisted cache
            mgr2 = HaEntitySyncManager(enabled=True, max_terms=3, cache_path=cache, mode="docker")
            self.assertEqual(mgr2.get_terms(), ("書斎", "リビング", "人感センサー"))
            self.assertEqual(mgr2.version, 1)

    def test_fetch_exposed_terms_priority_and_auth_fail_open(self) -> None:
        scripted_responses = [
            {
                "cmd": "homeassistant/expose_entity/list",
                "result": {
                    "exposed_entities": {
                        "light.study": {"conversation": True},
                        "switch.fan": {"conversation": True},
                        "sensor.hidden": {"conversation": False},
                    }
                },
            },
            {
                "cmd": "config/area_registry/list",
                "result": [
                    {"name": "書斎", "aliases": ["ワークスペース"]},
                    {"name": "123", "aliases": []},  # filtered out
                ],
            },
            {
                "cmd": "config/entity_registry/get_entries",
                "result": {
                    "light.study": {
                        "name": "デスクライト",
                        "aliases": ["机の電気"],
                        "original_name": "Study Lamp",
                    },
                    "switch.fan": {
                        "name": None,
                        "aliases": [],
                        "original_name": None,
                    },
                },
            },
            {
                "cmd": "get_states",
                "result": [
                    {
                        "entity_id": "switch.fan",
                        "attributes": {"friendly_name": "サーキュレーター"},
                    },
                    {
                        "entity_id": "sensor.hidden",
                        "attributes": {"friendly_name": "非公開センサー"},
                    },
                ],
            },
        ]

        fake_ws_mod = types.ModuleType("websockets")
        fake_ws_mod.connect = lambda *a, **kw: _FakeWebSocket(scripted_responses)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = HaEntitySyncManager(
                enabled=True,
                max_terms=10,
                cache_path=Path(tmp) / "cache.json",
                mode="docker",
                ha_url="http://ha.local:8123",
                ha_token="tok",
            )
            with mock.patch.dict(sys.modules, {"websockets": fake_ws_mod}):
                ok, changed = asyncio.run(mgr.sync_once())

            self.assertTrue(ok)
            self.assertTrue(changed)
            # Priority: primary (aliases + custom name) -> area -> fallback (get_states friendly_name)
            self.assertEqual(
                mgr.get_terms(),
                ("机の電気", "デスクライト", "書斎", "ワークスペース", "サーキュレーター"),
            )
            self.assertNotIn("非公開センサー", mgr.get_terms())

            # Auth invalid fails open and latches _auth_failed=True
            fake_ws_bad = types.ModuleType("websockets")
            fake_ws_bad.connect = lambda *a, **kw: _FakeWebSocket([], auth_invalid=True)
            mgr_bad = HaEntitySyncManager(
                enabled=True,
                cache_path=Path(tmp) / "cache_bad.json",
                mode="docker",
                ha_url="http://ha.local:8123",
                ha_token="bad",
            )
            with mock.patch.dict(sys.modules, {"websockets": fake_ws_bad}):
                ok2, changed2 = asyncio.run(mgr_bad.sync_once())
            self.assertFalse(ok2)
            self.assertFalse(changed2)
            self.assertTrue(mgr_bad._auth_failed)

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
