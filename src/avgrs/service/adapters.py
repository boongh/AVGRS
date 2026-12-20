"""Decoupled storage, clock, scheduling, rate-limiting, and event sink contracts.

All stateful server components sit behind these `typing.Protocol` interfaces so v0.1
stays SQLite/local-FS simple while production swaps in Postgres, S3/R2, Redis, or
live SSE/WebSocket fan-out without touching core domain or service logic.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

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
    ProjectedNode,
    StageTTLs,
    TaintReport,
)
from avgrs.protocol.schemas import (
    DEFAULT_PAGE_LIMIT,
    MAX_ARTIFACT_BYTES,
    DirectionStatus,
    DisputeStatus,
    LineageDirection,
    MetricAggregation,
    WorkKind,
)

STAGE_ADVANCING_WORK_KINDS: frozenset[WorkKind] = frozenset(
    {
        WorkKind.SEMANTIC_AUDIT,
        WorkKind.EVIDENCE_RUN,
        WorkKind.ACCEPTANCE_REVIEW,
    }
)


@dataclass(frozen=True, slots=True)
class ArtifactSlotSpec:
    """Named artifact slot declaration inside a Direction's execution profile."""

    name: str
    media_type: str
    max_bytes: int
    required: bool = True
    description: str = ""


@dataclass(frozen=True, slots=True)
class ExecutionProfile:
    """Immutable execution contract for a Direction (opaque `runner_type` routing)."""

    runner_type: str
    input_slots: tuple[ArtifactSlotSpec, ...]
    evidence_schema: JsonObject
    output_slots: tuple[ArtifactSlotSpec, ...]


@dataclass(frozen=True, slots=True)
class OperationalConfig:
    """Operational knobs governing a Direction (prospective updates on mutable keys)."""

    stage_ttls: StageTTLs
    appeal_cooldown_sec: float = 0.0
    dispute_ttl: float = 86_400.0
    max_void_depth: int = 3
    max_voids_per_node: int = 10
    max_concurrent_leases: int = 1
    max_lease_ttl: float = 900.0
    required_evidence_count: int = 1
    max_structural_parents: int = 2
    allow_self_attestation: bool = False
    metadata: JsonObject = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OperationalConfigPatch:
    """Prospective partial update accepted by `PATCH /directions/{id}/config`.

    Matches `MUTABLE_DIRECTION_CONFIG_FIELDS` in `avgrs.protocol.schemas`. Any
    attempt to mutate `IMMUTABLE_DIRECTION_FIELDS` is rejected with `IMMUTABLE_FIELD`.
    """

    stage_ttls: StageTTLs | None = None
    appeal_cooldown_sec: float | None = None
    dispute_ttl: float | None = None
    max_voids_per_node: int | None = None
    max_concurrent_leases: int | None = None
    max_lease_ttl: float | None = None
    description: str | None = None
    metadata: JsonObject | None = None


@dataclass(frozen=True, slots=True)
class DirectionRecord:
    """Full stored Research Direction: immutable contract + operational config."""

    direction_id: str
    title: str
    description: str
    status: DirectionStatus
    created_by: str
    created_at: float
    updated_at: float
    hypothesis_schema: JsonObject
    verification_rubric: JsonObject | str
    execution_profile: ExecutionProfile
    acceptance_criteria: JsonObject
    indexed_metrics: tuple[IndexedMetricSpec, ...]
    config: OperationalConfig
    supersedes_direction_id: str | None = None
    indexed_metric_aggregations: Mapping[str, MetricAggregation] = field(
        default_factory=dict
    )


@dataclass(frozen=True, slots=True)
class BlobMetadata:
    """Authoritative metadata for a content-addressed blob in `BlobStore`."""

    sha256: str
    media_type: str
    size_bytes: int
    created_at: float


@dataclass(frozen=True, slots=True)
class DisputeSummary:
    """Lightweight derived dispute disclaimer attached to node and lease responses."""

    open_count: int
    contested_tx_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DisputeRecord:
    """Direction-scoped Dispute Pool entity resolved via `DISPUTE_REVIEW` leases."""

    dispute_id: str
    direction_id: str
    node_id: str
    target_tx_id: str
    opened_by: str
    opened_at: float
    expires_at: float
    status: DisputeStatus
    reason_code: str
    rationale: str
    evidence_artifacts: tuple[ArtifactRef, ...] = ()
    resolved_by: str | None = None
    resolved_at: float | None = None
    resolution_tx_ids: tuple[str, ...] = ()
    resolution_reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class LeaseRecord:
    """Active or historical pull-based lease pinned to a node's `pinned_tx_id`.

    Item 15 (Transitive Lease Invalidation):
    - Ancestor rollback permanently invalidates (`invalidated_at != None`) all active
      stage-advancing leases (`STAGE_ADVANCING_WORK_KINDS`: `SEMANTIC_AUDIT`,
      `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) across transitively `TAINTED` descendants
      while leaving `DISPUTE_REVIEW` leases on descendants intact.
    - Subsequent `RENEW` or `SUBMIT` on an invalidated lease returns
      `409 STAGE_INVALIDATED`, even if an ancestor `Redo` later heals the descendant;
      ancestor `Redo` restores fresh-claim eligibility without resurrecting
      invalidated leases.
    """

    lease_id: str
    work_kind: WorkKind
    direction_id: str
    item_id: str
    node_id: str
    pinned_tx_id: str
    actor_id: str
    worker_id: str
    claim_token: str
    claimed_at: float
    lease_until: float
    stage_deadline: float | None
    dispute_id: str | None = None
    invalidated_at: float | None = None


