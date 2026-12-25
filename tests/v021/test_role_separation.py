"""§11.1 Sponsor separation and preservation of negative findings."""

import pytest

from ._swarm import ARBITRATE, AUDIT, RUN, VOTE


def test_zero_score_remains_publishable_and_buildable(swarm):
    s = swarm()
    s.direction()
    nid = s.propose()
    s.audit()
    assert s.evidence(score=0)["effective_stage"] == "EVIDENCED"
    s.vote()
    parent = s.node(nid)
    assert parent["metrics"]["primary_score"] == 0
    child = s.propose(parent=parent)
    assert s.node(child)["parents"][0]["parent_tx_id"] == parent["head_tx_id"]


def test_none_keeps_duplicate_and_self_attestation_guards(swarm):
    s = swarm()
    s.direction(required_evidence_count=2)
    s.propose()
    s.audit("author-pat")
    s.evidence("author")
    s.claim("author-pat", RUN, status=204)
    s.evidence("runner")
    s.claim("runner-pat", VOTE, status=204)
    s.vote("first")


@pytest.mark.parametrize("mode", ["DOER_CHECKER", "STRICT_NODE"])
def test_sponsor_separation_across_credentials(swarm, mode):
    s = swarm()
    s.direction(role_separation_mode=mode, allow_self_attestation=True)
    nid = s.propose()
    s.claim("author-pat", AUDIT, status=204)
    s.audit()
    for who in ("author-pat", "auditor-pat"):
        s.claim(who, RUN, status=204)
    s.evidence()
    for who in ("author-pat", "runner-pat"):
        s.claim(who, VOTE, status=204)
    if mode == "STRICT_NODE":
        s.claim("auditor-pat", VOTE, status=204)
        s.vote()
    else:
        s.vote("auditor-pat")
    s.dispute(nid)
    for who in ("author", "runner", "auditor", "challenger"):
        s.claim(who + "-pat", ARBITRATE, status=204)
    s.decide()


@pytest.mark.parametrize("mode", ["STRICT_NODE", "DOER_CHECKER"])
def test_proposer_carveout_only_permits_evidence(swarm, mode):
    s = swarm()
    s.direction(role_separation_mode=mode, proposer_can_evidence=True)
    nid = s.propose()
    s.claim("author", AUDIT, status=204)
    s.audit()
    s.evidence("author-pat")
    s.claim("author", VOTE, status=204)
    assert all(r["credit_delta"] == 0.0 for r in s.ledger("TX_ACTIVE", "author"))
    s.vote()
    s.dispute(nid)
    s.claim("author-pat", ARBITRATE, status=204)


def test_none_can_explicitly_disable_proposer_evidence(swarm):
    s = swarm()
    s.direction(proposer_can_evidence=False)
    s.propose()
    s.audit()
    s.claim("author-pat", RUN, status=204)
    s.evidence()


@pytest.mark.parametrize("self_evidence", [False, True])
def test_doer_checker_minimum_pool(swarm, self_evidence):
    s = swarm()
    s.direction(
        role_separation_mode="DOER_CHECKER",
        required_acceptance_count=2,
        proposer_can_evidence=self_evidence,
    )
    s.propose()
    s.audit()
    s.evidence("author" if self_evidence else "runner")
    assert s.vote("auditor")["gate_outcome"] == "PENDING"
    s.claim("auditor-pat", VOTE, status=204)
    assert s.vote("first")["effective_stage"] == "ACCEPTED"


def test_submit_rechecks_strict_eligibility_after_sibling_opens_dispute(swarm):
    s = swarm()
    s.direction(role_separation_mode="STRICT_NODE")
    nid = s.evidenced()
    lease = s.claim("first", VOTE)
    s.dispute(nid, "first-pat")
    err = s.submit("first", lease, verdict="PASS", review_receipt={}, status=403)
    assert err["error"]["code"] == "SELF_ATTESTATION_FORBIDDEN"
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    assert not s.ledger("TX_ACTIVE", "first")


def test_assigned_reviews_fail_closed_until_two_independent_sponsors_qualify(swarm):
    from ._swarm import WORKERS

    s = swarm(assigned=True)
    s.direction(role_separation_mode="STRICT_NODE", required_acceptance_count=2)
    for actor in WORKERS:
        if actor not in {"author", "auditor", "runner"}:
            s.seed(actor, 0)
    # Select the auditor deterministically by leaving one eligible sponsor.
    s.seed("runner", 0)
    nid = s.propose()
    s.audit()
    s.seed("runner", 40)
    s.evidence()
    for actor in ("runner", "auditor", "author", "first"):
        s.claim(actor, VOTE, status=204)
    s.seed("first", 40)
    assert s.vote("first")["gate_outcome"] == "PENDING"
    s.claim("first-pat", VOTE, status=204)
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    s.seed("second", 40)
    assert s.vote("second")["effective_stage"] == "ACCEPTED"
