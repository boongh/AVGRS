"""§13.3 derived reputation event log (`rep_events`) & §13.6 regression scenarios."""

from __future__ import annotations

import hashlib
import sqlite3

import pytest

from avgrs.core import GateType
from avgrs.service import SqliteStateStore

from ._swarm import EMPIRICAL, HYP, KILL


def test_rep_events_uses_three_validity_rules_and_freezes_settled_slash(swarm):
    """§13.3: `rep_events` stores only UNCONDITIONAL / TX_ACTIVE / TX_VOIDED with frozen
    liabilities."""
    s = swarm(
        semantic_slash_lambda=0.25,
        evidence_slash_lambda=0.2,
        acceptance_slash_lambda=0.35,
        dispute_slash_lambda=0.0,
        dispute_min_slash=0.0,
    )
    s.direction(credit_settlement_mode="ON_TERMINAL")
    nid = s.accepted()

    rows = s.rep_events()
    assert rows
    assert {r["rule"] for r in rows} <= {"UNCONDITIONAL", "TX_ACTIVE", "TX_VOIDED"}
    # Commit seq is strictly monotonic.
    seqs = [r["commit_seq"] for r in rows]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    # Auditor committed at settled rep 40 -> frozen slash = 0.25 * 40 = 10, credit = 2.
    (aud_ev,) = s.rep_events(rule="TX_ACTIVE", actor="auditor", node=nid)
    assert aud_ev["credit_delta"] == pytest.approx(2.0)
    assert aud_ev["slash_amount"] == pytest.approx(10.0)

    # Settled-only check: before settlement, a second audit by auditor still freezes
    # slash at 40 (not 42).
    nid2 = s.propose(actor="other")
    s.audit("auditor")
    (aud_ev2,) = s.rep_events(rule="TX_ACTIVE", actor="auditor", node=nid2)
    assert aud_ev2["slash_amount"] == pytest.approx(10.0)

    # Per-gate zero-slash dispute rulings: judge has slash_amount == 0 when configured.
    void_tx = s.overturn(nid, verdict=KILL)
    assert void_tx
    # Overturn the judge's kill ruling: judge loses credit (if any) with ZERO slash!
    s.overturn(nid, actor="other", judge="appeal")
    assert s.rep("judge") == pytest.approx(40.0)


def test_target_only_slashing_on_dispute_overturn_spares_causal_suffix(swarm):
    """§13.3: Voiding SEMANTIC slashes only SEMANTIC; popped EVIDENCE loses credit with
    zero slash."""
    s = swarm(
        semantic_slash_lambda=0.25,
        evidence_slash_lambda=0.3,
        bounty_fraction=0.5,
    )
    s.direction(credit_settlement_mode="TIMER_WITH_CLAWBACK")
    nid = s.evidenced()
    sem_tx = s.node(nid)["active_chain"][1]["tx_id"]

    # Let both SEMANTIC (+2) and EVIDENCE (+2) settle.
    s.flush(10)
    assert s.rep("auditor") == pytest.approx(42.0)
    assert s.rep("runner") == pytest.approx(42.0)

    # Overturn SEMANTIC -> EVIDENCE is popped as causal suffix.
    s.overturn(nid, target=sem_tx)
    # Auditor slashed 10 (from 40 -> 30, +2 credit gone).
    assert s.rep("auditor") == pytest.approx(30.0)
    # Runner loses the +2 credit (42 -> 40) with ZERO slash!
    assert s.rep("runner") == pytest.approx(40.0)
    # Bounty is 0.5 * 10 = 5 (does NOT include runner's removed +2 or any suffix slash).
    s.flush(10)
    assert s.rep("challenger") == pytest.approx(45.0)


