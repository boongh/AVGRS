"""PreToolUse hook enforcing worker worktree jail via realpath() and session binding."""

from __future__ import annotations

import json
import os
import shlex
import sys
import urllib.parse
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
SHELL_TOOLS = {"run_command", "bash", "shell", "execute"}
_SHELL_METACHARS = (";", "&&", "||", "|", "`", "$(", ">", "<", "\n", "\r", "&")
_ALLOWED_HTML_FETCH_SCRIPTS = {"tools/html_fetch.py", "../tools/html_fetch.py"}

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


def _is_allowed_http_doc_url(url: str) -> tuple[bool, str]:
    if not url or any(ch.isspace() for ch in url) or len(url) > 2000:
        return False, "Worker html_fetch URL must be a non-empty string without whitespace"
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        return False, f"Malformed URL for worker html_fetch: {url!r}"
    if parsed.scheme.lower() not in {"http", "https"}:
        return False, f"Only http:// and https:// URLs are allowed for worker html_fetch: {url!r}"
    if not parsed.netloc or not parsed.hostname:
        return False, f"URL must include a host for worker html_fetch: {url!r}"
    if parsed.username is not None or parsed.password is not None:
        return False, "URLs with embedded credentials are forbidden for worker html_fetch"
    path_lower = parsed.path.lower()
    if path_lower.endswith(".pdf") or path_lower.rstrip("/").endswith(".pdf"):
        return False, f"PDF URLs are forbidden for html_fetch (non-PDF HTML only): {url!r}"
    host = parsed.hostname.lower()
    if (host == "arxiv.org" or host.endswith(".arxiv.org")) and (
        path_lower.startswith("/pdf/") or path_lower == "/pdf"
    ):
        return False, "arXiv /pdf/ URLs are forbidden; use https://arxiv.org/html/<id> instead"
    return True, "Valid non-PDF HTTP(S) URL"


def _parse_max_chars(raw: str) -> bool:
    if not raw or not raw.isascii() or not raw.isdigit():
        return False
    return 100 <= int(raw) <= 100_000


def _is_allowed_worker_html_fetch(tool_input: Any) -> tuple[bool, str]:
    if not isinstance(tool_input, dict):
        return False, "Shell tool input must be a JSON object"
    cmd = None
    for key in ("CommandLine", "command", "cmd", "command_line"):
        if key in tool_input and tool_input[key] is not None:
            val = tool_input[key]
            if not isinstance(val, str):
                return False, f"Shell command field {key!r} must be a string"
            if cmd is not None and val.strip() != cmd.strip():
                return False, "Conflicting shell command fields in tool_input"
            cmd = val
    cmd = (cmd or "").strip()
    if not cmd:
        return False, "Empty shell command is forbidden for worker"
    if "\x00" in cmd or any(tok in cmd for tok in _SHELL_METACHARS):
        return False, "Shell metacharacters are forbidden for worker"
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return False, "Malformed shell command quoting"
    if len(argv) < 3:
        return False, "Worker shell command must invoke tools/html_fetch.py with at least one URL"
    if argv[0] not in {"python", "python3"}:
        return False, f"Executable {argv[0]!r} is forbidden for worker; only python/python3 tools/html_fetch.py is allowed"
    script = argv[1].replace("\\", "/")
    if script not in _ALLOWED_HTML_FETCH_SCRIPTS:
        return False, f"Script {argv[1]!r} is forbidden for worker; only tools/html_fetch.py is allowed"

    url_count = 0
    idx = 2
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--url":
            if idx + 1 >= len(argv):
                return False, "--url requires a URL value"
            ok, reason = _is_allowed_http_doc_url(argv[idx + 1])
            if not ok:
                return False, reason
            url_count += 1
            idx += 2
        elif arg.startswith("--url="):
            ok, reason = _is_allowed_http_doc_url(arg.split("=", 1)[1])
            if not ok:
                return False, reason
            url_count += 1
            idx += 1
        elif arg == "--max-chars":
            if idx + 1 >= len(argv):
                return False, "--max-chars requires an integer value"
            if not _parse_max_chars(argv[idx + 1]):
                return False, "--max-chars must be an integer between 100 and 100000"
            idx += 2
        elif arg.startswith("--max-chars="):
            if not _parse_max_chars(arg.split("=", 1)[1]):
                return False, "--max-chars must be an integer between 100 and 100000"
            idx += 1
        elif arg.startswith("-"):
            return False, f"Flag {arg!r} is forbidden for worker html_fetch"
        else:
            ok, reason = _is_allowed_http_doc_url(arg)
            if not ok:
                return False, reason
            url_count += 1
            idx += 1
    if not 1 <= url_count <= 10:
        return False, "Worker html_fetch requires 1 to 10 URLs"
    return True, "Scoped worker HTML documentation fetch allowed"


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
    if tool_lower in SHELL_TOOLS:
        allowed, reason = _is_allowed_worker_html_fetch(tool_input)
        if allowed:
            return 0, {
                "decision": "allow",
                "exp_id": bound_exp_id,
                "mode": "doc_fetch",
                "reason": reason,
            }
        return 2, {"decision": "deny", "exp_id": bound_exp_id, "reason": reason}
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
