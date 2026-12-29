"""Home Assistant Supervisor discovery helper (no-op in standalone Docker mode)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import urllib.request

_LOGGER = logging.getLogger(__name__)


async def register_supervisor_discovery(
    port: int,
    *,
    mode: str = "ha_addon",
    initial_delay: float = 1.0,
    max_attempts: int = 5,
    logger: logging.Logger | None = None,
) -> None:
    """Announce this Wyoming service to Home Assistant Supervisor when running as an add-on."""
    log = logger or _LOGGER
    if mode != "ha_addon":
        log.debug("Runtime mode is %r; skipping Supervisor discovery", mode)
        return

    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        log.debug("SUPERVISOR_TOKEN not set; skipping Supervisor discovery")
        return

    if initial_delay > 0:
        await asyncio.sleep(initial_delay)

    hostname = socket.gethostname()
    uri = f"tcp://{hostname}:{port}"
    payload = json.dumps(
        {
            "service": "wyoming",
            "config": {"uri": uri},
        }
    ).encode("utf-8")

    def _post() -> bool:
        req = urllib.request.Request(
            "http://supervisor/discovery",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                resp.read()
                return 200 <= resp.status < 300
        except Exception as err:
            log.debug("Supervisor discovery attempt failed: %s", err)
            return False

    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        ok = await asyncio.to_thread(_post)
        if ok:
            log.info("Registered Wyoming service with Supervisor (%s)", uri)
            return
        if attempt + 1 < attempts:
            await asyncio.sleep(2.0 * (attempt + 1))

    log.warning(
        "Supervisor discovery failed after %d attempts. You can still add %s manually in Wyoming Protocol.",
        attempts,
        uri,
    )
