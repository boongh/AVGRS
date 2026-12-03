"""Common CLI options and scheduling for the standalone AVGRS launchers."""

import asyncio
import math
import sys
from pathlib import Path

from tools.research_batch import SCHEDULING_MODES, ResearchBatch
from tools.token_stats import record_for


def add_batch_arguments(parser):
    parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--goal")
    parser.add_argument("--batch-size", type=int, default=3)
    parser.add_argument("--mode", choices=SCHEDULING_MODES, default="staged")
    parser.add_argument("--ucb-c", type=float)
    parser.add_argument("--require-daemon", action="store_true")
    parser.add_argument("--poll-sec", type=float, default=5)
    parser.add_argument("--poll-timeout-sec", type=float, default=3600)
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--pro-model", help="Model for research, verification, and synthesis")
    parser.add_argument("--flash-model", help="Model for implementation")
    parser.add_argument("--max-parallel", type=int, default=3, help="Maximum concurrent agent roles")
    parser.add_argument("--agent-timeout-sec", type=float, default=1800, help="Time budget per role")
    handoff = parser.add_mutually_exclusive_group()
    handoff.add_argument("--detach-benchmark", action="store_true",
                         help="Return after benchmark submission so synthesis can be consumed separately")
    handoff.add_argument("--synthesis-only", action="store_true", help="Drain ready synthesis jobs and exit")
    handoff.add_argument("--watch-synthesis", action="store_true", help="Keep polling for ready synthesis jobs")


def validate_batch_arguments(parser, options):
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
        "check_runtime": record_preflight if check_runtime is not None else None, "child_env": child_env,
    })
    return batch
