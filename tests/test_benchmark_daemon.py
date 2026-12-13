"""Dependency-light tests for host benchmark mode and score projection."""

from __future__ import annotations

import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from avgrs_workspace.tools import db_cli, submit_benchmark
from hidden_benchmark import daemon
from tests.benchmark_payload import runtime_provenance


class BenchmarkDaemonModeTests(unittest.TestCase):
    def test_invalid_startup_does_not_advertise_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            dataset_file = root / "dataset-file"
            dataset_file.touch()

            for options, reason in (
                ({}, "require --data-dir"),
                ({"data_dir": root / "missing"}, "Cannot resolve"),
                ({"data_dir": dataset_file}, "must be a directory"),
                ({"data_dir": workspace}, "separate from"),
                ({"data_dir": root}, "separate from"),
                ({"data_dir": root, "synthetic": True}, "Choose either"),
            ):
                with self.subTest(options=options), self.assertRaisesRegex(daemon.BenchmarkModeError, reason):
                    daemon.run_once(workspace, **options)
            self.assertFalse((workspace / "state").exists())

    def test_synthetic_outcomes_leave_diagnostic_tiers_out_of_sqlite(self) -> None:
        for runner_status in ("COMPLETED", "ABORTED", "FAILED"):
            with self.subTest(runner_status=runner_status):
                telemetry, row, cmd = self._process_mocked_ticket(
                    synthetic=True, runner_status=runner_status, reported_mode="synthetic",
                )
                self.assertIn("--synthetic", cmd)
                self.assertNotIn("--data-dir", cmd)
                self.assertNotIn("--mount", cmd)
                self.assertEqual(telemetry["status"], runner_status)
                self.assertEqual(telemetry["tiers"]["tier1"]["primary_score"], 0.6)
                self.assertEqual(row, ("FAILED" if runner_status == "FAILED" else "SYNTHETIC", 0, None))

    def test_real_mode_rejects_unlabeled_or_synthetic_telemetry(self) -> None:
        for reported_mode, reported_source in ((None, "mnist"), ("synthetic", "synthetic"), ("real", "synthetic")):
            with self.subTest(reported_mode=reported_mode, reported_source=reported_source):
                telemetry, row, cmd = self._process_mocked_ticket(
                    synthetic=False, runner_status="COMPLETED", reported_mode=reported_mode,
                    reported_source=reported_source,
                )
                self.assertEqual(cmd[cmd.index("--data-dir") + 1], "/data")
                self.assertEqual(telemetry["benchmark_mode"], "real")
                self.assertIn("Benchmark telemetry", telemetry["abort_reason"])
                self.assertEqual(row, ("FAILED", 0, None))

    def test_real_mode_projects_verified_score_and_mounts_data_read_only(self) -> None:
        telemetry, row, cmd = self._process_mocked_ticket(
            synthetic=False, runner_status="COMPLETED", reported_mode="real", reported_source="mnist",
        )
        mount = next(csv.reader([cmd[cmd.index("--mount") + 1]]))
        self.assertEqual(mount[0], "type=bind")
        self.assertEqual(Path(mount[1].removeprefix("source=")).name, "local,data")
        self.assertEqual(mount[2:], ["target=/data", "readonly"])
        self.assertEqual(telemetry["tiers"]["tier1"]["pass_threshold"], 0.55)
        self.assertEqual(row, ("COMPLETED", 1, 0.6))

    def test_failed_real_run_preserves_diagnostics_without_projecting_partial_score(self) -> None:
        telemetry, row, _ = self._process_mocked_ticket(
            synthetic=False, runner_status="FAILED", reported_mode="real", reported_source="mnist",
        )
        self.assertEqual(telemetry["abort_reason"], "CIFAR-10 unavailable")
        self.assertEqual(telemetry["tiers"]["tier1"]["primary_score"], 0.6)
        self.assertEqual(row, ("FAILED", 1, None))

    def test_rejects_results_from_another_commit(self) -> None:
        telemetry, row, _ = self._process_mocked_ticket(
            synthetic=False, runner_status="COMPLETED", reported_mode="real", reported_source="mnist",
            reported_commit="b" * 40,
        )
        self.assertIn("identity does not match", telemetry["abort_reason"])
        self.assertEqual(row, ("FAILED", 0, None))

    def test_legacy_ticket_fails_with_resubmission_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            pending = ws / "state" / "queue" / "pending"
            pending.mkdir(parents=True)
            (pending / "exp_old.json").write_text(json.dumps({
                "exp_id": "exp_old", "commit_hash": "a" * 40, "candidate_path": "src/candidate.py",
            }))
            with patch.object(daemon.subprocess, "run") as run:
                [result] = daemon.run_once(ws, synthetic=True)
            run.assert_not_called()
            self.assertEqual(result["status"], "FAILED")
            self.assertIn("resubmit", result["abort_reason"])
            self.assertTrue((pending.parent / "done" / "exp_old.json").is_file())

    def test_approved_source_survives_edits_and_deleted_helper_until_gpu_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            repo = workspace / "workspace"
            (repo / "src" / "helpers").mkdir(parents=True)
            (repo / "src" / "interface.py").touch()
            (repo / "src" / "candidate.py").write_bytes(b"from src.helpers.weight import WEIGHT\n")
            (repo / "src" / "helpers" / "weight.py").write_bytes(b"WEIGHT = 42\n")
            def git(*args: str) -> str:
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

            git("init", "-q")
            git("add", "src")
            git("-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "Review this version")
            commit = git("rev-parse", "HEAD")
            exp_id = "exp_pin"
            db_path = workspace / "state" / "state.db"
            db_path.parent.mkdir()
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.executescript(db_cli.SCHEMA_SQL)
                conn.execute("""INSERT INTO experiments (exp_id, title, hypothesis, status, created_at, updated_at, commit_hash)
                                VALUES (?, 'Review', 'Pin whole source', 'IMPL_READY', 'now', 'now', ?)""", (exp_id, commit))
            artifacts = workspace / "state" / "artifacts" / "experiments" / exp_id
            artifacts.mkdir(parents=True)
            decision = {"exp_id": exp_id, "approved": True, "commit_hash": commit, "source_entry": "src/candidate.py"}
            (artifacts / "verification.json").write_text(json.dumps(decision))
            (artifacts / "candidate.diff").write_text(git("show", "--format=", commit, "--", "src") + "\n")
            daemon.write_heartbeat(workspace)
            submitted = json.loads(subprocess.check_output([
                sys.executable, submit_benchmark.__file__, "--workspace", str(workspace),
                "--exp-id", exp_id, "--approved-commit", commit,
            ]))
            self.assertTrue(submitted["ok"])
            (repo / "src" / "candidate.py").write_text("raise RuntimeError('wrong revision')")
            (repo / "src" / "helpers" / "weight.py").unlink()
            git("-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qam", "Later changes")

            mounted = []
            orig_run = subprocess.run
            def run(cmd, **kwargs):
                if cmd[0] != "docker":
                    return orig_run(cmd, **kwargs)
                mount = next(arg for arg in cmd if arg.endswith(":/candidate:ro"))
                source = Path(mount.removesuffix(":/candidate:ro"))
                mounted.append(source)
                self.assertEqual((source / "candidate.py").read_bytes(), b"from src.helpers.weight import WEIGHT\n")
                self.assertEqual((source / "helpers" / "weight.py").read_bytes(), b"WEIGHT = 42\n")
                payload = {"experiment_id": exp_id, "commit_hash": commit, "benchmark_mode": "synthetic",
                           "status": "COMPLETED", "tier_reached": 1,
                           "tiers": {"tier1": {"data_source": "synthetic", "pass_threshold": 0.2, "epochs_per_task": 1}}}
                payload["provenance"] = runtime_provenance(cmd)
                (artifacts / "telemetry.json").write_text(json.dumps(payload))
                return subprocess.CompletedProcess(cmd, 0)

            with patch.object(daemon.subprocess, "run", side_effect=run):
                [result] = daemon.run_once(workspace, synthetic=True)
            self.assertEqual(result["status"], "COMPLETED", result.get("abort_reason"))
            self.assertEqual(result["approval_mode"], "verifier")
            self.assertEqual(len(mounted), 1)
            self.assertFalse(mounted[0].exists())

    def test_review_of_another_entry_cannot_authorize_a_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = {"exp_id": "exp_1", "approval_mode": "verifier", "source_version": 2,
                   "source_entry": "src/candidate.py", "commit_hash": "a" * 40}
            verdict = {**job, "source_entry": "src/other.py", "approved": True}
            (root / "verification.json").write_text(json.dumps(verdict))
            with self.assertRaisesRegex(ValueError, "approval does not match"):
                daemon._stage_source(job, root / "repo", root / "snapshot", root)

    def _process_mocked_ticket(
        self, *, synthetic: bool, runner_status: str, reported_mode: str | None,
        reported_source: str = "synthetic", reported_commit: str = "a" * 40,
    ) -> tuple[dict, tuple, list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            data_dir = root / "local,data"
            data_dir.mkdir()
            pending = workspace / "state" / "queue" / "pending"
            pending.mkdir(parents=True)
            (pending / "exp_test.json").write_text(
                json.dumps({"exp_id": "exp_test", "commit_hash": "a" * 40, "source_version": 2,
                            "approval_mode": "verifier", "source_entry": "src/candidate.py"}), encoding="utf-8",
            )
            db_path = workspace / "state" / "state.db"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.executescript(db_cli.SCHEMA_SQL)
                conn.execute("""INSERT INTO experiments (exp_id, title, hypothesis, status, created_at, updated_at, commit_hash)
                                VALUES ('exp_test', 'Test', 'Test benchmark mode', 'QUEUED', 'now', 'now', ?)""", ("a" * 40,))
            telemetry_path = workspace / "state" / "artifacts" / "experiments" / "exp_test" / "telemetry.json"
            payload = {
                "experiment_id": "exp_test",
                "commit_hash": reported_commit,
                "status": runner_status,
                "abort_reason": "CIFAR-10 unavailable" if runner_status == "FAILED" and not synthetic else None,
                "tier_reached": 1,
                "primary_score": None if synthetic else 0.6,
                "tiers": {"tier1": {
                    "data_source": reported_source,
                    "pass_threshold": 0.2 if synthetic else 0.55,
                    "epochs_per_task": 1 if synthetic else 2,
                    "primary_score": 0.6,
                }},
            }
            if reported_mode is not None:
                payload["benchmark_mode"] = reported_mode

            def fake_docker(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                payload["provenance"] = runtime_provenance(cmd)
                telemetry_path.write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 1 if runner_status == "FAILED" else 0)

            def stage(job, repo, snapshot, artifact):
                (snapshot / "interface.py").touch()
                (snapshot / "candidate.py").touch()
                return snapshot / "candidate.py"

            with (patch.object(daemon, "_stage_source", side_effect=stage),
                  patch.object(daemon.subprocess, "run", side_effect=fake_docker) as run):
                [telemetry] = daemon.run_once(workspace, data_dir=None if synthetic else data_dir, synthetic=synthetic)
                cmd = run.call_args.args[0]
            with closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute("SELECT status, tier_reached, primary_score FROM experiments").fetchone()
            self.assertEqual(json.loads(telemetry_path.read_text(encoding="utf-8")), telemetry)
            self.assertTrue((workspace / "state" / "queue" / "done" / "exp_test.json").is_file())
            return telemetry, row, cmd
