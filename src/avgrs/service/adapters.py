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
import queue
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from enum import StrEnum
from functools import cache, wraps
from heapq import nsmallest
from pathlib import Path
from typing import TYPE_CHECKING, Never, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .auth import Actor
    from .beta_storage import BetaStorage

from avgrs.core import (
    CoreError,
    DirectionPolicy,
    NodeCreatedEvent,
    NodeRejectedEvent,
    ParentRepinnedEvent,
    StageAdvancedEvent,
    TxVoidedEvent,
    compute_taint,
    project,
    validate_informational_edge,
    validate_policy,
    validate_structural_parents,
)
from avgrs.core.metrics import resolve_json_pointer
from avgrs.core.types import (
    ACTIVE_STAGES,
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
    ActivityKind,
    AuditVerdict,
    DirectionEventKind,
    DirectionStatus,
    DisputeStatus,
    FrictionKind,
    LeaseStatus,
    LineageDirection,
    MetricAggregation,
    ProgressState,
    RepinStatus,
    RoleSeparationMode,
    WorkKind,
)

from .graph import GraphQueries
from .redaction import redact_payload
from .reputation import (
    REPUTATION_SCHEMA,
    VALID_REJECTION_SCOPES,
    AttributionReviewRecord,
    SqliteReputation,
)
from .routing import ROUTING_SCHEMA, Directory
from .scheduling import (
    AssignedLeaseScheduler,
    AssignmentSchedulerConfig,
    LeaseClaimContext,
    ReputationConfig,
)
from .visibility import Visibility, is_private, reader

STAGE_ADVANCING_WORK_KINDS: frozenset[WorkKind] = frozenset(
    {
        WorkKind.SEMANTIC_AUDIT,
        WorkKind.EVIDENCE_RUN,
        WorkKind.ACCEPTANCE_REVIEW,
    }
)


def lease_actor_eligibility_error(
    *,
    work_kind: WorkKind,
    actor_id: str,
    direction: DirectionRecord,
    prior_attestations: Sequence[StageAttestation],
    attempt_epoch: int | None = None,
    pinned_tx_id: str | None = None,
    sponsor_actor_id: str | None = None,
    created_by: str | None = None,
    opened_by: str | None = None,
    target_actors: frozenset[str] = frozenset(),
    overturned: frozenset[str] = frozenset(),
    excluded_sponsors: frozenset[str] = frozenset(),
) -> tuple[Code, str] | None:
    """Single pure actor-eligibility predicate shared by claim, Gates, and `_attest`.

    Invariant 6 (Claim/Submit Actor Eligibility Parity):
    - `EVIDENCE_RUN`: excludes actors who already submitted an `EVIDENCE` attestation
      for the active `(attempt_epoch, pinned_tx_id)`.
    - `ACCEPTANCE_REVIEW` / `ATTRIBUTION_REVIEW`: when `allow_self_attestation` is
      `False`, excludes actors who contributed any `EVIDENCE` attestation on the
      current `EVIDENCED` transition.
    - Strict review separation compares the effective sponsor across stages.
    """
    sponsor = sponsor_actor_id or actor_id
    mode = direction.config.role_separation_mode
    roles = {
        a.gate
        for a in prior_attestations
        if (a.sponsor_actor_id or a.actor_id) == sponsor
    }
    evidence = work_kind == WorkKind.EVIDENCE_RUN
    blocked = (
        sponsor in overturned
        or sponsor in excluded_sponsors
        or (
            evidence
            and sponsor == created_by
            and not direction.config.proposer_can_evidence
        )
    )
    if mode == RoleSeparationMode.STRICT_NODE or (
        mode == RoleSeparationMode.DOER_CHECKER and work_kind == WorkKind.DISPUTE_REVIEW
    ):
        blocked |= (
            bool(roles)
            or sponsor in target_actors
            or sponsor == opened_by
            or (sponsor == created_by and not evidence)
        )
    elif mode == RoleSeparationMode.DOER_CHECKER:
        if evidence:
            blocked |= bool(roles & {GateType.SEMANTIC, GateType.ACCEPTANCE})
        else:
            blocked |= (
                sponsor == created_by
                or sponsor == opened_by
                or GateType.EVIDENCE in roles
            )
    if work_kind == WorkKind.SEMANTIC_AUDIT and direction.config.shadow_overlap_rate:
        blocked |= sponsor == created_by or any(
            a.gate == GateType.SEMANTIC
            and a.attempt_epoch == attempt_epoch
            and a.pinned_tx_id == pinned_tx_id
            and (a.sponsor_actor_id or a.actor_id) == sponsor
            for a in prior_attestations
        )
    if work_kind == WorkKind.ACCEPTANCE_REVIEW and any(
        a.gate == GateType.ACCEPTANCE
        and a.attempt_epoch == attempt_epoch
        and a.pinned_tx_id == pinned_tx_id
        and (a.sponsor_actor_id or a.actor_id) == sponsor
        for a in prior_attestations
    ):
        blocked = True
    if blocked:
        return Code.SELF_ATTESTATION_FORBIDDEN, "Work requires an independent sponsor"
    if work_kind is WorkKind.EVIDENCE_RUN:
        for att in prior_attestations:
            if (
                att.gate == GateType.EVIDENCE
                and (attempt_epoch is None or att.attempt_epoch == attempt_epoch)
                and (pinned_tx_id is None or att.pinned_tx_id == pinned_tx_id)
                and (att.sponsor_actor_id or att.actor_id) == sponsor
            ):
                return (
                    Code.SELF_ATTESTATION_FORBIDDEN,
                    "Duplicate evidence contributor",
                )
    elif work_kind in (WorkKind.ACCEPTANCE_REVIEW, WorkKind.ATTRIBUTION_REVIEW):
        if not direction.config.allow_self_attestation and any(
            att.gate == GateType.EVIDENCE
            and (att.sponsor_actor_id or att.actor_id) == sponsor
            for att in prior_attestations
        ):
            return (
                Code.SELF_ATTESTATION_FORBIDDEN,
                "Evidence contributors cannot review their own evidence",
            )
    return None


