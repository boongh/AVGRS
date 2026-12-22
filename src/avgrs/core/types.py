"""Immutable domain types for the pure AVGRS core (zero I/O, zero wall-clock)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

type JsonValue = (
    None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
)
type JsonObject = Mapping[str, JsonValue]


class NodeStage(StrEnum):
    """Abstract 6-stage lifecycle for an AVGRS node."""

    PROPOSAL = "PROPOSAL"
    VERIFIED = "VERIFIED"
    EVIDENCED = "EVIDENCED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


ACTIVE_STAGES: frozenset[NodeStage] = frozenset(
    {NodeStage.PROPOSAL, NodeStage.VERIFIED, NodeStage.EVIDENCED}
)
TERMINAL_STAGES: frozenset[NodeStage] = frozenset(
    {NodeStage.ACCEPTED, NodeStage.REJECTED, NodeStage.EXPIRED}
)


class GateType(StrEnum):
    """Black-box judgment gates."""

    SEMANTIC = "SEMANTIC"
    EVIDENCE = "EVIDENCE"
    ACCEPTANCE = "ACCEPTANCE"
    DISPUTE = "DISPUTE"
    REPIN = "REPIN"


class LineageKind(StrEnum):
    """In-direction structural DAG parent arity."""

    NOVEL = "NOVEL"
    EXPLOIT = "EXPLOIT"
    COMBINED = "COMBINED"


class InformationalRelation(StrEnum):
    """Non-tainting informational edge relations."""

    REVISES = "REVISES"
    PORTED_FROM = "PORTED_FROM"
    SUPPORTS = "SUPPORTS"
    CONTRADICTS = "CONTRADICTS"


class EventKind(StrEnum):
    """Append-only node transition log kinds."""

    NODE_CREATED = "NODE_CREATED"
    STAGE_ADVANCED = "STAGE_ADVANCED"
    NODE_REJECTED = "NODE_REJECTED"
    TX_VOIDED = "TX_VOIDED"
    PARENT_REPINNED = "PARENT_REPINNED"


class MetricOrder(StrEnum):
    """Sort direction for Direction-declared indexed metrics."""

    ASC = "asc"
    DESC = "desc"


@dataclass(frozen=True, slots=True)
class StageTTLs:
    """Positive finite TTL durations (seconds) for the three active stages."""

    proposal_sec: float
    verified_sec: float
    evidenced_sec: float

    def for_stage(self, stage: NodeStage) -> float:
        """Return the TTL duration for an active stage."""
        if stage is NodeStage.PROPOSAL:
            return self.proposal_sec
        if stage is NodeStage.VERIFIED:
            return self.verified_sec
        if stage is NodeStage.EVIDENCED:
            return self.evidenced_sec
        raise ValueError(f"Stage {stage!r} is terminal and has no TTL")


@dataclass(frozen=True, slots=True)
class DirectionPolicy:
    """Operational and structural limits governing a Direction's nodes."""

    direction_id: str
    stage_ttls: StageTTLs
    appeal_cooldown_sec: float = 0.0
    max_void_depth: int = 3
    max_voids_per_node: int = 10
    max_structural_parents: int = 2


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    """Content-addressed artifact reference pinned to a named Direction slot."""

    slot: str
    sha256: str
    media_type: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class PinnedParent:
    """Structural parent reference pinning the exact ACCEPTED tx_id depended upon."""

    parent_node_id: str
    parent_tx_id: str


@dataclass(frozen=True, slots=True)
class InformationalEdge:
    """Non-tainting citation or lineage edge pinned to a source transition tx_id."""

    source_node_id: str
    target_node_id: str
    relation: InformationalRelation
    source_tx_id: str
    target_tx_id: str | None = None


@dataclass(frozen=True, slots=True)
class IndexedMetricSpec:
    """Direction-declared RFC 6901 JSON Pointer mapping into evidence payloads."""

    name: str
    pointer: str
    order: MetricOrder


