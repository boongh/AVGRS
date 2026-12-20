"""Four black-box scientific/adjudication Gates sharing one pure 3-way contract.

No Gate writes directly to database tables. Each Gate evaluates:
    `(direction, projected_node, prior_stage_attestations, incoming_submission)`
and returns `GateDecision(outcome=PENDING | COMMIT | DENY, ...)`.

CRITICAL INVARIANT (Stage 4.2):
`AcceptanceGate` operates strictly via `REVIEWER_LEASE` (`ACCEPTANCE_REVIEW` lease)
with anti-self-attestation (`acceptance_actor_id != evidence_actor_id` by default).
There is NO server-side `AUTO_RULE` mode.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

from avgrs.core.types import (
    ArtifactRef,
    GateType,
    IndexedMetricSpec,
    InformationalEdge,
    JsonObject,
    JsonValue,
    NodeEvent,
    ProjectedNode,
)
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import (
    AuditVerdict,
    DisputeStatus,
    DisputeVerdict,
    MetricAggregation,
)
from avgrs.service.adapters import (
    DirectionRecord,
    DisputeRecord,
    StageAttestation,
)


class GateOutcome(StrEnum):
    """Three-way black-box Gate decision outcome."""

    PENDING = "PENDING"
    COMMIT = "COMMIT"
    DENY = "DENY"


class AcceptancePolicyMode(StrEnum):
    """Acceptance Gate policy mode (`REVIEWER_LEASE` ONLY — no `AUTO_RULE`)."""

    REVIEWER_LEASE = "REVIEWER_LEASE"


@dataclass(frozen=True, slots=True)
class GateSubmission:
    """Incoming lease submission routed into one of the four black-box Gates.

    `payload` holds the work-kind-specific body matching `avgrs.protocol.schemas`:
    - `SEMANTIC_AUDIT`: `{verdict, rubric_receipt, reason_code?}`
    - `EVIDENCE_RUN`: `{evidence_payload, receipt?}` (+ `artifact_refs` outputs)
    - `ACCEPTANCE_REVIEW`: `{verdict, review_receipt, reason_code?}` (+ edges)
    - `DISPUTE_REVIEW`: `{verdict, reason_code, adjudication_receipt}`
    """

    lease_id: str
    actor_id: str
    pinned_tx_id: str
    payload: JsonObject
    artifact_refs: tuple[ArtifactRef, ...] = ()
    informational_edges: tuple[InformationalEdge, ...] = ()
    dispute: DisputeRecord | None = None


@dataclass(frozen=True, slots=True)
class GateInput:
    """Pure input tuple passed to every Gate's `evaluate(...)` method.

    `attempt_epoch` (>= 1) identifies the node's current stage attempt (Item 16):
    `prior_stage_attestations` must only include committed attestations matching
    this `attempt_epoch`.
    """

    direction: DirectionRecord
    projected_node: ProjectedNode
    prior_stage_attestations: tuple[StageAttestation, ...]
    incoming_submission: GateSubmission
    now: float
    next_seq: int
    next_tx_id: str
    secondary_tx_id: str | None = None
    attempt_epoch: int = 1


@dataclass(frozen=True, slots=True)
class GateDecision:
    """Pure 3-way decision returned by a Gate to `AvgrsService`.

    - `PENDING`: record `attestation` in `stage_attestations`; stage does not advance.
    - `COMMIT`: atomically append `events` (and optional `attestation`, accepted
      `SUPPORTS`/`CONTRADICTS` edges, `extracted_metrics`, or `dispute_resolution`).
    - `DENY`: reject submission with canonical `ApiErrorCode` (`4xx`, no write).
    """

    outcome: GateOutcome
    events: tuple[NodeEvent, ...] = ()
    attestation: StageAttestation | None = None
    accepted_informational_edges: tuple[InformationalEdge, ...] = ()
    extracted_metrics: Mapping[str, float] = field(default_factory=dict)
    dispute_resolution: DisputeStatus | None = None
    resolution_reason_code: str | None = None
    deny_code: ApiErrorCode | None = None
    deny_reason: str | None = None
    deny_details: JsonObject = field(default_factory=dict)


@runtime_checkable
class LifecycleGate(Protocol):
    """Shared pure signature for all four AVGRS scientific/adjudication Gates."""

    @property
    def gate_type(self) -> GateType:
        """Return which of the four Gates this implementation handles."""
        ...

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Purely evaluate `gate_input` and return `PENDING`, `COMMIT`, or `DENY`."""
        ...


