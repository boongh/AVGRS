"""Reconcile the derived `rep_events` fold against the materialized cache."""

import pytest


def assert_replay(s):
    now = s.clock.now()
    cache = dict(s.db.execute("SELECT sponsor_actor_id,rep FROM actor_reputation"))
    derived = {actor: s.store._fold_actor(actor, now)[0] for actor in cache}
    assert derived == pytest.approx(cache)


@pytest.mark.parametrize("settled", [True, False])
def test_replay_and_append_only_history_across_appeal(swarm, settled):
    s = swarm(bounty_fraction=0.5)
    s.direction()
    nid = s.accepted()
    assert_replay(s)
    s.flush(10)
    original = s.ledger()
    undo = s.overturn(nid)
    assert s.ledger("TX_VOIDED", "challenger", nid)
    assert_replay(s)
    if settled:
        s.flush(10)
        assert_replay(s)
    s.overturn(nid, undo, actor="other", judge="appeal")
    assert s.rep("first") == 42
    assert_replay(s)
    s.flush(20)
    assert s.ledger()[: len(original)] == original
    assert len(s.ledger("TX_ACTIVE", "first", nid)) == 1
    assert_replay(s)


def test_voided_pending_credit_never_changes_replay(swarm):
    s = swarm()
    s.direction()
    s.evidenced()
    assert_replay(s)
    s.vote(verdict="FAIL", rejection_scope="EVIDENCE_INVALID")
    assert_replay(s)
    s.flush(10)
    assert s.rep("runner") == 40
    assert_replay(s)


def test_clawback_cannot_overdraw_or_restore_more_than_was_taken(swarm):
    s = swarm()
    s.direction()
    nid = s.accepted()
    s.flush(10)
    assert s.rep("first") == 42
    s.seed("first", 1)
    undo = s.overturn(nid)
    assert s.rep("first") == 0
    assert_replay(s)
    s.overturn(nid, undo, actor="other", judge="appeal")
    s.flush(10)
    assert s.rep("first") == 1
    assert_replay(s)
