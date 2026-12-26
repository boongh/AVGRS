"""Sequential voting, sponsor uniqueness, attribution and Item 16."""

import pytest

from ._swarm import ARBITRATE, VOTE


@pytest.mark.parametrize("verdict,stage", [("PASS", "ACCEPTED"), ("FAIL", "REJECTED")])
def test_matching_votes_commit_once(swarm, verdict, stage):
    s = swarm()
    s.direction(required_acceptance_count=2)
    nid = s.evidenced()
    before = s.node(nid)
    first = s.vote("first", verdict)
    assert first["gate_outcome"] == "PENDING" and first["tx_ids"] == []
    assert s.node(nid)["head_tx_id"] == before["head_tx_id"]
    s.claim("first-pat", VOTE, status=204)
    assert not s.ledger("TX_ACTIVE", "first", nid)
    result = s.vote("second", verdict)
    assert result["gate_outcome"] == "COMMIT" and result["effective_stage"] == stage
    assert len(result["tx_ids"]) == 1
    assert len(s.node(nid)["active_chain"]) == len(before["active_chain"]) + 1
    if stage == "ACCEPTED":
        rows = s.db.execute(
            "SELECT id FROM stage_attestations WHERE node=? AND tx=?",
            (nid, result["tx_ids"][0]),
        )
        assert {row[0] for row in rows} == {
            first["attestation_id"],
            result["attestation_id"],
        }
    s.claim("third", VOTE, status=204)


@pytest.mark.parametrize("majority,stage", [("PASS", "ACCEPTED"), ("FAIL", "REJECTED")])
@pytest.mark.parametrize("dissenter", ["first", "second"])
def test_split_retains_dissent_but_only_majority_bears_outcome(
    swarm, majority, stage, dissenter
):
    s = swarm(rollback_slash_cooldown_sec=3)
    s.direction(required_acceptance_count=2)
    nid = s.evidenced()
    minority = "PASS" if majority == "FAIL" else "FAIL"
    ids = set()
    for actor in ("first", "second"):
        res = s.vote(actor, minority if actor == dissenter else majority)
        ids.add(res["attestation_id"])
        assert res["gate_outcome"] == "PENDING" and not res["tx_ids"]
        assert s.node(nid)["effective_stage"] == "EVIDENCED"
    for actor in ("first-pat", "second-pat"):
        s.claim(actor, VOTE, status=204)
    final = s.vote("third", majority)
    assert final["effective_stage"] == stage
    ids.add(final["attestation_id"])
    assert len(ids) == 3
    assert ids <= {
        r[0]
        for r in s.db.execute("SELECT id FROM stage_attestations WHERE node=?", (nid,))
    }
    winners = {"first", "second", "third"} - {dissenter}
    credits = s.ledger("TX_ACTIVE", node=nid)
    assert {
        r["sponsor_actor_id"] for r in credits if r["gate"] == "ACCEPTANCE"
    } == winners
    s.overturn(nid)
    for w in winners:
        assert s.rep(w) < 40
    assert s.rep(dissenter) == 40
    s.clock.advance(3)
    for actor in winners:
        s.claim(actor, VOTE, status=204)
    assert s.vote(dissenter)["gate_outcome"] == "PENDING"


def test_wait_for_tiebreaker_until_normal_expiry(swarm):
    s = swarm()
    s.direction(
        required_acceptance_count=2,
        role_separation_mode="STRICT_NODE",
        credit_settlement_mode="ON_TERMINAL",
    )
    nid = s.evidenced()
    for actor in (
        "third",
        "replica",
        "other",
        "judge",
        "challenger",
        "appeal",
        "fresh",
    ):
        s.seed(actor, 0)
    s.vote()
    s.vote("second", "FAIL", rejection_scope="EVIDENCE_INVALID")
    deadline = s.node(nid)["stage_deadline"]
    s.flush(deadline - s.clock.now() - 1)
    for actor in ("first", "second", "author", "auditor", "runner", "third"):
        s.claim(actor, VOTE, status=204)
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    s.flush(1)
    assert s.node(nid)["effective_stage"] == "EXPIRED"
    assert s.rep("auditor") == 40 and s.rep("runner") == 40


