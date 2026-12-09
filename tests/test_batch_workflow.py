"""Exercise the saved workflow with Antigravity primitives and a mocked GPU daemon."""

import ast
import asyncio
from contextlib import chdir, closing, redirect_stdout
import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "avgrs_workspace" / "tools"


class BatchWorkflowTests(unittest.IsolatedAsyncioTestCase):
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

        async def agent(prompt, *, type_name, role, model, schema):
            self.agent_calls.append(type_name)
            self.agent_call_models.append((type_name, model))
            return await fake_agent(type_name, role, prompt)

        runtime = {
            "args": {"require_daemon": True, "poll_sec": 0.01, **options},
            "phase": self.phases.append,
            "log": self.logs.append,
            "parallel": parallel,
            "agent": agent,
        }
        script = self.tools / "batch_workflow.py"
        compiled = compile(script.read_text(encoding="utf-8"), str(script), "exec",
                           flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        output = io.StringIO()
        with chdir(self.root), redirect_stdout(output):
            await eval(compiled, runtime)
        return json.loads(output.getvalue())

    def proposal(self, prompt, title, *, new_literature=None, literature_links=None):
        slot = json.loads(re.search("^Assigned slot: (.+)$", prompt, re.MULTILINE)[1])
        return {
            "title": title,
            "hypothesis": "A falsifiable continual learning hypothesis.",
            "hypothesis_markdown": f"# {title}\n\nImplementation details.",
            "parent_exp_id": slot["primary_exp_id"],
            "secondary_parent_exp_id": slot["secondary_exp_id"],
            "relation": slot["relation"],
            "rationale": "Assigned research direction",
            "lit_ids": [],
            "new_literature": [] if new_literature is None else new_literature,
            "literature_links": [] if literature_links is None else literature_links,
            "mechanism_tags": [],
        }

    def finish_worker(self, prompt, status):
        exp_id = re.match(r"\[AVGRS_EXP_ID: (exp_\d+)\]", prompt)[1]
        self.assertIn("read src/interface.py, tests/smoke_test.py, src/candidate.py, and HYPOTHESIS.md in that order",
                      prompt)
        candidate_path = self.root / "worktrees" / exp_id / "src" / "candidate.py"
        candidate_path.write_text("value = 42\n", encoding="utf-8")
        self.db("set-status", "--exp-id", exp_id, "--status", status)
        return exp_id

    async def test_sibling_failures_and_duplicates_leave_verified_branch_running(self):
        titles = {
            1: "Bounded memory replay",
            3: "bounded MEMORY replay",
            4: "Gradient projection",
            5: "Knowledge distillation",
        }

        async def fake_agent(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                self.assertEqual(self.rows("SELECT exp_id FROM experiments"), [])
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

    async def run_rounds(self, mode, *, hold_round=None, release_lease=False):
        research_count = 0

        async def fake_agent(agent_type, role, prompt):
            nonlocal research_count
            if agent_type == "avgrs-researcher":
                research_count += 1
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
            self.run_workflow(fake_agent, rounds=5, mode=mode, batch_size=1,
                              poll_timeout_sec=0.5 if hold_round and not release_lease else 10),
            fake_daemon(),
        ), 45)
        self.assertEqual(research_count, len(result["rounds"]))
        return result

    async def test_five_staged_rounds_share_results(self):
        await self.assert_five_rounds("staged")

    async def test_five_pipelined_rounds_wait_for_a_leased_job(self):
        await self.assert_five_rounds("pipelined", hold_round=1, release_lease=True)

    async def assert_five_rounds(self, mode, **options):
        result = await self.run_rounds(mode, **options)
        self.assertEqual((result["rounds_requested"], result["rounds_completed"]), (5, 5))
        rounds = result["rounds"]
        self.assertEqual([entry["round"] for entry in rounds], [1, 2, 3, 4, 5])
        self.assertEqual(len({entry["batch_id"] for entry in rounds}), 5)
        for entry in rounds:
            self.assertEqual(entry["experiments"], {f"exp_{entry['round']:04d}": "COMPLETED"})
            self.assertEqual(entry["deferred"], {})
        self.assertEqual(self.rows("SELECT count(*) FROM synthesis_jobs WHERE completed_at IS NOT NULL"), [(5,)])

    async def test_pending_synthesis_stops_rounds_and_preserves_completed_results(self):
        result = await self.run_rounds("staged", hold_round=2)
        self.assertEqual((result["rounds_requested"], result["rounds_completed"]), (5, 1))
        self.assertEqual(len(result["rounds"]), 2)
        self.assertEqual(result["rounds"][0]["deferred"], {})
        self.assertIn("Timed out waiting for synthesis", result["rounds"][1]["deferred"]["exp_0002"])
        self.assertTrue((self.root / "worktrees" / "exp_0002").is_dir())
        self.assertEqual(self.rows("SELECT exp_id FROM synthesis_jobs WHERE completed_at IS NULL"), [("exp_0002",)])

    async def test_legacy_round_count_rejects_non_integer_or_non_positive_values(self):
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
            "Preflight", "Select Seeds", "Research & Propose (Parallel)", "Implement (Workers)",
            "Verify & Queue", "Await Host GPU Daemon", "Synthesize & Cleanup",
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

            async def start_thread(self, instructions, model, *, researcher=False, worker=False):
                thread = str(len(threads) + 1)
                threads.append(thread)
                return thread

            async def run_turn(self, thread, prompt, schema, effort):
                fields = schema["properties"]
                if "hypothesis_markdown" in fields:
                    test.assertLess(prompt.index("Baseline file snapshots:"), prompt.index("Assigned slot:"))
                    return test.proposal(prompt, "Bounded replay")
                if "files" in fields:
                    iteration = len(reviewed_commits) + 1
                    files = [{"path": "src/candidate.py", "content": f"value = {iteration}\n"}]
                    if iteration > 1:
                        test.assertNotIn("# fixed learner API", prompt)
                        test.assertNotIn("Hypothesis snapshot:", prompt)
                        test.assertIn(f"Mock rejection {iteration - 1}", prompt)
                    else:
                        test.assertIn("# fixed learner API", prompt)
                        test.assertIn("value = 0", prompt)
                        files.append({"path": "src/helper.py", "content": "scale = 2\n"})
                    return {"summary": "Use replay", "files": files}
                if "approved" in fields:
                    iteration = len(reviewed_commits) + 1
                    test.assertIn(f"+value = {iteration}", prompt)
                    if iteration == 1:
                        test.assertIn("HYPOTHESIS.md", prompt)
                        test.assertIn("baseline/interface.py", prompt)
                    else:
                        test.assertNotIn("HYPOTHESIS.md", prompt)
                        test.assertNotIn("baseline/interface.py", prompt)
                        test.assertIn("Revised diff snapshot:", prompt)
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

    async def test_detached_antigravity_result_is_synthesized_once_by_codex(self):
        from avgrs_workspace.tools import codex_workflow as codex
        from hidden_benchmark import daemon
        from tools.token_stats import current_recorder, snapshot

        async def submit(agent_type, role, prompt):
            if agent_type == "avgrs-researcher":
                return self.proposal(prompt, "Test the durable handoff")
            if agent_type == "avgrs-worker":
                self.finish_worker(prompt, "IMPL_READY")
                return "Done"
            if agent_type == "avgrs-verifier":
                return {"approved": True, "reason": "Ready to run"}
            self.fail(f"Unexpected role in detached batch: {role}")

        submitted = await self.run_workflow(submit, batch_size=1, mode="pipelined", detach_benchmark=True)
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
        from avgrs_workspace.tools.research_batch import ResearchBatch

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
        from avgrs_workspace.tools.research_batch import PROPOSAL_SCHEMA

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
        from avgrs_workspace.tools.research_batch import ResearchBatch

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
                registered = batch.register([(slot, {**base_proposal, "new_literature": bad_lit})], literature)
                self.assertEqual(registered, [])
                self.assertEqual(literature, {})
        self.assertEqual(self.rows("SELECT * FROM literature"), [])
        self.assertEqual(self.rows("SELECT * FROM experiments"), [])


if __name__ == "__main__":
    unittest.main()
