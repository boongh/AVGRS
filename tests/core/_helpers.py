"""Shared factory helpers for the locked M1-T pure core test suite."""

from __future__ import annotations

from collections.abc import Sequence

from avgrs.core import (
    ArtifactRef,
    DirectionPolicy,
    GateType,
    LineageKind,
    NodeCreatedEvent,
    NodeEvent,
    NodeRejectedEvent,
    NodeStage,
    PinnedParent,
    StageAdvancedEvent,
    StageTTLs,
    TxVoidedEvent,
)


def make_policy(
    direction_id: str = "dir_alpha",
    *,
    proposal_sec: float = 100.0,
    verified_sec: float = 200.0,
    evidenced_sec: float = 300.0,
    appeal_cooldown_sec: float = 0.0,
    max_void_depth: int = 3,
    max_voids_per_node: int = 10,
    max_structural_parents: int = 2,
) -> DirectionPolicy:
    return DirectionPolicy(
        direction_id=direction_id,
        stage_ttls=StageTTLs(
            proposal_sec=proposal_sec,
            verified_sec=verified_sec,
            evidenced_sec=evidenced_sec,
        ),
        appeal_cooldown_sec=appeal_cooldown_sec,
        max_void_depth=max_void_depth,
        max_voids_per_node=max_voids_per_node,
        max_structural_parents=max_structural_parents,
    )


def make_created(
    *,
    node_id: str = "node_1",
    direction_id: str = "dir_alpha",
    tx_id: str = "tx_1",
    timestamp: float = 10.0,
    actor_id: str = "actor_proposer",
    lineage_kind: LineageKind = LineageKind.NOVEL,
    parents: Sequence[PinnedParent] = (),
    payload_hash: str = "a" * 64,
    input_artifacts: Sequence[ArtifactRef] = (),
    stage_ttl_sec: float | None = None,
    seq: int = 1,
) -> NodeCreatedEvent:
    return NodeCreatedEvent(
        seq=seq,
        tx_id=tx_id,
        timestamp=timestamp,
        actor_id=actor_id,
        node_id=node_id,
        direction_id=direction_id,
        lineage_kind=lineage_kind,
        parents=tuple(parents),
        payload_hash=payload_hash,
        input_artifacts=tuple(input_artifacts),
        stage_ttl_sec=stage_ttl_sec,
    )


def make_advance(
    seq: int,
    tx_id: str,
    timestamp: float,
    from_stage: NodeStage,
    to_stage: NodeStage,
    gate: GateType,
    *,
    actor_id: str = "actor_gate",
    gate_receipt_hash: str = "b" * 64,
    artifact_refs: Sequence[ArtifactRef] = (),
    stage_ttl_sec: float | None = None,
) -> StageAdvancedEvent:
    return StageAdvancedEvent(
        seq=seq,
        tx_id=tx_id,
        timestamp=timestamp,
        actor_id=actor_id,
        from_stage=from_stage,
        to_stage=to_stage,
        gate=gate,
        gate_receipt_hash=gate_receipt_hash,
        artifact_refs=tuple(artifact_refs),
        stage_ttl_sec=stage_ttl_sec,
    )


def make_reject(
    seq: int,
    tx_id: str,
    timestamp: float,
    from_stage: NodeStage,
    gate: GateType,
    *,
    actor_id: str = "actor_gate",
    reason_code: str = "RUBRIC_FAIL",
    gate_receipt_hash: str = "c" * 64,
) -> NodeRejectedEvent:
    return NodeRejectedEvent(
        seq=seq,
        tx_id=tx_id,
        timestamp=timestamp,
        actor_id=actor_id,
        from_stage=from_stage,
        gate=gate,
        reason_code=reason_code,
        gate_receipt_hash=gate_receipt_hash,
    )


def make_void(
    seq: int,
    tx_id: str,
    timestamp: float,
    target_tx_id: str,
    *,
    actor_id: str = "actor_arbiter",
    reason_code: str = "DISPUTE_UPHELD",
    gate_receipt_hash: str = "d" * 64,
    cooldown_sec: float | None = None,
    restored_stage_ttl_sec: float | None = None,
) -> TxVoidedEvent:
    return TxVoidedEvent(
        seq=seq,
        tx_id=tx_id,
        timestamp=timestamp,
        actor_id=actor_id,
        target_tx_id=target_tx_id,
        reason_code=reason_code,
        gate_receipt_hash=gate_receipt_hash,
        cooldown_sec=cooldown_sec,
        restored_stage_ttl_sec=restored_stage_ttl_sec,
    )


def make_accepted_log(
    node_id: str = "node_1",
    *,
    direction_id: str = "dir_alpha",
    prefix: str = "tx",
    t0: float = 10.0,
    lineage_kind: LineageKind = LineageKind.NOVEL,
    parents: Sequence[PinnedParent] = (),
) -> list[NodeEvent]:
    """Build a valid 4-event log reaching ACCEPTED at `f'{prefix}_4'`."""
    return [
        make_created(
            node_id=node_id,
            direction_id=direction_id,
            tx_id=f"{prefix}_1",
            timestamp=t0,
            lineage_kind=lineage_kind,
            parents=parents,
        ),
        make_advance(
            2,
            f"{prefix}_2",
            t0 + 10.0,
            NodeStage.PROPOSAL,
            NodeStage.VERIFIED,
            GateType.SEMANTIC,
        ),
        make_advance(
            3,
            f"{prefix}_3",
            t0 + 20.0,
            NodeStage.VERIFIED,
            NodeStage.EVIDENCED,
            GateType.EVIDENCE,
        ),
        make_advance(
            4,
            f"{prefix}_4",
            t0 + 30.0,
            NodeStage.EVIDENCED,
            NodeStage.ACCEPTED,
            GateType.ACCEPTANCE,
        ),
    ]
