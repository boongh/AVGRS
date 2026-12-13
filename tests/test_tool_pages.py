import asyncio
import json
from unittest.mock import AsyncMock, Mock

from avgrs_workspace.tools.api_chat import ApiChat
from avgrs_workspace.tools.codex_app_server import CodexAppServer
from avgrs_workspace.tools.tool_pages import ToolPages


def test_pages_are_lossless_scoped_and_bounded():
    pages = ToolPages(310, 50_000)
    text = 'a"é\\\n\n' * 1000
    result = pages.render({"results": [{"url": "url", "text": text}, {"title": "last"}]})
    pieces = []
    lengths = []
    first = json.loads(result)["next_cursor"]
    assert "error" in json.loads(ToolPages(310, 900).read({"cursor": first}))
    while True:
        lengths.append(len(result))
        assert len(result) <= 310
        page = json.loads(result)
        pieces.extend(page["records"])
        if not page["next_cursor"]:
            break
        result = pages.read({"cursor": page["next_cursor"]})
    assert pages.remaining == 50_000 - sum(lengths)
    assert "".join(r["value"] for r in pieces if r["path"] == ["results", 0, "text"]) == text
    assert pieces[-1]["value"] == {"title": "last"}
    assert "error" in json.loads(pages.read({"cursor": first}))
    cursor = json.loads(pages.render(text))["next_cursor"]
    pages.reset()
    assert "error" in json.loads(pages.read({"cursor": cursor}))


def test_codex_and_api_cursors_charge_budget_without_refetch():
    cfg = {"max_tool_output_chars": 420, "max_tool_output_chars_per_turn": {"worker": 800}}
    fetch = Mock(return_value={"text": "z" * 4000})
    server = CodexAppServer("fake", ".", Mock(), fetch_html=fetch, config=cfg)
    server.request = AsyncMock(return_value={"thread": {"id": "one"}})
    api = ApiChat("https://example.invalid/v1", "fake", Mock(), fetch_html=fetch, config=cfg)

    async def exercise():
        for client in (server, api):
            tid = await client.start_thread("worker", "test", worker=True)
            server.turn_events[tid] = asyncio.Queue()
            budget = server.budgets[tid] if client is server else api.threads[tid].budget
            budget.begin_turn()

            async def invoke(name, args, client=client, budget=budget, tid=tid):
                budget.next_reply()
                if client is server:
                    _, text = await server._dispatch_tool_call({"threadId": tid, "tool": name, "arguments": args})
                else:
                    messages = []
                    reply = {"tool_calls": [{"id": "x", "type": "function", "function": {
                        "name": name, "arguments": json.dumps(args),
                    }}]}
                    await api._append_tool_results(messages, reply, {name}, budget=budget)
                    text = messages[-1]["content"]
                assert len(text) <= 420
                return json.loads(text)

            args = {"urls": ["https://example.invalid/doc"]}
            first = await invoke("fetch_html_pages", args)
            second = await invoke("read_tool_page", {"cursor": first["next_cursor"]})
            assert second["exhausted"] and not second["next_cursor"]
            assert budget.calls == 2 and budget.pages.remaining == 0
            assert (await invoke("fetch_html_pages", args))["error"] == "TOOL_OUTPUT_BUDGET_EXHAUSTED"
            budget.begin_turn()
            assert budget.pages.remaining == 800
            client.release_thread(tid)
    asyncio.run(exercise())
    assert fetch.call_count == 2


def test_acp_mcp_pages_are_bound_to_turn_and_disabled_on_correction(tmp_path, monkeypatch):
    import io
    import sys
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "avgrs_workspace"))
    from avgrs_workspace.tools import agy_mcp

    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/config.yaml").write_text(
        "max_tool_output_chars: 320\nmax_tool_output_chars_per_turn:\n    worker: 640\n"
    )
    scope = tmp_path / "scope.json"
    output = io.StringIO()
    fetch = Mock(return_value=json.dumps({"text": "a" * 2000}))
    monkeypatch.setattr(agy_mcp, "run_tool", fetch)
    monkeypatch.setattr(sys, "stdout", output)
    results = []

    def call(name, args):
        return json.dumps({"method": "tools/call", "id": 1, "params": {"name": name, "arguments": args}})

    def requests():
        scope.write_text('{"turn":"1"}')
        lookup = call("fetch_html_pages", {"urls": ["https://example.invalid"]})
        yield lookup
        page = json.loads(output.getvalue())["result"]["content"][0]["text"]
        yield call("read_tool_page", {"cursor": json.loads(page)["next_cursor"]})
        yield lookup
        scope.write_text('{"turn":"2"}')
        yield lookup
        scope.write_text('{"turn":"3","disabled":true}')
        yield lookup
        results.extend(json.loads(json.loads(line)["result"]["content"][0]["text"])
                       for line in output.getvalue().splitlines())

    monkeypatch.setattr(sys, "stdin", Mock(buffer=requests()))
    agy_mcp.serve(tmp_path, "worker", scope)
    assert fetch.call_count == 2
    assert results[0]["next_cursor"] and results[1]["exhausted"] and results[3]["next_cursor"]
    assert results[2]["error"] == results[4]["error"] == "TOOL_OUTPUT_BUDGET_EXHAUSTED"
