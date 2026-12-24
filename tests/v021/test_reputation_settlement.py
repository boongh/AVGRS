"""Work epochs, partial evidence, settlement holds and expiry."""

import pytest

from avgrs.core import GateType

from ._swarm import AUDIT, KILL, ROLLBACK


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_terminal_clock_starts_at_decision(swarm, verdict):
    s = swarm()
    s.direction()
    s.evidenced()
    s.flush(20)
    assert not s.ledger("CREDIT_SETTLED")
    s.vote(verdict=verdict)
    s.flush(9)
    assert s.rep("auditor") == s.rep("runner") == 40
    s.flush(1)
    assert s.rep("auditor") == s.rep("runner") == 42


def test_expiry_voids_pending_once_without_punishment(swarm):
    s = swarm()
    s.direction()
    nid = s.evidenced()
    s.flush(600)
    s.flush(100)
    assert s.node(nid)["effective_stage"] == "EXPIRED"
    assert s.sponsors("CREDIT_VOIDED") == ["auditor", "runner"]
    assert not s.ledger("SLASH") and not s.ledger("CREDIT_SETTLED")


def test_all_evidencers_earn_at_commit_in_same_epoch(swarm):
    s = swarm(evidence_rep_gain=6, epoch_gain_cap=6)
    s.direction(required_evidence_count=2)
    # Exhaust the first worker's previous epoch with a different proposer.
    s.propose(actor="other")
    s.audit()
    s.evidence("runner")
    s.evidence("fresh")
    s.vote()
    s.flush(10)
    assert s.rep("runner") == 46
    nid = s.propose()
    s.audit()
    s.clock.advance(89)
    first = s.evidence()
    assert not s.ledger("CREDIT_PENDING", "runner", nid)
    s.clock.advance(1)
    last = s.evidence("replica")
    for actor, receipt in (("runner", first), ("replica", last)):
        (row,) = s.ledger("CREDIT_PENDING", actor, nid)
        assert row["created_at"] == s.clock.now()
        assert row["tx_id"] == last["tx_ids"][0]
        assert row["attestation_id"] == receipt["attestation_id"]
        assert row["delta"] == 6
    s.vote()
    s.flush(10)
    assert s.rep("runner") == 52
    assert s.rep("replica") == 46


def test_evidence_pair_decay_and_no_self_mint(swarm):
    s = swarm()
    s.direction()
    s.accepted()
    s.accepted()
    nid = s.propose()
    s.audit()
    s.evidence("author-pat")
    assert not s.ledger("CREDIT_PENDING", "author", nid)
    assert [r["delta"] for r in s.ledger("CREDIT_PENDING", "runner")] == [2, 1]


def test_reservations_are_per_work_epoch_not_terminal_burst(swarm):
    s = swarm(epoch_gain_cap=2)
    s.direction()
    for owner in ("author", "replica", "other"):
        if owner == "other":
            s.clock.advance(100)
        s.evidenced(actor=owner)
    assert s.rep("auditor") == 40
    for _ in range(3):
        s.vote()
    s.flush(10)
    assert s.rep("auditor") == s.rep("runner") == 44


def test_void_refunds_capacity_within_earn_epoch(swarm):
    s = swarm(epoch_gain_cap=2)
    s.direction()
    s.evidenced()
    s.vote("first", "FAIL", rejection_scope="HYPOTHESIS_INVALID")
    s.accepted(actor="other")
    s.flush(10)
    assert s.rep("auditor") == 42
    assert len(s.ledger("CREDIT_VOIDED", "auditor")) == 1


def test_stacked_disputes_never_extend_hold_past_settlement_cap(swarm):
    s = swarm(max_settlement_hold_sec=6)
    s.direction()
    nid = s.accepted()
    s.clock.advance(8)
    s.dispute(nid)
    s.flush(6)
    s.dispute(nid, "other")
    s.flush(1)
    assert s.rep("first") == 40
    s.flush(1)
    assert s.rep("first") == 42
    assert s.node(nid)["disputes"]["open_count"] == 2
    s.decide()
    assert len(s.ledger("CREDIT_CLAWBACK", "first")) == 1
    assert s.rep("first") == pytest.approx(40 * (1 - s.cfg.acceptance_slash_lambda))


