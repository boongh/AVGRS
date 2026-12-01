"""Checks for the Codex protocol and scoped worker retry loop."""

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from avgrs_workspace.tools import codex_workflow as workflow
from tools.codex_app_server import CodexAppServer, CodexError


FAKE_SERVER = """
import json
import sys

def send(**message):
    print(json.dumps(message), flush=True)

next_thread = 0
pending = {}
for line in sys.stdin:
    message = json.loads(line)
    if 'method' not in message:
        run = pending.pop(message['id'])
        assert message['result']['success']
        assert message['result']['contentItems'][0]['text'] == 'matched records'
        send(method='item/completed', params={'threadId': run, 'turnId': run,
             'item': {'type': 'agentMessage', 'text': '{"answer": "ok"}'}})
        send(method='turn/completed', params={'threadId': run,
             'turn': {'id': run, 'status': 'completed'}})
        continue
    method = message['method']
    if method == 'initialized':
        continue
    call = message['id']
    params = message['params']
    if method == 'initialize':
        assert params['capabilities']['experimentalApi']
        send(id=call, result={})
    elif method == 'account/read':
        send(id=call, result={'account': {'type': sys.argv[1]}})
    elif method == 'thread/start':
        assert params['approvalPolicy'] == 'never' and params['ephemeral']
        assert params['dynamicTools'][0]['name'] == 'search_experiments'
        next_thread += 1
        send(id=call, result={'thread': {'id': str(next_thread)}})
    elif method == 'turn/start':
        thread = params['threadId']
        assert params['outputSchema']['additionalProperties'] is False
        assert params['sandboxPolicy']['access']['type'] == 'restricted'
        # Events may arrive before the reply to turn/start.
        send(method='item/completed', params={'threadId': thread, 'turnId': thread,
             'item': {'type': 'agentMessage', 'text': 'thinking', 'phase': 'commentary'}})
        send(id=call, result={'turn': {'id': thread}})
        if params['input'][0]['text'] == 'failed':
            send(method='turn/completed', params={'threadId': thread,
                 'turn': {'id': thread, 'status': 'failed', 'error': {'message': 'mock failure'}}})
        else:
            request_id = 'search-' + thread
            pending[request_id] = thread
            send(id=request_id, method='item/tool/call', params={'threadId': thread,
                 'tool': 'search_experiments', 'arguments': {'query': 'replay'}})
"""


class CodexProtocolTests(unittest.IsolatedAsyncioTestCase):
    def mock_process(self, auth_type):
        start_process = asyncio.create_subprocess_exec

        async def subprocess_override(*args, **kwargs):
            self.assertIn('forced_login_method="chatgpt"', args)
            self.assertIn("features.shell_tool=false", args)
            self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
            return await start_process(sys.executable, "-u", "-c", FAKE_SERVER, auth_type, **kwargs)

        return patch.object(asyncio, "create_subprocess_exec", side_effect=subprocess_override)

    async def test_structured_turns_route_concurrently_and_isolate_a_failure(self):
        search_queries = []

        def search(query):
            search_queries.append(query)
            return "matched records"

        domain = {"type": "object", "properties": {"answer": {"type": "string"}}}
        with tempfile.TemporaryDirectory() as scratch, self.mock_process("chatgpt"):
            async with CodexAppServer("fake-codex", scratch, search) as server:
                async def run(prompt):
                    thread_id = await server.start_thread("role", None, researcher=True)
                    return await server.run_turn(thread_id, prompt, workflow.strict_schema(domain), "high")

                answers = await asyncio.wait_for(
                    asyncio.gather(run("ok"), run("failed"), return_exceptions=True), 10,
                )
        self.assertEqual(answers[0], {"answer": "ok"})
        self.assertRegex(str(answers[1]), "mock failure")
        self.assertEqual(search_queries, ["replay"])

    async def test_api_key_account_is_rejected_before_any_role_runs(self):
        with tempfile.TemporaryDirectory() as scratch, self.mock_process("apiKey"):
            with self.assertRaisesRegex(CodexError, "requires ChatGPT OAuth"):
                async with CodexAppServer("fake-codex", scratch, lambda query: ""):
                    self.fail("API-key authentication must not start a batch")


class WorkerLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.worktrees = self.root / "worktrees"
        self.tree = self.worktrees / "exp_0001"
        self.sources = {
            "HYPOTHESIS.md": "Use replay",
            "src/interface.py": "# fixed interface",
            "src/candidate.py": "# baseline",
            "tests/smoke_test.py": "# fixed smoke test",
        }
        for name, content in self.sources.items():
            path = self.tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def test_rejects_locked_and_escaping_paths_before_writing_any_file(self):
        for name in ("src/interface.py", "src/Interface.py", "src/../other.py",
                     "../src/file.py", "tests/smoke_test.py", "src\\file.py"):
            with self.subTest(path=name), self.assertRaises(CodexError):
                workflow.apply_worker_files(self.tree, [
                    {"path": "src/candidate.py", "content": "# requested"},
                    {"path": name, "content": "# invalid"},
                ])
        for name, content in self.sources.items():
            self.assertEqual((self.tree / name).read_text(encoding="utf-8"), content)

    async def test_gate_feedback_retries_once_on_same_thread_with_scoped_files(self):
        turns = AsyncMock(side_effect=[
            {"summary": "Initial edit", "files": [{"path": "src/candidate.py", "content": "n = 1\n"}]},
            {"summary": "Repair", "files": [
                {"path": "src/candidate.py", "content": "n = 2\n"},
                {"path": "src/helper.py", "content": "n = 3\n"},
            ]},
        ])
        options = SimpleNamespace(pro_model=None, flash_model=None, agent_timeout_sec=60)
        runtime = workflow.CodexAgentLoop(self.root, SimpleNamespace(run_turn=turns), {
            "max_worker_attempts": 2, "paths": {"db_path": self.root / "state.db", "worktrees_dir": self.worktrees},
        }, options)
        runtime.stop_gate = AsyncMock(side_effect=[
            {"decision": "block", "reason": "Smoke test rejected n = 1"},
            {"status": "IMPL_READY"},
        ])
        with patch("tools.agent_loop.resolve_worker", return_value={"status": "IN_PROGRESS"}) as claim:
            result = await runtime.implement("thread1", "exp_0001", "Work on this experiment", "low")
        self.assertEqual(result, "Repair")
        self.assertEqual(claim.call_args.args[0]["conversationId"], "codex:thread1")
        self.assertIn("Smoke test rejected n = 1", turns.call_args_list[1].args[1])
        self.assertEqual([call.args[0] for call in turns.call_args_list], ["thread1", "thread1"])
        self.assertEqual((self.tree / "src/helper.py").read_text(), "n = 3\n")
        self.assertEqual((self.tree / "src/interface.py").read_text(), self.sources["src/interface.py"])

    def test_schema_requires_nullable_parent_keys_and_rejects_invalid_verdict(self):
        from tools.research_batch import PROPOSAL_SCHEMA, VERIFY_SCHEMA

        strict = workflow.strict_schema(PROPOSAL_SCHEMA)
        self.assertIn("secondary_parent_exp_id", strict["required"])
        workflow.validate_answer(None, strict["properties"]["secondary_parent_exp_id"])
        with self.assertRaisesRegex(CodexError, "wrong JSON type"):
            workflow.validate_answer(json.loads('{"approved":"true","reason":"test"}'),
                                     workflow.strict_schema(VERIFY_SCHEMA))


if __name__ == "__main__":
    unittest.main()
