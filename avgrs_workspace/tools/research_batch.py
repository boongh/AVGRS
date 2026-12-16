"""Schedule bounded rounds, recovery and queue consumers across all backends."""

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
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

from .lifecycles import pipeline, synthesis
from .lifecycles import research as proposals
from .lifecycles.contracts import Record, evidence_failure
from .lifecycles.transitions import BENCHMARK_TERMINAL, FINISHED_STATUSES
from .research_goals import configured_goal, experiment_goal, goal_prompt


def positive_number(options: Record, name: str, default: float) -> float:
    """Return a finite positive option in seconds, falling back to default when absent."""
    value = float(options.get(name, default))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return value


def validate_rounds(options: Record) -> int:
    """Validate the round count and reject incompatible handoff or check options."""
    rounds = options.get("rounds", 1)
    if type(rounds) is not int or rounds < 1:
        raise ValueError("--rounds must be a positive integer")
    if rounds > 1:
        for name in ("detach_benchmark", "synthesis_only", "watch_synthesis", "check_auth", "check_models"):
            if options.get(name):
                flag = name.replace("_", "-")
                raise ValueError(f"--rounds greater than 1 cannot be used with --{flag}")
    return rounds


class RunStatus:
    """Publish observational state from one workflow to the dashboard."""

    def __init__(self, state_dir: Path, harness: str, mode: str, log: Callable[[str], None]) -> None:
        """Initialize the run snapshot, heartbeat and experiment lock registry."""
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

    def claim(self, exp_id: str) -> bool:
        """Acquire or reuse the experiment lock. Return False if another run holds it."""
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

    def publish(self) -> None:
        """Refresh the heartbeat and atomically publish the current branch snapshot."""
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

    async def pulse(self) -> None:
        """Keep the workflow heartbeat fresh until the scheduler cancels this task."""
        while True:
            await asyncio.sleep(10)
            self.publish()

    def phase(self, phase: str) -> None:
        """Publish the current phase of the round."""
        self.data["phase"] = phase
        self.publish()

    def select(self, slots: list[Record]) -> None:
        """Initialize dashboard branches for the selected slots."""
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

    def branch(self, slot: int, stage: str, exp_id: str | None = None) -> None:
        """Publish a stage for the numbered slot and optionally bind its experiment ID."""
        entry = self.branches[slot]
        entry["stage"] = stage
        if exp_id is not None:
            self.exp_slots[exp_id] = slot
            entry["exp_id"] = exp_id
        self.publish()

    def experiment(self, exp_id: str, stage: str) -> None:
        """Update the dashboard stage for a previously bound experiment."""
        self.branch(self.exp_slots[exp_id], stage)

    def track_synthesis(self, exp_ids: Sequence[str]) -> None:
        """Create a dashboard branch for each ready synthesis job."""
        self.select(
            [
                {"slot_index": slot, "strategy": "SYNTHESIS"}
                for slot, _ in enumerate(exp_ids, 1)
            ]
        )
        for slot, exp_id in enumerate(exp_ids, 1):
            self.branch(slot, "synthesis_pending", exp_id=exp_id)

    def finish(self, state: str) -> None:
        """Publish the final run state and release every held experiment lock."""
        self.data["state"] = state
        self.data["finished_at"] = time.time()
        try:
            self.publish()
        finally:
            for handle in self.locks.values():
                handle.close()
            self.locks.clear()


