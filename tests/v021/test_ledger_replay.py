"""Reconcile the materialized cache after each economic transition."""

from collections import defaultdict

import pytest


def assert_replay(s):
    balances = defaultdict(float)
    for row in s.ledger():
        actor = row["sponsor_actor_id"]
        if row["kind"] in {
            "CREDIT_PENDING",
            "CREDIT_VOIDED",
            "BOUNTY_PENDING",
            "BOUNTY_VOIDED",
        }:
            continue
        balances[actor] += row["delta"] - row["actual_slashed"]
        assert balances[actor] >= -1e-10
    cache = dict(s.db.execute("SELECT sponsor_actor_id,rep FROM actor_reputation"))
    assert balances == pytest.approx(cache)


@pytest.mark.parametrize("settled", [True, False])
def test_replay_and_append_only_history_across_appeal(swarm, settled):
    s = swarm(bounty_fraction=0.5)
    s.direction()
    nid = s.accepted()
    assert_replay(s)
    s.flush(10)
    original = s.ledger()
    undo = s.overturn(nid)
    assert s.ledger("CREDIT_CLAWBACK", "first")
    assert s.ledger("BOUNTY_PENDING", "challenger")
    assert_replay(s)
    if settled:
        s.flush(10)
        assert_replay(s)
    s.overturn(nid, undo, actor="other", judge="appeal")
    assert s.rep("first") == 42
    assert_replay(s)
    s.flush(20)
    assert s.ledger()[: len(original)] == original
    assert len(s.ledger("CREDIT_SETTLED", "first")) == 1
    assert_replay(s)


def test_voided_pending_credit_never_changes_replay(swarm):
    s = swarm()
    s.direction()
    s.evidenced()
    assert_replay(s)
    s.vote(verdict="FAIL", rejection_scope="EVIDENCE_INVALID")
    assert s.ledger("CREDIT_VOIDED", "runner")
    assert_replay(s)
    s.flush(10)
    assert_replay(s)


def test_clawback_cannot_overdraw_or_restore_more_than_was_taken(swarm):
    s = swarm()
    s.direction()
    nid = s.accepted()
    s.flush(10)
    assert s.rep("first") == 42
    s.seed("first", 1)
    undo = s.overturn(nid)
    rows = s.ledger("CREDIT_CLAWBACK", "first", nid)
    assert len(rows) == 1
    row = rows[0]
    assert row["actual_slashed"] - row["delta"] == 1
    assert all(r["actual_slashed"] == 0 for r in s.ledger("SLASH", "first", nid))
    assert s.rep("first") == 0
    assert_replay(s)
    s.overturn(nid, undo, actor="other", judge="appeal")
    s.flush(10)
    assert s.rep("first") == 1
    assert_replay(s)
