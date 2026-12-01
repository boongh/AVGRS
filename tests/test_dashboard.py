"""Check the dashboard snapshot and the HTTP routes that serve its browser client."""

import io
import json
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
        self.assertIn(b"404", request("/unknown")[0])
        self.assertIn(b"403", request("/", "remote.example")[0])