@runtime_checkable
class SemanticGate(LifecycleGate, Protocol):
    """Semantic Gate (`PROPOSAL -> VERIFIED | REJECTED`, `SEMANTIC_AUDIT` lease).

    v0.1: single Auditor submits `{verdict: AuditVerdict, rubric_receipt, reason_code?}`
    -> immediate `COMMIT` (`STAGE_ADVANCED -> VERIFIED` or `NODE_REJECTED`).
    """


@runtime_checkable
class EvidenceGate(LifecycleGate, Protocol):
    """Evidence Gate (`VERIFIED -> EVIDENCED`, `EVIDENCE_RUN` lease).

    Validates `output_slots` + `evidence_schema` and supports multi-evidencer
    replication (`required_evidence_count = k >= 1`) natively via `PENDING -> COMMIT`
    across distinct `actor_id`s. Candidate failures submit empirical evidence rather
    than skipping straight to `REJECTED` (preserving Stage Isolation).

    Item 16 (`attempt_epoch` & Temporary Ancestor Quarantine):
    - Each emitted `StageAttestation` records `gate_input.attempt_epoch`.
    - Committed `PENDING` attestations are preserved during temporary ancestor
      quarantine (while active stage-advancing leases are invalidated per Item 15,
      new claims/submissions are blocked during quarantine, and `stage_deadline`
      continues ticking).
    - Upon ancestor `Redo` before expiry, evaluation resumes toward quorum using the
      preserved attestations matching `attempt_epoch`; original contributors remain
      excluded from submitting again for the same `attempt_epoch`.
    - Own-stage rollback increments `attempt_epoch`, invalidating prior partial
      attestations.
    """


@runtime_checkable
class AcceptanceGate(LifecycleGate, Protocol):
    """Acceptance Gate (`EVIDENCED -> ACCEPTED | REJECTED`) — `REVIEWER_LEASE` ONLY.

    No server-side `AUTO_RULE` is permitted: an untrusted Evidencer must never be
    able to self-accept forged metrics or bogus output. Automated domains use an
    independent re-verification bot holding an `ACCEPTANCE_REVIEW` lease.
    Enforces `acceptance_actor_id != evidence_actor_id` (`SELF_ATTESTATION_FORBIDDEN`)
    unless the Direction explicitly enables `allow_self_attestation` for local dev.
    Extracts and aggregates `indexed_metrics` across contributing evidence payloads
    via `aggregate_indexed_metrics` (Item 17).
    """

    @property
    def policy_mode(self) -> AcceptancePolicyMode:
        """Always `AcceptancePolicyMode.REVIEWER_LEASE`."""
        ...


@runtime_checkable
class DisputeGate(LifecycleGate, Protocol):
    """Dispute Gate (`Dispute OPEN -> UPHELD_ROLLBACK | UPHELD_KILL | DISMISSED`).

    v0.1: single Direction Admin / Trusted Arbiter claims a `DISPUTE_REVIEW` lease
    and submits `{verdict: DisputeVerdict, reason_code, adjudication_receipt}`:
    - `UPHOLD_ROLLBACK`: `COMMIT` emitting `[TxVoidedEvent]` (undo or redo).
    - `UPHOLD_KILL`: `COMMIT` emitting `[TxVoidedEvent, NodeRejectedEvent]` atomically
      (Fraud Kill-Switch bypassing `appeal_cooldown_sec`).
    - `DISMISS`: `COMMIT` closing the dispute as `DISMISSED` with `events=()`.

    Item 19: Any new `TX_VOIDED` enforces strict `total_voids <
    current_policy.max_voids_per_node` (`VOID_LIMIT_REACHED`). Lowering
    `max_voids_per_node` below `total_voids` transitions all `OPEN` disputes on the
    node (blocking both `UPHOLD_ROLLBACK` and `UPHOLD_KILL` uniformly) to
    `SUPERSEDED` and invalidates their `DISPUTE_REVIEW` leases.
    """


@dataclass(frozen=True, slots=True)
class GateRegistry:
    """Container holding the four active black-box Gate implementations."""

    semantic: SemanticGate
    evidence: EvidenceGate
    acceptance: AcceptanceGate
    dispute: DisputeGate

    def for_type(self, gate_type: GateType) -> LifecycleGate:
        """Return the Gate instance corresponding to `gate_type`."""
        if gate_type is GateType.SEMANTIC:
            return self.semantic
        if gate_type is GateType.EVIDENCE:
            return self.evidence
        if gate_type is GateType.ACCEPTANCE:
            return self.acceptance
        return self.dispute


