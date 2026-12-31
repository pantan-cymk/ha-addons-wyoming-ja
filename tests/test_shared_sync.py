from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SHARED_PARENT = REPO_ROOT / "shared"
if str(SHARED_PARENT) not in sys.path:
    sys.path.insert(0, str(SHARED_PARENT))


def _load_sync_module():
    path = REPO_ROOT / "scripts" / "sync_shared.py"
    spec = importlib.util.spec_from_file_location("sync_shared", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSharedSync(unittest.TestCase):
    def test_vendored_modules_match_shared(self) -> None:
        sync_mod = _load_sync_module()
        issues = sync_mod.find_drift()
        self.assertEqual(
            issues,
            [],
            msg="Vendored modules drifted from shared/:\n" + "\n".join(issues),
        )

    def test_chibi_tts_receives_minimal_module_set(self) -> None:
        chibi_dir = REPO_ROOT / "wyoming-chibi-tts" / "wyoming_ja_common"
        names = {
            p.name
            for p in chibi_dir.iterdir()
            if p.name != "__pycache__" and p.suffix != ".pyc"
        }
        self.assertEqual(
            names,
            {
                "__init__.py",
                "runtime.py",
                "healthcheck.py",
                "discovery.py",
                "watchers.py",
                "transcript_logger.py",
            },
        )


if __name__ == "__main__":
    unittest.main()
