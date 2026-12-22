"""Structural DAG validation, derived transitive TAINTED, and informational edges."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping, Sequence

from .errors import CoreError, CoreErrorCode
from .types import (
    DirectionPolicy,
    InformationalEdge,
    InformationalRelation,
    LineageKind,
    NodeStage,
    PinnedParent,
    ProjectedNode,
    StageAdvancedEvent,
    TaintReport,
)


def _is_active_acceptance(node: ProjectedNode | None, tx_id: str) -> bool:
    if node is None or tx_id not in node.active_tx_ids:
        return False
    return any(
        event.tx_id == tx_id
        and isinstance(event, StageAdvancedEvent)
        and event.to_stage == NodeStage.ACCEPTED
        for event in node.active_chain
    )


def _walk_pins(
    roots: Sequence[str], projections: Mapping[str, ProjectedNode]
) -> Iterator[tuple[str, PinnedParent]]:
    """Visit each node once, breadth-first, preserving declared parent order."""
    pending = deque(roots)
    seen = set(roots)
    while pending:
        child_id = pending.popleft()
        for pin in projections[child_id].effective_parents:
            yield child_id, pin
            parent_id = pin.parent_node_id
            if parent_id not in seen and parent_id in projections:
                seen.add(parent_id)
                pending.append(parent_id)


def compute_taint(
    node_id: str,
    projections: Mapping[str, ProjectedNode],
) -> TaintReport:
    """Derive transitive TAINTED status across a node's pinned structural lineage.

    Rules:
    - If `node_id` is not in `projections`, raise `CoreError(INVALID_LINEAGE)`.
    - Walk effective structural pins (`PinnedParent`) recursively with cycle guard
      (visited set). Never traverse informational edges.
    - A structural pin `(parent_node_id, parent_tx_id)` on `child_id` is valid iff:
      1. `parent_node_id` exists in `projections`,
      2. `parent_tx_id` is in `parent.active_tx_ids`, AND
      3. the event with `tx_id == parent_tx_id` in `parent.active_chain` is a
         `StageAdvancedEvent` with `to_stage == NodeStage.ACCEPTED`.
    - Collect every broken `(child_id, pin)` pair in deterministic traversal order
      into `TaintReport.broken_pins`.
    - `tainted` is `True` iff `len(broken_pins) > 0`.
    """
    if node_id not in projections:
        raise CoreError(CoreErrorCode.INVALID_LINEAGE, f"Unknown node {node_id!r}")
    broken = tuple(
        (child_id, pin)
        for child_id, pin in _walk_pins([node_id], projections)
        if not _is_active_acceptance(
            projections.get(pin.parent_node_id), pin.parent_tx_id
        )
    )
    return TaintReport(tainted=bool(broken), broken_pins=broken)


def validate_structural_parents(
    node_id: str,
    direction_id: str,
    lineage_kind: LineageKind,
    parents: Sequence[PinnedParent],
    projections: Mapping[str, ProjectedNode],
    policy: DirectionPolicy,
) -> None:
    """Validate structural parent preconditions at NODE_CREATED.

    Required checks (in clear error-code priority):
    1. Arity matches `lineage_kind`:
       - `NOVEL`: `len(parents) == 0`
       - `EXPLOIT`: `len(parents) == 1`
       - `COMBINED`: `len(parents) == 2`
       and `len(parents) <= policy.max_structural_parents`.
       Otherwise raise `CoreError(INVALID_LINEAGE)`.
    2. No self-parent (`p.parent_node_id == node_id`) and no duplicate parent IDs
       (`len({p.parent_node_id for p in parents}) == len(parents)`).
       Otherwise raise `CoreError(INVALID_LINEAGE)`.
    3. Every `p.parent_node_id` exists in `projections`
       (else `CoreError(PARENT_NOT_ACCEPTED)`).
    4. Direction Isolation: every parent's `direction_id == direction_id` and
       `direction_id == policy.direction_id` (else `CoreError(INVALID_LINEAGE)`).
    5. Parent acceptance pin: every parent has `effective_stage == NodeStage.ACCEPTED`,
       `p.parent_tx_id in parent.active_tx_ids`, and the active event for
       `p.parent_tx_id` is a `StageAdvancedEvent` with `to_stage == NodeStage.ACCEPTED`
       (else `CoreError(PARENT_NOT_ACCEPTED)`).
    6. Parent untainted: `compute_taint(p.parent_node_id, projections).tainted` is
       `False` (else `CoreError(PARENT_TAINTED)`).
    7. Acyclicity check: `node_id` must not appear as an ancestor of any parent
       (else `CoreError(INVALID_LINEAGE)`).
    """
    arity = {LineageKind.NOVEL: 0, LineageKind.EXPLOIT: 1, LineageKind.COMBINED: 2}
    if (
        len(parents) != arity.get(lineage_kind)
        or len(parents) > policy.max_structural_parents
    ):
        raise CoreError(
            CoreErrorCode.INVALID_LINEAGE, "Invalid structural parent count"
        )

    parent_ids = [pin.parent_node_id for pin in parents]
    if node_id in parent_ids or len(set(parent_ids)) != len(parent_ids):
        raise CoreError(CoreErrorCode.INVALID_LINEAGE, "Self or duplicate parent")
    if any(pid not in projections for pid in parent_ids):
        raise CoreError(CoreErrorCode.PARENT_NOT_ACCEPTED, "Missing structural parent")
    if direction_id != policy.direction_id or any(
        projections[pid].direction_id != direction_id for pid in parent_ids
    ):
        raise CoreError(CoreErrorCode.INVALID_LINEAGE, "Direction mismatch")
    for pin in parents:
        parent = projections[pin.parent_node_id]
        if parent.effective_stage != NodeStage.ACCEPTED or not _is_active_acceptance(
            parent, pin.parent_tx_id
        ):
            raise CoreError(CoreErrorCode.PARENT_NOT_ACCEPTED, "Invalid acceptance pin")

    # A broken pin takes priority over a cycle anywhere in the same ancestry.
    would_cycle = False
    for child_id, pin in _walk_pins(parent_ids, projections):
        if not _is_active_acceptance(
            projections.get(pin.parent_node_id), pin.parent_tx_id
        ):
            raise CoreError(CoreErrorCode.PARENT_TAINTED, f"Broken pin on {child_id!r}")
        if pin.parent_node_id == node_id:
            would_cycle = True
    if would_cycle:
        raise CoreError(CoreErrorCode.INVALID_LINEAGE, "Structural cycle")


def validate_informational_edge(
    edge: InformationalEdge,
    projections: Mapping[str, ProjectedNode],
) -> None:
    """Validate a proposal-time or acceptance-time informational edge.

    Rules (raising `CoreError(INVALID_LINEAGE)` on violation):
    - `edge.source_node_id != edge.target_node_id` (no self-edges).
    - Both `source_node_id` and `target_node_id` exist in `projections`.
    - `REVISES`:
      - Same `direction_id` for source and target.
      - `edge.source_tx_id` equals source's `NodeCreatedEvent.tx_id`
        (`active_chain[0].tx_id`).
      - Target may be in any stage (`REJECTED`, `EXPIRED`, `TAINTED`, etc.).
    - `PORTED_FROM`:
      - **Different** `direction_id` between source and target (cross-direction port).
      - `edge.source_tx_id` equals source's `NodeCreatedEvent.tx_id`.
      - Target must currently be `ACCEPTED` (`effective_stage == NodeStage.ACCEPTED`),
        and if `edge.target_tx_id is not None`, it must identify an active `ACCEPTED`
        `StageAdvancedEvent` on target.
    - `SUPPORTS` / `CONTRADICTS`:
      - Allowed within the same Direction or across Directions.
      - Source must currently be `ACCEPTED` (`effective_stage == NodeStage.ACCEPTED`),
        and `edge.source_tx_id` must identify the active
        `StageAdvancedEvent(to_stage=ACCEPTED)` in `source.active_chain`.
        (`REJECTED`, `EXPIRED`, and active stages can NEVER emit `SUPPORTS` or
        `CONTRADICTS`.)
    """
    source = projections.get(edge.source_node_id)
    target = projections.get(edge.target_node_id)
    invalid = CoreErrorCode.INVALID_LINEAGE
    if source is None or target is None or edge.source_node_id == edge.target_node_id:
        raise CoreError(invalid, "Edge requires two distinct existing nodes")

    if edge.relation in (
        InformationalRelation.REVISES,
        InformationalRelation.PORTED_FROM,
    ):
        if edge.source_tx_id != source.active_chain[0].tx_id:
            raise CoreError(invalid, "Proposal edge must pin source creation")
        same_direction = source.direction_id == target.direction_id
        if edge.relation == InformationalRelation.REVISES:
            if not same_direction:
                raise CoreError(invalid, "REVISES requires the same direction")
        else:
            if same_direction or target.effective_stage != NodeStage.ACCEPTED:
                raise CoreError(
                    invalid, "Port requires accepted target in another direction"
                )
            if edge.target_tx_id is not None and not _is_active_acceptance(
                target, edge.target_tx_id
            ):
                raise CoreError(invalid, "Invalid port target acceptance pin")
    elif edge.relation in (
        InformationalRelation.SUPPORTS,
        InformationalRelation.CONTRADICTS,
    ):
        if source.effective_stage != NodeStage.ACCEPTED or not _is_active_acceptance(
            source, edge.source_tx_id
        ):
            raise CoreError(invalid, "Claim must pin source acceptance")
    else:
        raise CoreError(invalid, "Unknown informational relation")


def is_informational_edge_active(
    edge: InformationalEdge,
    projections: Mapping[str, ProjectedNode],
) -> bool:
    """Return True iff the edge's source transition `source_tx_id` is currently active.

    - Returns `False` if `edge.source_node_id` is absent from `projections`.
    - Returns `True` iff `edge.source_tx_id` is in
      `projections[edge.source_node_id].active_tx_ids`.
    - Ensures acceptance-pinned `SUPPORTS`/`CONTRADICTS` edges deactivate automatically
      when `tx_accepted` is `TX_VOIDED` and self-heal if redone.
    """
    source = projections.get(edge.source_node_id)
    return source is not None and edge.source_tx_id in source.active_tx_ids
