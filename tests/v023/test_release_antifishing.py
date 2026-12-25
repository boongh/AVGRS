"""§13.5 release anti-fishing, server-side retry delay & small-swarm-safe exclusion."""

from __future__ import annotations

import pytest

from ._swarm import AUDIT, VOTE


def test_p0_client_retry_after_sec_is_ignored_and_item_available_immediately(swarm):
    """§13.5(1): Client-supplied retry_after_sec is ignored; available_at uses server
    item_release_delay_sec=0."""
    s = swarm(scheduler={"item_release_delay_sec": 0.0})
    s.direction()
    nid = s.propose()

    lease = s.claim("auditor", AUDIT)
    now = s.clock.now()
    rel = s.release("auditor", lease, reason="fishing_stall", retry_after_sec=3600.0)
    assert rel["released"] is True
    assert rel["available_at"] == pytest.approx(now)

    # Another eligible sponsor can immediately claim the item with zero stall!
    other_lease = s.claim("first", AUDIT)
    assert other_lease["node_id"] == nid


def test_p0_server_side_item_release_delay_sec_is_enforced(swarm):
    """§13.5(1): Non-zero server-side item_release_delay_sec governs available_at
    regardless of client value."""
    s = swarm(scheduler={"item_release_delay_sec": 5.0})
    s.direction()
    nid = s.propose()

    lease = s.claim("auditor", AUDIT)
    now = s.clock.now()
    rel = s.release("auditor", lease, reason="oom", retry_after_sec=0.0)
    assert rel["available_at"] == pytest.approx(now + 5.0)

    s.claim("first", AUDIT, status=204)
    s.clock.advance(5.0)
    assert s.claim("first", AUDIT)["node_id"] == nid


def test_p2_per_sponsor_release_cooldown_escalates_caps_and_resets_on_submit(swarm):
    """§13.5(2): Cooldown escalates 30 -> 60 -> 120 -> ... capped at 600s; submit_lease
    resets streak."""
    s = swarm(
        scheduler={
            "item_release_delay_sec": 0.0,
            "release_cooldown_sec": 30.0,
            "release_cooldown_multiplier": 2.0,
            "release_cooldown_window_sec": 600.0,
            "max_release_cooldown_sec": 600.0,
            "item_reclaim_cooldown_sec": 0.0,
        }
    )
    s.direction(
        stage_ttls={"proposal_sec": 3600, "verified_sec": 600, "evidenced_sec": 600}
    )
    s.propose()

    expected_cooldowns = [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
    for expected in expected_cooldowns:
        lease = s.claim("auditor", AUDIT)
        s.release("auditor", lease, reason="skip")
        # Blocked during cooldown.
        s.claim("auditor-pat", AUDIT, status=429)
        s.clock.advance(expected - 1.0)
        s.claim("auditor-pat", AUDIT, status=429)
        # Available right after cooldown expires.
        s.clock.advance(1.0)

    # A successful submit_lease resets the release streak back to base 30s.
    s.audit("auditor")
    s.propose(actor="other")
    lease_after = s.claim("auditor", AUDIT)
    s.release("auditor", lease_after, reason="transient")
    s.clock.advance(29.0)
    s.claim("auditor-pat", AUDIT, status=429)
    s.clock.advance(1.0)
    assert s.claim("auditor", AUDIT) is not None


def test_p2_small_swarm_safe_item_reclaim_exclusion(swarm):
    """§13.5(3): Releaser excluded from reclaiming same (item, kind) for 300s ONLY when
    another eligible sponsor exists."""
    # Case A: Multiple eligible sponsors -> releaser cannot reclaim same item for 300s
    # even after 30s cooldown,
    # but CAN claim a different item once 30s sponsor cooldown ends; head_tx_id change
    # clears exclusion.
    s = swarm(
        workers=("author", "auditor", "other"),
        scheduler={
            "item_release_delay_sec": 0.0,
            "release_cooldown_sec": 30.0,
            "item_reclaim_cooldown_sec": 300.0,
        },
    )
    s.direction()
    nid1 = s.propose(actor="author")

    lease1 = s.claim("auditor", AUDIT)
    s.release("auditor", lease1, reason="fish")

    # After 30s sponsor cooldown, `auditor` is STILL excluded from nid1 (since `other`
    # is eligible).
    s.clock.advance(30.0)
    s.claim("auditor", AUDIT, status=204)

    # `auditor` CAN still claim a different item (`nid2`).
    nid2 = s.propose(actor="author")
    lease2 = s.claim("auditor", AUDIT)
    assert lease2["node_id"] == nid2
    s.submit("auditor", lease2, verdict="PASS", rubric_receipt={}, reason_code="OK")

    # After 300s total from release, `auditor` can claim nid1 again.
    s.clock.advance(270.0)
    reclaimed = s.claim("auditor", AUDIT)
    assert reclaimed["node_id"] == nid1

    # Case B: Sole eligible sponsor -> falls back to release_cooldown_sec (30s) so item
    # does not self-stall!
    s_sole = swarm(
        workers=("author", "auditor"),
        scheduler={
            "item_release_delay_sec": 0.0,
            "release_cooldown_sec": 30.0,
            "item_reclaim_cooldown_sec": 300.0,
        },
    )
    s_sole.direction(role_separation_mode="STRICT_NODE")
    nid_sole = s_sole.propose(actor="author")

    sole_lease = s_sole.claim("auditor", AUDIT)
    s_sole.release("auditor", sole_lease, reason="transient_oom")

    # During 30s sponsor cooldown -> 429.
    s_sole.clock.advance(29.0)
    s_sole.claim("auditor", AUDIT, status=429)

    # At 30s (well before 300s reclaim cooldown!) -> sole eligible sponsor CAN reclaim!
    s_sole.clock.advance(1.0)
    again = s_sole.claim("auditor", AUDIT)
    assert again["node_id"] == nid_sole


def test_p2_item_reclaim_exclusion_clears_when_head_tx_id_changes(swarm):
    """§13.5(3): Re-draw exclusion clears early when the node's head_tx_id changes."""
    s = swarm(
        workers=(
            "author",
            "auditor",
            "runner",
            "first",
            "second",
            "challenger",
            "judge",
        ),
        scheduler={
            "item_release_delay_sec": 0.0,
            "release_cooldown_sec": 10.0,
            "item_reclaim_cooldown_sec": 300.0,
        },
    )
    s.direction(required_acceptance_count=1)
    nid = s.evidenced()

    # `first` claims ACCEPTANCE_REVIEW and releases -> excluded for 300s while `second`
    # is eligible.
    lease = s.claim("first", VOTE)
    s.release("first", lease, reason="transient")
    s.clock.advance(10.0)
    s.claim("first", VOTE, status=204)

    # Roll back EVIDENCE and re-submit EVIDENCE -> head_tx_id changes!
    s.overturn(nid)
    s.evidence("second")
    assert s.node(nid)["effective_stage"] == "EVIDENCED"

    # Now `first` can claim ACCEPTANCE_REVIEW immediately despite < 300s elapsed!
    # Rollback escalated required acceptance quorum to k=2, so `first`'s vote is PENDING
    # and a second independent vote commits ACCEPTED.
    fresh_lease = s.claim("first", VOTE)
    assert fresh_lease["node_id"] == nid
    first_sub = s.submit(
        "first", fresh_lease, verdict="PASS", review_receipt={}, reason_code="OK"
    )
    assert first_sub["gate_outcome"] == "PENDING"
    assert s.vote("challenger")["effective_stage"] == "ACCEPTED"
