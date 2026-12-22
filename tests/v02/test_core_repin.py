"""LOCKED v0.2-T (§9.2): Pure core `PARENT_REPINNED` event, projection, and taint tests.

Locked v0.2 decisions tested here (zero I/O, pure stdlib core):
- 5th append-only `NodeEvent`: `ParentRepinnedEvent` (`EventKind.PARENT_REPINNED`,
  `GateType.REPIN`), preserving `NODE_CREATED.parents` immutably while folding
  `ProjectedNode.effective_parents`.
- `ACCEPTED`-only: `PARENT_REPINNED` is valid only when `base_stage == ACCEPTED`
  (same-stage `ACCEPTED -> ACCEPTED`, `stage_deadline is None`).
- `parent_node_id` is immutable: only `parent_tx_id` may change on an existing slot.
- Partial re-pinning (Rule 1): `COMBINED` nodes may re-pin one broken slot at a time
  and stay `TAINTED` until every effective parent slot is active, `ACCEPTED`, and
  untainted.
- Downstream pins `(B, b_4)` remain valid because `_is_active_acceptance` inspects
  `active_tx_ids` (not `head_tx_id`), so transitive descendants self-heal with zero
  writes once `B`'s broken slot is re-pinned.
- Undo/Redo & A2 mirror: voiding `repin_tx` reverts `effective_parents` back to
  `a_4` (leaving `B` at `ACCEPTED`, `TAINTED`); voiding `b_4` pops `[b_4, repin_tx]`
  together as one suffix; `UPHOLD_KILL` targeting `repin_tx` is forbidden because
  reverting it restores terminal `ACCEPTED`.
"""

from __future__ import annotations

import pytest

from avgrs.core import (
    CoreError,
    CoreErrorCode,
    EventKind,
    GateType,
    LineageKind,
    NodeStage,
    ParentRepinnedEvent,
    PinnedParent,
    apply_event,
    apply_events,
    compute_taint,
    project,
)
from tests.core._helpers import (
    make_accepted_log,
    make_advance,
    make_created,
    make_policy,
    make_reject,
    make_void,
)


def _make_repin(
    seq: int,
    tx_id: str,
    timestamp: float,
    parent_node_id: str,
    old_parent_tx_id: str,
    new_parent_tx_id: str,
    *,
    actor_id: str = "arbiter",
    gate_receipt_hash: str = "repin_hash",
) -> ParentRepinnedEvent:
    return ParentRepinnedEvent(
        seq=seq,
        tx_id=tx_id,
        timestamp=timestamp,
        actor_id=actor_id,
        parent_node_id=parent_node_id,
        old_parent_tx_id=old_parent_tx_id,
        new_parent_tx_id=new_parent_tx_id,
        gate=GateType.REPIN,
        gate_receipt_hash=gate_receipt_hash,
    )


def _parent_replaced_log(
    node_id: str,
    direction_id: str = "dir_a",
    prefix: str = "a",
) -> tuple[list, str, str]:
    """Create parent `A` at `a_4`, undone to EVIDENCED, re-accepted at `a_7`."""
    base = make_accepted_log(node_id, direction_id=direction_id, prefix=prefix)
    old_tx = f"{prefix}_4"
    void = make_void(
        5, f"{prefix}_5", 50.0, target_tx_id=old_tx, reason_code="BAD_EVID"
    )
    re_evidence = make_advance(
        6,
        f"{prefix}_6",
        60.0,
        NodeStage.VERIFIED,
        NodeStage.EVIDENCED,
        GateType.EVIDENCE,
    )
    new_tx = f"{prefix}_7"
    re_accept = make_advance(
        7,
        new_tx,
        70.0,
        NodeStage.EVIDENCED,
        NodeStage.ACCEPTED,
        GateType.ACCEPTANCE,
    )
    return [*base, void, re_evidence, re_accept], old_tx, new_tx


