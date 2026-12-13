"""Chat Completions wire contract and failure handling, entirely offline."""

import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from avgrs_workspace.tools.api_chat import ApiChat, ApiError
from avgrs_workspace.tools.token_stats import record_for, snapshot

VERDICT = {
    "type": "object",
    "properties": {"approved": {"type": "boolean"}},
    "required": ["approved"],
    "additionalProperties": False,
}
OPENROUTER = "https://openrouter.ai/api/v1"
KEY = "sentinel-test-key"


def completion(content=None, *, finish="stop", **message_fields):
    return {
        "model": "served-model",
        "choices": [{
            "finish_reason": finish,
            "message": {"role": "assistant", "content": content, **message_fields},
        }],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }


@asynccontextmanager
async def chat(handler, *, base_url=OPENROUTER, search=None, **options):
    client_type = httpx.AsyncClient

    def make_client(**kwargs):
        return client_type(transport=httpx.MockTransport(handler), **kwargs)

    with patch.object(httpx, "AsyncClient", side_effect=make_client):
        async with ApiChat(base_url, KEY, search or Mock(), **options) as session:
            yield session


async def review(session, effort=None):
    thread = await session.start_thread("Verify.", "test-model")
    try:
        return await session.run_turn(thread, "Review this experiment.", VERDICT, effort)
    finally:
        session.release_thread(thread)


class ApiChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_routing_and_usage(self):
        for endpoint, effort in ((OPENROUTER, "high"), ("https://models.example.org/v1", "none"),
                                 ("https://models.example.org/v1", None)):
            with self.subTest(endpoint=endpoint):
                requests = []

                def handler(request, captured=requests):
                    captured.append(request)
                    return httpx.Response(200, json=completion('{"approved":false}'))

                with tempfile.TemporaryDirectory() as directory:
                    state = Path(directory)
                    with record_for(state, self.fail, batch_id="batch", workflow_id="batch", harness="api",
                                    role="verifier", assignment="Verifier exp_0001", experiment="exp_0001"):
                        async with chat(handler, base_url=endpoint, zdr=endpoint == OPENROUTER) as session:
                            self.assertEqual(await review(session, effort), {"approved": False})
                            self.assertEqual(session.usage["prompt_tokens"], 5)
                            self.assertEqual(session.usage["completion_tokens"], 2)
                    (event,) = snapshot(state)["events"]
                    self.assertEqual((event["role"], event["model"]), ("verifier", "served-model"))
                    self.assertEqual((event["input_tokens"], event["output_tokens"]), (5, 2))
                    self.assertEqual(event["reasoning_effort"], effort or "default")
                (req,) = requests
                self.assertEqual(str(req.url), endpoint + "/chat/completions")
                self.assertEqual(req.headers["Authorization"], f"Bearer {KEY}")
                body = json.loads(req.content)
                self.assertEqual(body["model"], "test-model")
                self.assertEqual(body["response_format"]["json_schema"]["schema"], VERDICT)
                self.assertNotIn("tools", body)
                if endpoint == OPENROUTER:
                    self.assertEqual(body["reasoning"], {"effort": effort})
                    self.assertIs(body["provider"]["require_parameters"], True)
                    self.assertIs(body["provider"]["allow_fallbacks"], False)
                    self.assertIs(body["provider"]["zdr"], True)
                else:
                    self.assertEqual(body.get("reasoning_effort"), effort)
                    self.assertNotIn("provider", body)
                    self.assertNotIn("session_id", body)

    async def test_openrouter_provider_order_ignore_and_no_fallbacks(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=completion('{"approved":true}'))

        async with chat(
            handler,
            provider_order=["azure", "google-vertex/global", "azure"],
            provider_ignore=["relace", "wafer", "relace"],
        ) as session:
            self.assertEqual(await review(session), {"approved": True})
        (body,) = requests
        self.assertEqual(body["provider"], {
            "require_parameters": True,
            "allow_fallbacks": False,
            "order": ["azure", "google-vertex/global"],
            "ignore": ["relace", "wafer"],
        })
        with self.assertRaisesRegex(ValueError, "OpenRouter"):
            ApiChat("https://models.example.org/v1", KEY, Mock(), provider_ignore=["relace"])
        with self.assertRaisesRegex(ValueError, "both order and ignore"):
            ApiChat(OPENROUTER, KEY, Mock(), provider_order=["azure", "relace"], provider_ignore=["relace"])
        with self.assertRaisesRegex(ValueError, "Invalid provider slug"):
            ApiChat(OPENROUTER, KEY, Mock(), provider_order=["bad slug"])

    async def test_openrouter_sessions_are_scoped_to_threads(self):
        sessions = []

        def handler(request):
            sessions.append(json.loads(request.content)["session_id"])
            return httpx.Response(200, json=completion('{"approved":true}'))

        async with chat(handler) as session:
            first = await session.start_thread("Verify.", "test-model", verifier=True)
            second = await session.start_thread("Verify.", "test-model", verifier=True)
            await session.run_turn(first, "Review this experiment.", VERDICT)
            await session.run_turn(second, "Review this experiment.", VERDICT)
            await session.run_turn(first, "Review again.", VERDICT)
        self.assertNotEqual(first, second)
        self.assertEqual(sessions, [first, second, first])

    async def test_rejects_truncated_malformed_and_unauthorized_tool_responses(self):
        unauthorized = completion(None, finish="tool_calls", tool_calls=[{
            "id": "query-1", "type": "function",
            "function": {"name": "search_experiments", "arguments": '{"query":"replay"}'},
        }])
        for response in ({"choices": []}, completion("oops"), completion('{"approved":true}', finish="length"),
                         completion('{"approved":false,"approved":true}'), completion('{"approved":NaN}'),
                         unauthorized, completion('{"approved":true}', refusal="declined")):
            with self.subTest(response=response):
                search = Mock()
                handler = Mock(return_value=httpx.Response(200, json=response))
                async with chat(handler, search=search) as session:
                    with self.assertRaises(ApiError):
                        await review(session)
                search.assert_not_called()

    async def test_research_tool_results_are_paired_with_their_call_ids(self):
        requests = []
        calls = [
            {"id": "id-" + term, "type": "function",
             "function": {"name": "search_experiments", "arguments": json.dumps({"query": term})}}
            for term in ("baseline", "replay", "projection", "regularization", "extra")
        ]

        def handler(req):
            body = json.loads(req.content)
            requests.append(body)
            if len(requests) == 1:
                reply = completion(None, finish="tool_calls", tool_calls=calls)
            else:
                reply = completion('{"approved":true}')
            return httpx.Response(200, json=reply)

        search = Mock(side_effect=lambda term: term + " result")
        async with chat(handler, search=search) as session:
            thread = await session.start_thread("Research.", "test-model", researcher=True)
            result = await session.run_turn(thread, "Review.", VERDICT, None)
            history = session.threads[thread].messages
            session.release_thread(thread)
        self.assertEqual(result, {"approved": True})
        self.assertEqual(len(requests), 2)
        first, final = requests
        self.assertEqual(first["tools"], final["tools"])
        self.assertEqual(first["response_format"], final["response_format"])
        messages = final["messages"]
        self.assertEqual(messages[:2], first["messages"])
        replies = {msg["tool_call_id"]: msg["content"] for msg in messages if msg["role"] == "tool"}
        self.assertEqual(set(replies), {item["id"] for item in calls})
        self.assertEqual([call.args[0] for call in search.call_args_list],
                         ["baseline", "replay", "projection", "regularization"])
        self.assertIn("budget reached", replies["id-extra"])
        self.assertIn("baseline result", replies["id-baseline"])
        self.assertIn("replay result", replies["id-replay"])
        self.assertEqual(history[:-1], final["messages"])
        self.assertEqual([body["session_id"] for body in requests], [thread, thread])

    async def test_research_tool_round_cap_forces_structured_handoff(self):
        requests = []

        def handler(req):
            body = json.loads(req.content)
            requests.append(body)
            last_text = body["messages"][-1].get("content") or ""
            if "Tool lookup budget reached" not in last_text:
                call_id = f"call-{len(requests)}"
                reply = completion(None, finish="tool_calls", tool_calls=[{
                    "id": call_id, "type": "function",
                    "function": {"name": "search_experiments", "arguments": '{"query":"replay"}'},
                }])
            else:
                reply = completion('{"approved":true}')
            return httpx.Response(200, json=reply)

        search = Mock(return_value="hit")
        async with chat(handler, search=search) as session:
            thread = await session.start_thread("Research.", "test-model", researcher=True)
            result = await session.run_turn(thread, "Review.", VERDICT, None)
            session.release_thread(thread)
        self.assertEqual(result, {"approved": True})
        self.assertEqual(len(requests), 6)
        self.assertTrue(all(req["tools"] == requests[0]["tools"] for req in requests))
        self.assertTrue(all("tool_choice" not in req for req in requests))
        self.assertEqual(requests[-1]["messages"][-1]["role"], "tool")
        self.assertIn("Tool lookup budget reached", requests[-1]["messages"][-1]["content"])
        self.assertTrue(all(req["response_format"]["json_schema"]["schema"] == VERDICT for req in requests))
        self.assertEqual(search.call_count, 5)

    async def test_worker_tool_round_cap_and_preflight_use_tool_choice_none(self):
        requests = []

        def handler(req):
            body = json.loads(req.content)
            requests.append(body)
            last_text = body["messages"][-1].get("content") or ""
            if (
                body.get("tools")
                and body.get("tool_choice") != "none"
                and "Tool lookup budget reached" not in last_text
            ):
                call_id = f"doc-{len(requests)}"
                reply = completion(None, finish="tool_calls", tool_calls=[{
                    "id": call_id, "type": "function",
                    "function": {"name": "fetch_html_pages", "arguments": '{"urls":["https://example.org/doc"]}'},
                }])
            elif "ok" in body["response_format"]["json_schema"]["schema"]["properties"]:
                reply = completion('{"ok":true}')
            else:
                reply = completion('{"approved":true}')
            return httpx.Response(200, json=reply)

        fetch_html = Mock(return_value="doc body")
        async with chat(handler, fetch_html=fetch_html) as session:
            await session.check_structured_output("worker-model", worker=True)
            await session.check_structured_output("research-model", researcher=True)
            await session.check_structured_output("verifier-model")
            thread = await session.start_thread("Work.", "worker-model", worker=True)
            result = await session.run_turn(thread, "Implement.", VERDICT, None)
            session.release_thread(thread)

        self.assertEqual(result, {"approved": True})
        worker_probe, research_probe, verifier_probe, *worker_turns = requests
        self.assertEqual(worker_probe["tool_choice"], "none")
        self.assertEqual(len(worker_probe["tools"]), 1)
        self.assertEqual(research_probe["tool_choice"], "none")
        self.assertTrue(research_probe["tools"])
        self.assertNotIn("tool_choice", verifier_probe)
        self.assertNotIn("tools", verifier_probe)
        self.assertEqual(len(worker_turns), 4)
        self.assertTrue(all(req["tools"] == worker_turns[0]["tools"] for req in worker_turns))
        self.assertTrue(all("tool_choice" not in req for req in worker_turns))
        self.assertEqual(worker_turns[-1]["messages"][-1]["role"], "tool")
        self.assertIn("Tool lookup budget reached", worker_turns[-1]["messages"][-1]["content"])
        self.assertEqual(fetch_html.call_count, 3)

        # If a model ignores the budget nudge and emits a tool call, fall back to tool_choice="none".
        fallback_requests = []
        fetch_html.reset_mock()

        def stubborn_handler(req):
            body = json.loads(req.content)
            fallback_requests.append(body)
            if body.get("tool_choice") != "none":
                call_id = f"stubborn-{len(fallback_requests)}"
                reply = completion(None, finish="tool_calls", tool_calls=[{
                    "id": call_id, "type": "function",
                    "function": {"name": "fetch_html_pages", "arguments": '{"urls":["https://example.org/doc"]}'},
                }])
            else:
                reply = completion('{"approved":true}')
            return httpx.Response(200, json=reply)

        async with chat(stubborn_handler, fetch_html=fetch_html) as session:
            thread = await session.start_thread("Work.", "worker-model", worker=True)
            result = await session.run_turn(thread, "Implement.", VERDICT, None)
            session.release_thread(thread)
        self.assertEqual(result, {"approved": True})
        self.assertEqual(fetch_html.call_count, 3)
        self.assertEqual(len(fallback_requests), 5)
        self.assertTrue(all(req["tools"] == fallback_requests[0]["tools"] for req in fallback_requests))
        self.assertTrue(all("tool_choice" not in req for req in fallback_requests[:-1]))
        self.assertEqual(fallback_requests[-1]["tool_choice"], "none")
        self.assertEqual(fallback_requests[-1]["messages"], fallback_requests[-2]["messages"])

        def reject_tool_choice(req):
            body = json.loads(req.content)
            if body.get("tool_choice") == "none":
                return httpx.Response(400, json={"error": {"message": "tool_choice unsupported"}})
            return httpx.Response(200, json=completion('{"ok":true}'))

        async with chat(reject_tool_choice, fetch_html=fetch_html) as session:
            with self.assertRaisesRegex(ApiError, "HTTP 400"):
                await session.check_structured_output("worker-model", worker=True)

    async def test_capability_probe_checks_research_tools_with_structured_output(self):
        requests = []
        search = Mock()

        def handler(request):
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                reply = completion(None, finish="tool_calls", tool_calls=[{
                    "id": "probe-call", "type": "function", "function": {
                        "name": "search_experiments", "arguments": '{"query":"AVGRS_PROBE"}',
                    },
                }])
                return httpx.Response(200, json=reply)
            return httpx.Response(200, json=completion("Not valid JSON"))

        async with chat(handler, search=search) as session:
            with self.assertRaisesRegex(ApiError, "not valid JSON"):
                await session.check_research_tools("research-model")
        first, follow_up = requests
        self.assertEqual(first["tools"], follow_up["tools"])
        self.assertEqual(first["response_format"], follow_up["response_format"])
        self.assertEqual(first["response_format"]["type"], "json_schema")
        search.assert_not_called()

    async def test_capability_probe_stops_if_provider_rejects_tool_results(self):
        requests = []
        search = Mock()

        def handler(request):
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                reply = completion(None, finish="tool_calls", tool_calls=[{
                    "id": "probe-call", "type": "function", "function": {
                        "name": "search_experiments", "arguments": '{"query":"AVGRS_PROBE"}',
                    },
                }])
                return httpx.Response(200, json=reply)
            return httpx.Response(400)

        async with chat(handler, search=search) as session:
            with self.assertRaisesRegex(ApiError, "HTTP 400"):
                await session.check_capabilities("research-model", "worker-model")

        first, follow_up = requests
        tool_result = follow_up["messages"][-1]
        self.assertEqual(tool_result["role"], "tool")
        self.assertEqual(tool_result["tool_call_id"], "probe-call")
        self.assertEqual(json.loads(tool_result["content"])["query"], "AVGRS_PROBE")
        self.assertEqual(first["tools"], follow_up["tools"])
        search.assert_not_called()

    async def test_rate_limit_retry_replays_only_the_request(self):
        requests = []

        def handler(request):
            requests.append(request.content)
            if len(requests) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json=completion('{"approved":true}'))

        async with chat(handler) as session:
            self.assertEqual(await review(session), {"approved": True})
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])

    async def test_exhausted_retries_and_ambiguous_timeout(self):
        busy = Mock(side_effect=lambda req: httpx.Response(503, headers={"Retry-After": "0"}))
        async with chat(busy) as session:
            with self.assertRaisesRegex(ApiError, "503"):
                await review(session)
        self.assertEqual(busy.call_count, 3)

        timed_out = Mock(side_effect=httpx.ReadTimeout("unknown whether inference completed"))
        async with chat(timed_out) as session:
            with self.assertRaises(ApiError):
                await review(session)
        timed_out.assert_called_once()

    async def test_duplicate_call_ids_do_not_dispatch_partial_search(self):
        call = {"type": "function", "id": "same",
                "function": {"name": "search_experiments", "arguments": '{"query":"replay"}'}}
        reply = completion(None, finish="tool_calls", tool_calls=[call, call])
        search = Mock()
        async with chat(lambda req: httpx.Response(200, json=reply), search=search) as session:
            thread = await session.start_thread("Research.", "test-model", researcher=True)
            with self.assertRaises(ApiError):
                await session.run_turn(thread, "Review.", VERDICT)
            session.release_thread(thread)
        search.assert_not_called()

    async def test_auth_errors_and_redirects_stop_at_configured_origin(self):
        for status in (401, 302):
            with self.subTest(status=status):
                origins = []

                def handler(request, captured=origins, code=status):
                    captured.append(request.url.host)
                    return httpx.Response(code, headers={"Location": "https://another.example/v1"},
                                          json={"error": {"message": f"upstream echoed key {KEY}"}})

                async with chat(handler) as session:
                    with self.assertRaises(ApiError) as failure:
                        await review(session)
                self.assertEqual(origins, ["openrouter.ai"])
                self.assertNotIn(KEY, str(failure.exception))

    async def test_cancelled_request_is_not_retried(self):
        started = asyncio.Event()
        requests = []

        async def wait_for_reply(request):
            requests.append(request)
            started.set()
            await asyncio.Future()

        async with chat(wait_for_reply) as session:
            task = asyncio.create_task(review(session))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
            finally:
                task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(requests), 1)

    async def test_incomplete_completion_reports_finish_reason_and_token_counts(self):
        cases = [
            (
                {
                    "choices": [{
                        "finish_reason": "length",
                        "native_finish_reason": "MAX_TOKENS",
                        "message": {"role": "assistant", "content": '{"approved":'},
                    }],
                    "usage": {
                        "prompt_tokens": 50000,
                        "completion_tokens": 8192,
                        "completion_tokens_details": {"reasoning_tokens": 7900},
                    },
                },
                "Incomplete chat completion (finish_reason=length, native_finish_reason=MAX_TOKENS, "
                "completion_tokens=8192/8192, reasoning_tokens=7900)",
            ),
            (
                {
                    "choices": [{
                        "finish_reason": "content_filter",
                        "native_finish_reason": "SAFETY",
                        "message": {"role": "assistant", "content": ""},
                    }],
                },
                "Incomplete chat completion (finish_reason=content_filter, native_finish_reason=SAFETY)",
            ),
            (
                {
                    "choices": [{
                        "finish_reason": None,
                        "native_finish_reason": "unsafe secret echo with spaces",
                        "message": {"role": "assistant", "content": ""},
                    }],
                },
                "Incomplete chat completion (finish_reason=none)",
            ),
        ]
        for payload, expected in cases:
            with self.subTest(expected=expected):
                async with chat(lambda req, body=payload: httpx.Response(200, json=body)) as session:
                    with self.assertRaises(ApiError) as failure:
                        await review(session)
                self.assertEqual(str(failure.exception), expected)


if __name__ == "__main__":
    unittest.main()
