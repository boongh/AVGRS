"""Run one AVGRS research batch through the local, ChatGPT-authenticated Codex App Server."""

from __future__ import annotations

import sys
import tempfile
from copy import copy
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools._common import load_config
from tools.agent_loop import (
    WORKER_SCHEMA,
    AgentLoop,
    apply_worker_files,
    read_snapshot,
    strict_schema,
    validate_answer,
)
from tools.codex_app_server import CodexAppServer, CodexError
from tools.tool_registry import WorkspaceTools
from tools.workflow_cli import (
    check_responses,
    create_role_batch,
    resolve_reasoning_effort,
    resolve_role_models,
    run_workflow,
    validate_batch_arguments,
    workflow_parser,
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
        )


def parse_args(argv=None, *, command=None):
    parser = workflow_parser("codex", __doc__, command)
    parser.add_argument("--model", help="Override the configured Codex model for all roles")
    parser.add_argument("--codex-bin", default="codex", help="Codex CLI executable")
    options = parser.parse_args(argv)
    validate_batch_arguments(parser, options)
    return options


async def run_codex(options):
    root = options.workspace.resolve()
    config = load_config(root)

    tools = WorkspaceTools(lambda *args: batch.cli(*args))

    # Keep Codex outside the research repository. It receives only scoped data through stdio.
    with tempfile.TemporaryDirectory(prefix="avgrs-codex-") as scratch:
        executable = str(Path(options.codex_bin).resolve()) if Path(options.codex_bin).is_file() else options.codex_bin
        async with CodexAppServer(
            executable,
            scratch,
            tools.search,
            config=config,
            external_search=tools.external_search,
            fetch_html=tools.fetch_html,
            lit_context=tools.lit_context,
        ) as server:
            if options.check_level in ("response", "full"):
                agent = CodexAgentLoop(root, server, config, options)
                return await check_responses(server, options, agent.role_models, agent.role_efforts)
            if options.check_auth:
                return {"auth": "chatgpt", "status": "ready"}
            agent = CodexAgentLoop(root, server, config, options)

            batch = create_role_batch(root, options, agent, harness="codex")
            return await batch.run()


def main(argv=None, *, command=None):
    return run_workflow(run_codex, parse_args(argv, command=command))


if __name__ == "__main__":
    raise SystemExit(main())
