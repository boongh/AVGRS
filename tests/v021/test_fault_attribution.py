"""Economic consequences of a rejected transition, from the reviewers' receipts."""

import pytest

from ._swarm import VOTE

HYP = "HYPOTHESIS_INVALID"
EV = "EVIDENCE_INVALID"
BOTH = "HYPOTHESIS_AND_EVIDENCE_INVALID"


def replicated(s):
    nid = s.propose()
    s.audit()
    s.evidence()
    s.evidence("replica")
    return nid


@pytest.mark.parametrize(
    "verdict,fields",
    [
        ("PASS", {"rejection_scope": "EMPIRICAL_FAILURE"}),
        ("PASS", {"fault_attestation_indices": [0]}),
        ("FAIL", {"rejection_scope": "FRAUD"}),
        *[
            ("FAIL", {"rejection_scope": EV, "fault_attestation_indices": indices})
            for indices in ([-1], [0, 0], [2])
        ],
    ],
)
def test_invalid_fault_fields_do_not_consume_lease(swarm, verdict, fields):
    s = swarm()
    s.direction(required_evidence_count=2)
    nid = replicated(s)
    lease = s.claim("first", VOTE)
    review = dict(verdict=verdict, review_receipt={}, reason_code="REVIEW")
    s.submit("first", lease, status=400, **review, **fields)
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    # A valid fault report on the same lease rules out blanket schema rejection.
    result = s.submit(
        "first",
        lease,
        verdict="FAIL",
        review_receipt={},
        reason_code="REVIEW",
        rejection_scope=EV,
        fault_attestation_indices=[0],
    )
    assert result["effective_stage"] == "REJECTED"


@pytest.mark.parametrize(
    "scope,indices,voided",
    [
        ("EMPIRICAL_FAILURE", None, []),
        (HYP, None, ["auditor"]),
        (EV, None, ["replica", "runner"]),
        (EV, [0], ["runner"]),
        (EV, [1], ["replica"]),
        (BOTH, [1], ["auditor", "replica"]),
    ],
)
def test_single_fail_voids_only_implicated_pending_without_confirmation(
    swarm, scope, indices, voided
):
    s = swarm()
    s.direction(required_evidence_count=2)
    replicated(s)
    fields = {"rejection_scope": scope}
    if indices is not None:
        fields["fault_attestation_indices"] = indices
    result = s.vote("first", "FAIL", **fields)
    assert result["gate_outcome"] == "COMMIT"
    assert result["effective_stage"] == "REJECTED"
    s.claim("second", VOTE, status=204)
    s.flush(10)
    for sponsor in ("auditor", "runner", "replica"):
        assert s.rep(sponsor) == (40 if sponsor in voided else 42)


def test_one_faulted_vote_neutralizes_settled_credit_without_slash(swarm):
    s = swarm()
    s.direction(credit_settlement_mode="TIMER_WITH_CLAWBACK")
    s.evidenced()
    s.flush(10)
    assert s.rep("runner") == s.rep("auditor") == 42
    s.vote("first", "FAIL", rejection_scope=BOTH)
    # §13.4(5): Single k=1 Neutral removes settled credit (42 -> 40) with zero slash.
    assert s.rep("runner") == s.rep("auditor") == 40


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize(
    "a,b,liable,neutral",
    [
        ((HYP, None), (EV, None), [], ["auditor", "replica", "runner"]),
        ((BOTH, None), (EV, [1]), ["replica"], ["auditor", "runner"]),
        ((BOTH, [0]), (BOTH, [1]), ["auditor"], ["replica", "runner"]),
        ((EV, [0, 1]), (EV, [0]), ["runner"], ["replica"]),
        ((EV, [1]), (EV, [0]), [], ["replica", "runner"]),
        ((BOTH, None), (BOTH, None), ["auditor", "replica", "runner"], []),
    ],
)
def test_consensus_intersects_only_fail_votes(swarm, split, a, b, liable, neutral):
    s = swarm(semantic_slash_lambda=0.25, evidence_slash_lambda=0.3)
    s.direction(required_acceptance_count=2, required_evidence_count=2)
    replicated(s)
    for actor, (scope, indices) in zip(("first", "third"), (a, b), strict=True):
        kwargs = {} if indices is None else {"fault_attestation_indices": indices}
        result = s.vote(actor, "FAIL", rejection_scope=scope, **kwargs)
        if actor == "first":
            assert s.rep("auditor") == s.rep("runner") == s.rep("replica") == 40
            if split:
                assert s.vote("second")["gate_outcome"] == "PENDING"
    assert result["effective_stage"] == "REJECTED"
    s.flush(10)
    for who in ("runner", "replica", "auditor"):
        if who in liable:
            loss = 10 if who == "auditor" else 12
            assert s.rep(who) == 40 - loss
        elif who in neutral:
            assert s.rep(who) == 40
        else:
            assert s.rep(who) == 40 + s.cfg.base_rep_gain


def test_clawback_precedes_slash_and_overturned_cause_restores_both(swarm):
    s = swarm(semantic_slash_lambda=0.25)
    s.direction(
        required_acceptance_count=2, credit_settlement_mode="TIMER_WITH_CLAWBACK"
    )
    nid = s.evidenced()
    s.flush(10)
    assert s.rep("auditor") == 42
    for actor in ("first", "second"):
        s.vote(actor, "FAIL", rejection_scope=HYP)
    assert s.rep("auditor") == 30
    s.overturn(nid)
    assert s.rep("auditor") == 42
    assert s.rep("runner") == 42
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    s.flush(10)
    assert s.rep("auditor") == 42
