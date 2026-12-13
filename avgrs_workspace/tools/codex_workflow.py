"""Run one AVGRS research batch through the local, ChatGPT-authenticated Codex App Server."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from copy import copy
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
    resolve_reasoning_effort,
    resolve_role_models,
    validate_batch_arguments,
)

__all__ = [
    "DEFAULT_CODEX_MODELS", "WORKER_SCHEMA", "CodexAgentLoop", "CodexError", "apply_worker_files",
    "main", "parse_args", "read_snapshot", "resolve_codex_models", "run_codex", "strict_schema",
    "validate_answer",
]

DEFAULT_CODEX_MODELS = {
    "pro": "gpt-6.2-sol",
    "flash": "gpt-6.1-terra",
}


def resolve_codex_models(config, options):
    """Resolve (pro_model, flash_model) from CLI overrides, config.yaml, and defaults."""
    roles = resolve_role_models(config or {}, options, "codex_models", defaults=DEFAULT_CODEX_MODELS)
    return roles["researcher"], roles["worker"]


class CodexAgentLoop(AgentLoop):
    def __init__(self, root, server, config, options):
        options = copy(options)
        options.role_models = resolve_role_models(config, options, "codex_models", defaults=DEFAULT_CODEX_MODELS)
        options.role_efforts = resolve_reasoning_effort(config, legacy_defaults=("high", "low"))
        options.pro_model, options.flash_model = options.role_models["researcher"], options.role_models["worker"]
        super().__init__(
            root,
            server,
            config,
            options,
            harness="codex",
            pro_effort=options.role_efforts["researcher"],
            flash_effort=options.role_efforts["worker"],
            researcher_tools=(
                "search_experiments, get_literature_context, search_external_literature, "
                "fetch_html_pages (non-PDF HTML only), and cached web search"
            ),
            worker_tools="fetch_html_pages (non-PDF HTML documentation only)",
        )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch_arguments(parser)
    parser.add_argument("--model", help="Override the configured Codex model for all roles")
    parser.add_argument("--codex-bin", default="codex", help="Codex CLI executable")
    parser.add_argument("--check-auth", action="store_true", help="Verify ChatGPT login without a batch")
    options = parser.parse_args(argv)
    validate_batch_arguments(parser, options)
    if not (options.check_auth or options.synthesis_only or options.watch_synthesis or (options.goal or "").strip()):
        parser.error("--goal is required for a batch")
    return options


async def run_codex(options):
    root = options.workspace.resolve()
    config = load_config(root)

    def search(query):
        result = batch.cli("db_cli", "search", f"--query={query}", "--limit", "10")
        return json.dumps(result)

    def lit_context(lit_id, hops=1, max_nodes=15):
        result = batch.cli(
            "db_cli",
            "lit-context",
            f"--lit-id={lit_id}",
            "--hops",
            str(hops),
            "--max-nodes",
            str(max_nodes),
        )
        return json.dumps(result)

    def external_search(query, sources=None, limit=5):
        cmd = ["external_search", f"--query={query}", "--limit", str(limit)]
        if sources:
            cmd.append(f"--sources={','.join(sources)}")
        result = batch.cli(*cmd)
        return json.dumps(result)

    def fetch_html(urls, max_chars=None):
        cmd = ["html_fetch", *(f"--url={u}" for u in urls)]
        if max_chars is not None:
            cmd.extend(["--max-chars", str(max_chars)])
        result = batch.cli(*cmd)
        return json.dumps(result)

    # Keep Codex outside the research repository. It receives only scoped data through stdio.
    with tempfile.TemporaryDirectory(prefix="avgrs-codex-") as scratch:
        executable = str(Path(options.codex_bin).resolve()) if Path(options.codex_bin).is_file() else options.codex_bin
        async with CodexAppServer(
            executable,
            scratch,
            search,
            config=config,
            external_search=external_search,
            fetch_html=fetch_html,
            lit_context=lit_context,
        ) as server:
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
    return int(result.get("rounds_completed") != result.get("rounds_requested"))


if __name__ == "__main__":
    raise SystemExit(main())
