"""Submit a pinned revision and observe the host daemon without occupying an agent."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from .contracts import evidence_failure
from .transitions import BENCHMARK_TERMINAL

if TYPE_CHECKING:
    from ..research_batch import ResearchBatch


def submit_verified(batch: ResearchBatch, exp_id: str, commit_hash: str) -> str:
    """Submit the approved commit and report submitted, invalid or deferred after reconciling SQLite."""
    batch.live.experiment(exp_id, "submitting")
    try:
        batch.cli(
            "submit_benchmark", "--exp-id", exp_id, "--approved-commit", commit_hash,
            "--batch-id", batch.live.data["run_id"],
        )
    except Exception as exc:  # noqa: BLE001 - reconcile the ticket before retrying a failed submission
        status = batch.statuses([exp_id]).get(exp_id)
        if status not in (BENCHMARK_TERMINAL | {"QUEUED", "RUNNING"}):
            if evidence_failure(str(exc)):
                batch.fail(exp_id, "FAILED", f"Submission validation failed: {exc}")
                batch.live.experiment(exp_id, "verification_failed")
                return "invalid"
            batch.deferred[exp_id] = str(exc)
            batch.live.experiment(exp_id, "submission_deferred")
            batch.log(f"{exp_id}: submission deferred; worktree retained. {exc}")
            return "deferred"
    batch.live.experiment(exp_id, "waiting_for_benchmark")
    return "submitted"



async def wait_for_result(batch: ResearchBatch, exp_id: str, poll_sec: float, timeout_sec: float) -> str:
    """Poll at poll_sec intervals for up to timeout_sec seconds. Return a daemon status, detached or timeout."""
    if batch.options.get("detach_benchmark"):
        batch.deferred[exp_id] = "Benchmark submitted for independent completion"
    else:
        deadline = time.monotonic() + timeout_sec
        while True:
            status = batch.statuses([exp_id]).get(exp_id)
            if status in BENCHMARK_TERMINAL:
                return status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                batch.deferred[exp_id] = f"Daemon status {status} at poll timeout"
                batch.log(f"Poll timed out; retained live worktree: {exp_id}")
                break
            await asyncio.sleep(min(poll_sec, remaining))
    batch.live.experiment(exp_id, "benchmark_deferred")
    return "detached" if batch.options.get("detach_benchmark") else "timeout"
