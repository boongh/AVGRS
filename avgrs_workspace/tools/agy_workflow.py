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
from tools.workflow_cli import add_batch_arguments, create_role_batch, validate_batch_arguments  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch_arguments(parser)
    parser.add_argument("--agy-bin", default="agy", help="Antigravity CLI executable")
    parser.add_argument("--model", help="Override the configured ACP model for both tiers")
    parser.add_argument("--check-auth", action="store_true", help="Open an ACP session without running a batch")
    options = parser.parse_args(argv)
    validate_batch_arguments(parser, options)
    if not (options.check_auth or options.synthesis_only or options.watch_synthesis or (options.goal or "").strip()):
        parser.error("--goal is required for a batch")
    config = load_config(options.workspace)
    models = config.get("agy_models", {})
    effort = config.get("agy_reasoning_effort", {})
    for key, values in (("agy_models", models), ("agy_reasoning_effort", effort)):
        if (not isinstance(values, dict) or values.keys() - {"pro", "flash"}
                or any(value is not None and not isinstance(value, str) for value in values.values())):
            parser.error(f"config.yaml: {key} must map pro/flash to a string or null")
    for tier in ("pro", "flash"):
        model = getattr(options, f"{tier}_model") or options.model or models.get(tier)
        setattr(options, f"{tier}_model", model.strip() if model else None)
        setattr(options, f"{tier}_effort", (effort.get(tier) or "").strip() or None)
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
                    session = await server.start_thread("Answer in the requested format.", options.pro_model)
                    await server.release_thread(session)
            except TimeoutError as exc:
                raise RuntimeError("Antigravity ACP session setup timed out") from exc
            return {"transport": "acp", "status": "ready"}

        if options.check_auth:
            return await check_session()
        agent = AgentLoop(
            root, server, config, options, harness="agy-acp", child_env=child_env,
            pro_effort=options.pro_effort, flash_effort=options.flash_effort,
            researcher_tools=("mcp_avgrs_search_experiments, mcp_avgrs_search_external_literature "
                              "and mcp_avgrs_fetch_html_pages"),
            worker_tools="mcp_avgrs_fetch_html_pages (non-PDF HTML documentation only)",
        )
        batch = create_role_batch(root, options, agent, harness="agy-acp",
                                  check_runtime=check_session, child_env=child_env)
        if options.synthesis_only or options.watch_synthesis:
            await check_session()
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
