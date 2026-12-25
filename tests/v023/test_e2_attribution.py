"""§13.4 E2 audit credit after rejection, post-verdict attribution & §13.6 scenarios."""

from __future__ import annotations

import pytest

from ._swarm import (
    ATTRIBUTION,
    BOTH,
    EMPIRICAL,
    EV,
    HYP,
    UNDETERMINED,
    VOTE,
)


def _replicated(s, *, count: int = 2):
    nid = s.propose()
    s.audit()
    ev_actors = ("runner", "replica", "replica2")[:count]
    for actor in ev_actors:
        s.evidence(actor)
    return nid


def test_mandatory_explicit_rejection_scope_on_fail_and_forbid_on_pass(swarm):
    """§13.4(2): Require explicit rejection_scope on FAIL; forbid fault fields on PASS;
    support UNDETERMINED."""
    s = swarm()
    s.direction()
    nid = s.evidenced()
    lease = s.claim("first", VOTE)

    # Omitting rejection_scope on FAIL -> 400 without consuming lease.
    err_missing = s.submit(
        "first",
        lease,
        verdict="FAIL",
        review_receipt={},
        reason_code="CLAIM_OUTPUT_MISMATCH",
        status=400,
    )
    assert err_missing["error"]["code"] == "SCHEMA_VALIDATION_FAILED"
    assert s.node(nid)["effective_stage"] == "EVIDENCED"

    # Fault fields forbidden on PASS -> 400 without consuming lease.
    err_pass = s.submit(
        "first",
        lease,
        verdict="PASS",
        rejection_scope=EMPIRICAL,
        review_receipt={},
        reason_code="OK",
        status=400,
    )
    assert err_pass["error"]["code"] == "SCHEMA_VALIDATION_FAILED"

    # UNDETERMINED is accepted on FAIL (on the same unconsumed lease!).
    ok = s.submit(
        "first",
        lease,
        verdict="FAIL",
        rejection_scope=UNDETERMINED,
        review_receipt={},
        reason_code="UNCLEAR",
    )
    assert ok["effective_stage"] == "REJECTED"


@pytest.mark.parametrize(
    "vote_a,vote_b,aud_state,ev_state,opens_tiebreaker",
    [
        (EMPIRICAL, EMPIRICAL, "credit", "credit", False),
        (HYP, HYP, "fault", "credit", False),
        (EV, EV, "credit", "fault", False),
        (BOTH, BOTH, "fault", "fault", False),
        (HYP, EMPIRICAL, "pending", "credit", True),
        (EV, EMPIRICAL, "credit", "pending", True),
        (HYP, EV, "pending", "pending", True),
        (BOTH, EV, "pending", "fault", True),
        (HYP, UNDETERMINED, "pending", "pending", True),
        (UNDETERMINED, UNDETERMINED, "neutral", "neutral", False),
    ],
)
def test_e2_two_fail_votes_full_outcome_table_and_neutral_fallback(
    swarm, vote_a, vote_b, aud_state, ev_state, opens_tiebreaker
):
    """§13.4 table: Verdict commits immediately on 2 FAILs; unresolved roles hold then
    fallback to Neutral."""
    s = swarm(semantic_slash_lambda=0.25, evidence_slash_lambda=0.3)
    s.direction(required_acceptance_count=2)
    nid = s.evidenced()

    r1 = s.vote("first", "FAIL", rejection_scope=vote_a)
    assert r1["gate_outcome"] == "PENDING"
    r2 = s.vote("second", "FAIL", rejection_scope=vote_b)
    # Verdict finality: two FAIL votes commit REJECTED immediately regardless of scope
    # split.
    assert r2["gate_outcome"] == "COMMIT"
    assert r2["effective_stage"] == "REJECTED"

    # Core replay snapshot right after verdict commit.
    events_before, proj_before = s.project_core(nid)
    t_snap = s.clock.now()

    # Ordinary ACCEPTANCE_REVIEW must never reopen.
    s.claim("third", VOTE, status=204)

    # Check settlement after settle_window (10s) while attribution is still open
    # (deadline > 10s).
    s.flush(10)
    expected_mid = {"credit": 42.0, "fault": 30.0, "pending": 40.0, "neutral": 40.0}
    expected_ev_mid = {"credit": 42.0, "fault": 28.0, "pending": 40.0, "neutral": 40.0}
    assert s.rep("auditor") == pytest.approx(expected_mid[aud_state])
    assert s.rep("runner") == pytest.approx(expected_ev_mid[ev_state])

    if not opens_tiebreaker:
        s.claim("third", ATTRIBUTION, status=204)
    else:
        # Verdict signers cannot claim the 3rd attribution review.
        s.claim("first-pat", ATTRIBUTION, status=204)
        s.claim("second-pat", ATTRIBUTION, status=204)

        # Inconclusive 3rd vote (UNDETERMINED) resolves all pending contributions to
        # Neutral.
        res = s.attribute("third", UNDETERMINED)
        assert res["gate_outcome"] == "COMMIT"
        assert res["tx_ids"] == []
        assert res["effective_stage"] == "REJECTED"

        # Core projection & event log are strictly untouched by attribution!
        events_after, proj_after = s.project_core(nid, now=t_snap)
        assert events_after == events_before
        assert proj_after == proj_before

        # No 4th vote possible.
        s.claim("fresh", ATTRIBUTION, status=204)
        s.flush(10)
        assert s.rep("auditor") == pytest.approx(expected_mid[aud_state])
        assert s.rep("runner") == pytest.approx(expected_ev_mid[ev_state])


