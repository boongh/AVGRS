"""HTTP REST and MCP transport composition for the AVGRS server (M2-I).

FastAPI is imported only by the app factory. The optional Streamable HTTP
transport loads the MCP SDK only when explicitly enabled.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from avgrs.core.errors import CoreError
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import (
    ENDPOINT_SPECS,
    MAX_ARTIFACT_BYTES,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    EndpointSchemaSpec,
    build_openapi_spec,
)
from avgrs.service import (
    Actor,
    ActorRole,
    BearerTokenAuthPolicy,
    EarliestDeadlineLeaseScheduler,
    GateRegistry,
    InMemoryRateLimiter,
    LocalFsBlobStore,
    NoopEventSink,
    QuorumEvidenceGate,
    ReviewerLeaseAcceptanceGate,
    ServiceError,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
    SystemClock,
    TestClock,
)
from avgrs.service.handlers import AvgrsService

from .wire import dispatch, invalid

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response


@runtime_checkable
class AsgiApplication(Protocol):
    """Minimal pure-stdlib ASGI 3.0 application protocol returned by `create_app`."""

    async def __call__(
        self,
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        """Handle a single ASGI HTTP/lifespan connection."""
        ...


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Server wiring configuration for the v0.1 Python prototype (M2-I).

    `enable_test_clock` defaults to `False` and is a HARD production guard:
    neither `GET /api/v1/_test/clock` nor `POST /api/v1/_test/clock/advance`
    may be registered on the router unless `enable_test_clock=True` (via CLI
    `--test-clock` or explicit test config). When enabled, `TestClock` persists
    its logical timestamp alongside `db_path` across restarts (Item 20).
    """

    db_path: str = "avgrs.sqlite3"
    blob_root: str = "avgrs_blobs"
    enable_test_clock: bool = False
    enable_mcp: bool = False
    mcp_mount_path: str = "/mcp"
    auto_approve_directions: bool = False
    allow_unauthenticated_dev: bool = False
    max_artifact_bytes: int = MAX_ARTIFACT_BYTES
    protocol_version: str = PROTOCOL_VERSION
    schema_version: str = SCHEMA_VERSION
    conformance_tokens: bool = False


def _tokens(conformance: bool) -> dict[str, Actor]:
    """Load explicit bearer tokens. Known fixture credentials are opt-in."""
    workers = {ActorRole.AUDITOR, ActorRole.EVIDENCER, ActorRole.REVIEWER}
    tokens = {}
    for name, actor_id, roles in (
        ("ADMIN", "admin", {ActorRole.SYSTEM_ADMIN}),
        ("ARBITER", "arbiter", {"DISPUTE_ARBITER"}),
        ("PROPOSER", "proposer", set()),
        ("DISPUTER", "disputer", set()),
        ("AUDITOR", "auditor", workers),
        ("EVIDENCER", "evidencer-1", workers),
        ("EVIDENCER2", "evidencer-2", workers),
        ("EVIDENCER3", "evidencer-3", workers),
        ("REVIEWER", "reviewer", workers),
        ("UNPRIVILEGED", "unprivileged", set()),
        ("RATE_LIMITED", "rate-limited", set()),
    ):
        default = None
        if conformance and name not in {"ARBITER", "RATE_LIMITED"}:
            default = f"avgrs-{actor_id}-token"
        token = os.environ.get(f"AVGRS_{name}_TOKEN", default)
        if token:
            if token in tokens:
                if name == "ARBITER" and tokens[token].actor_id == "admin":
                    continue
                raise ValueError("Distinct actors require distinct tokens")
            tokens[token] = Actor(actor_id, frozenset(roles | {ActorRole.CONTRIBUTOR}))
    return tokens


def _service(cfg: ServerConfig, test_clock: bool) -> AvgrsService:
    store = SqliteStateStore(cfg.db_path)
    clock_path = None if cfg.db_path == ":memory:" else f"{cfg.db_path}.clock"
    return AvgrsService(
        state_store=store,
        blob_store=LocalFsBlobStore(cfg.blob_root),
        auth_policy=BearerTokenAuthPolicy(
            tokens=_tokens(cfg.conformance_tokens),
            rate_limiter=InMemoryRateLimiter(),
            allow_open_dev=cfg.allow_unauthenticated_dev,
        ),
        gates=GateRegistry(
            SingleAuditorSemanticGate(),
            QuorumEvidenceGate(),
            ReviewerLeaseAcceptanceGate(),
            SingleArbiterDisputeGate(),
        ),
        clock=TestClock(persistence_path=clock_path) if test_clock else SystemClock(),
        lease_scheduler=EarliestDeadlineLeaseScheduler(),
        event_sink=NoopEventSink(),
        auto_approve_directions=cfg.auto_approve_directions,
        max_artifact_bytes=cfg.max_artifact_bytes,
        enable_test_clock=test_clock,
        protocol_version=cfg.protocol_version,
        schema_version=cfg.schema_version,
    )


