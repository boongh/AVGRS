"""Drive one bounded slot. Each action returns an outcome from transitions.py."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from . import benchmark, implementation, research, synthesis
from .contracts import Record
from .transitions import BENCHMARK, IMPLEMENTATION, RESEARCH

if TYPE_CHECKING:
    from ..research_batch import ResearchBatch


async def run_slot(
    batch: ResearchBatch,
    slot: Record,
    registration: Record,
    propose: Callable[[Record], Awaitable[tuple[Record, Record | None]]],
    poll_sec: float,
    timeout_sec: float,
) -> str:
    """Drive one selected slot to finished, skipped or deferred.

    The proposal callback receives a seed slot and returns the slot and its proposal.
    Registration indexes are shared across this round. Poll and timeout values are seconds.
    """
    exp_id = None
    try:
        state = "select"
        while state in RESEARCH:
            if state == "select":
                if slot["strategy"] == "RESUME":
                    exp_id = slot["primary_exp_id"]
                    registration["registered"].append(exp_id)
                    outcome = "resume"
                elif slot.get("skip_research") and slot.get("primary_exp_id"):
                    outcome = "retry"
                else:
                    outcome = "fresh"
            elif state == "research":
                _, proposal = await propose(slot)
                outcome = "proposal" if proposal is not None else "failed"
            elif state == "register":
                exp_id = research.register_proposal(batch, slot, proposal, registration)
                outcome = "registered" if exp_id else "rejected"
            elif state == "reopen":
                exp_id = research.prepare_direct_retry(batch, slot, registration)
                outcome = "reopened" if exp_id else "unavailable"
            else:
                raise ValueError(f"Unknown research action {state}")
            state = RESEARCH[state][outcome]

        if state == "skipped":
            return state
        state, commit = await prepare_candidate(batch, exp_id, state)
        while state in BENCHMARK:
            if state == "submit":
                outcome = benchmark.submit_verified(batch, exp_id, commit)
            elif state == "wait":
                outcome = await benchmark.wait_for_result(
                    batch, exp_id, poll_sec, timeout_sec
                )
            else:
                raise ValueError(f"Unknown benchmark action {state}")
            state = BENCHMARK[state][outcome]

        if state == "claim":
            status = batch.statuses([exp_id])[exp_id]
            return await synthesis.finish_experiment(batch, exp_id, status)
        return state
    except Exception as exc:  # noqa: BLE001 - isolate unexpected failures to this slot
        batch.live.branch(slot["slot_index"], "processing_failed")
        key = exp_id or f"Slot {slot['slot_index']}"
        batch.record_issue(key, f"Experiment processing failed: {exc}")
        if exp_id:
            batch.deferred[exp_id] = str(exc)
        return "deferred"


async def prepare_candidate(batch: ResearchBatch, exp_id: str, state: str) -> tuple[str, str | None]:
    """Run worker and verifier actions from state. Return the next state and the approved commit, if any."""
    resume = batch.resumed.get(exp_id, {})
    revision = resume.get("revision")
    iteration = resume.get("iteration", 1)
    commit = None
    try:
        while state in IMPLEMENTATION:
            if state == "inspect":
                outcome = batch.statuses([exp_id])[exp_id]
                if outcome == "IMPL_READY" and resume.get("approved_commit"):
                    commit = resume["approved_commit"]
                    outcome = "already_approved"
            elif state == "implement":
                await implementation.implement(batch, exp_id, revision=revision)
                outcome = batch.statuses([exp_id])[exp_id]
            elif state == "verify":
                commit, revision = await implementation.verify(batch, exp_id, iteration)
                if commit:
                    outcome = "approved"
                elif revision:
                    outcome = "revise"
                    iteration += 1
                elif batch.statuses([exp_id])[exp_id] == "FAILED":
                    outcome = "FAILED"
                else:
                    batch.deferred[exp_id] = "Experiment changed during review"
                    outcome = "revision_changed"
            else:
                raise ValueError(f"Unknown implementation action {state}")
            state = IMPLEMENTATION[state][outcome]
        return state, commit
    finally:
        await batch.release_experiment_sessions(exp_id)
