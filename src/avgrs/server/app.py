"""HTTP REST and MCP transport composition for the AVGRS server (M2-I).

FastAPI is imported only by the app factory. The optional Streamable HTTP
transport loads the MCP SDK only when explicitly enabled.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import queue
import secrets
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
)
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from avgrs.core.errors import CoreError
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import (
    ENDPOINT_SPECS,
    MAX_ARTIFACT_BYTES,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    EndpointSchemaSpec,
    FrictionKind,
    build_openapi_spec,
)
from avgrs.service import (
    RECORDED_FRICTION_STATUS_CODES,
    Actor,
    ActorRole,
    AssignedLeaseScheduler,
    AssignmentSchedulerConfig,
    BearerTokenAuthPolicy,
    BroadcasterEventSink,
    BroadcastEvent,
    EarliestDeadlineLeaseScheduler,
    EventSink,
    FrictionRingBuffer,
    GateRegistry,
    InMemoryRateLimiter,
    LocalFsBlobStore,
    QuorumEvidenceGate,
    ReputationConfig,
    ReviewerLeaseAcceptanceGate,
    ServiceError,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
    SqliteTokenAuthPolicy,
    SystemClock,
    TestClock,
)
from avgrs.service.beta_storage import BetaStorage
from avgrs.service.handlers import AvgrsService

from .limits import (
    Admission,
    BetaLimits,
    BetaMiddleware,
    beta_events,
    bounded_body,
    check_length,
)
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
    cors_origins: tuple[str, ...] = ()
    sse_keepalive_sec: float = 15.0
    use_sqlite_auth: bool = False
    bootstrap_admin_token: str | None = field(default=None, repr=False)
    enable_free_registration: bool = False
    reputation_config: ReputationConfig = ReputationConfig()
    scheduler_config: AssignmentSchedulerConfig = AssignmentSchedulerConfig()
    assignment_secret: bytes | None = field(default=None, repr=False)
    beta: bool = False
    beta_limits: BetaLimits = BetaLimits()

    def validated_beta(self) -> ServerConfig:
        """Resolve the beta bootstrap exactly once, before opening any files."""
        if not self.use_sqlite_auth or any(
            (
                self.enable_test_clock,
                self.enable_mcp,
                self.auto_approve_directions,
                self.enable_free_registration,
                self.allow_unauthenticated_dev,
                self.conformance_tokens,
                self.cors_origins,
            )
        ):
            raise ValueError("Beta requires SQLite authentication and production flags")
        if self.db_path in ("", ":memory:") or not self.blob_root:
            raise ValueError("Beta requires persistent SQLite and blob paths")
        token = self.bootstrap_admin_token
        if token is None:
            token = os.environ.get("AVGRS_ADMIN_TOKEN")
        if (
            not token
            or len(token) < 32
            or not token.isascii()
            or not token.isprintable()
            or " " in token
        ):
            raise ValueError(
                "Beta requires a private ASCII admin token (32+ characters)"
            )
        secret = self.assignment_secret
        if (
            not isinstance(secret, bytes)
            or len(secret) < 32
            or secret == token.encode()
        ):
            raise ValueError("Beta requires a distinct assignment secret (32+ bytes)")
        return replace(
            self,
            bootstrap_admin_token=token,
            max_artifact_bytes=min(
                self.max_artifact_bytes, self.beta_limits.artifact_bytes
            ),
        )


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


def _service(
    cfg: ServerConfig,
    test_clock: bool,
    *,
    actor_tokens: Mapping[str, Actor],
    event_sink: EventSink | None = None,
    friction_buffer: FrictionRingBuffer | None = None,
) -> AvgrsService:
    store = SqliteStateStore(cfg.db_path)
    clock = TestClock(state_store=store) if test_clock else SystemClock()
    limiter = InMemoryRateLimiter()
    if cfg.use_sqlite_auth or cfg.enable_free_registration:
        auth = SqliteTokenAuthPolicy(
            state_store=store,
            clock=clock,
            rate_limiter=limiter,
            beta=cfg.beta,
            enable_free_registration=cfg.enable_free_registration,
            reputation_config=cfg.reputation_config,
        )
        token = cfg.bootstrap_admin_token or os.environ.get("AVGRS_ADMIN_TOKEN")
        if token is not None:
            auth.bootstrap_admin(token=token)
        scheduler = AssignedLeaseScheduler(
            config=cfg.scheduler_config,
            rep_config=cfg.reputation_config,
            server_secret=cfg.assignment_secret or secrets.token_bytes(32),
        )
    else:
        auth = BearerTokenAuthPolicy(
            tokens=actor_tokens,
            rate_limiter=limiter,
            allow_open_dev=cfg.allow_unauthenticated_dev,
        )
        scheduler = EarliestDeadlineLeaseScheduler()
    blobs = LocalFsBlobStore(cfg.blob_root, clock=clock)
    if cfg.beta:
        store.beta_storage = BetaStorage(store, cfg.blob_root, cfg.beta_limits)
    return AvgrsService(
        state_store=store,
        blob_store=blobs,
        auth_policy=auth,
        gates=GateRegistry(
            SingleAuditorSemanticGate(),
            QuorumEvidenceGate(),
            ReviewerLeaseAcceptanceGate(),
            SingleArbiterDisputeGate(),
        ),
        clock=clock,
        lease_scheduler=scheduler,
        event_sink=event_sink if event_sink is not None else BroadcasterEventSink(),
        friction_buffer=friction_buffer
        if friction_buffer is not None
        else FrictionRingBuffer(),
        auto_approve_directions=cfg.auto_approve_directions,
        max_artifact_bytes=cfg.max_artifact_bytes,
        enable_test_clock=test_clock,
        protocol_version=cfg.protocol_version,
        schema_version=cfg.schema_version,
    )


def _actor(
    service: AvgrsService,
    spec: EndpointSchemaSpec,
    auth: str | None,
    *,
    force_auth: bool = False,
) -> Actor:
    if spec.auth_required or force_auth or auth is not None:
        return service.auth_policy.authenticate(auth)
    return Actor("anonymous", is_authenticated=False)


def _beta_actor(
    service: AvgrsService, spec: EndpointSchemaSpec, auth: str | None
) -> Actor:
    policy = service.auth_policy
    assert isinstance(policy, SqliteTokenAuthPolicy)
    public = spec.operation_id in {"getHealth", "acceptInvite"}
    with policy.store.transaction(activity_only=True):
        actor = _actor(service, spec, auth, force_auth=not public)
    return actor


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
    storage: BetaStorage | None,
    maximum: int,
) -> Response:
    from starlette.responses import JSONResponse, Response, StreamingResponse

    if request.method == "POST":
        stream = _stream(request)
        if storage:
            check_length(request, maximum, artifact=True)
        result = service.upload_artifact(
            actor,
            stream,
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
    if storage:
        headers.update(
            {
                "Content-Disposition": "attachment",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            }
        )
        if request.method != "HEAD":
            headers["Content-Type"] = "application/octet-stream"
    if request.method == "HEAD":
        return Response(headers=headers)
    return StreamingResponse(chunks, headers=headers)


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _float_or_none(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
        if math.isfinite(result):
            return result
    return None


def _record_http_friction(
    service: AvgrsService, request: Request, exc: ServiceError
) -> None:
    """Record 400/403/409/413/429 HTTP errors into `FrictionRingBuffer`.

    Security invariant: never records HTTP 401 or inspects Authorization headers.
    """
    if exc.status_code not in RECORDED_FRICTION_STATUS_CODES:
        return
    actor_id = _str_or_none(getattr(request.state, "actor_id", None)) or "anonymous"
    direction_id = (
        _str_or_none(request.path_params.get("direction_id"))
        or _str_or_none(request.query_params.get("direction_id"))
        or _str_or_none(getattr(request.state, "direction_id", None))
        or _str_or_none(exc.details.get("direction_id"))
    )
    node_id = (
        _str_or_none(request.path_params.get("node_id"))
        or _str_or_none(request.query_params.get("node_id"))
        or _str_or_none(exc.details.get("node_id"))
    )
    lease_id = _str_or_none(request.path_params.get("lease_id")) or _str_or_none(
        exc.details.get("lease_id")
    )
    service.record_friction(
        kind=FrictionKind.HTTP_ERROR,
        actor_id=actor_id,
        method=request.method,
        path=request.url.path,
        status_code=exc.status_code,
        error_code=str(exc.code),
        message=exc.message,
        direction_id=direction_id,
        node_id=node_id,
        lease_id=lease_id,
        retry_after_sec=_float_or_none(exc.details.get("retry_after_sec")),
    )


def _next_event(
    subscriber: queue.Queue[BroadcastEvent], timeout: float
) -> BroadcastEvent | None:
    try:
        return subscriber.get(timeout=timeout)
    except queue.Empty:
        return None


def _sse_endpoint(
    service: AvgrsService,
    spec: EndpointSchemaSpec,
    *,
    keepalive_sec: float,
    admission: Admission | None,
) -> Callable:
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import StreamingResponse

    async def handle(request: Request) -> StreamingResponse:
        auth = request.headers.get("authorization")
        if admission:
            actor = await run_in_threadpool(_beta_actor, service, spec, auth)
            admission.admit(request, actor, "stream")
        else:
            actor = _actor(service, spec, auth)
        request.state.actor_id = actor.actor_id
        await run_in_threadpool(service.authorize_observability, actor)
        sink = service.event_sink

        async def event_stream() -> AsyncGenerator[str]:
            subscriber = (
                sink.subscribe() if isinstance(sink, BroadcasterEventSink) else None
            )
            try:
                yield ": keepalive\n\n"
                last_emit = time.monotonic()
                poll_sec = min(0.1, max(0.01, keepalive_sec))
                while True:
                    if await request.is_disconnected():
                        break
                    if subscriber is not None:
                        try:
                            item: BroadcastEvent | None = subscriber.get_nowait()
                        except queue.Empty:
                            if admission:
                                # Leave worker threads for uploads, SQLite and
                                # credential checks even at the full SSE budget.
                                await asyncio.sleep(poll_sec)
                                item = None
                            else:
                                item = await run_in_threadpool(
                                    _next_event, subscriber, poll_sec
                                )
                        if item is not None:
                            if not await run_in_threadpool(
                                service.visible_notification, actor, item.data
                            ):
                                continue
                            payload = json.dumps(
                                item.data,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            yield f"event: {item.event}\ndata: {payload}\n\n"
                            last_emit = time.monotonic()
                            continue
                    else:
                        await asyncio.sleep(poll_sec)
                    if time.monotonic() - last_emit >= keepalive_sec:
                        yield ": keepalive\n\n"
                        last_emit = time.monotonic()
            except asyncio.CancelledError:
                raise
            finally:
                if subscriber is not None and isinstance(sink, BroadcasterEventSink):
                    sink.unsubscribe(subscriber)

        if admission:
            policy = service.auth_policy
            assert isinstance(policy, SqliteTokenAuthPolicy)
            return beta_events(event_stream(), actor, policy.store)
        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return handle


def _legacy_governance(operation: str, result: dict) -> None:
    """Project fresh HTTP responses onto the closed v0.2.4 admin schemas."""
    if operation == "createInvite":
        result.pop("invite_id", None)
    elif operation == "adminGetReputation":
        for sponsor in result["sponsors"]:
            sponsor.pop("pending_rep", None)
            sponsor.pop("next_settlement_at", None)
    elif operation == "adminListUsers":
        for user in result["users"]:
            user.pop("last_active_at", None)
            user.pop("storage_bytes", None)
    elif operation == "adminListInvites":
        # The old status enum cannot represent revoked invitations.
        result["invites"] = [
            row for row in result["invites"] if row["status"] != "revoked"
        ]
        for invite in result["invites"]:
            for name in ("invite_id", "created_at", "revoked_at"):
                invite.pop(name, None)


def _endpoint(
    service: AvgrsService,
    spec: EndpointSchemaSpec,
    admission: Admission | None,
    maximum: int,
) -> Callable:
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import JSONResponse, Response

    async def handle(request: Request) -> Response:
        force_auth = (
            spec.operation_id == "lookupExternalRef"
            and "uri" not in request.query_params
        )
        storage = None
        auth = request.headers.get("authorization")
        key = request.headers.get("idempotency-key")
        if admission:
            actor = await run_in_threadpool(_beta_actor, service, spec, auth)
            admission.admit(request, actor, spec.operation_id)
            policy = service.auth_policy
            assert isinstance(policy, SqliteTokenAuthPolicy)
            storage = policy.store.beta_storage
            assert storage is not None
            # A committed mutation may still be replayed at the disk reserve.
            # The service checks capacity after looking up the original result.
            replayable = key and (
                spec.supports_idempotency
                or spec.operation_id in {"renewLease", "releaseLease"}
            )
            if not replayable and (
                (
                    spec.method not in {"GET", "HEAD"}
                    and spec.operation_id != "querySubgraph"
                )
                or spec.operation_id == "getHand"
            ):
                await run_in_threadpool(storage.check_write)
        else:
            actor = _actor(service, spec, auth, force_auth=force_auth)
        request.state.actor_id = actor.actor_id
        if admission and spec.operation_id == "getHealth":
            # Health does not need the graph visibility scan used by GET dispatch.
            return JSONResponse(asdict(service.health()))
        if spec.tag == "Artifacts":
            return await run_in_threadpool(
                _artifact, service, actor, request, key, storage, maximum
            )
        body = {}
        if spec.request_schema:
            raw = (
                await bounded_body(request, admission.limits.json_bytes)
                if admission
                else await request.body()
            )
            if raw or spec.request_required:
                try:
                    body = json.loads(raw)
                    json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
                except (ValueError, RecursionError) as exc:
                    raise invalid("Malformed JSON") from exc
                if not isinstance(body, dict):
                    raise invalid("Expected a JSON object")
                if isinstance(body.get("direction_id"), str):
                    request.state.direction_id = body["direction_id"]
        result = await run_in_threadpool(
            dispatch,
            service,
            spec,
            actor,
            request.path_params,
            dict(request.query_params),
            body,
            key,
            client_id=request.client.host if request.client else "unknown",
        )
        if spec.tag in {"Onboarding", "Admin"}:
            if result is None:
                return Response(
                    status_code=spec.success_statuses[0],
                    headers={"Cache-Control": "no-store"},
                )
            if not admission and request.headers.get("AVGRS-Governance") != "extended":
                _legacy_governance(spec.operation_id, result)
            return JSONResponse(
                result,
                status_code=spec.success_statuses[0],
                headers={"Cache-Control": "no-store"},
            )
        if result is None and spec.empty_response_statuses:
            return Response(status_code=spec.empty_response_statuses[0])
        return JSONResponse(result, status_code=spec.success_statuses[0])

    return handle


def create_app(
    service: AvgrsService | None = None,
    *,
    config: ServerConfig | None = None,
    actor_tokens: Mapping[str, Actor] | None = None,
    enable_test_clock: bool = False,
    event_sink: EventSink | None = None,
    friction_buffer: FrictionRingBuffer | None = None,
) -> AsgiApplication:
    """Create the AVGRS HTTP ASGI application over `AvgrsService`.

    M2-I + v0.1.1 implementation contract:
    1. If `service` is `None`, wire default v0.1/v0.1.1 adapters from `config`
       (`SqliteStateStore`, `LocalFsBlobStore`, `BearerTokenAuthPolicy`,
       `InMemoryRateLimiter`, `EarliestDeadlineLeaseScheduler`,
       `BroadcasterEventSink`, `FrictionRingBuffer`, persistent `TestClock`
       alongside `config.db_path` if `enable_test_clock` else `SystemClock`,
       and the 4 v0.1 Gates including `REVIEWER_LEASE`-only
       `ReviewerLeaseAcceptanceGate`). Callers/tests may override `event_sink`
       or `friction_buffer`. An explicit `actor_tokens` map replaces all
       environment and conformance credentials for the default service.
    2. Mount every Stage 5.2 + v0.1.1 observability route under `/api/v1/...`
       matching `src/avgrs/protocol/openapi.json` and `schemas.py`, including
       authenticated `GET /api/v1/events/stream` SSE over `BroadcasterEventSink`.
    3. Map `ServiceError` and `CoreError` to the canonical JSON error envelope:
       `{"error": {"code": "...", "message": "...", "details": {...}}}` (never
       caching `4xx`/`5xx` in `IdempotencyStore`, Item 18) and record `400`,
       `403`, `409`, `413`, `429` into `FrictionRingBuffer` (never `401` or
       Authorization/Bearer credentials).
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
    6. When `config.cors_origins` is non-empty, mount `CORSMiddleware` allowing
       `Authorization`, `Content-Type`, `Idempotency-Key`, `X-Expected-Sha256`,
       and exposing `ETag`, `Content-Length`.
    7. When `config.enable_mcp` is `True`, call `mount_mcp(app, service, path=...)`.
    """
    from fastapi import FastAPI
    from starlette.concurrency import run_in_threadpool
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import JSONResponse

    cfg = config or ServerConfig()
    test_clock = enable_test_clock or cfg.enable_test_clock
    admission = None
    if cfg.beta:
        if service is not None or actor_tokens is not None or test_clock:
            raise ValueError("Beta requires the production service and clock")
        cfg = cfg.validated_beta()
        admission = Admission(cfg.beta_limits)
        actor_tokens = {}
    if service is None:
        service = _service(
            cfg,
            test_clock,
            actor_tokens=_tokens(cfg.conformance_tokens)
            if actor_tokens is None
            else actor_tokens,
            event_sink=event_sink,
            friction_buffer=friction_buffer,
        )
    app = FastAPI(title="AVGRS", openapi_url=None if cfg.beta else "/openapi.json")
    if admission:
        app.add_middleware(BetaMiddleware, admission=admission)
    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.cors_origins),
            allow_methods=["GET", "POST", "PATCH", "DELETE", "HEAD", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "AVGRS-Governance",
                "Content-Type",
                "Idempotency-Key",
                "X-Expected-Sha256",
            ],
            expose_headers=["ETag", "Content-Length"],
        )
    app.state.service = service
    app.state.test_clock = test_clock
    document = build_openapi_spec()
    for spec in ENDPOINT_SPECS:
        if (spec.dev_only and not test_clock) or (
            spec.operation_id == "registerUser"
            and not service.free_registration_enabled
        ):
            document["paths"].pop(spec.path, None)
            continue
        handler = (
            _sse_endpoint(
                service, spec, keepalive_sec=cfg.sse_keepalive_sec, admission=admission
            )
            if spec.response_content_type == "text/event-stream"
            else _endpoint(service, spec, admission, cfg.max_artifact_bytes)
        )
        app.add_route(
            spec.path,
            handler,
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
        if exc.status_code in RECORDED_FRICTION_STATUS_CODES:
            await run_in_threadpool(_record_http_friction, service, request, exc)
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
    from contextlib import asynccontextmanager

    from fastapi import FastAPI
    from mcp import types
    from mcp.server import Server, ServerRequestContext
    from starlette.concurrency import run_in_threadpool

    from avgrs.protocol.schemas import COMPONENT_SCHEMAS

    if not isinstance(app, FastAPI):
        raise TypeError("MCP transport requires a FastAPI application")

    # Artifacts stay raw HTTP streams; SSE streams stay HTTP-only;
    # Onboarding and Admin governance endpoints are excluded from MCP.
    endpoints = {
        spec.operation_id: spec
        for spec in ENDPOINT_SPECS
        if spec.tag not in {"Artifacts", "Onboarding", "Admin"}
        and spec.response_content_type != "text/event-stream"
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

    flat_operations = {"claimLease", "openDispute"}
    hints = {
        "claimLease": (
            "Claim work with flat arguments or body. Returns null for an empty queue. "
            "Read payload or node.payload. "
            "A blinded opaque_work_id is a work reference, not a public node ID. "
            "Rolled-back parents may be hidden on tainted children."
        ),
        "submitLease": (
            "A blinded submission or a pending quorum may return tx_ids: []. "
            "Check gate_outcome for completion."
        ),
    }

    def tool(spec: EndpointSchemaSpec) -> types.Tool:
        props = {k: {"type": "string", "minLength": 1} for k, _ in spec.path_params}
        required = list(props)
        for param in spec.query_params:
            props[param.name] = param.schema
            if param.required:
                required.append(param.name)
        if spec.request_schema:
            props["body"] = inline(COMPONENT_SCHEMAS[spec.request_schema])
            if spec.operation_id in flat_operations:
                props.update(props["body"]["properties"])
            elif spec.request_required:
                required.append("body")
        if spec.method == "POST":
            props["idempotency_key"] = {"type": "string", "minLength": 1}
            if spec.idempotency_required:
                required.append("idempotency_key")
        return types.Tool(
            name=spec.operation_id,
            description=hints.get(spec.operation_id, spec.summary),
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
        actor_id = "anonymous"
        try:
            if not spec:
                raise invalid("Unknown tool")
            auth = ctx.request.headers.get("authorization") if ctx.request else None
            force_auth = spec.operation_id == "lookupExternalRef" and "uri" not in args
            actor = _actor(service, spec, auth, force_auth=force_auth)
            actor_id = actor.effective_actor_id
            if any(
                not isinstance(args.get(k), str) or not args[k]
                for k, _ in spec.path_params
            ):
                raise invalid("Missing or invalid path parameter")
            route = {k: args[k] for k, _ in spec.path_params}
            body = args.get("body", {})
            if spec.operation_id in flat_operations:
                flat = {
                    k: v
                    for k, v in args.items()
                    if k not in route and k not in ("body", "idempotency_key")
                }
                if flat and "body" in args:
                    raise invalid("Use either flat arguments or body")
                if flat:
                    body = flat
            result = await run_in_threadpool(
                dispatch,
                service,
                spec,
                actor,
                route,
                args,
                body,
                args.get("idempotency_key"),
            )
        except (CoreError, ServiceError) as exc:
            err = (
                ServiceError.from_core_error(exc) if isinstance(exc, CoreError) else exc
            )
            if err.status_code in {400, 404, 429}:
                service.record_friction(
                    kind=FrictionKind.HTTP_ERROR,
                    actor_id=actor_id,
                    method="POST",
                    path=path,
                    status_code=err.status_code,
                    error_code=str(err.code),
                    message=err.message,
                    direction_id=_str_or_none(args.get("direction_id")),
                    node_id=_str_or_none(args.get("node_id")),
                    lease_id=_str_or_none(args.get("lease_id")),
                    retry_after_sec=_float_or_none(err.details.get("retry_after_sec")),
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
