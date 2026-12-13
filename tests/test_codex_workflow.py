"""Checks for the Codex protocol and scoped worker retry loop."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from avgrs_workspace.tools import codex_workflow as workflow
from tools import _common
from tools.codex_app_server import CodexAppServer, CodexError
from tools.token_stats import record_for, snapshot


FAKE_SERVER = """
import json
import sys

def send(**message):
    print(json.dumps(message), flush=True)

next_thread = 0
pending = {}
thread_tools = {}
for line in sys.stdin:
    message = json.loads(line)
    if 'method' not in message:
        run = pending.pop(message['id'])
        assert message['result']['success']
        content = message['result']['contentItems'][0]['text']
        if thread_tools[run] == 'read_review_source':
            assert json.loads(content)['text'] == '3: pinned source'
        else:
            assert json.loads(content) == 'matched records'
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
        assert params['environments'] == []
        next_thread += 1
        names = [tool['name'] for tool in params['dynamicTools']]
        assert names in (['search_experiments', 'read_tool_page'], ['read_review_source', 'read_tool_page'])
        thread_tools[str(next_thread)] = names[0]
        send(id=call, result={'thread': {'id': str(next_thread)}, 'reasoningEffort': 'low'})
    elif method == 'turn/start':
        thread = params['threadId']
        assert params['outputSchema']['additionalProperties'] is False
        assert params['permissions'] == 'avgrs_read_only'
        assert 'sandboxPolicy' not in params
        # Events may arrive before the reply to turn/start.
        send(method='item/completed', params={'threadId': thread, 'turnId': thread,
             'item': {'type': 'agentMessage', 'text': 'thinking', 'phase': 'commentary'}})
        if params['input'][0]['text'] != 'failed':
            send(method='thread/tokenUsage/updated', params={'threadId': thread, 'turnId': thread,
                 'tokenUsage': {'last': {'inputTokens': 123},
                                'total': {'inputTokens': 123, 'outputTokens': 45}}})
        send(id=call, result={'turn': {'id': thread}})
        if params['input'][0]['text'] == 'failed':
            send(method='turn/completed', params={'threadId': thread,
                 'turn': {'id': thread, 'status': 'failed', 'error': {'message': 'mock failure'}}})
        else:
            request_id = 'search-' + thread
            pending[request_id] = thread
            tool = thread_tools[thread]
            args = {'query': 'replay'} if tool == 'search_experiments' else {
                'revision': 'candidate', 'path': 'src/candidate.py', 'start_line': 3, 'end_line': 3}
            send(id=request_id, method='item/tool/call', params={'threadId': thread,
                 'tool': tool, 'arguments': args})
