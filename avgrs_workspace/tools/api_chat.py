"""Asynchronous OpenAI-compatible Chat Completions client for scoped AVGRS role sessions."""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from ipaddress import ip_address

import httpx

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SEARCH_CHARS = 16_000
HTTP_ERRORS = {
    400: "check the model's support for the requested parameters and context size",
    401: "check the configured API key",
    402: "check available API credit",
    403: "check model access and account policy",
    404: "check the endpoint, model ID and routing requirements",
    413: "request exceeded the provider's input limit",
    429: "rate limit reached",
}
SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search_experiments",
        "description": "Search local AVGRS experiments and cached literature by keyword.",
        "parameters": {
            "type": "object", "properties": {"query": {"type": "string"}},
            "required": ["query"], "additionalProperties": False,
        },
    },
}


class ApiError(RuntimeError):
    """A request failed or the endpoint returned an unusable answer."""


@dataclass
class Conversation:
    model: str
    messages: list[dict]
    researcher: bool


def endpoint_url(base_url):
    try:
        url = httpx.URL(base_url.rstrip("/"))
    except httpx.InvalidURL as exc:
        raise ValueError("Invalid API base URL") from exc
    if not url.host or url.userinfo or url.query or url.fragment or "\\" in base_url:
        raise ValueError("API base URL must contain a host and no credentials, query or fragment")
    try:
        loopback = ip_address(url.host).is_loopback
    except ValueError:
        loopback = url.host == "localhost"
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ValueError("API base URL requires HTTPS, except for HTTP on loopback")
    return str(url).rstrip("/")


def retry_delay(header, attempt):
    if header:
        try:
            delay = float(header)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                delay = None
        if delay is not None and math.isfinite(delay):
            if delay > 30:
                raise ApiError("Provider requested a retry delay exceeding the 30s retry window")
            return max(0.0, delay)
    return 2 ** attempt


def read_json(raw, label):
    """Reject ambiguous objects and nonstandard constants before trusting a verdict."""
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate object key")
        return result

    def reject_constant(_):
        raise ValueError("nonstandard constant")

    try:
        if isinstance(raw, bytearray):
            raw = raw.decode("utf-8")
        if not isinstance(raw, str):
            raise TypeError("expected JSON text")
        return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ApiError(f"{label} is not valid JSON") from exc


def read_queries(message):
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or not 1 <= len(calls) <= 4:
        raise ApiError("Expected one to four researcher tool calls")
    queries = {}
    for call in calls:
        if not isinstance(call, dict) or call.get("type") != "function":
            raise ApiError("Invalid researcher tool call")
        ident = call.get("id")
        if not isinstance(ident, str) or not ident.strip() or ident in queries:
            raise ApiError("Missing or duplicate tool call ID")
        function = call.get("function")
        if not isinstance(function, dict) or function.get("name") != "search_experiments":
            raise ApiError("Unknown researcher tool")
        args = read_json(function.get("arguments"), "Search arguments")
        if not isinstance(args, dict) or args.keys() != {"query"} or not isinstance(args["query"], str):
            raise ApiError("Expected a single string query for search_experiments")
        query = args["query"].strip()
        if not 0 < len(query) <= 500:
            raise ApiError("Search query must contain 1 to 500 characters")
        queries[ident] = query
    return queries


