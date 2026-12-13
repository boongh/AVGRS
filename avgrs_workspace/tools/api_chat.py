"""Asynchronous OpenAI-compatible Chat Completions client for scoped AVGRS role sessions."""

from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from ipaddress import ip_address

import httpx

from .agent_limits import FINAL_ANSWER, AgentBudget, tool_instructions
from .review_source import READ_REVIEW_SOURCE
from .token_stats import current_recorder
from .tool_pages import OUTPUT_NOTICE, PAGE_NAME, PAGE_TOOL

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TOOL_CALLS_PER_REPLY = 32
PAGE_FUNCTION = {
    "type": "function",
    "function": {"name": PAGE_NAME, "description": PAGE_TOOL["description"], "parameters": PAGE_TOOL["inputSchema"]},
}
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
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}
LIT_CONTEXT_TOOL = {
    "type": "function",
    "function": {
        "name": "get_literature_context",
        "description": (
            "Traverse the local AVGRS literature graph starting from a lit_id. "
            "Returns neighboring literature records, typed literature_edges, and linked experiments."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "lit_id": {"type": "string"},
                "hops": {"type": "integer"},
                "max_nodes": {"type": "integer"},
            },
            "required": ["lit_id"],
            "additionalProperties": False,
        },
    },
}
EXTERNAL_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search_external_literature",
        "description": (
            "Search external free preprint and paper aggregators (arXiv, TechRxiv, Semantic Scholar, "
            "OpenAlex, Europe PMC, Crossref). Returns paper metadata, abstracts, and HTML URLs "
            "(such as https://arxiv.org/html/<id>) that can be read with fetch_html_pages."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "sources": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}
FETCH_HTML_TOOL = {
    "type": "function",
    "function": {
        "name": "fetch_html_pages",
        "description": (
            "Fetch one or more non-PDF HTML web or literature pages (e.g., arXiv experimental HTML "
            "https://arxiv.org/html/<id>, PMC HTML, or PyTorch/Python documentation pages), strip HTML tags, "
            "and return plain text via the local read-through cache. ONLY useful for pages likely NOT to be "
            "PDF (do not pass URLs ending with .pdf)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}},
                "max_chars": {"type": "integer"},
            },
            "required": ["urls"],
            "additionalProperties": False,
        },
    },
}
REVIEW_SOURCE_TOOL = {
    "type": "function",
    "function": {
        "name": READ_REVIEW_SOURCE["name"],
        "description": READ_REVIEW_SOURCE["description"],
        "parameters": READ_REVIEW_SOURCE["inputSchema"],
    },
}


class ApiError(RuntimeError):
    """A request failed or the endpoint returned an unusable answer."""


@dataclass
class Conversation:
    model: str
    messages: list[dict]
    budget: AgentBudget
    tools: tuple[dict, ...] = ()


