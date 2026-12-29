"""File path resolution and hot-reload text list watcher."""

from __future__ import annotations

import logging
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


def resolve_first_existing(candidates: tuple[Path, ...]) -> Path | None:
    """Return the first existing file path from candidates (primary path first, legacy fallback)."""
    for candidate in candidates:
        try:
            if candidate.exists() and candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def file_sig(candidates: tuple[Path, ...]) -> tuple[Path | None, tuple[str, int, int] | None]:
    """Return (active_path, (path_str, mtime_ns, size)) for the first existing file."""
    active = resolve_first_existing(candidates)
    if active is None:
        return None, None
    try:
        st = active.stat()
        return active, (str(active), st.st_mtime_ns, st.st_size)
    except OSError:
        return None, None


class HotReloadFileList:
    """Watches an external text file (with optional fallback candidates) and reloads on change."""

    def __init__(self, candidates: tuple[Path, ...] | Path) -> None:
        if isinstance(candidates, Path):
            self.candidates: tuple[Path, ...] = (candidates,)
        else:
            self.candidates = tuple(candidates)
        self._sig: tuple[str, int, int] | None = None
        self._active_path: Path | None = None
        self._lines: list[str] = []

    @property
    def active_path(self) -> Path | None:
        return self._active_path

    def get_lines(self) -> list[str]:
        active, sig = file_sig(self.candidates)
        if active is None or sig is None:
            if self._sig is not None:
                _LOGGER.info("Dictionary file removed (%s)", self._active_path)
                self._sig = None
                self._active_path = None
                self._lines = []
            return []

        if sig != self._sig:
            lines: list[str] = []
            try:
                for raw in active.read_text(encoding="utf-8").splitlines():
                    s = raw.strip()
                    if s and not s.startswith("#"):
                        lines.append(s)
                self._sig = sig
                self._active_path = active
                self._lines = lines
                _LOGGER.info("Loaded %d entries from %s", len(lines), active)
            except OSError as exc:
                _LOGGER.warning("Failed reading %s: %s", active, exc)
        return self._lines
