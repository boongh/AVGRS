"""Decoupled storage, clock, scheduling, rate-limiting, and event sink contracts.

All stateful server components sit behind these `typing.Protocol` interfaces so v0.1
stays SQLite/local-FS simple while production swaps in Postgres, S3/R2, Redis, or
live SSE/WebSocket fan-out without touching core domain or service logic.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from enum import StrEnum
from functools import cache, wraps
from heapq import nsmallest
from pathlib import Path
from typing import Never, Protocol, runtime_checkable

from avgrs.core import (
    DirectionPolicy,
    NodeCreatedEvent,
    StageAdvancedEvent,
    TxVoidedEvent,
    compute_taint,
    project,
    validate_informational_edge,
    validate_policy,
    validate_structural_parents,
)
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
from avgrs.protocol.errors import ApiErrorCode as Code
from avgrs.protocol.schemas import (
    DEFAULT_PAGE_LIMIT,
    MAX_ARTIFACT_BYTES,
    MAX_PAGE_LIMIT,
    DirectionStatus,
    DisputeStatus,
    LineageDirection,
    MetricAggregation,
    WorkKind,
)

from .graph import GraphQueries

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

    def policy(self) -> DirectionPolicy:
        cfg = self.config
        return DirectionPolicy(
            self.direction_id,
            cfg.stage_ttls,
            cfg.appeal_cooldown_sec,
            cfg.max_void_depth,
            cfg.max_voids_per_node,
            cfg.max_structural_parents,
        )

    def validate_config(self) -> None:
        """Check the actual stored types before any prospective change takes effect."""
        # JSON Schema accepts integral floats. Replay requires strict integers.
        validate_policy(self.policy())
        cfg = self.config
        for name in ("max_concurrent_leases", "required_evidence_count"):
            value = getattr(cfg, name)
            if type(value) is not int or value < 1:
                _fail(Code.INVALID_POLICY, f"{name} must be a positive integer")
        for duration in (
            cfg.stage_ttls.proposal_sec,
            cfg.stage_ttls.verified_sec,
            cfg.stage_ttls.evidenced_sec,
            cfg.max_lease_ttl,
            cfg.dispute_ttl,
        ):
            try:
                deadline = self.updated_at + duration
            except OverflowError:
                _fail(Code.INVALID_POLICY, "TTL overflows the clock")
            if not math.isfinite(deadline) or deadline <= self.updated_at:
                _fail(Code.INVALID_POLICY, "TTL must advance the clock")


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

    def transaction(self, *, write: bool = True) -> AbstractContextManager[None]:
        """Bind nested store operations and idempotency records to one SQL tx."""
        ...

    def require_lease_actor(self, lease_id: str, actor_id: str) -> None:
        """Require ownership before lease mutations, after idempotency lookup."""
        ...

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


# -- Reference adapters


def _fail(code: Code, message: str, status_code: int | None = None) -> Never:
    from .handlers import ServiceError

    raise ServiceError(code=code, message=message, status_code=status_code)


class SystemClock:
    """Production wall-clock implementation of `Clock`."""

    def now(self) -> float:
        """Return current wall-clock Unix epoch timestamp."""
        return time.time()

    def advance(self, seconds: float) -> float:
        """Disallowed on production `SystemClock`."""
        raise NotImplementedError("SystemClock does not support deterministic advance")


class TestClock:
    """Persistent deterministic manual clock for `--test-clock` runs.

    Item 20 (Persistence Across Restarts):
    - With `state_store`, shares the service's SQL transaction so advancing
      time and recording the idempotent response commit or roll back together.
      Standalone clocks can still use `persistence_path` or run in memory.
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
        state_store: SqliteStateStore | None = None,
    ) -> None:
        self._now = initial_timestamp
        self._store = state_store
        self._lock = threading.Lock()
        if state_store is not None:
            if persistence_path is not None:
                raise ValueError("The state store already provides clock persistence")
            self._db = state_store._db
            persistence_path = state_store._db_path
        elif persistence_path is not None:
            Path(persistence_path).parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(persistence_path, check_same_thread=False)
        self._persistence_path = persistence_path
        if persistence_path is None:
            return
        with self._transaction(write=True):
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS clock "
                "(id INTEGER PRIMARY KEY, ts REAL NOT NULL)"
            )
            if self._db.execute("SELECT 1 FROM clock WHERE id=1").fetchone():
                return
            # Import the previous sidecar only once. Leave it untouched on disk.
            legacy = Path(f"{persistence_path}.clock")
            if (
                state_store is not None
                and persistence_path != ":memory:"
                and legacy.is_file()
            ):
                uri = legacy.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as source:
                    initial_timestamp = source.execute(
                        "SELECT ts FROM clock WHERE id=1"
                    ).fetchone()[0]
            self._db.execute(
                "INSERT OR IGNORE INTO clock VALUES (1, ?)", (initial_timestamp,)
            )

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[None]:
        if self._store is not None:
            with self._store.transaction(write=write):
                yield
        else:
            with self._lock, self._db:
                yield

    @property
    def persistence_path(self) -> str | None:
        """Return the configured persistence location alongside the test DB."""
        return self._persistence_path

    def now(self) -> float:
        """Return the persisted deterministic test timestamp."""
        return self.advance(0.0)

    def advance(self, seconds: float) -> float:
        """Advance and persist the test timestamp by `seconds >= 0` (`0` = no-op)."""
        if not math.isfinite(seconds) or seconds < 0:
            _fail(Code.SCHEMA_VALIDATION_FAILED, "Expected nonnegative finite duration")
        if self._persistence_path is not None:
            with self._transaction(write=bool(seconds)):
                if seconds:
                    self._db.execute("UPDATE clock SET ts=ts+? WHERE id=1", (seconds,))
                (result,) = self._db.execute(
                    "SELECT ts FROM clock WHERE id=1"
                ).fetchone()
                if not math.isfinite(result):
                    _fail(Code.SCHEMA_VALIDATION_FAILED, "Clock overflow")
                return result
        with self._lock:
            if not math.isfinite(self._now + seconds):
                _fail(Code.SCHEMA_VALIDATION_FAILED, "Clock overflow")
            self._now += seconds
            return self._now


