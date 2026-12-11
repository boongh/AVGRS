"""Serve the local AVGRS evidence tools to a scoped Antigravity ACP session."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.codex_app_server import (
    MAX_TOOL_OUTPUT_CHARS,
    _build_dynamic_tools,
    _validate_codex_tool_args,
)
from tools.review_source import READ_REVIEW_SOURCE, ReviewSource

TOOL_SCRIPT = {
    "search_experiments": "db_cli",
    "get_literature_context": "db_cli",
    "search_external_literature": "external_search",
    "fetch_html_pages": "html_fetch",
}
SECRET_NAMES = {
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN",
    "OPENAI_API_KEY", "CODEX_API_KEY", "OPENROUTER_API_KEY",
}
MCP_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


def helper_environment():
    secrets = {value for name, value in os.environ.items() if name.upper() in SECRET_NAMES and value}
    return {name: value for name, value in os.environ.items()
            if name.upper() not in SECRET_NAMES and value not in secrets}


def role_tools(role):
    return _build_dynamic_tools(
        role == "researcher",
        role == "worker",
        has_external_search=True,
        has_fetch_html=True,
        has_lit_context=True,
        verifier=role == "verifier",
    )


def run_tool(root, name, arguments):
    if name == "search_experiments":
        args = ["search", f"--query={arguments['query']}", "--limit", "10"]
    elif name == "get_literature_context":
        args = [
            "lit-context",
            f"--lit-id={arguments['lit_id']}",
            "--hops",
            str(arguments["hops"]),
            "--max-nodes",
            str(arguments["max_nodes"]),
        ]
    elif name == "search_external_literature":
        args = [f"--query={arguments['query']}", "--limit", str(arguments["limit"])]
        if arguments["sources"]:
            args.append(f"--sources={','.join(arguments['sources'])}")
    else:
        args = [f"--url={url}" for url in arguments["urls"]]
        if arguments["max_chars"] is not None:
            args.extend(["--max-chars", str(arguments["max_chars"])])
    env = helper_environment() | {"AVGRS_WORKSPACE": str(root), "PYTHONIOENCODING": "utf-8"}
    completed = subprocess.run(
        [sys.executable, "-m", f"tools.{TOOL_SCRIPT[name]}", *args],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True,
        text=True, encoding="utf-8", timeout=90, check=False,
    )
    if completed.returncode:
        raise ValueError((completed.stderr or "Evidence tool failed").strip()[:2000])
    return completed.stdout[:MAX_TOOL_OUTPUT_CHARS]


def serve(root, role, review_scope=None):
    tools = role_tools(role)
    allowed = {tool["name"] for tool in tools}
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue
        method = message.get("method")
        params = message.get("params") or {}
        response = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            version = params.get("protocolVersion") if isinstance(params, dict) else None
            response["result"] = {
                "protocolVersion": version if isinstance(version, str) and version in MCP_VERSIONS else "2025-11-25",
                "serverInfo": {"name": "avgrs", "version": "1.0"},
                "capabilities": {"tools": {}},
            }
        elif method == "ping":
            response["result"] = {}
        elif method == "tools/list":
            response["result"] = {"tools": tools}
        elif method == "tools/call" and isinstance(params, dict):
            name = params.get("name")
            args = params.get("arguments")
            try:
                if not isinstance(name, str) or name not in allowed:
                    raise ValueError("Tool or arguments are outside the role's evidence scope")
                if name == READ_REVIEW_SOURCE["name"] and review_scope is not None:
                    scope = json.loads(review_scope.read_text(encoding="utf-8"))
                    payload = ReviewSource(Path(scope["repo"]), scope["candidate"], scope["seed"]).lookup(args)
                    result = {
                        "isError": "error" in payload,
                        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    }
                else:
                    cleaned = _validate_codex_tool_args(name, args)
                    if cleaned is None:
                        raise ValueError("Tool or arguments are outside the role's evidence scope")
                    result = {"content": [{"type": "text", "text": run_tool(root, name, cleaned)}]}
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            response["result"] = result
        else:
            response["error"] = {"code": -32601, "message": "Unsupported method"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    serve(Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]) if len(sys.argv) > 3 else None)
