"""Transport-agnostic `AvgrsService` covering every Stage 5.2 REST/MCP operation.

Both the FastAPI REST API (`src/avgrs/server/app.py`) and the MCP server endpoint
mount directly over `AvgrsService`.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass, fields, replace
from functools import wraps
from tempfile import TemporaryFile
from uuid import uuid4

from jsonschema import Draft202012Validator, SchemaError

from avgrs.core.errors import CoreError
from avgrs.core.external_refs import canonicalize_external_ref
from avgrs.core.metrics import extract_indexed_metrics
from avgrs.core.types import (
    ArtifactRef,
    GateType,
    IndexedMetricSpec,
    InformationalEdge,
    InformationalRelation,
    JsonObject,
    JsonValue,
    LineageKind,
    MetricOrder,
    NodeEvent,
    NodeStage,
    PinnedParent,
    StageTTLs,
)
from avgrs.protocol.errors import (
    ApiErrorCode,
    core_error_to_api_code,
    http_status_for_error,
    make_error_envelope,
)
from avgrs.protocol.schemas import (
    DEFAULT_PAGE_LIMIT,
    MAX_ARTIFACT_BYTES,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    ActivityKind,
    AuditVerdict,
    DirectionStatus,
    DisputeStatus,
    FrictionKind,
    GateSubmitOutcome,
    LeaseStatus,
    LineageDirection,
    MetricAggregation,
    RepinStatus,
    WorkKind,
)
from avgrs.service import adapters
from avgrs.service.adapters import (
    RECORDED_FRICTION_STATUS_CODES,
    ActivityItem,
    ActorSummary,
    ArtifactSlotSpec,
    BlobMetadata,
    BlobStore,
    BroadcasterEventSink,
    Clock,
    CursorPage,
    DirectionRecord,
    DisputeRecord,
    DomainNotification,
    EventSink,
    ExecutionProfile,
    ExternalRefLookupResult,
    ExternalRefSummary,
    FrictionEvent,
    FrictionRingBuffer,
    IdempotencyRecord,
    InformationalEdgeRecord,
    LeaseRecord,
    LeaseReleaseResult,
    LeaseScheduler,
    LeaseSummary,
    NodeView,
    OperationalConfig,
    OperationalConfigPatch,
    RepinRequest,
    SqliteStateStore,
    StateStore,
)
from avgrs.service.auth import (
    Actor,
    ActorRole,
    AuthAction,
    AuthPolicy,
    SqliteTokenAuthPolicy,
)
from avgrs.service.gates import (
    DeterministicVerificationContext,
    DeterministicVerifier,
    GateInput,
    GateOutcome,
    GateRegistry,
    GateSubmission,
    digest,
    slot_error,
    valid_payload,
)

from .scheduling import (
    AssignedLeaseScheduler,
    AssignmentSchedulerConfig,
    ReputationConfig,
)
from .visibility import Visibility


class ServiceError(Exception):
    """Structured domain/transport error mapped to the canonical API error envelope.

    Serialized at the HTTP boundary via `avgrs.protocol.errors.make_error_envelope`:
    `{"error": {"code": self.code, "message": self.message, "details": self.details}}`.
    """

    def __init__(
        self,
        *,
        code: ApiErrorCode,
        message: str,
        status_code: int | None = None,
        details: Mapping[str, JsonValue] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = (
            status_code if status_code is not None else http_status_for_error(code)
        )
        self.details: dict[str, JsonValue] = (
            dict(details) if details is not None else {}
        )

    @classmethod
    def from_core_error(cls, error: CoreError) -> ServiceError:
        """Translate a pure `avgrs.core.CoreError` into a canonical `ServiceError`."""
        api_code = core_error_to_api_code(error.code)
        safe_details: dict[str, JsonValue] = {
            k: v
            if isinstance(v, (type(None), bool, int, float, str, list, dict))
            else str(v)
            for k, v in error.details.items()
        }
        return cls(
            code=api_code,
            message=error.message,
            status_code=http_status_for_error(api_code),
            details=safe_details,
        )

    def to_envelope(self) -> dict[str, JsonValue]:
        """Serialize into the canonical Stage 5.1 error envelope."""
        return make_error_envelope(
            code=self.code,
            message=self.message,
            details=self.details,
        )


@dataclass(frozen=True, slots=True)
class ClaimLeaseResult:
    """Payload returned by `POST /api/v1/leases/claim` (or `None` -> `204`)."""

    lease: LeaseRecord
    node: NodeView
    dispute: DisputeRecord | None = None
    repin: RepinRequest | None = None
    scope_rubric: str = ""


@dataclass(frozen=True, slots=True)
class SubmitLeaseResult:
    """Payload returned by `POST /api/v1/leases/{lease_id}/submit`."""

    gate_outcome: GateSubmitOutcome
    tx_ids: tuple[str, ...]
    effective_stage: NodeStage
    dispute_status: DisputeStatus | None = None
    attestation_id: str | None = None
    submission_ref: str | None = None


@dataclass(frozen=True, slots=True)
class HealthStatus:
    """Payload returned by `GET /api/v1/health`."""

    status: str = "ok"
    protocol_version: str = PROTOCOL_VERSION
    schema_version: str = SCHEMA_VERSION
    test_clock_enabled: bool = False


@dataclass(frozen=True, slots=True)
class TestClockStatus:
    """Payload returned by dev-only `GET /api/v1/_test/clock` (Item 20)."""

    now: float


@dataclass(frozen=True, slots=True)
class TestClockAdvanceResult:
    """Payload returned by dev-only `POST /api/v1/_test/clock/advance` (`seconds >= 0`).

    `seconds == 0` is a valid no-op read returning `advanced_by=0.0`.
    """

    now: float
    advanced_by: float


@dataclass(frozen=True, slots=True)
class MeInfo:
    """Payload returned by `GET /api/v1/me`."""

    actor_id: str
    roles: tuple[str, ...]
    admin_direction_ids: tuple[str, ...]


def _required[T](value: T | None) -> T:
    if value is None:
        raise ServiceError(code=ApiErrorCode.NOT_FOUND, message="Resource not found")
    return value


def _invalid(message: str) -> ServiceError:
    return ServiceError(code=ApiErrorCode.SCHEMA_VALIDATION_FAILED, message=message)


def _write(method: Callable) -> Callable:
    """Serialize admission and commit, including exact retries of completed work.

    Fingerprint the bound request before allocating IDs or reading current state.
    Streamed requests with a key need a replayable copy before blob publication.
    """
    sig = inspect.signature(method)
    name = method.__name__
    secret_mint = name in {
        "create_invite",
        "accept_invite",
        "register_user",
        "mint_token",
    }
    resource = next(
        (k for k in ("direction_id", "node_id", "lease_id") if k in sig.parameters),
        None,
    )

    @wraps(method)
    def run(self: AvgrsService, *args: object, **kwargs: object) -> object:
        bound = sig.bind(self, *args, **kwargs)
        bound.apply_defaults()
        request = bound.arguments
        key = request.get("idempotency_key")
        actor = request.get("actor")
        actor_id = actor.effective_actor_id if actor else "anonymous"
        endpoint = f"{name}/{request[resource]}" if resource else name
        if name == "submit_lease" and not (key and key.strip()):
            raise _invalid("Idempotency-Key is required")
        store = (
            self._token_policy().store
            if secret_mint or name == "revoke_token"
            else self._state_store
        )
        with ExitStack() as stack:
            storage = (
                store.beta_storage if isinstance(store, SqliteStateStore) else None
            )
            replay = None
            if storage and name == "upload_artifact":
                if key:
                    replay = store.idempotency.lookup(
                        actor_id=actor_id, endpoint=endpoint, key=key
                    )
                if replay is None:
                    storage.check_write()
                    request["stream"] = stack.enter_context(
                        storage.upload(
                            actor_id,
                            request["stream"],
                            keyed=bool(key),
                            maximum=self._max_artifact_bytes,
                        )
                    )
            if key:
                data = {
                    k: v
                    for k, v in request.items()
                    if k not in ("self", "actor", "idempotency_key", "client_id")
                }
                if "stream" in data:
                    # Committed uploads only need fingerprint verification.
                    # Do not reserve disk or spool a second copy at the limit.
                    spool = (
                        stack.enter_context(TemporaryFile()) if replay is None else None
                    )
                    sha = hashlib.sha256()
                    size = 0
                    for chunk in data["stream"]:
                        size += len(chunk)
                        if size > self._max_artifact_bytes:
                            raise ServiceError(
                                code=ApiErrorCode.ARTIFACT_SIZE_EXCEEDED,
                                message="Upload exceeds size limit",
                            )
                        sha.update(chunk)
                        if spool is not None:
                            spool.write(chunk)
                    if spool is not None:
                        spool.seek(0)
                        request["stream"] = iter(lambda: spool.read(65536), b"")
                    data["stream"] = sha.hexdigest()
                fingerprint = digest(adapters.encode(data))
            try:
                # Unkeyed uploads stream straight to the blob store. Their only
                # SQL mutation (metadata registration) has its own transaction.
                # Never hold the writer lock while waiting for a network stream.
                streaming = "stream" in request and not key
                with nullcontext() if streaming else store.transaction():
                    if key:
                        old = replay or store.idempotency.lookup(
                            actor_id=actor_id, endpoint=endpoint, key=key
                        )
                        if old is not None:
                            if secret_mint or old.request_hash != fingerprint:
                                raise ServiceError(
                                    code=ApiErrorCode.IDEMPOTENCY_CONFLICT,
                                    message="Idempotency key already used",
                                )
                            if name != "extract_subgraph":
                                return adapters.decode(old.response_body)
                            # A previously public seed may have been rolled back.
                            # Re-evaluate this read under the current visibility policy.
                            return method(*bound.args, **bound.kwargs)
                        if storage:
                            storage.check_write()
                    if resource == "lease_id":
                        store.require_lease_actor(request[resource], actor_id)
                    result = method(*bound.args, **bound.kwargs)
                    now = self._clock.now()
                    if key:
                        status = (
                            201
                            if secret_mint
                            or name
                            in {
                                "create_direction",
                                "create_node",
                                "open_dispute",
                                "request_repin",
                                "upload_artifact",
                            }
                            else 200
                        )
                        store.idempotency.record(
                            IdempotencyRecord(
                                actor_id,
                                endpoint,
                                key,
                                fingerprint,
                                204 if result is None else status,
                                None
                                if secret_mint or name == "extract_subgraph"
                                else adapters.encode(result),
                                now,
                            )
                        )
            except ServiceError as exc:
                # Failed invite issuance rolls back its idempotency transaction.
                # Write only the result code after rollback, never request data.
                if name == "create_invite" and actor.has_role(ActorRole.SYSTEM_ADMIN):
                    try:
                        self._token_policy().record_invite_failure(actor, exc.code)
                    except ServiceError as audit_error:
                        # A full audit store must not mask a committed tombstone.
                        if audit_error.status_code != 507:
                            raise
                raise
            except CoreError as exc:
                raise ServiceError.from_core_error(exc) from exc
        if result is not None and not secret_mint and name != "extract_subgraph":
            direction_id = request.get("direction_id")
            node_id = request.get("node_id")
            if name == "submit_lease" and result.tx_ids:
                summary = store.get_lease_summary(request["lease_id"], now=now)
                if summary:
                    node_id = summary.node_id
                    direction_id = summary.direction_id
            if direction_id is None:
                if hasattr(result, "direction_id"):
                    direction_id = result.direction_id
                elif hasattr(result, "lease"):
                    direction_id = result.lease.direction_id
                elif hasattr(result, "projected"):
                    direction_id = result.projected.direction_id
            if node_id is None:
                if hasattr(result, "node_id"):
                    node_id = result.node_id
                elif hasattr(result, "lease"):
                    node_id = result.lease.opaque_work_id or result.lease.node_id
                elif hasattr(result, "projected"):
                    node_id = result.projected.node_id

            def publish() -> None:
                try:
                    self._event_sink.publish(
                        DomainNotification(
                            name,
                            now,
                            direction_id=direction_id,
                            node_id=node_id,
                            tx_ids=getattr(result, "tx_ids", ()),
                        )
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Post-commit notification failed"
                    )

            # ExitStack has committed any beta upload and released its stage.
            publish()
        return result

    return run


def _direction(
    payload: JsonObject, actor_id: str, now: float, auto_approve: bool
) -> DirectionRecord:
    if "strict_role_separation" in payload:
        raise _invalid("Use role_separation_mode")
    profile = payload["execution_profile"]
    try:
        for schema in (payload["hypothesis_schema"], profile["evidence_schema"]):
            Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise _invalid("Invalid Direction JSON schema") from exc

    def slots(key: str) -> tuple[ArtifactSlotSpec, ...]:
        result = tuple(ArtifactSlotSpec(**v) for v in profile[key])
        if len({r.name for r in result}) != len(result):
            raise _invalid("Duplicate slot name")
        return result

    metrics = payload.get("indexed_metrics", {})
    specs = tuple(
        IndexedMetricSpec(k, v["pointer"], MetricOrder(v["order"]))
        for k, v in metrics.items()
    )
    extract_indexed_metrics(None, specs)
    config = OperationalConfig(
        stage_ttls=StageTTLs(**payload["stage_ttls"]),
        **{
            f.name: payload[f.name]
            for f in fields(OperationalConfig)
            if f.name != "stage_ttls" and f.name in payload
        },
    )
    return DirectionRecord(
        direction_id=payload.get("direction_id") or uuid4().hex,
        title=payload["title"],
        description=payload.get("description", ""),
        status=DirectionStatus.ACTIVE
        if auto_approve
        else DirectionStatus.PENDING_APPROVAL,
        created_by=actor_id,
        created_at=now,
        updated_at=now,
        hypothesis_schema=payload["hypothesis_schema"],
        verification_rubric=payload["verification_rubric"],
        execution_profile=ExecutionProfile(
            profile["runner_type"],
            slots("input_slots"),
            profile["evidence_schema"],
            slots("output_slots"),
        ),
        acceptance_criteria=payload["acceptance_criteria"],
        indexed_metrics=specs,
        config=config,
        supersedes_direction_id=payload.get("supersedes_direction_id"),
        indexed_metric_aggregations={
            k: MetricAggregation(v.get("aggregation", "median"))
            for k, v in metrics.items()
        },
    )


class AvgrsService:
    """Transport-agnostic service facade coordinating Auth, Stores, Gates, and Clock.

    Cross-cutting M2-I invariants (Items 15–20 & Clarifications 1–4):
    - **Item 15 (Transitive Lease Invalidation):** Ancestor rollback permanently
      invalidates all active stage-advancing leases (`SEMANTIC_AUDIT`,
      `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) on transitively `TAINTED` descendants
      while keeping `DISPUTE_REVIEW` leases on descendants intact. Ancestor `Redo`
      restores fresh-claim eligibility without resurrecting invalidated leases
      (`409 STAGE_INVALIDATED`).
    - **Item 16 (`attempt_epoch` Partial Attestations):** Committed `PENDING`
      evidence attestations are preserved during temporary ancestor quarantine
      (active stage-advancing leases invalidated, new claims/submissions blocked
      during quarantine, `stage_deadline` keeps ticking, resumed upon ancestor `Redo`
      before expiry), while own-stage rollback increments `attempt_epoch` to
      invalidate old partial attestations.
    - **Item 18 (Idempotency Replay Precedence):** Caller authentication +
      actor-scoped `IdempotencyStore` lookup runs BEFORE lifecycle, lease, stage,
      cooldown, or taint checks, caches ONLY committed `2xx` responses inside the
      same SQL tx (never `4xx`/`5xx`), replays exact original status & body without
      reapplying side effects, and raises `409 IDEMPOTENCY_CONFLICT` on mismatched
      request fingerprint.
    - **Item 19 (Lowered `max_voids_per_node`):** Historical replay passes
      `max(current_policy.max_voids_per_node, historical_void_count)` to
      `avgrs.core.projection.project` (leaving locked M1-T/M1-I core untouched),
      while new `TX_VOIDED` and dispute opening enforce strict
      `current_policy.max_voids_per_node`. Lowering the cap below `total_voids`
      transitions ALL `OPEN` disputes (including potential `UPHOLD_KILL`) on
      affected nodes to `SUPERSEDED` and invalidates their `DISPUTE_REVIEW` leases;
      raising the cap later never reopens `SUPERSEDED` disputes; forward progress
      remains permitted.
    - **Item 20 (Persistent `--test-clock`):** `get_test_clock()` and
      `advance_test_clock(seconds >= 0)` operate on a logical clock persisted
      alongside the test DB and are mounted ONLY when `enable_test_clock=True`.
    """

    def __init__(
        self,
        *,
        state_store: StateStore,
        blob_store: BlobStore,
        auth_policy: AuthPolicy,
        gates: GateRegistry,
        clock: Clock,
        lease_scheduler: LeaseScheduler,
        event_sink: EventSink,
        friction_buffer: FrictionRingBuffer | None = None,
        auto_approve_directions: bool = False,
        max_artifact_bytes: int = MAX_ARTIFACT_BYTES,
        enable_test_clock: bool = False,
        protocol_version: str = PROTOCOL_VERSION,
        schema_version: str = SCHEMA_VERSION,
        reputation_config: ReputationConfig | None = None,
        scheduler_config: AssignmentSchedulerConfig | None = None,
        deterministic_verifiers: Mapping[str, DeterministicVerifier] | None = None,
    ) -> None:
        self._state_store = state_store
        self._blob_store = blob_store
        self._auth_policy = auth_policy
        self._gates = gates
        self._clock = clock
        self._lease_scheduler = lease_scheduler
        self._event_sink = event_sink
        self._friction_buffer = (
            friction_buffer if friction_buffer is not None else FrictionRingBuffer()
        )
        self._auto_approve_directions = auto_approve_directions
        self._max_artifact_bytes = max_artifact_bytes
        self._enable_test_clock = enable_test_clock
        self._protocol_version = protocol_version
        self._schema_version = schema_version
        self._reputation_config = reputation_config or (
            lease_scheduler.rep_config
            if isinstance(lease_scheduler, AssignedLeaseScheduler)
            else None
        )
        self._scheduler_config = scheduler_config or (
            lease_scheduler.config
            if isinstance(lease_scheduler, AssignedLeaseScheduler)
            else None
        )
        self._release_limiter = adapters.InMemoryRateLimiter()
        self._deterministic_verifiers: dict[str, DeterministicVerifier] = (
            dict(deterministic_verifiers) if deterministic_verifiers is not None else {}
        )
        if isinstance(state_store, SqliteStateStore):
            state_store.reputation_config = self._reputation_config
            state_store.scheduler_config = self._scheduler_config
            state_store._clock = clock
            state_store._auth_policy = auth_policy

    @property
    def auth_policy(self) -> AuthPolicy:
        """Expose configured ingress `AuthPolicy` for transport authentication."""
        return self._auth_policy

    @property
    def event_sink(self) -> EventSink:
        """Expose configured post-commit `EventSink` (e.g. `BroadcasterEventSink`)."""
        return self._event_sink

    @property
    def friction_buffer(self) -> FrictionRingBuffer:
        """Expose the bounded in-memory `FrictionRingBuffer`."""
        return self._friction_buffer

    @property
    def test_clock_enabled(self) -> bool:
        """Return whether deterministic `--test-clock` advancement is enabled."""
        return self._enable_test_clock

    def read_visibility(
        self, actor: Actor, *, write: bool = False
    ) -> AbstractContextManager[Visibility]:

        if isinstance(self._state_store, SqliteStateStore):
            return self._state_store.read_visibility(
                actor, self._clock.now(), write=write
            )
        return nullcontext(Visibility())

    def visible_notification(self, actor: Actor, data: dict) -> bool:
        nid = data.get("node_id")
        if nid or data.get("lease_id"):
            with self.read_visibility(actor) as access:
                if (
                    nid in access.hidden
                    or data.get("lease_id") in access.private_leases
                ):
                    return False
                if nid in access.owned_private and "actor_id" in data:
                    return False
        return True

    def record_friction(
        self,
        *,
        kind: FrictionKind | str,
        actor_id: str,
        method: str,
        path: str,
        status_code: int,
        error_code: str | None,
        message: str,
        direction_id: str | None = None,
        node_id: str | None = None,
        lease_id: str | None = None,
        retry_after_sec: float | None = None,
        timestamp: float | None = None,
    ) -> FrictionEvent | None:
        """Record a 4xx friction error (never 401) or lease surrender and fan out."""
        friction_kind = FrictionKind(kind)
        if (
            friction_kind == FrictionKind.HTTP_ERROR
            and status_code not in RECORDED_FRICTION_STATUS_CODES
            and not (path == "/mcp" and status_code == 404)
        ):
            return None
        entry = FrictionEvent(
            id=uuid4().hex,
            timestamp=self._clock.now() if timestamp is None else timestamp,
            kind=friction_kind,
            actor_id=actor_id or "anonymous",
            method=method,
            path=path,
            status_code=status_code,
            error_code=error_code,
            message=message,
            direction_id=direction_id,
            node_id=node_id,
            lease_id=lease_id,
            retry_after_sec=retry_after_sec,
        )
        recorded = self._friction_buffer.record(entry)
        if recorded is not None and isinstance(self._event_sink, BroadcasterEventSink):
            try:
                self._event_sink.publish_friction(recorded)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Friction broadcast notification failed"
                )
        return recorded

    def authorize_observability(
        self,
        actor: Actor,
        *,
        direction_id: str | None = None,
    ) -> float:
        """Authorize `AuthAction.READ_OBSERVABILITY` and return current timestamp."""
        now = self._clock.now()
        direction = (
            self._state_store.get_direction(direction_id)
            if direction_id is not None
            else None
        )
        self._auth_policy.authorize(
            actor,
            AuthAction.READ_OBSERVABILITY,
            direction=direction,
            now=now,
        )
        return now

    def _require_system_admin(self, actor: Actor) -> None:
        if not actor.is_authenticated:
            raise ServiceError(
                code=ApiErrorCode.UNAUTHORIZED,
                status_code=401,
                message="authentication required",
            )
        if actor.scopes is not None or not actor.has_role(ActorRole.SYSTEM_ADMIN):
            raise ServiceError(
                code=ApiErrorCode.FORBIDDEN,
                status_code=403,
                message="SYSTEM_ADMIN role required",
            )

    def _admin(self, actor: Actor, direction_id: str) -> float:
        now = self._clock.now()
        self._auth_policy.authorize(
            actor,
            AuthAction.ADMIN_DIRECTION,
            direction=self.get_direction(actor, direction_id),
            now=now,
        )
        return now

    def _check_refs(self, refs: Sequence[ArtifactRef]) -> None:
        for ref in refs:
            meta = _required(self._state_store.get_blob_metadata(ref.sha256))
            if ref.media_type != meta.media_type:
                raise ServiceError(
                    code=ApiErrorCode.ARTIFACT_MEDIA_TYPE_MISMATCH,
                    message="Media type differs from stored artifact",
                )
            if ref.size_bytes != meta.size_bytes:
                raise _invalid("Artifact size differs from stored artifact")

    def _run_deterministic_verifier(
        self,
        *,
        verifier_name: str,
        ctx: DeterministicVerificationContext,
    ) -> None:
        verifier = self._deterministic_verifiers.get(verifier_name)
        if verifier is None:
            raise _invalid(
                f"Deterministic verifier {verifier_name!r} is not registered"
            )
        error = verifier(ctx)
        if error is not None:
            raise _invalid(error or "Deterministic verification failed")

    # -- Directions (Stage 5.2) ----------------------------------------------------

    @_write
    def create_direction(
        self,
        actor: Actor,
        payload: JsonObject,
        *,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions` — Register a new Research Direction."""
        now = self._clock.now()
        self._auth_policy.authorize(actor, AuthAction.CREATE_DIRECTION, now=now)
        verifier_name = payload.get("deterministic_verifier")
        if verifier_name is not None:
            if not isinstance(verifier_name, str) or not verifier_name.strip():
                raise _invalid("deterministic_verifier must be a non-empty string")
            if verifier_name not in self._deterministic_verifiers:
                raise _invalid(f"Unknown deterministic_verifier {verifier_name!r}")
        store = self._state_store
        if (
            self._scheduler_config is not None
            and "max_in_flight_per_sponsor" not in payload
        ):
            payload = dict(
                payload,
                max_in_flight_per_sponsor=(
                    self._scheduler_config.max_active_proposals_per_sponsor
                ),
            )
        return store.create_direction_atomic(
            _direction(
                payload, actor.effective_actor_id, now, self._auto_approve_directions
            )
        )

    def list_directions(
        self,
        actor: Actor,
        *,
        status: DirectionStatus | None = None,
        runner_type: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[DirectionRecord]:
        """`GET /api/v1/directions` — List Directions with cursor pagination."""
        return self._state_store.list_directions(
            status=status, runner_type=runner_type, cursor=cursor, limit=limit
        )

    def get_direction(
        self,
        actor: Actor,
        direction_id: str,
    ) -> DirectionRecord:
        """`GET /api/v1/directions/{direction_id}` — Fetch full Direction contract."""
        return _required(self._state_store.get_direction(direction_id))

    @_write
    def approve_direction(
        self,
        actor: Actor,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions/{direction_id}/approve` — Transition to `ACTIVE`."""
        return self._state_store.transition_direction_status_atomic(
            direction_id=direction_id,
            target_status=DirectionStatus.ACTIVE,
            actor_id=actor.actor_id,
            now=self._admin(actor, direction_id),
            reason=reason,
        )

    @_write
    def deny_direction(
        self,
        actor: Actor,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions/{direction_id}/deny` — Transition to `DENIED`."""
        return self._state_store.transition_direction_status_atomic(
            direction_id=direction_id,
            target_status=DirectionStatus.DENIED,
            actor_id=actor.actor_id,
            now=self._admin(actor, direction_id),
            reason=reason,
        )

    @_write
    def archive_direction(
        self,
        actor: Actor,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions/{direction_id}/archive` — Archive Direction."""
        return self._state_store.transition_direction_status_atomic(
            direction_id=direction_id,
            target_status=DirectionStatus.ARCHIVED,
            actor_id=actor.actor_id,
            now=self._admin(actor, direction_id),
            reason=reason,
        )

    @_write
    def patch_direction_config(
        self,
        actor: Actor,
        direction_id: str,
        patch: OperationalConfigPatch,
    ) -> DirectionRecord:
        """`PATCH /api/v1/directions/{direction_id}/config` — Prospective knobs only.

        Rejects any attempt to mutate `IMMUTABLE_DIRECTION_FIELDS` with
        `400 IMMUTABLE_FIELD`.
        Item 19: Lowering `max_voids_per_node` below a node's `total_voids`
        atomically transitions ALL `OPEN` disputes on affected nodes (blocking both
        `UPHOLD_ROLLBACK` and `UPHOLD_KILL` uniformly) to `SUPERSEDED` and
        invalidates their active `DISPUTE_REVIEW` leases (`409 STAGE_INVALIDATED`).
        Historical reads use `max(current_policy.max_voids_per_node,
        historical_void_count)`; raising the cap later never reopens `SUPERSEDED`
        disputes; ordinary forward progress remains permitted.
        """
        return self._state_store.patch_direction_config_atomic(
            direction_id=direction_id,
            patch=patch,
            actor_id=actor.actor_id,
            now=self._admin(actor, direction_id),
        )

    # -- Content-Addressed Artifact Store (Stage 5.2) ------------------------------

    @_write
    def upload_artifact(
        self,
        actor: Actor,
        stream: Iterable[bytes],
        *,
        media_type: str,
        expected_sha256: str | None = None,
        idempotency_key: str | None = None,
    ) -> BlobMetadata:
        """`POST /api/v1/artifacts` — Stream raw bytes, hash server-side, dedup."""
        self._auth_policy.authorize(
            actor, AuthAction.UPLOAD_ARTIFACT, now=self._clock.now()
        )
        meta = self._blob_store.put_stream(
            stream,
            media_type=media_type,
            expected_sha256=expected_sha256,
            max_bytes=self._max_artifact_bytes,
        )
        return self._state_store.register_blob_metadata(meta)

    def head_artifact(
        self,
        actor: Actor,
        sha256: str,
    ) -> BlobMetadata:
        """`HEAD /api/v1/artifacts/{sha256}` — Existence & metadata lookup."""
        return _required(self._state_store.get_blob_metadata(sha256))

    def download_artifact(
        self,
        actor: Actor,
        sha256: str,
        *,
        chunk_size: int = 65_536,
    ) -> tuple[BlobMetadata, Iterator[bytes]]:
        """`GET /api/v1/artifacts/{sha256}` — Stream raw immutable bytes."""
        meta = self.head_artifact(actor, sha256)
        _, stream = self._blob_store.get_stream(sha256, chunk_size=chunk_size)
        return meta, stream

    # -- Nodes, Events & Graph Traversal Queries (Stage 5.2) -----------------------

    @_write
    def create_node(
        self,
        actor: Actor,
        direction_id: str,
        *,
        lineage_kind: LineageKind,
        parents: Sequence[PinnedParent],
        payload: JsonObject,
        input_artifacts: Sequence[ArtifactRef] = (),
        informational_edges: Sequence[InformationalEdge] = (),
        external_refs: Sequence[str] = (),
        idempotency_key: str | None = None,
    ) -> NodeView:
        """`POST /api/v1/directions/{direction_id}/nodes` — Submit `PROPOSAL`."""
        direction = self.get_direction(actor, direction_id)
        now = self._clock.now()
        self._auth_policy.authorize(
            actor, AuthAction.SUBMIT_PROPOSAL, direction=direction, now=now
        )
        if direction.status != DirectionStatus.ACTIVE:
            raise ServiceError(
                code=ApiErrorCode.DIRECTION_NOT_ACTIVE,
                message="Direction is not accepting proposals",
            )
        if not valid_payload(direction.hypothesis_schema, payload):
            raise _invalid("Hypothesis does not match Direction schema")
        self._check_refs(input_artifacts)
        if error := slot_error(
            direction.execution_profile.input_slots, input_artifacts
        ):
            raise ServiceError(code=error, message="Invalid proposal artifacts")
        node_id, tx_id = uuid4().hex, uuid4().hex
        edges = tuple(
            replace(e, source_node_id=node_id, source_tx_id=tx_id)
            for e in informational_edges
        )
        refs = tuple(dict.fromkeys(canonicalize_external_ref(r) for r in external_refs))
        return self._state_store.create_node_atomic(
            node_id=node_id,
            tx_id=tx_id,
            direction_id=direction_id,
            actor_id=actor.effective_actor_id,
            now=now,
            lineage_kind=lineage_kind,
            parents=tuple(parents),
            payload=payload,
            payload_hash=digest(payload),
            input_artifacts=tuple(input_artifacts),
            informational_edges=edges,
            external_refs=refs,
        )

    def list_nodes(
        self,
        actor: Actor,
        direction_id: str,
        *,
        stage: NodeStage | None = None,
        exclude_tainted: bool = False,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[NodeView]:
        """`GET /api/v1/directions/{direction_id}/nodes` — List projected nodes."""
        self.get_direction(actor, direction_id)
        return self._state_store.list_nodes(
            direction_id,
            now=self._clock.now(),
            stage=stage,
            exclude_tainted=exclude_tainted,
            exclude_disputed=exclude_disputed,
            cursor=cursor,
            limit=limit,
        )

    def get_frontier(
        self,
        actor: Actor,
        direction_id: str,
        *,
        sort_by: str | None = None,
        order: MetricOrder | None = None,
        exclude_tainted: bool = True,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[NodeView]:
        """`GET /api/v1/directions/{direction_id}/frontier` — Eligible parents."""
        direction = self.get_direction(actor, direction_id)
        if sort_by and sort_by not in {m.name for m in direction.indexed_metrics}:
            raise _invalid("Unknown indexed metric")
        return self._state_store.query_frontier(
            direction_id,
            now=self._clock.now(),
            sort_by=sort_by,
            order=order,
            exclude_tainted=exclude_tainted,
            exclude_disputed=exclude_disputed,
            cursor=cursor,
            limit=limit,
        )

    def get_direction_graph(
        self,
        actor: Actor,
        direction_id: str,
        *,
        include_informational: bool = True,
    ) -> JsonObject:
        """`GET /api/v1/directions/{direction_id}/graph` — Compact topology export."""
        self.get_direction(actor, direction_id)
        return self._state_store.get_direction_graph(
            direction_id,
            now=self._clock.now(),
            include_informational=include_informational,
        )

    def get_node(
        self,
        actor: Actor,
        node_id: str,
    ) -> NodeView:
        """`GET /api/v1/nodes/{node_id}` — Full projected node state."""
        if isinstance(self._state_store, SqliteStateStore):
            return self._state_store.node_detail(node_id, now=self._clock.now())
        return _required(self._state_store.get_node(node_id, now=self._clock.now()))

    def get_node_events(
        self,
        actor: Actor,
        node_id: str,
    ) -> tuple[NodeEvent, ...]:
        """`GET /api/v1/nodes/{node_id}/events` — Raw append-only event log."""
        return _required(self._state_store.get_node_events(node_id) or None)

    def get_node_lineage(
        self,
        actor: Actor,
        node_id: str,
        *,
        direction: LineageDirection = LineageDirection.BOTH,
        depth: int = 3,
        include_informational: bool = False,
    ) -> JsonObject:
        """`GET /api/v1/nodes/{node_id}/lineage` — Directed neighborhood query."""
        return self._state_store.get_node_lineage(
            node_id,
            now=self._clock.now(),
            direction=direction,
            depth=depth,
            include_informational=include_informational,
        )

    @_write
    def extract_subgraph(
        self,
        actor: Actor,
        *,
        seed_node_ids: Sequence[str],
        depth: int = 2,
        include_informational: bool = True,
        include_cross_direction: bool = False,
        idempotency_key: str | None = None,
    ) -> JsonObject:
        """`POST /api/v1/graph/subgraph` — Multi-seed subgraph extraction."""
        return self._state_store.extract_subgraph(
            now=self._clock.now(),
            seed_node_ids=seed_node_ids,
            depth=depth,
            include_informational=include_informational,
            include_cross_direction=include_cross_direction,
        )

    def list_edges(
        self,
        actor: Actor,
        *,
        relation: InformationalRelation | None = None,
        direction_id: str | None = None,
        source_node_id: str | None = None,
        target_node_id: str | None = None,
        include_inactive: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[InformationalEdgeRecord]:
        """`GET /api/v1/edges` — Filterable informational edge query."""
        return self._state_store.list_edges(
            now=self._clock.now(),
            relation=relation,
            direction_id=direction_id,
            source_node_id=source_node_id,
            target_node_id=target_node_id,
            include_inactive=include_inactive,
            cursor=cursor,
            limit=limit,
        )

    def find_external_refs(
        self,
        actor: Actor,
        *,
        uri: str,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ExternalRefLookupResult:
        """`GET /api/v1/external-refs?uri=...` — Cross-Direction citation lookup."""
        return self._state_store.find_nodes_by_external_ref(
            canonicalize_external_ref(uri),
            now=self._clock.now(),
            cursor=cursor,
            limit=limit,
        )

    # -- Unified Pull-Based Leases (Stage 5.2) -------------------------------------

    def _authorize_claim_directions(
        self,
        actor: Actor,
        work_kind: WorkKind,
        direction_ids: Sequence[str] | None,
        now: float,
    ) -> tuple[str, ...] | None:
        """Authorize `CLAIM_LEASE` with concrete `DirectionRecord` context (Inv. 6)."""
        if direction_ids and len(direction_ids) == 1:
            did = direction_ids[0]
            self._auth_policy.authorize(
                actor,
                AuthAction.CLAIM_LEASE,
                direction=self._state_store.get_direction(did),
                work_kind=work_kind,
                now=now,
            )
            return (did,)
        try:
            self._auth_policy.authorize(
                actor, AuthAction.CLAIM_LEASE, work_kind=work_kind, now=now
            )
        except ServiceError as exc:
            if exc.code != ApiErrorCode.FORBIDDEN:
                raise
            if not direction_ids:
                allowed_dirs: list[str] = []
                for did in sorted(actor.admin_direction_ids):
                    direction = self._state_store.get_direction(did)
                    if direction is None:
                        continue
                    try:
                        self._auth_policy.authorize(
                            actor,
                            AuthAction.CLAIM_LEASE,
                            direction=direction,
                            work_kind=work_kind,
                            now=now,
                        )
                    except ServiceError as dir_exc:
                        if dir_exc.code != ApiErrorCode.FORBIDDEN:
                            raise
                    else:
                        allowed_dirs.append(did)
                if not allowed_dirs:
                    raise
                return tuple(allowed_dirs)
            for did in direction_ids:
                direction = self._state_store.get_direction(did)
                if direction is None:
                    raise
                self._auth_policy.authorize(
                    actor,
                    AuthAction.CLAIM_LEASE,
                    direction=direction,
                    work_kind=work_kind,
                    now=now,
                )
            return tuple(direction_ids)
        return tuple(direction_ids) if direction_ids else None

    @_write
    def checkin_worker(
        self,
        actor: Actor,
        *,
        runner_types: Sequence[str],
        capability_tags: Sequence[str],
        free_slots: int,
        ttl_sec: float = 90,
    ) -> JsonObject:
        now = self._clock.now()
        self._auth_policy.authorize(actor, AuthAction.READ_DIRECTION, now=now)
        if not actor.is_authenticated:
            raise ServiceError(code=ApiErrorCode.UNAUTHORIZED, message="Login required")
        if not 60 <= ttl_sec <= 120 or free_slots < 0:
            raise _invalid("Invalid worker capacity or heartbeat lifetime")
        self._state_store.checkin_atomic(
            actor.effective_actor_id,
            runner_types,
            capability_tags,
            free_slots,
            ttl_sec,
            now,
        )
        return {"expires_at": now + ttl_sec}

    def get_hand(
        self,
        actor: Actor,
        *,
        direction_id: str,
        work_kind: WorkKind,
    ) -> JsonObject:
        return self._discover(actor, direction_id, work_kind, "DEALT_HAND")

    def list_open_work(
        self,
        actor: Actor,
        *,
        direction_id: str,
        work_kind: WorkKind,
    ) -> JsonObject:
        return self._discover(actor, direction_id, work_kind, "OPEN_PICK")

    def _discover(
        self,
        actor: Actor,
        direction_id: str,
        work_kind: WorkKind,
        policy: str,
    ) -> JsonObject:
        now = self._clock.now()
        work_kind = WorkKind(work_kind)
        self._authorize_claim_directions(actor, work_kind, [direction_id], now)
        if not actor.is_authenticated or (
            work_kind == WorkKind.EVIDENCE_RUN
            and not actor.has_role(ActorRole.EVIDENCER)
        ):
            raise ServiceError(
                code=ApiErrorCode.FORBIDDEN, message="Worker role required"
            )
        _required(self._state_store.get_direction(direction_id))
        items: list[JsonObject] = []
        self._state_store.claim_lease_atomic(
            actor_id=actor.effective_actor_id,
            worker_id="",
            work_kind=work_kind,
            direction_ids=[direction_id],
            runner_types=None,
            exclude_disputed=False,
            requested_ttl_sec=None,
            now=now,
            scheduler=self._lease_scheduler,
            discovery=policy,
            previews=items,
            **self._worker_options(work_kind),
        )
        return {"items": items}

    def _worker_options(self, work_kind: WorkKind) -> dict[str, object]:
        options: dict[str, object] = {}
        if isinstance(self._state_store, SqliteStateStore) and hasattr(
            self._auth_policy, "lease_sponsors"
        ):
            options["eligible_sponsors"] = self._auth_policy.lease_sponsors(work_kind)
            if hasattr(self._auth_policy, "worker_profiles"):
                options["profiles"] = self._auth_policy.worker_profiles()
        return options

    @_write
    def claim_lease(
        self,
        actor: Actor,
        *,
        work_kind: WorkKind,
        worker_id: str,
        direction_ids: Sequence[str] | None = None,
        runner_types: Sequence[str] | None = None,
        exclude_disputed: bool = False,
        requested_ttl_sec: float | None = None,
        target_node_id: str | None = None,
        opaque_work_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> ClaimLeaseResult | None:
        """`POST /api/v1/leases/claim` — Claim lease, or `None` (`204 No Content`).

        Item 15/16: Blocks stage-advancing claims while a node is `TAINTED`; after
        ancestor `Redo` before `stage_deadline`, fresh claims succeed while actors
        with preserved `PENDING` attestations in the current `attempt_epoch` remain
        excluded from reclaiming the same attempt.
        Item 18: Actor-scoped `2xx`-only idempotency lookup precedes claim checks.
        Invariant 6: Uses `lease_actor_eligibility_error` and concrete Direction
        authorization so actors ineligible to submit are never granted leases.
        """
        now = self._clock.now()
        effective_direction_ids = self._authorize_claim_directions(
            actor, work_kind, direction_ids, now
        )
        options = self._worker_options(work_kind)
        if target_node_id == "" or opaque_work_id == "":
            raise _invalid("Empty work target")
        if target_node_id is not None or opaque_work_id is not None:
            if (
                not direction_ids
                or len(direction_ids) != 1
                or (target_node_id is not None and opaque_work_id is not None)
            ):
                raise _invalid("Targeted claims require one Direction and one target")
            options.update(target_node_id=target_node_id, opaque_work_id=opaque_work_id)
        result = self._state_store.claim_lease_atomic(
            actor_id=actor.effective_actor_id,
            worker_id=worker_id,
            work_kind=work_kind,
            direction_ids=effective_direction_ids,
            runner_types=runner_types,
            exclude_disputed=exclude_disputed,
            requested_ttl_sec=requested_ttl_sec,
            now=now,
            scheduler=self._lease_scheduler,
            **options,
        )
        if result is None:
            return None
        lease, node, review = result
        return ClaimLeaseResult(
            lease,
            node,
            review if isinstance(review, DisputeRecord) else None,
            review if isinstance(review, RepinRequest) else None,
            _required(
                self._state_store.get_direction(lease.direction_id)
            ).config.scope_rubric,
        )

    @_write
    def renew_lease(
        self,
        actor: Actor,
        lease_id: str,
        *,
        claim_token: str,
        extend_sec: float | None = None,
        idempotency_key: str | None = None,
    ) -> LeaseRecord:
        """`POST /api/v1/leases/{lease_id}/renew` — Heartbeat & invalidation check.

        Item 15 & 19: Returns `409 STAGE_INVALIDATED` if permanently invalidated by
        local rollback, transitive ancestor rollback (for stage-advancing leases even
        after ancestor `Redo`; `DISPUTE_REVIEW` leases on descendants stay intact),
        or dispute supersession from a lowered `max_voids_per_node`.
        Invariant 6: Re-checks `AuthPolicy.authorize` with concrete Direction context.
        """
        now = self._clock.now()
        summary = _required(self._state_store.get_lease_summary(lease_id, now=now))
        direction = _required(self._state_store.get_direction(summary.direction_id))
        self._auth_policy.authorize(
            actor,
            AuthAction.CLAIM_LEASE,
            direction=direction,
            work_kind=summary.work_kind,
            now=now,
        )
        return self._state_store.renew_lease_atomic(
            lease_id=lease_id,
            claim_token=claim_token,
            extend_sec=extend_sec,
            now=now,
        )

    @_write
    def submit_lease(
        self,
        actor: Actor,
        lease_id: str,
        *,
        claim_token: str,
        idempotency_key: str,
        payload: JsonObject,
        artifact_refs: Sequence[ArtifactRef] = (),
        informational_edges: Sequence[InformationalEdge] = (),
    ) -> SubmitLeaseResult:
        """`POST /api/v1/leases/{lease_id}/submit` — Route payload into target Gate.

        Precedence & invariants (Items 15–19):
        1. Authenticate `actor` and resolve actor-scoped `IdempotencyStore` record
           BEFORE lifecycle, lease, stage, cooldown, or taint checks (Item 18):
           identical retry of a committed `2xx` submission replays the exact original
           status & body with zero re-applied side effects; differing fingerprint
           raises `409 IDEMPOTENCY_CONFLICT`; `4xx`/`5xx` failures are NEVER cached.
        2. Reject invalidated leases (`409 STAGE_INVALIDATED`, Item 15/19) and
           quarantined nodes during ancestor taint (Item 16).
        3. Preserve `attempt_epoch` across temporary ancestor quarantine and
           increment `attempt_epoch` on own-stage rollback (Item 16).
        4. Aggregate multi-evidencer indexed metrics via `aggregate_indexed_metrics`
           (Item 17) and enforce strict `current_policy.max_voids_per_node` on new
           `TX_VOIDED` commits while permitting ordinary forward progress (Item 19).
        """
        now = self._clock.now()
        store = self._state_store
        ctx = store.load_lease_submission_context(
            lease_id=lease_id, claim_token=claim_token, now=now
        )
        lease = ctx.lease
        # Invariant 6: Re-check live authz after Item 18 idempotency replay and
        # claim_token verification so revoked roles cannot finalize held leases.
        self._auth_policy.authorize(
            actor,
            AuthAction.CLAIM_LEASE,
            direction=ctx.direction,
            work_kind=lease.work_kind,
            now=now,
        )
        if lease.work_kind == WorkKind.REPIN_REVIEW:
            if not isinstance(store, SqliteStateStore):
                raise ServiceError(
                    code=ApiErrorCode.NOT_FOUND, message="Re-pin support unavailable"
                )
            result = store.commit_repin_atomic(
                lease_id=lease_id,
                claim_token=claim_token,
                payload=payload,
                now=now,
            )
            verifier_name = ctx.direction.config.deterministic_verifier
            if verifier_name is not None:
                self._run_deterministic_verifier(
                    verifier_name=verifier_name,
                    ctx=DeterministicVerificationContext(
                        direction=ctx.direction,
                        projected_node=ctx.node_view.projected,
                        node_payload=ctx.node_view.payload,
                        evidence_attestations=ctx.node_view.evidence_attestations,
                        gate_type=GateType.REPIN,
                        submission=GateSubmission(
                            lease_id,
                            actor.effective_actor_id,
                            lease.pinned_tx_id,
                            payload,
                            tuple(artifact_refs),
                            tuple(informational_edges),
                            ctx.dispute,
                        ),
                    ),
                )
            return SubmitLeaseResult(
                GateSubmitOutcome.COMMIT,
                result.tx_ids,
                result.effective_stage,
                attestation_id=result.attestation_id,
            )
        if lease.work_kind == WorkKind.ATTRIBUTION_REVIEW:
            if not isinstance(store, SqliteStateStore):
                raise ServiceError(
                    code=ApiErrorCode.NOT_FOUND,
                    message="Attribution review support unavailable",
                )
            result = store.commit_attribution_review_atomic(
                lease_id=lease_id,
                claim_token=claim_token,
                payload=payload,
                now=now,
            )
            if lease.opaque_work_id is not None:
                return SubmitLeaseResult(
                    GateSubmitOutcome.COMMIT,
                    (),
                    result.effective_stage,
                    submission_ref=uuid4().hex,
                )
            return SubmitLeaseResult(
                GateSubmitOutcome.COMMIT,
                result.tx_ids,
                result.effective_stage,
                attestation_id=result.attestation_id,
            )
        gate_type = {
            WorkKind.SEMANTIC_AUDIT: GateType.SEMANTIC,
            WorkKind.EVIDENCE_RUN: GateType.EVIDENCE,
            WorkKind.ACCEPTANCE_REVIEW: GateType.ACCEPTANCE,
            WorkKind.DISPUTE_REVIEW: GateType.DISPUTE,
        }[lease.work_kind]
        self._check_refs(artifact_refs)
        submission = GateSubmission(
            lease_id,
            actor.effective_actor_id,
            lease.pinned_tx_id,
            payload,
            tuple(artifact_refs),
            tuple(informational_edges),
            ctx.dispute,
        )
        prior = ctx.prior_stage_attestations
        history = ()
        if gate_type == GateType.DISPUTE:
            history = store.get_node_events(lease.node_id)
        shadow = False
        has_tiebreaker = True
        if gate_type == GateType.SEMANTIC and isinstance(store, SqliteStateStore):
            shadow = store._shadow_enabled(ctx.node_view, ctx.direction)
            if shadow and len(prior) == 1:
                # Prior signers are excluded. The submitting sponsor still counts.
                structural, _ = store._sponsor_progress_counts(
                    ctx.node_view, ctx.direction, lease.work_kind, None, now
                )
                has_tiebreaker = structural > 1
        decision = self._gates.for_type(gate_type).evaluate(
            GateInput(
                direction=ctx.direction,
                projected_node=ctx.node_view.projected,
                prior_stage_attestations=prior,
                incoming_submission=submission,
                now=now,
                next_seq=ctx.next_seq,
                next_tx_id=uuid4().hex,
                secondary_tx_id=uuid4().hex,
                attempt_epoch=ctx.attempt_epoch,
                history=history,
                slot_idx=lease.slot_idx,
                shadow=shadow,
                has_tiebreaker=has_tiebreaker,
            )
        )
        if decision.outcome == GateOutcome.DENY:
            raise ServiceError(
                code=decision.deny_code or ApiErrorCode.INVALID_TRANSITION,
                message=decision.deny_reason or "Gate denied submission",
                details=decision.deny_details,
            )
        if (verifier_name := ctx.direction.config.deterministic_verifier) is not None:
            self._run_deterministic_verifier(
                verifier_name=verifier_name,
                ctx=DeterministicVerificationContext(
                    direction=ctx.direction,
                    projected_node=ctx.node_view.projected,
                    node_payload=ctx.node_view.payload,
                    evidence_attestations=ctx.node_view.evidence_attestations,
                    gate_type=gate_type,
                    submission=submission,
                ),
            )
        if decision.outcome == GateOutcome.PENDING:
            result = store.record_pending_attestation_atomic(
                lease_id=lease_id,
                claim_token=claim_token,
                pinned_tx_id=lease.pinned_tx_id,
                attestation=decision.attestation,
                now=now,
            )
        else:
            result = store.commit_gate_events_atomic(
                lease_id=lease_id,
                claim_token=claim_token,
                pinned_tx_id=lease.pinned_tx_id,
                attestation=decision.attestation,
                events=decision.events,
                accepted_informational_edges=decision.accepted_informational_edges,
                extracted_metrics=decision.extracted_metrics,
                dispute_id=lease.dispute_id,
                dispute_resolution=decision.dispute_resolution,
                resolution_reason_code=decision.resolution_reason_code,
                now=now,
            )
        if lease.opaque_work_id is not None:
            return SubmitLeaseResult(
                GateSubmitOutcome(decision.outcome),
                (),
                result.effective_stage,
                submission_ref=uuid4().hex,
            )
        return SubmitLeaseResult(
            GateSubmitOutcome(decision.outcome),
            result.tx_ids,
            result.effective_stage,
            result.dispute_status,
            result.attestation_id,
        )

    @_write
    def release_lease(
        self,
        actor: Actor,
        lease_id: str,
        *,
        claim_token: str,
        reason: str,
        retry_after_sec: float | None = None,
        idempotency_key: str | None = None,
    ) -> LeaseReleaseResult:
        """`POST /api/v1/leases/{lease_id}/release` — Infra-error surrender.

        Invariant 6: Intentionally skips `AuthPolicy.authorize` (requiring only
        authentication, lease ownership, and `claim_token`) so revoked workers
        can surrender held leases cleanly instead of stranding slots until expiry.
        """
        now = self._clock.now()
        if self._scheduler_config is not None:
            decision = self._release_limiter.check_and_consume(
                key=actor.effective_actor_id,
                now=now,
            )
            if not decision.allowed:
                raise ServiceError(
                    code=ApiErrorCode.RATE_LIMITED,
                    message="Lease release rate exceeded",
                    details={"retry_after_sec": decision.reset_after_sec},
                )
        result = self._state_store.release_lease_atomic(
            lease_id=lease_id,
            claim_token=claim_token,
            reason=reason,
            retry_after_sec=retry_after_sec,
            now=now,
        )
        summary = self._state_store.get_lease_summary(lease_id, now=now)
        self.record_friction(
            kind=FrictionKind.LEASE_RELEASED,
            actor_id=actor.actor_id,
            method="POST",
            path=f"/api/v1/leases/{lease_id}/release",
            status_code=200,
            error_code=None,
            message=reason,
            direction_id=summary.direction_id if summary is not None else None,
            node_id=summary.node_id if summary is not None else None,
            lease_id=lease_id,
            retry_after_sec=result.available_at - now,
            timestamp=now,
        )
        return result

    def _token_policy(self) -> SqliteTokenAuthPolicy:
        if not isinstance(self._auth_policy, SqliteTokenAuthPolicy):
            raise ServiceError(
                code=ApiErrorCode.NOT_FOUND, message="Token onboarding unavailable"
            )
        return self._auth_policy

    @_write
    def create_invite(
        self,
        actor: Actor,
        *,
        label: str,
        roles: Sequence[str],
        expires_in_sec: float,
        existing_actor_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> JsonObject:
        invite_id, code = self._token_policy().issue_invite(
            created_by=actor,
            label=label,
            roles=frozenset(roles),
            expires_at=self._clock.now() + expires_in_sec,
            existing_actor_id=existing_actor_id,
        )
        return {"invite_code": code, "invite_id": invite_id}

    @_write
    def accept_invite(
        self,
        *,
        invite_code: str,
        username: str,
        client_id: str = "local",
        idempotency_key: str | None = None,
    ) -> JsonObject:
        actor, token = self._token_policy().accept_invite(
            invite_code=invite_code,
            username=username,
            client_id=client_id,
        )
        return {"actor_id": actor.actor_id, "token": token}

    @_write
    def register_user(
        self,
        *,
        actor_id: str,
        client_id: str = "local",
        idempotency_key: str | None = None,
    ) -> JsonObject:
        actor, token = self._token_policy().register(actor_id, client_id=client_id)
        return {"actor_id": actor.actor_id, "token": token}

    @_write
    def mint_token(
        self,
        actor: Actor,
        *,
        label: str,
        scopes: Sequence[str] | None = None,
        expires_in_sec: float | None = None,
        idempotency_key: str | None = None,
    ) -> JsonObject:
        metadata, token = self._token_policy().mint_token(
            actor=actor,
            label=label,
            scopes=frozenset(scopes) if scopes is not None else None,
            expires_at=self._clock.now() + expires_in_sec
            if expires_in_sec is not None
            else None,
        )
        return {
            "actor_id": metadata.actor_id,
            "token_id": metadata.token_id,
            "token": token,
        }

    def list_tokens(self, actor: Actor) -> JsonObject:
        return {
            "items": [
                adapters._to_json(item)
                for item in self._token_policy().list_tokens(actor=actor)
            ]
        }

    @_write
    def revoke_token(self, actor: Actor, token_id: str) -> None:
        self._token_policy().revoke_token(actor=actor, token_id=token_id)

    @property
    def free_registration_enabled(self) -> bool:
        return (
            isinstance(self._auth_policy, SqliteTokenAuthPolicy)
            and self._auth_policy.enable_free_registration
        )

    @_write
    def request_repin(
        self,
        actor: Actor,
        node_id: str,
        *,
        parent_node_id: str,
        old_parent_tx_id: str,
        new_parent_tx_id: str,
        rationale: str,
        idempotency_key: str | None = None,
    ) -> RepinRequest:
        store = self._state_store
        if not isinstance(store, SqliteStateStore):
            raise ServiceError(
                code=ApiErrorCode.NOT_FOUND, message="Re-pin support unavailable"
            )
        now = self._clock.now()
        view = self.get_node(actor, node_id)
        self._auth_policy.authorize(
            actor,
            AuthAction.REQUEST_REPIN,
            direction=self.get_direction(actor, view.projected.direction_id),
            now=now,
        )
        return store.request_repin_atomic(
            node_id=node_id,
            parent_node_id=parent_node_id,
            old_parent_tx_id=old_parent_tx_id,
            new_parent_tx_id=new_parent_tx_id,
            requested_by=actor.effective_actor_id,
            rationale=rationale,
            now=now,
        )

    def list_repins(self, actor: Actor, node_id: str) -> CursorPage[RepinRequest]:
        self.get_node(actor, node_id)
        if not isinstance(self._state_store, SqliteStateStore):
            raise ServiceError(
                code=ApiErrorCode.NOT_FOUND, message="Re-pin support unavailable"
            )
        return self._state_store.list_repins(node_id, now=self._clock.now())

    def list_repins_global(
        self,
        actor: Actor,
        *,
        direction_id: str | None = None,
        status: RepinStatus | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[RepinRequest]:
        """`GET /api/v1/repins` — Cross-Direction filterable re-pin listing."""
        now = self.authorize_observability(actor, direction_id=direction_id)
        if not isinstance(self._state_store, SqliteStateStore):
            return CursorPage((), None)
        return self._state_store.list_all_repins(
            now=now,
            direction_id=direction_id,
            status=status,
            node_id=node_id,
            cursor=cursor,
            limit=limit,
        )

    # -- Dispute Pool & System (Stage 5.2) -----------------------------------------

    @_write
    def open_dispute(
        self,
        actor: Actor,
        node_id: str,
        *,
        target_tx_id: str,
        reason_code: str,
        rationale: str,
        evidence_artifacts: Sequence[ArtifactRef] = (),
        idempotency_key: str | None = None,
    ) -> DisputeRecord:
        """`POST /api/v1/nodes/{node_id}/disputes` — Open Dispute Pool entry.

        Item 18: Auth + actor-scoped `2xx`-only idempotency lookup runs before checks.
        Item 19: Enforces strict `total_voids < current_policy.max_voids_per_node`
        (`409 VOID_LIMIT_REACHED`).
        """
        now = self._clock.now()
        self._auth_policy.authorize(actor, AuthAction.OPEN_DISPUTE, now=now)
        self._check_refs(evidence_artifacts)
        return self._state_store.open_dispute_atomic(
            dispute_id=uuid4().hex,
            node_id=node_id,
            target_tx_id=target_tx_id,
            actor_id=actor.effective_actor_id,
            reason_code=reason_code,
            rationale=rationale,
            evidence_artifacts=tuple(evidence_artifacts),
            now=now,
        )

    def list_disputes(
        self,
        actor: Actor,
        *,
        direction_id: str | None = None,
        status: DisputeStatus | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[DisputeRecord]:
        """`GET /api/v1/disputes` — Filterable Direction-scoped Dispute Pool."""
        return self._state_store.list_disputes(
            now=self._clock.now(),
            direction_id=direction_id,
            status=status,
            node_id=node_id,
            cursor=cursor,
            limit=limit,
        )

    def get_dispute(
        self,
        actor: Actor,
        dispute_id: str,
    ) -> DisputeRecord:
        """`GET /api/v1/disputes/{dispute_id}` — Dispute detail & resolution."""
        return _required(
            self._state_store.get_dispute(dispute_id, now=self._clock.now())
        )

    def health(self) -> HealthStatus:
        """`GET /api/v1/health` — Readiness and protocol/schema version metadata."""
        return HealthStatus(
            protocol_version=self._protocol_version,
            schema_version=self._schema_version,
            test_clock_enabled=self._enable_test_clock,
        )

    # -- Authenticated Observability & Audit (v0.1.1 additive) ---------------------

    def get_me(self, actor: Actor) -> MeInfo:
        """`GET /api/v1/me` — Caller identity, roles, and admin Directions."""
        self.authorize_observability(actor)
        admin_ids = tuple(
            sorted(
                set(actor.admin_direction_ids)
                | set(self._state_store.list_admin_direction_ids(actor.actor_id))
            )
        )
        return MeInfo(
            actor_id=actor.actor_id,
            roles=tuple(sorted(actor.roles)),
            admin_direction_ids=admin_ids,
        )

    def get_my_reputation(self, actor: Actor) -> dict[str, object]:
        """`GET /api/v1/me/reputation` — Caller's current reputation summary."""
        now = self.authorize_observability(actor)
        sponsor = actor.effective_actor_id
        if isinstance(self._state_store, SqliteStateStore):
            return self._state_store.get_actor_reputation_summary(sponsor, now=now)
        return {
            "sponsor_actor_id": sponsor,
            "rep": None,
            "available_rep": None,
            "locked_rep": None,
            "epoch_gain": None,
            "epoch_gain_cap": None,
            "cooldown_until": None,
        }

    # -- System Admin Governance & Diagnostics (v0.2+ additive) --------------------

    def admin_get_reputation(self, actor: Actor) -> dict[str, object]:
        """`GET /api/v1/admin/reputation` — Admin reputation overview & configs."""
        self._require_system_admin(actor)
        now = self._clock.now()
        if not isinstance(self._state_store, SqliteStateStore):
            return {
                "reputation_config": None,
                "scheduler_config": None,
                "epoch_id": None,
                "sponsors": [],
            }
        return self._state_store.list_admin_reputation(now=now)

    def admin_list_rep_ledger(
        self,
        actor: Actor,
        *,
        sponsor_actor_id: str | None = None,
        kind: str | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> dict[str, object]:
        """`GET /api/v1/admin/reputation/ledger` — Paginated reputation ledger."""
        self._require_system_admin(actor)
        if not isinstance(self._state_store, SqliteStateStore):
            return {"items": [], "next_cursor": None}
        return self._state_store.list_rep_ledger(
            sponsor_actor_id=sponsor_actor_id,
            kind=kind,
            node_id=node_id,
            cursor=cursor,
            limit=limit,
        )

    def admin_list_rep_pairs(
        self, actor: Actor, *, limit: int = 200
    ) -> dict[str, object]:
        """`GET /api/v1/admin/reputation/pairs` — Pairwise interaction counts."""
        self._require_system_admin(actor)
        now = self._clock.now()
        if not isinstance(self._state_store, SqliteStateStore):
            return {"epoch_id": None, "items": []}
        return self._state_store.list_actor_pair_stats(now=now, limit=limit)

    def admin_get_canaries_summary(self, actor: Actor) -> dict[str, object]:
        """`GET /api/v1/admin/canaries/summary` — Aggregate canary metrics."""
        self._require_system_admin(actor)
        if not isinstance(self._state_store, SqliteStateStore):
            return {
                "total_registered": 0,
                "total_active": 0,
                "total_canary_slashes": 0,
                "total_canary_credits": 0,
                "by_direction": [],
            }
        return self._state_store.get_admin_canaries_summary()

    def admin_get_scheduler(self, actor: Actor) -> dict[str, object]:
        """`GET /api/v1/admin/scheduler` — Assignments, exclusions, & pending quorum."""
        self._require_system_admin(actor)
        now = self._clock.now()
        if not isinstance(self._state_store, SqliteStateStore):
            return {
                "assignments": [],
                "rollback_exclusions": [],
                "pending_quorum": [],
                "attribution_reviews": [],
                "work_progress": [],
            }
        eligible_by_kind: dict[WorkKind, Mapping[str, frozenset[str] | None]] | None = (
            {kind: self._auth_policy.lease_sponsors(kind) for kind in WorkKind}
            if hasattr(self._auth_policy, "lease_sponsors")
            else None
        )
        return self._state_store.get_admin_scheduler_snapshot(
            now=now,
            eligible_sponsors_by_kind=eligible_by_kind,
        )

    def admin_overview(self, actor: Actor) -> dict[str, object]:
        self._require_system_admin(actor)
        return self._token_policy().overview_admin(
            actor=actor, version=self._protocol_version
        )

    def admin_list_user_tokens(self, actor: Actor, *, actor_id: str) -> JsonObject:
        self._require_system_admin(actor)
        tokens = self._token_policy().list_tokens_admin(actor=actor, actor_id=actor_id)
        return {"items": [adapters._to_json(item) for item in tokens]}

    def admin_revoke_user_token(
        self, actor: Actor, *, actor_id: str, token_id: str
    ) -> None:
        self._require_system_admin(actor)
        self._token_policy().revoke_token_admin(
            actor=actor, actor_id=actor_id, token_id=token_id
        )

    def admin_revoke_invite(self, actor: Actor, *, invite_id: str) -> None:
        self._require_system_admin(actor)
        self._token_policy().revoke_invite(actor=actor, invite_id=invite_id)

    def admin_list_users(
        self, actor: Actor, *, invited_by: str | None = None
    ) -> dict[str, object]:
        """`GET /api/v1/admin/users` — List accounts & invitation attribution."""
        self._require_system_admin(actor)
        return self._token_policy().list_users_admin(actor=actor, invited_by=invited_by)

    def admin_disable_user(self, actor: Actor, *, actor_id: str) -> dict[str, object]:
        """`POST /api/v1/admin/users/{actor_id}/disable` — Disable user account."""
        self._require_system_admin(actor)
        return self._token_policy().disable_user(actor=actor, target_actor_id=actor_id)

    def admin_list_invites(
        self, actor: Actor, *, created_by: str | None = None
    ) -> dict[str, object]:
        """`GET /api/v1/admin/invites` — List safe invitation metadata."""
        self._require_system_admin(actor)
        return self._token_policy().list_invites_admin(
            actor=actor, created_by=created_by
        )

    def list_external_refs_directory(
        self,
        actor: Actor,
        *,
        direction_id: str | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[ExternalRefSummary]:
        """`GET /api/v1/external-refs` (list mode) — Authenticated URI directory."""
        self.authorize_observability(actor, direction_id=direction_id)
        return self._state_store.list_external_refs_index(
            direction_id=direction_id,
            q=q,
            cursor=cursor,
            limit=limit,
        )

    def list_leases(
        self,
        actor: Actor,
        *,
        direction_id: str | None = None,
        work_kind: WorkKind | None = None,
        actor_id: str | None = None,
        status: LeaseStatus | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[LeaseSummary]:
        """`GET /api/v1/leases` — Redacted active & historical lease listing."""
        now = self.authorize_observability(actor, direction_id=direction_id)
        return self._state_store.list_leases(
            direction_id=direction_id,
            work_kind=work_kind,
            actor_id=actor_id,
            status=status,
            now=now,
            cursor=cursor,
            limit=limit,
        )

    def list_activity(
        self,
        actor: Actor,
        *,
        direction_id: str | None = None,
        actor_id: str | None = None,
        kinds: Sequence[ActivityKind | str] | str | None = None,
        since: float | None = None,
        order: MetricOrder | str = MetricOrder.DESC,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[ActivityItem]:
        """`GET /api/v1/activity` — Unified chronological audit & telemetry feed."""
        now = self.authorize_observability(actor, direction_id=direction_id)
        parsed_kinds: tuple[ActivityKind, ...] | None = None
        if kinds is not None:
            raw_tokens = (
                [tok.strip() for tok in kinds.split(",")]
                if isinstance(kinds, str)
                else [str(tok).strip() for tok in kinds]
            )
            if not raw_tokens or any(not tok for tok in raw_tokens):
                raise _invalid("Invalid kinds filter")
            try:
                parsed_kinds = tuple(ActivityKind(tok) for tok in raw_tokens)
            except ValueError as exc:
                raise _invalid("Unknown activity kind") from exc
        if since is not None and not math.isfinite(since):
            raise _invalid("Invalid since timestamp")
        try:
            parsed_order = MetricOrder(order)
        except ValueError as exc:
            raise _invalid("Invalid order") from exc
        return self._state_store.list_activity(
            direction_id=direction_id,
            actor_id=actor_id,
            kinds=parsed_kinds,
            since=since,
            order=parsed_order,
            now=now,
            cursor=cursor,
            limit=limit,
            friction_entries=self._friction_buffer.snapshot(),
        )

    def list_actors(
        self,
        actor: Actor,
        *,
        direction_id: str | None = None,
    ) -> tuple[ActorSummary, ...]:
        """`GET /api/v1/actors` — Per-actor activity counts across tables & friction."""
        self.authorize_observability(actor, direction_id=direction_id)
        return self._state_store.list_actors(
            direction_id=direction_id,
            friction_entries=self._friction_buffer.snapshot(),
        )

    def get_test_clock(self) -> TestClockStatus:
        """`GET /api/v1/_test/clock` — Dev/test-only read of persisted logical clock.

        Item 20: Must only be exposed when `enable_test_clock=True` (`--test-clock`);
        returns `404` in production. Reads the persistent logical timestamp stored
        alongside the test DB without rewinding or advancing simulated time.
        """
        if not self._enable_test_clock:
            raise ServiceError(code=ApiErrorCode.NOT_FOUND, message="Clock disabled")
        return TestClockStatus(self._clock.now())

    @_write
    def advance_test_clock(
        self,
        seconds: float,
        *,
        actor: Actor | None = None,
        idempotency_key: str | None = None,
    ) -> TestClockAdvanceResult:
        """`POST /api/v1/_test/clock/advance` — Dev/test-only deterministic advance.

        Item 20: Accepts `seconds >= 0` (`0` is a valid no-op read returning
        `TestClockAdvanceResult(now=..., advanced_by=0.0)`) and persists the updated
        logical timestamp alongside the test DB across server restarts. Must only be
        exposed when `enable_test_clock=True` (`--test-clock`); `404` in production.
        """
        if not self._enable_test_clock:
            raise ServiceError(code=ApiErrorCode.NOT_FOUND, message="Clock disabled")
        if seconds < 0 or not math.isfinite(seconds):
            raise _invalid("Clock advance must be finite and non-negative")
        return TestClockAdvanceResult(self._clock.advance(seconds), float(seconds))

    def set_test_reputation(
        self,
        *,
        sponsor_actor_id: str,
        rep: float,
        created_at: float | None = None,
    ) -> JsonObject:
        """`POST /api/v1/_test/reputation` — Dev/test-only reputation seed hook."""
        if not self._enable_test_clock:
            raise ServiceError(code=ApiErrorCode.NOT_FOUND, message="Clock disabled")
        if not isinstance(self._state_store, SqliteStateStore):
            raise ServiceError(
                code=ApiErrorCode.NOT_FOUND, message="Reputation store unavailable"
            )
        if isinstance(rep, bool) or not math.isfinite(rep) or rep < 0:
            raise _invalid("Reputation must be finite and non-negative")
        now = self._clock.now()
        ts = now if created_at is None else float(created_at)
        if isinstance(created_at, bool) or not math.isfinite(ts):
            raise _invalid("created_at must be finite")
        self._state_store.set_actor_reputation(
            sponsor_actor_id, rep=float(rep), created_at=ts, now=now
        )
        with self._state_store.transaction(write=False):
            row = self._state_store._db.execute(
                "SELECT created_at FROM actor_reputation WHERE sponsor_actor_id=?",
                (sponsor_actor_id,),
            ).fetchone()
        return {
            "sponsor_actor_id": sponsor_actor_id,
            "rep": float(rep),
            "created_at": float(row[0]) if row is not None else ts,
        }

    def register_test_canary(
        self,
        *,
        direction_id: str,
        payload: JsonObject,
        expected_verdict: str,
    ) -> JsonObject:
        """`POST /api/v1/_test/canaries` — Dev/test-only canary registration hook."""
        if not self._enable_test_clock:
            raise ServiceError(code=ApiErrorCode.NOT_FOUND, message="Clock disabled")
        if not isinstance(self._state_store, SqliteStateStore):
            raise ServiceError(
                code=ApiErrorCode.NOT_FOUND, message="Canary store unavailable"
            )
        try:
            verdict = AuditVerdict(expected_verdict)
        except ValueError as exc:
            raise _invalid("Invalid expected_verdict") from exc
        canary_id = self._state_store.register_canary_item(
            direction_id=direction_id,
            payload=payload,
            expected_verdict=verdict,
            now=self._clock.now(),
        )
        return {
            "canary_id": canary_id,
            "direction_id": direction_id,
            "expected_verdict": verdict.value,
        }
