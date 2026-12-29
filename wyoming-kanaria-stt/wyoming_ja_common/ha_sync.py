"""Home Assistant Assist-exposed entity auto-sync (Supervisor & standalone Docker)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Mapping

_LOGGER = logging.getLogger(__name__)

SUPERVISOR_HA_WS_URL = "ws://supervisor/core/websocket"

_RE_MULTI_SPACE = re.compile(r"\s+")
_RE_ENTITY_ID_LIKE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_RE_PURE_DIGITS_OR_PUNCT = re.compile(r"^[0-9０-９\W_]+$")


def build_ha_ws_url(ha_url: str = "", ha_ws_url: str = "") -> str:
    """Convert HA_URL (http/https/ws/wss) to a WebSocket endpoint URL.

    Home Assistant Core direct API uses `/api/websocket` (unlike Supervisor proxy's
    `/core/websocket`).
    """
    explicit = ha_ws_url.strip()
    if explicit:
        return explicit
    base = ha_url.strip().rstrip("/")
    if not base:
        return ""
    if base.startswith("https://"):
        base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://") :]
    elif not base.startswith(("ws://", "wss://")):
        base = "ws://" + base
    if base.endswith("/api/websocket") or base.endswith("/core/websocket"):
        return base
    return f"{base}/api/websocket"


def resolve_ha_ws_config(
    mode: str,
    *,
    ha_url: str = "",
    ha_ws_url: str = "",
    ha_token: str = "",
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, str] | None:
    """Resolve (ws_url, token, auth_source) for HA entity sync.

    Returns None when credentials are not configured.
    `auth_source` is either 'direct' (HA_URL + HA_TOKEN) or 'supervisor' (SUPERVISOR_TOKEN).
    """
    environ = os.environ if env is None else env
    direct_url = build_ha_ws_url(
        ha_url or environ.get("HA_URL", ""),
        ha_ws_url or environ.get("HA_WS_URL", ""),
    )
    direct_token = (ha_token or environ.get("HA_TOKEN", "")).strip()

    if direct_url and direct_token:
        return direct_url, direct_token, "direct"

    if mode == "ha_addon":
        sup_token = environ.get("SUPERVISOR_TOKEN", "").strip()
        if sup_token:
            return SUPERVISOR_HA_WS_URL, sup_token, "supervisor"

    return None


def _clean_ha_phrase(raw: object) -> str | None:
    """Normalize and filter a Home Assistant entity/area name or alias for STT dictionaries."""
    if not isinstance(raw, str):
        return None
    s = unicodedata.normalize("NFKC", raw).strip()
    s = _RE_MULTI_SPACE.sub(" ", s)
    if len(s) < 2 or len(s) > 24:
        return None
    if _RE_ENTITY_ID_LIKE.match(s) or _RE_PURE_DIGITS_OR_PUNCT.match(s):
        return None
    return s


class HaAuthInvalidError(RuntimeError):
    """Raised when Home Assistant WebSocket authentication is rejected (auth_invalid)."""


class HaEntitySyncManager:
    """Syncs Assist-exposed entity names, aliases, and area names via HA WebSocket API.

    Supports both:
    - HA add-on mode via Supervisor proxy (`ws://supervisor/core/websocket` + `SUPERVISOR_TOKEN`)
    - Standalone Docker mode via HA Core direct API (`ws(s)://<host>/api/websocket` + `HA_TOKEN`)

    Design guarantees:
    - Strictly Fail-open: never blocks startup or transcription if HA Core is unavailable.
    - Persists last synced terms to `<data_dir>/ha_entities_cache.json` for cold-boot availability.
    - Tracks an integer version counter so Sudachi / Haas keywords detect updates in O(1).
    """

    def __init__(
        self,
        enabled: bool,
        max_terms: int = 80,
        interval_min: int = 30,
        cache_path: Path = Path("/data/ha_entities_cache.json"),
        ws_url: str | None = None,
        mode: str = "ha_addon",
        ha_url: str = "",
        ha_ws_url: str = "",
        ha_token: str = "",
    ) -> None:
        self.enabled = enabled
        self.max_terms = max(1, int(max_terms))
        self.interval_sec = max(60, int(interval_min) * 60)
        self.cache_path = cache_path
        self.mode = mode
        self.ha_url = ha_url
        self.ha_ws_url = ha_ws_url or (ws_url or "")
        self.ha_token = ha_token
        self.ws_url = ws_url or SUPERVISOR_HA_WS_URL
        self._lock = threading.Lock()
        self._terms: tuple[str, ...] = ()
        self._version: int = 0
        self._auth_failed: bool = False

        if self.enabled:
            self._load_cache()

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def get_terms(self) -> tuple[str, ...]:
        if not self.enabled:
            return ()
        with self._lock:
            return self._terms

    def _resolve_connection(self) -> tuple[str, str, str] | None:
        return resolve_ha_ws_config(
            self.mode,
            ha_url=self.ha_url,
            ha_ws_url=self.ha_ws_url,
            ha_token=self.ha_token,
        )

    def _load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
            raw_terms = payload.get("terms") if isinstance(payload, dict) else None
            if isinstance(raw_terms, list):
                cleaned: list[str] = []
                seen: set[str] = set()
                for item in raw_terms:
                    p = _clean_ha_phrase(item)
                    if p and p not in seen:
                        seen.add(p)
                        cleaned.append(p)
                        if len(cleaned) >= self.max_terms:
                            break
                if cleaned:
                    with self._lock:
                        self._terms = tuple(cleaned)
                        self._version += 1
                    _LOGGER.info(
                        "Loaded %d cached Home Assistant Assist terms from %s",
                        len(cleaned),
                        self.cache_path,
                    )
        except Exception as err:
            _LOGGER.warning("Failed to load HA entities cache %s: %s", self.cache_path, err)

    def _save_cache(self, terms: tuple[str, ...]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_path.with_suffix(".json.tmp")
            payload = {
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "terms": list(terms),
            }
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, self.cache_path)
        except OSError as err:
            _LOGGER.warning("Failed to save HA entities cache %s: %s", self.cache_path, err)

    def _set_terms(self, terms: list[str]) -> bool:
        new_tuple = tuple(terms[: self.max_terms])
        with self._lock:
            if new_tuple == self._terms:
                return False
            self._terms = new_tuple
            self._version += 1
        self._save_cache(new_tuple)
        return True

    @staticmethod
    async def _ws_call(ws, req_id: int, payload: dict) -> object:
        msg = dict(payload)
        msg["id"] = req_id
        await ws.send(json.dumps(msg))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            data = json.loads(raw)
            if not isinstance(data, dict):
                continue
            if data.get("type") == "result" and data.get("id") == req_id:
                if not data.get("success", False):
                    err_info = data.get("error") or {}
                    raise RuntimeError(
                        f"HA WS command {payload.get('type')} failed: {err_info}"
                    )
                return data.get("result")

    async def fetch_exposed_terms(self, token: str, ws_url: str | None = None) -> list[str]:
        import websockets

        target_url = ws_url or self.ws_url
        async with websockets.connect(
            target_url,
            open_timeout=10,
            close_timeout=5,
            max_size=16 * 1024 * 1024,
        ) as ws:
            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            if first.get("type") == "auth_required":
                await ws.send(json.dumps({"type": "auth", "access_token": token}))
                auth_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            else:
                auth_resp = first

            if auth_resp.get("type") == "auth_invalid":
                raise HaAuthInvalidError(str(auth_resp.get("message", "auth_invalid")))
            if auth_resp.get("type") != "auth_ok":
                raise RuntimeError(f"Unexpected HA WS auth response: {auth_resp}")

            req_id = 1
            exposed_ids: list[str] = []
            try:
                expose_res = await self._ws_call(
                    ws, req_id, {"type": "homeassistant/expose_entity/list"}
                )
                req_id += 1
                exposed_map = (
                    expose_res.get("exposed_entities", {})
                    if isinstance(expose_res, dict)
                    else {}
                )
                if isinstance(exposed_map, dict):
                    for eid, assistants in exposed_map.items():
                        if isinstance(assistants, dict) and assistants.get("conversation") is True:
                            exposed_ids.append(str(eid))
            except Exception as err:
                _LOGGER.debug("homeassistant/expose_entity/list unavailable (%s)", err)

            area_terms: list[str] = []
            try:
                areas_res = await self._ws_call(
                    ws, req_id, {"type": "config/area_registry/list"}
                )
                req_id += 1
                if isinstance(areas_res, list):
                    for area in areas_res:
                        if not isinstance(area, dict):
                            continue
                        for candidate in [area.get("name"), *(area.get("aliases") or [])]:
                            p = _clean_ha_phrase(candidate)
                            if p:
                                area_terms.append(p)
            except Exception as err:
                _LOGGER.debug("config/area_registry/list unavailable (%s)", err)

            primary_entity_terms: list[str] = []
            fallback_entity_terms: list[str] = []
            missing_name_ids: set[str] = set()

            if exposed_ids:
                entries_res = None
                try:
                    entries_res = await self._ws_call(
                        ws,
                        req_id,
                        {
                            "type": "config/entity_registry/get_entries",
                            "entity_ids": exposed_ids,
                        },
                    )
                    req_id += 1
                except Exception as err:
                    _LOGGER.debug("config/entity_registry/get_entries failed (%s)", err)

                if isinstance(entries_res, dict):
                    for eid in exposed_ids:
                        entry = entries_res.get(eid)
                        if not isinstance(entry, dict):
                            missing_name_ids.add(eid)
                            continue
                        has_any_name = False
                        for alias in entry.get("aliases") or []:
                            p = _clean_ha_phrase(alias)
                            if p:
                                primary_entity_terms.append(p)
                        custom_name = _clean_ha_phrase(entry.get("name"))
                        if custom_name:
                            primary_entity_terms.append(custom_name)
                            has_any_name = True
                        else:
                            orig_name = _clean_ha_phrase(entry.get("original_name"))
                            if orig_name:
                                fallback_entity_terms.append(orig_name)
                                has_any_name = True
                        if not has_any_name:
                            missing_name_ids.add(eid)
                else:
                    missing_name_ids.update(exposed_ids)

            if missing_name_ids:
                try:
                    states_res = await self._ws_call(ws, req_id, {"type": "get_states"})
                    req_id += 1
                    if isinstance(states_res, list):
                        for st in states_res:
                            if not isinstance(st, dict):
                                continue
                            eid = st.get("entity_id")
                            if eid in missing_name_ids:
                                attrs = st.get("attributes")
                                if isinstance(attrs, dict):
                                    fn = _clean_ha_phrase(attrs.get("friendly_name"))
                                    if fn:
                                        fallback_entity_terms.append(fn)
                except Exception as err:
                    _LOGGER.debug("get_states fallback failed (%s)", err)

            merged: list[str] = []
            seen: set[str] = set()
            for bucket in (primary_entity_terms, area_terms, fallback_entity_terms):
                for phrase in bucket:
                    if phrase not in seen:
                        seen.add(phrase)
                        merged.append(phrase)
                        if len(merged) >= self.max_terms:
                            return merged
            return merged

    async def sync_once(self) -> tuple[bool, bool]:
        """Attempt one sync. Returns (succeeded, changed)."""
        if not self.enabled or self._auth_failed:
            return False, False
        conn = self._resolve_connection()
        if conn is None:
            _LOGGER.debug(
                "No Home Assistant WebSocket credentials configured (mode=%s); skipping HA entity sync",
                self.mode,
            )
            return False, False
        ws_url, token, auth_source = conn
        try:
            terms = await self.fetch_exposed_terms(token, ws_url=ws_url)
        except HaAuthInvalidError as err:
            self._auth_failed = True
            if auth_source == "supervisor":
                _LOGGER.warning(
                    "Home Assistant API authentication failed (%s). "
                    "Rebuild or reinstall this add-on so Supervisor grants homeassistant_api permission; "
                    "continuing with manual dictionaries only.",
                    err,
                )
            else:
                _LOGGER.warning(
                    "Home Assistant API authentication failed (%s). "
                    "Check HA_URL and HA_TOKEN (long-lived access token); "
                    "continuing with manual dictionaries only.",
                    err,
                )
            return False, False
        except ImportError:
            self._auth_failed = True
            _LOGGER.warning(
                "websockets library not installed; disabling HA entity auto-sync."
            )
            return False, False
        except Exception as err:
            _LOGGER.warning("Home Assistant entity sync failed (will retry): %s", err)
            return False, False

        changed = self._set_terms(terms)
        if changed:
            _LOGGER.info(
                "Synced %d Assist-exposed terms from Home Assistant via %s (max=%d)",
                len(self._terms),
                auth_source,
                self.max_terms,
            )
        else:
            _LOGGER.debug(
                "Home Assistant Assist terms unchanged (%d terms)",
                len(self._terms),
            )
        return True, changed

    async def run_loop(self, on_change=None) -> None:
        """Background sync loop with cold-boot retry backoff."""
        if not self.enabled:
            return
        if self._resolve_connection() is None:
            _LOGGER.debug(
                "HA entity sync loop disabled (mode=%s, set HA_URL+HA_TOKEN or run as HA add-on)",
                self.mode,
            )
            return

        await asyncio.sleep(3.0)
        retry_delays = (15, 30, 60)
        attempt = 0
        synced_once = False

        while not self._auth_failed:
            ok, changed = await self.sync_once()
            if ok:
                synced_once = True
                attempt = 0
                if changed and on_change is not None:
                    try:
                        on_change(self.get_terms())
                    except Exception as err:
                        _LOGGER.debug("on_change callback failed: %s", err)
                await asyncio.sleep(self.interval_sec)
            elif self._auth_failed:
                return
            else:
                if not synced_once:
                    delay = retry_delays[min(attempt, len(retry_delays) - 1)]
                    attempt += 1
                    await asyncio.sleep(delay)
                else:
                    await asyncio.sleep(self.interval_sec)
