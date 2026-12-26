"""v0.2.4 observable contracts."""

import pytest
from v021.test_mcp_validation import rpc
from v023.conftest import swarm as swarm

from avgrs.client.http_client import AvgrsClient
from avgrs.protocol import schemas
from avgrs.protocol.errors import ApiErrorCode
from avgrs.service.gates import receipt_consistency_error

AUDIT = "SEMANTIC_AUDIT"
RUN = "EVIDENCE_RUN"
VOTE = "ACCEPTANCE_REVIEW"


def test_release():
    assert schemas.PROTOCOL_VERSION == schemas.SCHEMA_VERSION == "0.2.4"


def test_conflict():
    assert "ARTIFACT_METADATA_CONFLICT" in ApiErrorCode.__members__


@pytest.mark.parametrize("flag", ["correct", "is_correct"])
def test_receipt(flag):
    assert receipt_consistency_error("PASS", {flag: False})


def test_sdk():
    for method in (
        "get_me",
        "get_my_reputation",
        "list_leases",
        "list_activity",
        "list_actors",
        "checkin_worker",
        "get_hand",
        "list_open_work",
    ):
        assert callable(getattr(AvgrsClient, method, None)), method


def test_mcp_flat(swarm):
    s = swarm(mcp=True)
    s.client.headers["host"] = "127.0.0.1:8000"
    s.direction()
    result = rpc(
        s,
        "runner",
        "tools/call",
        name="claimLease",
        arguments={"worker_id": "runner", "work_kind": RUN, "direction_ids": ["lab"]},
    )
    assert not result.get("isError")


def test_mcp_friction(swarm):
    s = swarm(mcp=True)
    s.client.headers["host"] = "127.0.0.1:8000"
    rpc(s, "runner", "tools/call", name="getNode", arguments={})
    assert s.service.friction_buffer.snapshot()


def test_disputable(swarm):
    s = swarm()
    s.direction()
    nid = s.propose()
    s.audit(verdict="FAIL")
    node = s.node(nid)
    assert node["head_tx_id"] in node["disputable_tx_ids"]
    s.dispute(nid)


def test_cooling(swarm):
    s = swarm()
    s.direction(acceptance_finality_delay_sec=30)
    parent = s.node(s.accepted())
    body = {
        "lineage_kind": "EXPLOIT",
        "parents": [
            {"parent_node_id": parent["node_id"], "parent_tx_id": parent["head_tx_id"]}
        ],
        "payload": {"claim": "next"},
    }
    err = s.request("POST", "/directions/lab/nodes", "author", body, status=409)[
        "error"
    ]
    assert (
        err["code"] == "PARENT_NOT_ACCEPTED"
        and err["details"]["reason"] == "COOLING_OFF"
    )
    s.flush(30)
    s.propose(parent=parent)


def test_summary(swarm):
    s = swarm()
    s.direction(
        indexed_summary_pointers=["/claim", "/a~1b", "/primary_score", "/missing"]
    )
    nid = s.evidenced(payload={"claim": "ok", "a/b": True})
    assert s.node(nid)["summaries"] == {
        "/claim": "ok",
        "/a~1b": "true",
        "/primary_score": "1",
    }


@pytest.mark.parametrize("value", ["x" * 129, {}, []])
def test_summary_invalid(swarm, value):
    s = swarm()
    s.direction(indexed_summary_pointers=["/claim"])
    body = {"lineage_kind": "NOVEL", "parents": [], "payload": {"claim": value}}
    s.request("POST", "/directions/lab/nodes", "author", body, status=400)


def test_wip(swarm):
    s = swarm()
    s.direction(max_in_flight_per_sponsor=1)
    s.evidenced()
    body = {"lineage_kind": "NOVEL", "parents": [], "payload": {"claim": "next"}}
    s.request("POST", "/directions/lab/nodes", "author-pat", body, status=429)
    s.vote()
    s.propose()


def test_submission_window(swarm):
    s = swarm()
    s.direction()
    for _ in range(20):
        s.propose()
        s.audit(verdict="FAIL")
    body = {"lineage_kind": "NOVEL", "parents": [], "payload": {"claim": "next"}}
    s.request("POST", "/directions/lab/nodes", "author-pat", body, status=429)
    s.flush(60)
    s.propose()


def test_shadow(swarm):
    s = swarm()
    s.direction(shadow_overlap_rate=1)
    nid = s.propose()
    a = s.claim("auditor", AUDIT)
    b = s.claim("first", AUDIT)
    for actor, lease, v in [("auditor", a, "PASS"), ("first", b, "FAIL")]:
        assert (
            s.submit(actor, lease, verdict=v, rubric_receipt={}, reason_code="RUBRIC")[
                "gate_outcome"
            ]
            == "PENDING"
        )
    s.audit("second")
    assert s.node(nid)["effective_stage"] == "VERIFIED"
    assert s.rep("first") < 40