def test_pending_vote_survives_ancestor_quarantine(swarm):
    s = swarm()
    # Keep the reverted parent out of the vote queue during the quarantine.
    s.direction(required_acceptance_count=2, appeal_cooldown_sec=30)
    parent = s.evidenced()
    s.vote("replica")
    s.vote("fresh")
    child = s.evidenced(parent=s.node(parent))
    assert s.vote()["gate_outcome"] == "PENDING"
    held = s.claim("second", VOTE)
    undo = s.overturn(parent)
    assert s.node(child)["tainted"]
    s.claim("third", VOTE, status=204)
    s.overturn(parent, undo, actor="other", judge="appeal")
    assert not s.node(child)["tainted"]
    err = s.submit("second", held, verdict="PASS", review_receipt={}, status=409)
    assert err["error"]["code"] == "STAGE_INVALIDATED"
    s.claim("first-pat", VOTE, status=204)
    assert s.vote("third")["effective_stage"] == "ACCEPTED"


def test_dissent_is_still_history_for_dispute_review(swarm):
    s = swarm()
    s.direction(required_acceptance_count=2, role_separation_mode="STRICT_NODE")
    nid = s.evidenced()
    s.vote("first", "FAIL")
    s.vote("second")
    s.vote("third")
    s.dispute(nid)
    for actor in ("first", "second", "third"):
        s.claim(actor, ARBITRATE, status=204)
    s.decide()


def test_an_unavailable_tiebreaker_can_return_before_expiry(swarm):
    s = swarm()
    s.direction(required_acceptance_count=2, role_separation_mode="STRICT_NODE")
    nid = s.evidenced()
    s.vote()
    assert s.vote("second", "FAIL")["gate_outcome"] == "PENDING"
    s.seed("third", 0)
    s.claim("third", VOTE, status=204)
    s.clock.advance(5)
    s.seed("third", 40)
    assert s.vote("third")["effective_stage"] == "ACCEPTED"
    assert s.node(nid)["effective_stage"] == "ACCEPTED"


@pytest.mark.parametrize("assigned", [False, True])
def test_parallel_acceptance_lease_slots_then_one_tiebreaker(
    swarm, monkeypatch, assigned
):
    from avgrs.service import AssignedLeaseScheduler

    from ._swarm import AUDIT

    order = iter(["first", "second", "third"])

    def draw(self, item_id, work_kind, now, eligible):
        actor = "auditor" if work_kind == AUDIT else next(order)
        assert actor in eligible
        return actor

    if assigned:
        monkeypatch.setattr(AssignedLeaseScheduler, "draw_sponsor", draw)
    s = swarm(assigned=assigned)
    s.direction(required_acceptance_count=2, max_concurrent_leases=3)
    nid = s.evidenced()
    leases = {who: s.claim(who, VOTE) for who in ("first", "second")}
    for who, verdict in (("first", "PASS"), ("second", "FAIL"), ("third", "PASS")):
        lease = leases[who] if who in leases else s.claim(who, VOTE)
        assert lease["node_id"] == nid
        s.claim("fresh", VOTE, status=204)
        extra = (
            {"rejection_scope": "EMPIRICAL_FAILURE"} if verdict == "FAIL" else {}
        )
        result = s.submit(
            who, lease, verdict=verdict, review_receipt={}, **extra
        )
        assert result["gate_outcome"] == ("COMMIT" if who == "third" else "PENDING")
    assert s.node(nid)["effective_stage"] == "ACCEPTED"


def test_own_rollback_discards_pending_acceptance_attempt(swarm):
    s = swarm()
    s.direction(required_acceptance_count=2)
    nid = s.evidenced()
    assert s.vote("first", "FAIL")["gate_outcome"] == "PENDING"
    s.overturn(nid)
    assert s.node(nid)["effective_stage"] == "VERIFIED"
    s.evidence("replica")
    assert s.vote("first")["gate_outcome"] == "PENDING"
    assert s.vote("second")["effective_stage"] == "ACCEPTED"
    assert s.rep("runner") < 40 and s.rep("auditor") == 40
