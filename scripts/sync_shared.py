#!/usr/bin/env python3
"""Synchronize shared/wyoming_ja_common/ into each service's vendored copy.

Why vendoring?
Home Assistant OS Supervisor builds each add-on with its own directory (e.g.
`wyoming-kanaria-stt/`) as the sole Docker build context. External COPY paths
and symlinks pointing outside the add-on directory fail during HAOS builds.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIR = REPO_ROOT / "shared" / "wyoming_ja_common"

STT_MODULES = (
    "__init__.py",
    "runtime.py",
    "healthcheck.py",
    "discovery.py",
    "audio.py",
    "watchers.py",
    "text_cleaner.py",
    "transcript_logger.py",
    "ha_sync.py",
)

TTS_MODULES = (
    "__init__.py",
    "runtime.py",
    "healthcheck.py",
    "discovery.py",
    "watchers.py",
    "transcript_logger.py",
)

SYNC_MANIFEST: dict[str, tuple[str, ...]] = {
    "wyoming-kanaria-stt": STT_MODULES,
    "wyoming-haas-stt": STT_MODULES,
    "wyoming-chibi-tts": TTS_MODULES,
}


def find_drift(
    source_dir: Path = SOURCE_DIR,
    repo_root: Path = REPO_ROOT,
    manifest: dict[str, tuple[str, ...]] = SYNC_MANIFEST,
) -> list[str]:
    """Return human-readable drift messages (empty list means perfectly synced)."""
    issues: list[str] = []
    for service, modules in manifest.items():
        target_dir = repo_root / service / "wyoming_ja_common"
        if not target_dir.is_dir():
            issues.append(f"{service}/wyoming_ja_common: missing directory")
            continue

        expected = set(modules)
        for name in modules:
            src = source_dir / name
            dst = target_dir / name
            if not src.is_file():
                issues.append(f"shared/wyoming_ja_common/{name}: missing source file")
                continue
            if not dst.is_file():
                issues.append(f"{service}/wyoming_ja_common/{name}: missing")
                continue
            if src.read_bytes() != dst.read_bytes():
                issues.append(f"{service}/wyoming_ja_common/{name}: differs from shared")

        for existing in sorted(target_dir.iterdir()):
            if existing.name == "__pycache__" or existing.suffix in (".pyc", ".pyo"):
                continue
            if existing.name not in expected:
                issues.append(f"{service}/wyoming_ja_common/{existing.name}: extra file")

    return issues


def sync_all(
    source_dir: Path = SOURCE_DIR,
    repo_root: Path = REPO_ROOT,
    manifest: dict[str, tuple[str, ...]] = SYNC_MANIFEST,
) -> int:
    """Copy manifest modules from source_dir to every service target directory."""
    changed = 0
    for service, modules in manifest.items():
        target_dir = repo_root / service / "wyoming_ja_common"
        target_dir.mkdir(parents=True, exist_ok=True)
        expected = set(modules)

        for name in modules:
            src = source_dir / name
            if not src.is_file():
                raise FileNotFoundError(f"Missing shared source module: {src}")
            dst = target_dir / name
            if not dst.is_file() or src.read_bytes() != dst.read_bytes():
                shutil.copyfile(src, dst)
                print(f"SYNC  {service}/wyoming_ja_common/{name}")
                changed += 1

        for existing in sorted(target_dir.iterdir()):
            if existing.name == "__pycache__" or existing.suffix in (".pyc", ".pyo"):
                continue
            if existing.name not in expected:
                if existing.is_dir():
                    shutil.rmtree(existing)
                else:
                    existing.unlink()
                print(f"CLEAN {service}/wyoming_ja_common/{existing.name}")
                changed += 1

    if changed == 0:
        print("All vendored wyoming_ja_common copies are already up to date.")
    else:
        print(f"Synchronized {changed} file change(s).")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify vendored copies match shared/ without modifying files.",
    )
    args = parser.parse_args(argv)

    if args.check:
        issues = find_drift()
        if issues:
            for issue in issues:
                print(f"DRIFT {issue}", file=sys.stderr)
            print(
                "Run `python3 scripts/sync_shared.py` to synchronize vendored modules.",
                file=sys.stderr,
            )
            return 1
        print("OK: all vendored wyoming_ja_common copies match shared/wyoming_ja_common/.")
        return 0

    sync_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
