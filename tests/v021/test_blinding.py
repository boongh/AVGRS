"""Blinded work context, opaque submission receipts and challenger privacy."""

import json

import pytest

from ._swarm import ARBITRATE, AUDIT, RUN, VOTE, direction_body


@pytest.mark.parametrize("blind", [False, True])
def test_later_evidencer_cannot_copy_prior_bundle(swarm, blind):
    s = swarm()
    profile = direction_body()["execution_profile"]
    profile["output_slots"] = [
        dict(name="raw", media_type="text/plain", max_bytes=100, required=True)
    ]
    s.direction(
        required_evidence_count=2, execution_profile=profile, blind_review_leases=blind
    )
    nid = s.propose(payload={"claim": "do this trial"})
    s.audit()
    blob = s.client.post(
        "/api/v1/artifacts",
        content=b"first result",
        headers={"Content-Type": "text/plain", "Authorization": "Bearer runner"},
    )
    assert blob.status_code == 201, blob.text
    ref = {k: blob.json()[k] for k in ("sha256", "media_type", "size_bytes")}
    result = s.evidence(
        score=0.375,
        output_artifacts=[{"slot": "raw", **ref}],
        receipt={"note": "private-trial"},
    )
    assert result["gate_outcome"] == "PENDING"
    assert ref["sha256"] in json.dumps(s.node(nid))
    claim = s.claim("replica", RUN)
    assert claim["node"]["payload"]["claim"] == "do this trial"
    for field in ("evidence_attestations", "metrics", "output_artifacts"):
        assert field not in claim["node"]
    for secret in (ref["sha256"], "private-trial", "0.375"):
        assert secret not in json.dumps(claim)


def test_blinded_inline_payload_respects_escaped_json_pointers(swarm):
    s = swarm()
    s.direction(
        blind_review_leases=True, blind_redacted_pointers=["/a~1b/~0id", "/meta/0/who"]
    )
    payload = {
        "claim": "trial",
        "a/b": {"~id": "sensitive", "keep": 3},
        "meta": [{"who": "private-name", "public": True}],
    }
    nid = s.propose(payload=payload)
    claim = s.claim("auditor", AUDIT)
    for view in (claim["payload"], claim["node"]["payload"]):
        assert view == {
            "claim": "trial",
            "a/b": {"keep": 3},
            "meta": [{"public": True}],
        }
    assert s.node(nid)["payload"] == payload


@pytest.mark.parametrize(
    "kind,actor,receipt",
    [(AUDIT, "auditor", "rubric_receipt"), (VOTE, "first", "review_receipt")],
)
@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_opaque_submission_and_exact_replay(swarm, kind, actor, receipt, verdict):
    s = swarm()
    s.direction(blind_review_leases=True)
    nid = s.propose() if kind == AUDIT else s.evidenced()
    lease = s.claim(actor, kind)
    assert lease["opaque_work_id"] != nid
    fields = {receipt: {}, "verdict": verdict, "reason_code": "TEST"}
    if kind == VOTE and verdict == "FAIL":
        fields["rejection_scope"] = "EMPIRICAL_FAILURE"
    before = s.node(nid)["head_tx_id"]
    response = s.submit(actor, lease, key="repeat", **fields)
    after = s.node(nid)["head_tx_id"]
    assert before != after
    assert response["tx_ids"] == []
    assert not response.get("attestation_id")
    assert (
        isinstance(response.get("submission_ref"), str) and response["submission_ref"]
    )
    for real in (nid, after, before, lease["lease_id"]):
        assert real not in json.dumps(response)
    history = s.ledger()
    assert s.submit(actor, lease, key="repeat", **fields) == response
    assert s.ledger() == history
    assert s.node(nid)["head_tx_id"] == after
    err = s.submit(
        actor, lease, key="repeat", status=409, **{**fields, "reason_code": "NEW"}
    )
    assert err["error"]["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize("view", ["list", "detail", "claim"])
@pytest.mark.parametrize("blind", [True, False])
def test_open_challenger_is_private_but_lineage_remains_inspectable(swarm, view, blind):
    s = swarm()
    s.direction(blind_review_leases=blind)
    nid = s.accepted()
    dispute = s.dispute(nid)
    path = "/disputes/" + dispute["dispute_id"]
    for who in ("admin", "local", "challenger-pat"):
        assert s.get(path, who)["opened_by"] == "challenger"
        assert s.get("/disputes", who)["items"][0]["opened_by"] == "challenger"
    if view == "claim":
        result = s.claim("judge", ARBITRATE)
        record = result["dispute"]
    elif view == "list":
        result = s.get("/disputes")
        record = result["items"][0]
    else:
        result = record = s.get(path, "reader")
    assert record["node_id"] == nid
    assert record["target_tx_id"] == dispute["target_tx_id"]
    assert not record.get("opened_by")
    assert '"challenger"' not in json.dumps(result)


@pytest.mark.parametrize("endpoint", ["leases", "actors", "activity"])
def test_canary_leases_never_enter_observability(swarm, endpoint):
    s = swarm()
    s.direction(blind_review_leases=True)
    canary = s.request(
        "POST",
        "/_test/canaries",
        body={
            "direction_id": "lab",
            "payload": {"claim": "control"},
            "expected_verdict": "PASS",
        },
        status=201,
    )
    path = f"/{endpoint}?direction_id=lab"
    before = s.get(path, "admin")
    lease = s.claim("auditor", AUDIT)
    assert lease["node"]["payload"] == {"claim": "control"}
    after = s.get(path, "admin")
    assert canary["canary_id"] not in json.dumps(after)
    assert after == before


def test_blinded_pending_vote_and_commit_get_distinct_opaque_receipts(swarm):
    s = swarm()
    s.direction(blind_review_leases=True, required_acceptance_count=2)
    nid = s.evidenced()
    first = s.vote()
    assert first["gate_outcome"] == "PENDING"
    second = s.vote("second")
    assert second["gate_outcome"] == "COMMIT"
    for result in (first, second):
        assert result["tx_ids"] == []
        assert not result.get("attestation_id")
        assert result.get("submission_ref")
        assert nid not in json.dumps(result)
    assert first["submission_ref"] != second["submission_ref"]