class NoopEventSink:
    """No-op `EventSink` for tests and offline M2-I setups."""

    def publish(self, notification: DomainNotification) -> None:
        """Discard post-commit notifications in tests."""
        return None


class EarliestDeadlineLeaseScheduler:
    """v0.1 earliest-deadline-first / FIFO `LeaseScheduler`."""

    def order_candidates(
        self,
        candidates: Sequence[LeaseCandidate],
        *,
        now: float,
    ) -> list[LeaseCandidate]:
        """Order by earliest `stage_deadline` ascending, then `created_at`."""
        return sorted(
            candidates,
            key=lambda item: (
                item.stage_deadline if item.stage_deadline is not None else math.inf,
                item.created_at,
            ),
        )


class InMemoryRateLimiter:
    """v0.1 in-memory token-bucket `RateLimiter`."""

    def __init__(
        self,
        *,
        capacity: int = 120,
        refill_per_sec: float = 2.0,
    ) -> None:
        self._capacity = capacity
        self._refill_per_sec = refill_per_sec
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}

    def check_and_consume(
        self,
        *,
        key: str,
        cost: int = 1,
        now: float,
    ) -> RateLimitDecision:
        """Evaluate and consume tokens from the in-memory bucket."""
        with self._lock:
            tokens, last = self._buckets.get(key, (self._capacity, now))
            tokens = min(
                self._capacity, tokens + max(0.0, now - last) * self._refill_per_sec
            )
            allowed = tokens >= cost
            if allowed:
                tokens -= cost
            self._buckets[key] = (tokens, now)
            delay = (
                max(0.0, cost - tokens) / self._refill_per_sec
                if self._refill_per_sec
                else math.inf
            )
            return RateLimitDecision(allowed, int(tokens), delay)


class LocalFsBlobStore:
    """v0.1 local filesystem `BlobStore` (`<blob_root>/<sha256[:2]>/<sha256>`)."""

    def __init__(self, blob_root: str, *, clock: Clock | None = None) -> None:
        self._clock = clock if clock is not None else SystemClock()
        self._blob_root = Path(blob_root)
        self._blob_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, digest: str) -> Path:
        if not re.fullmatch("[a-f0-9]{64}", digest):
            _fail(Code.NOT_FOUND, "Invalid artifact digest")
        return self._blob_root / digest[:2] / digest

    def put_stream(
        self,
        stream: Iterable[bytes],
        *,
        media_type: str,
        expected_sha256: str | None = None,
        max_bytes: int = MAX_ARTIFACT_BYTES,
    ) -> BlobMetadata:
        """Stream bytes to temp file, verify SHA-256 & size cap, atomic rename."""
        digest = hashlib.sha256()
        size = 0
        with tempfile.TemporaryDirectory(dir=self._blob_root) as folder:
            tmp = Path(folder) / "data"
            with tmp.open("wb") as out:
                for chunk in stream:
                    size += len(chunk)
                    if size > max_bytes:
                        _fail(
                            Code.ARTIFACT_SIZE_EXCEEDED,
                            "Upload exceeds artifact size limit",
                        )
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            sha = digest.hexdigest()
            if expected_sha256 is not None and sha != expected_sha256.lower():
                _fail(
                    Code.ARTIFACT_HASH_MISMATCH,
                    "Uploaded data differs from expected digest",
                )
            dest = self._path(sha)
            dest.parent.mkdir(parents=True, exist_ok=True)
            meta = BlobMetadata(sha, media_type, size, self._clock.now())
            metadata = Path(folder) / "metadata"
            metadata.write_text(json.dumps(asdict(meta)), encoding="utf-8")
            with self._lock:
                # Atomic, no-clobber publication. The metadata link is the commit point.
                if not dest.exists():
                    os.link(tmp, dest)
                try:
                    os.link(metadata, dest.with_suffix(".json"))
                except FileExistsError:
                    prior = self.head(sha)
                    if prior is None or prior.media_type != media_type:
                        _fail(
                            Code.ARTIFACT_MEDIA_TYPE_MISMATCH,
                            "Conflicting content type",
                            409,
                        )
                    return prior
            return meta

    def head(self, sha256: str) -> BlobMetadata | None:
        """Check local blob existence and return metadata."""
        path = self._path(sha256)
        if not path.is_file():
            return None
        try:
            return BlobMetadata(
                **json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            )
        except FileNotFoundError:
            return None

    def get_stream(
        self,
        sha256: str,
        *,
        chunk_size: int = 65_536,
    ) -> tuple[BlobMetadata, Iterator[bytes]]:
        """Open a raw streaming reader for `sha256`."""
        meta = self.head(sha256)
        if meta is None:
            _fail(Code.NOT_FOUND, "Unknown artifact")
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")

        def chunks() -> Iterator[bytes]:
            with self._path(sha256).open("rb") as source:
                while chunk := source.read(chunk_size):
                    yield chunk

        return meta, chunks()

    def delete(self, sha256: str) -> bool:
        """Remove a blob file from `<blob_root>`."""
        path = self._path(sha256)
        with self._lock:
            if not path.exists():
                return False
            path.with_suffix(".json").unlink(missing_ok=True)
            path.unlink()
            return True


@cache
def _types() -> dict[str, type]:
    """Only instantiate known record/enum classes from trusted server modules."""
    from avgrs.core import types
    from avgrs.protocol import schemas

    from . import handlers

    registry = {}
    for namespace in (globals(), vars(types), vars(schemas), vars(handlers)):
        for cls in namespace.values():
            if isinstance(cls, type) and (
                is_dataclass(cls) or issubclass(cls, StrEnum)
            ):
                registry[cls.__name__] = cls
    return registry


def encode(value: object) -> JsonValue:
    """Store typed records in JSON. User maps and arrays always have their own tag."""
    if isinstance(value, StrEnum):
        return [type(value).__name__, value.value]
    if is_dataclass(value):
        return [
            type(value).__name__,
            {f.name: encode(getattr(value, f.name)) for f in fields(value)},
        ]
    if isinstance(value, Mapping):
        return ["map", {k: encode(v) for k, v in value.items()}]
    if isinstance(value, (list, tuple, frozenset)):
        return [type(value).__name__, [encode(v) for v in value]]
    if value is None or isinstance(value, (str, float, int)):
        return value
    raise TypeError(f"Unsupported state value {type(value)}")


