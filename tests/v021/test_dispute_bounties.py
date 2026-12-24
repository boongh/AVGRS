"""Bounties follow one successful void, even when targets recur."""

import pytest

from ._swarm import KILL, ROLLBACK


@pytest.mark.parametrize("verdict", [ROLLBACK, KILL])
def test_bounty_only_shares_actual_slash_after_clawback(swarm, verdict):
    s = swarm(bounty_fraction=0.5, acceptance_slash_lambda=0.25)
    s.direction()
    nid = s.accepted()
    s.flush(10)
    assert s.rep("first") == 42
    s.overturn(nid, verdict=verdict)
    assert s.rep("first") == 30
    assert s.rep("challenger") == 40
    (pending,) = s.ledger("BOUNTY_PENDING", "challenger", nid)
    assert pending["delta"] == 5
    s.flush(9)
    assert s.rep("challenger") == 40
    s.flush(1)
    s.flush(100)
    assert s.rep("challenger") == 45
    assert len(s.ledger("BOUNTY_SETTLED", "challenger")) == 1


def test_contested_void_holds_then_forward_seal_keeps_bounty(swarm):
    s = swarm(bounty_fraction=0.5, acceptance_slash_lambda=0.35)
    s.direction()
    nid = s.accepted()
    void = s.overturn(nid)
    s.dispute(nid, "other", void)
    s.flush(10)
    assert s.rep("challenger") == 40
    s.decide("DISMISS", "appeal", dismissal_kind="GOOD_FAITH")
    s.vote("second")
    s.vote("third")
    assert not s.node(nid)["redo_stack"]["last_void_tx_id"]
    s.flush()
    assert s.rep("challenger") == 47


@pytest.mark.parametrize(
    "paid,terminal", [(False, "BOUNTY_VOIDED"), (True, "BOUNTY_CLAWBACK")]
)
def test_redo_terminates_only_original_bounty_forever(swarm, paid, terminal):
    s = swarm(bounty_fraction=0.5, acceptance_slash_lambda=0.35)
    s.direction()
    nid = s.accepted()
    tx = s.node(nid)["head_tx_id"]
    undo = s.overturn(nid, tx)
    if paid:
        s.flush(10)
        assert s.rep("challenger") == 47
    s.overturn(nid, undo, actor="other", judge="appeal")
    assert s.node(nid)["head_tx_id"] == tx
    assert s.rep("challenger") == 40
    assert len(s.ledger(terminal, "challenger")) == 1
    s.overturn(nid, tx, actor="fresh", judge="third")
    s.flush(10)
    s.flush(100)
    assert s.rep("challenger") == 40
    assert len(s.ledger("BOUNTY_SETTLED", "challenger")) == int(paid)
    assert len(s.ledger(terminal, "challenger")) == 1
    assert len(s.ledger("BOUNTY_SETTLED", "fresh")) == 1
    assert s.rep("fresh") > 40


def test_bounty_respects_epoch_cap(swarm):
    s = swarm(bounty_fraction=0.5, epoch_gain_cap=3)
    s.direction()
    s.overturn(s.accepted())
    s.flush(10)
    assert s.rep("challenger") == 43


def test_forward_seal_before_maturity_preserves_earned_bounty(swarm):
    s = swarm(bounty_fraction=0.5, acceptance_slash_lambda=0.25)
    s.direction()
    nid = s.accepted()
    s.overturn(nid)
    s.vote("second")
    s.vote("third")
    assert s.node(nid)["effective_stage"] == "ACCEPTED"
    assert not s.node(nid)["redo_stack"]["last_void_tx_id"]
    assert s.rep("challenger") == 40
    s.flush(10)
    assert s.rep("challenger") == 45
