"""ACP v1 stdio transport for the Antigravity CLI."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import sys
import tempfile
from pathlib import Path

from tools._common import AgentError, load_config
from tools.agent_limits import AgentBudget, tool_instructions
from tools.agent_loop import validate_answer
from tools.agy_mcp import role_tools

MAX_MESSAGE_BYTES = 4 * 1024 * 1024
RESULT_START = "<avgrs_result>"
RESULT_END = "</avgrs_result>"
_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return stripped


def _response_preview(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= 320:
        return collapsed
    return f"{collapsed[:200]} ... {collapsed[-100:]}"


def _extract_acp_json(text: str):
    """Extract a JSON value from raw text, <avgrs_result> tags, markdown fences, or prose."""
    stripped = text.strip()
    if not stripped:
        raise AgentError("Antigravity returned an empty response")
    for candidate in (stripped, _strip_code_fence(stripped)):
        try:
            return json.loads(candidate)
        except ValueError:
            pass
    before_end, ending, _ = text.rpartition(RESULT_END)
    if ending:
        _, opening, body = before_end.rpartition(RESULT_START)
        if opening:
            try:
                return json.loads(_strip_code_fence(body))
            except ValueError as exc:
                raise AgentError(f"Invalid JSON inside {RESULT_START}...{RESULT_END}: {exc}") from exc
    matches = _FENCE_RE.findall(text)
    for block in reversed(matches):
        try:
            return json.loads(block.strip())
        except ValueError:
            continue
    # Fallback: scan forward for the last top-level valid JSON object embedded in prose.
    decoder = json.JSONDecoder()
    last_obj = None
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            break
        try:
            value, end = decoder.raw_decode(text, idx)
            if isinstance(value, dict):
                last_obj = value
                pos = end
                continue
        except ValueError:
            pass
        pos = idx + 1
    if last_obj is not None:
        return last_obj
    raise AgentError(
        f"Expected valid JSON inside {RESULT_START}...{RESULT_END} tags "
        f"(got: {_response_preview(text)!r})"
    )


class AcpSession:
    def __init__(self, process, allowed_tools):
        self.process = process
        self.allowed_tools = allowed_tools
        self.stderr_task = asyncio.create_task(self.drain(process.stderr))
        self.request_id = 0
        self.session_id = None
        self.settings = {}

    @staticmethod
    async def drain(stream):
        while await stream.read(8192):
            pass

    async def send(self, **message):
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await self.process.stdin.drain()

    async def handle_request(self, message):
        request_id, method = message["id"], message.get("method")
        if method != "session/request_permission":
            await self.send(id=request_id, error={"code": -32601, "message": "Client method unavailable"})
            return
        params = message.get("params") or {}
        tool = params.get("toolCall") or {}
        outcome = {"outcome": "cancelled"}
        if params.get("sessionId") == self.session_id:
            title = tool.get("title")
            scoped = (isinstance(title, str) and title in self.allowed_tools
                      and tool.get("kind") in {None, "fetch", "search", "read", "other"})
            decision = "allow_once" if scoped else "reject_once"
            once = next((option for option in params.get("options", [])
                         if option.get("kind") == decision), None)
            if once:
                outcome = {"outcome": "selected", "optionId": once["optionId"]}
        await self.send(id=request_id, result={"outcome": outcome})

    async def request(self, method, params, chunks=None, *, on_first_response=None):
        self.request_id += 1
        request_id = self.request_id
        await self.send(id=request_id, method=method, params=params)
        size = 0
        while True:
            try:
                line = await self.process.stdout.readline()
                message = json.loads(line) if line else None
            except ValueError as exc:
                raise AgentError("Antigravity emitted an invalid ACP message") from exc
            if message is None:
                raise AgentError(f"Antigravity closed ACP while handling {method}")
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise AgentError("Antigravity emitted an invalid ACP message")
            if "method" in message:
                if "id" in message:
                    await self.handle_request(message)
                elif chunks is not None and message["method"] == "session/update":
                    update_params = message.get("params") or {}
                    update = update_params.get("update") or {}
                    if update_params.get("sessionId") != self.session_id:
                        continue
                    if update.get("sessionUpdate") == "tool_call" and on_first_response is not None:
                        on_first_response()
                        on_first_response = None
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        content = update.get("content") or {}
                        if content.get("type") == "text" and isinstance(content.get("text"), str):
                            size += len(content["text"].encode())
                            if size > MAX_MESSAGE_BYTES:
                                raise AgentError("Antigravity answer exceeded the ACP output limit")
                            chunks.append(content["text"])
                continue
            if message.get("id") != request_id:
                raise AgentError("Antigravity returned an unexpected ACP response ID")
            if error := message.get("error"):
                if error.get("code") == -32000:
                    raise AgentError("Antigravity authentication required. Run agy acp --login in the container.")
                raise AgentError(f"Antigravity {method}: {error.get('message', 'ACP request failed')}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise AgentError(f"Antigravity {method} returned an invalid result")
            if on_first_response is not None and chunks:
                on_first_response()
            return result

    async def start(self, cwd, model, mcp_servers=()):
        initialized = await self.request("initialize", {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "avgrs", "version": "1.0"},
        })
        if initialized.get("protocolVersion") != 1:
            raise AgentError("Antigravity did not negotiate ACP v1")
        self.settings = await self.request("session/new", {"cwd": str(cwd), "mcpServers": list(mcp_servers)})
        self.session_id = self.settings.get("sessionId")
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise AgentError("Antigravity did not return an ACP session ID")
        if model:
            await self.select_model(model)

    async def select_model(self, model):
        if await self.select_config({"model"}, model):
            return
        models = self.settings.get("models") or {}
        available = models.get("availableModels") or []
        matches = [choice["modelId"] for choice in available
                   if model in (choice.get("modelId"), choice.get("name"))]
        if len(matches) != 1:
            raise AgentError(f"Antigravity did not advertise an unambiguous model {model!r}")
        if matches[0] != models.get("currentModelId"):
            await self.request("session/set_model", {"sessionId": self.session_id, "modelId": matches[0]})

    async def select_config(self, keys, value):
        for option in self.settings.get("configOptions") or []:
            if option.get("category") not in keys and option.get("id") not in keys:
                continue
            choices = [choice for group in option.get("options", []) for choice in group.get("options", [group])]
            matches = [choice["value"] for choice in choices
                       if value in (choice.get("value"), choice.get("name"))]
            if len(matches) != 1:
                raise AgentError(f"Antigravity did not advertise an unambiguous {option['id']} value {value!r}")
            if option.get("currentValue") != matches[0]:
                updated = await self.request("session/set_config_option", {
                    "sessionId": self.session_id, "configId": option["id"], "value": matches[0],
                })
                self.settings.update(updated)
                selected = next((item.get("currentValue") for item in updated.get("configOptions", [])
                                 if item.get("id") == option["id"]), None)
                if selected != matches[0]:
                    raise AgentError(f"Antigravity did not apply {option['id']} value {value!r}")
            return True
        return False

    async def prompt(self, prompt, *, on_first_response=None):
        chunks = []
        try:
            outcome = await self.request("session/prompt", {
                "sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt}],
            }, chunks=chunks, on_first_response=on_first_response)
        except asyncio.CancelledError:
            with contextlib.suppress(OSError, TimeoutError):
                await asyncio.wait_for(self.send(method="session/cancel", params={"sessionId": self.session_id}), 1)
            raise
        if outcome.get("stopReason") != "end_turn":
            raise AgentError(f"Antigravity stopped before completing the answer: {outcome.get('stopReason', 'unknown')}")
        return "".join(chunks)

    async def close(self):
        self.process.stdin.close()
        stdout_task = asyncio.create_task(self.drain(self.process.stdout))
        try:
            await asyncio.wait_for(self.process.wait(), 2)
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
            for task in (stdout_task, self.stderr_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


class AgyAcp:
    def __init__(self, executable, scratch, workspace):
        self.executable = executable
        self.scratch = scratch
        self.workspace = workspace
        self.config = load_config(workspace)
        self.sessions = {}
        self.review_scopes = {}

    async def start_thread(self, instructions, model, *, researcher=False, worker=False, verifier=False, probe=False):
        role = "researcher" if researcher else "worker" if worker else "verifier" if verifier else "analysis"
        budget = AgentBudget.for_role(self.config, "synthesizer" if role == "analysis" else role)
        names = [tool["name"] for tool in role_tools(role)] if budget.pages.remaining and not probe else []
        scoped_tools = [f"mcp_avgrs_{name}" for name in names]
        instructions += tool_instructions(names, prefix="mcp_avgrs_")
        if names:
            instructions += budget.output_instructions()
        # A unique MCP scope prevents concurrent sessions from sharing cursors or turn resets.
        cwd = Path(tempfile.mkdtemp(prefix=f"{role}-", dir=self.scratch))
        agents = cwd / ".agents" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        frontmatter = {
            "name": "avgrs-acp", "description": "AVGRS role with scoped evidence tools",
            "model": "flash" if worker else "pro", "mainAgent": True, "subagent": False,
            # Frontmatter `tools` only accepts built-in native tools; MCP tools are
            # injected dynamically from the `avgrs` server passed in session/new.
            "tools": ["ask_permission"], "commandExecutionPolicy": "off",
        }
        profile = agents / "avgrs-acp.md"
        if not profile.exists():
            profile.write_text(
                "---\n" + "\n".join(f"{k}: {json.dumps(v)}" for k, v in frontmatter.items())
                + f"\n---\n\n{instructions}\n", encoding="utf-8",
            )
        mcp_script = str(Path(__file__).with_name("agy_mcp.py").resolve())
        mcp_args = [mcp_script, str(self.workspace), role]
        review_scope = cwd / "turn.json"
        mcp_args.append(str(review_scope))
        mcp_config = agents.parent / "mcp_config.json"
        if names and not mcp_config.exists():
            config = {"mcpServers": {"avgrs": {
                "command": sys.executable,
                "args": mcp_args,
                "enabledTools": names, "tools": {name: {"eager": True} for name in names},
            }}}
            mcp_config.write_text(json.dumps(config), encoding="utf-8")
        mcp_servers = (
            [{"name": "avgrs", "command": sys.executable, "args": mcp_args, "env": []}]
            if names else []
        )
        process = await asyncio.create_subprocess_exec(
            self.executable, "acp", "--agent", "avgrs-acp", "--sandbox", cwd=cwd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=MAX_MESSAGE_BYTES,
            start_new_session=os.name == "posix",
        )
        allowed = set(scoped_tools) | {f"avgrs/{name}" for name in names} | set(names)
        session = AcpSession(process, allowed)
        try:
            await session.start(cwd, model, mcp_servers=mcp_servers)
            if session.session_id in self.sessions:
                raise AgentError("Antigravity duplicated an active ACP session ID")
        except BaseException:
            await session.close()
            raise
        self.sessions[session.session_id] = (session, False)
        self.review_scopes[session.session_id] = review_scope
        return session.session_id

    async def run_turn(self, thread_id, prompt, schema, effort=None, *, on_first_response=None,
                       review_source=None, correction=False):
        session, started = self.sessions[thread_id]
        if correction:
            session.allowed_tools = set()
        scope = self.review_scopes[thread_id]
        data = {"turn": os.urandom(16).hex(), "disabled": correction}
        if review_source is not None:
            data.update(repo=str(review_source.repo), candidate=review_source.candidate, seed=review_source.seed)
        staged = scope.with_suffix(".tmp")
        staged.write_text(json.dumps(data), encoding="utf-8")
        staged.replace(scope)
        if not started:
            if effort and not await session.select_config({"thought_level", "effort", "thinking"}, effort):
                raise AgentError(
                    f"Antigravity did not expose a selector for reasoning effort {effort!r}. "
                    "Set this tier's effort to null in config.yaml to use the model's default or selected variant."
                )
            self.sessions[thread_id] = (session, True)
            contract = (
                "Return one raw JSON value enclosed in <avgrs_result> and </avgrs_result> "
                "(no markdown code fences inside the tags, and include every required key, using null for nullable fields). "
                f"Use this JSON Schema unless a later correction supplies a replacement:\n{json.dumps(schema)}"
            )
            prompt = f"{contract}\n\n{prompt}"
        for attempt in range(2):
            response_options = {"on_first_response": on_first_response} if on_first_response else {}
            text = await session.prompt(prompt, **response_options)
            on_first_response = None
            try:
                value = _extract_acp_json(text)
                validate_answer(value, schema)
                return value
            except (ValueError, AgentError) as exc:
                if attempt:
                    raise AgentError(
                        f"Antigravity returned an invalid structured answer after a repair turn: {exc}"
                    ) from None
                prompt = (
                    f"Your previous response could not be accepted: {exc}. "
                    "Return only the complete result matching the required JSON schema "
                    "in <avgrs_result> and </avgrs_result> tags with no markdown code fences."
                )

    async def release_thread(self, thread_id):
        session, _ = self.sessions.pop(thread_id)
        try:
            await session.close()
        finally:
            if scope := self.review_scopes.pop(thread_id, None):
                scope.unlink(missing_ok=True)
