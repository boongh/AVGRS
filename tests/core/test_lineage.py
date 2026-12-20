"""LOCKED M1-T: Structural DAG, derived TAINTED, and informational edge unit tests."""

from __future__ import annotations

import pytest

from avgrs.core import (
    CoreError,
    CoreErrorCode,
    GateType,
    InformationalEdge,
    InformationalRelation,
    LineageKind,
    NodeStage,
    PinnedParent,
    apply_event,
    compute_taint,
    is_informational_edge_active,
    project,
    validate_informational_edge,
    validate_structural_parents,
)

from ._helpers import (
    make_accepted_log,
    make_advance,
    make_created,
    make_policy,
    make_reject,
    make_void,
)


class TestValidateStructuralParents:
    def test_novel_exploit_combined_happy_paths(self):
        policy = make_policy("dir_a")
        p1_log = make_accepted_log("p1", direction_id="dir_a", prefix="p1")
        p2_log = make_accepted_log("p2", direction_id="dir_a", prefix="p2")
        projs = {
            "p1": project(p1_log, policy, now=100.0),
            "p2": project(p2_log, policy, now=100.0),
        }

        validate_structural_parents("c0", "dir_a", LineageKind.NOVEL, [], projs, policy)
        validate_structural_parents(
            "c1",
            "dir_a",
            LineageKind.EXPLOIT,
            [PinnedParent("p1", "p1_4")],
            projs,
            policy,
        )
        validate_structural_parents(
            "c2",
            "dir_a",
            LineageKind.COMBINED,
            [PinnedParent("p1", "p1_4"), PinnedParent("p2", "p2_4")],
            projs,
            policy,
        )

    @pytest.mark.parametrize(
        ("kind", "parents"),
        [
            (LineageKind.NOVEL, [PinnedParent("p1", "p1_4")]),
            (LineageKind.EXPLOIT, []),
            (
                LineageKind.EXPLOIT,
                [PinnedParent("p1", "p1_4"), PinnedParent("p2", "p2_4")],
            ),
            (LineageKind.COMBINED, []),
            (LineageKind.COMBINED, [PinnedParent("p1", "p1_4")]),
            (
                LineageKind.COMBINED,
                [PinnedParent("p1", "p1_4"), PinnedParent("p1", "p1_4")],
            ),
        ],
    )
    def test_wrong_arity_or_duplicate_parents_rejected(self, kind, parents):
        policy = make_policy("dir_a")
        projs = {
            "p1": project(
                make_accepted_log("p1", direction_id="dir_a", prefix="p1"),
                policy,
                100.0,
            ),
            "p2": project(
                make_accepted_log("p2", direction_id="dir_a", prefix="p2"),
                policy,
                100.0,
            ),
        }
        with pytest.raises(CoreError) as exc_info:
            validate_structural_parents("child", "dir_a", kind, parents, projs, policy)
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

    def test_self_parent_rejected(self):
        policy = make_policy("dir_a")
        projs = {
            "p1": project(
                make_accepted_log("p1", direction_id="dir_a", prefix="p1"),
                policy,
                100.0,
            ),
        }
        with pytest.raises(CoreError) as exc_info:
            validate_structural_parents(
                "p1",
                "dir_a",
                LineageKind.EXPLOIT,
                [PinnedParent("p1", "p1_4")],
                projs,
                policy,
            )
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

    def test_cross_direction_structural_parent_rejected(self):
        pol_a = make_policy("dir_a")
        pol_b = make_policy("dir_b")
        projs = {
            "p_b": project(
                make_accepted_log("p_b", direction_id="dir_b", prefix="pb"),
                pol_b,
                100.0,
            ),
        }
        with pytest.raises(CoreError) as exc_info:
            validate_structural_parents(
                "c_a",
                "dir_a",
                LineageKind.EXPLOIT,
                [PinnedParent("p_b", "pb_4")],
                projs,
                pol_a,
            )
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

    def test_parent_not_accepted_or_wrong_tx_pin_rejected(self):
        policy = make_policy("dir_a")
        p_ver = project(
            make_accepted_log("p_ver", direction_id="dir_a", prefix="pv")[:2],
            policy,
            100.0,
        )
        p_acc = project(
            make_accepted_log("p_acc", direction_id="dir_a", prefix="pa"), policy, 100.0
        )
        projs = {"p_ver": p_ver, "p_acc": p_acc}

        # Parent only in VERIFIED
        with pytest.raises(CoreError) as exc_info:
            validate_structural_parents(
                "c1",
                "dir_a",
                LineageKind.EXPLOIT,
                [PinnedParent("p_ver", "pv_2")],
                projs,
                policy,
            )
        assert exc_info.value.code is CoreErrorCode.PARENT_NOT_ACCEPTED

        # Parent is ACCEPTED, but child pins VERIFIED tx (pa_2) instead of pa_4
        with pytest.raises(CoreError) as exc_info:
            validate_structural_parents(
                "c2",
                "dir_a",
                LineageKind.EXPLOIT,
                [PinnedParent("p_acc", "pa_2")],
                projs,
                policy,
            )
        assert exc_info.value.code is CoreErrorCode.PARENT_NOT_ACCEPTED

        # Missing parent
        with pytest.raises(CoreError) as exc_info:
            validate_structural_parents(
                "c3",
                "dir_a",
                LineageKind.EXPLOIT,
                [PinnedParent("missing", "m_4")],
                projs,
                policy,
            )
        assert exc_info.value.code is CoreErrorCode.PARENT_NOT_ACCEPTED

    def test_branching_off_tainted_parent_rejected(self):
        policy = make_policy("dir_a")
        gp_log = make_accepted_log("gp", direction_id="dir_a", prefix="gp")
        p_log = make_accepted_log(
            "p",
            direction_id="dir_a",
            prefix="p",
            lineage_kind=LineageKind.EXPLOIT,
            parents=[PinnedParent("gp", "gp_4")],
        )
        # Void gp's evidence -> gp reverts -> p is ACCEPTED but TAINTED
        gp_voided = [*gp_log, make_void(5, "gp_5", 80.0, target_tx_id="gp_3")]
        projs = {
            "gp": project(gp_voided, policy, now=80.0),
            "p": project(p_log, policy, now=80.0),
        }
        assert compute_taint("p", projs).tainted is True

        with pytest.raises(CoreError) as exc_info:
            validate_structural_parents(
                "c",
                "dir_a",
                LineageKind.EXPLOIT,
                [PinnedParent("p", "p_4")],
                projs,
                policy,
            )
        assert exc_info.value.code is CoreErrorCode.PARENT_TAINTED


