"""Pure stack-based event projection for AVGRS node lifecycles.

M1-I implementation target. Must remain 100% pure (no I/O, no wall-clock reads,
no mutation of input sequences).
"""

from __future__ import annotations

from collections.abc import Sequence

from .types import DirectionPolicy, NodeEvent, ProjectedNode


def validate_policy(policy: DirectionPolicy) -> None:
    """Validate DirectionPolicy bounds and raise CoreError(INVALID_POLICY) on error.

    Required checks:
    - `direction_id` is non-empty after stripping whitespace.
    - All `stage_ttls` values (`proposal_sec`, `verified_sec`, `evidenced_sec`)
      are finite (`math.isfinite`) and strictly `> 0`.
    - `appeal_cooldown_sec` is finite and `>= 0`.
    - `max_void_depth >= 1` (and integer, not bool).
    - `max_voids_per_node >= 0` (and integer, not bool).
    - `max_structural_parents >= 2` (and integer, not bool).
    """
    raise NotImplementedError("M1-I: implement validate_policy")


def project(
    events: Sequence[NodeEvent],
    policy: DirectionPolicy,
    now: float,
) -> ProjectedNode:
    """Fold an append-only NodeEvent log into a deterministic ProjectedNode at `now`.

    Invariants & exact semantics:
    1. **Policy & Log Hygiene (`INVALID_POLICY`, `INVALID_EVENT_LOG`):**
       - Validate `policy` via `validate_policy(policy)`.
       - `events` must be non-empty; `events[0]` must be `NodeCreatedEvent`.
       - `events[0].direction_id` must match `policy.direction_id`.
       - `seq` must be strictly `1, 2, ..., len(events)`.
       - `tx_id` must be non-empty and globally unique within `events`.
       - Every event `timestamp` and `now` must be finite (`math.isfinite`).
       - Timestamps must be monotonically non-decreasing:
         `events[i].timestamp >= events[i - 1].timestamp`, and
         `now >= events[-1].timestamp`.
       - Any explicit per-event TTL (`stage_ttl_sec`, `restored_stage_ttl_sec`) must be
         finite and `> 0`; explicit `cooldown_sec` must be finite and `>= 0`.
       - Only `events[0]` may be `NodeCreatedEvent`.

    2. **Pure Derived Expiry (Option A — No `NODE_EXPIRED` Event):**
       - Active stages are `PROPOSAL`, `VERIFIED`, `EVIDENCED`. Terminal stages
         stored on `active_chain` are `ACCEPTED` and `REJECTED` (`stage_deadline=None`).
       - A node is expired at timestamp `t` iff `base_stage in ACTIVE_STAGES` and
         `stage_deadline is not None` and `t >= stage_deadline`.
       - Before applying any subsequent event `e` at `e.timestamp`, if the node is
         already expired at `e.timestamp`, raise `CoreError(STAGE_EXPIRED)`.
       - At the end of the fold, `effective_stage` is `NodeStage.EXPIRED` iff
         `base_stage in ACTIVE_STAGES`, `stage_deadline is not None`, and
         `now >= stage_deadline`; otherwise `effective_stage == base_stage`.

    3. **Forward Transitions (`StageAdvancedEvent`, `NodeRejectedEvent`):**
       - Allowed `StageAdvancedEvent` triples `(from_stage, to_stage, gate)`:
         - `(PROPOSAL, VERIFIED, SEMANTIC)`
         - `(VERIFIED, EVIDENCED, EVIDENCE)`
         - `(EVIDENCED, ACCEPTED, ACCEPTANCE)`
       - Allowed `NodeRejectedEvent` pairs `(from_stage, gate)`:
         - `(PROPOSAL, SEMANTIC)`
         - `(EVIDENCED, ACCEPTANCE)`
         - `(PROPOSAL | VERIFIED | EVIDENCED, DISPUTE)`  (Dispute fraud kill-switch)
       - Any other transition, or `event.from_stage != current base_stage`, raises
         `CoreError(INVALID_TRANSITION)`.
       - Cooldown check:
         - Normal forward transitions (`StageAdvancedEvent` and `NodeRejectedEvent`
           with `gate != GateType.DISPUTE`) require
           `cooldown_until is None or event.timestamp >= cooldown_until`;
           otherwise raise `CoreError(APPEAL_COOLDOWN_ACTIVE)`.
         - `NodeRejectedEvent` with `gate == GateType.DISPUTE` bypasses
           `cooldown_until` so atomic Fraud Kill-Switch (`TX_VOIDED` +
           `NODE_REJECTED(DISPUTE)` at the same timestamp) succeeds cleanly.
       - State update on forward push:
         - Append event to `active_chain`.
         - **Truncate on Forward Progress (Seal):** Clear `redo_stack = ()`,
           `last_void_tx_id = None`, `last_redo_tx_id = None`, `void_depth = 0`,
           `cooldown_until = None`. Any previously voided transactions are now
           permanently sealed and cannot be un-voided.
         - Recompute `stage_deadline`:
           - If new `base_stage in ACTIVE_STAGES`:
             use `event.stage_ttl_sec` if set, else
             `policy.stage_ttls.for_stage(base_stage)`; set
             `stage_deadline = event.timestamp + ttl`.
           - Else (`ACCEPTED` or `REJECTED`): `stage_deadline = None`.

    4. **Dispute Gate Overturns (`TxVoidedEvent` — Undo & Redo):**
       - Cannot target `events[0].tx_id` (`NODE_CREATED` is never voidable ->
         `INVALID_TRANSITION`).
       - Total void cap: if `total_voids >= policy.max_voids_per_node`, raise
         `CoreError(VOID_LIMIT_REACHED)`.
       - **Case A — Redo (`redo_stack` non-empty and
         `target_tx_id == last_void_tx_id`):**
         - If `void_depth >= policy.max_void_depth`, raise
           `CoreError(VOID_LIMIT_REACHED)`.
         - Restore `redo_stack` back onto `active_chain`; clear `redo_stack = ()`.
         - Increment `void_depth += 1`, increment `total_voids += 1`.
         - Record chain depth on the restored root transition (`redo_root_tx_id`) and
           on `event.tx_id`; set `last_void_tx_id = None` and
           `last_redo_tx_id = event.tx_id`.
         - Clear `cooldown_until = None`.
         - Recompute `stage_deadline`: if restored `base_stage in ACTIVE_STAGES`,
           use `event.restored_stage_ttl_sec` if set, else
           `policy.stage_ttls.for_stage(base_stage)`; set
           `stage_deadline = event.timestamp + ttl`; else `stage_deadline = None`.
       - **Case B — Undo (`target_tx_id` is an active post-creation tx in
         `active_chain`, OR `target_tx_id == last_redo_tx_id` resolving to
         `redo_root_tx_id` in `active_chain`):**
         - Resolve `resolved_target_tx_id` (if `target_tx_id == last_redo_tx_id`,
           use `redo_root_tx_id`).
         - Look up `prior_depth = tx_chain_depth.get(resolved_target_tx_id, 0)`.
         - If `prior_depth >= policy.max_void_depth`, raise
           `CoreError(VOID_LIMIT_REACHED)`.
         - Pop `resolved_target_tx_id` and every event above it from `active_chain`
           into `redo_stack` (causal prefix suspension, preserving order).
         - Set `void_depth = prior_depth + 1`, `total_voids += 1`,
           `last_void_tx_id = event.tx_id`,
           `redo_root_tx_id = resolved_target_tx_id`,
           `last_redo_tx_id = None`, and update
           `tx_chain_depth[resolved_target_tx_id] = void_depth`.
         - Compute cooldown and fresh TTL for the reverted active stage:
           use `event.cooldown_sec` if set, else `policy.appeal_cooldown_sec`;
           set `cooldown_until = event.timestamp + cd if cd > 0.0 else None`,
           `effective_unlock = event.timestamp + cd`, and
           `ttl = event.restored_stage_ttl_sec` if set else
           `policy.stage_ttls.for_stage(reverted_base_stage)`, with
           `stage_deadline = effective_unlock + ttl`.
       - **Case C — Anything else** (unknown `tx_id`, sealed/historical voided `tx_id`,
         non-top redo `tx_id`): raise `CoreError(INVALID_TRANSITION)`.
    """
    raise NotImplementedError("M1-I: implement project")


def apply_event(
    events: Sequence[NodeEvent],
    candidate: NodeEvent,
    policy: DirectionPolicy,
) -> ProjectedNode:
    """Validate and project `[*events, candidate]` at `now=candidate.timestamp`."""
    raise NotImplementedError("M1-I: implement apply_event")


def apply_events(
    events: Sequence[NodeEvent],
    candidates: Sequence[NodeEvent],
    policy: DirectionPolicy,
) -> ProjectedNode:
    """Validate and project `[*events, *candidates]` atomically at the final timestamp.

    Used e.g. for atomic Fraud Kill-Switch (`[TxVoidedEvent, NodeRejectedEvent]`).
    Raises `CoreError(INVALID_EVENT_LOG)` if `candidates` is empty.
    """
    raise NotImplementedError("M1-I: implement apply_events")