def decode(value: JsonValue) -> object:
    if not isinstance(value, list):
        return value
    tag, body = value
    if tag == "map":
        return {k: decode(v) for k, v in body.items()}
    if tag in {"tuple", "frozenset", "list"}:
        return {"tuple": tuple, "frozenset": frozenset, "list": list}[tag](
            decode(v) for v in body
        )
    cls = _types()[tag]
    if issubclass(cls, StrEnum):
        return cls(body)
    return cls(**{k: decode(v) for k, v in body.items()})


def _dump(value: object) -> str:
    return json.dumps(
        encode(value), ensure_ascii=True, allow_nan=False, separators=(",", ":")
    )


def _load(data: str) -> object:
    return decode(json.loads(data))


# Every list has a total order: missing metric last, sort value, immutable ID.
type _PageKey = tuple[bool, float, str]
type _Query = tuple[object, ...]


def _cursor(query: _Query, key: _PageKey) -> str:
    payload = json.dumps(key, separators=(",", ":"), allow_nan=False).encode()
    # Bind the continuation to the endpoint and filters across process restarts.
    # Page size and observation time may change between requests.
    checksum = hashlib.sha256(json.dumps(query).encode() + payload).hexdigest()
    return f"v1.{checksum}." + base64.urlsafe_b64encode(payload).decode()


def _after(query: _Query, cursor: str) -> _PageKey:
    try:
        if len(cursor) > 1024:
            raise ValueError
        _, _, payload = cursor.split(".")
        raw = base64.b64decode(payload, altchars=b"-_", validate=True)
        missing, rank, identifier = json.loads(raw)
        if (
            type(missing) is not bool
            or type(rank) not in (int, float)
            or not math.isfinite(rank)
            or not isinstance(identifier, str)
            or not identifier
        ):
            raise ValueError
        key = (missing, rank, identifier)
        if cursor != _cursor(query, key):
            raise ValueError
        return key
    except (ValueError, TypeError, OverflowError, RecursionError):
        _fail(Code.SCHEMA_VALIDATION_FAILED, "Invalid cursor for this query")


def _page[T](
    items: Iterable[T],
    cursor: str | None,
    limit: int,
    query: _Query,
    key: Callable[[T], _PageKey],
) -> CursorPage[T]:
    """Seek strictly past the saved key even if its row has left the result set."""
    if not 1 <= limit <= MAX_PAGE_LIMIT:
        _fail(Code.SCHEMA_VALIDATION_FAILED, "Invalid page limit")
    if cursor is not None:
        after = _after(query, cursor)
        items = (item for item in items if key(item) > after)
    rows = nsmallest(limit + 1, items, key=key)
    next_cursor = _cursor(query, key(rows[limit - 1])) if len(rows) > limit else None
    return CursorPage(tuple(rows[:limit]), next_cursor)


def _atomic[**P, T](f: Callable[P, T]) -> Callable[P, T]:
    @wraps(f)
    def call(*args: P.args, **kwargs: P.kwargs) -> T:
        with args[0].transaction():
            return f(*args, **kwargs)

    return call


def _read[**P, T](f: Callable[P, T]) -> Callable[P, T]:
    @wraps(f)
    def call(*args: P.args, **kwargs: P.kwargs) -> T:
        with args[0].transaction(write=False):
            return f(*args, **kwargs)

    return call


