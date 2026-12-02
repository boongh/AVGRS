"""PreToolUse hook enforcing worker worktree jail via realpath() and session binding."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools._common import load_config, resolve_path, resolve_workspace_root
from tools._hook_context import is_native_payload, resolve_worker

READ_TOOLS = {"read_file", "view_file", "read"}
WRITE_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "edit",
    "write",
}

PATH_KEYS = (
    "path",
    "Path",
    "file_path",
    "TargetFile",
    "target_file",
    "AbsolutePath",
    "file",
    "filename",
)


def _within_dir(real_path: str, real_dir: str) -> bool:
    prefix = real_dir.rstrip(os.sep) + os.sep
    return real_path.startswith(prefix)


def _extract_paths(tool_input: Any) -> list[str]:
    if not isinstance(tool_input, dict):
        return []
    found: list[str] = []
    for key in PATH_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
    paths_val = tool_input.get("paths")
    if isinstance(paths_val, list):
        for item in paths_val:
            if isinstance(item, str) and item.strip():
                found.append(item.strip())
    return found


def evaluate_pre_tool(
    payload: dict[str, Any],
    workspace_root: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Evaluate a PreToolUse hook payload; returns (exit_code, response_dict)."""
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    db_path = resolve_path(cfg, "db_path")
    worktrees_dir = resolve_path(cfg, "worktrees_dir")

    try:
        exp = resolve_worker(payload, db_path)
    except ValueError as exc:
        return 2, {"decision": "deny", "reason": str(exc)}
    if exp is None:
        return 0, {"decision": "allow", "reason": "Non-worker conversation"}

    bound_exp_id = str(exp["exp_id"])
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tool_name = str(tool_call.get("name") or "").strip()
        tool_input = tool_call.get("args")
    else:
        tool_name = str(payload.get("tool_name") or payload.get("tool") or "").strip()
        tool_input = (
            payload.get("tool_input") or payload.get("input")
            or payload.get("parameters") or payload.get("args")
        )
    tool_lower = tool_name.lower()
    if tool_lower == "finish":
        return 0, {"decision": "allow", "exp_id": bound_exp_id, "reason": "Workflow result"}
    if exp["status"] != "IN_PROGRESS":
        return 2, {"decision": "deny", "reason": f"Worker experiment is {exp['status']}"}
    if tool_lower in READ_TOOLS:
        mode = "read"
    elif tool_lower in WRITE_TOOLS:
        mode = "write"
    else:
        return 2, {"decision": "deny", "reason": f"Tool {tool_name!r} is forbidden for worker"}

    raw_paths = _extract_paths(tool_input)
    if not raw_paths:
        return 2, {"decision": "deny", "reason": "No target path specified in tool_input"}

    real_worktrees_dir = os.path.realpath(str(worktrees_dir))
    wt_root = os.path.realpath(str(worktrees_dir / bound_exp_id))
    if not _within_dir(wt_root, real_worktrees_dir):
        return 2, {
            "decision": "deny",
            "exp_id": bound_exp_id,
            "reason": f"Assigned worktree escapes worktrees_dir: {wt_root}",
        }
    if not os.path.isdir(wt_root):
        return 2, {"decision": "deny", "reason": f"Assigned worktree does not exist: {wt_root}"}

    real_src_dir = os.path.realpath(os.path.join(wt_root, "src"))
    real_interface = os.path.realpath(os.path.join(wt_root, "src", "interface.py"))
    real_hypothesis = os.path.realpath(os.path.join(wt_root, "HYPOTHESIS.md"))
    real_smoke = os.path.realpath(os.path.join(wt_root, "tests", "smoke_test.py"))

    for label, resolved in (
        ("src", real_src_dir),
        ("src/interface.py", real_interface),
        ("HYPOTHESIS.md", real_hypothesis),
        ("tests/smoke_test.py", real_smoke),
    ):
        if not _within_dir(resolved, wt_root):
            return 2, {
                "decision": "deny",
                "exp_id": bound_exp_id,
                "reason": f"Worktree path {label} escapes worktree root: {resolved}",
            }

    cwd_base = str(payload.get("cwd") or (ws_root if is_native_payload(payload) else wt_root))

    resolved_targets: list[str] = []
    for raw_p in raw_paths:
        candidate = raw_p if os.path.isabs(raw_p) else os.path.join(cwd_base, raw_p)
        real_target = os.path.realpath(candidate)
        if mode == "read":
            allowed = (
                real_target == real_hypothesis
                or real_target == real_smoke
                or _within_dir(real_target, real_src_dir)
            )
        else:
            allowed = _within_dir(real_target, real_src_dir) and real_target != real_interface
        if not allowed:
            return 2, {
                "decision": "deny",
                "exp_id": bound_exp_id,
                "mode": mode,
                "path": real_target,
                "reason": f"{mode.capitalize()} access denied outside worktrees/{bound_exp_id} allowlist",
            }
        resolved_targets.append(real_target)

    return 0, {
        "decision": "allow",
        "exp_id": bound_exp_id,
        "mode": mode,
        "paths": resolved_targets,
        "reason": "Target path within scoped worktree allowlist",
    }


def main() -> int:
    native = False
    try:
        raw = sys.stdin.read().strip()
        if not raw:
            print(json.dumps({"decision": "deny", "reason": "Empty hook stdin payload"}))
            return 2
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(json.dumps({"decision": "deny", "reason": f"Invalid JSON payload: {exc}"}))
            return 2
        if not isinstance(payload, dict):
            print(json.dumps({"decision": "deny", "reason": "Hook payload must be a JSON object"}))
            return 2

        native = is_native_payload(payload)
        code, response = evaluate_pre_tool(payload)
        if native:
            response = {
                k: v
                for k, v in response.items()
                if k in {"decision", "reason", "permissionOverrides", "overwrite"}
            }
        print(json.dumps(response))
        return 0 if native else code
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"decision": "deny", "reason": f"Internal pre_tool_guard error: {exc}"}))
        return 0 if native else 2


if __name__ == "__main__":
    raise SystemExit(main())