def _actor(service: AvgrsService, spec: EndpointSchemaSpec, auth: str | None) -> Actor:
    if spec.auth_required or auth is not None:
        return service.auth_policy.authenticate(auth)
    return Actor("anonymous", is_authenticated=False)


def _stream(request: Request) -> Iterator[bytes]:
    """Pull from ASGI on demand in the synchronous blob worker, with backpressure."""
    from anyio import from_thread

    stream = request.stream()
    while True:
        try:
            chunk = from_thread.run(stream.__anext__)
        except StopAsyncIteration:
            return
        if chunk:
            yield chunk


def _artifact(
    service: AvgrsService,
    actor: Actor,
    request: Request,
    key: str | None,
) -> Response:
    from starlette.responses import JSONResponse, Response, StreamingResponse

    if request.method == "POST":
        result = service.upload_artifact(
            actor,
            _stream(request),
            media_type=request.headers.get("content-type", "application/octet-stream"),
            expected_sha256=request.headers.get("x-expected-sha256"),
            idempotency_key=key,
        )
        return JSONResponse(asdict(result), status_code=201)
    digest = request.path_params["sha256"]
    if request.method == "HEAD":
        meta = service.head_artifact(actor, digest)
    else:
        meta, chunks = service.download_artifact(actor, digest)
    headers = {
        "Content-Type": meta.media_type,
        "Content-Length": str(meta.size_bytes),
        "ETag": f'"{meta.sha256}"',
        "Cache-Control": "immutable",
    }
    if request.method == "HEAD":
        return Response(headers=headers)
    return StreamingResponse(chunks, headers=headers)


def _endpoint(service: AvgrsService, spec: EndpointSchemaSpec) -> Callable:
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import JSONResponse, Response

    async def handle(request: Request) -> Response:
        actor = _actor(service, spec, request.headers.get("authorization"))
        key = request.headers.get("idempotency-key")
        if spec.tag == "Artifacts":
            return await run_in_threadpool(_artifact, service, actor, request, key)
        body = {}
        if spec.request_schema:
            raw = await request.body()
            if raw or spec.request_required:
                try:
                    body = json.loads(raw)
                    json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
                except (ValueError, RecursionError) as exc:
                    raise invalid("Malformed JSON") from exc
                if not isinstance(body, dict):
                    raise invalid("Expected a JSON object")
        result = await run_in_threadpool(
            dispatch,
            service,
            spec,
            actor,
            request.path_params,
            dict(request.query_params),
            body,
            key,
        )
        if result is None and spec.empty_response_statuses:
            return Response(status_code=spec.empty_response_statuses[0])
        return JSONResponse(result, status_code=spec.success_statuses[0])

    return handle


