"""Build the research assignment, register unique proposals, or reopen failed work."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..research_goals import goal_prompt, save_goal
from .contracts import (
    EVIDENCE_GUIDANCE,
    IMPORT_GUIDANCE,
    INITIAL_CONTEXT_TOP_K,
    PROPOSAL_SCHEMA,
    Record,
)
from .literature import (
    _index_literature_record,
    _parse_literature_links,
    _parse_new_literature,
    _record_literature_links,
    _record_new_literature,
)

if TYPE_CHECKING:
    from ..research_batch import ResearchBatch


async def research(
    batch: ResearchBatch,
    slot: Record,
    dead_ends: list[Record],
    literature: dict[str, Record],
    *,
    on_first_response: Callable[[], None] | None = None,
) -> tuple[Record, Record | None]:
    """Return the assigned slot and its proposal, or None in place of a failed proposal."""
    role = f"Researcher {slot['slot_index']} ({slot['strategy']})"
    try:
        seeds = [slot["primary_exp_id"], slot["secondary_exp_id"]]
        contexts = [
            batch.cli(
                "db_cli", "context", "--exp-id", exp_id, "--hops", "2",
                "--top-k", str(INITIAL_CONTEXT_TOP_K),
            )
            for exp_id in seeds
            if exp_id
        ]
        for seed in filter(None, seeds):
            diff_path = batch.artifact(seed, "candidate.diff")
            if diff_path.exists():
                batch.check_diff(diff_path)
        target_lit = literature.get(slot["target_lit_id"])
        target_lit_context = None
        if slot["target_lit_id"]:
            try:
                target_lit_context = batch.cli(
                    "db_cli",
                    "lit-context",
                    "--lit-id",
                    slot["target_lit_id"],
                    "--hops",
                    "1",
                )
            except (OSError, RuntimeError, ValueError, KeyError):
                target_lit_context = None
        orthogonal_line = ""
        if slot["strategy"] == "NOVEL_ROOT":
            existing = [
                row["title"]
                for row in batch.rows(
                    "SELECT title FROM experiments ORDER BY exp_id DESC LIMIT 20"
                )
            ]
            orthogonal_line = f"Existing experiments to stay orthogonal to: {json.dumps(existing)}\n"
        goal_line = goal_prompt("avgrs-researcher", batch.round_goal) + "\n"
        dead_ends_line = f"Recent known dead ends: {json.dumps(dead_ends)}\n"
        assignment = (
            f"Assigned slot: {json.dumps(slot)}\n"
            f"Two-hop lineage: {json.dumps(contexts)}\n"
            f"Assigned literature: {json.dumps(target_lit)}\n"
            + (
                f"Assigned literature graph context: {json.dumps(target_lit_context)}\n"
                if target_lit_context is not None
                else ""
            )
        )
        sources = "Check the supplied baseline interface, candidate, and available parent diffs. "
        instructions = (
            f"{EVIDENCE_GUIDANCE}{IMPORT_GUIDANCE} {sources}"
            "Return exactly the assigned parents and relation, using null for absent parents. "
            "Include the assigned literature ID if present and use existing IDs in lit_ids for "
            "other literature already in state/state.db. For any new external papers or prior art "
            "you reviewed, emit concise reusable summaries in new_literature (title, category, "
            "summary, source_ref such as an arXiv ID, DOI, URL, or null) so AVGRS saves them to "
            "the literature bank via add-lit for future agents to reuse without re-summarizing "
            "(use [] if no new literature was reviewed). When papers build on, cite, contradict, "
            "or complement each other, emit edges in literature_links (src, dst, relation in "
            "EXTENDS|CITES|CONTRADICTS|COMPLEMENTS, rationale or null; src/dst may be an existing "
            "lit_id or the title/source_ref of a new_literature entry; use [] if none). "
            "When a slot has a primary parent with a recorded commit, the worker's worktree "
            "branches directly from that commit and inherits the entire src package. "
            "Specify the exact delta from the primary parent "
            "(and any mechanisms to carry over from a secondary parent) without instructing the "
            "worker to manually apply a parent diff file. For root slots or parents without a "
            "recorded commit, the worker begins at the baseline, so include enough "
            "implementation detail in hypothesis_markdown to implement the proposal from "
            "scratch. Return one proposal for registration. "
            f"Keep hypothesis_markdown within {batch.config['max_hypothesis_bytes']} UTF-8 bytes including a final newline."
        )
        context = {"seed_ids": [seed for seed in seeds if seed]}
        if on_first_response is not None:
            context["on_first_response"] = on_first_response
        context["shared_research_prompt"] = f"{instructions}\n\n{goal_line}{dead_ends_line}".rstrip()
        prompt = f"{assignment}{orthogonal_line}".rstrip("\n")
        proposal, _ = await batch.call_agent(
            "avgrs-researcher", role, "pro", PROPOSAL_SCHEMA, prompt, **context,
        )
        return slot, proposal
    except Exception as exc:  # noqa: BLE001 - always resolve the first-response gate
        batch.record_issue(role, f"Research failed: {exc}")
        return slot, None


def _resolve_parent_commit(batch: ResearchBatch, primary_exp_id: str | None) -> str | None:
    """Return the primary parent's commit if it exists in the workspace repository."""
    if not primary_exp_id:
        return None
    try:
        record = batch.cli("db_cli", "get", "--exp-id", primary_exp_id)["experiment"]
    except (OSError, RuntimeError, ValueError, KeyError):
        return None
    commit_hash = record.get("commit_hash")
    if not isinstance(commit_hash, str) or not commit_hash.strip():
        return None
    commit_hash = commit_hash.strip()
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(batch.paths["workspace_dir"]),
            "rev-parse",
            "--verify",
            f"{commit_hash}^{{commit}}",
        ],
        check=False,
        text=True,
        capture_output=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def prepare_registration(literature: dict[str, Record]) -> Record:
    """Build the shared registration and deduplication indexes for this round."""
    lit_by_source_ref = {}
    lit_by_title = {}
    for lit_id, record in literature.items():
        _index_literature_record(lit_id, record, lit_by_source_ref, lit_by_title)
    return {
        "literature": literature,
        "lit_by_source_ref": lit_by_source_ref,
        "lit_by_title": lit_by_title,
        "accepted_tokens": [],
        "registered": [],
    }