RECORDED_FRICTION_STATUS_CODES: frozenset[int] = frozenset({400, 403, 409, 413, 429})
_BEARER_PATTERN = re.compile(r"(?i)\bbearer\s+\S+")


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
    role_separation_mode: RoleSeparationMode = RoleSeparationMode.NONE
    proposer_can_evidence: bool | None = None
    required_acceptance_count: int = 1
    credit_settlement_mode: str = "ON_TERMINAL"
    rejected_unseal_delay_sec: float = 0
    blind_redacted_pointers: tuple[str, ...] = ()
    blind_review_leases: bool = False
    deterministic_verifier: str | None = None
    shadow_overlap_rate: float = 0
    scheduling_policies: Mapping[str, str] = field(default_factory=dict)
    capability_tags: tuple[str, ...] = ()
    require_worker_checkin: bool = False
    dealt_hand_size: int = 3
    dealt_hand_ttl_sec: float = 300
    shortlist_interval_sec: float = 30
    max_in_flight_per_sponsor: int = 20
    acceptance_finality_delay_sec: float = 0
    indexed_summary_pointers: tuple[str, ...] = ()
    scope_rubric: str = ""

    def __post_init__(self) -> None:
        if (
            self.required_acceptance_count not in (1, 2)
            or self.credit_settlement_mode not in ("ON_TERMINAL", "TIMER_WITH_CLAWBACK")
            or self.rejected_unseal_delay_sec < 0
        ):
            raise ValueError("Invalid Direction policy")
        if self.deterministic_verifier is not None and (
            not isinstance(self.deterministic_verifier, str)
            or not self.deterministic_verifier.strip()
        ):
            raise ValueError("Invalid deterministic_verifier")
        for name in ("indexed_summary_pointers", "capability_tags"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        mode = RoleSeparationMode(self.role_separation_mode)
        object.__setattr__(self, "role_separation_mode", mode)
        object.__setattr__(
            self, "blind_redacted_pointers", tuple(self.blind_redacted_pointers)
        )
        if self.proposer_can_evidence is None:
            object.__setattr__(
                self, "proposer_can_evidence", mode == RoleSeparationMode.NONE
            )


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
    acceptance_finality_delay_sec: float | None = None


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
        _summaries(cfg.indexed_summary_pointers, None)
        if not 0 <= cfg.shadow_overlap_rate <= 1 or not (
            0 <= cfg.acceptance_finality_delay_sec < math.inf
            and 0 < cfg.shortlist_interval_sec < math.inf
            and 0 < cfg.dealt_hand_ttl_sec < math.inf
        ):
            _fail(Code.INVALID_POLICY, "Invalid scheduling or finality setting")
        for name in (
            "max_concurrent_leases",
            "required_evidence_count",
            "max_in_flight_per_sponsor",
            "dealt_hand_size",
        ):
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
    distinct_challenger_count: int = 0
    oldest_dispute_age_sec: float | None = None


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
class RepinRequest:
    repin_id: str
    direction_id: str
    node_id: str
    parent_node_id: str
    old_parent_tx_id: str
    new_parent_tx_id: str
    child_head_tx_id: str
    requested_by: str
    rationale: str
    created_at: float
    expires_at: float
    status: RepinStatus = RepinStatus.OPEN
    resolved_at: float | None = None
    resolved_by: str | None = None
    resolution_tx_id: str | None = None
    reason_code: str | None = None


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
    opaque_work_id: str | None = None
    slot_idx: int = 0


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
    sponsor_actor_id: str | None = None
    slot_idx: int = 0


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
class ExternalRefSummary:
    """Indexed canonical external reference summary for directory listing."""

    canonical_uri: str
    node_count: int
    direction_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LeaseSummary:
    """Read-only lease summary (`claim_token` is permanently omitted)."""

    lease_id: str
    work_kind: WorkKind
    direction_id: str
    node_id: str
    dispute_id: str | None
    pinned_tx_id: str
    actor_id: str
    worker_id: str
    claimed_at: float
    lease_until: float
    stage_deadline: float | None
    invalidated_at: float | None
    completed: bool
    status: LeaseStatus


@dataclass(frozen=True, slots=True)
class DirectionEventRecord:
    """Append-only audit record persisted in `direction_events`."""

    id: int
    direction_id: str
    seq: int
    kind: DirectionEventKind
    actor_id: str
    timestamp: float
    data: JsonObject = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FrictionEvent:
    """Bounded in-memory friction telemetry entry (never 401 or Bearer tokens)."""

    id: str
    timestamp: float
    kind: FrictionKind
    actor_id: str
    method: str
    path: str
    status_code: int
    error_code: str | None
    message: str
    direction_id: str | None = None
    node_id: str | None = None
    lease_id: str | None = None
    retry_after_sec: float | None = None

    def to_dict(self) -> JsonObject:
        """Serialize to a wire dict matching `FRICTION_EVENT_SCHEMA`."""
        data: JsonObject = {
            "id": self.id,
            "timestamp": self.timestamp,
            "kind": self.kind.value,
            "actor_id": self.actor_id,
            "method": self.method,
            "path": self.path,
            "status_code": self.status_code,
            "error_code": self.error_code,
            "message": self.message,
            "direction_id": self.direction_id,
            "node_id": self.node_id,
            "lease_id": self.lease_id,
        }
        if self.retry_after_sec is not None:
            data["retry_after_sec"] = self.retry_after_sec
        return data


@dataclass(frozen=True, slots=True)
class ActivityItem:
    """Unified chronological activity entry across all 6 observability sources."""

    id: str
    timestamp: float
    kind: ActivityKind
    actor_id: str | None
    direction_id: str | None
    node_id: str | None
    lease_id: str | None
    dispute_id: str | None
    summary: str
    details: JsonObject = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ActorSummary:
    """Per-actor activity counts for `GET /api/v1/actors`."""

    actor_id: str
    event_count: int
    lease_count: int
    attestation_count: int
    dispute_count: int
    friction_count: int
    last_seen_at: float | None


@dataclass(frozen=True, slots=True)
class BroadcastEvent:
    """Single fan-out SSE event (`event: domain` or `event: friction`)."""

    event: str
    data: JsonObject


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
    summaries: Mapping[str, str] = field(default_factory=dict)
    disputable_tx_ids: tuple[str, ...] = ()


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
    repin: RepinRequest | None = None
    attribution_review: AttributionReviewRecord | None = None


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

    def checkin_atomic(
        self,
        sponsor: str,
        runners: Sequence[str],
        tags: Sequence[str],
        slots: int,
        ttl: float,
        now: float,
    ) -> None:
        """Replace a sponsor's worker heartbeat."""
        ...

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
        eligible_sponsors: Mapping[str, frozenset[str] | None] | None = None,
        profiles: Mapping[str, frozenset[str]] | None = None,
        target_node_id: str | None = None,
        opaque_work_id: str | None = None,
        discovery: str | None = None,
        previews: list[JsonObject] | None = None,
    ) -> tuple[LeaseRecord, NodeView, DisputeRecord | RepinRequest | None] | None:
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

    # -- Observability & Audit (v0.1.1 additive) -----------------------------------

    def list_direction_events(
        self, direction_id: str
    ) -> tuple[DirectionEventRecord, ...]:
        """Return append-only audit records for `direction_id` ordered by `seq`."""
        ...

    def list_external_refs_index(
        self,
        *,
        direction_id: str | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[ExternalRefSummary]:
        """List indexed canonical external URIs with citing counts and Directions."""
        ...

    def get_lease_summary(
        self,
        lease_id: str,
        *,
        now: float,
    ) -> LeaseSummary | None:
        """Return a redacted lease summary (`claim_token` omitted), or `None`."""
        ...

    def list_leases(
        self,
        *,
        direction_id: str | None = None,
        work_kind: WorkKind | None = None,
        actor_id: str | None = None,
        status: LeaseStatus | None = None,
        now: float,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[LeaseSummary]:
        """List redacted lease summaries (`claim_token` permanently omitted)."""
        ...

    def list_activity(
        self,
        *,
        direction_id: str | None = None,
        actor_id: str | None = None,
        kinds: Sequence[ActivityKind] | None = None,
        since: float | None = None,
        order: MetricOrder = MetricOrder.DESC,
        now: float,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        friction_entries: Sequence[FrictionEvent] = (),
    ) -> CursorPage[ActivityItem]:
        """Return unified chronological activity feed with stable keyset pagination."""
        ...

    def list_actors(
        self,
        *,
        direction_id: str | None = None,
        friction_entries: Sequence[FrictionEvent] = (),
    ) -> tuple[ActorSummary, ...]:
        """Aggregate per-actor activity counts across DB tables and friction."""
        ...

    def list_admin_direction_ids(self, actor_id: str) -> tuple[str, ...]:
        """Return sorted Direction IDs where `actor_id` has stored admin ownership."""
        ...


# -- Reference adapters


def _fail(code: Code, message: str, status_code: int | None = None) -> Never:
    from .handlers import ServiceError

    raise ServiceError(code=code, message=message, status_code=status_code)


def _summaries(pointers: Sequence[str], document: JsonValue) -> dict[str, str]:
    """Validate each present scalar before storing its source document."""
    result = {}
    for pointer in pointers:
        try:
            found, value = resolve_json_pointer(document, pointer)
        except CoreError:
            _fail(Code.SCHEMA_VALIDATION_FAILED, "Invalid summary pointer")
        if not found:
            continue
        if isinstance(value, (dict, list)):
            _fail(Code.SCHEMA_VALIDATION_FAILED, "Summary values must be scalar")
        text = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
        if len(text) > 128:
            _fail(Code.SCHEMA_VALIDATION_FAILED, "Summary exceeds 128 characters")
        result[pointer] = text
    return result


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


def _scrub_bearer(text: str) -> str:
    """Redact any accidental `Bearer <token>` values before storing telemetry."""
    return _BEARER_PATTERN.sub("Bearer [REDACTED]", text)


class FrictionRingBuffer:
    """Thread-safe bounded in-memory ring buffer for swarm friction telemetry."""

    def __init__(self, *, maxlen: int = 500) -> None:
        if maxlen < 1:
            raise ValueError("maxlen must be positive")
        self._lock = threading.Lock()
        self._entries: deque[FrictionEvent] = deque(maxlen=maxlen)

    @property
    def maxlen(self) -> int:
        """Return the configured maximum capacity of the ring buffer."""
        return self._entries.maxlen or 0

    def record(self, entry: FrictionEvent) -> FrictionEvent | None:
        """Append a friction entry if eligible (never records HTTP 401)."""
        if (
            entry.kind == FrictionKind.HTTP_ERROR
            and entry.status_code not in RECORDED_FRICTION_STATUS_CODES
            and not (entry.path == "/mcp" and entry.status_code == 404)
        ):
            return None
        sanitized = FrictionEvent(
            id=entry.id,
            timestamp=entry.timestamp,
            kind=entry.kind,
            actor_id=entry.actor_id or "anonymous",
            method=entry.method,
            path=_scrub_bearer(entry.path),
            status_code=entry.status_code,
            error_code=entry.error_code,
            message=_scrub_bearer(entry.message),
            direction_id=entry.direction_id,
            node_id=entry.node_id,
            lease_id=entry.lease_id,
            retry_after_sec=entry.retry_after_sec,
        )
        with self._lock:
            self._entries.append(sanitized)
        return sanitized

    def snapshot(self) -> tuple[FrictionEvent, ...]:
        """Return a thread-safe chronological snapshot of retained entries."""
        with self._lock:
            return tuple(self._entries)


class BroadcasterEventSink:
    """Thread-safe fan-out `EventSink` with bounded per-subscriber queues.

    Slow or stalled SSE readers never block post-commit publication: when a
    subscriber's queue is full, the oldest unread event is evicted without
    blocking the publisher.
    """

    def __init__(self, *, max_queue_size: int = 256) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be positive")
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._subscribers: dict[int, queue.Queue[BroadcastEvent]] = {}

    def subscribe(self) -> queue.Queue[BroadcastEvent]:
        """Register and return a bounded queue for a new SSE subscriber."""
        subscriber: queue.Queue[BroadcastEvent] = queue.Queue(
            maxsize=self._max_queue_size
        )
        with self._lock:
            self._subscribers[id(subscriber)] = subscriber
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[BroadcastEvent]) -> None:
        """Unregister a subscriber queue on SSE disconnect."""
        with self._lock:
            self._subscribers.pop(id(subscriber), None)

    @property
    def subscriber_count(self) -> int:
        """Return the number of currently active subscribers."""
        with self._lock:
            return len(self._subscribers)

    def _broadcast(self, item: BroadcastEvent) -> None:
        with self._lock:
            queues = tuple(self._subscribers.values())
        for subscriber in queues:
            try:
                subscriber.put_nowait(item)
            except queue.Full:
                try:
                    subscriber.get_nowait()
                except queue.Empty:
                    pass
                try:
                    subscriber.put_nowait(item)
                except queue.Full:
                    pass

    def publish(self, notification: DomainNotification) -> None:
        """Fan out a post-commit `DomainNotification` as SSE `event: domain`."""
        self._broadcast(
            BroadcastEvent(
                event="domain",
                data={
                    "event_type": notification.event_type,
                    "timestamp": notification.timestamp,
                    "direction_id": notification.direction_id,
                    "node_id": notification.node_id,
                    "tx_ids": list(notification.tx_ids),
                    "payload": dict(notification.payload),
                },
            )
        )

    def publish_friction(self, entry: FrictionEvent) -> None:
        """Fan out a `FrictionEvent` as SSE `event: friction`."""
        self._broadcast(
            BroadcastEvent(
                event="friction",
                data=entry.to_dict(),
            )
        )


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


@dataclass(slots=True)
class UploadStage:
    """The beta transaction owns the staged links until SQLite commits."""

    folder: Path
    after_commit: Callable[[], None] | None = None


upload_stage: ContextVar[UploadStage | None] = ContextVar("upload_stage", default=None)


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
        stage = upload_stage.get()
        with (
            nullcontext(stage.folder)
            if stage is not None
            else tempfile.TemporaryDirectory(dir=self._blob_root)
        ) as folder:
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
            metadata = Path(folder) / (f"{sha}.json" if stage else "metadata")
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
                            Code.ARTIFACT_METADATA_CONFLICT,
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
    if tag == "OperationalConfig" and "strict_role_separation" in body:
        body["role_separation_mode"] = (
            "STRICT_NODE" if body.pop("strict_role_separation") else "NONE"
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


def _to_json(value: object) -> JsonValue:
    """Convert dataclasses, enums, and tuples into plain JSON values."""
    if isinstance(value, StrEnum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_json(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, frozenset)):
        return [_to_json(v) for v in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _config_snapshot(d: DirectionRecord) -> JsonObject:
    """Serialize mutable operational config fields for audit diffing."""
    cfg = d.config
    return {
        "stage_ttls": {
            "proposal_sec": cfg.stage_ttls.proposal_sec,
            "verified_sec": cfg.stage_ttls.verified_sec,
            "evidenced_sec": cfg.stage_ttls.evidenced_sec,
        },
        "appeal_cooldown_sec": cfg.appeal_cooldown_sec,
        "acceptance_finality_delay_sec": cfg.acceptance_finality_delay_sec,
        "dispute_ttl": cfg.dispute_ttl,
        "max_voids_per_node": cfg.max_voids_per_node,
        "max_concurrent_leases": cfg.max_concurrent_leases,
        "max_lease_ttl": cfg.max_lease_ttl,
        "description": d.description,
        "metadata": _to_json(cfg.metadata),
    }


@dataclass(slots=True)
class _ActorCounts:
    event_count: int = 0
    lease_count: int = 0
    attestation_count: int = 0
    dispute_count: int = 0
    friction_count: int = 0
    last_seen_at: float | None = None

    def see(self, ts: float) -> None:
        if self.last_seen_at is None or ts > self.last_seen_at:
            self.last_seen_at = ts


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


class SqliteStateStore(GraphQueries, SqliteReputation):
    """v0.1 SQLite WAL `StateStore` with transactional `IdempotencyStore`."""

    def __init__(self, db_path: str) -> None:
        self.beta_storage: BetaStorage | None = None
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
        CREATE TABLE IF NOT EXISTS acceptance_finality(
          tx TEXT PRIMARY KEY REFERENCES events(tx), delay REAL NOT NULL,
          eligible_at REAL NOT NULL);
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
        CREATE TABLE IF NOT EXISTS direction_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          direction_id TEXT NOT NULL REFERENCES directions(id),
          seq INTEGER NOT NULL,
          kind TEXT NOT NULL,
          actor_id TEXT NOT NULL,
          timestamp REAL NOT NULL,
          data TEXT NOT NULL,
          UNIQUE(direction_id,seq));
        CREATE INDEX IF NOT EXISTS by_direction_events_dir
          ON direction_events(direction_id,seq);
        CREATE INDEX IF NOT EXISTS by_direction_events_ts
          ON direction_events(timestamp,id);
        CREATE TABLE IF NOT EXISTS repin_requests(
          id TEXT PRIMARY KEY, node TEXT NOT NULL REFERENCES nodes(id),
          parent TEXT NOT NULL REFERENCES nodes(id), status TEXT NOT NULL,
          expires REAL NOT NULL, data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS repin_by_node ON repin_requests(node,status,expires);
        CREATE INDEX IF NOT EXISTS repin_by_parent
          ON repin_requests(parent,status,expires);
        CREATE TABLE IF NOT EXISTS work_assignments(
          item_id TEXT, work_kind TEXT, slot_idx INTEGER, assigned_sponsor_id TEXT,
          opaque_work_id TEXT UNIQUE NOT NULL, assigned_at REAL NOT NULL,
          expires_at REAL NOT NULL, status TEXT NOT NULL,
          PRIMARY KEY(item_id,work_kind,slot_idx));
        CREATE TABLE IF NOT EXISTS shadow_seed(
          id INTEGER PRIMARY KEY, seed BLOB NOT NULL);
        INSERT OR IGNORE INTO shadow_seed VALUES(1, randomblob(32));
        CREATE TABLE IF NOT EXISTS canary_items(
          node_id TEXT PRIMARY KEY REFERENCES nodes(id), expected_verdict TEXT NOT NULL,
          active INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS work_progress_metrics(
          item_id TEXT NOT NULL, work_kind TEXT NOT NULL, head_tx_id TEXT NOT NULL,
          first_assigned_at REAL NOT NULL,
          PRIMARY KEY(item_id,work_kind,head_tx_id));
        CREATE TABLE IF NOT EXISTS sponsor_release_streaks(
          sponsor TEXT PRIMARY KEY, count INTEGER NOT NULL,
          last_release_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS item_reclaim_exclusions(
          item_id TEXT NOT NULL, work_kind TEXT NOT NULL, sponsor TEXT NOT NULL,
          head_tx_id TEXT NOT NULL, expires_at REAL NOT NULL,
          PRIMARY KEY(item_id,work_kind,sponsor));
        """)
        self._db.executescript(REPUTATION_SCHEMA)
        self._db.executescript(ROUTING_SCHEMA)
        self.scheduler_config: AssignmentSchedulerConfig | None = None
        self._auth_policy: object | None = None
        self._clock: Clock | None = None
        self._last_now: float | None = None

    @contextmanager
    def transaction(
        self, *, write: bool = True, activity_only: bool = False
    ) -> Iterator[None]:
        """Serialize use of this connection. Nested methods share the outer SQL tx."""
        with self._lock:
            if self._db.in_transaction:
                yield
                return
            storage = self.beta_storage
            if storage is not None and write and not activity_only:
                storage.bound_database()
            changes = self._db.total_changes
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield
                if storage is not None and self._db.total_changes != changes:
                    from .handlers import ServiceError

                    try:
                        storage.before_commit()
                    except ServiceError:
                        # Login timestamps are optional when space is scarce.
                        if not activity_only:
                            raise
                        self._db.rollback()
                        return
                self._db.commit()
            except sqlite3.Error as exc:
                self._db.rollback()
                if (
                    storage
                    and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
                ):
                    from .beta_storage import full

                    full()
                raise
            except BaseException:
                self._db.rollback()
                raise

    @_read
    def beta_storage_usage(self, actor_id: str | None = None) -> int:
        """Count unique artifact bytes globally or once per uploading participant."""
        if actor_id is None:
            return int(
                self._db.execute(
                    "SELECT coalesce(sum(json_extract(data,'$[1].size_bytes')),0) "
                    "FROM blobs"
                ).fetchone()[0]
            )
        if (
            self.beta_storage is None
            and not self._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='beta_uploads'"
            ).fetchone()
        ):
            return 0
        return int(
            self._db.execute(
                "SELECT coalesce(sum(size),0) FROM beta_uploads WHERE actor=?",
                (actor_id,),
            ).fetchone()[0]
        )

    @_read
    def beta_stream_active(self, actor: Actor, now: float) -> bool:
        """Recheck the authenticated selector without touching last_used_at."""
        return (
            self._db.execute(
                """SELECT 1 FROM api_tokens t JOIN users u ON t.actor_id=u.actor_id
               WHERE t.token_id=? AND t.actor_id=? AND u.disabled_at IS NULL
                 AND t.revoked_at IS NULL
                 AND (t.expires_at IS NULL OR t.expires_at>?)""",
                (actor.token_id, actor.actor_id, now),
            ).fetchone()
            is not None
        )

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

    def _record_direction_event(
        self,
        *,
        direction_id: str,
        kind: DirectionEventKind,
        actor_id: str,
        timestamp: float,
        data: JsonObject,
    ) -> None:
        (next_seq,) = self._db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM direction_events "
            "WHERE direction_id=?",
            (direction_id,),
        ).fetchone()
        self._db.execute(
            "INSERT INTO direction_events"
            "(direction_id,seq,kind,actor_id,timestamp,data) VALUES(?,?,?,?,?,?)",
            (
                direction_id,
                next_seq,
                kind.value,
                actor_id,
                timestamp,
                json.dumps(
                    data, ensure_ascii=True, allow_nan=False, separators=(",", ":")
                ),
            ),
        )

    @property
    def idempotency(self) -> IdempotencyStore:
        """Return the SQLite transactional `IdempotencyStore`."""
        return self

    @contextmanager
    def read_visibility(
        self, actor: Actor, now: float, *, write: bool = False
    ) -> Iterator[Visibility]:
        """Apply access checks before pagination, graph traversal and aggregation."""
        with self.transaction(write=write):
            hidden = {
                row[0] for row in self._db.execute("SELECT node_id FROM canary_items")
            }
            owned = set()
            admin_directions = set()
            for did, raw in self._db.execute("SELECT id,data FROM directions"):
                if actor.is_admin_for(did):
                    admin_directions.add(did)
                    continue
                cfg = _load(raw).config
                if not (cfg.blind_review_leases or cfg.rejected_unseal_delay_sec):
                    continue
                for nid, raw_node in self._db.execute(
                    """SELECT id,projection FROM nodes WHERE direction=?
                       AND ((deadline IS NOT NULL AND deadline>?) OR
                            (stage='REJECTED' AND ?>0))""",
                    (did, now, cfg.rejected_unseal_delay_sec),
                ):
                    node = _load(raw_node)
                    if is_private(node, cfg, now):
                        owner = (
                            actor.is_authenticated
                            and actor.effective_actor_id
                            == node.active_chain[0].actor_id
                        )
                        (owned if owner else hidden).add(nid)
            private_disputes = set()
            for (raw,) in self._db.execute(
                """SELECT d.data FROM disputes d JOIN nodes n ON n.id=d.node
                    WHERE d.status='OPEN' AND d.expires>?
                    AND (n.deadline IS NULL OR n.deadline>?)""",
                (now, now),
            ):
                dispute = _load(raw)
                if (
                    not actor.is_admin_for(dispute.direction_id)
                    and actor.effective_actor_id != dispute.opened_by
                ):
                    private_disputes.add(dispute.dispute_id)
            private_leases = (
                {
                    lid
                    for lid, nid in self._db.execute("SELECT id,node FROM leases")
                    if nid in hidden or nid in owned
                }
                if hidden or owned
                else set()
            )
            # Secondary audit slots remain private even after stage resolution.
            private_leases.update(
                lid
                for lid, did in self._db.execute(
                    """SELECT l.id,n.direction FROM leases l JOIN nodes n ON l.node=n.id
                       WHERE l.kind=? AND json_extract(l.data,'$[1].slot_idx')>0""",
                    (WorkKind.SEMANTIC_AUDIT,),
                )
                if did not in admin_directions
            )
            access = Visibility(
                frozenset(hidden),
                frozenset(owned),
                frozenset(private_disputes),
                frozenset(private_leases),
                frozenset(admin_directions),
            )
            token = reader.set(access)
            try:
                yield access
            finally:
                reader.reset(token)

    def _projections(
        self,
        now: float,
        direction_id: str | None = None,
        *,
        include_canaries: bool = False,
    ) -> dict[str, ProjectedNode]:
        # Materialized on every append by replaying the immutable log. Expiry
        # alone depends on the read timestamp and must never write an event.
        sql = "SELECT id,projection FROM nodes"
        predicates = []
        args = ()
        if direction_id is not None:
            predicates.append("direction=?")
            args = (direction_id,)
        if not include_canaries:
            predicates.append("id NOT IN (SELECT node_id FROM canary_items)")
        if predicates:
            sql += " WHERE " + " AND ".join(predicates)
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
        attestations = tuple(
            att for (raw,) in att_rows if (att := _load(raw)).gate == GateType.EVIDENCE
        )
        open_disputes = []
        if node.effective_stage != NodeStage.EXPIRED:
            open_disputes = [
                _load(data)
                for (data,) in self._db.execute(
                    "SELECT data FROM disputes WHERE node=? AND status='OPEN' "
                    "AND expires>? ORDER BY rowid",
                    (nid, now),
                )
            ]
        active_count = sum(
            kind != WorkKind.SEMANTIC_AUDIT or _load(data).slot_idx == 0
            for kind, data in self._db.execute(
                "SELECT kind,data FROM leases WHERE item=? AND completed=0 AND "
                "invalidated IS NULL AND until>?",
                (nid, now),
            )
        )
        edges = tuple(
            edge
            for (data,) in self._db.execute(
                "SELECT data FROM edges WHERE source=? ORDER BY rowid", (nid,)
            )
            if (edge := _load(data)).source_tx_id in node.active_tx_ids
            and edge.target_node_id not in reader.get().hidden
        )
        refs = tuple(
            uri
            for (uri,) in self._db.execute(
                "SELECT uri FROM external_refs WHERE node=? ORDER BY rowid", (nid,)
            )
        )
        payload = self._one("SELECT payload FROM nodes WHERE id=?", nid)
        pointers = d.config.indexed_summary_pointers
        summaries = _summaries(pointers, payload)
        if evidence and pointers:
            # Publish only committed evidence, in submission order.
            for attestation in attestations:
                summaries.update(
                    _summaries(pointers, attestation.payload["evidence_payload"])
                )
        return NodeView(
            projected=node,
            summaries=summaries,
            taint=compute_taint(nid, nodes),
            disputes=DisputeSummary(
                len(open_disputes),
                tuple(dict.fromkeys(r.target_tx_id for r in open_disputes)),
                len({r.opened_by for r in open_disputes}),
                max((now - r.opened_at for r in open_disputes), default=None),
            ),
            active_lease_count=active_count,
            max_concurrent_leases=d.config.max_concurrent_leases,
            payload=payload,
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
        self,
        now: float,
        direction_id: str | None = None,
        *,
        include_canaries: bool = False,
    ) -> dict[str, NodeView]:
        projections = self._projections(
            now, direction_id, include_canaries=include_canaries
        )
        directions = {
            d: self._direction(d)
            for d in {p.direction_id for p in projections.values()}
        }
        return {
            nid: self._view(node, projections, directions[node.direction_id], now)
            for nid, node in projections.items()
            if nid not in reader.get().hidden
        }

    def _node(self, node_id: str, now: float) -> NodeView:
        node = self.get_node(node_id, now=now)
        if node is None:
            _fail(Code.NOT_FOUND, "Unknown node")
        return node

    def _check_capacity(
        self,
        direction: DirectionRecord,
        sponsor: str,
        now: float,
        nodes: Mapping[str, ProjectedNode],
    ) -> None:
        active = recent = 0
        for node in nodes.values():
            created = node.active_chain[0]
            if (
                node.direction_id != direction.direction_id
                or created.actor_id != sponsor
            ):
                continue
            active += node.effective_stage in ACTIVE_STAGES
            recent += created.timestamp > now - 60
        if active >= direction.config.max_in_flight_per_sponsor:
            _fail(Code.RATE_LIMITED, "Too many in-flight nodes for this sponsor")
        if recent >= 20:
            _fail(Code.RATE_LIMITED, "Submission limit reached for this sponsor")

    def _cooling(self, tx: str, now: float) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM acceptance_finality WHERE tx=? AND eligible_at>?",
                (tx, now),
            ).fetchone()
            is not None
        )

    def _require_final(self, tx: str, now: float) -> None:
        from .handlers import ServiceError

        if self._cooling(tx, now):
            raise ServiceError(
                code=Code.PARENT_NOT_ACCEPTED,
                message="Parent acceptance is cooling off",
                details={"reason": "COOLING_OFF"},
            )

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
        self._record_direction_event(
            direction_id=direction.direction_id,
            kind=DirectionEventKind.CREATED,
            actor_id=direction.created_by,
            timestamp=direction.created_at,
            data={
                "title": direction.title,
                "status": direction.status.value,
                "runner_type": direction.execution_profile.runner_type,
            },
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
        updated = self._update_direction(
            replace(d, status=target_status, updated_at=now)
        )
        event_kind = {
            DirectionStatus.ACTIVE: DirectionEventKind.APPROVED,
            DirectionStatus.DENIED: DirectionEventKind.DENIED,
            DirectionStatus.ARCHIVED: DirectionEventKind.ARCHIVED,
        }[target_status]
        self._record_direction_event(
            direction_id=direction_id,
            kind=event_kind,
            actor_id=actor_id,
            timestamp=now,
            data={
                "from_status": d.status.value,
                "to_status": target_status.value,
                "reason": reason,
            },
        )
        return updated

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
        patched_keys = list(updates.keys())
        description = updates.pop("description", d.description)
        config = replace(d.config, **updates)
        updated = replace(d, config=config, description=description, updated_at=now)
        updated.validate_config()
        if config.max_voids_per_node < d.config.max_voids_per_node:
            for node in self._projections(now, direction_id).values():
                if node.total_voids >= config.max_voids_per_node:
                    self._supersede(node, now, exhausted=True)
        before_all = _config_snapshot(d)
        after_all = _config_snapshot(updated)
        changed_fields = [k for k in patched_keys if before_all[k] != after_all[k]]
        before = {k: before_all[k] for k in patched_keys}
        after = {k: after_all[k] for k in patched_keys}
        diff: JsonObject = {
            k: {"before": before_all[k], "after": after_all[k]} for k in patched_keys
        }
        saved = self._update_direction(updated)
        self._record_direction_event(
            direction_id=direction_id,
            kind=DirectionEventKind.CONFIG_UPDATED,
            actor_id=actor_id,
            timestamp=now,
            data={
                "changed_fields": changed_fields,
                "before": before,
                "after": after,
                "diff": diff,
            },
        )
        return saved

    @_atomic
    def register_blob_metadata(self, metadata: BlobMetadata) -> BlobMetadata:
        prior = self.get_blob_metadata(metadata.sha256)
        if prior:
            if metadata.media_type != prior.media_type:
                _fail(Code.ARTIFACT_METADATA_CONFLICT, "Conflicting content type", 409)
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
        self._check_capacity(d, actor_id, now, nodes)
        _summaries(d.config.indexed_summary_pointers, payload)
        for pin in parents:
            self._require_final(pin.parent_tx_id, now)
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
        return (
            self._view(nodes[node_id], nodes, self._direction(row[0]), now)
            if node_id in nodes
            else None
        )

    @_read
    def get_node_events(self, node_id: str) -> tuple[NodeEvent, ...]:
        events = tuple(
            _load(data)
            for (data,) in self._db.execute(
                "SELECT data FROM events WHERE node=? "
                "AND node NOT IN (SELECT node_id FROM canary_items) ORDER BY seq",
                (node_id,),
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
            and not any(
                isinstance(event, StageAdvancedEvent)
                and event.to_stage == NodeStage.ACCEPTED
                and self._cooling(event.tx_id, now)
                for event in v.projected.active_chain
            )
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
                edge.source_node_id in reader.get().hidden
                or edge.target_node_id in reader.get().hidden
            ):
                continue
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
            if nid in reader.get().hidden:
                continue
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
        elif lease.work_kind == WorkKind.REPIN_REVIEW:
            repin = self._one(
                "SELECT data FROM repin_requests WHERE id=?", lease.item_id
            )
            if repin is None or repin.status != RepinStatus.OPEN:
                _fail(Code.STAGE_INVALIDATED, "Re-pin request closed")
        elif lease.work_kind == WorkKind.ATTRIBUTION_REVIEW:
            review = self._get_attribution_review_by_id(lease.item_id)
            if review is None or review.status != "OPEN" or now >= review.deadline:
                _fail(Code.STAGE_INVALIDATED, "Attribution review closed")
            p = self._node(lease.node_id, now).projected
            if review.rejection_tx_id not in p.active_tx_ids:
                _fail(Code.STAGE_INVALIDATED, "Rejection overturned")
        elif submit and self._canary(lease.node_id) is None:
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

    def _complete(self, lease_id: str, *, reset_streak: bool = False) -> None:
        if reset_streak:
            self._db.execute(
                "DELETE FROM sponsor_release_streaks "
                "WHERE sponsor=(SELECT actor FROM leases WHERE id=?)",
                (lease_id,),
            )
        self._db.execute("UPDATE leases SET completed=1 WHERE id=?", (lease_id,))
        self._db.execute(
            "UPDATE work_assignments SET status='COMPLETED' "
            "WHERE (item_id,work_kind,assigned_sponsor_id)="
            "(SELECT item,kind,actor FROM leases WHERE id=?)",
            (lease_id,),
        )

    def _record_first_assignment(
        self, item_id: str, work_kind: WorkKind, head_tx_id: str, now: float
    ) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO work_progress_metrics VALUES(?,?,?,?)",
            (item_id, work_kind.value, head_tx_id, now),
        )

    def _open_reputation_dispute_targets(self, now: float) -> set[str]:
        return {
            _load(data).target_tx_id
            for (data,) in self._db.execute(
                "SELECT data FROM disputes WHERE status='OPEN' AND expires>?",
                (now,),
            )
        }

    def _attestations_for_tx(
        self, node_id: str, tx_id: str
    ) -> tuple[StageAttestation, ...]:
        return tuple(
            _load(raw)
            for (raw,) in self._db.execute(
                "SELECT data FROM stage_attestations WHERE node=? AND tx=? "
                "ORDER BY rowid",
                (node_id, tx_id),
            )
        )

    def _review_eligibility(
        self,
        v: NodeView,
        direction: DirectionRecord,
        kind: WorkKind,
        work: DisputeRecord | RepinRequest | AttributionReviewRecord | None,
        now: float,
    ) -> Callable[[str], tuple[Code, str] | None]:
        """Load node history once for a draw, and reload it at submission."""
        nid = v.projected.node_id
        prior = tuple(
            _load(raw)
            for (raw,) in self._db.execute(
                "SELECT data FROM stage_attestations WHERE node=?", (nid,)
            )
        )
        if (
            direction.config.role_separation_mode == RoleSeparationMode.NONE
            and kind in (WorkKind.ACCEPTANCE_REVIEW, WorkKind.ATTRIBUTION_REVIEW)
        ):
            prior = v.evidence_attestations + tuple(
                a for a in prior if a.gate == GateType.ACCEPTANCE
            )
        overturned = frozenset(
            row[0]
            for row in self._db.execute(
                "SELECT sponsor FROM rollback_exclusions WHERE node=?", (nid,)
            )
        )
        target_actors = frozenset(
            _load(raw).opened_by
            for (raw,) in self._db.execute(
                "SELECT data FROM disputes WHERE node=?", (nid,)
            )
        )
        opened_by = work.opened_by if isinstance(work, DisputeRecord) else None
        excluded_sponsors = (
            frozenset(work.verdict_signers)
            if isinstance(work, AttributionReviewRecord)
            else frozenset()
        )
        if isinstance(work, RepinRequest):
            opened_by = work.requested_by
            parent = self._node(work.parent_node_id, now)
            approver = next(
                event.actor_id
                for event in parent.projected.active_chain
                if event.tx_id == work.new_parent_tx_id
            )
            target_actors |= {parent.created_by, approver} | {
                a.actor_id
                for a in self._attestations_for_tx(
                    work.parent_node_id, work.new_parent_tx_id
                )
            }

        def check(sponsor: str) -> tuple[Code, str] | None:
            return lease_actor_eligibility_error(
                work_kind=kind,
                actor_id=sponsor,
                direction=direction,
                prior_attestations=prior,
                attempt_epoch=v.attempt_epoch,
                pinned_tx_id=v.projected.head_tx_id,
                created_by=v.created_by,
                opened_by=opened_by,
                target_actors=target_actors,
                overturned=overturned,
                excluded_sponsors=excluded_sponsors,
            )

        return check

    def _open_attribution_reviews(
        self, now: float, direction_id: str
    ) -> Iterator[AttributionReviewRecord]:
        for row in self._db.execute(
            "SELECT review_id,direction_id,node_id,rejection_tx_id,attempt_epoch,"
            "status,created_at,deadline,resolved_at,resolved_by,"
            "verdict_signers_json,submission_json "
            "FROM attribution_reviews "
            "WHERE status='OPEN' AND deadline>? AND direction_id=? "
            "ORDER BY created_at ASC, review_id ASC",
            (now, direction_id),
        ):
            yield self._decode_attribution_row(row)

    def _sponsor_progress_counts(
        self,
        view: NodeView,
        direction: DirectionRecord,
        kind: WorkKind,
        work: DisputeRecord | RepinRequest | AttributionReviewRecord | None,
        now: float,
    ) -> tuple[int, int]:
        """Return `(eligible_sponsor_count, available_sponsor_count)` for an item."""
        eligible_sponsors = (
            self._auth_policy.lease_sponsors(kind)
            if self._auth_policy is not None
            and hasattr(self._auth_policy, "lease_sponsors")
            else None
        )
        all_sponsors = self._db.execute(
            "SELECT sponsor_actor_id, cooldown_until FROM actor_reputation"
        ).fetchall()
        if self.reputation_config is None and eligible_sponsors is not None:
            # The reference server can authenticate workers without a ledger.
            all_sponsors = [(sponsor, 0.0) for sponsor in eligible_sponsors]
        eligibility_error = self._review_eligibility(view, direction, kind, work, now)
        structural = [
            (str(sp), float(cd))
            for sp, cd in all_sponsors
            if (
                eligible_sponsors is None
                or (
                    str(sp) in eligible_sponsors
                    and (
                        eligible_sponsors[str(sp)] is None
                        or direction.direction_id in eligible_sponsors[str(sp)]
                    )
                )
            )
            and not eligibility_error(str(sp))
        ]
        if not structural:
            return 0, 0
        cfg = self.reputation_config
        minimum = cfg.minimum(kind) if cfg is not None else 0.0
        locked = self._locked_rep(now)
        if isinstance(work, AttributionReviewRecord):
            item_id = work.review_id
        elif isinstance(work, RepinRequest):
            item_id = work.repin_id
        elif isinstance(work, DisputeRecord):
            item_id = work.dispute_id
        else:
            item_id = view.projected.node_id
        if self._db.execute(
            "SELECT 1 FROM availability WHERE item=? AND kind=? AND ts>?",
            (item_id, kind, now),
        ).fetchone():
            return len(structural), 0
        if (
            not isinstance(work, (DisputeRecord, AttributionReviewRecord))
            and view.projected.cooldown_until is not None
            and view.projected.cooldown_until > now
        ):
            return len(structural), 0
        active_actors = {
            str(a)
            for (a,) in self._db.execute(
                "SELECT actor FROM leases WHERE item=? AND kind=? "
                "AND completed=0 AND invalidated IS NULL AND until>?",
                (item_id, kind, now),
            )
        }
        node_cache = {}
        held = self._open_reputation_dispute_targets(now)
        available = 0
        for sp, cd in structural:
            if cd > now or sp in active_actors:
                continue
            if cfg is not None:
                rep, _ = self._fold_actor(
                    sp, now, node_cache=node_cache, open_dispute_targets=held
                )
                if rep - locked.get(sp, 0.0) < minimum:
                    continue
            available += 1
        return len(structural), available

    @_atomic
    def checkin_atomic(
        self,
        sponsor: str,
        runners: Sequence[str],
        tags: Sequence[str],
        slots: int,
        ttl: float,
        now: float,
    ) -> None:
        Directory(self._db, now).checkin(sponsor, runners, tags, slots, ttl)

    def _free_slots(
        self, v: NodeView, d: DirectionRecord, kind: WorkKind, active: set[int]
    ) -> list[int]:
        """Submitted votes fill their slots until commit or rollback."""
        count = 1
        if kind == WorkKind.SEMANTIC_AUDIT:
            count += self._shadow_enabled(v, d)
        elif kind == WorkKind.ACCEPTANCE_REVIEW:
            count = d.config.required_acceptance_count
        elif kind == WorkKind.EVIDENCE_RUN:
            # This is the number of concurrent runners, independent of k.
            # The first k successful submissions finalize the evidence.
            # At most one more slot than the number of active runners needs
            # inspection to find an unused index, even with a large configured cap.
            if len(active) >= d.config.max_concurrent_leases:
                return []
            return [next(i for i in range(len(active) + 1) if i not in active)]
        if count == 2:
            submitted = {
                att.slot_idx
                for (raw,) in self._db.execute(
                    "SELECT data FROM stage_attestations WHERE node=? "
                    "AND epoch=? AND tx IS NULL",
                    (v.projected.node_id, v.attempt_epoch),
                )
                if (att := _load(raw)).pinned_tx_id == v.projected.head_tx_id
            }
            if len(submitted) == 2:
                count = 3
            active = active | submitted
        return [i for i in range(count) if i not in active]

    def _reserve_review(
        self,
        candidate: LeaseCandidate,
        scheduler: AssignedLeaseScheduler,
        eligible: Mapping[str, float],
        now: float,
        *,
        head_tx_id: str,
        actor_id: str,
        slot: int,
        interval: float,
    ) -> tuple[str, str] | None:
        key = (candidate.item_id, candidate.work_kind, slot)
        cooling = {
            row[0]
            for row in self._db.execute(
                "SELECT sponsor_actor_id FROM actor_reputation WHERE cooldown_until>?",
                (now,),
            )
        }
        available = {
            sponsor: rep for sponsor, rep in eligible.items() if sponsor not in cooling
        }
        if interval:
            self._record_first_assignment(
                candidate.item_id, candidate.work_kind, head_tx_id, now
            )
            start = self._db.execute(
                "SELECT first_assigned_at FROM work_progress_metrics WHERE item_id=? "
                "AND work_kind=? AND head_tx_id=?",
                (*key[:2], head_tx_id),
            ).fetchone()[0]
            width = min(3, 1 + int((now - start) / interval))
            ranked = dict(available)
            for _ in range(width):
                choice = scheduler.draw_sponsor(
                    f"{key[0]}:{slot}:{head_tx_id}", key[1], start, ranked
                )
                if choice is None:
                    break
                if choice == actor_id:
                    token = secrets.token_hex(16)
                    self._db.execute(
                        "INSERT OR REPLACE INTO work_assignments "
                        "VALUES(?,?,?,?,?,?,?,'ASSIGNED')",
                        (
                            *key,
                            actor_id,
                            token,
                            start,
                            now + scheduler.config.assignment_ttl_sec,
                        ),
                    )
                    return actor_id, token
                ranked.pop(choice)
            return None
        prior = self._db.execute(
            "SELECT assigned_sponsor_id,opaque_work_id,expires_at,status "
            "FROM work_assignments WHERE item_id=? AND work_kind=? AND slot_idx=?",
            key,
        ).fetchone()
        if (
            prior
            and prior[3] == "ASSIGNED"
            and prior[2] > now
            and prior[0] in available
        ):
            return prior[0], prior[1]
        if prior and prior[3] == "ASSIGNED" and prior[2] <= now:
            self._db.execute(
                "UPDATE actor_reputation SET cooldown_until=max(cooldown_until,?) "
                "WHERE sponsor_actor_id=?",
                (now + scheduler.config.idle_cooldown_sec, prior[0]),
            )
            available.pop(prior[0], None)
            self._db.execute(
                "UPDATE work_assignments SET status='EXPIRED' WHERE item_id=? "
                "AND work_kind=? AND slot_idx=?",
                key,
            )
        sponsor = scheduler.draw_sponsor(*key[:2], now, available)
        if sponsor is None:
            return None
        opaque = secrets.token_hex(16)
        self._db.execute(
            "INSERT OR REPLACE INTO work_assignments VALUES(?,?,?,?,?,?,?,'ASSIGNED')",
            (*key, sponsor, opaque, now, now + scheduler.config.assignment_ttl_sec),
        )
        self._record_first_assignment(
            candidate.item_id, candidate.work_kind, head_tx_id, now
        )
        return sponsor, opaque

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
        eligible_sponsors: Mapping[str, frozenset[str] | None] | None = None,
        profiles: Mapping[str, frozenset[str]] | None = None,
        target_node_id: str | None = None,
        opaque_work_id: str | None = None,
        discovery: str | None = None,
        previews: list[JsonObject] | None = None,
    ) -> tuple[LeaseRecord, NodeView, DisputeRecord | RepinRequest | None] | None:
        stage = {
            WorkKind.SEMANTIC_AUDIT: NodeStage.PROPOSAL,
            WorkKind.EVIDENCE_RUN: NodeStage.VERIFIED,
            WorkKind.ACCEPTANCE_REVIEW: NodeStage.EVIDENCED,
        }.get(work_kind)
        self._settle_reputation(now)
        cfg = self.reputation_config
        directory = Directory(self._db, now)
        slots: dict[str, list[int]] = {}
        heads: dict[str, str] = {}
        policies: dict[str, str] = {}
        default_assigned = (
            isinstance(scheduler, AssignedLeaseScheduler)
            and work_kind != WorkKind.EVIDENCE_RUN
        )
        if (
            cfg
            and self._db.execute(
                "SELECT 1 FROM actor_reputation WHERE sponsor_actor_id=? "
                "AND cooldown_until>?",
                (actor_id, now),
            ).fetchone()
        ):
            _fail(Code.RATE_LIMITED, "Sponsor cooldown active")
        locked = self._locked_rep(now)
        all_sponsors = (
            {
                str(row[0])
                for row in self._db.execute(
                    "SELECT sponsor_actor_id FROM actor_reputation"
                )
            }
            if cfg is not None
            else set()
        )
        reputations = (
            {
                sponsor: (rep - locked.get(sponsor, 0), created_at)
                for sponsor, rep, created_at in self._db.execute(
                    "SELECT sponsor_actor_id,rep,created_at FROM actor_reputation "
                    "WHERE cooldown_until<=?",
                    (now,),
                )
            }
            if cfg is not None
            else {}
        )
        records = {}
        pools = {}
        candidates = []
        directions = direction_ids or [
            row[0] for row in self._db.execute("SELECT id FROM directions")
        ]
        for direction_id in directions:
            d = self.get_direction(direction_id)
            if d is None:
                continue
            policy = d.config.scheduling_policies.get(
                work_kind,
                "OPEN_PICK" if work_kind == WorkKind.EVIDENCE_RUN else "BLIND_RANDOM",
            )
            policies[direction_id] = policy
            assigned = policy == "BLIND_RANDOM" and (
                default_assigned
                or work_kind in d.config.scheduling_policies
                or d.config.require_worker_checkin
            )
            if (
                (discovery and discovery != policy)
                or (policy == "BLIND_RANDOM" and (opaque_work_id or target_node_id))
                or (
                    target_node_id
                    and (policy != "OPEN_PICK" or work_kind != WorkKind.EVIDENCE_RUN)
                )
            ):
                _fail(
                    Code.SCHEMA_VALIDATION_FAILED,
                    "Unsupported selection for this policy",
                )
            if (
                not discovery
                and not opaque_work_id
                and (
                    policy == "DEALT_HAND"
                    or (policy == "OPEN_PICK" and work_kind != WorkKind.EVIDENCE_RUN)
                )
            ):
                if len(directions) == 1:
                    _fail(
                        Code.SCHEMA_VALIDATION_FAILED,
                        "Select an offered opaque_work_id",
                    )
                continue
            if runner_types and d.execution_profile.runner_type not in runner_types:
                continue
            available = directory.eligible(d, work_kind, profiles or {})
            views = self._nodes(now, direction_id, include_canaries=True)
            if work_kind == WorkKind.DISPUTE_REVIEW:
                work = [
                    (views[r.node_id], r)
                    for r in self._open_disputes(now, direction_id)
                ]
            elif work_kind == WorkKind.REPIN_REVIEW:
                work = [
                    (views[r.node_id], r) for r in self._open_repins(now, direction_id)
                ]
            elif work_kind == WorkKind.ATTRIBUTION_REVIEW:
                work = [
                    (views[r.node_id], r)
                    for r in self._open_attribution_reviews(now, direction_id)
                    if r.node_id in views
                    and r.rejection_tx_id in views[r.node_id].projected.active_tx_ids
                ]
            else:
                work = [
                    (v, None)
                    for v in (views.values() if assigned else reversed(views.values()))
                    if v.projected.effective_stage == stage
                ]
            for v, review in work:
                p = v.projected
                canary = self._canary(p.node_id)
                if canary and (
                    not d.config.blind_review_leases
                    or work_kind != WorkKind.SEMANTIC_AUDIT
                    or not canary[1]
                ):
                    continue
                if p.effective_stage == NodeStage.EXPIRED or (
                    review is None
                    and (
                        v.taint.tainted
                        or (exclude_disputed and v.disputes.open_count)
                        or p.cooldown_until is not None
                        and p.cooldown_until > now
                    )
                ):
                    continue
                if (
                    isinstance(review, RepinRequest)
                    and p.cooldown_until is not None
                    and p.cooldown_until > now
                ):
                    continue
                if isinstance(review, DisputeRecord):
                    item, deadline, created = (
                        review.dispute_id,
                        review.expires_at,
                        review.opened_at,
                    )
                elif isinstance(review, RepinRequest):
                    item, deadline, created = (
                        review.repin_id,
                        review.expires_at,
                        review.created_at,
                    )
                elif isinstance(review, AttributionReviewRecord):
                    item, deadline, created = (
                        review.review_id,
                        review.deadline,
                        review.created_at,
                    )
                else:
                    item, deadline, created = p.node_id, p.stage_deadline, v.created_at
                if self._db.execute(
                    "SELECT 1 FROM availability WHERE item=? AND kind=? AND ts>?",
                    (item, work_kind, now),
                ).fetchone():
                    continue
                if target_node_id and p.node_id != target_node_id:
                    continue
                active = {
                    actor: _load(raw).slot_idx
                    for actor, raw in self._db.execute(
                        "SELECT actor,data FROM leases WHERE item=? AND kind=? "
                        "AND completed=0 AND invalidated IS NULL AND until>?",
                        (item, work_kind, now),
                    )
                }
                slots[item] = self._free_slots(v, d, work_kind, set(active.values()))
                if actor_id in active or not slots[item]:
                    continue
                candidate = LeaseCandidate(
                    item,
                    p.node_id,
                    direction_id,
                    work_kind,
                    deadline,
                    created,
                    len(active),
                    v.disputes.open_count,
                )
                eligibility_error = self._review_eligibility(
                    v, d, work_kind, review, now
                )
                head_tx_id = (
                    review.target_tx_id
                    if isinstance(review, DisputeRecord)
                    else p.head_tx_id
                )
                reclaim_excluded = {
                    str(row[0])
                    for row in self._db.execute(
                        "SELECT sponsor FROM item_reclaim_exclusions "
                        "WHERE item_id=? AND work_kind=? AND head_tx_id=? "
                        "AND expires_at>?",
                        (item, work_kind.value, head_tx_id, now),
                    )
                }
                effective_reclaim_excluded: set[str] = set()
                if reclaim_excluded:
                    if cfg is not None:
                        members = [
                            s
                            for s in all_sponsors
                            if eligible_sponsors is None
                            or (
                                s in eligible_sponsors
                                and (
                                    eligible_sponsors[s] is None
                                    or direction_id in eligible_sponsors[s]
                                )
                            )
                        ]
                    elif eligible_sponsors is not None:
                        members = [
                            s
                            for s, dirs in eligible_sponsors.items()
                            if dirs is None or direction_id in dirs
                        ]
                    else:
                        members = []
                    structurally_eligible = {
                        s for s in members if not eligibility_error(s)
                    }
                    effective_reclaim_excluded = {
                        s for s in reclaim_excluded if bool(structurally_eligible - {s})
                    }
                if assigned and cfg is None:
                    pools[item] = {
                        sp: 1.0
                        for sp, dirs in (eligible_sponsors or {}).items()
                        if (dirs is None or direction_id in dirs)
                        and not eligibility_error(sp)
                        and sp not in active
                        and sp not in effective_reclaim_excluded
                        and (available is None or sp in available)
                    }
                if cfg is not None and (assigned or work_kind != WorkKind.EVIDENCE_RUN):
                    minimum = 0.0 if canary else cfg.minimum(work_kind)
                    pool = {
                        sponsor: rep
                        for sponsor, (rep, joined) in reputations.items()
                        if rep >= minimum
                        and sponsor not in active
                        and (available is None or sponsor in available)
                        and (not assigned or joined <= created)
                        and (
                            eligible_sponsors is None
                            or (
                                sponsor in eligible_sponsors
                                and (
                                    eligible_sponsors[sponsor] is None
                                    or direction_id in eligible_sponsors[sponsor]
                                )
                            )
                        )
                        and not eligibility_error(sponsor)
                        and sponsor not in effective_reclaim_excluded
                    }
                    if assigned:
                        if not pool:
                            continue
                        pools[item] = pool
                    elif actor_id not in pool and (
                        work_kind == WorkKind.REPIN_REVIEW or actor_id in reputations
                    ):
                        continue
                if not assigned and (
                    (available is not None and actor_id not in available)
                    or eligibility_error(actor_id)
                    or actor_id in effective_reclaim_excluded
                ):
                    continue
                heads[item] = head_tx_id
                candidates.append(candidate)
                records[item] = (v, review, d)
        if discovery or opaque_work_id:
            selected = []
            for did, policy in policies.items():
                d = self._direction(did)
                items = {
                    c.item_id: heads[c.item_id]
                    for c in candidates
                    if c.direction_id == did
                }
                offers = directory.offers(
                    actor_id, d, work_kind, policy, items, issue=bool(discovery)
                )
                for item, token in offers.items():
                    v = records[item][0]
                    if previews is not None:
                        preview = {
                            "opaque_work_id": token,
                            "payload": redact_payload(
                                v.payload, d.config.blind_redacted_pointers
                            ),
                        }
                        if policy == "OPEN_PICK" and work_kind == WorkKind.EVIDENCE_RUN:
                            preview["node_id"] = v.projected.node_id
                        previews.append(preview)
                    elif token == opaque_work_id:
                        selected.append(item)
            if discovery:
                return None
            candidates = [c for c in candidates if c.item_id in selected]
        if not candidates:
            return None
        owners = {v.projected.node_id: v.created_by for v, _, _ in records.values()}
        prior_actors = {
            v.projected.node_id: frozenset(
                [a.sponsor_actor_id or a.actor_id for a in v.evidence_attestations]
                + [
                    e.actor_id
                    for e in v.projected.active_chain
                    if isinstance(e, StageAdvancedEvent)
                ]
            )
            for v, _, _ in records.values()
        }
        context = LeaseClaimContext(
            actor_id, actor_id, work_kind, now, owners, prior_actors
        )
        opaque = opaque_work_id
        if pools:
            if not isinstance(scheduler, AssignedLeaseScheduler):
                scheduler = AssignedLeaseScheduler(
                    config=self.scheduler_config or AssignmentSchedulerConfig(),
                    rep_config=cfg or ReputationConfig(),
                    server_secret=self._db.execute(
                        "SELECT secret FROM assignment_secret"
                    ).fetchone()[0],
                )

            # Preserve FIFO within each sponsor's share while allowing other
            # sponsors' queues to move when a reservation is unclaimed.
            searched: set[tuple[str, str]] = set()
            while candidates:
                chosen = scheduler.select_candidate(candidates, context)
                if chosen is None:
                    return None
                owner = owners[chosen.node_id]
                item = chosen.item_id
                if item not in pools:
                    break
                d = records[item][2]
                pool = pools[item].copy()
                for slot in slots[item]:
                    reservation = self._reserve_review(
                        chosen,
                        scheduler,
                        pool,
                        now,
                        head_tx_id=heads[item],
                        actor_id=actor_id,
                        slot=slot,
                        interval=d.config.shortlist_interval_sec
                        if d.config.require_worker_checkin
                        else 0,
                    )
                    if reservation is None:
                        continue
                    if reservation[0] != actor_id:
                        pool.pop(reservation[0], None)
                        continue
                    slots[item] = [slot]
                    opaque = reservation[1]
                    self._db.execute(
                        "UPDATE work_assignments SET status='CLAIMED' "
                        "WHERE item_id=? AND work_kind=? AND slot_idx=?",
                        (item, work_kind, slot),
                    )
                    break
                if opaque:
                    break
                searched.add((owner, chosen.direction_id))
                candidates = [
                    c
                    for c in candidates
                    if (owners[c.node_id], c.direction_id) not in searched
                ]
            else:
                return None
        elif work_kind == WorkKind.EVIDENCE_RUN and isinstance(
            scheduler, AssignedLeaseScheduler
        ):
            chosen = EarliestDeadlineLeaseScheduler().order_candidates(
                candidates, now=now
            )[0]
        elif selector := getattr(scheduler, "select_candidate", None):
            chosen = selector(candidates, context)
            if chosen is None:
                return None
        else:
            chosen = scheduler.order_candidates(candidates, now=now)[0]
        view, review, d = records[chosen.item_id]
        blinded = d.config.blind_review_leases and work_kind in {
            WorkKind.SEMANTIC_AUDIT,
            WorkKind.ACCEPTANCE_REVIEW,
            WorkKind.ATTRIBUTION_REVIEW,
        }
        blinded |= work_kind in d.config.scheduling_policies and (
            work_kind != WorkKind.EVIDENCE_RUN
            or policies[d.direction_id] == "BLIND_RANDOM"
        )
        ttl = min(requested_ttl_sec or d.config.max_lease_ttl, d.config.max_lease_ttl)
        lease = LeaseRecord(
            secrets.token_hex(16),
            work_kind,
            d.direction_id,
            chosen.item_id,
            chosen.node_id,
            review.rejection_tx_id
            if isinstance(review, AttributionReviewRecord)
            else (
                review.target_tx_id
                if isinstance(review, DisputeRecord)
                else view.projected.head_tx_id
            ),
            actor_id,
            worker_id,
            secrets.token_urlsafe(32),
            now,
            min(now + ttl, chosen.stage_deadline),
            chosen.stage_deadline,
            review.dispute_id if isinstance(review, DisputeRecord) else None,
            slot_idx=slots[chosen.item_id][0],
            opaque_work_id=(opaque or secrets.token_hex(16)) if blinded else None,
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
        self._record_first_assignment(lease.item_id, work_kind, lease.pinned_tx_id, now)
        if review is None:
            count = (
                1
                if work_kind == WorkKind.SEMANTIC_AUDIT
                else view.active_lease_count + 1
            )
            view = replace(view, active_lease_count=count)
        return lease, view, review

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
        self._db.execute(
            "UPDATE work_assignments SET expires_at=? WHERE item_id=? AND work_kind=? "
            "AND slot_idx=?",
            (until, lease.item_id, lease.work_kind, lease.slot_idx),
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
        sched = self.scheduler_config
        delay = sched.item_release_delay_sec if sched is not None else 0.0
        available = now + delay
        self._complete(lease_id)
        self._db.execute(
            "DELETE FROM work_assignments WHERE item_id=? "
            "AND work_kind=? AND slot_idx=?",
            (lease.item_id, lease.work_kind, lease.slot_idx),
        )
        self._db.execute(
            "INSERT OR REPLACE INTO availability VALUES(?,?,?)",
            (lease.item_id, lease.work_kind, available),
        )
        if sched is not None:
            if self.reputation_config is not None and sched.release_cooldown_sec > 0:
                row = self._db.execute(
                    "SELECT count, last_release_at FROM sponsor_release_streaks "
                    "WHERE sponsor=?",
                    (lease.actor_id,),
                ).fetchone()
                if (
                    row is not None
                    and (now - float(row[1])) <= sched.release_cooldown_window_sec
                ):
                    count = int(row[0]) + 1
                else:
                    count = 1
                self._db.execute(
                    "INSERT OR REPLACE INTO sponsor_release_streaks VALUES(?,?,?)",
                    (lease.actor_id, count, now),
                )
                cooldown = min(
                    sched.max_release_cooldown_sec,
                    sched.release_cooldown_sec
                    * (sched.release_cooldown_multiplier ** (count - 1)),
                )
                self._db.execute(
                    "UPDATE actor_reputation SET cooldown_until=max(cooldown_until,?) "
                    "WHERE sponsor_actor_id=?",
                    (now + cooldown, lease.actor_id),
                )
            if sched.item_reclaim_cooldown_sec > 0:
                self._db.execute(
                    "INSERT OR REPLACE INTO item_reclaim_exclusions VALUES(?,?,?,?,?)",
                    (
                        lease.item_id,
                        lease.work_kind.value,
                        lease.actor_id,
                        lease.pinned_tx_id,
                        now + sched.item_reclaim_cooldown_sec,
                    ),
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
        if self._canary(lease.node_id):
            view = self._nodes(now, lease.direction_id, include_canaries=True)[
                lease.node_id
            ]
        else:
            view = self._node(lease.node_id, now)
        dispute = None
        repin = None
        attribution_review = None
        if lease.dispute_id is not None:
            dispute = self.get_dispute(lease.dispute_id, now=now)
            if dispute.status != DisputeStatus.OPEN:
                _fail(Code.STAGE_INVALIDATED, "Dispute closed")
        elif lease.work_kind == WorkKind.REPIN_REVIEW:
            repin = self._one(
                "SELECT data FROM repin_requests WHERE id=?", lease.item_id
            )
        elif lease.work_kind == WorkKind.ATTRIBUTION_REVIEW:
            attribution_review = self._get_attribution_review_by_id(lease.item_id)
            if (
                attribution_review is None
                or attribution_review.status != "OPEN"
                or now >= attribution_review.deadline
                or attribution_review.rejection_tx_id
                not in view.projected.active_tx_ids
            ):
                _fail(Code.STAGE_INVALIDATED, "Attribution review closed")
        elif view.taint.tainted or view.projected.head_tx_id != lease.pinned_tx_id:
            _fail(Code.STAGE_INVALIDATED, "Stage changed")
        seq = self._db.execute(
            "SELECT max(seq)+1 FROM events WHERE node=?", (lease.node_id,)
        ).fetchone()[0]
        return LeaseSubmissionContext(
            lease,
            d,
            view,
            view.evidence_attestations
            + tuple(
                a
                for (raw,) in self._db.execute(
                    "SELECT data FROM stage_attestations WHERE node=? AND "
                    "epoch=? AND tx IS NULL ORDER BY rowid",
                    (lease.node_id, view.attempt_epoch),
                )
                if (a := _load(raw)).gate in (GateType.ACCEPTANCE, GateType.SEMANTIC)
                and a.pinned_tx_id == lease.pinned_tx_id
            ),
            dispute,
            seq,
            view.attempt_epoch,
            repin,
            attribution_review,
        )

    def _shadow_enabled(self, v: NodeView, d: DirectionRecord) -> bool:
        """Draw once per stage head, stable across retries and server restarts."""
        rate = d.config.shadow_overlap_rate
        if not rate or self._canary(v.projected.node_id):
            return False
        seed = self._db.execute("SELECT seed FROM shadow_seed WHERE id=1").fetchone()[0]
        draw = hashlib.blake2b(
            v.projected.head_tx_id.encode(), key=seed, digest_size=8
        ).digest()
        return int.from_bytes(draw, "big") < rate * (1 << 64)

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
        if attestation.gate == GateType.EVIDENCE:
            _summaries(
                ctx.direction.config.indexed_summary_pointers,
                attestation.payload["evidence_payload"],
            )
        if err := self._review_eligibility(
            ctx.node_view,
            ctx.direction,
            lease.work_kind,
            ctx.repin or ctx.dispute,
            attestation.submitted_at,
        )(lease.actor_id):
            _fail(err[0], err[1])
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
        self._complete(lease_id, reset_streak=True)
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
        self._complete(lease_id, reset_streak=True)
        if canary := self._canary(nid):
            if attestation is None or not canary[1]:
                _fail(Code.STAGE_INVALIDATED, "Review is no longer available")
            self.record_canary_verdict(
                sponsor_actor_id=ctx.lease.actor_id,
                passed_canary=attestation.payload.get("verdict") == canary[0],
                gate=attestation.gate,
                node_id=nid,
                now=now,
            )
            self._db.execute("UPDATE canary_items SET active=0 WHERE node_id=?", (nid,))
            stage = (
                events[-1].to_stage
                if isinstance(events[-1], StageAdvancedEvent)
                else NodeStage.REJECTED
            )
            return GateCommitResult(
                tx_ids, stage, attestation_id=attestation.attestation_id
            )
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
            self._resolve_dispute_policy(ctx.dispute, attestation, now)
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
            resolved_target = None
            already_faulted_seqs: set[int] = set()
            if rollover:
                resolved_target, already_faulted_seqs = (
                    self._capture_pre_overturn_faulted(
                        ctx.node_view.projected, node, now
                    )
                )
                # Release backoff belongs to the prior attempt. Preserve independent
                # dispute retries and descendant backoff during ancestor quarantine.
                self._db.execute(
                    "DELETE FROM availability WHERE item=? AND kind!='DISPUTE_REVIEW'",
                    (nid,),
                )
            self._events(nid, events)
            for event in events:
                if (
                    isinstance(event, StageAdvancedEvent)
                    and event.to_stage == NodeStage.ACCEPTED
                ):
                    delay = direction.config.acceptance_finality_delay_sec
                    self._db.execute(
                        "INSERT INTO acceptance_finality VALUES(?,?,?)",
                        (event.tx_id, delay, event.timestamp + delay),
                    )
            if rollover:
                # Only an acceptance actually restored by this redo restarts its timer.
                for restored in node.active_chain:
                    if restored.tx_id not in ctx.node_view.projected.active_tx_ids:
                        self._db.execute(
                            "UPDATE acceptance_finality "
                            "SET eligible_at=?+delay WHERE tx=?",
                            (now, restored.tx_id),
                        )
            self._db.execute(
                "UPDATE nodes SET projection=?,stage=?,deadline=? WHERE id=?",
                (_dump(node), node.base_stage, node.stage_deadline, nid),
            )
            if rollover:
                kill_reject = (
                    events[1]
                    if len(events) > 1 and isinstance(events[1], NodeRejectedEvent)
                    else None
                )
                self._reputation_overturn(
                    ctx.node_view.projected,
                    node,
                    now,
                    ctx.dispute,
                    tx_ids[0],
                    rollback=dispute_resolution == DisputeStatus.UPHELD_ROLLBACK,
                    resolved_target=resolved_target,
                    already_faulted_seqs=already_faulted_seqs,
                    kill_reject_event=kill_reject,
                    arbiter_attestation=attestation,
                    node_creator=ctx.node_view.created_by,
                )
            if not rollover and attestation is not None:
                self._db.execute(
                    "UPDATE stage_attestations SET tx=? WHERE node=? AND "
                    "epoch=? AND tx IS NULL",
                    (tx_ids[0], nid, ctx.attempt_epoch),
                )
                if (
                    isinstance(events[0], NodeRejectedEvent)
                    and events[0].gate == GateType.ACCEPTANCE
                ):
                    verdict_votes = tuple(
                        a
                        for a in self._attestations_for_tx(nid, events[0].tx_id)
                        if a.gate == GateType.ACCEPTANCE
                    )
                    probe_review = AttributionReviewRecord(
                        review_id="",
                        direction_id=direction.direction_id,
                        node_id=nid,
                        rejection_tx_id=events[0].tx_id,
                        attempt_epoch=ctx.attempt_epoch,
                        status="OPEN",
                        created_at=now,
                        deadline=now + direction.config.stage_ttls.evidenced_sec,
                        resolved_at=None,
                        resolved_by=None,
                        verdict_signers=tuple(
                            sorted(
                                {
                                    a.sponsor_actor_id or a.actor_id
                                    for a in verdict_votes
                                }
                            )
                        ),
                    )
                    eligible_count, _ = self._sponsor_progress_counts(
                        replace(ctx.node_view, projected=node),
                        direction,
                        WorkKind.ATTRIBUTION_REVIEW,
                        probe_review,
                        now,
                    )
                    self._maybe_open_attribution_review(
                        ctx.node_view,
                        events[0],
                        now,
                        structurally_eligible_count=eligible_count,
                    )
                self._reward_transition(ctx.node_view, events[0], now)
            if accepted_informational_edges:
                self._edges(accepted_informational_edges, self._projections(now))
            if (
                isinstance(events[0], StageAdvancedEvent)
                and events[0].to_stage == NodeStage.EVIDENCED
            ):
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
            self._supersede_repins(nid, now)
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
              AND kind NOT IN ('DISPUTE_REVIEW','REPIN_REVIEW')
              AND invalidated IS NULL AND until>?""",
            (node_id, descendants, now, now),
        )

    def _save_repin(self, request: RepinRequest) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO repin_requests VALUES(?,?,?,?,?,?)",
            (
                request.repin_id,
                request.node_id,
                request.parent_node_id,
                request.status,
                request.expires_at,
                _dump(request),
            ),
        )

    def _repin_target_error(self, request: RepinRequest, now: float) -> Code | None:
        child = self._node(request.node_id, now)
        parent = self.get_node(request.parent_node_id, now=now)
        pin = PinnedParent(request.parent_node_id, request.old_parent_tx_id)
        if (
            child.projected.base_stage != NodeStage.ACCEPTED
            or child.projected.head_tx_id != request.child_head_tx_id
            or pin not in child.projected.effective_parents
        ):
            return Code.STAGE_INVALIDATED
        if (
            parent is None
            or parent.projected.direction_id != request.direction_id
            or parent.projected.base_stage != NodeStage.ACCEPTED
            or not any(
                isinstance(event, StageAdvancedEvent)
                and event.to_stage == NodeStage.ACCEPTED
                and event.tx_id == request.new_parent_tx_id
                for event in parent.projected.active_chain
            )
            or request.old_parent_tx_id in parent.projected.active_tx_ids
        ):
            return Code.PARENT_NOT_ACCEPTED
        return Code.PARENT_TAINTED if parent.taint.tainted else None

    @_atomic
    def request_repin_atomic(
        self,
        *,
        node_id: str,
        parent_node_id: str,
        old_parent_tx_id: str,
        new_parent_tx_id: str,
        requested_by: str,
        rationale: str,
        now: float,
    ) -> RepinRequest:
        child = self._node(node_id, now)
        direction = self._direction(child.projected.direction_id)
        if direction.config.appeal_cooldown_sec <= 0:
            _fail(Code.INVALID_POLICY, "Re-pinning requires a non-zero appeal window")
        request = RepinRequest(
            secrets.token_hex(16),
            direction.direction_id,
            node_id,
            parent_node_id,
            old_parent_tx_id,
            new_parent_tx_id,
            child.projected.head_tx_id,
            requested_by,
            rationale,
            now,
            now + direction.config.dispute_ttl,
        )
        if error := self._repin_target_error(request, now):
            _fail(error, "Child or replacement acceptance is unavailable")
        self._require_final(new_parent_tx_id, now)
        for existing in self.list_repins(node_id, now=now).items:
            if (
                existing.status == RepinStatus.OPEN
                and existing.parent_node_id == parent_node_id
                and existing.old_parent_tx_id == old_parent_tx_id
                and existing.new_parent_tx_id == new_parent_tx_id
            ):
                _fail(Code.IDEMPOTENCY_CONFLICT, "An identical re-pin is already open")
        self._save_repin(request)
        return request

    @_read
    def list_repins(self, node_id: str, *, now: float) -> CursorPage[RepinRequest]:
        self._node(node_id, now)
        requests = tuple(
            replace(r, status=RepinStatus.EXPIRED)
            if r.status == RepinStatus.OPEN and now >= r.expires_at
            else r
            for (data,) in self._db.execute(
                "SELECT data FROM repin_requests WHERE node=? ORDER BY rowid",
                (node_id,),
            )
            for r in (_load(data),)
        )
        return CursorPage(requests, None)

    @_read
    def list_all_repins(
        self,
        *,
        now: float,
        direction_id: str | None = None,
        status: RepinStatus | None = None,
        node_id: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[RepinRequest]:
        """List structural re-pin requests across Directions with visibility filters."""
        hidden = reader.get().hidden
        records: list[RepinRequest] = []
        for (raw,) in self._db.execute("SELECT data FROM repin_requests"):
            r: RepinRequest = _load(raw)
            if r.node_id in hidden or r.parent_node_id in hidden:
                continue
            if r.status == RepinStatus.OPEN and now >= r.expires_at:
                r = replace(r, status=RepinStatus.EXPIRED)
            if direction_id and r.direction_id != direction_id:
                continue
            if node_id and r.node_id != node_id:
                continue
            if status and r.status != status:
                continue
            records.append(r)
        return _page(
            records,
            cursor,
            limit,
            ("repins", direction_id, status, node_id),
            lambda r: (False, -r.created_at, r.repin_id),
        )

    @_read
    def get_admin_canaries_summary(self) -> dict[str, object]:
        """Aggregate canary counts by direction without exposing canary identities."""
        rows = self._db.execute(
            """SELECT
                 n.direction,
                 COUNT(*),
                 SUM(CASE WHEN c.active != 0 THEN 1 ELSE 0 END),
                 SUM(CASE WHEN c.active = 0 THEN 1 ELSE 0 END)
               FROM canary_items c
               JOIN nodes n ON n.id = c.node_id
               GROUP BY n.direction
               ORDER BY n.direction ASC"""
        ).fetchall()
        by_direction = [
            {
                "direction_id": str(direction_id),
                "registered_count": int(registered or 0),
                "active_count": int(active or 0),
                "inactive_count": int(inactive or 0),
            }
            for direction_id, registered, active, inactive in rows
        ]
        total_registered = sum(item["registered_count"] for item in by_direction)
        total_active = sum(item["active_count"] for item in by_direction)
        ledger_counts = dict(
            self._db.execute(
                """SELECT reason, COUNT(*) FROM rep_events
                   WHERE reason IN ('CANARY_SLASH', 'CANARY_CREDIT')
                   GROUP BY reason"""
            ).fetchall()
        )
        return {
            "total_registered": total_registered,
            "total_active": total_active,
            "total_canary_slashes": int(ledger_counts.get("CANARY_SLASH", 0)),
            "total_canary_credits": int(ledger_counts.get("CANARY_CREDIT", 0)),
            "by_direction": by_direction,
        }

    @_read
    def get_admin_scheduler_snapshot(
        self,
        *,
        now: float,
        eligible_sponsors_by_kind: Mapping[
            WorkKind, Mapping[str, frozenset[str] | None]
        ]
        | None = None,
    ) -> dict[str, object]:
        """Return assignments, rollback exclusions, pending quorums, and progress."""
        assignment_rows = self._db.execute(
            """SELECT item_id, work_kind, slot_idx, assigned_sponsor_id,
                      opaque_work_id, assigned_at, expires_at, status
               FROM work_assignments
               WHERE status IN ('ASSIGNED', 'CLAIMED') AND expires_at > ?
               ORDER BY assigned_at DESC, item_id ASC, work_kind ASC, slot_idx ASC""",
            (now,),
        ).fetchall()
        assignments = [
            {
                "item_id": str(item_id),
                "work_kind": str(work_kind),
                "slot_idx": int(slot_idx),
                "assigned_sponsor_id": str(assigned_sponsor_id),
                "opaque_work_id": str(opaque_work_id),
                "assigned_at": float(assigned_at),
                "expires_at": float(expires_at),
                "status": str(status),
            }
            for (
                item_id,
                work_kind,
                slot_idx,
                assigned_sponsor_id,
                opaque_work_id,
                assigned_at,
                expires_at,
                status,
            ) in assignment_rows
        ]

        exclusion_rows = self._db.execute(
            "SELECT node, tx, sponsor FROM rollback_exclusions "
            "ORDER BY node ASC, tx ASC, sponsor ASC"
        ).fetchall()
        rollback_exclusions = [
            {
                "node_id": str(node),
                "tx_id": str(tx),
                "sponsor_actor_id": str(sponsor),
            }
            for node, tx, sponsor in exclusion_rows
        ]

        pending_by_node: dict[str, list[tuple[int, StageAttestation]]] = {}
        for nid, epoch, raw in self._db.execute(
            """SELECT node, epoch, data FROM stage_attestations
               WHERE tx IS NULL
                 AND node NOT IN (SELECT node_id FROM canary_items)
               ORDER BY rowid ASC"""
        ):
            att: StageAttestation = _load(raw)
            if att.gate == GateType.ACCEPTANCE:
                pending_by_node.setdefault(str(nid), []).append((int(epoch), att))

        pending_quorum: list[dict[str, object]] = []
        for nid in sorted(pending_by_node):
            view = self._node(nid, now)
            if view.projected.effective_stage not in ACTIVE_STAGES:
                continue
            matching = [
                att
                for epoch, att in pending_by_node[nid]
                if epoch == view.attempt_epoch
                and att.pinned_tx_id == view.projected.head_tx_id
            ]
            if not matching:
                continue
            direction = self._direction(view.projected.direction_id)
            required_count = (
                2
                if view.projected.total_voids
                else direction.config.required_acceptance_count
            )
            pass_count = sum(
                1 for att in matching if att.payload.get("verdict") == "PASS"
            )
            fail_count = sum(
                1 for att in matching if att.payload.get("verdict") == "FAIL"
            )
            pending_quorum.append(
                {
                    "node_id": nid,
                    "direction_id": view.projected.direction_id,
                    "pinned_tx_id": view.projected.head_tx_id,
                    "required_acceptance_count": required_count,
                    "votes_count": len(matching),
                    "pass_count": pass_count,
                    "fail_count": fail_count,
                    "reviewers": [
                        {
                            "actor_id": att.actor_id,
                            "verdict": str(att.payload.get("verdict", "")),
                            "created_at": float(att.submitted_at),
                        }
                        for att in matching
                    ],
                }
            )
        pending_quorum.sort(
            key=lambda item: (str(item["direction_id"]), str(item["node_id"]))
        )

        rep_rows = {
            str(sponsor): (
                float(self._fold_actor(str(sponsor), now)[0]),
                float(cooldown_until),
                float(created_at),
            )
            for sponsor, _rep, cooldown_until, created_at in self._db.execute(
                "SELECT sponsor_actor_id, rep, cooldown_until, created_at "
                "FROM actor_reputation"
            )
        }
        cfg = self.reputation_config
        locked = self._locked_rep(now) if cfg is not None else {}
        first_assigned = {
            (str(item_id), str(work_kind), str(head_tx_id)): float(ts)
            for item_id, work_kind, head_tx_id, ts in self._db.execute(
                "SELECT item_id, work_kind, head_tx_id, first_assigned_at "
                "FROM work_progress_metrics"
            )
        }
        unavailable_items = {
            (str(item), str(kind))
            for item, kind in self._db.execute(
                "SELECT item, kind FROM availability WHERE ts>?", (now,)
            )
        }
        active_leases_by_item: dict[tuple[str, str], set[str]] = {}
        for item, kind, actor in self._db.execute(
            "SELECT item, kind, actor FROM leases "
            "WHERE completed=0 AND invalidated IS NULL AND until>?",
            (now,),
        ):
            active_leases_by_item.setdefault((str(item), str(kind)), set()).add(
                str(actor)
            )
        reclaim_exclusions_by_key: dict[tuple[str, str, str], set[str]] = {}
        for item_id, work_kind, sponsor, head_tx_id in self._db.execute(
            "SELECT item_id, work_kind, sponsor, head_tx_id "
            "FROM item_reclaim_exclusions WHERE expires_at>?",
            (now,),
        ):
            reclaim_exclusions_by_key.setdefault(
                (str(item_id), str(work_kind), str(head_tx_id)), set()
            ).add(str(sponsor))

        def _build_progress(
            v: NodeView,
            d: DirectionRecord,
            work_kind: WorkKind,
            review: DisputeRecord | RepinRequest | AttributionReviewRecord | None,
            item_id: str,
            head_tx_id: str,
            item_entered_at: float,
            *,
            progress_item_id: str | None = None,
        ) -> dict[str, object]:
            p = v.projected
            stage_entered_at = float(p.active_chain[-1].timestamp)
            eligibility_error = self._review_eligibility(v, d, work_kind, review, now)
            eligible_sponsors = (
                eligible_sponsors_by_kind.get(work_kind)
                if eligible_sponsors_by_kind is not None
                else None
            )
            if cfg is not None:
                members = [
                    sponsor
                    for sponsor in rep_rows
                    if eligible_sponsors is None
                    or (
                        sponsor in eligible_sponsors
                        and (
                            eligible_sponsors[sponsor] is None
                            or d.direction_id in eligible_sponsors[sponsor]
                        )
                    )
                ]
            elif eligible_sponsors is not None:
                members = [
                    sponsor
                    for sponsor, dirs in eligible_sponsors.items()
                    if dirs is None or d.direction_id in dirs
                ]
            else:
                members = list(rep_rows)
            structurally_eligible = {s for s in members if not eligibility_error(s)}
            eligible_count = len(structurally_eligible)
            active_actors = active_leases_by_item.get((item_id, work_kind.value), set())
            max_slots = (
                1
                if (review is not None or work_kind == WorkKind.ACCEPTANCE_REVIEW)
                else v.max_concurrent_leases
            )
            item_waiting = (
                (item_id, work_kind.value) in unavailable_items
                or len(active_actors) >= max_slots
                or (
                    review is None
                    and (
                        v.taint.tainted
                        or (p.cooldown_until is not None and p.cooldown_until > now)
                    )
                )
                or (
                    isinstance(review, RepinRequest)
                    and p.cooldown_until is not None
                    and p.cooldown_until > now
                )
            )
            if item_waiting or eligible_count == 0:
                available_count = 0
            else:
                minimum = (
                    cfg.minimum(work_kind)
                    if cfg is not None and work_kind != WorkKind.EVIDENCE_RUN
                    else None
                )
                excluded_reclaim = reclaim_exclusions_by_key.get(
                    (item_id, work_kind.value, head_tx_id), set()
                )
                available_count = 0
                for sponsor in structurally_eligible:
                    if sponsor in active_actors:
                        continue
                    if sponsor in excluded_reclaim and eligible_count > 1:
                        continue
                    if cfg is not None:
                        rep, cooldown_until, _joined = rep_rows[sponsor]
                        if cooldown_until > now:
                            continue
                        if (
                            minimum is not None
                            and (rep - locked.get(sponsor, 0.0)) < minimum
                        ):
                            continue
                    available_count += 1
            if eligible_count == 0:
                progress_state = ProgressState.BLOCKED.value
            elif available_count == 0:
                progress_state = ProgressState.WAITING.value
            else:
                progress_state = ProgressState.READY.value
            assigned_ts = first_assigned.get((item_id, work_kind.value, head_tx_id))
            assignment_latency_sec = (
                max(0.0, assigned_ts - item_entered_at)
                if assigned_ts is not None
                else None
            )
            return {
                "item_id": progress_item_id or item_id,
                "node_id": p.node_id,
                "direction_id": d.direction_id,
                "work_kind": work_kind.value,
                "stage": p.effective_stage.value,
                "progress_state": progress_state,
                "eligible_sponsor_count": eligible_count,
                "available_sponsor_count": available_count,
                "queue_age_sec": max(0.0, now - item_entered_at),
                "stage_duration_sec": max(0.0, now - stage_entered_at),
                "assignment_latency_sec": assignment_latency_sec,
            }

        stage_to_kind = {
            NodeStage.PROPOSAL: WorkKind.SEMANTIC_AUDIT,
            NodeStage.VERIFIED: WorkKind.EVIDENCE_RUN,
            NodeStage.EVIDENCED: WorkKind.ACCEPTANCE_REVIEW,
        }
        work_progress: list[dict[str, object]] = []
        for (direction_id,) in self._db.execute(
            "SELECT id FROM directions ORDER BY id ASC"
        ):
            d = self._direction(str(direction_id))
            views = self._nodes(now, d.direction_id, include_canaries=False)
            for v in views.values():
                p = v.projected
                work_kind = stage_to_kind.get(p.effective_stage)
                if work_kind is None:
                    continue
                stage_entered = float(p.active_chain[-1].timestamp)
                work_progress.append(
                    _build_progress(
                        v, d, work_kind, None, p.node_id, p.head_tx_id, stage_entered
                    )
                )
            for dispute in self._open_disputes(now, d.direction_id):
                v = views.get(dispute.node_id)
                if v is None or v.projected.effective_stage == NodeStage.EXPIRED:
                    continue
                work_progress.append(
                    _build_progress(
                        v,
                        d,
                        WorkKind.DISPUTE_REVIEW,
                        dispute,
                        dispute.dispute_id,
                        dispute.target_tx_id,
                        float(dispute.opened_at),
                    )
                )
            for repin in self._open_repins(now, d.direction_id):
                v = views.get(repin.node_id)
                if v is None or v.projected.effective_stage == NodeStage.EXPIRED:
                    continue
                work_progress.append(
                    _build_progress(
                        v,
                        d,
                        WorkKind.REPIN_REVIEW,
                        repin,
                        repin.repin_id,
                        v.projected.head_tx_id,
                        float(repin.created_at),
                    )
                )

        attribution_reviews: list[dict[str, object]] = []
        for row in self._db.execute(
            "SELECT review_id,direction_id,node_id,rejection_tx_id,attempt_epoch,"
            "status,created_at,deadline,resolved_at,resolved_by,"
            "verdict_signers_json,submission_json "
            "FROM attribution_reviews ORDER BY created_at DESC, review_id ASC"
        ).fetchall():
            rec = self._decode_attribution_row(row)
            eff_status = (
                "EXPIRED"
                if rec.status == "OPEN" and now >= rec.deadline
                else rec.status
            )
            eff_resolved_at = (
                rec.deadline
                if eff_status == "EXPIRED" and rec.resolved_at is None
                else rec.resolved_at
            )
            attribution_reviews.append(
                {
                    "review_id": rec.review_id,
                    "node_id": rec.node_id,
                    "direction_id": rec.direction_id,
                    "rejection_tx_id": rec.rejection_tx_id,
                    "attempt_epoch": rec.attempt_epoch,
                    "status": eff_status,
                    "created_at": rec.created_at,
                    "deadline": rec.deadline,
                    "resolved_at": eff_resolved_at,
                    "resolved_by": rec.resolved_by,
                    "verdict_signers": list(rec.verdict_signers),
                }
            )
            if eff_status == "OPEN":
                view = self._node(rec.node_id, now)
                if rec.rejection_tx_id in view.projected.active_tx_ids:
                    direction = self._direction(rec.direction_id)
                    work_progress.append(
                        _build_progress(
                            view,
                            direction,
                            WorkKind.ATTRIBUTION_REVIEW,
                            rec,
                            rec.review_id,
                            rec.rejection_tx_id,
                            float(rec.created_at),
                            progress_item_id=rec.node_id,
                        )
                    )

        work_progress.sort(
            key=lambda item: (
                str(item["direction_id"]),
                str(item["work_kind"]),
                str(item["item_id"]),
            )
        )
        return {
            "assignments": assignments,
            "rollback_exclusions": rollback_exclusions,
            "pending_quorum": pending_quorum,
            "attribution_reviews": attribution_reviews,
            "work_progress": work_progress,
        }

    @_atomic
    def commit_attribution_review_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        payload: JsonObject,
        now: float,
    ) -> GateCommitResult:
        """Finalize post-verdict attribution without touching core node events."""
        ctx = self.load_lease_submission_context(
            lease_id=lease_id, claim_token=claim_token, now=now
        )
        review = ctx.attribution_review
        if (
            review is None
            or review.status != "OPEN"
            or now >= review.deadline
            or review.rejection_tx_id not in ctx.node_view.projected.active_tx_ids
        ):
            _fail(Code.STAGE_INVALIDATED, "Attribution review closed")
        if "verdict" in payload:
            _fail(
                Code.SCHEMA_VALIDATION_FAILED,
                "Attribution review must not include verdict",
            )
        scope = payload.get("rejection_scope")
        receipt = payload.get("review_receipt")
        reason = payload.get("reason_code")
        if (
            scope not in VALID_REJECTION_SCOPES
            or not isinstance(receipt, dict)
            or (reason is not None and not isinstance(reason, str))
        ):
            _fail(Code.SCHEMA_VALIDATION_FAILED, "Invalid attribution submission")
        contributors = ctx.node_view.evidence_attestations
        if (
            "fault_attestation_indices" in payload
            and payload["fault_attestation_indices"] is not None
        ):
            indices = payload["fault_attestation_indices"]
            if (
                not isinstance(indices, list)
                or any(
                    type(i) is not int or not 0 <= i < len(contributors)
                    for i in indices
                )
                or len(set(indices)) != len(indices)
            ):
                _fail(Code.SCHEMA_VALIDATION_FAILED, "Invalid evidence indices")
        if err := self._review_eligibility(
            ctx.node_view,
            ctx.direction,
            WorkKind.ATTRIBUTION_REVIEW,
            review,
            now,
        )(ctx.lease.actor_id):
            _fail(err[0], err[1])
        self._db.execute(
            "UPDATE attribution_reviews "
            "SET status='RESOLVED', resolved_at=?, resolved_by=?, submission_json=? "
            "WHERE review_id=?",
            (
                now,
                ctx.lease.actor_id,
                json.dumps(
                    payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")
                ),
                review.review_id,
            ),
        )
        self._complete(lease_id)
        self._settle_reputation(now)
        return GateCommitResult(
            (),
            ctx.node_view.projected.effective_stage,
            attestation_id=None,
        )

    def _open_repins(self, now: float, direction_id: str) -> Iterator[RepinRequest]:
        for (data,) in self._db.execute(
            """SELECT data FROM repin_requests WHERE status='OPEN' AND expires>?
               AND node IN (SELECT id FROM nodes WHERE direction=?) ORDER BY rowid""",
            (now, direction_id),
        ):
            request = _load(data)
            if self._repin_target_error(request, now) is None:
                yield request

    def _supersede_repins(self, node_id: str, now: float) -> None:
        # A changed ancestor can taint the replacement parent even while its own
        # acceptance stays active. Preserve the stale result across later redos.
        rows = self._db.execute(
            """WITH RECURSIVE affected(id) AS (
                   SELECT ? UNION SELECT child FROM pins
                   JOIN affected ON parent=affected.id
               ) SELECT data FROM repin_requests WHERE status='OPEN' AND expires>?
               AND (node=? OR parent IN (SELECT id FROM affected))""",
            (node_id, now, node_id),
        ).fetchall()
        for (data,) in rows:
            request = _load(data)
            if self._repin_target_error(request, now):
                self._save_repin(
                    replace(request, status=RepinStatus.SUPERSEDED, resolved_at=now)
                )

    @_atomic
    def commit_repin_atomic(
        self,
        *,
        lease_id: str,
        claim_token: str,
        payload: JsonObject,
        now: float,
    ) -> GateCommitResult:
        from .gates import digest, receipt_consistency_error

        ctx = self.load_lease_submission_context(
            lease_id=lease_id, claim_token=claim_token, now=now
        )
        request = ctx.repin
        if request is None or self._repin_target_error(request, now):
            _fail(Code.STAGE_INVALIDATED, "Re-pin request is stale")
        if ctx.direction.config.appeal_cooldown_sec <= 0:
            _fail(Code.INVALID_POLICY, "Re-pinning requires a non-zero appeal window")
        node = ctx.node_view.projected
        if node.cooldown_until is not None and now < node.cooldown_until:
            _fail(Code.APPEAL_COOLDOWN_ACTIVE, "Appeal cooldown active")
        verdict = payload.get("verdict")
        reason = payload.get("reason_code")
        receipt = payload.get("diff_receipt")
        if (
            not isinstance(verdict, str)
            or verdict not in (AuditVerdict.PASS, AuditVerdict.FAIL)
            or not isinstance(receipt, dict)
            or (reason is not None and not isinstance(reason, str))
            or payload.get("target_parent_node_id") != request.parent_node_id
            or payload.get("old_parent_tx_id") != request.old_parent_tx_id
            or payload.get("new_parent_tx_id") != request.new_parent_tx_id
        ):
            _fail(Code.SCHEMA_VALIDATION_FAILED, "Invalid re-pin receipt")
        if err := receipt_consistency_error(verdict, receipt):
            _fail(Code.SCHEMA_VALIDATION_FAILED, err)
        lease = ctx.lease
        att = StageAttestation(
            attestation_id="att_" + lease_id,
            node_id=lease.node_id,
            direction_id=lease.direction_id,
            pinned_tx_id=lease.pinned_tx_id,
            gate=GateType.REPIN,
            actor_id=lease.actor_id,
            lease_id=lease_id,
            submitted_at=now,
            payload=payload,
            receipt=receipt,
            receipt_hash=digest(receipt),
            attempt_epoch=ctx.attempt_epoch,
        )
        approved = verdict == AuditVerdict.PASS
        tx_id = secrets.token_hex(16) if approved else None
        if tx_id is not None:
            event = ParentRepinnedEvent(
                ctx.next_seq,
                tx_id,
                now,
                lease.actor_id,
                request.parent_node_id,
                request.old_parent_tx_id,
                request.new_parent_tx_id,
                GateType.REPIN,
                att.receipt_hash,
            )
            policy = replace(
                ctx.direction.policy(),
                max_voids_per_node=max(
                    ctx.direction.config.max_voids_per_node,
                    node.total_voids,
                ),
            )
            node = project((*self.get_node_events(node.node_id), event), policy, now)
            self._events(node.node_id, (event,))
            self._db.execute(
                "UPDATE nodes SET projection=? WHERE id=?", (_dump(node), node.node_id)
            )
            self._credit_pending(
                lease.actor_id, ctx.node_view.created_by, tx_id, att, now
            )
        self._attest(ctx, att, tx_id or request.repin_id)
        self._save_repin(
            replace(
                request,
                status=RepinStatus.APPROVED if approved else RepinStatus.DENIED,
                resolved_at=now,
                resolved_by=lease.actor_id,
                resolution_tx_id=tx_id,
                reason_code=reason,
            )
        )
        self._complete(lease_id, reset_streak=True)
        if approved:
            self._supersede_repins(node.node_id, now)
        return GateCommitResult(
            (tx_id,) if tx_id else (),
            node.effective_stage,
            attestation_id=att.attestation_id,
        )

    def _canary(self, node_id: str) -> tuple[str, int] | None:
        return self._db.execute(
            "SELECT expected_verdict,active FROM canary_items WHERE node_id=?",
            (node_id,),
        ).fetchone()

    @_atomic
    def register_canary_item(
        self,
        *,
        direction_id: str,
        payload: JsonObject,
        expected_verdict: AuditVerdict,
        now: float,
    ) -> str:
        from .gates import digest, valid_payload

        direction = self._direction(direction_id)
        if not direction.config.blind_review_leases:
            _fail(Code.INVALID_POLICY, "Canaries require blinded review leases")
        if not valid_payload(direction.hypothesis_schema, payload):
            _fail(Code.SCHEMA_VALIDATION_FAILED, "Invalid canary hypothesis")
        nid = secrets.token_hex(16)
        self.create_node_atomic(
            node_id=nid,
            tx_id=secrets.token_hex(16),
            direction_id=direction_id,
            actor_id="canary",
            now=now,
            lineage_kind=LineageKind.NOVEL,
            parents=(),
            payload=payload,
            payload_hash=digest(payload),
            input_artifacts=(),
            informational_edges=(),
            external_refs=(),
        )
        self._db.execute(
            "INSERT INTO canary_items VALUES(?,?,1)", (nid, expected_verdict)
        )
        return nid

    @_atomic
    def record_canary_verdict(
        self,
        *,
        sponsor_actor_id: str,
        passed_canary: bool,
        gate: GateType,
        now: float,
        node_id: str | None = None,
    ) -> None:
        cfg = self.reputation_config
        self._settle_reputation(now)
        rep = self.get_actor_reputation(sponsor_actor_id, now=now)
        if cfg is None or rep is None:
            return
        if passed_canary:
            delta = self._reserve_gain(sponsor_actor_id, cfg.base_rep_gain, now)
            self._append_rep_event(
                sponsor_actor_id=sponsor_actor_id,
                rule="UNCONDITIONAL",
                reason="CANARY_CREDIT",
                node_id=node_id,
                gate=gate,
                credit_delta=delta,
                slash_amount=0.0,
                settle_at=now,
                created_at=now,
            )
        else:
            lam, min_s = cfg.slash_params(gate)
            loss = min(rep, max(min_s, lam * rep))
            self._append_rep_event(
                sponsor_actor_id=sponsor_actor_id,
                rule="UNCONDITIONAL",
                reason="CANARY_SLASH",
                node_id=node_id,
                gate=gate,
                credit_delta=-loss,
                slash_amount=0.0,
                settle_at=now,
                created_at=now,
            )
        self._settle_reputation(now)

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

    def _dispute_bond(
        self, node: ProjectedNode, sponsor: str, target: str, now: float
    ) -> float:
        nid = node.node_id
        if any(
            _load(raw).opened_by == sponsor
            for (raw,) in self._db.execute(
                "SELECT data FROM disputes WHERE node=? AND status='OPEN' "
                "AND expires>?",
                (nid, now),
            )
        ):
            _fail(Code.INVALID_TRANSITION, "Sponsor already has an open dispute")
        cfg = self.reputation_config or ReputationConfig()

        def check(start: float, base: float, power: int) -> None:
            try:
                delay = min(
                    cfg.max_dispute_cooldown_sec,
                    base * cfg.dispute_cooldown_multiplier**power,
                )
            except OverflowError:
                delay = cfg.max_dispute_cooldown_sec
            if now < start + delay:
                _fail(Code.RATE_LIMITED, "Dispute cooldown active")

        serial = self._db.execute(
            """SELECT decision,resolved FROM dispute_policy WHERE
              sponsor=? AND node=? AND target=?
            AND decision IN ('FRIVOLOUS','GOOD_FAITH') ORDER BY
              resolved DESC,rowid DESC""",
            (sponsor, nid, target),
        ).fetchall()
        if serial:
            kind, start = serial[0]
            check(
                start,
                cfg.frivolous_cooldown_sec
                if kind == "FRIVOLOUS"
                else cfg.dispute_cooldown_sec,
                len(serial) - 1,
            )
        streak = []
        for kind, ts in self._db.execute(
            "SELECT decision,resolved FROM dispute_policy WHERE sponsor=? "
            "AND resolved>? ORDER BY resolved DESC,rowid DESC",
            (sponsor, now - cfg.dismissal_window_sec),
        ):
            if kind in ("UPHOLD_ROLLBACK", "UPHOLD_KILL"):
                break
            streak.append(ts)
        if len(streak) < cfg.dismissal_threshold:
            return 0
        check(
            streak[0], cfg.dismissal_cooldown_sec, len(streak) - cfg.dismissal_threshold
        )
        self._settle_reputation(now)
        rep = self.get_actor_reputation(sponsor)
        if not rep or (
            node.effective_stage == NodeStage.REJECTED
            and sponsor == node.active_chain[0].actor_id
        ):
            return 0
        if rep - self._locked_rep(now).get(sponsor, 0) < cfg.dispute_bond_rep:
            _fail(Code.FORBIDDEN, "Insufficient available reputation for dispute bond")
        return cfg.dispute_bond_rep

    @staticmethod
    def _probe_dispute(
        log: tuple[NodeEvent, ...],
        policy: DirectionPolicy,
        now: float,
        target_tx_id: str,
        actor_id: str,
        reason_code: str,
    ) -> None:
        probe = TxVoidedEvent(
            len(log) + 1,
            secrets.token_hex(16),
            now,
            actor_id,
            target_tx_id,
            reason_code,
            "",
        )
        project((*log, probe), policy, now)

    @_read
    def node_detail(self, node_id: str, *, now: float) -> NodeView:
        view = self._node(node_id, now)
        node = view.projected
        policy = self._direction(node.direction_id).policy()
        if (
            node.effective_stage == NodeStage.EXPIRED
            or node.total_voids >= policy.max_voids_per_node
        ):
            return view
        log = self.get_node_events(node_id)
        targets = []
        for event in log[1:]:
            try:
                self._probe_dispute(log, policy, now, event.tx_id, "probe", "probe")
            except CoreError:
                continue
            targets.append(event.tx_id)
        return replace(view, disputable_tx_ids=tuple(targets))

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
        self._probe_dispute(log, d.policy(), now, target_tx_id, actor_id, reason_code)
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
        bond = self._dispute_bond(node, actor_id, target_tx_id, now)
        self._db.execute(
            "INSERT INTO dispute_policy(id,sponsor,node,target,bond) VALUES(?,?,?,?,?)",
            (dispute_id, actor_id, node_id, target_tx_id, bond),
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
                if d.node_id not in reader.get().hidden
                and (not direction_id or d.direction_id == direction_id)
                and (not node_id or d.node_id == node_id)
                and (not status or d.status == status)
            ),
            cursor,
            limit,
            ("disputes", direction_id, status, node_id),
            lambda d: (False, d.opened_at, d.dispute_id),
        )

    # -- Observability & Audit (v0.1.1 additive) -----------------------------------

    def _lease_summary(
        self,
        data: str,
        completed_int: int,
        invalidated_ts: float | None,
        now: float,
    ) -> LeaseSummary:
        lease = _load(data)
        completed = bool(completed_int)
        invalidated_at = (
            invalidated_ts if invalidated_ts is not None else lease.invalidated_at
        )
        if completed:
            status = LeaseStatus.COMPLETED
        elif invalidated_at is not None:
            status = LeaseStatus.INVALIDATED
        elif now >= lease.lease_until:
            status = LeaseStatus.EXPIRED
        else:
            status = LeaseStatus.ACTIVE
        return LeaseSummary(
            lease_id=lease.lease_id,
            work_kind=lease.work_kind,
            direction_id=lease.direction_id,
            node_id=lease.opaque_work_id or lease.node_id,
            dispute_id=lease.dispute_id,
            pinned_tx_id=lease.opaque_work_id or lease.pinned_tx_id,
            actor_id=lease.actor_id,
            worker_id=lease.worker_id,
            claimed_at=lease.claimed_at,
            lease_until=lease.lease_until,
            stage_deadline=lease.stage_deadline,
            invalidated_at=invalidated_at,
            completed=completed,
            status=status,
        )

    @_read
    def list_direction_events(
        self, direction_id: str
    ) -> tuple[DirectionEventRecord, ...]:
        """Return append-only audit records for `direction_id` ordered by `seq`."""
        rows = self._db.execute(
            "SELECT id,direction_id,seq,kind,actor_id,timestamp,data "
            "FROM direction_events WHERE direction_id=? ORDER BY seq",
            (direction_id,),
        )
        return tuple(
            DirectionEventRecord(
                id=row_id,
                direction_id=did,
                seq=seq,
                kind=DirectionEventKind(kind),
                actor_id=actor_id,
                timestamp=ts,
                data=json.loads(raw),
            )
            for row_id, did, seq, kind, actor_id, ts, raw in rows
        )

    @_read
    def list_external_refs_index(
        self,
        *,
        direction_id: str | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[ExternalRefSummary]:
        """List indexed canonical external URIs with citing counts and Directions."""
        if direction_id is None:
            rows = self._db.execute(
                "SELECT er.uri, er.node, n.direction "
                "FROM external_refs er JOIN nodes n ON n.id=er.node"
            )
        else:
            rows = self._db.execute(
                "SELECT er.uri, er.node, n.direction "
                "FROM external_refs er JOIN nodes n ON n.id=er.node "
                "WHERE n.direction=?",
                (direction_id,),
            )
        needle = q.strip().lower() if q is not None else ""
        grouped_nodes: dict[str, set[str]] = {}
        grouped_dirs: dict[str, set[str]] = {}
        for uri, nid, did in rows:
            if nid in reader.get().hidden:
                continue
            if needle and needle not in uri.lower():
                continue
            grouped_nodes.setdefault(uri, set()).add(nid)
            grouped_dirs.setdefault(uri, set()).add(did)
        items = [
            ExternalRefSummary(
                canonical_uri=uri,
                node_count=len(nids),
                direction_ids=tuple(sorted(grouped_dirs[uri])),
            )
            for uri, nids in grouped_nodes.items()
        ]
        return _page(
            items,
            cursor,
            limit,
            ("external-refs-index", direction_id, needle),
            lambda s: (False, -float(s.node_count), s.canonical_uri),
        )

    @_read
    def get_lease_summary(
        self,
        lease_id: str,
        *,
        now: float,
    ) -> LeaseSummary | None:
        """Return a redacted lease summary (`claim_token` omitted), or `None`."""
        row = self._db.execute(
            "SELECT data,completed,invalidated FROM leases WHERE id=?",
            (lease_id,),
        ).fetchone()
        if row is None:
            return None
        return self._lease_summary(row[0], row[1], row[2], now)

    @_read
    def list_leases(
        self,
        *,
        direction_id: str | None = None,
        work_kind: WorkKind | None = None,
        actor_id: str | None = None,
        status: LeaseStatus | None = None,
        now: float,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> CursorPage[LeaseSummary]:
        """List redacted lease summaries (`claim_token` permanently omitted)."""
        rows = self._db.execute("SELECT data,completed,invalidated FROM leases")
        summaries = (
            self._lease_summary(raw, comp, inv, now)
            for raw, comp, inv in rows
            if _load(raw).lease_id not in reader.get().private_leases
        )
        filtered = (
            s
            for s in summaries
            if (not direction_id or s.direction_id == direction_id)
            and (not work_kind or s.work_kind == work_kind)
            and (not actor_id or s.actor_id == actor_id)
            and (not status or s.status == status)
        )
        return _page(
            filtered,
            cursor,
            limit,
            ("leases", direction_id, work_kind, actor_id, status),
            lambda s: (False, -s.claimed_at, s.lease_id),
        )

    @staticmethod
    def _node_event_summary(node_id: str, event: NodeEvent) -> str:
        if isinstance(event, NodeCreatedEvent):
            return f"Node {node_id} created ({event.lineage_kind.value})"
        if isinstance(event, StageAdvancedEvent):
            return (
                f"Node {node_id} advanced {event.from_stage.value} -> "
                f"{event.to_stage.value} ({event.gate.value})"
            )
        if isinstance(event, NodeRejectedEvent):
            return (
                f"Node {node_id} rejected at {event.from_stage.value} "
                f"({event.reason_code})"
            )
        if isinstance(event, TxVoidedEvent):
            return f"Tx {event.target_tx_id} voided on {node_id} ({event.reason_code})"
        if isinstance(event, ParentRepinnedEvent):
            return f"Node {node_id} re-pinned parent {event.parent_node_id}"
        return f"Event on {node_id}"

    @_read
    def list_activity(
        self,
        *,
        direction_id: str | None = None,
        actor_id: str | None = None,
        kinds: Sequence[ActivityKind] | None = None,
        since: float | None = None,
        order: MetricOrder = MetricOrder.DESC,
        now: float,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        friction_entries: Sequence[FrictionEvent] = (),
    ) -> CursorPage[ActivityItem]:
        """Return unified chronological activity feed with stable keyset pagination."""
        selected = (
            frozenset(kinds)
            if kinds is not None and len(kinds) > 0
            else frozenset(ActivityKind)
        )
        items: list[ActivityItem] = []

        def keep(item: ActivityItem) -> None:
            if reader.get().hide_activity(item.node_id, item.lease_id):
                return
            if direction_id is not None and item.direction_id != direction_id:
                return
            if actor_id is not None and item.actor_id != actor_id:
                return
            if since is not None and item.timestamp < since:
                return
            items.append(item)

        if ActivityKind.NODE_EVENT in selected:
            if direction_id is None:
                ev_rows = self._db.execute(
                    "SELECT e.node, n.direction, e.data "
                    "FROM events e JOIN nodes n ON n.id=e.node "
                    "WHERE e.node NOT IN (SELECT node_id FROM canary_items)"
                )
            else:
                ev_rows = self._db.execute(
                    "SELECT e.node, n.direction, e.data "
                    "FROM events e JOIN nodes n ON n.id=e.node "
                    "WHERE n.direction=? "
                    "AND e.node NOT IN (SELECT node_id FROM canary_items)",
                    (direction_id,),
                )
            for nid, did, raw in ev_rows:
                ev = _load(raw)
                details = _to_json(ev)
                keep(
                    ActivityItem(
                        id=f"node_event:{nid}:{ev.seq:06d}:{ev.tx_id}",
                        timestamp=ev.timestamp,
                        kind=ActivityKind.NODE_EVENT,
                        actor_id=ev.actor_id,
                        direction_id=did,
                        node_id=nid,
                        lease_id=None,
                        dispute_id=None,
                        summary=self._node_event_summary(nid, ev),
                        details=details if isinstance(details, dict) else {},
                    )
                )

        if ActivityKind.ATTESTATION in selected:
            for tx_col, raw in self._db.execute(
                "SELECT tx, data FROM stage_attestations"
            ):
                att = _load(raw)
                if tx_col is None and att.gate in (
                    GateType.EVIDENCE,
                    GateType.SEMANTIC,
                ):
                    continue
                keep(
                    ActivityItem(
                        id=f"attestation:{att.attestation_id}",
                        timestamp=att.submitted_at,
                        kind=ActivityKind.ATTESTATION,
                        actor_id=att.actor_id,
                        direction_id=att.direction_id,
                        node_id=att.node_id,
                        lease_id=att.lease_id,
                        dispute_id=None,
                        summary=(
                            f"{att.gate.value} attestation on {att.node_id} "
                            f"(epoch {att.attempt_epoch})"
                        ),
                        details={
                            "attestation_id": att.attestation_id,
                            "gate": att.gate.value,
                            "pinned_tx_id": att.pinned_tx_id,
                            "tx_id": tx_col,
                            "attempt_epoch": att.attempt_epoch,
                            "receipt_hash": att.receipt_hash,
                            "receipt": _to_json(att.receipt),
                            "artifact_count": len(att.artifact_refs),
                        },
                    )
                )

        if ActivityKind.DISPUTE in selected:
            for (did,) in self._db.execute("SELECT id FROM disputes"):
                disp = self.get_dispute(did, now=now)
                if disp is None:
                    continue
                keep(
                    ActivityItem(
                        id=f"dispute:{disp.dispute_id}:opened",
                        timestamp=disp.opened_at,
                        kind=ActivityKind.DISPUTE,
                        actor_id="redacted"
                        if did in reader.get().private_disputes
                        else disp.opened_by,
                        direction_id=disp.direction_id,
                        node_id=disp.node_id,
                        lease_id=None,
                        dispute_id=disp.dispute_id,
                        summary=(
                            f"Dispute {disp.dispute_id} opened on {disp.node_id} "
                            f"({disp.reason_code})"
                        ),
                        details={
                            "action": "opened",
                            "dispute_id": disp.dispute_id,
                            "status": disp.status.value,
                            "target_tx_id": disp.target_tx_id,
                            "reason_code": disp.reason_code,
                            "rationale": disp.rationale,
                            "expires_at": disp.expires_at,
                        },
                    )
                )
                if disp.resolved_at is not None:
                    keep(
                        ActivityItem(
                            id=f"dispute:{disp.dispute_id}:resolved",
                            timestamp=disp.resolved_at,
                            kind=ActivityKind.DISPUTE,
                            actor_id=disp.resolved_by,
                            direction_id=disp.direction_id,
                            node_id=disp.node_id,
                            lease_id=None,
                            dispute_id=disp.dispute_id,
                            summary=(
                                f"Dispute {disp.dispute_id} resolved as "
                                f"{disp.status.value}"
                            ),
                            details={
                                "action": "resolved",
                                "dispute_id": disp.dispute_id,
                                "status": disp.status.value,
                                "target_tx_id": disp.target_tx_id,
                                "resolution_reason_code": disp.resolution_reason_code,
                                "resolution_tx_ids": list(disp.resolution_tx_ids),
                            },
                        )
                    )

        if ActivityKind.LEASE in selected:
            for raw, comp, inv in self._db.execute(
                "SELECT data,completed,invalidated FROM leases"
            ):
                ls = self._lease_summary(raw, comp, inv, now)
                keep(
                    ActivityItem(
                        id=f"lease:{ls.lease_id}:claimed",
                        timestamp=ls.claimed_at,
                        kind=ActivityKind.LEASE,
                        actor_id=ls.actor_id,
                        direction_id=ls.direction_id,
                        node_id=ls.node_id,
                        lease_id=ls.lease_id,
                        dispute_id=ls.dispute_id,
                        summary=(
                            f"{ls.work_kind.value} lease claimed by {ls.actor_id} "
                            f"({ls.worker_id})"
                        ),
                        details={
                            "action": "claimed",
                            "work_kind": ls.work_kind.value,
                            "worker_id": ls.worker_id,
                            "pinned_tx_id": ls.pinned_tx_id,
                            "lease_until": ls.lease_until,
                            "stage_deadline": ls.stage_deadline,
                            "completed": ls.completed,
                            "status": ls.status.value,
                        },
                    )
                )
                if ls.invalidated_at is not None:
                    keep(
                        ActivityItem(
                            id=f"lease:{ls.lease_id}:invalidated",
                            timestamp=ls.invalidated_at,
                            kind=ActivityKind.LEASE,
                            actor_id=ls.actor_id,
                            direction_id=ls.direction_id,
                            node_id=ls.node_id,
                            lease_id=ls.lease_id,
                            dispute_id=ls.dispute_id,
                            summary=(
                                f"{ls.work_kind.value} lease {ls.lease_id} invalidated"
                            ),
                            details={
                                "action": "invalidated",
                                "work_kind": ls.work_kind.value,
                                "worker_id": ls.worker_id,
                                "pinned_tx_id": ls.pinned_tx_id,
                                "invalidated_at": ls.invalidated_at,
                                "status": ls.status.value,
                            },
                        )
                    )

        if ActivityKind.DIRECTION_EVENT in selected:
            if direction_id is None:
                de_rows = self._db.execute(
                    "SELECT direction_id,seq,kind,actor_id,timestamp,data "
                    "FROM direction_events"
                )
            else:
                de_rows = self._db.execute(
                    "SELECT direction_id,seq,kind,actor_id,timestamp,data "
                    "FROM direction_events WHERE direction_id=?",
                    (direction_id,),
                )
            for did, seq, kind_str, aid, ts, raw in de_rows:
                parsed: JsonObject = json.loads(raw)
                if kind_str == DirectionEventKind.CONFIG_UPDATED.value:
                    changed = parsed.get("changed_fields")
                    label = (
                        ", ".join(str(c) for c in changed)
                        if isinstance(changed, list) and changed
                        else "no changes"
                    )
                    summary = f"Direction {did} config updated ({label})"
                else:
                    summary = f"Direction {did} {kind_str.lower()}"
                keep(
                    ActivityItem(
                        id=f"direction_event:{did}:{seq:06d}",
                        timestamp=ts,
                        kind=ActivityKind.DIRECTION_EVENT,
                        actor_id=aid,
                        direction_id=did,
                        node_id=None,
                        lease_id=None,
                        dispute_id=None,
                        summary=summary,
                        details={"event_kind": kind_str, "seq": seq, **parsed},
                    )
                )

        if ActivityKind.FRICTION in selected:
            for fe in friction_entries:
                if fe.kind == FrictionKind.LEASE_RELEASED:
                    summary = f"Lease {fe.lease_id} released: {fe.message}"
                else:
                    code_str = fe.error_code or "ERROR"
                    summary = f"HTTP {fe.status_code} {code_str} {fe.method} {fe.path}"
                keep(
                    ActivityItem(
                        id=f"friction:{fe.id}",
                        timestamp=fe.timestamp,
                        kind=ActivityKind.FRICTION,
                        actor_id=fe.actor_id,
                        direction_id=fe.direction_id,
                        node_id=fe.node_id,
                        lease_id=fe.lease_id,
                        dispute_id=None,
                        summary=summary,
                        details=fe.to_dict(),
                    )
                )

        canonical_kinds = tuple(sorted(k.value for k in selected))
        query: _Query = (
            "activity",
            direction_id,
            actor_id,
            canonical_kinds,
            since,
            order.value,
        )
        if order == MetricOrder.ASC:
            return _page(
                items,
                cursor,
                limit,
                query,
                lambda item: (False, item.timestamp, item.id),
            )
        return _page(
            items,
            cursor,
            limit,
            query,
            lambda item: (False, -item.timestamp, item.id),
        )

    @_read
    def list_actors(
        self,
        *,
        direction_id: str | None = None,
        friction_entries: Sequence[FrictionEvent] = (),
    ) -> tuple[ActorSummary, ...]:
        """Aggregate per-actor activity counts across DB tables and friction."""
        stats: dict[str, _ActorCounts] = {}

        def bucket(aid: str, ts: float) -> _ActorCounts:
            acc = stats.get(aid)
            if acc is None:
                acc = _ActorCounts()
                stats[aid] = acc
            acc.see(ts)
            return acc

        if direction_id is None:
            ev_rows = self._db.execute(
                "SELECT node,data FROM events "
                "WHERE node NOT IN (SELECT node_id FROM canary_items)"
            )
        else:
            ev_rows = self._db.execute(
                "SELECT e.node,e.data FROM events e JOIN nodes n ON n.id=e.node "
                "WHERE n.direction=? "
                "AND e.node NOT IN (SELECT node_id FROM canary_items)",
                (direction_id,),
            )
        for nid, raw in ev_rows:
            if reader.get().hide_activity(nid):
                continue
            ev = _load(raw)
            bucket(ev.actor_id, ev.timestamp).event_count += 1

        if direction_id is None:
            de_rows = self._db.execute(
                "SELECT actor_id,timestamp FROM direction_events"
            )
        else:
            de_rows = self._db.execute(
                "SELECT actor_id,timestamp FROM direction_events WHERE direction_id=?",
                (direction_id,),
            )
        for aid, ts in de_rows:
            bucket(aid, ts).event_count += 1

        for (raw,) in self._db.execute("SELECT data FROM leases"):
            lease = _load(raw)
            if reader.get().hide_activity(lease.node_id, lease.lease_id):
                continue
            if direction_id is None or lease.direction_id == direction_id:
                bucket(lease.actor_id, lease.claimed_at).lease_count += 1

        for (raw,) in self._db.execute("SELECT data FROM stage_attestations"):
            att = _load(raw)
            if reader.get().hide_activity(att.node_id, att.lease_id):
                continue
            if direction_id is None or att.direction_id == direction_id:
                bucket(att.actor_id, att.submitted_at).attestation_count += 1

        for (raw,) in self._db.execute("SELECT data FROM disputes"):
            disp = _load(raw)
            if reader.get().hide_activity(disp.node_id):
                continue
            if direction_id is not None and disp.direction_id != direction_id:
                continue
            bucket(disp.opened_by, disp.opened_at).dispute_count += 1
            if disp.resolved_by is not None and disp.resolved_at is not None:
                bucket(disp.resolved_by, disp.resolved_at).dispute_count += 1

        for fe in friction_entries:
            if reader.get().hide_activity(fe.node_id, fe.lease_id):
                continue
            if direction_id is not None and fe.direction_id != direction_id:
                continue
            bucket(fe.actor_id, fe.timestamp).friction_count += 1

        summaries = [
            ActorSummary(
                actor_id=aid,
                event_count=acc.event_count,
                lease_count=acc.lease_count,
                attestation_count=acc.attestation_count,
                dispute_count=acc.dispute_count,
                friction_count=acc.friction_count,
                last_seen_at=acc.last_seen_at,
            )
            for aid, acc in stats.items()
        ]
        summaries.sort(
            key=lambda s: (
                -(s.last_seen_at if s.last_seen_at is not None else -math.inf),
                s.actor_id,
            )
        )
        return tuple(summaries)

    @_read
    def list_admin_direction_ids(self, actor_id: str) -> tuple[str, ...]:
        """Return sorted Direction IDs with authoritative DB-stored admin ownership.

        Untrusted `config.metadata["admin_actor_ids"]` is intentionally ignored so
        `GET /api/v1/me` stays strictly aligned with `AuthPolicy.authorize` until a
        privileged `direction_admins` table replaces static bearer tokens.
        """
        return ()
