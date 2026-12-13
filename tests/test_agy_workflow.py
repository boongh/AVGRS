"""Exercise Antigravity's ACP client over pipes without live credentials."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from avgrs_workspace.tools import agy_workflow
from tools._common import load_config
from tools.agent_loop import AgentLoop
from tools.agy_acp import AgyAcp, _extract_acp_json
from tools.agy_mcp import helper_environment
from tools.db_cli import get_experiment_by_session


FAKE_AGY = r'''
import json
from pathlib import Path
import sys

def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

agent = Path(".agents/agents/avgrs-acp.md").read_text(encoding="utf-8")
assert 'commandExecutionPolicy: "off"' in agent
assert 'tools: ["ask_permission"]' in agent
frontmatter, body = agent.split("---", 2)[1:]
assert "mcp_avgrs_fetch_html_pages" not in frontmatter
assert "mcp_avgrs_fetch_html_pages" in body
assert "search_experiments" not in body
config = json.loads(Path(".agents/mcp_config.json").read_text())
assert config["mcpServers"]["avgrs"]["enabledTools"] == ["fetch_html_pages", "read_tool_page"]
turn = 0
effort_set = False
effort_config = {"id": "thinking", "category": "thought_level", "type": "select", "currentValue": "low",
                 "options": [{"value": "low", "name": "Low"}, {"value": "medium", "name": "Medium"}]}
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        assert message["params"]["clientCapabilities"] == {}
        result = {"protocolVersion": 1}
    elif method == "session/new":
        servers = message["params"]["mcpServers"]
        assert len(servers) == 1 and servers[0]["name"] == "avgrs"
        assert servers[0]["args"][-2] == "worker" and servers[0]["env"] == []
        result = {"sessionId": "worker-thread", "models": {
            "currentModelId": "default", "availableModels": [{"modelId": "test-model", "name": "Test Model"}],
        }, "configOptions": [effort_config]}
    elif method == "session/set_model":
        assert message["params"]["modelId"] == "test-model"
        result = {}
    elif method == "session/set_config_option":
        assert not effort_set and message["params"]["configId"] == "thinking"
        assert message["params"]["value"] == "medium"
        effort_config["currentValue"] = "medium"
        effort_set = True
        result = {"configOptions": [effort_config]}
    elif method == "session/prompt":
        assert effort_set
        turn += 1
        prompt = message["params"]["prompt"][0]["text"]
        assert "[AVGRS_EXP_ID" not in prompt and "exp_0001" not in prompt
        if turn == 1:
            assert "JSON Schema" in prompt and "baseline" in prompt
            send(id=99, method="session/request_permission", params={
                "sessionId": "worker-thread", "toolCall": {"title": "run_command"},
                "options": [{"kind": "allow_once", "optionId": "yes"}],
            })
            answer = json.loads(sys.stdin.readline())
            assert answer["result"]["outcome"] == {"outcome": "cancelled"}
            send(id=100, method="session/request_permission", params={
                "sessionId": "worker-thread", "toolCall": {"title": "mcp_avgrs_fetch_html_pages"},
                "options": [{"kind": "allow_once", "optionId": "yes"}],
            })
            answer = json.loads(sys.stdin.readline())
            assert answer["result"]["outcome"] == {"outcome": "selected", "optionId": "yes"}
            text = "Invalid answer, trigger format repair"
        else:
            assert ("required JSON schema" if turn == 2 else "gate rejected the edits") in prompt
            text = "Progress update\n<avgrs_result>" + json.dumps({
                "summary": "answer", "files": [{"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": f"value = {turn}\n"}],
            }) + "</avgrs_result>"
        for chunk in (text[:15], text[15:]):
            send(method="session/update", params={"sessionId": "worker-thread", "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk},
            }})
        result = {"stopReason": "end_turn"}
    else:
        raise AssertionError(method)
    send(id=message["id"], result=result)
'''


class AntigravityWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_acp_worker_binds_without_prompt_metadata_and_reuses_session_for_repair(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            config_path = root / "tools" / "config.yaml"
            config_path.parent.mkdir()
            config_path.write_text(
                "agy_models:\n  worker: Test Model\n  verifier: Verifier Model\n"
                "reasoning_effort:\n  researcher: null\n  worker: medium\n  verifier: high\n  synthesizer: low\n"
                "agy_reasoning_effort:\n  pro: high\n  flash: low\n", encoding="utf-8",
            )
            config = load_config(root)
            db = config["paths"]["db_path"]
            cli = [sys.executable, str(Path(agy_workflow.__file__).with_name("db_cli.py")), "--workspace", str(root)]
            exp_id = "exp_0001"
            for command in (
                ["propose", "--exp-id", exp_id, "--title", "Candidate", "--hypothesis", "Candidate hypothesis"],
                ["set-status", "--exp-id", exp_id, "--status", "IN_PROGRESS"],
            ):
                subprocess.run([*cli, *command], check=True, capture_output=True)
            worktree = config["paths"]["worktrees_dir"] / exp_id
            for name, content in {
                "HYPOTHESIS.md": "Hypothesis", "src/interface.py": "baseline interface",
                "src/candidate.py": "value = 0\n", "tests/smoke_test.py": "baseline test",
            }.items():
                path = worktree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            instructions = root / ".agents" / "agents"
            instructions.mkdir(parents=True)
            (instructions / "worker.md").write_text("Implement the work.", encoding="utf-8")
            server_file = root / "fake_agy.py"
            server_file.write_text(FAKE_AGY, encoding="utf-8")
            server = AgyAcp("fake-agy", root, root)
            options = agy_workflow.parse_args([
                "--workspace", str(root), "--goal", "Test worker",
                "--agent-timeout-sec", "10",
            ])
            self.assertEqual((options.pro_effort, options.flash_effort), (None, "medium"))
            self.assertEqual(options.role_models["verifier"], "Verifier Model")
            self.assertEqual(options.role_efforts["synthesizer"], "low")
            agent = AgentLoop(root, server, config, options, harness="agy-acp",
                              pro_effort=options.pro_effort, flash_effort=options.flash_effort)
            launch = asyncio.create_subprocess_exec
            gated = []

            async def fake_launch(executable, *args, **kwargs):
                self.assertEqual((executable, *args), ("fake-agy", "acp", "--agent", "avgrs-acp", "--sandbox"))
                return await launch(sys.executable, str(server_file), **kwargs)

            async def stop_gate(session_id, bound_exp_id):
                self.assertEqual((session_id, bound_exp_id), ("agy-acp:worker-thread", exp_id))
                self.assertEqual(get_experiment_by_session(session_id, db_path=db)["exp_id"], exp_id)
                gated.append((worktree / "src/candidate.py").read_text(encoding="utf-8"))
                if len(gated) == 1:
                    return {"status": "IN_PROGRESS", "reason": "Try new code"}
                return {"status": "IMPL_READY"}

            with patch("tools.agy_acp.asyncio.create_subprocess_exec", fake_launch), patch.object(agent, "stop_gate", stop_gate):
                result = await agent("Implement the supplied hypothesis.", type_name="avgrs-worker",
                                     role="Worker", model="flash", schema={}, context={"exp_id": exp_id})
            self.assertEqual((result, gated), ("answer", ["value = 2\n", "value = 3\n"]))
            self.assertEqual(server.sessions, {})

    def test_worker_mcp_rejects_experiment_search_and_scrubs_key_aliases(self):
        workspace = Path(agy_workflow.__file__).resolve().parents[1]
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "search_experiments", "arguments": {"query": "replay"},
        }}
        response = subprocess.run(
            [sys.executable, str(workspace / "tools/agy_mcp.py"), str(workspace), "worker"],
            input=json.dumps(request) + "\n", text=True, check=True, capture_output=True,
        )
        self.assertTrue(json.loads(response.stdout)["result"]["isError"])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-secret", "ALIAS": "test-secret"}):
            self.assertNotIn("GEMINI_API_KEY", helper_environment())
            self.assertNotIn("ALIAS", helper_environment())

    def test_extract_acp_json_handles_fences_prose_and_trailing_text(self):
        self.assertEqual(
            _extract_acp_json('<avgrs_result>\n```json\n{"ok": true}\n```\n</avgrs_result>'),
            {"ok": True},
        )
        self.assertEqual(
            _extract_acp_json(
                'I will return <avgrs_result> below:\n<avgrs_result>{"ok": true}</avgrs_result>\nDone.'
            ),
            {"ok": True},
        )
        self.assertEqual(
            _extract_acp_json('Summary:\n```json\n{"ok": true}\n```'),
            {"ok": True},
        )
        self.assertEqual(
            _extract_acp_json('Here is {not json} and the JSON:\n{"outer": {"inner": 1}}\nThanks!'),
            {"outer": {"inner": 1}},
        )
        with self.assertRaisesRegex(Exception, "got: 'plain refusal'"):
            _extract_acp_json("plain refusal")
        with self.assertRaisesRegex(Exception, "empty response"):
            _extract_acp_json("   ")

    async def test_run_turn_includes_validation_details_in_repair_prompt_and_error(self):
        class FakeSession:
            def __init__(self):
                self.prompts = []

            async def prompt(self, text):
                self.prompts.append(text)
                return '<avgrs_result>{"a": 1}</avgrs_result>'

        server = AgyAcp("fake-agy", Path("."), Path("."))
        fake = FakeSession()
        server.sessions["t1"] = (fake, True)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        server.review_scopes["t1"] = Path(scratch.name) / "turn.json"
        schema = {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
            "required": ["a", "b"],
            "additionalProperties": False,
        }
        with self.assertRaisesRegex(Exception, r"missing \['b'\]"):
            await server.run_turn("t1", "Go", schema)
        self.assertEqual(len(fake.prompts), 2)
        self.assertIn("missing ['b']", fake.prompts[1])
