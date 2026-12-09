"""Run AVGRS through the local Antigravity CLI's Agent Client Protocol server."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

TOOL_ROOT = str(Path(__file__).resolve().parents[1])
if TOOL_ROOT not in sys.path:
    sys.path.insert(0, TOOL_ROOT)

from tools._common import load_config  # noqa: E402
from tools.agent_loop import AgentLoop  # noqa: E402
from tools.agy_acp import AgyAcp  # noqa: E402
from tools.agy_mcp import helper_environment  # noqa: E402
from tools.workflow_cli import (  # noqa: E402
    add_batch_arguments,
    create_role_batch,
    resolve_reasoning_effort,
    resolve_role_models,
    validate_batch_arguments,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch_arguments(parser)
    parser.add_argument("--agy-bin", default="agy", help="Antigravity CLI executable")
    parser.add_argument("--model", help="Override the configured ACP model for all roles")
    parser.add_argument("--check-auth", action="store_true", help="Open an ACP session without running a batch")
    options = parser.parse_args(argv)
    validate_batch_arguments(parser, options)
    if not (options.check_auth or options.synthesis_only or options.watch_synthesis or (options.goal or "").strip()):
        parser.error("--goal is required for a batch")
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

        if options.check_auth:
            return await check_session()
        agent = AgentLoop(
            root, server, config, options, harness="agy-acp", child_env=child_env,
            pro_effort=options.pro_effort, flash_effort=options.flash_effort,
            researcher_tools=("mcp_avgrs_search_experiments, mcp_avgrs_get_literature_context, "
                              "mcp_avgrs_search_external_literature and mcp_avgrs_fetch_html_pages"),
            worker_tools="mcp_avgrs_fetch_html_pages (non-PDF HTML documentation only)",
        )
        batch = create_role_batch(root, options, agent, harness="agy-acp",
                                  check_runtime=check_session, child_env=child_env)
        return await batch.run()


def main(argv=None):
    options = parse_args(argv)
    try:
        result = asyncio.run(run_agy(options))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"AVGRS: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return int(result.get("rounds_completed") != result.get("rounds_requested"))


if __name__ == "__main__":
    raise SystemExit(main())
