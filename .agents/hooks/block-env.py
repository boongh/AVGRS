#!/usr/bin/env python3
"""PreToolUse hook to block reading/writing .env files or dumping env vars."""

import json
import re
import sys
from pathlib import Path

ENV_FILE_RE = re.compile(r"(^|[\\/])\.env(\.|$)", re.IGNORECASE)
ALLOWED_BASENAMES = {".env.example", ".env.sample", ".env.template"}

CMD_BLOCK_RE = re.compile(
    r"(^|[;&|\s])(printenv|env)(\s|$)|(^|[\s'\"/\\])\.env(\.(?!example\b|sample\b|template\b)|\b)",
    re.IGNORECASE,
)


def deny(reason: str) -> None:
    print(json.dumps({"decision": "deny", "reason": reason}))
    sys.exit(0)


def allow() -> None:
    print(json.dumps({"decision": "allow"}))
    sys.exit(0)


def main() -> None:
    payload = json.load(sys.stdin)
    tool_call = payload.get("toolCall", {})
    args = tool_call.get("args", {}) or {}

    # Check file-based tools (Path / AbsolutePath / TargetFile)
    for key in ("Path", "path", "AbsolutePath", "TargetFile"):
        val = args.get(key)
        if isinstance(val, str) and val:
            name = Path(val).name.lower()
            if name not in ALLOWED_BASENAMES and ENV_FILE_RE.search(val):
                deny(f"Access to {name} is blocked by workspace hook.")

    # Check shell commands
    cmd = args.get("CommandLine") or args.get("command") or ""
    if isinstance(cmd, str) and cmd and CMD_BLOCK_RE.search(cmd):
        deny("Command referencing .env or environment dump is blocked by workspace hook.")

    allow()


if __name__ == "__main__":
    main()