class TestDerivedTransitiveTaint:
    def test_undo_quarantines_transitive_descendants_and_redo_self_heals(self):
        policy = make_policy("dir_a", appeal_cooldown_sec=30.0)
        gp_log = make_accepted_log("gp", direction_id="dir_a", prefix="gp", t0=10.0)
        p_log = make_accepted_log(
            "p",
            direction_id="dir_a",
            prefix="p",
            t0=50.0,
            lineage_kind=LineageKind.EXPLOIT,
            parents=[PinnedParent("gp", "gp_4")],
        )
        gc_log = make_accepted_log(
            "gc",
            direction_id="dir_a",
            prefix="gc",
            t0=100.0,
            lineage_kind=LineageKind.EXPLOIT,
            parents=[PinnedParent("p", "p_4")],
        )

        # Initially clean
        projs = {
            "gp": project(gp_log, policy, 150.0),
            "p": project(p_log, policy, 150.0),
            "gc": project(gc_log, policy, 150.0),
        }
        assert compute_taint("gp", projs).tainted is False
        assert compute_taint("p", projs).tainted is False
        assert compute_taint("gc", projs).tainted is False

        # Undo gp_3 -> gp reverts; BOTH p and gc become TAINTED with zero child writes
        gp_undo = make_void(5, "gp_5", 200.0, target_tx_id="gp_3")
        projs["gp"] = apply_event(gp_log, gp_undo, policy)
        taint_p = compute_taint("p", projs)
        taint_gc = compute_taint("gc", projs)
        assert taint_p.tainted is True
        assert taint_p.broken_pins == (("p", PinnedParent("gp", "gp_4")),)
        assert taint_gc.tainted is True
        assert taint_gc.broken_pins == (("p", PinnedParent("gp", "gp_4")),)

        # Redo gp_5 -> gp_4 restored -> BOTH p and gc self-heal!
        gp_redo = make_void(6, "gp_6", 210.0, target_tx_id="gp_5")
        projs["gp"] = apply_event([*gp_log, gp_undo], gp_redo, policy)
        assert compute_taint("p", projs).tainted is False
        assert compute_taint("gc", projs).tainted is False

    def test_re_accepting_parent_after_seal_leaves_old_child_permanently_tainted(self):
        policy = make_policy("dir_a", appeal_cooldown_sec=0.0)
        p_log = make_accepted_log("p", direction_id="dir_a", prefix="p", t0=10.0)
        c_log = make_accepted_log(
            "c",
            direction_id="dir_a",
            prefix="c",
            t0=50.0,
            lineage_kind=LineageKind.EXPLOIT,
            parents=[PinnedParent("p", "p_4")],
        )

        # Undo p_3, then re-evidence (p_6) and re-accept (p_7 != p_4)
        p_log2 = [
            *p_log,
            make_void(5, "p_5", 100.0, target_tx_id="p_3"),
            make_advance(
                6,
                "p_6",
                110.0,
                NodeStage.VERIFIED,
                NodeStage.EVIDENCED,
                GateType.EVIDENCE,
            ),
            make_advance(
                7,
                "p_7",
                120.0,
                NodeStage.EVIDENCED,
                NodeStage.ACCEPTED,
                GateType.ACCEPTANCE,
            ),
        ]
        projs = {
            "p": project(p_log2, policy, now=130.0),
            "c": project(c_log, policy, now=130.0),
        }
        assert projs["p"].effective_stage is NodeStage.ACCEPTED
        assert compute_taint("c", projs).tainted is True


