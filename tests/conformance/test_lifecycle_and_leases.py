"""HTTP black-box conformance tests for Node Lifecycle & Unified Pull-Based Leases.

Covers Stages 1, 2, 4, and 5:
- Full linear lifecycle (`PROPOSAL -> VERIFIED -> EVIDENCED -> ACCEPTED`)
- Terminal rejections (`PROPOSAL -> REJECTED` via Semantic Gate,
  `EVIDENCED -> REJECTED` via Acceptance Gate)
- Stage Isolation failure boundary (runner infra `RELEASE` with backoff keeps
  node in `VERIFIED` vs. candidate failure submitted as empirical evidence ->
  `EVIDENCED` -> Acceptance `REJECTED`)
- Unified lease protocol (`CLAIM`, `RENEW`, `SUBMIT`, `RELEASE`, `204` empty,
  `runner_types` capability routing, `INVALID_CLAIM_TOKEN`, derived
  `LEASE_EXPIRED` via `--test-clock`, clamping to `stage_deadline`)
- Transactional `Idempotency-Key` replay & `409 IDEMPOTENCY_CONFLICT`
  (including Item 18 replay-after-rollback precedence & non-caching of `4xx`)
- `max_concurrent_leases` cap, `active_lease_count` visibility, and unique
  active lease per `(item, actor_id)`
- Multi-evidencer (`k > 1`) `PENDING -> COMMIT` attestation quorum
- `REVIEWER_LEASE`-only Acceptance Gate & anti-self-attestation
  (`403 SELF_ATTESTATION_FORBIDDEN` + `allow_self_attestation=True` toggle)

Zero imports from `src/avgrs` are permitted.
"""

from __future__ import annotations

import json
import uuid

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    advance_node_to_accepted,
    advance_node_to_evidenced,
    advance_node_to_verified,
    assert_error,
    claim_lease,
    claim_lease_ok,
    idempotency_key,
    make_artifact_ref,
    register_active_direction,
    submit_proposal,
    upload_blob,
)


