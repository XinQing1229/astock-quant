#!/usr/bin/env python3
"""Antigravity PreToolUse hook guarding protected files and production databases.

Contract (per Antigravity hooks.json spec):
- Reads camelCase JSON payload from stdin.
- Always exits 0.
- Outputs {"decision": "deny", "reason": "..."} to block, or {} to allow.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

PROTECTED_WRITE_REL_PATHS = {
    "config/user.yaml",
    ".env",
    "data/quant.db",
    "data/quant.db-wal",
    "data/quant.db-shm",
    "data/ops.db",
    "data/ops.db-wal",
    "data/ops.db-shm",
}

ENV_TOKEN_RE = re.compile(r"(?:^|[\s/\"'=])\.env(?=$|[\s\"'/:])")
WRITE_INTENT_RE = re.compile(
    r"(?:>>?|\btee\b|\brm\b|\bmv\b|\bcp\b|\btouch\b|\btruncate\b|\bsed\s+-i|\bperl\s+-i|\bwrite_text\b|\bopen\s*\(|\bsave_user_config\b)",
    re.IGNORECASE,
)
DB_MUTATE_RE = re.compile(
    r"(?:\bsqlite3\b|>>?|\brm\b|\bmv\b|\bcp\b|\btruncate\b|\b(?:INSERT|UPDATE|DELETE|DROP|ALTER)\b)",
    re.IGNORECASE,
)


def _normalize_rel(raw_path: str, cwd: str) -> str:
    cleaned = raw_path.strip().strip("\"'")
    if ":" in cleaned and not cleaned.startswith("/") and re.search(r":\d+", cleaned):
        cleaned = cleaned.split(":", 1)[0]
    p = Path(cleaned)
    if p.is_absolute() and cwd:
        try:
            p = p.resolve().relative_to(Path(cwd).resolve())
        except ValueError:
            return p.as_posix()
    norm = os.path.normpath(p.as_posix())
    return norm.removeprefix("./") if norm != "." else norm


def _extract_paths(obj: Any) -> list[str]:
    paths: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            lk = k.lower()
            if lk in {"path", "absolutepath", "targetfile", "file", "filepath"} and isinstance(v, str):
                paths.append(v)
            elif lk in {"paths", "lineranges"} and isinstance(v, list):
                for item in v:
                    if isinstance(item, str):
                        paths.append(item)
            elif isinstance(v, (dict, list)):
                paths.extend(_extract_paths(v))
    elif isinstance(obj, list):
        for item in obj:
            paths.extend(_extract_paths(item))
    return paths


def _is_env_path(rel: str) -> bool:
    name = Path(rel).name
    if name in {".env.example", ".env.sample", ".env.template"}:
        return False
    return name == ".env" or name.startswith(".env.")


def _check_file_paths(tool_name: str, args: dict[str, Any], cwd: str) -> str | None:
    is_read_only = tool_name in {"read_file", "view_file"} or tool_name.endswith("read_slices")
    for raw in _extract_paths(args):
        rel = _normalize_rel(raw, cwd)
        if _is_env_path(rel):
            return f"红线拦截：禁止通过 {tool_name} 读取或修改密钥文件 ({rel})。"
        if not is_read_only and (
            rel in PROTECTED_WRITE_REL_PATHS
            or rel.endswith("/config/user.yaml")
            or rel.endswith("/data/quant.db")
            or rel.endswith("/data/ops.db")
        ):
            return f"红线拦截：禁止直接修改受保护文件 ({rel})。"
    return None


def _check_shell_command(cmd: str) -> str | None:
    if not cmd:
        return None
    if ENV_TOKEN_RE.search(cmd) and ".env.example" not in cmd and ".env.sample" not in cmd:
        return "红线拦截：禁止在 Shell 命令中访问或打印 .env 密钥文件。"
    if "config/user.yaml" in cmd and WRITE_INTENT_RE.search(cmd):
        return "红线拦截：禁止通过 Shell 命令写入或修改 config/user.yaml。"
    if ("data/quant.db" in cmd or "data/ops.db" in cmd) and DB_MUTATE_RE.search(cmd):
        return "红线拦截：禁止通过 Shell 命令直接操作生产数据库 data/quant.db 或 data/ops.db。"
    return None


def _extract_commands(args: dict[str, Any]) -> list[str]:
    cmds: list[str] = []
    if isinstance(args.get("CommandLine"), str):
        cmds.append(args["CommandLine"])
    if isinstance(args.get("command"), str):
        cmds.append(args["command"])
    raw_cmds = args.get("commands")
    if isinstance(raw_cmds, list):
        for item in raw_cmds:
            if isinstance(item, dict) and isinstance(item.get("command"), str):
                cmds.append(item["command"])
    nested = args.get("Arguments")
    if isinstance(nested, dict):
        cmds.extend(_extract_commands(nested))
    return cmds


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print("{}")
        return 0

    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    cwd = str(payload.get("cwd") or "")

    # Unwrap lazy MCP call_mcp_tool
    if tool_name == "call_mcp_tool" and isinstance(args, dict):
        inner_name = str(args.get("ToolName") or "")
        inner_args = args.get("Arguments")
        if isinstance(inner_args, dict):
            tool_name = inner_name or tool_name
            args = inner_args

    reason: str | None = None
    if tool_name == "run_command" or tool_name.endswith("run_checks"):
        for cmd in _extract_commands(args):
            reason = _check_shell_command(cmd)
            if reason:
                break
    else:
        reason = _check_file_paths(tool_name, args, cwd)

    if reason:
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
    else:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