def test_neutral(swarm):
    s = swarm(workers=("author", "auditor", "first"))
    s.direction(shadow_overlap_rate=1, role_separation_mode="STRICT_NODE")
    nid = s.propose()
    assert s.audit()["gate_outcome"] == "PENDING"
    s.audit("first", "FAIL")
    assert s.node(nid)["effective_stage"] == "VERIFIED"
    s.flush(20)
    assert s.rep("first") == s.rep("auditor") == 40


def test_parallel_votes(swarm):
    s = swarm()
    s.direction(required_acceptance_count=2)
    s.evidenced()
    s.claim("first", VOTE)
    s.claim("second", VOTE)
    s.claim("third", VOTE, status=204)


def test_open_evidence(swarm):
    s = swarm()
    s.direction(required_evidence_count=2, scheduling_policies={RUN: "OPEN_PICK"})
    nid = s.propose()
    s.audit()
    s.evidence()
    work = s.get("/leases/open?direction_id=lab&work_kind=EVIDENCE_RUN", "replica")[
        "items"
    ]
    assert work[0]["node_id"] == nid
    assert all(
        k not in work[0]
        for k in ("created_by", "evidence_attestations", "metrics", "output_artifacts")
    )
    s.request(
        "POST",
        "/leases/claim",
        "replica",
        {
            "direction_ids": ["lab"],
            "work_kind": RUN,
            "worker_id": "replica",
            "target_node_id": nid,
        },
    )


def test_hand(swarm):
    s = swarm()
    s.direction(scheduling_policies={AUDIT: "DEALT_HAND"}, dealt_hand_size=3)
    for _ in range(5):
        s.propose()
    url = "/leases/hand?direction_id=lab&work_kind=SEMANTIC_AUDIT"
    hand = s.get(url, "first")["items"]
    assert len(hand) == 3 and s.get(url, "first-pat")["items"] == hand
    assert all("node_id" not in entry for entry in hand)
    s.request(
        "POST",
        "/leases/claim",
        "first",
        {
            "direction_ids": ["lab"],
            "work_kind": AUDIT,
            "worker_id": "first",
            "opaque_work_id": hand[0]["opaque_work_id"],
        },
    )


def test_checkin(swarm):
    s = swarm(assigned=True)
    s.direction(require_worker_checkin=True, capability_tags=["gpu"])
    s.propose()
    s.claim("first", AUDIT, status=204)
    s.request(
        "POST",
        "/workers/checkin",
        "first-pat",
        {"runner_types": ["trials"], "capability_tags": ["gpu"], "free_slots": 1},
    )
    s.claim("first", AUDIT)


def test_zeroed(swarm):
    s = swarm()
    s.direction()
    s.accepted()
    s.seed("auditor", 0)
    s.flush(30)
    assert s.rep("auditor") == 0


def test_scope(swarm):
    s = swarm()
    s.direction(scope_rubric="Only mathematical contradictions are semantic.")
    s.propose()
    assert "mathematical contradictions" in str(s.claim("first", AUDIT))


def test_conflicting_reupload_is_metadata_conflict(swarm):
    s = swarm()

    def upload(media_type):
        return s.client.post(
            "/api/v1/artifacts",
            content=b"trial",
            headers={"Authorization": "Bearer author", "Content-Type": media_type},
        )

    assert upload("text/plain").is_success
    res = upload("application/octet-stream")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARTIFACT_METADATA_CONFLICT"


def test_mcp_dispute_and_missing_node_friction(swarm):
    s = swarm(mcp=True)
    s.client.headers["host"] = "127.0.0.1:8000"
    s.direction()
    nid = s.accepted()
    tx = s.node(nid)["head_tx_id"]
    result = rpc(
        s,
        "challenger",
        "tools/call",
        name="openDispute",
        arguments={
            "node_id": nid,
            "target_tx_id": tx,
            "reason_code": "REVIEW",
            "rationale": "Please check.",
        },
    )
    assert result["structuredContent"]["target_tx_id"] == tx
    rpc(s, "challenger", "tools/call", name="getNode", arguments={"node_id": "missing"})
    assert s.service.friction_buffer.snapshot()[-1].status_code == 404


def test_no_shadow_switch(swarm):
    s = swarm()
    s.direction(enable_shadow_quorum=True, status=400)
    for rate in (-0.1, 1.1):
        s.direction(shadow_overlap_rate=rate, status=400)
    s.direction(shadow_overlap_rate=0)
    s.propose()
    assert s.audit()["gate_outcome"] == "COMMIT"
