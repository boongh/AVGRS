"""Scheduling policy isolation, time boundaries and worker liveness."""

import pytest
from v023._swarm import AUDIT, RUN
from v023.conftest import swarm as swarm


def heartbeat(s, actor, *, slots=1, tags=("gpu",), ttl=90):
    return s.request(
        "POST",
        "/workers/checkin",
        actor,
        {
            "runner_types": ["trials"],
            "capability_tags": list(tags),
            "free_slots": slots,
            "ttl_sec": ttl,
        },
    )


def targeted(s, actor, kind, status, **target):
    return s.request(
        "POST",
        "/leases/claim",
        actor,
        {"direction_ids": ["lab"], "work_kind": kind, "worker_id": actor, **target},
        status=status,
    )


@pytest.mark.parametrize("key", ["opaque_work_id", "target_node_id"])
def test_random_rejects_target(swarm, key):
    s = swarm(assigned=True)
    s.direction(scheduling_policies={AUDIT: "BLIND_RANDOM"})
    nid = s.propose()
    err = targeted(s, "first", AUDIT, 400, **{key: nid})
    assert err["error"]["code"] == "SCHEMA_VALIDATION_FAILED"


def test_hand_lifetime_and_identity(swarm):
    s = swarm()
    s.direction(scheduling_policies={AUDIT: "DEALT_HAND"}, dealt_hand_ttl_sec=60)
    s.propose()
    url = "/leases/hand?direction_id=lab&work_kind=SEMANTIC_AUDIT"
    hand = s.get(url, "first")["items"]
    token = hand[0]["opaque_work_id"]
    targeted(s, "second", AUDIT, 204, opaque_work_id=token)
    s.propose()
    s.clock.advance(59)
    assert s.get(url, "first-pat")["items"] == hand
    s.clock.advance(1)
    targeted(s, "first", AUDIT, 204, opaque_work_id=token)
    new = s.get(url, "first-pat")["items"]
    assert len(new) == 2 and all(x["opaque_work_id"] != token for x in new)


def test_capacity_capabilities_and_expiry(swarm):
    s = swarm(assigned=True)
    s.direction(require_worker_checkin=True, capability_tags=["gpu"])
    s.propose()
    heartbeat(s, "first", slots=0)
    s.claim("first", AUDIT, status=204)
    heartbeat(s, "first", tags=[])
    s.claim("first", AUDIT, status=204)
    heartbeat(s, "first", ttl=60)
    s.clock.advance(60)
    s.claim("first-pat", AUDIT, status=204)
    heartbeat(s, "first")
    s.claim("first-pat", AUDIT)


def test_stable_weighted_backup_widens_at_interval(swarm):
    s = swarm(assigned=True)
    s.direction(require_worker_checkin=True, shortlist_interval_sec=30)
    nid = s.propose()
    for actor in ("first", "second"):
        heartbeat(s, actor)
    key = f"{nid}:0:{s.node(nid)['head_tx_id']}"
    primary = s.service._lease_scheduler.draw_sponsor(
        key, AUDIT, s.clock.now(), {"first": 40, "second": 40}
    )
    backup = "first" if primary == "second" else "second"
    s.claim(backup, AUDIT, status=204)
    s.clock.advance(29)
    s.claim(backup, AUDIT, status=204)
    s.clock.advance(1)
    s.claim(backup, AUDIT)
    s.claim(primary, AUDIT, status=204)


def test_asymmetric_policies_and_preview_redaction(swarm):
    s = swarm()
    s.direction(
        scheduling_policies={AUDIT: "OPEN_PICK", RUN: "DEALT_HAND"},
        blind_redacted_pointers=["/owner"],
    )
    s.propose(payload={"claim": "yes", "owner": "hidden"})
    url = "/leases/open?direction_id=lab&work_kind=SEMANTIC_AUDIT"
    item = s.get(url, "auditor")["items"][0]
    assert item == {
        "opaque_work_id": item["opaque_work_id"],
        "payload": {"claim": "yes"},
    }
    lease = targeted(s, "auditor", AUDIT, 200, opaque_work_id=item["opaque_work_id"])
    s.submit("auditor", lease, verdict="PASS", rubric_receipt={}, reason_code="RUBRIC")
    s.claim("runner", RUN, status=400)
    hand = s.get("/leases/hand?direction_id=lab&work_kind=EVIDENCE_RUN", "runner")
    targeted(s, "runner", RUN, 200, opaque_work_id=hand["items"][0]["opaque_work_id"])


def test_blinded_discovery_is_scoped_to_eligible_workers(swarm):
    s = swarm()
    s.direction(
        blind_review_leases=True,
        blind_redacted_pointers=["/owner"],
        scheduling_policies={AUDIT: "DEALT_HAND", RUN: "OPEN_PICK"},
    )
    nid = s.propose(payload={"claim": "trial", "owner": "secret"})
    s.get(f"/nodes/{nid}", "runner", status=404)
    hand = s.get("/leases/hand?direction_id=lab&work_kind=SEMANTIC_AUDIT", "auditor")
    assert len(hand["items"]) == 1
    entry = hand["items"][0]
    assert entry["payload"] == {"claim": "trial"} and "node_id" not in entry
    lease = targeted(s, "auditor", AUDIT, 200, opaque_work_id=entry["opaque_work_id"])
    s.submit("auditor", lease, verdict="PASS", rubric_receipt={}, reason_code="OK")
    url = "/leases/open?direction_id=lab&work_kind=EVIDENCE_RUN"
    s.get(url, "reader", status=403)
    s.get(f"/nodes/{nid}", "runner", status=404)
    work = s.get(url, "runner")["items"]
    assert work[0]["node_id"] == nid
    assert work[0]["payload"] == {"claim": "trial"}