def test_expired_dispute_releases_mature_credit(swarm):
    s = swarm()
    s.direction(dispute_ttl=12)
    nid = s.accepted()
    s.dispute(nid)
    s.flush(10)
    assert s.rep("first") == 40
    s.flush(2)
    assert s.rep("first") == 42


def test_canary_uses_balance_after_same_call_maturity(swarm):
    s = swarm(semantic_slash_lambda=0.25)
    s.direction()
    s.accepted()
    s.clock.advance(10)
    s.store.record_canary_verdict(
        sponsor_actor_id="auditor",
        passed_canary=False,
        gate=GateType.SEMANTIC,
        now=s.clock.now(),
    )
    (row,) = s.ledger("CANARY_SLASH", "auditor")
    assert row["actual_slashed"] == 10.5
    assert s.rep("auditor") == 31.5


@pytest.mark.parametrize("verdict", [ROLLBACK, KILL])
def test_evidenced_overturn_reaches_every_signer(swarm, verdict):
    s = swarm(evidence_slash_lambda=0.3)
    s.direction(required_evidence_count=2)
    nid = s.propose()
    s.audit()
    s.evidence()
    s.evidence("replica")
    s.overturn(nid, verdict=verdict)
    assert s.sponsors("SLASH") == ["replica", "runner"]
    assert s.rep("runner") == s.rep("replica") == 28


@pytest.mark.parametrize(
    "gate,signer",
    [("SEMANTIC", "auditor"), ("ACCEPTANCE", "first"), ("DISPUTE", "judge")],
)
def test_overturning_rejection_reaches_rejecter(swarm, gate, signer):
    s = swarm()
    s.direction()
    if gate == "SEMANTIC":
        nid = s.propose()
        s.audit(verdict="FAIL")
    elif gate == "ACCEPTANCE":
        nid = s.evidenced()
        s.vote(verdict="FAIL")
    else:
        nid = s.accepted()
        s.overturn(nid, verdict=KILL)
    assert s.node(nid)["effective_stage"] == "REJECTED"
    s.overturn(nid, actor="other", judge="appeal")
    assert s.rep(signer) < 40
    assert len(s.ledger("SLASH", signer)) == 1


def test_per_direction_timers_and_terminal_hold_are_independent(swarm):
    s = swarm()
    s.direction(credit_settlement_mode="ON_TERMINAL")
    slow = s.evidenced()
    s.direction("timer", credit_settlement_mode="TIMER_WITH_CLAWBACK")
    fast = s.propose(actor="other", direction="timer")
    s.submit(
        "auditor",
        s.claim("auditor", AUDIT, direction="timer"),
        verdict="PASS",
        rubric_receipt={},
    )
    s.flush(9)
    assert not s.ledger("CREDIT_SETTLED", "auditor")
    s.flush(1)
    assert len(s.ledger("CREDIT_SETTLED", "auditor", fast)) == 1
    assert not s.ledger("CREDIT_SETTLED", "auditor", slow)


def test_terminal_rollback_restarts_upstream_settlement_window(swarm):
    s = swarm()
    s.direction(credit_settlement_mode="ON_TERMINAL")
    nid = s.accepted()
    s.clock.advance(9)
    s.overturn(nid)
    s.flush(5)
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    assert not s.ledger("CREDIT_SETTLED")
    s.vote("second")
    assert s.vote("third")["effective_stage"] == "ACCEPTED"
    s.flush(9)
    assert s.rep("auditor") == s.rep("runner") == 40
    s.flush(1)
    assert s.rep("auditor") == s.rep("runner") == 42
    for who in ("auditor", "runner"):
        assert len(s.ledger("CREDIT_SETTLED", who, nid)) == 1