def test_scenario_pass_hypothesis_empirical_rejects_on_vote_three_no_fourth_vote(swarm):
    """§13.6: PASS, Hypothesis, Empirical -> reject on vote 3, auditor Neutral,
    evidencer credited, no 4th vote."""
    s = swarm(semantic_slash_lambda=0.25, evidence_slash_lambda=0.3)
    s.direction(required_acceptance_count=2)
    s.evidenced()

    assert s.vote("first", "PASS")["gate_outcome"] == "PENDING"
    assert s.vote("second", "FAIL", rejection_scope=HYP)["gate_outcome"] == "PENDING"
    r3 = s.vote("third", "FAIL", rejection_scope=EMPIRICAL)
    assert r3["gate_outcome"] == "COMMIT"
    assert r3["effective_stage"] == "REJECTED"

    # Cap at 3 votes total: NO 4th attribution review opened!
    s.claim("fresh", ATTRIBUTION, status=204)
    s.claim("fresh", VOTE, status=204)

    s.flush(10)
    # Auditor Neutral (0 credit, 0 slash); evidencer credited (+2).
    assert s.rep("auditor") == pytest.approx(40.0)
    assert s.rep("runner") == pytest.approx(42.0)


def test_scenario_hypothesis_empirical_structural_exhaustion_and_temp_unavailability(
    swarm,
):
    """§13.6: Structural exhaustion resolves Neutral immediately; temporary
    unavailability waits for deadline."""
    # Case A: No 3rd structurally eligible sponsor under STRICT_NODE (only 5 sponsors
    # total).
    s_ex = swarm(
        workers=("author", "auditor", "runner", "first", "second"),
        semantic_slash_lambda=0.25,
    )
    s_ex.direction(required_acceptance_count=2, role_separation_mode="STRICT_NODE")
    nid = s_ex.evidenced()
    s_ex.vote("first", "FAIL", rejection_scope=HYP)
    r2 = s_ex.vote("second", "FAIL", rejection_scope=EMPIRICAL)
    assert r2["effective_stage"] == "REJECTED"

    # Structural exhaustion reported and immediately resolved to Neutral (no open
    # attribution review).
    snap = s_ex.scheduler_snapshot()
    assert not s_ex.work_progress(item_id=nid, work_kind=ATTRIBUTION)
    assert any(
        a["node_id"] == nid and a["status"] == "EXHAUSTED"
        for a in snap.get("attribution_reviews", [])
    )
    s_ex.flush(10)
    assert s_ex.rep("auditor") == pytest.approx(40.0)
    assert s_ex.rep("runner") == pytest.approx(42.0)

    # Case B: A 3rd qualified sponsor exists but is temporarily on cooldown -> WAITING
    # until deadline;
    # at deadline finalizes Neutral and rejects late submission!
    s_wait = swarm(
        workers=("author", "auditor", "runner", "first", "second", "third"),
        semantic_slash_lambda=0.25,
    )
    s_wait.direction(
        required_acceptance_count=2,
        role_separation_mode="STRICT_NODE",
        stage_ttls={"proposal_sec": 600, "verified_sec": 600, "evidenced_sec": 30},
    )
    nid2 = s_wait.evidenced()
    s_wait.db.execute(
        "UPDATE actor_reputation SET cooldown_until=? WHERE sponsor_actor_id='third'",
        (s_wait.clock.now() + 20.0,),
    )
    s_wait.db.commit()

    s_wait.vote("first", "FAIL", rejection_scope=HYP)
    s_wait.vote("second", "FAIL", rejection_scope=EMPIRICAL)

    # Attribution review is open and WAITING while third is on cooldown.
    prog = s_wait.work_progress(work_kind=ATTRIBUTION)
    assert len(prog) == 1
    assert prog[0]["node_id"] == nid2
    assert prog[0]["progress_state"] == "WAITING"

    # Third comes off cooldown at +20s, claims lease, then misses deadline at +30s.
    s_wait.clock.advance(20.0)
    (prog_ready,) = s_wait.work_progress(work_kind=ATTRIBUTION)
    assert prog_ready["progress_state"] == "READY"
    late_lease = s_wait.claim("third", ATTRIBUTION)

    # Advance past attribution deadline (+15s -> total +35s > 30s deadline).
    s_wait.clock.advance(15.0)
    late_err = s_wait.attribute("third", HYP, lease=late_lease, status=409)
    assert late_err["error"]["code"] == "STAGE_INVALIDATED"

    # Auditor finalized as Neutral (40), evidencer credited (42).
    s_wait.flush(10)
    assert s_wait.rep("auditor") == pytest.approx(40.0)
    assert s_wait.rep("runner") == pytest.approx(42.0)


