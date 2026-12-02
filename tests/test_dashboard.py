"""Check the dashboard snapshot and the HTTP routes that serve its browser client."""

import io
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "avgrs_workspace"))
from tools import dashboard, db_cli
from tools.research_batch import RunStatus


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = dashboard.load_config(self.root)
        self.paths = self.config["paths"]
        self.now = 1_800_000_000

    def snapshot(self):
        return dashboard.snapshot(self.config, self.now)

    def write_json(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def experiments(self, records):
        db = self.paths["db_path"]
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript(db_cli.SCHEMA_SQL)
            conn.executemany(
                """INSERT INTO experiments
                   (exp_id, title, hypothesis, status, created_at, updated_at)
                   VALUES (?, 'Title', 'private hypothesis', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                records,
            )

    def test_empty_workspace_is_read_only(self):
        view = self.snapshot()
        self.assertEqual(view["database"]["health"], "missing")
        self.assertEqual(view["daemon"]["health"], "missing")
        self.assertEqual(view["workflows"]["runs"], [])
        self.assertEqual(view["literature"], {"total": 0, "by_category": {}, "items": []})
        self.assertFalse(self.paths["state_dir"].exists())

    def test_pending_directory_includes_running_ticket(self):
        self.experiments([("exp_0001", "RUNNING"), ("exp_0002", "QUEUED")])
        for exp_id in ("exp_0001", "exp_0002"):
            self.write_json(self.paths["queue_pending_dir"] / f"{exp_id}.json",
                            {"exp_id": exp_id, "submitted_at": self.now - 27})
        queue = self.snapshot()["queue"]
        self.assertEqual(queue["waiting"], 1)
        self.assertEqual(queue["oldest_wait_sec"], 27)
        self.assertEqual([entry["exp_id"] for entry in queue["running"]], ["exp_0001"])
        self.assertEqual(queue["health"], "ready")

    def test_malformed_ticket_preserves_count_and_marks_wait_unknown(self):
        self.experiments([("exp_0002", "QUEUED")])
        self.write_json(self.paths["queue_pending_dir"] / "exp_0002.json", [])
        queue = self.snapshot()["queue"]
        self.assertEqual(queue["waiting"], 1)
        self.assertEqual(queue["health"], "inconsistent")
        self.assertIsNone(queue["oldest_wait_sec"])

    def test_unreadable_database_leaves_daemon_health_available(self):
        self.write_json(self.paths["heartbeat_path"], {"epoch": self.now - 180})
        self.paths["db_path"].write_bytes(b"bad database")
        view = self.snapshot()
        self.assertEqual(view["database"]["health"], "unavailable")
        self.assertIsNone(view["queue"]["waiting"])
        self.assertEqual(view["daemon"]["health"], "stale")

    def test_workflow_survives_a_damaged_neighbor_and_ages_to_stale(self):
        with patch("tools.research_batch.time.time", return_value=self.now - 130):
            run = RunStatus(self.paths["state_dir"], "codex", "pipelined", self.fail)
            run.select([{"slot_index": 1, "strategy": "ROOT"}])
            run.branch(1, "researching")
        self.write_json(run.path.with_name("a" * 32 + ".json"), [])
        workflows = self.snapshot()["workflows"]
        self.assertEqual(workflows["health"], "partial")
        self.assertEqual(len(workflows["runs"]), 1)
        saved = workflows["runs"][0]
        self.assertEqual(saved["mode"], "pipelined")
        self.assertEqual(saved["state"], "stale")
        self.assertEqual(saved["branches"][0]["stage"], "researching")
        self.assertFalse(saved["branches"][0]["exp_id"])
        with patch("tools.research_batch.time.time", return_value=self.now):
            run.branch(1, "benchmark_deferred", "exp_0001")
            run.finish("deferred")
        saved = self.snapshot()["workflows"]["runs"][0]
        self.assertEqual(saved["state"], "deferred")
        self.assertEqual(saved["branches"][0]["exp_id"], "exp_0001")

    def test_browser_routes_serve_assets_and_snapshot(self):
        # Exercise BaseHTTPRequestHandler's request parser and response encoder without a listener.
        with patch.object(dashboard, "ThreadingHTTPServer", side_effect=lambda address, handler: handler):
            handler = dashboard.make_server(self.config, 0)

        class RequestStream:
            def __init__(self, route, host):
                self.input = io.BytesIO(f"GET {route} HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
                self.output = io.BytesIO()

            def makefile(self, mode, *_args):
                return self.input

            def sendall(self, data):
                return self.output.write(data)

            def settimeout(self, _timeout):
                pass

        def request(route, host="localhost:9999"):
            stream = RequestStream(route, host)
            handler(stream, ("127.0.0.1", 1234), SimpleNamespace())
            return stream.output.getvalue().split(b"\r\n\r\n", 1)

        for route in dashboard.ASSETS:
            with self.subTest(route=route):
                headers, body = request(route)
                self.assertIn(b"200 OK", headers)
                self.assertTrue(body)
        headers, body = request("/api/snapshot")
        self.assertIn(b"application/json", headers)
        self.assertEqual(json.loads(body)["database"]["health"], "missing")
        headers, tel_body = request("/api/telemetry")
        self.assertIn(b"application/json", headers)
        self.assertEqual(json.loads(tel_body)["database"]["health"], "missing")
        self.assertIn(b"404", request("/unknown")[0])
        self.assertIn(b"403", request("/", "remote.example")[0])

    def test_telemetry_empty_workspace_is_read_only(self):
        view = dashboard.telemetry_snapshot(self.config, self.now)
        self.assertEqual(view["database"]["health"], "missing")
        self.assertEqual(view["experiments"], [])
        self.assertEqual(view["edges"], [])
        self.assertEqual(view["events"], [])
        self.assertEqual(view["worktrees"]["active_count"], 0)
        self.assertFalse(self.paths["state_dir"].exists())

    def test_telemetry_rich_workspace_and_route(self):
        db = self.paths["db_path"]
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript(db_cli.SCHEMA_SQL)
            conn.execute(
                """INSERT INTO experiments
                   (exp_id, title, hypothesis, status, worker_attempts, tier_reached,
                    primary_score, wall_clock_sec, peak_vram_mb, commit_hash, telemetry_path,
                    created_at, updated_at)
                   VALUES ('exp_0001', 'Online EWC', 'private hypothesis', 'COMPLETED', 1, 2,
                           0.7421, 18.5, 412.0, 'deadbeef1234', 'state/artifacts/experiments/exp_0001/telemetry.json',
                           CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
            )
            conn.execute(
                """INSERT INTO experiments
                   (exp_id, title, hypothesis, status, worker_attempts, tier_reached,
                    commit_hash, created_at, updated_at)
                   VALUES ('exp_0002', 'Replay Pivot', 'private hypothesis', 'FAILED', 2, 0,
                           'feedface5678', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
            )
            conn.execute(
                """INSERT INTO edges (src_exp_id, dst_exp_id, relation, rationale, created_at)
                   VALUES ('exp_0001', 'exp_0002', 'PIVOTS_FROM', 'Try replay', CURRENT_TIMESTAMP)"""
            )
            conn.execute(
                """INSERT INTO literature (lit_id, title, category, summary, source_ref, created_at)
                   VALUES ('lit_0001', 'EWC Baseline Paper', 'KNOWN_BASELINE', 'Fisher penalty summary',
                           'arXiv:1612.00796', CURRENT_TIMESTAMP)"""
            )
            conn.execute(
                """INSERT INTO experiment_literature (exp_id, lit_id) VALUES ('exp_0001', 'lit_0001')"""
            )
            conn.execute(
                """INSERT INTO synthesis_jobs (run_id, exp_id, commit_hash, created_at, available_at, completed_at)
                   VALUES ('run_01', 'exp_0001', 'deadbeef1234', ?, ?, ?)""",
                (self.now - 30, self.now - 30, self.now - 5),
            )

        exp1_dir = self.paths["experiments_artifacts_dir"] / "exp_0001"
        exp1_dir.mkdir(parents=True, exist_ok=True)
        (exp1_dir / "HYPOTHESIS.md").write_text("# Hyp\n", encoding="utf-8")
        (exp1_dir / "writeup.md").write_text("# Done\n", encoding="utf-8")
        (exp1_dir / "candidate.diff").write_text(
            "--- a/src/candidate.py\n+++ b/src/candidate.py\n@@ -1 +1 @@\n-old\n+new1\n+new2\n",
            encoding="utf-8",
        )
        self.write_json(
            exp1_dir / "telemetry.json",
            {
                "experiment_id": "exp_0001",
                "commit_hash": "deadbeef1234",
                "benchmark_mode": "real",
                "status": "COMPLETED",
                "tier_reached": 2,
                "primary_score": 0.7421,
                "wall_clock_sec": 18.5,
                "peak_vram_mb": 412.0,
                "tiers": {
                    "tier1": {
                        "name": "Split-MNIST",
                        "data_source": "mnist",
                        "passed": True,
                        "pass_threshold": 0.65,
                        "epochs_per_task": 2,
                        "avg_accuracy": 0.89,
                        "bwt": -0.04,
                        "forgetting": 0.05,
                        "primary_score": 0.8678,
                        "avg_step_ms": 4.2,
                        "duration_sec": 6.1,
                        "train_loss_curve": [1.8, 0.9, 0.4],
                        "eval_loss_curve": [1.5, 0.8, 0.5],
                        "task_accuracy_matrix": [[0.96, 0.0], [0.85, 0.93]],
                    },
                    "tier2": {
                        "name": "Split-CIFAR10",
                        "data_source": "cifar10",
                        "passed": True,
                        "pass_threshold": 0.50,
                        "epochs_per_task": 2,
                        "avg_accuracy": 0.78,
                        "bwt": -0.06,
                        "forgetting": 0.097,
                        "primary_score": 0.7421,
                        "avg_step_ms": 8.4,
                        "duration_sec": 12.4,
                        "train_loss_curve": [2.2, 1.4, 0.8],
                        "eval_loss_curve": [2.1, 1.5, 0.9],
                        "task_accuracy_matrix": [[0.84, 0.0], [0.73, 0.83]],
                    },
                },
            },
        )
        exp2_dir = self.paths["experiments_artifacts_dir"] / "exp_0002"
        exp2_dir.mkdir(parents=True, exist_ok=True)
        (exp2_dir / "error.log").write_text("Verification failed: Candidate diff is empty\n", encoding="utf-8")

        (self.paths["worktrees_dir"] / "exp_0002").mkdir(parents=True, exist_ok=True)
        self.write_json(self.paths["queue_done_dir"] / "exp_0001.json", {"exp_id": "exp_0001"})
        self.write_json(self.paths["heartbeat_path"], {"epoch": self.now - 3})
        with patch("tools.research_batch.time.time", return_value=self.now - 10):
            run = RunStatus(self.paths["state_dir"], "antigravity", "pipelined", self.fail)
            run.select([{"slot_index": 1, "strategy": "COLD_START"}])
            run.branch(1, "finished", "exp_0001")
            run.finish("finished")

        view = dashboard.telemetry_snapshot(self.config, self.now)
        raw_json = json.dumps(view, allow_nan=False)
        self.assertNotIn("private hypothesis", raw_json)
        self.assertEqual(view["database"]["best_exp_id"], "exp_0001")
        self.assertAlmostEqual(view["database"]["best_score"], 0.7421)
        self.assertEqual(view["database"]["total_gate_failures"], 3)
        self.assertEqual(view["worktrees"]["ids"], ["exp_0002"])
        self.assertEqual(view["queue"]["done_count"], 1)
        self.assertEqual(view["edges"][0]["relation"], "PIVOTS_FROM")
        lit_item = view["literature"]["items"][0]
        self.assertEqual(lit_item["linked_count"], 1)
        self.assertEqual(lit_item["linked_exp_ids"], ["exp_0001"])
        self.assertEqual(lit_item["summary"], "Fisher penalty summary")
        self.assertEqual(lit_item["source_ref"], "arXiv:1612.00796")
        self.assertEqual(view["synthesis"]["completed"], 1)
        self.assertTrue(any(ev["kind"] == "EDGE" for ev in view["events"]))
        self.assertTrue(any(ev["kind"] == "LIT" and ev["ref"] == "lit_0001" for ev in view["events"]))

        overview_view = self.snapshot()
        self.assertEqual(overview_view["literature"]["total"], 1)
        self.assertEqual(overview_view["literature"]["items"][0]["summary"], "Fisher penalty summary")
        self.assertEqual(overview_view["literature"]["items"][0]["linked_exp_ids"], ["exp_0001"])

        by_id = {row["exp_id"]: row for row in view["experiments"]}
        self.assertEqual(by_id["exp_0001"]["artifacts"]["diff_added"], 2)
        self.assertEqual(by_id["exp_0001"]["artifacts"]["diff_removed"], 1)
        self.assertEqual(by_id["exp_0001"]["telemetry"]["tiers"]["tier2"]["name"], "Split-CIFAR10")
        self.assertEqual(by_id["exp_0002"]["artifacts"]["error_summary"], "Verification failed: Candidate diff is empty")

    def test_telemetry_ignores_symlink_artifacts_and_corrupt_json(self):
        self.experiments([("exp_0001", "COMPLETED")])
        outside = self.root / "outside_secret.txt"
        outside.write_text("secret data", encoding="utf-8")
        exp1_dir = self.paths["experiments_artifacts_dir"] / "exp_0001"
        exp1_dir.mkdir(parents=True, exist_ok=True)
        (exp1_dir / "HYPOTHESIS.md").symlink_to(outside)
        (exp1_dir / "telemetry.json").write_text("{not valid json", encoding="utf-8")

        view = dashboard.telemetry_snapshot(self.config, self.now)
        exp1 = view["experiments"][0]
        self.assertFalse(exp1["artifacts"]["has_hypothesis"])
        self.assertIsNone(exp1["telemetry"])

    def test_telemetry_html_csp_compliance(self):
        asset_dir = Path(dashboard.__file__).with_name("dashboard")
        for html_name in ("index.html", "telemetry.html"):
            html_text = (asset_dir / html_name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"<style\b", html_text, re.IGNORECASE))
            self.assertIsNone(re.search(r"\sstyle\s*=", html_text, re.IGNORECASE))
            inline_scripts = [
                match.group(1).strip()
                for match in re.finditer(r"<script\b[^>]*>(.*?)</script>", html_text, re.IGNORECASE | re.DOTALL)
            ]
            self.assertTrue(all(body == "" for body in inline_scripts))
        for js_name in ("dashboard.js", "telemetry.js"):
            js_text = (asset_dir / js_name).read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", js_text)
