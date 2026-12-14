"""Worker and verifier actions. Only approved commit identities cross into submission."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from ..shadow_decisions import shadow_verification
from .contracts import (
    IMPORT_GUIDANCE,
    VERIFY_SCHEMA,
    Record,
)

if TYPE_CHECKING:
    from ..research_batch import ResearchBatch


async def implement(batch: ResearchBatch, exp_id: str, *, revision: Record | None = None) -> None:
    """Run the worker with optional revision feedback. Read the resulting gate status from SQLite."""
    batch.live.experiment(exp_id, "implementing")
    worktree = batch.paths["worktrees_dir"] / exp_id
    assignment = f"[AVGRS_EXP_ID: {exp_id}]"
    if batch.harness == "agy-acp":
        prompt = "Implement the supplied hypothesis using the assigned source snapshots."
    else:
        prompt = (
            f"Assigned worktree: {worktree}\n"
            f"Hypothesis path: {worktree / 'HYPOTHESIS.md'}\n"
            f"{assignment}"
        )
    prompt += f"\n\n{IMPORT_GUIDANCE}"
    if exp_id in batch.resumed:
        prompt += (
            "\nThis experiment was interrupted. Continue from the existing files, "
            "preserve partial work, and address any validation feedback."
        )
    revision_prompt = ""
    retry_prompt = ""
    context = {"exp_id": exp_id, "keep_session": True}
    if revision is not None:
        context["revision_file"] = revision["review_file"]
        context["revision_feedback"] = revision["reason"]
        revision_prompt = (
            "\n\nThe semantic verifier rejected the previous implementation. "
            "Revise the existing code in this worktree to address its feedback while "
            f"preserving the hypothesis.\n\nVerifier feedback:\n{revision['reason']}"
        )
    elif exp_id in batch.direct_retries:
        prior_error = batch.direct_retries[exp_id]
        retry_prompt = (
            "\n\nThis experiment previously failed implementation (IMPL_FAILED). "
            "Re-implement the existing hypothesis cleanly in this fresh worktree, "
            "keeping src/interface.py and tests/smoke_test.py untouched."
        )
        if prior_error:
            retry_prompt += f"\n\nPrevious error log:\n{prior_error}"
    _, error = await batch.call_agent(
        "avgrs-worker",
        f"Worker {exp_id}",
        "flash",
        {"type": "string"},
        f"{prompt}{revision_prompt}{retry_prompt}",
        **context,
    )
    status = batch.statuses([exp_id]).get(exp_id)
    if status == "IN_PROGRESS":
        batch.fail(
            exp_id,
            "IMPL_FAILED",
            error or "Worker ended without passing the Stop gate",
        )
    elif status == "IMPL_READY" and exp_id in batch.direct_retries:
        batch.cli("db_cli", "clear-impl-failure-tag", "--exp-id", exp_id)
    batch.live.experiment(
        exp_id,
        "verifier_pending" if status == "IMPL_READY" else "implementation_failed",
    )


async def verify(batch: ResearchBatch, exp_id: str, iteration: int) -> tuple[str | None, Record | None]:
    """Review iteration starts at one. Return (approved commit, revision feedback). Both are None on
    failure or a changed revision.
    """
    resume = batch.resumed.get(exp_id, {})
    batch.live.experiment(exp_id, "verifying")
    try:
        diff = batch.cli(
            "worktree_cli", "export-diff", "--exp-id", exp_id, "--commit"
        )
        for artifact in (Path(diff["diff_path"]), Path(diff["review_diff_path"])):
            batch.check_diff(artifact)
        if not diff["review_has_changes"]:
            raise ValueError("Candidate diff is empty against the review base")
        review_path = Path(diff["review_diff_path"])
        commit_hash = diff["commit_hash"]
        base_commit = diff["review_base_commit"]
        if iteration == 1:
            verify_prompt = (
                "Return approval and concrete reasoning. The script submits "
                "approved candidates to the host daemon. "
                f"Review {review_path} for commit {commit_hash} against {batch.artifact(exp_id, 'HYPOTHESIS.md')}."
            )
        else:
            verify_prompt = (
                "Return approval and concrete reasoning. The script submits "
                "approved candidates to the host daemon. "
                f"Review the revised diff {review_path} for commit {commit_hash} against "
                f"the hypothesis and prior feedback (iteration {iteration}/{batch.max_verification_iterations})."
            )
        if iteration == resume.get("iteration") and resume.get("prior_feedback"):
            verify_prompt += f"\nPrevious verifier feedback:\n{resume['prior_feedback']}"
        parent_review = diff.get("parent_review")
        base_label = (
            f"primary seed {parent_review['exp_id']}"
            if parent_review and parent_review["commit_hash"] else "the workspace baseline"
        )
        verify_prompt += (
            f"\n{IMPORT_GUIDANCE}"
            f"\nThe patch compares {base_label} at {base_commit} to the candidate at {commit_hash}. "
        )
        review, error = await batch.call_agent(
            "avgrs-verifier",
            f"Verifier {exp_id}",
            "pro",
            VERIFY_SCHEMA,
            verify_prompt,
            exp_id=exp_id,
            review_file=review_path.name,
            commit_hash=commit_hash,
            review_base_commit=base_commit,
            iteration=iteration,
            keep_session=True,
        )
        review = review if isinstance(review, dict) else {}
        approved = review.get("approved")
        reason = review.get("reason")
        if not error and (type(approved) is not bool or not isinstance(reason, str)):
            error = "Verifier did not return a valid decision"
        decision = {
            "exp_id": exp_id,
            "commit_hash": commit_hash,
            "review_base_commit": base_commit,
            "source_entry": "src/candidate.py",
            "review_file": review_path.name,
            "approved": not error and approved is True,
            "reason": error or reason,
            "iteration": iteration,
        }
        if parent_review:
            decision["parent_review"] = {
                "exp_id": parent_review["exp_id"],
                "commit_hash": parent_review["commit_hash"],
                "review_file": review_path.name if parent_review["commit_hash"] else None,
            }
        record = batch.artifact(exp_id, "verification.json")
        with tempfile.TemporaryDirectory(dir=record.parent) as staging:
            temp_record = Path(staging) / "verification.json"
            temp_record.write_text(json.dumps(decision, indent=2), encoding="utf-8")
            temp_record.replace(record)
        await shadow_verification(batch, decision, review_path, failed=bool(error))
        if error:
            raise ValueError(error)
        if not approved:
            feedback = reason.strip() or "Verifier did not provide a reason for rejection"
            rejection = f"Semantic verifier rejected iteration {iteration}/{batch.max_verification_iterations}: {feedback}"
            if iteration >= batch.max_verification_iterations:
                raise ValueError(rejection)
            reopened = batch.cli(
                "db_cli", "reopen-for-revision", "--exp-id", exp_id, "--commit-hash", commit_hash,
            )["reopened"]
            if not reopened:
                batch.record_issue(exp_id, "Could not reopen for revision because the reviewed experiment changed")
                return None, None
            batch.log(f"{exp_id}: {rejection}. Returning to the worker.")
            batch.live.experiment(exp_id, "worker_pending")
            return None, {"reason": feedback, "review_file": review_path.name}
    except Exception as exc:  # noqa: BLE001 - fail closed on any incomplete review
        batch.fail(exp_id, "FAILED", f"Verification failed: {exc}")
        batch.live.experiment(exp_id, "verification_failed")
        return None, None

    return commit_hash, None
