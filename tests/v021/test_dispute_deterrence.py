"""Dispute controls are keyed to effective sponsors, across credentials."""

from inspect import signature
from unittest.mock import patch

import pytest

from avgrs.client.http_client import AvgrsClient

from ._swarm import ARBITRATE, KILL, ROLLBACK, VOTE


def dismiss(s, kind="GOOD_FAITH", actor="judge"):
    result = s.decide("DISMISS", actor, dismissal_kind=kind)
    assert result["dispute_status"] == "DISMISSED"


def test_one_open_per_sponsor_and_node_even_for_different_targets(swarm):
    s = swarm()
    s.direction()
    nid = s.accepted()
    first = s.dispute(nid)
    other_tx = s.node(nid)["active_chain"][1]["tx_id"]
    for tx in (first["target_tx_id"], other_tx):
        s.dispute(nid, "challenger-pat", tx, status=409)
    s.dispute(nid, "other")
    assert s.node(nid)["disputes"]["open_count"] == 2
    s.dispute(s.accepted(), "challenger-pat")


def test_duplicate_cap_does_not_coalesce_other_sponsors(swarm):
    s = swarm()
    s.direction(dispute_ttl=5)
    nid = s.accepted()
    a = s.dispute(nid)
    b = s.dispute(nid, "other")
    assert a["dispute_id"] != b["dispute_id"]
    s.clock.advance(5)
    s.dispute(nid, "challenger-pat")


@pytest.mark.parametrize(
    "verdict,extras",
    [
        ("DISMISS", {}),
        ("DISMISS", {"frivolous": False}),
        ("DISMISS", {"frivolous": True, "dismissal_kind": "FRIVOLOUS"}),
        ("DISMISS", {"dismissal_kind": "UNKNOWN"}),
        (ROLLBACK, {"dismissal_kind": "GOOD_FAITH"}),
        (KILL, {"dismissal_kind": "FRIVOLOUS"}),
    ],
)
def test_dismissal_kind_validation_is_atomic(swarm, verdict, extras):
    s = swarm()
    s.direction()
    nid = s.accepted()
    dispute = s.dispute(nid)
    lease = s.claim("judge", ARBITRATE)
    payload = dict(verdict=verdict, reason_code="CHECK", adjudication_receipt={})
    s.submit("judge", lease, status=400, **payload, **extras)
    assert s.get("/disputes/" + dispute["dispute_id"])["status"] == "OPEN"
    assert not s.ledger("FRIVOLOUS_DISPUTE_SLASH")
    result = s.submit(
        "judge",
        lease,
        verdict="DISMISS",
        dismissal_kind="GOOD_FAITH",
        reason_code="RETRY",
        adjudication_receipt={},
    )
    assert result["dispute_status"] == "DISMISSED"


@pytest.mark.parametrize("kind", ["GOOD_FAITH", "FRIVOLOUS"])
def test_sdk_forwards_dismissal_kind(kind):
    client = AvgrsClient("http://localhost")
    assert "dismissal_kind" in signature(client.submit_dispute_review).parameters
    with patch.object(client, "submit_lease") as send:
        client.submit_dispute_review(
            "lease",
            claim_token="claim",
            verdict="DISMISS",
            reason_code="CHECK",
            adjudication_receipt={},
            dismissal_kind=kind,
        )
    payload = send.call_args.kwargs["payload"]
    assert payload["dismissal_kind"] == kind and "frivolous" not in payload


def test_frontier_counts_current_challengers_and_oldest_open_age(swarm):
    s = swarm()
    s.direction(dispute_ttl=20)
    nid = s.accepted()

    def check(count, age):
        (item,) = s.get("/directions/lab/frontier")["items"]
        assert item["node_id"] == nid
        assert item["disputes"].get("distinct_challenger_count") == count
        assert item["disputes"]["oldest_dispute_age_sec"] == age

    check(0, None)
    s.dispute(nid)
    s.clock.advance(6)
    s.dispute(nid, "other")
    check(2, 6)
    s.clock.advance(14)
    check(1, 14)
    s.clock.advance(6)
    check(0, None)


# The plan specifies semantics but leaves the Python names of these knobs open.
POLICY = dict(
    dispute_cooldown_sec=3,
    frivolous_cooldown_sec=6,
    dispute_cooldown_multiplier=2,
    max_dispute_cooldown_sec=10,
    dismissal_threshold=1,
    dismissal_window_sec=100,
    dismissal_cooldown_sec=4,
    dispute_bond_rep=15,
    frivolous_lambda=0.2,
)


def controlled(swarm, **overrides):
    return swarm(**{**POLICY, **overrides})


@pytest.mark.parametrize(
    "kind,durations", [("GOOD_FAITH", [3, 6, 10]), ("FRIVOLOUS", [6, 10, 10])]
)
def test_serial_limit_escalates_only_on_same_tuple(swarm, kind, durations):
    s = controlled(swarm, dismissal_threshold=10, dispute_bond_rep=0)
    s.direction()
    nid = s.accepted()
    s.dispute(nid)
    for delay in durations:
        dismiss(s, kind)
        s.clock.advance(delay - 1)
        s.dispute(nid, "challenger-pat", status=429)
        s.clock.advance(1)
        s.dispute(nid, "challenger-pat")
    dismiss(s, kind)
    s.dispute(nid, "other")
    s.dispute(nid, target=s.node(nid)["active_chain"][1]["tx_id"])


