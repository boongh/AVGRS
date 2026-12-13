"""Common CLI options and scheduling for the standalone AVGRS launchers."""

import argparse
import asyncio
import json
import math
import sys
from pathlib import Path

from tools.research_batch import ResearchBatch, validate_rounds
from tools.token_stats import record_for

ROLE_TIERS = {"researcher": "pro", "worker": "flash", "verifier": "pro", "synthesizer": "pro"}


def role_config(config, key, *, allow_tiers=False):
    values = config.get(key, {})
    keys = set(ROLE_TIERS) | ({"pro", "flash"} if allow_tiers else set())
    if not isinstance(values, dict) or values.keys() - keys:
        raise ValueError(f"config.yaml: {key} must be a mapping with keys from {', '.join(sorted(keys))}")
    return values


def resolve_role_models(config, options, key, *, defaults=None):
    configured = role_config(config, key, allow_tiers=True)
    defaults = defaults or {}
    for name, value in configured.items():
        if value is not None and not isinstance(value, str):
            raise ValueError(f"config.yaml: {key}.{name} must be a string or null")
    models = {}
    for role, tier in ROLE_TIERS.items():
        candidates = (
            getattr(options, f"{role}_model", None), getattr(options, f"{tier}_model", None),
            getattr(options, "model", None), configured.get(role, configured.get(tier)),
            defaults.get(role, defaults.get(tier)),
        )
        models[role] = next((value.strip() for value in candidates if value and value.strip()), None)
    return models


def resolve_reasoning_effort(config, *, legacy_key=None, legacy_defaults=(None, None)):
    """Resolve shared role settings, including older tier-based configurations."""
    key = "reasoning_effort" if "reasoning_effort" in config else legacy_key
    if key is None or key not in config:
        legacy = dict(zip(("pro", "flash"), legacy_defaults))
        return {role: legacy[tier] for role, tier in ROLE_TIERS.items()}

    values = role_config(config, key, allow_tiers=True)
    supported = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    efforts = {}
    for name, value in values.items():
        if key == "agy_reasoning_effort" and isinstance(value, str):
            # Older AGY configs also accepted exact ACP display labels.
            value = value.strip() or None
        elif value is not None and value not in supported:
            raise ValueError(f"config.yaml: {key}.{name} must be null or one of {', '.join(supported)}")
        efforts[name] = value
    return {role: efforts.get(role, efforts.get(tier)) for role, tier in ROLE_TIERS.items()}


def workflow_parser(backend, description, command=None):
    """Expose the legacy script flags or the options for one canonical command."""
    prog = f"avgrs {command} --backend {backend}" if command else None
    parser = argparse.ArgumentParser(prog=prog, description=description, allow_abbrev=False)
    parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[1])
    parser.set_defaults(
        goal=None, rounds=1, batch_size=3, ucb_c=None, poll_sec=5, poll_timeout_sec=3600,
        mode="pipelined", detach_benchmark=False, synthesis_only=command == "synthesize",
        watch_synthesis=False, resume_only=command == "resume",
        check_auth=command == "check" and backend != "api",
        check_models=command == "check" and backend == "api",
    )
    if command in (None, "run"):
        parser.add_argument("--goal", required=command == "run")
        parser.add_argument("--rounds", type=int, help="Number of complete batches (default 1)")
        parser.add_argument("--ucb-c", type=float)
        parser.add_argument("--mode", choices=("pipelined",), help=argparse.SUPPRESS)
    if command in (None, "run", "resume"):
        parser.add_argument("--batch-size", type=int, help="Maximum slots per round (default 3)")
        parser.add_argument("--require-daemon", action="store_true")
        parser.add_argument("--poll-timeout-sec", type=float)
    if command != "check":
        parser.add_argument("--poll-sec", type=float)
        parser.add_argument("--report", action="store_true")
    parser.add_argument("--pro-model", help="Model for research, verification, and synthesis")
    parser.add_argument("--flash-model", help="Model for implementation")
    for role in ROLE_TIERS:
        parser.add_argument(f"--{role}-model", help=f"Override the model for the {role}")
    parser.add_argument("--max-parallel", type=int, default=3, help="Maximum concurrent agent roles")
    parser.add_argument("--agent-timeout-sec", type=float, default=1800, help="Time budget per role")
    if command in (None, "run", "resume"):
        handoff = parser.add_mutually_exclusive_group()
        handoff.add_argument("--detach-benchmark", action="store_true",
                             help="Return after submission and consume synthesis separately")
        if command is None:
            handoff.add_argument("--synthesis-only", action="store_true", help="Drain ready jobs and exit")
            handoff.add_argument("--watch-synthesis", action="store_true", help="Poll for ready jobs")
            if backend == "api":
                handoff.add_argument("--check-models", action="store_true", help="Run billable model checks")
            else:
                handoff.add_argument("--check-auth", action="store_true", help="Check login without a batch")
    if command == "synthesize":
        parser.add_argument("--watch", dest="watch_synthesis", action="store_true", help="Keep polling for jobs")
    return parser


def run_workflow(operation, options):
    try:
        result = asyncio.run(operation(options))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"AVGRS: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return int(result.get("rounds_completed") != result.get("rounds_requested"))


def validate_batch_arguments(parser, options):
    try:
        validate_rounds(vars(options))
    except ValueError as exc:
        parser.error(str(exc))
    if options.watch_synthesis:
        options.synthesis_only = False
    if not (options.check_models or options.check_auth or options.synthesis_only or options.watch_synthesis
            or options.resume_only or (options.goal or "").strip()):
        parser.error("--goal is required for a batch")
    if options.batch_size < 1 or options.max_parallel < 1:
        parser.error("--batch-size and --max-parallel must be positive")
    for name in ("agent_timeout_sec", "poll_sec", "poll_timeout_sec"):
        value = getattr(options, name)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be finite and positive")
    if options.ucb_c is not None and (not math.isfinite(options.ucb_c) or options.ucb_c < 0):
        parser.error("--ucb-c must be finite and nonnegative")


def log(*parts):
    print(*parts, file=sys.stderr, flush=True)


def create_role_batch(root, options, agent, *, harness, check_runtime=None, child_env=None):
    capacity = asyncio.Semaphore(options.max_parallel)

    async def bounded_agent(prompt, **kwargs):
        async with capacity:
            context = kwargs["context"]
            workflow_id = batch.live.data["run_id"]
            with record_for(batch.paths["state_dir"], log, harness=harness, workflow_id=workflow_id,
                            batch_id=context.get("origin_batch_id") or workflow_id,
                            role=kwargs["type_name"].removeprefix("avgrs-"), assignment=kwargs["role"],
                            experiment=context.get("exp_id")):
                return await agent(prompt, **kwargs)

    async def record_preflight():
        workflow_id = batch.live.data["run_id"]
        with record_for(batch.paths["state_dir"], log, harness=harness, workflow_id=workflow_id,
                        batch_id=workflow_id, role="preflight", assignment="Model capability checks"):
            return await check_runtime()

    async def parallel(items, operation):
        return await asyncio.gather(*(operation(item) for item in items))

    batch_options = vars(options).copy()
    if options.ucb_c is None:
        batch_options.pop("ucb_c")
    batch = ResearchBatch(root, {
        "args": batch_options, "log": log, "phase": lambda name: log(f"\n{name}"),
        "agent": bounded_agent, "parallel": parallel, "harness": harness,
        "check_runtime": record_preflight if check_runtime is not None else None,
        "release_sessions": getattr(agent, "release_experiment_sessions", None),
        "child_env": child_env,
    })
    return batch
