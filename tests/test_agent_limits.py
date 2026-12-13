"""Shared role limits and the worker's file-size gate."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from avgrs_workspace.tools import _common, stop_hook
from avgrs_workspace.tools.api_chat import ApiChat
from avgrs_workspace.tools.codex_app_server import CodexAppServer


def load_limits(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "max_agent_turns:\n  researcher: 2\n"
        "max_tool_rounds:\n  researcher: 2\n"
        "max_tools_per_round:\n  researcher: 2\n"
        "max_tool_calls:\n  researcher: 3\n", encoding="utf-8",
    )
    return _common.load_config(tmp_path, path)


def test_limits_load_with_both_yaml_readers(tmp_path):
    config = load_limits(tmp_path)
    with patch.object(_common, "yaml", None):
        assert load_limits(tmp_path) == config
    assert config["max_agent_turns"]["verifier"] == 3
    for value in ("max_agent_turns:\n  worker: 0", "max_tool_calls:\n  verifier: -1",
                  "max_tool_rounds:\n  typo: 2", "max_source_file_bytes: 0"):
        path = tmp_path / "invalid.yaml"
        path.write_text(value, encoding="utf-8")
        with pytest.raises(ValueError):
            _common.load_config(tmp_path, path)


def test_api_turn_and_tool_limits(tmp_path):
    search = Mock(return_value="hit")
    client = ApiChat("https://example.invalid/v1", "test", search, config=load_limits(tmp_path))
    calls = [{"id": str(i), "type": "function", "function": {
        "name": "search_experiments", "arguments": json.dumps({"query": str(i)}),
    }} for i in range(3)]
    replies = [{"role": "assistant", "tool_calls": calls}] * 2 + [{"role": "assistant", "content": "{}"}]
    client._completion = AsyncMock(side_effect=replies * 2)

    async def exercise():
        thread = await client.start_thread("Research", "model", researcher=True)
        for turn in (1, 2):
            assert await client.run_turn(thread, "Go", {}) == {}
            assert search.call_count == 3 * turn
            assert [call.args[0] for call in search.call_args_list[-3:]] == ["0", "1", "0"]
        with pytest.raises(_common.AgentError, match="agent turns"):
            await client.run_turn(thread, "Go", {})
        assert client._completion.await_count == 6

    asyncio.run(exercise())


def test_codex_turn_and_tool_limits(tmp_path):
    search = Mock(return_value="hit")
    server = CodexAppServer("mock", ".", search, config=load_limits(tmp_path))

    async def request(method, params):
        if method == "thread/start":
            return {"thread": {"id": "test"}}
        events = server.turn_events["test"]
        call = {"threadId": "test", "tool": "search_experiments", "arguments": {"query": "test"}}
        assert (await server._dispatch_tool_call(call))[0]
        assert (await server._dispatch_tool_call(call))[0]
        assert not (await server._dispatch_tool_call(call))[0]
        update = {"tokenUsage": {"total": {"inputTokens": search.call_count}}}
        server._advance_reply("test", update)
        assert (await server._dispatch_tool_call(call))[0]
        server._advance_reply("test", update)
        assert not (await server._dispatch_tool_call(call))[0]
        events.put_nowait(("item/completed", {"turnId": "turn", "item": {"type": "agentMessage", "text": "{}"}}))
        events.put_nowait(("turn/completed", {"turn": {"id": "turn", "status": "completed"}}))
        return {"turn": {"id": "turn"}}

    async def exercise():
        server.request = request
        thread = await server.start_thread("Research", "model", researcher=True)
        for turn in (1, 2):
            assert await server.run_turn(thread, "Go", {}, "low") == {}
            assert search.call_count == 3 * turn
        with pytest.raises(_common.AgentError, match="agent turns"):
            await server.run_turn(thread, "Go", {}, "low")
        server.release_thread(thread)
        assert not server.budgets

    asyncio.run(exercise())


def test_size_gate_counts_bytes_and_consumes_a_retry(tmp_path):
    root = tmp_path / "worktrees" / "exp_test"
    source = root / "src" / "nested"
    source.mkdir(parents=True)
    path = source / "helper.py"
    path.write_text("é" * 50_000, encoding="utf-8")
    assert stop_hook.check_source_file_sizes(root, 100_000)[0]
    with path.open("ab") as handle:
        handle.write(b"x")
    worker = {"exp_id": "exp_test", "status": "IN_PROGRESS"}
    with patch.object(stop_hook, "resolve_worker", return_value=worker), \
         patch.object(stop_hook, "increment_attempt", return_value=1) as attempt:
        code, result = stop_hook.evaluate_stop({"role": "avgrs-worker"}, workspace_root=tmp_path)
    assert code == 2 and result["gate"] == "file_size_check"
    assert "nested/helper.py" in result["reason"] and "100001" in result["reason"]
    attempt.assert_called_once()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("role", ["researcher", "worker", "verifier", "synthesizer"])
def test_runtime_prompt_matches_registered_tools(tmp_path, role, enabled):
    config = load_limits(tmp_path)
    if not enabled:
        config["max_tool_rounds"][role] = 0
    flags = {} if role == "synthesizer" else {role: True}
    api = ApiChat("https://example.invalid/v1", "test", Mock(), fetch_html=Mock(), config=config)
    codex = CodexAppServer("mock", ".", Mock(), fetch_html=Mock(), config=config)
    codex.request = AsyncMock(return_value={"thread": {"id": "test"}})

    async def exercise():
        thread = await api.start_thread("Role", "model", **flags)
        await codex.start_thread("Role", "model", **flags)
        return api.threads[thread], codex.request.call_args.args[1]

    conversation, params = asyncio.run(exercise())
    names = {tool["function"]["name"] for tool in conversation.tools}
    assert names == {tool["name"] for tool in params.get("dynamicTools", [])}
    assert bool(names) == (enabled and role != "synthesizer")
    for prompt in (conversation.messages[0]["content"], params["developerInstructions"]):
        for name in ("search_experiments", "fetch_html_pages", "read_review_source", "search_external_literature"):
            assert (name in prompt) == (name in names)
        assert ("without tools" in prompt) == (not names)
        assert ("non-PDF" in prompt) == ("fetch_html_pages" in names)
        if enabled and role == "researcher":
            assert "2 tool rounds, 2 calls per reply and 3 calls total" in prompt
    assert ("cached web search" in params["developerInstructions"]) == (enabled and role == "researcher")
    assert "cached web search" not in conversation.messages[0]["content"]


def test_worker_edits_are_transactional_and_count_inherited_files(tmp_path):
    from avgrs_workspace.tools import codex_workflow
    from tools._common import AgentError

    src = tmp_path / "src"
    src.mkdir()
    (src / "interface.py").write_bytes(b"x" * 200)
    (src / "candidate.py").write_text("aabb")
    (src / "extra.py").write_text("ccc")

    def edit(op, name, new="", old=""):
        return {"operation": op, "path": "src/" + name, "content": new, "old_text": old}

    def apply(*edits):
        codex_workflow.apply_worker_files(tmp_path, edits, single=6, combined=8)

    change = edit("replace", "candidate.py", "éé", "aa")
    with pytest.raises(AgentError, match="REPO_SIZE_EXCEEDED"):
        apply(change)
    with pytest.raises(AgentError, match="exactly once"):
        apply(change, edit("replace", "extra.py", "d", "c"))
    assert (src / "candidate.py").read_text() == "aabb"
    apply(change, edit("delete", "extra.py"), edit("create", "new.py", "ab"))
    assert (src / "candidate.py").read_text() == "éébb"
    assert not (src / "extra.py").exists()
    with pytest.raises(AgentError, match="SOURCE_FILE_SIZE_EXCEEDED"):
        apply(edit("overwrite", "new.py", "é" * 4))
    assert (src / "new.py").read_text() == "ab"


def test_hypothesis_repair_preserves_lineage_and_counts_newline():
    from types import SimpleNamespace

    from avgrs_workspace.tools import codex_workflow
    from tools._common import AgentError

    agent = codex_workflow.CodexAgentLoop(
        None, None, {"paths": {}, "max_worker_attempts": 1, "max_hypothesis_bytes": 5},
        SimpleNamespace(pro_model=None, flash_model=None, agent_timeout_sec=5),
    )
    proposal = {"parent_exp_id": "exp_0001", "hypothesis_markdown": "ééé"}
    server = Mock()
    server.run_turn = AsyncMock(side_effect=[{"hypothesis_markdown": "still long"}, {"hypothesis_markdown": "éé"}])
    asyncio.run(agent.condense_hypothesis(server, "same", proposal, "low"))
    assert proposal == {"parent_exp_id": "exp_0001", "hypothesis_markdown": "éé"}
    assert all(call.args[0] == "same" and call.kwargs["correction"] for call in server.run_turn.await_args_list)
    proposal["hypothesis_markdown"] = "too long"
    server.run_turn = AsyncMock(return_value={"hypothesis_markdown": "too long"})
    with pytest.raises(AgentError, match="HYPOTHESIS_SIZE_EXCEEDED.*attempts=3"):
        asyncio.run(agent.condense_hypothesis(server, "same", proposal, "low"))
    assert server.run_turn.await_count == 2