"""


class CodexProtocolTests(unittest.IsolatedAsyncioTestCase):
    def mock_process(self, auth_type):
        start_process = asyncio.create_subprocess_exec

        async def subprocess_override(*args, **kwargs):
            self.assertIn('forced_login_method="chatgpt"', args)
            self.assertIn("features.shell_tool=false", args)
            self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
            profile_arg = next(arg for arg in args if arg.startswith("permissions.avgrs_read_only="))
            profile = tomllib.loads(profile_arg)["permissions"]["avgrs_read_only"]
            self.assertEqual(profile, {
                "filesystem": {":minimal": "read", str(Path(kwargs["cwd"]).resolve()): "read"},
                "network": {"enabled": False},
            })
            return await start_process(sys.executable, "-u", "-c", FAKE_SERVER, auth_type, **kwargs)

        return patch.object(asyncio, "create_subprocess_exec", side_effect=subprocess_override)

    async def test_structured_turns_route_concurrently_and_isolate_a_failure(self):
        search_queries = []
        first_reply = Event()
        failed_reply = Event()

        def search(query):
            self.assertTrue(first_reply.wait(5), "The usage notification must release the gate before tools finish")
            search_queries.append(query)
            return "matched records"

        domain = {"type": "object", "properties": {"answer": {"type": "string"}}}
        with tempfile.TemporaryDirectory() as scratch, self.mock_process("chatgpt"):
            state = Path(scratch)
            async with CodexAppServer("fake-codex", scratch, search) as server:
                async def run(prompt, reply_event, effort):
                    with record_for(state, self.fail, batch_id="batch", workflow_id="batch", harness="codex",
                                    role="researcher", assignment=prompt):
                        thread_id = await server.start_thread("role", None, researcher=True)
                        try:
                            return await server.run_turn(
                                thread_id, prompt, workflow.strict_schema(domain), effort,
                                on_first_response=reply_event.set,
                            )
                        finally:
                            server.release_thread(thread_id)

                answers = await asyncio.wait_for(
                    asyncio.gather(run("ok", first_reply, "high"), run("failed", failed_reply, None),
                                   return_exceptions=True), 10,
                )
            events = {event["assignment"]: event for event in snapshot(state)["events"]}
        self.assertEqual(answers[0], {"answer": "ok"})
        self.assertRegex(str(answers[1]), "mock failure")
        self.assertEqual(search_queries, ["replay"])
        self.assertFalse(failed_reply.is_set())
        self.assertEqual((events["ok"]["reasoning_effort"], events["ok"]["input_tokens"]), ("high", 123))
        self.assertEqual((events["failed"]["reasoning_effort"], events["failed"]["input_tokens"]), ("low", None))

    async def test_api_key_account_is_rejected_before_any_role_runs(self):
        with tempfile.TemporaryDirectory() as scratch, self.mock_process("apiKey"):
            with self.assertRaisesRegex(CodexError, "requires ChatGPT OAuth"):
                async with CodexAppServer("fake-codex", scratch, lambda query: ""):
                    self.fail("API-key authentication must not start a batch")

    async def test_verifier_source_lookup_is_scoped_to_its_turn(self):
        schema = workflow.strict_schema({"type": "object", "properties": {"answer": {"type": "string"}}})
        source = Mock()
        source.lookup.return_value = {"text": "3: pinned source"}
        with tempfile.TemporaryDirectory() as scratch, self.mock_process("chatgpt"):
            async with CodexAppServer("fake-codex", scratch, self.fail) as server:
                thread_id = await server.start_thread("Verify", None, verifier=True)
                self.assertEqual(await server.run_turn(thread_id, "review", schema, "high",
                                                       review_source=source), {"answer": "ok"})
                allowed, _ = await server._dispatch_tool_call({
                    "threadId": thread_id, "tool": "read_review_source", "arguments": {"revision": "seed"},
                })
                self.assertFalse(allowed)
        source.lookup.assert_called_once_with({
            "revision": "candidate", "path": "src/candidate.py", "start_line": 3, "end_line": 3,
        })

    async def test_close_terminates_process_group_when_grandchild_holds_stdout_open(self):
        hanging_server = (
            "import json, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    method = msg.get('method')\n"
            "    if method == 'initialize':\n"
            "        print(json.dumps({'id': msg['id'], 'result': {}}), flush=True)\n"
            "    elif method == 'account/read':\n"
            "        print(json.dumps({'id': msg['id'], 'result': {'account': {'type': 'chatgpt'}}}), flush=True)\n"
            "time.sleep(60)\n"
        )
        start_process = asyncio.create_subprocess_exec

        with tempfile.TemporaryDirectory() as scratch:
            pid_file = Path(scratch) / "grandchild.pid"

            async def subprocess_override(*_args, **kwargs):
                return await start_process(
                    sys.executable, "-u", "-c", hanging_server, str(pid_file), **kwargs,
                )

            with patch.object(asyncio, "create_subprocess_exec", side_effect=subprocess_override):
                async def enter_and_exit():
                    async with CodexAppServer("fake-codex", scratch, lambda query: ""):
                        pass

                await asyncio.wait_for(enter_and_exit(), 6)

            grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
            if os.name == "posix":
                def is_alive(pid):
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        return False
                    stat_path = Path(f"/proc/{pid}/stat")
                    if stat_path.is_file():
                        try:
                            state = stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
                            return state not in {"Z", "X"}
                        except (OSError, IndexError):
                            return False
                    return True

                for _ in range(20):
                    if not is_alive(grandchild_pid):
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail(f"Grandchild process {grandchild_pid} survived CodexAppServer.close()")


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
                    {"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": "# requested"},
                    {"path": name, "content": "# invalid"},
                ])
        for name, content in self.sources.items():
            self.assertEqual((self.tree / name).read_text(encoding="utf-8"), content)

    async def test_gate_feedback_retries_once_on_same_thread_with_scoped_files(self):
        turns = AsyncMock(side_effect=[
            {"summary": "Initial edit", "files": [{"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": "n = 1\n"}]},
            {"summary": "Repair", "files": [
                {"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": "n = 2\n"},
                {"path": "src/helper.py", "operation": "create", "old_text": "", "content": "n = 3\n"},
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
        with patch("tools.agent_loop.claim_worker_session", return_value={"status": "IN_PROGRESS"}) as claim:
            result = await runtime.implement("thread1", "exp_0001", "Work on this experiment", "low")
        self.assertEqual(result, "Repair")
        claim.assert_called_once_with(self.root / "state.db", "exp_0001", "codex:thread1")
        self.assertIn("Smoke test rejected n = 1", turns.call_args_list[1].args[1])
        self.assertEqual([call.args[0] for call in turns.call_args_list], ["thread1", "thread1"])
        self.assertEqual((self.tree / "src/helper.py").read_text(), "n = 3\n")
        self.assertEqual((self.tree / "src/interface.py").read_text(), self.sources["src/interface.py"])

    def test_schema_requires_nullable_parent_keys_and_rejects_invalid_verdict(self):
        from tools.lifecycles.contracts import PROPOSAL_SCHEMA, VERIFY_SCHEMA

        strict = workflow.strict_schema(PROPOSAL_SCHEMA)
        self.assertIn("secondary_parent_exp_id", strict["required"])
        workflow.validate_answer(None, strict["properties"]["secondary_parent_exp_id"])
        with self.assertRaisesRegex(CodexError, "wrong JSON type"):
            workflow.validate_answer(json.loads('{"approved":"true","reason":"test"}'),
                                     workflow.strict_schema(VERIFY_SCHEMA))


class CodexModelConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.avgrs_ws = Path(__file__).resolve().parents[1] / "avgrs_workspace"
        self.paths = {
            "workspace_dir": self.root / "workspace",
            "worktrees_dir": self.root / "worktrees",
            "experiments_artifacts_dir": self.root / "state" / "artifacts" / "experiments",
            "db_path": self.root / "state" / "state.db",
        }

    def test_load_config_merges_codex_models_with_fallback_and_pyyaml(self):
        self.assertEqual(
            _common.DEFAULT_CONFIG["codex_models"],
            {"pro": "gpt-6.2-sol", "flash": "gpt-6.1-terra"},
        )
        loaders = [("fallback", patch.object(_common, "yaml", None))]
        if _common.yaml is not None:
            loaders.append(("pyyaml", patch.object(_common, "yaml", _common.yaml)))

        for label, ctx in loaders:
            with self.subTest(loader=label), ctx:
                roles = {role: f"test-{role}" for role in ("researcher", "worker", "verifier", "synthesizer")}
                profile = self.root / f"{label}_roles.yaml"
                profile.write_text("codex_models:\n" + "".join(f"  {k}: {v}\n" for k, v in roles.items()))
                cfg = _common.load_config(self.root, config_path=profile)
                self.assertEqual(cfg["codex_models"], {**_common.DEFAULT_CONFIG["codex_models"], **roles})

                only_pro = self.root / f"{label}_pro.yaml"
                only_pro.write_text("codex_models:\n  pro: custom-pro\n", encoding="utf-8")
                self.assertEqual(
                    _common.load_config(self.root, config_path=only_pro)["codex_models"],
                    {"pro": "custom-pro", "flash": "gpt-6.1-terra"},
                )

                only_flash = self.root / f"{label}_flash.yaml"
                only_flash.write_text("codex_models:\n  flash: \"custom-flash\"\n", encoding="utf-8")
                self.assertEqual(
                    _common.load_config(self.root, config_path=only_flash)["codex_models"],
                    {"pro": "gpt-6.2-sol", "flash": "custom-flash"},
                )

                empty_map = self.root / f"{label}_empty.yaml"
                empty_map.write_text("codex_models:\nmax_worker_attempts: 3\n", encoding="utf-8")
                loaded_empty = _common.load_config(self.root, config_path=empty_map)
                self.assertEqual(loaded_empty["codex_models"], {"pro": "gpt-6.2-sol", "flash": "gpt-6.1-terra"})
                self.assertEqual(loaded_empty["max_worker_attempts"], 3)

    def test_codex_agent_loop_model_resolution_and_cli_precedence(self):
        default_cfg = _common.load_config(self.avgrs_ws)
        unset_options = workflow.parse_args(["--goal", "Test defaults"])
        runtime = workflow.CodexAgentLoop(self.root, SimpleNamespace(), default_cfg, unset_options)
        for role in ("researcher", "worker", "verifier", "synthesizer"):
            self.assertEqual(runtime.role_models[role], default_cfg["codex_models"][role])
            self.assertEqual(runtime.role_efforts[role], default_cfg["reasoning_effort"][role])

        role_options = workflow.parse_args(["--goal", "Test roles", "--verifier-model", "cli-verifier"])
        role_cfg = {**default_cfg, "codex_models": {"verifier": "saved-verifier", "synthesizer": "saved-synth"},
                    "reasoning_effort": {"pro": "low", "verifier": "high", "synthesizer": None}}
        role_runtime = workflow.CodexAgentLoop(self.root, SimpleNamespace(), role_cfg, role_options)
        self.assertEqual(role_runtime.role_models["verifier"], "cli-verifier")
        self.assertEqual(role_runtime.role_models["synthesizer"], "saved-synth")
        self.assertEqual(role_runtime.role_efforts, {
            "researcher": "low", "worker": None, "verifier": "high", "synthesizer": None,
        })

        minimal_options = SimpleNamespace(pro_model=None, flash_model=None, agent_timeout_sec=60)
        minimal_runtime = workflow.CodexAgentLoop(
            self.root, SimpleNamespace(), {"max_worker_attempts": 2, "paths": self.paths}, minimal_options,
        )
        self.assertEqual(minimal_runtime.models, {"pro": ("gpt-6.2-sol", "high"), "flash": ("gpt-6.1-terra", "low")})

        partial_cfg_path = self.root / "partial.yaml"
        partial_cfg_path.write_text("codex_models:\n  pro: cfg-pro\n", encoding="utf-8")
        partial_cfg = _common.load_config(self.root, config_path=partial_cfg_path)
        partial_runtime = workflow.CodexAgentLoop(self.root, SimpleNamespace(), partial_cfg, unset_options)
        self.assertEqual(partial_runtime.models, {"pro": ("cfg-pro", "high"), "flash": ("gpt-6.1-terra", "low")})

        both_cli = workflow.parse_args(["--goal", "Test --model", "--model", "  cli-both  "])
        both_runtime = workflow.CodexAgentLoop(self.root, SimpleNamespace(), partial_cfg, both_cli)
        self.assertEqual(both_runtime.models, {"pro": ("cli-both", "high"), "flash": ("cli-both", "low")})

        tier_cli = workflow.parse_args([
            "--goal", "Test tier flags",
            "--model", "cli-both",
            "--pro-model", "  cli-pro  ",
            "--flash-model", "   ",
        ])
        tier_runtime = workflow.CodexAgentLoop(self.root, SimpleNamespace(), partial_cfg, tier_cli)
        self.assertEqual(tier_runtime.models, {"pro": ("cli-pro", "high"), "flash": ("cli-both", "low")})

        flash_cli = workflow.parse_args([
            "--goal", "Test flash flag",
            "--flash-model", "cli-flash",
        ])
        flash_runtime = workflow.CodexAgentLoop(self.root, SimpleNamespace(), partial_cfg, flash_cli)
        self.assertEqual(flash_runtime.models, {"pro": ("cfg-pro", "high"), "flash": ("cli-flash", "low")})

        whitespace_cfg = {"max_worker_attempts": 2, "paths": self.paths, "codex_models": {"pro": "  ", "flash": ""}}
        self.assertEqual(workflow.resolve_codex_models(whitespace_cfg, minimal_options), ("gpt-6.2-sol", "gpt-6.1-terra"))


class CodexModelTierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.avgrs_ws = Path(__file__).resolve().parents[1] / "avgrs_workspace"
        self.paths = {
            "workspace_dir": self.root / "workspace",
            "worktrees_dir": self.root / "worktrees",
            "experiments_artifacts_dir": self.root / "state" / "artifacts" / "experiments",
            "db_path": self.root / "state" / "state.db",
        }

    def _write_role_workspace(self):
        for role in ("researcher", "worker", "verifier", "synthesizer"):
            role_path = self.root / ".agents" / "agents" / f"{role}.md"
            role_path.parent.mkdir(parents=True, exist_ok=True)
            role_path.write_text(f"---\nname: avgrs-{role}\n---\nRole instructions for {role}.", encoding="utf-8")
        src_dir = self.paths["workspace_dir"] / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "interface.py").write_text("# fixed interface\n", encoding="utf-8")
        (src_dir / "candidate.py").write_text("# baseline candidate\n", encoding="utf-8")
        art_dir = self.paths["experiments_artifacts_dir"] / "exp_0001"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "HYPOTHESIS.md").write_text("# Hypothesis\n", encoding="utf-8")
        (art_dir / "candidate.diff").write_text("+value = 1\n", encoding="utf-8")
        tree = self.paths["worktrees_dir"] / "exp_0001"
        for rel, content in (
            ("HYPOTHESIS.md", "# Hypothesis\n"),
            ("src/interface.py", "# fixed interface\n"),
            ("src/candidate.py", "# baseline candidate\n"),
            ("tests/smoke_test.py", "# fixed smoke test\n"),
        ):
            target = tree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    async def test_codex_agent_loop_passes_resolved_tier_models_to_start_thread(self):
        self._write_role_workspace()
        cfg = _common.load_config(self.avgrs_ws)
        cfg["paths"] = self.paths
        cfg["reasoning_effort"] = {"pro": "medium", "flash": None}

        async def exercise(options, models):
            started = []
            thread_seq = 0

            async def start_thread(instructions, model, *, researcher=False, worker=False):
                nonlocal thread_seq
                thread_seq += 1
                thread_id = f"thread-{thread_seq}"
                started.append((thread_id, model, researcher, worker))
                return thread_id

            async def run_turn(thread_id, prompt, schema, effort):
                if "files" in schema["properties"]:
                    return {"summary": "Implemented edit", "files": [{"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": "n = 1\n"}]}
                return {"ok": True}

            server = SimpleNamespace(
                start_thread=AsyncMock(side_effect=start_thread),
                run_turn=AsyncMock(side_effect=run_turn),
                release_thread=Mock(),
            )
            runtime = workflow.CodexAgentLoop(self.root, server, cfg, options)
            runtime.stop_gate = AsyncMock(return_value={"status": "IMPL_READY"})
            answer_schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}

            with patch("tools.agent_loop.claim_worker_session", return_value={"status": "IN_PROGRESS"}):
                await runtime("Propose", type_name="avgrs-researcher", role="Researcher", model="pro",
                              schema=answer_schema, context={"seed_ids": []})
                await runtime("[AVGRS_EXP_ID: exp_0001]\nBuild", type_name="avgrs-worker", role="Worker",
                              model="flash", schema={"type": "string"}, context={"exp_id": "exp_0001"})
                await runtime("Verify", type_name="avgrs-verifier", role="Verifier", model="pro",
                              schema=answer_schema, context={"exp_id": "exp_0001", "review_file": "candidate.diff"})
                await runtime("Synthesize", type_name="avgrs-synthesizer", role="Synthesizer", model="pro",
                              schema=answer_schema, context={"exp_id": "exp_0001"})

            self.assertEqual(started, [
                ("thread-1", models["researcher"], True, False),
                ("thread-2", models["worker"], False, True),
                ("thread-3", models["verifier"], False, False),
                ("thread-4", models["synthesizer"], False, False),
            ])
            self.assertEqual([call.args[3] for call in server.run_turn.call_args_list], ["medium", None, "medium", "medium"])

        await exercise(workflow.parse_args(["--goal", "Configured roles"]), cfg["codex_models"])
        await exercise(
            workflow.parse_args(["--goal", "CLI overrides", "--model", "cli-pro", "--flash-model", "cli-flash"]),
            {"researcher": "cli-pro", "worker": "cli-flash", "verifier": "cli-pro", "synthesizer": "cli-pro"},
        )

        app_server = CodexAppServer("codex", str(self.root), lambda query: "")
        app_server.request = AsyncMock(return_value={"thread": {"id": "t-1"}})
        await app_server.start_thread("instructions", "gpt-6.2-sol", researcher=True)
        self.assertEqual(app_server.request.call_args.args[1]["model"], "gpt-6.2-sol")

    async def test_worker_rejects_empty_files_turn_and_includes_parent_context(self):
        self._write_role_workspace()
        cfg = _common.load_config(self.avgrs_ws)
        cfg["paths"] = self.paths
        cfg["reasoning_effort"] = {"pro": "medium", "flash": None}
        options = workflow.parse_args(["--goal", "Parent context and empty-diff guard"])

        # Seed a real git workspace with a primary parent commit and a secondary parent diff.
        ws_dir = self.paths["workspace_dir"]
        for rel, content in (
            ("src/interface.py", "# fixed interface\n"),
            ("src/candidate.py", "VERSION = 'baseline'\n"),
            ("tests/smoke_test.py", "# fixed smoke test\n"),
        ):
            target = ws_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(ws_dir), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(ws_dir), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(ws_dir), "-c", "user.name=T", "-c", "user.email=t@local", "commit", "-q", "-m", "base"],
            check=True,
        )
        (ws_dir / "src" / "candidate.py").write_text("VERSION = 'parent_1'\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws_dir), "add", "src/candidate.py"], check=True)
        subprocess.run(
            ["git", "-C", str(ws_dir), "-c", "user.name=T", "-c", "user.email=t@local", "commit", "-q", "-m", "parent"],
            check=True,
        )
        parent_commit = subprocess.run(
            ["git", "-C", str(ws_dir), "rev-parse", "HEAD"], check=True, text=True, capture_output=True
        ).stdout.strip()

        # Register parent_1, parent_2, and child exp_0003 in state.db with edges.
        db_path = self.paths["db_path"]
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE experiments (exp_id TEXT PRIMARY KEY, commit_hash TEXT);
                CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, src_exp_id TEXT, dst_exp_id TEXT);
                """
            )
            conn.execute("INSERT INTO experiments VALUES ('exp_0001', ?)", (parent_commit,))
            conn.execute("INSERT INTO experiments VALUES ('exp_0002', NULL)")
            conn.execute("INSERT INTO experiments VALUES ('exp_0003', NULL)")
            conn.execute("INSERT INTO edges (src_exp_id, dst_exp_id) VALUES ('exp_0001', 'exp_0003')")
            conn.execute("INSERT INTO edges (src_exp_id, dst_exp_id) VALUES ('exp_0002', 'exp_0003')")

        sec_art = self.paths["experiments_artifacts_dir"] / "exp_0002"
        sec_art.mkdir(parents=True, exist_ok=True)
        (sec_art / "candidate.diff").write_text("+SECONDARY_FEATURE = True\n", encoding="utf-8")

        wt_dir = self.paths["worktrees_dir"] / "exp_0003"
        subprocess.run(["git", "-C", str(ws_dir), "worktree", "add", "-q", "-b", "exp/exp_0003", str(wt_dir), parent_commit], check=True)
        (wt_dir / "HYPOTHESIS.md").write_text("# Combine parent_1 and parent_2\n", encoding="utf-8")

        prompts = []
        turns = iter([
            {"summary": "No-op turn", "files": []},
            {"summary": "Real edit", "files": [{"path": "src/candidate.py", "operation": "overwrite", "old_text": "", "content": "VERSION = 'child'\n"}]},
        ])

        async def run_turn(thread_id, prompt, schema, effort):
            prompts.append(prompt)
            return next(turns)

        server = SimpleNamespace(
            start_thread=AsyncMock(return_value="thread-1"),
            run_turn=AsyncMock(side_effect=run_turn),
            release_thread=Mock(),
        )
        runtime = workflow.CodexAgentLoop(self.root, server, cfg, options)
        runtime.stop_gate = AsyncMock(return_value={"status": "IMPL_READY"})

        with patch("tools.agent_loop.claim_worker_session", return_value={"status": "IN_PROGRESS"}):
            summary = await runtime(
                "[AVGRS_EXP_ID: exp_0003]\nImplement",
                type_name="avgrs-worker",
                role="Worker",
                model="flash",
                schema={"type": "string"},
                context={"exp_id": "exp_0003"},
            )

        self.assertEqual(summary, "Real edit")
        self.assertEqual(len(prompts), 2)
        self.assertIn("Worktree base: branched directly from parent exp_0001", prompts[0])
        self.assertIn("SECONDARY_FEATURE = True", prompts[0])
        self.assertIn("No files under src/ changed in this turn", prompts[1])
        runtime.stop_gate.assert_awaited_once()
        self.assertEqual((wt_dir / "src" / "candidate.py").read_text(encoding="utf-8"), "VERSION = 'child'\n")

    async def test_synthesizer_turn_receives_committed_src_tree_in_prompt(self):
        self._write_role_workspace()
        cfg = _common.load_config(self.avgrs_ws)
        cfg["paths"] = self.paths
        cfg["reasoning_effort"] = {"pro": "medium", "flash": None}
        options = workflow.parse_args(["--goal", "Synthesizer committed src"])

        ws_dir = self.paths["workspace_dir"]
        subprocess.run(["git", "-C", str(ws_dir), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(ws_dir), "add", "src"], check=True)
        subprocess.run(
            ["git", "-C", str(ws_dir), "-c", "user.name=T", "-c", "user.email=t@local", "commit", "-q", "-m", "base"],
            check=True,
        )
        (ws_dir / "src" / "candidate.py").write_text("# committed candidate\nvalue = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws_dir), "add", "src/candidate.py"], check=True)
        subprocess.run(
            ["git", "-C", str(ws_dir), "-c", "user.name=T", "-c", "user.email=t@local", "commit", "-q", "-m", "exp"],
            check=True,
        )
        commit_hash = subprocess.run(
            ["git", "-C", str(ws_dir), "rev-parse", "HEAD"], check=True, text=True, capture_output=True
        ).stdout.strip()
        db_path = self.paths["db_path"]
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE experiments (exp_id TEXT PRIMARY KEY, commit_hash TEXT)")
            conn.execute("INSERT INTO experiments VALUES ('exp_0001', ?)", (commit_hash,))

        prompts = []

        async def run_turn(thread_id, prompt, schema, effort):
            prompts.append(prompt)
            return {"ok": True}

        server = SimpleNamespace(
            start_thread=AsyncMock(return_value="thread-synth"),
            run_turn=AsyncMock(side_effect=run_turn),
            release_thread=Mock(),
        )
        runtime = workflow.CodexAgentLoop(self.root, server, cfg, options)
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        result = await runtime(
            "Synthesize",
            type_name="avgrs-synthesizer",
            role="Synthesizer",
            model="pro",
            schema=schema,
            context={"exp_id": "exp_0001"},
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(prompts), 1)
        snapshots = json.loads(prompts[0].split("Local file snapshots:\n", 1)[1])
        self.assertEqual(snapshots["src/interface.py"], "# fixed interface\n")
        self.assertEqual(snapshots["src/candidate.py"], "# committed candidate\nvalue = 1\n")


if __name__ == "__main__":
    unittest.main()