def test_equal_timestamps_commit_order_determines_fold_result(swarm):
    """§13.6: Equal timestamps, balance 5 before a frozen -10 slash followed by +5
    yields 5; reversed yields 0."""
    # Fixture A: INIT(+5), TX_ACTIVE(faulted, slash=10), UNCONDITIONAL(+5) at identical
    # timestamp T.
    s1 = swarm(semantic_slash_lambda=1.0, min_slash=10.0)
    s1.direction()
    t = s1.clock.now()
    s1.seed("fresh", 5.0)
    # Record a tx committed at T with frozen slash_amount=10.0, then a +5 UNCONDITIONAL
    # at T.
    nid1 = s1.propose(actor="author")
    s1.audit("fresh")
    sem_tx1 = s1.node(nid1)["active_chain"][1]["tx_id"]
    # Override frozen slash_amount to 10.0 at the exact same timestamp T to mirror the
    # §13.6 fixture.
    s1.db.execute(
        "UPDATE rep_events SET slash_amount=10.0, created_at=? "
        "WHERE tx_id=? AND sponsor_actor_id='fresh'",
        (t, sem_tx1),
    )
    s1.db.execute(
        "INSERT INTO rep_events(sponsor_actor_id,rule,reason,node_id,tx_id,"
        "target_tx_id,"
        "gate,attestation_id,credit_delta,slash_amount,settle_at,created_at) "
        "VALUES('fresh','UNCONDITIONAL','CANARY_CREDIT',NULL,NULL,NULL,NULL,NULL,5.0,0.0,?,?)",
        (t, t),
    )
    s1.db.commit()
    s1.overturn(nid1, target=sem_tx1)
    assert s1.rep("fresh") == pytest.approx(5.0)

    # Fixture B: Reversed commit order at identical timestamp T: INIT(+5),
    # UNCONDITIONAL(+5), TX_ACTIVE(faulted, slash=10).
    s2 = swarm(semantic_slash_lambda=1.0, min_slash=10.0)
    s2.direction()
    t2 = s2.clock.now()
    s2.seed("fresh", 5.0)
    s2.db.execute(
        "INSERT INTO rep_events(sponsor_actor_id,rule,reason,node_id,tx_id,"
        "target_tx_id,"
        "gate,attestation_id,credit_delta,slash_amount,settle_at,created_at) "
        "VALUES('fresh','UNCONDITIONAL','CANARY_CREDIT',NULL,NULL,NULL,NULL,NULL,5.0,0.0,?,?)",
        (t2, t2),
    )
    s2.db.commit()
    nid2 = s2.propose(actor="author")
    s2.audit("fresh")
    sem_tx2 = s2.node(nid2)["active_chain"][1]["tx_id"]
    s2.db.execute(
        "UPDATE rep_events SET slash_amount=10.0, created_at=? "
        "WHERE tx_id=? AND sponsor_actor_id='fresh'",
        (t2, sem_tx2),
    )
    s2.db.commit()
    s2.overturn(nid2, target=sem_tx2)
    assert s2.rep("fresh") == pytest.approx(0.0)


def test_bounty_funded_only_from_actual_deduction_excluding_removed_credit(swarm):
    """§13.6: Frozen slash 10, balance 4 at slash step, bounty_fraction 0.5 -> deduct 4,
    bounty 2."""
    s = swarm(
        acceptance_slash_lambda=0.25,
        min_slash=10.0,
        bounty_fraction=0.5,
        epoch_gain_cap=20.0,
        review_min_rep=0.0,
        audit_min_rep=0.0,
        rollback_slash_cooldown_sec=0.0,
    )
    s.direction(credit_settlement_mode="TIMER_WITH_CLAWBACK")

    # Set up `first` with balance 14:
    # Step 1 (node A): frozen slash=10 at rep 14.
    # Step 2 (node B): credit=+2 (settled!) and frozen slash=10 at rep 14.
    # Overturn node A first -> balance immediately before node B's step becomes 14 - 10
    # = 4!
    # Then overturn node B -> balance before step is 4, frozen slash is 10, +2 credit is
    # removed.
    # Expected: actual punitive deduction = min(4, 10) = 4, bounty = 0.5 * 4 = 2 (NOT
    # 3!).
    s.seed("first", 14.0)
    node_a = s.evidenced(actor="author")
    s.vote("first")
    node_b = s.evidenced(actor="other")
    s.vote("first")

    # Let node B's +2 credit settle (also node A's +2 settles, wait: cap or distinct
    # clock so
    # node B's balance before its step after A is overturned is strictly 4.0!).
    s.flush(10)
    # Overturn A (by `other` so `challenger` is fresh for B).
    s.overturn(node_a, actor="other", judge="judge")
    # Now `first` has: 14 - 10 (A slashed, A's +2 gone) + 2 (B settled) = 6.
    # Balance immediately BEFORE B's step in the fold is strictly 4.0!
    assert s.rep("first") == pytest.approx(6.0)

    # Now `challenger` overturns B.
    s.overturn(node_b, actor="challenger", judge="appeal")
    assert s.rep("first") == pytest.approx(0.0)
    s.flush(10)
    # Bounty must be exactly 0.5 * 4 = 2.0 (removing B's +2 credit does NOT increase
    # bounty).
    assert s.rep("challenger") == pytest.approx(42.0)

    # Verify zero deduction funds NO bounty.
    node_c = s.evidenced(actor="replica")
    s.vote("first")  # first has rep 0 -> frozen slash 0
    s.overturn(node_c, actor="fresh", judge="third")
    s.flush(10)
    assert s.rep("fresh") == pytest.approx(40.0)
    assert not s.rep_events(rule="TX_VOIDED", actor="fresh", node=node_c)