def register_proposal(batch: ResearchBatch, slot: Record, proposal: Record | None, state: Record) -> str | None:
    """Register a proposal and prepare its worktree. Return its ID even if setup fails, or None if skipped."""
    if proposal is None:
        return None
    literature = state["literature"]
    lit_by_source_ref = state["lit_by_source_ref"]
    lit_by_title = state["lit_by_title"]
    accepted_tokens = state["accepted_tokens"]
    registered = state["registered"]
    slot_index = slot["slot_index"]
    batch.live.branch(slot_index, "registering")
    exp_id = None
    try:
        title = proposal["title"].strip()
        hypothesis = proposal["hypothesis"].strip()
        markdown = proposal["hypothesis_markdown"].strip()
        if len((markdown + "\n").encode()) > batch.config["max_hypothesis_bytes"]:
            raise ValueError("HYPOTHESIS_SIZE_EXCEEDED before registration")
        if not all((title, hypothesis, markdown)):
            raise ValueError(
                "Title, hypothesis, and hypothesis_markdown are required"
            )
        primary, secondary = slot["primary_exp_id"], slot["secondary_exp_id"]
        relation = slot["relation"]
        if (
            proposal.get("parent_exp_id"),
            proposal.get("secondary_parent_exp_id"),
            proposal["relation"],
        ) != (primary, secondary, relation):
            raise ValueError(
                "Proposal parents or relation differ from the assigned slot"
            )
        lit_ids = set(proposal["lit_ids"])
        if slot["target_lit_id"]:
            lit_ids.add(slot["target_lit_id"])
        if unknown := lit_ids.difference(literature):
            missing = sorted(unknown)
            placeholders = ", ".join("?" for _ in missing)
            for row in batch.rows(
                f"SELECT * FROM literature WHERE lit_id IN ({placeholders}) "
                "ORDER BY created_at DESC, lit_id DESC",
                missing,
            ):
                lit_id = row["lit_id"]
                literature[lit_id] = row
                _index_literature_record(
                    lit_id, row, lit_by_source_ref, lit_by_title
                )
            if unknown := lit_ids.difference(literature):
                raise ValueError(
                    f"Unknown literature IDs: {', '.join(sorted(unknown))}"
                )
        description = " ".join([title, *proposal["mechanism_tags"]])
        tokens = set(re.findall(r"\w+", description.casefold()))
        if any(
            len(tokens & prior) / max(1, len(tokens | prior)) > 0.7
            for prior in accepted_tokens
        ):
            raise ValueError(
                "Proposal overlaps an earlier proposal in this batch"
            )
        parsed_new_lit = _parse_new_literature(proposal.get("new_literature"))
        try:
            parsed_lit_links = _parse_literature_links(
                proposal.get("literature_links")
            )
        except ValueError as exc:
            batch.log(f"Ignoring invalid literature_links on slot {slot_index}: {exc}")
            parsed_lit_links = []
        lit_ids.update(
            _record_new_literature(
                batch, parsed_new_lit, literature, lit_by_source_ref, lit_by_title
            )
        )
        if parsed_lit_links:
            _record_literature_links(
                batch, parsed_lit_links, literature, lit_by_source_ref, lit_by_title
            )
        options = [
            "propose",
            f"--title={title}",
            f"--hypothesis={hypothesis}",
            "--unique-title",
            "--relation",
            relation,
            f"--rationale={proposal['rationale']}",
        ]
        if primary:
            options += ["--parent", primary]
        if secondary:
            options += ["--secondary-parent", secondary]
        options += [f"--lit-ids={lit_id}" for lit_id in sorted(lit_ids)]
        exp_id = batch.cli("db_cli", *options)["exp_id"]
        if not batch.live.claim(exp_id):
            raise RuntimeError("New experiment is already owned")
        batch.live.branch(slot_index, "preparing_worktree", exp_id=exp_id)
        registered.append(exp_id)
        accepted_tokens.append(tokens)
        path = batch.artifact(exp_id, "HYPOTHESIS.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        save_goal(path.parent, batch.round_goal)
        path.write_text(markdown + "\n", encoding="utf-8")
        create_args = [
            "worktree_cli",
            "create",
            "--exp-id",
            exp_id,
            "--hypothesis-file",
            str(path),
        ]
        parent_commit = _resolve_parent_commit(batch, primary)
        if parent_commit:
            create_args += ["--base-ref", parent_commit]
        batch.cli(*create_args)
        batch.live.experiment(exp_id, "worker_pending")
        return exp_id
    except Exception as exc:  # noqa: BLE001 - handle partial registration after a worktree failure
        if exp_id is None:
            batch.live.branch(slot_index, "proposal_skipped")
            batch.log(f"Skipped slot {slot['slot_index']}: {exc}")
            return None
        batch.live.experiment(exp_id, "implementation_failed")
        batch.fail(exp_id, "IMPL_FAILED", f"Worktree setup failed: {exc}")
        return exp_id


def prepare_direct_retry(batch: ResearchBatch, slot: Record, state: Record) -> str | None:
    """Reopen failed work under the same ID, returning None if the slot cannot be claimed or reopened."""
    slot_index = slot["slot_index"]
    exp_id = slot["primary_exp_id"]
    if not batch.live.claim(exp_id):
        batch.live.branch(slot_index, "proposal_skipped")
        return None
    batch.live.branch(slot_index, "preparing_worktree", exp_id=exp_id)
    try:
        reopened = batch.cli("db_cli", "reopen-for-retry", "--exp-id", exp_id)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        batch.live.branch(slot_index, "proposal_skipped")
        batch.log(f"Skipped direct retry slot {slot_index} ({exp_id}): {exc}")
        return None
    if not reopened.get("reopened"):
        batch.live.branch(slot_index, "proposal_skipped")
        batch.log(
            f"Skipped direct retry slot {slot_index} ({exp_id}): experiment is no longer IMPL_FAILED"
        )
        return None

    try:
        prior_error = ""
        error_log = batch.artifact(exp_id, "error.log")
        if error_log.is_file():
            prior_error = error_log.read_text(encoding="utf-8", errors="replace").strip()
            if len(prior_error) > 4000:
                prior_error = prior_error[-4000:]
            error_log.replace(batch.artifact(exp_id, "error.prev.log"))
        batch.direct_retries[exp_id] = prior_error

        writeup_path = batch.artifact(exp_id, "writeup.md")
        if writeup_path.is_file():
            writeup_path.replace(batch.artifact(exp_id, "writeup.prev.md"))
        batch.artifact(exp_id, "verification.json").unlink(missing_ok=True)

        batch.cli("worktree_cli", "cleanup", "--exp-id", exp_id)
        create_args = ["worktree_cli", "create", "--exp-id", exp_id]
        hyp_path = batch.artifact(exp_id, "HYPOTHESIS.md")
        if hyp_path.is_file():
            create_args += ["--hypothesis-file", str(hyp_path)]
        parent_commit = _resolve_parent_commit(batch, reopened.get("parent_exp_id"))
        if parent_commit:
            create_args += ["--base-ref", parent_commit]
        batch.cli(*create_args)
        state["registered"].append(exp_id)
        batch.live.experiment(exp_id, "worker_pending")
        return exp_id
    except Exception as exc:  # noqa: BLE001 - persist failed worktree recovery
        state["registered"].append(exp_id)
        batch.live.experiment(exp_id, "implementation_failed")
        batch.fail(exp_id, "IMPL_FAILED", f"Worktree setup failed: {exc}")
        return exp_id