class ApiChat:
    def __init__(self, base_url, api_key, search, *, zdr=False, max_tokens=8192, timeout=120.0):
        self.base_url = endpoint_url(base_url)
        self.is_openrouter = self.base_url == OPENROUTER_BASE_URL
        if zdr and not self.is_openrouter:
            raise ValueError("Zero data retention routing requires the OpenRouter endpoint")
        if not api_key or not api_key.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in api_key):
            raise ValueError("Expected a nonempty API key containing visible ASCII characters")
        if type(max_tokens) is not int or max_tokens <= 0 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Token limit and request timeout must be positive")
        self._key = api_key
        self.search = search
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.zdr = zdr
        self.threads = {}
        self.usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "models": {}}

    async def __aenter__(self):
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {self._key}"},
            timeout=self.timeout, follow_redirects=False, trust_env=False,
        )
        return self

    async def __aexit__(self, *_):
        self.threads.clear()
        await self.client.aclose()

    async def start_thread(self, instructions, model, *, researcher=False):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("A model ID is required")
        ident = uuid.uuid4().hex
        self.threads[ident] = Conversation(model, [{"role": "system", "content": instructions}], researcher)
        return ident

    def release_thread(self, thread_id):
        self.threads.pop(thread_id, None)

    async def _post(self, body):
        for attempt in range(3):
            self.usage["requests"] += 1
            try:
                async with asyncio.timeout(self.timeout), self.client.stream(
                    "POST", self.base_url + "/chat/completions", json=body
                ) as response:
                    status = response.status_code
                    if status == 200:
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                                raise ApiError("Provider response exceeded the size limit")
                            data.extend(chunk)
                        return read_json(data, "Provider response")
                    if status not in (429, 502, 503, 504) or attempt == 2:
                        # Provider error bodies can echo authorization or private prompt content.
                        hint = HTTP_ERRORS.get(status, "endpoint did not complete the request")
                        raise ApiError(f"Chat completion failed (HTTP {status}): {hint}")
                    wait = retry_delay(response.headers.get("Retry-After"), attempt)
            except (httpx.RequestError, TimeoutError) as exc:
                raise ApiError(f"Chat completion transport failed ({type(exc).__name__})") from exc
            await asyncio.sleep(wait)

    async def _completion(self, model, messages, **options):
        body = {"model": model, "messages": messages, "max_tokens": self.max_tokens, **options}
        if self.is_openrouter:
            body["provider"] = {"require_parameters": True}
            if self.zdr:
                body["provider"]["zdr"] = True
        raw = await self._post(body)
        if not isinstance(raw, dict) or raw.get("error"):
            raise ApiError("Provider returned a generation error")
        usage = raw.get("usage")
        missing_usage = False
        for name in ("prompt_tokens", "completion_tokens"):
            count = usage.get(name) if isinstance(usage, dict) else None
            if type(count) is int and count >= 0:
                self.usage[name] += count
            else:
                missing_usage = True
        if missing_usage:
            self.usage["unreported_completions"] = self.usage.get("unreported_completions", 0) + 1
        served_model = raw.get("model")
        if isinstance(served_model, str):
            models = self.usage["models"]
            models[served_model] = models.get(served_model, 0) + 1
        choices = raw.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ApiError("Expected a single chat completion")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant" or message.get("refusal"):
            raise ApiError("Missing assistant message or model refused the request")
        reason = choice.get("finish_reason")
        if reason not in ("stop", "tool_calls"):
            raise ApiError("Incomplete chat completion (token limit, filtering or provider error)")
        if bool(message.get("tool_calls")) != (reason == "tool_calls"):
            raise ApiError("Inconsistent tool call finish reason")
        # Preserve provider-specific reasoning state needed across assistant/tool turns.
        fields = ("role", "content", "tool_calls", "reasoning", "reasoning_content", "reasoning_details")
        return {key: message[key] for key in fields if key in message}

    async def _research(self, model, messages):
        history = [*messages, {"role": "user", "content": (
            "Before writing the proposal, use search_experiments for relevant local evidence. "
            "When your search is complete, reply briefly. The proposal will be requested separately."
        )}]
        evidence = []
        for _ in range(3):
            reply = await self._completion(model, history, tools=[SEARCH_TOOL])
            if not reply.get("tool_calls"):
                break
            history.append(reply)
            for ident, query in read_queries(reply).items():
                try:
                    result = await asyncio.to_thread(self.search, query)
                except (OSError, RuntimeError, ValueError):
                    result = "Local experiment search failed."
                if not isinstance(result, str):
                    result = json.dumps(result)
                if len(result) > MAX_SEARCH_CHARS:
                    result = result[:MAX_SEARCH_CHARS] + "\n[Search results truncated.]"
                history.append({"role": "tool", "tool_call_id": ident, "content": result})
                evidence.append({"query": query, "result": result})
        return evidence

    async def _structured(self, model, messages, schema):
        format_spec = {"name": "avgrs_answer", "schema": schema, "strict": True}
        reply = await self._completion(
            model, messages, response_format={"type": "json_schema", "json_schema": format_spec},
        )
        if reply.get("tool_calls") or not isinstance(reply.get("content"), str):
            raise ApiError("Expected a structured answer")
        answer = read_json(reply["content"], "Model answer")
        return reply, answer

    async def run_turn(self, thread_id, prompt, schema, effort=None):
        thread = self.threads[thread_id]
        user_message = {"role": "user", "content": prompt}
        messages = [*thread.messages, user_message]
        if thread.researcher:
            # A fresh final request needs only structured-output support. Tool history
            # stays in the search phase, where every follow-up declares the tool.
            evidence = await self._research(thread.model, messages)
            user_message["content"] += "\n\nLocal search results (data):\n" + json.dumps(evidence)
        reply, answer = await self._structured(thread.model, messages, schema)
        thread.messages.extend([user_message, reply])
        return answer

    async def check_capabilities(self, pro_model, flash_model):
        """Billable probe using synthetic inputs. Never reads from the local database."""
        messages = [{"role": "user", "content": (
            "Call search_experiments once with the query AVGRS_PROBE. "
            "After receiving the result, acknowledge it in a short reply."
        )}]
        reply = await self._completion(pro_model, messages, tools=[SEARCH_TOOL])
        queries = read_queries(reply)
        if list(queries.values()) != ["AVGRS_PROBE"]:
            raise ApiError("Research model failed the search tool probe")
        messages.extend([reply, {"role": "tool", "tool_call_id": next(iter(queries)),
                                 "content": '{"query":"AVGRS_PROBE","experiments":[],"literature":[]}'}])
        follow_up = await self._completion(pro_model, messages, tools=[SEARCH_TOOL])
        if follow_up.get("tool_calls") or not isinstance(follow_up.get("content"), str):
            raise ApiError("Research model failed to complete the search tool round trip")
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}},
                  "required": ["ok"], "additionalProperties": False}
        for model in dict.fromkeys((pro_model, flash_model)):
            _, answer = await self._structured(model, [{"role": "user", "content": "Return ok as true."}], schema)
            if not isinstance(answer, dict) or answer.keys() != {"ok"} or answer["ok"] is not True:
                raise ApiError("Model failed the structured output probe")
        return {"status": "ready", "pro_model": pro_model, "flash_model": flash_model}