@pytest.mark.parametrize("settled_before_restore", [False, True])
def test_overturn_restore_reoverturn_permanently_retires_first_bounty(
    swarm, settled_before_restore
):
    """§13.6: Challenger A overturns X, X is restored, challenger B overturns X ->
    A gets 0, only B matures."""
    s = swarm(bounty_fraction=0.5, acceptance_slash_lambda=0.35)
    s.direction()
    nid = s.accepted()
    tx_x = s.node(nid)["head_tx_id"]

    # Challenger A overturns X.
    void_a = s.overturn(nid, tx_x, actor="challenger", judge="judge")
    if settled_before_restore:
        s.flush(10)
        assert s.rep("challenger") == pytest.approx(47.0)

    # Appeal restores X (undoing void_a).
    s.overturn(nid, void_a, actor="other", judge="appeal")
    assert s.node(nid)["head_tx_id"] == tx_x
    assert s.rep("challenger") == pytest.approx(40.0)

    # Challenger B (`fresh`) overturns X a second time.
    s.overturn(nid, tx_x, actor="fresh", judge="third")
    s.flush(10)
    s.flush(100)

    # Challenger A's bounty remains permanently ZERO even though X is inactive again!
    assert s.rep("challenger") == pytest.approx(40.0)
    # Only Challenger B's bounty matures on the second overturn.
    assert s.rep("fresh") == pytest.approx(47.0)
    assert len(s.rep_events(rule="TX_VOIDED", actor="challenger", node=nid)) == 1
    assert len(s.rep_events(rule="TX_VOIDED", actor="fresh", node=nid)) == 1


def test_historical_epoch_cap_and_pair_stats_not_refunded_on_reversal_or_neutral(swarm):
    """§13.3: Epoch capacity and actor-pair counts consumed at commit are never
    refunded."""
    s = swarm(epoch_gain_cap=2.0, base_rep_gain=2.0)
    s.direction()

    # Auditor consumes full epoch_gain_cap (2.0) on node 1.
    s.evidenced(actor="author")
    # Single k=1 HYPOTHESIS_INVALID vote makes auditor Neutral (0 credit, 0 slash).
    s.vote("first", "FAIL", rejection_scope=HYP)

    # Auditor's epoch capacity (2.0) must NOT be refunded; a second node in the same
    # epoch earns 0.
    s.accepted(actor="other")
    s.flush(10)
    assert s.rep("auditor") == pytest.approx(40.0)

    # Next epoch: verify pair decay count against `author` was also preserved (not
    # refunded).
    # In the same epoch with larger cap:
    s2 = swarm(epoch_gain_cap=20.0, base_rep_gain=2.0)
    s2.direction()
    s2.evidenced(actor="author")
    s2.vote("first", "FAIL", rejection_scope=HYP)
    # Second audit for the same author in the same epoch gets decayed gain (2 / 2 = 1.0,
    # not 2.0!).
    s2.evidenced(actor="author")
    s2.vote("second", "FAIL", rejection_scope=EMPIRICAL)
    s2.flush(10)
    assert s2.rep("auditor") == pytest.approx(41.0)


def test_new_campaign_initializes_separate_empty_db_leaving_legacy_untouched(tmp_path):
    """§13.6: New campaign alongside a legacy database initializes a separate empty DB
    untouched."""
    legacy_path = tmp_path / "legacy_v021.sqlite3"
    conn = sqlite3.connect(str(legacy_path))
    conn.executescript(
        """
        CREATE TABLE rep_ledger(
          id INTEGER PRIMARY KEY, sponsor_actor_id TEXT NOT NULL, kind TEXT NOT NULL,
          delta REAL NOT NULL, created_at REAL NOT NULL
        );
        INSERT INTO rep_ledger VALUES(1, 'alice', 'CREDIT_SETTLED', 2.0, 1000.0);
        """
    )
    conn.commit()
    conn.close()
    before_bytes = legacy_path.read_bytes()
    before_hash = hashlib.sha256(before_bytes).hexdigest()

    # Initialize a fresh campaign DB alongside the legacy DB.
    fresh_path = tmp_path / "v023_campaign.sqlite3"
    store = SqliteStateStore(str(fresh_path))
    try:
        tables = {
            row[0]
            for row in store._db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "rep_events" in tables
        assert store._db.execute("SELECT COUNT(*) FROM rep_events").fetchone()[0] == 0
    finally:
        store._db.close()

    # Legacy DB bytes and rows remain bit-for-bit untouched.
    assert hashlib.sha256(legacy_path.read_bytes()).hexdigest() == before_hash
    verify = sqlite3.connect(str(legacy_path))
    try:
        assert verify.execute("SELECT * FROM rep_ledger").fetchall() == [
            (1, "alice", "CREDIT_SETTLED", 2.0, 1000.0)
        ]
    finally:
        verify.close()


def test_canary_verdicts_append_unconditional_rep_events(swarm):
    """§13.3: CANARY_CREDIT and CANARY_SLASH are UNCONDITIONAL events in rep_events."""
    s = swarm(semantic_slash_lambda=0.25)
    s.direction()
    s.accepted()
    s.clock.advance(10)

    # Same-call maturity: auditor has 42 at now=10010, so 0.25 * 42 = 10.5 slash ->
    # 31.5.
    s.store.record_canary_verdict(
        sponsor_actor_id="auditor",
        passed_canary=False,
        gate=GateType.SEMANTIC,
        now=s.clock.now(),
    )
    (slash_ev,) = s.rep_events(
        rule="UNCONDITIONAL", reason="CANARY_SLASH", actor="auditor"
    )
    assert slash_ev["credit_delta"] == pytest.approx(-10.5)
    assert slash_ev["slash_amount"] == pytest.approx(0.0)
    assert s.rep("auditor") == pytest.approx(31.5)
