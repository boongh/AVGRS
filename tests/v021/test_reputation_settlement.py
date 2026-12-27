"""Work epochs, partial evidence, settlement holds and expiry."""

import pytest

from avgrs.core import GateType

from ._swarm import AUDIT, KILL, ROLLBACK


def _balance(s, name):
    data = s.store.list_admin_reputation(now=s.clock.now())
    row = next(r for r in data["sponsors"] if r["sponsor_actor_id"] == name)
    return row["rep"], row["pending_rep"], row["next_settlement_at"]


def test_admin_pending_follows_terminal_time_and_pair_decay(swarm):
    s = swarm()
    s.direction()
    s.evidenced()
    s.clock.advance(20)
    assert _balance(s, "auditor") == (40, 2, None)
    assert _balance(s, "runner") == (40, 2, None)
    assert _balance(s, "author") == (40, 0, None)
    s.vote()
    first_due = s.clock.now() + 10
    s.clock.advance(4)
    s.accepted()
    for name in ("auditor", "runner", "first"):
        assert _balance(s, name) == (40, 3, first_due)
    s.clock.advance(6)
    assert _balance(s, "runner") == (42, 1, first_due + 4)
    s.clock.advance(4)
    assert _balance(s, "runner") == (43, 0, None)


def test_admin_pending_excludes_expiry_and_neutral_credit(swarm):
    s = swarm()
    s.direction()
    s.evidenced()
    s.vote(verdict="FAIL", rejection_scope="HYPOTHESIS_INVALID")
    assert _balance(s, "auditor") == (40, 0, None)
    s.evidenced(actor="other")
    s.clock.advance(600)
    assert _balance(s, "auditor") == (40, 0, None)


def test_admin_pending_dispute_hold_and_overturn(swarm):
    s = swarm()
    s.direction()
    nid = s.accepted()
    s.dispute(nid)
    s.clock.advance(10)
    assert _balance(s, "first") == (40, 2, None)
    s.decide()
    assert _balance(s, "first")[1:] == (0, None)
    bounty = _balance(s, "challenger")
    assert bounty[1] > 0 and bounty[2] == s.clock.now() + 10
    s.clock.advance(10)
    assert _balance(s, "challenger") == (40 + bounty[1], 0, None)


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_terminal_clock_starts_at_decision(swarm, verdict):
    s = swarm()
    s.direction()
    s.evidenced()
    s.flush(20)
    assert s.rep("auditor") == s.rep("runner") == 40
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
    assert s.rep("auditor") == 40 and s.rep("runner") == 40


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
    assert not s.ledger("TX_ACTIVE", "runner", nid)
    s.clock.advance(1)
    last = s.evidence("replica")
    for actor, receipt in (("runner", first), ("replica", last)):
        (row,) = s.ledger("TX_ACTIVE", actor, nid)
        assert row["created_at"] == s.clock.now()
        assert row["tx_id"] == last["tx_ids"][0]
        assert row["attestation_id"] == receipt["attestation_id"]
        assert row["credit_delta"] == 6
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
    assert all(r["credit_delta"] == 0.0 for r in s.ledger("TX_ACTIVE", "author", nid))
    assert [r["credit_delta"] for r in s.ledger("TX_ACTIVE", "runner")] == [2, 1]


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


def test_void_preserves_capacity_within_earn_epoch(swarm):
    s = swarm(epoch_gain_cap=2)
    s.direction()
    s.evidenced()
    s.vote("first", "FAIL", rejection_scope="HYPOTHESIS_INVALID")
    s.accepted(actor="other")
    s.flush(10)
    # §13.3: Epoch capacity consumed at commit is never refunded on Neutral.
    assert s.rep("auditor") == 40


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
    assert row["credit_delta"] == pytest.approx(-10.5)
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


def test_per_direction_timers_and_terminal_hold_are_independent(swarm):
    s = swarm()
    s.direction(credit_settlement_mode="ON_TERMINAL")
    s.evidenced()
    s.direction("timer", credit_settlement_mode="TIMER_WITH_CLAWBACK")
    s.propose(actor="other", direction="timer")
    s.submit(
        "auditor",
        s.claim("auditor", AUDIT, direction="timer"),
        verdict="PASS",
        rubric_receipt={},
    )
    s.flush(9)
    assert s.rep("auditor") == 40
    s.flush(1)
    assert s.rep("auditor") == 42
    assert s.rep("runner") == 40


def test_terminal_rollback_restarts_upstream_settlement_window(swarm):
    s = swarm()
    s.direction(credit_settlement_mode="ON_TERMINAL")
    nid = s.accepted()
    s.clock.advance(9)
    s.overturn(nid)
    s.flush(5)
    assert s.node(nid)["effective_stage"] == "EVIDENCED"
    assert s.rep("auditor") == s.rep("runner") == 40
    s.vote("second")
    assert s.vote("third")["effective_stage"] == "ACCEPTED"
    s.flush(9)
    assert s.rep("auditor") == s.rep("runner") == 40
    s.flush(1)
    assert s.rep("auditor") == s.rep("runner") == 42
