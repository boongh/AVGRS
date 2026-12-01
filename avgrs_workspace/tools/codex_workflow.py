"""Run one AVGRS research batch through the local, ChatGPT-authenticated Codex App Server."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

TOOL_ROOT = str(Path(__file__).resolve().parent.parent)
if TOOL_ROOT not in sys.path:
    sys.path.insert(0, TOOL_ROOT)

from tools._common import load_config  # noqa: E402
from tools.agent_loop import (  # noqa: E402
    WORKER_SCHEMA,
    AgentLoop,
    apply_worker_files,
    read_snapshot,
    strict_schema,
    validate_answer,
)
from tools.codex_app_server import CodexAppServer, CodexError  # noqa: E402
from tools.workflow_cli import (  # noqa: E402
    add_batch_arguments,
    create_role_batch,
    validate_batch_arguments,
)

__all__ = [
    "WORKER_SCHEMA", "CodexAgentLoop", "CodexError", "apply_worker_files", "main",
    "parse_args", "read_snapshot", "run_codex", "strict_schema", "validate_answer",
]


class CodexAgentLoop(AgentLoop):
    def __init__(self, root, server, config, options):
        super().__init__(root, server, config, options, harness="codex", pro_effort="high",
                         flash_effort="low", researcher_tools="search_experiments and cached web search")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch_arguments(parser)
    parser.add_argument("--codex-bin", default="codex", help="Codex CLI executable")
    parser.add_argument("--check-auth", action="store_true", help="Verify ChatGPT login without a batch")
    options = parser.parse_args(argv)
    if not (options.check_auth or options.synthesis_only or options.watch_synthesis or (options.goal or "").strip()):
        parser.error("--goal is required for a batch")
    validate_batch_arguments(parser, options)
    return options


async def run_codex(options):
    root = options.workspace.resolve()
    config = load_config(root)

    def search(query):
        result = batch.cli("db_cli", "search", f"--query={query}", "--limit", "10")
        return json.dumps(result)

    # Keep Codex outside the research repository. It receives only scoped data through stdio.
    with tempfile.TemporaryDirectory(prefix="avgrs-codex-") as scratch:
        executable = str(Path(options.codex_bin).resolve()) if Path(options.codex_bin).is_file() else options.codex_bin
        async with CodexAppServer(executable, scratch, search) as server:
            if options.check_auth:
                return {"auth": "chatgpt", "status": "ready"}
            agent = CodexAgentLoop(root, server, config, options)

            batch = create_role_batch(root, options, agent, harness="codex")
            return await batch.run()


def main(argv=None):
    options = parse_args(argv)
    try:
        result = asyncio.run(run_codex(options))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"AVGRS: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