def test_full_node_lifecycle_proposal_to_accepted(
    active_direction: dict[str, object],
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
) -> None:
    """Happy path: PROPOSAL -> VERIFIED -> EVIDENCED -> ACCEPTED via 3 gates."""
    dir_id = active_direction["direction_id"]
    runner_type = active_direction["execution_profile"]["runner_type"]

    # 1. Submit self-contained PROPOSAL.
    created = submit_proposal(
        proposer_client,
        dir_id,
        payload={"claim": "Full lifecycle hypothesis", "notes": "v1"},
    )
    node_id = created["node_id"]
    tx_created = created["head_tx_id"]
    assert created["base_stage"] == "PROPOSAL"
    assert created["effective_stage"] == "PROPOSAL"
    assert created["tainted"] is False
    assert created["disputes"] == {"open_count": 0, "contested_tx_ids": []}
    assert created["active_lease_count"] == 0
    assert isinstance(created["stage_deadline"], (int, float))
    assert created["stage_deadline"] > created["created_at"]
    assert len(created["active_chain"]) == 1
    assert created["active_chain"][0]["kind"] == "NODE_CREATED"
    assert created["active_chain"][0]["seq"] == 1

    # 2. Semantic Audit lease (`PROPOSAL -> VERIFIED`).
    sem_lease = claim_lease_ok(
        auditor_client,
        "SEMANTIC_AUDIT",
        direction_ids=[dir_id],
        worker_id="auditor-full-1",
    )
    assert sem_lease["work_kind"] == "SEMANTIC_AUDIT"
    assert sem_lease["node_id"] == node_id
    assert sem_lease["pinned_tx_id"] == tx_created
    assert sem_lease["dispute_id"] is None
    assert len(sem_lease["artifacts"]) >= 1

    sem_submit = auditor_client.post(
        f"{API_PREFIX}/leases/{sem_lease['lease_id']}/submit",
        json_body={
            "claim_token": sem_lease["claim_token"],
            "verdict": "PASS",
            "rubric_receipt": {"fidelity": "verified"},
        },
        idem_key=idempotency_key("sem-pass"),
    )
    assert sem_submit.status == 200, sem_submit.text()
    sem_res = sem_submit.json_dict()
    assert sem_res["gate_outcome"] == "COMMIT"
    assert sem_res["effective_stage"] == "VERIFIED"
    assert len(sem_res["tx_ids"]) == 1
    tx_verified = sem_res["tx_ids"][0]

    # 3. Evidence Run lease filtered by `runner_types` (`VERIFIED -> EVIDENCED`).
    wrong_runner = claim_lease(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        runner_types=["avgrs.test/unmatched-runner"],
        worker_id="evid-wrong-runner",
    )
    assert wrong_runner.status == 204
    assert wrong_runner.body == b""

    evid_lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        runner_types=[runner_type],
        worker_id="evid-full-1",
    )
    assert evid_lease["node_id"] == node_id
    assert evid_lease["pinned_tx_id"] == tx_verified

    log_meta = upload_blob(
        evidencer_client,
        json.dumps({"primary_score": 0.91, "seed": 42}).encode("utf-8"),
        media_type="application/json",
    )
    evid_submit = evidencer_client.post(
        f"{API_PREFIX}/leases/{evid_lease['lease_id']}/submit",
        json_body={
            "claim_token": evid_lease["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.91},
                "status": "OK",
            },
            "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
            "receipt": {"runner": "evid-full-1"},
        },
        idem_key=idempotency_key("evid-pass"),
    )
    assert evid_submit.status == 200, evid_submit.text()
    evid_res = evid_submit.json_dict()
    assert evid_res["gate_outcome"] == "COMMIT"
    assert evid_res["effective_stage"] == "EVIDENCED"
    assert len(evid_res["tx_ids"]) == 1
    tx_evidenced = evid_res["tx_ids"][0]

    # Node MUST stay in EVIDENCED (no server-side AUTO_RULE) until REVIEWER_LEASE.
    mid_node = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert mid_node["effective_stage"] == "EVIDENCED"
    assert mid_node["head_tx_id"] == tx_evidenced

    # 4. Acceptance Review lease by distinct reviewer (`EVIDENCED -> ACCEPTED`).
    acc_lease = claim_lease_ok(
        reviewer_client,
        "ACCEPTANCE_REVIEW",
        direction_ids=[dir_id],
        worker_id="reviewer-full-1",
    )
    assert acc_lease["node_id"] == node_id
    assert acc_lease["pinned_tx_id"] == tx_evidenced

    acc_submit = reviewer_client.post(
        f"{API_PREFIX}/leases/{acc_lease['lease_id']}/submit",
        json_body={
            "claim_token": acc_lease["claim_token"],
            "verdict": "PASS",
            "review_receipt": {"reverified": True},
        },
        idem_key=idempotency_key("acc-pass"),
    )
    assert acc_submit.status == 200, acc_submit.text()
    acc_res = acc_submit.json_dict()
    assert acc_res["gate_outcome"] == "COMMIT"
    assert acc_res["effective_stage"] == "ACCEPTED"
    assert len(acc_res["tx_ids"]) == 1
    tx_accepted = acc_res["tx_ids"][0]

    # Final projected state & raw append-only event log verification.
    final_node = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert final_node["base_stage"] == "ACCEPTED"
    assert final_node["effective_stage"] == "ACCEPTED"
    assert final_node["head_tx_id"] == tx_accepted
    assert final_node["stage_deadline"] is None
    assert final_node["metrics"]["primary_score"] == 0.91
    assert len(final_node["active_chain"]) == 4

    events_resp = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}/events")
    assert events_resp.status == 200, events_resp.text()
    events = events_resp.json_dict()["events"]
    assert [ev["seq"] for ev in events] == [1, 2, 3, 4]
    assert [ev["kind"] for ev in events] == [
        "NODE_CREATED",
        "STAGE_ADVANCED",
        "STAGE_ADVANCED",
        "STAGE_ADVANCED",
    ]


def test_semantic_gate_rejection_transitions_to_terminal_rejected(
    active_direction: dict[str, object],
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
) -> None:
    """Semantic Gate FAIL moves PROPOSAL -> REJECTED with null deadline."""
    dir_id = active_direction["direction_id"]
    node = submit_proposal(proposer_client, dir_id)
    node_id = node["node_id"]

    _, sem_res = advance_node_to_verified(
        dir_id,
        auditor_client=auditor_client,
        verdict="FAIL",
        reason_code="RUBRIC_MISMATCH",
    )
    assert sem_res["gate_outcome"] == "COMMIT"
    assert sem_res["effective_stage"] == "REJECTED"

    detail = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert detail["effective_stage"] == "REJECTED"
    assert detail["stage_deadline"] is None
    assert detail["active_chain"][-1]["kind"] == "NODE_REJECTED"
    assert detail["active_chain"][-1]["gate"] == "SEMANTIC"

    # Rejected node must NOT be claimable for EVIDENCE_RUN.
    evid_attempt = claim_lease(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-none",
    )
    assert evid_attempt.status == 204