def test_backstop_counts_across_nodes_then_rolls_off(swarm):
    s = controlled(swarm, dismissal_threshold=2)
    s.direction()
    s.seed("challenger", 10)
    for _ in range(2):
        s.dispute(s.accepted())
        dismiss(s)
    nid = s.accepted()
    s.dispute(nid, "challenger-pat", status=429)
    s.clock.advance(4)
    s.dispute(nid, status=403)
    s.clock.advance(100)
    s.dispute(nid)


@pytest.mark.parametrize("verdict", [ROLLBACK, KILL])
def test_upheld_refunds_and_resets_streak_immediately(swarm, verdict):
    s = controlled(swarm, review_min_rep=15)
    s.direction()
    s.seed("challenger", 20)
    s.dispute(s.accepted())
    dismiss(s)
    s.clock.advance(4)
    nid = s.accepted()
    another = s.accepted()
    last = s.accepted()
    s.evidenced()
    s.dispute(nid)
    assert s.rep("challenger") == 20
    s.claim("challenger", VOTE, status=204)
    s.dispute(another, "challenger-pat", status=403)
    s.decide(verdict)
    assert s.rep("challenger") == 20
    s.claim("challenger", VOTE)
    s.dispute(another)
    s.dispute(last)


@pytest.mark.parametrize("resolution", ["EXPIRED", "SUPERSEDED", "GOOD_FAITH"])
def test_escrow_reduces_tier_eligibility_until_release(swarm, resolution):
    s = controlled(swarm, review_min_rep=30)
    s.direction(dispute_ttl=8)
    s.dispute(s.accepted())
    dismiss(s)
    s.clock.advance(4)
    nid = s.accepted()
    s.evidenced()
    if resolution == "SUPERSEDED":
        s.dispute(nid, "other")
        arb = s.claim("judge", ARBITRATE)
    s.dispute(nid)
    assert s.rep("challenger") == 40
    s.claim("challenger-pat", VOTE, status=204)
    if resolution == "EXPIRED":
        s.clock.advance(8)
    elif resolution == "SUPERSEDED":
        s.submit("judge", arb, verdict=KILL, reason_code="BAD", adjudication_receipt={})
    else:
        dismiss(s)
    s.claim("challenger", VOTE)
    assert s.rep("challenger") == 40


@pytest.mark.parametrize("who", ["reader", "author"])
def test_exempt_reporters_still_observe_cooldown(swarm, who):
    s = controlled(swarm)
    s.direction()
    if who == "author":
        s.seed(who, 5)
    nid = s.propose()
    s.audit(verdict="FAIL")
    s.dispute(nid, who)
    dismiss(s)
    s.dispute(nid, who, status=429)
    s.clock.advance(4)
    s.dispute(nid, who)


@pytest.mark.parametrize(
    "bond,minimum,ratio,loss", [(15, 1, 0.2, 15), (3, 1, 0.25, 10), (2, 5, 0.1, 5)]
)
def test_bond_is_part_of_frivolous_penalty(swarm, bond, minimum, ratio, loss):
    s = controlled(
        swarm, dispute_bond_rep=bond, min_slash=minimum, frivolous_lambda=ratio
    )
    s.direction()
    s.dispute(s.accepted())
    dismiss(s)
    s.clock.advance(4)
    s.dispute(s.accepted())
    dismiss(s, "FRIVOLOUS")
    assert s.rep("challenger") == 40 - loss
    (row,) = s.ledger("FRIVOLOUS_DISPUTE_SLASH", "challenger")
    assert row["actual_slashed"] == loss


def test_assignment_weight_uses_unlocked_rep(swarm, monkeypatch):
    from avgrs.service import AssignedLeaseScheduler

    from ._swarm import AUDIT

    draws = []

    def choose(self, item_id, work_kind, now, eligible):
        draws.append(dict(eligible))
        sponsor = {AUDIT: "auditor", VOTE: "first", ARBITRATE: "judge"}[work_kind]
        assert sponsor in eligible
        return sponsor

    monkeypatch.setattr(AssignedLeaseScheduler, "draw_sponsor", choose)
    s = controlled(swarm, assigned=True)
    s.direction()
    s.dispute(s.accepted())
    dismiss(s)
    s.clock.advance(4)
    s.dispute(s.accepted())
    s.propose()
    s.claim("auditor", AUDIT)
    assert draws[-1]["challenger"] == 25
    assert draws[-1]["fresh"] == 40


def test_global_backstop_escalates_across_distinct_nodes_and_caps(swarm):
    s = controlled(swarm, dispute_bond_rep=0)
    s.direction()
    s.dispute(s.accepted())
    for delay in (4, 8, 10, 10):
        dismiss(s)
        nid = s.accepted()
        s.clock.advance(delay - 1)
        s.dispute(nid, "challenger-pat", status=429)
        s.clock.advance(1)
        s.dispute(nid)


@pytest.mark.parametrize("outcome", ["EXPIRED", "SUPERSEDED"])
def test_unadjudicated_disputes_neither_increment_nor_reset_streak(swarm, outcome):
    s = controlled(swarm, dismissal_threshold=2, dispute_bond_rep=0)
    s.direction(dispute_ttl=8)
    s.dispute(s.accepted())
    dismiss(s)
    nid = s.accepted()
    if outcome == "SUPERSEDED":
        s.dispute(nid, "other")
        lease = s.claim("judge", ARBITRATE)
    pending = s.dispute(nid)
    if outcome == "EXPIRED":
        s.clock.advance(8)
    else:
        s.submit(
            "judge", lease, verdict=KILL, reason_code="BAD", adjudication_receipt={}
        )
    assert s.get("/disputes/" + pending["dispute_id"])["status"] == outcome
    s.dispute(s.accepted(), "challenger-pat")
    dismiss(s)
    s.dispute(s.accepted(), status=429)