def aggregate_indexed_metrics(
    evidence_payloads: Sequence[JsonValue],
    specs: Sequence[IndexedMetricSpec],
    *,
    aggregations: Mapping[str, MetricAggregation] | None = None,
) -> dict[str, float]:
    """Aggregate Direction-declared indexed metrics across evidence payloads (M2-I).

    Item 17 contract:
    - Supports `MetricAggregation` (`MEDIAN`, `MEAN`, `MIN`, `MAX`), defaulting to
      `MetricAggregation.MEDIAN` when a metric name is absent from `aggregations`.
    - Extracts values per payload using locked M1 rules
      (`avgrs.core.metrics.extract_indexed_metrics`: valid RFC 6901 pointers,
      rejecting booleans, non-numeric values, and non-finite floats with
      `CoreError(INVALID_POINTER)`).
    - Aggregates ONLY present, non-null numeric values per declared metric (omits
      missing keys and `null` values; NEVER substitutes `0`).
    - Leaves a metric unindexed (omitted from the returned dict) if all contributing
      payloads omit it or supply `null`. Required metric presence is enforced via
      `evidence_schema`.
    - For an even number of present observations, `MEDIAN` is the arithmetic mean of
      the two middle values.
    """
    _ = (evidence_payloads, specs, aggregations)
    raise NotImplementedError("M2-I: implement aggregate_indexed_metrics")


# -- Documented M2-I v0.1 Placeholder Gate Stubs -----------------------------------


class SingleAuditorSemanticGate:
    """v0.1 single-auditor `SemanticGate` stub for M2-I."""

    @property
    def gate_type(self) -> GateType:
        return GateType.SEMANTIC

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Evaluate `AuditVerdict` (`PASS` | `FAIL`) and `rubric_receipt`."""
        raise NotImplementedError("M2-I: implement SingleAuditorSemanticGate.evaluate")


class QuorumEvidenceGate:
    """v0.1 `k`-of-`k` distinct-actor `EvidenceGate` stub for M2-I."""

    @property
    def gate_type(self) -> GateType:
        return GateType.EVIDENCE

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Validate evidence schema/slots; `PENDING` until `k` distinct actors.

        Tags emitted attestations with `gate_input.attempt_epoch` (Item 16) and
        counts only preserved attestations from that same `attempt_epoch`.
        """
        raise NotImplementedError("M2-I: implement QuorumEvidenceGate.evaluate")


class ReviewerLeaseAcceptanceGate:
    """v0.1 `REVIEWER_LEASE`-only `AcceptanceGate` stub for M2-I (no `AUTO_RULE`)."""

    @property
    def gate_type(self) -> GateType:
        return GateType.ACCEPTANCE

    @property
    def policy_mode(self) -> AcceptancePolicyMode:
        return AcceptancePolicyMode.REVIEWER_LEASE

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Enforce anti-self-attestation, validate verdict/edges, aggregate metrics."""
        raise NotImplementedError(
            "M2-I: implement ReviewerLeaseAcceptanceGate.evaluate"
        )


class SingleArbiterDisputeGate:
    """v0.1 single-arbiter `DisputeGate` stub for M2-I."""

    @property
    def gate_type(self) -> GateType:
        return GateType.DISPUTE

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Evaluate `DisputeVerdict` (`UPHOLD_ROLLBACK`, `UPHOLD_KILL`, `DISMISS`)."""
        raise NotImplementedError("M2-I: implement SingleArbiterDisputeGate.evaluate")


__all__ = [
    "AcceptanceGate",
    "AcceptancePolicyMode",
    "AuditVerdict",
    "DisputeGate",
    "DisputeVerdict",
    "EvidenceGate",
    "GateDecision",
    "GateInput",
    "GateOutcome",
    "GateRegistry",
    "GateSubmission",
    "LifecycleGate",
    "MetricAggregation",
    "QuorumEvidenceGate",
    "ReviewerLeaseAcceptanceGate",
    "SemanticGate",
    "SingleArbiterDisputeGate",
    "SingleAuditorSemanticGate",
    "aggregate_indexed_metrics",
]