class TestInformationalEdges:
    def test_revises_same_direction_allows_rejected_target_and_does_not_taint(self):
        policy = make_policy("dir_a")
        bad_log = [
            make_created(
                node_id="n_bad", direction_id="dir_a", tx_id="b_1", timestamp=10.0
            ),
            make_reject(2, "b_2", 20.0, NodeStage.PROPOSAL, GateType.SEMANTIC),
        ]
        fix_log = make_accepted_log("n_fix", direction_id="dir_a", prefix="f", t0=30.0)
        projs = {
            "n_bad": project(bad_log, policy, 100.0),
            "n_fix": project(fix_log, policy, 100.0),
        }

        edge = InformationalEdge(
            source_node_id="n_fix",
            target_node_id="n_bad",
            relation=InformationalRelation.REVISES,
            source_tx_id="f_1",
        )
        validate_informational_edge(edge, projs)
        assert is_informational_edge_active(edge, projs) is True
        assert compute_taint("n_fix", projs).tainted is False

    def test_ported_from_cross_direction_does_not_taint_when_source_rolls_back(self):
        pol_a = make_policy("dir_a")
        pol_b = make_policy("dir_b")
        a_log = make_accepted_log("a1", direction_id="dir_a", prefix="a", t0=10.0)
        b_log = make_accepted_log("b1", direction_id="dir_b", prefix="b", t0=50.0)
        projs = {
            "a1": project(a_log, pol_a, 100.0),
            "b1": project(b_log, pol_b, 100.0),
        }

        edge = InformationalEdge(
            source_node_id="b1",
            target_node_id="a1",
            relation=InformationalRelation.PORTED_FROM,
            source_tx_id="b_1",
            target_tx_id="a_4",
        )
        validate_informational_edge(edge, projs)

        # Roll back a1 in Direction A -> b1 in Direction B MUST remain untainted!
        projs["a1"] = apply_event(
            a_log, make_void(5, "a_5", 120.0, target_tx_id="a_3"), pol_a
        )
        assert compute_taint("b1", projs).tainted is False

    def test_ported_from_same_direction_rejected(self):
        pol_a = make_policy("dir_a")
        projs = {
            "a1": project(
                make_accepted_log("a1", direction_id="dir_a", prefix="a"), pol_a, 100.0
            ),
            "a2": project(
                make_accepted_log("a2", direction_id="dir_a", prefix="b"), pol_a, 100.0
            ),
        }
        edge = InformationalEdge(
            "a2", "a1", InformationalRelation.PORTED_FROM, source_tx_id="b_1"
        )
        with pytest.raises(CoreError) as exc_info:
            validate_informational_edge(edge, projs)
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

    def test_supports_and_contradicts_accepted_only_and_deactivate_on_void(self):
        pol_a = make_policy("dir_a")
        pol_b = make_policy("dir_b")
        a_log = make_accepted_log("a1", direction_id="dir_a", prefix="a", t0=10.0)
        b_log = make_accepted_log("b1", direction_id="dir_b", prefix="b", t0=10.0)
        rej_log = [
            make_created(
                node_id="r1", direction_id="dir_a", tx_id="r_1", timestamp=10.0
            ),
            make_reject(2, "r_2", 20.0, NodeStage.PROPOSAL, GateType.SEMANTIC),
        ]
        projs = {
            "a1": project(a_log, pol_a, 100.0),
            "b1": project(b_log, pol_b, 100.0),
            "r1": project(rej_log, pol_a, 100.0),
        }

        # REJECTED node can NEVER emit CONTRADICTS or SUPPORTS
        bad_edge = InformationalEdge(
            "r1", "a1", InformationalRelation.CONTRADICTS, source_tx_id="r_2"
        )
        with pytest.raises(CoreError) as exc_info:
            validate_informational_edge(bad_edge, projs)
        assert exc_info.value.code is CoreErrorCode.INVALID_LINEAGE

        # ACCEPTED node b1 emits cross-direction CONTRADICTS pinned to b_4
        good_edge = InformationalEdge(
            "b1", "a1", InformationalRelation.CONTRADICTS, source_tx_id="b_4"
        )
        validate_informational_edge(good_edge, projs)
        assert is_informational_edge_active(good_edge, projs) is True

        # Voiding b_4 automatically deactivates the CONTRADICTS edge
        b_undo = make_void(5, "b_5", 110.0, target_tx_id="b_4")
        projs["b1"] = apply_event(b_log, b_undo, pol_b)
        assert is_informational_edge_active(good_edge, projs) is False

        # Redoing b_5 automatically reactivates the CONTRADICTS edge
        b_redo = make_void(6, "b_6", 120.0, target_tx_id="b_5")
        projs["b1"] = apply_event([*b_log, b_undo], b_redo, pol_b)
        assert is_informational_edge_active(good_edge, projs) is True

    def test_revises_allows_healthy_accepted_and_active_targets_without_tainting(self):
        """A1: REVISES intentionally allows healthy ACCEPTED and active targets."""
        policy = make_policy("dir_a")
        healthy_acc = make_accepted_log("a_acc", direction_id="dir_a", prefix="aa")
        active_prop = [
            make_created(
                node_id="a_prop", direction_id="dir_a", tx_id="ap_1", timestamp=20.0
            )
        ]
        rev_acc = make_accepted_log(
            "a_rev1", direction_id="dir_a", prefix="r1", t0=50.0
        )
        rev_prop = [
            make_created(
                node_id="a_rev2", direction_id="dir_a", tx_id="r2_1", timestamp=60.0
            )
        ]
        projs = {
            "a_acc": project(healthy_acc, policy, 100.0),
            "a_prop": project(active_prop, policy, 100.0),
            "a_rev1": project(rev_acc, policy, 100.0),
            "a_rev2": project(rev_prop, policy, 100.0),
        }

        edge_acc = InformationalEdge(
            source_node_id="a_rev1",
            target_node_id="a_acc",
            relation=InformationalRelation.REVISES,
            source_tx_id="r1_1",
        )
        edge_prop = InformationalEdge(
            source_node_id="a_rev2",
            target_node_id="a_prop",
            relation=InformationalRelation.REVISES,
            source_tx_id="r2_1",
        )
        validate_informational_edge(edge_acc, projs)
        validate_informational_edge(edge_prop, projs)
        assert is_informational_edge_active(edge_acc, projs) is True
        assert is_informational_edge_active(edge_prop, projs) is True
        # Target remains healthy ACCEPTED and untainted.
        assert projs["a_acc"].effective_stage is NodeStage.ACCEPTED
        assert compute_taint("a_acc", projs).tainted is False
        assert compute_taint("a_rev1", projs).tainted is False