def test_scenario_both_hypothesis_evidence_confirms_both_across_three_distinct_scopes(
    swarm,
):
    """§13.6: Both, Hypothesis, Evidence -> auditor fault on vote 2, evidence fault
    on vote 3."""
    s = swarm(semantic_slash_lambda=0.25, evidence_slash_lambda=0.3)
    s.direction(required_acceptance_count=2)
    nid = s.evidenced()

    s.vote("first", "FAIL", rejection_scope=BOTH)
    r2 = s.vote("second", "FAIL", rejection_scope=HYP)
    assert r2["effective_stage"] == "REJECTED"

    # Auditor confirmed fault IMMEDIATELY on vote 2 (40 -> 30); evidencer held at 40.
    events_before, proj_before = s.project_core(nid)
    t_snap = s.clock.now()
    assert s.rep("auditor") == pytest.approx(30.0)
    assert s.rep("runner") == pytest.approx(40.0)

    # Vote 3 (`EVIDENCE_INVALID`) confirms evidence fault despite three distinct scope
    # labels!
    res = s.attribute("third", EV)
    assert res["gate_outcome"] == "COMMIT"
    assert res["tx_ids"] == []
    assert s.rep("auditor") == pytest.approx(30.0)
    assert s.rep("runner") == pytest.approx(28.0)

    # Core projection identical at the same clock time.
    events_after, proj_after = s.project_core(nid, now=t_snap)
    assert events_after == events_before
    assert proj_after == proj_before


def test_scenario_evidence_indices_partial_confirmation_across_votes(swarm):
    """§13.6: Evidence indices [0, 1], [1], then [0] -> index 1 on vote 2, index 0
    on vote 3, index 2 keeps credit."""
    s = swarm(semantic_slash_lambda=0.25, evidence_slash_lambda=0.3)
    s.direction(required_acceptance_count=2, required_evidence_count=3)
    nid = _replicated(s, count=3)  # index 0=runner, 1=replica, 2=replica2

    s.vote("first", "FAIL", rejection_scope=EV, fault_attestation_indices=[0, 1])
    r2 = s.vote("second", "FAIL", rejection_scope=EV, fault_attestation_indices=[1])
    assert r2["effective_stage"] == "REJECTED"

    # Vote 2 confirms fault on index 1 (`replica`) immediately; auditor & index 2
    # (`replica2`) cleared.
    assert s.rep("replica") == pytest.approx(28.0)
    assert s.rep("runner") == pytest.approx(40.0)

    s.flush(10)
    # Auditor and untouched evidence index 2 (`replica2`) earn their credit even before
    # vote 3!
    assert s.rep("auditor") == pytest.approx(42.0)
    assert s.rep("replica2") == pytest.approx(42.0)
    # Index 0 (`runner`) is still held at 40 pending vote 3.
    assert s.rep("runner") == pytest.approx(40.0)

    # Vote 3 faults index 0 (`runner`) -> confirmed fault on vote 3!
    events_before, proj_before = s.project_core(nid)
    t_snap = s.clock.now()
    s.attribute("third", EV, indices=[0])

    assert s.rep("runner") == pytest.approx(28.0)
    assert s.rep("replica") == pytest.approx(28.0)
    assert s.rep("replica2") == pytest.approx(42.0)
    assert s.rep("auditor") == pytest.approx(42.0)

    events_after, proj_after = s.project_core(nid, now=t_snap)
    assert events_after == events_before
    assert proj_after == proj_before