@dataclass(frozen=True, slots=True)
class NodeCreatedEvent:
    """Initial event (seq=1) creating a node in PROPOSAL. Never voidable."""

    seq: int
    tx_id: str
    timestamp: float
    actor_id: str
    node_id: str
    direction_id: str
    lineage_kind: LineageKind
    parents: tuple[PinnedParent, ...]
    payload_hash: str
    input_artifacts: tuple[ArtifactRef, ...] = ()
    stage_ttl_sec: float | None = None
    kind: EventKind = EventKind.NODE_CREATED


@dataclass(frozen=True, slots=True)
class StageAdvancedEvent:
    """Forward stage advance (PROPOSAL->VERIFIED, VERIFIED->EVIDENCED, ACCEPTED)."""

    seq: int
    tx_id: str
    timestamp: float
    actor_id: str
    from_stage: NodeStage
    to_stage: NodeStage
    gate: GateType
    gate_receipt_hash: str
    artifact_refs: tuple[ArtifactRef, ...] = ()
    stage_ttl_sec: float | None = None
    kind: EventKind = EventKind.STAGE_ADVANCED


@dataclass(frozen=True, slots=True)
class NodeRejectedEvent:
    """Terminal rejection via SEMANTIC, ACCEPTANCE, or DISPUTE kill-switch."""

    seq: int
    tx_id: str
    timestamp: float
    actor_id: str
    from_stage: NodeStage
    gate: GateType
    reason_code: str
    gate_receipt_hash: str
    kind: EventKind = EventKind.NODE_REJECTED


@dataclass(frozen=True, slots=True)
class TxVoidedEvent:
    """Dispute Gate overturn performing Undo (pop suffix) or Redo (restore suffix)."""

    seq: int
    tx_id: str
    timestamp: float
    actor_id: str
    target_tx_id: str
    reason_code: str
    gate_receipt_hash: str
    cooldown_sec: float | None = None
    restored_stage_ttl_sec: float | None = None
    kind: EventKind = EventKind.TX_VOIDED


@dataclass(frozen=True, slots=True)
class ParentRepinnedEvent:
    """Replace one acceptance pin on an accepted child after diff review."""

    seq: int
    tx_id: str
    timestamp: float
    actor_id: str
    parent_node_id: str
    old_parent_tx_id: str
    new_parent_tx_id: str
    gate: GateType
    gate_receipt_hash: str
    kind: EventKind = EventKind.PARENT_REPINNED


type NodeEvent = (
    NodeCreatedEvent
    | StageAdvancedEvent
    | NodeRejectedEvent
    | TxVoidedEvent
    | ParentRepinnedEvent
)


def _effective_parents(
    parents: tuple[PinnedParent, ...], active_chain: tuple[NodeEvent, ...]
) -> tuple[PinnedParent, ...]:
    replacements = {
        event.parent_node_id: event.new_parent_tx_id
        for event in active_chain
        if isinstance(event, ParentRepinnedEvent)
    }
    return tuple(
        PinnedParent(
            pin.parent_node_id, replacements.get(pin.parent_node_id, pin.parent_tx_id)
        )
        for pin in parents
    )


@dataclass(frozen=True, slots=True)
class ProjectedNode:
    """Deterministic result of folding a node's event log at timestamp `now`."""

    node_id: str
    direction_id: str
    lineage_kind: LineageKind
    parents: tuple[PinnedParent, ...]
    base_stage: NodeStage
    effective_stage: NodeStage
    active_chain: tuple[NodeEvent, ...]
    active_tx_ids: frozenset[str]
    head_tx_id: str
    redo_stack: tuple[NodeEvent, ...]
    last_void_tx_id: str | None
    void_depth: int
    total_voids: int
    cooldown_until: float | None
    stage_deadline: float | None

    @property
    def effective_parents(self) -> tuple[PinnedParent, ...]:
        """Return the original slots with their active transaction pins folded in."""
        return _effective_parents(self.parents, self.active_chain)


@dataclass(frozen=True, slots=True)
class TaintReport:
    """Derived transitive taint analysis over pinned structural ancestors."""

    tainted: bool
    broken_pins: tuple[tuple[str, PinnedParent], ...]
