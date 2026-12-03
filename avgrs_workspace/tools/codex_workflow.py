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
    "DEFAULT_CODEX_MODELS", "WORKER_SCHEMA", "CodexAgentLoop", "CodexError", "apply_worker_files",
    "main", "parse_args", "read_snapshot", "resolve_codex_models", "run_codex", "strict_schema",
    "validate_answer",
]

DEFAULT_CODEX_MODELS = {
    "pro": "gpt-6.2-sol",
    "flash": "gpt-6.1-terra",
}


def _clean_model_name(value):
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def resolve_codex_models(config, options):
    """Resolve (pro_model, flash_model) from CLI overrides, config.yaml, and defaults."""
    codex_models = (config or {}).get("codex_models")
    if not isinstance(codex_models, dict):
        codex_models = {}
    cli_default = _clean_model_name(getattr(options, "model", None))
    return tuple(
        _clean_model_name(getattr(options, attr, None))
        or cli_default
        or _clean_model_name(codex_models.get(tier))
        or DEFAULT_CODEX_MODELS[tier]
        for tier, attr in (("pro", "pro_model"), ("flash", "flash_model"))
    )


class CodexAgentLoop(AgentLoop):
    def __init__(self, root, server, config, options):
        super().__init__(
            root,
            server,
            config,
            options,
            harness="codex",
            pro_effort="high",
            flash_effort="low",
            researcher_tools=(
                "search_experiments, search_external_literature, "
                "fetch_html_pages (non-PDF HTML only), and cached web search"
            ),
            worker_tools="fetch_html_pages (non-PDF HTML documentation only)",
        )
        pro_model, flash_model = resolve_codex_models(config, options)
        self.models = {"pro": (pro_model, "high"), "flash": (flash_model, "low")}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch_arguments(parser)
    parser.add_argument("--model", help="Default Codex model for both tiers (overrides config.yaml)")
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
            external_search=external_search,
            fetch_html=fetch_html,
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