@dataclass(frozen=True, slots=True)
class LeaseReleaseResult:
    """Response payload for `POST /api/v1/leases/{lease_id}/release`."""

    lease_id: str
    released: bool
    available_at: float


@dataclass(frozen=True, slots=True)
class StageAttestation:
    """Immutable gate attestation stored in `stage_attestations` (`PENDING`/`COMMIT`).

    Supports multi-evidencer (`required_evidence_count = k > 1`) and future quorum
    audits without changing the 6-stage core state machine.

    Item 16 (`attempt_epoch` & Temporary Ancestor Quarantine):
    - `attempt_epoch` (>= 1) is a monotonic node-local stage-attempt counter.
    - Committed `PENDING` evidence attestations are preserved when a node becomes
      temporarily `TAINTED` solely due to an ancestor rollback (active stage-advancing
      leases are invalidated per Item 15, new claims/submissions are blocked during
      quarantine, and `stage_deadline` continues ticking).
    - If ancestor `Redo` restores the pinned dependency before `stage_deadline`,
      evidence collection resumes toward quorum using the preserved attestations for
      the active `attempt_epoch` (original contributors remain excluded from
      reclaiming the same attempt).
    - Rolling back the node's own stage attempt increments `attempt_epoch`,
      invalidating prior partial attestations for that stage.
    """

    attestation_id: str
    node_id: str
    direction_id: str
    pinned_tx_id: str
    gate: GateType
    actor_id: str
    lease_id: str
    submitted_at: float
    payload: JsonObject
    artifact_refs: tuple[ArtifactRef, ...] = ()
    receipt: JsonObject | None = None
    receipt_hash: str = ""
    attempt_epoch: int = 1


@dataclass(frozen=True, slots=True)
class IdempotencyKeyContext:
    """Transactional idempotency scope passed into `StateStore` atomic mutations."""

    actor_id: str
    endpoint: str
    key: str
    request_hash: str


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """Stored committed `2xx` response for crash-safe replay inside `StateStore`.

    Item 18 (Clarification 2): ONLY committed `2xx` responses (`200 <= status_code
    <= 299`) are stored (never `4xx`/`5xx`), atomically inside the mutating SQL tx.
    """

    actor_id: str
    endpoint: str
    key: str
    request_hash: str
    status_code: int
    response_body: JsonValue
    created_at: float