def endpoint_url(base_url):
    try:
        url = httpx.URL(base_url.rstrip("/"))
    except httpx.InvalidURL as exc:
        raise ValueError("Invalid API base URL") from exc
    if not url.host or url.userinfo or url.query or url.fragment or "\\" in base_url:
        raise ValueError(
            "API base URL must contain a host and no credentials, query or fragment"
        )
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
                delay = (
                    parsedate_to_datetime(header) - datetime.now(UTC)
                ).total_seconds()
            except (ValueError, TypeError, OverflowError):
                delay = None
        if delay is not None and math.isfinite(delay):
            if delay > 30:
                raise ApiError(
                    "Provider requested a retry delay exceeding the 30s retry window"
                )
            return max(0.0, delay)
    return 2**attempt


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
        return json.loads(
            raw, object_pairs_hook=unique_object, parse_constant=reject_constant
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise ApiError(f"{label} is not valid JSON") from exc


def _validate_tool_arguments(name, args):
    if not isinstance(args, dict):
        raise ValueError(f"Arguments for {name} must be a JSON object")
    if name == "search_experiments":
        if args.keys() != {"query"} or not isinstance(args["query"], str):
            raise ValueError("Expected a single string query for search_experiments")
        query = args["query"].strip()
        if not 0 < len(query) <= 500:
            raise ValueError("Search query must contain 1 to 500 characters")
        return {"query": query}
    if name == "get_literature_context":
        extra = set(args) - {"lit_id", "hops", "max_nodes"}
        if extra or "lit_id" not in args or not isinstance(args["lit_id"], str):
            raise ValueError(
                "Expected lit_id and optional hops/max_nodes for get_literature_context"
            )
        lit_id = args["lit_id"].strip()
        if not 0 < len(lit_id) <= 64:
            raise ValueError("lit_id must contain 1 to 64 characters")
        cleaned = {"lit_id": lit_id, "hops": 1, "max_nodes": 15}
        if "hops" in args:
            hops = args["hops"]
            if type(hops) is not int or not 0 <= hops <= 3:
                raise ValueError("hops must be an integer between 0 and 3")
            cleaned["hops"] = hops
        if "max_nodes" in args:
            max_nodes = args["max_nodes"]
            if type(max_nodes) is not int or not 1 <= max_nodes <= 30:
                raise ValueError("max_nodes must be an integer between 1 and 30")
            cleaned["max_nodes"] = max_nodes
        return cleaned
    if name == "search_external_literature":
        extra = set(args) - {"query", "sources", "limit"}
        if extra or "query" not in args or not isinstance(args["query"], str):
            raise ValueError(
                "Expected query and optional sources/limit for search_external_literature"
            )
        query = args["query"].strip()
        if not 0 < len(query) <= 500:
            raise ValueError("External search query must contain 1 to 500 characters")
        cleaned = {"query": query}
        if "sources" in args:
            sources = args["sources"]
            if not isinstance(sources, list) or not all(
                isinstance(s, str) and s.strip() for s in sources
            ):
                raise ValueError("sources must be a list of non-empty strings")
            cleaned_sources = [s.strip() for s in sources]
            if cleaned_sources:
                cleaned["sources"] = cleaned_sources
        if "limit" in args:
            limit = args["limit"]
            if type(limit) is not int or not 1 <= limit <= 20:
                raise ValueError("limit must be an integer between 1 and 20")
            cleaned["limit"] = limit
        return cleaned
    if name == "fetch_html_pages":
        extra = set(args) - {"urls", "max_chars"}
        if extra or "urls" not in args:
            raise ValueError(
                "Expected urls and optional max_chars for fetch_html_pages"
            )
        urls = args["urls"]
        if not isinstance(urls, list) or not 1 <= len(urls) <= 5:
            raise ValueError("urls must be a list of 1 to 5 URLs")
        cleaned_urls = []
        for url in urls:
            if not isinstance(url, str):
                raise ValueError("Each URL must be a string")
            stripped = url.strip()
            if not 0 < len(stripped) <= 2000:
                raise ValueError("Each URL must contain 1 to 2000 characters")
            cleaned_urls.append(stripped)
        cleaned = {"urls": cleaned_urls}
        if "max_chars" in args:
            max_chars = args["max_chars"]
            if type(max_chars) is not int or not 500 <= max_chars <= 5 * 1024 * 1024:
                raise ValueError("max_chars must be an integer between 500 and 5242880")
            cleaned["max_chars"] = max_chars
        return cleaned
    if name in {PAGE_NAME, READ_REVIEW_SOURCE["name"]}:
        return args  # The scoped source lookup validates arguments and returns actionable errors.
    raise ValueError(f"Unknown tool: {name}")


def read_tool_calls(message, allowed_names, *, limit=MAX_TOOL_CALLS_PER_REPLY):
    allowed = set(allowed_names)
    calls = message.get("tool_calls") if isinstance(message, dict) else None
    if not isinstance(calls, list) or not 1 <= len(calls) <= limit:
        raise ApiError(f"Expected between 1 and {limit} tool calls")
    parsed = {}
    for call in calls:
        if not isinstance(call, dict) or call.get("type") != "function":
            raise ApiError("Invalid tool call")
        ident = call.get("id")
        if not isinstance(ident, str) or not ident.strip() or ident in parsed:
            raise ApiError("Missing or duplicate tool call ID")
        function = call.get("function")
        if not isinstance(function, dict):
            raise ApiError("Invalid tool call function payload")
        name = function.get("name")
        if not isinstance(name, str) or name not in allowed:
            raise ApiError(f"Unknown or disallowed tool: {name!r}")
        args = read_json(function.get("arguments"), f"{name} arguments")
        try:
            clean_args = _validate_tool_arguments(name, args)
        except ValueError as exc:
            raise ApiError(str(exc)) from exc
        parsed[ident] = (name, clean_args)
    return parsed


def read_queries(message):
    calls = read_tool_calls(message, {"search_experiments"})
    return {ident: args["query"] for ident, (_, args) in calls.items()}


PROVIDER_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


def normalize_provider_slugs(values, label):
    if values is None:
        return ()
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{label} must be a list of provider slugs")
    cleaned = []
    seen = set()
    for item in values:
        if not isinstance(item, str):
            raise ValueError(f"{label} entries must be non-empty strings")
        slug = item.strip()
        if not slug or not PROVIDER_SLUG.fullmatch(slug):
            raise ValueError(f"Invalid provider slug in {label}: {item!r}")
        if slug not in seen:
            seen.add(slug)
            cleaned.append(slug)
    return tuple(cleaned)


class ApiChat:
    def __init__(
        self,
        base_url,
        api_key,
        search,
        *,
        external_search=None,
        fetch_html=None,
        lit_context=None,
        zdr=False,
        max_tokens=8192,
        timeout=300.0,
        provider_order=(),
        provider_ignore=(),
        allow_fallbacks=False,
        config=None,
    ):
        self.config = config or {}
        self.base_url = endpoint_url(base_url)
        self.is_openrouter = self.base_url == OPENROUTER_BASE_URL
        self.provider_order = normalize_provider_slugs(provider_order, "provider_order")
        self.provider_ignore = normalize_provider_slugs(
            provider_ignore, "provider_ignore"
        )
        if type(allow_fallbacks) is not bool:
            raise ValueError("allow_fallbacks must be a boolean")
        self.allow_fallbacks = allow_fallbacks
        if zdr and not self.is_openrouter:
            raise ValueError(
                "Zero data retention routing requires the OpenRouter endpoint"
            )
        if (self.provider_order or self.provider_ignore) and not self.is_openrouter:
            raise ValueError(
                "Provider routing preferences require the OpenRouter endpoint"
            )
        if overlap := set(self.provider_order) & set(self.provider_ignore):
            raise ValueError(
                f"Providers cannot appear in both order and ignore: {', '.join(sorted(overlap))}"
            )
        if (
            not api_key
            or not api_key.isascii()
            or any(ord(c) < 33 or ord(c) > 126 for c in api_key)
        ):
            raise ValueError(
                "Expected a nonempty API key containing visible ASCII characters"
            )
        if (
            type(max_tokens) is not int
            or max_tokens <= 0
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Token limit and request timeout must be positive")
        self._key = api_key
        self.search = search
        self.external_search = external_search
        self.fetch_html = fetch_html
        self.lit_context = lit_context
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.zdr = zdr
        self.threads = {}
        self.usage = {
            "requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "models": {},
        }

    async def __aenter__(self):
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {self._key}"},
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
        )
        return self

    async def __aexit__(self, *_):
        self.threads.clear()
        await self.client.aclose()

    def _tools_for_role(self, *, researcher=False, worker=False, verifier=False):
        if researcher:
            tools = [SEARCH_TOOL]
            if self.lit_context is not None:
                tools.append(LIT_CONTEXT_TOOL)
            if self.external_search is not None:
                tools.append(EXTERNAL_SEARCH_TOOL)
            if self.fetch_html is not None:
                tools.append(FETCH_HTML_TOOL)
            return (*tools, PAGE_FUNCTION)
        if worker:
            return (FETCH_HTML_TOOL, PAGE_FUNCTION) if self.fetch_html is not None else ()
        if verifier:
            return (REVIEW_SOURCE_TOOL, PAGE_FUNCTION)
        return ()

    async def start_thread(
        self,
        instructions,
        model,
        *,
        researcher=False,
        worker=False,
        verifier=False,
        opening_prompt=None,
    ):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("A model ID is required")
        thread_tools = self._tools_for_role(researcher=researcher, worker=worker, verifier=verifier)
        budget = AgentBudget.for_thread(self.config, researcher=researcher, worker=worker, verifier=verifier)
        if budget.exhausted:
            thread_tools = ()
        guidance = tool_instructions([tool["function"]["name"] for tool in thread_tools])
        messages = [{"role": "system", "content": instructions + guidance + budget.instructions()}]
        if opening_prompt is not None:
            messages.append({"role": "user", "content": opening_prompt})
        ident = uuid.uuid4().hex
        self.threads[ident] = Conversation(
            model,
            messages,
            budget,
            tools=thread_tools,
        )
        return ident

    def release_thread(self, thread_id):
        self.threads.pop(thread_id, None)

    async def _post(self, body):
        for attempt in range(3):
            self.usage["requests"] += 1
            try:
                async with (
                    asyncio.timeout(self.timeout),
                    self.client.stream(
                        "POST", self.base_url + "/chat/completions", json=body
                    ) as response,
                ):
                    status = response.status_code
                    if status == 200:
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                                raise ApiError(
                                    "Provider response exceeded the size limit"
                                )
                            data.extend(chunk)
                        return read_json(data, "Provider response")
                    if status not in (429, 502, 503, 504) or attempt == 2:
                        # Provider error bodies can echo authorization or private prompt content.
                        hint = HTTP_ERRORS.get(
                            status, "endpoint did not complete the request"
                        )
                        raise ApiError(
                            f"Chat completion failed (HTTP {status}): {hint}"
                        )
                    wait = retry_delay(response.headers.get("Retry-After"), attempt)
            except (httpx.RequestError, TimeoutError) as exc:
                raise ApiError(
                    f"Chat completion transport failed ({type(exc).__name__})"
                ) from exc
            await asyncio.sleep(wait)

    async def _completion(
        self, model, messages, *, session_id=None, effort=None, **options
    ):
        body = {
            "model": model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            **options,
        }
        if self.is_openrouter:
            if effort is not None:
                body["reasoning"] = {"effort": effort}
            if session_id is not None:
                body["session_id"] = session_id
            provider = {
                "require_parameters": True,
                "allow_fallbacks": self.allow_fallbacks,
            }
            if self.provider_order:
                provider["order"] = list(self.provider_order)
            if self.provider_ignore:
                provider["ignore"] = list(self.provider_ignore)
            if self.zdr:
                provider["zdr"] = True
            body["provider"] = provider
        elif effort is not None:
            body["reasoning_effort"] = effort
        raw = await self._post(body)
        if not isinstance(raw, dict) or raw.get("error"):
            raise ApiError("Provider returned a generation error")
        usage = raw.get("usage")
        if record := current_recorder.get():
            metrics = usage if isinstance(usage, dict) else {}
            details = metrics.get("prompt_tokens_details")
            provider = raw.get("provider")
            served = raw.get("model")
            record(
                served if isinstance(served, str) and served else model,
                provider
                if isinstance(provider, str) and provider
                else ("OpenRouter" if self.is_openrouter else "Compatible API"),
                metrics.get("prompt_tokens"),
                metrics.get("completion_tokens"),
                details.get("cached_tokens") if isinstance(details, dict) else None,
                reasoning_effort=effort or "default",
            )
        missing_usage = False
        for name in ("prompt_tokens", "completion_tokens"):
            count = usage.get(name) if isinstance(usage, dict) else None
            if type(count) is int and count >= 0:
                self.usage[name] += count
            else:
                missing_usage = True
        if missing_usage:
            self.usage["unreported_completions"] = (
                self.usage.get("unreported_completions", 0) + 1
            )
        served_model = raw.get("model")
        if isinstance(served_model, str):
            models = self.usage["models"]
            models[served_model] = models.get(served_model, 0) + 1
        choices = raw.get("choices")
        if (
            not isinstance(choices, list)
            or len(choices) != 1
            or not isinstance(choices[0], dict)
        ):
            raise ApiError("Expected a single chat completion")
        choice = choices[0]
        message = choice.get("message")
        if (
            not isinstance(message, dict)
            or message.get("role") != "assistant"
            or message.get("refusal")
        ):
            raise ApiError("Missing assistant message or model refused the request")
        reason = choice.get("finish_reason")
        if reason not in ("stop", "tool_calls"):
            details = []
            reason_label = (
                reason
                if isinstance(reason, str)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", reason)
                else ("none" if reason is None else type(reason).__name__)
            )
            details.append(f"finish_reason={reason_label}")
            native = choice.get("native_finish_reason")
            if (
                isinstance(native, str)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", native)
                and native != reason_label
            ):
                details.append(f"native_finish_reason={native}")
            if isinstance(usage, dict):
                comp = usage.get("completion_tokens")
                if type(comp) is int and comp >= 0:
                    details.append(f"completion_tokens={comp}/{self.max_tokens}")
                comp_details = usage.get("completion_tokens_details")
                if isinstance(comp_details, dict):
                    reasoning_toks = comp_details.get("reasoning_tokens")
                    if type(reasoning_toks) is int and reasoning_toks >= 0:
                        details.append(f"reasoning_tokens={reasoning_toks}")
            raise ApiError(f"Incomplete chat completion ({', '.join(details)})")
        if bool(message.get("tool_calls")) != (reason == "tool_calls"):
            raise ApiError("Inconsistent tool call finish reason")
        # Preserve provider-specific reasoning state needed across assistant/tool turns.
        fields = (
            "role",
            "content",
            "tool_calls",
            "reasoning",
            "reasoning_content",
            "reasoning_details",
        )
        return {key: message[key] for key in fields if key in message}

    async def _run_tool(self, name, args):
        if name == "search_experiments":
            try:
                result = await asyncio.to_thread(self.search, args["query"])
            except (OSError, RuntimeError, ValueError):
                result = "Local experiment search failed."
            entry = {"query": args["query"]}
        elif name == "get_literature_context":
            try:
                result = await asyncio.to_thread(
                    self.lit_context,
                    args["lit_id"],
                    hops=args.get("hops", 1),
                    max_nodes=args.get("max_nodes", 15),
                )
            except (OSError, RuntimeError, ValueError):
                result = "Local literature graph lookup failed."
            entry = {"tool": name, "lit_id": args["lit_id"]}
        elif name == "search_external_literature":
            try:
                result = await asyncio.to_thread(
                    self.external_search,
                    args["query"],
                    sources=args.get("sources"),
                    limit=args.get("limit", 5),
                )
            except (OSError, RuntimeError, ValueError):
                result = "External literature search failed."
            entry = {"tool": name, "query": args["query"]}
        elif name == "fetch_html_pages":
            try:
                result = await asyncio.to_thread(
                    self.fetch_html,
                    args["urls"],
                    max_chars=args.get("max_chars"),
                )
            except (OSError, RuntimeError, ValueError):
                result = "HTML page fetch failed."
            entry = {"tool": name, "urls": args["urls"]}
        else:
            raise ApiError(f"Unsupported tool: {name}")

        return result, entry

    async def _append_tool_results(
        self, messages, reply, allowed_names, *, budget, review_source=None
    ):
        calls = read_tool_calls(reply, allowed_names, limit=max(MAX_TOOL_CALLS_PER_REPLY, budget.per_round))
        messages.append(reply)
        evidence = []
        budget.next_reply()
        for ident, (name, args) in calls.items():
            if budget.take_call():
                notice = FINAL_ANSWER if budget.exhausted else None
                if name == PAGE_NAME:
                    result = budget.pages.read(args, notice=notice)
                elif name == READ_REVIEW_SOURCE["name"] and review_source is not None:
                    source = await asyncio.to_thread(review_source.lookup, args)
                    result = budget.pages.render(source, notice=notice)
                else:
                    payload, entry = await self._run_tool(name, args)
                    result = budget.pages.render(payload, notice=notice)
                    evidence.append({**entry, "result": result})
            elif not budget.pages.remaining:
                result = OUTPUT_NOTICE
            else:
                reason = FINAL_ANSWER if budget.exhausted else "Per-reply tool budget reached. Retry only if needed."
                result = json.dumps({"error": reason})
            messages.append({"role": "tool", "tool_call_id": ident, "content": result})
        return evidence

    async def _structured(
        self,
        model,
        messages,
        schema,
        *,
        session_id=None,
        effort=None,
        tools=(),
        budget=None,
        execute_tools=True,
        tool_choice=None,
        on_first_response=None,
        review_source=None,
    ):
        format_spec = {"name": "avgrs_answer", "schema": schema, "strict": True}
        allowed_names = {tool["function"]["name"] for tool in tools}
        tool_options = {"tools": list(tools)} if tools else {}
        if tools and tool_choice is not None:
            tool_options["tool_choice"] = tool_choice
        while True:
            reply = await self._completion(
                model,
                messages,
                session_id=session_id,
                effort=effort,
                response_format={"type": "json_schema", "json_schema": format_spec},
                **tool_options,
            )
            if on_first_response is not None:
                on_first_response()
                on_first_response = None
            if (
                not reply.get("tool_calls")
                or not tools
                or not execute_tools
                or tool_options.get("tool_choice") == "none"
            ):
                break
            if budget.exhausted:
                if not budget.pages.remaining:
                    await self._append_tool_results(messages, reply, allowed_names, budget=budget)
                # Model ignored the budget nudge; enforce termination with tool_choice="none".
                reply = await self._completion(
                    model,
                    messages,
                    session_id=session_id,
                    effort=effort,
                    response_format={"type": "json_schema", "json_schema": format_spec},
                    tools=list(tools),
                    tool_choice="none",
                )
                break
            await self._append_tool_results(
                messages,
                reply,
                allowed_names,
                budget=budget,
                review_source=review_source,
            )
        if reply.get("tool_calls") or not isinstance(reply.get("content"), str):
            raise ApiError("Expected a structured answer")
        answer = read_json(reply["content"], "Model answer")
        return reply, answer

    async def run_turn(self, thread_id, prompt, schema, effort=None, *, on_first_response=None,
                       review_source=None, correction=False):
        thread = self.threads[thread_id]
        history_size = len(thread.messages)
        messages = [*thread.messages, {"role": "user", "content": prompt}]
        budget = thread.budget
        budget.begin_turn()
        tools_enabled = not correction and not budget.exhausted and (budget.role != "verifier" or review_source is not None)
        reply, answer = await self._structured(
            thread.model,
            messages,
            schema,
            session_id=thread_id,
            effort=effort,
            tools=thread.tools if tools_enabled else (),
            budget=budget,
            on_first_response=on_first_response,
            review_source=review_source,
        )
        messages.append(reply)
        thread.messages.extend(messages[history_size:])
        return answer

    async def check_research_tools(self, model, *, effort=None):
        """Check a synthetic researcher tool round trip ending in strict structured JSON."""
        if AgentBudget.for_role(self.config, "researcher").exhausted:
            return
        schema = {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        }
        format_spec = {"name": "avgrs_answer", "schema": schema, "strict": True}
        tools = list(self._tools_for_role(researcher=True))
        messages = [
            {
                "role": "user",
                "content": (
                    "Call search_experiments once with the query AVGRS_PROBE. "
                    "After receiving the result, return ok as true in the requested JSON schema without calling another tool."
                ),
            }
        ]
        reply = await self._completion(
            model,
            messages,
            effort=effort,
            tools=tools,
            response_format={"type": "json_schema", "json_schema": format_spec},
        )
        queries = read_queries(reply)
        if list(queries.values()) != ["AVGRS_PROBE"]:
            raise ApiError("Research model failed the search tool probe")
        messages.extend(
            [
                reply,
                {
                    "role": "tool",
                    "tool_call_id": next(iter(queries)),
                    "content": '{"query":"AVGRS_PROBE","experiments":[],"literature":[]}',
                },
            ]
        )
        follow_up = await self._completion(
            model,
            messages,
            effort=effort,
            tools=tools,
            response_format={"type": "json_schema", "json_schema": format_spec},
        )
        if follow_up.get("tool_calls") or not isinstance(follow_up.get("content"), str):
            raise ApiError(
                "Research model failed to complete the search tool round trip"
            )
        answer = read_json(follow_up["content"], "Research probe answer")
        if (
            not isinstance(answer, dict)
            or answer.keys() != {"ok"}
            or answer["ok"] is not True
        ):
            raise ApiError("Research model failed the structured tool handoff probe")

    async def check_structured_output(
        self, model, *, effort=None, worker=False, researcher=False, verifier=False
    ):
        schema = {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        }
        budget = AgentBudget.for_thread(self.config, researcher=researcher, worker=worker, verifier=verifier)
        if budget.exhausted:
            tools = ()
        elif researcher:
            tools = self._tools_for_role(researcher=True)
        elif worker:
            tools = (FETCH_HTML_TOOL, PAGE_FUNCTION)
        elif verifier:
            tools = (REVIEW_SOURCE_TOOL, PAGE_FUNCTION)
        else:
            tools = ()
        _, answer = await self._structured(
            model,
            [{"role": "user", "content": "Return ok as true without calling a tool."}],
            schema,
            effort=effort,
            tools=tools,
            execute_tools=False,
            tool_choice="none" if tools else None,
        )
        if (
            not isinstance(answer, dict)
            or answer.keys() != {"ok"}
            or answer["ok"] is not True
        ):
            raise ApiError("Model failed the structured output probe")

    async def check_capabilities(
        self, pro_model, flash_model, *, pro_effort=None, flash_effort=None
    ):
        """Check the two legacy model tiers."""
        await self.check_research_tools(pro_model, effort=pro_effort)
        await self.check_structured_output(
            pro_model, effort=pro_effort, researcher=True
        )
        await self.check_structured_output(
            flash_model, effort=flash_effort, worker=True
        )
        await self.check_structured_output(pro_model, effort=pro_effort)
        return {"status": "ready", "pro_model": pro_model, "flash_model": flash_model}
