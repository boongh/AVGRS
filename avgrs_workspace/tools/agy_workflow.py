"""Run AVGRS through the local Antigravity CLI's Agent Client Protocol server."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools._common import load_config
from tools.agent_loop import AgentLoop
from tools.agy_acp import AgyAcp
from tools.agy_mcp import helper_environment
from tools.workflow_cli import (
    check_responses,
    create_role_batch,
    resolve_reasoning_effort,
    resolve_role_models,
    run_workflow,
    validate_batch_arguments,
    workflow_parser,
)


def parse_args(argv=None, *, command=None):
    parser = workflow_parser("agy", __doc__, command)
    parser.add_argument("--agy-bin", default="agy", help="Antigravity CLI executable")
    parser.add_argument("--model", help="Override the configured ACP model for all roles")
    options = parser.parse_args(argv)
    validate_batch_arguments(parser, options)
    config = load_config(options.workspace)
    try:
        options.role_models = resolve_role_models(config, options, "agy_models")
        options.role_efforts = resolve_reasoning_effort(config, legacy_key="agy_reasoning_effort")
    except ValueError as exc:
        parser.error(str(exc))
    options.pro_model, options.flash_model = (options.role_models[role] for role in ("researcher", "worker"))
    options.pro_effort, options.flash_effort = (options.role_efforts[role] for role in ("researcher", "worker"))
    return options


async def run_agy(options):
    root = options.workspace.resolve()
    executable = shutil.which(options.agy_bin)
    if executable is None:
        raise RuntimeError("Antigravity CLI not found. Install agy in the agent container or pass --agy-bin.")
    config = load_config(root)
    child_env = helper_environment()
    with tempfile.TemporaryDirectory(prefix="avgrs-agy-") as scratch:
        server = AgyAcp(str(Path(executable).resolve()), Path(scratch), root)

        async def check_session():
            try:
                async with asyncio.timeout(min(30, options.agent_timeout_sec)):
                    synthesis_mode = options.synthesis_only or options.watch_synthesis
                    role = "synthesizer" if synthesis_mode else "researcher"
                    session = await server.start_thread("Answer in the requested format.", options.role_models[role])
                    await server.release_thread(session)
            except TimeoutError as exc:
                raise RuntimeError("Antigravity ACP session setup timed out") from exc
            return {"transport": "acp", "status": "ready"}

        if options.check_level in ("response", "full"):
            return await check_responses(server, options, options.role_models, options.role_efforts)
        if options.check_auth:
            return await check_session()
        agent = AgentLoop(
            root, server, config, options, harness="agy-acp", child_env=child_env,
            pro_effort=options.pro_effort, flash_effort=options.flash_effort,
        )
        batch = create_role_batch(root, options, agent, harness="agy-acp",
                                  check_runtime=check_session, child_env=child_env)
        return await batch.run()


def main(argv=None, *, command=None):
    return run_workflow(run_agy, parse_args(argv, command=command))


if __name__ == "__main__":
    raise SystemExit(main())
