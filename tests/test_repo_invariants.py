"""Repository-level architectural, contract, and strategy invariant tests."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import yaml

from astock_quant.web_server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_ETF_IMPORTS = (
    "astock_quant.web_server",
    "astock_quant.services",
    "astock_quant.service",
    "astock_quant.cli",
    "astock_quant.jobs",
    "astock_quant.scheduler",
)


def test_etf_quant_does_not_import_app_layers() -> None:
    """Keep src/etf_quant decoupled from application/web/service layers (astock_quant.core.* is allowed)."""
    etf_root = REPO_ROOT / "src" / "etf_quant"
    violations: list[str] = []

    for py_file in sorted(etf_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if any(
                        alias.name == prefix or alias.name.startswith(f"{prefix}.")
                        for prefix in FORBIDDEN_ETF_IMPORTS
                    ):
                        violations.append(f"{rel}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module
                if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in FORBIDDEN_ETF_IMPORTS):
                    violations.append(f"{rel}:{node.lineno} imports from {mod}")

    assert not violations, (
        "src/etf_quant must not depend on astock_quant application/web/service layers:\n"
        + "\n".join(violations)
    )


def test_openapi_schema_matches_committed_frontend_spec() -> None:
    """Ensure frontend/openapi.json stays in sync with FastAPI routes and Pydantic DTOs."""
    openapi_path = REPO_ROOT / "frontend" / "openapi.json"
    assert openapi_path.exists(), "frontend/openapi.json is missing; run 'cd frontend && npm run sync:types'."

    live_schema = create_app().openapi()
    disk_schema = json.loads(openapi_path.read_text(encoding="utf-8"))

    if live_schema != disk_schema:
        live_paths = set(live_schema.get("paths", {}))
        disk_paths = set(disk_schema.get("paths", {}))
        live_models = live_schema.get("components", {}).get("schemas", {})
        disk_models = disk_schema.get("components", {}).get("schemas", {})
        changed_models = sorted(
            name
            for name in set(live_models) | set(disk_models)
            if live_models.get(name) != disk_models.get(name)
        )
        raise AssertionError(
            "frontend/openapi.json has drifted from live FastAPI schema.\n"
            f"Paths added: {sorted(live_paths - disk_paths)}\n"
            f"Paths removed: {sorted(disk_paths - live_paths)}\n"
            f"Changed/added schemas ({len(changed_models)}): {changed_models[:15]}\n"
            "Fix: run 'cd frontend && npm run sync:types'."
        )


def test_etf_strategy_config_locks_next_open_fill_mode() -> None:
    """Ensure production ETF strategy config locks fill_price_mode to next_open (zero look-ahead bias)."""
    cfg_path = REPO_ROOT / "config" / "etf_strategy.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    fill_mode = data.get("execution", {}).get("fill_price_mode")
    assert fill_mode == "next_open", (
        f"config/etf_strategy.yaml execution.fill_price_mode must be 'next_open', got {fill_mode!r}"
    )
