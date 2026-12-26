"""Regression checks for overlap, pending evidence and prior-period slashes."""

import json

from v023._swarm import AUDIT, RUN
from v023.conftest import swarm as swarm


def test_zero_balance_cannot_fund_bounty(swarm):
    s = swarm(bounty_fraction=0.5)
    s.direction()
    nid = s.accepted()
    s.seed("first", 0)
    s.overturn(nid)
    s.flush(20)
    assert s.rep("first") == 0
    assert s.rep("challenger") == 40
    assert not s.rep_events(reason="DISPUTE_BOUNTY", node=nid)


def test_pending_evidence_private_across_reads(swarm):
    s = swarm()
    s.direction(required_evidence_count=2)
    nid = s.propose()
    s.audit()
    marker = "private until complete"
    s.evidence(receipt={"comment": marker})
    for data in (
        s.get(f"/nodes/{nid}", "replica"),
        s.get("/activity", "replica"),
        s.claim("replica", RUN),
    ):
        assert marker not in json.dumps(data)


def test_shadow_hidden_and_neutral_primary_decides(swarm):
    s = swarm(workers=("author", "auditor", "first"))
    s.direction(shadow_overlap_rate=1, role_separation_mode="STRICT_NODE")
    nid = s.propose()
    primary = s.claim("auditor", AUDIT)
    shadow = s.claim("first", AUDIT)
    assert shadow["node"]["active_lease_count"] == 1
    assert s.get(f"/nodes/{nid}")["active_lease_count"] == 1
    for path in ("/activity", "/leases"):
        assert shadow["lease_id"] not in json.dumps(s.get(path, "first"))
    s.submit("first", shadow, verdict="PASS", rubric_receipt={}, reason_code="TEST")
    s.submit("auditor", primary, verdict="FAIL", rubric_receipt={}, reason_code="TEST")
    assert s.node(nid)["effective_stage"] == "REJECTED"
    s.flush(20)
    assert s.rep("first") == s.rep("auditor") == 40


def test_split_without_reputation_uses_authenticated_sponsor_pool(swarm):
    s = swarm()
    s.store.reputation_config = None
    s.db.execute("DELETE FROM actor_reputation")
    s.direction(shadow_overlap_rate=1)
    nid = s.propose()
    s.audit()
    assert s.audit("first", "FAIL")["gate_outcome"] == "PENDING"
    s.audit("second")
    assert s.node(nid)["effective_stage"] == "VERIFIED"
