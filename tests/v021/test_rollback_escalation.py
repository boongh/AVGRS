"""Rollback-specific restrictions apply even with role separation disabled."""

import pytest

from ._swarm import ARBITRATE, AUDIT, RUN, VOTE


def test_reacceptance_needs_two_fresh_sponsors(swarm):
    s = swarm()
    s.direction()
    nid = s.accepted()
    s.overturn(nid)
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    assert s.vote("second")["gate_outcome"] == "PENDING"
    s.claim("second-pat", VOTE, status=204)
    assert s.vote("third")["effective_stage"] == "ACCEPTED"


@pytest.mark.parametrize("kind", [AUDIT, RUN])
def test_global_cooldown_then_persistent_node_exclusion(swarm, kind):
    s = swarm(rollback_slash_cooldown_sec=7, dispute_min_rep=15)
    s.direction()
    nid = s.accepted()
    s.direction("elsewhere")
    s.propose(direction="elsewhere")
    if kind == RUN:
        s.submit(
            "other",
            s.claim("other", AUDIT, direction="elsewhere"),
            verdict="PASS",
            rubric_receipt={},
        )
    s.overturn(nid)
    s.clock.advance(6)
    s.claim("first-pat", kind, direction="elsewhere", status=429)
    s.clock.advance(1)
    s.claim("first", kind, direction="elsewhere")
    s.claim("first-pat", VOTE, status=204)
    s.dispute(nid, target=s.node(nid)["head_tx_id"])
    assert s.rep("first") >= s.cfg.dispute_min_rep
    s.claim("first-pat", ARBITRATE, status=204)
    s.claim("fresh", ARBITRATE)
    other = s.accepted(actor="other")
    s.dispute(other)
    assert s.claim("first-pat", ARBITRATE)["node_id"] == other


@pytest.mark.parametrize("mode", ["NONE", "STRICT_NODE"])
def test_redo_clears_only_rollback_exclusion(swarm, mode):
    s = swarm(rollback_slash_cooldown_sec=3, dispute_min_rep=15)
    s.direction(role_separation_mode=mode)
    nid = s.accepted()
    undo = s.overturn(nid)
    s.clock.advance(3)
    assert s.rep("first") >= s.cfg.dispute_min_rep
    s.dispute(nid, "other", undo)
    for actor in ("first", "judge") if mode == "STRICT_NODE" else ("first",):
        s.claim(actor, ARBITRATE, status=204)
    s.decide(actor="appeal")
    assert s.node(nid)["effective_stage"] == "ACCEPTED"
    s.dispute(nid, "fresh")
    s.claim("first-pat", ARBITRATE, status=204 if mode == "STRICT_NODE" else 200)


@pytest.mark.parametrize("mode", ["DOER_CHECKER", "STRICT_NODE"])
def test_repin_checks_child_history_and_both_new_parent_signers(swarm, mode):
    s = swarm(rollback_slash_cooldown_sec=2)
    s.direction(role_separation_mode=mode, appeal_cooldown_sec=2)
    parent = s.accepted()
    old = s.node(parent)
    child = s.evidenced(parent=old)
    s.vote("replica")
    s.overturn(parent)
    s.clock.advance(2)
    s.vote("second")
    s.vote("third")
    s.request(
        "POST",
        f"/nodes/{child}/repins",
        "other",
        {
            "parent_node_id": parent,
            "old_parent_tx_id": old["head_tx_id"],
            "new_parent_tx_id": s.node(parent)["head_tx_id"],
            "rationale": "Revalidated",
        },
        status=201,
    )
    blocked = (
        ("author", "runner", "other")
        if mode == "DOER_CHECKER"
        else ("author", "runner", "auditor", "replica", "other", "second", "third")
    )
    for who in blocked:
        s.claim(who + "-pat", "REPIN_REVIEW", status=204)
    assert s.claim("fresh", "REPIN_REVIEW")["node_id"] == child


@pytest.mark.parametrize("kind,actor", [(AUDIT, "auditor"), (RUN, "runner")])
def test_voided_upstream_signers_cannot_repeat_their_work(swarm, kind, actor):
    s = swarm(rollback_slash_cooldown_sec=3)
    s.direction()
    nid = s.propose()
    s.audit()
    if kind == RUN:
        s.evidence()
    s.overturn(nid)
    s.clock.advance(3)
    assert s.rep(actor) >= s.cfg.audit_min_rep
    s.claim(actor + "-pat", kind, status=204)
    assert s.claim("fresh", kind)["node_id"] == nid


def test_escalation_survives_repeated_and_deeper_rollbacks_but_is_node_local(swarm):
    s = swarm()
    s.direction()
    nid = s.accepted()
    s.overturn(nid)
    assert s.vote("second")["gate_outcome"] == "PENDING"
    assert s.vote("third")["effective_stage"] == "ACCEPTED"
    evidence = s.node(nid)["active_chain"][2]["tx_id"]
    s.overturn(nid, evidence, actor="other", judge="appeal")
    s.evidence("replica")
    assert s.vote("fresh")["gate_outcome"] == "PENDING"
    assert s.vote("challenger")["effective_stage"] == "ACCEPTED"
    other = s.propose(actor="other")
    s.audit()
    s.evidence("replica")
    assert s.vote("fresh")["effective_stage"] == "ACCEPTED"
    assert s.node(other)["effective_stage"] == "ACCEPTED"


@pytest.mark.parametrize("restore", [False, True])
def test_strict_history_survives_redo_or_forward_seal(swarm, restore):
    s = swarm(rollback_slash_cooldown_sec=2, dispute_min_rep=10)
    s.direction(role_separation_mode="STRICT_NODE", required_acceptance_count=2)
    nid = s.evidenced()
    s.vote("first", "FAIL")
    s.vote("second")
    s.vote("third")
    undo = s.overturn(nid)
    s.clock.advance(2)
    if restore:
        s.overturn(nid, undo, actor="other", judge="appeal")
        s.clock.advance(2)
    else:
        for actor in ("first", "second", "third", "judge", "challenger"):
            s.claim(actor + "-pat", VOTE, status=204)
        s.vote("other")
        s.vote("appeal")
    assert s.node(nid)["effective_stage"] == "ACCEPTED"
    s.dispute(nid, "replica")
    for actor in ("first", "second", "third", "judge", "challenger", "other", "appeal"):
        assert s.rep(actor) >= s.cfg.dispute_min_rep
        s.claim(actor + "-pat", ARBITRATE, status=204)
    assert s.claim("fresh", ARBITRATE)["node_id"] == nid
