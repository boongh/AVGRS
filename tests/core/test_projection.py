"""LOCKED M1-T: Exhaustive unit tests for pure stack-based event projection."""

from __future__ import annotations

import math

import pytest

from avgrs.core import (
    CoreError,
    CoreErrorCode,
    EventKind,
    GateType,
    NodeCreatedEvent,
    NodeRejectedEvent,
    NodeStage,
    StageAdvancedEvent,
    TxVoidedEvent,
    apply_event,
    apply_events,
    project,
    validate_policy,
)

from ._helpers import (
    make_accepted_log,
    make_advance,
    make_created,
    make_policy,
    make_reject,
    make_void,
)


class TestValidatePolicy:
    def test_valid_policy_passes(self):
        validate_policy(make_policy())

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"direction_id": ""},
            {"direction_id": "   "},
            {"proposal_sec": 0.0},
            {"proposal_sec": -1.0},
            {"verified_sec": math.nan},
            {"evidenced_sec": math.inf},
            {"appeal_cooldown_sec": -0.1},
            {"appeal_cooldown_sec": math.inf},
            {"max_void_depth": 0},
            {"max_void_depth": -1},
            {"max_void_depth": True},  # bool is a subclass of int
            {"max_voids_per_node": -1},
            {"max_voids_per_node": False},
            {"max_structural_parents": 1},
            {"max_structural_parents": True},
        ],
    )
    def test_invalid_policy_raises_invalid_policy(self, kwargs):
        policy = make_policy(**kwargs)
        with pytest.raises(CoreError) as exc_info:
            validate_policy(policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_POLICY

    def test_zero_max_voids_per_node_is_allowed(self):
        validate_policy(make_policy(max_voids_per_node=0))


class TestEventLogHygiene:
    def test_empty_log_rejected(self):
        with pytest.raises(CoreError) as exc_info:
            project([], make_policy(), now=10.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_first_event_must_be_node_created(self):
        ev = make_advance(
            1, "tx_1", 10.0, NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.SEMANTIC
        )
        with pytest.raises(CoreError) as exc_info:
            project([ev], make_policy(), now=10.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_duplicate_node_created_rejected(self):
        e1 = make_created(seq=1, tx_id="tx_1", timestamp=10.0)
        e2 = make_created(seq=2, tx_id="tx_2", timestamp=20.0)
        with pytest.raises(CoreError) as exc_info:
            project([e1, e2], make_policy(), now=20.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_direction_mismatch_rejected(self):
        e1 = make_created(direction_id="dir_other")
        with pytest.raises(CoreError) as exc_info:
            project([e1], make_policy(direction_id="dir_alpha"), now=10.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_non_sequential_seq_rejected(self):
        e1 = make_created(seq=1, tx_id="tx_1", timestamp=10.0)
        e2 = make_advance(
            3, "tx_2", 20.0, NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.SEMANTIC
        )
        with pytest.raises(CoreError) as exc_info:
            project([e1, e2], make_policy(), now=20.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_duplicate_tx_id_rejected(self):
        e1 = make_created(seq=1, tx_id="tx_dup", timestamp=10.0)
        e2 = make_advance(
            2, "tx_dup", 20.0, NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.SEMANTIC
        )
        with pytest.raises(CoreError) as exc_info:
            project([e1, e2], make_policy(), now=20.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_non_monotonic_timestamps_rejected(self):
        e1 = make_created(seq=1, tx_id="tx_1", timestamp=50.0)
        e2 = make_advance(
            2, "tx_2", 49.9, NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.SEMANTIC
        )
        with pytest.raises(CoreError) as exc_info:
            project([e1, e2], make_policy(), now=50.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_now_preceding_last_event_rejected(self):
        e1 = make_created(seq=1, tx_id="tx_1", timestamp=50.0)
        with pytest.raises(CoreError) as exc_info:
            project([e1], make_policy(), now=49.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    @pytest.mark.parametrize("bad_now", [math.nan, math.inf, -math.inf])
    def test_non_finite_now_rejected(self, bad_now):
        e1 = make_created(seq=1, tx_id="tx_1", timestamp=10.0)
        with pytest.raises(CoreError) as exc_info:
            project([e1], make_policy(), now=bad_now)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_invalid_per_event_ttl_rejected(self):
        e1 = make_created(seq=1, tx_id="tx_1", timestamp=10.0, stage_ttl_sec=0.0)
        with pytest.raises(CoreError) as exc_info:
            project([e1], make_policy(), now=10.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG


class TestForwardLifecycleAndExpiry:
    def test_happy_path_proposal_to_accepted(self):
        policy = make_policy(
            proposal_sec=100.0, verified_sec=200.0, evidenced_sec=300.0
        )
        events = make_accepted_log(t0=10.0)

        p1 = project(events[:1], policy, now=50.0)
        assert p1.base_stage is NodeStage.PROPOSAL
        assert p1.effective_stage is NodeStage.PROPOSAL
        assert p1.stage_deadline == pytest.approx(110.0)
        assert p1.head_tx_id == "tx_1"
        assert p1.active_tx_ids == frozenset({"tx_1"})

        p2 = project(events[:2], policy, now=50.0)
        assert p2.base_stage is NodeStage.VERIFIED
        assert p2.effective_stage is NodeStage.VERIFIED
        assert p2.stage_deadline == pytest.approx(220.0)

        p3 = project(events[:3], policy, now=50.0)
        assert p3.base_stage is NodeStage.EVIDENCED
        assert p3.effective_stage is NodeStage.EVIDENCED
        assert p3.stage_deadline == pytest.approx(330.0)

        p4 = project(events, policy, now=999_999.0)
        assert p4.base_stage is NodeStage.ACCEPTED
        assert p4.effective_stage is NodeStage.ACCEPTED
        assert p4.stage_deadline is None
        assert p4.active_tx_ids == frozenset({"tx_1", "tx_2", "tx_3", "tx_4"})
        assert p4.head_tx_id == "tx_4"

    def test_derived_expiry_boundary_exact_equality_is_expired(self):
        policy = make_policy(proposal_sec=100.0)
        e1 = make_created(timestamp=10.0)

        before = project([e1], policy, now=109.999)
        assert before.effective_stage is NodeStage.PROPOSAL
        assert before.base_stage is NodeStage.PROPOSAL

        exact = project([e1], policy, now=110.0)
        assert exact.base_stage is NodeStage.PROPOSAL
        assert exact.effective_stage is NodeStage.EXPIRED
        assert exact.stage_deadline == pytest.approx(110.0)

        after = project([e1], policy, now=500.0)
        assert after.effective_stage is NodeStage.EXPIRED

    def test_late_forward_transition_after_expiry_raises_stage_expired(self):
        policy = make_policy(proposal_sec=100.0)
        e1 = make_created(timestamp=10.0)
        e2 = make_advance(
            2, "tx_2", 110.0, NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.SEMANTIC
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event([e1], e2, policy)
        assert exc_info.value.code is CoreErrorCode.STAGE_EXPIRED

    def test_prospective_per_event_ttl_snapshot_overrides_current_policy(self):
        # Originally 500s TTL pinned on creation; later admin tightened policy to 10s.
        e1 = make_created(timestamp=10.0, stage_ttl_sec=500.0)
        tighter_policy = make_policy(proposal_sec=10.0)

        proj = project([e1], tighter_policy, now=100.0)
        assert proj.stage_deadline == pytest.approx(510.0)
        assert proj.effective_stage is NodeStage.PROPOSAL

    def test_semantic_and_acceptance_rejections(self):
        policy = make_policy()
        e1 = make_created(timestamp=10.0)
        rej_sem = make_reject(2, "tx_2", 20.0, NodeStage.PROPOSAL, GateType.SEMANTIC)
        p_sem = apply_event([e1], rej_sem, policy)
        assert p_sem.base_stage is NodeStage.REJECTED
        assert p_sem.effective_stage is NodeStage.REJECTED
        assert p_sem.stage_deadline is None

        # Acceptance rejection from EVIDENCED
        base = make_accepted_log()[:3]
        rej_acc = make_reject(4, "tx_4", 40.0, NodeStage.EVIDENCED, GateType.ACCEPTANCE)
        p_acc = apply_event(base, rej_acc, policy)
        assert p_acc.effective_stage is NodeStage.REJECTED
        assert p_acc.stage_deadline is None

    def test_strict_stage_isolation_forbids_evidence_gate_rejection(self):
        policy = make_policy()
        base = make_accepted_log()[:2]  # VERIFIED
        bad_rej = make_reject(3, "tx_3", 25.0, NodeStage.VERIFIED, GateType.EVIDENCE)
        with pytest.raises(CoreError) as exc_info:
            apply_event(base, bad_rej, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION

    @pytest.mark.parametrize(
        ("from_stage", "to_stage", "gate"),
        [
            (NodeStage.PROPOSAL, NodeStage.EVIDENCED, GateType.SEMANTIC),
            (NodeStage.PROPOSAL, NodeStage.ACCEPTED, GateType.ACCEPTANCE),
            (NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.EVIDENCE),
            (NodeStage.VERIFIED, NodeStage.ACCEPTED, GateType.ACCEPTANCE),
            (NodeStage.VERIFIED, NodeStage.EVIDENCED, GateType.SEMANTIC),
            (NodeStage.EVIDENCED, NodeStage.ACCEPTED, GateType.EVIDENCE),
        ],
    )
    def test_illegal_stage_or_gate_combinations_rejected(
        self, from_stage, to_stage, gate
    ):
        policy = make_policy()
        if from_stage is NodeStage.PROPOSAL:
            base = make_accepted_log()[:1]
        elif from_stage is NodeStage.VERIFIED:
            base = make_accepted_log()[:2]
        else:
            base = make_accepted_log()[:3]
        bad = make_advance(len(base) + 1, "tx_bad", 50.0, from_stage, to_stage, gate)
        with pytest.raises(CoreError) as exc_info:
            apply_event(base, bad, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION


class TestVoidUndoRedoCooldownAndSealing:
    def test_cannot_void_node_created(self):
        policy = make_policy()
        e1 = make_created(tx_id="tx_1", timestamp=10.0)
        v = make_void(2, "tx_2", 15.0, target_tx_id="tx_1")
        with pytest.raises(CoreError) as exc_info:
            apply_event([e1], v, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION

    def test_cannot_void_expired_node(self):
        policy = make_policy(proposal_sec=50.0, verified_sec=50.0)
        base = make_accepted_log()[:2]  # VERIFIED at t=20, deadline=70
        v = make_void(3, "tx_3", 70.0, target_tx_id="tx_2")
        with pytest.raises(CoreError) as exc_info:
            apply_event(base, v, policy)
        assert exc_info.value.code is CoreErrorCode.STAGE_EXPIRED

    def test_surgical_undo_with_causal_prefix_pop_cooldown_and_fresh_ttl(self):
        policy = make_policy(
            proposal_sec=100.0,
            verified_sec=200.0,
            evidenced_sec=300.0,
            appeal_cooldown_sec=50.0,
        )
        events = make_accepted_log(t0=10.0)  # tx_1..tx_4, ACCEPTED at t=40
        # Void tx_3 (VERIFIED->EVIDENCED) at t=500 -> pops [tx_3, tx_4] together
        undo = make_void(5, "tx_5", 500.0, target_tx_id="tx_3")
        p = apply_event(events, undo, policy)

        assert p.base_stage is NodeStage.VERIFIED
        assert p.effective_stage is NodeStage.VERIFIED
        assert p.active_tx_ids == frozenset({"tx_1", "tx_2"})
        assert p.head_tx_id == "tx_2"
        assert tuple(e.tx_id for e in p.redo_stack) == ("tx_3", "tx_4")
        assert p.last_void_tx_id == "tx_5"
        assert p.void_depth == 1
        assert p.total_voids == 1
        assert p.cooldown_until == pytest.approx(550.0)
        # Fresh VERIFIED TTL starts AFTER cooldown finishes (550 + 200 = 750)
        assert p.stage_deadline == pytest.approx(750.0)

        # Forward progress during cooldown is BLOCKED
        early_fwd = make_advance(
            6, "tx_6", 549.9, NodeStage.VERIFIED, NodeStage.EVIDENCED, GateType.EVIDENCE
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event([*events, undo], early_fwd, policy)
        assert exc_info.value.code is CoreErrorCode.APPEAL_COOLDOWN_ACTIVE

        # Redo (appeal of tx_5) DURING cooldown IS ALLOWED!
        redo = make_void(6, "tx_6", 520.0, target_tx_id="tx_5")
        p_redone = apply_event([*events, undo], redo, policy)
        assert p_redone.effective_stage is NodeStage.ACCEPTED
        assert p_redone.active_tx_ids == frozenset({"tx_1", "tx_2", "tx_3", "tx_4"})
        assert p_redone.redo_stack == ()
        assert p_redone.last_void_tx_id is None
        assert p_redone.cooldown_until is None
        assert p_redone.void_depth == 2
        assert p_redone.total_voids == 2
        assert p_redone.stage_deadline is None

    def test_truncate_on_forward_progress_permanently_seals_redo_stack(self):
        policy = make_policy(appeal_cooldown_sec=30.0)
        events = make_accepted_log(t0=10.0)
        undo = make_void(5, "tx_5", 100.0, target_tx_id="tx_3")
        # After cooldown (t=130), new forward transition commits
        new_evid = make_advance(
            6, "tx_6", 130.0, NodeStage.VERIFIED, NodeStage.EVIDENCED, GateType.EVIDENCE
        )
        p = apply_event([*events, undo], new_evid, policy)
        assert p.effective_stage is NodeStage.EVIDENCED
        assert p.active_tx_ids == frozenset({"tx_1", "tx_2", "tx_6"})
        assert p.redo_stack == ()
        assert p.last_void_tx_id is None
        assert p.void_depth == 0
        assert p.cooldown_until is None

        # Un-voiding tx_5 after forward progress MUST fail (permanently sealed)
        late_redo = make_void(7, "tx_7", 140.0, target_tx_id="tx_5")
        with pytest.raises(CoreError) as exc_info:
            apply_event([*events, undo, new_evid], late_redo, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION

    def test_max_void_depth_makes_decision_final_without_rejecting(self):
        policy = make_policy(
            max_void_depth=3, max_voids_per_node=10, appeal_cooldown_sec=0.0
        )
        events = make_accepted_log(t0=10.0)  # tx_1..tx_4

        # Depth 1: undo tx_3 -> VERIFIED
        v1 = make_void(5, "tx_5", 50.0, target_tx_id="tx_3")
        # Depth 2: redo tx_5 -> ACCEPTED
        v2 = make_void(6, "tx_6", 60.0, target_tx_id="tx_5")
        # Depth 3: undo again via redo tx_6 -> VERIFIED (FINAL)
        v3 = make_void(7, "tx_7", 70.0, target_tx_id="tx_6")

        log = [*events, v1, v2, v3]
        p = project(log, policy, now=70.0)
        assert p.effective_stage is NodeStage.VERIFIED  # NOT rejected!
        assert p.void_depth == 3
        assert p.total_voids == 3

        # Depth 4 attempt fails with VOID_LIMIT_REACHED
        v4 = make_void(8, "tx_8", 80.0, target_tx_id="tx_7")
        with pytest.raises(CoreError) as exc_info:
            apply_event(log, v4, policy)
        assert exc_info.value.code is CoreErrorCode.VOID_LIMIT_REACHED

        # Node can still advance cleanly on a fresh run!
        fresh = make_advance(
            8, "tx_8", 80.0, NodeStage.VERIFIED, NodeStage.EVIDENCED, GateType.EVIDENCE
        )
        p_fwd = apply_event(log, fresh, policy)
        assert p_fwd.effective_stage is NodeStage.EVIDENCED

    def test_max_voids_per_node_blocks_infinite_ttl_resets_without_rejecting(self):
        policy = make_policy(
            max_void_depth=3, max_voids_per_node=2, appeal_cooldown_sec=0.0
        )
        log = [
            make_created(seq=1, tx_id="tx_1", timestamp=10.0),
            make_advance(
                2,
                "tx_2",
                20.0,
                NodeStage.PROPOSAL,
                NodeStage.VERIFIED,
                GateType.SEMANTIC,
            ),
            make_void(3, "tx_3", 30.0, target_tx_id="tx_2"),  # void #1
            make_advance(
                4,
                "tx_4",
                40.0,
                NodeStage.PROPOSAL,
                NodeStage.VERIFIED,
                GateType.SEMANTIC,
            ),
            make_void(5, "tx_5", 50.0, target_tx_id="tx_4"),  # void #2 (cap reached)
            make_advance(
                6,
                "tx_6",
                60.0,
                NodeStage.PROPOSAL,
                NodeStage.VERIFIED,
                GateType.SEMANTIC,
            ),
        ]
        p = project(log, policy, now=60.0)
        assert p.effective_stage is NodeStage.VERIFIED
        assert p.total_voids == 2

        # 3rd void is rejected with VOID_LIMIT_REACHED
        v3 = make_void(7, "tx_7", 70.0, target_tx_id="tx_6")
        with pytest.raises(CoreError) as exc_info:
            apply_event(log, v3, policy)
        assert exc_info.value.code is CoreErrorCode.VOID_LIMIT_REACHED

    def test_atomic_fraud_kill_switch_bypasses_appeal_cooldown(self):
        policy = make_policy(appeal_cooldown_sec=600.0)
        events = make_accepted_log(t0=10.0)  # ACCEPTED at t=40

        # Atomic Fraud Kill-Switch at t=100: TX_VOIDED(tx_2) + NODE_REJECTED(DISPUTE)
        kill_void = make_void(
            5, "tx_5", 100.0, target_tx_id="tx_2", reason_code="FRAUD"
        )
        kill_rej = make_reject(
            6, "tx_6", 100.0, NodeStage.PROPOSAL, GateType.DISPUTE, reason_code="FRAUD"
        )
        p = apply_events(events, [kill_void, kill_rej], policy)
        assert p.base_stage is NodeStage.REJECTED
        assert p.effective_stage is NodeStage.REJECTED
        assert p.stage_deadline is None
        assert p.cooldown_until is None
        assert p.redo_stack == ()
        assert p.active_tx_ids == frozenset({"tx_1", "tx_6"})

    def test_voiding_rejected_node_reverts_to_prior_active_stage(self):
        policy = make_policy(evidenced_sec=300.0, appeal_cooldown_sec=20.0)
        base = make_accepted_log(t0=10.0)[:3]  # EVIDENCED at t=30
        rej = make_reject(4, "tx_4", 40.0, NodeStage.EVIDENCED, GateType.ACCEPTANCE)
        undo_rej = make_void(5, "tx_5", 1000.0, target_tx_id="tx_4")

        p = apply_event([*base, rej], undo_rej, policy)
        assert p.effective_stage is NodeStage.EVIDENCED
        assert p.cooldown_until == pytest.approx(1020.0)
        assert p.stage_deadline == pytest.approx(1320.0)

    def test_apply_events_rejects_empty_candidates(self):
        policy = make_policy()
        e1 = make_created()
        with pytest.raises(CoreError) as exc_info:
            apply_events([e1], [], policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

    def test_nested_rollback_redo_preserves_outer_appeal_cooldown(self):
        """H1: undo(tx4) -> undo(tx3) -> redo(tx3) must NOT erase tx4's cooldown."""
        policy = make_policy(
            proposal_sec=1000.0,
            verified_sec=1000.0,
            evidenced_sec=1000.0,
            appeal_cooldown_sec=600.0,
        )
        events = make_accepted_log(t0=10.0)  # tx_1..tx_4, ACCEPTED at t=40
        undo_acc = make_void(5, "tx_5", 50.0, target_tx_id="tx_4")  # cooldown -> 650
        undo_ev = make_void(6, "tx_6", 51.0, target_tx_id="tx_3")  # cooldown -> 651
        redo_ev = make_void(7, "tx_7", 52.0, target_tx_id="tx_6")  # restores EVIDENCED

        nested_log = [*events, undo_acc, undo_ev, redo_ev]
        p = project(nested_log, policy, now=52.0)
        assert p.effective_stage is NodeStage.EVIDENCED
        assert p.cooldown_until is not None
        assert p.cooldown_until >= 650.0

        # At t=53, committing a fresh ACCEPTED MUST be blocked by tx_4's appeal window.
        early_acc = make_advance(
            8,
            "tx_8",
            53.0,
            NodeStage.EVIDENCED,
            NodeStage.ACCEPTED,
            GateType.ACCEPTANCE,
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event(nested_log, early_acc, policy)
        assert exc_info.value.code is CoreErrorCode.APPEAL_COOLDOWN_ACTIVE

        # Once outer appeal cooldown elapses (t >= cooldown_until), forward succeeds.
        after_cd = make_advance(
            8,
            "tx_8",
            p.cooldown_until,
            NodeStage.EVIDENCED,
            NodeStage.ACCEPTED,
            GateType.ACCEPTANCE,
        )
        p_done = apply_event(nested_log, after_cd, policy)
        assert p_done.effective_stage is NodeStage.ACCEPTED

    def test_fraud_kill_switch_cannot_follow_redo_restoring_terminal(self):
        """A2: Killing ACCEPTED works via TX_VOIDED(tx_4)+REJECT; Redo+REJECT fails."""
        policy = make_policy(appeal_cooldown_sec=60.0)
        events = make_accepted_log(t0=10.0)  # tx_1..tx_4

        # Killing ACCEPTED directly via TX_VOIDED(tx_4) + NODE_REJECTED(DISPUTE) works
        # and pops tx_4 off active_tx_ids (so descendants become TAINTED).
        kill_ok = apply_events(
            events,
            [
                make_void(5, "tx_5", 50.0, target_tx_id="tx_4", reason_code="FRAUD"),
                make_reject(
                    6,
                    "tx_6",
                    50.0,
                    NodeStage.EVIDENCED,
                    GateType.DISPUTE,
                    reason_code="FRAUD",
                ),
            ],
            policy,
        )
        assert kill_ok.effective_stage is NodeStage.REJECTED
        assert "tx_4" not in kill_ok.active_tx_ids

        # Trying to append NODE_REJECTED(DISPUTE) after a Redo that restores ACCEPTED
        # MUST fail with INVALID_TRANSITION (terminal stages cannot be rejected without
        # first popping the terminal tx off active_chain).
        undo_acc = make_void(5, "tx_5", 50.0, target_tx_id="tx_4")
        redo_acc = make_void(6, "tx_6", 55.0, target_tx_id="tx_5")
        bad_rej = make_reject(
            7, "tx_7", 55.0, NodeStage.ACCEPTED, GateType.DISPUTE, reason_code="FRAUD"
        )
        with pytest.raises(CoreError) as exc_info:
            apply_events([*events, undo_acc], [redo_acc, bad_rej], policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_TRANSITION

    def test_float_precision_ttl_collapse_rejected(self):
        """M7: Positive TTL collapsing under float addition must not silently expire."""
        policy = make_policy(proposal_sec=1e-10)
        e1 = make_created(timestamp=1e16)
        assert e1.timestamp + policy.stage_ttls.proposal_sec == e1.timestamp
        with pytest.raises(CoreError) as exc_info:
            project([e1], policy, now=1e16)
        assert exc_info.value.code in {
            CoreErrorCode.INVALID_EVENT_LOG,
            CoreErrorCode.INVALID_POLICY,
        }

    def test_contradictory_event_kind_discriminator_rejected(self):
        """M8: Event dataclass whose `.kind` disagrees with its class is rejected."""
        policy = make_policy()
        e1 = make_created(seq=1, tx_id="tx_1", timestamp=10.0)

        bad_created = NodeCreatedEvent(
            seq=1,
            tx_id="tx_1",
            timestamp=10.0,
            actor_id="a",
            node_id="n1",
            direction_id="dir_alpha",
            lineage_kind=e1.lineage_kind,
            parents=(),
            payload_hash="a" * 64,
            kind=EventKind.TX_VOIDED,
        )
        with pytest.raises(CoreError) as exc_info:
            project([bad_created], policy, now=10.0)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

        bad_adv = StageAdvancedEvent(
            seq=2,
            tx_id="tx_2",
            timestamp=20.0,
            actor_id="a",
            from_stage=NodeStage.PROPOSAL,
            to_stage=NodeStage.VERIFIED,
            gate=GateType.SEMANTIC,
            gate_receipt_hash="b" * 64,
            kind=EventKind.TX_VOIDED,
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event([e1], bad_adv, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

        bad_rej = NodeRejectedEvent(
            seq=2,
            tx_id="tx_2",
            timestamp=20.0,
            actor_id="a",
            from_stage=NodeStage.PROPOSAL,
            gate=GateType.SEMANTIC,
            reason_code="FAIL",
            gate_receipt_hash="c" * 64,
            kind=EventKind.STAGE_ADVANCED,
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event([e1], bad_rej, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG

        e2 = make_advance(
            2, "tx_2", 20.0, NodeStage.PROPOSAL, NodeStage.VERIFIED, GateType.SEMANTIC
        )
        bad_void = TxVoidedEvent(
            seq=3,
            tx_id="tx_3",
            timestamp=30.0,
            actor_id="a",
            target_tx_id="tx_2",
            reason_code="VOID",
            gate_receipt_hash="d" * 64,
            kind=EventKind.NODE_REJECTED,
        )
        with pytest.raises(CoreError) as exc_info:
            apply_event([e1, e2], bad_void, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_EVENT_LOG