def test_failure_boundary_runner_infra_release_vs_candidate_failure(
    active_direction: dict[str, object],
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    evidencer2_client: ApiClient,
    reviewer_client: ApiClient,
    admin_client: ApiClient,
) -> None:
    """Infra failure uses RELEASE (stays VERIFIED + retry_after backoff);
    candidate failure submits empirical evidence (-> EVIDENCED -> Acceptance FAIL)."""
    dir_id = active_direction["direction_id"]

    # Create node and advance to VERIFIED.
    node = submit_proposal(proposer_client, dir_id)
    node_id = node["node_id"]
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # Part A: Runner infrastructure failure -> RELEASE with retry_after_sec=90.
    lease1 = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="runner-oom-host",
    )
    rel_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease1['lease_id']}/release",
        json_body={
            "claim_token": lease1["claim_token"],
            "reason": "docker_host_oom",
            "retry_after_sec": 90.0,
        },
    )
    assert rel_resp.status == 200, rel_resp.text()
    rel_data = rel_resp.json_dict()
    assert rel_data["lease_id"] == lease1["lease_id"]
    assert rel_data["released"] is True
    assert isinstance(rel_data["available_at"], (int, float))

    # Node stays VERIFIED with 0 active leases and is temporarily held back.
    mid = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert mid["effective_stage"] == "VERIFIED"
    assert mid["active_lease_count"] == 0

    during_backoff = claim_lease(
        evidencer2_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="runner-retry-early",
    )
    assert during_backoff.status == 204

    # Advance clock past retry_after_sec -> node is claimable again.
    advance_clock(admin_client, 95.0)

    # Part B: Candidate failure (code crash / guardrail violation) is submitted
    # as empirical evidence -> EVIDENCED, then Acceptance Gate rejects it.
    _, evid_res = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer2_client,
        evidence_payload={
            "metrics": {"primary_score": -1.0},
            "status": "CANDIDATE_FAILURE",
            "failure_reason": "guardrail_nan_loss",
        },
        worker_id="runner-candidate-fail",
    )
    assert evid_res["gate_outcome"] == "COMMIT"
    assert evid_res["effective_stage"] == "EVIDENCED"

    _, acc_res = advance_node_to_accepted(
        dir_id,
        reviewer_client=reviewer_client,
        verdict="FAIL",
        reason_code="CANDIDATE_GUARDRAIL_FAILED",
        review_receipt={"confirmed_crash": True},
    )
    assert acc_res["gate_outcome"] == "COMMIT"
    assert acc_res["effective_stage"] == "REJECTED"

    final = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert final["effective_stage"] == "REJECTED"
    assert final["active_chain"][-1]["kind"] == "NODE_REJECTED"
    assert final["active_chain"][-1]["gate"] == "ACCEPTANCE"

    # Rejected node is NOT in the Direction frontier.
    frontier = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier"
    ).json_dict()
    assert all(item["node_id"] != node_id for item in frontier["items"])


def test_lease_renew_claim_token_validation_and_derived_expiry(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
) -> None:
    """RENEW extends lease (clamped to stage_deadline), wrong claim_token -> 403,
    and advancing --test-clock past lease_until yields derived 409 LEASE_EXPIRED."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        stage_ttls={
            "proposal_sec": 300.0,
            "verified_sec": 300.0,
            "evidenced_sec": 300.0,
        },
        max_lease_ttl=100.0,
    )
    dir_id = direction["direction_id"]
    node = submit_proposal(proposer_client, dir_id)
    node_id = node["node_id"]
    stage_deadline = node["stage_deadline"]
    assert isinstance(stage_deadline, (int, float))

    lease = claim_lease_ok(
        auditor_client,
        "SEMANTIC_AUDIT",
        direction_ids=[dir_id],
        requested_ttl_sec=60.0,
        worker_id="auditor-ttl-1",
    )
    lease_id = lease["lease_id"]
    claim_token = lease["claim_token"]
    initial_until = lease["lease_until"]
    assert isinstance(initial_until, (int, float))

    # Wrong claim_token rejected with 403 INVALID_CLAIM_TOKEN on renew/submit/release.
    bad_renew = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/renew",
        json_body={"claim_token": "wrong-token", "extend_sec": 30.0},
    )
    assert_error(bad_renew, 403, "INVALID_CLAIM_TOKEN")

    bad_submit = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/submit",
        json_body={
            "claim_token": "wrong-token",
            "verdict": "PASS",
            "rubric_receipt": {},
        },
        idem_key=idempotency_key("bad-tok"),
    )
    assert_error(bad_submit, 403, "INVALID_CLAIM_TOKEN")

    bad_release = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/release",
        json_body={"claim_token": "wrong-token", "reason": "test"},
    )
    assert_error(bad_release, 403, "INVALID_CLAIM_TOKEN")

    # Advance 40s (still active) and RENEW -> extends lease_until.
    advance_clock(admin_client, 40.0)
    renew_resp = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/renew",
        json_body={"claim_token": claim_token, "extend_sec": 80.0},
    )
    assert renew_resp.status == 200, renew_resp.text()
    renewed = renew_resp.json_dict()
    assert renewed["lease_id"] == lease_id
    assert renewed["pinned_tx_id"] == lease["pinned_tx_id"]
    assert renewed["lease_until"] > initial_until
    assert renewed["lease_until"] <= stage_deadline

    # Advance past renewed lease_until (+90s) while stage is still alive (170s left).
    advance_clock(admin_client, 90.0)

    # Derived LEASE_EXPIRED on renew, submit, and release.
    exp_renew = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/renew",
        json_body={"claim_token": claim_token, "extend_sec": 30.0},
    )
    assert_error(exp_renew, 409, "LEASE_EXPIRED")

    exp_submit = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/submit",
        json_body={
            "claim_token": claim_token,
            "verdict": "PASS",
            "rubric_receipt": {},
        },
        idem_key=idempotency_key("exp-sub"),
    )
    assert_error(exp_submit, 409, "LEASE_EXPIRED")

    exp_release = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/release",
        json_body={"claim_token": claim_token, "reason": "late"},
    )
    assert_error(exp_release, 409, "LEASE_EXPIRED")

    # Derived active_lease_count immediately drops to 0 without any sweeper,
    # and another worker can claim the node right away.
    node_state = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert node_state["active_lease_count"] == 0

    reclaim = claim_lease_ok(
        evidencer_client,
        "SEMANTIC_AUDIT",
        direction_ids=[dir_id],
        requested_ttl_sec=999.0,  # must clamp to min(max_lease_ttl, stage_deadline)
        worker_id="auditor-reclaim",
    )
    assert reclaim["node_id"] == node_id
    assert reclaim["lease_id"] != lease_id
    assert reclaim["lease_until"] <= stage_deadline


def test_lease_submit_idempotency_replay_conflict_and_required_header(
    active_direction: dict[str, object],
    proposer_client: ApiClient,
    auditor_client: ApiClient,
) -> None:
    """SUBMIT requires Idempotency-Key, replays exact retry, and rejects conflicts."""
    dir_id = active_direction["direction_id"]

    # Also verify proposal POST idempotency replay & conflict.
    prop_key = idempotency_key("prop-idem")
    bundle_meta = upload_blob(
        proposer_client,
        f"idem-bundle-{uuid.uuid4().hex}".encode(),
        media_type="application/octet-stream",
    )
    prop_body = {
        "lineage_kind": "NOVEL",
        "parents": [],
        "payload": {"claim": "Idempotent proposal"},
        "input_artifacts": [make_artifact_ref("candidate_bundle", bundle_meta)],
    }
    p1 = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body=prop_body,
        idem_key=prop_key,
    )
    assert p1.status == 201, p1.text()
    p2 = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body=prop_body,
        idem_key=prop_key,
    )
    assert p2.status == 201, p2.text()
    assert p2.json_dict()["node_id"] == p1.json_dict()["node_id"]

    p_conflict = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={**prop_body, "payload": {"claim": "Different claim"}},
        idem_key=prop_key,
    )
    assert_error(p_conflict, 409, "IDEMPOTENCY_CONFLICT")

    node_id = p1.json_dict()["node_id"]
    lease = claim_lease_ok(
        auditor_client,
        "SEMANTIC_AUDIT",
        direction_ids=[dir_id],
        worker_id="auditor-idem",
    )

    submit_body = {
        "claim_token": lease["claim_token"],
        "verdict": "PASS",
        "rubric_receipt": {"checked": True},
    }

    # Missing Idempotency-Key header on SUBMIT must be rejected.
    no_key = auditor_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body=submit_body,
    )
    assert_error(no_key, 400, "SCHEMA_VALIDATION_FAILED")

    # First submit commits.
    sub_key = idempotency_key("sub-idem")
    s1 = auditor_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body=submit_body,
        idem_key=sub_key,
    )
    assert s1.status == 200, s1.text()
    res1 = s1.json_dict()
    assert res1["gate_outcome"] == "COMMIT"
    assert res1["effective_stage"] == "VERIFIED"

    # Exact retry with same Idempotency-Key replays identically with no extra event.
    s2 = auditor_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body=submit_body,
        idem_key=sub_key,
    )
    assert s2.status == 200, s2.text()
    assert s2.json_dict() == res1

    events = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}/events").json_dict()[
        "events"
    ]
    assert len(events) == 2

    # Same Idempotency-Key with a mutated body returns 409 IDEMPOTENCY_CONFLICT.
    s3 = auditor_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={**submit_body, "verdict": "FAIL", "reason_code": "CHANGED"},
        idem_key=sub_key,
    )
    assert_error(s3, 409, "IDEMPOTENCY_CONFLICT")


def test_max_concurrent_leases_visibility_and_unique_actor_lease(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
) -> None:
    """`max_concurrent_leases` caps active leases, node listing exposes
    `active_lease_count`, and one actor cannot hold duplicate leases on one item."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        max_concurrent_leases=2,
        required_evidence_count=2,
    )
    dir_id = direction["direction_id"]
    node = submit_proposal(proposer_client, dir_id)
    node_id = node["node_id"]
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    def _get_counts() -> tuple[int, int]:
        listing = proposer_client.get(
            f"{API_PREFIX}/directions/{dir_id}/nodes"
        ).json_dict()
        matched = [n for n in listing["items"] if n["node_id"] == node_id]
        assert len(matched) == 1
        return matched[0]["active_lease_count"], matched[0]["max_concurrent_leases"]

    assert _get_counts() == (0, 2)

    # Actor 1 claims -> count becomes 1.
    l1 = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-actor-1",
    )
    assert l1["node_id"] == node_id
    assert _get_counts() == (1, 2)

    # Same Actor 1 cannot claim a second concurrent lease on the same node -> 204.
    dup_actor1 = claim_lease(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-actor-1-second-worker",
    )
    assert dup_actor1.status == 204

    # Distinct Actor 2 claims -> count becomes 2 (reaches max_concurrent_leases).
    l2 = claim_lease_ok(
        evidencer2_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-actor-2",
    )
    assert l2["node_id"] == node_id
    assert _get_counts() == (2, 2)

    # Distinct Actor 3 is blocked by max_concurrent_leases=2 -> 204.
    blocked_actor3 = claim_lease(
        evidencer3_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-actor-3",
    )
    assert blocked_actor3.status == 204

    # Actor 2 releases -> count drops to 1, allowing Actor 3 to claim.
    rel = evidencer2_client.post(
        f"{API_PREFIX}/leases/{l2['lease_id']}/release",
        json_body={
            "claim_token": l2["claim_token"],
            "reason": "voluntary_handover",
            "retry_after_sec": 0.0,
        },
    )
    assert rel.status == 200, rel.text()
    assert _get_counts() == (1, 2)

    l3 = claim_lease_ok(
        evidencer3_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-actor-3",
    )
    assert l3["node_id"] == node_id
    assert _get_counts() == (2, 2)


