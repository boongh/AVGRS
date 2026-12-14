"""Token ledger attribution, cumulative updates, and preview isolation."""

import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "avgrs_workspace"))
from tools import dashboard, token_stats
from tools._common import load_config
from tools.codex_app_server import CodexAppServer


class TokenStatsTests(unittest.IsolatedAsyncioTestCase):
    def test_batch_totals_include_deferred_synthesis_and_exclude_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            self.assertEqual(token_stats.seed_sample(state), 132)
            sample = token_stats.snapshot(state)
            self.assertEqual(sample["source"], "sample")
            self.assertEqual(len(sample["batches"]), 3)
            self.assertEqual(len(sample["events"]), token_stats.PAGE_SIZE)
            second = token_stats.snapshot(state, source="sample", before=sample["next"])
            self.assertLess(second["events"][0]["id"], sample["events"][-1]["id"])
            self.assertEqual(second["roles"], sample["roles"])

            with token_stats.record_for(state, self.fail, role="worker", assignment="Worker exp_0001",
                                        batch_id="first", workflow_id="first", harness="api"):
                worker = token_stats.current_recorder.get()
                worker("worker-model", "OpenRouter", 100, 20, 50)
                worker("worker-model", "OpenRouter", None, 1)
            with token_stats.record_for(state, self.fail, role="synthesizer", assignment="Synthesizer exp_0001",
                                        batch_id="first", workflow_id="later", harness="codex", experiment="exp_0001"):
                token_stats.current_recorder.get()("synthesis-model", "Codex App Server", 80, 10)
            self.assertIsNone(token_stats.current_recorder.get())
            token_stats.seed_sample(state)

            live = token_stats.snapshot(state, batch="first")
            self.assertEqual(live["source"], "live")
            self.assertEqual([item["batch_id"] for item in live["batches"]], ["first"])
            self.assertEqual(len(live["events"]), 3)
            self.assertEqual(live["events"][0]["workflow_id"], "later")
            self.assertIsNone(live["roles"][0]["cached_tokens"])
            self.assertEqual(live["roles"][0]["cached_base"], 0)
            self.assertEqual(live["roles"][1], {
                "role": "worker", "events": 2, "input_tokens": 100, "output_tokens": 21,
                "cached_tokens": 50, "cached_base": 100, "incomplete": 1,
            })
            self.assertEqual([item["model"] for item in live["models"]], ["worker-model", "synthesis-model"])
            self.assertEqual([item["experiment"] for item in live["experiments"]], ["exp_0001"])
            self.assertGreater(live["timeline"]["step_sec"], 0)
            self.assertTrue(live["timeline"]["buckets"])

    def test_migrate_existing_ledger_with_concurrent_writers(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)

            def write(effort=None):
                with token_stats.record_for(state, self.fail, role="worker", assignment="Worker",
                                            batch_id="first", workflow_id="first", harness="api"):
                    token_stats.current_recorder.get()("worker-model", "OpenRouter", 100, 20, 50,
                                                       reasoning_effort=effort)

            write()
            with closing(sqlite3.connect(state / "token_stats.db")) as conn, conn:
                conn.execute("ALTER TABLE token_events DROP COLUMN reasoning_effort")
            (legacy_event,) = token_stats.snapshot(state)["events"]
            self.assertIsNone(legacy_event["reasoning_effort"])

            with ThreadPoolExecutor(max_workers=4) as pool:
                efforts = ["low", "medium", "high", "none"]
                list(pool.map(write, efforts))
            *new_events, old_event = token_stats.snapshot(state)["events"]
            self.assertEqual(old_event, legacy_event)
            self.assertCountEqual([event["reasoning_effort"] for event in new_events], efforts)

    async def test_codex_cumulative_updates_only_record_increments(self):
        server = CodexAppServer("codex", ".", None)
        recorder = Mock()
        token = token_stats.current_recorder.set(recorder)
        try:
            with patch.object(server, "request", return_value={"thread": {"id": "thread"}, "reasoningEffort": "medium"}):
                await server.start_thread("role", "codex-model")
        finally:
            token_stats.current_recorder.reset(token)
        for first, second, cached in ((100, 20, 10), (100, 20, 10), (240, 35, 100)):
            server.record_usage({"threadId": "thread", "tokenUsage": {"total": {
                "inputTokens": first, "outputTokens": second, "cachedInputTokens": cached,
            }}})
        server.release_thread("thread")
        self.assertEqual([call.args[-3:] for call in recorder.call_args_list], [(100, 20, 10), (140, 15, 90)])
        self.assertEqual([call.kwargs["reasoning_effort"] for call in recorder.call_args_list], ["medium", "medium"])

    def test_dashboard_serves_page_and_filtered_preview(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(dashboard, "ThreadingHTTPServer") as http:
            config = load_config(directory)
            token_stats.seed_sample(config["paths"]["state_dir"])
            dashboard.make_server(config, 8765)
            handler_type = http.call_args.args[1]
            handler = object.__new__(handler_type)
            handler.headers = {"Host": "localhost"}
            handler.respond = Mock()
            handler.path = "/token-stats"
            handler.do_GET()
            self.assertIn(b'<h1 class="tk-title">Where the tokens go</h1>', handler.respond.call_args.args[1])
            self.assertIn(b'href="/token-stats.css"', handler.respond.call_args.args[1])
            handler.path = "/api/token-stats?source=sample&batch=sample-batch-02"
            handler.do_GET()
            status, body, _ = handler.respond.call_args.args
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(len(payload["events"]), 44)
            self.assertTrue(all(event["reasoning_effort"] for event in payload["events"]))
            self.assertEqual(
                sum(role["cached_tokens"] for role in payload["roles"]),
                sum(event["cached_tokens"] for event in payload["events"]),
            )
            self.assertTrue(payload["models"])
            self.assertTrue(payload["experiments"])
            self.assertTrue(payload["timeline"]["buckets"])
            self.assertEqual(payload["shadow_decisions"], [])
            handler.path = "/api/token-stats?before=-10"
            handler.do_GET()
            self.assertEqual(handler.respond.call_args.args[0], 400)

    def test_dashboard_only_shows_shadow_decisions_for_selected_live_batch(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            dashboard, "ThreadingHTTPServer"
        ) as http:
            config = load_config(directory)
            artifact = config["paths"]["experiments_artifacts_dir"] / "exp_0001"
            artifact.mkdir(parents=True)
            row = {
                "batch_id": "one", "recorded_at": 100, "exp_id": "exp_0001",
                "status": "ok", "choice": "ready", "probabilities": {"ready": 0.9},
                "verifier_status": "rejected", "verifier_reason": "Private review detail",
            }
            (artifact / "shadow_decisions.jsonl").write_text(
                json.dumps(row) + "\n" + json.dumps({**row, "batch_id": "two"}) + "\n{",
                encoding="utf-8",
            )
            dashboard.make_server(config, 8765)
            handler = object.__new__(http.call_args.args[1])
            handler.headers = {"Host": "localhost"}
            handler.respond = Mock()
            handler.path = "/api/token-stats?source=live&batch=one"
            handler.do_GET()
            status, body, _ = handler.respond.call_args.args
            self.assertEqual(status, 200)
            (decision,) = json.loads(body)["shadow_decisions"]
            self.assertEqual(decision["choice"], "ready")
            self.assertEqual(decision["probabilities"], {"ready": 0.9})
            self.assertEqual(decision["verifier_status"], "rejected")
            self.assertNotIn("verifier_reason", decision)


if __name__ == "__main__":
    unittest.main()
