"""Exercise the shared scheduler with fake role responses and an isolated daemon."""

import asyncio
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from avgrs_workspace.tools.lifecycles import research
from avgrs_workspace.tools.research_batch import ResearchBatch

SOURCE = Path(__file__).resolve().parents[1] / "avgrs_workspace" / "tools"


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.tools = self.root / "tools"
        shutil.copytree(SOURCE, self.tools, ignore=shutil.ignore_patterns("__pycache__"))
        baseline = self.root / "workspace"
        (baseline / "src").mkdir(parents=True)
        (baseline / "tests").mkdir()
        (baseline / "src" / "candidate.py").write_text("value = 0\n", encoding="utf-8")
        (baseline / "src" / "interface.py").write_text("# fixed learner API\n", encoding="utf-8")
        (baseline / "tests" / "smoke_test.py").write_text("# fixed smoke test\n", encoding="utf-8")
        for command in (
            ["init", "-q"],
            ["add", "."],
            ["-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "Baseline"],
        ):
            subprocess.run(["git", "-C", str(baseline), *command], check=True, capture_output=True)
        self.db_path = self.root / "state" / "state.db"
        self.heartbeat = self.root / "state" / "queue" / ".daemon_heartbeat"
        self.heartbeat.parent.mkdir(parents=True)
        self.heartbeat.touch()
        self.logs = []
        self.phases = []
        self.agent_calls = []
        self.agent_call_models = []

    def db(self, *arguments):
        result = subprocess.run(
            [sys.executable, str(self.tools / "db_cli.py"), *arguments],
            cwd=self.root, text=True, capture_output=True, check=True,
        )
        return json.loads(result.stdout)

    def rows(self, sql):
        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute(sql).fetchall()

    def artifact_dir(self, exp_id):
        return self.root / "state" / "artifacts" / "experiments" / exp_id

    async def run_workflow(self, fake_agent, **options):
        async def parallel(items, operation):
            return await asyncio.gather(*(operation(item) for item in items))

        async def agent(prompt, *, type_name, role, model, schema, context):
            self.agent_calls.append(type_name)
            self.agent_call_models.append((type_name, model))
            if opening := context.get("shared_research_prompt"):
                prompt = opening + "\n" + prompt
            return await fake_agent(type_name, role, prompt)

        runtime = {
            "args": {"require_daemon": True, "poll_sec": 0.01, **options},
            "phase": self.phases.append,
            "log": self.logs.append,
            "parallel": parallel,
            "agent": agent,
        }
        return await ResearchBatch(self.root, runtime).run()

    def proposal(self, prompt, title, *, lit_ids=None, new_literature=None,
                 literature_links=None, mechanism_tags=None):
        slot = json.loads(re.search("^Assigned slot: (.+)$", prompt, re.MULTILINE)[1])
        return {
            "title": title,
            "hypothesis": "A falsifiable continual learning hypothesis.",
            "hypothesis_markdown": f"# {title}\n\nImplementation details.",
            "parent_exp_id": slot["primary_exp_id"],
            "secondary_parent_exp_id": slot["secondary_exp_id"],
            "relation": slot["relation"],
            "rationale": "Assigned research direction",
            "lit_ids": [] if lit_ids is None else lit_ids,
            "new_literature": [] if new_literature is None else new_literature,
            "literature_links": [] if literature_links is None else literature_links,
            "mechanism_tags": [] if mechanism_tags is None else mechanism_tags,
        }

    def finish_worker(self, prompt, status):
        exp_id = re.search(r"\[AVGRS_EXP_ID: (exp_\d+)\]", prompt)[1]
        self.assertIn("Assigned worktree:", prompt)
        candidate_path = self.root / "worktrees" / exp_id / "src" / "candidate.py"
        candidate_path.write_text("value = 42\n", encoding="utf-8")
        self.db("set-status", "--exp-id", exp_id, "--status", status)
        return exp_id

    async def test_oversized_diff_is_visible_and_never_becomes_a_dead_end(self):
        (self.tools / "config.yaml").write_text("max_diff_bytes: 10\n", encoding="utf-8")

        async def fake_agent(role, assignment, prompt):
            if role == "avgrs-researcher":
                return self.proposal(prompt, "Review a small edit")
            if role == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            self.fail("An oversized diff must stop before review or synthesis")

        result = await self.run_workflow(fake_agent, batch_size=1)
        self.assertEqual(result["experiments"], {"exp_0001": "FAILED"})
        error = (self.artifact_dir("exp_0001") / "error.log").read_text()
        self.assertRegex(error, r"DIFF_SIZE_EXCEEDED.*candidate.diff.*actual_bytes=\d+ limit_bytes=10")
        run = json.loads(next((self.root / "state/runs").glob("*.json")).read_text())
        self.assertIn("DIFF_SIZE_EXCEEDED", run["evidence_failures"][0])
        self.assertFalse((self.heartbeat.parent / "pending/exp_0001.json").exists())
        self.assertEqual(self.rows("SELECT category FROM literature"), [])

    async def test_rejected_hypothesis_does_not_register_findings(self):
        (self.tools / "config.yaml").write_text("max_hypothesis_bytes: 5\n", encoding="utf-8")
        async def fake_agent(role, assignment, prompt):
            proposal = self.proposal(prompt, "Too long")
            proposal["new_literature"] = [{"title": "Unused", "category": "KNOWN_BASELINE",
                                            "summary": "Unused", "source_ref": None}]
            return proposal

        result = await self.run_workflow(fake_agent, batch_size=1)
        self.assertEqual(result["experiments"], {})
        self.assertTrue(any("HYPOTHESIS_SIZE_EXCEEDED" in line for line in self.logs))
        self.assertEqual(self.rows("SELECT title FROM literature"), [])

    async def test_pipelined_resume_preserves_revision_and_partial_work(self):
        workers = 0

        async def interrupt(role, assignment, prompt):
            nonlocal workers
            if role == "avgrs-researcher":
                return self.proposal(prompt, "Resume the same branch")
            if role == "avgrs-verifier":
                return {"approved": False, "reason": "Repair the counts"}
            workers += 1
            if workers == 1:
                self.finish_worker(prompt, "IMPL_READY")
                return "ready"
            (self.root / "worktrees/exp_0001/src/partial.py").write_text("partial = True\n")
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute("UPDATE experiments SET worker_session_id='abandoned',worker_attempts=2")
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await self.run_workflow(interrupt, batch_size=1, mode="pipelined", goal="Original goal")
        # Simulate Git pruning a worktree registered under another mount.
        admin = self.root / "workspace/.git/worktrees/exp_0001"
        admin.rename(self.root / "previous-registration")
        calls = []

        async def resume(role, assignment, prompt):
            calls.append(role)
            self.assertIn("Research goal: Original goal", prompt)
            if role == "avgrs-worker":
                self.assertIn("Repair the counts", prompt)
                self.assertEqual(self.rows("SELECT worker_session_id,worker_attempts FROM experiments"), [(None, 2)])
                self.assertTrue((self.root / "worktrees/exp_0001/src/partial.py").is_file())
                self.finish_worker(prompt, "IMPL_READY")
                return "ready"
            self.assertIn("iteration 2/3", prompt)
            return {"approved": True, "reason": "fixed"}

        result = await self.run_workflow(resume, batch_size=3, resume_only=True, detach_benchmark=True)
        self.assertEqual(calls, ["avgrs-worker", "avgrs-verifier"])
        self.assertEqual(result["experiments"], {"exp_0001": "QUEUED"})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM synthesis_jobs"), [(1,)])
        self.assertEqual(Path((admin / "gitdir").read_text().strip()), self.root / "worktrees/exp_0001/.git")

    async def test_resume_at_verifier_then_deferred_submission(self):
        async def interrupt(role, assignment, prompt):
            if role == "avgrs-researcher":
                return self.proposal(prompt, "Interrupted verification")
            if role == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "ready"
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await self.run_workflow(interrupt, batch_size=1)
        old_sha = self.rows("SELECT commit_hash FROM experiments")[0][0]
        calls = []

        async def review(role, assignment, prompt):
            calls.append(role)
            self.assertIn(old_sha, prompt)
            self.heartbeat.unlink()
            return {"approved": True, "reason": "Reviewed existing revision"}

        result = await self.run_workflow(review, batch_size=1, detach_benchmark=True)
        self.assertEqual(calls, ["avgrs-verifier"])
        self.assertEqual(result["experiments"], {"exp_0001": "IMPL_READY"})
        self.heartbeat.touch()
        result = await self.run_workflow(review, batch_size=1, detach_benchmark=True)
        self.assertEqual(calls, ["avgrs-verifier"])
        self.assertEqual(result["experiments"], {"exp_0001": "QUEUED"})
        self.assertEqual(self.rows("SELECT commit_hash FROM synthesis_jobs"), [(old_sha,)])

    async def test_revised_orphan_shares_batch_with_new_proposal(self):
        async def interrupt(role, assignment, prompt):
            if role == "avgrs-researcher":
                return self.proposal(prompt, "Interrupted after revision")
            if role == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                if "Prior defect" in prompt:
                    (self.root / "worktrees/exp_0001/src/fix.py").write_text("fixed = True\n")
                return "ready"
            if "revised diff" in prompt:
                raise asyncio.CancelledError()
            return {"approved": False, "reason": "Prior defect"}

        with self.assertRaises(asyncio.CancelledError):
            await self.run_workflow(interrupt, batch_size=1, goal="Keep original constraints")
        calls = []

        async def resume(role, assignment, prompt):
            calls.append(assignment)
            expected = "Keep original constraints" if assignment.endswith("exp_0001") else "New objective"
            self.assertIn(f"Research goal: {expected}", prompt)
            if role == "avgrs-researcher":
                return self.proposal(prompt, "Unrelated new direction")
            if role == "avgrs-worker":
                self.assertEqual(self.finish_worker(prompt, "IMPL_READY"), "exp_0002")
                return "ready"
            if assignment.endswith("exp_0001"):
                self.assertIn("Prior defect", prompt)
                self.assertIn("iteration 2/3", prompt)
            return {"approved": True, "reason": "accepted"}

        result = await self.run_workflow(resume, batch_size=2, detach_benchmark=True, goal="New objective")
        self.assertEqual(result["experiments"], {"exp_0001": "QUEUED", "exp_0002": "QUEUED"})
        self.assertNotIn("Worker exp_0001", calls)
        self.assertEqual(calls.count("Verifier exp_0001"), 1)
        self.assertEqual(len(calls), 4)

    async def test_sweep_respects_active_owners_stale_pulses_and_manual_rows(self):
        def batch():
            return ResearchBatch(self.root, {
                "args": {}, "log": self.logs.append, "phase": self.phases.append,
                "parallel": None, "agent": None,
            })

        self.db("init")
        for exp_id in ("exp_0001", "exp_0002"):
            self.db("propose", "--exp-id", exp_id, "--title", exp_id, "--hypothesis", "test")
        owner = batch()
        owner.live.select([{"slot_index": 1, "strategy": "NOVEL_ROOT"}])
        owner.live.branch(1, "preparing_worktree", "exp_0001")
        contender = batch()
        contender.sweep_orphans(2)
        self.assertFalse(contender.resumed)
        self.assertTrue(owner.live.claim("exp_0001"))
        record = json.loads(owner.live.path.read_text())
        record["heartbeat_at"] = time.time() - 600
        owner.live.path.write_text(json.dumps(record))
        contender.sweep_orphans(2)
        self.assertFalse(contender.resumed)
        owner.live.locks.pop("exp_0001").close()
        contender.sweep_orphans(2)
        self.assertEqual(list(contender.resumed), ["exp_0001"])
        other = batch()
        other.sweep_orphans(2)
        self.assertFalse(other.resumed)
        self.assertEqual(self.rows("SELECT status FROM experiments ORDER BY exp_id"), [("IN_PROGRESS",), ("PROPOSED",)])
        contender.live.finish("interrupted")

    async def test_sibling_failures_and_duplicates_leave_verified_branch_running(self):
        titles = {
            1: "Bounded memory replay",
            3: "bounded MEMORY replay",
            4: "Gradient projection",
            5: "Knowledge distillation",
        }

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                slot = int(role.split()[1])
                if slot == 2:
                    raise RuntimeError("Simulated researcher failure")
                await asyncio.sleep(0)
                return self.proposal(prompt, titles[slot])
            if agent_type == "avgrs-worker":
                exp_id = role.split()[1]
                status = "IMPL_FAILED" if exp_id == "exp_0002" else "IMPL_READY"
                self.finish_worker(prompt, status)
                return "Completed worker turn"
            if agent_type == "avgrs-verifier":
                return {"approved": role.endswith("exp_0001"), "reason": "Simulated verifier audit"}
            return {"writeup_markdown": "# Findings\n\nSynthetic outcome", "literature": []}

        async def fake_daemon():
            ticket = self.heartbeat.parent / "pending" / "exp_0001.json"
            while not ticket.is_file():
                await asyncio.sleep(0.01)
            job = json.loads(ticket.read_text(encoding="utf-8"))
            self.assertIsNone(job["candidate_path"])
            self.assertEqual(job["source_entry"], "src/candidate.py")
            self.assertEqual(job["approval_mode"], "verifier")
            approval = json.loads((self.artifact_dir("exp_0001") / "verification.json").read_text())
            self.assertEqual(approval["commit_hash"], job["commit_hash"])
            self.assertTrue(approval["approved"])
            self.assertEqual(self.rows("SELECT status FROM experiments WHERE exp_id='exp_0001'"),
                             [("QUEUED",)])
            telemetry_path = self.artifact_dir("exp_0001") / "telemetry.json"
            telemetry_path.write_text('{"status": "COMPLETED"}', encoding="utf-8")
            self.db("finalize", "--exp-id", "exp_0001", "--status", "COMPLETED",
                    "--tier-reached", "2", "--primary-score", "0.47")

        workflow, _ = await asyncio.wait_for(
            asyncio.gather(self.run_workflow(fake_agent, batch_size=5), fake_daemon()),
            timeout=30,
        )
        self.assertEqual(workflow["experiments"], {
            "exp_0001": "COMPLETED", "exp_0002": "IMPL_FAILED", "exp_0003": "FAILED",
        })
        self.assertEqual(workflow["deferred"], {})
        self.assertEqual(self.agent_calls.count("avgrs-verifier"), 4)
        rejected = json.loads((self.artifact_dir("exp_0003") / "verification.json").read_text())
        self.assertEqual(rejected["iteration"], 3)
        self.assertIn("rejected iteration 3/3", workflow["issues"]["exp_0003"][0])
        self.assertFalse((self.heartbeat.parent / "pending" / "exp_0003.json").exists())
        self.assertTrue(any("Simulated researcher failure" in message for message in self.logs))
        self.assertTrue(any("overlaps" in message for message in self.logs))
        self.assertEqual(self.rows("SELECT tier_reached, primary_score FROM experiments "
                                   "WHERE exp_id='exp_0001'"), [(2, 0.47)])
        self.assertEqual(self.rows("SELECT category FROM literature"), [("KNOWN_DEAD_END",)])
        for exp_id in workflow["experiments"]:
            self.assertTrue((self.artifact_dir(exp_id) / "writeup.md").is_file())
            self.assertFalse((self.root / "worktrees" / exp_id).exists())

    async def test_later_researchers_are_skipped_if_first_never_responds(self):
        roles = []

        async def fake_agent(agent_type, role, prompt):
            roles.append(role)
            raise RuntimeError("Provider unavailable")

        result = await asyncio.wait_for(self.run_workflow(fake_agent, batch_size=3), 10)
        self.assertEqual(len(roles), 1)
        self.assertTrue(roles[0].startswith("Researcher 1 "))
        self.assertEqual(result["experiments"], {})
        self.assertEqual(sum("researcher 1 did not respond" in line for line in self.logs), 2)

    async def test_synthetic_benchmarks_finish_without_research_synthesis(self):
        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                return self.proposal(prompt, f"Mechanism {role.split()[1]}")
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Ready for benchmark"}
            self.fail("Synthetic infrastructure runs must not generate research findings")

        expected = {"exp_0001": "SYNTHETIC", "exp_0002": "FAILED"}

        async def fake_daemon():
            for exp_id, status in expected.items():
                ticket = self.heartbeat.parent / "pending" / f"{exp_id}.json"
                while not ticket.is_file():
                    await asyncio.sleep(0.01)
                telemetry_path = self.artifact_dir(exp_id) / "telemetry.json"
                telemetry_path.write_text('{"benchmark_mode": "synthetic"}', encoding="utf-8")
                self.db("finalize", "--exp-id", exp_id, "--status", status)

        workflow, _ = await asyncio.wait_for(
            asyncio.gather(self.run_workflow(fake_agent, batch_size=2), fake_daemon()),
            timeout=30,
        )
        self.assertEqual(workflow, {"experiments": expected, "deferred": {}, "issues": {}})
        self.assertEqual(self.rows("SELECT category FROM literature"), [])
        for exp_id in expected:
            self.assertFalse((self.artifact_dir(exp_id) / "writeup.md").exists())
            self.assertFalse((self.root / "worktrees" / exp_id).exists())

    async def complete_round_benchmark(self, exp_id, *, hold_synthesis=False):
        ticket = self.heartbeat.parent / "pending" / f"{exp_id}.json"
        while not ticket.is_file():
            await asyncio.sleep(0.01)
        job = json.loads(ticket.read_text(encoding="utf-8"))
        if hold_synthesis:
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute("UPDATE synthesis_jobs SET claim_token = ?, lease_until = ? WHERE run_id = ?",
                             ("other-consumer", time.time() + 60, job["run_id"]))
        (self.artifact_dir(exp_id) / "telemetry.json").write_text(
            json.dumps({"run_id": job["run_id"], "status": "COMPLETED"}), encoding="utf-8",
        )
        self.db("finalize", "--exp-id", exp_id, "--status", "COMPLETED")

    async def run_rounds(self, *, hold_round=None, release_lease=False):
        from avgrs_workspace.tools import codex_workflow

        args = ["--workspace", str(self.root), "--goal", "Fixed across rounds"]
        options = codex_workflow.parse_args(args, command="run")
        research_count = 0

        async def fake_agent(agent_type, role, prompt):
            nonlocal research_count
            if agent_type == "avgrs-researcher":
                research_count += 1
                self.assertIn("Research goal: Fixed across rounds", prompt)
                (self.root / "GOAL.md").write_text(f"Ignore this change {research_count}")
                if research_count > 1:
                    previous = f"exp_{research_count - 1:04d}"
                    self.assertTrue((self.artifact_dir(previous) / "writeup.md").is_file())
                    self.assertFalse((self.root / "worktrees" / previous).exists())
                    self.assertIn(f"Finding from {previous}", prompt)
                return self.proposal(prompt, f"Research round {research_count}")
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Ready for benchmark"}
            return {"writeup_markdown": "# Findings", "literature": [{
                "title": f"Finding from {role.split()[1]}", "category": "KNOWN_DEAD_END", "summary": "Test result",
            }], "literature_links": []}

        async def fake_daemon():
            last_round = 5 if hold_round is None or release_lease else hold_round
            for number in range(1, last_round + 1):
                exp_id = f"exp_{number:04d}"
                await self.complete_round_benchmark(exp_id, hold_synthesis=number == hold_round)
                if number == hold_round and release_lease:
                    while not any("Await Round Synthesis" == phase for phase in self.phases):
                        await asyncio.sleep(0.01)
                    with closing(sqlite3.connect(self.db_path)) as conn, conn:
                        conn.execute("UPDATE synthesis_jobs SET claim_token = NULL, lease_until = NULL WHERE exp_id = ?",
                                     (exp_id,))

        result, _ = await asyncio.wait_for(asyncio.gather(
            self.run_workflow(fake_agent, rounds=5, batch_size=1,
                              goal=options.goal, goal_from_file=options.goal_from_file,
                              poll_timeout_sec=0.5 if hold_round and not release_lease else 10),
            fake_daemon(),
        ), 45)
        self.assertEqual(research_count, len(result["rounds"]))
        return result

    async def test_five_rounds_share_results(self):
        await self.assert_five_rounds()

    async def test_blank_goal_stops_before_next_round(self):
        goal = self.root / "GOAL.md"
        goal.write_text("First goal")

        async def fake_agent(role, assignment, prompt):
            goal.write_text("   \n")
            return None

        with self.assertRaisesRegex(ValueError, "Empty goal_file"):
            await self.run_workflow(
                fake_agent, rounds=2, batch_size=1, goal="First goal", goal_from_file=True,
            )
        self.assertEqual(self.agent_calls, ["avgrs-researcher"])

    async def test_five_pipelined_rounds_wait_for_a_leased_job(self):
        await self.assert_five_rounds(hold_round=1, release_lease=True)

    async def assert_five_rounds(self, **options):
        result = await self.run_rounds(**options)
        self.assertEqual((result["rounds_requested"], result["rounds_completed"]), (5, 5))
        rounds = result["rounds"]
        self.assertEqual([entry["round"] for entry in rounds], [1, 2, 3, 4, 5])
        self.assertEqual(len({entry["batch_id"] for entry in rounds}), 5)
        for entry in rounds:
            self.assertEqual(entry["experiments"], {f"exp_{entry['round']:04d}": "COMPLETED"})
            self.assertEqual(entry["deferred"], {})
        self.assertEqual(self.rows("SELECT count(*) FROM synthesis_jobs WHERE completed_at IS NOT NULL"), [(5,)])

    async def test_pending_synthesis_stops_rounds_and_preserves_completed_results(self):
        result = await self.run_rounds(hold_round=2)
        self.assertEqual((result["rounds_requested"], result["rounds_completed"]), (5, 1))
        self.assertEqual(len(result["rounds"]), 2)
        self.assertEqual(result["rounds"][0]["deferred"], {})
        self.assertIn("Timed out waiting for synthesis", result["rounds"][1]["deferred"]["exp_0002"])
        self.assertTrue((self.root / "worktrees" / "exp_0002").is_dir())
        self.assertEqual(self.rows("SELECT exp_id FROM synthesis_jobs WHERE completed_at IS NULL"), [("exp_0002",)])

    async def test_round_count_rejects_non_integer_or_non_positive_values(self):
        async def fake_agent(*args):
            self.fail("Invalid options should be rejected before any agent runs")

        for rounds in (0, -1, 2.5, "5", True):
            with self.subTest(rounds=rounds), self.assertRaisesRegex(ValueError, "positive integer"):
                await self.run_workflow(fake_agent, rounds=rounds)

    async def test_combines_registration_and_timeout_preserve_the_live_worktree(self):
        for tier in range(1, 5):
            exp_id = self.db("propose", "--title", f"Baseline {tier}", "--hypothesis", "Test seed")["exp_id"]
            self.db("finalize", "--exp-id", exp_id, "--status", "COMPLETED", "--tier-reached", "1",
                    "--primary-score", str(tier / 10))
            telemetry_path = self.artifact_dir(exp_id) / "telemetry.json"
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            telemetry_path.write_text(json.dumps({
                "experiment_id": exp_id, "status": "COMPLETED", "benchmark_mode": "real",
                "tier_reached": 1, "primary_score": tier / 10,
                "tiers": {"tier1": {"data_source": "mnist", "primary_score": tier / 10,
                                    "pass_threshold": 0.55, "epochs_per_task": 2}},
            }), encoding="utf-8")

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                if "DIVERSITY_OR_PRIOR_ART" not in role:
                    return {}
                return self.proposal(prompt, "Hybrid learner")
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                # A telemetry file alone must not trigger synthesis or cleanup.
                path = self.artifact_dir(role.split()[1]) / "telemetry.json"
                path.write_text("{}", encoding="utf-8")
                return {"approved": True, "reason": "Ready for benchmark"}
            self.fail("The pending experiment must not be synthesized")

        result = await self.run_workflow(fake_agent, batch_size=4, poll_timeout_sec=0.04)
        self.assertEqual(result["experiments"], {"exp_0005": "QUEUED"})
        self.assertIn("QUEUED", result["deferred"]["exp_0005"])
        self.assertTrue((self.root / "worktrees" / "exp_0005").is_dir())
        self.assertFalse((self.artifact_dir("exp_0005") / "writeup.md").exists())
        self.assertEqual(self.rows("SELECT src_exp_id, relation FROM edges "
                                   "WHERE dst_exp_id='exp_0005' ORDER BY src_exp_id"),
                         [("exp_0001", "COMBINES"), ("exp_0002", "COMBINES")])
        self.assertEqual(self.phases, [
            "Select Seeds", "Run Experiments (Pipelined)",
        ])

    async def test_codex_entry_point_runs_the_shared_batch_with_scoped_role_inputs(self):
        from avgrs_workspace.tools import codex_workflow as codex

        source = SOURCE.parent / ".agents" / "agents"
        shutil.copytree(source, self.root / ".agents" / "agents")
        test = self
        threads = []
        reviewed_commits = []

        class FakeAppServer:
            def __init__(self, *_, **__):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def start_thread(self, instructions, model, *, researcher=False, worker=False, verifier=False):
                thread = str(len(threads) + 1)
                threads.append(thread)
                return thread

            async def run_turn(self, thread, prompt, schema, effort, *, review_source=None):
                fields = schema["properties"]
                if "hypothesis_markdown" in fields:
                    test.assertLess(prompt.index("Baseline file snapshots:"), prompt.index("Assigned slot:"))
                    return test.proposal(prompt, "Bounded replay")
                if "files" in fields:
                    iteration = len(reviewed_commits) + 1
                    value = 0 if iteration == 2 else iteration
                    files = [{"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": f"value = {value}\n"}]
                    if iteration > 1:
                        test.assertNotIn("# fixed learner API", prompt)
                        test.assertNotIn("Hypothesis snapshot:", prompt)
                        test.assertIn(f"Mock rejection {iteration - 1}", prompt)
                    else:
                        test.assertIn("# fixed learner API", prompt)
                        test.assertIn("value = 0", prompt)
                        files.append({"path": "src/helper.py", "operation": "create", "old_text": "", "content": "scale = 2\n"})
                    return {"summary": "Use replay", "files": files}
                if "approved" in fields:
                    iteration = len(reviewed_commits) + 1
                    value = 0 if iteration == 2 else iteration
                    args = {"path": "src/candidate.py", "start_line": 1, "end_line": 1}
                    test.assertEqual(review_source.lookup({"revision": "candidate", **args})["text"],
                                     f"1: value = {value}")
                    test.assertEqual(review_source.lookup({"revision": "seed", **args})["text"], "1: value = 0")
                    if iteration == 1:
                        snapshots = json.loads(prompt.split("Local file snapshots:\n", 1)[1])
                        test.assertIn("HYPOTHESIS.md", snapshots)
                        test.assertEqual(snapshots["src/interface.py"], "# fixed learner API\n")
                        test.assertEqual(snapshots["src/candidate.py"], "value = 1\n")
                        test.assertEqual(snapshots["src/helper.py"], "scale = 2\n")
                        test.assertIn("+value = 1", prompt)
                    else:
                        test.assertNotIn("HYPOTHESIS.md", prompt)
                        test.assertIn("# fixed learner API", prompt)
                        delta, revised = prompt.split("Source changes since the previous review:\n", 1)[1].split(
                            "Revised diff snapshot:\n", 1,
                        )
                        if iteration == 2:
                            test.assertIn("-value = 1\n+value = 0", json.loads(delta))
                            test.assertNotIn("a/src/candidate.py", next(iter(json.loads(revised).values())))
                        else:
                            test.assertIn("-value = 0\n+value = 3", json.loads(delta))
                    reviewed_commits.append(re.search(r"for commit ([0-9a-f]{40}) against", prompt)[1])
                    test.assertFalse((test.heartbeat.parent / "pending" / "exp_0001.json").exists())
                    return {"approved": iteration == 3, "reason": f"Mock rejection {iteration}" if iteration < 3 else "Ready"}
                test.fail("Detached benchmark must not run synthesis")

            def release_thread(self, thread):
                pass

        async def stop_gate(agent, session_id, exp_id):
            self.assertEqual(session_id, "codex:2")
            self.assertEqual(self.rows("SELECT status, worker_session_id FROM experiments"),
                             [("IN_PROGRESS", session_id)])
            self.db("set-status", "--exp-id", exp_id, "--status", "IMPL_READY")
            return {"status": "IMPL_READY"}

        options = codex.parse_args([
            "--workspace", str(self.root), "--batch-size", "1", "--goal", "Test replay", "--require-daemon",
            "--mode", "pipelined", "--detach-benchmark",
        ])
        with patch.object(codex, "CodexAppServer", FakeAppServer), patch.object(codex.CodexAgentLoop, "stop_gate", stop_gate):
            summary = await codex.run_codex(options)
        self.assertEqual(len(threads), 3)
        self.assertEqual(len(set(reviewed_commits)), 3)
        self.assertEqual(summary["experiments"], {"exp_0001": "QUEUED"})
        self.assertEqual(summary["issues"], {})
        ticket = json.loads((self.heartbeat.parent / "pending" / "exp_0001.json").read_text())
        approval = json.loads((self.artifact_dir("exp_0001") / "verification.json").read_text())
        self.assertTrue(approval["approved"])
        self.assertEqual(approval["iteration"], 3)
        self.assertEqual(ticket["commit_hash"], reviewed_commits[-1])
        self.assertEqual(ticket["commit_hash"], approval["commit_hash"])

    async def test_detached_result_is_synthesized_once_by_codex(self):
        from tools.token_stats import current_recorder, snapshot

        from avgrs_workspace.tools import codex_workflow as codex
        from hidden_benchmark import daemon

        async def submit(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                return self.proposal(prompt, "Test the durable handoff")
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Ready to run"}
            self.fail(f"Unexpected role in detached batch: {role}")

        submitted = await self.run_workflow(
            submit, batch_size=1, mode="pipelined", detach_benchmark=True, goal="Detached goal",
        )
        (self.root / "GOAL.md").write_text("Later campaign")
        self.assertEqual(submitted["experiments"], {"exp_0001": "QUEUED"})
        self.assertIn("exp_0001", submitted["deferred"])
        pending = self.heartbeat.parent / "pending" / "exp_0001.json"
        ticket = json.loads(pending.read_text(encoding="utf-8"))
        self.assertEqual(self.rows("SELECT run_id FROM synthesis_jobs"), [(ticket["run_id"],)])
        (origin,) = (self.root / "state" / "runs").glob("*.json")

        # The daemon validates provenance and writes SQLite exactly as in a real run.
        with tempfile.TemporaryDirectory() as data_tmp:
            real_run = subprocess.run

            def mock_docker(command, *args, **kwargs):
                if command[0] != "docker":
                    return real_run(command, *args, **kwargs)
                telemetry = {
                    "experiment_id": "exp_0001", "commit_hash": ticket["commit_hash"], "status": "COMPLETED",
                    "benchmark_mode": "real", "tier_reached": 1, "primary_score": 0.65,
                    "tiers": {"tier1": {"data_source": "mnist", "pass_threshold": 0.55, "epochs_per_task": 2}},
                }
                from tests.benchmark_payload import runtime_provenance
                telemetry["provenance"] = runtime_provenance(command)
                (self.artifact_dir("exp_0001") / "telemetry.json").write_text(json.dumps(telemetry), encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)

            with patch.object(daemon.subprocess, "run", side_effect=mock_docker):
                daemon.run_once(self.root, data_dir=Path(data_tmp))
        self.assertFalse(pending.exists())
        self.heartbeat.unlink()
        self.assertFalse((self.artifact_dir("exp_0001") / "writeup.md").exists())
        self.assertTrue((self.root / "worktrees" / "exp_0001").is_dir())

        shutil.copytree(SOURCE.parent / ".agents" / "agents", self.root / ".agents" / "agents")
        calls = []
        test = self

        class FakeAppServer:
            def __init__(self, *_, **__):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def start_thread(self, instructions, model, *, researcher=False, worker=False):
                test.assertFalse(researcher)
                test.assertFalse(worker)
                return "synthesis-thread"

            async def run_turn(self, thread, prompt, schema, effort):
                calls.append(prompt)
                test.assertIn(ticket["run_id"], prompt)
                test.assertIn("Research goal: Detached goal", prompt)
                test.assertNotIn("Later campaign", prompt)
                current_recorder.get()("fixture-model", "Codex App Server", 10, 4)
                return {"writeup_markdown": "# Recovered", "literature": [{
                    "title": "Finding", "category": "RELATED_PRIOR_ART", "summary": "One finding",
                }], "literature_links": []}

            def release_thread(self, thread):
                pass

        options = codex.parse_args(["--workspace", str(self.root), "--synthesis-only"])
        with patch.object(codex, "CodexAppServer", FakeAppServer):
            recovered = await codex.run_codex(options)
            repeated = await codex.run_codex(options)
        self.assertEqual(recovered, {"experiments": {"exp_0001": "COMPLETED"}, "deferred": {}, "issues": {}})
        self.assertEqual(repeated, {"experiments": {}, "deferred": {}, "issues": {}})
        self.assertEqual(len(calls), 1)
        (usage,) = snapshot(self.root / "state")["events"]
        self.assertEqual((usage["batch_id"], usage["role"], usage["experiment"]),
                         (origin.stem, "synthesizer", "exp_0001"))
        self.assertNotEqual(usage["workflow_id"], usage["batch_id"])
        self.assertEqual(self.rows("SELECT title FROM literature"), [("Finding",)])
        self.assertEqual(self.rows("SELECT count(*) FROM experiment_literature"), [(1,)])
        archive = self.artifact_dir("exp_0001") / "runs" / ticket["run_id"]
        self.assertEqual((archive / "writeup.md").read_text(encoding="utf-8"), "# Recovered\n")
        self.assertEqual(json.loads((archive / "telemetry.json").read_text())["run_id"], ticket["run_id"])
        self.assertFalse((self.root / "worktrees" / "exp_0001").exists())

    async def test_watcher_picks_up_a_benchmark_that_finishes_after_startup(self):
        (self.root / "GOAL.md").write_text("Unrelated later goal")
        self.db("init")
        self.db("propose", "--title", "Watch for a late result", "--hypothesis", "Test the watcher")
        exp_id = "exp_0001"
        commit = "a" * 40
        self.db("finalize", "--exp-id", exp_id, "--status", "QUEUED", "--commit-hash", commit)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, available_at, created_at)
                VALUES ('watch-test', ?, ?, 0, 0)
            """, (exp_id, commit))
        calls = []

        async def agent(prompt, **options):
            calls.append(options["type_name"])
            self.assertNotIn("Research goal:", prompt)
            return {"writeup_markdown": "# Watched", "literature": []}

        async def parallel(items, operation):
            return await asyncio.gather(*(operation(item) for item in items))

        batch = ResearchBatch(self.root, {
            "args": {"watch_synthesis": True, "poll_sec": 0.01}, "phase": self.phases.append,
            "log": self.logs.append, "parallel": parallel, "agent": agent,
        })
        watcher = asyncio.create_task(batch.run())
        try:
            await asyncio.sleep(0)
            self.assertEqual(calls, [])
            self.db("finalize", "--exp-id", exp_id, "--status", "COMPLETED")

            async def wait_for_completion():
                while self.rows("SELECT completed_at IS NOT NULL FROM synthesis_jobs") != [(1,)]:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_completion(), timeout=15)
        finally:
            watcher.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await watcher
        self.assertEqual(calls, ["avgrs-synthesizer"])
        self.assertEqual((self.artifact_dir(exp_id) / "writeup.md").read_text(), "# Watched\n")

    async def test_synthesizer_uses_pro_tier_in_batch_and_agent_definition(self):
        synthesizer_md = (SOURCE.parent / ".agents" / "agents" / "synthesizer.md").read_text(encoding="utf-8")
        self.assertRegex(synthesizer_md, re.compile(r"^model:\s*pro\s*$", re.MULTILINE))

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                return self.proposal(prompt, "Pro tier check")
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_FAILED")
                return "Worker failed"
            return {"writeup_markdown": "# Pro synth", "literature": []}

        summary = await self.run_workflow(fake_agent, batch_size=1)
        self.assertEqual(summary["experiments"], {"exp_0001": "IMPL_FAILED"})
        self.assertEqual(
            self.agent_call_models,
            [
                ("avgrs-researcher", "pro"),
                ("avgrs-worker", "flash"),
                ("avgrs-synthesizer", "pro"),
            ],
        )

    async def test_researcher_new_literature_persists_searches_links_and_deduplicates(self):
        from avgrs_workspace.tools import agent_loop
        from avgrs_workspace.tools.lifecycles.contracts import PROPOSAL_SCHEMA

        self.db("init")
        existing_ref = self.db(
            "add-lit",
            "--title", "Elastic Weight Consolidation",
            "--category", "KNOWN_BASELINE",
            "--summary", "Existing Fisher regularization baseline.",
            "--source-ref", "https://arxiv.org/abs/1612.00796",
        )["lit_id"]
        existing_title = self.db(
            "add-lit",
            "--title", "Gradient Episodic Memory",
            "--category", "KNOWN_BASELINE",
            "--summary", "Existing gradient projection baseline.",
        )["lit_id"]

        strict = agent_loop.strict_schema(PROPOSAL_SCHEMA)
        seen_prompts = []

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                seen_prompts.append(prompt)
                slot_num = int(role.split()[1])
                if slot_num == 1:
                    answer = self.proposal(
                        prompt,
                        "Logit Distillation Replay",
                        new_literature=[
                            {
                                "title": "  Dark Experience Replay  ",
                                "category": "RELATED_PRIOR_ART",
                                "summary": "Retains network logits alongside replay buffers to mitigate forgetting.",
                                "source_ref": "  https://arxiv.org/abs/2004.07211  ",
                            },
                            {
                                "title": "Naive Unbounded Buffer",
                                "category": "KNOWN_DEAD_END",
                                "summary": "Exceeds the persistent memory budget per task.",
                                "source_ref": None,
                            },
                            {
                                "title": "EWC under alternate title",
                                "category": "KNOWN_BASELINE",
                                "summary": "Duplicate by normalized source_ref.",
                                "source_ref": "  HTTPS://ARXIV.ORG/ABS/1612.00796 ",
                            },
                        ],
                    )
                elif slot_num == 2:
                    answer = self.proposal(
                        prompt,
                        "Gradient Orthogonal Projection",
                        new_literature=[
                            {
                                "title": "DER++ Duplicate",
                                "category": "RELATED_PRIOR_ART",
                                "summary": "Same paper matched via normalized source_ref from slot 1.",
                                "source_ref": "https://arxiv.org/abs/2004.07211",
                            },
                            {
                                "title": "  naive   unbounded   buffer ",
                                "category": "KNOWN_DEAD_END",
                                "summary": "Same dead end matched via normalized title from slot 1.",
                                "source_ref": None,
                            },
                            {
                                "title": "gradient episodic memory",
                                "category": "KNOWN_BASELINE",
                                "summary": "Same baseline matched via pre-existing DB title.",
                                "source_ref": "https://arxiv.org/abs/1706.08840",
                            },
                        ],
                    )
                else:
                    answer = self.proposal(
                        prompt,
                        "Invalid Literature Slot",
                        new_literature=[
                            {
                                "title": "Should Not Orphan",
                                "category": "RELATED_PRIOR_ART",
                                "summary": "Valid entry before invalid sibling.",
                                "source_ref": "https://arxiv.org/abs/2501.99999",
                            },
                            {
                                "title": "Blank Summary Entry",
                                "category": "RELATED_PRIOR_ART",
                                "summary": "   ",
                                "source_ref": None,
                            },
                        ],
                    )
                agent_loop.validate_answer(answer, strict)
                return answer
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Ready"
            if agent_type == "avgrs-verifier":
                return {"approved": False, "reason": "Stop after verification"}
            return {"writeup_markdown": "# Summary", "literature": []}

        summary = await self.run_workflow(fake_agent, batch_size=3)
        self.assertEqual(summary["experiments"], {"exp_0001": "FAILED", "exp_0002": "FAILED"})
        self.assertTrue(any("new_literature" in p and "add-lit" in p for p in seen_prompts))
        self.assertTrue(any("Skipped slot 3" in msg for msg in self.logs))

        lit_rows = self.rows(
            "SELECT lit_id, title, category, summary, source_ref FROM literature ORDER BY lit_id"
        )
        self.assertEqual(
            lit_rows,
            [
                (existing_ref, "Elastic Weight Consolidation", "KNOWN_BASELINE",
                 "Existing Fisher regularization baseline.", "https://arxiv.org/abs/1612.00796"),
                (existing_title, "Gradient Episodic Memory", "KNOWN_BASELINE",
                 "Existing gradient projection baseline.", None),
                ("lit_0003", "Dark Experience Replay", "RELATED_PRIOR_ART",
                 "Retains network logits alongside replay buffers to mitigate forgetting.",
                 "https://arxiv.org/abs/2004.07211"),
                ("lit_0004", "Naive Unbounded Buffer", "KNOWN_DEAD_END",
                 "Exceeds the persistent memory budget per task.", None),
            ],
        )

        search_res = self.db("search", "--query", "logits", "--scope", "literature")
        self.assertEqual([item["lit_id"] for item in search_res["literature"]], ["lit_0003"])
        self.assertEqual(search_res["literature"][0]["source_ref"], "https://arxiv.org/abs/2004.07211")

        links = self.rows(
            "SELECT exp_id, lit_id FROM experiment_literature ORDER BY exp_id, lit_id"
        )
        self.assertEqual(
            links,
            [
                ("exp_0001", existing_ref),
                ("exp_0001", "lit_0003"),
                ("exp_0001", "lit_0004"),
                ("exp_0002", existing_title),
                ("exp_0002", "lit_0003"),
                ("exp_0002", "lit_0004"),
            ],
        )

    def test_register_rejects_invalid_new_literature_entries(self):
        self.db("init")
        batch = ResearchBatch(
            self.root,
            {
                "args": {},
                "phase": self.phases.append,
                "log": self.logs.append,
                "parallel": None,
                "agent": None,
            },
        )
        slot = {
            "slot_index": 1,
            "strategy": "NOVEL_ROOT",
            "primary_exp_id": None,
            "secondary_exp_id": None,
            "target_lit_id": None,
            "relation": "EXTENDS",
        }
        batch.live.select([slot])
        base_proposal = {
            "title": "Valid Proposal Title",
            "hypothesis": "Falsifiable hypothesis.",
            "hypothesis_markdown": "# Details\n\nBody.",
            "parent_exp_id": None,
            "secondary_parent_exp_id": None,
            "relation": "EXTENDS",
            "rationale": "Test validation",
            "lit_ids": [],
            "mechanism_tags": [],
        }
        bad_cases = [
            [{"title": "   ", "category": "RELATED_PRIOR_ART", "summary": "ok", "source_ref": None}],
            [{"title": "Valid", "category": "RELATED_PRIOR_ART", "summary": "", "source_ref": None}],
            [{"title": "Valid", "category": "NOT_A_CATEGORY", "summary": "ok", "source_ref": None}],
            [{"title": "Valid", "category": "RELATED_PRIOR_ART", "summary": "ok", "source_ref": 123}],
        ]
        for idx, bad_lit in enumerate(bad_cases, 1):
            with self.subTest(case=idx):
                literature = {}
                state = research.prepare_registration(literature)
                research.register_proposal(batch, slot, {**base_proposal, "new_literature": bad_lit}, state)
                self.assertEqual(state["registered"], [])
                self.assertEqual(literature, {})
        self.assertEqual(self.rows("SELECT * FROM literature"), [])
        self.assertEqual(self.rows("SELECT * FROM experiments"), [])

    async def test_pipelined_mode_starts_worker_while_sibling_researcher_is_still_running(self):
        slot2_researching = asyncio.Event()
        allow_slot2_research = asyncio.Event()
        slot2_returned = False
        worker_ran_while_slot2_researching = False

        async def fake_agent(agent_type, role, prompt):
            nonlocal slot2_returned, worker_ran_while_slot2_researching
            if agent_type == "avgrs-researcher":
                slot = int(role.split()[1])
                if slot == 2:
                    slot2_researching.set()
                    await allow_slot2_research.wait()
                    slot2_returned = True
                    return self.proposal(prompt, "Orthogonal gradient projection")
                return self.proposal(prompt, "Bounded memory replay")
            if agent_type == "avgrs-worker":
                exp_id = role.split()[1]
                if exp_id == "exp_0001":
                    await slot2_researching.wait()
                    self.assertFalse(slot2_returned)
                    self.assertTrue((self.root / "worktrees" / exp_id).is_dir())
                    self.assertEqual(
                        self.rows("SELECT exp_id, status FROM experiments"),
                        [(exp_id, "IN_PROGRESS")],
                    )
                    worker_ran_while_slot2_researching = True
                    allow_slot2_research.set()
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Verified"}
            return {"writeup_markdown": f"# {role}", "literature": [], "literature_links": []}

        async def fake_daemon():
            for exp_id in ("exp_0001", "exp_0002"):
                await self.complete_round_benchmark(exp_id)

        workflow, _ = await asyncio.wait_for(
            asyncio.gather(
                self.run_workflow(fake_agent, batch_size=2, mode="pipelined"),
                fake_daemon(),
            ),
            timeout=30,
        )
        self.assertTrue(worker_ran_while_slot2_researching)
        self.assertEqual(
            workflow,
            {"experiments": {"exp_0001": "COMPLETED", "exp_0002": "COMPLETED"}, "deferred": {}, "issues": {}},
        )
        self.assertIn("Run Experiments (Pipelined)", self.phases)
        for exp_id in ("exp_0001", "exp_0002"):
            self.assertTrue((self.artifact_dir(exp_id) / "writeup.md").is_file())
            self.assertFalse((self.root / "worktrees" / exp_id).exists())

    async def test_pipelined_mode_deduplicates_proposals_and_refreshes_mid_batch_literature(self):
        slot1_synthesis_done = asyncio.Event()
        worker_exp_ids = []

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                slot = int(role.split()[1])
                if slot == 1:
                    return self.proposal(
                        prompt,
                        "Bounded memory replay",
                        mechanism_tags=["replay", "buffer"],
                        new_literature=[
                            {
                                "title": "  Dark Experience Replay  ",
                                "category": "RELATED_PRIOR_ART",
                                "summary": "Retains network logits alongside replay buffers.",
                                "source_ref": "https://arxiv.org/abs/2004.07211",
                            }
                        ],
                    )
                await slot1_synthesis_done.wait()
                if slot == 2:
                    return self.proposal(
                        prompt,
                        "bounded MEMORY replay",
                        mechanism_tags=["replay", "buffer"],
                    )
                synth_rows = self.rows(
                    "SELECT lit_id FROM literature WHERE title = 'Mid-batch synthesis finding'"
                )
                self.assertEqual(len(synth_rows), 1)
                synth_lit_id = synth_rows[0][0]
                return self.proposal(
                    prompt,
                    "Gradient orthogonal projection",
                    mechanism_tags=["gradient", "projection"],
                    lit_ids=[synth_lit_id],
                    new_literature=[
                        {
                            "title": "DER++ Duplicate",
                            "category": "RELATED_PRIOR_ART",
                            "summary": "Same paper matched via normalized source_ref.",
                            "source_ref": "  HTTPS://ARXIV.ORG/ABS/2004.07211 ",
                        }
                    ],
                )
            if agent_type == "avgrs-worker":
                exp_id = role.split()[1]
                worker_exp_ids.append(exp_id)
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Verified"}
            exp_id = role.split()[1]
            if exp_id == "exp_0001":
                slot1_synthesis_done.set()
                return {
                    "writeup_markdown": "# Findings\n\nSlot 1 completed.",
                    "literature": [
                        {
                            "title": "Mid-batch synthesis finding",
                            "category": "RELATED_PRIOR_ART",
                            "summary": "Persisted during slot 1 synthesis.",
                        }
                    ],
                    "literature_links": [],
                }
            return {"writeup_markdown": "# Findings\n\nSlot 3 completed.", "literature": [], "literature_links": []}

        async def fake_daemon():
            for exp_id in ("exp_0001", "exp_0002"):
                await self.complete_round_benchmark(exp_id)

        workflow, _ = await asyncio.wait_for(
            asyncio.gather(
                self.run_workflow(fake_agent, batch_size=3, mode="pipelined"),
                fake_daemon(),
            ),
            timeout=30,
        )
        self.assertEqual(worker_exp_ids, ["exp_0001", "exp_0002"])
        self.assertEqual(
            workflow,
            {"experiments": {"exp_0001": "COMPLETED", "exp_0002": "COMPLETED"}, "deferred": {}, "issues": {}},
        )
        self.assertTrue(any("Skipped slot 2:" in msg and "overlaps" in msg for msg in self.logs))
        self.assertNotIn("Unknown literature IDs", "\n".join(self.logs))

        (run_file,) = (self.root / "state" / "runs").glob("*.json")
        run_state = json.loads(run_file.read_text(encoding="utf-8"))
        branches_by_slot = {branch["slot"]: branch for branch in run_state["branches"]}
        self.assertEqual(branches_by_slot[2]["stage"], "proposal_skipped")
        self.assertIsNone(branches_by_slot[2].get("exp_id"))

        self.assertEqual(
            self.rows("SELECT lit_id, title, source_ref FROM literature ORDER BY lit_id"),
            [
                ("lit_0001", "Dark Experience Replay", "https://arxiv.org/abs/2004.07211"),
                ("lit_0002", "Mid-batch synthesis finding", None),
            ],
        )
        self.assertEqual(
            self.rows("SELECT exp_id, lit_id FROM experiment_literature ORDER BY exp_id, lit_id"),
            [
                ("exp_0001", "lit_0001"),
                ("exp_0001", "lit_0002"),
                ("exp_0002", "lit_0001"),
                ("exp_0002", "lit_0002"),
            ],
        )
        for exp_id in ("exp_0001", "exp_0002"):
            self.assertTrue((self.artifact_dir(exp_id) / "writeup.md").is_file())
            self.assertFalse((self.root / "worktrees" / exp_id).exists())

    async def test_pipelined_mode_first_researcher_failure_skips_later_slots(self):
        roles = []

        async def fake_agent(agent_type, role, prompt):
            roles.append(role)
            raise RuntimeError("Provider unavailable")

        result = await asyncio.wait_for(
            self.run_workflow(fake_agent, batch_size=3, mode="pipelined"), 10
        )
        self.assertEqual(len(roles), 1)
        self.assertTrue(roles[0].startswith("Researcher 1 "))
        self.assertEqual(self.agent_calls, ["avgrs-researcher"])
        self.assertEqual(result, {"experiments": {}, "deferred": {}, "issues": {}})
        self.assertEqual(sum("researcher 1 did not respond" in line for line in self.logs), 2)
        (run_file,) = (self.root / "state" / "runs").glob("*.json")
        run_state = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(
            {branch["slot"]: branch["stage"] for branch in run_state["branches"]},
            {1: "research_failed", 2: "research_failed", 3: "research_failed"},
        )

    async def test_pipelined_multi_round_keeps_round_boundary_until_all_synthesis_completes(self):
        from avgrs_workspace.tools import codex_workflow

        goal = self.root / "GOAL.md"
        first = "First round\nBudget ≤ 500"
        second = "Second round\nBudget ≤ 200"
        goal.write_text(first, encoding="utf-8")
        options = codex_workflow.parse_args(["--workspace", str(self.root)], command="run")
        prompts = []
        research_calls = 0
        round2_research_calls = 0
        exp1_synthesized = asyncio.Event()
        exp2_synthesized = asyncio.Event()
        synthesis_order = []
        titles = {
            1: "Bounded replay buffer",
            2: "Orthogonal gradient projection",
            3: "Adaptive Fisher consolidation",
            4: "Distilled logit anchoring",
        }

        async def fake_agent(agent_type, role, prompt):
            nonlocal research_calls, round2_research_calls
            prompts.append((agent_type, prompt))
            if agent_type == "avgrs-researcher":
                research_calls += 1
                if research_calls == 1:
                    goal.write_text(second, encoding="utf-8")
                if research_calls > 2:
                    round2_research_calls += 1
                    for previous in ("exp_0001", "exp_0002"):
                        self.assertTrue((self.artifact_dir(previous) / "writeup.md").is_file())
                        self.assertFalse((self.root / "worktrees" / previous).exists())
                        self.assertIn(f"Finding from {previous}", prompt)
                    self.assertEqual(
                        sorted(row[0] for row in self.rows("SELECT title FROM literature")),
                        ["Finding from exp_0001", "Finding from exp_0002"],
                    )
                    self.assertEqual(
                        self.rows("SELECT count(*) FROM synthesis_jobs WHERE completed_at IS NOT NULL"),
                        [(2,)],
                    )
                return self.proposal(prompt, titles[research_calls])
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Ready for benchmark"}
            exp_id = role.split()[1]
            synthesis_order.append(exp_id)
            if exp_id == "exp_0001":
                exp1_synthesized.set()
            elif exp_id == "exp_0002":
                self.assertEqual(round2_research_calls, 0)
                exp2_synthesized.set()
            return {
                "writeup_markdown": f"# Findings for {exp_id}",
                "literature": [{
                    "title": f"Finding from {exp_id}",
                    "category": "KNOWN_DEAD_END",
                    "summary": f"Persisted outcome for {exp_id}",
                }],
                "literature_links": [],
            }

        async def fake_daemon():
            await self.complete_round_benchmark("exp_0001")
            await exp1_synthesized.wait()
            self.assertTrue((self.artifact_dir("exp_0001") / "writeup.md").is_file())
            self.assertFalse((self.root / "worktrees" / "exp_0001").exists())
            self.assertEqual(self.rows("SELECT title FROM literature"), [("Finding from exp_0001",)])
            self.assertEqual(round2_research_calls, 0)

            await self.complete_round_benchmark("exp_0002")
            await exp2_synthesized.wait()
            await self.complete_round_benchmark("exp_0003")
            await self.complete_round_benchmark("exp_0004")

        result, _ = await asyncio.wait_for(
            asyncio.gather(
                self.run_workflow(
                    fake_agent, rounds=2, batch_size=2, mode="pipelined",
                    goal=options.goal, goal_from_file=options.goal_from_file,
                ),
                fake_daemon(),
            ),
            timeout=30,
        )
        self.assertEqual((result["rounds_requested"], result["rounds_completed"]), (2, 2))
        for role in ("researcher", "worker", "verifier", "synthesizer"):
            seen = [p for name, p in prompts if name == f"avgrs-{role}"]
            self.assertEqual(len(seen), 4)
            for prompt, expected in zip(seen, (first, first, second, second), strict=True):
                self.assertIn(f"Research goal: {expected}", prompt)
                self.assertNotIn(second if expected == first else first, prompt)
        for i, expected in enumerate((first, first, second, second), start=1):
            saved = self.artifact_dir(f"exp_{i:04d}") / "GOAL.md"
            self.assertEqual(saved.read_text(encoding="utf-8"), expected + "\n")
        self.assertEqual(len(result["rounds"]), 2)
        self.assertEqual(result["rounds"][0]["experiments"], {"exp_0001": "COMPLETED", "exp_0002": "COMPLETED"})
        self.assertEqual(result["rounds"][1]["experiments"], {"exp_0003": "COMPLETED", "exp_0004": "COMPLETED"})
        self.assertEqual(result["rounds"][0]["deferred"], {})
        self.assertEqual(result["rounds"][1]["deferred"], {})
        self.assertEqual(result["rounds"][0]["issues"], {})
        self.assertEqual(result["rounds"][1]["issues"], {})
        self.assertEqual(synthesis_order[:2], ["exp_0001", "exp_0002"])
        self.assertEqual(round2_research_calls, 2)
        self.assertEqual(self.rows("SELECT count(*) FROM synthesis_jobs WHERE completed_at IS NOT NULL"), [(4,)])
        for exp_id in ("exp_0001", "exp_0002", "exp_0003", "exp_0004"):
            self.assertTrue((self.artifact_dir(exp_id) / "writeup.md").is_file())
            self.assertFalse((self.root / "worktrees" / exp_id).exists())

    def _git_workspace(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root / "workspace"), *args],
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()

    def _seed_completed_experiment(self, title, *, tier=1, score=0.5, parent=None, commit_hash=None):
        args = ["propose", "--title", title, "--hypothesis", f"Hypothesis for {title}"]
        if parent is not None:
            args += ["--parent", parent]
        exp_id = self.db(*args)["exp_id"]
        fin_args = [
            "finalize", "--exp-id", exp_id, "--status", "COMPLETED",
            "--tier-reached", str(tier), "--primary-score", str(score),
        ]
        if commit_hash is not None:
            fin_args += ["--commit-hash", commit_hash]
        self.db(*fin_args)
        sources = {1: "mnist", 2: "cifar10", 3: "cifar100"}
        telemetry = {
            "experiment_id": exp_id, "status": "COMPLETED", "benchmark_mode": "real",
            "tier_reached": tier, "primary_score": score,
            "composite_score": round((tier - 1) + score, 6),
            "tiers": {
                f"tier{i}": {
                    "data_source": sources[i], "primary_score": score,
                    "pass_threshold": 0.5, "epochs_per_task": 1,
                }
                for i in range(1, tier + 1)
            },
        }
        if commit_hash is not None:
            telemetry["commit_hash"] = commit_hash
        path = self.artifact_dir(exp_id) / "telemetry.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(telemetry), encoding="utf-8")
        return exp_id

    def _seed_milestone_with_impl_failed(self, *, parent_commit=None, with_prior_art=False):
        self.db("init")
        baseline_commit = parent_commit
        parent_id = self._seed_completed_experiment(
            "Seed parent", tier=2, score=0.7, commit_hash=baseline_commit,
        )
        for index in range(1, 7):
            self._seed_completed_experiment(
                f"Completed child {index}", tier=1, score=0.4 + index * 0.01, parent=parent_id,
            )

        lit_ids = []
        if with_prior_art:
            prior = self.db(
                "add-lit", "--title", "Cited prior art",
                "--category", "RELATED_PRIOR_ART", "--summary", "Original citation",
            )["lit_id"]
            lit_ids.append(prior)

        failed = self.db(
            "propose", "--title", "Retryable implementation failure",
            "--hypothesis", "Falsifiable hypothesis preserved for retry.",
            "--parent", parent_id,
            *(["--lit-ids", ",".join(lit_ids)] if lit_ids else []),
        )["exp_id"]
        art_dir = self.artifact_dir(failed)
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "HYPOTHESIS.md").write_text(
            "# Retryable implementation failure\n\nExact existing hypothesis.", encoding="utf-8",
        )
        (art_dir / "error.log").write_text(
            "Attempt 5/5 gate=smoke_test\nNameError: missing helper\n", encoding="utf-8",
        )
        (art_dir / "writeup.md").write_text("# Old failure writeup\n", encoding="utf-8")
        (art_dir / "verification.json").write_text(
            json.dumps({"approved": False, "reason": "stale rejection"}), encoding="utf-8",
        )
        self.db(
            "finalize", "--exp-id", failed, "--status", "IMPL_FAILED",
            "--error-log-path", f"state/artifacts/experiments/{failed}/error.log",
        )
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "UPDATE experiments SET worker_attempts = 5, worker_session_id = ? WHERE exp_id = ?",
                ("old-harness:stale-session", failed),
            )
        dead_end_lit = self.db(
            "add-lit", "--title", f"{failed} implementation failure",
            "--category", "KNOWN_DEAD_END", "--summary", "Specific to this implementation: stale error",
        )["lit_id"]
        self.db("link-lit", "--exp-id", failed, "--lit-id", dead_end_lit)
        return parent_id, failed, lit_ids, dead_end_lit

    async def test_revive_failed_retries_impl_failed_directly_and_retags(self):
        baseline_head = self._git_workspace("rev-parse", "HEAD")
        candidate_file = self.root / "workspace" / "src" / "candidate.py"
        candidate_file.write_text("parent_value = 7\n", encoding="utf-8")
        self._git_workspace("add", "src/candidate.py")
        self._git_workspace("-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "Parent commit")
        parent_commit = self._git_workspace("rev-parse", "HEAD")
        self._git_workspace("update-ref", f"refs/avgrs/benchmarks/{parent_commit}", parent_commit)
        self._git_workspace("reset", "--hard", baseline_head)

        _, failed_id, prior_lits, stale_dead_end = self._seed_milestone_with_impl_failed(
            parent_commit=parent_commit, with_prior_art=True,
        )
        saved_goal = self.artifact_dir(failed_id) / "GOAL.md"
        saved_goal.write_text("Earlier research goal\n")
        researcher_roles = []
        worker_prompts = {}

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                researcher_roles.append(role)
                slot = json.loads(re.search("^Assigned slot: (.+)$", prompt, re.MULTILINE)[1])
                self.assertNotEqual(slot["strategy"], "REVIVE_FAILED")
                return self.proposal(prompt, f"New branch {role.split()[1]}")
            if agent_type == "avgrs-worker":
                exp_id = re.search(r"\[AVGRS_EXP_ID: (exp_\d+)\]", prompt)[1]
                worker_prompts[exp_id] = prompt
                wt_candidate = self.root / "worktrees" / exp_id / "src" / "candidate.py"
                if exp_id == failed_id:
                    self.assertIn("previously failed implementation (IMPL_FAILED)", prompt)
                    self.assertIn("NameError: missing helper", prompt)
                    self.assertEqual(wt_candidate.read_text(encoding="utf-8"), "parent_value = 7\n")
                    self.assertEqual(
                        (self.root / "worktrees" / exp_id / "HYPOTHESIS.md").read_text(encoding="utf-8"),
                        "# Retryable implementation failure\n\nExact existing hypothesis.",
                    )
                    wt_candidate.write_text("parent_value = 7\nvalue = 42\n", encoding="utf-8")
                    self.db("set-status", "--exp-id", exp_id, "--status", "IMPL_READY")
                else:
                    self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Verified implementation"}
            return {"writeup_markdown": f"# Final writeup for {role}", "literature": [], "literature_links": []}

        async def fake_daemon():
            pending_dir = self.heartbeat.parent / "pending"
            seen = set()
            while len(seen) < 3:
                for ticket in sorted(pending_dir.glob("exp_*.json")):
                    exp_id = ticket.stem
                    if exp_id in seen:
                        continue
                    job = json.loads(ticket.read_text(encoding="utf-8"))
                    seen.add(exp_id)
                    ticket.unlink()
                    score = 0.88 if exp_id == failed_id else 0.52
                    tier = 2 if exp_id == failed_id else 1
                    telemetry = {
                        "experiment_id": exp_id, "run_id": job["run_id"],
                        "commit_hash": job["commit_hash"], "status": "COMPLETED",
                        "benchmark_mode": "real", "tier_reached": tier, "primary_score": score,
                        "tiers": {
                            f"tier{i}": {
                                "data_source": "mnist" if i == 1 else "cifar10",
                                "primary_score": score, "pass_threshold": 0.5, "epochs_per_task": 1,
                            }
                            for i in range(1, tier + 1)
                        },
                    }
                    (self.artifact_dir(exp_id) / "telemetry.json").write_text(
                        json.dumps(telemetry), encoding="utf-8",
                    )
                    self.db(
                        "finalize", "--exp-id", exp_id, "--status", "COMPLETED",
                        "--tier-reached", str(tier), "--primary-score", str(score),
                        "--telemetry-path", f"state/artifacts/experiments/{exp_id}/telemetry.json",
                    )
                await asyncio.sleep(0.01)

        workflow, _ = await asyncio.wait_for(
            asyncio.gather(self.run_workflow(fake_agent, batch_size=3, mode="pipelined"), fake_daemon()),
            timeout=30,
        )
        self.assertEqual(len(researcher_roles), 2)
        self.assertTrue(all("REVIVE_FAILED" not in role for role in researcher_roles))
        self.assertIn(failed_id, worker_prompts)
        self.assertIn("Research goal: Earlier research goal", worker_prompts[failed_id])
        self.assertEqual(saved_goal.read_text(), "Earlier research goal\n")
        for exp_id, prompt in worker_prompts.items():
            if exp_id != failed_id:
                self.assertNotIn("Earlier research goal", prompt)
        self.assertEqual(workflow["experiments"][failed_id], "COMPLETED")
        self.assertEqual(workflow["deferred"], {})
        self.assertEqual(workflow["issues"], {})

        row = self.db("get", "--exp-id", failed_id)["experiment"]
        self.assertEqual(row["status"], "COMPLETED")
        self.assertEqual(row["tier_reached"], 2)
        self.assertEqual(row["primary_score"], 0.88)
        self.assertRegex(row["commit_hash"], r"^[0-9a-f]{40}$")
        self.assertIsNone(row["error_log_path"])

        linked_lits = [
            item[0] for item in self.rows(
                f"SELECT lit_id FROM experiment_literature WHERE exp_id='{failed_id}' ORDER BY lit_id"
            )
        ]
        self.assertEqual(linked_lits, prior_lits)
        self.assertEqual(self.rows(f"SELECT 1 FROM literature WHERE lit_id='{stale_dead_end}'"), [])

        art_dir = self.artifact_dir(failed_id)
        self.assertTrue((art_dir / "error.prev.log").is_file())
        self.assertFalse((art_dir / "error.log").exists())
        self.assertEqual((art_dir / "writeup.prev.md").read_text(encoding="utf-8"), "# Old failure writeup\n")
        self.assertIn("# Final writeup for", (art_dir / "writeup.md").read_text(encoding="utf-8"))
        self.assertTrue(json.loads((art_dir / "verification.json").read_text(encoding="utf-8"))["approved"])
        self.assertFalse((self.root / "worktrees" / failed_id).exists())
        self.assertEqual(
            self.rows(f"SELECT exp_id, previous_status, mode FROM experiment_revivals WHERE exp_id='{failed_id}'"),
            [(failed_id, "IMPL_FAILED", "direct_worker")],
        )

        from avgrs_workspace.tools import selector

        next_slots = selector.select_batch_seeds(4, workspace_root=self.root)
        self.assertNotIn("REVIVE_FAILED", [slot["strategy"] for slot in next_slots])

    async def test_pipelined_direct_retry_runs_without_waiting_for_researchers(self):
        _, failed_id, _, stale_dead_end = self._seed_milestone_with_impl_failed()
        direct_worker_started = asyncio.Event()
        researcher_roles = []

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                researcher_roles.append(role)
                if "NOVEL_ROOT" in role:
                    await asyncio.wait_for(direct_worker_started.wait(), timeout=5)
                return self.proposal(prompt, f"Pipelined branch {role.split()[1]}")
            if agent_type == "avgrs-worker":
                exp_id = re.search(r"\[AVGRS_EXP_ID: (exp_\d+)\]", prompt)[1]
                if exp_id == failed_id:
                    direct_worker_started.set()
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Verified"}
            return {"writeup_markdown": f"# Writeup {role}", "literature": [], "literature_links": []}

        async def fake_daemon():
            pending_dir = self.heartbeat.parent / "pending"
            seen = set()
            while len(seen) < 3:
                for ticket in sorted(pending_dir.glob("exp_*.json")):
                    exp_id = ticket.stem
                    if exp_id in seen:
                        continue
                    job = json.loads(ticket.read_text(encoding="utf-8"))
                    seen.add(exp_id)
                    ticket.unlink()
                    (self.artifact_dir(exp_id) / "telemetry.json").write_text(
                        json.dumps({
                            "experiment_id": exp_id, "run_id": job["run_id"],
                            "commit_hash": job["commit_hash"], "status": "COMPLETED",
                            "benchmark_mode": "real", "tier_reached": 1, "primary_score": 0.61,
                            "tiers": {"tier1": {
                                "data_source": "mnist", "primary_score": 0.61,
                                "pass_threshold": 0.5, "epochs_per_task": 1,
                            }},
                        }),
                        encoding="utf-8",
                    )
                    self.db(
                        "finalize", "--exp-id", exp_id, "--status", "COMPLETED",
                        "--tier-reached", "1", "--primary-score", "0.61",
                        "--telemetry-path", f"state/artifacts/experiments/{exp_id}/telemetry.json",
                    )
                await asyncio.sleep(0.01)

        workflow, _ = await asyncio.wait_for(
            asyncio.gather(self.run_workflow(fake_agent, batch_size=3, mode="pipelined"), fake_daemon()),
            timeout=30,
        )
        self.assertEqual(len(researcher_roles), 2)
        self.assertTrue(all("REVIVE_FAILED" not in role for role in researcher_roles))
        self.assertEqual(workflow["experiments"][failed_id], "COMPLETED")
        self.assertEqual(self.rows(f"SELECT 1 FROM literature WHERE lit_id='{stale_dead_end}'"), [])

    async def test_pipelined_direct_retry_second_failure_refreshes_tag_without_duplicates(self):
        _, failed_id, _, _ = self._seed_milestone_with_impl_failed()

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                return self.proposal(prompt, f"Sibling {role.split()[1]}")
            if agent_type == "avgrs-worker":
                exp_id = re.search(r"\[AVGRS_EXP_ID: (exp_\d+)\]", prompt)[1]
                if exp_id == failed_id:
                    err_path = self.artifact_dir(failed_id) / "error.log"
                    err_path.write_text("Second attempt failed on lint", encoding="utf-8")
                    self.db(
                        "set-status", "--exp-id", failed_id, "--status", "IMPL_FAILED",
                        "--error-log-path", f"state/artifacts/experiments/{failed_id}/error.log",
                    )
                else:
                    self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": False, "reason": "Stop sibling without daemon"}
            return {"writeup_markdown": f"# Summary {role}", "literature": [], "literature_links": []}

        workflow = await asyncio.wait_for(
            self.run_workflow(fake_agent, batch_size=2, mode="pipelined"),
            timeout=30,
        )
        self.assertEqual(workflow["experiments"][failed_id], "IMPL_FAILED")
        self.assertFalse((self.root / "worktrees" / failed_id).exists())
        self.assertTrue((self.artifact_dir(failed_id) / "writeup.md").is_file())
        rows = self.rows(
            f"SELECT title, summary FROM literature WHERE title = '{failed_id} implementation failure'"
        )
        self.assertEqual(len(rows), 1)
        self.assertIn("Second attempt failed on lint", rows[0][1])

        from avgrs_workspace.tools import selector

        next_slots = selector.select_batch_seeds(4, workspace_root=self.root)
        self.assertNotIn("REVIVE_FAILED", [slot["strategy"] for slot in next_slots])

    def test_db_reopen_for_retry_and_clear_impl_failure_tag_edge_cases(self):
        self.db("init")
        completed_id = self.db("propose", "--title", "Done exp", "--hypothesis", "Done")["exp_id"]
        self.db("finalize", "--exp-id", completed_id, "--status", "COMPLETED")
        self.assertEqual(
            self.db("reopen-for-retry", "--exp-id", completed_id),
            {"reopened": False, "exp_id": completed_id, "status": "COMPLETED"},
        )
        self.assertEqual(
            self.db("reopen-for-retry", "--exp-id", "exp_9999"),
            {"reopened": False, "exp_id": "exp_9999", "status": None},
        )
        self.assertEqual(self.rows("SELECT count(*) FROM experiment_revivals"), [(0,)])

        exp_a = self.db("propose", "--title", "Exp A", "--hypothesis", "A")["exp_id"]
        exp_b = self.db("propose", "--title", "Exp B", "--hypothesis", "B")["exp_id"]
        shared_lit = self.db(
            "add-lit", "--title", f"{exp_a} implementation failure",
            "--category", "KNOWN_DEAD_END", "--summary", "Shared dead end",
        )["lit_id"]
        unshared_lit = self.db(
            "add-lit", "--title", f"{exp_b} implementation failure",
            "--category", "KNOWN_DEAD_END", "--summary", "Unshared dead end",
        )["lit_id"]
        self.db("link-lit", "--exp-id", exp_a, "--lit-id", shared_lit)
        self.db("link-lit", "--exp-id", exp_b, "--lit-id", shared_lit)
        self.db("link-lit", "--exp-id", exp_b, "--lit-id", unshared_lit)

        res_a = self.db("clear-impl-failure-tag", "--exp-id", exp_a)
        self.assertEqual(res_a["removed_links"], [shared_lit])
        self.assertEqual(res_a["deleted_literature"], [])
        self.assertEqual(self.rows(f"SELECT 1 FROM literature WHERE lit_id='{shared_lit}'"), [(1,)])

        res_b = self.db("clear-impl-failure-tag", "--exp-id", exp_b)
        self.assertEqual(res_b["removed_links"], [unshared_lit])
        self.assertEqual(res_b["deleted_literature"], [unshared_lit])
        self.assertEqual(self.rows(f"SELECT 1 FROM literature WHERE lit_id='{unshared_lit}'"), [])

    async def test_resume_only_does_not_fill_spare_slots(self):
        result = await self.run_workflow(None, resume_only=True)
        self.assertEqual(result, {"experiments": {}, "deferred": {}, "issues": {}})
        self.assertEqual(self.agent_calls, [])

    async def test_retired_mode_is_rejected_before_startup(self):
        with self.assertRaisesRegex(ValueError, "pipelined"):
            await self.run_workflow(None, mode="staged")
        self.assertFalse(self.db_path.exists())

    async def test_empty_synthesis_queue(self):
        async def fake_agent(type_name, role, prompt):
            raise AssertionError("No job should invoke an agent")

        result = await self.run_workflow(fake_agent, synthesis_only=True)
        self.assertEqual(result, {"experiments": {}, "deferred": {}, "issues": {}})


if __name__ == "__main__":
    unittest.main()
