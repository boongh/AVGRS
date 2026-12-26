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

import hashlib
import json
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol, runtime_checkable

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from avgrs.core.metrics import extract_indexed_metrics
from avgrs.core.projection import project
from avgrs.core.types import (
    ACTIVE_STAGES,
    ArtifactRef,
    GateType,
    IndexedMetricSpec,
    InformationalEdge,
    InformationalRelation,
    JsonObject,
    JsonValue,
    NodeEvent,
    NodeRejectedEvent,
    NodeStage,
    ProjectedNode,
    StageAdvancedEvent,
    TxVoidedEvent,
)
from avgrs.protocol.errors import ApiErrorCode
from avgrs.protocol.schemas import (
    AuditVerdict,
    DisputeStatus,
    DisputeVerdict,
    MetricAggregation,
)
from avgrs.service.adapters import (
    ArtifactSlotSpec,
    DirectionRecord,
    DisputeRecord,
    StageAttestation,
    WorkKind,
    lease_actor_eligibility_error,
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
    history: tuple[NodeEvent, ...] = ()
    slot_idx: int = 0
    shadow: bool = False
    has_tiebreaker: bool = True


@dataclass(frozen=True, slots=True)
class DeterministicVerificationContext:
    """Pure context passed to an optional Direction-specific deterministic verifier."""

    direction: DirectionRecord
    projected_node: ProjectedNode
    node_payload: JsonObject
    evidence_attestations: tuple[StageAttestation, ...]
    gate_type: GateType
    submission: GateSubmission


@runtime_checkable
class DeterministicVerifier(Protocol):
    """Callable deterministic verifier returning an error message or `None`."""

    def __call__(self, ctx: DeterministicVerificationContext) -> str | None:
        """Return an error string to reject the submission, or `None` to allow it."""
        ...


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
    values: dict[str, list[float]] = defaultdict(list)
    for payload in evidence_payloads:
        for key, value in extract_indexed_metrics(payload, specs).items():
            values[key].append(value)

    def median(xs: list[float]) -> float:
        # A direct sum of the two middle floats can overflow for finite inputs.
        ordered = sorted(xs)
        mid = len(xs) // 2
        if len(xs) % 2:
            return ordered[mid]
        return statistics.mean(ordered[mid - 1 : mid + 1])

    functions = {
        MetricAggregation.MEDIAN: median,
        MetricAggregation.MEAN: statistics.mean,
        MetricAggregation.MIN: min,
        MetricAggregation.MAX: max,
    }
    return {
        name: functions[(aggregations or {}).get(name, MetricAggregation.MEDIAN)](xs)
        for name, xs in values.items()
    }


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def valid_payload(schema: JsonObject, value: JsonValue) -> bool:
    # An empty registry permits local definitions without fetching remote schemas.
    try:
        Draft202012Validator(schema, registry=Registry()).validate(value)
    except (ValidationError, Unresolvable, RecursionError):
        return False
    return True


def slot_error(
    slots: Sequence[ArtifactSlotSpec], refs: Sequence[ArtifactRef]
) -> ApiErrorCode | None:
    remaining = {slot.name: slot for slot in slots}
    for ref in refs:
        slot = remaining.pop(ref.slot, None)
        if slot is None:
            return ApiErrorCode.SCHEMA_VALIDATION_FAILED
        if ref.media_type != slot.media_type:
            return ApiErrorCode.ARTIFACT_MEDIA_TYPE_MISMATCH
        if ref.size_bytes > slot.max_bytes:
            return ApiErrorCode.ARTIFACT_SIZE_EXCEEDED
    if any(slot.required for slot in remaining.values()):
        return ApiErrorCode.SCHEMA_VALIDATION_FAILED
    return None


_PASS_BOOLEAN_RECEIPT_FLAGS: tuple[str, ...] = (
    "match",
    "passed",
    "valid",
    "ok",
    "compatible",
    "correct",
    "is_correct",
    "is_valid",
    "consistent",
    "accurate",
)


def receipt_consistency_error(
    verdict: str, receipt: Mapping[str, object]
) -> str | None:
    """Return an error message if a structured receipt contradicts `verdict` (N1)."""
    if verdict == AuditVerdict.PASS:
        for flag in _PASS_BOOLEAN_RECEIPT_FLAGS:
            if receipt.get(flag) is False:
                return f"Receipt field '{flag}' is false for PASS verdict"
        if receipt.get("verdict") == AuditVerdict.FAIL:
            return "Receipt verdict 'FAIL' contradicts PASS verdict"
    elif verdict == AuditVerdict.FAIL:
        if receipt.get("verdict") == AuditVerdict.PASS:
            return "Receipt verdict 'PASS' contradicts FAIL verdict"
    return None


def _deny(
    reason: str, code: ApiErrorCode = ApiErrorCode.SCHEMA_VALIDATION_FAILED
) -> GateDecision:
    return GateDecision(GateOutcome.DENY, deny_code=code, deny_reason=reason)


def _attest(g: GateInput, gate: GateType, receipt_key: str) -> StageAttestation:
    s = g.incoming_submission
    receipt = s.payload.get(receipt_key)
    return StageAttestation(
        attestation_id="att_" + s.lease_id,
        node_id=g.projected_node.node_id,
        direction_id=g.direction.direction_id,
        pinned_tx_id=s.pinned_tx_id,
        gate=gate,
        actor_id=s.actor_id,
        lease_id=s.lease_id,
        submitted_at=g.now,
        payload=s.payload,
        artifact_refs=s.artifact_refs,
        receipt=receipt,
        receipt_hash=digest(receipt if receipt is not None else s.payload),
        attempt_epoch=g.attempt_epoch,
        slot_idx=g.slot_idx,
    )


def _review(
    g: GateInput, gate: GateType, receipt: str, target: NodeStage
) -> GateDecision:
    s = g.incoming_submission
    verdict = s.payload.get("verdict")
    receipt_obj = s.payload.get(receipt)
    if (
        not isinstance(verdict, str)
        or verdict not in tuple(AuditVerdict)
        or not isinstance(receipt_obj, dict)
    ):
        return _deny("Invalid review verdict or receipt")
    if err := receipt_consistency_error(verdict, receipt_obj):
        return _deny(err, ApiErrorCode.SCHEMA_VALIDATION_FAILED)
    passed = verdict == AuditVerdict.PASS
    if s.informational_edges and (
        not passed
        or target != NodeStage.ACCEPTED
        or any(
            e.relation
            not in (InformationalRelation.SUPPORTS, InformationalRelation.CONTRADICTS)
            for e in s.informational_edges
        )
    ):
        return _deny("Only accepted nodes may emit claims")
    att = _attest(g, gate, receipt)
    common = dict(
        seq=g.next_seq,
        tx_id=g.next_tx_id,
        timestamp=g.now,
        actor_id=s.actor_id,
        from_stage=g.projected_node.base_stage,
        gate=gate,
        gate_receipt_hash=att.receipt_hash,
    )
    if not passed:
        event = NodeRejectedEvent(
            **common, reason_code=s.payload.get("reason_code") or "REVIEW_FAILED"
        )
    else:
        event = StageAdvancedEvent(
            **common,
            to_stage=target,
            stage_ttl_sec=g.direction.config.stage_ttls.for_stage(target)
            if target in ACTIVE_STAGES
            else None,
        )
    edges = tuple(
        replace(e, source_node_id=g.projected_node.node_id, source_tx_id=g.next_tx_id)
        for e in s.informational_edges
    )
    return GateDecision(GateOutcome.COMMIT, (event,), att, edges)


def _metrics(g: GateInput, evidence: Sequence[StageAttestation]) -> dict[str, float]:
    return aggregate_indexed_metrics(
        [a.payload["evidence_payload"] for a in evidence],
        g.direction.indexed_metrics,
        aggregations=g.direction.indexed_metric_aggregations,
    )


class SingleAuditorSemanticGate:
    """Semantic review with optional independent overlap and a deciding vote."""

    @property
    def gate_type(self) -> GateType:
        return GateType.SEMANTIC

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Evaluate `AuditVerdict` (`PASS` | `FAIL`) and `rubric_receipt`."""
        if {
            "rejection_scope",
            "fault_attestation_indices",
        } & gate_input.incoming_submission.payload.keys():
            return _deny("Fault fields require acceptance review")
        g = gate_input
        result = _review(g, self.gate_type, "rubric_receipt", NodeStage.VERIFIED)
        if not g.shadow or result.attestation is None:
            return result
        prior = [
            a
            for a in g.prior_stage_attestations
            if a.gate == GateType.SEMANTIC
            and a.attempt_epoch == g.attempt_epoch
            and a.pinned_tx_id == g.incoming_submission.pinned_tx_id
        ]
        vote = result.attestation
        if any(a.actor_id == vote.actor_id for a in prior):
            return _deny(
                "Audit requires an independent sponsor",
                ApiErrorCode.SELF_ATTESTATION_FORBIDDEN,
            )
        agrees = any(a.payload["verdict"] == vote.payload["verdict"] for a in prior)
        if not prior or (not agrees and g.has_tiebreaker):
            return GateDecision(GateOutcome.PENDING, attestation=vote)
        # Cite the primary on agreement or structural exhaustion. A deciding
        # vote resolves a split, but the public event cites a winning auditor.
        if vote.slot_idx == 0:
            return result
        primary = min(
            prior,
            key=lambda a: (a.payload["verdict"] != vote.payload["verdict"], a.slot_idx),
        )
        submission = replace(
            g.incoming_submission, actor_id=primary.actor_id, payload=primary.payload
        )
        primary_result = _review(
            replace(g, incoming_submission=submission),
            self.gate_type,
            "rubric_receipt",
            NodeStage.VERIFIED,
        )
        return replace(result, events=primary_result.events)


class QuorumEvidenceGate:
    """v0.1 `k`-of-`k` distinct-actor `EvidenceGate`."""

    @property
    def gate_type(self) -> GateType:
        return GateType.EVIDENCE

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Validate evidence schema/slots; `PENDING` until `k` distinct actors.

        Tags emitted attestations with `gate_input.attempt_epoch` (Item 16) and
        counts only preserved attestations from that same `attempt_epoch`.
        """
        g = gate_input
        s = g.incoming_submission
        profile = g.direction.execution_profile
        if error := slot_error(profile.output_slots, s.artifact_refs):
            return _deny("Invalid evidence artifacts", error)
        payload = s.payload.get("evidence_payload")
        if not isinstance(payload, dict) or not valid_payload(
            profile.evidence_schema, payload
        ):
            return _deny("Evidence does not match the Direction schema")
        prior = tuple(
            a
            for a in g.prior_stage_attestations
            if a.attempt_epoch == g.attempt_epoch
            and a.pinned_tx_id == s.pinned_tx_id
            and a.gate == self.gate_type
        )
        if err := lease_actor_eligibility_error(
            work_kind=WorkKind.EVIDENCE_RUN,
            actor_id=s.actor_id,
            direction=g.direction,
            prior_attestations=prior,
            attempt_epoch=g.attempt_epoch,
            pinned_tx_id=s.pinned_tx_id,
        ):
            return _deny(err[1], err[0])
        if len({a.actor_id for a in prior}) != len(prior):
            return _deny(
                "Duplicate evidence contributor",
                ApiErrorCode.SELF_ATTESTATION_FORBIDDEN,
            )
        att = _attest(g, self.gate_type, "receipt")
        evidence = (*prior, att)
        if len(evidence) < g.direction.config.required_evidence_count:
            extract_indexed_metrics(payload, g.direction.indexed_metrics)
            return GateDecision(GateOutcome.PENDING, attestation=att)
        event = StageAdvancedEvent(
            g.next_seq,
            g.next_tx_id,
            g.now,
            s.actor_id,
            NodeStage.VERIFIED,
            NodeStage.EVIDENCED,
            self.gate_type,
            digest([a.receipt_hash for a in evidence]),
            tuple(ref for a in evidence for ref in a.artifact_refs),
            g.direction.config.stage_ttls.evidenced_sec,
        )
        return GateDecision(
            GateOutcome.COMMIT, (event,), att, extracted_metrics=_metrics(g, evidence)
        )


class ReviewerLeaseAcceptanceGate:
    """v0.1 `REVIEWER_LEASE`-only `AcceptanceGate` (no `AUTO_RULE`)."""

    @property
    def gate_type(self) -> GateType:
        return GateType.ACCEPTANCE

    @property
    def policy_mode(self) -> AcceptancePolicyMode:
        return AcceptancePolicyMode.REVIEWER_LEASE

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Enforce anti-self-attestation, validate verdict/edges, aggregate metrics."""
        g = gate_input
        contributors = [
            a for a in g.prior_stage_attestations if a.gate == GateType.EVIDENCE
        ]
        if err := lease_actor_eligibility_error(
            work_kind=WorkKind.ACCEPTANCE_REVIEW,
            actor_id=g.incoming_submission.actor_id,
            direction=g.direction,
            prior_attestations=contributors,
        ):
            return _deny(err[1], err[0])
        payload = g.incoming_submission.payload
        if (
            payload.get("verdict") == "PASS"
            and {"fault_attestation_indices", "rejection_scope"} & payload.keys()
        ):
            return _deny("Fault fields require a rejection")
        if payload.get("verdict") == "FAIL":
            if "rejection_scope" not in payload:
                return _deny("Explicit rejection_scope is required on FAIL")
            if payload.get("rejection_scope") not in (
                "EMPIRICAL_FAILURE",
                "HYPOTHESIS_INVALID",
                "EVIDENCE_INVALID",
                "HYPOTHESIS_AND_EVIDENCE_INVALID",
                "UNDETERMINED",
            ):
                return _deny("Invalid rejection scope")
        indices = payload.get("fault_attestation_indices", [])
        if (
            not isinstance(indices, list)
            or any(
                type(i) is not int or not 0 <= i < len(contributors) for i in indices
            )
            or len(set(indices)) != len(indices)
        ):
            return _deny("Invalid evidence indices")
        decision = _review(g, self.gate_type, "review_receipt", NodeStage.ACCEPTED)
        if decision.outcome == GateOutcome.DENY:
            return decision
        required = (
            2
            if g.projected_node.total_voids
            else g.direction.config.required_acceptance_count
        )
        votes = [
            a
            for a in g.prior_stage_attestations
            if a.gate == GateType.ACCEPTANCE
            and a.attempt_epoch == g.attempt_epoch
            and a.pinned_tx_id == g.incoming_submission.pinned_tx_id
        ]
        if (
            decision.attestation
            and 1 + sum(a.payload["verdict"] == payload["verdict"] for a in votes)
            < required
        ):
            return GateDecision(GateOutcome.PENDING, attestation=decision.attestation)
        if decision.events and isinstance(decision.events[0], StageAdvancedEvent):
            return replace(decision, extracted_metrics=_metrics(g, contributors))
        return decision


class SingleArbiterDisputeGate:
    """v0.1 single-arbiter `DisputeGate`."""

    @property
    def gate_type(self) -> GateType:
        return GateType.DISPUTE

    def evaluate(self, gate_input: GateInput) -> GateDecision:
        """Evaluate `DisputeVerdict` (`UPHOLD_ROLLBACK`, `UPHOLD_KILL`, `DISMISS`)."""
        g = gate_input
        s = g.incoming_submission
        cfg = g.direction.config
        dispute = s.dispute
        verdict = s.payload.get("verdict")
        reason = s.payload.get("reason_code")
        if (
            dispute is None
            or verdict not in tuple(DisputeVerdict)
            or not reason
            or not isinstance(s.payload.get("adjudication_receipt"), dict)
            or "frivolous" in s.payload
            or (
                s.payload.get("dismissal_kind") not in ("GOOD_FAITH", "FRIVOLOUS")
                if verdict == DisputeVerdict.DISMISS
                else "dismissal_kind" in s.payload
            )
        ):
            return _deny("Invalid dispute decision")
        att = _attest(g, self.gate_type, "adjudication_receipt")
        if verdict == DisputeVerdict.DISMISS:
            return GateDecision(
                GateOutcome.COMMIT,
                attestation=att,
                dispute_resolution=DisputeStatus.DISMISSED,
                resolution_reason_code=reason,
            )
        node = g.projected_node
        if node.total_voids >= cfg.max_voids_per_node:
            return _deny("Void cap reached", ApiErrorCode.VOID_LIMIT_REACHED)
        if (
            verdict == DisputeVerdict.UPHOLD_KILL
            and dispute.target_tx_id not in node.active_tx_ids
        ):
            return _deny(
                "A fraud kill must target an active transition",
                ApiErrorCode.INVALID_TRANSITION,
            )
        void = TxVoidedEvent(
            g.next_seq,
            g.next_tx_id,
            g.now,
            s.actor_id,
            dispute.target_tx_id,
            reason,
            att.receipt_hash,
            cooldown_sec=cfg.appeal_cooldown_sec,
        )
        # Replay the proposed void to find the actual restored stage, including
        # appeals that target an earlier undo or redo, before freezing its TTL.
        policy = g.direction.policy()
        restored = project([*(g.history or node.active_chain), void], policy, g.now)
        if restored.base_stage in ACTIVE_STAGES:
            void = replace(
                void,
                restored_stage_ttl_sec=cfg.stage_ttls.for_stage(restored.base_stage),
            )
        events: tuple[NodeEvent, ...] = (void,)
        resolution = DisputeStatus.UPHELD_ROLLBACK
        if verdict == DisputeVerdict.UPHOLD_KILL:
            if not g.secondary_tx_id or restored.base_stage not in ACTIVE_STAGES:
                return _deny(
                    "Cannot reject restored terminal", ApiErrorCode.INVALID_TRANSITION
                )
            reject = NodeRejectedEvent(
                g.next_seq + 1,
                g.secondary_tx_id,
                g.now,
                s.actor_id,
                restored.base_stage,
                GateType.DISPUTE,
                reason,
                att.receipt_hash,
            )
            events = (void, reject)
            resolution = DisputeStatus.UPHELD_KILL
        return GateDecision(
            GateOutcome.COMMIT,
            events,
            att,
            dispute_resolution=resolution,
            resolution_reason_code=reason,
        )


__all__ = [
    "AcceptanceGate",
    "AcceptancePolicyMode",
    "AuditVerdict",
    "DeterministicVerificationContext",
    "DeterministicVerifier",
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
    "receipt_consistency_error",
]
