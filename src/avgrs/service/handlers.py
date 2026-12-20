"""Transport-agnostic `AvgrsService` covering every Stage 5.2 REST/MCP operation.

Both the FastAPI REST API (`src/avgrs/server/app.py`) and the MCP server endpoint
mount directly over `AvgrsService`. All methods below are documented M2-I contracts
raising `NotImplementedError` during the M2-T specification freeze.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from avgrs.core.errors import CoreError
from avgrs.core.types import (
    ArtifactRef,
    InformationalEdge,
    InformationalRelation,
    JsonObject,
    JsonValue,
    LineageKind,
    MetricOrder,
    NodeEvent,
    NodeStage,
    PinnedParent,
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
    DirectionStatus,
    DisputeStatus,
    GateSubmitOutcome,
    LineageDirection,
    WorkKind,
)
from avgrs.service.adapters import (
    BlobMetadata,
    BlobStore,
    Clock,
    CursorPage,
    DirectionRecord,
    DisputeRecord,
    EventSink,
    ExternalRefLookupResult,
    InformationalEdgeRecord,
    LeaseRecord,
    LeaseReleaseResult,
    LeaseScheduler,
    NodeView,
    OperationalConfigPatch,
    StateStore,
)
from avgrs.service.auth import Actor, AuthPolicy
from avgrs.service.gates import GateRegistry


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


@dataclass(frozen=True, slots=True)
class SubmitLeaseResult:
    """Payload returned by `POST /api/v1/leases/{lease_id}/submit`."""

    gate_outcome: GateSubmitOutcome
    tx_ids: tuple[str, ...]
    effective_stage: NodeStage
    dispute_status: DisputeStatus | None = None
    attestation_id: str | None = None


@dataclass(frozen=True, slots=True)
class HealthStatus:
    """Payload returned by `GET /api/v1/health`."""

    status: str = "ok"
    protocol_version: str = PROTOCOL_VERSION
    schema_version: str = SCHEMA_VERSION
    test_clock_enabled: bool = False


@dataclass(frozen=True, slots=True)
class TestClockAdvanceResult:
    """Payload returned by dev-only `POST /api/v1/_test/clock/advance`."""

    now: float
    advanced_by: float


class AvgrsService:
    """Transport-agnostic service facade coordinating Auth, Stores, Gates, and Clock."""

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
        auto_approve_directions: bool = False,
        max_artifact_bytes: int = MAX_ARTIFACT_BYTES,
        enable_test_clock: bool = False,
        protocol_version: str = PROTOCOL_VERSION,
        schema_version: str = SCHEMA_VERSION,
    ) -> None:
        self._state_store = state_store
        self._blob_store = blob_store
        self._auth_policy = auth_policy
        self._gates = gates
        self._clock = clock
        self._lease_scheduler = lease_scheduler
        self._event_sink = event_sink
        self._auto_approve_directions = auto_approve_directions
        self._max_artifact_bytes = max_artifact_bytes
        self._enable_test_clock = enable_test_clock
        self._protocol_version = protocol_version
        self._schema_version = schema_version

    @property
    def auth_policy(self) -> AuthPolicy:
        """Expose configured ingress `AuthPolicy` for transport authentication."""
        return self._auth_policy

    @property
    def test_clock_enabled(self) -> bool:
        """Return whether deterministic `--test-clock` advancement is enabled."""
        return self._enable_test_clock

    # -- Directions (Stage 5.2) ----------------------------------------------------

    def create_direction(
        self,
        actor: Actor,
        payload: JsonObject,
        *,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions` — Register a new Research Direction."""
        raise NotImplementedError("M2-I: implement AvgrsService.create_direction")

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
        raise NotImplementedError("M2-I: implement AvgrsService.list_directions")

    def get_direction(
        self,
        actor: Actor,
        direction_id: str,
    ) -> DirectionRecord:
        """`GET /api/v1/directions/{direction_id}` — Fetch full Direction contract."""
        raise NotImplementedError("M2-I: implement AvgrsService.get_direction")

    def approve_direction(
        self,
        actor: Actor,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions/{direction_id}/approve` — Transition to `ACTIVE`."""
        raise NotImplementedError("M2-I: implement AvgrsService.approve_direction")

    def deny_direction(
        self,
        actor: Actor,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions/{direction_id}/deny` — Transition to `DENIED`."""
        raise NotImplementedError("M2-I: implement AvgrsService.deny_direction")

    def archive_direction(
        self,
        actor: Actor,
        direction_id: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> DirectionRecord:
        """`POST /api/v1/directions/{direction_id}/archive` — Archive Direction."""
        raise NotImplementedError("M2-I: implement AvgrsService.archive_direction")

    def patch_direction_config(
        self,
        actor: Actor,
        direction_id: str,
        patch: OperationalConfigPatch,
    ) -> DirectionRecord:
        """`PATCH /api/v1/directions/{direction_id}/config` — Prospective knobs only.

        Rejects any attempt to mutate `IMMUTABLE_DIRECTION_FIELDS` with
        `400 IMMUTABLE_FIELD`.
        """
        raise NotImplementedError("M2-I: implement AvgrsService.patch_direction_config")

    # -- Content-Addressed Artifact Store (Stage 5.2) ------------------------------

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
        raise NotImplementedError("M2-I: implement AvgrsService.upload_artifact")

    def head_artifact(
        self,
        actor: Actor,
        sha256: str,
    ) -> BlobMetadata:
        """`HEAD /api/v1/artifacts/{sha256}` — Existence & metadata lookup."""
        raise NotImplementedError("M2-I: implement AvgrsService.head_artifact")

    def download_artifact(
        self,
        actor: Actor,
        sha256: str,
        *,
        chunk_size: int = 65_536,
    ) -> tuple[BlobMetadata, Iterator[bytes]]:
        """`GET /api/v1/artifacts/{sha256}` — Stream raw immutable bytes."""
        raise NotImplementedError("M2-I: implement AvgrsService.download_artifact")

    # -- Nodes, Events & Graph Traversal Queries (Stage 5.2) -----------------------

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
        raise NotImplementedError("M2-I: implement AvgrsService.create_node")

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
        raise NotImplementedError("M2-I: implement AvgrsService.list_nodes")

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
        raise NotImplementedError("M2-I: implement AvgrsService.get_frontier")

    def get_direction_graph(
        self,
        actor: Actor,
        direction_id: str,
        *,
        include_informational: bool = True,
    ) -> JsonObject:
        """`GET /api/v1/directions/{direction_id}/graph` — Compact topology export."""
        raise NotImplementedError("M2-I: implement AvgrsService.get_direction_graph")

    def get_node(
        self,
        actor: Actor,
        node_id: str,
    ) -> NodeView:
        """`GET /api/v1/nodes/{node_id}` — Full projected node state."""
        raise NotImplementedError("M2-I: implement AvgrsService.get_node")

    def get_node_events(
        self,
        actor: Actor,
        node_id: str,
    ) -> tuple[NodeEvent, ...]:
        """`GET /api/v1/nodes/{node_id}/events` — Raw append-only event log."""
        raise NotImplementedError("M2-I: implement AvgrsService.get_node_events")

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
        raise NotImplementedError("M2-I: implement AvgrsService.get_node_lineage")

    def extract_subgraph(
        self,
        actor: Actor,
        *,
        seed_node_ids: Sequence[str],
        depth: int = 2,
        include_informational: bool = True,
        include_cross_direction: bool = False,
    ) -> JsonObject:
        """`POST /api/v1/graph/subgraph` — Multi-seed subgraph extraction."""
        raise NotImplementedError("M2-I: implement AvgrsService.extract_subgraph")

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
        raise NotImplementedError("M2-I: implement AvgrsService.list_edges")

    def find_external_refs(
        self,
        actor: Actor,
        *,
        uri: str,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ExternalRefLookupResult:
        """`GET /api/v1/external-refs?uri=...` — Cross-Direction citation lookup."""
        raise NotImplementedError("M2-I: implement AvgrsService.find_external_refs")

    # -- Unified Pull-Based Leases (Stage 5.2) -------------------------------------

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
        idempotency_key: str | None = None,
    ) -> ClaimLeaseResult | None:
        """`POST /api/v1/leases/claim` — Claim lease, or `None` (`204 No Content`)."""
        raise NotImplementedError("M2-I: implement AvgrsService.claim_lease")

    def renew_lease(
        self,
        actor: Actor,
        lease_id: str,
        *,
        claim_token: str,
        extend_sec: float | None = None,
    ) -> LeaseRecord:
        """`POST /api/v1/leases/{lease_id}/renew` — Heartbeat & invalidation check."""
        raise NotImplementedError("M2-I: implement AvgrsService.renew_lease")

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
        """`POST /api/v1/leases/{lease_id}/submit` — Route payload into target Gate."""
        raise NotImplementedError("M2-I: implement AvgrsService.submit_lease")

    def release_lease(
        self,
        actor: Actor,
        lease_id: str,
        *,
        claim_token: str,
        reason: str,
        retry_after_sec: float | None = None,
    ) -> LeaseReleaseResult:
        """`POST /api/v1/leases/{lease_id}/release` — Infra-error surrender."""
        raise NotImplementedError("M2-I: implement AvgrsService.release_lease")

    # -- Dispute Pool & System (Stage 5.2) -----------------------------------------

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
        """`POST /api/v1/nodes/{node_id}/disputes` — Open Dispute Pool entry."""
        raise NotImplementedError("M2-I: implement AvgrsService.open_dispute")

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
        raise NotImplementedError("M2-I: implement AvgrsService.list_disputes")

    def get_dispute(
        self,
        actor: Actor,
        dispute_id: str,
    ) -> DisputeRecord:
        """`GET /api/v1/disputes/{dispute_id}` — Dispute detail & resolution."""
        raise NotImplementedError("M2-I: implement AvgrsService.get_dispute")

    def health(self) -> HealthStatus:
        """`GET /api/v1/health` — Readiness and protocol/schema version metadata."""
        raise NotImplementedError("M2-I: implement AvgrsService.health")

    def advance_test_clock(self, seconds: float) -> TestClockAdvanceResult:
        """`POST /api/v1/_test/clock/advance` — Dev/test-only deterministic advance.

        Must only be exposed when `enable_test_clock=True` (`--test-clock`).
        """
        raise NotImplementedError("M2-I: implement AvgrsService.advance_test_clock")