def create_app(
    service: AvgrsService | None = None,
    *,
    config: ServerConfig | None = None,
    enable_test_clock: bool = False,
) -> AsgiApplication:
    """Create the AVGRS HTTP ASGI application over `AvgrsService`.

    M2-I implementation contract:
    1. If `service` is `None`, wire default v0.1 adapters from `config`
       (`SqliteStateStore`, `LocalFsBlobStore`, `BearerTokenAuthPolicy`,
       `InMemoryRateLimiter`, `EarliestDeadlineLeaseScheduler`, `NoopEventSink`,
       persistent `TestClock` alongside `config.db_path` if `enable_test_clock`
       else `SystemClock`, and the 4 v0.1 Gates including `REVIEWER_LEASE`-only
       `ReviewerLeaseAcceptanceGate`).
    2. Mount every Stage 5.2 route under `/api/v1/...` matching
       `src/avgrs/protocol/openapi.json` and `src/avgrs/protocol/schemas.py`.
    3. Map `ServiceError` and `CoreError` to the canonical JSON error envelope:
       `{"error": {"code": "...", "message": "...", "details": {...}}}` (and
       never cache `4xx`/`5xx` error responses in `IdempotencyStore`, Item 18).
    4. Stream raw artifact bytes on `POST`/`HEAD`/`GET /api/v1/artifacts` with
       `Content-Type`, `Content-Length`, `ETag: "<sha256>"`, and
       `Cache-Control: immutable` (never JSON/base64 wrapped).
    5. HARD GUARD (Item 20): Mount `GET /api/v1/_test/clock` (`{"now": <float>}`)
       and `POST /api/v1/_test/clock/advance` (`seconds >= 0`, where `0` is a
       no-op read returning `{"now": <float>, "advanced_by": 0.0}`) **only** when
       `enable_test_clock` (or `config.enable_test_clock`) is `True`; otherwise
       neither route may be mounted (`404`). Restarting against the same DB and
       blob root must preserve the persisted logical timestamp and all absolute
       deadlines verbatim.
    6. When `config.enable_mcp` is `True`, call `mount_mcp(app, service, path=...)`.
    """
    from fastapi import FastAPI
    from starlette.responses import JSONResponse

    cfg = config or ServerConfig()
    test_clock = enable_test_clock or cfg.enable_test_clock
    if service is None:
        service = _service(cfg, test_clock)
    app = FastAPI(title="AVGRS")
    app.state.service = service
    app.state.test_clock = test_clock
    document = build_openapi_spec()
    for spec in ENDPOINT_SPECS:
        if spec.dev_only and not test_clock:
            document["paths"].pop(spec.path, None)
            continue
        app.add_route(
            spec.path,
            _endpoint(service, spec),
            methods=[spec.method],
            name=spec.operation_id,
        )
    app.openapi_schema = document

    @app.exception_handler(404)
    @app.exception_handler(CoreError)
    @app.exception_handler(ServiceError)
    async def handle_error(request: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, CoreError):
            exc = ServiceError.from_core_error(exc)
        if not isinstance(exc, ServiceError):
            exc = ServiceError(
                code=ApiErrorCode.NOT_FOUND, message="Resource not found"
            )
        return JSONResponse(exc.to_envelope(), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        error = ServiceError(
            code=ApiErrorCode.INTERNAL_ERROR, message="Internal server error"
        )
        return JSONResponse(error.to_envelope(), status_code=error.status_code)

    if cfg.enable_mcp:
        mount_mcp(app, service, path=cfg.mcp_mount_path)
    return app


def mount_mcp(
    app: object,
    service: AvgrsService,
    *,
    path: str = "/mcp",
) -> None:
    """Mount an MCP server endpoint onto `app` over the same `AvgrsService` (M2-I).

    Exposes transport-agnostic `AvgrsService` handlers as MCP tools so LLM agent
    swarms can exercise real Proposer/Auditor/Evidencer/Reviewer/Arbiter flows
    and adversarial edge cases without custom glue code.
    """
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from fastapi import FastAPI
    from mcp import types
    from mcp.server import Server, ServerRequestContext
    from starlette.concurrency import run_in_threadpool

    from avgrs.protocol.schemas import COMPONENT_SCHEMAS

    if not isinstance(app, FastAPI):
        raise TypeError("MCP transport requires a FastAPI application")

    # Artifacts stay raw HTTP streams. MCP tool arguments carry their immutable refs.
    endpoints = {
        spec.operation_id: spec
        for spec in ENDPOINT_SPECS
        if spec.tag != "Artifacts"
        and (not spec.dev_only or getattr(app.state, "test_clock", False))
    }

    def inline(schema: object) -> object:
        # Inline acyclic request schemas for standalone tools.
        if isinstance(schema, dict):
            if "$ref" in schema:
                return inline(COMPONENT_SCHEMAS[schema["$ref"].split("/")[-1]])
            return {k: inline(v) for k, v in schema.items()}
        if isinstance(schema, list):
            return [inline(v) for v in schema]
        return schema

    def tool(spec: EndpointSchemaSpec) -> types.Tool:
        props = {k: {"type": "string", "minLength": 1} for k, _ in spec.path_params}
        required = list(props)
        for param in spec.query_params:
            props[param.name] = param.schema
            if param.required:
                required.append(param.name)
        if spec.request_schema:
            props["body"] = inline(COMPONENT_SCHEMAS[spec.request_schema])
            if spec.request_required:
                required.append("body")
        if spec.method == "POST":
            props["idempotency_key"] = {"type": "string", "minLength": 1}
            if spec.idempotency_required:
                required.append("idempotency_key")
        return types.Tool(
            name=spec.operation_id,
            description=spec.summary,
            inputSchema=dict(
                type="object",
                properties=props,
                required=required,
                additionalProperties=False,
            ),
        )

    tools = {name: tool(spec) for name, spec in endpoints.items()}

    async def list_tools(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(tools.values()))

    async def call_tool(
        ctx: ServerRequestContext, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        spec = endpoints.get(params.name)
        args = params.arguments or {}
        failed = False
        try:
            if not spec:
                raise invalid("Unknown tool")
            auth = ctx.request.headers.get("authorization") if ctx.request else None
            actor = _actor(service, spec, auth)
            route = {k: args[k] for k, _ in spec.path_params}
            result = await run_in_threadpool(
                dispatch,
                service,
                spec,
                actor,
                route,
                args,
                args.get("body", {}),
                args.get("idempotency_key"),
            )
        except (CoreError, ServiceError) as exc:
            err = (
                ServiceError.from_core_error(exc) if isinstance(exc, CoreError) else exc
            )
            result = err.to_envelope()
            failed = True
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result))],
            structuredContent=result,
            isError=failed,
        )

    server = Server(
        "AVGRS",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        get_tool_input_schema=lambda name: (
            tools[name].inputSchema if name in tools else None
        ),
    )
    transport = server.streamable_http_app(
        streamable_http_path=path,
        json_response=True,
        stateless_http=True,
    )
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def combined(parent: FastAPI) -> AsyncIterator:
        async with (
            lifespan(parent) as state,
            transport.router.lifespan_context(transport),
        ):
            yield state

    app.router.lifespan_context = combined
    app.router.routes.extend(transport.routes)
