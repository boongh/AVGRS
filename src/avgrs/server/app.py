"""HTTP REST and MCP transport composition stubs for the AVGRS server (M2-I).

Pure Python stdlib imports only at module top level so `avgrs.server` can be
imported and type-checked without FastAPI/Uvicorn installed during M2-T.
M2-I lazily imports FastAPI (or mounts a compatible ASGI router) inside
`create_app(...)` and mounts MCP tools inside `mount_mcp(...)`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from avgrs.protocol.schemas import (
    MAX_ARTIFACT_BYTES,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
)
from avgrs.service.handlers import AvgrsService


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


def create_app(
    service: AvgrsService | None = None,
    *,
    config: ServerConfig | None = None,
    enable_test_clock: bool = False,
) -> AsgiApplication:
    """Create the AVGRS HTTP ASGI application over `AvgrsService` (M2-I stub).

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
    _ = (service, config, enable_test_clock)
    raise NotImplementedError("M2-I: implement avgrs.server.app.create_app")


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
    _ = (app, service, path)
    raise NotImplementedError("M2-I: implement avgrs.server.app.mount_mcp")
