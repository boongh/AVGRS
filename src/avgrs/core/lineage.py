"""Structural DAG validation, derived transitive TAINTED, and informational edges.

M1-I implementation target. Pure functions only (no I/O, no mutation).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from .types import (
    DirectionPolicy,
    InformationalEdge,
    LineageKind,
    PinnedParent,
    ProjectedNode,
    TaintReport,
)


def compute_taint(
    node_id: str,
    projections: Mapping[str, ProjectedNode],
) -> TaintReport:
    """Derive transitive TAINTED status across a node's pinned structural lineage.

    Rules:
    - If `node_id` is not in `projections`, raise `CoreError(INVALID_LINEAGE)`.
    - Walk only structural `parents` (`PinnedParent`) recursively with cycle guard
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
    raise NotImplementedError("M1-I: implement compute_taint")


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
    raise NotImplementedError("M1-I: implement validate_structural_parents")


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
    raise NotImplementedError("M1-I: implement validate_informational_edge")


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
    raise NotImplementedError("M1-I: implement is_informational_edge_active")