def test_multi_evidencer_k_gt_1_pending_then_commit(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    evidencer2_client: ApiClient,
    reviewer_client: ApiClient,
) -> None:
    """With `required_evidence_count=2`, first distinct Evidencer returns PENDING
    and second distinct Evidencer commits VERIFIED -> EVIDENCED with both bundles."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        required_evidence_count=2,
        max_concurrent_leases=2,
    )
    dir_id = direction["direction_id"]
    node = submit_proposal(proposer_client, dir_id)
    node_id = node["node_id"]
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # Evidencer 1 submits first attestation -> PENDING (stays VERIFIED).
    _, res1 = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer_client,
        primary_score=0.80,
        worker_id="lab-1",
    )
    assert res1["gate_outcome"] == "PENDING"
    assert res1["tx_ids"] == []
    assert res1["effective_stage"] == "VERIFIED"
    assert isinstance(res1.get("attestation_id"), str) and res1["attestation_id"]

    after_first = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert after_first["effective_stage"] == "VERIFIED"
    assert len(after_first["evidence_attestations"]) == 1
    first_actor = after_first["evidence_attestations"][0]["actor_id"]

    # Evidencer 1 cannot self-satisfy k=2 (either claim returns 204 or submit -> 403).
    self_claim = claim_lease(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="lab-1-duplicate",
    )
    if self_claim.status == 200:
        dup_lease = self_claim.json_dict()
        log_meta = upload_blob(
            evidencer_client, b'{"dup": true}', media_type="application/json"
        )
        dup_sub = evidencer_client.post(
            f"{API_PREFIX}/leases/{dup_lease['lease_id']}/submit",
            json_body={
                "claim_token": dup_lease["claim_token"],
                "evidence_payload": {
                    "metrics": {"primary_score": 0.81},
                    "status": "OK",
                },
                "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
            },
            idem_key=idempotency_key("dup-evid"),
        )
        assert_error(dup_sub, 403, "SELF_ATTESTATION_FORBIDDEN")
    else:
        assert self_claim.status == 204

    # Distinct Evidencer 2 submits second attestation -> COMMIT (VERIFIED -> EVIDENCED).
    _, res2 = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer2_client,
        primary_score=0.84,
        worker_id="lab-2",
    )
    assert res2["gate_outcome"] == "COMMIT"
    assert len(res2["tx_ids"]) == 1
    assert res2["effective_stage"] == "EVIDENCED"

    after_second = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert after_second["effective_stage"] == "EVIDENCED"
    attestations = after_second["evidence_attestations"]
    assert len(attestations) == 2
    actors = {a["actor_id"] for a in attestations}
    assert len(actors) == 2
    assert first_actor in actors

    # Independent Acceptance Reviewer inspects both attestations and commits ACCEPTED.
    _, acc_res = advance_node_to_accepted(dir_id, reviewer_client=reviewer_client)
    assert acc_res["gate_outcome"] == "COMMIT"
    assert acc_res["effective_stage"] == "ACCEPTED"


def test_anti_self_attestation_forbidden_and_opt_in_dev_toggle(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
) -> None:
    """Default `allow_self_attestation=False` forbids an Evidencer from accepting
    its own evidence (`403 SELF_ATTESTATION_FORBIDDEN`); `allow_self_attestation=True`
    permits single-actor local dev workflows."""
    # Part 1: Strict multi-actor Direction (allow_self_attestation=False).
    strict_dir = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        allow_self_attestation=False,
    )
    strict_id = strict_dir["direction_id"]
    node = submit_proposal(proposer_client, strict_id)
    node_id = node["node_id"]
    advance_node_to_verified(strict_id, auditor_client=auditor_client)
    advance_node_to_evidenced(strict_id, evidencer_client=evidencer_client)

    # Same evidencer actor attempts ACCEPTANCE_REVIEW.
    claim_resp = claim_lease(
        evidencer_client,
        "ACCEPTANCE_REVIEW",
        direction_ids=[strict_id],
        worker_id="evidencer-trying-self-accept",
    )
    assert claim_resp.status in (200, 204), claim_resp.text()
    if claim_resp.status == 200:
        lease = claim_resp.json_dict()
        self_sub = evidencer_client.post(
            f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
            json_body={
                "claim_token": lease["claim_token"],
                "verdict": "PASS",
                "review_receipt": {"self": True},
            },
            idem_key=idempotency_key("self-acc"),
        )
        assert_error(self_sub, 403, "SELF_ATTESTATION_FORBIDDEN")

        # Release the lease so the independent reviewer can accept without waiting.
        rel = evidencer_client.post(
            f"{API_PREFIX}/leases/{lease['lease_id']}/release",
            json_body={
                "claim_token": lease["claim_token"],
                "reason": "cannot_self_attest",
            },
        )
        assert rel.status == 200, rel.text()

    # Node MUST still be EVIDENCED, then independent reviewer accepts it.
    still_evid = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}").json_dict()
    assert still_evid["effective_stage"] == "EVIDENCED"

    _, acc_res = advance_node_to_accepted(strict_id, reviewer_client=reviewer_client)
    assert acc_res["effective_stage"] == "ACCEPTED"

    # Part 2: Local-dev toggle `allow_self_attestation=True` allows self-acceptance.
    dev_dir = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        allow_self_attestation=True,
    )
    dev_id = dev_dir["direction_id"]
    _ = submit_proposal(proposer_client, dev_id)
    advance_node_to_verified(dev_id, auditor_client=auditor_client)
    advance_node_to_evidenced(dev_id, evidencer_client=evidencer_client)
    _, dev_acc = advance_node_to_accepted(dev_id, reviewer_client=evidencer_client)
    assert dev_acc["gate_outcome"] == "COMMIT"
    assert dev_acc["effective_stage"] == "ACCEPTED"


def test_proposal_and_evidence_schema_validation_enforced(
    active_direction: dict[str, object],
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
) -> None:
    """Payloads violating Direction hypothesis_schema or evidence_schema fail 400."""
    dir_id = active_direction["direction_id"]
    bundle_meta = upload_blob(
        proposer_client, b"valid-bundle", media_type="application/octet-stream"
    )

    # Missing required `claim` field in hypothesis_schema.
    bad_prop = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"notes": "missing required claim"},
            "input_artifacts": [make_artifact_ref("candidate_bundle", bundle_meta)],
        },
    )
    assert_error(bad_prop, 400, "SCHEMA_VALIDATION_FAILED")

    # Submit valid proposal and advance to VERIFIED.
    _ = submit_proposal(proposer_client, dir_id)
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # Submit evidence violating evidence_schema (missing required `metrics` & `status`).
    lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-bad-schema",
    )
    log_meta = upload_blob(
        evidencer_client, b'{"raw": 1}', media_type="application/json"
    )
    bad_evid = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "evidence_payload": {"unexpected": "no metrics or status"},
            "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
        },
        idem_key=idempotency_key("bad-evid-schema"),
    )
    assert_error(bad_evid, 400, "SCHEMA_VALIDATION_FAILED")


def test_item18_idempotency_replay_after_rollback_and_4xx_not_cached(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    evidencer2_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Item 18 + Clarification 2: Auth & actor-scoped idempotency resolution runs
    BEFORE lifecycle/lease/stage/cooldown/taint checks; committed 2xx replays
    identically even after rollback without side effects; mismatched body returns
    409 IDEMPOTENCY_CONFLICT; new key on invalidated lease returns
    409 STAGE_INVALIDATED; failed 4xx responses are NEVER cached."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
    )
    dir_id = str(direction["direction_id"])

    node = submit_proposal(proposer_client, dir_id)
    node_id = str(node["node_id"])
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # 1. Claim EVIDENCE_RUN lease and submit evidence successfully (2xx).
    evid_lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-item18-orig",
    )
    lease_id = str(evid_lease["lease_id"])
    log_meta = upload_blob(
        evidencer_client,
        json.dumps({"score": 0.91, "run": "item18"}).encode("utf-8"),
        media_type="application/json",
    )
    submit_body: dict[str, object] = {
        "claim_token": evid_lease["claim_token"],
        "evidence_payload": {
            "metrics": {"primary_score": 0.91},
            "status": "OK",
            "failure_reason": None,
        },
        "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
        "receipt": {"runner": "evid-item18-orig"},
    }
    orig_key = idempotency_key("evid-item18-ok")
    orig_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease_id}/submit",
        json_body=submit_body,
        idem_key=orig_key,
    )
    assert orig_resp.status == 200, orig_resp.text()
    orig_data = orig_resp.json_dict()
    assert orig_data["gate_outcome"] == "COMMIT"
    assert orig_data["effective_stage"] == "EVIDENCED"
    assert len(orig_data["tx_ids"]) == 1
    evid_tx_id = str(orig_data["tx_ids"][0])

    # 2. Roll back the resulting EVIDENCED transition via Dispute Gate.
    open_disp = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": evid_tx_id,
            "reason_code": "ROLLBACK_FOR_ITEM18",
            "rationale": "Roll back evidence commit before client replays retry.",
        },
    )
    assert open_disp.status == 201, open_disp.text()
    disp_lease = claim_lease_ok(
        arbiter_client,
        "DISPUTE_REVIEW",
        direction_ids=[dir_id],
        worker_id="arbiter-item18",
    )
    rb_resp = arbiter_client.post(
        f"{API_PREFIX}/leases/{disp_lease['lease_id']}/submit",
        json_body={
            "claim_token": disp_lease["claim_token"],
            "verdict": "UPHOLD_ROLLBACK",
            "reason_code": "ROLLBACK_FOR_ITEM18",
            "adjudication_receipt": {"ok": True},
        },
        idem_key=idempotency_key("arb-item18"),
    )
    assert rb_resp.status == 200, rb_resp.text()
    assert rb_resp.json_dict()["effective_stage"] == "VERIFIED"

    node_after_rb = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}", auth=False
    ).json_dict()
    assert node_after_rb["effective_stage"] == "VERIFIED"
    events_after_rb = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}/events", auth=False
    ).json_dict()["events"]

    # 3. Replay original submission with SAME Idempotency-Key & body -> returns
    #    exact original 2xx status & body and leaves rolled-back state unchanged!
    replay_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease_id}/submit",
        json_body=submit_body,
        idem_key=orig_key,
    )
    assert replay_resp.status == orig_resp.status, replay_resp.text()
    assert replay_resp.json_dict() == orig_data

    node_after_replay = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}", auth=False
    ).json_dict()
    assert node_after_replay["effective_stage"] == "VERIFIED"
    assert node_after_replay["head_tx_id"] == node_after_rb["head_tx_id"]
    events_after_replay = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}/events", auth=False
    ).json_dict()["events"]
    assert events_after_replay == events_after_rb

    # 4. Same Idempotency-Key with DIFFERENT body -> 409 IDEMPOTENCY_CONFLICT.
    conflict_body = {
        **submit_body,
        "evidence_payload": {
            "metrics": {"primary_score": 0.42},
            "status": "OK",
            "failure_reason": None,
        },
    }
    conflict_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease_id}/submit",
        json_body=conflict_body,
        idem_key=orig_key,
    )
    assert_error(conflict_resp, 409, "IDEMPOTENCY_CONFLICT")

    # 5. NEW Idempotency-Key on the invalidated lease -> 409 STAGE_INVALIDATED.
    new_key_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease_id}/submit",
        json_body=submit_body,
        idem_key=idempotency_key("evid-item18-new-key"),
    )
    assert_error(new_key_resp, 409, "STAGE_INVALIDATED")

    # 6. Rollback excludes the original sponsor from this node. Use a second
    # sponsor throughout to verify that a 4xx leaves its key available for retry.
    fresh_lease = claim_lease_ok(
        evidencer2_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="evid-item18-fresh",
    )
    fresh_lease_id = str(fresh_lease["lease_id"])
    retry_key = idempotency_key("evid-item18-4xx-not-cached")

    bad_attempt = evidencer2_client.post(
        f"{API_PREFIX}/leases/{fresh_lease_id}/submit",
        json_body={
            "claim_token": fresh_lease["claim_token"],
            "evidence_payload": {"invalid": "missing required metrics and status"},
            "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
        },
        idem_key=retry_key,
    )
    assert_error(bad_attempt, 400, "SCHEMA_VALIDATION_FAILED")

    valid_retry_body: dict[str, object] = {
        "claim_token": fresh_lease["claim_token"],
        "evidence_payload": {
            "metrics": {"primary_score": 0.94},
            "status": "OK",
            "failure_reason": None,
        },
        "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
        "receipt": {"runner": "evid-item18-fresh"},
    }
    valid_retry = evidencer2_client.post(
        f"{API_PREFIX}/leases/{fresh_lease_id}/submit",
        json_body=valid_retry_body,
        idem_key=retry_key,
    )
    assert valid_retry.status == 200, (
        f"Expected 4xx response NOT to be cached so valid retry with same "
        f"Idempotency-Key succeeds (200), got {valid_retry.status}: "
        f"{valid_retry.text()}"
    )
    retry_data = valid_retry.json_dict()
    assert retry_data["gate_outcome"] == "COMMIT"
    assert retry_data["effective_stage"] == "EVIDENCED"

    # Replaying the now-committed 200 response with the same key returns it identically.
    cached_replay = evidencer2_client.post(
        f"{API_PREFIX}/leases/{fresh_lease_id}/submit",
        json_body=valid_retry_body,
        idem_key=retry_key,
    )
    assert cached_replay.status == 200, cached_replay.text()
    assert cached_replay.json_dict() == retry_data
