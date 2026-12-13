"""Run an AVGRS batch directly against OpenRouter or a compatible Chat Completions endpoint."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
from contextlib import AsyncExitStack
from pathlib import Path

TOOL_ROOT = str(Path(__file__).resolve().parents[1])
if TOOL_ROOT not in sys.path:
    sys.path.insert(0, TOOL_ROOT)

from tools._common import load_config  # noqa: E402
from tools.agent_loop import AgentLoop  # noqa: E402
from tools.api_chat import (  # noqa: E402
    OPENROUTER_BASE_URL,
    ApiChat,
    ApiError,
    endpoint_url,
    normalize_provider_slugs,
)
from tools.workflow_cli import (  # noqa: E402
    ROLE_TIERS,
    add_batch_arguments,
    create_role_batch,
    log,
    resolve_reasoning_effort,
    resolve_role_models,
    role_config,
    validate_batch_arguments,
)


def resolve_api_routes(config, options):
    configured_urls = role_config(config, "api_base_urls")
    configured_keys = role_config(config, "api_key_envs")
    for role, name in configured_keys.items():
        if name is not None and (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)):
            raise ValueError(f"config.yaml: api_key_envs.{role} must name an environment variable or be null")

    models = resolve_role_models(config, options, "api_models")
    efforts = resolve_reasoning_effort(config, legacy_key="api_reasoning_effort")
    cli_url = endpoint_url(options.base_url) if options.base_url is not None else None
    if options.api_key_env is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", options.api_key_env):
        raise ValueError("--api-key-env takes an environment variable name")
    synthesis_mode = options.synthesis_only or options.watch_synthesis
    roles = ("synthesizer",) if synthesis_mode and not options.check_models else ROLE_TIERS
    routes = {}
    for role in roles:
        configured_url = configured_urls.get(role)
        if configured_url is not None and not isinstance(configured_url, str):
            raise ValueError(f"config.yaml: api_base_urls.{role} must be a URL string or null")
        try:
            saved_url = endpoint_url(configured_url) if configured_url is not None else OPENROUTER_BASE_URL
        except ValueError as exc:
            raise ValueError(f"config.yaml: api_base_urls.{role}: {exc}") from exc
        base_url = cli_url or saved_url
        key_env = options.api_key_env or (configured_keys.get(role) if base_url == saved_url else None)
        model = models[role]
        if base_url == OPENROUTER_BASE_URL:
            key_env = key_env or "OPENROUTER_API_KEY"
            model = model or os.environ.get("OPENROUTER_MODEL", "").strip()
        elif options.zdr:
            raise ValueError(f"--zdr requires the OpenRouter endpoint for every active role ({role} uses a custom endpoint)")
        if not key_env:
            raise ValueError(f"Set api_key_envs.{role} or --api-key-env when using a custom endpoint")
        if not model:
            raise ValueError(f"Set api_models.{role} in config.yaml or pass a model flag")
        models[role] = model
        routes[role] = (base_url, key_env)
    if options.api_key_env is not None and len({url for url, _ in routes.values()}) > 1:
        raise ValueError("Use api_key_envs to specify credentials for mixed endpoints")
    return routes, models, efforts, tuple(name for name in configured_keys.values() if name)


def resolve_api_providers(config, routes):
    shared_ignore = normalize_provider_slugs(config.get("api_provider_ignore"), "config.yaml: api_provider_ignore")
    configured_orders = role_config(config, "api_provider_order", allow_tiers=True)
    parsed_orders = {
        name: normalize_provider_slugs(values, f"config.yaml: api_provider_order.{name}")
        for name, values in configured_orders.items()
    }
    providers = {}
    for role, (base_url, _) in routes.items():
        if base_url != OPENROUTER_BASE_URL:
            providers[role] = ((), ())
            continue
        tier = ROLE_TIERS[role]
        order = parsed_orders.get(role, parsed_orders.get(tier, ()))
        if overlap := set(order) & set(shared_ignore):
            raise ValueError(
                f"config.yaml: api_provider_order.{role} overlaps api_provider_ignore: "
                f"{', '.join(sorted(overlap))}"
            )
        providers[role] = (order, shared_ignore)
    return providers


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch_arguments(parser)
    parser.add_argument("--base-url", help="Override the API base URL for all roles (default: OpenRouter)")
    parser.add_argument("--api-key-env", metavar="NAME", help="Override the API key environment variable for a single endpoint")
    parser.add_argument("--model", help="Override the configured model for all roles")
    parser.add_argument("--zdr", action="store_true", help="Request OpenRouter zero-data-retention routing")
    parser.add_argument("--check-models", action="store_true", help="Only run the billable model capability checks")
    parser.add_argument("--max-tokens", type=int, help="Maximum output tokens per request (overrides api_max_tokens in config.yaml)")
    parser.add_argument("--request-timeout-sec", type=float,
                        help="Timeout per HTTP request in seconds (overrides api_request_timeout_sec in config.yaml)")
    options = parser.parse_args(argv)
    validate_batch_arguments(parser, options)
    if not (options.check_models or options.synthesis_only or options.watch_synthesis or (options.goal or "").strip()):
        parser.error("--goal is required for a batch")
    config = load_config(options.workspace)
    if options.max_tokens is None:
        options.max_tokens = config.get("api_max_tokens", 8192)
        if type(options.max_tokens) is not int or options.max_tokens <= 0:
            parser.error("config.yaml: api_max_tokens must be a positive integer")
    if options.request_timeout_sec is None:
        options.request_timeout_sec = config.get("api_request_timeout_sec", 300)
        if (
            isinstance(options.request_timeout_sec, bool)
            or not isinstance(options.request_timeout_sec, (int, float))
            or not math.isfinite(options.request_timeout_sec)
            or options.request_timeout_sec <= 0
        ):
            parser.error("config.yaml: api_request_timeout_sec must be a positive finite number")
        options.request_timeout_sec = float(options.request_timeout_sec)
    try:
        options.role_routes, options.role_models, options.role_efforts, options.configured_keys = resolve_api_routes(config, options)
        options.role_providers = resolve_api_providers(config, options.role_routes)
    except ValueError as exc:
        parser.error(str(exc))
    options.base_url, options.api_key_env = next(iter(options.role_routes.values()))
    options.pro_model, options.flash_model = (options.role_models[role] for role in ("researcher", "worker"))
    options.pro_effort, options.flash_effort = (options.role_efforts[role] for role in ("researcher", "worker"))
    if options.max_tokens <= 0 or not math.isfinite(options.request_timeout_sec) or options.request_timeout_sec <= 0:
        parser.error("--max-tokens and --request-timeout-sec must be finite and positive")
    return options


async def run_api(options):
    config = load_config(options.workspace)
    keys = {}
    for role, (_, key_env) in options.role_routes.items():
        key = os.environ.get(key_env)
        if not key:
            raise ValueError(f"Missing API key in environment variable {key_env} ({role})")
        keys[key_env] = key
    # Workspace helpers and the Stop gate launch child processes that run candidate code.
    # Keep configured credentials and aliases for their values out of their environment.
    secret_names = {"OPENROUTER_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"}
    secret_names.update(name.upper() for name in (*keys, *options.configured_keys))
    secret_values = {value for name, value in os.environ.items() if name.upper() in secret_names and value}
    child_env = {name: value for name, value in os.environ.items()
                 if name.upper() not in secret_names and value not in secret_values}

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

    role_providers = getattr(options, "role_providers", {})
    async with AsyncExitStack() as sessions:
        clients = {}
        role_clients = {}
        for role, route in options.role_routes.items():
            order, ignore = role_providers.get(role, ((), ()))
            client_key = (*route, order, ignore)
            if client_key not in clients:
                base_url, key_env = route
                clients[client_key] = await sessions.enter_async_context(ApiChat(
                    base_url, keys[key_env], search, config=config, external_search=external_search, fetch_html=fetch_html,
                    lit_context=lit_context, zdr=options.zdr, max_tokens=options.max_tokens,
                    timeout=options.request_timeout_sec,
                    provider_order=order, provider_ignore=ignore, allow_fallbacks=False,
                ))
            role_clients[role] = clients[client_key]

        async def check_models():
            log("Checking model capabilities with billable API requests")
            checked = set()
            for role, client in role_clients.items():
                model, effort = options.role_models[role], options.role_efforts[role]
                researcher = role == "researcher"
                worker = role == "worker"
                verifier = role == "verifier"
                mode = role if role in {"researcher", "worker", "verifier"} else "structured"
                check = (options.role_routes[role], role_providers.get(role, ((), ())), model, effort, mode)
                try:
                    if researcher:
                        await client.check_research_tools(model, effort=effort)
                    if check not in checked:
                        await client.check_structured_output(
                            model, effort=effort, worker=worker, researcher=researcher, verifier=verifier,
                        )
                        checked.add(check)
                except ApiError as exc:
                    message = f"{role.capitalize()} capability check failed ({model}): {exc}"
                    log(f"Preflight failed: {message}")
                    raise ApiError(message) from exc
            return {"status": "ready", "pro_model": options.pro_model, "flash_model": options.flash_model,
                    "models": options.role_models}

        if options.check_models:
            result = await check_models()
        else:
            root = options.workspace.resolve()
            agent = AgentLoop(
                root,
                next(iter(role_clients.values())),
                config,
                options,
                harness="api",
                pro_effort=options.pro_effort,
                flash_effort=options.flash_effort,
                researcher_tools=(
                    "search_experiments, get_literature_context, search_external_literature, and "
                    "fetch_html_pages (non-PDF HTML only, read-through cached)"
                ),
                worker_tools="fetch_html_pages (non-PDF HTML documentation only, read-through cached)",
                child_env=child_env,
                role_servers=role_clients,
            )
            batch = create_role_batch(root, options, agent, harness="api",
                                      check_runtime=check_models, child_env=child_env)
            result = await batch.run()
        usage = {}
        for client in clients.values():
            for name, count in client.usage.items():
                if name == "models":
                    models = usage.setdefault(name, {})
                    for model, model_count in count.items():
                        models[model] = models.get(model, 0) + model_count
                else:
                    usage[name] = usage.get(name, 0) + count
        return {**result, "usage": usage}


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
    return int(result.get("rounds_completed") != result.get("rounds_requested"))


if __name__ == "__main__":
    raise SystemExit(main())