class SqliteStateStore(GraphQueries):
    """v0.1 SQLite WAL `StateStore` with transactional `IdempotencyStore`."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            db_path, timeout=30, check_same_thread=False, isolation_level=None
        )
        self._db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS directions(id TEXT PRIMARY KEY,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS blobs(sha TEXT PRIMARY KEY,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS nodes(
          id TEXT PRIMARY KEY,direction TEXT NOT NULL REFERENCES directions(id),
          payload TEXT NOT NULL,projection TEXT NOT NULL,stage TEXT,deadline REAL);
        CREATE INDEX IF NOT EXISTS by_stage ON nodes(direction,stage,deadline);
        CREATE TABLE IF NOT EXISTS events(
          node TEXT REFERENCES nodes(id),seq INTEGER,tx TEXT UNIQUE,
          data TEXT NOT NULL,PRIMARY KEY(node,seq));
        CREATE TABLE IF NOT EXISTS pins(
          child TEXT REFERENCES nodes(id),parent TEXT REFERENCES nodes(id),
          PRIMARY KEY(child,parent));
        CREATE INDEX IF NOT EXISTS by_parent ON pins(parent);
        CREATE TABLE IF NOT EXISTS external_refs(
          node TEXT REFERENCES nodes(id),uri TEXT,PRIMARY KEY(node,uri));
        CREATE INDEX IF NOT EXISTS by_uri ON external_refs(uri);
        CREATE TABLE IF NOT EXISTS edges(
          source TEXT REFERENCES nodes(id),target TEXT REFERENCES nodes(id),
          data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS by_source ON edges(source);
        CREATE TABLE IF NOT EXISTS disputes(
          id TEXT PRIMARY KEY,node TEXT REFERENCES nodes(id),expires REAL,
          status TEXT,data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS by_node ON disputes(node,status,expires);
        CREATE TABLE IF NOT EXISTS leases(
          id TEXT PRIMARY KEY,node TEXT REFERENCES nodes(id),item TEXT,
          kind TEXT,actor TEXT,
          until REAL,completed INTEGER DEFAULT 0,invalidated REAL,data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS by_item ON leases(item,completed,until);
        CREATE TABLE IF NOT EXISTS availability(item TEXT,kind TEXT,ts REAL,
          PRIMARY KEY(item,kind));
        CREATE TABLE IF NOT EXISTS stage_attestations(
          id TEXT PRIMARY KEY,node TEXT REFERENCES nodes(id),epoch INTEGER,
          tx TEXT,data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS by_attempt ON stage_attestations(node,epoch);
        CREATE TABLE IF NOT EXISTS node_metrics(
          tx TEXT REFERENCES events(tx),name TEXT,value REAL,PRIMARY KEY(tx,name));
        CREATE TABLE IF NOT EXISTS idempotency(
          actor TEXT,endpoint TEXT,key TEXT,data TEXT NOT NULL,
          PRIMARY KEY(actor,endpoint,key));
        """)

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[None]:
        """Serialize use of this connection. Nested methods share the outer SQL tx."""
        with self._lock:
            if self._db.in_transaction:
                yield
                return
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def _one(self, sql: str, *args: object) -> object | None:
        row = self._db.execute(sql, args).fetchone()
        return _load(row[0]) if row else None

    @_read
    def lookup(
        self, *, actor_id: str, endpoint: str, key: str
    ) -> IdempotencyRecord | None:
        return self._one(
            "SELECT data FROM idempotency WHERE actor=? AND endpoint=? AND key=?",
            actor_id,
            endpoint,
            key,
        )

    @_atomic
    def record(self, entry: IdempotencyRecord) -> None:
        if 200 <= entry.status_code < 300:
            self._db.execute(
                "INSERT INTO idempotency VALUES(?,?,?,?)",
                (entry.actor_id, entry.endpoint, entry.key, _dump(entry)),
            )

    def _direction(self, id_: str) -> DirectionRecord:
        direction = self.get_direction(id_)
        if direction is None:
            _fail(Code.NOT_FOUND, "Unknown direction")
        return direction

    def _update_direction(self, direction: DirectionRecord) -> DirectionRecord:
        self._db.execute(
            "UPDATE directions SET data=? WHERE id=?",
            (_dump(direction), direction.direction_id),
        )
        return direction

    @property
    def idempotency(self) -> IdempotencyStore:
        """Return the SQLite transactional `IdempotencyStore`."""
        return self

    def _projections(
        self, now: float, direction_id: str | None = None
    ) -> dict[str, ProjectedNode]:
        # Materialized on every append by replaying the immutable log. Expiry
        # alone depends on the read timestamp and must never write an event.
        sql = "SELECT id,projection FROM nodes"
        args = ()
        if direction_id is not None:
            sql += " WHERE direction=?"
            args = (direction_id,)
        result = {}
        for nid, data in self._db.execute(sql + " ORDER BY rowid", args):
            node = _load(data)
            if node.stage_deadline is not None and now >= node.stage_deadline:
                node = replace(node, effective_stage=NodeStage.EXPIRED)
            result[nid] = node
        return result

    def _events(self, node_id: str, events: tuple[NodeEvent, ...]) -> None:
        self._db.executemany(
            "INSERT INTO events VALUES(?,?,?,?)",
            ((node_id, e.seq, e.tx_id, _dump(e)) for e in events),
        )

    def _edges(
        self, edges: tuple[InformationalEdge, ...], nodes: Mapping[str, ProjectedNode]
    ) -> None:
        for edge in edges:
            validate_informational_edge(edge, nodes)
            src, dst = edge.source_node_id, edge.target_node_id
            record = InformationalEdgeRecord(
                src,
                nodes[src].direction_id,
                dst,
                nodes[dst].direction_id,
                edge.relation,
                edge.source_tx_id,
                True,
                edge.target_tx_id,
                secrets.token_hex(16),
            )
            self._db.execute(
                "INSERT INTO edges VALUES(?,?,?)", (src, dst, _dump(record))
            )

    def _view(
        self,
        node: ProjectedNode,
        nodes: Mapping[str, ProjectedNode],
        d: DirectionRecord,
        now: float,
    ) -> NodeView:
        nid = node.node_id
        created = node.active_chain[0]
        epoch = node.total_voids + 1
        evidence = next(
            (
                e
                for e in node.active_chain
                if isinstance(e, StageAdvancedEvent)
                and e.to_stage == NodeStage.EVIDENCED
            ),
            None,
        )
        metrics = {}
        if evidence:
            metrics = dict(
                self._db.execute(
                    "SELECT name,value FROM node_metrics WHERE tx=?", (evidence.tx_id,)
                )
            )
            att_rows = self._db.execute(
                "SELECT data FROM stage_attestations WHERE node=? AND tx=? "
                "ORDER BY rowid",
                (nid, evidence.tx_id),
            )
        else:
            att_rows = self._db.execute(
                "SELECT data FROM stage_attestations WHERE node=? AND epoch=? "
                "AND tx IS NULL ORDER BY rowid",
                (nid, epoch),
            )
        attestations = tuple(_load(row[0]) for row in att_rows)
        open_targets = []
        if node.effective_stage != NodeStage.EXPIRED:
            open_targets = [
                _load(data).target_tx_id
                for (data,) in self._db.execute(
                    "SELECT data FROM disputes WHERE node=? AND status='OPEN' "
                    "AND expires>? ORDER BY rowid",
                    (nid, now),
                )
            ]
        active_count = self._db.execute(
            "SELECT count(*) FROM leases WHERE item=? AND completed=0 AND "
            "invalidated IS NULL AND until>?",
            (nid, now),
        ).fetchone()[0]
        edges = tuple(
            edge
            for (data,) in self._db.execute(
                "SELECT data FROM edges WHERE source=? ORDER BY rowid", (nid,)
            )
            if (edge := _load(data)).source_tx_id in node.active_tx_ids
        )
        refs = tuple(
            uri
            for (uri,) in self._db.execute(
                "SELECT uri FROM external_refs WHERE node=? ORDER BY rowid", (nid,)
            )
        )
        return NodeView(
            projected=node,
            taint=compute_taint(nid, nodes),
            disputes=DisputeSummary(
                len(open_targets), tuple(dict.fromkeys(open_targets))
            ),
            active_lease_count=active_count,
            max_concurrent_leases=d.config.max_concurrent_leases,
            payload=self._one("SELECT payload FROM nodes WHERE id=?", nid),
            payload_hash=created.payload_hash,
            created_by=created.actor_id,
            created_at=created.timestamp,
            input_artifacts=created.input_artifacts,
            output_artifacts=tuple(
                ref for a in attestations for ref in a.artifact_refs
            ),
            metrics=metrics,
            informational_edges=edges,
            external_refs=refs,
            evidence_attestations=attestations,
            attempt_epoch=epoch,
        )

    @_read
    def _nodes(
        self, now: float, direction_id: str | None = None
    ) -> dict[str, NodeView]:
        projections = self._projections(now, direction_id)
        directions = {
            d: self._direction(d)
            for d in {p.direction_id for p in projections.values()}
        }
        return {
            nid: self._view(node, projections, directions[node.direction_id], now)
            for nid, node in projections.items()
        }

    def _node(self, node_id: str, now: float) -> NodeView:
        node = self.get_node(node_id, now=now)
        if node is None:
            _fail(Code.NOT_FOUND, "Unknown node")
        return node

    @_atomic
    def create_direction_atomic(
        self,
        direction: DirectionRecord,
        *,
        idempotency: IdempotencyKeyContext | None = None,
    ) -> DirectionRecord:
        if self.get_direction(direction.direction_id) is not None:
            _fail(Code.INVALID_TRANSITION, "Direction already registered")
        direction.validate_config()
        self._db.execute(
            "INSERT INTO directions VALUES (?,?)",
            (direction.direction_id, _dump(direction)),
        )
        return direction

    @_read
    def get_direction(self, direction_id: str) -> DirectionRecord | None:
        return self._one("SELECT data FROM directions WHERE id=?", direction_id)

    @_read
    def list_directions(
        self,
        *,
        status: DirectionStatus | None = None,
        runner_type: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[DirectionRecord]:
        rows = self._db.execute("SELECT data FROM directions")
        records = (_load(data) for (data,) in rows)
        return _page(
            (
                d
                for d in records
                if (not status or status == d.status)
                and (not runner_type or runner_type == d.execution_profile.runner_type)
            ),
            cursor,
            limit,
            ("directions", status, runner_type),
            lambda d: (False, d.created_at, d.direction_id),
        )

    @_atomic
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
        d = self._direction(direction_id)
        if (d.status, target_status) not in {
            (DirectionStatus.PENDING_APPROVAL, DirectionStatus.ACTIVE),
            (DirectionStatus.PENDING_APPROVAL, DirectionStatus.DENIED),
            (DirectionStatus.ACTIVE, DirectionStatus.ARCHIVED),
        }:
            _fail(Code.INVALID_TRANSITION, "Invalid direction status change")
        return self._update_direction(replace(d, status=target_status, updated_at=now))

    @_atomic
    def patch_direction_config_atomic(
        self,
        *,
        direction_id: str,
        patch: OperationalConfigPatch,
        actor_id: str,
        now: float,
    ) -> DirectionRecord:
        d = self._direction(direction_id)
        updates = {
            f.name: getattr(patch, f.name)
            for f in fields(patch)
            if getattr(patch, f.name) is not None
        }
        description = updates.pop("description", d.description)
        config = replace(d.config, **updates)
        updated = replace(d, config=config, description=description, updated_at=now)
        updated.validate_config()
        if config.max_voids_per_node < d.config.max_voids_per_node:
            for node in self._projections(now, direction_id).values():
                if node.total_voids >= config.max_voids_per_node:
                    self._supersede(node, now, exhausted=True)
        return self._update_direction(updated)

    @_atomic
    def register_blob_metadata(self, metadata: BlobMetadata) -> BlobMetadata:
        prior = self.get_blob_metadata(metadata.sha256)
        if prior:
            if metadata.media_type != prior.media_type:
                _fail(
                    Code.ARTIFACT_MEDIA_TYPE_MISMATCH, "Conflicting content type", 409
                )
            return prior
        self._db.execute(
            "INSERT INTO blobs VALUES(?,?)", (metadata.sha256, _dump(metadata))
        )
        return metadata

    @_read
    def get_blob_metadata(self, sha256: str) -> BlobMetadata | None:
        return self._one("SELECT data FROM blobs WHERE sha=?", sha256)

    @_atomic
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
        d = self._direction(direction_id)
        if d.status != DirectionStatus.ACTIVE:
            _fail(Code.DIRECTION_NOT_ACTIVE, "Proposals require an active direction")
        nodes = self._projections(now)
        policy = d.policy()
        validate_structural_parents(
            node_id, direction_id, lineage_kind, parents, nodes, policy
        )
        created = NodeCreatedEvent(
            1,
            tx_id,
            now,
            actor_id,
            node_id,
            direction_id,
            lineage_kind,
            parents,
            payload_hash,
            input_artifacts,
            d.config.stage_ttls.proposal_sec,
        )
        node = project((created,), policy, now)
        nodes[node_id] = node
        self._db.execute(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?)",
            (
                node_id,
                direction_id,
                _dump(payload),
                _dump(node),
                node.base_stage,
                node.stage_deadline,
            ),
        )
        self._events(node_id, (created,))
        self._db.executemany(
            "INSERT INTO pins VALUES(?,?)",
            ((node_id, p.parent_node_id) for p in parents),
        )
        self._db.executemany(
            "INSERT OR IGNORE INTO external_refs VALUES(?,?)",
            ((node_id, u) for u in external_refs),
        )
        self._edges(informational_edges, nodes)
        return self._view(node, nodes, d, now)

    @_read
    def get_node(self, node_id: str, *, now: float) -> NodeView | None:
        row = self._db.execute(
            "SELECT direction FROM nodes WHERE id=?", (node_id,)
        ).fetchone()
        if row is None:
            return None
        nodes = self._projections(now, row[0])
        return self._view(nodes[node_id], nodes, self._direction(row[0]), now)

    @_read
    def get_node_events(self, node_id: str) -> tuple[NodeEvent, ...]:
        events = tuple(
            _load(data)
            for (data,) in self._db.execute(
                "SELECT data FROM events WHERE node=? ORDER BY seq", (node_id,)
            )
        )
        if not events:
            _fail(Code.NOT_FOUND, "Unknown node")
        return events

    @_read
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
        self._direction(direction_id)
        items = (
            v
            for v in self._nodes(now, direction_id).values()
            if (not stage or v.projected.effective_stage == stage)
            and not (exclude_tainted and v.taint.tainted)
            and not (exclude_disputed and v.disputes.open_count)
        )
        return _page(
            items,
            cursor,
            limit,
            ("nodes", direction_id, stage, exclude_tainted, exclude_disputed),
            lambda v: (False, v.created_at, v.projected.node_id),
        )

    @_read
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
        d = self._direction(direction_id)
        items = (
            v
            for v in self._nodes(now, direction_id).values()
            if v.projected.effective_stage == NodeStage.ACCEPTED
            and not (exclude_tainted and v.taint.tainted)
            and not (exclude_disputed and v.disputes.open_count)
        )
        if sort_by:
            spec = next((s for s in d.indexed_metrics if s.name == sort_by), None)
            if spec is None:
                _fail(Code.SCHEMA_VALIDATION_FAILED, "Unknown indexed metric")
            order = order or spec.order

        def rank(v: NodeView) -> _PageKey:
            if not sort_by:
                return False, v.created_at, v.projected.node_id
            value = v.metrics.get(sort_by)
            if value is None:
                return True, 0, v.projected.node_id
            score = -value if order == MetricOrder.DESC else value
            return False, score, v.projected.node_id

        query = (
            "frontier",
            direction_id,
            sort_by,
            order,
            exclude_tainted,
            exclude_disputed,
        )
        return _page(items, cursor, limit, query, rank)

    @_read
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
        nodes = self._projections(now)
        items = []
        for (data,) in self._db.execute("SELECT data FROM edges"):
            edge = _load(data)
            if (
                relation
                and relation != edge.relation
                or direction_id
                and direction_id
                not in (edge.source_direction_id, edge.target_direction_id)
                or source_node_id
                and source_node_id != edge.source_node_id
                or target_node_id
                and target_node_id != edge.target_node_id
            ):
                continue
            active = edge.source_tx_id in nodes[edge.source_node_id].active_tx_ids
            if active or include_inactive:
                items.append(replace(edge, active=active))
        return _page(
            items,
            cursor,
            limit,
            (
                "edges",
                relation,
                direction_id,
                source_node_id,
                target_node_id,
                include_inactive,
            ),
            lambda e: (
                False,
                nodes[e.source_node_id].active_chain[0].timestamp,
                e.edge_id,
            ),
        )

    @_read
    def find_nodes_by_external_ref(
        self,
        canonical_uri: str,
        *,
        now: float,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ExternalRefLookupResult:
        nodes = self._projections(now)
        hits = []
        for (nid,) in self._db.execute(
            "SELECT node FROM external_refs WHERE uri=?",
            (canonical_uri,),
        ):
            p = nodes[nid]
            hits.append(
                ExternalRefNodeHit(
                    nid,
                    p.direction_id,
                    p.effective_stage,
                    compute_taint(nid, nodes).tainted,
                    p.active_chain[0].timestamp,
                )
            )
        page = _page(
            hits,
            cursor,
            limit,
            ("external-refs", canonical_uri),
            lambda h: (False, h.created_at, h.node_id),
        )
        return ExternalRefLookupResult(canonical_uri, page.items, page.next_cursor)

    @_read
    def require_lease_actor(self, lease_id: str, actor_id: str) -> None:
        row = self._db.execute(
            "SELECT actor FROM leases WHERE id=?", (lease_id,)
        ).fetchone()
        if row is None:
            _fail(Code.NOT_FOUND, "Unknown lease")
        if row[0] != actor_id:
            _fail(Code.INVALID_CLAIM_TOKEN, "Lease belongs to a different actor")

    def _lease(
        self, lease_id: str, token: str, now: float, *, submit: bool = False
    ) -> LeaseRecord:
        row = self._db.execute(
            "SELECT data,completed,invalidated FROM leases WHERE id=?", (lease_id,)
        ).fetchone()
        if not row:
            _fail(Code.NOT_FOUND, "Unknown lease")
        lease = _load(row[0])
        if not secrets.compare_digest(lease.claim_token.encode(), token.encode()):
            _fail(Code.INVALID_CLAIM_TOKEN, "Wrong claim token")
        if lease.dispute_id is not None:
            dispute = self.get_dispute(lease.dispute_id, now=now)
            if dispute.status == DisputeStatus.SUPERSEDED:
                _fail(Code.STAGE_INVALIDATED, "Dispute superseded")
        elif submit:
            p = self._node(lease.node_id, now).projected
            if (
                p.head_tx_id == lease.pinned_tx_id
                and p.cooldown_until is not None
                and now < p.cooldown_until
            ):
                _fail(Code.APPEAL_COOLDOWN_ACTIVE, "Appeal cooldown active")
        if row[1] or row[2] is not None:
            _fail(Code.STAGE_INVALIDATED, "Lease is no longer valid")
        if now >= lease.lease_until:
            _fail(Code.LEASE_EXPIRED, "Lease expired")
        return lease

    def _complete(self, lease_id: str) -> None:
        self._db.execute("UPDATE leases SET completed=1 WHERE id=?", (lease_id,))

    @_atomic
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
        stage = {
            WorkKind.SEMANTIC_AUDIT: NodeStage.PROPOSAL,
            WorkKind.EVIDENCE_RUN: NodeStage.VERIFIED,
            WorkKind.ACCEPTANCE_REVIEW: NodeStage.EVIDENCED,
        }.get(work_kind)
        records = {}
        candidates = []
        directions = direction_ids or [
            row[0] for row in self._db.execute("SELECT id FROM directions")
        ]
        for direction_id in directions:
            d = self.get_direction(direction_id)
            if (
                d is None
                or runner_types
                and d.execution_profile.runner_type not in runner_types
            ):
                continue
            views = self._nodes(now, direction_id)
            if stage is None:
                work = [
                    (views[disp.node_id], disp)
                    for disp in self._open_disputes(now, direction_id)
                ]
            else:
                # Stable EDF/FIFO sort preserves this order on exact timestamp
                # ties. Prefer the latest insertion for simultaneous stage work.
                work = [
                    (v, None)
                    for v in reversed(views.values())
                    if v.projected.effective_stage == stage
                ]
            for v, dispute in work:
                p = v.projected
                if p.effective_stage == NodeStage.EXPIRED:
                    continue
                if not dispute and (
                    v.taint.tainted
                    or (exclude_disputed and v.disputes.open_count)
                    or p.cooldown_until is not None
                    and p.cooldown_until > now
                    or work_kind == WorkKind.EVIDENCE_RUN
                    and any(a.actor_id == actor_id for a in v.evidence_attestations)
                ):
                    continue
                item = dispute.dispute_id if dispute else p.node_id
                deadline = dispute.expires_at if dispute else p.stage_deadline
                created = dispute.opened_at if dispute else v.created_at
                if self._db.execute(
                    "SELECT 1 FROM availability WHERE item=? AND kind=? AND ts>?",
                    (item, work_kind, now),
                ).fetchone():
                    continue
                actors = {
                    a
                    for (a,) in self._db.execute(
                        "SELECT actor FROM leases WHERE item=? AND "
                        "completed=0 AND invalidated IS NULL AND until>?",
                        (item, now),
                    )
                }
                if actor_id in actors or len(actors) >= (
                    1 if dispute else v.max_concurrent_leases
                ):
                    continue
                candidates.append(
                    LeaseCandidate(
                        item,
                        p.node_id,
                        direction_id,
                        work_kind,
                        deadline,
                        created,
                        len(actors),
                        v.disputes.open_count,
                    )
                )
                records[item] = (v, dispute, d)
        if not candidates:
            return None
        chosen = scheduler.order_candidates(candidates, now=now)[0]
        view, dispute, d = records[chosen.item_id]
        ttl = min(requested_ttl_sec or d.config.max_lease_ttl, d.config.max_lease_ttl)
        lease = LeaseRecord(
            secrets.token_hex(16),
            work_kind,
            d.direction_id,
            chosen.item_id,
            chosen.node_id,
            dispute.target_tx_id if dispute else view.projected.head_tx_id,
            actor_id,
            worker_id,
            secrets.token_urlsafe(32),
            now,
            min(now + ttl, chosen.stage_deadline),
            chosen.stage_deadline,
            dispute.dispute_id if dispute else None,
        )
        self._db.execute(
            "INSERT INTO leases(id,node,item,kind,actor,until,data) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                lease.lease_id,
                lease.node_id,
                lease.item_id,
                work_kind,
                actor_id,
                lease.lease_until,
                _dump(lease),
            ),
        )
        if not dispute:
            view = replace(view, active_lease_count=view.active_lease_count + 1)
        return lease, view, dispute

    @_atomic
    def renew_lease_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        extend_sec: float | None,
        now: float,
    ) -> LeaseRecord:
        lease = self._lease(lease_id, claim_token, now)
        cap = self._direction(lease.direction_id).config.max_lease_ttl
        until = max(
            lease.lease_until,
            min(lease.stage_deadline, now + min(extend_sec or cap, cap)),
        )
        lease = replace(lease, lease_until=until)
        self._db.execute(
            "UPDATE leases SET until=?,data=? WHERE id=?",
            (until, _dump(lease), lease_id),
        )
        return lease

    @_atomic
    def release_lease_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        reason: str,
        retry_after_sec: float | None,
        now: float,
    ) -> LeaseReleaseResult:
        lease = self._lease(lease_id, claim_token, now)
        available = now + (retry_after_sec or 0.0)
        self._complete(lease_id)
        self._db.execute(
            "INSERT OR REPLACE INTO availability VALUES(?,?,?)",
            (lease.item_id, lease.work_kind, available),
        )
        return LeaseReleaseResult(lease_id, True, available)

    @_read
    def load_lease_submission_context(
        self,
        *,
        lease_id: str,
        claim_token: str,
        now: float,
    ) -> LeaseSubmissionContext:
        lease = self._lease(lease_id, claim_token, now, submit=True)
        d = self._direction(lease.direction_id)
        view = self._node(lease.node_id, now)
        dispute = None
        if lease.dispute_id is not None:
            dispute = self.get_dispute(lease.dispute_id, now=now)
            if dispute.status != DisputeStatus.OPEN:
                _fail(Code.STAGE_INVALIDATED, "Dispute closed")
        elif view.taint.tainted or view.projected.head_tx_id != lease.pinned_tx_id:
            _fail(Code.STAGE_INVALIDATED, "Stage changed")
        seq = self._db.execute(
            "SELECT max(seq)+1 FROM events WHERE node=?", (lease.node_id,)
        ).fetchone()[0]
        return LeaseSubmissionContext(
            lease, d, view, view.evidence_attestations, dispute, seq, view.attempt_epoch
        )

    def _attest(
        self,
        ctx: LeaseSubmissionContext,
        attestation: StageAttestation,
        tx_id: str | None,
    ) -> None:
        lease = ctx.lease
        if (
            attestation.node_id != lease.node_id
            or attestation.actor_id != lease.actor_id
            or attestation.pinned_tx_id != lease.pinned_tx_id
            or attestation.attempt_epoch != ctx.attempt_epoch
        ):
            _fail(Code.STAGE_INVALIDATED, "Invalid attestation context")
        if attestation.gate == GateType.EVIDENCE and any(
            a.actor_id == attestation.actor_id for a in ctx.prior_stage_attestations
        ):
            _fail(Code.SELF_ATTESTATION_FORBIDDEN, "Duplicate evidence")
        self._db.execute(
            "INSERT INTO stage_attestations VALUES(?,?,?,?,?)",
            (
                attestation.attestation_id,
                lease.node_id,
                ctx.attempt_epoch,
                tx_id,
                _dump(attestation),
            ),
        )

    @_atomic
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
        ctx = self.load_lease_submission_context(
            lease_id=lease_id, claim_token=claim_token, now=now
        )
        if ctx.lease.pinned_tx_id != pinned_tx_id:
            _fail(Code.STAGE_INVALIDATED, "Invalid stage pin")
        self._attest(ctx, attestation, None)
        self._complete(lease_id)
        return GateCommitResult(
            (),
            ctx.node_view.projected.effective_stage,
            attestation_id=attestation.attestation_id,
        )

    @_atomic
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
        ctx = self.load_lease_submission_context(
            lease_id=lease_id, claim_token=claim_token, now=now
        )
        if pinned_tx_id != ctx.lease.pinned_tx_id or ctx.lease.dispute_id != dispute_id:
            _fail(Code.STAGE_INVALIDATED, "Invalid stage pin")
        node = ctx.node_view.projected
        nid = node.node_id
        direction = ctx.direction
        tx_ids = tuple(e.tx_id for e in events)
        self._complete(lease_id)
        if attestation is not None:
            self._attest(ctx, attestation, tx_ids[0] if tx_ids else dispute_id)
        if dispute_id is not None:
            self._save_dispute(
                replace(
                    ctx.dispute,
                    status=dispute_resolution,
                    resolved_by=ctx.lease.actor_id,
                    resolved_at=now,
                    resolution_tx_ids=tx_ids,
                    resolution_reason_code=resolution_reason_code,
                )
            )
        if events:
            cap = direction.config.max_voids_per_node
            rollover = any(isinstance(e, TxVoidedEvent) for e in events)
            if rollover and node.total_voids >= cap:
                _fail(Code.VOID_LIMIT_REACHED, "Void limit reached")
            log = (*self.get_node_events(nid), *events)
            # A prospective cap reduction must still permit historical replay.
            policy = replace(
                direction.policy(), max_voids_per_node=max(cap, node.total_voids)
            )
            node = project(log, policy, now)
            if rollover:
                # Release backoff belongs to the prior attempt. Preserve independent
                # dispute retries and descendant backoff during ancestor quarantine.
                self._db.execute(
                    "DELETE FROM availability WHERE item=? AND kind!='DISPUTE_REVIEW'",
                    (nid,),
                )
            self._events(nid, events)
            self._db.execute(
                "UPDATE nodes SET projection=?,stage=?,deadline=? WHERE id=?",
                (_dump(node), node.base_stage, node.stage_deadline, nid),
            )
            if accepted_informational_edges:
                self._edges(accepted_informational_edges, self._projections(now))
            if (
                isinstance(events[0], StageAdvancedEvent)
                and events[0].to_stage == NodeStage.EVIDENCED
            ):
                self._db.execute(
                    "UPDATE stage_attestations SET tx=? WHERE node=? AND "
                    "epoch=? AND tx IS NULL",
                    (tx_ids[0], nid, ctx.attempt_epoch),
                )
                self._db.executemany(
                    "INSERT INTO node_metrics VALUES(?,?,?)",
                    ((tx_ids[0], name, val) for name, val in extracted_metrics.items()),
                )
            self._invalidate(
                nid,
                now,
                descendants=rollover
                and ctx.node_view.projected.base_stage == NodeStage.ACCEPTED,
            )
            self._supersede(node, now, exhausted=node.total_voids >= cap)
        return GateCommitResult(
            tx_ids,
            node.effective_stage,
            dispute_resolution,
            attestation.attestation_id if attestation else None,
        )

    def _invalidate(self, node_id: str, now: float, *, descendants: bool) -> None:
        # Descendant logs and partial evidence remain immutable. Only in-flight
        # stage leases are revoked, and the invalidation survives a later redo.
        self._db.execute(
            """
            WITH RECURSIVE affected(id) AS (
                SELECT ? UNION SELECT child FROM pins
                JOIN affected ON parent=affected.id WHERE ?
            )
            UPDATE leases SET invalidated=?
            WHERE node IN (SELECT id FROM affected) AND completed=0
              AND kind!='DISPUTE_REVIEW' AND invalidated IS NULL AND until>?""",
            (node_id, descendants, now, now),
        )

    def _save_dispute(self, d: DisputeRecord) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO disputes VALUES(?,?,?,?,?)",
            (d.dispute_id, d.node_id, d.expires_at, d.status, _dump(d)),
        )

    def _open_disputes(self, now: float, direction_id: str) -> Iterator[DisputeRecord]:
        rows = self._db.execute(
            """
            SELECT data FROM disputes WHERE status='OPEN' AND expires>?
            AND node IN (SELECT id FROM nodes WHERE direction=?) ORDER BY rowid""",
            (now, direction_id),
        )
        for (data,) in rows:
            yield _load(data)

    def _supersede(self, node: ProjectedNode, now: float, *, exhausted: bool) -> None:
        rows = self._db.execute(
            "SELECT data FROM disputes WHERE node=? AND status='OPEN' AND expires>?",
            (node.node_id, now),
        ).fetchall()
        valid = set(node.active_tx_ids)
        if node.last_void_tx_id:
            valid.add(node.last_void_tx_id)
        if node.void_depth:
            valid.add(self.get_node_events(node.node_id)[-1].tx_id)
        for (data,) in rows:
            dispute = _load(data)
            if exhausted or dispute.target_tx_id not in valid:
                self._save_dispute(
                    replace(dispute, status=DisputeStatus.SUPERSEDED, resolved_at=now)
                )
                self._db.execute(
                    "UPDATE leases SET invalidated=? WHERE item=? "
                    "AND completed=0 AND invalidated IS NULL",
                    (now, dispute.dispute_id),
                )

    @_atomic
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
        node = self._node(node_id, now).projected
        d = self._direction(node.direction_id)
        if node.effective_stage == NodeStage.EXPIRED:
            _fail(Code.STAGE_EXPIRED, "Expired nodes cannot be disputed")
        if node.total_voids >= d.config.max_voids_per_node:
            _fail(Code.VOID_LIMIT_REACHED, "Void limit reached")
        # Use the same target resolution, sealing and appeal-depth rules as a commit.
        log = self.get_node_events(node_id)
        probe = TxVoidedEvent(
            len(log) + 1,
            secrets.token_hex(16),
            now,
            actor_id,
            target_tx_id,
            reason_code,
            "",
        )
        project((*log, probe), d.policy(), now)
        dispute = DisputeRecord(
            dispute_id,
            d.direction_id,
            node_id,
            target_tx_id,
            actor_id,
            now,
            now + d.config.dispute_ttl,
            DisputeStatus.OPEN,
            reason_code,
            rationale,
            evidence_artifacts,
        )
        self._save_dispute(dispute)
        return dispute

    @_read
    def get_dispute(
        self,
        dispute_id: str,
        *,
        now: float,
    ) -> DisputeRecord | None:
        d = self._one("SELECT data FROM disputes WHERE id=?", dispute_id)
        if d is None or d.status != DisputeStatus.OPEN:
            return d
        deadline = self._db.execute(
            "SELECT deadline FROM nodes WHERE id=?", (d.node_id,)
        ).fetchone()[0]
        if deadline is not None and now >= deadline and deadline < d.expires_at:
            return replace(d, status=DisputeStatus.SUPERSEDED)
        if now >= d.expires_at:
            return replace(d, status=DisputeStatus.EXPIRED)
        return d

    @_read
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
        rows = self._db.execute("SELECT id FROM disputes")
        records = (self.get_dispute(did, now=now) for (did,) in rows)
        return _page(
            (
                d
                for d in records
                if (not direction_id or d.direction_id == direction_id)
                and (not node_id or d.node_id == node_id)
                and (not status or d.status == status)
            ),
            cursor,
            limit,
            ("disputes", direction_id, status, node_id),
            lambda d: (False, d.opened_at, d.dispute_id),
        )