class ResearchBatch:
    def __init__(self, root: Path, runtime: Record) -> None:
        """Bind the workspace root and runtime callbacks to a bounded research scheduler."""
        self.root = root
        self.options = runtime["args"]
        self.round_goal = self.options.get("goal") or "Improve continual learning."
        self.rounds = validate_rounds(self.options)
        self.mode = self.options.get("mode", "pipelined")
        if self.mode != "pipelined":
            raise ValueError("Only pipelined scheduling is supported")
        self.phase_output = runtime["phase"]
        self.log = runtime["log"]
        self.agent = runtime["agent"]
        self.parallel = runtime["parallel"]
        self.check_runtime = runtime.get("check_runtime")
        self.release_sessions = runtime.get("release_sessions")
        self.harness = runtime.get("harness", "unknown")
        self.child_env = runtime.get("child_env")
        if self.child_env is None:
            self.child_env = {key: value for key, value in os.environ.items() if key != "OPENROUTER_API_KEY"}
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

    def phase(self, name: str) -> None:
        """Send the phase to both the dashboard and the runtime logger."""
        self.live.phase(name)
        self.phase_output(name)

    def cli(self, tool: str, *options: str, stdin: str | None = None) -> Any:
        """Run a workspace helper with optional stdin and return its decoded JSON output."""
        command = [sys.executable, str(self.root / "tools" / f"{tool}.py"), *options]
        result = subprocess.run(
            command,
            check=False,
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

    def rows(self, sql: str, parameters: Sequence[Any] = ()) -> list[Record]:
        """Read rows as dictionaries using positional SQL parameters on a read-only connection."""
        with closing(
            sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)
        ) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, parameters)]

    def statuses(self, exp_ids: Sequence[str]) -> dict[str, str]:
        """Map known experiment IDs to their current SQLite statuses."""
        if not exp_ids:
            return {}
        placeholders = ", ".join("?" for _ in exp_ids)
        rows = self.rows(
            f"SELECT exp_id, status FROM experiments WHERE exp_id IN ({placeholders})",
            exp_ids,
        )
        return {row["exp_id"]: row["status"] for row in rows}

    def artifact(self, exp_id: str, name: str) -> Path:
        """Resolve a named experiment artifact without creating it."""
        return self.paths["experiments_artifacts_dir"] / exp_id / name

    def record_issue(self, exp_id: str, reason: str) -> None:
        """Log a diagnostic and publish evidence failures to the dashboard."""
        self.issues.setdefault(exp_id, []).append(reason)
        if evidence_failure(reason):
            detail = f"{exp_id} · {reason}"[:600]
            failures = self.live.data.setdefault("evidence_failures", [])
            failures.append(detail)
            self.live.publish()
        self.log(f"{exp_id}: {reason}")

    def fail(self, exp_id: str, status: str, reason: str) -> None:
        """Record the failure reason in the experiment log and persist the supplied status."""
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

    def preflight(self) -> None:
        """Check the inner repository, initialize SQLite and enforce the requested daemon policy."""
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

    async def call_agent(
        self,
        type_name: str,
        role: str,
        model: str,
        schema: Record,
        prompt: str,
        **context: Any,
    ) -> tuple[Any, str | None]:
        """Return the role response and optional error text, isolating failed calls from sibling slots."""
        try:
            if exp_id := context.get("exp_id"):
                goal = experiment_goal(self.paths["experiments_artifacts_dir"], exp_id)
                if goal is not None:
                    prompt += "\n\n" + goal_prompt(type_name, goal)
            return await self.agent(
                prompt,
                type_name=type_name,
                role=role,
                model=model,
                schema=schema,
                context=context,
            ), None
        except Exception as exc:  # noqa: BLE001 - isolate failures from third-party agent runtimes
            self.log(f"{role} failed: {exc}")
            if evidence_failure(str(exc)) and type_name in {"avgrs-researcher", "avgrs-synthesizer"}:
                self.record_issue(context.get("exp_id", role), f"{role} handoff failed: {exc}")
            return None, str(exc)

    def _is_direct_retry_slot(self, slot: Record) -> bool:
        """Check whether this slot already has a hypothesis and can bypass research."""
        return bool(slot.get("skip_research") and slot.get("primary_exp_id"))

    async def release_experiment_sessions(self, exp_id: str) -> None:
        """Release worker and verifier conversations retained across revisions."""
        if self.release_sessions is not None:
            await self.release_sessions(exp_id)

    def check_diff(self, path: Path) -> None:
        """Raise ValueError when a review diff is unreadable or exceeds the byte limit."""
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ValueError(f"ARTIFACT_READ_FAILED {path}: {exc}") from exc
        limit = self.config["max_diff_bytes"]
        if size > limit:
            raise ValueError(f"DIFF_SIZE_EXCEEDED artifact={path.parent.name}/{path.name} "
                             f"actual_bytes={size} limit_bytes={limit}")

    async def run_synthesis(self) -> Record:
        """Drain ready jobs and return a summary, or keep polling in watch mode."""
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

            async def finish(exp_id: str, statuses: dict[str, str] = statuses) -> None:
                """Consume a ready queue job within the current round or watcher."""
                if exp_id in statuses:
                    async with capacity:
                        await synthesis.finish_experiment(
                            self, exp_id, statuses[exp_id], queued_only=True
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

    async def run(self) -> Record:
        """Run the requested rounds and return their summary, stopping on deferred work."""
        if self.rounds == 1:
            return await self.run_once()

        results = []
        completed = 0
        for number in range(1, self.rounds + 1):
            if number > 1:
                # The CLI captured round one. Only new rounds can change the goal.
                if self.options.get("goal_from_file"):
                    self.round_goal = configured_goal(self.root)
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

    async def run_once(self, *, check_runtime: bool = True) -> Record:
        """Run one round or synthesis consumer with heartbeat and cancellation handling."""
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

    async def await_round_synthesis(self, poll_sec: float, timeout_sec: float) -> None:
        """Wait up to timeout_sec seconds for this round's jobs, recording any unfinished work."""
        deadline = time.monotonic() + timeout_sec
        waiting = False

        async def finish(job: Record) -> None:
            """Consume a ready queue job within the current round or watcher."""
            await synthesis.finish_experiment(self, job["exp_id"], job["status"], queued_only=True)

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

    def sweep_orphans(self, size: int) -> None:
        """Claim up to size abandoned workflow experiments while leaving manual and active work alone."""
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

    async def run_batch(self, *, check_runtime: bool = True) -> Record:
        """Schedule a bounded round and return experiment statuses, deferred work and issues."""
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
        remaining = 0 if self.options.get("resume_only") else size - len(self.resumed)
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
        first_research_index = (
            research_slots[0]["slot_index"] if research_slots else None
        )

        first_response = asyncio.get_running_loop().create_future()

        def mark_first_response() -> None:
            """Allow sibling researchers to start once the first provider response arrives."""
            if not first_response.done():
                first_response.set_result(True)

        async def research(slot: Record) -> tuple[Record, Record | None]:
            """Return the assigned slot and its proposal, or None in place of a failed proposal."""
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
                    result = await proposals.research(
                        self, slot, dead_ends, literature, on_first_response=mark_first_response,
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
                result = await proposals.research(self, slot, dead_ends, literature)
            self.live.branch(
                index, "proposal_ready" if result[1] is not None else "research_failed"
            )
            return result

        self.phase("Run Experiments (Pipelined)")
        reg_state = proposals.prepare_registration(literature)

        async def run_slot(slot: Record) -> str:
            """Run one slot with the shared round registration indexes."""
            return await pipeline.run_slot(self, slot, reg_state, research, poll_sec, timeout_sec)

        if slots:
            await self.parallel(slots, run_slot)
        registered = reg_state["registered"]
        statuses = self.statuses(registered)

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