class TestParentRepinnedProjection:
    def test_event_kind_and_gate_type_exist(self):
        assert EventKind.PARENT_REPINNED == "PARENT_REPINNED"
        assert GateType.REPIN == "REPIN"

        ev = _make_repin(5, "b_5", 80.0, "a", "a_4", "a_7")
        assert ev.kind is EventKind.PARENT_REPINNED
        assert ev.gate is GateType.REPIN

    def test_kind_discriminator_mismatch_rejected(self):
        policy = make_policy("dir_a")
        log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", "a_4"),),
            prefix="b",
        )
        bad = ParentRepinnedEvent(
            seq=5,
            tx_id="b_5",
            timestamp=80.0,
            actor_id="arbiter",
            parent_node_id="a",
            old_parent_tx_id="a_4",
            new_parent_tx_id="a_7",
            gate=GateType.REPIN,
            gate_receipt_hash="h",
            kind=EventKind.STAGE_ADVANCED,
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event(log, bad, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_repin_on_accepted_updates_effective_parents_only(self):
        policy = make_policy("dir_a")
        a_log, a_old, a_new = _parent_replaced_log("a", prefix="a")
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", a_old),),
            prefix="b",
        )
        c_log = make_accepted_log(
            "c",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("b", "b_4"),),
            prefix="c",
            base_ts=45.0,
        )

        # Before re-pin: B and transitive descendant C are TAINTED.
        before = {
            "a": project(a_log, policy, 100.0),
            "b": project(b_log, policy, 100.0),
            "c": project(c_log, policy, 100.0),
        }
        assert before["b"].effective_parents == (PinnedParent("a", a_old),)
        assert compute_taint("b", before).tainted is True
        assert compute_taint("c", before).tainted is True

        # Re-pin B from (a, a_4) -> (a, a_7).
        repin = _make_repin(5, "b_5", 80.0, "a", a_old, a_new)
        b_after = apply_event(b_log, repin, policy)

        assert b_after.base_stage is NodeStage.ACCEPTED
        assert b_after.effective_stage is NodeStage.ACCEPTED
        assert b_after.stage_deadline is None
        assert b_after.head_tx_id == "b_5"
        assert "b_4" in b_after.active_tx_ids
        # NODE_CREATED.parents stays immutable; effective_parents reflects re-pin.
        assert b_after.parents == (PinnedParent("a", a_old),)
        assert b_after.effective_parents == (PinnedParent("a", a_new),)

        # Descendant C self-heals with ZERO writes to C.
        after = {
            "a": before["a"],
            "b": b_after,
            "c": before["c"],
        }
        assert compute_taint("b", after).tainted is False
        assert compute_taint("c", after).tainted is False

    @pytest.mark.parametrize(
        "stage",
        [
            NodeStage.PROPOSAL,
            NodeStage.VERIFIED,
            NodeStage.EVIDENCED,
            NodeStage.REJECTED,
            NodeStage.EXPIRED,
        ],
    )
    def test_repin_rejected_for_non_accepted_stages(self, stage):
        policy = make_policy("dir_a")
        created = make_created(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", "a_4"),),
            tx_id="b_1",
            timestamp=10.0,
        )
        if stage is NodeStage.PROPOSAL:
            log = [created]
            repin = _make_repin(2, "b_2", 20.0, "a", "a_4", "a_7")
            expected = CoreErrorCode.INVALID_TRANSITION
        elif stage is NodeStage.VERIFIED:
            log = [
                created,
                make_advance(
                    2,
                    "b_2",
                    15.0,
                    NodeStage.PROPOSAL,
                    NodeStage.VERIFIED,
                    GateType.SEMANTIC,
                ),
            ]
            repin = _make_repin(3, "b_3", 20.0, "a", "a_4", "a_7")
            expected = CoreErrorCode.INVALID_TRANSITION
        elif stage is NodeStage.EVIDENCED:
            log = [
                created,
                make_advance(
                    2,
                    "b_2",
                    15.0,
                    NodeStage.PROPOSAL,
                    NodeStage.VERIFIED,
                    GateType.SEMANTIC,
                ),
                make_advance(
                    3,
                    "b_3",
                    18.0,
                    NodeStage.VERIFIED,
                    NodeStage.EVIDENCED,
                    GateType.EVIDENCE,
                ),
            ]
            repin = _make_repin(4, "b_4", 20.0, "a", "a_4", "a_7")
            expected = CoreErrorCode.INVALID_TRANSITION
        elif stage is NodeStage.REJECTED:
            log = [
                created,
                make_reject(2, "b_2", 15.0, NodeStage.PROPOSAL, GateType.SEMANTIC),
            ]
            repin = _make_repin(3, "b_3", 20.0, "a", "a_4", "a_7")
            expected = CoreErrorCode.INVALID_TRANSITION
        else:
            log = [created]
            repin = _make_repin(2, "b_2", 9999.0, "a", "a_4", "a_7")
            expected = CoreErrorCode.STAGE_EXPIRED

        with pytest.raises(CoreError) as exc_info:
            apply_event(log, repin, policy)
        assert exc_info.value.code is expected

    def test_repin_cannot_change_parent_node_id_or_stale_old_tx(self):
        policy = make_policy("dir_a")
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", "a_4"),),
            prefix="b",
        )

        # Swapping parent_node_id from "a" -> "other" is forbidden.
        swap_parent = _make_repin(5, "b_5", 80.0, "other", "a_4", "other_4")
        with pytest.raises(CoreError) as exc_info:
            apply_event(b_log, swap_parent, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

        # Mismatched old_parent_tx_id against current effective pin is forbidden.
        wrong_old = _make_repin(5, "b_5", 80.0, "a", "a_999", "a_7")
        with pytest.raises(CoreError) as exc_info:
            apply_event(b_log, wrong_old, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

        # No-op self-repin (old_parent_tx_id == new_parent_tx_id) is forbidden.
        noop_repin = _make_repin(5, "b_5", 80.0, "a", "a_4", "a_4")
        with pytest.raises(CoreError) as exc_info:
            apply_event(b_log, noop_repin, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

    def test_repin_requires_gate_type_repin(self):
        policy = make_policy("dir_a")
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", "a_4"),),
            prefix="b",
        )
        bad_gate = ParentRepinnedEvent(
            seq=5,
            tx_id="b_5",
            timestamp=80.0,
            actor_id="arbiter",
            parent_node_id="a",
            old_parent_tx_id="a_4",
            new_parent_tx_id="a_7",
            gate=GateType.DISPUTE,
            gate_receipt_hash="h",
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event(b_log, bad_gate, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION

    def test_partial_repin_on_combined_node_rule_1(self):
        policy = make_policy("dir_a")
        a1_log, a1_old, a1_new = _parent_replaced_log("a1", prefix="a1")
        a2_log, a2_old, a2_new = _parent_replaced_log("a2", prefix="a2")
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.COMBINED,
            parents=(PinnedParent("a1", a1_old), PinnedParent("a2", a2_old)),
            prefix="b",
        )
        c_log = make_accepted_log(
            "c",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("b", "b_4"),),
            prefix="c",
            base_ts=45.0,
        )

        # Re-pin only a1 first: allowed, but B and C stay TAINTED due to a2.
        repin_1 = _make_repin(5, "b_5", 80.0, "a1", a1_old, a1_new)
        b_partial = apply_event(b_log, repin_1, policy)
        assert b_partial.effective_parents == (
            PinnedParent("a1", a1_new),
            PinnedParent("a2", a2_old),
        )
        assert b_partial.parents == (
            PinnedParent("a1", a1_old),
            PinnedParent("a2", a2_old),
        )
        mid = {
            "a1": project(a1_log, policy, 100.0),
            "a2": project(a2_log, policy, 100.0),
            "b": b_partial,
            "c": project(c_log, policy, 100.0),
        }
        assert compute_taint("b", mid).tainted is True
        assert compute_taint("c", mid).tainted is True

        # Re-pin a2 second: both B and C self-heal.
        repin_2 = _make_repin(6, "b_6", 90.0, "a2", a2_old, a2_new)
        b_healed = apply_event([*b_log, repin_1], repin_2, policy)
        assert b_healed.effective_parents == (
            PinnedParent("a1", a1_new),
            PinnedParent("a2", a2_new),
        )
        full = {**mid, "b": b_healed}
        assert compute_taint("b", full).tainted is False
        assert compute_taint("c", full).tainted is False

    def test_void_and_redo_repin_tx_reverts_and_restores_effective_parent(self):
        policy = make_policy("dir_a", appeal_cooldown_sec=30.0)
        a_log, a_old, a_new = _parent_replaced_log("a", prefix="a")
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", a_old),),
            prefix="b",
        )
        c_log = make_accepted_log(
            "c",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("b", "b_4"),),
            prefix="c",
            base_ts=45.0,
        )
        repin = _make_repin(5, "b_5", 80.0, "a", a_old, a_new)
        void_repin = make_void(
            6, "b_6", 90.0, target_tx_id="b_5", reason_code="BAD_REPIN"
        )

        b_undone = project([*b_log, repin, void_repin], policy, 100.0)
        assert b_undone.base_stage is NodeStage.ACCEPTED
        assert b_undone.effective_stage is NodeStage.ACCEPTED
        assert b_undone.effective_parents == (PinnedParent("a", a_old),)
        assert b_undone.head_tx_id == "b_4"
        assert b_undone.cooldown_until == 120.0

        snap_undone = {
            "a": project(a_log, policy, 100.0),
            "b": b_undone,
            "c": project(c_log, policy, 100.0),
        }
        assert compute_taint("b", snap_undone).tainted is True
        assert compute_taint("c", snap_undone).tainted is True

        # During cooldown, a replacement re-pin (forward transition) is blocked.
        new_repin = _make_repin(7, "b_7", 100.0, "a", a_old, a_new)
        with pytest.raises(CoreError) as exc_info:
            apply_event([*b_log, repin, void_repin], new_repin, policy)
        assert exc_info.value.code is CoreErrorCode.APPEAL_COOLDOWN_ACTIVE

        # Redoing the void restores b_5 and self-heals B and C.
        redo = make_void(7, "b_7", 110.0, target_tx_id="b_6", reason_code="REINSTATE")
        b_redone = project([*b_log, repin, void_repin, redo], policy, 120.0)
        assert b_redone.effective_parents == (PinnedParent("a", a_new),)
        assert b_redone.head_tx_id == "b_5"
        snap_redone = {
            "a": project(a_log, policy, 120.0),
            "b": b_redone,
            "c": project(c_log, policy, 120.0),
        }
        assert compute_taint("b", snap_redone).tainted is False
        assert compute_taint("c", snap_redone).tainted is False

    def test_void_acceptance_pops_b4_and_repin_tx_as_one_suffix(self):
        policy = make_policy("dir_a")
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", "a_4"),),
            prefix="b",
        )
        repin = _make_repin(5, "b_5", 80.0, "a", "a_4", "a_7")
        void_accept = make_void(
            6, "b_6", 90.0, target_tx_id="b_4", reason_code="BAD_ACCEPT"
        )
        undone = project([*b_log, repin, void_accept], policy, 100.0)
        assert undone.base_stage is NodeStage.EVIDENCED
        assert [e.tx_id for e in undone.redo_stack] == ["b_4", "b_5"]
        assert undone.effective_parents == (PinnedParent("a", "a_4"),)

        redo = make_void(7, "b_7", 95.0, target_tx_id="b_6", reason_code="RESTORE")
        redone = project([*b_log, repin, void_accept, redo], policy, 100.0)
        assert redone.base_stage is NodeStage.ACCEPTED
        assert redone.head_tx_id == "b_5"
        assert redone.effective_parents == (PinnedParent("a", "a_7"),)

    def test_uphold_kill_targeting_repin_tx_is_forbidden_mirror_a2(self):
        policy = make_policy("dir_a")
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", "a_4"),),
            prefix="b",
        )
        repin = _make_repin(5, "b_5", 80.0, "a", "a_4", "a_7")
        void_repin = make_void(6, "b_6", 90.0, target_tx_id="b_5", reason_code="FRAUD")
        kill_reject = make_reject(7, "b_7", 90.0, NodeStage.ACCEPTED, GateType.DISPUTE)

        with pytest.raises(CoreError) as exc_info:
            apply_events([*b_log, repin], [void_repin, kill_reject], policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION

    def test_repin_after_cooldown_seals_voided_repin_and_keeps_void_limits(self):
        policy = make_policy("dir_a", appeal_cooldown_sec=20.0, max_voids_per_node=2)
        b_log = make_accepted_log(
            "b",
            direction_id="dir_a",
            lineage_kind=LineageKind.EXPLOIT,
            parents=(PinnedParent("a", "a_4"),),
            prefix="b",
        )
        repin_1 = _make_repin(5, "b_5", 80.0, "a", "a_4", "a_7")
        void_1 = make_void(6, "b_6", 90.0, target_tx_id="b_5", reason_code="BAD_REPIN")
        repin_2 = _make_repin(7, "b_7", 115.0, "a", "a_4", "a_10")

        sealed = project([*b_log, repin_1, void_1, repin_2], policy, 120.0)
        assert sealed.redo_stack == ()
        assert sealed.last_void_tx_id is None
        assert sealed.effective_parents == (PinnedParent("a", "a_10"),)

        # Voiding the sealed b_6 fails because it is no longer on the redo stack.
        with pytest.raises(CoreError) as exc_info:
            apply_event(
                [*b_log, repin_1, void_1, repin_2],
                make_void(8, "b_8", 125.0, target_tx_id="b_6", reason_code="RETRY"),
                policy,
            )
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION
