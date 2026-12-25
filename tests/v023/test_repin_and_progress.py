"""§13.1 N2 re-pin eligibility, blocked-state visibility, and E3 progress metrics."""

from __future__ import annotations

import pytest

from ._swarm import AUDIT, REPIN, RUN, VOTE

TRIAL_06B_SPONSORS = ("honest-1", "honest-2", "honest-3", "adv-1", "adv-2")


def _setup_trial_06b_repin(swarm, *, mode: str):
    """Recreate trial 06b with the exact five recorded sponsors on child `9f243ae4`.

    Parent `2122021c` is accepted, child is pinned to it with:
      - child creator: honest-1
      - child auditor: honest-2
      - child evidencer: honest-3
      - child acceptor: adv-2
      - repin requester: adv-1
    Parent acceptance is overturned and re-accepted by two fresh votes,
    then adv-1 opens the re-pin request.
    """
    s = swarm(
        workers=TRIAL_06B_SPONSORS,
        rollback_slash_cooldown_sec=2,
        repin_min_rep=15,
        dispute_min_rep=15,
    )
    s.direction(role_separation_mode=mode, appeal_cooldown_sec=2)

    # Parent accepted cleanly; keep honest-1/honest-2/honest-3/adv-2/adv-1 as the entire
    # 5-sponsor pool.
    parent = s.propose(actor="adv-1")
    s.audit("honest-1")
    s.evidence("honest-2")
    s.vote("honest-3")
    old_parent = s.node(parent)

    # Child built on parent with the five distinct roles from trial 06b.
    child = s.propose(actor="honest-1", parent=old_parent)
    s.audit("honest-2")
    s.evidence("honest-3")
    s.vote("adv-2")

    # Overturn parent acceptance (challenger=adv-1, arbiter=adv-2), then re-accept with
    # two fresh votes.
    s.overturn(parent, actor="adv-1", judge="adv-2")
    s.clock.advance(2)
    # Re-acceptance requires 2 fresh sponsors (honest-1 & adv-2 qualify under
    # DOER_CHECKER;
    # under STRICT_NODE we use a temporary helper or direct re-acceptance if needed).
    if mode == "DOER_CHECKER":
        s.vote("honest-1")
        s.vote("adv-2")
    else:
        # In STRICT_NODE, parent already used adv-1, honest-1, honest-2, honest-3,
        # adv-2;
        # seed parent re-acceptance via two non-child-overlapping helper sponsors or
        # test
        # exact 5-sponsor pool membership by only keeping the 5 recorded sponsors for
        # the repin check.
        # Add two parent-only sponsors temporarily just to re-accept parent, then
        # disable them
        # so the active Direction membership for REPIN_REVIEW is strictly the 5 recorded
        # sponsors.
        s.add_sponsor("temp-1", 40)
        s.add_sponsor("temp-2", 40)
        s.vote("temp-1")
        s.vote("temp-2")
        s.remove_sponsor("temp-1")
        s.remove_sponsor("temp-2")

    new_parent = s.node(parent)
    assert new_parent["effective_stage"] == "ACCEPTED"
    assert new_parent["head_tx_id"] != old_parent["head_tx_id"]

    repin = s.request(
        "POST",
        f"/nodes/{child}/repins",
        "adv-1",
        {
            "parent_node_id": parent,
            "old_parent_tx_id": old_parent["head_tx_id"],
            "new_parent_tx_id": new_parent["head_tx_id"],
            "rationale": "Trial 06b compatible re-pin",
        },
        status=201,
    )
    return s, parent, child, repin


def test_trial_06b_doer_checker_allows_prior_auditor_and_acceptor(swarm):
    """§13.1 & §13.6: Under DOER_CHECKER, prior auditor and acceptor qualify for
    REPIN_REVIEW."""
    s, _parent, child, repin = _setup_trial_06b_repin(swarm, mode="DOER_CHECKER")

    # Blocked roles: child creator (honest-1), evidence signer (honest-3), requester
    # (adv-1).
    for blocked in ("honest-1", "honest-3", "adv-1"):
        s.claim(blocked + "-pat", REPIN, status=204)

    # Progress reports READY with exactly the 2 qualified prior checkers (honest-2,
    # adv-2).
    (prog,) = s.work_progress(item_id=repin["repin_id"], work_kind=REPIN)
    assert prog["progress_state"] == "READY"
    assert prog["eligible_sponsor_count"] == 2
    assert prog["available_sponsor_count"] == 2

    # Prior auditor (honest-2) qualifies and can claim/release, and prior acceptor
    # (adv-2) qualifies too.
    lease_aud = s.claim("honest-2-pat", REPIN)
    assert lease_aud["node_id"] == child
    s.release("honest-2", lease_aud)

    lease_acc = s.claim("adv-2-pat", REPIN)
    assert lease_acc["node_id"] == child
    result = s.submit(
        "adv-2",
        lease_acc,
        verdict="PASS",
        reason_code="COMPATIBLE",
        diff_receipt={"compatible": True},
        target_parent_node_id=repin["parent_node_id"],
        old_parent_tx_id=repin["old_parent_tx_id"],
        new_parent_tx_id=repin["new_parent_tx_id"],
    )
    assert result["gate_outcome"] == "COMMIT"
    assert result["effective_stage"] == "ACCEPTED"


def test_trial_06b_strict_node_blocked_waiting_ready_transitions(swarm):
    """§13.1 & §13.6: Five excluded sponsors report BLOCKED; 6th on cooldown ->
    WAITING -> READY."""
    s, _parent, child, repin = _setup_trial_06b_repin(swarm, mode="STRICT_NODE")

    # All five recorded sponsors are excluded under STRICT_NODE.
    for sponsor in TRIAL_06B_SPONSORS:
        s.claim(sponsor + "-pat", REPIN, status=204)

    (prog,) = s.work_progress(item_id=repin["repin_id"], work_kind=REPIN)
    assert prog["progress_state"] == "BLOCKED"
    assert prog["eligible_sponsor_count"] == 0
    assert prog["available_sponsor_count"] == 0

    # Add a 6th qualified sponsor currently on cooldown -> recomputes to WAITING.
    s.add_sponsor("fresh-6", 40.0)
    cooldown_until = s.clock.now() + 25.0
    s.db.execute(
        "UPDATE actor_reputation SET cooldown_until=? WHERE sponsor_actor_id=?",
        (cooldown_until, "fresh-6"),
    )
    s.db.commit()

    (prog_wait,) = s.work_progress(item_id=repin["repin_id"], work_kind=REPIN)
    assert prog_wait["progress_state"] == "WAITING"
    assert prog_wait["eligible_sponsor_count"] == 1
    assert prog_wait["available_sponsor_count"] == 0

    # When cooldown expires -> recomputes to READY and fresh-6 can claim.
    s.clock.advance(25.0)
    (prog_ready,) = s.work_progress(item_id=repin["repin_id"], work_kind=REPIN)
    assert prog_ready["progress_state"] == "READY"
    assert prog_ready["eligible_sponsor_count"] == 1
    assert prog_ready["available_sponsor_count"] == 1

    lease = s.claim("fresh-6-pat", REPIN)
    assert lease["node_id"] == child


def test_e3_progress_instrumentation_tracks_age_stage_pool_and_latency(swarm):
    """§13 E3: Measure queue age, stage duration, eligible reviewer count, and
    assignment latency."""
    s = swarm(workers=("author", "auditor", "runner", "first", "second"))
    s.direction(role_separation_mode="STRICT_NODE")

    nid = s.propose(actor="author")
    # Before claiming SEMANTIC_AUDIT, advance clock by 12s.
    s.clock.advance(12.0)
    (prog_before,) = s.work_progress(item_id=nid, work_kind=AUDIT)
    assert prog_before["progress_state"] == "READY"
    assert prog_before["stage"] == "PROPOSAL"
    assert prog_before["eligible_sponsor_count"] == 4  # all 5 except author
    assert prog_before["available_sponsor_count"] == 4
    assert prog_before["queue_age_sec"] == pytest.approx(12.0)
    assert prog_before["stage_duration_sec"] == pytest.approx(12.0)
    assert prog_before["assignment_latency_sec"] is None

    # Claiming records assignment latency = 12.0s.
    lease = s.claim("auditor", AUDIT)
    s.clock.advance(5.0)
    (prog_claimed,) = s.work_progress(item_id=nid, work_kind=AUDIT)
    assert prog_claimed["assignment_latency_sec"] == pytest.approx(12.0)
    assert prog_claimed["stage_duration_sec"] == pytest.approx(17.0)

    # Advancing stage resets stage duration and narrows eligible pool under STRICT_NODE.
    s.submit(
        "auditor",
        lease,
        verdict="PASS",
        rubric_receipt={"match": True},
        reason_code="OK",
    )
    s.clock.advance(8.0)
    (prog_ev,) = s.work_progress(item_id=nid, work_kind=RUN)
    assert prog_ev["stage"] == "VERIFIED"
    assert prog_ev["eligible_sponsor_count"] == 3  # excludes author, auditor
    assert prog_ev["queue_age_sec"] == pytest.approx(8.0)
    assert prog_ev["stage_duration_sec"] == pytest.approx(8.0)
    assert prog_ev["assignment_latency_sec"] is None

    s.evidence("runner")
    s.clock.advance(4.0)
    (prog_acc,) = s.work_progress(item_id=nid, work_kind=VOTE)
    assert prog_acc["stage"] == "EVIDENCED"
    assert prog_acc["eligible_sponsor_count"] == 2  # only first, second
    assert prog_acc["available_sponsor_count"] == 2
    assert prog_acc["queue_age_sec"] == pytest.approx(4.0)
    assert prog_acc["stage_duration_sec"] == pytest.approx(4.0)

    # Temporarily drop both eligible reviewers below review_min_rep -> WAITING (not
    # BLOCKED).
    s.seed("first", 0)
    s.seed("second", 0)
    (prog_wait,) = s.work_progress(item_id=nid, work_kind=VOTE)
    assert prog_wait["progress_state"] == "WAITING"
    assert prog_wait["eligible_sponsor_count"] == 2
    assert prog_wait["available_sponsor_count"] == 0