def test_scenario_overturn_during_attribution_cancels_review_and_rejects_stale_submit(
    swarm,
):
    """§13.6: Overturn during attribution cancels the review; stale submission cannot
    change balances or node."""
    s = swarm(semantic_slash_lambda=0.25)
    s.direction(required_acceptance_count=2)
    nid = s.evidenced()

    s.vote("first", "FAIL", rejection_scope=HYP)
    s.vote("second", "FAIL", rejection_scope=EMPIRICAL)
    assert s.node(nid)["effective_stage"] == "REJECTED"

    # 3rd reviewer claims the attribution review while it is open.
    attr_lease = s.claim("third", ATTRIBUTION)
    assert attr_lease["node_id"] == nid

    # Rejection is overturned by dispute while attribution is open.
    s.overturn(nid)
    assert s.node(nid)["effective_stage"] == "EVIDENCED"

    # Stale attribution submission is rejected and cannot alter balances or node state.
    events_before, proj_before = s.project_core(nid)
    t_snap = s.clock.now()
    aud_before = s.rep("auditor")
    err = s.attribute("third", HYP, lease=attr_lease, status=409)
    assert err["error"]["code"] == "STAGE_INVALIDATED"
    assert s.rep("auditor") == pytest.approx(aud_before)
    events_after, proj_after = s.project_core(nid, now=t_snap)
    assert events_after == events_before
    assert proj_after == proj_before

    # Attribution review is cancelled and cannot be claimed again.
    s.claim("fresh", ATTRIBUTION, status=204)


@pytest.mark.parametrize("settlement_mode", ["ON_TERMINAL", "TIMER_WITH_CLAWBACK"])
def test_scenario_single_hypothesis_vote_at_k1_neutralizes_pending_or_settled_credit(
    swarm, settlement_mode
):
    """§13.6: Single Hypothesis vote at k=1 with auditor +2 -> contributes 0 (even
    settled), no slash, preserves evidencer & cap/pair usage."""
    s = swarm(
        semantic_slash_lambda=0.25,
        epoch_gain_cap=2.0,
        base_rep_gain=2.0,
    )
    s.direction(required_acceptance_count=1, credit_settlement_mode=settlement_mode)
    s.evidenced(actor="author")

    if settlement_mode == "TIMER_WITH_CLAWBACK":
        s.flush(10)
        assert s.rep("auditor") == pytest.approx(42.0)
        assert s.rep("runner") == pytest.approx(42.0)

    # Single FAIL with HYPOTHESIS_INVALID at k=1 -> immediate Neutral for auditor, Clear
    # for runner.
    res = s.vote("first", "FAIL", rejection_scope=HYP)
    assert res["effective_stage"] == "REJECTED"
    s.claim("second", ATTRIBUTION, status=204)

    s.flush(10)
    # Auditor's +2 contributes 0 (even when previously settled!), with ZERO slash.
    assert s.rep("auditor") == pytest.approx(40.0)
    # Evidencer keeps +2 credit.
    assert s.rep("runner") == pytest.approx(42.0)

    # Prior epoch_gain_cap (2.0) usage is preserved (not refunded) -> another node in
    # same epoch earns 0 for auditor.
    s.accepted(actor="other")
    s.flush(10)
    assert s.rep("auditor") == pytest.approx(40.0)


def test_legacy_stored_fail_vote_without_rejection_scope_replays_as_empirical(swarm):
    """§13.4(2): Preserve the meaning of existing stored votes lacking
    rejection_scope on replay."""
    from dataclasses import replace

    from avgrs.service.adapters import _dump, _load

    s = swarm(semantic_slash_lambda=0.25)
    s.direction(required_acceptance_count=1)
    nid = s.evidenced()
    res = s.vote("first", "FAIL", rejection_scope=EMPIRICAL)
    att_id = res["attestation_id"]

    # Simulate a legacy stored attestation row whose payload omitted rejection_scope.
    (raw,) = s.db.execute(
        "SELECT data FROM stage_attestations WHERE id=?", (att_id,)
    ).fetchone()
    att = _load(raw)
    legacy_payload = {k: v for k, v in att.payload.items() if k != "rejection_scope"}
    s.db.execute(
        "UPDATE stage_attestations SET data=? WHERE id=?",
        (_dump(replace(att, payload=legacy_payload)), att_id),
    )
    s.db.commit()

    # Replaying / folding rep_events preserves EMPIRICAL_FAILURE meaning -> both auditor
    # and runner credited.
    assert s.rep_events(rule="TX_ACTIVE", actor="auditor", node=nid)
    s.flush(10)
    assert s.rep("auditor") == pytest.approx(42.0)
    assert s.rep("runner") == pytest.approx(42.0)
