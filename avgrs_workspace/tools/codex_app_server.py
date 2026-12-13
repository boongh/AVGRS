"""Minimal stdio client for the local Codex App Server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass, field

from ._common import AgentError as CodexError
from .agent_limits import FINAL_ANSWER, AgentBudget, tool_instructions
from .review_source import READ_REVIEW_SOURCE
from .token_stats import count, current_recorder
from .tool_pages import OUTPUT_NOTICE, PAGE_NAME, PAGE_TOOL

READ_ONLY_PROFILE = "avgrs_read_only"


def _build_dynamic_tools(
    researcher,
    worker,
    *,
    has_external_search,
    has_fetch_html,
    has_lit_context=False,
    verifier=False,
):
    tools = []
    if researcher:
        tools.append({
            "name": "search_experiments",
            "description": "Read-only keyword search over AVGRS experiments and cached literature.",
            "inputSchema": {
                "type": "object", "properties": {"query": {"type": "string"}},
                "required": ["query"], "additionalProperties": False,
            },
        })
        if has_lit_context:
            tools.append({
                "name": "get_literature_context",
                "description": (
                    "Read-only N-hop traversal of the AVGRS literature graph starting from a lit_id. "
                    "Returns neighboring literature records, typed literature_edges, and linked experiments."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "lit_id": {"type": "string"},
                        "hops": {"type": "integer"},
                        "max_nodes": {"type": "integer"},
                    },
                    "required": ["lit_id"],
                    "additionalProperties": False,
                },
            })
        if has_external_search:
            tools.append({
                "name": "search_external_literature",
                "description": (
                    "Search external free preprint and paper aggregators (arXiv, TechRxiv, Semantic Scholar, "
                    "OpenAlex, Europe PMC, Crossref). Returns metadata, abstracts, and HTML URLs "
                    "(such as https://arxiv.org/html/<id>) that can be read with fetch_html_pages."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "sources": {"type": "array", "items": {"type": "string"}},
                        "limit": {"type": "integer"},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            })
        if has_fetch_html:
            tools.append({
                "name": "fetch_html_pages",
                "description": (
                    "Fetch one or more non-PDF HTML web or literature pages (e.g., arXiv experimental HTML "
                    "https://arxiv.org/html/<id>, PMC HTML, or PyTorch/Python documentation pages), strip HTML tags, "
                    "and return plain text via the local read-through cache. ONLY useful for pages likely NOT to be "
                    "PDF (do not pass URLs ending with .pdf)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "urls": {"type": "array", "items": {"type": "string"}},
                        "max_chars": {"type": "integer"},
                    },
                    "required": ["urls"],
                    "additionalProperties": False,
                },
            })
    elif worker and has_fetch_html:
        tools.append({
            "name": "fetch_html_pages",
            "description": (
                "Fetch one or more non-PDF HTML web or literature pages (e.g., arXiv experimental HTML "
                "https://arxiv.org/html/<id>, PMC HTML, or PyTorch/Python documentation pages), strip HTML tags, "
                "and return plain text via the local read-through cache. ONLY useful for pages likely NOT to be "
                "PDF (do not pass URLs ending with .pdf)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "max_chars": {"type": "integer"},
                },
                "required": ["urls"],
                "additionalProperties": False,
            },
        })
    elif verifier:
        tools.append(READ_REVIEW_SOURCE)
    if tools:
        tools.append(PAGE_TOOL)
    return tools


def _validate_codex_tool_args(tool_name, arguments):
    if not isinstance(arguments, dict):
        return None
    if tool_name == "search_experiments":
        if arguments.keys() != {"query"} or not isinstance(arguments["query"], str):
            return None
        query = arguments["query"].strip()
        return {"query": query} if 0 < len(query) <= 500 else None
    if tool_name == "get_literature_context":
        if set(arguments) - {"lit_id", "hops", "max_nodes"} or "lit_id" not in arguments:
            return None
        if not isinstance(arguments["lit_id"], str):
            return None
        lit_id = arguments["lit_id"].strip()
        if not 0 < len(lit_id) <= 64:
            return None
        cleaned = {"lit_id": lit_id, "hops": 1, "max_nodes": 15}
        if "hops" in arguments:
            hops = arguments["hops"]
            if type(hops) is not int or not 0 <= hops <= 3:
                return None
            cleaned["hops"] = hops
        if "max_nodes" in arguments:
            max_nodes = arguments["max_nodes"]
            if type(max_nodes) is not int or not 1 <= max_nodes <= 30:
                return None
            cleaned["max_nodes"] = max_nodes
        return cleaned
    if tool_name == "search_external_literature":
        if set(arguments) - {"query", "sources", "limit"} or "query" not in arguments:
            return None
        if not isinstance(arguments["query"], str):
            return None
        query = arguments["query"].strip()
        if not 0 < len(query) <= 500:
            return None
        cleaned = {"query": query, "sources": None, "limit": 5}
        if "sources" in arguments:
            sources = arguments["sources"]
            if not isinstance(sources, list) or not all(isinstance(s, str) and s.strip() for s in sources):
                return None
            cleaned["sources"] = [s.strip() for s in sources] or None
        if "limit" in arguments:
            limit = arguments["limit"]
            if type(limit) is not int or not 1 <= limit <= 20:
                return None
            cleaned["limit"] = limit
        return cleaned
    if tool_name == "fetch_html_pages":
        if set(arguments) - {"urls", "max_chars"} or "urls" not in arguments:
            return None
        urls = arguments["urls"]
        if not isinstance(urls, list) or not 1 <= len(urls) <= 5:
            return None
        cleaned_urls = []
        for url in urls:
            if not isinstance(url, str) or not 0 < len(url.strip()) <= 2000:
                return None
            cleaned_urls.append(url.strip())
        cleaned = {"urls": cleaned_urls, "max_chars": None}
        if "max_chars" in arguments:
            max_chars = arguments["max_chars"]
            if type(max_chars) is not int or not 500 <= max_chars <= 5 * 1024 * 1024:
                return None
            cleaned["max_chars"] = max_chars
        return cleaned
    return None


@dataclass
class _ThreadUsage:
    record: Callable[..., None]
    model: str
    reasoning_effort: str
    totals: list[int | None] = field(default_factory=lambda: [None] * 3)


class CodexAppServer:
    def __init__(self, executable, cwd, search, *, external_search=None, fetch_html=None, lit_context=None, config=None):
        self.config = config or {}
        self.budgets = {}
        self.reply_totals = {}
        self.denied_replies = {}
        self.executable = executable
        self.cwd = cwd
        self.search = search
        self.external_search = external_search
        self.fetch_html = fetch_html
        self.lit_context = lit_context
        self.process = None
        self.reader = None
        self.pending = {}
        self.turn_events = {}
        self.search_threads = set()
        self.thread_tools: dict[str, set[str]] = {}
        self.review_sources = {}
        self.thread_usage = {}
        self.request_id = 0
        self.failure = None

    async def __aenter__(self):
        try:
            env = dict(os.environ)
            for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
                env.pop(name, None)
            workspace = json.dumps(os.path.realpath(self.cwd), ensure_ascii=False)
            permissions = (
                f'permissions.{READ_ONLY_PROFILE}='
                f'{{filesystem={{":minimal"="read", {workspace}="read"}}, network={{enabled=false}}}}'
            )
            self.process = await asyncio.create_subprocess_exec(
                self.executable, "app-server", "--listen", "stdio://",
                "-c", 'forced_login_method="chatgpt"',
                "-c", 'model_provider="openai"',
                "-c", 'approval_policy="never"',
                "-c", 'sandbox_mode="read-only"',
                "-c", permissions,
                "-c", "features.shell_tool=false",
                "-c", "features.view_image=false",
                "-c", "features.apps=false",
                "-c", "features.hooks=false",
                "-c", "features.multi_agent=false",
                "-c", "features.remote_plugin=false",
                "-c", "mcp_servers={}",
                "-c", "plugins={}",
                cwd=self.cwd, env=env, limit=4 * 1024 * 1024,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                start_new_session=os.name == "posix",
            )
            self.reader = asyncio.create_task(self.read_messages())
            await self.request("initialize", {
                "clientInfo": {"name": "avgrs", "title": "AVGRS", "version": "0.1.0"},
                "capabilities": {
                    "experimentalApi": True,
                    "optOutNotificationMethods": ["item/agentMessage/delta"],
                },
            })
            await self.send({"method": "initialized"})
            account = (await self.request("account/read", {"refreshToken": False})).get("account")
            if not account or account.get("type") != "chatgpt":
                raise CodexError("Codex requires ChatGPT OAuth. Run codex login in this environment.")
            return self
        except BaseException:
            await self.close()
            raise

    async def __aexit__(self, *_):
        await self.close()

    async def close(self):
        try:
            if self.process and self.process.returncode is None:
                # Keep reading until the server exits so its stdout can drain.
                self.process.stdin.close()
                try:
                    await asyncio.wait_for(self.process.wait(), 3)
                except (TimeoutError, asyncio.CancelledError) as exc:
                    with contextlib.suppress(ProcessLookupError):
                        if os.name == "posix":
                            os.killpg(self.process.pid, signal.SIGKILL)
                        else:
                            self.process.kill()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.process.wait(), 2)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
        finally:
            if self.reader:
                self.reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.reader

    async def send(self, message):
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params):
        if self.failure:
            raise self.failure
        self.request_id += 1
        request_id = self.request_id
        response = asyncio.get_running_loop().create_future()
        self.pending[request_id] = response
        try:
            await self.send({"id": request_id, "method": method, "params": params})
            try:
                return await asyncio.wait_for(response, 60)
            except TimeoutError as exc:
                raise CodexError(f"Timed out waiting for {method}") from exc
        finally:
            self.pending.pop(request_id, None)

    async def read_messages(self):
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                method = message.get("method")
                if "id" in message:
                    if method:
                        await self.handle_server_request(message)
                    elif (future := self.pending.get(message["id"])) is not None and not future.done():
                        if error := message.get("error"):
                            future.set_exception(CodexError(str(error.get("message", "RPC error"))))
                        else:
                            future.set_result(message.get("result", {}))
                elif method == "thread/tokenUsage/updated":
                    params = message.get("params")
                    self.record_usage(params)
                    thread_id = params.get("threadId") if isinstance(params, dict) else None
                    if isinstance(thread_id, str):
                        self._advance_reply(thread_id, params)
                        events = self.turn_events.get(thread_id)
                        if events is not None:
                            events.put_nowait((method, params))
                elif method == "item/started":
                    params = message["params"]
                    if params["item"]["type"] == "webSearch":
                        thread_id = params["threadId"]
                        budget = self.budgets.get(thread_id)
                        if budget and thread_id in self.turn_events and not budget.take_call():
                            self.turn_events[thread_id].put_nowait(("budget/exceeded", params))
                elif method in {"item/completed", "turn/completed"}:
                    params = message["params"]
                    events = self.turn_events.get(params.get("threadId"))
                    if events is not None:
                        events.put_nowait((method, params))
            self.failure = CodexError("Codex App Server closed its stdio connection")
        except Exception as exc:
            self.failure = CodexError(f"Codex App Server protocol error ({type(exc).__name__})")
        if self.failure:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(self.failure)
            for events in self.turn_events.values():
                events.put_nowait(("connection/closed", {}))

    def _advance_reply(self, thread_id, params):
        # App Server groups calls by model response, with usage updates between responses.
        budget = self.budgets.get(thread_id)
        usage = params.get("tokenUsage")
        if not budget or thread_id not in self.turn_events or not isinstance(usage, dict):
            return
        total = usage.get("total")
        if isinstance(total, dict):
            if self.reply_totals.get(thread_id) == total:
                return
            self.reply_totals[thread_id] = total
        budget.next_reply()

    def record_usage(self, params):
        if not isinstance(params, dict) or not isinstance(params.get("threadId"), str):
            return
        thread_id = params["threadId"]
        if thread_id not in self.thread_usage:
            return
        usage = params.get("tokenUsage")
        total = usage.get("total") if isinstance(usage, dict) else None
        if not isinstance(total, dict):
            return
        tracked = self.thread_usage[thread_id]
        previous = tracked.totals
        values = [count(total.get(key)) for key in ("inputTokens", "outputTokens", "cachedInputTokens")]
        deltas = [value - (old or 0) if value is not None and value >= (old or 0) else None
                  for value, old in zip(values, previous)]
        if any(delta for delta in deltas) or (all(old is None for old in previous) and 0 in deltas):
            tracked.record(tracked.model, "Codex App Server", *deltas, reasoning_effort=tracked.reasoning_effort)
        tracked.totals = [
            value if delta is not None else old for value, old, delta in zip(values, previous, deltas)
        ]

    async def _dispatch_tool_call(self, params):
        thread_id = params.get("threadId")
        tool_name = params.get("tool")
        allowed_tools = self.thread_tools.get(thread_id)
        if allowed_tools is None and thread_id in self.search_threads:
            allowed_tools = {"search_experiments"}
        if not allowed_tools or tool_name not in allowed_tools:
            return False, json.dumps({"error": "Tool or arguments are unavailable to this role."})

        budget = self.budgets.get(thread_id)
        if budget:
            if thread_id not in self.turn_events:
                return False, json.dumps({"error": "Tool call outside an active turn."})
            if not budget.take_call():
                if budget.exhausted:
                    # Give the model one reply to recover, then stop repeated tool-only replies.
                    total = self.reply_totals.get(thread_id)
                    if thread_id in self.denied_replies and self.denied_replies[thread_id] != total:
                        self.turn_events[thread_id].put_nowait(("budget/exceeded", params))
                    self.denied_replies[thread_id] = total
                    return False, OUTPUT_NOTICE if not budget.pages.remaining else json.dumps({"error": FINAL_ANSWER})
                return False, json.dumps({"error": "Per-reply tool budget reached. Retry only if needed."})

        if budget is None:
            return False, json.dumps({"error": "No active tool budget."})
        notice = FINAL_ANSWER if budget.exhausted else None
        if tool_name == PAGE_NAME:
            return True, budget.pages.read(params.get("arguments"), notice=notice)
        if tool_name == READ_REVIEW_SOURCE["name"] and (source := self.review_sources.get(thread_id)):
            payload = await asyncio.to_thread(source.lookup, params.get("arguments"))
            return "error" not in payload, budget.pages.render(payload, notice=notice)

        cleaned = _validate_codex_tool_args(tool_name, params.get("arguments"))
        if cleaned is None:
            return False, json.dumps({"error": "Tool or arguments are unavailable to this role."})

        try:
            if tool_name == "search_experiments":
                payload = await asyncio.to_thread(self.search, cleaned["query"])
            elif tool_name == "get_literature_context" and self.lit_context is not None:
                payload = await asyncio.to_thread(
                    self.lit_context,
                    cleaned["lit_id"],
                    hops=cleaned["hops"],
                    max_nodes=cleaned["max_nodes"],
                )
            elif tool_name == "search_external_literature" and self.external_search is not None:
                payload = await asyncio.to_thread(
                    self.external_search,
                    cleaned["query"],
                    sources=cleaned["sources"],
                    limit=cleaned["limit"],
                )
            elif tool_name == "fetch_html_pages" and self.fetch_html is not None:
                payload = await asyncio.to_thread(
                    self.fetch_html,
                    cleaned["urls"],
                    max_chars=cleaned["max_chars"],
                )
            else:
                return False, json.dumps({"error": "Tool or arguments are unavailable to this role."})
        except Exception:
            if tool_name == "search_experiments":
                return False, json.dumps({"error": "The local experiment search failed."})
            return False, json.dumps({"error": f"The {tool_name} tool failed."})

        return True, budget.pages.render(payload, notice=notice)

    async def handle_server_request(self, message):
        params = message.get("params", {})
        response = {"id": message["id"]}
        if message["method"] != "item/tool/call":
            response["error"] = {"code": -32601, "message": "AVGRS does not grant approvals or external requests"}
        else:
            allowed, payload = await self._dispatch_tool_call(params)
            response["result"] = {
                "success": allowed,
                "contentItems": [{"type": "inputText", "text": payload}],
            }
        await self.send(response)

    async def start_thread(self, instructions, model, *, researcher=False, worker=False, verifier=False):
        budget = AgentBudget.for_thread(self.config, researcher=researcher, worker=worker, verifier=verifier)
        params = {
            "cwd": self.cwd, "approvalPolicy": "never", "sandbox": "read-only",
            "ephemeral": True,
            # AVGRS supplies file snapshots and handles tools without a local execution environment.
            "environments": [],
            "config": {"web_search": "cached" if researcher and not budget.exhausted else "disabled"},
        }
        if model:
            params["model"] = model
        dynamic_tools = _build_dynamic_tools(
            researcher,
            worker,
            has_external_search=self.external_search is not None,
            has_fetch_html=self.fetch_html is not None,
            has_lit_context=self.lit_context is not None,
            verifier=verifier,
        )
        if budget.exhausted:
            dynamic_tools = []
        guidance = tool_instructions(
            [tool["name"] for tool in dynamic_tools], cached_search=params["config"]["web_search"] == "cached",
        )
        params["developerInstructions"] = instructions + guidance + budget.instructions()
        if dynamic_tools:
            params["dynamicTools"] = dynamic_tools
        response = await self.request("thread/start", params)
        thread_id = response["thread"]["id"]
        self.budgets[thread_id] = budget
        if record := current_recorder.get():
            self.thread_usage[thread_id] = _ThreadUsage(
                record, response.get("model") or model or "Codex default", response.get("reasoningEffort") or "default",
            )
        self.thread_tools[thread_id] = {tool["name"] for tool in dynamic_tools}
        if researcher:
            self.search_threads.add(thread_id)
        return thread_id

    async def run_turn(self, thread_id, prompt, schema, effort, *, on_first_response=None, review_source=None,
                       correction=False):
        self.budgets[thread_id].begin_turn()
        if correction:
            self.budgets[thread_id].calls = self.budgets[thread_id].max_calls
        events = asyncio.Queue()
        self.turn_events[thread_id] = events
        if review_source:
            self.review_sources[thread_id] = review_source
        # Usage notifications may arrive before turn/start replies. A null effort keeps the thread's setting.
        if effort is not None and (tracked := self.thread_usage.get(thread_id)) is not None:
            tracked.reasoning_effort = effort
        turn_id = None
        try:
            response = await self.request("turn/start", {
                "threadId": thread_id, "input": [{"type": "text", "text": prompt}],
                "effort": effort, "outputSchema": schema, "approvalPolicy": "never",
                "permissions": READ_ONLY_PROFILE,
            })
            turn_id = response["turn"]["id"]
            answer = None
            while True:
                method, params = await events.get()
                if method == "budget/exceeded":
                    raise CodexError("Codex exceeded the tool budget")
                if method == "connection/closed":
                    raise self.failure
                if (method == "thread/tokenUsage/updated" and on_first_response is not None
                        and params.get("turnId") == turn_id):
                    usage = params.get("tokenUsage")
                    last = usage.get("last") if isinstance(usage, dict) else None
                    if isinstance(last, dict) and count(last.get("inputTokens")):
                        on_first_response()
                        on_first_response = None
                if method == "item/completed" and params["turnId"] == turn_id:
                    item = params["item"]
                    if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                        answer = item["text"]
                        if on_first_response is not None:
                            on_first_response()
                            on_first_response = None
                if method == "turn/completed" and params["turn"]["id"] == turn_id:
                    turn = params["turn"]
                    turn_id = None
                    if turn["status"] != "completed":
                        error = turn.get("error") or {}
                        raise CodexError(f"Codex turn {turn['status']}: {error.get('message', '')}")
                    if answer is None:
                        raise CodexError("Codex turn completed without a structured answer")
                    try:
                        return json.loads(answer)
                    except ValueError as exc:
                        raise CodexError("Codex answer is not valid JSON") from exc
        except (asyncio.CancelledError, CodexError):
            if turn_id is not None and not self.failure:
                with contextlib.suppress(CodexError, OSError, TimeoutError):
                    await asyncio.wait_for(
                        self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}), 3,
                    )
            raise
        finally:
            self.review_sources.pop(thread_id, None)
            self.turn_events.pop(thread_id, None)
            self.denied_replies.pop(thread_id, None)

    def release_thread(self, thread_id):
        self.budgets.pop(thread_id, None)
        self.reply_totals.pop(thread_id, None)
        tracked = self.thread_usage.pop(thread_id, None)
        if tracked is not None and all(value is None for value in tracked.totals):
            tracked.record(tracked.model, "Codex App Server", None, None, reasoning_effort=tracked.reasoning_effort)
        self.thread_tools.pop(thread_id, None)
        self.search_threads.discard(thread_id)
