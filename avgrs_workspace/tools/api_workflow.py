"""Run an AVGRS batch directly against OpenRouter or a compatible Chat Completions endpoint."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
from pathlib import Path

TOOL_ROOT = str(Path(__file__).resolve().parents[1])
if TOOL_ROOT not in sys.path:
    sys.path.insert(0, TOOL_ROOT)

from tools._common import load_config  # noqa: E402
from tools.agent_loop import AgentLoop  # noqa: E402
from tools.api_chat import OPENROUTER_BASE_URL, ApiChat, endpoint_url  # noqa: E402
from tools.workflow_cli import (  # noqa: E402
    add_batch_arguments,
    create_role_batch,
    log,
    validate_batch_arguments,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch_arguments(parser)
    parser.add_argument("--base-url", default=OPENROUTER_BASE_URL, help="API base URL (default: OpenRouter)")
    parser.add_argument("--api-key-env", metavar="NAME", help="Environment variable holding the key (OpenRouter default: OPENROUTER_API_KEY)")
    parser.add_argument("--model", help="Override the configured model for both tiers")
    parser.add_argument("--zdr", action="store_true", help="Request OpenRouter zero-data-retention routing")
    parser.add_argument("--check-models", action="store_true", help="Only run the billable model capability checks")
    parser.add_argument("--max-tokens", type=int, help="Maximum output tokens per request (overrides api_max_tokens in config.yaml)")
    parser.add_argument("--request-timeout-sec", type=float, default=120, help="Timeout per HTTP request")
    options = parser.parse_args(argv)
    validate_batch_arguments(parser, options)
    if not (options.check_models or options.synthesis_only or options.watch_synthesis or (options.goal or "").strip()):
        parser.error("--goal is required for a batch")
    try:
        options.base_url = endpoint_url(options.base_url)
    except ValueError as exc:
        parser.error(str(exc))
    is_openrouter = options.base_url == OPENROUTER_BASE_URL
    if options.api_key_env is None:
        if not is_openrouter:
            parser.error("Specify --api-key-env NAME when using a custom endpoint")
        options.api_key_env = "OPENROUTER_API_KEY"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", options.api_key_env):
        parser.error("--api-key-env takes an environment variable name")
    config = load_config(options.workspace)
    if options.max_tokens is None:
        options.max_tokens = config.get("api_max_tokens", 8192)
        if type(options.max_tokens) is not int or options.max_tokens <= 0:
            parser.error("config.yaml: api_max_tokens must be a positive integer")
    api_models = config.get("api_models", {})
    if not isinstance(api_models, dict):
        parser.error("config.yaml: api_models must be a mapping")
    reasoning_effort = config.get("api_reasoning_effort", {})
    if not isinstance(reasoning_effort, dict) or reasoning_effort.keys() - {"pro", "flash"}:
        parser.error("config.yaml: api_reasoning_effort must be a mapping with pro and/or flash keys")
    effort_levels = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    env_model = os.environ.get("OPENROUTER_MODEL", "").strip() if is_openrouter else ""
    for tier in ("pro", "flash"):
        effort = reasoning_effort.get(tier)
        if effort is not None and effort not in effort_levels:
            parser.error(f"config.yaml: api_reasoning_effort.{tier} must be null or one of {', '.join(effort_levels)}")
        setattr(options, f"{tier}_effort", effort)
        configured_model = api_models.get(tier)
        if configured_model is not None and not isinstance(configured_model, str):
            parser.error(f"config.yaml: api_models.{tier} must be a string")
        override = getattr(options, f"{tier}_model")
        model = override or options.model or (configured_model or "").strip() or env_model
        setattr(options, f"{tier}_model", model.strip())
    if not options.pro_model or not options.flash_model:
        parser.error("Set api_models.pro and api_models.flash in config.yaml, or pass model flags")
    if options.max_tokens <= 0 or not math.isfinite(options.request_timeout_sec) or options.request_timeout_sec <= 0:
        parser.error("--max-tokens and --request-timeout-sec must be finite and positive")
    return options


async def run_api(options):
    key = os.environ.get(options.api_key_env)
    if not key:
        raise ValueError(f"Missing API key in environment variable {options.api_key_env}")
    # Workspace helpers and the Stop gate launch child processes that run candidate code.
    # Keep the client credential, including aliases for the same value, out of their environment.
    secret_names = {options.api_key_env.upper(), "OPENROUTER_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY"}
    child_env = {name: value for name, value in os.environ.items()
                 if name.upper() not in secret_names and value != key}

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

    async with ApiChat(
        options.base_url,
        key,
        search,
        external_search=external_search,
        fetch_html=fetch_html,
        zdr=options.zdr,
        max_tokens=options.max_tokens,
        timeout=options.request_timeout_sec,
    ) as client:
        async def check_models():
            log("Checking model capabilities with billable API requests")
            return await client.check_capabilities(
                options.pro_model, options.flash_model,
                pro_effort=options.pro_effort, flash_effort=options.flash_effort,
            )

        if options.check_models:
            result = await check_models()
        else:
            root = options.workspace.resolve()
            agent = AgentLoop(
                root,
                client,
                load_config(root),
                options,
                harness="api",
                pro_effort=options.pro_effort,
                flash_effort=options.flash_effort,
                researcher_tools=(
                    "search_experiments, search_external_literature, and "
                    "fetch_html_pages (non-PDF HTML only, read-through cached)"
                ),
                worker_tools="fetch_html_pages (non-PDF HTML documentation only, read-through cached)",
                child_env=child_env,
            )
            batch = create_role_batch(root, options, agent, harness="api",
                                      check_runtime=check_models, child_env=child_env)
            result = await batch.run()
        return {**result, "usage": client.usage}


def main(argv=None):
    options = parse_args(argv)
    try:
        result = asyncio.run(run_api(options))
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"AVGRS: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
