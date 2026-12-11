"""DEPRECATED: Antigravity Dynamic Workflow entry point; use tools/agy_workflow.py instead."""

import json
import runpy
import warnings
from pathlib import Path

DEPRECATION_NOTICE = (
    "tools/batch_workflow.py is deprecated and will be removed in a future update; "
    "use tools/agy_workflow.py instead."
)


async def run_batch(runtime):
    warnings.warn(DEPRECATION_NOTICE, DeprecationWarning, stacklevel=2)
    if callable(runtime.get("log")):
        runtime["log"](f"DEPRECATED: {DEPRECATION_NOTICE}")
    runtime["phase"]("Preflight")
    if runtime["args"].get("watch_synthesis"):
        raise ValueError("Use synthesis_only for an Antigravity workflow invocation")
    if runtime["args"].get("synthesis_only") and runtime["args"].get("detach_benchmark"):
        raise ValueError("synthesis_only and detach_benchmark are mutually exclusive")
    root = Path.cwd()
    if not (root / "tools" / "_common.py").is_file() and (root / "avgrs_workspace").is_dir():
        root /= "avgrs_workspace"
    # Load our trusted entry file by path. Antigravity cannot import local modules.
    batch = runpy.run_path(str(root / "tools" / "research_batch.py"))["ResearchBatch"]

    async def native_agent(prompt, *, context, **options):
        return await runtime["agent"](prompt, **options)

    return await batch(root, {**runtime, "agent": native_agent, "harness": "antigravity"}).run()


if "agent" in globals():
    print(json.dumps(await run_batch(globals()), indent=2))  # noqa: F704