@dataclass(frozen=True, slots=True)
class CursorPage[T]:
    """Cursor-paginated slice avoiding offset drift under concurrent writes."""

    items: tuple[T, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class InformationalEdgeRecord:
    """Resolved informational edge with direction context and derived active flag."""

    source_node_id: str
    source_direction_id: str
    target_node_id: str
    target_direction_id: str
    relation: InformationalRelation
    source_tx_id: str
    active: bool
    target_tx_id: str | None = None
    edge_id: str | None = None


@dataclass(frozen=True, slots=True)
class ExternalRefNodeHit:
    """Compact node hit returned by `GET /api/v1/external-refs?uri=...`."""

    node_id: str
    direction_id: str
    effective_stage: NodeStage
    tainted: bool
    created_at: float


@dataclass(frozen=True, slots=True)
class ExternalRefLookupResult:
    """Response payload for `GET /api/v1/external-refs?uri=...`."""

    canonical_uri: str
    items: tuple[ExternalRefNodeHit, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class NodeView:
    """Projected node representation combining core projection with derived indices."""

    projected: ProjectedNode
    taint: TaintReport
    disputes: DisputeSummary
    active_lease_count: int
    max_concurrent_leases: int
    payload: JsonObject
    payload_hash: str
    created_by: str
    created_at: float
    input_artifacts: tuple[ArtifactRef, ...] = ()
    output_artifacts: tuple[ArtifactRef, ...] = ()
    metrics: Mapping[str, float] = field(default_factory=dict)
    informational_edges: tuple[InformationalEdgeRecord, ...] = ()
    external_refs: tuple[str, ...] = ()
    evidence_attestations: tuple[StageAttestation, ...] = ()
    attempt_epoch: int = 1


@dataclass(frozen=True, slots=True)
class LeaseCandidate:
    """Eligible work item passed to `LeaseScheduler` during `claim_lease_atomic`."""

    item_id: str
    node_id: str
    direction_id: str
    work_kind: WorkKind
    stage_deadline: float | None
    created_at: float
    active_lease_count: int
    open_dispute_count: int


@dataclass(frozen=True, slots=True)
class LeaseSubmissionContext:
    """Snapshot loaded before invoking a pure Gate during `POST /leases/{id}/submit`.

    `prior_stage_attestations` contains committed `PENDING` attestations matching
    the node's current `attempt_epoch` (preserved across temporary ancestor
    quarantine and invalidated on own-stage rollback per Item 16).
    """

    lease: LeaseRecord
    direction: DirectionRecord
    node_view: NodeView
    prior_stage_attestations: tuple[StageAttestation, ...]
    dispute: DisputeRecord | None = None
    next_seq: int = 2
    attempt_epoch: int = 1


@dataclass(frozen=True, slots=True)
class GateCommitResult:
    """Atomic commit outcome returned by `StateStore.commit_gate_events_atomic`."""

    tx_ids: tuple[str, ...]
    effective_stage: NodeStage
    dispute_status: DisputeStatus | None = None
    attestation_id: str | None = None


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Outcome of a rate-limiter check inside `AuthPolicy`."""

    allowed: bool
    remaining: int
    reset_after_sec: float


@dataclass(frozen=True, slots=True)
class DomainNotification:
    """Post-commit notification emitted to `EventSink` (never blocks SQL commit)."""

    event_type: str
    timestamp: float
    direction_id: str | None = None
    node_id: str | None = None
    tx_ids: tuple[str, ...] = ()
    payload: JsonObject = field(default_factory=dict)


@runtime_checkable
class Clock(Protocol):
    """Authoritative time source (`SystemClock` in prod, `TestClock` in test)."""

    def now(self) -> float:
        """Return current Unix epoch timestamp in seconds."""
        ...

    def advance(self, seconds: float) -> float:
        """Advance deterministic test clock by `seconds >= 0` and return new timestamp.

        `seconds == 0` is a valid no-op read returning the current logical timestamp.
        Production implementations must NOT expose this over HTTP and should raise
        `NotImplementedError` or `RuntimeError` if invoked directly.
        """
        ...


@runtime_checkable
class IdempotencyStore(Protocol):
    """Transactional idempotency store embedded inside `StateStore`'s SQL transaction.

    Item 18 (Idempotency Replay Precedence & `2xx`-Only Caching):
    - Scoped per `(actor_id, endpoint, key)`.
    - Caller authentication + actor-scoped `lookup(...)` MUST run **before**
      lifecycle, lease, stage, cooldown, or taint checks.
    - ONLY committed `2xx` responses are recorded inside the same `StateStore` SQL
      write transaction — `4xx` and `5xx` responses are NEVER cached.
    - Identical retries (matching `request_hash`) replay the exact original HTTP
      status and response body with zero re-applied side effects (never appending
      duplicate events, recreating attestations, or resurrecting invalidated leases),
      even after lease expiry, stage advancement, rollback, or taint.
    - Differing `request_hash` for an existing `(actor_id, endpoint, key)` raises
      `409 IDEMPOTENCY_CONFLICT`.
    """

    def lookup(
        self,
        *,
        actor_id: str,
        endpoint: str,
        key: str,
    ) -> IdempotencyRecord | None:
        """Fetch an existing committed `2xx` record for `(actor_id, endpoint, key)`."""
        ...

    def record(self, entry: IdempotencyRecord) -> None:
        """Persist a committed `2xx` record inside the active `StateStore` SQL tx."""
        ...


@runtime_checkable
class BlobStore(Protocol):
    """Content-addressed raw byte store (`LocalFsBlobStore` v0.1, `S3BlobStore` later).

    Blobs are always streamed as raw bytes (never JSON/base64 wrapped) with SHA-256
    computed server-side while streaming.
    """

    def put_stream(
        self,
        stream: Iterable[bytes],
        *,
        media_type: str,
        expected_sha256: str | None = None,
        max_bytes: int = MAX_ARTIFACT_BYTES,
    ) -> BlobMetadata:
        """Stream raw bytes, compute SHA-256, verify optional hash/size, deduplicate."""
        ...

    def head(self, sha256: str) -> BlobMetadata | None:
        """Return blob metadata if present, else `None`."""
        ...

    def get_stream(
        self,
        sha256: str,
        *,
        chunk_size: int = 65_536,
    ) -> tuple[BlobMetadata, Iterator[bytes]]:
        """Return `(metadata, byte_chunk_iterator)` or raise `NOT_FOUND`."""
        ...

    def delete(self, sha256: str) -> bool:
        """Delete a blob by digest (GC/admin only). Returns `True` if removed."""
        ...


@runtime_checkable
class RateLimiter(Protocol):
    """Pluggable rate limiter invoked behind `AuthPolicy` (in-memory v0.1 / Redis)."""

    def check_and_consume(
        self,
        *,
        key: str,
        cost: int = 1,
        now: float,
    ) -> RateLimitDecision:
        """Evaluate and consume tokens for `key` at timestamp `now`."""
        ...


@runtime_checkable
class LeaseScheduler(Protocol):
    """Pluggable candidate-ordering hook used inside `StateStore.claim_lease_atomic`.

    v0.1 defaults to earliest-deadline-first / FIFO; future hubs can swap in fair-share
    or urgency-weighted scheduling without touching lease atomicity.
    """

    def order_candidates(
        self,
        candidates: Sequence[LeaseCandidate],
        *,
        now: float,
    ) -> list[LeaseCandidate]:
        """Return eligible lease candidates ordered from highest to lowest priority."""
        ...


@runtime_checkable
class EventSink(Protocol):
    """Post-commit notification hook (`NoopEventSink` in tests; SSE/WS in live UI)."""

    def publish(self, notification: DomainNotification) -> None:
        """Emit a post-commit notification without participating in the SQL commit."""
        ...


@runtime_checkable
class StateStore(Protocol):
    """Coarse domain-atomic persistence contract (`SqliteStateStore` v0.1 / Postgres).

    All mutating methods execute inside a single ACID SQL transaction enforcing:
    - **Item 15 (Transitive Lease Invalidation):** Any ancestor rollback permanently
      invalidates all active stage-advancing leases (`STAGE_ADVANCING_WORK_KINDS`:
      `SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`) on transitively `TAINTED`
      descendants while keeping `DISPUTE_REVIEW` leases on descendants intact.
      Ancestor `Redo` restores fresh-claim eligibility without resurrecting
      invalidated leases (`409 STAGE_INVALIDATED`).
    - **Item 16 (`attempt_epoch` Partial Attestation Preservation):** Committed
      `PENDING` evidence attestations are preserved during temporary ancestor
      quarantine (active work leases invalidated, new claims/submissions blocked
      during quarantine, `stage_deadline` keeps ticking, resumed upon ancestor `Redo`
      before expiry), whereas own-stage rollback increments `attempt_epoch`,
      invalidating prior partial attestations.
    - **Item 18 (Idempotency Replay Precedence):** Actor-scoped `IdempotencyStore`
      lookup runs BEFORE lifecycle, lease, stage, cooldown, or taint checks, caches
      ONLY committed `2xx` responses inside the same SQL tx (never `4xx`/`5xx`),
      replays exact original status & body without reapplying side effects, and
      raises `409 IDEMPOTENCY_CONFLICT` on mismatched `request_hash`.
    - **Item 19 (Historical Replay vs. Lowered `max_voids_per_node`):** Historical
      replay passes `max(current_policy.max_voids_per_node, historical_void_count)`
      to `avgrs.core.projection.project` (preserving locked M1-T/M1-I core untouched),
      while new `TX_VOIDED` and dispute opening enforce strict
      `current_policy.max_voids_per_node`. Lowering the cap below `total_voids`
      transitions ALL `OPEN` disputes (including potential `UPHOLD_KILL`) on affected
      nodes to `SUPERSEDED` and invalidates their `DISPUTE_REVIEW` leases; raising
      the cap later never reopens `SUPERSEDED` disputes; forward progress remains
      permitted.
    """

    @property
    def idempotency(self) -> IdempotencyStore:
        """Expose the transactional `IdempotencyStore` bound to this `StateStore`."""
        ...

    # -- Directions ----------------------------------------------------------------

    def create_direction_atomic(
        self,
        direction: DirectionRecord,
        *,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> DirectionRecord:
        """Persist a new Research Direction atomically."""
        ...

    def get_direction(self, direction_id: str) -> DirectionRecord | None:
        """Fetch a Direction by ID, or `None` if absent."""
        ...

    def list_directions(
        self,
        *,
        status: DirectionStatus | None = None,
        runner_type: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[DirectionRecord]:
        """List Directions with optional status/runner filters and cursor pagination."""
        ...

    def transition_direction_status_atomic(
        self,
        *,
        direction_id: str,
        target_status: DirectionStatus,
        actor_id: str,
        now: float,
        reason: str | None = None,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> DirectionRecord:
        """Transition a Direction (`approve`, `deny`, or `archive`) atomically."""
        ...

    def patch_direction_config_atomic(
        self,
        *,
        direction_id: str,
        patch: OperationalConfigPatch,
        actor_id: str,
        now: float,
    ) -> DirectionRecord:
        """Apply prospective updates to admin-tunable operational knobs only.

        Item 19: When `patch.max_voids_per_node` lowers the cap below any node's
        existing `total_voids`, atomically transition ALL `OPEN` disputes on affected
        nodes (blocking both `UPHOLD_ROLLBACK` and `UPHOLD_KILL` uniformly) to
        `DisputeStatus.SUPERSEDED` and permanently invalidate their active
        `DISPUTE_REVIEW` leases (`409 STAGE_INVALIDATED`). Raising the cap later
        never reopens `SUPERSEDED` disputes, historical replay uses
        `max(current_policy.max_voids_per_node, historical_void_count)`, and ordinary
        forward progress remains permitted.
        """
        ...

    # -- Artifact metadata index ---------------------------------------------------

    def register_blob_metadata(self, metadata: BlobMetadata) -> BlobMetadata:
        """Record or deduplicate blob metadata in SQL for transactional ref checks."""
        ...

    def get_blob_metadata(self, sha256: str) -> BlobMetadata | None:
        """Return indexed blob metadata, or `None` if absent."""
        ...

    # -- Nodes, Events & Graph Queries ---------------------------------------------

    def create_node_atomic(
        self,
        *,
        node_id: str,
        tx_id: str,
        direction_id: str,
        actor_id: str,
        now: float,
        lineage_kind: LineageKind,
        parents: tuple[PinnedParent, ...],
        payload: JsonObject,
        payload_hash: str,
        input_artifacts: tuple[ArtifactRef, ...],
        informational_edges: tuple[InformationalEdge, ...],
        external_refs: tuple[str, ...],
        idempotency: IdempotencyKeyContext | None = None,
    ) -> NodeView:
        """Validate lineage/parents/refs and append `NODE_CREATED` atomically."""
        ...

    def get_node(self, node_id: str, *, now: float) -> NodeView | None:
        """Return full projected node state at `now`, or `None`.

        Item 19: Historical replay invokes `avgrs.core.projection.project` with
        `max_voids_per_node = max(current_policy.max_voids_per_node,
        historical_void_count)` so reads remain valid after lowering the void cap.
        """
        ...

    def get_node_events(self, node_id: str) -> tuple[NodeEvent, ...]:
        """Return the raw append-only `NodeEvent` log (`seq = 1..N`) for `node_id`."""
        ...

    def list_nodes(
        self,
        direction_id: str,
        *,
        now: float,
        stage: NodeStage | None = None,
        exclude_tainted: bool = False,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[NodeView]:
        """List Direction nodes with derived `EXPIRED`, `TAINTED`, and lease counts."""
        ...

    def query_frontier(
        self,
        direction_id: str,
        *,
        now: float,
        sort_by: str | None = None,
        order: MetricOrder | None = None,
        exclude_tainted: bool = True,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[NodeView]:
        """Query eligible `ACCEPTED` parents sorted by `indexed_metrics`."""
        ...

    def get_direction_graph(
        self,
        direction_id: str,
        *,
        now: float,
        include_informational: bool = True,
    ) -> JsonObject:
        """Export compact Direction topology (nodes, edges, stages, indexed_metrics)."""
        ...

    def get_node_lineage(
        self,
        node_id: str,
        *,
        now: float,
        direction: LineageDirection = LineageDirection.BOTH,
        depth: int = 3,
        include_informational: bool = False,
    ) -> JsonObject:
        """Return directed ancestor/descendant neighborhood around `node_id`."""
        ...

    def extract_subgraph(
        self,
        *,
        now: float,
        seed_node_ids: Sequence[str],
        depth: int = 2,
        include_informational: bool = True,
        include_cross_direction: bool = False,
    ) -> JsonObject:
        """Extract a multi-seed neighborhood subgraph for client-side synthesis."""
        ...

    def list_edges(
        self,
        *,
        now: float,
        relation: InformationalRelation | None = None,
        direction_id: str | None = None,
        source_node_id: str | None = None,
        target_node_id: str | None = None,
        include_inactive: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[InformationalEdgeRecord]:
        """Query informational edges filtered by relation, direction, or endpoints."""
        ...

    def find_nodes_by_external_ref(
        self,
        canonical_uri: str,
        *,
        now: float,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ExternalRefLookupResult:
        """Cross-Direction lookup of all nodes citing a canonicalized `ExternalRef`."""
        ...

    # -- Unified Pull-Based Leases & Gate Commits ----------------------------------

    def claim_lease_atomic(
        self,
        *,
        actor_id: str,
        worker_id: str,
        work_kind: WorkKind,
        direction_ids: Sequence[str] | None,
        runner_types: Sequence[str] | None,
        exclude_disputed: bool,
        requested_ttl_sec: float | None,
        now: float,
        scheduler: LeaseScheduler,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> tuple[LeaseRecord, NodeView, DisputeRecord | None] | None:
        """Atomically claim one eligible work item pinned to `head_tx_id`.

        Enforces:
        - Item 15/16: Stage-advancing claims (`STAGE_ADVANCING_WORK_KINDS`) are
          blocked while a node is `TAINTED` (temporary ancestor quarantine); after
          ancestor `Redo` before `stage_deadline`, fresh claims succeed while actors
          who already committed a preserved `PENDING` attestation for the current
          `attempt_epoch` remain excluded from reclaiming the same attempt.
        - Item 18: Actor-scoped `2xx`-only idempotency lookup precedes eligibility
          checks.
        """
        ...

    def renew_lease_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        extend_sec: float | None,
        now: float,
    ) -> LeaseRecord:
        """Extend an active lease; raise `409 STAGE_INVALIDATED` if invalidated.

        Item 15 & 19: Returns `409 STAGE_INVALIDATED` if the lease was permanently
        invalidated by a local rollback, transitive ancestor rollback (for
        `STAGE_ADVANCING_WORK_KINDS`, even if ancestor `Redo` later healed the
        descendant), or `DISPUTE_REVIEW` supersession from a lowered void cap.
        `DISPUTE_REVIEW` leases on descendants stay intact across ancestor rollback.
        """
        ...

    def release_lease_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        reason: str,
        retry_after_sec: float | None,
        now: float,
    ) -> LeaseReleaseResult:
        """Surrender a lease on runner infra failure with optional backoff."""
        ...

    def load_lease_submission_context(
        self,
        *,
        lease_id: str,
        claim_token: str,
        now: float,
    ) -> LeaseSubmissionContext:
        """Load lease, Direction, projected node, and prior stage attestations."""
        ...

    def record_pending_attestation_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        pinned_tx_id: str,
        attestation: StageAttestation,
        now: float,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> GateCommitResult:
        """Record a `PENDING` gate attestation (`attempt_epoch`) and complete lease.

        Item 16: Rejects submissions while the node is `TAINTED` (`409
        STAGE_INVALIDATED`); committed `PENDING` attestations are preserved across
        temporary ancestor quarantine and invalidated on own-stage rollback.
        Item 18: Actor-scoped `2xx`-only idempotency check precedes lease/taint checks.
        """
        ...

    def commit_gate_events_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        pinned_tx_id: str,
        attestation: StageAttestation | None,
        events: tuple[NodeEvent, ...],
        accepted_informational_edges: tuple[InformationalEdge, ...],
        extracted_metrics: Mapping[str, float],
        dispute_id: str | None,
        dispute_resolution: DisputeStatus | None,
        resolution_reason_code: str | None,
        now: float,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> GateCommitResult:
        """Atomically append gate `NodeEvent`(s), update indices/disputes, end lease.

        Enforces Items 15, 16, 18, and 19 atomically inside the write transaction:
        - Item 18: Actor-scoped `2xx`-only idempotency lookup precedes lease/stage/
          cooldown/taint checks; caches ONLY committed `2xx` responses inside this tx.
        - Item 15: When committing an Undo `TX_VOIDED`, permanently invalidates all
          active stage-advancing leases (`STAGE_ADVANCING_WORK_KINDS`) on the node
          and all transitively `TAINTED` descendants while leaving `DISPUTE_REVIEW`
          leases on descendants intact. Ancestor `Redo` never resurrects them.
        - Item 16: Rolling back a node's own stage attempt increments its
          `attempt_epoch` (invalidating old partial attestations) without altering
          descendants' `attempt_epoch` (preserving their committed `PENDING`
          attestations across temporary ancestor quarantine).
        - Item 19: Historical replay uses
          `max(current_policy.max_voids_per_node, historical_void_count)` so ordinary
          forward progress remains permitted, while any new `TX_VOIDED` enforces
          strict `total_voids < current_policy.max_voids_per_node`.
        """
        ...

    # -- Dispute Pool --------------------------------------------------------------

    def open_dispute_atomic(
        self,
        *,
        dispute_id: str,
        node_id: str,
        target_tx_id: str,
        actor_id: str,
        reason_code: str,
        rationale: str,
        evidence_artifacts: tuple[ArtifactRef, ...],
        now: float,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> DisputeRecord:
        """Create an `OPEN` dispute targeting a non-`NODE_CREATED` tx on live node.

        Item 18: Actor-scoped `2xx`-only idempotency lookup runs before validation.
        Item 19: Enforces strict `total_voids < current_policy.max_voids_per_node`
        (`409 VOID_LIMIT_REACHED` when reached or exceeded).
        """
        ...

    def get_dispute(
        self,
        dispute_id: str,
        *,
        now: float,
    ) -> DisputeRecord | None:
        """Return a Dispute Pool record with derived `EXPIRED` evaluated at `now`."""
        ...

    def list_disputes(
        self,
        *,
        now: float,
        direction_id: str | None = None,
        status: DisputeStatus | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[DisputeRecord]:
        """List Dispute Pool entries with derived expiry evaluated at `now`."""
        ...


# -- Documented M2-I Reference Adapter Stubs ---------------------------------------


class SystemClock:
    """Production wall-clock implementation of `Clock` (stubbed for M2-I)."""

    def now(self) -> float:
        """Return current wall-clock Unix epoch timestamp."""
        raise NotImplementedError("M2-I: implement SystemClock.now")

    def advance(self, seconds: float) -> float:
        """Disallowed on production `SystemClock`."""
        raise NotImplementedError("SystemClock does not support deterministic advance")


class TestClock:
    """Persistent deterministic manual clock for `--test-clock` runs (M2-I stub).

    Item 20 (Persistence Across Restarts):
    - Persists its logical timestamp alongside the test DB (`persistence_path` or
      in-DB metadata table tied to `ServerConfig.db_path`).
    - Restarting the server against the same persistent state neither rewinds nor
      advances simulated time; all stage deadlines, appeal cooldowns, dispute
      deadlines, and lease expirations retain their absolute logical timestamps.
    - Simulated time advances exclusively via `advance(seconds)` where `seconds >= 0`
      (`0` is a valid no-op read).
    """

    def __init__(
        self,
        initial_timestamp: float = 1_700_000_000.0,
        *,
        persistence_path: str | None = None,
    ) -> None:
        self._now = initial_timestamp
        self._persistence_path = persistence_path

    @property
    def persistence_path(self) -> str | None:
        """Return the configured persistence location alongside the test DB."""
        return self._persistence_path

    def now(self) -> float:
        """Return the persisted deterministic test timestamp."""
        raise NotImplementedError("M2-I: implement TestClock.now")

    def advance(self, seconds: float) -> float:
        """Advance and persist the test timestamp by `seconds >= 0` (`0` = no-op)."""
        raise NotImplementedError("M2-I: implement TestClock.advance")


class NoopEventSink:
    """No-op `EventSink` stub for tests and offline M2-I setups."""

    def publish(self, notification: DomainNotification) -> None:
        """Discard post-commit notifications in tests."""
        raise NotImplementedError("M2-I: implement NoopEventSink.publish")


class EarliestDeadlineLeaseScheduler:
    """v0.1 earliest-deadline-first / FIFO `LeaseScheduler` stub for M2-I."""

    def order_candidates(
        self,
        candidates: Sequence[LeaseCandidate],
        *,
        now: float,
    ) -> list[LeaseCandidate]:
        """Order by earliest `stage_deadline` ascending, then `created_at`."""
        raise NotImplementedError(
            "M2-I: implement EarliestDeadlineLeaseScheduler.order_candidates"
        )


class InMemoryRateLimiter:
    """v0.1 in-memory token-bucket `RateLimiter` stub for M2-I."""

    def __init__(
        self,
        *,
        capacity: int = 120,
        refill_per_sec: float = 2.0,
    ) -> None:
        self._capacity = capacity
        self._refill_per_sec = refill_per_sec

    def check_and_consume(
        self,
        *,
        key: str,
        cost: int = 1,
        now: float,
    ) -> RateLimitDecision:
        """Evaluate and consume tokens from the in-memory bucket."""
        raise NotImplementedError(
            "M2-I: implement InMemoryRateLimiter.check_and_consume"
        )


class LocalFsBlobStore:
    """v0.1 local filesystem `BlobStore` (`<blob_root>/<sha256[:2]>/<sha256>`)."""

    def __init__(self, blob_root: str) -> None:
        self._blob_root = blob_root

    def put_stream(
        self,
        stream: Iterable[bytes],
        *,
        media_type: str,
        expected_sha256: str | None = None,
        max_bytes: int = MAX_ARTIFACT_BYTES,
    ) -> BlobMetadata:
        """Stream bytes to temp file, verify SHA-256 & size cap, atomic rename."""
        raise NotImplementedError("M2-I: implement LocalFsBlobStore.put_stream")

    def head(self, sha256: str) -> BlobMetadata | None:
        """Check local blob existence and return metadata."""
        raise NotImplementedError("M2-I: implement LocalFsBlobStore.head")

    def get_stream(
        self,
        sha256: str,
        *,
        chunk_size: int = 65_536,
    ) -> tuple[BlobMetadata, Iterator[bytes]]:
        """Open a raw streaming reader for `sha256`."""
        raise NotImplementedError("M2-I: implement LocalFsBlobStore.get_stream")

    def delete(self, sha256: str) -> bool:
        """Remove a blob file from `<blob_root>`."""
        raise NotImplementedError("M2-I: implement LocalFsBlobStore.delete")


class SqliteStateStore:
    """v0.1 SQLite WAL `StateStore` with transactional `IdempotencyStore`."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path

    @property
    def idempotency(self) -> IdempotencyStore:
        """Return the SQLite transactional `IdempotencyStore`."""
        raise NotImplementedError("M2-I: implement SqliteStateStore.idempotency")

    def create_direction_atomic(
        self,
        direction: DirectionRecord,
        *,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> DirectionRecord:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.create_direction_atomic"
        )

    def get_direction(self, direction_id: str) -> DirectionRecord | None:
        raise NotImplementedError("M2-I: implement SqliteStateStore.get_direction")

    def list_directions(
        self,
        *,
        status: DirectionStatus | None = None,
        runner_type: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[DirectionRecord]:
        raise NotImplementedError("M2-I: implement SqliteStateStore.list_directions")

    def transition_direction_status_atomic(
        self,
        *,
        direction_id: str,
        target_status: DirectionStatus,
        actor_id: str,
        now: float,
        reason: str | None = None,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> DirectionRecord:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.transition_direction_status_atomic"
        )

    def patch_direction_config_atomic(
        self,
        *,
        direction_id: str,
        patch: OperationalConfigPatch,
        actor_id: str,
        now: float,
    ) -> DirectionRecord:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.patch_direction_config_atomic"
        )

    def register_blob_metadata(self, metadata: BlobMetadata) -> BlobMetadata:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.register_blob_metadata"
        )

    def get_blob_metadata(self, sha256: str) -> BlobMetadata | None:
        raise NotImplementedError("M2-I: implement SqliteStateStore.get_blob_metadata")

    def create_node_atomic(
        self,
        *,
        node_id: str,
        tx_id: str,
        direction_id: str,
        actor_id: str,
        now: float,
        lineage_kind: LineageKind,
        parents: tuple[PinnedParent, ...],
        payload: JsonObject,
        payload_hash: str,
        input_artifacts: tuple[ArtifactRef, ...],
        informational_edges: tuple[InformationalEdge, ...],
        external_refs: tuple[str, ...],
        idempotency: IdempotencyKeyContext | None = None,
    ) -> NodeView:
        raise NotImplementedError("M2-I: implement SqliteStateStore.create_node_atomic")

    def get_node(self, node_id: str, *, now: float) -> NodeView | None:
        raise NotImplementedError("M2-I: implement SqliteStateStore.get_node")

    def get_node_events(self, node_id: str) -> tuple[NodeEvent, ...]:
        raise NotImplementedError("M2-I: implement SqliteStateStore.get_node_events")

    def list_nodes(
        self,
        direction_id: str,
        *,
        now: float,
        stage: NodeStage | None = None,
        exclude_tainted: bool = False,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[NodeView]:
        raise NotImplementedError("M2-I: implement SqliteStateStore.list_nodes")

    def query_frontier(
        self,
        direction_id: str,
        *,
        now: float,
        sort_by: str | None = None,
        order: MetricOrder | None = None,
        exclude_tainted: bool = True,
        exclude_disputed: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[NodeView]:
        raise NotImplementedError("M2-I: implement SqliteStateStore.query_frontier")

    def get_direction_graph(
        self,
        direction_id: str,
        *,
        now: float,
        include_informational: bool = True,
    ) -> JsonObject:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.get_direction_graph"
        )

    def get_node_lineage(
        self,
        node_id: str,
        *,
        now: float,
        direction: LineageDirection = LineageDirection.BOTH,
        depth: int = 3,
        include_informational: bool = False,
    ) -> JsonObject:
        raise NotImplementedError("M2-I: implement SqliteStateStore.get_node_lineage")

    def extract_subgraph(
        self,
        *,
        now: float,
        seed_node_ids: Sequence[str],
        depth: int = 2,
        include_informational: bool = True,
        include_cross_direction: bool = False,
    ) -> JsonObject:
        raise NotImplementedError("M2-I: implement SqliteStateStore.extract_subgraph")

    def list_edges(
        self,
        *,
        now: float,
        relation: InformationalRelation | None = None,
        direction_id: str | None = None,
        source_node_id: str | None = None,
        target_node_id: str | None = None,
        include_inactive: bool = False,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[InformationalEdgeRecord]:
        raise NotImplementedError("M2-I: implement SqliteStateStore.list_edges")

    def find_nodes_by_external_ref(
        self,
        canonical_uri: str,
        *,
        now: float,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ExternalRefLookupResult:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.find_nodes_by_external_ref"
        )

    def claim_lease_atomic(
        self,
        *,
        actor_id: str,
        worker_id: str,
        work_kind: WorkKind,
        direction_ids: Sequence[str] | None,
        runner_types: Sequence[str] | None,
        exclude_disputed: bool,
        requested_ttl_sec: float | None,
        now: float,
        scheduler: LeaseScheduler,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> tuple[LeaseRecord, NodeView, DisputeRecord | None] | None:
        raise NotImplementedError("M2-I: implement SqliteStateStore.claim_lease_atomic")

    def renew_lease_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        extend_sec: float | None,
        now: float,
    ) -> LeaseRecord:
        raise NotImplementedError("M2-I: implement SqliteStateStore.renew_lease_atomic")

    def release_lease_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        reason: str,
        retry_after_sec: float | None,
        now: float,
    ) -> LeaseReleaseResult:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.release_lease_atomic"
        )

    def load_lease_submission_context(
        self,
        *,
        lease_id: str,
        claim_token: str,
        now: float,
    ) -> LeaseSubmissionContext:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.load_lease_submission_context"
        )

    def record_pending_attestation_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        pinned_tx_id: str,
        attestation: StageAttestation,
        now: float,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> GateCommitResult:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.record_pending_attestation_atomic"
        )

    def commit_gate_events_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        pinned_tx_id: str,
        attestation: StageAttestation | None,
        events: tuple[NodeEvent, ...],
        accepted_informational_edges: tuple[InformationalEdge, ...],
        extracted_metrics: Mapping[str, float],
        dispute_id: str | None,
        dispute_resolution: DisputeStatus | None,
        resolution_reason_code: str | None,
        now: float,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> GateCommitResult:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.commit_gate_events_atomic"
        )

    def open_dispute_atomic(
        self,
        *,
        dispute_id: str,
        node_id: str,
        target_tx_id: str,
        actor_id: str,
        reason_code: str,
        rationale: str,
        evidence_artifacts: tuple[ArtifactRef, ...],
        now: float,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> DisputeRecord:
        raise NotImplementedError(
            "M2-I: implement SqliteStateStore.open_dispute_atomic"
        )

    def get_dispute(
        self,
        dispute_id: str,
        *,
        now: float,
    ) -> DisputeRecord | None:
        raise NotImplementedError("M2-I: implement SqliteStateStore.get_dispute")

    def list_disputes(
        self,
        *,
        now: float,
        direction_id: str | None = None,
        status: DisputeStatus | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[DisputeRecord]:
        raise NotImplementedError("M2-I: implement SqliteStateStore.list_disputes")
