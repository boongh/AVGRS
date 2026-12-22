"""Pure stack-based event projection for AVGRS node lifecycles.

All replay state belongs to a single call. Event timestamps drive transitions,
and only the final expiry check uses the caller's observation time.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import isfinite

from .errors import CoreError, CoreErrorCode
from .types import (
    ACTIVE_STAGES,
    DirectionPolicy,
    EventKind,
    GateType,
    NodeCreatedEvent,
    NodeEvent,
    NodeRejectedEvent,
    NodeStage,
    ParentRepinnedEvent,
    ProjectedNode,
    StageAdvancedEvent,
    TxVoidedEvent,
    _effective_parents,
)

_EVENT_KINDS = {
    NodeCreatedEvent: EventKind.NODE_CREATED,
    StageAdvancedEvent: EventKind.STAGE_ADVANCED,
    NodeRejectedEvent: EventKind.NODE_REJECTED,
    TxVoidedEvent: EventKind.TX_VOIDED,
    ParentRepinnedEvent: EventKind.PARENT_REPINNED,
}
_ADVANCES = {
    (NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.SEMANTIC),
    (NodeStage.VERIFIED, NodeStage.EVIDENCED, GateType.EVIDENCE),
    (NodeStage.EVIDENCED, NodeStage.ACCEPTED, GateType.ACCEPTANCE),
}
_REJECTIONS = {
    (NodeStage.PROPOSAL, GateType.SEMANTIC),
    (NodeStage.EVIDENCED, GateType.ACCEPTANCE),
    *((stage, GateType.DISPUTE) for stage in ACTIVE_STAGES),
}


def _finite(value: float) -> bool:
    try:
        return not isinstance(value, bool) and isfinite(value)
    except (OverflowError, TypeError):
        return False


def _deadline(start: float, duration: float) -> float:
    """A positive duration must advance the clock even at large timestamps."""
    end = start + duration
    if not _finite(end) or end <= start:
        raise CoreError(CoreErrorCode.INVALID_EVENT_LOG, "Unrepresentable deadline")
    return end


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
    if not policy.direction_id.strip():
        raise CoreError(CoreErrorCode.INVALID_POLICY, "Direction ID is empty")
    for stage in ACTIVE_STAGES:
        ttl = policy.stage_ttls.for_stage(stage)
        if not _finite(ttl) or ttl <= 0:
            raise CoreError(CoreErrorCode.INVALID_POLICY, "Invalid stage TTL")
    cooldown = policy.appeal_cooldown_sec
    if not _finite(cooldown) or cooldown < 0:
        raise CoreError(CoreErrorCode.INVALID_POLICY, "Invalid appeal cooldown")
    for name, value, minimum in (
        ("max_void_depth", policy.max_void_depth, 1),
        ("max_voids_per_node", policy.max_voids_per_node, 0),
        ("max_structural_parents", policy.max_structural_parents, 2),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise CoreError(CoreErrorCode.INVALID_POLICY, f"Invalid {name}")


def _validate_log(
    events: Sequence[NodeEvent], policy: DirectionPolicy, now: float
) -> NodeCreatedEvent:
    invalid = CoreErrorCode.INVALID_EVENT_LOG
    if not events or not isinstance(events[0], NodeCreatedEvent):
        raise CoreError(invalid, "Expected a node creation at sequence 1")
    created = events[0]
    if created.direction_id != policy.direction_id:
        raise CoreError(invalid, "Node direction differs from policy")

    seen: set[str] = set()
    previous = created.timestamp
    for seq, event in enumerate(events, start=1):
        expected = _EVENT_KINDS.get(type(event))
        if expected is None or event.kind is not expected:
            raise CoreError(invalid, f"Invalid event kind at sequence {seq}")
        if isinstance(event, NodeCreatedEvent) and seq != 1:
            raise CoreError(invalid, "Duplicate node creation")
        if type(event.seq) is not int or event.seq != seq:
            raise CoreError(invalid, f"Expected sequence {seq}")
        if not event.tx_id.strip() or event.tx_id in seen:
            raise CoreError(invalid, "Empty or duplicate transaction ID")
        seen.add(event.tx_id)
        if not _finite(event.timestamp) or event.timestamp < previous:
            raise CoreError(invalid, f"Invalid timestamp at sequence {seq}")
        previous = event.timestamp

        if isinstance(event, TxVoidedEvent):
            cd = event.cooldown_sec
            if cd is not None and (not _finite(cd) or cd < 0):
                raise CoreError(invalid, "Invalid cooldown snapshot")
            ttl = event.restored_stage_ttl_sec
        elif isinstance(event, (NodeRejectedEvent, ParentRepinnedEvent)):
            continue
        else:
            ttl = event.stage_ttl_sec
        if ttl is not None and (not _finite(ttl) or ttl <= 0):
            raise CoreError(invalid, "Invalid TTL snapshot")
    if not _finite(now) or now < previous:
        raise CoreError(invalid, "Invalid observation time")
    return created


type _Transition = StageAdvancedEvent | NodeRejectedEvent | ParentRepinnedEvent


@dataclass(frozen=True, slots=True)
class _Undo:
    tx_id: str
    suffix: tuple[NodeCreatedEvent | _Transition, ...]
    cooldown_until: float | None


class _History:
    """Nested suspensions can be restored only in reverse order."""

    def __init__(self, created: NodeCreatedEvent, policy: DirectionPolicy) -> None:
        self.policy = policy
        self.active: tuple[NodeCreatedEvent | _Transition, ...] = (created,)
        self.pending: list[_Undo] = []
        self.last_redo: tuple[str, str] | None = None  # redo ID and restored root
        self.depths: dict[str, int] = {}
        self.depth = 0
        self.total = 0

    @property
    def cooldown(self) -> float | None:
        # Config changes can give an inner undo a shorter window than its parent.
        return max(
            (u.cooldown_until for u in self.pending if u.cooldown_until is not None),
            default=None,
        )

    @property
    def stage(self) -> NodeStage:
        head = self.active[-1]
        if isinstance(head, NodeCreatedEvent):
            return NodeStage.PROPOSAL
        if isinstance(head, NodeRejectedEvent):
            return NodeStage.REJECTED
        if isinstance(head, ParentRepinnedEvent):
            return NodeStage.ACCEPTED
        return head.to_stage

    def forward(self, event: _Transition) -> None:
        if isinstance(event, StageAdvancedEvent):
            valid = (event.from_stage, event.to_stage, event.gate) in _ADVANCES
            source_stage = event.from_stage
        elif isinstance(event, ParentRepinnedEvent):
            valid = event.gate == GateType.REPIN
            source_stage = NodeStage.ACCEPTED
        else:
            valid = (event.from_stage, event.gate) in _REJECTIONS
            source_stage = event.from_stage
        if not valid or source_stage != self.stage:
            raise CoreError(CoreErrorCode.INVALID_TRANSITION, "Invalid gate or stage")
        cooldown = self.cooldown
        if (
            cooldown is not None
            and event.timestamp < cooldown
            and event.gate != GateType.DISPUTE
        ):
            raise CoreError(CoreErrorCode.APPEAL_COOLDOWN_ACTIVE, "Appeal pending")

        if isinstance(event, ParentRepinnedEvent):
            created = self.active[0]
            assert isinstance(created, NodeCreatedEvent)
            if (
                not event.new_parent_tx_id.strip()
                or event.new_parent_tx_id == event.old_parent_tx_id
                or not any(
                    pin.parent_node_id == event.parent_node_id
                    and pin.parent_tx_id == event.old_parent_tx_id
                    for pin in _effective_parents(created.parents, self.active)
                )
            ):
                raise CoreError(CoreErrorCode.INVALID_LINEAGE, "Invalid parent re-pin")

        self.active += (event,)
        self.pending.clear()
        self.last_redo = None
        self.depth = 0

    def overturn(self, event: TxVoidedEvent) -> None:
        target = event.target_tx_id
        if target == self.active[0].tx_id:
            raise CoreError(CoreErrorCode.INVALID_TRANSITION, "Creation is permanent")
        if self.total >= self.policy.max_voids_per_node:
            raise CoreError(CoreErrorCode.VOID_LIMIT_REACHED, "Node void cap reached")

        if self.pending and target == self.pending[-1].tx_id:
            undo = self.pending.pop()
            root = undo.suffix[0].tx_id
            self._increment_depth(root)
            self.depths[event.tx_id] = self.depth
            self.active += undo.suffix
            self.last_redo = (event.tx_id, root)
        else:
            if self.last_redo and target == self.last_redo[0]:
                target = self.last_redo[1]
            index = next(
                (i for i, tx in enumerate(self.active) if tx.tx_id == target), None
            )
            if index is None:
                raise CoreError(CoreErrorCode.INVALID_TRANSITION, "Inactive target")
            self._increment_depth(target)
            cd = event.cooldown_sec
            if cd is None:
                cd = self.policy.appeal_cooldown_sec
            cooldown = _deadline(event.timestamp, cd) if cd > 0 else None
            self.pending.append(_Undo(event.tx_id, self.active[index:], cooldown))
            self.active = self.active[:index]
            self.last_redo = None
        self.total += 1

    def _increment_depth(self, root: str) -> None:
        prior = self.depths.get(root, 0)
        if prior >= self.policy.max_void_depth:
            raise CoreError(CoreErrorCode.VOID_LIMIT_REACHED, "Appeal depth reached")
        self.depth = prior + 1
        self.depths[root] = self.depth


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
       - Each event's `kind` must match its concrete class. Positive durations
         must produce finite deadlines strictly later than their start.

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

    3. **Forward Transitions (`StageAdvancedEvent`, `NodeRejectedEvent`,
       `ParentRepinnedEvent`):**
       - `ParentRepinnedEvent` requires `ACCEPTED` and `GateType.REPIN`, and
         replaces the current transaction pin of one existing parent slot.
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
         - Check the depth of the suspended root transition. If it is already
           at `policy.max_void_depth`, raise
           `CoreError(VOID_LIMIT_REACHED)`.
         - Restore the top suspended suffix onto `active_chain`. Expose the
           next pending suffix and its void ID, if any.
         - Set `void_depth` to the suspended root's prior depth plus one, and
           increment `total_voids`.
         - Record chain depth on the restored root transition (`redo_root_tx_id`) and
           on `event.tx_id`; set `last_redo_tx_id = event.tx_id`.
         - Retain the latest cooldown among any remaining pending undos.
         - Recompute `stage_deadline`: if restored `base_stage in ACTIVE_STAGES`,
           use `event.restored_stage_ttl_sec` if set, else
           `policy.stage_ttls.for_stage(base_stage)`; set
           `stage_deadline = max(event.timestamp, remaining cooldown) + ttl`;
           else `stage_deadline = None`.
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
           retain the latest cooldown among all pending undos (including
           `event.timestamp + cd` when `cd > 0`),
           `effective_unlock = max(event.timestamp, latest cooldown)`, and
           `ttl = event.restored_stage_ttl_sec` if set else
           `policy.stage_ttls.for_stage(reverted_base_stage)`, with
           `stage_deadline = effective_unlock + ttl`.
       - **Case C — Anything else** (unknown `tx_id`, sealed/historical voided `tx_id`,
         non-top redo `tx_id`): raise `CoreError(INVALID_TRANSITION)`.
    """
    validate_policy(policy)
    created = _validate_log(events, policy, now)
    history = _History(created, policy)
    deadline: float | None = None
    for event in events:
        if deadline is not None and event.timestamp >= deadline:
            raise CoreError(CoreErrorCode.STAGE_EXPIRED, "Stage already expired")
        if isinstance(event, TxVoidedEvent):
            history.overturn(event)
            ttl = event.restored_stage_ttl_sec
        elif isinstance(event, NodeCreatedEvent):
            ttl = event.stage_ttl_sec
        else:
            history.forward(event)
            ttl = event.stage_ttl_sec if isinstance(event, StageAdvancedEvent) else None

        # A rollback grants a full fresh TTL once the appeal window closes.
        if history.stage in ACTIVE_STAGES:
            if ttl is None:
                ttl = policy.stage_ttls.for_stage(history.stage)
            start = event.timestamp
            if (cooldown := history.cooldown) is not None:
                start = max(start, cooldown)
            deadline = _deadline(start, ttl)
        else:
            deadline = None

    expired = deadline is not None and now >= deadline
    top = history.pending[-1] if history.pending else None
    return ProjectedNode(
        node_id=created.node_id,
        direction_id=created.direction_id,
        lineage_kind=created.lineage_kind,
        parents=created.parents,
        base_stage=history.stage,
        effective_stage=NodeStage.EXPIRED if expired else history.stage,
        active_chain=history.active,
        active_tx_ids=frozenset(e.tx_id for e in history.active),
        head_tx_id=history.active[-1].tx_id,
        redo_stack=top.suffix if top else (),
        last_void_tx_id=top.tx_id if top else None,
        void_depth=history.depth,
        total_voids=history.total,
        cooldown_until=history.cooldown,
        stage_deadline=deadline,
    )


def apply_event(
    events: Sequence[NodeEvent],
    candidate: NodeEvent,
    policy: DirectionPolicy,
) -> ProjectedNode:
    """Validate and project `[*events, candidate]` at `now=candidate.timestamp`."""
    return project([*events, candidate], policy, now=candidate.timestamp)


def apply_events(
    events: Sequence[NodeEvent],
    candidates: Sequence[NodeEvent],
    policy: DirectionPolicy,
) -> ProjectedNode:
    """Validate and project `[*events, *candidates]` atomically at the final timestamp.

    Used e.g. for atomic Fraud Kill-Switch (`[TxVoidedEvent, NodeRejectedEvent]`).
    Raises `CoreError(INVALID_EVENT_LOG)` if `candidates` is empty.
    """
    if not candidates:
        raise CoreError(CoreErrorCode.INVALID_EVENT_LOG, "Expected candidate events")
    return project([*events, *candidates], policy, now=candidates[-1].timestamp)
