"""Minimal stdio client for the local Codex App Server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os

from ._common import AgentError as CodexError


class CodexAppServer:
    def __init__(self, executable, cwd, search):
        self.executable = executable
        self.cwd = cwd
        self.search = search
        self.process = None
        self.reader = None
        self.pending = {}
        self.turn_events = {}
        self.search_threads = set()
        self.request_id = 0
        self.failure = None

    async def __aenter__(self):
        try:
            env = dict(os.environ)
            for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
                env.pop(name, None)
            self.process = await asyncio.create_subprocess_exec(
                self.executable, "app-server", "--listen", "stdio://",
                "-c", 'forced_login_method="chatgpt"',
                "-c", 'model_provider="openai"',
                "-c", 'approval_policy="never"',
                "-c", 'sandbox_mode="read-only"',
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
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        self.process.kill()
                    await self.process.wait()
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

    async def handle_server_request(self, message):
        params = message.get("params", {})
        response = {"id": message["id"]}
        if message["method"] != "item/tool/call":
            response["error"] = {"code": -32601, "message": "AVGRS does not grant approvals or external requests"}
        else:
            query = params.get("arguments", {}).get("query") if isinstance(params.get("arguments"), dict) else None
            allowed = (params.get("threadId") in self.search_threads and params.get("tool") == "search_experiments"
                       and isinstance(query, str) and 0 < len(query.strip()) <= 500)
            if allowed:
                try:
                    payload = await asyncio.to_thread(self.search, query.strip())
                except Exception:
                    allowed = False
                    payload = "The local experiment search failed."
            else:
                payload = "Tool or arguments are unavailable to this role."
            response["result"] = {
                "success": allowed,
                "contentItems": [{"type": "inputText", "text": payload}],
            }
        await self.send(response)

    async def start_thread(self, instructions, model, *, researcher=False):
        params = {
            "cwd": self.cwd, "approvalPolicy": "never", "sandbox": "read-only",
            "ephemeral": True, "developerInstructions": instructions,
            "config": {"web_search": "cached" if researcher else "disabled"},
        }
        if model:
            params["model"] = model
        if researcher:
            params["dynamicTools"] = [{
                "name": "search_experiments",
                "description": "Read-only keyword search over AVGRS experiments and cached literature.",
                "inputSchema": {
                    "type": "object", "properties": {"query": {"type": "string"}},
                    "required": ["query"], "additionalProperties": False,
                },
            }]
        thread_id = (await self.request("thread/start", params))["thread"]["id"]
        if researcher:
            self.search_threads.add(thread_id)
        return thread_id

    async def run_turn(self, thread_id, prompt, schema, effort):
        events = asyncio.Queue()
        self.turn_events[thread_id] = events
        turn_id = None
        try:
            response = await self.request("turn/start", {
                "threadId": thread_id, "input": [{"type": "text", "text": prompt}],
                "effort": effort, "outputSchema": schema, "approvalPolicy": "never",
                "sandboxPolicy": {
                    "type": "readOnly",
                    "access": {"type": "restricted", "includePlatformDefaults": True,
                               "readableRoots": [self.cwd]},
                },
            })
            turn_id = response["turn"]["id"]
            answer = None
            while True:
                method, params = await events.get()
                if method == "connection/closed":
                    raise self.failure
                if method == "item/completed" and params["turnId"] == turn_id:
                    item = params["item"]
                    if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                        answer = item["text"]
                if method == "turn/completed" and params["turn"]["id"] == turn_id:
                    turn = params["turn"]
                    if turn["status"] != "completed":
                        error = turn.get("error") or {}
                        raise CodexError(f"Codex turn {turn['status']}: {error.get('message', '')}")
                    if answer is None:
                        raise CodexError("Codex turn completed without a structured answer")
                    try:
                        return json.loads(answer)
                    except ValueError as exc:
                        raise CodexError("Codex answer is not valid JSON") from exc
        except asyncio.CancelledError:
            if turn_id is not None:
                with contextlib.suppress(CodexError, OSError, TimeoutError):
                    await asyncio.wait_for(
                        self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}), 3,
                    )
            raise
        finally:
            self.turn_events.pop(thread_id, None)

    def release_thread(self, thread_id):
        self.search_threads.discard(thread_id)
