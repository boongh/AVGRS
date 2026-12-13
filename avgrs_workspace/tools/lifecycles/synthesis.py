"""Publish results and clean up, with renewable leases for submitted jobs."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .contracts import (
    EVIDENCE_GUIDANCE,
    SYNTH_SCHEMA,
    Record,
    SynthesisResult,
    evidence_failure,
)
from .literature import (
    _normalize_lit_title,
    _normalize_source_ref,
    _parse_literature_links,
    _record_literature_links,
)
from .transitions import SYNTHESIS, SYNTHESIS_STATUSES

if TYPE_CHECKING:
    from ..research_batch import ResearchBatch


def should_synthesize(batch: ResearchBatch, exp_id: str, status: str) -> bool:
    """Decide whether the outcome and available evidence warrant a writeup."""
    if any(evidence_failure(reason) for reason in batch.issues.get(exp_id, [])):
        return False
    if status != "FAILED":
        return status in SYNTHESIS_STATUSES
    try:
        telemetry = json.loads(
            batch.artifact(exp_id, "telemetry.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return True
    return (
        not isinstance(telemetry, dict)
        or telemetry.get("benchmark_mode") != "synthetic"
    )


async def synthesize(
    batch: ResearchBatch,
    item: tuple[str, str],
    *,
    run_id: str | None = None,
    origin_batch_id: str | None = None,
) -> SynthesisResult:
    """Return experiment ID, status, findings and error for one terminal experiment."""
    exp_id, status = item
    batch.live.experiment(exp_id, "synthesizing")
    directory = batch.artifact(exp_id, "HYPOTHESIS.md").parent
    run_context = f" Benchmark run ID: {run_id}." if run_id else ""
    if (directory / "candidate.diff").exists():
        batch.check_diff(directory / "candidate.diff")
    result, error = await batch.call_agent(
        "avgrs-synthesizer",
        f"Synthesizer {exp_id}",
        "pro",
        SYNTH_SCHEMA,
        f"{EVIDENCE_GUIDANCE}"
        "Return a Markdown writeup and any generalizable literature or dead ends. Distinguish "
        "implementation errors from benchmark evidence. Treat any synthetic telemetry as "
        "an infrastructure diagnostic. Use empty arrays for absent findings or links. "
        "Link findings by title or existing literature ID. "
        "Read the available HYPOTHESIS.md, candidate.diff, telemetry.json, and error.log, "
        "along with any committed src/ snapshots.\n\n"
        f"Experiment {exp_id} ended with {status}.{run_context} Artifact directory: {directory}.",
        exp_id=exp_id,
        origin_batch_id=origin_batch_id,
    )
    if error and evidence_failure(error):
        raise RuntimeError(error)
    batch.live.experiment(exp_id, "synthesis_pending_save")
    return exp_id, status, result, error


def save_synthesis(
    batch: ResearchBatch,
    exp_id: str,
    status: str,
    result: Record | None,
    error: str | None,
) -> None:
    """Persist inline findings and literature for an experiment without a queue job."""
    if error:
        batch.record_issue(exp_id, f"Synthesis agent failed: {error}")
    result = result or {}
    writeup = result.get("writeup_markdown", "").strip()
    path = batch.artifact(exp_id, "writeup.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        (
            writeup
            or f"# {exp_id}\n\nOutcome: {status}. See the available experiment artifacts."
        )
        + "\n",
        encoding="utf-8",
    )
    batch.cli("db_cli", "finalize", "--exp-id", exp_id, "--status", status)
    literature = result.get("literature", [])
    if status == "IMPL_FAILED" and not any(
        item["category"] == "KNOWN_DEAD_END" for item in literature
    ):
        batch.cli("db_cli", "clear-impl-failure-tag", "--exp-id", exp_id)
        error_path = batch.artifact(exp_id, "error.log")
        detail = (
            error_path.read_text(encoding="utf-8", errors="replace")
            if error_path.is_file()
            else ""
        )
        summary = (
            " ".join(detail.split())[:700]
            or "The implementation did not pass the worker gate."
        )
        literature = [
            *literature,
            {
                "title": f"{exp_id} implementation failure",
                "category": "KNOWN_DEAD_END",
                "summary": f"Specific to this implementation: {summary}",
            },
        ]
    added_by_title = {}
    for item in literature:
        lit = batch.cli(
            "db_cli",
            "add-lit",
            f"--title={item['title']}",
            "--category",
            item["category"],
            f"--summary={item['summary']}",
        )
        added_by_title[_normalize_lit_title(item["title"])] = lit["lit_id"]
        batch.cli(
            "db_cli", "link-lit", "--exp-id", exp_id, "--lit-id", lit["lit_id"]
        )
    raw_links = result.get("literature_links")
    if raw_links:
        try:
            parsed_links = _parse_literature_links(raw_links)
        except ValueError as exc:
            batch.log(f"Ignoring invalid synthesis literature_links for {exp_id}: {exc}")
            parsed_links = []
        if parsed_links:
            all_lit = {
                row["lit_id"]: row
                for row in batch.rows("SELECT lit_id, title, source_ref FROM literature")
            }
            lit_by_ref = {}
            lit_by_title = dict(added_by_title)
            for lid, record in all_lit.items():
                if rk := _normalize_source_ref(record.get("source_ref")):
                    lit_by_ref.setdefault(rk, lid)
                if tk := _normalize_lit_title(record.get("title")):
                    lit_by_title.setdefault(tk, lid)
            _record_literature_links(batch, parsed_links, all_lit, lit_by_ref, lit_by_title)


async def renew_synthesis(batch: ResearchBatch, keys: tuple[str, str]) -> None:
    """Renew the lease using the run ID and claim token until ownership ends or the task is cancelled."""
    while True:
        await asyncio.sleep(30)
        try:
            if not batch.cli("synthesis_queue", "renew", *keys)["owned"]:
                return
        except (OSError, RuntimeError, ValueError) as exc:
            batch.log(f"Could not renew synthesis lease: {exc}")


async def finish_experiment(batch: ResearchBatch, exp_id: str, status: str, *, queued_only: bool = False) -> str:
    """Claim, publish and clean up one result. With queued_only, skip untracked work. Return the
    terminal slot state.
    """
    state = "claim"
    heartbeat = None
    job = None
    result = None
    error = None

    def update(action: str, payload: Any = None) -> None:
        """Apply a lease-protected queue action and raise if ownership was lost."""
        stdin = json.dumps(payload) if action in ("save", "release") else None
        if not batch.cli("synthesis_queue", action, job["run_id"], job["token"], stdin=stdin)["owned"]:
            raise RuntimeError("Synthesis lease expired or was reclaimed")

    try:
        while state in SYNTHESIS:
            if state == "claim":
                scope = ["--batch-id", batch.live.data["run_id"]] if batch.rounds > 1 else []
                claimed = batch.cli("synthesis_queue", "claim", exp_id, *scope)
                if not claimed["tracked"]:
                    outcome = "untracked" if queued_only else "inline"
                elif claimed.get("pending"):
                    batch.deferred.setdefault(exp_id, "Synthesis or cleanup is pending in the queue")
                    outcome = "pending"
                elif job := claimed.get("job"):
                    keys = (job["run_id"], job["token"])
                    heartbeat = asyncio.create_task(renew_synthesis(batch, keys))
                    status = job["status"]
                    outcome = "saved" if job["saved"] else "leased"
                else:
                    outcome = "complete"
            elif state == "synthesize":
                if should_synthesize(batch, exp_id, status):
                    _, _, result, error = await synthesize(
                        batch, (exp_id, status), run_id=job["run_id"] if job else None,
                        origin_batch_id=job.get("batch_id") if job else None,
                    )
                    if job and (error or result is None):
                        raise RuntimeError(error or "Synthesizer returned no result")
                    if batch.rounds > 1 and (error or not (result or {}).get("writeup_markdown", "").strip()):
                        raise RuntimeError(error or "Synthesizer returned no writeup")
                    outcome = "writeup"
                else:
                    outcome = "no_findings"
            elif state == "save":
                if job:
                    update("save", result)
                elif result is not None or error:
                    save_synthesis(batch, exp_id, status, result, error)
                outcome = "saved"
            elif state == "cleanup":
                batch.live.experiment(exp_id, "cleaning_up")
                if job:
                    update("finish")
                else:
                    batch.cli("worktree_cli", "cleanup", "--exp-id", exp_id)
                    if (batch.paths["worktrees_dir"] / exp_id).exists():
                        raise RuntimeError("Worktree still exists")
                outcome = "cleaned"
            else:
                raise ValueError(f"Unknown synthesis action {state}")
            state = SYNTHESIS[state][outcome]

        if state == "finished":
            batch.live.experiment(exp_id, "finished")
            batch.deferred.pop(exp_id, None)
        return state
    except (Exception, asyncio.CancelledError) as exc:
        if job:
            with suppress(OSError, RuntimeError, ValueError):
                update("release", str(exc) if isinstance(exc, Exception) else None)
        if isinstance(exc, asyncio.CancelledError):
            raise
        batch.deferred[exp_id] = "Synthesis or cleanup can be retried"
        batch.live.experiment(exp_id, "cleanup_failed" if state == "cleanup" else "synthesis_save_failed")
        batch.record_issue(exp_id, f"Could not finish experiment: {exc}")
        return "deferred"
    finally:
        if heartbeat:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
