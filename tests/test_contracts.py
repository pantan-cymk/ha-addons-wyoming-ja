"""Static contract verification across config.yaml, translations, server.py, compose.yaml, .env.example, and Dockerfiles."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

try:
    import yaml as _pyyaml
except Exception:
    _pyyaml = None

SERVICES: dict[str, dict[str, Any]] = {
    "wyoming-kanaria-stt": {
        "compose_service": "kanaria-stt",
        "version_var": "ADDON_VERSION",
        "default_port": 10300,
        # Per ADR-03: list/dictionary options use /dic files in Docker mode instead of multiline env vars.
        "allowed_compose_omissions": {"LEADING_FILLERS", "REPLACEMENTS"},
    },
    "wyoming-haas-stt": {
        "compose_service": "haas-stt",
        "version_var": "ADDON_VERSION",
        "default_port": 10300,
        # Per ADR-03: list/dictionary options use /dic files in Docker mode instead of multiline env vars.
        "allowed_compose_omissions": {"KEYWORDS", "LEADING_FILLERS", "REPLACEMENTS"},
    },
    "wyoming-chibi-tts": {
        "compose_service": "chibi-tts",
        "version_var": "SERVICE_VERSION",
        "default_port": 10200,
        "allowed_compose_omissions": set(),
    },
}


def _load_yaml_section_keys(path: Path, section: str) -> set[str]:
    """Extract mapping keys under a top-level YAML section (works with or without PyYAML)."""
    text = path.read_text(encoding="utf-8")
    if _pyyaml is not None:
        data = _pyyaml.safe_load(text) or {}
        sec = data.get(section) or {}
        return set(sec.keys()) if isinstance(sec, dict) else set()

    keys: set[str] = set()
    in_section = False
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_section = raw.strip() == f"{section}:"
            continue
        if in_section and indent == 2 and ":" in raw:
            key = raw.strip().split(":", 1)[0].strip().strip("\"'")
            if key and not key.startswith("-"):
                keys.add(key)
    return keys


def _load_yaml_scalar(path: Path, key: str) -> str:
    text = path.read_text(encoding="utf-8")
    if _pyyaml is not None:
        data = _pyyaml.safe_load(text) or {}
        val = data.get(key)
        return str(val).strip() if val is not None else ""
    m = re.search(rf"^{re.escape(key)}:\s*[\"']?([^\"'\n#]+)[\"']?", text, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _load_compose_service_env_keys(compose_path: Path, service_name: str) -> set[str]:
    text = compose_path.read_text(encoding="utf-8")
    if _pyyaml is not None:
        data = _pyyaml.safe_load(text) or {}
        svc = (data.get("services") or {}).get(service_name) or {}
        env = svc.get("environment") or {}
        if isinstance(env, dict):
            return set(env.keys())
        if isinstance(env, list):
            return {str(item).split("=", 1)[0].strip() for item in env if str(item).strip()}
        return set()

    keys: set[str] = set()
    in_services = False
    in_target = False
    in_env = False
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()
        if indent == 0:
            in_services = stripped == "services:"
            in_target = False
            in_env = False
            continue
        if in_services and indent == 2:
            in_target = stripped == f"{service_name}:"
            in_env = False
            continue
        if in_target and indent == 4:
            in_env = stripped == "environment:"
            continue
        if in_env and indent == 6 and ":" in stripped:
            keys.add(stripped.split(":", 1)[0].strip())
    return keys


def _parse_server_ast_contracts(server_path: Path, version_var: str) -> tuple[str, set[str], dict[str, str]]:
    """Extract (version, DEFAULT_OPTIONS keys, ENV_SPECS {opt_key: ENV_NAME}) via AST without importing heavy deps."""
    tree = ast.parse(server_path.read_text(encoding="utf-8"), filename=str(server_path))
    version = ""
    default_option_keys: set[str] = set()
    env_specs: dict[str, str] = {}

    for node in tree.body:
        target_name: str | None = None
        value_node: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value_node = node.value

        if target_name == version_var and isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
            version = value_node.value.strip()
        elif target_name == "DEFAULT_OPTIONS" and isinstance(value_node, ast.Dict):
            for k in value_node.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    default_option_keys.add(k.value)
        elif target_name == "ENV_SPECS" and isinstance(value_node, ast.Dict):
            for k, v in zip(value_node.keys, value_node.values):
                if (
                    isinstance(k, ast.Constant)
                    and isinstance(k.value, str)
                    and isinstance(v, ast.Tuple)
                    and len(v.elts) >= 1
                    and isinstance(v.elts[0], ast.Constant)
                    and isinstance(v.elts[0].value, str)
                ):
                    env_specs[k.value] = v.elts[0].value

    return version, default_option_keys, env_specs


class TestContracts(unittest.TestCase):
    def test_service_configs_translations_and_server_options_match(self) -> None:
        compose_path = REPO_ROOT / "compose.yaml"
        for service_dir_name, meta in SERVICES.items():
            with self.subTest(service=service_dir_name):
                svc_dir = REPO_ROOT / service_dir_name
                config_path = svc_dir / "config.yaml"
                server_path = svc_dir / "server.py"

                config_options = _load_yaml_section_keys(config_path, "options")
                config_schema = _load_yaml_section_keys(config_path, "schema")
                config_version = _load_yaml_scalar(config_path, "version")

                self.assertTrue(config_options, f"{service_dir_name}/config.yaml options empty")
                self.assertEqual(
                    config_options,
                    config_schema,
                    f"{service_dir_name}: config.yaml options != schema",
                )

                for lang in ("en", "ja"):
                    tr_path = svc_dir / "translations" / f"{lang}.yaml"
                    tr_keys = _load_yaml_section_keys(tr_path, "configuration")
                    self.assertEqual(
                        tr_keys,
                        config_options,
                        f"{service_dir_name}: translations/{lang}.yaml keys != config.yaml options",
                    )

                srv_version, default_opts, env_specs = _parse_server_ast_contracts(
                    server_path, meta["version_var"]
                )
                self.assertEqual(
                    srv_version,
                    config_version,
                    f"{service_dir_name}: server.py {meta['version_var']} != config.yaml version",
                )
                self.assertEqual(
                    default_opts,
                    config_options,
                    f"{service_dir_name}: server.py DEFAULT_OPTIONS != config.yaml options",
                )
                self.assertEqual(
                    set(env_specs.keys()),
                    config_options,
                    f"{service_dir_name}: server.py ENV_SPECS != config.yaml options",
                )

                compose_env_keys = _load_compose_service_env_keys(
                    compose_path, meta["compose_service"]
                )
                expected_in_compose = set(env_specs.values()) - set(
                    meta["allowed_compose_omissions"]
                )
                missing_in_compose = expected_in_compose - compose_env_keys
                self.assertEqual(
                    missing_in_compose,
                    set(),
                    f"{service_dir_name}: ENV_SPECS vars missing in compose.yaml: {missing_in_compose}",
                )

    def test_compose_env_placeholders_documented_in_env_example(self) -> None:
        compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
        env_example_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

        compose_vars = set(re.findall(r"\$\{([A-Z0-9_]+)(?::-[^}]*)?\}", compose_text))
        documented_vars = set(
            re.findall(r"^([A-Z0-9_]+)=", env_example_text, flags=re.MULTILINE)
        )
        missing = compose_vars - documented_vars
        self.assertEqual(
            missing,
            set(),
            f"compose.yaml references vars missing from .env.example: {missing}",
        )

    def test_dockerfiles_have_hf_home_healthcheck_and_pinned_refs(self) -> None:
        for service_dir_name in SERVICES:
            with self.subTest(service=service_dir_name):
                df_text = (REPO_ROOT / service_dir_name / "Dockerfile").read_text(
                    encoding="utf-8"
                )
                self.assertIn("HF_HOME=/data/.cache/huggingface", df_text)
                self.assertIn("HEALTHCHECK", df_text)
                if service_dir_name == "wyoming-chibi-tts":
                    self.assertIn("COPY tts_text.py /app/tts_text.py", df_text)
                # Ensure any upstream git *_REF default ARG is pinned (not floating on 'main')
                for match in re.finditer(r"^ARG\s+([A-Z0-9_]+_REF)=(\S+)", df_text, re.MULTILINE):
                    arg_name, arg_val = match.group(1), match.group(2)
                    self.assertNotEqual(
                        arg_val.lower(),
                        "main",
                        f"{service_dir_name}/Dockerfile {arg_name} must be pinned, not 'main'",
                    )
                    self.assertRegex(
                        arg_val,
                        r"^[0-9a-f]{40}$|^v?\d+\.\d+",
                        f"{service_dir_name}/Dockerfile {arg_name}={arg_val!r} should be a commit SHA or version tag",
                    )

    def test_compose_has_logging_limits(self) -> None:
        compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("json-file", compose_text)
        self.assertIn("max-size", compose_text)
        self.assertIn("max-file", compose_text)


if __name__ == "__main__":
    unittest.main()
