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
        self.assertEqual(view["literature"], {"total": 0, "by_category": {}, "items": [], "edges": []})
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

    def test_large_recovery_queue_keeps_new_tickets_and_results_visible(self):
        waiting = [f"exp_{i:04d}" for i in range(1, 80)]
        self.experiments([(exp_id, "QUEUED") for exp_id in waiting] + [("exp_0000", "COMPLETED")])
        pending = self.paths["queue_pending_dir"]
        for i, exp_id in enumerate(waiting):
            directory = pending if i == 0 else pending.parent / "recovery"
            self.write_json(directory / f"{exp_id}.json", {"exp_id": exp_id, "submitted_at": self.now - i})
        view = dashboard.telemetry_snapshot(self.config, self.now)
        queue = view["queue"]
        self.assertEqual(queue["health"], "ready")
        self.assertEqual(queue["waiting"], 79)
        self.assertEqual(queue["low_priority_waiting"], 78)
        self.assertEqual(queue["pending_tickets"][0]["exp_id"], "exp_0001")
        self.assertEqual(queue["pending_tickets"][1]["exp_id"], "exp_0079")
        self.assertIn("exp_0000", {e["exp_id"] for e in view["experiments"]})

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
            run.data["evidence_failures"] = ["DIFF_SIZE_EXCEEDED exp_0123/candidate.diff"]
            run.branch(1, "researching")
        self.write_json(run.path.with_name("a" * 32 + ".json"), [])
        workflows = self.snapshot()["workflows"]
        self.assertEqual(workflows["health"], "partial")
        self.assertEqual(len(workflows["runs"]), 1)
        saved = workflows["runs"][0]
        self.assertEqual(saved["evidence_failures"], run.data["evidence_failures"])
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
        self.assertEqual(view["database"]["best_tier"], 2)
        self.assertAlmostEqual(view["database"]["best_composite_score"], 1.7421)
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
        for html_name in ("index.html", "telemetry.html", "token-stats.html"):
            html_text = (asset_dir / html_name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"<style\b", html_text, re.IGNORECASE))
            self.assertIsNone(re.search(r"\sstyle\s*=", html_text, re.IGNORECASE))
            inline_scripts = [
                match.group(1).strip()
                for match in re.finditer(r"<script\b[^>]*>(.*?)</script>", html_text, re.IGNORECASE | re.DOTALL)
            ]
            self.assertTrue(all(body == "" for body in inline_scripts))
        for js_name in ("dashboard.js", "telemetry.js", "token-stats.js"):
            js_text = (asset_dir / js_name).read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", js_text)

    def _http_get(self, route, host="localhost:9999"):
        with patch.object(dashboard, "ThreadingHTTPServer", side_effect=lambda address, handler: handler):
            handler = dashboard.make_server(self.config, 0)

        class RequestStream:
            def __init__(self, target_route, target_host):
                self.input = io.BytesIO(f"GET {target_route} HTTP/1.0\r\nHost: {target_host}\r\n\r\n".encode())
                self.output = io.BytesIO()

            def makefile(self, mode, *_args):
                return self.input

            def sendall(self, data):
                return self.output.write(data)

            def settimeout(self, _timeout):
                pass

        stream = RequestStream(route, host)
        handler(stream, ("127.0.0.1", 1234), SimpleNamespace())
        return stream.output.getvalue().split(b"\r\n\r\n", 1)

    def test_literature_cache_resolution_external_links_and_lookup_routes(self):
        db = self.paths["db_path"]
        db.parent.mkdir(parents=True, exist_ok=True)
        cache_dir = self.paths["html_cache_dir"]
        cache_dir.mkdir(parents=True, exist_ok=True)
        lit_art_dir = self.paths["literature_artifacts_dir"]
        lit_art_dir.mkdir(parents=True, exist_ok=True)

        exact_html = cache_dir / "exact.html"
        exact_html.write_text(
            "<html><head><title>Exact Cached</title><style>body{}</style></head>"
            "<body><h1>Exact Cached Paper</h1><p>Full cached body from URL.</p>"
            "<script>alert(1)</script></body></html>",
            encoding="utf-8",
        )
        arxiv_html = cache_dir / "ewc.html"
        arxiv_html.write_text(
            "<html><head><title>Overcoming Catastrophic Forgetting</title></head>"
            "<body><p>Elastic Weight Consolidation full HTML text.</p></body></html>",
            encoding="utf-8",
        )
        text_html = cache_dir / "gem.html"
        text_html.write_text(
            "<html><head><title>Gradient Episodic Memory for Continual Learning</title></head>"
            "<body><p>GEM gradient projection full text.</p></body></html>",
            encoding="utf-8",
        )
        art_file = lit_art_dir / "local_note.txt"
        art_file.write_text("Direct artifact full text content.", encoding="utf-8")
        outside_file = self.root / "outside_secret.txt"
        outside_file.write_text("MUST NOT BE SERVED", encoding="utf-8")

        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript(db_cli.SCHEMA_SQL)
            conn.executemany(
                """INSERT INTO html_cache
                   (url, normalized_url, final_url, title, content_type, html_path, text_length, sha256, fetched_at)
                   VALUES (?, ?, ?, ?, 'text/html', ?, ?, ?, CURRENT_TIMESTAMP)""",
                [
                    (
                        "https://example.org/papers/exact",
                        "https://example.org/papers/exact",
                        "https://example.org/papers/exact",
                        "Exact Cached",
                        "state/artifacts/html_cache/exact.html",
                        24,
                        "sha-exact",
                    ),
                    (
                        "https://arxiv.org/html/1612.00796",
                        "https://arxiv.org/html/1612.00796",
                        "https://arxiv.org/html/1612.00796v2",
                        "Overcoming Catastrophic Forgetting",
                        "state/artifacts/html_cache/ewc.html",
                        44,
                        "sha-ewc",
                    ),
                    (
                        "https://proceedings.example.org/gem-2017",
                        "https://proceedings.example.org/gem-2017",
                        "https://proceedings.example.org/gem-2017",
                        "Gradient Episodic Memory for Continual Learning",
                        "state/artifacts/html_cache/gem.html",
                        31,
                        "sha-gem",
                    ),
                ],
            )
            conn.executemany(
                """INSERT INTO literature
                   (lit_id, title, category, summary, source_ref, artifact_path, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                [
                    ("lit_exact", "Exact URL Paper", "RELATED_PRIOR_ART", "Short summary", "https://example.org/papers/exact", None),
                    ("lit_arxiv_cached", "EWC Paper", "KNOWN_BASELINE", "EWC summary", "arXiv:1612.00796", None),
                    ("lit_text_cached", "GEM Note", "KNOWN_BASELINE", "GEM summary", "Gradient Episodic Memory", None),
                    ("lit_artifact", "Local Note", "RELATED_PRIOR_ART", "Artifact summary", None, "state/artifacts/literature/local_note.txt"),
                    ("lit_traversal", "Blocked Traversal", "KNOWN_DEAD_END", "Bad path", "https://arxiv.org/abs/2401.12345", "../outside_secret.txt"),
                    ("lit_arxiv_uncached", "Uncached arXiv", "RELATED_PRIOR_ART", "Uncached summary", "arXiv:2401.12345", None),
                    ("lit_url_uncached", "Uncached URL", "RELATED_PRIOR_ART", "External summary", "https://docs.pytorch.org/docs/stable/nn.html", None),
                ],
            )

        snap = self.snapshot()
        by_lit = {item["lit_id"]: item for item in snap["literature"]["items"]}

        self.assertTrue(by_lit["lit_exact"]["has_cached_text"])
        self.assertEqual(by_lit["lit_exact"]["cache_source"], "html_cache")
        self.assertEqual(by_lit["lit_exact"]["external_url"], "https://example.org/papers/exact")

        self.assertTrue(by_lit["lit_arxiv_cached"]["has_cached_text"])
        self.assertEqual(by_lit["lit_arxiv_cached"]["external_url"], "https://arxiv.org/pdf/1612.00796.pdf")
        self.assertEqual(by_lit["lit_arxiv_cached"]["external_kind"], "pdf")

        self.assertTrue(by_lit["lit_text_cached"]["has_cached_text"])
        self.assertEqual(by_lit["lit_text_cached"]["external_url"], "https://proceedings.example.org/gem-2017")
        self.assertEqual(by_lit["lit_text_cached"]["external_kind"], "source")

        self.assertTrue(by_lit["lit_artifact"]["has_cached_text"])
        self.assertEqual(by_lit["lit_artifact"]["cache_source"], "artifact")

        self.assertFalse(by_lit["lit_traversal"]["has_cached_text"])
        self.assertFalse(by_lit["lit_arxiv_uncached"]["has_cached_text"])
        self.assertEqual(by_lit["lit_arxiv_uncached"]["external_url"], "https://arxiv.org/pdf/2401.12345.pdf")
        self.assertEqual(by_lit["lit_arxiv_uncached"]["external_kind"], "pdf")

        self.assertFalse(by_lit["lit_url_uncached"]["has_cached_text"])
        self.assertEqual(by_lit["lit_url_uncached"]["external_url"], "https://docs.pytorch.org/docs/stable/nn.html")
        self.assertEqual(by_lit["lit_url_uncached"]["external_kind"], "source")

        hdr, body = self._http_get("/api/literature/lit_exact")
        self.assertIn(b"200 OK", hdr)
        exact_payload = json.loads(body)
        self.assertTrue(exact_payload["cached"])
        self.assertIn("Full cached body from URL.", exact_payload["text"])
        self.assertNotIn("alert(1)", exact_payload["text"])
        self.assertNotIn("<p>", exact_payload["text"])

        _, arxiv_body = self._http_get("/api/literature/lit_arxiv_cached")
        arxiv_payload = json.loads(arxiv_body)
        self.assertTrue(arxiv_payload["cached"])
        self.assertIn("Elastic Weight Consolidation full HTML text.", arxiv_payload["text"])

        _, art_body = self._http_get("/api/literature/lit_artifact")
        self.assertEqual(json.loads(art_body)["text"], "Direct artifact full text content.")

        _, trav_body = self._http_get("/api/literature/lit_traversal")
        trav_payload = json.loads(trav_body)
        self.assertFalse(trav_payload["cached"])
        self.assertIsNone(trav_payload["text"])
        self.assertEqual(trav_payload["external_url"], "https://arxiv.org/pdf/2401.12345.pdf")

        hdr_text, lookup_text_body = self._http_get("/api/cache/lookup?q=Gradient%20Episodic%20Memory")
        self.assertIn(b"200 OK", hdr_text)
        lookup_text = json.loads(lookup_text_body)
        self.assertTrue(lookup_text["found"])
        self.assertIn("GEM gradient projection full text.", lookup_text["text"])

        _, lookup_url_body = self._http_get("/api/cache/lookup?q=https%3A%2F%2Fexample.org%2Fpapers%2Fexact")
        self.assertTrue(json.loads(lookup_url_body)["found"])

        _, lookup_miss_body = self._http_get("/api/cache/lookup?q=nonexistent%20source")
        self.assertFalse(json.loads(lookup_miss_body)["found"])

        self.assertIn(b"400", self._http_get("/api/cache/lookup?q=")[0])
        self.assertIn(b"400", self._http_get("/api/literature/bad%2Fid")[0])
        self.assertIn(b"404", self._http_get("/api/literature/lit_missing")[0])

    def test_overview_dialog_markup_and_modal_scroll_css(self):
        asset_dir = Path(dashboard.__file__).with_name("dashboard")
        html_text = (asset_dir / "index.html").read_text(encoding="utf-8")
        css_text = (asset_dir / "overview.css").read_text(encoding="utf-8")

        self.assertIn('<body class="av">', html_text)
        self.assertIn('href="/overview.css"', html_text)
        self.assertIn("/overview.css", dashboard.ASSETS)
        self.assertRegex(html_text, r'<dialog\b[^>]*\bid="lit-reader"[^>]*\bclosedby="any"')
        self.assertNotIn('role="dialog"', html_text)
        self.assertNotIn("aria-modal", html_text)
        self.assertIn("dialog:modal", css_text)
        self.assertIn("dialog::backdrop", css_text)
        self.assertIn("overscroll-behavior: contain", css_text)
