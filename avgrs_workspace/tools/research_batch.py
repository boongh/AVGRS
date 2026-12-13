"""Shared state machine for AVGRS research batches."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing, suppress
from pathlib import Path

LIT_CATEGORIES = ("KNOWN_BASELINE", "KNOWN_DEAD_END", "RELATED_PRIOR_ART")
LIT_RELATIONS = ("EXTENDS", "CITES", "CONTRADICTS", "COMPLEMENTS")
LITERATURE_LINK_SCHEMA = {
    "type": "object",
    "properties": {
        "src": {"type": "string"},
        "dst": {"type": "string"},
        "relation": {
            "type": "string",
            "enum": list(LIT_RELATIONS),
        },
        "rationale": {"type": ["string", "null"]},
    },
    "required": ["src", "dst", "relation", "rationale"],
}
RESEARCH_LITERATURE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "category": {
            "type": "string",
            "enum": list(LIT_CATEGORIES),
        },
        "summary": {"type": "string"},
        "source_ref": {"type": ["string", "null"]},
    },
    "required": ["title", "category", "summary", "source_ref"],
}
PROPOSAL_PROPERTIES = {
    "title": {"type": "string"},
    "hypothesis": {"type": "string"},
    "hypothesis_markdown": {"type": "string"},
    "parent_exp_id": {"type": ["string", "null"]},
    "secondary_parent_exp_id": {"type": ["string", "null"]},
    "relation": {
        "type": "string",
        "enum": ["EXTENDS", "PIVOTS_FROM", "CONTRADICTS", "COMBINES"],
    },
    "rationale": {"type": "string"},
    "lit_ids": {"type": "array", "items": {"type": "string"}},
    "new_literature": {"type": "array", "items": RESEARCH_LITERATURE_SCHEMA},
    "literature_links": {"type": "array", "items": LITERATURE_LINK_SCHEMA},
    "mechanism_tags": {"type": "array", "items": {"type": "string"}},
}
PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": PROPOSAL_PROPERTIES,
    "required": [
        key
        for key in PROPOSAL_PROPERTIES
        if key not in {"parent_exp_id", "secondary_parent_exp_id"}
    ],
}
VERIFY_SCHEMA = {
    "type": "object",
    "properties": {"approved": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["approved", "reason"],
}
LITERATURE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "category": {
            "type": "string",
            "enum": list(LIT_CATEGORIES),
        },
        "summary": {"type": "string"},
    },
    "required": ["title", "category", "summary"],
}
SYNTH_SCHEMA = {
    "type": "object",
    "properties": {
        "writeup_markdown": {"type": "string"},
        "literature": {"type": "array", "items": LITERATURE_SCHEMA},
        "literature_links": {"type": "array", "items": LITERATURE_LINK_SCHEMA},
    },
    "required": ["writeup_markdown", "literature", "literature_links"],
}
BENCHMARK_TERMINAL = {"COMPLETED", "ABORTED", "FAILED", "SYNTHETIC"}
EVIDENCE_GUIDANCE = (
    "A past benchmark loader skipped src/__init__.py. Treat historical writeups, comparisons "
    "and dead-end claims as provisional until checked against current real COMPLETED telemetry. "
    "For experiments with loader_recovery.json, use only corrected results from loader version 2 "
    "or later. Archived runs and pending recovery jobs cannot support recommendations. "
)
IMPORT_GUIDANCE = (
    "The benchmark imports src as a package, including src/__init__.py. Follow inherited "
    "registrations and verify that src.candidate.CandidateLearner resolves to the intended "
    "implementation after package initialization. Prefer explicit exports in candidate.py "
    "and avoid adding monkey patches in __init__.py."
)
# Researcher lineage context keeps only the best and worst N scored neighbors so
# heavily-branched seeds don't inflate the uncached prompt.
INITIAL_CONTEXT_TOP_K = 3
SYNTHESIS_STATUSES = (BENCHMARK_TERMINAL - {"SYNTHETIC"}) | {"IMPL_FAILED"}
FINISHED_STATUSES = BENCHMARK_TERMINAL | {"IMPL_FAILED"}
SCHEDULING_MODES = ("staged", "pipelined")


def positive_number(options, name, default):
    value = float(options.get(name, default))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return value


def validate_rounds(options):
    rounds = options.get("rounds", 1)
    if type(rounds) is not int or rounds < 1:
        raise ValueError("--rounds must be a positive integer")
    if rounds > 1:
        for name in ("detach_benchmark", "synthesis_only", "watch_synthesis", "check_auth", "check_models"):
            if options.get(name):
                flag = name.replace("_", "-")
                raise ValueError(f"--rounds greater than 1 cannot be used with --{flag}")
    return rounds


def _normalize_source_ref(value):
    ref = value.strip().casefold() if isinstance(value, str) else ""
    arxiv = re.fullmatch(
        r"(?:arxiv:\s*|https?://(?:[a-z0-9-]+\.)?arxiv\.org/(?:abs|pdf|html|e-print)/)?"
        r"((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z-]+)?/\d{7})(?:v\d+)?)"
        r"(?:\.pdf)?/?(?:[?#]\S*)?",
        ref,
    )
    if arxiv:
        return f"arxiv:{arxiv.group(1)}"
    doi = re.fullmatch(r"(?:doi:\s*|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)", ref)
    return doi.group(1) if doi else ref


def _normalize_lit_title(value):
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def _index_literature_record(lit_id, record, lit_by_source_ref, lit_by_title):
    if ref_key := _normalize_source_ref(record.get("source_ref")):
        lit_by_source_ref.setdefault(ref_key, lit_id)
    if title_key := _normalize_lit_title(record.get("title")):
        lit_by_title.setdefault(title_key, lit_id)


def _parse_new_literature(raw_entries):
    if raw_entries is None:
        return []
    if not isinstance(raw_entries, list):
        raise ValueError("new_literature must be a list")
    parsed = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            raise ValueError("Each new_literature entry must be an object")
        raw_title = entry.get("title")
        raw_summary = entry.get("summary")
        raw_category = entry.get("category")
        raw_ref = entry.get("source_ref")
        if raw_ref is not None and not isinstance(raw_ref, str):
            raise ValueError("new_literature source_ref must be a string or null")
        item_title = raw_title.strip() if isinstance(raw_title, str) else ""
        item_summary = raw_summary.strip() if isinstance(raw_summary, str) else ""
        category = raw_category.strip() if isinstance(raw_category, str) else ""
        source_ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
        if not item_title or not item_summary:
            raise ValueError("new_literature entries require non-empty title and summary")
        if category not in LIT_CATEGORIES:
            raise ValueError(f"Invalid new_literature category {category!r}")
        parsed.append((item_title, category, item_summary, source_ref or None))
    return parsed


def _parse_literature_links(raw_links):
    if raw_links is None:
        return []
    if not isinstance(raw_links, list):
        raise ValueError("literature_links must be a list")
    parsed = []
    for entry in raw_links:
        if not isinstance(entry, dict):
            raise ValueError("Each literature_links entry must be an object")
        raw_src = entry.get("src")
        raw_dst = entry.get("dst")
        raw_rel = entry.get("relation")
        raw_rat = entry.get("rationale")
        if raw_rat is not None and not isinstance(raw_rat, str):
            raise ValueError("literature_links rationale must be a string or null")
        src = raw_src.strip() if isinstance(raw_src, str) else ""
        dst = raw_dst.strip() if isinstance(raw_dst, str) else ""
        relation = raw_rel.strip() if isinstance(raw_rel, str) else ""
        rationale = raw_rat.strip() if isinstance(raw_rat, str) else ""
        if not src or not dst:
            raise ValueError("literature_links entries require non-empty src and dst")
        if relation not in LIT_RELATIONS:
            raise ValueError(f"Invalid literature_links relation {relation!r}")
        parsed.append((src, dst, relation, rationale or None))
    return parsed


def _resolve_lit_ref(ref, literature, lit_by_source_ref, lit_by_title):
    if ref in literature:
        return ref
    ref_key = _normalize_source_ref(ref)
    if ref_key and ref_key in lit_by_source_ref:
        return lit_by_source_ref[ref_key]
    title_key = _normalize_lit_title(ref)
    if title_key and title_key in lit_by_title:
        return lit_by_title[title_key]
    return None


def evidence_failure(reason):
    return any(code in reason for code in ("_SIZE_EXCEEDED", "ARTIFACT_READ_FAILED"))


class RunStatus:
    """Publish observational state from one workflow to the dashboard."""

    def __init__(self, state_dir, harness, mode, log):
        run_id = uuid.uuid4().hex
        self.path = state_dir / "runs" / f"{run_id}.json"
        self.log = log
        self.write_failed = False
        self.locks = {}
        self.exp_slots = {}
        self.branches = {}
        self.data = {
            "version": 1,
            "run_id": run_id,
            "harness": harness,
            "mode": mode,
            "state": "active",
            "phase": "Preflight",
            "started_at": time.time(),
        }

    def claim(self, exp_id):
        """Hold an advisory lock through final publication, even if the pulse stalls."""
        if exp_id in self.locks:
            return True
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", exp_id):
            raise ValueError("Invalid experiment ID")
        directory = self.path.parent / "locks"
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / f"{exp_id}.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            handle.close()
            return False
        self.locks[exp_id] = handle
        return True

    def publish(self):
        self.data["heartbeat_at"] = time.time()
        tmp_path = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                delete=False,
                suffix=".tmp",
            ) as stream:
                tmp_path = Path(stream.name)
                json.dump(
                    {**self.data, "branches": list(self.branches.values())}, stream
                )
            tmp_path.replace(self.path)
            self.write_failed = False
        except OSError:
            if not self.write_failed:
                self.log("Could not publish dashboard state. Research will continue.")
            self.write_failed = True
        finally:
            if tmp_path is not None:
                with suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    async def pulse(self):
        while True:
            await asyncio.sleep(10)
            self.publish()

    def phase(self, phase):
        self.data["phase"] = phase
        self.publish()

    def select(self, slots):
        for slot in slots:
            slot_index = slot["slot_index"]
            entry = {
                "slot": slot_index,
                "strategy": slot["strategy"],
                "stage": "research_pending",
            }
            if slot.get("skip_research") and slot.get("primary_exp_id"):
                exp_id = slot["primary_exp_id"]
                entry["stage"] = "worker_pending"
                entry["exp_id"] = exp_id
                self.exp_slots[exp_id] = slot_index
            self.branches[slot_index] = entry
        self.publish()

    def branch(self, slot, stage, exp_id=None):
        entry = self.branches[slot]
        entry["stage"] = stage
        if exp_id is not None:
            self.exp_slots[exp_id] = slot
            entry["exp_id"] = exp_id
        self.publish()

    def experiment(self, exp_id, stage):
        self.branch(self.exp_slots[exp_id], stage)

    def track_synthesis(self, exp_ids):
        self.select(
            [
                {"slot_index": slot, "strategy": "SYNTHESIS"}
                for slot, _ in enumerate(exp_ids, 1)
            ]
        )
        for slot, exp_id in enumerate(exp_ids, 1):
            self.branch(slot, "synthesis_pending", exp_id=exp_id)

    def finish(self, state):
        self.data["state"] = state
        self.data["finished_at"] = time.time()
        try:
            self.publish()
        finally:
            for handle in self.locks.values():
                handle.close()
            self.locks.clear()


class ResearchBatch:
    def __init__(self, root, runtime):
        self.root = root
        self.options = runtime["args"]
        self.rounds = validate_rounds(self.options)
        self.mode = self.options.get("mode", "staged")
        if self.mode not in SCHEDULING_MODES:
            raise ValueError("mode must be 'staged' or 'pipelined'")
        self.phase_output = runtime["phase"]
        self.log = runtime["log"]
        self.agent = runtime["agent"]
        self.parallel = runtime["parallel"]
        self.check_runtime = runtime.get("check_runtime")
        self.release_sessions = runtime.get("release_sessions")
        self.harness = runtime.get("harness", "unknown")
        self.uses_snapshots = self.harness in {"api", "codex", "agy-acp"}
        self.child_env = runtime.get("child_env")
        if self.child_env is None:
            self.child_env = os.environ
        self.config = self.cli("_common")
        self.max_verification_iterations = self.config["max_agent_turns"]["verifier"]
        self.paths = {key: Path(value) for key, value in self.config["paths"].items()}
        self.db_path = self.paths["db_path"]
        self.live = RunStatus(
            self.paths["state_dir"],
            self.harness,
            self.mode,
            self.log,
        )
        self.deferred = {}
        self.issues = {}
        self.direct_retries = {}
        self.resumed = {}

    def phase(self, name):
        self.live.phase(name)
        self.phase_output(name)

    def cli(self, tool, *options, stdin=None):
        command = [sys.executable, str(self.root / "tools" / f"{tool}.py"), *options]
        result = subprocess.run(
            command,
            cwd=self.root,
            capture_output=True,
            encoding="utf-8",
            input=stdin,
            errors="replace",
            env={
                **self.child_env,
                "PYTHONIOENCODING": "utf-8",
                "AVGRS_WORKSPACE": str(self.root),
            },
        )
        if result.returncode:
            detail = (
                result.stderr.strip()
                or result.stdout.strip()
                or f"exit {result.returncode}"
            )
            raise RuntimeError(f"{tool} {options[0] if options else ''}: {detail}")
        return json.loads(result.stdout)

    def rows(self, sql, parameters=()):
        with closing(
            sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)
        ) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, parameters)]

    def statuses(self, exp_ids):
        if not exp_ids:
            return {}
        placeholders = ", ".join("?" for _ in exp_ids)
        rows = self.rows(
            f"SELECT exp_id, status FROM experiments WHERE exp_id IN ({placeholders})",
            exp_ids,
        )
        return {row["exp_id"]: row["status"] for row in rows}

    def artifact(self, exp_id, name):
        return self.paths["experiments_artifacts_dir"] / exp_id / name

    def record_issue(self, exp_id, reason):
        self.issues.setdefault(exp_id, []).append(reason)
        if evidence_failure(reason):
            detail = f"{exp_id} · {reason}"[:600]
            failures = self.live.data.setdefault("evidence_failures", [])
            failures.append(detail)
            self.live.publish()
        self.log(f"{exp_id}: {reason}")

    def fail(self, exp_id, status, reason):
        self.record_issue(exp_id, reason)
        path = self.artifact(exp_id, "error.log")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(reason + "\n")
        stored_path = (
            path.relative_to(self.root) if path.is_relative_to(self.root) else path
        )
        self.cli(
            "db_cli",
            "set-status",
            "--exp-id",
            exp_id,
            "--status",
            status,
            "--error-log-path",
            stored_path.as_posix(),
        )

    def preflight(self):
        if not (self.paths["workspace_dir"] / ".git").exists():
            raise RuntimeError(
                f"Initialize the inner repository first: cd {self.root} and run "
                "bash tools/init_workspace.sh"
            )
        self.cli("db_cli", "init")
        ttl = self.config["heartbeat_ttl_sec"]
        try:
            fresh = time.time() - self.paths["heartbeat_path"].stat().st_mtime <= ttl
        except FileNotFoundError:
            fresh = False
        if not fresh:
            message = f"Host GPU daemon heartbeat is missing or older than {ttl}s"
            if self.options.get("require_daemon", False):
                raise RuntimeError(message)
            self.log(f"Warning: {message}. Submission checks heartbeat again.")

    async def call_agent(self, type_name, role, model, schema, prompt, **context):
        if not self.uses_snapshots and type_name != "avgrs-worker":
            prompt += "\nUse read_file for the assigned artifacts. Return the requested result via finish."
        try:
            return await self.agent(
                prompt,
                type_name=type_name,
                role=role,
                model=model,
                schema=schema,
                context=context,
            ), None
        except Exception as exc:
            self.log(f"{role} failed: {exc}")
            if evidence_failure(str(exc)) and type_name in {"avgrs-researcher", "avgrs-synthesizer"}:
                self.record_issue(context.get("exp_id", role), f"{role} handoff failed: {exc}")
            return None, str(exc)

    async def research(self, slot, dead_ends, literature, *, on_first_response=None):
        role = f"Researcher {slot['slot_index']} ({slot['strategy']})"
        try:
            seeds = [slot["primary_exp_id"], slot["secondary_exp_id"]]
            contexts = [
                self.cli(
                    "db_cli", "context", "--exp-id", exp_id, "--hops", "2",
                    "--top-k", str(INITIAL_CONTEXT_TOP_K),
                )
                for exp_id in seeds
                if exp_id
            ]
            for seed in filter(None, seeds):
                diff_path = self.artifact(seed, "candidate.diff")
                if diff_path.exists():
                    self.check_diff(diff_path)
            target_lit = literature.get(slot["target_lit_id"])
            target_lit_context = None
            if slot["target_lit_id"]:
                try:
                    target_lit_context = self.cli(
                        "db_cli",
                        "lit-context",
                        "--lit-id",
                        slot["target_lit_id"],
                        "--hops",
                        "1",
                    )
                except Exception:
                    target_lit_context = None
            baseline = self.paths["workspace_dir"] / "src"
            orthogonal_line = ""
            if slot["strategy"] == "NOVEL_ROOT":
                existing = [
                    row["title"]
                    for row in self.rows(
                        "SELECT title FROM experiments ORDER BY exp_id DESC LIMIT 20"
                    )
                ]
                orthogonal_line = f"Existing experiments to stay orthogonal to: {json.dumps(existing)}\n"
            goal_line = f"Research goal: {self.options.get('goal', 'Improve continual learning.')}\n"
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
            if not self.uses_snapshots:
                sources = (
                    f"Check {baseline / 'interface.py'} and {baseline / 'candidate.py'} and available parent diffs. "
                    "Use run_command for read-only research with python3 tools/db_cli.py search --query <keywords>, "
                    "python3 tools/db_cli.py lit-context --lit-id <id>, "
                    "python3 tools/external_search.py --query <keywords>, and "
                    "python3 tools/html_fetch.py --url <url> for non-PDF HTML only. "
                )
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
                f"Keep hypothesis_markdown within {self.config['max_hypothesis_bytes']} UTF-8 bytes including a final newline."
            )
            context = {"seed_ids": [seed for seed in seeds if seed]}
            if on_first_response is not None:
                context["on_first_response"] = on_first_response
            if self.uses_snapshots:
                context["shared_research_prompt"] = f"{instructions}\n\n{goal_line}{dead_ends_line}".rstrip()
                prompt = f"{assignment}{orthogonal_line}".rstrip("\n")
            else:
                prompt = f"{goal_line}{assignment}{dead_ends_line}{orthogonal_line}{instructions}"
            limit = self.config["max_hypothesis_bytes"]
            attempts = 1 if self.uses_snapshots else self.config["max_hypothesis_attempts"]
            for attempt in range(1, attempts + 1):
                proposal, _ = await self.call_agent(
                    "avgrs-researcher", role, "pro", PROPOSAL_SCHEMA, prompt, **context,
                )
                if proposal is None:
                    return slot, None
                if on_first_response is not None and not self.uses_snapshots:
                    on_first_response()
                size = len((proposal["hypothesis_markdown"].strip() + "\n").encode())
                if size <= limit:
                    return slot, proposal
                if attempt == attempts:
                    raise ValueError(f"HYPOTHESIS_SIZE_EXCEEDED actual_bytes={size} limit_bytes={limit} attempts={attempt}")
                prompt = (f"Please condense the {size}-byte hypothesis to {limit} UTF-8 bytes including its newline. "
                          "Preserve the assignment, mechanism and all other fields. Use no further lookups. "
                          + json.dumps(proposal))
        except Exception as exc:
            self.record_issue(role, f"Research failed: {exc}")
            return slot, None

    def _record_new_literature(
        self, entries, literature, lit_by_source_ref, lit_by_title
    ):
        added_ids = []
        for item_title, category, item_summary, source_ref in entries:
            ref_key = _normalize_source_ref(source_ref)
            title_key = _normalize_lit_title(item_title)
            matched_id = (
                lit_by_source_ref.get(ref_key) if ref_key else None
            ) or lit_by_title.get(title_key)
            if matched_id is not None:
                added_ids.append(matched_id)
                continue
            lit = self.cli(
                "db_cli",
                "add-lit",
                f"--title={item_title}",
                "--category",
                category,
                f"--summary={item_summary}",
                *([f"--source-ref={source_ref}"] if source_ref else []),
            )
            new_lit_id = lit["lit_id"]
            literature[new_lit_id] = lit
            if ref_key:
                lit_by_source_ref.setdefault(ref_key, new_lit_id)
            lit_by_title.setdefault(title_key, new_lit_id)
            added_ids.append(new_lit_id)
        return added_ids

    def _record_literature_links(
        self, links, literature, lit_by_source_ref, lit_by_title
    ):
        recorded = []
        for src_ref, dst_ref, relation, rationale in links:
            src_id = _resolve_lit_ref(src_ref, literature, lit_by_source_ref, lit_by_title)
            dst_id = _resolve_lit_ref(dst_ref, literature, lit_by_source_ref, lit_by_title)
            if not src_id or not dst_id:
                self.log(
                    f"Skipping unresolved literature link {src_ref!r} -[{relation}]-> {dst_ref!r}"
                )
                continue
            if src_id == dst_id:
                self.log(f"Skipping self-referential literature link on {src_id}")
                continue
            try:
                edge = self.cli(
                    "db_cli",
                    "add-lit-edge",
                    "--src",
                    src_id,
                    "--dst",
                    dst_id,
                    "--relation",
                    relation,
                    *([f"--rationale={rationale}"] if rationale else []),
                )
                recorded.append(edge)
            except Exception as exc:
                self.log(f"Could not save literature link {src_id}->{dst_id}: {exc}")
        return recorded

    def _resolve_parent_commit(self, primary_exp_id):
        if not primary_exp_id:
            return None
        try:
            record = self.cli("db_cli", "get", "--exp-id", primary_exp_id)["experiment"]
        except Exception:
            return None
        commit_hash = record.get("commit_hash")
        if not isinstance(commit_hash, str) or not commit_hash.strip():
            return None
        commit_hash = commit_hash.strip()
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(self.paths["workspace_dir"]),
                "rev-parse",
                "--verify",
                f"{commit_hash}^{{commit}}",
            ],
            check=False,
            text=True,
            capture_output=True,
        )
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None

    def prepare_registration(self, literature):
        """Initialize batch-scoped deduplication and literature lookup state."""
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

    def register_proposal(self, slot, proposal, state):
        """Atomically validate, register, and create a worktree for one proposal."""
        if proposal is None:
            return None
        literature = state["literature"]
        lit_by_source_ref = state["lit_by_source_ref"]
        lit_by_title = state["lit_by_title"]
        accepted_tokens = state["accepted_tokens"]
        registered = state["registered"]
        slot_index = slot["slot_index"]
        self.live.branch(slot_index, "registering")
        exp_id = None
        try:
            title = proposal["title"].strip()
            hypothesis = proposal["hypothesis"].strip()
            markdown = proposal["hypothesis_markdown"].strip()
            if len((markdown + "\n").encode()) > self.config["max_hypothesis_bytes"]:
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
                for row in self.rows(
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
                self.log(f"Ignoring invalid literature_links on slot {slot_index}: {exc}")
                parsed_lit_links = []
            lit_ids.update(
                self._record_new_literature(
                    parsed_new_lit, literature, lit_by_source_ref, lit_by_title
                )
            )
            if parsed_lit_links:
                self._record_literature_links(
                    parsed_lit_links, literature, lit_by_source_ref, lit_by_title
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
            exp_id = self.cli("db_cli", *options)["exp_id"]
            if not self.live.claim(exp_id):
                raise RuntimeError("New experiment is already owned")
            self.live.branch(slot_index, "preparing_worktree", exp_id=exp_id)
            registered.append(exp_id)
            accepted_tokens.append(tokens)
            path = self.artifact(exp_id, "HYPOTHESIS.md")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(markdown + "\n", encoding="utf-8")
            create_args = [
                "worktree_cli",
                "create",
                "--exp-id",
                exp_id,
                "--hypothesis-file",
                str(path),
            ]
            parent_commit = self._resolve_parent_commit(primary)
            if parent_commit:
                create_args += ["--base-ref", parent_commit]
            self.cli(*create_args)
            self.live.experiment(exp_id, "worker_pending")
            return exp_id
        except Exception as exc:
            if exp_id is None:
                self.live.branch(slot_index, "proposal_skipped")
                self.log(f"Skipped slot {slot['slot_index']}: {exc}")
                return None
            self.live.experiment(exp_id, "implementation_failed")
            self.fail(exp_id, "IMPL_FAILED", f"Worktree setup failed: {exc}")
            return exp_id

    def register(self, results, literature):
        state = self.prepare_registration(literature)
        for slot, proposal in results:
            self.register_proposal(slot, proposal, state)
        return state["registered"]

    def _is_direct_retry_slot(self, slot):
        return bool(slot.get("skip_research") and slot.get("primary_exp_id"))

    def prepare_direct_retry(self, slot, state=None):
        """Reopen an IMPL_FAILED experiment in place and rebuild its isolated worktree."""
        slot_index = slot["slot_index"]
        exp_id = slot["primary_exp_id"]
        if not self.live.claim(exp_id):
            self.live.branch(slot_index, "proposal_skipped")
            return None
        self.live.branch(slot_index, "preparing_worktree", exp_id=exp_id)
        try:
            reopened = self.cli("db_cli", "reopen-for-retry", "--exp-id", exp_id)
        except Exception as exc:
            self.live.branch(slot_index, "proposal_skipped")
            self.log(f"Skipped direct retry slot {slot_index} ({exp_id}): {exc}")
            return None
        if not reopened.get("reopened"):
            self.live.branch(slot_index, "proposal_skipped")
            self.log(
                f"Skipped direct retry slot {slot_index} ({exp_id}): experiment is no longer IMPL_FAILED"
            )
            return None

        try:
            prior_error = ""
            error_log = self.artifact(exp_id, "error.log")
            if error_log.is_file():
                prior_error = error_log.read_text(encoding="utf-8", errors="replace").strip()
                if len(prior_error) > 4000:
                    prior_error = prior_error[-4000:]
                error_log.replace(self.artifact(exp_id, "error.prev.log"))
            self.direct_retries[exp_id] = prior_error

            writeup_path = self.artifact(exp_id, "writeup.md")
            if writeup_path.is_file():
                writeup_path.replace(self.artifact(exp_id, "writeup.prev.md"))
            self.artifact(exp_id, "verification.json").unlink(missing_ok=True)

            self.cli("worktree_cli", "cleanup", "--exp-id", exp_id)
            create_args = ["worktree_cli", "create", "--exp-id", exp_id]
            hyp_path = self.artifact(exp_id, "HYPOTHESIS.md")
            if hyp_path.is_file():
                create_args += ["--hypothesis-file", str(hyp_path)]
            parent_commit = self._resolve_parent_commit(reopened.get("parent_exp_id"))
            if parent_commit:
                create_args += ["--base-ref", parent_commit]
            self.cli(*create_args)
            if state is not None:
                state["registered"].append(exp_id)
            self.live.experiment(exp_id, "worker_pending")
            return exp_id
        except Exception as exc:
            if state is not None:
                state["registered"].append(exp_id)
            self.live.experiment(exp_id, "implementation_failed")
            self.fail(exp_id, "IMPL_FAILED", f"Worktree setup failed: {exc}")
            return exp_id

    async def release_experiment_sessions(self, exp_id):
        if self.release_sessions is not None:
            await self.release_sessions(exp_id)

    async def implement(self, exp_id, *, revision=None, keep_session=False):
        self.live.experiment(exp_id, "implementing")
        worktree = self.paths["worktrees_dir"] / exp_id
        assignment = f"[AVGRS_EXP_ID: {exp_id}]"
        if self.harness == "agy-acp":
            prompt = "Implement the supplied hypothesis using the assigned source snapshots."
        elif self.harness in {"api", "codex"}:
            prompt = (
                f"Assigned worktree: {worktree}\n"
                f"Hypothesis path: {worktree / 'HYPOTHESIS.md'}\n"
                f"{assignment}"
            )
        else:
            # Antigravity's native hooks bind the worker using the first line.
            prompt = (
                f"{assignment}\n"
                f"Within {worktree}, read src/interface.py, tests/smoke_test.py, "
                "src/candidate.py, and HYPOTHESIS.md in that order, then implement the hypothesis. "
                "Use read_file only in this worktree and edit_file only under src/ excluding src/interface.py. "
                "The only run_command allowed by tools/pre_tool_guard.py is "
                "python3 tools/html_fetch.py --url <url> for non-PDF HTML documentation. "
                f"Keep each editable file within {self.config['max_source_file_bytes']} bytes and the combined "
                f"editable src tree within {self.config['max_repo_bytes']} bytes. "
                f"Validation allows {self.config['max_worker_attempts']} failed attempts. "
                "Call finish with a short account of the changes to trigger the Stop checks."
            )
        prompt += f"\n\n{IMPORT_GUIDANCE}"
        if exp_id in self.resumed:
            prompt += (
                "\nThis experiment was interrupted. Continue from the existing files, "
                "preserve partial work, and address any validation feedback."
            )
        revision_prompt = ""
        retry_prompt = ""
        context = {"exp_id": exp_id, "keep_session": keep_session}
        if revision is not None:
            context["revision_file"] = revision["review_file"]
            context["revision_feedback"] = revision["reason"]
            revision_prompt = (
                "\n\nThe semantic verifier rejected the previous implementation. "
                "Revise the existing code in this worktree to address its feedback while "
                f"preserving the hypothesis.\n\nVerifier feedback:\n{revision['reason']}"
            )
        elif exp_id in self.direct_retries:
            prior_error = self.direct_retries[exp_id]
            retry_prompt = (
                "\n\nThis experiment previously failed implementation (IMPL_FAILED). "
                "Re-implement the existing hypothesis cleanly in this fresh worktree, "
                "keeping src/interface.py and tests/smoke_test.py untouched."
            )
            if prior_error:
                retry_prompt += f"\n\nPrevious error log:\n{prior_error}"
        _, error = await self.call_agent(
            "avgrs-worker",
            f"Worker {exp_id}",
            "flash",
            {"type": "string"},
            f"{prompt}{revision_prompt}{retry_prompt}",
            **context,
        )
        status = self.statuses([exp_id]).get(exp_id)
        if status == "IN_PROGRESS":
            self.fail(
                exp_id,
                "IMPL_FAILED",
                error or "Worker ended without passing the Stop gate",
            )
        elif status == "IMPL_READY" and exp_id in self.direct_retries:
            self.cli("db_cli", "clear-impl-failure-tag", "--exp-id", exp_id)
        self.live.experiment(
            exp_id,
            "verifier_pending" if status == "IMPL_READY" else "implementation_failed",
        )

    def check_diff(self, path):
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ValueError(f"ARTIFACT_READ_FAILED {path}: {exc}") from exc
        limit = self.config["max_diff_bytes"]
        if size > limit:
            raise ValueError(f"DIFF_SIZE_EXCEEDED artifact={path.parent.name}/{path.name} "
                             f"actual_bytes={size} limit_bytes={limit}")

    async def verify_and_queue(self, exp_id, iteration, *, keep_session=False):
        """Return whether a benchmark was queued and any feedback for a worker retry."""
        resume = self.resumed.get(exp_id, {})
        if iteration == 1 and resume.get("approved_commit"):
            return self.submit_verified(exp_id, resume["approved_commit"])
        iteration += resume.get("iteration", 1) - 1
        self.live.experiment(exp_id, "verifying")
        try:
            diff = self.cli(
                "worktree_cli", "export-diff", "--exp-id", exp_id, "--commit"
            )
            for artifact in (Path(diff["diff_path"]), Path(diff["review_diff_path"])):
                self.check_diff(artifact)
            if not diff["review_has_changes"]:
                raise ValueError("Candidate diff is empty against the review base")
            review_path = Path(diff["review_diff_path"])
            commit_hash = diff["commit_hash"]
            base_commit = diff["review_base_commit"]
            if iteration == 1:
                verify_prompt = (
                    "Return approval and concrete reasoning. The script submits "
                    "approved candidates to the host daemon. "
                    f"Review {review_path} for commit {commit_hash} against {self.artifact(exp_id, 'HYPOTHESIS.md')}."
                )
            else:
                verify_prompt = (
                    "Return approval and concrete reasoning. The script submits "
                    "approved candidates to the host daemon. "
                    f"Review the revised diff {review_path} for commit {commit_hash} against "
                    f"the hypothesis and prior feedback (iteration {iteration}/{self.max_verification_iterations})."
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
            review, error = await self.call_agent(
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
                keep_session=keep_session,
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
            record = self.artifact(exp_id, "verification.json")
            with tempfile.TemporaryDirectory(dir=record.parent) as staging:
                temp_record = Path(staging) / "verification.json"
                temp_record.write_text(json.dumps(decision, indent=2), encoding="utf-8")
                temp_record.replace(record)
            if error:
                raise ValueError(error)
            if not approved:
                feedback = reason.strip() or "Verifier did not provide a reason for rejection"
                rejection = f"Semantic verifier rejected iteration {iteration}/{self.max_verification_iterations}: {feedback}"
                if iteration >= self.max_verification_iterations:
                    raise ValueError(rejection)
                reopened = self.cli(
                    "db_cli", "reopen-for-revision", "--exp-id", exp_id, "--commit-hash", commit_hash,
                )["reopened"]
                if not reopened:
                    self.record_issue(exp_id, "Could not reopen for revision because the reviewed experiment changed")
                    return False, None
                self.log(f"{exp_id}: {rejection}. Returning to the worker.")
                self.live.experiment(exp_id, "worker_pending")
                return False, {"reason": feedback, "review_file": review_path.name}
        except Exception as exc:
            self.fail(exp_id, "FAILED", f"Verification failed: {exc}")
            self.live.experiment(exp_id, "verification_failed")
            return False, None

        return self.submit_verified(exp_id, commit_hash)

    def submit_verified(self, exp_id, commit_hash):
        self.live.experiment(exp_id, "submitting")
        try:
            self.cli(
                "submit_benchmark", "--exp-id", exp_id, "--approved-commit", commit_hash,
                "--batch-id", self.live.data["run_id"],
            )
        except Exception as exc:
            status = self.statuses([exp_id]).get(exp_id)
            if status not in (BENCHMARK_TERMINAL | {"QUEUED", "RUNNING"}):
                if evidence_failure(str(exc)):
                    self.fail(exp_id, "FAILED", f"Submission validation failed: {exc}")
                    self.live.experiment(exp_id, "verification_failed")
                    return False, None
                self.deferred[exp_id] = str(exc)
                self.live.experiment(exp_id, "submission_deferred")
                self.log(f"{exp_id}: submission deferred; worktree retained. {exc}")
                return False, None
        self.live.experiment(exp_id, "waiting_for_benchmark")
        return True, None

    async def await_daemon(self, queued, poll_sec, timeout_sec):
        if self.options.get("detach_benchmark"):
            for exp_id in queued:
                self.deferred[exp_id] = "Benchmark submitted for independent completion"
                self.live.experiment(exp_id, "benchmark_deferred")
            return
        deadline = time.monotonic() + timeout_sec
        waiting = list(queued)
        while waiting:
            statuses = self.statuses(waiting)
            waiting = [
                exp_id
                for exp_id in waiting
                if statuses.get(exp_id) not in BENCHMARK_TERMINAL
            ]
            if not waiting:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                for exp_id in waiting:
                    self.deferred[exp_id] = (
                        f"Daemon status {statuses.get(exp_id)} at poll timeout"
                    )
                    self.live.experiment(exp_id, "benchmark_deferred")
                self.log(
                    f"Poll timed out; retained live worktrees: {', '.join(waiting)}"
                )
                return
            await asyncio.sleep(min(poll_sec, remaining))

    def should_synthesize(self, exp_id, status):
        if any(evidence_failure(reason) for reason in self.issues.get(exp_id, [])):
            return False
        if status != "FAILED":
            return status in SYNTHESIS_STATUSES
        try:
            telemetry = json.loads(
                self.artifact(exp_id, "telemetry.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return True
        return (
            not isinstance(telemetry, dict)
            or telemetry.get("benchmark_mode") != "synthetic"
        )

    async def synthesize(self, item, *, run_id=None, origin_batch_id=None):
        exp_id, status = item
        self.live.experiment(exp_id, "synthesizing")
        directory = self.artifact(exp_id, "HYPOTHESIS.md").parent
        run_context = f" Benchmark run ID: {run_id}." if run_id else ""
        if (directory / "candidate.diff").exists():
            self.check_diff(directory / "candidate.diff")
        result, error = await self.call_agent(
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
        self.live.experiment(exp_id, "synthesis_pending_save")
        return exp_id, status, result, error

    def save_synthesis(self, exp_id, status, result, error):
        if error:
            self.record_issue(exp_id, f"Synthesis agent failed: {error}")
        result = result or {}
        writeup = result.get("writeup_markdown", "").strip()
        path = self.artifact(exp_id, "writeup.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            (
                writeup
                or f"# {exp_id}\n\nOutcome: {status}. See the available experiment artifacts."
            )
            + "\n",
            encoding="utf-8",
        )
        self.cli("db_cli", "finalize", "--exp-id", exp_id, "--status", status)
        literature = result.get("literature", [])
        if status == "IMPL_FAILED" and not any(
            item["category"] == "KNOWN_DEAD_END" for item in literature
        ):
            self.cli("db_cli", "clear-impl-failure-tag", "--exp-id", exp_id)
            error_path = self.artifact(exp_id, "error.log")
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
            lit = self.cli(
                "db_cli",
                "add-lit",
                f"--title={item['title']}",
                "--category",
                item["category"],
                f"--summary={item['summary']}",
            )
            added_by_title[_normalize_lit_title(item["title"])] = lit["lit_id"]
            self.cli(
                "db_cli", "link-lit", "--exp-id", exp_id, "--lit-id", lit["lit_id"]
            )
        raw_links = result.get("literature_links")
        if raw_links:
            try:
                parsed_links = _parse_literature_links(raw_links)
            except ValueError as exc:
                self.log(f"Ignoring invalid synthesis literature_links for {exp_id}: {exc}")
                parsed_links = []
            if parsed_links:
                all_lit = {
                    row["lit_id"]: row
                    for row in self.rows("SELECT lit_id, title, source_ref FROM literature")
                }
                lit_by_ref = {}
                lit_by_title = dict(added_by_title)
                for lid, record in all_lit.items():
                    if rk := _normalize_source_ref(record.get("source_ref")):
                        lit_by_ref.setdefault(rk, lid)
                    if tk := _normalize_lit_title(record.get("title")):
                        lit_by_title.setdefault(tk, lid)
                self._record_literature_links(parsed_links, all_lit, lit_by_ref, lit_by_title)

    def persist_synthesis(self, synthesis):
        try:
            self.save_synthesis(*synthesis)
        except Exception as exc:
            self.record_issue(synthesis[0], f"Could not persist synthesis: {exc}")
            return False
        return True

    def cleanup_experiment(self, exp_id, *, synthesis_saved):
        self.deferred.pop(exp_id, None)
        self.live.experiment(exp_id, "cleaning_up")
        try:
            self.cli("worktree_cli", "cleanup", "--exp-id", exp_id)
            if (self.paths["worktrees_dir"] / exp_id).exists():
                raise RuntimeError("Worktree still exists")
        except Exception as exc:
            self.live.experiment(exp_id, "cleanup_failed")
            self.record_issue(exp_id, f"Cleanup failed: {exc}")
            if self.rounds > 1:
                self.deferred[exp_id] = "Worktree cleanup failed"
        else:
            self.live.experiment(
                exp_id, "finished" if synthesis_saved else "synthesis_save_failed"
            )

    async def renew_synthesis(self, keys):
        while True:
            await asyncio.sleep(30)
            try:
                if not self.cli("synthesis_queue", "renew", *keys)["owned"]:
                    return
            except (OSError, RuntimeError, ValueError) as exc:
                self.log(f"Could not renew synthesis lease: {exc}")

    async def finish_experiment(self, exp_id, status, *, queued_only=False):
        if exp_id in self.deferred and self.options.get("detach_benchmark"):
            return
        try:
            scope = ["--batch-id", self.live.data["run_id"]] if self.rounds > 1 else []
            claimed = self.cli("synthesis_queue", "claim", exp_id, *scope)
            if not claimed["tracked"]:
                if queued_only:
                    return
                # Implementation or verification can fail before a benchmark is submitted.
                saved = True
                if self.should_synthesize(exp_id, status):
                    synthesis = await self.synthesize((exp_id, status))
                    _, _, result, error = synthesis
                    if self.rounds > 1 and (error or not (result or {}).get("writeup_markdown", "").strip()):
                        raise RuntimeError(error or "Synthesizer returned no writeup")
                    saved = self.persist_synthesis(synthesis)
                    if self.rounds > 1 and not saved:
                        self.deferred[exp_id] = "Could not persist synthesis"
                        self.live.experiment(exp_id, "synthesis_save_failed")
                        return
                self.cleanup_experiment(exp_id, synthesis_saved=saved)
                return
            if claimed.get("pending"):
                self.deferred.setdefault(exp_id, "Synthesis or cleanup is pending in the queue")
                return
            if job := claimed.get("job"):
                await self.run_synthesis_job(exp_id, job)
            else:
                self.live.experiment(exp_id, "finished")
            self.deferred.pop(exp_id, None)
        except Exception as exc:
            self.deferred[exp_id] = "Synthesis or cleanup can be retried"
            self.live.experiment(exp_id, "synthesis_save_failed")
            self.record_issue(exp_id, f"Could not finish experiment: {exc}")

    async def run_synthesis_job(self, exp_id, job):
        keys = (job["run_id"], job["token"])

        def update(action, *, payload=None):
            stdin = json.dumps(payload) if action in ("save", "release") else None
            if not self.cli("synthesis_queue", action, *keys, stdin=stdin)["owned"]:
                raise RuntimeError("Synthesis lease expired or was reclaimed")

        heartbeat = asyncio.create_task(self.renew_synthesis(keys))
        try:
            if not job["saved"]:
                result = None
                if self.should_synthesize(exp_id, job["status"]):
                    _, _, result, error = await self.synthesize(
                        (exp_id, job["status"]), run_id=job["run_id"], origin_batch_id=job.get("batch_id")
                    )
                    if error or result is None:
                        raise RuntimeError(error or "Synthesizer returned no result")
                update("save", payload=result)
            self.live.experiment(exp_id, "cleaning_up")
            update("finish")
            self.live.experiment(exp_id, "finished")
        except (Exception, asyncio.CancelledError) as exc:
            with suppress(OSError, RuntimeError, ValueError):
                update(
                    "release", payload=str(exc) if isinstance(exc, Exception) else None
                )
            raise
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

    async def run_synthesis(self):
        if self.check_runtime is not None:
            await self.check_runtime()
        self.phase("Synthesize & Cleanup")
        max_parallel = self.options.get("max_parallel", 3)
        if type(max_parallel) is not int or max_parallel < 1:
            raise ValueError("max_parallel must be a positive integer")
        capacity = asyncio.Semaphore(max_parallel)
        while True:
            exp_ids = self.cli("synthesis_queue", "ready")
            self.live.track_synthesis(exp_ids)
            statuses = self.statuses(exp_ids)

            async def finish(exp_id):
                if exp_id in statuses:
                    async with capacity:
                        await self.finish_experiment(
                            exp_id, statuses[exp_id], queued_only=True
                        )

            if exp_ids:
                await self.parallel(exp_ids, finish)
            if not self.options.get("watch_synthesis"):
                if self.options.get("report"):
                    self.log(self.cli("report"))
                return {
                    "experiments": statuses,
                    "deferred": self.deferred,
                    "issues": self.issues,
                }
            await asyncio.sleep(positive_number(self.options, "poll_sec", 5))
            self.live.branches.clear()
            self.live.exp_slots.clear()
            self.deferred.clear()
            self.issues.clear()

    async def run_experiment(self, exp_id, poll_sec, timeout_sec):
        try:
            status = self.statuses([exp_id]).get(exp_id)
            revision = self.resumed.get(exp_id, {}).get("revision")
            queued = False
            try:
                for iteration in range(1, self.max_verification_iterations + 1):
                    if status == "IN_PROGRESS":
                        await self.implement(exp_id, revision=revision, keep_session=True)
                        status = self.statuses([exp_id]).get(exp_id)
                    if status != "IMPL_READY":
                        break
                    queued, revision = await self.verify_and_queue(exp_id, iteration, keep_session=True)
                    if revision is None:
                        break
                    status = self.statuses([exp_id]).get(exp_id)
            finally:
                await self.release_experiment_sessions(exp_id)
            if queued:
                await self.await_daemon([exp_id], poll_sec, timeout_sec)
            status = self.statuses([exp_id]).get(exp_id)
            if status not in FINISHED_STATUSES:
                return

            await self.finish_experiment(exp_id, status)
        except Exception as exc:
            # An uncaught branch error would cancel sibling experiments in Antigravity.
            self.live.experiment(exp_id, "processing_failed")
            self.record_issue(exp_id, f"Experiment processing failed: {exc}")

    async def run(self):
        if self.rounds == 1:
            return await self.run_once()

        results = []
        completed = 0
        for number in range(1, self.rounds + 1):
            if number > 1:
                self.live = RunStatus(self.paths["state_dir"], self.harness, self.mode, self.log)
                self.deferred = {}
                self.issues = {}
                self.direct_retries = {}
            self.live.data.update(round=number, rounds=self.rounds)
            self.log(f"Round {number}/{self.rounds}")
            result = await self.run_once(check_runtime=number == 1)
            results.append({"round": number, "batch_id": self.live.data["run_id"], **result})
            if result["deferred"]:
                self.log(f"Round {number}/{self.rounds} incomplete: {', '.join(result['deferred'])}")
                break
            completed += 1
        return {"rounds_requested": self.rounds, "rounds_completed": completed, "rounds": results}

    async def run_once(self, *, check_runtime=True):
        self.live.publish()
        heartbeat = asyncio.create_task(self.live.pulse())
        outcome = "failed"
        try:
            if self.options.get("synthesis_only") or self.options.get(
                "watch_synthesis"
            ):
                result = await self.run_synthesis()
            else:
                result = await self.run_batch(check_runtime=check_runtime)
            outcome = "deferred" if self.deferred else "finished"
            return result
        except (asyncio.CancelledError, KeyboardInterrupt):
            outcome = "interrupted"
            raise
        finally:
            heartbeat.cancel()
            self.live.finish(outcome)
            with suppress(asyncio.CancelledError):
                await heartbeat

    async def await_round_synthesis(self, poll_sec, timeout_sec):
        deadline = time.monotonic() + timeout_sec
        waiting = False

        async def finish(job):
            await self.finish_experiment(job["exp_id"], job["status"], queued_only=True)

        while True:
            now = time.time()
            jobs = self.rows(
                """SELECT j.exp_id, e.status, j.completed_at, j.last_error,
                          e.commit_hash = j.commit_hash AND j.available_at <= ?
                          AND (j.lease_until IS NULL OR j.lease_until <= ?) AS claimable
                   FROM synthesis_batch_origins origin
                   JOIN synthesis_jobs j USING (run_id) JOIN experiments e USING (exp_id)
                   WHERE origin.batch_id = ?""",
                (now, now, self.live.data["run_id"]),
            )
            pending = []
            for job in jobs:
                exp_id = job["exp_id"]
                if job["completed_at"] is not None:
                    if self.deferred.pop(exp_id, None) is not None:
                        self.live.experiment(exp_id, "finished")
                elif job["status"] in BENCHMARK_TERMINAL:
                    pending.append(job)
                else:
                    self.deferred.setdefault(exp_id, f"Benchmark still pending ({job['status']})")
            if not pending:
                return
            if not waiting:
                self.phase("Await Round Synthesis")
                waiting = True

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                for job in pending:
                    error = job["last_error"]
                    reason = "Timed out waiting for synthesis or cleanup"
                    self.deferred[job["exp_id"]] = f"{reason}: {error}" if error else reason
                return

            ready = [job for job in pending if job["claimable"]]
            if ready:
                try:
                    await asyncio.wait_for(self.parallel(ready, finish), timeout=remaining)
                except TimeoutError:
                    continue
                if any(job["exp_id"] not in self.deferred for job in ready):
                    continue
            await asyncio.sleep(min(poll_sec, max(0, deadline - time.monotonic())))

    def sweep_orphans(self, size):
        """Resume workflow-owned pre-submission rows, never arbitrary manual work."""
        self.resumed = {}
        rows = self.rows(
            """SELECT exp_id FROM experiments
               WHERE status IN ('PROPOSED','IN_PROGRESS','IMPL_READY')
               ORDER BY updated_at, exp_id"""
        )
        if not rows:
            return
        active, abandoned = set(), set()
        for path in self.live.path.parent.glob("*.json"):
            try:
                run = json.loads(path.read_bytes())
                if not isinstance(run, dict) or not isinstance(run.get("branches"), list):
                    continue
                fresh = run.get("state") == "active" and time.time() - float(run["heartbeat_at"]) <= 120
                for branch in run["branches"]:
                    if not isinstance(branch, dict) or branch.get("strategy") == "SYNTHESIS":
                        continue
                    exp_id = branch.get("exp_id")
                    if not isinstance(exp_id, str):
                        continue
                    if fresh:
                        active.add(exp_id)
                    elif run.get("state") in {"active", "failed", "interrupted", "deferred"} or (
                        branch.get("stage") in {"processing_failed", "submission_deferred"}
                    ):
                        abandoned.add(exp_id)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        for row in rows:
            exp_id = row["exp_id"]
            if exp_id in active or exp_id not in abandoned:
                continue
            try:
                if not self.live.claim(exp_id):
                    continue
                info = self.cli("resume_experiment", "--exp-id", exp_id)
                if not info:
                    continue
                if info["iteration"] > self.max_verification_iterations:
                    self.fail(exp_id, "FAILED", "Verifier rejected the final allowed revision before interruption")
                    continue
            except (OSError, RuntimeError, ValueError) as exc:
                self.record_issue(exp_id, f"Could not resume interrupted experiment: {exc}")
                continue
            self.resumed[exp_id] = info
            self.log(f"Resuming {exp_id} at {info['status']} (review {info['iteration']})")
            if len(self.resumed) == size:
                break

    async def run_batch(self, *, check_runtime=True):
        poll_sec = positive_number(self.options, "poll_sec", 5)
        timeout_sec = positive_number(self.options, "poll_timeout_sec", 3600)
        size = self.options.get("batch_size", 3)
        if type(size) is not int or size < 1:
            raise ValueError("batch_size must be a positive integer")
        self.preflight()
        if check_runtime and self.check_runtime is not None:
            await self.check_runtime()

        self.phase("Select Seeds")
        self.sweep_orphans(size)
        remaining = size - len(self.resumed)
        options = ["--batch-size", str(remaining)]
        if "ucb_c" in self.options:
            options += ["--ucb-c", str(self.options["ucb_c"])]
        slots = self.cli("selector", *options) if remaining else []
        for exp_id in self.resumed:
            slots.append({"slot_index": len(slots) + 1, "strategy": "RESUME",
                          "primary_exp_id": exp_id, "skip_research": True})
        self.live.select(slots)
        for exp_id, info in self.resumed.items():
            if info["status"] == "IMPL_READY":
                self.live.experiment(exp_id, "verifier_pending")
        self.log(f"Selected {len(slots)} research slots")

        literature = {
            row["lit_id"]: row
            for row in self.rows(
                "SELECT * FROM literature ORDER BY created_at DESC, lit_id DESC",
            )
        }
        # Do not feed a pending recovery run's old synthesis back into the next round.
        provisional = {
            row["lit_id"] for row in self.rows(
                """SELECT l.lit_id, e.exp_id FROM experiment_literature l
                   JOIN experiments e USING (exp_id)
                   JOIN literature USING (lit_id)
                   WHERE e.status != 'COMPLETED' AND literature.category = 'KNOWN_DEAD_END'"""
            )
            if self.artifact(row["exp_id"], "loader_recovery.json").exists()
        }
        dead_ends = [
            row for row in literature.values()
            if row["category"] == "KNOWN_DEAD_END" and row["lit_id"] not in provisional
        ][:12]

        research_slots = [
            slot for slot in slots if not self._is_direct_retry_slot(slot)
        ]
        retry_slots = [slot for slot in slots if self._is_direct_retry_slot(slot)]
        first_research_index = (
            research_slots[0]["slot_index"] if research_slots else None
        )

        first_response = asyncio.get_running_loop().create_future()

        def mark_first_response():
            if not first_response.done():
                first_response.set_result(True)

        async def research(slot):
            index = slot["slot_index"]
            if (
                first_research_index is not None
                and index != first_research_index
                and not await asyncio.shield(first_response)
            ):
                self.live.branch(index, "research_failed")
                self.log(
                    f"Skipping researcher {index} because researcher {first_research_index} did not respond"
                )
                return slot, None

            self.live.branch(index, "researching")
            if index == first_research_index and len(research_slots) > 1:
                try:
                    result = await self.research(
                        slot, dead_ends, literature, on_first_response=mark_first_response,
                    )
                    # A local evidence error does not indicate a provider outage.
                    if result[1] is not None or any(
                        evidence_failure(reason) for key, reasons in self.issues.items()
                        if key.startswith(f"Researcher {index} ") for reason in reasons
                    ):
                        mark_first_response()
                finally:
                    if not first_response.done():
                        first_response.set_result(False)
            else:
                result = await self.research(slot, dead_ends, literature)
            self.live.branch(
                index, "proposal_ready" if result[1] is not None else "research_failed"
            )
            return result

        if self.mode == "pipelined":
            self.phase("Run Experiments (Pipelined)")
            reg_state = self.prepare_registration(literature)

            async def run_slot(slot):
                try:
                    if slot["strategy"] == "RESUME":
                        exp_id = slot["primary_exp_id"]
                        reg_state["registered"].append(exp_id)
                    elif self._is_direct_retry_slot(slot):
                        exp_id = self.prepare_direct_retry(slot, reg_state)
                    else:
                        _, proposal = await research(slot)
                        exp_id = self.register_proposal(slot, proposal, reg_state)
                    if exp_id is not None:
                        await self.run_experiment(exp_id, poll_sec, timeout_sec)
                except Exception as exc:
                    self.live.branch(slot["slot_index"], "processing_failed")
                    self.log(f"Slot {slot['slot_index']} processing failed: {exc}")

            if slots:
                await self.parallel(slots, run_slot)
            registered = reg_state["registered"]
            statuses = self.statuses(registered)
        else:
            self.phase("Research & Propose (Parallel)")
            results = await self.parallel(research_slots, research) if research_slots else []
            registered = self.register(results, literature)
            for slot in retry_slots:
                exp_id = (slot["primary_exp_id"] if slot["strategy"] == "RESUME"
                          else self.prepare_direct_retry(slot))
                if exp_id is not None:
                    registered.append(exp_id)
            statuses = await self.run_staged(registered, poll_sec, timeout_sec)

        if self.rounds > 1:
            await self.await_round_synthesis(poll_sec, timeout_sec)
            statuses = self.statuses(registered)
            for exp_id in registered:
                status = statuses.get(exp_id)
                if status not in FINISHED_STATUSES:
                    self.deferred.setdefault(exp_id, f"Experiment did not reach a terminal state ({status})")

        if self.options.get("report"):
            self.log(self.cli("report"))
        return {
            "experiments": statuses,
            "deferred": self.deferred,
            "issues": self.issues,
        }

    async def run_staged(self, registered, poll_sec, timeout_sec):
        self.phase("Implement (Workers)")
        prepared = self.statuses(registered)
        workers = [
            exp_id for exp_id in registered if prepared.get(exp_id) == "IN_PROGRESS"
        ]

        revisions = {exp_id: info.get("revision") for exp_id, info in self.resumed.items()}

        async def implement(exp_id):
            try:
                await self.implement(exp_id, revision=revisions.get(exp_id), keep_session=True)
            except Exception as exc:
                self.live.experiment(exp_id, "implementation_failed")
                self.record_issue(exp_id, f"Worker processing failed: {exc}")

        queued = []
        try:
            if workers:
                await self.parallel(workers, implement)

            self.phase("Verify & Queue")
            candidates = registered
            for iteration in range(1, self.max_verification_iterations + 1):
                statuses = self.statuses(candidates)
                revisions = {}
                for exp_id in candidates:
                    if statuses.get(exp_id) != "IMPL_READY":
                        await self.release_experiment_sessions(exp_id)
                        continue
                    submitted, revision = await self.verify_and_queue(exp_id, iteration, keep_session=True)
                    if submitted:
                        queued.append(exp_id)
                    if revision is not None:
                        revisions[exp_id] = revision
                    else:
                        await self.release_experiment_sessions(exp_id)
                if not revisions:
                    break
                candidates = list(revisions)
                await self.parallel(candidates, implement)
        finally:
            for exp_id in registered:
                await self.release_experiment_sessions(exp_id)

        self.phase("Await Host GPU Daemon")
        await self.await_daemon(queued, poll_sec, timeout_sec)

        self.phase("Synthesize & Cleanup")
        statuses = self.statuses(registered)
        finished = [
            (exp_id, statuses[exp_id])
            for exp_id in registered
            if statuses.get(exp_id) in FINISHED_STATUSES
        ]

        async def finish(item):
            await self.finish_experiment(*item)

        if finished:
            await self.parallel(finished, finish)
        return statuses
