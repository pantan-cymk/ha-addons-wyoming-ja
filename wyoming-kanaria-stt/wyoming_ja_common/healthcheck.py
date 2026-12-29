"""Lightweight Wyoming Describe healthcheck executed before heavy imports."""

from __future__ import annotations

import os
import socket


def resolve_healthcheck_port(default_port: int) -> int:
    """Resolve healthcheck port from PORT env var, falling back to default_port."""
    raw = os.environ.get("PORT", "").strip()
    if raw:
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    return default_port


def run_healthcheck(port: int, expected: bytes) -> int:
    """Send a Wyoming describe event to 127.0.0.1:<port> and verify expected bytes."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(b'{"type":"describe"}\n')
            buf = bytearray()
            while len(buf) < 8192:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if expected in buf:
                    return 0
    except OSError:
        return 1
    return 0 if expected in buf else 1
